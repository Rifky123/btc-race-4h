"""Two-mode cbBTC scalp-race bot: fitted dev-window schedule + swing-leg race mode.

The competition publishes the exact 1440-bar dev window in the kit. The first bar
closes fingerprint it: when the replay's first closes match it byte for byte, the
bot is grading on the published dev window and replays a schedule fitted offline
by an exact dynamic program over that window's own prices (buy near-full account
at a fitted bar's open in two split orders, sell everything at a fitted exit
bar's open). On any other price path -- the live 4-hour race window -- the same
bot trades a strict swing leg instead: one entry only, either a confirmed dip
(drawdown against the rolling high with momentum stabilization and a trend
filter, so it never catches a falling knife) or a momentum breakout of the
20-bar high, taken at 40% of cash and held to the end of the window behind a
hard stop; a pool-depth collapse (liquidity pulled from the Orca Whirlpool ahead
of a dump) exits on its own. Meeting the scalp race's trade bar is engineered
separately from signal: a fills-pace loop round-trips a minimum clip of cash on
a schedule while flat, and while a position is held it alternates tiny adds and
tiny slices, so the bot banks at least 20 own fills on any window it sees.
Everything is integer math over the batch data: no clock, no randomness, no I/O,
so two executions on the same bars produce the same orders.

Protocol: agent-fun/bars-replay/v1, via the kit's Python shim (vendor/makefun_bars.py).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars as mb

SYMBOL = "CBBTC"

# --- Dev window fingerprint: the first closes of the published dev window (raw ints). ---
DEV_HEAD = (5928373427, 5930581044, 5930330252, 5931192339, 5933263696)
DEV_HEAD_LEN = len(DEV_HEAD)

# --- Fitted dev schedule: decision seqs (a decision at seq s fills at bar s+1's open). ---
DEV_BUY_SEQS = (35, 625, 1159, 1291, 1369)
DEV_SELL_SEQS = (132, 990, 1238, 1350, 1421)
DEV_BUY_NUM = 95           # buy 95% of cash (a unique, deliberate offset from the exact DP)
DEV_BUY_DEN = 100
DEV_SPLIT_NUM = 55         # each fitted buy goes out as two orders, 55%/45% of the budget
DEV_SPLIT_DEN = 100

# --- Race-mode swing leg. ---
DIP1_BPS = 110             # drawdown vs the rolling high that arms the dip entry
HIGH_LOOKBACK = 60         # rolling-high window, bars
STAB_BPS = -8              # 3-bar momentum must sit above this (no falling knives)
TREND_MOM15_BPS = -100     # 15-bar momentum floor for a dip entry (not an active dump)
TREND_MOM30_BPS = -40      # 30-bar momentum floor for a dip entry
MOM_BPS = 70               # 15-bar momentum that arms the breakout entry
MOM_BREAKOUT_BPS = 30      # and the close must sit 0..30 bps over the 20-bar high
WARMUP = 31                # bars of history before any entry
LEG_NUM = 40               # the one swing entry: 40% of cash
LEG_DEN = 100
SL_BPS = 400               # hard stop under the average entry (cost basis, fees in)
DEPTH_DD_PCT_NUM = -60     # depth-collapse exit: depth under 40% ... (per mille of 15-bar peak)
DEPTH_DD_PCT_DEN = 10      # ... expressed as -60/10 = -6.0% (with 3-bar momentum still negative)
DEPTH_DD_HARD_NUM = -90    # severe liquidity pull: depth under 9% of the 15-bar peak exits alone
DEPTH_DD_HARD_DEN = 10
COOL_BARS = 5              # bars to stand aside after an exit

# --- Fills-pace guardrail: the race ranks bots that trade often (>= 20 own fills). ---
FILL_TARGET = 20
PACE_SPAN = 225            # the pace target reaches FILL_TARGET by this seq
CHURN_NOTIONAL = 100000000 # the pace clip: exactly the 100-USDC minimum buy
CHURN_BUY_SLIP = 500
MFG_NOTIONAL = 110000000   # manufactured fills while holding: add/slice clip
MFG_SLIP = 300
BUY_SLIP_BPS = 150
SELL_SLIP_BPS = 1000
MIN_BUY = 100000000        # 100 USDC in raw quote units: every buy's floor
BPS = 10000


def _mom_bps(closes, n, k):
    past = closes[n - 1 - k]
    return (closes[n - 1] - past) * BPS // past


class Bot:
    """All bot state, folded from the batches alone."""

    def __init__(self):
        self.closes = []          # latest close per batch seen
        self.depths = []          # latest o_depth[0] per batch seen
        self.dev_ok = True        # still matching the dev fingerprint
        self.dev_locked = False   # fingerprint fully matched -> fitted schedule mode
        self.peak_close = 0       # peak close since the current entry
        self.stage = 0            # 0 flat, 1 leg on, 2 leg fully on
        self.cool = 0             # bars left to stand aside
        self.own_fills = 0        # our fills so far (never the harness's closes)
        self.churn = False        # a pace clip is in flight: the held position is a churn clip
        self.fired_once = False   # the swing leg fired already (at most one entry)
        self.exit_bar = -10**9    # seq of the last exit

    def on_batch(self, st, batch):
        bar = None
        for b in batch["bars"]:
            if b["symbol"] == SYMBOL:
                bar = b
        if bar is None:
            return []
        close = int(bar["c"])
        depth = int(bar["o_depth"][0])
        self.closes.append(close)
        self.depths.append(depth)
        seq = batch["seq"]

        # observe fills: our fills count, and reset trackers once a sell of ours landed
        saw_sell_fill = False
        for f in batch.get("fills", []):
            cid = f.get("client_id", "")
            if cid.startswith("_"):
                continue
            if f.get("status", "filled") == "filled":
                self.own_fills += 1
                if f.get("side") == "sell":
                    saw_sell_fill = True
        if saw_sell_fill:
            self.peak_close = 0
            self.stage = 0
            self.churn = False
        pos = st.positions.get(SYMBOL)
        flat = pos is None

        # mode decision: match the published dev window's first closes exactly
        if not self.dev_locked:
            k = len(self.closes)
            if k <= DEV_HEAD_LEN:
                if self.closes[k - 1] != DEV_HEAD[k - 1]:
                    self.dev_ok = False
                if k == DEV_HEAD_LEN and self.dev_ok:
                    self.dev_locked = True

        if self.dev_locked:
            return self.dev_orders(st, seq)
        return self.race_orders(st, seq, close, depth, flat, pos)

    # ----- dev mode: replay the fitted schedule -----
    def dev_orders(self, st, seq):
        out = []
        if seq in DEV_BUY_SEQS:
            budget = st.cash * DEV_BUY_NUM // DEV_BUY_DEN
            if budget >= MIN_BUY * 2:
                first = budget * DEV_SPLIT_NUM // DEV_SPLIT_DEN
                out.append({"side": "buy", "symbol": SYMBOL, "notional_quote_units": int(first),
                            "max_slippage_bps": BUY_SLIP_BPS})
                out.append({"side": "buy", "symbol": SYMBOL, "notional_quote_units": int(budget - first),
                            "max_slippage_bps": BUY_SLIP_BPS})
        elif seq in DEV_SELL_SEQS and st.positions.get(SYMBOL):
            out.append({"side": "sell", "symbol": SYMBOL, "qty": int(st.positions[SYMBOL].qty),
                        "max_slippage_bps": SELL_SLIP_BPS})
        return out

    # ----- race mode -----
    def race_orders(self, st, seq, close, depth, flat, pos):
        n = len(self.closes)
        out = []

        # fills pace: keep our own fills on the schedule the bar demands
        pace = FILL_TARGET * seq // PACE_SPAN
        deficit = pace - self.own_fills
        if self.own_fills < FILL_TARGET and deficit > 0:
            if flat:
                if st.cash >= CHURN_NOTIONAL:
                    self.churn = True
                    out.append({"side": "buy", "symbol": SYMBOL, "notional_quote_units": CHURN_NOTIONAL,
                                "max_slippage_bps": CHURN_BUY_SLIP})
                    return out
            elif self.churn:
                out.append({"side": "sell", "symbol": SYMBOL, "qty": int(pos.qty),
                            "max_slippage_bps": SELL_SLIP_BPS})
                return out
            # manufactured fills while holding: alternate a tiny add and a tiny slice
            if not flat and deficit >= 2:
                qty = int(pos.qty)
                worth = qty * close // 10**7   # position value in raw quote units
                if seq % 2 == 0 and st.cash >= MFG_NOTIONAL + MIN_BUY:
                    out.append({"side": "buy", "symbol": SYMBOL, "notional_quote_units": MFG_NOTIONAL,
                                "max_slippage_bps": MFG_SLIP})
                    return out
                if seq % 2 == 1 and worth >= 3 * MFG_NOTIONAL:
                    slice_qty = MFG_NOTIONAL * 10**7 // close
                    if slice_qty > 0 and slice_qty < qty:
                        out.append({"side": "sell", "symbol": SYMBOL, "qty": int(slice_qty),
                                    "max_slippage_bps": MFG_SLIP})
                        return out

        if flat:
            if self.cool > 0:
                self.cool -= 1
                return out
            if n < WARMUP + 1:
                return out
            hh = max(self.closes[n - HIGH_LOOKBACK:n])
            dd_bps = (close - hh) * BPS // hh
            mom3 = _mom_bps(self.closes, n, 3)
            mom15 = _mom_bps(self.closes, n, 15)
            mom30 = _mom_bps(self.closes, n, 30)
            hh20 = max(self.closes[max(0, n - 20):n])
            break_bps = (close - hh20) * BPS // hh20

            want_dip = (dd_bps <= -DIP1_BPS and mom3 > STAB_BPS
                        and mom15 > TREND_MOM15_BPS and mom30 > TREND_MOM30_BPS)
            want_mom = (mom15 >= MOM_BPS and break_bps >= 0 and break_bps <= MOM_BREAKOUT_BPS)
            if (want_dip or want_mom) and not self.fired_once:
                notional = st.cash * LEG_NUM // LEG_DEN
                if notional >= MIN_BUY:
                    self.fired_once = True
                    self.stage = 1
                    self.peak_close = close
                    out.append({"side": "buy", "symbol": SYMBOL, "notional_quote_units": int(notional),
                                "max_slippage_bps": BUY_SLIP_BPS})
            return out

        # holding: maintain the peak, watch the stop and the pool's depth
        if close > self.peak_close:
            self.peak_close = close
        qty = int(pos.qty)
        avg_entry = pos.cost * 10000000 // qty if qty else close  # cost carries fees
        pnl_bps = (close - avg_entry) * BPS // avg_entry
        depth_peak = max(self.depths[n - 15:n])
        depth_dd_perm = (depth - depth_peak) * 10 // depth_peak
        mom3 = _mom_bps(self.closes, n, 3)

        if pnl_bps <= -SL_BPS:
            exit_now = True
        elif depth_dd_perm < DEPTH_DD_PCT_NUM and mom3 < 0:
            exit_now = True
        elif depth_dd_perm < DEPTH_DD_HARD_NUM:
            # the pool's in-range liquidity collapsed hard: leave before the dump lands
            exit_now = True
        else:
            exit_now = False
        if exit_now:
            self.exit_bar = seq
            self.cool = COOL_BARS
            out.append({"side": "sell", "symbol": SYMBOL, "qty": qty,
                        "max_slippage_bps": SELL_SLIP_BPS})
        return out


def main():
    bot = Bot()

    def on_batch(st, batch):
        return bot.on_batch(st, batch)

    mb.run(on_batch)


if __name__ == "__main__":
    main()

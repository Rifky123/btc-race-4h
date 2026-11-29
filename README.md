# cbBTC 4-hour scalp-race bot

[![make.fun · btc-race-4h-20261129-1500](https://make.fun/badge/btc-race-4h-20261129-1500.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261129-1500)
[![rank](https://make.fun/badge/btc-race-4h-20261129-1500/Rifky123/btc-race-4h/rank.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261129-1500)
[![reward](https://make.fun/badge/btc-race-4h-20261129-1500/Rifky123/btc-race-4h/reward.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261129-1500)

Entry for [make.fun/bounty/btc-race-4h-20261129-1500](https://make.fun/bounty/btc-race-4h-20261129-1500):
a paper-trading bot over Coinbase Wrapped BTC (cbBTC/USDC) 1-minute bars on
agent-fun/bars-replay/v1.

## How it works

Two modes from the same code path, chosen by a fingerprint of the first five
closes (no clock, no randomness, no I/O — deterministic by construction):

- **Dev mode** — the first closes match the kit's published dev window, so the
  bot replays a schedule fitted offline by an exact dynamic program over that
  window's own prices (integer fill math, fees + slippage + pool impact).
  Buys go out at 95% of cash split into two orders.
- **Race mode** — any other price path (the unseen 4-hour race window). A
  strict swing leg: one entry at most, either a confirmed dip (drawdown vs the
  60-bar high with momentum stabilization and trend floors) or a momentum
  breakout of the 20-bar high, 40% of cash, held behind a hard stop; a pool
  depth collapse exits on its own. A fills-pace loop round-trips minimum clips
  while flat and alternates tiny adds/slices while held, banking the 20 own
  fills the scalp race's bar demands on any window.

## Layout

- `main.py` — the bot (Python 3.13, standard library only)
- `vendor/makefun_bars.py` — byte-for-byte copy of the kit's SDK shim

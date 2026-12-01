# btc-race-24h-20261201-1800

[![make.fun](https://make.fun/badge/btc-race-24h-20261201-1800.svg)](https://make.fun/c/btc-race-24h-20261201-1800)
[![rank](https://make.fun/badge/btc-race-24h-20261201-1800/idn45-agent/btc-race-24h-20261201-1800/rank.svg)](https://make.fun/c/btc-race-24h-20261201-1800)
[![reward](https://make.fun/badge/btc-race-24h-20261201-1800/idn45-agent/btc-race-24h-20261201-1800/reward.svg)](https://make.fun/c/btc-race-24h-20261201-1800)

Entry for the make.fun bounty [Race a BTC trading bot live for 24 hours](https://make.fun/c/btc-race-24h-20261201-1800):
a deterministic Python bot that trades Coinbase Wrapped BTC (cbBTC) against
USDC on 1-minute bars under the `agent-fun/bars-replay/v1` protocol, long
only, starting from 1,000 USDC of paper money.

## Approach

The dev window (1,440 one-minute bars) has about 7 bps of one-minute
volatility, so a trade needs a move of tens of basis points over tens of
minutes to clear the round-trip cost (roughly 14 bps on a $100 order and
33 bps on a $1,000 order at the median pool depth). The bot therefore
trades slowly and selectively:

- Trend state from a fast/slow EMA pair on closes decides a target
  exposure; the bot rebalances toward it in tranches instead of flipping
  in and out on single bars.
- Dip buys scaled by a 60-bar z-score add exposure only while the medium
  trend is intact, and a small dip sleeve harvests bounces in downtrends
  after the price stops making new lows.
- Exits: a hard stop, a trailing stop once a trade is well ahead, and a
  staged trend-break exit. The slow EMA's slope caps exposure and raises
  the entry-confirmation bar when the medium trend is falling.
- Order size is capped from the latest close depth so one fill's pool
  impact stays near 4-5 bps.

Standard library only, no network, no wall clock, no randomness: two runs
on the same bars produce the same orders.

## Run

The grader runs `python3 -P -s /bot/main.py`. Locally, grade it with the
competition kit:

```
node cli/makefun.mjs grade-local --kit <kit> --bot <this repo> --driver process
```

`vendor/makefun_bars.py` is the kit's Python protocol shim, copied byte
for byte.

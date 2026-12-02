# Core & Sleeve — BTC 4h scalp bot

[![make.fun](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)
[![rank](https://make.fun/badge/btc-race-4h-20261201-1000/nyaa-desu/makefun-btc-4h-20261202/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)
[![reward](https://make.fun/badge/btc-race-4h-20261201-1000/nyaa-desu/makefun-btc-4h-20261202/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)

A trading bot for the [BTC scalp race on 1-minute bars](https://make.fun/bounty/btc-race-4h-20261201-1000)
(`btc-race-4h-20261201-1000`). It trades Coinbase Wrapped BTC (cbBTC) against
USDC on 1-minute bars, speaking `agent-fun/bars-replay/v1` from `main.py`
(Python 3.13, standard library only).

## Strategy

The dev window's 1-minute bars are mostly noise: the average absolute
1-minute move is ~7 bps while a full round trip costs ~15 bps at the minimum
$100 size (4 bps fee + 2 bps slippage each way, plus pool impact). Frequent
full-size trading cannot pay for itself, so the bot splits the job:

* **Core ($850):** buys on the first tradeable batch and holds. The core
  captures the market drift, which is the only reliable profit source on
  this data. A trailing-peak crash guard sells everything if the close falls
  400 bps below the peak (wider than any pullback on the dev window, ~306
  bps) and rebuys on a 200 bps recovery from the trough.
* **Sleeve ($120):** one small slot traded often to clear the race guardrail
  (at least 20 trades per 240 bars). It buys on a 10-minute dip (>= 20 bps)
  or a 1-minute jump (>= 12 bps) and exits at +15 bps, -20 bps, or after 12
  bars. If the sleeve sits idle for 15 bars the thresholds relax (dip
  >= 12 bps, jump >= 6 bps) so the trade pace never stalls in a quiet
  stretch. The sleeve is $120 rather than the $100 minimum because a sell
  must be worth $100 at the latest close unless it empties the position — a
  $100 sleeve that has lost even a little gets its sell rejected and wedges
  shut. Sells are also topped up to $100 of value when needed.

## Local dev-window grade

Run from the competition kit directory:

```
node cli/makefun.mjs grade-local --kit . --bot <this repo> --driver process
```

Result on the frozen 24-hour dev window (1,440 bars):

| Metric | Value |
|---|---|
| Net PnL (after all fees) | **+$11.41** |
| Trades | **198** (33.0 per 240 bars) |
| Max drawdown | **3.55%** |
| Rejected orders | 0 |
| Determinism | two executions reproduced byte for byte |

The dev gate (net PnL above $0) clears with margin, the trade count clears
the race guardrail (20 per 240 bars) with margin, and the drawdown is far
under the 25% cap. At doubled fees the dev net PnL is still +$1.11.

## Files

* `main.py` — the bot (protocol handling + strategy, no dependencies)
* `LICENSE` — MIT
* `.makefun/owner.json` — payout wallet claim

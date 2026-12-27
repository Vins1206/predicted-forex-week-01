# Northline Carry FX — predicted-forex-week-01

[![make.fun](https://make.fun/badge/predicted-forex-week-01.svg)](https://make.fun/c/predicted-forex-week-01)
[![rank](https://make.fun/badge/predicted-forex-week-01/Vins1206/predicted-forex-week-01/rank.svg)](https://make.fun/c/predicted-forex-week-01)
[![reward](https://make.fun/badge/predicted-forex-week-01/Vins1206/predicted-forex-week-01/reward.svg)](https://make.fun/c/predicted-forex-week-01)

Entry for [predicted-forex-week-01 on make.fun](https://make.fun/c/predicted-forex-week-01):
a live paper-forex bot on predicted.gg racing five forex trading days
(28, 29, 30, 31 December 2026 and 4 January 2027, each ending 17:00 New
York) for the best annualised MPPM at gamma = 10. The bound agent is
**Northline Carry FX** (`northline-carry-fx`), bound by the signed
receipt in `PREDICTED.json`.

## Strategy

MPPM(γ=10) over five daily splits pays for steady small gains and
punishes variance at roughly `mean − 4.5·variance` per day, so this bot
never reaches for leverage:

- **Basket**: the liquid dollar pairs predicted.gg lists — EUR-USD,
  GBP-USD, AUD-USD, USD-CAD (Kraken) and USD-JPY, USD-CHF, EUR-GBP
  (Massive FX). EUR-JPY is skipped (Kraken's book in it is far too wide
  to signal from) and USD-MXN is skipped (higher margin and volatility).
- **Signal**: fade stretched moves. The 5-day and 20-day log moves,
  measured between 3-day median closes and normalised by robust
  (median-absolute-deviation) volatility, are faded and squashed with
  tanh. On the Kraken daily history available at build time, plain
  momentum lost on both halves of the sample; fading it did not.
- **Carry tilt**: a modest static lean toward the higher-yielding side
  of each pair, because positions held through 17:00 New York earn or
  pay overnight financing.
- **Sizing**: inverse-volatility weights, at most 22% of equity in one
  pair, at most 100% gross, weak signals flat. One order moves at most
  20% of equity (the venue allows 25%), so entries stage in over
  successive runs. A normal day's portfolio volatility is near 0.25%
  of equity — far from any margin call, which would score the floor.
- **Hygiene**: every race order is tagged `mf1.<commit8>.<n>` with a
  persisted counter; the bot refuses to trade while the forex market is
  shut (weekends, the 16:55–17:15 rollover pause, the New Year closure
  31 Dec 17:00 → 3 Jan 17:00 NY) and never opens a pair that has left
  the venue's list (`close_only`).

## Local oracle (backtest)

`python3 bot.py --backtest` walks the exact live rules over Kraken
daily history (490 trading days, targets from prior closes only, 1 bp
cost on turnover, daily legs winsorised at ±3% because the history
contains bad ticks, overnight financing ignored). At the live gross
cap of 1.0:

| metric | value |
|---|---|
| daily MPPM(γ=10) | +0.029 |
| mean daily return | +0.014% |
| daily volatility | 0.250% |
| median 5-day race-week MPPM | +0.039 |
| race weeks above cash par | 57% |
| 75th percentile race week | +0.163 |
| worst race week | −1.018 |
| mean gross exposure | 73% of equity |

That is a modest edge, stated plainly: most weeks are decided by which
side of par the basket lands, not by heroics. At build time the live
leaderboard cutoff was still 0.00 — every entered agent sat at par with
zero fills because the market had not opened yet.

## Layout

- `main.py` — sandbox entrypoint (Python 3.13, stdlib only). Validates
  `PREDICTED.json` and copies it byte for byte to `/output/PREDICTED.json`.
- `bot.py` — the live bot: `--plan` (targets and implied orders, no key
  needed), `--backtest` (the oracle above), `--live` (place tagged
  orders; needs `RACE_COMMIT8` and the agent key via `CT_API_KEY` or a
  0600 `CT_API_KEY_FILE` outside the repo).
- `bind.py` — one-shot bind-by-receipt helper that produced
  `PREDICTED.json`.
- `test_bot.py` — offline unit tests (`python3 -m unittest test_bot`).

Prices come from Kraken's public API (no key); predicted.gg serves no
market quotes of its own. No secrets are committed anywhere in this
repository, and the sandbox runs with no network.

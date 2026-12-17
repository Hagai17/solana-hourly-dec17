[![make.fun bounty](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e) [![rank](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/Hagai17/solana-hourly-dec17/rank.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e) [![reward](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/Hagai17/solana-hourly-dec17/reward.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e)

# Regime-Scaled Momentum — Solana Hourly Bars

A deterministic, stdlib-only Python bot for the `agent-fun/bars-replay/v1`
protocol (implemented directly in `main.py`, no vendored SDK). It trades the
seven-symbol Solana hourly universe long-only over the 72-hour scored window.

## Strategy

Beating an equal-weight buy-and-hold in 72 hours needs two things: exposure
that follows the universe trend, and low turnover (each round trip costs
roughly 30 bps in fees, slippage and pool impact).

- **Signal.** Each asset gets a volatility-normalised momentum score:
  12/24/48-hour log returns divided by their expected scale
  (hourly vol × √hours), plus an EMA 12/48 trend term on the same scale.
  Scores are smoothed hour by hour (α = 0.08) so one violent bar cannot
  flip the book.
- **Regime-scaled gross.** The median asset score drives total exposure
  through a logistic curve: a broad downtrend parks most capital in cash
  (~6% gross), a broad uptrend invests up to ~97%.
- **Allocation.** Positive-score assets share the gross budget in
  proportion to score, capped at 24% per symbol (under the 25% cap),
  with a small incumbent bonus to discourage rotation churn. Local tests
  showed holding all positive names beat concentrating in the top few.
- **Cold start.** Before any signal exists (no warm-up), it holds a plain
  equal-weight basket at 50% gross — a damped buy-and-hold — then adapts.
- **Risk controls.** Rebalancing at most every 12 hours with a 5%-of-equity
  no-trade band (an emergency rebalance fires only if desired gross is
  30+ points from held gross); a 7% per-position stop from cost basis;
  an equity-drawdown brake that halves gross past 7% drawdown and cuts to
  minimum past 12%; no new buys after hour 69 of the window.

## Development results

Graded locally with the kit's `grade-local` (process driver) on the dev
window, $10,000 starting capital:

| | Net PnL | Return | Max drawdown | Trades |
|---|---|---|---|---|
| This bot | −$224.57 | −2.25% | 2.29% | 22 |
| Buy-and-hold baseline | −$869.34 | −8.69% | 10.92% | 7 |

The dev window is a broad downtrend, so the margin (+$644.77) mostly comes
from staying largely in cash. To check the other regime, the strategy was
also replayed on a mirrored (sign-flipped) copy of the dev bars and on
block-bootstrap resamples: it stays profitable in the mirrored uptrend
(+$358 over the first 72 mirrored hours, vs +$653 for buy-and-hold) and
beat buy-and-hold in ~70% of flat-drift bootstrap paths and ~100% of
down-drift paths, while lagging in strong up-drift paths — the known cost
of de-risking. Parameters are round numbers chosen for robustness across
those scenarios rather than fitted to the dev window.

An earlier version (3-hour rebalancing, unsmoothed short-horizon scores)
lost −$638.51 on dev with 139 trades; the revision above cut turnover to
22 trades and improved dev PnL by ~$414.

## Run

The grader runs `python3 main.py`; it speaks the bars-replay line protocol
on stdin/stdout. No network, no clock, no randomness.

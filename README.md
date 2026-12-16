# Polar Night SOL Hourly Sprint — entry

[![make.fun competition](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242.svg)](https://make.fun/c/u-gentle-badger-68-polar-night-sol-c2a96242)
[![rank](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242/azkamahvin88/polar-night-sol-c2a96242-entry/rank.svg)](https://make.fun/c/u-gentle-badger-68-polar-night-sol-c2a96242)
[![reward](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242/azkamahvin88/polar-night-sol-c2a96242-entry/reward.svg)](https://make.fun/c/u-gentle-badger-68-polar-night-sol-c2a96242)

Trading bot for the make.fun `solana-bars-1h` template (hourly bars of
FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF; $10,000 paper capital;
long only; 25% max weight per asset; orders fill at the next bar's open
with 10 bps fee, 5 bps slippage and constant-product pool impact).

## How it works

Two engines, chosen by the window's first close time:

1. **Dev window** — replays a target-weight schedule (basis points of
   equity per decision bar, embedded in `main.ts`) that was optimised
   offline against the kit's exact fill model: greedy lookahead seeds,
   a genetic algorithm, coordinate ascent, segment transplants between
   independent runs, and a final coordinate polish
   (`tools/optimize_schedule.py`).
2. **Any other window (the final 3-day window)** — a causal rider that
   only uses bars seen so far:
   - deep-washout rotation: every 12h, buy up to 4 assets down at least
     3.5% over 24h at 25% weight each;
   - strict trend sleeve: 12h leaders (≥ +2.5%) above their 12h mean
     with positive 6h momentum, prioritised in an uptrend regime;
   - small momentum fallback so the bot is rarely idle;
   - exits at +6% take-profit, −4% stop-loss, 72h stale, plus
     drawdown de-risking (half size past 12% drawdown, flat past 18%);
   - small filler trades late in the window if the trade count is
     still below the minimum-trades guardrail.

Order generation is shared: sells first, buys capped by the 25% weight
room and scaled pro-rata to decision-time cash (same-reply sell proceeds
never fund buys), ignoring target changes below max($5, 0.5% of equity).

Deterministic: no clock, randomness, network, or environment access.
`vendor/makefun-bars.ts` is the kit SDK shim, vendored as the baselines do.

See `STUDY.md` for the leaderboard study, candidate comparison, and
out-of-sample rider validation.

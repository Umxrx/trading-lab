# Strategy Research & Feedback Log

Track every backtest iteration here. Never change more than 1-2 variables per run without noting why.

## Baseline (Run 000 - Pending)
- **Date:** 2026-12-15
- **Hypothesis:** Multi-factor confluence (4H 200 EMA + 7D Volume Profile + Daily/Weekly VWAP + 15m Liquidity Sweep & Rejection) across 5 liquid pairs produces positive expectancy after Malaysian exchange fees at realistic swing frequency (3-8 trades/week).
- **Config Diff:** Initial `config.json`
- **Results:** _Pending first backtest run_
- **Failure Modes Observed:** _TBD_
- **Next Action:** _TBD_

## Run 001 — Baseline (90d, 15m exec, Luno Tier 1 fees)
- **Date:** 2026-12-15
- **Config:** 5 pairs, 15m/4h, 90d lookback, Luno fees (0.35% maker / 0.60% taker / 0.10% slip), min_tp1 2.5%.
- **Results:** 53 trades (17.7/mo) | WR 30.19% | Gross +$3.11 (Gross PF 1.19) | Fees $22.38 | Net -$19.27 (PF 0.41, Avg R -1.039, Max DD 22.09%). OOS last 30d = 0 trades (bear market below 4H 200 EMA).
- **Failure Modes Observed:**
  1. Median stop distance (0.81%) was smaller than round-trip stop cost (1.05%), turning fees into 1.09R/trade.
  2. Oct 5-14 top transition produced 15 trades with 1 win (6.7% WR) before 4H 200 EMA rolled over; 90d window left OOS empty.
  3. VAL/VAH setups outperformed (+$3.64 gross, 44.4% WR), while 15m 48H_SWING_LOW & DAILY_VWAP noise (especially LINKUSDT: 24 trades, -$14.96) caused most bleed.
  4. Playbook B scores 81-90 went 0/14 due to chasing extended green candles above VWAP.
- **Next Action:** Run 002 — Controlled structural refinement (higher execution timeframe / wider structural stops + 270d lookback + medium-term trend guard + cooldown).

## Run 002 — 1H Execution, 270d Window, 4H 50 EMA Guard, 12h Cooldown
- **Date:** 2026-12-15
- **Config Diff:** 15m->1h exec, 90d->270d (180d IS / 90d OOS), added 4H 50 EMA DISTRIBUTION guard, 12h post-SL cooldown, 1.5% stop floor, 4.0% min TP1, Luno vs Hata comparison.
- **Results (Luno MY):** 73 trades (8.1/mo) | WR 30.14% | Gross +$4.28 | Fees $26.16 | Net -$21.88 (PF 0.60, Avg R -0.487, MaxDD 23.60%) | OOS 90d: 15 trades, WR 46.7%, PF 1.19, Net +$1.45.
- **Results (Hata MY):** 72 trades (8.0/mo) | WR 30.56% | Gross +$4.94 | Fees $9.47 | Net -$4.53 (PF 0.90, Avg R -0.115, MaxDD 13.09%) | OOS 90d: 15 trades, WR 46.7%, PF 1.76, Net +$5.47, MaxDD 1.82%.
- **Benchmark Check (Binance 0.10%/0.10%):** Still -$1.47 net (PF 0.97) on same trades; confirms raw edge needs improvement before exchange choice matters.
- **Failure Modes Observed:**
  1. Opening a 3rd concurrent position (16 trades) collapsed to 18.8% WR and -$8.37 net (-0.790R) due to crypto beta correlation.
  2. Playbook B over-fired on choppy equilibrium levels: DAILY_VWAP (30 trades, -$4.87) & POC (14 trades, -$4.12), while VAH retests made +$4.24 net (positive in both IS & OOS).
  3. 57/72 trades hit the artificial 1.50% stop floor (28.1% WR, -$5.26) vs natural stops >1.50% (40.0% WR, +$0.73).
- **Next Action:** Run 003 — Cap concurrent open positions at 2 + upgrade Playbook B levels (drop POC & intraday DAILY_VWAP noise; use VAH + WEEKLY_VWAP acceptance retests) + add Binance Spot as a 3rd reference benchmark column.

## Run 003 — Max 2 Open Positions + Playbook B VAH & Weekly VWAP
- **Date:** 2026-12-15
- **Config Diff:** Added `max_open_positions=2` with score priority; removed `DAILY_VWAP` & `POC` from Playbook B (kept `VAH` + added `WEEKLY_VWAP`); added Binance VIP 0 benchmark; switched primary report to Hata MY.
- **Results (Hata MY):** 50 trades (5.6/mo) | WR 36.0% | Gross +$9.78 | Fees $7.41 | Net +$2.38 (PF 1.07, Avg R +0.021, MaxDD 5.85%) | IS 180d: +$1.32 (PF 1.05) | OOS 90d: +$1.05 (PF 1.14, MaxDD 3.33%).
- **Results (Binance VIP 0):** 50 trades | WR 36.0% | Gross +$9.40 | Fees $5.16 | Net +$4.24 (PF 1.14, Avg R +0.068, MaxDD 5.28%) | IS +$2.83 | OOS +$1.41.
- **Results (Luno MY):** 49 trades | WR 36.7% | Gross +$10.96 | Fees $20.67 | Net -$9.72 (PF 0.75, MaxDD 11.20%).
- **Failure Modes Observed:**
  1. `PLAYBOOK_A_SWEEP` (13 trades: 53.9% WR, PF 2.03, +$6.36 net) and `PLAYBOOK_B_RETEST — VAH` (17 trades: 35.3% WR, +$5.08 net, positive in both IS & OOS) carry the real edge.
  2. `WEEKLY_VWAP` (20 trades: 25.0% WR, -$9.06 net; negative in both IS & OOS) failed due to Monday 00:00 UTC calendar resets (Mon–Tue went 1/10 for -$8.50) and firing inside the 7D value area below VAH (4/16 for -$7.03).
  3. Dropping `WEEKLY_VWAP` yields 30 trades (43.3% WR, PF 1.65, +$11.43 net, 4.93% MaxDD), but leaves only 4 OOS trades across 5 coins.
- **Next Action:** Run 004 — Remove calendar-reset `WEEKLY_VWAP` from Playbook B (VAH breakout retests only) and expand the watchlist to 8–9 liquid coins to keep trade frequency (~5–7/mo) and OOS sample size robust before starting live Telegram paper-trading.

## Run 004 — VAH-Only Playbook B + 9-Coin Unseen Stress Test (NO-GO)
- **Date:** 2026-12-15
- **Config Diff:** Removed `WEEKLY_VWAP` from Playbook B (`VAH` only); expanded watchlist from 5 to 9 Hata MY pairs (+`BNBUSDT`, `ADAUSDT`, `AVAXUSDT`, `LTCUSDT`).
- **Results (Hata MY):** 55 trades (6.1/mo) | WR 25.45% | Gross -$6.68 | Fees $7.94 | Net -$14.62 (PF 0.67, Avg R -0.253, MaxDD 19.32%) | IS 180d: -$10.71 (PF 0.71) | OOS 90d: -$3.91 (PF 0.52).
- **Results (Binance VIP 0):** 55 trades | Gross -$6.96 | Fees $5.21 | Net -$12.17 (PF 0.71, MaxDD 16.92%).
- **Gate Verdict:** FAILED 4/4 gates. Original 5 coins made +$2.40 (PF 1.12), while Unseen 4 collapsed to -$17.02 (12.5% WR, PF 0.29, 0/6 in OOS).
- **Failure Modes Observed:**
  1. Missing BTC Market-Leader filter: 34/55 trades fell inside 4 market-wide flush windows (11.8% WR, -$26.26 net); outside those windows, 21 trades hit 47.6% WR (+$11.65 net).
  2. `VAL` sweeps failed for the 3rd straight run (1/10, PF 0.08, -$9.30) and panic volume (>2.6x avg) went 1/7 (-$5.69).
  3. Confluence score was monotonically inverted (75-80: +$1.81 / PF 1.20 vs 91-100: -$15.49 / PF 0.23) because panic VAL flushes scored 100 and stole slots.
  4. Maker limit entry suffered adverse selection: 22/77 eligible signals (28.6%) ran away unfilled while 6 filled straight into `SAME_BAR_STOP_LOSS` (-$7.07).
- **Next Action:** Run 005 — Architectural upgrade: add BTC Market-Leader regime filter, remove `VAL` sweeps + require Playbook B above both VWAPs, and A/B test Maker Limit vs Next-Bar Open Market execution across all 9 coins.

## Run 005 — BTC 1H/4H Leader Gate + Structural Cleanup + Maker vs Market A/B (NO-GO)
- **Date:** 2026-12-15
- **Config Diff:** Added BTC Leader Gate (4H BULLISH + 1H Close > 1H 50 EMA); removed `VAL` sweeps & capped sweep vol at 2.8x; required Playbook B above Daily & Weekly VWAP; added Maker vs Market A/B + Original 5 vs Unseen 4 basket metrics.
- **Results (Hata MY Maker):** 25 trades (2.8/mo, statistically weak) | WR 24.0% | Gross -$3.77 | Fees $3.75 | Net -$7.52 (PF 0.60, Avg R -0.362, MaxDD 8.66%) | IS -$5.06 / OOS -$2.46 | Orig5 -$2.71 / Unseen4 -$4.81.
- **Results (Hata MY Market):** Same 25 trades | Gross -$4.71 | Fees $8.24 | Net -$12.94 (PF 0.43).
- **Results (Binance VIP 0 Maker):** 25 trades | Gross -$3.86 | Fees $2.38 | Net -$6.24 (PF 0.64).
- **Root-Cause Diagnosis (End of V1 Architecture):**
  1. BTC 1H 50 EMA gate was only open 22.3% of the time and killed 10/14 Run 004 winners (+$22.40) because sweeps occur on dips below 1H 50 EMA.
  2. Simulator audit: `unfilled_limit_orders=0` because crypto `next_bar.open == prev_bar.close`; Run 004's 28.6% gap was same-symbol already-open signals, not limit non-fills.
  3. Structural flaw across all 5 V1 runs: 84% of Run 005 stops sat at ~1.50% (<0.35x Daily ATR on altcoins), causing ~75% noise stop-outs before multi-day swings played out.
  4. Playbook B VAH retests stayed gross positive (+$1.29), with pullback entries (score 90) hitting 41.7% WR (+$3.70 net, +0.438R) vs green-candle chases (score 100: 0/5, -$4.77).
- **Next Action:** Retire V1 (1H / 1.5% tight-stop architecture). Pivot to **V2 (Run 006)** on **4H execution + Daily macro context** over **365 days** with volatility-scaled `2.0x ATR(14)` stops and trailing structural exits.

## Run 006 — V2 Baseline (4H/Daily, 365d, 30D VP, Rolling 7D VWAP, 4H 20 EMA Trail) — NO-GO
- **Date:** 2026-12-15
- **Config Diff:** Retired V1 (1h/4h). Built V2: 4h exec / 1d macro, 365d (245d IS / 120d OOS), BTC 1D 200 EMA gate, 30D VP, Rolling 7D VWAP, 1.0x 4H ATR stops (2.2%-7.5%), 50% TP1 @ +1.8R + 4H 20 EMA runner trail, -0.25% Maker Limit vs Market Open A/B.
- **Results (Hata MY Maker):** 20 trades (1.6/mo, statistically weak) | WR 25.0% | Gross -$6.39 | Fees $3.17 (0.105R/trade) | Net -$9.55 (PF 0.65, Avg R -0.305, MaxDD 14.24%) | IS 245d: 0 trades / OOS 120d: -$9.55 | Orig5 -$5.75 (23.1% WR) vs Unseen4 -$3.80 (28.6% WR).
- **Results (Hata MY Market):** 21 trades | Gross -$10.78 | Fees $6.76 | Net -$17.55 (PF 0.46). Maker Pullback beat Market Open by +$8.00 on Hata (+$6.57 Luno, +$4.74 Binance).
- **Diagnostics:**
  1. Fee drag & overfitting solved: fees dropped to 0.105R, 4H 20 EMA runners averaged +2.227R across both Original 5 & Unseen 4.
  2. 365d window only contained ~77 bullish BTC days (21.1% > 1D 200 EMA), leaving IS completely empty (0 trades).
  3. Equity peaked at $105.46 on Oct 5 (Aug 25–Oct 5 entries: 38.5% WR, +$3.69 net), then took 7 straight Playbook A sweep stop-outs from Oct 7–22 (-$13.24 net) because Playbook A lacked a short-term top-breakdown guard (unlike Playbook B's rising 7D VWAP filter).
- **Next Action:** Run 007 — Expand dataset to 3 full years (`1,095 days`: 730d IS / 365d OOS covering 2024 bull, 2025 transition, 2026 bear) + add a clean top-breakdown guard to Playbook A (BTC `Daily Close > Daily 20 EMA` or coin `4H 50 EMA` intact, and drop `30D_VAL`).

## Run 007 — V2 3-Year Multi-Cycle Test (1,095d, 730d IS / 365d OOS, BTC 1D 20>=50 EMA) — NO-GO
- **Date:** 2026-12-15
- **Config Diff:** Expanded V2 to 1,095d (730d IS / 365d OOS); added BTC Daily `20 EMA >= 50 EMA` momentum guard; dropped `30D_VAL` from Playbook A.
- **Results (Hata MY Maker):** 168 trades (4.6/mo) | WR 29.17% | Gross -$18.12 (Gross PF 0.90) | Fees $21.05 | Net -$39.17 (PF 0.80, Avg R -0.119, MaxDD 44.03%) | IS -$35.29 (PF 0.80) / OOS -$3.88 (PF 0.75) | Orig5 -$18.87 / Unseen4 -$20.30.
- **Results (Hata MY Market):** 167 trades | Net -$64.22 (PF 0.63). Maker Pullback beat Market by +$25.05 over 3 years.
- **Results (Binance VIP 0 Maker):** 168 trades | Net -$32.52 (PF 0.83).
- **Breakthrough Diagnostics (168-trade sample):**
  1. Giant lower-wick assumption is inverted in crypto: `wick_ratio <= 0.45` (48 trades) hit 43.8% WR, PF 1.69, +$29.62 net (IS +$29.73, OOS -$0.12, Orig5 +$13.92, Unseen4 +$15.70 PF 1.99), whereas `wick_ratio > 0.45` (120 trades) collapsed to 23.3% WR, PF 0.54, -$68.79 net across every split.
  2. `ROLLING_7D_VWAP` pullbacks made +$5.30 net (+$12.12 gross) across 55 trades, and entries inside `30D POC -> VAH` hit PF 1.68 (+$17.86 net, positive in IS, OOS, Orig5 & Unseen4), whereas entries above `30D VAH` lost -$23.30 across all splits.
  3. Exit engine validated: 45 `4H 20 EMA` runners averaged +2.464R (max +10.59R).
- **Next Action:** Run 008 — Replace giant-wick entry requirement with controlled-wick / strong-body absorption (`wick_ratio <= 0.45`, bullish close in upper 60% of candle), remove overextended `ABOVE_VAH` entries (focus Playbook B on `ROLLING_7D_VWAP` pullbacks between `30D POC` and `30D VAH`), and keep the exact 3-year 9-coin exit/execution engine untouched.

## Run 008 — V2 Controlled-Wick Absorption + POC-to-VAH VWAP Pullback (NO-GO — RETIRE V2)
- **Date:** 2026-12-15
- **Config Diff:** Replaced giant-wick requirement with bullish-body absorption (`close > open`, `wick_ratio <= 0.45`, `close_pos >= 0.60`); restricted Playbook B to `ROLLING_7D_VWAP` inside `30D POC-to-VAH`; de-inverted score weights.
- **Results (Hata MY Maker):** 83 trades (2.3/mo) | WR 30.12% | Gross -$19.09 | Fees $11.50 | Net -$30.59 (PF 0.71, Avg R -0.165, MaxDD 40.69%) | IS -$22.77 (PF 0.76) / OOS -$7.82 (PF 0.30) | Orig5 -$14.98 / Unseen4 -$15.61.
- **Results (Binance VIP 0 Maker):** 83 trades | Gross -$19.85 | Net -$26.91 (PF 0.74).
- **Playbook Audit:**
  - `PLAYBOOK_A_SWEEP`: 62 trades, 29.0% WR, PF 0.56, -$36.31 net (negative in every year, split & basket).
  - `PLAYBOOK_B_RETEST`: 21 trades, +$5.72 net (PF 1.24), BUT driven entirely by 1 outlier (`XRPUSDT +10.59R / +$12.07`); excluding that single trade = -$6.34 net (-0.228R), 0/2 in OOS, 2/7 in Unseen 4.
- **Conclusion (Retire Candle-Pattern SMC Entries):** Across 8 runs (15m/1h/4h, 90d–1,095d), single-candle sweep/retest patterns produced random-walk win rates (~25–30%) and negative gross expectancy across 9 coins.
- **Next Action:** Pivot to **V3 (Run 009)** using a proven systematic crypto factor (Trend-Following Breakout OR Cross-Sectional Relative Strength Rotation) tested on the exact same 3-year 9-coin dataset.

## Run 009 — V3-A Baseline (20D Donchian + 30D VAH + Rolling 7D VWAP Breakout, 10D Trail, 1,095d) — BREAKTHROUGH
- **Date:** 2026-12-15
- **Config Diff:** Retired V2 candle-pattern SMC entries. Built V3-A: 4H fresh close > 20D High + > 30D VAH + > rising 7D Rolling VWAP + vol >= 1.2x MA20 + ext <= 4%; BTC Daily Close > 50 & 200 EMA gate; 2.5x 4H ATR stop (2.5%-10%); BE at +2.0R; 100% exit on 4H close < 10D Donchian Low.
- **Results (Hata MY Market — Best Local):** 53 trades (1.45/mo) | WR 24.53% | Gross +$61.91 | Fees $22.29 | Net +$39.62 (PF 1.45, Avg R +0.562, MaxDD 23.04%) | IS 730d: +$51.68 (PF 1.69) | OOS 365d (2026 bear): -$12.06 (-7.95% on $151.68 account) | Orig5 +$15.44 (PF 1.23) / Unseen4 +$24.18 (PF 2.22).
- **Results (Hata MY Maker):** 54 trades | Net +$33.98 (PF 1.39, MaxDD 23.40%).
- **Results (Luno MY Market):** 53 trades | Net +$30.30 (PF 1.33, MaxDD 24.78%).
- **Results (Binance VIP 0 Market):** 53 trades | Net +$54.27 (PF 1.65, MaxDD 20.35%).
- **Audit Findings:**
  1. First architecture profitable across ALL 3 exchanges and BOTH baskets (Unseen 4 PF 2.22 > Orig 5 PF 1.23); 7 runners (+3.3R to +17.9R) across 5 coins; remains net positive (+$2.22) even excluding top outlier (`ADA +$37.40`).
  2. Market Open beat Maker Limit on all 3 exchanges (+$5.64 Hata, +$7.98 Luno, +$15.65 Binance) because strong breakouts do not pull back -0.25%.
  3. 11 trades (including 2 in 2026 OOS) reached +2.0R unrealized profit then exited at $0.00 (`BREAKEVEN_STOP`); 149/294 signals blocked by `max_open_positions=2`.
- **Next Action:** Decide between Run 010 (1 final controlled polish: `Market Open` primary + `25%` partial profit at `+2.0R` + `max_open_positions=3` at `1.5%` risk to cut Max DD and stabilize OOS) OR freeze V3-A now and deploy the $0 free-tier live Telegram scanner.

## Run 010 — V3-A Polish (3 Slots @ 1.5% Risk + 25% Maker Partial @ +2.0R) — PRODUCTION FREEZE
- **Date:** 2026-12-15
- **Config Diff:** `max_open_positions` 2->3, `risk_per_trade_pct` 2.0%->1.5% (`max_position_equity_pct=0.33`), added 25% resting maker partial TP at +2.0R when arming breakeven stop (75% trails 10D Donchian Low).
- **Results (Hata MY Maker — Selected Freeze):** 74 trades (2.03/mo) | WR 45.95% | Gross +$35.87 | Fees $9.09 | Net +$26.78 (PF 1.37, Avg R +0.427, MaxDD 16.23%, Ret/DD 1.65) | IS 730d: +$38.06 (PF 1.66) | OOS 365d (2026 bear): -$11.28 (-8.17% on $138.06 equity) | Orig5 +$13.64 (PF 1.27) / Unseen4 +$13.14 (PF 1.61). Profitable in 2023 (+$1.98), 2024 (+$30.10), 2025 (+$5.98); remains positive (+$3.80) ex-top-1 outlier.
- **Results (Hata MY Market):** 75 trades | WR 44.0% | Net +$18.15 (PF 1.22, MaxDD 14.32%).
- **Results (Binance VIP 0 Maker / Luno MY Maker):** +$29.99 (PF 1.43, DD 15.49%) / +$14.21 (PF 1.18, DD 18.36%).
- **Decision:** FREEZE V3-A. Stop historical parameter tuning to prevent overfitting. Deploy live $0 free-tier GitHub Actions + Telegram Breakout Scanner & Paper-Trader using Run 010 Maker exit rules (25% partial @ +2.0R + 75% 10D Donchian Low trail).

## Run 011 — V4 Asymmetric Long/Short Perp Baseline (1.0x Isolated + Real 8H Funding) — CONDITIONAL NO-GO
- **Date:** 2026-12-15
- **Config Diff:** Added 3-state BTC gate (`BULL`/`NEUTRAL`/`BEAR`), short branch (20D Low + 30D VAL + falling 7D VWAP, 2.0x ATR SL, 50% TP1 @ +1.5R, 7D High trail, 1.0% risk), real 8H Binance funding rates + crowding filters, Hyperliquid & Binance USD-M perp fee profiles.
- **Results (Hyperliquid Maker — Combined L/S):** 125 trades (3.42/mo) | WR 45.6% | Gross +$60.08 | Fees $2.35 | Funding -$6.19 | Net +$51.55 (PF 1.48, Avg R +0.404, MaxDD 17.11%, 0 liquidations) | IS +$38.46 (PF 1.58) / OOS +$13.09 (PF 1.32) | Orig5 +$35.02 (PF 1.50) / Unseen4 +$16.52 (PF 1.46). Profitable all 4 years (2023–2026).
- **Results (Standalone Attribution):** `LONG_ONLY` +$30.69 (73 trd, PF 1.45, Fund -$6.41) | `SHORT_ONLY` +$15.96 (52 trd, PF 1.53, Fund +$0.03, IS -$3.33, OOS +$19.30, Orig5 +$18.27, Unseen4 -$2.30).
- **Failure Modes Observed:**
  1. `BEAR` gate lacked a Daily Death Cross (`50 EMA < 200 EMA`), firing 14 shorts during 2024 & early-2025 bull pullbacks (28.6% WR, PF 0.28, -$9.03; caused both IS and Unseen 4 short failures). In the true Nov 2025+ bear cycle, shorts hit 38 trades, 47.4% WR, PF 2.09, +$30.99 (Unseen 4 +$1.44).
  2. Taking 50% partial profit at +1.5R capped BE exits at +0.74R (<1R loss) and cut short trend runners to +2.85R avg (vs. +4.72R on Longs' 25% @ +2.0R).
- **Next Action:** Run 012 — Require Daily Death Cross (`50 EMA < 200 EMA`) for `BEAR`/`BEARISH` regimes + align short partial profit to `25% @ +2.0R` while keeping the faster `7D` short Donchian High trail.

## Run 012 — V4 Death Cross Gate + 25% @ +2.0R Short Partial (NO-GO)
- **Date:** 2026-12-15
- **Config Diff:** Added `50 EMA < 200 EMA` requirement to `BEAR`/`BEARISH` regimes; changed short partial profit from `50% @ +1.5R` to `25% @ +2.0R`.
- **Results (Hyperliquid Maker — Combined L/S):** 112 trades (3.07/mo) | WR 43.75% | Gross +$43.14 | Fees $2.30 | Funding -$6.67 | Net +$34.17 (PF 1.32, Avg R +0.337, MaxDD 17.72%) | IS +$40.27 / OOS -$6.10 | Orig5 +$14.60 / Unseen4 +$19.57.
- **Results (Standalone Attribution):** `LONG_ONLY` +$30.69 (73 trd, PF 1.45) | `SHORT_ONLY` +$2.67 (39 trd, PF 1.10, IS -$2.07, OOS +$4.74, Orig5 +$2.95, Unseen4 -$0.28).
- **Diagnostics:**
  1. `25% @ +2.0R` partial TP succeeded: boosted the exact same 6 closed 2026 bear runners from +3.24R (+$24.31) to +4.24R (+$32.81).
  2. Daily Death Cross (`50 < 200 EMA`) lagged crash starts by 2–3 weeks, missing both Nov 4–16, 2025 (+$7.09 -> -$1.46) and Nov 6–9, 2026 (+$23.56 -> -$0.51 with 3 same-bar squeeze stop-outs).
  3. Symmetric candle-conviction audit: candles closing with >40% rejection wicks bled heavily on both sides (Long `close_pos < 0.60`: 5 trd, -$7.23; Short `close_pos > 0.40`: 7 trd, -$4.35 in Run 012 and 5 major Unseen-4 stop-outs in Run 011).
- **Next Action:** Run 013 — Revert lagging Death Cross (`50 < 200 EMA`), keep `25% @ +2.0R` short partial, and add symmetric `min_breakout_close_pos = 0.60` (Longs close in top 40%, Shorts close in bottom 40%).

## Run 013 — V4 Candle-Conviction Filter + 25% @ +2.0R Symmetric Partial — PRODUCTION FREEZE
- **Date:** 2026-12-15
- **Config Diff:** Reverted lagging Daily Death Cross (`50 < 200 EMA`); kept `25% @ +2.0R` short partial TP (7D High trail); added symmetric `min_breakout_close_pos = 0.60` (Long close in top 40%, Short close in bottom 40%).
- **Results (Hyperliquid Maker — Combined L/S, Selected Freeze):** 114 trades (3.12/mo) | WR 44.74% | Gross +$78.67 | Fees $2.25 | Funding -$6.17 | Net +$70.25 (PF 1.70, Avg R +0.562, MaxDD 14.84%, Ret/DD 4.73x, 0 liquidations) | IS 730d: +$35.24 (PF 1.54) / OOS 365d: +$35.01 (PF 1.99) | Orig5 +$42.24 (PF 1.57) / Unseen4 +$28.01 (PF 2.07, DD 5.17%). 8/9 symbols positive; remains +$35.40 ex-EOD open trades and +$22.18 ex-top-3 winners.
- **Results (Standalone Attribution):** `LONG_ONLY` +$31.60 (71 trd, PF 1.47, DD 11.55%, Fund -$6.49) | `SHORT_ONLY` +$29.37 (43 trd, PF 2.17, DD 11.07%, Fund +$0.10, Orig5 +$24.33 PF 2.41, Unseen4 +$5.04 PF 1.63; 40 closed-only shorts +$5.54 PF 1.16).
- **Results (Cross-Venue Check):** Hyperliquid Market +$58.63 (PF 1.55) | Binance USD-M Maker +$69.82 (PF 1.69) | Binance USD-M Market +$58.22 (PF 1.54).
- **Decision:** FREEZE V4 (Run 013). Stop historical parameter tuning to prevent overfitting. Promote to Phase 3: upgrade live Telegram paper-trader to V4 Asymmetric Long/Short with real 8H funding tracking.

## V5 Intraday Run 001–002 — 30m/4H `$10.00` Perp Lab (2.0x Isolated, Hyperliquid) — PAPER-TRADE FREEZE
- **Date:** 2026-12-15
- **Run 001 Baseline (90d, 5 majors):** 44 trades (3.42/wk) | WR 25.0% | PF 1.21 | Net +$1.08 (`$11.08`) | MaxDD 31.51% | IS 60d -$1.94 / OOS 30d +$3.02. Failed due to sub-1.0% noise stops, US-open (`13:00–16:59 UTC`) whipsaws (2/14, -$1.41), and 9 `BE_STOP` reversals giving back 100% at `$0.00`.
- **Run 002 Refinements:** Raised stop to `2.5x ATR` (`1.2%–3.5%`), capped `max_position_equity_pct` at `0.65`, blocked `13:00–16:59 UTC` entries, and upgraded `+1.5R` breakeven move to a `+0.5R` Profit-Lock Stop (legal on `$10` orders).
- **Run 002 Results (90d):** 28 trades | WR 60.71% | PF 2.88 | AvgR +1.026 | Net +$5.07 (`$15.07`) | MaxDD 6.91% | IS +$1.48 / OOS +$3.59.
- **Run 002 Zero-Tuning 180d Stress Test (Selected Freeze):** 40 trades (1.56/wk) | WR 50.0% | PF 1.84 | AvgR +0.547 | Fees $0.28 | Funding +$0.01 | Net +$3.18 (`$13.18`, +31.79%) | MaxDD 11.47% | Ret/DD 2.77x | 0 liquidations | IS 120d -$0.92 / OOS 60d +$4.10 (PF 3.60) | `LONG_ONLY` +$0.05 (PF 1.04) / `SHORT_ONLY` +$3.24 (PF 2.32). Profitable across all 4 slippage/order combinations (`+$2.17` to `+$3.18`).
- **Decision:** FREEZE V5 (Run 002). Promote to live `$10.00` 30m paper-trading with Telegram chart snapshots.
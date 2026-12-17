# Strategy Research & Feedback Log

> **Discipline Rule:** Track every backtest iteration here. Never change more than 1–2 variables per run without documenting the hypothesis and root cause.

---

## Frozen Production Engines (At a Glance)

| Strategy | Timeframe | Venue & Mode | Sample Window | Trades | Win Rate | Profit Factor | Net Return | Max DD | Status |
| :--- | :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| **V3-A** *(Run 010)* | 4H / Daily | Hata MY Spot (`1.0x`, Maker) | 1,095d (9 coins) | 74 | 45.95% | 1.37 | +$26.78 (+26.8%) | 16.23% | Paper Scanner Live |
| **V4** *(Run 013)* | 4H / Daily | Hyperliquid Perp (`1.0x` Iso, Maker) | 1,095d (9 coins) | 114 | 44.74% | 1.70 | +$70.25 (+70.3%) | 14.84% | Paper Scanner Live |
| **V5** *(Run 005)* | 30m / 4H | Hyperliquid Perp (`2.0x` Iso, Capped IOC) | 180d (5 majors) | 58 | 53.45% | 2.40 | +$11.01 (+85.7% on $12.84) | 17.90% | **Live Auto-Trading** (`$12.84`) |

---

## Complete Iteration Ledger

| Run | Architecture | Window & TF | Primary Venue | Trades | WR% | PF | Net PnL | Max DD | Verdict |
| :---: | :--- | :---: | :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| **001** | V1 Baseline (SMC Sweeps) | 90d · 15m/4H | Luno MY | 53 | 30.2% | 0.41 | -$19.27 | 22.09% | NO-GO — Fee drag > stop width |
| **002** | V1 1H + 50 EMA Guard | 270d · 1H/4H | Hata MY | 72 | 30.6% | 0.90 | -$4.53 | 13.09% | NO-GO — 3rd slot & VWAP noise |
| **003** | V1 Max-2 Slots + VAH/WkVWAP | 270d · 1H/4H | Hata MY | 50 | 36.0% | 1.07 | +$2.38 | 5.85% | MARGINAL — Weekly VWAP reset drag |
| **004** | V1 VAH-Only + 9-Coin Test | 270d · 1H/4H | Hata MY | 55 | 25.5% | 0.67 | -$14.62 | 19.32% | NO-GO — Failed Unseen 4 basket |
| **005** | V1 BTC Leader Gate + A/B | 270d · 1H/4H | Hata MY Maker | 25 | 24.0% | 0.60 | -$7.52 | 8.66% | **RETIRE V1** — 1.5% stops too tight |
| **006** | V2 Baseline (4H/Daily) | 365d · 4H/1D | Hata MY Maker | 20 | 25.0% | 0.65 | -$9.55 | 14.24% | NO-GO — Empty IS; Oct top bleed |
| **007** | V2 3-Year Multi-Cycle | 1,095d · 4H/1D | Hata MY Maker | 168 | 29.2% | 0.80 | -$39.17 | 44.03% | NO-GO — Giant-wick premise inverted |
| **008** | V2 Controlled-Wick Absorption | 1,095d · 4H/1D | Hata MY Maker | 83 | 30.1% | 0.71 | -$30.59 | 40.69% | **RETIRE V2** — Candle patterns random |
| **009** | V3-A 20D Donchian Breakout | 1,095d · 4H/1D | Hata MY Market | 53 | 24.5% | 1.45 | +$39.62 | 23.04% | **BREAKTHROUGH** — All venues green |
| **010** | V3-A 3 Slots + 25% TP1 | 1,095d · 4H/1D | Hata MY Maker | 74 | 46.0% | 1.37 | +$26.78 | 16.23% | **FREEZE V3-A** (Spot Production) |
| **011** | V4 Asymmetric L/S Perp | 1,095d · 4H/1D | Hyperliquid Maker | 125 | 45.6% | 1.48 | +$51.55 | 17.11% | CONDITIONAL — Bull-pullback shorts |
| **012** | V4 Death Cross + 25% Short TP1 | 1,095d · 4H/1D | Hyperliquid Maker | 112 | 43.8% | 1.32 | +$34.17 | 17.72% | NO-GO — Death Cross lagged crashes |
| **013** | V4 Candle Conviction (`0.60`) | 1,095d · 4H/1D | Hyperliquid Maker | 114 | 44.7% | 1.70 | +$70.25 | 14.84% | **FREEZE V4** (4H Perp Production) |
| **V5-01** | V5 `$10` Intraday Baseline | 90d · 30m/4H | Hyperliquid Maker | 44 | 25.0% | 1.21 | +$1.08 | 31.51% | NO-GO — Tight stops & US-open chop |
| **V5-02** | V5 2.5x ATR + US Block + Lock | 180d · 30m/4H | Hyperliquid Maker | 40 | 50.0% | 1.84 | +$3.18 | 11.47% | **FREEZE V5** (Live Auto-Trading) |
| **V5-03** | V5 15-Coin Universe Expansion | 180d · 30m/4H | Hyperliquid Maker (`$100`) | 130 | 40.8% | 1.02 | +$1.98 | 34.14% | NO-GO — Mid-cap noise & `$7.69` cap |
| **V5-04** | V5 30m VWAP Mean Reversion | 180d · 30m/4H | Hyperliquid Maker (`$100`) | 57 | 40.4% | 0.68 | -$13.62 | 22.33% | NO-GO — `>2.5σ` moves trended |
| **V5-05** | V5 Capped Taker IOC (`0.15%` guard) | 180d · 30m/4H | Hyperliquid IOC (`$12.84`) | 58 | 53.5% | 2.40 | +$11.01 | 17.90% | **FREEZE V5** — Kills Maker adverse selection |

---

## Epoch 1 — V1 Architecture: Intraday SMC Sweeps & Retests (RETIRED)

*Initial Hypothesis (Run 000, 2026-12-15):* Multi-factor confluence (4H 200 EMA + 7D Volume Profile + Daily/Weekly VWAP + 15m liquidity sweep/rejection) across 5 liquid pairs should yield positive expectancy after Malaysian exchange fees at 3–8 trades/week.

### Run 001 — 15m Baseline (Luno Tier 1) — NO-GO
* **Date:** 2026-12-15
* **Config:** 5 pairs · `15m/4h` · 90d lookback · Luno fees (`0.35%` maker / `0.60%` taker / `0.10%` slip) · `min_tp1 = 2.5%`
* **Results (Luno MY):** 53 trades (`17.7/mo`) | WR `30.19%` | Gross `+$3.11` (Gross PF `1.19`) | Fees `$22.38` | Net **`-$19.27`** (PF `0.41`, Avg R `-1.039`, Max DD `22.09%`) | OOS 30d: `0` trades (bear regime below 4H 200 EMA)
* **Failure Modes:**
  * Median stop (`0.81%`) was narrower than round-trip stop cost (`1.05%`), turning fees into `1.09R/trade`.
  * Oct 5–14 top transition went `1/15` (`6.7%` WR) before the 4H 200 EMA rolled over.
  * `VAL/VAH` setups outperformed (`+$3.64` gross, `44.4%` WR), while 15m `48H_SWING_LOW` & `DAILY_VWAP` noise (especially `LINKUSDT`: 24 trades, `-$14.96`) drove the bleed.
  * Playbook B scores `81–90` went `0/14` chasing extended green candles above VWAP.
* **Next Action:** Move up to `1H` execution, expand to `270d`, add 4H 50 EMA guard and post-SL cooldown.

### Run 002 — 1H Execution, 270d Window, 4H 50 EMA Guard — NO-GO
* **Date:** 2026-12-15
* **Changes:** `15m -> 1h` exec · `90d -> 270d` (180d IS / 90d OOS) · added 4H 50 EMA distribution guard · `12h` post-SL cooldown · `1.5%` stop floor · `4.0%` min TP1 · Luno vs. Hata A/B
* **Results:**
  * **Luno MY:** 73 trades (`8.1/mo`) | WR `30.14%` | Gross `+$4.28` | Fees `$26.16` | Net `-$21.88` (PF `0.60`, Avg R `-0.487`, DD `23.60%`) | OOS 90d: 15 trd, WR `46.7%`, PF `1.19`, `+$1.45`
  * **Hata MY:** 72 trades (`8.0/mo`) | WR `30.56%` | Gross `+$4.94` | Fees `$9.47` | Net **`-$4.53`** (PF `0.90`, Avg R `-0.115`, DD `13.09%`) | OOS 90d: 15 trd, WR `46.7%`, PF `1.76`, `+$5.47` (DD `1.82%`)
  * **Binance Benchmark (`0.10%/0.10%`):** Still `-$1.47` net (PF `0.97`), proving raw edge needed work before venue optimization.
* **Failure Modes:**
  * 3rd concurrent position (16 trades) collapsed to `18.8%` WR and `-$8.37` (`-0.790R`) from crypto beta correlation.
  * Playbook B over-fired on equilibrium noise (`DAILY_VWAP`: 30 trd, `-$4.87`; `POC`: 14 trd, `-$4.12`), while `VAH` retests made `+$4.24` across both IS and OOS.
  * `57/72` trades hit the artificial `1.50%` stop floor (`28.1%` WR, `-$5.26`) vs. natural stops `>1.50%` (`40.0%` WR, `+$0.73`).
* **Next Action:** Cap concurrent positions at 2, drop `POC` & `DAILY_VWAP`, keep `VAH` + `WEEKLY_VWAP`.

### Run 003 — Max 2 Slots + VAH & Weekly VWAP — MARGINAL
* **Date:** 2026-12-15
* **Changes:** `max_open_positions = 2` (score priority) · dropped `DAILY_VWAP` & `POC` · added `WEEKLY_VWAP` · switched primary report to Hata MY + added Binance VIP 0 benchmark
* **Results:**
  * **Hata MY:** 50 trades (`5.6/mo`) | WR `36.0%` | Gross `+$9.78` | Fees `$7.41` | Net **`+$2.38`** (PF `1.07`, Avg R `+0.021`, DD `5.85%`) | IS `+$1.32` (PF `1.05`) / OOS `+$1.05` (PF `1.14`, DD `3.33%`)
  * **Binance VIP 0:** 50 trades | WR `36.0%` | Gross `+$9.40` | Fees `$5.16` | Net `+$4.24` (PF `1.14`, Avg R `+0.068`, DD `5.28%`) | IS `+$2.83` / OOS `+$1.41`
  * **Luno MY:** 49 trades | WR `36.7%` | Gross `+$10.96` | Fees `$20.67` | Net `-$9.72` (PF `0.75`, DD `11.20%`)
* **Failure Modes:**
  * Core edge sat in `PLAYBOOK_A_SWEEP` (13 trd, `53.9%` WR, PF `2.03`, `+$6.36`) and `PLAYBOOK_B — VAH` (17 trd, `35.3%` WR, `+$5.08`, green in IS & OOS).
  * `WEEKLY_VWAP` failed (20 trd, `25.0%` WR, `-$9.06`): Monday 00:00 UTC calendar resets went `1/10` (`-$8.50`) and signals inside 7D value area went `4/16` (`-$7.03`).
  * Removing `WEEKLY_VWAP` lifted stats to 30 trd (`43.3%` WR, PF `1.65`, `+$11.43`, `4.93%` DD), but left only 4 OOS trades across 5 coins.
* **Next Action:** Drop `WEEKLY_VWAP` and expand to 9 liquid coins to stress-test generalization and sample size.

### Run 004 — VAH-Only Playbook B + 9-Coin Unseen Stress Test — NO-GO
* **Date:** 2026-12-15
* **Changes:** Removed `WEEKLY_VWAP` (`VAH` only) · expanded from 5 to 9 Hata pairs (+`BNB`, `ADA`, `AVAX`, `LTC`)
* **Results:**
  * **Hata MY:** 55 trades (`6.1/mo`) | WR `25.45%` | Gross `-$6.68` | Fees `$7.94` | Net **`-$14.62`** (PF `0.67`, Avg R `-0.253`, DD `19.32%`) | IS `-$10.71` (PF `0.71`) / OOS `-$3.91` (PF `0.52`)
  * **Binance VIP 0:** 55 trades | Gross `-$6.96` | Fees `$5.21` | Net `-$12.17` (PF `0.71`, DD `16.92%`)
  * **Basket Split (Failed 4/4 Gates):** Original 5 made `+$2.40` (PF `1.12`) while Unseen 4 collapsed to `-$17.02` (`12.5%` WR, PF `0.29`, `0/6` OOS).
* **Failure Modes:**
  * Missing BTC market-leader filter: `34/55` trades fell inside 4 market-wide flush windows (`11.8%` WR, `-$26.26`) vs. `21` outside (`47.6%` WR, `+$11.65`).
  * `VAL` sweeps failed for the 3rd straight run (`1/10`, PF `0.08`, `-$9.30`); panic volume `>2.6x` went `1/7` (`-$5.69`).
  * Confluence score was inverted (`75–80`: `+$1.81` / PF `1.20` vs. `91–100`: `-$15.49` / PF `0.23`) because panic `VAL` flushes scored 100 and stole slots.
  * `22/77` (`28.6%`) signals were skipped and 6 filled directly into `SAME_BAR_STOP_LOSS` (`-$7.07`).
* **Next Action:** Add BTC leader gate, remove `VAL` sweeps, and A/B test Maker vs. Market execution.

### Run 005 — BTC 1H/4H Leader Gate + Structural Cleanup — NO-GO (RETIRE V1)
* **Date:** 2026-12-15
* **Changes:** Added BTC Leader Gate (4H BULLISH + 1H Close > 1H 50 EMA) · removed `VAL` sweeps & capped sweep vol at `2.8x` · required Playbook B above Daily & Weekly VWAP · added Maker vs. Market A/B
* **Results:**
  * **Hata Maker:** 25 trades (`2.8/mo`, weak) | WR `24.0%` | Gross `-$3.77` | Fees `$3.75` | Net **`-$7.52`** (PF `0.60`, Avg R `-0.362`, DD `8.66%`) | IS `-$5.06` / OOS `-$2.46` | Orig5 `-$2.71` / Unseen4 `-$4.81`
  * **Hata Market:** 25 trades | Gross `-$4.71` | Fees `$8.24` | Net `-$12.94` (PF `0.43`)
  * **Binance Maker:** 25 trades | Gross `-$3.86` | Fees `$2.38` | Net `-$6.24` (PF `0.64`)
* **Root-Cause Diagnosis (Why V1 Was Retired):**
  * BTC 1H 50 EMA gate was open only `22.3%` of the time and blocked `10/14` Run 004 winners (`+$22.40`) because sweeps happen on dips below the 1H 50 EMA.
  * Simulator audit confirmed `unfilled_limit_orders = 0` (`next_bar.open == prev_bar.close`); Run 004's `28.6%` gap was already-open signals.
  * **Core Structural Flaw:** `84%` of stops sat at `~1.50%` (`<0.35x` Daily ATR on alts), causing `~75%` noise stop-outs before swings developed.
  * Playbook B `VAH` retests stayed gross positive (`+$1.29`), with pullback entries (score 90: `41.7%` WR, `+$3.70`, `+0.438R`) beating green-candle chases (score 100: `0/5`, `-$4.77`).
* **Decision:** Retire V1. Pivot to **V2** on `4H/Daily` over `365d+` with ATR-scaled stops and structural trailing exits.

---

## Epoch 2 — V2 Architecture: 4H/Daily Absorption & Pullbacks (RETIRED)

### Run 006 — V2 Baseline (4H/Daily, 365d) — NO-GO
* **Date:** 2026-12-15
* **Changes:** Built V2: `4H/1D` · `365d` (245d IS / 120d OOS) · BTC 1D 200 EMA gate · 30D VP · Rolling 7D VWAP · `1.0x` 4H ATR stops (`2.2%–7.5%`) · `50%` TP1 @ `+1.8R` + 4H 20 EMA runner trail · `-0.25%` Maker Limit vs. Market A/B
* **Results:**
  * **Hata Maker:** 20 trades (`1.6/mo`, weak) | WR `25.0%` | Gross `-$6.39` | Fees `$3.17` (`0.105R/trd`) | Net **`-$9.55`** (PF `0.65`, Avg R `-0.305`, DD `14.24%`) | IS `0` trd / OOS `-$9.55` | Orig5 `-$5.75` (`23.1%` WR) / Unseen4 `-$3.80` (`28.6%` WR)
  * **Hata Market:** 21 trades | Gross `-$10.78` | Fees `$6.76` | Net `-$17.55` (PF `0.46`). Maker beat Market by `+$8.00` Hata (`+$6.57` Luno, `+$4.74` Binance).
* **Diagnostics:**
  * Fee drag was solved (`0.105R`) and 4H 20 EMA runners averaged `+2.227R` across both baskets.
  * 365d window had only `~77` bullish BTC days (`21.1%` > 1D 200 EMA), leaving IS empty.
  * Equity peaked at `$105.46` on Oct 5 (Aug 25–Oct 5: `38.5%` WR, `+$3.69`), then took 7 straight Playbook A sweep stop-outs Oct 7–22 (`-$13.24`) due to no short-term top-breakdown guard.
* **Next Action:** Expand to 3 full years (`1,095d`: 730d IS / 365d OOS) and add a BTC Daily `20 EMA >= 50 EMA` guard.

### Run 007 — V2 3-Year Multi-Cycle Test (1,095d) — NO-GO
* **Date:** 2026-12-15
* **Changes:** Expanded to `1,095d` (730d IS / 365d OOS: 2024 bull, 2025 transition, 2026 bear) · added BTC 1D `20 >= 50 EMA` guard · dropped `30D_VAL` from Playbook A
* **Results:**
  * **Hata Maker:** 168 trades (`4.6/mo`) | WR `29.17%` | Gross `-$18.12` (Gross PF `0.90`) | Fees `$21.05` | Net **`-$39.17`** (PF `0.80`, Avg R `-0.119`, DD `44.03%`) | IS `-$35.29` (PF `0.80`) / OOS `-$3.88` (PF `0.75`) | Orig5 `-$18.87` / Unseen4 `-$20.30`
  * **Hata Market:** 167 trades | Net `-$64.22` (PF `0.63`; Maker beat Market by `+$25.05`)
  * **Binance Maker:** 168 trades | Net `-$32.52` (PF `0.83`)
* **Breakthrough Diagnostics (168-Trade Sample):**
  * Giant lower-wick assumption was inverted: `wick_ratio <= 0.45` (48 trd) hit `43.8%` WR, PF `1.69`, `+$29.62` net (IS `+$29.73`, OOS `-$0.12`, Orig5 `+$13.92`, Unseen4 `+$15.70` PF `1.99`) vs. `wick_ratio > 0.45` (120 trd: `23.3%` WR, PF `0.54`, `-$68.79`).
  * `ROLLING_7D_VWAP` pullbacks made `+$5.30` net (`+$12.12` gross) across 55 trades; entries inside `30D POC -> VAH` hit PF `1.68` (`+$17.86`, green across all splits) vs. above `VAH` (`-$23.30`).
  * Exit engine validated: 45 `4H 20 EMA` runners averaged `+2.464R` (max `+10.59R`).
* **Next Action:** Replace giant wicks with controlled-wick bullish-body absorption and restrict Playbook B to `POC-to-VAH`.

### Run 008 — V2 Controlled-Wick Absorption + POC-to-VAH — NO-GO (RETIRE V2)
* **Date:** 2026-12-15
* **Changes:** Required bullish-body absorption (`close > open`, `wick_ratio <= 0.45`, `close_pos >= 0.60`) · restricted Playbook B to `ROLLING_7D_VWAP` inside `30D POC-to-VAH` · de-inverted score weights
* **Results:**
  * **Hata Maker:** 83 trades (`2.3/mo`) | WR `30.12%` | Gross `-$19.09` | Fees `$11.50` | Net **`-$30.59`** (PF `0.71`, Avg R `-0.165`, DD `40.69%`) | IS `-$22.77` (PF `0.76`) / OOS `-$7.82` (PF `0.30`) | Orig5 `-$14.98` / Unseen4 `-$15.61`
  * **Binance Maker:** 83 trades | Gross `-$19.85` | Net `-$26.91` (PF `0.74`)
* **Playbook Audit:**
  * `PLAYBOOK_A_SWEEP`: 62 trd, `29.0%` WR, PF `0.56`, `-$36.31` (negative across every year, split, and basket).
  * `PLAYBOOK_B_RETEST`: 21 trd, `+$5.72` (PF `1.24`), driven solely by 1 outlier (`XRPUSDT +10.59R / +$12.07`); ex-outlier = `-$6.34` (`-0.228R`, `0/2` OOS, `2/7` Unseen 4).
* **Decision:** Retire single-candle SMC sweep/retest entries entirely after 8 runs (`25–30%` random-walk WR). Pivot to **V3** systematic trend-following breakouts.

---

## Epoch 3 — V3-A Architecture: 4H Spot Breakout Trend-Following (FROZEN)

### Run 009 — V3-A Baseline (20D Donchian + 30D VAH + 7D VWAP) — BREAKTHROUGH
* **Date:** 2026-12-15
* **Changes:** Fresh 4H close `> 20D High` + `> 30D VAH` + `> rising 7D Rolling VWAP` + `vol >= 1.2x MA20` + `ext <= 4%` · BTC 1D Close `> 50 & 200 EMA` · `2.5x` 4H ATR stop (`2.5%–10%`) · BE @ `+2.0R` · 100% exit on 4H close `< 10D Donchian Low`
* **Results (1,095d, 9 Coins):**
  * **Hata Market (Best Local):** 53 trades (`1.45/mo`) | WR `24.53%` | Gross `+$61.91` | Fees `$22.29` | Net **`+$39.62`** (PF `1.45`, Avg R `+0.562`, DD `23.04%`) | IS `+$51.68` (PF `1.69`) / OOS 2026 bear `-$12.06` (`-7.95%` on `$151.68`) | Orig5 `+$15.44` (PF `1.23`) / Unseen4 `+$24.18` (PF `2.22`)
  * **Cross-Venue:** Hata Maker `+$33.98` (54 trd, PF `1.39`, DD `23.40%`) | Luno Market `+$30.30` (53 trd, PF `1.33`, DD `24.78%`) | Binance Market `+$54.27` (53 trd, PF `1.65`, DD `20.35%`)
* **Key Findings:**
  * First architecture profitable across **all 3 exchanges** and **both baskets** (Unseen 4 PF `2.22` > Orig 5 PF `1.23`), with 7 runners (`+3.3R` to `+17.9R`) across 5 coins; stayed net positive (`+$2.22`) even ex-top outlier (`ADA +$37.40`).
  * Market Open beat Maker Limit on all 3 venues (`+$5.64` Hata, `+$7.98` Luno, `+$15.65` Binance).
  * 11 trades hit `+2.0R` unrealized then closed at `$0.00` (`BREAKEVEN_STOP`); `149/294` signals blocked by `max_open_positions = 2`.
* **Next Action:** One final controlled polish—3 slots at `1.5%` risk + `25%` Maker partial at `+2.0R` to reduce Max DD.

### Run 010 — V3-A Polish (3 Slots @ 1.5% Risk + 25% TP1 @ +2.0R) — PRODUCTION FREEZE
* **Date:** 2026-12-15
* **Changes:** `max_open_positions: 2 -> 3` · `risk_per_trade_pct: 2.0% -> 1.5%` (`33%` equity cap) · added `25%` resting maker partial TP at `+2.0R` on BE arm (`75%` trails 10D Donchian Low)
* **Results (1,095d, 9 Coins):**
  * **Hata Maker (Selected Freeze):** 74 trades (`2.03/mo`) | WR `45.95%` | Gross `+$35.87` | Fees `$9.09` | Net **`+$26.78`** (PF `1.37`, Avg R `+0.427`, DD `16.23%`, Ret/DD `1.65x`) | IS `+$38.06` (PF `1.66`) / OOS `-$11.28` (`-8.17%` on `$138.06`) | Orig5 `+$13.64` (PF `1.27`) / Unseen4 `+$13.14` (PF `1.61`)
  * **Yearly & Resilience:** 2023 `+$1.98`, 2024 `+$30.10`, 2025 `+$5.98`; remains positive (`+$3.80`) ex-top-1 outlier.
  * **Cross-Venue:** Hata Market `+$18.15` (75 trd, WR `44.0%`, PF `1.22`, DD `14.32%`) | Binance Maker `+$29.99` (PF `1.43`, DD `15.49%`) | Luno Maker `+$14.21` (PF `1.18`, DD `18.36%`)
* **Decision:** **FREEZE V3-A.** Stop tuning and deploy `$0` GitHub Actions + Telegram Spot paper scanner.

---

## Epoch 4 — V4 Architecture: 4H Asymmetric Long/Short Perp (FROZEN)

### Run 011 — V4 Asymmetric L/S Perp Baseline (1.0x Isolated + Real 8H Funding) — CONDITIONAL NO-GO
* **Date:** 2026-12-15
* **Changes:** 3-state BTC gate (`BULL`/`NEUTRAL`/`BEAR`) · Short branch (20D Low + 30D VAL + falling 7D VWAP, `2.0x` ATR SL, `50%` TP1 @ `+1.5R`, 7D High trail, `1.0%` risk) · real 8H Binance funding + crowding filters · Hyperliquid & Binance USD-M profiles
* **Results (Hyperliquid Maker — Combined L/S):** 125 trades (`3.42/mo`) | WR `45.6%` | Gross `+$60.08` | Fees `$2.35` | Funding `-$6.19` | Net **`+$51.55`** (PF `1.48`, Avg R `+0.404`, DD `17.11%`, `0` liquidations) | IS `+$38.46` (PF `1.58`) / OOS `+$13.09` (PF `1.32`) | Orig5 `+$35.02` (PF `1.50`) / Unseen4 `+$16.52` (PF `1.46`) | Green all 4 years (2023–2026)
* **Standalone Attribution:** `LONG_ONLY` `+$30.69` (73 trd, PF `1.45`, Fund `-$6.41`) | `SHORT_ONLY` `+$15.96` (52 trd, PF `1.53`, Fund `+$0.03`, IS `-$3.33`, OOS `+$19.30`, Orig5 `+$18.27`, Unseen4 `-$2.30`)
* **Failure Modes:**
  * `BEAR` gate fired 14 shorts during 2024 & early-2025 bull pullbacks (`28.6%` WR, PF `0.28`, `-$9.03`) vs. Nov 2025+ true bear shorts (38 trd, `47.4%` WR, PF `2.09`, `+$30.99`, Unseen 4 `+$1.44`).
  * `50%` partial at `+1.5R` capped BE exits at `+0.74R` and shrank short runners to `+2.85R` avg (vs. `+4.72R` on Longs' `25% @ +2.0R`).
* **Next Action:** Test Daily Death Cross (`50 < 200 EMA`) for `BEAR` + align short partial to `25% @ +2.0R`.

### Run 012 — V4 Death Cross Gate + 25% @ +2.0R Short Partial — NO-GO
* **Date:** 2026-12-15
* **Changes:** Required `50 EMA < 200 EMA` for `BEAR`/`BEARISH` · shifted short partial from `50% @ +1.5R` to `25% @ +2.0R`
* **Results (Hyperliquid Maker — Combined L/S):** 112 trades (`3.07/mo`) | WR `43.75%` | Gross `+$43.14` | Fees `$2.30` | Funding `-$6.67` | Net **`+$34.17`** (PF `1.32`, Avg R `+0.337`, DD `17.72%`) | IS `+$40.27` / OOS `-$6.10` | Orig5 `+$14.60` / Unseen4 `+$19.57`
* **Standalone Attribution:** `LONG_ONLY` `+$30.69` (73 trd, PF `1.45`) | `SHORT_ONLY` `+$2.67` (39 trd, PF `1.10`, IS `-$2.07`, OOS `+$4.74`, Orig5 `+$2.95`, Unseen4 `-$0.28`)
* **Diagnostics:**
  * `25% @ +2.0R` worked: lifted the 6 closed 2026 bear runners from `+3.24R` (`+$24.31`) to `+4.24R` (`+$32.81`).
  * Daily Death Cross lagged crash starts by 2–3 weeks, missing Nov 4–16, 2025 (`+$7.09 -> -$1.46`) and Nov 6–9, 2026 (`+$23.56 -> -$0.51` with 3 same-bar squeeze stop-outs).
  * Weak-close candles (`>40%` rejection wicks) bled on both sides: Long `close_pos < 0.60` (5 trd, `-$7.23`) and Short `close_pos > 0.40` (7 trd, `-$4.35` in Run 012 + 5 major Unseen-4 stop-outs in Run 011).
* **Next Action:** Revert lagging Death Cross, keep `25% @ +2.0R`, and add symmetric `min_breakout_close_pos = 0.60`.

### Run 013 — V4 Candle-Conviction Filter + Symmetric 25% Partial — PRODUCTION FREEZE
* **Date:** 2026-12-15
* **Changes:** Reverted Daily Death Cross · kept `25% @ +2.0R` short partial (7D High trail) · added symmetric `min_breakout_close_pos = 0.60` (Long closes in top 40%, Short closes in bottom 40%)
* **Results (Hyperliquid Maker — Selected Freeze):** 114 trades (`3.12/mo`) | WR `44.74%` | Gross `+$78.67` | Fees `$2.25` | Funding `-$6.17` | Net **`+$70.25`** (PF `1.70`, Avg R `+0.562`, DD `14.84%`, Ret/DD `4.73x`, `0` liquidations)
  * **Splits & Baskets:** IS 730d `+$35.24` (PF `1.54`) / OOS 365d `+$35.01` (PF `1.99`) | Orig5 `+$42.24` (PF `1.57`) / Unseen4 `+$28.01` (PF `2.07`, DD `5.17%`)
  * **Resilience:** `8/9` coins positive; `+$35.40` ex-EOD open trades; `+$22.18` ex-top-3 winners.
* **Standalone Attribution:** `LONG_ONLY` `+$31.60` (71 trd, PF `1.47`, DD `11.55%`, Fund `-$6.49`) | `SHORT_ONLY` `+$29.37` (43 trd, PF `2.17`, DD `11.07%`, Fund `+$0.10`, Orig5 `+$24.33` PF `2.41`, Unseen4 `+$5.04` PF `1.63`; 40 closed-only shorts `+$5.54`, PF `1.16`)
* **Cross-Venue:** Hyperliquid Market `+$58.63` (PF `1.55`) | Binance USD-M Maker `+$69.82` (PF `1.69`) | Binance USD-M Market `+$58.22` (PF `1.54`)
* **Decision:** **FREEZE V4 (Run 013).** Stop historical tuning and deploy live 4H Asymmetric Long/Short Telegram paper-trader with real 8H funding tracking.

---

## Epoch 5 — V5 Architecture: 30m/4H `$10.00` Intraday Perp Lab (LIVE)

### V5 Run 001 — 30m/4H `$10.00` Baseline (90d, 5 Majors) — NO-GO
* **Date:** 2026-12-15
* **Config:** `BTC/ETH/SOL/XRP/BNB` · `30m/4h` · `2.0x` Isolated · `2.0x` ATR SL (`0.8%–3.5%`) · `90%` equity cap · BE @ `+1.5R` · 12H Donchian trail
* **Results (Hyperliquid Maker):** 44 trades (`3.42/wk`) | WR `25.0%` | PF `1.21` | Net **`+$1.08`** (`$11.08`) | Max DD `31.51%` | IS 60d `-$1.94` / OOS 30d `+$3.02`
* **Failure Modes:**
  * Sub-`1.0%` noise stops (`1/13` WR) and oversized margin usage (`90%` cap).
  * US market-open whipsaws (`13:00–16:59 UTC`) went `2/14` (`-$1.41`).
  * 9 trades hit `+1.5R` then reversed to `$0.00` (`BE_STOP`) because sub-`$10` partial closes are disallowed on Hyperliquid.

### V5 Run 002 — Stop/Session Polish + `+0.5R` Profit-Lock — PRODUCTION FREEZE & LIVE DEPLOY
* **Date:** 2026-12-15 *(Live auto-executor deployed 2026-12-16)*
* **Changes:** Raised stop to `2.5x` ATR (`1.2%–3.5%`) · lowered `max_position_equity_pct` to `0.65` · blocked `13:00–16:59 UTC` entries · upgraded `+1.5R` breakeven move to a **`+0.5R` Profit-Lock Stop** (100% legal on `$10` orders)
* **90-Day Validation:** 28 trades | WR `60.71%` | PF `2.88` | Avg R `+1.026` | Net `+$5.07` (`$15.07`) | Max DD `6.91%` | IS `+$1.48` / OOS `+$3.59`
* **180-Day Zero-Tuning Stress Test (Selected Freeze):**
  * **Hyperliquid Maker:** 40 trades (`1.56/wk`) | WR `50.0%` | PF `1.84` | Avg R `+0.547` | Fees `$0.28` | Funding `+$0.01` | Net **`+$3.18`** (`$13.18`, `+31.79%`) | Max DD `11.47%` | Ret/DD `2.77x` | `0` liquidations
  * **Splits & Attribution:** IS 120d `-$0.92` / OOS 60d `+$4.10` (PF `3.60`) | `LONG_ONLY` `+$0.05` (PF `1.04`) / `SHORT_ONLY` `+$3.24` (PF `2.32`)
  * **Execution Robustness:** Profitable across all 4 slippage/order profiles (`+$2.17` to `+$3.18`).
* **Decision & Deployment:** **FREEZE V5 (Run 002).** Deployed on GitHub Actions (`cron-job.org` `:01`/`:31`) with a trade-only Hyperliquid API wallet (`v5-auto-bot`, Unified Account `$12.84` seed, withdrawal-safe NAV tracking, and atomic `Alo` + native Hard SL execution).

### V5 Run 003 — 15-Coin Zero-Tuning Universe Expansion (Lever 1) — NO-GO
* **Date:** 2026-12-17
* **Hypothesis:** Expanding frozen V5 Run 002 from 5 majors to 15 liquid Hyperliquid perps (+`DOGE`, `SUI`, `LINK`, `ADA`, `AVAX`, `LTC`, `NEAR`, `AAVE`, `ARB`, `UNI`) should raise frequency toward ~1 trade/day without modifying rules.
* **Results (`$10.00` Live-Scale):** 15 trades (`0.58/wk`) | WR `6.67%` | PF `0.09` | Net **`-$2.35`** (`$7.65`) | Max DD `23.54%` | `264/392` signals blocked by `$10` min order once equity dropped below `$7.69` (`0.65 × 2.0 × eq < $10`).
* **Clean-Capital Diagnostic (`$100.00`, 180d, Zero Min-Order Blocks):**
  * **5 Majors Control (Maker):** 63 trades (`2.45/wk`) | WR `49.2%` | PF `1.74` | Avg R `+0.373` | Net **`+$39.34`** | Max DD `13.92%` | IS `-$8.52` / OOS `+$47.86` (Market Open: `+$79.75`, PF `2.27`, green in both IS and OOS).
  * **15 Coins Test (Maker):** 130 trades (`5.06/wk`) | WR `40.8%` | PF `1.02` | Avg R `+0.113` | Net **`+$1.98`** (`-$1.93` at `0.10%` slip) | Max DD `34.14%` | IS `-$26.41` / OOS `+$28.39`.
  * **Basket Split:** `original_5` made `+$24.42` (`56.4%` WR, PF `1.98`, DD `8.30%`), while `unseen_10` lost `-$22.43` (`34.1%` WR, PF `0.75`, Avg R `-0.136`, DD `27.06%`, negative in both IS and OOS).
* **Root Causes:** Mid-cap 30m ATR noise (`0.81%` vs. `0.68%` on majors) drove `57.1%` hard stop-outs (median 3.0h hold) and cannibalized slots from the 5 majors (`7/10` added coins lost money; `NEARUSDT` `1/12`, `-$17.23`).
* **Decision:** **NO-GO.** Keep V5 strictly on the 5 liquid majors and pivot to Lever 2 (orthogonal 30m mean-reversion engine on the 5 majors).

### V5 Run 004 — 30m Statistical VWAP Mean Reversion (Lever 2) — NO-GO
* **Date:** 2026-12-17
* **Hypothesis:** Adding a statistical 24H Rolling VWAP fade (`>=2.0σ` stretch + turn confirmation, 1.5x ATR stop, Maker TP at VWAP, 12H time stop) on the 5 majors during `NEUTRAL` or regime-aligned pullbacks should fill quiet regimes without hurting V5 Breakout.
* **Standalone Results (`$100.00`, Hyperliquid Maker):**
  * `B1_MR_NEUTRAL_ONLY`: 38 trades (`1.48/wk`) | WR `39.5%` | PF `0.56` | Avg R `-0.247` | Net **`-$12.02`** | Max DD `16.0%`.
  * `B2_MR_REGIME_ALIGNED`: 57 trades (`2.22/wk`) | WR `40.4%` | PF `0.68` | Avg R `-0.213` | Net **`-$13.62`** | Max DD `22.3%`.
* **Combined Results (`$12.84` Live Seed, Maker):** `A_BREAKOUT_ONLY` (`+$6.44`, PF `2.09`, DD `10.0%`) dropped to `+$1.43` (PF `1.20`, DD `26.2%`) with `NEUTRAL` MR and `+$0.79` (PF `1.09`, DD `32.9%`) with `ALIGNED` MR.
* **Root Causes:** Inverted Z-score behavior (`>2.5σ` hit hard SL `70.6%` of the time for `-$12.82`, proving extreme 30m stretches are impulse starts), `54.4%` overall SL rate, and heavy `NEUTRAL LONG` bleed (`30.4%` WR, `-$9.46`).
* **Decision:** **NO-GO.** Retire 30m counter-trend fading and keep V5 strictly on the frozen 5-major breakout engine (`2.0-2.5` trades/wk).

### V5 Run 005 — Multi-AI Proposal Audit & Capped Taker IOC Upgrade — PRODUCTION FREEZE
* **Date:** 2026-12-17
* **Hypothesis:** Passive `-0.10%` Maker limits on 30m breakouts suffer adverse selection (filling retracing breakouts while missing runaway impulses). Switching only the entry order type to Capped Taker IOC (`0.15%` max adverse guard) should lift IS/OOS expectancy and fix ex-top-1/2 outlier dependency.
* **Head-to-Head Audit (180d, 5 Majors, `$100` Clean / `$12.84` Live Seed, 2,000-Trial Weekly Block Bootstrap):**
  * **Baseline Maker (`0_BASE_MAKER`):** `$100`: 63 trd, PF `1.74`, `+$39.34` (IS `-$8.52`, ex-top-2 `-$3.07` PF `0.94`, `0.15%` slip `+$16.68`) | `$12.84`: 52 trd, PF `2.09`, `+$6.44` (DD `10.0%`, Boot `90.2%`).
  * **Capped Taker IOC (`1_MARKET_OPEN` — SELECTED):** `$100`: 61 trd, PF `2.27`, Avg R `+0.691`, **`+$79.75`** (IS `+$11.13` / OOS `+$68.61`, ex-top-1 `+$38.76` PF `1.62`, ex-top-2 `+$17.72` PF `1.28`, `0.15%` slip `+$63.01`, Boot `91.4%`) | `$12.84`: 58 trd, `53.5%` WR, PF `2.40`, **`+$11.01`** (`+85.7%`, DD `17.9%`, ex-top-2 `+$2.81` PF `1.36`, `0.15%` slip `+$9.11`, Boot `92.7%`).
  * **Rejected Alternatives:** `+1.0R` Close Profit-Lock (`+$67.28`, PF `2.06` — choked mid-runners); 1-Bar Acceptance (`+$39.50`, `1.56/wk`, OOS Avg R dropped `+1.459 -> +0.441`); Short-Only (`-$12.37` IS, negative ex-top-2 PF `0.91`/`0.65`).
* **Decision & Deployment:** **PROMOTE & FREEZE V5 (Run 005).** Switched `config_intraday.json` to `market_open` with `0.15%` IOC cap (`place_ioc_entry_with_stop`), atomic native SL verification, and live fill-slippage telemetry (`bps vs Mid` and `bps vs 30m Close`) logged on every Telegram entry alert.
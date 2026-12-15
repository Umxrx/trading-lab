from dataclasses import dataclass

try:
    from src.strategy.indicators import (
        align_latest_funding,
        align_leader_regime,
        align_macro_context,
        compute_atr,
        compute_donchian_high,
        compute_donchian_low,
        compute_rolling_vwap,
        compute_volume_ma,
        compute_volume_profile,
    )
except ImportError:
    from strategy.indicators import (
        align_latest_funding,
        align_leader_regime,
        align_macro_context,
        compute_atr,
        compute_donchian_high,
        compute_donchian_low,
        compute_rolling_vwap,
        compute_volume_ma,
        compute_volume_profile,
    )


@dataclass
class TradeSignal:
    side: str
    symbol: str
    bar_index: int
    close_time: int
    playbook: str
    entry_ref: float
    stop_loss: float
    breakout_level: float
    confluence_score: int
    macro_regime: str
    level_name: str
    level_price: float
    close_pos: float
    vol_ratio: float
    atr_pct: float
    vp_val: float
    vp_poc: float
    vp_vah: float
    rolling_vwap: float


def _close_position(bar: dict) -> float:
    span = bar["high"] - bar["low"]
    if span <= 0:
        return 0.0
    return (bar["close"] - bar["low"]) / span


def generate_signals(
    symbol: str,
    bars_exec: list[dict],
    bars_macro: list[dict],
    cfg: dict,
    eval_start_ms: int,
    leader_regime_series: list[tuple[int, str]] | None = None,
    funding_rows: list[dict] | None = None,
) -> list[TradeSignal]:
    exec_cfg = cfg["execution_sim"]
    strat = cfg["strategy"]

    enable_longs = bool(exec_cfg.get("enable_longs", True))
    enable_shorts = bool(exec_cfg.get("enable_shorts", True))

    use_btc_leader = bool(strat.get("btc_leader_filter", True))
    macro_ema_period = int(strat["macro_ema_period"])
    macro_fast_ema_period = int(strat.get("macro_fast_ema_period", 50))
    entry_dc_bars = int(strat.get("entry_donchian_bars", 120))
    vp_lookback = int(strat["vp_lookback_bars"])
    vp_bins = int(strat["vp_bins"])
    rvwap_bars = int(strat.get("rolling_vwap_bars", 42))
    vol_ma_period = int(strat["vol_ma_period"])
    min_vol_mult = float(strat.get("breakout_vol_multiplier", 1.2))
    max_ext_pct = float(strat.get("max_breakout_extension_pct", 0.04))
    min_close_pos = float(strat.get("min_breakout_close_pos", 0.60))
    min_score = int(strat["min_confluence_score"])

    long_atr_mult = float(strat.get("long_atr_stop_multiplier", 2.5))
    long_min_stop = float(strat.get("long_min_stop_dist_pct", 0.025))
    long_max_stop = float(strat.get("long_max_stop_dist_pct", 0.10))

    short_atr_mult = float(strat.get("short_atr_stop_multiplier", 2.0))
    short_min_stop = float(strat.get("short_min_stop_dist_pct", 0.025))
    short_max_stop = float(strat.get("short_max_stop_dist_pct", 0.09))

    max_long_fund = float(strat.get("max_long_funding_8h", 0.0008))
    min_short_fund = float(strat.get("min_short_funding_8h", -0.0005))

    macro_ctx = align_macro_context(bars_exec, bars_macro, macro_ema_period, macro_fast_ema_period)
    leader_regimes = (
        align_leader_regime(bars_exec, leader_regime_series)
        if use_btc_leader
        else ["ANY"] * len(bars_exec)
    )
    latest_funding = align_latest_funding(bars_exec, funding_rows or [])
    dc_highs = compute_donchian_high(bars_exec, entry_dc_bars)
    dc_lows = compute_donchian_low(bars_exec, entry_dc_bars)
    atrs = compute_atr(bars_exec, 14)
    vol_mas = compute_volume_ma(bars_exec, vol_ma_period)
    rvwaps = compute_rolling_vwap(bars_exec, rvwap_bars)

    signals: list[TradeSignal] = []
    start_idx = max(vp_lookback, entry_dc_bars, rvwap_bars + 6, vol_ma_period, 20)

    for i in range(start_idx, len(bars_exec)):
        bar = bars_exec[i]
        if bar["close_time"] < eval_start_ms:
            continue

        btc_reg = leader_regimes[i]
        if btc_reg == "NEUTRAL":
            continue

        m = macro_ctx[i]
        atr = atrs[i]
        vol_ma = vol_mas[i]
        rv = rvwaps[i]
        rv_prev = rvwaps[i - 6]

        if (
            m is None
            or atr is None
            or vol_ma is None
            or vol_ma <= 0
            or rv is None
            or rv_prev is None
        ):
            continue

        entry_ref = bar["close"]
        if entry_ref <= 0:
            continue

        vol_ratio = bar["volume"] / vol_ma
        if vol_ratio < min_vol_mult:
            continue

        r_vwap = rv["rolling_vwap"]
        r_vwap_prev = rv_prev["rolling_vwap"]
        fund_rate = latest_funding[i]

        # ---------- LONG BREAKOUT BRANCH ----------
        if enable_longs and btc_reg in ("BULL", "ANY") and m["regime"] == "BULLISH":
            dc_high = dc_highs[i]
            prev_dc = dc_highs[i - 1]
            if dc_high is None or dc_high <= 0 or entry_ref <= dc_high:
                continue
            if prev_dc is not None and bars_exec[i - 1]["close"] > prev_dc:
                continue
            if (entry_ref - dc_high) / dc_high > max_ext_pct:
                continue
            if entry_ref <= r_vwap or r_vwap <= r_vwap_prev:
                continue
            if fund_rate is not None and fund_rate > max_long_fund:
                continue

            vp = compute_volume_profile(bars_exec[i - vp_lookback : i], vp_bins)
            if vp is None or entry_ref <= vp["vah"]:
                continue

            stop_loss = entry_ref - long_atr_mult * atr
            stop_dist = (entry_ref - stop_loss) / entry_ref
            if not (long_min_stop <= stop_dist <= long_max_stop):
                continue

            close_pos = _close_position(bar)
            if close_pos < min_close_pos:
                continue
            atr_pct = atr / entry_ref

            score = 65
            if vol_ratio >= 1.8:
                score += 15
            elif vol_ratio >= 1.4:
                score += 10
            if close_pos >= 0.70:
                score += 10
            if m["ema_slope_up"]:
                score += 5
            if m["ema50_slope_up"]:
                score += 5

            if score < min_score:
                continue

            signals.append(
                TradeSignal(
                    side="LONG",
                    symbol=symbol,
                    bar_index=i,
                    close_time=bar["close_time"],
                    playbook="V4_LONG_BREAKOUT",
                    entry_ref=entry_ref,
                    stop_loss=stop_loss,
                    breakout_level=dc_high,
                    confluence_score=score,
                    macro_regime=m["regime"],
                    level_name="20D_HIGH_AND_30D_VAH",
                    level_price=dc_high,
                    close_pos=close_pos,
                    vol_ratio=vol_ratio,
                    atr_pct=atr_pct,
                    vp_val=vp["val"],
                    vp_poc=vp["poc"],
                    vp_vah=vp["vah"],
                    rolling_vwap=r_vwap,
                )
            )

        # ---------- SHORT BREAKDOWN BRANCH ----------
        elif enable_shorts and btc_reg in ("BEAR", "ANY") and m["regime"] == "BEARISH":
            dc_low = dc_lows[i]
            prev_dc = dc_lows[i - 1]
            if dc_low is None or dc_low <= 0 or entry_ref >= dc_low:
                continue
            if prev_dc is not None and bars_exec[i - 1]["close"] < prev_dc:
                continue
            if (dc_low - entry_ref) / dc_low > max_ext_pct:
                continue
            if entry_ref >= r_vwap or r_vwap >= r_vwap_prev:
                continue
            if fund_rate is not None and fund_rate < min_short_fund:
                continue

            vp = compute_volume_profile(bars_exec[i - vp_lookback : i], vp_bins)
            if vp is None or entry_ref >= vp["val"]:
                continue

            stop_loss = entry_ref + short_atr_mult * atr
            stop_dist = (stop_loss - entry_ref) / entry_ref
            if not (short_min_stop <= stop_dist <= short_max_stop):
                continue

            close_pos = _close_position(bar)
            if close_pos > (1.0 - min_close_pos):
                continue
            atr_pct = atr / entry_ref

            score = 65
            if vol_ratio >= 1.8:
                score += 15
            elif vol_ratio >= 1.4:
                score += 10
            if close_pos <= 0.30:
                score += 10
            if not m["ema_slope_up"]:
                score += 5
            if not m["ema50_slope_up"]:
                score += 5

            if score < min_score:
                continue

            signals.append(
                TradeSignal(
                    side="SHORT",
                    symbol=symbol,
                    bar_index=i,
                    close_time=bar["close_time"],
                    playbook="V4_SHORT_BREAKDOWN",
                    entry_ref=entry_ref,
                    stop_loss=stop_loss,
                    breakout_level=dc_low,
                    confluence_score=score,
                    macro_regime=m["regime"],
                    level_name="20D_LOW_AND_30D_VAL",
                    level_price=dc_low,
                    close_pos=close_pos,
                    vol_ratio=vol_ratio,
                    atr_pct=atr_pct,
                    vp_val=vp["val"],
                    vp_poc=vp["poc"],
                    vp_vah=vp["vah"],
                    rolling_vwap=r_vwap,
                )
            )

    return signals
from dataclasses import dataclass

try:
    from src.strategy.indicators import (
        align_leader_gate,
        align_macro_context,
        compute_atr,
        compute_donchian_high,
        compute_rolling_vwap,
        compute_volume_ma,
        compute_volume_profile,
    )
except ImportError:
    from strategy.indicators import (
        align_leader_gate,
        align_macro_context,
        compute_atr,
        compute_donchian_high,
        compute_rolling_vwap,
        compute_volume_ma,
        compute_volume_profile,
    )


@dataclass
class TradeSignal:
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
    leader_series: list[tuple[int, bool]] | None = None,
) -> list[TradeSignal]:
    strat = cfg["strategy"]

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
    min_score = int(strat["min_confluence_score"])
    atr_mult = float(strat.get("atr_stop_multiplier", 2.5))
    min_stop_dist = float(strat["min_stop_dist_pct"])
    max_stop_dist = float(strat["max_stop_dist_pct"])

    macro_ctx = align_macro_context(bars_exec, bars_macro, macro_ema_period, macro_fast_ema_period)
    leader_ok = align_leader_gate(bars_exec, leader_series if use_btc_leader else None)
    dc_highs = compute_donchian_high(bars_exec, entry_dc_bars)
    atrs = compute_atr(bars_exec, 14)
    vol_mas = compute_volume_ma(bars_exec, vol_ma_period)
    rvwaps = compute_rolling_vwap(bars_exec, rvwap_bars)

    signals: list[TradeSignal] = []
    start_idx = max(vp_lookback, entry_dc_bars, rvwap_bars + 6, vol_ma_period, 20)

    for i in range(start_idx, len(bars_exec)):
        bar = bars_exec[i]
        if bar["close_time"] < eval_start_ms or not leader_ok[i]:
            continue

        m = macro_ctx[i]
        dc_high = dc_highs[i]
        atr = atrs[i]
        vol_ma = vol_mas[i]
        rv = rvwaps[i]
        rv_prev = rvwaps[i - 6]

        if (
            m is None
            or dc_high is None
            or atr is None
            or vol_ma is None
            or vol_ma <= 0
            or rv is None
            or rv_prev is None
        ):
            continue

        entry_ref = bar["close"]

        if m["regime"] != "BULLISH":
            continue
        if entry_ref <= dc_high:
            continue

        # Fresh breakout only: previous bar must not have already closed above its own 20D high
        prev_dc = dc_highs[i - 1]
        if prev_dc is not None and bars_exec[i - 1]["close"] > prev_dc:
            continue

        ext_pct = (entry_ref - dc_high) / dc_high
        if ext_pct > max_ext_pct:
            continue

        vol_ratio = bar["volume"] / vol_ma
        if vol_ratio < min_vol_mult:
            continue

        r_vwap = rv["rolling_vwap"]
        r_vwap_rising = r_vwap > rv_prev["rolling_vwap"]
        if entry_ref <= r_vwap or not r_vwap_rising:
            continue

        # Exact 30-day Volume Profile on strictly prior closed bars [i - vp_lookback : i]
        vp = compute_volume_profile(bars_exec[i - vp_lookback : i], vp_bins)
        if vp is None:
            continue

        val = vp["val"]
        poc = vp["poc"]
        vah = vp["vah"]

        # Price discovery check: breakout must clear 30-day Value Area High
        if entry_ref <= vah:
            continue

        close_pos = _close_position(bar)
        atr_pct = atr / entry_ref if entry_ref > 0 else 0.0

        # Volatility-scaled initial hard stop (2.5 x 4H ATR)
        stop_loss = entry_ref - atr_mult * atr
        stop_dist = (entry_ref - stop_loss) / entry_ref
        if not (min_stop_dist <= stop_dist <= max_stop_dist):
            continue

        # Transparent confluence score (ranks simultaneous breakouts cleanly)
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
                symbol=symbol,
                bar_index=i,
                close_time=bar["close_time"],
                playbook="V3_DONCHIAN_VP_BREAKOUT",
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
                vp_val=val,
                vp_poc=poc,
                vp_vah=vah,
                rolling_vwap=r_vwap,
            )
        )

    return signals
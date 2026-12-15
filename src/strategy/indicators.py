import math


def compute_ema(values: list[float], period: int) -> list[float | None]:
    n = len(values)
    out: list[float | None] = [None] * n
    if n < period or period <= 0:
        return out

    sma = sum(values[:period]) / period
    out[period - 1] = sma
    k = 2.0 / (period + 1)
    prev = sma
    for i in range(period, n):
        prev = values[i] * k + prev * (1.0 - k)
        out[i] = prev
    return out


def compute_atr(bars: list[dict], period: int = 14) -> list[float | None]:
    n = len(bars)
    out: list[float | None] = [None] * n
    if n < period + 1:
        return out

    trs: list[float] = [bars[0]["high"] - bars[0]["low"]]
    for i in range(1, n):
        high = bars[i]["high"]
        low = bars[i]["low"]
        prev_close = bars[i - 1]["close"]
        tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        trs.append(tr)

    atr = sum(trs[1 : period + 1]) / period
    out[period] = atr
    for i in range(period + 1, n):
        atr = (atr * (period - 1) + trs[i]) / period
        out[i] = atr
    return out


def compute_volume_ma(bars: list[dict], period: int = 20) -> list[float | None]:
    n = len(bars)
    out: list[float | None] = [None] * n
    if n < period:
        return out

    running = sum(b["volume"] for b in bars[:period])
    out[period - 1] = running / period
    for i in range(period, n):
        running += bars[i]["volume"] - bars[i - period]["volume"]
        out[i] = running / period
    return out


def compute_donchian_high(bars: list[dict], window: int = 120) -> list[float | None]:
    """
    Zero-lookahead Donchian upper channel: max high of strictly PRIOR `window` bars [i - window : i].
    """
    n = len(bars)
    out: list[float | None] = [None] * n
    if n <= window or window <= 0:
        return out
    highs = [b["high"] for b in bars]
    for i in range(window, n):
        out[i] = max(highs[i - window : i])
    return out


def compute_donchian_low(bars: list[dict], window: int = 60) -> list[float | None]:
    """
    Zero-lookahead Donchian lower channel: min low of strictly PRIOR `window` bars [i - window : i].
    """
    n = len(bars)
    out: list[float | None] = [None] * n
    if n <= window or window <= 0:
        return out
    lows = [b["low"] for b in bars]
    for i in range(window, n):
        out[i] = min(lows[i - window : i])
    return out


def compute_rolling_vwap(bars: list[dict], window: int = 42) -> list[dict | None]:
    n = len(bars)
    out: list[dict | None] = [None] * n
    if n < window or window <= 0:
        return out

    tps = [(b["high"] + b["low"] + b["close"]) / 3.0 for b in bars]
    vols = [b["volume"] for b in bars]

    for i in range(window - 1, n):
        start = i - window + 1
        sum_pv = 0.0
        sum_p2v = 0.0
        sum_v = 0.0
        for k in range(start, i + 1):
            v = vols[k]
            tp = tps[k]
            sum_pv += tp * v
            sum_p2v += (tp * tp) * v
            sum_v += v

        if sum_v > 0:
            vwap = sum_pv / sum_v
            var = max(0.0, (sum_p2v / sum_v) - (vwap * vwap))
            std = math.sqrt(var)
        else:
            vwap = tps[i]
            std = 0.0

        out[i] = {"rolling_vwap": vwap, "rolling_std": std}
    return out


def compute_volume_profile(window_bars: list[dict], num_bins: int = 50) -> dict | None:
    if not window_bars:
        return None

    min_p = min(b["low"] for b in window_bars)
    max_p = max(b["high"] for b in window_bars)
    span = max_p - min_p
    if span <= 0:
        return {"poc": min_p, "vah": max_p, "val": min_p}

    bin_size = span / num_bins
    bins = [0.0] * num_bins

    for b in window_bars:
        vol = b["volume"]
        if vol <= 0:
            continue
        lo_idx = max(0, min(num_bins - 1, int((b["low"] - min_p) / bin_size)))
        hi_idx = max(0, min(num_bins - 1, int((b["high"] - min_p) / bin_size)))
        count = hi_idx - lo_idx + 1
        share = vol / count
        for idx in range(lo_idx, hi_idx + 1):
            bins[idx] += share

    total_vol = sum(bins)
    if total_vol <= 0:
        mid = (min_p + max_p) / 2.0
        return {"poc": mid, "vah": max_p, "val": min_p}

    poc_idx = max(range(num_bins), key=lambda idx: bins[idx])
    target_vol = total_vol * 0.70

    acc_vol = bins[poc_idx]
    low_i = poc_idx
    high_i = poc_idx

    while acc_vol < target_vol and (low_i > 0 or high_i < num_bins - 1):
        left_v = bins[low_i - 1] if low_i > 0 else -1.0
        right_v = bins[high_i + 1] if high_i < num_bins - 1 else -1.0
        if left_v >= right_v:
            low_i -= 1
            acc_vol += bins[low_i]
        else:
            high_i += 1
            acc_vol += bins[high_i]

    return {
        "poc": min_p + (poc_idx + 0.5) * bin_size,
        "val": min_p + low_i * bin_size,
        "vah": min_p + (high_i + 1) * bin_size,
    }


def align_macro_context(
    bars_exec: list[dict],
    bars_macro: list[dict],
    ema_period: int = 200,
    fast_ema_period: int = 50,
    slope_lookback: int = 5,
) -> list[dict | None]:
    closes_m = [b["close"] for b in bars_macro]
    ema200_m = compute_ema(closes_m, ema_period)
    ema50_m = compute_ema(closes_m, fast_ema_period)

    aligned: list[dict | None] = []
    j = -1
    n_m = len(bars_macro)

    for b_ex in bars_exec:
        ct = b_ex["close_time"]
        while j + 1 < n_m and bars_macro[j + 1]["close_time"] <= ct:
            j += 1

        if (
            j < slope_lookback
            or ema200_m[j] is None
            or ema200_m[j - slope_lookback] is None
            or ema50_m[j] is None
            or ema50_m[j - slope_lookback] is None
        ):
            aligned.append(None)
            continue

        cm = bars_macro[j]["close"]
        e200 = ema200_m[j]
        e200_prev = ema200_m[j - slope_lookback]
        e50 = ema50_m[j]
        e50_prev = ema50_m[j - slope_lookback]
        dist_pct = (cm - e200) / e200

        if cm > e200 and cm > e50:
            regime = "BULLISH"
        elif cm < e200 and cm < e50:
            regime = "BEARISH"
        else:
            regime = "NEUTRAL"

        aligned.append(
            {
                "regime": regime,
                "close_macro": cm,
                "ema200_macro": e200,
                "ema50_macro": e50,
                "ema_slope_up": e200 > e200_prev,
                "ema50_slope_up": e50 > e50_prev,
                "dist_pct": dist_pct,
            }
        )
    return aligned


def build_btc_daily_regime(
    leader_bars_macro: list[dict],
    macro_ema_period: int = 200,
    fast_ema_period: int = 50,
    slope_lookback: int = 5,
) -> list[tuple[int, str]]:
    """
    Zero-lookahead 3-state BTC Daily Regime Switch:
      - BULL:    Close > 200 EMA AND Close > 50 EMA
      - BEAR:    Close < 200 EMA AND Close < 50 EMA AND 50 EMA sloping down
      - NEUTRAL: Dead-zone between EMAs (100% cash, no new entries)
    """
    closes = [b["close"] for b in leader_bars_macro]
    ema200 = compute_ema(closes, macro_ema_period)
    ema50 = compute_ema(closes, fast_ema_period)

    series: list[tuple[int, str]] = []
    for i, b in enumerate(leader_bars_macro):
        e200 = ema200[i]
        e50 = ema50[i]
        e50_prev = ema50[i - slope_lookback] if i >= slope_lookback else None

        if e200 is None or e50 is None or e50_prev is None:
            regime = "NEUTRAL"
        elif b["close"] > e200 and b["close"] > e50:
            regime = "BULL"
        elif b["close"] < e200 and b["close"] < e50 and e50 < e50_prev:
            regime = "BEAR"
        else:
            regime = "NEUTRAL"

        series.append((b["close_time"], regime))
    return series


def align_leader_regime(
    bars_exec: list[dict],
    leader_series: list[tuple[int, str]] | None,
) -> list[str]:
    if not leader_series:
        return ["NEUTRAL"] * len(bars_exec)
    aligned: list[str] = []
    k = -1
    n_lead = len(leader_series)
    for b in bars_exec:
        ct = b["close_time"]
        while k + 1 < n_lead and leader_series[k + 1][0] <= ct:
            k += 1
        aligned.append(leader_series[k][1] if k >= 0 else "NEUTRAL")
    return aligned


def align_latest_funding(
    bars_exec: list[dict],
    funding_rows: list[dict],
) -> list[float | None]:
    """Zero-lookahead: maps the most recent strictly settled funding rate <= bar close_time."""
    aligned: list[float | None] = []
    k = -1
    n_f = len(funding_rows)
    for b in bars_exec:
        ct = b["close_time"]
        while k + 1 < n_f and funding_rows[k + 1]["funding_time"] <= ct:
            k += 1
        aligned.append(funding_rows[k]["funding_rate"] if k >= 0 else None)
    return aligned
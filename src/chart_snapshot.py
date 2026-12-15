import io
import math
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


def _load_font(size: int, bold: bool = False, mono: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    if mono:
        candidates = [
            "DejaVuSansMono-Bold.ttf" if bold else "DejaVuSansMono.ttf",
            "consolab.ttf" if bold else "consola.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf"
            if bold
            else "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
        ]
    else:
        candidates = [
            "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf",
            "segoeuib.ttf" if bold else "segoeui.ttf",
            "arialbd.ttf" if bold else "arial.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
            if bold
            else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]
    for path in candidates:
        try:
            return ImageFont.truetype(path, size=size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _fmt_px(px: float) -> str:
    if px >= 1000:
        return f"{px:,.2f}"
    if px >= 10:
        return f"{px:,.3f}"
    if px >= 1:
        return f"{px:,.4f}"
    return f"{px:,.5f}"


def _fmt_myt_header(ms: int) -> str:
    dt = datetime.fromtimestamp((ms / 1000.0) + 8 * 3600, tz=timezone.utc)
    return dt.strftime("%d %b %Y · %H:%M MYT")


def _draw_dashed_line(
    draw: ImageDraw.ImageDraw,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    fill: tuple[int, int, int, int],
    width: int = 1,
    dash: int = 8,
    gap: int = 5,
) -> None:
    if x1 <= x0:
        return
    x = x0
    while x < x1:
        nx = min(x + dash, x1)
        draw.line([(x, y0), (nx, y1)], fill=fill, width=width)
        x += dash + gap


def _resolve_tag_positions(
    tags: list[dict],
    y_min: float,
    y_max: float,
    min_gap: float = 25.0,
) -> list[dict]:
    """Prevents right-axis price pills from overlapping or clipping outside the price pane."""
    ordered = sorted(tags, key=lambda t: t["y"])
    for t in ordered:
        t["y"] = max(y_min, min(y_max, t["y"]))

    for i in range(1, len(ordered)):
        if ordered[i]["y"] - ordered[i - 1]["y"] < min_gap:
            ordered[i]["y"] = ordered[i - 1]["y"] + min_gap

    overflow = ordered[-1]["y"] - y_max
    if overflow > 0:
        for t in ordered:
            t["y"] -= overflow
        for i in range(len(ordered) - 2, -1, -1):
            if ordered[i + 1]["y"] - ordered[i]["y"] < min_gap:
                ordered[i]["y"] = ordered[i + 1]["y"] - min_gap

    for t in ordered:
        t["y"] = max(y_min, min(y_max, t["y"]))
    return ordered


def render_trade_snapshot(
    symbol: str,
    side: str,
    bars: list[dict],
    rvwap_series: list[float | None],
    vol_ma_series: list[float | None],
    entry_limit: float,
    stop_loss: float,
    tp1_price: float,
    breakout_level: float,
    vp_edge_price: float | None,
    vp_edge_label: str,
    confluence_score: int,
    signal_close_ms: int,
    strategy_label: str = "V4 PERP L/S · 1.0x ISOLATED",
    be_trigger_r: float = 2.0,
    lookback_bars: int = 64,
    timeframe_label: str = "4H",
    dc_label_prefix: str = "20D",
    vwap_label: str = "7D Rolling VWAP",
    tp_label: str = "TP1",
) -> bytes:
    """
    Renders a lightweight 1280x720 dark-mode trade-idea chart PNG in memory
    featuring candlesticks, TradingView-style green/red R:R ratio box,
    20D breakout level, 30D VAH/VAL, 7D Rolling VWAP, and Volume + Vol MA20.
    """
    W, H = 1280, 720
    BG = (11, 15, 23, 255)
    PANEL = (15, 21, 32, 255)
    GRID = (30, 41, 59, 140)
    BORDER = (38, 50, 68, 255)
    TEXT_PRI = (241, 245, 249, 255)
    TEXT_SEC = (148, 163, 184, 255)
    TEXT_DIM = (100, 116, 139, 255)

    BULL_BODY = (16, 185, 129, 255)
    BEAR_BODY = (244, 63, 94, 255)
    BULL_VOL = (16, 185, 129, 90)
    BEAR_VOL = (244, 63, 94, 90)

    TP_FILL = (16, 185, 129, 44)
    TP_BORDER = (16, 185, 129, 215)
    SL_FILL = (244, 63, 94, 44)
    SL_BORDER = (244, 63, 94, 215)
    ENTRY_CLR = (226, 232, 240, 245)

    DC_CLR = (245, 158, 11, 195)     # Amber: 20D High/Low
    VP_CLR = (167, 139, 250, 185)    # Violet: 30D VAH/VAL
    VWAP_CLR = (56, 189, 248, 225)   # Cyan: 7D Rolling VWAP
    VOLMA_CLR = (245, 158, 11, 180)  # Amber: Volume MA20

    img = Image.new("RGBA", (W, H), BG)
    draw = ImageDraw.Draw(img, "RGBA")

    f_title = _load_font(24, bold=True)
    f_badge = _load_font(13, bold=True)
    f_meta = _load_font(14, bold=False)
    f_axis = _load_font(12, bold=False, mono=True)
    f_tag = _load_font(12, bold=True, mono=True)
    f_box = _load_font(12, bold=True)
    f_foot = _load_font(12, bold=False)

    vis_bars = bars[-lookback_bars:]
    vis_vwap = rvwap_series[-len(vis_bars) :]
    vis_volma = vol_ma_series[-len(vis_bars) :]
    n_bars = len(vis_bars)
    proj_bars = 14
    total_slots = n_bars + proj_bars

    pad_l = 28
    pad_r = 122
    header_h = 68
    footer_h = 44
    chart_top = header_h + 10
    chart_bottom = H - footer_h - 10
    vol_h = 92
    price_bottom = chart_bottom - vol_h - 14
    price_top = chart_top + 12
    plot_l = pad_l
    plot_r = W - pad_r
    plot_w = plot_r - plot_l

    draw.rounded_rectangle(
        [(plot_l, chart_top), (plot_r, chart_bottom)],
        radius=10,
        fill=PANEL,
        outline=BORDER,
        width=1,
    )

    is_long = side.upper() == "LONG"
    side_bg = (16, 185, 129, 36) if is_long else (244, 63, 94, 36)
    side_fg = (52, 211, 153, 255) if is_long else (251, 113, 133, 255)
    side_txt = "LONG BREAKOUT" if is_long else "SHORT BREAKDOWN"

    title_txt = f"{symbol}  ·  {timeframe_label}"
    draw.text((pad_l, 20), title_txt, font=f_title, fill=TEXT_PRI)
    title_w = draw.textlength(title_txt, font=f_title)

    bx = pad_l + int(title_w) + 18
    bw = int(draw.textlength(side_txt, font=f_badge)) + 20
    draw.rounded_rectangle([(bx, 22), (bx + bw, 46)], radius=6, fill=side_bg, outline=side_fg, width=1)
    draw.text((bx + 10, 27), side_txt, font=f_badge, fill=side_fg)

    score_txt = f"SCORE {confluence_score}/100"
    sx = bx + bw + 10
    sw = int(draw.textlength(score_txt, font=f_badge)) + 20
    draw.rounded_rectangle([(sx, 22), (sx + sw, 46)], radius=6, fill=(30, 41, 59, 255), outline=BORDER, width=1)
    draw.text((sx + 10, 27), score_txt, font=f_badge, fill=TEXT_PRI)

    ts_txt = _fmt_myt_header(signal_close_ms)
    ts_w = draw.textlength(ts_txt, font=f_meta)
    draw.text((W - pad_l - ts_w, 18), ts_txt, font=f_meta, fill=TEXT_PRI)
    st_w = draw.textlength(strategy_label, font=f_foot)
    draw.text((W - pad_l - st_w, 38), strategy_label, font=f_foot, fill=TEXT_DIM)

    # Price scaling including candles, ratio box, and key structural levels
    price_pts = [entry_limit, stop_loss, tp1_price, breakout_level]
    if vp_edge_price is not None and math.isfinite(vp_edge_price):
        price_pts.append(vp_edge_price)
    for b in vis_bars:
        price_pts.append(b["high"])
        price_pts.append(b["low"])
    for v in vis_vwap:
        if v is not None and math.isfinite(v):
            price_pts.append(v)

    p_min = min(price_pts)
    p_max = max(price_pts)
    p_span = max(p_max - p_min, p_max * 0.01, 1e-9)
    p_min -= p_span * 0.07
    p_max += p_span * 0.07

    def py(price: float) -> float:
        return price_top + (p_max - price) / (p_max - p_min) * (price_bottom - price_top)

    step_x = plot_w / (total_slots + 1.0)

    def bx_center(idx: int) -> float:
        return plot_l + (idx + 1.0) * step_x

    # Horizontal gridlines & right-axis price ticks
    n_grid = 5
    for g in range(n_grid + 1):
        val = p_max - (g / n_grid) * (p_max - p_min)
        y = py(val)
        draw.line([(plot_l + 1, y), (plot_r - 1, y)], fill=GRID, width=1)
        draw.text((plot_r + 10, y - 7), _fmt_px(val), font=f_axis, fill=TEXT_DIM)

    # Volume pane divider
    sep_y = price_bottom + 7
    draw.line([(plot_l + 1, sep_y), (plot_r - 1, sep_y)], fill=BORDER, width=1)
    draw.text((plot_l + 10, sep_y + 4), "VOL (20 MA)", font=f_foot, fill=TEXT_DIM)

    # Structural reference lines: Donchian Breakout + optional Volume Profile edge
    y_dc = py(breakout_level)
    _draw_dashed_line(draw, plot_l + 4, y_dc, plot_r - 4, y_dc, fill=DC_CLR, width=1, dash=8, gap=5)

    dc_lbl = f"{dc_label_prefix} HIGH" if is_long else f"{dc_label_prefix} LOW"
    if vp_edge_price is not None and math.isfinite(vp_edge_price):
        y_vp = py(vp_edge_price)
        _draw_dashed_line(draw, plot_l + 4, y_vp, plot_r - 4, y_vp, fill=VP_CLR, width=1, dash=3, gap=5)
        if abs(y_dc - y_vp) < 16:
            draw.text((plot_l + 10, min(y_dc, y_vp) - 15), f"{dc_lbl} / {vp_edge_label}", font=f_foot, fill=DC_CLR)
        else:
            draw.text((plot_l + 10, y_dc - 15), dc_lbl, font=f_foot, fill=DC_CLR)
            draw.text((plot_l + 10, y_vp - 15), vp_edge_label, font=f_foot, fill=VP_CLR)
    else:
        draw.text((plot_l + 10, y_dc - 15), dc_lbl, font=f_foot, fill=DC_CLR)

    # 7D Rolling VWAP curve
    vwap_pts = [
        (bx_center(idx), py(v))
        for idx, v in enumerate(vis_vwap)
        if v is not None and math.isfinite(v)
    ]
    if len(vwap_pts) >= 2:
        draw.line(vwap_pts, fill=VWAP_CLR, width=2)

    # TradingView-style Green/Red Risk-Reward Ratio Box
    box_x0 = bx_center(n_bars - 1)
    box_x1 = plot_r - 8
    y_entry = py(entry_limit)
    y_sl = py(stop_loss)
    y_tp = py(tp1_price)

    tp_top, tp_bot = min(y_entry, y_tp), max(y_entry, y_tp)
    sl_top, sl_bot = min(y_entry, y_sl), max(y_entry, y_sl)
    draw.rectangle([(box_x0, tp_top), (box_x1, tp_bot)], fill=TP_FILL, outline=TP_BORDER, width=1)
    draw.rectangle([(box_x0, sl_top), (box_x1, sl_bot)], fill=SL_FILL, outline=SL_BORDER, width=1)
    draw.line([(box_x0, y_entry), (box_x1, y_entry)], fill=ENTRY_CLR, width=2)

    tp_pct = abs(tp1_price - entry_limit) / entry_limit * 100.0
    sl_pct = abs(stop_loss - entry_limit) / entry_limit * 100.0
    tp_box_txt = f"{tp_label} +{be_trigger_r:.1f}R (+{tp_pct:.1f}%)"
    sl_box_txt = f"SL -1.0R (-{sl_pct:.1f}%)"
    box_cx = (box_x0 + box_x1) / 2.0

    if (tp_bot - tp_top) >= 20:
        tw = draw.textlength(tp_box_txt, font=f_box)
        draw.text((box_cx - tw / 2.0, (tp_top + tp_bot) / 2.0 - 7), tp_box_txt, font=f_box, fill=(110, 231, 183, 255))
    if (sl_bot - sl_top) >= 20:
        sw_t = draw.textlength(sl_box_txt, font=f_box)
        draw.text((box_cx - sw_t / 2.0, (sl_top + sl_bot) / 2.0 - 7), sl_box_txt, font=f_box, fill=(253, 164, 175, 255))

    # Subtle highlight behind the signal candle
    sig_x = bx_center(n_bars - 1)
    candle_w = max(4, int(step_x * 0.62))
    draw.rectangle(
        [(sig_x - candle_w * 0.9, price_top), (sig_x + candle_w * 0.9, price_bottom)],
        fill=(255, 255, 255, 16),
    )

    # Candlesticks
    for idx, b in enumerate(vis_bars):
        cx = bx_center(idx)
        up = b["close"] >= b["open"]
        clr = BULL_BODY if up else BEAR_BODY
        yh, yl = py(b["high"]), py(b["low"])
        yo, yc = py(b["open"]), py(b["close"])
        draw.line([(cx, yh), (cx, yl)], fill=clr, width=1)
        body_top = min(yo, yc)
        body_bot = max(yo, yc)
        if body_bot - body_top < 1.5:
            body_bot = body_top + 1.5
        half = candle_w / 2.0
        draw.rectangle([(cx - half, body_top), (cx + half, body_bot)], fill=clr)

    # Bottom Volume Histogram + Volume MA20
    max_vol = max((b["volume"] for b in vis_bars), default=1.0) or 1.0
    vol_top = sep_y + 20
    vol_bot = chart_bottom - 6
    vol_span = max(vol_bot - vol_top, 10)
    for idx, b in enumerate(vis_bars):
        cx = bx_center(idx)
        up = b["close"] >= b["open"]
        vh = (b["volume"] / max_vol) * vol_span
        half = candle_w / 2.0
        draw.rectangle([(cx - half, vol_bot - vh), (cx + half, vol_bot)], fill=BULL_VOL if up else BEAR_VOL)

    volma_pts = [
        (bx_center(idx), vol_bot - (vm / max_vol) * vol_span)
        for idx, vm in enumerate(vis_volma)
        if vm is not None and math.isfinite(vm)
    ]
    if len(volma_pts) >= 2:
        draw.line(volma_pts, fill=VOLMA_CLR, width=2)

    # Right-axis price pills (collision-free)
    tags = _resolve_tag_positions(
        [
            {"y": y_tp, "text": _fmt_px(tp1_price), "bg": (16, 185, 129, 255), "fg": (9, 13, 20, 255)},
            {"y": y_entry, "text": _fmt_px(entry_limit), "bg": (226, 232, 240, 255), "fg": (15, 23, 42, 255)},
            {"y": y_sl, "text": _fmt_px(stop_loss), "bg": (244, 63, 94, 255), "fg": (255, 255, 255, 255)},
        ],
        y_min=price_top + 12,
        y_max=price_bottom - 12,
    )
    for t in tags:
        ty = t["y"]
        draw.rounded_rectangle([(plot_r + 6, ty - 11), (W - 14, ty + 11)], radius=4, fill=t["bg"])
        draw.text((plot_r + 12, ty - 7), t["text"], font=f_tag, fill=t["fg"])

    # Clean single-line footer legend + date window
    foot_y = H - 30
    legend_items = [(DC_CLR, f"{dc_lbl} ({_fmt_px(breakout_level)})")]
    if vp_edge_price is not None and math.isfinite(vp_edge_price):
        legend_items.append((VP_CLR, f"{vp_edge_label} ({_fmt_px(vp_edge_price)})"))
    legend_items.extend(
        [
            (VWAP_CLR, vwap_label),
            (VOLMA_CLR, "Vol MA20"),
        ]
    )
    lx = pad_l
    for clr, lbl in legend_items:
        draw.rectangle([(lx, foot_y + 4), (lx + 12, foot_y + 10)], fill=clr)
        draw.text((lx + 18, foot_y), lbl, font=f_foot, fill=TEXT_SEC)
        lx += int(draw.textlength(lbl, font=f_foot)) + 36

    d0 = datetime.fromtimestamp((vis_bars[0]["close_time"] / 1000.0) + 8 * 3600, tz=timezone.utc).strftime("%d %b")
    d1 = datetime.fromtimestamp((vis_bars[-1]["close_time"] / 1000.0) + 8 * 3600, tz=timezone.utc).strftime("%d %b")
    span_txt = f"Window: {d0} - {d1} ({n_bars} bars)"
    span_w = draw.textlength(span_txt, font=f_foot)
    draw.text((plot_r - span_w, foot_y), span_txt, font=f_foot, fill=TEXT_DIM)

    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG", optimize=True)
    return buf.getvalue()


if __name__ == "__main__":
    import csv

    root = Path(__file__).resolve().parent.parent
    sample_csv = root / "data" / "raw" / "SOLUSDT_4h.csv"
    if not sample_csv.exists():
        raise SystemExit("Missing data/raw/SOLUSDT_4h.csv — run `python src/fetch_data.py` first.")

    rows = []
    with open(sample_csv, "r", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            rows.append(
                {
                    "open_time": int(r["open_time"]),
                    "open": float(r["open"]),
                    "high": float(r["high"]),
                    "low": float(r["low"]),
                    "close": float(r["close"]),
                    "volume": float(r["volume"]),
                    "close_time": int(r["close_time"]),
                }
            )

    tail = rows[-64:]
    last = tail[-1]
    entry = last["close"] * 1.0025
    sl = entry * 1.04
    tp1 = entry - 2.0 * (sl - entry)
    avg_vol = sum(b["volume"] for b in tail) / len(tail)
    png = render_trade_snapshot(
        symbol="SOLUSDT",
        side="SHORT",
        bars=tail,
        rvwap_series=[b["close"] * 1.015 for b in tail],
        vol_ma_series=[avg_vol for _ in tail],
        entry_limit=entry,
        stop_loss=sl,
        tp1_price=tp1,
        breakout_level=last["close"] * 1.01,
        vp_edge_price=last["close"] * 1.018,
        vp_edge_label="30D VAL",
        confluence_score=95,
        signal_close_ms=last["close_time"],
    )
    out = root / "results" / "preview_chart.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(png)
    print(f"Preview rendered: {out} ({len(png) / 1024:.1f} KB)")
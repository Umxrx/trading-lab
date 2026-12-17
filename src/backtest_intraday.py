import argparse
import csv
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

try:
    from src.strategy.indicators import (
        align_latest_funding,
        align_leader_regime,
        align_macro_context,
        build_btc_daily_regime,
        compute_atr,
        compute_donchian_high,
        compute_donchian_low,
        compute_rolling_vwap,
        compute_volume_ma,
    )
except ImportError:
    from strategy.indicators import (
        align_latest_funding,
        align_leader_regime,
        align_macro_context,
        build_btc_daily_regime,
        compute_atr,
        compute_donchian_high,
        compute_donchian_low,
        compute_rolling_vwap,
        compute_volume_ma,
    )

ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT_DIR / "config_intraday.json"
RESULTS_DIR = ROOT_DIR / "results"


@dataclass
class IntradaySignal:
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
    close_pos: float
    vol_ratio: float
    atr_pct: float
    rolling_vwap: float


def _close_position(bar: dict) -> float:
    span = bar["high"] - bar["low"]
    if span <= 0:
        return 0.0
    return (bar["close"] - bar["low"]) / span


def load_csv(path: Path) -> list[dict]:
    rows: list[dict] = []
    with open(path, "r", encoding="utf-8") as f:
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
    return rows


def load_funding_csv(path: Path) -> list[dict]:
    rows: list[dict] = []
    with open(path, "r", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            rows.append(
                {
                    "funding_time": int(r["funding_time"]),
                    "funding_rate": float(r["funding_rate"]),
                }
            )
    return rows


def map_funding_to_bars(bars: list[dict], funding_rows: list[dict]) -> dict[int, list[float]]:
    mapped: dict[int, list[float]] = {}
    if not bars or not funding_rows:
        return mapped

    f_idx = 0
    n_f = len(funding_rows)
    for b in bars:
        ot = b["open_time"]
        ct = b["close_time"]
        while f_idx < n_f and funding_rows[f_idx]["funding_time"] < ot:
            f_idx += 1
        rates: list[float] = []
        while f_idx < n_f and funding_rows[f_idx]["funding_time"] <= ct:
            rates.append(funding_rows[f_idx]["funding_rate"])
            f_idx += 1
        if rates:
            mapped[ct] = rates
    return mapped


def ms_to_iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def unrealized_pnl(pos: dict, mark_px: float) -> float:
    if pos["side"] == "LONG":
        return (mark_px - pos["entry_price"]) * pos["remaining_qty"]
    return (pos["entry_price"] - mark_px) * pos["remaining_qty"]


def compute_liq_price(side: str, entry_price: float, max_leverage: float, maint_margin: float) -> float:
    if side == "LONG":
        return max(0.0, entry_price * (1.0 - (1.0 / max_leverage) + maint_margin))
    return entry_price * (1.0 + (1.0 / max_leverage) - maint_margin)


def generate_intraday_signals(
    symbol: str,
    bars_exec: list[dict],
    bars_macro: list[dict],
    cfg: dict,
    eval_start_ms: int,
    leader_regime_series: list[tuple[int, str]] | None = None,
    funding_rows: list[dict] | None = None,
) -> list[IntradaySignal]:
    exec_cfg = cfg["execution_sim"]
    strat = cfg["strategy"]

    enable_longs = bool(exec_cfg.get("enable_longs", True))
    enable_shorts = bool(exec_cfg.get("enable_shorts", True))

    use_btc_leader = bool(strat.get("btc_leader_filter", True))
    macro_ema_period = int(strat["macro_ema_period"])
    macro_fast_ema_period = int(strat.get("macro_fast_ema_period", 50))
    entry_dc_bars = int(strat.get("entry_donchian_bars", 48))
    rvwap_bars = int(strat.get("rolling_vwap_bars", 48))
    vwap_slope_bars = int(strat.get("vwap_slope_bars", 6))
    vol_ma_period = int(strat.get("vol_ma_period", 20))
    min_vol_mult = float(strat.get("breakout_vol_multiplier", 1.5))
    max_ext_pct = float(strat.get("max_breakout_extension_pct", 0.015))
    min_close_pos = float(strat.get("min_breakout_close_pos", 0.65))
    blocked_hours = set(int(h) for h in strat.get("blocked_utc_hours", []))
    atr_mult = float(strat.get("atr_stop_multiplier", 2.5))
    min_stop_dist = float(strat.get("min_stop_dist_pct", 0.012))
    max_stop_dist = float(strat.get("max_stop_dist_pct", 0.035))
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

    signals: list[IntradaySignal] = []
    start_idx = max(entry_dc_bars, rvwap_bars + vwap_slope_bars, vol_ma_period, 20)

    for i in range(start_idx, len(bars_exec)):
        bar = bars_exec[i]
        if bar["close_time"] < eval_start_ms:
            continue
        if blocked_hours:
            bar_hour = datetime.fromtimestamp(bar["close_time"] / 1000.0, tz=timezone.utc).hour
            if bar_hour in blocked_hours:
                continue

        btc_reg = leader_regimes[i]
        if btc_reg == "NEUTRAL":
            continue

        m = macro_ctx[i]
        atr = atrs[i]
        vol_ma = vol_mas[i]
        rv = rvwaps[i]
        rv_prev = rvwaps[i - vwap_slope_bars]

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
        close_pos = _close_position(bar)

        # ---------- LONG BREAKOUT ----------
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
            if close_pos < min_close_pos:
                continue
            if fund_rate is not None and fund_rate > max_long_fund:
                continue

            stop_loss = entry_ref - atr_mult * atr
            stop_dist = (entry_ref - stop_loss) / entry_ref
            if not (min_stop_dist <= stop_dist <= max_stop_dist):
                continue

            score = 65
            if vol_ratio >= 2.2:
                score += 15
            elif vol_ratio >= 1.8:
                score += 10
            if close_pos >= 0.78:
                score += 10
            if m["ema_slope_up"]:
                score += 5
            if m["ema50_slope_up"]:
                score += 5

            signals.append(
                IntradaySignal(
                    side="LONG",
                    symbol=symbol,
                    bar_index=i,
                    close_time=bar["close_time"],
                    playbook="V5_30M_LONG_BREAKOUT",
                    entry_ref=entry_ref,
                    stop_loss=stop_loss,
                    breakout_level=dc_high,
                    confluence_score=score,
                    macro_regime=m["regime"],
                    close_pos=close_pos,
                    vol_ratio=vol_ratio,
                    atr_pct=atr / entry_ref,
                    rolling_vwap=r_vwap,
                )
            )

        # ---------- SHORT BREAKDOWN ----------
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
            if close_pos > (1.0 - min_close_pos):
                continue
            if fund_rate is not None and fund_rate < min_short_fund:
                continue

            stop_loss = entry_ref + atr_mult * atr
            stop_dist = (stop_loss - entry_ref) / entry_ref
            if not (min_stop_dist <= stop_dist <= max_stop_dist):
                continue

            score = 65
            if vol_ratio >= 2.2:
                score += 15
            elif vol_ratio >= 1.8:
                score += 10
            if close_pos <= 0.22:
                score += 10
            if not m["ema_slope_up"]:
                score += 5
            if not m["ema50_slope_up"]:
                score += 5

            signals.append(
                IntradaySignal(
                    side="SHORT",
                    symbol=symbol,
                    bar_index=i,
                    close_time=bar["close_time"],
                    playbook="V5_30M_SHORT_BREAKDOWN",
                    entry_ref=entry_ref,
                    stop_loss=stop_loss,
                    breakout_level=dc_low,
                    confluence_score=score,
                    macro_regime=m["regime"],
                    close_pos=close_pos,
                    vol_ratio=vol_ratio,
                    atr_pct=atr / entry_ref,
                    rolling_vwap=r_vwap,
                )
            )

    return signals


def summarize_trades(trades: list[dict], initial_cap: float, days: float) -> dict:
    count = len(trades)
    if count == 0:
        return {
            "total_trades": 0,
            "trades_per_week": 0.0,
            "win_rate_pct": 0.0,
            "profit_factor": 0.0,
            "avg_r": 0.0,
            "gross_pnl_usd": 0.0,
            "total_fees_usd": 0.0,
            "total_funding_usd": 0.0,
            "net_pnl_usd": 0.0,
            "ending_equity_usd": round(initial_cap, 2),
            "net_return_pct": 0.0,
            "max_drawdown_pct": 0.0,
            "statistically_weak": True,
        }

    wins = [t for t in trades if t["net_pnl_usd"] > 0]
    losses = [t for t in trades if t["net_pnl_usd"] <= 0]
    gross_wins = sum(t["net_pnl_usd"] for t in wins)
    gross_losses = abs(sum(t["net_pnl_usd"] for t in losses))

    pf = round(gross_wins / gross_losses, 2) if gross_losses > 0 else 999.0
    net_pnl = sum(t["net_pnl_usd"] for t in trades)
    gross_pnl = sum(t["gross_pnl_usd"] for t in trades)
    total_fees = sum(t["fees_usd"] for t in trades)
    total_funding = sum(t["funding_pnl_usd"] for t in trades)
    avg_r = sum(t["r_multiple"] for t in trades) / count

    eq = initial_cap
    peak = initial_cap
    max_dd = 0.0
    for t in trades:
        eq += t["net_pnl_usd"]
        peak = max(peak, eq)
        dd = (peak - eq) / peak if peak > 0 else 0.0
        max_dd = max(max_dd, dd)

    weeks = max(days / 7.0, 1e-6)
    return {
        "total_trades": count,
        "trades_per_week": round(count / weeks, 2),
        "win_rate_pct": round((len(wins) / count) * 100.0, 2),
        "profit_factor": pf,
        "avg_r": round(avg_r, 3),
        "gross_pnl_usd": round(gross_pnl, 4),
        "total_fees_usd": round(total_fees, 4),
        "total_funding_usd": round(total_funding, 4),
        "net_pnl_usd": round(net_pnl, 4),
        "ending_equity_usd": round(initial_cap + net_pnl, 2),
        "net_return_pct": round((net_pnl / initial_cap) * 100.0, 2),
        "max_drawdown_pct": round(max_dd * 100.0, 2),
        "statistically_weak": count < 30,
    }


def _build_trade_record(
    sig: IntradaySignal,
    entry_mode: str,
    entry_time_ms: int,
    exit_time_ms: int,
    entry_price: float,
    be_trigger_px: float,
    exit_price: float,
    notional_usd: float,
    margin_usd: float,
    exit_reason: str,
    gross_pnl: float,
    fees_usd: float,
    funding_pnl: float,
    initial_risk_usd: float,
) -> dict:
    net_pnl = gross_pnl - fees_usd + funding_pnl
    r_mult = net_pnl / initial_risk_usd if initial_risk_usd > 0 else 0.0
    return {
        "side": sig.side,
        "symbol": sig.symbol,
        "playbook": sig.playbook,
        "entry_mode": entry_mode,
        "entry_time_ms": entry_time_ms,
        "entry_time": ms_to_iso(entry_time_ms),
        "exit_time": ms_to_iso(exit_time_ms),
        "entry_price": round(entry_price, 6),
        "stop_loss": round(sig.stop_loss, 6),
        "be_trigger_px": round(be_trigger_px, 6),
        "exit_price": round(exit_price, 6),
        "notional_usd": round(notional_usd, 2),
        "margin_usd": round(margin_usd, 2),
        "exit_reason": exit_reason,
        "gross_pnl_usd": round(gross_pnl, 4),
        "fees_usd": round(fees_usd, 4),
        "funding_pnl_usd": round(funding_pnl, 4),
        "net_pnl_usd": round(net_pnl, 4),
        "r_multiple": round(r_mult, 3),
        "confluence_score": sig.confluence_score,
        "macro_regime": sig.macro_regime,
        "level_price": round(sig.breakout_level, 6),
        "close_pos": round(sig.close_pos, 3),
        "vol_ratio": round(sig.vol_ratio, 2),
        "atr_pct": round(sig.atr_pct * 100.0, 2),
        "rolling_vwap": round(sig.rolling_vwap, 6),
    }


def simulate_intraday_portfolio(
    symbols: list[str],
    bars_by_sym: dict[str, list[dict]],
    bar_lookup: dict[str, dict[int, dict]],
    long_exit_dc_lookup: dict[str, dict[int, float | None]],
    short_exit_dc_lookup: dict[str, dict[int, float | None]],
    funding_by_bar: dict[str, dict[int, list[float]]],
    signals_by_sym_time: dict[tuple[str, int], IntradaySignal],
    timeline: list[int],
    exec_cfg: dict,
    fee_profile: dict,
    use_maker: bool,
    allowed_sides: set[str] | None = None,
) -> tuple[list[dict], dict]:
    initial_cap = float(exec_cfg["initial_capital_usd"])
    max_leverage = max(1.0, float(exec_cfg.get("max_leverage", 2.0)))
    maint_margin = float(exec_cfg.get("maintenance_margin_pct", 0.005))
    min_order_usd = float(exec_cfg.get("min_order_usd", 10.0))

    risk_pct = float(exec_cfg.get("risk_per_trade_pct", 0.02))
    max_open_positions = int(exec_cfg.get("max_open_positions", 2))
    max_pos_eq_pct = float(exec_cfg.get("max_position_equity_pct", 0.90))

    limit_discount = float(exec_cfg.get("maker_limit_discount_pct", 0.0010))
    limit_expiry_bars = int(exec_cfg.get("maker_limit_expiry_bars", 2))
    cooldown_ms = int(float(exec_cfg.get("post_sl_cooldown_hours", 4)) * 3_600_000)
    be_trigger_r = float(exec_cfg.get("breakeven_trigger_r", 1.5))
    profit_lock_r = float(exec_cfg.get("profit_lock_r", 0.5))

    maker_fee = float(fee_profile["maker_fee_pct"])
    taker_fee = float(fee_profile["taker_fee_pct"])
    slippage = float(fee_profile["slippage_pct"])

    entry_mode_str = "MAKER_LIMIT" if use_maker else "MARKET_OPEN"
    sides_ok = allowed_sides if allowed_sides is not None else {"LONG", "SHORT"}

    cash = initial_cap
    pending_orders: dict[str, dict] = {}
    open_positions: dict[str, dict] = {}
    sl_cooldown_until: dict[str, int] = {}
    closed_trades: list[dict] = []

    counters = {
        "signals_skipped_already_open": 0,
        "signals_blocked_by_cooldown": 0,
        "signals_blocked_by_max_pos": 0,
        "signals_blocked_by_min_order": 0,
        "unfilled_limit_orders": 0,
        "gap_canceled_orders": 0,
        "liquidations": 0,
    }

    def current_equity(ts: int) -> float:
        eq = cash
        for sym, pos in open_positions.items():
            b = bar_lookup[sym].get(ts)
            px = b["close"] if b else pos["entry_price"]
            eq += pos["margin_locked"] + unrealized_pnl(pos, px)
        return eq

    for ts in timeline:
        # 1. Manage existing open positions (Funding -> Liquidation -> Stop -> BE Arm -> 12H Donchian Trail)
        for sym in list(open_positions.keys()):
            b = bar_lookup[sym].get(ts)
            if b is None:
                continue
            pos = open_positions[sym]
            side = pos["side"]

            rates = funding_by_bar.get(sym, {}).get(ts)
            if rates and pos["remaining_qty"] > 0:
                mark_notional = pos["remaining_qty"] * b["open"]
                for rate in rates:
                    cf = (-mark_notional * rate) if side == "LONG" else (mark_notional * rate)
                    cash += cf
                    pos["total_funding"] += cf

            exited_all = False
            exit_reason = ""
            final_exit_px = 0.0

            hit_liq = (b["low"] <= pos["liq_price"]) if side == "LONG" else (b["high"] >= pos["liq_price"])
            hit_sl = (b["low"] <= pos["current_sl"]) if side == "LONG" else (b["high"] >= pos["current_sl"])

            if hit_liq:
                liq_px = pos["liq_price"]
                pnl_rem = unrealized_pnl(pos, liq_px)
                rem_eq = pos["margin_locked"] + pnl_rem
                liq_penalty = max(0.0, rem_eq)
                if rem_eq < 0:
                    cash += rem_eq
                pos["realized_gross"] += pnl_rem
                pos["total_fees"] += liq_penalty
                pos["margin_locked"] = 0.0
                pos["remaining_qty"] = 0.0
                exited_all = True
                final_exit_px = liq_px
                exit_reason = "LIQUIDATION"
                counters["liquidations"] += 1

            elif hit_sl:
                fill_px = (
                    pos["current_sl"] * (1.0 - slippage)
                    if side == "LONG"
                    else pos["current_sl"] * (1.0 + slippage)
                )
                pnl_rem = unrealized_pnl(pos, fill_px)
                fee = (pos["remaining_qty"] * fill_px) * taker_fee
                cash += pos["margin_locked"] + pnl_rem - fee
                pos["realized_gross"] += pnl_rem
                pos["total_fees"] += fee
                pos["margin_locked"] = 0.0
                pos["remaining_qty"] = 0.0
                exited_all = True
                final_exit_px = fill_px
                exit_reason = "BE_STOP" if pos["be_armed"] else "STOP_LOSS"

            else:
                # Lock in +profit_lock_r (fee-adjusted) once +1.5R is touched (legal on $10 orders)
                hit_be = (
                    (b["high"] >= pos["be_trigger_px"])
                    if side == "LONG"
                    else (b["low"] <= pos["be_trigger_px"])
                )
                if not pos["be_armed"] and hit_be:
                    entry_fee_ref = maker_fee if use_maker else taker_fee
                    lock_offset = profit_lock_r * pos["risk_per_unit"]
                    if side == "LONG":
                        be_px = pos["entry_price"] * (1.0 + entry_fee_ref + taker_fee + slippage) + lock_offset
                        pos["current_sl"] = max(pos["current_sl"], be_px)
                    else:
                        be_px = pos["entry_price"] * (1.0 - entry_fee_ref - taker_fee - slippage) - lock_offset
                        pos["current_sl"] = min(pos["current_sl"], be_px)
                    pos["be_armed"] = True

                # Structural 12H Donchian close trail on 100% of position
                if side == "LONG":
                    dc_exit = long_exit_dc_lookup[sym].get(ts)
                    trail_hit = dc_exit is not None and b["close"] < dc_exit
                else:
                    dc_exit = short_exit_dc_lookup[sym].get(ts)
                    trail_hit = dc_exit is not None and b["close"] > dc_exit

                if trail_hit:
                    fill_px = (
                        b["close"] * (1.0 - slippage)
                        if side == "LONG"
                        else b["close"] * (1.0 + slippage)
                    )
                    pnl_rem = unrealized_pnl(pos, fill_px)
                    fee = (pos["remaining_qty"] * fill_px) * taker_fee
                    cash += pos["margin_locked"] + pnl_rem - fee
                    pos["realized_gross"] += pnl_rem
                    pos["total_fees"] += fee
                    pos["margin_locked"] = 0.0
                    pos["remaining_qty"] = 0.0
                    exited_all = True
                    final_exit_px = fill_px
                    exit_reason = "BE_ARMED_12H_TRAIL" if pos["be_armed"] else "DONCHIAN_12H_TRAIL"

            if exited_all:
                if exit_reason in ("STOP_LOSS", "LIQUIDATION") and cooldown_ms > 0:
                    sl_cooldown_until[sym] = ts + cooldown_ms

                closed_trades.append(
                    _build_trade_record(
                        sig=pos["signal"],
                        entry_mode=entry_mode_str,
                        entry_time_ms=pos["entry_time"],
                        exit_time_ms=ts,
                        entry_price=pos["entry_price"],
                        be_trigger_px=pos["be_trigger_px"],
                        exit_price=final_exit_px,
                        notional_usd=pos["notional_usd"],
                        margin_usd=pos["initial_margin"],
                        exit_reason=exit_reason,
                        gross_pnl=pos["realized_gross"],
                        fees_usd=pos["total_fees"],
                        funding_pnl=pos["total_funding"],
                        initial_risk_usd=pos["initial_risk_usd"],
                    )
                )
                del open_positions[sym]

        # 2. Check pending entry orders in descending confluence_score priority
        ordered_pending = sorted(
            pending_orders.keys(),
            key=lambda s: (
                -pending_orders[s]["signal"].confluence_score,
                -pending_orders[s]["signal"].vol_ratio,
                s,
            ),
        )
        for sym in ordered_pending:
            b = bar_lookup[sym].get(ts)
            if b is None:
                continue
            if ts < sl_cooldown_until.get(sym, 0):
                del pending_orders[sym]
                continue
            if len(open_positions) >= max_open_positions:
                counters["signals_blocked_by_max_pos"] += 1
                del pending_orders[sym]
                continue

            pend = pending_orders[sym]
            sig: IntradaySignal = pend["signal"]
            side = sig.side
            pend["bars_waited"] += 1

            # Gap guard: cancel if bar opens already past hard stop
            if (side == "LONG" and b["open"] <= sig.stop_loss) or (
                side == "SHORT" and b["open"] >= sig.stop_loss
            ):
                counters["gap_canceled_orders"] += 1
                del pending_orders[sym]
                continue

            filled = False
            fill_price = 0.0
            entry_fee_rate = maker_fee if use_maker else taker_fee

            if use_maker:
                if side == "LONG":
                    limit_px = sig.entry_ref * (1.0 - limit_discount)
                    if b["low"] <= limit_px:
                        fill_price = min(b["open"], limit_px)
                        filled = True
                else:
                    limit_px = sig.entry_ref * (1.0 + limit_discount)
                    if b["high"] >= limit_px:
                        fill_price = max(b["open"], limit_px)
                        filled = True
            else:
                fill_price = (
                    b["open"] * (1.0 + slippage)
                    if side == "LONG"
                    else b["open"] * (1.0 - slippage)
                )
                filled = True

            if filled and sym not in open_positions:
                eq = current_equity(ts)
                stop_dist_pct = (
                    (fill_price - sig.stop_loss) / fill_price
                    if side == "LONG"
                    else (sig.stop_loss - fill_price) / fill_price
                )
                if stop_dist_pct > 0.003:
                    risk_usd = eq * risk_pct
                    # Floor target_notional at $10 min order (bounded by max_stop_dist 3.5% -> <=3.5% risk on $10)
                    target_notional = max(risk_usd / stop_dist_pct, min_order_usd)
                    max_notional_eq = eq * max_pos_eq_pct * max_leverage
                    max_affordable = cash / ((1.0 / max_leverage) + entry_fee_rate)
                    notional = min(target_notional, max_notional_eq, max_affordable)

                    if notional < min_order_usd:
                        counters["signals_blocked_by_min_order"] += 1
                    else:
                        margin_locked = notional / max_leverage
                        fee = notional * entry_fee_rate
                        cash -= margin_locked + fee
                        qty = notional / fill_price
                        risk_per_unit = (
                            (fill_price - sig.stop_loss)
                            if side == "LONG"
                            else (sig.stop_loss - fill_price)
                        )
                        actual_risk_usd = qty * risk_per_unit
                        be_trigger_px = (
                            fill_price + be_trigger_r * risk_per_unit
                            if side == "LONG"
                            else fill_price - be_trigger_r * risk_per_unit
                        )
                        liq_px = compute_liq_price(side, fill_price, max_leverage, maint_margin)

                        same_bar_liq = (b["low"] <= liq_px) if side == "LONG" else (b["high"] >= liq_px)
                        same_bar_sl = (
                            (b["low"] <= sig.stop_loss)
                            if side == "LONG"
                            else (b["high"] >= sig.stop_loss)
                        )

                        if same_bar_liq:
                            gross = (
                                (liq_px - fill_price) * qty
                                if side == "LONG"
                                else (fill_price - liq_px) * qty
                            )
                            rem_eq = margin_locked + gross
                            liq_penalty = max(0.0, rem_eq)
                            if rem_eq < 0:
                                cash += rem_eq
                            counters["liquidations"] += 1
                            if cooldown_ms > 0:
                                sl_cooldown_until[sym] = ts + cooldown_ms
                            closed_trades.append(
                                _build_trade_record(
                                    sig=sig,
                                    entry_mode=entry_mode_str,
                                    entry_time_ms=ts,
                                    exit_time_ms=ts,
                                    entry_price=fill_price,
                                    be_trigger_px=be_trigger_px,
                                    exit_price=liq_px,
                                    notional_usd=notional,
                                    margin_usd=margin_locked,
                                    exit_reason="SAME_BAR_LIQUIDATION",
                                    gross_pnl=gross,
                                    fees_usd=fee + liq_penalty,
                                    funding_pnl=0.0,
                                    initial_risk_usd=actual_risk_usd,
                                )
                            )
                        elif same_bar_sl:
                            sl_px = (
                                sig.stop_loss * (1.0 - slippage)
                                if side == "LONG"
                                else sig.stop_loss * (1.0 + slippage)
                            )
                            gross = (
                                (sl_px - fill_price) * qty
                                if side == "LONG"
                                else (fill_price - sl_px) * qty
                            )
                            sl_fee = (qty * sl_px) * taker_fee
                            cash += margin_locked + gross - sl_fee
                            if cooldown_ms > 0:
                                sl_cooldown_until[sym] = ts + cooldown_ms
                            closed_trades.append(
                                _build_trade_record(
                                    sig=sig,
                                    entry_mode=entry_mode_str,
                                    entry_time_ms=ts,
                                    exit_time_ms=ts,
                                    entry_price=fill_price,
                                    be_trigger_px=be_trigger_px,
                                    exit_price=sl_px,
                                    notional_usd=notional,
                                    margin_usd=margin_locked,
                                    exit_reason="SAME_BAR_STOP_LOSS",
                                    gross_pnl=gross,
                                    fees_usd=fee + sl_fee,
                                    funding_pnl=0.0,
                                    initial_risk_usd=actual_risk_usd,
                                )
                            )
                        else:
                            open_positions[sym] = {
                                "signal": sig,
                                "side": side,
                                "entry_time": ts,
                                "entry_price": fill_price,
                                "initial_qty": qty,
                                "remaining_qty": qty,
                                "notional_usd": notional,
                                "initial_margin": margin_locked,
                                "margin_locked": margin_locked,
                                "risk_per_unit": risk_per_unit,
                                "initial_risk_usd": actual_risk_usd,
                                "current_sl": sig.stop_loss,
                                "liq_price": liq_px,
                                "be_trigger_px": be_trigger_px,
                                "be_armed": False,
                                "realized_gross": 0.0,
                                "total_fees": fee,
                                "total_funding": 0.0,
                            }
                del pending_orders[sym]
            elif pend["bars_waited"] >= limit_expiry_bars:
                counters["unfilled_limit_orders"] += 1
                del pending_orders[sym]

        # 3. Queue new signals closed on this bar
        new_signals: list[tuple[str, IntradaySignal]] = []
        for sym in symbols:
            sig = signals_by_sym_time.get((sym, ts))
            if sig is None or sig.side not in sides_ok:
                continue
            if sym in open_positions or sym in pending_orders:
                counters["signals_skipped_already_open"] += 1
                continue
            if ts < sl_cooldown_until.get(sym, 0):
                counters["signals_blocked_by_cooldown"] += 1
                continue
            new_signals.append((sym, sig))

        new_signals.sort(key=lambda item: (-item[1].confluence_score, -item[1].vol_ratio, item[0]))
        for sym, sig in new_signals:
            if len(open_positions) + len(pending_orders) >= max_open_positions:
                counters["signals_blocked_by_max_pos"] += 1
                continue
            pending_orders[sym] = {"signal": sig, "bars_waited": 0}

    # Close any open positions at final bar close
    if timeline:
        final_ts = timeline[-1]
        for sym, pos in list(open_positions.items()):
            b = bar_lookup[sym].get(final_ts) or bars_by_sym[sym][-1]
            side = pos["side"]
            exit_px = b["close"] * (1.0 - slippage) if side == "LONG" else b["close"] * (1.0 + slippage)
            pnl_rem = unrealized_pnl(pos, exit_px)
            exit_fee = (pos["remaining_qty"] * exit_px) * taker_fee
            cash += pos["margin_locked"] + pnl_rem - exit_fee
            pos["realized_gross"] += pnl_rem
            pos["total_fees"] += exit_fee
            closed_trades.append(
                _build_trade_record(
                    sig=pos["signal"],
                    entry_mode=entry_mode_str,
                    entry_time_ms=pos["entry_time"],
                    exit_time_ms=final_ts,
                    entry_price=pos["entry_price"],
                    be_trigger_px=pos["be_trigger_px"],
                    exit_price=exit_px,
                    notional_usd=pos["notional_usd"],
                    margin_usd=pos["initial_margin"],
                    exit_reason="END_OF_DATA",
                    gross_pnl=pos["realized_gross"],
                    fees_usd=pos["total_fees"],
                    funding_pnl=pos["total_funding"],
                    initial_risk_usd=pos["initial_risk_usd"],
                )
            )

    return closed_trades, counters


def write_trades_csv(path: Path, closed_trades: list[dict]) -> None:
    if closed_trades:
        fieldnames = [k for k in closed_trades[0].keys() if k != "entry_time_ms"]
        with open(path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            for t in closed_trades:
                writer.writerow({k: v for k, v in t.items() if k != "entry_time_ms"})
    else:
        with open(path, "w", newline="", encoding="utf-8") as f:
            f.write("No trades executed.\n")


def run_backtest(config_path: Path = CONFIG_PATH, capital_override: float | None = None) -> None:
    with open(config_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    if capital_override is not None:
        cfg["execution_sim"]["initial_capital_usd"] = float(capital_override)

    data_cfg = cfg["data"]
    exec_cfg = cfg["execution_sim"]
    strat_cfg = cfg["strategy"]

    raw_dir = ROOT_DIR / data_cfg.get("raw_dir", "data/raw_intraday")
    symbols = data_cfg["symbols"]
    exec_interval = data_cfg["exec_interval"]
    macro_interval = data_cfg["macro_interval"]
    lookback_days = int(data_cfg["lookback_days"])
    oos_days = int(data_cfg.get("oos_days", 30))
    is_days = max(lookback_days - oos_days, 1)
    week_days = int(data_cfg.get("recent_week_days", 7))

    initial_cap = float(exec_cfg["initial_capital_usd"])
    max_leverage = float(exec_cfg.get("max_leverage", 2.0))
    exit_dc_bars = int(exec_cfg.get("exit_donchian_bars", 24))

    bars_by_sym: dict[str, list[dict]] = {}
    bars_macro_by_sym: dict[str, list[dict]] = {}
    funding_by_sym: dict[str, list[dict]] = {}
    bar_lookup: dict[str, dict[int, dict]] = {}
    long_exit_dc_lookup: dict[str, dict[int, float | None]] = {}
    short_exit_dc_lookup: dict[str, dict[int, float | None]] = {}
    funding_by_bar: dict[str, dict[int, list[float]]] = {}
    signals_by_sym_time: dict[tuple[str, int], IntradaySignal] = {}
    all_timestamps: set[int] = set()

    latest_ts = 0
    for sym in symbols:
        p_exec = raw_dir / f"{sym}_{exec_interval}.csv"
        p_macro = raw_dir / f"{sym}_{macro_interval}.csv"
        p_fund = raw_dir / f"{sym}_funding.csv"
        if not p_exec.exists() or not p_macro.exists() or not p_fund.exists():
            raise FileNotFoundError(
                f"Missing raw intraday CSV for {sym}. Run `python src/fetch_intraday.py` first."
            )
        b_ex = load_csv(p_exec)
        b_mac = load_csv(p_macro)
        f_rows = load_funding_csv(p_fund)

        bars_by_sym[sym] = b_ex
        bars_macro_by_sym[sym] = b_mac
        funding_by_sym[sym] = f_rows
        bar_lookup[sym] = {b["close_time"]: b for b in b_ex}

        dc_lows = compute_donchian_low(b_ex, exit_dc_bars)
        dc_highs = compute_donchian_high(b_ex, exit_dc_bars)
        long_exit_dc_lookup[sym] = {b_ex[idx]["close_time"]: dc_lows[idx] for idx in range(len(b_ex))}
        short_exit_dc_lookup[sym] = {b_ex[idx]["close_time"]: dc_highs[idx] for idx in range(len(b_ex))}
        funding_by_bar[sym] = map_funding_to_bars(b_ex, f_rows)

        if b_ex:
            latest_ts = max(latest_ts, b_ex[-1]["close_time"])

    ms_per_day = 86_400_000
    eval_start_ms = latest_ts - lookback_days * ms_per_day
    oos_split_ms = latest_ts - oos_days * ms_per_day
    week_split_ms = latest_ts - week_days * ms_per_day

    use_btc_leader = bool(strat_cfg.get("btc_leader_filter", True))
    leader_sym = strat_cfg.get("leader_symbol", "BTCUSDT")
    leader_regime_series: list[tuple[int, str]] | None = None
    regime_pct = {"BULL": 0.0, "NEUTRAL": 0.0, "BEAR": 0.0}

    if use_btc_leader:
        leader_regime_series = build_btc_daily_regime(
            bars_macro_by_sym[leader_sym],
            macro_ema_period=int(strat_cfg["macro_ema_period"]),
            fast_ema_period=int(strat_cfg.get("macro_fast_ema_period", 50)),
        )
        eval_regs = [reg for ct, reg in leader_regime_series if ct >= eval_start_ms]
        if eval_regs:
            for k in ("BULL", "NEUTRAL", "BEAR"):
                regime_pct[k] = round((sum(1 for r in eval_regs if r == k) / len(eval_regs)) * 100.0, 2)

    print(
        f"V5 Intraday ${initial_cap:.2f} Lab | {exec_interval}/{macro_interval} | {lookback_days}d "
        f"(IS: {is_days}d | OOS: {oos_days}d | Last {week_days}d | {max_leverage:.1f}x isolated)"
    )
    print(
        f"BTC 4H Regime Split: BULL {regime_pct['BULL']:.1f}% | "
        f"NEUTRAL {regime_pct['NEUTRAL']:.1f}% | BEAR {regime_pct['BEAR']:.1f}%"
    )

    total_l = 0
    total_s = 0
    for sym in symbols:
        sigs = generate_intraday_signals(
            sym,
            bars_by_sym[sym],
            bars_macro_by_sym[sym],
            cfg,
            eval_start_ms,
            leader_regime_series=leader_regime_series,
            funding_rows=funding_by_sym[sym],
        )
        nl = sum(1 for s in sigs if s.side == "LONG")
        ns = sum(1 for s in sigs if s.side == "SHORT")
        total_l += nl
        total_s += ns
        for s in sigs:
            signals_by_sym_time[(sym, s.close_time)] = s
        for b in bars_by_sym[sym]:
            if b["close_time"] >= eval_start_ms:
                all_timestamps.add(b["close_time"])
        print(f"  {sym}: {nl} long / {ns} short raw signals")

    timeline = sorted(all_timestamps)
    week_timeline = [t for t in timeline if t >= week_split_ms]
    fee_profiles = exec_cfg["exchange_fee_profiles"]

    ab_comparison: dict[str, dict] = {}
    trades_store: dict[tuple[str, str], list[dict]] = {}
    counters_store: dict[tuple[str, str], dict] = {}

    for key, profile in fee_profiles.items():
        ab_comparison[key] = {
            "label": profile["label"],
            "maker_fee_pct": profile["maker_fee_pct"],
            "taker_fee_pct": profile["taker_fee_pct"],
            "slippage_pct": profile["slippage_pct"],
        }
        for mode_key, use_mk in (("market_open", False), ("maker_limit", True)):
            trades, cnt = simulate_intraday_portfolio(
                symbols,
                bars_by_sym,
                bar_lookup,
                long_exit_dc_lookup,
                short_exit_dc_lookup,
                funding_by_bar,
                signals_by_sym_time,
                timeline,
                exec_cfg,
                profile,
                use_maker=use_mk,
            )
            trades_store[(key, mode_key)] = trades
            counters_store[(key, mode_key)] = cnt
            is_tr = [t for t in trades if t["entry_time_ms"] < oos_split_ms]
            oos_tr = [t for t in trades if t["entry_time_ms"] >= oos_split_ms]
            wk_tr = [t for t in trades if t["entry_time_ms"] >= week_split_ms]
            ab_comparison[key][mode_key] = {
                **cnt,
                "overall": summarize_trades(trades, initial_cap, lookback_days),
                f"in_sample_first_{is_days}d": summarize_trades(is_tr, initial_cap, is_days),
                f"out_of_sample_last_{oos_days}d": summarize_trades(oos_tr, initial_cap, oos_days),
                f"last_{week_days}d_slice": summarize_trades(wk_tr, initial_cap, week_days),
            }

    primary_key = exec_cfg.get("primary_fee_profile", "hyperliquid_tier0_perp")
    primary_mode = exec_cfg.get("primary_entry_mode", "maker_limit")
    primary_profile = fee_profiles[primary_key]
    primary_use_maker = primary_mode == "maker_limit"

    primary_trades = trades_store[(primary_key, primary_mode)]
    primary_cnt = counters_store[(primary_key, primary_mode)]

    # Standalone LONG_ONLY vs SHORT_ONLY vs COMBINED_LS
    standalone_modes: dict[str, dict] = {}
    for label, sides in (
        ("LONG_ONLY", {"LONG"}),
        ("SHORT_ONLY", {"SHORT"}),
        ("COMBINED_LS", {"LONG", "SHORT"}),
    ):
        if label == "COMBINED_LS":
            m_trades, m_cnt = primary_trades, primary_cnt
        else:
            m_trades, m_cnt = simulate_intraday_portfolio(
                symbols,
                bars_by_sym,
                bar_lookup,
                long_exit_dc_lookup,
                short_exit_dc_lookup,
                funding_by_bar,
                signals_by_sym_time,
                timeline,
                exec_cfg,
                primary_profile,
                use_maker=primary_use_maker,
                allowed_sides=sides,
            )
        standalone_modes[label] = {
            **m_cnt,
            "overall": summarize_trades(m_trades, initial_cap, lookback_days),
            f"in_sample_first_{is_days}d": summarize_trades(
                [t for t in m_trades if t["entry_time_ms"] < oos_split_ms], initial_cap, is_days
            ),
            f"out_of_sample_last_{oos_days}d": summarize_trades(
                [t for t in m_trades if t["entry_time_ms"] >= oos_split_ms], initial_cap, oos_days
            ),
            f"last_{week_days}d_slice": summarize_trades(
                [t for t in m_trades if t["entry_time_ms"] >= week_split_ms], initial_cap, week_days
            ),
        }

    # Fresh standalone $10.00 challenge starting exactly 7 days ago
    fresh_wk_trades, fresh_wk_cnt = simulate_intraday_portfolio(
        symbols,
        bars_by_sym,
        bar_lookup,
        long_exit_dc_lookup,
        short_exit_dc_lookup,
        funding_by_bar,
        signals_by_sym_time,
        week_timeline,
        exec_cfg,
        primary_profile,
        use_maker=primary_use_maker,
    )
    fresh_wk_summary = summarize_trades(fresh_wk_trades, initial_cap, week_days)

    original_set = set(data_cfg.get("original_basket", symbols))
    unseen_set = set(data_cfg.get("unseen_basket", [s for s in symbols if s not in original_set]))
    by_basket: dict[str, dict] = {}
    if unseen_set:
        for b_lbl, sym_set in (
            (f"original_{len(original_set)}", original_set),
            (f"unseen_{len(unseen_set)}", unseen_set),
        ):
            sub = [t for t in primary_trades if t["symbol"] in sym_set]
            by_basket[b_lbl] = {
                "overall": summarize_trades(sub, initial_cap, lookback_days),
                f"in_sample_first_{is_days}d": summarize_trades(
                    [t for t in sub if t["entry_time_ms"] < oos_split_ms], initial_cap, is_days
                ),
                f"out_of_sample_last_{oos_days}d": summarize_trades(
                    [t for t in sub if t["entry_time_ms"] >= oos_split_ms], initial_cap, oos_days
                ),
            }

    by_symbol = {
        sym: summarize_trades(
            [t for t in primary_trades if t["symbol"] == sym], initial_cap, lookback_days
        )
        for sym in symbols
    }

    summary = {
        "architecture": "V5_30M_4H_INTRADAY_10USD_PERP",
        "config_file": config_path.name,
        "run_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "initial_capital_usd": initial_cap,
        "exec_interval": exec_interval,
        "macro_interval": macro_interval,
        "period_days": lookback_days,
        "is_days": is_days,
        "oos_days": oos_days,
        "recent_week_days": week_days,
        "btc_4h_regime_pct": regime_pct,
        "raw_signals_generated": {"total": total_l + total_s, "long": total_l, "short": total_s},
        "primary_fee_profile": primary_key,
        "primary_entry_mode": primary_mode,
        **primary_cnt,
        "overall": summarize_trades(primary_trades, initial_cap, lookback_days),
        f"in_sample_first_{is_days}d": summarize_trades(
            [t for t in primary_trades if t["entry_time_ms"] < oos_split_ms], initial_cap, is_days
        ),
        f"out_of_sample_last_{oos_days}d": summarize_trades(
            [t for t in primary_trades if t["entry_time_ms"] >= oos_split_ms], initial_cap, oos_days
        ),
        "fresh_7d_from_10usd": {**fresh_wk_cnt, **fresh_wk_summary},
        "standalone_modes": standalone_modes,
        "by_basket": by_basket,
        "exchange_ab_comparison": ab_comparison,
        "by_symbol": by_symbol,
    }

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    summary_path = RESULTS_DIR / "intraday_summary.json"
    trades_path = RESULTS_DIR / "intraday_trades.csv"
    with open(summary_path, "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2)
    write_trades_csv(trades_path, primary_trades)

    print("\n================ V5 INTRADAY (90D) EXECUTION & SLIPPAGE COMPARISON ================")
    print(
        f"{'Profile & Entry Mode':<52} | {'Trd':>3} | {'WR%':>5} | {'PF':>5} | {'AvgR':>6} | "
        f"{'Fees$':>6} | {'Fund$':>6} | {'Net$':>7} | {'End$':>6} | {'DD%':>5} | {'OOS$':>7}"
    )
    print("-" * 134)
    for key, block in ab_comparison.items():
        for mode_key, tag in (("market_open", "Market"), ("maker_limit", "Maker")):
            m = block[mode_key]
            ov = m["overall"]
            oos = m[f"out_of_sample_last_{oos_days}d"]["net_pnl_usd"]
            label = f"{block['label'][:42]} [{tag}]"
            print(
                f"{label:<52} | {ov['total_trades']:>3} | {ov['win_rate_pct']:>5.1f} | "
                f"{ov['profit_factor']:>5.2f} | {ov['avg_r']:>+6.3f} | {ov['total_fees_usd']:>6.2f} | "
                f"{ov['total_funding_usd']:>+6.2f} | {ov['net_pnl_usd']:>+7.2f} | "
                f"{ov['ending_equity_usd']:>6.2f} | {ov['max_drawdown_pct']:>5.1f} | {oos:>+7.2f}"
            )

    print(f"\n================ STANDALONE ATTRIBUTION ({primary_key} / {primary_mode}) ================")
    print(
        f"{'Mode':<14} | {'Trd':>3} | {'Trd/Wk':>6} | {'WR%':>5} | {'PF':>5} | {'AvgR':>6} | "
        f"{'Net$':>7} | {'End$':>6} | {'DD%':>5} | {'IS60d$':>7} | {'OOS30d$':>7} | {'Last7d$':>7}"
    )
    print("-" * 108)
    for label in ("LONG_ONLY", "SHORT_ONLY", "COMBINED_LS"):
        m = standalone_modes[label]
        ov = m["overall"]
        is_n = m[f"in_sample_first_{is_days}d"]["net_pnl_usd"]
        oos_n = m[f"out_of_sample_last_{oos_days}d"]["net_pnl_usd"]
        wk_n = m[f"last_{week_days}d_slice"]["net_pnl_usd"]
        print(
            f"{label:<14} | {ov['total_trades']:>3} | {ov['trades_per_week']:>6.1f} | "
            f"{ov['win_rate_pct']:>5.1f} | {ov['profit_factor']:>5.2f} | {ov['avg_r']:>+6.3f} | "
            f"{ov['net_pnl_usd']:>+7.2f} | {ov['ending_equity_usd']:>6.2f} | {ov['max_drawdown_pct']:>5.1f} | "
            f"{is_n:>+7.2f} | {oos_n:>+7.2f} | {wk_n:>+7.2f}"
        )

    print(f"\n================ FRESH ${initial_cap:.2f} LAST-{week_days}-DAYS REPLAY ================")
    print(
        f"Start: ${initial_cap:.2f} -> End: ${fresh_wk_summary['ending_equity_usd']:.2f} "
        f"({fresh_wk_summary['net_return_pct']:+.2f}%) | Trades: {fresh_wk_summary['total_trades']} | "
        f"WR: {fresh_wk_summary['win_rate_pct']:.1f}% | PF: {fresh_wk_summary['profit_factor']:.2f} | "
        f"Max DD: {fresh_wk_summary['max_drawdown_pct']:.2f}%"
    )
    for t in fresh_wk_trades:
        print(
            f"  {t['side']:5s} {t['symbol']:7s} | {t['entry_time'][5:16]} -> {t['exit_time'][5:16]} | "
            f"{t['exit_reason']:<18s} | Net ${t['net_pnl_usd']:+.2f} ({t['r_multiple']:+.2f}R)"
        )

    if by_basket:
        print(f"\n================ BASKET ATTRIBUTION ({primary_key} / {primary_mode}) ================")
        print(
            f"{'Basket':<14} | {'Trd':>3} | {'Trd/Wk':>6} | {'WR%':>5} | {'PF':>5} | "
            f"{'AvgR':>6} | {'Net$':>7} | {'IS$':>7} | {'OOS$':>7}"
        )
        print("-" * 82)
        for b_lbl, blk in by_basket.items():
            ov = blk["overall"]
            is_n = blk[f"in_sample_first_{is_days}d"]["net_pnl_usd"]
            oos_n = blk[f"out_of_sample_last_{oos_days}d"]["net_pnl_usd"]
            print(
                f"{b_lbl:<14} | {ov['total_trades']:>3} | {ov['trades_per_week']:>6.2f} | "
                f"{ov['win_rate_pct']:>5.1f} | {ov['profit_factor']:>5.2f} | "
                f"{ov['avg_r']:>+6.3f} | {ov['net_pnl_usd']:>+7.2f} | {is_n:>+7.2f} | {oos_n:>+7.2f}"
            )

    print(f"\nSaved: {summary_path}")
    print(f"Saved: {trades_path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run V5 intraday 30m/4H backtest.")
    parser.add_argument("--config", type=Path, default=CONFIG_PATH, help="Path to intraday config JSON.")
    parser.add_argument("--capital", type=float, default=None, help="Override initial_capital_usd for clean-capital diagnostics.")
    args = parser.parse_args()
    run_backtest(config_path=args.config, capital_override=args.capital)
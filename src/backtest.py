import csv
import json
from datetime import datetime, timezone
from pathlib import Path

try:
    from src.strategy.engine import TradeSignal, generate_signals
    from src.strategy.indicators import (
        build_btc_daily_regime,
        compute_donchian_high,
        compute_donchian_low,
    )
except ImportError:
    from strategy.engine import TradeSignal, generate_signals
    from strategy.indicators import (
        build_btc_daily_regime,
        compute_donchian_high,
        compute_donchian_low,
    )

ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT_DIR / "config.json"
RAW_DIR = ROOT_DIR / "data" / "raw"
RESULTS_DIR = ROOT_DIR / "results"


def load_csv(path: Path) -> list[dict]:
    rows: list[dict] = []
    with open(path, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for r in reader:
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
        reader = csv.DictReader(f)
        for r in reader:
            rows.append(
                {
                    "funding_time": int(r["funding_time"]),
                    "funding_rate": float(r["funding_rate"]),
                }
            )
    return rows


def map_funding_to_bars(bars: list[dict], funding_rows: list[dict]) -> dict[int, list[float]]:
    """
    Maps each 8H funding settlement into the bar whose [open_time, close_time] contains funding_time.
    Uses a single linear sweep so exact :00:00.000 timestamps are never missed or double-counted.
    """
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


def summarize_trades(trades: list[dict], initial_cap: float, days: float) -> dict:
    count = len(trades)
    if count == 0:
        return {
            "total_trades": 0,
            "trades_per_month": 0.0,
            "win_rate_pct": 0.0,
            "profit_factor": 0.0,
            "avg_r": 0.0,
            "gross_pnl_usd": 0.0,
            "total_fees_usd": 0.0,
            "total_funding_usd": 0.0,
            "net_pnl_usd": 0.0,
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

    months = max(days / 30.0, 1e-6)
    return {
        "total_trades": count,
        "trades_per_month": round(count / months, 2),
        "win_rate_pct": round((len(wins) / count) * 100.0, 2),
        "profit_factor": pf,
        "avg_r": round(avg_r, 3),
        "gross_pnl_usd": round(gross_pnl, 2),
        "total_fees_usd": round(total_fees, 2),
        "total_funding_usd": round(total_funding, 2),
        "net_pnl_usd": round(net_pnl, 2),
        "net_return_pct": round((net_pnl / initial_cap) * 100.0, 2),
        "max_drawdown_pct": round(max_dd * 100.0, 2),
        "statistically_weak": count < 30,
    }


def summarize_baskets(
    trades: list[dict],
    original_set: set[str],
    unseen_set: set[str],
    initial_cap: float,
    lookback_days: int,
    is_days: int,
    oos_days: int,
    oos_split_ms: int,
) -> dict:
    out: dict[str, dict] = {}
    for label, sym_set in (("original_5", original_set), ("unseen_4", unseen_set)):
        sub = [t for t in trades if t["symbol"] in sym_set]
        sub_is = [t for t in sub if t["entry_time_ms"] < oos_split_ms]
        sub_oos = [t for t in sub if t["entry_time_ms"] >= oos_split_ms]
        out[label] = {
            "overall": summarize_trades(sub, initial_cap, lookback_days),
            f"in_sample_first_{is_days}d": summarize_trades(sub_is, initial_cap, is_days),
            f"out_of_sample_last_{oos_days}d": summarize_trades(sub_oos, initial_cap, oos_days),
        }
    return out


def summarize_by_side(
    trades: list[dict],
    original_set: set[str],
    unseen_set: set[str],
    initial_cap: float,
    lookback_days: int,
    is_days: int,
    oos_days: int,
    oos_split_ms: int,
) -> dict:
    out: dict[str, dict] = {}
    for side in ("LONG", "SHORT"):
        sub = [t for t in trades if t["side"] == side]
        sub_is = [t for t in sub if t["entry_time_ms"] < oos_split_ms]
        sub_oos = [t for t in sub if t["entry_time_ms"] >= oos_split_ms]
        out[side] = {
            "overall": summarize_trades(sub, initial_cap, lookback_days),
            f"in_sample_first_{is_days}d": summarize_trades(sub_is, initial_cap, is_days),
            f"out_of_sample_last_{oos_days}d": summarize_trades(sub_oos, initial_cap, oos_days),
            "by_basket": summarize_baskets(
                sub, original_set, unseen_set, initial_cap, lookback_days, is_days, oos_days, oos_split_ms
            ),
        }
    return out


def _build_trade_record(
    sig: TradeSignal,
    entry_mode: str,
    entry_time_ms: int,
    exit_time_ms: int,
    entry_price: float,
    tp1_price: float,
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
        "tp1_price": round(tp1_price, 6),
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
        "level_name": sig.level_name,
        "level_price": round(sig.level_price, 6),
        "close_pos": round(sig.close_pos, 3),
        "vol_ratio": round(sig.vol_ratio, 2),
        "atr_pct": round(sig.atr_pct * 100.0, 2),
        "vp_val": round(sig.vp_val, 6),
        "vp_poc": round(sig.vp_poc, 6),
        "vp_vah": round(sig.vp_vah, 6),
        "rolling_vwap": round(sig.rolling_vwap, 6),
    }


def simulate_portfolio(
    symbols: list[str],
    bars_by_sym: dict[str, list[dict]],
    bar_lookup: dict[str, dict[int, dict]],
    long_exit_dc_lookup: dict[str, dict[int, float | None]],
    short_exit_dc_lookup: dict[str, dict[int, float | None]],
    funding_by_bar: dict[str, dict[int, list[float]]],
    signals_by_sym_time: dict[tuple[str, int], TradeSignal],
    timeline: list[int],
    exec_cfg: dict,
    fee_profile: dict,
    use_maker: bool,
    allowed_sides: set[str] | None = None,
) -> tuple[list[dict], dict]:
    initial_cap = float(exec_cfg["initial_capital_usd"])
    max_leverage = max(1.0, float(exec_cfg.get("max_leverage", 1.0)))
    maint_margin = float(exec_cfg.get("maintenance_margin_pct", 0.005))

    long_risk_pct = float(exec_cfg.get("long_risk_per_trade_pct", 0.015))
    short_risk_pct = float(exec_cfg.get("short_risk_per_trade_pct", 0.010))
    max_open_positions = int(exec_cfg.get("max_open_positions", 3))
    max_pos_eq_pct = float(exec_cfg.get("max_position_equity_pct", 0.33))

    limit_discount = float(exec_cfg.get("maker_limit_discount_pct", 0.0025))
    limit_expiry_bars = int(exec_cfg.get("maker_limit_expiry_bars", 2))
    cooldown_ms = int(float(exec_cfg.get("post_sl_cooldown_hours", 24)) * 3_600_000)

    long_be_r = float(exec_cfg.get("long_breakeven_trigger_r", 2.0))
    long_partial_pct = float(exec_cfg.get("long_partial_tp_pct", 0.25))
    short_be_r = float(exec_cfg.get("short_breakeven_trigger_r", 1.5))
    short_partial_pct = float(exec_cfg.get("short_partial_tp_pct", 0.50))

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
        # 1. Manage existing open positions (Funding at bar open -> Liquidation -> Stop -> TP1 -> Donchian Trail)
        for sym in list(open_positions.keys()):
            b = bar_lookup[sym].get(ts)
            if b is None:
                continue
            pos = open_positions[sym]
            side = pos["side"]

            # Settle any 8H funding events falling inside this bar's window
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
                if pos["be_armed"]:
                    pct_tag = int(round((long_partial_pct if side == "LONG" else short_partial_pct) * 100))
                    exit_reason = f"TP1_{pct_tag}_THEN_BE_STOP"
                else:
                    exit_reason = "STOP_LOSS"

            else:
                # Partial Maker TP1 + Breakeven stop arming
                hit_tp1 = (
                    (b["high"] >= pos["tp1_price"])
                    if side == "LONG"
                    else (b["low"] <= pos["tp1_price"])
                )
                if not pos["be_armed"] and hit_tp1:
                    partial_pct = long_partial_pct if side == "LONG" else short_partial_pct
                    if partial_pct > 0.0 and pos["remaining_qty"] > 0:
                        qty_part = pos["initial_qty"] * partial_pct
                        frac = min(1.0, qty_part / pos["remaining_qty"])
                        margin_release = pos["margin_locked"] * frac
                        tp1_px = pos["tp1_price"]
                        pnl_part = (
                            (tp1_px - pos["entry_price"]) * qty_part
                            if side == "LONG"
                            else (pos["entry_price"] - tp1_px) * qty_part
                        )
                        fee = (qty_part * tp1_px) * maker_fee
                        cash += margin_release + pnl_part - fee
                        pos["margin_locked"] -= margin_release
                        pos["remaining_qty"] -= qty_part
                        pos["realized_gross"] += pnl_part
                        pos["total_fees"] += fee

                    entry_fee_ref = maker_fee if use_maker else taker_fee
                    if side == "LONG":
                        be_px = pos["entry_price"] * (1.0 + entry_fee_ref + taker_fee + slippage)
                        pos["current_sl"] = max(pos["current_sl"], be_px)
                    else:
                        be_px = pos["entry_price"] * (1.0 - entry_fee_ref - taker_fee - slippage)
                        pos["current_sl"] = min(pos["current_sl"], be_px)
                    pos["be_armed"] = True

                # Structural Donchian Trail on remaining quantity
                if pos["remaining_qty"] > 0:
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
                        if side == "LONG":
                            l_tag = int(round(long_partial_pct * 100))
                            exit_reason = f"TP1_{l_tag}_THEN_DC10_TRAIL" if pos["be_armed"] else "DONCHIAN_10D_TRAIL"
                        else:
                            s_tag = int(round(short_partial_pct * 100))
                            exit_reason = f"TP1_{s_tag}_THEN_DC7_TRAIL" if pos["be_armed"] else "DONCHIAN_7D_TRAIL"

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
                        tp1_price=pos["tp1_price"],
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
            sig: TradeSignal = pend["signal"]
            side = sig.side
            pend["bars_waited"] += 1

            # Gap guard synced with live_scanner: cancel if bar opens already past hard stop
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
                if stop_dist_pct > 0.005 and cash > 5.0:
                    risk_pct = long_risk_pct if side == "LONG" else short_risk_pct
                    risk_usd = eq * risk_pct
                    target_notional = risk_usd / stop_dist_pct
                    max_notional_eq = eq * max_pos_eq_pct * max_leverage
                    max_affordable = cash / ((1.0 / max_leverage) + entry_fee_rate)
                    notional = min(target_notional, max_notional_eq, max_affordable)

                    if notional >= 5.0:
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
                        be_r = long_be_r if side == "LONG" else short_be_r
                        tp1_price = (
                            fill_price + be_r * risk_per_unit
                            if side == "LONG"
                            else fill_price - be_r * risk_per_unit
                        )
                        liq_px = compute_liq_price(side, fill_price, max_leverage, maint_margin)

                        same_bar_liq = (
                            (b["low"] <= liq_px) if side == "LONG" else (b["high"] >= liq_px)
                        )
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
                                    tp1_price=tp1_price,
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
                                    tp1_price=tp1_price,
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
                                "tp1_price": tp1_price,
                                "be_armed": False,
                                "realized_gross": 0.0,
                                "total_fees": fee,
                                "total_funding": 0.0,
                            }
                del pending_orders[sym]
            elif pend["bars_waited"] >= limit_expiry_bars:
                counters["unfilled_limit_orders"] += 1
                del pending_orders[sym]

        # 3. Queue new signals closed on this bar (slot cap synced with live_scanner)
        new_signals: list[tuple[str, TradeSignal]] = []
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

    # Close any remaining open positions at final candle close
    if timeline:
        final_ts = timeline[-1]
        for sym, pos in list(open_positions.items()):
            b = bars_by_sym[sym][-1]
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
                    tp1_price=pos["tp1_price"],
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


def run_backtest() -> None:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    data_cfg = cfg["data"]
    exec_cfg = cfg["execution_sim"]
    strat_cfg = cfg["strategy"]

    symbols = data_cfg["symbols"]
    exec_interval = data_cfg["exec_interval"]
    macro_interval = data_cfg["macro_interval"]
    lookback_days = int(data_cfg["lookback_days"])
    oos_days = int(data_cfg.get("oos_days", 365))
    is_days = max(lookback_days - oos_days, 1)

    initial_cap = float(exec_cfg["initial_capital_usd"])
    max_open_positions = int(exec_cfg.get("max_open_positions", 3))
    max_pos_eq_pct = float(exec_cfg.get("max_position_equity_pct", 0.33))
    max_leverage = float(exec_cfg.get("max_leverage", 1.0))

    long_exit_dc_bars = int(exec_cfg.get("long_exit_donchian_bars", 60))
    short_exit_dc_bars = int(exec_cfg.get("short_exit_donchian_bars", 42))

    original_set = set(data_cfg.get("original_basket", ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "LINKUSDT"]))
    unseen_set = set(data_cfg.get("unseen_basket", [s for s in symbols if s not in original_set]))

    bars_by_sym: dict[str, list[dict]] = {}
    bars_macro_by_sym: dict[str, list[dict]] = {}
    funding_by_sym: dict[str, list[dict]] = {}
    bar_lookup: dict[str, dict[int, dict]] = {}
    long_exit_dc_lookup: dict[str, dict[int, float | None]] = {}
    short_exit_dc_lookup: dict[str, dict[int, float | None]] = {}
    funding_by_bar: dict[str, dict[int, list[float]]] = {}
    signals_by_sym_time: dict[tuple[str, int], TradeSignal] = {}
    all_timestamps: set[int] = set()

    latest_ts = 0
    for sym in symbols:
        p_exec = RAW_DIR / f"{sym}_{exec_interval}.csv"
        p_macro = RAW_DIR / f"{sym}_{macro_interval}.csv"
        p_fund = RAW_DIR / f"{sym}_funding.csv"
        if not p_exec.exists() or not p_macro.exists() or not p_fund.exists():
            raise FileNotFoundError(
                f"Missing raw CSV for {sym} ({exec_interval}/{macro_interval}/funding). "
                f"Run `python src/fetch_data.py` first."
            )
        b_ex = load_csv(p_exec)
        b_mac = load_csv(p_macro)
        f_rows = load_funding_csv(p_fund)

        bars_by_sym[sym] = b_ex
        bars_macro_by_sym[sym] = b_mac
        funding_by_sym[sym] = f_rows
        bar_lookup[sym] = {b["close_time"]: b for b in b_ex}

        dc_lows = compute_donchian_low(b_ex, long_exit_dc_bars)
        dc_highs = compute_donchian_high(b_ex, short_exit_dc_bars)
        long_exit_dc_lookup[sym] = {b_ex[idx]["close_time"]: dc_lows[idx] for idx in range(len(b_ex))}
        short_exit_dc_lookup[sym] = {b_ex[idx]["close_time"]: dc_highs[idx] for idx in range(len(b_ex))}
        funding_by_bar[sym] = map_funding_to_bars(b_ex, f_rows)

        if b_ex:
            latest_ts = max(latest_ts, b_ex[-1]["close_time"])

    ms_per_day = 86_400_000
    eval_start_ms = latest_ts - lookback_days * ms_per_day
    oos_split_ms = latest_ts - oos_days * ms_per_day

    use_btc_leader = bool(strat_cfg.get("btc_leader_filter", True))
    leader_sym = strat_cfg.get("leader_symbol", "BTCUSDT")
    leader_regime_series: list[tuple[int, str]] | None = None
    regime_pct = {"BULL": 0.0, "NEUTRAL": 0.0, "BEAR": 0.0}

    if use_btc_leader:
        if leader_sym not in bars_macro_by_sym:
            raise KeyError(f"Leader symbol {leader_sym} must be included in data.symbols.")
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
        f"V4 Asymmetric L/S Perp Engine (Run 011) | {exec_interval}/{macro_interval} | {lookback_days}d "
        f"(IS: {is_days}d | OOS: {oos_days}d | {max_leverage:.1f}x isolated | max_pos: {max_open_positions})"
    )
    print(
        f"BTC Daily Regime Split: BULL {regime_pct['BULL']:.1f}% | "
        f"NEUTRAL {regime_pct['NEUTRAL']:.1f}% | BEAR {regime_pct['BEAR']:.1f}%"
    )

    total_long_sigs = 0
    total_short_sigs = 0
    for sym in symbols:
        sigs = generate_signals(
            sym,
            bars_by_sym[sym],
            bars_macro_by_sym[sym],
            cfg,
            eval_start_ms,
            leader_regime_series=leader_regime_series,
            funding_rows=funding_by_sym[sym],
        )
        n_l = sum(1 for s in sigs if s.side == "LONG")
        n_s = sum(1 for s in sigs if s.side == "SHORT")
        total_long_sigs += n_l
        total_short_sigs += n_s
        for s in sigs:
            signals_by_sym_time[(sym, s.close_time)] = s
        for b in bars_by_sym[sym]:
            if b["close_time"] >= eval_start_ms:
                all_timestamps.add(b["close_time"])
        print(f"  {sym}: {n_l} long / {n_s} short raw signals")

    timeline = sorted(all_timestamps)
    fee_profiles = exec_cfg["exchange_fee_profiles"]

    ab_comparison: dict[str, dict] = {}
    trades_store: dict[tuple[str, str], list[dict]] = {}
    counters_store: dict[tuple[str, str], dict] = {}

    for key, profile in fee_profiles.items():
        ab_comparison[key] = {
            "label": profile["label"],
            "maker_fee_pct": profile["maker_fee_pct"],
            "taker_fee_pct": profile["taker_fee_pct"],
        }
        for mode_key, use_mk in (("market_open", False), ("maker_limit", True)):
            trades, cnt = simulate_portfolio(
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
            is_trades = [t for t in trades if t["entry_time_ms"] < oos_split_ms]
            oos_trades = [t for t in trades if t["entry_time_ms"] >= oos_split_ms]
            ab_comparison[key][mode_key] = {
                **cnt,
                "overall": summarize_trades(trades, initial_cap, lookback_days),
                f"in_sample_first_{is_days}d": summarize_trades(is_trades, initial_cap, is_days),
                f"out_of_sample_last_{oos_days}d": summarize_trades(oos_trades, initial_cap, oos_days),
                "by_basket": summarize_baskets(
                    trades, original_set, unseen_set, initial_cap, lookback_days, is_days, oos_days, oos_split_ms
                ),
                "by_side": summarize_by_side(
                    trades, original_set, unseen_set, initial_cap, lookback_days, is_days, oos_days, oos_split_ms
                ),
            }

    primary_key = exec_cfg.get("primary_fee_profile", "hyperliquid_tier0_perp")
    primary_mode = exec_cfg.get("primary_entry_mode", "maker_limit")
    primary_profile = fee_profiles[primary_key]
    primary_use_maker = primary_mode == "maker_limit"

    primary_trades = trades_store[(primary_key, primary_mode)]
    primary_cnt = counters_store[(primary_key, primary_mode)]

    # Standalone mode attribution on primary profile (LONG_ONLY vs SHORT_ONLY vs COMBINED_LS)
    standalone_modes: dict[str, dict] = {}
    for label, sides in (
        ("LONG_ONLY", {"LONG"}),
        ("SHORT_ONLY", {"SHORT"}),
        ("COMBINED_LS", {"LONG", "SHORT"}),
    ):
        if label == "COMBINED_LS":
            m_trades, m_cnt = primary_trades, primary_cnt
        else:
            m_trades, m_cnt = simulate_portfolio(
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
        m_is = [t for t in m_trades if t["entry_time_ms"] < oos_split_ms]
        m_oos = [t for t in m_trades if t["entry_time_ms"] >= oos_split_ms]
        standalone_modes[label] = {
            **m_cnt,
            "overall": summarize_trades(m_trades, initial_cap, lookback_days),
            f"in_sample_first_{is_days}d": summarize_trades(m_is, initial_cap, is_days),
            f"out_of_sample_last_{oos_days}d": summarize_trades(m_oos, initial_cap, oos_days),
            "by_basket": summarize_baskets(
                m_trades, original_set, unseen_set, initial_cap, lookback_days, is_days, oos_days, oos_split_ms
            ),
        }

    in_sample = [t for t in primary_trades if t["entry_time_ms"] < oos_split_ms]
    out_of_sample = [t for t in primary_trades if t["entry_time_ms"] >= oos_split_ms]
    by_symbol = {
        sym: summarize_trades([t for t in primary_trades if t["symbol"] == sym], initial_cap, lookback_days)
        for sym in symbols
    }

    summary = {
        "architecture": "V4_ASYMMETRIC_LS_PERP_BREAKOUT",
        "run_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "exec_interval": exec_interval,
        "macro_interval": macro_interval,
        "period_days": lookback_days,
        "is_days": is_days,
        "oos_days": oos_days,
        "btc_leader_filter": use_btc_leader,
        "btc_daily_regime_pct": regime_pct,
        "raw_signals_generated": {
            "total": total_long_sigs + total_short_sigs,
            "long": total_long_sigs,
            "short": total_short_sigs,
        },
        "primary_fee_profile": primary_key,
        "primary_entry_mode": primary_mode,
        **primary_cnt,
        "standalone_modes": standalone_modes,
        "exchange_ab_comparison": ab_comparison,
        "overall": summarize_trades(primary_trades, initial_cap, lookback_days),
        f"in_sample_first_{is_days}d": summarize_trades(in_sample, initial_cap, is_days),
        f"out_of_sample_last_{oos_days}d": summarize_trades(out_of_sample, initial_cap, oos_days),
        "by_side": summarize_by_side(
            primary_trades, original_set, unseen_set, initial_cap, lookback_days, is_days, oos_days, oos_split_ms
        ),
        "by_basket": summarize_baskets(
            primary_trades, original_set, unseen_set, initial_cap, lookback_days, is_days, oos_days, oos_split_ms
        ),
        "by_symbol": by_symbol,
        "assumptions": {
            "btc_leader_gate": "BULL (>50&200 EMA) | BEAR (<50&200 EMA & 50 EMA down) | NEUTRAL (cash)",
            "long_rule": (
                f"Fresh 4H close > 20D High & > 30D VAH & > rising 7D VWAP; "
                f"close_pos >= {strat_cfg.get('min_breakout_close_pos', 0.60):.2f}; "
                f"{strat_cfg['long_atr_stop_multiplier']}x ATR SL; "
                f"{exec_cfg['long_partial_tp_pct']*100:.0f}% TP1 @ +{exec_cfg['long_breakeven_trigger_r']:.1f}R; 10D Low trail"
            ),
            "short_rule": (
                f"Fresh 4H close < 20D Low & < 30D VAL & < falling 7D VWAP; "
                f"close_pos <= {1.0 - strat_cfg.get('min_breakout_close_pos', 0.60):.2f}; "
                f"{strat_cfg['short_atr_stop_multiplier']}x ATR SL; "
                f"{exec_cfg['short_partial_tp_pct']*100:.0f}% TP1 @ +{exec_cfg['short_breakeven_trigger_r']:.1f}R; 7D High trail"
            ),
            "funding_model": "Real 8H historical Binance USD-M funding settled on open qty at bar open; crowding gate applied",
            "margin_model": f"Isolated {max_leverage:.1f}x leverage, {exec_cfg.get('maintenance_margin_pct', 0.005)*100:.2f}% maint margin",
            "primary_entry_mode": primary_mode,
            "max_position_equity_pct": max_pos_eq_pct,
            "max_open_positions": max_open_positions,
            "post_sl_cooldown_hours": float(exec_cfg.get("post_sl_cooldown_hours", 24)),
            "intra_candle_order": "FUNDING_AT_OPEN -> LIQUIDATION -> HARD_OR_BE_STOP -> PARTIAL_TP1 -> DONCHIAN_TRAIL",
        },
    }

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    summary_path = RESULTS_DIR / "latest_summary.json"
    primary_trades_path = RESULTS_DIR / "latest_trades.csv"
    alt_mode = "maker_limit" if primary_mode == "market_open" else "market_open"
    alt_trades_path = RESULTS_DIR / f"latest_trades_{primary_key}_{alt_mode}.csv"

    with open(summary_path, "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2)

    write_trades_csv(primary_trades_path, primary_trades)
    write_trades_csv(alt_trades_path, trades_store[(primary_key, alt_mode)])
    saved_csvs = [primary_trades_path, alt_trades_path]
    for key in fee_profiles:
        p = RESULTS_DIR / f"latest_trades_{key}.csv"
        write_trades_csv(p, trades_store[(key, primary_mode)])
        saved_csvs.append(p)

    print("\n================ V4 (RUN 011) EXCHANGE & ENTRY MODE COMPARISON ================")
    print(
        f"{'Exchange & Entry Mode':<46} | {'Trd':>3} | {'WR%':>5} | {'PF':>5} | {'AvgR':>6} | "
        f"{'Gross$':>7} | {'Fees$':>5} | {'Fund$':>6} | {'Net$':>7} | {'DD%':>5} | {'OOS$':>7}"
    )
    print("-" * 130)
    for key, block in ab_comparison.items():
        for mode_key, tag in (("market_open", "Market"), ("maker_limit", "Maker")):
            m = block[mode_key]
            ov = m["overall"]
            oos = m[f"out_of_sample_last_{oos_days}d"]["net_pnl_usd"]
            label = f"{block['label'][:36]} [{tag}]"
            print(
                f"{label:<46} | {ov['total_trades']:>3} | {ov['win_rate_pct']:>5.1f} | "
                f"{ov['profit_factor']:>5.2f} | {ov['avg_r']:>+6.3f} | {ov['gross_pnl_usd']:>+7.2f} | "
                f"{ov['total_fees_usd']:>5.2f} | {ov['total_funding_usd']:>+6.2f} | "
                f"{ov['net_pnl_usd']:>+7.2f} | {ov['max_drawdown_pct']:>5.2f} | {oos:>+7.2f}"
            )

    print(f"\n================ STANDALONE MODE ATTRIBUTION ({primary_key} / {primary_mode}) ================")
    print(
        f"{'Mode':<14} | {'Trd':>3} | {'WR%':>5} | {'PF':>5} | {'AvgR':>6} | {'Fund$':>6} | "
        f"{'Net$':>7} | {'DD%':>5} | {'IS$':>7} | {'OOS$':>7} | {'Orig5$':>7} | {'Unseen4$':>8}"
    )
    print("-" * 114)
    for label in ("LONG_ONLY", "SHORT_ONLY", "COMBINED_LS"):
        m = standalone_modes[label]
        ov = m["overall"]
        is_net = m[f"in_sample_first_{is_days}d"]["net_pnl_usd"]
        oos_net = m[f"out_of_sample_last_{oos_days}d"]["net_pnl_usd"]
        o5 = m["by_basket"]["original_5"]["overall"]["net_pnl_usd"]
        u4 = m["by_basket"]["unseen_4"]["overall"]["net_pnl_usd"]
        print(
            f"{label:<14} | {ov['total_trades']:>3} | {ov['win_rate_pct']:>5.1f} | {ov['profit_factor']:>5.2f} | "
            f"{ov['avg_r']:>+6.3f} | {ov['total_funding_usd']:>+6.2f} | {ov['net_pnl_usd']:>+7.2f} | "
            f"{ov['max_drawdown_pct']:>5.2f} | {is_net:>+7.2f} | {oos_net:>+7.2f} | {o5:>+7.2f} | {u4:>+8.2f}"
        )

    print(f"\nSaved: {summary_path}")
    for p in saved_csvs:
        print(f"Saved: {p}")


if __name__ == "__main__":
    run_backtest()
import argparse
import html
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from src.backtest_intraday import (
        IntradaySignal,
        generate_intraday_signals,
        map_funding_to_bars,
    )
    from src.chart_snapshot import render_trade_snapshot
    from src.live_scanner_v4 import (
        fetch_hyperliquid_mids,
        fetch_recent_closed_klines,
        fetch_recent_funding_rates,
        fmt_myt,
        fmt_price,
        fmt_row,
        fmt_usd_signed,
        load_dotenv_if_present,
        redact_secrets,
        send_telegram,
        send_telegram_photo,
    )
    from src.paper_state_v5 import (
        apply_cash_adjustment,
        compute_equity,
        compute_liq_price,
        compute_nav,
        load_state,
        ms_to_iso,
        prune_expired_cooldowns,
        record_closed_trade,
        save_state,
        unrealized_pnl,
        update_drawdown_stats,
    )
    from src.strategy.indicators import (
        build_btc_daily_regime,
        compute_donchian_high,
        compute_donchian_low,
        compute_ema,
        compute_rolling_vwap,
        compute_volume_ma,
    )
except ImportError:
    from backtest_intraday import (
        IntradaySignal,
        generate_intraday_signals,
        map_funding_to_bars,
    )
    try:
        from chart_snapshot import render_trade_snapshot
    except ImportError:
        render_trade_snapshot = None  # type: ignore[assignment]
    from live_scanner_v4 import (
        fetch_hyperliquid_mids,
        fetch_recent_closed_klines,
        fetch_recent_funding_rates,
        fmt_myt,
        fmt_price,
        fmt_row,
        fmt_usd_signed,
        load_dotenv_if_present,
        redact_secrets,
        send_telegram,
        send_telegram_photo,
    )
    from paper_state_v5 import (
        apply_cash_adjustment,
        compute_equity,
        compute_liq_price,
        compute_nav,
        load_state,
        ms_to_iso,
        prune_expired_cooldowns,
        record_closed_trade,
        save_state,
        unrealized_pnl,
        update_drawdown_stats,
    )
    from strategy.indicators import (
        build_btc_daily_regime,
        compute_donchian_high,
        compute_donchian_low,
        compute_ema,
        compute_rolling_vwap,
        compute_volume_ma,
    )

ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT_DIR / "config_intraday.json"

EXIT_REASON_LABELS_V5 = {
    "STOP_LOSS": "Hard Stop-Loss",
    "SAME_BAR_STOP_LOSS": "Same-Bar Stop-Loss",
    "BE_STOP": "Profit-Lock Stop (+0.5R)",
    "LIQUIDATION": "Isolated Liquidation",
    "SAME_BAR_LIQUIDATION": "Same-Bar Liquidation",
    "BE_ARMED_12H_TRAIL": "Locked + 12H Trail Exit",
    "DONCHIAN_12H_TRAIL": "12H Trail Exit",
}


def _state_fingerprint(state: dict[str, Any]) -> str:
    """Serializes state excluding last_processed_30m_close_ms to avoid empty idle Git commits."""
    snap = {k: v for k, v in state.items() if k != "last_processed_30m_close_ms"}
    return json.dumps(snap, sort_keys=True)


def process_30m_bar(
    ts: int,
    symbols: list[str],
    bars_30m_by_sym: dict[str, list[dict]],
    bar_lookup: dict[str, dict[int, dict]],
    long_exit_dc_lookup: dict[str, dict[int, float | None]],
    short_exit_dc_lookup: dict[str, dict[int, float | None]],
    rvwap_by_sym: dict[str, list[float | None]],
    vol_ma_by_sym: dict[str, list[float | None]],
    funding_by_bar: dict[str, dict[int, list[float]]],
    signals_by_sym_time: dict[tuple[str, int], IntradaySignal],
    state: dict[str, Any],
    trade_log_path: Path,
    exec_cfg: dict[str, Any],
    strat_cfg: dict[str, Any],
    fee_profile: dict[str, Any],
    hl_mids: dict[str, float] | None = None,
    latest_funding_8h: dict[str, float] | None = None,
) -> list[tuple[str, bytes | None]]:
    """
    Processes a single strictly closed 30m bar using frozen V5 Run 002 ($10 2x Iso) rules.
    Order: FUNDING -> LIQUIDATION -> HARD_OR_LOCK_STOP -> PROFIT_LOCK(+1.5R -> +0.5R) -> 12H TRAIL.
    """
    alerts: list[tuple[str, bytes | None]] = []

    use_maker = exec_cfg.get("primary_entry_mode", "maker_limit") == "maker_limit"
    entry_mode_str = "MAKER_LIMIT" if use_maker else "MARKET_OPEN"
    max_leverage = max(1.0, float(exec_cfg.get("max_leverage", 2.0)))
    maint_margin = float(exec_cfg.get("maintenance_margin_pct", 0.005))
    min_order_usd = float(exec_cfg.get("min_order_usd", 10.0))

    risk_pct = float(exec_cfg.get("risk_per_trade_pct", 0.02))
    max_open_positions = int(exec_cfg.get("max_open_positions", 2))
    max_pos_eq_pct = float(exec_cfg.get("max_position_equity_pct", 0.65))
    limit_discount = float(exec_cfg.get("maker_limit_discount_pct", 0.0010))
    limit_expiry_bars = int(exec_cfg.get("maker_limit_expiry_bars", 2))
    cooldown_ms = int(float(exec_cfg.get("post_sl_cooldown_hours", 4)) * 3_600_000)
    be_trigger_r = float(exec_cfg.get("breakeven_trigger_r", 1.5))
    profit_lock_r = float(exec_cfg.get("profit_lock_r", 0.5))
    atr_mult = float(strat_cfg.get("atr_stop_multiplier", 2.5))

    maker_fee = float(fee_profile["maker_fee_pct"])
    taker_fee = float(fee_profile["taker_fee_pct"])
    slippage = float(fee_profile["slippage_pct"])
    entry_fee_rate = maker_fee if use_maker else taker_fee

    prune_expired_cooldowns(state, ts)
    open_positions = state["open_positions"]
    pending_orders = state["pending_orders"]
    sl_cooldown_until = state["sl_cooldown_until"]

    prices_at_ts = {
        sym: bar_lookup[sym][ts]["close"]
        for sym in symbols
        if sym in bar_lookup and ts in bar_lookup[sym]
    }

    # 1. Manage existing open positions
    for sym in list(open_positions.keys()):
        b = bar_lookup.get(sym, {}).get(ts)
        if b is None:
            continue
        pos = open_positions[sym]
        side = str(pos.get("side", "LONG"))

        rates = funding_by_bar.get(sym, {}).get(ts)
        if rates and float(pos["remaining_qty"]) > 0:
            mark_notional = float(pos["remaining_qty"]) * b["open"]
            for rate in rates:
                cf = (-mark_notional * rate) if side == "LONG" else (mark_notional * rate)
                state["cash_usd"] = float(state["cash_usd"]) + cf
                pos["total_funding"] = float(pos["total_funding"]) + cf

        exited_all = False
        exit_reason = ""
        final_exit_px = 0.0

        liq_px = float(pos["liq_price"])
        cur_sl = float(pos["current_sl"])
        hit_liq = (b["low"] <= liq_px) if side == "LONG" else (b["high"] >= liq_px)
        hit_sl = (b["low"] <= cur_sl) if side == "LONG" else (b["high"] >= cur_sl)

        if hit_liq:
            pnl_rem = unrealized_pnl(pos, liq_px)
            rem_eq = float(pos["margin_locked"]) + pnl_rem
            liq_penalty = max(0.0, rem_eq)
            if rem_eq < 0:
                state["cash_usd"] = float(state["cash_usd"]) + rem_eq
            pos["realized_gross"] = float(pos["realized_gross"]) + pnl_rem
            pos["total_fees"] = float(pos["total_fees"]) + liq_penalty
            pos["margin_locked"] = 0.0
            pos["remaining_qty"] = 0.0
            exited_all = True
            final_exit_px = liq_px
            exit_reason = "LIQUIDATION"

        elif hit_sl:
            fill_px = cur_sl * (1.0 - slippage) if side == "LONG" else cur_sl * (1.0 + slippage)
            pnl_rem = unrealized_pnl(pos, fill_px)
            fee = (float(pos["remaining_qty"]) * fill_px) * taker_fee
            state["cash_usd"] = float(state["cash_usd"]) + float(pos["margin_locked"]) + pnl_rem - fee
            pos["realized_gross"] = float(pos["realized_gross"]) + pnl_rem
            pos["total_fees"] = float(pos["total_fees"]) + fee
            pos["margin_locked"] = 0.0
            pos["remaining_qty"] = 0.0
            exited_all = True
            final_exit_px = fill_px
            exit_reason = "BE_STOP" if pos["be_armed"] else "STOP_LOSS"

        else:
            be_trig = float(pos["be_trigger_px"])
            hit_be = (b["high"] >= be_trig) if side == "LONG" else (b["low"] <= be_trig)
            if not pos["be_armed"] and hit_be:
                entry_px = float(pos["entry_price"])
                lock_offset = profit_lock_r * float(pos["risk_per_unit"])
                if side == "LONG":
                    lock_px = entry_px * (1.0 + entry_fee_rate + taker_fee + slippage) + lock_offset
                    pos["current_sl"] = max(float(pos["current_sl"]), lock_px)
                    dc_now = long_exit_dc_lookup.get(sym, {}).get(ts)
                    trail_txt = f"12H Low ({fmt_price(dc_now)})"
                else:
                    lock_px = entry_px * (1.0 - entry_fee_rate - taker_fee - slippage) - lock_offset
                    pos["current_sl"] = min(float(pos["current_sl"]), lock_px)
                    dc_now = short_exit_dc_lookup.get(sym, {}).get(ts)
                    trail_txt = f"12H High ({fmt_price(dc_now)})"

                pos["be_armed"] = True
                alerts.append(
                    (
                        "\n".join(
                            [
                                f"<b>V5 PROFIT LOCK (+{be_trigger_r:.1f}R)</b>  |  <b>{html.escape(sym)}</b>  <code>{side}</code>",
                                f"<i>{fmt_myt(ts)}</i>",
                                "",
                                fmt_row("Action", f"Move 100% SL to <b>{fmt_price(float(pos['current_sl']))}</b> <i>(+{profit_lock_r:.1f}R locked)</i>"),
                                fmt_row("Runner", f"100% trailing {trail_txt}"),
                            ]
                        ),
                        None,
                    )
                )

            if float(pos["remaining_qty"]) > 0:
                if side == "LONG":
                    dc_exit = long_exit_dc_lookup.get(sym, {}).get(ts)
                    trail_hit = dc_exit is not None and b["close"] < dc_exit
                else:
                    dc_exit = short_exit_dc_lookup.get(sym, {}).get(ts)
                    trail_hit = dc_exit is not None and b["close"] > dc_exit

                if trail_hit:
                    fill_px = (
                        b["close"] * (1.0 - slippage)
                        if side == "LONG"
                        else b["close"] * (1.0 + slippage)
                    )
                    pnl_rem = unrealized_pnl(pos, fill_px)
                    fee = (float(pos["remaining_qty"]) * fill_px) * taker_fee
                    state["cash_usd"] = float(state["cash_usd"]) + float(pos["margin_locked"]) + pnl_rem - fee
                    pos["realized_gross"] = float(pos["realized_gross"]) + pnl_rem
                    pos["total_fees"] = float(pos["total_fees"]) + fee
                    pos["margin_locked"] = 0.0
                    pos["remaining_qty"] = 0.0
                    exited_all = True
                    final_exit_px = fill_px
                    exit_reason = "BE_ARMED_12H_TRAIL" if pos["be_armed"] else "DONCHIAN_12H_TRAIL"

        if exited_all:
            gross = float(pos["realized_gross"])
            fees = float(pos["total_fees"])
            funding = float(pos["total_funding"])
            net_pnl = gross - fees + funding
            init_risk = float(pos["initial_risk_usd"])
            r_mult = net_pnl / init_risk if init_risk > 0 else 0.0

            if exit_reason in ("STOP_LOSS", "LIQUIDATION") and cooldown_ms > 0:
                sl_cooldown_until[sym] = ts + cooldown_ms

            trade_row = {
                "side": side,
                "symbol": sym,
                "playbook": pos["playbook"],
                "entry_mode": pos["entry_mode"],
                "entry_time": ms_to_iso(int(pos["entry_time_ms"])),
                "exit_time": ms_to_iso(ts),
                "entry_price": round(float(pos["entry_price"]), 6),
                "stop_loss": round(float(pos["initial_sl"]), 6),
                "be_trigger_px": round(float(pos["be_trigger_px"]), 6),
                "exit_price": round(final_exit_px, 6),
                "notional_usd": round(float(pos["notional_usd"]), 2),
                "margin_usd": round(float(pos["initial_margin"]), 2),
                "exit_reason": exit_reason,
                "gross_pnl_usd": round(gross, 4),
                "fees_usd": round(fees, 4),
                "funding_pnl_usd": round(funding, 4),
                "net_pnl_usd": round(net_pnl, 4),
                "r_multiple": round(r_mult, 3),
                "confluence_score": int(pos["confluence_score"]),
                "level_price": round(float(pos["level_price"]), 6),
                "vol_ratio": round(float(pos["vol_ratio"]), 2),
                "atr_pct": round(float(pos["atr_pct"]), 2),
                "rolling_vwap": round(float(pos["rolling_vwap"]), 6),
            }
            del open_positions[sym]
            record_closed_trade(state, trade_log_path, trade_row, prices_at_ts)
            eq_now = compute_equity(state, prices_at_ts)
            nav_now = compute_nav(state, eq_now)
            tot_trd = int(state["stats"]["total_trades"])
            wr = (int(state["stats"]["wins"]) / tot_trd * 100.0) if tot_trd > 0 else 0.0
            reason_nice = EXIT_REASON_LABELS_V5.get(exit_reason, exit_reason)
            alerts.append(
                (
                    "\n".join(
                        [
                            f"<b>V5 CLOSED ({side})</b>  |  <b>{html.escape(sym)}</b>  <code>{r_mult:+.2f}R</code>",
                            f"<i>{fmt_myt(ts)}  •  {html.escape(reason_nice)}</i>",
                            "",
                            fmt_row("Result", f"<b>{fmt_usd_signed(net_pnl)}</b>  <i>(Fees ${fees:.3f}  |  Fund {fmt_usd_signed(funding)})</i>"),
                            fmt_row("Price", f"{fmt_price(float(pos['entry_price']))} -> {fmt_price(final_exit_px)}"),
                            fmt_row("Equity", f"${eq_now:.2f}  <i>(NAV {(nav_now - 1.0)*100:+.2f}%  |  {tot_trd} closed  |  {wr:.1f}% WR)</i>"),
                        ]
                    ),
                    None,
                )
            )

    # 2. Check pending Maker Limit orders in descending confluence_score priority
    ordered_pending = sorted(
        pending_orders.keys(),
        key=lambda s: (
            -int(pending_orders[s]["confluence_score"]),
            -float(pending_orders[s]["vol_ratio"]),
            s,
        ),
    )
    for sym in ordered_pending:
        b = bar_lookup.get(sym, {}).get(ts)
        if b is None:
            continue
        if ts < int(sl_cooldown_until.get(sym, 0)):
            del pending_orders[sym]
            continue
        if len(open_positions) >= max_open_positions:
            del pending_orders[sym]
            continue

        pend = pending_orders[sym]
        side = str(pend["side"])
        pend["bars_waited"] = int(pend["bars_waited"]) + 1
        stop_loss = float(pend["stop_loss"])

        gapped = (side == "LONG" and b["open"] <= stop_loss) or (
            side == "SHORT" and b["open"] >= stop_loss
        )
        if gapped:
            cmp_sym = "&lt;=" if side == "LONG" else "&gt;="
            alerts.append(
                (
                    "\n".join(
                        [
                            f"<b>V5 LIMIT CANCELED ({side})</b>  |  <b>{html.escape(sym)}</b>",
                            f"<i>{fmt_myt(ts)}</i>",
                            "",
                            fmt_row("Reason", f"Opened past hard stop ({fmt_price(b['open'])} {cmp_sym} {fmt_price(stop_loss)})"),
                        ]
                    ),
                    None,
                )
            )
            del pending_orders[sym]
            continue

        filled = False
        fill_price = 0.0
        if use_maker:
            limit_px = float(pend["limit_price"])
            if side == "LONG" and b["low"] <= limit_px:
                fill_price = min(b["open"], limit_px)
                filled = True
            elif side == "SHORT" and b["high"] >= limit_px:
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
            eq = compute_equity(state, prices_at_ts)
            stop_dist_pct = (
                (fill_price - stop_loss) / fill_price
                if side == "LONG"
                else (stop_loss - fill_price) / fill_price
            ) if fill_price > 0 else 0.0
            cash = float(state["cash_usd"])

            if stop_dist_pct > 0.003:
                risk_usd = eq * risk_pct
                target_notional = max(risk_usd / stop_dist_pct, min_order_usd)
                max_notional_eq = eq * max_pos_eq_pct * max_leverage
                max_affordable = cash / ((1.0 / max_leverage) + entry_fee_rate)
                notional = min(target_notional, max_notional_eq, max_affordable)

                if notional >= min_order_usd:
                    margin_locked = notional / max_leverage
                    fee = notional * entry_fee_rate
                    state["cash_usd"] = cash - margin_locked - fee
                    qty = notional / fill_price
                    risk_per_unit = (
                        (fill_price - stop_loss)
                        if side == "LONG"
                        else (stop_loss - fill_price)
                    )
                    actual_risk_usd = qty * risk_per_unit
                    be_trigger_px = (
                        fill_price + be_trigger_r * risk_per_unit
                        if side == "LONG"
                        else fill_price - be_trigger_r * risk_per_unit
                    )
                    liq_px = compute_liq_price(side, fill_price, max_leverage, maint_margin)

                    same_bar_liq = (b["low"] <= liq_px) if side == "LONG" else (b["high"] >= liq_px)
                    same_bar_sl = (b["low"] <= stop_loss) if side == "LONG" else (b["high"] >= stop_loss)

                    if same_bar_liq or same_bar_sl:
                        if same_bar_liq:
                            exit_px = liq_px
                            gross = (
                                (exit_px - fill_price) * qty
                                if side == "LONG"
                                else (fill_price - exit_px) * qty
                            )
                            rem_eq = margin_locked + gross
                            extra_fee = max(0.0, rem_eq)
                            if rem_eq < 0:
                                state["cash_usd"] = float(state["cash_usd"]) + rem_eq
                            tot_fees = fee + extra_fee
                            reason_code = "SAME_BAR_LIQUIDATION"
                        else:
                            exit_px = (
                                stop_loss * (1.0 - slippage)
                                if side == "LONG"
                                else stop_loss * (1.0 + slippage)
                            )
                            gross = (
                                (exit_px - fill_price) * qty
                                if side == "LONG"
                                else (fill_price - exit_px) * qty
                            )
                            sl_fee = (qty * exit_px) * taker_fee
                            state["cash_usd"] = float(state["cash_usd"]) + margin_locked + gross - sl_fee
                            tot_fees = fee + sl_fee
                            reason_code = "SAME_BAR_STOP_LOSS"

                        net = gross - tot_fees
                        r_mult = net / actual_risk_usd if actual_risk_usd > 0 else 0.0
                        if cooldown_ms > 0:
                            sl_cooldown_until[sym] = ts + cooldown_ms

                        trade_row = {
                            "side": side,
                            "symbol": sym,
                            "playbook": pend["playbook"],
                            "entry_mode": entry_mode_str,
                            "entry_time": ms_to_iso(ts),
                            "exit_time": ms_to_iso(ts),
                            "entry_price": round(fill_price, 6),
                            "stop_loss": round(stop_loss, 6),
                            "be_trigger_px": round(be_trigger_px, 6),
                            "exit_price": round(exit_px, 6),
                            "notional_usd": round(notional, 2),
                            "margin_usd": round(margin_locked, 2),
                            "exit_reason": reason_code,
                            "gross_pnl_usd": round(gross, 4),
                            "fees_usd": round(tot_fees, 4),
                            "funding_pnl_usd": 0.0,
                            "net_pnl_usd": round(net, 4),
                            "r_multiple": round(r_mult, 3),
                            "confluence_score": int(pend["confluence_score"]),
                            "level_price": round(float(pend["level_price"]), 6),
                            "vol_ratio": round(float(pend["vol_ratio"]), 2),
                            "atr_pct": round(float(pend["atr_pct"]), 2),
                            "rolling_vwap": round(float(pend["rolling_vwap"]), 6),
                        }
                        record_closed_trade(state, trade_log_path, trade_row, prices_at_ts)
                        eq_now = compute_equity(state, prices_at_ts)
                        reason_nice = EXIT_REASON_LABELS_V5.get(reason_code, reason_code)
                        alerts.append(
                            (
                                "\n".join(
                                    [
                                        f"<b>V5 CLOSED ({side})</b>  |  <b>{html.escape(sym)}</b>  <code>{r_mult:+.2f}R</code>",
                                        f"<i>{fmt_myt(ts)}  •  {html.escape(reason_nice)}</i>",
                                        "",
                                        fmt_row("Result", f"<b>{fmt_usd_signed(net)}</b>  <i>(Fees ${tot_fees:.3f})</i>"),
                                        fmt_row("Price", f"{fmt_price(fill_price)} -> {fmt_price(exit_px)}"),
                                        fmt_row("Equity", f"${eq_now:.2f}"),
                                    ]
                                ),
                                None,
                            )
                        )
                    else:
                        open_positions[sym] = {
                            "side": side,
                            "playbook": pend["playbook"],
                            "entry_mode": entry_mode_str,
                            "entry_time_ms": ts,
                            "entry_price": fill_price,
                            "initial_qty": qty,
                            "remaining_qty": qty,
                            "notional_usd": notional,
                            "initial_margin": margin_locked,
                            "margin_locked": margin_locked,
                            "risk_per_unit": risk_per_unit,
                            "initial_risk_usd": actual_risk_usd,
                            "initial_sl": stop_loss,
                            "current_sl": stop_loss,
                            "liq_price": liq_px,
                            "be_trigger_px": be_trigger_px,
                            "be_armed": False,
                            "realized_gross": 0.0,
                            "total_fees": fee,
                            "total_funding": 0.0,
                            "confluence_score": int(pend["confluence_score"]),
                            "level_price": float(pend["level_price"]),
                            "vol_ratio": float(pend["vol_ratio"]),
                            "atr_pct": float(pend["atr_pct"]),
                            "rolling_vwap": float(pend["rolling_vwap"]),
                        }
                        if side == "LONG":
                            dc_now = long_exit_dc_lookup.get(sym, {}).get(ts)
                            trail_lbl = "12H Low"
                            sl_sign = "-"
                        else:
                            dc_now = short_exit_dc_lookup.get(sym, {}).get(ts)
                            trail_lbl = "12H High"
                            sl_sign = "+"

                        alerts.append(
                            (
                                "\n".join(
                                    [
                                        f"<b>V5 FILLED ({side})</b>  |  <b>{html.escape(sym)}</b>  <code>30M PERP</code>",
                                        f"<i>{fmt_myt(ts)}  •  Slot {len(open_positions)}/{max_open_positions}  •  {max_leverage:.1f}x Iso</i>",
                                        "",
                                        fmt_row("Entry", f"<b>{fmt_price(fill_price)}</b>"),
                                        fmt_row("Size", f"${notional:.2f}  <i>(Margin ${margin_locked:.2f}  |  Risk ${actual_risk_usd:.2f})</i>"),
                                        fmt_row("Hard Stop", f"{fmt_price(stop_loss)}  <i>({sl_sign}{stop_dist_pct*100:.2f}%)</i>"),
                                        fmt_row("Lock Trig", f"{fmt_price(be_trigger_px)}  <i>(+{be_trigger_r:.1f}R -> SL +{profit_lock_r:.1f}R)</i>"),
                                        fmt_row(trail_lbl, f"{fmt_price(dc_now)}"),
                                    ]
                                ),
                                None,
                            )
                        )
            del pending_orders[sym]
        elif int(pend["bars_waited"]) >= limit_expiry_bars:
            alerts.append(
                (
                    "\n".join(
                        [
                            f"<b>V5 LIMIT EXPIRED ({side})</b>  |  <b>{html.escape(sym)}</b>",
                            f"<i>{fmt_myt(ts)}</i>",
                            "",
                            fmt_row("Limit Px", f"{fmt_price(float(pend['limit_price']))}  <i>(Unfilled after {limit_expiry_bars*30}m — canceled)</i>"),
                        ]
                    ),
                    None,
                )
            )
            del pending_orders[sym]

    # 3. Queue new V5 30m signals (only if slot AND $10 minimum order margin are available)
    eq_now = compute_equity(state, prices_at_ts)
    min_cash_needed = min_order_usd * ((1.0 / max_leverage) + entry_fee_rate)
    can_afford_new = (
        float(state["cash_usd"]) >= min_cash_needed
        and (eq_now * max_pos_eq_pct * max_leverage) >= min_order_usd
    )

    if can_afford_new:
        new_signals: list[tuple[str, IntradaySignal]] = []
        for sym in symbols:
            sig = signals_by_sym_time.get((sym, ts))
            if sig is None:
                continue
            if sym in open_positions or sym in pending_orders:
                continue
            if ts < int(sl_cooldown_until.get(sym, 0)):
                continue
            new_signals.append((sym, sig))

        new_signals.sort(key=lambda item: (-item[1].confluence_score, -item[1].vol_ratio, item[0]))
        for sym, sig in new_signals:
            if len(open_positions) + len(pending_orders) >= max_open_positions:
                break

            # Reserve enough free cash across concurrent pending orders
            reserved_cash = len(pending_orders) * min_cash_needed
            if (float(state["cash_usd"]) - reserved_cash) < min_cash_needed:
                break

            side = sig.side
            if side == "LONG":
                limit_px = sig.entry_ref * (1.0 - limit_discount)
                if limit_px <= sig.stop_loss:
                    continue
                stop_dist_pct = (limit_px - sig.stop_loss) / limit_px
                lock_trig_est = limit_px + be_trigger_r * (limit_px - sig.stop_loss)
                dc_now = long_exit_dc_lookup.get(sym, {}).get(ts)
                header_title = "V5 LONG BREAKOUT"
                order_lbl = "Limit Buy"
                disc_txt = f"-{limit_discount*100:.2f}%"
                sl_txt = f"-{stop_dist_pct*100:.2f}%, {atr_mult:.1f}x ATR"
                trail_txt = f"30m close &lt; 12H Low ({fmt_price(dc_now)})"
                lvl_lbl = "24H High"
                vwap_dir = "Rising"
            else:
                limit_px = sig.entry_ref * (1.0 + limit_discount)
                if limit_px >= sig.stop_loss:
                    continue
                stop_dist_pct = (sig.stop_loss - limit_px) / limit_px
                lock_trig_est = limit_px - be_trigger_r * (sig.stop_loss - limit_px)
                dc_now = short_exit_dc_lookup.get(sym, {}).get(ts)
                header_title = "V5 SHORT BREAKDOWN"
                order_lbl = "Limit Sell"
                disc_txt = f"+{limit_discount*100:.2f}%"
                sl_txt = f"+{stop_dist_pct*100:.2f}%, {atr_mult:.1f}x ATR"
                trail_txt = f"30m close &gt; 12H High ({fmt_price(dc_now)})"
                lvl_lbl = "24H Low"
                vwap_dir = "Falling"

            pending_orders[sym] = {
                "side": side,
                "playbook": sig.playbook,
                "signal_time_ms": ts,
                "entry_ref": sig.entry_ref,
                "limit_price": limit_px,
                "stop_loss": sig.stop_loss,
                "confluence_score": sig.confluence_score,
                "level_price": sig.breakout_level,
                "vol_ratio": sig.vol_ratio,
                "atr_pct": round(sig.atr_pct * 100.0, 2),
                "rolling_vwap": sig.rolling_vwap,
                "bars_waited": 0,
            }

            action_lines = [
                f"<b>ACTION PLAN</b>  <i>(Hyperliquid Maker, {max_leverage:.1f}x Iso)</i>",
                fmt_row(order_lbl, f"<b>{fmt_price(limit_px)}</b>  <i>({disc_txt}, valid {limit_expiry_bars*30}m)</i>"),
            ]
            if hl_mids and sym in hl_mids:
                hl_mid = hl_mids[sym]
                hl_limit = (
                    hl_mid * (1.0 - limit_discount)
                    if side == "LONG"
                    else hl_mid * (1.0 + limit_discount)
                )
                basis_pct = ((hl_mid - sig.entry_ref) / sig.entry_ref) * 100.0 if sig.entry_ref > 0 else 0.0
                action_lines.append(
                    fmt_row("HL Live", f"Mid {fmt_price(hl_mid)} <i>({basis_pct:+.2f}%)</i>  |  Limit <b>{fmt_price(hl_limit)}</b>")
                )
            action_lines.extend(
                [
                    fmt_row("Hard Stop", f"{fmt_price(sig.stop_loss)}  <i>({sl_txt})</i>"),
                    fmt_row("Lock Trig", f"{fmt_price(lock_trig_est)}  <i>(+{be_trigger_r:.1f}R -> SL +{profit_lock_r:.1f}R)</i>"),
                    fmt_row("Trail 100%", trail_txt),
                ]
            )

            proof_lines = [
                "<b>DATA PROOF</b>",
                fmt_row(lvl_lbl, f"{fmt_price(sig.breakout_level)} -> {fmt_price(sig.entry_ref)}"),
                fmt_row("24H VWAP", f"{fmt_price(sig.rolling_vwap)}  <i>({vwap_dir})</i>"),
                fmt_row("Flow", f"{sig.vol_ratio:.2f}x Vol  |  Close {sig.close_pos*100:.0f}%  |  ATR {sig.atr_pct*100:.2f}%"),
            ]
            if latest_funding_8h and sym in latest_funding_8h:
                fr8 = latest_funding_8h[sym]
                apr_pct = fr8 * 1095.0 * 100.0
                proof_lines.append(
                    fmt_row("Funding", f"{fr8*100:+.4f}% / 8h  <i>({apr_pct:+.1f}% APR)</i>")
                )

            caption_html = "\n".join(
                [
                    f"<b>{header_title}</b>  |  <b>{html.escape(sym)}</b>  <code>30M PERP</code>",
                    f"<i>{fmt_myt(ts)}  •  Score {sig.confluence_score}/100</i>",
                    "",
                    *action_lines,
                    "",
                    *proof_lines,
                ]
            )

            chart_png: bytes | None = None
            if render_trade_snapshot is not None and sym in bars_30m_by_sym:
                try:
                    end_idx = sig.bar_index + 1
                    chart_png = render_trade_snapshot(
                        symbol=sym,
                        side=side,
                        bars=bars_30m_by_sym[sym][:end_idx],
                        rvwap_series=rvwap_by_sym.get(sym, [])[:end_idx],
                        vol_ma_series=vol_ma_by_sym.get(sym, [])[:end_idx],
                        entry_limit=limit_px,
                        stop_loss=sig.stop_loss,
                        tp1_price=lock_trig_est,
                        breakout_level=sig.breakout_level,
                        vp_edge_price=None,
                        vp_edge_label="",
                        confluence_score=sig.confluence_score,
                        signal_close_ms=ts,
                        strategy_label=f"V5 30M INTRADAY · {max_leverage:.1f}x ISOLATED",
                        be_trigger_r=be_trigger_r,
                        timeframe_label="30M",
                        dc_label_prefix="24H",
                        vwap_label="24H Rolling VWAP",
                        tp_label="LOCK",
                    )
                except Exception:
                    chart_png = None

            alerts.append((caption_html, chart_png))

    update_drawdown_stats(state, prices_at_ts)
    return alerts


def build_heartbeat_message(
    latest_ts: int,
    btc_4h_bars: list[dict],
    bars_30m_by_sym: dict[str, list[dict]],
    long_exit_dc_lookup: dict[str, dict[int, float | None]],
    short_exit_dc_lookup: dict[str, dict[int, float | None]],
    state: dict[str, Any],
    cfg: dict[str, Any],
    fetch_warnings: list[str] | None = None,
) -> str:
    strat = cfg["strategy"]
    exec_cfg = cfg["execution_sim"]
    symbols = [s for s in cfg["data"]["symbols"] if s in bars_30m_by_sym and bars_30m_by_sym[s]]
    entry_dc_bars = int(strat.get("entry_donchian_bars", 48))
    max_pos = int(exec_cfg.get("max_open_positions", 2))
    max_lev = float(exec_cfg.get("max_leverage", 2.0))
    min_order_usd = float(exec_cfg.get("min_order_usd", 10.0))

    btc_closes = [b["close"] for b in btc_4h_bars]
    btc_ema50_list = compute_ema(btc_closes, int(strat.get("macro_fast_ema_period", 50)))
    btc_ema200_list = compute_ema(btc_closes, int(strat["macro_ema_period"]))
    btc_ema50 = btc_ema50_list[-1] if btc_ema50_list else None
    btc_ema50_prev = btc_ema50_list[-6] if len(btc_ema50_list) >= 6 else None
    btc_ema200 = btc_ema200_list[-1] if btc_ema200_list else None
    btc_close = btc_closes[-1]

    btc_reg_series = build_btc_daily_regime(
        btc_4h_bars,
        macro_ema_period=int(strat["macro_ema_period"]),
        fast_ema_period=int(strat.get("macro_fast_ema_period", 50)),
    )
    regime_badge = btc_reg_series[-1][1] if btc_reg_series else "NEUTRAL"

    latest_prices = {sym: bars_30m_by_sym[sym][-1]["close"] for sym in symbols}
    eq = compute_equity(state, latest_prices)
    nav = compute_nav(state, eq)
    nav_ret_pct = (nav - 1.0) * 100.0
    net_dep = float(state.get("net_deposits_usd", state["initial_capital_usd"]))
    margin_used = sum(float(p["margin_locked"]) for p in state["open_positions"].values())
    free_cash = float(state["cash_usd"])
    min_margin_req = min_order_usd / max_lev

    if free_cash < min_margin_req and not state["open_positions"]:
        status_note = f"Paused: free cash (${free_cash:.2f}) below ${min_margin_req:.2f} margin min for ${min_order_usd:.0f} order."
    elif regime_badge == "BULL":
        status_note = f"Longs unlocked: scanning {len(symbols)} majors for 24H High 30m breakouts (US open 13-16 UTC blocked)."
    elif regime_badge == "BEAR":
        status_note = f"Shorts unlocked: scanning {len(symbols)} majors for 24H Low 30m breakdowns (US open 13-16 UTC blocked)."
    else:
        status_note = "Neutral 4H dead-zone between EMAs (100% cash, no new entries)."

    slope_tag = ""
    if btc_ema50 is not None and btc_ema50_prev is not None:
        slope_tag = "  |  Rising" if btc_ema50 > btc_ema50_prev else "  |  Falling"

    d50 = f"({((btc_close - btc_ema50) / btc_ema50 * 100.0):+.2f}%{slope_tag})" if (btc_ema50 and btc_ema50 > 0) else ""
    d200 = f"({((btc_close - btc_ema200) / btc_ema200 * 100.0):+.2f}%)" if (btc_ema200 and btc_ema200 > 0) else ""

    st = state["stats"]
    tot_trd = int(st["total_trades"])
    l_trd = int(st.get("long_trades", 0))
    s_trd = int(st.get("short_trades", 0))
    wr = (int(st["wins"]) / tot_trd * 100.0) if tot_trd > 0 else 0.0
    fund_tot = float(st.get("realized_funding_pnl_usd", 0.0))

    lines = [
        f"<b>V5 30M PERP BRIEF</b>  |  <code>{regime_badge}</code>",
        f"<i>{fmt_myt(latest_ts)}</i>",
        "",
        "<b>BTC 4H MACRO GATE</b>",
        fmt_row("Close", f"<b>{fmt_price(btc_close)}</b>", 8),
        fmt_row("50 EMA", f"{fmt_price(btc_ema50)}  <i>{d50}</i>", 8),
        fmt_row("200 EMA", f"{fmt_price(btc_ema200)}  <i>{d200}</i>", 8),
        f"<i>{status_note}</i>",
        "",
        f"<b>PAPER $10 LAB</b>  <i>(Hyperliquid Maker, {max_lev:.1f}x Iso)</i>",
        fmt_row("Equity", f"<b>${eq:.2f}</b>  <i>(NAV {nav_ret_pct:+.2f}%  |  Net Dep ${net_dep:.2f})</i>", 8),
        fmt_row("Margin", f"Cash ${free_cash:.2f}  |  Locked ${margin_used:.2f}  |  Slots {len(state['open_positions'])}/{max_pos}", 8),
        fmt_row("Record", f"{tot_trd} ({l_trd}L/{s_trd}S)  |  {wr:.1f}% WR  |  Fund {fmt_usd_signed(fund_tot)}  |  {float(st['max_drawdown_pct']):.2f}% DD", 8),
    ]

    if state["open_positions"]:
        lines.append("")
        lines.append("<b>OPEN POSITIONS</b>")
        for sym, pos in state["open_positions"].items():
            side = str(pos.get("side", "LONG"))
            px = latest_prices.get(sym, float(pos["entry_price"]))
            entry = float(pos["entry_price"])
            unr_pct = (
                ((px - entry) / entry * 100.0)
                if side == "LONG"
                else ((entry - px) / entry * 100.0)
            ) if entry > 0 else 0.0
            dc_lvl = (
                long_exit_dc_lookup.get(sym, {}).get(latest_ts)
                if side == "LONG"
                else short_exit_dc_lookup.get(sym, {}).get(latest_ts)
            )
            stage = "LOCK +0.5R" if pos["be_armed"] else "HARD SL"
            lines.append(
                fmt_row(
                    sym,
                    f"<code>{side[0]}</code> {fmt_price(px)} ({unr_pct:+.2f}%)  |  {stage}  |  SL {fmt_price(float(pos['current_sl']))}  |  12H {fmt_price(dc_lvl)}",
                    8,
                )
            )

    if regime_badge in ("BULL", "NEUTRAL"):
        long_radar: list[tuple[float, str, float, float]] = []
        for sym in symbols:
            b30 = bars_30m_by_sym[sym]
            dc_list = compute_donchian_high(b30, entry_dc_bars)
            dc_h = dc_list[-1] if dc_list else None
            if dc_h and dc_h > 0:
                px = b30[-1]["close"]
                dist_pct = ((px - dc_h) / dc_h) * 100.0
                long_radar.append((dist_pct, sym, px, dc_h))
        long_radar.sort(reverse=True)
        if long_radar:
            lines.append("")
            lines.append("<b>LONG RADAR (24H HIGH)</b>")
            limit_n = 3 if regime_badge == "BULL" else 2
            for dist_pct, sym, px, dc_h in long_radar[:limit_n]:
                lines.append(
                    fmt_row(sym, f"{dist_pct:+.2f}%  <i>({fmt_price(px)} vs {fmt_price(dc_h)})</i>", 8)
                )

    if regime_badge in ("BEAR", "NEUTRAL"):
        short_radar: list[tuple[float, str, float, float]] = []
        for sym in symbols:
            b30 = bars_30m_by_sym[sym]
            dc_list = compute_donchian_low(b30, entry_dc_bars)
            dc_l = dc_list[-1] if dc_list else None
            if dc_l and dc_l > 0:
                px = b30[-1]["close"]
                dist_pct = ((dc_l - px) / dc_l) * 100.0
                short_radar.append((dist_pct, sym, px, dc_l))
        short_radar.sort(reverse=True)
        if short_radar:
            lines.append("")
            lines.append("<b>SHORT RADAR (24H LOW)</b>")
            limit_n = 3 if regime_badge == "BEAR" else 2
            for dist_pct, sym, px, dc_l in short_radar[:limit_n]:
                lines.append(
                    fmt_row(sym, f"{dist_pct:+.2f}%  <i>({fmt_price(px)} vs {fmt_price(dc_l)})</i>", 8)
                )

    if fetch_warnings:
        lines.append("")
        lines.append("<b>DATA WARNINGS</b>")
        for w in fetch_warnings[:5]:
            lines.append(f"• {html.escape(w)}")

    return "\n".join(lines)


def run_scanner(
    dry_run: bool = False,
    force_heartbeat: bool = False,
    cash_adjust_usd: float = 0.0,
    cash_note: str = "",
) -> None:
    load_dotenv_if_present(ROOT_DIR / ".env")

    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    data_cfg = cfg["data"]
    exec_cfg = cfg["execution_sim"]
    strat_cfg = cfg["strategy"]
    live_cfg = cfg.get("live_scanner", {})

    base_url = data_cfg["base_url"]
    futures_base_url = data_cfg.get("futures_base_url", "https://fapi.binance.com")
    symbols = data_cfg["symbols"]
    exec_interval = data_cfg["exec_interval"]
    macro_interval = data_cfg["macro_interval"]

    fetch_30m = int(live_cfg.get("fetch_30m_bars", 120))
    fetch_4h = int(live_cfg.get("fetch_4h_bars", 260))
    fetch_funding = int(live_cfg.get("fetch_funding_bars", 120))
    heartbeat_hour = int(live_cfg.get("heartbeat_utc_hour", 0))
    strategy_tag = live_cfg.get("strategy_tag", "V5_RUN002_30M_10USD_FROZEN")

    state_path = ROOT_DIR / live_cfg.get("state_file", "state/paper_state_v5.json")
    trade_log_path = ROOT_DIR / live_cfg.get("trade_log_file", "state/paper_trades_v5.csv")
    initial_cap = float(exec_cfg["initial_capital_usd"])
    exit_dc_bars = int(exec_cfg.get("exit_donchian_bars", 24))
    rvwap_bars = int(strat_cfg.get("rolling_vwap_bars", 48))
    vol_ma_period = int(strat_cfg.get("vol_ma_period", 20))

    primary_key = exec_cfg.get("primary_fee_profile", "hyperliquid_tier0_perp")
    fee_profile = exec_cfg["exchange_fee_profiles"][primary_key]
    leader_sym = strat_cfg.get("leader_symbol", "BTCUSDT")

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

    bars_30m_by_sym: dict[str, list[dict]] = {}
    bars_4h_by_sym: dict[str, list[dict]] = {}
    funding_by_sym: dict[str, list[dict]] = {}
    bar_lookup: dict[str, dict[int, dict]] = {}
    long_exit_dc_lookup: dict[str, dict[int, float | None]] = {}
    short_exit_dc_lookup: dict[str, dict[int, float | None]] = {}
    rvwap_by_sym: dict[str, list[float | None]] = {}
    vol_ma_by_sym: dict[str, list[float | None]] = {}
    funding_by_bar: dict[str, dict[int, list[float]]] = {}
    fetch_warnings: list[str] = []

    for sym in symbols:
        try:
            b30 = fetch_recent_closed_klines(base_url, sym, exec_interval, fetch_30m, now_ms)
            b4 = fetch_recent_closed_klines(base_url, sym, macro_interval, fetch_4h, now_ms)
            if len(b30) < 80 or len(b4) < 210:
                raise RuntimeError(f"Insufficient closed candles: 30m={len(b30)}, 4h={len(b4)}")

            try:
                f_rows = fetch_recent_funding_rates(futures_base_url, sym, fetch_funding, now_ms)
            except Exception as f_exc:
                f_rows = []
                fetch_warnings.append(f"{sym} funding unavailable ({str(f_exc)[:60]})")

            bars_30m_by_sym[sym] = b30
            bars_4h_by_sym[sym] = b4
            funding_by_sym[sym] = f_rows
            bar_lookup[sym] = {b["close_time"]: b for b in b30}

            dc_lows = compute_donchian_low(b30, exit_dc_bars)
            dc_highs = compute_donchian_high(b30, exit_dc_bars)
            long_exit_dc_lookup[sym] = {b30[idx]["close_time"]: dc_lows[idx] for idx in range(len(b30))}
            short_exit_dc_lookup[sym] = {b30[idx]["close_time"]: dc_highs[idx] for idx in range(len(b30))}
            rv_raw = compute_rolling_vwap(b30, rvwap_bars)
            rvwap_by_sym[sym] = [item["rolling_vwap"] if item is not None else None for item in rv_raw]
            vol_ma_by_sym[sym] = compute_volume_ma(b30, vol_ma_period)
            funding_by_bar[sym] = map_funding_to_bars(b30, f_rows)
        except Exception as exc:
            if sym == leader_sym:
                raise RuntimeError(f"Leader symbol {leader_sym} data unavailable: {exc}") from None
            fetch_warnings.append(f"{sym}: skipped ({str(exc)[:80]})")
        time.sleep(0.06)

    active_symbols = [s for s in symbols if s in bars_30m_by_sym]
    latest_30m_ts = bars_30m_by_sym[leader_sym][-1]["close_time"]
    latest_prices = {sym: bars_30m_by_sym[sym][-1]["close"] for sym in active_symbols}

    state = load_state(state_path, initial_cap, strategy_tag)
    last_proc = int(state.get("last_processed_30m_close_ms", 0))
    state_needs_persist = (last_proc == 0)

    sent_count = 0

    # Apply optional withdrawal-safe deposit/withdrawal adjustment BEFORE processing bar
    if abs(cash_adjust_usd) >= 1e-6:
        actual_delta, eq_after, nav_after = apply_cash_adjustment(
            state,
            cash_adjust_usd,
            latest_prices,
            note=cash_note.strip() or ("deposit" if cash_adjust_usd > 0 else "withdrawal"),
        )
        state_needs_persist = True
        if not dry_run:
            save_state(state_path, state)
        flow_lbl = "DEPOSIT" if actual_delta >= 0 else "WITHDRAWAL"
        cf_msg = "\n".join(
            [
                f"<b>V5 {flow_lbl} RECORDED</b>  |  <code>NAV SAFE</code>",
                f"<i>{fmt_myt(now_ms)}</i>",
                "",
                fmt_row("Amount", f"<b>{fmt_usd_signed(actual_delta)}</b>  <i>({html.escape(cash_note.strip() or flow_lbl.lower())})</i>"),
                fmt_row("Equity", f"${eq_after:.2f}  <i>(Free Cash ${float(state['cash_usd']):.2f})</i>"),
                fmt_row("NAV", f"{nav_after:.4f}  <i>({(nav_after - 1.0)*100:+.2f}% true return  |  {float(state['stats']['max_drawdown_pct']):.2f}% DD)</i>"),
            ]
        )
        send_telegram(cf_msg, dry_run=dry_run)
        sent_count += 1

    btc_timestamps = [b["close_time"] for b in bars_30m_by_sym[leader_sym]]
    if last_proc == 0:
        to_process = [latest_30m_ts]
    else:
        to_process = [t for t in btc_timestamps if t > last_proc][-6:]

    if to_process:
        eval_start_ms = to_process[0]
        leader_regime_series = None
        if bool(strat_cfg.get("btc_leader_filter", True)):
            leader_regime_series = build_btc_daily_regime(
                bars_4h_by_sym[leader_sym],
                macro_ema_period=int(strat_cfg["macro_ema_period"]),
                fast_ema_period=int(strat_cfg.get("macro_fast_ema_period", 50)),
            )

        signals_by_sym_time: dict[tuple[str, int], IntradaySignal] = {}
        for sym in active_symbols:
            sigs = generate_intraday_signals(
                sym,
                bars_30m_by_sym[sym],
                bars_4h_by_sym[sym],
                cfg,
                eval_start_ms,
                leader_regime_series=leader_regime_series,
                funding_rows=funding_by_sym[sym],
            )
            for s in sigs:
                signals_by_sym_time[(sym, s.close_time)] = s

        hl_mids = fetch_hyperliquid_mids(active_symbols) if signals_by_sym_time else {}
        latest_funding_8h = {
            sym: funding_by_sym[sym][-1]["funding_rate"]
            for sym in active_symbols
            if funding_by_sym.get(sym)
        }
        latest_batch_ts = to_process[-1]

        for ts in to_process:
            had_active = bool(state["open_positions"] or state["pending_orders"])
            fp_before = _state_fingerprint(state)

            bar_alerts = process_30m_bar(
                ts,
                active_symbols,
                bars_30m_by_sym,
                bar_lookup,
                long_exit_dc_lookup,
                short_exit_dc_lookup,
                rvwap_by_sym,
                vol_ma_by_sym,
                funding_by_bar,
                signals_by_sym_time,
                state,
                trade_log_path,
                exec_cfg,
                strat_cfg,
                fee_profile,
                hl_mids=hl_mids if ts == latest_batch_ts else None,
                latest_funding_8h=latest_funding_8h if ts == latest_batch_ts else None,
            )

            fp_after = _state_fingerprint(state)
            has_active = bool(state["open_positions"] or state["pending_orders"])
            changed = (fp_after != fp_before) or had_active or has_active or bool(bar_alerts)

            if changed or state_needs_persist:
                state["last_processed_30m_close_ms"] = ts
                if not dry_run:
                    save_state(state_path, state)
                state_needs_persist = False

            for msg, photo_bytes in bar_alerts:
                if photo_bytes:
                    send_telegram_photo(photo_bytes, msg, dry_run=dry_run)
                else:
                    send_telegram(msg, dry_run=dry_run)
                sent_count += 1
                if not dry_run:
                    time.sleep(0.4)
    else:
        print(f"V5: No new closed 30m bar since {ms_to_iso(last_proc)}.")

    now_utc = datetime.now(timezone.utc)
    today_utc = now_utc.strftime("%Y-%m-%d")
    should_heartbeat = force_heartbeat or (
        now_utc.hour >= heartbeat_hour and state.get("last_heartbeat_date_utc", "") != today_utc
    )

    if should_heartbeat:
        hb = build_heartbeat_message(
            latest_30m_ts,
            bars_4h_by_sym[leader_sym],
            bars_30m_by_sym,
            long_exit_dc_lookup,
            short_exit_dc_lookup,
            state,
            cfg,
            fetch_warnings=fetch_warnings,
        )
        send_telegram(hb, dry_run=dry_run)
        sent_count += 1
        if not dry_run:
            state["last_processed_30m_close_ms"] = latest_30m_ts
            state["last_heartbeat_date_utc"] = today_utc
            save_state(state_path, state)

    if not dry_run:
        print(f"V5 Scanner complete. Alerts sent: {sent_count}")
    else:
        print(f"V5 Dry-run complete (state NOT written). Alerts previewed: {sent_count}")


def main() -> None:
    parser = argparse.ArgumentParser(description="V5 Frozen 30m/4H $10 Perp Live Scanner & Paper Trader")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print alerts locally without sending Telegram or modifying state.",
    )
    parser.add_argument(
        "--force-heartbeat",
        action="store_true",
        help="Always emit the daily V5 30m/4H brief.",
    )
    parser.add_argument(
        "--cash-adjust",
        type=float,
        default=0.0,
        help="Withdrawal-safe deposit (+USD) or withdrawal (-USD) adjustment.",
    )
    parser.add_argument(
        "--cash-note",
        type=str,
        default="",
        help="Optional label for deposit/withdrawal log.",
    )
    args = parser.parse_args()

    try:
        run_scanner(
            dry_run=args.dry_run,
            force_heartbeat=args.force_heartbeat,
            cash_adjust_usd=args.cash_adjust,
            cash_note=args.cash_note,
        )
    except Exception as exc:
        safe_err = redact_secrets(str(exc))
        if not args.dry_run:
            try:
                now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
                err_msg = "\n".join(
                    [
                        "<b>V5 SCANNER ERROR</b>",
                        f"<i>{fmt_myt(now_ms)}</i>",
                        "",
                        f"<code>{html.escape(safe_err[:800])}</code>",
                    ]
                )
                send_telegram(err_msg, dry_run=False)
            except Exception:
                pass
        raise RuntimeError(safe_err) from None


if __name__ == "__main__":
    main()
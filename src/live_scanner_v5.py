import argparse
import html
import json
import os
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
    from src.hl_executor import (
        AccountSnapshot,
        AgentHealth,
        HyperliquidExecutor,
        sym_to_coin,
    )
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
    try:
        from hl_executor import (
            AccountSnapshot,
            AgentHealth,
            HyperliquidExecutor,
            sym_to_coin,
        )
    except ImportError:
        AccountSnapshot = Any  # type: ignore[misc, assignment]
        AgentHealth = Any  # type: ignore[misc, assignment]
        HyperliquidExecutor = None  # type: ignore[misc, assignment]

        def sym_to_coin(symbol: str) -> str:
            s = symbol.strip().upper()
            return s[:-4] if s.endswith("USDT") else s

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
    "EXCHANGE_SL_OR_MANUAL": "Exchange Stop / Manual Exit",
}


def _state_fingerprint(state: dict[str, Any]) -> str:
    """Serializes state excluding last_processed_30m_close_ms to avoid empty idle Git commits."""
    snap = {k: v for k, v in state.items() if k != "last_processed_30m_close_ms"}
    return json.dumps(snap, sort_keys=True)


def _resolve_state_paths(live_cfg: dict[str, Any], mode: str) -> tuple[Path, Path]:
    """Keeps PAPER, TESTNET, and LIVE ledgers strictly separated."""
    m = mode.upper()
    if m == "LIVE":
        return (
            ROOT_DIR / live_cfg.get("live_state_file", "state/live_state_v5.json"),
            ROOT_DIR / live_cfg.get("live_trade_log_file", "state/live_trades_v5.csv"),
        )
    if m == "TESTNET":
        return (
            ROOT_DIR / live_cfg.get("testnet_state_file", "state/testnet_state_v5.json"),
            ROOT_DIR / live_cfg.get("testnet_trade_log_file", "state/testnet_trades_v5.csv"),
        )
    return (
        ROOT_DIR / live_cfg.get("state_file", "state/paper_state_v5.json"),
        ROOT_DIR / live_cfg.get("trade_log_file", "state/paper_trades_v5.csv"),
    )


def _write_github_summary(lines: list[str]) -> None:
    """Appends a clean HFE status table to GitHub Actions Job Summary when running in CI."""
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return
    try:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except Exception:
        pass


def _write_run_summary_card(
    mode: str,
    action: str,
    equity: float,
    avail: float,
    margin_used: float,
    nav_ret_pct: float,
    dd_pct: float,
    open_count: int,
    pending_count: int,
    alerts_sent: int,
    agent_status: str = "Paper Simulator",
) -> None:
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    _write_github_summary(
        [
            f"## V5 30m Control Panel — `{mode}` ({action})",
            "",
            "| Metric | Value |",
            "| :--- | :--- |",
            f"| **Timestamp** | `{now_str}` |",
            f"| **Execution Mode** | `{mode}` |",
            f"| **API Agent** | {agent_status} |",
            f"| **Equity / Available** | `${equity:,.2f}` / `${avail:,.2f}` |",
            f"| **Locked Margin** | `${margin_used:,.2f}` |",
            f"| **NAV Return / Max DD** | `{nav_ret_pct:+.2f}%` / `{dd_pct:.2f}%` |",
            f"| **Positions / Pending** | `{open_count}` open · `{pending_count}` pending |",
            f"| **Telegram Alerts** | `{alerts_sent}` |",
            "",
        ]
    )


def _calc_alo_safe_limit(side: str, entry_ref: float, hl_mid: float | None, discount: float) -> float:
    """Ensures Post-Only (Alo) limits sit strictly on the maker side of Hyperliquid mid without chasing."""
    if hl_mid is not None and hl_mid > 0:
        if side == "LONG":
            return min(entry_ref, hl_mid) * (1.0 - discount)
        return max(entry_ref, hl_mid) * (1.0 + discount)
    return entry_ref * (1.0 - discount) if side == "LONG" else entry_ref * (1.0 + discount)


def _calc_ioc_cap_price(side: str, entry_ref: float, hl_mid: float | None, max_slip: float) -> float:
    """Computes the worst acceptable Taker IOC fill price bounded by max_slip from live Hyperliquid mid."""
    ref = hl_mid if (hl_mid is not None and hl_mid > 0) else entry_ref
    return ref * (1.0 + max_slip) if side == "LONG" else ref * (1.0 - max_slip)


def _sync_live_cash_from_snap(
    state: dict[str, Any],
    snap: AccountSnapshot,
    latest_prices: dict[str, float],
) -> None:
    """Aligns cash_usd to live Hyperliquid equity minus tracked open positions so NAV reflects true exchange equity."""
    tracked_val = 0.0
    for sym, pos in state["open_positions"].items():
        px = latest_prices.get(sym, float(pos["entry_price"]))
        tracked_val += float(pos["margin_locked"]) + unrealized_pnl(pos, px)
    state["cash_usd"] = round(max(0.0, snap.equity_usd - tracked_val), 6)
    update_drawdown_stats(state, latest_prices)


def _build_doctor_telegram(mode: str, health: AgentHealth, snap: AccountSnapshot, acct: str) -> str:
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    badge = "OK" if health.ok else "ACTION REQUIRED"
    days_txt = f"{health.days_remaining:.1f}d left" if health.days_remaining is not None else "n/a"
    lines = [
        f"<b>V5 HYPERLIQUID DOCTOR</b>  |  <code>{html.escape(mode)}</code>  <code>{badge}</code>",
        f"<i>{fmt_myt(now_ms)}</i>",
        "",
        fmt_row("Wallet", f"<code>{acct[:8]}...{acct[-6:]}</code>  <i>({html.escape(snap.account_mode)})</i>", 9),
        fmt_row("API Agent", f"<b>{html.escape(health.agent_name or 'none')}</b>  <i>({days_txt})</i>", 9),
        fmt_row("Status", html.escape(health.message), 9),
        "",
        fmt_row("Equity", f"<b>${snap.equity_usd:,.2f}</b>  <i>(Available ${snap.available_usd:,.2f})</i>", 9),
        fmt_row("Margin", f"Locked ${snap.margin_used_usd:,.2f}  |  uPnL {fmt_usd_signed(snap.unrealized_pnl_usd)}", 9),
        fmt_row("Active", f"{len(snap.positions)} position(s)  |  {len(snap.open_orders)} open order(s)", 9),
    ]
    return "\n".join(lines)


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
    PAPER-mode simulation for a single strictly closed 30m bar using frozen V5 Run 002 ($10 2x Iso) rules.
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
                            f"<b>V5 CLOSED ({side})</b>  |  <b>{html.escape(sym)}</b>  <code>PAPER</code>  <code>{r_mult:+.2f}R</code>",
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
                            f"<b>V5 LIMIT CANCELED ({side})</b>  |  <b>{html.escape(sym)}</b>  <code>PAPER</code>",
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
                                        f"<b>V5 CLOSED ({side})</b>  |  <b>{html.escape(sym)}</b>  <code>PAPER</code>  <code>{r_mult:+.2f}R</code>",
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
                        dc_now = (
                            long_exit_dc_lookup.get(sym, {}).get(ts)
                            if side == "LONG"
                            else short_exit_dc_lookup.get(sym, {}).get(ts)
                        )
                        trail_lbl = "12H Low" if side == "LONG" else "12H High"
                        sl_sign = "-" if side == "LONG" else "+"

                        alerts.append(
                            (
                                "\n".join(
                                    [
                                        f"<b>V5 FILLED ({side})</b>  |  <b>{html.escape(sym)}</b>  <code>PAPER</code>",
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
                            f"<b>V5 LIMIT EXPIRED ({side})</b>  |  <b>{html.escape(sym)}</b>  <code>PAPER</code>",
                            f"<i>{fmt_myt(ts)}</i>",
                            "",
                            fmt_row("Limit Px", f"{fmt_price(float(pend['limit_price']))}  <i>(Unfilled after {limit_expiry_bars*30}m — canceled)</i>"),
                        ]
                    ),
                    None,
                )
            )
            del pending_orders[sym]

    # 3. Queue new V5 30m signals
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

            ioc_max_slip = float(exec_cfg.get("ioc_max_slippage_pct", 0.0015))
            if use_maker:
                action_lines = [
                    f"<b>ACTION PLAN</b>  <i>(Hyperliquid Maker, {max_leverage:.1f}x Iso)</i>",
                    fmt_row(order_lbl, f"<b>{fmt_price(limit_px)}</b>  <i>({disc_txt}, valid {limit_expiry_bars*30}m)</i>"),
                ]
                if hl_mids and sym in hl_mids:
                    hl_mid = hl_mids[sym]
                    hl_limit = _calc_alo_safe_limit(side, sig.entry_ref, hl_mid, limit_discount)
                    basis_pct = ((hl_mid - sig.entry_ref) / sig.entry_ref) * 100.0 if sig.entry_ref > 0 else 0.0
                    action_lines.append(
                        fmt_row("HL Live", f"Mid {fmt_price(hl_mid)} <i>({basis_pct:+.2f}%)</i>  |  Limit <b>{fmt_price(hl_limit)}</b>")
                    )
            else:
                ioc_lbl = "IOC Buy" if side == "LONG" else "IOC Sell"
                action_lines = [
                    f"<b>ACTION PLAN</b>  <i>(Hyperliquid IOC, {max_leverage:.1f}x Iso)</i>",
                    fmt_row(ioc_lbl, f"<b>{fmt_price(sig.entry_ref)}</b>  <i>(Next-open sim, {ioc_max_slip*100:.2f}% cap)</i>"),
                ]
                if hl_mids and sym in hl_mids:
                    hl_mid = hl_mids[sym]
                    hl_cap = _calc_ioc_cap_price(side, sig.entry_ref, hl_mid, ioc_max_slip)
                    basis_pct = ((hl_mid - sig.entry_ref) / sig.entry_ref) * 100.0 if sig.entry_ref > 0 else 0.0
                    action_lines.append(
                        fmt_row("HL Live", f"Mid {fmt_price(hl_mid)} <i>({basis_pct:+.2f}%)</i>  |  Cap <b>{fmt_price(hl_cap)}</b>")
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
                proof_lines.append(
                    fmt_row("Funding", f"{fr8*100:+.4f}% / 8h  <i>({fr8*109500.0:+.1f}% APR)</i>")
                )

            caption_html = "\n".join(
                [
                    f"<b>{header_title}</b>  |  <b>{html.escape(sym)}</b>  <code>PAPER</code>",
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
                        strategy_label=f"V5 30M PAPER · {max_leverage:.1f}x ISOLATED",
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


def process_30m_bar_live(
    ts: int,
    has_new_bar: bool,
    symbols: list[str],
    bars_30m_by_sym: dict[str, list[dict]],
    bar_lookup: dict[str, dict[int, dict]],
    long_exit_dc_lookup: dict[str, dict[int, float | None]],
    short_exit_dc_lookup: dict[str, dict[int, float | None]],
    rvwap_by_sym: dict[str, list[float | None]],
    vol_ma_by_sym: dict[str, list[float | None]],
    signals_by_sym_time: dict[tuple[str, int], IntradaySignal],
    state: dict[str, Any],
    trade_log_path: Path,
    exec_cfg: dict[str, Any],
    strat_cfg: dict[str, Any],
    fee_profile: dict[str, Any],
    executor: HyperliquidExecutor,
    snap: AccountSnapshot,
    health: AgentHealth,
    hl_mids: dict[str, float],
    latest_funding_8h: dict[str, float],
) -> tuple[list[tuple[str, bytes | None]], AccountSnapshot]:
    """
    LIVE / TESTNET reconciled execution loop using trade-only Hyperliquid API Wallet.
    Order: Reconcile closed/filled -> Auto-sync external transfers -> Self-heal SL -> Profit Lock -> 12H Trail -> New Signal.
    """
    alerts: list[tuple[str, bytes | None]] = []
    mode_tag = "LIVE HL" if executor.mode == "LIVE" else "TESTNET HL"

    max_leverage = max(1, int(round(float(exec_cfg.get("max_leverage", 2.0)))))
    min_order_usd = float(exec_cfg.get("min_order_usd", 10.0))
    risk_pct = float(exec_cfg.get("risk_per_trade_pct", 0.02))
    max_open_positions = int(exec_cfg.get("max_open_positions", 2))
    max_pos_eq_pct = float(exec_cfg.get("max_position_equity_pct", 0.65))
    use_maker = exec_cfg.get("primary_entry_mode", "market_open") == "maker_limit"
    ioc_max_slip = float(exec_cfg.get("ioc_max_slippage_pct", 0.0015))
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
    live_entry_mode = "HL_MAKER_LIMIT" if use_maker else "HL_TAKER_IOC"

    prune_expired_cooldowns(state, ts)
    open_positions = state["open_positions"]
    pending_orders = state["pending_orders"]
    sl_cooldown_until = state["sl_cooldown_until"]

    prices_at_ts = {
        sym: hl_mids.get(sym, bar_lookup[sym][ts]["close"])
        for sym in symbols
        if sym in bar_lookup and ts in bar_lookup[sym]
    }
    closed_any_this_run = False

    # 1. Reconcile tracked positions that closed on Hyperliquid between scans
    for sym in list(open_positions.keys()):
        coin = sym_to_coin(sym)
        if coin in snap.positions:
            real_pos = snap.positions[coin]
            pos = open_positions[sym]
            pos["remaining_qty"] = float(real_pos["abs_sz"])
            pos["margin_locked"] = float(real_pos["margin_used"])
            if float(real_pos["liq_px"]) > 0:
                pos["liq_price"] = float(real_pos["liq_px"])
            continue

        pos = open_positions[sym]
        side = str(pos.get("side", "LONG"))
        entry_px = float(pos["entry_price"])
        qty = float(pos["remaining_qty"])
        since_ms = int(pos.get("entry_time_ms", ts - 86_400_000))

        try:
            executor.cancel_open_orders(symbol=sym, open_orders=snap.open_orders)
        except Exception:
            pass

        fill_info = executor.get_recent_closed_fills(sym, since_ms)
        if fill_info is not None:
            exit_px = float(fill_info["exit_px"])
            gross_pnl = float(fill_info["gross_pnl"])
            close_fees = float(fill_info["fees"])
            exit_ts_ms = int(fill_info["exit_time_ms"])
        else:
            exit_px = float(pos["current_sl"])
            gross_pnl = (exit_px - entry_px) * qty if side == "LONG" else (entry_px - exit_px) * qty
            close_fees = (qty * exit_px) * taker_fee
            exit_ts_ms = ts

        tot_fees = float(pos.get("total_fees", 0.0)) + close_fees
        net_pnl = gross_pnl - tot_fees
        init_risk = float(pos.get("initial_risk_usd", 0.0))
        r_mult = net_pnl / init_risk if init_risk > 0 else 0.0
        exit_reason = "BE_STOP" if pos.get("be_armed") else "STOP_LOSS"
        if net_pnl < 0 and cooldown_ms > 0:
            sl_cooldown_until[sym] = ts + cooldown_ms

        trade_row = {
            "side": side,
            "symbol": sym,
            "playbook": pos.get("playbook", "V5_LIVE"),
            "entry_mode": pos.get("entry_mode", live_entry_mode),
            "entry_time": ms_to_iso(int(pos["entry_time_ms"])),
            "exit_time": ms_to_iso(exit_ts_ms),
            "entry_price": round(entry_px, 6),
            "stop_loss": round(float(pos["initial_sl"]), 6),
            "be_trigger_px": round(float(pos["be_trigger_px"]), 6),
            "exit_price": round(exit_px, 6),
            "notional_usd": round(float(pos["notional_usd"]), 2),
            "margin_usd": round(float(pos["initial_margin"]), 2),
            "exit_reason": exit_reason,
            "gross_pnl_usd": round(gross_pnl, 4),
            "fees_usd": round(tot_fees, 4),
            "funding_pnl_usd": 0.0,
            "net_pnl_usd": round(net_pnl, 4),
            "r_multiple": round(r_mult, 3),
            "confluence_score": int(pos.get("confluence_score", 0)),
            "level_price": round(float(pos.get("level_price", 0.0)), 6),
            "vol_ratio": round(float(pos.get("vol_ratio", 0.0)), 2),
            "atr_pct": round(float(pos.get("atr_pct", 0.0)), 2),
            "rolling_vwap": round(float(pos.get("rolling_vwap", 0.0)), 6),
        }
        del open_positions[sym]
        closed_any_this_run = True
        _sync_live_cash_from_snap(state, snap, prices_at_ts)
        record_closed_trade(state, trade_log_path, trade_row, prices_at_ts)
        nav_now = compute_nav(state, snap.equity_usd)
        tot_trd = int(state["stats"]["total_trades"])
        wr = (int(state["stats"]["wins"]) / tot_trd * 100.0) if tot_trd > 0 else 0.0
        reason_nice = EXIT_REASON_LABELS_V5.get(exit_reason, exit_reason)
        alerts.append(
            (
                "\n".join(
                    [
                        f"<b>V5 CLOSED ({side})</b>  |  <b>{html.escape(sym)}</b>  <code>{mode_tag}</code>  <code>{r_mult:+.2f}R</code>",
                        f"<i>{fmt_myt(exit_ts_ms)}  •  {html.escape(reason_nice)}</i>",
                        "",
                        fmt_row("Result", f"<b>{fmt_usd_signed(net_pnl)}</b>  <i>(Fees ${tot_fees:.3f})</i>"),
                        fmt_row("Price", f"{fmt_price(entry_px)} -> {fmt_price(exit_px)}"),
                        fmt_row("Equity", f"${snap.equity_usd:.2f}  <i>(NAV {(nav_now - 1.0)*100:+.2f}%  |  {tot_trd} closed  |  {wr:.1f}% WR)</i>"),
                    ]
                ),
                None,
            )
        )

    # 2. Reconcile tracked pending orders against real Hyperliquid positions & open orders
    for sym in list(pending_orders.keys()):
        coin = sym_to_coin(sym)
        pend = pending_orders[sym]
        side = str(pend["side"])
        stop_loss = float(pend["stop_loss"])

        if coin in snap.positions:
            real_pos = snap.positions[coin]
            fill_price = float(real_pos["entry_px"]) or float(pend["limit_price"])
            qty = float(real_pos["abs_sz"])
            notional = float(real_pos["position_value"]) or (qty * fill_price)
            margin_locked = float(real_pos["margin_used"]) or (notional / max_leverage)
            risk_per_unit = abs(fill_price - stop_loss)
            actual_risk_usd = qty * risk_per_unit
            be_trigger_px = (
                fill_price + be_trigger_r * risk_per_unit
                if side == "LONG"
                else fill_price - be_trigger_r * risk_per_unit
            )
            liq_px = float(real_pos["liq_px"]) or compute_liq_price(side, fill_price, float(max_leverage), 0.005)

            _, existing_stops = executor.find_orders_for_coin(snap.open_orders, sym)
            sl_status_note = "Native SL active"
            if not existing_stops:
                sl_res = executor.replace_stop_loss_zero_gap(sym, side, qty, stop_loss, [])
                if sl_res.get("ok"):
                    stop_loss = float(sl_res["new_stop_px"])
                    sl_status_note = "Auto-attached SL"
                else:
                    sl_status_note = f"SL WARNING: {sl_res.get('reason', 'check HL')}"

            open_positions[sym] = {
                "side": side,
                "playbook": pend["playbook"],
                "entry_mode": "HL_MAKER_LIMIT",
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
                "total_fees": notional * maker_fee,
                "total_funding": 0.0,
                "confluence_score": int(pend["confluence_score"]),
                "level_price": float(pend["level_price"]),
                "vol_ratio": float(pend["vol_ratio"]),
                "atr_pct": float(pend["atr_pct"]),
                "rolling_vwap": float(pend["rolling_vwap"]),
            }
            del pending_orders[sym]
            stop_dist_pct = (risk_per_unit / fill_price) if fill_price > 0 else 0.0
            sl_sign = "-" if side == "LONG" else "+"
            dc_now = (
                long_exit_dc_lookup.get(sym, {}).get(ts)
                if side == "LONG"
                else short_exit_dc_lookup.get(sym, {}).get(ts)
            )
            trail_lbl = "12H Low" if side == "LONG" else "12H High"
            alerts.append(
                (
                    "\n".join(
                        [
                            f"<b>V5 FILLED ({side})</b>  |  <b>{html.escape(sym)}</b>  <code>{mode_tag}</code>",
                            f"<i>{fmt_myt(ts)}  •  {max_leverage}x Isolated  •  {html.escape(sl_status_note)}</i>",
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
            continue

        entries, _ = executor.find_orders_for_coin(snap.open_orders, sym)
        if not entries:
            del pending_orders[sym]
            alerts.append(
                (
                    "\n".join(
                        [
                            f"<b>V5 ORDER CLEARED ({side})</b>  |  <b>{html.escape(sym)}</b>  <code>{mode_tag}</code>",
                            f"<i>{fmt_myt(ts)}</i>",
                            "",
                            fmt_row("Status", "No longer resting on Hyperliquid (canceled externally or expired)."),
                        ]
                    ),
                    None,
                )
            )
            continue

        if has_new_bar:
            pend["bars_waited"] = int(pend.get("bars_waited", 0)) + 1
            b = bar_lookup.get(sym, {}).get(ts)
            gapped = bool(
                b is not None
                and ((side == "LONG" and b["close"] <= stop_loss) or (side == "SHORT" and b["close"] >= stop_loss))
            )
            expired = int(pend["bars_waited"]) >= limit_expiry_bars
            if gapped or expired:
                try:
                    executor.cancel_open_orders(symbol=sym, open_orders=snap.open_orders)
                except Exception:
                    pass
                del pending_orders[sym]
                tag = "LIMIT CANCELED" if gapped else "LIMIT EXPIRED"
                why = (
                    f"Price crossed hard stop ({fmt_price(stop_loss)})"
                    if gapped
                    else f"Unfilled after {limit_expiry_bars*30}m — canceled on Hyperliquid"
                )
                alerts.append(
                    (
                        "\n".join(
                            [
                                f"<b>V5 {tag} ({side})</b>  |  <b>{html.escape(sym)}</b>  <code>{mode_tag}</code>",
                                f"<i>{fmt_myt(ts)}</i>",
                                "",
                                fmt_row("Limit Px", f"{fmt_price(float(pend['limit_price']))}  <i>({why})</i>"),
                            ]
                        ),
                        None,
                    )
                )

    # 3. Withdrawal-safe auto-sync when flat (detects direct Hyperliquid deposits/withdrawals)
    if not open_positions and not snap.positions and not closed_any_this_run:
        eq_diff = snap.equity_usd - float(state["cash_usd"])
        if abs(eq_diff) >= 0.25:
            actual_d, eq_a, nav_a = apply_cash_adjustment(
                state,
                eq_diff,
                prices_at_ts,
                note="auto_hl_balance_sync",
            )
            flow_lbl = "DEPOSIT" if actual_d >= 0 else "WITHDRAWAL"
            alerts.append(
                (
                    "\n".join(
                        [
                            f"<b>V5 {flow_lbl} AUTO-SYNCED</b>  |  <code>{mode_tag}</code>",
                            f"<i>{fmt_myt(ts)}</i>",
                            "",
                            fmt_row("Detected", f"<b>{fmt_usd_signed(actual_d)}</b>  <i>(Direct Hyperliquid transfer)</i>"),
                            fmt_row("Equity", f"${eq_a:.2f}  <i>(NAV {(nav_a - 1.0)*100:+.2f}%  |  {float(state['stats']['max_drawdown_pct']):.2f}% DD)</i>"),
                        ]
                    ),
                    None,
                )
            )
    else:
        _sync_live_cash_from_snap(state, snap, prices_at_ts)

    # 4. Manage active live positions (Self-Heal SL -> Profit Lock +1.5R -> 12H Donchian Trail)
    for sym in list(open_positions.keys()):
        coin = sym_to_coin(sym)
        if coin not in snap.positions:
            continue
        pos = open_positions[sym]
        real_pos = snap.positions[coin]
        side = str(pos["side"])
        b = bar_lookup.get(sym, {}).get(ts)
        live_px = hl_mids.get(sym, b["close"] if b else float(pos["entry_price"]))
        _, existing_stops = executor.find_orders_for_coin(snap.open_orders, sym)

        if not existing_stops and health.ok:
            heal = executor.replace_stop_loss_zero_gap(sym, side, float(real_pos["abs_sz"]), float(pos["current_sl"]), [])
            if heal.get("ok"):
                pos["current_sl"] = float(heal["new_stop_px"])
                alerts.append(
                    (
                        "\n".join(
                            [
                                f"<b>V5 SL AUTO-RESTORED ({side})</b>  |  <b>{html.escape(sym)}</b>  <code>{mode_tag}</code>",
                                f"<i>{fmt_myt(ts)}</i>",
                                "",
                                fmt_row("Stop Px", f"<b>{fmt_price(float(pos['current_sl']))}</b>  <i>(Missing exchange SL replaced)</i>"),
                            ]
                        ),
                        None,
                    )
                )
                snap = executor.get_account_snapshot()
                _, existing_stops = executor.find_orders_for_coin(snap.open_orders, sym)

        be_trig = float(pos["be_trigger_px"])
        bar_hit_be = bool(
            b is not None and ((b["high"] >= be_trig) if side == "LONG" else (b["low"] <= be_trig))
        )
        mid_hit_be = (live_px >= be_trig) if side == "LONG" else (live_px <= be_trig)
        if not pos.get("be_armed") and (bar_hit_be or mid_hit_be) and health.ok:
            entry_px = float(pos["entry_price"])
            lock_offset = profit_lock_r * float(pos["risk_per_unit"])
            pos_entry_fee = maker_fee if "MAKER" in str(pos.get("entry_mode", live_entry_mode)) else taker_fee
            if side == "LONG":
                lock_px = entry_px * (1.0 + pos_entry_fee + taker_fee + slippage) + lock_offset
            else:
                lock_px = entry_px * (1.0 - pos_entry_fee - taker_fee - slippage) - lock_offset

            res = executor.replace_stop_loss_zero_gap(
                sym,
                side,
                float(real_pos["abs_sz"]),
                lock_px,
                existing_stops,
            )
            if res.get("ok"):
                pos["current_sl"] = float(res["new_stop_px"])
                pos["be_armed"] = True
                dc_now = (
                    long_exit_dc_lookup.get(sym, {}).get(ts)
                    if side == "LONG"
                    else short_exit_dc_lookup.get(sym, {}).get(ts)
                )
                trail_txt = f"12H Low ({fmt_price(dc_now)})" if side == "LONG" else f"12H High ({fmt_price(dc_now)})"
                alerts.append(
                    (
                        "\n".join(
                            [
                                f"<b>V5 PROFIT LOCK (+{be_trigger_r:.1f}R)</b>  |  <b>{html.escape(sym)}</b>  <code>{mode_tag}</code>",
                                f"<i>{fmt_myt(ts)}  •  Zero-gap exchange SL updated</i>",
                                "",
                                fmt_row("New Stop", f"<b>{fmt_price(float(pos['current_sl']))}</b>  <i>(+{profit_lock_r:.1f}R locked)</i>"),
                                fmt_row("Runner", f"100% trailing {trail_txt}"),
                            ]
                        ),
                        None,
                    )
                )
                snap = executor.get_account_snapshot()

        if has_new_bar and b is not None and health.ok:
            if side == "LONG":
                dc_exit = long_exit_dc_lookup.get(sym, {}).get(ts)
                trail_hit = dc_exit is not None and b["close"] < dc_exit
            else:
                dc_exit = short_exit_dc_lookup.get(sym, {}).get(ts)
                trail_hit = dc_exit is not None and b["close"] > dc_exit

            if trail_hit:
                close_res = executor.market_close_position(sym)
                if close_res.get("ok"):
                    time.sleep(1.0)
                    snap = executor.get_account_snapshot()
                    fill_info = executor.get_recent_closed_fills(sym, int(pos["entry_time_ms"]))
                    entry_px = float(pos["entry_price"])
                    qty = float(real_pos["abs_sz"])
                    if fill_info is not None:
                        exit_px = float(fill_info["exit_px"])
                        gross_pnl = float(fill_info["gross_pnl"])
                        tot_fees = float(pos.get("total_fees", 0.0)) + float(fill_info["fees"])
                    else:
                        exit_px = float(close_res.get("avg_px") or b["close"])
                        gross_pnl = (exit_px - entry_px) * qty if side == "LONG" else (entry_px - exit_px) * qty
                        tot_fees = float(pos.get("total_fees", 0.0)) + (qty * exit_px) * taker_fee
                    net_pnl = gross_pnl - tot_fees
                    init_risk = float(pos["initial_risk_usd"])
                    r_mult = net_pnl / init_risk if init_risk > 0 else 0.0
                    exit_reason = "BE_ARMED_12H_TRAIL" if pos.get("be_armed") else "DONCHIAN_12H_TRAIL"

                    trade_row = {
                        "side": side,
                        "symbol": sym,
                        "playbook": pos["playbook"],
                        "entry_mode": pos.get("entry_mode", live_entry_mode),
                        "entry_time": ms_to_iso(int(pos["entry_time_ms"])),
                        "exit_time": ms_to_iso(ts),
                        "entry_price": round(entry_px, 6),
                        "stop_loss": round(float(pos["initial_sl"]), 6),
                        "be_trigger_px": round(float(pos["be_trigger_px"]), 6),
                        "exit_price": round(exit_px, 6),
                        "notional_usd": round(float(pos["notional_usd"]), 2),
                        "margin_usd": round(float(pos["initial_margin"]), 2),
                        "exit_reason": exit_reason,
                        "gross_pnl_usd": round(gross_pnl, 4),
                        "fees_usd": round(tot_fees, 4),
                        "funding_pnl_usd": 0.0,
                        "net_pnl_usd": round(net_pnl, 4),
                        "r_multiple": round(r_mult, 3),
                        "confluence_score": int(pos["confluence_score"]),
                        "level_price": round(float(pos["level_price"]), 6),
                        "vol_ratio": round(float(pos["vol_ratio"]), 2),
                        "atr_pct": round(float(pos["atr_pct"]), 2),
                        "rolling_vwap": round(float(pos["rolling_vwap"]), 6),
                    }
                    del open_positions[sym]
                    _sync_live_cash_from_snap(state, snap, prices_at_ts)
                    record_closed_trade(state, trade_log_path, trade_row, prices_at_ts)
                    nav_now = compute_nav(state, snap.equity_usd)
                    tot_trd = int(state["stats"]["total_trades"])
                    wr = (int(state["stats"]["wins"]) / tot_trd * 100.0) if tot_trd > 0 else 0.0
                    reason_nice = EXIT_REASON_LABELS_V5.get(exit_reason, exit_reason)
                    alerts.append(
                        (
                            "\n".join(
                                [
                                    f"<b>V5 CLOSED ({side})</b>  |  <b>{html.escape(sym)}</b>  <code>{mode_tag}</code>  <code>{r_mult:+.2f}R</code>",
                                    f"<i>{fmt_myt(ts)}  •  {html.escape(reason_nice)}</i>",
                                    "",
                                    fmt_row("Result", f"<b>{fmt_usd_signed(net_pnl)}</b>  <i>(Fees ${tot_fees:.3f})</i>"),
                                    fmt_row("Price", f"{fmt_price(entry_px)} -> {fmt_price(exit_px)}"),
                                    fmt_row("Equity", f"${snap.equity_usd:.2f}  <i>(NAV {(nav_now - 1.0)*100:+.2f}%  |  {tot_trd} closed  |  {wr:.1f}% WR)</i>"),
                                ]
                            ),
                            None,
                        )
                    )

    # 5. Execute fresh 30m signals on latest closed bar ONLY (never stale historical bars)
    if has_new_bar and health.ok:
        min_cash_needed = min_order_usd * ((1.0 / max_leverage) + entry_fee_rate)
        active_coins = set(snap.positions.keys()) | {sym_to_coin(s) for s in pending_orders}
        if len(active_coins) < max_open_positions and snap.available_usd >= min_cash_needed:
            new_signals: list[tuple[str, IntradaySignal]] = []
            for sym in symbols:
                sig = signals_by_sym_time.get((sym, ts))
                if sig is None:
                    continue
                coin = sym_to_coin(sym)
                if coin in active_coins or sym in open_positions or sym in pending_orders:
                    continue
                if ts < int(sl_cooldown_until.get(sym, 0)):
                    continue
                new_signals.append((sym, sig))

            new_signals.sort(key=lambda item: (-item[1].confluence_score, -item[1].vol_ratio, item[0]))
            for sym, sig in new_signals:
                if len(active_coins) >= max_open_positions or snap.available_usd < min_cash_needed:
                    break

                side = sig.side
                hl_mid = hl_mids.get(sym)
                ref_mid = hl_mid if (hl_mid is not None and hl_mid > 0) else sig.entry_ref

                if use_maker:
                    order_px = _calc_alo_safe_limit(side, sig.entry_ref, hl_mid, limit_discount)
                    sizing_ref_px = order_px
                else:
                    order_px = _calc_ioc_cap_price(side, sig.entry_ref, hl_mid, ioc_max_slip)
                    sizing_ref_px = ref_mid

                if (side == "LONG" and sizing_ref_px <= sig.stop_loss) or (
                    side == "SHORT" and sizing_ref_px >= sig.stop_loss
                ):
                    continue

                stop_dist_pct = abs(sizing_ref_px - sig.stop_loss) / sizing_ref_px
                if stop_dist_pct <= 0.003:
                    continue

                risk_usd = snap.equity_usd * risk_pct
                target_notional = max(risk_usd / stop_dist_pct, min_order_usd)
                max_notional_eq = snap.equity_usd * max_pos_eq_pct * max_leverage
                max_affordable = snap.available_usd * max_leverage * 0.992
                max_notional = min(max_notional_eq, max_affordable)
                if max_notional < min_order_usd:
                    continue

                if use_maker:
                    order_res = executor.place_maker_entry_with_stop(
                        symbol=sym,
                        side=side,
                        limit_px=order_px,
                        stop_loss_px=sig.stop_loss,
                        target_notional=target_notional,
                        max_notional=max_notional,
                        leverage=max_leverage,
                        min_order_usd=min_order_usd,
                    )
                else:
                    order_res = executor.place_ioc_entry_with_stop(
                        symbol=sym,
                        side=side,
                        cap_px=order_px,
                        stop_loss_px=sig.stop_loss,
                        target_notional=target_notional,
                        max_notional=max_notional,
                        leverage=max_leverage,
                        min_order_usd=min_order_usd,
                    )

                exec_px = float(order_res.get("entry_px", order_px))
                exec_sl = float(order_res.get("stop_px", sig.stop_loss))
                exec_notional = float(order_res.get("notional", 0.0))
                slip_line: str | None = None

                if order_res.get("ok") and not use_maker and order_res.get("status") == "filled":
                    time.sleep(0.5)
                    snap = executor.get_account_snapshot()
                    coin = sym_to_coin(sym)
                    real_pos = snap.positions.get(coin)
                    if real_pos is not None:
                        exec_px = float(real_pos["entry_px"]) or exec_px
                        qty = float(real_pos["abs_sz"])
                        exec_notional = float(real_pos["position_value"]) or (qty * exec_px)
                        margin_locked = float(real_pos["margin_used"]) or (exec_notional / max_leverage)
                        liq_px = float(real_pos["liq_px"]) or compute_liq_price(
                            side, exec_px, float(max_leverage), 0.005
                        )
                    else:
                        qty = float(order_res.get("sz", 0.0))
                        margin_locked = exec_notional / max_leverage
                        liq_px = compute_liq_price(side, exec_px, float(max_leverage), 0.005)

                    # Verify native SL is attached and matches filled qty (handles any partial-fill edge case)
                    _, existing_stops = executor.find_orders_for_coin(snap.open_orders, sym)
                    sl_note = "SL attached"
                    need_sl_sync = (not existing_stops) or (
                        abs(float(order_res.get("requested_sz", qty)) - qty) > 1e-9
                    )
                    if need_sl_sync and qty > 0:
                        sl_res = executor.replace_stop_loss_zero_gap(sym, side, qty, exec_sl, existing_stops)
                        if sl_res.get("ok"):
                            exec_sl = float(sl_res["new_stop_px"])
                            sl_note = "SL verified"
                            snap = executor.get_account_snapshot()
                        else:
                            sl_note = f"SL WARN: {sl_res.get('reason', 'check HL')[:40]}"

                    risk_per_unit = abs(exec_px - exec_sl)
                    actual_risk_usd = qty * risk_per_unit
                    lock_trig_est = (
                        exec_px + be_trigger_r * risk_per_unit
                        if side == "LONG"
                        else exec_px - be_trigger_r * risk_per_unit
                    )
                    dir_sign = 1.0 if side == "LONG" else -1.0
                    slip_mid_bps = dir_sign * ((exec_px - ref_mid) / ref_mid) * 10000.0 if ref_mid > 0 else 0.0
                    slip_cls_bps = (
                        dir_sign * ((exec_px - sig.entry_ref) / sig.entry_ref) * 10000.0
                        if sig.entry_ref > 0
                        else 0.0
                    )

                    open_positions[sym] = {
                        "side": side,
                        "playbook": sig.playbook,
                        "entry_mode": "HL_TAKER_IOC",
                        "entry_time_ms": ts,
                        "entry_price": exec_px,
                        "initial_qty": qty,
                        "remaining_qty": qty,
                        "notional_usd": exec_notional,
                        "initial_margin": margin_locked,
                        "margin_locked": margin_locked,
                        "risk_per_unit": risk_per_unit,
                        "initial_risk_usd": actual_risk_usd,
                        "initial_sl": exec_sl,
                        "current_sl": exec_sl,
                        "liq_price": liq_px,
                        "be_trigger_px": lock_trig_est,
                        "be_armed": False,
                        "realized_gross": 0.0,
                        "total_fees": exec_notional * taker_fee,
                        "total_funding": 0.0,
                        "confluence_score": sig.confluence_score,
                        "level_price": sig.breakout_level,
                        "vol_ratio": sig.vol_ratio,
                        "atr_pct": round(sig.atr_pct * 100.0, 2),
                        "rolling_vwap": sig.rolling_vwap,
                        "signal_close_px": sig.entry_ref,
                        "submission_mid_px": ref_mid,
                        "slip_vs_mid_bps": round(slip_mid_bps, 2),
                        "slip_vs_close_bps": round(slip_cls_bps, 2),
                    }
                    active_coins.add(coin)
                    order_status_line = fmt_row(
                        "HL Order",
                        f"<b>FILLED (IOC)</b>  |  ${exec_notional:.2f} ({qty} {coin})  <i>({html.escape(sl_note)})</i>",
                    )
                    slip_line = fmt_row(
                        "Slippage",
                        f"{slip_mid_bps:+.1f} bps vs Mid  |  {slip_cls_bps:+.1f} bps vs 30m Close",
                    )
                elif order_res.get("ok"):
                    lock_trig_est = (
                        exec_px + be_trigger_r * abs(exec_px - exec_sl)
                        if side == "LONG"
                        else exec_px - be_trigger_r * abs(exec_sl - exec_px)
                    )
                    status_lbl = str(order_res.get("status", "resting")).upper()
                    pending_orders[sym] = {
                        "side": side,
                        "playbook": sig.playbook,
                        "signal_time_ms": ts,
                        "entry_ref": sig.entry_ref,
                        "limit_price": exec_px,
                        "stop_loss": exec_sl,
                        "oid": order_res.get("oid"),
                        "cloid": order_res.get("cloid"),
                        "confluence_score": sig.confluence_score,
                        "level_price": sig.breakout_level,
                        "vol_ratio": sig.vol_ratio,
                        "atr_pct": round(sig.atr_pct * 100.0, 2),
                        "rolling_vwap": sig.rolling_vwap,
                        "bars_waited": 0,
                    }
                    active_coins.add(sym_to_coin(sym))
                    order_status_line = fmt_row(
                        "HL Order",
                        f"<b>{status_lbl}</b>  |  ${exec_notional:.2f} ({order_res.get('sz')} {sym_to_coin(sym)})  <i>(SL attached)</i>",
                    )
                    snap = executor.get_account_snapshot()
                else:
                    lock_trig_est = (
                        exec_px + be_trigger_r * abs(exec_px - exec_sl)
                        if side == "LONG"
                        else exec_px - be_trigger_r * abs(exec_sl - exec_px)
                    )
                    order_status_line = fmt_row(
                        "HL Order",
                        f"<b>SKIPPED</b>  <i>({html.escape(str(order_res.get('reason', 'rejected'))[:90])})</i>",
                    )

                stop_dist_actual = abs(exec_px - exec_sl) / exec_px if exec_px > 0 else stop_dist_pct

                if side == "LONG":
                    dc_now = long_exit_dc_lookup.get(sym, {}).get(ts)
                    header_title = "V5 LONG BREAKOUT"
                    order_lbl = "Limit Buy" if use_maker else "Fill Buy"
                    sl_txt = f"-{stop_dist_actual*100:.2f}%, {atr_mult:.1f}x ATR"
                    trail_txt = f"30m close &lt; 12H Low ({fmt_price(dc_now)})"
                    lvl_lbl = "24H High"
                    vwap_dir = "Rising"
                else:
                    dc_now = short_exit_dc_lookup.get(sym, {}).get(ts)
                    header_title = "V5 SHORT BREAKDOWN"
                    order_lbl = "Limit Sell" if use_maker else "Fill Sell"
                    sl_txt = f"+{stop_dist_actual*100:.2f}%, {atr_mult:.1f}x ATR"
                    trail_txt = f"30m close &gt; 12H High ({fmt_price(dc_now)})"
                    lvl_lbl = "24H Low"
                    vwap_dir = "Falling"

                exec_style_lbl = "Maker" if use_maker else "IOC"
                px_note = (
                    f"Post-Only Alo, valid {limit_expiry_bars*30}m"
                    if use_maker
                    else f"Cap {fmt_price(order_px)}, {ioc_max_slip*100:.2f}% guard"
                )
                action_lines = [
                    f"<b>ACTION PLAN</b>  <i>(Auto {mode_tag} {exec_style_lbl}, {max_leverage}x Iso)</i>",
                    order_status_line,
                    fmt_row(order_lbl, f"<b>{fmt_price(exec_px)}</b>  <i>({px_note})</i>"),
                ]
                if slip_line is not None:
                    action_lines.append(slip_line)
                action_lines.extend(
                    [
                        fmt_row("Hard Stop", f"{fmt_price(exec_sl)}  <i>({sl_txt})</i>"),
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
                if sym in latest_funding_8h:
                    fr8 = latest_funding_8h[sym]
                    proof_lines.append(
                        fmt_row("Funding", f"{fr8*100:+.4f}% / 8h  <i>({fr8*109500.0:+.1f}% APR)</i>")
                    )

                caption_html = "\n".join(
                    [
                        f"<b>{header_title}</b>  |  <b>{html.escape(sym)}</b>  <code>{mode_tag}</code>",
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
                            entry_limit=exec_px,
                            stop_loss=exec_sl,
                            tp1_price=lock_trig_est,
                            breakout_level=sig.breakout_level,
                            vp_edge_price=None,
                            vp_edge_label="",
                            confluence_score=sig.confluence_score,
                            signal_close_ms=ts,
                            strategy_label=f"V5 30M {mode_tag} {exec_style_lbl.upper()} · {max_leverage}x ISOLATED",
                            be_trigger_r=be_trigger_r,
                            timeframe_label="30M",
                            dc_label_prefix="24H",
                            vwap_label="24H Rolling VWAP",
                            tp_label="LOCK",
                        )
                    except Exception:
                        chart_png = None

                alerts.append((caption_html, chart_png))

    _sync_live_cash_from_snap(state, snap, prices_at_ts)
    return alerts, snap


def build_heartbeat_message(
    latest_ts: int,
    btc_4h_bars: list[dict],
    bars_30m_by_sym: dict[str, list[dict]],
    long_exit_dc_lookup: dict[str, dict[int, float | None]],
    short_exit_dc_lookup: dict[str, dict[int, float | None]],
    state: dict[str, Any],
    cfg: dict[str, Any],
    mode: str = "PAPER",
    live_snap: AccountSnapshot | None = None,
    agent_health: AgentHealth | None = None,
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
    if live_snap is not None:
        eq = live_snap.equity_usd
        free_cash = live_snap.available_usd
        margin_used = live_snap.margin_used_usd
        slot_count = len(live_snap.positions)
        acct_title = "LIVE HL ACCOUNT" if mode == "LIVE" else "TESTNET HL ACCOUNT"
        mode_badge = "LIVE HL" if mode == "LIVE" else "TESTNET"
    else:
        eq = compute_equity(state, latest_prices)
        free_cash = float(state["cash_usd"])
        margin_used = sum(float(p["margin_locked"]) for p in state["open_positions"].values())
        slot_count = len(state["open_positions"])
        acct_title = "PAPER $10 LAB"
        mode_badge = "PAPER"

    nav = compute_nav(state, eq)
    nav_ret_pct = (nav - 1.0) * 100.0
    net_dep = float(state.get("net_deposits_usd", state["initial_capital_usd"]))
    min_margin_req = min_order_usd / max_lev

    if free_cash < min_margin_req and slot_count == 0:
        status_note = f"Paused: available (${free_cash:.2f}) below ${min_margin_req:.2f} margin min for ${min_order_usd:.0f} order."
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
        f"<b>V5 30M PERP BRIEF</b>  |  <code>{mode_badge}</code>  <code>{regime_badge}</code>",
        f"<i>{fmt_myt(latest_ts)}</i>",
        "",
        "<b>BTC 4H MACRO GATE</b>",
        fmt_row("Close", f"<b>{fmt_price(btc_close)}</b>", 8),
        fmt_row("50 EMA", f"{fmt_price(btc_ema50)}  <i>{d50}</i>", 8),
        fmt_row("200 EMA", f"{fmt_price(btc_ema200)}  <i>{d200}</i>", 8),
        f"<i>{status_note}</i>",
        "",
        f"<b>{acct_title}</b>  <i>(Hyperliquid {'Maker' if exec_cfg.get('primary_entry_mode', 'market_open') == 'maker_limit' else 'IOC'}, {max_lev:.1f}x Iso)</i>",
        fmt_row("Equity", f"<b>${eq:.2f}</b>  <i>(NAV {nav_ret_pct:+.2f}%  |  Net Dep ${net_dep:.2f})</i>", 8),
        fmt_row("Margin", f"Avail ${free_cash:.2f}  |  Locked ${margin_used:.2f}  |  Slots {slot_count}/{max_pos}", 8),
        fmt_row("Record", f"{tot_trd} ({l_trd}L/{s_trd}S)  |  {wr:.1f}% WR  |  Fund {fmt_usd_signed(fund_tot)}  |  {float(st['max_drawdown_pct']):.2f}% DD", 8),
    ]

    if agent_health is not None:
        days_rem = agent_health.days_remaining
        if not agent_health.ok:
            lines.append(fmt_row("Agent", f"<b>WARNING:</b> {html.escape(agent_health.message)}", 8))
        elif days_rem is not None and days_rem <= 14.0:
            lines.append(fmt_row("Agent", f"<b>EXPIRING SOON:</b> {days_rem:.1f} days left — renew at app.hyperliquid.xyz/API", 8))
        else:
            d_str = f"{days_rem:.0f}d left" if days_rem is not None else "active"
            lines.append(fmt_row("Agent", f"{html.escape(agent_health.agent_name)}  <i>({d_str})</i>", 8))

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

    if live_snap is not None:
        tracked_coins = {sym_to_coin(s) for s in state["open_positions"]}
        external = {c: p for c, p in live_snap.positions.items() if c not in tracked_coins}
        if external:
            lines.append("")
            lines.append("<b>EXTERNAL POSITIONS (UNMANAGED)</b>")
            for coin, p in external.items():
                lines.append(
                    fmt_row(
                        coin,
                        f"<code>{p['side'][0]}</code> ${p['position_value']:.2f} @ {fmt_price(p['entry_px'])}  |  uPnL {fmt_usd_signed(p['unrealized_pnl'])}",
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
                long_radar.append((((px - dc_h) / dc_h) * 100.0, sym, px, dc_h))
        long_radar.sort(reverse=True)
        if long_radar:
            lines.append("")
            lines.append("<b>LONG RADAR (24H HIGH)</b>")
            for dist_pct, sym, px, dc_h in long_radar[: (3 if regime_badge == "BULL" else 2)]:
                lines.append(fmt_row(sym, f"{dist_pct:+.2f}%  <i>({fmt_price(px)} vs {fmt_price(dc_h)})</i>", 8))

    if regime_badge in ("BEAR", "NEUTRAL"):
        short_radar: list[tuple[float, str, float, float]] = []
        for sym in symbols:
            b30 = bars_30m_by_sym[sym]
            dc_list = compute_donchian_low(b30, entry_dc_bars)
            dc_l = dc_list[-1] if dc_list else None
            if dc_l and dc_l > 0:
                px = b30[-1]["close"]
                short_radar.append((((dc_l - px) / dc_l) * 100.0, sym, px, dc_l))
        short_radar.sort(reverse=True)
        if short_radar:
            lines.append("")
            lines.append("<b>SHORT RADAR (24H LOW)</b>")
            for dist_pct, sym, px, dc_l in short_radar[: (3 if regime_badge == "BEAR" else 2)]:
                lines.append(fmt_row(sym, f"{dist_pct:+.2f}%  <i>({fmt_price(px)} vs {fmt_price(dc_l)})</i>", 8))

    if fetch_warnings:
        lines.append("")
        lines.append("<b>DATA WARNINGS</b>")
        for w in fetch_warnings[:5]:
            lines.append(f"• {html.escape(w)}")

    return "\n".join(lines)


def _handle_control_action(
    action: str,
    mode: str,
    confirm_emergency: str,
    dry_run: bool,
    state_path: Path,
) -> bool:
    """Handles Control Panel maintenance/safety actions (doctor, cancel_entries, emergency_flatten_all)."""
    if action in ("scan", "status_brief"):
        return False

    acct = os.environ.get("HYPERLIQUID_ACCOUNT_ADDRESS", "").strip()
    key = os.environ.get("HYPERLIQUID_API_PRIVATE_KEY", "").strip()
    if HyperliquidExecutor is None:
        raise RuntimeError("hyperliquid-python-sdk is not installed.")

    ex_mode = "LIVE" if mode == "PAPER" and action == "doctor" else mode
    ex = HyperliquidExecutor(mode=ex_mode, account_address=acct, api_private_key=key)
    health = ex.verify_agent_health()
    snap = ex.get_account_snapshot()

    if action == "doctor":
        msg = _build_doctor_telegram(ex_mode, health, snap, acct)
        send_telegram(msg, dry_run=dry_run)
        _write_run_summary_card(
            mode=ex_mode,
            action="doctor",
            equity=snap.equity_usd,
            avail=snap.available_usd,
            margin_used=snap.margin_used_usd,
            nav_ret_pct=0.0,
            dd_pct=0.0,
            open_count=len(snap.positions),
            pending_count=len(snap.open_orders),
            alerts_sent=1,
            agent_status=health.message,
        )
        print(f"V5 Doctor complete ({ex_mode}): {health.message} | Equity ${snap.equity_usd:.2f}")
        return True

    if mode == "PAPER":
        raise RuntimeError(f"Action '{action}' requires HL_EXECUTION_MODE=LIVE or TESTNET (currently PAPER).")

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

    if action == "cancel_entries":
        canceled = 0 if dry_run else ex.cancel_entry_orders_only(open_orders=snap.open_orders)
        msg = "\n".join(
            [
                f"<b>V5 ENTRY ORDERS CANCELED</b>  |  <code>{mode}</code>",
                f"<i>{fmt_myt(now_ms)}</i>",
                "",
                fmt_row("Canceled", f"<b>{canceled}</b> resting entry limit(s)  <i>(Active Stop-Losses untouched)</i>"),
                fmt_row("Positions", f"{len(snap.positions)} open position(s) still protected"),
            ]
        )
        send_telegram(msg, dry_run=dry_run)
        return True

    if action == "emergency_flatten_all":
        if confirm_emergency.strip().upper() != "CLOSE":
            raise RuntimeError(
                "SAFETY BLOCK: emergency_flatten_all aborted. Type 'CLOSE' in confirm_emergency to execute."
            )
        res = (
            {"canceled_orders": len(snap.open_orders), "closed_positions": []}
            if dry_run
            else ex.emergency_flatten_all(close_positions=True)
        )
        if not dry_run and state_path.exists():
            st = load_state(state_path, snap.equity_usd)
            st["open_positions"] = {}
            st["pending_orders"] = {}
            new_snap = ex.get_account_snapshot()
            st["cash_usd"] = round(new_snap.equity_usd, 6)
            save_state(state_path, st)
        closed_n = len(res["closed_positions"])
        msg = "\n".join(
            [
                f"<b>V5 EMERGENCY KILL-SWITCH EXECUTED</b>  |  <code>{mode}</code>",
                f"<i>{fmt_myt(now_ms)}</i>",
                "",
                fmt_row("Canceled", f"<b>{res['canceled_orders']}</b> open order(s)"),
                fmt_row("Closed", f"<b>{closed_n}</b> open position(s) flattened at market"),
                fmt_row("Next", "Set HL_EXECUTION_MODE variable to PAPER if you want auto-trading paused."),
            ]
        )
        send_telegram(msg, dry_run=dry_run)
        return True

    raise ValueError(f"Unknown action: {action}")


def run_scanner(
    dry_run: bool = False,
    force_heartbeat: bool = False,
    cash_adjust_usd: float = 0.0,
    cash_note: str = "",
    mode: str | None = None,
    action: str = "scan",
    confirm_emergency: str = "",
) -> None:
    load_dotenv_if_present(ROOT_DIR / ".env")

    active_mode = (mode or os.environ.get("HL_EXECUTION_MODE", "PAPER")).strip().upper()
    if active_mode not in ("PAPER", "TESTNET", "LIVE"):
        raise ValueError(f"Invalid HL_EXECUTION_MODE: {active_mode}")

    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    data_cfg = cfg["data"]
    exec_cfg = cfg["execution_sim"]
    strat_cfg = cfg["strategy"]
    live_cfg = cfg.get("live_scanner", {})

    state_path, trade_log_path = _resolve_state_paths(live_cfg, active_mode)

    if _handle_control_action(action, active_mode, confirm_emergency, dry_run, state_path):
        return

    if action == "status_brief":
        force_heartbeat = True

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

    initial_cap = float(exec_cfg["initial_capital_usd"])
    exit_dc_bars = int(exec_cfg.get("exit_donchian_bars", 24))
    rvwap_bars = int(strat_cfg.get("rolling_vwap_bars", 48))
    vol_ma_period = int(strat_cfg.get("vol_ma_period", 20))
    primary_key = exec_cfg.get("primary_fee_profile", "hyperliquid_tier0_perp")
    fee_profile = exec_cfg["exchange_fee_profiles"][primary_key]
    leader_sym = strat_cfg.get("leader_symbol", "BTCUSDT")

    # Initialize Hyperliquid executor if running LIVE or TESTNET
    executor: HyperliquidExecutor | None = None
    live_snap: AccountSnapshot | None = None
    agent_health: AgentHealth | None = None

    if active_mode in ("LIVE", "TESTNET"):
        if HyperliquidExecutor is None:
            raise RuntimeError("hyperliquid-python-sdk is not installed.")
        acct = os.environ.get("HYPERLIQUID_ACCOUNT_ADDRESS", "").strip()
        key = os.environ.get("HYPERLIQUID_API_PRIVATE_KEY", "").strip()
        executor = HyperliquidExecutor(mode=active_mode, account_address=acct, api_private_key=key)
        agent_health = executor.verify_agent_health()
        live_snap = executor.get_account_snapshot()
        if not state_path.exists() and live_snap.equity_usd > 0:
            initial_cap = round(live_snap.equity_usd, 4)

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

    state = load_state(state_path, initial_cap, f"{strategy_tag}_{active_mode}")
    last_proc = int(state.get("last_processed_30m_close_ms", 0))
    state_needs_persist = (last_proc == 0)
    sent_count = 0

    if agent_health is not None and not agent_health.ok:
        halt_msg = "\n".join(
            [
                f"<b>V5 SAFETY HALT</b>  |  <code>{active_mode}</code>",
                f"<i>{fmt_myt(now_ms)}</i>",
                "",
                fmt_row("Reason", html.escape(agent_health.message)),
                fmt_row("Action", "New orders blocked until API wallet is fixed at app.hyperliquid.xyz/API."),
            ]
        )
        send_telegram(halt_msg, dry_run=dry_run)
        sent_count += 1

    # Manual deposit/withdrawal adjustment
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
                f"<b>V5 {flow_lbl} RECORDED</b>  |  <code>{active_mode}</code>  <code>NAV SAFE</code>",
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
    latest_funding_8h = {
        sym: funding_by_sym[sym][-1]["funding_rate"]
        for sym in active_symbols
        if funding_by_sym.get(sym)
    }

    if active_mode in ("LIVE", "TESTNET") and executor is not None and live_snap is not None and agent_health is not None:
        has_new_bar = (last_proc == 0) or (latest_30m_ts > last_proc)
        signals_by_sym_time: dict[tuple[str, int], IntradaySignal] = {}
        if has_new_bar:
            leader_regime_series = (
                build_btc_daily_regime(
                    bars_4h_by_sym[leader_sym],
                    macro_ema_period=int(strat_cfg["macro_ema_period"]),
                    fast_ema_period=int(strat_cfg.get("macro_fast_ema_period", 50)),
                )
                if bool(strat_cfg.get("btc_leader_filter", True))
                else None
            )
            for sym in active_symbols:
                sigs = generate_intraday_signals(
                    sym,
                    bars_30m_by_sym[sym],
                    bars_4h_by_sym[sym],
                    cfg,
                    latest_30m_ts,
                    leader_regime_series=leader_regime_series,
                    funding_rows=funding_by_sym[sym],
                )
                for s in sigs:
                    signals_by_sym_time[(sym, s.close_time)] = s

        raw_mids = executor.get_all_mids()
        hl_mids = {sym: raw_mids[sym_to_coin(sym)] for sym in active_symbols if sym_to_coin(sym) in raw_mids}

        had_active = bool(state["open_positions"] or state["pending_orders"])
        fp_before = _state_fingerprint(state)

        if dry_run:
            # Dry-run in LIVE mode: never submit orders; preview read-only reconciliation status
            bar_alerts: list[tuple[str, bytes | None]] = []
            print(
                f"V5 {active_mode} Dry-run: live equity=${live_snap.equity_usd:.2f}, "
                f"avail=${live_snap.available_usd:.2f}, new_signals={len(signals_by_sym_time)} (zero orders placed)."
            )
        else:
            bar_alerts, live_snap = process_30m_bar_live(
                latest_30m_ts,
                has_new_bar,
                active_symbols,
                bars_30m_by_sym,
                bar_lookup,
                long_exit_dc_lookup,
                short_exit_dc_lookup,
                rvwap_by_sym,
                vol_ma_by_sym,
                signals_by_sym_time,
                state,
                trade_log_path,
                exec_cfg,
                strat_cfg,
                fee_profile,
                executor,
                live_snap,
                agent_health,
                hl_mids,
                latest_funding_8h,
            )

        fp_after = _state_fingerprint(state)
        has_active = bool(state["open_positions"] or state["pending_orders"])
        changed = (fp_after != fp_before) or had_active or has_active or bool(bar_alerts)

        if changed or state_needs_persist:
            state["last_processed_30m_close_ms"] = latest_30m_ts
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
        # PAPER mode path
        if last_proc == 0:
            to_process = [latest_30m_ts]
        else:
            to_process = [t for t in btc_timestamps if t > last_proc][-6:]

        if to_process:
            eval_start_ms = to_process[0]
            leader_regime_series = (
                build_btc_daily_regime(
                    bars_4h_by_sym[leader_sym],
                    macro_ema_period=int(strat_cfg["macro_ema_period"]),
                    fast_ema_period=int(strat_cfg.get("macro_fast_ema_period", 50)),
                )
                if bool(strat_cfg.get("btc_leader_filter", True))
                else None
            )
            signals_by_sym_time = {}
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
            print(f"V5 PAPER: No new closed 30m bar since {ms_to_iso(last_proc)}.")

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
            mode=active_mode,
            live_snap=live_snap,
            agent_health=agent_health,
            fetch_warnings=fetch_warnings,
        )
        send_telegram(hb, dry_run=dry_run)
        sent_count += 1
        if not dry_run:
            state["last_processed_30m_close_ms"] = latest_30m_ts
            state["last_heartbeat_date_utc"] = today_utc
            save_state(state_path, state)

    eq_final = live_snap.equity_usd if live_snap is not None else compute_equity(state, latest_prices)
    avail_final = live_snap.available_usd if live_snap is not None else float(state["cash_usd"])
    margin_final = (
        live_snap.margin_used_usd
        if live_snap is not None
        else sum(float(p["margin_locked"]) for p in state["open_positions"].values())
    )
    nav_final = compute_nav(state, eq_final)
    _write_run_summary_card(
        mode=active_mode,
        action=action,
        equity=eq_final,
        avail=avail_final,
        margin_used=margin_final,
        nav_ret_pct=(nav_final - 1.0) * 100.0,
        dd_pct=float(state["stats"]["max_drawdown_pct"]),
        open_count=len(live_snap.positions) if live_snap is not None else len(state["open_positions"]),
        pending_count=len(state["pending_orders"]),
        alerts_sent=sent_count,
        agent_status=agent_health.message if agent_health is not None else "Paper Simulator",
    )

    if not dry_run:
        print(f"V5 [{active_mode}] complete. Equity=${eq_final:.2f} | Alerts sent: {sent_count}")
    else:
        print(f"V5 [{active_mode}] Dry-run complete (state NOT written). Alerts previewed: {sent_count}")


def main() -> None:
    parser = argparse.ArgumentParser(description="V5 Frozen 30m/4H Hyperliquid Auto-Executor & Paper Scanner")
    parser.add_argument("--dry-run", action="store_true", help="Read-only preview without placing orders or saving state.")
    parser.add_argument("--force-heartbeat", action="store_true", help="Send the V5 30m/4H brief immediately.")
    parser.add_argument("--mode", choices=["PAPER", "TESTNET", "LIVE"], default=None, help="Override HL_EXECUTION_MODE.")
    parser.add_argument(
        "--action",
        choices=["scan", "status_brief", "doctor", "cancel_entries", "emergency_flatten_all"],
        default="scan",
        help="HFE Control Panel action.",
    )
    parser.add_argument("--confirm-emergency", type=str, default="", help="Must be 'CLOSE' for emergency_flatten_all.")
    parser.add_argument("--cash-adjust", type=float, default=0.0, help="Deposit (+USD) or withdrawal (-USD) adjustment.")
    parser.add_argument("--cash-note", type=str, default="", help="Optional note for deposit/withdrawal log.")
    args = parser.parse_args()

    try:
        run_scanner(
            dry_run=args.dry_run,
            force_heartbeat=args.force_heartbeat,
            cash_adjust_usd=args.cash_adjust,
            cash_note=args.cash_note,
            mode=args.mode,
            action=args.action,
            confirm_emergency=args.confirm_emergency,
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
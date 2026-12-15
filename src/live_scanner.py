import argparse
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

try:
    from src.paper_state import (
        compute_equity,
        load_state,
        ms_to_iso,
        record_closed_trade,
        save_state,
        update_drawdown_stats,
    )
    from src.strategy.engine import TradeSignal, generate_signals
    from src.strategy.indicators import (
        build_btc_daily_gate,
        compute_donchian_high,
        compute_donchian_low,
        compute_ema,
    )
except ImportError:
    from paper_state import (
        compute_equity,
        load_state,
        ms_to_iso,
        record_closed_trade,
        save_state,
        update_drawdown_stats,
    )
    from strategy.engine import TradeSignal, generate_signals
    from strategy.indicators import (
        build_btc_daily_gate,
        compute_donchian_high,
        compute_donchian_low,
        compute_ema,
    )

ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT_DIR / "config.json"


def load_dotenv_if_present(env_path: Path) -> None:
    """Loads local .env without requiring python-dotenv."""
    if not env_path.exists():
        return
    with open(env_path, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val


def send_telegram(text: str, dry_run: bool = False) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

    if dry_run or not token or not chat_id:
        mode = "DRY-RUN" if dry_run else "NO-TG-CREDS"
        print(f"\n--- [{mode} TELEGRAM MESSAGE] ---\n{text}\n---------------------------------")
        return

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    for attempt in range(3):
        try:
            resp = requests.post(url, json=payload, timeout=15)
            resp.raise_for_status()
            return
        except requests.RequestException as exc:
            if attempt == 2:
                raise RuntimeError(f"Telegram delivery failed after 3 attempts: {exc}") from exc
            time.sleep(1.5 * (attempt + 1))


def fetch_recent_closed_klines(
    base_url: str,
    symbol: str,
    interval: str,
    limit: int,
    now_ms: int,
) -> list[dict]:
    """
    Fetches the latest `limit` strictly CLOSED candles from Binance public market data.
    Drops any still-forming candle whose close_time > now_ms - 1000.
    """
    endpoint = f"{base_url.rstrip('/')}/api/v3/klines"
    fetch_limit = min(limit + 5, 1000)
    resp = None
    for attempt in range(4):
        try:
            resp = requests.get(
                endpoint,
                params={"symbol": symbol, "interval": interval, "limit": fetch_limit},
                timeout=20,
            )
            if resp.status_code == 429:
                time.sleep(2.0 * (attempt + 1))
                continue
            resp.raise_for_status()
            break
        except requests.RequestException:
            if attempt == 3:
                raise
            time.sleep(1.5 * (attempt + 1))

    raw = resp.json() if resp is not None else []
    closed: list[dict] = []
    cutoff_ms = now_ms - 1000  # 1s safety buffer against boundary clock skew
    for row in raw:
        close_time = int(row[6])
        if close_time <= cutoff_ms:
            closed.append(
                {
                    "open_time": int(row[0]),
                    "open": float(row[1]),
                    "high": float(row[2]),
                    "low": float(row[3]),
                    "close": float(row[4]),
                    "volume": float(row[5]),
                    "close_time": close_time,
                }
            )
    return closed[-limit:]


def fmt_price(px: float) -> str:
    if px >= 1000:
        return f"${px:,.2f}"
    if px >= 10:
        return f"${px:,.3f}"
    return f"${px:,.5f}"


def fmt_myt(ms: int) -> str:
    dt = datetime.fromtimestamp((ms / 1000.0) + 8 * 3600, tz=timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M MYT")


def process_4h_bar(
    ts: int,
    symbols: list[str],
    bar_lookup: dict[str, dict[int, dict]],
    exit_dc_lookup: dict[str, dict[int, float | None]],
    signals_by_sym_time: dict[tuple[str, int], TradeSignal],
    state: dict[str, Any],
    trade_log_path: Path,
    exec_cfg: dict[str, Any],
    fee_profile: dict[str, Any],
) -> list[str]:
    """
    Processes a single strictly closed 4H bar using frozen Run 010 Maker rules.
    Returns Telegram alert messages generated on this bar.
    """
    alerts: list[str] = []

    use_maker = exec_cfg.get("primary_entry_mode", "maker_limit") == "maker_limit"
    risk_pct = float(exec_cfg["risk_per_trade_pct"])
    max_open_positions = int(exec_cfg.get("max_open_positions", 3))
    max_pos_eq_pct = float(exec_cfg.get("max_position_equity_pct", 0.33))
    limit_discount = float(exec_cfg.get("maker_limit_discount_pct", 0.0025))
    limit_expiry_bars = int(exec_cfg.get("maker_limit_expiry_bars", 2))
    cooldown_ms = int(float(exec_cfg.get("post_sl_cooldown_hours", 24)) * 3_600_000)
    be_trigger_r = float(exec_cfg.get("breakeven_trigger_r", 2.0))
    partial_tp_pct = float(exec_cfg.get("partial_tp_pct", 0.25))

    maker_fee = float(fee_profile["maker_fee_pct"])
    taker_fee = float(fee_profile["taker_fee_pct"])
    slippage = float(fee_profile["slippage_pct"])

    open_positions = state["open_positions"]
    pending_orders = state["pending_orders"]
    sl_cooldown_until = state["sl_cooldown_until"]

    prices_at_ts = {
        sym: bar_lookup[sym][ts]["close"]
        for sym in symbols
        if ts in bar_lookup[sym]
    }

    # 1. Manage existing open positions (Conservative: Hard/BE Stop BEFORE TP1 & Donchian Trail)
    for sym in list(open_positions.keys()):
        b = bar_lookup[sym].get(ts)
        if b is None:
            continue
        pos = open_positions[sym]
        exited_all = False
        exit_reason = ""
        final_exit_px = 0.0

        if b["low"] <= float(pos["current_sl"]):
            fill_px = float(pos["current_sl"]) * (1.0 - slippage)
            rem_qty = float(pos["remaining_qty"])
            proceeds = rem_qty * fill_px
            fee = proceeds * taker_fee
            state["cash_usd"] = float(state["cash_usd"]) + proceeds - fee
            pos["realized_gross"] = float(pos["realized_gross"]) + (fill_px - float(pos["entry_price"])) * rem_qty
            pos["total_fees"] = float(pos["total_fees"]) + fee
            pos["remaining_qty"] = 0.0
            exited_all = True
            final_exit_px = fill_px
            exit_reason = "TP1_25_THEN_BE_STOP" if pos["be_armed"] else "STOP_LOSS"
        else:
            # Take 25% maker partial profit at +2.0R -> arm breakeven stop on remaining 75%
            if not pos["be_armed"] and b["high"] >= float(pos["tp1_price"]):
                if partial_tp_pct > 0.0:
                    qty_part = float(pos["initial_qty"]) * partial_tp_pct
                    tp1_px = float(pos["tp1_price"])
                    proceeds = qty_part * tp1_px
                    fee = proceeds * maker_fee
                    state["cash_usd"] = float(state["cash_usd"]) + proceeds - fee
                    pos["realized_gross"] = float(pos["realized_gross"]) + (tp1_px - float(pos["entry_price"])) * qty_part
                    pos["total_fees"] = float(pos["total_fees"]) + fee
                    pos["remaining_qty"] = float(pos["remaining_qty"]) - qty_part
                entry_fee_ref = maker_fee if use_maker else taker_fee
                be_px = float(pos["entry_price"]) * (1.0 + entry_fee_ref + taker_fee + slippage)
                pos["current_sl"] = max(float(pos["current_sl"]), be_px)
                pos["be_armed"] = True
                dc_now = exit_dc_lookup[sym].get(ts)
                dc_txt = fmt_price(dc_now) if dc_now is not None else "N/A"
                alerts.append(
                    f"[TP1 +{be_trigger_r:.1f}R HIT] {sym} ({fmt_myt(ts)})\n"
                    f"Action: Sold {partial_tp_pct*100:.0f}% @ {fmt_price(float(pos['tp1_price']))} (Maker)\n"
                    f"New Stop (Remaining {(1.0-partial_tp_pct)*100:.0f}%): MOVE STOP TO BREAKEVEN {fmt_price(float(pos['current_sl']))}\n"
                    f"Current 10D Trail Low: {dc_txt}"
                )

            # Structural trend trail: exit remaining 75% on closed 4H bar below 10D Donchian Low
            dc_low = exit_dc_lookup[sym].get(ts)
            if float(pos["remaining_qty"]) > 0 and dc_low is not None and b["close"] < dc_low:
                fill_px = b["close"] * (1.0 - slippage)
                rem_qty = float(pos["remaining_qty"])
                proceeds = rem_qty * fill_px
                fee = proceeds * taker_fee
                state["cash_usd"] = float(state["cash_usd"]) + proceeds - fee
                pos["realized_gross"] = float(pos["realized_gross"]) + (fill_px - float(pos["entry_price"])) * rem_qty
                pos["total_fees"] = float(pos["total_fees"]) + fee
                pos["remaining_qty"] = 0.0
                exited_all = True
                final_exit_px = fill_px
                exit_reason = "TP1_25_THEN_DC10_TRAIL" if pos["be_armed"] else "DONCHIAN_10D_TRAIL"

        if exited_all:
            net_pnl = float(pos["realized_gross"]) - float(pos["total_fees"])
            init_risk = float(pos["initial_risk_usd"])
            r_mult = net_pnl / init_risk if init_risk > 0 else 0.0
            if exit_reason == "STOP_LOSS" and cooldown_ms > 0:
                sl_cooldown_until[sym] = ts + cooldown_ms

            trade_row = {
                "symbol": sym,
                "playbook": pos["playbook"],
                "entry_mode": pos["entry_mode"],
                "entry_time": ms_to_iso(int(pos["entry_time_ms"])),
                "exit_time": ms_to_iso(ts),
                "entry_price": round(float(pos["entry_price"]), 6),
                "stop_loss": round(float(pos["initial_sl"]), 6),
                "tp1_2r": round(float(pos["tp1_price"]), 6),
                "exit_price": round(final_exit_px, 6),
                "notional_usd": round(float(pos["notional_usd"]), 2),
                "exit_reason": exit_reason,
                "gross_pnl_usd": round(float(pos["realized_gross"]), 4),
                "fees_usd": round(float(pos["total_fees"]), 4),
                "net_pnl_usd": round(net_pnl, 4),
                "r_multiple": round(r_mult, 3),
                "confluence_score": int(pos["confluence_score"]),
                "level_price": round(float(pos["level_price"]), 6),
                "vol_ratio": round(float(pos["vol_ratio"]), 2),
                "atr_pct": round(float(pos["atr_pct"]), 2),
                "vp_vah": round(float(pos["vp_vah"]), 6),
                "rolling_vwap": round(float(pos["rolling_vwap"]), 6),
            }
            del open_positions[sym]
            record_closed_trade(state, trade_log_path, trade_row, prices_at_ts)
            eq_now = compute_equity(state, prices_at_ts)
            alerts.append(
                f"[PAPER EXIT: {exit_reason}] {sym} ({fmt_myt(ts)})\n"
                f"Entry: {fmt_price(float(pos['entry_price']))} -> Exit: {fmt_price(final_exit_px)}\n"
                f"Net PnL: ${net_pnl:+.2f} ({r_mult:+.2f}R) | Fees: ${float(pos['total_fees']):.2f}\n"
                f"Paper Equity: ${eq_now:.2f} (Closed Trades: {state['stats']['total_trades']})"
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
        b = bar_lookup[sym].get(ts)
        if b is None:
            continue
        if ts < int(sl_cooldown_until.get(sym, 0)):
            del pending_orders[sym]
            continue
        if len(open_positions) >= max_open_positions:
            del pending_orders[sym]
            continue

        pend = pending_orders[sym]
        pend["bars_waited"] = int(pend["bars_waited"]) + 1
        entry_fee_rate = maker_fee if use_maker else taker_fee

        filled = False
        fill_price = 0.0
        if use_maker:
            limit_px = float(pend["limit_price"])
            if b["low"] <= limit_px:
                fill_price = min(b["open"], limit_px)
                filled = True
        else:
            fill_price = b["open"] * (1.0 + slippage)
            filled = True

        if filled and sym not in open_positions:
            eq = compute_equity(state, prices_at_ts)
            stop_loss = float(pend["stop_loss"])
            stop_dist_pct = (fill_price - stop_loss) / fill_price if fill_price > 0 else 0.0
            cash = float(state["cash_usd"])
            if stop_dist_pct > 0.005 and cash > 5.0:
                risk_usd = eq * risk_pct
                target_notional = risk_usd / stop_dist_pct
                max_affordable = cash / (1.0 + entry_fee_rate)
                notional = min(target_notional, eq * max_pos_eq_pct, max_affordable)
                if notional >= 5.0:
                    fee = notional * entry_fee_rate
                    state["cash_usd"] = cash - notional - fee
                    qty = notional / fill_price
                    risk_per_unit = fill_price - stop_loss
                    actual_risk_usd = qty * risk_per_unit
                    tp1_price = fill_price + be_trigger_r * risk_per_unit

                    if b["low"] <= stop_loss:
                        sl_px = stop_loss * (1.0 - slippage)
                        proceeds = qty * sl_px
                        sl_fee = proceeds * taker_fee
                        state["cash_usd"] = float(state["cash_usd"]) + proceeds - sl_fee
                        gross = (sl_px - fill_price) * qty
                        tot_fees = fee + sl_fee
                        net = gross - tot_fees
                        r_mult = net / actual_risk_usd if actual_risk_usd > 0 else 0.0
                        if cooldown_ms > 0:
                            sl_cooldown_until[sym] = ts + cooldown_ms
                        trade_row = {
                            "symbol": sym,
                            "playbook": pend["playbook"],
                            "entry_mode": "MAKER_LIMIT" if use_maker else "MARKET_OPEN",
                            "entry_time": ms_to_iso(ts),
                            "exit_time": ms_to_iso(ts),
                            "entry_price": round(fill_price, 6),
                            "stop_loss": round(stop_loss, 6),
                            "tp1_2r": round(tp1_price, 6),
                            "exit_price": round(sl_px, 6),
                            "notional_usd": round(notional, 2),
                            "exit_reason": "SAME_BAR_STOP_LOSS",
                            "gross_pnl_usd": round(gross, 4),
                            "fees_usd": round(tot_fees, 4),
                            "net_pnl_usd": round(net, 4),
                            "r_multiple": round(r_mult, 3),
                            "confluence_score": int(pend["confluence_score"]),
                            "level_price": round(float(pend["level_price"]), 6),
                            "vol_ratio": round(float(pend["vol_ratio"]), 2),
                            "atr_pct": round(float(pend["atr_pct"]), 2),
                            "vp_vah": round(float(pend["vp_vah"]), 6),
                            "rolling_vwap": round(float(pend["rolling_vwap"]), 6),
                        }
                        record_closed_trade(state, trade_log_path, trade_row, prices_at_ts)
                        eq_now = compute_equity(state, prices_at_ts)
                        alerts.append(
                            f"[PAPER EXIT: SAME_BAR_STOP_LOSS] {sym} ({fmt_myt(ts)})\n"
                            f"Filled @ {fmt_price(fill_price)} -> Stopped @ {fmt_price(sl_px)}\n"
                            f"Net PnL: ${net:+.2f} ({r_mult:+.2f}R) | Equity: ${eq_now:.2f}"
                        )
                    else:
                        open_positions[sym] = {
                            "playbook": pend["playbook"],
                            "entry_mode": "MAKER_LIMIT" if use_maker else "MARKET_OPEN",
                            "entry_time_ms": ts,
                            "entry_price": fill_price,
                            "initial_qty": qty,
                            "remaining_qty": qty,
                            "notional_usd": notional,
                            "risk_per_unit": risk_per_unit,
                            "initial_risk_usd": actual_risk_usd,
                            "initial_sl": stop_loss,
                            "current_sl": stop_loss,
                            "tp1_price": tp1_price,
                            "be_armed": False,
                            "realized_gross": 0.0,
                            "total_fees": fee,
                            "confluence_score": int(pend["confluence_score"]),
                            "level_price": float(pend["level_price"]),
                            "vol_ratio": float(pend["vol_ratio"]),
                            "atr_pct": float(pend["atr_pct"]),
                            "vp_vah": float(pend["vp_vah"]),
                            "rolling_vwap": float(pend["rolling_vwap"]),
                        }
                        dc_now = exit_dc_lookup[sym].get(ts)
                        dc_txt = fmt_price(dc_now) if dc_now is not None else "N/A"
                        alerts.append(
                            f"[PAPER FILL] {sym} ({fmt_myt(ts)})\n"
                            f"Filled @ {fmt_price(fill_price)} | Size: ${notional:.2f} (Risk: ${actual_risk_usd:.2f})\n"
                            f"Hard Stop: {fmt_price(stop_loss)} (-{stop_dist_pct*100:.2f}%)\n"
                            f"TP1 (25% Maker @ +{be_trigger_r:.1f}R): {fmt_price(tp1_price)}\n"
                            f"10D Trail Low: {dc_txt} | Open Slots: {len(open_positions)}/{max_open_positions}"
                        )
            del pending_orders[sym]
        elif int(pend["bars_waited"]) >= limit_expiry_bars:
            alerts.append(
                f"[LIMIT EXPIRED] {sym} ({fmt_myt(ts)})\n"
                f"Unfilled after {limit_expiry_bars} x 4H bars (Limit: {fmt_price(float(pend['limit_price']))}). Order canceled."
            )
            del pending_orders[sym]

    # 3. Queue new V3-A Breakout signals on this closed 4H bar
    new_signals: list[tuple[str, TradeSignal]] = []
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
        if len(open_positions) >= max_open_positions:
            break
        limit_px = sig.entry_ref * (1.0 - limit_discount)
        stop_dist_pct = (limit_px - sig.stop_loss) / limit_px if limit_px > 0 else 0.0
        tp1_est = limit_px + be_trigger_r * (limit_px - sig.stop_loss)
        dc_now = exit_dc_lookup[sym].get(ts)
        dc_txt = fmt_price(dc_now) if dc_now is not None else "N/A"

        pending_orders[sym] = {
            "playbook": sig.playbook,
            "signal_time_ms": ts,
            "entry_ref": sig.entry_ref,
            "limit_price": limit_px,
            "stop_loss": sig.stop_loss,
            "confluence_score": sig.confluence_score,
            "level_price": sig.level_price,
            "vol_ratio": sig.vol_ratio,
            "atr_pct": round(sig.atr_pct * 100.0, 2),
            "vp_vah": sig.vp_vah,
            "rolling_vwap": sig.rolling_vwap,
            "bars_waited": 0,
        }

        alerts.append(
            f"[V3-A BREAKOUT | SCORE {sig.confluence_score}/100] {sym} (4H)\n"
            f"Time: {fmt_myt(ts)}\n"
            f"Real Data Proof:\n"
            f"- 20D High Broken: {fmt_price(sig.breakout_level)} -> Close {fmt_price(sig.entry_ref)}\n"
            f"- 30D Volume Profile: Cleared VAH {fmt_price(sig.vp_vah)} (POC {fmt_price(sig.vp_poc)})\n"
            f"- 7D Rolling VWAP: Rising @ {fmt_price(sig.rolling_vwap)}\n"
            f"- Volume & Bar: {sig.vol_ratio:.2f}x MA20 | Close Pos: {sig.close_pos*100:.0f}% | 4H ATR: {sig.atr_pct*100:.2f}%\n"
            f"Execution Plan (Hata MY Spot — Maker Limit):\n"
            f"- Limit Buy (-{limit_discount*100:.2f}%): {fmt_price(limit_px)} (valid {limit_expiry_bars} bars / {limit_expiry_bars*4}h)\n"
            f"- Hard Stop (2.5x ATR): {fmt_price(sig.stop_loss)} (-{stop_dist_pct*100:.2f}%)\n"
            f"- TP1 (25% Maker @ +{be_trigger_r:.1f}R): {fmt_price(tp1_est)} -> Move Stop to BE\n"
            f"- Runner Trail (75%): 4H close < 10D Low ({dc_txt})"
        )

    update_drawdown_stats(state, prices_at_ts)
    return alerts


def build_heartbeat_message(
    latest_ts: int,
    btc_1d_bars: list[dict],
    bars_4h_by_sym: dict[str, list[dict]],
    exit_dc_lookup: dict[str, dict[int, float | None]],
    state: dict[str, Any],
    cfg: dict[str, Any],
) -> str:
    strat = cfg["strategy"]
    exec_cfg = cfg["execution_sim"]
    symbols = cfg["data"]["symbols"]
    entry_dc_bars = int(strat.get("entry_donchian_bars", 120))
    max_pos = int(exec_cfg.get("max_open_positions", 3))

    btc_closes = [b["close"] for b in btc_1d_bars]
    btc_ema50 = compute_ema(btc_closes, int(strat.get("macro_fast_ema_period", 50)))[-1]
    btc_ema200 = compute_ema(btc_closes, int(strat["macro_ema_period"]))[-1]
    btc_close = btc_closes[-1]
    risk_on = bool(
        btc_ema50 is not None
        and btc_ema200 is not None
        and btc_close > btc_ema50
        and btc_close > btc_ema200
    )
    regime_tag = "RISK-ON (SCANNING)" if risk_on else "RISK-OFF (100% CASH)"
    d50 = ((btc_close - btc_ema50) / btc_ema50 * 100.0) if btc_ema50 else 0.0
    d200 = ((btc_close - btc_ema200) / btc_ema200 * 100.0) if btc_ema200 else 0.0

    latest_prices = {sym: bars_4h_by_sym[sym][-1]["close"] for sym in symbols if bars_4h_by_sym[sym]}
    eq = compute_equity(state, latest_prices)
    init_cap = float(state["initial_capital_usd"])
    tot_ret = ((eq - init_cap) / init_cap) * 100.0 if init_cap > 0 else 0.0
    st = state["stats"]
    tot_trd = int(st["total_trades"])
    wr = (int(st["wins"]) / tot_trd * 100.0) if tot_trd > 0 else 0.0

    lines = [
        f"[DAILY HEARTBEAT | V3-A FROZEN] {fmt_myt(latest_ts)}",
        f"BTC Macro Gate: {regime_tag}",
        f"- BTC Daily Close: {fmt_price(btc_close)}",
        f"- Daily 50 EMA: {fmt_price(btc_ema50)} ({d50:+.2f}%)",
        f"- Daily 200 EMA: {fmt_price(btc_ema200)} ({d200:+.2f}%)",
        "",
        "Paper Portfolio (Hata MY Maker):",
        f"- Equity: ${eq:.2f} ({tot_ret:+.2f}%) | Cash: ${float(state['cash_usd']):.2f}",
        f"- Closed: {tot_trd} trades ({wr:.1f}% WR) | Max DD: {float(st['max_drawdown_pct']):.2f}%",
        f"- Open: {len(state['open_positions'])}/{max_pos} | Pending Limits: {len(state['pending_orders'])}",
    ]

    if state["open_positions"]:
        lines.append("")
        lines.append("Open Paper Positions:")
        for sym, pos in state["open_positions"].items():
            px = latest_prices.get(sym, float(pos["entry_price"]))
            unr_pct = ((px - float(pos["entry_price"])) / float(pos["entry_price"])) * 100.0
            dc_low = exit_dc_lookup[sym].get(latest_ts)
            dc_txt = fmt_price(dc_low) if dc_low is not None else "N/A"
            stage = "BE ARMED (75%)" if pos["be_armed"] else "INITIAL (100%)"
            lines.append(
                f"- {sym}: {fmt_price(px)} ({unr_pct:+.2f}%) | {stage} | "
                f"SL {fmt_price(float(pos['current_sl']))} | 10D Low {dc_txt}"
            )

    proximity: list[tuple[float, str, float, float]] = []
    for sym in symbols:
        b4 = bars_4h_by_sym[sym]
        dc_h = compute_donchian_high(b4, entry_dc_bars)[-1]
        if dc_h and dc_h > 0:
            px = b4[-1]["close"]
            dist_pct = ((px - dc_h) / dc_h) * 100.0
            proximity.append((dist_pct, sym, px, dc_h))
    proximity.sort(reverse=True)
    if proximity:
        lines.append("")
        lines.append("Closest to 20D Breakout High:")
        for dist_pct, sym, px, dc_h in proximity[:3]:
            lines.append(f"- {sym}: {dist_pct:+.2f}% ({fmt_price(px)} vs {fmt_price(dc_h)})")

    return "\n".join(lines)


def run_scanner(dry_run: bool = False, force_heartbeat: bool = False) -> None:
    load_dotenv_if_present(ROOT_DIR / ".env")

    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    data_cfg = cfg["data"]
    exec_cfg = cfg["execution_sim"]
    strat_cfg = cfg["strategy"]
    live_cfg = cfg.get("live_scanner", {})

    base_url = data_cfg["base_url"]
    symbols = data_cfg["symbols"]
    exec_interval = data_cfg["exec_interval"]
    macro_interval = data_cfg["macro_interval"]
    fetch_4h = int(live_cfg.get("fetch_4h_bars", 260))
    fetch_1d = int(live_cfg.get("fetch_1d_bars", 260))
    heartbeat_hour = int(live_cfg.get("heartbeat_utc_hour", 0))
    strategy_tag = live_cfg.get("strategy_tag", "V3A_RUN010_MAKER_FROZEN")

    state_path = ROOT_DIR / live_cfg.get("state_file", "state/paper_state.json")
    trade_log_path = ROOT_DIR / live_cfg.get("trade_log_file", "state/paper_trades.csv")
    initial_cap = float(exec_cfg["initial_capital_usd"])
    exit_dc_bars = int(exec_cfg.get("exit_donchian_bars", 60))

    primary_key = exec_cfg.get("primary_fee_profile", "hata_my_tier1")
    fee_profile = exec_cfg["exchange_fee_profiles"][primary_key]

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

    bars_4h_by_sym: dict[str, list[dict]] = {}
    bars_1d_by_sym: dict[str, list[dict]] = {}
    bar_lookup: dict[str, dict[int, dict]] = {}
    exit_dc_lookup: dict[str, dict[int, float | None]] = {}

    for sym in symbols:
        b4 = fetch_recent_closed_klines(base_url, sym, exec_interval, fetch_4h, now_ms)
        b1 = fetch_recent_closed_klines(base_url, sym, macro_interval, fetch_1d, now_ms)
        if len(b4) < 200 or len(b1) < 210:
            raise RuntimeError(f"Insufficient closed candles fetched for {sym}: 4h={len(b4)}, 1d={len(b1)}")
        bars_4h_by_sym[sym] = b4
        bars_1d_by_sym[sym] = b1
        bar_lookup[sym] = {b["close_time"]: b for b in b4}
        dc_lows = compute_donchian_low(b4, exit_dc_bars)
        exit_dc_lookup[sym] = {b4[idx]["close_time"]: dc_lows[idx] for idx in range(len(b4))}
        time.sleep(0.08)

    leader_sym = strat_cfg.get("leader_symbol", "BTCUSDT")
    latest_4h_ts = bars_4h_by_sym[leader_sym][-1]["close_time"]

    state = load_state(state_path, initial_cap, strategy_tag)
    last_proc = int(state.get("last_processed_4h_close_ms", 0))

    # Idempotent + up to 24h catch-up if GitHub Actions cron is ever delayed
    btc_timestamps = [b["close_time"] for b in bars_4h_by_sym[leader_sym]]
    if last_proc == 0:
        to_process = [latest_4h_ts]
    else:
        to_process = [t for t in btc_timestamps if t > last_proc][-6:]

    all_alerts: list[str] = []
    if to_process:
        eval_start_ms = to_process[0]
        leader_series = None
        if bool(strat_cfg.get("btc_leader_filter", True)):
            leader_series = build_btc_daily_gate(
                bars_1d_by_sym[leader_sym],
                macro_ema_period=int(strat_cfg["macro_ema_period"]),
                fast_ema_period=int(strat_cfg.get("macro_fast_ema_period", 50)),
            )

        signals_by_sym_time: dict[tuple[str, int], TradeSignal] = {}
        for sym in symbols:
            sigs = generate_signals(
                sym,
                bars_4h_by_sym[sym],
                bars_1d_by_sym[sym],
                cfg,
                eval_start_ms,
                leader_series=leader_series,
            )
            for s in sigs:
                signals_by_sym_time[(sym, s.close_time)] = s

        for ts in to_process:
            bar_alerts = process_4h_bar(
                ts,
                symbols,
                bar_lookup,
                exit_dc_lookup,
                signals_by_sym_time,
                state,
                trade_log_path,
                exec_cfg,
                fee_profile,
            )
            all_alerts.extend(bar_alerts)
            state["last_processed_4h_close_ms"] = ts
    else:
        print(f"No new closed 4H bar since {ms_to_iso(last_proc)}. Skipping trade step.")

    now_utc = datetime.now(timezone.utc)
    today_utc = now_utc.strftime("%Y-%m-%d")
    should_heartbeat = force_heartbeat or (
        now_utc.hour >= heartbeat_hour and state.get("last_heartbeat_date_utc", "") != today_utc
    )

    if should_heartbeat:
        hb = build_heartbeat_message(
            latest_4h_ts,
            bars_1d_by_sym[leader_sym],
            bars_4h_by_sym,
            exit_dc_lookup,
            state,
            cfg,
        )
        all_alerts.append(hb)
        if not dry_run:
            state["last_heartbeat_date_utc"] = today_utc

    for msg in all_alerts:
        send_telegram(msg, dry_run=dry_run)

    if not dry_run:
        save_state(state_path, state)
        print(f"Scanner complete. State saved -> {state_path} | Alerts sent: {len(all_alerts)}")
    else:
        print(f"Dry-run complete (state NOT written). Alerts previewed: {len(all_alerts)}")


def main() -> None:
    parser = argparse.ArgumentParser(description="V3-A Frozen 4H Breakout Live Scanner & Paper Trader")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print alerts locally without sending Telegram or modifying state.",
    )
    parser.add_argument(
        "--force-heartbeat",
        action="store_true",
        help="Always emit the daily BTC Risk-On/Risk-Off heartbeat.",
    )
    args = parser.parse_args()

    try:
        run_scanner(dry_run=args.dry_run, force_heartbeat=args.force_heartbeat)
    except Exception as exc:
        if not args.dry_run:
            try:
                send_telegram(f"[SCANNER ERROR] V3-A Live Scanner failed: {exc}", dry_run=False)
            except Exception:
                pass
        raise


if __name__ == "__main__":
    main()
import argparse
import html
import json
import math
import os
import re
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
        prune_expired_cooldowns,
        record_closed_trade,
        save_state,
        update_drawdown_stats,
    )
    from src.chart_snapshot import render_trade_snapshot
    from src.strategy.engine import TradeSignal, generate_signals
    from src.strategy.indicators import (
        build_btc_daily_regime,
        compute_donchian_high,
        compute_donchian_low,
        compute_ema,
        compute_rolling_vwap,
        compute_volume_ma,
    )
except ImportError:
    try:
        from chart_snapshot import render_trade_snapshot
    except ImportError:
        render_trade_snapshot = None  # type: ignore[assignment]
    from paper_state import (
        compute_equity,
        load_state,
        ms_to_iso,
        prune_expired_cooldowns,
        record_closed_trade,
        save_state,
        update_drawdown_stats,
    )
    from strategy.engine import TradeSignal, generate_signals
    from strategy.indicators import (
        build_btc_daily_regime,
        compute_donchian_high,
        compute_donchian_low,
        compute_ema,
        compute_rolling_vwap,
        compute_volume_ma,
    )

ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT_DIR / "config_v3a.json"

TELEGRAM_MAX_LEN = 4000
EXIT_REASON_LABELS = {
    "STOP_LOSS": "Hard Stop-Loss",
    "SAME_BAR_STOP_LOSS": "Same-Bar Stop-Loss",
    "TP1_25_THEN_BE_STOP": "TP1 + Breakeven Stop",
    "TP1_25_THEN_DC10_TRAIL": "TP1 + 10D Trail Exit",
    "DONCHIAN_10D_TRAIL": "10D Trail Exit",
}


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


def redact_secrets(text: str) -> str:
    """Removes any Telegram bot token from exception messages or logs."""
    cleaned = re.sub(r"bot\d+:[A-Za-z0-9_-]+", "bot[REDACTED]", str(text))
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if token:
        cleaned = cleaned.replace(token, "[REDACTED]")
    return cleaned


def strip_html_tags(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def _truncate_message(text: str, max_len: int = TELEGRAM_MAX_LEN) -> str:
    if len(text) <= max_len:
        return text
    plain = strip_html_tags(text)
    suffix = "\n... [truncated]"
    return plain[: max_len - len(suffix)] + suffix


def send_telegram(text: str, dry_run: bool = False, parse_mode: str = "HTML") -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

    safe_text = _truncate_message(text)
    if safe_text != text:
        parse_mode = ""

    if dry_run or not token or not chat_id:
        mode = "DRY-RUN" if dry_run else "NO-TG-CREDS"
        preview = strip_html_tags(safe_text)
        print(f"\n--- [{mode} TELEGRAM MESSAGE] ---\n{preview}\n---------------------------------")
        return

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    active_mode = parse_mode

    for attempt in range(4):
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": safe_text if active_mode else strip_html_tags(safe_text),
            "disable_web_page_preview": True,
        }
        if active_mode:
            payload["parse_mode"] = active_mode

        try:
            resp = requests.post(url, json=payload, timeout=15)
        except requests.RequestException as exc:
            if attempt == 3:
                raise RuntimeError(
                    f"Telegram network failure after 4 attempts: {redact_secrets(str(exc))}"
                ) from None
            time.sleep(1.5 * (attempt + 1))
            continue

        if resp.ok:
            return

        # Respect Telegram HTTP 429 rate-limit backoff
        if resp.status_code == 429:
            retry_after = 3.0
            try:
                body = resp.json()
                retry_after = float(body.get("parameters", {}).get("retry_after", 3.0))
            except ValueError:
                pass
            time.sleep(min(max(retry_after, 1.0), 30.0))
            continue

        # Fall back once to plain text if Telegram rejects HTML entities
        if resp.status_code == 400 and active_mode and "parse entities" in resp.text.lower():
            active_mode = ""
            continue

        # Retry transient 5xx; fail fast on non-retryable 4xx without exposing token URL
        if resp.status_code >= 500 and attempt < 3:
            time.sleep(1.5 * (attempt + 1))
            continue

        raise RuntimeError(f"Telegram HTTP {resp.status_code}: {redact_secrets(resp.text)}")

    raise RuntimeError("Telegram delivery failed after 4 attempts.")


def send_telegram_photo(
    image_bytes: bytes,
    caption: str,
    dry_run: bool = False,
    parse_mode: str = "HTML",
) -> None:
    """Sends a PNG chart snapshot with HTML caption via Telegram sendPhoto, falling back to text on error."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

    safe_caption = _truncate_message(caption, max_len=1000)
    active_mode = parse_mode if safe_caption == caption else ""

    if dry_run or not token or not chat_id:
        mode = "DRY-RUN" if dry_run else "NO-TG-CREDS"
        preview = strip_html_tags(safe_caption)
        kb = len(image_bytes) / 1024.0
        print(f"\n--- [{mode} V3-A TELEGRAM PHOTO ({kb:.1f} KB) + CAPTION] ---\n{preview}\n--------------------------------------------------------")
        return

    url = f"https://api.telegram.org/bot{token}/sendPhoto"
    for attempt in range(4):
        data: dict[str, Any] = {
            "chat_id": chat_id,
            "caption": safe_caption if active_mode else strip_html_tags(safe_caption),
        }
        if active_mode:
            data["parse_mode"] = active_mode
        files = {"photo": ("v3a_trade_idea.png", image_bytes, "image/png")}

        try:
            resp = requests.post(url, data=data, files=files, timeout=25)
        except requests.RequestException:
            if attempt == 3:
                send_telegram(caption, dry_run=dry_run, parse_mode=parse_mode)
                return
            time.sleep(1.5 * (attempt + 1))
            continue

        if resp.ok:
            return

        if resp.status_code == 429:
            retry_after = 3.0
            try:
                body = resp.json()
                retry_after = float(body.get("parameters", {}).get("retry_after", 3.0))
            except ValueError:
                pass
            time.sleep(min(max(retry_after, 1.0), 30.0))
            continue

        if resp.status_code == 400 and active_mode and "parse entities" in resp.text.lower():
            active_mode = ""
            continue

        if resp.status_code >= 500 and attempt < 3:
            time.sleep(1.5 * (attempt + 1))
            continue

        send_telegram(caption, dry_run=dry_run, parse_mode=parse_mode)
        return

    send_telegram(caption, dry_run=dry_run, parse_mode=parse_mode)


def _validate_candle(row: list) -> dict | None:
    try:
        o, h, l, c, v = float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5])
        ot, ct = int(row[0]), int(row[6])
    except (IndexError, TypeError, ValueError):
        return None
    if not all(math.isfinite(x) for x in (o, h, l, c, v)):
        return None
    if o <= 0 or h <= 0 or l <= 0 or c <= 0 or v < 0 or h < l:
        return None
    return {
        "open_time": ot,
        "open": o,
        "high": h,
        "low": l,
        "close": c,
        "volume": v,
        "close_time": ct,
    }


def fetch_recent_closed_klines(
    base_url: str,
    symbol: str,
    interval: str,
    limit: int,
    now_ms: int,
) -> list[dict]:
    """
    Fetches the latest `limit` strictly CLOSED candles from Binance public market data.
    Validates OHLCV integrity and respects HTTP 429/418 Retry-After headers.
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
            if resp.status_code in (429, 418):
                retry_hdr = resp.headers.get("Retry-After")
                wait_s = float(retry_hdr) if (retry_hdr and retry_hdr.isdigit()) else 2.5 * (attempt + 1)
                time.sleep(min(wait_s, 30.0))
                continue
            if resp.status_code >= 500 and attempt < 3:
                time.sleep(1.5 * (attempt + 1))
                continue
            if not resp.ok:
                raise RuntimeError(f"Binance HTTP {resp.status_code} ({symbol} {interval}): {resp.text[:200]}")
            break
        except requests.RequestException as exc:
            if attempt == 3:
                raise RuntimeError(f"Binance fetch failed ({symbol} {interval}): {exc}") from None
            time.sleep(1.5 * (attempt + 1))

    if resp is None or not resp.ok:
        raise RuntimeError(f"Binance fetch failed ({symbol} {interval}) after retries.")

    raw = resp.json()
    if not isinstance(raw, list):
        raise RuntimeError(f"Unexpected Binance payload for {symbol} {interval}.")

    cutoff_ms = now_ms - 1000
    deduped: dict[int, dict] = {}
    for row in raw:
        candle = _validate_candle(row)
        if candle is not None and candle["close_time"] <= cutoff_ms:
            deduped[candle["open_time"]] = candle

    ordered = [deduped[k] for k in sorted(deduped.keys())]
    return ordered[-limit:]


def fmt_price(px: float | None) -> str:
    if px is None or not math.isfinite(px):
        return "N/A"
    if px >= 1000:
        return f"${px:,.2f}"
    if px >= 10:
        return f"${px:,.3f}"
    if px >= 1:
        return f"${px:,.4f}"
    return f"${px:,.5f}"


def fmt_usd_signed(val: float) -> str:
    sign = "+" if val >= 0 else "-"
    return f"{sign}${abs(val):,.2f}"


def fmt_myt(ms: int) -> str:
    dt = datetime.fromtimestamp((ms / 1000.0) + 8 * 3600, tz=timezone.utc)
    return dt.strftime("%d %b %Y, %H:%M MYT")


def fmt_row(label: str, value: str, width: int = 9) -> str:
    padded = label.ljust(width)
    return f"<code>{html.escape(padded)}</code>  {value}"


def process_4h_bar(
    ts: int,
    symbols: list[str],
    bars_4h_by_sym: dict[str, list[dict]],
    bar_lookup: dict[str, dict[int, dict]],
    exit_dc_lookup: dict[str, dict[int, float | None]],
    rvwap_by_sym: dict[str, list[float | None]],
    vol_ma_by_sym: dict[str, list[float | None]],
    signals_by_sym_time: dict[tuple[str, int], TradeSignal],
    state: dict[str, Any],
    trade_log_path: Path,
    exec_cfg: dict[str, Any],
    fee_profile: dict[str, Any],
) -> list[tuple[str, bytes | None]]:
    """
    Processes a single strictly closed 4H bar using frozen Run 010 Maker rules.
    Returns (html_text, optional_png_bytes) alert tuples generated on this bar.
    """
    alerts: list[tuple[str, bytes | None]] = []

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

    prune_expired_cooldowns(state, ts)
    open_positions = state["open_positions"]
    pending_orders = state["pending_orders"]
    sl_cooldown_until = state["sl_cooldown_until"]

    prices_at_ts = {
        sym: bar_lookup[sym][ts]["close"]
        for sym in symbols
        if sym in bar_lookup and ts in bar_lookup[sym]
    }

    # 1. Manage existing open positions (Conservative: Hard/BE Stop BEFORE TP1 & Donchian Trail)
    for sym in list(open_positions.keys()):
        b = bar_lookup.get(sym, {}).get(ts)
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
                dc_now = exit_dc_lookup.get(sym, {}).get(ts)
                alerts.append(
                    (
                        "\n".join(
                            [
                                f"<b>TP1 HIT (+{be_trigger_r:.1f}R)</b>  |  <b>{html.escape(sym)}</b>  <code>ACTION</code>",
                                f"<i>{fmt_myt(ts)}</i>",
                                "",
                                fmt_row("Partial", f"Sold {partial_tp_pct*100:.0f}% @ {fmt_price(float(pos['tp1_price']))} <i>(Maker)</i>"),
                                fmt_row("New Stop", f"<b>{fmt_price(float(pos['current_sl']))}</b>  <i>(Move SL to breakeven)</i>"),
                                fmt_row("Runner", f"{(1.0-partial_tp_pct)*100:.0f}% trailing 10D Low ({fmt_price(dc_now)})"),
                            ]
                        ),
                        None,
                    )
                )

            dc_low = exit_dc_lookup.get(sym, {}).get(ts)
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
            tot_trd = int(state["stats"]["total_trades"])
            wr = (int(state["stats"]["wins"]) / tot_trd * 100.0) if tot_trd > 0 else 0.0
            reason_nice = EXIT_REASON_LABELS.get(exit_reason, exit_reason)
            alerts.append(
                (
                    "\n".join(
                        [
                            f"<b>POSITION CLOSED</b>  |  <b>{html.escape(sym)}</b>  <code>{r_mult:+.2f}R</code>",
                            f"<i>{fmt_myt(ts)}  •  {html.escape(reason_nice)}</i>",
                            "",
                            fmt_row("Result", f"<b>{fmt_usd_signed(net_pnl)}</b>  <i>(Fees ${float(pos['total_fees']):.2f})</i>"),
                            fmt_row("Price", f"{fmt_price(float(pos['entry_price']))} -> {fmt_price(final_exit_px)}"),
                            fmt_row("Equity", f"${eq_now:.2f}  <i>({tot_trd} closed  |  {wr:.1f}% WR)</i>"),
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
        pend["bars_waited"] = int(pend["bars_waited"]) + 1
        entry_fee_rate = maker_fee if use_maker else taker_fee
        stop_loss = float(pend["stop_loss"])

        # Gap-down guard: cancel limit order if bar opens already at or below hard stop
        if b["open"] <= stop_loss:
            alerts.append(
                (
                    "\n".join(
                        [
                            f"<b>LIMIT CANCELED</b>  |  <b>{html.escape(sym)}</b>",
                            f"<i>{fmt_myt(ts)}</i>",
                            "",
                            fmt_row("Reason", f"Opened below hard stop ({fmt_price(b['open'])} &lt;= {fmt_price(stop_loss)})"),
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
            if b["low"] <= limit_px:
                fill_price = min(b["open"], limit_px)
                filled = True
        else:
            fill_price = b["open"] * (1.0 + slippage)
            filled = True

        if filled and sym not in open_positions:
            eq = compute_equity(state, prices_at_ts)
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
                            (
                                "\n".join(
                                    [
                                        f"<b>POSITION CLOSED</b>  |  <b>{html.escape(sym)}</b>  <code>{r_mult:+.2f}R</code>",
                                        f"<i>{fmt_myt(ts)}  •  Same-Bar Stop-Loss</i>",
                                        "",
                                        fmt_row("Result", f"<b>{fmt_usd_signed(net)}</b>  <i>(Fees ${tot_fees:.2f})</i>"),
                                        fmt_row("Price", f"{fmt_price(fill_price)} -> {fmt_price(sl_px)}"),
                                        fmt_row("Equity", f"${eq_now:.2f}"),
                                    ]
                                ),
                                None,
                            )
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
                        dc_now = exit_dc_lookup.get(sym, {}).get(ts)
                        alerts.append(
                            (
                                "\n".join(
                                    [
                                        f"<b>ORDER FILLED</b>  |  <b>{html.escape(sym)}</b>  <code>PAPER</code>",
                                        f"<i>{fmt_myt(ts)}  •  Slot {len(open_positions)}/{max_open_positions}</i>",
                                        "",
                                        fmt_row("Entry", f"<b>{fmt_price(fill_price)}</b>"),
                                        fmt_row("Size", f"${notional:.2f}  <i>(Risk ${actual_risk_usd:.2f})</i>"),
                                        fmt_row("Hard Stop", f"{fmt_price(stop_loss)}  <i>(-{stop_dist_pct*100:.2f}%)</i>"),
                                        fmt_row("TP1 (25%)", f"{fmt_price(tp1_price)}  <i>(+{be_trigger_r:.1f}R Maker)</i>"),
                                        fmt_row("10D Low", f"{fmt_price(dc_now)}"),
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
                            f"<b>LIMIT EXPIRED</b>  |  <b>{html.escape(sym)}</b>",
                            f"<i>{fmt_myt(ts)}</i>",
                            "",
                            fmt_row("Limit Px", f"{fmt_price(float(pend['limit_price']))}  <i>(Unfilled after {limit_expiry_bars*4}h — canceled)</i>"),
                        ]
                    ),
                    None,
                )
            )
            del pending_orders[sym]

    # 3. Queue new V3-A Breakout signals (respecting open + pending slot capacity)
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
        if len(open_positions) + len(pending_orders) >= max_open_positions:
            break
        limit_px = sig.entry_ref * (1.0 - limit_discount)
        if limit_px <= sig.stop_loss:
            continue
        stop_dist_pct = (limit_px - sig.stop_loss) / limit_px
        tp1_est = limit_px + be_trigger_r * (limit_px - sig.stop_loss)
        dc_now = exit_dc_lookup.get(sym, {}).get(ts)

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

        caption_html = "\n".join(
            [
                f"<b>BREAKOUT SIGNAL</b>  |  <b>{html.escape(sym)}</b>  <code>4H</code>",
                f"<i>{fmt_myt(ts)}  •  Score {sig.confluence_score}/100</i>",
                "",
                "<b>ACTION PLAN</b>  <i>(Hata MY Maker)</i>",
                fmt_row("Limit Buy", f"<b>{fmt_price(limit_px)}</b>  <i>(-{limit_discount*100:.2f}%, valid {limit_expiry_bars*4}h)</i>"),
                fmt_row("Hard Stop", f"{fmt_price(sig.stop_loss)}  <i>(-{stop_dist_pct*100:.2f}%, 2.5x ATR)</i>"),
                fmt_row("TP1 (25%)", f"{fmt_price(tp1_est)}  <i>(+{be_trigger_r:.1f}R -> Move SL to BE)</i>"),
                fmt_row("Trail 75%", f"4H close &lt; 10D Low ({fmt_price(dc_now)})"),
                "",
                "<b>DATA PROOF</b>",
                fmt_row("20D High", f"{fmt_price(sig.breakout_level)} -> {fmt_price(sig.entry_ref)}"),
                fmt_row("30D VAH", f"{fmt_price(sig.vp_vah)}  <i>(POC {fmt_price(sig.vp_poc)})</i>"),
                fmt_row("7D VWAP", f"{fmt_price(sig.rolling_vwap)}  <i>(Rising)</i>"),
                fmt_row("Flow", f"{sig.vol_ratio:.2f}x Vol  |  Close {sig.close_pos*100:.0f}%  |  ATR {sig.atr_pct*100:.2f}%"),
            ]
        )

        chart_png: bytes | None = None
        if render_trade_snapshot is not None and sym in bars_4h_by_sym:
            try:
                end_idx = sig.bar_index + 1
                chart_png = render_trade_snapshot(
                    symbol=sym,
                    side="LONG",
                    bars=bars_4h_by_sym[sym][:end_idx],
                    rvwap_series=rvwap_by_sym.get(sym, [])[:end_idx],
                    vol_ma_series=vol_ma_by_sym.get(sym, [])[:end_idx],
                    entry_limit=limit_px,
                    stop_loss=sig.stop_loss,
                    tp1_price=tp1_est,
                    breakout_level=sig.breakout_level,
                    vp_edge_price=sig.vp_vah,
                    vp_edge_label="30D VAH",
                    confluence_score=sig.confluence_score,
                    signal_close_ms=ts,
                    strategy_label="V3-A SPOT · HATA MY MAKER",
                    be_trigger_r=be_trigger_r,
                )
            except Exception:
                chart_png = None

        alerts.append((caption_html, chart_png))

    update_drawdown_stats(state, prices_at_ts)
    return alerts


def build_heartbeat_message(
    latest_ts: int,
    btc_1d_bars: list[dict],
    bars_4h_by_sym: dict[str, list[dict]],
    exit_dc_lookup: dict[str, dict[int, float | None]],
    state: dict[str, Any],
    cfg: dict[str, Any],
    fetch_warnings: list[str] | None = None,
) -> str:
    strat = cfg["strategy"]
    exec_cfg = cfg["execution_sim"]
    symbols = [s for s in cfg["data"]["symbols"] if s in bars_4h_by_sym and bars_4h_by_sym[s]]
    entry_dc_bars = int(strat.get("entry_donchian_bars", 120))
    max_pos = int(exec_cfg.get("max_open_positions", 3))

    btc_closes = [b["close"] for b in btc_1d_bars]
    btc_ema50_list = compute_ema(btc_closes, int(strat.get("macro_fast_ema_period", 50)))
    btc_ema200_list = compute_ema(btc_closes, int(strat["macro_ema_period"]))
    btc_ema50 = btc_ema50_list[-1] if btc_ema50_list else None
    btc_ema200 = btc_ema200_list[-1] if btc_ema200_list else None
    btc_close = btc_closes[-1]

    risk_on = bool(
        btc_ema50 is not None
        and btc_ema200 is not None
        and btc_close > btc_ema50
        and btc_close > btc_ema200
    )
    regime_badge = "RISK-ON" if risk_on else "RISK-OFF"
    status_note = (
        f"Scanning {len(symbols)} coins for 20D breakouts above 30D VAH."
        if risk_on
        else "100% cash until BTC daily closes above both EMAs."
    )
    d50 = f"({((btc_close - btc_ema50) / btc_ema50 * 100.0):+.2f}%)" if (btc_ema50 and btc_ema50 > 0) else ""
    d200 = f"({((btc_close - btc_ema200) / btc_ema200 * 100.0):+.2f}%)" if (btc_ema200 and btc_ema200 > 0) else ""

    latest_prices = {sym: bars_4h_by_sym[sym][-1]["close"] for sym in symbols}
    eq = compute_equity(state, latest_prices)
    init_cap = float(state["initial_capital_usd"])
    tot_ret = ((eq - init_cap) / init_cap) * 100.0 if init_cap > 0 else 0.0
    st = state["stats"]
    tot_trd = int(st["total_trades"])
    trd_word = "trade" if tot_trd == 1 else "trades"
    wr = (int(st["wins"]) / tot_trd * 100.0) if tot_trd > 0 else 0.0

    lines = [
        f"<b>V3-A DAILY BRIEF</b>  |  <code>{regime_badge}</code>",
        f"<i>{fmt_myt(latest_ts)}</i>",
        "",
        "<b>BTC MACRO GATE</b>",
        fmt_row("Close", f"<b>{fmt_price(btc_close)}</b>", 8),
        fmt_row("50 EMA", f"{fmt_price(btc_ema50)}  <i>{d50}</i>", 8),
        fmt_row("200 EMA", f"{fmt_price(btc_ema200)}  <i>{d200}</i>", 8),
        f"<i>{status_note}</i>",
        "",
        "<b>PAPER PORTFOLIO</b>  <i>(Hata MY Maker)</i>",
        fmt_row("Equity", f"<b>${eq:.2f}</b>  <i>({tot_ret:+.2f}%)</i>", 8),
        fmt_row("Cash", f"${float(state['cash_usd']):.2f}  |  Open {len(state['open_positions'])}/{max_pos}  |  Pending {len(state['pending_orders'])}", 8),
        fmt_row("Record", f"{tot_trd} {trd_word}  |  {wr:.1f}% WR  |  {float(st['max_drawdown_pct']):.2f}% Max DD", 8),
    ]

    if state["open_positions"]:
        lines.append("")
        lines.append("<b>OPEN POSITIONS</b>")
        for sym, pos in state["open_positions"].items():
            px = latest_prices.get(sym, float(pos["entry_price"]))
            entry = float(pos["entry_price"])
            unr_pct = ((px - entry) / entry * 100.0) if entry > 0 else 0.0
            dc_low = exit_dc_lookup.get(sym, {}).get(latest_ts)
            stage = "BE 75%" if pos["be_armed"] else "100%"
            lines.append(
                fmt_row(
                    sym,
                    f"{fmt_price(px)} ({unr_pct:+.2f}%)  |  {stage}  |  SL {fmt_price(float(pos['current_sl']))}  |  10D {fmt_price(dc_low)}",
                    8,
                )
            )

    proximity: list[tuple[float, str, float, float]] = []
    for sym in symbols:
        b4 = bars_4h_by_sym[sym]
        dc_list = compute_donchian_high(b4, entry_dc_bars)
        dc_h = dc_list[-1] if dc_list else None
        if dc_h and dc_h > 0:
            px = b4[-1]["close"]
            dist_pct = ((px - dc_h) / dc_h) * 100.0
            proximity.append((dist_pct, sym, px, dc_h))
    proximity.sort(reverse=True)
    if proximity:
        lines.append("")
        lines.append("<b>BREAKOUT RADAR (20D HIGH)</b>")
        for dist_pct, sym, px, dc_h in proximity[:3]:
            lines.append(
                fmt_row(sym, f"{dist_pct:+.2f}%  <i>({fmt_price(px)} vs {fmt_price(dc_h)})</i>", 8)
            )

    if fetch_warnings:
        lines.append("")
        lines.append("<b>DATA WARNINGS</b>")
        for w in fetch_warnings[:5]:
            lines.append(f"• {html.escape(w)}")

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
    rvwap_bars = int(strat_cfg.get("rolling_vwap_bars", 42))
    vol_ma_period = int(strat_cfg.get("vol_ma_period", 20))

    primary_key = exec_cfg.get("primary_fee_profile", "hata_my_tier1")
    fee_profile = exec_cfg["exchange_fee_profiles"][primary_key]
    leader_sym = strat_cfg.get("leader_symbol", "BTCUSDT")

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

    bars_4h_by_sym: dict[str, list[dict]] = {}
    bars_1d_by_sym: dict[str, list[dict]] = {}
    bar_lookup: dict[str, dict[int, dict]] = {}
    exit_dc_lookup: dict[str, dict[int, float | None]] = {}
    rvwap_by_sym: dict[str, list[float | None]] = {}
    vol_ma_by_sym: dict[str, list[float | None]] = {}
    fetch_warnings: list[str] = []

    for sym in symbols:
        try:
            b4 = fetch_recent_closed_klines(base_url, sym, exec_interval, fetch_4h, now_ms)
            b1 = fetch_recent_closed_klines(base_url, sym, macro_interval, fetch_1d, now_ms)
            if len(b4) < 200 or len(b1) < 210:
                raise RuntimeError(f"Insufficient closed candles: 4h={len(b4)}, 1d={len(b1)}")
            bars_4h_by_sym[sym] = b4
            bars_1d_by_sym[sym] = b1
            bar_lookup[sym] = {b["close_time"]: b for b in b4}
            dc_lows = compute_donchian_low(b4, exit_dc_bars)
            exit_dc_lookup[sym] = {b4[idx]["close_time"]: dc_lows[idx] for idx in range(len(b4))}
            rv_raw = compute_rolling_vwap(b4, rvwap_bars)
            rvwap_by_sym[sym] = [item["rolling_vwap"] if item is not None else None for item in rv_raw]
            vol_ma_by_sym[sym] = compute_volume_ma(b4, vol_ma_period)
        except Exception as exc:
            if sym == leader_sym:
                raise RuntimeError(f"Leader symbol {leader_sym} data unavailable: {exc}") from None
            fetch_warnings.append(f"{sym}: skipped ({str(exc)[:80]})")
        time.sleep(0.08)

    active_symbols = [s for s in symbols if s in bars_4h_by_sym]
    latest_4h_ts = bars_4h_by_sym[leader_sym][-1]["close_time"]

    state = load_state(state_path, initial_cap, strategy_tag)
    last_proc = int(state.get("last_processed_4h_close_ms", 0))

    btc_timestamps = [b["close_time"] for b in bars_4h_by_sym[leader_sym]]
    if last_proc == 0:
        to_process = [latest_4h_ts]
    else:
        to_process = [t for t in btc_timestamps if t > last_proc][-6:]

    sent_count = 0
    if to_process:
        eval_start_ms = to_process[0]
        leader_series = None
        if bool(strat_cfg.get("btc_leader_filter", True)):
            leader_series = build_btc_daily_regime(
                bars_1d_by_sym[leader_sym],
                macro_ema_period=int(strat_cfg["macro_ema_period"]),
                fast_ema_period=int(strat_cfg.get("macro_fast_ema_period", 50)),
            )

        signals_by_sym_time: dict[tuple[str, int], TradeSignal] = {}
        for sym in active_symbols:
            sigs = generate_signals(
                sym,
                bars_4h_by_sym[sym],
                bars_1d_by_sym[sym],
                cfg,
                eval_start_ms,
                leader_regime_series=leader_series,
            )
            for s in sigs:
                if s.side == "LONG":
                    signals_by_sym_time[(sym, s.close_time)] = s

        for ts in to_process:
            bar_alerts = process_4h_bar(
                ts,
                active_symbols,
                bars_4h_by_sym,
                bar_lookup,
                exit_dc_lookup,
                rvwap_by_sym,
                vol_ma_by_sym,
                signals_by_sym_time,
                state,
                trade_log_path,
                exec_cfg,
                fee_profile,
            )
            state["last_processed_4h_close_ms"] = ts
            # Persist state BEFORE Telegram delivery so a transient outage never double-books trades
            if not dry_run:
                save_state(state_path, state)
            for msg, photo_bytes in bar_alerts:
                if photo_bytes:
                    send_telegram_photo(photo_bytes, msg, dry_run=dry_run)
                else:
                    send_telegram(msg, dry_run=dry_run)
                sent_count += 1
                if not dry_run:
                    time.sleep(0.4)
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
            fetch_warnings=fetch_warnings,
        )
        send_telegram(hb, dry_run=dry_run)
        sent_count += 1
        if not dry_run:
            state["last_heartbeat_date_utc"] = today_utc
            save_state(state_path, state)

    if not dry_run:
        print(f"Scanner complete. State saved -> {state_path} | Alerts sent: {sent_count}")
    else:
        print(f"Dry-run complete (state NOT written). Alerts previewed: {sent_count}")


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
        safe_err = redact_secrets(str(exc))
        if not args.dry_run:
            try:
                now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
                err_msg = "\n".join(
                    [
                        "<b>SCANNER ERROR</b>",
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
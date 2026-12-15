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
    from src.paper_state_v4 import (
        compute_equity,
        compute_liq_price,
        load_state,
        ms_to_iso,
        prune_expired_cooldowns,
        record_closed_trade,
        save_state,
        unrealized_pnl,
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
    from paper_state_v4 import (
        compute_equity,
        compute_liq_price,
        load_state,
        ms_to_iso,
        prune_expired_cooldowns,
        record_closed_trade,
        save_state,
        unrealized_pnl,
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
CONFIG_PATH = ROOT_DIR / "config.json"

TELEGRAM_MAX_LEN = 4000
EXIT_REASON_LABELS = {
    "STOP_LOSS": "Hard Stop-Loss",
    "SAME_BAR_STOP_LOSS": "Same-Bar Stop-Loss",
    "BE_STOP": "Breakeven Stop (100%)",
    "LIQUIDATION": "Isolated Liquidation",
    "SAME_BAR_LIQUIDATION": "Same-Bar Liquidation",
    "TP1_25_THEN_BE_STOP": "TP1 + Breakeven Stop",
    "TP1_25_THEN_DC10_TRAIL": "TP1 + 10D Low Trail Exit",
    "TP1_25_THEN_DC7_TRAIL": "TP1 + 7D High Trail Exit",
    "DONCHIAN_10D_TRAIL": "10D Low Trail Exit",
    "DONCHIAN_7D_TRAIL": "7D High Trail Exit",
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
        print(f"\n--- [{mode} V4 TELEGRAM MESSAGE] ---\n{preview}\n------------------------------------")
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
        print(f"\n--- [{mode} V4 TELEGRAM PHOTO ({kb:.1f} KB) + CAPTION] ---\n{preview}\n------------------------------------------------------")
        return

    url = f"https://api.telegram.org/bot{token}/sendPhoto"
    for attempt in range(4):
        data: dict[str, Any] = {
            "chat_id": chat_id,
            "caption": safe_caption if active_mode else strip_html_tags(safe_caption),
        }
        if active_mode:
            data["parse_mode"] = active_mode
        files = {"photo": ("v4_trade_idea.png", image_bytes, "image/png")}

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

        # Fall back to text alert so a trade signal is never silently dropped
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


def _fetch_hyperliquid_funding_8h(symbol: str, now_ms: int) -> list[dict]:
    """
    Fetches hourly Hyperliquid perp funding via public /info API (no US geo-block)
    and sums completed 8H windows (00:00, 08:00, 16:00 UTC) so crowding thresholds
    and 8H bar settlements match the backtester 1-to-1.
    """
    base = symbol[:-4] if symbol.endswith("USDT") else symbol
    hour_ms = 3_600_000
    bucket_ms = 8 * hour_ms
    start_ms = now_ms - 15 * 86_400_000  # ~360 hourly rows (< 500 API cap)

    resp = requests.post(
        "https://api.hyperliquid.xyz/info",
        json={"type": "fundingHistory", "coin": base, "startTime": start_ms},
        timeout=15,
    )
    if not resp.ok:
        raise RuntimeError(f"Hyperliquid HTTP {resp.status_code}")

    raw = resp.json()
    if not isinstance(raw, list) or not raw:
        raise RuntimeError("Hyperliquid returned empty funding list")

    cutoff_ms = now_ms - 1000
    hourly: dict[int, float] = {}
    for row in raw:
        try:
            ft = int(row["time"])
            fr = float(row["fundingRate"])
        except (KeyError, TypeError, ValueError):
            continue
        if not math.isfinite(fr):
            continue
        t_hr = int(round(ft / hour_ms) * hour_ms)
        if t_hr <= cutoff_ms:
            hourly[t_hr] = fr

    buckets: dict[int, list[float]] = {}
    for t_hr, fr in sorted(hourly.items()):
        b_ts = ((t_hr - 1) // bucket_ms + 1) * bucket_ms
        if b_ts <= cutoff_ms:
            buckets.setdefault(b_ts, []).append(fr)

    rows = [
        {"funding_time": b_ts, "funding_rate": sum(rates)}
        for b_ts, rates in sorted(buckets.items())
        if len(rates) >= 6
    ]
    if not rows:
        raise RuntimeError("Hyperliquid yielded 0 completed 8H buckets")
    return rows


def _fetch_okx_funding_8h(symbol: str, limit: int, now_ms: int) -> list[dict]:
    """Fetches native 8H USDT-SWAP funding history from OKX public API."""
    base = symbol[:-4] if symbol.endswith("USDT") else symbol
    inst_id = f"{base}-USDT-SWAP"
    resp = requests.get(
        "https://www.okx.com/api/v5/public/funding-rate-history",
        params={"instId": inst_id, "limit": min(limit, 100)},
        timeout=15,
    )
    if not resp.ok:
        raise RuntimeError(f"OKX HTTP {resp.status_code}")

    body = resp.json()
    if not isinstance(body, dict) or body.get("code") != "0":
        raise RuntimeError(f"OKX API error: {str(body)[:120]}")

    cutoff_ms = now_ms - 1000
    deduped: dict[int, dict] = {}
    for row in body.get("data", []):
        try:
            ft = int(row["fundingTime"])
            fr_raw = row.get("realizedRate") or row.get("fundingRate")
            fr = float(fr_raw)
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(fr) and ft <= cutoff_ms:
            deduped[ft] = {"funding_time": ft, "funding_rate": fr}

    if not deduped:
        raise RuntimeError("OKX returned 0 settled funding rows")
    return [deduped[k] for k in sorted(deduped.keys())]


def _fetch_binance_funding_8h(
    futures_base_url: str,
    symbol: str,
    limit: int,
    now_ms: int,
) -> list[dict]:
    """Fetches native 8H funding from Binance USD-M Futures (fails fast on HTTP 451/403)."""
    endpoint = f"{futures_base_url.rstrip('/')}/fapi/v1/fundingRate"
    resp = requests.get(
        endpoint,
        params={"symbol": symbol, "limit": min(limit, 1000)},
        timeout=15,
    )
    if not resp.ok:
        raise RuntimeError(f"Binance HTTP {resp.status_code}")

    raw = resp.json()
    if not isinstance(raw, list) or not raw:
        raise RuntimeError("Binance returned empty funding list")

    cutoff_ms = now_ms - 1000
    deduped: dict[int, dict] = {}
    for row in raw:
        try:
            ft = int(row["fundingTime"])
            fr = float(row["fundingRate"])
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(fr) and ft <= cutoff_ms:
            deduped[ft] = {"funding_time": ft, "funding_rate": fr}

    return [deduped[k] for k in sorted(deduped.keys())]


def fetch_recent_funding_rates(
    futures_base_url: str,
    symbol: str,
    limit: int,
    now_ms: int,
) -> list[dict]:
    """
    Fetches strictly settled 8H funding rates with automatic venue fallback:
    Hyperliquid (native 1H summed to 8H) -> OKX (native 8H) -> Binance USD-M (native 8H).
    """
    errors: list[str] = []
    providers = (
        ("Hyperliquid", lambda: _fetch_hyperliquid_funding_8h(symbol, now_ms)),
        ("OKX", lambda: _fetch_okx_funding_8h(symbol, limit, now_ms)),
        ("Binance", lambda: _fetch_binance_funding_8h(futures_base_url, symbol, limit, now_ms)),
    )
    for name, fn in providers:
        for attempt in range(2):
            try:
                rows = fn()
                if rows:
                    return rows[-limit:]
            except Exception as exc:
                msg = str(exc)
                if "451" in msg or "403" in msg or attempt == 1:
                    errors.append(f"{name}: {msg[:40]}")
                    break
                time.sleep(1.0)
    raise RuntimeError(" | ".join(errors))


def fetch_hyperliquid_mids(symbols: list[str]) -> dict[str, float]:
    """Fetches live Hyperliquid perp mid-prices in a single public /info allMids call."""
    try:
        resp = requests.post(
            "https://api.hyperliquid.xyz/info",
            json={"type": "allMids"},
            timeout=10,
        )
        if not resp.ok:
            return {}
        raw = resp.json()
        if not isinstance(raw, dict):
            return {}
    except Exception:
        return {}

    mids: dict[str, float] = {}
    for sym in symbols:
        base = sym[:-4] if sym.endswith("USDT") else sym
        val = raw.get(base)
        if val is None:
            continue
        try:
            px = float(val)
            if math.isfinite(px) and px > 0:
                mids[sym] = px
        except (TypeError, ValueError):
            continue
    return mids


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
    long_exit_dc_lookup: dict[str, dict[int, float | None]],
    short_exit_dc_lookup: dict[str, dict[int, float | None]],
    rvwap_by_sym: dict[str, list[float | None]],
    vol_ma_by_sym: dict[str, list[float | None]],
    funding_by_bar: dict[str, dict[int, list[float]]],
    signals_by_sym_time: dict[tuple[str, int], TradeSignal],
    state: dict[str, Any],
    trade_log_path: Path,
    exec_cfg: dict[str, Any],
    strat_cfg: dict[str, Any],
    fee_profile: dict[str, Any],
    hl_mids: dict[str, float] | None = None,
    latest_funding_8h: dict[str, float] | None = None,
) -> list[tuple[str, bytes | None]]:
    """
    Processes a single strictly closed 4H bar using frozen V4 Run 013 L/S Maker rules.
    Order: FUNDING_AT_OPEN -> LIQUIDATION -> HARD_OR_BE_STOP -> PARTIAL_TP1 -> DONCHIAN_TRAIL.
    """
    alerts: list[tuple[str, bytes | None]] = []

    min_order_usd = float(exec_cfg.get("min_order_usd", 10.0))
    use_maker = exec_cfg.get("primary_entry_mode", "maker_limit") == "maker_limit"
    entry_mode_str = "MAKER_LIMIT" if use_maker else "MARKET_OPEN"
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
    short_be_r = float(exec_cfg.get("short_breakeven_trigger_r", 2.0))
    short_partial_pct = float(exec_cfg.get("short_partial_tp_pct", 0.25))

    long_atr_mult = float(strat_cfg.get("long_atr_stop_multiplier", 2.5))
    short_atr_mult = float(strat_cfg.get("short_atr_stop_multiplier", 2.0))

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

    # 1. Manage existing open positions
    for sym in list(open_positions.keys()):
        b = bar_lookup.get(sym, {}).get(ts)
        if b is None:
            continue
        pos = open_positions[sym]
        side = str(pos.get("side", "LONG"))

        # Settle any 8H funding events falling inside this bar's window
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
            if pos["be_armed"]:
                if pos.get("partial_taken", True):
                    pct_tag = int(round((long_partial_pct if side == "LONG" else short_partial_pct) * 100))
                    exit_reason = f"TP1_{pct_tag}_THEN_BE_STOP"
                else:
                    exit_reason = "BE_STOP"
            else:
                exit_reason = "STOP_LOSS"

        else:
            tp1_px = float(pos["tp1_price"])
            hit_tp1 = (b["high"] >= tp1_px) if side == "LONG" else (b["low"] <= tp1_px)
            if not pos["be_armed"] and hit_tp1:
                partial_pct = long_partial_pct if side == "LONG" else short_partial_pct
                be_r = long_be_r if side == "LONG" else short_be_r
                rem_qty = float(pos["remaining_qty"])
                partial_taken = False
                partial_notional = 0.0
                if partial_pct > 0.0 and rem_qty > 0:
                    qty_part = float(pos["initial_qty"]) * partial_pct
                    partial_notional = qty_part * tp1_px
                    if partial_notional >= min_order_usd:
                        frac = min(1.0, qty_part / rem_qty)
                        margin_release = float(pos["margin_locked"]) * frac
                        entry_px = float(pos["entry_price"])
                        pnl_part = (
                            (tp1_px - entry_px) * qty_part
                            if side == "LONG"
                            else (entry_px - tp1_px) * qty_part
                        )
                        fee = (qty_part * tp1_px) * maker_fee
                        state["cash_usd"] = float(state["cash_usd"]) + margin_release + pnl_part - fee
                        pos["margin_locked"] = float(pos["margin_locked"]) - margin_release
                        pos["remaining_qty"] = rem_qty - qty_part
                        pos["realized_gross"] = float(pos["realized_gross"]) + pnl_part
                        pos["total_fees"] = float(pos["total_fees"]) + fee
                        partial_taken = True

                entry_fee_ref = maker_fee if use_maker else taker_fee
                entry_px = float(pos["entry_price"])
                if side == "LONG":
                    be_px = entry_px * (1.0 + entry_fee_ref + taker_fee + slippage)
                    pos["current_sl"] = max(float(pos["current_sl"]), be_px)
                    dc_now = long_exit_dc_lookup.get(sym, {}).get(ts)
                    trail_txt = f"10D Low ({fmt_price(dc_now)})"
                else:
                    be_px = entry_px * (1.0 - entry_fee_ref - taker_fee - slippage)
                    pos["current_sl"] = min(float(pos["current_sl"]), be_px)
                    dc_now = short_exit_dc_lookup.get(sym, {}).get(ts)
                    trail_txt = f"7D High ({fmt_price(dc_now)})"

                pos["be_armed"] = True
                pos["partial_taken"] = partial_taken
                if partial_taken:
                    partial_line = fmt_row("Partial", f"Closed {partial_pct*100:.0f}% @ {fmt_price(tp1_px)} <i>(Maker)</i>")
                    runner_line = fmt_row("Runner", f"{(1.0-partial_pct)*100:.0f}% trailing {trail_txt}")
                else:
                    partial_line = fmt_row("Partial", f"Skipped <i>(${partial_notional:.2f} &lt; ${min_order_usd:.0f} min)</i>")
                    runner_line = fmt_row("Runner", f"100% trailing {trail_txt}")

                alerts.append(
                    (
                        "\n".join(
                            [
                                f"<b>V4 TP1 HIT (+{be_r:.1f}R)</b>  |  <b>{html.escape(sym)}</b>  <code>{side}</code>",
                                f"<i>{fmt_myt(ts)}</i>",
                                "",
                                partial_line,
                                fmt_row("New Stop", f"<b>{fmt_price(float(pos['current_sl']))}</b>  <i>(Move SL to breakeven)</i>"),
                                runner_line,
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
                    if side == "LONG":
                        l_tag = int(round(long_partial_pct * 100))
                        exit_reason = (
                            f"TP1_{l_tag}_THEN_DC10_TRAIL"
                            if (pos["be_armed"] and pos.get("partial_taken", True))
                            else "DONCHIAN_10D_TRAIL"
                        )
                    else:
                        s_tag = int(round(short_partial_pct * 100))
                        exit_reason = (
                            f"TP1_{s_tag}_THEN_DC7_TRAIL"
                            if (pos["be_armed"] and pos.get("partial_taken", True))
                            else "DONCHIAN_7D_TRAIL"
                        )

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
                "tp1_price": round(float(pos["tp1_price"]), 6),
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
                "vp_val": round(float(pos["vp_val"]), 6),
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
                            f"<b>V4 CLOSED ({side})</b>  |  <b>{html.escape(sym)}</b>  <code>{r_mult:+.2f}R</code>",
                            f"<i>{fmt_myt(ts)}  •  {html.escape(reason_nice)}</i>",
                            "",
                            fmt_row("Result", f"<b>{fmt_usd_signed(net_pnl)}</b>  <i>(Fees ${fees:.2f}  |  Fund {fmt_usd_signed(funding)})</i>"),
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
        side = str(pend["side"])
        pend["bars_waited"] = int(pend["bars_waited"]) + 1
        entry_fee_rate = maker_fee if use_maker else taker_fee
        stop_loss = float(pend["stop_loss"])

        # Gap guard: cancel limit order if bar opens already past hard stop
        gapped = (side == "LONG" and b["open"] <= stop_loss) or (
            side == "SHORT" and b["open"] >= stop_loss
        )
        if gapped:
            cmp_sym = "&lt;=" if side == "LONG" else "&gt;="
            alerts.append(
                (
                    "\n".join(
                        [
                            f"<b>V4 LIMIT CANCELED ({side})</b>  |  <b>{html.escape(sym)}</b>",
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

            if stop_dist_pct > 0.005 and cash >= (min_order_usd / max_leverage):
                risk_pct = long_risk_pct if side == "LONG" else short_risk_pct
                risk_usd = eq * risk_pct
                target_notional = risk_usd / stop_dist_pct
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
                    be_r = long_be_r if side == "LONG" else short_be_r
                    partial_pct = long_partial_pct if side == "LONG" else short_partial_pct
                    tp1_price = (
                        fill_price + be_r * risk_per_unit
                        if side == "LONG"
                        else fill_price - be_r * risk_per_unit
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
                            "tp1_price": round(tp1_price, 6),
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
                            "vp_val": round(float(pend["vp_val"]), 6),
                            "vp_vah": round(float(pend["vp_vah"]), 6),
                            "rolling_vwap": round(float(pend["rolling_vwap"]), 6),
                        }
                        record_closed_trade(state, trade_log_path, trade_row, prices_at_ts)
                        eq_now = compute_equity(state, prices_at_ts)
                        reason_nice = EXIT_REASON_LABELS.get(reason_code, reason_code)
                        alerts.append(
                            (
                                "\n".join(
                                    [
                                        f"<b>V4 CLOSED ({side})</b>  |  <b>{html.escape(sym)}</b>  <code>{r_mult:+.2f}R</code>",
                                        f"<i>{fmt_myt(ts)}  •  {html.escape(reason_nice)}</i>",
                                        "",
                                        fmt_row("Result", f"<b>{fmt_usd_signed(net)}</b>  <i>(Fees ${tot_fees:.2f})</i>"),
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
                            "tp1_price": tp1_price,
                            "be_armed": False,
                            "partial_taken": False,
                            "realized_gross": 0.0,
                            "total_fees": fee,
                            "total_funding": 0.0,
                            "confluence_score": int(pend["confluence_score"]),
                            "level_price": float(pend["level_price"]),
                            "vol_ratio": float(pend["vol_ratio"]),
                            "atr_pct": float(pend["atr_pct"]),
                            "vp_val": float(pend["vp_val"]),
                            "vp_vah": float(pend["vp_vah"]),
                            "rolling_vwap": float(pend["rolling_vwap"]),
                        }
                        if side == "LONG":
                            dc_now = long_exit_dc_lookup.get(sym, {}).get(ts)
                            trail_lbl = "10D Low"
                            sl_sign = "-"
                        else:
                            dc_now = short_exit_dc_lookup.get(sym, {}).get(ts)
                            trail_lbl = "7D High"
                            sl_sign = "+"

                        tp1_val_est = (qty * partial_pct) * tp1_price
                        if tp1_val_est < min_order_usd:
                            tp1_fill_line = fmt_row("TP1 (BE)", f"{fmt_price(tp1_price)}  <i>(+{be_r:.1f}R -> SL to BE; &lt;${min_order_usd:.0f} min)</i>")
                        else:
                            tp1_fill_line = fmt_row(f"TP1 ({partial_pct*100:.0f}%)", f"{fmt_price(tp1_price)}  <i>(+{be_r:.1f}R Maker)</i>")

                        alerts.append(
                            (
                                "\n".join(
                                    [
                                        f"<b>V4 FILLED ({side})</b>  |  <b>{html.escape(sym)}</b>  <code>PAPER PERP</code>",
                                        f"<i>{fmt_myt(ts)}  •  Slot {len(open_positions)}/{max_open_positions}  •  {max_leverage:.1f}x Isolated</i>",
                                        "",
                                        fmt_row("Entry", f"<b>{fmt_price(fill_price)}</b>"),
                                        fmt_row("Size", f"${notional:.2f}  <i>(Margin ${margin_locked:.2f}  |  Risk ${actual_risk_usd:.2f})</i>"),
                                        fmt_row("Hard Stop", f"{fmt_price(stop_loss)}  <i>({sl_sign}{stop_dist_pct*100:.2f}%)</i>"),
                                        tp1_fill_line,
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
                            f"<b>V4 LIMIT EXPIRED ({side})</b>  |  <b>{html.escape(sym)}</b>",
                            f"<i>{fmt_myt(ts)}</i>",
                            "",
                            fmt_row("Limit Px", f"{fmt_price(float(pend['limit_price']))}  <i>(Unfilled after {limit_expiry_bars*4}h — canceled)</i>"),
                        ]
                    ),
                    None,
                )
            )
            del pending_orders[sym]

    # 3. Queue new V4 Breakout/Breakdown signals (respecting open + pending slot capacity)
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

        side = sig.side
        if side == "LONG":
            limit_px = sig.entry_ref * (1.0 - limit_discount)
            if limit_px <= sig.stop_loss:
                continue
            stop_dist_pct = (limit_px - sig.stop_loss) / limit_px
            be_r = long_be_r
            partial_pct = long_partial_pct
            tp1_est = limit_px + be_r * (limit_px - sig.stop_loss)
            dc_now = long_exit_dc_lookup.get(sym, {}).get(ts)
            header_title = "V4 LONG BREAKOUT"
            order_lbl = "Limit Buy"
            disc_txt = f"-{limit_discount*100:.2f}%"
            sl_txt = f"-{stop_dist_pct*100:.2f}%, {long_atr_mult:.1f}x ATR"
            trail_txt = f"4H close &lt; 10D Low ({fmt_price(dc_now)})"
            lvl_lbl = "20D High"
            vp_lbl = "30D VAH"
            vp_val_txt = fmt_price(sig.vp_vah)
            vwap_dir = "Rising"
        else:
            limit_px = sig.entry_ref * (1.0 + limit_discount)
            if limit_px >= sig.stop_loss:
                continue
            stop_dist_pct = (sig.stop_loss - limit_px) / limit_px
            be_r = short_be_r
            partial_pct = short_partial_pct
            tp1_est = limit_px - be_r * (sig.stop_loss - limit_px)
            dc_now = short_exit_dc_lookup.get(sym, {}).get(ts)
            header_title = "V4 SHORT BREAKDOWN"
            order_lbl = "Limit Sell"
            disc_txt = f"+{limit_discount*100:.2f}%"
            sl_txt = f"+{stop_dist_pct*100:.2f}%, {short_atr_mult:.1f}x ATR"
            trail_txt = f"4H close &gt; 7D High ({fmt_price(dc_now)})"
            lvl_lbl = "20D Low"
            vp_lbl = "30D VAL"
            vp_val_txt = fmt_price(sig.vp_val)
            vwap_dir = "Falling"

        pending_orders[sym] = {
            "side": side,
            "playbook": sig.playbook,
            "signal_time_ms": ts,
            "entry_ref": sig.entry_ref,
            "limit_price": limit_px,
            "stop_loss": sig.stop_loss,
            "confluence_score": sig.confluence_score,
            "level_price": sig.level_price,
            "vol_ratio": sig.vol_ratio,
            "atr_pct": round(sig.atr_pct * 100.0, 2),
            "vp_val": sig.vp_val,
            "vp_vah": sig.vp_vah,
            "rolling_vwap": sig.rolling_vwap,
            "bars_waited": 0,
        }

        eq_est = compute_equity(state, prices_at_ts)
        risk_pct_est = long_risk_pct if side == "LONG" else short_risk_pct
        est_notional = min(
            (eq_est * risk_pct_est) / max(stop_dist_pct, 1e-6),
            eq_est * max_pos_eq_pct * max_leverage,
        )
        est_tp1_val = (est_notional / limit_px) * partial_pct * tp1_est if limit_px > 0 else 0.0
        if est_tp1_val < min_order_usd:
            tp1_sig_line = fmt_row("TP1 (BE)", f"{fmt_price(tp1_est)}  <i>(+{be_r:.1f}R -> SL to BE; 25% &lt; ${min_order_usd:.0f} min)</i>")
            trail_sig_line = fmt_row("Trail 100%", trail_txt)
        else:
            tp1_sig_line = fmt_row(f"TP1 ({partial_pct*100:.0f}%)", f"{fmt_price(tp1_est)}  <i>(+{be_r:.1f}R -> Move SL to BE)</i>")
            trail_sig_line = fmt_row(f"Trail {(1.0-partial_pct)*100:.0f}%", trail_txt)

        action_lines = [
            f"<b>ACTION PLAN</b>  <i>({html.escape(fee_profile['label'].split('(')[0].strip())} Maker, {max_leverage:.1f}x Iso)</i>",
            fmt_row(order_lbl, f"<b>{fmt_price(limit_px)}</b>  <i>({disc_txt}, valid {limit_expiry_bars*4}h)</i>"),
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
                tp1_sig_line,
                trail_sig_line,
            ]
        )

        proof_lines = [
            "<b>DATA PROOF</b>",
            fmt_row(lvl_lbl, f"{fmt_price(sig.breakout_level)} -> {fmt_price(sig.entry_ref)}"),
            fmt_row(vp_lbl, f"{vp_val_txt}  <i>(POC {fmt_price(sig.vp_poc)})</i>"),
            fmt_row("7D VWAP", f"{fmt_price(sig.rolling_vwap)}  <i>({vwap_dir})</i>"),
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
                f"<b>{header_title}</b>  |  <b>{html.escape(sym)}</b>  <code>4H PERP</code>",
                f"<i>{fmt_myt(ts)}  •  Score {sig.confluence_score}/100</i>",
                "",
                *action_lines,
                "",
                *proof_lines,
            ]
        )

        chart_png: bytes | None = None
        if render_trade_snapshot is not None and sym in bars_4h_by_sym:
            try:
                end_idx = sig.bar_index + 1
                chart_png = render_trade_snapshot(
                    symbol=sym,
                    side=side,
                    bars=bars_4h_by_sym[sym][:end_idx],
                    rvwap_series=rvwap_by_sym.get(sym, [])[:end_idx],
                    vol_ma_series=vol_ma_by_sym.get(sym, [])[:end_idx],
                    entry_limit=limit_px,
                    stop_loss=sig.stop_loss,
                    tp1_price=tp1_est,
                    breakout_level=sig.breakout_level,
                    vp_edge_price=sig.vp_vah if side == "LONG" else sig.vp_val,
                    vp_edge_label=vp_lbl,
                    confluence_score=sig.confluence_score,
                    signal_close_ms=ts,
                    strategy_label=f"V4 PERP L/S · {max_leverage:.1f}x ISOLATED",
                    be_trigger_r=be_r,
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
    long_exit_dc_lookup: dict[str, dict[int, float | None]],
    short_exit_dc_lookup: dict[str, dict[int, float | None]],
    state: dict[str, Any],
    cfg: dict[str, Any],
    fetch_warnings: list[str] | None = None,
) -> str:
    strat = cfg["strategy"]
    exec_cfg = cfg["execution_sim"]
    symbols = [s for s in cfg["data"]["symbols"] if s in bars_4h_by_sym and bars_4h_by_sym[s]]
    entry_dc_bars = int(strat.get("entry_donchian_bars", 120))
    max_pos = int(exec_cfg.get("max_open_positions", 3))
    max_lev = float(exec_cfg.get("max_leverage", 1.0))

    btc_closes = [b["close"] for b in btc_1d_bars]
    btc_ema50_list = compute_ema(btc_closes, int(strat.get("macro_fast_ema_period", 50)))
    btc_ema200_list = compute_ema(btc_closes, int(strat["macro_ema_period"]))
    btc_ema50 = btc_ema50_list[-1] if btc_ema50_list else None
    btc_ema50_prev = btc_ema50_list[-6] if len(btc_ema50_list) >= 6 else None
    btc_ema200 = btc_ema200_list[-1] if btc_ema200_list else None
    btc_close = btc_closes[-1]

    btc_reg_series = build_btc_daily_regime(
        btc_1d_bars,
        macro_ema_period=int(strat["macro_ema_period"]),
        fast_ema_period=int(strat.get("macro_fast_ema_period", 50)),
    )
    regime_badge = btc_reg_series[-1][1] if btc_reg_series else "NEUTRAL"

    if regime_badge == "BULL":
        status_note = f"Longs unlocked: scanning {len(symbols)} coins for 20D High breakouts above 30D VAH."
    elif regime_badge == "BEAR":
        status_note = f"Shorts unlocked: scanning {len(symbols)} coins for 20D Low breakdowns below 30D VAL."
    else:
        status_note = "Neutral dead-zone between EMAs (100% cash, no new entries)."

    slope_tag = ""
    if btc_ema50 is not None and btc_ema50_prev is not None:
        slope_tag = "  |  Rising" if btc_ema50 > btc_ema50_prev else "  |  Falling"

    d50 = f"({((btc_close - btc_ema50) / btc_ema50 * 100.0):+.2f}%{slope_tag})" if (btc_ema50 and btc_ema50 > 0) else ""
    d200 = f"({((btc_close - btc_ema200) / btc_ema200 * 100.0):+.2f}%)" if (btc_ema200 and btc_ema200 > 0) else ""

    latest_prices = {sym: bars_4h_by_sym[sym][-1]["close"] for sym in symbols}
    eq = compute_equity(state, latest_prices)
    init_cap = float(state["initial_capital_usd"])
    tot_ret = ((eq - init_cap) / init_cap) * 100.0 if init_cap > 0 else 0.0
    margin_used = sum(float(p["margin_locked"]) for p in state["open_positions"].values())

    st = state["stats"]
    tot_trd = int(st["total_trades"])
    l_trd = int(st.get("long_trades", 0))
    s_trd = int(st.get("short_trades", 0))
    wr = (int(st["wins"]) / tot_trd * 100.0) if tot_trd > 0 else 0.0
    fund_tot = float(st.get("realized_funding_pnl_usd", 0.0))

    lines = [
        f"<b>V4 PERP L/S BRIEF</b>  |  <code>{regime_badge}</code>",
        f"<i>{fmt_myt(latest_ts)}</i>",
        "",
        "<b>BTC 3-STATE GATE</b>",
        fmt_row("Close", f"<b>{fmt_price(btc_close)}</b>", 8),
        fmt_row("50 EMA", f"{fmt_price(btc_ema50)}  <i>{d50}</i>", 8),
        fmt_row("200 EMA", f"{fmt_price(btc_ema200)}  <i>{d200}</i>", 8),
        f"<i>{status_note}</i>",
        "",
        f"<b>PAPER PERP PORTFOLIO</b>  <i>(Hyperliquid Maker, {max_lev:.1f}x Iso)</i>",
        fmt_row("Equity", f"<b>${eq:.2f}</b>  <i>({tot_ret:+.2f}%)</i>", 8),
        fmt_row("Margin", f"Cash ${float(state['cash_usd']):.2f}  |  Locked ${margin_used:.2f}  |  Slots {len(state['open_positions'])}/{max_pos}", 8),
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
            dc_tag = "10D" if side == "LONG" else "7D"
            if pos["be_armed"]:
                stage = "BE 75%" if pos.get("partial_taken", True) else "BE 100%"
            else:
                stage = "100%"
            lines.append(
                fmt_row(
                    sym,
                    f"<code>{side[0]}</code> {fmt_price(px)} ({unr_pct:+.2f}%)  |  {stage}  |  SL {fmt_price(float(pos['current_sl']))}  |  {dc_tag} {fmt_price(dc_lvl)}",
                    8,
                )
            )

    if regime_badge in ("BULL", "NEUTRAL"):
        long_radar: list[tuple[float, str, float, float]] = []
        for sym in symbols:
            b4 = bars_4h_by_sym[sym]
            dc_list = compute_donchian_high(b4, entry_dc_bars)
            dc_h = dc_list[-1] if dc_list else None
            if dc_h and dc_h > 0:
                px = b4[-1]["close"]
                dist_pct = ((px - dc_h) / dc_h) * 100.0
                long_radar.append((dist_pct, sym, px, dc_h))
        long_radar.sort(reverse=True)
        if long_radar:
            lines.append("")
            lines.append("<b>LONG RADAR (20D HIGH)</b>")
            limit_n = 3 if regime_badge == "BULL" else 2
            for dist_pct, sym, px, dc_h in long_radar[:limit_n]:
                lines.append(
                    fmt_row(sym, f"{dist_pct:+.2f}%  <i>({fmt_price(px)} vs {fmt_price(dc_h)})</i>", 8)
                )

    if regime_badge in ("BEAR", "NEUTRAL"):
        short_radar: list[tuple[float, str, float, float]] = []
        for sym in symbols:
            b4 = bars_4h_by_sym[sym]
            dc_list = compute_donchian_low(b4, entry_dc_bars)
            dc_l = dc_list[-1] if dc_list else None
            if dc_l and dc_l > 0:
                px = b4[-1]["close"]
                dist_pct = ((dc_l - px) / dc_l) * 100.0
                short_radar.append((dist_pct, sym, px, dc_l))
        short_radar.sort(reverse=True)
        if short_radar:
            lines.append("")
            lines.append("<b>SHORT RADAR (20D LOW)</b>")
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


def run_scanner(dry_run: bool = False, force_heartbeat: bool = False) -> None:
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

    fetch_4h = int(live_cfg.get("fetch_4h_bars", 260))
    fetch_1d = int(live_cfg.get("fetch_1d_bars", 260))
    fetch_funding = int(live_cfg.get("fetch_funding_bars", 200))
    heartbeat_hour = int(live_cfg.get("heartbeat_utc_hour", 0))
    strategy_tag = live_cfg.get("strategy_tag", "V4_RUN013_LS_PERP_FROZEN")

    state_path = ROOT_DIR / live_cfg.get("state_file", "state/paper_state_v4.json")
    trade_log_path = ROOT_DIR / live_cfg.get("trade_log_file", "state/paper_trades_v4.csv")
    initial_cap = float(exec_cfg["initial_capital_usd"])
    long_exit_dc_bars = int(exec_cfg.get("long_exit_donchian_bars", 60))
    short_exit_dc_bars = int(exec_cfg.get("short_exit_donchian_bars", 42))
    rvwap_bars = int(strat_cfg.get("rolling_vwap_bars", 42))
    vol_ma_period = int(strat_cfg.get("vol_ma_period", 20))

    primary_key = exec_cfg.get("primary_fee_profile", "hyperliquid_tier0_perp")
    fee_profile = exec_cfg["exchange_fee_profiles"][primary_key]
    leader_sym = strat_cfg.get("leader_symbol", "BTCUSDT")

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

    bars_4h_by_sym: dict[str, list[dict]] = {}
    bars_1d_by_sym: dict[str, list[dict]] = {}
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
            b4 = fetch_recent_closed_klines(base_url, sym, exec_interval, fetch_4h, now_ms)
            b1 = fetch_recent_closed_klines(base_url, sym, macro_interval, fetch_1d, now_ms)
            if len(b4) < 200 or len(b1) < 210:
                raise RuntimeError(f"Insufficient closed candles: 4h={len(b4)}, 1d={len(b1)}")

            try:
                f_rows = fetch_recent_funding_rates(futures_base_url, sym, fetch_funding, now_ms)
            except Exception as f_exc:
                f_rows = []
                fetch_warnings.append(f"{sym} funding unavailable ({str(f_exc)[:60]})")

            bars_4h_by_sym[sym] = b4
            bars_1d_by_sym[sym] = b1
            funding_by_sym[sym] = f_rows
            bar_lookup[sym] = {b["close_time"]: b for b in b4}

            dc_lows = compute_donchian_low(b4, long_exit_dc_bars)
            dc_highs = compute_donchian_high(b4, short_exit_dc_bars)
            long_exit_dc_lookup[sym] = {b4[idx]["close_time"]: dc_lows[idx] for idx in range(len(b4))}
            short_exit_dc_lookup[sym] = {b4[idx]["close_time"]: dc_highs[idx] for idx in range(len(b4))}
            rv_raw = compute_rolling_vwap(b4, rvwap_bars)
            rvwap_by_sym[sym] = [item["rolling_vwap"] if item is not None else None for item in rv_raw]
            vol_ma_by_sym[sym] = compute_volume_ma(b4, vol_ma_period)
            funding_by_bar[sym] = map_funding_to_bars(b4, f_rows)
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
        leader_regime_series = None
        if bool(strat_cfg.get("btc_leader_filter", True)):
            leader_regime_series = build_btc_daily_regime(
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
                leader_regime_series=leader_regime_series,
                funding_rows=funding_by_sym[sym],
            )
            for s in sigs:
                signals_by_sym_time[(sym, s.close_time)] = s

        hl_mids = fetch_hyperliquid_mids(active_symbols)
        latest_funding_8h = {
            sym: funding_by_sym[sym][-1]["funding_rate"]
            for sym in active_symbols
            if funding_by_sym.get(sym)
        }
        latest_batch_ts = to_process[-1]

        for ts in to_process:
            bar_alerts = process_4h_bar(
                ts,
                active_symbols,
                bars_4h_by_sym,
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
        print(f"V4: No new closed 4H bar since {ms_to_iso(last_proc)}. Skipping trade step.")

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
            long_exit_dc_lookup,
            short_exit_dc_lookup,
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
        print(f"V4 Scanner complete. State saved -> {state_path} | Alerts sent: {sent_count}")
    else:
        print(f"V4 Dry-run complete (state NOT written). Alerts previewed: {sent_count}")


def main() -> None:
    parser = argparse.ArgumentParser(description="V4 Frozen 4H L/S Perp Live Scanner & Paper Trader")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print alerts locally without sending Telegram or modifying state.",
    )
    parser.add_argument(
        "--force-heartbeat",
        action="store_true",
        help="Always emit the daily BTC 3-State Regime heartbeat.",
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
                        "<b>V4 SCANNER ERROR</b>",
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
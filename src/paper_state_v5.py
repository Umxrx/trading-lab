import csv
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

TRADE_LOG_HEADERS_V5 = [
    "side",
    "symbol",
    "playbook",
    "entry_mode",
    "entry_time",
    "exit_time",
    "entry_price",
    "stop_loss",
    "be_trigger_px",
    "exit_price",
    "notional_usd",
    "margin_usd",
    "exit_reason",
    "gross_pnl_usd",
    "fees_usd",
    "funding_pnl_usd",
    "net_pnl_usd",
    "r_multiple",
    "confluence_score",
    "level_price",
    "vol_ratio",
    "atr_pct",
    "rolling_vwap",
]


def ms_to_iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def unrealized_pnl(pos: dict[str, Any], mark_px: float) -> float:
    entry = float(pos["entry_price"])
    rem_qty = float(pos["remaining_qty"])
    if pos.get("side", "LONG") == "LONG":
        return (mark_px - entry) * rem_qty
    return (entry - mark_px) * rem_qty


def compute_liq_price(
    side: str,
    entry_price: float,
    max_leverage: float,
    maint_margin: float,
) -> float:
    if side == "LONG":
        return max(0.0, entry_price * (1.0 - (1.0 / max_leverage) + maint_margin))
    return entry_price * (1.0 + (1.0 / max_leverage) - maint_margin)


def default_state(
    initial_capital: float,
    strategy_tag: str = "V5_RUN002_30M_10USD_FROZEN",
) -> dict[str, Any]:
    cap = float(initial_capital)
    return {
        "schema_version": 3,
        "strategy_tag": strategy_tag,
        "initialized_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "last_processed_30m_close_ms": 0,
        "last_heartbeat_date_utc": "",
        "initial_capital_usd": cap,
        "net_deposits_usd": cap,
        "cash_usd": cap,
        "units": cap,
        "last_nav": 1.0,
        "cashflows": [],
        "open_positions": {},
        "pending_orders": {},
        "sl_cooldown_until": {},
        "stats": {
            "total_trades": 0,
            "long_trades": 0,
            "short_trades": 0,
            "wins": 0,
            "losses": 0,
            "liquidations": 0,
            "realized_gross_pnl_usd": 0.0,
            "total_fees_usd": 0.0,
            "realized_funding_pnl_usd": 0.0,
            "realized_net_pnl_usd": 0.0,
            "peak_nav": 1.0,
            "max_drawdown_pct": 0.0,
        },
    }


def load_state(
    state_path: Path,
    initial_capital: float,
    strategy_tag: str = "V5_RUN002_30M_10USD_FROZEN",
) -> dict[str, Any]:
    if not state_path.exists():
        return default_state(initial_capital, strategy_tag)
    try:
        raw = state_path.read_text(encoding="utf-8").strip()
        if not raw:
            raise ValueError("State file is empty.")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("State JSON root is not an object.")
    except (json.JSONDecodeError, ValueError) as exc:
        raise RuntimeError(
            f"Corrupted V5 state file at {state_path}: {exc}. "
            "Refusing to overwrite so open positions are not silently lost."
        ) from exc

    base = default_state(initial_capital, strategy_tag)
    for k, v in base.items():
        if k not in data:
            data[k] = v
    if not isinstance(data.get("stats"), dict):
        data["stats"] = base["stats"]
    else:
        for k, v in base["stats"].items():
            if k not in data["stats"]:
                data["stats"][k] = v
    return data


def save_state(state_path: Path, state: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_suffix(".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    tmp_path.replace(state_path)


def prune_expired_cooldowns(state: dict[str, Any], current_ts_ms: int) -> None:
    cd = state.get("sl_cooldown_until", {})
    if not isinstance(cd, dict):
        state["sl_cooldown_until"] = {}
        return
    state["sl_cooldown_until"] = {
        sym: int(until_ms)
        for sym, until_ms in cd.items()
        if int(until_ms) > current_ts_ms
    }


def append_trade_log(csv_path: Path, trade_row: dict[str, Any]) -> None:
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    write_header = not csv_path.exists() or csv_path.stat().st_size == 0
    with open(csv_path, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=TRADE_LOG_HEADERS_V5)
        if write_header:
            writer.writeheader()
        writer.writerow({k: trade_row.get(k, "") for k in TRADE_LOG_HEADERS_V5})


def compute_equity(state: dict[str, Any], latest_prices: dict[str, float]) -> float:
    eq = float(state["cash_usd"])
    for sym, pos in state["open_positions"].items():
        px = latest_prices.get(sym, float(pos["entry_price"]))
        eq += float(pos["margin_locked"]) + unrealized_pnl(pos, px)
    return eq


def compute_nav(state: dict[str, Any], equity: float) -> float:
    units = float(state.get("units", 0.0))
    if units > 1e-9:
        return max(0.0, equity / units)
    return float(state.get("last_nav", 1.0))


def update_drawdown_stats(state: dict[str, Any], latest_prices: dict[str, float]) -> tuple[float, float]:
    """Updates NAV-based drawdown so deposits and withdrawals never create false drawdowns."""
    eq = compute_equity(state, latest_prices)
    nav = compute_nav(state, eq)
    state["last_nav"] = round(nav, 8)
    peak_nav = max(float(state["stats"].get("peak_nav", 1.0)), nav)
    dd_pct = ((peak_nav - nav) / peak_nav) * 100.0 if peak_nav > 0 else 0.0
    state["stats"]["peak_nav"] = round(peak_nav, 8)
    state["stats"]["max_drawdown_pct"] = round(
        max(float(state["stats"].get("max_drawdown_pct", 0.0)), dd_pct), 2
    )
    return eq, nav


def apply_cash_adjustment(
    state: dict[str, Any],
    delta_usd: float,
    latest_prices: dict[str, float],
    note: str = "manual_cashflow",
) -> tuple[float, float, float]:
    """
    Applies a deposit (+delta_usd) or withdrawal (-delta_usd) using mutual-fund unit math.
    Clamps withdrawals to available free cash so open positions and equity never go negative.
    Returns (actual_delta_usd, equity_after, nav_after).
    """
    eq_before = compute_equity(state, latest_prices)
    nav_before = compute_nav(state, eq_before)
    cash_before = float(state["cash_usd"])

    actual_delta = float(delta_usd)
    if actual_delta < 0.0 and abs(actual_delta) > cash_before:
        actual_delta = -cash_before

    if abs(actual_delta) < 1e-9:
        eq_now, nav_now = update_drawdown_stats(state, latest_prices)
        return 0.0, eq_now, nav_now

    state["cash_usd"] = round(cash_before + actual_delta, 6)
    state["net_deposits_usd"] = round(float(state.get("net_deposits_usd", 0.0)) + actual_delta, 6)

    if nav_before > 1e-9:
        new_units = float(state.get("units", 0.0)) + (actual_delta / nav_before)
        state["units"] = round(max(0.0, new_units), 8)
    state["last_nav"] = round(nav_before, 8)

    cf_log = state.setdefault("cashflows", [])
    cf_log.append(
        {
            "utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            "delta_usd": round(actual_delta, 4),
            "nav_at_flow": round(nav_before, 6),
            "note": note,
        }
    )
    if len(cf_log) > 50:
        state["cashflows"] = cf_log[-50:]

    eq_after, nav_after = update_drawdown_stats(state, latest_prices)
    return round(actual_delta, 4), eq_after, nav_after


def record_closed_trade(
    state: dict[str, Any],
    trade_log_path: Path,
    trade_row: dict[str, Any],
    latest_prices: dict[str, float],
) -> None:
    net = float(trade_row["net_pnl_usd"])
    gross = float(trade_row["gross_pnl_usd"])
    fees = float(trade_row["fees_usd"])
    funding = float(trade_row["funding_pnl_usd"])
    side = str(trade_row.get("side", "LONG"))
    reason = str(trade_row.get("exit_reason", ""))

    st = state["stats"]
    st["total_trades"] = int(st["total_trades"]) + 1
    if side == "LONG":
        st["long_trades"] = int(st["long_trades"]) + 1
    else:
        st["short_trades"] = int(st["short_trades"]) + 1

    if net > 0:
        st["wins"] = int(st["wins"]) + 1
    else:
        st["losses"] = int(st["losses"]) + 1

    if "LIQUIDATION" in reason:
        st["liquidations"] = int(st["liquidations"]) + 1

    st["realized_gross_pnl_usd"] = round(float(st["realized_gross_pnl_usd"]) + gross, 4)
    st["total_fees_usd"] = round(float(st["total_fees_usd"]) + fees, 4)
    st["realized_funding_pnl_usd"] = round(float(st["realized_funding_pnl_usd"]) + funding, 4)
    st["realized_net_pnl_usd"] = round(float(st["realized_net_pnl_usd"]) + net, 4)

    update_drawdown_stats(state, latest_prices)
    append_trade_log(trade_log_path, trade_row)
import csv
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

TRADE_LOG_HEADERS = [
    "symbol",
    "playbook",
    "entry_mode",
    "entry_time",
    "exit_time",
    "entry_price",
    "stop_loss",
    "tp1_2r",
    "exit_price",
    "notional_usd",
    "exit_reason",
    "gross_pnl_usd",
    "fees_usd",
    "net_pnl_usd",
    "r_multiple",
    "confluence_score",
    "level_price",
    "vol_ratio",
    "atr_pct",
    "vp_vah",
    "rolling_vwap",
]


def ms_to_iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def default_state(initial_capital: float, strategy_tag: str = "V3A_RUN010_MAKER_FROZEN") -> dict[str, Any]:
    return {
        "schema_version": 1,
        "strategy_tag": strategy_tag,
        "initialized_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "last_processed_4h_close_ms": 0,
        "last_heartbeat_date_utc": "",
        "initial_capital_usd": float(initial_capital),
        "cash_usd": float(initial_capital),
        "open_positions": {},
        "pending_orders": {},
        "sl_cooldown_until": {},
        "stats": {
            "total_trades": 0,
            "wins": 0,
            "losses": 0,
            "realized_gross_pnl_usd": 0.0,
            "total_fees_usd": 0.0,
            "realized_net_pnl_usd": 0.0,
            "peak_equity_usd": float(initial_capital),
            "max_drawdown_pct": 0.0,
        },
    }


def load_state(
    state_path: Path,
    initial_capital: float,
    strategy_tag: str = "V3A_RUN010_MAKER_FROZEN",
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
            f"Corrupted state file at {state_path}: {exc}. "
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
        writer = csv.DictWriter(f, fieldnames=TRADE_LOG_HEADERS)
        if write_header:
            writer.writeheader()
        writer.writerow({k: trade_row.get(k, "") for k in TRADE_LOG_HEADERS})


def compute_equity(state: dict[str, Any], latest_prices: dict[str, float]) -> float:
    eq = float(state["cash_usd"])
    for sym, pos in state["open_positions"].items():
        px = latest_prices.get(sym, float(pos["entry_price"]))
        eq += float(pos["remaining_qty"]) * px
    return eq


def update_drawdown_stats(state: dict[str, Any], latest_prices: dict[str, float]) -> float:
    eq = compute_equity(state, latest_prices)
    peak = max(float(state["stats"]["peak_equity_usd"]), eq)
    dd_pct = ((peak - eq) / peak) * 100.0 if peak > 0 else 0.0
    state["stats"]["peak_equity_usd"] = round(peak, 4)
    state["stats"]["max_drawdown_pct"] = round(
        max(float(state["stats"]["max_drawdown_pct"]), dd_pct), 2
    )
    return eq


def record_closed_trade(
    state: dict[str, Any],
    trade_log_path: Path,
    trade_row: dict[str, Any],
    latest_prices: dict[str, float],
) -> None:
    net = float(trade_row["net_pnl_usd"])
    gross = float(trade_row["gross_pnl_usd"])
    fees = float(trade_row["fees_usd"])

    st = state["stats"]
    st["total_trades"] = int(st["total_trades"]) + 1
    if net > 0:
        st["wins"] = int(st["wins"]) + 1
    else:
        st["losses"] = int(st["losses"]) + 1
    st["realized_gross_pnl_usd"] = round(float(st["realized_gross_pnl_usd"]) + gross, 4)
    st["total_fees_usd"] = round(float(st["total_fees_usd"]) + fees, 4)
    st["realized_net_pnl_usd"] = round(float(st["realized_net_pnl_usd"]) + net, 4)

    update_drawdown_stats(state, latest_prices)
    append_trade_log(trade_log_path, trade_row)
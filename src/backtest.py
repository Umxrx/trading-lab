import csv
import json
from datetime import datetime, timezone
from pathlib import Path

try:
    from src.strategy.engine import TradeSignal, generate_signals
    from src.strategy.indicators import build_btc_daily_gate, compute_donchian_low
except ImportError:
    from strategy.engine import TradeSignal, generate_signals
    from strategy.indicators import build_btc_daily_gate, compute_donchian_low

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


def ms_to_iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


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


def simulate_portfolio(
    symbols: list[str],
    bars_by_sym: dict[str, list[dict]],
    bar_lookup: dict[str, dict[int, dict]],
    exit_dc_lookup: dict[str, dict[int, float | None]],
    signals_by_sym_time: dict[tuple[str, int], TradeSignal],
    timeline: list[int],
    exec_cfg: dict,
    fee_profile: dict,
    use_maker: bool,
) -> tuple[list[dict], dict]:
    initial_cap = float(exec_cfg["initial_capital_usd"])
    risk_pct = float(exec_cfg["risk_per_trade_pct"])
    max_open_positions = int(exec_cfg.get("max_open_positions", 3))
    max_pos_eq_pct = float(exec_cfg.get("max_position_equity_pct", 1.0 / max(max_open_positions, 1)))
    limit_discount = float(exec_cfg.get("maker_limit_discount_pct", 0.0025))
    limit_expiry_bars = int(exec_cfg.get("maker_limit_expiry_bars", 2))
    cooldown_hours = float(exec_cfg.get("post_sl_cooldown_hours", 24))
    cooldown_ms = int(cooldown_hours * 3_600_000)
    be_trigger_r = float(exec_cfg.get("breakeven_trigger_r", 2.0))
    partial_tp_pct = float(exec_cfg.get("partial_tp_pct", 0.25))

    maker_fee = float(fee_profile["maker_fee_pct"])
    taker_fee = float(fee_profile["taker_fee_pct"])
    slippage = float(fee_profile["slippage_pct"])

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
    }

    def current_equity(ts: int) -> float:
        eq = cash
        for sym, pos in open_positions.items():
            b = bar_lookup[sym].get(ts)
            px = b["close"] if b else pos["entry_price"]
            eq += pos["remaining_qty"] * px
        return eq

    for ts in timeline:
        # 1. Manage existing open positions (Conservative: hard/BE stop BEFORE partial TP1 & Donchian trail)
        for sym in list(open_positions.keys()):
            b = bar_lookup[sym].get(ts)
            if b is None:
                continue
            pos = open_positions[sym]
            exited_all = False
            exit_reason = ""
            final_exit_px = 0.0

            if b["low"] <= pos["current_sl"]:
                fill_px = pos["current_sl"] * (1.0 - slippage)
                proceeds = pos["remaining_qty"] * fill_px
                fee = proceeds * taker_fee
                cash += proceeds - fee
                pos["realized_gross"] += (fill_px - pos["entry_price"]) * pos["remaining_qty"]
                pos["total_fees"] += fee
                pos["remaining_qty"] = 0.0
                exited_all = True
                final_exit_px = fill_px
                exit_reason = "TP1_25_THEN_BE_STOP" if pos["be_armed"] else "STOP_LOSS"
            else:
                # Take resting 25% maker partial profit at +2.0R and arm breakeven stop on remaining 75%
                if not pos["be_armed"] and b["high"] >= pos["tp1_price"]:
                    if partial_tp_pct > 0.0:
                        qty_part = pos["initial_qty"] * partial_tp_pct
                        proceeds = qty_part * pos["tp1_price"]
                        fee = proceeds * maker_fee
                        cash += proceeds - fee
                        pos["realized_gross"] += (pos["tp1_price"] - pos["entry_price"]) * qty_part
                        pos["total_fees"] += fee
                        pos["remaining_qty"] -= qty_part
                    entry_fee_ref = maker_fee if use_maker else taker_fee
                    be_px = pos["entry_price"] * (1.0 + entry_fee_ref + taker_fee + slippage)
                    pos["current_sl"] = max(pos["current_sl"], be_px)
                    pos["be_armed"] = True

                # Structural trend trail: exit remaining 75% (or 100%) on closed 4H bar below prior 10D Donchian Low
                dc_low = exit_dc_lookup[sym].get(ts)
                if pos["remaining_qty"] > 0 and dc_low is not None and b["close"] < dc_low:
                    fill_px = b["close"] * (1.0 - slippage)
                    proceeds = pos["remaining_qty"] * fill_px
                    fee = proceeds * taker_fee
                    cash += proceeds - fee
                    pos["realized_gross"] += (fill_px - pos["entry_price"]) * pos["remaining_qty"]
                    pos["total_fees"] += fee
                    pos["remaining_qty"] = 0.0
                    exited_all = True
                    final_exit_px = fill_px
                    exit_reason = "TP1_25_THEN_DC10_TRAIL" if pos["be_armed"] else "DONCHIAN_10D_TRAIL"

            if exited_all:
                net_pnl = pos["realized_gross"] - pos["total_fees"]
                r_mult = net_pnl / pos["initial_risk_usd"] if pos["initial_risk_usd"] > 0 else 0.0

                if exit_reason == "STOP_LOSS" and cooldown_ms > 0:
                    sl_cooldown_until[sym] = ts + cooldown_ms

                sig: TradeSignal = pos["signal"]
                closed_trades.append(
                    {
                        "symbol": sym,
                        "playbook": sig.playbook,
                        "entry_mode": "MAKER_LIMIT" if use_maker else "MARKET_OPEN",
                        "entry_time_ms": pos["entry_time"],
                        "entry_time": ms_to_iso(pos["entry_time"]),
                        "exit_time": ms_to_iso(ts),
                        "entry_price": round(pos["entry_price"], 6),
                        "stop_loss": round(sig.stop_loss, 6),
                        "tp1_2r": round(pos["tp1_price"], 6),
                        "exit_price": round(final_exit_px, 6),
                        "notional_usd": round(pos["notional_usd"], 2),
                        "exit_reason": exit_reason,
                        "gross_pnl_usd": round(pos["realized_gross"], 4),
                        "fees_usd": round(pos["total_fees"], 4),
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
            pend["bars_waited"] += 1

            filled = False
            fill_price = 0.0
            entry_fee_rate = maker_fee if use_maker else taker_fee

            if use_maker:
                limit_px = sig.entry_ref * (1.0 - limit_discount)
                if b["low"] <= limit_px:
                    fill_price = min(b["open"], limit_px)
                    filled = True
            else:
                fill_price = b["open"] * (1.0 + slippage)
                filled = True

            if filled and sym not in open_positions:
                eq = current_equity(ts)
                stop_dist_pct = (fill_price - sig.stop_loss) / fill_price
                if stop_dist_pct > 0.005 and cash > 5.0:
                    risk_usd = eq * risk_pct
                    target_notional = risk_usd / stop_dist_pct
                    max_affordable = cash / (1.0 + entry_fee_rate)
                    notional = min(target_notional, eq * max_pos_eq_pct, max_affordable)
                    if notional >= 5.0:
                        fee = notional * entry_fee_rate
                        cash -= notional + fee
                        qty = notional / fill_price
                        risk_per_unit = fill_price - sig.stop_loss
                        actual_risk_usd = qty * risk_per_unit
                        tp1_price = fill_price + be_trigger_r * risk_per_unit

                        if b["low"] <= sig.stop_loss:
                            sl_px = sig.stop_loss * (1.0 - slippage)
                            proceeds = qty * sl_px
                            sl_fee = proceeds * taker_fee
                            cash += proceeds - sl_fee
                            gross = (sl_px - fill_price) * qty
                            tot_fees = fee + sl_fee
                            net = gross - tot_fees
                            if cooldown_ms > 0:
                                sl_cooldown_until[sym] = ts + cooldown_ms
                            closed_trades.append(
                                {
                                    "symbol": sym,
                                    "playbook": sig.playbook,
                                    "entry_mode": "MAKER_LIMIT" if use_maker else "MARKET_OPEN",
                                    "entry_time_ms": ts,
                                    "entry_time": ms_to_iso(ts),
                                    "exit_time": ms_to_iso(ts),
                                    "entry_price": round(fill_price, 6),
                                    "stop_loss": round(sig.stop_loss, 6),
                                    "tp1_2r": round(tp1_price, 6),
                                    "exit_price": round(sl_px, 6),
                                    "notional_usd": round(notional, 2),
                                    "exit_reason": "SAME_BAR_STOP_LOSS",
                                    "gross_pnl_usd": round(gross, 4),
                                    "fees_usd": round(tot_fees, 4),
                                    "net_pnl_usd": round(net, 4),
                                    "r_multiple": round(net / actual_risk_usd, 3),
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
                            )
                        else:
                            open_positions[sym] = {
                                "signal": sig,
                                "entry_time": ts,
                                "entry_price": fill_price,
                                "initial_qty": qty,
                                "remaining_qty": qty,
                                "notional_usd": notional,
                                "risk_per_unit": risk_per_unit,
                                "initial_risk_usd": actual_risk_usd,
                                "current_sl": sig.stop_loss,
                                "tp1_price": tp1_price,
                                "be_armed": False,
                                "realized_gross": 0.0,
                                "total_fees": fee,
                            }
                del pending_orders[sym]
            elif pend["bars_waited"] >= limit_expiry_bars:
                counters["unfilled_limit_orders"] += 1
                del pending_orders[sym]

        # 3. Queue new signals closed on this bar
        new_signals: list[tuple[str, TradeSignal]] = []
        for sym in symbols:
            sig = signals_by_sym_time.get((sym, ts))
            if sig is None:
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
            if len(open_positions) >= max_open_positions:
                counters["signals_blocked_by_max_pos"] += 1
                continue
            pending_orders[sym] = {"signal": sig, "bars_waited": 0}

    # Close any open positions at final candle close
    if timeline:
        final_ts = timeline[-1]
        for sym, pos in list(open_positions.items()):
            b = bars_by_sym[sym][-1]
            exit_px = b["close"] * (1.0 - slippage)
            proceeds = pos["remaining_qty"] * exit_px
            exit_fee = proceeds * taker_fee
            cash += proceeds - exit_fee
            pos["realized_gross"] += (exit_px - pos["entry_price"]) * pos["remaining_qty"]
            pos["total_fees"] += exit_fee
            net = pos["realized_gross"] - pos["total_fees"]
            r_mult = net / pos["initial_risk_usd"] if pos["initial_risk_usd"] > 0 else 0.0
            sig = pos["signal"]
            closed_trades.append(
                {
                    "symbol": sym,
                    "playbook": sig.playbook,
                    "entry_mode": "MAKER_LIMIT" if use_maker else "MARKET_OPEN",
                    "entry_time_ms": pos["entry_time"],
                    "entry_time": ms_to_iso(pos["entry_time"]),
                    "exit_time": ms_to_iso(final_ts),
                    "entry_price": round(pos["entry_price"], 6),
                    "stop_loss": round(sig.stop_loss, 6),
                    "tp1_2r": round(pos["tp1_price"], 6),
                    "exit_price": round(exit_px, 6),
                    "notional_usd": round(pos["notional_usd"], 2),
                    "exit_reason": "END_OF_DATA",
                    "gross_pnl_usd": round(pos["realized_gross"], 4),
                    "fees_usd": round(pos["total_fees"], 4),
                    "net_pnl_usd": round(net, 4),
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
    max_pos_eq_pct = float(exec_cfg.get("max_position_equity_pct", 1.0 / max(max_open_positions, 1)))
    partial_tp_pct = float(exec_cfg.get("partial_tp_pct", 0.25))
    be_trigger_r = float(exec_cfg.get("breakeven_trigger_r", 2.0))
    exit_dc_bars = int(exec_cfg.get("exit_donchian_bars", 60))

    original_set = set(data_cfg.get("original_basket", ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "LINKUSDT"]))
    unseen_set = set(data_cfg.get("unseen_basket", [s for s in symbols if s not in original_set]))

    bars_by_sym: dict[str, list[dict]] = {}
    bars_macro_by_sym: dict[str, list[dict]] = {}
    bar_lookup: dict[str, dict[int, dict]] = {}
    exit_dc_lookup: dict[str, dict[int, float | None]] = {}
    signals_by_sym_time: dict[tuple[str, int], TradeSignal] = {}
    all_timestamps: set[int] = set()

    latest_ts = 0
    for sym in symbols:
        p_exec = RAW_DIR / f"{sym}_{exec_interval}.csv"
        p_macro = RAW_DIR / f"{sym}_{macro_interval}.csv"
        if not p_exec.exists() or not p_macro.exists():
            raise FileNotFoundError(
                f"Missing raw CSV for {sym} ({exec_interval}/{macro_interval}). "
                f"Run `python src/fetch_data.py` first."
            )
        b_ex = load_csv(p_exec)
        b_mac = load_csv(p_macro)
        bars_by_sym[sym] = b_ex
        bars_macro_by_sym[sym] = b_mac
        bar_lookup[sym] = {b["close_time"]: b for b in b_ex}
        dc_lows = compute_donchian_low(b_ex, exit_dc_bars)
        exit_dc_lookup[sym] = {b_ex[idx]["close_time"]: dc_lows[idx] for idx in range(len(b_ex))}
        if b_ex:
            latest_ts = max(latest_ts, b_ex[-1]["close_time"])

    ms_per_day = 86_400_000
    eval_start_ms = latest_ts - lookback_days * ms_per_day
    oos_split_ms = latest_ts - oos_days * ms_per_day

    use_btc_leader = bool(strat_cfg.get("btc_leader_filter", True))
    leader_sym = strat_cfg.get("leader_symbol", "BTCUSDT")
    leader_series: list[tuple[int, bool]] | None = None
    leader_bullish_pct = 100.0
    if use_btc_leader:
        if leader_sym not in bars_macro_by_sym:
            raise KeyError(f"Leader symbol {leader_sym} must be included in data.symbols.")
        leader_series = build_btc_daily_gate(
            bars_macro_by_sym[leader_sym],
            macro_ema_period=int(strat_cfg["macro_ema_period"]),
            fast_ema_period=int(strat_cfg.get("macro_fast_ema_period", 50)),
        )
        eval_leader = [ok for ct, ok in leader_series if ct >= eval_start_ms]
        leader_bullish_pct = round((sum(eval_leader) / len(eval_leader)) * 100.0, 2) if eval_leader else 0.0

    print(
        f"V3-A Engine (Run 010) | {exec_interval} exec / {macro_interval} macro | {lookback_days}d "
        f"(IS: {is_days}d | OOS: {oos_days}d | max_pos: {max_open_positions} @ {exec_cfg['risk_per_trade_pct']*100:.1f}% risk | "
        f"partial: {partial_tp_pct*100:.0f}% @ +{be_trigger_r:.1f}R)..."
    )
    total_raw_signals = 0
    for sym in symbols:
        sigs = generate_signals(
            sym,
            bars_by_sym[sym],
            bars_macro_by_sym[sym],
            cfg,
            eval_start_ms,
            leader_series=leader_series,
        )
        total_raw_signals += len(sigs)
        for s in sigs:
            signals_by_sym_time[(sym, s.close_time)] = s
        for b in bars_by_sym[sym]:
            if b["close_time"] >= eval_start_ms:
                all_timestamps.add(b["close_time"])
        print(f"  {sym}: {len(sigs)} raw breakout signals")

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
                exit_dc_lookup,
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
            }

    primary_key = exec_cfg.get("primary_fee_profile", "hata_my_tier1")
    primary_mode = exec_cfg.get("primary_entry_mode", "market_open")
    primary_trades = trades_store[(primary_key, primary_mode)]
    primary_cnt = counters_store[(primary_key, primary_mode)]

    in_sample = [t for t in primary_trades if t["entry_time_ms"] < oos_split_ms]
    out_of_sample = [t for t in primary_trades if t["entry_time_ms"] >= oos_split_ms]

    by_symbol = {
        sym: summarize_trades([t for t in primary_trades if t["symbol"] == sym], initial_cap, lookback_days)
        for sym in symbols
    }

    summary = {
        "architecture": "V3A_DONCHIAN_VP_BREAKOUT",
        "run_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "exec_interval": exec_interval,
        "macro_interval": macro_interval,
        "period_days": lookback_days,
        "is_days": is_days,
        "oos_days": oos_days,
        "btc_leader_filter": use_btc_leader,
        "btc_daily_risk_on_pct": leader_bullish_pct,
        "raw_signals_generated": total_raw_signals,
        "primary_fee_profile": primary_key,
        "primary_entry_mode": primary_mode,
        **primary_cnt,
        "exchange_ab_comparison": ab_comparison,
        "overall": summarize_trades(primary_trades, initial_cap, lookback_days),
        f"in_sample_first_{is_days}d": summarize_trades(in_sample, initial_cap, is_days),
        f"out_of_sample_last_{oos_days}d": summarize_trades(out_of_sample, initial_cap, oos_days),
        "by_basket": summarize_baskets(
            primary_trades, original_set, unseen_set, initial_cap, lookback_days, is_days, oos_days, oos_split_ms
        ),
        "by_symbol": by_symbol,
        "assumptions": {
            "btc_leader_gate": "BTC Daily Close > Daily 200 EMA AND Daily Close > Daily 50 EMA",
            "entry_rule": (
                f"Fresh 4H close > prior {strat_cfg['entry_donchian_bars']}-bar (20D) High, "
                f"above 30D VAH & rising 7D Rolling VWAP, vol >= {strat_cfg['breakout_vol_multiplier']}x MA20, "
                f"extension <= {strat_cfg['max_breakout_extension_pct']*100:.1f}%"
            ),
            "stop_loss": (
                f"{strat_cfg['atr_stop_multiplier']}x 4H ATR below entry, "
                f"bounded {strat_cfg['min_stop_dist_pct']*100:.1f}%-{strat_cfg['max_stop_dist_pct']*100:.1f}%"
            ),
            "exit_mechanics": (
                f"Take {partial_tp_pct*100:.0f}% maker limit partial at +{be_trigger_r:.1f}R & arm BE stop; "
                f"trail remaining {(1.0 - partial_tp_pct)*100:.0f}% until 4H close < prior {exit_dc_bars}-bar (10D) Donchian Low"
            ),
            "primary_entry_mode": primary_mode,
            "risk_per_trade_pct": float(exec_cfg["risk_per_trade_pct"]),
            "spot_only_max_position_pct": max_pos_eq_pct,
            "max_open_positions": max_open_positions,
            "post_sl_cooldown_hours": float(exec_cfg.get("post_sl_cooldown_hours", 24)),
            "intra_candle_order": "HARD_STOP_BEFORE_PARTIAL_TP_AND_DONCHIAN_TRAIL",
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

    print("\n================ V3-A (RUN 010) A/B EXECUTION & EXCHANGE COMPARISON ================")
    print(
        f"{'Exchange & Entry Mode':<48} | {'Trd':>3} | {'Unf':>3} | {'WR%':>5} | {'PF':>5} | "
        f"{'AvgR':>6} | {'Gross$':>7} | {'Fees$':>5} | {'Net$':>7} | {'DD%':>5} | {'Orig5$':>7} | {'Unseen4$':>8}"
    )
    print("-" * 136)
    for key, block in ab_comparison.items():
        for mode_key, tag in (("market_open", "Market"), ("maker_limit", "Maker")):
            m = block[mode_key]
            ov = m["overall"]
            o5 = m["by_basket"]["original_5"]["overall"]["net_pnl_usd"]
            u4 = m["by_basket"]["unseen_4"]["overall"]["net_pnl_usd"]
            label = f"{block['label'][:38]} [{tag}]"
            print(
                f"{label:<48} | {ov['total_trades']:>3} | {m['unfilled_limit_orders']:>3} | "
                f"{ov['win_rate_pct']:>5.1f} | {ov['profit_factor']:>5.2f} | {ov['avg_r']:>+6.3f} | "
                f"{ov['gross_pnl_usd']:>+7.2f} | {ov['total_fees_usd']:>5.2f} | {ov['net_pnl_usd']:>+7.2f} | "
                f"{ov['max_drawdown_pct']:>5.2f} | {o5:>+7.2f} | {u4:>+8.2f}"
            )

    print("\n================ FULL BACKTEST SUMMARY (JSON) ================")
    print(json.dumps(summary, indent=2))
    print(f"\nSaved: {summary_path}")
    for p in saved_csvs:
        print(f"Saved: {p}")


if __name__ == "__main__":
    run_backtest()
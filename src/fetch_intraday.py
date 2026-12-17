import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

try:
    from src.fetch_data import (
        CSV_HEADERS,
        FUNDING_HEADERS,
        fetch_funding_rates,
        fetch_klines,
        save_csv,
    )
except ImportError:
    from fetch_data import (
        CSV_HEADERS,
        FUNDING_HEADERS,
        fetch_funding_rates,
        fetch_klines,
        save_csv,
    )

ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT_DIR / "config_intraday.json"


def main(config_path: Path = CONFIG_PATH) -> None:
    with open(config_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    data_cfg = cfg["data"]
    base_url = data_cfg["base_url"]
    futures_base_url = data_cfg.get("futures_base_url", "https://fapi.binance.com")
    raw_dir = ROOT_DIR / data_cfg.get("raw_dir", "data/raw_intraday")
    symbols = data_cfg["symbols"]
    exec_interval = data_cfg["exec_interval"]
    macro_interval = data_cfg["macro_interval"]
    lookback_days = int(data_cfg["lookback_days"])
    exec_warmup_days = int(data_cfg.get("exec_warmup_days", 5))
    macro_warmup_days = int(data_cfg.get("macro_warmup_days", 45))

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    ms_per_day = 86_400_000

    exec_start_ms = now_ms - (lookback_days + exec_warmup_days) * ms_per_day
    macro_start_ms = now_ms - (lookback_days + macro_warmup_days) * ms_per_day

    raw_dir.mkdir(parents=True, exist_ok=True)
    print(
        f"Fetching {lookback_days}-day intraday dataset "
        f"({exec_interval} + {macro_interval} + funding) -> {raw_dir} ..."
    )

    for symbol in symbols:
        for interval, start_ms in (
            (exec_interval, exec_start_ms),
            (macro_interval, macro_start_ms),
        ):
            rows = fetch_klines(base_url, symbol, interval, start_ms, now_ms)
            out_file = raw_dir / f"{symbol}_{interval}.csv"
            save_csv(out_file, rows, headers=CSV_HEADERS)
            print(f"  [OK] {symbol} ({interval}): {len(rows)} closed candles -> {out_file.name}")

        funding_rows = fetch_funding_rates(futures_base_url, symbol, exec_start_ms, now_ms)
        funding_file = raw_dir / f"{symbol}_funding.csv"
        save_csv(funding_file, funding_rows, headers=FUNDING_HEADERS)
        print(f"  [OK] {symbol} (funding): {len(funding_rows)} settlements -> {funding_file.name}")

    print("Intraday data download complete.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Fetch intraday 30m/4H klines and 8H funding rates.")
    parser.add_argument("--config", type=Path, default=CONFIG_PATH, help="Path to intraday config JSON.")
    args = parser.parse_args()
    main(config_path=args.config)
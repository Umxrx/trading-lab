import csv
import json
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT_DIR / "config.json"
RAW_DIR = ROOT_DIR / "data" / "raw"

CSV_HEADERS = [
    "open_time",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "close_time",
    "quote_volume",
    "trades",
]

FUNDING_HEADERS = ["funding_time", "funding_rate"]

def fetch_funding_rates(
    futures_base_url: str,
    symbol: str,
    start_ms: int,
    end_ms: int,
) -> list[list]:
    endpoint = f"{futures_base_url.rstrip('/')}/fapi/v1/fundingRate"
    all_rows: list[list] = []
    cursor = start_ms

    while cursor < end_ms:
        params = {
            "symbol": symbol,
            "startTime": cursor,
            "endTime": end_ms,
            "limit": 1000,
        }
        resp = None
        for attempt in range(4):
            try:
                resp = requests.get(endpoint, params=params, timeout=20)
                if resp.status_code in (429, 418):
                    time.sleep(2.0 * (attempt + 1))
                    continue
                resp.raise_for_status()
                break
            except requests.RequestException:
                if attempt == 3:
                    raise
                time.sleep(1.5 * (attempt + 1))

        batch = resp.json() if resp is not None else []
        if not batch:
            break

        for row in batch:
            ft = int(row["fundingTime"])
            if ft <= end_ms:
                all_rows.append([ft, float(row["fundingRate"])])

        last_ft = int(batch[-1]["fundingTime"])
        if len(batch) < 1000 or last_ft >= end_ms:
            break
        cursor = last_ft + 1
        time.sleep(0.15)

    deduped = {r[0]: r for r in all_rows}
    return [deduped[k] for k in sorted(deduped.keys())]

def fetch_klines(
    base_url: str,
    symbol: str,
    interval: str,
    start_ms: int,
    end_ms: int,
) -> list[list]:
    endpoint = f"{base_url.rstrip('/')}/api/v3/klines"
    all_rows: list[list] = []
    cursor = start_ms

    while cursor < end_ms:
        params = {
            "symbol": symbol,
            "interval": interval,
            "startTime": cursor,
            "endTime": end_ms,
            "limit": 1000,
        }
        resp = None
        for attempt in range(4):
            try:
                resp = requests.get(endpoint, params=params, timeout=20)
                if resp.status_code == 429:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                resp.raise_for_status()
                break
            except requests.RequestException:
                if attempt == 3:
                    raise
                time.sleep(1.5 * (attempt + 1))

        batch = resp.json() if resp is not None else []
        if not batch:
            break

        for row in batch:
            close_time = int(row[6])
            if close_time <= end_ms:
                all_rows.append(
                    [
                        int(row[0]),
                        float(row[1]),
                        float(row[2]),
                        float(row[3]),
                        float(row[4]),
                        float(row[5]),
                        close_time,
                        float(row[7]),
                        int(row[8]),
                    ]
                )

        last_close_time = int(batch[-1][6])
        if len(batch) < 1000 or last_close_time >= end_ms:
            break

        cursor = last_close_time + 1
        time.sleep(0.15)

    deduped = {r[0]: r for r in all_rows}
    return [deduped[k] for k in sorted(deduped.keys())]


def save_csv(path: Path, rows: list[list], headers: list[str] = CSV_HEADERS) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        writer.writerows(rows)


def main() -> None:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    data_cfg = cfg["data"]
    base_url = data_cfg["base_url"]
    futures_base_url = data_cfg.get("futures_base_url", "https://fapi.binance.com")
    symbols = data_cfg["symbols"]
    exec_interval = data_cfg["exec_interval"]
    macro_interval = data_cfg["macro_interval"]
    lookback_days = int(data_cfg["lookback_days"])
    exec_warmup_days = int(data_cfg.get("exec_warmup_days", 45))
    macro_warmup_days = int(data_cfg.get("macro_warmup_days", 230))

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    ms_per_day = 86_400_000

    exec_start_ms = now_ms - (lookback_days + exec_warmup_days) * ms_per_day
    macro_start_ms = now_ms - (lookback_days + macro_warmup_days) * ms_per_day

    RAW_DIR.mkdir(parents=True, exist_ok=True)
    print(
        f"Fetching {lookback_days}-day dataset (+ {exec_warmup_days}d {exec_interval} / "
        f"{macro_warmup_days}d {macro_interval} warmup + funding rates) ..."
    )

    for symbol in symbols:
        for interval, start_ms in (
            (exec_interval, exec_start_ms),
            (macro_interval, macro_start_ms),
        ):
            rows = fetch_klines(base_url, symbol, interval, start_ms, now_ms)
            out_file = RAW_DIR / f"{symbol}_{interval}.csv"
            save_csv(out_file, rows, headers=CSV_HEADERS)
            print(f"  [OK] {symbol} ({interval}): {len(rows)} closed candles -> {out_file.name}")

        funding_rows = fetch_funding_rates(futures_base_url, symbol, exec_start_ms, now_ms)
        funding_file = RAW_DIR / f"{symbol}_funding.csv"
        save_csv(funding_file, funding_rows, headers=FUNDING_HEADERS)
        print(f"  [OK] {symbol} (funding): {len(funding_rows)} settlements -> {funding_file.name}")

    print("Data download complete.")


if __name__ == "__main__":
    main()
"""
Upstox v2 historical-candle API with chunked requests to bypass ~30-day limit.
For 15-minute candles over 1 year, we fetch in ~30-day chunks and concatenate.
"""
import os
from datetime import date, timedelta
import pandas as pd
import requests
from dotenv import load_dotenv

ENV_PATH = os.path.join(os.path.dirname(__file__), ".env")
load_dotenv(ENV_PATH)

ACCESS_TOKEN = os.getenv("UPSTOX_ACCESS_TOKEN")
BASE_URL = "https://api.upstox.com/v2"


def _headers():
    return {"Authorization": f"Bearer {ACCESS_TOKEN}", "Accept": "application/json"}


def _fetch_candles_chunk(instrument_key: str, interval: str, from_date: str, to_date: str) -> pd.DataFrame:
    """Fetch a single chunk of candles within ~30 day window."""
    url = f"{BASE_URL}/historical-candle/{instrument_key}/{interval}/{to_date}/{from_date}"
    resp = requests.get(url, headers=_headers(), timeout=10)
    resp.raise_for_status()

    data = resp.json()
    if "data" not in data or "candles" not in data["data"]:
        return pd.DataFrame()

    candles = data["data"]["candles"]
    if not candles:
        return pd.DataFrame()

    df = pd.DataFrame(candles, columns=["timestamp", "open", "high", "low", "close", "volume", "oi"])
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    return df


def get_historical_candles_chunked(
    instrument_key: str,
    interval: str,  # "1minute", "15minute", "30minute", "day"
    from_date: str,  # "2024-01-01"
    to_date: str,    # "2025-01-01"
    chunk_days: int = 28
) -> pd.DataFrame:
    """
    Fetch historical candles in chunks to bypass Upstox's ~30-day API limit.
    Concatenates all chunks into one DataFrame, sorted by timestamp.
    """
    from_dt = pd.to_datetime(from_date)
    to_dt = pd.to_datetime(to_date)

    all_dfs = []
    current_start = from_dt

    while current_start < to_dt:
        current_end = min(current_start + timedelta(days=chunk_days), to_dt)

        start_str = current_start.strftime("%Y-%m-%d")
        end_str = current_end.strftime("%Y-%m-%d")

        print(f"  Fetching {interval} {start_str} to {end_str}...", end=" ", flush=True)
        try:
            chunk_df = _fetch_candles_chunk(instrument_key, interval, start_str, end_str)
            if not chunk_df.empty:
                all_dfs.append(chunk_df)
                print(f"✓ ({len(chunk_df)} candles)")
            else:
                print("(empty)")
        except Exception as e:
            print(f"✗ Error: {e}")

        current_start = current_end + timedelta(days=1)

    if not all_dfs:
        return pd.DataFrame()

    result = pd.concat(all_dfs, ignore_index=True).drop_duplicates(subset=["timestamp"])
    result = result.sort_values("timestamp").reset_index(drop=True)
    return result


def resample_to_15min(df_1min: pd.DataFrame) -> pd.DataFrame:
    """Resample 1-minute candles to 15-minute candles."""
    if df_1min.empty:
        return df_1min

    df = df_1min.set_index("timestamp")
    out = df.resample("15min").agg({
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
        "volume": "sum",
        "oi": "last"
    }).dropna(subset=["open"]).reset_index()
    return out


def get_15min_candles(instrument_key: str, from_date: str, to_date: str) -> pd.DataFrame:
    """
    Get 15-minute candles for a full year using chunked 1-minute requests.
    Fetches 1-minute candles in chunks, then resamples to 15-minute.
    """
    print(f"Fetching 1-minute candles for {instrument_key}...")
    df_1min = get_historical_candles_chunked(
        instrument_key,
        "1minute",
        from_date,
        to_date,
        chunk_days=28
    )

    if df_1min.empty:
        print(f"No data fetched for {instrument_key}")
        return df_1min

    print(f"Resampling to 15-minute candles...")
    df_15min = resample_to_15min(df_1min)
    print(f"✓ Got {len(df_15min)} 15-minute candles")
    return df_15min

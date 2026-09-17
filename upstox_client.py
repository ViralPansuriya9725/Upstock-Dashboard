"""
Thin wrapper around the Upstox v2 REST API for market data.
No order-placement calls in here on purpose — this project is paper-trading only.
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

# Supported timeframes and how many minutes each represents (None = daily, handled separately)
TIMEFRAME_MINUTES = {
    "5minute": 5,
    "15minute": 15,
    "1hour": 60,
    "1day": None,
}


def _headers():
    return {"Authorization": f"Bearer {ACCESS_TOKEN}", "Accept": "application/json"}


def get_intraday_candles_raw(instrument_key: str, interval: str = "1minute") -> pd.DataFrame:
    """interval must be one Upstox v2 actually supports natively: '1minute' or '30minute'."""
    url = f"{BASE_URL}/historical-candle/intraday/{instrument_key}/{interval}"
    resp = requests.get(url, headers=_headers())
    resp.raise_for_status()
    candles = resp.json()["data"]["candles"]
    df = pd.DataFrame(candles, columns=["timestamp", "open", "high", "low", "close", "volume", "oi"])
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    df = df.sort_values("timestamp").reset_index(drop=True)
    return df


def get_historical_daily_candles(instrument_key: str, lookback_days: int = 250) -> pd.DataFrame:
    """Real daily candles (not resampled) — needed for the 1day timeframe so EMAs
    are computed on actual daily closes, going back far enough for a 21-day EMA to warm up."""
    to_date = date.today().isoformat()
    from_date = (date.today() - timedelta(days=lookback_days)).isoformat()
    url = f"{BASE_URL}/historical-candle/{instrument_key}/day/{to_date}/{from_date}"
    resp = requests.get(url, headers=_headers())
    resp.raise_for_status()
    candles = resp.json()["data"]["candles"]
    df = pd.DataFrame(candles, columns=["timestamp", "open", "high", "low", "close", "volume", "oi"])
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    df = df.sort_values("timestamp").reset_index(drop=True)
    return df


def _resample(df: pd.DataFrame, minutes: int) -> pd.DataFrame:
    if df.empty:
        return df
    df = df.set_index("timestamp")
    out = df.resample(f"{minutes}min").agg({
        "open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum",
    }).dropna(subset=["open"]).reset_index()
    return out


def get_candles(instrument_key: str, timeframe: str = "5minute") -> pd.DataFrame:
    """
    Unified candle fetcher. timeframe must be one of: '5minute', '15minute', '1hour', '1day'.

    - '5minute' / '15minute' / '1hour': resampled from TODAY's live 1-minute candles
      (intraday endpoint only covers the current session).
    - '1day': real historical daily candles going back ~250 days, for properly
      warmed-up EMAs — NOT resampled from intraday data.

    Fetches raw 1-minute data fresh on every call — fine for one-off use,
    but calling this once per intraday timeframe for the same instrument
    (as warm-up used to) triples the network round-trips for identical
    data. Use get_intraday_multi_timeframe() instead when you need more
    than one intraday timeframe for the same instrument.
    """
    if timeframe not in TIMEFRAME_MINUTES:
        raise ValueError(f"Unsupported timeframe '{timeframe}'. Use one of: {list(TIMEFRAME_MINUTES)}")

    if timeframe == "1day":
        return get_historical_daily_candles(instrument_key)

    minutes = TIMEFRAME_MINUTES[timeframe]
    raw = get_intraday_candles_raw(instrument_key, "1minute")
    return _resample(raw, minutes)


def get_intraday_multi_timeframe(instrument_key: str, timeframes: list) -> dict:
    """
    Fetches the raw 1-minute data ONCE and resamples it locally into every
    requested intraday timeframe ('5minute'/'15minute'/'1hour' — '1day' is
    not an intraday resample and isn't handled here, see
    get_historical_daily_candles). One network call regardless of how many
    timeframes are requested, instead of one call per timeframe.
    """
    raw = get_intraday_candles_raw(instrument_key, "1minute")
    out = {}
    for tf in timeframes:
        if tf not in TIMEFRAME_MINUTES or TIMEFRAME_MINUTES[tf] is None:
            raise ValueError(f"'{tf}' is not an intraday timeframe — use get_historical_daily_candles for '1day'")
        out[tf] = _resample(raw, TIMEFRAME_MINUTES[tf])
    return out


def get_intraday_candles(instrument_key: str, interval: str = "5minute") -> pd.DataFrame:
    """Kept for backwards compatibility with existing scripts — delegates to get_candles."""
    return get_candles(instrument_key, interval)


def get_ltp(instrument_key: str) -> float:
    url = f"{BASE_URL}/market-quote/ltp"
    resp = requests.get(url, headers=_headers(), params={"instrument_key": instrument_key})
    resp.raise_for_status()
    data = resp.json()["data"]
    key = next(iter(data))
    return data[key]["last_price"]

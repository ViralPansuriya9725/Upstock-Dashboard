"""
Intraday screener that scans top NSE stocks at 9:15 AM for volume + buying signals.

Scans from 9:15 AM onwards (market open):
- Filters stocks trading 2x+ average volume
- Looks for bullish price action (breakout above PDH or gap up)
- Volume confirmation on entry
- RSI/MACD momentum checks
- Shows ranked entry opportunities with stops and targets

Usage:
  python3 intraday_screener.py --min-volume 1.5 --rsi-threshold 50 --limit 50
"""
import argparse
import os
from datetime import date, datetime, time, timedelta
from typing import Optional

import pandas as pd
import requests
from dotenv import load_dotenv

ENV_PATH = os.path.join(os.path.dirname(__file__), ".env")
load_dotenv(ENV_PATH)
ACCESS_TOKEN = os.getenv("UPSTOX_ACCESS_TOKEN")

# Default NSE stocks to scan — top 100 by volume/liquidity
DEFAULT_WATCHLIST = [
    "NSE_INDEX|Nifty 50", "NSE_EQ|SBIN", "NSE_EQ|INFY", "NSE_EQ|TCS",
    "NSE_EQ|HDFC", "NSE_EQ|ICICIBANK", "NSE_EQ|LTCONC", "NSE_EQ|MARUTI",
    "NSE_EQ|BAJAJFINSV", "NSE_EQ|WIPRO", "NSE_EQ|RELIANCE", "NSE_EQ|HDFCBANK",
    "NSE_EQ|AXISBANK", "NSE_EQ|BHARTIARTL", "NSE_EQ|ITC", "NSE_EQ|SUNPHARMA",
    "NSE_EQ|ASIANPAINT", "NSE_EQ|TECHM", "NSE_EQ|ADANIGREEN", "NSE_EQ|ADANIPORTS",
    "NSE_EQ|POWERGRID", "NSE_EQ|GAIL", "NSE_EQ|ONGC", "NSE_EQ|COALINDIA",
    "NSE_EQ|JSWSTEEL", "NSE_EQ|TATASTEEL", "NSE_EQ|HINDALCO", "NSE_EQ|NTPC",
    "NSE_EQ|ULTRACEMCO", "NSE_EQ|SHREECEM", "NSE_EQ|HEROMOTOCO", "NSE_EQ|BAJAJHOUSING",
]


def _headers():
    return {"Authorization": f"Bearer {ACCESS_TOKEN}", "Accept": "application/json"}


def get_1min_candles(instrument_key: str, from_date: str, to_date: str) -> pd.DataFrame:
    """Fetch 1-minute candles from Upstox API."""
    url = f"https://api.upstox.com/v2/historical-candle/{instrument_key}/1minute/{to_date}/{from_date}"
    resp = requests.get(url, headers=_headers())
    resp.raise_for_status()
    candles = resp.json()["data"]["candles"]
    df = pd.DataFrame(candles, columns=["timestamp", "open", "high", "low", "close", "volume", "oi"])
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    return df.sort_values("timestamp").reset_index(drop=True)


def resample_to_5min(df: pd.DataFrame) -> pd.DataFrame:
    """Resample 1-min candles to 5-min OHLCV."""
    if df.empty:
        return df
    df = df.set_index("timestamp")
    out = df.resample("5min").agg({
        "open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum",
    }).dropna(subset=["open"]).reset_index()
    return out


def add_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """Add volume MA, RSI, MACD."""
    if len(df) < 20:
        return df

    df = df.copy()

    # Volume moving average
    df["vol_ma_20"] = df["volume"].rolling(20).mean()
    df["vol_spike"] = df["volume"] > (df["vol_ma_20"] * 1.5)

    # RSI (14)
    delta = df["close"].diff()
    gain = (delta.where(delta > 0, 0)).rolling(14).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(14).mean()
    rs = gain / (loss + 1e-10)
    df["rsi"] = 100 - (100 / (1 + rs))

    # MACD (12, 26, 9)
    ema12 = df["close"].ewm(span=12, adjust=False).mean()
    ema26 = df["close"].ewm(span=26, adjust=False).mean()
    df["macd"] = ema12 - ema26
    df["macd_signal"] = df["macd"].ewm(span=9, adjust=False).mean()
    df["macd_hist"] = df["macd"] - df["macd_signal"]
    df["macd_bullish"] = df["macd_hist"] > 0

    return df


def scan_stock(instrument_key: str, symbol: str, min_volume_mult: float, rsi_thresh: int) -> Optional[dict]:
    """
    Scan a single stock for intraday signals.
    Returns None if no setup found, else dict with entry details.
    """
    today = date.today().isoformat()
    yesterday = (date.today() - timedelta(days=1)).isoformat()

    try:
        # Get candles from 9:00 AM today + yesterday for context
        df_today = get_1min_candles(instrument_key, today, today)
        df_yesterday = get_1min_candles(instrument_key, yesterday, yesterday)

        if df_today.empty:
            return None

        # Get previous day's high (for breakout reference)
        pdh = df_yesterday["high"].max() if not df_yesterday.empty else df_today.iloc[0]["close"]

        # Resample to 5-min for cleaner signals
        df_today_5min = resample_to_5min(df_today)
        if len(df_today_5min) < 3:
            return None

        df_today_5min = add_indicators(df_today_5min)
        latest = df_today_5min.iloc[-1]

        # Filters: volume spike + RSI momentum + MACD bullish
        volume_ok = latest["volume"] > (latest["vol_ma_20"] * min_volume_mult)
        rsi_ok = latest["rsi"] > rsi_thresh if pd.notna(latest["rsi"]) else False
        macd_ok = latest["macd_bullish"]

        # Price action: breakout above PDH or gap up from yesterday close
        yday_close = df_yesterday["close"].iloc[-1] if not df_yesterday.empty else 0
        breakout_ok = latest["close"] > pdh or latest["open"] > yday_close

        if not (volume_ok and rsi_ok and macd_ok and breakout_ok):
            return None

        entry_price = latest["close"]
        recent_low = df_today_5min["low"].iloc[-5:].min()  # last 5 candles
        stop_price = recent_low * 0.995  # 0.5% below recent low
        stop_dist = entry_price - stop_price
        target_price = entry_price + (stop_dist * 1.5)  # 1.5:1 RR

        return {
            "symbol": symbol,
            "instrument_key": instrument_key,
            "entry_price": round(entry_price, 2),
            "stop_price": round(stop_price, 2),
            "target_price": round(target_price, 2),
            "rsk_reward": 1.5,
            "volume_mult": round(latest["volume"] / (latest["vol_ma_20"] or 1), 1),
            "rsi": round(latest["rsi"], 1),
            "macd_hist": round(latest["macd_hist"], 4),
            "candle_time": latest["timestamp"],
        }

    except Exception as e:
        print(f"  {symbol}: Error — {e}")
        return None


def main():
    parser = argparse.ArgumentParser(description="Intraday screener for 9:15 AM setups")
    parser.add_argument("--min-volume", type=float, default=1.5, help="Min volume multiplier vs 20-MA (default: 1.5)")
    parser.add_argument("--rsi-threshold", type=int, default=50, help="Min RSI for entry (default: 50)")
    parser.add_argument("--limit", type=int, default=50, help="Max stocks to show (default: 50)")
    parser.add_argument("--watchlist", type=str, default=None, help="Comma-separated instrument keys (default: NSE top 50)")
    args = parser.parse_args()

    if not ACCESS_TOKEN:
        print("ERROR: UPSTOX_ACCESS_TOKEN not set in .env")
        return

    # Check market is open (9:15 AM to 3:30 PM IST)
    now = datetime.now()
    market_open = time(9, 15)
    market_close = time(15, 30)
    if not (market_open <= now.time() <= market_close):
        print(f"Market closed. Screener runs 9:15 AM - 3:30 PM IST. Current time: {now.strftime('%H:%M %Z')}")
        return

    instruments = args.watchlist.split(",") if args.watchlist else DEFAULT_WATCHLIST

    print(f"\n📊 Intraday Screener — {now.strftime('%Y-%m-%d %H:%M IST')}")
    print(f"   Scanning {len(instruments)} stocks for 9:15 AM setups...")
    print(f"   Min volume: {args.min_volume}x MA  |  RSI > {args.rsi_threshold}  |  MACD bullish\n")

    setups = []
    for i, key in enumerate(instruments, 1):
        symbol = key.split("|")[1]
        print(f"  [{i:3d}] {symbol:12s} ... ", end="", flush=True)
        result = scan_stock(key, symbol, args.min_volume, args.rsi_threshold)
        if result:
            setups.append(result)
            print(f"✓ Entry {result['entry_price']}")
        else:
            print("—")

    if not setups:
        print(f"\n❌ No setups found matching your filters.")
        return

    # Rank by risk/reward ratio (higher target relative to stop)
    setups.sort(key=lambda x: x["volume_mult"], reverse=True)

    print(f"\n🎯 Found {len(setups)} setups (top {min(args.limit, len(setups))})\n")
    print(f"{'Symbol':<8} {'Entry':>8} {'Stop':>8} {'Target':>8} {'R:R':>5} {'Vol*':>6} {'RSI':>6} {'Time (IST)':>19}")
    print("─" * 85)

    for setup in setups[:args.limit]:
        print(
            f"{setup['symbol']:<8} "
            f"${setup['entry_price']:>7.2f} "
            f"${setup['stop_price']:>7.2f} "
            f"${setup['target_price']:>7.2f} "
            f"{setup['rsk_reward']:>4.1f}x "
            f"{setup['volume_mult']:>5.1f}x "
            f"{setup['rsi']:>5.1f} "
            f"{setup['candle_time'].strftime('%Y-%m-%d %H:%M')}"
        )


if __name__ == "__main__":
    main()

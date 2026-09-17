"""
Backtests the EMA-crossover + volume-confirmation strategy against real
historical data from Upstox, across your whole F&O watchlist.

No live/paper trading here — this just replays the past to see how the
strategy WOULD have performed. Run auth.py first if your token has expired.

Two modes, both callable as a library (used by the web dashboard) or
standalone via `python3 backtest.py`:
  - run_backtest(): single run with the strategy's current fixed settings
  - run_optimize(): sweeps Target%/Stop-loss%/Volume-threshold combinations
    against real historical data and ranks them by actual net return

Historical lookback is capped by what Upstox's API actually allows —
empirically confirmed: 1-minute candles ~30 days, 30-minute candles ~92
days, daily candles 10+ years. 5min/15min need 1-minute granularity so
they're stuck at the ~30-day cap; 1hour is built from 30-minute candles
instead of resampled 1-minute data specifically to get a much longer
window (~90 days instead of ~30).
"""
import itertools
import os
import time
from datetime import date, timedelta

import pandas as pd
import requests
from dotenv import load_dotenv

from full_watchlist import FULL_WATCHLIST as WATCHLIST
from strategy import add_signals

ENV_PATH = os.path.join(os.path.dirname(__file__), ".env")
load_dotenv(ENV_PATH)
ACCESS_TOKEN = os.getenv("UPSTOX_ACCESS_TOKEN")

# Used only when run standalone (python3 backtest.py) — the dashboard's
# "Run Backtest" button passes its own timeframe instead.
TIMEFRAME = "5minute"

# Max safe lookback per timeframe, confirmed empirically against Upstox's
# actual API limits (kept a small safety margin under each hard limit).
LOOKBACK_DAYS_INTRADAY = 28   # 5minute / 15minute — capped by the 1-minute-candle ~30-day API limit
LOOKBACK_DAYS_1HOUR = 88      # 1hour — built from 30-minute candles, ~92-day API limit
LOOKBACK_DAYS_DAILY = 3600    # 1day — confirmed working out to 10 years

CAPITAL = 100000.0
RISK_PCT = 1.0
STOP_PCT = 1.0


def _headers():
    return {"Authorization": f"Bearer {ACCESS_TOKEN}", "Accept": "application/json"}


def _fetch_candles(instrument_key: str, interval: str, from_date: str, to_date: str) -> pd.DataFrame:
    url = f"https://api.upstox.com/v2/historical-candle/{instrument_key}/{interval}/{to_date}/{from_date}"
    resp = requests.get(url, headers=_headers())
    resp.raise_for_status()
    candles = resp.json()["data"]["candles"]
    df = pd.DataFrame(candles, columns=["timestamp", "open", "high", "low", "close", "volume", "oi"])
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    return df.sort_values("timestamp").reset_index(drop=True)


def get_historical_minute_candles(instrument_key: str, from_date: str, to_date: str) -> pd.DataFrame:
    return _fetch_candles(instrument_key, "1minute", from_date, to_date)


def get_historical_30minute_candles(instrument_key: str, from_date: str, to_date: str) -> pd.DataFrame:
    return _fetch_candles(instrument_key, "30minute", from_date, to_date)


def get_historical_daily_candles(instrument_key: str, from_date: str, to_date: str) -> pd.DataFrame:
    return _fetch_candles(instrument_key, "day", from_date, to_date)


def resample(df: pd.DataFrame, minutes: int) -> pd.DataFrame:
    if df.empty:
        return df
    df = df.set_index("timestamp")
    out = df.resample(f"{minutes}min").agg({
        "open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum",
    }).dropna(subset=["open"]).reset_index()
    return out


def _default_date_range(timeframe: str) -> tuple:
    to_date = date.today().isoformat()
    lookback = {
        "5minute": LOOKBACK_DAYS_INTRADAY, "15minute": LOOKBACK_DAYS_INTRADAY,
        "1hour": LOOKBACK_DAYS_1HOUR, "1day": LOOKBACK_DAYS_DAILY,
    }[timeframe]
    from_date = (date.today() - timedelta(days=lookback)).isoformat()
    return from_date, to_date


def get_backtest_candles(instrument_key: str, timeframe: str, from_date: str = None, to_date: str = None) -> pd.DataFrame:
    default_from, default_to = _default_date_range(timeframe)
    from_date = from_date or default_from
    to_date = to_date or default_to

    if timeframe == "1day":
        return get_historical_daily_candles(instrument_key, from_date, to_date)

    if timeframe == "1hour":
        raw = get_historical_30minute_candles(instrument_key, from_date, to_date)
        return resample(raw, 60)

    minutes = {"5minute": 5, "15minute": 15}[timeframe]
    raw = get_historical_minute_candles(instrument_key, from_date, to_date)
    return resample(raw, minutes)


# ---------------------------------------------------------------------------
# Single-run backtest (existing "Run Backtest" button — fixed strategy settings)
# ---------------------------------------------------------------------------

def backtest_symbol(symbol: str, instrument_key: str, timeframe: str) -> list:
    df = get_backtest_candles(instrument_key, timeframe)
    if df.empty:
        return []
    df = add_signals(df)

    trades = []
    position = None

    for row in df.itertuples():
        if position is None and bool(row.buy_signal):
            stop_price = row.close * (1 - STOP_PCT / 100)
            stop_dist = row.close - stop_price
            if stop_dist <= 0:
                continue
            qty = max(int((CAPITAL * RISK_PCT / 100) / stop_dist), 1)
            position = {"entry_time": row.timestamp, "entry_price": row.close, "qty": qty, "stop_price": stop_price}

        elif position is not None and bool(row.sell_signal):
            pnl = (row.close - position["entry_price"]) * position["qty"]
            trades.append({**position, "exit_time": row.timestamp, "exit_price": row.close, "pnl": pnl, "exit_reason": "SIGNAL"})
            position = None

        elif position is not None and row.close <= position["stop_price"]:
            pnl = (row.close - position["entry_price"]) * position["qty"]
            trades.append({**position, "exit_time": row.timestamp, "exit_price": row.close, "pnl": pnl, "exit_reason": "STOP"})
            position = None

    for t in trades:
        t["symbol"] = symbol
    return trades


def summarize(all_trades: list) -> dict:
    df = pd.DataFrame(all_trades)
    wins = df[df["pnl"] > 0]
    losses = df[df["pnl"] <= 0]
    total_pnl = df["pnl"].sum()
    win_rate = len(wins) / len(df) * 100
    profit_factor = wins["pnl"].sum() / abs(losses["pnl"].sum()) if len(losses) and losses["pnl"].sum() != 0 else float("inf")
    return {
        "total_trades": len(df), "winning_trades": len(wins), "losing_trades": len(losses),
        "win_rate": round(win_rate, 1), "total_pnl": round(float(total_pnl), 2),
        "profit_factor": round(float(profit_factor), 2) if profit_factor != float("inf") else None,
        "avg_win": round(float(wins["pnl"].mean()), 2) if len(wins) else None,
        "avg_loss": round(float(losses["pnl"].mean()), 2) if len(losses) else None,
        "largest_win": round(float(df["pnl"].max()), 2),
        "largest_loss": round(float(df["pnl"].min()), 2),
    }


def run_backtest(timeframe: str, on_progress=None) -> dict:
    """
    on_progress(done_count, total_count, symbol) is called after each stock,
    if provided — used by the dashboard to show live progress.
    Returns {"timeframe", "trades", "summary"} — summary is None if no trades fired.
    """
    all_trades = []
    symbols = list(WATCHLIST.items())
    for i, (symbol, info) in enumerate(symbols):
        try:
            trades = backtest_symbol(symbol, info["instrument_key"], timeframe)
            all_trades.extend(trades)
        except Exception:
            pass
        if on_progress:
            on_progress(i + 1, len(symbols), symbol)
        time.sleep(0.3)  # gentle pacing — a fast burst across 210 stocks trips Upstox/Cloudflare's rate limiter

    if not all_trades:
        return {"timeframe": timeframe, "trades": [], "summary": None}

    df = pd.DataFrame(all_trades)
    df.to_csv("backtest_trades.csv", index=False)

    return {"timeframe": timeframe, "trades": all_trades, "summary": summarize(all_trades)}


# ---------------------------------------------------------------------------
# Optimize mode — sweeps Target%/Stop-loss%/Volume-threshold combinations
# against real historical data, cost-adjusted, ranked by actual net return.
# ---------------------------------------------------------------------------

def _frange(lo: float, hi: float, step: float) -> list:
    if step <= 0:
        return [lo]
    out = []
    v = lo
    while v <= hi + 1e-9:
        out.append(round(v, 4))
        v += step
    return out


def fetch_indicator_data(instrument_key: str, timeframe: str, from_date: str, to_date: str,
                          fast_len: int = 9, slow_len: int = 21, vol_ma_len: int = 20):
    """
    Fetches candles once and precomputes the parts of the strategy that
    DON'T depend on the swept parameters (EMAs, volume moving average) —
    each of the (potentially hundreds of) parameter combinations then only
    needs to recompute the cheap, vectorized volume-threshold comparison
    and re-run the trade simulation, not re-fetch or re-crunch from scratch.
    """
    df = get_backtest_candles(instrument_key, timeframe, from_date, to_date)
    if df.empty or len(df) < slow_len:
        return None
    df = df.copy()
    df["fast_ema"] = df["close"].ewm(span=fast_len, adjust=False).mean()
    df["slow_ema"] = df["close"].ewm(span=slow_len, adjust=False).mean()
    df["vol_ma"] = df["volume"].rolling(vol_ma_len).mean()
    return df


def simulate_trades(df: pd.DataFrame, target_pct: float, stoploss_pct: float, vol_mult: float, cost_pct: float) -> list:
    """df must already have fast_ema/slow_ema/vol_ma columns (see fetch_indicator_data)."""
    vol_spike = df["volume"] > (df["vol_ma"] * vol_mult)
    bull_cross = (df["fast_ema"] > df["slow_ema"]) & (df["fast_ema"].shift(1) <= df["slow_ema"].shift(1))
    bear_cross = (df["fast_ema"] < df["slow_ema"]) & (df["fast_ema"].shift(1) >= df["slow_ema"].shift(1))
    buy_signal = (bull_cross & vol_spike).to_numpy()
    sell_signal = (bear_cross & vol_spike).to_numpy()
    closes = df["close"].to_numpy()

    trades = []
    position = None

    for i in range(len(df)):
        price = closes[i]
        if position is None and buy_signal[i]:
            position = {
                "entry_price": price,
                "target_price": price * (1 + target_pct / 100),
                "stop_price": price * (1 - stoploss_pct / 100),
            }
        elif position is not None:
            hit_target = price >= position["target_price"]
            hit_stop = price <= position["stop_price"]
            opposite = bool(sell_signal[i])
            if hit_target or hit_stop or opposite:
                raw_return_pct = (price - position["entry_price"]) / position["entry_price"] * 100
                net_return_pct = raw_return_pct - cost_pct
                reason = "TARGET" if hit_target else ("STOP" if hit_stop else "SIGNAL")
                trades.append({"return_pct": net_return_pct, "reason": reason})
                position = None

    return trades


def run_optimize(timeframe: str, from_date: str, to_date: str, cost_pct: float,
                  target_range: tuple, stoploss_range: tuple, volratio_range: tuple,
                  min_trades: int = 5, on_progress=None) -> dict:
    """
    *_range tuples are (min, max, step). Returns a dict with the combination
    list actually tested and the results (filtered by min_trades, sorted by
    total net return descending).
    """
    targets = _frange(*target_range)
    stoplosses = _frange(*stoploss_range)
    volratios = _frange(*volratio_range)
    combos = list(itertools.product(targets, stoplosses, volratios))

    symbols = list(WATCHLIST.items())
    indicator_data = {}
    for i, (symbol, info) in enumerate(symbols):
        try:
            df = fetch_indicator_data(info["instrument_key"], timeframe, from_date, to_date)
            if df is not None:
                indicator_data[symbol] = df
        except Exception:
            pass
        if on_progress:
            on_progress("fetch", i + 1, len(symbols), symbol)
        time.sleep(0.3)  # gentle pacing — same protection as run_backtest()

    results = []
    for c_i, (target_pct, stoploss_pct, vol_mult) in enumerate(combos):
        all_returns = []
        wins = 0
        for symbol, df in indicator_data.items():
            trades = simulate_trades(df, target_pct, stoploss_pct, vol_mult, cost_pct)
            for t in trades:
                all_returns.append(t["return_pct"])
                if t["return_pct"] > 0:
                    wins += 1

        if len(all_returns) >= min_trades:
            total_return = float(sum(all_returns))
            results.append({
                "target_pct": target_pct, "stoploss_pct": stoploss_pct, "vol_ratio": vol_mult,
                "trades": len(all_returns),
                "win_rate": round(wins / len(all_returns) * 100, 1),
                "total_return_pct": round(total_return, 2),
                "avg_return_pct": round(total_return / len(all_returns), 3),
            })

        if on_progress:
            on_progress("optimize", c_i + 1, len(combos), f"target={target_pct} sl={stoploss_pct} vol={vol_mult}")

    results.sort(key=lambda r: r["total_return_pct"], reverse=True)

    return {
        "timeframe": timeframe, "from_date": from_date, "to_date": to_date, "cost_pct": cost_pct,
        "combinations_tested": len(combos), "combinations_kept": len(results), "results": results,
    }


def main():
    print(f"Backtesting {len(WATCHLIST)} stocks | timeframe: {TIMEFRAME}\n")
    result = run_backtest(TIMEFRAME, on_progress=lambda done, total, sym: print(f"[{done}/{total}] {sym}"))

    if result["summary"] is None:
        print("\nNo trades were generated in this window.")
        return

    s = result["summary"]
    print("\n" + "=" * 50)
    print("BACKTEST SUMMARY")
    print("=" * 50)
    print(f"Total trades:     {s['total_trades']}")
    print(f"Winning trades:   {s['winning_trades']} ({s['win_rate']}%)")
    print(f"Losing trades:    {s['losing_trades']}")
    print(f"Total P&L:        Rs {s['total_pnl']:,.2f}")
    print(f"Profit factor:    {s['profit_factor'] if s['profit_factor'] is not None else 'inf'}")
    print(f"Avg win:          Rs {s['avg_win']:,.2f}" if s['avg_win'] is not None else "Avg win:          N/A")
    print(f"Avg loss:         Rs {s['avg_loss']:,.2f}" if s['avg_loss'] is not None else "Avg loss:         N/A")
    print(f"Largest win:      Rs {s['largest_win']:,.2f}")
    print(f"Largest loss:     Rs {s['largest_loss']:,.2f}")
    print(f"\nFull trade log saved to backtest_trades.csv")


if __name__ == "__main__":
    main()

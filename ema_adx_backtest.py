"""
One-year backtest of the "EMA/ADX Strategy + Volume-Locked Backtest" Pine
strategy (Heikin Ashi, 15-minute execution timeframe).

A bar-for-bar port of the Pine rules:
  - Heikin Ashi candles are built from the real 15-minute candles; EMA 9,
    SMA 18, DMI/ADX 14 and ATR 14 all run on the Heikin Ashi values
  - long setup:  HA close > EMA9, ADX > 23, +DI > -DI, volume > its 20-bar
    average, HA ATR > its 20-bar average, HA body >= 50% of HA range,
    EMA9 rising over 2 bars, |+DI - -DI| > 8      (short is the mirror)
  - entry on the first bar a setup turns true while flat
  - exit when the HA close crosses the SMA 18 against the position
  - orders fill at the NEXT bar's real open, as TradingView's strategy
    engine does for orders placed on a confirmed bar
  - positions carry overnight, as in the Pine (use --intraday to square off)

VOLUME ON INDICES. The Pine makes "volume > its average" mandatory, but
Upstox's index candles carry no volume (TradingView shows the constituents'
combined volume there). For NIFTY and BANKNIFTY this script rebuilds that
proxy by summing the 15-minute volume of the index's constituent stocks
from the candle cache. It is a stand-in, not TradingView's exact series, so
individual signals can differ from the chart; --no-volume-filter shows how
much the filter matters.

Sizing follows the Pine: 100% of equity per trade, compounded. Max drawdown
is measured on that equity curve at trade closes. TradingView applies no
commission to this script; results are shown gross (comparable to the
Strategy Tester) and net of --cost.

Usage:
    python3 ema_adx_backtest.py                       # NIFTY + BANKNIFTY
    python3 ema_adx_backtest.py --intraday
    python3 ema_adx_backtest.py --no-volume-filter
    python3 ema_adx_backtest.py --symbols RELIANCE,INFY,TCS
    python3 ema_adx_backtest.py --adx-threshold 25 --cost 0.03
"""
import argparse
import os
import sys
from datetime import date, timedelta

import numpy as np
import pandas as pd

from full_watchlist import FULL_WATCHLIST
from sniper_backtest import BASE_DIR, TIMEFRAMES, fetch_candles

DEFAULT_COST_PCT = 0.05

# Constituents used to rebuild an index volume series. Only the names present
# in the watchlist are used; membership drifts over time, which is fine for a
# filter that only asks whether volume is above its own recent average.
INDEX_CONSTITUENTS = {
    "NIFTY": [
        "ADANIENT", "ADANIPORTS", "APOLLOHOSP", "ASIANPAINT", "AXISBANK", "BAJAJ-AUTO", "BAJFINANCE",
        "BAJAJFINSV", "BEL", "BHARTIARTL", "CIPLA", "COALINDIA", "DRREDDY", "EICHERMOT", "ETERNAL",
        "GRASIM", "HCLTECH", "HDFCBANK", "HDFCLIFE", "HINDALCO", "HINDUNILVR", "ICICIBANK", "INDIGO",
        "INFY", "ITC", "JIOFIN", "JSWSTEEL", "KOTAKBANK", "LT", "M&M", "MARUTI", "MAXHEALTH",
        "NESTLEIND", "NTPC", "ONGC", "POWERGRID", "RELIANCE", "SBILIFE", "SBIN", "SHRIRAMFIN",
        "SUNPHARMA", "TATACONSUM", "TATASTEEL", "TCS", "TECHM", "TITAN", "TRENT", "ULTRACEMCO", "WIPRO",
    ],
    "BANKNIFTY": [
        "AUBANK", "AXISBANK", "BANKBARODA", "CANBK", "FEDERALBNK", "HDFCBANK", "ICICIBANK",
        "IDFCFIRSTB", "INDUSINDBK", "KOTAKBANK", "PNB", "SBIN", "UNIONBANK", "YESBANK",
    ],
}


def rma(series: pd.Series, length: int) -> pd.Series:
    """Wilder's moving average — Pine's ta.rma."""
    return series.ewm(alpha=1 / length, adjust=False).mean()


def heikin_ashi(df: pd.DataFrame) -> pd.DataFrame:
    o, h, l, c = (df[x].to_numpy(dtype=float) for x in ("open", "high", "low", "close"))
    ha_close = (o + h + l + c) / 4
    ha_open = np.empty(len(df))
    ha_open[0] = (o[0] + c[0]) / 2
    for i in range(1, len(df)):
        ha_open[i] = (ha_open[i - 1] + ha_close[i - 1]) / 2
    return pd.DataFrame({
        "open": ha_open,
        "high": np.maximum(h, np.maximum(ha_open, ha_close)),
        "low": np.minimum(l, np.minimum(ha_open, ha_close)),
        "close": ha_close,
    })


def build_signals(df: pd.DataFrame, volume: pd.Series, a) -> pd.DataFrame:
    ha = heikin_ashi(df)
    ema = ha["close"].ewm(span=a.ema, adjust=False).mean()
    sma = ha["close"].rolling(a.sma).mean()

    prev_close = ha["close"].shift(1)
    tr = pd.concat([ha["high"] - ha["low"], (ha["high"] - prev_close).abs(),
                    (ha["low"] - prev_close).abs()], axis=1).max(axis=1)
    up, down = ha["high"].diff(), -ha["low"].diff()
    plus_dm = pd.Series(np.where((up > down) & (up > 0), up, 0.0))
    minus_dm = pd.Series(np.where((down > up) & (down > 0), down, 0.0))
    tr_rma = rma(tr, a.adx_length)
    di_plus = 100 * rma(plus_dm, a.adx_length) / tr_rma
    di_minus = 100 * rma(minus_dm, a.adx_length) / tr_rma
    di_sum = (di_plus + di_minus).replace(0, 1)
    adx = 100 * rma((di_plus - di_minus).abs() / di_sum, a.adx_length)
    atr = rma(tr, 14)

    high_volume = (volume > volume.rolling(20).mean()) if not a.no_volume_filter else pd.Series(True, index=df.index)
    volatility_ok = atr > atr.rolling(20).mean()
    candle_range = ha["high"] - ha["low"]
    body_ok = (candle_range > 0) & ((ha["close"] - ha["open"]).abs() / candle_range.replace(0, np.nan) >= 0.5)
    spread_ok = (di_plus - di_minus).abs() > 8
    common = (adx > a.adx_threshold) & high_volume & volatility_ok & body_ok & spread_ok

    long_setup = (ha["close"] > ema) & (di_plus > di_minus) & (ema > ema.shift(2)) & common
    short_setup = (ha["close"] < ema) & (di_minus > di_plus) & (ema < ema.shift(2)) & common

    return pd.DataFrame({
        "long_trigger": long_setup & ~long_setup.shift(1, fill_value=False),
        "short_trigger": short_setup & ~short_setup.shift(1, fill_value=False),
        "long_exit": ha["close"] < sma,
        "short_exit": ha["close"] > sma,
    })


def simulate(df: pd.DataFrame, sig: pd.DataFrame, cost_pct: float, intraday: bool) -> list:
    ts = df["timestamp"].to_numpy()
    opens, closes = df["open"].to_numpy(dtype=float), df["close"].to_numpy(dtype=float)
    long_trig, short_trig = sig["long_trigger"].to_numpy(), sig["short_trigger"].to_numpy()
    long_exit, short_exit = sig["long_exit"].to_numpy(), sig["short_exit"].to_numpy()
    session = df["timestamp"].dt.date
    last_bar = (df.groupby(session.values).cumcount(ascending=False) == 0).to_numpy()
    n = len(df)

    trades = []
    pos, entry_i, entry_px = 0, -1, 0.0

    def close_trade(i, price, reason):
        gross = pos * (price - entry_px) / entry_px * 100
        trades.append({
            "side": "LONG" if pos > 0 else "SHORT",
            "entry_time": ts[entry_i], "entry_price": round(entry_px, 2),
            "exit_time": ts[i], "exit_price": round(price, 2),
            "bars_held": i - entry_i, "exit_reason": reason,
            "points": round(pos * (price - entry_px), 2),
            "gross_pct": round(gross, 4), "return_pct": round(gross - cost_pct, 4),
        })

    for i in range(n - 1):
        # Decisions are made on bar i's close; the order fills at bar i+1's open.
        if pos != 0:
            if intraday and last_bar[i]:
                close_trade(i, closes[i], "EOD")
                pos = 0
            elif (long_exit[i] if pos > 0 else short_exit[i]):
                close_trade(i + 1, opens[i + 1], "SMA")
                pos = 0
        elif not (intraday and last_bar[i]):
            if long_trig[i] or short_trig[i]:
                pos, entry_i, entry_px = (1 if long_trig[i] else -1), i + 1, opens[i + 1]

    if pos != 0:
        close_trade(n - 1, closes[n - 1], "OPEN")
    return trades


def report(trades: pd.DataFrame, col: str) -> dict:
    r = trades[col]
    wins, losses = r[r > 0], r[r <= 0]
    equity = (1 + r / 100).cumprod()
    drawdown = (1 - equity / equity.cummax()).max() * 100

    streak = worst = 0
    for x in r:
        streak = streak + 1 if x <= 0 else 0
        worst = max(worst, streak)

    return {
        "trades": len(r), "win_rate": len(wins) / len(r) * 100,
        "net_return": (equity.iloc[-1] - 1) * 100, "max_dd": drawdown,
        "pf": wins.sum() / -losses.sum() if losses.sum() < 0 else float("nan"),
        "avg": r.mean(), "avg_win": wins.mean() if len(wins) else 0.0,
        "avg_loss": losses.mean() if len(losses) else 0.0, "worst_streak": worst,
    }


def index_volume(symbol: str, timestamps: pd.Series, timeframe: str, from_date: date, to_date: date):
    members = [m for m in INDEX_CONSTITUENTS.get(symbol, []) if m in FULL_WATCHLIST]
    total = pd.Series(0.0, index=pd.DatetimeIndex(timestamps))
    used = 0
    for m in members:
        c = fetch_candles(m, FULL_WATCHLIST[m]["instrument_key"], timeframe, from_date, to_date)
        if c.empty:
            continue
        c_ts = pd.to_datetime(c["timestamp"], utc=True).dt.tz_convert("Asia/Kolkata")
        total = total.add(pd.Series(c["volume"].to_numpy(dtype=float), index=pd.DatetimeIndex(c_ts)), fill_value=0)
        used += 1
    return total.reindex(pd.DatetimeIndex(timestamps)).fillna(0).reset_index(drop=True), used


def main():
    p = argparse.ArgumentParser(description="Backtest the Heikin Ashi EMA/ADX strategy")
    p.add_argument("--symbols", default="NIFTY,BANKNIFTY", help="comma-separated, from the full watchlist")
    p.add_argument("--timeframe", default="15minute", choices=["1minute", "5minute", "15minute", "1hour"])
    p.add_argument("--years", type=float, default=1.0)
    p.add_argument("--ema", type=int, default=9, help="entry EMA length")
    p.add_argument("--sma", type=int, default=18, help="exit SMA length")
    p.add_argument("--adx-length", type=int, default=14)
    p.add_argument("--adx-threshold", type=float, default=23)
    p.add_argument("--no-volume-filter", action="store_true", help="drop the 'volume above average' rule")
    p.add_argument("--intraday", action="store_true", help="square off at the session close instead of carrying overnight")
    p.add_argument("--cost", type=float, default=DEFAULT_COST_PCT, help="round-trip cost %% for the net figures")
    args = p.parse_args()
    assert args.timeframe in TIMEFRAMES

    to_date = date.today()
    from_date = to_date - timedelta(days=int(365 * args.years))
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]

    print(f"EMA/ADX Heikin Ashi backtest | {args.timeframe} | {from_date} -> {to_date}")
    print(f"EMA {args.ema} / SMA {args.sma} / ADX > {args.adx_threshold} | "
          f"volume filter {'OFF' if args.no_volume_filter else 'on'} | "
          f"{'square off at close' if args.intraday else 'carry overnight'} | "
          f"fills at next bar open | cost {args.cost}% for net figures\n")

    logs = []
    for symbol in symbols:
        if symbol not in FULL_WATCHLIST:
            print(f"{symbol}: not in the watchlist, skipping")
            continue
        df = fetch_candles(symbol, FULL_WATCHLIST[symbol]["instrument_key"], args.timeframe, from_date, to_date)
        if df.empty or len(df) < 200:
            print(f"{symbol}: no usable candles")
            continue
        df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True).dt.tz_convert("Asia/Kolkata")
        df = df.reset_index(drop=True)

        volume, note = df["volume"].astype(float), ""
        if not args.no_volume_filter and volume.sum() == 0:
            volume, used = index_volume(symbol, df["timestamp"], args.timeframe, from_date, to_date)
            if used == 0:
                print(f"{symbol}: no volume and no constituent proxy — rerun with --no-volume-filter")
                continue
            note = f"  (volume = sum of {used} constituent stocks)"

        trades = simulate(df, build_signals(df, volume, args), args.cost, args.intraday)
        if not trades:
            print(f"{symbol}: no trades")
            continue
        tdf = pd.DataFrame(trades)
        tdf.insert(0, "symbol", symbol)
        logs.append(tdf)

        g, n = report(tdf, "gross_pct"), report(tdf, "return_pct")
        longs, shorts = tdf[tdf["side"] == "LONG"], tdf[tdf["side"] == "SHORT"]
        print("=" * 64)
        print(f"{symbol} — {df['timestamp'].iloc[0]:%Y-%m-%d} to {df['timestamp'].iloc[-1]:%Y-%m-%d}, "
              f"{len(df):,} bars{note}")
        print("=" * 64)
        print(f"{'':<24}{'gross':>14}{'net of costs':>16}")
        print(f"{'Trades':<24}{g['trades']:>14}{n['trades']:>16}")
        print(f"{'Win ratio':<24}{g['win_rate']:>13.1f}%{n['win_rate']:>15.1f}%")
        print(f"{'Return (compounded)':<24}{g['net_return']:>13.2f}%{n['net_return']:>15.2f}%")
        print(f"{'Max drawdown':<24}{g['max_dd']:>13.2f}%{n['max_dd']:>15.2f}%")
        print(f"{'Profit factor':<24}{g['pf']:>14.2f}{n['pf']:>16.2f}")
        print(f"{'Avg trade':<24}{g['avg']:>13.3f}%{n['avg']:>15.3f}%")
        print(f"{'Avg win / avg loss':<24}{g['avg_win']:>6.2f}% /{g['avg_loss']:>5.2f}%{n['avg_win']:>8.2f}% /{n['avg_loss']:>5.2f}%")
        print(f"{'Worst losing streak':<24}{g['worst_streak']:>14}{n['worst_streak']:>16}")
        print(f"Points: {tdf['points'].sum():,.0f} total, {tdf['points'].mean():.1f} per trade | "
              f"avg hold {tdf['bars_held'].mean():.1f} bars")
        print(f"Long:  {len(longs)} trades, {(longs['gross_pct'] > 0).mean() * 100 if len(longs) else 0:.1f}% win, "
              f"{longs['points'].sum():,.0f} pts | "
              f"Short: {len(shorts)} trades, {(shorts['gross_pct'] > 0).mean() * 100 if len(shorts) else 0:.1f}% win, "
              f"{shorts['points'].sum():,.0f} pts")
        monthly = tdf.groupby(pd.to_datetime(tdf["entry_time"]).dt.strftime("%Y-%m"))["points"].sum()
        print(f"Months in profit: {(monthly > 0).sum()} of {len(monthly)}\n")

    if logs:
        out_csv = os.path.join(BASE_DIR, f"ema_adx_trades_{args.timeframe}.csv")
        pd.concat(logs, ignore_index=True).to_csv(out_csv, index=False)
        print(f"Trade log: {out_csv}")


if __name__ == "__main__":
    sys.exit(main())

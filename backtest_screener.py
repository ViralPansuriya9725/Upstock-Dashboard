"""
Backtests a Chartink-style daily screener condition against 1 year of
history across the full F&O ("futures segment") watchlist.

Screener condition (all must pass, daily timeframe):
  1. Ceil(Max(50, Open + High + Close/3))  <  Close
  2. EMA(close, 13)  <  EMA(close, 9)
  3. Volume  >=  0.50 * previous day's Volume
  4. Close  >  50
  5. Close  >  Open

There's no explicit exit rule in a screener — it only flags days a stock
passes. To backtest it we simulate: buy at NEXT day's open after a signal,
then measure forward returns over several holding periods (1/3/5/10 days)
to see whether the signal actually leads anywhere.

Usage:
  python3 backtest_screener.py
  python3 backtest_screener.py --holding-days 1,3,5,10 --from-date 2024-09-23
"""
import argparse
import os
import time
from datetime import date, timedelta

import pandas as pd
import requests
from dotenv import load_dotenv

from watchlist import WATCHLIST

ENV_PATH = os.path.join(os.path.dirname(__file__), ".env")
load_dotenv(ENV_PATH)
ACCESS_TOKEN = os.getenv("UPSTOX_ACCESS_TOKEN")


def _headers():
    return {"Authorization": f"Bearer {ACCESS_TOKEN}", "Accept": "application/json"}


def get_daily_candles(instrument_key: str, from_date: str, to_date: str) -> pd.DataFrame:
    """Daily candles — confirmed working out to 10 years, no chunking needed."""
    url = f"https://api.upstox.com/v2/historical-candle/{instrument_key}/day/{to_date}/{from_date}"
    resp = requests.get(url, headers=_headers(), timeout=15)
    resp.raise_for_status()
    data = resp.json()
    candles = data.get("data", {}).get("candles", [])
    if not candles:
        return pd.DataFrame()
    df = pd.DataFrame(candles, columns=["timestamp", "open", "high", "low", "close", "volume", "oi"])
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    return df.sort_values("timestamp").reset_index(drop=True)


def apply_screener(df: pd.DataFrame, pivot_formula: str = "literal") -> pd.DataFrame:
    """
    Adds a `passes` boolean column matching the Chartink condition.

    pivot_formula:
      "literal" — exactly as displayed, standard math precedence:
                  Open + High + Close/3  (division binds to Close only)
      "avg"     — the classic (Open+High+Close)/3 pivot, in case the
                  screener builder's grouping was meant to divide the
                  whole sum (division applies before addition either way,
                  so this is the same formula bracketed differently)
      "none"    — drop the pivot condition entirely; keep only the
                  EMA13<EMA9 + volume + price filters (isolates whether
                  the pivot clause is adding or destroying edge)
    """
    if len(df) < 20:
        df = df.copy()
        df["passes"] = False
        return df

    df = df.copy()
    df["ema9"] = df["close"].ewm(span=9, adjust=False).mean()
    df["ema13"] = df["close"].ewm(span=13, adjust=False).mean()

    prev_volume = df["volume"].shift(1)

    base_conditions = (
        (df["ema13"] < df["ema9"])
        & (df["volume"] >= prev_volume * 0.50)
        & (df["close"] > 50)
        & (df["close"] > df["open"])
    )

    if pivot_formula == "none":
        df["passes"] = base_conditions
        return df

    if pivot_formula == "avg":
        expr = (df["open"] + df["high"] + df["close"]) / 3
    else:
        expr = df["open"] + df["high"] + df["close"] / 3

    pivot_raw = pd.concat([pd.Series(50.0, index=df.index), expr], axis=1).max(axis=1)
    df["pivot"] = pivot_raw.apply(lambda v: -(-v // 1))  # ceil without numpy dependency surprises

    df["passes"] = (df["pivot"] < df["close"]) & base_conditions
    return df


def backtest_symbol(symbol: str, instrument_key: str, from_date: str, to_date: str, holding_days: list, pivot_formula: str = "literal") -> list:
    df = get_daily_candles(instrument_key, from_date, to_date)
    if df.empty or len(df) < 25:
        return []

    df = apply_screener(df, pivot_formula)
    closes = df["close"].to_numpy()
    opens = df["open"].to_numpy()
    dates = df["timestamp"].to_numpy()
    passes = df["passes"].to_numpy()

    signals = []
    max_hold = max(holding_days)
    n = len(df)

    for i in range(n - 1):  # need at least the next day's open to enter
        if not passes[i]:
            continue
        if i + 1 >= n:
            continue

        entry_price = opens[i + 1]
        row = {
            "symbol": symbol,
            "signal_date": pd.Timestamp(dates[i]).date().isoformat(),
            "entry_date": pd.Timestamp(dates[i + 1]).date().isoformat(),
            "entry_price": round(float(entry_price), 2),
        }
        for h in holding_days:
            exit_idx = i + 1 + h
            if exit_idx < n:
                exit_price = closes[exit_idx]
                row[f"ret_{h}d_pct"] = round((exit_price - entry_price) / entry_price * 100, 3)
            else:
                row[f"ret_{h}d_pct"] = None
        signals.append(row)

    return signals


def backtest_symbol_stop_target(symbol: str, instrument_key: str, from_date: str, to_date: str,
                                 target_pct: float, stop_pct: float, max_hold_days: int,
                                 pivot_formula: str = "avg") -> list:
    """
    Same signal, different exit: buy at next day's open, then each
    subsequent day check Low against the stop and High against the target
    (stop checked first — conservative, avoids assuming a favorable same-day
    order of price movement). If neither is touched within max_hold_days,
    exit at that final day's close (TIME exit).
    """
    df = get_daily_candles(instrument_key, from_date, to_date)
    if df.empty or len(df) < 25:
        return []

    df = apply_screener(df, pivot_formula)
    opens = df["open"].to_numpy()
    highs = df["high"].to_numpy()
    lows = df["low"].to_numpy()
    closes = df["close"].to_numpy()
    dates = df["timestamp"].to_numpy()
    passes = df["passes"].to_numpy()
    n = len(df)

    trades = []
    i = 0
    while i < n - 1:
        if not passes[i]:
            i += 1
            continue

        entry_idx = i + 1
        entry_price = float(opens[entry_idx])
        target_price = entry_price * (1 + target_pct / 100)
        stop_price = entry_price * (1 - stop_pct / 100)

        exit_idx = None
        exit_price = None
        exit_reason = None
        last_checked = entry_idx
        for j in range(entry_idx, min(entry_idx + max_hold_days, n)):
            last_checked = j
            if lows[j] <= stop_price:
                exit_idx, exit_price, exit_reason = j, stop_price, "STOP"
                break
            if highs[j] >= target_price:
                exit_idx, exit_price, exit_reason = j, target_price, "TARGET"
                break

        if exit_idx is None:
            exit_idx, exit_price, exit_reason = last_checked, float(closes[last_checked]), "TIME"

        pnl_pct = (exit_price - entry_price) / entry_price * 100
        trades.append({
            "symbol": symbol,
            "signal_date": pd.Timestamp(dates[i]).date().isoformat(),
            "entry_date": pd.Timestamp(dates[entry_idx]).date().isoformat(),
            "entry_price": round(entry_price, 2),
            "exit_date": pd.Timestamp(dates[exit_idx]).date().isoformat(),
            "exit_price": round(exit_price, 2),
            "exit_reason": exit_reason,
            "days_held": int(exit_idx - entry_idx),
            "pnl_pct": round(pnl_pct, 3),
        })

        i += 1  # don't skip past overlapping later signals on the same stock

    return trades


def summarize_stop_target(trades_df: pd.DataFrame) -> dict:
    wins = trades_df[trades_df["pnl_pct"] > 0]
    losses = trades_df[trades_df["pnl_pct"] <= 0]
    total = len(trades_df)
    gross_win = wins["pnl_pct"].sum()
    gross_loss = abs(losses["pnl_pct"].sum())
    return {
        "total_trades": total,
        "win_rate_pct": round(len(wins) / total * 100, 1) if total else None,
        "avg_pnl_pct": round(trades_df["pnl_pct"].mean(), 3) if total else None,
        "median_pnl_pct": round(trades_df["pnl_pct"].median(), 3) if total else None,
        "avg_days_held": round(trades_df["days_held"].mean(), 1) if total else None,
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss else None,
        "target_hits": int((trades_df["exit_reason"] == "TARGET").sum()),
        "stop_hits": int((trades_df["exit_reason"] == "STOP").sum()),
        "time_exits": int((trades_df["exit_reason"] == "TIME").sum()),
        "best_pct": round(trades_df["pnl_pct"].max(), 2) if total else None,
        "worst_pct": round(trades_df["pnl_pct"].min(), 2) if total else None,
    }


def summarize(signals_df: pd.DataFrame, holding_days: list) -> pd.DataFrame:
    rows = []
    for h in holding_days:
        col = f"ret_{h}d_pct"
        s = signals_df[col].dropna()
        if s.empty:
            continue
        wins = s[s > 0]
        rows.append({
            "holding_days": h,
            "signals": len(s),
            "win_rate_pct": round(len(wins) / len(s) * 100, 1),
            "avg_return_pct": round(s.mean(), 3),
            "median_return_pct": round(s.median(), 3),
            "best_pct": round(s.max(), 2),
            "worst_pct": round(s.min(), 2),
        })
    return pd.DataFrame(rows)


def main():
    parser = argparse.ArgumentParser(description="Backtest the Chartink daily screener over 1 year of F&O stocks")
    parser.add_argument("--holding-days", type=str, default="1,3,5,10", help="Comma-separated holding periods in trading days")
    parser.add_argument("--from-date", type=str, default=None, help="Start date YYYY-MM-DD (default: 1 year ago)")
    parser.add_argument("--to-date", type=str, default=None, help="End date YYYY-MM-DD (default: today)")
    parser.add_argument("--out", type=str, default="backtest_screener_signals.csv")
    parser.add_argument("--pivot-formula", type=str, default="literal", choices=["literal", "avg", "none"],
                         help="'literal' = Open+High+Close/3 as displayed; 'avg' = (Open+High+Close)/3; 'none' = drop the pivot condition, EMA+volume+price filters only")
    parser.add_argument("--exit-mode", type=str, default="fixed", choices=["fixed", "stop_target"],
                         help="'fixed' = forward returns at fixed holding periods; 'stop_target' = target/stop-loss exit")
    parser.add_argument("--target-pct", type=float, default=3.0, help="Target %% above entry (stop_target mode)")
    parser.add_argument("--stop-pct", type=float, default=1.5, help="Stop-loss %% below entry (stop_target mode)")
    parser.add_argument("--max-hold-days", type=int, default=10, help="Max trading days to hold before a TIME exit (stop_target mode)")
    args = parser.parse_args()

    if not ACCESS_TOKEN:
        print("ERROR: UPSTOX_ACCESS_TOKEN not set in .env")
        return

    holding_days = [int(x) for x in args.holding_days.split(",")]
    to_date = args.to_date or date.today().isoformat()
    from_date = args.from_date or (date.today() - timedelta(days=365)).isoformat()

    symbols = list(WATCHLIST.items())
    print(f"Backtesting screener over {len(symbols)} F&O stocks, {from_date} → {to_date} "
          f"(pivot_formula={args.pivot_formula}, exit_mode={args.exit_mode})\n")

    if args.exit_mode == "stop_target":
        print(f"Target: +{args.target_pct}%  Stop: -{args.stop_pct}%  Max hold: {args.max_hold_days} days\n")
        all_trades = []
        for i, (symbol, info) in enumerate(symbols, 1):
            print(f"  [{i:3d}/{len(symbols)}] {symbol:12s} ... ", end="", flush=True)
            try:
                trades = backtest_symbol_stop_target(
                    symbol, info["instrument_key"], from_date, to_date,
                    args.target_pct, args.stop_pct, args.max_hold_days, args.pivot_formula,
                )
                all_trades.extend(trades)
                print(f"{len(trades)} trade(s)")
            except Exception as e:
                print(f"error — {e}")
            time.sleep(0.25)

        if not all_trades:
            print("\nNo signals found for this condition over the selected period.")
            return

        trades_df = pd.DataFrame(all_trades)
        trades_df.to_csv(args.out, index=False)

        s = summarize_stop_target(trades_df)
        print(f"\n{'=' * 70}")
        print(f"STOP/TARGET BACKTEST SUMMARY — {s['total_trades']} trades across {trades_df['symbol'].nunique()} stocks")
        print(f"{'=' * 70}")
        print(f"Win rate:        {s['win_rate_pct']}%")
        print(f"Avg P&L:         {s['avg_pnl_pct']}%")
        print(f"Median P&L:      {s['median_pnl_pct']}%")
        print(f"Profit factor:   {s['profit_factor']}")
        print(f"Avg days held:   {s['avg_days_held']}")
        print(f"Target hits:     {s['target_hits']}  |  Stop hits: {s['stop_hits']}  |  Time exits: {s['time_exits']}")
        print(f"Best trade:      {s['best_pct']}%  |  Worst trade: {s['worst_pct']}%")

        print(f"\nMost frequent symbols:")
        print(trades_df["symbol"].value_counts().head(10).to_string())

        print(f"\nFull trade log saved to {args.out}")
        return

    all_signals = []
    for i, (symbol, info) in enumerate(symbols, 1):
        print(f"  [{i:3d}/{len(symbols)}] {symbol:12s} ... ", end="", flush=True)
        try:
            sig = backtest_symbol(symbol, info["instrument_key"], from_date, to_date, holding_days, args.pivot_formula)
            all_signals.extend(sig)
            print(f"{len(sig)} signal(s)")
        except Exception as e:
            print(f"error — {e}")
        time.sleep(0.25)  # gentle pacing to avoid Upstox rate limits

    if not all_signals:
        print("\nNo signals found for this condition over the selected period.")
        return

    signals_df = pd.DataFrame(all_signals)
    signals_df.to_csv(args.out, index=False)

    print(f"\n{'=' * 70}")
    print(f"SCREENER BACKTEST SUMMARY — {len(signals_df)} total signals across {signals_df['symbol'].nunique()} stocks")
    print(f"{'=' * 70}")

    summary_df = summarize(signals_df, holding_days)
    print(summary_df.to_string(index=False))

    print(f"\nMost frequent symbols:")
    print(signals_df["symbol"].value_counts().head(10).to_string())

    print(f"\nFull signal log saved to {args.out}")


if __name__ == "__main__":
    main()

"""
One-year backtest of the SwiftTrend indicator (Pine, by Uncle_the_shooter).

The indicator is a trailing band built from candle BODIES rather than ATR:
a line ratchets up under price in an uptrend (down over price in a
downtrend), offset by a multiple of the average body size, and the trend
flips when a bar CLOSES beyond that line by a further tolerance. Each flip
prints a Buy or Sell label. swifttrend() below is a bar-for-bar port of the
Pine logic, including its quirk of carrying the old line across a flip.

The indicator has no exit rule of its own, so the natural reading is
stop-and-reverse: go long on Buy, flip short on Sell. Entries are taken at
the close of the flip bar — the flip depends on that bar's close, so it is
the first price a live trader could act on. On minute timeframes positions
are squared off at the session close (and stay flat until the next flip)
unless --carry-overnight is given.

Candle fetching and caching are reused from sniper_backtest.py (Upstox v3,
chunked, cached in candle_cache/).

Usage:
    python3 swifttrend_backtest.py                        # 1-hour, full watchlist
    python3 swifttrend_backtest.py --timeframe 5minute --indices
    python3 swifttrend_backtest.py --timeframe 1day --years 3
    python3 swifttrend_backtest.py --long-only
    python3 swifttrend_backtest.py --period 50 --band-mult 2 --tol-mult 2
    python3 swifttrend_backtest.py --stop 1.0 --target 3.0
    python3 swifttrend_backtest.py --symbols RELIANCE,INFY,TCS
"""
import argparse
import itertools
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import numpy as np
import pandas as pd

from sniper_backtest import (
    BASE_DIR,
    DEFAULT_COST_PCT,
    NOTIONAL_PER_TRADE,
    TIMEFRAMES,
    fetch_candles,
    load_universe,
    summarize,
)

SWEEP_BAND_MULTS = [1.5, 2.5, 3.5]
SWEEP_TOL_MULTS = [1.0, 2.5, 4.0]
SWEEP_PERIODS = [50, 100, 200]


def swifttrend(opens: np.ndarray, closes: np.ndarray, period: int,
               band_mult: float, tol_mult: float) -> np.ndarray:
    """
    Returns an int8 array: +1 on a Buy flip bar, -1 on a Sell flip bar, else 0.

    Mirrors the Pine script line for line. Two details that are easy to get
    wrong: the band is built from the PREVIOUS bar's body midpoint and average
    body, while the tolerance uses the CURRENT bar's average body; and after a
    flip the line is not reset — it keeps ratcheting from wherever the old
    trend left it.
    """
    n = len(closes)
    flips = np.zeros(n, dtype=np.int8)
    if n <= period:
        return flips

    body = np.abs(opens - closes)
    csum = np.cumsum(body)
    avg_body = np.full(n, np.nan)
    avg_body[period - 1:] = (csum[period - 1:] - np.concatenate(([0.0], csum[:n - period]))) / period
    body_mid = (opens + closes) / 2

    avg = avg_body.tolist()
    mid = body_mid.tolist()
    close = closes.tolist()

    uptrend = True
    line = float("nan")
    for i in range(period, n):
        lower = mid[i - 1] - band_mult * avg[i - 1]
        upper = mid[i - 1] + band_mult * avg[i - 1]
        if line != line:  # na(avgLine[1])
            line = lower
            uptrend = True
        elif uptrend:
            line = max(lower, line)
        else:
            line = min(upper, line)

        tolerance = tol_mult * avg[i]
        if uptrend:
            if close[i] < line - tolerance:
                uptrend = False
                flips[i] = -1
        elif close[i] > line + tolerance:
            uptrend = True
            flips[i] = 1

    return flips


def prepare(df: pd.DataFrame, period: int):
    if df.empty or len(df) <= period + 2:
        return None

    # Index of the last candle of each bar's own session, for EOD square-off.
    session = df["timestamp"].dt.date
    session_end = df.groupby(session.values).cumcount(ascending=False).to_numpy()
    session_end = np.arange(len(df)) + session_end

    return {
        "ts": df["timestamp"].to_numpy(),
        "open": df["open"].to_numpy(dtype=float),
        "high": df["high"].to_numpy(dtype=float),
        "low": df["low"].to_numpy(dtype=float),
        "close": df["close"].to_numpy(dtype=float),
        "session_end": session_end,
    }


def simulate(prepared: dict, flips: np.ndarray, cost_pct: float, intraday: bool,
             long_only: bool = False, target_pct: float = None, stop_pct: float = None) -> list:
    """
    Stop-and-reverse on the flips. Every trade ends no later than the next
    flip, so positions can never overlap.

    The optional stop/target are checked against each later bar's high/low.
    When one bar spans both, the stop is assumed to have hit first — the
    pessimistic read, same as sniper_backtest.py.
    """
    ts, highs, lows, closes = prepared["ts"], prepared["high"], prepared["low"], prepared["close"]
    session_end = prepared["session_end"]
    n = len(closes)
    flip_idx = np.flatnonzero(flips)

    trades = []
    for k, s in enumerate(flip_idx):
        if s >= n - 1:
            continue
        long_side = flips[s] > 0
        if long_only and not long_side:
            continue

        if k + 1 < len(flip_idx):
            exit_idx, reason = int(flip_idx[k + 1]), "FLIP"
        else:
            exit_idx, reason = n - 1, "OPEN"  # still running at the end of the data
        if intraday:
            eod = int(session_end[s])
            if s == eod:
                continue  # flipped on the closing bar — nothing left to trade today
            if eod < exit_idx:
                exit_idx, reason = eod, "EOD"

        entry = closes[s]
        exit_price = closes[exit_idx]

        if stop_pct or target_pct:
            lo = lows[s + 1:exit_idx + 1]
            hi = highs[s + 1:exit_idx + 1]
            first_stop = first_target = None
            if stop_pct:
                stop = entry * (1 - stop_pct / 100) if long_side else entry * (1 + stop_pct / 100)
                hits = lo <= stop if long_side else hi >= stop
                first_stop = int(hits.argmax()) if hits.any() else None
            if target_pct:
                target = entry * (1 + target_pct / 100) if long_side else entry * (1 - target_pct / 100)
                hits = hi >= target if long_side else lo <= target
                first_target = int(hits.argmax()) if hits.any() else None

            if first_stop is not None and (first_target is None or first_stop <= first_target):
                exit_idx, exit_price, reason = s + 1 + first_stop, stop, "STOP"
            elif first_target is not None:
                exit_idx, exit_price, reason = s + 1 + first_target, target, "TARGET"

        direction = 1 if long_side else -1
        gross = direction * (exit_price - entry) / entry * 100
        trades.append({
            "side": "LONG" if long_side else "SHORT",
            "entry_time": ts[s],
            "entry_price": round(entry, 2),
            "exit_time": ts[exit_idx],
            "exit_price": round(exit_price, 2),
            "bars_held": exit_idx - s,
            "exit_reason": reason,
            "return_pct": round(gross - cost_pct, 4),
            "pnl": round((gross - cost_pct) / 100 * NOTIONAL_PER_TRADE, 2),
        })

    return trades


def run_all(prepared: dict, period: int, band_mult: float, tol_mult: float, args, intraday: bool) -> list:
    trades = []
    for symbol, p in prepared.items():
        flips = swifttrend(p["open"], p["close"], period, band_mult, tol_mult)
        for t in simulate(p, flips, args.cost, intraday, args.long_only, args.target, args.stop):
            trades.append({**t, "symbol": symbol})
    return trades


def main():
    p = argparse.ArgumentParser(description="Backtest the SwiftTrend indicator")
    p.add_argument("--timeframe", default="1hour", choices=list(TIMEFRAMES))
    p.add_argument("--years", type=float, default=1.0)
    p.add_argument("--period", type=int, default=100, help="SwiftTrend 'Average Body Periods'")
    p.add_argument("--band-mult", type=float, default=2.5, help="SwiftTrend 'Band Multiplier'")
    p.add_argument("--tol-mult", type=float, default=2.5, help="SwiftTrend 'Tolerance Multiplier'")
    p.add_argument("--long-only", action="store_true", help="take Buy flips only, exit on Sell")
    p.add_argument("--target", type=float, help="optional target %% (default: exit on opposite flip only)")
    p.add_argument("--stop", type=float, help="optional stop %% (default: exit on opposite flip only)")
    p.add_argument("--cost", type=float, default=DEFAULT_COST_PCT, help="round-trip cost %%")
    p.add_argument("--symbols", default="", help="comma-separated subset, default = whole watchlist")
    p.add_argument("--indices", action="store_true", help="NIFTY / BANKNIFTY / FINNIFTY spot only")
    p.add_argument("--carry-overnight", action="store_true",
                   help="hold positions past the close; by default minute timeframes square off at EOD")
    p.add_argument("--no-sweep", action="store_true", help="skip the parameter grid")
    p.add_argument("--refresh", action="store_true", help="ignore the candle cache")
    args = p.parse_args()

    intraday = TIMEFRAMES[args.timeframe]["unit"] == "minutes" and not args.carry_overnight

    to_date = date.today()
    from_date = to_date - timedelta(days=int(365 * args.years))
    universe = load_universe(args.symbols, args.indices)

    exits = "opposite flip"
    if args.stop:
        exits += f" / stop {args.stop}%"
    if args.target:
        exits += f" / target {args.target}%"
    if intraday:
        exits += " / square off at EOD"
    print(f"SwiftTrend backtest | {args.timeframe} | {from_date} -> {to_date} | {len(universe)} instruments")
    print(f"period={args.period} band={args.band_mult} tolerance={args.tol_mult} | "
          f"{'long only' if args.long_only else 'long + short'} | exits: {exits} | "
          f"cost {args.cost}% round trip\n")

    candles = {}
    done = [0]

    def load(item):
        symbol, info = item
        try:
            df = fetch_candles(symbol, info["instrument_key"], args.timeframe,
                               from_date, to_date, use_cache=not args.refresh)
        except Exception as exc:
            df = pd.DataFrame()
            print(f"  {symbol}: {type(exc).__name__}: {exc}")
        done[0] += 1
        if done[0] % 25 == 0 or done[0] == len(universe):
            print(f"  fetched {done[0]}/{len(universe)}", flush=True)
        return symbol, df

    with ThreadPoolExecutor(max_workers=4) as pool:
        for symbol, df in pool.map(load, universe.items()):
            if not df.empty:
                candles[symbol] = df

    prepared = {}
    for symbol, df in candles.items():
        prep = prepare(df, args.period)
        if prep is not None:
            prepared[symbol] = prep
    bars = sum(len(d) for d in candles.values())
    print(f"\n{len(candles)} instruments with data, {bars:,} candles total "
          f"({len(prepared)} long enough for a {args.period}-bar average)\n")
    candles.clear()
    if not prepared:
        print("No usable data — check the instrument keys, date range and --period.")
        return

    all_trades = run_all(prepared, args.period, args.band_mult, args.tol_mult, args, intraday)
    summary = summarize(all_trades)
    if summary is None:
        print("No trades were generated in this window.")
        return

    out_csv = os.path.join(BASE_DIR, f"swifttrend_trades_{args.timeframe}.csv")
    trades_df = pd.DataFrame(all_trades)
    trades_df.to_csv(out_csv, index=False)
    reasons = trades_df["exit_reason"].value_counts()

    print("=" * 66)
    print(f"SWIFTTREND — {args.timeframe}, period {args.period} / band {args.band_mult} / tol {args.tol_mult}")
    print("=" * 66)
    print(f"Trades:              {summary['trades']:,}  ({summary['long_trades']} long / {summary['short_trades']} short)")
    print(f"Win rate:            {summary['win_rate']}%")
    print(f"Net return (sum):    {summary['total_return_pct']:,.2f}%  across all trades")
    print(f"Avg per trade:       {summary['avg_return_pct']}% net  ({summary['avg_return_pct'] + args.cost:.3f}% gross)")
    print(f"P&L @ Rs1L/trade:    Rs {summary['total_pnl']:,.0f}")
    print(f"Profit factor:       {summary['profit_factor']}")
    print(f"Avg win / avg loss:  {summary['avg_win_pct']}% / {summary['avg_loss_pct']}%")
    print(f"Exits:               {', '.join(f'{c} {r}' for r, c in reasons.items())}")
    print(f"Long vs short:       {summary['long_return_pct']:,.2f}% vs {summary['short_return_pct']:,.2f}%")
    print(f"Avg bars held:       {summary['avg_bars_held']}")
    print(f"Worst losing streak: {summary['worst_losing_streak']}")
    print(f"\nTrade log: {out_csv}")

    # Per-symbol strategy return (trade returns summed, i.e. fixed notional per
    # trade) against simply holding the stock over the bars the indicator was
    # live for. A trend follower that can't beat holding isn't earning its churn.
    by_symbol = trades_df.groupby("symbol")["return_pct"].agg(["count", "sum"])
    by_symbol["hold"] = pd.Series({
        s: (pp["close"][-1] / pp["close"][args.period] - 1) * 100 for s, pp in prepared.items()
    })
    by_symbol = by_symbol.sort_values("sum", ascending=False)
    beat = (by_symbol["sum"] > by_symbol["hold"]).mean() * 100
    print(f"\nPer symbol: strategy avg {by_symbol['sum'].mean():.2f}% (median {by_symbol['sum'].median():.2f}%) "
          f"vs buy-and-hold avg {by_symbol['hold'].mean():.2f}%")
    print(f"Profitable on {(by_symbol['sum'] > 0).mean() * 100:.0f}% of symbols, "
          f"beats buy-and-hold on {beat:.0f}%")

    print("\nBest 5 symbols:")
    for sym, row in by_symbol.head(5).iterrows():
        print(f"  {sym:<14} {int(row['count']):>4} trades  {row['sum']:>8.2f}%   (hold {row['hold']:>7.2f}%)")
    print("Worst 5 symbols:")
    for sym, row in by_symbol.tail(5).iterrows():
        print(f"  {sym:<14} {int(row['count']):>4} trades  {row['sum']:>8.2f}%   (hold {row['hold']:>7.2f}%)")

    if args.no_sweep:
        return

    print("\n" + "=" * 66)
    print("PARAMETER SWEEP (same candles, same exits, net of costs)")
    print("=" * 66)
    print(f"{'period':>7} {'band':>6} {'tol':>6} {'trades':>8} {'win%':>7} {'net%':>11} "
          f"{'net/trade':>10} {'gross/trade':>12} {'PF':>6}")

    rows = []
    for period, band, tol in itertools.product(SWEEP_PERIODS, SWEEP_BAND_MULTS, SWEEP_TOL_MULTS):
        s = summarize(run_all(prepared, period, band, tol, args, intraday))
        if s:
            rows.append((period, band, tol, s))

    for period, band, tol, s in sorted(rows, key=lambda r: r[3]["avg_return_pct"], reverse=True):
        print(f"{period:>7} {band:>6.1f} {tol:>6.1f} {s['trades']:>8,} {s['win_rate']:>7.1f} "
              f"{s['total_return_pct']:>11,.2f} {s['avg_return_pct']:>10.3f} "
              f"{s['avg_return_pct'] + args.cost:>12.3f} "
              f"{(s['profit_factor'] if s['profit_factor'] is not None else 0):>6.2f}")


if __name__ == "__main__":
    sys.exit(main())

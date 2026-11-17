"""
One-year backtest of the raw `sniper` order-block indicator.

This tests sniper ALONE — no Spider filters. Every confirmed bullish order
block is a long, every bearish one a short. The OB detection itself is reused
from spider_algo._order_blocks() so this and the live Spider dashboard can
never drift apart.

Why this file exists instead of extending backtest.py: backtest.py talks to
Upstox's v2 historical API, which only serves ~30 days of intraday candles.
A one-year intraday window needs the v3 API, which is chunked instead —
`minutes` accepts at most a 1-month range per request, `hours` a quarter,
`days` a decade (all three empirically confirmed). So a year of 15-minute
candles is 12 requests per symbol, and 213 symbols is ~2,500 requests. Every
response is cached to disk so the sweep below re-runs for free.

The Pine script draws its label back at `bar_index - ob_p`, which makes the
signal LOOK like it fired on the order-block candle itself. It didn't — the
pattern can't be known until the run of candles that defines it has closed.
Entries here are taken at the close of the confirmation bar, which is the
first bar a live trader could actually act on. Backtesting it at the label's
own bar would be pure hindsight and would inflate every number in the report.

Usage:
    python3 sniper_backtest.py                        # 1-hour, full watchlist
    python3 sniper_backtest.py --timeframe 15minute
    python3 sniper_backtest.py --timeframe 1day --periods 3
    python3 sniper_backtest.py --stop ob              # stop at the OB level
    python3 sniper_backtest.py --symbols RELIANCE,INFY,TCS
"""
import argparse
import itertools
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from urllib.parse import quote

import numpy as np
import pandas as pd
import requests

from full_watchlist import FULL_WATCHLIST as WATCHLIST
from index_watchlist import INDEX_WATCHLIST
from spider_algo import _order_blocks

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(BASE_DIR, "candle_cache")

# v3 unit/interval per timeframe, plus the max days Upstox accepts in a single
# request for that unit. Chunk sizes are kept a few days under each hard limit
# so a chunk that lands on a long month can't tip over the edge.
# `default_target`/`default_stop` and the sweep grid scale with the timeframe:
# a 1.5% target is a normal day's move for a daily bar but a rare one inside a
# 5-minute window, where it mostly just times trades out before they resolve.
TIMEFRAMES = {
    "1minute": {
        "unit": "minutes", "interval": 1, "chunk_days": 27,
        "default_target": 0.2, "default_stop": 0.15,
        "targets": [0.1, 0.15, 0.2, 0.3, 0.5], "stops": [0.1, 0.15, 0.25, 0.4],
    },
    "5minute": {
        "unit": "minutes", "interval": 5, "chunk_days": 27,
        "default_target": 0.5, "default_stop": 0.3,
        "targets": [0.2, 0.3, 0.5, 0.75, 1.0, 1.5], "stops": [0.15, 0.25, 0.4, 0.6, 1.0],
    },
    "15minute": {
        "unit": "minutes", "interval": 15, "chunk_days": 27,
        "default_target": 0.75, "default_stop": 0.5,
        "targets": [0.3, 0.5, 0.75, 1.0, 1.5, 2.0], "stops": [0.25, 0.4, 0.6, 1.0, 1.5],
    },
    "1hour": {
        "unit": "hours", "interval": 1, "chunk_days": 85,
        "default_target": 1.5, "default_stop": 1.0,
        "targets": [0.5, 1.0, 1.5, 2.0, 3.0], "stops": [0.5, 1.0, 1.5, 2.0],
    },
    "1day": {
        "unit": "days", "interval": 1, "chunk_days": 3600,
        "default_target": 3.0, "default_stop": 2.0,
        "targets": [1.0, 2.0, 3.0, 5.0, 8.0], "stops": [1.0, 2.0, 3.0, 5.0],
    },
}

# Round-trip cost as a percentage of entry price: brokerage + STT + slippage.
# Subtracted from every trade's return so the sweep ranks net, not gross.
DEFAULT_COST_PCT = 0.10

# Notional deployed per trade, used only to turn return% into a rupee figure
# that's easier to read. Every trade is sized the same so no single expensive
# stock dominates the total.
NOTIONAL_PER_TRADE = 100000.0

# Requests are paced rather than fired in a burst — 213 symbols x 12 monthly
# chunks trips Upstox's rate limiter otherwise. On a 429 the pace backs off
# permanently for the rest of the run instead of retrying into the same wall.
_rate_lock = threading.Lock()
_last_request_at = [0.0]
_request_gap = [0.35]


def _paced_get(url: str) -> requests.Response:
    for attempt in range(4):
        with _rate_lock:
            wait = _request_gap[0] - (time.time() - _last_request_at[0])
            if wait > 0:
                time.sleep(wait)
            _last_request_at[0] = time.time()

        resp = requests.get(url, headers={"Accept": "application/json"}, timeout=30)
        if resp.status_code != 429:
            return resp

        with _rate_lock:
            _request_gap[0] = min(_request_gap[0] * 1.6, 3.0)
        time.sleep(2 ** attempt)

    return resp


def _fetch_chunk(instrument_key: str, unit: str, interval: int, from_date: str, to_date: str) -> list:
    url = (
        f"https://api.upstox.com/v3/historical-candle/{quote(instrument_key, safe='')}"
        f"/{unit}/{interval}/{to_date}/{from_date}"
    )
    resp = _paced_get(url)
    if resp.status_code != 200:
        return []
    return resp.json().get("data", {}).get("candles", []) or []


def _chunk_ranges(from_date: date, to_date: date, chunk_days: int) -> list:
    ranges = []
    cursor = from_date
    while cursor <= to_date:
        end = min(cursor + timedelta(days=chunk_days), to_date)
        ranges.append((cursor.isoformat(), end.isoformat()))
        cursor = end + timedelta(days=1)
    return ranges


def fetch_candles(symbol: str, instrument_key: str, timeframe: str,
                  from_date: date, to_date: date, use_cache: bool = True) -> pd.DataFrame:
    """
    Returns the full window as one ascending OHLCV frame, stitched from as many
    chunked v3 requests as the timeframe's per-request range limit demands.
    Cached per symbol+timeframe+window, so a re-run costs nothing.
    """
    spec = TIMEFRAMES[timeframe]
    os.makedirs(CACHE_DIR, exist_ok=True)
    cache_file = os.path.join(
        CACHE_DIR, f"{symbol}_{timeframe}_{from_date.isoformat()}_{to_date.isoformat()}.csv"
    )

    if use_cache and os.path.exists(cache_file):
        df = pd.read_csv(cache_file, parse_dates=["timestamp"])
        return df

    rows = []
    for chunk_from, chunk_to in _chunk_ranges(from_date, to_date, spec["chunk_days"]):
        rows.extend(_fetch_chunk(instrument_key, spec["unit"], spec["interval"], chunk_from, chunk_to))

    if not rows:
        return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])

    df = pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close", "volume", "oi"])
    df = df.drop(columns=["oi"])
    df["timestamp"] = pd.to_datetime(df["timestamp"], format="ISO8601", utc=True).dt.tz_convert("Asia/Kolkata")
    df = df.drop_duplicates(subset="timestamp").sort_values("timestamp").reset_index(drop=True)
    df.to_csv(cache_file, index=False)
    return df


def prepare(df: pd.DataFrame, periods: int):
    """
    Runs the order-block detection once and hands back plain numpy arrays.

    Kept separate from simulate() because the sweep re-simulates the same
    candles under ~20 target/stop pairs, and the signals never change between
    them — detecting order blocks inside the simulation would repeat that whole
    pandas pass 20 times over four million bars.
    """
    if df.empty or len(df) < periods + 3:
        return None

    is_bull, is_bear, ob_p = _order_blocks(df, periods)
    signal_idx = np.flatnonzero((is_bull | is_bear).to_numpy())
    if signal_idx.size == 0:
        return None

    # Index of the last candle of each bar's own session. On intraday
    # timeframes a trade is closed there rather than carried, so an overnight
    # gap can never fill a stop or target at a price nobody could trade at.
    session = df["timestamp"].dt.date if hasattr(df["timestamp"].dt, "date") else df["timestamp"]
    session_end = df.groupby(session.values).cumcount(ascending=False).to_numpy()
    session_end = np.arange(len(df)) + session_end

    return {
        "ts": df["timestamp"].to_numpy(),
        "high": df["high"].to_numpy(dtype=float),
        "low": df["low"].to_numpy(dtype=float),
        "close": df["close"].to_numpy(dtype=float),
        "is_bull": is_bull.to_numpy(),
        "signal_idx": signal_idx,
        "session_end": session_end,
        # The order block's own low/high — the level the Pine script plots as
        # the zone, and the natural place to put a stop when stop_mode is "ob".
        "ob_low": df["low"].shift(ob_p).to_numpy(dtype=float),
        "ob_high": df["high"].shift(ob_p).to_numpy(dtype=float),
    }


def simulate(prepared: dict, target_pct: float, stop_pct: float, cost_pct: float,
             max_hold_bars: int, stop_mode: str, intraday: bool = False) -> list:
    """
    One position at a time, long or short, entered at the close of the bar that
    confirms an order block. A signal that arrives while a trade is already
    open is ignored, including one landing on the exit bar itself.

    Exits are checked against each later bar's high/low rather than its close,
    since a target or stop sitting inside the bar's range would have filled
    intrabar in reality. When a single bar's range spans both levels there's no
    way to know from OHLC which came first, so the stop is assumed to have hit
    — the pessimistic read, chosen so the results can't flatter the strategy.

    Rather than walking every bar, each trade jumps straight to its exit: the
    search window is at most max_hold_bars long, and the first stop/target
    touch inside it is found with argmax on a boolean slice.
    """
    if prepared is None:
        return []

    ts, highs, lows, closes = prepared["ts"], prepared["high"], prepared["low"], prepared["close"]
    is_bull, ob_lows, ob_highs = prepared["is_bull"], prepared["ob_low"], prepared["ob_high"]
    n = len(closes)

    trades = []
    next_allowed = 0

    for s in prepared["signal_idx"]:
        if s < next_allowed or s >= n - 1:
            continue

        entry = closes[s]
        long_side = bool(is_bull[s])
        if long_side:
            stop = ob_lows[s] if stop_mode == "ob" else entry * (1 - stop_pct / 100)
            # An OB-level stop sitting at or above entry is not a stop at all;
            # fall back to the percentage stop rather than skip the trade.
            if not (stop < entry):
                stop = entry * (1 - stop_pct / 100)
            target = entry * (1 + target_pct / 100)
        else:
            stop = ob_highs[s] if stop_mode == "ob" else entry * (1 + stop_pct / 100)
            if not (stop > entry):
                stop = entry * (1 + stop_pct / 100)
            target = entry * (1 - target_pct / 100)

        window_end = min(s + max_hold_bars, n - 1)
        if intraday:
            window_end = min(window_end, int(prepared["session_end"][s]))
        lo = lows[s + 1:window_end + 1]
        hi = highs[s + 1:window_end + 1]

        stop_hits = lo <= stop if long_side else hi >= stop
        target_hits = hi >= target if long_side else lo <= target
        first_stop = int(stop_hits.argmax()) if stop_hits.any() else None
        first_target = int(target_hits.argmax()) if target_hits.any() else None

        if first_stop is not None and (first_target is None or first_stop <= first_target):
            exit_idx, exit_price, reason = s + 1 + first_stop, stop, "STOP"
        elif first_target is not None:
            exit_idx, exit_price, reason = s + 1 + first_target, target, "TARGET"
        else:
            exit_idx = window_end
            exit_price = closes[exit_idx]
            reason = "TIME" if exit_idx == s + max_hold_bars else "EOD"
            if intraday and exit_idx == int(prepared["session_end"][s]):
                reason = "EOD"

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
        next_allowed = exit_idx + 1

    return trades


def summarize(trades: list) -> dict:
    if not trades:
        return None
    df = pd.DataFrame(trades)
    wins = df[df["return_pct"] > 0]
    losses = df[df["return_pct"] <= 0]
    gross_win = wins["return_pct"].sum()
    gross_loss = abs(losses["return_pct"].sum())

    # Longest losing streak in chronological order — the number that decides
    # whether a positive-expectancy system is actually sittable.
    streak = worst_streak = 0
    for r in df.sort_values("entry_time")["return_pct"]:
        streak = streak + 1 if r <= 0 else 0
        worst_streak = max(worst_streak, streak)

    return {
        "trades": len(df),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(len(wins) / len(df) * 100, 1),
        "total_return_pct": round(float(df["return_pct"].sum()), 2),
        "avg_return_pct": round(float(df["return_pct"].mean()), 3),
        "total_pnl": round(float(df["pnl"].sum()), 2),
        "profit_factor": round(float(gross_win / gross_loss), 2) if gross_loss else None,
        "avg_win_pct": round(float(wins["return_pct"].mean()), 3) if len(wins) else None,
        "avg_loss_pct": round(float(losses["return_pct"].mean()), 3) if len(losses) else None,
        "avg_bars_held": round(float(df["bars_held"].mean()), 1),
        "worst_losing_streak": worst_streak,
        "long_trades": int((df["side"] == "LONG").sum()),
        "long_return_pct": round(float(df[df["side"] == "LONG"]["return_pct"].sum()), 2),
        "short_trades": int((df["side"] == "SHORT").sum()),
        "short_return_pct": round(float(df[df["side"] == "SHORT"]["return_pct"].sum()), 2),
        "target_exits": int((df["exit_reason"] == "TARGET").sum()),
        "stop_exits": int((df["exit_reason"] == "STOP").sum()),
        "time_exits": int((df["exit_reason"] == "TIME").sum()),
    }


def load_universe(symbols_arg: str, indices_only: bool = False) -> dict:
    if indices_only:
        return dict(INDEX_WATCHLIST)
    if not symbols_arg:
        return WATCHLIST
    wanted = [s.strip().upper() for s in symbols_arg.split(",") if s.strip()]
    missing = [s for s in wanted if s not in WATCHLIST]
    if missing:
        print(f"Not in watchlist, skipping: {', '.join(missing)}")
    return {s: WATCHLIST[s] for s in wanted if s in WATCHLIST}


def main():
    p = argparse.ArgumentParser(description="Backtest the sniper order-block indicator")
    p.add_argument("--timeframe", default="1hour", choices=list(TIMEFRAMES))
    p.add_argument("--years", type=float, default=1.0)
    p.add_argument("--periods", type=int, default=5, help="sniper's 'Relevant Periods to identify OB'")
    p.add_argument("--target", type=float, help="target %% for the detailed run (default scales with timeframe)")
    p.add_argument("--stop", help="stop %% for the detailed run, or 'ob' for the OB level")
    p.add_argument("--cost", type=float, default=DEFAULT_COST_PCT, help="round-trip cost %%")
    p.add_argument("--max-hold", type=int, default=50, help="bars before a stale trade is timed out")
    p.add_argument("--symbols", default="", help="comma-separated subset, default = whole watchlist")
    p.add_argument("--indices", action="store_true", help="NIFTY / BANKNIFTY / FINNIFTY spot only")
    p.add_argument("--carry-overnight", action="store_true",
                   help="hold positions past the close; by default minute timeframes square off at EOD")
    p.add_argument("--no-sweep", action="store_true", help="skip the target/stop grid")
    p.add_argument("--refresh", action="store_true", help="ignore the candle cache")
    args = p.parse_args()

    spec = TIMEFRAMES[args.timeframe]
    if args.target is None:
        args.target = spec["default_target"]
    stop_mode = "ob" if str(args.stop).lower() == "ob" else "pct"
    stop_pct = spec["default_stop"] if args.stop is None or stop_mode == "ob" else float(args.stop)
    # Minute-timeframe signals are intraday trades, so they square off at the
    # close unless asked otherwise — otherwise an overnight gap can "fill" a
    # stop or target at a price that never traded.
    intraday = TIMEFRAMES[args.timeframe]["unit"] == "minutes" and not args.carry_overnight

    to_date = date.today()
    from_date = to_date - timedelta(days=int(365 * args.years))
    universe = load_universe(args.symbols, args.indices)

    print(f"sniper backtest | {args.timeframe} | {from_date} -> {to_date} | "
          f"{len(universe)} instruments | periods={args.periods}")
    print(f"exits: target {args.target}% / stop {'OB level' if stop_mode == 'ob' else str(stop_pct) + '%'}"
          f" / time-out {args.max_hold} bars"
          f"{' / square off at EOD' if intraday else ''} | cost {args.cost}% round trip\n")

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
        if done[0] % 10 == 0 or done[0] == len(universe):
            print(f"  fetched {done[0]}/{len(universe)}", flush=True)
        return symbol, df

    with ThreadPoolExecutor(max_workers=4) as pool:
        for symbol, df in pool.map(load, universe.items()):
            if not df.empty:
                candles[symbol] = df

    bars = sum(len(d) for d in candles.values())
    print(f"\n{len(candles)} instruments with data, {bars:,} candles total\n")
    if not candles:
        print("No data returned — check that the instrument keys and date range are valid.")
        return

    prepared = {}
    for symbol, df in candles.items():
        p = prepare(df, args.periods)
        if p is not None:
            prepared[symbol] = p
    candles.clear()  # the raw frames are dead weight from here on

    all_trades = []
    for symbol, p in prepared.items():
        for t in simulate(p, args.target, stop_pct, args.cost, args.max_hold, stop_mode, intraday):
            all_trades.append({**t, "symbol": symbol})

    summary = summarize(all_trades)
    if summary is None:
        print("No trades were generated in this window.")
        return

    out_csv = os.path.join(BASE_DIR, f"sniper_trades_{args.timeframe}.csv")
    trades_df = pd.DataFrame(all_trades)
    trades_df.to_csv(out_csv, index=False)

    print("=" * 62)
    print(f"SNIPER — {args.timeframe}, target {args.target}% / "
          f"stop {'OB level' if stop_mode == 'ob' else str(stop_pct) + '%'}")
    print("=" * 62)
    print(f"Trades:              {summary['trades']:,}  ({summary['long_trades']} long / {summary['short_trades']} short)")
    print(f"Win rate:            {summary['win_rate']}%")
    print(f"Net return (sum):    {summary['total_return_pct']:,.2f}%  across all trades")
    print(f"Avg per trade:       {summary['avg_return_pct']}%")
    print(f"P&L @ Rs1L/trade:    Rs {summary['total_pnl']:,.0f}")
    print(f"Profit factor:       {summary['profit_factor']}")
    print(f"Avg win / avg loss:  {summary['avg_win_pct']}% / {summary['avg_loss_pct']}%")
    print(f"Exits:               {summary['target_exits']} target, {summary['stop_exits']} stop, {summary['time_exits']} timed out")
    print(f"Long vs short:       {summary['long_return_pct']:,.2f}% vs {summary['short_return_pct']:,.2f}%")
    print(f"Avg bars held:       {summary['avg_bars_held']}")
    print(f"Worst losing streak: {summary['worst_losing_streak']}")
    print(f"\nTrade log: {out_csv}")

    by_symbol = trades_df.groupby("symbol")["return_pct"].agg(["count", "sum"]).sort_values("sum", ascending=False)
    print("\nBest 5 symbols:")
    for sym, row in by_symbol.head(5).iterrows():
        print(f"  {sym:<14} {int(row['count']):>4} trades  {row['sum']:>8.2f}%")
    print("Worst 5 symbols:")
    for sym, row in by_symbol.tail(5).iterrows():
        print(f"  {sym:<14} {int(row['count']):>4} trades  {row['sum']:>8.2f}%")

    if args.no_sweep:
        return

    print("\n" + "=" * 62)
    print("TARGET / STOP SWEEP (same signals, same candles, net of costs)")
    print("=" * 62)
    # gross/trade is shown next to net/trade so a losing grid can be read
    # correctly: a positive gross with a negative net means the signal does
    # find an edge, just a smaller one than the round trip costs to take.
    print(f"{'target%':>8} {'stop%':>7} {'trades':>8} {'win%':>7} {'net%':>10} "
          f"{'net/trade':>10} {'gross/trade':>12} {'PF':>6}")

    rows = []
    for target_pct, sweep_stop in itertools.product(spec["targets"], spec["stops"]):
        swept = []
        for symbol, p in prepared.items():
            swept.extend(simulate(p, target_pct, sweep_stop, args.cost, args.max_hold, "pct", intraday))
        s = summarize(swept)
        if s:
            rows.append((target_pct, sweep_stop, s))

    for target_pct, sweep_stop, s in sorted(rows, key=lambda r: r[2]["total_return_pct"], reverse=True):
        print(f"{target_pct:>8.2f} {sweep_stop:>7.2f} {s['trades']:>8,} {s['win_rate']:>7.1f} "
              f"{s['total_return_pct']:>10,.2f} {s['avg_return_pct']:>10.3f} "
              f"{s['avg_return_pct'] + args.cost:>12.3f} "
              f"{(s['profit_factor'] if s['profit_factor'] is not None else 0):>6.2f}")


if __name__ == "__main__":
    sys.exit(main())

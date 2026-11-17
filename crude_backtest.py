"""
Backtests a set of standard intraday setups on MCX Crude Oil futures,
15-minute candles, side by side on the same data and the same rules of
engagement.

DATA LIMIT — read this before trusting any number below. Upstox only serves
history for contracts that are still listed, and each crude contract is only
liquid for its final month. Without the expired-instruments API (needs a
valid token with that permission) the test can only use the nearest live
contract, which gives a few months of bars, the early part of them thinly
traded because the contract was still a back month. Sessions with too few
bars are dropped (--min-bars). That is a small sample: treat the ranking as
a first look, not as proof.

Rules of engagement, identical for every setup:
  - signals are evaluated on a bar's close and filled at that close
  - one position at a time, long or short
  - stops are checked against later bars' high/low; a bar that opens beyond
    the stop fills at the open, not at the stop
  - everything is squared off on the session's last bar (no overnight risk —
    crude gaps at the open on most days)
  - no new entries after --last-entry (default 22:30)
  - P&L is in price points (Rs per barrel) net of --cost; one mini lot
    (CRUDEOILM, 10 barrels) makes Rs 10 per point

Usage:
    python3 crude_backtest.py
    python3 crude_backtest.py --cost 0.03 --last-entry 21:30
    python3 crude_backtest.py --instrument-key "MCX_FO|573422"   # another contract
    python3 crude_backtest.py --only orb_morning,supertrend
"""
import argparse
import csv
import os
import sys
from datetime import date, timedelta

import numpy as np
import pandas as pd

from sniper_backtest import BASE_DIR, fetch_candles
from swifttrend_backtest import swifttrend

INSTRUMENTS_FILE = os.path.join(BASE_DIR, "instruments.csv")
TIMEFRAME = "15minute"
# Brokerage + CTT + exchange charges + a tick of slippage each side, as a
# percentage of price. Roughly Rs 4 per barrel at Rs 8,700.
DEFAULT_COST_PCT = 0.05
MINI_LOT = 10


def nearest_crude_future() -> dict:
    """Nearest-expiry full-size CRUDEOIL future still listed in instruments.csv."""
    today = date.today().isoformat()
    with open(INSTRUMENTS_FILE, newline="") as f:
        rows = [
            r for r in csv.DictReader(f)
            if r["exchange"] == "MCX_FO" and r["instrument_type"] == "FUTCOM"
            and r["tradingsymbol"].startswith("CRUDEOIL") and not r["tradingsymbol"].startswith("CRUDEOILM")
            and r["expiry"] >= today
        ]
    if not rows:
        raise ValueError("No live CRUDEOIL future in instruments.csv — it may need refreshing")
    return min(rows, key=lambda r: r["expiry"])


# ---------------------------------------------------------------- indicators

def add_indicators(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["session"] = df["timestamp"].dt.date
    grp = df.groupby("session")
    df["bar_no"] = grp.cumcount()
    df["last_bar"] = grp.cumcount(ascending=False) == 0
    df["minutes"] = df["timestamp"].dt.hour * 60 + df["timestamp"].dt.minute

    prev_close = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - prev_close).abs(),
                    (df["low"] - prev_close).abs()], axis=1).max(axis=1)
    df["atr"] = tr.ewm(alpha=1 / 14, adjust=False).mean()

    df["ema_fast"] = df["close"].ewm(span=9, adjust=False).mean()
    df["ema_slow"] = df["close"].ewm(span=21, adjust=False).mean()

    df["bb_mid"] = df["close"].rolling(20).mean()
    sd = df["close"].rolling(20).std(ddof=0)
    df["bb_up"], df["bb_lo"] = df["bb_mid"] + 2 * sd, df["bb_mid"] - 2 * sd

    typical = (df["high"] + df["low"] + df["close"]) / 3
    pv = (typical * df["volume"]).groupby(df["session"]).cumsum()
    vol = df["volume"].groupby(df["session"]).cumsum()
    df["vwap"] = (pv / vol.replace(0, np.nan)).groupby(df["session"]).ffill()

    # Session high/low known BEFORE the current bar, and yesterday's range.
    df["sess_high_prior"] = grp["high"].cummax().groupby(df["session"]).shift(1)
    df["sess_low_prior"] = grp["low"].cummin().groupby(df["session"]).shift(1)
    daily = grp.agg(high=("high", "max"), low=("low", "min"))
    df["pdh"] = df["session"].map(daily["high"].shift(1))
    df["pdl"] = df["session"].map(daily["low"].shift(1))
    return df


def supertrend_dir(df: pd.DataFrame, length: int = 10, mult: float = 3.0) -> np.ndarray:
    """+1 while price is above the Supertrend line, -1 while below."""
    high, low, close = df["high"].to_numpy(), df["low"].to_numpy(), df["close"].to_numpy()
    prev_close = np.roll(close, 1)
    prev_close[0] = close[0]
    tr = np.maximum(high - low, np.maximum(np.abs(high - prev_close), np.abs(low - prev_close)))
    atr = pd.Series(tr).ewm(alpha=1 / length, adjust=False).mean().to_numpy()
    mid = (high + low) / 2
    upper, lower = mid + mult * atr, mid - mult * atr

    direction = np.ones(len(df), dtype=int)
    for i in range(1, len(df)):
        if not (lower[i] > lower[i - 1] or close[i - 1] < lower[i - 1]):
            lower[i] = lower[i - 1]
        if not (upper[i] < upper[i - 1] or close[i - 1] > upper[i - 1]):
            upper[i] = upper[i - 1]
        if direction[i - 1] == 1:
            direction[i] = -1 if close[i] < lower[i] else 1
        else:
            direction[i] = 1 if close[i] > upper[i] else -1
    return direction


# ---------------------------------------------------------------- strategies
# Each returns a dict of per-bar arrays:
#   entry      +1 / -1 / 0   desired entry at this bar's close (an opposite
#                            entry while in a trade reverses the position)
#   stop_dist  points from entry to the stop (nan = no stop)
#   exit_long / exit_short   optional boolean exit-at-close signals
# plus max_per_day (0 = unlimited).

def _first_per_session(mask: pd.Series, session: pd.Series) -> pd.Series:
    return mask & (mask.groupby(session).cumsum() == 1)


def _cross(direction: np.ndarray) -> np.ndarray:
    entry = np.zeros(len(direction), dtype=int)
    changed = np.flatnonzero(direction[1:] != direction[:-1]) + 1
    entry[changed] = direction[changed]
    return entry


def strat_orb_morning(df):
    """First-hour range (09:00–10:00) breakout, stop at the far side of the range."""
    first = df[df["bar_no"] < 4].groupby("session").agg(h=("high", "max"), l=("low", "min"))
    orh, orl = df["session"].map(first["h"]), df["session"].map(first["l"])
    live = df["bar_no"] >= 4
    up = _first_per_session(live & (df["close"] > orh), df["session"])
    dn = _first_per_session(live & (df["close"] < orl), df["session"])
    entry = np.where(up, 1, np.where(dn, -1, 0))
    stop = np.where(up, df["close"] - orl, np.where(dn, orh - df["close"], np.nan))
    return {"entry": entry, "stop_dist": stop, "max_per_day": 1}


def strat_evening_breakout(df):
    """Break of the Indian-hours range once US trading starts (from 18:00), 1.5 ATR stop."""
    live = df["minutes"] >= 18 * 60
    day = df[df["minutes"] < 18 * 60].groupby("session").agg(h=("high", "max"), l=("low", "min"))
    dh, dl = df["session"].map(day["h"]), df["session"].map(day["l"])
    up = _first_per_session(live & (df["close"] > dh), df["session"])
    dn = _first_per_session(live & (df["close"] < dl), df["session"])
    return {"entry": np.where(up, 1, np.where(dn, -1, 0)),
            "stop_dist": (1.5 * df["atr"]).to_numpy(), "max_per_day": 1}


def strat_prev_day_breakout(df):
    """First close beyond yesterday's high or low, 1.5 ATR stop."""
    up = _first_per_session(df["close"] > df["pdh"], df["session"])
    dn = _first_per_session(df["close"] < df["pdl"], df["session"])
    return {"entry": np.where(up, 1, np.where(dn, -1, 0)),
            "stop_dist": (1.5 * df["atr"]).to_numpy(), "max_per_day": 1}


def strat_ema_cross(df):
    """EMA 9 / 21 crossover, stop-and-reverse."""
    return {"entry": _cross(np.where(df["ema_fast"] > df["ema_slow"], 1, -1)), "max_per_day": 0}


def strat_supertrend(df):
    """Supertrend (10, 3) flips, stop-and-reverse."""
    return {"entry": _cross(supertrend_dir(df)), "max_per_day": 0}


def strat_vwap_cross(df):
    """Close crossing the session VWAP, stop-and-reverse, skipping the first hour."""
    entry = _cross(np.where(df["close"] > df["vwap"], 1, -1))
    entry[(df["bar_no"] < 4).to_numpy() | df["vwap"].isna().to_numpy()] = 0
    return {"entry": entry, "max_per_day": 0}


def strat_bollinger_fade(df):
    """Fade a close outside the Bollinger band (20, 2) back to the mid line, 2 ATR stop."""
    entry = np.where(df["close"] < df["bb_lo"], 1, np.where(df["close"] > df["bb_up"], -1, 0))
    return {"entry": entry, "stop_dist": (2 * df["atr"]).to_numpy(),
            "exit_long": (df["close"] >= df["bb_mid"]).to_numpy(),
            "exit_short": (df["close"] <= df["bb_mid"]).to_numpy(),
            "max_per_day": 0, "no_reverse": True}


def strat_swifttrend(df):
    """SwiftTrend (100, 2.5, 2.5) flips, stop-and-reverse."""
    flips = swifttrend(df["open"].to_numpy(dtype=float), df["close"].to_numpy(dtype=float), 100, 2.5, 2.5)
    return {"entry": flips.astype(int), "max_per_day": 0}


STRATEGIES = {
    "orb_morning": strat_orb_morning,
    "evening_breakout": strat_evening_breakout,
    "prev_day_breakout": strat_prev_day_breakout,
    "ema_cross": strat_ema_cross,
    "supertrend": strat_supertrend,
    "vwap_cross": strat_vwap_cross,
    "bollinger_fade": strat_bollinger_fade,
    "swifttrend": strat_swifttrend,
}


# ---------------------------------------------------------------- simulation

def simulate(df: pd.DataFrame, sig: dict, cost_pct: float, last_entry_min: int) -> list:
    n = len(df)
    ts = df["timestamp"].to_numpy()
    opens, highs, lows, closes = (df[c].to_numpy(dtype=float) for c in ("open", "high", "low", "close"))
    last_bar, minutes, session = df["last_bar"].to_numpy(), df["minutes"].to_numpy(), df["session"].to_numpy()
    entry = np.asarray(sig["entry"])
    stop_dist = np.asarray(sig.get("stop_dist", np.full(n, np.nan)), dtype=float)
    exit_long = sig.get("exit_long", np.zeros(n, dtype=bool))
    exit_short = sig.get("exit_short", np.zeros(n, dtype=bool))
    max_per_day, no_reverse = sig.get("max_per_day", 0), sig.get("no_reverse", False)

    trades = []
    pos, entry_i, entry_px, stop = 0, -1, 0.0, np.nan
    cur_session, trades_today = None, 0

    def close_trade(i, price, reason):
        gross = pos * (price - entry_px)
        trades.append({
            "side": "LONG" if pos > 0 else "SHORT",
            "entry_time": ts[entry_i], "entry_price": round(entry_px, 2),
            "exit_time": ts[i], "exit_price": round(price, 2),
            "bars_held": i - entry_i, "exit_reason": reason,
            "points": round(gross - entry_px * cost_pct / 100, 2),
        })

    for i in range(n):
        if session[i] != cur_session:
            cur_session, trades_today = session[i], 0

        if pos != 0:
            hit = lows[i] <= stop if pos > 0 else highs[i] >= stop
            if hit:  # nan stop never hits
                fill = min(opens[i], stop) if pos > 0 else max(opens[i], stop)
                close_trade(i, fill, "STOP")
                pos = 0
            elif last_bar[i]:
                close_trade(i, closes[i], "EOD")
                pos = 0
            elif (exit_long[i] if pos > 0 else exit_short[i]):
                close_trade(i, closes[i], "SIGNAL")
                pos = 0
                continue  # a fade that just reached its target doesn't re-enter on the same bar
            elif entry[i] == -pos and not no_reverse:
                close_trade(i, closes[i], "REVERSE")
                pos = 0

        if (pos == 0 and entry[i] != 0 and not last_bar[i] and minutes[i] <= last_entry_min
                and (max_per_day == 0 or trades_today < max_per_day)):
            pos, entry_i, entry_px = int(entry[i]), i, closes[i]
            stop = entry_px - pos * stop_dist[i] if stop_dist[i] == stop_dist[i] and stop_dist[i] > 0 else np.nan
            trades_today += 1

    return trades


def stats(trades: pd.DataFrame, split_time) -> dict:
    pts = trades["points"]
    wins, losses = pts[pts > 0], pts[pts <= 0]
    equity = pts.cumsum()
    return {
        "trades": len(pts),
        "win_rate": len(wins) / len(pts) * 100,
        "avg": pts.mean(),
        "total": pts.sum(),
        "pf": wins.sum() / -losses.sum() if losses.sum() < 0 else float("nan"),
        "avg_win": wins.mean() if len(wins) else 0.0,
        "avg_loss": losses.mean() if len(losses) else 0.0,
        "max_dd": (equity.cummax() - equity).max(),
        "first_half": pts[trades["entry_time"] < split_time].sum(),
        "second_half": pts[trades["entry_time"] >= split_time].sum(),
    }


def main():
    p = argparse.ArgumentParser(description="Backtest standard intraday setups on MCX crude oil, 15-minute")
    p.add_argument("--instrument-key", help="Upstox key of the contract (default: nearest live CRUDEOIL future)")
    p.add_argument("--days", type=int, default=365, help="how far back to ask for (the contract's listing is the real limit)")
    p.add_argument("--min-bars", type=int, default=50, help="drop sessions with fewer 15-minute bars than this (a full one has 58)")
    p.add_argument("--cost", type=float, default=DEFAULT_COST_PCT, help="round-trip cost %% of price")
    p.add_argument("--last-entry", default="22:30", help="no new entries after this time (HH:MM)")
    p.add_argument("--only", default="", help="comma-separated strategy names")
    p.add_argument("--refresh", action="store_true", help="ignore the candle cache")
    args = p.parse_args()

    if args.instrument_key:
        key, name = args.instrument_key, args.instrument_key.replace("|", "_")
    else:
        fut = nearest_crude_future()
        key, name = fut["instrument_key"], fut["tradingsymbol"]

    to_date = date.today()
    raw = fetch_candles(name, key, TIMEFRAME, to_date - timedelta(days=args.days), to_date,
                        use_cache=not args.refresh)
    if raw.empty:
        print(f"No candles returned for {name} ({key}).")
        return
    raw["timestamp"] = pd.to_datetime(raw["timestamp"], utc=True).dt.tz_convert("Asia/Kolkata")

    per_session = raw.groupby(raw["timestamp"].dt.date)["close"].transform("size")
    df = raw[per_session >= args.min_bars].reset_index(drop=True)
    sessions = df["timestamp"].dt.date.nunique()
    if sessions < 10:
        print(f"Only {sessions} usable sessions for {name} — not enough to test anything.")
        return
    df = add_indicators(df)

    hh, mm = args.last_entry.split(":")
    last_entry_min = int(hh) * 60 + int(mm)
    split_time = df["timestamp"].iloc[len(df) // 2]

    print(f"Crude oil backtest | {name} | 15-minute | {df['timestamp'].iloc[0]:%Y-%m-%d} -> "
          f"{df['timestamp'].iloc[-1]:%Y-%m-%d}")
    print(f"{sessions} sessions, {len(df):,} bars "
          f"({raw['timestamp'].dt.date.nunique() - sessions} thin sessions dropped) | "
          f"cost {args.cost}% round trip | square off at session end | last entry {args.last_entry}\n")

    wanted = [s.strip() for s in args.only.split(",") if s.strip()] or list(STRATEGIES)
    results, logs = [], []
    for sname in wanted:
        if sname not in STRATEGIES:
            print(f"Unknown strategy, skipping: {sname}")
            continue
        trades = simulate(df, STRATEGIES[sname](df), args.cost, last_entry_min)
        if not trades:
            continue
        tdf = pd.DataFrame(trades)
        tdf.insert(0, "strategy", sname)
        logs.append(tdf)
        results.append((sname, stats(tdf, split_time)))

    if not results:
        print("No trades were generated.")
        return

    print(f"{'strategy':<19}{'trades':>7}{'win%':>7}{'avg pts':>9}{'total pts':>11}{'PF':>6}"
          f"{'avg win':>9}{'avg loss':>10}{'max DD':>9}{'1st half':>10}{'2nd half':>10}")
    for sname, s in sorted(results, key=lambda r: r[1]["total"], reverse=True):
        print(f"{sname:<19}{s['trades']:>7}{s['win_rate']:>7.1f}{s['avg']:>9.1f}{s['total']:>11.0f}{s['pf']:>6.2f}"
              f"{s['avg_win']:>9.1f}{s['avg_loss']:>10.1f}{s['max_dd']:>9.0f}"
              f"{s['first_half']:>10.0f}{s['second_half']:>10.0f}")

    print(f"\nPoints are Rs per barrel, net of costs. One mini lot ({MINI_LOT} barrels) = Rs {MINI_LOT} per point.")
    print(f"'1st half' / '2nd half' split the window at {split_time:%Y-%m-%d}: a setup that only "
          f"works in one half is not a finding.")

    out_csv = os.path.join(BASE_DIR, f"crude_trades_{TIMEFRAME}.csv")
    pd.concat(logs, ignore_index=True).to_csv(out_csv, index=False)
    print(f"\nTrade log: {out_csv}")


if __name__ == "__main__":
    sys.exit(main())

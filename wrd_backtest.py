"""
Wide-range-day (WRD) swing scan + backtest, rebuilt from a Chartink screen (futures segment).

A stock is signalled at the CLOSE of day D when all of these hold:
  1. Today's range (high - low) is larger than each of the previous 7 days' ranges
  2. Close > open                       (green day)
  3. Close > previous close
  4. Weekly close > weekly open         (week-to-date candle green)
  5. Monthly close > monthly open       (month-to-date candle green)
  6. Previous day's volume > 10,000
  7. SMA20 > SMA50 > SMA200             (uptrend)

Trade rules are tested next day (D+1), since the scan is only final after 15:30:
  entry  "open"  -> buy at D+1 open
         "break" -> buy only if D+1 trades above D's high (fill at max(open, D high))
  stop   "low"   -> D's low           "mid" -> midpoint of D's candle
  target N x risk (R), else exit at the close of the last holding day.
If stop and target are both touched on one day the stop is assumed first (conservative).
One open position per stock; Rs 50,000 per trade; round-trip cost as a % of turnover.

Data: candle_cache/*_1day_* (Oct 2023 - Oct 2026, ~210 F&O stocks). SMA200 needs 200 bars,
so signals start around Aug 2024.

Usage:
  venv/bin/python wrd_backtest.py                       # variant grid + baseline comparison
  venv/bin/python wrd_backtest.py --entry break --stop mid --target 2 --hold 10
  venv/bin/python wrd_backtest.py --scan                # stocks passing on the latest cached day
"""

from __future__ import annotations

import argparse
import glob
import os
from itertools import product

import numpy as np
import pandas as pd

CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "candle_cache")
SKIP = {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "INDIAVIX", "NIFTYNXT50"}
CAPITAL = 50_000.0


def load_daily(sym: str) -> pd.DataFrame | None:
    files = sorted(glob.glob(os.path.join(CACHE, f"{sym}_1day_*.csv")))
    if not files:
        return None
    df = pd.read_csv(files[-1])
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    df = df.sort_values("timestamp").drop_duplicates("timestamp").reset_index(drop=True)
    df["date"] = df["timestamp"].dt.tz_localize(None).dt.normalize()
    return df


def symbols() -> list[str]:
    out = {os.path.basename(f).split("_1day_")[0] for f in glob.glob(os.path.join(CACHE, "*_1day_*.csv"))}
    return sorted(out - SKIP)


def add_signals(df: pd.DataFrame, lookback: int = 7, min_vol: float = 10_000) -> pd.DataFrame:
    d = df.copy()
    rng = d["high"] - d["low"]
    wide = pd.Series(True, index=d.index)
    for k in range(1, lookback + 1):
        wide &= rng > rng.shift(k)
    week = d["date"].dt.to_period("W")
    month = d["date"].dt.to_period("M")
    w_open = d.groupby(week)["open"].transform("first")
    m_open = d.groupby(month)["open"].transform("first")
    s20, s50, s200 = (d["close"].rolling(n).mean() for n in (20, 50, 200))
    d["c_wide"] = wide
    d["c_green"] = d["close"] > d["open"]
    d["c_up"] = d["close"] > d["close"].shift(1)
    d["c_week"] = d["close"] > w_open
    d["c_month"] = d["close"] > m_open
    d["c_vol"] = d["volume"].shift(1) > min_vol
    d["c_trend"] = (s20 > s50) & (s50 > s200)
    d["base"] = d["c_green"] & d["c_up"] & d["c_week"] & d["c_month"] & d["c_vol"] & d["c_trend"]
    d["signal"] = d["base"] & d["c_wide"]
    return d


def simulate(d: pd.DataFrame, sym: str, entry: str, stop: str, target_r: float, hold: int,
             cost_pct: float, col: str = "signal") -> list[dict]:
    o, h, l, c = (d[k].to_numpy(float) for k in ("open", "high", "low", "close"))
    dates = d["date"].to_numpy()
    sig = d[col].to_numpy(bool)
    n, trades, i = len(d), [], 0
    while i < n - 1:
        if not sig[i]:
            i += 1
            continue
        e = i + 1
        sl = l[i] if stop == "low" else (h[i] + l[i]) / 2.0
        if entry == "break":
            if h[e] <= h[i]:
                i += 1
                continue
            px = max(o[e], h[i])
        else:
            px = o[e]
        risk = px - sl
        if risk <= 0:                      # gapped open below the stop: skip
            i += 1
            continue
        tgt = px + target_r * risk
        last = min(e + hold - 1, n - 1)
        exit_px, exit_i, why = c[last], last, "time"
        for j in range(e, last + 1):
            if l[j] <= sl:
                exit_px, exit_i, why = (min(o[j], sl) if j > e else sl), j, "stop"
                break
            if h[j] >= tgt:
                exit_px, exit_i, why = (max(o[j], tgt) if j > e else tgt), j, "target"
                break
        qty = int(CAPITAL // px)
        if qty == 0:
            i += 1
            continue
        gross = qty * (exit_px - px)
        cost = qty * (px + exit_px) * cost_pct / 100.0
        trades.append(dict(symbol=sym, signal_date=pd.Timestamp(dates[i]).date(),
                           entry_date=pd.Timestamp(dates[e]).date(), exit_date=pd.Timestamp(dates[exit_i]).date(),
                           entry=round(px, 2), stop=round(sl, 2), target=round(tgt, 2), exit=round(exit_px, 2),
                           reason=why, days=exit_i - e + 1, qty=qty,
                           r_mult=round((exit_px - px) / risk, 3), ret_pct=round((exit_px / px - 1) * 100, 3),
                           pnl=round(gross - cost, 2)))
        i = exit_i + 1                     # one position per stock at a time
    return trades


def summarise(t: pd.DataFrame) -> dict:
    if t.empty:
        return dict(trades=0)
    t = t.sort_values("exit_date")
    eq = t["pnl"].cumsum()
    wins, losses = t.loc[t["pnl"] > 0, "pnl"].sum(), -t.loc[t["pnl"] <= 0, "pnl"].sum()
    ev = pd.concat([pd.Series(1, index=pd.to_datetime(t["entry_date"])),
                    pd.Series(-1, index=pd.to_datetime(t["exit_date"]) + pd.Timedelta(days=1))]).sort_index()
    peak_open = int(ev.groupby(level=0).sum().cumsum().max())
    dd = eq - eq.cummax()
    dd_end = t["exit_date"].iloc[int(dd.to_numpy().argmin())]
    dd_start = t["exit_date"].iloc[int(eq.iloc[:int(dd.to_numpy().argmin()) + 1].to_numpy().argmax())]
    return dict(trades=len(t), win_pct=round((t["pnl"] > 0).mean() * 100, 1),
                avg_ret_pct=round(t["ret_pct"].mean(), 2), avg_R=round(t["r_mult"].mean(), 2),
                pf=round(wins / losses, 2) if losses else np.inf, net_pnl=round(t["pnl"].sum()),
                max_dd=round(min(dd.min(), 0)), dd_from=dd_start, dd_to=dd_end,
                peak_open=peak_open, capital_needed=round(peak_open * CAPITAL),
                avg_days=round(t["days"].mean(), 1))


def forward_returns(frames: dict[str, pd.DataFrame], horizons=(1, 3, 5, 10)) -> pd.DataFrame:
    """Next-open -> close after N days, no stops: does the signal beat the base filter and all days?"""
    rows = []
    for d in frames.values():
        o, c = d["open"].to_numpy(float), d["close"].to_numpy(float)
        valid = d["c_trend"].notna() & d["close"].rolling(200).mean().notna()
        for hz in horizons:
            fwd = pd.Series(np.nan, index=d.index)
            if len(d) > hz:
                fwd.iloc[:-hz] = (c[hz:] / o[1:len(d) - hz + 1] - 1) * 100
            for grp, mask in (("all days", valid), ("base (no wide-range)", d["base"] & ~d["c_wide"]),
                              ("SIGNAL", d["signal"])):
                v = fwd[mask].dropna()
                rows += [dict(group=grp, horizon=hz, ret=x) for x in v]
    f = pd.DataFrame(rows)
    out = f.groupby(["group", "horizon"])["ret"].agg(n="count", avg_pct="mean",
                                                      up_pct=lambda s: (s > 0).mean() * 100).round(2)
    return out.unstack("horizon")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--entry", choices=["open", "break"])
    ap.add_argument("--stop", choices=["low", "mid"])
    ap.add_argument("--target", type=float, help="target in R multiples")
    ap.add_argument("--hold", type=int, help="max holding days")
    ap.add_argument("--cost", type=float, default=0.25, help="round-trip cost %% of turnover (default 0.25)")
    ap.add_argument("--min-vol", type=float, default=10_000)
    ap.add_argument("--from", dest="start", help="only trades entered on/after YYYY-MM-DD")
    ap.add_argument("--to", dest="end", help="only trades entered on/before YYYY-MM-DD")
    ap.add_argument("--scan", action="store_true", help="list stocks passing on the latest cached days")
    a = ap.parse_args()

    frames = {}
    for s in symbols():
        df = load_daily(s)
        if df is not None and len(df) > 210:
            frames[s] = add_signals(df, min_vol=a.min_vol)
    print(f"Loaded {len(frames)} stocks, "
          f"{min(d['date'].iloc[0] for d in frames.values()).date()} -> "
          f"{max(d['date'].iloc[-1] for d in frames.values()).date()}")

    if a.scan:
        last = max(d["date"].iloc[-1] for d in frames.values())
        days = sorted({x for d in frames.values() for x in d["date"].iloc[-5:]})
        for day in days:
            hits = [s for s, d in frames.items() if d.loc[d["date"] == day, "signal"].any()]
            print(f"{day.date()}: {', '.join(hits) if hits else '-'}")
        print(f"(latest cached day {last.date()}; refresh candle_cache for today's list)")
        return

    n_sig = sum(int(d["signal"].sum()) for d in frames.values())
    days_with = len({x for d in frames.values() for x in d.loc[d["signal"], "date"]})
    print(f"Signals: {n_sig} on {days_with} different days\n")

    print("Forward return from next open, no stop (avg %, % of trades up):")
    print(forward_returns(frames).to_string(), "\n")

    grid = list(product([a.entry] if a.entry else ["open", "break"],
                        [a.stop] if a.stop else ["low", "mid"],
                        [a.target] if a.target else [1.5, 2.0, 3.0],
                        [a.hold] if a.hold else [5, 10]))
    rows, best = [], None
    for entry, stop, tr, hold in grid:
        trades = [x for s, d in frames.items() for x in simulate(d, s, entry, stop, tr, hold, a.cost)]
        t = pd.DataFrame(trades)
        if not t.empty and a.start:
            t = t[pd.to_datetime(t["entry_date"]) >= pd.Timestamp(a.start)]
        if not t.empty and a.end:
            t = t[pd.to_datetime(t["entry_date"]) <= pd.Timestamp(a.end)]
        sm = summarise(t)
        rows.append(dict(entry=entry, stop=stop, target_R=tr, hold=hold, **sm))
        if not t.empty and (best is None or sm["net_pnl"] > best[0]["net_pnl"]):
            best = (sm, t, (entry, stop, tr, hold))
    res = pd.DataFrame(rows).sort_values("net_pnl", ascending=False)
    print(f"Trade rules (Rs {CAPITAL:,.0f}/trade, {a.cost}% round-trip cost):")
    print(res.to_string(index=False), "\n")

    if best:
        sm, t, (entry, stop, tr, hold) = best
        t = t.sort_values("entry_date")
        t["year"] = pd.to_datetime(t["entry_date"]).dt.year
        print(f"Best: entry={entry} stop={stop} target={tr}R hold={hold}d")
        print(pd.DataFrame({y: summarise(g) for y, g in t.groupby("year")}).T.to_string(), "\n")
        print("Exit reasons:", t["reason"].value_counts().to_dict())
        out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wrd_backtest_trades.csv")
        t.drop(columns="year").to_csv(out, index=False)
        res.to_csv(out.replace("_trades", "_results"), index=False)
        print(f"Saved {out}")


if __name__ == "__main__":
    main()

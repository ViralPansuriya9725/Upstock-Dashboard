"""Williams %R + EMA + VWAP on Bitcoin, US30 (Dow) and Nasdaq 100.

Prices: Yahoo. BTC-USD for Bitcoin; Dow (YM=F) and Nasdaq 100 (NQ=F) futures stand in for the US30 /
NAS100 CFDs because they carry real volume, which VWAP needs.
  5m / 15m  last ~60 days (Yahoo's intraday limit)
  1h        ~2 years

Rules (defaults, change with flags):
  Trend   close above EMA(50) AND above session VWAP -> only longs; below both -> only shorts.
  Trigger Williams %R(14) crosses up through -80 (long) / down through -20 (short) - a pullback ending
          in the direction of the trend, on this candle or up to 2 before (--lookback 3), because
          %R at -80 usually puts price under VWAP for a candle or two.
  Exit    stop 1.5 x ATR(14), target 3 x ATR(14) (checked on candle high/low, stop first if both hit),
          or close back across VWAP against the trade (--no-vwap-exit turns this off).
  Session BTC 24/7, VWAP resets 00:00 UTC. US30 / NAS100 cash hours only, 09:30-16:00 New York,
          VWAP from 09:30, no entries after 15:30, flat at 15:55.
Costs: round-trip spread/fees - BTC 0.10% of price, US30 3 pts, NAS100 2 pts.
P&L is per 1 unit (1 BTC, 1 index point = 1 USD) plus in R (risk multiples) and % of price.

Usage: venv/bin/python wr_ema_vwap_backtest.py [--tf 15m|5m|1h] [--ema 50] [--wr 14] [--sl 1.5] [--tp 3] [--lookback 3] [--no-vwap-exit]
       venv/bin/python wr_ema_vwap_backtest.py --csv tv_YM1_15m.csv --market US30   (dump: node tv_dump_bars.cjs)
"""
import argparse
from datetime import time

import numpy as np
import pandas as pd
import requests

MARKETS = {  # name: yahoo symbol, 24/7?, round-trip cost (fn of price)
    "BTC": ("BTC-USD", True, lambda p: p * 0.0010),
    "US30": ("YM=F", False, lambda p: 3.0),
    "NAS100": ("NQ=F", False, lambda p: 2.0),
}
RANGE = {"5m": "60d", "15m": "60d", "1h": "730d"}


def yahoo(sym, interval, rng):
    r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}",
                     params={"interval": interval, "range": rng}, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
    res = r.json()["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    df = pd.DataFrame({k: q[k] for k in ("open", "high", "low", "close", "volume")},
                      index=pd.to_datetime(res["timestamp"], unit="s", utc=True))
    return df.dropna(subset=["open", "high", "low", "close"]).fillna({"volume": 0})


def load_csv(path):
    df = pd.read_csv(path)
    df.index = pd.to_datetime(df.pop("time"), unit="s", utc=True)
    return df.sort_index()


def prepare(df, crypto, a):
    if crypto:
        df = df.copy()
        day = df.index.date
    else:
        df = df.tz_convert("America/New_York")
        t = df.index.time
        df = df[(df.index.dayofweek < 5) & (t >= time(9, 30)) & (t < time(16, 0))].copy()
        day = df.index.date
    tp = (df["high"] + df["low"] + df["close"]) / 3
    v = df["volume"].replace(0, np.nan).fillna(1.0)        # bars without volume count equally
    df["vwap"] = (tp * v).groupby(day).cumsum() / v.groupby(day).cumsum()
    df["ema"] = df["close"].ewm(span=a.ema, adjust=False).mean()
    hh, ll = df["high"].rolling(a.wr).max(), df["low"].rolling(a.wr).min()
    df["wr"] = -100 * (hh - df["close"]) / (hh - ll).replace(0, np.nan)
    pc = df["close"].shift()
    tr = pd.concat([df["high"] - df["low"], (df["high"] - pc).abs(), (df["low"] - pc).abs()], axis=1).max(axis=1)
    df["atr"] = tr.ewm(alpha=1 / 14, adjust=False).mean()
    df["day"] = day
    return df.iloc[max(a.ema, a.wr, 14) * 2:]


def run(df, crypto, cost_fn, a):
    o, h, l, c = (df[k].to_numpy() for k in ("open", "high", "low", "close"))
    vw, ema, wr, atr, ts, day = (df["vwap"].to_numpy(), df["ema"].to_numpy(), df["wr"].to_numpy(),
                                 df["atr"].to_numpy(), df.index, df["day"].to_numpy())
    trades, pos = [], None   # side, entry, stop, target, risk, t0

    def close(px, i, why):
        nonlocal pos
        side, entry, _, _, risk, t0 = pos
        cost = cost_fn(entry)
        pnl = side * (px - entry) - cost
        trades.append(dict(entry_time=t0, exit_time=ts[i], side="LONG" if side > 0 else "SHORT",
                           entry=round(entry, 2), exit=round(px, 2), pnl=round(pnl, 2),
                           r=round(pnl / risk, 2), pct=round(100 * pnl / entry, 3), why=why))
        pos = None

    for i in range(1, len(df)):
        t = ts[i].time() if not crypto else None
        if pos:
            side, entry, stop, target, risk, t0 = pos
            if not crypto and day[i] != day[i - 1]:
                close(c[i - 1], i - 1, "EOD")
            elif side > 0 and l[i] <= stop:
                close(min(stop, o[i]), i, "SL")
            elif side < 0 and h[i] >= stop:
                close(max(stop, o[i]), i, "SL")
            elif side > 0 and h[i] >= target:
                close(max(target, o[i]), i, "TP")
            elif side < 0 and l[i] <= target:
                close(min(target, o[i]), i, "TP")
            elif a.vwap_exit and side * (c[i] - vw[i]) < 0:
                close(c[i], i, "VWAP")
            elif not crypto and t >= time(15, 55):
                close(c[i], i, "EOD")
        if pos or np.isnan(wr[i - 1]) or np.isnan(wr[i]):
            continue
        if not crypto and (t >= time(15, 30) or day[i] != day[i - 1]):
            continue
        ks = range(max(1, i - a.lookback + 1), i + 1)   # %R cross on this candle or the last few
        long_ = c[i] > ema[i] and c[i] > vw[i] and any(wr[k - 1] <= -80 < wr[k] for k in ks)
        short = c[i] < ema[i] and c[i] < vw[i] and any(wr[k - 1] >= -20 > wr[k] for k in ks)
        if long_ or short:
            side, risk = (1 if long_ else -1), a.sl * atr[i]
            pos = (side, c[i], c[i] - side * risk, c[i] + side * a.tp * atr[i], risk, ts[i])
    return pd.DataFrame(trades)


def stats(tr):
    if tr.empty:
        return dict(trades=0)
    w = tr[tr.pnl > 0]
    eq = tr.r.cumsum()
    gl = -tr.pnl[tr.pnl < 0].sum()
    return dict(trades=len(tr), win=round(100 * len(w) / len(tr), 1), total_R=round(tr.r.sum(), 1),
                avg_R=round(tr.r.mean(), 3), maxDD_R=round((eq.cummax() - eq).max(), 1),
                pf=round(w.pnl.sum() / gl, 2) if gl else float("inf"),
                pnl_pts=round(tr.pnl.sum(), 1), pnl_pct=round(tr.pct.sum(), 1),
                longs_R=round(tr.r[tr.side == "LONG"].sum(), 1), shorts_R=round(tr.r[tr.side == "SHORT"].sum(), 1))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tf", default="15m", choices=list(RANGE))
    ap.add_argument("--ema", type=int, default=50)
    ap.add_argument("--wr", type=int, default=14)
    ap.add_argument("--sl", type=float, default=1.5)
    ap.add_argument("--tp", type=float, default=3.0)
    ap.add_argument("--lookback", type=int, default=3, help="%%R cross may be up to N candles old")
    ap.add_argument("--no-vwap-exit", dest="vwap_exit", action="store_false",
                    help="exit only on stop, target or end of day, not on a close back across VWAP")
    ap.add_argument("--csv", help="candles from a file (time as unix seconds,open,high,low,close,volume) "
                                  "instead of Yahoo, e.g. a TradingView dump; needs --market")
    ap.add_argument("--market", choices=list(MARKETS), help="which market the --csv candles are")
    a = ap.parse_args()
    if a.csv and not a.market:
        ap.error("--csv needs --market")
    rows, all_tr = [], []
    for name, (sym, crypto, cost_fn) in MARKETS.items():
        if a.csv and name != a.market:
            continue
        raw = load_csv(a.csv) if a.csv else yahoo(sym, a.tf, RANGE[a.tf])
        df = prepare(raw, crypto, a)
        tr = run(df, crypto, cost_fn, a)
        tr.insert(0, "market", name)
        all_tr.append(tr)
        rows.append(dict(market=name, frm=df.index[0].date(), to=df.index[-1].date(), **stats(tr)))
    print(f"\nWilliams %R({a.wr}) + EMA({a.ema}) + VWAP | {a.tf} | lookback {a.lookback} | SL {a.sl} ATR, TP {a.tp} ATR, "
          f"{'VWAP exit' if a.vwap_exit else 'no VWAP exit'}\n")
    print(pd.DataFrame(rows).to_string(index=False))
    src = f"{a.market}_csv" if a.csv else a.tf
    out = f"wr_ema_vwap_trades_{src}{'' if a.vwap_exit else '_novwapexit'}.csv"
    pd.concat(all_tr).to_csv(out, index=False)
    print(f"\nTrades -> {out}")


if __name__ == "__main__":
    main()

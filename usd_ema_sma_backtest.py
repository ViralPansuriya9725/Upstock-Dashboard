"""USD Index tab markets (Nasdaq MNQ, Bitcoin 0.1, Ether 1, Gold 10 oz): EMA 9 / EMA 18 (what TradePilot runs)
vs EMA 9 / SMA 50. Always in the market, reverse on the opposite cross, 1 contract, $2.50 a side.
Exits: none / the market's stop loss / that stop plus TradePilot's trailing stop (trail by the stop size once
that far in profit). Yahoo Finance bars: 5m-30m last 60 days, 1h last ~2 years.
Usage: venv/bin/python usd_ema_sma_backtest.py [nq btc eth xau]"""
import sys
from datetime import datetime, timezone
import httpx

MARKETS = {  # key: (yahoo, $ per point, stop points, name)
    "nq": ("NQ=F", 2.0, 100.0, "Nasdaq"), "btc": ("BTC-USD", 0.1, 1000.0, "Bitcoin"),
    "eth": ("ETH-USD", 1.0, 50.0, "Ether"), "xau": ("GC=F", 10.0, 15.0, "Gold")}
FEE = 2.5
RANGES = [("5m", "60d"), ("15m", "60d"), ("30m", "60d"), ("1h", "730d")]


def get(yahoo, interval, rng):
    iv = "60m" if interval == "1h" else interval
    r = httpx.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{yahoo}?interval={iv}&range={rng}",
                  headers={"User-Agent": "Mozilla/5.0"}, timeout=30).json()["chart"]["result"][0]
    q = r["indicators"]["quote"][0]
    return [(t, o, h, l, c) for t, o, h, l, c in zip(r["timestamp"], q["open"], q["high"], q["low"], q["close"])
            if None not in (o, h, l, c)][:-1]          # the last bar is still forming


def ema(xs, n):
    k, out = 2 / (n + 1), [xs[0]]
    for x in xs[1:]:
        out.append(out[-1] + k * (x - out[-1]))
    return out


def sma(xs, n):
    out, s = [], 0.0
    for i, x in enumerate(xs):
        s += x - (xs[i - n] if i >= n else 0)
        out.append(s / n if i >= n - 1 else None)
    return out


def bt(bars, slow_kind, slow, pv, sl=None, trail=False):
    c = [b[4] for b in bars]
    f, s = ema(c, 9), (ema(c, slow) if slow_kind == "ema" else sma(c, slow))
    pos = None; out = []
    def close(px, why):
        out.append(((px - pos["e"]) * pos["d"] * pv - 2 * FEE, why))
    for i in range(slow + 1, len(bars)):
        _, o, h, l, cl = bars[i]
        if pos and sl:
            hit = l <= pos["stop"] if pos["d"] > 0 else h >= pos["stop"]
            if hit:
                px = min(o, pos["stop"]) if pos["d"] > 0 else max(o, pos["stop"])
                close(px, "TRAIL" if pos["trail"] else "SL"); pos = None
            elif trail:
                pos["peak"] = max(pos["peak"], h) if pos["d"] > 0 else min(pos["peak"], l)
                if (pos["peak"] - pos["e"]) * pos["d"] >= sl:
                    st = pos["peak"] - sl * pos["d"]
                    if (st - pos["stop"]) * pos["d"] > 0:
                        pos["stop"], pos["trail"] = st, True
        b, a = f[i - 1] - s[i - 1], f[i] - s[i]
        d = 1 if b <= 0 < a else -1 if b >= 0 > a else 0
        if not d:
            continue
        if pos and pos["d"] != d:
            close(cl, "CROSS"); pos = None
        if not pos:
            pos = dict(d=d, e=cl, peak=cl, trail=False, stop=cl - (sl or 0) * d)
    if pos:
        close(c[-1], "OPEN")
    return out


def show(label, tr):
    p = [x for x, _ in tr]; eq = pk = dd = 0.0
    for x in p:
        eq += x; pk = max(pk, eq); dd = min(dd, eq - pk)
    w = [x for x in p if x > 0]; ls = -sum(x for x in p if x <= 0)
    pf = sum(w) / ls if ls else float("inf")
    print(f"  {label:24} trades {len(p):4}  win {100*len(w)/max(len(p),1):4.1f}%  net ${sum(p):>9,.0f}  "
          f"PF {pf:4.2f}  DD ${dd:>8,.0f}")


for key in (sys.argv[1:] or list(MARKETS)):
    yahoo, pv, stop, name = MARKETS[key]
    print(f"\n{name} ({yahoo}), stop {stop:g} pts")
    for tf, rng in RANGES:
        bars = get(yahoo, tf, rng)
        d0, d1 = (datetime.fromtimestamp(bars[k][0], timezone.utc).date() for k in (0, -1))
        print(f" {tf}  {d0} -> {d1}  ({(d1 - d0).days} days)")
        show("EMA 9/18 (now running)", bt(bars, "ema", 18, pv, stop, True))
        show("EMA 9 / SMA 50", bt(bars, "sma", 50, pv))
        show("EMA 9 / SMA 50 + stop", bt(bars, "sma", 50, pv, stop))
        show("EMA 9 / SMA 50 + trail", bt(bars, "sma", 50, pv, stop, True))

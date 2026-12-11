"""NIFTY EMA 9 / SMA 18 crossover -> ATM weekly option, reverse on the opposite cross. Oct 2025 - Oct 2026.
Premiums modelled with Black-Scholes. Usage: venv/bin/python nifty_ema_sma_backtest.py"""
import sys, math, collections
from datetime import datetime, time, timedelta, date
import numpy as np, pandas as pd
sys.path.insert(0, __import__("os").path.dirname(__import__("os").path.abspath(__file__)))
from hv_options_backtest import option_price
from pdh_options_backtest import cost_side

m1 = pd.read_csv("candle_cache/NIFTY_1minute_2025-10-13_2026-10-13.csv")
m1["timestamp"] = pd.to_datetime(m1["timestamp"]).dt.tz_localize(None)
m1 = m1.set_index("timestamp")
LOT, CHG = 65, 110.0
d1 = m1["close"].resample("1D").last().dropna()
rv = (np.log(d1).diff().rolling(20).std() * math.sqrt(252) * 1.1).clip(lower=0.10)


def expiry(t, min_days):
    d = t.date()
    while True:
        if d.weekday() == 1 and (datetime.combine(d, time(15, 30)) - t) >= timedelta(days=min_days):
            return d
        d += timedelta(days=1)


def run(mins, sl=None, min_days=3, last_entry=time(15, 0), start=time(9, 15), confirm=0, terminal=False, slow=18):
    """terminal=True: the Paper Trading Terminal's exits - SL 10%, at +10% book half and move the stop to
    cost, trail 10% below the peak, exit all at +20%."""
    if terminal is True:
        sl = 10
    b = m1.resample(f"{mins}min", origin="start_day", offset="15min").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
    b = b[(b.index.time >= time(9, 15)) & (b.index.time < time(15, 30))]
    c = b["close"]; ema = c.ewm(span=9, adjust=False).mean(); sma = c.rolling(slow).mean()
    diff = (ema - sma).to_numpy(); ts = b.index; o, h, l, cl = (b[k].to_numpy() for k in ("open", "high", "low", "close"))
    tr, pos = [], None
    def P(kind, spot, p, t):
        y = max((datetime.combine(p["exp"], time(15, 30)) - t).total_seconds() / (365 * 86400), 1e-5)
        return float(option_price(kind, spot, p["k"], y, p["vol"]))
    def close(p, px, t, why, frac=1.0):
        sell = px * (1 - cost_side(px))
        q = p.get("left", 1.0) * frac
        p["left"] = p.get("left", 1.0) - q
        tr.append(dict(t=p["t"], x=t, why=why, kind=p["kind"], pnl=(sell - p["buy"]) * LOT * q - CHG * frac,
                       part=frac < 1))
    for i in range(slow + 1, len(b)):
        t = ts[i].to_pydatetime(); end = t + timedelta(minutes=mins)
        if pos and pos["t"].date() != t.date():
            close(pos, P(pos["kind"], o[i], pos, t), t, "EOD"); pos = None
        if pos and sl:
            lo = P(pos["kind"], l[i] if pos["kind"] == "CE" else h[i], pos, t)
            if lo <= pos["sl"]:
                close(pos, min(pos["sl"], P(pos["kind"], o[i], pos, t)), t, "SL" if pos["sl"] < pos["p0"] else "BE/TRAIL"); pos = None
            elif terminal:
                hi = P(pos["kind"], h[i] if pos["kind"] == "CE" else l[i], pos, t)
                if not pos.get("half") and hi >= pos["p0"] * 1.10:
                    pos["half"] = True; close(pos, pos["p0"] * 1.10, t, "HALF", 0.5)
                    pos["sl"] = max(pos["sl"], pos["p0"])
                if terminal == "half":
                    pass
                elif hi >= pos["p0"] * 1.20:
                    close(pos, pos["p0"] * 1.20, t, "TARGET"); pos = None
                elif hi >= pos["p0"] * 1.10:
                    pos["sl"] = max(pos["sl"], hi * 0.90)
        if pos and end.time() >= time(15, 15):
            close(pos, P(pos["kind"], cl[i], pos, end), end, "EOD"); pos = None
            continue
        up = diff[i - 1] <= 0 < diff[i]; dn = diff[i - 1] >= 0 > diff[i]
        if not (up or dn):
            continue
        side = "CE" if up else "PE"
        if pos and pos["kind"] != side:
            close(pos, P(pos["kind"], cl[i], pos, end), end, "CROSS"); pos = None
        if pos or end.time() > last_entry or t.time() < start:
            continue
        dd = pd.Timestamp(t.date()) - pd.Timedelta(days=1)
        vol = float(rv[:dd].iloc[-1]) if len(rv[:dd].dropna()) else 0.13
        p = dict(kind=side, k=round(cl[i] / 50) * 50, exp=expiry(end, min_days), vol=vol, t=end)
        p0 = P(side, cl[i], p, end); p.update(p0=p0, buy=p0 * (1 + cost_side(p0)), sl=p0 * (1 - (sl or 0) / 100))
        pos = p
    return tr


def show(name, tr):
    p = np.array([t["pnl"] for t in tr]); eq = np.cumsum(p)
    w, ls = p[p > 0], p[p <= 0]
    mon = collections.defaultdict(float)
    for t in tr: mon[t["x"].strftime("%y-%m")] += t["pnl"]
    days = len({t["t"].date() for t in tr})
    n = sum(not t.get("part") for t in tr)
    print(f"{name:26} trades {n:5} ({n/max(days,1):.1f}/day) win {100*len(w)/len(p):4.1f}% net Rs{p.sum():>10,.0f} "
          f"PF {w.sum()/-ls.sum():.2f} DD Rs{(eq-np.maximum.accumulate(eq)).min():>9,.0f} months+ {sum(v>0 for v in mon.values())}/{len(mon)} "
          f"{dict(collections.Counter(t['why'] for t in tr))}", flush=True)


if __name__ == "__main__" and len(sys.argv) > 1 and sys.argv[1] == "50":    # EMA 9 / SMA 50
    for mins in (3, 5, 15, 30):
        show(f"{mins}m 9/18 reverse", run(mins))
        show(f"{mins}m 9/50 reverse", run(mins, slow=50))
        show(f"{mins}m 9/50 + SL20", run(mins, sl=20, slow=50))
        show(f"{mins}m 9/50 + SL30", run(mins, sl=30, slow=50))
        show(f"{mins}m 9/50 terminal rules", run(mins, terminal=True, slow=50))
    sys.exit()

if __name__ == "__main__" and len(sys.argv) > 1 and sys.argv[1] == "terminal":
    for mins in (5, 15, 30):
        show(f"{mins}m from 10:00 SL30", run(mins, sl=30, start=time(10, 0)))
        show(f"{mins}m terminal rules", run(mins, start=time(10, 0), terminal=True))
        show(f"{mins}m terminal from 09:15", run(mins, terminal=True))
        show(f"{mins}m SL30 + half at +10%", run(mins, sl=30, start=time(10, 0), terminal="half"))
    sys.exit()

for mins in (3, 5, 15):
    show(f"{mins}m reverse", run(mins))
    show(f"{mins}m + SL20", run(mins, sl=20))
show("5m from 09:30", run(5, start=time(9, 30)))
show("15m from 09:45", run(15, start=time(9, 45)))
show("5m nearest expiry(0d)", run(5, min_days=0))

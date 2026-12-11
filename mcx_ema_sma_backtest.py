"""MCX cross on futures candles -> ATM monthly option: EMA 9 / EMA 18 (what TradePilot's MCX panel runs) vs
EMA 9 / SMA 50. Cross up buys the call, cross down the put; the opposite cross closes and reverses. Stop 30% of
the premium, buys 09:30 - 22:00, expiry-day exit 23:00; carry overnight (the panel) or square off at 22:50.
Premiums modelled with Black-Scholes on the future (no MCX option history). 1 lot, 0.3% a side + Rs 100 a trade.
Data: candle_cache/mcx_futs_15m.pkl (15m candles of live futures from Upstox v3; only live contracts have history).
Usage: venv/bin/python mcx_ema_sma_backtest.py"""
import pickle, sys, math, os, collections
from datetime import datetime, date, time, timedelta
import numpy as np
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from hv_options_backtest import option_price

F = pickle.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "candle_cache/mcx_futs_15m.pkl"), "rb"))
CONTRACT = {"GOLDM": "2027-01-05", "SILVERM": "2027-02-26", "CRUDEOIL": "2026-12-18"}   # longest history each
MULT = {"CRUDEOIL": 100, "GOLDM": 10, "SILVERM": 5}
STEP = {"CRUDEOIL": 50, "GOLDM": 500, "SILVERM": 1000}
EXP_DAY = {"CRUDEOIL": 16, "GOLDM": 28, "SILVERM": 25}            # past option expiries (approx.)
LIVE_EXP = {"CRUDEOIL": ["2026-12-16", "2027-01-15", "2027-02-17"], "GOLDM": ["2026-12-29", "2027-01-29", "2027-02-26"],
            "SILVERM": ["2026-12-28", "2027-01-25", "2027-02-19", "2027-03-25"]}
MIN_DAYS, COST, FLAT = 2, 0.003, 100.0


def expiries(u):
    return [date(2026, m, EXP_DAY[u]) for m in range(4, 12)] + [date.fromisoformat(x) for x in LIVE_EXP[u]]


def pick_exp(u, ts):
    for e in expiries(u):
        if datetime.combine(e, time(23, 30)) - ts >= timedelta(days=MIN_DAYS):
            return e


def yrs(e, ts):
    return max((datetime.combine(e, time(23, 30)) - ts).total_seconds() / (365 * 86400), 1 / (365 * 24 * 4))


def ema(x, n):
    k, e, out = 2 / (n + 1), None, []
    for v in x:
        e = v if e is None else e + k * (v - e); out.append(e)
    return np.array(out)


def sma(x, n):
    s = np.convolve(x, np.ones(n) / n, "valid")
    return np.concatenate([np.full(n - 1, np.nan), s])


def resample(raw, mins):
    out = collections.OrderedDict()
    for k, v in raw:
        t = datetime.fromisoformat(k[:19])
        if mins > 15:
            base = datetime.combine(t.date(), time(9, 0))
            t = base + timedelta(minutes=(int((t - base).total_seconds() // 60) // mins) * mins)
        b = out.get(t)
        out[t] = list(v[:4]) if b is None else [b[0], max(b[1], v[1]), min(b[2], v[2]), v[3]]
    return list(out.keys()), np.array(list(out.values()), float)


def run(u, mins, slow=18, kind="ema", sl=0.30, carry=True, first=time(9, 30), last=time(22, 0), exit_=time(22, 50)):
    ts, a = resample(F[(u, CONTRACT[u])], mins)
    o, h, l, c = a.T
    fa, sa = ema(c, 9), (sma(c, slow) if kind == "sma" else ema(c, slow))
    days = sorted({t.date() for t in ts})
    dclose = {t.date(): x for t, x in zip(ts, c)}
    rets = {d: math.log(dclose[d] / dclose[p]) for p, d in zip(days, days[1:])}
    def vol(d):
        r = [rets[x] for x in days if x in rets and x < d][-20:]
        return max(0.12, np.std(r) * math.sqrt(252) * 1.1) if len(r) >= 10 else None
    prem = lambda p, s, t: float(option_price(p["kind"], s, p["k"], yrs(p["exp"], t), p["vol"]))
    trades, pos = [], None
    def close(p, px, t, why):
        trades.append(dict(pnl=(px * (1 - COST) - p["buy"]) * MULT[u] - FLAT, why=why, t=p["t"]))
    tf = timedelta(minutes=mins)
    for i, t in enumerate(ts):
        end = t + tf
        if pos and (t.date() > pos["exp"] or (t.date() == pos["exp"] and end.time() >= time(23, 0))):
            close(pos, prem(pos, c[i], end), end, "EXPIRY"); pos = None
        if pos:
            if min(prem(pos, l[i], t), prem(pos, h[i], t)) <= pos["sl"]:
                close(pos, min(pos["sl"], prem(pos, o[i], t)), t, "SL"); pos = None
            elif not carry and (end.time() >= exit_ or t.date() > pos["t"].date()):
                close(pos, prem(pos, c[i], end), end, "EOD"); pos = None
        if i <= slow:
            continue
        side = "CE" if fa[i] > sa[i] and fa[i - 1] <= sa[i - 1] else "PE" if fa[i] < sa[i] and fa[i - 1] >= sa[i - 1] else None
        if not side:
            continue
        if pos and pos["kind"] != side:
            close(pos, prem(pos, c[i], end), end, "CROSS"); pos = None
        if pos or not (first <= end.time() <= last) or end.date() != t.date():
            continue
        v = vol(t.date())
        if v is None:
            continue
        p = dict(kind=side, k=round(c[i] / STEP[u]) * STEP[u], exp=pick_exp(u, end), vol=v, t=end)
        p0 = prem(p, c[i], end); p.update(buy=p0 * (1 + COST), sl=p0 * (1 - sl)); pos = p
    if pos:
        close(pos, prem(pos, c[-1], ts[-1]), ts[-1], "OPEN")
    return trades


def line(name, tr):
    p = [t["pnl"] for t in tr]; w = [x for x in p if x > 0]; ls = [x for x in p if x <= 0]
    eq = np.cumsum(p) if p else np.zeros(1); dd = float(np.min(eq - np.maximum.accumulate(eq)))
    print(f"  {name:24} trades {len(p):4} win {100*len(w)/max(1,len(p)):5.1f}% net Rs{sum(p):>10,.0f} "
          f"PF {sum(w)/-sum(ls) if sum(ls) else float('nan'):4.2f} DD Rs{dd:>9,.0f}", flush=True)


if __name__ == "__main__":
    tot = collections.defaultdict(list)
    for u in CONTRACT:
        raw = F[(u, CONTRACT[u])]
        print(f"\n{u} {CONTRACT[u][:7]} future, {raw[0][0][:10]} -> {raw[-1][0][:10]}")
        for mins in (15, 30, 60):
            for name, kw in ((f"{mins}m 9/18 carry", {}), (f"{mins}m 9/50 carry", dict(slow=50, kind="sma")),
                             (f"{mins}m 9/50 intraday", dict(slow=50, kind="sma", carry=False))):
                tr = run(u, mins, **kw); tot[name] += tr; line(name, tr)
    print("\nALL THREE (one lot each)")
    for n, tr in tot.items():
        line(n, tr)

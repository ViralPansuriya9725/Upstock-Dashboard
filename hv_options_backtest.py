"""
High-volume stock option backtest: when a stock trades well above its normal volume,
buy its ATM call (stock up on the day) or ATM put (stock down) on a confirming signal.

Reuses pdh_options_backtest.py: same data (candle_cache, Oct 2025 - Oct 2026), Black-Scholes
premiums (puts via put-call parity), costs, Rs 50,000 per trade and the live exits
(SL 10%, target 20%, trailing 10% after +10%, hold until exit or expiry 15:15).

No look-ahead: every signal is judged at a completed 5-min bar's close and entered at that
close; relative volume uses the day's volume up to and including that bar vs the average of
the last 10 sessions at the same time.

Usage:  venv/bin/python hv_options_backtest.py          all entry rules
        venv/bin/python hv_options_backtest.py --live   the dashboard's HV_ORB settings (intraday, no trailing)
"""

from __future__ import annotations

import math
import os
import sys
from dataclasses import dataclass
from datetime import date, time

import numpy as np
import pandas as pd

from pdh_options_backtest import (CACHE, CAPITAL, CHARGES, RANGE, RATE, Trade, call_price, cost_side, load,
                                  pick_expiry, strike_step, summarise, symbols, years_to)


def option_price(kind, spot, strike, years, vol):
    c = call_price(spot, strike, years, vol)
    if kind == "CE":
        return c
    years = np.maximum(np.asarray(years, dtype=float), 1e-5)
    return np.maximum(c - np.asarray(spot, dtype=float) + strike * np.exp(-RATE * years), 0.05)


@dataclass(frozen=True)
class Rule:
    name: str
    signal: str                  # "move", "vwap", "dayhigh", "orb"
    rvol: float = 2.0
    move_pct: float = 1.0        # for "move": day change vs previous close
    start: time = time(9, 30)    # earliest signal bar close
    nifty: bool = False          # calls only while NIFTY is above its open, puts only while below
    nifty_calls: bool = True     # with nifty on: apply the NIFTY rule to calls
    nifty_puts: bool = True      # with nifty on: apply the NIFTY rule to puts
    min_premium: float = 10.0
    sl_pct: float = 10.0
    tgt_pct: float = 20.0
    trail_pct: float = 10.0
    trail_start_pct: float = 10.0
    sides: str = "both"          # "both", "CE", "PE"
    intraday: bool = False       # square off at 15:15 the same day (the live intraday-only rule)


def signals(m5: pd.DataFrame, prev_close: pd.Series, r: Rule):
    """Per bar: +1 (call), -1 (put) or 0, using data up to and including that bar."""
    day = m5["day"]
    cum = m5.groupby("day")["volume"].cumsum()
    cum_avg = cum.groupby(m5["tod"]).transform(lambda s: s.shift(1).rolling(10, min_periods=5).mean())
    rv = (cum / cum_avg).to_numpy(float)
    c = m5["close"].to_numpy(float)
    pc = day.map(prev_close).to_numpy(float)
    chg = (c / pc - 1.0) * 100.0
    up, dn = chg > 0, chg < 0
    if r.signal == "move":
        up, dn = chg >= r.move_pct, chg <= -r.move_pct
    elif r.signal == "vwap":
        tp = (m5["high"] + m5["low"] + m5["close"]) / 3.0
        vw = ((tp * m5["volume"]).groupby(day).cumsum() / m5.groupby("day")["volume"].cumsum()).to_numpy(float)
        up, dn = up & (c > vw), dn & (c < vw)
    elif r.signal == "dayhigh":
        prior_hi = m5.groupby("day")["high"].transform(lambda s: s.cummax().shift(1)).to_numpy(float)
        prior_lo = m5.groupby("day")["low"].transform(lambda s: s.cummin().shift(1)).to_numpy(float)
        up, dn = up & (c > prior_hi), dn & (c < prior_lo)
    elif r.signal == "orb":
        first = m5["tod"] < time(9, 30)
        or_hi = m5["high"].where(first).groupby(day).transform("max").to_numpy(float)
        or_lo = m5["low"].where(first).groupby(day).transform("min").to_numpy(float)
        up, dn = up & (c > or_hi), dn & (c < or_lo)
    bar_close = (m5["timestamp"] + pd.Timedelta(minutes=5)).dt.time.to_numpy()
    ok_time = np.array([r.start <= t <= time(15, 0) for t in bar_close])
    hv = np.nan_to_num(rv) >= r.rvol
    sig = np.where(hv & ok_time & up, 1, np.where(hv & ok_time & dn, -1, 0))
    if r.sides == "CE":
        sig[sig < 0] = 0
    elif r.sides == "PE":
        sig[sig > 0] = 0
    return sig


def simulate(sym, m5, d1, nifty_side, r: Rule):
    trades = []
    prev_close = d1["close"].shift(1)
    sig = signals(m5, prev_close, r)
    ts = m5["timestamp"].to_numpy()
    o, h, l, c = (m5[k].to_numpy(float) for k in ("open", "high", "low", "close"))
    days, tods = m5["day"].to_numpy(), m5["tod"].to_numpy()
    day_start = np.flatnonzero(np.r_[True, days[1:] != days[:-1]])
    day_end = np.r_[day_start[1:], len(m5)]
    for s0, e0 in zip(day_start, day_end):
        d = days[s0]
        if d not in d1.index:
            continue
        vol = d1.at[d, "vol"]
        if not (vol > 0):
            continue
        vol = max(0.15, vol * 1.1)
        hits = np.flatnonzero(sig[s0:e0]) + s0
        if r.nifty:
            hits = [i for i in hits if not (r.nifty_calls if sig[i] > 0 else r.nifty_puts)
                    or nifty_side.get(pd.Timestamp(ts[i]), 0) == sig[i]]
        if len(hits) == 0:
            continue
        i = hits[0]                                  # one trade per stock per day: the first signal
        kind = "CE" if sig[i] > 0 else "PE"
        t0 = pd.Timestamp(ts[i]) + pd.Timedelta(minutes=5)
        spot = c[i]
        expiry = pick_expiry(d, 0)
        k = round(spot / strike_step(spot)) * strike_step(spot)
        prem0 = float(option_price(kind, spot, k, years_to(expiry, t0), vol))
        if prem0 < r.min_premium:
            continue
        buy = prem0 * (1 + cost_side(prem0))
        sl_p, tgt_p = prem0 * (1 - r.sl_pct / 100.0), prem0 * (1 + r.tgt_pct / 100.0)
        peak, trailing = prem0, False
        exit_prem = reason = exit_ts = None
        j = i + 1
        while j < len(m5):
            tj = pd.Timestamp(ts[j])
            if days[j] > expiry:
                break
            yrs = years_to(expiry, tj)
            pa, pb = (float(x) for x in option_price(kind, [l[j], h[j]], k, yrs, vol))
            p_lo, p_hi = min(pa, pb), max(pa, pb)
            p_open = float(option_price(kind, o[j], k, yrs, vol))
            if p_lo <= sl_p:
                exit_prem, reason = min(sl_p, p_open), ("TRAIL_STOP" if trailing else "STOP_LOSS")
            elif p_hi >= tgt_p:
                exit_prem, reason = max(tgt_p, p_open), "TARGET"
            elif r.trail_pct > 0:
                peak = max(peak, p_hi)
                if peak >= prem0 * (1 + r.trail_start_pct / 100.0):
                    new_sl = peak * (1 - r.trail_pct / 100.0)
                    if new_sl > sl_p:
                        sl_p, trailing = new_sl, True
            if exit_prem is None and days[j] == expiry and tods[j] >= time(15, 10):
                exit_prem, reason = float(option_price(kind, c[j], k, yrs, vol)), "EXPIRY"
            if exit_prem is None and r.intraday and (days[j] != d or tods[j] >= time(15, 10)):
                exit_prem, reason = float(option_price(kind, c[j], k, yrs, vol)), "EOD_CLOSE"
            if exit_prem is not None:
                exit_ts = tj
                break
            j += 1
        if exit_prem is None:
            jj = min(j, len(m5) - 1)
            exit_ts = pd.Timestamp(ts[jj])
            exit_prem = float(option_price(kind, c[jj], k, years_to(expiry, exit_ts), vol))
            reason = "OPEN_AT_END"
        pnl = CAPITAL * (exit_prem * (1 - cost_side(exit_prem)) / buy - 1.0) - CHARGES
        trades.append(Trade(f"{sym} {kind}", t0, exit_ts, prem0, exit_prem, reason, pnl))
    return trades


RULES = []
for x in (1.5, 2.0, 3.0):
    RULES += [
        Rule(f"move>=1% rvol{x}", "move", rvol=x),
        Rule(f"move>=2% rvol{x}", "move", rvol=x, move_pct=2.0),
        Rule(f"vwap rvol{x}", "vwap", rvol=x),
        Rule(f"day-high/low break rvol{x}", "dayhigh", rvol=x, start=time(9, 45)),
        Rule(f"opening-range break rvol{x}", "orb", rvol=x),
    ]


# HV_ORB as the dashboard runs it: opening-range break + NIFTY same way, no trailing stop,
# squared off at 15:15 (intraday only). Old defaults vs the new 1.75x / target 20% / SL 10%.
LIVE_RULES = [
    Rule("live old: 3x SL20 TGT40", "orb", rvol=3.0, nifty=True, sl_pct=20, tgt_pct=40, trail_pct=0, intraday=True),
    Rule("live new: 1.75x SL10 TGT20", "orb", rvol=1.75, nifty=True, sl_pct=10, tgt_pct=20, trail_pct=0, intraday=True),
    Rule("1.75x SL20 TGT40", "orb", rvol=1.75, nifty=True, sl_pct=20, tgt_pct=40, trail_pct=0, intraday=True),
    Rule("3x SL10 TGT20", "orb", rvol=3.0, nifty=True, sl_pct=10, tgt_pct=20, trail_pct=0, intraday=True),
]


def main(rules=None):
    syms = symbols()
    data = {s: d for s in syms if (d := load(s)) is not None}
    nf = pd.read_csv(os.path.join(CACHE, f"NIFTY_5minute_{RANGE}.csv"))
    nf["timestamp"] = pd.to_datetime(nf["timestamp"])
    nf["day_open"] = nf.groupby(nf["timestamp"].dt.date)["open"].transform("first")
    nifty_side = dict(zip(nf["timestamp"], np.sign(nf["close"] - nf["day_open"]).astype(int)))
    print(f"{len(data)} stocks loaded", flush=True)
    rows, all_tr = [], {}
    for r in rules or RULES:
        tr = [t for s, (m5, d1) in data.items() for t in simulate(s, m5, d1, nifty_side, r)]
        all_tr[r.name] = tr
        row = summarise(r.name, tr)
        if tr:
            row["calls_pnl"] = round(sum(t.pnl for t in tr if t.sym.endswith("CE")), 0)
            row["puts_pnl"] = round(sum(t.pnl for t in tr if t.sym.endswith("PE")), 0)
            row["per_day"] = round(len(tr) / len({t.entry_ts.date() for t in tr}), 1)
        rows.append(row)
        print(f"{r.name:34} trades {row['trades']:5}  win {row.get('win_rate')}%  total Rs{row.get('total_pnl', 0):>12,.0f}"
              f"  PF {row.get('profit_factor')}  halves {row.get('pnl_oct_apr')}/{row.get('pnl_apr_oct')}"
              f"  CE {row.get('calls_pnl')} PE {row.get('puts_pnl')}  DD {row.get('max_drawdown')}", flush=True)
    out = pd.DataFrame(rows)
    name = "hv_options_backtest_live_results.csv" if rules is LIVE_RULES else "hv_options_backtest_results.csv"
    out.to_csv(os.path.join(os.path.dirname(os.path.abspath(__file__)), name), index=False)
    return out, all_tr


if __name__ == "__main__":
    main(LIVE_RULES if "--live" in sys.argv else None)
    sys.exit(0)

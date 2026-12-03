"""
Do TradePilot's entry filters help? A year (Oct 2025 - Oct 2026) of the live PDH-call / PDL-put
strategy with each filter switched on and off, one at a time from today's live settings.

Live rules modelled (TradePilot config, 3 Dec 2026):
  - first cross of the previous-day high (call) or low (put) seen while running; one per stock per day,
    whichever level breaks first; a stock that opens beyond the level must come back and cross again
  - a break inside the first 5-min bar is held to 09:20 and dropped if price is back inside ("faded")
  - volume: day's volume in completed 5-min bars vs the average of the last 10 sessions by that time
    (calls >= 1.75x, puts >= 2x)
  - calls only while NIFTY is above its day open (last completed bar); puts: no NIFTY rule
  - ATM option, monthly expiry, premium >= Rs 10, Rs 50,000 per trade
  - exits: SL 10%, target 20%, trailing stop 10% below the high once +10%, square-off 15:15 (intraday)

Premiums are modelled with Black-Scholes (puts by put-call parity) as in pdh_options_backtest.py.
Usage:  venv/bin/python filter_backtest.py
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, replace
from datetime import time

import numpy as np
import pandas as pd

from pdh_options_backtest import CACHE, CAPITAL, CHARGES, RANGE, Trade, cost_side, load, pick_expiry, strike_step, summarise, symbols, years_to
from hv_options_backtest import option_price


@dataclass(frozen=True)
class F:
    name: str
    call_rvol: float = 1.75
    put_rvol: float = 2.0
    call_nifty: bool = True       # calls only while NIFTY is above its open
    put_nifty: bool = False       # puts only while NIFTY is below its open
    open_check: bool = True       # drop a first-bar break that is back inside the level by 09:20
    min_premium: float = 10.0
    calls: bool = True            # take PDH calls at all
    call_after: time = time(9, 15)  # earliest call entry


def simulate(sym, m5, d1, nifty_side, f: F):
    out = []
    ts = m5["timestamp"].to_numpy()
    o, h, l, c = (m5[k].to_numpy(float) for k in ("open", "high", "low", "close"))
    days, tods = m5["day"].to_numpy(), m5["tod"].to_numpy()
    cum = m5.groupby("day")["volume"].cumsum()
    cum_avg = cum.groupby(m5["tod"]).transform(lambda s: s.shift(1).rolling(10, min_periods=5).mean()).to_numpy(float)
    cum = cum.to_numpy(float)
    d1 = d1.copy()
    d1["prev_low"] = d1["low"].shift(1)
    day_start = np.flatnonzero(np.r_[True, days[1:] != days[:-1]])
    day_end = np.r_[day_start[1:], len(m5)]
    for s0, e0 in zip(day_start, day_end):
        day = days[s0]
        if day not in d1.index:
            continue
        pdh, pdl, vol = d1.at[day, "prev_high"], d1.at[day, "prev_low"], d1.at[day, "vol"]
        if not (pdh > 0 and pdl > 0 and vol > 0):
            continue
        vol = max(0.15, vol * 1.1)
        arm_h, arm_l, hit = o[s0] <= pdh, o[s0] >= pdl, None
        for i in range(s0, e0):
            if tods[i] > time(15, 0):
                break
            if arm_h and h[i] > pdh:
                hit = ("CE", i, max(pdh, o[i])); break
            if arm_l and l[i] < pdl:
                hit = ("PE", i, min(pdl, o[i])); break
            arm_h |= l[i] <= pdh
            arm_l |= h[i] >= pdl
        if hit is None:
            continue
        kind, i, spot = hit
        if i == s0:                               # held until the first bar closes (09:20)
            back_inside = c[i] <= pdh if kind == "CE" else c[i] >= pdl
            if f.open_check and back_inside:
                continue
            spot, pb, start = c[i], i, i + 1      # bought at 09:20 on the first bar's volume
        else:
            pb, start = i - 1, i
        if kind == "CE" and (not f.calls or tods[pb if i == s0 else i] < f.call_after):
            continue
        need = f.call_rvol if kind == "CE" else f.put_rvol
        if need and not (cum_avg[pb] > 0 and cum[pb] >= need * cum_avg[pb]):
            continue
        if kind == "CE" and f.call_nifty and nifty_side.get(pd.Timestamp(ts[pb]), 0) <= 0:
            continue
        if kind == "PE" and f.put_nifty and nifty_side.get(pd.Timestamp(ts[pb]), 0) >= 0:
            continue
        t0 = pd.Timestamp(ts[pb if i == s0 else i]) + (pd.Timedelta(minutes=5) if i == s0 else pd.Timedelta(0))
        expiry = pick_expiry(day, 0)
        k = round(spot / strike_step(spot)) * strike_step(spot)
        prem0 = float(option_price(kind, spot, k, years_to(expiry, t0), vol))
        if prem0 < f.min_premium:
            continue
        buy = prem0 * (1 + cost_side(prem0))
        sl_p, tgt_p, peak, trailing = prem0 * 0.9, prem0 * 1.2, prem0, False
        exit_prem = reason = None
        j = start
        while j < e0:
            yrs = years_to(expiry, pd.Timestamp(ts[j]))
            lo_s, hi_s = (c[j], c[j]) if j == i and i != s0 else (l[j], h[j])
            pa, pb_ = (float(x) for x in option_price(kind, [lo_s, hi_s], k, yrs, vol))
            p_lo, p_hi = min(pa, pb_), max(pa, pb_)
            p_open = float(option_price(kind, o[j], k, yrs, vol)) if j != i else None
            if p_lo <= sl_p:
                exit_prem, reason = (min(sl_p, p_open) if p_open is not None else sl_p), ("TRAIL" if trailing else "SL")
            elif p_hi >= tgt_p:
                exit_prem, reason = (max(tgt_p, p_open) if p_open is not None else tgt_p), "TARGET"
            else:
                peak = max(peak, p_hi)
                if peak >= prem0 * 1.1 and peak * 0.9 > sl_p:
                    sl_p, trailing = peak * 0.9, True
                if tods[j] >= time(15, 10):
                    exit_prem, reason = float(option_price(kind, c[j], k, yrs, vol)), "EOD"
            if exit_prem is not None:
                break
            j += 1
        if exit_prem is None:
            j = e0 - 1
            exit_prem, reason = float(option_price(kind, c[j], k, years_to(expiry, pd.Timestamp(ts[j])), vol)), "EOD"
        pnl = CAPITAL * (exit_prem * (1 - cost_side(exit_prem)) / buy - 1.0) - CHARGES
        out.append(Trade(f"{sym} {kind}", t0, pd.Timestamp(ts[j]), prem0, exit_prem, reason, pnl))
    return out


LIVE = F("LIVE now")
VARIANTS = [
    LIVE,
    # calls
    replace(LIVE, name="calls: no NIFTY rule", call_nifty=False),
    replace(LIVE, name="calls: volume off", call_rvol=0),
    replace(LIVE, name="calls: volume 1.5x", call_rvol=1.5),
    replace(LIVE, name="calls: volume 2x", call_rvol=2.0),
    replace(LIVE, name="calls: volume 3x", call_rvol=3.0),
    replace(LIVE, name="calls: no NIFTY, volume off", call_nifty=False, call_rvol=0),
    # puts
    replace(LIVE, name="puts: volume off", put_rvol=0),
    replace(LIVE, name="puts: volume 1x", put_rvol=1.0),
    replace(LIVE, name="puts: volume 1.5x", put_rvol=1.5),
    replace(LIVE, name="puts: volume 2.5x", put_rvol=2.5),
    replace(LIVE, name="puts: volume 3x", put_rvol=3.0),
    replace(LIVE, name="puts: + NIFTY below open", put_nifty=True),
    replace(LIVE, name="puts: volume off + NIFTY below", put_rvol=0, put_nifty=True),
    replace(LIVE, name="puts: 1.5x + NIFTY below", put_rvol=1.5, put_nifty=True),
    # both
    replace(LIVE, name="no 09:20 faded check", open_check=False),
    replace(LIVE, name="min premium off", min_premium=0),
]


CALLS_OFF = [
    LIVE,
    replace(LIVE, name="PDH calls off (puts only)", calls=False),
    replace(LIVE, name="calls from 10:00", call_after=time(10, 0)),
    replace(LIVE, name="calls from 10:30", call_after=time(10, 30)),
    replace(LIVE, name="calls 3x, from 10:00", call_rvol=3.0, call_after=time(10, 0)),
]


def main(variants=None):
    data = {s: d for s in symbols() if (d := load(s)) is not None}
    nf = pd.read_csv(os.path.join(CACHE, f"NIFTY_5minute_{RANGE}.csv"))
    nf["timestamp"] = pd.to_datetime(nf["timestamp"])
    nf["day_open"] = nf.groupby(nf["timestamp"].dt.date)["open"].transform("first")
    nifty_side = dict(zip(nf["timestamp"], np.sign(nf["close"] - nf["day_open"]).astype(int)))
    print(f"{len(data)} stocks loaded", flush=True)
    rows = []
    for f in variants or VARIANTS:
        tr = [t for s, (m5, d1) in data.items() for t in simulate(s, m5, d1, nifty_side, f)]
        row = summarise(f.name, tr)
        for side in ("CE", "PE"):
            st = [t.pnl for t in tr if t.sym.endswith(side)]
            row[f"{side}_trades"], row[f"{side}_pnl"] = len(st), round(sum(st))
            row[f"{side}_win"] = round(100 * sum(p > 0 for p in st) / len(st), 1) if st else None
        rows.append(row)
        print(f"{f.name:32} trades {row['trades']:5} win {row.get('win_rate')}% total Rs{row.get('total_pnl', 0):>11,.0f} "
              f"PF {row.get('profit_factor')} DD {row.get('max_drawdown')} halves {row.get('pnl_oct_apr')}/{row.get('pnl_apr_oct')} "
              f"months {row.get('months_up')} | CE {row['CE_trades']} {row['CE_pnl']:,} ({row['CE_win']}%) "
              f"PE {row['PE_trades']} {row['PE_pnl']:,} ({row['PE_win']}%)", flush=True)
    name = "filter_backtest_calls_off.csv" if variants is CALLS_OFF else "filter_backtest_results.csv"
    pd.DataFrame(rows).to_csv(os.path.join(os.path.dirname(os.path.abspath(__file__)), name), index=False)


if __name__ == "__main__":
    sys.exit(main(CALLS_OFF if "--calls-off" in sys.argv else None))

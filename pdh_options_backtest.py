"""
PDH-breakout ATM call backtest for TradePilot's live strategy, and the rule changes
proposed on 18 Nov 2026.

Data: cached Upstox 5-minute + daily candles (candle_cache/, Oct 2025 - Oct 2026) for the
F&O stocks there. Expired option prices aren't available from Upstox, so each trade's
option premium is MODELLED with Black-Scholes from the stock's price:
  - volatility = 20-day realised vol of the stock x 1.1 (IVs usually sit above realised), floor 15%
  - strike = nearest strike to the spot at entry (strike step ~1% of price)
  - expiry = last Tuesday of the month (NSE monthly stock options)
  - costs: per side max(0.5%, one 0.05 tick) of premium as spread/slippage, plus Rs 110 per trade
  - Rs 50,000 per trade (lot rounding ignored); stop and target both inside one 5-min bar -> stop first
  - filters only use data known at the moment of entry (completed bars). The first version (18 Nov 2026)
    used the entry bar's own volume, which looks ahead and made results look far better than they are.

Usage:
  venv/bin/python pdh_options_backtest.py            # all variants, writes pdh_options_backtest_results.csv
"""

from __future__ import annotations

import glob
import math
import os
import sys
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta

import numpy as np
import pandas as pd

CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "candle_cache")
RANGE = "2025-10-13_2026-10-13"
CAPITAL = 50_000.0
CHARGES = 110.0
RATE = 0.065
SKIP = {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "INDIAVIX", "NIFTYNXT50"}


# ----------------------------------------------------------------------------- option model
def _ncdf(x):
    """Standard normal CDF (Abramowitz-Stegun 7.1.26, |err| < 1.5e-7), vectorised."""
    x = np.asarray(x, dtype=float)
    z = np.abs(x) / math.sqrt(2.0)
    t = 1.0 / (1.0 + 0.3275911 * z)
    y = 1.0 - (((((1.061405429 * t - 1.453152027) * t) + 1.421413741) * t - 0.284496736) * t + 0.254829592) * t * np.exp(-z * z)
    return 0.5 * (1.0 + np.sign(x) * y)


def call_price(spot, strike, years, vol):
    spot = np.asarray(spot, dtype=float)
    years = np.maximum(np.asarray(years, dtype=float), 1e-5)
    sq = vol * np.sqrt(years)
    d1 = (np.log(spot / strike) + (RATE + 0.5 * vol * vol) * years) / sq
    d2 = d1 - sq
    return np.maximum(spot * _ncdf(d1) - strike * np.exp(-RATE * years) * _ncdf(d2), 0.05)


def strike_step(price: float) -> float:
    for s in (1, 2.5, 5, 10, 20, 50, 100, 250, 500):
        if s >= price * 0.008:
            return s
    return 500


def last_tuesday(y: int, m: int) -> date:
    nxt = date(y + (m == 12), m % 12 + 1, 1)
    d = nxt - timedelta(days=1)
    while d.weekday() != 1:
        d -= timedelta(days=1)
    return d


def pick_expiry(today: date, min_days: int) -> date:
    """Nearest monthly expiry on/after today with at least min_days to go."""
    y, m = today.year, today.month
    for _ in range(3):
        e = last_tuesday(y, m)
        if e >= today and (e - today).days >= min_days:
            return e
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return e


def years_to(expiry: date, ts: pd.Timestamp) -> float:
    exp_dt = pd.Timestamp(datetime.combine(expiry, time(15, 30)), tz=ts.tz)
    return max((exp_dt - ts).total_seconds(), 60.0) / (365.0 * 86400.0)


def cost_side(premium: float) -> float:
    return max(0.005, 0.05 / premium)


# ----------------------------------------------------------------------------- data
def load(sym: str):
    f5 = os.path.join(CACHE, f"{sym}_5minute_{RANGE}.csv")
    fd = glob.glob(os.path.join(CACHE, f"{sym}_1day_*.csv"))
    if not os.path.exists(f5) or not fd:
        return None
    m5 = pd.read_csv(f5)
    m5["timestamp"] = pd.to_datetime(m5["timestamp"])
    m5 = m5.sort_values("timestamp").reset_index(drop=True)
    m5["day"] = m5["timestamp"].dt.date
    m5["tod"] = m5["timestamp"].dt.time
    d1 = pd.read_csv(sorted(fd)[-1])
    d1["timestamp"] = pd.to_datetime(d1["timestamp"])
    d1["day"] = d1["timestamp"].dt.date
    d1 = d1.sort_values("day").drop_duplicates("day").reset_index(drop=True)
    d1["prev_high"] = d1["high"].shift(1)
    lr = np.log(d1["close"] / d1["close"].shift(1))
    d1["vol"] = (lr.rolling(20).std() * math.sqrt(252)).shift(1)   # known before the day opens
    return m5, d1.set_index("day")


def symbols():
    out = []
    for f in glob.glob(os.path.join(CACHE, f"*_5minute_{RANGE}.csv")):
        s = os.path.basename(f).split("_5minute_")[0]
        if s not in SKIP:
            out.append(s)
    return sorted(out)


# ----------------------------------------------------------------------------- rules
@dataclass(frozen=True)
class Rules:
    name: str
    entry: str = "tick"          # "tick": first cross of PDH (live today); "close5": 5-min close > PDH*(1+buf)
    buffer_pct: float = 0.1      # for close5
    min_premium: float = 0.0     # skip options cheaper than this
    min_dte: int = 0             # use next month if fewer days to expiry
    volume_x: float = 0.0        # volume filter threshold (see volume_mode)
    volume_mode: str = "rvol"    # "bar": the entry bar's own volume (LOOKS AHEAD: includes volume after entry)
                                 # "rvol": day's volume so far (completed bars) vs avg at same time, last 10 days
                                 # "prev_bar": last completed bar's volume vs avg same-time bar, last 10 days
    nifty_up: bool = False       # NIFTY above its day open at entry
    nifty_strict: bool = True    # use NIFTY's last completed bar (False looks ahead)
    exit: str = "premium"        # "premium": SL/TGT on option premium; "spot": stop when stock < PDH*(1-spot_stop)
    sl_pct: float = 10.0
    tgt_pct: float = 20.0
    spot_stop_pct: float = 0.2
    trail_pct: float = 0.0       # premium exits: trailing stop this % below the highest premium (0 = off)
    trail_start_pct: float = 0.0 # ... once the premium is up this %
    max_entries: int = 1         # buys per stock per day; >1 = re-buy after a stop-loss exit on a fresh break


@dataclass
class Trade:
    sym: str
    entry_ts: pd.Timestamp
    exit_ts: pd.Timestamp
    entry_prem: float
    exit_prem: float
    reason: str
    pnl: float


def simulate(sym, m5, d1, nifty_open_ok, r: Rules):
    trades = []
    ts = m5["timestamp"].to_numpy()
    o, h, l, c, v = (m5[k].to_numpy(float) for k in ("open", "high", "low", "close", "volume"))
    days = m5["day"].to_numpy()
    tods = m5["tod"].to_numpy()
    # average volume by time of day over the previous 10 sessions
    if r.volume_x:
        vol_avg = (m5.groupby("tod")["volume"].transform(lambda s: s.shift(1).rolling(10, min_periods=5).mean())).to_numpy(float)
        cum = m5.groupby("day")["volume"].cumsum()
        cum_avg = (cum.groupby(m5["tod"]).transform(lambda s: s.shift(1).rolling(10, min_periods=5).mean())).to_numpy(float)
        cum = cum.to_numpy(float)
    day_start = np.flatnonzero(np.r_[True, days[1:] != days[:-1]])
    day_end = np.r_[day_start[1:], len(m5)]
    for s0, e0 in zip(day_start, day_end):
        day = days[s0]
        if day not in d1.index:
            continue
        pdh, vol = d1.at[day, "prev_high"], d1.at[day, "vol"]
        if not (pdh > 0) or not (vol > 0):
            continue
        vol = max(0.15, vol * 1.1)
        # first break of the day, then (optionally) re-entries after a stop-loss exit the same day
        scan_from, below0, n_entries = s0, o[s0] <= pdh, 0
        while True:
            entry_i, spot = None, None
            if r.entry == "tick":
                below = below0
                for i in range(scan_from, e0):
                    if tods[i] > time(15, 0):
                        break
                    if below and h[i] > pdh:
                        entry_i, spot = i, max(pdh, o[i])
                        break
                    if l[i] <= pdh:
                        below = True
            else:
                thr = pdh * (1 + r.buffer_pct / 100.0)
                prev_close = o[s0] if scan_from == s0 else c[scan_from - 1]
                for i in range(scan_from, e0):
                    if tods[i] > time(14, 55):
                        break
                    if prev_close <= thr < c[i]:
                        entry_i, spot = i, c[i]
                        break
                    prev_close = c[i]
            if entry_i is None:
                break
            if r.volume_x:
                if r.volume_mode == "bar":
                    ok = vol_avg[entry_i] > 0 and v[entry_i] >= r.volume_x * vol_avg[entry_i]
                else:
                    pb = entry_i - 1 if r.entry == "tick" else entry_i   # last bar fully known at entry
                    if pb < s0:
                        ok = False      # first bar of the day: nothing completed yet
                    elif r.volume_mode == "rvol":
                        ok = cum_avg[pb] > 0 and cum[pb] >= r.volume_x * cum_avg[pb]
                    else:
                        ok = vol_avg[pb] > 0 and v[pb] >= r.volume_x * vol_avg[pb]
                if not ok:
                    break
            if r.nifty_up:
                ref = entry_i - 1 if (r.nifty_strict and r.entry == "tick") else entry_i
                if ref < s0 or not nifty_open_ok.get(pd.Timestamp(ts[ref]), False):
                    break
            t0 = pd.Timestamp(ts[entry_i])
            expiry = pick_expiry(day, r.min_dte)
            k = round(spot / strike_step(spot)) * strike_step(spot)
            prem0 = float(call_price(spot, k, years_to(expiry, t0), vol))
            if prem0 < r.min_premium:
                break
            buy = prem0 * (1 + cost_side(prem0))
            sl_p, tgt_p = prem0 * (1 - r.sl_pct / 100.0), prem0 * (1 + r.tgt_pct / 100.0)
            spot_stop = pdh * (1 - r.spot_stop_pct / 100.0)
            peak, trailing = prem0, False

            # walk forward: entry bar close (tick entries) then following bars, until exit or expiry 15:15
            exit_prem, reason, exit_ts = None, None, None
            start = entry_i if r.entry == "tick" else entry_i + 1
            j = start
            while j < len(m5):
                tj = pd.Timestamp(ts[j])
                if days[j] > expiry:
                    break
                yrs = years_to(expiry, tj)
                last_bar = days[j] == expiry and tods[j] >= time(15, 10)
                if j == entry_i:     # only the close is known to come after the tick entry
                    lo_s = hi_s = c[j]
                else:
                    lo_s, hi_s = l[j], h[j]
                p_lo, p_hi = (float(x) for x in call_price([lo_s, hi_s], k, yrs, vol))
                if r.exit == "spot":
                    if lo_s <= spot_stop:
                        s_exit = min(o[j], spot_stop) if j != entry_i else lo_s
                        exit_prem, reason = float(call_price(s_exit, k, yrs, vol)), "SPOT_STOP"
                    elif p_hi >= tgt_p:
                        p_open = float(call_price(o[j], k, yrs, vol)) if j != entry_i else tgt_p
                        exit_prem, reason = max(tgt_p, p_open), "TARGET"
                else:
                    if p_lo <= sl_p:
                        p_open = float(call_price(o[j], k, yrs, vol)) if j != entry_i else sl_p
                        exit_prem, reason = min(sl_p, p_open), ("TRAIL_STOP" if trailing else "STOP_LOSS")
                    elif p_hi >= tgt_p:
                        p_open = float(call_price(o[j], k, yrs, vol)) if j != entry_i else tgt_p
                        exit_prem, reason = max(tgt_p, p_open), "TARGET"
                    elif r.trail_pct > 0:
                        # raise the stop from this bar's high; it applies from the next bar
                        peak = max(peak, p_hi)
                        if peak >= prem0 * (1 + r.trail_start_pct / 100.0):
                            new_sl = peak * (1 - r.trail_pct / 100.0)
                            if new_sl > sl_p:
                                sl_p, trailing = new_sl, True
                if exit_prem is None and last_bar:
                    exit_prem, reason = float(call_price(c[j], k, yrs, vol)), "EXPIRY"
                if exit_prem is not None:
                    exit_ts = tj
                    break
                j += 1
            if exit_prem is None:      # data ended (or expiry day missing): mark at last price seen
                jj = min(j, len(m5) - 1)
                exit_ts = pd.Timestamp(ts[jj])
                exit_prem = float(call_price(c[jj], k, years_to(expiry, exit_ts), vol))
                reason = "OPEN_AT_END"
            sell = exit_prem * (1 - cost_side(exit_prem))
            pnl = CAPITAL * (sell / buy - 1.0) - CHARGES
            trades.append(Trade(sym, t0, exit_ts, prem0, exit_prem, reason, pnl))
            n_entries += 1
            if (n_entries < r.max_entries and reason in ("STOP_LOSS", "TRAIL_STOP", "SPOT_STOP")
                    and j < len(m5) and days[j] == day and tods[j] <= time(15, 0)):
                scan_from, below0 = j + 1, l[j] <= pdh     # needs a fresh break: back at/below PDH, then above
                continue
            break
    return trades


def summarise(name: str, tr: list[Trade]) -> dict:
    if not tr:
        return {"variant": name, "trades": 0}
    pnl = np.array([t.pnl for t in tr])
    wins, losses = pnl[pnl > 0], pnl[pnl < 0]
    df = pd.DataFrame({"d": [t.exit_ts.date() for t in tr], "p": pnl}).groupby("d")["p"].sum().sort_index()
    eq = df.cumsum()
    dd = float((eq - eq.cummax()).min())
    mid = date(2026, 4, 13)
    first = pnl[[t.entry_ts.date() < mid for t in tr]]
    second = pnl[[t.entry_ts.date() >= mid for t in tr]]
    months = pd.Series(pnl, index=[t.exit_ts.strftime("%Y-%m") for t in tr]).groupby(level=0).sum()
    hold = np.array([(t.exit_ts - t.entry_ts).total_seconds() / 60 for t in tr])
    return {
        "variant": name,
        "trades": len(tr),
        "per_day": round(len(tr) / max(1, len({t.entry_ts.date() for t in tr} | set())) , 1),
        "win_rate": round(100 * len(wins) / len(tr), 1),
        "avg_pnl": round(pnl.mean(), 0),
        "total_pnl": round(pnl.sum(), 0),
        "profit_factor": round(wins.sum() / -losses.sum(), 2) if len(losses) else None,
        "max_drawdown": round(dd, 0),
        "pnl_oct_apr": round(first.sum(), 0),
        "pnl_apr_oct": round(second.sum(), 0),
        "months_up": f"{int((months > 0).sum())}/{len(months)}",
        "median_hold_min": round(float(np.median(hold)), 0),
        "stopped_in_15m": round(100 * float(np.mean([(t.reason in ("STOP_LOSS", "SPOT_STOP")) and
                                                    (t.exit_ts - t.entry_ts) <= pd.Timedelta(minutes=15) for t in tr])), 1),
    }


BASE = Rules("0. Live today: tick cross, SL10/TGT20")
VARIANTS = [
    BASE,
    replace(BASE, name="1. + min premium Rs10", min_premium=10),
    replace(BASE, name="2. + next month if <7 days", min_dte=7),
    replace(BASE, name="3. SL20 / TGT40", sl_pct=20, tgt_pct=40),
    replace(BASE, name="4. SL25 / TGT50", sl_pct=25, tgt_pct=50),
    replace(BASE, name="5. stop: stock < PDH-0.2%, TGT20", exit="spot", tgt_pct=20),
    replace(BASE, name="6. stop: stock < PDH-0.2%, TGT40", exit="spot", tgt_pct=40),
    replace(BASE, name="7. confirm: 5m close > PDH+0.1%", entry="close5"),
    replace(BASE, name="8. + volume >= 1.5x", volume_x=1.5),
    replace(BASE, name="9. + NIFTY above open", nifty_up=True),
]
COMBOS = [
    Rules("A. filters (prem10, next month, vol, NIFTY)", min_premium=10, min_dte=7, volume_x=1.5, nifty_up=True),
    Rules("B. A + confirm close", entry="close5", min_premium=10, min_dte=7, volume_x=1.5, nifty_up=True),
    Rules("C. A + SL20/TGT40", min_premium=10, min_dte=7, volume_x=1.5, nifty_up=True, sl_pct=20, tgt_pct=40),
    Rules("D. B + SL20/TGT40", entry="close5", min_premium=10, min_dte=7, volume_x=1.5, nifty_up=True, sl_pct=20, tgt_pct=40),
    Rules("E. A + spot stop, TGT40", min_premium=10, min_dte=7, volume_x=1.5, nifty_up=True, exit="spot", tgt_pct=40),
    Rules("F. B + spot stop, TGT40", entry="close5", min_premium=10, min_dte=7, volume_x=1.5, nifty_up=True, exit="spot", tgt_pct=40),
    Rules("LIVE from 18 Nov: rvol2, prem10, NIFTY up, spot stop, TGT40", volume_x=2.0, min_premium=10, nifty_up=True,
          exit="spot", spot_stop_pct=0.2, tgt_pct=40),
    Rules("LIVE from 18 Nov PM: filters + SL20/TGT20 + trail 10% after +10%", volume_x=2.0, min_premium=10,
          nifty_up=True, sl_pct=20, tgt_pct=20, trail_pct=10, trail_start_pct=10),
    Rules("LIVE from 18 Nov eve: filters + SL10/TGT20 + trail10/+10 + re-entry after SL (max 3)", volume_x=2.0,
          min_premium=10, nifty_up=True, sl_pct=10, tgt_pct=20, trail_pct=10, trail_start_pct=10, max_entries=3),
]


def main():
    syms = symbols()
    print(f"Loading {len(syms)} stocks from {CACHE} ...", flush=True)
    data = {}
    for s in syms:
        d = load(s)
        if d is not None:
            data[s] = d
    nf = pd.read_csv(os.path.join(CACHE, f"NIFTY_5minute_{RANGE}.csv"))
    nf["timestamp"] = pd.to_datetime(nf["timestamp"])
    nf["day"] = nf["timestamp"].dt.date
    nf["day_open"] = nf.groupby("day")["open"].transform("first")
    nifty_ok = dict(zip(nf["timestamp"], nf["close"] > nf["day_open"]))
    print(f"{len(data)} stocks loaded", flush=True)

    rows, all_trades = [], {}
    for r in VARIANTS + COMBOS:
        tr = []
        for s, (m5, d1) in data.items():
            tr.extend(simulate(s, m5, d1, nifty_ok, r))
        all_trades[r.name] = tr
        row = summarise(r.name, tr)
        days_traded = len({t.entry_ts.date() for t in tr}) or 1
        row["per_day"] = round(len(tr) / days_traded, 1)
        rows.append(row)
        print(f"{r.name:46} trades {row['trades']:5}  win {row.get('win_rate')}%  total Rs{row.get('total_pnl'):,.0f}  PF {row.get('profit_factor')}", flush=True)

    out = pd.DataFrame(rows)
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pdh_options_backtest_results.csv")
    out.to_csv(path, index=False)
    live = COMBOS[-1].name
    pd.DataFrame([t.__dict__ for t in all_trades[live]]).to_csv(path.replace("_results.csv", "_live_rules_trades.csv"), index=False)
    pd.DataFrame([t.__dict__ for t in all_trades[BASE.name]]).to_csv(path.replace("_results.csv", "_baseline_trades.csv"), index=False)
    pd.set_option("display.width", 250)
    pd.set_option("display.max_columns", 20)
    print(out.to_string(index=False))
    print(f"\nSaved {path}")


if __name__ == "__main__":
    sys.exit(main())

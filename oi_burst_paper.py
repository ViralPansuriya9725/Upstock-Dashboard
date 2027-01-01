#!/usr/bin/env python3
"""Paper trades the "Future OI Burst" daily plan. PAPER ONLY: this file cannot place orders.

    python3 oi_burst_paper.py            run the day: scan, alert, paper trade, log (until 15:00)
    python3 oi_burst_paper.py --once     one scan now, print the table, open nothing
    python3 oi_burst_paper.py --report   totals from the trade log

Data: NSE open interest (futures + options) and public Upstox candles. No login is used.

Entry, on finished 5-minute candles, 9:45-12:00 and 13:30-14:30 (shorts are the mirror image):
  OI up 5%+, stock green and up on the day, close above VWAP, the first 15-minute high,
  yesterday's high and the daily 20 EMA; a breakout of the 15-minute high on above-average
  volume; a pullback to that level or VWAP that holds; then a close above the previous candle's high.
Skipped: under 5,000 contracts open yesterday, day's move above 1x ATR, NIFTY 0.7%+ the other way, F&O ban, under one lot,
  or the 20-day high/low closer than 2x the stop distance.
Exit: stop under the pullback; stop to entry at 1R; at 2R book half (all, if one lot) and trail the
  rest under the last three 5-minute lows; stop tightened at 11:30 if OI has fallen since entry;
  everything closed at 15:00. If a minute touches both stop and target, the stop is assumed.
Prices and P&L use the stock's price times the futures lot size, less an estimated cost.
"""
import argparse, csv, datetime as dt, fcntl, gzip, http.cookiejar, json, math, time
import urllib.error, urllib.parse, urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
CACHE = HERE / "candle_cache"
STATE = CACHE / "oi_burst_paper_state.json"
LOG = HERE / "oi_burst_paper_trades.csv"
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
UPSTOX = "https://api.upstox.com/v3/historical-candle/"
CONTRACTS = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"
NSE = "https://www.nseindia.com"
BAN = "https://nsearchives.nseindia.com/content/fo/fo_secban.csv"
NIFTY = "NSE_INDEX|Nifty 50"
WINDOWS = (("09:45", "12:00"), ("13:30", "14:30"))
CLOSE_AT, OI_CHECK = "15:00", "11:30"
NIFTY_AGAINST, MARGIN = 0.7, 0.20
FIELDS = ("date symbol side lots qty entry_time entry stop risk_rs oi_pct exit_time exit reason "
          "gross cost net").split()


def now():
    return dt.datetime.now(IST)


# ---------------------------------------------------------------- data

def fetch(url, opener=None, referer=None):
    headers = {"User-Agent": "Mozilla/5.0", "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9"}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    with (opener.open if opener else urllib.request.urlopen)(req, timeout=20) as r:
        return r.read()


def candles(key, path):
    """Oldest first: dicts with t (HH:MM), d (date), o h l c v."""
    time.sleep(0.35)  # stay well under Upstox's limit
    raw = json.loads(fetch(UPSTOX + path.format(key=urllib.parse.quote(key, safe=""))))["data"]["candles"]
    return [dict(d=x[0][:10], t=x[0][11:16], o=x[1], h=x[2], l=x[3], c=x[4], v=x[5]) for x in reversed(raw)]


def daily(key, today):
    start = today - dt.timedelta(days=150)
    return [b for b in candles(key, f"{{key}}/days/1/{today}/{start}") if b["d"] < str(today)]


def intraday(key, minutes, day, today):
    if day == str(today):
        bars = candles(key, f"intraday/{{key}}/minutes/{minutes}")
    else:
        bars = candles(key, f"{{key}}/minutes/{minutes}/{day}/{day}")
    return [b for b in bars if b["d"] == day]


def open_interest(min_prev=5000):
    """{symbol: % change in OI since yesterday}, without thin stocks (few contracts open yesterday)"""
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    page = NSE + "/market-data/oi-spurts"
    fetch(page, opener)
    data = json.loads(fetch(NSE + "/api/live-analysis-oi-spurts-underlyings", opener, page))
    return {r["symbol"]: (r["latestOI"] / r["prevOI"] - 1) * 100 for r in data["data"] if r["prevOI"] >= min_prev}


def contracts():
    """{symbol: (stock key, lot size of the nearest future)}"""
    rows = json.loads(gzip.decompress(fetch(CONTRACTS)))
    futs = [r for r in rows if r.get("segment") == "NSE_FO" and r.get("instrument_type") == "FUT"
            and r.get("underlying_type") == "EQUITY" and r["expiry"] / 1000 > time.time()]
    return {r["underlying_symbol"]: (r["underlying_key"], int(r["lot_size"]))
            for r in sorted(futs, key=lambda r: -r["expiry"])}


def banned():
    lines = fetch(BAN).decode("utf8", "ignore").splitlines()
    return {ln.split(",")[1].strip() for ln in lines[1:] if "," in ln}


# ---------------------------------------------------------------- rules (no network below this line)

def minute_of(t):
    return int(t[:2]) * 60 + int(t[3:])


def finished(bars, at, minutes):
    """Only candles that have fully closed by `at` (HH:MM)."""
    return [b for b in bars if minute_of(b["t"]) + minutes <= minute_of(at)]


def flip(bars):
    """Mirror prices, so that a short can use the long rules."""
    return [dict(b, o=-b["o"], h=-b["l"], l=-b["h"], c=-b["c"]) for b in bars]


def vwaps(bars):
    out, pv, vol = [], 0.0, 0.0
    for b in bars:
        pv += (b["h"] + b["l"] + b["c"]) / 3 * b["v"]
        vol += b["v"]
        out.append(pv / vol if vol else b["c"])
    return out


def ema(values, n):
    e = values[0]
    for v in values[1:]:
        e += (v - e) * 2 / (n + 1)
    return e


def atr(days, n=14):
    tr = [max(b["h"] - b["l"], abs(b["h"] - a["c"]), abs(b["l"] - a["c"])) for a, b in zip(days, days[1:])]
    return sum(tr[-n:]) / len(tr[-n:])


def check(side, bars, days, max_move=1.0, nifty=0.0):
    """Return (setup or None, reason). `bars`: finished 5-minute candles of today; `days`: earlier days."""
    if len(bars) < 6 or bars[0]["t"] != "09:15" or len(days) < 30:
        return None, "not enough candles"
    a = atr(days)
    sign = 1 if side == "LONG" else -1
    if sign < 0:
        bars, days = flip(bars), flip(days)
    last, prev_close = bars[-1], days[-1]["c"]
    vw, orh = vwaps(bars), max(b["h"] for b in bars[:3])
    if not (last["c"] > bars[0]["o"] and last["c"] > prev_close):
        return None, "day's direction"
    if last["c"] <= vw[-1]:
        return None, "wrong side of VWAP"
    if last["c"] <= orh:
        return None, "inside 15-min range"
    if last["c"] <= days[-1]["h"]:
        return None, "inside yesterday's range"
    if last["c"] <= ema([b["c"] for b in days] + [last["c"]], 20):
        return None, "wrong side of daily 20 EMA"
    if sign * nifty <= -NIFTY_AGAINST:
        return None, "NIFTY against"
    if last["c"] - prev_close > max_move * a:
        return None, f"extended {(last['c'] - prev_close) / a:.1f}x ATR"

    broke = None
    for i in range(3, len(bars) - 1):
        recent = [b["v"] for b in bars[max(0, i - 10):i]]
        if bars[i]["c"] > orh >= bars[i - 1]["c"] and bars[i]["v"] > sum(recent) / len(recent):
            broke = i
        elif broke is not None and bars[i]["c"] < min(orh, vw[i]):
            broke = None  # the breakout failed
    if broke is None:
        return None, "waiting: no volume breakout"
    first = max(broke + 1, len(bars) - 6)
    touched = [i for i in range(first, len(bars)) if bars[i]["l"] <= max(orh, vw[i]) + 0.15 * a]
    if not touched:
        return None, "waiting: no pullback"
    if last["c"] <= bars[-2]["h"]:
        return None, "waiting: pullback not turned"
    low = min(b["l"] for b in bars[touched[0]:])
    return dict(side=side, stop=sign * (low - 0.02 * a), barrier=sign * max(b["h"] for b in days[-20:])), "SETUP"


def size(setup, price, lot, capital, risk_pct, margin_used=0.0):
    """Return (position or None, reason) for an entry at `price` now."""
    sign = 1 if setup["side"] == "LONG" else -1
    gap = sign * (price - setup["stop"])
    if gap <= 0:
        return None, "price already through the stop"
    risk = max(gap, 0.002 * price)  # a stop closer than 0.2% is only noise
    room = sign * (setup["barrier"] - price)
    if 0 < room < 2 * risk:
        return None, "20-day high/low too close"
    lots = math.floor(capital * risk_pct / 100 / (risk * lot))
    if lots < 1:
        return None, f"one lot risks Rs {risk * lot:,.0f}"
    lots = min(lots, math.floor((capital - margin_used) / (price * lot * MARGIN)))
    if lots < 1:
        return None, "not enough margin"
    stop = price - sign * risk
    return dict(side=setup["side"], lots=lots, lot=lot, entry=price, stop=stop, first_stop=stop,
                risk=risk, half=False, oi_checked=False), "OK"


def manage(pos, bars, oi_now=None):
    """Walk finished 1-minute candles. Changes `pos`; returns exits as (time, price, lots, reason)."""
    sign = 1 if pos["side"] == "LONG" else -1
    exits = []

    def leave(t, price, lots, reason):
        exits.append((t, price, lots, reason))
        pos["lots"] -= lots

    def trail(i):
        end = (minute_of(bars[i]["t"]) + 1) // 5 * 5  # last finished 5-minute boundary
        seen = [b for b in bars[:i + 1] if end - 15 <= minute_of(b["t"]) < end]
        if seen:
            level = min(b["l"] for b in seen) if sign > 0 else max(b["h"] for b in seen)
            pos["stop"] = max(pos["stop"], level) if sign > 0 else min(pos["stop"], level)

    for i, b in enumerate(bars):
        if b["t"] <= pos["seen"]:
            continue
        pos["seen"] = b["t"]
        worst, best = (b["l"], b["h"]) if sign > 0 else (b["h"], b["l"])
        if b["t"] >= CLOSE_AT:
            leave(b["t"], b["o"], pos["lots"], "15:00 close")
            break
        if sign * (worst - pos["stop"]) <= 0:
            price = min(b["o"], pos["stop"]) if sign > 0 else max(b["o"], pos["stop"])
            moved = sign * (pos["stop"] - pos["first_stop"]) > 0
            leave(b["t"], price, pos["lots"], "moved stop" if moved else "stop")
            break
        gain = sign * (best - pos["entry"]) / pos["risk"]
        if gain >= 2 and not pos["half"]:
            pos["half"] = True
            target = pos["entry"] + sign * 2 * pos["risk"]
            leave(b["t"], target, max(1, pos["lots"] // 2), "2R target")
            if not pos["lots"]:
                break
        if gain >= 1:
            pos["stop"] = max(pos["stop"], pos["entry"]) if sign > 0 else min(pos["stop"], pos["entry"])
        if pos["half"]:
            trail(i)
        if b["t"] >= OI_CHECK and not pos["oi_checked"] and oi_now is not None:
            pos["oi_checked"] = True
            if pos["time"] < OI_CHECK and oi_now < pos["oi"]:
                trail(i)
    return exits


def may_trade(state, capital, max_trades=3, max_loss_pct=1.5):
    """Return why no new trade is allowed today, or None."""
    if state["trades"] >= max_trades:
        return f"{max_trades} trades taken"
    if state["losses_in_row"] >= 2:
        return "2 losses in a row"
    if state["net"] <= -capital * max_loss_pct / 100:
        return "daily loss limit"
    return None


# ---------------------------------------------------------------- running

def fresh(day):
    return dict(date=day, trades=0, losses_in_row=0, net=0.0, open=[], traded=[])


def save(state):
    CACHE.mkdir(exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(STATE)


def alert(title, text, args):
    print(f"[{now():%H:%M:%S}] {title}: {text}", flush=True)
    if not args.no_notify:
        try:
            from notify import send_notification
            send_notification(f"PAPER {title}", text)
        except OSError:
            pass


def write_log(rows):
    new = not LOG.exists()
    with LOG.open("a", newline="") as f:
        w = csv.DictWriter(f, FIELDS)
        if new:
            w.writeheader()
        w.writerows(rows)


def update_positions(state, oi, args):
    today = now().date()
    for pos in list(state["open"]):
        bars = intraday(pos["key"], 1, state["date"], today)
        if state["date"] == str(today):
            bars = finished(bars, f"{now():%H:%M}", 1)
        sign, rows = (1 if pos["side"] == "LONG" else -1), []
        for t, price, lots, reason in manage(pos, bars, oi.get(pos["symbol"])):
            qty = lots * pos["lot"]
            gross = sign * (price - pos["entry"]) * qty
            cost = (price + pos["entry"]) / 2 * qty * args.cost_pct / 100
            pos["net"] += gross - cost
            state["net"] += gross - cost
            rows.append(dict(date=state["date"], symbol=pos["symbol"], side=pos["side"], lots=lots, qty=qty,
                             entry_time=pos["time"], entry=round(pos["entry"], 2), stop=round(pos["first_stop"], 2),
                             risk_rs=round(pos["risk"] * qty), oi_pct=round(pos["oi"], 1), exit_time=t,
                             exit=round(price, 2), reason=reason, gross=round(gross), cost=round(cost),
                             net=round(gross - cost)))
        if not pos["lots"]:
            state["open"].remove(pos)
            state["losses_in_row"] = state["losses_in_row"] + 1 if pos["net"] < 0 else 0
        save(state)  # before the log, so that a crash cannot log one exit twice
        if rows:
            write_log(rows)
        for r in rows:
            alert(f"EXIT {r['symbol']}", f"{r['side']} {r['lots']} lot at {r['exit']} ({r['reason']}), "
                                         f"net Rs {r['net']:,}", args)


class Scanner:
    def __init__(self, args):
        self.args, self.day, self.days = args, str(now().date()), {}
        self.contracts = contracts()
        try:
            self.ban = banned()
        except (OSError, IndexError) as e:
            self.ban = set()
            print(f"WARNING: F&O ban list not loaded ({e}); check it yourself")
        self.nifty_close = daily(NIFTY, now().date())[-1]["c"]

    def scan(self, oi, skip=()):
        """Return rows: symbol, side, oi, price, reason, setup, key, lot."""
        today, rows = now().date(), []
        bars = intraday(NIFTY, 5, self.day, today)
        if not bars:
            raise RuntimeError("no candles today: market closed or not open yet")
        nifty = (bars[-1]["c"] / self.nifty_close - 1) * 100
        names = [s for s, p in sorted(oi.items(), key=lambda x: -x[1])
                 if p >= self.args.min_oi and s in self.contracts and s not in self.ban and s not in skip]
        for s in names[:self.args.max_stocks]:
            key, lot = self.contracts[s]
            try:
                if s not in self.days:
                    self.days[s] = daily(key, today)
                bars = intraday(key, 5, self.day, today)
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    raise
                print(f"{s}: no data ({e})")
                continue
            done = finished(bars, f"{now():%H:%M}", 5)
            if not done or not self.days[s]:
                continue
            side = "LONG" if done[-1]["c"] > self.days[s][-1]["c"] else "SHORT"
            setup, reason = check(side, done, self.days[s], self.args.max_move, nifty)
            rows.append(dict(symbol=s, side=side, oi=oi[s], price=bars[-1]["c"], reason=reason,
                             setup=setup, key=key, lot=lot))
        print(f"\n[{now():%H:%M:%S}] NIFTY {nifty:+.2f}%  |  {len(rows)} stocks with OI up {self.args.min_oi:g}%+")
        for r in rows:
            print(f"  {r['symbol']:<12}{r['side']:<6}OI {r['oi']:+6.1f}%  {r['price']:>10,.2f}  {r['reason']}")
        return rows


def enter(state, rows, args):
    for r in rows:
        why = may_trade(state, args.capital)
        if why:
            return
        if not r["setup"]:
            continue
        used = sum(p["entry"] * p["lots"] * p["lot"] * MARGIN for p in state["open"])
        pos, reason = size(r["setup"], r["price"], r["lot"], args.capital, args.risk_pct, used)
        if not pos:
            print(f"  {r['symbol']}: setup skipped, {reason}")
            continue
        t = f"{now():%H:%M}"
        pos.update(symbol=r["symbol"], key=r["key"], oi=r["oi"], time=t, seen=t, net=0.0)
        state["open"].append(pos)
        state["trades"] += 1
        state["traded"].append(r["symbol"])
        save(state)
        sign = 1 if pos["side"] == "LONG" else -1
        alert(f"{pos['side']} {pos['symbol']}", f"{pos['lots']} lot x {pos['lot']} at {pos['entry']:.2f}, stop "
              f"{pos['stop']:.2f}, 2R {pos['entry'] + sign * 2 * pos['risk']:.2f}, OI {pos['oi']:+.0f}%", args)


def in_window(t):
    return any(a <= t < b for a, b in WINDOWS)


def report():
    if not LOG.exists():
        return print("No paper trades logged yet.")
    trades = {}
    with LOG.open() as f:
        for r in csv.DictReader(f):
            k = (r["date"], r["symbol"], r["entry_time"])
            trades[k] = trades.get(k, 0) + float(r["net"])
    wins, losses = [n for n in trades.values() if n > 0], [n for n in trades.values() if n <= 0]
    print(f"{len(trades)} trades | {len(wins)} wins ({100 * len(wins) / len(trades):.0f}%) | "
          f"net Rs {sum(trades.values()):,.0f}")
    print(f"average win Rs {sum(wins) / max(1, len(wins)):,.0f} | average loss Rs "
          f"{sum(losses) / max(1, len(losses)):,.0f}")


def run(args):
    CACHE.mkdir(exist_ok=True)
    lock = (CACHE / "oi_burst_paper.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit("Already running in another window.")
    today = str(now().date())
    state = json.loads(STATE.read_text()) if STATE.exists() else fresh(today)
    if state["date"] != today:
        if state["open"]:
            print(f"Finishing {len(state['open'])} position(s) left from {state['date']}")
            update_positions(state, {}, args)
            if state["open"]:
                raise SystemExit("Could not close them from the candles; nothing new was started.")
        state = fresh(today)
    if now().weekday() >= 5:
        raise SystemExit("Weekend: the market is closed.")
    print(f"PAPER ONLY | capital Rs {args.capital:,.0f} | risk {args.risk_pct}% a trade | Ctrl+C to stop")
    scanner, oi, last_scan, oi_slot = None, {}, None, None
    while True:
        t = f"{now():%H:%M}"
        try:
            slot = minute_of(t) // 5
            if in_window(t) and slot != last_scan and now().second >= 8 and not may_trade(state, args.capital):
                last_scan = oi_slot = slot
                scanner = scanner or Scanner(args)
                oi = open_interest()
                enter(state, scanner.scan(oi, state["traded"]), args)
                why = may_trade(state, args.capital)
                if why:
                    alert("NO NEW TRADES", why, args)
            if state["open"]:
                if t >= OI_CHECK and slot != oi_slot and any(not p["oi_checked"] for p in state["open"]):
                    oi_slot = slot  # at most one request per 5 minutes
                    oi = open_interest()
                update_positions(state, oi, args)
        except urllib.error.HTTPError as e:
            wait = 60
            if e.code == 429:
                after = e.headers.get("Retry-After") or ""
                wait = int(after) + 2 if after.isdigit() else 62
            print(f"[{t}] {e}; trying again in {wait}s")
            time.sleep(wait)
        except (OSError, ValueError, KeyError, RuntimeError) as e:
            print(f"[{t}] data problem: {e}; trying again in a minute")
            time.sleep(50)
        if not state["open"] and (t >= WINDOWS[-1][1] or may_trade(state, args.capital)):
            break
        time.sleep(20 if state["open"] else 5)
    alert("DAY DONE", f"{state['trades']} trades, net Rs {state['net']:,.0f}", args)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--once", action="store_true", help="one scan, no paper trades")
    p.add_argument("--report", action="store_true", help="totals from the trade log")
    p.add_argument("--capital", type=float, default=1_000_000)
    p.add_argument("--risk-pct", type=float, default=0.5, help="%% of capital risked on a trade")
    p.add_argument("--min-oi", type=float, default=5, help="smallest OI rise, %%")
    p.add_argument("--max-move", type=float, default=1.0, help="skip if the day's move is above this many ATR")
    p.add_argument("--max-stocks", type=int, default=20, help="stocks checked per scan, highest OI first")
    p.add_argument("--cost-pct", type=float, default=0.10, help="round-trip charges and slippage, %% (estimate)")
    p.add_argument("--no-notify", action="store_true")
    args = p.parse_args()
    if args.report:
        report()
    elif args.once:
        Scanner(args).scan(open_interest())
    else:
        try:
            run(args)
        except KeyboardInterrupt:
            print("\nStopped. Open paper positions are saved and continue at the next start.")


if __name__ == "__main__":
    main()

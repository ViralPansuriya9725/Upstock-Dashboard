"""Run: python3 tests/test_oi_burst_paper.py  (no network, made-up prices)"""
import argparse, csv, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import oi_burst_paper as p


def bar(t, o, h, l, c, v=100, d="2027-01-01"):
    return dict(d=d, t=t, o=o, h=h, l=l, c=c, v=v)


# 40 quiet earlier days: close 100, range 98-102 (ATR 4), so yesterday's high is 102
DAYS = [bar("00:00", 100, 102, 98, 100, d=str(i)) for i in range(40)]
GOOD = [bar("09:15", 101, 102.2, 100.8, 102), bar("09:20", 102, 102.3, 101.8, 102.1), bar("09:25", 102.1, 102.4, 102, 102.2),
        bar("09:30", 102.2, 103.2, 102.2, 103.1, 300),   # volume breakout of 102.4
        bar("09:35", 103.1, 103.2, 102.6, 102.7),        # pullback that holds
        bar("09:40", 102.7, 103.5, 102.7, 103.4)]        # turns up
why = lambda bars, side="LONG", **k: p.check(side, bars, DAYS, **k)[1]
last = lambda **k: GOOD[:-1] + [dict(GOOD[-1], **k)]

setup, reason = p.check("LONG", GOOD, DAYS)
assert reason == "SETUP" and abs(setup["stop"] - (102.6 - 0.08)) < 1e-9 and setup["barrier"] == 102
# a short is the exact mirror image
mirror = lambda bars: [dict(b, o=200 - b["o"], h=200 - b["l"], l=200 - b["h"], c=200 - b["c"]) for b in bars]
short, reason = p.check("SHORT", mirror(GOOD), mirror(DAYS))
assert reason == "SETUP" and abs(short["stop"] - (200 - setup["stop"])) < 1e-9 and short["barrier"] == 98
assert p.check("LONG", mirror(GOOD), mirror(DAYS))[0] is None

assert why(last(c=102.3)) == "wrong side of VWAP"
assert why([dict(GOOD[0], h=104)] + GOOD[1:]) == "inside 15-min range"
assert why(last(c=103.1)) == "waiting: pullback not turned"
assert why(last(c=100.5)) == "day's direction"
assert why(GOOD, nifty=-0.8) == "NIFTY against" and why(GOOD, nifty=0.8) == "SETUP"
assert why(GOOD, max_move=0.5).startswith("extended")
assert why([dict(b, v=100) if b["t"] != "09:30" else dict(b, v=50) for b in GOOD]) == "waiting: no volume breakout"
assert why(GOOD[:3]) == "not enough candles"
high = GOOD[:4] + [bar("09:35", 103.5, 103.7, 103.5, 103.6), bar("09:40", 103.6, 104, 103.55, 103.9)]
assert why(high) == "waiting: no pullback"
failed = GOOD[:4] + [bar("09:35", 103, 103, 101, 101.2), bar("09:40", 101.2, 103.5, 101.2, 103.4, 50)]
assert why(failed) == "waiting: no volume breakout"      # closed back inside, so the breakout is void

# an unfinished candle is never used
assert [b["t"] for b in p.finished(GOOD, "09:39", 5)][-1] == "09:30"
assert [b["t"] for b in p.finished(GOOD, "09:40", 5)][-1] == "09:35"

# size: risk 1 a share, lot 100, Rs 5,000 at risk
S = dict(side="LONG", stop=99, barrier=90)
pos, _ = p.size(S, 100, 1000, 1_000_000, 0.5)
assert pos["lots"] == 5
assert p.size(S, 100, 6000, 1_000_000, 0.5)[1] == "one lot risks Rs 6,000"
assert p.size(dict(S, barrier=101.5), 100, 1000, 1_000_000, 0.5)[1].startswith("20-day")
assert p.size(dict(S, barrier=102.5), 100, 1000, 1_000_000, 0.5)[0]
assert p.size(S, 98.5, 1000, 1_000_000, 0.5)[1].startswith("price already")
assert p.size(S, 100, 1000, 1_000_000, 0.5, margin_used=990_000)[1] == "not enough margin"
assert p.size(dict(S, stop=99.99), 100, 1000, 1_000_000, 0.5)[0]["risk"] == 0.2      # minimum stop distance


def trade(rows, side="LONG", lots=4, oi=None, t="10:00"):
    s = 1 if side == "LONG" else -1
    q = dict(side=side, lots=lots, lot=1, entry=100, stop=100 - s, first_stop=100 - s, risk=1, half=False,
             oi_checked=False, seen=t, time=t, oi=10)
    return p.manage(q, rows, oi), q


flat = lambda t: bar(t, 100, 100.2, 99.8, 100)
assert trade([bar("10:00", 100, 100, 90, 95), flat("10:01")])[0] == []                   # entry minute not reused
assert trade([bar("10:01", 100, 100, 98.5, 99)])[0] == [("10:01", 99, 4, "stop")]
assert trade([bar("10:01", 98, 98.5, 97, 98)])[0] == [("10:01", 98, 4, "stop")]          # gap: the worse price
assert trade([bar("10:01", 100, 103, 98.5, 99)])[0][0][3] == "stop"                      # both touched: stop
assert trade([bar("10:01", 100, 101.2, 100, 101), bar("10:02", 101, 101, 99.5, 100)])[0] == [("10:02", 100, 4, "moved stop")]
ex, q = trade([bar("10:01", 100, 102.5, 100, 102.4), bar("10:02", 102.4, 102.4, 99, 99)])
assert ex == [("10:01", 102, 2, "2R target"), ("10:02", 100, 2, "moved stop")] and q["lots"] == 0
assert trade([bar("10:01", 100, 102.5, 100, 102.4)], lots=1)[0] == [("10:01", 102, 1, "2R target")]
assert trade([bar("10:01", 100, 101.5, 100, 101)], side="SHORT")[0] == [("10:01", 101, 4, "stop")]
assert trade([bar("10:01", 100, 100, 97.5, 98)], side="SHORT")[0] == [("10:01", 98, 2, "2R target")]
assert trade([flat("14:59"), bar("15:00", 100.3, 101, 90, 95)])[0] == [("15:00", 100.3, 4, "15:00 close")]
up = [bar(f"10:{m:02d}", 102, 102.2, 101 + m / 100, 102) for m in range(2, 16)]
_, q = trade([bar("10:01", 100, 102.5, 100, 102.4)] + up)
assert abs(q["stop"] - 101.0) < 1.01 and q["stop"] >= 100                                # trails, never below entry
rows = [flat(f"11:{m:02d}") for m in range(10, 31)]
assert trade(rows, oi=5)[1]["stop"] == 99.8 and trade(rows, oi=15)[1]["stop"] == 99      # OI check at 11:30
# one call or a call per minute must give the same result
a, qa = trade([bar("10:01", 100, 102.5, 100, 102.4)] + up)
qb, b = dict(side="LONG", lots=4, lot=1, entry=100, stop=99, first_stop=99, risk=1, half=False, oi_checked=False, seen="10:00", time="10:00", oi=10), []
every = [bar("10:01", 100, 102.5, 100, 102.4)] + up
for i in range(len(every)):
    b += p.manage(qb, every[:i + 1])
assert a == b and qa == qb

# daily limits
st = p.fresh("2027-01-01")
assert p.may_trade(st, 1e6) is None
assert p.may_trade(dict(st, trades=3), 1e6) and p.may_trade(dict(st, losses_in_row=2), 1e6) and p.may_trade(dict(st, net=-15000), 1e6)
assert not p.in_window("09:44") and p.in_window("09:45") and not p.in_window("12:00") and p.in_window("14:29") and not p.in_window("14:30")

# a full losing trade reaches the state file and the log once; a restart does not log it again
with tempfile.TemporaryDirectory() as tmp:
    p.CACHE, p.STATE, p.LOG = Path(tmp), Path(tmp) / "s.json", Path(tmp) / "log.csv"
    args = argparse.Namespace(capital=1e6, risk_pct=0.5, cost_pct=0.1, no_notify=True)
    day = str(p.now().date())
    st = p.fresh(day)
    p.enter(st, [dict(symbol="X", key="k", lot=1000, oi=12.0, price=100, side="LONG", reason="", setup=S)], args)
    assert st["trades"] == 1 and st["open"][0]["lots"] == 5
    st["open"][0].update(time="00:00", seen="00:00")
    p.intraday = lambda *a: [bar("00:01", 100, 100, 98, 99, d=day)]
    p.finished = lambda bars, at, m: bars
    p.update_positions(st, {}, args)
    p.update_positions(st, {}, args)
    log = list(csv.DictReader(p.LOG.open()))
    assert len(log) == 1 and log[0]["net"] == "-5498" and st["open"] == [] and st["losses_in_row"] == 1
print("all tests passed")

"""
Live entry/exit dashboard for the raw sniper order-block signal on NIFTY spot.

Deliberately narrower than spider_dashboard.py: one instrument, one timeframe,
one signal, and a page that shows nothing but entries and exits. There are no
filter-score columns here because there are no filters — an order block
confirms or it doesn't.

Signals come from NIFTY SPOT, not futures. spider_dashboard.py uses futures
because Spider Algo has a hard `volume > volume_ma` filter and index spot
publishes zero volume, which would block it forever. Sniper reads only
open/close, so spot works untouched — and spot is what sniper_backtest.py
measured, so what this dashboard prints stays comparable to those results.
The volume shown in the Pine script's label has no equivalent here for the
same reason: spot has none.

P&L is scored in index points against a fixed notional per trade, NOT in
option premiums. That keeps this honest as a measurement of the signal
itself. Trading it through options adds spread, theta and strike selection —
all of which cost money the numbers here do not model.

Positions are intraday only and square off before the close. A 5-minute
order block held overnight is a different trade with different risk, and
an opening gap can blow through a stop at a price that never traded.

REALITY CHECK, from sniper_backtest.py over 2025-08 to 2026-08 on NIFTY /
BANKNIFTY / FINNIFTY 5-minute candles: 1,099 trades, 37.6% win rate,
-84% total return net of costs, and every one of 30 target/stop pairs lost
money. Gross of costs the best pair made +0.024% per trade, roughly a
quarter of a realistic round trip. This dashboard exists to watch the signal
live, not because the signal was found to be profitable.

Runs on port 5052 with its own trade log, so it coexists with
web_dashboard.py (5050) and spider_dashboard.py (5051). Run auth.py first if
your token has expired.
"""
import csv
import json
import os
import sys
import threading
import time
from datetime import date, datetime, time as dtime

import pandas as pd
from flask import Flask, render_template_string, jsonify

from backtest import get_backtest_candles
from candle_aggregator import CandleAggregator
from index_watchlist import INDEX_WATCHLIST
from live_feed import LiveFeed
from notify import send_notification
from spider_algo import _order_blocks

SYMBOL = "NIFTY"
INSTRUMENT_KEY = INDEX_WATCHLIST[SYMBOL]["instrument_key"]
TIMEFRAME = "5minute"
PORT = 5052

# sniper's "Relevant Periods to identify OB". A block is confirmed
# OB_PERIODS + 1 bars after the candle that formed it — the pattern cannot be
# known before the run of candles defining it has closed. Entries therefore
# fire on the confirmation bar, which is the first bar anyone could trade.
OB_PERIODS = 5

# Exit parameters, defaulted to sniper_backtest.py's 5-minute defaults so the
# live log and the backtest are measuring the same rules.
TARGET_PCT = 0.5
STOP_PCT = 0.3
MAX_HOLD_BARS = 50

SQUARE_OFF_TIME = dtime(15, 20)  # NSE closes 15:30; leaving a 10-minute margin
NOTIONAL_PER_TRADE = 100000.0
COST_PCT = 0.10  # round-trip brokerage + slippage, charged once at exit

EXIT_CHECK_INTERVAL_SECONDS = 2  # target/stop are checked on live ticks, not just bar closes
WARM_UP_PACING_SECONDS = 0.3

LOG_FILE = os.path.join(os.path.dirname(__file__), "nifty_sniper_trades.csv")
POSITION_FILE = os.path.join(os.path.dirname(__file__), "nifty_sniper_position.json")

app = Flask(__name__)

state_lock = threading.Lock()
state = {
    "last_updated": None, "bar_count": 0, "warm_up_progress": "starting...",
    "feed_status": [], "connected": False, "system_error": None,
    "last_bar": None, "bars_since_ob": None,
}

# Guards position/events/aggregate mutations. Bar closes arrive on the
# candle_aggregator worker thread while target/stop exits fire from the
# exit-watcher thread — without this, both could close the same position and
# book its P&L twice.
trade_lock = threading.RLock()

aggregator = None    # set once warm-up completes; read by the page for the live price
position = None      # dict, or None when flat
events = []          # newest first: every ENTRY and EXIT, the whole point of this page
closed_trades = []   # completed round trips, for the day's stats
system_error_notified = False


def log_trade(row: dict):
    file_exists = os.path.isfile(LOG_FILE)
    with open(LOG_FILE, "a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=row.keys())
        if not file_exists:
            writer.writeheader()
        writer.writerow(row)


def save_position():
    """Survives a restart mid-trade. Anything from an earlier date is dropped
    on load rather than resumed — this strategy is intraday, so a position
    from a previous session was squared off in reality even if the dashboard
    died before recording it."""
    with open(POSITION_FILE, "w") as f:
        json.dump(position, f, indent=2, default=str)


def load_position():
    global position
    if not os.path.isfile(POSITION_FILE):
        return
    try:
        with open(POSITION_FILE) as f:
            saved = json.load(f)
    except (json.JSONDecodeError, ValueError):
        return
    if saved and saved.get("entry_datetime", "")[:10] == date.today().isoformat():
        position = saved
        print(f"[resume] Reloaded open {saved['side']} from {saved['entry_datetime']}")
    elif saved:
        print(f"[resume] Discarding stale position from {saved.get('entry_datetime', '?')[:10]} — intraday only")


def detect_signal(history: list):
    """
    Returns "LONG", "SHORT" or None for the most recently closed bar, plus the
    order block's own price level (the low/high the Pine script plots as the
    zone) for display.
    """
    if len(history) < OB_PERIODS + 3:
        return None, None
    df = pd.DataFrame(history)
    is_bull, is_bear, ob_p = _order_blocks(df, OB_PERIODS)
    if bool(is_bull.iloc[-1]):
        return "LONG", float(df["low"].iloc[-1 - ob_p])
    if bool(is_bear.iloc[-1]):
        return "SHORT", float(df["high"].iloc[-1 - ob_p])
    return None, None


def open_position(side: str, price: float, ob_level: float, bar_time) -> dict:
    if side == "LONG":
        target, stop = price * (1 + TARGET_PCT / 100), price * (1 - STOP_PCT / 100)
    else:
        target, stop = price * (1 - TARGET_PCT / 100), price * (1 + STOP_PCT / 100)

    pos = {
        "side": side, "entry_price": round(price, 2),
        "target": round(target, 2), "stop": round(stop, 2),
        "ob_level": round(ob_level, 2) if ob_level is not None else None,
        "entry_datetime": datetime.now().isoformat(timespec="seconds"),
        "entry_bar_time": str(bar_time), "bars_held": 0,
    }

    events.insert(0, {
        "time": datetime.now().strftime("%H:%M:%S"), "type": "ENTRY", "side": side,
        "price": pos["entry_price"], "target": pos["target"], "stop": pos["stop"],
        "ob_level": pos["ob_level"], "reason": "Order block confirmed",
        "pnl_pct": None, "pnl": None,
    })
    del events[60:]

    send_notification(f"SNIPER {side}", f"NIFTY @ {price:,.2f} | tgt {target:,.2f} sl {stop:,.2f}", sound="Glass")
    log_trade({
        "time": pos["entry_datetime"], "action": "ENTRY", "side": side,
        "price": pos["entry_price"], "target": pos["target"], "stop": pos["stop"],
        "ob_level": pos["ob_level"], "bars_held": "", "reason": "OB-CONFIRMED",
        "return_pct": "", "pnl": "",
    })
    return pos


def close_position(price: float, reason: str):
    """Must be called while holding trade_lock."""
    global position

    direction = 1 if position["side"] == "LONG" else -1
    gross_pct = direction * (price - position["entry_price"]) / position["entry_price"] * 100
    net_pct = gross_pct - COST_PCT
    pnl = net_pct / 100 * NOTIONAL_PER_TRADE

    events.insert(0, {
        "time": datetime.now().strftime("%H:%M:%S"), "type": "EXIT", "side": position["side"],
        "price": round(price, 2), "target": position["target"], "stop": position["stop"],
        "ob_level": position["ob_level"], "reason": reason,
        "pnl_pct": round(net_pct, 3), "pnl": round(pnl, 0),
    })
    del events[60:]

    closed_trades.insert(0, {
        "side": position["side"], "entry_price": position["entry_price"], "exit_price": round(price, 2),
        "entry_time": position["entry_datetime"][11:], "exit_time": datetime.now().strftime("%H:%M:%S"),
        "bars_held": position["bars_held"], "reason": reason,
        "return_pct": round(net_pct, 3), "pnl": round(pnl, 0),
    })
    del closed_trades[60:]

    send_notification(
        f"SNIPER EXIT ({reason})",
        f"NIFTY @ {price:,.2f} | {net_pct:+.2f}% | Rs {pnl:,.0f}",
        sound="Hero" if pnl >= 0 else "Basso",
    )
    log_trade({
        "time": datetime.now().isoformat(timespec="seconds"), "action": "EXIT",
        "side": position["side"], "price": round(price, 2), "target": position["target"],
        "stop": position["stop"], "ob_level": position["ob_level"],
        "bars_held": position["bars_held"], "reason": reason,
        "return_pct": round(net_pct, 3), "pnl": round(pnl, 0),
    })

    position = None
    save_position()


def on_bar_close(instrument_key: str, tf: str, history: list):
    """Runs on the candle_aggregator worker thread. Only the configured
    timeframe is acted on — the aggregator builds all four regardless."""
    global position

    if tf != TIMEFRAME or instrument_key != INSTRUMENT_KEY:
        return

    last = history[-1]
    signal, ob_level = detect_signal(history)

    with trade_lock:
        if position is not None:
            position["bars_held"] += 1
            # Bar-close exits only cover what the tick watcher can't see: the
            # bar-count timeout. Target and stop are handled live, so a level
            # touched mid-bar isn't left sitting until the bar finishes.
            if position["bars_held"] >= MAX_HOLD_BARS:
                close_position(float(last["close"]), "TIME")
        elif signal is not None:
            position = open_position(signal, float(last["close"]), ob_level, last["timestamp"])
            save_position()

    with state_lock:
        state["bar_count"] += 1
        state["last_bar"] = {
            "time": str(last["timestamp"])[11:16], "open": round(float(last["open"]), 2),
            "high": round(float(last["high"]), 2), "low": round(float(last["low"]), 2),
            "close": round(float(last["close"]), 2),
        }
        state["last_updated"] = datetime.now().strftime("%H:%M:%S")


def exit_watcher(aggregator: CandleAggregator):
    """
    Target and stop are checked against live ticks rather than bar closes.
    On a 5-minute chart a close-only check can sit on a hit level for minutes,
    which would report fills at prices the trade never actually got.
    """
    while True:
        time.sleep(EXIT_CHECK_INTERVAL_SECONDS)
        price = aggregator.get_current_price(INSTRUMENT_KEY, TIMEFRAME)
        if price is None:
            continue

        with trade_lock:
            if position is None:
                continue

            now = datetime.now().time()
            if position["side"] == "LONG":
                hit_stop, hit_target = price <= position["stop"], price >= position["target"]
            else:
                hit_stop, hit_target = price >= position["stop"], price <= position["target"]

            # Stop is tested first: when price has run through both levels
            # between two ticks, assuming the loss is the honest read.
            if hit_stop:
                close_position(position["stop"], "STOP")
            elif hit_target:
                close_position(position["target"], "TARGET")
            elif now >= SQUARE_OFF_TIME:
                close_position(price, "EOD")

        with state_lock:
            state["last_updated"] = datetime.now().strftime("%H:%M:%S")


def on_feed_status(message: str):
    global system_error_notified
    print(f"[feed] {message}")

    is_auth_failure = "401" in message or "unauthorized" in message.lower()
    system_error = "Your Upstox login has expired. Run auth.py to log back in." if is_auth_failure else None

    with state_lock:
        state["feed_status"] = (state["feed_status"] + [message])[-8:]
        if "connected" in message:
            state["connected"] = True
        elif "dropped" in message:
            state["connected"] = False
        state["system_error"] = system_error

    if system_error and not system_error_notified:
        send_notification("Sniper Dashboard Error", system_error, sound="Basso")
        system_error_notified = True
    elif not system_error:
        system_error_notified = False


def warm_up_and_start_feed():
    global aggregator

    load_position()
    aggregator = CandleAggregator(on_bar_close=on_bar_close, candle_fetcher=get_backtest_candles)

    with state_lock:
        state["warm_up_progress"] = f"seeding {SYMBOL} history..."
    aggregator.warm_up(INSTRUMENT_KEY)
    time.sleep(WARM_UP_PACING_SECONDS)

    history = aggregator.get_history(INSTRUMENT_KEY, TIMEFRAME)
    with state_lock:
        state["warm_up_progress"] = f"done — {len(history)} bars seeded, live streaming"
        if history:
            last = history[-1]
            state["last_bar"] = {
                "time": str(last["timestamp"])[11:16], "open": round(float(last["open"]), 2),
                "high": round(float(last["high"]), 2), "low": round(float(last["low"]), 2),
                "close": round(float(last["close"]), 2),
            }

    threading.Thread(target=exit_watcher, args=(aggregator,), daemon=True).start()

    feed = LiveFeed([INSTRUMENT_KEY], on_tick=aggregator.on_tick, on_status=on_feed_status)
    feed.start()


PAGE_TEMPLATE = """
<!DOCTYPE html>
<html>
<head>
    <meta http-equiv="refresh" content="5">
    <title>Sniper — NIFTY Entries &amp; Exits</title>
    <style>
        body { font-family: -apple-system, sans-serif; background: #111; color: #eee; margin: 20px; max-width: 1100px; }
        .header-row { display: flex; justify-content: space-between; align-items: center; }
        h1 { font-size: 20px; color: #7fd1ff; }
        h2 { font-size: 15px; margin-top: 28px; color: #ccc; }
        .stop-btn { background: #4a1414; border: 1px solid #f44336; color: #ff8a80; padding: 8px 16px; border-radius: 6px; font-size: 13px; font-weight: bold; cursor: pointer; }
        .stop-btn:hover { background: #5a1a1a; }
        .meta { color: #888; margin-bottom: 14px; font-size: 13px; }
        .summary { display: flex; gap: 24px; background: #1c1c1c; padding: 12px 16px; border-radius: 8px; margin-bottom: 14px; border: 1px solid #24455c; }
        .summary div { font-size: 13px; color: #999; }
        .summary b { display: block; font-size: 18px; color: #eee; margin-top: 2px; }
        table { border-collapse: collapse; width: 100%; }
        th, td { padding: 7px 12px; text-align: left; border-bottom: 1px solid #333; font-size: 13px; }
        th { color: #aaa; text-transform: uppercase; font-size: 11px; }
        .long { color: #4caf50; font-weight: bold; }
        .short { color: #f44336; font-weight: bold; }
        .entry-row { background: #14261a; }
        .exit-row { background: #1c1c1c; }
        .pnl-pos { color: #4caf50; font-weight: bold; }
        .pnl-neg { color: #f44336; font-weight: bold; }
        .flat { color: #777; padding: 18px; background: #1a1a1a; border-radius: 8px; text-align: center; }
        .position-card { background: #14261a; border: 1px solid #2e6b3f; border-radius: 8px; padding: 14px 18px; }
        .position-card.short-pos { background: #26141a; border-color: #6b2e35; }
        .position-card .line { display: flex; gap: 28px; flex-wrap: wrap; margin-top: 8px; }
        .position-card .line div { font-size: 13px; color: #999; }
        .position-card .line b { display: block; font-size: 15px; color: #eee; }
        .error-banner { background: #4a1414; border: 1px solid #f44336; color: #ff8a80; padding: 12px 16px; border-radius: 8px; margin-bottom: 14px; font-size: 14px; font-weight: bold; }
        .warmup-banner { background: #1c2b3a; border: 1px solid #4a90d9; color: #9ecbff; padding: 10px 16px; border-radius: 8px; margin-bottom: 14px; font-size: 13px; }
        .caveat { background: #2b210f; border: 1px solid #7a5c1c; color: #e0c88a; padding: 10px 14px; border-radius: 8px; font-size: 12px; line-height: 1.7; margin-bottom: 14px; }
        .conn-dot { display: inline-block; width: 9px; height: 9px; border-radius: 50%; margin-right: 6px; }
        .conn-dot.live { background: #4caf50; }
        .conn-dot.down { background: #f44336; }
        .conn-status { font-size: 12px; color: #aaa; }
        .header-controls { display: flex; align-items: center; gap: 14px; }
        .rules { color: #888; font-size: 12px; line-height: 1.7; margin-bottom: 14px; }
        .rules b { color: #bbb; }
    </style>
</head>
<body>
    <div class="header-row">
        <h1>🎯 Sniper — NIFTY Entries &amp; Exits</h1>
        <div class="header-controls">
            <div class="conn-status">
                <span class="conn-dot {{ 'live' if connected else 'down' }}"></span>
                {{ 'Live feed connected' if connected else 'Not connected' }}
            </div>
            <button class="stop-btn" onclick="stopDashboard()">Stop Dashboard</button>
        </div>
    </div>

    <div class="meta">
        Last updated: {{ last_updated }} | Bars processed: {{ bar_count }} | Page refreshes every 5s
        {% if last_bar %} | Last {{ timeframe }} bar {{ last_bar.time }}: O {{ last_bar.open }} H {{ last_bar.high }} L {{ last_bar.low }} C {{ last_bar.close }}{% endif %}
    </div>

    {% if system_error %}<div class="error-banner">⚠️ {{ system_error }}</div>{% endif %}
    {% if 'done' not in warm_up_progress %}<div class="warmup-banner">Warming up: {{ warm_up_progress }}</div>{% endif %}

    <div class="rules">
        <b>Entry:</b> a sniper order block confirmed on the {{ timeframe }} close — one candle against the move,
        followed by {{ ob_periods }} candles with it. Entry is taken on the confirmation bar, {{ ob_periods + 1 }} bars after the
        block itself, because that is the first bar the pattern is knowable.<br>
        <b>Exit:</b> {{ target_pct }}% target or {{ stop_pct }}% stop, checked on live ticks every {{ exit_interval }}s ·
        timed out after {{ max_hold }} bars · squared off at {{ square_off }}. Costs of {{ cost_pct }}% are charged at exit.<br>
        <b>Scored</b> in NIFTY spot points against Rs {{ '{:,.0f}'.format(notional) }} notional per trade — not option premiums.
    </div>

    <div class="caveat">
        A one-year backtest of exactly these rules (<b>sniper_backtest.py</b>, Aug 2025 – Aug 2026, NIFTY/BANKNIFTY/FINNIFTY
        5-minute) produced <b>1,099 trades, a 37.6% win rate and −84% net</b>, with all 30 target/stop combinations losing.
        This page tracks the signal live; it is not evidence the signal makes money.
    </div>

    <div class="summary">
        <div>Today's trades<b>{{ closed_trades|length }}</b></div>
        <div>Wins<b>{{ wins }}</b></div>
        <div>Win rate<b>{{ win_rate }}%</b></div>
        <div>Net today<b class="{{ 'pnl-pos' if day_pnl >= 0 else 'pnl-neg' }}">Rs {{ '{:,.0f}'.format(day_pnl) }}</b></div>
        <div>Return<b class="{{ 'pnl-pos' if day_return >= 0 else 'pnl-neg' }}">{{ '%+.2f'|format(day_return) }}%</b></div>
    </div>

    <h2>Current position</h2>
    {% if position %}
    <div class="position-card {{ 'short-pos' if position.side == 'SHORT' else '' }}">
        <span class="{{ 'long' if position.side == 'LONG' else 'short' }}">{{ position.side }}</span>
        entered {{ position.entry_datetime[11:] }} at {{ position.entry_price }}
        <div class="line">
            <div>Live price<b>{{ position.current_price if position.current_price else '—' }}</b></div>
            <div>Open P&amp;L<b class="{{ 'pnl-pos' if position.live_pct is not none and position.live_pct >= 0 else 'pnl-neg' }}">
                {{ '%+.2f'|format(position.live_pct) ~ '%' if position.live_pct is not none else '—' }}</b></div>
            <div>Target<b>{{ position.target }}</b></div>
            <div>Stop<b>{{ position.stop }}</b></div>
            <div>OB level<b>{{ position.ob_level if position.ob_level else '—' }}</b></div>
            <div>Bars held<b>{{ position.bars_held }} / {{ max_hold }}</b></div>
        </div>
    </div>
    {% else %}
    <div class="flat">Flat — waiting for the next order block to confirm.</div>
    {% endif %}

    <h2>Entries &amp; exits</h2>
    {% if events %}
    <table>
        <tr><th>Time</th><th>Event</th><th>Side</th><th>Price</th><th>Target</th><th>Stop</th><th>OB level</th><th>Reason</th><th>Return</th><th>P&amp;L</th></tr>
        {% for e in events %}
        <tr class="{{ 'entry-row' if e.type == 'ENTRY' else 'exit-row' }}">
            <td>{{ e.time }}</td>
            <td><b>{{ e.type }}</b></td>
            <td class="{{ 'long' if e.side == 'LONG' else 'short' }}">{{ e.side }}</td>
            <td>{{ e.price }}</td>
            <td>{{ e.target }}</td>
            <td>{{ e.stop }}</td>
            <td>{{ e.ob_level if e.ob_level else '—' }}</td>
            <td>{{ e.reason }}</td>
            <td class="{{ 'pnl-pos' if e.pnl_pct is not none and e.pnl_pct >= 0 else 'pnl-neg' }}">
                {{ '%+.2f'|format(e.pnl_pct) ~ '%' if e.pnl_pct is not none else '' }}</td>
            <td class="{{ 'pnl-pos' if e.pnl is not none and e.pnl >= 0 else 'pnl-neg' }}">
                {{ 'Rs {:,.0f}'.format(e.pnl) if e.pnl is not none else '' }}</td>
        </tr>
        {% endfor %}
    </table>
    {% else %}
    <div class="flat">No entries or exits yet this session.</div>
    {% endif %}

    <h2>Feed</h2>
    <div class="rules">{% for m in feed_status %}{{ m }}<br>{% endfor %}</div>

    <script>
        function stopDashboard() {
            if (!confirm('Stop the dashboard?')) return;
            fetch('/stop', { method: 'POST' })
                .then(() => { document.body.innerHTML = '<h1>Dashboard stopped.</h1>'; });
        }
    </script>
</body>
</html>
"""


@app.route("/")
def home():
    with trade_lock:
        pos = dict(position) if position else None
        events_snapshot = list(events)
        closed_snapshot = list(closed_trades)

    with state_lock:
        last_updated = state["last_updated"] or "starting up..."
        bar_count = state["bar_count"]
        warm_up_progress = state["warm_up_progress"]
        feed_status = list(state["feed_status"])
        connected = state["connected"]
        system_error = state["system_error"]
        last_bar = state["last_bar"]

    if pos is not None:
        # The forming bar's close is the latest tick, which is what the exit
        # watcher is actually testing against — falling back to the last closed
        # bar would show a price up to a full bar out of date.
        current = aggregator.get_current_price(INSTRUMENT_KEY, TIMEFRAME) if aggregator else None
        if current is None and last_bar is not None:
            current = last_bar["close"]
        direction = 1 if pos["side"] == "LONG" else -1
        pos["current_price"] = round(current, 2) if current is not None else None
        pos["live_pct"] = round(direction * (current - pos["entry_price"]) / pos["entry_price"] * 100, 3) if current else None

    wins = sum(1 for t in closed_snapshot if t["pnl"] >= 0)
    day_pnl = sum(t["pnl"] for t in closed_snapshot)
    day_return = sum(t["return_pct"] for t in closed_snapshot)

    return render_template_string(
        PAGE_TEMPLATE, position=pos, events=events_snapshot, closed_trades=closed_snapshot,
        last_updated=last_updated, bar_count=bar_count, warm_up_progress=warm_up_progress,
        feed_status=feed_status, connected=connected, system_error=system_error, last_bar=last_bar,
        wins=wins, win_rate=round(wins / len(closed_snapshot) * 100, 1) if closed_snapshot else 0,
        day_pnl=day_pnl, day_return=day_return,
        timeframe=TIMEFRAME, ob_periods=OB_PERIODS, target_pct=TARGET_PCT, stop_pct=STOP_PCT,
        max_hold=MAX_HOLD_BARS, square_off=SQUARE_OFF_TIME.strftime("%H:%M"), cost_pct=COST_PCT,
        notional=NOTIONAL_PER_TRADE, exit_interval=EXIT_CHECK_INTERVAL_SECONDS,
    )


@app.route("/stop", methods=["POST"])
def stop():
    def shutdown():
        time.sleep(0.5)  # give the HTTP response time to actually reach the browser
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(0)

    threading.Thread(target=shutdown, daemon=True).start()
    return jsonify({"status": "stopping"})


if __name__ == "__main__":
    if not os.getenv("UPSTOX_ACCESS_TOKEN"):
        print("No UPSTOX_ACCESS_TOKEN found in .env — run auth.py first to log in.")
        sys.exit(1)
    print(f"[sniper] {SYMBOL} spot ({INSTRUMENT_KEY}) | {TIMEFRAME} | OB periods {OB_PERIODS}")
    print(f"[sniper] target {TARGET_PCT}% / stop {STOP_PCT}% / timeout {MAX_HOLD_BARS} bars / square off {SQUARE_OFF_TIME}")
    threading.Thread(target=warm_up_and_start_feed, daemon=True).start()
    print(f"Sniper NIFTY dashboard running at http://127.0.0.1:{PORT}  (Ctrl+C to stop)")
    app.run(host="127.0.0.1", port=PORT, debug=False)

"""
Live web dashboard for Spider Algo on NIFTY and BANKNIFTY index options —
a sibling to web_dashboard.py that runs the same live-feed/candle/
paper-trading infrastructure, but swaps in spider_algo.py's
trend/ADX/volume/volatility/body/slope/DMI filtered entries instead of
strategy.py's EMA-cross, and trades only the two indices.

Signals are computed from front-month index FUTURES, not index spot:
spot publishes no volume at all, which would permanently block Spider
Algo's `volume > volume_ma` filter and stop it ever firing. ATM strikes
are still chosen from the spot index level. See spider_watchlist.py.

Runs on its own port (5051) with its own trade log / open-positions file,
so it can run side by side with web_dashboard.py without clobbering it.
Both share the same Upstox access token in .env — run auth.py (or start
the main dashboard) first if you haven't logged in today.

Trading logic: each (index, timeframe) combination is tracked as its own
independent paper position. buy_signal -> ATM CALL, sell_signal -> ATM
PUT. On top of Spider Algo's eight filters, an entry also requires a
recently-confirmed order block in the trade's direction (the sniper.pine
port in spider_algo.py) — see OB_PERIODS / OB_VALID_BARS below. That is an
entry gate only; it never keeps a position open. The exit engine is a plain SMA9
crossover that bypasses the entry filters entirely (long_exit/short_exit
from spider_algo.py) — there is intentionally no fixed stop-loss on the
underlying, only that SMA9 exit plus the pre-expiry safety close also
used by the main dashboard.

Run auth.py first if your token has expired. Press Ctrl+C to stop.
"""
import csv
import json
import os
import sys
import threading
import time
from datetime import date, datetime, timedelta

import pandas as pd
from flask import Flask, render_template_string, jsonify

from backtest import get_backtest_candles
from candle_aggregator import CandleAggregator
from live_feed import LiveFeed
from notify import send_notification
from options_lookup import get_atm_option
from spider_algo import add_signals
from spider_watchlist import SPIDER_WATCHLIST as WATCHLIST
from upstox_client import get_ltp

# Index options are an intraday product here — 1hour/1day are omitted on
# purpose, since a daily-bar signal on a weekly-expiry option is a poor fit.
TIMEFRAMES = ["5minute", "15minute"]
PORT = 5051

PAPER_CAPITAL = 100000.0
RISK_PCT = 1.0
LOG_FILE = os.path.join(os.path.dirname(__file__), "spider_paper_trades.csv")
OPEN_POSITIONS_FILE = os.path.join(os.path.dirname(__file__), "spider_open_positions.json")
LIVE_PNL_INTERVAL_SECONDS = 20
EXPIRY_GUARD_DAYS = 1  # force-close a position once its option is within this many days of expiry, rather than carry it into expiry week
WARM_UP_PACING_SECONDS = 0.3  # same safe pacing that avoided the Cloudflare rate-limit lockout

# Stop-loss on the OPTION PREMIUM, not the underlying. The Spider Algo spec
# exits purely on the SMA9 crossover, which only re-evaluates when a bar
# closes — up to 15 minutes away. A bought option decays fast and can lose
# most of its value while the underlying sits just the wrong side of SMA9,
# so this caps the damage between bar closes. Set to 0 to disable and run
# the strategy exactly as originally specced.
PREMIUM_STOP_PCT = 30.0

# Sniper order-block filter (see spider_algo._order_blocks). A block confirms
# OB_PERIODS + 1 bars after the candle that formed it, and then stays armed as
# an entry condition for OB_VALID_BARS bars. Setting OB_VALID_BARS = 1 demands
# the block confirm on the very bar the other eight filters line up — an
# almost-never coincidence, so it would effectively switch entries off.
OB_PERIODS = 5
OB_VALID_BARS = 10

app = Flask(__name__)

SYMBOL_BY_INSTRUMENT_KEY = {info["instrument_key"]: symbol for symbol, info in WATCHLIST.items()}

state_lock = threading.Lock()
state = {
    "rows": [], "last_updated": None, "event_count": 0,
    "positions": [], "cash": PAPER_CAPITAL, "trade_history": [],
    "system_error": None, "warm_up_progress": "starting...", "feed_status": [],
    "connections": {},  # conn_index -> "connected" | "reconnecting"
    "spot_levels": {},  # symbol -> spot index level (display only; signals use futures)
}
already_notified = set()
system_error_notified = False

# Guards every mutation of positions/cash/trade_history. Bar-close signals
# arrive on the candle_aggregator worker thread while the premium stop-loss
# fires from the live-P&L thread — without this, both could close the same
# position and book its P&L into cash twice.
trade_lock = threading.RLock()

positions = {}       # (symbol, timeframe) -> position dict
cash = PAPER_CAPITAL
trade_history = []
rows_by_key = {}      # (symbol, timeframe) -> row dict


def log_trade(row: dict):
    file_exists = os.path.isfile(LOG_FILE)
    with open(LOG_FILE, "a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=row.keys())
        if not file_exists:
            writer.writeheader()
        writer.writerow(row)


def save_open_positions():
    """Persists in-memory open positions to disk so they survive a dashboard
    restart — without this, a position still open at end of day (a BTST
    carry) would just vanish on the next run instead of being resumed."""
    with open(OPEN_POSITIONS_FILE, "w") as f:
        json.dump({f"{symbol}|{tf}": pos for (symbol, tf), pos in positions.items()}, f, indent=2)


def load_open_positions():
    """Runs once at startup, before warm-up. Any reloaded position whose
    entry date isn't today has been carried overnight (BTST) — flip it to
    NRML since Upstox's MIS product auto-squares-off intraday and can't
    actually be held past the same session."""
    if not os.path.isfile(OPEN_POSITIONS_FILE):
        return
    with open(OPEN_POSITIONS_FILE) as f:
        raw = json.load(f)

    today_str = date.today().isoformat()
    for key_str, pos in raw.items():
        symbol, tf = key_str.split("|", 1)
        if pos["entry_datetime"][:10] != today_str and pos["product_type"] != "NRML":
            pos["product_type"] = "NRML"
            print(f"[BTST] Carrying {pos['tradingsymbol']} overnight as NRML (opened {pos['entry_datetime'][:10]})")
        positions[(symbol, tf)] = pos


def open_position(symbol: str, timeframe: str, info: dict, futures_price: float, option_type: str, cash: float) -> dict:
    # Strikes are picked off the SPOT index level, not the futures price the
    # signal fired on — futures carry a premium over spot (tens of points on
    # NIFTY), so using it would consistently pick a strike too far OTM.
    spot_price = get_ltp(info["spot_key"])
    option = get_atm_option(info["fo_name"], spot_price, option_type, instrument_type=info["instrument_type"])
    premium = get_ltp(option["instrument_key"])
    lot_size = int(float(option["lot_size"]))
    risk_amount = cash * (RISK_PCT / 100)
    lots = max(int(risk_amount / (premium * lot_size)), 1)
    return {
        "symbol": symbol, "timeframe": timeframe, "option_type": option_type,
        "tradingsymbol": option["tradingsymbol"], "instrument_key": option["instrument_key"],
        "strike": option["strike"], "expiry": option["expiry"], "lot_size": lot_size, "lots": lots,
        "entry_premium": premium, "entry_spot_price": spot_price, "entry_futures_price": futures_price,
        "entry_datetime": datetime.now().isoformat(timespec="seconds"),
        "product_type": "MIS",
    }


def close_position(position: dict, reason: str, cash: float):
    exit_premium = get_ltp(position["instrument_key"])
    qty = position["lots"] * position["lot_size"]
    pnl = (exit_premium - position["entry_premium"]) * qty
    new_cash = cash + pnl

    send_notification(
        f"SPIDER {reason}",
        f"{position['tradingsymbol']} | P&L: Rs {pnl:,.2f}",
        sound="Hero" if pnl >= 0 else "Basso",
    )
    log_trade({
        "time": datetime.now().isoformat(timespec="seconds"), "symbol": position["symbol"],
        "timeframe": position["timeframe"], "action": reason, "tradingsymbol": position["tradingsymbol"],
        "strike": position["strike"], "expiry": position["expiry"], "lots": position["lots"],
        "entry_premium": position["entry_premium"], "exit_premium": exit_premium, "pnl": pnl, "cash": new_cash,
    })
    trade_record = {
        **position, "exit_premium": exit_premium, "exit_time": datetime.now().strftime("%H:%M:%S"),
        "pnl": pnl, "reason": reason,
    }
    return new_cash, trade_record


# Filter column -> short human label, for showing exactly what is holding a
# setup back. Seeing "6/8" alone doesn't tell you whether you're one weak
# candle away from a signal or nowhere near a trend.
FILTER_LABELS = {
    "adx_ok": "ADX", "vol_ok": "Volume", "atr_ok": "ATR", "body_ok": "Body", "dmi_ok": "DMI Spread",
    "long_trend": "Trend", "long_dir": "+DI/-DI", "long_slope": "EMA Slope", "long_ob": "Order Block",
    "short_trend": "Trend", "short_dir": "-DI/+DI", "short_slope": "EMA Slope", "short_ob": "Order Block",
}
SHARED_FILTERS = ["adx_ok", "vol_ok", "atr_ok", "body_ok", "dmi_ok"]


def _filter_cols(side: str) -> list:
    return SHARED_FILTERS + [f"{side}_trend", f"{side}_dir", f"{side}_slope", f"{side}_ob"]


FILTER_TOTAL = len(_filter_cols("long"))


def _filter_score(last, side: str) -> str:
    passed = sum(bool(last[c]) for c in _filter_cols(side))
    return f"{passed}/{FILTER_TOTAL}"


def _blocked_by(last, side: str) -> str:
    failing = [FILTER_LABELS[c] for c in _filter_cols(side) if not bool(last[c])]
    return ", ".join(failing) if failing else "—"


def _ob_level(last) -> str:
    """
    The order block currently arming an entry: B = low of the latest bullish
    block, S = high of the latest bearish one. Worth showing because the block
    is confirmed six bars after the candle that formed it, so the level is
    usually well away from where an entry would actually fill.
    """
    parts = []
    if bool(last["long_ob"]) and pd.notna(last["bull_ob_level"]):
        parts.append(f"B {float(last['bull_ob_level']):.2f}")
    if bool(last["short_ob"]) and pd.notna(last["bear_ob_level"]):
        parts.append(f"S {float(last['bear_ob_level']):.2f}")
    return " / ".join(parts) if parts else "—"


def _row_from_history(symbol: str, tf: str, history: list, is_live: bool = True) -> dict:
    """
    is_live=False is used only for the initial warm-up snapshot: a setup
    already live in yesterday's/today's last historical bar is stale,
    already-priced-in information, not a fresh actionable signal — so it's
    never traded or shown as an active BUY/SELL until a bar actually
    closes live after the dashboard starts watching.
    """
    if not history:
        return {
            "symbol": symbol, "timeframe": tf, "price": None,
            "trend": "-", "signal": "-", "candle_time": "", "error": None,
            "adx": None, "dmi_spread": None, "body_pct": None,
            "long_score": "-", "short_score": "-",
            "long_blocked": "-", "short_blocked": "-",
            "long_full": False, "short_full": False,
            "ob_level": "-",
            "long_exit": False, "short_exit": False,
        }
    df = pd.DataFrame(history)
    df = add_signals(df, ob_periods=OB_PERIODS, ob_valid_bars=OB_VALID_BARS)
    last = df.iloc[-1]
    trend = "BULLISH" if last["close"] > last["ema9"] else "BEARISH"
    signal = "BUY" if last["buy_signal"] else ("SELL" if last["sell_signal"] else "-")
    if not is_live:
        signal = "-"
    return {
        "symbol": symbol, "timeframe": tf, "price": round(float(last["close"]), 2),
        "trend": trend, "signal": signal, "candle_time": str(last["timestamp"]),
        "adx": round(float(last["adx"]), 1) if pd.notna(last["adx"]) else None,
        "dmi_spread": round(float(last["dmi_spread"]), 1) if pd.notna(last["dmi_spread"]) else None,
        "body_pct": round(float(last["body_ratio"]) * 100) if pd.notna(last["body_ratio"]) else None,
        "long_score": _filter_score(last, "long"), "short_score": _filter_score(last, "short"),
        "long_blocked": _blocked_by(last, "long"), "short_blocked": _blocked_by(last, "short"),
        "long_full": bool(last["long_setup"]), "short_full": bool(last["short_setup"]),
        "ob_level": _ob_level(last),
        "long_exit": bool(last["long_exit"]), "short_exit": bool(last["short_exit"]),
        "error": None,
    }


def on_bar_close(instrument_key: str, tf: str, history: list):
    """Runs on the single candle_aggregator worker thread — see its module
    docstring for why this must stay single-threaded (rate-limit safety).
    Position mutations still take trade_lock, since the premium stop-loss
    can close the same position from the live-P&L thread."""
    global cash

    symbol = SYMBOL_BY_INSTRUMENT_KEY.get(instrument_key)
    if symbol is None:
        return
    info = WATCHLIST[symbol]
    key = (symbol, tf)
    row = _row_from_history(symbol, tf, history)

    with trade_lock:
        _handle_bar_close_trades(symbol, tf, info, key, row)

    rows_by_key[key] = row
    push_state_snapshot()


def _handle_bar_close_trades(symbol: str, tf: str, info: dict, key: tuple, row: dict):
    """Must be called while holding trade_lock."""
    global cash

    position = positions.get(key)

    if position is not None and row["price"] is not None:
        sma9_exit = (
            (position["option_type"] == "CE" and row["long_exit"])
            or (position["option_type"] == "PE" and row["short_exit"])
        )
        # Stock options only carry monthly expiries (options_lookup.py), so a BTST
        # carry is normally safe — except right before expiry, where pin risk and
        # physical-settlement/assignment risk on stock options spike. Force the
        # exit rather than let it ride into expiry week.
        expiry_guard = date.fromisoformat(position["expiry"]) <= date.today() + timedelta(days=EXPIRY_GUARD_DAYS)

        if sma9_exit or expiry_guard:
            try:
                reason = "EXPIRY-GUARD" if expiry_guard else "SMA9-EXIT"
                cash, trade_record = close_position(position, reason, cash)
                trade_history.insert(0, trade_record)
                del trade_history[30:]
                del positions[key]
                save_open_positions()
                position = None
            except Exception as e:
                row["error"] = f"close failed: {e}"[:60]

    if position is None and row["signal"] in ("BUY", "SELL") and row["price"] is not None:
        notif_key = (symbol, tf, row["signal"], row["candle_time"])
        if notif_key not in already_notified:
            already_notified.add(notif_key)
            try:
                option_type = "CE" if row["signal"] == "BUY" else "PE"
                new_pos = open_position(symbol, tf, info, row["price"], option_type, cash)
                positions[key] = new_pos
                save_open_positions()
                send_notification(
                    f"SPIDER BUY ({'CALL' if option_type == 'CE' else 'PUT'})",
                    f"{new_pos['tradingsymbol']} @ Rs {new_pos['entry_premium']:.2f}",
                    sound="Glass",
                )
                log_trade({
                    "time": datetime.now().isoformat(timespec="seconds"), "symbol": symbol,
                    "timeframe": tf, "action": "BUY", "tradingsymbol": new_pos["tradingsymbol"],
                    "strike": new_pos["strike"], "expiry": new_pos["expiry"], "lots": new_pos["lots"],
                    "entry_premium": new_pos["entry_premium"], "exit_premium": "", "pnl": "", "cash": cash,
                })
                row["strike"] = new_pos["strike"]
                row["option_symbol"] = new_pos["tradingsymbol"]
                row["premium"] = new_pos["entry_premium"]
                row["expiry"] = new_pos["expiry"]
            except Exception as e:
                row["error"] = str(e)[:60]


def check_premium_stops():
    """
    Runs on the live-P&L thread every ~20s. The SMA9 exit only re-evaluates
    on a bar close, so without this a position could bleed for a full 15
    minutes before the strategy even looked at it.
    """
    global cash
    if PREMIUM_STOP_PCT <= 0:
        return

    with trade_lock:
        for key, position in list(positions.items()):
            try:
                current_premium = get_ltp(position["instrument_key"])
            except Exception:
                continue  # a failed quote is not a stop trigger

            loss_pct = (position["entry_premium"] - current_premium) / position["entry_premium"] * 100
            if loss_pct < PREMIUM_STOP_PCT:
                continue

            try:
                cash, trade_record = close_position(position, "PREMIUM-STOP", cash)
                trade_history.insert(0, trade_record)
                del trade_history[30:]
                del positions[key]
                save_open_positions()
            except Exception as e:
                print(f"[premium-stop] failed to close {position['tradingsymbol']}: {e}")


def push_state_snapshot():
    today_str = date.today().isoformat()
    positions_display = []
    for (symbol, tf), pos in positions.items():
        try:
            current_premium = get_ltp(pos["instrument_key"])
            qty = pos["lots"] * pos["lot_size"]
            live_pnl = (current_premium - pos["entry_premium"]) * qty
        except Exception:
            current_premium, live_pnl = None, None
        is_overnight = pos["entry_datetime"][:10] != today_str
        positions_display.append({**pos, "current_premium": current_premium, "live_pnl": live_pnl, "is_overnight": is_overnight})

    with state_lock:
        state["rows"] = list(rows_by_key.values())
        state["last_updated"] = datetime.now().strftime("%H:%M:%S")
        state["event_count"] += 1
        state["positions"] = positions_display
        state["cash"] = cash
        state["trade_history"] = list(trade_history)


def live_pnl_updater():
    """Open positions are usually few, so REST-polling just those (not the
    whole watchlist) every ~20s for live P&L is safe and simple. Also
    refreshes the two spot index levels, which are shown for context but
    never used for signals — only for ATM strike selection at entry."""
    while True:
        time.sleep(LIVE_PNL_INTERVAL_SECONDS)
        spot_levels = {}
        for symbol, info in WATCHLIST.items():
            try:
                spot_levels[symbol] = get_ltp(info["spot_key"])
            except Exception:
                pass
        with state_lock:
            state["spot_levels"] = spot_levels
        if positions:
            check_premium_stops()
            push_state_snapshot()


def on_feed_status(message: str):
    global system_error_notified
    print(f"[feed] {message}")

    conn_index = None
    if message.startswith("conn "):
        try:
            conn_index = int(message.split(":")[0].split()[1])
        except (ValueError, IndexError):
            pass
    conn_state = "connected" if "connected" in message else ("reconnecting" if "dropped" in message else None)

    with state_lock:
        state["feed_status"] = (state["feed_status"] + [message])[-10:]
        if conn_index is not None and conn_state is not None:
            state["connections"] = {**state["connections"], conn_index: conn_state}

    is_auth_failure = "401" in message or "Unauthorized" in message or "unauthorized" in message.lower()
    system_error = "Your Upstox login has expired. Run 'Start Dashboard' again to log back in." if is_auth_failure else None

    with state_lock:
        state["system_error"] = system_error

    if system_error and not system_error_notified:
        send_notification("Spider Dashboard Error", system_error, sound="Basso")
        system_error_notified = True
    elif not system_error:
        system_error_notified = False


def _deep_warm_up_candles(instrument_key: str, timeframe: str):
    """
    Spider Algo needs 20-period volume and ATR averages warm before it can
    fire at all. The aggregator's default warm-up only covers TODAY's
    session (~13 bars of 15-minute data by midday), so those averages
    would be NaN and every signal blocked until late in the day — and the
    15-minute timeframe would barely warm up at all. Seeding from the
    multi-day historical endpoint instead means filters are live from the
    opening bell.
    """
    return get_backtest_candles(instrument_key, timeframe)


def warm_up_and_start_feed():
    load_open_positions()
    aggregator = CandleAggregator(on_bar_close=on_bar_close, candle_fetcher=_deep_warm_up_candles)

    symbols = list(WATCHLIST.items())
    for i, (symbol, info) in enumerate(symbols):
        aggregator.warm_up(info["instrument_key"])

        for tf in TIMEFRAMES:
            history = aggregator.get_history(info["instrument_key"], tf)
            rows_by_key[(symbol, tf)] = _row_from_history(symbol, tf, history, is_live=False)

        with state_lock:
            state["warm_up_progress"] = f"{i + 1}/{len(symbols)} instruments ({symbol})"
        push_state_snapshot()
        time.sleep(WARM_UP_PACING_SECONDS)

    with state_lock:
        state["warm_up_progress"] = "done — live streaming"

    instrument_keys = [info["instrument_key"] for info in WATCHLIST.values()]
    feed = LiveFeed(instrument_keys, on_tick=aggregator.on_tick, on_status=on_feed_status)
    feed.start()


PAGE_TEMPLATE = """
<!DOCTYPE html>
<html>
<head>
    <meta http-equiv="refresh" content="5">
    <title>Spider Algo Live Dashboard</title>
    <style>
        body { font-family: -apple-system, sans-serif; background: #111; color: #eee; margin: 20px; }
        .header-row { display: flex; justify-content: space-between; align-items: center; }
        h1 { font-size: 20px; color: #c9a6ff; }
        h2 { font-size: 15px; margin-top: 28px; color: #ccc; }
        .stop-btn { background: #4a1414; border: 1px solid #f44336; color: #ff8a80; padding: 8px 16px; border-radius: 6px; font-size: 13px; font-weight: bold; cursor: pointer; }
        .stop-btn:hover { background: #5a1a1a; }
        .meta { color: #888; margin-bottom: 10px; }
        .summary { display: flex; gap: 24px; background: #1c1c1c; padding: 12px 16px; border-radius: 8px; margin-bottom: 10px; border: 1px solid #3a2a52; }
        .summary div { font-size: 14px; }
        .summary b { display: block; font-size: 18px; }
        table { border-collapse: collapse; width: 100%; }
        th, td { padding: 7px 12px; text-align: left; border-bottom: 1px solid #333; font-size: 13px; }
        th { color: #aaa; text-transform: uppercase; font-size: 11px; }
        .buy { color: #4caf50; font-weight: bold; }
        .sell { color: #f44336; font-weight: bold; }
        .bullish { color: #4caf50; }
        .bearish { color: #f44336; }
        .signal-row { background: #241a33; }
        .strike { color: #ffd54f; font-weight: bold; }
        .pnl-pos { color: #4caf50; font-weight: bold; }
        .pnl-neg { color: #f44336; font-weight: bold; }
        .error-banner { background: #4a1414; border: 1px solid #f44336; color: #ff8a80; padding: 12px 16px; border-radius: 8px; margin-bottom: 14px; font-size: 14px; font-weight: bold; }
        .warmup-banner { background: #1c2b3a; border: 1px solid #4a90d9; color: #9ecbff; padding: 10px 16px; border-radius: 8px; margin-bottom: 14px; font-size: 13px; }
        .header-controls { display: flex; align-items: center; gap: 14px; }
        .conn-dot { display: inline-block; width: 9px; height: 9px; border-radius: 50%; margin-right: 6px; }
        .conn-dot.live { background: #4caf50; }
        .conn-dot.down { background: #f44336; }
        .conn-status { font-size: 12px; color: #aaa; }
        .score-strong { color: #4caf50; font-weight: bold; }
        .score-weak { color: #666; }
        .blocked { color: #d9a05b; font-size: 12px; }
        .source-note { background: #1a1626; border: 1px solid #3a2a52; color: #b9a8d4; padding: 10px 14px; border-radius: 8px; font-size: 12px; line-height: 1.7; margin-bottom: 14px; }
        .src-chip { display: inline-block; background: #241a33; border: 1px solid #4a3a63; border-radius: 5px; padding: 2px 8px; margin: 4px 6px 0 0; color: #d8c9f0; font-size: 12px; }
    </style>
</head>
<body>
    <div class="header-row">
        <h1>🕷 Spider Algo — NIFTY &amp; BANKNIFTY Options</h1>
        <div class="header-controls">
            <div class="conn-status">
                <span class="conn-dot {{ 'live' if all_connected else 'down' }}"></span>
                {% if all_connected %}Live feed connected{% elif connections %}Reconnecting...{% else %}Not connected yet{% endif %}
            </div>
            <button class="stop-btn" onclick="stopDashboard()">Stop Dashboard</button>
        </div>
    </div>
    <div class="meta">Last updated: {{ last_updated }} | Live events processed: {{ event_count }} | Page refreshes every 5s |
        Exit: SMA9 crossover{% if premium_stop_pct %} + {{ premium_stop_pct }}% premium stop (checked every {{ pnl_interval }}s){% else %} only (no stop-loss){% endif %}</div>

    <div class="source-note">
        Signals are computed from <b>front-month index futures</b>, not spot — index spot publishes zero
        volume, which would permanently block Spider Algo's volume filter. ATM strikes are picked from the
        <b>spot</b> index level at entry.
        {% for w in watchlist_info %}
        <span class="src-chip">{{ w.symbol }}: {{ w.futures_symbol }} (exp {{ w.futures_expiry }}){% if w.spot %} &middot; spot {{ "%.2f"|format(w.spot) }}{% endif %}</span>
        {% endfor %}
    </div>

    <script>
        function stopDashboard() {
            if (!confirm("Stop the Spider Algo dashboard? This ends live streaming, signal detection, and paper trading until you start it again.")) {
                return;
            }
            fetch("/stop", { method: "POST" }).catch(function () {}).finally(function () {
                document.body.innerHTML = '<h2 style="text-align:center;margin-top:100px;">Dashboard stopped. You can close this tab.</h2>';
            });
        }
    </script>

    {% if warm_up_progress != "done — live streaming" %}
    <div class="warmup-banner">Warming up historical data before live streaming starts: {{ warm_up_progress }}</div>
    {% endif %}

    {% if system_error %}
    <div class="error-banner">⚠ {{ system_error }}</div>
    {% endif %}

    <div class="summary">
        <div>Virtual Cash<b>Rs {{ "%.2f"|format(cash) }}</b></div>
        <div>Total P&amp;L<b class="{{ 'pnl-pos' if total_pnl >= 0 else 'pnl-neg' }}">Rs {{ "%.2f"|format(total_pnl) }}</b></div>
        <div>Open Positions<b>{{ positions|length }}</b></div>
        <div>Trades Today<b>{{ trade_history|length }}</b></div>
        <div>Win Rate<b>{{ win_rate }}%</b></div>
    </div>

    <h2>Open Positions ({{ positions|length }})</h2>
    {% if positions %}
    <table>
        <tr><th>Symbol</th><th>Timeframe</th><th>Option</th><th>Strike</th><th>Product</th><th>Entry</th><th>Current</th><th>Lots</th><th>Live P&amp;L</th><th>Entered</th></tr>
        {% for p in positions %}
        <tr>
            <td>{{ p.symbol }}{% if p.is_overnight %} <span class="strike">BTST</span>{% endif %}</td>
            <td>{{ p.timeframe }}</td>
            <td>{{ p.tradingsymbol }}</td>
            <td class="strike">{{ p.strike }}</td>
            <td>{{ p.product_type }}</td>
            <td>Rs {{ p.entry_premium }}</td>
            <td>{{ "Rs %.2f"|format(p.current_premium) if p.current_premium else "-" }}</td>
            <td>{{ p.lots }}</td>
            <td class="{{ 'pnl-pos' if (p.live_pnl is not none and p.live_pnl >= 0) else 'pnl-neg' }}">{{ "Rs %.2f"|format(p.live_pnl) if p.live_pnl is not none else "-" }}</td>
            <td>{{ p.entry_datetime }}</td>
        </tr>
        {% endfor %}
    </table>
    {% else %}
    <p>No open positions right now.</p>
    {% endif %}

    <h2>Active Signals ({{ signals|length }})</h2>
    {% if signals %}
    <table>
        <tr><th>Index</th><th>Timeframe</th><th>Signal</th><th>Futures Price</th><th>ADX</th><th>DMI Spread</th><th>Body %</th></tr>
        {% for r in signals %}
        <tr class="signal-row">
            <td>{{ r.symbol }}</td>
            <td>{{ r.timeframe }}</td>
            <td class="{{ 'buy' if r.signal == 'BUY' else 'sell' }}">{{ r.signal }}</td>
            <td>{{ r.price }}</td>
            <td>{{ r.adx if r.adx is not none else "-" }}</td>
            <td>{{ r.dmi_spread if r.dmi_spread is not none else "-" }}</td>
            <td>{{ r.body_pct if r.body_pct is not none else "-" }}%</td>
        </tr>
        {% endfor %}
    </table>
    {% else %}
    <p>No active signals right now.</p>
    {% endif %}

    <h2>Recent Trade History (last {{ trade_history|length }})</h2>
    {% if trade_history %}
    <table>
        <tr><th>Symbol</th><th>Timeframe</th><th>Option</th><th>Reason</th><th>Entry</th><th>Exit</th><th>P&amp;L</th><th>Time</th></tr>
        {% for t in trade_history %}
        <tr>
            <td>{{ t.symbol }}</td>
            <td>{{ t.timeframe }}</td>
            <td>{{ t.tradingsymbol }}</td>
            <td>{{ t.reason }}</td>
            <td>Rs {{ t.entry_premium }}</td>
            <td>Rs {{ "%.2f"|format(t.exit_premium) }}</td>
            <td class="{{ 'pnl-pos' if t.pnl >= 0 else 'pnl-neg' }}">Rs {{ "%.2f"|format(t.pnl) }}</td>
            <td>{{ t.entry_datetime }} -&gt; {{ t.exit_time }}</td>
        </tr>
        {% endfor %}
    </table>
    {% else %}
    <p>No trades closed yet.</p>
    {% endif %}

    <h2>Filter Status — waiting for a signal ({{ quiet|length }})</h2>
    <table>
        <tr>
            <th>Index</th><th>Timeframe</th><th>Futures Price</th><th>Trend</th>
            <th>ADX</th><th>DMI Spread</th><th>Body %</th><th>Order Block</th>
            <th>CALL (Buy)</th><th>Blocked by</th>
            <th>PUT (Sell)</th><th>Blocked by</th>
        </tr>
        {% for r in quiet %}
        <tr>
            <td>{{ r.symbol }}</td>
            <td>{{ r.timeframe }}</td>
            <td>{{ r.price if r.price is not none else (r.error or "-") }}</td>
            <td class="{{ 'bullish' if r.trend == 'BULLISH' else ('bearish' if r.trend == 'BEARISH' else '') }}">{{ r.trend }}</td>
            <td class="{{ 'score-weak' if r.adx is not none and r.adx <= 23 else '' }}">{{ r.adx if r.adx is not none else "-" }}</td>
            <td>{{ r.dmi_spread if r.dmi_spread is not none else "-" }}</td>
            <td>{{ (r.body_pct ~ "%") if r.body_pct is not none else "-" }}</td>
            <td class="strike">{{ r.ob_level }}</td>
            <td class="{{ 'score-strong' if r.long_full else 'score-weak' }}">{{ r.long_score }}</td>
            <td class="blocked">{{ r.long_blocked }}</td>
            <td class="{{ 'score-strong' if r.short_full else 'score-weak' }}">{{ r.short_score }}</td>
            <td class="blocked">{{ r.short_blocked }}</td>
        </tr>
        {% endfor %}
    </table>
    <div class="meta" style="margin-top:8px;font-size:12px;">
        <b>CALL (Buy)</b> = the long setup, which buys an ATM CALL on a BUY signal.
        <b>PUT (Sell)</b> = the short setup, which buys an ATM PUT on a SELL signal.
        Each needs all <b>{{ filter_total }}/{{ filter_total }}</b> filters; "Blocked by" lists the ones currently failing.
        A row at <b>{{ filter_total }}/{{ filter_total }} with no signal</b> means the setup is valid but already fired on an earlier bar —
        entries only trigger on the bar a setup first turns true.
        <b>Order Block</b> is the sniper filter: B = low of the latest bullish block, S = high of the latest bearish one.
        A block stays armed for {{ ob_valid_bars }} bars after it confirms, and it confirms {{ ob_periods + 1 }} bars
        after the candle that formed it — so the level shown is history, not an entry price.
    </div>
</body>
</html>
"""


@app.route("/")
def home():
    with state_lock:
        rows = list(state["rows"])
        last_updated = state["last_updated"] or "starting up..."
        event_count = state["event_count"]
        positions_display = list(state["positions"])
        cash_snapshot = state["cash"]
        trade_history_snapshot = list(state["trade_history"])
        system_error = state["system_error"]
        warm_up_progress = state["warm_up_progress"]
        connections = dict(state["connections"])
        spot_levels = dict(state["spot_levels"])

    watchlist_info = [
        {"symbol": symbol, "futures_symbol": info["futures_symbol"],
         "futures_expiry": info["futures_expiry"], "spot": spot_levels.get(symbol)}
        for symbol, info in WATCHLIST.items()
    ]

    signals = [r for r in rows if r["signal"] in ("BUY", "SELL")]
    quiet = [r for r in rows if r["signal"] not in ("BUY", "SELL")]

    total_pnl = cash_snapshot - PAPER_CAPITAL
    closed_wins = sum(1 for t in trade_history_snapshot if t["pnl"] >= 0)
    win_rate = round((closed_wins / len(trade_history_snapshot)) * 100, 1) if trade_history_snapshot else 0

    all_connected = bool(connections) and all(v == "connected" for v in connections.values())

    return render_template_string(
        PAGE_TEMPLATE, signals=signals, quiet=quiet, last_updated=last_updated,
        event_count=event_count, positions=positions_display,
        cash=cash_snapshot, total_pnl=total_pnl, trade_history=trade_history_snapshot, win_rate=win_rate,
        system_error=system_error, warm_up_progress=warm_up_progress,
        connections=connections, all_connected=all_connected,
        watchlist_info=watchlist_info,
        premium_stop_pct=PREMIUM_STOP_PCT, pnl_interval=LIVE_PNL_INTERVAL_SECONDS,
        filter_total=FILTER_TOTAL, ob_periods=OB_PERIODS, ob_valid_bars=OB_VALID_BARS,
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
        print("No UPSTOX_ACCESS_TOKEN found in .env — run auth.py first (or start web_dashboard.py once) to log in.")
        sys.exit(1)
    for symbol, info in WATCHLIST.items():
        print(f"[watchlist] {symbol}: signals from {info['futures_symbol']} (expiry {info['futures_expiry']}), strikes from spot")
    threading.Thread(target=warm_up_and_start_feed, daemon=True).start()
    threading.Thread(target=live_pnl_updater, daemon=True).start()
    print(f"Spider Algo dashboard running at http://127.0.0.1:{PORT}  (Ctrl+C to stop)")
    app.run(host="127.0.0.1", port=PORT, debug=False)

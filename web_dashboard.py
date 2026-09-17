"""
All-in-one live web dashboard: signals, paper trading (with real ATM
strike/premium), open positions, and trade history — all in one browser
tab. No terminal-watching needed.

Trading logic: each (symbol, timeframe) combination is tracked as its own
independent paper position — e.g. RELIANCE-5minute and RELIANCE-1hour can
hold separate positions at the same time, since they follow different
signals. BUY signal -> ATM CALL, SELL signal -> ATM PUT. An opposite
signal or the underlying hitting its 1% stop closes the position.

Signal detection is event-driven, not polled: a live WebSocket feed
(live_feed.py) streams price ticks for all watchlist instruments at once,
and candle_aggregator.py builds 5min/15min/1hour/1day candles from those
ticks in memory. A signal is checked the moment each candle actually
closes — typically within a second or two — instead of waiting for a
REST poll to sweep back around to that stock. REST calls are still used
for: the one-time historical warm-up at startup (so EMAs have enough
lookback immediately), option/strike lookups when opening a position, and
periodic LTP checks on currently open positions.

Run auth.py first if your token has expired. Press Ctrl+C to stop.
"""
import csv
import json
import os
import sys
import threading
import time
from datetime import date, datetime, timedelta
from concurrent.futures import ThreadPoolExecutor

import pandas as pd
from flask import Flask, render_template_string, jsonify, request, redirect

from backtest import run_backtest, run_optimize
from candle_aggregator import CandleAggregator
from full_watchlist import FULL_WATCHLIST as WATCHLIST
from heikin_ashi import to_heikin_ashi
from live_feed import LiveFeed
from notify import send_notification
from options_lookup import get_atm_option
from strategy import add_signals
from upstox_client import get_ltp

# --- NIFTY/BANKNIFTY TradingView signal system (separate DB/tables from
# the paper-trading state above; see docs/ARCHITECTURE.md) ---
from app.api.signals import (
    get_live_signals,
    get_market_status,
    get_open_trades,
    get_signal_tape,
    get_trade_history,
    signals_bp,
)
from app.config import get_active_config, update_active_config
from app.api.webhook import webhook_bp
from app.db.seed import seed_instruments
from app.db.session import init_db
from app.worker import start_worker
from token_manager import start_token_monitor
from cache_manager import load_cache, save_cache

TIMEFRAMES = ["5minute", "15minute", "1hour", "1day"]
# Timeframes whose signal calculation runs on real Heikin Ashi candles
# instead of raw OHLC — mirrors the same change made to the "EMA/ADX
# Strategy" Pine script (confirmed by the user on 2026-09-08). Only the
# signal math (fast_ema/slow_ema/vol_spike/buy_signal/sell_signal) uses
# HA values; displayed price, option strikes, and stop-loss checks stay
# on real spot, same as the Pine script's design (see heikin_ashi.py).
HEIKIN_ASHI_TIMEFRAMES = {"15minute"}
PORT = 5050

PAPER_CAPITAL = 100000.0
RISK_PCT = 1.0
STOP_PCT = 1.0
LOG_FILE = os.path.join(os.path.dirname(__file__), "paper_trades.csv")
OPEN_POSITIONS_FILE = os.path.join(os.path.dirname(__file__), "open_positions.json")
LIVE_PNL_INTERVAL_SECONDS = 20
EXPIRY_GUARD_DAYS = 1  # force-close a position once its option is within this many days of expiry, rather than carry it into expiry week
WARM_UP_PACING_SECONDS = 0.3  # same safe pacing that avoided the Cloudflare rate-limit lockout

app = Flask(__name__)
app.register_blueprint(webhook_bp)
app.register_blueprint(signals_bp)

SYMBOL_BY_INSTRUMENT_KEY = {info["instrument_key"]: symbol for symbol, info in WATCHLIST.items()}

state_lock = threading.Lock()
state = {
    "rows": [], "last_updated": None, "event_count": 0,
    "positions": [], "cash": PAPER_CAPITAL, "trade_history": [],
    "system_error": None, "warm_up_progress": "starting...", "feed_status": [],
    "connections": {},  # conn_index -> "connected" | "reconnecting"
    "backtest": {"running": False, "progress": None, "result": None},
    "optimize": {"running": False, "progress": None, "result": None},
}
already_notified = set()
system_error_notified = False

# Owned exclusively by the single candle_aggregator worker thread (see
# candle_aggregator.py's queue-based serialization) — never mutated
# concurrently from more than one writer, so no extra lock needed for the
# writes themselves. positions IS additionally read from a second thread
# (live_pnl_updater, on its own ~20s timer) though, and Python dicts raise
# RuntimeError if mutated while something else iterates them — that
# actually happened in production (2026-09-09). positions_lock exists
# solely to make the read in push_state_snapshot() take an atomic copy
# before iterating; it's held only for that instant, never across a
# network call, so it can't become a contention point.
positions = {}       # (symbol, timeframe) -> position dict
positions_lock = threading.Lock()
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
        with positions_lock:
            positions[(symbol, tf)] = pos


def open_position(symbol: str, timeframe: str, info: dict, underlying_price: float, option_type: str, cash: float) -> dict:
    option = get_atm_option(info["fo_name"], underlying_price, option_type, instrument_type=info["instrument_type"])
    premium = get_ltp(option["instrument_key"])
    lot_size = int(float(option["lot_size"]))
    risk_amount = cash * (RISK_PCT / 100)
    lots = max(int(risk_amount / (premium * lot_size)), 1)
    stop_price_underlying = (
        underlying_price * (1 - STOP_PCT / 100) if option_type == "CE"
        else underlying_price * (1 + STOP_PCT / 100)
    )
    return {
        "symbol": symbol, "timeframe": timeframe, "option_type": option_type,
        "tradingsymbol": option["tradingsymbol"], "instrument_key": option["instrument_key"],
        "strike": option["strike"], "expiry": option["expiry"], "lot_size": lot_size, "lots": lots,
        "entry_premium": premium, "entry_underlying_price": underlying_price,
        "stop_price_underlying": stop_price_underlying,
        "entry_datetime": datetime.now().isoformat(timespec="seconds"),
        "product_type": "NRML",
    }


def close_position(position: dict, reason: str, cash: float):
    exit_premium = get_ltp(position["instrument_key"])
    qty = position["lots"] * position["lot_size"]
    pnl = (exit_premium - position["entry_premium"]) * qty
    new_cash = cash + pnl

    send_notification(
        f"PAPER {reason}",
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


def _row_from_history(symbol: str, tf: str, history: list, is_live: bool = True) -> dict:
    """
    is_live=False is used only for the initial warm-up snapshot: a
    crossover already visible in yesterday's/today's last historical bar
    is stale, already-priced-in information, not a fresh actionable
    signal — so it's never traded or shown as an active BUY/SELL until a
    bar actually closes live after the dashboard starts watching.

    For timeframes in HEIKIN_ASHI_TIMEFRAMES, the crossover/vol_spike
    signal is computed on real Heikin Ashi candles (to_heikin_ashi), but
    the displayed price/candle_time always come from the real (non-HA)
    candle — option strikes, stop-loss checks, and P&L all key off real
    spot, same reasoning as the Pine script's design.
    """
    if not history:
        return {
            "symbol": symbol, "timeframe": tf, "price": None,
            "trend": "-", "vol_spike": False, "signal": "-", "candle_time": "", "error": None,
        }
    df = pd.DataFrame(history)
    is_heikin_ashi = tf in HEIKIN_ASHI_TIMEFRAMES
    signal_df = add_signals(to_heikin_ashi(df) if is_heikin_ashi else df)
    last_signal = signal_df.iloc[-1]
    last_real = df.iloc[-1]
    trend = "BULLISH" if last_signal["fast_ema"] > last_signal["slow_ema"] else "BEARISH"
    signal = "BUY" if last_signal["buy_signal"] else ("SELL" if last_signal["sell_signal"] else "-")
    if not is_live:
        signal = "-"
    return {
        "symbol": symbol, "timeframe": (tf + " (HA)") if is_heikin_ashi else tf,
        "price": round(float(last_real["close"]), 2),
        "trend": trend, "vol_spike": bool(last_signal["vol_spike"]), "signal": signal,
        "candle_time": str(last_real["timestamp"]), "error": None,
    }


def on_bar_close(instrument_key: str, tf: str, history: list):
    """Runs on the single candle_aggregator worker thread — see its module
    docstring for why this must stay single-threaded (rate-limit safety)."""
    global cash

    symbol = SYMBOL_BY_INSTRUMENT_KEY.get(instrument_key)
    if symbol is None:
        return
    info = WATCHLIST[symbol]
    key = (symbol, tf)
    row = _row_from_history(symbol, tf, history)
    position = positions.get(key)

    if position is not None and row["price"] is not None:
        hit_stop = (
            (position["option_type"] == "CE" and row["price"] <= position["stop_price_underlying"])
            or (position["option_type"] == "PE" and row["price"] >= position["stop_price_underlying"])
        )
        opposite = (
            (position["option_type"] == "CE" and row["signal"] == "SELL")
            or (position["option_type"] == "PE" and row["signal"] == "BUY")
        )
        # Stock options only carry monthly expiries (options_lookup.py), so a BTST
        # carry is normally safe — except right before expiry, where pin risk and
        # physical-settlement/assignment risk on stock options spike. Force the
        # exit rather than let it ride into expiry week.
        expiry_guard = date.fromisoformat(position["expiry"]) <= date.today() + timedelta(days=EXPIRY_GUARD_DAYS)

        if hit_stop or opposite or expiry_guard:
            try:
                reason = "STOP" if hit_stop else ("EXPIRY-GUARD" if expiry_guard else "REVERSE-EXIT")
                cash, trade_record = close_position(position, reason, cash)
                trade_history.insert(0, trade_record)
                del trade_history[30:]
                with positions_lock:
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
                with positions_lock:
                    positions[key] = new_pos
                save_open_positions()
                send_notification(
                    f"PAPER BUY ({'CALL' if option_type == 'CE' else 'PUT'})",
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

    rows_by_key[key] = row
    push_state_snapshot()


def push_state_snapshot():
    today_str = date.today().isoformat()
    positions_display = []
    # Snapshot under the lock (fast — no network calls here), then do the
    # LTP lookups below on that copy. on_bar_close's thread can freely
    # add/remove positions the instant after this copy is taken; that's
    # fine, it'll just show up on the next snapshot a moment later. What
    # this prevents is iterating positions.items() directly while another
    # thread mutates it mid-loop (RuntimeError: dictionary changed size
    # during iteration — seen in production on 2026-09-09).
    with positions_lock:
        positions_snapshot = list(positions.items())
    for (symbol, tf), pos in positions_snapshot:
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
    whole watchlist) every ~20s for live P&L is safe and simple."""
    while True:
        time.sleep(LIVE_PNL_INTERVAL_SECONDS)
        if positions:
            push_state_snapshot()


def on_feed_status(message: str):
    global system_error_notified
    print(f"[feed] {message}")

    # message looks like "conn 0: connected (...)" or "conn 0: dropped (...), reconnecting..."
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
        send_notification("Dashboard Error", system_error, sound="Basso")
        system_error_notified = True
    elif not system_error:
        system_error_notified = False


def warm_up_and_start_feed():
    load_open_positions()
    aggregator = CandleAggregator(on_bar_close=on_bar_close)

    symbols = list(WATCHLIST.items())

    # Try loading from cache first (instant!)
    cache_data = load_cache()

    if cache_data:
        # ⚡ FAST PATH: Load from local cache (instant)
        with state_lock:
            state["warm_up_progress"] = "loading from cache..."
        push_state_snapshot()

        for i, (symbol, info) in enumerate(symbols):
            key = f"{symbol}|15minute"
            if key in cache_data:
                try:
                    history = cache_data[key]
                    rows_by_key[(symbol, "15minute")] = _row_from_history(symbol, "15minute", history, is_live=False)
                except Exception as e:
                    print(f"[cache] Error loading {symbol}: {e}")

            if (i + 1) % 10 == 0:
                with state_lock:
                    state["warm_up_progress"] = f"cache: {i + 1}/{len(symbols)} loaded"
                push_state_snapshot()

        with state_lock:
            state["warm_up_progress"] = "done — live streaming (from cache)"
    else:
        # 🔄 SLOW PATH: Fetch from API and cache
        def load_instrument(idx_symbol_info):
            i, (symbol, info) = idx_symbol_info
            aggregator.warm_up(info["instrument_key"])
            history = aggregator.get_history(info["instrument_key"], "15minute")
            rows_by_key[(symbol, "15minute")] = _row_from_history(symbol, "15minute", history, is_live=False)
            return i, symbol, history

        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(load_instrument, enumerate(symbols)))

            # Save to cache after loading
            cache_to_save = {}
            for i, symbol, history in results:
                cache_to_save[f"{symbol}|15minute"] = history
                with state_lock:
                    state["warm_up_progress"] = f"{i + 1}/{len(symbols)} instruments ({symbol})"
                push_state_snapshot()

            # Save cache in background (don't block)
            threading.Thread(target=lambda: save_cache(cache_to_save), daemon=True).start()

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
    <title>F&O Live Dashboard</title>
    <style>
        body { font-family: -apple-system, sans-serif; background: #111; color: #eee; margin: 20px; }
        .header-row { display: flex; justify-content: space-between; align-items: center; }
        h1 { font-size: 20px; }
        h2 { font-size: 15px; margin-top: 28px; color: #ccc; }
        .stop-btn { background: #d32f2f; border: 2px solid #ff1744; color: #fff; padding: 10px 18px; border-radius: 6px; font-size: 13px; font-weight: bold; cursor: pointer; transition: all 0.2s; box-shadow: 0 2px 8px rgba(255, 23, 68, 0.3); }
        .stop-btn:hover { background: #f44336; box-shadow: 0 4px 12px rgba(255, 23, 68, 0.5); transform: scale(1.05); }
        .stop-btn:active { transform: scale(0.98); }
        .meta { color: #888; margin-bottom: 10px; }
        .summary { display: flex; gap: 24px; background: #1c1c1c; padding: 12px 16px; border-radius: 8px; margin-bottom: 10px; }
        .summary div { font-size: 14px; }
        .summary b { display: block; font-size: 18px; }
        table { border-collapse: collapse; width: 100%; }
        th, td { padding: 7px 12px; text-align: left; border-bottom: 1px solid #333; font-size: 13px; }
        th { color: #aaa; text-transform: uppercase; font-size: 11px; }
        .buy { color: #4caf50; font-weight: bold; }
        .sell { color: #f44336; font-weight: bold; }
        .bullish { color: #4caf50; }
        .bearish { color: #f44336; }
        .signal-row { background: #1a2f1a; }
        .strike { color: #ffd54f; font-weight: bold; }
        .pnl-pos { color: #4caf50; font-weight: bold; }
        .pnl-neg { color: #f44336; font-weight: bold; }
        .error-banner { background: #4a1414; border: 1px solid #f44336; color: #ff8a80; padding: 12px 16px; border-radius: 8px; margin-bottom: 14px; font-size: 14px; font-weight: bold; }
        .warmup-banner { background: #1c2b3a; border: 1px solid #4a90d9; color: #9ecbff; padding: 10px 16px; border-radius: 8px; margin-bottom: 14px; font-size: 13px; }
        .signal-engine-banner { background: #1a2a1c; border: 1px solid #2f5c34; color: #a5e8ae; padding: 10px 16px; border-radius: 8px; margin-bottom: 14px; font-size: 13px; }
        .signal-engine-banner a { color: #9ecbff; font-weight: bold; text-decoration: none; margin-left: 6px; }
        .signal-engine-banner a:hover { text-decoration: underline; }
        .backtest-box { background: #1c1c1c; padding: 14px 16px; border-radius: 8px; margin-top: 28px; }
        .backtest-controls { display: flex; align-items: center; gap: 10px; }
        .backtest-controls select { background: #111; color: #eee; border: 1px solid #444; padding: 6px 10px; border-radius: 6px; font-size: 13px; }
        .run-btn { background: #14331c; border: 1px solid #4caf50; color: #a5e8ae; padding: 7px 16px; border-radius: 6px; font-size: 13px; font-weight: bold; cursor: pointer; }
        .run-btn:hover { background: #1a4224; }
        .run-btn:disabled { opacity: 0.5; cursor: not-allowed; }
        .backtest-progress { color: #9ecbff; font-size: 13px; margin-top: 10px; }
        .backtest-summary { display: flex; flex-wrap: wrap; gap: 20px; margin-top: 12px; }
        .backtest-summary div { font-size: 13px; }
        .backtest-summary b { display: block; font-size: 16px; }
        .subtabs { display: flex; gap: 8px; margin-bottom: 14px; }
        .subtab-btn { background: #111; border: 1px solid #444; color: #aaa; padding: 6px 14px; border-radius: 6px; font-size: 13px; cursor: pointer; }
        .subtab-btn.active { background: #1a3a52; border-color: #4a90d9; color: #9ecbff; }
        .optimize-note { background: #2a2410; border: 1px solid #6b5d1f; color: #d9c98a; padding: 10px 14px; border-radius: 8px; font-size: 12px; line-height: 1.6; margin-bottom: 14px; }
        .optimize-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 12px; margin-bottom: 14px; }
        .optimize-grid label { display: block; font-size: 11px; color: #888; text-transform: uppercase; margin-bottom: 4px; }
        .optimize-grid input, .optimize-grid select { width: 100%; background: #111; color: #eee; border: 1px solid #444; padding: 6px 8px; border-radius: 6px; font-size: 13px; box-sizing: border-box; }
        .range-table input { width: 80px; background: #111; color: #eee; border: 1px solid #444; padding: 5px 7px; border-radius: 6px; font-size: 13px; }
        .range-table td, .range-table th { border-bottom: none; padding: 5px 12px 5px 0; }
        .header-controls { display: flex; align-items: center; gap: 14px; }
        .conn-dot { display: inline-block; width: 9px; height: 9px; border-radius: 50%; margin-right: 6px; }
        .conn-dot.live { background: #4caf50; }
        .conn-dot.down { background: #f44336; }
        .conn-status { font-size: 12px; color: #aaa; }
    </style>
</head>
<body>
    <div class="header-row">
        <h1>F&amp;O Live Dashboard</h1>
        <div class="header-controls">
            <div class="conn-status">
                <span class="conn-dot {{ 'live' if all_connected else 'down' }}"></span>
                {% if all_connected %}Live feed connected{% elif connections %}Reconnecting...{% else %}Not connected yet{% endif %}
            </div>
            <button class="stop-btn" onclick="stopDashboard()">Stop Dashboard</button>
        </div>
    </div>
    <div class="meta">Last updated: {{ last_updated }} | Live events processed: {{ event_count }} | Page refreshes every 5s</div>

    <script>
        function stopDashboard() {
            var msg = "⚠️ STOP DASHBOARD?\n\n" +
                      "✅ All open positions will be SAVED\n" +
                      "✅ Live streaming will STOP\n" +
                      "✅ Signal detection will STOP\n\n" +
                      "Tomorrow morning, run ./morning_startup.sh to resume trading.";
            if (!confirm(msg)) {
                return;
            }
            fetch("/stop", { method: "POST" }).catch(function () {}).finally(function () {
                document.body.innerHTML = '<div style="text-align:center;margin-top:100px;"><h2>✅ Dashboard stopped cleanly</h2><p style="color:#888;">All positions saved. Restart with: <code>./morning_startup.sh</code></p></div>';
            });
        }

        function runBacktest() {
            var timeframe = document.getElementById("backtest-timeframe").value;
            var body = new URLSearchParams();
            body.set("timeframe", timeframe);
            fetch("/backtest/run", { method: "POST", body: body });
            // The 5s auto-refresh will pick up progress/results from here.
        }

        function showBacktestTab(name) {
            document.getElementById("tab-single").style.display = (name === "single") ? "" : "none";
            document.getElementById("tab-optimize").style.display = (name === "optimize") ? "" : "none";
            document.getElementById("tab-btn-single").classList.toggle("active", name === "single");
            document.getElementById("tab-btn-optimize").classList.toggle("active", name === "optimize");
            localStorage.setItem("backtestTab", name);
        }

        function countRange(min, max, step) {
            if (step <= 0 || max < min) return 0;
            return Math.floor((max - min) / step + 1e-9) + 1;
        }

        function updateComboCount() {
            var t = countRange(parseFloat(document.getElementById("opt-target-min").value), parseFloat(document.getElementById("opt-target-max").value), parseFloat(document.getElementById("opt-target-step").value));
            var s = countRange(parseFloat(document.getElementById("opt-sl-min").value), parseFloat(document.getElementById("opt-sl-max").value), parseFloat(document.getElementById("opt-sl-step").value));
            var v = countRange(parseFloat(document.getElementById("opt-vol-min").value), parseFloat(document.getElementById("opt-vol-max").value), parseFloat(document.getElementById("opt-vol-step").value));
            document.getElementById("opt-combo-count").textContent = (t * s * v) + " combinations will be tested.";
        }

        function runOptimize() {
            var body = new URLSearchParams();
            body.set("timeframe", document.getElementById("opt-timeframe").value);
            body.set("from_date", document.getElementById("opt-from").value);
            body.set("to_date", document.getElementById("opt-to").value);
            body.set("cost_pct", document.getElementById("opt-cost").value);
            body.set("min_trades", document.getElementById("opt-min-trades").value);
            body.set("target_min", document.getElementById("opt-target-min").value);
            body.set("target_max", document.getElementById("opt-target-max").value);
            body.set("target_step", document.getElementById("opt-target-step").value);
            body.set("stoploss_min", document.getElementById("opt-sl-min").value);
            body.set("stoploss_max", document.getElementById("opt-sl-max").value);
            body.set("stoploss_step", document.getElementById("opt-sl-step").value);
            body.set("volratio_min", document.getElementById("opt-vol-min").value);
            body.set("volratio_max", document.getElementById("opt-vol-max").value);
            body.set("volratio_step", document.getElementById("opt-vol-step").value);
            fetch("/backtest/optimize", { method: "POST", body: body });
            // The 5s auto-refresh will pick up progress/results from here.
        }

        document.addEventListener("DOMContentLoaded", function () {
            var savedTab = localStorage.getItem("backtestTab") || "single";
            showBacktestTab(savedTab);
            updateComboCount();
            ["opt-target-min", "opt-target-max", "opt-target-step", "opt-sl-min", "opt-sl-max", "opt-sl-step", "opt-vol-min", "opt-vol-max", "opt-vol-step"].forEach(function (id) {
                document.getElementById(id).addEventListener("input", updateComboCount);
            });
        });
    </script>

    {% if warm_up_progress != "done — live streaming" %}
    <div class="warmup-banner">Warming up historical data before live streaming starts: {{ warm_up_progress }}</div>
    {% endif %}

    {% if system_error %}
    <div class="error-banner">⚠ {{ system_error }}</div>
    {% endif %}

    <div class="signal-engine-banner">
        🎯 NIFTY/BANKNIFTY Signal Engine has its own page now — loads instantly, independent of this dashboard's warm-up.
        <a href="/signals">Open it →</a>
    </div>

    <div class="summary">
        <div>Virtual Cash<b>Rs {{ "%.2f"|format(cash) }}</b></div>
        <div>Total P&amp;L<b class="{{ 'pnl-pos' if total_pnl >= 0 else 'pnl-neg' }}">Rs {{ "%.2f"|format(total_pnl) }}</b></div>
        <div>Open Positions<b>{{ positions|length }}</b></div>
        <div>Trades Today<b>{{ trade_history|length }}</b></div>
        <div>Win Rate<b>{{ win_rate }}%</b></div>
    </div>

    <div class="backtest-box">
        <h2 style="margin-top:0;">Backtest</h2>
        <div class="subtabs">
            <button type="button" class="subtab-btn active" id="tab-btn-single" onclick="showBacktestTab('single')">Single Run</button>
            <button type="button" class="subtab-btn" id="tab-btn-optimize" onclick="showBacktestTab('optimize')">Optimize</button>
        </div>

        <div id="tab-single">
            <div class="backtest-controls">
                <select id="backtest-timeframe" {{ "disabled" if backtest.running else "" }}>
                    {% for tf in timeframes %}
                    <option value="{{ tf }}">{{ tf }}</option>
                    {% endfor %}
                </select>
                <button class="run-btn" onclick="runBacktest()" {{ "disabled" if backtest.running else "" }}>
                    {{ "Running..." if backtest.running else "Run Backtest" }}
                </button>
            </div>

            {% if backtest.running and backtest.progress %}
            <div class="backtest-progress">Testing: {{ backtest.progress }}</div>
            {% endif %}

            {% if backtest.result %}
                {% if backtest.result.error %}
                <div class="backtest-progress" style="color:#ff8a80;">Error: {{ backtest.result.error }}</div>
                {% elif backtest.result.summary %}
                {% set s = backtest.result.summary %}
                <div class="backtest-summary">
                    <div>Timeframe<b>{{ backtest.result.timeframe }}</b></div>
                    <div>Total Trades<b>{{ s.total_trades }}</b></div>
                    <div>Win Rate<b>{{ s.win_rate }}%</b></div>
                    <div>Total P&amp;L<b class="{{ 'pnl-pos' if s.total_pnl >= 0 else 'pnl-neg' }}">Rs {{ "%.2f"|format(s.total_pnl) }}</b></div>
                    <div>Profit Factor<b>{{ s.profit_factor if s.profit_factor is not none else "inf" }}</b></div>
                    <div>Avg Win<b class="pnl-pos">{{ "Rs %.2f"|format(s.avg_win) if s.avg_win is not none else "-" }}</b></div>
                    <div>Avg Loss<b class="pnl-neg">{{ "Rs %.2f"|format(s.avg_loss) if s.avg_loss is not none else "-" }}</b></div>
                    <div>Largest Win<b class="pnl-pos">Rs {{ "%.2f"|format(s.largest_win) }}</b></div>
                    <div>Largest Loss<b class="pnl-neg">Rs {{ "%.2f"|format(s.largest_loss) }}</b></div>
                </div>
                {% else %}
                <div class="backtest-progress">No trades were generated for {{ backtest.result.timeframe }} in this window.</div>
                {% endif %}
            {% endif %}
        </div>

        <div id="tab-optimize" style="display:none;">
            <div class="optimize-note">
                This tries every combination of Target %, Stop-loss %, and Volume-ratio threshold in the
                ranges below against real historical data for your chosen date range, and shows which
                combinations actually produced the best net return. It can't guarantee future results —
                markets change — but it's grounded in what actually happened, not a guess. Combos with
                very few trades are unreliable, so use the minimum-trades filter to hide those. Every
                trade's return has the round-trip cost % below subtracted as an approximate options
                trading-friction estimate (brokerage + STT + exchange charges) — not the equity-delivery
                cost formula, since this trades options. Results are sorted by Total Return, not win
                rate — a high win rate with a small edge can still be a net loser after costs.
            </div>

            <div class="optimize-grid">
                <div>
                    <label>Timeframe</label>
                    <select id="opt-timeframe">
                        {% for tf in timeframes %}
                        <option value="{{ tf }}">{{ tf }}</option>
                        {% endfor %}
                    </select>
                </div>
                <div>
                    <label>From</label>
                    <input type="date" id="opt-from" value="{{ today }}">
                </div>
                <div>
                    <label>To</label>
                    <input type="date" id="opt-to" value="{{ today }}">
                </div>
                <div>
                    <label>Cost % (round-trip)</label>
                    <input type="number" id="opt-cost" value="0.25" step="0.05" min="0">
                </div>
                <div>
                    <label>Min trades (filter)</label>
                    <input type="number" id="opt-min-trades" value="5" step="1" min="1">
                </div>
            </div>

            <table class="range-table">
                <tr><th></th><th>Min</th><th>Max</th><th>Step</th></tr>
                <tr>
                    <td>Target %</td>
                    <td><input type="number" id="opt-target-min" value="2" step="0.5"></td>
                    <td><input type="number" id="opt-target-max" value="8" step="0.5"></td>
                    <td><input type="number" id="opt-target-step" value="1" step="0.5"></td>
                </tr>
                <tr>
                    <td>Stop-loss %</td>
                    <td><input type="number" id="opt-sl-min" value="1" step="0.5"></td>
                    <td><input type="number" id="opt-sl-max" value="4" step="0.5"></td>
                    <td><input type="number" id="opt-sl-step" value="0.5" step="0.5"></td>
                </tr>
                <tr>
                    <td>Vol Ratio threshold</td>
                    <td><input type="number" id="opt-vol-min" value="0.5" step="0.5"></td>
                    <td><input type="number" id="opt-vol-max" value="3" step="0.5"></td>
                    <td><input type="number" id="opt-vol-step" value="0.5" step="0.5"></td>
                </tr>
            </table>

            <div class="backtest-progress" id="opt-combo-count"></div>

            <div class="backtest-controls" style="margin-top:10px;">
                <button class="run-btn" onclick="runOptimize()" id="opt-run-btn" {{ "disabled" if optimize.running else "" }}>
                    {{ "Running..." if optimize.running else "Run Optimize" }}
                </button>
            </div>

            {% if optimize.running and optimize.progress %}
            <div class="backtest-progress">{{ optimize.progress }}</div>
            {% endif %}

            {% if optimize.result %}
                {% if optimize.result.error %}
                <div class="backtest-progress" style="color:#ff8a80;">Error: {{ optimize.result.error }}</div>
                {% elif optimize.result.results %}
                <div class="backtest-progress">
                    {{ optimize.result.combinations_kept }} of {{ optimize.result.combinations_tested }} combinations
                    met the minimum-trades filter | {{ optimize.result.timeframe }} | {{ optimize.result.from_date }} to {{ optimize.result.to_date }}
                </div>
                <table style="margin-top:10px;">
                    <tr>
                        <th>Target %</th><th>Stop-loss %</th><th>Vol Ratio</th><th>Trades</th>
                        <th>Win Rate</th><th>Total Return</th><th>Avg Return/Trade</th>
                    </tr>
                    {% for r in optimize.result.results[:30] %}
                    <tr>
                        <td>{{ r.target_pct }}%</td>
                        <td>{{ r.stoploss_pct }}%</td>
                        <td>{{ r.vol_ratio }}</td>
                        <td>{{ r.trades }}</td>
                        <td>{{ r.win_rate }}%</td>
                        <td class="{{ 'pnl-pos' if r.total_return_pct >= 0 else 'pnl-neg' }}">{{ r.total_return_pct }}%</td>
                        <td class="{{ 'pnl-pos' if r.avg_return_pct >= 0 else 'pnl-neg' }}">{{ r.avg_return_pct }}%</td>
                    </tr>
                    {% endfor %}
                </table>
                {% else %}
                <div class="backtest-progress">No combinations met the minimum-trades filter — try lowering it or widening the ranges.</div>
                {% endif %}
            {% endif %}
        </div>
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
        <tr><th>Symbol</th><th>Timeframe</th><th>Signal</th><th>Underlying Price</th></tr>
        {% for r in signals %}
        <tr class="signal-row">
            <td>{{ r.symbol }}</td>
            <td>{{ r.timeframe }}</td>
            <td class="{{ 'buy' if r.signal == 'BUY' else 'sell' }}">{{ r.signal }}</td>
            <td>{{ r.price }}</td>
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

    <h2>Everything Else ({{ quiet|length }})</h2>
    <table>
        <tr><th>Symbol</th><th>Timeframe</th><th>Price</th><th>Trend</th><th>Vol Spike</th></tr>
        {% for r in quiet %}
        <tr>
            <td>{{ r.symbol }}</td>
            <td>{{ r.timeframe }}</td>
            <td>{{ r.price if r.price is not none else (r.error or "-") }}</td>
            <td class="{{ 'bullish' if r.trend == 'BULLISH' else ('bearish' if r.trend == 'BEARISH' else '') }}">{{ r.trend }}</td>
            <td>{{ "Yes" if r.vol_spike else "No" }}</td>
        </tr>
        {% endfor %}
    </table>
</body>
</html>
"""


SIGNALS_PAGE_TEMPLATE = """
<!DOCTYPE html>
<html>
<head>
    <meta http-equiv="refresh" content="5">
    <title>NIFTY/BANKNIFTY Signal Engine</title>
    <style>
        body { font-family: -apple-system, sans-serif; background: #111; color: #eee; margin: 20px; }
        .header-row { display: flex; justify-content: space-between; align-items: center; }
        h1 { font-size: 20px; }
        h3 { font-size: 13px; margin: 16px 0 8px; }
        .back-link { color: #9ecbff; text-decoration: none; font-size: 13px; }
        .back-link:hover { text-decoration: underline; }
        .meta { color: #888; margin-bottom: 14px; font-size: 13px; }
        table { border-collapse: collapse; width: 100%; }
        th, td { padding: 7px 12px; text-align: left; border-bottom: 1px solid #333; font-size: 13px; }
        th { color: #aaa; text-transform: uppercase; font-size: 11px; }
        .buy { color: #4caf50; font-weight: bold; }
        .sell { color: #f44336; font-weight: bold; }
        .market-status-row { display: flex; gap: 14px; flex-wrap: wrap; margin-bottom: 8px; }
        .market-card { background: #1c2228; border: 1px solid #333; border-radius: 8px; padding: 12px 18px; min-width: 160px; }
        .market-card .symbol { font-size: 13px; color: #9ecbff; font-weight: bold; letter-spacing: 0.5px; }
        .market-card .price { font-size: 22px; font-weight: bold; margin: 4px 0; }
        .market-card .state-badge { display: inline-block; padding: 2px 10px; border-radius: 12px; font-size: 11px; font-weight: bold; text-transform: uppercase; }
        .state-badge.buy-ish { background: #14331c; color: #a5e8ae; }
        .state-badge.sell-ish { background: #3a1414; color: #ff9e9e; }
        .state-badge.pre-ish { background: #3a3214; color: #ffe17a; }
        .state-badge.neutral { background: #2a2a2a; color: #999; }
        .market-card .score-line { font-size: 11px; color: #888; margin-top: 4px; }
        .no-data { color: #666; font-style: italic; padding: 10px 0; }
        .tape-row td { font-family: -apple-system, monospace; }
        .bar-early { color: #ffd54f; font-size: 10px; border: 1px solid #6b5d1f; border-radius: 4px; padding: 1px 5px; }
        .bar-confirmed { color: #a5e8ae; font-size: 10px; border: 1px solid #2f5c34; border-radius: 4px; padding: 1px 5px; }
        .mode-badge { display: inline-block; padding: 3px 12px; border-radius: 12px; font-size: 12px; font-weight: bold; letter-spacing: 0.5px; margin-left: 10px; }
        .mode-badge.live { background: #4a1414; border: 1px solid #f44336; color: #ff8a80; }
        .mode-badge.paper { background: #14331c; border: 1px solid #4caf50; color: #a5e8ae; }
        .settings-box { background: #1c1c1c; padding: 14px 16px; border-radius: 8px; margin-top: 24px; max-width: 480px; }
        .settings-box label { display: block; font-size: 11px; color: #888; text-transform: uppercase; margin-bottom: 4px; margin-top: 10px; }
        .settings-box select, .settings-box input { background: #111; color: #eee; border: 1px solid #444; padding: 6px 10px; border-radius: 6px; font-size: 13px; width: 100%; box-sizing: border-box; }
        .settings-box button { background: #14331c; border: 1px solid #4caf50; color: #a5e8ae; padding: 7px 16px; border-radius: 6px; font-size: 13px; font-weight: bold; cursor: pointer; margin-top: 14px; }
        .settings-box button:hover { background: #1a4224; }
        .saved-note { color: #a5e8ae; font-size: 12px; margin-top: 8px; }
    </style>
</head>
<body>
    <div class="header-row">
        <h1>🎯 NIFTY / BANKNIFTY Signal Engine <span class="mode-badge {{ 'live' if is_live else 'paper' }}">{{ 'LIVE TRADING' if is_live else 'PAPER MODE' }}</span></h1>
        <a class="back-link" href="/">← F&amp;O Dashboard</a>
    </div>
    <div class="meta">Last updated: {{ last_updated }} | Page refreshes every 5s | Independent of the main dashboard — always loads instantly</div>

    <div class="market-status-row">
        {% for m in market_status %}
        <div class="market-card">
            <div class="symbol">{{ m.instrument }} <span style="color:#666;font-weight:normal;font-size:11px;">· {{ m.source }}</span></div>
            {% if m.has_data %}
            <div class="price">{{ m.price if m.price is not none else "—" }}</div>
            <span class="state-badge {{ 'buy-ish' if m.direction == 'BUY' else ('sell-ish' if m.direction == 'SELL' else 'neutral') }}">{{ m.state }}</span>
            <div class="score-line">Score: {{ m.score if m.score is not none else "—" }}/100 | Updated: {{ m.updated_at[11:19] if m.updated_at else "—" }}</div>
            {% else %}
            <div class="price">—</div>
            <span class="state-badge neutral">NO DATA YET</span>
            <div class="score-line">Waiting on the first signal from TradingView</div>
            {% endif %}
        </div>
        {% endfor %}
    </div>

    <h3 style="color:#9ecbff;">Live Signals ({{ confirmed_signals|length }})</h3>
    {% if confirmed_signals %}
    <table>
        <tr><th>Instrument</th><th>Source</th><th>TF</th><th>State</th><th>Score</th><th>Entry</th><th>SL</th><th>TP1</th><th>TP2</th><th>TP3</th><th>R:R</th><th>Bar</th></tr>
        {% for s in confirmed_signals %}
        <tr>
            <td>{{ s.instrument }}</td>
            <td style="color:#888;">{{ s.source }}</td>
            <td>{{ s.timeframe }}</td>
            <td class="{{ 'buy' if s.direction == 'BUY' else 'sell' }}">{{ s.state }}</td>
            <td>{{ s.score if s.score is not none else "—" }}</td>
            <td>{{ s.entry if s.entry is not none else "—" }}</td>
            <td>{{ s.stop_loss if s.stop_loss is not none else "—" }}</td>
            <td>{{ s.target_1 if s.target_1 is not none else "—" }}</td>
            <td>{{ s.target_2 if s.target_2 is not none else "—" }}</td>
            <td>{{ s.target_3 if s.target_3 is not none else "—" }}</td>
            <td>{{ s.risk_reward if s.risk_reward is not none else "—" }}</td>
            <td><span class="{{ 'bar-confirmed' if s.bar_status == 'CONFIRMED' else 'bar-early' }}">{{ s.bar_status }}</span></td>
        </tr>
        {% endfor %}
    </table>
    {% else %}
    <div class="no-data">No confirmed BUY/SELL active right now.</div>
    {% endif %}

    <h3 style="color:#ffe17a;">Pre-Signals ({{ pre_signals|length }})</h3>
    {% if pre_signals %}
    <table>
        <tr><th>Instrument</th><th>Source</th><th>TF</th><th>Setup</th><th>Score</th><th>Reason</th><th>Bar</th></tr>
        {% for s in pre_signals %}
        <tr>
            <td>{{ s.instrument }}</td>
            <td style="color:#888;">{{ s.source }}</td>
            <td>{{ s.timeframe }}</td>
            <td class="{{ 'buy' if s.direction == 'BUY' else 'sell' }}">{{ s.state }}</td>
            <td>{{ s.score if s.score is not none else "—" }}</td>
            <td style="color:#999;">{{ s.reason or "—" }}</td>
            <td><span class="bar-early">{{ s.bar_status }}</span></td>
        </tr>
        {% endfor %}
    </table>
    {% else %}
    <div class="no-data">No setups developing right now.</div>
    {% endif %}

    <h3 style="color:#4caf50;">Open Option Positions ({{ open_trades|length }})</h3>
    {% if open_trades %}
    <div style="margin-bottom: 8px;">
        <form method="POST" action="/api/trades/exit-all" style="display:inline;" onsubmit="return confirm('Square off ALL open positions immediately?');">
            <button type="submit" style="background:#5a1414;border:1px solid #f44336;color:#ff8a80;padding:5px 12px;border-radius:4px;font-weight:bold;cursor:pointer;">⚠️ Emergency Exit All Positions</button>
        </form>
    </div>
    <table>
        <tr><th>Symbol</th><th>Option</th><th>Strike</th><th>Product</th><th>Lots</th><th>Qty</th><th>Entry Premium</th><th>Current LTP</th><th>Live P&amp;L</th><th>Mode</th><th>Action</th></tr>
        {% for t in open_trades %}
        <tr>
            <td style="font-weight:bold;">{{ t.tradingsymbol }}</td>
            <td class="{{ 'buy' if t.option_type == 'CE' else 'sell' }}">{{ t.option_type }}</td>
            <td>{{ t.strike }}</td>
            <td>{{ t.product or "NRML" }}</td>
            <td>{{ t.lots }}</td>
            <td>{{ t.quantity }}</td>
            <td>Rs {{ "%.2f"|format(t.entry_premium) }}</td>
            <td>Rs {{ "%.2f"|format(t.current_premium) }}</td>
            <td style="font-weight:bold;" class="{{ 'buy' if t.live_pnl >= 0 else 'sell' }}">Rs {{ "%+,.2f"|format(t.live_pnl) }}</td>
            <td><span class="mode-badge {{ 'live' if t.mode == 'LIVE' else 'paper' }}">{{ t.mode }}</span></td>
            <td>
                <form method="POST" action="/api/trades/{{ t.id }}/exit" style="display:inline;">
                    <button type="submit" style="background:#333;border:1px solid #666;color:#eee;padding:3px 8px;border-radius:4px;cursor:pointer;font-size:11px;">Square Off</button>
                </form>
            </td>
        </tr>
        {% endfor %}
    </table>
    {% else %}
    <div class="no-data">No open option positions active right now.</div>
    {% endif %}

    <h3 style="color:#aaa;">Signal Tape (last {{ signal_tape|length }})</h3>
    {% if signal_tape %}
    <table>
        <tr><th>Time</th><th>Source</th><th>Signal ID</th><th>Event</th><th>Price</th></tr>
        {% for e in signal_tape %}
        <tr class="tape-row">
            <td>{{ e.timestamp[11:19] if e.timestamp else "—" }}</td>
            <td style="color:#888;">{{ e.source }}</td>
            <td style="color:#888;">{{ e.signal_id }}</td>
            <td class="{{ 'buy' if 'BUY' in e.event_type else ('sell' if 'SELL' in e.event_type else '') }}">{{ e.event_type }}</td>
            <td>{{ e.price if e.price is not none else "—" }}</td>
        </tr>
        {% endfor %}
    </table>
    {% else %}
    <div class="no-data">Nothing logged yet — waiting on your first real TradingView alert.</div>
    {% endif %}

    <div style="display:flex;gap:20px;flex-wrap:wrap;">
        <div class="settings-box" style="flex:1;min-width:280px;">
            <h3 style="margin-top:0;color:#eee;">Position Sizing</h3>
            <form method="POST" action="/settings/lot-size">
                <label>Sizing method</label>
                <select name="sizing_method">
                    <option value="FIXED" {{ "selected" if risk.sizing_method == "FIXED" else "" }}>Fixed lots (always buy exactly this many)</option>
                    <option value="RISK_BASED" {{ "selected" if risk.sizing_method == "RISK_BASED" else "" }}>Risk-based (capital × risk% ÷ premium, min 1 lot)</option>
                </select>
                <label>Fixed lots (used when method = Fixed)</label>
                <input type="number" name="fixed_lots" value="{{ risk.fixed_lots }}" min="1" step="1">
                <button type="submit">Save</button>
            </form>
            {% if lot_saved %}<div class="saved-note">✓ Saved — takes effect on the next signal.</div>{% endif %}
            <div style="color:#666;font-size:11px;margin-top:12px;">
                Currently: {{ risk.fixed_lots }} lot{{ "s" if risk.fixed_lots != 1 else "" }} per trade (NIFTY = {{ risk.fixed_lots * 65 }} units, BANKNIFTY = {{ risk.fixed_lots * 30 }} units) when method is Fixed.
            </div>
        </div>

        <div class="settings-box" style="flex:1;min-width:280px;">
            <h3 style="margin-top:0;color:#eee;">Execution Mode</h3>
            <form method="POST" action="/settings/trading-mode">
                <label>Trading Mode</label>
                <select name="trading_mode">
                    <option value="PAPER" {{ "selected" if not is_live else "" }}>PAPER (Simulated fills, safe testing)</option>
                    <option value="LIVE" {{ "selected" if is_live else "" }}>LIVE (Real automated Upstox orders)</option>
                </select>
                <button type="submit">Switch Mode</button>
            </form>
            {% if mode_saved %}<div class="saved-note">✓ Mode updated successfully.</div>{% endif %}
            <div style="color:#888;font-size:11px;margin-top:12px;">
                Note: LIVE mode requires LIVE_TRADING_ENABLED=true in .env AND trading_mode: LIVE. Both must match.
            </div>
        </div>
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
        backtest_state = dict(state["backtest"])
        optimize_state = dict(state["optimize"])

    signals = [r for r in rows if r["signal"] in ("BUY", "SELL")]
    quiet = [r for r in rows if r["signal"] not in ("BUY", "SELL")]

    total_pnl = cash_snapshot - PAPER_CAPITAL
    closed_wins = sum(1 for t in trade_history_snapshot if t["pnl"] >= 0)
    win_rate = round((closed_wins / len(trade_history_snapshot)) * 100, 1) if trade_history_snapshot else 0

    all_connected = bool(connections) and all(v == "connected" for v in connections.values())
    today_str = datetime.now().strftime("%Y-%m-%d")

    return render_template_string(
        PAGE_TEMPLATE, signals=signals, quiet=quiet, last_updated=last_updated,
        event_count=event_count, positions=positions_display,
        cash=cash_snapshot, total_pnl=total_pnl, trade_history=trade_history_snapshot, win_rate=win_rate,
        system_error=system_error, warm_up_progress=warm_up_progress,
        connections=connections, all_connected=all_connected,
        timeframes=TIMEFRAMES, backtest=backtest_state, optimize=optimize_state, today=today_str,
    )


@app.route("/signals")
def signals_page():
    """The NIFTY/BANKNIFTY Signal Engine's own page — reads only
    signal_system.db, has no dependency on the full-watchlist paper
    trader's warm-up/live-feed state, and so always loads instantly
    regardless of what that system is doing."""
    market_status = get_market_status()
    live_signals = get_live_signals()
    pre_signals = [s for s in live_signals if s["state"] in ("PRE_BUY", "PRE_SELL")]
    confirmed_signals = [s for s in live_signals if s["state"] not in ("PRE_BUY", "PRE_SELL")]
    signal_tape = get_signal_tape(limit=50)
    open_trades = get_open_trades()
    trade_history = get_trade_history(limit=10)
    cfg = get_active_config()
    live_env = os.environ.get("LIVE_TRADING_ENABLED", "false").strip().lower() == "true"
    is_live = live_env and cfg.get("trading_mode") == "LIVE"

    return render_template_string(
        SIGNALS_PAGE_TEMPLATE,
        market_status=market_status, pre_signals=pre_signals,
        confirmed_signals=confirmed_signals, signal_tape=signal_tape,
        open_trades=open_trades, trade_history=trade_history,
        last_updated=datetime.now().strftime("%H:%M:%S"),
        risk=cfg["risk"], is_live=is_live,
        lot_saved=request.args.get("saved") == "1",
        mode_saved=request.args.get("mode_saved") == "1",
    )


@app.route("/settings/lot-size", methods=["POST"])
def update_lot_size():
    """The one place lot-size/sizing-method changes go through — always
    an explicit form submit, never automatic."""
    risk = dict(get_active_config()["risk"])
    method = request.form.get("sizing_method", "FIXED")
    if method not in ("FIXED", "RISK_BASED"):
        method = "FIXED"
    risk["sizing_method"] = method
    try:
        risk["fixed_lots"] = max(int(request.form.get("fixed_lots", 1)), 1)
    except ValueError:
        risk["fixed_lots"] = 1
    update_active_config({"risk": risk})
    return redirect("/signals?saved=1")


@app.route("/settings/trading-mode", methods=["POST"])
def update_trading_mode():
    """Toggles active trading mode between PAPER and LIVE in database config."""
    mode = request.form.get("trading_mode", "PAPER")
    if mode not in ("PAPER", "LIVE"):
        mode = "PAPER"
    update_active_config({"trading_mode": mode})
    return redirect("/signals?mode_saved=1")


def _run_backtest_background(timeframe: str):
    def on_progress(done, total, symbol):
        with state_lock:
            state["backtest"]["progress"] = f"{done}/{total} ({symbol})"

    try:
        result = run_backtest(timeframe, on_progress=on_progress)
        with state_lock:
            state["backtest"]["result"] = result
    except Exception as e:
        with state_lock:
            state["backtest"]["result"] = {"timeframe": timeframe, "trades": [], "summary": None, "error": str(e)[:200]}
    finally:
        with state_lock:
            state["backtest"]["running"] = False
            state["backtest"]["progress"] = None


@app.route("/backtest/run", methods=["POST"])
def backtest_run():
    timeframe = request.form.get("timeframe", "5minute")
    if timeframe not in TIMEFRAMES:
        return jsonify({"status": "error", "message": "invalid timeframe"}), 400

    with state_lock:
        if state["backtest"]["running"]:
            return jsonify({"status": "already_running"})
        state["backtest"] = {"running": True, "progress": "starting...", "result": None}

    threading.Thread(target=_run_backtest_background, args=(timeframe,), daemon=True).start()
    return jsonify({"status": "started"})


def _run_optimize_background(kwargs: dict):
    def on_progress(phase, done, total, label):
        with state_lock:
            phase_label = "Fetching historical data" if phase == "fetch" else "Testing combinations"
            state["optimize"]["progress"] = f"{phase_label}: {done}/{total} ({label})"

    try:
        result = run_optimize(on_progress=on_progress, **kwargs)
        with state_lock:
            state["optimize"]["result"] = result
    except Exception as e:
        with state_lock:
            state["optimize"]["result"] = {"error": str(e)[:300]}
    finally:
        with state_lock:
            state["optimize"]["running"] = False
            state["optimize"]["progress"] = None


@app.route("/backtest/optimize", methods=["POST"])
def backtest_optimize():
    f = request.form
    try:
        timeframe = f.get("timeframe", "5minute")
        if timeframe not in TIMEFRAMES:
            raise ValueError("invalid timeframe")
        kwargs = {
            "timeframe": timeframe,
            "from_date": f["from_date"], "to_date": f["to_date"],
            "cost_pct": float(f.get("cost_pct", 0.25)),
            "target_range": (float(f["target_min"]), float(f["target_max"]), float(f["target_step"])),
            "stoploss_range": (float(f["stoploss_min"]), float(f["stoploss_max"]), float(f["stoploss_step"])),
            "volratio_range": (float(f["volratio_min"]), float(f["volratio_max"]), float(f["volratio_step"])),
            "min_trades": int(f.get("min_trades", 5)),
        }
    except (KeyError, ValueError) as e:
        return jsonify({"status": "error", "message": f"invalid input: {e}"}), 400

    with state_lock:
        if state["optimize"]["running"]:
            return jsonify({"status": "already_running"})
        state["optimize"] = {"running": True, "progress": "starting...", "result": None}

    threading.Thread(target=_run_optimize_background, args=(kwargs,), daemon=True).start()
    return jsonify({"status": "started"})


@app.route("/stop", methods=["POST"])
def stop():
    def shutdown():
        print("\n[SHUTDOWN] Stopping dashboard...")
        print("[SHUTDOWN] Saving open positions...")
        save_open_positions()
        print("[SHUTDOWN] Flushing logs...")
        sys.stdout.flush()
        sys.stderr.flush()
        time.sleep(1)
        print("[SHUTDOWN] Dashboard stopped cleanly ✅")
        os._exit(0)

    threading.Thread(target=shutdown, daemon=True).start()
    return jsonify({"status": "stopping", "message": "Dashboard is shutting down. Saving state..."})


if __name__ == "__main__":
    init_db()
    seed_instruments()
    start_worker()
    start_token_monitor()
    threading.Thread(target=warm_up_and_start_feed, daemon=True).start()
    threading.Thread(target=live_pnl_updater, daemon=True).start()
    print(f"Dashboard running at http://127.0.0.1:{PORT}  (Ctrl+C to stop)")
    app.run(host="127.0.0.1", port=PORT, debug=False)

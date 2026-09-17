"""
Read-only signal APIs (architecture doc section 52). Live dashboard
sections in web_dashboard.py will call these same query functions
directly (same process, no need to HTTP-call itself) — this Blueprint
exists so the endpoints are also reachable externally/for testing.

Every signal carries a `source` (which Pine script/strategy produced it —
see Signal.source in app/db/models.py), so results here are always safe
to mix across multiple independent strategies feeding the same
instrument without their signals being confused for each other.
"""
from flask import Blueprint, jsonify, request

from app.db.models import Instrument, Signal, SignalEvent, Trade
from app.db.session import get_session
from upstox_client import get_ltp

signals_bp = Blueprint("signals", __name__, url_prefix="/api")

_ACTIVE_STATES = {
    "PRE_BUY", "PRE_SELL", "BUY_CONFIRMED", "SELL_CONFIRMED",
    "TRADE_ACTIVE", "TP1", "TP2", "TRAILING_STOP",
}
_DEFAULT_SOURCE = "nifty_banknifty_engine"


def _signal_to_dict(s: Signal) -> dict:
    return {
        "signal_id": s.signal_id, "instrument": s.instrument, "source": s.source,
        "timeframe": s.timeframe,
        "direction": s.direction, "state": s.state, "bar_status": s.bar_status,
        "score": s.score, "score_breakdown": s.score_breakdown, "reason": s.reason,
        "entry": s.entry, "stop_loss": s.stop_loss,
        "target_1": s.target_1, "target_2": s.target_2, "target_3": s.target_3,
        "risk_reward": s.risk_reward,
        "created_at": s.created_at.isoformat() if s.created_at else None,
        "updated_at": s.updated_at.isoformat() if s.updated_at else None,
    }


def get_live_signals() -> list[dict]:
    with get_session() as session:
        rows = session.query(Signal).filter(Signal.state.in_(_ACTIVE_STATES)).order_by(Signal.updated_at.desc()).all()
        return [_signal_to_dict(s) for s in rows]


def get_signal_history(limit: int = 100) -> list[dict]:
    with get_session() as session:
        rows = session.query(Signal).order_by(Signal.created_at.desc()).limit(limit).all()
        return [_signal_to_dict(s) for s in rows]


def get_signal_tape(limit: int = 50) -> list[dict]:
    with get_session() as session:
        rows = (
            session.query(SignalEvent, Signal.source)
            .join(Signal, Signal.signal_id == SignalEvent.signal_id)
            .order_by(SignalEvent.timestamp.desc())
            .limit(limit)
            .all()
        )
        return [{
            "signal_id": e.signal_id, "source": source, "event_type": e.event_type,
            "price": e.price, "timestamp": e.timestamp.isoformat() if e.timestamp else None,
        } for e, source in rows]


def get_market_status() -> list[dict]:
    """One row per (instrument, source) combo — the most recent Signal
    seen for it (any state), or a clear 'no data yet' placeholder.
    Every active instrument always shows a baseline card for the default
    engine even before its first signal; additional strategies (a second
    source) get their own card automatically the moment they've ever sent
    anything, so adding a new Pine script never requires a dashboard code
    change. Deliberately NOT a live spot-price feed (that's
    market_snapshots, not yet populated — see architecture doc's open
    items) — it's "what's the last thing this strategy said about this
    instrument," honest about what data actually exists."""
    with get_session() as session:
        instruments = session.query(Instrument).filter(Instrument.is_active == True).all()  # noqa: E712
        combos = {(i.symbol, _DEFAULT_SOURCE) for i in instruments}
        for row in session.query(Signal.instrument, Signal.source).distinct():
            combos.add((row.instrument, row.source))

        out = []
        for instrument, source in sorted(combos):
            last = (
                session.query(Signal)
                .filter(Signal.instrument == instrument)
                .filter(Signal.source == source)
                .order_by(Signal.updated_at.desc())
                .first()
            )
            if last is None:
                out.append({
                    "instrument": instrument, "source": source, "has_data": False,
                    "price": None, "direction": None, "state": None,
                    "score": None, "updated_at": None,
                })
            else:
                out.append({
                    "instrument": instrument, "source": source, "has_data": True,
                    "price": last.price_at_signal, "direction": last.direction,
                    "state": last.state, "score": last.score,
                    "updated_at": last.updated_at.isoformat() if last.updated_at else None,
                })
        return out


@signals_bp.route("/signals/live")
def live():
    return jsonify(get_live_signals())


@signals_bp.route("/signals/history")
def history():
    return jsonify(get_signal_history())


@signals_bp.route("/signals/<signal_id>")
def one(signal_id):
    with get_session() as session:
        s = session.get(Signal, signal_id)
        if s is None:
            return jsonify({"status": "error", "message": "not found"}), 404
        return jsonify(_signal_to_dict(s))


@signals_bp.route("/market-status")
def market_status():
    return jsonify(get_market_status())


@signals_bp.route("/instruments")
def instruments():
    with get_session() as session:
        rows = session.query(Instrument).all()
        return jsonify([{
            "symbol": i.symbol, "exchange": i.exchange, "lot_size": i.lot_size,
            "strike_step": i.strike_step, "is_active": i.is_active,
        } for i in rows])


def get_open_trades() -> list[dict]:
    with get_session() as session:
        rows = session.query(Trade).filter(Trade.exit_time.is_(None)).order_by(Trade.entry_time.desc()).all()
        out = []
        for t in rows:
            cur_price = t.entry_premium or 0.0
            if t.instrument_key:
                try:
                    cur_price = get_ltp(t.instrument_key)
                except Exception:
                    pass
            qty = t.quantity or ((t.lots or 1) * 1)
            live_pnl = (cur_price - (t.entry_premium or 0.0)) * qty
            out.append({
                "id": t.id,
                "signal_id": t.signal_id,
                "tradingsymbol": t.tradingsymbol,
                "instrument_key": t.instrument_key,
                "option_type": t.option_type,
                "strike": t.strike,
                "lots": t.lots,
                "quantity": qty,
                "product": t.product,
                "entry_premium": t.entry_premium,
                "current_premium": cur_price,
                "live_pnl": round(live_pnl, 2),
                "mode": t.mode,
                "entry_time": t.entry_time.isoformat() if t.entry_time else None,
            })
        return out


def get_trade_history(limit: int = 50) -> list[dict]:
    with get_session() as session:
        rows = session.query(Trade).filter(Trade.exit_time.isnot(None)).order_by(Trade.exit_time.desc()).limit(limit).all()
        return [{
            "id": t.id,
            "signal_id": t.signal_id,
            "tradingsymbol": t.tradingsymbol,
            "option_type": t.option_type,
            "strike": t.strike,
            "lots": t.lots,
            "quantity": t.quantity,
            "product": t.product,
            "entry_premium": t.entry_premium,
            "exit_premium": t.exit_premium,
            "exit_reason": t.exit_reason,
            "pnl": t.pnl,
            "mode": t.mode,
            "entry_time": t.entry_time.isoformat() if t.entry_time else None,
            "exit_time": t.exit_time.isoformat() if t.exit_time else None,
        } for t in rows]


@signals_bp.route("/trades/open")
def open_trades_route():
    return jsonify(get_open_trades())


@signals_bp.route("/trades/history")
def trade_history_route():
    return jsonify(get_trade_history())


@signals_bp.route("/trades/<int:trade_id>/exit", methods=["POST"])
def manual_exit_trade(trade_id: int):
    from app.engine.broker_execution import execute_exit
    with get_session() as session:
        t = session.get(Trade, trade_id)
        if not t or t.exit_time is not None:
            return jsonify({"status": "error", "message": "trade not found or already closed"}), 404
        signal_id = t.signal_id

    results = execute_exit(signal_id=signal_id, reason="MANUAL_EXIT")
    return jsonify({"status": "ok", "results": results})


@signals_bp.route("/trades/exit-all", methods=["POST"])
def emergency_exit_all():
    from app.engine.broker_execution import execute_exit
    results_nifty = execute_exit(instrument="NIFTY", reason="EMERGENCY_EXIT_ALL")
    results_bnifty = execute_exit(instrument="BANKNIFTY", reason="EMERGENCY_EXIT_ALL")
    return jsonify({"status": "ok", "results": results_nifty + results_bnifty})


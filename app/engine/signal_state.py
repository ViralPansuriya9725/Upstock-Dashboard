"""
Maps a webhook event (the wire vocabulary in architecture doc section 32)
to this system's internal Signal.state (section 36's state machine) and
applies the transition. Kept as its own small module so Phase 3's risk
engine / strike selector can hook in after a transition without this
file growing into a dumping ground.
"""
from datetime import datetime, timezone

from app.db.models import Signal, SignalEvent

EVENT_TO_STATE = {
    "PRE_BUY": "PRE_BUY",
    "PRE_SELL": "PRE_SELL",
    "BUY": "BUY_CONFIRMED",
    "SELL": "SELL_CONFIRMED",
    "TARGET_1": "TP1",
    "TARGET_2": "TP2",
    "TARGET_3": "TP3",
    "TRAILING_STOP": "TRAILING_STOP",
    "EXIT": "EXIT",
    "STOP_LOSS": "STOP_LOSS",
    "SETUP_CANCELLED": "SETUP_CANCELLED",
}

_TERMINAL_STATES = {"EXIT", "STOP_LOSS", "SETUP_CANCELLED"}
_PRE_STATE_FOR_DIRECTION = {"BUY": "PRE_BUY", "SELL": "PRE_SELL"}
_FOLLOWUP_EVENTS = {"TARGET_1", "TARGET_2", "TARGET_3", "TRAILING_STOP", "EXIT", "STOP_LOSS"}


def _next_seq(session, instrument: str) -> int:
    today_prefix = f"SIG-{instrument}-{datetime.now(timezone.utc).strftime('%Y%m%d')}"
    count = session.query(Signal).filter(Signal.signal_id.like(f"{today_prefix}%")).count()
    return count + 1


def apply_event(session, payload: dict) -> Signal:
    """Upserts the Signal row for this instrument+timeframe+source and
    appends the audit-trail SignalEvent. Returns the updated Signal."""
    instrument = payload["instrument"]
    source = payload.get("source", "nifty_banknifty_engine")
    timeframe = str(payload.get("timeframe", ""))
    event = payload["event"]
    new_state = EVENT_TO_STATE[event]

    signal = None
    signal_id = payload.get("signal_id")
    if signal_id:
        signal = session.get(Signal, signal_id)

    if signal is None and event in ("BUY", "SELL"):
        # A confirmation with no explicit signal_id should promote its
        # own PRE_BUY/PRE_SELL setup (same instrument+timeframe+source+
        # direction) rather than mint a rival signal — this is what makes
        # the PRE_BUY -> BUY_CONFIRMED state-machine transition (section
        # 36) actually one continuous signal instead of two. Scoped by
        # source so two independent strategies never promote into each
        # other's setups. Once Pine carries a stable signal_id across a
        # setup's alerts, this fallback stops being needed but stays as a
        # safety net.
        pre_state = _PRE_STATE_FOR_DIRECTION[event]
        signal = (
            session.query(Signal)
            .filter(Signal.instrument == instrument)
            .filter(Signal.source == source)
            .filter(Signal.timeframe == timeframe)
            .filter(Signal.direction == event)
            .filter(Signal.state == pre_state)
            .order_by(Signal.updated_at.desc())
            .first()
        )

    if signal is None and event in _FOLLOWUP_EVENTS:
        # A target/trailing-stop/exit/stop-loss with no explicit signal_id
        # is a lifecycle event on whatever trade is currently active for
        # this instrument+timeframe+source (there can only reasonably be
        # one) — attach it there instead of spawning an orphan row.
        # Without this, a payload that drops signal_id on a follow-up
        # event (a Pine edge case, a hand-built test payload, a retried
        # webhook) fragments one real trade into several fake "live"
        # signals — confirmed by hitting exactly this during manual
        # testing on 2026-09-08. Scoped by source for the same reason as
        # above.
        signal = (
            session.query(Signal)
            .filter(Signal.instrument == instrument)
            .filter(Signal.source == source)
            .filter(Signal.timeframe == timeframe)
            .filter(~Signal.state.in_(_TERMINAL_STATES))
            .order_by(Signal.updated_at.desc())
            .first()
        )

    if signal is None:
        # Genuinely new setup — nothing active to attach to.
        signal_id = payload.get("signal_id") or Signal.new_id(instrument, _next_seq(session, instrument))
        signal = Signal(signal_id=signal_id, instrument=instrument, source=source, timeframe=timeframe)
        session.add(signal)

    signal.state = new_state
    signal.bar_status = payload.get("bar_status", signal.bar_status or "EARLY")
    signal.price_at_signal = _to_float(payload.get("price"))
    if event in ("BUY", "SELL", "PRE_BUY", "PRE_SELL"):
        signal.direction = "BUY" if event in ("BUY", "PRE_BUY") else "SELL"
    if payload.get("signal_score") is not None:
        signal.score = int(payload["signal_score"])
    if payload.get("score_breakdown") is not None:
        signal.score_breakdown = payload["score_breakdown"]
    if payload.get("reason") is not None:
        signal.reason = payload["reason"]
    for field in ("entry", "entry_zone_low", "entry_zone_high", "stop_loss",
                  "target_1", "target_2", "target_3", "risk_reward"):
        if payload.get(field) is not None:
            setattr(signal, field, _to_float(payload[field]))
    signal.updated_at = datetime.now(timezone.utc)

    session.add(SignalEvent(
        signal_id=signal.signal_id,
        event_type=event,
        price=_to_float(payload.get("price")),
        raw_payload=payload,
    ))

    return signal


def _to_float(value):
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None

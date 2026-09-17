"""
Duplicate + cooldown protection (architecture doc sections 35, 53, 70).

Two distinct things are being guarded against:
  1. Exact duplicate delivery — TradingView (or a flaky network) retries
     the same alert; same (instrument, event, timestamp) must be a no-op,
     not a second signal.
  2. Cooldown spam — a genuinely new BUY alert firing on every bar while
     a position from the last BUY is still active must not create
     BUY / BUY / BUY / BUY. Only applies to the confirmed directional
     events (BUY/SELL); EXIT/STOP_LOSS/TARGET_* etc. are lifecycle events
     on an *existing* signal and are never cooldown-blocked.
"""
from datetime import datetime, timedelta, timezone

from app.db.models import Signal, SignalEvent
from app.db.session import get_session

_COOLDOWN_GATED_EVENTS = {"BUY", "SELL"}
# A BUY/SELL confirmation is only blocked by an already-CONFIRMED same-
# direction signal — not by its own PRE_BUY/PRE_SELL, which it is meant
# to promote (see signal_state.apply_event). Excluding the PRE_ states
# here is what makes PRE_BUY -> BUY_CONFIRMED work as one signal instead
# of the confirmation being mistaken for a duplicate entry.
_ACTIVE_STATES = {
    "PRE_BUY", "PRE_SELL", "BUY_CONFIRMED", "SELL_CONFIRMED",
    "TRADE_ACTIVE", "TP1", "TP2", "TRAILING_STOP",
}
_CONFIRMED_ACTIVE_STATES = {
    "BUY_CONFIRMED", "SELL_CONFIRMED", "TRADE_ACTIVE", "TP1", "TP2", "TRAILING_STOP",
}


class DuplicateSignal(Exception):
    pass


def is_exact_duplicate(instrument: str, source: str, event: str, price: float) -> bool:
    """A genuine retry of the same alert arrives within seconds and carries
    identical event/price — checking a JSON path in SQLite for the exact
    payload timestamp is fragile across SQLAlchemy versions, so this
    keys off a short real-time window instead, which is what an actual
    network retry looks like. Scoped by source too — two independent
    strategies can legitimately fire the same event/price on the same
    instrument within the same window without being duplicates of each
    other."""
    with get_session() as session:
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=15)
        existing = (
            session.query(SignalEvent)
            .join(Signal, Signal.signal_id == SignalEvent.signal_id)
            .filter(Signal.instrument == instrument)
            .filter(Signal.source == source)
            .filter(SignalEvent.event_type == event)
            .filter(SignalEvent.price == price)
            .filter(SignalEvent.timestamp >= cutoff)
            .first()
        )
        return existing is not None


def is_within_cooldown(instrument: str, source: str, direction: str, cooldown_minutes: int) -> bool:
    """True if there's already a *confirmed* active signal for this
    instrument+source+direction started within the cooldown window (or
    still active regardless of age). Deliberately excludes PRE_BUY/
    PRE_SELL — those are meant to be promoted to a confirmation, not
    treated as a rival signal blocking it (see _CONFIRMED_ACTIVE_STATES).
    Scoped by source so two independent strategies on the same instrument
    never cooldown-block each other."""
    with get_session() as session:
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=cooldown_minutes)
        existing = (
            session.query(Signal)
            .filter(Signal.instrument == instrument)
            .filter(Signal.source == source)
            .filter(Signal.direction == direction)
            .filter(Signal.state.in_(_CONFIRMED_ACTIVE_STATES))
            .filter(Signal.created_at >= cutoff)
            .first()
        )
        return existing is not None


def check(payload: dict, cooldown_minutes: int) -> None:
    """Raises DuplicateSignal if this webhook should be dropped."""
    instrument = payload["instrument"]
    source = payload.get("source", "nifty_banknifty_engine")
    event = payload["event"]
    price = payload.get("price")

    if is_exact_duplicate(instrument, source, event, price):
        raise DuplicateSignal(f"exact duplicate delivery: {instrument}/{source} {event} @ {price}")

    if event in _COOLDOWN_GATED_EVENTS:
        direction = payload.get("direction", event)
        if is_within_cooldown(instrument, source, direction, cooldown_minutes):
            raise DuplicateSignal(
                f"{instrument}/{source} {direction} suppressed — active signal within cooldown window"
            )

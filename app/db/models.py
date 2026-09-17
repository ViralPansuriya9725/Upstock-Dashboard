"""
SQLAlchemy models for the NIFTY/BANKNIFTY signal system (separate from the
existing full-watchlist paper trader's CSV/JSON persistence in the parent
web_dashboard.py — this is its own SQLite DB: signal_system.db).

Table list matches docs/ARCHITECTURE.md section 9. Every signal gets a
unique, human-readable ID (see Signal.new_id) that ties together its rows
across signal_events, trades, alerts and notifications.
"""
import enum
import json
from datetime import datetime, timezone

from sqlalchemy import (
    Boolean, Column, DateTime, Enum, Float, ForeignKey, Integer, JSON, String, Text,
)
from sqlalchemy.orm import DeclarativeBase, relationship


class Base(DeclarativeBase):
    pass


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class SignalDirection(str, enum.Enum):
    BUY = "BUY"
    SELL = "SELL"


class SignalState(str, enum.Enum):
    NEUTRAL = "NEUTRAL"
    PRE_BUY = "PRE_BUY"
    PRE_SELL = "PRE_SELL"
    BUY_CONFIRMED = "BUY_CONFIRMED"
    SELL_CONFIRMED = "SELL_CONFIRMED"
    TRADE_ACTIVE = "TRADE_ACTIVE"
    TP1 = "TP1"
    TP2 = "TP2"
    TP3 = "TP3"
    TRAILING_STOP = "TRAILING_STOP"
    EXIT = "EXIT"
    STOP_LOSS = "STOP_LOSS"
    SETUP_CANCELLED = "SETUP_CANCELLED"


class TradeMode(str, enum.Enum):
    BACKTEST = "BACKTEST"
    PAPER = "PAPER"
    LIVE = "LIVE"


class AlertPriority(str, enum.Enum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


class Instrument(Base):
    """Seeded once at startup — see app/db/seed.py. Strike step is data,
    never hardcoded in logic, per architecture doc section 27."""
    __tablename__ = "instruments"

    symbol = Column(String(32), primary_key=True)          # "NIFTY" / "BANKNIFTY"
    exchange = Column(String(16), nullable=False, default="NSE")
    instrument_key = Column(String(64), nullable=False)     # Upstox key, e.g. "NSE_INDEX|Nifty 50"
    fo_name = Column(String(32), nullable=False)             # options_lookup.py matching field
    instrument_type = Column(String(16), nullable=False, default="OPTIDX")
    lot_size = Column(Integer, nullable=False)
    strike_step = Column(Integer, nullable=False)
    tick_size = Column(Float, nullable=False, default=0.05)
    is_active = Column(Boolean, nullable=False, default=True)


class StrategyConfig(Base):
    __tablename__ = "strategy_configs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(64), nullable=False)
    json_config = Column(JSON, nullable=False)   # weights, thresholds, SL/TP method, mode, session filter, etc.
    is_active = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, nullable=False, default=utcnow)
    updated_at = Column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)


class Signal(Base):
    __tablename__ = "signals"

    signal_id = Column(String(64), primary_key=True)   # SIG-{INSTR}-{YYYYMMDD}-{HHMMSS}-{seq}
    instrument = Column(String(32), nullable=False, index=True)
    # Which Pine script/strategy this signal came from — required once more
    # than one strategy can feed the same instrument, so their signals
    # never collide in dedup/cooldown/promotion lookups (each of those is
    # scoped by (instrument, timeframe, source)). Free-text slug, e.g.
    # "nifty_banknifty_engine", "ema_adx_strategy" — set by the Pine
    # script itself via a "source" field in the webhook JSON.
    source = Column(String(64), nullable=False, default="nifty_banknifty_engine", index=True)
    timeframe = Column(String(8), nullable=False)
    direction = Column(String(8), nullable=True)        # BUY / SELL — nullable until confirmed
    state = Column(String(32), nullable=False, default=SignalState.NEUTRAL.value, index=True)
    bar_status = Column(String(16), nullable=False, default="EARLY")  # CONFIRMED / EARLY

    score = Column(Integer, nullable=True)
    score_breakdown = Column(JSON, nullable=True)
    reason = Column(Text, nullable=True)

    price_at_signal = Column(Float, nullable=True)
    entry = Column(Float, nullable=True)
    entry_zone_low = Column(Float, nullable=True)
    entry_zone_high = Column(Float, nullable=True)
    stop_loss = Column(Float, nullable=True)
    target_1 = Column(Float, nullable=True)
    target_2 = Column(Float, nullable=True)
    target_3 = Column(Float, nullable=True)
    risk_reward = Column(Float, nullable=True)

    option_type = Column(String(4), nullable=True)      # CE / PE
    strike = Column(Float, nullable=True)
    tradingsymbol = Column(String(64), nullable=True)
    expiry = Column(String(16), nullable=True)

    mode = Column(String(16), nullable=False, default=TradeMode.PAPER.value)
    created_at = Column(DateTime, nullable=False, default=utcnow, index=True)
    updated_at = Column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)

    events = relationship("SignalEvent", back_populates="signal", cascade="all, delete-orphan")
    trades = relationship("Trade", back_populates="signal", cascade="all, delete-orphan")

    @staticmethod
    def new_id(instrument: str, seq: int, at: datetime = None) -> str:
        at = at or utcnow()
        return f"SIG-{instrument}-{at.strftime('%Y%m%d-%H%M%S')}-{seq:03d}"


class SignalEvent(Base):
    """Full audit trail — every state transition a signal goes through,
    per architecture doc section 69."""
    __tablename__ = "signal_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    signal_id = Column(String(64), ForeignKey("signals.signal_id"), nullable=False, index=True)
    event_type = Column(String(32), nullable=False)   # PRE_BUY / BUY / EXIT / STOP_LOSS / ...
    price = Column(Float, nullable=True)
    timestamp = Column(DateTime, nullable=False, default=utcnow, index=True)
    raw_payload = Column(JSON, nullable=True)          # the exact webhook JSON received, for replay/debug

    signal = relationship("Signal", back_populates="events")


class Trade(Base):
    __tablename__ = "trades"

    id = Column(Integer, primary_key=True, autoincrement=True)
    signal_id = Column(String(64), ForeignKey("signals.signal_id"), nullable=False, index=True)
    tradingsymbol = Column(String(64), nullable=True)
    instrument_key = Column(String(64), nullable=True)
    quantity = Column(Integer, nullable=True, default=0)
    lots = Column(Integer, nullable=True, default=1)
    product = Column(String(16), nullable=True, default="NRML")
    option_type = Column(String(4), nullable=True)
    strike = Column(Float, nullable=True)
    entry_premium = Column(Float, nullable=True)
    exit_premium = Column(Float, nullable=True)
    exit_reason = Column(String(32), nullable=True)
    pnl = Column(Float, nullable=True)
    mfe = Column(Float, nullable=True)   # max favorable excursion
    mae = Column(Float, nullable=True)   # max adverse excursion
    mode = Column(String(16), nullable=False, default=TradeMode.PAPER.value)
    entry_time = Column(DateTime, nullable=True)
    exit_time = Column(DateTime, nullable=True)

    signal = relationship("Signal", back_populates="trades")


class Backtest(Base):
    __tablename__ = "backtests"

    id = Column(Integer, primary_key=True, autoincrement=True)
    params = Column(JSON, nullable=False)
    date_range = Column(JSON, nullable=False)   # {"from": ..., "to": ...}
    metrics = Column(JSON, nullable=True)
    created_at = Column(DateTime, nullable=False, default=utcnow)


class Alert(Base):
    __tablename__ = "alerts"

    id = Column(Integer, primary_key=True, autoincrement=True)
    signal_id = Column(String(64), ForeignKey("signals.signal_id"), nullable=False, index=True)
    priority = Column(String(16), nullable=False)
    channel = Column(String(16), nullable=False)
    sent_at = Column(DateTime, nullable=True)
    status = Column(String(16), nullable=False, default="PENDING")


class Notification(Base):
    __tablename__ = "notifications"

    id = Column(Integer, primary_key=True, autoincrement=True)
    alert_id = Column(Integer, ForeignKey("alerts.id"), nullable=False, index=True)
    channel = Column(String(16), nullable=False)
    delivered = Column(Boolean, nullable=False, default=False)
    error = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=utcnow)


class MarketSnapshot(Base):
    __tablename__ = "market_snapshots"

    id = Column(Integer, primary_key=True, autoincrement=True)
    instrument = Column(String(32), nullable=False, index=True)
    timestamp = Column(DateTime, nullable=False, default=utcnow, index=True)
    price = Column(Float, nullable=True)
    trend = Column(String(16), nullable=True)
    regime = Column(String(24), nullable=True)
    adx = Column(Float, nullable=True)
    atr = Column(Float, nullable=True)


class OptionChainSnapshot(Base):
    __tablename__ = "option_chain_snapshots"

    id = Column(Integer, primary_key=True, autoincrement=True)
    instrument = Column(String(32), nullable=False, index=True)
    expiry = Column(String(16), nullable=False)
    strike = Column(Float, nullable=False)
    ce_ltp = Column(Float, nullable=True)
    pe_ltp = Column(Float, nullable=True)
    ce_oi = Column(Integer, nullable=True)
    pe_oi = Column(Integer, nullable=True)
    iv = Column(Float, nullable=True)
    timestamp = Column(DateTime, nullable=False, default=utcnow, index=True)


class User(Base):
    """Single-user for now (per confirmed scope) — one row, password hash
    only, no roles/permissions yet."""
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, autoincrement=True)
    email = Column(String(128), nullable=False, unique=True)
    password_hash = Column(String(256), nullable=False)
    created_at = Column(DateTime, nullable=False, default=utcnow)

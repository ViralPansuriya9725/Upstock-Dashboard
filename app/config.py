"""
StrategyConfig defaults + loader. The active config is stored in the
strategy_configs table (editable later via PUT /api/strategy/config /
the Settings screen) — this module only supplies the defaults used to
seed that row the first time, plus a typed accessor so engine code never
touches raw dict keys.
"""
from app.db.models import StrategyConfig
from app.db.session import get_session

DEFAULT_CONFIG = {
    "mode": "BALANCED",  # STRICT | BALANCED | AGGRESSIVE (signal strictness)
    # Execution mode. "LIVE" alone does nothing — a real order additionally
    # requires LIVE_TRADING_ENABLED=true in .env (see broker_execution.py's
    # double gate). Change this only once paper trading has run long enough
    # to trust it, per architecture doc section 56.
    "trading_mode": "PAPER",  # PAPER | LIVE
    "weights": {
        "trend": 20, "momentum": 15, "vwap": 15, "volume": 10,
        "adx": 10, "structure": 15, "breakout": 10, "htf": 5,
    },
    "score_buckets": {
        "no_trade": 39, "weak": 54, "watch": 69, "good_setup": 79, "strong": 89,
    },
    "trend": {"ema_fast": 20, "ema_mid": 50, "ema_slow": 200},
    "momentum": {"rsi_len": 14, "rsi_mid": 50, "macd_fast": 12, "macd_slow": 26, "macd_signal": 9},
    "adx": {"length": 14, "no_trend": 15, "weak": 20, "developing": 25, "strong": 35},
    "atr": {"length": 14, "sl_multiplier": 1.5},
    "volume": {"ma_len": 20, "spike_multiplier": 1.2},
    "risk_reward": {"default": 2.0, "options": [1.5, 2.0, 2.5, 3.0]},
    "opening_range_minutes": 15,
    "risk": {
        "risk_per_trade_pct": 1.0,
        "max_daily_loss_pct": 2.0,
        "max_trades_per_day": 6,
        "max_consecutive_losses": 3,
        "capital": 100000.0,
        # Position sizing. "FIXED" always buys exactly fixed_lots, full
        # stop — no dependence on premium/capital math, so it can never
        # silently size up. "RISK_BASED" uses the risk_amount/(premium×
        # lot_size) formula (still floored at 1 lot). Confirmed by the
        # user on 2026-09-08: buy exactly 1 lot, always.
        "sizing_method": "FIXED",  # FIXED | RISK_BASED
        "fixed_lots": 1,
    },
    "sl_method": "ATR",        # ATR | SWING | VWAP | FIXED_PCT | HYBRID
    "tp_method": "RR",         # risk:reward multiples off SL distance
    "trailing_stop": {"enabled": True, "method": "ATR", "breakeven_after": "TP1"},
    "alert_cooldown_minutes": 5,
    "sessions": {
        "opening": ["09:15", "09:30"],
        "primary": ["09:30", "11:30"],
        "midday": ["11:30", "13:30"],
        "afternoon": ["13:30", "15:00"],
        "closing": ["15:00", "15:30"],
    },
    "notification_channels": {"desktop": True, "telegram": False, "email": False},
}


def get_active_config() -> dict:
    with get_session() as session:
        row = session.query(StrategyConfig).filter_by(is_active=True).first()
        if row is None:
            row = StrategyConfig(name="default", json_config=DEFAULT_CONFIG, is_active=True)
            session.add(row)
            session.flush()
            return dict(row.json_config)
        return dict(row.json_config)


def update_active_config(patch: dict) -> dict:
    """Shallow-merges `patch` into the active config's top-level keys —
    for nested dicts like "risk", pass the whole updated sub-dict (e.g.
    {"risk": {**current_risk, "fixed_lots": 2}}), not just the one field,
    so unrelated keys in that sub-dict aren't dropped. Returns the new
    full config. This is the one place config changes should go through —
    used by the /settings page and available for a future PUT
    /api/strategy/config endpoint."""
    with get_session() as session:
        row = session.query(StrategyConfig).filter_by(is_active=True).first()
        if row is None:
            row = StrategyConfig(name="default", json_config=DEFAULT_CONFIG, is_active=True)
            session.add(row)
            session.flush()
        new_config = dict(row.json_config)
        new_config.update(patch)
        row.json_config = new_config
        session.flush()
        return dict(row.json_config)

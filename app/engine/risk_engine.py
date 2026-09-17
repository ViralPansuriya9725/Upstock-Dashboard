"""
Minimal risk circuit-breaker, built now specifically because it's a
required precondition for app/engine/broker_execution.py — placing any
order (paper or live) without at least the daily-loss/max-trades checks
in front of it would contradict architecture doc section 55 ("extremely
important"). The full risk engine (position sizing methods, SL/TP
calculation variants) is still Phase 3 — this is only the breaker.
"""
from datetime import datetime, timezone

from app.db.models import Trade
from app.db.session import get_session


class TradingDisabled(Exception):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def _today_closed_trades(session, mode: str) -> list[Trade]:
    today = datetime.now(timezone.utc).date()
    rows = (
        session.query(Trade)
        .filter(Trade.mode == mode)
        .filter(Trade.exit_time.isnot(None))
        .all()
    )
    return [t for t in rows if t.exit_time.date() == today]


def _today_opened_trades(session, mode: str) -> list[Trade]:
    today = datetime.now(timezone.utc).date()
    rows = session.query(Trade).filter(Trade.mode == mode).all()
    return [t for t in rows if t.entry_time and t.entry_time.date() == today]


def check_can_trade(config: dict, mode: str) -> None:
    """Raises TradingDisabled if any breaker is tripped. Called before
    every new BUY/SELL execution attempt, paper or live — a paper mode
    breach should still stop trading, since the whole point of paper
    testing is proving the breaker logic works before it ever guards
    real money."""
    risk = config.get("risk", {})
    capital = risk.get("capital", 100000.0)
    max_daily_loss_pct = risk.get("max_daily_loss_pct", 2.0)
    max_trades_per_day = risk.get("max_trades_per_day", 6)
    max_consecutive_losses = risk.get("max_consecutive_losses", 3)

    with get_session() as session:
        closed_today = _today_closed_trades(session, mode)
        opened_today = _today_opened_trades(session, mode)

        realized_pnl_today = sum(t.pnl for t in closed_today if t.pnl is not None)
        loss_limit = -abs(capital * max_daily_loss_pct / 100)
        if realized_pnl_today <= loss_limit:
            raise TradingDisabled(
                f"DAILY LOSS LIMIT REACHED: {realized_pnl_today:.2f} <= {loss_limit:.2f} "
                f"({max_daily_loss_pct}% of {capital:.0f} capital, mode={mode})"
            )

        if len(opened_today) >= max_trades_per_day:
            raise TradingDisabled(
                f"MAX TRADES/DAY REACHED: {len(opened_today)} >= {max_trades_per_day} (mode={mode})"
            )

        # Consecutive losses: look at the most recent N closed trades in
        # order, most-recent-first, and count a run of losses from the top.
        recent = sorted((t for t in closed_today if t.pnl is not None), key=lambda t: t.exit_time, reverse=True)
        streak = 0
        for t in recent:
            if t.pnl < 0:
                streak += 1
            else:
                break
        if streak >= max_consecutive_losses:
            raise TradingDisabled(
                f"MAX CONSECUTIVE LOSSES REACHED: {streak} >= {max_consecutive_losses} (mode={mode})"
            )


def position_size(config: dict, premium: float, lot_size: int) -> int:
    """FIXED (default): always fixed_lots, full stop — never depends on
    premium or capital, so it can't silently size up regardless of what
    the option costs. RISK_BASED: same convention as the existing
    full-watchlist paper trader's open_position() — risk_amount /
    (premium * lot_size), still floored at 1 lot."""
    risk = config.get("risk", {})
    method = risk.get("sizing_method", "FIXED")

    if method == "FIXED":
        return max(int(risk.get("fixed_lots", 1)), 1)

    capital = risk.get("capital", 100000.0)
    risk_pct = risk.get("risk_per_trade_pct", 1.0)
    risk_amount = capital * (risk_pct / 100)
    if premium <= 0 or lot_size <= 0:
        return 1
    return max(int(risk_amount / (premium * lot_size)), 1)

"""
Seeds the instruments table from the existing index_watchlist.py so this
new system shares the exact same instrument keys/fo_names the rest of the
project already uses — no second source of truth for symbol mapping.

Strike step and lot size are exchange specifications, not strategy
choices — they're seed data here (editable via the DB later, e.g. through
PUT /api/strategy/config or a direct DB edit) rather than hardcoded in any
scoring/selection logic, per architecture doc section 27.
"""
from index_watchlist import INDEX_WATCHLIST

from app.db.models import Instrument
from app.db.session import get_session

# Verified against the actual instruments.csv (NSE_FO OPTIDX rows) at seed
# time, 2026-09-08 — not typed from memory, since NSE revises these
# periodically. NIFTY lot_size=65, BANKNIFTY lot_size=30; near-money
# strike gaps 50 / 100 respectively. Kept as seed data, not constants
# baked into strike_selector.py, so a future exchange change is a DB edit.
_SEED_SPECS = {
    "NIFTY":     {"lot_size": 65,  "strike_step": 50,  "tick_size": 0.05},
    "BANKNIFTY": {"lot_size": 30,  "strike_step": 100, "tick_size": 0.05},
}


def seed_instruments():
    with get_session() as session:
        for symbol, spec in _SEED_SPECS.items():
            existing = session.get(Instrument, symbol)
            info = INDEX_WATCHLIST[symbol]
            if existing:
                continue
            session.add(Instrument(
                symbol=symbol,
                exchange="NSE",
                instrument_key=info["instrument_key"],
                fo_name=info["fo_name"],
                instrument_type=info["instrument_type"],
                lot_size=spec["lot_size"],
                strike_step=spec["strike_step"],
                tick_size=spec["tick_size"],
                is_active=True,
            ))


if __name__ == "__main__":
    seed_instruments()
    print("Seeded NIFTY + BANKNIFTY instruments.")

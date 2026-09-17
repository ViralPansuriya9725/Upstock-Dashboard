"""
Finds the ATM (At The Money) option contract, nearest expiry, for a given
underlying (stock OR index) — using Upstox's official instrument master CSV.

Stock options ('OPTSTK') only have MONTHLY expiries. Index options
('OPTIDX') vary: NIFTY still has WEEKLY expiries; BANKNIFTY/FINNIFTY are
monthly-only since NSE's 2025 rule change (confirmed from live data).

Matching is done on the exact 'name' field (see watchlist.py's fo_name /
index_watchlist.py's fo_name), not a symbol prefix — prefix matching risks
grabbing the wrong instrument (e.g. "LT" would also match "LTIM", "LTF").
"""
import csv
import os
from datetime import date

INSTRUMENTS_FILE = os.path.join(os.path.dirname(__file__), "instruments.csv")

_cache = {}


def _load_options(instrument_type: str):
    if instrument_type in _cache:
        return _cache[instrument_type]

    rows = []
    with open(INSTRUMENTS_FILE, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            if row["exchange"] == "NSE_FO" and row["instrument_type"] == instrument_type:
                rows.append(row)
    _cache[instrument_type] = rows
    return rows


def get_nearest_expiry(fo_name: str, instrument_type: str = "OPTSTK") -> str:
    today = date.today().isoformat()
    expiries = sorted({
        row["expiry"] for row in _load_options(instrument_type)
        if row["name"] == fo_name and row["expiry"] >= today
    })
    if not expiries:
        raise ValueError(f"No option expiries found for '{fo_name}' ({instrument_type})")
    return expiries[0]


def get_atm_option(fo_name: str, underlying_price: float, option_type: str, expiry: str = None, instrument_type: str = "OPTSTK") -> dict:
    """
    option_type: 'CE' or 'PE'
    instrument_type: 'OPTSTK' for stocks, 'OPTIDX' for indices (NIFTY/BANKNIFTY/FINNIFTY)
    Returns the matching row dict (instrument_key, tradingsymbol, strike, lot_size, etc.)
    for the strike closest to underlying_price.
    """
    if expiry is None:
        expiry = get_nearest_expiry(fo_name, instrument_type)

    candidates = [
        row for row in _load_options(instrument_type)
        if row["name"] == fo_name
        and row["expiry"] == expiry
        and row["option_type"] == option_type
    ]
    if not candidates:
        raise ValueError(f"No {option_type} options found for '{fo_name}' expiry {expiry} ({instrument_type})")

    best = min(candidates, key=lambda row: abs(float(row["strike"]) - underlying_price))
    return best

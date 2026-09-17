"""
Index watchlist — NIFTY, BANKNIFTY, FINNIFTY.

Unlike individual stocks, index options use 'OPTIDX' as the instrument_type
(not 'OPTSTK'), and the option-chain 'name' field is a short code (e.g.
'NIFTY') rather than the index's full display name ('Nifty 50').

Expiry note (confirmed from live data): NIFTY still has WEEKLY expiries;
BANKNIFTY and FINNIFTY are monthly-only since NSE's 2025 rule change that
limited each exchange to a single weekly-expiry product.
"""

INDEX_WATCHLIST = {
    "NIFTY":     {"instrument_key": "NSE_INDEX|Nifty 50",          "fo_name": "NIFTY",     "instrument_type": "OPTIDX"},
    "BANKNIFTY": {"instrument_key": "NSE_INDEX|Nifty Bank",        "fo_name": "BANKNIFTY", "instrument_type": "OPTIDX"},
    "FINNIFTY":  {"instrument_key": "NSE_INDEX|Nifty Fin Service", "fo_name": "FINNIFTY",  "instrument_type": "OPTIDX"},
}

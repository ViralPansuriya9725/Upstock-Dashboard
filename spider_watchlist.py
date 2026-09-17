"""
Watchlist for the Spider Algo dashboard — NIFTY and BANKNIFTY only.

Two instruments are tracked per index, for two different jobs:

  - FUTURES (signals): index SPOT publishes NO volume at all (confirmed
    from live data — every spot bar returns volume 0), and Spider Algo has
    a hard `volume > volume_ma` filter. On spot that comparison is 0 > 0,
    permanently false, so the strategy would never fire a single signal.
    Front-month index futures carry real per-bar volume and track the
    index within a fraction of a percent, so all 8 filters are computed
    from futures candles.

  - SPOT (strike selection): ATM strikes are conventionally picked
    relative to the spot index level, not the futures price — futures
    trade at a premium (e.g. NIFTY fut ~24443 vs spot ~24382), so using
    the futures price would systematically pick strikes ~1 strike OTM.

FINNIFTY is deliberately excluded — this strategy is for NIFTY and
BANKNIFTY only.

Futures are resolved from Upstox's instrument master at startup rather
than hardcoded, since the front month changes every expiry.
"""
import csv
import os
from datetime import date, timedelta

INSTRUMENTS_FILE = os.path.join(os.path.dirname(__file__), "instruments.csv")

# Roll to the next futures month this many days before the front month
# expires. Front-month liquidity drains into the next contract in the
# final sessions, and thin volume would distort the volume filter that
# these futures exist to feed in the first place.
ROLLOVER_DAYS_BEFORE_EXPIRY = 2

INDICES = {
    "NIFTY":     {"spot_key": "NSE_INDEX|Nifty 50",   "fo_name": "NIFTY"},
    "BANKNIFTY": {"spot_key": "NSE_INDEX|Nifty Bank", "fo_name": "BANKNIFTY"},
}


def _load_index_futures() -> list:
    rows = []
    with open(INSTRUMENTS_FILE, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if row["exchange"] == "NSE_FO" and row["instrument_type"] == "FUTIDX":
                rows.append(row)
    return rows


def get_front_month_future(fo_name: str, futures_rows: list = None) -> dict:
    """
    Returns the futures contract to trade signals off: the nearest expiry
    that is still at least ROLLOVER_DAYS_BEFORE_EXPIRY away.
    """
    rows = futures_rows if futures_rows is not None else _load_index_futures()
    cutoff = (date.today() + timedelta(days=ROLLOVER_DAYS_BEFORE_EXPIRY)).isoformat()

    candidates = sorted(
        (row for row in rows if row["name"] == fo_name and row["expiry"] >= cutoff),
        key=lambda row: row["expiry"],
    )
    if not candidates:
        raise ValueError(f"No tradable {fo_name} futures contract found (all expiries within {ROLLOVER_DAYS_BEFORE_EXPIRY} days or past)")
    return candidates[0]


def build_watchlist() -> dict:
    """
    symbol -> {instrument_key (futures, drives signals), spot_key,
               fo_name, instrument_type, futures_symbol, futures_expiry}

    'instrument_key' is the FUTURES key on purpose: the live feed, candle
    aggregator, and signal path all key off it, so they all see volume.
    """
    futures_rows = _load_index_futures()
    watchlist = {}
    for symbol, meta in INDICES.items():
        fut = get_front_month_future(meta["fo_name"], futures_rows)
        watchlist[symbol] = {
            "instrument_key": fut["instrument_key"],
            "spot_key": meta["spot_key"],
            "fo_name": meta["fo_name"],
            "instrument_type": "OPTIDX",
            "futures_symbol": fut["tradingsymbol"],
            "futures_expiry": fut["expiry"],
        }
    return watchlist


SPIDER_WATCHLIST = build_watchlist()


if __name__ == "__main__":
    for symbol, info in SPIDER_WATCHLIST.items():
        print(f"{symbol:10} signals from {info['futures_symbol']:20} (expiry {info['futures_expiry']}, key {info['instrument_key']})")
        print(f"{'':10} strikes from {info['spot_key']}")

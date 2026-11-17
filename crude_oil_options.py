"""
MCX Crude Oil ("CRUDEOILM" mini contract) options chain.

Options trade against the MINI future (CRUDEOILM, lot size 10) — not the
full-size CRUDEOIL future (lot size 100) — confirmed from instruments.csv
(option tradingsymbols/lot sizes match the M-prefixed contract).

Live premiums/OI need the Upstox Market Quotes API (separate permission
from the Historical Data API — the latter works fine with this project's
token, the former currently returns 401 "Invalid token used to access
API"). If quotes are unavailable, the chain still prints strikes/symbols/
lot sizes from the instrument master and flags ATM using the underlying's
last daily close as the reference price.

Usage:
  python3 crude_oil_options.py                      # nearest expiry, 10 strikes around ATM
  python3 crude_oil_options.py --expiry 2026-10-15 --strikes 15
  python3 crude_oil_options.py --list-expiries
"""
import argparse
import csv
import os
from datetime import date

import requests
from dotenv import load_dotenv

ENV_PATH = os.path.join(os.path.dirname(__file__), ".env")
load_dotenv(ENV_PATH)
ACCESS_TOKEN = os.getenv("UPSTOX_ACCESS_TOKEN")

INSTRUMENTS_FILE = os.path.join(os.path.dirname(__file__), "instruments.csv")
BASE_URL = "https://api.upstox.com/v2"

_options_cache = None
_futures_cache = None


def _headers():
    return {"Authorization": f"Bearer {ACCESS_TOKEN}", "Accept": "application/json"}


def _load_rows():
    global _options_cache, _futures_cache
    if _options_cache is not None:
        return _options_cache, _futures_cache

    options, futures = [], []
    with open(INSTRUMENTS_FILE, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            if row["exchange"] != "MCX_FO" or row["name"] != "CRUDE OIL":
                continue
            if row["instrument_type"] == "OPTFUT" and row["tradingsymbol"].startswith("CRUDEOILM"):
                options.append(row)
            elif row["instrument_type"] == "FUTCOM" and row["tradingsymbol"].startswith("CRUDEOILM"):
                futures.append(row)

    _options_cache, _futures_cache = options, futures
    return options, futures


def list_expiries() -> list:
    options, _ = _load_rows()
    today = date.today().isoformat()
    return sorted({row["expiry"] for row in options if row["expiry"] >= today})


def get_nearest_expiry() -> str:
    expiries = list_expiries()
    if not expiries:
        raise ValueError("No upcoming CRUDEOILM option expiries found — instruments.csv may need refreshing")
    return expiries[0]


def get_underlying_future() -> dict:
    """Nearest-dated CRUDEOILM future — used as the reference price for the option chain
    (regardless of which option expiry is being viewed; near-month future price is a
    reasonable stand-in for the underlying across nearby expiries)."""
    _, futures = _load_rows()
    today = date.today().isoformat()
    candidates = sorted(
        [row for row in futures if row["expiry"] >= today],
        key=lambda r: r["expiry"],
    )
    if not candidates:
        raise ValueError("No upcoming CRUDEOILM futures found — instruments.csv may need refreshing")
    return candidates[0]


def get_underlying_price(future_row: dict) -> float:
    """Last daily close of the underlying future (historical-candle works even when
    the live quotes endpoint doesn't) — used only as the ATM reference price."""
    url = f"{BASE_URL}/historical-candle/{future_row['instrument_key']}/day/{date.today().isoformat()}/2020-01-01"
    resp = requests.get(url, headers=_headers(), timeout=15)
    resp.raise_for_status()
    candles = resp.json().get("data", {}).get("candles", [])
    if not candles:
        raise ValueError(f"No historical candles for {future_row['tradingsymbol']}")
    return float(candles[0][4])  # candles are newest-first; index 4 = close


def build_chain(expiry: str = None) -> dict:
    """Returns {strike: {"CE": row, "PE": row}} for the given (or nearest) expiry."""
    options, _ = _load_rows()
    expiry = expiry or get_nearest_expiry()

    chain = {}
    for row in options:
        if row["expiry"] != expiry:
            continue
        strike = float(row["strike"])
        chain.setdefault(strike, {})[row["option_type"]] = row

    if not chain:
        raise ValueError(f"No CRUDEOILM options found for expiry {expiry}")
    return chain, expiry


def fetch_live_quotes(instrument_keys: list) -> dict:
    """
    Batched quote fetch (Upstox caps ~500 keys/request; option chains are
    small so one request is enough). Returns {} on any failure (e.g. the
    market-quotes permission isn't enabled on this token) rather than
    raising — the chain is still useful without live premiums.
    """
    if not instrument_keys:
        return {}
    try:
        resp = requests.get(
            f"{BASE_URL}/market-quote/quotes",
            headers=_headers(),
            params={"instrument_key": ",".join(instrument_keys)},
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json().get("data", {})
    except requests.exceptions.RequestException:
        return {}


def print_chain(expiry: str = None, strikes_around: int = 10, underlying_price: float = None):
    future_row = get_underlying_future()
    chain, resolved_expiry = build_chain(expiry)

    if underlying_price is not None:
        price_note = f"{underlying_price:.1f} (manually supplied)"
    else:
        try:
            underlying_price = get_underlying_price(future_row)
            price_note = f"{underlying_price:.1f} (last daily close, {future_row['tradingsymbol']})"
        except Exception as e:
            underlying_price = None
            price_note = f"unavailable ({e})"

    strikes = sorted(chain.keys())
    if underlying_price is not None:
        atm_strike = min(strikes, key=lambda s: abs(s - underlying_price))
        atm_idx = strikes.index(atm_strike)
        lo = max(0, atm_idx - strikes_around)
        hi = min(len(strikes), atm_idx + strikes_around + 1)
        visible_strikes = strikes[lo:hi]
    else:
        atm_strike = None
        mid = len(strikes) // 2
        visible_strikes = strikes[max(0, mid - strikes_around):mid + strikes_around + 1]

    keys_to_quote = []
    for s in visible_strikes:
        for opt_type in ("CE", "PE"):
            row = chain[s].get(opt_type)
            if row:
                keys_to_quote.append(row["instrument_key"])
    quotes = fetch_live_quotes(keys_to_quote)

    print(f"\nMCX CRUDE OIL MINI Options — expiry {resolved_expiry}")
    print(f"Underlying (CRUDEOILM): {price_note}")
    if not quotes:
        print("Live premiums/OI unavailable (Market Quotes API not authorized on this token) — showing contract details only.\n")
    else:
        print()

    header = f"{'CE Symbol':<24} {'CE LTP':>9} {'CE OI':>10}   {'Strike':>8}   {'PE OI':>10} {'PE LTP':>9} {'PE Symbol':<24}"
    print(header)
    print("-" * len(header))

    for s in visible_strikes:
        ce_row = chain[s].get("CE")
        pe_row = chain[s].get("PE")

        ce_sym = ce_row["tradingsymbol"] if ce_row else "-"
        pe_sym = pe_row["tradingsymbol"] if pe_row else "-"

        ce_q = quotes.get(f"NSE_FO:{ce_row['tradingsymbol']}") if ce_row else None
        # Upstox keys quote responses by tradingsymbol under the exchange prefix used in the request;
        # fall back to a scan if the exact key format differs.
        if ce_row and ce_q is None:
            ce_q = next((v for k, v in quotes.items() if ce_row["tradingsymbol"] in k), None)
        pe_q = next((v for k, v in quotes.items() if pe_row and pe_row["tradingsymbol"] in k), None) if pe_row else None

        ce_ltp = f"{ce_q['last_price']:.1f}" if ce_q else "-"
        ce_oi = f"{ce_q.get('oi', '-')}" if ce_q else "-"
        pe_ltp = f"{pe_q['last_price']:.1f}" if pe_q else "-"
        pe_oi = f"{pe_q.get('oi', '-')}" if pe_q else "-"

        marker = " <-- ATM" if s == atm_strike else ""
        print(f"{ce_sym:<24} {ce_ltp:>9} {ce_oi:>10}   {s:>8.0f}   {pe_oi:>10} {pe_ltp:>9} {pe_sym:<24}{marker}")

    if ce_row := next((chain[s].get("CE") for s in visible_strikes if chain[s].get("CE")), None):
        print(f"\nLot size: {ce_row['lot_size']}  |  Tick size: {ce_row['tick_size']}")


def main():
    parser = argparse.ArgumentParser(description="MCX Crude Oil Mini options chain")
    parser.add_argument("--expiry", type=str, default=None, help="Expiry date YYYY-MM-DD (default: nearest)")
    parser.add_argument("--strikes", type=int, default=10, help="Strikes to show on each side of ATM (default: 10)")
    parser.add_argument("--list-expiries", action="store_true", help="List available expiries and exit")
    parser.add_argument("--underlying-price", type=float, default=None,
                         help="Manually supply the underlying price (e.g. from your broker terminal) instead of last daily close")
    args = parser.parse_args()

    if not ACCESS_TOKEN:
        print("ERROR: UPSTOX_ACCESS_TOKEN not set in .env")
        return

    if args.list_expiries:
        for e in list_expiries():
            print(e)
        return

    print_chain(args.expiry, args.strikes, args.underlying_price)


if __name__ == "__main__":
    main()

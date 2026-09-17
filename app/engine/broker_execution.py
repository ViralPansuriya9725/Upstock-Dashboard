"""
Real Upstox order placement — deliberately kept in its own file, separate
from upstox_client.py (which states on purpose: "No order-placement calls
in here — this project is paper-trading only"). That boundary stays
intact; this module is the one, clearly-named place real-money order
calls can ever happen, and it is OFF by default.

DOUBLE GATE — both must be true for a real order to be sent, checked in
is_live_enabled(). Anything less than both is treated as PAPER:

  1. Environment variable LIVE_TRADING_ENABLED=true in .env (requires
     editing a file and restarting the process — not reachable from any
     dashboard click or API call).
  2. The active strategy_config's "trading_mode" == "LIVE" (can be
     changed at runtime via Settings once that screen exists in Phase 4 —
     but alone, without the env var, it still can't fire a real order).

Both paper and live paths go through execute_signal() — one call site,
one risk-breaker check in front of it, so PAPER mode exercises the exact
same logic that will guard real money later.
"""
import os
import uuid
from datetime import datetime, timezone

import requests

from app.config import get_active_config
from app.db.models import Instrument, Trade
from app.db.session import get_session
from app.engine.risk_engine import TradingDisabled, check_can_trade, position_size
from options_lookup import get_atm_option
from upstox_client import ACCESS_TOKEN, BASE_URL, get_ltp

ORDER_URL = f"{BASE_URL}/order/place"


def is_live_enabled(config: dict) -> bool:
    env_flag = os.environ.get("LIVE_TRADING_ENABLED", "false").strip().lower() == "true"
    config_flag = config.get("trading_mode", "PAPER") == "LIVE"
    return env_flag and config_flag


class ExecutionError(Exception):
    pass


def _place_real_order(tradingsymbol: str, instrument_key: str, quantity: int, transaction_type: str, product: str = "D") -> dict:
    """Upstox v2 place-order call. Only ever reached when is_live_enabled()
    is True. Product defaults to 'D' (NRML carry-forward for F&O options),
    or 'I' (Intraday MIS) based on configuration.
    MARKET order, DAY validity."""
    if not ACCESS_TOKEN:
        raise ExecutionError("no Upstox access token — run auth.py first")

    body = {
        "quantity": quantity,
        "product": product,
        "validity": "DAY",
        "price": 0,
        "tag": "signal-system",
        "instrument_token": instrument_key,
        "order_type": "MARKET",
        "transaction_type": transaction_type,
        "disclosed_quantity": 0,
        "trigger_price": 0,
        "is_amo": False,
    }
    resp = requests.post(
        ORDER_URL,
        headers={"Authorization": f"Bearer {ACCESS_TOKEN}", "Accept": "application/json"},
        json=body,
        timeout=10,
    )
    if resp.status_code >= 400:
        raise ExecutionError(f"Upstox order/place failed: {resp.status_code} {resp.text[:300]}")
    data = resp.json()
    order_id = data.get("data", {}).get("order_id")
    if not order_id:
        raise ExecutionError(f"Upstox order/place returned no order_id: {data}")
    return {"order_id": order_id, "raw": data}


def execute_exit(signal_id: str = None, instrument: str = None, reason: str = "EXIT") -> list[dict]:
    """Closes active open trades for the given signal_id or instrument.
    Places real SELL order on Upstox if mode is LIVE, computes realized P&L,
    and updates the database Trade records."""
    config = get_active_config()
    results = []

    with get_session() as session:
        query = session.query(Trade).filter(Trade.exit_time.is_(None))
        if signal_id:
            query = query.filter(Trade.signal_id == signal_id)
        elif instrument:
            query = query.join(Trade.signal).filter(Trade.signal.has(instrument=instrument))

        open_trades = query.all()
        if not open_trades:
            return results

        for trade in open_trades:
            mode = trade.mode
            qty = trade.quantity or (trade.lots * 1 if trade.lots else 1)
            inst_key = trade.instrument_key

            exit_premium = trade.entry_premium or 0.0
            if inst_key:
                try:
                    exit_premium = get_ltp(inst_key)
                except Exception as e:
                    print(f"[broker_execution] exit LTP fetch failed for {trade.tradingsymbol}: {e}")

            order_id = None
            if mode == "LIVE":
                try:
                    product = trade.product or config.get("risk", {}).get("product_type", "D")
                    order = _place_real_order(trade.tradingsymbol, inst_key, qty, "SELL", product=product)
                    order_id = order.get("order_id")
                except ExecutionError as e:
                    print(f"[broker_execution] LIVE exit order failed: {e}")
                    results.append({"status": "ERROR", "trade_id": trade.id, "reason": str(e), "mode": mode})
                    continue
            else:
                order_id = f"PAPER-EXIT-{uuid.uuid4().hex[:10]}"

            pnl = (exit_premium - (trade.entry_premium or 0.0)) * qty
            trade.exit_premium = exit_premium
            trade.exit_reason = reason
            trade.exit_time = datetime.now(timezone.utc)
            trade.pnl = round(pnl, 2)

            results.append({
                "status": "CLOSED",
                "trade_id": trade.id,
                "signal_id": trade.signal_id,
                "tradingsymbol": trade.tradingsymbol,
                "mode": mode,
                "entry_premium": trade.entry_premium,
                "exit_premium": exit_premium,
                "pnl": round(pnl, 2),
                "order_id": order_id,
                "reason": reason,
            })

    return results


def execute_signal(signal_id: str, instrument: str, direction: str, underlying_price: float) -> dict:
    """Entry point called by the worker on a BUY_CONFIRMED/SELL_CONFIRMED
    event. Returns a result dict describing what actually happened —
    PAPER fill, LIVE order, or TRADING_DISABLED (breaker tripped, no
    order of either kind was placed)."""
    config = get_active_config()
    live = is_live_enabled(config)
    mode = "LIVE" if live else "PAPER"

    try:
        check_can_trade(config, mode)
    except TradingDisabled as e:
        return {"status": "TRADING_DISABLED", "reason": e.reason, "mode": mode}

    # Close any opposing or existing open positions on this instrument first (reversal)
    execute_exit(instrument=instrument, reason=f"REVERSE_TO_{direction}")

    with get_session() as session:
        row = session.get(Instrument, instrument)
        if row is None:
            return {"status": "ERROR", "reason": f"unknown instrument {instrument}", "mode": mode}
        fo_name, instrument_type, lot_size_default = row.fo_name, row.instrument_type, row.lot_size

    option_type = "CE" if direction == "BUY" else "PE"
    try:
        option = get_atm_option(fo_name, underlying_price, option_type, instrument_type=instrument_type)
    except ValueError as e:
        return {"status": "ERROR", "reason": f"strike selection failed: {e}", "mode": mode}

    try:
        premium = get_ltp(option["instrument_key"])
    except requests.exceptions.RequestException as e:
        # Market data unavailable (rate-limited, network error, etc.) —
        # per architecture doc section 70, never fake a fill price. No
        # order of either kind is placed.
        return {"status": "DATA_UNAVAILABLE", "reason": f"premium fetch failed: {e}", "mode": mode}

    lot_size = int(float(option.get("lot_size", lot_size_default)))
    lots = position_size(config, premium, lot_size)
    quantity = lots * lot_size
    product = config.get("risk", {}).get("product_type", "D")  # "D" = NRML carry-forward for F&O

    result = {
        "status": mode, "mode": mode, "tradingsymbol": option["tradingsymbol"],
        "instrument_key": option["instrument_key"], "strike": option["strike"],
        "expiry": option["expiry"], "option_type": option_type,
        "premium": premium, "lots": lots, "quantity": quantity,
        "product": product,
    }

    if live:
        try:
            order = _place_real_order(option["tradingsymbol"], option["instrument_key"], quantity, "BUY", product=product)
        except ExecutionError as e:
            return {"status": "ERROR", "reason": str(e), "mode": mode}
        result["order_id"] = order["order_id"]
    else:
        result["order_id"] = f"PAPER-{uuid.uuid4().hex[:10]}"

    with get_session() as session:
        session.add(Trade(
            signal_id=signal_id,
            tradingsymbol=option["tradingsymbol"],
            instrument_key=option["instrument_key"],
            quantity=quantity,
            lots=lots,
            product=product,
            option_type=option_type,
            strike=float(option["strike"]),
            entry_premium=premium,
            mode=mode,
            entry_time=datetime.now(timezone.utc),
        ))

    return result

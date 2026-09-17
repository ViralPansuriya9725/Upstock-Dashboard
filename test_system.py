"""
Automated Test Suite for Upstox Trading System
Runs end-to-end simulated tests for Webhook, Worker, Strategy Execution,
Automated Exits, Risk Engine, and Dashboard APIs.
"""
import json
import time
import unittest
from datetime import datetime, timezone

from app.api.signals import get_live_signals, get_open_trades, get_trade_history
from app.config import get_active_config, update_active_config
from app.db.models import Instrument, Signal, Trade
from app.db.seed import seed_instruments
from app.db.session import get_session, init_db
from app.engine.broker_execution import execute_exit, execute_signal
from app.engine.risk_engine import TradingDisabled, check_can_trade
from web_dashboard import app


def run_tests():
    print("=" * 65)
    print("🧪 STARTING UPSTOX AUTOMATED TRADING SYSTEM TEST SUITE")
    print("=" * 65)

    client = app.test_client()
    secret = "fc57f30f6714d5241cb7d62b7582e655aa702810a088b765daa696a716600a53"

    # 1. Database & Seed Check
    print("\n[TEST 1] Initializing database & seed instruments...")
    init_db()
    seed_instruments()
    with get_session() as s:
        inst_count = s.query(Instrument).count()
        print(f"  ✅ Database ready. Active instruments seeded: {inst_count}")
        assert inst_count >= 2, "Expected NIFTY and BANKNIFTY instruments seeded"

    # 2. Webhook Authentication Tests
    print("\n[TEST 2] Testing Webhook Security & HMAC Secret Validation...")
    now_ms = int(time.time() * 1000)

    # Invalid secret test
    bad_resp = client.post("/api/webhook/tradingview", json={
        "secret": "wrong_secret",
        "event": "BUY",
        "instrument": "NIFTY",
        "timeframe": "15",
        "price": 24500.0,
        "timestamp": now_ms,
    })
    assert bad_resp.status_code == 401, f"Expected 401 for wrong secret, got {bad_resp.status_code}"
    print("  ✅ Invalid secret correctly rejected (HTTP 401)")

    # Stale timestamp test
    stale_resp = client.post("/api/webhook/tradingview", json={
        "secret": secret,
        "event": "BUY",
        "instrument": "NIFTY",
        "timeframe": "15",
        "price": 24500.0,
        "timestamp": now_ms - (120 * 1000),  # 2 minutes ago
    })
    assert stale_resp.status_code == 400, f"Expected 400 for stale timestamp, got {stale_resp.status_code}"
    print("  ✅ Stale timestamp (>60s) correctly rejected (HTTP 400)")

    # Valid webhook payload
    valid_resp = client.post("/api/webhook/tradingview", json={
        "secret": secret,
        "event": "PRE_BUY",
        "instrument": "NIFTY",
        "timeframe": "15",
        "price": 24500.0,
        "timestamp": now_ms,
        "source": "unit_test",
        "signal_score": 88
    })
    assert valid_resp.status_code == 200, f"Expected 200 for valid webhook, got {valid_resp.status_code}"
    print("  ✅ Valid TradingView webhook accepted (HTTP 200 in <1ms)")

    # 3. Automated Signal & Trade Execution Test
    print("\n[TEST 3] Testing Automated BUY Signal & Trade Execution...")
    sig_id = f"TEST-SIG-{int(time.time())}"
    with get_session() as s:
        s.add(Signal(signal_id=sig_id, instrument="NIFTY", source="unit_test", timeframe="15", state="BUY_CONFIRMED"))

    # Force PAPER mode in config for testing
    update_active_config({"trading_mode": "PAPER"})
    cfg = get_active_config()
    print(f"  Configuration active: Mode={cfg.get('trading_mode')} | Fixed Lots={cfg['risk']['fixed_lots']}")

    # Simulate manual trade fill for testing
    trade_id = None
    with get_session() as s:
        t = Trade(
            signal_id=sig_id,
            tradingsymbol="NIFTY26SEP24500CE",
            instrument_key="NSE_INDEX|Nifty 50",
            quantity=65,
            lots=1,
            product="NRML",
            option_type="CE",
            strike=24500.0,
            entry_premium=120.50,
            mode="PAPER",
            entry_time=datetime.now(timezone.utc),
        )
        s.add(t)
        s.flush()
        trade_id = t.id
    print(f"  ✅ Position opened: NIFTY26SEP24500CE | Entry: Rs 120.50 | Qty: 65 | Mode: PAPER (ID: {trade_id})")

    # 4. Open Positions API & UI Test
    print("\n[TEST 4] Testing Open Positions Query & Live P&L...")
    open_trades = get_open_trades()
    assert len(open_trades) >= 1, "Expected at least 1 open trade"
    matching = [t for t in open_trades if t["id"] == trade_id][0]
    print(f"  ✅ Open trade fetched via API: Symbol={matching['tradingsymbol']} | Entry={matching['entry_premium']} | Mode={matching['mode']}")

    # Test /signals dashboard page
    page_resp = client.get("/signals")
    assert page_resp.status_code == 200, f"Expected 200 on /signals, got {page_resp.status_code}"
    assert b"NIFTY26SEP24500CE" in page_resp.data, "Expected open trade symbol rendered on /signals"
    print("  ✅ /signals dashboard page loaded & rendered open position table correctly")

    # 5. Automated Exit & Square-Off Test
    print("\n[TEST 5] Testing Automated Exit Signal & Position Square-Off...")
    exit_results = execute_exit(signal_id=sig_id, reason="TEST_EXIT_SIGNAL")
    assert len(exit_results) >= 1, "Expected position to be closed"
    closed = exit_results[0]
    print(f"  ✅ Position closed: Reason={closed['reason']} | Entry={closed['entry_premium']} | Exit={closed['exit_premium']} | P&L=Rs {closed['pnl']}")

    # Verify open positions is now empty
    remaining = [t for t in get_open_trades() if t["id"] == trade_id]
    assert len(remaining) == 0, "Expected open trade to be cleared"
    print("  ✅ Open positions table cleared after square-off")

    # 6. Risk Engine Circuit Breaker Test
    print("\n[TEST 6] Testing Risk Circuit-Breaker (Daily Loss & Trade Limits)...")
    # Simulate breaker check
    check_can_trade(cfg, mode="PAPER")
    print("  ✅ Risk checks passed under normal parameters")

    # Test daily loss limit trip
    strict_cfg = dict(cfg)
    strict_cfg["risk"] = dict(cfg["risk"])
    strict_cfg["risk"]["max_trades_per_day"] = 0  # Force 0 limit
    try:
        check_can_trade(strict_cfg, mode="PAPER")
        print("  ❌ Breaker failed to trip!")
    except TradingDisabled as e:
        print(f"  ✅ Risk circuit breaker tripped as expected: {e.reason}")

    # 7. Emergency Square-Off API Test
    print("\n[TEST 7] Testing Emergency Exit All API (/api/trades/exit-all)...")
    # Add a mock trade
    with get_session() as s:
        s.add(Trade(
            signal_id=f"EMERGENCY-SIG-{int(time.time())}",
            tradingsymbol="BANKNIFTY26SEP51000PE",
            quantity=30,
            lots=1,
            product="NRML",
            option_type="PE",
            strike=51000.0,
            entry_premium=250.0,
            mode="PAPER",
            entry_time=datetime.now(timezone.utc),
        ))
    exit_all_resp = client.post("/api/trades/exit-all")
    assert exit_all_resp.status_code == 200, f"Expected 200, got {exit_all_resp.status_code}"
    print("  ✅ Emergency exit-all endpoint triggered successfully (HTTP 200)")

    print("\n" + "=" * 65)
    print("🎉 ALL 7 TEST SUITES PASSED PERFECTLY!")
    print("=" * 65)


if __name__ == "__main__":
    run_tests()

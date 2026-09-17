#!/bin/bash
#
# Morning Startup Script - Fresh start for trading day
# Usage: ./morning_startup.sh
#

set -e

PROJECT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
cd "$PROJECT_DIR"

echo "🌅 Starting fresh trading day setup..."
echo ""

# ============================================================================
# 1. KILL OLD DASHBOARD PROCESS
# ============================================================================
echo "📍 Step 1: Stopping old dashboard process..."
if pgrep -f "python.*web_dashboard" > /dev/null; then
    pkill -f "python.*web_dashboard"
    sleep 2
    echo "✅ Old dashboard stopped"
else
    echo "✅ No old dashboard running"
fi

# ============================================================================
# 2. START FRESH DASHBOARD
# ============================================================================
echo ""
echo "📍 Step 2: Starting fresh dashboard..."
echo "   (running with caffeinate to prevent Mac sleep mode)"
nohup caffeinate -i ./venv/bin/python3 -u web_dashboard.py >> dashboard.log 2>&1 &
DASHBOARD_PID=$!
sleep 3

if ps -p $DASHBOARD_PID > /dev/null 2>&1; then
    echo "✅ Dashboard started (PID: $DASHBOARD_PID)"
else
    echo "❌ Dashboard failed to start"
    tail -20 dashboard.log
    exit 1
fi

# ============================================================================
# 3. VERIFY DASHBOARD HTTP RESPONSE
# ============================================================================
echo ""
echo "📍 Step 3: Verifying dashboard HTTP health..."
MAX_RETRIES=5
RETRY=0
while [ $RETRY -lt $MAX_RETRIES ]; do
    HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:5050/)
    if [ "$HTTP_CODE" = "200" ]; then
        echo "✅ Dashboard HTTP 200 OK"
        LAST_UPDATE=$(curl -s http://127.0.0.1:5050/signals | grep -oP "Last updated: \K[^|]*" | head -1)
        echo "   Last updated: $LAST_UPDATE"
        break
    fi
    RETRY=$((RETRY + 1))
    if [ $RETRY -lt $MAX_RETRIES ]; then
        echo "   Waiting... (attempt $RETRY/$MAX_RETRIES)"
        sleep 2
    fi
done

if [ $RETRY -eq $MAX_RETRIES ]; then
    echo "❌ Dashboard not responding after $MAX_RETRIES attempts"
    tail -20 dashboard.log
    exit 1
fi

# ============================================================================
# 4. VERIFY CLOUDFLARE TUNNEL
# ============================================================================
echo ""
echo "📍 Step 4: Checking Cloudflare tunnel..."
TUNNEL_CODE=$(curl -s -o /dev/null -w "%{http_code}" https://firmware-exercise-create-pushed.trycloudflare.com/)
if [ "$TUNNEL_CODE" = "200" ]; then
    echo "✅ Tunnel reachable (HTTP $TUNNEL_CODE)"
else
    echo "⚠️  Tunnel returned HTTP $TUNNEL_CODE (expected 200)"
    echo "   Note: Tunnel may need manual restart if offline"
fi

# ============================================================================
# 5. DATABASE STATE CHECK
# ============================================================================
echo ""
echo "📍 Step 5: Checking trading state..."
OPEN_POS_COUNT=$(sqlite3 "$PROJECT_DIR/trades.db" "SELECT COUNT(*) FROM trades WHERE exit_time IS NULL;" 2>/dev/null || echo "0")
DAILY_TRADES=$(sqlite3 "$PROJECT_DIR/trades.db" "SELECT COUNT(*) FROM trades WHERE DATE(entry_time) = DATE('now', 'localtime');" 2>/dev/null || echo "0")

if [ "$OPEN_POS_COUNT" -gt "0" ]; then
    echo "⚠️  $OPEN_POS_COUNT position(s) still open from yesterday (BTST carry)"
    echo "   These will be resumed at market open"
else
    echo "✅ No open positions (clean slate)"
fi

echo "✅ $DAILY_TRADES trade(s) today so far"

# ============================================================================
# 6. ALERT STATUS
# ============================================================================
echo ""
echo "📍 Step 6: Checking TradingView alerts..."
echo "   ⚠️  Manual verification needed:"
echo "   • Open TradingView → Alert menu"
echo "   • Confirm NIFTY EMA/ADX Strategy alert is ✅ ACTIVE"
echo "   • Confirm BankNifty EMA/ADX Strategy alert is ✅ ACTIVE"

# ============================================================================
# 7. SUMMARY
# ============================================================================
echo ""
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "✅ MORNING STARTUP COMPLETE"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo ""
echo "📊 Dashboard:     http://127.0.0.1:5050"
echo "📊 Signals Page:  http://127.0.0.1:5050/signals"
echo "🌐 Tunnel:        https://firmware-exercise-create-pushed.trycloudflare.com"
echo ""
echo "⏰ Market opens at 9:15 AM"
echo "🎯 Ready to trade automatically on first TradingView signal"
echo ""
echo "💡 Tip: Watch /signals page for incoming alerts"
echo ""

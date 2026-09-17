#!/bin/bash
#
# Real-time Health Monitor - Diagnoses webhook failures
# Shows: Dashboard status, Tunnel status, Network, DNS, API auth
# Logs failures with timestamps
#

set +e
PROJECT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
cd "$PROJECT_DIR"

# Color codes
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
NC='\033[0m' # No Color

# Create logs directory
mkdir -p "$PROJECT_DIR/health_logs"
HEALTH_LOG="$PROJECT_DIR/health_logs/health_$(date +%Y%m%d).log"

log_event() {
    local level=$1
    local message=$2
    local timestamp=$(date '+%Y-%m-%d %H:%M:%S')
    echo "[${timestamp}] [$level] $message" >> "$HEALTH_LOG"

    case "$level" in
        ERROR)
            echo -e "${RED}❌ ${message}${NC}"
            ;;
        WARNING)
            echo -e "${YELLOW}⚠️  ${message}${NC}"
            ;;
        SUCCESS)
            echo -e "${GREEN}✅ ${message}${NC}"
            ;;
        INFO)
            echo -e "${CYAN}ℹ️  ${message}${NC}"
            ;;
    esac
}

# Get tunnel URL from morning_startup.sh or memory
TUNNEL_URL="https://firmware-exercise-create-pushed.trycloudflare.com"

echo ""
echo -e "${BLUE}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo -e "${BLUE}  REAL-TIME HEALTH MONITOR - $(date '+%H:%M:%S')${NC}"
echo -e "${BLUE}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo ""

# ============================================================================
# 1. DASHBOARD STATUS
# ============================================================================
echo -e "${BLUE}[1/7] DASHBOARD STATUS${NC}"
echo "─────────────────────────────────────────"

if pgrep -f "python.*web_dashboard" > /dev/null; then
    HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:5050/ 2>/dev/null)
    if [ "$HTTP_CODE" = "200" ]; then
        log_event SUCCESS "Dashboard running (HTTP 200)"
    else
        log_event WARNING "Dashboard process running but HTTP $HTTP_CODE"
    fi
else
    log_event ERROR "Dashboard process NOT running"
    echo -e "${YELLOW}   Fix: Run ./morning_startup.sh${NC}"
fi
echo ""

# ============================================================================
# 2. TUNNEL STATUS (Critical)
# ============================================================================
echo -e "${BLUE}[2/7] CLOUDFLARE TUNNEL${NC}"
echo "─────────────────────────────────────────"

# Check if cloudflared process is running
if pgrep -f cloudflared > /dev/null; then
    TUNNEL_PID=$(pgrep -f cloudflared)
    log_event SUCCESS "Tunnel process running (PID: $TUNNEL_PID)"

    # Test tunnel connectivity
    TUNNEL_CODE=$(curl -s -o /dev/null -w "%{http_code}" "$TUNNEL_URL" 2>/dev/null)
    if [ "$TUNNEL_CODE" = "200" ] || [ "$TUNNEL_CODE" = "301" ]; then
        log_event SUCCESS "Tunnel reachable (HTTP $TUNNEL_CODE)"
    else
        log_event ERROR "Tunnel HTTP $TUNNEL_CODE - connection unstable"
        echo -e "${YELLOW}   Tunnel URL: $TUNNEL_URL${NC}"
    fi
else
    log_event ERROR "Tunnel process NOT running (cloudflared not found)"
    echo -e "${YELLOW}   Fix: Restart tunnel with:${NC}"
    echo -e "${YELLOW}   /opt/homebrew/bin/cloudflared tunnel --url http://127.0.0.1:5050${NC}"
fi
echo ""

# ============================================================================
# 3. NETWORK CONNECTIVITY
# ============================================================================
echo -e "${BLUE}[3/7] NETWORK CONNECTIVITY${NC}"
echo "─────────────────────────────────────────"

# Check if WiFi is connected
WIFI_STATUS=$(networksetup -getairportnetwork 2>/dev/null | cut -d: -f2 | xargs)
if [ -n "$WIFI_STATUS" ]; then
    log_event SUCCESS "WiFi connected to: $WIFI_STATUS"
else
    log_event WARNING "No WiFi network detected"
fi

# Check internet connectivity
if ping -c 1 -t 2 8.8.8.8 > /dev/null 2>&1; then
    log_event SUCCESS "Internet reachable (Google DNS)"
else
    log_event ERROR "Internet unreachable - NO WiFi/network connection"
fi
echo ""

# ============================================================================
# 4. DNS RESOLUTION
# ============================================================================
echo -e "${BLUE}[4/7] DNS RESOLUTION${NC}"
echo "─────────────────────────────────────────"

DOMAIN=$(echo "$TUNNEL_URL" | cut -d'/' -f3)
if nslookup "$DOMAIN" > /dev/null 2>&1; then
    IP=$(nslookup "$DOMAIN" 2>/dev/null | grep "Address:" | tail -1 | awk '{print $2}')
    log_event SUCCESS "DNS resolves $DOMAIN → $IP"
else
    log_event ERROR "DNS cannot resolve $DOMAIN"
    echo -e "${YELLOW}   This breaks webhook delivery${NC}"
fi
echo ""

# ============================================================================
# 5. API AUTHENTICATION
# ============================================================================
echo -e "${BLUE}[5/7] UPSTOX API AUTHENTICATION${NC}"
echo "─────────────────────────────────────────"

if [ -f "$PROJECT_DIR/.env" ]; then
    TOKEN=$(grep "UPSTOX_ACCESS_TOKEN" "$PROJECT_DIR/.env" | cut -d'=' -f2 | tr -d "'" | head -c 20)
    if [ -n "$TOKEN" ]; then
        # Test with a quick API call
        TEST_RESPONSE=$(curl -s -o /dev/null -w "%{http_code}" \
            -H "Authorization: Bearer $(grep 'UPSTOX_ACCESS_TOKEN' $PROJECT_DIR/.env | cut -d'=' -f2 | tr -d "'")" \
            "https://api.upstox.com/v2/market-quote/ltp?instrument_key=NSE_FO%7C73964" 2>/dev/null)

        if [ "$TEST_RESPONSE" = "200" ]; then
            log_event SUCCESS "Upstox API authenticated"
        elif [ "$TEST_RESPONSE" = "401" ]; then
            log_event ERROR "Upstox token EXPIRED or INVALID"
            echo -e "${YELLOW}   Fix: Generate new token at https://developer.upstox.com/apps${NC}"
        else
            log_event WARNING "Upstox API returned HTTP $TEST_RESPONSE"
        fi
    else
        log_event ERROR "UPSTOX_ACCESS_TOKEN not found in .env"
    fi
else
    log_event ERROR ".env file not found"
fi
echo ""

# ============================================================================
# 6. RECENT WEBHOOK FAILURES (Last 10)
# ============================================================================
echo -e "${BLUE}[6/7] RECENT WEBHOOK FAILURES${NC}"
echo "─────────────────────────────────────────"

if [ -f "$PROJECT_DIR/dashboard.log" ]; then
    RECENT_ERRORS=$(tail -50 "$PROJECT_DIR/dashboard.log" | grep -i "webhook\|error" | tail -10)
    if [ -n "$RECENT_ERRORS" ]; then
        echo -e "${YELLOW}Last webhook errors:${NC}"
        echo "$RECENT_ERRORS" | while read line; do
            echo "  $line"
        done
    else
        log_event SUCCESS "No recent webhook errors in logs"
    fi
else
    log_event WARNING "dashboard.log not found"
fi
echo ""

# ============================================================================
# 7. SUMMARY & RECOMMENDATIONS
# ============================================================================
echo -e "${BLUE}[7/7] DIAGNOSIS SUMMARY${NC}"
echo "─────────────────────────────────────────"

DASHBOARD_OK=$(pgrep -f "python.*web_dashboard" > /dev/null && echo 1 || echo 0)
TUNNEL_OK=$(pgrep -f cloudflared > /dev/null && echo 1 || echo 0)
NETWORK_OK=$(ping -c 1 -t 2 8.8.8.8 > /dev/null 2>&1 && echo 1 || echo 0)

if [ "$DASHBOARD_OK" = "1" ] && [ "$TUNNEL_OK" = "1" ] && [ "$NETWORK_OK" = "1" ]; then
    echo -e "${GREEN}✅ ALL SYSTEMS OPERATIONAL${NC}"
    echo "   Webhooks should be working now"
else
    echo -e "${RED}⚠️  ISSUES DETECTED:${NC}"
    [ "$DASHBOARD_OK" = "0" ] && echo -e "   ${RED}✗${NC} Dashboard not running"
    [ "$TUNNEL_OK" = "0" ] && echo -e "   ${RED}✗${NC} Tunnel not running"
    [ "$NETWORK_OK" = "0" ] && echo -e "   ${RED}✗${NC} No internet connection"
fi

echo ""
echo -e "${BLUE}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo -e "Logs saved to: ${CYAN}$HEALTH_LOG${NC}"
echo -e "${BLUE}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo ""

# Return exit code: 0 if OK, 1 if issues
if [ "$DASHBOARD_OK" = "1" ] && [ "$TUNNEL_OK" = "1" ] && [ "$NETWORK_OK" = "1" ]; then
    exit 0
else
    exit 1
fi

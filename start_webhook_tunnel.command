#!/bin/bash
# Double-click this to (re)start the Cloudflare quick tunnel that exposes
# the webhook (POST /api/webhook/tradingview) publicly so TradingView can
# reach it.
#
# IMPORTANT — this is a free "quick tunnel" (no Cloudflare account/domain
# needed): every time it restarts, it gets a NEW random URL. Whenever you
# run this script, you must re-paste the printed URL into your TradingView
# alert's Webhook URL field (edit the alert, or delete + recreate it).
#
# Requires web_dashboard.py to already be running on port 5050
# (start_dashboard.command) — the tunnel just forwards to it.

cd "$(dirname "$0")"

pkill -f "cloudflared tunnel --url http://127.0.0.1:5050" 2>/dev/null
sleep 1

echo "=================================================="
echo " Starting Cloudflare quick tunnel -> localhost:5050"
echo "=================================================="

nohup cloudflared tunnel --url http://127.0.0.1:5050 > cloudflared.log 2>&1 &
disown

# Wait for the URL to appear in the log, then print it clearly.
for i in $(seq 1 30); do
    URL=$(grep -o 'https://[a-zA-Z0-9.-]*\.trycloudflare\.com' cloudflared.log | head -1)
    if [ -n "$URL" ]; then
        echo ""
        echo "=================================================="
        echo " Tunnel is up. Your webhook URL is:"
        echo ""
        echo "   $URL/api/webhook/tradingview"
        echo ""
        echo " Paste that into your TradingView alert's Webhook URL field."
        echo "=================================================="
        break
    fi
    sleep 1
done

if [ -z "$URL" ]; then
    echo "Tunnel did not report a URL within 30s — check cloudflared.log"
fi

echo ""
echo "Safe to close this window — the tunnel keeps running in the background."
echo "Press any key to close..."
read -n 1

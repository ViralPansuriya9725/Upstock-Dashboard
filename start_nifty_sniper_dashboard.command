#!/bin/bash
# Double-click to start the Sniper NIFTY entry/exit dashboard on port 5052.
# It reuses the access token already in .env, so if you've already run
# Start Dashboard today you can skip the login — otherwise this logs you in.

cd "$(dirname "$0")"
source venv/bin/activate

pkill -f "nifty_sniper_dashboard.py" 2>/dev/null
lsof -ti:5052 | xargs kill -9 2>/dev/null

# Reuse today's token if auth.py already ran; only log in when it's missing.
if ! grep -q "^UPSTOX_ACCESS_TOKEN=." .env 2>/dev/null; then
    echo "=================================================="
    echo " Upstox login (no token found in .env)"
    echo "=================================================="
    python3 auth.py
fi

echo ""
echo "=================================================="
echo " Starting Sniper NIFTY dashboard (background)"
echo "=================================================="

nohup python3 -u nifty_sniper_dashboard.py > nifty_sniper_dashboard.log 2>&1 &
DASHBOARD_PID=$!
disown

sleep 3
open "http://127.0.0.1:5052"

echo ""
echo "Sniper NIFTY dashboard is running in the background (PID $DASHBOARD_PID)."
echo "You can close this Terminal window now — it will keep running."
echo "To stop it later, click the 'Stop Dashboard' button on the webpage."
echo "Logs are in nifty_sniper_dashboard.log."
echo ""
echo "Note: if your token expired overnight, run Start Dashboard first to log in."

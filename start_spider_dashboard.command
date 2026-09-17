#!/bin/bash
# Double-click to start the Spider Algo dashboard on port 5051.
# It reuses the access token already in .env, so if you've already run
# Start Dashboard today you can skip the login — otherwise this logs you in.

cd "$(dirname "$0")"
source venv/bin/activate

pkill -f "spider_dashboard.py" 2>/dev/null
lsof -ti:5051 | xargs kill -9 2>/dev/null

# Reuse today's token if auth.py already ran; only log in when it's missing.
if ! grep -q "^UPSTOX_ACCESS_TOKEN=." .env 2>/dev/null; then
    echo "=================================================="
    echo " Upstox login (no token found in .env)"
    echo "=================================================="
    python3 auth.py
fi

echo ""
echo "=================================================="
echo " Starting Spider Algo dashboard (background)"
echo "=================================================="

nohup python3 -u spider_dashboard.py > spider_dashboard.log 2>&1 &
DASHBOARD_PID=$!
disown

sleep 3
open "http://127.0.0.1:5051"

echo ""
echo "Spider Algo dashboard is running in the background (PID $DASHBOARD_PID)."
echo "You can close this Terminal window now — it will keep running."
echo "To stop it later, click the 'Stop Dashboard' button on the webpage."
echo "Logs are in spider_dashboard.log."
echo ""
echo "Note: if your token expired overnight, run Start Dashboard first to log in."

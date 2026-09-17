#!/bin/bash
# Double-click this each morning: logs you in, then starts the live
# dashboard as a fully detached background process. Once you see the
# "safe to close" message, you can close this Terminal window entirely —
# the dashboard keeps running in the background regardless.

cd "$(dirname "$0")"
source venv/bin/activate

# Kill any leftover dashboard/auth process from a previous run so today's
# session always starts clean with a fresh token — never silently reuses
# yesterday's expired one.
pkill -f "web_dashboard.py" 2>/dev/null
pkill -f "python3 auth.py" 2>/dev/null
lsof -ti:5050 | xargs kill -9 2>/dev/null
lsof -ti:3000 | xargs kill -9 2>/dev/null

echo "=================================================="
echo " Step 1 of 2: Upstox login"
echo "=================================================="
python3 auth.py

echo ""
echo "=================================================="
echo " Step 2 of 2: Starting live dashboard (background)"
echo "=================================================="

# nohup + disown detach the process from this Terminal session, so
# closing the window does NOT send it a hangup signal.
# -u = unbuffered output, so log messages actually reach dashboard.log
# immediately instead of sitting in a buffer that gets lost when /stop
# force-exits the process.
nohup python3 -u web_dashboard.py > dashboard.log 2>&1 &
DASHBOARD_PID=$!
disown

sleep 3
open "http://127.0.0.1:5050"

echo ""
echo "Dashboard is running in the background (PID $DASHBOARD_PID)."
echo "You can close this Terminal window now — the dashboard will keep running."
echo "To stop it later, click the 'Stop Dashboard' button on the webpage itself."
echo "Logs are being written to dashboard.log if you ever need to check them."

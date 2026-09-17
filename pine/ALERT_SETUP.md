# TradingView Alert Setup — NIFTY/BANKNIFTY Signal Engine

Per architecture doc section 59. Do this once per instrument (NIFTY and
BANKNIFTY need two separate chart setups, each with its own alert).

1. Open TradingView (Desktop or web).
2. Open the Pine Editor, paste `nifty_banknifty_signal_engine.pine`, and
   click **Compile**. Fix any errors before continuing (there shouldn't be
   any — this exact file was compiled clean during Phase 1 development).
3. **Add to chart** — open the NIFTY chart first.
4. In the indicator's settings (gear icon):
   - **Instrument**: select `NIFTY` (must match the chart it's on)
   - **Webhook secret**: paste the exact value of `TRADINGVIEW_WEBHOOK_SECRET`
     from your project's `.env` file
   - Set your chart's timeframe to the execution timeframe you want
     (5-minute is the suggested default) — the script reads
     `timeframe.period` directly, no separate input needed for this
   - Review the Higher-Timeframe input (default 60 = 1 hour) and everything
     else under Mode/Weights/Risk if you want non-default behavior
5. **Create alert** (Alt+A, or the alarm-clock icon):
   - Condition: **NIFTY/BANKNIFTY Signal Engine** → **"Any alert() function call"**
     (this is what makes ONE alert cover every event type — PRE_BUY, BUY,
     EXIT, STOP_LOSS, etc. — instead of creating a dozen separate alerts)
   - Options: **Once Per Bar Close** at the alert level too (belt-and-
     suspenders on top of the script's own `alert.freq_once_per_bar_close`
     for confirmed events — PRE-signals still fire via the script's own
     `alert.freq_once_per_bar`, which this outer setting does not block)
   - **Expiration**: set to "Open-ended" so it keeps running — TradingView
     alerts run server-side and continue firing even with the chart or
     TradingView itself closed
   - **Webhook URL**: your backend's public URL, e.g.
     `https://<your-tunnel-or-domain>/api/webhook/tradingview`
     (this needs the Cloudflare Tunnel — or whatever public exposure you
     choose — set up first; `http://127.0.0.1:5050/...` only works if
     TradingView's alert servers can literally reach that address, which
     your local Mac's `127.0.0.1` is not)
   - Leave the **Message** field as the default `{{strategy.order.alert_message}}`
     placeholder or empty — this script builds and sends the full JSON body
     itself via `alert()`, so nothing needs to be typed into this field.
   - Save.
6. Repeat steps 3–5 on the BANKNIFTY chart, with **Instrument** set to
   `BANKNIFTY` in that copy of the indicator.

## Important: alerts snapshot the script at creation time

Per architecture doc section 59 — **editing the Pine script or its inputs
after an alert is already running does NOT update that alert.** TradingView
stores a snapshot of the script + inputs at the moment the alert was
created. If you change the script (a bug fix, a new weight, a threshold
tweak), you must **delete the old alert and create a new one** from the
updated script — there is no "update in place."

## Verifying it's working

- Watch `dashboard.log` (or the terminal running `web_dashboard.py`) for
  lines like `[signal-worker] SIG-NIFTY-... -> PRE_BUY (event=PRE_BUY)`.
- `GET http://127.0.0.1:5050/api/signals/live` should show the signal.
- A desktop notification should fire (reusing the existing `notify.py`).
- If nothing arrives: check TradingView's **Alerts** panel — a fired alert
  shows its delivery status (including webhook failures) under the alert's
  own log, which is the fastest way to tell "the condition never triggered"
  from "it triggered but the webhook call itself failed."

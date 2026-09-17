# 🚀 Upstox Automated Trading System & Dashboard

A production-grade, event-driven automated trading platform for **NSE Options (NIFTY & BANKNIFTY)** integrated with **TradingView** webhooks and the **Upstox API v2**.

---

## 🏗️ System Architecture

```mermaid
flowchart TD
    TV["TradingView Charts<br/>(NIFTY / BANKNIFTY)"] -->|"EMA / ADX Strategy<br/>(Fires Alert)"| WH["Webhook Alert<br/>(JSON with HMAC Secret)"]
    WH -->|"HTTPS POST"| CF["Cloudflare Tunnel<br/>(quick tunnel / domain)"]
    CF -->|"Route to :5050"| FLASK["Flask Webhook Receiver<br/>(/api/webhook/tradingview)"]
    FLASK -->|"Validate Secret & Timestamp"| Q["In-Memory Queue"]
    Q -->|"Worker Thread"| DEDUP["Dedup & Cooldown Engine"]
    DEDUP -->|"Promote State"| RISK["Risk Circuit Breaker<br/>(Loss Limit, Consec. Losses, Trades/Day)"]
    RISK -->|"Checks Passed"| EXEC["Broker Execution Engine<br/>(app/engine/broker_execution.py)"]
    EXEC -->|"Auto BUY / ATM Strike"| UPSTOX["Upstox API v2<br/>(/v2/order/place)"]
    EXEC -->|"Auto SELL / Square Off"| UPSTOX
    UPSTOX -->|"Real Execution"| NSE["NSE Options Market"]
    EXEC -->|"Audit & State"| DB[("SQLite: signal_system.db")]
    DB -->|"Live Refresh (5s)"| UI["Live Dashboard UI<br/>(http://127.0.0.1:5050/signals)"]
```

---

## ✨ Features

- **Automated Order Execution**: Real-time execution of ATM Call/Put options based on confirmed TradingView strategy signals.
- **Automated Lifecycle Exits**: Automatically squares off open positions upon receiving `EXIT`, `STOP_LOSS`, `TARGET_1/2/3`, or reverse signals.
- **Double Safety Gate**: Requires both `LIVE_TRADING_ENABLED=true` in `.env` and `trading_mode: LIVE` in the database to fire real orders. Otherwise, operates safely in simulated `PAPER` mode.
- **Robust Risk Circuit-Breaker**:
  - Daily loss limit (-2% max of capital)
  - Max consecutive loss breaker (stops after 3 consecutive losses)
  - Maximum daily trades limit
  - Fixed lot or capital risk-based sizing
- **Cloudflare Tunnel Routing**: Securely forwards webhooks from TradingView to localhost without opening router ports or requiring a static public IP.
- **Live P&L & Emergency Controls**: Real-time unrealized and realized P&L tracking with one-click emergency square-off directly from the dashboard.
- **Heikin Ashi & Multi-Timeframe Confirmation**: Supports multi-timeframe analysis (5m, 15m, 1h, 1d) with Heikin Ashi trend filtering.

---

## 📋 Quick Start

### 1. Prerequisites
- Python 3.9+
- Upstox Developer Account with API Key & Secret
- [Cloudflared CLI](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/) (`brew install cloudflared`)

### 2. Environment Setup
Clone the repository and copy the environment template:
```bash
cp .env.example .env
```
Fill in your credentials in `.env`:
```ini
UPSTOX_API_KEY=your_api_key
UPSTOX_API_SECRET=your_api_secret
UPSTOX_REDIRECT_URI=http://127.0.0.1:3000/callback
UPSTOX_ACCESS_TOKEN=your_upstox_jwt_token
TRADINGVIEW_WEBHOOK_SECRET=your_webhook_shared_secret
LIVE_TRADING_ENABLED=false   # Set to true only when ready for real-money execution
```

### 3. Install Dependencies
```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### 4. Start the System
Use the automated morning startup script:
```bash
./morning_startup.sh
```
Or start manually:
```bash
# Start Flask Dashboard
caffeinate -i ./venv/bin/python3 -u web_dashboard.py

# In a separate terminal, expose via Cloudflare tunnel:
./start_webhook_tunnel.command
```

Open your browser to:
- **Signals & Automated System**: [http://127.0.0.1:5050/signals](http://127.0.0.1:5050/signals)
- **Watchlist & Paper Trader**: [http://127.0.0.1:5050/](http://127.0.0.1:5050/)

---

## 📡 TradingView Webhook Configuration

1. In TradingView, create an alert on your strategy (e.g. `EMA/ADX Strategy`).
2. Set **Webhook URL** to your Cloudflare tunnel URL:
   ```
   https://<your-tunnel-subdomain>.trycloudflare.com/api/webhook/tradingview
   ```
3. Set the **Message Body** (JSON format):
   ```json
   {
     "secret": "your_webhook_shared_secret",
     "event": "{{strategy.order.action}}",
     "instrument": "NIFTY",
     "timeframe": "15",
     "price": {{close}},
     "timestamp": "{{timenow}}",
     "source": "ema_adx_strategy"
   }
   ```

Supported `event` types:
- `BUY` / `SELL` (Opens ATM CE/PE position; automatically squares off any opposing position)
- `EXIT` / `STOP_LOSS` / `TARGET_1` / `TARGET_2` / `TARGET_3` (Automatically squares off open position)

---

## ⚙️ Risk Management Parameters

All risk parameters are enforced inside `app/engine/risk_engine.py` before any order is dispatched:

| Parameter | Default | Description |
|---|---|---|
| `capital` | ₹100,000 | Baseline trading capital |
| `max_daily_loss_pct` | 2.0% | Halts all trading if realized losses reach 2% of capital |
| `max_consecutive_losses` | 3 | Halts trading if 3 consecutive losing trades occur |
| `max_trades_per_day` | 6 | Daily cap on total opened trades |
| `fixed_lots` | 1 | Fixed lots per trade (configurable in Dashboard) |
| `product_type` | NRML (`D`) | Multi-day carry-forward options contract |

---

## 🔒 Security Best Practices

- **Never commit `.env` or database files**: Protected via `.gitignore`.
- **Secret Verification**: Webhooks are authenticated with constant-time HMAC comparison.
- **Timestamp Freshness**: Payloads older than 60 seconds are rejected to prevent replay attacks.
- **Rate Limiting**: Webhook endpoints are rate-limited to 30 requests/minute per IP.

---

## 📄 License
MIT License

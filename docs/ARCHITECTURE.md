# NIFTY/BANKNIFTY Signal System — Architecture

Status: **Phase 0 and Phase 1 complete** (2026-09-08).

## Phase 1 — Pine Script v6 signal engine

`pine/nifty_banknifty_signal_engine.pine` — implements every module from
this doc's original design (Trend/Momentum/VWAP/Volume/ADX/ATR/Structure/
S-R/ORB/Breakout/HTF/candle-confirmation), the weighted scoring system,
the PRE_BUY/PRE_SELL → BUY/SELL → TP1/TP2/TP3/EXIT/STOP_LOSS/
SETUP_CANCELLED state machine, and `alert()` calls matching the webhook
JSON schema exactly (including `secret`, `signal_id`, `bar_status`,
`score_breakdown`).

Saved to TradingView as **"NIFTY/BANKNIFTY Signal Engine"**
(`USER;58c47feb58ff4c6ebf3d182e6f581c78`) — a genuinely new script, no
existing script touched (this project has ~13 other saved scripts from
unrelated work; verified via `pine_list_scripts` before and after every
save). Compiles clean — verified twice independently via
`pine_get_errors` (not just the compile button's own report, which once
showed a stale error after a rename/save that a fresh source-push and
recompile cleared).

**One real Pine gotcha hit and fixed during this phase:** a user-defined
function (`buildAlertJson`) took `float` parameters that some call sites
passed as bare `na`. Pine's fix isn't just wrapping each call site in
`float(na)` inline — that alone still tripped "should be explicitly
typified" errors here. The reliable fix was a single pre-declared typed
variable (`noPrice = float(na)`) reused across every call site, so the
function's parameter types resolve unambiguously from one consistent
source rather than many inline casts.

Setup instructions: `pine/ALERT_SETUP.md`. Not yet done: attaching it to
a live chart for visual confirmation (deferred — the chart available in
this session has 12 unrelated indicators already loaded from other work,
and forcing an attach via UI automation risked disturbing that setup;
add it manually via Indicators → My Scripts).

## Multiple strategies, one dashboard — `Signal.source`

As of 2026-09-08, the system supports more than one independent Pine
script feeding the same instrument without their signals colliding.
Every `Signal`/`SignalEvent` carries a `source` slug (e.g.
`"nifty_banknifty_engine"`, `"ema_adx_strategy"`) — set by the Pine
script itself in the webhook JSON's `"source"` field, defaulting to
`"nifty_banknifty_engine"` if omitted (keeps old payloads working).
Dedup, cooldown, and the PRE_→CONFIRMED promotion lookup in
`app/engine/signal_state.py` / `dedup.py` are all scoped by
`(instrument, source)`, not just `instrument` — so two strategies can
each hold their own PRE_BUY/BUY_CONFIRMED/etc. state on the same
instrument at once, fully independently.

`get_market_status()` shows one card per `(instrument, source)` combo
that has ever sent a signal, plus a baseline card per active instrument
for the default engine — so a new strategy's card appears on its own
automatically the first time it fires, no dashboard code change needed.

**Auto-execution is per-signal, not coordinated across sources**: if two
strategies both fire BUY on the same instrument, `execute_signal()` opens
a separate paper (or live) position for each — they are not merged into
one. The risk-engine circuit breaker (daily loss / max trades /
consecutive losses) IS shared globally across all sources on purpose —
real capital is shared regardless of which strategy caused a loss.

First strategy added this way: `EMA/ADX Strategy + Volume-Locked
Backtest` (a pre-existing, independent Pine strategy of the user's — not
part of the original signal-engine build) — extended with an ATM strike
table (0.2% tolerance, configurable) and the same webhook wiring,
tagged `source="ema_adx_strategy"`. It has no PRE-signal concept and no
fixed SL/TP (its exit is a plain SMA cross) — those fields are sent as
`null` rather than invented.

## Webhook exposure — decided: quick tunnel (no domain)

Confirmed: no domain available, so this uses Cloudflare's free "quick
tunnel" rather than a named tunnel with a stable hostname.

- **Start/restart**: `start_webhook_tunnel.command` (matches the existing
  `start_dashboard.command` convention) — run it after `web_dashboard.py`
  is already up on port 5050. It prints the webhook URL to paste into
  TradingView.
- **Known limitation, accepted for now**: every restart gets a brand-new
  random `*.trycloudflare.com` URL. Whenever the tunnel restarts (Mac
  reboot, `cloudflared` crash, manually re-run), **the TradingView
  alert's Webhook URL must be updated to match** — there's no way around
  this without a domain on Cloudflare (a named tunnel) or a small
  always-on cloud host, both previously offered and declined for now.
- **Verified working** (2026-09-08): a real webhook POST through the
  tunnel round-tripped in 636ms and was correctly processed by the
  worker.
- Revisit this decision if the tunnel's instability becomes a real
  problem in practice — the two alternatives are already designed for
  (named tunnel needs only a domain; small-host deploy needs only
  picking a provider), neither requires re-architecting anything else. This supersedes the original
chat proposal on one point: everything below runs **inside the existing
`web_dashboard.py` process on port 5050** (started via
`start_dashboard.command`), not a separate app — per explicit instruction,
this system must not duplicate that entrypoint.

This is not a system that guarantees profits. Signal "scores"/"confidence"
describe how many configured conditions currently agree, not a probability
of winning — see `app/config.py`'s `score_buckets` and the dashboard's
planned "Signal Strength" labeling (Phase 4).

## What exists today (Phase 0)

```
TradingView (Phase 1 — not yet built)
     │ HTTPS POST, JSON (see schema below)
     ▼
POST /api/webhook/tradingview   (app/api/webhook.py)
     │ security.validate_webhook(): rate limit → schema → secret → timestamp
     │ enqueue()  — returns 200 in <1ms either way, well inside TV's 3s cutoff
     ▼
app/worker.py (background daemon thread, started in web_dashboard.py's __main__)
     │ dedup.check() — exact-duplicate + cooldown (promotion-aware, see below)
     │ signal_state.apply_event() — upserts Signal, appends SignalEvent (audit trail)
     │ notify.desktop.notify_signal() — reuses existing notify.py (macOS)
     ▼
signal_system.db (SQLite, separate file from paper_trades.csv/open_positions.json)
     ▲
GET /api/signals/live | /history | /<id> | /api/instruments   (app/api/signals.py)
```

Run: same as always — `start_dashboard.command`, or directly
`python3 -u web_dashboard.py`. DB tables and the NIFTY/BANKNIFTY instrument
rows are created automatically on startup (`init_db()` + `seed_instruments()`
in the `__main__` block).

## Database (`app/db/models.py`)

`instruments`, `strategy_configs`, `signals`, `signal_events`, `trades`,
`backtests`, `alerts`, `notifications`, `market_snapshots`,
`option_chain_snapshots`, `users`. `signals.signal_id` is the join key
everywhere, format `SIG-{INSTRUMENT}-{YYYYMMDD}-{HHMMSS}-{seq}`.

`instruments` is seeded from `index_watchlist.py` (same instrument keys the
rest of the project already uses) plus lot_size/strike_step **read from the
real `instruments.csv` NSE_FO data**, not typed from memory — see
`app/db/seed.py`'s comment for the exact verification done (NIFTY lot
size=65, strike step=50; BANKNIFTY lot size=30, strike step=100, as of
2026-09-08). These are seed data, editable later, never hardcoded into
scoring/selection logic.

## Signal state machine (`app/engine/signal_state.py`)

Webhook event → internal state:

| event | state |
|---|---|
| PRE_BUY / PRE_SELL | PRE_BUY / PRE_SELL |
| BUY / SELL | BUY_CONFIRMED / SELL_CONFIRMED |
| TARGET_1/2/3 | TP1/TP2/TP3 |
| TRAILING_STOP | TRAILING_STOP |
| EXIT / STOP_LOSS / SETUP_CANCELLED | (terminal) |

**Promotion, not duplication:** a `BUY`/`SELL` with no `signal_id` looks up
the most recent open `PRE_BUY`/`PRE_SELL` for the same instrument+timeframe+
direction and promotes *that* row, instead of minting a rival signal. This
was caught and fixed during Phase 0 testing (see git history / session
notes) — without it, every confirmed signal following its own pre-signal
was being dropped as a false "duplicate." Once Phase 1's Pine script
carries a stable `signal_id` across a setup's alerts, this lookup becomes
a safety net rather than the primary path.

## Dedup & cooldown (`app/engine/dedup.py`)

- **Exact duplicate**: same instrument+event+price within 15s → dropped
  (handles TradingView retries).
- **Cooldown**: a new BUY/SELL is only blocked by an existing *confirmed*
  active signal (BUY_CONFIRMED/SELL_CONFIRMED/TRADE_ACTIVE/TP1/TP2/
  TRAILING_STOP) in the same direction within `alert_cooldown_minutes`
  (default 5) — deliberately excludes PRE_ states so promotion works.

## Security (`app/security.py`)

Order: rate limit (30 req/60s/IP) → schema (`event` ∈ allowed set,
`instrument` ∈ {NIFTY, BANKNIFTY}) → shared secret (constant-time compare,
`TRADINGVIEW_WEBHOOK_SECRET` env var — never in frontend code) → timestamp
freshness (reject >60s old, replay protection). All tested in Phase 0
(§74 matrix): wrong secret → 401, stale timestamp → 400, unknown event/
instrument → 400, malformed JSON → 400, duplicate → silently dropped by
the worker (webhook itself still returns 200 fast, per spec).

## Webhook JSON schema

See architecture chat message from 2026-09-08 for the full annotated
example — the required fields are `secret`, `event`, `instrument`,
`timeframe`, `timestamp`, `price`; everything else (`signal_score`,
`direction`, `entry`, `stop_loss`, `target_1/2/3`, `risk_reward`,
`score_breakdown`, `reason`, `bar_status`) is optional and populated by
Pine once Phase 1 exists.

## Config (`app/config.py`)

`get_active_config()` lazily seeds and returns the active
`strategy_configs` row — weights, score buckets, EMA/RSI/ADX/ATR/volume
settings, risk limits, SL/TP method, cooldown, session windows,
notification channel toggles. Nothing here is hardcoded into engine logic;
everything reads from this dict so Settings (Phase 4) can change behavior
without a redeploy.

## Auto-execution (`app/engine/broker_execution.py`, `app/engine/risk_engine.py`)

Every confirmed BUY/SELL now automatically opens a position — real ATM
strike/premium via `options_lookup.py` + `upstox_client.get_ltp` (same
calls the existing paper trader already runs daily), sized by the same
risk-amount/(premium×lot_size) convention as `web_dashboard.py`'s
`open_position()`. A `Trade` row is written either way.

**Real broker orders are gated by two independent switches that must
both agree:**
1. `.env`'s `LIVE_TRADING_ENABLED=true` — requires editing a file and
   restarting the process; not reachable from the dashboard or any API.
2. The active `strategy_configs.trading_mode == "LIVE"` (default `"PAPER"`).

Anything less than both → simulated PAPER fill, no real Upstox order call
at all. `upstox_client.py`'s original "no order-placement calls in
here — paper-trading only" comment stays true; the real
`/v2/order/place` call lives only in `broker_execution._place_real_order`.

**Status: LIVE as of 2026-09-08.** Both switches were flipped on with
explicit, informed user confirmation (shown the exact consequence —
"real orders placed automatically whenever a signal fires" — before
agreeing). Verified via `is_live_enabled()` returning `True` after the
restart, with no order placed as part of that check. Real signals still
can't reach the webhook yet regardless (TradingView alerts remain
blocked by the account's Basic-plan technical-alert limit, see the
webhook-exposure section below) — the only way anything fires right now
is a manual/test webhook, which is exactly why manual test signals
(`simulate_signals.sh` etc.) must NOT be sent anymore while this stays
on, since they'd now place real orders instead of paper ones. To revert
to paper: set `LIVE_TRADING_ENABLED=false` and restart — either switch
alone reverting is enough, since both must agree.

A minimal risk circuit breaker (`risk_engine.check_can_trade`) runs before
every execution attempt, PAPER or LIVE — daily loss limit, max
trades/day, max consecutive losses (from `config.risk`). Tripping it
returns `TRADING_DISABLED` and blocks the order; this is deliberately
exercised in PAPER mode already, since it needs to be proven correct
before it's ever the only thing standing between the system and a real
loss.

Verified live (2026-09-08): a real webhook correctly triggered strike
resolution, then hit an actual Upstox rate limit (429) on the premium
fetch — the system correctly returned `DATA_UNAVAILABLE` and wrote **no**
trade row, rather than faking a fill (architecture doc section 70). Full
happy-path confirmation is pending a moment when the shared Upstox rate
budget isn't saturated by the live feed's own polling.

## What's NOT built yet (later phases, unchanged from the original plan)

Pine Script v6 signal engine (Phase 1) — until it exists, BUY/SELL events
only arrive via manual test webhooks. Telegram/email dispatch with
priority routing, SL/TP-tier order management (trailing stop, TP1/2/3
partial exits) (Phase 3), dashboard UI sections — market status cards,
live/pre-signal panels, signal tape, detail modal, SSE push (Phase 4),
backtest parity harness + walk-forward + Monte Carlo (Phase 5),
analytics/system-health/audit-log views (Phase 6), full hardening pass
(Phase 7).

**Open item carried over, still unresolved:** exposing this webhook
publicly for real TradingView alerts (Cloudflare Tunnel, defaulted in
chat) hasn't been set up yet — not needed until Phase 1 produces a real
Pine script to point at it.

"""
Webhook auth + basic hardening for /api/webhook/tradingview.

TradingView alerts can't send custom HTTP headers, so the shared secret
travels inside the JSON body itself (the "secret" field) — this checks it
with a constant-time comparison, rejects stale timestamps (replay
protection), and rate-limits by source IP as a floor against payload
floods. None of this needs to be fast/complex: the webhook handler's only
real job is verify-and-enqueue in well under TradingView's 3s cutoff.
"""
import hmac
import os
import time
from collections import defaultdict, deque

WEBHOOK_SECRET = os.environ.get("TRADINGVIEW_WEBHOOK_SECRET", "")
MAX_TIMESTAMP_AGE_SECONDS = 60          # reject alerts older than this (clock drift + real network delay only)
RATE_LIMIT_WINDOW_SECONDS = 60
RATE_LIMIT_MAX_REQUESTS = 30            # generous — a handful of signals/min across NIFTY+BANKNIFTY, never 30/min in practice

_request_log: dict[str, deque] = defaultdict(deque)

ALLOWED_EVENTS = {
    "PRE_BUY", "PRE_SELL", "BUY", "SELL", "EXIT", "STOP_LOSS",
    "TARGET_1", "TARGET_2", "TARGET_3", "TRAILING_STOP", "SETUP_CANCELLED",
}
ALLOWED_INSTRUMENTS = {"NIFTY", "BANKNIFTY"}


class WebhookRejected(Exception):
    def __init__(self, reason: str, status: int = 400):
        self.reason = reason
        self.status = status
        super().__init__(reason)


def verify_secret(payload: dict) -> None:
    if not WEBHOOK_SECRET:
        raise WebhookRejected("server misconfigured: TRADINGVIEW_WEBHOOK_SECRET not set", 500)
    supplied = str(payload.get("secret", ""))
    if not hmac.compare_digest(supplied, WEBHOOK_SECRET):
        raise WebhookRejected("invalid secret", 401)


def verify_timestamp(payload: dict) -> None:
    raw = payload.get("timestamp")
    if raw is None:
        raise WebhookRejected("missing timestamp", 400)
    try:
        # TradingView's {{timenow}} is epoch milliseconds.
        ts_seconds = float(raw) / 1000.0 if float(raw) > 1e12 else float(raw)
    except (TypeError, ValueError):
        raise WebhookRejected("unparseable timestamp", 400)
    age = time.time() - ts_seconds
    if age > MAX_TIMESTAMP_AGE_SECONDS:
        raise WebhookRejected(f"stale timestamp ({age:.0f}s old) — possible replay", 400)
    if age < -10:  # small tolerance for clock skew
        raise WebhookRejected("timestamp is in the future", 400)


def validate_schema(payload: dict) -> None:
    event = payload.get("event")
    instrument = payload.get("instrument")
    if event not in ALLOWED_EVENTS:
        raise WebhookRejected(f"unknown event type: {event!r}", 400)
    if instrument not in ALLOWED_INSTRUMENTS:
        raise WebhookRejected(f"unknown instrument: {instrument!r}", 400)


def check_rate_limit(source_ip: str) -> None:
    now = time.time()
    log = _request_log[source_ip]
    while log and now - log[0] > RATE_LIMIT_WINDOW_SECONDS:
        log.popleft()
    if len(log) >= RATE_LIMIT_MAX_REQUESTS:
        raise WebhookRejected("rate limit exceeded", 429)
    log.append(now)


def validate_webhook(payload: dict, source_ip: str) -> None:
    """Raises WebhookRejected on any failure. Order matters: cheapest/
    least-sensitive checks first so a flood of garbage requests doesn't
    burn cycles on secret comparison."""
    check_rate_limit(source_ip)
    validate_schema(payload)
    verify_secret(payload)
    verify_timestamp(payload)

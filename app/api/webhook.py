"""
POST /api/webhook/tradingview — the one endpoint TradingView actually
calls. Everything here must be fast: validate, enqueue, return. All
heavier work happens in app/worker.py on a background thread.
"""
import time

from flask import Blueprint, jsonify, request

from app import security
from app.worker import enqueue

webhook_bp = Blueprint("webhook", __name__, url_prefix="/api/webhook")


@webhook_bp.route("/tradingview", methods=["POST"])
def tradingview_webhook():
    start = time.monotonic()
    payload = request.get_json(silent=True)
    if payload is None:
        return jsonify({"status": "error", "message": "invalid or missing JSON body"}), 400

    source_ip = request.headers.get("X-Forwarded-For", request.remote_addr)
    try:
        security.validate_webhook(payload, source_ip)
    except security.WebhookRejected as e:
        return jsonify({"status": "rejected", "message": e.reason}), e.status

    enqueue(payload)
    elapsed_ms = (time.monotonic() - start) * 1000
    return jsonify({"status": "accepted", "elapsed_ms": round(elapsed_ms, 1)}), 200

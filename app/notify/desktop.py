"""
Thin wrapper around the existing notify.py (macOS terminal-notifier) so
the signal worker doesn't hand-format notification strings inline. This
is Phase 0's only wired-up channel — Telegram/email dispatching with
priority + cooldown routing (architecture doc sections 33-35) is Phase 3.
"""
from notify import send_notification

_TITLES = {
    "PRE_BUY": "🟡 PRE-BUY", "PRE_SELL": "🟠 PRE-SELL",
    "BUY": "🟢 BUY CONFIRMED", "SELL": "🔴 SELL CONFIRMED",
    "EXIT": "🔵 EXIT", "STOP_LOSS": "🔴 STOP LOSS",
    "TARGET_1": "🟢 TARGET 1", "TARGET_2": "🟢 TARGET 2", "TARGET_3": "🟢 TARGET 3",
    "TRAILING_STOP": "🔵 TRAILING STOP", "SETUP_CANCELLED": "⚪ SETUP CANCELLED",
}
_SOUNDS = {"STOP_LOSS": "Basso", "BUY": "Glass", "SELL": "Glass"}


def notify_signal(instrument: str, event: str, state: str, score=None,
                   entry=None, stop_loss=None, target_1=None, signal_id=None):
    title = f"{_TITLES.get(event, event)} — {instrument}"
    parts = []
    if score is not None:
        parts.append(f"Score {score}/100")
    if entry is not None:
        parts.append(f"Entry {entry}")
    if stop_loss is not None:
        parts.append(f"SL {stop_loss}")
    if target_1 is not None:
        parts.append(f"TP1 {target_1}")
    message = " | ".join(parts) if parts else state
    send_notification(title, message, sound=_SOUNDS.get(event, "Pop"))

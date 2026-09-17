"""
Background consumer for webhook payloads. The Flask view in
app/api/webhook.py only validates + enqueues + returns — this thread does
the actual (slightly) heavier work, so TradingView's request never waits
on it and can't hit the 3-second cancel window.
"""
import queue
import threading
import traceback

from app.config import get_active_config
from app.db.session import get_session
from app.engine import dedup
from app.engine.broker_execution import execute_exit, execute_signal
from app.engine.signal_state import apply_event
from app.notify.desktop import notify_signal

webhook_queue: "queue.Queue[dict]" = queue.Queue()

_worker_thread = None


def _process_one(payload: dict):
    config = get_active_config()
    cooldown = config.get("alert_cooldown_minutes", 5)

    try:
        dedup.check(payload, cooldown_minutes=cooldown)
    except dedup.DuplicateSignal as e:
        print(f"[signal-worker] dropped: {e}")
        return

    with get_session() as session:
        signal = apply_event(session, payload)
        session.flush()
        signal_id, instrument, event, state = signal.signal_id, signal.instrument, payload["event"], signal.state
        score, entry, sl, tp1 = signal.score, signal.entry, signal.stop_loss, signal.target_1
        price = signal.price_at_signal

    notify_signal(instrument=instrument, event=event, state=state, score=score,
                  entry=entry, stop_loss=sl, target_1=tp1, signal_id=signal_id)
    print(f"[signal-worker] {signal_id} -> {state} (event={event})")

    # Auto-execution:
    # 1. Confirmed BUY/SELL opens an ATM option position (after closing opposing positions)
    if event in ("BUY", "SELL") and price is not None:
        exec_result = execute_signal(signal_id, instrument, event, price)
        print(f"[signal-worker] execution: {exec_result}")
        if exec_result["status"] in ("TRADING_DISABLED", "ERROR", "DATA_UNAVAILABLE"):
            notify_signal(instrument=instrument, event=exec_result["status"], state=exec_result["reason"])

    # 2. Lifecycle exits: EXIT, STOP_LOSS, TARGET_1/2/3, SETUP_CANCELLED auto-square off open positions
    elif event in ("EXIT", "STOP_LOSS", "SETUP_CANCELLED", "TARGET_1", "TARGET_2", "TARGET_3"):
        exit_results = execute_exit(signal_id=signal_id, instrument=instrument, reason=event)
        if exit_results:
            print(f"[signal-worker] auto-exit executed: {exit_results}")
            for er in exit_results:
                pnl_str = f"P&L: Rs {er.get('pnl', 0):,.2f}"
                notify_signal(instrument=instrument, event=f"EXIT-{event}", state=f"{er.get('tradingsymbol')} {pnl_str}")


def _run():
    while True:
        payload = webhook_queue.get()
        try:
            _process_one(payload)
        except Exception:
            print("[signal-worker] error processing payload:")
            traceback.print_exc()
        finally:
            webhook_queue.task_done()


def start_worker():
    global _worker_thread
    if _worker_thread and _worker_thread.is_alive():
        return
    _worker_thread = threading.Thread(target=_run, daemon=True, name="signal-worker")
    _worker_thread.start()


def enqueue(payload: dict):
    webhook_queue.put(payload)

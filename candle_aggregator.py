"""
Builds live 5min/15min/1hour/1day candles in memory from streamed price
ticks (see live_feed.py), instead of polling Upstox's REST candle API.

For each (instrument_key, timeframe), keeps a rolling history of CLOSED
bars (seeded once from the REST historical API so EMAs have enough
lookback immediately) plus the currently-forming bar. When a bar closes
(a new tick falls in the next time bucket), the closed bar is appended to
history and on_bar_close(instrument_key, timeframe, history_df) fires —
that's where signal detection happens.
"""
import queue
import threading
from datetime import datetime

from upstox_client import get_candles, get_intraday_multi_timeframe

TIMEFRAMES = ["5minute", "15minute", "1hour", "1day"]
TIMEFRAME_MINUTES = {"5minute": 5, "15minute": 15, "1hour": 60, "1day": None}
MAX_HISTORY_BARS = 120  # enough for slow_ema(21) to be well warmed up


def _bucket_start(ts: datetime, minutes: int) -> datetime:
    """Floor a timestamp to the start of its N-minute bucket (aligned to midnight)."""
    epoch_minutes = ts.hour * 60 + ts.minute
    floored = (epoch_minutes // minutes) * minutes
    return ts.replace(hour=floored // 60, minute=floored % 60, second=0, microsecond=0)


class CandleAggregator:
    """
    Closed-bar events are pushed onto a queue and drained by ONE worker
    thread (not spawned per-event) — many instruments' bars close at the
    same wall-clock instant (e.g. all 5-minute bars close together), and
    firing concurrent REST calls (option lookup, LTP) for all of them at
    once is exactly what tripped Upstox/Cloudflare's rate limiter earlier.
    Processing the queue one bar at a time keeps that same safe pacing.
    """

    def __init__(self, on_bar_close, candle_fetcher=None):
        """
        candle_fetcher(instrument_key, timeframe) -> DataFrame overrides how
        warm-up history is seeded. The default only covers today's session,
        which is plenty for a 21-bar EMA but not for strategies needing
        longer lookbacks (spider_dashboard.py passes a multi-day fetcher so
        its 20-period volume/ATR averages are warm from the opening bell).
        """
        self.on_bar_close = on_bar_close  # callback(instrument_key, timeframe, history)
        # Only the default fetcher is known to be safe to batch (see
        # warm_up() below) — a caller-supplied fetcher (spider_dashboard.py
        # passes its own multi-day one) keeps the exact original
        # one-call-per-timeframe behavior, untouched.
        self._using_default_fetcher = candle_fetcher is None
        self.candle_fetcher = candle_fetcher or get_candles
        self.lock = threading.Lock()
        self._history = {}       # (instrument_key, timeframe) -> list of closed bar dicts
        self._current_bar = {}   # (instrument_key, timeframe) -> forming bar dict
        self._last_vtt = {}      # instrument_key -> last seen cumulative volume-traded-today
        self._closed_bar_queue = queue.Queue()
        self._worker = threading.Thread(target=self._process_queue, daemon=True)
        self._worker.start()

    def _process_queue(self):
        while True:
            instrument_key, tf, history = self._closed_bar_queue.get()
            try:
                self.on_bar_close(instrument_key, tf, history)
            except Exception as e:
                print(f"[candle_aggregator] on_bar_close failed for {instrument_key} {tf}: {e}")

    def warm_up(self, instrument_key: str):
        """Seed history for every intraday timeframe from REST historical data once at startup.

        With the default fetcher, '5minute'/'15minute'/'1hour' are all
        resampled from the exact same raw 1-minute data — calling
        get_candles() once per timeframe (the original behavior) fetched
        that same raw data 3 separate times over the network for every
        single instrument. get_intraday_multi_timeframe() fetches it once
        and resamples locally instead — 2 network calls per instrument
        instead of 4 (still 1 separate call for '1day', which is real
        daily data, not a resample). This was the actual bottleneck in a
        213-instrument warm-up, not the deliberate inter-instrument
        pacing in warm_up_and_start_feed(), which stays untouched — it's
        what prevents the Upstox/Cloudflare rate-limit lockout documented
        elsewhere in this project.
        """
        if self._using_default_fetcher:
            intraday_tfs = [tf for tf in TIMEFRAMES if TIMEFRAME_MINUTES[tf] is not None]
            try:
                multi = get_intraday_multi_timeframe(instrument_key, intraday_tfs)
            except Exception:
                multi = {}
            with self.lock:
                for tf, df in multi.items():
                    self._history[(instrument_key, tf)] = df.tail(MAX_HISTORY_BARS).to_dict("records")
            if "1day" in TIMEFRAMES:
                try:
                    df = self.candle_fetcher(instrument_key, "1day")
                    with self.lock:
                        self._history[(instrument_key, "1day")] = df.tail(MAX_HISTORY_BARS).to_dict("records")
                except Exception:
                    pass
            return

        for tf in TIMEFRAMES:
            try:
                df = self.candle_fetcher(instrument_key, tf)
            except Exception:
                continue
            bars = df.tail(MAX_HISTORY_BARS).to_dict("records")
            with self.lock:
                self._history[(instrument_key, tf)] = bars

    def get_history(self, instrument_key: str, timeframe: str) -> list:
        with self.lock:
            return list(self._history.get((instrument_key, timeframe), []))

    def on_tick(self, instrument_key: str, ltp: float, ts_ms: int, vtt: float = None):
        ts = datetime.fromtimestamp(ts_ms / 1000)

        with self.lock:
            volume_delta = 0.0
            if vtt is not None:
                prev_vtt = self._last_vtt.get(instrument_key)
                if prev_vtt is not None and vtt >= prev_vtt:
                    volume_delta = vtt - prev_vtt
                self._last_vtt[instrument_key] = vtt

            for tf in TIMEFRAMES:
                minutes = TIMEFRAME_MINUTES[tf]
                if minutes is None:  # 1day — bucket by calendar date, not intraday
                    bucket_start = ts.replace(hour=0, minute=0, second=0, microsecond=0)
                else:
                    bucket_start = _bucket_start(ts, minutes)

                key = (instrument_key, tf)
                bar = self._current_bar.get(key)

                if bar is None or bar["timestamp"] != bucket_start:
                    if bar is not None:
                        self._close_bar(key, bar)
                    self._current_bar[key] = {
                        "timestamp": bucket_start, "open": ltp, "high": ltp,
                        "low": ltp, "close": ltp, "volume": volume_delta,
                    }
                else:
                    bar["high"] = max(bar["high"], ltp)
                    bar["low"] = min(bar["low"], ltp)
                    bar["close"] = ltp
                    bar["volume"] += volume_delta

    def _close_bar(self, key, bar):
        """Must be called while holding self.lock."""
        history = self._history.setdefault(key, [])
        history.append(bar)
        if len(history) > MAX_HISTORY_BARS:
            del history[: len(history) - MAX_HISTORY_BARS]
        self._closed_bar_queue.put((key[0], key[1], list(history)))

    def get_current_price(self, instrument_key: str, timeframe: str = "5minute"):
        with self.lock:
            bar = self._current_bar.get((instrument_key, timeframe))
            return bar["close"] if bar else None

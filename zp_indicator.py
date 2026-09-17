"""
ZP DIY Custom Strategy Builder — key indicator logic converted from Pine Script to Python.
Focuses on leading indicator signals and essential confirmations.
"""
import pandas as pd
import numpy as np


class ZPIndicator:
    """Implements the ZP indicator logic with configurable leading + confirmation indicators."""

    def __init__(self, df: pd.DataFrame):
        """df must have: timestamp, open, high, low, close, volume columns."""
        self.df = df.copy()
        self._warmup_emas()

    def _warmup_emas(self):
        """Pre-compute common EMAs."""
        self.df["ema_9"] = self.df["close"].ewm(span=9, adjust=False).mean()
        self.df["ema_21"] = self.df["close"].ewm(span=21, adjust=False).mean()
        self.df["ema_50"] = self.df["close"].ewm(span=50, adjust=False).mean()
        self.df["ema_200"] = self.df["close"].ewm(span=200, adjust=False).mean()

    # ─────────────────────────────────────────────────────────────────────
    # Leading Indicators
    # ─────────────────────────────────────────────────────────────────────

    def range_filter(self, period=100, mult=3.0):
        """Range Filter: trending vs ranging."""
        atr = self._atr(period)
        smoothrng = atr * mult
        filt = self._range_filter_line(smoothrng)

        self.df["rf_filt"] = filt
        self.df["rf_upward"] = (filt > filt.shift(1)).fillna(False)
        self.df["rf_downward"] = (filt < filt.shift(1)).fillna(False)
        return self.df[["rf_upward", "rf_downward"]]

    def _range_filter_line(self, smoothrng):
        """Helper to compute range filter line."""
        result = self.df["close"].copy()
        for i in range(1, len(self.df)):
            prev_filt = result.iloc[i - 1]
            curr_close = self.df["close"].iloc[i]
            curr_range = smoothrng.iloc[i]

            if curr_close > prev_filt:
                result.iloc[i] = max(curr_close - curr_range, prev_filt)
            else:
                result.iloc[i] = min(curr_close + curr_range, prev_filt)
        return result

    def ema_2_cross(self, fast_len=50, slow_len=200):
        """2 EMA Crossover: fast EMA crossing slow EMA."""
        fast = self.df["close"].ewm(span=fast_len, adjust=False).mean()
        slow = self.df["close"].ewm(span=slow_len, adjust=False).mean()

        cross_up = (fast > slow) & (fast.shift(1) <= slow.shift(1))
        cross_down = (fast < slow) & (fast.shift(1) >= slow.shift(1))

        self.df["ema2_long"] = cross_up
        self.df["ema2_short"] = cross_down
        return self.df[["ema2_long", "ema2_short"]]

    def ema_3_cross(self, len1=9, len2=21, len3=55):
        """3 EMA Crossover: all 3 aligned."""
        ema1 = self.df["close"].ewm(span=len1, adjust=False).mean()
        ema2 = self.df["close"].ewm(span=len2, adjust=False).mean()
        ema3 = self.df["close"].ewm(span=len3, adjust=False).mean()

        long = (ema1 > ema2) & (ema2 > ema3) & (ema1.shift(1) <= ema2.shift(1))
        short = (ema1 < ema2) & (ema2 < ema3) & (ema1.shift(1) >= ema2.shift(1))

        self.df["ema3_long"] = long
        self.df["ema3_short"] = short
        return self.df[["ema3_long", "ema3_short"]]

    def supertrend(self, period=10, mult=3.0):
        """Supertrend: ATR-based trend."""
        atr = self._atr(period)
        hl2 = (self.df["high"] + self.df["low"]) / 2

        up = hl2 - mult * atr
        dn = hl2 + mult * atr

        trend = np.zeros(len(self.df))
        for i in range(1, len(self.df)):
            if self.df["close"].iloc[i] > dn[i - 1]:
                trend[i] = 1
            elif self.df["close"].iloc[i] < up[i - 1]:
                trend[i] = -1
            else:
                trend[i] = trend[i - 1]

        self.df["st_long"] = trend == 1
        self.df["st_short"] = trend == -1
        return self.df[["st_long", "st_short"]]

    def rsi(self, period=14, overbought=70, oversold=30):
        """RSI: momentum reversal."""
        delta = self.df["close"].diff()
        gain = delta.clip(lower=0)
        loss = -delta.clip(upper=0)

        avg_gain = gain.rolling(period).mean()
        avg_loss = loss.rolling(period).mean()

        rs = avg_gain / avg_loss.replace(0, 1e-10)
        rsi = 100 - (100 / (1 + rs))

        self.df["rsi"] = rsi
        self.df["rsi_long"] = rsi < oversold
        self.df["rsi_short"] = rsi > overbought
        return self.df[["rsi_long", "rsi_short"]]

    def macd(self, fast=12, slow=26, signal=9):
        """MACD: trend + momentum."""
        ema_fast = self.df["close"].ewm(span=fast, adjust=False).mean()
        ema_slow = self.df["close"].ewm(span=slow, adjust=False).mean()
        macd_line = ema_fast - ema_slow
        signal_line = macd_line.ewm(span=signal, adjust=False).mean()
        histogram = macd_line - signal_line

        cross_up = (macd_line > signal_line) & (macd_line.shift(1) <= signal_line.shift(1))
        cross_down = (macd_line < signal_line) & (macd_line.shift(1) >= signal_line.shift(1))

        self.df["macd_long"] = cross_up
        self.df["macd_short"] = cross_down
        return self.df[["macd_long", "macd_short"]]

    # ─────────────────────────────────────────────────────────────────────
    # Confirmation Indicators
    # ─────────────────────────────────────────────────────────────────────

    def volume_confirmation(self, period=20, mult=1.5):
        """Volume spike: above moving average."""
        vol_ma = self.df["volume"].rolling(period).mean()
        self.df["vol_spike"] = self.df["volume"] > (vol_ma * mult)
        return self.df["vol_spike"]

    def ema_filter(self, length=200):
        """EMA filter: long only above, short only below."""
        ema = self.df["close"].ewm(span=length, adjust=False).mean()
        self.df["above_ema"] = self.df["close"] > ema
        self.df["below_ema"] = self.df["close"] < ema
        return self.df[["above_ema", "below_ema"]]

    # ─────────────────────────────────────────────────────────────────────
    # Helper methods
    # ─────────────────────────────────────────────────────────────────────

    def _atr(self, period=14):
        """Average True Range."""
        tr1 = self.df["high"] - self.df["low"]
        tr2 = abs(self.df["high"] - self.df["close"].shift(1))
        tr3 = abs(self.df["low"] - self.df["close"].shift(1))
        tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
        return tr.rolling(period).mean()

    def get_signals(self, leading_indicator="ema_2_cross", apply_volume=True, apply_ema_filter=False):
        """
        Generate buy/sell signals using a leading indicator + optional confirmations.

        leading_indicator: "ema_2_cross", "ema_3_cross", "supertrend", "range_filter", "rsi", "macd"
        apply_volume: require volume spike
        apply_ema_filter: only long above 200 EMA, only short below
        """
        # Get leading indicator signals
        if leading_indicator == "ema_2_cross":
            self.ema_2_cross()
            long = self.df["ema2_long"].fillna(False)
            short = self.df["ema2_short"].fillna(False)
        elif leading_indicator == "ema_3_cross":
            self.ema_3_cross()
            long = self.df["ema3_long"].fillna(False)
            short = self.df["ema3_short"].fillna(False)
        elif leading_indicator == "supertrend":
            self.supertrend()
            long = self.df["st_long"].fillna(False)
            short = self.df["st_short"].fillna(False)
        elif leading_indicator == "range_filter":
            self.range_filter()
            long = self.df["rf_upward"].fillna(False)
            short = self.df["rf_downward"].fillna(False)
        elif leading_indicator == "rsi":
            self.rsi()
            long = self.df["rsi_long"].fillna(False)
            short = self.df["rsi_short"].fillna(False)
        elif leading_indicator == "macd":
            self.macd()
            long = self.df["macd_long"].fillna(False)
            short = self.df["macd_short"].fillna(False)
        else:
            raise ValueError(f"Unknown leading_indicator: {leading_indicator}")

        # Apply confirmations
        if apply_volume:
            self.volume_confirmation()
            vol = self.df["vol_spike"].fillna(False)
            long = long & vol
            short = short & vol

        if apply_ema_filter:
            self.ema_filter()
            long = long & self.df["above_ema"]
            short = short & self.df["below_ema"]

        self.df["buy_signal"] = long
        self.df["sell_signal"] = short
        return self.df

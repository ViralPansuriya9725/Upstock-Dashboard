"""
Heikin Ashi OHLC transform for pandas candle dataframes.

This computes genuine Heikin Ashi values — not just a cosmetic display
style — the same way the "EMA/ADX Strategy" Pine script now does via
ticker.heikinashi(): each HA bar is derived from the real OHLC bar plus
the previous HA bar, so it must be computed sequentially from the start
of the series, not per-row independently.

  haClose = (open + high + low + close) / 4
  haOpen  = (prevHaOpen + prevHaClose) / 2      (first bar: (open+close)/2)
  haHigh  = max(high, haOpen, haClose)
  haLow   = min(low, haOpen, haClose)

Volume is real traded volume and is untouched by Heikin Ashi — every
other column is copied through unchanged.
"""
import pandas as pd


def to_heikin_ashi(df: pd.DataFrame) -> pd.DataFrame:
    """Returns a NEW dataframe with open/high/low/close replaced by real
    Heikin Ashi values computed over the full series. Caller is
    responsible for keeping a separate reference to the original
    dataframe for anything that needs real price (option strikes,
    stop-loss checks, displayed spot price) — HA values are for signal
    calculation only."""
    if df.empty:
        return df.copy()

    ha = df.copy()
    ha_close = (df["open"] + df["high"] + df["low"] + df["close"]) / 4.0

    ha_open_vals = [(df["open"].iloc[0] + df["close"].iloc[0]) / 2.0]
    for i in range(1, len(df)):
        ha_open_vals.append((ha_open_vals[i - 1] + ha_close.iloc[i - 1]) / 2.0)
    ha_open = pd.Series(ha_open_vals, index=df.index)

    ha["open"] = ha_open
    ha["close"] = ha_close
    ha["high"] = pd.concat([df["high"], ha_open, ha_close], axis=1).max(axis=1)
    ha["low"] = pd.concat([df["low"], ha_open, ha_close], axis=1).min(axis=1)
    return ha

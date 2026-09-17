"""
Same logic as the 'Buy/Sell Signals with Volume' Pine indicator:
fast/slow EMA crossover, confirmed only when volume is a spike above its average.
"""
import pandas as pd


def add_signals(
    df: pd.DataFrame,
    fast_len: int = 9,
    slow_len: int = 21,
    vol_ma_len: int = 20,
    vol_mult: float = 1.2,
) -> pd.DataFrame:
    df = df.copy()
    df["fast_ema"] = df["close"].ewm(span=fast_len, adjust=False).mean()
    df["slow_ema"] = df["close"].ewm(span=slow_len, adjust=False).mean()
    df["vol_ma"] = df["volume"].rolling(vol_ma_len).mean()
    df["vol_spike"] = df["volume"] > (df["vol_ma"] * vol_mult)

    bull_cross = (df["fast_ema"] > df["slow_ema"]) & (df["fast_ema"].shift(1) <= df["slow_ema"].shift(1))
    bear_cross = (df["fast_ema"] < df["slow_ema"]) & (df["fast_ema"].shift(1) >= df["slow_ema"].shift(1))

    df["buy_signal"] = bull_cross & df["vol_spike"]
    df["sell_signal"] = bear_cross & df["vol_spike"]
    return df

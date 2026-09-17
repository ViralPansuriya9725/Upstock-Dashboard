"""
Python port of SpiderAlgo.pine — trend/ADX/volume/volatility/body/slope/DMI
filtered long & short entries, plus an independent SMA9-crossover exit, with
the sniper.pine order-block finder bolted on as a ninth entry filter.

Same add_signals(df) -> df contract as strategy.py: takes a DataFrame with
open/high/low/close/volume and returns it with buy_signal/sell_signal
columns added. buy_signal/sell_signal fire only on the bar the full filter
stack first turns true (a fresh setup), matching the Pine script's
`longSetup and not longSetup[1]` logic — the caller (backtest.py /
web_dashboard.py) is still responsible for only acting on them while flat,
exactly as it already does for strategy.py's signals.

Unlike strategy.py, entries and exits are NOT symmetric here: the Pine
script's exit engine is a plain SMA9 crossover that bypasses the entry
filters entirely, so it's exposed separately as long_exit/short_exit rather
than folded into buy_signal/sell_signal. A caller that swaps this module in
needs to check long_exit/short_exit for open positions instead of (or in
addition to) the opposite-signal / fixed stop-pct logic currently used.

The order-block filter (long_ob/short_ob) only gates ENTRIES. Exits stay a
pure SMA9 crossover — an order block is a reason to get in, not a reason to
stay in a losing trade.
"""
import numpy as np
import pandas as pd


def _wilder_rma(series: pd.Series, length: int) -> pd.Series:
    return series.ewm(alpha=1 / length, adjust=False).mean()


def _true_range(df: pd.DataFrame) -> pd.Series:
    prev_close = df["close"].shift(1)
    return pd.concat([
        df["high"] - df["low"],
        (df["high"] - prev_close).abs(),
        (df["low"] - prev_close).abs(),
    ], axis=1).max(axis=1)


def _dmi_adx(df: pd.DataFrame, tr: pd.Series, length: int):
    up_move = df["high"].diff()
    down_move = -df["low"].diff()
    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)

    smoothed_tr = _wilder_rma(tr, length)
    plus_di = 100 * _wilder_rma(pd.Series(plus_dm, index=df.index), length) / smoothed_tr
    minus_di = 100 * _wilder_rma(pd.Series(minus_dm, index=df.index), length) / smoothed_tr
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di)
    adx = _wilder_rma(dx, length)
    return plus_di, minus_di, adx


def _order_blocks(df: pd.DataFrame, periods: int):
    """
    Port of the 'sniper' Pine indicator's order-block finder.

    An order block is a candle that closes against the move that immediately
    follows it: one down candle (close < open) followed by `periods`
    consecutive up candles is a bullish OB; the mirror image is bearish.

    The OB candle sits `periods + 1` bars back, because the pattern cannot be
    confirmed until the run of candles that defines it has completed. The
    returned flags therefore mark the CONFIRMATION bar, not the block itself —
    the Pine script hides this by drawing its label back at `bar_index - ob_p`.

    Returns (is_bull_ob, is_bear_ob, ob_p).
    """
    ob_p = periods + 1
    up = (df["close"] > df["open"]).astype(int)
    dn = (df["close"] < df["open"]).astype(int)

    # Pine counts bars 1..periods — the closed bars BEFORE the current one, so
    # the current bar is deliberately not part of the run.
    up_count = sum(up.shift(i, fill_value=0) for i in range(1, periods + 1))
    dn_count = sum(dn.shift(i, fill_value=0) for i in range(1, periods + 1))

    ob_open = df["open"].shift(ob_p)
    ob_close = df["close"].shift(ob_p)

    is_bull_ob = (ob_close < ob_open) & (up_count == periods)
    is_bear_ob = (ob_close > ob_open) & (dn_count == periods)
    return is_bull_ob, is_bear_ob, ob_p


def add_signals(
    df: pd.DataFrame,
    ema_len: int = 9,
    sma_len: int = 9,
    adx_len: int = 14,
    adx_threshold: float = 23,
    vol_ma_len: int = 20,
    atr_len: int = 14,
    atr_ma_len: int = 20,
    body_ratio_pct: float = 0.50,
    slope_lookback: int = 2,
    min_dmi_spread: float = 8,
    ob_periods: int = 5,
    ob_valid_bars: int = 10,
) -> pd.DataFrame:
    """
    ob_periods is the sniper script's "Relevant Periods to identify OB".

    ob_valid_bars is how long a confirmed order block stays armed, counted in
    bars INCLUDING the confirmation bar itself. It exists because requiring
    the OB confirmation and all eight Spider filters to land on the exact same
    bar is a near-impossible coincidence — that would be ob_valid_bars=1, and
    it will realistically never trade.
    """
    df = df.copy()

    df["ema9"] = df["close"].ewm(span=ema_len, adjust=False).mean()
    df["sma9"] = df["close"].rolling(sma_len).mean()

    tr = _true_range(df)
    df["plus_di"], df["minus_di"], df["adx"] = _dmi_adx(df, tr, adx_len)
    df["atr"] = _wilder_rma(tr, atr_len)
    df["atr_ma"] = df["atr"].rolling(atr_ma_len).mean()
    df["vol_ma"] = df["volume"].rolling(vol_ma_len).mean()

    body_size = (df["close"] - df["open"]).abs()
    candle_range = df["high"] - df["low"]
    df["body_ratio"] = np.where(candle_range != 0, body_size / candle_range, 0.0)

    df["dmi_spread"] = (df["plus_di"] - df["minus_di"]).abs()

    # Shared (direction-agnostic) filters — identical formula on both sides.
    df["adx_ok"] = df["adx"] > adx_threshold
    df["vol_ok"] = df["volume"] > df["vol_ma"]
    df["atr_ok"] = df["atr"] > df["atr_ma"]
    df["body_ok"] = df["body_ratio"] >= body_ratio_pct
    df["dmi_ok"] = df["dmi_spread"] > min_dmi_spread

    # Direction-specific filters, exposed individually so a caller (e.g. a
    # dashboard) can show which specific filter is blocking a near-miss setup.
    df["long_trend"] = df["close"] > df["ema9"]
    df["long_dir"] = df["plus_di"] > df["minus_di"]
    df["long_slope"] = df["ema9"] > df["ema9"].shift(slope_lookback)

    df["short_trend"] = df["close"] < df["ema9"]
    df["short_dir"] = df["minus_di"] > df["plus_di"]
    df["short_slope"] = df["ema9"] < df["ema9"].shift(slope_lookback)

    is_bull_ob, is_bear_ob, ob_p = _order_blocks(df, ob_periods)
    df["is_bull_ob"] = is_bull_ob
    df["is_bear_ob"] = is_bear_ob

    # The price level the Pine script plots as the zone: the low of the
    # bullish OB candle / the high of the bearish one. Carried forward so a
    # caller can see which level the currently-armed block sits at.
    df["bull_ob_level"] = df["low"].shift(ob_p).where(is_bull_ob).ffill()
    df["bear_ob_level"] = df["high"].shift(ob_p).where(is_bear_ob).ffill()

    df["long_ob"] = is_bull_ob.astype(int).rolling(ob_valid_bars, min_periods=1).max().astype(bool)
    df["short_ob"] = is_bear_ob.astype(int).rolling(ob_valid_bars, min_periods=1).max().astype(bool)

    long_setup = (
        df["long_trend"] & df["adx_ok"] & df["long_dir"]
        & df["vol_ok"] & df["atr_ok"] & df["body_ok"] & df["long_slope"] & df["dmi_ok"]
        & df["long_ob"]
    )
    short_setup = (
        df["short_trend"] & df["adx_ok"] & df["short_dir"]
        & df["vol_ok"] & df["atr_ok"] & df["body_ok"] & df["short_slope"] & df["dmi_ok"]
        & df["short_ob"]
    )

    df["long_setup"] = long_setup
    df["short_setup"] = short_setup

    df["buy_signal"] = long_setup & ~long_setup.shift(1, fill_value=False)
    df["sell_signal"] = short_setup & ~short_setup.shift(1, fill_value=False)

    df["long_exit"] = df["close"] < df["sma9"]
    df["short_exit"] = df["close"] > df["sma9"]

    return df

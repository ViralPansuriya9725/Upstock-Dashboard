"""
1-Year backtest of the ZP DIY Custom Strategy Builder indicator on 15-minute candles.
Uses Upstox API v2 with chunked requests to bypass the ~30-day intraday limit.

Usage:
  python3 backtest_zp_15min.py [symbol] [leading_indicator]

Example:
  python3 backtest_zp_15min.py "NSE_EQ|INE002A01012" "ema_2_cross"

Leading indicators:
  - ema_2_cross (default)
  - ema_3_cross
  - supertrend
  - range_filter
  - rsi
  - macd
"""
import os
import sys
from datetime import date, timedelta
import pandas as pd
from dotenv import load_dotenv

from upstox_v3_client import get_15min_candles
from zp_indicator import ZPIndicator
from full_watchlist import FULL_WATCHLIST as WATCHLIST

ENV_PATH = os.path.join(os.path.dirname(__file__), ".env")
load_dotenv(ENV_PATH)

# Backtest parameters
CAPITAL = 100000.0
RISK_PCT = 1.0
STOP_PCT = 1.5
TARGET_PCT = 2.5


def backtest_symbol(
    symbol: str,
    instrument_key: str,
    leading_indicator: str = "ema_2_cross",
    apply_volume: bool = True,
    apply_ema_filter: bool = False
) -> list:
    """
    Backtest a single symbol over 1 year of 15-minute candles.
    Returns list of trade dicts.
    """
    # Fetch 1 year of data
    to_date = date.today().isoformat()
    from_date = (date.today() - timedelta(days=365)).isoformat()

    print(f"\n{'='*70}")
    print(f"Backtesting {symbol} | {leading_indicator} | 15-min | 1 year")
    print(f"Period: {from_date} to {to_date}")
    print(f"{'='*70}")

    try:
        df = get_15min_candles(instrument_key, from_date, to_date)
    except Exception as e:
        print(f"✗ Error fetching candles: {e}")
        return []

    if df.empty or len(df) < 100:
        print(f"✗ Insufficient data (got {len(df)} candles, need at least 100)")
        return []

    # Generate signals
    print(f"Generating signals ({len(df)} candles)...")
    ind = ZPIndicator(df)
    ind.get_signals(
        leading_indicator=leading_indicator,
        apply_volume=apply_volume,
        apply_ema_filter=apply_ema_filter
    )

    # Simulate trades
    trades = []
    position = None

    for row in ind.df.itertuples():
        if position is None and bool(row.buy_signal):
            stop_price = row.close * (1 - STOP_PCT / 100)
            target_price = row.close * (1 + TARGET_PCT / 100)
            if stop_price >= row.close:
                continue
            stop_dist = row.close - stop_price
            qty = max(int((CAPITAL * RISK_PCT / 100) / stop_dist), 1)
            position = {
                "entry_time": row.timestamp,
                "entry_price": row.close,
                "qty": qty,
                "stop_price": stop_price,
                "target_price": target_price,
            }

        elif position is not None:
            hit_target = row.close >= position["target_price"]
            hit_stop = row.close <= position["stop_price"]
            signal = bool(row.sell_signal)

            if hit_target or hit_stop or signal:
                pnl = (row.close - position["entry_price"]) * position["qty"]
                exit_reason = "TARGET" if hit_target else ("STOP" if hit_stop else "SIGNAL")
                trades.append({
                    **position,
                    "exit_time": row.timestamp,
                    "exit_price": row.close,
                    "pnl": pnl,
                    "exit_reason": exit_reason,
                    "symbol": symbol,
                })
                position = None

    print(f"✓ Generated {len(trades)} trades")
    return trades


def summarize(trades: list) -> dict:
    """Generate backtest summary statistics."""
    if not trades:
        return None

    df = pd.DataFrame(trades)
    wins = df[df["pnl"] > 0]
    losses = df[df["pnl"] <= 0]

    total_pnl = df["pnl"].sum()
    win_rate = len(wins) / len(df) * 100 if len(df) > 0 else 0
    profit_factor = (
        wins["pnl"].sum() / abs(losses["pnl"].sum())
        if len(losses) > 0 and losses["pnl"].sum() != 0
        else float("inf")
    )

    return {
        "total_trades": len(df),
        "winning_trades": len(wins),
        "losing_trades": len(losses),
        "win_rate": round(win_rate, 1),
        "total_pnl": round(float(total_pnl), 2),
        "profit_factor": round(float(profit_factor), 2) if profit_factor != float("inf") else None,
        "avg_win": round(float(wins["pnl"].mean()), 2) if len(wins) > 0 else None,
        "avg_loss": round(float(losses["pnl"].mean()), 2) if len(losses) > 0 else None,
        "largest_win": round(float(df["pnl"].max()), 2),
        "largest_loss": round(float(df["pnl"].min()), 2),
    }


def print_summary(summary: dict):
    """Pretty print backtest results."""
    if summary is None:
        print("\n✗ No trades generated")
        return

    print("\n" + "="*70)
    print("BACKTEST RESULTS")
    print("="*70)
    print(f"Total trades:      {summary['total_trades']}")
    print(f"Winning trades:    {summary['winning_trades']} ({summary['win_rate']}%)")
    print(f"Losing trades:     {summary['losing_trades']}")
    print(f"Total P&L:         ₹{summary['total_pnl']:,.2f}")
    if summary['profit_factor'] is not None:
        print(f"Profit factor:     {summary['profit_factor']}")
    if summary['avg_win'] is not None:
        print(f"Avg win:           ₹{summary['avg_win']:,.2f}")
    if summary['avg_loss'] is not None:
        print(f"Avg loss:          ₹{summary['avg_loss']:,.2f}")
    print(f"Largest win:       ₹{summary['largest_win']:,.2f}")
    print(f"Largest loss:      ₹{summary['largest_loss']:,.2f}")
    print("="*70)


def main():
    # Parse command line args
    if len(sys.argv) > 1:
        symbol = sys.argv[1]
        if symbol not in WATCHLIST:
            print(f"Symbol '{symbol}' not in watchlist")
            print(f"Available symbols: {list(WATCHLIST.keys())[:10]}...")
            return
        symbols_to_test = [symbol]
    else:
        # Test first 5 symbols in watchlist
        symbols_to_test = list(WATCHLIST.keys())[:5]

    leading_indicator = sys.argv[2] if len(sys.argv) > 2 else "ema_2_cross"

    # Run backtest
    all_trades = []
    for symbol in symbols_to_test:
        info = WATCHLIST[symbol]
        trades = backtest_symbol(
            symbol,
            info["instrument_key"],
            leading_indicator=leading_indicator,
            apply_volume=True,
            apply_ema_filter=False,
        )
        all_trades.extend(trades)

    # Summary
    if all_trades:
        df_trades = pd.DataFrame(all_trades)
        csv_path = f"backtest_zp_15min_{leading_indicator}.csv"
        df_trades.to_csv(csv_path, index=False)
        print(f"\n✓ Trades saved to {csv_path}")

        summary = summarize(all_trades)
        print_summary(summary)
    else:
        print("\n✗ No trades generated across all symbols")


if __name__ == "__main__":
    main()

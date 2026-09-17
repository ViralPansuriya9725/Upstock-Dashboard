"""
Multi-indicator, multi-symbol backtest for ZP Strategy Builder.
Compares different leading indicators on 15-minute candles over 1 year.

Usage:
  python3 backtest_zp_multi.py [num_symbols] [indicator1] [indicator2] ...

Examples:
  python3 backtest_zp_multi.py 5                     # Test first 5 symbols, all indicators
  python3 backtest_zp_multi.py 3 ema_2_cross macd   # Test first 3 symbols with 2 indicators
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

LEADING_INDICATORS = [
    "ema_2_cross",
    "ema_3_cross",
    "supertrend",
    "range_filter",
    "rsi",
    "macd",
]


def backtest_single(
    symbol: str,
    instrument_key: str,
    leading_indicator: str = "ema_2_cross",
    verbose: bool = False
) -> dict:
    """
    Backtest a single symbol with a single indicator.
    Returns dict with results or None if failed.
    """
    try:
        # Fetch 1 year of data
        to_date = date.today().isoformat()
        from_date = (date.today() - timedelta(days=365)).isoformat()

        if verbose:
            print(f"  {symbol:12} | {leading_indicator:15} | Fetching...", end=" ", flush=True)

        df = get_15min_candles(instrument_key, from_date, to_date)

        if df.empty or len(df) < 100:
            if verbose:
                print(f"✗ No data ({len(df)} candles)")
            return None

        # Generate signals
        ind = ZPIndicator(df)
        ind.get_signals(leading_indicator=leading_indicator, apply_volume=True, apply_ema_filter=False)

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
                        "entry_price": position["entry_price"],
                        "exit_price": row.close,
                        "qty": position["qty"],
                        "pnl": pnl,
                        "exit_reason": exit_reason,
                    })
                    position = None

        # Calculate stats
        if not trades:
            if verbose:
                print(f"✗ No trades (0 signals)")
            return None

        df_trades = pd.DataFrame(trades)
        wins = df_trades[df_trades["pnl"] > 0]
        losses = df_trades[df_trades["pnl"] <= 0]

        total_pnl = df_trades["pnl"].sum()
        win_rate = len(wins) / len(df_trades) * 100
        profit_factor = (
            wins["pnl"].sum() / abs(losses["pnl"].sum())
            if len(losses) > 0 and losses["pnl"].sum() != 0
            else None
        )

        result = {
            "symbol": symbol,
            "indicator": leading_indicator,
            "trades": len(df_trades),
            "wins": len(wins),
            "losses": len(losses),
            "win_rate": round(win_rate, 1),
            "total_pnl": round(float(total_pnl), 2),
            "avg_pnl": round(float(df_trades["pnl"].mean()), 2),
            "profit_factor": round(float(profit_factor), 2) if profit_factor else None,
        }

        if verbose:
            print(f"✓ {len(df_trades):2d} trades | PnL: ₹{total_pnl:>8.0f} | WR: {win_rate:5.1f}%")

        return result

    except Exception as e:
        if verbose:
            print(f"✗ Error: {str(e)[:40]}")
        return None


def main():
    # Parse args
    num_symbols = int(sys.argv[1]) if len(sys.argv) > 1 else 5
    indicators = sys.argv[2:] if len(sys.argv) > 2 else LEADING_INDICATORS

    symbols_to_test = list(WATCHLIST.keys())[:num_symbols]

    print("\n" + "="*90)
    print("ZP STRATEGY BUILDER — 1-YEAR BACKTEST (15-minute)")
    print("="*90)
    print(f"Testing {num_symbols} symbols × {len(indicators)} indicators")
    print(f"Symbols: {', '.join(symbols_to_test[:5])}{'...' if len(symbols_to_test) > 5 else ''}")
    print(f"Indicators: {', '.join(indicators)}")
    print("="*90 + "\n")

    # Run backtests
    all_results = []
    for symbol in symbols_to_test:
        info = WATCHLIST[symbol]
        print(f"\n{symbol}")
        print("-" * 90)
        for indicator in indicators:
            result = backtest_single(
                symbol,
                info["instrument_key"],
                leading_indicator=indicator,
                verbose=True
            )
            if result:
                all_results.append(result)

    # Summary table
    if all_results:
        df_results = pd.DataFrame(all_results)

        # Save to CSV
        csv_path = "backtest_zp_multi_results.csv"
        df_results.to_csv(csv_path, index=False)
        print(f"\n\n✓ Results saved to {csv_path}\n")

        # Print summary by indicator
        print("\n" + "="*90)
        print("SUMMARY BY INDICATOR")
        print("="*90)
        by_indicator = df_results.groupby("indicator").agg({
            "trades": "sum",
            "wins": "sum",
            "total_pnl": "sum",
            "win_rate": "mean",
            "profit_factor": "mean",
        }).round(2)
        by_indicator["avg_pnl_per_trade"] = (by_indicator["total_pnl"] / by_indicator["trades"]).round(2)
        print(by_indicator.to_string())

        # Print summary by symbol
        print("\n" + "="*90)
        print("SUMMARY BY SYMBOL")
        print("="*90)
        by_symbol = df_results.groupby("symbol").agg({
            "trades": "sum",
            "wins": "sum",
            "total_pnl": "sum",
            "win_rate": "mean",
            "profit_factor": "mean",
        }).round(2)
        by_symbol["avg_pnl_per_trade"] = (by_symbol["total_pnl"] / by_symbol["trades"]).round(2)
        print(by_symbol.to_string())

        # Best performer
        print("\n" + "="*90)
        print("BEST PERFORMERS (by total P&L)")
        print("="*90)
        top = df_results.nlargest(10, "total_pnl")[["symbol", "indicator", "trades", "win_rate", "total_pnl"]].to_string(index=False)
        print(top)

    else:
        print("\n✗ No results generated")


if __name__ == "__main__":
    main()

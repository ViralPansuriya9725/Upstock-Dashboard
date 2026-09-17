"""
One-shot dashboard: prints current price + signal status for every stock
in your watchlist, side by side. Run anytime during market hours to get
an at-a-glance view without needing the Upstox app's watchlist UI.

Run auth.py first if your token has expired.
"""
import pandas as pd

from full_watchlist import FULL_WATCHLIST as WATCHLIST
from strategy import add_signals
from upstox_client import get_candles

# ==== Pick your timeframe: "5minute", "15minute", "1hour", or "1day" ====
TIMEFRAME = "5minute"


def main():
    rows = []
    for symbol, info in WATCHLIST.items():
        try:
            df = get_candles(info["instrument_key"], TIMEFRAME)
            df = add_signals(df)
            last = df.iloc[-1]
            trend = "BULLISH" if last["fast_ema"] > last["slow_ema"] else "BEARISH"
            signal = "BUY" if last["buy_signal"] else ("SELL" if last["sell_signal"] else "-")
            rows.append({
                "Symbol": symbol,
                "Price": round(float(last["close"]), 2),
                "Trend": trend,
                "Vol Spike": "Yes" if bool(last["vol_spike"]) else "No",
                "Signal": signal,
            })
        except Exception as e:
            rows.append({"Symbol": symbol, "Price": "ERR", "Trend": str(e)[:40], "Vol Spike": "-", "Signal": "-"})

    out = pd.DataFrame(rows)
    pd.set_option("display.width", 120)
    pd.set_option("display.max_rows", None)
    print(f"Timeframe: {TIMEFRAME}\n")
    print(out.to_string(index=False))


if __name__ == "__main__":
    main()

# Intraday Screener — 9:15 AM Volume + Buying Setup Scanner

Quick intraday scanner that finds stocks at market open (9:15 AM) with:
- **Volume spike**: 1.5x+ average volume (configurable)
- **Price action**: Breakout above previous day's high or gap up opening
- **Momentum confirmation**: RSI > 50 + MACD bullish (configurable)
- **Entry levels**: Stop-loss at recent 5-candle low, target at 1.5:1 risk/reward

## Quick Start

```bash
# Default scan (top 50 NSE stocks, volume 1.5x, RSI > 50)
./scan

# Stricter volume filter (2x average)
./scan --min-volume 2.0

# Only overbought setups (RSI > 60)
./scan --rsi-threshold 60

# Show top 20 instead of 50
./scan --limit 20

# Custom watchlist
./scan --watchlist "NSE_EQ|INFY,NSE_EQ|TCS,NSE_EQ|WIPRO"
```

## How It Works

1. **Scans at 9:15 AM** (market open) onwards until 3:30 PM
2. **Fetches 1-min candles** for today + yesterday from Upstox API
3. **Resamples to 5-min** for cleaner signals and faster execution
4. **Checks volume spike** against 20-bar moving average
5. **Adds RSI** (14) and **MACD** (12,26,9) for momentum confirmation
6. **Ranks by volume multiplier** (highest volume spike first)
7. **Shows entry/stop/target** with risk:reward ratio

## Output Example

```
📊 Intraday Screener — 2026-09-10 10:15 IST
   Scanning 50 stocks for 9:15 AM setups...
   Min volume: 1.5x MA  |  RSI > 50  |  MACD bullish

Symbol   Entry    Stop   Target    R:R   Vol*    RSI Time (IST)
─────────────────────────────────────────────────────────
INFY       2450.00 2445.00 2457.50  1.5x  2.3x  58.2  2026-09-10 10:05
TCS        3850.00 3845.00 3865.00  1.5x  1.8x  55.1  2026-09-10 10:10
SBIN        650.00  648.00  653.00  1.5x  1.9x  52.3  2026-09-10 09:55
```

## Entry Rules

Each setup shows:
- **Entry**: Latest 5-min close price
- **Stop**: 0.5% below the recent 5-candle low (risk control)
- **Target**: Entry + 1.5× (Entry - Stop) — 1.5:1 reward
- **Vol*** : Current volume ÷ 20-bar MA (higher = more conviction)
- **RSI**: Momentum indicator (50-100 = bullish, ideal > 60 for overbought)

## Filters (CLI Flags)

| Flag | Default | What it does |
|------|---------|---|
| `--min-volume` | 1.5 | Minimum volume multiple vs 20-MA. Higher = fewer but stronger signals. Try 2.0 for intraday scalping. |
| `--rsi-threshold` | 50 | Minimum RSI required. Default 50 = any uptrend, try 60 for overbought only. |
| `--limit` | 50 | Max setups to show. Ordered by volume spike strength. |
| `--watchlist` | NSE top 50 | Comma-separated instrument keys (e.g., `NSE_EQ|INFY,NSE_EQ|TCS`). Default covers SBIN, INFY, TCS, etc. |

## Integration with Your Backtest

The screener uses **the same 5-min resampling and volume logic** as your existing backtest strategy:
- **Strategy**: EMA(9) crossover + EMA(21) + volume confirmation
- **Screener**: Uses 5-min RSI/MACD + volume spike instead, optimized for real-time intraday at market open

To backtest these setups, add the screener entry prices to your backtest:
```python
# In backtest.py, you could add:
from intraday_screener import scan_stock
entry = scan_stock("NSE_EQ|INFY", "INFY", min_volume_mult=1.5, rsi_thresh=50)
# Then run your existing backtest logic from that entry point
```

## Notes

- **Only runs during market hours** (9:15 AM - 3:30 PM IST). Outside these times, the screener exits with a friendly message.
- **Needs auth token**: Run `python3 auth.py` first if your token expired (Upstox tokens expire daily around 3:30 AM).
- **Lookback limit**: Upstox API caps 1-minute candles at ~30 days. For older data use 5-min, 30-min, or daily candles.
- **Volume is *cumulative*** in the 5-min resample (sum of 5 × 1-min bars), so the volume multiplier accounts for that.

## Customizing the Watchlist

Default scans top 50 NSE stocks. To use your own:

```bash
# Your custom list
./scan --watchlist "NSE_EQ|HDFC,NSE_EQ|ICICIBANK,NSE_EQ|MARUTI"

# Or save a watchlist file and pass it
# (See full_watchlist.py in this project for examples)
```

## Troubleshooting

**"Market closed"** → Run during 9:15 AM - 3:30 PM IST only.

**"UPSTOX_ACCESS_TOKEN not set"** → Run `python3 auth.py` to refresh your token.

**"ERROR — rate limited"** → Upstox throttles heavy scanning. Try fewer stocks or higher `--limit`.

**No setups found** → Adjust filters:
- Lower `--min-volume` to 1.0 (less strict)
- Lower `--rsi-threshold` to 30 (include downtrends)
- Add more stocks via `--watchlist`

## Next Steps

1. **Screen daily** at 9:20 AM (after the initial spike settles)
2. **Manually review** each setup — check chart for confluence (support, resistance, trend)
3. **Paper trade** from your paper trader using these entries
4. **Backtest** to see historical win rate: `python3 backtest.py`
5. **Tweak filters** based on your results (e.g., raise RSI threshold if you're getting too many false signals)

Enjoy! 📈

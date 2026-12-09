"""Download Dukascopy 1-minute candles and save them as 15m (or other) candles for wr_ema_vwap_backtest.py --csv.

Dukascopy publishes free minute history for its CFDs going back many years, one LZMA file per day:
  http://datafeed.dukascopy.com/datafeed/<INSTRUMENT>/<YYYY>/<MM-1>/<DD>/BID_candles_min_1.bi5
Each record is 24 bytes, big-endian: seconds from 00:00 UTC, open, close, low, high (int, price / point),
volume (float, Dukascopy's own tick volume - fine for VWAP weighting, not exchange volume).
HTTPS to the datafeed times out from this machine, plain HTTP works.

Raw day files are cached in candle_cache/dukascopy/<INSTRUMENT>/ (gitignored), so reruns only fetch new days.

Usage: venv/bin/python dukascopy_fetch.py --inst USA30IDXUSD --start 2022-12-01 --end 2026-12-08 --tf 15 --out duka_US30_15m.csv
Instruments: USA30IDXUSD (US30), USATECHIDXUSD (NAS100), BTCUSD
"""
import argparse
import lzma
import os
import struct
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import numpy as np
import pandas as pd
import requests

POINT = {"USA30IDXUSD": 1000, "USATECHIDXUSD": 1000, "BTCUSD": 10}   # price = int / POINT (checked vs TradingView)
CACHE = "candle_cache/dukascopy"


def fetch_day(inst, d, sess):
    path = os.path.join(CACHE, inst, f"{d:%Y-%m-%d}.bi5")
    if os.path.exists(path):
        return path
    url = f"http://datafeed.dukascopy.com/datafeed/{inst}/{d.year}/{d.month - 1:02d}/{d.day:02d}/BID_candles_min_1.bi5"
    last = None
    for attempt in range(8):          # the datafeed drops or throttles connections under load: back off and retry
        try:
            r = sess.get(url, timeout=30)
            if r.status_code in (200, 404):
                with open(path + ".part", "wb") as f:
                    f.write(r.content if r.status_code == 200 else b"")
                os.replace(path + ".part", path)
                return path
            last = f"HTTP {r.status_code}"
        except requests.RequestException as e:
            last = type(e).__name__
        time.sleep(min(60, 2 ** attempt))
    raise RuntimeError(f"failed {url} ({last})")


def parse_day(path, d, point):
    raw = open(path, "rb").read()
    if not raw:
        return None
    buf = lzma.decompress(raw)
    n = len(buf) // 24
    rec = np.array(struct.unpack(">" + "iiiiif" * n, buf[: n * 24]), dtype=float).reshape(n, 6)
    t0 = pd.Timestamp(d, tz="UTC").value // 10**9
    return pd.DataFrame({"time": t0 + rec[:, 0].astype(int), "open": rec[:, 1] / point, "high": rec[:, 4] / point,
                         "low": rec[:, 3] / point, "close": rec[:, 2] / point, "volume": rec[:, 5]})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--inst", default="USA30IDXUSD", choices=list(POINT))
    ap.add_argument("--start", default="2022-12-01")
    ap.add_argument("--end", default=str(date.today() - timedelta(days=1)))
    ap.add_argument("--tf", type=int, default=15, help="candle minutes")
    ap.add_argument("--out")
    a = ap.parse_args()
    os.makedirs(os.path.join(CACHE, a.inst), exist_ok=True)
    days = pd.date_range(a.start, a.end, freq="D").date
    sess = requests.Session()
    with ThreadPoolExecutor(2) as ex:
        paths = list(ex.map(lambda d: fetch_day(a.inst, d, sess), days))
    frames = [f for f in (parse_day(p, d, POINT[a.inst]) for p, d in zip(paths, days)) if f is not None]
    m = pd.concat(frames)
    m = m[m.volume > 0]                                   # Dukascopy pads quiet minutes with flat zero-volume bars
    m.index = pd.to_datetime(m.time, unit="s", utc=True)
    c = m.resample(f"{a.tf}min").agg({"open": "first", "high": "max", "low": "min", "close": "last",
                                      "volume": "sum"}).dropna()
    c.insert(0, "time", c.index.astype("int64") // 10**9)
    out = a.out or f"duka_{a.inst}_{a.tf}m.csv"
    c.to_csv(out, index=False)
    print(f"{a.inst}: {len(frames)} trading days, {len(m)} minutes -> {len(c)} {a.tf}m candles, "
          f"{c.index[0]:%Y-%m-%d} .. {c.index[-1]:%Y-%m-%d} -> {out}")


if __name__ == "__main__":
    main()

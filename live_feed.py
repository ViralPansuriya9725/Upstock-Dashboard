"""
Upstox V3 WebSocket market data feed — streams live price ticks for many
instruments at once, instead of REST-polling each one in turn. Upstox
caps each connection at 100 instrument keys, so instrument_keys are
split into chunks and one connection is opened per chunk, all running
concurrently in a single background asyncio event loop.

Protobuf bindings (MarketDataFeedV3_pb2.py) and message schema are
Upstox's official ones: https://assets.upstox.com/feed/market-data-feed/v3/MarketDataFeed.proto
"""
import asyncio
import json
import os
import ssl
import threading

import requests
from dotenv import load_dotenv

import MarketDataFeedV3_pb2 as pb

ENV_PATH = os.path.join(os.path.dirname(__file__), ".env")
load_dotenv(ENV_PATH)
ACCESS_TOKEN = os.getenv("UPSTOX_ACCESS_TOKEN")

MAX_INSTRUMENTS_PER_CONNECTION = 100
RECONNECT_DELAY_SECONDS = 5


def _chunk(items, size):
    return [items[i : i + size] for i in range(0, len(items), size)]


def _get_authorized_uri():
    resp = requests.get(
        "https://api.upstox.com/v3/feed/market-data-feed/authorize",
        headers={"Accept": "application/json", "Authorization": f"Bearer {ACCESS_TOKEN}"},
    )
    resp.raise_for_status()
    return resp.json()["data"]["authorized_redirect_uri"]


class LiveFeed:
    """
    on_tick(instrument_key: str, ltp: float, ltt_ms: int, vtt: float | None)
    is called for every price tick received, from a background thread.
    """

    def __init__(self, instrument_keys, on_tick, on_status=None):
        self.chunks = _chunk(list(instrument_keys), MAX_INSTRUMENTS_PER_CONNECTION)
        self.on_tick = on_tick
        self.on_status = on_status or (lambda msg: None)
        self._thread = None
        self._loop = None

    def start(self):
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

    def _run_loop(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        tasks = [self._loop.create_task(self._run_connection(i, keys)) for i, keys in enumerate(self.chunks)]
        self._loop.run_until_complete(asyncio.gather(*tasks))

    async def _run_connection(self, conn_index: int, instrument_keys: list):
        import websockets  # imported here so the module still loads without it installed

        ssl_context = ssl.create_default_context()
        ssl_context.check_hostname = False
        ssl_context.verify_mode = ssl.CERT_NONE

        while True:
            try:
                uri = await asyncio.to_thread(_get_authorized_uri)
                async with websockets.connect(uri, ssl=ssl_context, max_size=None) as ws:
                    self.on_status(f"conn {conn_index}: connected ({len(instrument_keys)} instruments)")
                    await asyncio.sleep(1)
                    sub = {
                        "guid": f"conn{conn_index}",
                        "method": "sub",
                        "data": {"mode": "full", "instrumentKeys": instrument_keys},
                    }
                    await ws.send(json.dumps(sub).encode("utf-8"))

                    async for message in ws:
                        self._handle_message(message)

            except Exception as e:
                self.on_status(f"conn {conn_index}: dropped ({e}), reconnecting in {RECONNECT_DELAY_SECONDS}s")
                await asyncio.sleep(RECONNECT_DELAY_SECONDS)

    def _handle_message(self, raw_message: bytes):
        fr = pb.FeedResponse()
        fr.ParseFromString(raw_message)

        for instrument_key, feed in fr.feeds.items():
            which = feed.WhichOneof("FeedUnion")
            if which != "fullFeed":
                continue

            full_which = feed.fullFeed.WhichOneof("FullFeedUnion")
            if full_which == "marketFF":
                ff = feed.fullFeed.marketFF
                ltpc = ff.ltpc
                vtt = ff.vtt if ff.vtt else None
            elif full_which == "indexFF":
                ff = feed.fullFeed.indexFF
                ltpc = ff.ltpc
                vtt = None
            else:
                continue

            if ltpc.ltp:
                self.on_tick(instrument_key, ltpc.ltp, ltpc.ltt, vtt)

"""Live BTC/USD trade feeds from Kraken and Coinbase over websockets.

Each feed keeps the last trade price; `SpotBook.composite()` gives the median of fresh prices.
Feeds reconnect by themselves if a connection drops.
"""
from __future__ import annotations

import asyncio
import json
import logging
import statistics
import time

import websockets

log = logging.getLogger("feeds")
STALE_AFTER = 10.0  # seconds without a trade before a source is ignored


class SpotBook:
    def __init__(self) -> None:
        self.last: dict[str, tuple[float, float]] = {}  # source -> (ts, price)

    def update(self, source: str, price: float) -> None:
        self.last[source] = (time.time(), price)

    def composite(self) -> tuple[float | None, int]:
        now = time.time()
        fresh = [p for ts, p in self.last.values() if now - ts < STALE_AFTER]
        if not fresh:
            return None, 0
        return statistics.median(fresh), len(fresh)


async def _run_forever(name: str, coro_factory) -> None:
    delay = 1
    while True:
        try:
            await coro_factory()
            delay = 1
        except Exception as e:  # network errors: back off and retry
            log.warning("%s feed dropped: %s (retry in %ss)", name, e, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)


async def kraken(book: SpotBook) -> None:
    async def once():
        async with websockets.connect("wss://ws.kraken.com/v2", ping_interval=20) as ws:
            await ws.send(json.dumps({"method": "subscribe",
                                      "params": {"channel": "trade", "symbol": ["BTC/USD"]}}))
            async for raw in ws:
                msg = json.loads(raw)
                if msg.get("channel") == "trade":
                    for t in msg.get("data", []):
                        book.update("kraken", float(t["price"]))
    await _run_forever("kraken", once)


async def coinbase(book: SpotBook) -> None:
    async def once():
        async with websockets.connect("wss://advanced-trade-ws.coinbase.com", ping_interval=20) as ws:
            await ws.send(json.dumps({"type": "subscribe", "product_ids": ["BTC-USD"],
                                      "channel": "market_trades"}))
            async for raw in ws:
                msg = json.loads(raw)
                if msg.get("channel") == "market_trades":
                    for ev in msg.get("events", []):
                        for t in ev.get("trades", []):
                            book.update("coinbase", float(t["price"]))
    await _run_forever("coinbase", once)


FEEDS = {"kraken": kraken, "coinbase": coinbase}

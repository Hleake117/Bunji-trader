"""Kalshi authenticated WebSocket: the CF Benchmarks indices the markets settle on (BRTI, ETHUSD_RTI, ...)
plus live market prices and trades."""
from __future__ import annotations

import asyncio
import json
import logging
import statistics
import time
from collections import deque

import websockets

from .auth import Signer

log = logging.getLogger("kalshi-ws")
WS_URL = "wss://external-api-ws.kalshi.com/trade-api/ws/v2"
WS_PATH = "/trade-api/ws/v2"


class KalshiStream:
    def __init__(self, signer: Signer, indices=("BRTI",)) -> None:
        self.signer = signer
        self.indices = list(indices)
        self.idx: dict[str, dict] = {i: {"v": None, "avg60": None, "final": None, "recv": None,
                                         "lags": deque(maxlen=60)} for i in self.indices}
        self.last_msg: float | None = None                    # when anything last arrived (data watchdog)
        self.brti: tuple[float, float] | None = None          # (ts, value)
        self.brti_avg60: float | None = None
        self.final_avg: tuple[float, float, int] | None = None  # (ts, value, count) in last minute
        self.quotes: dict[str, dict] = {}                     # ticker -> {ts, yes_bid, yes_ask}
        self.trades: dict[str, dict] = {}                     # ticker -> {sec: [buy_max, sell_min, buy_vol, sell_vol]}
        self.wanted: set[str] = set()
        self._ws = None
        self._next_id = 10
        self.recorder = None                                  # feedrec.FeedRecorder: 1 Hz vs 5 Hz arrival times

    async def watch(self, tickers: set[str]) -> None:
        """Make sure we're subscribed to live prices for these markets."""
        new = tickers - self.wanted
        self.wanted |= tickers
        if new and self._ws is not None:
            await self._sub_tickers(sorted(new))

    async def _sub_tickers(self, tickers):
        self._next_id += 1
        await self._ws.send(json.dumps({"id": self._next_id, "cmd": "subscribe",
                                        "params": {"channels": ["ticker", "trade"], "market_tickers": tickers}}))

    def _on(self, msg: dict) -> None:
        typ, m = msg.get("type"), msg.get("msg") or {}
        now = self.last_msg = time.time()
        if typ and "5hz" in typ:                             # measurement only: never used for trading
            if self.recorder is not None:
                try:
                    raw = m.get("data")
                    d = json.loads(raw) if isinstance(raw, str) else (raw or {})
                    self.recorder("5hz", m.get("index_id"), d.get("time", m.get("ts")), d.get("value", m.get("value")),
                                  None if d.get("value") is not None else m)
                except Exception:
                    pass
            return
        if typ == "cfbenchmarks_value" and m.get("index_id") in self.idx:
            st = self.idx[m["index_id"]]
            d = json.loads(m.get("data") or "{}")
            if self.recorder is not None:
                try:
                    self.recorder("1hz", m["index_id"], d.get("time"), d.get("value"))
                except Exception:
                    pass
            if d.get("value") is not None:
                st["v"] = (d.get("time", now * 1000) / 1000, float(d["value"]))
                st["recv"] = now
                st["lags"].append(now - st["v"][0])
            a = m.get("avg_60s_data") or {}
            if a.get("value"):
                st["avg60"] = float(a["value"])
            fa = m.get("last_60s_windowed_average_15min")
            if isinstance(fa, dict) and fa.get("value"):
                st["final"] = (time.time(), float(fa["value"]), int(fa.get("window_size") or 0))
            if m["index_id"] == "BRTI":                      # older code paths read these
                self.brti, self.brti_avg60, self.final_avg = st["v"], st["avg60"], st["final"]
        elif typ == "ticker":
            tk = m.get("market_ticker")
            if tk in self.wanted:
                def f(k):
                    v = m.get(k)
                    return float(v) if v not in (None, "") else None
                self.quotes[tk] = {"ts": time.time(), "yes_bid": f("yes_bid_dollars"), "yes_ask": f("yes_ask_dollars")}
        elif typ == "trade":
            tk = m.get("market_ticker")
            if tk in self.wanted:
                try:
                    px, q = float(m.get("yes_price_dollars")), float(m.get("count_fp") or 0)
                    sec = int((m.get("ts_ms") or time.time() * 1000) // 1000)
                except (TypeError, ValueError):
                    return
                a = self.trades.setdefault(tk, {}).setdefault(sec, [None, None, 0.0, 0.0])
                if m.get("taker_side") == "yes":            # someone bought YES: lifted an ask
                    a[0] = px if a[0] is None else max(a[0], px)
                    a[2] += q
                else:                                        # someone sold YES: hit a bid
                    a[1] = px if a[1] is None else min(a[1], px)
                    a[3] += q
        elif typ == "error":
            log.warning("ws error: %s", m)

    async def run(self) -> None:
        delay = 1
        while True:
            try:
                async with websockets.connect(WS_URL, additional_headers=self.signer.headers("GET", WS_PATH),
                                              ping_interval=20, max_size=None) as ws:
                    self._ws = ws
                    await ws.send(json.dumps({"id": 1, "cmd": "subscribe",
                                              "params": {"channels": ["cfbenchmarks_value"], "index_ids": self.indices}}))
                    if self.recorder is not None and self.recorder.on:       # separate request: a refusal can't touch id 1
                        await ws.send(json.dumps({"id": 2, "cmd": "subscribe",
                                                  "params": {"channels": ["cfbenchmarks_value_5hz"], "index_ids": self.indices}}))
                    if self.wanted:
                        await self._sub_tickers(sorted(self.wanted))
                    log.info("connected to Kalshi live feed (%s + market prices)", ", ".join(self.indices))
                    delay = 1
                    async for raw in ws:
                        self._on(json.loads(raw))
            except Exception as e:
                log.warning("Kalshi live feed dropped: %s (retry in %ss)", e, delay)
            self._ws = None
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)

    def fresh_brti(self, max_age=5.0) -> float | None:
        return self.fresh_index("BRTI", max_age)

    def fresh_index(self, index_id: str, max_age=5.0) -> float | None:
        v = (self.idx.get(index_id) or {}).get("v")
        return v[1] if v and time.time() - v[0] < max_age else None

    def index_age(self, index_id: str, now: float | None = None) -> float | None:
        """Seconds since this index last arrived (by our clock)."""
        r = (self.idx.get(index_id) or {}).get("recv")
        return None if r is None else (now or time.time()) - r

    def index_lag(self, index_id: str) -> float | None:
        """Typical gap between the index's own timestamp and our clock when it arrives."""
        lags = (self.idx.get(index_id) or {}).get("lags")
        return statistics.median(lags) if lags and len(lags) >= 10 else None

    def avg60(self, index_id: str) -> float | None:
        return (self.idx.get(index_id) or {}).get("avg60")

    def final_avg_for(self, index_id: str, max_age=5.0):
        fa = (self.idx.get(index_id) or {}).get("final")
        return fa if fa and time.time() - fa[0] < max_age else None

    def fresh_quote(self, tk, max_age=10.0) -> dict | None:
        q = self.quotes.get(tk)
        return q if q and time.time() - q["ts"] < max_age else None

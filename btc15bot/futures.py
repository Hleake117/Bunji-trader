"""Price specialist, new input: futures and spot prices from Kraken Futures and Coinbase, saved once a second.

The question for its test (Phase 2) is whether futures move a few seconds before the CF index that Kalshi
settles on. Until that test passes, these prices are only recorded and shown; no bet uses them.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from datetime import datetime, timezone

import aiohttp
import websockets

log = logging.getLogger("futures")

KRAKEN_WS = "wss://futures.kraken.com/ws/v1"
KRAKEN_PERP = {"BTC": "PF_XBTUSD", "ETH": "PF_ETHUSD", "SOL": "PF_SOLUSD", "XRP": "PF_XRPUSD", "DOGE": "PF_DOGEUSD"}
COINBASE_WS = "wss://advanced-trade-ws.coinbase.com"
COINBASE_PRODUCTS = "https://api.coinbase.com/api/v3/brokerage/market/products"
SOURCES = {"kf": "Kraken perpetual", "cf": "Coinbase US perp-style future", "cs": "Coinbase spot"}
QUIET_AFTER = 60.0          # a source with no update for this long counts as down


def fnum(x) -> float | None:
    try:
        v = float(x)
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def iso_ts(s) -> float | None:
    """'2026-12-04T17:31:34.167359596Z' -> epoch seconds (Coinbase sends nanoseconds)."""
    if not s:
        return None
    try:
        main, _, frac = str(s).rstrip("Z").partition(".")
        base = datetime.strptime(main, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
        return base + (float("0." + "".join(ch for ch in frac if ch.isdigit())) if frac else 0.0)
    except ValueError:
        return None


def pick_coinbase_futures(products: list, coins) -> dict:
    """For each coin, Coinbase's most traded US future, preferring the long-dated perpetual-style contract."""
    best: dict[str, tuple] = {}
    for p in products or []:
        fd = p.get("future_product_details") or {}
        root = str(fd.get("contract_root_unit") or "").upper()
        if root not in coins or p.get("is_disabled") or p.get("trading_disabled"):
            continue
        exp = str(fd.get("contract_expiry") or "")
        long_dated = exp[:4].isdigit() and int(exp[:4]) >= 2030
        key = (long_dated, fnum(p.get("volume_24h")) or 0.0)
        if root not in best or key > best[root][1]:
            best[root] = (p.get("product_id"), key)
    return {c: pid for c, (pid, _k) in best.items() if pid}


class FuturesBook:
    def __init__(self, coins) -> None:
        self.coins = list(coins)
        self.q: dict[tuple, dict] = {}                 # (coin, src) -> {mid, last, upd, recv}
        self.products: dict[str, dict] = {"kf": {c: KRAKEN_PERP[c] for c in self.coins if c in KRAKEN_PERP}}
        self.conn: dict[str, dict] = {s: {"up": False, "since": None, "error": None} for s in SOURCES}
        self.hist: dict[tuple, deque] = {}             # (coin, src) -> last ~2 minutes of (sec, mid)
        self._written: dict[tuple, float] = {}
        self.rows_written = 0

    def update(self, coin: str, src: str, bid, ask, last, upd) -> None:
        bid, ask, last = fnum(bid), fnum(ask), fnum(last)
        mid = (bid + ask) / 2 if bid and ask and ask >= bid else last
        if mid is None:
            return
        now = time.time()
        self.q[(coin, src)] = {"mid": mid, "last": last, "upd": upd or now, "recv": now}

    def mark(self, src: str, up: bool, error: str | None = None) -> None:
        c = self.conn[src]
        if up and not c["up"]:
            c["since"] = time.time()
        c["up"], c["error"] = up, (None if up else error)

    def age(self, coin: str, src: str, now: float | None = None) -> float | None:
        x = self.q.get((coin, src))
        return None if x is None else (now or time.time()) - x["recv"]

    def source_live(self, src: str, now: float) -> bool:
        return self.conn[src]["up"] and any((self.age(c, src, now) or 1e9) < QUIET_AFTER for c in self.coins)

    def snap(self, sec: int, store) -> None:
        """Once a second: save every price that changed since the last save."""
        for key, x in self.q.items():
            h = self.hist.setdefault(key, deque(maxlen=150))
            if not h or h[-1][0] != sec:
                h.append((sec, x["mid"]))
            if self._written.get(key) == x["recv"] or sec - x["recv"] > QUIET_AFTER:
                continue
            self._written[key] = x["recv"]
            store.con.execute("INSERT OR REPLACE INTO fut_ticks VALUES (?,?,?,?,?,?)",
                              (sec, key[0], key[1], x["mid"], x["last"], round(x["upd"], 3)))
            self.rows_written += 1

    def mid_ago(self, coin: str, src: str, sec: int, back: int) -> float | None:
        h = self.hist.get((coin, src))
        if not h:
            return None
        for s, m in reversed(h):
            if s <= sec - back:
                return m if s >= sec - back - 5 else None
        return None

    def snapshot(self, eng, now: float) -> dict:
        sec = int(now)
        coins = {}
        for c, cs in eng.coins.items():
            idx_now, idx_ago = cs.buf.at(sec), cs.buf.at(sec - 30)
            row = {"index": idx_now, "sources": {}}
            for src in SOURCES:
                x = self.q.get((c, src))
                if x is None or now - x["recv"] > QUIET_AFTER:
                    row["sources"][src] = None
                    continue
                basis = (x["mid"] / idx_now - 1) * 1e4 if idx_now else None
                ago = self.mid_ago(c, src, sec, 30)
                lead = ((x["mid"] / ago - 1) - (idx_now / idx_ago - 1)) * 1e4 if (ago and idx_now and idx_ago) else None
                row["sources"][src] = {"mid": x["mid"], "basis_bp": None if basis is None else round(basis, 2),
                                       "lead30_bp": None if lead is None else round(lead, 2),
                                       "age": round(now - x["recv"], 1), "product": self.products.get(src, {}).get(c)
                                       or (f"{c}-USD" if src == "cs" else None)}
            coins[c] = row
        live = sum(self.source_live(s, now) for s in SOURCES)
        return {"coins": coins, "live_sources": live, "total_sources": len(SOURCES),
                "sources": {s: {"name": n, "up": self.source_live(s, now), "error": self.conn[s]["error"],
                                "since": self.conn[s]["since"], "products": self.products.get(s, {})}
                            for s, n in SOURCES.items()}}


async def _forever(book: FuturesBook, srcs, name: str, once) -> None:
    delay = 2
    while True:
        try:
            await once()
            delay = 2
        except asyncio.CancelledError:
            raise
        except Exception as e:
            for s in srcs:
                book.mark(s, False, str(e)[:160])
            log.warning("%s dropped: %s (retry in %ss)", name, e, delay)
        await asyncio.sleep(delay)
        delay = min(delay * 2, 120)


async def kraken_futures(book: FuturesBook) -> None:
    ids = {pid: c for c, pid in book.products["kf"].items()}

    async def once():
        async with websockets.connect(KRAKEN_WS, ping_interval=20, max_size=None) as ws:
            await ws.send(json.dumps({"event": "subscribe", "feed": "ticker", "product_ids": sorted(ids)}))
            log.info("connected to Kraken Futures (%s)", ", ".join(sorted(ids)))
            async for raw in ws:
                m = json.loads(raw)
                if m.get("feed") == "ticker" and m.get("product_id") in ids:
                    book.mark("kf", True)
                    book.update(ids[m["product_id"]], "kf", m.get("bid"), m.get("ask"), m.get("last"),
                                (m.get("time") or 0) / 1000 or None)
                elif m.get("event") in ("error", "alert"):
                    log.warning("Kraken Futures says: %s", m)
    await _forever(book, ["kf"], "Kraken Futures", once)


async def coinbase_market(book: FuturesBook) -> None:
    """Coinbase spot for every coin, plus its most traded US future per coin (found from the public product list)."""
    checked = 0.0

    async def discover():
        nonlocal checked
        if book.products.get("cf") and time.time() - checked < 86400:
            return
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
                async with s.get(COINBASE_PRODUCTS, params={"product_type": "FUTURE", "limit": 1000}) as r:
                    if r.status != 200:
                        raise RuntimeError(f"HTTP {r.status}")
                    d = await r.json(content_type=None)
            found = pick_coinbase_futures(d.get("products") or [], book.coins)
            if found:
                book.products["cf"] = found
                log.info("Coinbase futures: %s", ", ".join(f"{c} {p}" for c, p in found.items()))
            checked = time.time()
        except Exception as e:
            book.mark("cf", False, f"product list: {e}"[:160])
            log.warning("Coinbase futures list failed: %s", e)
            checked = time.time() - 86400 + 600            # try again in 10 minutes

    async def once():
        await discover()
        spot = {f"{c}-USD": c for c in book.coins}
        fut = {pid: c for c, pid in (book.products.get("cf") or {}).items()}
        ids = sorted(spot) + sorted(fut)
        async with websockets.connect(COINBASE_WS, ping_interval=20, max_size=None) as ws:
            await ws.send(json.dumps({"type": "subscribe", "product_ids": ids, "channel": "ticker"}))
            await ws.send(json.dumps({"type": "subscribe", "channel": "heartbeats"}))
            log.info("connected to Coinbase (%s)", ", ".join(ids))
            started = time.time()
            async for raw in ws:
                m = json.loads(raw)
                if m.get("type") == "error":
                    log.warning("Coinbase says: %s", m)
                    continue
                if m.get("channel") != "ticker":
                    continue
                ts = iso_ts(m.get("timestamp"))
                for ev in m.get("events") or []:
                    for t in ev.get("tickers") or []:
                        pid = t.get("product_id")
                        src, c = ("cf", fut[pid]) if pid in fut else ("cs", spot[pid]) if pid in spot else (None, None)
                        if src:
                            book.mark(src, True)
                            book.update(c, src, t.get("best_bid"), t.get("best_ask"), t.get("price"), ts)
                if not fut and time.time() - started > 900:
                    return                                   # reconnect, which retries the futures list
    await _forever(book, ["cf", "cs"], "Coinbase", once)

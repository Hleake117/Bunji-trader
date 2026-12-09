"""Download past 15-minute markets for a coin, their minute prices, and the CF index they settle on.

    python -m btc15bot.history --days 30 [--coin ETH]

Resumable: re-running skips what is already saved. Writes data/history.sqlite.
"""
from __future__ import annotations

import argparse
import asyncio
import sqlite3
import time
from datetime import datetime, timezone

import aiohttp

from .auth import Signer
from .coins import COINS, paths

BASE = "https://external-api.kalshi.com/trade-api/v2"
SCHEMA = """
CREATE TABLE IF NOT EXISTS markets (ticker TEXT PRIMARY KEY, open_ts INTEGER, close_ts INTEGER,
  strike REAL, result TEXT, expiration_value REAL, volume REAL, source TEXT);
CREATE TABLE IF NOT EXISTS candles (ticker TEXT, ts INTEGER, bid_close REAL, ask_close REAL,
  ask_low REAL, ask_high REAL, bid_low REAL, bid_high REAL, volume REAL, PRIMARY KEY (ticker, ts));
CREATE TABLE IF NOT EXISTS candles_done (ticker TEXT PRIMARY KEY, n INTEGER);
CREATE TABLE IF NOT EXISTS brti (ts INTEGER PRIMARY KEY, value REAL);
CREATE TABLE IF NOT EXISTS brti_hours (hour_ts INTEGER PRIMARY KEY, n INTEGER);
"""


def iso(s):
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())


def f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


QUIET_BEFORE, QUIET_AFTER = 30, 45      # seconds around each quarter-hour when downloads step aside


async def give_way() -> None:
    """The live engine needs Kalshi's API most right around each quarter-hour (new windows start,
    old ones settle), so downloads pause from 30 s before to 45 s after :00, :15, :30 and :45."""
    q = time.time() % 900
    if q >= 900 - QUIET_BEFORE:
        await asyncio.sleep(900 - q + QUIET_AFTER)
    elif q < QUIET_AFTER:
        await asyncio.sleep(QUIET_AFTER - q)


class Client:
    def __init__(self, sess, signer, gap, series="KXBTC15M", index="BRTI", polite=True):
        self.s, self.signer, self.gap, self.last = sess, signer, gap, 0.0
        self.base_gap, self.polite = gap, polite
        self.series, self.index = series, index

    async def get(self, path, auth=False, **params):
        for attempt in range(9):
            if self.polite:
                await give_way()
            wait = self.last + self.gap - time.time()
            if wait > 0:
                await asyncio.sleep(wait)
            self.last = time.time()
            h = self.signer.headers("GET", BASE + path) if auth else {}
            try:
                async with self.s.get(BASE + path, params=params, headers=h) as r:
                    if r.status == 429 or r.status >= 500:
                        if r.status == 429:              # slow down for a while, so the live engine gets through
                            self.gap = min(self.gap * 1.6, 5.0)
                        await asyncio.sleep(min(2 ** attempt, 30))
                        continue
                    self.gap = max(self.base_gap, self.gap * 0.97)
                    if r.status == 404:
                        return None
                    r.raise_for_status()
                    return await r.json()
            except (aiohttp.ClientError, asyncio.TimeoutError):
                await asyncio.sleep(min(2 ** attempt, 30))
        raise RuntimeError(f"gave up on {path}")


async def markets(c, con, since_ts):
    n = 0
    for path, source in (("/markets", "live"), ("/historical/markets", "hist")):
        cursor = ""
        while True:
            params = {"series_ticker": c.series, "limit": 1000}
            if path == "/markets":
                params["status"] = "settled"
            if cursor:
                params["cursor"] = cursor
            d = await c.get(path, **params)
            ms = (d or {}).get("markets", [])
            oldest = None
            for m in ms:
                if m.get("result") not in ("yes", "no"):
                    continue
                o, cl = iso(m["open_time"]), iso(m["close_time"])
                oldest = cl if oldest is None else min(oldest, cl)
                if cl < since_ts:
                    continue
                con.execute("INSERT OR REPLACE INTO markets VALUES (?,?,?,?,?,?,?,?)",
                            (m["ticker"], o, cl, f(m.get("floor_strike")), m["result"],
                             f(m.get("expiration_value")), f(m.get("volume_fp")), source))
                n += 1
            con.commit()
            cursor = (d or {}).get("cursor")
            print(f"  markets saved: {n}", end="\r", flush=True)
            if not cursor or not ms or (oldest is not None and oldest < since_ts):
                break
    print(f"  markets saved: {n}          ")


def _px(d, k):
    """Live candles name it close_dollars, historical candles just close (both in dollars)."""
    d = d or {}
    v = d.get(k + "_dollars")
    return f(v if v not in (None, "") else d.get(k))


async def candles(c, con, since_ts=0):
    con.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
    if not con.execute("SELECT 1 FROM meta WHERE k='hist_candles_v2'").fetchone():
        # older versions saved historical candles without prices: fetch those again
        con.execute("DELETE FROM candles_done WHERE ticker IN (SELECT m.ticker FROM markets m WHERE m.source='hist' "
                    "AND NOT EXISTS (SELECT 1 FROM candles k WHERE k.ticker=m.ticker AND k.bid_close IS NOT NULL))")
        con.execute("INSERT OR REPLACE INTO meta VALUES ('hist_candles_v2', '1')")
        con.commit()
    todo = con.execute("SELECT m.ticker, m.open_ts, m.close_ts, m.source FROM markets m "
                       "LEFT JOIN candles_done d ON d.ticker=m.ticker WHERE d.ticker IS NULL AND m.close_ts >= ? "
                       "ORDER BY m.close_ts DESC", (since_ts,)).fetchall()
    for i, (tk, o, cl, src) in enumerate(todo, 1):
        path = (f"/series/{c.series}/markets/{tk}/candlesticks" if src == "live"
                else f"/historical/markets/{tk}/candlesticks")
        d = await c.get(path, start_ts=o, end_ts=cl, period_interval=1)
        rows = []
        for k in (d or {}).get("candlesticks", []):
            b, a = k.get("yes_bid") or {}, k.get("yes_ask") or {}
            rows.append((tk, k["end_period_ts"], _px(b, "close"), _px(a, "close"), _px(a, "low"), _px(a, "high"),
                         _px(b, "low"), _px(b, "high"), f(k.get("volume_fp") or k.get("volume"))))
        con.executemany("INSERT OR REPLACE INTO candles VALUES (?,?,?,?,?,?,?,?,?)", rows)
        con.execute("INSERT OR REPLACE INTO candles_done VALUES (?,?)", (tk, len(rows)))
        if i % 25 == 0 or i == len(todo):
            con.commit()
            print(f"  candles: {i}/{len(todo)} markets", end="\r", flush=True)
    con.commit()
    print()


async def brti(c, con, since_ts):
    now_hour = int(time.time()) // 3600 * 3600 - 3600          # last complete hour
    first = (since_ts - 3600) // 3600 * 3600
    have = {r[0] for r in con.execute("SELECT hour_ts FROM brti_hours")}
    hours = [h for h in range(first, now_hour + 1, 3600) if h not in have]
    for i, h in enumerate(hours, 1):
        stamp = datetime.fromtimestamp(h, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        d = await c.get("/cfbenchmarks/history/values", auth=True, id=c.index, timespan="HOUR", timestamp=stamp)
        pts = ((d or {}).get("data") or {}).get("payload") or []
        per_sec = {}
        for p in pts:                              # 5 per second -> keep the first of each second
            s = int(p["time"]) // 1000
            if s not in per_sec:
                per_sec[s] = float(p["value"])
        con.executemany("INSERT OR REPLACE INTO brti VALUES (?,?)", per_sec.items())
        con.execute("INSERT OR REPLACE INTO brti_hours VALUES (?,?)", (h, len(per_sec)))
        if i % 10 == 0 or i == len(hours):
            con.commit()
            print(f"  BRTI: {i}/{len(hours)} hours", end="\r", flush=True)
    con.commit()
    print()


async def main(days: int, db: str | None = None, coin: str = "BTC") -> None:
    db = str(db or paths(coin)["hist"])
    series, index = COINS[coin]["series"], COINS[coin]["index"]
    con = sqlite3.connect(db, timeout=60)
    con.executescript(SCHEMA)
    since = int(time.time()) - days * 86400
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as s:
        signer = Signer()
        print(f"Downloading the last {days} days of {series}...")
        mk = lambda gap: Client(s, signer, gap, series, index)
        await markets(mk(0.15), con, since)
        await brti(mk(1.0), con, since)
        await candles(mk(0.35), con, since)
    n = con.execute("SELECT COUNT(*) FROM markets").fetchone()[0]
    nb = con.execute("SELECT COUNT(*) FROM brti").fetchone()[0]
    print(f"Done: {n} markets, {nb:,} seconds of {index} -> {db}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--db", default=None)
    ap.add_argument("--coin", default="BTC")
    a = ap.parse_args()
    asyncio.run(main(a.days, a.db, a.coin.upper()))

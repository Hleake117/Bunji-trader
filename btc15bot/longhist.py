"""Long price history for the out-of-sample backtest: Bitstamp 1-minute candles, 2011 to now.

Kalshi's 15-minute markets only exist from late 2025, so a test across 2011-2026 can only use the coins' own
prices. Bitstamp is one of the exchanges in CF Benchmarks' settlement indexes, so this is the coin's real USD
price from a constituent exchange (not the index itself: see docs/data_sources.md).

Background job "longhist": resumable, polite (about 3 requests a second, pauses around each quarter-hour like
every other download). Stores one compressed row per pair per UTC day in data/longhist.sqlite:
  days(pair, day, minutes_traded, blob)   blob = zlib(float32 array 1440 x 4: high, low, close, volume),
                                          NaN where no trade happened in that minute

    python -m btc15bot.longhist   -> data/longhist_report.json
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time
import zlib
from pathlib import Path

import aiohttp
import numpy as np

from .history import give_way

DB, REPORT = Path("data/longhist.sqlite"), Path("data/longhist_report.json")
BASE = "https://www.bitstamp.net/api/v2/ohlc/{pair}/"
PAIRS = ["btcusd", "ethusd", "xrpusd", "solusd", "dogeusd"]
GAP = 0.35
SCHEMA = """
CREATE TABLE IF NOT EXISTS days (pair TEXT, day INTEGER, minutes_traded INTEGER, blob BLOB, PRIMARY KEY (pair, day));
CREATE TABLE IF NOT EXISTS progress (pair TEXT PRIMARY KEY, first_ts INTEGER, next_ts INTEGER, done INTEGER, rows INTEGER);
"""


def pack(arr: np.ndarray) -> bytes:
    return zlib.compress(arr.astype(np.float32).tobytes(), 6)


def unpack(blob: bytes) -> np.ndarray:
    return np.frombuffer(zlib.decompress(blob), dtype=np.float32).reshape(1440, 4)


async def get(s, pair: str, **params) -> list[dict]:
    for attempt in range(8):
        await give_way()
        try:
            async with s.get(BASE.format(pair=pair), params=params) as r:
                if r.status == 429 or r.status >= 500:
                    await asyncio.sleep(min(2 ** attempt, 60))
                    continue
                r.raise_for_status()
                d = await r.json(content_type=None)
                return (d.get("data") or {}).get("ohlc") or []
        except (aiohttp.ClientError, asyncio.TimeoutError):
            await asyncio.sleep(min(2 ** attempt, 60))
    raise RuntimeError(f"Bitstamp gave up on {pair} {params}")


async def first_day(s, pair: str) -> int | None:
    """The first UTC day Bitstamp has a daily candle for this pair."""
    t = 1293840000                                   # 2011-01-01
    while t < time.time():
        rows = await get(s, pair, step=86400, limit=1000, start=t)
        await asyncio.sleep(GAP)
        if rows:
            return int(rows[0]["timestamp"]) // 86400 * 86400
        t += 1000 * 86400
    return None


def day_array(rows: list[dict], day: int) -> tuple[np.ndarray, int]:
    """1440 x 4 (high, low, close, volume) for one UTC day; NaN where nothing traded. Returns (array, rows outside the day)."""
    buf = np.full((1440, 4), np.nan, dtype=np.float32)
    outside = 0
    for r in rows:
        ts = int(r["timestamp"])
        if not day <= ts < day + 86400:
            outside += 1
            continue
        if float(r["volume"]) > 0:                    # Bitstamp repeats the last price in minutes with no trade
            buf[(ts - day) // 60] = (float(r["high"]), float(r["low"]), float(r["close"]), float(r["volume"]))
    return buf, outside


async def download(con, s, pair: str, stats: dict) -> None:
    p = con.execute("SELECT first_ts, next_ts, done FROM progress WHERE pair = ?", (pair,)).fetchone()
    if p and p[2]:
        return
    if not p:
        fd = await first_day(s, pair)
        con.execute("INSERT OR REPLACE INTO progress VALUES (?,?,?,?,?)", (pair, fd, fd, int(fd is None), 0))
        con.commit()
        if fd is None:
            return
        p = (fd, fd, 0)
    day, today = p[1], int(time.time()) // 86400 * 86400
    while day < today:                                # complete UTC days only, one day = two requests
        rows = await get(s, pair, step=60, limit=1000, start=day)
        await asyncio.sleep(GAP)
        rows += await get(s, pair, step=60, limit=440, start=day + 1000 * 60)
        await asyncio.sleep(GAP)
        stats["calls"] += 2
        buf, outside = day_array(rows, day)
        if outside > 2:
            stats["outside_rows"] = stats.get("outside_rows", 0) + outside
        traded = int(np.isfinite(buf[:, 2]).sum())
        con.execute("INSERT OR REPLACE INTO days VALUES (?,?,?,?)", (pair, day, traded, pack(buf)))
        stats["days"] += 1
        stats["minutes"] += traded
        day += 86400
        con.execute("UPDATE progress SET next_ts = ?, rows = rows + ? WHERE pair = ?", (day, traded, pair))
        con.commit()
    con.execute("UPDATE progress SET done = 1 WHERE pair = ?", (pair,))
    con.commit()


async def run() -> dict:
    con = sqlite3.connect(DB, timeout=30)
    con.executescript(SCHEMA)
    stats = {"calls": 0, "days": 0, "minutes": 0, "errors": []}
    start = time.time()
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s:
        for pair in PAIRS:
            try:
                await download(con, s, pair, stats)
            except Exception as e:                   # report and move on; the next run resumes this pair
                stats["errors"].append(f"{pair}: {type(e).__name__}: {e}"[:300])
    prog = {r[0]: {"first_day": r[1], "next_day": r[2], "done": bool(r[3])} for r in con.execute("SELECT * FROM progress")}
    cover = {pair: {"days": n, "minutes_traded": int(m or 0)} for pair, n, m in
             con.execute("SELECT pair, COUNT(*), SUM(minutes_traded) FROM days GROUP BY pair")}
    complete = all(prog.get(p, {}).get("done") for p in PAIRS)
    rep = {**stats, "ts": time.time(), "seconds": round(time.time() - start), "complete": complete, "progress": prog,
           "coverage": cover, "db_mb": round(DB.stat().st_size / 1e6, 1),
           "line": f"{stats['days']} new days, {stats['calls']} calls" + (", complete" if complete else ", will resume")}
    REPORT.write_text(json.dumps(rep, indent=1))
    con.close()
    return rep


if __name__ == "__main__":
    print(json.dumps(asyncio.run(run())))

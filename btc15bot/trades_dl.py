"""Download every Kalshi trade (to the millisecond) for past 15-minute markets of a coin.

    python -m btc15bot.trades_dl --days 30 [--coin ETH]

Lets us test second-level ideas: reacting faster than the market, the final minute, and resting
(maker) orders, which pay no fee on this series. Resumable. Writes into data/trades.sqlite.
"""
from __future__ import annotations

import argparse
import asyncio
import sqlite3
import time
from datetime import datetime

import aiohttp

from .auth import Signer
from .coins import paths
from .history import BASE, Client, iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS tsec (ticker TEXT, ts INTEGER, buy_min REAL, buy_max REAL, buy_vol REAL,
  sell_min REAL, sell_max REAL, sell_vol REAL, PRIMARY KEY (ticker, ts));
CREATE TABLE IF NOT EXISTS tsec_done (ticker TEXT PRIMARY KEY, n INTEGER);
"""


async def main(days: int, hist_db: str, db: str) -> None:
    con = sqlite3.connect(db, timeout=60)
    con.executescript(SCHEMA)
    h = sqlite3.connect(hist_db, timeout=60)
    since = int(time.time()) - days * 86400
    done = {r[0] for r in con.execute("SELECT ticker FROM tsec_done")}
    todo = [r for r in h.execute("SELECT ticker, open_ts, close_ts, source FROM markets WHERE close_ts>=? "
                                 "ORDER BY close_ts DESC", (since,)) if r[0] not in done]
    print(f"{len(todo)} markets to fetch trades for", flush=True)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as s:
        signer = Signer()
        queue = list(todo)
        state = {"done": 0}

        async def worker():
            c = Client(s, signer, 1.0)
            while queue:
                tk, o, cl, src = queue.pop(0)
                try:
                    await one(c, tk, o, cl, src)
                except Exception as e:
                    print(f"  skipped {tk}: {e}", flush=True)

        async def one(c, tk, o, cl, src):
            if True:
                path = "/markets/trades" if src == "live" else "/historical/trades"
                cursor, agg, n = "", {}, 0
                while True:
                    params = {"ticker": tk, "limit": 1000, "min_ts": o, "max_ts": cl + 5}
                    if cursor:
                        params["cursor"] = cursor
                    d = await c.get(path, **params) or {}
                    for t in d.get("trades", []):
                        sec = int(datetime.fromisoformat(t["created_time"].replace("Z", "+00:00")).timestamp())
                        px, q, side = float(t.get("yes_price_dollars") or 0), float(t.get("count_fp") or 0), t.get("taker_side")
                        a = agg.setdefault(sec, [9, -9, 0.0, 9, -9, 0.0])
                        k = 0 if side == "yes" else 3      # taker bought YES (lifted ask) / sold YES (hit bid)
                        a[k], a[k + 1], a[k + 2] = min(a[k], px), max(a[k + 1], px), a[k + 2] + q
                        n += 1
                    cursor = d.get("cursor")
                    if not cursor or not d.get("trades"):
                        break
                rows = [(tk, sec, *[None if v in (9, -9) else v for v in a]) for sec, a in agg.items()]
                con.executemany("INSERT OR REPLACE INTO tsec VALUES (?,?,?,?,?,?,?,?)", rows)
                con.execute("INSERT OR REPLACE INTO tsec_done VALUES (?,?)", (tk, n))
                con.commit()
                state["done"] += 1
                if state["done"] % 10 == 0:
                    print(f"  trades: {state['done']}/{len(todo)} markets", flush=True)

        await asyncio.gather(*[worker() for _ in range(2)])
    print("\ndone")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--coin", default="BTC")
    a = ap.parse_args()
    asyncio.run(main(a.days, str(paths(a.coin.upper())["hist"]), "data/tsec.sqlite"))

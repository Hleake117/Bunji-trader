"""Slower Kalshi markets: find out whether any of them is mispriced in a way that survives fees (Dec 8).

Bunji's 15-minute crypto markets and Kalshi's Nasdaq-100 ladder turned out to be accurately priced. Published research
on 300,000+ Kalshi contracts (Burgi, Deng & Whelan, 2025) finds a favorite-longshot bias across Kalshi as a whole, so
this looks where retail traders set prices: daily and weekly series (weather, economics, crypto and index ranges...).

Two steps, both run as the background job "slowscan":
  1. Census (when data/slowscan.json lists no series): every Kalshi series with its category, frequency, fee type and
     volume -> data/kalshi_series.json.
  2. Download (series listed in data/slowscan.json): every settled market of each series over the last DAYS days (ALL
     levels of every event, whatever their volume, so the set never depends on the outcome) and hourly candles for the
     last LOOKBACK hours of each event (one call per event) -> data/history_slow.sqlite. Resumable; at most MAX_CALLS
     per run.

    python -m btc15bot.slowscan   -> data/slowscan_report.json
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path

import aiohttp

from .history import Client, f, iso

CONF, CENSUS = Path("data/slowscan.json"), Path("data/kalshi_series.json")
DB, REPORT = Path("data/history_slow.sqlite"), Path("data/slowscan_report.json")
DAYS, LOOKBACK_H, MAX_CALLS = 60, 48, 6000
SCHEMA = """
CREATE TABLE IF NOT EXISTS markets (ticker TEXT PRIMARY KEY, series TEXT, event TEXT, open_ts INTEGER, close_ts INTEGER,
  strike_type TEXT, floor_strike REAL, cap_strike REAL, result TEXT, volume REAL, title TEXT);
CREATE TABLE IF NOT EXISTS candles (ticker TEXT, ts INTEGER, bid_o REAL, bid_l REAL, bid_h REAL, bid_c REAL,
  ask_o REAL, ask_l REAL, ask_h REAL, ask_c REAL, px_l REAL, px_h REAL, px_c REAL, volume REAL, oi REAL, PRIMARY KEY (ticker, ts));
CREATE TABLE IF NOT EXISTS events_done (event TEXT PRIMARY KEY, series TEXT, markets INTEGER, candles INTEGER);
CREATE TABLE IF NOT EXISTS series_done (series TEXT PRIMARY KEY, listed_ts REAL, markets INTEGER);
"""


def _d(x, k):
    x = x or {}
    v = x.get(k + "_dollars")
    return f(v if v not in (None, "") else x.get(k))


async def census(c) -> dict:
    out, cursor = [], ""
    for _ in range(50):
        params = {"include_volume": "true"}
        if cursor:
            params["cursor"] = cursor
        d = await c.get("/series", **params) or {}
        for s in d.get("series") or []:
            out.append({k: s.get(k) for k in ("ticker", "title", "category", "categories", "tags", "frequency", "fee_type",
                                              "fee_multiplier", "volume_fp")})
        cursor = d.get("cursor")
        if not cursor:
            break
    CENSUS.write_text(json.dumps({"generated": time.time(), "series": out}, indent=0))
    by = {}
    for s in out:
        by.setdefault(s.get("frequency") or "?", 0)
        by[s.get("frequency") or "?"] += 1
    return {"series": len(out), "by_frequency": by, "line": f"Kalshi series census: {len(out)} series ({by})"}


async def list_markets(c, con, series, since) -> int:
    n, cursor = 0, ""
    while True:
        params = {"series_ticker": series, "status": "settled", "limit": 1000, "min_close_ts": since}
        if cursor:
            params["cursor"] = cursor
        d = await c.get("/markets", **params) or {}
        ms = d.get("markets") or []
        for m in ms:
            if m.get("result") not in ("yes", "no"):
                continue
            con.execute("INSERT OR REPLACE INTO markets VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (m["ticker"], series, m.get("event_ticker"), iso(m["open_time"]), iso(m["close_time"]), m.get("strike_type"),
                         f(m.get("floor_strike")), f(m.get("cap_strike")), m["result"],
                         f(m.get("volume_fp") if m.get("volume_fp") not in (None, "") else m.get("volume")),
                         (m.get("yes_sub_title") or m.get("subtitle") or "")[:120]))
            n += 1
        con.commit()
        cursor = d.get("cursor")
        if not cursor or not ms:
            break
    con.execute("INSERT OR REPLACE INTO series_done VALUES (?,?,?)", (series, time.time(), n))
    con.commit()
    return n


async def event_candles(c, con, max_calls) -> int:
    todo = con.execute("SELECT m.event, m.series, MAX(m.close_ts), COUNT(*) FROM markets m LEFT JOIN events_done d ON d.event = m.event "
                       "WHERE d.event IS NULL AND m.event IS NOT NULL GROUP BY m.event ORDER BY MAX(m.close_ts) DESC").fetchall()
    calls = 0
    for ev, series, cl, nm in todo[:max_calls]:
        hours = max(6, min(LOOKBACK_H, 5000 // max(nm, 1)))       # the API returns at most 5,000 candles per event
        d = await c.get(f"/series/{series}/events/{ev}/candlesticks", start_ts=cl - hours * 3600, end_ts=cl, period_interval=60)
        calls += 1
        rows = []
        for tk, cs in zip((d or {}).get("market_tickers") or [], (d or {}).get("market_candlesticks") or []):
            for k in cs or []:
                b, a, p = k.get("yes_bid") or {}, k.get("yes_ask") or {}, k.get("price") or {}
                rows.append((tk, k.get("end_period_ts"), _d(b, "open"), _d(b, "low"), _d(b, "high"), _d(b, "close"),
                             _d(a, "open"), _d(a, "low"), _d(a, "high"), _d(a, "close"), _d(p, "low"), _d(p, "high"), _d(p, "close"),
                             f(k.get("volume_fp") or k.get("volume")), f(k.get("open_interest_fp") or k.get("open_interest"))))
        con.executemany("INSERT OR REPLACE INTO candles VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        con.execute("INSERT OR REPLACE INTO events_done VALUES (?,?,?,?)", (ev, series, nm, len(rows)))
        if calls % 20 == 0:
            con.commit()
    con.commit()
    return calls


async def main() -> dict:
    conf = json.loads(CONF.read_text()) if CONF.exists() else {}
    series = conf.get("series") or []
    days = int(conf.get("days", DAYS))
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as s:
        c = Client(s, None, 0.25, "", "", polite=True)
        if not series:
            rep = await census(c)
        else:
            con = sqlite3.connect(DB, timeout=60)
            con.executescript(SCHEMA)
            since = int(time.time()) - days * 86400
            listed = {}
            done = {r[0]: r[1] for r in con.execute("SELECT series, listed_ts FROM series_done")}
            for sr in series:
                if time.time() - done.get(sr, 0) > 6 * 3600:
                    listed[sr] = await list_markets(c, con, sr, since)
            calls = await event_candles(c, con, MAX_CALLS)
            per = {}
            for sr, nm, ne, nd in con.execute(
                    "SELECT m.series, COUNT(*), COUNT(DISTINCT m.event), COUNT(DISTINCT d.event) FROM markets m "
                    "LEFT JOIN events_done d ON d.event = m.event GROUP BY m.series"):
                per[sr] = {"markets": nm, "events": ne, "events_with_prices": nd}
            todo = sum(v["events"] - v["events_with_prices"] for v in per.values())
            rep = {"days": days, "listed_this_run": listed, "calls_this_run": calls, "series": per,
                   "line": f"Slower-market download: {len(per)} series, {sum(v['markets'] for v in per.values()):,} settled markets, "
                           f"{sum(v['events_with_prices'] for v in per.values()):,} of {sum(v['events'] for v in per.values()):,} events with prices"
                           + (f"; {todo} still to fetch (re-run to continue)" if todo else "")}
            con.close()
    rep["generated"] = time.time()
    REPORT.write_text(json.dumps(rep, indent=1))
    return rep


if __name__ == "__main__":
    print(asyncio.run(main())["line"])

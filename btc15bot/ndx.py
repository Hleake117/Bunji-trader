"""Kalshi's Nasdaq-100 markets: download the settled ones and their minute prices, so the learning logic can be
tested on a market Bunji has never traded (an independent check that it finds an edge only where one exists, and
otherwise falls back to Kalshi's price).

Series (from Kalshi's equity listings, Dec 8):
  KXNASDAQDUD    Nasdaq-100 up or down on the day (one market per trading day)
  KXNASDAQ100U   Nasdaq-100 above or below a level, every hour (a ladder of levels each hour)
  KXNASDAQ100    Nasdaq-100 range at the close (a ladder of ranges each day)
Which markets get minute prices matters. The first version fetched only markets that traded 50+ contracts, and that
biased the test (Dec 8): a far-off level that the index later came close to trades a lot and got included, one that
stayed far off didn't, so "longshots" looked as if they won 3-5 times too often. Now, for the hourly ladder, every
level within BAND of a reference known before the hour (the previous hourly market's settlement value) is fetched,
whatever its volume, so the set doesn't depend on the outcome. The daily up/down markets are fetched in full. At most
MAX_CALLS per run, newest first; re-running resumes where it stopped. Plus the Nasdaq-100 index itself
(^NDX) from Yahoo: 1-minute bars for the last 7 days and 5-minute bars for the last 60 days.

    python -m btc15bot.ndx [--days 90]  -> data/history_NDX.sqlite, data/ndx_report.json
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import time
from pathlib import Path

import aiohttp

from .history import Client, _px, f, iso

DB, REPORT = Path("data/history_NDX.sqlite"), Path("data/ndx_report.json")
SERIES = {"KXNASDAQDUD": 1440, "KXNASDAQ100U": 120, "KXNASDAQ100": 400}   # minutes of prices to keep before the close
MIN_VOLUME, MAX_CALLS = 50, 12000
BAND = 0.006                                   # hourly ladder: levels within 0.6% of the previous hour's settlement
SCHEMA = """
CREATE TABLE IF NOT EXISTS markets (ticker TEXT PRIMARY KEY, series TEXT, event TEXT, open_ts INTEGER, close_ts INTEGER,
  strike_type TEXT, floor_strike REAL, cap_strike REAL, result TEXT, expiration_value REAL, volume REAL, source TEXT);
CREATE TABLE IF NOT EXISTS candles (ticker TEXT, ts INTEGER, bid_close REAL, ask_close REAL,
  ask_low REAL, ask_high REAL, bid_low REAL, bid_high REAL, volume REAL, PRIMARY KEY (ticker, ts));
CREATE TABLE IF NOT EXISTS candles_done (ticker TEXT PRIMARY KEY, n INTEGER);
CREATE TABLE IF NOT EXISTS ndx_bars (ts INTEGER, interval TEXT, open REAL, high REAL, low REAL, close REAL,
  PRIMARY KEY (ts, interval));
"""


async def markets(c, con, series, since_ts) -> int:
    n = 0
    for path, source in (("/markets", "live"), ("/historical/markets", "hist")):
        cursor = ""
        while True:
            params = {"series_ticker": series, "limit": 1000}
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
                con.execute("INSERT OR REPLACE INTO markets VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                            (m["ticker"], series, m.get("event_ticker"), o, cl, m.get("strike_type"), f(m.get("floor_strike")),
                             f(m.get("cap_strike")), m["result"], f(m.get("expiration_value")),
                             f(m.get("volume_fp") if m.get("volume_fp") not in (None, "") else m.get("volume")), source))
                n += 1
            con.commit()
            cursor = (d or {}).get("cursor")
            if not cursor or not ms or (oldest is not None and oldest < since_ts):
                break
    return n


def reference_levels(con) -> dict:
    """Hourly event -> a Nasdaq-100 level known before it: the previous hourly event's settlement value."""
    ref, prev = {}, None
    for e, _cl, xv in con.execute("SELECT event, MIN(close_ts), MAX(expiration_value) FROM markets WHERE series = 'KXNASDAQ100U' "
                                  "GROUP BY event ORDER BY 2"):
        if prev:
            ref[e] = prev
        prev = xv or prev
    return ref


def in_band(con) -> set:
    """Hourly-ladder tickers chosen without knowing the outcome: levels within BAND of the reference."""
    ref = reference_levels(con)
    out = set()
    for tk, e, k in con.execute("SELECT ticker, event, floor_strike FROM markets WHERE series = 'KXNASDAQ100U'"):
        r = ref.get(e)
        if r and k and abs(k - r) / r <= BAND:
            out.add(tk)
    return out


async def candles(c, con, max_calls) -> int:
    band = in_band(con)
    rows = con.execute(
        "SELECT m.ticker, m.series, m.open_ts, m.close_ts, m.source FROM markets m LEFT JOIN candles_done d ON d.ticker = m.ticker "
        "WHERE d.ticker IS NULL ORDER BY m.close_ts DESC").fetchall()
    todo = [r for r in rows if r[1] == "KXNASDAQDUD"] + [r for r in rows if r[0] in band]
    calls = 0
    for tk, series, o, cl, src in todo[:max_calls]:
        start = max(o, cl - SERIES.get(series, 120) * 60)
        path = (f"/series/{series}/markets/{tk}/candlesticks" if src == "live" else f"/historical/markets/{tk}/candlesticks")
        d = await c.get(path, start_ts=start, end_ts=cl, period_interval=1)
        calls += 1
        rows = []
        for k in (d or {}).get("candlesticks", []):
            b, a = k.get("yes_bid") or {}, k.get("yes_ask") or {}
            rows.append((tk, k["end_period_ts"], _px(b, "close"), _px(a, "close"), _px(a, "low"), _px(a, "high"),
                         _px(b, "low"), _px(b, "high"), f(k.get("volume_fp") or k.get("volume"))))
        con.executemany("INSERT OR REPLACE INTO candles VALUES (?,?,?,?,?,?,?,?,?)", rows)
        con.execute("INSERT OR REPLACE INTO candles_done VALUES (?,?)", (tk, len(rows)))
        if calls % 25 == 0:
            con.commit()
    con.commit()
    return calls


async def yahoo(sess, con) -> dict:
    """The index itself: ^NDX 1-minute (7 days) and 5-minute (60 days) bars. Failure here is not fatal."""
    got = {}
    for interval, rng in (("1m", "7d"), ("5m", "60d")):
        try:
            async with sess.get("https://query1.finance.yahoo.com/v8/finance/chart/%5ENDX",
                                params={"interval": interval, "range": rng}, headers={"User-Agent": "Mozilla/5.0"}) as r:
                r.raise_for_status()
                j = await r.json(content_type=None)
            res = j["chart"]["result"][0]
            q = res["indicators"]["quote"][0]
            rows = [(t, interval, o, h, lo, cl) for t, o, h, lo, cl in zip(res["timestamp"], q["open"], q["high"], q["low"], q["close"])
                    if cl is not None]
            con.executemany("INSERT OR REPLACE INTO ndx_bars VALUES (?,?,?,?,?,?)", rows)
            con.commit()
            got[interval] = len(rows)
        except Exception as e:                       # noqa: BLE001
            got[interval] = f"failed: {e}"[:120]
    return got


def report(con, extra) -> dict:
    out = {"generated": time.time(), "series": {}, **extra}
    for s in SERIES:
        r = con.execute("SELECT COUNT(*), MIN(close_ts), MAX(close_ts), SUM(COALESCE(volume,0) >= ?), COUNT(DISTINCT event) "
                        "FROM markets WHERE series = ?", (MIN_VOLUME, s)).fetchone()
        cd = con.execute("SELECT COUNT(*), SUM(d.n) FROM candles_done d JOIN markets m ON m.ticker = d.ticker WHERE m.series = ?",
                         (s,)).fetchone()
        out["series"][s] = {"markets": r[0], "first_close": r[1], "last_close": r[2], "traded": r[3] or 0, "events": r[4],
                            "with_prices": cd[0] or 0, "minutes": cd[1] or 0}
    bars = dict(con.execute("SELECT interval, COUNT(*) FROM ndx_bars GROUP BY interval").fetchall())
    out["ndx_bars"] = bars
    band = in_band(con)
    done = {r[0] for r in con.execute("SELECT ticker FROM candles_done")}
    out["hourly_band"] = {"band_pct": BAND * 100, "markets": len(band), "with_prices": len(band & done)}
    todo = out["hourly_band"]["markets"] - out["hourly_band"]["with_prices"]
    out["line"] = ("; ".join(f"{s}: {v['markets']} settled markets ({v['events']} events), {v['with_prices']} with minute prices"
                             for s, v in out["series"].items())
                   + f"; hourly levels within {BAND * 100:.1f}% of the previous hour (chosen in advance): "
                   f"{out['hourly_band']['with_prices']} of {out['hourly_band']['markets']} with prices"
                   + f"; ^NDX bars {bars or 'none'}" + (f"; {todo} still to fetch (re-run to continue)" if todo > 0 else ""))
    return out


async def main(days: int) -> dict:
    con = sqlite3.connect(DB, timeout=60)
    con.executescript(SCHEMA)
    since = int(time.time()) - days * 86400
    extra = {"days": days}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as s:
        extra["yahoo"] = await yahoo(s, con)
        mk = lambda gap: Client(s, None, gap, "KXNASDAQDUD", "", polite=True)
        found = {}
        for series in SERIES:
            found[series] = await markets(mk(0.2), con, series, since)
        extra["found_this_run"] = found
        extra["candle_calls_this_run"] = await candles(mk(0.35), con, MAX_CALLS)
    rep = report(con, extra)
    REPORT.write_text(json.dumps(rep, indent=1))
    con.close()
    return rep


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=90)
    a = ap.parse_args()
    r = asyncio.run(main(a.days))
    print(r["line"])

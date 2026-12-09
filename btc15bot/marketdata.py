"""Market data for Bunji Trader (Phase 3): contract rules, order-book depth and a wider market scan.

Runs as the background job "marketdata" for up to RUN_SECONDS, then exits; the engine starts it again when its
report is older than 50 minutes. Read-only public endpoints through history.Client (GET only, polite: it gives
way to the live engine and slows down on HTTP 429). Writes data/marketdata.sqlite:

  series_rules   one row per series version: settlement sources, contract links, fee type and multiplier
  market_rules   one row per market version: rules text, lifecycle times, strike, tick structure (a new row
                 only when a rule field changes, so the history of every contract's terms is kept)
  book_snaps     order-book depth (top 10 levels each side) for the live crypto 15-minute markets every
                 BOOK_EVERY seconds: the depth that history was missing
  market_scan    top of book, volume and open interest for the series in data/slowscan.json every SCAN_EVERY
                 seconds, for Nami's wider scanner

Never deleted here; the nightly archive job can move old book_snaps rows out like other per-second data.

    python -m btc15bot.marketdata   -> data/marketdata_report.json
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import time
from pathlib import Path

import aiohttp

from .coins import COINS
from .history import Client

DB, REPORT, SLOW = Path("data/marketdata.sqlite"), Path("data/marketdata_report.json"), Path("data/slowscan.json")
RUN_SECONDS, BOOK_EVERY, OPEN_EVERY, SCAN_EVERY, RULES_EVERY = 3300, 10, 60, 900, 3600
BOOK_DEPTH = 10
CRYPTO = [c["series"] for c in COINS.values()]

SCHEMA = """
CREATE TABLE IF NOT EXISTS series_rules (series TEXT, fetched_ts REAL, hash TEXT, title TEXT, frequency TEXT, category TEXT,
  settlement_sources TEXT, contract_url TEXT, contract_terms_url TEXT, fee_type TEXT, fee_multiplier REAL,
  additional_prohibitions TEXT, raw TEXT, PRIMARY KEY (series, hash));
CREATE TABLE IF NOT EXISTS market_rules (ticker TEXT, series TEXT, event TEXT, fetched_ts REAL, hash TEXT, title TEXT,
  yes_sub_title TEXT, rules_primary TEXT, rules_secondary TEXT, open_time TEXT, close_time TEXT,
  expected_expiration_time TEXT, latest_expiration_time TEXT, settlement_timer_seconds INTEGER, can_close_early INTEGER,
  strike_type TEXT, floor_strike REAL, cap_strike REAL, price_level_structure TEXT, status TEXT, raw TEXT,
  PRIMARY KEY (ticker, hash));
CREATE TABLE IF NOT EXISTS book_snaps (ts REAL, ticker TEXT, yes TEXT, no TEXT, PRIMARY KEY (ticker, ts));
CREATE TABLE IF NOT EXISTS market_scan (ts REAL, ticker TEXT, series TEXT, close_ts REAL, yes_bid REAL, yes_ask REAL,
  last_price REAL, volume REAL, volume_24h REAL, open_interest REAL, liquidity REAL, status TEXT, PRIMARY KEY (ticker, ts));
CREATE INDEX IF NOT EXISTS market_scan_series ON market_scan(series, ts);
"""

SERIES_FIELDS = ("title", "frequency", "category", "settlement_sources", "contract_url", "contract_terms_url", "fee_type",
                 "fee_multiplier", "additional_prohibitions")
RULE_FIELDS = ("title", "yes_sub_title", "rules_primary", "rules_secondary", "open_time", "close_time",
               "expected_expiration_time", "latest_expiration_time", "settlement_timer_seconds", "can_close_early",
               "strike_type", "floor_strike", "cap_strike", "price_level_structure")


def _hash(d: dict, fields) -> str:
    return hashlib.sha256(json.dumps({k: d.get(k) for k in fields}, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _px(m: dict, name: str):
    v = m.get(f"{name}_dollars")
    if v not in (None, ""):
        return _num(v)
    v = _num(m.get(name))
    return None if v is None else (v / 100 if v > 1 else v)


def save_series(con, s: dict, now: float) -> bool:
    h = _hash(s, SERIES_FIELDS)
    cur = con.execute("INSERT OR IGNORE INTO series_rules VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (s.get("ticker"), now, h, s.get("title"), s.get("frequency"), s.get("category"),
                       json.dumps(s.get("settlement_sources")), s.get("contract_url"), s.get("contract_terms_url"),
                       s.get("fee_type"), _num(s.get("fee_multiplier")), json.dumps(s.get("additional_prohibitions")),
                       json.dumps(s)))
    return cur.rowcount > 0


def save_rules(con, m: dict, series: str, now: float) -> bool:
    h = _hash(m, RULE_FIELDS)
    cur = con.execute("INSERT OR IGNORE INTO market_rules VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (m.get("ticker"), series, m.get("event_ticker"), now, h, m.get("title"), m.get("yes_sub_title"),
                       m.get("rules_primary"), m.get("rules_secondary"), m.get("open_time"), m.get("close_time"),
                       m.get("expected_expiration_time"), m.get("latest_expiration_time"), m.get("settlement_timer_seconds"),
                       None if m.get("can_close_early") is None else int(bool(m.get("can_close_early"))),
                       m.get("strike_type"), _num(m.get("floor_strike")), _num(m.get("cap_strike")),
                       json.dumps(m.get("price_level_structure")), m.get("status"),
                       json.dumps({k: v for k, v in m.items() if k in RULE_FIELDS or k in ("ticker", "event_ticker", "status")})))
    return cur.rowcount > 0


def parse_book(d: dict) -> tuple[list, list]:
    ob = (d or {}).get("orderbook_fp") or (d or {}).get("orderbook") or {}

    def side(name):
        out = []
        for px, q in (ob.get(f"{name}_dollars") or ob.get(name) or []):
            px = float(px)
            out.append([round(px * 100) if px <= 1 else round(px), float(q)])     # cents, contracts
        return sorted(out, key=lambda x: -x[0])[:BOOK_DEPTH]
    return side("yes"), side("no")


def save_scan(con, m: dict, series: str, now: float) -> None:
    from datetime import datetime
    ct = m.get("close_time")
    close_ts = datetime.fromisoformat(ct.replace("Z", "+00:00")).timestamp() if ct else None
    con.execute("INSERT OR IGNORE INTO market_scan VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (now, m.get("ticker"), series, close_ts, _px(m, "yes_bid"), _px(m, "yes_ask"), _px(m, "last_price"),
                 _num(m.get("volume_fp") or m.get("volume")), _num(m.get("volume_24h_fp") or m.get("volume_24h")),
                 _num(m.get("open_interest_fp") or m.get("open_interest")), _num(m.get("liquidity_dollars") or m.get("liquidity")),
                 m.get("status")))


async def open_markets(c, series: str, limit: int = 200) -> list[dict]:
    out, cursor = [], ""
    for _ in range(10):
        params = {"series_ticker": series, "status": "open", "limit": limit}
        if cursor:
            params["cursor"] = cursor
        d = await c.get("/markets", **params) or {}
        out += d.get("markets", [])
        cursor = d.get("cursor")
        if not cursor:
            break
    return out


async def run(seconds: float = RUN_SECONDS) -> dict:
    con = sqlite3.connect(DB, timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    slow = json.loads(SLOW.read_text()).get("series", []) if SLOW.exists() else []
    stats = {"series_versions": 0, "rule_versions": 0, "books": 0, "scan_rows": 0, "errors": 0, "calls": 0}
    start = time.time()
    last = {"rules": 0.0, "open": 0.0, "scan": 0.0}
    current: dict[str, list[str]] = {}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as s:
        c = Client(s, None, 0.25)
        while time.time() - start < seconds:
            now = time.time()
            try:
                if now - last["rules"] >= RULES_EVERY:
                    for ser in CRYPTO + slow:
                        d = await c.get(f"/series/{ser}") or {}
                        stats["calls"] += 1
                        if d.get("series"):
                            stats["series_versions"] += save_series(con, d["series"], now)
                    last["rules"] = now
                if now - last["open"] >= OPEN_EVERY:
                    for ser in CRYPTO:
                        ms = await open_markets(c, ser, 10)
                        stats["calls"] += 1
                        current[ser] = [m["ticker"] for m in ms]
                        for m in ms:
                            stats["rule_versions"] += save_rules(con, m, ser, now)
                    last["open"] = now
                if now - last["scan"] >= SCAN_EVERY and slow:
                    for ser in slow:
                        ms = await open_markets(c, ser)
                        stats["calls"] += 1
                        for m in ms:
                            stats["rule_versions"] += save_rules(con, m, ser, now)
                            save_scan(con, m, ser, now)
                            stats["scan_rows"] += 1
                    last["scan"] = now
                for ser, tks in current.items():
                    for tk in tks:
                        d = await c.get(f"/markets/{tk}/orderbook", depth=BOOK_DEPTH)
                        stats["calls"] += 1
                        if d:
                            yes, no = parse_book(d)
                            con.execute("INSERT OR IGNORE INTO book_snaps VALUES (?,?,?,?)",
                                        (time.time(), tk, json.dumps(yes), json.dumps(no)))
                            stats["books"] += 1
                con.commit()
            except Exception as e:                          # report it and keep going; the job must not die quietly
                stats["errors"] += 1
                stats["last_error"] = f"{type(e).__name__}: {e}"[:300]
            await asyncio.sleep(max(0.0, BOOK_EVERY - (time.time() - now)))
    con.close()
    rep = {**stats, "ts": time.time(), "seconds": round(time.time() - start), "db_mb": round(DB.stat().st_size / 1e6, 1),
           "line": f"{stats['books']} order books, {stats['scan_rows']} scan rows, {stats['rule_versions']} new rule "
                   f"versions, {stats['errors']} errors"}
    REPORT.write_text(json.dumps(rep, indent=1))
    return rep


if __name__ == "__main__":
    import sys
    secs = float(sys.argv[sys.argv.index("--seconds") + 1]) if "--seconds" in sys.argv else RUN_SECONDS
    print(json.dumps(asyncio.run(run(secs))))

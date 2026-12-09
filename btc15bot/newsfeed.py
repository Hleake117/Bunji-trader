"""News and events specialist, Phase 1: records the scheduled US releases that move crypto, crypto headlines and
exchange incident notices. Nothing here changes a bet yet; the Phase 2 test checks whether the windows it would
flag really are worse for Bunji. An AI model reading headlines comes later, after that test."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
import xml.etree.ElementTree as ET_XML
from datetime import datetime
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

import aiohttp

log = logging.getLogger("news")
NY = ZoneInfo("America/New_York")
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) Bunji/1.0 (personal research app)"}

# Release dates from bls.gov/schedule and federalreserve.gov (checked Dec 4, 2026). The live BLS calendar,
# when it can be read, adds anything newer.
_JOBS = ["2026-07-02", "2026-08-07", "2026-09-04", "2026-10-02", "2026-11-06", "2026-12-04", "2027-01-08", "2027-02-05",
         "2027-03-05", "2027-04-02", "2027-05-07", "2027-06-04", "2027-07-02", "2027-08-06", "2027-09-03", "2027-10-08",
         "2027-11-05", "2027-12-03"]
_CPI = ["2026-07-14", "2026-08-12", "2026-09-11", "2026-10-14", "2026-11-10", "2026-12-10", "2027-01-13", "2027-02-11",
        "2027-03-10", "2027-04-13", "2027-05-12", "2027-06-10", "2027-07-14", "2027-08-11", "2027-09-14", "2027-10-14",
        "2027-11-10", "2027-12-10"]
_PPI = ["2026-07-15", "2026-08-13", "2026-09-10", "2026-10-15", "2026-11-13", "2026-12-15", "2027-01-14", "2027-02-12",
        "2027-03-12", "2027-04-14", "2027-05-13", "2027-06-11", "2027-07-15", "2027-08-10", "2027-09-10", "2027-10-15",
        "2027-11-12", "2027-12-15"]
_FOMC = ["2026-06-17", "2026-07-29", "2026-09-16", "2026-10-28", "2026-12-09", "2027-01-27", "2027-03-17", "2027-04-28",
         "2027-06-09", "2027-07-28", "2027-09-15", "2027-11-17"]
# how long around each kind of event a 15-minute window counts as "near" it: (before, after) in seconds
NEAR = {"data": (300, 900), "fed": (300, 3600)}

RSS = {"CoinDesk": "https://www.coindesk.com/arc/outboundfeeds/rss/",
       "Cointelegraph": "https://cointelegraph.com/rss",
       "Decrypt": "https://decrypt.co/feed",
       "The Block": "https://www.theblock.co/rss.xml"}
STATUS = {"Coinbase": "https://status.coinbase.com/api/v2/incidents/unresolved.json",
          "Kraken": "https://status.kraken.com/api/v2/incidents/unresolved.json",
          "Kalshi": "https://status.kalshi.com/api/v2/incidents/unresolved.json"}
BLS_ICS = "https://www.bls.gov/schedule/news_release/bls.ics"
COIN_WORDS = {"BTC": r"bitcoin|btc", "ETH": r"ethereum|ether|eth", "SOL": r"solana|sol",
              "XRP": r"xrp|ripple", "DOGE": r"dogecoin|doge", "MACRO": r"fed|fomc|powell|cpi|inflation|payrolls|jobs report|tariffs?|rate cut|rate hike"}
_COIN_RE = {c: re.compile(rf"\b({w})\b", re.I) for c, w in COIN_WORDS.items()}
# exchange incidents worth showing: trading, data feeds or our coins (not, say, one bank's payment rail)
RELEVANT = re.compile(r"\b(trad\w*|api|websocket|orders?|market data|outage|degraded|latency|delays? in (?:trading|orders)|"
                      r"futures|perp\w*|bitcoin|btc|ether(?:eum)?|eth|solana|sol|xrp|doge(?:coin)?)\b", re.I)
_KEY_RELEASES = (("Employment Situation", "Jobs report"), ("Consumer Price Index", "CPI"), ("Producer Price Index", "PPI"))


def _at(day: str, hh: int, mm: int) -> float:
    y, m, d = map(int, day.split("-"))
    return datetime(y, m, d, hh, mm, tzinfo=NY).timestamp()


def builtin_calendar() -> list[tuple]:
    ev = [(_at(d, 8, 30), "Jobs report", "data") for d in _JOBS]
    ev += [(_at(d, 8, 30), "CPI", "data") for d in _CPI]
    ev += [(_at(d, 8, 30), "PPI", "data") for d in _PPI]
    ev += [(_at(d, 14, 0), "Fed decision", "fed") for d in _FOMC]
    return sorted(ev)


def tag_coins(text: str) -> list[str]:
    return [c for c, rx in _COIN_RE.items() if rx.search(text or "")]


def parse_rss(xml_text: str, source: str) -> list[dict]:
    """RSS 2.0 or Atom -> [{id, published, title, link, coins}]."""
    out = []
    try:
        root = ET_XML.fromstring(xml_text)
    except ET_XML.ParseError:
        return out
    ns = {"a": "http://www.w3.org/2005/Atom"}
    items = root.findall(".//item") or root.findall(".//a:entry", ns)
    for it in items[:60]:
        def txt(tag):
            el = it.find(tag) if not tag.startswith("a:") else it.find(tag, ns)
            return (el.text or "").strip() if el is not None and el.text else ""
        title = txt("title") or txt("a:title")
        link = txt("link")
        if not link:
            el = it.find("a:link", ns)
            link = el.get("href", "") if el is not None else ""
        when = txt("pubDate") or txt("a:updated") or txt("a:published")
        pub = None
        if when:
            try:
                pub = parsedate_to_datetime(when).timestamp()
            except (TypeError, ValueError):
                try:
                    pub = datetime.fromisoformat(when.replace("Z", "+00:00")).timestamp()
                except ValueError:
                    pub = None
        if not title:
            continue
        key = txt("guid") or link or title
        out.append({"id": hashlib.sha1(f"{source}|{key}".encode()).hexdigest()[:20], "published": pub,
                    "title": re.sub(r"\s+", " ", title)[:300], "link": link[:500], "coins": tag_coins(title)})
    return out


def parse_ics(text: str) -> list[tuple]:
    """BLS iCalendar -> [(ts, name, 'data')] for the releases that move markets."""
    out, cur = [], {}
    for line in re.sub(r"\r?\n[ \t]", "", text).splitlines():
        if line.startswith("BEGIN:VEVENT"):
            cur = {}
        elif line.startswith("END:VEVENT"):
            name = next((short for long, short in _KEY_RELEASES if long.lower() in cur.get("SUMMARY", "").lower()), None)
            ts = cur.get("ts")
            if name and ts:
                out.append((ts, name, "data"))
        elif line.startswith("SUMMARY"):
            cur["SUMMARY"] = line.split(":", 1)[-1]
        elif line.startswith("DTSTART"):
            head, _, val = line.partition(":")
            val = val.strip()
            try:
                if val.endswith("Z"):
                    cur["ts"] = datetime.strptime(val, "%Y%m%dT%H%M%SZ").replace(tzinfo=ZoneInfo("UTC")).timestamp()
                elif "T" in val:
                    cur["ts"] = datetime.strptime(val, "%Y%m%dT%H%M%S").replace(tzinfo=NY).timestamp()
            except ValueError:
                pass
    return out


def event_near(events, open_ts: float, close_ts: float):
    """The first scheduled event whose time (with its margin) overlaps this window, or None."""
    for ts, name, kind in events:
        before, after = NEAR.get(kind, (300, 900))
        if ts - before < close_ts and ts + after > open_ts:
            return ts, name, kind
    return None


class NewsDesk:
    def __init__(self, store) -> None:
        self.store = store
        self.events: list[tuple] = builtin_calendar()
        self.calendar_source = "built-in dates (BLS and Fed schedules, checked Dec 4)"
        self.feeds: dict[str, dict] = {s: {"ok": None, "last": None, "error": None, "n": 0} for s in list(RSS) + list(STATUS)}
        self._save_calendar(self.events, "built-in")

    def _save_calendar(self, events, source) -> None:
        self.store.con.executemany("INSERT OR IGNORE INTO calendar VALUES (?,?,?,?)",
                                   [(ts, name, kind, source) for ts, name, kind in events])
        self.store.commit()

    def near(self, open_ts, close_ts):
        return event_near(self.events, open_ts, close_ts)

    def upcoming(self, now: float, n: int = 6) -> list[dict]:
        return [{"ts": ts, "name": name, "kind": kind} for ts, name, kind in self.events if ts + NEAR[kind][1] > now][:n]

    async def _get(self, s, url) -> tuple[int, str]:
        async with s.get(url, headers=UA) as r:
            return r.status, await r.text(errors="replace")

    async def calendar_loop(self) -> None:
        while True:
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s:
                    code, text = await self._get(s, BLS_ICS)
                if code != 200:
                    raise RuntimeError(f"HTTP {code}")
                found = parse_ics(text)
                if found:
                    have = {(round(ts), name) for ts, name, _k in self.events}
                    new = [e for e in found if (round(e[0]), e[1]) not in have]
                    self.events = sorted(self.events + new)
                    self._save_calendar(new, "bls.ics")
                    self.calendar_source = f"BLS live calendar plus Fed dates (updated {datetime.now(NY):%b %-d})"
            except Exception as e:
                log.info("BLS calendar not readable (%s); using the built-in dates", e)
            await asyncio.sleep(86400)

    async def headlines_loop(self) -> None:
        while True:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
                for source, url in RSS.items():
                    st = self.feeds[source]
                    try:
                        code, text = await self._get(s, url)
                        if code != 200:
                            raise RuntimeError(f"HTTP {code}")
                        items = parse_rss(text, source)
                        now = time.time()
                        cur = self.store.con.executemany(
                            "INSERT OR IGNORE INTO headlines VALUES (?,?,?,?,?,?,?)",
                            [(x["id"], now, x["published"], source, x["title"], x["link"], ",".join(x["coins"]))
                             for x in items])
                        st.update(ok=bool(items), last=now, error=None if items else "empty feed", n=st["n"] + max(cur.rowcount, 0))
                    except Exception as e:
                        st.update(ok=False, error=str(e)[:120])
                    await asyncio.sleep(2)
                self.store.commit()
            await asyncio.sleep(120)

    async def status_loop(self) -> None:
        while True:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
                for source, url in STATUS.items():
                    st = self.feeds[source]
                    try:
                        async with s.get(url, headers=UA) as r:
                            if r.status != 200:
                                raise RuntimeError(f"HTTP {r.status}")
                            d = await r.json(content_type=None)
                        now = time.time()
                        open_ids = []
                        for inc in d.get("incidents") or []:
                            open_ids.append(f"{source}:{inc.get('id')}")
                            upd = inc.get("updated_at") or inc.get("created_at")
                            try:
                                upd_ts = datetime.fromisoformat(str(upd).replace("Z", "+00:00")).timestamp()
                            except ValueError:
                                upd_ts = now
                            self.store.con.execute(
                                "INSERT INTO notices (id,seen,source,name,status,impact,updated,resolved) VALUES (?,?,?,?,?,?,?,NULL) "
                                "ON CONFLICT(id) DO UPDATE SET status=excluded.status, impact=excluded.impact, updated=excluded.updated",
                                (f"{source}:{inc.get('id')}", now, source, str(inc.get("name"))[:200], inc.get("status"),
                                 inc.get("impact"), upd_ts))
                        q = "UPDATE notices SET resolved=? WHERE source=? AND resolved IS NULL"
                        args = [now, source]
                        if open_ids:
                            q += " AND id NOT IN (%s)" % ",".join("?" * len(open_ids))
                            args += open_ids
                        self.store.con.execute(q, args)
                        st.update(ok=True, last=now, error=None)
                    except Exception as e:
                        st.update(ok=False, error=str(e)[:120])
                self.store.commit()
            await asyncio.sleep(300)

    def counts(self, now: float, coin: str, minutes: int = 60) -> int:
        return self.store.con.execute("SELECT COUNT(*) FROM headlines WHERE seen > ? AND (coins LIKE ? OR coins LIKE '%MACRO%')",
                                      (now - minutes * 60, f"%{coin}%")).fetchone()[0]

    def snapshot(self, now: float) -> dict:
        con = self.store.con
        heads = [dict(r) for r in con.execute(
            "SELECT seen, published, source, title, coins FROM headlines ORDER BY COALESCE(published, seen) DESC LIMIT 14")]
        today = con.execute("SELECT COUNT(*) FROM headlines WHERE seen > ?", (now - 86400,)).fetchone()[0]
        notices = [dict(r) for r in con.execute(
            "SELECT source, name, status, impact, updated FROM notices WHERE resolved IS NULL ORDER BY updated DESC LIMIT 40")]
        notices = [x for x in notices if x["impact"] in ("major", "critical") or RELEVANT.search(x["name"] or "")][:6]
        up = self.upcoming(now)
        rss_ok = sum(1 for s in RSS if self.feeds[s]["ok"])
        nxt = up[0] if up else None
        when = datetime.fromtimestamp(nxt["ts"], NY).strftime("%a %b %-d, %-I:%M %p") if nxt else None
        line = (f"Next: {nxt['name']} {when}" if nxt else "No scheduled events ahead") + f"; {today} headlines in 24 h"
        return {"upcoming": up, "headlines": heads, "notices": notices, "calendar_source": self.calendar_source,
                "feeds": {k: v for k, v in self.feeds.items() if k in RSS}, "feeds_ok": rss_ok, "feeds_total": len(RSS), "headlines_24h": today, "headline_line": line}

"""Tests for the bot team: futures recorder, news and events recorder, data watchdog (no network)."""
import time
from collections import deque
from types import SimpleNamespace

import pytest

from btc15bot import futures, newsfeed
from btc15bot.team import TeamStore
from btc15bot.watchdog import Watchdog


def test_coinbase_futures_prefers_long_dated_perp_style():
    products = [
        {"product_id": "BIT-24DEC26-CDE", "volume_24h": "900000",
         "future_product_details": {"contract_root_unit": "BTC", "contract_expiry": "2026-12-24T16:00:00Z"}},
        {"product_id": "BIP-20DEC30-CDE", "volume_24h": "500000",
         "future_product_details": {"contract_root_unit": "BTC", "contract_expiry": "2089-12-30T16:00:00Z"}},
        {"product_id": "SOL-24DEC26-CDE", "volume_24h": "10",
         "future_product_details": {"contract_root_unit": "SOL", "contract_expiry": "2026-12-24T16:00:00Z"}},
        {"product_id": "LC-24DEC26-CDE", "volume_24h": "99",
         "future_product_details": {"contract_root_unit": "LTC", "contract_expiry": "2026-12-24T16:00:00Z"}},
    ]
    assert futures.pick_coinbase_futures(products, ["BTC", "SOL", "XRP"]) == {"BTC": "BIP-20DEC30-CDE", "SOL": "SOL-24DEC26-CDE"}


def test_iso_ts_handles_nanoseconds():
    assert futures.iso_ts("2026-12-04T17:31:34.500000000Z") == pytest.approx(1796405494.5)
    assert futures.iso_ts(None) is None and futures.iso_ts("junk") is None


def test_futures_book_saves_only_changes(tmp_path):
    store = TeamStore(tmp_path / "team.sqlite")
    book = futures.FuturesBook(["BTC", "ETH"])
    book.update("BTC", "kf", "100", "102", "101", 1.0)
    sec = int(time.time())
    book.snap(sec, store)
    book.snap(sec + 1, store)                      # nothing new: no second row
    book.update("BTC", "kf", "103", "105", None, 2.0)
    book.snap(sec + 2, store)
    rows = store.con.execute("SELECT sec, mid FROM fut_ticks ORDER BY sec").fetchall()
    assert [tuple(r) for r in rows] == [(sec, 101.0), (sec + 2, 104.0)]
    assert book.rows_written == 2
    book.update("ETH", "cs", None, None, "0", None)    # no usable price: ignored
    assert ("ETH", "cs") not in book.q


RSS = """<?xml version="1.0"?><rss><channel>
<item><title>Bitcoin jumps after CPI   cools</title><link>https://x.test/a</link><guid>a1</guid>
<pubDate>Fri, 04 Dec 2026 13:31:00 GMT</pubDate></item>
<item><title>Solana outage hits DEXs</title><link>https://x.test/b</link></item>
</channel></rss>"""
ATOM = """<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>XRP ETF filing</title>
<link href="https://y.test/c"/><updated>2026-12-04T13:00:00Z</updated></entry></feed>"""


def test_parse_rss_and_atom():
    a = newsfeed.parse_rss(RSS, "T")
    assert [x["title"] for x in a] == ["Bitcoin jumps after CPI cools", "Solana outage hits DEXs"]
    assert a[0]["coins"] == ["BTC", "MACRO"] and a[1]["coins"] == ["SOL"]
    assert a[0]["published"] == pytest.approx(1796391060)
    b = newsfeed.parse_rss(ATOM, "T")
    assert b[0]["link"] == "https://y.test/c" and b[0]["coins"] == ["XRP"]
    assert newsfeed.parse_rss("not xml", "T") == []


ICS = "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nDTSTART;TZID=US-Eastern:20270113T083000\r\nSUMMARY:Consumer Price \r\n Index for December 2026\r\nEND:VEVENT\r\n" \
      "BEGIN:VEVENT\r\nDTSTART:20270114T133000Z\r\nSUMMARY:Producer Price Index for December 2026\r\nEND:VEVENT\r\n" \
      "BEGIN:VEVENT\r\nDTSTART;TZID=US-Eastern:20270115T100000\r\nSUMMARY:State Employment and Unemployment\r\nEND:VEVENT\r\nEND:VCALENDAR"


def test_parse_ics_keeps_market_moving_releases():
    ev = newsfeed.parse_ics(ICS)
    assert [(n, k) for _t, n, k in ev] == [("CPI", "data"), ("PPI", "data")]
    assert ev[0][0] == newsfeed._at("2027-01-13", 8, 30) and ev[1][0] == newsfeed._at("2027-01-14", 8, 30)


def test_event_near_flags_the_right_windows():
    ev = newsfeed.builtin_calendar()
    t = newsfeed._at("2026-12-10", 8, 30)                       # CPI
    assert newsfeed.event_near(ev, t - 900, t)[1] == "CPI"
    assert newsfeed.event_near(ev, t, t + 900)[1] == "CPI"
    assert newsfeed.event_near(ev, t + 900, t + 1800) is None
    fed = newsfeed._at("2026-12-09", 14, 0)
    assert newsfeed.event_near(ev, fed + 2700, fed + 3600)[1] == "Fed decision"
    assert newsfeed.event_near(ev, fed + 3600, fed + 4500) is None


class _Buf:
    def __init__(self, ok=True):
        self.ok = ok

    def window(self, end, n=901):
        return [1.0] if self.ok else None


def _engine(now, idx_age=1.0, lag=0.8, silent=0.5, connected=True):
    st = SimpleNamespace(_ws=object() if connected else None, last_msg=now - silent, quotes={},
                         index_age=lambda i, t=None: idx_age, index_lag=lambda i: lag)
    pulled = []
    eng = SimpleNamespace(stream=st, errors=deque(), windows={}, book=SimpleNamespace(last={}),
                          status={"started": now - 3600}, notify=lambda *a: None, event=lambda *a: None,
                          coins={"BTC": SimpleNamespace(index="BRTI", buf=_Buf(), current=None)},
                          pull_resting=lambda w, o, t, why: pulled.append((w["ticker"], why)))
    return eng, pulled


def test_watchdog_healthy_then_stale_then_back():
    now = time.time()
    eng, pulled = _engine(now)
    wd = Watchdog(eng)
    wd.check(now)
    assert wd.blocks("BTC") is None and wd.coins["BTC"]["status"] == "ok"
    eng.windows["T1"] = {"ticker": "T1", "coin": "BTC", "maker": {"status": "resting"}}
    eng.stream.index_age = lambda i, t=None: 9.0
    wd.check(now + 1)
    assert "last updated 9s ago" in wd.blocks("BTC")
    assert pulled == [("T1", "data watchdog: BRTI last updated 9s ago")]
    assert wd.held_secs["BTC"] == 1
    eng.stream.index_age = lambda i, t=None: 0.5
    wd.check(now + 2)
    assert wd.blocks("BTC") is None
    assert [c["status"] for c in wd.changes] == ["ok", "stale"]


@pytest.mark.parametrize("kw, words", [({"connected": False}, "not connected"), ({"silent": 30}, "silent"),
                                       ({"lag": 6.0}, "off our clock")])
def test_watchdog_blocks_on_broken_feed(kw, words):
    now = time.time()
    eng, _ = _engine(now, **kw)
    wd = Watchdog(eng)
    wd.check(now)
    assert words in (wd.blocks("BTC") or "")


def test_watchdog_only_reports_minor_issues():
    now = time.time()
    eng, _ = _engine(now, lag=3.0)
    eng.errors.extend([(now - 10, "429", "BTC")] * 6)
    wd = Watchdog(eng)
    wd.check(now)
    x = wd.coins["BTC"]
    assert x["status"] == "warn" and wd.blocks("BTC") is None
    assert any("request errors" in r for r in x["reasons"]) and any("off our clock" in r for r in x["reasons"])


def test_only_relevant_exchange_notices_are_shown():
    rx = newsfeed.RELEVANT
    assert not rx.search("Bank Payments Unavailable - INR (India)")
    assert not rx.search("Hivemapper (HONEY) Funding Delays")
    assert rx.search("Degraded performance on Advanced Trade API") and rx.search("Delayed SOL deposits")

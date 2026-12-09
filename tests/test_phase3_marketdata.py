"""Phase 3: the market-data job (engine side), the contract store, fee structures, the wider scanner, and a
replay that uses recorded depth without looking ahead."""
import json
import sqlite3
import time
from fractions import Fraction
from pathlib import Path

import pytest

from btc15bot import marketdata as md
from bunji_trader.contracts import ContractStore
from bunji_trader.fees import fee_cents, rates_for
from bunji_trader.scanner import ScanCriteria, classify

SERIES = {"ticker": "KXBTC15M", "title": "BTC 15 min", "frequency": "fifteen_min", "category": "Crypto",
          "settlement_sources": [{"name": "CF Benchmarks", "url": "https://www.cfbenchmarks.com/data/indices/BRTI"}],
          "contract_url": "https://kalshi.com/contract.pdf", "contract_terms_url": "https://kalshi.com/terms.pdf",
          "fee_type": "quadratic", "fee_multiplier": 1, "additional_prohibitions": [], "volume_fp": "1.00"}


def market(tk="KXBTC15M-26DEC091400-00", rules="If the BRTI average ... resolves to Yes.", close="2026-12-09T19:00:00Z"):
    return {"ticker": tk, "event_ticker": tk.rsplit("-", 1)[0], "title": "BTC up?", "yes_sub_title": "Up",
            "rules_primary": rules, "rules_secondary": "", "open_time": "2026-12-09T18:45:00Z", "close_time": close,
            "expected_expiration_time": close, "latest_expiration_time": "2026-12-09T19:05:00Z",
            "settlement_timer_seconds": 60, "can_close_early": False, "strike_type": "greater", "floor_strike": 50000.0,
            "status": "active", "yes_bid_dollars": "0.4400", "yes_ask_dollars": "0.4500", "last_price_dollars": "0.4500",
            "volume_fp": "1500.00", "volume_24h_fp": "900.00", "open_interest_fp": "300.00", "liquidity_dollars": "1200.00"}


@pytest.fixture
def db(tmp_path):
    p = tmp_path / "marketdata.sqlite"
    con = sqlite3.connect(p)
    con.executescript(md.SCHEMA)
    return p, con


def test_fee_structures():
    assert rates_for("quadratic", 1) == (Fraction(7, 100), 0)
    t, m = rates_for("quadratic_with_maker_fees", 1)
    assert m == Fraction(175, 10000)
    assert rates_for("quadratic_with_combo_maker_fees", 2)[1] == Fraction(7, 100)
    assert rates_for("flat", 1) is None and rates_for("quadratic", None) is None
    assert fee_cents(10, 50, rates_for("quadratic", Fraction(1, 2))[0]) == 9      # 0.035 x 10 x .25 = 8.75 -> 9c


def test_rules_are_versioned_not_overwritten(db):
    p, con = db
    assert md.save_series(con, SERIES, 100.0)
    assert not md.save_series(con, SERIES, 200.0)                  # nothing changed: no new row
    assert md.save_rules(con, market(), "KXBTC15M", 100.0)
    assert not md.save_rules(con, {**market(), "yes_bid_dollars": "0.10"}, "KXBTC15M", 150.0)   # prices aren't rules
    assert md.save_rules(con, market(rules="Amended rule text."), "KXBTC15M", 200.0)
    con.commit()
    st = ContractStore(p)
    assert st.market("KXBTC15M-26DEC091400-00")["rules_primary"] == "Amended rule text."
    assert st.market("KXBTC15M-26DEC091400-00", at=120.0)["rules_primary"].startswith("If the BRTI")
    s = st.series("KXBTC15M")
    assert s["fee_rates"] == (Fraction(7, 100), 0) and s["settlement_sources"][0]["name"] == "CF Benchmarks"
    assert st.market("KXBTC15M-26DEC091400-00")["close_time_ts"] == 1796842800.0


def test_order_books_parse_both_formats(db):
    p, con = db
    yes, no = md.parse_book({"orderbook_fp": {"yes_dollars": [["0.4400", "120.00"], ["0.4300", "50.00"]],
                                              "no_dollars": [["0.5500", "80.00"]]}})
    assert yes == [[44, 120.0], [43, 50.0]] and no == [[55, 80.0]]
    yes, no = md.parse_book({"orderbook": {"yes": [[44, 120]], "no": None}})
    assert yes == [[44, 120.0]] and no == []
    for ts in (100.0, 110.0, 120.0):
        con.execute("INSERT INTO book_snaps VALUES (?,?,?,?)", (ts, "T", json.dumps([[44, 120]]), json.dumps([[55, 80]])))
    con.commit()
    st = ContractStore(p)
    assert st.depth("T", 115.0)[0] == 110.0 and st.depth("T", 115.0, after=True)[0] == 120.0
    assert st.depth("T", 200.0) is None and st.book("T", 121.0).best_ask("yes") == 45


def test_scan_rows_and_scanner_classes(db):
    p, con = db
    now = 1796842000.0
    md.save_scan(con, market(), "KXBTC15M", now - 900)
    con.commit()
    rows = ContractStore(p).scans(0)
    assert rows[0]["yes_bid"] == 0.44 and rows[0]["volume_24h"] == 900.0
    base = {"series": "KXHIGHNY", "close_ts": now + 86400, "last_price": 0.5, "volume_24h": 500.0}
    rows = [
        {**base, "ts": now - 900, "ticker": "MOVE", "yes_bid": 0.30, "yes_ask": 0.32},
        {**base, "ts": now, "ticker": "MOVE", "yes_bid": 0.45, "yes_ask": 0.47},             # +15c: unusual and tradable
        {**base, "ts": now, "ticker": "WIDE", "yes_bid": 0.20, "yes_ask": 0.40},             # 20c spread
        {**base, "ts": now, "ticker": "BAD", "yes_bid": 0.60, "yes_ask": 0.40},              # crossed
        {**base, "ts": now, "ticker": "CALM", "yes_bid": 0.50, "yes_ask": 0.52},
        {**base, "ts": now, "ticker": "SOON", "yes_bid": 0.50, "yes_ask": 0.52, "close_ts": now + 600},
        {**base, "ts": now - 900, "ticker": "BURST", "yes_bid": 0.50, "yes_ask": 0.52, "volume": 1000.0, "volume_24h": 960.0},
        {**base, "ts": now, "ticker": "BURST", "yes_bid": 0.50, "yes_ask": 0.52, "volume": 1600.0, "volume_24h": 1560.0},
        {**base, "ts": now - 900, "ticker": "BIGSTRIKE", "yes_bid": 0.50, "yes_ask": 0.52, "volume": 90000.0, "volume_24h": 96000.0},
        {**base, "ts": now, "ticker": "BIGSTRIKE", "yes_bid": 0.50, "yes_ask": 0.52, "volume": 91000.0, "volume_24h": 96000.0},
    ]
    got = {lead.ticker: lead for lead in classify(rows, now, ScanCriteria())}
    assert got["MOVE"].cls == "potential opportunity" and got["MOVE"].move_c == 15.0
    assert got["WIDE"].cls == "unsuitable" and got["BAD"].cls == "anomaly"
    assert got["CALM"].cls == "normal" and got["SOON"].cls == "unsuitable"
    assert any("no strategy covers" in r for r in got["MOVE"].reasons)
    assert got["BURST"].cls == "potential opportunity" and "own 24h pace" in got["BURST"].reasons[0]   # 600 vs ~16 expected
    assert got["BIGSTRIKE"].cls == "normal"            # trades a lot, but at its usual pace: not unusual


def test_marketdata_job_has_no_write_calls():
    src = Path(md.__file__).read_text()
    assert ".post(" not in src and ".put(" not in src and ".delete(" not in src and "headers(" not in src
    assert "Client(s, None" in src                                    # no signer: public, read-only


# ------------------------------------------------------------------ replay with recorded depth
def build_history(d: Path, now: float):
    """Two windows for BTC with every bot's minute answers, quotes, results, book snaps and rules."""
    team = sqlite3.connect(d / "team.sqlite")
    team.execute("CREATE TABLE answers (ticker TEXT, minute INTEGER, bot TEXT, ts REAL, coin TEXT, p_up REAL, sig1 REAL, "
                 "sig2 REAL, sig3 REAL, flag TEXT, mid REAL, y REAL)")
    team.execute("CREATE TABLE calendar (ts REAL, name TEXT, kind TEXT, source TEXT)")
    main = sqlite3.connect(d / "btc15.sqlite")
    main.execute("CREATE TABLE quotes (ts REAL, ticker TEXT, open_ts REAL, close_ts REAL, strike REAL, yes_bid REAL, "
                 "yes_ask REAL, no_bid REAL, no_ask REAL, spot REAL, sigma REAL, p_up REAL)")
    mdc = sqlite3.connect(d / "marketdata.sqlite")
    mdc.executescript(md.SCHEMA)
    md.save_series(mdc, SERIES, now - 7200)
    tickers = []
    for w, y in ((0, 1.0), (1, 0.0)):
        open_ts = now - 7200 + w * 900
        tk = f"KXBTC15M-W{w}"
        tickers.append(tk)
        md.save_rules(mdc, market(tk), "KXBTC15M", open_ts - 30)
        for minute in range(15):
            ts = open_ts + minute * 60
            for bot, p in (("anchored", 0.60), ("bunji", 0.60), ("market", 0.445)):
                team.execute("INSERT INTO answers VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                             (tk, minute, bot, ts, "BTC", p, None, None, None, None, 0.445, y))
            main.execute("INSERT INTO quotes VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                         (ts - 1, tk, open_ts, open_ts + 900, 50000.0, 0.44, 0.45, 0.55, 0.56, 50100.0, 0.5, 0.6))
            mdc.execute("INSERT INTO book_snaps VALUES (?,?,?,?)", (ts + 4, tk, json.dumps([[44, 40]]), json.dumps([[55, 40]])))
    for c in (team, main, mdc):
        c.commit()
    return tickers


def test_replay_uses_recorded_depth_without_looking_ahead(tmp_path):
    from bunji_trader.replay import load, run
    now = time.time()
    tickers = build_history(tmp_path, now)
    snaps, results = load(tmp_path, now - 3 * 3600, now)
    assert snaps and all(s.depth_known and s.contract and s.series_info for s in snaps)
    team = sqlite3.connect(tmp_path / "team.sqlite")
    minute_ts = {(tk, m): ts for tk, m, ts in team.execute("SELECT ticker, minute, ts FROM answers WHERE bot='anchored'")}
    for s in snaps:                                    # the crew looks at the book after the probabilities were known
        assert s.ts >= minute_ts[(s.market, s.minute)] and s.book.ts == s.ts
    assert results == {tickers[0]: "yes", tickers[1]: "no"}
    out = run(tmp_path, 3, tmp_path / "replay.sqlite")
    late = out["by_strategy"]["late_anchor"]
    assert late["decisions"] == 2 and "BLOCKED_BY_RISK" not in late["outcomes"]   # depth known: risk no longer refuses
    assert set(late["outcomes"]) <= {"NO_TRADE", "REJECTED"}       # 15-point gap + no validated edge: Usopp objects
    rc = sqlite3.connect(tmp_path / "replay.sqlite")
    assert rc.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0

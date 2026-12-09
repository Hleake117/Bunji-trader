"""Dec 8: the online learner, the once-a-minute paper decision and the fill check."""
import json
import math
import sqlite3

import numpy as np
import pytest

from btc15bot import fillcheck
from btc15bot.online import OnlineLearner


def _sig(x):
    return 1 / (1 + math.exp(-x))


def test_online_learner_starts_at_market_and_learns_only_real_skill():
    rng = np.random.default_rng(1)
    L = OnlineLearner(["good", "noise"])
    assert L.predict(0.63, {"good": 0.9, "noise": 0.1}) == pytest.approx(0.63)   # weights start at 0 = Kalshi's price
    for w in range(3000):
        truth = rng.normal(0, 1.2)                     # the true log-odds
        lm = truth + rng.normal(0, 0.6)                # Kalshi's price: noisy
        y = float(rng.random() < _sig(truth))
        rows = []
        for _ in range(5):
            mid = _sig(lm + rng.normal(0, 0.05))
            rows.append((mid, {"good": _sig(truth + rng.normal(0, 0.1)), "noise": _sig(lm + rng.normal(0, 0.8))}, y))
        assert L.update(rows, f"T{w}")
    assert L.wbar["good"] > 0.4                           # the bot that knows more gets weight
    assert abs(L.wbar["noise"]) < 0.1                     # pure noise is ignored
    assert L.skill() > 0                               # its running (out-of-sample) score beats the market
    assert not L.update(rows, "T2999")                 # never learns the same window twice


def test_online_learner_stays_at_market_when_no_bot_has_skill(tmp_path):
    rng = np.random.default_rng(2)
    L = OnlineLearner(["a", "b"])
    for w in range(2000):
        lm = rng.normal(0, 1.0)
        y = float(rng.random() < _sig(lm))              # Kalshi's price is right
        rows = [(_sig(lm), {"a": _sig(lm + rng.normal(0, 0.5)), "b": _sig(lm + rng.normal(0, 0.5))}, y) for _ in range(4)]
        L.update(rows, f"T{w}")
    assert abs(L.wbar["a"]) < 0.1 and abs(L.wbar["b"]) < 0.1     # the weights it predicts with
    path = tmp_path / "online.json"
    L.save(path)
    M = OnlineLearner.load(path, ["a", "b"])
    assert M.w == L.w and M.wbar == L.wbar and M.updates == L.updates and M.learned[-1] == "T1999"
    assert OnlineLearner.load(path, ["a", "c"]).updates == 0       # a different team of bots starts afresh


def _engine():
    from btc15bot.config import Config
    from btc15bot.engine import Engine
    cfg = Config()
    cfg.db_path = ":memory:"
    cfg.coins = ["BTC"]
    cfg.news_stand_aside = False
    cfg.trade_hours_et = (0, 24)
    e = Engine(cfg)
    e.watchdog.blocks = lambda coin: None
    e._trained = lambda w: True
    e.coin("BTC").predictor.blocked_by = lambda *a, **k: None
    return e


def test_paper_bets_decide_once_a_minute():
    e = _engine()
    rules = e.rules("BTC")
    m = int(rules["entry_min_secs_in"] // 60) + 1
    assert (m + 1) * 60 <= rules["entry_max_secs_in"]
    t0 = 1_796_000_000.0
    w = {"ticker": "KXBTC15M-26DEC081200-00", "coin": "BTC", "open": t0, "close": t0 + 900}
    q = {"yes_bid": 0.49, "yes_ask": 0.51, "no_bid": 0.49, "no_ask": 0.51}
    f = {"mom60": 0.0, "K": 100.0, "S": 100.0}
    n = lambda: e.con.execute("SELECT COUNT(*) FROM paper_trades").fetchone()[0]
    e._maybe_bet(w, q, f, 0.50, t0 + m * 60 + 0.2, m * 60 + 0.2)          # minute mark: no edge
    assert n() == 0 and w["decision"].startswith("No edge")
    e._maybe_bet(w, q, f, 0.80, t0 + m * 60 + 5.2, m * 60 + 5.2)          # a blip mid-minute is not looked at
    assert n() == 0 and w["decision"].startswith("No edge")
    e._maybe_bet(w, q, f, 0.80, t0 + (m + 1) * 60 + 0.2, (m + 1) * 60 + 0.2)   # next minute mark: bets
    assert n() == 1
    e2 = _engine()
    e2.cfg.decide_each_minute = False                                     # the old way: every second
    w2 = dict(w, ticker="KXBTC15M-26DEC081215-15")
    e2._maybe_bet(w2, q, f, 0.50, t0 + m * 60 + 0.2, m * 60 + 0.2)
    e2._maybe_bet(w2, q, f, 0.80, t0 + m * 60 + 5.2, m * 60 + 5.2)
    assert e2.con.execute("SELECT COUNT(*) FROM paper_trades").fetchone()[0] == 1


def test_fill_check_tags_against_the_tape(tmp_path, monkeypatch):
    main, team, tape = tmp_path / "btc15.sqlite", tmp_path / "team.sqlite", tmp_path / "tsec.sqlite"
    monkeypatch.setattr(fillcheck, "MAIN", main)
    monkeypatch.setattr(fillcheck, "TEAM", team)
    monkeypatch.setattr(fillcheck, "TAPE", tape)
    monkeypatch.setattr(fillcheck, "OUT", tmp_path / "fills.sqlite")
    monkeypatch.setattr(fillcheck, "REPORT", tmp_path / "fill_report.json")
    c = sqlite3.connect(main)
    for t in ("paper_trades", "forward_trades"):
        c.execute(f"CREATE TABLE {t} (id INTEGER PRIMARY KEY, ts REAL, ticker TEXT, side TEXT, price REAL, contracts INTEGER, "
                  "fee REAL, pnl REAL)")
    T = 1_796_000_000
    bets = [(1, T, "A", "yes", 0.55, 18, 0.18, 7.92),     # tape: a YES buy at 55c 3 s later -> confirmed
            (2, T, "B", "yes", 0.55, 18, 0.18, -10.08),   # best YES buy 56c -> near
            (3, T, "C", "yes", 0.55, 18, 0.18, 7.92),     # only 60c -> worse
            (4, T, "D", "no", 0.40, 25, 0.17, 14.83),     # YES sold at 60c = NO bought at 40c -> confirmed
            (5, T, "E", "yes", 0.55, 18, 0.18, 7.92),     # trades only 30 s later -> quiet
            (6, T, "Z", "yes", 0.55, 18, 0.18, 7.92)]     # no tape for this market
    c.executemany("INSERT INTO paper_trades VALUES (?,?,?,?,?,?,?,?)", bets)
    c.commit()
    c = sqlite3.connect(team)
    c.execute("CREATE TABLE team_bets (id INTEGER PRIMARY KEY, book TEXT, ts REAL, ticker TEXT, side TEXT, price REAL, n INTEGER, "
              "fee REAL, pnl REAL)")
    c.execute("INSERT INTO team_bets VALUES (1, 'late', ?, 'A', 'yes', 0.55, 18, 0.18, 7.92)", (T,))
    c.commit()
    c = sqlite3.connect(tape)
    c.execute("CREATE TABLE tsec (ticker TEXT, ts INTEGER, buy_min REAL, buy_max REAL, buy_vol REAL, sell_min REAL, sell_max REAL, "
              "sell_vol REAL, PRIMARY KEY (ticker, ts))")
    c.executemany("INSERT INTO tsec VALUES (?,?,NULL,?,?,?,NULL,?)", [
        ("A", T + 3, 0.55, 5, None, 0), ("B", T + 2, 0.56, 5, None, 0), ("C", T + 1, 0.60, 5, None, 0),
        ("D", T + 4, None, 0, 0.60, 7), ("E", T + 30, 0.50, 5, None, 0), ("A", T + 100, 0.5, 1, None, 0)])
    c.commit()
    r = fillcheck.run()
    p = r["books"]["paper"]
    assert p["tags"] == {"confirmed": 2, "near": 1, "worse": 1, "quiet": 1, "no tape": 1}
    assert p["with_tape"] == 5 and p["confirmed_share"] == pytest.approx(0.4) and p["near_share"] == pytest.approx(0.6)
    assert p["confirmed_only"]["pnl"] == pytest.approx(7.92 + 14.83)
    assert r["books"]["team:late"]["tags"]["confirmed"] == 1
    tags = dict(sqlite3.connect(tmp_path / "fills.sqlite").execute("SELECT ticker, tag FROM fills WHERE book = 'paper'").fetchall())
    assert tags == {"A": "confirmed", "B": "near", "C": "worse", "D": "confirmed", "E": "quiet", "Z": "no tape"}
    assert "40% confirmed" in r["line"]
    assert json.loads((tmp_path / "fill_report.json").read_text())["look_seconds"] == 10


def test_ndx_picks_hourly_levels_without_knowing_the_outcome():
    from btc15bot import ndx
    con = sqlite3.connect(":memory:")
    con.executescript(ndx.SCHEMA)
    T = 1_796_000_000
    for h, settle in enumerate((20000.0, 20100.0, 19900.0)):
        e = f"KXNASDAQ100U-H{h}"
        for k in (19800, 19900, 20000, 20100, 20200, 21000):
            # volume is high only where the index ended up: the old filter picked by outcome
            con.execute("INSERT INTO markets VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (f"{e}-T{k}", "KXNASDAQ100U", e, T + 3600 * h - 7200, T + 3600 * h, "greater_or_equal", float(k), None,
                         "yes" if settle >= k else "no", settle, 500.0 if abs(k - settle) < 60 else 0.0, "live"))
    assert ndx.reference_levels(con) == {"KXNASDAQ100U-H1": 20000.0, "KXNASDAQ100U-H2": 20100.0}
    band = ndx.in_band(con)                                     # within 0.6% of the previous hour's settlement
    assert band == {f"KXNASDAQ100U-H1-T{k}" for k in (19900, 20000, 20100)} | {f"KXNASDAQ100U-H2-T{k}" for k in (20000, 20100, 20200)}


def test_today_page_counts_every_book(tmp_path, monkeypatch):
    from datetime import datetime
    from btc15bot import today
    main, team, tape = tmp_path / "btc15.sqlite", tmp_path / "team.sqlite", tmp_path / "tsec.sqlite"
    monkeypatch.setattr(today, "MAIN", main)
    monkeypatch.setattr(today, "TEAM", team)
    monkeypatch.setattr(today, "TAPE", tape)
    day, lo, hi = today.day_bounds("2026-12-08")
    T = lo + 10 * 3600                                      # 10 AM New York
    c = sqlite3.connect(main)
    for t in ("paper_trades", "forward_trades"):
        c.execute(f"CREATE TABLE {t} (id INTEGER PRIMARY KEY, ts REAL, ticker TEXT, side TEXT, price REAL, contracts INTEGER, fee REAL, pnl REAL)")
    c.execute("CREATE TABLE results (ticker TEXT PRIMARY KEY, close_ts REAL, result TEXT, strike REAL)")
    c.executemany("INSERT INTO forward_trades VALUES (?,?,?,?,?,?,?,?)", [
        (1, T, "KXBTC15M-A", "yes", 0.55, 18, 0.18, 7.92), (2, T + 900, "KXETH15M-B", "no", 0.40, 25, 0.17, -10.17),
        (3, T + 1800, "KXSOL15M-C", "yes", 0.50, 20, 0.18, None), (4, lo - 60, "KXBTC15M-Y", "yes", 0.5, 20, 0.18, 9.82)])
    c.executemany("INSERT INTO results VALUES (?,?,?,?)", [("KXBTC15M-A", T + 600, "yes", 1), ("KXETH15M-B", T + 1500, "yes", 1)])
    c.commit()
    c = sqlite3.connect(team)
    c.execute("CREATE TABLE team_bets (id INTEGER PRIMARY KEY, book TEXT, ts REAL, ticker TEXT, coin TEXT, minute INTEGER, side TEXT, "
              "price REAL, n INTEGER, fee REAL, p REAL, edge REAL, y REAL, pnl REAL)")
    c.execute("INSERT INTO team_bets (book, ts, ticker, side, price, n, fee, pnl) VALUES ('late', ?, 'KXBTC15M-A', 'yes', 0.55, 18, 0.18, 7.92)", (T,))
    c.commit()
    c = sqlite3.connect(tape)
    c.execute("CREATE TABLE tsec (ticker TEXT, ts INTEGER, buy_min REAL, buy_max REAL, buy_vol REAL, sell_min REAL, sell_max REAL, "
              "sell_vol REAL, PRIMARY KEY (ticker, ts))")
    c.execute("INSERT INTO tsec VALUES ('KXBTC15M-A', ?, NULL, 0.55, 3, NULL, NULL, 0)", (int(T) + 2,))
    c.commit()
    r = today.report("2026-12-08")
    B = {b["key"]: b for b in r["books"]}
    assert list(B) == ["forward", "late"]                    # yesterday's bet is not counted; books in fixed order
    f = B["forward"]
    assert (f["bets"], f["open"], f["settled"], f["wins"]) == (3, 1, 2, 1)
    assert f["pnl"] == pytest.approx(7.92 - 10.17) and f["real"] == 1 and f["real_pnl"] == pytest.approx(7.92)
    assert r["curves"]["forward"] == [[T + 600, 7.92], [T + 1500, -2.25]]       # steps when each window settles
    assert r["by_coin"]["forward"] == {"BTC": 7.92, "ETH": -10.17}
    assert [o["ticker"] for o in r["open"]] == ["KXSOL15M-C"]
    assert today.report("2026-12-08", "BTC")["books"][0]["bets"] == 1          # one coin only
    rows = today.to_csv(r).splitlines()
    assert rows[0].startswith("book,time_et") and len(rows) == 1 + 4 and "Forward test,2026-12-08 10:00:00,BTC" in rows[1]

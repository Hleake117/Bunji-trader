"""Tests for the team desk (answers, grading, paper books), team learning and uptime tracking."""
import json
import sqlite3
import time

import numpy as np
import pytest

from btc15bot import alwayson, desk, team_learn
from btc15bot.team import TeamStore


def _engine():
    from btc15bot.config import Config
    from btc15bot.engine import Engine
    cfg = Config()
    cfg.db_path = ":memory:"
    cfg.coins = ["BTC"]
    cfg.news_stand_aside = False
    e = Engine(cfg)
    e.watchdog.blocks = lambda coin: None
    return e


def test_every_bot_answers_and_books_settle():
    e = _engine()
    now = 1_796_000_400.0 + 180                      # minute 3 of a window
    w = {"ticker": "KXBTC15M-T", "coin": "BTC", "open": now - 180, "close": now + 720}
    f = {"mid": 0.50, "bid": 0.49, "ask": 0.51, "sig": 0.4}
    e.desk.on_minute(w, f, 0.62, now, 3)
    con = e.team_store.con
    bots = {r[0]: r[1] for r in con.execute("SELECT bot, p_up FROM answers WHERE ticker = 'KXBTC15M-T'")}
    assert set(bots) == {"market", "bunji", "futures", "regime", "news", "team", "online"}
    assert bots["market"] == 0.50 and bots["bunji"] == 0.62 and bots["team"] == 0.62 and bots["futures"] is None
    assert bots["online"] == pytest.approx(0.50)             # the online learner starts at Kalshi's price
    books = {r[0]: r[1] for r in con.execute("SELECT book, side FROM team_bets")}
    assert books == {"bunji": "yes", "team": "yes"}          # no futures model and no regime trust yet
    e.desk.on_minute(w, f, 0.62, now + 60, 4)                 # one bet per window per book
    assert con.execute("SELECT COUNT(*) FROM team_bets").fetchone()[0] == 2
    e.con.execute("INSERT INTO results VALUES (?,?,?,?)", ("KXBTC15M-T", w["close"], "yes", 100.0))
    assert e.desk.grade(w["close"] + 120) == 1
    assert {r[0] for r in con.execute("SELECT y FROM answers")} == {1.0}
    assert e.desk.online.updates == 1 and e.desk.online.learned == ["KXBTC15M-T"]   # learned from the real result
    assert e.desk.online.w["bunji"] > 0                       # Bunji leaned Up and it settled Up
    assert e.desk.learn_online() == 0                          # never learns the same window twice
    pnl = [r[0] for r in con.execute("SELECT pnl FROM team_bets")]
    from btc15bot.strategy import kalshi_fee
    assert all(x == pytest.approx(19 * (1 - 0.51) - kalshi_fee(19, 0.51), abs=0.01) for x in pnl)


def _answers_db(path, n_windows, rng):
    con = sqlite3.connect(path)
    con.executescript(desk.SCHEMA)
    for w in range(n_windows):
        tk, t0 = f"W{w}", 1_796_000_000 + 900 * w
        q = rng.beta(2, 2)
        lead = rng.normal(0, 10)
        y = float(rng.random() < 1 / (1 + np.exp(-(np.log(q / (1 - q)) + 0.12 * lead))))
        for m in (3, 5, 8):
            mid = float(np.clip(q + rng.normal(0, 0.03), 0.05, 0.95))
            pb = float(np.clip(mid + rng.normal(0, 0.05), 0.03, 0.97))      # Bunji: noise only
            rows = [("market", mid, None, None, None, None), ("bunji", pb, None, None, None, None),
                    ("futures", None, None, lead, None, "cf"), ("regime", None, 0.5, 0.5, None, "normal"),
                    ("news", None, 0.0, None, None, "")]
            con.executemany("INSERT INTO answers VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                            [(tk, m, b, t0 + 60 * m, "BTC", pu, s1, s2, s3, fl, mid, y) for b, pu, s1, s2, s3, fl in rows])
    con.commit()
    con.close()


def _index_db(path, n_windows):
    """index_live with the hour before each window rising, falling or flat in turn (for the direction check)."""
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE index_live (coin TEXT, ts REAL, value REAL, avg60 REAL, PRIMARY KEY (coin, ts))")
    a = {}
    for w in range(-4, n_windows):
        t0 = 1_796_000_000 + 900 * w
        d = (0.01, -0.01, 0.0)[w % 3] if w >= 0 else 0.0
        a[t0] = a.get(t0 - 3600, 0.0) + d
        con.execute("INSERT INTO index_live VALUES ('BTC', ?, ?, NULL)", (t0, 100 * np.exp(a[t0])))
    con.commit()
    con.close()


def test_team_learning_finds_the_useful_bot(tmp_path):
    rng = np.random.default_rng(3)
    db = str(tmp_path / "team.sqlite")
    _answers_db(db, 1400, rng)
    _index_db(str(tmp_path / "main.sqlite"), 1400)
    rep = team_learn.run(db, str(tmp_path / "team.json"), str(tmp_path / "learn.json"),
                         main_db=str(tmp_path / "main.sqlite"), record=False)
    assert rep["by_direction"]["groups_won"] >= 2
    assert rep["bots"]["futures"]["verdict"] == "earning its seat"
    assert rep["futures"]["deployed"] and rep["team"]["deployed"]
    assert rep["check"]["full"] < rep["check"]["kalshi_price"]
    m = json.loads((tmp_path / "team.json").read_text())
    assert m["futures"]["features"] == ["lm", "lead"]


def test_team_learning_waits_for_data(tmp_path):
    db = str(tmp_path / "team.sqlite")
    _answers_db(db, 30, np.random.default_rng(4))
    rep = team_learn.run(db, str(tmp_path / "team.json"), str(tmp_path / "learn.json"), record=False)
    assert rep["status"].startswith("collecting") and not rep["team"]["deployed"]


def test_uptime_records_sleep_and_restarts():
    store = TeamStore(":memory:")
    up = alwayson.Uptime(store)
    t = time.time()
    up.beat(t + 30)
    up.beat(t + 30 + 600)                                    # 10 minutes frozen: the Mac slept
    s = up.summary(t + 700)
    assert len(s["gaps"]) == 1 and s["gaps"][0]["why"] == "Mac asleep or paused"
    assert 0.1 < s["day"] < 0.2

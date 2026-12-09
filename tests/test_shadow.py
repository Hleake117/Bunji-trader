"""Tests for the Dec 7 additions: the volatility-fix bot, the capped shadow book and the quote-lag study."""
import json
import math
import sqlite3

import numpy as np
import pytest

from btc15bot import lagstudy, volfix
from btc15bot.features import eff_var, norm_cdf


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


def _vol_db(true_scale, n_windows, rng):
    con = sqlite3.connect(":memory:")
    con.executescript("""CREATE TABLE results (ticker TEXT PRIMARY KEY, close_ts REAL, result TEXT, strike REAL);
        CREATE TABLE snaps (ticker TEXT, minute INTEGER, ts REAL, S REAL, K REAL, sig REAL, p_model REAL, bid REAL, ask REAL,
                            PRIMARY KEY (ticker, minute));
        CREATE TABLE index_live (coin TEXT, ts REAL, value REAL, avg60 REAL, PRIMARY KEY (coin, ts));""")
    sig = 1e-4
    for w in range(n_windows):
        t0 = 1_796_000_000 + 900 * w
        close, tk = t0 + 900, f"KXBTC15M-W{w}"
        settle = 100.0 * math.exp(true_scale * math.sqrt(eff_var(sig, 780)) * rng.standard_normal())
        for m in volfix.MINUTES:
            ts = t0 + 60 * m
            # spot at minute m: the settlement less a fresh draw of the move still to come, true_scale times sigma's size
            Sm = settle / math.exp(true_scale * math.sqrt(eff_var(sig, close - ts)) * rng.standard_normal())
            con.execute("INSERT INTO snaps VALUES (?,?,?,?,?,?,?,?,?)", (tk, m, ts, Sm, 100.0, sig, 0.5, 0.49, 0.51))
        con.execute("INSERT INTO results VALUES (?,?,?,?)", (tk, close, "yes" if settle >= 100 else "no", 100.0))
        con.execute("INSERT INTO index_live VALUES ('BTC', ?, ?, ?)", (close, settle, settle))
    con.commit()
    return con


def test_volfix_measures_how_much_bigger_moves_were():
    rng = np.random.default_rng(3)
    con = _vol_db(1.3, 300, rng)
    m = volfix.measure(con, "BTC", 1_796_000_000 + 900 * 400)
    assert m["windows"] == 300 and m["points"] == 1200
    assert m["ratio"] == pytest.approx(1.3, abs=0.06)
    w = 300 / (300 + volfix.PRIOR)
    assert m["scale"] == pytest.approx(1 + (m["ratio"] - 1) * w, abs=1e-3)
    few = volfix.measure(con, "BTC", 1_796_000_000 + 900 * 400, max_windows=volfix.MIN_WINDOWS - 1)
    assert few["scale"] == 1.0                                   # too few windows: no correction


def test_volfix_answers_and_capped_book():
    e = _engine()
    e.desk.volfix.state = {"coins": {"BTC": {"scale": 1.25}}}
    now = 1_796_000_400.0 + 180
    w = {"ticker": "KXBTC15M-T", "coin": "BTC", "open": now - 180, "close": now + 720}
    z = 0.6
    f = {"mid": 0.50, "bid": 0.49, "ask": 0.51, "sig": 1e-4, "z": z, "p_base": norm_cdf(z)}
    e.desk.on_minute(w, f, 0.58, now, 3)
    con = e.team_store.con
    row = con.execute("SELECT p_up, sig1, sig2, sig3 FROM answers WHERE bot = 'volfix'").fetchone()
    assert row[0] == pytest.approx(norm_cdf(z / 1.25)) and row[1] == pytest.approx(norm_cdf(z)) and row[2] == 1.25 and row[3] == 1.0
    books = {r[0] for r in con.execute("SELECT book FROM team_bets")}
    assert {"bunji", "capped", "team"} <= books                  # 58% vs 51c: 7 points, under the cap
    # a second window where Bunji is 11 points away from the price: the capped book stays out
    w2 = dict(w, ticker="KXBTC15M-U")
    e.desk.on_minute(w2, f, 0.62, now, 3)
    b2 = {r[0] for r in con.execute("SELECT book FROM team_bets WHERE ticker = 'KXBTC15M-U'")}
    assert "bunji" in b2 and "capped" not in b2


def _quote_db(delay, n_windows=6, seed=1):
    rng = np.random.default_rng(seed)
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE quotes (ts REAL, ticker TEXT, open_ts REAL, close_ts REAL, strike REAL, yes_bid REAL, "
                "yes_ask REAL, no_bid REAL, no_ask REAL, spot REAL, sigma REAL, p_up REAL, PRIMARY KEY (ts, ticker))")
    import time as _t
    base = int(_t.time()) - 86400
    sig = 1.5e-4
    for w in range(n_windows):
        t0 = base + 900 * w
        close = t0 + 900
        ts = np.arange(t0, close, dtype=float)
        S = 100 * np.exp(np.cumsum(rng.normal(0, sig, len(ts))))
        F = lagstudy.fair(S, np.full(len(ts), 100.0), close - ts, np.full(len(ts), sig))
        M = np.concatenate([np.full(delay, F[0]), F[:len(F) - delay]]) if delay else F.copy()
        M = np.clip(M, 0.02, 0.98)
        tk = f"KXBTC15M-W{w}"
        con.executemany("INSERT INTO quotes VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        [(float(t), tk, t0, close, 100.0, float(m) - 0.01, float(m) + 0.01, None, None, float(s), sig, None)
                         for t, m, s in zip(ts, M, S)])
    con.commit()
    return con, base


def test_lag_study_sees_a_three_second_lag():
    con, base = _quote_db(3)
    r = lagstudy.study(con, "BTC", base - 10)
    assert r["samples"] > 2000
    assert r["t50"] == 3 and r["by_1s"] < 0.2
    assert "worth a closer look" in r["verdict"]


def test_lag_study_closes_the_idea_when_kalshi_keeps_up():
    con, base = _quote_db(0)
    r = lagstudy.study(con, "BTC", base - 10)
    assert r["same_second"] > 0.8 and r["by_1s"] > 0.8 and r["before"] < 0.1
    assert "Idea closed" in r["verdict"]


def test_late_book_uses_anchored_probability_in_minutes_10_to_14():
    from btc15bot import desk
    e = _engine()
    e.desk.anchor = {"BTC": {"a": 0.0, "b": 1.0, "w": 0.5}}
    now = 1_796_000_400.0
    w = {"ticker": "KXBTC15M-L", "coin": "BTC", "open": now - 600, "close": now + 300}
    f = {"mid": 0.50, "bid": 0.49, "ask": 0.51, "sig": 1e-4}
    pa = e.desk.anchored("BTC", 0.50, 0.70)
    assert pa == pytest.approx(desk.sigmoid(0.5 * desk.logit(0.70)))       # about 0.60: half of Bunji's gap kept
    e.desk.on_minute(w, f, 0.70, now - 300, 5)                             # minute 5: too early for the late book
    con = e.team_store.con
    assert con.execute("SELECT COUNT(*) FROM team_bets WHERE book = 'late'").fetchone()[0] == 0
    e.desk.on_minute(w, f, 0.70, now, 10)                                  # minute 10: bets on the shrunk probability
    row = con.execute("SELECT side, price, p FROM team_bets WHERE book = 'late'").fetchone()
    assert row[0] == "yes" and row[1] == 0.51 and row[2] == pytest.approx(pa)
    assert con.execute("SELECT p_up FROM answers WHERE bot = 'anchored' AND minute = 10").fetchone()[0] == pytest.approx(pa)


def test_chart_volatility_features_match_the_history_test_bench():
    """The live bot must compute exactly what was tested on history: completed one-minute bars only, no look-ahead."""
    import math
    from btc15bot import chartvol
    rng = np.random.default_rng(5)
    ls = np.cumsum(rng.normal(0, 2e-4, 7200)) + math.log(100.0)
    px = np.exp(ls)
    i = 7200 - 1                                     # "now" sits on a minute boundary of the bar grid below
    sig = 2e-4
    x = chartvol.features(px[i - 3600:i + 1], sig, 600.0, False, 1.0)
    # history-style reference (chart_features.py): cumulative sums, bars on the grid, bars j-w .. j-1 for the ranges
    lp = ls[i - 3600:i + 1]
    r1 = np.diff(lp[-301:]); assert x["l_rv1_5"] == pytest.approx(math.log(math.sqrt(np.mean(r1 ** 2)) / sig))
    B = lp[:3600].reshape(60, 60)
    pk = (B.max(1) - B.min(1)) ** 2 / (4 * math.log(2))
    assert x["l_pk15"] == pytest.approx(math.log(math.sqrt(np.mean(pk[-15:]) / 60) / sig))
    assert x["l_pk60"] == pytest.approx(math.log(math.sqrt(np.mean(pk) / 60) / sig))
    assert -1 <= x["jumpshare"] <= 1 and 0 <= x["jump15"] <= 10 and x["tf"] == pytest.approx(600 / 900)
    # nothing after "now" is used: changing the future can't change the answer
    px2 = px.copy(); px2[i + 1:] *= 1.05
    assert chartvol.features(px2[i - 3600:i + 1], sig, 600.0, False, 1.0) == x


def test_chart_volatility_bot_answers_and_never_bets():
    from btc15bot import chartvol
    e = _engine()
    e.desk.chartvol.par = {"BTC": {"beta": [0.2] + [0.0] * 10, "season": [1.0] * 168}}
    e.desk.chartvol.names = ["l_rv1_5", "l_rv10_60", "l_pk15", "l_pk60", "l_gk60", "jumpshare", "jump15", "ev_ahead", "season", "tf"]
    rng = np.random.default_rng(1)
    px = 100 * np.exp(np.cumsum(rng.normal(0, 1e-4, 3601)))
    now = 1_796_000_400.0 + 180
    w = {"ticker": "KXBTC15M-CV", "coin": "BTC", "open": now - 180, "close": now + 720}
    f = {"z": 0.6, "p_base": 0.7257, "sig": 1e-4, "tau": 720.0}
    p, m, plain, ev = e.desk.chartvol.answer("BTC", w, f, now, px)
    assert m == pytest.approx(math.exp(0.1)) and p == pytest.approx(norm_cdf(0.6 / math.exp(0.1))) and plain == 0.7257


def test_feed_recorder_writes_then_stops(tmp_path):
    import sqlite3, time as _t
    from btc15bot.feedrec import FeedRecorder
    from btc15bot.kws import KalshiStream
    rec = FeedRecorder(tmp_path / "f.sqlite", hours=1)
    ks = KalshiStream.__new__(KalshiStream)
    ks.idx, ks.recorder, ks.last_msg = {}, rec, None
    ks._on({"type": "cfbenchmarks_value_5hz", "msg": {"index_id": "BRTI", "data": json.dumps({"value": 100.5, "time": 1.0})}})
    rec.flush()
    rows = sqlite3.connect(tmp_path / "f.sqlite").execute("SELECT kind, index_id, value FROM feed").fetchall()
    assert rows == [("5hz", "BRTI", 100.5)]
    rec.until = _t.time() - 1
    rec("1hz", "BRTI", 2.0, 101.0)
    assert rec.on is False

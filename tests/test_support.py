"""Tests for the support bots: auditor, loss investigator, news bot's history test (no network, no real data)."""
import math
import sqlite3

import numpy as np
import pytest

from btc15bot import auditor, db as dbm, event_test, learner, losses, newsfeed


def _rows(n_windows, rng, informative=True):
    rows, p = [], []
    for w in range(n_windows):
        close = 10_000 + 900 * w
        q = float(np.clip(rng.beta(2, 2), 0.05, 0.95))
        y = float(rng.random() < q)
        for m in range(1, 15):
            mid = float(np.clip(q + rng.normal(0, 0.12), 0.06, 0.94))
            bid, ask = round(mid - 0.01, 2), round(mid + 0.01, 2)
            rows.append({"tk": f"W{w}", "m": m, "bid": bid, "ask": ask, "mid": (bid + ask) / 2, "y": y, "tau": 900 - 60 * m,
                         "close": close, "absz": 1.0, "vol_ratio": 1.0, "mom60": 0.0})
            p.append(q if informative else float(np.clip(mid + rng.normal(0, 0.12), 0.02, 0.98)))
    return rows, np.array(p)


def test_fastbook_matches_learner_book():
    rng = np.random.default_rng(1)
    rows, p = _rows(300, rng)
    slow, fast = learner.Book(rows, p), auditor.FastBook(rows)
    ch = fast.choose(p)
    for e, (lo, hi), band in [(0.02, (1, 14), (0.1, 0.9)), (0.06, (5, 10), (0.2, 0.85)), (0.1, (2, 8), (0.3, 0.75))]:
        a, b = slow.select(e, lo, hi, band), fast.select(ch, e, lo, hi, band)
        assert list(a) == list(b)
        assert slow.stats(a)["pnl"] == pytest.approx(auditor.FastBook.stats(ch, b)["pnl"], abs=0.01)


def _split(rows, p):
    closes = sorted({r["close"] for r in rows})
    c1, c2 = closes[int(len(closes) * 0.6)], closes[int(len(closes) * 0.8)]
    sets = []
    for lo, hi in ((-1, c1), (c1, c2), (c2, 1e18)):
        i = [k for k, r in enumerate(rows) if lo <= r["close"] < hi]
        sets.append(([rows[k] for k in i], p[i]))
    return sets


def test_shuffle_test_tells_real_information_from_noise():
    rng = np.random.default_rng(2)
    (tr, ptr), (va, pva), (te, pte) = _split(*_rows(1500, rng, informative=True))
    real = auditor.shuffle_test(tr, va, te, ptr, pva, pte, n=30)
    assert real["p_value"] <= 0.05
    (tr, ptr), (va, pva), (te, pte) = _split(*_rows(1500, rng, informative=False))
    noise = auditor.shuffle_test(tr, va, te, ptr, pva, pte, n=30)
    assert noise["p_value"] > 0.1


def test_auditor_view():
    looks = {"runs": 3, "flips_last_10": 0}
    assert auditor.view({"p_value": 0.4}, {}, {}, [], looks)[0] == "not_shown"
    assert auditor.view({"p_value": 0.02}, {"bets": 40, "t": 0.5}, {}, [], looks)[0] == "unclear"
    good = {"pbo": {"pbo": 0.01}, "dsr": {"dsr": 0.99}}
    assert auditor.view({"p_value": 0.02}, {"bets": 300, "t": 2.4, "z_vs_backtest": 0.3}, {}, [], looks)[0] == "unclear"
    assert auditor.view({"p_value": 0.02}, {"bets": 300, "t": 2.4, "z_vs_backtest": 0.3}, {}, [], looks, good)[0] == "holding"
    assert auditor.view({"p_value": 0.02}, {}, {}, [], looks, {"pbo": {"pbo": 0.7}})[0] == "not_shown"
    assert auditor.view({"p_value": 0.02}, {"bets": 300, "t": 2.4, "z_vs_backtest": -2.5}, {}, [], looks)[0] == "not_shown"
    assert auditor.view({"p_value": 0.02}, {}, {"price_mismatch": 1}, [], looks)[0] == "check_data"


def _loss_db(path):
    from btc15bot.engine import EXTRA_SCHEMA, MAKER_COLS, TRADE_COLS
    con = dbm.connect(str(path))
    con.executescript(EXTRA_SCHEMA)
    for col, typ in TRADE_COLS.items():
        con.execute(f"ALTER TABLE paper_trades ADD COLUMN {col} {typ}")
    for col, typ in MAKER_COLS.items():
        con.execute(f"ALTER TABLE maker_orders ADD COLUMN {col} {typ}")
    return con


def test_loss_investigator_sorts_causes(tmp_path):
    con = _loss_db(tmp_path / "b.sqlite")
    o = 1_796_000_400                                       # a quiet Thursday afternoon, no scheduled release
    def quotes(tk, o, spot_end, mids):
        for s in range(o, o + 900):
            mid = mids(s - o)
            con.execute("INSERT INTO quotes VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (s, tk, o, o + 900, 100.0, mid - 0.01, mid + 0.01, 1 - mid - 0.01, 1 - mid + 0.01,
                         100.5 if s < o + 860 else spot_end, 0.5, mid))
    # 1) paper bet UP, index above target 90 s before close, then lost: lost in the final minute
    quotes("A", o, 99.0, lambda k: 0.6)
    con.execute("INSERT INTO paper_trades (ts,ticker,side,price,contracts,fee,p_model,edge,secs_in,result,pnl,mode) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (o + 300, "A", "yes", 0.6, 16, 0.1, 0.66, 0.05, 300, "no", -9.7, "paper"))
    # 2) resting UP bid filled at minute 3, Kalshi's price falls 10c within a minute: bad fill
    o2 = o + 900
    quotes("B", o2, 99.0, lambda k: 0.55 if k < 180 else 0.45)
    con.execute("INSERT INTO maker_orders (ts,ticker,side,price,contracts,prob,edge,minute,status,fill_ts,close_ts,result,pnl) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", (o2 + 60, "B", "yes", 0.5, 20, 0.56, 0.06, 1, "filled", o2 + 175, o2 + 900, "no", -10.0))
    # 3) forward-test bet at minute 5 with no prices recorded before it: data problem
    con.execute("INSERT INTO results VALUES (?,?,?,?)", ("C", o + 2700, "yes", 100.0))
    con.execute("INSERT INTO forward_trades (ts,ticker,side,price,contracts,fee,p_model,edge,minute,result,pnl) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)", (o + 2000, "C", "no", 0.4, 25, 0.17, 0.47, 0.05, 2, "yes", -10.17))
    # 4) a win, which is not investigated
    con.execute("INSERT INTO paper_trades (ts,ticker,side,price,contracts,fee,p_model,edge,secs_in,result,pnl,mode) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (o2 + 300, "B", "no", 0.4, 25, 0.17, 0.5, 0.05, 300, "no", 14.8, "paper"))
    con.commit()
    rep = losses.run(db=str(tmp_path / "b.sqlite"), team_db=str(tmp_path / "none.sqlite"), out=tmp_path / "r.json")
    got = {b["ticker"]: b["cause"] for b in rep["latest"]}
    assert got == {"A": "late_flip", "B": "bad_fill", "C": "data"}
    assert rep["books"]["paper"]["bets"] == 2 and rep["books"]["paper"]["losses"] == 1
    assert (tmp_path / "r.json").exists()


def test_event_vol_test_finds_wilder_windows():
    events = [(newsfeed._at("2026-11-10", 8, 30), "CPI", "data")]
    vols = {}
    for d in range(1, 29):                                   # Nov 1-28: same slots every day
        for hh, mm in ((8, 15), (8, 30), (9, 0)):
            o = int(newsfeed._at(f"2026-11-{d:02d}", hh, mm))
            vols[f"{d}-{hh}{mm}"] = (o, o + 900, 0.004 if (d == 10 and (hh, mm) != (9, 0)) else 0.001)
    v = event_test.vol_test(vols, events)
    assert v["windows"] == 2 and v["typical_ratio"] == pytest.approx(4.0)


def test_auditor_can_hold_real_money_back(tmp_path):
    import json
    from btc15bot.config import Config
    from btc15bot.engine import Engine
    cfg = Config()
    cfg.db_path = str(tmp_path / "b.sqlite")
    cfg.coins = ["BTC"]
    e = Engine(cfg)
    e.coins["BTC"].predictor.spec = {"verdict": "Promising, not proven"}
    w = {"ticker": "KXBTC15M-T", "coin": "BTC"}
    assert not e._live_ok(dict(w))                       # the decision gate hasn't been checked yet
    (tmp_path / "gate.json").write_text(json.dumps({"coins": {"BTC": {"verdict": "pass", "why": ""}}}))
    assert e._live_ok(w)
    (tmp_path / "audit_BTC.json").write_text(json.dumps({"status": "not_shown", "line": "no edge shown"}))
    assert not e._live_ok(dict(w))


def test_news_bot_stands_aside_near_releases():
    from btc15bot.config import Config
    from btc15bot.engine import Engine
    cfg = Config()
    cfg.db_path = ":memory:"
    cfg.coins = ["BTC"]
    assert cfg.maker_enabled is False and cfg.live_strategy == "taker" and cfg.news_stand_aside is True
    e = Engine(cfg)
    cpi = newsfeed._at("2026-12-10", 8, 30)
    assert e._news_aside({"open": cpi, "close": cpi + 900}) == "CPI at 8:30 AM"
    assert e._news_aside({"open": cpi + 3600, "close": cpi + 4500}) is None
    cfg.news_stand_aside = False
    assert e._news_aside({"open": cpi, "close": cpi + 900}) is None


def test_edge_stats_and_break_even():
    from btc15bot.edge import edge_stats
    bets = [{"price": 0.8, "contracts": 12, "fee": 0.14, "pnl": 12 * 0.2 - 0.14, "ticker": f"KXBTC15M-W{i}"} for i in range(8)]
    bets += [{"price": 0.8, "contracts": 12, "fee": 0.14, "pnl": -12 * 0.8 - 0.14, "ticker": f"KXBTC15M-W{i}"} for i in range(8, 10)]
    e = edge_stats(bets)
    assert e["win_rate"] == 0.8 and e["needed"] == pytest.approx(0.8 + 0.14 / 12, abs=1e-4)
    assert e["edge_c"] < 0                              # 80% wins at 80c plus fees loses money
    assert e["edge_lo"] < e["edge_c"] < e["edge_hi"]


def test_settings_stamp_changes_with_settings():
    from btc15bot.config import Config
    from btc15bot.engine import Engine
    cfg = Config()
    cfg.db_path = ":memory:"
    cfg.coins = ["BTC"]
    e = Engine(cfg)
    s1 = e.stamps.stamp
    assert len(s1) == 8
    cfg.min_edge = 0.07
    s2 = e.stamps.check()
    assert s2 != s1 and e.team_store.con.execute("SELECT COUNT(*) FROM stamps").fetchone()[0] == 2



def test_decision_gate_verdicts():
    from btc15bot import gate
    es = {"bets": 300, "edge_lo": 0.4, "edge_hi": 6.0, "edge_c": 3.2}
    assert gate.verdict(es, {"t": 3.4}, "unclear")[0] == "pass"
    assert gate.verdict(es, {"t": 2.0}, "unclear")[0] == "inconclusive"
    assert gate.verdict(es, {"t": 3.4}, "not_shown")[0] == "inconclusive"
    assert gate.verdict({"bets": 300, "edge_lo": -3.0, "edge_hi": 0.8}, {"t": 0.1}, None)[0] == "fail"
    assert gate.verdict({"bets": 10}, {}, None)[0] == "collecting"


def test_risk_manager_caps_same_direction_bets():
    from btc15bot.config import Config
    from btc15bot.engine import Engine
    cfg = Config()
    cfg.db_path = ":memory:"
    e = Engine(cfg)
    close = 1_796_400_900
    for i, c in enumerate(("BTC", "ETH", "SOL")):
        e.windows[f"K{c}-{close}"] = {"ticker": f"K{c}-{close}", "close": close, "entries": [{"side": "no"}] if i < 2 else []}
    w = e.windows[f"KSOL-{close}"]
    assert "already 2 Down bets" in e._risk_blocks(w, "no")
    assert e._risk_blocks(w, "yes") is None
    cfg.max_same_direction_per_window = 0
    assert e._risk_blocks(w, "no") is None


def test_overfitting_checks():
    from btc15bot import overfit
    rng = np.random.default_rng(5)
    noise = rng.normal(0, 1, (480, 40))
    assert 0.2 < overfit.pbo(noise)["pbo"] < 0.8
    real = noise.copy()
    real[:, 3] += 0.5
    assert overfit.pbo(real)["pbo"] < 0.05
    assert overfit.dsr(rng.normal(0.0, 1, 400), 168, 0.05)["dsr"] < 0.5
    assert overfit.dsr(rng.normal(0.35, 1, 400), 168, 0.05)["dsr"] > 0.95


def test_backup_and_log_rotation(tmp_path, monkeypatch):
    import os
    from btc15bot import ops
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    (tmp_path / "models").mkdir()
    c = sqlite3.connect(str(tmp_path / "data" / "btc15.sqlite")); c.execute("CREATE TABLE x (a)"); c.execute("INSERT INTO x VALUES (1)"); c.commit(); c.close()
    c = sqlite3.connect(str(tmp_path / "data" / "team.sqlite"))
    c.execute("CREATE TABLE answers (a)"); c.execute("CREATE TABLE fut_ticks (a)"); c.execute("INSERT INTO answers VALUES (2)")
    c.execute("CREATE TABLE bets (id INTEGER PRIMARY KEY AUTOINCREMENT, a)"); c.execute("INSERT INTO bets (a) VALUES (1)"); c.commit(); c.close()
    (tmp_path / "config.json").write_text("{}")
    monkeypatch.setattr(ops, "BACKUPS", tmp_path / "Backups")
    r = ops.backup(1_796_400_000)
    slot = tmp_path / "Backups" / "Friday"
    assert (slot / "btc15.sqlite").exists() and (slot / "config.json").exists()
    t = sqlite3.connect(str(slot / "team.sqlite"))
    assert [x[0] for x in t.execute("SELECT name FROM sqlite_master")] == ["answers", "bets"]
    ops.backup(1_796_400_000)                                   # second run overwrites the same slot
    monkeypatch.setattr(ops, "LOG_MAX", 10)
    (tmp_path / "data" / "engine.log").write_text("x" * 50)
    assert ops.rotate_log() and os.path.getsize(tmp_path / "data" / "engine.log") == 0

"""Tests for the data keeper (archive.py) and the weekly replay (replay.py)."""
import gzip
import json
import sqlite3

import numpy as np
import pytest

from btc15bot import archive, replay


def test_old_rows_move_to_daily_files_and_nothing_is_lost(tmp_path):
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE quotes (ts REAL, ticker TEXT, yes_bid REAL, PRIMARY KEY (ts, ticker))")
    day1, day2, recent = 1_796_000_000, 1_796_000_000 + 86400, 1_796_000_000 + 30 * 86400
    rows = [(day1 + i, "A", 0.5) for i in range(5000)] + [(day2 + i, "B", 0.4) for i in range(3000)] + \
           [(recent + i, "C", 0.3) for i in range(10)]
    con.executemany("INSERT INTO quotes VALUES (?,?,?)", rows)
    moved = archive.archive_table(con, "quotes", "ts", recent - 86400, root=tmp_path)
    assert moved == 8000
    assert con.execute("SELECT COUNT(*) FROM quotes").fetchone()[0] == 10           # the recent rows stay live
    files = sorted(p.name for p in (tmp_path / "quotes").iterdir())
    assert len(files) == 2 and all(f.endswith(".csv.gz") for f in files)
    back = archive.read_archive("quotes", files[0][:10], root=tmp_path) + archive.read_archive("quotes", files[1][:10], root=tmp_path)
    assert len(back) == 8000 and {r["ticker"] for r in back} == {"A", "B"}
    assert archive.archive_table(con, "quotes", "ts", recent - 86400, root=tmp_path) == 0   # nothing left to move


def test_reread_drops_duplicates(tmp_path):
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE t (ts REAL, v REAL)")
    con.executemany("INSERT INTO t VALUES (?,?)", [(1_796_000_000 + i, i) for i in range(100)])
    archive.archive_table(con, "t", "ts", 1_796_000_100, root=tmp_path)
    con.executemany("INSERT INTO t VALUES (?,?)", [(1_796_000_000 + i, i) for i in range(100)])   # as if never deleted
    archive.archive_table(con, "t", "ts", 1_796_000_100, root=tmp_path)
    day = next((tmp_path / "t").iterdir()).name[:10]
    assert len(archive.read_archive("t", day, root=tmp_path)) == 100


def test_every_model_version_is_kept_once(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "models").mkdir()
    m = tmp_path / "models" / "BTC.json"
    m.write_text(json.dumps({"v": 1}))
    assert archive.snapshot_models(["models/*.json"], root=tmp_path / "arch") == 1
    assert archive.snapshot_models(["models/*.json"], root=tmp_path / "arch") == 0      # same content: not copied again
    m.write_text(json.dumps({"v": 2}))
    assert archive.snapshot_models(["models/*.json"], root=tmp_path / "arch") == 1
    assert len(list((tmp_path / "arch" / "models" / "BTC").iterdir())) == 2


def test_replay_simulates_one_look_per_minute_and_fits_the_shrink():
    rows = []
    for w in range(3):
        for m in range(1, 15):
            rows.append({"tk": f"KXBTC15M-W{w}", "coin": "BTC", "close": 1_796_000_000 + 900 * w, "m": m, "y": 1.0,
                         "bid": 0.49, "ask": 0.51, "p": 0.60 if m >= 10 else 0.50})
    rule = {"min_edge": 0.02, "minutes": (10, 14), "band": (0.10, 0.90), "stake": 10.0}
    bets = replay.simulate(rows, lambda r: r["p"], rule)
    assert len(bets) == 3 and all(b["side"] == "yes" and b["price"] == 0.51 and b["won"] for b in bets)
    rng = np.random.default_rng(0)
    syn = []
    for i in range(20000):
        lm, d = rng.normal(0, 1), rng.normal(0, 0.5)
        y = float(rng.random() < replay.sigm(lm + 0.5 * d))
        syn.append({"coin": "BTC", "m": 12, "lmid": lm, "d": d, "y": y})
    par = replay.fit_anchor(syn)
    assert par["BTC"]["w"] == pytest.approx(0.5, abs=0.08) and par["BTC"]["b"] == pytest.approx(1.0, abs=0.06)

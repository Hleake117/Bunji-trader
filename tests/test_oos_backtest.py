"""The 2011-2020 / 2021-2026 out-of-sample backtest: no look-ahead, frozen before testing, honest numbers.

Runs on synthetic minute prices (a random walk with gaps), so the expected answer is known: no feature can
predict a random walk, so the model must not beat the baseline out of sample by more than noise.
"""
from __future__ import annotations

import json
import sqlite3
import unittest
import zlib
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import numpy as np

from btc15bot import oos_backtest as ob


def make_db(path: Path, pairs=("btcusd", "ethusd"), start=(2017, 9, 1), end=(2021, 4, 1), seed=1,
            drift_after_split: float = 0.0) -> None:
    rng = np.random.default_rng(seed)
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE days (pair TEXT, day INTEGER, minutes_traded INTEGER, blob BLOB, PRIMARY KEY (pair, day))")
    d0 = int(datetime(*start, tzinfo=timezone.utc).timestamp())
    d1 = int(datetime(*end, tzinfo=timezone.utc).timestamp())
    for pair in pairs:
        logp = np.log(1000.0)
        for day in range(d0, d1, 86400):
            r = rng.normal(0, 0.0008, 1440)
            if day >= ob.SPLIT:
                r += drift_after_split
            lp = logp + np.cumsum(r)
            logp = lp[-1]
            c = np.exp(lp)
            hi, lo = c * (1 + np.abs(rng.normal(0, 3e-4, 1440))), c * (1 - np.abs(rng.normal(0, 3e-4, 1440)))
            v = rng.exponential(2.0, 1440)
            gap = rng.random(1440) < 0.05
            buf = np.column_stack([hi, lo, c, v]).astype(np.float32)
            buf[gap] = np.nan
            con.execute("INSERT INTO days VALUES (?,?,?,?)", (pair, day, int((~gap).sum()), zlib.compress(buf.tobytes())))
    con.commit()
    con.close()


class LookAheadTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = TemporaryDirectory()
        cls.db = Path(cls.tmp.name) / "longhist.sqlite"
        make_db(cls.db, pairs=("btcusd",), start=(2019, 1, 1), end=(2019, 2, 1))
        con = sqlite3.connect(cls.db)
        cls.s = ob.load_series(con, "btcusd")
        con.close()

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_features_ignore_everything_after_the_decision(self):
        res = ob.check_no_lookahead(self.s, n_checks=40)
        self.assertTrue(res["passed"], res)
        self.assertEqual(res["checked"], 40 * len(ob.DECISION_MINUTES))

    def test_the_check_catches_a_feature_that_peeks(self):
        real = ob.features

        def peeking(s, pre, opens, m):
            f = real(s, pre, opens, m)
            t = opens + m - 1
            f["z"] = f["z"] + (s.logc[np.minimum(t + 1, s.n - 1)] - s.logc[t])   # one minute into the future
            return f
        with mock.patch.object(ob, "features", peeking):
            res = ob.check_no_lookahead(self.s, n_checks=10)
        self.assertFalse(res["passed"])

    def test_labels_are_the_settlement_rule(self):
        opens = ob.window_opens(self.s, self.s.t0, self.s.t0 + self.s.n * 60)
        y = ob.labels(self.s, opens)
        k, e = self.s.typ[opens - 1], self.s.typ[opens + ob.WINDOW - 1]
        np.testing.assert_array_equal(y, (e >= k).astype(float))
        self.assertTrue(((self.s.t0 // 60 + opens) % 15 == 0).all())


class ExperimentTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "longhist.sqlite"

    def tearDown(self):
        self.tmp.cleanup()

    def test_random_walk_gives_no_out_of_sample_edge(self):
        make_db(self.db)
        rep = ob.run(self.db, self.dir / "oos.json", self.dir / "exp", kalshi_db=self.dir / "none")
        a = rep["test"]["all"]
        self.assertGreater(a["n"], 10_000)
        self.assertLess(abs(a["skill_vs_baseline_pct"]), 0.5, a)       # nothing to learn: no real skill
        self.assertTrue(all(v["passed"] for v in rep["lookahead"].values()))
        self.assertAlmostEqual(a["yes_rate"], 0.5, delta=0.02)

    def test_training_never_sees_2021(self):
        make_db(self.db)
        con = sqlite3.connect(self.db)
        train, _ = ob.train_rows(con)
        con.close()
        self.assertLess(train["open_ts"].max() + ob.WINDOW * 60, ob.SPLIT - ob.EMBARGO_S + 1)
        # and nothing fitted changes if 2021 is replaced by something wildly different
        make_db(self.dir / "other.sqlite", drift_after_split=0.0004)
        a = ob.run(self.db, self.dir / "a.json", self.dir / "ea")
        b = ob.run(self.dir / "other.sqlite", self.dir / "b.json", self.dir / "eb")
        self.assertEqual(a["model_hash"], b["model_hash"])
        self.assertNotEqual(a["test"]["all"]["yes_rate"], b["test"]["all"]["yes_rate"])

    def test_model_is_frozen_and_recorded_before_the_test(self):
        make_db(self.db)
        seen = {}

        def spy(con, pairs=ob.PAIRS):
            recs = list((self.dir / "exp").glob("oos_*.json"))
            seen["records"] = [json.loads(r.read_text()) for r in recs]
            raise RuntimeError("stop before testing")
        with mock.patch.object(ob, "test_rows", spy):
            with self.assertRaises(RuntimeError):
                ob.run(self.db, self.dir / "oos.json", self.dir / "exp")
        self.assertEqual(len(seen["records"]), 1)
        rec = seen["records"][0]
        self.assertIsNone(rec["test"])
        self.assertIn("w", rec["frozen_model"]["model"])

    def test_kalshi_check_uses_real_settlements_and_fair_quotes_give_no_bets(self):
        make_db(self.db, pairs=("btcusd",))
        con = sqlite3.connect(self.db)
        s = ob.load_series(con, "btcusd")
        con.close()
        kdb = self.dir / "k.sqlite"
        kc = sqlite3.connect(kdb)
        kc.executescript("CREATE TABLE markets (coin TEXT, ticker TEXT PRIMARY KEY, open_ts INTEGER, close_ts INTEGER,"
                         " strike REAL, result TEXT); CREATE TABLE quotes (ticker TEXT, ts INTEGER, bid REAL, ask REAL,"
                         " volume REAL, PRIMARY KEY (ticker, ts));")
        opens = ob.window_opens(s, ob.SPLIT + 30 * 86400, ob.SPLIT + 40 * 86400)
        y = ob.labels(s, opens)
        pre = ob.Prefix(s)
        for o, yy in zip(opens, y):
            ts = s.t0 + int(o) * 60
            tk = f"KXBTC15M-{ts}"
            kc.execute("INSERT INTO markets VALUES ('BTC',?,?,?,?,?)", (tk, ts, ts + 900, 0, "yes" if yy else "no"))
            for m in ob.KALSHI_MINUTES:
                # a market that knows exactly what the baseline knows, quoted 1c either side
                z = ob.features(s, pre, np.array([o]), m)["z"][0]
                fair = float(ob.norm_cdf(np.array([z]))[0])
                kc.execute("INSERT INTO quotes VALUES (?,?,?,?,1)", (tk, ts + 60 * m, max(fair - 0.01, 0.01), min(fair + 0.01, 0.99)))
        kc.commit()
        kc.close()
        rep = ob.run(self.db, self.dir / "oos.json", self.dir / "exp", kalshi_db=kdb)
        k = rep["test"]["kalshi"]
        self.assertGreater(k["forecasts"]["n"], 1000)
        # a random walk priced fairly by the market: the model cannot beat it, and after fees bets lose
        self.assertGreaterEqual(k["forecasts"]["logloss_model"], k["forecasts"]["logloss_kalshi_mid"] - 0.005)
        self.assertLess(k.get("bets", {}).get("n", 0), 0.05 * k["forecasts"]["n"])

    def test_a_planted_signal_in_training_years_is_found_and_tested_fairly(self):
        # momentum that exists in every year: the model should find it and keep it out of sample
        rng = np.random.default_rng(3)
        con = sqlite3.connect(self.db)
        con.execute("CREATE TABLE days (pair TEXT, day INTEGER, minutes_traded INTEGER, blob BLOB, PRIMARY KEY (pair, day))")
        d0 = int(datetime(2017, 9, 1, tzinfo=timezone.utc).timestamp())
        d1 = int(datetime(2021, 4, 1, tzinfo=timezone.utc).timestamp())
        logp, prev = np.log(1000.0), 0.0
        for day in range(d0, d1, 86400):
            r = np.empty(1440)
            for i in range(1440):
                prev = 0.35 * prev + rng.normal(0, 0.0008)
                r[i] = prev
            lp = logp + np.cumsum(r)
            logp = lp[-1]
            c = np.exp(lp)
            buf = np.column_stack([c * 1.0001, c * 0.9999, c, np.ones(1440)]).astype(np.float32)
            con.execute("INSERT INTO days VALUES (?,?,?,?)", ("btcusd", day, 1440, zlib.compress(buf.tobytes())))
        con.commit()
        con.close()
        rep = ob.run(self.db, self.dir / "oos.json", self.dir / "exp")
        self.assertGreater(rep["test"]["all"]["skill_vs_baseline_pct"], 0.5)
        self.assertNotEqual(rep["selection"]["features"], "z")


if __name__ == "__main__":
    unittest.main()

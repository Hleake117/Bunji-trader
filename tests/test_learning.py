"""Tests for the learner and the resting-order simulation (no network)."""
import math
import numpy as np
import pytest

from btc15bot import learner, maker
from btc15bot.features import FEATURE_NAMES


def test_logistic_recovers_signal():
    rng = np.random.default_rng(0)
    X = rng.normal(size=(4000, len(FEATURE_NAMES)))
    true = np.zeros(len(FEATURE_NAMES)); true[0], true[1] = 1.5, -0.8
    y = (rng.random(4000) < 1 / (1 + np.exp(-(X @ true)))).astype(float)
    spec = learner.fit_logistic(X, y, lam=1.0)
    c = np.array(spec["coef"]) * 1  # standardized coefs ~ true * sd(=1)
    assert c[0] == pytest.approx(1.5, abs=0.2) and c[1] == pytest.approx(-0.8, abs=0.2)


def _row(tk, m, bid, ask, y, close=10_000, ts=None, **kw):
    r = {"tk": tk, "m": m, "bid": bid, "ask": ask, "mid": (bid + ask) / 2, "y": y, "tau": 900 - 60 * m, "close": close,
         "ts": ts if ts is not None else close - 900 + 60 * m, "absz": 1.0, "vol_ratio": 1.0, "mom60": 0.0}
    r.update(kw)
    return r


def test_book_takes_first_qualifying_minute_per_window():
    rows = [_row("A", 1, 0.40, 0.42, 1), _row("A", 2, 0.40, 0.42, 1), _row("B", 3, 0.40, 0.42, 0)]
    b = learner.Book(rows, np.array([0.60, 0.60, 0.60]))
    idx = b.select(0.04, 1, 14, (0.1, 0.9))
    assert [rows[i]["tk"] for i in idx] == ["A", "B"] and rows[idx[0]]["m"] == 1
    st = b.stats(idx)
    assert st["bets"] == 2 and st["win_rate"] == 0.5


def test_watchout_filter_blocks():
    rows = [_row("A", 1, 0.40, 0.42, 1, absz=0.1), _row("B", 1, 0.40, 0.42, 1, absz=2.0)]
    b = learner.Book(rows, np.array([0.6, 0.6]))
    idx = b.select(0.04, 1, 14, (0.1, 0.9), [{"feature": "absz", "op": "<", "value": 0.35}])
    assert [rows[i]["tk"] for i in idx] == ["B"]


def test_maker_fill_requires_trade_through_price():
    r = _row("A", 1, 0.50, 0.52, 1, close=2000, ts=1160)
    rule = {"kind": "fair", "edge": 0.04, "m_lo": 1, "m_hi": 5, "follow": "model"}
    # fair 0.60 -> bid 0.56 capped at ask-0.01 = 0.51; a sale AT 0.51 must not fill, BELOW must
    at = {"A": {1170: (None, 0.51)}}
    below = {"A": {1170: (None, 0.50)}}
    assert maker.simulate([r], [0.60], at, rule)[0] == []
    fills, posted = maker.simulate([r], [0.60], below, rule)
    assert posted == 1 and len(fills) == 1 and fills[0]["P"] == 0.51 and fills[0]["won"]
    # no fee: a win pays exactly n*(1-P)
    n = math.floor(10 / 0.51)
    assert fills[0]["pnl"] == pytest.approx(n * (1 - 0.51))


def test_maker_no_fill_after_cutoff():
    r = _row("A", 1, 0.50, 0.52, 1, close=2000, ts=1160)
    late = {"A": {1990: (None, 0.40)}}            # inside the final minute: order already cancelled
    rule = {"kind": "fair", "edge": 0.04, "m_lo": 1, "m_hi": 5, "follow": "model"}
    assert maker.simulate([r], [0.60], late, rule)[0] == []


def test_expected_settle_final_minute():
    from btc15bot.features import expected_settle, p_base
    px = np.array([100.0] * 870 + [110.0] * 31)       # last 31 s at 110
    # 30 s left: 30 s of the 60 s average are locked in at 110 (seconds close-59..now), the rest expected at 110
    assert expected_settle(110.0, 30, px) == pytest.approx(110.0)
    px2 = np.array([100.0] * 891 + [100.0] * 10)
    assert expected_settle(120.0, 50, px2) == pytest.approx((10 * 100.0 + 50 * 120.0) / 60)
    assert expected_settle(120.0, 300, px2) == 120.0       # before the final minute nothing is locked
    p, _ = p_base(101.0, 100.0, 0, 1e-4, px2)
    assert p == 1.0 or p == 0.0


def test_guess_ticker_matches_kalshi_names():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from btc15bot.config import Config
    from btc15bot.engine import CoinState, Engine
    et = ZoneInfo("America/New_York")
    for coin, hh, mm, want in (("BTC", 15, 15, "KXBTC15M-26DEC031515-15"), ("DOGE", 15, 0, "KXDOGE15M-26DEC031500-00"),
                               ("ETH", 9, 45, "KXETH15M-26DEC030945-45")):
        cs = CoinState(coin, Config())
        assert Engine._guess_ticker(None, cs, datetime(2026, 12, 3, hh, mm, tzinfo=et).timestamp()) == want


def test_vol_model_learns_scale():
    from btc15bot.features import VOL_INPUTS
    rng = np.random.default_rng(1)
    rows = []
    for i in range(3000):
        r = {n: 0.0 for n in VOL_INPUTS}
        r.update(one=1.0, lsig=math.log(1e-4), lv_5=rng.normal(0, 0.3), tau=600, sig=1e-4)
        r["rv_after"] = 1e-4 * math.exp(0.8 * r["lv_5"] + rng.normal(0, 0.1))
        rows.append(r)
    vm = learner.fit_vol_model(rows)
    b = dict(zip(vm["inputs"], vm["beta"]))
    assert b["lv_5"] == pytest.approx(0.8, abs=0.1) and vm["r2"] > 0.5


def test_reprice_sim_pulls_when_fair_value_collapses():
    # one window: model 60% Up at minute 1, then the index falls far below the strike -> bid is pulled, no fill
    t0 = 0
    close, o = 2000, 1100
    s = np.full(2100, 100.0)
    s[1170:] = 99.0                                     # big drop after the order is placed
    r = _row("A", 1, 0.50, 0.52, 1, close=close, ts=o + 60)
    r.update(open=o, K=100.0, sig=1e-4, lb=0.4)
    tsec = {"A": {1500: (None, 0.40)}}                  # a later sale well below our bid
    rule = {"edge": 0.04, "m_lo": 1, "m_hi": 5, "keep": 0.015, "every": 1}
    fills, posted = maker.simulate_reprice([r], [0.60], tsec, s, t0, rule)
    assert posted == 1 and fills == []


def test_real_money_waits_for_an_edge():
    from btc15bot.config import Config
    from btc15bot.engine import Engine
    cfg = Config()
    cfg.db_path = ":memory:"
    cfg.coins = ["BTC", "ETH"]
    e = Engine(cfg)
    w = {"ticker": "KXBTC15M-T", "coin": "BTC"}
    e.coins["BTC"].predictor.spec = {"verdict": "No reliable edge yet"}
    assert not e._live_ok(w)
    e.coins["BTC"].predictor.spec = {"verdict": "Promising, not proven"}
    assert e._live_ok(w)
    assert not e._live_ok({"ticker": "KXETH15M-T", "coin": "ETH"})       # not in live_coins

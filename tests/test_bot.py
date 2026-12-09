"""Tests on simulated data (no network). Run: python -m pytest -q"""
import math
import random
import sqlite3
from dataclasses import replace

import pytest

from btc15bot import db as dbm
from btc15bot.backtest import run
from btc15bot.config import Config
from btc15bot.kalshi import parse_market
from btc15bot.model import VolEstimator, effective_variance, p_up
from btc15bot.strategy import DayState, decide, kalshi_fee, settle_pnl


def test_fee_matches_kalshi_formula():
    assert kalshi_fee(15, 0.65) == 0.24        # 0.07*15*.65*.35 = 0.2389 -> 0.24
    assert kalshi_fee(1, 0.50) == 0.02         # 0.0175 -> 0.02


def test_p_up_basics():
    s = 0.0005
    assert p_up(100_000, 100_000, 600, s) == pytest.approx(0.5)
    assert p_up(100_200, 100_000, 600, s) > 0.5 > p_up(99_800, 100_000, 600, s)
    assert p_up(100_200, 100_000, 60, s) > p_up(100_200, 100_000, 600, s)   # less time, more certain
    assert p_up(100_001, 100_000, 0, s) == 1.0


def test_averaging_reduces_variance():
    assert effective_variance(1e-4, 600, 60) < effective_variance(1e-4, 600, 0)
    assert effective_variance(1e-4, 30, 60) < effective_variance(1e-4, 30, 0)


def test_vol_estimator_tracks_known_vol():
    random.seed(1)
    v = VolEstimator(halflife_s=300, floor_annual=0.0)
    price, true_sigma = 100_000.0, 2e-4
    for t in range(5000):
        price *= math.exp(random.gauss(0, true_sigma))
        v.update(t, price)
    assert v.sigma == pytest.approx(true_sigma, rel=0.25)


def test_parse_market_cents_and_dollars():
    a = parse_market({"ticker": "X", "yes_bid": 60, "yes_ask": 62, "floor_strike": 91000,
                      "open_time": "2026-12-03T14:30:00Z", "close_time": "2026-12-03T14:45:00Z"})
    b = parse_market({"ticker": "X", "yes_bid_dollars": "0.60", "yes_ask_dollars": "0.62",
                      "open_time": "2026-12-03T14:30:00Z", "close_time": "2026-12-03T14:45:00Z"})
    for m in (a, b):
        assert m["yes_ask"] == 0.62 and m["no_ask"] == 0.40 and m["close_ts"] - m["open_ts"] == 900


def test_decide_respects_rules():
    cfg = replace(Config(), min_edge=0.04, stake_dollars=10)
    q = {"ticker": "T", "open_ts": 1_796_300_000.0, "close_ts": 1_796_300_900.0, "yes_ask": 0.55, "no_ask": 0.47}
    st = DayState()
    assert decide(cfg, q["open_ts"] + 30, q, 0.70, st) is None          # too early
    bet = decide(cfg, q["open_ts"] + 300, q, 0.70, st)
    assert bet.side == "yes" and bet.contracts == 18
    assert decide(cfg, q["open_ts"] + 310, q, 0.70, st) is None         # one bet per window
    st2 = DayState()
    assert decide(cfg, q["open_ts"] + 300, q, 0.57, st2) is None        # edge too small after fee
    st3 = DayState(); st3.roll(q["open_ts"]); st3.realized_pnl = -60
    assert decide(cfg, q["open_ts"] + 300, q, 0.90, st3) is None        # daily loss limit


def test_settle_pnl():
    assert settle_pnl("yes", 0.60, 10, 0.17, "yes") == pytest.approx(3.83)
    assert settle_pnl("no", 0.40, 10, 0.17, "yes") == pytest.approx(-4.17)


def simulate(con, windows=400, market_noise=0.06, seed=7):
    """BTC as a random walk; Kalshi's price = true chance + noise (so a correct model has an edge)."""
    random.seed(seed)
    sigma = 1.5e-4
    price, t0 = 95_000.0, 1_796_000_400.0
    for w in range(windows):
        open_ts, close_ts = t0 + w * 900, t0 + (w + 1) * 900
        strike, tk = price, f"SIM-{w}"
        for s in range(900):
            price *= math.exp(random.gauss(0, sigma))
            ts = open_ts + s + 1
            if s % 5 == 0:
                tau = close_ts - ts
                true_p = p_up(price, strike, tau, sigma)
                mkt = min(0.97, max(0.03, true_p + random.gauss(0, market_noise)))
                con.execute("INSERT INTO quotes VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                            (ts, tk, open_ts, close_ts, strike, round(mkt - 0.01, 2), round(mkt + 0.01, 2),
                             round(1 - mkt - 0.01, 2), round(1 - mkt + 0.01, 2), price, sigma, true_p))
        con.execute("INSERT INTO results VALUES (?,?,?,?)", (tk, close_ts, "yes" if price >= strike else "no", strike))
    con.commit()


def test_end_to_end_backtest_finds_edge_when_it_exists(tmp_path):
    con = dbm.connect(str(tmp_path / "sim.sqlite"))
    simulate(con)
    cfg = replace(Config(), settle_average_seconds=0, trade_hours_et=[0, 24], daily_loss_limit_dollars=1e9)
    r = run(cfg, con)
    assert r["bets"] > 100
    assert r["pnl"] > 0                                     # a true model beats a noisy market
    assert r["brier_model_5min"] < r["brier_market_5min"]


def test_no_edge_when_market_is_exact(tmp_path):
    con = dbm.connect(str(tmp_path / "sim2.sqlite"))
    simulate(con, market_noise=0.0)
    cfg = replace(Config(), settle_average_seconds=0, trade_hours_et=[0, 24], daily_loss_limit_dollars=1e9)
    r = run(cfg, con)
    assert r["bets"] == 0                                   # nothing beats a perfect price + fees

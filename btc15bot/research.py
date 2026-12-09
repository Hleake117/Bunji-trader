"""Shared helpers for the team's tests on history: load a coin's windows the way the learner does, and
make out-of-sample predictions with the learner's chosen recipe (refit before each period, never after)."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import numpy as np

from . import learner
from .coins import paths
from .features import EXTRA_NAMES, FEATURE_NAMES, apply_vol_model


def _connect(db: Path):
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=60)
    try:
        con.execute("SELECT 1 FROM brti LIMIT 1").fetchone()
        return con
    except sqlite3.OperationalError:                    # e.g. a shared folder that can't take read locks
        return sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True, timeout=60)


def load_history(db: Path):
    """learner.load_history, read-only."""
    con = _connect(db)
    lo, hi = con.execute("SELECT MIN(ts), MAX(ts) FROM brti").fetchone()
    t0 = int(lo)
    s = np.full(int(hi) - t0 + 1, np.nan)
    cur = con.execute("SELECT ts, value FROM brti")
    while True:
        part = cur.fetchmany(400_000)
        if not part:
            break
        b = np.array(part, dtype=float)
        s[(b[:, 0] - t0).astype(int)] = b[:, 1]
    have = ~np.isnan(s)
    learner.COVER = np.concatenate([[0], np.cumsum(have)])
    idx = np.where(have, np.arange(len(s)), 0)
    np.maximum.accumulate(idx, out=idx)
    s = s[idx]
    mk = con.execute("SELECT ticker, open_ts, close_ts, strike, result, expiration_value FROM markets "
                     "ORDER BY close_ts").fetchall()
    cd = {}
    for tk, ts, bid, ask in con.execute("SELECT ticker, ts, bid_close, ask_close FROM candles"):
        cd.setdefault(tk, {})[ts] = (bid, ask)
    return t0, s, mk, cd


def load_index(db: Path):
    con = _connect(db)
    lo, hi = con.execute("SELECT MIN(ts), MAX(ts) FROM brti").fetchone()
    if lo is None:
        return None
    t0 = int(lo)
    s = np.full(int(hi) - t0 + 1, np.nan)
    for part in iter(lambda c=con.execute("SELECT ts, value FROM brti"): c.fetchmany(400_000), []):
        b = np.array(part, dtype=float)
        s[(b[:, 0] - t0).astype(int)] = b[:, 1]
    idx = np.where(~np.isnan(s), np.arange(len(s)), 0)
    np.maximum.accumulate(idx, out=idx)
    return t0, s[idx]


def load_coin(coin: str, with_rows: bool = True):
    """(t0, s, markets, rows, report, lead_ok) for one coin, using the same windows as its last training."""
    P = paths(coin)
    t0, s, mk, cd = load_history(P["hist"])
    mk = mk[-learner.MAX_WINDOWS:]
    report = json.loads(P["learn"].read_text()) if P["learn"].exists() else {}
    rows, lead = [], None
    if with_rows:
        leader = "ETH" if coin == "BTC" else "BTC"
        lead = load_index(paths(leader)["hist"]) if paths(leader)["hist"].exists() else None
        rows = learner.build_rows(t0, s, mk, cd, lead)
        rows.sort(key=lambda r: (r["close"], r["m"]))
    return t0, s, mk, rows, report, lead is not None


def recipe(name: str, report: dict, tr: list, vm, lead_ok: bool) -> dict:
    """The learner's champion recipe, fitted on `tr` only."""
    if name == "math":
        return {"kind": "base", "vol_mult": report.get("vol_mult", 1.0)}
    if name == "math_vol":
        return {"kind": "base_h", "vol_model": vm}
    plus = FEATURE_NAMES + [n for n in EXTRA_NAMES if vm or n not in ("lb_h", "gap_h")]
    if not lead_ok:
        plus = [n for n in plus if not n.startswith("x_mom")]
    names = FEATURE_NAMES if name == "learned" else plus
    lam = 25.0 if name == "learned_plus_smooth" else 2.0
    X = np.array([[r[k] for k in names] for r in tr])
    return learner.fit_logistic(X, np.array([r["y"] for r in tr]), lam=lam, names=names)


def walk_preds(rows: list, report: dict, lead_ok: bool, starts=(0.4, 0.55, 0.7, 0.85)):
    """Out-of-sample predictions: for each period, refit on everything before it, predict that period."""
    name = report.get("champion") or "math"
    closes = sorted({r["close"] for r in rows})
    cuts = [closes[int(len(closes) * q)] for q in starts] + [closes[-1] + 1]
    out = []
    for a, b in zip(cuts[:-1], cuts[1:]):
        tr = [r for r in rows if r["close"] < a]
        te = [r for r in rows if a <= r["close"] < b]
        if not tr or not te:
            continue
        vm = learner.fit_vol_model(tr)
        for r in tr + te:
            apply_vol_model(r, vm)
        spec = recipe(name, report, tr, vm, lead_ok)
        out.append((a, b, te, learner.predict(spec, te)))
    return out

"""Replay: test the paper books' rules on history the models never saw, and retrain the late book's weights.

For each coin the champion model's out-of-sample probability is built for every minute of every window (refit
before each of the last four stretches of history, never after, as the auditor does). Each book's rule is then
replayed with $10 bets, taker fees, one bet per window and one look per minute (the way the rules were picked;
checking every second bets on momentary blips). The test stretch is the newest four weeks; the late book's
weights are fitted only on what came before it, so its result is out of sample too.

Weekly job ("replay"): writes data/replay_report.json, then refits models/anchor.json on all out-of-sample history
(older versions are kept in data/archive/models/anchor/), and records a trial in the ledger.
By hand: python -m btc15bot.replay [--days 28] [--no-refit]
"""
from __future__ import annotations

import argparse
import json
import math
import time
from pathlib import Path

import numpy as np

from . import desk, ledger, learner, research
from .coins import COINS
from .edge import edge_stats
from .features import apply_vol_model
from .strategy import kalshi_fee

REPORT = Path("data/replay_report.json")
ANCHOR = Path("models/anchor.json")
STARTS = (0.4, 0.55, 0.7, 0.85)


def logit(p: float) -> float:
    p = min(max(p, 1e-4), 1 - 1e-4)
    return math.log(p / (1 - p))


def sigm(x: float) -> float:
    return 1 / (1 + math.exp(-max(min(x, 30), -30)))


def fit_logit(X, y, lam=5.0, iters=50):
    X = np.hstack([np.ones((len(X), 1)), X])
    b = np.zeros(X.shape[1])
    R = lam * np.diag(np.r_[0, np.ones(X.shape[1] - 1)])
    for _ in range(iters):
        p = 1 / (1 + np.exp(-np.clip(X @ b, -30, 30)))
        b += np.linalg.solve((X * (p * (1 - p))[:, None]).T @ X + R, X.T @ (y - p) - R @ b)
    return b


def build(coin: str) -> list[dict]:
    """Compact out-of-sample rows for one coin: ticker, close, minute, outcome, bid, ask, champion probability."""
    t0, s, mk, rows, report, lead_ok = research.load_coin(coin)
    name = report.get("champion") or "math"
    closes = sorted({r["close"] for r in rows})
    if len(closes) < 200:
        return []
    cuts = [closes[int(len(closes) * q)] for q in STARTS] + [closes[-1] + 1]
    out = []
    for a, b in zip(cuts[:-1], cuts[1:]):
        tr = [r for r in rows if r["close"] < a]
        te = [r for r in rows if a <= r["close"] < b]
        vm = learner.fit_vol_model(tr)
        for r in tr + te:
            apply_vol_model(r, vm)
        spec = research.recipe(name, report, tr, vm, lead_ok)
        for r, p in zip(te, learner.predict(spec, te)):
            mid = (r["bid"] + r["ask"]) / 2
            out.append({"tk": r["tk"], "coin": coin, "close": r["close"], "m": r["m"], "y": r["y"], "bid": r["bid"],
                        "ask": r["ask"], "p": float(p), "lmid": logit(mid), "d": logit(float(p)) - logit(mid)})
    return out


def windows(rows):
    w = {}
    for r in rows:
        w.setdefault(r["tk"], []).append(r)
    for v in w.values():
        v.sort(key=lambda r: r["m"])
    return w


def simulate(rows, prob, rule, max_gap=None):
    """One look per minute; the first minute the better side clears the rule's edge after fees is the bet."""
    bets = []
    for tk, ws in windows(rows).items():
        for r in ws:
            if not (rule["minutes"][0] <= r["m"] <= rule["minutes"][1]):
                continue
            p = prob(r)
            if p is None:
                continue
            best = None
            for side, price, q in (("yes", r["ask"], p), ("no", round(1 - r["bid"], 4), 1 - p)):
                if not (rule["band"][0] <= price <= rule["band"][1]):
                    continue
                n = int(rule.get("stake", 10.0) // price)
                if n < 1:
                    continue
                fee = kalshi_fee(n, price)
                e = q - price - fee / n
                if best is None or e > best[4]:
                    best = (side, price, n, fee, e, q)
            if best is None or best[4] < rule["min_edge"] or (max_gap is not None and best[5] - best[1] > max_gap):
                continue
            side, price, n, fee, e, q = best
            won = (side == "yes") == (r["y"] == 1.0)
            bets.append({"ticker": tk, "coin": r["coin"], "side": side, "price": price, "contracts": n, "fee": fee,
                         "pnl": round((n * (1 - price) if won else -n * price) - fee, 2), "won": won})
            break
    return bets


def summary(bets) -> dict:
    if not bets:
        return {"bets": 0}
    es = edge_stats(bets)
    cost = sum(b["price"] * b["contracts"] + b["fee"] for b in bets)
    pnl = sum(b["pnl"] for b in bets)
    return {"bets": len(bets), "win_rate": es["win_rate"], "needed": es["needed"], "edge_c": es["edge_c"],
            "edge_lo": es.get("edge_lo"), "edge_hi": es.get("edge_hi"), "pnl": round(pnl, 2), "roi": round(pnl / cost, 4),
            "down_share": round(sum(b["side"] == "no" for b in bets) / len(bets), 3)}


def fit_anchor(rows, minutes=(10, 14)) -> dict:
    out = {}
    for c in sorted({r["coin"] for r in rows}):
        xs = [r for r in rows if r["coin"] == c and minutes[0] <= r["m"] <= minutes[1]]
        if len(xs) < 500:
            continue
        b = fit_logit(np.array([[r["lmid"], r["d"]] for r in xs]), np.array([r["y"] for r in xs]))
        out[c] = {"a": round(float(b[0]), 5), "b": round(float(b[1]), 5), "w": round(float(b[2]), 5)}
    return out


def anchored(par):
    def f(r):
        a = par.get(r["coin"])
        return sigm(a["a"] + a["b"] * r["lmid"] + a["w"] * r["d"]) if a else None
    return f


def run(days: int = 28, refit: bool = True, coins=None, write: bool = True) -> dict:
    t = time.time()
    rows = []
    for c in coins or list(COINS):
        try:
            rows += build(c)
        except Exception as e:                       # a coin without enough history is skipped
            print(f"{c}: skipped ({e})", flush=True)
    if not rows:
        return {"generated": t, "status": "no history"}
    cut = max(r["close"] for r in rows) - days * 86400
    old, new = [r for r in rows if r["close"] < cut], [r for r in rows if r["close"] >= cut]
    par_old = fit_anchor(old, desk.BOOK_RULES["late"]["minutes"])
    books = {
        "bunji": (lambda r: r["p"], desk.RULE, None),
        "capped": (lambda r: r["p"], desk.RULE, desk.CAPS["capped"]),
        "late": (anchored(par_old), desk.BOOK_RULES["late"], None),
    }
    rep = {"generated": t, "days": days, "test_from": cut, "test_to": max(r["close"] for r in rows),
           "coin_windows": {"test": len({r["tk"] for r in new}), "before": len({r["tk"] for r in old})},
           "books": {}, "by_coin": {}}
    for name, (prob, rule, gap) in books.items():
        bets = simulate(new, prob, rule, gap)
        rep["books"][name] = summary(bets)
        rep["by_coin"][name] = {c: summary([b for b in bets if b["coin"] == c]) for c in sorted({b["coin"] for b in bets})}
    if refit:
        par_all = fit_anchor(rows, desk.BOOK_RULES["late"]["minutes"])
        try:
            cur = json.loads(ANCHOR.read_text()).get("coins", {}) if ANCHOR.exists() else {}
        except (OSError, ValueError):
            cur = {}
        rep["anchor"] = {"before": cur, "after": par_all}
        if write and par_all:
            ANCHOR.write_text(json.dumps({"generated": time.time(), "fitted_on": "out-of-sample champion probabilities, "
                                          "last 60% of history, minutes 10-14 (weekly replay job)",
                                          "form": "p = sigmoid(a + b*logit(mid) + w*(logit(p_bunji) - logit(mid)))",
                                          "minutes": list(desk.BOOK_RULES["late"]["minutes"]), "coins": par_all,
                                          "replay": rep["books"].get("late")}, indent=1))
    rep["seconds"] = round(time.time() - t)
    if write:
        REPORT.write_text(json.dumps(rep, indent=1, default=float))
        ledger.record("replay", days=days, books=rep["books"], anchor_refit=bool(refit))
    return rep


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=28)
    ap.add_argument("--no-refit", action="store_true")
    a = ap.parse_args()
    r = run(a.days, refit=not a.no_refit)
    for k, s in (r.get("books") or {}).items():
        if s.get("bets"):
            print(f"{k}: {s['bets']} bets, edge {s['edge_c']:+.2f}c per contract "
                  f"({s.get('edge_lo')} to {s.get('edge_hi')}), ${s['pnl']:+.2f}")
        else:
            print(f"{k}: no bets")

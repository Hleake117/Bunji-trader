"""One model for all coins ("pooled"): the same inputs work for every coin (they're in volatility
units and market logits), so fitting them together gives the model ~5x the examples.

Research only: it is judged per coin on the same middle (choose) and newest (verdict) windows the
per-coin learner uses, next to Kalshi's price and each coin's own model. Nothing trades on it unless
it wins clearly.

    python -m btc15bot.pooled   -> data/pooled_report.json
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import numpy as np

from . import learner
from .coins import COINS, ORDER, ROOT, paths
from .features import EXTRA_NAMES, FEATURE_NAMES

PER_COIN = 3000                       # most recent windows per coin (keeps memory modest)
NAMES = FEATURE_NAMES + [n for n in EXTRA_NAMES if n not in ("lb_h", "gap_h")]
KEEP = set(NAMES) | {"y", "mid", "bid", "ask", "tk", "m", "tau", "close", "absz", "vol_ratio", "mom60"}


def run(write=True, log=print) -> dict:
    t_start = time.time()
    data = {}
    for coin in ORDER:
        hp = paths(coin)["hist"]
        if not hp.exists():
            continue
        try:
            t0, s, mk, cd = learner.load_history(hp)
        except Exception as e:
            log(f"{coin}: no usable history ({e})")
            continue
        mk = mk[-PER_COIN:]
        leader = "ETH" if coin == "BTC" else "BTC"
        lead = learner.load_index(paths(leader)["hist"]) if paths(leader)["hist"].exists() else None
        rows = learner.build_rows(t0, s, mk, cd, lead)
        del s, cd
        closes = sorted({r["close"] for r in rows})
        if len(closes) < learner.MIN_WINDOWS:
            log(f"{coin}: only {len(closes)} windows, left out")
            continue
        c1, c2 = closes[int(len(closes) * 0.6)], closes[int(len(closes) * 0.8)]
        rows = [{k: r[k] for k in KEEP if k in r} | {"coin": coin} for r in rows]
        for r in rows:
            for c in ORDER[1:]:
                r["is_" + c] = 1.0 if coin == c else 0.0
        data[coin] = (rows, c1, c2, len(closes))
        log(f"{coin}: {len(closes)} windows")
    if not data:
        rep = {"generated": time.time(), "coins": {}, "summary": "Waiting for history."}
        if write:
            (ROOT / "data" / "pooled_report.json").write_text(json.dumps(rep))
        return rep
    names = NAMES + ["is_" + c for c in ORDER[1:] if c in data]
    tr = [r for rows, c1, c2, n in data.values() for r in rows if r["close"] < c1]
    spec = learner.fit_logistic(np.array([[r.get(k, 0.0) for k in names] for r in tr]),
                                np.array([r["y"] for r in tr]), lam=25.0, names=names)
    out = {}
    for coin, (rows, c1, c2, n) in data.items():
        va = [r for r in rows if c1 <= r["close"] < c2]
        te = [r for r in rows if r["close"] >= c2]
        yva, yte = np.array([r["y"] for r in va]), np.array([r["y"] for r in te])
        res = {"windows": n,
               "pooled": {"val": learner.scores(learner.predict(spec, va), yva), "test": learner.scores(learner.predict(spec, te), yte)},
               "market": {"val": learner.scores(learner.predict({"kind": "market"}, va), yva),
                          "test": learner.scores(learner.predict({"kind": "market"}, te), yte)}}
        try:
            rep = json.loads(paths(coin)["learn"].read_text())
            ch = rep.get("champion")
            res["own"] = {"name": ch, **{k: v for k, v in (rep["models"].get(ch) or {}).items() if k in ("val", "test")}}
            best = rep["strategy"]["best"]
            bk = learner.Book(te, learner.predict(spec, te))
            res["rule"] = {"min_edge": best["min_edge"], "minutes": best["minutes"], "band": best["band"]}
            res["rule_test"] = bk.stats(bk.select(best["min_edge"], *best["minutes"], tuple(best["band"])))
        except Exception:
            pass
        p, m = res["pooled"], res["market"]
        res["beats_market"] = p["val"]["logloss"] < m["val"]["logloss"] and p["test"]["logloss"] < m["test"]["logloss"]
        own = res.get("own") or {}
        res["beats_own"] = bool(own.get("val")) and p["val"]["logloss"] < own["val"]["logloss"] and \
            p["test"]["logloss"] < own["test"]["logloss"]
        out[coin] = res
        log(coin, "pooled", p["test"]["logloss"], "market", m["test"]["logloss"], "own", (own.get("test") or {}).get("logloss"))
    wins = [c for c, r in out.items() if r["beats_market"]]
    rep = {"generated": time.time(), "seconds": round(time.time() - t_start, 1), "train_rows": len(tr),
           "features": names, "coins": out, "model": {k: spec[k] for k in ("features", "coef", "intercept")},
           "summary": (f"One model for {len(out)} coins, fitted on {len(tr):,} older snapshots. More accurate than Kalshi's "
                       f"price on both newer periods for: {', '.join(wins) if wins else 'none of them'}.")}
    if write:
        (ROOT / "data" / "pooled_report.json").write_text(json.dumps(rep, indent=1, default=float))
    log(rep["summary"])
    return rep


if __name__ == "__main__":
    run()

"""Auditor (support bot): tries to break each coin's claimed edge before anyone trusts it.

Checks, per coin, after every training run:
  1. Shuffle test. Bunji's information is how far its probability disagrees with Kalshi's price. Shuffle
     those disagreements between windows (so they carry no information), rerun the learner's whole rule
     search (fit, choose, verdict sets), and see how often pure noise does as well as the real result.
  2. Repeated looks. Each retrain is another chance to find a lucky rule; count them and watch for verdict flips.
  3. Forward test. Is the rule, paper-traded on new windows exactly as written, doing about as well as the
     backtest said it would?
  4. Fills and fees. Paper bets must have paid the ask Kalshi showed that second, and the correct fee.
  5. Too good to be true. A model far better than Kalshi's price late in a window usually means data leaked
     from the future.
The auditor can only hold real money back (its verdict is checked by the real-money gate); it never adds a bet.
    python -m btc15bot.auditor --coin BTC        (standalone; the learner also runs it after each training)
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import time
from pathlib import Path

import numpy as np

from . import learner
from .strategy import kalshi_fee

SHUFFLES = 100
HISTORY = Path("data/audit_history.json")


def audit_path(coin: str) -> Path:
    return Path("data") / f"audit_{coin}.json"


class FastBook:
    """learner.Book for many probability vectors: the parts that don't depend on the model are computed once."""

    def __init__(self, rows) -> None:
        self.m = np.array([r["m"] for r in rows])
        close = np.array([r["close"] for r in rows])
        self.new_win = np.r_[True, close[1:] != close[:-1]]           # rows are sorted by (close, minute)
        self.win = np.cumsum(self.new_win)
        y = np.array([r["y"] for r in rows])
        ask = np.array([r["ask"] for r in rows])
        bid = np.array([r["bid"] for r in rows])
        self.mid = (ask + bid) / 2
        self.side = []
        for price, won in ((ask, y == 1), (np.round(1 - bid, 4), y == 0)):
            n = np.floor(learner.STAKE / price)
            fee = learner.kalshi_fee_vec(n, price)
            pnl = np.where(won, n * (1 - price), -n * price) - fee
            self.side.append((price, fee / np.maximum(n, 1), pnl, n * price))

    def choose(self, p):
        (pa, fa, pna, sa), (pb, fb, pnb, sb) = self.side
        ea, eb = p - pa - fa, (1 - p) - pb - fb
        yes = ea >= eb
        return np.where(yes, ea, eb), np.where(yes, pa, pb), np.where(yes, pna, pnb), np.where(yes, sa, sb)

    def select(self, ch, min_edge, lo, hi, band):
        edge, price, _pnl, staked = ch
        idx = np.nonzero((edge >= min_edge) & (self.m >= lo) & (self.m <= hi) & (price >= band[0]) &
                         (price <= band[1]) & (staked > 0))[0]
        if len(idx) == 0:
            return idx
        w = self.win[idx]
        return idx[np.r_[True, w[1:] != w[:-1]]]                       # first qualifying minute per window

    @staticmethod
    def stats(ch, idx):
        pnl, st = ch[2][idx], ch[3][idx]
        if len(idx) == 0:
            return {"bets": 0, "pnl": 0.0, "roi": None, "t": None}
        t = float(pnl.mean() / (pnl.std(ddof=1) / math.sqrt(len(pnl)) + 1e-9)) if len(pnl) > 2 else None
        return {"bets": int(len(idx)), "pnl": round(float(pnl.sum()), 2), "roi": round(float(pnl.sum() / st.sum()), 4),
                "t": None if t is None else round(t, 2)}


def rule_search(btr, bva, bte, ptr, pva, pte):
    """The learner's rule search, step for step: best 10 on the fit set, pick on the choose set, judge on the verdict set."""
    ctr, cva, cte = btr.choose(ptr), bva.choose(pva), bte.choose(pte)
    grid = []
    for e in learner.EDGES:
        for lo, hi in learner.MINUTE_SETS:
            for band in learner.BANDS:
                st = FastBook.stats(ctr, btr.select(ctr, e, lo, hi, band))
                if st["bets"] >= 40:
                    grid.append((st["pnl"], e, lo, hi, band))
    grid.sort(key=lambda g: -g[0])
    best, best_val = None, -1e18
    for _pnl, e, lo, hi, band in grid[:10]:
        v = FastBook.stats(cva, bva.select(cva, e, lo, hi, band))
        score = v["pnl"] if v["bets"] >= 20 else -1e9
        if score > best_val:
            best, best_val = (e, lo, hi, band), score
    if best is None:
        return None
    e, lo, hi, band = best
    return {"rule": {"min_edge": e, "minutes": [lo, hi], "band": list(band)},
            "test": FastBook.stats(cte, bte.select(cte, e, lo, hi, band))}


def shuffled(p, mid, m, rng):
    """Same sizes of disagreement with Kalshi's price, moved to random windows (within each minute)."""
    lp = np.log(np.clip(p, 1e-4, 1 - 1e-4) / (1 - np.clip(p, 1e-4, 1 - 1e-4)))
    lm = np.log(np.clip(mid, 1e-4, 1 - 1e-4) / (1 - np.clip(mid, 1e-4, 1 - 1e-4)))
    d = lp - lm
    out = d.copy()
    for k in np.unique(m):
        i = np.nonzero(m == k)[0]
        out[i] = d[rng.permutation(i)]
    return 1 / (1 + np.exp(-(lm + out)))


def shuffle_test(tr, va, te, ptr, pva, pte, n=SHUFFLES, seed=7):
    btr, bva, bte = FastBook(tr), FastBook(va), FastBook(te)
    real = rule_search(btr, bva, bte, ptr, pva, pte)
    rng = np.random.default_rng(seed)
    null = []
    for _ in range(n):
        r = rule_search(btr, bva, bte, shuffled(ptr, btr.mid, btr.m, rng), shuffled(pva, bva.mid, bva.m, rng),
                        shuffled(pte, bte.mid, bte.m, rng))
        null.append(r["test"]["pnl"] if r else 0.0)
    null = np.array(null)
    rp = real["test"]["pnl"] if real else 0.0
    return {"real": real, "shuffles": n, "p_value": round(float((1 + (null >= rp).sum()) / (1 + n)), 3),
            "noise_median_pnl": round(float(np.median(null)), 2), "noise_p90_pnl": round(float(np.quantile(null, 0.9)), 2)}


def overfit_checks(coin, tr, va, te, ptr, pva, pte, rule) -> dict:
    """PBO across the whole rule grid (per-window profit, time-ordered blocks) and the deflated Sharpe ratio of the
    chosen rule's verdict-set bets, using every rule ever tried for this coin from the trial ledger."""
    from . import ledger, overfit
    rows = tr + va + te
    p = np.concatenate([ptr, pva, pte])
    bk = FastBook(rows)
    ch = bk.choose(p)
    W = int(bk.win.max())
    grid = [(e, lo, hi, band) for e in learner.EDGES for lo, hi in learner.MINUTE_SETS for band in learner.BANDS]
    M = np.zeros((W, len(grid)))
    for j, (e, lo, hi, band) in enumerate(grid):
        idx = bk.select(ch, e, lo, hi, band)
        np.add.at(M[:, j], bk.win[idx] - 1, ch[2][idx])
    out = {"pbo": overfit.pbo(M)}
    bte = FastBook(te)
    cte = bte.choose(pte)
    srs = []
    for e, lo, hi, band in grid:
        idx = bte.select(cte, e, lo, hi, band)
        r = cte[2][idx] / cte[3][idx] if len(idx) else np.array([])
        if len(r) >= 20 and r.std() > 0:
            srs.append(r.mean() / r.std(ddof=1))
    if rule:
        idx = bte.select(cte, rule["min_edge"], *rule["minutes"], tuple(rule["band"]))
        out["dsr"] = overfit.dsr(cte[2][idx] / cte[3][idx] if len(idx) else np.array([]), ledger.trials_tried(coin),
                                 float(np.std(srs)) if len(srs) > 2 else 0.0)
    return out


def forward_check(coin: str, series: str, bt_roi, db="data/btc15.sqlite") -> dict:
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
        rows = con.execute("SELECT price, contracts, fee, pnl FROM forward_trades WHERE ticker LIKE ? AND pnl IS NOT NULL",
                           (series + "-%",)).fetchall()
    except sqlite3.Error as e:
        return {"error": str(e)}
    if not rows:
        return {"bets": 0}
    pnl = np.array([r[3] for r in rows])
    staked = np.array([r[0] * r[1] for r in rows])
    roi = float(pnl.sum() / staked.sum())
    out = {"bets": len(rows), "pnl": round(float(pnl.sum()), 2), "roi": round(roi, 4)}
    if len(rows) > 2:
        se = float(np.std(pnl / staked.mean(), ddof=1) / math.sqrt(len(rows)))
        out["t"] = round(roi / se, 2) if se else None
        if bt_roi is not None and se:
            out["z_vs_backtest"] = round((roi - bt_roi) / se, 2)
    return out


def fills_check(series: str, db="data/btc15.sqlite") -> dict:
    """Paper bets: did they pay the ask Kalshi showed that second, and the right fee?"""
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
        rows = con.execute(
            "SELECT t.side, t.price, t.contracts, t.fee, q.yes_ask, q.no_ask FROM paper_trades t LEFT JOIN quotes q "
            "ON q.ticker = t.ticker AND q.ts = t.ts WHERE t.ticker LIKE ? AND COALESCE(t.mode, '') != 'void'",
            (series + "-%",)).fetchall()
    except sqlite3.Error as e:
        return {"error": str(e)}
    checked = price_bad = fee_bad = 0
    for side, price, n, fee, ya, na in rows:
        if fee is not None and abs(fee - kalshi_fee(int(n), price)) > 0.005:
            fee_bad += 1
        ask = ya if side == "yes" else na
        if ask is not None:
            checked += 1
            if abs(ask - price) > 0.005:
                price_bad += 1
    return {"bets": len(rows), "price_checked": checked, "price_mismatch": price_bad, "fee_mismatch": fee_bad}


def leak_check(report: dict) -> list:
    flags = []
    for x in report.get("accuracy_by_minute") or []:
        gain = x["market"]["logloss"] - x["model"]["logloss"]
        if x["minute"] >= 10 and gain > 0.03:
            flags.append(f"minute {x['minute']}: Bunji beats Kalshi's price by {gain:.3f} log-loss, which is suspiciously large")
    return flags


def remember(coin: str, report: dict) -> dict:
    """Keep every training's verdict so repeated looks can be counted."""
    try:
        h = json.loads(HISTORY.read_text()) if HISTORY.exists() else {}
    except (OSError, ValueError):
        h = {}
    best = (report.get("strategy") or {}).get("best") or {}
    h.setdefault(coin, []).append({"ts": report.get("generated") or time.time(), "verdict": report.get("verdict"),
                                   "test_t": (best.get("test") or {}).get("t"), "test_pnl": (best.get("test") or {}).get("pnl")})
    h[coin] = h[coin][-200:]
    HISTORY.write_text(json.dumps(h))
    runs = h[coin]
    last = [r["verdict"] for r in runs[-10:]]
    return {"runs": len(runs), "flips_last_10": sum(1 for a, b in zip(last, last[1:]) if a != b),
            "promising_share": round(sum(1 for r in runs if r["verdict"] in ("Promising, not proven", "Edge looks real")) / len(runs), 3)}


def view(sh, fwd, fills, leaks, looks, ov=None) -> tuple[str, str]:
    """(status, one line): status is 'not_shown', 'unclear', 'holding' or 'check_data'."""
    if leaks or (fills.get("price_mismatch") or 0) + (fills.get("fee_mismatch") or 0) > 0:
        return "check_data", "Some results look wrong (see the checks); fix them before trusting any edge"
    p = sh.get("p_value")
    if p is None:
        return "unclear", "Not enough data for the shuffle test"
    if p > 0.10:
        return "not_shown", f"Shuffled noise did as well as the real result {round(p * 100)}% of the time: no edge shown"
    if (fwd.get("z_vs_backtest") or 0) < -2:
        return "not_shown", "New windows are doing clearly worse than the backtest promised"
    pb = ((ov or {}).get("pbo") or {}).get("pbo")
    ds = ((ov or {}).get("dsr") or {}).get("dsr")
    if pb is not None and pb >= 0.5:
        return "not_shown", f"The best rule in the fit windows usually ranks in the bottom half on other windows (overfitting risk {pb:.0%})"
    overfit_ok = pb is not None and pb < 0.05 and ds is not None and ds > 0.95
    if p <= 0.05 and overfit_ok and (fwd.get("bets") or 0) >= 100 and (fwd.get("t") or 0) >= 2:
        return "holding", "Beats shuffled noise, passes the overfitting checks and is holding up on new windows"
    return "unclear", (f"Beats shuffled noise (p = {p:.2f}) but the forward test has {fwd.get('bets', 0)} bets; "
                       f"wait for about 300" + (" (and this has been retrained many times)" if looks["runs"] > 20 else ""))


def audit(coin: str, tr, va, te, ptr, pva, pte, report: dict, log=print, write=True) -> dict:
    from .coins import COINS
    t = time.time()
    sh = shuffle_test(tr, va, te, ptr, pva, pte)
    best = (report.get("strategy") or {}).get("best") or {}
    bt_roi = (best.get("test") or {}).get("roi")
    series = COINS[coin]["series"]
    fwd = forward_check(coin, series, bt_roi)
    fills = fills_check(series)
    leaks = leak_check(report)
    looks = remember(coin, report) if write else {"runs": 0, "flips_last_10": 0}
    try:
        ov = overfit_checks(coin, tr, va, te, ptr, pva, pte, (sh.get("real") or {}).get("rule"))
    except Exception as e:
        ov = {"error": str(e)[:200]}
    status, line = view(sh, fwd, fills, leaks, looks, ov)
    out = {"coin": coin, "generated": time.time(), "seconds": round(time.time() - t, 1), "status": status, "line": line,
           "learner_verdict": report.get("verdict"), "claimed": best.get("test"), "shuffle": sh, "forward": fwd,
           "fills": fills, "leaks": leaks, "looks": looks, "overfit": ov,
           "reproduced": bool(sh.get("real") and sh["real"]["rule"]["min_edge"] == best.get("min_edge")
                              and sh["real"]["rule"]["minutes"] == best.get("minutes"))}
    if write:
        audit_path(coin).write_text(json.dumps(out, indent=1, default=float))
    log(f"auditor {coin}: {status}: {line} ({out['seconds']}s)")
    return out


def run_standalone(coin: str, write=True, log=print) -> dict:
    from . import research
    from .features import apply_vol_model
    t0, s, mk, rows, report, lead_ok = research.load_coin(coin)
    if not report.get("champion"):
        raise SystemExit(f"{coin} has not been trained yet")
    closes = sorted({r["close"] for r in rows})
    c1, c2 = closes[int(len(closes) * 0.6)], closes[int(len(closes) * 0.8)]
    tr = [r for r in rows if r["close"] < c1]
    va = [r for r in rows if c1 <= r["close"] < c2]
    te = [r for r in rows if r["close"] >= c2]
    vm = learner.fit_vol_model(tr)
    for r in rows:
        apply_vol_model(r, vm)
    spec = research.recipe(report["champion"], report, tr, vm, lead_ok)
    return audit(coin, tr, va, te, learner.predict(spec, tr), learner.predict(spec, va), learner.predict(spec, te),
                 report, log=log, write=write)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--coin", default="BTC")
    a = ap.parse_args()
    run_standalone(a.coin.upper())

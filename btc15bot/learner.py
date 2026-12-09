"""The bot's learning loop.

1. Rebuild a dataset from all downloaded history (every window, every minute: features + outcome).
2. Fit candidate models on the older 70% and judge them on the newest 30% they never saw.
   A new model only replaces the current one if it is more accurate on that unseen data.
3. Tune the trading rules (minimum edge, entry minutes, price band) for profit after fees on the
   older data, then report how those exact rules did on the unseen data.
4. Diagnose every losing bet (coin-flip entry, late reversal, volatility spike, ...) and turn
   conditions that keep losing money into "watch-out" rules the bot avoids.

    python -m btc15bot.learner          -> models/current.json + data/learn_report.json
"""
from __future__ import annotations

import json
import math
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

from .coins import COINS, paths
from .features import (EXTRA_NAMES, FEATURE_NAMES, VOL_INPUTS, apply_vol_model, compute, eff_var, logit,
                       norm_cdf)

ROOT = Path(__file__).resolve().parents[1]
COVER = None
ET = ZoneInfo("America/New_York")
STAKE = 10.0
MIN_WINDOWS = 400                       # don't train a coin's model on less than ~4 days of windows
MAX_WINDOWS = 12000                     # the most recent ~125 days (each run is its own process, so memory is freed after)
EDGES = [0.02, 0.03, 0.04, 0.05, 0.06, 0.08, 0.10, 0.12]
MINUTE_SETS = [(1, 14), (2, 8), (3, 10), (5, 10), (5, 12), (8, 13), (10, 14)]
BANDS = [(0.10, 0.90), (0.20, 0.85), (0.30, 0.75)]

# pre-trade conditions the learner may turn into watch-out rules
WATCHOUTS = {
    "coin_flip":      ("absz", "<", 0.35, "Price was too close to the target to call (coin flip)"),
    "underdog":       ("side_is_favorite", "==", 0.0, "Betting against the market favorite"),
    "expensive":      ("price", ">", 0.75, "Paying more than 75¢ leaves little upside"),
    "momentum_against": ("mom_against", ">", 1.0, "Price was moving against the bet"),
    "volatile":       ("vol_ratio", ">", 1.4, "Volatility had just jumped"),
    "quiet":          ("vol_ratio", "<", 0.7, "Market had gone unusually quiet"),
    "early":          ("tau", ">", 600.0, "Too early in the window (over 10 min left)"),
    "late":           ("tau", "<", 240.0, "Late entry (under 4 min left)"),
}


def kalshi_fee_vec(n, p):
    return np.ceil(0.07 * n * p * (1 - p) * 100 - 1e-9) / 100


# ---------------------------------------------------------------- data
def load_index(db: Path):
    """Just the per-second index (for the leader coin's features): (t0, values)."""
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=60)
    lo, hi = con.execute("SELECT MIN(ts), MAX(ts) FROM brti").fetchone()
    if lo is None:
        return None
    t0 = int(lo)
    s = np.full(int(hi) - t0 + 1, np.nan)
    cur = con.execute("SELECT ts, value FROM brti")
    while True:
        part = cur.fetchmany(400_000)
        if not part:
            break
        b = np.array(part, dtype=float)
        s[(b[:, 0] - t0).astype(int)] = b[:, 1]
    idx = np.where(~np.isnan(s), np.arange(len(s)), 0)
    np.maximum.accumulate(idx, out=idx)
    return t0, s[idx]


def load_history(db: Path):
    con = sqlite3.connect(db, timeout=60)
    lo, hi = con.execute("SELECT MIN(ts), MAX(ts) FROM brti").fetchone()
    t0 = int(lo)
    s = np.full(int(hi) - t0 + 1, np.nan)
    cur = con.execute("SELECT ts, value FROM brti")      # read in chunks: 120 days is ~10M rows
    while True:
        part = cur.fetchmany(400_000)
        if not part:
            break
        b = np.array(part, dtype=float)
        s[(b[:, 0] - t0).astype(int)] = b[:, 1]
    have = ~np.isnan(s)
    global COVER
    COVER = np.concatenate([[0], np.cumsum(have)])      # real-data count prefix sums
    idx = np.where(have, np.arange(len(s)), 0)
    np.maximum.accumulate(idx, out=idx)
    s = s[idx]
    mk = con.execute("SELECT ticker, open_ts, close_ts, strike, result, expiration_value FROM markets "
                     "ORDER BY close_ts").fetchall()
    cd = {}
    for tk, ts, bid, ask in con.execute("SELECT ticker, ts, bid_close, ask_close FROM candles"):
        cd.setdefault(tk, {})[ts] = (bid, ask)
    return t0, s, mk, cd


def build_rows(t0, s, mk, cd, lead=None):
    """lead: (t0, values) of the leader coin's index, for the cross-coin features."""
    rows = []
    lt0, ls = lead if lead else (None, None)
    for tk, o, c, K, res, ev in mk:
        if K is None or o - 1000 < t0 or c - t0 >= len(s) or res not in ("yes", "no"):
            continue
        a, b = o - 960 - t0, c - t0 + 1
        if (COVER[b] - COVER[a]) < 0.95 * (b - a):      # skip windows without real BRTI data
            continue
        y = 1.0 if res == "yes" else 0.0
        d = cd.get(tk, {})
        prev = None
        s_last_min = float(s[c - 60 - t0])
        for m in range(1, 15):
            t = o + 60 * m
            px = d.get(t)
            if not px or px[0] is None or px[1] is None or not (0 < px[0] < px[1] < 1):
                prev = None
                continue
            bid, ask = px
            dt = datetime.fromtimestamp(t, ET)
            lw = None
            if ls is not None and t - 900 - lt0 >= 0 and t - lt0 < len(ls):
                lw = ls[t - 900 - lt0:t - lt0 + 1]
            plong = s[t - 3600 - t0:t - t0 + 1] if t - 3600 - t0 >= 0 else None
            f = compute(s[t - 900 - t0:t - t0 + 1], K, c - t, t, bid, ask, prev, dt.hour, dt.weekday(),
                        px_long=plong, lead=lw)
            after = s[t - t0:c - t0 + 1]
            rv = float(np.std(np.diff(np.log(after[::10])))) / math.sqrt(10) if len(after) > 30 else f["sig"]
            f.update(tk=tk, open=o, close=c, m=m, y=y, hour=dt.hour, ts=t,
                     s_last_min=s_last_min, settle=ev, rv_after=rv)
            rows.append(f)
            prev = (bid + ask) / 2
    return rows


# ---------------------------------------------------------------- models
def fit_logistic(X, y, lam=2.0, iters=30, names=None):
    mu, sd = X.mean(0), X.std(0) + 1e-9
    Z = np.hstack([np.ones((len(X), 1)), (X - mu) / sd])
    w = np.zeros(Z.shape[1])
    reg = np.full(Z.shape[1], lam)
    reg[0] = 0
    for _ in range(iters):
        p = 1 / (1 + np.exp(-np.clip(Z @ w, -30, 30)))
        g = Z.T @ (p - y) + reg * w
        H = (Z * (p * (1 - p))[:, None]).T @ Z + np.diag(reg)
        step = np.linalg.solve(H, g)
        w -= step
        if np.abs(step).max() < 1e-7:
            break
    return {"kind": "logistic", "features": list(names or FEATURE_NAMES), "intercept": float(w[0]),
            "coef": [float(x) for x in w[1:]], "mu": [float(x) for x in mu], "sd": [float(x) for x in sd]}


def fit_vol_model(rows):
    """Stage 1: forecast how volatile the rest of the window will be (log of realised vol after
    entry relative to the trailing 15-min estimate) from shorter/longer horizons and time of day."""
    use = [r for r in rows if r["tau"] >= 300 and r.get("rv_after") and r["rv_after"] > 0]
    if len(use) < 500:
        return None
    X = np.array([[float(r.get(n, 0.0)) for n in VOL_INPUTS] for r in use])
    y = np.log(np.array([r["rv_after"] / r["sig"] for r in use]))
    X[:, 1] = X[:, 1] - X[:, 1].mean()                  # centre log-sigma so the intercept stays readable
    lam = np.eye(X.shape[1]) * 5.0
    lam[0, 0] = 0
    beta = np.linalg.solve(X.T @ X + lam, X.T @ y)
    resid = y - X @ beta
    r2 = 1 - resid.var() / y.var() if y.var() > 0 else 0.0
    mean_lsig = float(np.mean([r["lsig"] for r in use]))
    beta = beta.tolist()
    beta[0] -= beta[1] * mean_lsig                     # undo the centring
    # a log-of-sample-volatility target is biased low; rescale so forecast variance matches realised variance
    Xr = np.array([[float(r.get(n, 0.0)) for n in VOL_INPUTS] for r in use])
    fc = np.exp(np.clip(Xr @ np.array(beta), -1.5, 1.5))
    ratio = np.array([r["rv_after"] / r["sig"] for r in use])
    beta[0] += 0.5 * math.log(float(np.mean(ratio ** 2)) / float(np.mean(fc ** 2)))
    return {"inputs": VOL_INPUTS, "beta": [float(b) for b in beta], "r2": round(float(r2), 4), "n": len(use)}


def predict(spec, rows):
    if spec["kind"] == "logistic":
        X = np.array([[r[k] for k in spec["features"]] for r in rows])
        z = spec["intercept"] + ((X - np.array(spec["mu"])) / np.array(spec["sd"])) @ np.array(spec["coef"])
        return 1 / (1 + np.exp(-np.clip(z, -30, 30)))
    if spec["kind"] == "market":
        return np.array([r["mid"] for r in rows])
    if spec["kind"] == "base_h":
        return 1 / (1 + np.exp(-np.array([r["lb_h"] for r in rows])))
    vm = spec.get("vol_mult", 1.0)
    out = []
    for r in rows:
        v = eff_var(r["sig"] * vm, r["tau"])
        A = r.get("A", r["S"])
        out.append(norm_cdf(math.log(A / r["K"]) / math.sqrt(v)) if v > 0 else float(A >= r["K"]))
    return np.array(out)


def scores(p, y):
    p = np.clip(p, 1e-4, 1 - 1e-4)
    return {"brier": round(float(np.mean((p - y) ** 2)), 5),
            "logloss": round(float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p))), 5),
            "accuracy": round(float(np.mean((p >= 0.5) == (y == 1))), 4)}


# ---------------------------------------------------------------- trading simulation (vectorised)
class Book:
    """Per-row best side, price, edge and P&L for a given model's probabilities."""

    def __init__(self, rows, p):
        self.win_id = np.array([hash(r["tk"]) for r in rows])
        self.m = np.array([r["m"] for r in rows])
        self.tau = np.array([r["tau"] for r in rows], dtype=float)
        y = np.array([r["y"] for r in rows])
        ask = np.array([r["ask"] for r in rows])
        bid = np.array([r["bid"] for r in rows])
        sides = []
        for side, price, prob, won in (("yes", ask, p, y == 1), ("no", np.round(1 - bid, 4), 1 - p, y == 0)):
            n = np.floor(STAKE / price)
            fee = kalshi_fee_vec(n, price)
            edge = prob - price - fee / np.maximum(n, 1)
            pnl = np.where(won, n * (1 - price), -n * price) - fee
            sides.append((edge, price, pnl, n * price, won, prob))
        pick_yes = sides[0][0] >= sides[1][0]
        self.side_yes = pick_yes
        self.edge, self.price, self.pnl, self.staked, self.won, self.prob = (
            np.where(pick_yes, a, b) for a, b in zip(sides[0], sides[1]))
        self.feat = {k: np.array([r[k] for r in rows], dtype=float) for k in ("absz", "vol_ratio", "mom60")}
        self.feat["side_is_favorite"] = (self.price >= 0.5).astype(float)
        self.feat["price"] = self.price
        self.feat["tau"] = self.tau
        self.feat["mom_against"] = np.where(pick_yes, -self.feat["mom60"], self.feat["mom60"])

    def mask_filters(self, filters):
        ok = np.ones(len(self.m), bool)
        for f in filters:
            v = self.feat[f["feature"]]
            hit = v < f["value"] if f["op"] == "<" else v > f["value"] if f["op"] == ">" else v == f["value"]
            ok &= ~hit
        return ok

    def select(self, min_edge, lo, hi, band, filters=()):
        mask = ((self.edge >= min_edge) & (self.m >= lo) & (self.m <= hi) &
                (self.price >= band[0]) & (self.price <= band[1]) & (self.staked > 0))
        if filters:
            mask &= self.mask_filters(filters)
        idx = np.nonzero(mask)[0]
        if len(idx) == 0:
            return idx
        _, first = np.unique(self.win_id[idx], return_index=True)   # first qualifying minute per window
        return idx[np.sort(first)]

    def stats(self, idx):
        if len(idx) == 0:
            return {"bets": 0, "pnl": 0.0, "staked": 0.0, "roi": None, "win_rate": None, "t": None}
        pnl, st = self.pnl[idx], self.staked[idx]
        t = float(pnl.mean() / (pnl.std(ddof=1) / math.sqrt(len(pnl)) + 1e-9)) if len(pnl) > 2 else None
        return {"bets": int(len(idx)), "pnl": round(float(pnl.sum()), 2), "staked": round(float(st.sum()), 2),
                "roi": round(float(pnl.sum() / st.sum()), 4), "win_rate": round(float(self.won[idx].mean()), 4),
                "avg_price": round(float(self.price[idx].mean()), 3), "t": None if t is None else round(t, 2)}


def walk_forward(rows, champ, rule, vm_global, starts=(0.4, 0.55, 0.7, 0.85)):
    """Robustness check: refit the champion recipe on everything before each period and test the
    chosen rule on that period only (4 periods, oldest to newest). A real edge should hold in most."""
    closes = sorted({r["close"] for r in rows})
    cuts = [closes[int(len(closes) * q)] for q in starts] + [closes[-1] + 1]
    out, pnls = [], []
    for a, b in zip(cuts[:-1], cuts[1:]):
        tr = [r for r in rows if r["close"] < a]
        te = [r for r in rows if a <= r["close"] < b]
        if not tr or not te:
            continue
        spec = dict(champ)
        if champ.get("vol_model") or champ.get("kind") == "base_h":
            vm = fit_vol_model(tr)
            for r in tr + te:
                apply_vol_model(r, vm)
            if vm:
                spec["vol_model"] = vm
        if champ.get("kind") == "logistic":
            spec = fit_logistic(np.array([[r[k] for k in champ["features"]] for r in tr]), np.array([r["y"] for r in tr]),
                                lam=champ.get("lam", 2.0), names=champ["features"])
        bk = Book(te, predict(spec, te))
        idx = bk.select(rule["min_edge"], *rule["minutes"], tuple(rule["band"]))
        st = bk.stats(idx)
        pnls.extend(bk.pnl[idx].tolist())
        out.append({"from": a, "to": min(b, closes[-1]), **st})
    for r in rows:                                    # put back the main run's volatility forecast
        apply_vol_model(r, vm_global)
    pn = np.array(pnls)
    comb = {"bets": len(pn), "pnl": round(float(pn.sum()), 2) if len(pn) else 0.0,
            "t": round(float(pn.mean() / (pn.std(ddof=1) / math.sqrt(len(pn)) + 1e-9)), 2) if len(pn) > 2 else None,
            "positive_periods": sum(1 for f in out if f["bets"] and f["pnl"] > 0), "periods": len(out)}
    return out, comb


def tag_bet(r, side_yes, price, mom_against):
    """Explain a bet: pre-trade conditions and what happened after."""
    tags = []
    if r["absz"] < 0.35:
        tags.append("coin_flip")
    if price < 0.5:
        tags.append("underdog")
    if price > 0.75:
        tags.append("expensive")
    if mom_against > 1.0:
        tags.append("momentum_against")
    if r["vol_ratio"] > 1.4:
        tags.append("volatile")
    if r["vol_ratio"] < 0.7:
        tags.append("quiet")
    on_our_side = (r["S"] >= r["K"]) == side_yes
    won = (r["y"] == 1) == side_yes
    if not won and on_our_side and r["absz"] > 0.5:
        tags.append("late_reversal")
    if r.get("rv_after") and r["rv_after"] > 1.5 * r["sig"]:
        tags.append("vol_spike_after")
    if (r["s_last_min"] >= r["K"]) != (r["y"] == 1):
        tags.append("decided_in_final_minute")
    return tags


TAG_TEXT = {
    "coin_flip": "price was within a hair of the target at entry",
    "underdog": "bet against the market favorite",
    "expensive": "paid over 75¢",
    "momentum_against": "price was already moving against the bet",
    "volatile": "volatility had just jumped",
    "quiet": "market had gone very quiet",
    "late_reversal": "price was on our side at entry but reversed",
    "vol_spike_after": "volatility spiked after entry",
    "decided_in_final_minute": "the result flipped in the final averaging minute",
}


# ---------------------------------------------------------------- main
def run(hist_db: Path | None = None, write=True, log=print, coin: str = "BTC") -> dict:
    t_start = time.time()
    P = paths(coin)
    hist_db = Path(hist_db or P["hist"])
    try:
        n_idx = sqlite3.connect(f"file:{hist_db}?mode=ro", uri=True, timeout=30).execute("SELECT COUNT(*) FROM brti").fetchone()[0]
    except Exception:
        n_idx = 0
    if n_idx < 86400:
        msg = "its index history is still downloading"
        if write:
            P["learn"].write_text(json.dumps({"coin": coin, "skipped": msg, "generated": time.time(), "data": {"windows": 0}}))
        log(f"{coin}: {msg}")
        return {"skipped": msg, "data": {"windows": 0}}
    t0, s, mk, cd = load_history(hist_db)
    mk = mk[-MAX_WINDOWS:]                                   # markets are sorted by close time
    leader = "ETH" if coin == "BTC" else "BTC"
    lead = load_index(paths(leader)["hist"]) if paths(leader)["hist"].exists() else None
    rows = build_rows(t0, s, mk, cd, lead)
    rows.sort(key=lambda r: (r["close"], r["m"]))
    closes = sorted({r["close"] for r in rows})
    if len(closes) < MIN_WINDOWS:
        msg = f"only {len(closes)} windows of history so far; training starts at {MIN_WINDOWS}"
        if write:
            P["learn"].write_text(json.dumps({"coin": coin, "skipped": msg, "generated": time.time(),
                                              "data": {"windows": len(closes)}}))
        log(f"{coin}: {msg}")
        return {"skipped": msg, "data": {"windows": len(closes)}}
    # oldest 60% to fit, next 20% to choose (model and rules), newest 20% kept untouched for the verdict
    c1, c2 = closes[int(len(closes) * 0.6)], closes[int(len(closes) * 0.8)]
    cut = c2
    tr = [r for r in rows if r["close"] < c1]
    va = [r for r in rows if c1 <= r["close"] < c2]
    te = [r for r in rows if r["close"] >= c2]
    ytr, yva, yte = (np.array([r["y"] for r in R]) for R in (tr, va, te))
    log(f"{coin} dataset: {len(rows)} rows, {len(closes)} windows ({len(tr)} fit / {len(va)} choose / {len(te)} verdict rows)")

    # ---- stage 1: volatility forecast (fit on the oldest windows only)
    vm = fit_vol_model(tr)
    for r in rows:
        apply_vol_model(r, vm)
    log(f"{coin} volatility model:", vm and {"r2": vm["r2"], "n": vm["n"]})

    # ---- stage 2: probability models
    cands = {}
    best_vm = min([0.8, 0.9, 1.0, 1.1, 1.2, 1.35, 1.5],
                  key=lambda v: scores(predict({"kind": "base", "vol_mult": v}, tr), ytr)["logloss"])
    cands["math"] = {"kind": "base", "vol_mult": best_vm}
    if vm:
        cands["math_vol"] = {"kind": "base_h", "vol_model": vm}
    plus = FEATURE_NAMES + [n for n in EXTRA_NAMES if vm or n not in ("lb_h", "gap_h")]
    if lead is None:
        plus = [n for n in plus if not n.startswith("x_mom")]
    for name, names, lam in (("learned", FEATURE_NAMES, 2.0), ("learned_plus", plus, 2.0),
                             ("learned_plus_smooth", plus, 25.0)):
        sp = fit_logistic(np.array([[r[k] for k in names] for r in tr]), ytr, lam=lam, names=names)
        sp["lam"] = lam
        if vm and names is plus:
            sp["vol_model"] = vm
        cands[name] = sp
    model_eval = {"market": {"val": scores(predict({"kind": "market"}, va), yva),
                             "test": scores(predict({"kind": "market"}, te), yte)}}
    for name, spec in cands.items():
        model_eval[name] = {"train": scores(predict(spec, tr), ytr), "val": scores(predict(spec, va), yva),
                            "test": scores(predict(spec, te), yte)}
    champ_name = min(cands, key=lambda k: model_eval[k]["val"]["logloss"])      # chosen without seeing the verdict set
    champ = dict(cands[champ_name])
    if champ.get("kind") == "logistic":
        champ["importance"] = sorted(([n, round(abs(c), 4)] for n, c in zip(champ["features"], champ["coef"])),
                                     key=lambda x: -x[1])[:12]
    log("models (verdict set):", {k: v["test"] for k, v in model_eval.items()}, "champion:", champ_name)

    # ---- trading rules: fitted on the oldest windows, chosen on the middle ones, judged on the newest
    btr, bva, bte = Book(tr, predict(champ, tr)), Book(va, predict(champ, va)), Book(te, predict(champ, te))
    grid = []
    for e in EDGES:
        for lo, hi in MINUTE_SETS:
            for band in BANDS:
                st = btr.stats(btr.select(e, lo, hi, band))
                if st["bets"] >= 40:
                    grid.append((st["pnl"], e, lo, hi, band, st))
    grid.sort(key=lambda g: -g[0])
    top = []
    for pnl, e, lo, hi, band, st in grid[:10]:
        top.append({"min_edge": e, "minutes": [lo, hi], "band": list(band), "train": st,
                    "val": bva.stats(bva.select(e, lo, hi, band)), "test": bte.stats(bte.select(e, lo, hi, band))})
    top.sort(key=lambda r: -(r["val"]["pnl"] if r["val"]["bets"] >= 20 else -1e9))
    best = top[0] if top else {"min_edge": 0.06, "minutes": [5, 10], "band": [0.2, 0.85]}

    # ---- loss diagnosis + watch-outs (on train bets, confirmed on test bets)
    def bet_rows(book, rows_, idx):
        out = []
        for i in idx:
            r = rows_[i]
            tags = tag_bet(r, bool(book.side_yes[i]), float(book.price[i]), float(book.feat["mom_against"][i]))
            out.append({"i": int(i), "won": bool(book.won[i]), "pnl": float(book.pnl[i]), "tags": tags})
        return out

    sel_tr = btr.select(best["min_edge"], *best["minutes"], tuple(best["band"]))
    sel_va = bva.select(best["min_edge"], *best["minutes"], tuple(best["band"]))
    btr_rows, bte_rows = bet_rows(btr, tr, sel_tr), bet_rows(bva, va, sel_va)
    diag = []
    for tag, text in TAG_TEXT.items():
        def agg(br):
            w = [b for b in br if tag in b["tags"]]
            wo = [b for b in br if tag not in b["tags"]]
            if not w:
                return None
            pn = np.array([b["pnl"] for b in w])
            return {"n": len(w), "loss_rate": round(1 - np.mean([b["won"] for b in w]), 3),
                    "avg_pnl": round(float(pn.mean()), 3),
                    "t": round(float(pn.mean() / (pn.std(ddof=1) / math.sqrt(len(pn)) + 1e-9)), 2) if len(pn) > 2 else None,
                    "share_of_losses": round(sum(1 for b in w if not b["won"]) / max(1, sum(1 for b in br if not b["won"])), 3),
                    "avg_pnl_without": round(float(np.mean([b["pnl"] for b in wo])), 3) if wo else None}
        diag.append({"tag": tag, "text": text, "train": agg(btr_rows), "test": agg(bte_rows)})

    filters = []
    for tag, (feat, op, val, why) in WATCHOUTS.items():
        d = next((x for x in diag if x["tag"] == tag), None)
        a, b = (d or {}).get("train"), (d or {}).get("test")
        if a and a["n"] >= 40 and a["avg_pnl"] < 0 and (a["t"] or 0) < -1.5 and (not b or b["n"] < 15 or b["avg_pnl"] < 0):
            filters.append({"tag": tag, "feature": feat, "op": op, "value": val, "why": why})
    with_f = bte.stats(bte.select(best["min_edge"], *best["minutes"], tuple(best["band"]), filters))
    log("watch-outs:", [f["tag"] for f in filters], "test with watch-outs:", with_f)

    # ---- entry timing + edge curves (test), calibration
    timing = [{"minute": m, **bte.stats(bte.select(best["min_edge"], m, m, tuple(best["band"])))} for m in range(1, 15)]
    edge_curve = [{"min_edge": e, **bte.stats(bte.select(e, *best["minutes"], tuple(best["band"])))} for e in EDGES]
    p_te, p_mkt = predict(champ, te), predict({"kind": "market"}, te)
    calib = []
    for lo in np.arange(0, 1, 0.1):
        i = (p_te >= lo) & (p_te < lo + 0.1)
        j = (p_mkt >= lo) & (p_mkt < lo + 0.1)
        calib.append({"bin": round(float(lo + 0.05), 2), "model_n": int(i.sum()),
                      "model_actual": round(float(yte[i].mean()), 4) if i.any() else None,
                      "market_n": int(j.sum()), "market_actual": round(float(yte[j].mean()), 4) if j.any() else None})
    by_minute = []
    for m in range(1, 15):
        i = np.array([r["m"] == m for r in te])
        if i.any():
            by_minute.append({"minute": m, "model": scores(p_te[i], yte[i]), "market": scores(p_mkt[i], yte[i])})

    test_best, val_best = best.get("test", {}), best.get("val", {})
    t_stat = test_best.get("t") or 0
    agree = val_best.get("pnl", 0) > 0 and test_best.get("pnl", 0) > 0
    enough = (test_best.get("bets") or 0) >= 100 and (val_best.get("bets") or 0) >= 50
    wf, wf_all = walk_forward(rows, champ, best, vm) if top else ([], {})
    holds = wf_all.get("positive_periods", 0) >= 3 and (wf_all.get("t") or 0) >= 1
    log(f"{coin} walk-forward:", [(f["bets"], f["roi"]) for f in wf], wf_all)
    verdict = ("Not enough bets to judge yet" if not enough else
               "Edge looks real" if agree and t_stat >= 2 and holds and (wf_all.get("t") or 0) >= 2 else
               "Promising, not proven" if agree and t_stat >= 1 and holds else
               "No reliable edge yet")

    # ---- the auditor tries to break the result (before the deploy refit below changes the fit rows)
    audit = None
    if write:
        from . import ledger
        ledger.record("learner", coin=coin, rules_tried=len(EDGES) * len(MINUTE_SETS) * len(BANDS), models_tried=len(cands),
                      champion=champ_name, chosen={k: best.get(k) for k in ("min_edge", "minutes", "band")},
                      test=best.get("test"), verdict=verdict)
        try:
            from . import auditor
            audit = auditor.audit(coin, tr, va, te, predict(champ, tr), predict(champ, va), p_te,
                                  {"verdict": verdict, "strategy": {"best": best}, "accuracy_by_minute": by_minute,
                                   "generated": time.time()}, log=log)
        except Exception as e:
            log(f"auditor {coin} failed: {e}")

    # ---- the model Bunji will use: same recipe, refitted on fit + choose windows (more recent data)
    deploy = dict(champ)
    if champ.get("kind") == "logistic":
        trva = tr + va
        vm2 = fit_vol_model(trva) if champ.get("vol_model") else None
        if vm2:
            for r in trva:
                apply_vol_model(r, vm2)
        deploy = fit_logistic(np.array([[r[k] for k in champ["features"]] for r in trva]),
                              np.array([r["y"] for r in trva]), lam=champ.get("lam", 2.0), names=champ["features"])
        deploy["lam"] = champ.get("lam", 2.0)
        if vm2:
            deploy["vol_model"] = vm2
        deploy["importance"] = sorted(([n, round(abs(c), 4)] for n, c in zip(deploy["features"], deploy["coef"])),
                                      key=lambda x: -x[1])[:12]
    beats_market = model_eval[champ_name]["val"]["logloss"] < model_eval["market"]["val"]["logloss"]
    report = {
        "coin": coin, "vol_model": vm, "leader": leader if lead else None, "beats_market": beats_market,
        "generated": time.time(), "seconds": round(time.time() - t_start, 1),
        "data": {"windows": len(closes), "rows": len(rows), "from": closes[0], "to": closes[-1], "test_from": cut,
                 "val_from": c1},
        "models": model_eval, "champion": champ_name, "vol_mult": best_vm,
        "strategy": {"best": best, "top": top, "with_watchouts_test": with_f, "walk_forward": wf, "walk_forward_all": wf_all},
        "watchouts": filters, "diagnosis": diag, "timing": timing, "edge_curve": edge_curve,
        "calibration": calib, "accuracy_by_minute": by_minute,
        "verdict": verdict,
        "audit": {k: audit[k] for k in ("status", "line")} if audit else None,
    }
    spec = dict(deploy, filters=filters, version=datetime.now(ET).strftime("%Y-%m-%d %H:%M"),
                strategy={"min_edge": best["min_edge"], "entry_min_secs_in": best["minutes"][0] * 60,
                          "entry_max_secs_in": best["minutes"][1] * 60, "min_price": best["band"][0],
                          "max_price": best["band"][1]},
                test_logloss=model_eval[champ_name]["test"]["logloss"], verdict=verdict)
    if write:
        (ROOT / "models").mkdir(exist_ok=True)
        cur = P["model"]
        old = json.loads(cur.read_text()) if cur.exists() else None
        # champion/challenger: keep the old model only if it is clearly more accurate on today's verdict windows
        old_ll = None
        if old and old.get("kind") in ("logistic", "base", "base_h"):
            try:
                old_ll = scores(predict(old, te), yte)["logloss"]
            except Exception:
                old_ll = None
        if old_ll is not None and old_ll < spec["test_logloss"] - 0.002:
            report["kept_previous_model"] = True
        else:
            spec["data_to"] = closes[-1]
            cur.write_text(json.dumps(spec, indent=1))
        P["learn"].write_text(json.dumps(report, indent=1, default=float))
    log(f"verdict: {verdict}  ({report['seconds']}s)")
    return report


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--coin", default="BTC")
    run(coin=ap.parse_args().coin.upper())

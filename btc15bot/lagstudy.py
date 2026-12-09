"""Do Kalshi's prices lag the index? (market-structure bot, first job)

Every second Bunji records Kalshi's bid and ask next to the index value it has just received. From those this
study builds Bunji's plain fair value (the index against the strike, with Bunji's volatility reading) and asks how
Kalshi's mid moves around each change in it: a distributed-lag regression of each one-second change in Kalshi's
mid on the fair-value changes from 10 seconds later to 20 seconds earlier. The cumulative share of Kalshi's total
response says how fast it catches up. If nearly all of it lands within a second, a bot that checks once a second
has no lag to use and the idea is closed. If Kalshi moves first, Bunji's index feed is the slow one.

Measured at Bunji's own receive times, which is what Bunji could act on. Writes data/lag_study.json.
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import time
from pathlib import Path

import numpy as np

BEFORE, AFTER = 10, 20          # Kalshi moving up to 10 s before the index change ... responding up to 20 s after
DAYS = 7
TAU = (120, 840)                # skip the first and last two minutes of a window
MID = (0.05, 0.95)              # near 0 or 1 the price barely reacts to anything
OUT = Path("data/lag_study.json")
LAGS = list(range(-BEFORE, AFTER + 1))


def ncdf(x: np.ndarray) -> np.ndarray:
    """Normal CDF (Abramowitz and Stegun 7.1.26, error under 2e-7), no scipy needed."""
    z = np.abs(x) / math.sqrt(2)
    t = 1 / (1 + 0.3275911 * z)
    y = 1 - (((((1.061405429 * t - 1.453152027) * t) + 1.421413741) * t - 0.284496736) * t + 0.254829592) * t * np.exp(-z * z)
    return 0.5 * (1 + np.sign(x) * y)


def fair(S, K, tau, sig, avg=60.0):
    v = np.where(tau >= avg, sig * sig * (tau - avg + avg / 3), sig * sig * np.maximum(tau, 0) ** 3 / (3 * avg * avg))
    with np.errstate(divide="ignore", invalid="ignore"):
        z = np.log(S / K) / np.sqrt(v)
    return ncdf(np.nan_to_num(z, nan=0.0, posinf=9.0, neginf=-9.0))


def accumulate(ts, close, K, bid, ask, S, sig, XtX, Xty, info) -> None:
    """Add one window's seconds to the regression sums."""
    ok = (bid > 0) & (ask > bid) & (ask < 1) & (S > 0) & (sig > 0) & (K > 0)
    ts, close, K, bid, ask, S, sig = (a[ok] for a in (ts, close, K, bid, ask, S, sig))
    n = len(ts)
    if n < BEFORE + AFTER + 5:
        return
    tau = close - ts
    F = fair(S, K, tau, sig)
    M = (bid + ask) / 2
    dF, dM = np.diff(F), np.diff(M)                 # change over (ts[i], ts[i+1]], stamped at i+1
    step = np.diff(ts)
    info["seconds"] += n
    info["mid_changed"] += int((dM != 0).sum())
    rows = []
    for i in range(1 + AFTER, n - BEFORE):          # dM at i (index i-1 in the diff arrays)
        j = i - 1
        if ts[i + BEFORE] - ts[i - 1 - AFTER] != BEFORE + AFTER + 1:
            continue                                # not one unbroken second-by-second stretch
        if not (TAU[0] <= tau[i] <= TAU[1]) or not (MID[0] < M[i - 1] < MID[1]):
            continue
        rows.append(j)
    if not rows:
        return
    rows = np.array(rows)
    # column for lag L: fair-value change L seconds before this Kalshi change (negative L: after it)
    X = np.stack([dF[rows - L] for L in LAGS], axis=1)
    y = dM[rows]
    XtX += X.T @ X
    Xty += X.T @ y
    info["samples"] += len(rows)
    info["windows"] += 1


def study(con, coin: str, since: float) -> dict:
    k = len(LAGS)
    XtX, Xty = np.zeros((k, k)), np.zeros(k)
    info = {"seconds": 0, "mid_changed": 0, "samples": 0, "windows": 0}
    tks = [r[0] for r in con.execute("SELECT DISTINCT ticker FROM quotes WHERE ticker LIKE ? AND ts >= ?",
                                     (f"KX{coin}15M-%", since))]
    for tk in tks:
        rows = con.execute("SELECT ts, close_ts, strike, yes_bid, yes_ask, spot, sigma FROM quotes WHERE ticker = ? "
                           "AND ts >= ? ORDER BY ts", (tk, since)).fetchall()
        if len(rows) < 60:
            continue
        a = np.array([[x if x is not None else np.nan for x in r] for r in rows], float)
        a = a[~np.isnan(a).any(axis=1)]
        if len(a):
            accumulate(*(a[:, c] for c in range(7)), XtX, Xty, info)
    out = {"coin": coin, **info}
    if info["samples"] < 2000:
        out["verdict"] = "Not enough second-by-second data yet"
        return out
    b = np.linalg.solve(XtX + 1e-9 * np.trace(XtX) / k * np.eye(k), Xty)
    total = float(b.sum())
    share = np.cumsum(b) / total if abs(total) > 1e-9 else np.zeros(k)
    at = {L: float(share[LAGS.index(L)]) for L in LAGS}
    def first(x):
        for L in LAGS:
            if at[L] >= x:
                return L
        return None
    before = at[-1]
    out.update({"response": round(total, 3), "before": round(before, 3), "same_second": round(at[0], 3),
                "by_1s": round(at[1], 3), "by_2s": round(at[2], 3), "by_5s": round(at[5], 3), "by_10s": round(at[10], 3),
                "t50": first(0.5), "t90": first(0.9), "coef": [round(float(x), 4) for x in b],
                "mid_change_share": round(info["mid_changed"] / max(info["seconds"], 1), 3)})
    out["verdict"] = verdict(out)
    return out


def verdict(x: dict) -> str:
    if x.get("response") is None:
        return x.get("verdict", "")
    if x["response"] < 0.2:
        return "Kalshi's price barely follows Bunji's fair value second by second: no reading"
    if x["before"] >= 0.3:
        return (f"Kalshi moves first: {x['before']:.0%} of its response comes before Bunji's index shows the move, "
                "so Bunji's feed is the slow one. No lag to use")
    if x["by_1s"] >= 0.8:
        return f"Kalshi catches up within about a second ({x['by_1s']:.0%} of the move): no lag a once-a-second bot could use. Idea closed"
    if x["t50"] is not None and x["t50"] <= 1:
        return (f"Kalshi has most of the move within a second ({x['by_1s']:.0%}); the rest trickles in"
                + (f" over {x['t90']} seconds" if x["t90"] is not None else "") + ". Probably too little left to pay the fee")
    return (f"Kalshi takes about {x['t50']}" + (f" to {x['t90']}" if x['t90'] is not None and x['t90'] != x['t50'] else "") +
            " seconds to catch up, slower than Bunji can see and act (about 1 to 1.5 seconds): worth a closer look")


def run(db: str = "data/btc15.sqlite", coins=("BTC", "ETH", "SOL", "XRP", "DOGE"), days: int = DAYS, out: Path = OUT,
        write: bool = True) -> dict:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    since = time.time() - days * 86400
    try:
        rep = {"generated": time.time(), "days": days, "lags": LAGS, "coins": {c: study(con, c, since) for c in coins}}
    finally:
        con.close()
    if write:
        out.write_text(json.dumps(rep, indent=1))
    return rep


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="data/btc15.sqlite")
    ap.add_argument("--days", type=int, default=DAYS)
    a = ap.parse_args()
    r = run(a.db, days=a.days)
    for c, x in r["coins"].items():
        print(f"{c}: {x.get('verdict')} ({x.get('samples', 0):,} seconds)")

"""Backtest on downloaded history (data/history.sqlite): real Kalshi minute prices + the BRTI index.

    python -m btc15bot.hist_backtest

Honest by construction: settings are chosen on the older 70% of windows ("train") and then
reported on the newest 30% ("test") that played no part in choosing them.
Writes data/hist_report.txt and data/hist_report.json.
"""
from __future__ import annotations

import json
import math
import sqlite3
from collections import defaultdict

import numpy as np

from .strategy import kalshi_fee

STAKE = 10.0
LOOKBACK = 900          # seconds of BRTI used for volatility
VOL_FLOOR = 0.20 / math.sqrt(365 * 24 * 3600)


def norm_cdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def load(db="data/history.sqlite"):
    con = sqlite3.connect(db)
    b = np.array(con.execute("SELECT ts, value FROM brti ORDER BY ts").fetchall(), dtype=float)
    t0 = int(b[0, 0])
    series = np.full(int(b[-1, 0]) - t0 + 1, np.nan)
    series[(b[:, 0] - t0).astype(int)] = b[:, 1]
    # forward-fill gaps of a few seconds
    for i in range(1, len(series)):
        if math.isnan(series[i]):
            series[i] = series[i - 1]
    mk = con.execute("SELECT ticker, open_ts, close_ts, strike, result FROM markets ORDER BY close_ts").fetchall()
    cd = defaultdict(dict)
    for tk, ts, bid, ask in con.execute("SELECT ticker, ts, bid_close, ask_close FROM candles"):
        cd[tk][ts] = (bid, ask)
    return t0, series, mk, cd


def windows(t0, s, mk, cd):
    """One record per (window, minute) with model inputs and market prices."""
    rows, strike_err = [], []
    for tk, o, c, K, res in mk:
        if o - LOOKBACK - 60 < t0 or c - t0 >= len(s) or K is None:
            continue
        own_K = np.nanmean(s[o - 60 - t0:o - t0])          # 60s average before the open
        strike_err.append(abs(own_K - K))
        y = 1.0 if res == "yes" else 0.0
        for m in range(1, 15):
            t = o + 60 * m
            px = cd[tk].get(t)
            if not px or px[0] is None or px[1] is None:
                continue
            bid, ask = px
            if not (0 < bid < ask < 1):
                continue
            seg = s[t - LOOKBACK - t0:t - t0 + 1]
            r10 = np.diff(np.log(seg[::10]))
            sig = max(math.sqrt(np.nanvar(r10) / 10), VOL_FLOOR)
            rows.append({"tk": tk, "close": c, "m": m, "S": s[t - t0], "K": K, "tau": c - t,
                         "sig": sig, "bid": bid, "ask": ask, "y": y})
    return rows, strike_err


def p_model(r, vol_mult=1.0):
    s2 = (r["sig"] * vol_mult) ** 2
    tau, A = r["tau"], 60.0
    var = s2 * (tau - A + A / 3) if tau >= A else s2 * tau ** 3 / (3 * A * A)
    return norm_cdf(math.log(r["S"] / r["K"]) / math.sqrt(var)) if var > 0 else float(r["S"] >= r["K"])


def brier(ps, ys):
    return float(np.mean((np.array(ps) - np.array(ys)) ** 2)) if ps else float("nan")


def simulate(rows, min_edge, m_lo, m_hi, vol_mult, mode="model"):
    """One bet per window at the first minute in [m_lo, m_hi] where the rule fires."""
    done, bets = set(), []
    for r in rows:
        if r["tk"] in done or not (m_lo <= r["m"] <= m_hi):
            continue
        p = p_model(r, vol_mult)
        cands = [("yes", r["ask"], p), ("no", round(1 - r["bid"], 4), 1 - p)]
        if mode == "favorite":
            side = max(cands, key=lambda c: c[1])              # dearer side = market favorite
            cands = [(side[0], side[1], 1.0)]
            min_e = -9
        else:
            min_e = min_edge
        best = None
        for sd, price, prob in cands:
            if not (0.05 <= price <= 0.95):
                continue
            n = int(STAKE // price)
            if n < 1:
                continue
            fee = kalshi_fee(n, price)
            e = prob - price - fee / n
            if e >= min_e and (best is None or e > best[3]):
                best = (sd, price, n, e, fee)
        if best:
            sd, price, n, e, fee = best
            won = (sd == "yes") == (r["y"] == 1.0)
            pnl = (n * (1 - price) if won else -n * price) - fee
            bets.append({"tk": r["tk"], "m": r["m"], "side": sd, "price": price, "pnl": pnl,
                         "staked": n * price, "won": won})
            done.add(r["tk"])
    return bets


def summ(bets):
    if not bets:
        return {"bets": 0}
    st = sum(b["staked"] for b in bets)
    pnl = sum(b["pnl"] for b in bets)
    return {"bets": len(bets), "win_rate": round(sum(b["won"] for b in bets) / len(bets), 3),
            "avg_price": round(sum(b["price"] for b in bets) / len(bets), 3),
            "pnl": round(pnl, 2), "staked": round(st, 2), "return": round(pnl / st, 4) if st else None}


def main():
    t0, s, mk, cd = load()
    rows, serr = windows(t0, s, mk, cd)
    tks = sorted({r["tk"] for r in rows}, key=lambda k: next(r["close"] for r in rows if r["tk"] == k))
    cut = tks[int(len(tks) * 0.7)]
    cut_close = next(r["close"] for r in rows if r["tk"] == cut)
    train = [r for r in rows if r["close"] < cut_close]
    test = [r for r in rows if r["close"] >= cut_close]
    out, lines = {}, []
    P = lines.append
    P(f"Windows: {len(tks)} ({len({r['tk'] for r in train})} train / {len({r['tk'] for r in test})} test)")
    P(f"Price-to-beat check: our BRTI 60s average vs Kalshi's strike, median gap ${np.median(serr):.2f}")
    out["windows"], out["strike_gap_median"] = len(tks), float(np.median(serr))

    # 1. calibrate volatility on train
    best_vm = min([0.6, 0.7, 0.8, 0.9, 1.0, 1.1, 1.25, 1.5, 1.75, 2.0],
                  key=lambda vm: brier([p_model(r, vm) for r in train], [r["y"] for r in train]))
    P(f"Volatility multiplier chosen on train: {best_vm}")
    out["vol_mult"] = best_vm

    # 2. accuracy by minute, test only (lower is better)
    P("\nACCURACY ON TEST (Brier, lower = better)")
    P(f"{'minute':>6} {'n':>5} {'market':>8} {'model':>8} {'winner':>8}")
    acc = []
    for m in range(1, 15):
        rr = [r for r in test if r["m"] == m]
        if not rr:
            continue
        bm = brier([(r["bid"] + r["ask"]) / 2 for r in rr], [r["y"] for r in rr])
        bo = brier([p_model(r, best_vm) for r in rr], [r["y"] for r in rr])
        acc.append({"minute": m, "n": len(rr), "market": round(bm, 4), "model": round(bo, 4)})
        P(f"{m:>6} {len(rr):>5} {bm:>8.4f} {bo:>8.4f} {'MODEL' if bo < bm else 'market':>8}")
    out["accuracy_by_minute"] = acc

    # 3. entry timing: buy the favorite at each minute (what OTTO-style following does)
    P("\nBUY THE FAVORITE AT MINUTE m ($10 bets, after fees, test)")
    fav = []
    for m in range(1, 15):
        sm = summ(simulate(test, 0, m, m, best_vm, mode="favorite"))
        fav.append({"minute": m, **sm})
        P(f"  min {m:>2}: {sm}")
    out["favorite_by_minute"] = fav

    # 4. model-edge strategy: choose settings on train, report on test
    grid = []
    for e in [0.02, 0.03, 0.04, 0.06, 0.08, 0.10, 0.12]:
        for lo, hi in [(1, 4), (2, 6), (3, 8), (5, 10), (8, 12), (10, 14), (1, 14)]:
            tr = summ(simulate(train, e, lo, hi, best_vm))
            if tr["bets"] >= 30:
                grid.append((tr["pnl"], e, lo, hi, tr))
    grid.sort(reverse=True)
    P("\nMODEL-EDGE STRATEGY: top settings on TRAIN, then their TEST result")
    top = []
    for pnl, e, lo, hi, tr in grid[:5]:
        te = summ(simulate(test, e, lo, hi, best_vm))
        top.append({"min_edge": e, "minutes": [lo, hi], "train": tr, "test": te})
        P(f"  edge>={e:.2f} min {lo}-{hi}: train {tr['pnl']:+.2f} ({tr['bets']} bets) | TEST {te.get('pnl', 0):+.2f} "
          f"({te['bets']} bets, win {te.get('win_rate')}, return {te.get('return')})")
    out["strategy"] = top
    open("data/hist_report.txt", "w").write("\n".join(lines) + "\n")
    json.dump(out, open("data/hist_report.json", "w"), indent=1)
    print("\n".join(lines))


if __name__ == "__main__":
    main()

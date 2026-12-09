"""Resting-order (maker) research on real Kalshi trades.

Taker bets pay the ask plus a fee. A resting bid pays no fee on this series and buys at a lower
price, but it only fills when someone sells into it, which tends to happen when the price is
moving against you. This simulates that honestly using Kalshi's per-second trade record:

* At minute m the bot posts ONE resting order on the side its model favors, at price P.
* It fills only if a later trade goes THROUGH P (strictly better for the seller), so queue
  position can't flatter the result. Orders are cancelled 60 s before the close.
* No fee on fills (quadratic series: maker fees are zero).

    python -m btc15bot.maker   -> data/maker_report.json
"""
from __future__ import annotations

import json
import math
import sqlite3
from pathlib import Path

import numpy as np

from . import learner
from .coins import COINS, paths
from .features import apply_vol_model, eff_var, logit, norm_cdf

ROOT = Path(__file__).resolve().parents[1]


def load_tsec(db: Path):
    con = sqlite3.connect(db)
    out = {}
    for tk, ts, bmin, bmax, bvol, smin, smax, svol in con.execute("SELECT * FROM tsec"):
        out.setdefault(tk, {})[ts] = (bmax, smin)
    return out


def simulate(rows, probs, tsec, rule):
    """rule: dict(kind, m_lo, m_hi, edge, offset). Returns list of fills."""
    fills, posted, seen = [], 0, set()
    for r, p in zip(rows, probs):
        tk = r["tk"]
        if tk in seen or tk not in tsec or not (rule["m_lo"] <= r["m"] <= rule["m_hi"]):
            continue
        bid, ask = r["bid"], r["ask"]
        side_yes = p >= 0.5 if rule.get("follow") == "model" else (r["mid"] >= 0.5)
        prob = p if side_yes else 1 - p
        if side_yes:
            best_buy, best_sell = bid, ask                 # our side's bid/ask in YES terms
        else:
            best_buy, best_sell = round(1 - ask, 4), round(1 - bid, 4)
        if rule["kind"] == "join":
            P = best_buy
        elif rule["kind"] == "improve":
            P = round(best_buy + 0.01, 2)
        else:                                               # fair value minus margin
            P = math.floor((prob - rule["edge"]) * 100) / 100
        P = min(P, round(best_sell - 0.01, 2))
        if P <= 0.02 or prob - P < rule["edge"]:
            continue
        seen.add(tk)
        posted += 1
        t0, t_end = r["ts"] + 1, r["close"] - 60
        filled_at = None
        d = tsec[tk]
        for t in range(t0, t_end + 1):
            x = d.get(t)
            if not x:
                continue
            bmax, smin = x
            if side_yes and smin is not None and smin < P:            # someone sold YES below our bid
                filled_at = t
                break
            if not side_yes and bmax is not None and bmax > 1 - P:     # someone bought YES above our NO-bid
                filled_at = t
                break
        if filled_at is None:
            continue
        won = (r["y"] == 1) == side_yes
        n = math.floor(10 / P)
        fills.append({"tk": tk, "m": r["m"], "P": P, "prob": prob, "won": won,
                      "pnl": n * (1 - P) if won else -n * P, "staked": n * P, "wait": filled_at - r["ts"]})
    return fills, posted


def simulate_reprice(rows, probs, tsec, s, t0, rule):
    """Like simulate(), but the bid follows Bunji's fair value second by second (what the live bot
    now does): it is lowered as soon as fair value falls, raised when fair value rises 2c+, and
    pulled once no bid keeps `keep` of edge. Fair value between minute snapshots moves with the
    index: logit(p_t) = logit(p_minute) + [logit(base_t) - logit(base_minute)]."""
    edge, keep, every = rule["edge"], rule.get("keep", 0.015), rule.get("every", 3)
    by_tk: dict = {}
    for r, p in zip(rows, probs):
        by_tk.setdefault(r["tk"], []).append((r, p))
    fills, posted, pulled, moves = [], 0, 0, 0
    for tk, rp in by_tk.items():
        d = tsec.get(tk)
        if d is None:
            continue
        rp.sort(key=lambda x: x[0]["m"])
        start = None
        for r, p in rp:
            if not (rule["m_lo"] <= r["m"] <= rule["m_hi"]):
                continue
            side_yes = p >= 0.5
            prob = p if side_yes else 1 - p
            best_sell = r["ask"] if side_yes else round(1 - r["bid"], 4)
            P = min(math.floor((prob - edge) * 100) / 100, round(best_sell - 0.01, 2))
            if P > 0.02 and prob - P >= edge:
                start = (r, p, side_yes, P)
                break
        if start is None:
            continue
        r0, p0, side_yes, P = start
        posted += 1
        K, close, o = r0["K"], r0["close"], r0["open"]
        snaps = {r["m"]: (r, p) for r, p in rp}
        cur_r, cur_p = r0, p0
        last_px, filled_at, P_fill = r0["ts"], None, None
        for t in range(r0["ts"] + 1, close - 60 + 1):
            m = (t - o) // 60
            if m in snaps and snaps[m][0]["ts"] <= t:
                cur_r, cur_p = snaps[m]
            x = d.get(t)
            if x:
                bmax, smin = x
                if (side_yes and smin is not None and smin < P) or (not side_yes and bmax is not None and bmax > 1 - P):
                    filled_at, P_fill = t, P
                    break
            if t - last_px < every:
                continue
            last_px = t
            i = t - t0
            if i < 0 or i >= len(s):
                continue
            v = eff_var(cur_r["sig"], close - t)
            if v <= 0:
                continue
            lb_t = logit(norm_cdf(math.log(float(s[i]) / K) / math.sqrt(v)))
            pt = 1 / (1 + math.exp(-max(min(logit(cur_p) + lb_t - cur_r["lb"], 30), -30)))
            prob = pt if side_yes else 1 - pt
            best_sell = cur_r["ask"] if side_yes else round(1 - cur_r["bid"], 4)
            target = min(math.floor((prob - edge) * 100) / 100, round(best_sell - 0.01, 2))
            lower = prob - P < edge - 0.01 or target <= P - 0.02
            if not lower and target < P + 0.02:
                continue
            if target < 0.05 or prob - target < keep:
                pulled += 1
                break
            if abs(target - P) >= 0.005:
                P = round(target, 2)
                moves += 1
        if filled_at is None:
            continue
        won = (r0["y"] == 1) == side_yes
        n = math.floor(10 / P_fill)
        fills.append({"tk": tk, "m": r0["m"], "P": P_fill, "prob": p0 if side_yes else 1 - p0, "won": won,
                      "pnl": n * (1 - P_fill) if won else -n * P_fill, "staked": n * P_fill, "wait": filled_at - r0["ts"]})
    return fills, posted


def stats(fills, posted):
    if not fills:
        return {"fills": 0, "posted": posted, "fill_rate": 0, "roi": None, "win_rate": None, "pnl": 0, "t": None}
    pnl = np.array([f["pnl"] for f in fills])
    st = sum(f["staked"] for f in fills)
    t = float(pnl.mean() / (pnl.std(ddof=1) / math.sqrt(len(pnl)) + 1e-9)) if len(pnl) > 2 else None
    return {"fills": len(fills), "posted": posted, "fill_rate": round(len(fills) / max(posted, 1), 3),
            "pnl": round(float(pnl.sum()), 2), "staked": round(st, 2), "roi": round(float(pnl.sum()) / st, 4),
            "win_rate": round(float(np.mean([f["won"] for f in fills])), 3), "avg_price": round(float(np.mean([f["P"] for f in fills])), 3),
            "avg_wait_s": round(float(np.mean([f["wait"] for f in fills])), 0), "t": None if t is None else round(t, 2)}


def run(hist_db=None, tsec_db=ROOT / "data" / "tsec.sqlite", write=True, log=print, coin: str = "BTC"):
    P_ = paths(coin)
    hist_db = Path(hist_db or P_["hist"])
    prefix = COINS[coin]["series"] + "-"
    tsec = {k: v for k, v in load_tsec(tsec_db).items() if k.startswith(prefix)} if Path(tsec_db).exists() else {}
    mk = []
    if len(tsec) >= 20:
        t0, s, mk, cd = learner.load_history(hist_db)
        mk = [m for m in mk if m[0] in tsec]
    if len(mk) < 20:
        rep = {"coin": coin, "windows": len(mk), "rows": [], "summary": f"Waiting for {coin} trade history "
               f"({len(mk)} windows so far).", "verified": False}
        if write:
            P_["maker"].write_text(json.dumps(rep))
        return rep
    leader = "ETH" if coin == "BTC" else "BTC"
    lead = learner.load_index(paths(leader)["hist"]) if paths(leader)["hist"].exists() else None
    rows = learner.build_rows(t0, s, mk, cd, lead)
    rows.sort(key=lambda r: (r["close"], r["m"]))
    spec = json.loads(P_["model"].read_text()) if P_["model"].exists() else {"kind": "base", "vol_mult": 1.0}
    for r in rows:
        apply_vol_model(r, spec.get("vol_model"))
    probs = learner.predict(spec, rows)
    closes = sorted({r["close"] for r in rows})
    cut = closes[int(len(closes) * 0.6)] if closes else 0
    tr_i = [i for i, r in enumerate(rows) if r["close"] < cut]
    te_i = [i for i, r in enumerate(rows) if r["close"] >= cut]
    R = lambda idx: [rows[i] for i in idx]
    P = lambda idx: [probs[i] for i in idx]
    rules = []
    for kind in ("join", "improve", "fair"):
        for edge in (0.0, 0.02, 0.04, 0.06):
            for lo, hi in ((1, 5), (3, 8), (5, 10), (8, 12), (1, 12)):
                for follow in ("model", "market"):
                    rules.append({"kind": kind, "edge": edge, "m_lo": lo, "m_hi": hi, "follow": follow})
    res = []
    for rule in rules:
        a = stats(*simulate(R(tr_i), P(tr_i), tsec, rule))
        if a["fills"] >= 25:
            res.append((a["pnl"], rule, a))
    res.sort(key=lambda x: -x[0])
    out, seen = [], set()
    for _, rule, a in res[:20]:
        b = stats(*simulate(R(te_i), P(te_i), tsec, rule))
        key = (a["fills"], a["pnl"], b["fills"], b["pnl"])   # e.g. "improve" == "join" when the spread is 1c
        if key in seen:
            continue
        seen.add(key)
        name = {"join": "Join the bid", "improve": "Bid 1¢ above the best bid", "fair": "Bid below fair value"}[rule["kind"]]
        out.append({"rule": f"{name}, {'model' if rule['follow'] == 'model' else 'market'} side, min {rule['m_lo']}–{rule['m_hi']}, "
                            f"edge ≥ {int(rule['edge']*100)} pts", "spec": rule, "train": a, "test": b,
                    "fills": b["fills"], "fill_rate": b["fill_rate"], "roi": b["roi"], "win_rate": b["win_rate"], "t": b["t"]})
    base = {f: stats(*simulate(rows, probs, tsec, {"kind": "join", "edge": 0.0, "m_lo": 3, "m_hi": 8, "follow": f})) for f in ("model", "market")}
    try:
        cfg = json.loads((ROOT / "config.json").read_text())
    except Exception:
        cfg = {}
    live_rule = {"kind": "fair", "edge": cfg.get("maker_edge", 0.04), "m_lo": cfg.get("maker_min_minute", 1),
                 "m_hi": cfg.get("maker_max_minute", 5), "follow": "model",
                 "keep": cfg.get("maker_keep_edge", 0.015), "every": cfg.get("maker_reprice_secs", 3)}
    repricing = cfg.get("maker_reprice", True)

    def judge(sim, rule, label):
        a = stats(*sim(rows, probs, tsec, s, t0, rule) if sim is simulate_reprice else sim(rows, probs, tsec, rule))
        o = stats(*sim(R(tr_i), P(tr_i), tsec, s, t0, rule) if sim is simulate_reprice else sim(R(tr_i), P(tr_i), tsec, rule))
        n = stats(*sim(R(te_i), P(te_i), tsec, s, t0, rule) if sim is simulate_reprice else sim(R(te_i), P(te_i), tsec, rule))
        return {"rule": label, "spec": rule, "train": o, "test": n, "all": a, "fills": a["fills"], "fill_rate": a["fill_rate"],
                "roi": a["roi"], "win_rate": a["win_rate"], "t": a["t"]}

    e, lo, hi = int(live_rule["edge"] * 100), live_rule["m_lo"], live_rule["m_hi"]
    moving = judge(simulate_reprice, live_rule, f"Bunji's rule: bid {e} pts below fair value, minutes {lo}–{hi}, moved as fair value moves")
    fixed = judge(simulate, live_rule, f"Same bid, left in place (the old way)")
    variants = []
    for ed in (0.03, 0.06):
        for kp in (0.01, 0.025):
            rr = dict(live_rule, edge=ed, keep=kp)
            variants.append(judge(simulate_reprice, rr, f"Moving bid, {int(ed*100)} pts below fair, pull under {kp*100:.1f} pts"))
    current = moving if repricing else fixed
    cur_all, cur_old, cur_new = current["all"], current["train"], current["test"]
    good = (cur_all["t"] or 0) >= 2 and cur_all["pnl"] > 0 and (cur_new["roi"] or 0) > 0
    summary = (f"{len(closes)} {coin} windows of second-by-second Kalshi trades. Bunji's resting bid "
               f"{'(moved with fair value) ' if repricing else ''}filled {cur_all['fills']} times "
               f"({(cur_all['fill_rate'] or 0)*100:.0f}% of orders) and returned {(cur_all['roi'] or 0)*100:+.1f}% with no fees "
               f"(older {(cur_old['roi'] or 0)*100:+.1f}%, newer {(cur_new['roi'] or 0)*100:+.1f}%; t-score {cur_all['t']}). "
               f"Left in place it returned {(fixed['all']['roi'] or 0)*100:+.1f}%; simply joining the best bid returned "
               f"{(base['model']['roi'] or 0)*100:+.1f}%. "
               + ("This looks like a real edge." if good else "Not proven yet (a t-score of 2+ is needed); Bunji keeps paper-trading it live."))
    rows_out = [current] + ([fixed] if repricing else [moving]) + sorted(variants, key=lambda v: -(v["all"]["pnl"] or 0))[:2] + out[:4]
    rep = {"coin": coin, "windows": len(closes), "rows": rows_out, "current": current, "fixed": fixed, "moving": moving,
           "baseline": base, "summary": summary, "verified": bool(good)}
    if write:
        P_["maker"].write_text(json.dumps(rep, indent=1, default=float))
    log(summary)
    return rep


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--coin", default="BTC")
    run(coin=ap.parse_args().coin.upper())

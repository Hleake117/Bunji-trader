"""News and events specialist, Phase 2 test on history.

Two questions, per coin: (1) are 15-minute windows near scheduled US releases (jobs, CPI, PPI, Fed) wilder
than the same time slot on other weekdays, and (2) did Bunji do worse in them, out of sample? If standing aside
would have raised return in most periods, the news bot earns a stand-aside veto. Run:
    python -m btc15bot.event_test            (all coins)    --coin BTC (one)
Writes data/event_test.json.
"""
from __future__ import annotations

import argparse
import json
import math
import time
from datetime import datetime
from pathlib import Path

import numpy as np

from . import learner, research
from .coins import ORDER, paths
from .newsfeed import NY, builtin_calendar, event_near

OUT = Path("data/event_test.json")


def window_vol(t0, s, mk):
    """Realised move inside each window: root sum of squared 10-second log returns."""
    out = {}
    for tk, o, c, K, res, ev in mk:
        a, b = int(o) - t0, int(c) - t0
        if a < 0 or b + 1 >= len(learner.COVER) or (learner.COVER[b + 1] - learner.COVER[a]) < 0.95 * (b - a):
            continue
        seg = s[a:b + 1:10]
        out[tk] = (int(o), int(c), float(np.sqrt(np.sum(np.diff(np.log(seg)) ** 2))))
    return out


def vol_test(vols, events):
    """Each event window against the same time slot on other weekdays within 30 days."""
    by_slot = {}
    for tk, (o, c, rv) in vols.items():
        d = datetime.fromtimestamp(o, NY)
        by_slot.setdefault((d.hour, d.minute), []).append((o, rv, d.weekday() < 5))
    ratios, detail = [], []
    for tk, (o, c, rv) in vols.items():
        ev = event_near(events, o, c)
        if not ev:
            continue
        d = datetime.fromtimestamp(o, NY)
        ctrl = [x for oo, x, wk in by_slot.get((d.hour, d.minute), []) if wk and abs(oo - o) < 30 * 86400
                and oo != o and not event_near(events, oo, oo + 900)]
        if len(ctrl) < 8 or rv <= 0:
            continue
        med = float(np.median(ctrl))
        ratios.append(math.log(rv / med))
        detail.append({"window": tk, "event": ev[1], "ratio": round(rv / med, 2)})
    if not ratios:
        return {"windows": 0}
    r = np.array(ratios)
    t = float(r.mean() / (r.std(ddof=1) / math.sqrt(len(r)))) if len(r) > 2 else None
    by_event = {}
    for x in detail:
        by_event.setdefault(x["event"], []).append(math.log(x["ratio"]))
    return {"windows": len(r), "typical_ratio": round(float(math.exp(np.median(r))), 2),
            "share_wilder": round(float((r > 0).mean()), 3), "t": None if t is None else round(t, 2),
            "by_event": {k: {"windows": len(v), "typical_ratio": round(float(math.exp(np.median(v))), 2)}
                         for k, v in by_event.items()},
            "wildest": sorted(detail, key=lambda x: -x["ratio"])[:5]}


def model_test(rows, report, lead_ok, events):
    """Out-of-sample: Bunji's accuracy against Kalshi's price, and the current rule's bets, in event windows vs not."""
    best = (report.get("strategy") or {}).get("best") or {"min_edge": 0.06, "minutes": [5, 10], "band": [0.2, 0.85]}
    near = {}
    acc = {"event": [[], [], []], "other": [[], [], []]}          # model p, market p, outcome (minute 5 only)
    periods = []
    for a, b, te, p in research.walk_preds(rows, report, lead_ok):
        for r in te:
            if r["tk"] not in near:
                near[r["tk"]] = bool(event_near(events, r["open"], r["close"]))
        flag = np.array([near[r["tk"]] for r in te])
        for i, r in enumerate(te):
            if r["m"] == 5:
                k = "event" if flag[i] else "other"
                acc[k][0].append(p[i]); acc[k][1].append(r["mid"]); acc[k][2].append(r["y"])
        bk = learner.Book(te, p)
        idx = bk.select(best["min_edge"], *best["minutes"], tuple(best["band"]))
        ev_idx, other_idx = idx[flag[idx]], idx[~flag[idx]]
        periods.append({"from": a, "to": b, "all": bk.stats(idx), "event": bk.stats(ev_idx),
                        "without_event": bk.stats(other_idx)})
    out = {"rule": best, "periods": periods}
    for k, (pm, pk, y) in acc.items():
        if len(y) >= 5:
            pm, pk, y = np.array(pm), np.array(pk), np.array(y)
            out[f"accuracy_{k}"] = {"windows": len(y), "bunji": learner.scores(pm, y), "kalshi": learner.scores(pk, y)}
    ev_bets = sum(x["event"]["bets"] for x in periods)
    out["event_bets"] = ev_bets
    out["event_pnl"] = round(sum(x["event"]["pnl"] for x in periods), 2)
    out["stand_aside_helped_periods"] = sum(1 for x in periods if x["event"]["bets"] and x["event"]["pnl"] < 0)
    out["periods_with_event_bets"] = sum(1 for x in periods if x["event"]["bets"])
    return out


def verdict(v, m) -> str:
    if not v.get("windows"):
        return "No event windows in this coin's history yet"
    wild = v["typical_ratio"] >= 1.3 and (v.get("t") or 0) >= 2
    worse = m.get("event_bets", 0) >= 30 and m["stand_aside_helped_periods"] >= 3 and m["event_pnl"] < 0
    if wild and worse:
        return "Event windows are wilder and cost Bunji money: the stand-aside rule has earned a trial"
    if wild:
        return (f"Event windows move {v['typical_ratio']}x more than usual, but there are too few bets in them "
                f"({m.get('event_bets', 0)}) to show they cost Bunji money")
    return "Event windows are not clearly wilder than normal for this coin"


def run(coins=None, log=print) -> dict:
    events = builtin_calendar()
    res = {"generated": time.time(), "coins": {}}
    for coin in coins or ORDER:
        if not paths(coin)["hist"].exists():
            continue
        t = time.time()
        t0, s, mk, rows, report, lead_ok = research.load_coin(coin)
        if not report.get("champion") or len({r["close"] for r in rows}) < learner.MIN_WINDOWS:
            res["coins"][coin] = {"verdict": "Not trained yet"}
            continue
        v = vol_test(window_vol(t0, s, mk), events)
        m = model_test(rows, report, lead_ok, events)
        res["coins"][coin] = {"from": mk[0][2], "to": mk[-1][2], "windows": len(mk), "volatility": v, "bunji": m,
                              "verdict": verdict(v, m), "seconds": round(time.time() - t, 1)}
        log(coin, json.dumps({"vol": {k: v.get(k) for k in ("windows", "typical_ratio", "share_wilder", "t", "by_event")},
                              "event_bets": m["event_bets"], "event_pnl": m["event_pnl"],
                              "acc_event": m.get("accuracy_event"), "acc_other": m.get("accuracy_other"),
                              "verdict": res["coins"][coin]["verdict"]}, default=float))
    return res


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--coin")
    ap.add_argument("--out", default=str(OUT))
    a = ap.parse_args()
    r = run([a.coin.upper()] if a.coin else None)
    Path(a.out).write_text(json.dumps(r, indent=1, default=float))

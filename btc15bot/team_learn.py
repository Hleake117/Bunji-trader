"""The team learns from its graded answers (every 2 hours, in its own process).

Fits the leader's combined model on the oldest 70% of graded windows and checks it on the newest 30%:
  market       Kalshi's price alone                       bunji     Kalshi's price + Bunji's disagreement with it
  full         + futures lead, regime and news inputs     no_X      full without bot X's inputs (is X earning its seat?)
  futures      Kalshi's price + the futures lead only (the futures bot's own paper book)
A model is put to work only if it beats both Kalshi's price and Bunji on the newest windows; otherwise the
team book keeps using Bunji's probability and the futures book stays silent.
    python -m btc15bot.team_learn       writes models/team.json and data/team_learn.json
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import numpy as np

from . import learner
from .desk import team_row

MIN_WINDOWS = 120          # graded windows before any fitting
DEPLOY_WINDOWS = 300       # windows in the check set before a model may be used
MARGIN = 0.0005            # log-loss a model must save to count
FULL = ["lm", "d", "lead", "d_vol", "d_trend", "d_news", "vol", "news"]
SETS = {"market": ["lm"], "bunji": ["lm", "d"], "full": FULL,
        "no_futures": [n for n in FULL if n != "lead"],
        "no_regime": [n for n in FULL if n not in ("d_vol", "d_trend", "vol")],
        "no_news": [n for n in FULL if n not in ("d_news", "news")],
        "futures": ["lm", "lead"]}
BOT_SETS = {"futures": "no_futures", "regime": "no_regime", "news": "no_news"}


def load(path="data/team.sqlite") -> list[dict]:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    q = """SELECT m.ticker, m.minute, m.ts, m.p_up, b.p_up, f.sig2, r.sig1, r.sig2, n.flag, m.y, m.coin
           FROM answers m JOIN answers b ON b.ticker = m.ticker AND b.minute = m.minute AND b.bot = 'bunji'
           LEFT JOIN answers f ON f.ticker = m.ticker AND f.minute = m.minute AND f.bot = 'futures'
           LEFT JOIN answers r ON r.ticker = m.ticker AND r.minute = m.minute AND r.bot = 'regime'
           LEFT JOIN answers n ON n.ticker = m.ticker AND n.minute = m.minute AND n.bot = 'news'
           WHERE m.bot = 'market' AND m.y IS NOT NULL AND b.p_up IS NOT NULL AND m.p_up IS NOT NULL ORDER BY m.ts"""
    rows = []
    for tk, minute, ts, mid, pb, lead, vp, tr, news, y, coin in con.execute(q):
        r = team_row(mid, pb, lead, vp, tr, bool(news))
        r.update(tk=tk, minute=minute, ts=ts, mid=mid, pb=pb, y=y, coin=coin)
        rows.append(r)
    con.close()
    return rows


def ll(p, y) -> float:
    p = np.clip(np.asarray(p, float), 1e-4, 1 - 1e-4)
    return float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p)))


def fit(rows, names):
    return learner.fit_logistic(np.array([[r[k] for k in names] for r in rows]), np.array([r["y"] for r in rows]),
                                lam=2.0, names=names)


def by_direction(te, p_full, main_db="data/btc15.sqlite") -> dict:
    """Check-set log-loss of the team model and of Kalshi's price in falling, rising and flat hours, and a t-score
    for the overall difference with each 15-minute window (all coins) as one unit."""
    from .edge import TrendBook, window_key
    try:
        tb = TrendBook(sqlite3.connect(f"file:{main_db}?mode=ro", uri=True, timeout=30))
    except sqlite3.Error:
        tb = None
    labels, groups, clusters = {}, {}, {}
    for r, pf in zip(te, p_full):
        if r["tk"] not in labels:
            labels[r["tk"]] = (tb.label(r.get("coin") or "BTC", r["ts"] - 60 * r["minute"]) if tb else None) or "unknown"
        y = r["y"]
        lk = -(y * np.log(np.clip(r["mid"], 1e-4, 1 - 1e-4)) + (1 - y) * np.log(1 - np.clip(r["mid"], 1e-4, 1 - 1e-4)))
        lf = -(y * np.log(np.clip(pf, 1e-4, 1 - 1e-4)) + (1 - y) * np.log(1 - np.clip(pf, 1e-4, 1 - 1e-4)))
        g = groups.setdefault(labels[r["tk"]], {"rows": 0, "windows": set(), "kalshi": 0.0, "team": 0.0})
        g["rows"] += 1
        g["windows"].add(r["tk"])
        g["kalshi"] += lk
        g["team"] += lf
        clusters.setdefault(window_key(r["tk"]), []).append(lk - lf)
    out = {k: {"windows": len(g["windows"]), "kalshi": round(g["kalshi"] / g["rows"], 5), "team": round(g["team"] / g["rows"], 5)}
           for k, g in groups.items()}
    m = np.array([np.mean(v) for v in clusters.values()])
    t = float(m.mean() / (m.std(ddof=1) / np.sqrt(len(m)))) if len(m) > 2 and m.std() > 0 else None
    won = sum(1 for k, g in out.items() if k in ("falling", "rising", "flat") and g["windows"] >= 30 and g["team"] < g["kalshi"])
    return {"groups": out, "groups_won": won, "t": None if t is None else round(t, 2)}


def run(path="data/team.sqlite", model_out="models/team.json", report_out="data/team_learn.json", write=True,
        main_db="data/btc15.sqlite", record=True) -> dict:
    rows = load(path)
    windows = list(dict.fromkeys(r["tk"] for r in rows))
    rep = {"generated": time.time(), "rows": len(rows), "windows": len(windows), "team": {"deployed": False},
           "futures": {"deployed": False}, "bots": {}}
    models = {"generated": time.time(), "team": None, "futures": None}
    if len(windows) < MIN_WINDOWS:
        rep["status"] = f"collecting: {len(windows)} graded windows, fitting starts at {MIN_WINDOWS}"
    else:
        cut = set(windows[int(len(windows) * 0.7):])
        tr = [r for r in rows if r["tk"] not in cut]
        te = [r for r in rows if r["tk"] in cut]
        yte = np.array([r["y"] for r in te])
        check = {"kalshi_price": ll([r["mid"] for r in te], yte), "bunji_raw": ll([r["pb"] for r in te], yte)}
        specs = {}
        for name, names in SETS.items():
            specs[name] = fit(tr, names)
            check[name] = ll(learner.predict(specs[name], te), yte)
        rep["check"] = {k: round(v, 5) for k, v in check.items()}
        rep["fit_windows"], rep["check_windows"] = len(windows) - len(cut), len(cut)
        enough = len(cut) >= DEPLOY_WINDOWS
        best_simple = min(check["kalshi_price"], check["bunji_raw"])
        for bot, without in BOT_SETS.items():
            delta = check[without] - check["full"]
            rep["bots"][bot] = {"saves": round(delta * 1000, 2),
                                "verdict": ("not enough data yet" if not enough else "earning its seat" if delta > MARGIN
                                            else "no help yet" if delta <= 0 else "too small to tell")}
        bd = by_direction(te, learner.predict(specs["full"], te), main_db)
        rep["by_direction"] = bd
        steady = bd["groups_won"] >= 2 and (bd["t"] or 0) >= 2
        if enough and check["full"] < best_simple - MARGIN and steady:
            models["team"] = fit(rows, FULL)
            rep["team"] = {"deployed": True, "why": "beats Kalshi's price and Bunji on the newest windows, in at least 2 of "
                                                    "falling, rising and flat hours, with t >= 2"}
        else:
            rep["team"] = {"deployed": False, "why": "not enough graded windows yet" if not enough else
                           "does not beat both Kalshi's price and Bunji yet" if check["full"] >= best_simple - MARGIN else
                           f"better overall, but it wins in only {bd['groups_won']} of falling, rising and flat hours "
                           f"(t = {bd['t']}); it may have learned one day's mood"}
        if enough and check["futures"] < check["kalshi_price"] - MARGIN:
            models["futures"] = fit(rows, SETS["futures"])
            rep["futures"] = {"deployed": True, "why": "the lead improves on Kalshi's price on the newest windows"}
        else:
            rep["futures"] = {"deployed": False, "why": "not enough graded windows yet" if not enough else
                              "the lead does not improve on Kalshi's price yet, so its book stays silent"}
        rep["status"] = "fitted" + (", team model in use" if models["team"] else "") + (", futures tilt in use" if models["futures"] else "")
    if write and record:
        from . import ledger
        ledger.record("team_learn", models_tried=len(SETS), windows=rep["windows"],
                      deployed={"team": bool(models["team"]), "futures": bool(models["futures"])})
    if write:
        Path(model_out).parent.mkdir(exist_ok=True)
        Path(model_out).write_text(json.dumps(models, indent=1))
        Path(report_out).write_text(json.dumps(rep, indent=1, default=float))
    return rep


if __name__ == "__main__":
    r = run()
    print(r.get("status"), json.dumps(r.get("check", {})), json.dumps(r.get("bots", {})))

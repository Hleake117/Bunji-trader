"""The decision rule for Dec 14-18, written down before the results (see the Bunji bot team plan doc).

Judged: forward-test bets placed from Dec 5, 2026, 12:00 AM ET onward (one set of settings).
  Pass          low end of the 95% range for edge per contract above zero, AND Bunji beats Kalshi's price with
                t >= 3, AND the auditor has not rejected the coin. Bets in the same 15 minutes count as one.
  Fail          high end of the 95% range for edge below 1 cent per contract.
  Inconclusive  anything else: keep paper trading.
Bunji trades on paper only; a Pass is evidence for the owner to review, never a switch to real money.
    python -m btc15bot.gate        writes data/gate.json (Bunji runs it every 30 minutes)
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

from .coins import COINS, ORDER
from .edge import edge_stats, window_key

ET = ZoneInfo("America/New_York")
START = datetime(2026, 12, 5, tzinfo=ET).timestamp()
DECIDE_FROM = datetime(2026, 12, 14, tzinfo=ET).timestamp()
OUT = Path("data/gate.json")
MIN_BETS = 30


def skill(team_con, since: float, coin: str | None = None) -> dict:
    """Bunji's log-loss against Kalshi's price, per answer, with windows (all coins in the same 15 minutes) as units."""
    q = ("SELECT b.ticker, b.p_up, m.p_up, b.y FROM answers b JOIN answers m ON m.ticker = b.ticker AND m.minute = b.minute "
         "AND m.bot = 'market' WHERE b.bot = 'bunji' AND b.y IS NOT NULL AND b.ts >= ?" + (" AND b.coin = ?" if coin else ""))
    rows = team_con.execute(q, (since, coin) if coin else (since,)).fetchall()
    if len(rows) < 30:
        return {"answers": len(rows)}
    tk = [r[0] for r in rows]
    pb, pm, y = (np.clip(np.array([r[i] for r in rows], float), 1e-4, 1 - 1e-4) for i in (1, 2, 3))
    y = np.round(y)
    ll = lambda p: -(y * np.log(p) + (1 - y) * np.log(1 - p))
    d = ll(pm) - ll(pb)
    cl = {}
    for k, v in zip(tk, d):
        cl.setdefault(window_key(k), []).append(v)
    means = np.array([np.mean(v) for v in cl.values()])
    t = float(means.mean() / (means.std(ddof=1) / math.sqrt(len(means)))) if len(means) > 2 and means.std() > 0 else None
    return {"answers": len(rows), "windows": len(means), "skill": round(float(d.mean()) * 1000, 2),
            "t": None if t is None else round(t, 2)}


def verdict(es: dict, sk: dict, audit_status: str | None) -> tuple[str, str]:
    if (es.get("bets") or 0) < MIN_BETS or es.get("edge_lo") is None:
        return "collecting", f"{es.get('bets') or 0} judged bets so far; the rule needs at least {MIN_BETS} to read anything"
    if es["edge_hi"] < 1.0:
        return "fail", f"edge is below 1¢ per contract even at the top of its range ({es['edge_hi']:+.1f}¢)"
    ok_edge = es["edge_lo"] > 0
    ok_skill = (sk.get("t") or 0) >= 3
    ok_audit = audit_status not in ("not_shown", "check_data")
    if ok_edge and ok_skill and ok_audit:
        return "pass", "edge above zero across its whole range, Bunji beats Kalshi's price with t ≥ 3, and the auditor agrees"
    missing = [m for m, ok in (("the edge range still includes zero", ok_edge), ("Bunji's skill against Kalshi is below t = 3", ok_skill),
                               ("the auditor has not seen an edge", ok_audit)) if not ok]
    return "inconclusive", "; ".join(missing)


def detectable(es: dict) -> float | None:
    """The smallest edge per contract (cents) this many bets could confirm (5% one-sided, 80% power)."""
    if es.get("edge_lo") is None:
        return None
    se = (es["edge_hi"] - es["edge_lo"]) / (2 * 1.96)
    return round(2.49 * se, 1)


def run(db="data/btc15.sqlite", team_db="data/team.sqlite", out=OUT, write=True) -> dict:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    tcon = sqlite3.connect(f"file:{team_db}?mode=ro", uri=True, timeout=30) if Path(team_db).exists() else None
    bets = [dict(zip(("ts", "ticker", "side", "price", "contracts", "fee", "pnl"), r)) for r in con.execute(
        "SELECT ts, ticker, side, price, contracts, fee, pnl FROM forward_trades WHERE ts >= ? AND pnl IS NOT NULL", (START,))]
    res = {"generated": time.time(), "start": START, "decide_from": DECIDE_FROM, "coins": {}}
    for coin in [None] + ORDER:
        series = COINS[coin]["series"] if coin else None
        bs = [b for b in bets if coin is None or b["ticker"].startswith(series + "-")]
        es = edge_stats(bs)
        sk = skill(tcon, START, coin) if tcon else {}
        audit = None
        if coin:
            try:
                audit = json.loads(Path(f"data/audit_{coin}.json").read_text()).get("status")
            except (OSError, ValueError):
                audit = None
        v, why = verdict(es, sk, audit if coin else None)
        entry = {"verdict": v, "why": why, "edge": es, "skill": sk, "audit": audit, "detectable_c": detectable(es)}
        if coin:
            res["coins"][coin] = entry
        else:
            res["all"] = entry
    if write:
        Path(out).write_text(json.dumps(res, indent=1, default=float))
    return res


if __name__ == "__main__":
    r = run()
    a = r["all"]
    print(f"gate: {a['verdict']}: {a['why']} (bets {a['edge'].get('bets', 0)}, edge {a['edge'].get('edge_c')}c, "
          f"smallest edge these bets could confirm {a['detectable_c']}c)")

"""Loss investigator (support bot): sorts every settled losing bet by its most likely cause, and checks
whether Bunji is losing more often than its own probabilities said it would.

Causes, checked in this order (the first that fits is the cause):
  data       Data problem: the watchdog held the coin back, or prices were missing for much of the window
  event      Scheduled release nearby: jobs, CPI, PPI or a Fed decision
  bad_fill   Resting bid filled just before the price ran against it (Kalshi's price fell 5c+ within a minute)
  late_flip  Lost in the final minute: the index was on our side 90 seconds before the close
  confident  Bunji too confident at this level: bets at this probability win clearly less often than it said
  luck       A fair bet that didn't come in: none of the above
    python -m btc15bot.losses           writes data/loss_report.json (Bunji runs it every 30 minutes)
"""
from __future__ import annotations

import json
import math
import sqlite3
import time
from pathlib import Path

from .coins import coin_of
from .newsfeed import builtin_calendar, event_near

OUT = Path("data/loss_report.json")
CAUSES = {
    "data": "Data problem during the bet",
    "event": "Scheduled release nearby",
    "bad_fill": "Resting bid filled just before the price ran against it",
    "late_flip": "Lost in the final minute",
    "confident": "Bunji too confident at this level",
    "luck": "Fair bet that didn't come in",
}
PLURAL = {
    "data": "data problems", "event": "near a scheduled release", "bad_fill": "resting bids filled just before the price ran against them",
    "late_flip": "lost in the final minute", "confident": "Bunji too confident", "luck": "fair bets that didn't come in",
}
BOOKS = {"paper": "Paper bets", "forward": "Forward test", "resting": "Resting orders"}


def _ro(path):
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)


def load_bets(con) -> list[dict]:
    """Every settled bet with Bunji's probability for the side it took."""
    out = []
    q = {"paper": "SELECT ts, ticker, side, price, contracts, p_model AS p, pnl, NULL AS fill_ts FROM paper_trades "
                  "WHERE pnl IS NOT NULL AND COALESCE(mode, '') != 'void'",
         "forward": "SELECT ts, ticker, side, price, contracts, p_model AS p, pnl, NULL AS fill_ts FROM forward_trades "
                    "WHERE pnl IS NOT NULL",
         "resting": "SELECT ts, ticker, side, price, contracts, prob AS p, pnl, fill_ts FROM maker_orders "
                    "WHERE status = 'filled' AND pnl IS NOT NULL"}
    for book, sql in q.items():
        for r in con.execute(sql):
            ts, tk, side, price, n, p, pnl, fill = r
            if p is None:
                continue
            out.append({"book": book, "ts": ts, "ticker": tk, "coin": coin_of(tk), "side": side, "price": price,
                        "n": n, "p": float(p), "pnl": float(pnl), "won": pnl > 0, "fill_ts": fill})
    return out


def calibration(bets) -> dict:
    """Per (book, coin, 10-point probability bucket): did bets win as often as Bunji said?"""
    groups = {}
    for b in bets:
        k = (b["book"], b["coin"], min(int(b["p"] * 10), 9))
        groups.setdefault(k, []).append(b)
    out = {}
    for k, g in groups.items():
        n = len(g)
        exp = sum(b["p"] for b in g)
        act = sum(b["won"] for b in g)
        sd = math.sqrt(sum(b["p"] * (1 - b["p"]) for b in g)) or 1.0
        out[k] = {"n": n, "expected_wins": exp, "wins": act, "z": (act - exp) / sd}
    return out


def window_close(tk: str, quotes_close: dict) -> float | None:
    return quotes_close.get(tk)


def classify(b, con, team, events, calib) -> tuple[str, str]:
    tk, coin = b["ticker"], b["coin"]
    row = con.execute("SELECT open_ts, close_ts, strike FROM quotes WHERE ticker = ? LIMIT 1", (tk,)).fetchone()
    if not row:
        r2 = con.execute("SELECT close_ts, strike FROM results WHERE ticker = ?", (tk,)).fetchone()
        row = (r2[0] - 900, r2[0], r2[1]) if r2 else None
    if not row:
        return "luck", "no price record for this window"
    o, c, K = row
    yes = b["side"] == "yes"
    # data: broken inputs while the decision was being made (the minute before a bet, or while a bid rested)
    resting = b["book"] == "resting"
    a, z = (b["ts"], b["fill_ts"] or b["ts"]) if resting else (b["ts"] - 60, b["ts"])
    a = max(a, o)
    if team is not None:
        held = team.execute("SELECT COUNT(*) FROM team_reports WHERE bot = 'watchdog' AND coin = ? AND status = 'stale' "
                            "AND ts BETWEEN ? AND ?", (coin, a - 60, z + 1)).fetchone()[0]
        if held:
            return "data", "the data watchdog flagged this coin's data when the decision was made"
    span = int(z - a)
    seen = con.execute("SELECT COUNT(*) FROM quotes WHERE ticker = ? AND ts BETWEEN ? AND ?", (tk, a, z)).fetchone()[0]
    if span >= 30 and seen < 0.5 * span:
        return "data", (f"prices were missing for {round(100 - 100 * seen / span)}% of the "
                        + ("time the bid was resting" if resting else "minute before the bet"))
    ev = event_near(events, o, c)
    if ev:
        return "event", f"{ev[1]} was due at {time.strftime('%-I:%M %p', time.localtime(ev[0]))}"
    if b["book"] == "resting" and b["fill_ts"]:
        def mid(t):
            q = con.execute("SELECT yes_bid, yes_ask FROM quotes WHERE ticker = ? AND ts BETWEEN ? AND ? ORDER BY ts LIMIT 1",
                            (tk, t, t + 10)).fetchone()
            if not q or q[0] is None or q[1] is None:
                return None
            m = (q[0] + q[1]) / 2
            return m if yes else 1 - m
        m0, m1 = mid(b["fill_ts"]), mid(b["fill_ts"] + 60)
        if m0 is not None and m1 is not None and m0 - m1 >= 0.05:
            return "bad_fill", f"Kalshi's price for our side fell from {m0 * 100:.0f}c to {m1 * 100:.0f}c within a minute of the fill"
    q = con.execute("SELECT spot, strike FROM quotes WHERE ticker = ? AND ts BETWEEN ? AND ? ORDER BY ts DESC LIMIT 1",
                    (tk, c - 100, c - 90)).fetchone()
    if q and q[0] is not None and (q[1] or K) is not None:
        on_side = (q[0] > (q[1] or K)) == yes
        if on_side:
            return "late_flip", "the index was on our side 90 seconds before the close"
    cal = calib.get((b["book"], coin, min(int(b["p"] * 10), 9)))
    if cal and cal["n"] >= 20 and cal["z"] <= -2:
        return "confident", (f"bets Bunji gave {min(int(b['p'] * 10), 9) * 10}-{min(int(b['p'] * 10), 9) * 10 + 10}% "
                             f"won {cal['wins']} of {cal['n']}, it expected {cal['expected_wins']:.0f}")
    return "luck", f"Bunji gave it {b['p'] * 100:.0f}% at {b['price'] * 100:.0f}c; it lost, as about {100 - b['p'] * 100:.0f}% of such bets should"


def run(db="data/btc15.sqlite", team_db="data/team.sqlite", out=OUT, write=True) -> dict:
    con = _ro(db)
    try:
        team = _ro(team_db) if Path(team_db).exists() else None
    except sqlite3.Error:
        team = None
    events = builtin_calendar()
    bets = load_bets(con)
    calib = calibration(bets)
    rows, table = [], {}
    for b in bets:
        if b["won"]:
            continue
        cause, why = classify(b, con, team, events, calib)
        b.update(cause=cause, why=why)
        rows.append(b)
        t = table.setdefault(cause, {"text": CAUSES[cause], "n": 0, "lost": 0.0, "by_book": {}})
        t["n"] += 1
        t["lost"] += -b["pnl"]
        bb = t["by_book"].setdefault(b["book"], {"n": 0, "lost": 0.0})
        bb["n"] += 1
        bb["lost"] += -b["pnl"]
    books = {}
    for book in BOOKS:
        g = [b for b in bets if b["book"] == book]
        if not g:
            continue
        n = len(g)
        exp_loss = sum(1 - b["p"] for b in g)
        mkt_loss = sum(1 - b["price"] for b in g)
        losses = sum(not b["won"] for b in g)
        sd = math.sqrt(sum(b["p"] * (1 - b["p"]) for b in g)) or 1.0
        books[book] = {"name": BOOKS[book], "bets": n, "losses": losses, "expected_losses": round(exp_loss, 1),
                       "price_implied_losses": round(mkt_loss, 1), "z": round((exp_loss - losses) / sd, 2),
                       "lost": round(-sum(b["pnl"] for b in g if not b["won"]), 2)}
    for t in table.values():
        t["lost"] = round(t["lost"], 2)
        for bb in t["by_book"].values():
            bb["lost"] = round(bb["lost"], 2)
    order = sorted(table, key=lambda k: -table[k]["lost"])
    total_n = sum(t["n"] for t in table.values())
    parts = [f"{table[k]['n']} {PLURAL[k] if table[k]['n'] != 1 else CAUSES[k][0].lower() + CAUSES[k][1:]}" for k in order[:3]]
    summary = (f"{total_n} losses (${sum(t['lost'] for t in table.values()):.2f}): " + "; ".join(parts) + "."
               if total_n else "No settled losses yet.")
    luck_lines = []
    for b in books.values():
        verdict = ("more than its odds said" if b["z"] <= -2 else "fewer than its odds said" if b["z"] >= 2 else "in line with its odds")
        luck_lines.append(f"{b['name']}: lost {b['losses']} of {b['bets']}; Bunji's own probabilities expected "
                          f"{b['expected_losses']:.0f} and Kalshi's prices {b['price_implied_losses']:.0f} ({verdict})")
    rep = {"generated": time.time(), "summary": summary, "luck": luck_lines, "books": books,
           "causes": {k: table[k] for k in order},
           "latest": [{k: b[k] for k in ("book", "ts", "ticker", "coin", "side", "price", "p", "pnl", "cause", "why")}
                      for b in sorted(rows, key=lambda x: -x["ts"])[:12]]}
    if write:
        Path(out).write_text(json.dumps(rep, indent=1, default=float))
    return rep


if __name__ == "__main__":
    r = run()
    print(r["summary"])
    for x in r["luck"]:
        print(x)

"""Bunji's bot team: the roster the app shows, and one shared store for what the specialists record.

Bunji (the engine) is the leader and the only one that bets. Specialists and support bots report to it.
Bots that are still "recording" gather data for their tests and do not change any bet yet; the data
watchdog is the exception, because holding back on broken data needs no test.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS fut_ticks (sec INTEGER, coin TEXT, src TEXT, mid REAL, last REAL, upd REAL,
  PRIMARY KEY (sec, coin, src)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS headlines (id TEXT PRIMARY KEY, seen REAL, published REAL, source TEXT, title TEXT,
  link TEXT, coins TEXT);
CREATE INDEX IF NOT EXISTS headlines_seen ON headlines(seen);
CREATE TABLE IF NOT EXISTS calendar (ts REAL, name TEXT, kind TEXT, source TEXT, PRIMARY KEY (ts, name));
CREATE TABLE IF NOT EXISTS notices (id TEXT PRIMARY KEY, seen REAL, source TEXT, name TEXT, status TEXT,
  impact TEXT, updated REAL, resolved REAL);
CREATE TABLE IF NOT EXISTS team_reports (ts REAL, bot TEXT, coin TEXT, status TEXT, value REAL, reason TEXT);
CREATE INDEX IF NOT EXISTS team_reports_ts ON team_reports(ts);
"""

# id, name, kind, phase it joins in, its one job
ROSTER = [
    ("leader", "Bunji", "Leader", 0, "Makes every call and places every order"),
    ("price", "Price and volatility", "Specialist", 1, "Where will the index settle? New: do futures move first?"),
    ("volfix", "Volatility fix", "Specialist", 1, "Corrects Bunji's volatility reading by how far prices really moved"),
    ("structure", "Market structure", "Specialist", 1, "Do Kalshi's prices lag the index? Can we fill this price?"),
    ("online", "Online learner", "Learner", 1, "Learns how much to trust each bot from every settled window"),
    ("regime", "Regime", "Specialist", 1, "Is this a time when Bunji's model works?"),
    ("news", "News and events", "Specialist", 1, "Is something about to happen that the numbers can't see?"),
    ("watchdog", "Data watchdog", "Support", 1, "Keeps stale or broken data away from Bunji's decisions"),
    ("auditor", "Auditor", "Support", 2, "Tries to break every claimed edge before it is trusted"),
    ("loss", "Loss investigator", "Support", 2, "Sorts every loss by its cause"),
    ("risk", "Risk manager", "Support", 1, "Holds the limits apart from Bunji: correlated bets, losing streaks"),
]


class TeamStore:
    """data/team.sqlite: futures prices, headlines, the event calendar, exchange notices and every bot report."""

    def __init__(self, path: str | Path = "data/team.sqlite") -> None:
        self.path = Path(path)
        memory = str(path) == ":memory:"
        if not memory:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(":memory:" if memory else str(self.path), timeout=10)
        self.con.row_factory = sqlite3.Row
        if not memory:
            self.con.execute("PRAGMA journal_mode=WAL")
        self.con.executescript(SCHEMA)
        self.con.commit()

    def report(self, bot: str, coin: str, status: str, value: float | None = None, reason: str = "") -> None:
        self.con.execute("INSERT INTO team_reports VALUES (?,?,?,?,?,?)",
                         (time.time(), bot, coin, status, value, reason[:300]))

    def commit(self) -> None:
        self.con.commit()

    def prune(self, keep_days: int = 21) -> None:
        """Deletes old futures ticks and reports outright. No longer called by the engine (Dec 7): the nightly
        archive job (archive.py) moves them into data/archive/ instead, so nothing is lost."""
        cut = time.time() - keep_days * 86400
        self.con.execute("DELETE FROM fut_ticks WHERE sec < ?", (int(cut),))
        self.con.execute("DELETE FROM team_reports WHERE ts < ?", (cut,))
        self.con.commit()

    def size_mb(self) -> float:
        total = 0
        for suffix in ("", "-wal"):
            try:
                total += os.path.getsize(str(self.path) + suffix)
            except OSError:
                pass
        return round(total / 1e6, 1)


def _read(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


AUDIT_WORDS = {"not_shown": "no edge shown", "unclear": "unclear", "holding": "holding up", "check_data": "check the data"}


def snapshot(eng) -> dict:
    """Everything the Team page shows, in one call."""
    now = time.time()
    wd = eng.watchdog.snapshot(now)
    price = eng.futures.snapshot(eng, now)
    news = eng.news.snapshot(now)
    stale = [c for c, x in wd["coins"].items() if x["status"] == "stale"]
    warn = [c for c, x in wd["coins"].items() if x["status"] == "warn"]
    lines = {
        "leader": ("on", f"Deciding alone in {eng.cfg.mode.upper()} mode until a specialist passes its test"),
        "watchdog": ("on" if not stale else "alert",
                     ("Holding back " + ", ".join(stale) + ": " + wd["coins"][stale[0]]["reasons"][0]) if stale else
                     (f"All {len(wd['coins'])} coins healthy" + (f"; minor issues on {', '.join(warn)}" if warn else ""))),
        "price": ("recording" if price["live_sources"] else "waiting",
                  f"Recording futures for the lead test: {price['live_sources']} of {price['total_sources']} sources live"),
        "news": (("on" if eng.cfg.news_stand_aside else "recording" if news["feeds_ok"] else "waiting"),
                 ("Stands Bunji aside near releases. " if eng.cfg.news_stand_aside else "") + news["headline_line"]),
    }
    audits = {c: a for c in eng.coins if (a := _read(f"data/audit_{c}.json"))}
    if audits:
        groups = {}
        for c, a in audits.items():
            groups.setdefault(AUDIT_WORDS.get(a.get("status"), a.get("status")), []).append(c)
        lines["auditor"] = ("on", "; ".join(f"{', '.join(cs)}: {w}" for w, cs in groups.items()))
    losses = _read("data/loss_report.json")
    if losses:
        lines["loss"] = ("on", losses.get("summary", ""))
    evtest = _read("data/event_test.json")
    board = eng.desk.board or {}
    tl = _read("data/team_learn.json") or {}
    graded = board.get("graded_minutes", 0)
    lines["leader"] = ("on", f"Deciding alone in {eng.cfg.mode.upper()} mode; the team book runs alongside on paper "
                       + ("with the team model" if (tl.get("team") or {}).get("deployed") else "(team model not earned yet)"))
    cap = getattr(eng.cfg, "max_same_direction_per_window", 0)
    cc = board.get("coin_corr") or {}
    day0 = now - (now - 5 * 3600) % 86400                      # midnight in New York (UTC-5)
    held_today = sum(1 for ts, _t, _s in eng.risk_held if ts >= day0)
    lines["risk"] = ("on", (f"At most {cap} same-direction bets per window" if cap else "Same-direction limit off")
                     + (f"; held back {held_today} today" if held_today else "")
                     + (f"; the coins' results move together (correlation {cc['rho']:.2f}, so five bets count as "
                        f"{cc['effective']:.1f})" if cc.get("rho") is not None else ""))
    gate = _read("data/gate.json")
    vf = eng.desk.volfix.snapshot()
    vc = vf.get("coins") or {}
    vb = (board.get("bots") or {}).get("volfix") or {}
    lines["volfix"] = ("recording", ("Answering every minute with volatility scaled " +
                                     ", ".join(f"{c} ×{x['scale']:.2f}" for c, x in vc.items()) if vc else
                                     "Measuring how far prices really moved after Bunji's volatility reading")
                       + (f"; the fix has saved {vb['fix_saves']:+.1f} per 1,000 answers so far" if vb.get("fix_saves") is not None else "")
                       + "; its paper book was stopped Dec 8 (answers still graded)")
    ob = board.get("online") or {}
    if ob.get("updates"):
        big = sorted(((k, v) for k, v in (ob.get("weights") or {}).items() if abs(v) >= 0.1), key=lambda kv: -abs(kv[1]))
        lines["online"] = ("recording", f"Learned from {ob['updates']:,} settled windows; "
                           + ("trusts " + ", ".join(f"{k} {v:+.2f}" for k, v in big[:3]) if big else "no bot has earned weight, so it is Kalshi's price")
                           + "; its own paper book only")
    else:
        lines["online"] = ("recording", "Starts at Kalshi's price; learns each bot's weight after every settled window")
    lag = _read("data/lag_study.json")
    if lag:
        lc = lag.get("coins") or {}
        closed = [x for x in lc.values() if "Idea closed" in (x.get("verdict") or "")]
        if lc and len(closed) == len(lc):
            b1 = [x["by_1s"] for x in closed if x.get("by_1s") is not None]
            lines["structure"] = ("on", f"Quote-lag study: Kalshi catches up with the index within about a second on all {len(lc)} coins "
                                        f"({min(b1):.0%}–{max(b1):.0%} of the move), so there is no lag to use. Idea closed")
        else:
            lines["structure"] = ("on", "Quote-lag study: " + "; ".join(f"{c}: {x.get('verdict', '')}" for c, x in lc.items()))
    else:
        lines["structure"] = ("recording", "Quote-lag study runs once a day on the last week of second-by-second prices")
    fr = _read("data/fill_report.json")
    if fr and fr.get("line"):
        st, ln = lines["structure"]
        lines["structure"] = (st, ln + ". Fill check: " + fr["line"])
    lines["regime"] = ("on", "Answering every minute: calm, normal or wild; trending or choppy; and how much to trust Bunji now")
    lines["price"] = (lines["price"][0], lines["price"][1] + (f"; {graded:,} answers graded so far" if graded else ""))
    bots = []
    for bid, name, kind, phase, job in ROSTER:
        status, line = lines.get(bid, ("planned", f"Joins in Phase {phase}"))
        bots.append({"id": bid, "name": name, "kind": kind, "phase": phase, "job": job, "status": status, "line": line})
    ev_short = None
    if evtest:
        ev_short = {"generated": evtest.get("generated"), "coins": {
            c: {"verdict": x.get("verdict"), "vol": {k: (x.get("volatility") or {}).get(k) for k in
                                                     ("windows", "typical_ratio", "share_wilder", "t")},
                "event_bets": (x.get("bunji") or {}).get("event_bets"), "event_pnl": (x.get("bunji") or {}).get("event_pnl"),
                "acc_event": (x.get("bunji") or {}).get("accuracy_event"), "from": x.get("from"), "to": x.get("to")}
            for c, x in (evtest.get("coins") or {}).items()}}
    data = _read("data/data_report.json")
    rp = _read("data/replay_report.json")
    fills = _read("data/fill_report.json")
    ndx = _read("data/ndx_report.json")
    return {"ts": now, "bots": bots, "watchdog": wd, "data": data, "replay": rp, "price": price, "news": news, "audits": audits, "losses": losses,
            "board": board, "team_learn": tl, "uptime": eng.uptime.summary(now), "gate": gate,
            "risk": {"cap": cap, "held_today": held_today, "corr": cc, "streak_halt": getattr(eng.cfg, "live_loss_streak_halt", 0),
                     "stamp": eng.stamps.stamp},
            "event_test": ev_short, "volfix": vf, "lag": lag, "fills": fills, "ndx": ndx,
            "store": {"mb": eng.team_store.size_mb(), "fut_rows": eng.futures.rows_written,
                      "since": eng.status.get("started")}}

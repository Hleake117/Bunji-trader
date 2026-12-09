"""The strategy registry: every strategy's definition, version, author, validation status and evidence.

Statuses (section 9 of the master instructions):
  EXPERIMENTAL      under development; never trades
  VALIDATED         passed historical and out-of-sample tests
  SHADOW            runs on live data and records recommendations, never orders
  PAPER_PRODUCTION  may place paper orders under the risk policy
Only PAPER_PRODUCTION strategies can reach the paper broker. Promotion needs documented evidence that
meets the thresholds in PROMOTION and the owner's typed confirmation. No agent can promote a strategy.
"""
from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import asdict, dataclass, field

STATUSES = ("EXPERIMENTAL", "VALIDATED", "SHADOW", "PAPER_PRODUCTION")
PROMOTE_CONFIRM = "PROMOTE STRATEGY"

# Evidence a strategy needs, all out of sample and after fees, before it can be VALIDATED or traded on paper.
PROMOTION = {"min_bets": 300, "min_ci_low_c": 0.0, "min_periods_positive": 2, "max_pbo": 0.05}


@dataclass
class Strategy:
    id: str
    version: str
    name: str
    author: str
    status: str
    series: list                      # Kalshi series it may trade
    prob_source: str                  # which bot's probability it trusts
    min_minute: int
    max_minute: int
    min_price_c: int
    max_price_c: int
    min_edge_c: float                 # cents per contract after fees
    max_gap: float | None = None      # skip when the model disagrees with the market by more than this
    exit: str = "hold to settlement"
    description: str = ""
    evidence: dict = field(default_factory=dict)   # {"bets", "edge_c", "ci_low_c", "ci_high_c", "periods", "source", ...}

    @property
    def tradable(self) -> bool:
        return self.status == "PAPER_PRODUCTION"

    def evidence_ok(self) -> tuple[bool, list[str]]:
        e, why = self.evidence, []
        if (e.get("bets") or 0) < PROMOTION["min_bets"]:
            why.append(f"{e.get('bets') or 0} out-of-sample bets (needs {PROMOTION['min_bets']})")
        if e.get("ci_low_c") is None or e["ci_low_c"] <= PROMOTION["min_ci_low_c"]:
            why.append("the low end of the 95% edge range is not above zero")
        if (e.get("periods_positive") or 0) < PROMOTION["min_periods_positive"]:
            why.append("not positive in at least two separate test periods")
        if e.get("pbo") is None or e["pbo"] > PROMOTION["max_pbo"]:
            why.append("probability of backtest overfitting not measured below 5%")
        return not why, why


# The engine's own rules, registered with the evidence recorded in the project status doc (Dec 7-8).
SEED = [
    Strategy("late_anchor", "1.0", "Late anchored (the engine's late book)", "aragorn", "SHADOW",
             ["KXBTC15M", "KXETH15M", "KXSOL15M", "KXXRP15M", "KXDOGE15M"], "anchored", 10, 14, 10, 90, 2.0,
             description="Bunji's probability shrunk toward Kalshi's price (per-coin weights), minutes 10-14, "
                         "2+ cents of edge after fees, prices 10-90c, taker at the ask.",
             evidence={"bets": 369, "edge_c": -0.6, "ci_low_c": -5.2, "ci_high_c": 3.9, "periods_positive": 1,
                       "pbo": None, "source": "weekly replay Nov 9 - Dec 7 2026 (out of sample, one look a minute)"}),
    Strategy("bunji_base", "1.0", "Bunji's base rule", "law", "SHADOW",
             ["KXBTC15M", "KXETH15M", "KXSOL15M", "KXXRP15M", "KXDOGE15M"], "bunji", 2, 12, 20, 85, 4.0,
             description="Bunji's own probability, 4+ cents of edge after fees, minutes 2-12, prices 20-85c.",
             evidence={"bets": 494, "edge_c": -0.6, "ci_low_c": -5.1, "ci_high_c": 3.8, "periods_positive": 0,
                       "pbo": None, "source": "weekly replay Nov 9 - Dec 7 2026"}),
    Strategy("capped", "1.0", "Bunji capped at a 10-point gap", "usopp", "SHADOW",
             ["KXBTC15M", "KXETH15M", "KXSOL15M", "KXXRP15M", "KXDOGE15M"], "bunji", 2, 12, 20, 85, 4.0, max_gap=0.10,
             description="The base rule, skipping any bet where Bunji is more than 10 points from Kalshi's price.",
             evidence={"bets": 480, "edge_c": -1.0, "ci_low_c": None, "periods_positive": 0, "pbo": None,
                       "source": "weekly replay Nov 9 - Dec 7 2026"}),
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS strategies (id TEXT, version TEXT, ts REAL, status TEXT, body TEXT, note TEXT,
  PRIMARY KEY (id, version, ts));
"""


class Registry:
    """Every status change is a new row: the history of a strategy is never overwritten."""
    def __init__(self, con: sqlite3.Connection, seed: bool = True) -> None:
        self.con = con
        con.executescript(SCHEMA)
        if seed and not con.execute("SELECT 1 FROM strategies LIMIT 1").fetchone():
            for s in SEED:
                self._put(s, "registered from the engine's books")

    def _put(self, s: Strategy, note: str) -> None:
        if s.status not in STATUSES:
            raise ValueError(f"unknown status {s.status}")
        self.con.execute("INSERT INTO strategies VALUES (?,?,?,?,?,?)",
                         (s.id, s.version, time.time(), s.status, json.dumps(asdict(s)), note))
        self.con.commit()

    def add(self, s: Strategy, note: str = "new") -> None:
        if s.status not in ("EXPERIMENTAL", "SHADOW"):
            raise ValueError("new strategies start as EXPERIMENTAL or SHADOW")
        self._put(s, note)

    def get(self, sid: str) -> Strategy:
        r = self.con.execute("SELECT body FROM strategies WHERE id = ? ORDER BY ts DESC, rowid DESC LIMIT 1", (sid,)).fetchone()
        if not r:
            raise KeyError(sid)
        return Strategy(**json.loads(r[0]))

    def all(self) -> list[Strategy]:
        ids = [r[0] for r in self.con.execute("SELECT DISTINCT id FROM strategies")]
        return [self.get(i) for i in ids]

    def active(self) -> list[Strategy]:
        """Strategies the crew runs on live data: SHADOW (recommendations only) and PAPER_PRODUCTION."""
        return [s for s in self.all() if s.status in ("SHADOW", "PAPER_PRODUCTION")]

    def set_status(self, sid: str, status: str, *, who: str, confirm: str, why: str) -> Strategy:
        from .agents import CREW
        if who in CREW:
            raise PermissionError(f"agent {who} cannot change a strategy's status")
        if confirm != PROMOTE_CONFIRM:
            raise PermissionError(f"type {PROMOTE_CONFIRM!r} to change a strategy's status")
        s = self.get(sid)
        if status in ("VALIDATED", "PAPER_PRODUCTION"):
            ok, missing = s.evidence_ok()
            if not ok:
                raise PermissionError("evidence does not meet the promotion rules: " + "; ".join(missing))
        s.status = status
        self._put(s, f"{who}: {why}")
        return s

    def update_evidence(self, sid: str, evidence: dict, note: str) -> Strategy:
        """New measurements are added (Aragorn's or Chopper's work); the status does not change."""
        s = self.get(sid)
        s.evidence = {**s.evidence, **evidence}
        self._put(s, note)
        return s

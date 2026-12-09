"""The trade decision pipeline (section 5 of the master instructions) and Gandalf's decision policy.

Stages: 1 discovery (Nami) -> 2 data (Franky, hard gate) -> 3 parallel research (Legolas, Robin, Aragorn,
Vegapunk) -> 4 proposal (Law) -> 5 challenge (Usopp) -> 6 quantitative validation (Aragorn) -> 7 risk (Thorin,
hard gate, one resize round) -> 8 execution check (Sanji) -> 9 decision (Gandalf) -> 10 paper execution
(paper broker) -> 11 review after settlement (Chopper).

Gandalf's policy is written down in decide(). It weighs the strength of each finding, never a head count, and
no confidence score can override a data or risk block. SHADOW strategies go through every stage and record
what Gandalf would have decided, but never reach the broker.
"""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum

from . import events as E
from .agents import Severity
from .crew import (Agent, Alert, Aragorn, Chopper, Concern, Franky, Law, Legolas, Nami, Robin, Sanji, Thorin, Usopp,
                   Vegapunk)
from .agents import MessageType as M
from .events import EventLog
from .fees import fee_cents
from .fills import OrderBook
from .ledger import Ledger
from .market import Snapshot
from .paper import PaperBroker
from .risk import KillSwitch, MarketView, OrderRequest, RiskLimits
from .strategies import Registry, Strategy

DECISION_STAGE = "DECISION_STAGE"
DECISION_RECORDED = "DECISION_RECORDED"


class Outcome(str, Enum):
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    NEEDS_MORE_RESEARCH = "NEEDS_MORE_RESEARCH"
    WAITING_FOR_BETTER_ENTRY = "WAITING_FOR_BETTER_ENTRY"
    NO_TRADE = "NO_TRADE"
    BLOCKED_BY_RISK = "BLOCKED_BY_RISK"
    BLOCKED_BY_DATA_QUALITY = "BLOCKED_BY_DATA_QUALITY"


@dataclass
class Policy:
    blocking_data: tuple = ("DEGRADED", "STALE", "INVALID")
    max_high_concerns: int = 1              # two or more HIGH concerns: no trade
    max_rounds: int = 2                     # collaboration rounds (the resize loop)
    stage_budget_s: float = 30.0            # a stage that runs longer fails safe to NO_TRADE


SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions (id TEXT PRIMARY KEY, ts REAL, market TEXT, strategy TEXT, outcome TEXT,
  shadow INTEGER, would_approve INTEGER, record TEXT);
CREATE TRIGGER IF NOT EXISTS decisions_no_update BEFORE UPDATE ON decisions
  BEGIN SELECT RAISE(ABORT, 'decision records are immutable'); END;
CREATE TRIGGER IF NOT EXISTS decisions_no_delete BEFORE DELETE ON decisions
  BEGIN SELECT RAISE(ABORT, 'decision records are immutable'); END;
"""


class Gandalf(Agent):
    id = "gandalf"

    def assign(self, decision_id: str, market: str, alert_id: str | None) -> None:
        self.send(M.TASK_ASSIGNED, decision_id, market, recipients=["franky", "legolas", "robin", "aragorn", "vegapunk"],
                  findings="Investigate this alert", data={"alert": alert_id})

    @staticmethod
    def decide(*, strategy: Strategy, proposal: dict, concerns: list[Concern], quant: dict, risk_ok: bool,
               exec_ready: bool, minute: int, policy: Policy) -> tuple[Outcome, list[str], bool]:
        """Returns (outcome, reasons, would_approve). would_approve: the policy's answer ignoring shadow status."""
        crit = [c for c in concerns if c.severity == Severity.CRITICAL]
        high = [c for c in concerns if c.severity == Severity.HIGH]
        if not risk_ok:
            return Outcome.BLOCKED_BY_RISK, ["risk engine said no"], False
        if crit:
            return Outcome.REJECTED, [f"critical concern: {c.text}" for c in crit], False
        if len(high) > policy.max_high_concerns:
            missing_info = all("unknown" in c.text or "no validated" in c.text for c in high)
            return (Outcome.NEEDS_MORE_RESEARCH if missing_info else Outcome.REJECTED,
                    [f"{len(high)} high concerns: " + "; ".join(c.text for c in high)], False)
        if proposal["ev_c_per_contract"] < strategy.min_edge_c:
            o = Outcome.WAITING_FOR_BETTER_ENTRY if minute < strategy.max_minute else Outcome.NO_TRADE
            return o, [f"edge {proposal['ev_c_per_contract']:+.1f}c is under the {strategy.min_edge_c}c the strategy needs"], False
        if not exec_ready:
            return Outcome.NO_TRADE, ["execution check failed"], False
        if not strategy.tradable:
            return Outcome.NO_TRADE, [f"strategy is {strategy.status}: recommendation recorded, no order"], True
        return Outcome.APPROVED, ["all mandatory checks passed"] + [f"accepted risk: {c.text}" for c in high], True


class DecisionPipeline:
    def __init__(self, con: sqlite3.Connection, log: EventLog, ledger: Ledger, broker: PaperBroker, limits: RiskLimits,
                 kill: KillSwitch, registry: Registry, *, account: str = "paper", policy: Policy | None = None) -> None:
        con.executescript(SCHEMA)
        self.con, self.log, self.ledger, self.broker = con, log, ledger, broker
        self.limits, self.kill, self.registry, self.account = limits, kill, registry, account
        self.policy = policy or Policy()
        a = lambda cls: cls(log)  # noqa: E731
        self.gandalf, self.thorin, self.nami, self.legolas = a(Gandalf), a(Thorin), a(Nami), a(Legolas)
        self.robin, self.law, self.aragorn, self.vegapunk = a(Robin), a(Law), a(Aragorn), a(Vegapunk)
        self.sanji, self.franky, self.usopp, self.chopper = a(Sanji), a(Franky), a(Usopp), a(Chopper)
        self.paused: str | None = None

    # ------------------------------------------------------------------ the loop the engine will call
    def cycle(self, snaps: list[Snapshot], now: float, books_after: dict | None = None) -> list[dict]:
        """One look at the markets: Nami scans, then every alert goes through the pipeline."""
        self._check_feeds(snaps, now)
        alerts = self.nami.scan(snaps, self.registry.active(), now)
        out = []
        for a in alerts:
            if self._already_in(a.snapshot.market, a.strategy.id):
                continue                          # one bet per market per strategy, as in the engine
            out.append(self.run(a, now, (books_after or {}).get(a.snapshot.market)))
        return out

    def _already_in(self, market: str, strategy: str) -> bool:
        return bool(self.con.execute("SELECT 1 FROM decisions WHERE market = ? AND strategy = ? AND "
                                     "(outcome = 'APPROVED' OR would_approve = 1) LIMIT 1", (market, strategy)).fetchone())

    def _check_feeds(self, snaps: list[Snapshot], now: float) -> None:
        down = sorted({f for s in snaps for f, ok in s.feeds_ok.items() if not ok})
        if down and not self.paused:
            self.paused = "feeds down: " + ", ".join(down)
            self.log.append(E.SYSTEM_FAILURE, {"reason": self.paused, "action": "new paper orders paused"}, agent="franky")
        elif not down and self.paused:
            self.log.append(E.SYSTEM_FAILURE, {"reason": "feeds restored", "action": "new paper orders allowed", "resolved": True},
                            agent="franky")
            self.paused = None

    # ------------------------------------------------------------------ one decision
    def run(self, alert: Alert, now: float, books_after: list[OrderBook] | None = None) -> dict:
        s, st, pol = alert.snapshot, alert.strategy, self.policy
        did = uuid.uuid4().hex
        rec = {"id": did, "ts": now, "market": s.market, "series": s.series, "strategy": st.id, "strategy_version": st.version,
               "strategy_status": st.status, "shadow": not st.tradable, "alert": {"event": alert.event.id if alert.event else None,
               "side": alert.side, "price_c": alert.price_c, "prob": alert.prob, "raw_edge_c": alert.raw_edge_c, "minute": s.minute},
               "stages": [], "supporters": [], "opposers": [], "policy_followed": True}

        def stage(n: int, name: str, t0: float, **info) -> bool:
            took = time.time() - t0
            rec["stages"].append({"stage": n, "name": name, "seconds": round(took, 4), **info})
            self.log.append(DECISION_STAGE, {"stage": n, "name": name, **info}, decision_id=did, market=s.market,
                            strategy_id=st.id)
            if took > pol.stage_budget_s:
                self.log.append(E.AGENT_ERROR, {"stage": name, "error": f"took {took:.1f}s (budget {pol.stage_budget_s}s)"},
                                decision_id=did, market=s.market)
                return False
            return True

        def finish(outcome: Outcome, reasons: list[str], would: bool = False) -> dict:
            rec.update(outcome=outcome.value, reasons=reasons, would_approve=would)
            self.con.execute("INSERT INTO decisions VALUES (?,?,?,?,?,?,?,?)",
                             (did, now, s.market, st.id, outcome.value, int(rec["shadow"]), int(would), json.dumps(rec, default=str)))
            self.con.commit()
            self.log.append(DECISION_RECORDED, {"outcome": outcome.value, "reasons": reasons, "shadow": rec["shadow"],
                                                "would_approve": would, "supporters": rec["supporters"],
                                                "opposers": rec["opposers"]}, decision_id=did, market=s.market, strategy_id=st.id)
            return rec

        # 1. discovery
        t = time.time()
        stage(1, "discovery", t, alert=rec["alert"])
        if self.paused:
            return finish(Outcome.BLOCKED_BY_DATA_QUALITY, [f"system paused ({self.paused})"])
        # 2. data
        t = time.time()
        status, _ = self.franky.assess(s, did, now)
        rec["data_status"] = status
        (rec["opposers"] if status != "VALID" else rec["supporters"]).append("franky")
        if not stage(2, "data validation", t, status=status) or status in pol.blocking_data:
            return finish(Outcome.BLOCKED_BY_DATA_QUALITY, [f"data {status}"])
        # 3. parallel research
        t = time.time()
        self.gandalf.assign(did, s.market, rec["alert"]["event"])
        f = {"tech": self.legolas.analyze(s, did), "news": self.robin.research(s, did),
             "quant": self.aragorn.validate(alert, did), "model": self.vegapunk.predict(s, st, did)}
        rec["research"] = {k: v.payload["findings"] for k, v in f.items()}
        if not stage(3, "research", t):
            return finish(Outcome.NO_TRADE, ["research ran over its time budget"])
        # 4. proposal
        t = time.time()
        prop, _ = self.law.propose(alert, f, self.limits, did)
        rec["proposal"] = prop
        stage(4, "strategy proposal", t, grade=prop["grade"])
        if prop["grade"] == "ignore":
            rec["opposers"].append("law")
            return finish(Outcome.NO_TRADE, ["Law: expected value is not positive"])
        rec["supporters"].append("law")
        # 5. challenge
        t = time.time()
        concerns, _ = self.usopp.challenge(alert, prop, f, status, did)
        rec["concerns"] = [{"severity": c.severity.value, "text": c.text} for c in concerns]
        (rec["opposers"] if any(c.severity in (Severity.HIGH, Severity.CRITICAL) for c in concerns) else rec["supporters"]).append("usopp")
        stage(5, "independent challenge", t, concerns=len(concerns))
        # 6. quantitative validation
        t = time.time()
        q = f["quant"].payload["data"]
        (rec["supporters"] if q["supported"] else rec["opposers"]).append("aragorn")
        stage(6, "quantitative validation", t, supported=q["supported"])
        # 7. risk (one resize round allowed)
        t = time.time()
        qty, rounds = prop["qty"], 0
        risk_ok, verdict = False, None
        if qty >= 1:
            acct = self.ledger.view(self.account, now, {s.market: {"yes": s.book.best_bid("yes"), "no": s.book.best_bid("no")}})
            mview = MarketView(s.market, s.close_ts, status, s.book, fee_rate=s.taker_rate)
            while True:
                rounds += 1
                req = OrderRequest(self.account, s.market, alert.side, alert.price_c, qty, s.close_ts, decision_id=did,
                                   window=str(s.close_ts), direction="up" if alert.side == "yes" else "down")
                verdict, _ = self.thorin.assess(req, acct, mview, self.limits, now=now, kill_engaged=self.kill.engaged)
                if verdict.approved or rounds >= pol.max_rounds or not (0 < verdict.allowed_qty < qty):
                    break
                qty = verdict.allowed_qty            # Thorin asked Law for a smaller size
            risk_ok = verdict.approved
        rec["risk"] = {"approved": risk_ok, "qty": qty, "rounds": rounds,
                       "reasons": verdict.reasons if verdict else [["no_size", "not even one contract fits the limits"]]}
        (rec["supporters"] if risk_ok else rec["opposers"]).append("thorin")
        stage(7, "risk assessment", t, approved=risk_ok, rounds=rounds)
        # 8. execution
        t = time.time()
        ready, _ = self.sanji.assess(s, alert.side, alert.price_c, qty, did) if risk_ok else (False, None)
        rec["execution_ready"] = ready
        stage(8, "execution assessment", t, ready=ready)
        # 9. decision
        t = time.time()
        outcome, reasons, would = self.gandalf.decide(strategy=st, proposal={**prop, "qty": qty}, concerns=concerns, quant=q,
                                                      risk_ok=risk_ok, exec_ready=ready, minute=s.minute, policy=pol)
        if outcome == Outcome.BLOCKED_BY_RISK:
            reasons = ["risk: " + txt for _, txt in (verdict.reasons if verdict else [("no_size", "not even one contract fits the limits")])]
        stage(9, "final decision", t, outcome=outcome.value)
        if outcome == Outcome.BLOCKED_BY_RISK:
            self.thorin.veto(did, s.market, "; ".join(t for _, t in (verdict.reasons if verdict else [])) or "no size fits")
        if outcome != Outcome.APPROVED:
            if outcome != Outcome.BLOCKED_BY_RISK:
                self.gandalf.send(M.TRADE_REJECTION, did, s.market, findings=f"{outcome.value}: " + "; ".join(reasons),
                                  data={"outcome": outcome.value, "reasons": reasons, "would_approve": would})
            rec["shadow_qty"] = qty if would else 0
            return finish(outcome, reasons, would)
        # 10. paper execution
        approval = self.gandalf.send(M.TRADE_APPROVAL, did, s.market, strategy_id=st.id, recipients=["sanji"],
                                     findings="Approved: " + "; ".join(reasons), data={"qty": qty, "limit_c": alert.price_c})
        req = OrderRequest(self.account, s.market, alert.side, alert.price_c, qty, s.close_ts, decision_id=did,
                           window=str(s.close_ts), direction="up" if alert.side == "yes" else "down")
        res = self.broker.execute("sanji", req, MarketView(s.market, s.close_ts, status, s.book, fee_rate=s.taker_rate),
                                  approval_id=approval.id,
                                  books_after=books_after, now=now)
        rec["execution"] = {"status": res.status, "order_id": res.order_id, "filled": res.fill.filled if res.fill else 0,
                            "reason": res.reason}
        stage(10, "paper execution", time.time(), status=res.status)
        return finish(Outcome.APPROVED, reasons, True)

    # ------------------------------------------------------------------ 11. settlement and review
    def settle(self, market: str, result: str, now: float) -> list[dict]:
        has_orders = self.con.execute("SELECT 1 FROM orders WHERE market = ? LIMIT 1", (market,)).fetchone()
        closed = self.broker.settle(market, result, now=now) if has_orders else []
        realized = {p.side: p.realized_c for p in closed if p.account == self.account}
        out = []
        for did, body in self.con.execute("SELECT id, record FROM decisions WHERE market = ?", (market,)).fetchall():
            rec = json.loads(body)
            if rec["outcome"] in (Outcome.BLOCKED_BY_DATA_QUALITY.value,) or not rec.get("proposal"):
                continue
            p = rec["proposal"]
            sq = rec.get("shadow_qty") or 0
            if sq:
                cost = sq * p["entry_price_c"] + fee_cents(sq, p["entry_price_c"])
                rec["shadow_pnl_c"] = (100 * sq if p["direction"] == result else 0) - cost
            self.chopper.review(rec, result, realized.get(p["direction"]) if rec["outcome"] == "APPROVED" else None, did)
            out.append(rec)
        return out

"""The twelve runtime agents.

Phase 2 agents are deterministic: each applies written rules to the snapshot and the other agents' findings
and sends one structured message. Claude reasoning (Robin's reading, Usopp's argument, Gandalf's write-up,
Chopper's review) is added later under the owner's API cap; it may only ever lower a decision.

Every task is bracketed by AGENT_TASK_STARTED and AGENT_TASK_COMPLETED (or AGENT_ERROR), which is what moves
the characters in the office. An agent that fails reports the failure; it never invents an answer.
"""
from __future__ import annotations

import math
import time
from contextlib import contextmanager
from dataclasses import dataclass, field

from . import events as E
from .agents import AgentMessage, Confidence, MessageType as M, Severity, post_message
from .events import Event, EventLog
from .fees import fee_cents
from .fills import OrderBook
from .ledger import AccountView
from .market import SERIES_INDEX, Snapshot

SERIES_INDEX_SET = set(SERIES_INDEX.values())
from .risk import MarketView, OrderRequest, RiskLimits, RiskVerdict, check
from .strategies import Strategy


class Agent:
    id = ""

    def __init__(self, log: EventLog) -> None:
        self.log = log

    @contextmanager
    def task(self, name: str, decision_id: str | None, market: str | None, **detail):
        started = time.time()
        self.log.append(E.AGENT_TASK_STARTED, {"task": name, **detail}, agent=self.id, decision_id=decision_id, market=market)
        try:
            yield
        except Exception as e:
            self.log.append(E.AGENT_ERROR, {"task": name, "error": f"{type(e).__name__}: {e}"}, agent=self.id,
                            decision_id=decision_id, market=market)
            raise
        self.log.append(E.AGENT_TASK_COMPLETED, {"task": name, "seconds": round(time.time() - started, 3)},
                        agent=self.id, decision_id=decision_id, market=market)

    def send(self, mtype: M, decision_id: str | None, market: str | None, **kw) -> Event:
        return post_message(self.log, AgentMessage(sender=self.id, type=mtype, task_id=decision_id, market_id=market, **kw))


# ---------------------------------------------------------------------------------------------- Franky
DATA_ORDER = ["VALID", "WARNING", "DEGRADED", "STALE", "INVALID"]


class Franky(Agent):
    """Data integrity: is this market's data good enough to decide on?"""
    id = "franky"

    def assess(self, s: Snapshot, decision_id: str | None, now: float) -> tuple[str, Event]:
        with self.task("check data", decision_id, s.market):
            issues: list[tuple[str, str]] = []
            ya, yb, na, nb = s.book.best_ask("yes"), s.book.best_bid("yes"), s.book.best_ask("no"), s.book.best_bid("no")
            q_age = now - s.book.ts
            if ya is None and na is None:
                issues.append(("INVALID", "no prices on either side"))
            for side, a, b in (("YES", ya, yb), ("NO", na, nb)):
                if a is not None and b is not None and b >= a:
                    issues.append(("INVALID", f"{side} bid {b}c is not below its ask {a}c"))
            if ya is not None and na is not None and ya + na < 100:
                issues.append(("INVALID", f"YES ask {ya}c + NO ask {na}c is under 100c (crossed book)"))
            if s.close_ts <= now:
                issues.append(("INVALID", "the market has closed"))
            if q_age > 5:
                issues.append(("STALE", f"prices are {q_age:.0f}s old"))
            elif q_age > 2:
                issues.append(("WARNING", f"prices are {q_age:.1f}s old"))
            if s.index_ts is not None and now - s.index_ts > 5:
                issues.append(("STALE", f"the settlement index is {now - s.index_ts:.0f}s old"))
            for feed, ok in s.feeds_ok.items():
                if not ok:
                    issues.append(("DEGRADED", f"the {feed} feed is down"))
            if not s.depth_known:
                issues.append(("WARNING", "order-book depth was not recorded; fills cannot be modeled"))
            elif s.depth_ts is not None and now - s.depth_ts > 15:
                issues.append(("WARNING", f"order-book depth is {now - s.depth_ts:.0f}s old"))
            if s.contract is None:
                issues.append(("WARNING", "contract rules not fetched for this market"))
            elif now - (s.contract.get("fetched_ts") or 0) > 86400:
                issues.append(("WARNING", "contract rules are more than a day old"))
            if s.series_info is not None:
                if s.series_info.get("fee_rates") is None:
                    issues.append(("DEGRADED", f"fee structure '{s.series_info.get('fee_type')}' is not encoded: costs unknown"))
                srcs = " ".join(x.get("name", "") for x in s.series_info.get("settlement_sources") or [])
                if s.settlement_index and srcs and "CF Benchmarks" not in srcs and s.settlement_index in SERIES_INDEX_SET:
                    issues.append(("WARNING", f"Kalshi lists settlement source(s) '{srcs}', but we read {s.settlement_index}"))
            status = max((lvl for lvl, _ in issues), key=DATA_ORDER.index, default="VALID")
            text = "; ".join(t for _, t in issues) or "prices fresh, book consistent, feeds up"
            mtype = M.SYSTEM_ALERT if status in ("DEGRADED", "STALE", "INVALID") else M.RESEARCH_RESULT
            ev = self.send(mtype, decision_id, s.market, findings=f"Data {status}: {text}",
                           evidence=[{"source": "order book", "observed_at": s.book.ts, "detail": f"YES {yb}/{ya}, NO {nb}/{na}"}],
                           confidence=Confidence(data=1.0 if status == "VALID" else 0.5),
                           data={"status": status, "issues": issues, "quote_age_s": round(q_age, 3)},
                           next_action="block the market" if status in ("STALE", "INVALID", "DEGRADED") else "continue")
        return status, ev


# ---------------------------------------------------------------------------------------------- Nami
@dataclass
class Alert:
    snapshot: Snapshot
    strategy: Strategy
    side: str
    price_c: int
    prob: float
    raw_edge_c: float
    event: Event | None = None


class Nami(Agent):
    """Market scout: which markets meet a strategy's entry screen right now?"""
    id = "nami"

    def scan(self, snaps: list[Snapshot], strategies: list[Strategy], now: float) -> list[Alert]:
        alerts = []
        with self.task("scan markets", None, None, markets=len(snaps), strategies=len(strategies)):
            for s in snaps:
                for st in strategies:
                    a = self.screen(s, st)
                    if a:
                        alerts.append(a)
            for a in alerts:
                a.event = self.send(
                    M.MARKET_ALERT, None, a.snapshot.market, strategy_id=a.strategy.id, recipients=["gandalf"],
                    findings=f"{a.strategy.name}: {a.side.upper()} at {a.price_c}c, model {a.prob:.0%}, "
                             f"{a.raw_edge_c:+.1f}c per contract after fees, minute {a.snapshot.minute}",
                    evidence=[{"source": a.strategy.prob_source, "observed_at": a.snapshot.ts, "detail": f"P(YES)={a.snapshot.probs.get(a.strategy.prob_source)}"},
                              {"source": "order book", "observed_at": a.snapshot.book.ts, "detail": f"ask {a.price_c}c"}],
                    assumptions=["taker at the current ask", "hold to settlement"],
                    limitations=["an unusual move is not automatically an opportunity"],
                    data={"side": a.side, "price_c": a.price_c, "prob": a.prob, "raw_edge_c": a.raw_edge_c,
                          "minute": a.snapshot.minute}, next_action="investigate")
            if not alerts:
                self.send(M.RESEARCH_RESULT, None, None, findings=f"Scanned {len(snaps)} markets: nothing met the criteria",
                          data={"markets": len(snaps), "alerts": 0}, next_action="stay idle")
        return alerts

    @staticmethod
    def screen(s: Snapshot, st: Strategy) -> Alert | None:
        if s.series not in st.series or not (st.min_minute <= s.minute <= st.max_minute):
            return None
        p = s.probs.get(st.prob_source)
        if p is None:
            return None
        best = None
        for side, prob in (("yes", p), ("no", 1 - p)):
            ask = s.book.best_ask(side)
            if ask is None or not (st.min_price_c <= ask <= st.max_price_c):
                continue
            edge = prob * 100 - ask - fee_cents(1, ask, s.taker_rate)   # cents per contract for a 1-contract order
            mkt = s.probs.get("market")
            if st.max_gap is not None and mkt is not None and abs(p - mkt) > st.max_gap:
                continue
            if edge >= st.min_edge_c and (best is None or edge > best.raw_edge_c):
                best = Alert(s, st, side, ask, prob, round(edge, 2))
        return best


# ---------------------------------------------------------------------------------------------- Legolas
class Legolas(Agent):
    """Technical analyst. For 15-minute binaries the chart is read for size, not direction (Dec 7 research)."""
    id = "legolas"

    def analyze(self, s: Snapshot, decision_id: str) -> Event:
        with self.task("read the chart", decision_id, s.market):
            z = s.z_to_strike()
            facts = []
            if s.sigma:
                facts.append(f"volatility estimate {s.sigma:.0%} a year")
            if z is not None:
                facts.append(f"index is {z:+.2f} standard deviations from the strike with {s.secs_to_close/60:.1f} min left")
            if not facts:
                facts.append("no index or volatility reading in this snapshot")
            return self.send(M.TECHNICAL_ANALYSIS, decision_id, s.market,
                             findings="; ".join(facts),
                             evidence=[{"source": "settlement index", "observed_at": s.index_ts, "detail": f"{s.index_value}"}],
                             confidence=Confidence(data=0.9 if z is not None else 0.3, analysis=0.6, recommendation=None),
                             limitations=["direction signals (momentum, RSI, MACD, patterns) made out-of-sample predictions "
                                          "worse in the Dec 7 tests and are not used",
                                          "a pattern existing is not evidence it predicts the next 15 minutes"],
                             data={"z_to_strike": z, "sigma": s.sigma})


# ---------------------------------------------------------------------------------------------- Robin
class Robin(Agent):
    """News and events. Phase 2: the release calendar and the contract's settlement terms (no headline reading yet)."""
    id = "robin"
    NEAR = {"cpi": (300, 900), "jobs": (300, 900), "ppi": (300, 900), "fed": (300, 3600)}

    def research(self, s: Snapshot, decision_id: str) -> Event:
        with self.task("check events and contract terms", decision_id, s.market):
            near = []
            for e in s.events:
                before, after = self.NEAR.get(str(e.get("kind", "")).lower(), (300, 900))
                if e["ts"] - before <= s.close_ts and e["ts"] + after >= s.ts:
                    near.append(e)
            finding = ("Scheduled release near this window: " + ", ".join(e["name"] for e in near)) if near else \
                "No scheduled jobs, CPI, PPI or Fed release near this window"
            c, si = s.contract, s.series_info or {}
            if c and c.get("rules_primary"):
                terms = c["rules_primary"] + (f" {c['rules_secondary']}" if c.get("rules_secondary") else "")
                rule_ev = {"source": "Kalshi market rules (rules_primary / rules_secondary)", "observed_at": c.get("fetched_ts"),
                           "detail": terms[:600], "status": "official contract text"}
                lim = []
            else:
                terms = s.settlement
                rule_ev = {"source": "engine contract notes", "observed_at": None, "detail": s.settlement,
                           "status": "documented, not re-read from Kalshi's rules"}
                lim = ["contract text was not fetched for this market"]
            srcs = [x for x in si.get("settlement_sources") or []]
            extra = []
            if c and c.get("can_close_early"):
                extra.append("the market can close early")
            if c and c.get("latest_expiration_time_ts") and c.get("close_time_ts") and \
                    c["latest_expiration_time_ts"] - c["close_time_ts"] > 3600:
                extra.append("settlement can come well after the close")
            return self.send(M.NEWS_FINDING, decision_id, s.market,
                             findings=finding + f". Settlement: {terms[:300]}" + (f" ({'; '.join(extra)})" if extra else ""),
                             evidence=[{"source": "release calendar (BLS dates and Fed schedule)", "observed_at": s.ts,
                                        "detail": e["name"], "status": "confirmed fact"} for e in near] + [rule_ev] +
                                      [{"source": "Kalshi series settlement source", "observed_at": si.get("fetched_ts"),
                                        "detail": f"{x.get('name')} {x.get('url')}", "status": "official"} for x in srcs],
                             confidence=Confidence(data=0.9, analysis=0.8),
                             limitations=["headlines are not read yet (calendar only until the Claude stages)"] + lim,
                             data={"event_near": bool(near), "events": near, "rules_fetched": bool(c),
                                   "settlement_sources": srcs, "contract_flags": extra})


# ---------------------------------------------------------------------------------------------- Vegapunk
class Vegapunk(Agent):
    """Machine learning: reports what the strategy's model says and how far it is from the market."""
    id = "vegapunk"

    def predict(self, s: Snapshot, st: Strategy, decision_id: str) -> Event:
        with self.task("model prediction", decision_id, s.market, model=st.prob_source):
            p, mkt = s.probs.get(st.prob_source), s.probs.get("market", s.mid)
            gap = None if p is None or mkt is None else p - mkt
            return self.send(M.MODEL_PREDICTION, decision_id, s.market, strategy_id=st.id,
                             findings=f"{st.prob_source} says P(YES) {p:.1%}; market {mkt:.1%}; gap {gap:+.1%}"
                             if gap is not None else f"{st.prob_source} has no prediction for this market",
                             confidence=Confidence(data=0.9 if p is not None else 0.0, analysis=None, recommendation=None),
                             limitations=["calibration against Kalshi's price is graded on the engine scoreboard; "
                                          "no model has beaten the price with t >= 3 out of sample"],
                             data={"model": st.prob_source, "p_yes": p, "market": mkt, "gap": gap})

    @staticmethod
    def evaluate(train_score: float, test_score: float, baseline_test_score: float, *, higher_is_better: bool = True,
                 min_gain: float = 0.0) -> dict:
        """Scenario E: a model that fits training data but doesn't beat the baseline out of sample stays EXPERIMENTAL."""
        sign = 1 if higher_is_better else -1
        gain = sign * (test_score - baseline_test_score)
        overfit = sign * (train_score - test_score)
        ok = gain > min_gain
        return {"beats_baseline_out_of_sample": ok, "gain": gain, "train_minus_test": overfit,
                "verdict": "eligible for validation" if ok else "stays EXPERIMENTAL: no out-of-sample gain over the baseline"}


# ---------------------------------------------------------------------------------------------- Aragorn
class Aragorn(Agent):
    """Quantitative validation: does the strategy have measured, out-of-sample support after costs?"""
    id = "aragorn"

    def validate(self, a: Alert, decision_id: str) -> Event:
        st = a.strategy
        with self.task("validate the numbers", decision_id, a.snapshot.market, strategy=st.id):
            fee1 = fee_cents(1, a.price_c, a.snapshot.taker_rate)
            ev_c = a.prob * 100 - a.price_c - fee1
            ok, missing = st.evidence_ok()
            e = st.evidence
            return self.send(M.QUANT_VALIDATION, decision_id, a.snapshot.market, strategy_id=st.id,
                             findings=(f"Expected value {ev_c:+.1f}c per contract if the model's {a.prob:.0%} is right "
                                       f"(price {a.price_c}c + fee {fee1}c). Strategy record: {e.get('bets', 0)} out-of-sample bets, "
                                       f"edge {e.get('edge_c')}c (95% range {e.get('ci_low_c')} to {e.get('ci_high_c')}c), {e.get('source', 'no source')}."),
                             evidence=[{"source": e.get("source"), "observed_at": None, "detail": e}],
                             confidence=Confidence(data=0.9, analysis=0.8, recommendation=0.7 if ok else 0.2),
                             assumptions=["the model's probability is calibrated (unproven)"],
                             limitations=missing,
                             data={"ev_c": round(ev_c, 2), "fee_c": fee1, "supported": ok, "missing": missing,
                                   "status": st.status},
                             next_action="eligible" if ok else "keep it experimental or in shadow")


# ---------------------------------------------------------------------------------------------- Law
class Law(Agent):
    """Strategist: turns the findings into one structured proposal (or recommends doing nothing)."""
    id = "law"

    def propose(self, a: Alert, findings: dict, limits: RiskLimits, decision_id: str) -> tuple[dict, Event]:
        s, st = a.snapshot, a.strategy
        with self.task("write the proposal", decision_id, s.market, strategy=st.id):
            rate = s.taker_rate
            per = a.price_c + fee_cents(1, a.price_c, rate)
            qty = max(0, max(q for q in range(0, 101) if q * a.price_c + fee_cents(q, a.price_c, rate) <= limits.max_loss_per_trade_c))
            q = findings["quant"].payload["data"]
            ev_c = q["ev_c"]
            support = [f"{st.prob_source} model {a.prob:.0%} vs price {a.price_c}c", findings["tech"].payload["findings"]]
            against = list(findings["quant"].payload["limitations"]) + list(findings["tech"].payload["limitations"][:1])
            if findings["news"].payload["data"]["event_near"]:
                against.append(findings["news"].payload["findings"])
            grade = ("ignore" if ev_c <= 0 else "needs more research" if not q["supported"] else
                     "strong" if ev_c >= 2 * st.min_edge_c else "speculative")
            p = {"market": s.market, "strategy": st.id, "strategy_version": st.version,
                 "thesis": f"{st.prob_source} prices {a.side.upper()} at {a.prob:.0%}; the market asks {a.price_c}c",
                 "direction": a.side, "entry_conditions": f"minute {st.min_minute}-{st.max_minute}, ask {st.min_price_c}-{st.max_price_c}c, "
                                                         f"{st.min_edge_c}c+ edge after fees",
                 "entry_price_c": a.price_c, "qty": qty, "exit": st.exit,
                 "max_loss_c": qty * a.price_c + fee_cents(qty, a.price_c, rate), "expected_payout_c": qty * 100,
                 "ev_c_per_contract": ev_c, "ev_assumptions": ["the model probability is calibrated", "fill at the ask"],
                 "horizon_s": round(s.secs_to_close), "supporting": support, "contradicting": against,
                 "conditions": {"minute": s.minute, "spread_c": (s.book.best_ask(a.side) or 0) - (s.book.best_bid(a.side) or 0)},
                 "invalidation": ["the ask moves above the limit", "data turns stale", "a release lands inside the window"],
                 "confidence": {"data": 0.9, "analysis": 0.5, "recommendation": 0.6 if grade == "strong" else 0.3},
                 "why_not_nothing": f"{ev_c:+.1f}c expected per contract after fees" if ev_c > 0 else "no reason: expected value is not positive",
                 "grade": grade, "per_contract_c": per}
            ev = self.send(M.STRATEGY_PROPOSAL, decision_id, s.market, strategy_id=st.id, recipients=["usopp", "thorin", "gandalf"],
                           findings=f"{grade.upper()}: buy {qty} {a.side.upper()} at {a.price_c}c, max loss ${p['max_loss_c']/100:.2f}, "
                                    f"EV {ev_c:+.1f}c per contract", data=p,
                           confidence=Confidence(**p["confidence"]), assumptions=p["ev_assumptions"])
        return p, ev


# ---------------------------------------------------------------------------------------------- Usopp
@dataclass
class Concern:
    severity: Severity
    text: str


class Usopp(Agent):
    """The skeptic. Looks for reasons the trade fails; every concern cites a fact from the record."""
    id = "usopp"

    def challenge(self, a: Alert, proposal: dict, findings: dict, data_status: str, decision_id: str) -> tuple[list[Concern], Event]:
        s, st = a.snapshot, a.strategy
        with self.task("challenge the proposal", decision_id, s.market):
            c: list[Concern] = []
            q = findings["quant"].payload["data"]
            mkt = s.probs.get("market", s.mid)
            if data_status in ("STALE", "INVALID", "DEGRADED"):
                c.append(Concern(Severity.CRITICAL, f"data is {data_status}"))
            if s.probs.get(st.prob_source) is None:
                c.append(Concern(Severity.CRITICAL, "the strategy's model has no prediction"))
            if not q["supported"]:
                c.append(Concern(Severity.HIGH, "no validated out-of-sample edge: " + "; ".join(q["missing"])))
            if mkt is not None and abs(a.prob - (mkt if a.side == "yes" else 1 - mkt)) > 0.10:
                c.append(Concern(Severity.HIGH, f"the model is {abs(a.prob - (mkt if a.side == 'yes' else 1 - mkt)):.0%} from the market; "
                                                "on Dec 7, bets more than 10 points away lost 6c per contract"))
            if findings["news"].payload["data"]["event_near"]:
                c.append(Concern(Severity.HIGH, "a scheduled release falls inside the window; these windows move about twice as much"))
            if not s.depth_known:
                c.append(Concern(Severity.HIGH, "order-book depth unknown: the fill cannot be checked"))
            if proposal["ev_c_per_contract"] < 2:
                c.append(Concern(Severity.MODERATE, f"only {proposal['ev_c_per_contract']:+.1f}c expected per contract; the fee and spread can erase it"))
            if proposal["conditions"]["spread_c"] > 3:
                c.append(Concern(Severity.MODERATE, f"the spread is {proposal['conditions']['spread_c']}c"))
            if data_status == "WARNING":
                c.append(Concern(Severity.MODERATE, "data quality is WARNING"))
            if proposal["qty"] < 1:
                c.append(Concern(Severity.CRITICAL, "not even one contract fits the per-trade loss limit"))
            worst = max((x.severity for x in c), key=lambda v: list(Severity).index(v), default=None)
            rec = ("do not trade" if worst == Severity.CRITICAL or sum(x.severity == Severity.HIGH for x in c) >= 2
                   else "acceptable with the noted risks" if c else "no material weakness found")
            ev = self.send(M.SKEPTIC_CHALLENGE, decision_id, s.market, strategy_id=st.id, recipients=["gandalf", "law"],
                           findings=f"{len(c)} concern(s); worst {worst.value if worst else 'none'}. Recommendation: {rec}",
                           evidence=[{"source": "decision record", "observed_at": s.ts, "detail": x.text} for x in c],
                           data={"concerns": [{"severity": x.severity.value, "text": x.text} for x in c],
                                 "worst": worst.value if worst else None, "recommendation": rec},
                           next_action=rec)
        return c, ev


# ---------------------------------------------------------------------------------------------- Thorin
class Thorin(Agent):
    """Risk: runs the deterministic risk engine on the exact proposed order. Can approve, resize or veto."""
    id = "thorin"

    def assess(self, req: OrderRequest, acct: AccountView, mkt: MarketView, limits: RiskLimits, *, now: float,
               kill_engaged: bool) -> tuple[RiskVerdict, Event]:
        with self.task("check the risk", req.decision_id, req.market):
            v = check(req, acct, mkt, limits, now=now, kill_engaged=kill_engaged)
            action = "approve" if v.approved else ("reduce size" if v.allowed_qty and set(c for c, _ in v.reasons) <=
                                                   {"max_loss_per_trade", "cash", "daily_loss", "aggregate_exposure", "market_exposure"}
                                                   else "reject")
            ev = self.send(M.RISK_ASSESSMENT, req.decision_id, req.market, recipients=["gandalf", "sanji"],
                           findings=f"{action.upper()}: worst case ${v.max_loss_c/100:.2f}; " + v.summary(),
                           evidence=[{"source": "risk engine", "observed_at": now, "detail": v.checks}],
                           confidence=Confidence(data=1.0, analysis=1.0, recommendation=1.0),
                           data={"approved": v.approved, "action": action, "allowed_qty": v.allowed_qty,
                                 "reasons": v.reasons, "max_loss_c": v.max_loss_c})
        return v, ev

    def veto(self, decision_id: str, market: str, why: str) -> Event:
        return self.send(M.TRADE_REJECTION, decision_id, market, recipients=["gandalf"], findings=f"Risk veto: {why}",
                         data={"veto": True, "reason": why})


# ---------------------------------------------------------------------------------------------- Sanji
class Sanji(Agent):
    """Execution: can this order be filled realistically, and at what cost?"""
    id = "sanji"

    def assess(self, s: Snapshot, side: str, limit_c: int, qty: int, decision_id: str) -> tuple[bool, Event]:
        with self.task("check execution", decision_id, s.market):
            ask, bid = s.book.best_ask(side), s.book.best_bid(side)
            depth = s.book.depth_at_or_better(side, limit_c) if s.depth_known else None
            problems = []
            if ask is None or ask > limit_c:
                problems.append(f"the ask ({ask}c) is above the {limit_c}c limit")
            if depth is None:
                problems.append("depth unknown: fills cannot be modeled")
            elif depth * 0.5 < qty:
                problems.append(f"only {depth} contracts offered; the model fills half of what is shown")
            cost = qty * limit_c + fee_cents(qty, limit_c, s.taker_rate) if qty else 0
            ready = not problems and qty > 0
            ev = self.send(M.EXECUTION_ASSESSMENT, decision_id, s.market, recipients=["gandalf"],
                           findings=("READY: " if ready else "NOT READY: ") + (f"{qty} at up to {limit_c}c costs at most ${cost/100:.2f} with fees"
                                                                               if ready else "; ".join(problems)),
                           data={"ready": ready, "ask_c": ask, "bid_c": bid, "depth": depth, "max_cost_c": cost,
                                 "problems": problems},
                           assumptions=["taker, immediate-or-cancel", "1 s modeled delay", "half the displayed size fills"])
        return ready, ev


# ---------------------------------------------------------------------------------------------- Chopper
class Chopper(Agent):
    """Performance auditor: grades the decision separately from its outcome."""
    id = "chopper"

    def review(self, record: dict, result: str, realized_c: int | None, decision_id: str) -> Event:
        with self.task("review the decision", decision_id, record.get("market")):
            p = record.get("proposal") or {}
            if record.get("outcome") != "APPROVED":
                side, q = p.get("direction"), p.get("qty") or 0
                would_c = None
                if side and q:
                    would_c = (100 * q if side == result else 0) - q * p["entry_price_c"] - fee_cents(q, p["entry_price_c"])
                verdict = (f"no trade ({record.get('outcome')}); the proposal would have "
                           + ("won" if would_c and would_c > 0 else "lost") + (f" {would_c/100:+.2f}" if would_c is not None else ""))
                return self.send(M.PERFORMANCE_REVIEW, decision_id, record.get("market"), strategy_id=record.get("strategy"),
                                 findings=verdict + ". Not trading is judged by the policy that blocked it, not by this result.",
                                 data={"quality": "no trade", "outcome": "no trade", "verdict": verdict, "why": record.get("reasons", []),
                                       "realized_c": None, "would_have_c": would_c, "shadow": record.get("shadow", False),
                                       "shadow_pnl_c": record.get("shadow_pnl_c")})
            ev_ok = (p.get("ev_c_per_contract") or 0) > 0
            followed = record.get("policy_followed", True)
            ignored = [c for c in record.get("concerns", []) if c["severity"] in ("CRITICAL", "HIGH")] if record.get("outcome") == "APPROVED" else []
            good = ev_ok and followed and not ignored
            side = p.get("direction")
            won = side is not None and side == result
            quality = "good decision" if good else "poor decision"
            outcome = "won" if won else "lost"
            verdict = {(True, True): "good decision, good outcome",
                       (True, False): "good decision, losing outcome: within the expected risk",
                       (False, True): "poor decision, profitable outcome: luck, not skill",
                       (False, False): "poor decision, losing outcome"}[(good, won)]
            why = [] if good else (["expected value was not positive"] if not ev_ok else []) + \
                (["policy was not followed"] if not followed else []) + [f"{c['severity']} concern approved anyway: {c['text']}" for c in ignored]
            ev = self.send(M.PERFORMANCE_REVIEW, decision_id, record.get("market"), strategy_id=record.get("strategy"),
                           findings=f"{verdict}. Result {result.upper()}, {outcome}" +
                                    (f", {realized_c/100:+.2f}" if realized_c is not None else " (shadow, no order)"),
                           data={"quality": quality, "outcome": outcome, "verdict": verdict, "why": why,
                                 "realized_c": realized_c, "shadow": record.get("shadow", False),
                                 "shadow_pnl_c": record.get("shadow_pnl_c")})
            if not good and won:
                self.send(M.LESSON_LEARNED, decision_id, record.get("market"), strategy_id=record.get("strategy"),
                          findings="A profitable trade is not evidence the decision was right: " + "; ".join(why),
                          data={"lesson": "judge process, not outcome", "why": why})
        return ev

"""The twelve runtime agents: identity, department, permissions, and the structured message contract.

These are Bunji Trader's runtime agents, not Claude Code development agents. Every message an agent sends
goes through post_message(), which checks the sender's permission for that message type and writes the
message to the event log. A denied message is logged as PERMISSION_DENIED and raises; it is never sent.
Permissions follow section 3 of the master instructions. Order execution itself is gated again in paper.py.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import asdict, dataclass, field
from enum import Enum

from .events import PERMISSION_DENIED, Event, EventLog


class Perm(str, Enum):
    RESEARCH = "research"
    COORDINATE = "coordinate"                 # assign tasks to other agents
    PROPOSE = "propose"                       # trade proposals
    FINAL_DECISION = "final_decision"         # approve / reject in the workflow (still bound by risk and data)
    RISK_APPROVAL = "risk_approval"
    RISK_VETO = "risk_veto"
    OPPORTUNITY_ALERT = "opportunity_alert"
    STRATEGY_VALIDATION = "strategy_validation"
    MODEL_RECOMMENDATION = "model_recommendation"
    EXECUTION_READINESS = "execution_readiness"
    PAPER_EXECUTE = "paper_execute"
    DATA_QUALITY = "data_quality"             # set data-quality status, raise data warnings
    CHALLENGE = "challenge"
    PERFORMANCE = "performance"               # reviews, lessons, improvement proposals


class Dept(str, Enum):
    COMMAND = "Command Center"
    RISK = "Risk Management"
    INTEL = "Market Intelligence"
    STRATEGY = "Strategy and Research Lab"
    OPS = "Trading Operations"
    REVIEW = "Independent Review"


@dataclass(frozen=True)
class AgentSpec:
    id: str
    name: str
    title: str
    dept: Dept
    perms: frozenset


def _a(id_, name, title, dept, *perms):
    return AgentSpec(id_, name, title, dept, frozenset(perms))


P = Perm
CREW: dict[str, AgentSpec] = {a.id: a for a in [
    _a("gandalf", "Gandalf", "Commander / Chief Trading Officer", Dept.COMMAND,
       P.RESEARCH, P.COORDINATE, P.PROPOSE, P.FINAL_DECISION),
    _a("thorin", "Thorin", "Chief Risk Officer", Dept.RISK, P.RESEARCH, P.RISK_APPROVAL, P.RISK_VETO),
    _a("nami", "Nami", "Market Scout / Opportunity Detection", Dept.INTEL, P.RESEARCH, P.OPPORTUNITY_ALERT),
    _a("legolas", "Legolas", "Technical Analyst", Dept.INTEL, P.RESEARCH),
    _a("robin", "Nico Robin", "News & Events Researcher", Dept.INTEL, P.RESEARCH),
    _a("law", "Trafalgar Law", "Trading Strategist", Dept.STRATEGY, P.RESEARCH, P.PROPOSE),
    _a("aragorn", "Aragorn", "Quantitative Researcher", Dept.STRATEGY, P.RESEARCH, P.STRATEGY_VALIDATION),
    _a("vegapunk", "Vegapunk", "Machine Learning Researcher", Dept.STRATEGY, P.RESEARCH, P.MODEL_RECOMMENDATION),
    _a("sanji", "Sanji", "Execution Specialist", Dept.OPS, P.RESEARCH, P.EXECUTION_READINESS, P.PAPER_EXECUTE),
    _a("franky", "Franky", "Data Integrity Engineer", Dept.OPS, P.RESEARCH, P.DATA_QUALITY),
    _a("usopp", "Usopp", "Skeptic / Devil's Advocate", Dept.REVIEW, P.RESEARCH, P.CHALLENGE),
    _a("chopper", "Chopper", "Performance Auditor / Learning Manager", Dept.REVIEW, P.RESEARCH, P.PERFORMANCE),
]}


class MessageType(str, Enum):
    TASK_ASSIGNED = "TASK_ASSIGNED"
    RESEARCH_REQUEST = "RESEARCH_REQUEST"
    RESEARCH_RESULT = "RESEARCH_RESULT"
    MARKET_ALERT = "MARKET_ALERT"
    TECHNICAL_ANALYSIS = "TECHNICAL_ANALYSIS"
    NEWS_FINDING = "NEWS_FINDING"
    STRATEGY_PROPOSAL = "STRATEGY_PROPOSAL"
    QUANT_VALIDATION = "QUANT_VALIDATION"
    MODEL_PREDICTION = "MODEL_PREDICTION"
    SKEPTIC_CHALLENGE = "SKEPTIC_CHALLENGE"
    RISK_ASSESSMENT = "RISK_ASSESSMENT"
    EXECUTION_ASSESSMENT = "EXECUTION_ASSESSMENT"
    TRADE_APPROVAL = "TRADE_APPROVAL"
    TRADE_REJECTION = "TRADE_REJECTION"
    PERFORMANCE_REVIEW = "PERFORMANCE_REVIEW"
    SYSTEM_ALERT = "SYSTEM_ALERT"
    LESSON_LEARNED = "LESSON_LEARNED"
    # Order events (PAPER_ORDER_SUBMITTED, ORDER_FILLED, ...) are written by the paper broker, not sent by agents.


M = MessageType
REQUIRED: dict[MessageType, frozenset] = {
    M.TASK_ASSIGNED: frozenset({P.COORDINATE}),
    M.RESEARCH_REQUEST: frozenset({P.RESEARCH}),
    M.RESEARCH_RESULT: frozenset({P.RESEARCH}),
    M.MARKET_ALERT: frozenset({P.OPPORTUNITY_ALERT}),
    M.TECHNICAL_ANALYSIS: frozenset({P.RESEARCH}),
    M.NEWS_FINDING: frozenset({P.RESEARCH}),
    M.STRATEGY_PROPOSAL: frozenset({P.PROPOSE}),
    M.QUANT_VALIDATION: frozenset({P.STRATEGY_VALIDATION}),
    M.MODEL_PREDICTION: frozenset({P.MODEL_RECOMMENDATION}),
    M.SKEPTIC_CHALLENGE: frozenset({P.CHALLENGE}),
    M.RISK_ASSESSMENT: frozenset({P.RISK_APPROVAL}),
    M.EXECUTION_ASSESSMENT: frozenset({P.EXECUTION_READINESS}),
    M.TRADE_APPROVAL: frozenset({P.FINAL_DECISION}),
    M.TRADE_REJECTION: frozenset({P.FINAL_DECISION, P.RISK_VETO}),     # Gandalf decides; Thorin can veto
    M.PERFORMANCE_REVIEW: frozenset({P.PERFORMANCE}),
    M.SYSTEM_ALERT: frozenset({P.DATA_QUALITY, P.RISK_VETO, P.COORDINATE}),
    M.LESSON_LEARNED: frozenset({P.PERFORMANCE}),
}


@dataclass
class Confidence:
    """Three different things, never averaged into one number (section 6 of the master instructions)."""
    data: float | None = None            # how sure the agent is its inputs are right
    analysis: float | None = None        # how sure it is the analysis is sound
    recommendation: float | None = None  # how sure it is the recommended action is right


class Severity(str, Enum):
    LOW = "LOW"
    MODERATE = "MODERATE"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


@dataclass
class AgentMessage:
    sender: str
    type: MessageType
    recipients: list[str] = field(default_factory=list)
    market_id: str | None = None
    strategy_id: str | None = None
    task_id: str | None = None           # decision or task this message belongs to
    findings: str = ""
    evidence: list[dict] = field(default_factory=list)      # each: {"source", "observed_at", "detail"}
    confidence: Confidence = field(default_factory=Confidence)
    assumptions: list[str] = field(default_factory=list)
    limitations: list[str] = field(default_factory=list)
    next_action: str = ""
    data: dict = field(default_factory=dict)                # structured body (a proposal, a verdict, ...)
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    ts: float = field(default_factory=time.time)

    def payload(self) -> dict:
        d = asdict(self)
        d["type"] = self.type.value
        d["role"] = CREW[self.sender].title
        return d


class PermissionDenied(PermissionError):
    pass


def can(agent_id: str, perm: Perm) -> bool:
    a = CREW.get(agent_id)
    return bool(a and perm in a.perms)


def post_message(log: EventLog, msg: AgentMessage) -> Event:
    """Check the sender may send this message type, then write it to the event log."""
    spec = CREW.get(msg.sender)
    bad = [r for r in msg.recipients if r not in CREW]
    allowed = spec is not None and bool(REQUIRED[msg.type] & spec.perms)
    if not allowed or bad:
        why = f"unknown recipients {bad}" if bad else f"{msg.sender} may not send {msg.type.value}"
        log.append(PERMISSION_DENIED, {"message": msg.payload() if spec else {"sender": msg.sender},
                                       "reason": why},
                   agent=msg.sender, decision_id=msg.task_id, market=msg.market_id)
        raise PermissionDenied(why)
    return log.append(msg.type.value, msg.payload(), agent=msg.sender, decision_id=msg.task_id,
                      market=msg.market_id, strategy_id=msg.strategy_id, event_id=msg.id, ts=msg.ts)

"""The paper broker: the only path from an approved decision to a paper fill.

execute() refuses unless
  1. the caller is allowed to execute (Sanji),
  2. the decision has Gandalf's TRADE_APPROVAL in the event log and no later TRADE_REJECTION,
  3. the risk engine passes the order now, against current prices and the current account.
Then it simulates the fill conservatively, records it in the ledger, and writes every step to the event log.
It has no network code: there is no way from here to a real exchange.
"""
from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field

from . import events as E
from .agents import CREW, Perm, PermissionDenied, can
from .events import EventLog
from .fees import MAKER_RATE, fee_cents
from .fills import FillResult, OrderBook, Trade, pick_book, simulate_resting, simulate_taker
from .ledger import Ledger
from .risk import KillSwitch, MarketView, OrderRequest, RiskLimits, RiskVerdict, check

PAPER_ORDER_SUBMITTED = "PAPER_ORDER_SUBMITTED"
ORDER_FILLED = "ORDER_FILLED"
ORDER_PARTIALLY_FILLED = "ORDER_PARTIALLY_FILLED"
ORDER_CANCELLED = "ORDER_CANCELLED"
ORDER_REJECTED = "ORDER_REJECTED"
ORDER_EXPIRED = "ORDER_EXPIRED"
POSITION_CLOSED = "POSITION_CLOSED"
ACCOUNT_REFILLED = "ACCOUNT_REFILLED"
RISK_CHECK = "RISK_CHECK"


@dataclass
class ExecResult:
    status: str                       # REJECTED, FILLED, PARTIAL_CANCELLED, CANCELLED, OPEN
    order_id: str | None
    verdict: RiskVerdict | None
    fill: FillResult | None = None
    reason: str = ""
    events: list[str] = field(default_factory=list)


class PaperBroker:
    def __init__(self, ledger: Ledger, log: EventLog, limits: RiskLimits, kill: KillSwitch, *,
                 latency_s: float = 1.0, depth_share: float = 0.5, max_book_wait_s: float = 5.0) -> None:
        self.ledger, self.log, self.limits, self.kill = ledger, log, limits, kill
        self.latency_s, self.depth_share, self.max_book_wait_s = latency_s, depth_share, max_book_wait_s

    # ------------------------------------------------------------------ approval
    def _approved(self, decision_id: str | None, approval_id: str | None, market: str) -> str | None:
        """Returns why the order is NOT approved, or None if it is."""
        if not decision_id or not approval_id:
            return "no decision or approval id"
        ev = self.log.get(approval_id)
        if ev is None or ev.kind != "TRADE_APPROVAL" or ev.agent != "gandalf":
            return "approval is not a TRADE_APPROVAL from Gandalf"
        if ev.decision_id != decision_id or ev.market != market:
            return "approval belongs to a different decision or market"
        later = [e for e in self.log.for_decision(decision_id) if e.seq > ev.seq and e.kind == "TRADE_REJECTION"]
        if later:
            return f"decision was rejected after approval by {later[-1].agent}"
        return None

    # ------------------------------------------------------------------ execution
    def execute(self, agent: str, req: OrderRequest, mkt: MarketView, *, approval_id: str,
                books_after: list[OrderBook] | None = None, now: float | None = None) -> ExecResult:
        now = time.time() if now is None else now
        ctx = {"decision_id": req.decision_id, "market": req.market}
        if not can(agent, Perm.PAPER_EXECUTE):
            self.log.append(E.PERMISSION_DENIED, {"reason": f"{agent} may not execute paper orders",
                                                  "order": asdict(req)}, agent=agent, **ctx)
            raise PermissionDenied(f"{agent} may not execute paper orders")
        why = self._approved(req.decision_id, approval_id, req.market)
        if why:
            ev = self.log.append(ORDER_REJECTED, {"reason": why, "order": asdict(req)}, agent=agent, **ctx)
            return ExecResult("REJECTED", None, None, reason=why, events=[ev.id])

        acct = self.ledger.view(req.account, now, {req.market: {"yes": mkt.book.best_bid("yes"),
                                                                "no": mkt.book.best_bid("no")}})
        verdict = check(req, acct, mkt, self.limits, now=now, kill_engaged=self.kill.engaged)
        rc = self.log.append(RISK_CHECK, {"approved": verdict.approved, "reasons": verdict.reasons,
                                          "max_loss_c": verdict.max_loss_c, "allowed_qty": verdict.allowed_qty,
                                          "checks": verdict.checks, "order": asdict(req)}, agent="thorin", **ctx)
        if not verdict.approved:
            oid = self.ledger.submit(req.account, req.market, req.side, req.kind, req.limit_c, req.qty,
                                     close_ts=req.close_ts, decision_id=req.decision_id, approval_id=approval_id, ts=now)
            self.ledger.set_status(oid, "REJECTED", "risk: " + verdict.summary(), now)
            ev = self.log.append(ORDER_REJECTED, {"order_id": oid, "reason": verdict.summary(), "codes":
                                                  [c for c, _ in verdict.reasons]}, agent=agent, **ctx)
            if any(c in ("max_loss_per_trade", "daily_loss", "aggregate_exposure", "kill_switch") for c, _ in verdict.reasons):
                self.log.append(E.RISK_WARNING, {"reason": verdict.summary()}, agent="thorin", **ctx)
            return ExecResult("REJECTED", oid, verdict, reason=verdict.summary(), events=[rc.id, ev.id])

        oid = self.ledger.submit(req.account, req.market, req.side, req.kind, req.limit_c, req.qty,
                                 close_ts=req.close_ts, decision_id=req.decision_id, approval_id=approval_id, ts=now)
        sub = self.log.append(PAPER_ORDER_SUBMITTED, {"order_id": oid, "order": asdict(req)}, agent=agent, **ctx)
        if req.kind == "resting":
            self.ledger.set_status(oid, "OPEN", ts=now)
            return ExecResult("OPEN", oid, verdict, events=[rc.id, sub.id])

        book = pick_book(books_after or [], now, self.latency_s, self.max_book_wait_s)
        res = simulate_taker(req.side, req.limit_c, req.qty, book, decided_ts=now, latency_s=self.latency_s,
                             depth_share=self.depth_share, fee_rate=mkt.fee_rate)
        res = self._cap_to_limit(res)
        ids = [rc.id, sub.id]
        ids += self._record(oid, res, "taker", (book.ts if book else now), agent, ctx)
        if res.unfilled:
            self.ledger.set_status(oid, "CANCELLED", res.reason or "unfilled remainder (immediate-or-cancel)",
                                   book.ts if book else now)
            ids.append(self.log.append(ORDER_CANCELLED, {"order_id": oid, "unfilled": res.unfilled,
                                                         "reason": res.reason}, agent=agent, **ctx).id)
        status = "FILLED" if not res.unfilled else ("PARTIAL_CANCELLED" if res.filled else "CANCELLED")
        return ExecResult(status, oid, verdict, res, res.reason, ids)

    def _cap_to_limit(self, res: FillResult) -> FillResult:
        """Fees are charged per fill, so a sweep across levels can cost a cent more than the check assumed.
        Drop contracts from the last level until cost + fees fit the per-trade limit."""
        from fractions import Fraction
        cap = self.limits.max_loss_per_trade_c
        rate = Fraction(res.assumptions.get("fee_rate", "7/100"))
        fills = list(res.fills)
        while fills and sum(p * q + f for p, q, f in fills) > cap:
            p, q, _ = fills[-1]
            fills[-1] = (p, q - 1, fee_cents(q - 1, p, rate)) if q > 1 else None
            fills = [f for f in fills if f]
            res.unfilled += 1
            res.reason = res.reason or "trimmed so cost and fees fit the per-trade limit"
        res.fills = fills
        return res

    def _record(self, oid: str, res: FillResult, liquidity: str, ts: float, agent: str, ctx: dict) -> list[str]:
        ids = []
        for price, qty, fee in res.fills:
            self.ledger.fill(oid, price, qty, fee, liquidity, ts=ts, assumptions=res.assumptions)
            o = self.ledger.order(oid)
            kind = ORDER_FILLED if o["status"] == "FILLED" else ORDER_PARTIALLY_FILLED
            ids.append(self.log.append(kind, {"order_id": oid, "price_c": price, "qty": qty, "fee_c": fee,
                                              "liquidity": liquidity, "assumptions": res.assumptions},
                                       agent=agent, **ctx).id)
        return ids

    def process_tape(self, order_id: str, tape: list[Trade], *, until: float, agent: str = "sanji") -> FillResult:
        """Fill a resting order from the trade tape up to `until` (its cancel or expiry time)."""
        o = self.ledger.order(order_id)
        left = o["qty"] - o["filled_qty"]
        res = simulate_resting(o["side"], o["limit_c"], left, tape, placed_ts=o["ts"], end_ts=until,
                               fee_rate=MAKER_RATE)
        self._record(order_id, res, "maker", until, agent, {"decision_id": o["decision_id"], "market": o["market"]})
        return res

    def cancel(self, order_id: str, reason: str, *, agent: str = "sanji", now: float | None = None) -> None:
        o = self.ledger.order(order_id)
        self.ledger.set_status(order_id, "CANCELLED", reason, now)
        self.log.append(ORDER_CANCELLED, {"order_id": order_id, "reason": reason}, agent=agent,
                        decision_id=o["decision_id"], market=o["market"])

    # ------------------------------------------------------------------ settlement
    def settle(self, market: str, result: str, *, now: float | None = None) -> list:
        now = time.time() if now is None else now
        expiring = [oid for (oid,) in self.ledger.con.execute(
            "SELECT id FROM orders WHERE market = ? AND status IN ('SUBMITTED','OPEN','PARTIAL')", (market,))]
        closed = self.ledger.settle(market, result, now)
        for oid in expiring:
            self.log.append(ORDER_EXPIRED, {"order_id": oid, "reason": "market settled"}, market=market)
        accounts = set()
        for p in closed:
            accounts.add(p.account)
            self.log.append(POSITION_CLOSED, {"account": p.account, "side": p.side, "qty": p.qty, "cost_c": p.cost_c,
                                              "fees_c": p.fees_c, "payout_c": p.payout_c, "realized_c": p.realized_c,
                                              "result": result}, market=market)
        for a in sorted(accounts):
            self.ledger.mark(a, now)
            if self.ledger.refill_if_needed(a, now):
                self.log.append(ACCOUNT_REFILLED, {"account": a, "amount_c": self.ledger.account(a)["refill_c"],
                                                   "reason": "paper account ran out"})
        return closed


def agent_names() -> dict:
    return {k: v.name for k, v in CREW.items()}

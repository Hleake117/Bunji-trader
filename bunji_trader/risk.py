"""The deterministic risk engine (Thorin's rules in code).

check() is a pure function: same inputs, same verdict. The paper broker calls it immediately before every
order, so a trade approved earlier is checked again against current prices and cash. No agent can change
the limits: they live in risk_limits.json and change only through change_limits(), which needs the owner's
typed confirmation and writes every change to a history file.

All money is integer cents.
"""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field, fields
from fractions import Fraction
from pathlib import Path

from .fees import TAKER_RATE, fee_cents
from .fills import OrderBook
from .ledger import AccountView

CONFIRM_TEXT = "CHANGE RISK LIMITS"
RELEASE_TEXT = "RELEASE KILL SWITCH"
DATA_STATUSES = ("VALID", "WARNING", "DEGRADED", "INVALID", "STALE")


@dataclass
class RiskLimits:
    initial_capital_c: int = 5000            # $50 paper account (owner, Dec 8)
    refill_c: int = 1000                     # $10 when it runs out (owner, Dec 8)
    max_loss_per_trade_c: int = 100          # $1 (owner, Dec 9)
    daily_loss_limit_c: int = 300            # $3 a New York day, settled losses + what is still at risk (owner, Dec 9)
    max_aggregate_exposure_c: int = 300      # everything at risk at once
    max_exposure_per_market_c: int = 100
    max_concurrent_positions: int = 3
    max_order_contracts: int = 100
    max_same_direction_per_window: int = 2   # crypto 15-minute windows move together
    max_spread_c: int = 6
    min_depth_contracts: int = 1
    max_data_age_s: float = 5.0
    min_secs_to_close: float = 60.0
    allowed_data_statuses: list = field(default_factory=lambda: ["VALID"])
    max_drawdown_c: int | None = None        # off: the owner's refill rule lets the account trade down to zero

    @staticmethod
    def load(path: str | Path) -> "RiskLimits":
        p = Path(path)
        if not p.exists():
            lim = RiskLimits()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({"limits": asdict(lim), "approved": "owner approved $50 start, $10 refill, "
                                     "$1 per trade, $3 daily loss (Dec 8-9 2026)", "ts": time.time()}, indent=2))
            return lim
        data = json.loads(p.read_text())["limits"]
        known = {f.name for f in fields(RiskLimits)}
        return RiskLimits(**{k: v for k, v in data.items() if k in known})


class RiskChangeRefused(PermissionError):
    pass


def change_limits(path: str | Path, updates: dict, *, confirm: str, who: str, why: str) -> RiskLimits:
    """Owner-only. Agents can never call this successfully: their ids are refused."""
    from .agents import CREW
    if who in CREW:
        raise RiskChangeRefused(f"agent {who} cannot change risk limits")
    if confirm != CONFIRM_TEXT:
        raise RiskChangeRefused(f"type {CONFIRM_TEXT!r} to change risk limits")
    cur = RiskLimits.load(path)
    known = {f.name for f in fields(RiskLimits)}
    bad = [k for k in updates if k not in known]
    if bad:
        raise ValueError(f"unknown limits {bad}")
    new = RiskLimits(**{**asdict(cur), **updates})
    p = Path(path)
    p.write_text(json.dumps({"limits": asdict(new), "approved": f"{who}: {why}", "ts": time.time()}, indent=2))
    with p.with_name(p.stem + "_history.jsonl").open("a") as h:
        h.write(json.dumps({"ts": time.time(), "who": who, "why": why, "before": asdict(cur), "after": asdict(new)}) + "\n")
    return new


class KillSwitch:
    """A flag file. While it exists, the risk engine refuses every new order."""
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    @property
    def engaged(self) -> bool:
        return self.path.exists()

    def engage(self, reason: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"ts": time.time(), "reason": reason}))

    def release(self, confirm: str) -> None:
        if confirm != RELEASE_TEXT:
            raise RiskChangeRefused(f"type {RELEASE_TEXT!r} to release the kill switch")
        self.path.unlink(missing_ok=True)


@dataclass
class OrderRequest:
    account: str
    market: str
    side: str                 # "yes" or "no"
    limit_c: int
    qty: int
    close_ts: float
    kind: str = "taker"
    decision_id: str | None = None
    window: str | None = None  # markets sharing a window and direction count together (e.g. the close time)
    direction: str | None = None  # "up" / "down" for up/down markets


@dataclass
class MarketView:
    market: str
    close_ts: float
    data_status: str
    book: OrderBook
    fee_rate: Fraction = TAKER_RATE
    open: bool = True


@dataclass
class RiskVerdict:
    approved: bool
    reasons: list[tuple[str, str]]      # (code, plain-English reason) for every failed check
    max_loss_c: int                     # worst case for the order as asked
    allowed_qty: int                    # the most contracts that would pass the money limits right now
    checks: dict

    def summary(self) -> str:
        return "approved" if self.approved else "; ".join(t for _, t in self.reasons)


def _worst_case(qty: int, price_c: int, rate) -> int:
    return qty * price_c + fee_cents(qty, price_c, rate)


def check(req: OrderRequest, acct: AccountView, mkt: MarketView, limits: RiskLimits, *, now: float,
          kill_engaged: bool) -> RiskVerdict:
    r: list[tuple[str, str]] = []
    if kill_engaged:
        r.append(("kill_switch", "the kill switch is on"))
    if req.side not in ("yes", "no") or not (1 <= req.limit_c <= 99) or req.qty < 1:
        r.append(("bad_order", "side must be yes/no, price 1-99 cents, at least 1 contract"))
        return RiskVerdict(False, r, 0, 0, {})
    if req.qty > limits.max_order_contracts:
        r.append(("order_size", f"{req.qty} contracts is over the {limits.max_order_contracts} order limit"))
    # data and market
    if mkt.data_status not in limits.allowed_data_statuses:
        r.append(("data_quality", f"data status is {mkt.data_status}"))
    age = now - mkt.book.ts
    if age > limits.max_data_age_s or age < -1:
        r.append(("stale_data", f"order book is {age:.1f}s old (limit {limits.max_data_age_s:g}s)"))
    if not mkt.open:
        r.append(("market_closed", "market is not open"))
    if mkt.close_ts - now < limits.min_secs_to_close:
        r.append(("too_late", f"{max(0, mkt.close_ts - now):.0f}s to close (minimum {limits.min_secs_to_close:g}s)"))
    ask, bid = mkt.book.best_ask(req.side), mkt.book.best_bid(req.side)
    if ask is None:
        r.append(("no_liquidity", "nobody is offering this side"))
    elif bid is not None and ask - bid > limits.max_spread_c:
        r.append(("spread", f"spread is {ask - bid}c (limit {limits.max_spread_c}c)"))
    depth = mkt.book.depth_at_or_better(req.side, req.limit_c)
    if depth < limits.min_depth_contracts:
        r.append(("depth", f"{depth} contracts available at or below {req.limit_c}c"))
    # money
    worst = _worst_case(req.qty, req.limit_c, mkt.fee_rate)
    open_risk = acct.open_max_loss_c
    in_market = sum(p.max_loss_c for p in acct.open_positions if p.market == req.market)
    daily_used = max(0, -acct.realized_today_c) + open_risk

    def money_ok(q: int) -> list[tuple[str, str]]:
        w = _worst_case(q, req.limit_c, mkt.fee_rate)
        out = []
        if w > limits.max_loss_per_trade_c:
            out.append(("max_loss_per_trade", f"worst case ${w/100:.2f} is over the ${limits.max_loss_per_trade_c/100:.2f} per-trade limit"))
        if w > acct.free_cash_c:
            out.append(("cash", f"needs ${w/100:.2f}; ${acct.free_cash_c/100:.2f} of paper cash is free"))
        if daily_used + w > limits.daily_loss_limit_c:
            out.append(("daily_loss", f"today's losses and open risk would reach ${(daily_used + w)/100:.2f} "
                                      f"(limit ${limits.daily_loss_limit_c/100:.2f})"))
        if open_risk + w > limits.max_aggregate_exposure_c:
            out.append(("aggregate_exposure", f"total at risk would be ${(open_risk + w)/100:.2f} "
                                              f"(limit ${limits.max_aggregate_exposure_c/100:.2f})"))
        if in_market + w > limits.max_exposure_per_market_c:
            out.append(("market_exposure", f"this market would carry ${(in_market + w)/100:.2f} "
                                           f"(limit ${limits.max_exposure_per_market_c/100:.2f})"))
        return out

    r += money_ok(req.qty)
    allowed = next((q for q in range(req.qty, 0, -1) if not money_ok(q)), 0)
    markets_open = {p.market for p in acct.open_positions}
    if req.market not in markets_open and len(markets_open) >= limits.max_concurrent_positions:
        r.append(("concurrent_positions", f"{len(markets_open)} positions open (limit {limits.max_concurrent_positions})"))
    if req.window and req.direction:
        same = sum(1 for p in acct.open_positions
                   if p.close_ts == req.close_ts and _direction(p.side) == req.direction and p.market != req.market)
        if same >= limits.max_same_direction_per_window:
            r.append(("correlated", f"{same} {req.direction} positions already open in this window "
                                    f"(limit {limits.max_same_direction_per_window})"))
    if limits.max_drawdown_c is not None and acct.peak_perf_c - acct.perf_c >= limits.max_drawdown_c:
        r.append(("drawdown", f"drawdown ${(acct.peak_perf_c - acct.perf_c)/100:.2f} reached the limit"))
    checks = {"worst_case_c": worst, "open_risk_c": open_risk, "daily_used_c": daily_used, "free_cash_c": acct.free_cash_c,
              "ask_c": ask, "bid_c": bid, "depth": depth, "book_age_s": round(age, 3), "data_status": mkt.data_status}
    return RiskVerdict(not r, r, worst, allowed, checks)


def _direction(side: str) -> str:
    return "up" if side == "yes" else "down"

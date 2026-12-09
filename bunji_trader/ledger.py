"""The paper account. One ledger, one set of formulas, all money in integer cents.

Cash is never stored as a balance. It is the sum of immutable cash entries (deposits, refills, purchases,
fees, payouts), so every number can be rebuilt from history. Fills and settlements are immutable too; an
order's status changes, but every change is also written to order_events. audit() rebuilds the account from
its entries and fails loudly if anything disagrees.

Phase 1 scope: buy YES or NO and hold to settlement (the 15-minute markets settle within minutes).
Selling before settlement comes with exits in Phase 2.
"""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (id TEXT PRIMARY KEY, name TEXT, created_ts REAL,
  initial_c INTEGER NOT NULL, refill_c INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS cash_entries (seq INTEGER PRIMARY KEY AUTOINCREMENT, account TEXT NOT NULL, ts REAL NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('DEPOSIT','REFILL','BUY','FEE','PAYOUT')),
  amount_c INTEGER NOT NULL, order_id TEXT, market TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS orders (id TEXT PRIMARY KEY, account TEXT NOT NULL, ts REAL NOT NULL, market TEXT NOT NULL,
  side TEXT NOT NULL CHECK (side IN ('yes','no')), kind TEXT NOT NULL CHECK (kind IN ('taker','resting')),
  limit_c INTEGER NOT NULL, qty INTEGER NOT NULL, close_ts REAL, decision_id TEXT, approval_id TEXT,
  status TEXT NOT NULL, status_ts REAL, reason TEXT, filled_qty INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS order_events (seq INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT NOT NULL, ts REAL NOT NULL,
  status TEXT NOT NULL, reason TEXT);
CREATE TABLE IF NOT EXISTS fills (id TEXT PRIMARY KEY, order_id TEXT NOT NULL, account TEXT NOT NULL, market TEXT NOT NULL,
  side TEXT NOT NULL, ts REAL NOT NULL, price_c INTEGER NOT NULL, qty INTEGER NOT NULL, fee_c INTEGER NOT NULL,
  liquidity TEXT NOT NULL, assumptions TEXT);
CREATE TABLE IF NOT EXISTS settlements (market TEXT PRIMARY KEY, result TEXT NOT NULL CHECK (result IN ('yes','no')),
  ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS equity_marks (seq INTEGER PRIMARY KEY AUTOINCREMENT, account TEXT, ts REAL,
  equity_c INTEGER, perf_c INTEGER);
CREATE INDEX IF NOT EXISTS fills_acct ON fills(account, market);
CREATE INDEX IF NOT EXISTS cash_acct ON cash_entries(account, seq);
"""
for _t in ("cash_entries", "order_events", "fills", "settlements", "equity_marks"):
    SCHEMA += (f"CREATE TRIGGER IF NOT EXISTS {_t}_no_update BEFORE UPDATE ON {_t} "
               f"BEGIN SELECT RAISE(ABORT, '{_t} is append-only'); END;\n"
               f"CREATE TRIGGER IF NOT EXISTS {_t}_no_delete BEFORE DELETE ON {_t} "
               f"BEGIN SELECT RAISE(ABORT, '{_t} is append-only'); END;\n")

OPEN_STATUSES = ("SUBMITTED", "OPEN", "PARTIAL")
FINAL_STATUSES = ("FILLED", "CANCELLED", "REJECTED", "EXPIRED")
TRANSITIONS = {
    "SUBMITTED": {"OPEN", "PARTIAL", "FILLED", "CANCELLED", "REJECTED", "EXPIRED"},
    "OPEN": {"PARTIAL", "FILLED", "CANCELLED", "EXPIRED"},
    "PARTIAL": {"PARTIAL", "FILLED", "CANCELLED", "EXPIRED"},
}


class LedgerError(Exception):
    pass


@dataclass
class Position:
    account: str
    market: str
    side: str
    qty: int
    cost_c: int            # what the contracts cost, fees excluded
    fees_c: int
    close_ts: float | None
    first_ts: float
    settled: bool = False
    result: str | None = None
    payout_c: int = 0
    settled_ts: float | None = None

    @property
    def max_loss_c(self) -> int:           # a long binary position can lose what it cost plus fees
        return self.cost_c + self.fees_c

    @property
    def realized_c(self) -> int | None:
        return self.payout_c - self.cost_c - self.fees_c if self.settled else None


@dataclass
class AccountView:
    account: str
    ts: float
    cash_c: int
    reserved_c: int                         # cash held by resting orders (price + worst-case fee)
    open_positions: list[Position]
    open_orders: int
    equity_c: int                           # cash + open positions marked at the bid (0 if no bid)
    net_deposits_c: int
    perf_c: int                             # equity minus everything deposited: profit or loss so far
    peak_perf_c: int
    realized_today_c: int                   # settled P&L today, New York day
    fees_today_c: int
    settled_positions: list[Position] = field(default_factory=list)

    @property
    def free_cash_c(self) -> int:
        return self.cash_c - self.reserved_c

    @property
    def open_max_loss_c(self) -> int:
        return sum(p.max_loss_c for p in self.open_positions)


def et_day(ts: float) -> str:
    return datetime.fromtimestamp(ts, ET).strftime("%Y-%m-%d")


class Ledger:
    def __init__(self, con: sqlite3.Connection) -> None:
        self.con = con
        con.executescript(SCHEMA)

    # ---------------------------------------------------------------- accounts and cash
    def open_account(self, account: str, initial_c: int, refill_c: int, name: str = "", ts: float | None = None) -> None:
        if self.con.execute("SELECT 1 FROM accounts WHERE id = ?", (account,)).fetchone():
            raise LedgerError(f"account {account} exists")
        ts = time.time() if ts is None else ts
        self.con.execute("INSERT INTO accounts VALUES (?,?,?,?,?)", (account, name or account, ts, initial_c, refill_c))
        self._cash(account, ts, "DEPOSIT", initial_c, note="initial paper capital")
        self.con.commit()

    def account(self, account: str) -> dict:
        r = self.con.execute("SELECT id, name, created_ts, initial_c, refill_c FROM accounts WHERE id = ?", (account,)).fetchone()
        if not r:
            raise LedgerError(f"no account {account}")
        return dict(zip(("id", "name", "created_ts", "initial_c", "refill_c"), r))

    def _cash(self, account, ts, kind, amount_c, order_id=None, market=None, note=None) -> None:
        if not isinstance(amount_c, int):
            raise LedgerError("amounts are integer cents")
        self.con.execute("INSERT INTO cash_entries (account, ts, kind, amount_c, order_id, market, note) VALUES (?,?,?,?,?,?,?)",
                         (account, ts, kind, amount_c, order_id, market, note))

    def cash_c(self, account: str) -> int:
        return self.con.execute("SELECT COALESCE(SUM(amount_c), 0) FROM cash_entries WHERE account = ?", (account,)).fetchone()[0]

    def net_deposits_c(self, account: str) -> int:
        return self.con.execute("SELECT COALESCE(SUM(amount_c), 0) FROM cash_entries WHERE account = ? "
                                "AND kind IN ('DEPOSIT','REFILL')", (account,)).fetchone()[0]

    # ---------------------------------------------------------------- orders
    def submit(self, account: str, market: str, side: str, kind: str, limit_c: int, qty: int, *,
               close_ts: float | None = None, decision_id: str | None = None, approval_id: str | None = None,
               ts: float | None = None, order_id: str | None = None) -> str:
        self.account(account)
        if side not in ("yes", "no") or kind not in ("taker", "resting"):
            raise LedgerError("bad side or kind")
        if not (1 <= limit_c <= 99) or qty < 1:
            raise LedgerError("limit must be 1-99 cents and qty at least 1")
        if self.con.execute("SELECT 1 FROM settlements WHERE market = ?", (market,)).fetchone():
            raise LedgerError(f"{market} has already settled")
        ts = time.time() if ts is None else ts
        oid = order_id or uuid.uuid4().hex
        self.con.execute("INSERT INTO orders (id, account, ts, market, side, kind, limit_c, qty, close_ts, decision_id, "
                         "approval_id, status, status_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?, 'SUBMITTED', ?)",
                         (oid, account, ts, market, side, kind, limit_c, qty, close_ts, decision_id, approval_id, ts))
        self.con.execute("INSERT INTO order_events (order_id, ts, status, reason) VALUES (?,?,?,?)", (oid, ts, "SUBMITTED", None))
        self.con.commit()
        return oid

    def order(self, order_id: str) -> dict:
        cur = self.con.execute("SELECT * FROM orders WHERE id = ?", (order_id,))
        r = cur.fetchone()
        if not r:
            raise LedgerError(f"no order {order_id}")
        return dict(zip([c[0] for c in cur.description], r))

    def set_status(self, order_id: str, status: str, reason: str | None = None, ts: float | None = None) -> None:
        o = self.order(order_id)
        if status not in TRANSITIONS.get(o["status"], set()):
            raise LedgerError(f"order {order_id}: {o['status']} -> {status} is not allowed")
        ts = time.time() if ts is None else ts
        self.con.execute("UPDATE orders SET status = ?, status_ts = ?, reason = COALESCE(?, reason) WHERE id = ?",
                         (status, ts, reason, order_id))
        self.con.execute("INSERT INTO order_events (order_id, ts, status, reason) VALUES (?,?,?,?)", (order_id, ts, status, reason))
        self.con.commit()

    def fill(self, order_id: str, price_c: int, qty: int, fee_c: int, liquidity: str, *,
             ts: float | None = None, assumptions: dict | None = None) -> str:
        o = self.order(order_id)
        if o["status"] not in OPEN_STATUSES:
            raise LedgerError(f"order {order_id} is {o['status']}; it cannot fill")
        if qty < 1 or o["filled_qty"] + qty > o["qty"]:
            raise LedgerError("fill would exceed the order size")
        if price_c > o["limit_c"] or not 1 <= price_c <= 99:
            raise LedgerError(f"fill at {price_c}c breaks the {o['limit_c']}c limit")
        if fee_c < 0 or liquidity not in ("taker", "maker"):
            raise LedgerError("bad fee or liquidity")
        ts = time.time() if ts is None else ts
        cost = price_c * qty
        if self.cash_c(o["account"]) < cost + fee_c:
            raise LedgerError("not enough paper cash for this fill")
        fid = uuid.uuid4().hex
        self.con.execute("INSERT INTO fills VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                         (fid, order_id, o["account"], o["market"], o["side"], ts, price_c, qty, fee_c, liquidity,
                          json.dumps(assumptions or {}, sort_keys=True)))
        self._cash(o["account"], ts, "BUY", -cost, order_id, o["market"])
        if fee_c:
            self._cash(o["account"], ts, "FEE", -fee_c, order_id, o["market"])
        filled = o["filled_qty"] + qty
        self.con.execute("UPDATE orders SET filled_qty = ? WHERE id = ?", (filled, order_id))
        self.con.commit()
        self.set_status(order_id, "FILLED" if filled == o["qty"] else "PARTIAL", ts=ts)
        return fid

    # ---------------------------------------------------------------- settlement and refills
    def settle(self, market: str, result: str, ts: float | None = None) -> list[Position]:
        """Pay $1 per winning contract, close every open order on the market, and return the closed positions."""
        if result not in ("yes", "no"):
            raise LedgerError(f"unknown result {result!r}")
        ts = time.time() if ts is None else ts
        if self.con.execute("SELECT 1 FROM settlements WHERE market = ?", (market,)).fetchone():
            raise LedgerError(f"{market} already settled")
        for (oid,) in self.con.execute(f"SELECT id FROM orders WHERE market = ? AND status IN {OPEN_STATUSES}", (market,)).fetchall():
            self.set_status(oid, "EXPIRED", "market settled", ts)
        self.con.execute("INSERT INTO settlements VALUES (?,?,?)", (market, result, ts))
        closed = self._positions(market=market, include_settled=True)
        for p in closed:
            if p.payout_c:
                self._cash(p.account, ts, "PAYOUT", p.payout_c, market=market,
                           note=f"{p.qty} winning {p.side.upper()} contracts")
        self.con.commit()
        return closed

    def refill_if_needed(self, account: str, ts: float | None = None, smallest_order_c: int = 2) -> bool:
        """When the account has run out (nothing open and too little cash for the smallest order: 1 contract at
        1 cent plus its 1 cent fee), add the refill amount as a REFILL entry. Refills are deposits, never profit."""
        ts = time.time() if ts is None else ts
        if self._positions(account=account) or self._open_orders(account) or self.cash_c(account) >= smallest_order_c:
            return False
        acct = self.account(account)
        self._cash(account, ts, "REFILL", acct["refill_c"], note="paper account ran out")
        self.con.commit()
        return True

    # ---------------------------------------------------------------- views
    def _open_orders(self, account: str) -> list[dict]:
        cur = self.con.execute(f"SELECT * FROM orders WHERE account = ? AND status IN {OPEN_STATUSES}", (account,))
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

    def _positions(self, account: str | None = None, market: str | None = None, include_settled: bool = False) -> list[Position]:
        q = ("SELECT f.account, f.market, f.side, SUM(f.qty), SUM(f.price_c * f.qty), SUM(f.fee_c), MIN(f.ts), "
             "MAX(o.close_ts), s.result, s.ts FROM fills f JOIN orders o ON o.id = f.order_id "
             "LEFT JOIN settlements s ON s.market = f.market WHERE 1=1")
        args: list = []
        if account:
            q += " AND f.account = ?"; args.append(account)
        if market:
            q += " AND f.market = ?"; args.append(market)
        if not include_settled:
            q += " AND s.result IS NULL"
        q += " GROUP BY f.account, f.market, f.side ORDER BY MIN(f.ts)"
        out = []
        for acct, mkt, side, qty, cost, fees, first, close_ts, result, sts in self.con.execute(q, args):
            p = Position(acct, mkt, side, qty, cost, fees, close_ts, first)
            if result is not None:
                p.settled, p.result, p.settled_ts = True, result, sts
                p.payout_c = 100 * qty if side == result else 0
            out.append(p)
        return out

    def positions(self, account: str, include_settled: bool = False) -> list[Position]:
        return self._positions(account=account, include_settled=include_settled)

    def view(self, account: str, ts: float | None = None, marks: dict | None = None) -> AccountView:
        """marks: {market: {"yes": bid_c, "no": bid_c}}. Open positions are valued at the bid, 0 if unknown."""
        ts = time.time() if ts is None else ts
        marks = marks or {}
        cash = self.cash_c(account)
        reserved = 0
        from .fees import fee_cents
        orders = self._open_orders(account)
        for o in orders:
            if o["kind"] == "resting":
                left = o["qty"] - o["filled_qty"]
                reserved += o["limit_c"] * left + fee_cents(left, o["limit_c"])
        open_pos = self._positions(account=account)
        settled = [p for p in self._positions(account=account, include_settled=True) if p.settled]
        mtm = sum(p.qty * int((marks.get(p.market) or {}).get(p.side) or 0) for p in open_pos)
        equity = cash + mtm
        net_dep = self.net_deposits_c(account)
        perf = equity - net_dep
        peak = self.con.execute("SELECT MAX(perf_c) FROM equity_marks WHERE account = ?", (account,)).fetchone()[0]
        peak = max(perf, peak if peak is not None else 0, 0)
        today = et_day(ts)
        realized_today = sum(p.realized_c for p in settled if et_day(p.settled_ts) == today)
        fees_today = self.con.execute("SELECT COALESCE(SUM(-amount_c), 0) FROM cash_entries WHERE account = ? AND kind = 'FEE' "
                                      "AND ts >= ?", (account, _day_start(ts))).fetchone()[0]
        return AccountView(account, ts, cash, reserved, open_pos, len(orders), equity, net_dep, perf, peak,
                           realized_today, fees_today, settled)

    def mark(self, account: str, ts: float | None = None, marks: dict | None = None) -> AccountView:
        """Record an equity point (for drawdown and the equity curve)."""
        v = self.view(account, ts, marks)
        self.con.execute("INSERT INTO equity_marks (account, ts, equity_c, perf_c) VALUES (?,?,?,?)",
                         (account, v.ts, v.equity_c, v.perf_c))
        self.con.commit()
        return v

    # ---------------------------------------------------------------- audit
    def audit(self, account: str) -> dict:
        """Rebuild the account from its entries and check every relationship. Raises LedgerError on any mismatch."""
        problems = []
        for oid, qty, filled, status in self.con.execute("SELECT id, qty, filled_qty, status FROM orders WHERE account = ?", (account,)):
            got = self.con.execute("SELECT COALESCE(SUM(qty), 0) FROM fills WHERE order_id = ?", (oid,)).fetchone()[0]
            if got != filled:
                problems.append(f"order {oid}: filled_qty {filled} but fills sum to {got}")
            if filled > qty:
                problems.append(f"order {oid}: overfilled")
            if status == "FILLED" and filled != qty:
                problems.append(f"order {oid}: FILLED with {filled}/{qty}")
            last = self.con.execute("SELECT status FROM order_events WHERE order_id = ? ORDER BY seq DESC LIMIT 1", (oid,)).fetchone()
            if not last or last[0] != status:
                problems.append(f"order {oid}: status {status} not matched by its last event {last}")
        buys = -self.con.execute("SELECT COALESCE(SUM(amount_c),0) FROM cash_entries WHERE account=? AND kind='BUY'", (account,)).fetchone()[0]
        fees = -self.con.execute("SELECT COALESCE(SUM(amount_c),0) FROM cash_entries WHERE account=? AND kind='FEE'", (account,)).fetchone()[0]
        f_cost, f_fee = self.con.execute("SELECT COALESCE(SUM(price_c*qty),0), COALESCE(SUM(fee_c),0) FROM fills WHERE account=?", (account,)).fetchone()
        if (buys, fees) != (f_cost, f_fee):
            problems.append(f"cash entries (buys {buys}, fees {fees}) disagree with fills ({f_cost}, {f_fee})")
        payouts = self.con.execute("SELECT COALESCE(SUM(amount_c),0) FROM cash_entries WHERE account=? AND kind='PAYOUT'", (account,)).fetchone()[0]
        expect = sum(p.payout_c for p in self._positions(account=account, include_settled=True) if p.settled)
        if payouts != expect:
            problems.append(f"payouts {payouts} but settled winners are worth {expect}")
        cash = self.cash_c(account)
        if cash < 0:
            problems.append(f"cash is negative ({cash})")
        rebuilt = self.net_deposits_c(account) - f_cost - f_fee + payouts
        if rebuilt != cash:
            problems.append(f"cash {cash} != deposits - costs - fees + payouts = {rebuilt}")
        if problems:
            raise LedgerError("; ".join(problems))
        settled = [p for p in self._positions(account=account, include_settled=True) if p.settled]
        return {"cash_c": cash, "net_deposits_c": self.net_deposits_c(account), "cost_c": f_cost, "fees_c": f_fee,
                "payouts_c": payouts, "realized_c": sum(p.realized_c for p in settled), "settled_positions": len(settled),
                "open_positions": len(self._positions(account=account))}


def _day_start(ts: float) -> float:
    d = datetime.fromtimestamp(ts, ET)
    return d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

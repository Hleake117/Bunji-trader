"""The conservative fill model. A price on a chart is not a fill.

Taker orders (immediate-or-cancel at a limit) fill only against the order book seen after a modeled delay,
only at levels at or better than the limit, and only against a share of the displayed size, because other
traders race for the same contracts. Whatever doesn't fill is cancelled.

Resting orders fill only when Kalshi's trade tape shows a trade strictly THROUGH the order's price. A trade at
the order's own price is not counted, because the queue position is unknown. Every fill carries the
assumptions it used.

Kalshi's book lists bids on both sides. A YES ask at P exists when someone bids NO at 100 - P.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction

from .fees import MAKER_RATE, TAKER_RATE, fee_cents


@dataclass
class OrderBook:
    ts: float
    yes_bids: list[tuple[int, int]]      # (price_c, contracts), any order
    no_bids: list[tuple[int, int]]

    def bids(self, side: str) -> list[tuple[int, int]]:
        lv = self.yes_bids if side == "yes" else self.no_bids
        return sorted(((p, q) for p, q in lv if q > 0), reverse=True)

    def asks(self, side: str) -> list[tuple[int, int]]:
        other = self.no_bids if side == "yes" else self.yes_bids
        return sorted((100 - p, q) for p, q in other if q > 0)

    def best_bid(self, side: str) -> int | None:
        b = self.bids(side)
        return b[0][0] if b else None

    def best_ask(self, side: str) -> int | None:
        a = self.asks(side)
        return a[0][0] if a else None

    def depth_at_or_better(self, side: str, limit_c: int) -> int:
        return sum(q for p, q in self.asks(side) if p <= limit_c)


@dataclass
class Trade:
    ts: float
    yes_price_c: int
    qty: int


@dataclass
class FillResult:
    fills: list[tuple[int, int, int]] = field(default_factory=list)   # (price_c, qty, fee_c)
    unfilled: int = 0
    reason: str = ""
    assumptions: dict = field(default_factory=dict)

    @property
    def filled(self) -> int:
        return sum(q for _, q, _ in self.fills)


def pick_book(books: list[OrderBook], decided_ts: float, latency_s: float, max_wait_s: float = 5.0) -> OrderBook | None:
    """The first book seen at least latency_s after the decision, and no later than max_wait_s after it."""
    for b in sorted(books, key=lambda b: b.ts):
        if decided_ts + latency_s <= b.ts <= decided_ts + max_wait_s:
            return b
    return None


def simulate_taker(side: str, limit_c: int, qty: int, book: OrderBook | None, *, decided_ts: float,
                   latency_s: float = 1.0, depth_share: float = 0.5,
                   fee_rate: Fraction = TAKER_RATE) -> FillResult:
    a = {"model": "taker IOC", "latency_s": latency_s, "depth_share": depth_share,
         "book_ts": book.ts if book else None, "book_delay_s": round(book.ts - decided_ts, 3) if book else None,
         "fee_rate": str(fee_rate)}
    if book is None:
        return FillResult([], qty, "no order book after the modeled delay", a)
    left, out = qty, []
    for price, size in book.asks(side):
        if price > limit_c or left == 0:
            break
        take = min(left, int(size * depth_share))
        if take <= 0:
            continue
        out.append((price, take, fee_cents(take, price, fee_rate)))
        left -= take
    why = "" if left == 0 else ("no contracts at or below the limit" if not out else "only part of the size was available")
    return FillResult(out, left, why, a)


def simulate_resting(side: str, limit_c: int, qty: int, tape: list[Trade], *, placed_ts: float, end_ts: float,
                     fee_rate: Fraction = MAKER_RATE) -> FillResult:
    """A resting bid fills only on trades strictly through its price between placement and cancel/expiry."""
    a = {"model": "resting bid, fills on trades through the price only", "placed_ts": placed_ts, "end_ts": end_ts,
         "fee_rate": str(fee_rate)}
    left, out = qty, []
    for t in sorted(tape, key=lambda t: t.ts):
        if not (placed_ts < t.ts <= end_ts) or left == 0:
            continue
        side_price = t.yes_price_c if side == "yes" else 100 - t.yes_price_c
        if side_price < limit_c:
            take = min(left, t.qty)
            out.append((limit_c, take, fee_cents(take, limit_c, fee_rate) if fee_rate else 0))
            left -= take
    return FillResult(out, left, "" if left == 0 else "the tape never traded through the price for the rest", a)

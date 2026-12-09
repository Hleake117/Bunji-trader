"""What the crew sees about one market at one moment. Built from the engine's live state or from history."""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from .fees import TAKER_RATE
from .fills import OrderBook

# Settlement terms for the series Bunji trades, as documented in the engine (coins.py, README). The
# contract text from Kalshi's API is stored per market once Phase 3 adds the contract-rules store.
CRYPTO_15M_TERMS = ("Settles on the CF Benchmarks real-time index: the 60-second average before the close "
                    "against the 60-second average before the open.")
SERIES_INDEX = {"KXBTC15M": "BRTI", "KXETH15M": "ETHUSD_RTI", "KXSOL15M": "SOLUSD_RTI",
                "KXXRP15M": "XRPUSD_RTI", "KXDOGE15M": "DOGEUSD_RTI"}


@dataclass
class Snapshot:
    market: str
    series: str
    coin: str
    ts: float                         # when the crew looks
    open_ts: float
    close_ts: float
    book: OrderBook
    depth_known: bool = True          # False when only top-of-book prices were recorded (history)
    probs: dict = field(default_factory=dict)      # bot -> P(YES), e.g. {"anchored": .58, "bunji": .61, "market": .52}
    index_value: float | None = None
    index_ts: float | None = None
    strike: float | None = None
    sigma: float | None = None        # annualized volatility estimate
    feeds_ok: dict = field(default_factory=lambda: {"kalshi": True, "index": True})
    events: list = field(default_factory=list)     # scheduled releases: {"ts", "name", "kind"}
    settlement: str = CRYPTO_15M_TERMS
    settlement_index: str | None = None
    contract: dict | None = None      # the market's rules from Kalshi (contracts.ContractStore.market)
    series_info: dict | None = None   # settlement sources, fee type (contracts.ContractStore.series)
    depth_ts: float | None = None     # when the order-book depth was recorded, if it came from a separate snapshot

    @property
    def taker_rate(self):
        r = (self.series_info or {}).get("fee_rates")
        return r[0] if r else TAKER_RATE

    @property
    def minute(self) -> int:
        return int((self.ts - self.open_ts) // 60)

    @property
    def secs_to_close(self) -> float:
        return self.close_ts - self.ts

    @property
    def mid(self) -> float | None:
        b, a = self.book.best_bid("yes"), self.book.best_ask("yes")
        return (a + b) / 200 if a is not None and b is not None else None

    def z_to_strike(self) -> float | None:
        """How many standard deviations the index sits above the strike for the time left (if known)."""
        if not (self.index_value and self.strike and self.sigma and self.secs_to_close > 0):
            return None
        t = self.secs_to_close / (365 * 24 * 3600)
        return math.log(self.index_value / self.strike) / (self.sigma * math.sqrt(t))

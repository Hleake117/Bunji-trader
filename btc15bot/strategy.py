"""When to bet, which side, and how much. Pure functions so backtests use the exact same rules."""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from .config import Config

ET = ZoneInfo("America/New_York")


def kalshi_fee(contracts: int, price: float) -> float:
    """Kalshi taker fee: 7% x contracts x P x (1-P), rounded up to the cent."""
    return math.ceil(0.07 * contracts * price * (1 - price) * 100 - 1e-9) / 100


@dataclass
class Bet:
    side: str          # "yes" (Up) or "no" (Down)
    price: float       # price paid per contract, 0-1
    contracts: int
    fee: float
    p_model: float     # model chance this side wins
    edge: float        # p_model - price - fee per contract


@dataclass
class DayState:
    day: str = ""
    realized_pnl: float = 0.0
    bets_by_ticker: dict | None = None

    def roll(self, ts: float) -> None:
        d = datetime.fromtimestamp(ts, ET).strftime("%Y-%m-%d")
        if d != self.day:
            self.day, self.realized_pnl, self.bets_by_ticker = d, 0.0, {}


def decide(cfg: Config, ts: float, q: dict, p_up: float, state: DayState) -> Bet | None:
    """q needs ticker, open_ts, close_ts, yes_ask, no_ask. Returns a Bet or None."""
    state.roll(ts)
    secs_in = ts - q["open_ts"]
    if not (cfg.entry_min_secs_in <= secs_in <= cfg.entry_max_secs_in):
        return None
    hour = datetime.fromtimestamp(ts, ET).hour
    lo, hi = cfg.trade_hours_et
    if not (lo <= hour < hi):
        return None
    if state.realized_pnl <= -abs(cfg.daily_loss_limit_dollars):
        return None
    if state.bets_by_ticker.get(q["ticker"], 0) >= cfg.max_bets_per_window:
        return None

    best: Bet | None = None
    for side, price, prob in (("yes", q.get("yes_ask"), p_up), ("no", q.get("no_ask"), 1 - p_up)):
        if price is None or not (cfg.min_price <= price <= cfg.max_price):
            continue
        n = int(cfg.stake_dollars // price)
        if n < 1:
            continue
        fee = kalshi_fee(n, price)
        edge = prob - price - fee / n
        if edge >= cfg.min_edge and (best is None or edge > best.edge):
            best = Bet(side, price, n, fee, prob, edge)
    if best:
        state.bets_by_ticker[q["ticker"]] = state.bets_by_ticker.get(q["ticker"], 0) + 1
    return best


def settle_pnl(side: str, price: float, contracts: int, fee: float, result: str) -> float:
    won = (side == "yes") == (result == "yes")
    return round((contracts * (1 - price) if won else -contracts * price) - fee, 2)

"""Edge against price, not win rate: every book's win rate shown next to the win rate it needed (price + fee),
its profit per contract in cents with an honest 95% range, and splits that expose luck from the market's direction.

Bets in the same 15 minutes are counted as one unit for the range (the five coins move together)."""
from __future__ import annotations

import math

TREND_PCT = {"BTC": 0.4, "ETH": 0.5, "SOL": 0.6, "XRP": 0.6, "DOGE": 0.7}   # past-hour move that counts as a trend


def window_key(ticker: str) -> str:
    return ticker.split("-", 1)[1] if ticker and "-" in ticker else ticker


def edge_stats(bets) -> dict:
    """bets: dicts with price, contracts, fee, pnl, ticker (settled only are used)."""
    s = [b for b in bets if b.get("pnl") is not None and b.get("contracts")]
    if not s:
        return {"bets": 0}
    n = sum(b["contracts"] for b in s)
    cost = sum(b["price"] * b["contracts"] + (b.get("fee") or 0) for b in s)
    pnl = sum(b["pnl"] for b in s)
    wins = sum(1 for b in s if b["pnl"] > 0)
    needed = sum(b["price"] + (b.get("fee") or 0) / b["contracts"] for b in s) / len(s)
    edge = pnl / n
    groups = {}
    for b in s:
        g = groups.setdefault(window_key(b["ticker"]), [0.0, 0])
        g[0] += b["pnl"]
        g[1] += b["contracts"]
    G = len(groups)
    out = {"bets": len(s), "wins": wins, "win_rate": round(wins / len(s), 4), "needed": round(needed, 4),
           "edge_c": round(edge * 100, 2), "pnl": round(pnl, 2), "cost": round(cost, 2), "windows": G}
    if G > 2:
        resid = sum((gp - edge * gn) ** 2 for gp, gn in groups.values())
        se = math.sqrt(G / (G - 1) * resid) / n
        out.update(edge_lo=round((edge - 1.96 * se) * 100, 2), edge_hi=round((edge + 1.96 * se) * 100, 2),
                   edge_t=round(edge / se, 2) if se > 0 else None)
    return out


class TrendBook:
    """Labels each bet by the market's direction over the hour before it: falling, rising or flat (cached)."""

    def __init__(self, con, use_history: bool = True) -> None:
        self.con = con
        self.cache: dict = {}
        self.use_history = use_history
        self.hist: dict = {}

    def _hist(self, coin):
        """Fallback: the downloaded per-second index history (covers times before live recording began)."""
        if coin not in self.hist:
            self.hist[coin] = None
            try:
                import sqlite3
                from .coins import paths
                p = paths(coin)["hist"]
                if p.exists():
                    self.hist[coin] = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=10, check_same_thread=False)
            except Exception:
                self.hist[coin] = None
        return self.hist[coin]

    def move(self, coin: str, ts: float) -> float | None:
        key = (coin, int(ts) // 60)
        if key in self.cache:
            return self.cache[key]
        def at(t):
            r = self.con.execute("SELECT value FROM index_live WHERE coin = ? AND ts BETWEEN ? AND ? ORDER BY ts DESC LIMIT 1",
                                 (coin, t - 30, t)).fetchone()
            if not r and self.use_history and (h := self._hist(coin)) is not None:
                try:
                    r = h.execute("SELECT value FROM brti WHERE ts BETWEEN ? AND ? ORDER BY ts DESC LIMIT 1", (t - 30, t)).fetchone()
                except Exception:
                    r = None
            return r[0] if r else None
        a, b = at(ts - 3600), at(ts)
        m = (b / a - 1) * 100 if a and b else None
        self.cache[key] = m
        return m

    def label(self, coin: str, ts: float) -> str | None:
        m = self.move(coin, ts)
        if m is None:
            return None
        th = TREND_PCT.get(coin, 0.5)
        return "falling" if m < -th else "rising" if m > th else "flat"

    def relation(self, b: dict) -> str:
        lab = self.label(b["coin"], b["ts"])
        if lab is None:
            return "unknown"
        if lab == "flat":
            return "flat market"
        return "with the market" if (lab == "rising") == (b["side"] == "yes") else "against the market"

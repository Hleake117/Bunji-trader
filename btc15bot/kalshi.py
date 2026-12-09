"""Read-only Kalshi market data (public endpoints, no account or key needed).

Kalshi has changed field names over time (cents vs dollar strings), so every price goes
through `_price`, which returns a probability between 0 and 1 or None.
"""
from __future__ import annotations

import logging
from datetime import datetime

import aiohttp

log = logging.getLogger("kalshi")


def _ts(s: str | None) -> float | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def _price(m: dict, name: str) -> float | None:
    """yes_ask -> 0.65 whether Kalshi sends 65 (cents) or "0.6500" (dollars)."""
    v = m.get(f"{name}_dollars")
    if v not in (None, ""):
        return float(v)
    v = m.get(name)
    if v in (None, ""):
        return None
    v = float(v)
    return v / 100 if v > 1 else v


def parse_market(m: dict) -> dict:
    yes_bid, yes_ask = _price(m, "yes_bid"), _price(m, "yes_ask")
    no_bid, no_ask = _price(m, "no_bid"), _price(m, "no_ask")
    # Binary market: buying NO at x is the same as selling YES at 1-x.
    if no_ask is None and yes_bid is not None:
        no_ask = round(1 - yes_bid, 4)
    if no_bid is None and yes_ask is not None:
        no_bid = round(1 - yes_ask, 4)
    strike = m.get("floor_strike") or m.get("strike") or m.get("cap_strike")
    return {
        "ticker": m["ticker"],
        "open_ts": _ts(m.get("open_time")),
        "close_ts": _ts(m.get("close_time")),
        "strike": float(strike) if strike not in (None, "") else None,
        "yes_bid": yes_bid, "yes_ask": yes_ask, "no_bid": no_bid, "no_ask": no_ask,
        "status": m.get("status"),
        "result": (m.get("result") or "").lower() or None,
    }


class Kalshi:
    def __init__(self, base: str, series: str) -> None:
        self.base, self.series = base.rstrip("/"), series
        self.session: aiohttp.ClientSession | None = None

    async def __aenter__(self):
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10))
        return self

    async def __aexit__(self, *a):
        await self.session.close()

    async def _get(self, path: str, **params) -> dict:
        async with self.session.get(self.base + path, params=params) as r:
            r.raise_for_status()
            return await r.json()

    async def open_markets(self) -> list[dict]:
        data = await self._get("/markets", series_ticker=self.series, status="open", limit=20)
        return [parse_market(m) for m in data.get("markets", [])]

    async def market(self, ticker: str) -> dict:  # noqa: D401
        data = await self._get(f"/markets/{ticker}")
        return parse_market(data["market"])

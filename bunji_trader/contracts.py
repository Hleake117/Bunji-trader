"""Read side of the market-data store (data/marketdata.sqlite, written by the engine job btc15bot.marketdata).

No network here. Gives the crew each market's actual contract terms (never inferred from the title), the
series' settlement sources and fee structure, recorded order-book depth and the wider market scan.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

from .fees import rates_for
from .fills import OrderBook


def _ts(s: str | None) -> float | None:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() if s else None


class ContractStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.con = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=10)

    def series(self, series: str) -> dict | None:
        r = self.con.execute("SELECT fetched_ts, title, frequency, category, settlement_sources, contract_url, contract_terms_url, "
                             "fee_type, fee_multiplier, additional_prohibitions FROM series_rules WHERE series = ? "
                             "ORDER BY fetched_ts DESC LIMIT 1", (series,)).fetchone()
        if not r:
            return None
        keys = ("fetched_ts", "title", "frequency", "category", "settlement_sources", "contract_url", "contract_terms_url",
                "fee_type", "fee_multiplier", "additional_prohibitions")
        d = dict(zip(keys, r))
        d["settlement_sources"] = json.loads(d["settlement_sources"] or "null") or []
        d["additional_prohibitions"] = json.loads(d["additional_prohibitions"] or "null") or []
        d["fee_rates"] = rates_for(d["fee_type"], d["fee_multiplier"])
        return d

    def market(self, ticker: str, at: float | None = None) -> dict | None:
        """The market's rules as fetched most recently (at or before `at` when given)."""
        q = ("SELECT fetched_ts, series, event, title, yes_sub_title, rules_primary, rules_secondary, open_time, close_time, "
             "expected_expiration_time, latest_expiration_time, settlement_timer_seconds, can_close_early, strike_type, "
             "floor_strike, cap_strike, status FROM market_rules WHERE ticker = ?")
        args: list = [ticker]
        if at is not None:
            q += " AND fetched_ts <= ?"
            args.append(at)
        r = self.con.execute(q + " ORDER BY fetched_ts DESC LIMIT 1", args).fetchone()
        if not r:
            return None
        keys = ("fetched_ts", "series", "event", "title", "yes_sub_title", "rules_primary", "rules_secondary", "open_time",
                "close_time", "expected_expiration_time", "latest_expiration_time", "settlement_timer_seconds", "can_close_early",
                "strike_type", "floor_strike", "cap_strike", "status")
        d = dict(zip(keys, r))
        for k in ("open_time", "close_time", "expected_expiration_time", "latest_expiration_time"):
            d[k + "_ts"] = _ts(d[k])
        return d

    def depth(self, ticker: str, at: float, max_age_s: float = 15.0, after: bool = False) -> tuple[float, list, list] | None:
        """A recorded order book: (ts, yes bids, no bids) in cents. By default the last one at or before `at`, no older
        than max_age_s. With after=True, the first one at or after `at`, no later than max_age_s (what a crew deciding
        at `at` would see when it fetched the book)."""
        if after:
            r = self.con.execute("SELECT ts, yes, no FROM book_snaps WHERE ticker = ? AND ts >= ? AND ts <= ? ORDER BY ts LIMIT 1",
                                 (ticker, at, at + max_age_s)).fetchone()
        else:
            r = self.con.execute("SELECT ts, yes, no FROM book_snaps WHERE ticker = ? AND ts <= ? AND ts >= ? ORDER BY ts DESC LIMIT 1",
                                 (ticker, at, at - max_age_s)).fetchone()
        if not r:
            return None
        return r[0], [(int(p), int(q)) for p, q in json.loads(r[1])], [(int(p), int(q)) for p, q in json.loads(r[2])]

    def book(self, ticker: str, at: float, max_age_s: float = 15.0) -> OrderBook | None:
        d = self.depth(ticker, at, max_age_s)
        return OrderBook(d[0], d[1], d[2]) if d else None

    def scans(self, since: float, series: list[str] | None = None) -> list[dict]:
        q, args = "SELECT * FROM market_scan WHERE ts >= ?", [since]
        if series:
            q += f" AND series IN ({','.join('?' * len(series))})"
            args += series
        cur = self.con.execute(q + " ORDER BY ts", args)
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

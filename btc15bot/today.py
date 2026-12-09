"""The Today page: every paper book's results for one day (New York time), refreshed while you watch.

For each book: bets, open bets, wins, the win rate it needed (price + fee), profit, edge per contract, how many of its
settled bets Kalshi's trade tape shows really traded at our price (fillcheck.tag_bet), and the profit counting only
those. Plus profit through the day, profit by coin, open bets and every bet, and a CSV of the day for a spreadsheet.
Reads the databases read-only, so it never holds up trading.
"""
from __future__ import annotations

import csv
import io
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .coins import coin_of
from .edge import edge_stats
from .fillcheck import tag_bet

ET = ZoneInfo("America/New_York")
MAIN, TEAM, TAPE = Path("data/btc15.sqlite"), Path("data/team.sqlite"), Path("data/tsec.sqlite")
# (key, name, what it is); the order is fixed so a book keeps its color on every day
BOOKS = [
    ("forward", "Forward test", "The learner's best rule exactly as written; what the Dec 14-18 decision gate is judged on"),
    ("paper", "Bunji's paper bets", "Bunji's own bets (once a minute since Dec 8, 12:30 PM)"),
    ("bunji", "Book: Bunji", "Bunji's probability, general rule"),
    ("late", "Book: Late", "Bunji shrunk toward Kalshi, minutes 10-14"),
    ("online", "Book: Online learner", "The self-learning bot, general rule"),
    ("online_late", "Book: Online learner, late", "The self-learning bot, minutes 10-14"),
    ("regime", "Book: Regime", "Bunji only when its recent skill is positive"),
    ("capped", "Book: Bunji, capped", "Bunji, skipping bets 10+ points from Kalshi's price"),
    ("team", "Book: Team", "The team model; Bunji's probability until it earns its place"),
    ("futures", "Book: Futures lead", "Kalshi's price tilted by the futures lead (off until measured)"),
    ("volfix", "Book: Volatility fix", "Stopped Dec 8, 12:30 PM"),
]
COINS = ("BTC", "ETH", "SOL", "XRP", "DOGE")


def _ro(p: Path):
    c = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=10)
    c.row_factory = sqlite3.Row
    return c


def day_bounds(day: str | None):
    d = datetime.strptime(day, "%Y-%m-%d").date() if day else datetime.now(ET).date()
    lo = datetime(d.year, d.month, d.day, tzinfo=ET)
    return d.isoformat(), lo.timestamp(), (lo + timedelta(days=1)).timestamp()


def _load(lo, hi) -> dict:
    """book -> bets (dicts) placed in [lo, hi)."""
    out = {k: [] for k, _, _ in BOOKS}
    if MAIN.exists():
        con = _ro(MAIN)
        for key, table in (("forward", "forward_trades"), ("paper", "paper_trades")):
            for r in con.execute(f"SELECT id, ts, ticker, side, price, contracts, fee, pnl FROM {table} WHERE ts >= ? AND ts < ? "
                                 "ORDER BY ts", (lo, hi)):
                out[key].append(dict(r))
        close = {r[0]: r[1] for r in con.execute("SELECT ticker, close_ts FROM results WHERE close_ts >= ? AND close_ts < ?",
                                                 (lo, hi + 1800))}
        con.close()
    else:
        close = {}
    if TEAM.exists():
        con = _ro(TEAM)
        for r in con.execute("SELECT id, book, ts, ticker, side, price, n AS contracts, fee, pnl FROM team_bets "
                             "WHERE ts >= ? AND ts < ? ORDER BY ts", (lo, hi)):
            d = dict(r)
            out.setdefault(d.pop("book"), []).append(d)
        con.close()
    for bets in out.values():
        for b in bets:
            b["coin"] = coin_of(b["ticker"])
            b["close_ts"] = close.get(b["ticker"])
    return out


def report(day: str | None = None, coin: str | None = None, limit: int | None = 400) -> dict:
    day, lo, hi = day_bounds(day)
    books = _load(lo, hi)
    if coin:
        books = {k: [b for b in v if b["coin"] == coin] for k, v in books.items()}
    tape = _ro(TAPE) if TAPE.exists() else None
    have: dict = {}
    import time
    now = time.time()
    names = {k: (n, w) for k, n, w in BOOKS}
    rows, curves, by_coin, every, open_bets = [], {}, {}, [], []
    for key in [k for k, _, _ in BOOKS] + [k for k in books if k not in names]:
        bets = books.get(key) or []
        if not bets:
            continue
        settled = [b for b in bets if b["pnl"] is not None]
        for b in settled:
            if tape is None:
                b["tape"] = "no tape"
            else:
                b["tape"] = tag_bet(tape, b["ticker"], b["ts"], b["side"], b["price"], have)[0]
                if b["tape"] == "no tape" and now - (b.get("close_ts") or b["ts"]) < 600:
                    have.pop(b["ticker"], None)      # the tape is saved as the market settles: look again next time
                    b["tape"] = "checking"
        es = edge_stats(settled)
        taped = [b for b in settled if b.get("tape") not in ("no tape", "checking")]
        real = [b for b in settled if b.get("tape") == "confirmed"]
        er = edge_stats(real)
        name, what = names.get(key, (key, ""))
        rows.append({"key": key, "name": name, "what": what, "bets": len(bets), "open": len(bets) - len(settled),
                     "settled": len(settled), "wins": es.get("wins", 0), "win_rate": es.get("win_rate"), "needed": es.get("needed"),
                     "pnl": es.get("pnl", 0.0), "edge_c": es.get("edge_c"), "staked": es.get("cost"),
                     "real": len(real), "taped": len(taped), "real_share": round(len(real) / len(taped), 4) if taped else None,
                     "real_pnl": er.get("pnl", 0.0) if real else 0.0, "real_edge_c": er.get("edge_c")})
        eq, pts = 0.0, []
        for b in sorted(settled, key=lambda b: b.get("close_ts") or b["ts"]):
            eq += b["pnl"]
            pts.append([b.get("close_ts") or b["ts"], round(eq, 2)])
        curves[key] = pts
        by_coin[key] = {c: round(sum(b["pnl"] for b in settled if b["coin"] == c), 2) for c in COINS
                        if any(b["coin"] == c for b in settled)}
        for b in bets:
            e = {"book": key, "name": name, "ts": b["ts"], "ticker": b["ticker"], "coin": b["coin"], "side": b["side"],
                 "price": b["price"], "contracts": b["contracts"], "fee": b["fee"], "pnl": b["pnl"], "close_ts": b.get("close_ts"),
                 "tape": b.get("tape")}
            (every if b["pnl"] is not None else open_bets).append(e)
    if tape:
        tape.close()
    every.sort(key=lambda e: -e["ts"])
    open_bets.sort(key=lambda e: -e["ts"])
    return {"day": day, "coin": coin or "ALL", "is_today": day == datetime.now(ET).date().isoformat(), "from": lo, "to": hi, "books": rows, "curves": curves, "by_coin": by_coin,
            "bets": every[:limit] if limit else every, "bets_total": len(every), "open": open_bets, "generated": now}


def to_csv(rep: dict, all_bets: list | None = None) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["book", "time_et", "coin", "ticker", "side", "price", "contracts", "fee", "staked", "result", "profit",
                "traded_at_our_price"])
    for e in sorted((all_bets if all_bets is not None else rep["bets"] + rep["open"]), key=lambda e: e["ts"]):
        w.writerow([e["name"], datetime.fromtimestamp(e["ts"], ET).strftime("%Y-%m-%d %H:%M:%S"), e["coin"], e["ticker"],
                    "UP" if e["side"] == "yes" else "DOWN", e["price"], e["contracts"], e["fee"],
                    round(e["price"] * e["contracts"] + (e["fee"] or 0), 2),
                    "open" if e["pnl"] is None else ("won" if e["pnl"] > 0 else "lost"), e["pnl"],
                    {"confirmed": "yes", "near": "within 1c", "worse": "no (worse prices only)", "quiet": "no (no trades)",
                     "no tape": "no tape", "checking": "checking", None: ""}.get(e.get("tape"), e.get("tape"))])
    return buf.getvalue()

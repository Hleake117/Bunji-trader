"""Replay the engine's old paper books through the new ledger and compare profit and loss to the cent.

Phase 1 gate: one accounting module must reproduce what every old book recorded. Each settled bet becomes
an order, a fill at its recorded price and fee, and a settlement on its recorded result; the ledger's
realized P&L is compared with the P&L the book stored. Reads the engine database read-only.

    python -m bunji_trader.reconcile data/btc15.sqlite
"""
from __future__ import annotations

import json
import sqlite3
import sys
from collections import defaultdict

from .fees import fee_cents
from .ledger import Ledger

BOOKS = {
    # name: (sql, has_fee) -> rows of (key, ticker, side, price, contracts, fee, result, pnl)
    "paper_trades": ("SELECT id, ticker, side, price, contracts, fee, result, pnl FROM paper_trades "
                     "WHERE pnl IS NOT NULL AND result IN ('yes','no')", True),
    "forward_trades": ("SELECT id, ticker, side, price, contracts, fee, result, pnl FROM forward_trades "
                       "WHERE pnl IS NOT NULL AND result IN ('yes','no')", True),
    "maker_orders": ("SELECT id, ticker, side, price, contracts, 0, result, pnl FROM maker_orders "
                     "WHERE pnl IS NOT NULL AND result IN ('yes','no') AND status = 'filled'", False),
    "team_bets": ("SELECT book || ':' || id, ticker, side, price, n, fee, CASE WHEN y = 1 THEN 'yes' WHEN y = 0 THEN 'no' END, "
                  "pnl FROM team_bets WHERE pnl IS NOT NULL AND y IN (0, 1)", True),
}


def _cents(x: float) -> tuple[int, bool]:
    c = round(x * 100)
    return c, abs(x * 100 - c) < 1e-6


def reconcile(src: sqlite3.Connection) -> dict:
    tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    report = {}
    for name, (sql, has_fee) in BOOKS.items():
        base = name if name != "team_bets" else "team_bets"
        if base not in tables:
            continue
        try:
            rows = src.execute(sql).fetchall()
        except sqlite3.Error as e:
            report[name] = {"error": str(e)}
            continue
        led = Ledger(sqlite3.connect(":memory:"))
        led.open_account("replay", 10**12, 0, ts=0)
        n = mism = subpenny = fee_diff = 0
        rec_total = led_total = 0
        examples, per_book = [], defaultdict(lambda: [0, 0, 0])
        for i, (key, ticker, side, price, qty, fee, result, pnl) in enumerate(rows):
            price_c, whole_p = _cents(price)
            fee_c, whole_f = _cents(fee or 0)
            if not (whole_p and whole_f) or not 1 <= price_c <= 99 or qty < 1:
                subpenny += 1
                continue
            if has_fee and fee_c != fee_cents(qty, price_c):
                fee_diff += 1
            mkt = f"{ticker}#{i}"
            oid = led.submit("replay", mkt, side, "taker", price_c, qty, ts=i)
            led.fill(oid, price_c, qty, fee_c, "taker", ts=i)
            closed = led.settle(mkt, result, ts=i + 0.5)
            got = sum(p.realized_c for p in closed)
            want = round(pnl * 100)
            n += 1
            rec_total += want
            led_total += got
            bk = key.split(":")[0] if name == "team_bets" else name
            per_book[bk][0] += 1
            per_book[bk][1] += want
            per_book[bk][2] += got
            if got != want:
                mism += 1
                if len(examples) < 5:
                    examples.append({"key": key, "ticker": ticker, "side": side, "price": price, "qty": qty,
                                     "fee": fee, "result": result, "recorded_c": want, "ledger_c": got})
        audit = led.audit("replay")
        report[name] = {"settled_bets": n, "recorded_pnl": rec_total / 100, "ledger_pnl": led_total / 100,
                        "mismatched_bets": mism, "skipped_subpenny_or_bad": subpenny,
                        "recorded_fee_differs_from_formula": fee_diff, "examples": examples,
                        "audit_ok": audit["realized_c"] == led_total,
                        "by_book": {k: {"bets": v[0], "recorded": v[1] / 100, "ledger": v[2] / 100}
                                    for k, v in sorted(per_book.items())} if name == "team_bets" else None}
    return report


def main(argv: list[str]) -> int:
    path = argv[1] if len(argv) > 1 else "data/btc15.sqlite"
    src = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    rep = reconcile(src)
    print(json.dumps(rep, indent=1))
    ok = all(v.get("mismatched_bets", 1) == 0 for v in rep.values() if "error" not in v)
    print("RECONCILED" if ok else "MISMATCHES FOUND")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))

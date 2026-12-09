"""Fill check: did Kalshi's market really trade at our paper price?

A paper bet "buys" at the best ask shown that second. The quote was real, but a quote can flicker for a second, and
a real order may not get filled there (someone else takes it first, or it was never there for size). So for every
settled paper bet, look at Kalshi's trade tape (data/tsec.sqlite: every taker trade, per market, per second) for the
10 seconds from the bet:
  confirmed  a trade on our side at our price or better
  near       the best trade on our side was 1c worse
  worse      trades on our side happened, but only at worse prices
  quiet      no trades on our side in those 10 seconds
  no tape    no tape recorded for that market
Each book is then reported twice: all its bets, and only the confirmed ones (what a real account could have got).

Tape columns (checked Dec 8): taker YES buys are in buy_max (the highest price paid that second), taker YES sells
are in sell_min (the lowest YES price sold that second); buy_min and sell_max are empty. A YES bet at P is confirmed
when some second's buy_max <= P; a NO bet at P is confirmed when some second's sell_min >= 1 - P. Both are
conservative: a second with a dearer trade could also have had one at our price, which the tape can't show.

    python -m btc15bot.fillcheck     -> data/fill_report.json, and one tag per bet in data/fills.sqlite
"""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

from .edge import edge_stats

MAIN, TEAM, TAPE = Path("data/btc15.sqlite"), Path("data/team.sqlite"), Path("data/tsec.sqlite")
OUT, REPORT = Path("data/fills.sqlite"), Path("data/fill_report.json")
LOOK = 10                                   # seconds of tape after the bet
TAGS = ("confirmed", "near", "worse", "quiet", "no tape")


def _ro(p: Path):
    return sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=30)


def tag_bet(tape, ticker: str, ts: float, side: str, price: float, has_tape: dict) -> tuple[str, float | None]:
    """(tag, best price on our side within LOOK seconds, in our side's terms)."""
    if ticker not in has_tape:
        has_tape[ticker] = tape.execute("SELECT 1 FROM tsec WHERE ticker = ? LIMIT 1", (ticker,)).fetchone() is not None
    if not has_tape[ticker]:
        return "no tape", None
    t0 = int(ts)
    best = None
    for buy_max, buy_vol, sell_min, sell_vol in tape.execute(
            "SELECT buy_max, buy_vol, sell_min, sell_vol FROM tsec WHERE ticker = ? AND ts BETWEEN ? AND ?",
            (ticker, t0, t0 + LOOK)):
        if side == "yes" and buy_max is not None and (buy_vol or 0) > 0:
            x = buy_max
        elif side == "no" and sell_min is not None and (sell_vol or 0) > 0:
            x = round(1 - sell_min, 4)
        else:
            continue
        best = x if best is None else min(best, x)
    if best is None:
        return "quiet", None
    gap = best - price
    if gap <= 1e-9:
        return "confirmed", best
    if gap <= 0.01 + 1e-9:
        return "near", best
    return "worse", best


def _bets() -> dict:
    """book -> settled bets as dicts (id, ts, ticker, side, price, contracts, fee, pnl)."""
    out = {}
    if MAIN.exists():
        con = _ro(MAIN)
        for book, table in (("paper", "paper_trades"), ("forward", "forward_trades")):
            out[book] = [dict(zip(("id", "ts", "ticker", "side", "price", "contracts", "fee", "pnl"), r)) for r in con.execute(
                f"SELECT id, ts, ticker, side, price, contracts, fee, pnl FROM {table} WHERE pnl IS NOT NULL ORDER BY ts")]
        con.close()
    if TEAM.exists():
        con = _ro(TEAM)
        for r in con.execute("SELECT book, id, ts, ticker, side, price, n, fee, pnl FROM team_bets WHERE pnl IS NOT NULL ORDER BY ts"):
            out.setdefault("team:" + r[0], []).append(dict(zip(("id", "ts", "ticker", "side", "price", "contracts", "fee", "pnl"), r[1:])))
        con.close()
    return out


def run() -> dict:
    if not TAPE.exists():
        rep = {"generated": time.time(), "line": "no trade tape recorded yet (data/tsec.sqlite)", "books": {}}
        REPORT.write_text(json.dumps(rep, indent=1))
        return rep
    tape = _ro(TAPE)                              # Bunji saves each market's tape when the market settles
    oc = sqlite3.connect(OUT, timeout=30)
    oc.execute("CREATE TABLE IF NOT EXISTS fills (book TEXT, bet_id INTEGER, ticker TEXT, ts REAL, side TEXT, price REAL, "
               "n INTEGER, fee REAL, pnl REAL, tag TEXT, best REAL, checked REAL, PRIMARY KEY (book, bet_id))")
    have_tape: dict = {}
    books = {}
    now = time.time()
    for book, bets in _bets().items():
        rows, counts = [], {t: 0 for t in TAGS}
        by_day = {}
        for b in bets:
            tag, best = tag_bet(tape, b["ticker"], b["ts"], b["side"], b["price"], have_tape)
            b["tag"] = tag
            counts[tag] += 1
            day = datetime.fromtimestamp(b["ts"], timezone.utc).strftime("%Y-%m-%d")
            d = by_day.setdefault(day, {"bets": 0, "confirmed": 0, "near": 0})
            d["bets"] += 1
            d["confirmed"] += tag == "confirmed"
            d["near"] += tag == "near"
            rows.append((book, b["id"], b["ticker"], b["ts"], b["side"], b["price"], b["contracts"], b["fee"], b["pnl"],
                         tag, best, now))
        oc.executemany("INSERT OR REPLACE INTO fills VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        tagged = [b for b in bets if "tag" in b]
        taped = [b for b in tagged if b["tag"] != "no tape"]
        if not tagged:
            continue
        conf = [b for b in tagged if b["tag"] == "confirmed"]
        unconf = [b for b in taped if b["tag"] != "confirmed"]
        es_all, es_conf, es_un = edge_stats(tagged), edge_stats(conf), edge_stats(unconf)
        keep = ("bets", "win_rate", "needed", "edge_c", "edge_lo", "edge_hi", "pnl")
        books[book] = {"tags": counts, "with_tape": len(taped),
                       "confirmed_share": round(len(conf) / len(taped), 4) if taped else None,
                       "near_share": round((len(conf) + counts["near"]) / len(taped), 4) if taped else None,
                       "all": {k: es_all.get(k) for k in keep}, "confirmed_only": {k: es_conf.get(k) for k in keep},
                       "unconfirmed": {k: es_un.get(k) for k in keep},
                       "by_day": {d: dict(v, share=round(v["confirmed"] / v["bets"], 3)) for d, v in sorted(by_day.items())[-10:]}}
    oc.commit()
    oc.close()
    tape.close()

    def part(name, label):
        b = books.get(name)
        if not b or b["confirmed_share"] is None:
            return None
        return (f"{label} {b['confirmed_share']:.0%} confirmed (all bets ${b['all']['pnl']:+.2f}, "
                f"confirmed only ${(b['confirmed_only'].get('pnl') or 0):+.2f})")
    team = [b for k, b in books.items() if k.startswith("team:") and b["confirmed_share"] is not None]
    tw = sum(b["with_tape"] for b in team)
    tc = sum(b["tags"]["confirmed"] for b in team)
    bits = [x for x in (part("paper", "Bunji's paper bets"), part("forward", "forward test")) if x]
    if tw:
        bits.append(f"team books {tc / tw:.0%} confirmed")
    rep = {"generated": now, "look_seconds": LOOK, "books": books,
           "line": "; ".join(bits) or "no settled bets with tape yet"}
    REPORT.write_text(json.dumps(rep, indent=1))
    return rep


if __name__ == "__main__":
    r = run()
    print(r["line"])

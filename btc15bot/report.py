"""Paper-trading results by day, plus a CSV of every paper bet.

    python -m btc15bot.report            # prints a summary, writes data/paper_trades.csv
"""
from __future__ import annotations

import csv
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import db as dbm
from .config import Config

ET = ZoneInfo("America/New_York")


def main() -> None:
    cfg = Config.load()
    con = dbm.connect(cfg.db_path)
    rows = [dict(r) for r in con.execute("SELECT * FROM paper_trades ORDER BY ts")]
    n_quotes = con.execute("SELECT COUNT(*) FROM quotes").fetchone()[0]
    n_windows = con.execute("SELECT COUNT(*) FROM results").fetchone()[0]
    last = con.execute("SELECT MAX(ts) FROM quotes").fetchone()[0]
    if last is None:
        print("STATUS: no data yet. Is the bot running? Double-click 'Start Bot'.")
    elif time.time() - last < 60:
        print(f"STATUS: RUNNING (last update {int(time.time() - last)}s ago)")
    else:
        mins = int((time.time() - last) / 60)
        print(f"STATUS: NOT RUNNING - last update {mins} min ago. Double-click 'Start Bot' to restart.")
    print(f"Data: {n_quotes:,} Kalshi snapshots, {n_windows} settled windows\n")
    if not rows:
        print("No paper bets yet.")
        return
    days: dict[str, dict] = {}
    for r in rows:
        d = datetime.fromtimestamp(r["ts"], ET).strftime("%Y-%m-%d")
        s = days.setdefault(d, {"bets": 0, "settled": 0, "wins": 0, "staked": 0.0, "pnl": 0.0})
        s["bets"] += 1
        s["staked"] += r["price"] * r["contracts"]
        if r["result"]:
            s["settled"] += 1
            s["pnl"] += r["pnl"]
            s["wins"] += r["pnl"] > 0
    print(f"{'day (ET)':<11} {'bets':>5} {'wins':>5} {'win%':>6} {'staked':>9} {'P&L':>9}")
    tot = {"bets": 0, "wins": 0, "settled": 0, "staked": 0.0, "pnl": 0.0}
    for d, s in days.items():
        wr = f"{100 * s['wins'] / s['settled']:.1f}" if s["settled"] else "-"
        print(f"{d:<11} {s['bets']:>5} {s['wins']:>5} {wr:>6} {s['staked']:>9.2f} {s['pnl']:>+9.2f}")
        for k in tot:
            tot[k] += s[k]
    wr = f"{100 * tot['wins'] / tot['settled']:.1f}" if tot["settled"] else "-"
    print(f"{'TOTAL':<11} {tot['bets']:>5} {tot['wins']:>5} {wr:>6} {tot['staked']:>9.2f} {tot['pnl']:>+9.2f}")
    try:
        lv = con.execute("SELECT COUNT(*), COALESCE(SUM(filled>0),0), COALESCE(SUM(pnl),0), "
                         "COALESCE(SUM(pnl>0),0), COALESCE(SUM(result IS NOT NULL AND filled>0),0) FROM live_orders").fetchone()
        print(f"\nREAL MONEY: {lv[0]} orders sent, {lv[1]} filled, {lv[4]} settled, "
              f"{lv[3]} won, P&L {lv[2]:+.2f}" + ("" if cfg.live_trading else "   (live trading is OFF)"))
    except Exception:
        print("\nREAL MONEY: live trading is OFF (no real orders yet)")
    out = Path(cfg.db_path).parent / "paper_trades.csv"
    with out.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["time_et"] + list(rows[0].keys()))
        w.writeheader()
        for r in rows:
            w.writerow({"time_et": datetime.fromtimestamp(r["ts"], ET).strftime("%Y-%m-%d %H:%M:%S"), **r})
    print(f"\nEvery bet: {out}")


if __name__ == "__main__":
    main()

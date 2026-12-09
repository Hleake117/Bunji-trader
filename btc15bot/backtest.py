"""Replay saved quotes through the strategy, with any settings, to see what would have happened.

    python -m btc15bot.backtest                          # current config.json
    python -m btc15bot.backtest --set min_edge=0.06 stake_dollars=15
    python -m btc15bot.backtest --grid                   # try a range of edges and entry times
    python -m btc15bot.backtest --market-only            # bet on Kalshi's own price (sanity check)

Only windows with a known result are used. Quotes are replayed in time order, so a bet uses
only what was known at that moment.
"""
from __future__ import annotations

import argparse
import itertools
import json
import math
from dataclasses import replace

from . import db as dbm
from .config import Config
from .strategy import DayState, decide, settle_pnl


def brier(rows) -> float | None:
    rows = [r for r in rows if r[0] is not None]
    return sum((p - y) ** 2 for p, y in rows) / len(rows) if rows else None


def run(cfg: Config, con, use_market_prob: bool = False) -> dict:
    results = {r["ticker"]: r["result"] for r in con.execute("SELECT ticker, result FROM results")}
    state = DayState()
    trades = []
    model_scores, market_scores = [], []
    seen_score = set()
    for q in con.execute("SELECT * FROM quotes ORDER BY ts"):
        res = results.get(q["ticker"])
        if res is None:
            continue
        q = dict(q)
        p = q["p_up"]
        if use_market_prob and q["yes_bid"] is not None and q["yes_ask"] is not None:
            p = (q["yes_bid"] + q["yes_ask"]) / 2
        # accuracy check: score one snapshot per window, ~5 minutes in
        secs_in = q["ts"] - q["open_ts"]
        if q["ticker"] not in seen_score and secs_in >= 300 and q["yes_ask"] is not None and q["yes_bid"] is not None:
            y = 1.0 if res == "yes" else 0.0
            model_scores.append((q["p_up"], y))
            market_scores.append(((q["yes_bid"] + q["yes_ask"]) / 2, y))
            seen_score.add(q["ticker"])
        bet = decide(cfg, q["ts"], q, p, state)
        if bet:
            pnl = settle_pnl(bet.side, bet.price, bet.contracts, bet.fee, res)
            state.realized_pnl += pnl  # simplification: counted at entry for the daily limit
            trades.append({"ticker": q["ticker"], "side": bet.side, "price": bet.price,
                           "contracts": bet.contracts, "edge": bet.edge, "pnl": pnl,
                           "staked": bet.contracts * bet.price})
    n = len(trades)
    wins = sum(1 for t in trades if t["pnl"] > 0)
    staked = sum(t["staked"] for t in trades)
    pnl = sum(t["pnl"] for t in trades)
    return {
        "windows_with_result": len(results), "bets": n, "wins": wins,
        "win_rate": round(wins / n, 3) if n else None,
        "avg_price": round(sum(t["price"] for t in trades) / n, 3) if n else None,
        "staked": round(staked, 2), "pnl": round(pnl, 2),
        "return_on_stake": round(pnl / staked, 3) if staked else None,
        "brier_model_5min": round(brier(model_scores), 4) if model_scores else None,
        "brier_market_5min": round(brier(market_scores), 4) if market_scores else None,
        "trades": trades,
    }


def _parse_sets(pairs):
    out = {}
    for p in pairs or []:
        k, v = p.split("=", 1)
        out[k] = json.loads(v)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--set", nargs="*", help="override settings, e.g. min_edge=0.06")
    ap.add_argument("--grid", action="store_true")
    ap.add_argument("--market-only", action="store_true")
    args = ap.parse_args()
    cfg = replace(Config.load(), **_parse_sets(args.set))
    con = dbm.connect(cfg.db_path)
    if args.grid:
        print(f"{'min_edge':>8} {'entry':>11} {'bets':>5} {'win%':>6} {'pnl $':>9} {'ret':>7}")
        for edge, (a, b) in itertools.product([0.02, 0.04, 0.06, 0.08, 0.10],
                                               [(60, 300), (120, 720), (240, 600), (300, 780)]):
            r = run(replace(cfg, min_edge=edge, entry_min_secs_in=a, entry_max_secs_in=b), con)
            wr = f"{100 * r['win_rate']:.1f}" if r["win_rate"] is not None else "-"
            ret = f"{100 * r['return_on_stake']:+.1f}%" if r["return_on_stake"] is not None else "-"
            print(f"{edge:>8.2f} {f'{a}-{b}s':>11} {r['bets']:>5} {wr:>6} {r['pnl']:>+9.2f} {ret:>7}")
        print("\nPicking the best row here and trusting it is overfitting: confirm it on later days.")
        return
    r = run(cfg, con, use_market_prob=args.market_only)
    r.pop("trades")
    for k, v in r.items():
        print(f"{k:>20}: {v}")
    if r["brier_model_5min"] and r["brier_market_5min"]:
        better = r["brier_model_5min"] < r["brier_market_5min"]
        print("\nModel is", "MORE" if better else "LESS", "accurate than Kalshi's price at 5 min in (lower Brier wins).")


if __name__ == "__main__":
    main()

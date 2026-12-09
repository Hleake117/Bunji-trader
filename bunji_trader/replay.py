"""Run the crew over recorded windows (Phase 2 gate): every minute the engine graded, rebuilt as a snapshot.

Reads the engine databases read-only: answers (each bot's P(YES) per minute and the settled result) from
team.sqlite, top-of-book prices from btc15.sqlite, the release calendar from team.sqlite. Writes nothing
there; the crew's own records go to a separate file.

History before Phase 3 has no order-book depth or fetched contract rules, so Franky marks those snapshots
WARNING and the risk engine refuses to place an order: no fill can be modeled honestly. From Dec 9 the
marketdata job records depth every 10 s and the contract rules; when data/marketdata.sqlite has them, the
replay uses them: the minute's probabilities, then the first book recorded after them (within 12 s), and the
crew decides at that book's time, as it would live. Nothing seen is later than the decision. The replay therefore measures the crew's judgment:
  - what each stage concluded, per decision
  - what the strategy's rule alone would have made ($1 max risk per bet, taker at the ask, after fees)
  - the same, split by Usopp's verdict and by Gandalf's policy applied with full data assumed
That last split is labeled counterfactual everywhere it appears.

    python -m bunji_trader.replay data --hours 48 --out data/crew_replay.sqlite
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import time
from collections import Counter, defaultdict
from pathlib import Path

from .agents import Severity
from .contracts import ContractStore
from .crew import Concern
from .events import EventLog
from .fees import fee_cents
from .fills import OrderBook
from .ledger import Ledger
from .market import SERIES_INDEX, Snapshot
from .paper import PaperBroker
from .pipeline import DecisionPipeline, Gandalf
from .risk import KillSwitch, RiskLimits
from .strategies import Registry

BOTS = ("anchored", "bunji", "market")


def load(data_dir: Path, since: float, until: float) -> tuple[list[Snapshot], dict]:
    team = sqlite3.connect(f"file:{data_dir / 'team.sqlite'}?mode=ro", uri=True, timeout=30)
    main = sqlite3.connect(f"file:{data_dir / 'btc15.sqlite'}?mode=ro", uri=True, timeout=30)
    rows = team.execute(f"SELECT ticker, minute, bot, ts, p_up, y FROM answers WHERE ts >= ? AND ts < ? "
                        f"AND bot IN ({','.join('?' * len(BOTS))}) ORDER BY ts", (since, until, *BOTS)).fetchall()
    cal = [{"ts": ts, "name": name, "kind": kind} for ts, name, kind, _src in team.execute("SELECT * FROM calendar")]
    md = data_dir / "marketdata.sqlite"
    store = ContractStore(md) if md.exists() else None
    series_cache: dict = {}
    by_key: dict = defaultdict(dict)
    results: dict = {}
    for tk, minute, bot, ts, p, y in rows:
        k = (tk, minute)
        by_key[k]["ts"] = ts
        if p is not None:
            by_key[k][bot] = p
        if y is not None:
            results[tk] = "yes" if y >= 0.5 else "no"
    snaps = []
    for (tk, minute), d in sorted(by_key.items(), key=lambda kv: kv[1]["ts"]):
        q = main.execute("SELECT ts, open_ts, close_ts, strike, yes_bid, no_bid, sigma FROM quotes WHERE ticker = ? "
                         "AND ts <= ? AND ts >= ? ORDER BY ts DESC LIMIT 1", (tk, d["ts"], d["ts"] - 5)).fetchone()
        if not q:
            continue
        qts, open_ts, close_ts, strike, yb, nb, sigma = q
        series = tk.split("-")[0]
        bids = lambda x: [(round(x * 100), 1)] if x and 0 < x < 1 else []   # noqa: E731  (size unknown)
        book, depth_known, depth_ts, look_ts = OrderBook(qts, bids(yb), bids(nb)), False, None, d["ts"]
        contract = series_info = None
        if store:
            dep = store.depth(tk, d["ts"], 12, after=True)
            if dep:                               # recorded depth: the first book after the minute's probabilities were known.
                depth_ts, depth_known, look_ts = dep[0], True, dep[0]   # The crew decides when it sees that book: no look-ahead.
                book = OrderBook(dep[0], dep[1], dep[2])
            contract = store.market(tk, d["ts"])
            if series not in series_cache:
                series_cache[series] = store.series(series)
            series_info = series_cache[series]
        snaps.append(Snapshot(
            market=tk, series=series, coin=series[2:-3], ts=look_ts, open_ts=open_ts, close_ts=close_ts,
            book=book, depth_known=depth_known, depth_ts=depth_ts,
            probs={b: d[b] for b in BOTS if b in d}, strike=strike, sigma=sigma,
            events=[e for e in cal if abs(e["ts"] - d["ts"]) < 6 * 3600], settlement_index=SERIES_INDEX.get(series),
            contract=contract, series_info=series_info))
    return snaps, results


def run(data_dir: Path, hours: float, out: Path) -> dict:
    until = time.time()
    snaps, results = load(data_dir, until - hours * 3600, until)
    out.unlink(missing_ok=True)
    con = sqlite3.connect(out)
    log, led = EventLog(con, source="replay"), Ledger(con)
    limits = RiskLimits()                    # the owner's limits, in memory: nothing here can change the live file
    led.open_account("paper", limits.initial_capital_c, limits.refill_c, ts=until - hours * 3600 - 1)
    kill = KillSwitch(out.with_suffix(".kill"))
    reg = Registry(con)
    pipe = DecisionPipeline(con, log, led, PaperBroker(led, log, limits, kill), limits, kill, reg)
    by_ts: dict = defaultdict(list)
    for s in snaps:
        by_ts[s.ts].append(s)
    t0 = time.time()
    recs = []
    pending = {}
    for ts in sorted(by_ts):
        for tk in [m for m, c in pending.items() if c <= ts]:          # settle what has closed
            if tk in results:
                pipe.settle(tk, results[tk], pending[tk])
            del pending[tk]
        recs += pipe.cycle(by_ts[ts], ts)
        for s in by_ts[ts]:
            pending.setdefault(s.market, s.close_ts)
    for tk, c in pending.items():
        if tk in results:
            pipe.settle(tk, results[tk], c)
    return summarize(recs, results, reg, len(snaps), len({s.market for s in snaps}), hours, time.time() - t0, con)


def rule_pnl(rec: dict, result: str | None) -> int | None:
    p = rec.get("proposal")
    if not p or result is None or not p.get("qty"):
        return None
    q, price = p["qty"], p["entry_price_c"]
    return (100 * q if p["direction"] == result else 0) - q * price - fee_cents(q, price)


def summarize(recs, results, reg, n_snaps, n_markets, hours, secs, con) -> dict:
    out = {"hours": hours, "snapshots": n_snaps, "markets": n_markets, "decisions": len(recs), "seconds": round(secs, 1),
           "events": con.execute("SELECT COUNT(*) FROM events").fetchone()[0], "by_strategy": {}}
    for sid in sorted({r["strategy"] for r in recs}):
        seen, rs = set(), []
        for r in recs:                        # the first decision per window: the engine bets at most once a window
            if r["strategy"] == sid and r["market"] not in seen:
                seen.add(r["market"])
                rs.append(r)
        st = reg.get(sid)
        groups: dict = defaultdict(lambda: [0, 0, 0])         # n, wins, pnl_c
        concern_count = Counter()
        for r in rs:
            res = results.get(r["market"])
            pnl = rule_pnl(r, res)
            for c in r.get("concerns", []):
                concern_count[c["severity"] + ": " + c["text"].split(":")[0][:60]] += 1
            if pnl is None:
                continue
            # counterfactual: as if depth had been recorded (drop the depth-unknown concern and the WARNING it causes)
            full = [c for c in r.get("concerns", []) if "depth unknown" not in c["text"] and "WARNING" not in c["text"]]
            usopp = "Usopp (full data, counterfactual): do not trade" if any(c["severity"] == "CRITICAL" for c in full) or \
                sum(c["severity"] == "HIGH" for c in full) >= 2 else "Usopp (full data, counterfactual): acceptable"
            cs = [Concern(Severity(c["severity"]), c["text"]) for c in full]
            o, _, would = Gandalf.decide(strategy=st, proposal=r["proposal"], concerns=cs, quant={}, risk_ok=True,
                                         exec_ready=True, minute=r["alert"]["minute"], policy=pipe_policy())
            gandalf = "Gandalf (full data, counterfactual): would trade" if would else f"Gandalf (full data, counterfactual): {o.value}"
            for g in ("all alerts (rule alone)", usopp, gandalf):
                groups[g][0] += 1
                groups[g][1] += pnl > 0
                groups[g][2] += pnl
        out["by_strategy"][sid] = {
            "status": st.status, "decisions": len(rs), "outcomes": dict(Counter(r["outcome"] for r in rs)),
            "settled_pnl_at_1_dollar_risk": {g: {"bets": n, "won": w, "pnl": round(p / 100, 2),
                                                 "per_bet_c": round(p / n, 1) if n else None} for g, (n, w, p) in groups.items()},
            "top_concerns": concern_count.most_common(6)}
    return out


def pipe_policy():
    from .pipeline import Policy
    return Policy()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("data", type=Path)
    ap.add_argument("--hours", type=float, default=48)
    ap.add_argument("--out", type=Path, default=Path("crew_replay.sqlite"))
    a = ap.parse_args()
    print(json.dumps(run(a.data, a.hours, a.out), indent=1))


if __name__ == "__main__":
    main()

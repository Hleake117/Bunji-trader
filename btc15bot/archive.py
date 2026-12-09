"""Data keeper: nothing Bunji records is thrown away.

Per-second recordings (Kalshi's bid and ask with Bunji's probability, the index, spot, futures ticks) can't be
downloaded again later. Once they are older than the live window (21 days) they move into compressed daily files,
data/archive/<table>/<YYYY-MM-DD>.csv.gz (New York dates), and only then leave the live databases, one hour at a time
so the engine is never locked out for long. Every model version is kept as well (data/archive/models/<name>/), so
old models can be tested on new data. data/data_report.json says what is recorded, how complete the last day was,
how big the archive is and how much disk is left.

The minute-level history (Kalshi markets and candles, per-second index) lives in data/history*.sqlite and is
re-downloadable; Kalshi's public trades are in data/tsec.sqlite. Neither is pruned.

Run by the engine every night (job "archive"); by hand: python -m btc15bot.archive. Read back with read_archive().
"""
from __future__ import annotations

import csv
import glob
import gzip
import hashlib
import json
import shutil
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
ROOT = Path("data/archive")
KEEP_DAYS = 21
MAIN_DB, TEAM_DB = "data/btc15.sqlite", "data/team.sqlite"
MAIN = {"quotes": "ts", "spot": "ts", "brti_live": "ts", "index_live": "ts"}
TEAM = {"fut_ticks": "sec", "team_reports": "ts"}
MODEL_FILES = ["models/*.json", "data/learn_report*.json", "data/volfix.json", "data/team_learn.json"]
DISK_WARN_GB = 10.0
REPORT = Path("data/data_report.json")


def day_of(ts: float) -> str:
    return datetime.fromtimestamp(ts, ET).strftime("%Y-%m-%d")


def archive_table(con, table: str, col: str, before: float, root: Path = ROOT) -> int:
    """Move rows with col < before into root/<table>/<day>.csv.gz, an hour at a time: write, then delete that hour."""
    cols = [r[1] for r in con.execute(f"PRAGMA table_info({table})")]
    if not cols:
        return 0
    lo = con.execute(f"SELECT MIN({col}) FROM {table}").fetchone()[0]
    if lo is None or lo >= before:
        return 0
    out = root / table
    out.mkdir(parents=True, exist_ok=True)
    moved, t0 = 0, float(int(lo) // 3600 * 3600)
    while t0 < before:
        t1 = min(t0 + 3600, before)
        rows = con.execute(f"SELECT * FROM {table} WHERE {col} >= ? AND {col} < ?", (t0, t1)).fetchall()
        if rows:
            i = cols.index(col)
            by: dict[str, list] = {}
            for r in rows:
                by.setdefault(day_of(r[i]), []).append(tuple(r))
            for d, rs in by.items():
                p = out / f"{d}.csv.gz"
                new = not p.exists()
                with gzip.open(p, "at", newline="") as f:
                    w = csv.writer(f)
                    if new:
                        w.writerow(cols)
                    w.writerows(rs)
            con.execute(f"DELETE FROM {table} WHERE {col} >= ? AND {col} < ?", (t0, t1))
            con.commit()
            moved += len(rows)
        t0 = t1
    return moved


def read_archive(table: str, day: str, root: Path = ROOT) -> list[dict]:
    """One day of an archived table as dicts (numbers as floats where possible; duplicates from a rerun dropped)."""
    p = root / table / f"{day}.csv.gz"
    if not p.exists():
        return []
    seen, out = set(), []
    with gzip.open(p, "rt", newline="") as f:
        rd = csv.reader(f)
        head = None
        for row in rd:
            if head is None:
                head = row
                continue
            if row == head:
                continue
            key = tuple(row)
            if key in seen:
                continue
            seen.add(key)
            d = {}
            for k, v in zip(head, row):
                try:
                    d[k] = float(v) if v != "" else None
                except ValueError:
                    d[k] = v
            out.append(d)
    return out


def snapshot_models(patterns=MODEL_FILES, root: Path = ROOT) -> int:
    """Copy every model or report file whose content is new into root/models/<name>/<time>_<hash>.json."""
    new = 0
    for pat in patterns:
        for f in glob.glob(pat):
            p = Path(f)
            try:
                b = p.read_bytes()
            except OSError:
                continue
            h = hashlib.sha1(b).hexdigest()[:10]
            dest = root / "models" / p.stem
            dest.mkdir(parents=True, exist_ok=True)
            if any(x.name.endswith(f"_{h}.json") for x in dest.iterdir()):
                continue
            stamp = datetime.fromtimestamp(p.stat().st_mtime, ET).strftime("%Y-%m-%d_%H%M")
            (dest / f"{stamp}_{h}.json").write_bytes(b)
            new += 1
    return new


def _span(con, table, col):
    try:
        n, a, b = con.execute(f"SELECT COUNT(*), MIN({col}), MAX({col}) FROM {table}").fetchone()
        return {"rows": n, "from": a, "to": b}
    except sqlite3.Error:
        return None


def report(now: float | None = None, root: Path = ROOT) -> dict:
    now = now or time.time()
    out = {"generated": now, "keep_days": KEEP_DAYS, "live": {}, "archive": {}, "history": {}}
    try:
        con = sqlite3.connect(f"file:{MAIN_DB}?mode=ro", uri=True, timeout=30)
        for t, c in list(MAIN.items()) + [("snaps", "ts"), ("results", "close_ts"), ("paper_trades", "ts"), ("forward_trades", "ts")]:
            out["live"][t] = _span(con, t, c)
        secs = con.execute("SELECT COUNT(DISTINCT CAST(ts AS INTEGER)) FROM index_live WHERE ts > ?", (now - 86400,)).fetchone()[0]
        out["last_day_recorded"] = round(secs / 86400, 3)
        con.close()
    except sqlite3.Error as e:
        out["live_error"] = str(e)
    try:
        con = sqlite3.connect(f"file:{TEAM_DB}?mode=ro", uri=True, timeout=30)
        for t, c in list(TEAM.items()) + [("answers", "ts"), ("team_bets", "ts")]:
            out["live"][t] = _span(con, t, c)
        con.close()
    except sqlite3.Error as e:
        out["team_error"] = str(e)
    for d in sorted(root.glob("*")) if root.exists() else []:
        if not d.is_dir():
            continue
        files = [f for f in d.rglob("*") if f.is_file()]
        days = sorted(f.name[:10] for f in files if f.name.endswith(".csv.gz"))
        out["archive"][d.name] = {"files": len(files), "mb": round(sum(f.stat().st_size for f in files) / 1e6, 1),
                                  "from": days[0] if days else None, "to": days[-1] if days else None}
    from .coins import COINS, paths
    for c in COINS:
        p = paths(c)["hist"]
        if p.exists():
            try:
                h = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=30)
                n, a, b = h.execute("SELECT COUNT(*), MIN(close_ts), MAX(close_ts) FROM markets").fetchone()
                out["history"][c] = {"windows": n, "from": a, "to": b, "mb": round(p.stat().st_size / 1e6)}
                h.close()
            except sqlite3.Error:
                pass
    try:
        t = sqlite3.connect("file:data/tsec.sqlite?mode=ro", uri=True, timeout=30)
        out["kalshi_trades"] = {"rows": t.execute("SELECT MAX(rowid) FROM tsec").fetchone()[0],
                                "mb": round(Path("data/tsec.sqlite").stat().st_size / 1e6)}
        t.close()
    except (sqlite3.Error, OSError):
        pass
    du = shutil.disk_usage(".")
    out["disk"] = {"free_gb": round(du.free / 1e9, 1), "total_gb": round(du.total / 1e9, 1),
                   "warn": du.free / 1e9 < DISK_WARN_GB}
    out["data_mb"] = round(sum(f.stat().st_size for f in Path("data").rglob("*") if f.is_file()) / 1e6)
    return out


def run(now: float | None = None, keep_days: int = KEEP_DAYS, write: bool = True) -> dict:
    now = now or time.time()
    before = now - keep_days * 86400
    moved = {}
    for db, tables in ((MAIN_DB, MAIN), (TEAM_DB, TEAM)):
        if not Path(db).exists():
            continue
        con = sqlite3.connect(db, timeout=60)
        for t, c in tables.items():
            try:
                moved[t] = archive_table(con, t, c, before)
            except sqlite3.Error as e:
                moved[t] = f"error: {e}"
        con.close()
    models = snapshot_models()
    rep = report(now)
    rep["moved_last_run"] = moved
    rep["models_saved_last_run"] = models
    if write:
        REPORT.write_text(json.dumps(rep, indent=1, default=str))
    return rep


if __name__ == "__main__":
    r = run()
    print("archived:", r["moved_last_run"], "| new model versions:", r["models_saved_last_run"],
          f"| disk free {r['disk']['free_gb']} GB" + (" (LOW)" if r["disk"]["warn"] else ""))

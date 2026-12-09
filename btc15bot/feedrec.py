"""Feed recorder (Dec 7, chart-reading research build 1): Kalshi streams the CF Benchmarks index twice, once a
second (cfbenchmarks_value, what Bunji trades on) and five times a second (cfbenchmarks_value_5hz). For the first
3 hours after each start, both are written with their arrival times to data/feed5hz.sqlite, so the lag study can
check whether the faster feed removes the ~20% of Kalshi's move that shows up before Bunji's index does.
Then recording stops (the disk is nearly full)."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

PATH = Path("data/feed5hz.sqlite")
HOURS = 3.0


class FeedRecorder:
    def __init__(self, path: Path = PATH, hours: float = HOURS) -> None:
        self.until = time.time() + hours * 3600
        self.con = sqlite3.connect(str(path), timeout=10)
        self.con.execute("CREATE TABLE IF NOT EXISTS feed (recv REAL, kind TEXT, index_id TEXT, t REAL, value REAL, raw TEXT)")
        self.con.commit()
        self.buf: list = []
        self.rows = 0
        self.on = True

    def __call__(self, kind: str, index_id: str, t, value, raw=None) -> None:
        if not self.on:
            return
        now = time.time()
        if now > self.until:
            self.flush()
            self.on = False
            return
        self.buf.append((now, kind, index_id, t, value, None if raw is None else json.dumps(raw)[:400]))
        if len(self.buf) >= 200:
            self.flush()

    def flush(self) -> None:
        if self.buf:
            try:
                self.con.executemany("INSERT INTO feed VALUES (?,?,?,?,?,?)", self.buf)
                self.con.commit()
                self.rows += len(self.buf)
            except sqlite3.Error:
                pass
            self.buf = []

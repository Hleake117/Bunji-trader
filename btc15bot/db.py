"""SQLite storage. One file holds everything the bot sees and does, so it can be replayed later."""
from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS spot (            -- one row per second: composite BTC/USD price
  ts REAL PRIMARY KEY, price REAL, sources INTEGER
);
CREATE TABLE IF NOT EXISTS quotes (          -- Kalshi market snapshot every poll
  ts REAL, ticker TEXT, open_ts REAL, close_ts REAL, strike REAL,
  yes_bid REAL, yes_ask REAL, no_bid REAL, no_ask REAL, spot REAL,
  sigma REAL, p_up REAL,
  PRIMARY KEY (ts, ticker)
);
CREATE TABLE IF NOT EXISTS results (         -- how each window settled
  ticker TEXT PRIMARY KEY, close_ts REAL, result TEXT, strike REAL
);
CREATE TABLE IF NOT EXISTS paper_trades (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, ticker TEXT, side TEXT,
  price REAL, contracts INTEGER, fee REAL, p_model REAL, edge REAL, secs_in REAL,
  result TEXT, pnl REAL, settled_ts REAL
);
CREATE INDEX IF NOT EXISTS quotes_ticker ON quotes(ticker, ts);
"""


def connect(path: str) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    return con

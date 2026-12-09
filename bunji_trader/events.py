"""The event log: one append-only table that every part of Bunji Trader writes to and reads from.

Agent messages, task states, decision stages, risk verdicts and paper-order events are all events. The
dashboard and the Pixel Agents office only read it. Rows can never be updated or deleted (SQLite triggers
refuse it), so history cannot be rewritten. Timestamps are UTC epoch seconds.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
import uuid
from dataclasses import dataclass
from typing import Callable, Iterable

log = logging.getLogger("events")

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  id TEXT UNIQUE NOT NULL,
  ts REAL NOT NULL,
  kind TEXT NOT NULL,
  agent TEXT,
  decision_id TEXT,
  market TEXT,
  strategy_id TEXT,
  payload TEXT NOT NULL,
  source TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_kind ON events(kind, seq);
CREATE INDEX IF NOT EXISTS events_decision ON events(decision_id, seq);
CREATE INDEX IF NOT EXISTS events_agent ON events(agent, seq);
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
  BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
  BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
"""

# Agent activity (drives the office). Message kinds live in agents.MessageType; order kinds in paper.py.
AGENT_TASK_STARTED = "AGENT_TASK_STARTED"
AGENT_THINKING = "AGENT_THINKING"
AGENT_WAITING = "AGENT_WAITING"
AGENT_COMMUNICATING = "AGENT_COMMUNICATING"
AGENT_TASK_COMPLETED = "AGENT_TASK_COMPLETED"
AGENT_ERROR = "AGENT_ERROR"
RISK_WARNING = "RISK_WARNING"
SYSTEM_FAILURE = "SYSTEM_FAILURE"
KILL_SWITCH = "KILL_SWITCH"
PERMISSION_DENIED = "PERMISSION_DENIED"


@dataclass(frozen=True)
class Event:
    seq: int
    id: str
    ts: float
    kind: str
    agent: str | None
    decision_id: str | None
    market: str | None
    strategy_id: str | None
    payload: dict
    source: str

    @staticmethod
    def from_row(r: Iterable) -> "Event":
        seq, id_, ts, kind, agent, dec, market, strat, payload, source = r
        return Event(seq, id_, ts, kind, agent, dec, market, strat, json.loads(payload), source)


class EventLog:
    COLS = "seq, id, ts, kind, agent, decision_id, market, strategy_id, payload, source"

    def __init__(self, con: sqlite3.Connection, source: str = "bunji") -> None:
        self.con, self.source = con, source
        con.executescript(SCHEMA)
        self._subs: list[Callable[[Event], None]] = []

    def append(self, kind: str, payload: dict | None = None, *, agent: str | None = None,
               decision_id: str | None = None, market: str | None = None, strategy_id: str | None = None,
               ts: float | None = None, event_id: str | None = None, source: str | None = None) -> Event:
        ev_id = event_id or uuid.uuid4().hex
        ts = time.time() if ts is None else ts
        body = json.dumps(payload or {}, sort_keys=True, default=str)
        cur = self.con.execute(
            "INSERT INTO events (id, ts, kind, agent, decision_id, market, strategy_id, payload, source) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (ev_id, ts, kind, agent, decision_id, market, strategy_id, body, source or self.source))
        self.con.commit()
        ev = Event(cur.lastrowid, ev_id, ts, kind, agent, decision_id, market, strategy_id,
                   json.loads(body), source or self.source)
        for fn in list(self._subs):              # a failing reader (the office, the dashboard) never stops a writer
            try:
                fn(ev)
            except Exception as e:               # noqa: BLE001
                log.warning("event subscriber failed: %s", e)
        return ev

    def subscribe(self, fn: Callable[[Event], None]) -> None:
        self._subs.append(fn)

    def get(self, event_id: str) -> Event | None:
        r = self.con.execute(f"SELECT {self.COLS} FROM events WHERE id = ?", (event_id,)).fetchone()
        return Event.from_row(r) if r else None

    def since(self, seq: int = 0, limit: int = 1000, kinds: Iterable[str] | None = None) -> list[Event]:
        q, args = f"SELECT {self.COLS} FROM events WHERE seq > ?", [seq]
        if kinds:
            kinds = list(kinds)
            q += f" AND kind IN ({','.join('?' * len(kinds))})"
            args += kinds
        q += " ORDER BY seq LIMIT ?"
        return [Event.from_row(r) for r in self.con.execute(q, (*args, limit))]

    def for_decision(self, decision_id: str) -> list[Event]:
        return [Event.from_row(r) for r in self.con.execute(
            f"SELECT {self.COLS} FROM events WHERE decision_id = ? ORDER BY seq", (decision_id,))]

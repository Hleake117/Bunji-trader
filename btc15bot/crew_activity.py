"""Which Bunji Trader agent is doing the engine's real work, written to the agents' event log.

The engine already does the work the twelve agents stand for: it opens every 15-minute window, stands
aside before scheduled news, places and pulls paper orders, retrains models, audits itself and keeps the
data. This module names the agent responsible for each of those steps and appends it to the append-only
event log (data/events.sqlite, bunji_trader/events.py). The Pixel Agents office (office_bridge.py) and
the dashboard only read that log, so an agent on screen is never busier than the engine really is.

Nothing here can change what the engine does: every call is best-effort and swallows its own errors.
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import uuid
from pathlib import Path

from bunji_trader.events import (AGENT_COMMUNICATING, AGENT_ERROR, AGENT_TASK_COMPLETED, AGENT_TASK_STARTED,
                                 EventLog)

log = logging.getLogger("crew")
EVENTS_DB = Path("data/events.sqlite")

# Engine background jobs (btc15bot/<module>.py run by Engine._run_job): owner and what the work is.
JOB_OWNER: dict[str, tuple[str, str, str]] = {
    "learner": ("vegapunk", "Retraining the {coin} model", "Bash"),
    "pooled": ("vegapunk", "Training the all-coins model", "Bash"),
    "team_learn": ("vegapunk", "Refitting the support models", "Bash"),
    "maker": ("sanji", "Researching resting orders for {coin}", "Read"),
    "fillcheck": ("sanji", "Checking paper fills against Kalshi's trade tape", "Read"),
    "losses": ("chopper", "Investigating every loss", "Read"),
    "gate": ("aragorn", "Checking the forward-test gate", "Read"),
    "replay": ("aragorn", "Replaying the books on unseen history", "Bash"),
    "oostest": ("aragorn", "Out-of-sample backtest: train 2011-2020, test 2021-2026", "Bash"),
    "event_test": ("robin", "Testing the news calendar on history", "Read"),
    "lagstudy": ("legolas", "Measuring price-feed lag", "Read"),
    "auditor": ("usopp", "Auditing {coin}", "Read"),
    "archive": ("franky", "Archiving old data, keeping model versions", "Bash"),
    "marketdata": ("franky", "Recording contract rules and order-book depth", "Bash"),
    "longhist": ("franky", "Downloading Bitstamp 1-minute history (2011 on)", "Bash"),
    "ndx": ("franky", "Downloading Nasdaq-100 markets", "Bash"),
    "slowscan": ("nami", "Scanning slower Kalshi markets", "Read"),
}


def owner_of_engine_event(kind: str, text: str) -> str | None:
    """The agent an engine event (Engine.event(kind, text)) belongs to, or None when the job
    wrapper already shows it (learn) or nobody owns it."""
    if kind == "skip":
        if "standing aside" in text:
            return "robin"                       # scheduled news / events calendar
        if "risk manager" in text:
            return "thorin"
        return "law"                             # the strategy found no edge worth the price
    if kind in ("bet", "fill", "rest", "pull"):
        return "sanji"
    if kind in ("win", "loss"):
        return "chopper"
    if kind == "audit":
        return "usopp"
    if kind == "alert":
        return "thorin"
    if kind in ("data", "key", "error"):
        return "franky"
    if kind in ("start", "stop", "mode"):
        return "gandalf"
    return None


class CrewActivity:
    """Appends agent activity for the engine. Safe to call from the event loop and from threads."""

    def __init__(self, path: Path = EVENTS_DB) -> None:
        self.path = path
        self._log: EventLog | None = None
        self._lock = threading.Lock()

    def _events(self) -> EventLog:
        if self._log is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            con = sqlite3.connect(self.path, timeout=5, check_same_thread=False)
            con.execute("PRAGMA journal_mode=WAL")
            self._log = EventLog(con, source="engine")
        return self._log

    def _append(self, kind: str, agent: str, payload: dict, market: str | None = None) -> None:
        try:
            with self._lock:
                self._events().append(kind, payload, agent=agent, market=market)
        except Exception as e:                   # noqa: BLE001 - the office must never stop the engine
            log.warning("crew activity not recorded: %s", e)

    def started(self, agent: str, text: str, tool: str = "Task", market: str | None = None) -> str:
        task = uuid.uuid4().hex[:12]
        self._append(AGENT_TASK_STARTED, agent, {"task": task, "text": text, "tool": tool}, market)
        return task

    def completed(self, agent: str, task: str, ok: bool = True, text: str = "") -> None:
        self._append(AGENT_TASK_COMPLETED, agent, {"task": task, "ok": ok, "text": text})

    def said(self, agent: str, text: str, market: str | None = None) -> None:
        self._append(AGENT_COMMUNICATING, agent, {"text": text}, market)

    def error(self, agent: str, text: str) -> None:
        self._append(AGENT_ERROR, agent, {"text": text})

    # ---- engine hooks
    def job_started(self, module: str, coin: str) -> tuple[str, str] | None:
        own = JOB_OWNER.get(module)
        if not own:
            return None
        agent, text, tool = own
        return agent, self.started(agent, text.format(coin=coin if coin != "ALL" else "all coins"), tool)

    def job_finished(self, handle: tuple[str, str] | None, ok: bool, text: str = "") -> None:
        if handle:
            self.completed(handle[0], handle[1], ok, text)

    def engine_event(self, kind: str, text: str) -> None:
        agent = owner_of_engine_event(kind, text)
        if agent is None:
            return
        if kind == "error":
            self.error(agent, text)
        else:
            self.said(agent, text)

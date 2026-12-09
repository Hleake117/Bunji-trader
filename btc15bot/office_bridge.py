"""Feeds the Bunji Trader HQ (Pixel Agents office) from the agents' event log, and keeps the office running.

Reads data/events.sqlite (append-only, bunji_trader/events.py) read-only and posts each agent activity to
the office at POST /api/hooks/bunji (office/server/src/bunji/bunjiRuntime.ts). It never writes the log and
never invents activity: a message the engine logged is shown for MESSAGE_SHOW_S so the eye can catch it,
a task stays on screen exactly until the engine logs its end.

The office itself is office/dist/bunji-office.js under node, with HOME set to data/office so its layout,
token and settings stay separate from any Pixel Agents office the owner runs for Claude Code. The engine
starts it (OfficeKeeper) when node is installed; with no node the engine runs exactly as before.
"""
from __future__ import annotations

import glob
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from bunji_trader.events import (AGENT_COMMUNICATING, AGENT_ERROR, AGENT_TASK_COMPLETED, AGENT_TASK_STARTED,
                                 AGENT_THINKING, AGENT_WAITING)

log = logging.getLogger("office")

EVENTS_DB = Path("data/events.sqlite")
OFFICE_HOME = Path("data/office")
OFFICE_SCRIPT = Path("office/dist/bunji-office.js")
OFFICE_PORT = 3317
SESSION_ID = "bunji-trader"
HOOK_EVENT = "BunjiActivity"
CREW = ("gandalf", "thorin", "nami", "legolas", "robin", "law", "aragorn", "vegapunk", "sanji", "franky",
        "usopp", "chopper")
MESSAGE_SHOW_S = 8.0          # how long a logged message stays on its agent
ERROR_SHOW_S = 15 * 60.0      # an error bubble clears on the agent's next good task, or after this
REBUILD_WINDOW_S = 6 * 3600   # on start, tasks begun this recently and never ended are shown as open
POLL_S = 1.0


def _human(kind: str) -> str:
    return kind.replace("_", " ").capitalize()


@dataclass
class BridgeState:
    last_seq: int = 0
    open_tasks: dict[tuple[str, str], dict] = field(default_factory=dict)   # (agent, task) -> {text, tool}
    expiring: list[tuple[float, str, str]] = field(default_factory=list)    # (due, agent, task): shown messages
    errors: dict[str, float] = field(default_factory=dict)                  # agent -> since


class Bridge:
    """Event log -> office activities. `post` is injectable for tests."""

    def __init__(self, db: Path = EVENTS_DB, home: Path = OFFICE_HOME, post=None, clock=time.time) -> None:
        self.db, self.home, self.clock = db, home, clock
        self.state = BridgeState()
        self._post = post or self._http_post
        self._office_id: tuple | None = None
        self._started = False

    # ---- reading the log
    def _con(self) -> sqlite3.Connection | None:
        if not self.db.exists():
            return None
        return sqlite3.connect(f"file:{self.db}?mode=ro", uri=True, timeout=5)

    def _rows(self, con, seq: int, limit: int = 500):
        return con.execute("SELECT seq, ts, kind, agent, market, payload FROM events WHERE seq > ? ORDER BY seq LIMIT ?",
                           (seq, limit)).fetchall()

    def start(self) -> None:
        """Begin at the end of the log, with the tasks still open from the last few hours."""
        self._started = True
        con = self._con()
        if con is None:
            return
        try:
            top = con.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0]
            since = self.clock() - REBUILD_WINDOW_S
            rows = con.execute(
                "SELECT seq, ts, kind, agent, market, payload FROM events WHERE ts >= ? AND kind IN (?, ?) ORDER BY seq",
                (since, AGENT_TASK_STARTED, AGENT_TASK_COMPLETED)).fetchall()
        finally:
            con.close()
        for _seq, _ts, kind, agent, _market, payload in rows:
            if agent not in CREW:
                continue
            p = json.loads(payload or "{}")
            key = (agent, str(p.get("task", "")))
            if kind == AGENT_TASK_STARTED:
                self.state.open_tasks[key] = {"text": p.get("text"), "tool": p.get("tool")}
            else:
                self.state.open_tasks.pop(key, None)
        self.state.last_seq = top

    def activities(self, row) -> list[dict]:
        """One log row -> the office activities it stands for (also updates what is open)."""
        seq, ts, kind, agent, market, payload = row
        if agent not in CREW:
            return []
        p = json.loads(payload or "{}")
        st, now = self.state, self.clock()
        if kind == AGENT_TASK_STARTED:
            task = str(p.get("task") or f"e{seq}")
            st.open_tasks[(agent, task)] = {"text": p.get("text"), "tool": p.get("tool")}
            return [self._act(agent, "task_started", task, p.get("text"), p.get("tool"))]
        if kind == AGENT_TASK_COMPLETED:
            task = str(p.get("task") or "")
            out = []
            if st.open_tasks.pop((agent, task), None) is not None:
                out.append(self._act(agent, "task_completed", task))
            if p.get("ok", True) and st.errors.pop(agent, None) is not None:
                out.append(self._act(agent, "error_cleared"))
            return out
        if kind == AGENT_ERROR:
            st.errors[agent] = now
            return [self._act(agent, "error", text=p.get("text"))]
        if kind == AGENT_WAITING:
            return [self._act(agent, "waiting")]
        # A message, a thought, or any other thing the agent logged (pipeline messages, verdicts):
        # shown briefly as what it is.
        text = p.get("text") or p.get("summary") or (_human(kind) + (f" · {market}" if market else ""))
        task = f"m{seq}"
        st.expiring.append((now + MESSAGE_SHOW_S, agent, task))
        tool = "Read" if kind == AGENT_THINKING else "Write"
        return [self._act(agent, "task_started", task, text, tool)]

    @staticmethod
    def _act(agent: str, kind: str, task: str | None = None, text: str | None = None, tool: str | None = None) -> dict:
        a = {"agent": agent, "kind": kind}
        if task:
            a["task_id"] = task
        if text:
            a["text"] = str(text)[:120]
        if tool:
            a["tool"] = tool
        return a

    def due(self) -> list[dict]:
        """Messages whose show time is over, and errors left unanswered too long."""
        now, st, out = self.clock(), self.state, []
        keep = []
        for due, agent, task in st.expiring:
            if due <= now:
                out.append(self._act(agent, "task_completed", task))
            else:
                keep.append((due, agent, task))
        st.expiring = keep
        for agent, since in list(st.errors.items()):
            if now - since > ERROR_SHOW_S:
                del st.errors[agent]
                out.append(self._act(agent, "error_cleared"))
        return out

    def snapshot(self) -> list[dict]:
        """Everything open now, for an office that just (re)started."""
        out = [self._act(a, "task_started", t, v.get("text"), v.get("tool")) for (a, t), v in self.state.open_tasks.items()]
        out += [self._act(a, "error") for a in self.state.errors]
        return out

    # ---- talking to the office
    def _office(self) -> dict | None:
        f = self.home / ".pixel-agents" / "server.json"
        try:
            return json.loads(f.read_text())
        except (OSError, ValueError):
            return None

    def _http_post(self, office: dict, act: dict) -> bool:
        body = json.dumps({"session_id": SESSION_ID, "hook_event_name": HOOK_EVENT, **act}).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{int(office['port'])}/api/hooks/bunji", data=body, method="POST",
                                     headers={"Content-Type": "application/json",
                                              "Authorization": f"Bearer {office['token']}"})
        try:
            with urllib.request.urlopen(req, timeout=2) as r:
                return r.status == 200
        except OSError:
            return False

    def step(self) -> int:
        """Read new rows and post them; returns how many activities were sent."""
        if not self._started:
            self.start()
        acts: list[dict] = []
        con = self._con()
        if con is not None:
            try:
                for row in self._rows(con, self.state.last_seq):
                    self.state.last_seq = row[0]
                    acts += self.activities(row)
            finally:
                con.close()
        acts += self.due()
        office = self._office()
        if not office:
            return 0
        oid = (office.get("pid"), office.get("startedAt"))
        if oid != self._office_id:                 # a new office: show it everything already open
            self._office_id = oid
            acts = self.snapshot() + acts           # repeats are ignored by the office
        sent = 0
        for a in acts:
            if self._post(office, a):
                sent += 1
        return sent

    def run_forever(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                self.step()
            except Exception as e:                 # noqa: BLE001
                log.warning("office bridge: %s", e)
            stop.wait(POLL_S)


def find_node() -> str | None:
    """node on PATH, or where Homebrew, the installer, nvm or volta put it (launchd's PATH is short)."""
    home = Path.home()
    cands = [shutil.which("node"), "/opt/homebrew/bin/node", "/usr/local/bin/node", str(home / ".homebrew/bin/node"),
             str(home / ".volta/bin/node"), str(home / ".local/bin/node")]
    cands += sorted(glob.glob(str(home / ".nvm/versions/node/*/bin/node")), reverse=True)
    cands += [str(home / ".bun/bin/bun")]          # Bun runs the bundled office too, if that is all there is
    for c in cands:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


class OfficeKeeper:
    """Keeps the office server and the bridge running beside the engine. Never raises into the engine."""

    def __init__(self, port: int = OFFICE_PORT) -> None:
        self.port = port
        self.proc: subprocess.Popen | None = None
        self.bridge = Bridge()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.status = "not started"
        self._last_spawn = 0.0

    def healthy(self) -> bool:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/health", timeout=2) as r:
                return r.status == 200
        except OSError:
            return False

    def url(self) -> str | None:
        info = self.bridge._office()
        return f"http://127.0.0.1:{info['port']}/?token={info['token']}" if info else None

    def ensure(self) -> str:
        """Start what isn't running. Returns a one-line status."""
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self.bridge.run_forever, args=(self._stop,),
                                            name="office-bridge", daemon=True)
            self._thread.start()
        if self.healthy():
            self.status = "running"
            return self.status
        if not OFFICE_SCRIPT.exists():
            self.status = "office not built (office/dist/bunji-office.js missing)"
            return self.status
        node = find_node()
        if not node:
            self.status = "node not installed: the office needs Node.js 20 or newer"
            return self.status
        if time.time() - self._last_spawn < 60:
            return self.status
        self._last_spawn = time.time()
        OFFICE_HOME.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ, HOME=str(OFFICE_HOME.resolve()))
        logf = open(OFFICE_HOME / "office.log", "ab")
        self.proc = subprocess.Popen([node, str(OFFICE_SCRIPT), "--port", str(self.port)], env=env,
                                     stdout=logf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                     start_new_session=True)   # outlives an engine restart; the next engine reuses it
        self.status = f"starting (pid {self.proc.pid})"
        return self.status

    def stop(self) -> None:
        self._stop.set()

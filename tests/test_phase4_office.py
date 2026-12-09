"""Phase 4: the Pixel Agents office shows only what the engine really did.

The engine names the agent for each step (crew_activity.py) in the append-only event log; the bridge
(office_bridge.py) turns log rows into office activities. These tests pin the mapping, that nothing appears
without a log row, that tasks end exactly when the log says so, and (when node and the built office are
present) the whole path into a running office.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import time
import unittest
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory

from btc15bot.crew_activity import JOB_OWNER, CrewActivity, owner_of_engine_event
from btc15bot.office_bridge import CREW, MESSAGE_SHOW_S, Bridge, find_node

ROOT = Path(__file__).resolve().parents[1]


class Clock:
    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class CrewMappingTest(unittest.TestCase):
    def test_every_owner_is_a_real_agent(self):
        for module, (agent, _text, _tool) in JOB_OWNER.items():
            self.assertIn(agent, CREW, module)
        for kind, text in [("skip", "KX: standing aside, Fed decision at 2:00 PM"), ("skip", "KX: risk manager held it back"),
                           ("skip", "KX: edge too small (edge +0.4 pts)"), ("bet", "UP x1"), ("win", ""), ("loss", ""),
                           ("audit", ""), ("alert", ""), ("error", ""), ("data", ""), ("start", "")]:
            self.assertIn(owner_of_engine_event(kind, text), CREW, (kind, text))

    def test_who_does_what(self):
        self.assertEqual(owner_of_engine_event("skip", "KX: standing aside, CPI at 8:30 AM"), "robin")
        self.assertEqual(owner_of_engine_event("skip", "KX: risk manager held it back, daily loss limit"), "thorin")
        self.assertEqual(owner_of_engine_event("skip", "KX: price too high (edge -1.0 pts)"), "law")
        self.assertEqual(owner_of_engine_event("bet", "UP x2 @ 41¢"), "sanji")
        self.assertEqual(owner_of_engine_event("loss", "Resting order: -0.41"), "chopper")
        self.assertIsNone(owner_of_engine_event("learn", "Retraining"))   # the job wrapper shows that work
        self.assertEqual(JOB_OWNER["longhist"][0], "franky")
        self.assertEqual(JOB_OWNER["gate"][0], "aragorn")


class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.db = Path(self.tmp.name) / "events.sqlite"
        self.home = Path(self.tmp.name) / "office"
        (self.home / ".pixel-agents").mkdir(parents=True)
        self.crew = CrewActivity(self.db)
        self.clock = Clock()
        self.posted: list[dict] = []
        self.bridge = Bridge(self.db, self.home, post=lambda office, a: self.posted.append(a) or True, clock=self.clock)

    def tearDown(self):
        self.tmp.cleanup()

    def office_up(self, pid=1, started=1):
        (self.home / ".pixel-agents" / "server.json").write_text(json.dumps({"port": 1, "token": "t", "pid": pid,
                                                                              "startedAt": started}))

    def test_nothing_is_shown_without_a_log_row(self):
        self.office_up()
        self.bridge.step()
        self.clock.t += 3600
        self.bridge.step()
        self.assertEqual(self.posted, [])

    def test_a_task_shows_from_its_start_to_its_logged_end(self):
        self.office_up()
        self.bridge.step()
        h = self.crew.job_started("longhist", "ALL")
        self.bridge.step()
        self.assertEqual([a["kind"] for a in self.posted], ["task_started"])
        self.assertEqual(self.posted[0]["agent"], "franky")
        self.clock.t += 3 * 3600                    # still running: still shown, nothing invented meanwhile
        self.bridge.step()
        self.assertEqual(len(self.posted), 1)
        self.crew.job_finished(h, True)
        self.bridge.step()
        self.assertEqual([a["kind"] for a in self.posted], ["task_started", "task_completed"])
        self.assertEqual(self.posted[1]["task_id"], self.posted[0]["task_id"])

    def test_a_message_is_shown_briefly_then_cleared(self):
        self.office_up()
        self.bridge.step()
        self.crew.said("nami", "Opened KXBTC15M-26DEC091515-15", market="KXBTC15M-26DEC091515-15")
        self.bridge.step()
        self.assertEqual(self.posted[-1]["kind"], "task_started")
        self.clock.t += MESSAGE_SHOW_S - 1
        self.bridge.step()
        self.assertEqual(len(self.posted), 1)
        self.clock.t += 2
        self.bridge.step()
        self.assertEqual(self.posted[-1]["kind"], "task_completed")

    def test_an_error_clears_on_the_agents_next_good_task(self):
        self.office_up()
        self.bridge.step()
        self.crew.error("franky", "Nightly backup failed")
        h = self.crew.job_started("archive", "ALL")
        self.crew.job_finished(h, True)
        self.bridge.step()
        self.assertEqual([a["kind"] for a in self.posted], ["error", "task_started", "task_completed", "error_cleared"])

    def test_a_restarted_bridge_shows_tasks_still_open(self):
        h = self.crew.job_started("marketdata", "ALL")
        done = self.crew.job_started("gate", "ALL")
        self.crew.job_finished(done, True)
        self.office_up()
        self.bridge.step()                           # starts at the end of the log, with open tasks
        self.assertEqual([(a["agent"], a["kind"]) for a in self.posted], [("franky", "task_started")])
        self.assertEqual(self.posted[0]["task_id"], h[1])

    def test_a_restarted_office_gets_everything_open_again(self):
        self.office_up(pid=1)
        self.bridge.step()
        self.crew.job_started("replay", "ALL")
        self.bridge.step()
        self.posted.clear()
        self.office_up(pid=2, started=2)
        self.bridge.step()
        self.assertEqual([(a["agent"], a["kind"]) for a in self.posted], [("aragorn", "task_started")])

    def test_rows_from_unknown_agents_are_ignored(self):
        self.crew.said("gandalf", "Engine running")        # creates the log; before the bridge starts
        self.office_up()
        self.bridge.step()
        con = sqlite3.connect(self.db)
        con.execute("INSERT INTO events (id, ts, kind, agent, payload, source) VALUES ('x', 1, 'AGENT_TASK_STARTED',"
                    " 'mallory', '{\"task\": \"t\"}', 'test')")
        con.commit()
        self.bridge.step()
        self.assertEqual(self.posted, [])

    def test_the_bridge_never_writes_the_log(self):
        self.crew.said("gandalf", "Engine running in PAPER mode")
        before = self.db.read_bytes()
        self.office_up()
        for _ in range(3):
            self.bridge.step()
        self.assertEqual(self.db.read_bytes(), before)


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


@unittest.skipUnless(find_node() and (ROOT / "office/dist/bunji-office.js").exists(), "node or built office missing")
class OfficeEndToEndTest(unittest.TestCase):
    """The real office (node) fed by the real bridge from a real event log."""

    def test_engine_activity_reaches_the_office(self):
        with TemporaryDirectory() as tmp:
            home, db, port = Path(tmp) / "office", Path(tmp) / "events.sqlite", _free_port()
            home.mkdir()
            proc = subprocess.Popen([find_node(), str(ROOT / "office/dist/bunji-office.js"), "--port", str(port)],
                                    env=dict(os.environ, HOME=str(home)), stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
            try:
                for _ in range(100):
                    try:
                        urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1)
                        break
                    except OSError:
                        time.sleep(0.1)
                crew, bridge = CrewActivity(db), Bridge(db, home)
                bridge.step()
                crew.job_started("longhist", "ALL")
                crew.said("sanji", "UP x1 @ 41¢ on KXBTC15M")
                self.assertEqual(bridge.step(), 2)              # both accepted by the office (HTTP 200)
                # a wrong token is refused
                bad = urllib.request.Request(f"http://127.0.0.1:{port}/api/hooks/bunji", data=b"{}", method="POST",
                                             headers={"Content-Type": "application/json", "Authorization": "Bearer x"})
                with self.assertRaises(urllib.error.HTTPError):
                    urllib.request.urlopen(bad, timeout=2)
            finally:
                proc.terminate()
                proc.wait(5)


if __name__ == "__main__":
    unittest.main()

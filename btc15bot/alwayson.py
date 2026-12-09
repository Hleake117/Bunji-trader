"""Working towards 24/7: a heartbeat every 30 seconds, an uptime log (restarts, the Mac asleep or off), and the
Mac's power and sleep state, so the Team page can show how close Bunji is to running all the time."""
from __future__ import annotations

import asyncio
import re
import sys
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS uptime (start REAL, last REAL, ended TEXT);
"""
BEAT = 30.0
SLEPT_AFTER = 120.0        # a heartbeat this late means the Mac (or Bunji) was suspended


class Uptime:
    def __init__(self, store) -> None:
        self.store = store
        self.con = store.con
        self.con.executescript(SCHEMA)
        now = time.time()
        prev = self.con.execute("SELECT rowid, last FROM uptime ORDER BY start DESC LIMIT 1").fetchone()
        if prev and not self.con.execute("SELECT ended FROM uptime WHERE rowid = ?", (prev[0],)).fetchone()[0]:
            self.con.execute("UPDATE uptime SET ended = ? WHERE rowid = ?",
                             ("restart" if now - prev[1] < 90 else "stopped", prev[0]))
        self.row = self.con.execute("INSERT INTO uptime VALUES (?,?,NULL)", (now, now)).lastrowid
        self.last = now
        self.con.commit()
        self.power: dict = {}

    def beat(self, now: float | None = None) -> None:
        now = now or time.time()
        if now - self.last > SLEPT_AFTER:                        # we were frozen: the Mac slept or stalled
            self.con.execute("UPDATE uptime SET ended = 'asleep' WHERE rowid = ?", (self.row,))
            self.row = self.con.execute("INSERT INTO uptime VALUES (?,?,NULL)", (now, now)).lastrowid
        else:
            self.con.execute("UPDATE uptime SET last = ? WHERE rowid = ?", (now, self.row))
        self.last = now
        self.con.commit()

    def summary(self, now: float | None = None) -> dict:
        now = now or time.time()
        runs = [list(r) for r in self.con.execute("SELECT start, last, ended FROM uptime WHERE last > ? ORDER BY start",
                                                   (now - 7 * 86400,))]
        if runs and runs[-1][2] is None and now - runs[-1][1] < SLEPT_AFTER:
            runs[-1][1] = now                                    # the current run is still going
        def share(span):
            lo = now - span
            up = sum(max(0.0, min(b, now) - max(a, lo)) for a, b, _e in runs)
            first = min((a for a, _b, _e in runs), default=now)
            return round(up / (now - max(lo, first)), 4) if now - max(lo, first) > 60 else None
        gaps = []
        for (a1, b1, e1), (a2, _b2, _e2) in zip(runs, runs[1:]):
            g = a2 - b1
            if g > 45:
                gaps.append({"from": b1, "to": a2, "seconds": round(g), "why": {"asleep": "Mac asleep or paused",
                             "restart": "restart", "stopped": "Bunji not running (Mac off, asleep or app stopped)"}.get(e1, e1 or "")})
        first = runs[0][0] if runs else now
        return {"day": share(86400), "week": share(7 * 86400), "tracked_since": first, "running_since": runs[-1][0] if runs else now,
                "gaps": gaps[-8:][::-1], "power": self.power}

    async def loop(self) -> None:
        checked = 0.0
        while True:
            try:
                self.beat()
                if time.time() - checked > 3600:
                    checked = time.time()
                    self.power = await read_power()
            except Exception:
                pass
            await asyncio.sleep(BEAT)


async def _run(*cmd) -> str:
    p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    out, _ = await asyncio.wait_for(p.communicate(), 10)
    return out.decode(errors="replace")


async def read_power() -> dict:
    """Read-only: battery or charger, the sleep timer, and (on a laptop) whether the lid is closed."""
    if sys.platform != "darwin":
        return {}
    out = {"checked": time.time()}
    try:
        batt = await _run("pmset", "-g", "batt")
        out["source"] = "charger" if "AC Power" in batt else "battery" if "Battery Power" in batt else None
        m = re.search(r"(\d+)%", batt)
        out["battery"] = int(m.group(1)) if m else None
        out["laptop"] = "InternalBattery" in batt
        cfg = await _run("pmset", "-g")
        m = re.search(r"^\s*sleep\s+(\d+)", cfg, re.M)
        out["sleep_minutes"] = int(m.group(1)) if m else None
        out["sleep_prevented"] = "caffeinate" in cfg or "sleep prevented" in cfg
        m = re.search(r"^\s*autorestart\s+(\d)", cfg, re.M)
        out["autorestart"] = (m.group(1) == "1") if m else None
        lid = await _run("ioreg", "-r", "-k", "AppleClamshellState", "-d", "4")
        m = re.search(r'"AppleClamshellState" = (Yes|No)', lid)
        out["lid_closed"] = (m.group(1) == "Yes") if m else None
    except Exception as e:
        out["error"] = str(e)[:120]
    return out

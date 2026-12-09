"""Running like production: keep the engine log from growing without limit, and back up what Bunji has learned
every night into Bunji/Backups/<weekday>/ (seven rotating slots, so old backups are simply overwritten).
The per-second futures prices are left out of the nightly copy: they are large and the lead test only needs
recent weeks of them."""
from __future__ import annotations

import shutil
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
LOG = Path("data/engine.log")
LOG_MAX = 20_000_000
BACKUPS = Path("../Backups")
SMALL = ["config.json", "data/gate.json", "data/loss_report.json", "data/team_learn.json", "data/event_test.json",
         "data/trials.jsonl", "data/audit_history.json"]


def rotate_log() -> bool:
    """Copy a big engine.log to engine.log.1 and empty it in place (the service keeps appending to the same file)."""
    try:
        if LOG.stat().st_size <= LOG_MAX:
            return False
        shutil.copyfile(LOG, LOG.with_suffix(".log.1"))
        with LOG.open("r+") as f:
            f.truncate(0)
        return True
    except OSError:
        return False


def backup(now: float | None = None) -> dict:
    now = now or time.time()
    slot = BACKUPS / datetime.fromtimestamp(now, ET).strftime("%A")
    slot.mkdir(parents=True, exist_ok=True)
    done = []
    src = sqlite3.connect("file:data/btc15.sqlite?mode=ro", uri=True, timeout=60)
    dst = sqlite3.connect(str(slot / "btc15.sqlite"))
    src.backup(dst)
    dst.close()
    src.close()
    done.append("btc15.sqlite")
    team = Path("data/team.sqlite")
    if team.exists():
        out = slot / "team.sqlite"
        tmp = out.with_suffix(".tmp")
        # A "file:...?mode=ro" name in ATTACH is only read as a URI when the main connection was opened
        # in URI mode. macOS's Python builds SQLite with URIs on by default; Linux builds don't.
        d = sqlite3.connect(tmp.resolve().as_uri(), uri=True)
        d.execute("ATTACH DATABASE ? AS src", (team.resolve().as_uri() + "?mode=ro",))
        tables = [r[0] for r in d.execute("SELECT name FROM src.sqlite_master WHERE type = 'table'")
                  if r[0] != "fut_ticks" and not r[0].startswith("sqlite_")]
        for t in tables:
            d.execute(f"DROP TABLE IF EXISTS main.{t}")
            d.execute(f"CREATE TABLE main.{t} AS SELECT * FROM src.{t}")
        d.commit()
        d.execute("DETACH DATABASE src")
        d.close()
        tmp.replace(out)
        done.append("team.sqlite (without futures ticks)")
    for f in SMALL + [str(p) for p in Path("models").glob("*.json")]:
        p = Path(f)
        if p.exists():
            dest = slot / p.as_posix().replace("/", "__")
            shutil.copyfile(p, dest)
            done.append(p.name)
    (slot / "BACKUP_TIME.txt").write_text(datetime.fromtimestamp(now, ET).strftime("%Y-%m-%d %H:%M %Z") + "\n")
    return {"slot": str(slot), "files": done, "ts": now}

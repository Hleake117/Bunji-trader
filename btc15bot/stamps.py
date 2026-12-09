"""Settings stamps: every bet records which settings, models and code it ran under, so results from different
setups are never mixed without anyone noticing. A stamp is a short hash; the stamps table keeps what it means."""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import asdict
from pathlib import Path

SCHEMA = "CREATE TABLE IF NOT EXISTS stamps (stamp TEXT PRIMARY KEY, first_seen REAL, payload TEXT);"
IGNORE = {"server_port", "db_path", "kalshi_base", "series_ticker", "kalshi_poll_seconds", "learn_every_hours"}


def code_version() -> str:
    """Hash of Bunji's own source files (code changes only take effect after a restart anyway)."""
    h = hashlib.sha1()
    for p in sorted(Path(__file__).parent.glob("*.py")):
        h.update(p.name.encode())
        h.update(p.read_bytes())
    return h.hexdigest()[:8]


class Stamps:
    def __init__(self, eng) -> None:
        self.eng = eng
        self.con = eng.team_store.con
        self.con.executescript(SCHEMA)
        self.code = code_version()
        self.payload: dict = {}
        self.stamp = ""
        self.check(announce=True)

    def build(self) -> dict:
        eng = self.eng
        cfg = {k: v for k, v in asdict(eng.cfg).items() if k not in IGNORE}
        models = {c: cs.predictor.spec.get("version") for c, cs in eng.coins.items()}
        team = (eng.desk.models or {}).get("generated") if getattr(eng, "desk", None) else None
        return {"code": self.code, "config": cfg, "models": models, "team_models": team}

    def check(self, announce: bool = False) -> str:
        p = self.build()
        stamp = hashlib.sha1(json.dumps(p, sort_keys=True, default=str).encode()).hexdigest()[:8]
        if stamp != self.stamp:
            old = self.payload
            self.con.execute("INSERT OR IGNORE INTO stamps VALUES (?,?,?)", (stamp, time.time(), json.dumps(p, default=str)))
            self.con.commit()
            if self.stamp:
                changes = self.diff(old, p)
                self.eng.event("stamp", f"Settings changed ({self.stamp} → {stamp}): " + ", ".join(changes)[:300])
                if self.eng.cfg.db_path != ":memory:":
                    from . import ledger
                    ledger.record("settings", stamp=stamp, previous=self.stamp, changes=changes)
            elif announce:
                self.eng.event("stamp", f"Running with settings stamp {stamp}")
            self.stamp, self.payload = stamp, p
        return self.stamp

    @staticmethod
    def diff(a: dict, b: dict) -> list[str]:
        out = []
        if a.get("code") != b.get("code"):
            out.append("code updated")
        for k in sorted(set(a.get("config", {})) | set(b.get("config", {}))):
            if a.get("config", {}).get(k) != b.get("config", {}).get(k):
                out.append(f"{k}: {a.get('config', {}).get(k)} → {b.get('config', {}).get(k)}")
        for c in sorted(set(a.get("models", {})) | set(b.get("models", {}))):
            if a.get("models", {}).get(c) != b.get("models", {}).get(c):
                out.append(f"{c} model retrained")
        if a.get("team_models") != b.get("team_models"):
            out.append("team models refitted")
        return out or ["no visible difference"]

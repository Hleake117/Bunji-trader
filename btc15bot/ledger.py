"""Trial ledger: every rule search, model refit and settings change is written down, because each one is
another chance to find something by luck. The auditor uses the running count to deflate results."""
from __future__ import annotations

import json
import time
from pathlib import Path

PATH = Path("data/trials.jsonl")


def record(kind: str, **fields) -> None:
    try:
        with PATH.open("a") as f:
            f.write(json.dumps({"ts": time.time(), "kind": kind, **fields}, default=str) + "\n")
    except OSError:
        pass


def read(kind: str | None = None, coin: str | None = None) -> list[dict]:
    out = []
    try:
        for line in PATH.read_text().splitlines():
            try:
                x = json.loads(line)
            except ValueError:
                continue
            if (kind is None or x.get("kind") == kind) and (coin is None or x.get("coin") == coin):
                out.append(x)
    except OSError:
        pass
    return out


def trials_tried(coin: str) -> int:
    """Rules scored for this coin so far, across every training run (at least one run's worth)."""
    from .learner import BANDS, EDGES, MINUTE_SETS
    runs = read("learner", coin)
    return max(len(EDGES) * len(MINUTE_SETS) * len(BANDS), sum(int(r.get("rules_tried") or 0) for r in runs))

"""Volatility-fix bot. Bunji's plain volatility math (the 60-second settlement average included) gives
P(Up) = Phi(z), z = log(expected settle / strike) / (sigma * sqrt(effective time left)). On recent settled windows
the index moved further than sigma said it would (about 10% more on most coins and 20% more on XRP, measured
Dec 7). This bot measures that ratio per coin on windows that have already settled, shrinks it toward 1 while the
sample is small, raises it further while a scheduled release is still ahead, and answers P(Up) = Phi(z / (scale x event)).

It answers every minute and runs its own paper book ("volfix"). Nothing else uses it until it earns a place.
Its answer row also keeps the uncorrected probability, so the scoreboard can show what the fix itself is worth.
"""
from __future__ import annotations

import json
import logging
import math
import sqlite3
import time
from pathlib import Path

from .features import eff_var, norm_cdf

log = logging.getLogger("volfix")
MINUTES = (2, 5, 8, 11)        # snapshots per window used for the measurement
MAX_WINDOWS = 300              # newest settled windows per coin
MIN_WINDOWS = 30               # below this the scale stays at 1
PRIOR = 60                     # shrink toward 1 as if 60 windows had said "sigma was right"
CLIP = (0.8, 1.6)
ZCAP = 6.0                     # one broken print can't swing the measurement
EVENT_CAP = 3.0
EVENT_AFTER = 300              # after a release has been out 5 minutes, sigma itself has seen the move
REFIT_EVERY = 1800
PATH = Path("data/volfix.json")


def measure(con, coin: str, now: float, max_windows: int = MAX_WINDOWS) -> dict:
    """Root-mean-square of z = log(settlement / spot) / (sigma * sqrt(effective time left)) at minutes 2, 5, 8
    and 11 of the newest settled windows. 1.0 means sigma was right; 1.2 means real moves were 20% bigger."""
    wins = con.execute("SELECT ticker, close_ts FROM results WHERE ticker LIKE ? AND close_ts < ? AND result IN ('yes', 'no') "
                       "ORDER BY close_ts DESC LIMIT ?", (f"KX{coin}15M-%", now - 60, max_windows)).fetchall()
    ss, n, used = 0.0, 0, 0
    for tk, close in wins:
        r = con.execute("SELECT avg60, value FROM index_live WHERE coin = ? AND ts <= ? AND ts >= ? ORDER BY ts DESC LIMIT 1",
                        (coin, close + 1, close - 5)).fetchone()
        settle = (r[0] or r[1]) if r else None
        if not settle or settle <= 0:
            continue
        got = 0
        for _m, ts, S, sig in con.execute(f"SELECT minute, ts, S, sig FROM snaps WHERE ticker = ? AND minute IN "
                                          f"({','.join('?' * len(MINUTES))})", (tk, *MINUTES)):
            if not S or not sig or S <= 0 or sig <= 0:
                continue
            v = eff_var(sig, close - ts)
            if v <= 0:
                continue
            z = max(min(math.log(settle / S) / math.sqrt(v), ZCAP), -ZCAP)
            ss += z * z
            n += 1
            got += 1
        used += got > 0
    rms = math.sqrt(ss / n) if n else None
    scale = 1.0
    if rms is not None and used >= MIN_WINDOWS:
        w = used / (used + PRIOR)
        scale = min(max(1 + (rms - 1) * w, CLIP[0]), CLIP[1])
    return {"windows": used, "points": n, "ratio": round(rms, 3) if rms else None, "scale": round(scale, 3)}


def fit(db_path: str, coins, now: float | None = None) -> dict:
    now = now or time.time()
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
    try:
        return {"generated": now, "coins": {c: measure(con, c, now) for c in coins}}
    finally:
        con.close()


def event_ratio(coin: str, path: str = "data/event_test.json") -> float:
    """How much bigger release windows move than usual for this coin (the news bot's history test)."""
    try:
        x = json.loads(Path(path).read_text())["coins"][coin]["volatility"]["typical_ratio"]
        return float(x)
    except (OSError, ValueError, KeyError, TypeError):
        return 2.0


class VolFix:
    def __init__(self, eng) -> None:
        self.eng = eng
        self.disk = eng.cfg.db_path != ":memory:"
        self.state = {"coins": {}}
        self._ratio: dict[str, tuple[float, float]] = {}
        if self.disk and PATH.exists():
            try:
                self.state = json.loads(PATH.read_text())
            except (OSError, ValueError):
                pass
        self.last_fit = float(self.state.get("generated") or 0.0)

    def scale(self, coin: str) -> float:
        return float((self.state.get("coins", {}).get(coin) or {}).get("scale") or 1.0)

    def event_mult(self, coin: str, w: dict, now: float) -> tuple[float, str]:
        ev = self.eng.news.near(w["open"], w["close"])
        if not ev or now > ev[0] + EVENT_AFTER:
            return 1.0, ""
        cached = self._ratio.get(coin)
        if not cached or now - cached[1] > 3600:
            cached = (event_ratio(coin) if self.disk else 2.0, now)
            self._ratio[coin] = cached
        return min(max(cached[0], 1.0), EVENT_CAP), ev[1]

    def answer(self, coin: str, w: dict, f: dict, now: float):
        """(corrected P(Up), plain P(Up), scale, event multiplier, event name) or None without features."""
        z, pb = f.get("z"), f.get("p_base")
        if z is None or pb is None:
            return None
        k = self.scale(coin)
        m, ev = self.event_mult(coin, w, now)
        return norm_cdf(z / (k * m)), pb, k, m, ev

    def due(self, now: float) -> bool:
        return self.disk and now - self.last_fit > REFIT_EVERY

    def refit(self, now: float | None = None) -> dict:
        """Runs in a worker thread (it reads the main database read-only)."""
        st = fit(self.eng.cfg.db_path, list(self.eng.coins), now)
        self.state, self.last_fit = st, st["generated"]
        try:
            PATH.write_text(json.dumps(st, indent=1))
        except OSError:
            pass
        log.info("volatility fix refit: %s", {c: x["scale"] for c, x in st["coins"].items()})
        return st

    def snapshot(self) -> dict:
        return {"generated": self.state.get("generated"), "coins": self.state.get("coins", {}),
                "settings": {"windows": MAX_WINDOWS, "min_windows": MIN_WINDOWS, "prior": PRIOR, "clip": CLIP}}

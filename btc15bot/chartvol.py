"""Chart-volatility bot (Dec 7 chart-reading research). It reads the chart for SIZE, not direction: how far the
index is likely to move before settlement, from the last hour of per-second prices. Inputs (all from completed
data, no look-ahead): 1-second realized volatility over 5 minutes, 10-second realized volatility over an hour,
Parkinson and Garman-Klass ranges of the last 15 and 60 one-minute bars, a jump share (bipower variation) and the
largest recent 1-minute move, a scheduled-release flag, hour-of-week seasonality and time left. Fitted on all
downloaded history (models/chartvol.json) as a multiplier on Bunji's volatility reading; it answers
P(Up) = Phi(z / multiplier) every minute.

Status: recording only, no paper book. On history it read volatility a little better than Bunji's reading
(log-loss t about 2 over 3,500 unseen windows) but not better than Kalshi's price, it only tied Bunji's reading on
the newest weeks, and no betting rule built on it beat costs. Its answer row keeps the plain-math probability too
(sig2), so the scoreboard shows what the chart reading adds.
"""
from __future__ import annotations

import json
import math
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

from .features import norm_cdf

ET = ZoneInfo("America/New_York")
PATH = Path("models/chartvol.json")
LN2 = math.log(2)


def features(px, sig: float, tau: float, event_ahead: bool, season: float) -> dict | None:
    """px: the last 3601 per-second index values ending now (px[-1] is now). Matches the history test bench."""
    if px is None or len(px) < 3601 or not sig or sig <= 0:
        return None
    lp = np.log(np.asarray(px[-3601:], float))
    if not np.isfinite(lp).all():
        return None
    r1 = np.diff(lp[-301:])
    rv1_5 = math.sqrt(float(np.mean(r1 * r1)))
    q10 = (lp[10:] - lp[:-10])[-3600:]
    rv10_60 = math.sqrt(float(np.mean(q10 * q10)) / 10)
    B = lp[:3600].reshape(60, 60)                    # 60 completed one-minute bars, oldest first
    h, l, o, c = B.max(1), B.min(1), B[:, 0], B[:, -1]
    pk = (h - l) ** 2 / (4 * LN2)
    gk = 0.5 * (h - l) ** 2 - (2 * LN2 - 1) * (c - o) ** 2
    br = np.diff(np.r_[lp[0], c])                    # close-to-close returns of the 60 bars
    rvb = float(np.mean(br * br))
    bv = float(np.mean(np.abs(br[1:]) * np.abs(br[:-1]))) * math.pi / 2
    lg = lambda x: math.log(max(x, 1e-12) / sig)
    return {"l_rv1_5": lg(rv1_5), "l_rv10_60": lg(rv10_60),
            "l_pk15": lg(math.sqrt(max(float(np.mean(pk[-15:])), 0) / 60)), "l_pk60": lg(math.sqrt(max(float(np.mean(pk)), 0) / 60)),
            "l_gk60": lg(math.sqrt(max(float(np.mean(gk)), 1e-30) / 60)),
            "jumpshare": max(min(1 - bv / max(rvb, 1e-30), 1.0), -1.0),
            "jump15": max(min(float(np.max(np.abs(br[-15:]))) / (sig * math.sqrt(60)), 10.0), 0.0),
            "ev_ahead": 1.0 if event_ahead else 0.0, "season": math.log(max(season, 1e-6)), "tf": tau / 900.0}


class ChartVol:
    def __init__(self, eng) -> None:
        self.eng = eng
        self.par = {}
        self.names = []
        if eng.cfg.db_path != ":memory:" and PATH.exists():
            try:
                d = json.loads(PATH.read_text())
                self.par, self.names = d.get("coins", {}), d.get("features", [])
            except (OSError, ValueError):
                pass

    def multiplier(self, coin: str, x: dict) -> float | None:
        p = self.par.get(coin)
        if not p or not self.names:
            return None
        v = p["beta"][0] + sum(b * float(x.get(n, 0.0)) for b, n in zip(p["beta"][1:], self.names))
        return math.exp(max(min(v, 5.0), -5.0) / 2)

    def answer(self, coin: str, w: dict, f: dict, now: float, px):
        """(P(Up), multiplier, plain P(Up), event name) or None."""
        p = self.par.get(coin)
        if not p or f is None or f.get("z") is None:
            return None
        dt = datetime.fromtimestamp(now, ET)
        season = p["season"][dt.weekday() * 24 + dt.hour]
        ev = self.eng.news.near(w["open"], w["close"])
        ahead = bool(ev and ev[0] > now - 60)
        x = features(px, f.get("sig"), f.get("tau", w["close"] - now), ahead, season)
        if x is None:
            return None
        m = self.multiplier(coin, x)
        if m is None:
            return None
        return norm_cdf(f["z"] / m), m, f.get("p_base"), (ev[1] if ev else "")

"""Online self-learning (built off the GitHub bot's idea of reweighting its signals by their results, fixed).

The GitHub bot reweighted its signals by win rate and P&L. That ignores the price paid (a signal that backs
favorites looks brilliant), and it never checked its new weights on results it had not learned from. This learner
starts from Kalshi's price and adds a weighted sum of each bot's disagreement with it:

    p = sigmoid( logit(Kalshi mid) + sum_i  w_i * (logit(p_i) - logit(Kalshi mid)) )

All weights start at 0, so with no evidence it is exactly Kalshi's price. After each window settles it takes one
gradient step on log-loss (the score that rewards being right and calibrated, not just right), averaged over that
window's minutes so that 13 correlated answers count as one lesson. A pull toward 0 (L2) keeps it from chasing noise,
the step size shrinks as evidence accumulates, and weights are clipped to [-1, 2]. It predicts with the average of its
recent weights (about the last 500 windows), not the latest ones, so one lucky window can't swing its bets. Every prediction is made before its
outcome is known, so its running score is honestly out of sample ("prequential").

History check (Dec 8, 35,230 coin-windows Aug-Dec, bots: Bunji's champion model, plain volatility math, chart-vol
math). Four versions were tried (step 0.5, 0.2, 0.1, then 0.2 with averaged weights, the one kept); each was judged on
Oct 12-31 first, where this one scored +0.65 per 1000 answers better than Kalshi (t 2.8). On data not used for any
choice: Nov 0.09 (t 0.7, no real skill) and Dec 7 -0.24 (t -0.3). Its weights settled near bunji 0.16, math 0.03,
chartvol 0.05: it keeps about a sixth of Bunji's disagreement with Kalshi and ignores the rest. Replayed as bets in Nov
(one look a minute, $10, fees): general rule 31 bets, +1.8c per contract (range -16 to +20); late rule (minutes 10-14,
2+ points, 10-90c) 193 bets, +6.1c (range -1.6 to +13.9). The plain 0.2 version had shown +10c (range +1.5 to +19) on
the late rule; averaging the weights cut it to +6c, so treat that as noise until live paper results say otherwise.
Dec 7: no bets at all. When no bot has measurable skill it falls back to Kalshi's price, which is the point.
"""
from __future__ import annotations

import json
import math
from pathlib import Path


def _logit(p: float) -> float:
    p = min(max(p, 1e-4), 1 - 1e-4)
    return math.log(p / (1 - p))


def _sig(x: float) -> float:
    return 1 / (1 + math.exp(-max(min(x, 30.0), -30.0)))


class OnlineLearner:
    def __init__(self, bots, lr: float = 0.2, l2: float = 0.002, clip=(-1.0, 2.0), half_life: float = 2000.0) -> None:
        self.bots = list(bots)
        self.w = {b: 0.0 for b in self.bots}
        self.wbar = {b: 0.0 for b in self.bots}     # the weights it predicts with: a running average of self.w
        self.avg_over = 500
        self.lr0, self.l2, self.clip, self.half_life = lr, l2, tuple(clip), half_life
        self.updates = 0
        self.learned: list = []          # tickers already learned (newest last), so a restart never learns twice
        self.score = {"n": 0, "windows": 0, "ll_market": 0.0, "ll_online": 0.0}   # prequential, per window

    def features(self, mid: float, probs: dict) -> dict:
        lm = _logit(mid)
        return {b: max(min(_logit(p) - lm, 4.0), -4.0) for b, p in probs.items() if b in self.w and p is not None}

    def predict(self, mid: float, probs: dict) -> float:
        x = self.features(mid, probs)
        return _sig(_logit(mid) + sum(self.wbar[b] * v for b, v in x.items()))

    def update(self, rows, ticker: str | None = None) -> bool:
        """rows: [(mid, probs, y)] for one settled window (its minutes). Scores the window with the weights it was
        predicted with, then takes one averaged gradient step. Returns False if this ticker was already learned."""
        if not rows or (ticker and ticker in self.learned):
            return False
        g = {b: 0.0 for b in self.bots}
        lm_sum = lo_sum = 0.0
        for mid, probs, y in rows:
            x = self.features(mid, probs)
            p = _sig(_logit(mid) + sum(self.w[b] * v for b, v in x.items()))          # for the gradient
            q = min(max(self.predict(mid, probs), 1e-4), 1 - 1e-4)                    # what it actually said
            m = min(max(mid, 1e-4), 1 - 1e-4)
            lm_sum += -(y * math.log(m) + (1 - y) * math.log(1 - m))
            lo_sum += -(y * math.log(q) + (1 - y) * math.log(1 - q))
            for b, v in x.items():
                g[b] += (p - y) * v
        self.score["n"] += len(rows)
        self.score["windows"] += 1
        self.score["ll_market"] += lm_sum
        self.score["ll_online"] += lo_sum
        lr = self.lr0 / (1 + self.updates / self.half_life)
        for b in self.bots:
            step = g[b] / len(rows) + self.l2 * self.w[b]
            self.w[b] = min(max(self.w[b] - lr * step, self.clip[0]), self.clip[1])
        self.updates += 1
        k = min(self.updates, self.avg_over)
        for b in self.bots:
            self.wbar[b] += (self.w[b] - self.wbar[b]) / k
        if ticker:
            self.learned.append(ticker)
            del self.learned[:-5000]
        return True

    def skill(self) -> float | None:
        """Prequential log-loss gain over Kalshi's mid, per 1000 answers (positive = better than Kalshi)."""
        s = self.score
        return round((s["ll_market"] - s["ll_online"]) / s["n"] * 1000, 2) if s["n"] else None

    def state(self) -> dict:
        return {"bots": self.bots, "w": self.w, "wbar": self.wbar, "updates": self.updates, "lr0": self.lr0, "l2": self.l2,
                "clip": list(self.clip), "half_life": self.half_life, "learned": self.learned, "score": self.score}

    @classmethod
    def from_state(cls, st: dict) -> "OnlineLearner":
        o = cls(st["bots"], st.get("lr0", 0.2), st.get("l2", 0.002), tuple(st.get("clip", (-1.0, 2.0))),
                st.get("half_life", 2000.0))
        o.w.update({b: float(v) for b, v in (st.get("w") or {}).items() if b in o.w})
        o.wbar.update({b: float(v) for b, v in (st.get("wbar") or st.get("w") or {}).items() if b in o.wbar})
        o.updates = int(st.get("updates", 0))
        o.learned = list(st.get("learned") or [])
        o.score.update(st.get("score") or {})
        return o

    def save(self, path) -> None:
        p = Path(path)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state()))
        tmp.replace(p)

    @classmethod
    def load(cls, path, bots) -> "OnlineLearner":
        try:
            st = json.loads(Path(path).read_text())
            if list(st.get("bots", [])) == list(bots):
                return cls.from_state(st)
        except (OSError, ValueError, KeyError):
            pass
        return cls(bots)

"""Turns features into a probability using the current champion model (models/current.json),
which the learner writes. Falls back to the plain math model if no file exists."""
from __future__ import annotations

import json
import math
from pathlib import Path

from .features import FEATURE_NAMES, apply_vol_model, eff_var, norm_cdf

MODEL_PATH = Path(__file__).resolve().parents[1] / "models" / "current.json"


def base_prob(f: dict, vol_mult: float = 1.0) -> float:
    v = eff_var(f["sig"] * vol_mult, f["tau"])
    A = f.get("A", f["S"])                       # expected settlement average (differs in the final minute)
    if v <= 0:
        return 1.0 if A >= f["K"] else 0.0
    return norm_cdf(math.log(A / f["K"]) / math.sqrt(v))


class Predictor:
    def __init__(self, path: Path = MODEL_PATH) -> None:
        self.path = path
        self.spec = {"kind": "base", "vol_mult": 1.0, "version": "built-in"}
        self.mtime = 0.0
        self.reload()

    def reload(self) -> None:
        try:
            m = self.path.stat().st_mtime
            if m != self.mtime:
                self.spec = json.loads(self.path.read_text())
                self.mtime = m
        except FileNotFoundError:
            pass

    @property
    def filters(self) -> list:
        return self.spec.get("filters", [])

    def prob(self, f: dict) -> float:
        s = self.spec
        if s.get("vol_model"):
            apply_vol_model(f, s["vol_model"])
        if s.get("kind") == "base_h":
            return 1 / (1 + math.exp(-max(min(f["lb_h"], 30), -30)))
        if s.get("kind") == "logistic":
            z = s["intercept"]
            for name, c, mu, sd in zip(s["features"], s["coef"], s["mu"], s["sd"]):
                z += c * (f.get(name, mu) - mu) / sd
            z = max(min(z, 30), -30)
            return 1 / (1 + math.exp(-z))
        return base_prob(f, s.get("vol_mult", 1.0))

    def blocked_by(self, f: dict, side: str, price: float) -> str | None:
        """Learned watch-outs: conditions that lost money in the past."""
        ctx = dict(f, side_is_favorite=1.0 if price >= 0.5 else 0.0, price=price)
        for flt in self.filters:
            v = ctx.get(flt["feature"])
            if v is None:
                continue
            op, x = flt["op"], flt["value"]
            if (op == "<" and v < x) or (op == ">" and v > x) or (op == "==" and v == x):
                return flt["why"]
        return None

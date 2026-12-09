"""Features for one moment inside a 15-minute window. Shared by the live bot and the history
research/learning code, so the model is trained on exactly what it sees live.

Inputs are per-second BRTI values (the index Kalshi settles on). `px` must hold the 901 seconds
[t-900, t]; the last value is "now".
"""
from __future__ import annotations

import math

import numpy as np

SETTLE_AVG = 60.0                                   # Kalshi settles on a 60-second BRTI average
VOL_FLOOR = 0.20 / math.sqrt(365 * 24 * 3600)       # per-second floor (20% annualised)
FEATURE_NAMES = ["lm", "lb", "gap", "mom30", "mom60", "mom180", "vol_ratio", "tau_frac",
                 "gap_x_tau", "spread", "dmkt", "hsin", "hcos", "weekend", "absz"]
# extra inputs for the bigger models: market-price curvature (favorite-longshot), volatility at
# several horizons, the leader coin's last moves, and the volatility-forecast probability
EXTRA_NAMES = ["lm_abs", "lm_sq", "lv_1", "lv_5", "lv_60", "x_mom10", "x_mom30", "lb_h", "gap_h"]
VOL_INPUTS = ["one", "lsig", "lv_1", "lv_5", "lv_60", "hsin", "hcos", "h2sin", "h2cos", "weekend"]


def norm_cdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def logit(p: float, eps: float = 0.005) -> float:
    p = min(max(p, eps), 1 - eps)
    return math.log(p / (1 - p))


def eff_var(sig: float, tau: float, avg: float = SETTLE_AVG) -> float:
    s2 = sig * sig
    if tau >= avg:
        return s2 * (tau - avg + avg / 3)
    return s2 * tau ** 3 / (3 * avg * avg) if tau > 0 else 0.0


def vols(px: np.ndarray) -> tuple[float, float]:
    lp = np.log(px)
    r10 = np.diff(lp[::10])
    sig = max(math.sqrt(float(np.nanvar(r10)) / 10), VOL_FLOOR)
    short = np.diff(lp[-181::10])
    sig_s = max(math.sqrt(float(np.nanvar(short)) / 10), VOL_FLOOR) if len(short) > 2 else sig
    return sig, sig_s


def expected_settle(S: float, tau: float, px: np.ndarray | None) -> float:
    """Expected 60-second settlement average. Inside the final minute part of it is already
    known: the seconds since close-59 are locked in, the rest are expected to stay near S."""
    if px is None or tau >= SETTLE_AVG or tau < 0:
        return S
    n_obs = int(round(SETTLE_AVG - tau))
    if n_obs <= 0:
        return S
    seen = float(np.mean(px[-n_obs:]))
    return (n_obs * seen + tau * S) / SETTLE_AVG


def p_base(S: float, K: float, tau: float, sig: float, px: np.ndarray | None = None) -> tuple[float, float]:
    v = eff_var(sig, tau)
    A = expected_settle(S, tau, px)
    if v <= 0:
        return (1.0 if A >= K else 0.0), (9.0 if A >= K else -9.0)
    z = math.log(A / K) / math.sqrt(v)
    return norm_cdf(z), z


def _rv(lp: np.ndarray, step: int) -> float | None:
    r = np.diff(lp[::step])
    r = r[np.isfinite(r)]
    return math.sqrt(float(np.mean(r * r)) / step) if len(r) >= 3 else None


def compute(px: np.ndarray, K: float, tau: float, t: float, bid: float, ask: float,
            mid_prev: float | None, hour_et: int, weekday: int,
            px_long: np.ndarray | None = None, lead: np.ndarray | None = None) -> dict:
    """px: the last 901 seconds of the coin's index. px_long (optional): the last 3601 seconds.
    lead (optional): the last 901 seconds of the leader coin's index (BTC, or ETH for BTC)."""
    S = float(px[-1])
    sig, sig_s = vols(px)
    pb, z = p_base(S, K, tau, sig, px)
    mid = (bid + ask) / 2

    def mom(k):
        return math.log(S / float(px[-1 - k])) / (sig * math.sqrt(k))

    lm, lb = logit(mid), logit(pb)
    tf = tau / 900.0
    lp = np.log(px)
    rv1 = _rv(lp[-61:], 1) or sig
    rv5 = _rv(lp[-301:], 10) or sig
    rv60 = _rv(np.log(px_long), 10) if px_long is not None and len(px_long) >= 600 else None
    x10 = x30 = 0.0
    if lead is not None and len(lead) >= 61:
        lsig, _ = vols(lead)
        x10 = math.log(float(lead[-1]) / float(lead[-11])) / (lsig * math.sqrt(10))
        x30 = math.log(float(lead[-1]) / float(lead[-31])) / (lsig * math.sqrt(30))
    h = hour_et + (datetime_minute(t) / 60.0)
    f = {
        "S": S, "K": K, "tau": tau, "sig": sig, "p_base": pb, "z": z, "mid": mid, "bid": bid, "ask": ask,
        "lm": lm, "lb": lb, "gap": lb - lm, "mom30": mom(30), "mom60": mom(60), "mom180": mom(180),
        "vol_ratio": sig_s / sig, "tau_frac": tf, "gap_x_tau": (lb - lm) * tf, "spread": ask - bid,
        "dmkt": (mid - mid_prev) if mid_prev is not None else 0.0,
        "hsin": math.sin(2 * math.pi * hour_et / 24), "hcos": math.cos(2 * math.pi * hour_et / 24),
        "weekend": 1.0 if weekday >= 5 else 0.0, "absz": abs(z),
        # extras
        "lm_abs": abs(lm), "lm_sq": lm * abs(lm),
        "lv_1": math.log(rv1 / sig), "lv_5": math.log(rv5 / sig), "lv_60": math.log(rv60 / sig) if rv60 else 0.0,
        "x_mom10": max(min(x10, 8.0), -8.0), "x_mom30": max(min(x30, 8.0), -8.0),
        "h2sin": math.sin(4 * math.pi * h / 24), "h2cos": math.cos(4 * math.pi * h / 24),
        "lsig": math.log(sig), "one": 1.0, "A": expected_settle(S, tau, px),
    }
    f["lb_h"], f["gap_h"], f["sig_h"] = lb, lb - lm, sig      # replaced by apply_vol_model when a model has one
    return f


def datetime_minute(t: float) -> int:
    return int(t // 60) % 60


def apply_vol_model(f: dict, vm: dict | None) -> dict:
    """Volatility forecast: sig_h = sig * exp(beta . inputs), learned from history. Adds the
    probability it implies (lb_h) and its gap to the market (gap_h)."""
    if not vm:
        return f
    x = sum(b * float(f.get(n, 0.0)) for n, b in zip(vm["inputs"], vm["beta"]))
    sig_h = f["sig"] * math.exp(max(min(x, 1.5), -1.5))
    v = eff_var(sig_h, f["tau"])
    if v > 0:
        zh = math.log(f["A"] / f["K"]) / math.sqrt(v)
        ph = norm_cdf(zh)
    else:
        ph = 1.0 if f["A"] >= f["K"] else 0.0
    f["sig_h"], f["lb_h"] = sig_h, logit(ph)
    f["gap_h"] = f["lb_h"] - f["lm"]
    return f


def vector(f: dict) -> list[float]:
    return [float(f[k]) for k in FEATURE_NAMES]

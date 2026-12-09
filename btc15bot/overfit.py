"""Overfitting checks for the auditor (Bailey, Borwein, Lopez de Prado and Zhu; Bailey and Lopez de Prado).

PBO: probability of backtest overfitting by combinatorially symmetric cross-validation. Windows are split into
S time blocks; for every way of choosing half of them as "in sample", the best rule there is ranked against all
rules on the other half. PBO is how often that winner lands in the bottom half out of sample.
DSR: deflated Sharpe ratio, the chance the chosen rule's per-bet Sharpe beats what the best of N tries on
noise would show, given how many rules have been tried and the shape of the returns."""
from __future__ import annotations

import itertools
import math
from statistics import NormalDist

import numpy as np

N01 = NormalDist()
EULER = 0.5772156649


def pbo(M: np.ndarray, S: int = 16) -> dict:
    """M: windows (in time order) x rules, profit per window (0 where a rule did not bet)."""
    T, R = M.shape
    if T < 2 * S or R < 4:
        return {"pbo": None, "reason": "too few windows"}
    blocks = np.array_split(np.arange(T), S)
    sums = np.array([M[b].sum(0) for b in blocks])                     # S x R
    sq = np.array([(M[b] ** 2).sum(0) for b in blocks])
    cnt = np.array([len(b) for b in blocks], float)
    combos = np.array(list(itertools.combinations(range(S), S // 2)))
    mask = np.zeros((len(combos), S))
    mask[np.arange(len(combos))[:, None], combos] = 1
    def sharpe(msk):
        n = msk @ cnt
        mu = (msk @ sums) / n[:, None]
        var = (msk @ sq) / n[:, None] - mu ** 2
        return mu / np.sqrt(np.maximum(var, 1e-12))
    is_sr, oos_sr = sharpe(mask), sharpe(1 - mask)
    best = is_sr.argmax(1)
    oos_best = oos_sr[np.arange(len(combos)), best]
    rank = (oos_sr < oos_best[:, None]).sum(1) + 0.5 * ((oos_sr == oos_best[:, None]).sum(1) - 1) + 1
    w = rank / (R + 1)
    lam = np.log(w / (1 - w))
    return {"pbo": round(float((lam <= 0).mean()), 3), "combinations": int(len(combos)), "rules": int(R), "blocks": S}


def dsr(returns: np.ndarray, trials: int, sr_spread: float) -> dict:
    """returns: per-bet returns of the chosen rule; trials: rules tried; sr_spread: std of Sharpe across tried rules."""
    r = np.asarray(returns, float)
    T = len(r)
    if T < 10 or r.std() == 0:
        return {"dsr": None, "reason": "too few bets"}
    sr = float(r.mean() / r.std(ddof=1))
    z = (r - r.mean()) / r.std()
    skew, kurt = float((z ** 3).mean()), float((z ** 4).mean())
    N = max(int(trials), 2)
    sr0 = sr_spread * ((1 - EULER) * N01.inv_cdf(1 - 1 / N) + EULER * N01.inv_cdf(1 - 1 / (N * math.e)))
    den = 1 - skew * sr + (kurt - 1) / 4 * sr * sr
    if den <= 0:
        return {"dsr": None, "reason": "unstable returns"}
    val = N01.cdf((sr - sr0) * math.sqrt(T - 1) / math.sqrt(den))
    return {"dsr": round(val, 3), "sharpe_per_bet": round(sr, 4), "benchmark": round(sr0, 4), "trials": N, "bets": T}

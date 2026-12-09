"""Fair-value model: the chance a 15-minute window settles UP.

Bitcoin's price over a few minutes is treated as a random walk whose size is the recent
volatility. The chance of finishing above the strike is then the normal-curve probability of
the gap (in log terms) divided by the expected size of the move in the time left.

If Kalshi settles on an average over the last A seconds, that average moves less than a single
price would, which is accounted for in `effective_variance`.
"""
from __future__ import annotations

import math

SECONDS_PER_YEAR = 365 * 24 * 3600


def norm_cdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


class VolEstimator:
    """Exponentially weighted volatility of 1-second log returns."""

    def __init__(self, halflife_s: float, floor_annual: float) -> None:
        self.alpha = 1 - 0.5 ** (1 / halflife_s)
        self.floor_var = (floor_annual ** 2) / SECONDS_PER_YEAR
        self.var: float | None = None
        self.last_price: float | None = None
        self.last_ts: float | None = None
        self.count = 0  # returns seen; trade only once warmed up

    def update(self, ts: float, price: float) -> None:
        if self.last_price is not None and ts > self.last_ts:
            self.count += 1
            dt = ts - self.last_ts
            r = math.log(price / self.last_price)
            per_sec = r * r / dt
            self.var = per_sec if self.var is None else (1 - self.alpha) * self.var + self.alpha * per_sec
        self.last_price, self.last_ts = price, ts

    @property
    def sigma(self) -> float:
        """Per-second volatility, never below the floor."""
        v = self.floor_var if self.var is None else max(self.var, self.floor_var)
        return math.sqrt(v)


def effective_variance(sigma: float, tau: float, avg_window: float) -> float:
    """Variance of log(settlement value / now) with `tau` seconds left."""
    s2 = sigma * sigma
    if avg_window <= 0:
        return s2 * tau
    if tau >= avg_window:
        return s2 * (tau - avg_window + avg_window / 3)
    # Already inside the averaging window: only the remaining part can still move.
    return s2 * tau ** 3 / (3 * avg_window ** 2)


def p_up(spot: float, strike: float, tau: float, sigma: float, avg_window: float = 0.0) -> float:
    if tau <= 0:
        return 1.0 if spot >= strike else 0.0
    var = effective_variance(sigma, tau, avg_window)
    if var <= 0:
        return 1.0 if spot >= strike else 0.0
    return norm_cdf(math.log(spot / strike) / math.sqrt(var))

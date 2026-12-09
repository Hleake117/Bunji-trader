"""Kalshi fees in integer cents.

Taker fee = round up to the cent of rate x contracts x P x (1 - P), P in dollars, rate 0.07 by default.
Maker fee uses 0.0175 on series that charge one (0 otherwise). Rates are per series and can change with
Kalshi's fee schedule, so callers pass the series' rate. Matches btc15bot.strategy.kalshi_fee exactly.
"""
from __future__ import annotations

from fractions import Fraction

TAKER_RATE = Fraction(7, 100)
MAKER_RATE = Fraction(175, 10000)


def fee_cents(contracts: int, price_c: int, rate: Fraction | float = TAKER_RATE) -> int:
    if contracts <= 0:
        return 0
    if not 1 <= price_c <= 99:
        raise ValueError(f"price must be 1-99 cents, got {price_c}")
    r = rate if isinstance(rate, Fraction) else Fraction(str(rate))
    exact = r * contracts * Fraction(price_c, 100) * Fraction(100 - price_c, 100) * 100   # in cents
    whole = exact.numerator // exact.denominator
    return whole + (1 if whole != exact else 0)

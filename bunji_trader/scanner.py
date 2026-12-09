"""Nami's wider scanner: every market in the scan, classified, with the reason in plain words.

Unusual volume is judged against the market's OWN pace, not against other strikes: in a ladder the strike nearest
the money always trades most, which is structure, not news.

Classes (section 2, Nami): unsuitable / normal / unusual / potential opportunity / anomaly. An unusual move is not
an opportunity by itself: a "potential opportunity" only means the market is worth a research look (it moved or
traded unusually AND it is tradable: two-sided, tight enough, enough volume, enough time left). None of these
series has a strategy yet, so a lead goes to research, never straight to a trade.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field


@dataclass
class ScanCriteria:
    max_spread_c: int = 6
    min_volume_24h: float = 100.0
    min_hours_to_close: float = 1.0
    move_c: float = 8.0                  # price change since the previous scan that counts as unusual
    volume_mult: float = 4.0             # contracts traded since the last scan vs this market's own 24h pace
    min_burst: float = 200.0             # ...and at least this many contracts
    stale_scan_s: float = 3600.0         # a previous scan older than this is not compared


@dataclass
class Lead:
    ticker: str
    series: str
    cls: str
    reasons: list = field(default_factory=list)
    mid_c: float | None = None
    spread_c: float | None = None
    move_c: float | None = None
    volume_24h: float | None = None
    hours_to_close: float | None = None


def classify(rows: list[dict], now: float, crit: ScanCriteria | None = None) -> list[Lead]:
    """rows: market_scan rows (several scans). Classifies each market's latest row against its previous one."""
    crit = crit or ScanCriteria()
    by_tk: dict = defaultdict(list)
    for r in rows:
        by_tk[r["ticker"]].append(r)
    latest = {tk: sorted(rs, key=lambda r: r["ts"]) for tk, rs in by_tk.items()}
    out = []
    for tk, rs in latest.items():
        r, prev = rs[-1], (rs[-2] if len(rs) > 1 and rs[-1]["ts"] - rs[-2]["ts"] <= crit.stale_scan_s else None)
        bid, ask = r.get("yes_bid"), r.get("yes_ask")
        lead = Lead(tk, r["series"], "normal", volume_24h=r.get("volume_24h"),
                    hours_to_close=(r["close_ts"] - now) / 3600 if r.get("close_ts") else None)
        bad = []
        for name, v in (("bid", bid), ("ask", ask), ("last", r.get("last_price"))):
            if v is not None and not 0 <= v <= 1:
                bad.append(f"{name} {v} is outside 0-1")
        if bid is not None and ask is not None and bid > ask:
            bad.append(f"bid {bid:.2f} is above ask {ask:.2f}")
        if bad:
            lead.cls, lead.reasons = "anomaly", bad
            out.append(lead)
            continue
        if bid and ask:
            lead.mid_c, lead.spread_c = round((bid + ask) * 50, 1), round((ask - bid) * 100, 1)
        unsuitable = []
        if not (bid and ask):
            unsuitable.append("not quoted on both sides")
        elif lead.spread_c > crit.max_spread_c:
            unsuitable.append(f"spread {lead.spread_c:.0f}c")
        if (r.get("volume_24h") or 0) < crit.min_volume_24h:
            unsuitable.append(f"24h volume {r.get('volume_24h') or 0:.0f}")
        if lead.hours_to_close is not None and lead.hours_to_close < crit.min_hours_to_close:
            unsuitable.append(f"{lead.hours_to_close * 60:.0f} min to close")
        unusual = []
        if prev and prev.get("yes_bid") and prev.get("yes_ask") and lead.mid_c is not None:
            lead.move_c = round(lead.mid_c - (prev["yes_bid"] + prev["yes_ask"]) * 50, 1)
            if abs(lead.move_c) >= crit.move_c:
                unusual.append(f"moved {lead.move_c:+.0f}c since the last scan")
        if prev and r.get("volume") is not None and prev.get("volume") is not None and r.get("volume_24h"):
            burst = r["volume"] - prev["volume"]                     # traded since the previous scan
            pace = r["volume_24h"] * (r["ts"] - prev["ts"]) / 86400  # what its own last-24h pace predicts
            if burst >= crit.min_burst and pace > 0 and burst >= crit.volume_mult * pace:
                unusual.append(f"{burst:.0f} contracts traded since the last scan, {burst / pace:.1f}x its own 24h pace")
        if unusual and not unsuitable:
            lead.cls, lead.reasons = "potential opportunity", unusual + ["worth a research look; no strategy covers this series yet"]
        elif unusual:
            lead.cls, lead.reasons = "unusual", unusual + [f"but unsuitable: {', '.join(unsuitable)}"]
        elif unsuitable:
            lead.cls, lead.reasons = "unsuitable", unsuitable
        out.append(lead)
    return out

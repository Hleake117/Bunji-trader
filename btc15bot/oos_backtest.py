"""Out-of-sample backtest: train on 2011-2020, test once on 2021-2026, with no look-ahead.

Kalshi's 15-minute crypto markets only exist from late 2025, so this test cannot use Kalshi prices. It asks the
question those markets settle on, using the coins' own 1-minute prices from Bitstamp (data/longhist.sqlite):

    For a 15-minute window opening at minute o, the strike is the price over the minute before o and the
    result is YES when the price over the window's last minute is at or above it (Kalshi: tie = YES).
    At decision minute m (0, 2, 5, 8, 11, 13 minutes into the window), using only minutes that have already
    closed, what is P(YES)?

"Price over a minute" is the minute's typical price (high + low + close) / 3, a stand-in for the 60-second
average CF Benchmarks settles on. Two forecasters are compared:
  baseline  P = Phi(a * z), z = ln(S/K) / (sigma * sqrt(minutes left)), sigma from trailing realized volatility,
            one scale a fitted on training data (a = 1 is the textbook random walk)
  model     logistic regression on z, momentum, volatility regime, liquidity and time of day
Skill is log loss and Brier score against the baseline and against a coin flip. This measures whether there
is predictive skill in the underlying, not whether Kalshi's prices can be beaten: that needs Kalshi's own
prices, which only exist in the engine's recorded history (see kalshi_check()).

No look-ahead, by construction and by test:
  1. Every feature at decision minute m reads only minutes <= o + m - 1 (prefix sums indexed at t, never t+1).
     check_no_lookahead() scrambles every minute after t on the real data and requires identical features.
  2. Labels read only minutes after t (the strike minute and the settlement minute).
  3. Split: training windows settle before 2020-12-31 00:00 UTC (a 1-day embargo); test windows open on or after
     2021-01-01. Asserted on the data, not assumed.
  4. Everything fitted (feature scaling, the baseline scale, coefficients, the choice of features and penalty)
     is fitted on 2011-2020 only. The choice is made by walk-forward validation inside the training years
     (fit 2011-2017, validate 2018-2020); the chosen model is then refit on all of 2011-2020.
  5. The frozen model (config + coefficients) is hashed and written to the experiment record BEFORE the test
     years are read. The test is run once; its result is appended to the same record.

    python -m btc15bot.oos_backtest          -> data/oos_report.json, data/experiments/oos_<hash>.json
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

DB = Path("data/longhist.sqlite")
REPORT = Path("data/oos_report.json")
EXPERIMENTS = Path("data/experiments")

TRAIN_START = int(datetime(2011, 1, 1, tzinfo=timezone.utc).timestamp())
SPLIT = int(datetime(2021, 1, 1, tzinfo=timezone.utc).timestamp())
VAL_SPLIT = int(datetime(2018, 1, 1, tzinfo=timezone.utc).timestamp())
EMBARGO_S = 86400
DECISION_MINUTES = (0, 2, 5, 8, 11, 13)
WINDOW = 15
PAIRS = ("btcusd", "ethusd", "xrpusd", "solusd", "dogeusd")

# Data-quality floor for a window to count (thin early years have long gaps with no trades)
MIN_TRADED_IN_WINDOW = 10        # of the 15 window minutes
MIN_TRADED_LAST_HOUR = 40        # of the 60 minutes before the decision
SIGMA_FLOOR = 1e-5               # per-minute log-return volatility floor (0.001%)

FEATURE_SETS = {
    "z": ["z"],
    "z+mom": ["z", "z_x_late", "mom1", "mom5", "mom15", "mom60"],
    "z+mom+regime": ["z", "z_x_late", "mom1", "mom5", "mom15", "mom60", "volratio", "vlm", "liq"],
    "all": ["z", "z_x_late", "mom1", "mom5", "mom15", "mom60", "volratio", "vlm", "liq", "range", "hsin", "hcos", "weekend"],
}
PENALTIES = (1e-3, 1e-1, 10.0)
FIT_CAP = 2_500_000


# ---------------------------------------------------------------- data
@dataclass
class Series:
    pair: str
    t0: int                 # epoch second of minute index 0
    traded: np.ndarray      # bool, a trade happened in the minute
    typ: np.ndarray         # typical price of the minute (forward-filled when no trade)
    logc: np.ndarray        # log close, forward-filled
    vol: np.ndarray         # volume (0 when no trade)

    @property
    def n(self) -> int:
        return len(self.logc)


def load_series(con: sqlite3.Connection, pair: str, until: int | None = None) -> Series | None:
    """One continuous minute series for a pair from its first stored day (only days < until when given)."""
    q, args = "SELECT day, blob FROM days WHERE pair = ?", [pair]
    if until is not None:
        q += " AND day < ?"
        args.append(until)
    rows = con.execute(q + " ORDER BY day", args).fetchall()
    if not rows:
        return None
    d0, d1 = rows[0][0], rows[-1][0]
    n = (d1 - d0) // 60 + 1440
    hlcv = np.full((n, 4), np.nan, dtype=np.float64)
    for day, blob in rows:
        i = (day - d0) // 60
        hlcv[i:i + 1440] = np.frombuffer(zlib.decompress(blob), dtype=np.float32).reshape(1440, 4)
    return series_from_hlcv(pair, d0, hlcv)


def _ffill(x: np.ndarray) -> np.ndarray:
    ok = np.isfinite(x)
    idx = np.where(ok, np.arange(len(x)), 0)
    np.maximum.accumulate(idx, out=idx)
    out = x[idx]
    if not ok.any():
        out[:] = np.nan
    return out


def series_from_hlcv(pair: str, t0: int, hlcv: np.ndarray) -> Series:
    traded = np.isfinite(hlcv[:, 2]) & (np.nan_to_num(hlcv[:, 3]) > 0)
    close = np.where(traded, hlcv[:, 2], np.nan)
    typ_raw = np.where(traded, (hlcv[:, 0] + hlcv[:, 1] + hlcv[:, 2]) / 3.0, np.nan)
    closef = _ffill(close)                         # forward fill only: a minute's value never comes from later
    typ = np.where(traded, typ_raw, closef)
    return Series(pair, t0, traded, typ, np.log(closef), np.where(traded, hlcv[:, 3], 0.0))


# ---------------------------------------------------------------- features (past only)
class Prefix:
    """Prefix sums so that a trailing statistic ending at minute t reads only minutes <= t."""

    def __init__(self, s: Series) -> None:
        r = np.diff(s.logc, prepend=np.nan)          # r[t] = logc[t] - logc[t-1]: known once minute t closes
        r = np.nan_to_num(r)
        self.r2 = np.concatenate([[0.0], np.cumsum(r * r)])
        self.tr = np.concatenate([[0], np.cumsum(s.traded.astype(np.int64))])
        self.v = np.concatenate([[0.0], np.cumsum(s.vol)])

    @staticmethod
    def _sum(c: np.ndarray, t: np.ndarray, k: int) -> np.ndarray:
        """Sum over minutes t-k+1 .. t (inclusive), from prefix array c (c[i] = sum of minutes < i)."""
        return c[t + 1] - c[np.maximum(t + 1 - k, 0)]

    def rv(self, t: np.ndarray, k: int) -> np.ndarray:
        return np.sqrt(self._sum(self.r2, t, k) / k)

    def traded(self, t: np.ndarray, k: int) -> np.ndarray:
        return self._sum(self.tr, t, k)

    def volume(self, t: np.ndarray, k: int) -> np.ndarray:
        return self._sum(self.v, t, k)


def norm_cdf(x: np.ndarray) -> np.ndarray:
    """Standard normal CDF (Abramowitz & Stegun 7.1.26 erf, |error| < 1.5e-7); no scipy needed."""
    z = np.abs(x) / np.sqrt(2.0)
    t = 1.0 / (1.0 + 0.3275911 * z)
    y = 1.0 - (((((1.061405429 * t - 1.453152027) * t) + 1.421413741) * t - 0.284496736) * t + 0.254829592) * t * np.exp(-z * z)
    return 0.5 * (1.0 + np.sign(x) * y)


def features(s: Series, pre: Prefix, opens: np.ndarray, m: int) -> dict[str, np.ndarray]:
    """Features for windows opening at minute indices `opens`, decided m minutes in.
    t = opens + m - 1 is the last closed minute; nothing after t is read."""
    t = opens + m - 1
    k = opens - 1                                    # strike minute (closed before the window opens)
    left = WINDOW - m - 0.5                          # minutes from t's close to the middle of the settlement minute
    logS, logK = s.logc[t], np.log(s.typ[k])
    sig60, sig24h, sig15 = pre.rv(t, 60), pre.rv(t, 1440), pre.rv(t, 15)
    sig = np.maximum(0.5 * sig60 + 0.5 * sig24h, SIGMA_FLOOR)
    x = logS - logK
    z = x / (sig * np.sqrt(left))

    def mom(n):
        return (s.logc[t] - s.logc[np.maximum(t - n, 0)]) / (sig * np.sqrt(n))

    vlm24 = pre.volume(t, 1440) / 1440.0
    vlm15 = pre.volume(t, 15) / 15.0
    hour = ((s.t0 + (opens + m) * 60) % 86400) / 3600.0
    dow = ((s.t0 + opens * 60) // 86400 + 3) % 7       # 1970-01-01 was a Thursday: 0 = Monday
    return {
        "z": z,
        "z_x_late": z * (m / WINDOW),
        "mom1": mom(1), "mom5": mom(5), "mom15": mom(15), "mom60": mom(60),
        "volratio": np.log(np.maximum(sig60, SIGMA_FLOOR) / np.maximum(sig24h, SIGMA_FLOOR)),
        "vlm": np.log1p(vlm15) - np.log1p(vlm24),
        "liq": pre.traded(t, 60) / 60.0,
        "range": np.log(np.maximum(sig15, SIGMA_FLOOR) / sig),
        "hsin": np.sin(2 * np.pi * hour / 24), "hcos": np.cos(2 * np.pi * hour / 24),
        "weekend": (dow >= 5).astype(float),
        "_sigma": sig, "_left": np.full(len(opens), left),
    }


def labels(s: Series, opens: np.ndarray) -> np.ndarray:
    """YES when the settlement minute's price is at or above the strike minute's (tie = YES)."""
    return (s.typ[opens + WINDOW - 1] >= s.typ[opens - 1]).astype(float)


def window_opens(s: Series, lo_ts: int, hi_ts: int) -> np.ndarray:
    """Window openings (on the quarter-hour) with open time in [lo_ts, hi_ts) that pass the data-quality floor.
    The floor uses the window's own minutes (needed for a fair label) and the hour before it."""
    first = max(1440 + 1, int(np.ceil((lo_ts - s.t0) / 60)))
    last = min(s.n - WINDOW, (hi_ts - s.t0) // 60)
    if last <= first:
        return np.empty(0, dtype=np.int64)
    o = np.arange(first, last, dtype=np.int64)
    o = o[((s.t0 // 60 + o) % WINDOW) == 0]
    pre = Prefix(s)
    ok = (s.traded[o - 1] & s.traded[o + WINDOW - 1]
          & (pre.traded(o + WINDOW - 1, WINDOW) >= MIN_TRADED_IN_WINDOW)
          & (pre.traded(o - 1, 60) >= MIN_TRADED_LAST_HOUR)
          & np.isfinite(s.logc[o - 1441]))
    return o[ok]


def build_rows(s: Series, opens: np.ndarray) -> dict[str, np.ndarray]:
    pre = Prefix(s)
    parts = []
    y = labels(s, opens)
    for m in DECISION_MINUTES:
        f = features(s, pre, opens, m)
        f["y"], f["m"] = y, np.full(len(opens), m, dtype=float)
        f["open_ts"] = (s.t0 + opens * 60).astype(float)
        parts.append(f)
    return {k: np.concatenate([p[k] for p in parts]) for k in parts[0]}


def _slice(s: Series, a: int, b: int) -> Series:
    return Series(s.pair, s.t0 + a * 60, s.traded[a:b].copy(), s.typ[a:b].copy(), s.logc[a:b].copy(), s.vol[a:b].copy())


def check_no_lookahead(s: Series, n_checks: int = 60, seed: int = 7) -> dict:
    """Two tests on the real data, at random decision points (window o, minute m, last closed minute t):
      truncate - the series is cut right after t, so later minutes do not exist; features must not change
      scramble - every minute after t is replaced with random prices, volumes and gaps; features must not change
    Run on a local slice (2 days before t, 1 hour after) so the check is cheap; the code path is the same."""
    rng = np.random.default_rng(seed)
    opens = window_opens(s, s.t0, s.t0 + s.n * 60)
    if len(opens) == 0:
        return {"checked": 0, "passed": True}
    picks = rng.choice(opens, size=min(n_checks, len(opens)), replace=False)
    worst, checked = 0.0, 0
    for o in picks:
        a = max(int(o) - 3000, 0)
        b = min(int(o) + 60, s.n)
        loc = _slice(s, a, b)
        oo = np.array([int(o) - a])
        for m in DECISION_MINUTES:
            t = int(oo[0]) + m - 1
            base = features(loc, Prefix(loc), oo, m)
            cut = _slice(loc, 0, t + 1)
            junk = _slice(loc, 0, loc.n)
            n_after = loc.n - (t + 1)
            junk.logc[t + 1:] = loc.logc[t] + rng.normal(0, 0.05, n_after).cumsum()
            junk.typ[t + 1:] = np.exp(junk.logc[t + 1:])
            junk.vol[t + 1:] = rng.exponential(100, n_after)
            junk.traded[t + 1:] = rng.random(n_after) < 0.5
            for other in (features(cut, Prefix(cut), oo, m), features(junk, Prefix(junk), oo, m)):
                for key in base:
                    d = np.abs(base[key] - other[key])
                    worst = max(worst, float(np.nanmax(d)) if np.isfinite(d).any() else 0.0)
            checked += 1
    return {"checked": checked, "max_feature_change": worst, "passed": worst == 0.0}


# ---------------------------------------------------------------- models
def _logloss(p: np.ndarray, y: np.ndarray) -> float:
    p = np.clip(p, 1e-6, 1 - 1e-6)
    return float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p)))


def _brier(p: np.ndarray, y: np.ndarray) -> float:
    return float(np.mean((p - y) ** 2))


@dataclass
class Logit:
    cols: list[str]
    mu: np.ndarray
    sd: np.ndarray
    w: np.ndarray
    l2: float

    def predict(self, rows: dict[str, np.ndarray]) -> np.ndarray:
        X = np.column_stack([rows[c] for c in self.cols])
        X = np.clip((X - self.mu) / self.sd, -10, 10)
        X = np.column_stack([np.ones(len(X)), X])
        return 1.0 / (1.0 + np.exp(-(X @ self.w)))

    def to_json(self) -> dict:
        return {"cols": self.cols, "mu": self.mu.tolist(), "sd": self.sd.tolist(), "w": self.w.tolist(), "l2": self.l2}


def fit_logit(rows: dict[str, np.ndarray], cols: list[str], l2: float, iters: int = 30) -> Logit:
    """L2-penalized logistic regression by Newton steps; scaling fitted on these rows only. Above FIT_CAP rows
    a fixed-seed random subsample is used (memory; a dozen coefficients need far fewer rows)."""
    if len(rows["y"]) > FIT_CAP:
        keep = np.sort(np.random.default_rng(0).choice(len(rows["y"]), FIT_CAP, replace=False))
        rows = {c: rows[c][keep] for c in [*cols, "y"]}
    X = np.column_stack([rows[c] for c in cols])
    mu, sd = X.mean(0), X.std(0)
    sd[sd < 1e-12] = 1.0
    X = np.clip((X - mu) / sd, -10, 10)
    X = np.column_stack([np.ones(len(X)), X])
    y = rows["y"]
    w = np.zeros(X.shape[1])
    pen = np.full(X.shape[1], l2 * len(y) / 1e6)
    pen[0] = 0.0
    for _ in range(iters):
        p = 1.0 / (1.0 + np.exp(-(X @ w)))
        g = X.T @ (p - y) + pen * w
        H = (X * (p * (1 - p))[:, None]).T @ X + np.diag(pen + 1e-9)
        step = np.linalg.solve(H, g)
        w -= step
        if np.max(np.abs(step)) < 1e-8:
            break
    return Logit(cols, mu, sd, w, l2)


def fit_baseline_scale(rows: dict[str, np.ndarray]) -> float:
    """The one baseline parameter: a in Phi(a z), by golden-section search on log loss (training rows only)."""
    z, y = rows["z"], rows["y"]
    lo, hi = 0.2, 2.0
    g = (np.sqrt(5) - 1) / 2
    f = lambda a: _logloss(norm_cdf(a * z), y)   # noqa: E731
    c, d = hi - g * (hi - lo), lo + g * (hi - lo)
    for _ in range(40):
        if f(c) < f(d):
            hi = d
        else:
            lo = c
        c, d = hi - g * (hi - lo), lo + g * (hi - lo)
    return float((lo + hi) / 2)


def _take(rows: dict[str, np.ndarray], mask: np.ndarray) -> dict[str, np.ndarray]:
    return {k: v[mask] for k, v in rows.items()}


def _cat(parts: list[dict[str, np.ndarray]]) -> dict[str, np.ndarray]:
    parts = [p for p in parts if p and len(p["y"])]
    return {k: np.concatenate([p[k] for p in parts]) for k in parts[0]} if parts else {}


def metrics(p: np.ndarray, y: np.ndarray, p_base: np.ndarray) -> dict:
    n = len(y)
    if n == 0:
        return {"n": 0}
    ll, llb, ll0 = _logloss(p, y), _logloss(p_base, y), _logloss(np.full(n, 0.5), y)
    return {"n": int(n), "yes_rate": round(float(y.mean()), 4),
            "logloss": round(ll, 5), "logloss_baseline": round(llb, 5), "logloss_coinflip": round(ll0, 5),
            "brier": round(_brier(p, y), 5), "brier_baseline": round(_brier(p_base, y), 5),
            "skill_vs_baseline_pct": round(100 * (1 - ll / llb), 3),
            "skill_vs_coinflip_pct": round(100 * (1 - ll / ll0), 3)}


def calibration(p: np.ndarray, y: np.ndarray, bins: int = 10) -> list[dict]:
    edges = np.linspace(0, 1, bins + 1)
    out = []
    for i in range(bins):
        mk = (p >= edges[i]) & (p < edges[i + 1] if i < bins - 1 else p <= 1)
        if mk.sum():
            out.append({"bin": f"{edges[i]:.1f}-{edges[i+1]:.1f}", "n": int(mk.sum()),
                        "predicted": round(float(p[mk].mean()), 4), "actual": round(float(y[mk].mean()), 4)})
    return out


def _hash(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()[:16]


def _years(ts: np.ndarray) -> np.ndarray:
    return np.array([datetime.fromtimestamp(t, timezone.utc).year for t in ts.astype(np.int64)]) if len(ts) else ts


def _per_year(p, y, pb, ts) -> dict:
    out = {}
    yrs = _years(ts)
    for yr in sorted(set(yrs.tolist())):
        mk = yrs == yr
        out[str(yr)] = metrics(p[mk], y[mk], pb[mk])
    return out


# ---------------------------------------------------------------- the experiment
def train_rows(con, pairs=PAIRS) -> tuple[dict, dict]:
    """Rows for 2011-2020 only. Each pair's series is cut at the split before anything is computed, so no
    statistic can even see 2021."""
    rows, info = [], {}
    cut = SPLIT - EMBARGO_S
    for pair in pairs:
        s = load_series(con, pair, until=cut // 86400 * 86400)
        if s is None:
            info[pair] = {"train_windows": 0}
            continue
        opens = window_opens(s, TRAIN_START, cut - WINDOW * 60)
        r = build_rows(s, opens)
        r["pair"] = np.full(len(r["y"]), PAIRS.index(pair), dtype=float)
        assert len(r["y"]) == 0 or r["open_ts"].max() + WINDOW * 60 <= cut, "training window settles after the embargo"
        rows.append(r)
        info[pair] = {"train_windows": int(len(opens)), "first": int(s.t0), "lookahead_check": check_no_lookahead(s)}
    return _cat(rows), info


def select_and_fit(train: dict) -> tuple[dict, dict]:
    """Walk-forward choice inside 2011-2020, then refit on all of it. Returns (frozen model, selection log)."""
    fit_part = _take(train, train["open_ts"] < VAL_SPLIT)
    val_part = _take(train, train["open_ts"] >= VAL_SPLIT)
    a_fit = fit_baseline_scale(fit_part)
    p_base_val = norm_cdf(a_fit * val_part["z"])
    log = []
    best = None
    for name, cols in FEATURE_SETS.items():
        for l2 in PENALTIES:
            mdl = fit_logit(fit_part, cols, l2)
            ll = _logloss(mdl.predict(val_part), val_part["y"])
            log.append({"features": name, "l2": l2, "val_logloss": round(ll, 6)})
            if best is None or ll < best[0] - 1e-7:
                best = (ll, name, l2)
    log.append({"baseline_val_logloss": round(_logloss(p_base_val, val_part["y"]), 6), "baseline_scale_on_fit": a_fit})
    _, name, l2 = best
    a = fit_baseline_scale(train)
    mdl = fit_logit(train, FEATURE_SETS[name], l2)
    frozen = {"features": name, "l2": l2, "baseline_scale": a, "model": mdl.to_json(),
              "decision_minutes": list(DECISION_MINUTES), "split": SPLIT, "embargo_s": EMBARGO_S,
              "quality_floor": {"window": MIN_TRADED_IN_WINDOW, "hour": MIN_TRADED_LAST_HOUR}}
    return frozen, {"fit_rows": int(len(fit_part["y"])), "val_rows": int(len(val_part["y"])), "grid": log,
                    "chosen": {"features": name, "l2": l2}}


def test_rows(con, pairs=PAIRS) -> tuple[dict, dict]:
    rows, info = [], {}
    for pair in pairs:
        s = load_series(con, pair)
        if s is None:
            continue
        opens = window_opens(s, SPLIT, s.t0 + s.n * 60)
        r = build_rows(s, opens)
        r["pair"] = np.full(len(r["y"]), PAIRS.index(pair), dtype=float)
        assert len(r["y"]) == 0 or r["open_ts"].min() >= SPLIT, "test window opens before the split"
        rows.append(r)
        info[pair] = {"test_windows": int(len(opens))}
    return _cat(rows), info


# ---------------------------------------------------------------- against Kalshi's own prices
KALSHI_EXTRACT = Path("data/kalshi_quotes.sqlite")
KALSHI_MINUTES = (2, 5, 8, 11, 13)          # a Kalshi candle closing at open + m minutes is quoted at decision time
COIN_PAIR = {"BTC": "btcusd", "ETH": "ethusd", "XRP": "xrpusd", "SOL": "solusd", "DOGE": "dogeusd"}
BET_MARGIN = 0.03                           # dollars of expected value per contract, after fee and slippage
SLIPPAGE = 0.01                             # one cent worse than the quoted price on every fill


def _fee(price: float) -> float:
    from bunji_trader.fees import fee_cents
    c = int(round(price * 100))
    return fee_cents(1, c) / 100 if 1 <= c <= 99 else 1.0


def extract_kalshi(out: Path = KALSHI_EXTRACT, root: Path = Path("data")) -> dict:
    """Copy just what the check needs from the engine's Kalshi histories (data/history*.sqlite): every
    15-minute market and its quotes at the decision minutes. Stdlib only, read-only on the sources."""
    out.parent.mkdir(parents=True, exist_ok=True)
    for f in (out, Path(f"{out}-journal"), Path(f"{out}-wal"), Path(f"{out}-shm")):
        if f.exists():
            f.unlink()
    oc = sqlite3.connect(out)
    oc.executescript("CREATE TABLE markets (coin TEXT, ticker TEXT PRIMARY KEY, open_ts INTEGER, close_ts INTEGER,"
                     " strike REAL, result TEXT);"
                     "CREATE TABLE quotes (ticker TEXT, ts INTEGER, bid REAL, ask REAL, volume REAL, PRIMARY KEY (ticker, ts));")
    counts = {}
    for coin in COIN_PAIR:
        src = root / ("history.sqlite" if coin == "BTC" else f"history_{coin}.sqlite")
        if not src.exists():
            continue
        ic = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30)
        mk = ic.execute("SELECT ticker, open_ts, close_ts, strike, result FROM markets WHERE result IN ('yes','no')"
                        " AND close_ts - open_ts = 900").fetchall()
        oc.executemany("INSERT OR REPLACE INTO markets VALUES (?,?,?,?,?,?)", [(coin, *r) for r in mk])
        want = ",".join(str(60 * m) for m in KALSHI_MINUTES)
        q = ic.execute(f"SELECT c.ticker, c.ts, c.bid_close, c.ask_close, c.volume FROM candles c JOIN markets m"
                       f" ON m.ticker = c.ticker WHERE c.ts - m.open_ts IN ({want})").fetchall()
        oc.executemany("INSERT OR REPLACE INTO quotes VALUES (?,?,?,?,?)", q)
        ic.close()
        counts[coin] = {"markets": len(mk), "quotes": len(q)}
    oc.commit()
    oc.close()
    return counts


def kalshi_check(con_long: sqlite3.Connection, frozen: dict, kalshi_db: Path = KALSHI_EXTRACT) -> dict:
    """The frozen model against Kalshi's real prices and real settlements (Aug-Dec 2026, inside the test years).
      forecasts - log loss of model, baseline and Kalshi's mid price on the same moments (spread <= 5c)
      bets      - one contract per market at the first decision minute where model value beats the ask
                  (or the bid, for NO) by BET_MARGIN after the taker fee and SLIPPAGE; settled on Kalshi's result
    """
    if not kalshi_db.exists():
        return {"skipped": f"{kalshi_db} not found"}
    kc = sqlite3.connect(f"file:{kalshi_db}?mode=ro", uri=True)
    mdl = Logit(frozen["model"]["cols"], np.array(frozen["model"]["mu"]), np.array(frozen["model"]["sd"]),
                np.array(frozen["model"]["w"]), frozen["model"]["l2"])
    out: dict = {"by_coin": {}}
    all_f, all_b = [], []
    for coin, pair in COIN_PAIR.items():
        mk = kc.execute("SELECT ticker, open_ts, result FROM markets WHERE coin = ? ORDER BY open_ts", (coin,)).fetchall()
        if not mk:
            continue
        s = load_series(con_long, pair)
        if s is None:
            continue
        quotes = {(t, ts): (b, a) for t, ts, b, a in kc.execute(
            "SELECT q.ticker, q.ts, q.bid, q.ask FROM quotes q JOIN markets m ON m.ticker = q.ticker WHERE m.coin = ?", (coin,))}
        tick = np.array([r[0] for r in mk])
        ots = np.array([r[1] for r in mk], dtype=np.int64)
        res = np.array([1.0 if r[2] == "yes" else 0.0 for r in mk])
        o = (ots - s.t0) // 60
        pre = Prefix(s)
        inside = (o > 1441) & (o + 13 < s.n)
        o_ok = np.where(inside, o, 1442)
        good = inside & np.isfinite(s.logc[o_ok - 1441]) & (pre.traded(o_ok - 1, 60) >= MIN_TRADED_LAST_HOUR) \
            & s.traded[o_ok - 1]
        rows = []
        for m in KALSHI_MINUTES:
            f = features(s, pre, o_ok, m)
            p = mdl.predict(f)
            pb = norm_cdf(frozen["baseline_scale"] * f["z"])
            for i in np.nonzero(good)[0]:
                q = quotes.get((tick[i], int(ots[i]) + 60 * m))
                if not q or q[0] is None or q[1] is None:
                    continue
                rows.append((i, m, float(p[i]), float(pb[i]), float(q[0]), float(q[1]), res[i], int(ots[i])))
        if not rows:
            continue
        R = np.array([r[1:] for r in rows], dtype=float)          # m, p, pb, bid, ask, y, ts
        idx = np.array([r[0] for r in rows])
        m_, p, pb, bid, ask, y = R[:, 0], R[:, 1], R[:, 2], R[:, 3], R[:, 4], R[:, 5]
        tight = (bid > 0) & (ask < 1) & (ask - bid <= 0.05) & (ask > bid)
        mid = (bid + ask) / 2
        fc = {"n": int(tight.sum())}
        if tight.any():
            fc.update({"logloss_model": round(_logloss(p[tight], y[tight]), 5),
                       "logloss_baseline": round(_logloss(pb[tight], y[tight]), 5),
                       "logloss_kalshi_mid": round(_logloss(mid[tight], y[tight]), 5),
                       "brier_model": round(_brier(p[tight], y[tight]), 5),
                       "brier_kalshi_mid": round(_brier(mid[tight], y[tight]), 5)})
            all_f.append((p[tight], pb[tight], mid[tight], y[tight]))
        # bets: first qualifying decision minute per market
        bets, taken = [], set()
        order = np.lexsort((m_, idx))
        for j in order:
            if idx[j] in taken or not (0 < bid[j] and ask[j] < 1):
                continue
            buy_yes = ask[j] + SLIPPAGE
            buy_no = (1 - bid[j]) + SLIPPAGE
            ev_yes = p[j] - buy_yes - _fee(min(buy_yes, 0.99)) if buy_yes < 1 else -1
            ev_no = (1 - p[j]) - buy_no - _fee(min(buy_no, 0.99)) if buy_no < 1 else -1
            if max(ev_yes, ev_no) < BET_MARGIN:
                continue
            taken.add(idx[j])
            if ev_yes >= ev_no:
                pnl = y[j] - buy_yes - _fee(min(buy_yes, 0.99))
                bets.append((idx[j], "yes", buy_yes, ev_yes, pnl, m_[j]))
            else:
                pnl = (1 - y[j]) - buy_no - _fee(min(buy_no, 0.99))
                bets.append((idx[j], "no", buy_no, ev_no, pnl, m_[j]))
        bt = {"n": len(bets)}
        if bets:
            pnl = np.array([b[4] for b in bets])
            rng = np.random.default_rng(11)
            boots = [rng.choice(pnl, len(pnl)).mean() for _ in range(2000)]
            bt.update({"pnl_total": round(float(pnl.sum()), 2), "pnl_per_bet": round(float(pnl.mean()), 4),
                       "expected_per_bet": round(float(np.mean([b[3] for b in bets])), 4),
                       "ci95_per_bet": [round(float(np.percentile(boots, 2.5)), 4), round(float(np.percentile(boots, 97.5)), 4)],
                       "win_rate": round(float(np.mean(pnl > 0)), 4),
                       "avg_price": round(float(np.mean([b[2] for b in bets])), 4)})
            all_b.append(pnl)
        out["by_coin"][coin] = {"markets": int(len(mk)), "usable_markets": int(good.sum()), "forecasts": fc, "bets": bt,
                                "period": [int(ots.min()), int(ots.max())]}
    kc.close()
    if all_f:
        p, pb, mid, y = (np.concatenate(z) for z in zip(*all_f))
        out["forecasts"] = {"n": int(len(y)), "logloss_model": round(_logloss(p, y), 5),
                            "logloss_baseline": round(_logloss(pb, y), 5), "logloss_kalshi_mid": round(_logloss(mid, y), 5),
                            "model_minus_kalshi_logloss": round(_logloss(p, y) - _logloss(mid, y), 5)}
    if all_b:
        pnl = np.concatenate(all_b)
        rng = np.random.default_rng(12)
        boots = [rng.choice(pnl, len(pnl)).mean() for _ in range(2000)]
        out["bets"] = {"n": int(len(pnl)), "pnl_total": round(float(pnl.sum()), 2), "pnl_per_bet": round(float(pnl.mean()), 4),
                       "ci95_per_bet": [round(float(np.percentile(boots, 2.5)), 4), round(float(np.percentile(boots, 97.5)), 4)],
                       "rules": {"margin": BET_MARGIN, "slippage": SLIPPAGE, "fee": "taker 0.07 P(1-P), rounded up",
                                 "size": "1 contract, first qualifying minute per market"}}
    return out


def run(db: Path = DB, report: Path = REPORT, experiments: Path = EXPERIMENTS, pairs=PAIRS,
        kalshi_db: Path = KALSHI_EXTRACT) -> dict:
    t_start = time.time()
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    cover = {p: n for p, n in con.execute("SELECT pair, COUNT(*) FROM days GROUP BY pair")}
    # 1-2. training years only
    train, train_info = train_rows(con, pairs)
    if not train:
        con.close()
        return {"line": "no training data yet", "coverage_days": cover}
    frozen, selection = select_and_fit(train)
    model_hash = _hash(frozen)
    # 3. freeze before the test years are read
    experiments.mkdir(parents=True, exist_ok=True)
    rec_path = experiments / f"oos_{model_hash}.json"
    record = {"experiment": "OOS 2011-2020 train / 2021-2026 test, 15-minute up/down on Bitstamp 1-minute prices",
              "model_hash": model_hash, "frozen_at": time.time(), "frozen_model": frozen, "selection": selection,
              "train": train_info, "train_rows": int(len(train["y"])), "test": None}
    if rec_path.exists():
        prev = json.loads(rec_path.read_text())
        if prev.get("test"):
            record["note"] = "this exact frozen model was already tested; the earlier result stands, re-run reported"
            record["earlier_test"] = prev["test"]
    rec_path.write_text(json.dumps(record, indent=1))
    # 4. the test, once
    test, test_info = test_rows(con, pairs)
    con.close()
    mdl = Logit(frozen["model"]["cols"], np.array(frozen["model"]["mu"]), np.array(frozen["model"]["sd"]),
                np.array(frozen["model"]["w"]), frozen["model"]["l2"])
    result: dict = {"tested_at": time.time(), "info": test_info}
    if test:
        p, pb = mdl.predict(test), norm_cdf(frozen["baseline_scale"] * test["z"])
        y = test["y"]
        result["all"] = metrics(p, y, pb)
        result["by_pair"] = {PAIRS[int(i)]: {"all": metrics(p[k], y[k], pb[k]),
                                             "seen_in_training": train_info.get(PAIRS[int(i)], {}).get("train_windows", 0) > 0,
                                             "by_year": _per_year(p[k], y[k], pb[k], test["open_ts"][k])}
                             for i in sorted(set(test["pair"].tolist())) for k in [test["pair"] == i]}
        result["by_minute"] = {str(int(m)): metrics(p[k], y[k], pb[k])
                               for m in DECISION_MINUTES for k in [test["m"] == m]}
        result["by_year"] = _per_year(p, y, pb, test["open_ts"])
        result["calibration"] = calibration(p, y)
        result["calibration_baseline"] = calibration(pb, y)
        # train-period fit for contrast (in-sample: expected to look better than the test)
        ptr = mdl.predict(train)
        result["train_in_sample"] = metrics(ptr, train["y"], norm_cdf(frozen["baseline_scale"] * train["z"]))
        years_pos = sum(1 for v in result["by_year"].values() if v.get("skill_vs_baseline_pct", 0) > 0)
        result["years_model_beats_baseline"] = f"{years_pos} of {len(result['by_year'])}"
    con2 = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    try:
        result["kalshi"] = kalshi_check(con2, frozen, kalshi_db)
    finally:
        con2.close()
    record["test"] = result
    rec_path.write_text(json.dumps(record, indent=1))

    a = result.get("all", {})
    sk = a.get("skill_vs_baseline_pct") or 0.0
    line = (f"OOS test {a.get('n', 0):,} decisions 2021-2026: model log loss {a.get('logloss')} vs baseline "
            f"{a.get('logloss_baseline')} ({abs(sk)}% {'better' if sk > 0 else 'worse'}); model "
            f"{selection['chosen']['features']} beats the baseline in {result.get('years_model_beats_baseline')} test years")
    kf, kb = result.get("kalshi", {}).get("forecasts"), result.get("kalshi", {}).get("bets")
    if kf:
        line += (f". Against Kalshi (Aug-Dec 2026, {kf['n']:,} quotes): log loss model {kf['logloss_model']}, "
                 f"Kalshi mid {kf['logloss_kalshi_mid']}")
    if kb:
        line += f"; {kb['n']} paper bets would have made ${kb['pnl_per_bet']:+.4f} per bet (95% {kb['ci95_per_bet']})"
    rep = {"ts": time.time(), "seconds": round(time.time() - t_start), "line": line, "model_hash": model_hash,
           "record": str(rec_path), "coverage_days": cover, "selection": selection["chosen"],
           "baseline_scale": frozen["baseline_scale"], "test": result,
           "lookahead": {p: v["lookahead_check"] for p, v in train_info.items() if v.get("lookahead_check")}}
    report.write_text(json.dumps(rep, indent=1))
    return rep


if __name__ == "__main__":
    import sys
    if "--extract" in sys.argv:
        print(json.dumps(extract_kalshi()))
    else:
        if Path("data/history.sqlite").exists() and "--no-extract" not in sys.argv:
            extract_kalshi()                     # refresh Kalshi's prices from the engine's own downloads
        print(run()["line"])

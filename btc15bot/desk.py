"""The team at work: every bot answers once a minute for every live window, each answer is graded when the
window settles, and each bot with a probability runs its own paper book. Bunji's own bets (Performance page)
are unchanged; these books exist to measure the bots against each other and against Kalshi's price.

Bots that answer:
  market    Kalshi's price (the baseline every bot must beat), with the spread
  bunji     the price and volatility specialist: Bunji's model probability
  futures   how far futures moved ahead of the index (last 10 and 30 seconds); its probability is Kalshi's price
            tilted by what the team learner has measured that lead to be worth (no tilt, so no bets, until then)
  regime    calm / normal / wild (volatility percentile), trending or choppy, and Bunji's recent skill ("trust")
  news      scheduled release near this window, and headlines in the last hour
  team      the leader's combined probability: a model fitted on all the graded answers (Bunji's until it beats both)
  volfix    Bunji's plain volatility math with each coin's volatility corrected by how far prices really moved
            (volfix.py); its row keeps the uncorrected probability too (sig1), so the fix itself can be scored
Paper books: bunji, futures, regime (Bunji's probability, only when trust is positive), team, and two shadow books
started Dec 7: volfix (the volatility-fix bot's probability) and capped (Bunji's probability, but skipping any bet
more than 10 points away from Kalshi's price, which usually means Bunji's data is wrong). Same rule for all, except the
late book (Dec 7 replay research): Bunji's probability shrunk toward Kalshi's price by how much of its disagreement
came true in history (models/anchor.json), minutes 10-14, 2+ points after fees, prices 10-90c. All books decide once
a minute, at the minute mark, the way their rules were tested (checking every second bets on momentary blips).
Dec 8: the volfix book was turned off (-$210 overnight Dec 7-8; its answers are still graded), and the online
learner was added (online.py): Kalshi's price plus a weighted sum of every bot's disagreement with it, the weights
learned after each settled window from real results only, starting at 0 (= Kalshi's price). It answers every minute
as "online" and runs two books: the general rule, and the late rule ("online_late").
The general rule:
4+ points of edge after fees, minutes 2 to 12, prices 20c to 85c, one bet per window, $10, watchdog and news vetoes.
"""
from __future__ import annotations

import json
import logging
import math
import time
from collections import deque
from pathlib import Path

import numpy as np

from . import learner
from .strategy import kalshi_fee
from .volfix import VolFix
from .chartvol import ChartVol
from .online import OnlineLearner

log = logging.getLogger("desk")
RULE = {"min_edge": 0.04, "minutes": (2, 12), "band": (0.20, 0.85), "stake": 10.0}
BOOKS = ("bunji", "futures", "regime", "team", "volfix", "capped", "late", "online", "online_late")
STOPPED = {"volfix": "Turned off Dec 8 after -$210.62 overnight (Dec 7-8); its answers are still graded"}
ONLINE_BOTS = ("bunji", "math", "chartvol", "volfix", "anchored", "futures")   # math = plain volatility math (volfix sig1)
ONLINE_PATH = Path("data/online.json")
BOOK_RULES = {"late": {"min_edge": 0.02, "minutes": (10, 14), "band": (0.10, 0.90), "stake": 10.0}}
BOOK_RULES["online_late"] = dict(BOOK_RULES["late"])
ANCHOR_PATH = Path("models/anchor.json")
CAPS = {"capped": 0.10}                          # skip when probability minus price is above this
SHADOW = {"volfix": "The volatility-fix bot's probability (per-coin volatility scale from settled windows, event boost)",
          "capped": "Bunji's probability, skipping bets more than 10 points away from Kalshi's price",
          "late": "Bunji's probability shrunk toward Kalshi's price (models/anchor.json), minutes 10-14, 2+ points after "
                  "fees, prices 10-90c, decided once a minute; picked from 300 rules on history, check +2.5c (range -1.5 to +6.5)",
          "online": "The online learner (online.py): Kalshi's price plus learned weights on each bot's disagreement with it, "
                    "updated after every settled window; general rule, decided once a minute. Started Dec 8",
          "online_late": "The online learner under the late rule (minutes 10-14, 2+ points after fees, 10-90c). Nov replay: 178 "
                         "bets, +6.1c per contract (range -1.6 to +13.9; four versions tried, chosen on Oct). Started Dec 8"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS answers (ticker TEXT, minute INTEGER, bot TEXT, ts REAL, coin TEXT, p_up REAL,
  sig1 REAL, sig2 REAL, sig3 REAL, flag TEXT, mid REAL, y REAL, PRIMARY KEY (ticker, minute, bot));
CREATE INDEX IF NOT EXISTS answers_open ON answers(y, ts);
CREATE INDEX IF NOT EXISTS answers_bot ON answers(coin, bot, ts);
CREATE TABLE IF NOT EXISTS team_bets (id INTEGER PRIMARY KEY AUTOINCREMENT, book TEXT, ts REAL, ticker TEXT,
  coin TEXT, minute INTEGER, side TEXT, price REAL, n INTEGER, fee REAL, p REAL, edge REAL, y REAL, pnl REAL,
  UNIQUE (book, ticker));
"""


def logit(p: float) -> float:
    p = min(max(p, 1e-4), 1 - 1e-4)
    return math.log(p / (1 - p))


def sigmoid(x: float) -> float:
    return 1 / (1 + math.exp(-max(min(x, 30), -30)))


def team_row(mid, p_bunji, lead30, vol_pct, trend, news_flag) -> dict:
    """The inputs the leader's model uses (team_learn fits on exactly these)."""
    lm = logit(mid)
    d = logit(p_bunji) - lm
    vp, tr, nf = (vol_pct if vol_pct is not None else 0.5) - 0.5, (trend if trend is not None else 0.5) - 0.5, 1.0 if news_flag else 0.0
    return {"lm": lm, "d": d, "lead": (lead30 or 0.0) / 10, "d_vol": d * vp, "d_trend": d * tr, "d_news": d * nf,
            "vol": vp, "news": nf}


class Desk:
    def __init__(self, eng) -> None:
        self.eng = eng
        self.con = eng.team_store.con
        self.con.executescript(SCHEMA)
        if "stamp" not in {r[1] for r in self.con.execute("PRAGMA table_info(team_bets)")}:
            self.con.execute("ALTER TABLE team_bets ADD COLUMN stamp TEXT")
        self.con.commit()
        self.models = {}
        self._models_mtime = None
        self.sigs: dict[str, deque] = {}            # coin -> recent volatility readings (one a minute, ~7 days)
        cut = time.time() - 7 * 86400
        for coin, s in self.con.execute("SELECT coin, sig1 FROM answers WHERE bot = 'regime' AND ts > ? AND sig1 IS NOT NULL "
                                        "ORDER BY ts", (cut,)):
            self.sigs.setdefault(coin, deque(maxlen=10080)).append(s)
        self.board: dict | None = None
        self.volfix = VolFix(eng)
        self.chartvol = ChartVol(eng)
        self.anchor = {}
        self.load_models()                           # also loads the late book's weights (models/anchor.json)
        mem = eng.cfg.db_path == ":memory:"
        self.online = OnlineLearner(ONLINE_BOTS) if mem else OnlineLearner.load(ONLINE_PATH, ONLINE_BOTS)
        try:
            n = self.learn_online()                  # catch up on windows settled while Bunji was off (or all, first time)
            if n:
                log.info("online learner caught up on %d settled windows: %s", n, {k: round(v, 3) for k, v in self.online.w.items()})
        except Exception as e:
            log.warning("online learner catch-up failed: %s", e)
        if not mem:
            from . import ledger
            have = {x.get("name") for x in ledger.read("shadow_book")}
            for name, what in SHADOW.items():
                if name not in have:
                    ledger.record("shadow_book", name=name, what=what, rule=BOOK_RULES.get(name, RULE), cap=CAPS.get(name))
            stopped = {x.get("name") for x in ledger.read("book_stopped")}
            for name, why in STOPPED.items():
                if name not in stopped:
                    ledger.record("book_stopped", name=name, why=why)

    # ------------------------------------------------------------ the online learner
    def _online_rows(self, tk) -> list:
        """One settled window's minutes (2-14) as (Kalshi mid, each bot's probability, result)."""
        by = {}
        for minute, bot, pu, s1, y in self.con.execute(
                "SELECT minute, bot, p_up, sig1, y FROM answers WHERE ticker = ? AND minute >= 2", (tk,)):
            d = by.setdefault(minute, {})
            d[bot] = pu
            if bot == "volfix":
                d["math"] = s1
            if y is not None:
                d["_y"] = y
        rows = []
        for minute in sorted(by):
            d = by[minute]
            mid, y = d.get("market"), d.get("_y")
            if mid is None or y is None or not (0 < mid < 1):
                continue
            rows.append((mid, {b: d.get(b) for b in ONLINE_BOTS}, y))
        return rows

    def learn_online(self, tickers=None) -> int:
        """Learn from settled windows not learned yet, oldest first. Only real settlements teach it."""
        if tickers is None:
            tickers = [r[0] for r in self.con.execute(
                "SELECT ticker FROM answers WHERE bot = 'market' AND y IS NOT NULL GROUP BY ticker ORDER BY MIN(ts)")]
        done = 0
        seen = set(self.online.learned)
        for tk in tickers:
            if tk in seen:
                continue
            if self.online.update(self._online_rows(tk), tk):
                done += 1
        if done and self.eng.cfg.db_path != ":memory:":
            self.online.save(ONLINE_PATH)
        return done

    # ------------------------------------------------------------ models from team_learn
    def load_models(self) -> None:
        if self.eng.cfg.db_path == ":memory:":
            return
        try:
            am = ANCHOR_PATH.stat().st_mtime
            if am != getattr(self, "_anchor_mtime", None):
                self.anchor = json.loads(ANCHOR_PATH.read_text()).get("coins", {})
                self._anchor_mtime = am
                log.info("late book weights loaded: %s", {c: x.get("w") for c, x in self.anchor.items()})
        except (OSError, ValueError):
            pass
        p = Path("models/team.json")
        try:
            m = p.stat().st_mtime
        except OSError:
            return
        if m != self._models_mtime:
            try:
                self.models = json.loads(p.read_text())
                self._models_mtime = m
                log.info("team models loaded: %s", {k: bool(v) for k, v in self.models.items() if k in ("team", "futures")})
            except (OSError, ValueError) as e:
                log.warning("team models unreadable: %s", e)

    def _predict(self, name, row) -> float | None:
        spec = (self.models or {}).get(name)
        if not spec:
            return None
        try:
            return float(learner.predict(spec, [row])[0])
        except Exception:
            return None

    # ------------------------------------------------------------ the specialists' readings
    def futures_lead(self, coin, sec) -> dict:
        fb, cs = self.eng.futures, self.eng.coins[coin]
        out = {}
        for back in (10, 30):
            i_now, i_ago = cs.buf.at(sec), cs.buf.at(sec - back)
            for src in ("cf", "kf", "cs"):
                x = fb.q.get((coin, src))
                if not x or sec - x["recv"] > 30 or not i_now or not i_ago:
                    continue
                ago = fb.mid_ago(coin, src, sec, back)
                if ago:
                    out[back] = ((x["mid"] / ago - 1) - (i_now / i_ago - 1)) * 1e4
                    out[f"src{back}"] = src
                    break
        return out

    def regime(self, coin, f, sec) -> dict:
        cs = self.eng.coins[coin]
        sig = f.get("sig")
        dq = self.sigs.setdefault(coin, deque(maxlen=10080))
        pct = None
        if sig is not None and len(dq) >= 60:
            arr = np.fromiter(dq, float)
            pct = float((arr < sig).mean())
        if sig is not None:
            dq.append(sig)
        px = [cs.buf.at(sec - 60 * k) for k in range(16)]
        trend = None
        if all(px):
            r = np.diff(np.log(np.array(px[::-1], float)))
            trend = float(abs(r.sum()) / (np.abs(r).sum() + 1e-12))
        label = None if pct is None else "wild" if pct > 0.8 else "calm" if pct < 0.2 else "normal"
        return {"vol_pct": pct, "trend": trend, "label": label, "trust": self.trust(coin, label)}

    def trust(self, coin, label) -> float | None:
        """Bunji's recent skill against Kalshi's price for this coin (in this volatility regime when there is
        enough of it): average log-loss saved per answer, over the last 300 graded answers."""
        q = ("SELECT b.p_up, m.p_up, b.y FROM answers b JOIN answers m ON m.ticker = b.ticker AND m.minute = b.minute "
             "AND m.bot = 'market' {extra} WHERE b.bot = 'bunji' AND b.coin = ? AND b.y IS NOT NULL AND b.minute >= 2 "
             "ORDER BY b.ts DESC LIMIT 300")
        rows = []
        if label:
            rows = self.con.execute(q.format(extra="JOIN answers r ON r.ticker = b.ticker AND r.minute = b.minute "
                                                   "AND r.bot = 'regime' AND r.flag = ?"), (label, coin)).fetchall()
        if len(rows) < 60:
            rows = self.con.execute(q.format(extra=""), (coin,)).fetchall()
        if len(rows) < 60:
            return None
        pb, pm, y = (np.array(c, float) for c in zip(*rows))
        def ll(p):
            p = np.clip(p, 1e-4, 1 - 1e-4)
            return -(y * np.log(p) + (1 - y) * np.log(1 - p))
        return float((ll(pm) - ll(pb)).mean())

    def anchored(self, coin, mid, p) -> float | None:
        """Bunji's probability shrunk toward Kalshi's price: only the share of its disagreement that came true in history."""
        a = self.anchor.get(coin)
        if not a or p is None or mid is None:
            return None
        lm = logit(mid)
        return sigmoid(a["a"] + a["b"] * lm + a["w"] * (logit(p) - lm))

    # ------------------------------------------------------------ once a minute per live window
    def on_minute(self, w, f, p, now, minute) -> None:
        if f is None or not (1 <= minute <= 14):
            return
        eng, tk = self.eng, w["ticker"]
        coin = w.get("coin") or "BTC"
        sec = int(now)
        mid, bid, ask = f["mid"], f["bid"], f["ask"]
        lead = self.futures_lead(coin, sec)
        reg = self.regime(coin, f, sec)
        ev = eng.news.near(w["open"], w["close"])
        heads = eng.news.counts(now, coin, 60)
        row = team_row(mid, p, lead.get(30), reg["vol_pct"], reg["trend"], ev)
        p_fut = self._predict("futures", row) if lead.get(30) is not None else None
        p_team = self._predict("team", row)
        vf = self.volfix.answer(coin, w, f, now)
        try:
            px = eng.coins[coin].buf.window(sec, 3601) if coin in eng.coins else None
            cv = self.chartvol.answer(coin, w, f, now, px)
        except Exception:
            cv = None
        pa = self.anchored(coin, mid, p)
        po = self.online.predict(mid, {"bunji": p, "math": vf[1] if vf else None, "chartvol": cv[0] if cv else None,
                                       "volfix": vf[0] if vf else None, "anchored": pa, "futures": p_fut})
        ans = [
            ("market", mid, ask - bid, None, None, None),
            ("bunji", p, f.get("sig"), None, None, None),
            ("futures", p_fut, lead.get(10), lead.get(30), None, lead.get("src30")),
            ("regime", None, reg["vol_pct"], reg["trend"], reg["trust"], reg["label"]),
            ("news", None, float(heads), None, None, ev[1] if ev else ""),
            ("team", p_team if p_team is not None else p, None, None, None, "model" if p_team is not None else "bunji"),
        ]
        if vf:
            ans.append(("volfix", vf[0], vf[1], vf[2], vf[3], vf[4]))
        if cv:
            ans.append(("chartvol", cv[0], cv[1], cv[2], None, cv[3]))
        if pa is not None:
            ans.append(("anchored", pa, (self.anchor.get(coin) or {}).get("w"), None, None, ""))
        ans.append(("online", po, float(self.online.updates), None, None, ""))
        self.con.executemany("INSERT OR IGNORE INTO answers VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL)",
                             [(tk, minute, bot, now, coin, pu, s1, s2, s3, fl, mid) for bot, pu, s1, s2, s3, fl in ans])
        # paper books
        if eng.cfg.mode == "paused" or eng.watchdog.blocks(coin) or eng._news_aside(w):
            return
        probs = {"bunji": p, "futures": p_fut, "team": p_team if p_team is not None else p,
                 "regime": p if (reg["trust"] or 0) > 0 else None, "capped": p, "late": pa, "online": po,
                 "online_late": po}
        for book, pb in probs.items():
            rl = BOOK_RULES.get(book, RULE)
            if pb is not None and rl["minutes"][0] <= minute <= rl["minutes"][1]:
                self._maybe_bet(book, tk, coin, minute, now, pb, bid, ask, rl)

    def _maybe_bet(self, book, tk, coin, minute, now, p, bid, ask, rule=RULE) -> None:
        best = None
        for side, price, prob in (("yes", ask, p), ("no", round(1 - bid, 4), 1 - p)):
            if not (rule["band"][0] <= price <= rule["band"][1]):
                continue
            n = int(rule["stake"] // price)
            if n < 1:
                continue
            fee = kalshi_fee(n, price)
            edge = prob - price - fee / n
            if best is None or edge > best[4]:
                best = (side, price, n, fee, edge, prob)
        if not best or best[4] < rule["min_edge"]:
            return
        cap = CAPS.get(book)
        if cap is not None and best[5] - best[1] > cap:
            return                                   # too far from Kalshi's price to trust
        side, price, n, fee, edge, prob = best
        stamp = getattr(getattr(self.eng, "stamps", None), "stamp", None)
        self.con.execute("INSERT OR IGNORE INTO team_bets (book, ts, ticker, coin, minute, side, price, n, fee, p, edge, stamp) "
                         "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (book, now, tk, coin, minute, side, price, n, fee, prob, edge, stamp))

    # ------------------------------------------------------------ grading
    def grade(self, now: float) -> int:
        """Fill in the result of every settled window: answers get y, bets get their profit."""
        tks = [r[0] for r in self.con.execute("SELECT ticker FROM answers WHERE y IS NULL AND ts < ? GROUP BY ticker "
                                              "ORDER BY MIN(ts)", (now - 60,))]
        done, graded = 0, []
        for tk in tks:
            r = self.eng.con.execute("SELECT result FROM results WHERE ticker = ?", (tk,)).fetchone()
            if not r or r[0] not in ("yes", "no"):
                continue
            y = 1.0 if r[0] == "yes" else 0.0
            self.con.execute("UPDATE answers SET y = ? WHERE ticker = ?", (y, tk))
            for bid_, side, price, n, fee in self.con.execute(
                    "SELECT id, side, price, n, fee FROM team_bets WHERE ticker = ? AND pnl IS NULL", (tk,)).fetchall():
                won = (side == "yes") == (y == 1.0)
                pnl = (n * (1 - price) if won else -n * price) - fee
                self.con.execute("UPDATE team_bets SET y = ?, pnl = ? WHERE id = ?", (y, round(pnl, 2), bid_))
            done += 1
            graded.append(tk)
        if done:
            self.con.commit()
            try:
                self.learn_online(graded)            # one lesson per settled window, from its real result
            except Exception as e:
                log.warning("online learner update failed: %s", e)
        return done

    async def board_loop(self) -> None:
        """Recompute the scoreboard every two minutes in a worker thread, so the per-second loop never waits."""
        import asyncio
        path = str(self.eng.team_store.path)
        while True:
            try:
                b = await asyncio.to_thread(compute_board, path)
                o = self.online
                b["online"] = {"weights": {k: round(v, 4) for k, v in o.wbar.items()}, "latest": {k: round(v, 4) for k, v in o.w.items()},
                               "updates": o.updates,
                               "skill": o.skill(), "windows": o.score.get("windows", 0)}
                b["stopped"] = dict(STOPPED)
                self.board = b
            except Exception as e:
                log.warning("scoreboard failed: %s", e)
            if self.volfix.due(time.time()):
                try:
                    await asyncio.to_thread(self.volfix.refit)
                except Exception as e:
                    self.volfix.last_fit = time.time()
                    log.warning("volatility fix refit failed: %s", e)
            await asyncio.sleep(120)



def compute_board(path: str) -> dict:
    """Every bot's graded record and every paper book's results (runs in its own connection)."""
    import sqlite3
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30) if path != ":memory:" else None
    if con is None:
        return {}
    try:
        return _board(con)
    finally:
        con.close()


def _board(con) -> dict:
    rows = con.execute("SELECT a.bot, a.p_up, m.p_up, a.y, a.minute FROM answers a JOIN answers m ON m.ticker = a.ticker "
                       "AND m.minute = a.minute AND m.bot = 'market' WHERE a.y IS NOT NULL AND a.p_up IS NOT NULL").fetchall()
    bots = {}
    by = {}
    for bot, pa, pm, y, minute in rows:
        by.setdefault(bot, []).append((pa, pm, y, minute))
    for bot, xs in by.items():
        pa, pm, y, mi = (np.array(c, float) for c in zip(*xs))
        def ll(p):
            p = np.clip(p, 1e-4, 1 - 1e-4)
            return -(y * np.log(p) + (1 - y) * np.log(1 - p))
        five = mi == 5
        bots[bot] = {"answers": int(len(y)), "windows": int(five.sum()),
                     "logloss": round(float(ll(pa).mean()), 4), "skill": round(float((ll(pm) - ll(pa)).mean()) * 1000, 2),
                     "accuracy5": round(float(((pa[five] >= 0.5) == (y[five] == 1)).mean()), 4) if five.any() else None}
    for bot, n in con.execute("SELECT bot, COUNT(*) FROM answers WHERE y IS NOT NULL GROUP BY bot"):
        bots.setdefault(bot, {}).setdefault("answers", int(n))
    # volatility fix: the plain math against Kalshi, and what the correction itself saves over the plain math
    for vbot, plain_col in (("volfix", "sig1"), ("chartvol", "sig2")):
      xs = con.execute(f"SELECT a.p_up, a.{plain_col}, m.p_up, a.y, a.ticker FROM answers a JOIN answers m ON m.ticker = a.ticker "
                       "AND m.minute = a.minute AND m.bot = 'market' WHERE a.bot = ? AND a.y IS NOT NULL "
                       f"AND a.p_up IS NOT NULL AND a.{plain_col} IS NOT NULL", (vbot,)).fetchall()
      if xs:
        from .edge import window_key
        pv, pp, pm, y = (np.array(c, float) for c in list(zip(*xs))[:4])
        def llv(p):
            p = np.clip(p, 1e-4, 1 - 1e-4)
            return -(y * np.log(p) + (1 - y) * np.log(1 - p))
        d = llv(pp) - llv(pv)
        by_w = {}                                    # one value per window: all coins and minutes of a window move together
        for x, tk in zip(d, (r[4] for r in xs)):
            by_w.setdefault(window_key(tk), []).append(x)
        wm = np.array([np.mean(v) for v in by_w.values()])
        t = float(wm.mean() / (wm.std(ddof=1) / math.sqrt(len(wm)) + 1e-12)) if len(wm) > 2 else None
        bots.setdefault(vbot, {}).update({"plain_skill": round(float((llv(pm) - llv(pp)).mean()) * 1000, 2),
                                             "fix_saves": round(float(d.mean()) * 1000, 2), "fix_t": round(t, 2) if t is not None else None,
                                             "fix_n": int(len(d)), "fix_windows": len(wm)})
    # futures: does its lead line up with what Kalshi's price missed?
    xs = con.execute("SELECT sig2, mid, y FROM answers WHERE bot = 'futures' AND y IS NOT NULL AND sig2 IS NOT NULL").fetchall()
    fut = bots.setdefault("futures", {})
    fut["signals"] = len(xs)
    if len(xs) >= 30:
        s, mid, y = (np.array(c, float) for c in zip(*xs))
        miss = y - mid
        c = float(np.corrcoef(s, miss)[0, 1]) if s.std() > 0 and miss.std() > 0 else float("nan")
        fut["signal_corr"] = None if np.isnan(c) else round(c, 3)
    # regime and news: is Bunji better or worse than Kalshi under each of their labels?
    def split(sql):
        out = {}
        for key, pb, pm, y in con.execute(sql):
            out.setdefault(key, []).append((pb, pm, y))
        res = {}
        for key, xs in out.items():
            pb, pm, y = (np.array(c, float) for c in zip(*xs))
            def ll(p):
                p = np.clip(p, 1e-4, 1 - 1e-4)
                return -(y * np.log(p) + (1 - y) * np.log(1 - p))
            res[str(key)] = {"n": int(len(y)), "skill": round(float((ll(pm) - ll(pb)).mean()) * 1000, 2)}
        return res
    base = ("FROM answers b JOIN answers m ON m.ticker = b.ticker AND m.minute = b.minute AND m.bot = 'market' "
            "JOIN answers r ON r.ticker = b.ticker AND r.minute = b.minute AND r.bot = '{bot}' "
            "WHERE b.bot = 'bunji' AND b.y IS NOT NULL")
    bots.setdefault("regime", {})["bunji_skill_by_label"] = split(
        "SELECT COALESCE(r.flag, 'unknown'), b.p_up, m.p_up, b.y " + base.format(bot="regime"))
    bots["regime"]["bunji_skill_by_trust"] = split(
        "SELECT CASE WHEN r.sig3 IS NULL THEN 'unknown' WHEN r.sig3 > 0 THEN 'trusted' ELSE 'not trusted' END, b.p_up, m.p_up, b.y "
        + base.format(bot="regime"))
    bots.setdefault("news", {})["bunji_skill_by_flag"] = split(
        "SELECT CASE WHEN r.flag != '' THEN 'near a release' ELSE 'clear' END, b.p_up, m.p_up, b.y " + base.format(bot="news"))
    books = {}
    for book in BOOKS:
        b = con.execute("SELECT COUNT(*), SUM(pnl IS NOT NULL), SUM(pnl > 0), SUM(pnl), SUM(CASE WHEN pnl IS NOT NULL THEN price * n END) "
                        "FROM team_bets WHERE book = ?", (book,)).fetchone()
        pn = [r[0] for r in con.execute("SELECT pnl FROM team_bets WHERE book = ? AND pnl IS NOT NULL", (book,))]
        t = None
        if len(pn) > 2:
            a = np.array(pn)
            t = round(float(a.mean() / (a.std(ddof=1) / math.sqrt(len(a)) + 1e-9)), 2)
        books[book] = {"bets": b[0] or 0, "settled": b[1] or 0, "wins": b[2] or 0, "pnl": round(b[3] or 0.0, 2),
                       "roi": round((b[3] or 0.0) / b[4], 4) if b[4] else None, "t": t}
        from .edge import edge_stats
        es = edge_stats([{"price": r[0], "contracts": r[1], "fee": r[2], "pnl": r[3], "ticker": r[4]} for r in con.execute(
            "SELECT price, n, fee, pnl, ticker FROM team_bets WHERE book = ? AND pnl IS NOT NULL", (book,))])
        books[book].update({k: es.get(k) for k in ("needed", "edge_c", "edge_lo", "edge_hi")})
    # risk manager: how much do the coins' results move together? (one row per window, minute 1)
    from .edge import window_key
    wins = {}
    for tk, coin, y in con.execute("SELECT ticker, coin, y FROM answers WHERE bot = 'market' AND minute = 1 AND y IS NOT NULL "
                                   "AND ts > ?", (time.time() - 7 * 86400,)):
        wins.setdefault(window_key(tk), {})[coin] = y
    coins = sorted({c for v in wins.values() for c in v})
    full = [v for v in wins.values() if len(v) == len(coins)]
    coin_corr = {"windows": len(full)}
    if len(full) >= 20 and len(coins) > 1:
        M = np.array([[v[c] for c in coins] for v in full], float)
        if (M.std(0) > 0).all():
            C = np.corrcoef(M.T)
            rho = float(C[np.triu_indices(len(coins), 1)].mean())
            coin_corr.update(rho=round(rho, 3), effective=round(len(coins) / (1 + (len(coins) - 1) * max(rho, 0)), 2),
                             coins=len(coins))
    open_n = con.execute("SELECT COUNT(DISTINCT ticker) FROM answers WHERE y IS NULL").fetchone()[0]
    graded = con.execute("SELECT COUNT(*) FROM answers WHERE bot = 'market' AND y IS NOT NULL").fetchone()[0]
    return {"bots": bots, "books": books, "graded_minutes": graded, "open_windows": open_n, "rule": RULE,
            "book_rules": {k: dict(v) for k, v in BOOK_RULES.items()}, "coin_corr": coin_corr,
            "generated": time.time()}

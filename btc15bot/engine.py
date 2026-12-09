"""The trading engine: live data, model, decisions, paper/live trades, calls, post-mortems, learning.
Runs together with the local app server (server.py). Start with:  python -m btc15bot.engine
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections import deque
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import aiohttp
import numpy as np

from . import db as dbm
from .coins import COINS, ORDER, coin_of, money, paths
from .config import Config
from .features import compute as compute_features
from .feeds import FEEDS, SpotBook
from .futures import FuturesBook, coinbase_market, kraken_futures
from .kalshi import Kalshi
from .kws import KalshiStream
from .model import VolEstimator, p_up
from .predictor import Predictor
from .strategy import DayState, kalshi_fee, settle_pnl
from .alwayson import Uptime
from .desk import Desk
from .newsfeed import NewsDesk
from .team import TeamStore
from .watchdog import Watchdog

log = logging.getLogger("engine")
ET = ZoneInfo("America/New_York")

EXTRA_SCHEMA = """
CREATE TABLE IF NOT EXISTS brti_live (ts REAL PRIMARY KEY, value REAL, avg60 REAL);
CREATE TABLE IF NOT EXISTS index_live (coin TEXT, ts REAL, value REAL, avg60 REAL, PRIMARY KEY (coin, ts));
CREATE TABLE IF NOT EXISTS forward_trades (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, ticker TEXT, side TEXT,
  price REAL, contracts INTEGER, fee REAL, p_model REAL, edge REAL, minute INTEGER, rule TEXT, version TEXT,
  result TEXT, pnl REAL, settled_ts REAL);
CREATE TABLE IF NOT EXISTS calls (ticker TEXT PRIMARY KEY, open_ts REAL, close_ts REAL, strike REAL,
  call_ts REAL, minute INTEGER, p_model REAL, p_market REAL, call TEXT, bet_side TEXT,
  result TEXT, correct INTEGER, market_correct INTEGER);
CREATE TABLE IF NOT EXISTS snaps (ticker TEXT, minute INTEGER, ts REAL, S REAL, K REAL, sig REAL,
  p_model REAL, bid REAL, ask REAL, PRIMARY KEY (ticker, minute));
CREATE TABLE IF NOT EXISTS events (ts REAL, kind TEXT, text TEXT);
CREATE TABLE IF NOT EXISTS maker_orders (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, ticker TEXT, side TEXT,
  price REAL, contracts INTEGER, prob REAL, edge REAL, minute INTEGER, status TEXT, fill_ts REAL, close_ts REAL,
  result TEXT, pnl REAL, features TEXT, diagnosis TEXT, tags TEXT);
"""
TRADE_COLS = {"mode": "TEXT", "minute": "INTEGER", "strike": "REAL", "spot": "REAL", "features": "TEXT",
              "diagnosis": "TEXT", "tags": "TEXT", "stamp": "TEXT"}
MAKER_COLS = {"replaced": "INTEGER", "first_price": "REAL", "priced_ts": "REAL", "stamp": "TEXT"}


class BrtiBuffer:
    """Per-second BRTI values for the last ~30 minutes, gaps forward-filled."""

    def __init__(self) -> None:
        self.v: dict[int, float] = {}

    def put(self, sec: int, value: float) -> None:
        self.v[sec] = value
        if len(self.v) > 4400:                     # keep ~66 minutes (hour-long volatility needs 3601 s)
            cut = sec - 4000
            for k in [k for k in self.v if k < cut]:
                del self.v[k]

    def window(self, end: int, n: int = 901) -> np.ndarray | None:
        start = end - n + 1
        have = [k for k in range(start - 30, start + 1) if k in self.v]
        if not have:
            return None
        last = self.v[have[-1]]
        out, missing = np.empty(n), 0
        for i, k in enumerate(range(start, end + 1)):
            if k in self.v:
                last = self.v[k]
            else:
                missing += 1
            out[i] = last
        return out if missing < n * 0.2 else None

    def at(self, sec: int) -> float | None:
        for k in range(sec, sec - 30, -1):
            if k in self.v:
                return self.v[k]
        return None


IndexBuffer = BrtiBuffer


class CoinState:
    """Everything the engine tracks for one coin: its index, volatility, model and current window."""

    def __init__(self, coin: str, cfg: Config) -> None:
        self.coin = coin
        self.info = COINS[coin]
        self.series, self.index = self.info["series"], self.info["index"]
        self.buf = IndexBuffer()
        self.vol = VolEstimator(cfg.vol_halflife_seconds, cfg.vol_floor_annual)
        self.predictor = Predictor(paths(coin)["model"])
        self.current: str | None = None
        self.kalshi_ok: bool | None = None
        self.format_ok = True            # Kalshi's window names follow the close time; checked on every poll


class Engine:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.con = dbm.connect(cfg.db_path)
        self.con.executescript(EXTRA_SCHEMA)
        have = {r[1] for r in self.con.execute("PRAGMA table_info(paper_trades)")}
        for col, typ in TRADE_COLS.items():
            if col not in have:
                self.con.execute(f"ALTER TABLE paper_trades ADD COLUMN {col} {typ}")
        have = {r[1] for r in self.con.execute("PRAGMA table_info(maker_orders)")}
        for col, typ in MAKER_COLS.items():
            if col not in have:
                self.con.execute(f"ALTER TABLE maker_orders ADD COLUMN {col} {typ}")
        if "stamp" not in {r[1] for r in self.con.execute("PRAGMA table_info(forward_trades)")}:
            self.con.execute("ALTER TABLE forward_trades ADD COLUMN stamp TEXT")
        # one-time clean-up: alt-coin paper bets placed before alt models were required (built-in model)
        self.con.execute("UPDATE paper_trades SET mode='void', diagnosis='Placed before this coin had a trained model; "
                         "excluded from results' WHERE ticker NOT LIKE 'KXBTC15M%' AND ts < 1796330166 AND COALESCE(mode,'') != 'void'")
        self.con.commit()
        self.book = SpotBook()
        wanted = [c for c in ORDER if c in (cfg.coins or ["BTC"])] or ["BTC"]
        if "BTC" not in wanted:
            wanted = ["BTC"] + wanted
        self.coins: dict[str, CoinState] = {c: CoinState(c, cfg) for c in wanted}
        btc = self.coins["BTC"]
        self.vol, self.brti, self.predictor = btc.vol, btc.buf, btc.predictor     # older code paths
        self.state = DayState()
        self.signer = None
        self.stream = None
        try:
            from .auth import Signer
            self.signer = Signer()
            self.stream = KalshiStream(self.signer, [cs.index for cs in self.coins.values()])
            if cfg.db_path != ":memory:":
                try:
                    from .feedrec import FeedRecorder
                    self.stream.recorder = FeedRecorder()
                except Exception as e:
                    log.warning("feed recorder off: %s", e)
        except Exception as e:
            log.warning("no Kalshi key (%s): using exchange prices, no live trading", e)
        self.live = None
        self.windows: dict[str, dict] = {}         # ticker -> live window state for the app (all coins)
        self.orderbook: dict = {}
        self.events: deque = deque(maxlen=200)
        self.status = {"started": time.time(), "kalshi_ok": None, "last_poll": None, "learning": False}
        self.account: dict = {}
        self.incentives: dict = {}
        # the bot team: specialists record and report; the watchdog can hold a coin back on broken data
        self.errors: deque = deque(maxlen=500)          # (ts, kind, coin) Kalshi request failures
        from pathlib import Path
        self.team_store = TeamStore(":memory:" if cfg.db_path == ":memory:" else Path(cfg.db_path).with_name("team.sqlite"))
        self.futures = FuturesBook(list(self.coins))
        self.news = NewsDesk(self.team_store)
        self.watchdog = Watchdog(self)
        self._audits: dict = {}
        self.risk_held: deque = deque(maxlen=500)      # (ts, ticker, side) bets the risk manager held back
        self.desk = Desk(self)                         # every bot answers each minute, graded and paper-traded
        self.uptime = Uptime(self.team_store)
        from .stamps import Stamps
        self.stamps = Stamps(self)                     # which settings, models and code every bet ran under
        self._restore_day_state()
        self._apply_mode()

    @property
    def current(self) -> str | None:
        return self.coins["BTC"].current

    def coin(self, ticker_or_coin: str) -> CoinState:
        c = ticker_or_coin if ticker_or_coin in self.coins else coin_of(ticker_or_coin)
        return self.coins.get(c) or self.coins["BTC"]

    # ------------------------------------------------------------ helpers
    def event(self, kind: str, text: str) -> None:
        ts = time.time()
        self.events.appendleft({"ts": ts, "kind": kind, "text": text})
        self.con.execute("INSERT INTO events VALUES (?,?,?)", (ts, kind, text))
        log.info("%s: %s", kind.upper(), text)

    def _apply_mode(self) -> None:
        if self.cfg.mode == "live" and self.signer:
            if self.live is None:
                from .live import LiveTrader
                self.live = LiveTrader(self.cfg, self.con, notify=self.notify)
            self.event("mode", f"LIVE trading on ({'resting orders' if self.cfg.live_strategy == 'resting' else 'taking the ask'}): max ${self.cfg.live_max_bet_dollars:.2f}/bet, "
                               f"${self.cfg.live_daily_loss_dollars:.2f} daily loss, "
                               f"${self.cfg.live_total_budget_dollars:.2f} total budget")
        else:
            self.live = None

    def notify(self, title: str, text: str) -> None:
        """A macOS notification (Notification Center), for anything involving real money or a problem."""
        import sys
        if sys.platform != "darwin":
            return
        def q(x):
            return '"' + str(x).replace("\\", "\\\\").replace('"', '\\"')[:200] + '"'
        try:
            asyncio.get_event_loop().create_task(asyncio.create_subprocess_exec(
                "osascript", "-e", f"display notification {q(text)} with title \"Bunji\" subtitle {q(title)}",
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL))
        except Exception:
            pass

    async def stop_all(self) -> int:
        """Kill switch: pause all trading and cancel every real order Bunji has resting."""
        live = self.live
        self.set_mode("paused")
        n = 0
        if live:
            try:
                n = await live.cancel_all_mine()
            except Exception as e:
                self.event("error", f"cancelling real orders failed: {e}")
        for w in self.windows.values():
            o = w.get("maker")
            if o and o["status"] == "resting":
                o["status"] = "cancelled"
                self.con.execute("UPDATE maker_orders SET status='cancelled' WHERE id=?", (o["id"],))
        self.con.commit()
        self.event("stop", f"Stopped all trading. Cancelled {n} real resting order(s).")
        self.notify("Stopped", f"All trading paused; {n} real order(s) cancelled")
        return n

    def set_mode(self, mode: str) -> None:
        self.cfg.mode = mode
        self.cfg.live_trading = mode == "live"
        self.cfg.save()
        self._apply_mode()
        self.event("mode", f"Mode set to {mode}")
        if mode == "live":
            self.notify("Real money is ON", f"Limits: ${self.cfg.live_max_bet_dollars:.2f}/bet, "
                                            f"${self.cfg.live_total_budget_dollars:.2f} total")

    def _restore_day_state(self) -> None:
        now = time.time()
        self.state.roll(now)
        for r in self.con.execute("SELECT ts, ticker, pnl FROM paper_trades WHERE ts > ?", (now - 86400,)):
            s = DayState()
            s.roll(r["ts"])
            if s.day == self.state.day:
                self.state.bets_by_ticker[r["ticker"]] = self.state.bets_by_ticker.get(r["ticker"], 0) + 1
                self.state.realized_pnl += r["pnl"] or 0.0

    def rules(self, coin: str = "BTC") -> dict:
        """Effective trading rules: your settings, or the learner's when auto-tune is on."""
        c = self.cfg
        r = {"min_edge": c.min_edge, "entry_min_secs_in": c.entry_min_secs_in, "entry_max_secs_in": c.entry_max_secs_in,
             "min_price": c.min_price, "max_price": c.max_price, "source": "your settings"}
        spec = self.coin(coin).predictor.spec
        learned = spec.get("strategy")
        if c.auto_tune and learned and spec.get("verdict") in ("Edge looks real", "Promising, not proven"):
            r.update({k: learned[k] for k in r if k in learned and k != "min_edge"}, source="learned")
            r["min_edge"] = max(c.min_edge, learned.get("min_edge", 0), 0.03)   # never looser than yours
        elif c.auto_tune and learned:
            r["source"] = "your settings (the learner has not found better rules yet)"
        return r

    # ------------------------------------------------------------ BRTI
    async def backfill_brti(self) -> None:
        since = time.time() - 4200
        # 1) what this bot already saved (survives restarts)
        for ts, v in self.con.execute("SELECT ts, value FROM brti_live WHERE ts > ?", (since,)):
            self.brti.put(int(ts), float(v))
        for coin, ts, v in self.con.execute("SELECT coin, ts, value FROM index_live WHERE ts > ?", (since,)):
            if coin in self.coins:
                self.coins[coin].buf.put(int(ts), float(v))
        if not self.signer:
            return
        now_h = int(time.time()) // 3600 * 3600
        for cs in self.coins.values():
            for h in (now_h - 3600, now_h):
                await self._fill_index(cs, h, tries=2)
        self.event("data", "Loaded recent index history: " + ", ".join(
            f"{c} {len(cs.buf.v)}s" for c, cs in self.coins.items()))

    async def _fill_index(self, cs: "CoinState", hour_ts: int, tries: int = 3) -> bool:
        """Fetch one hour of a coin's CF index (5 per second) from Kalshi's passthrough into its buffer."""
        base = self.cfg.kalshi_base.rstrip("/")
        url = base + "/cfbenchmarks/history/values"
        stamp = datetime.fromtimestamp(hour_ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        for i in range(tries):
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s:
                    async with s.get(url, params={"id": cs.index, "timespan": "HOUR", "timestamp": stamp},
                                     headers=self.signer.headers("GET", url)) as r:
                        if r.status != 200:
                            raise RuntimeError(f"HTTP {r.status}")
                        d = await r.json(content_type=None)
                for p in ((d or {}).get("data") or {}).get("payload") or []:
                    sec = int(p["time"]) // 1000
                    if sec not in cs.buf.v:
                        cs.buf.put(sec, float(p["value"]))
                return True
            except Exception as e:
                self.errors.append((time.time(), "index history", cs.coin))
                log.warning("%s index history %s failed (%s)", cs.index, stamp, e)
                await asyncio.sleep(3 * (i + 1))
        return False

    async def index_gap_loop(self) -> None:
        """Every minute, refill any coin whose last hour of index data has holes (after a restart,
        or when Kalshi rate-limited the first attempt)."""
        while True:
            await asyncio.sleep(60)
            if not self.signer:
                continue
            now = int(time.time())
            for cs in self.coins.values():
                if cs.buf.window(now) is not None and cs.buf.window(now, 3601) is not None:
                    continue
                for h in sorted({(now - 3600) // 3600 * 3600, now // 3600 * 3600}):
                    await self._fill_index(cs, h, tries=1)
                    await asyncio.sleep(1)

    async def second_loop(self) -> None:
        while True:
            await asyncio.sleep(1.0 - (time.time() % 1.0))
            try:
                self._tick_second()
            except Exception as e:
                log.exception("tick failed: %s", e)

    def _tick_second(self) -> None:
        sec = int(time.time())
        price, n = self.book.composite()
        if price is not None:
            self.con.execute("INSERT OR REPLACE INTO spot VALUES (?,?,?)", (sec, price, n))
        for cs in self.coins.values():
            b = self.stream.fresh_index(cs.index) if self.stream else None
            if b is not None:
                cs.buf.put(sec, b)
                self.con.execute("INSERT OR REPLACE INTO index_live VALUES (?,?,?,?)",
                                 (cs.coin, sec, b, self.stream.avg60(cs.index)))
            ref = b if b is not None else (price if cs.coin == "BTC" else None)
            if ref is not None:
                cs.vol.update(sec, ref)
        self.watchdog.check(time.time())
        try:
            self.futures.snap(sec, self.team_store)
            if sec % 60 == 0:
                self._team_minute(sec)
            if sec % 60 == 30:
                self.desk.grade(time.time())
                self.desk.load_models()
            if sec % 60 == 15:
                self.stamps.check()
        except Exception as e:
            log.warning("team recording failed: %s", e)
        self._evaluate(sec)
        self.con.commit()
        self.team_store.commit()

    def _team_minute(self, sec: int) -> None:
        """Once a minute every working bot files a report, so each can be graded against results later."""
        st = self.team_store
        self.watchdog.report(st)
        snap = self.futures.snapshot(self, float(sec))
        for c, row in snap["coins"].items():
            live = {k: v for k, v in row["sources"].items() if v}
            lead = next((v["lead30_bp"] for k in ("cf", "kf", "cs") if (v := live.get(k)) and v["lead30_bp"] is not None), None)
            st.report("price", c, "recording", lead, ", ".join(f"{k} {v['basis_bp']:+.1f}bp" for k, v in live.items()
                                                                 if v["basis_bp"] is not None))
        for c, cs in self.coins.items():
            w = self.windows.get(cs.current) if cs.current else None
            ev = self.news.near(w["open"], w["close"]) if w else None
            st.report("news", c, "event" if ev else "clear", self.news.counts(sec, c, 60), f"{ev[1]} near this window" if ev else "")

    # ------------------------------------------------------------ markets
    async def market_loop(self, k: Kalshi, cs: CoinState | None = None, delay: float = 0.0) -> None:
        """Find each coin's current window. Prices come from the live feed, so the market list is only
        fetched when a window is about to change (plus a slow refresh), and backs off on 429."""
        cs = cs or self.coins["BTC"]
        await asyncio.sleep(delay)
        backoff, last_fetch = 0.0, 0.0
        while True:
            now = time.time()
            cur = self.windows.get(cs.current) if cs.current else None
            if cs.format_ok and (cur is None or now >= cur["close"]):
                await self._synth_window(cs, now)            # switch windows on time, without waiting for Kalshi
                cur = self.windows.get(cs.current)
            confirmed = bool(cur and cur.get("confirmed"))
            need = (cur is None or now - last_fetch > 300 or cur.get("strike") is None
                    or (not confirmed and now - last_fetch > 20))
            if need and now >= backoff:
                try:
                    ms = await k.open_markets()
                    last_fetch = now
                    cs.kalshi_ok = True
                    named = [q for q in ms if q.get("close_ts")]
                    if named:                                  # can we name a window ourselves if Kalshi is busy?
                        cs.format_ok = all(self._guess_ticker(cs, q["close_ts"]) == q["ticker"] for q in named)
                    self.status.update(kalshi_ok=True, last_poll=now)
                    for q in ms:
                        if q["open_ts"] and q["close_ts"] and q["open_ts"] <= now + 2 < q["close_ts"]:
                            if q["ticker"] not in self.windows:
                                self.windows[q["ticker"]] = self._restore_window(q)
                            w = self.windows[q["ticker"]]
                            w["rest"], w["strike"], w["confirmed"] = q, q["strike"] or w.get("strike"), True
                            if w["strike"] is None:          # Kalshi's target = 60 s index average before the open
                                vals = [cs.buf.v[t] for t in range(int(q["open_ts"]) - 60, int(q["open_ts"])) if t in cs.buf.v]
                                if len(vals) >= 55:
                                    w["strike"] = round(sum(vals) / len(vals), 6)
                            cs.current = q["ticker"]
                    if self.stream:
                        await self.stream.watch({t for t, w in self.windows.items() if w["close"] > now})
                    for t in [t for t, w in self.windows.items() if w["close"] < now - 3600]:
                        del self.windows[t]
                except Exception as e:
                    self.status["kalshi_ok"] = False
                    cs.kalshi_ok = False
                    wait = 15 if "429" in str(e) else 5
                    backoff = time.time() + wait
                    self.errors.append((time.time(), "429" if "429" in str(e) else "error", cs.coin))
                    log.warning("%s market poll failed (retry in %ss): %s", cs.coin, wait, e)
            await asyncio.sleep(1)

    def _guess_ticker(self, cs: CoinState, close_ts: float) -> str:
        """Kalshi names a window by its close time in New York: KXBTC15M-26DEC031530-30."""
        dt = datetime.fromtimestamp(close_ts, ET)
        return f"{cs.series}-{dt.strftime('%y%b%d%H%M').upper()}-{dt.strftime('%M')}"

    async def _synth_window(self, cs: CoinState, now: float) -> None:
        """Kalshi's market list is rate-limited: start the new window from its predictable name and
        the live feed, and let the next successful poll fill in the details."""
        close = (int(now) // 900 + 1) * 900
        tk = self._guess_ticker(cs, close)
        if tk in self.windows:
            cs.current = tk
            return
        q = {"ticker": tk, "open_ts": close - 900, "close_ts": close, "strike": None, "yes_bid": None, "yes_ask": None,
             "no_bid": None, "no_ask": None, "status": "active", "result": None}
        w = self._restore_window(q)
        vals = [cs.buf.v[t] for t in range(close - 960, close - 900) if t in cs.buf.v]
        if len(vals) >= 55:
            w["strike"] = round(sum(vals) / len(vals), 6)
        self.windows[tk] = w
        cs.current = tk
        if self.stream:
            await self.stream.watch({tk})
        log.info("%s: started %s", cs.coin, tk)

    def _restore_window(self, q: dict) -> dict:
        """A window seen for the first time in this run: pick up anything already recorded for it,
        so a restart never places a second order or bet on the same window."""
        tk = q["ticker"]
        w = {"ticker": tk, "coin": coin_of(tk), "open": q["open_ts"], "close": q["close_ts"], "series": [], "rest": q}
        mo = self.con.execute("SELECT * FROM maker_orders WHERE ticker=? AND status!='void' ORDER BY id DESC LIMIT 1", (tk,)).fetchone()
        if mo:
            w["maker"] = {"id": mo["id"], "side": mo["side"], "price": mo["price"], "status": mo["status"],
                          "checked": time.time(), "ts": mo["ts"], "fill_ts": mo["fill_ts"],
                          "priced": mo["priced_ts"] or mo["ts"], "replaced": mo["replaced"] or 0,
                          "first_price": mo["first_price"] or mo["price"]}
        w["entries"] = [{"ts": r["ts"], "side": r["side"], "price": r["price"], "n": r["contracts"], "edge": r["edge"]}
                        for r in self.con.execute("SELECT * FROM paper_trades WHERE ticker=? ORDER BY ts", (tk,))]
        if self.con.execute("SELECT 1 FROM calls WHERE ticker=?", (tk,)).fetchone():
            w["called"] = True
        if self.con.execute("SELECT 1 FROM forward_trades WHERE ticker=?", (tk,)).fetchone():
            w["fwd_done"] = True
        return w

    async def orderbook_loop(self) -> None:
        base = self.cfg.kalshi_base.rstrip("/")
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as s:
            while True:
                tk = self.coin(self.status.get("live_coin", "BTC")).current
                if tk and time.time() - self.status.get("live_viewed", 0) < 10:   # only while the Live page is open
                    try:
                        async with s.get(f"{base}/markets/{tk}/orderbook", params={"depth": 8}) as r:
                            d = await r.json(content_type=None)
                        ob = (d or {}).get("orderbook_fp") or (d or {}).get("orderbook") or {}

                        def side(name):
                            lv = ob.get(f"{name}_dollars") or ob.get(name) or []
                            out = []
                            for px, q in lv:
                                px = float(px)
                                out.append([px / 100 if px > 1 else px, float(q)])
                            return sorted(out, key=lambda x: -x[0])[:8]
                        self.orderbook = {"ticker": tk, "ts": time.time(), "yes": side("yes"), "no": side("no")}
                    except Exception as e:
                        log.debug("orderbook failed: %s", e)
                await asyncio.sleep(4)

    # ------------------------------------------------------------ the decision, every second
    def _evaluate(self, sec: int) -> None:
        now = float(sec)
        for tk, w in list(self.windows.items()):
            if not (w["open"] <= now < w["close"]):
                continue
            q = dict(w["rest"])
            live = self.stream.fresh_quote(tk) if self.stream else None
            if live and live["yes_bid"] is not None and live["yes_ask"] is not None:
                q.update(yes_bid=live["yes_bid"], yes_ask=live["yes_ask"],
                         no_bid=round(1 - live["yes_ask"], 4), no_ask=round(1 - live["yes_bid"], 4))
            cs = self.coin(w.get("coin") or tk)
            K = w.get("strike")
            S = cs.buf.at(sec) or (self.book.composite()[0] if cs.coin == "BTC" else None)
            bid, ask = q.get("yes_bid"), q.get("yes_ask")
            if K is None or S is None or bid is None or ask is None or not (0 < bid < ask < 1):
                continue
            tau = w["close"] - now
            px = cs.buf.window(sec)
            mid_prev = None
            for t0, *_rest in reversed(w["series"]):
                if t0 <= now - 60:
                    mid_prev = (_rest[1] + _rest[2]) / 2
                    break
            f = None
            if px is not None:
                dt = datetime.fromtimestamp(now, ET)
                lead = self.coins.get("ETH" if cs.coin == "BTC" else "BTC")
                f = compute_features(px, K, tau, now, bid, ask, mid_prev, dt.hour, dt.weekday(),
                                     px_long=cs.buf.window(sec, 3601), lead=lead.buf.window(sec) if lead else None)
                p = cs.predictor.prob(f)
            else:
                p = p_up(S, K, tau, cs.vol.sigma, self.cfg.settle_average_seconds)
            w["series"].append((now, S, bid, ask, p))
            w["last"] = {"S": S, "K": K, "tau": tau, "p": p, "bid": bid, "ask": ask, "f": f}
            self.con.execute("INSERT OR REPLACE INTO quotes VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                             (now, tk, w["open"], w["close"], K, bid, ask, q.get("no_bid"), q.get("no_ask"),
                              S, f["sig"] if f else cs.vol.sigma, p))
            secs_in = now - w["open"]
            minute = int(secs_in // 60)
            if minute >= 1 and secs_in - minute * 60 < 1.0:
                self.con.execute("INSERT OR IGNORE INTO snaps VALUES (?,?,?,?,?,?,?,?,?)",
                                 (tk, minute, now, S, K, f["sig"] if f else cs.vol.sigma, p, bid, ask))
                try:
                    self.desk.on_minute(w, f, p, now, minute)
                except Exception as e:
                    log.warning("team answers failed on %s: %s", tk, e)
            if minute >= self.cfg.call_minute and not w.get("called"):
                w["called"] = True
                self.con.execute("INSERT OR IGNORE INTO calls (ticker,open_ts,close_ts,strike,call_ts,minute,p_model,"
                                 "p_market,call) VALUES (?,?,?,?,?,?,?,?,?)",
                                 (tk, w["open"], w["close"], K, now, minute, p, (bid + ask) / 2, "yes" if p >= 0.5 else "no"))
            self._maybe_bet(w, q, f, p, now, secs_in)
            self._forward(w, q, f, p, now, secs_in)
            self._maker(w, q, f, p, now, secs_in)

    def _maybe_bet(self, w, q, f, p, now, secs_in) -> None:
        cfg, rules = self.cfg, self.rules(w.get("coin", "BTC"))
        if cfg.decide_each_minute:
            # one look per minute, at the first second of each minute (the way the rules were tested): looking every
            # second bets on momentary blips in the quote that the trade tape often shows never traded (Dec 8 audit)
            minute_now = int(secs_in // 60)
            if w.get("look_minute") == minute_now:
                return                               # already decided this minute; keep the decision shown
            w["look_minute"] = minute_now
        w["decision"] = None
        if cfg.mode == "paused":
            w["decision"] = "Paused"
            return
        held = self.watchdog.blocks(w.get("coin", "BTC"))
        if held:
            w["decision"] = f"Held back by the data watchdog: {held}"
            return
        aside = self._news_aside(w)
        if aside:
            w["decision"] = f"Standing aside: {aside} (news bot)"
            if not w.get("aside_logged"):
                w["aside_logged"] = True
                self.event("skip", f"{w['ticker']}: standing aside, {aside}")
            return
        if f is None:
            w["decision"] = "Loading 15 minutes of index history"
            return
        if not self._trained(w):
            w["decision"] = "Collecting data until this coin's model is trained"
            return
        self.state.roll(now)
        if not (rules["entry_min_secs_in"] <= secs_in <= rules["entry_max_secs_in"]):
            w["decision"] = (f"Waiting for the entry window ({int(rules['entry_min_secs_in']//60)}–"
                             f"{int(rules['entry_max_secs_in']//60)} min)")
            return
        hour = datetime.fromtimestamp(now, ET).hour
        if not (cfg.trade_hours_et[0] <= hour < cfg.trade_hours_et[1]):
            w["decision"] = "Outside your trading hours"
            return
        if self.state.realized_pnl <= -abs(cfg.daily_loss_limit_dollars):
            w["decision"] = "Daily loss limit reached"
            return
        if self.state.bets_by_ticker.get(w["ticker"], 0) >= cfg.max_bets_per_window:
            w["decision"] = "Already bet this window"
            return
        best = None
        for side, price, prob in (("yes", q["yes_ask"], p), ("no", q["no_ask"], 1 - p)):
            if price is None or not (rules["min_price"] <= price <= rules["max_price"]):
                continue
            n = int(cfg.stake_dollars // price)
            if n < 1:
                continue
            fee = kalshi_fee(n, price)
            edge = prob - price - fee / n
            if best is None or edge > best[3]:
                best = (side, price, n, edge, fee, prob)
        if not best:
            w["decision"] = "Prices outside your range"
            return
        side, price, n, edge, fee, prob = best
        w["edge"] = edge
        if edge < rules["min_edge"]:
            w["decision"] = f"No edge: best is {edge*100:+.1f} pts, need {rules['min_edge']*100:.0f}"
            return
        mom = f["mom60"]
        ctx = dict(f, mom_against=-mom if side == "yes" else mom)
        why = self.coin(w["ticker"]).predictor.blocked_by(ctx, side, price)
        if why:
            w["decision"] = f"Skipped: {why}"
            if not w.get("skip_logged"):
                w["skip_logged"] = True
                self.event("skip", f"{w['ticker']}: {why} (edge {edge*100:+.1f} pts)")
            return
        held = self._risk_blocks(w, side)
        if held:
            w["decision"] = f"Risk manager: {held}"
            if not w.get("risk_logged"):
                w["risk_logged"] = True
                self.risk_held.append((now, w["ticker"], side))
                self.event("skip", f"{w['ticker']}: risk manager held it back, {held}")
            return
        self.state.bets_by_ticker[w["ticker"]] = self.state.bets_by_ticker.get(w["ticker"], 0) + 1
        feats = {k: (round(v, 6) if isinstance(v, float) else v) for k, v in f.items()}
        self.con.execute(
            "INSERT INTO paper_trades (ts,ticker,side,price,contracts,fee,p_model,edge,secs_in,mode,minute,strike,spot,features,stamp)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (now, w["ticker"], side, price, n, fee, prob, edge, secs_in, cfg.mode, int(secs_in // 60),
             f["K"], f["S"], json.dumps(feats), self.stamps.stamp))
        self.con.execute("UPDATE calls SET bet_side=? WHERE ticker=?", (side, w["ticker"]))
        w.setdefault("entries", []).append({"ts": now, "side": side, "price": price, "n": n, "edge": edge})
        w["decision"] = f"Bet {'UP' if side == 'yes' else 'DOWN'} at {price*100:.0f}¢"
        self.event("bet", f"{'UP' if side == 'yes' else 'DOWN'} x{n} @ {price*100:.0f}¢ on {w['ticker']} "
                          f"(model {prob*100:.1f}%, edge {edge*100:+.1f} pts)")
        if self.live and cfg.live_strategy == "taker" and self._live_ok(w):
            asyncio.get_event_loop().create_task(self._place_live(w["ticker"], side, price, prob))

    # ------------------------------------------------------------ resting-order (maker) paper strategy
    def _maker(self, w, q, f, p, now, secs_in) -> None:
        cfg = self.cfg
        tk = w["ticker"]
        o = w.get("maker")
        if o and o["status"] == "resting":
            trades = (self.stream.trades.get(tk, {}) if self.stream else {})
            for sec in range(int(o["checked"]) + 1, int(now) + 1):
                x = trades.get(sec)
                if x and ((o["side"] == "yes" and x[1] is not None and x[1] < o["price"]) or
                          (o["side"] == "no" and x[0] is not None and x[0] > 1 - o["price"])):
                    o["status"], o["fill_ts"] = "filled", sec
                    self.con.execute("UPDATE maker_orders SET status='filled', fill_ts=? WHERE id=?", (sec, o["id"]))
                    self.event("fill", f"Resting {'UP' if o['side'] == 'yes' else 'DOWN'} bid filled at {o['price']*100:.0f}¢ on {tk} (no fee)")
                    break
            o["checked"] = now
            if o["status"] == "resting" and now >= w["close"] - 60:
                o["status"] = "cancelled"
                self.con.execute("UPDATE maker_orders SET status='cancelled' WHERE id=?", (o["id"],))
            elif o["status"] == "resting" and cfg.maker_reprice and f is not None:
                self._reprice(w, o, q, p, now)
            return
        if o or not cfg.maker_enabled or cfg.mode == "paused" or f is None or not self._trained(w):
            return
        if self.watchdog.blocks(w.get("coin", "BTC")) or self._news_aside(w):
            return
        minute = int(secs_in // 60)
        if not (cfg.maker_min_minute <= minute <= cfg.maker_max_minute):
            return
        side_yes = p >= 0.5
        prob = p if side_yes else 1 - p
        best_buy = q["yes_bid"] if side_yes else round(1 - q["yes_ask"], 4)
        best_sell = q["yes_ask"] if side_yes else round(1 - q["yes_bid"], 4)
        price = min(math.floor((prob - cfg.maker_edge) * 100) / 100, round(best_sell - 0.01, 2))
        if price < 0.05 or prob - price < cfg.maker_edge:
            return
        n = int(cfg.maker_stake_dollars // price)
        feats = {k: (round(v, 6) if isinstance(v, float) else v) for k, v in f.items()}
        cur = self.con.execute(
            "INSERT INTO maker_orders (ts,ticker,side,price,contracts,prob,edge,minute,status,close_ts,features,"
            "replaced,first_price,priced_ts,stamp) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (now, tk, "yes" if side_yes else "no", price, n, prob, prob - price, minute, "resting", w["close"],
             json.dumps(feats), 0, price, now, self.stamps.stamp))
        w["maker"] = {"id": cur.lastrowid, "side": "yes" if side_yes else "no", "price": price, "status": "resting",
                      "checked": now, "ts": now, "best_buy": best_buy, "priced": now, "replaced": 0, "first_price": price}
        self.event("rest", f"Resting {'UP' if side_yes else 'DOWN'} bid at {price*100:.0f}¢ on {tk} "
                           f"(fair {prob*100:.0f}%, best bid {best_buy*100:.0f}¢)")
        if self.live and cfg.live_strategy == "resting" and self._live_ok(w):
            asyncio.get_event_loop().create_task(self._place_resting_live(w["maker"], tk, "yes" if side_yes else "no",
                                                                          price, prob, w["close"]))

    def _forward(self, w, q, f, p, now, secs_in) -> None:
        """Forward test: paper-trade the learner's current best rule exactly as written (its minutes,
        price range and minimum edge), whatever the verdict, so the backtest can be checked on new windows."""
        if w.get("fwd_done") or f is None or self.cfg.mode == "paused" or not self._trained(w):
            return
        if self.watchdog.blocks(w.get("coin", "BTC")) or self._news_aside(w):
            return
        spec = self.coin(w["ticker"]).predictor.spec
        st = spec.get("strategy")
        if not st or not (st["entry_min_secs_in"] <= secs_in <= st["entry_max_secs_in"]):
            return
        best = None
        for side, price, prob in (("yes", q["yes_ask"], p), ("no", q["no_ask"], 1 - p)):
            if price is None or not (st["min_price"] <= price <= st["max_price"]):
                continue
            n = int(10.0 // price)
            if n < 1:
                continue
            fee = kalshi_fee(n, price)
            edge = prob - price - fee / n
            if best is None or edge > best[3]:
                best = (side, price, n, edge, fee, prob)
        if not best or best[3] < st["min_edge"]:
            return
        side, price, n, edge, fee, prob = best
        w["fwd_done"] = True
        self.con.execute("INSERT INTO forward_trades (ts,ticker,side,price,contracts,fee,p_model,edge,minute,rule,version,stamp) "
                         "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (now, w["ticker"], side, price, n, fee, prob, edge,
                                                              int(secs_in // 60), json.dumps(st), spec.get("version"),
                                                              self.stamps.stamp))

    def _live_ok(self, w) -> bool:
        """Real money only for coins you allowed and, unless you turned the guard off, only once the
        learner's verdict for that coin is at least "Promising, not proven"."""
        cfg = self.cfg
        if w.get("coin", "BTC") not in (cfg.live_coins or ["BTC"]):
            return False
        if cfg.live_requires_edge:
            v = self.coin(w["ticker"]).predictor.spec.get("verdict")
            if v not in ("Edge looks real", "Promising, not proven"):
                if not w.get("live_skip_logged"):
                    w["live_skip_logged"] = True
                    self.event("skip", f"Real money held back on {w['ticker']}: verdict is \"{v or 'not trained'}\"")
                return False
            why = (self._audit_blocks(w.get("coin", "BTC")) or self._gate_blocks(w.get("coin", "BTC"))
                   or self._loss_streak_blocks())
            if why:
                if not w.get("live_skip_logged"):
                    w["live_skip_logged"] = True
                    self.event("skip", f"Real money held back on {w['ticker']} by the auditor: {why}")
                return False
        return True

    def _news_aside(self, w) -> str | None:
        """News bot's veto: the scheduled release this window is near, if standing aside is switched on."""
        if not getattr(self.cfg, "news_stand_aside", False):
            return None
        ev = self.news.near(w["open"], w["close"])
        return f"{ev[1]} at {datetime.fromtimestamp(ev[0], ET):%-I:%M %p}" if ev else None

    def _risk_blocks(self, w, side: str) -> str | None:
        """Risk manager: the five coins move together, so same-direction bets in one 15-minute window are
        close to one big bet. At most max_same_direction_per_window of them (Bunji's bets and real money)."""
        cap = getattr(self.cfg, "max_same_direction_per_window", 0) or 0
        if cap <= 0:
            return None
        same = sum(1 for x in self.windows.values()
                   if x["close"] == w["close"] and x is not w and any(e["side"] == side for e in x.get("entries", [])))
        if same >= cap:
            return f"already {same} {'Up' if side == 'yes' else 'Down'} bets this window (limit {cap})"
        return None

    def _loss_streak_blocks(self) -> str | None:
        """Real money pauses for the rest of the day after live_loss_streak_halt losses in a row."""
        n = getattr(self.cfg, "live_loss_streak_halt", 0) or 0
        if n <= 0:
            return None
        start = datetime.now(ET).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        try:
            last = [r[0] for r in self.con.execute("SELECT pnl FROM live_orders WHERE pnl IS NOT NULL AND ts >= ? "
                                                   "ORDER BY ts DESC LIMIT ?", (start, n))]
        except Exception:
            return None
        return f"{n} real-money losses in a row today" if len(last) == n and all(p < 0 for p in last) else None

    def _gate_blocks(self, coin: str) -> str | None:
        """The written-down decision rule: real money only for a coin whose forward-test gate reads Pass."""
        from pathlib import Path
        if not getattr(self.cfg, "live_requires_gate", True) or self.cfg.db_path == ":memory:":
            return None
        p = Path(self.cfg.db_path).with_name("gate.json")
        try:
            g = json.loads(p.read_text())["coins"].get(coin) or {}
        except (OSError, ValueError, KeyError):
            return "the decision gate has not been checked yet"
        return None if g.get("verdict") == "pass" else f"decision gate reads {g.get('verdict', 'unknown')}: {g.get('why', '')}"

    def _audit_blocks(self, coin: str) -> str | None:
        """The auditor can hold real money back for a coin (never the other way round)."""
        from pathlib import Path
        if self.cfg.db_path == ":memory:":
            return None
        p = Path(self.cfg.db_path).with_name(f"audit_{coin}.json")
        try:
            st = p.stat().st_mtime
            if self._audits.get(coin, (None,))[0] != st:
                self._audits[coin] = (st, json.loads(p.read_text()))
            a = self._audits[coin][1]
        except (OSError, ValueError, AttributeError):
            return None
        return a.get("line") if a.get("status") in ("not_shown", "check_data") else None

    def _trained(self, w) -> bool:
        """A coin trades (on paper) only once the learner has fitted and checked a model for it."""
        spec = self.coin(w["ticker"]).predictor.spec
        return spec.get("version") not in (None, "built-in")

    def _reprice(self, w, o, q, p, now) -> None:
        """Keep a resting bid near fair value minus the edge as Bunji's probability moves: lower it
        once its edge has thinned by a point (so a stale bid isn't picked off), raise it when fair value
        has risen 2c+, and pull it once no bid would keep the minimum edge."""
        cfg = self.cfg
        if now - o.get("priced", o["ts"]) < cfg.maker_reprice_secs:
            return
        yes = o["side"] == "yes"
        prob = p if yes else 1 - p
        best_sell = q["yes_ask"] if yes else round(1 - q["yes_bid"], 4)
        target = min(math.floor((prob - cfg.maker_edge) * 100) / 100, round(best_sell - 0.01, 2))
        edge_now = prob - o["price"]
        lower = edge_now < cfg.maker_edge - 0.01 or target <= o["price"] - 0.02     # edge is thinning
        raise_ = target >= o["price"] + 0.02                                           # fair value moved up
        if not lower and not raise_:
            return                                       # still fine where it is
        if target < 0.05 or prob - target < cfg.maker_keep_edge:
            o["status"] = "pulled"
            self.con.execute("UPDATE maker_orders SET status='pulled', priced_ts=? WHERE id=?", (now, o["id"]))
            self.event("pull", f"Pulled resting {'UP' if yes else 'DOWN'} bid on {w['ticker']}: fair value fell to "
                               f"{prob*100:.0f}% (bid was {o['price']*100:.0f}¢)")
            if self.live and o.get("live_id"):
                asyncio.get_event_loop().create_task(self._cancel_live(o))
            return
        if abs(target - o["price"]) < 0.005:
            o["priced"] = now
            return
        old = o["price"]
        o["price"], o["priced"], o["replaced"] = round(target, 2), now, o.get("replaced", 0) + 1
        n = int(cfg.maker_stake_dollars // o["price"])
        self.con.execute("UPDATE maker_orders SET price=?, contracts=?, prob=?, edge=?, replaced=?, priced_ts=? WHERE id=?",
                         (o["price"], n, prob, prob - o["price"], o["replaced"], now, o["id"]))
        log.info("reprice %s %s %.2f -> %.2f (fair %.3f)", w["ticker"], o["side"], old, o["price"], prob)
        if self.live and o.get("live_id"):
            asyncio.get_event_loop().create_task(self._amend_live(o, w["ticker"], o["price"]))

    def pull_resting(self, w, o, now, why) -> None:
        """Take a resting bid down (paper, and the real order if there is one)."""
        o["status"] = "pulled"
        self.con.execute("UPDATE maker_orders SET status='pulled', priced_ts=? WHERE id=?", (now, o["id"]))
        self.event("pull", f"Pulled resting {'UP' if o['side'] == 'yes' else 'DOWN'} bid on {w['ticker']}: {why}")
        if self.live and o.get("live_id"):
            asyncio.get_event_loop().create_task(self._cancel_live(o))

    async def _cancel_live(self, o):
        try:
            if not await self.live.cancel(o["live_id"], o.get("live_ticker")):
                self.event("error", f"could not cancel real order {o['live_id']} on {o.get('live_ticker')}")
        except Exception as e:
            self.event("error", f"live cancel failed: {e}")

    async def _amend_live(self, o, tk, price):
        try:
            await self.live.amend(o["live_id"], tk, o["side"], price)
        except Exception as e:
            self.event("error", f"live amend failed: {e}")

    async def _place_resting_live(self, o, tk, side, price, prob, close_ts):
        try:
            oid = await self.live.place_resting(tk, side, price, prob, close_ts)
            if oid:
                o["live_id"], o["live_ticker"] = oid, tk
                if o.get("price") != price and o.get("status") == "resting":      # paper bid moved while we waited
                    await self.live.amend(oid, tk, side, o["price"])
        except Exception as e:
            self.event("error", f"live resting order failed: {e}")

    async def live_poll_loop(self) -> None:
        while True:
            await asyncio.sleep(5)
            if self.live:
                try:
                    await self.live.poll()
                except Exception as e:
                    log.warning("live poll failed: %s", e)

    async def _place_live(self, tk, side, price, prob):
        try:
            await self.live.place(tk, side, price, prob)
        except Exception as e:
            self.event("error", f"live order failed: {e}")

    # ------------------------------------------------------------ settlement + post-mortems
    async def settle_loop(self, k: Kalshi) -> None:
        while True:
            await asyncio.sleep(20)
            try:
                await self._settle(k)
            except Exception as e:
                log.warning("settle failed: %s", e)

    async def _settle(self, k: Kalshi) -> None:
        now = time.time()
        pending = self.con.execute(
            "SELECT ticker, MAX(close_ts) c FROM quotes WHERE close_ts < ? AND ticker NOT IN (SELECT ticker FROM results) "
            "GROUP BY ticker ORDER BY c DESC LIMIT 20", (now - 15,)).fetchall()
        for row in pending:
            m = await k.market(row["ticker"])
            if m["result"] not in ("yes", "no"):
                continue
            res = m["result"]
            self.con.execute("INSERT OR REPLACE INTO results VALUES (?,?,?,?)", (row["ticker"], m["close_ts"], res, m["strike"]))
            c = self.con.execute("SELECT call, p_market FROM calls WHERE ticker=?", (row["ticker"],)).fetchone()
            if c:
                self.con.execute("UPDATE calls SET result=?, correct=?, market_correct=? WHERE ticker=?",
                                 (res, int(c["call"] == res), int((c["p_market"] >= 0.5) == (res == "yes")), row["ticker"]))
            if self.live:
                self.live.settle(row["ticker"], res)
            for mo in self.con.execute("SELECT * FROM maker_orders WHERE ticker=? AND status='filled' AND result IS NULL",
                                       (row["ticker"],)).fetchall():
                won = (mo["side"] == "yes") == (res == "yes")
                pnl = round(mo["contracts"] * (1 - mo["price"]) if won else -mo["contracts"] * mo["price"], 2)
                text, tags = self.post_mortem({"ts": mo["fill_ts"], "ticker": mo["ticker"], "side": mo["side"], "price": mo["price"],
                                               "p_model": mo["prob"] if mo["side"] == "yes" else 1 - mo["prob"],
                                               "features": mo["features"]}, res, m)
                self.con.execute("UPDATE maker_orders SET result=?, pnl=?, diagnosis=?, tags=? WHERE id=?",
                                 (res, pnl, text, json.dumps(tags), mo["id"]))
                self.event("win" if pnl > 0 else "loss", f"Resting order on {row['ticker']}: {pnl:+.2f}")
            for t in self.con.execute("SELECT * FROM forward_trades WHERE ticker=? AND result IS NULL", (row["ticker"],)).fetchall():
                self.con.execute("UPDATE forward_trades SET result=?, pnl=?, settled_ts=? WHERE id=?",
                                 (res, settle_pnl(t["side"], t["price"], t["contracts"], t["fee"], res), now, t["id"]))
            self._save_trades(row["ticker"])
            for t in self.con.execute("SELECT * FROM paper_trades WHERE ticker=? AND result IS NULL", (row["ticker"],)).fetchall():
                pnl = settle_pnl(t["side"], t["price"], t["contracts"], t["fee"], res)
                text, tags = self.post_mortem(dict(t), res, m)
                self.con.execute("UPDATE paper_trades SET result=?, pnl=?, settled_ts=?, diagnosis=?, tags=? WHERE id=?",
                                 (res, pnl, now, text, json.dumps(tags), t["id"]))
                self.state.roll(now)
                self.state.realized_pnl += pnl
                self.event("win" if pnl > 0 else "loss",
                           f"{row['ticker']} settled {'UP' if res == 'yes' else 'DOWN'}: {pnl:+.2f}" + ("" if pnl > 0 else f" — {text}"))
        self.con.commit()

    def _save_trades(self, tk: str) -> None:
        """Keep the live per-second trade record for research (same format as the history download)."""
        tr = (self.stream.trades.pop(tk, None) if self.stream else None)
        if not tr:
            return
        try:
            import sqlite3
            c = sqlite3.connect("data/tsec.sqlite", timeout=30)
            c.executescript("CREATE TABLE IF NOT EXISTS tsec (ticker TEXT, ts INTEGER, buy_min REAL, buy_max REAL, buy_vol REAL,"
                            " sell_min REAL, sell_max REAL, sell_vol REAL, PRIMARY KEY (ticker, ts));"
                            "CREATE TABLE IF NOT EXISTS tsec_done (ticker TEXT PRIMARY KEY, n INTEGER);")
            c.executemany("INSERT OR IGNORE INTO tsec VALUES (?,?,?,?,?,?,?,?)",
                          [(tk, sec, None, a[0], a[2], a[1], None, a[3]) for sec, a in tr.items()])
            c.execute("INSERT OR IGNORE INTO tsec_done VALUES (?,?)", (tk, len(tr)))
            c.commit()
            c.close()
        except Exception as e:
            log.warning("saving trades failed: %s", e)

    def post_mortem(self, t: dict, res: str, m: dict) -> tuple[str, list]:
        """Explain a settled bet in plain words, with tags the learner can count."""
        try:
            f = json.loads(t.get("features") or "{}")
        except Exception:
            f = {}
        side_yes = t["side"] == "yes"
        won = (res == "yes") == side_yes
        tags, notes = [], []
        if not f:
            return ("Won" if won else "Lost"), tags
        cs = self.coin(t.get("ticker") or "BTC")
        name = cs.coin
        K, S, sig, tau = f["K"], f["S"], f["sig"], f["tau"]
        gap = S - K
        if f.get("absz", 9) < 0.35:
            tags.append("coin_flip")
            notes.append(f"{name} was only {money(name, abs(gap))} from the target at entry, close to a coin flip")
        if t["price"] < 0.5:
            tags.append("underdog")
        if t["price"] > 0.75:
            tags.append("expensive")
        mom_against = (-f.get("mom60", 0)) if side_yes else f.get("mom60", 0)
        if mom_against > 1:
            tags.append("momentum_against")
            notes.append(f"{name} was already moving against the bet")
        if f.get("vol_ratio", 1) > 1.4:
            tags.append("volatile")
            notes.append("volatility had just jumped")
        close = int(m.get("close_ts") or 0)
        after = [cs.buf.at(s) for s in range(int(t["ts"]), close + 1, 10)] if close else []
        after = [a for a in after if a]
        if len(after) > 5:
            rv = float(np.std(np.diff(np.log(after)))) / math.sqrt(10)
            if rv > 1.5 * sig:
                tags.append("vol_spike_after")
                notes.append(f"volatility after entry ran {rv/sig:.1f}x the estimate")
            last_min = cs.buf.at(close - 60)
            if last_min and (last_min >= K) != (res == "yes"):
                tags.append("decided_in_final_minute")
                notes.append("the result flipped during the final averaging minute")
        on_side = (S >= K) == side_yes
        if not won and on_side and f.get("absz", 0) > 0.5:
            tags.append("late_reversal")
            notes.append(f"{name} was {money(name, abs(gap))} on our side with {int(tau//60)} min left, then reversed")
        settle = m.get("expiration_value") if isinstance(m, dict) else None
        head = (f"{'Won' if won else 'Lost'}: bet {'UP' if side_yes else 'DOWN'} at {t['price']*100:.0f}¢ "
                f"with {int(tau//60)}:{int(tau%60):02d} left, Bunji gave {'UP' if side_yes else 'DOWN'} "
                f"{(t['p_model'] if side_yes else 1 - t['p_model'])*100:.0f}%")
        if not notes:
            notes.append("no warning signs at entry; normal variance" if not won else "played out as expected")
        body = "; ".join(notes)
        return head + ". " + body[:1].upper() + body[1:] + ".", tags

    # ------------------------------------------------------------ account + learning
    async def account_loop(self) -> None:
        if not self.signer:
            return
        base = self.cfg.kalshi_base.rstrip("/")
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
            while True:
                acct = {}
                for key, path, params in (("balance", "/portfolio/balance", {}),
                                          ("positions", "/portfolio/positions", {"limit": 50}),
                                          ("fills", "/portfolio/fills", {"limit": 50})):
                    url = base + path
                    try:
                        async with s.get(url, params=params, headers=self.signer.headers("GET", url)) as r:
                            acct[key] = await r.json(content_type=None) if r.status == 200 else {"error": r.status}
                    except Exception as e:
                        acct[key] = {"error": str(e)}
                acct["ts"] = time.time()
                self.account = acct
                await asyncio.sleep(60)

    async def incentives_loop(self) -> None:
        """Every 6 hours, check whether Kalshi pays liquidity or volume rewards on these markets: rewards
        for resting orders would add directly to the resting-order strategy's return."""
        base = self.cfg.kalshi_base.rstrip("/")
        series = {cs.series for cs in self.coins.values()}
        await asyncio.sleep(90)
        while True:
            found, n, cursor = [], 0, ""
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as s:
                    for _ in range(10):
                        params = {"limit": 100, **({"cursor": cursor} if cursor else {})}
                        async with s.get(base + "/incentive_programs", params=params) as r:
                            if r.status != 200:
                                break
                            d = await r.json(content_type=None)
                        progs = d.get("incentive_programs") or []
                        n += len(progs)
                        for pr in progs:
                            txt = json.dumps(pr)
                            hit = [x for x in series if x in txt]
                            if hit:
                                found.append({"series": hit, "program": {k: pr.get(k) for k in list(pr)[:12]}})
                        cursor = d.get("cursor") or ""
                        if not cursor or not progs:
                            break
                        await asyncio.sleep(1)
                self.incentives = {"ts": time.time(), "checked": n, "matches": found}
                if found:
                    self.event("data", f"Kalshi is paying rewards on {', '.join(sorted({x for f in found for x in f['series']}))}")
            except Exception as e:
                log.warning("incentive check failed: %s", e)
            await asyncio.sleep(6 * 3600)

    async def learn_loop(self) -> None:
        from pathlib import Path
        from . import history, learner
        flag = Path("data/retrain.flag")
        grown: dict = {}
        logf = lambda *a: log.info(" ".join(map(str, a)))
        while True:
            rep = paths("BTC")["learn"]
            due = (not rep.exists()) or (time.time() - rep.stat().st_mtime > self.cfg.learn_every_hours * 3600)
            if flag.exists():
                due = True
                try:
                    flag.unlink()
                except OSError:
                    pass
            if not due:
                due = any([self._history_grew(c, grown) for c in self.coins])
            if due or self.status.get("learn_now"):
                self.status.update(learning=True, learn_now=False)
                # per-second data older than 3 weeks is no longer deleted here: the nightly "archive" job moves it
                # into compressed daily files (data/archive/) so it can still be used for tests and training
                self.event("learn", "Updating history and retraining " + ", ".join(self.coins))
                for c in self.coins:
                    if c != "BTC" and not paths(c)["hist"].exists():
                        continue                                 # waits for that coin's first download
                    try:
                        await history.main(2, coin=c)
                    except Exception as e:
                        log.warning("%s history update failed: %s", c, e)
                for c, cs in self.coins.items():
                    hp = paths(c)["hist"]
                    if not hp.exists():
                        continue
                    try:
                        r = await self._run_job("learner", c)          # separate process: no lag in the live loop
                        if r.get("skipped"):
                            self.event("learn", f"{c}: {r['skipped']}")
                            continue
                        cs.predictor.reload()
                        self.event("learn", f"{c}: retrained on {r['data']['windows']} windows. Champion: {r['champion']}. "
                                            f"Verdict: {r['verdict']}. Watch-outs: {len(r['watchouts'])}")
                        if r.get("audit"):
                            self.event("audit", f"{c}: {r['audit']['line']}")
                    except Exception as e:
                        log.exception("learning failed")
                        self.event("error", f"{c} learning failed: {e}")
                    try:
                        mk = await self._run_job("maker", c)
                        if mk and mk.get("windows"):
                            self.event("learn", f"{c} resting-order research: " + mk["summary"])
                    except Exception as e:
                        log.warning("%s maker research failed: %s", c, e)
                try:
                    pr = await self._run_job("pooled", "ALL")
                    if pr.get("summary"):
                        self.event("learn", "All-coins model: " + pr["summary"])
                except Exception as e:
                    log.warning("pooled model failed: %s", e)
                self.status["learning"] = False
            await asyncio.sleep(60)

    async def _run_job(self, module: str, coin: str) -> dict:
        """Run the learner or the resting-order research for one coin in its own Python process,
        then read the report it wrote."""
        import sys
        args = ["--coin", coin] if module not in ("pooled", "losses", "event_test", "team_learn", "gate", "lagstudy", "archive",
                                                  "replay", "fillcheck", "ndx", "slowscan") and coin != "ALL" else []
        proc = await asyncio.create_subprocess_exec(sys.executable, "-m", f"btc15bot.{module}", *args,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out, _ = await proc.communicate()
        for line in (out or b"").decode(errors="replace").splitlines()[-6:]:
            log.info("%s %s: %s", module, coin, line[:300])
        if proc.returncode != 0:
            raise RuntimeError(f"{module} exited with code {proc.returncode}")
        from pathlib import Path
        fixed = {"pooled": "data/pooled_report.json", "losses": "data/loss_report.json", "event_test": "data/event_test.json",
                 "auditor": f"data/audit_{coin}.json", "team_learn": "data/team_learn.json", "gate": "data/gate.json",
                 "lagstudy": "data/lag_study.json", "archive": "data/data_report.json", "replay": "data/replay_report.json",
                 "fillcheck": "data/fill_report.json", "ndx": "data/ndx_report.json",
                 "slowscan": "data/slowscan_report.json"}
        rep = Path(fixed[module]) if module in fixed else paths(coin)["learn" if module == "learner" else "maker"]
        return json.loads(rep.read_text()) if rep.exists() else {}

    async def _bg_job(self, mod: str) -> None:
        """A long download (ndx.py: Kalshi's Nasdaq-100 markets; slowscan.py: slower Kalshi markets) in the background."""
        name = {"ndx": "Nasdaq-100 download", "slowscan": "Slower-market scan"}.get(mod, mod)
        try:
            self.event("learn", f"{name}: started (background)")
            r = await self._run_job(mod, "ALL")
            self.event("learn", f"{name}: " + (r.get("line") or "done"))
        except Exception as e:
            log.warning("%s job failed: %s", mod, e)
            self.event("learn", f"{name} failed: {e}")
        finally:
            setattr(self, f"_{mod}_running", False)

    def _history_grew(self, coin, grown) -> bool:
        """True once a history download has added 25%+ more windows than the last training saw (or a
        new coin has 500+) and has then been quiet for 10 minutes, so a big download triggers one retrain."""
        hp, rep = paths(coin)["hist"], paths(coin)["learn"]
        if not hp.exists():
            return False
        try:
            import sqlite3
            con = sqlite3.connect(f"file:{hp}?mode=ro", uri=True, timeout=5)
            n = con.execute("SELECT COUNT(*) FROM candles_done").fetchone()[0]
            con.close()
            last = (json.loads(rep.read_text()).get("data", {}).get("windows") or 0) if rep.exists() else 0
        except Exception:
            return False
        g = grown.setdefault(coin, {"n": None, "since": time.time()})
        if n != g["n"]:
            g.update(n=n, since=time.time())
            return False
        enough = n >= 1.25 * last if last else n >= 500
        return enough and time.time() - g["since"] > 600

    async def team_jobs_loop(self) -> None:
        """Support bots' background work, each in its own process: the loss investigator every 30 minutes, the
        news bot's history test once a day, and anything asked for in data/jobs.flag (one job per line:
        "losses", "event_test", "lagstudy", "archive", "replay", "fillcheck", "ndx" or "auditor BTC"). The fill check runs
        every 6 hours; "ndx" (the Nasdaq-100 market download) runs in the background so it never holds the others up."""
        from pathlib import Path
        flag, last_losses = Path("data/jobs.flag"), 0.0
        await asyncio.sleep(90)
        while True:
            jobs = []
            if flag.exists():
                try:
                    jobs = [ln.split() for ln in flag.read_text().splitlines() if ln.strip()]
                    flag.unlink()
                except OSError:
                    jobs = []
            if time.time() - last_losses > 1800:
                jobs.append(["losses"])
                jobs.append(["gate"])
            et = Path("data/event_test.json")
            if not et.exists() or time.time() - et.stat().st_mtime > 86400:
                jobs.append(["event_test"])
            tl = Path("data/team_learn.json")
            if not tl.exists() or time.time() - tl.stat().st_mtime > 2 * 3600:
                jobs.append(["team_learn"])
            ls = Path("data/lag_study.json")
            if not ls.exists() or time.time() - ls.stat().st_mtime > 86400:
                jobs.append(["lagstudy"])
            dr = Path("data/data_report.json")
            if (not dr.exists() or time.time() - dr.stat().st_mtime > 20 * 3600) and datetime.now(ET).hour >= 3:
                jobs.append(["archive"])                  # nightly: archive old per-second data, keep model versions
            rp = Path("data/replay_report.json")
            if not rp.exists() or time.time() - rp.stat().st_mtime > 7 * 86400:
                jobs.append(["replay"])                   # weekly: replay every book on unseen history, refit the late book
            fc = Path("data/fill_report.json")
            if not fc.exists() or time.time() - fc.stat().st_mtime > 6 * 3600:
                jobs.append(["fillcheck"])                # tag every paper fill against Kalshi's trade tape
            try:
                from . import archive
                n = await asyncio.to_thread(archive.snapshot_models)
                if n:
                    log.info("kept %d new model or report version(s) in data/archive/models", n)
            except Exception as e:
                log.warning("model snapshot failed: %s", e)
            for job in jobs:
                mod = job[0]
                coin = job[1].upper() if len(job) > 1 else "ALL"
                if mod not in ("losses", "event_test", "auditor", "team_learn", "gate", "lagstudy", "archive", "replay",
                               "fillcheck", "ndx", "slowscan") or (mod == "auditor" and coin not in self.coins):
                    continue
                if mod in ("ndx", "slowscan"):                # long downloads run in the background
                    if not getattr(self, f"_{mod}_running", False):
                        setattr(self, f"_{mod}_running", True)
                        asyncio.get_event_loop().create_task(self._bg_job(mod))
                    continue
                while self.status.get("learning"):
                    await asyncio.sleep(30)
                try:
                    r = await self._run_job(mod, coin)
                    if mod == "losses":
                        last_losses = time.time()
                    elif mod == "auditor" and r.get("line"):
                        self.event("audit", f"{coin}: {r['line']}")
                    elif mod == "team_learn":
                        self.desk.load_models()
                        if r.get("status"):
                            self.event("learn", "Team learning: " + r["status"])
                    elif mod == "archive":
                        mv = {k: v for k, v in (r.get("moved_last_run") or {}).items() if v}
                        dk = r.get("disk") or {}
                        self.event("data", "Data keeper: " + (f"archived {sum(v for v in mv.values() if isinstance(v, int)):,} old rows; "
                                                              if mv else "nothing old enough to archive; ")
                                   + f"{r.get('models_saved_last_run', 0)} new model versions kept; disk free {dk.get('free_gb')} GB"
                                   + (" (LOW: free up space)" if dk.get("warn") else ""))
                    elif mod == "replay":
                        self.desk.load_models()
                        self.event("learn", "Replay on the last 4 weeks of unseen history: " + "; ".join(
                            f"{k} {x.get('bets', 0)} bets, {x.get('edge_c', 0):+.1f}c per contract" for k, x in (r.get("books") or {}).items()))
                    elif mod == "fillcheck":
                        self.event("audit", "Fill check: " + (r.get("line") or "no settled bets yet"))
                    elif mod == "lagstudy":
                        self.event("learn", "Quote-lag study: " + "; ".join(
                            f"{c} {x.get('verdict', '')}" for c, x in (r.get("coins") or {}).items())[:400])
                    elif mod == "event_test":
                        self.event("learn", "News bot history test: " + "; ".join(
                            f"{c} {x.get('verdict', '')}" for c, x in (r.get("coins") or {}).items())[:400])
                except Exception as e:
                    log.warning("%s job failed: %s", mod, e)
            await asyncio.sleep(60)

    async def housekeeping_loop(self) -> None:
        """Restart on request (data/restart.flag; the service manager starts Bunji again) and trim old recordings."""
        import os
        from pathlib import Path
        flag, pruned = Path("data/restart.flag"), 0.0
        while True:
            await asyncio.sleep(5)
            if flag.exists():
                # restart only in the quiet seconds just after a quarter-hour: no window has a bet or answer due
                waited = flag.stat().st_mtime
                if not (5 <= time.time() % 900 <= 40) and time.time() - waited < 900:
                    continue
                try:
                    flag.unlink()
                except OSError:
                    pass
                self.event("start", "Restarting to load an update")
                self.con.commit()
                self.team_store.commit()
                await asyncio.sleep(0.5)
                os._exit(0)
            # futures ticks and bot reports are no longer pruned here: the nightly "archive" job moves anything older
            # than 3 weeks into data/archive/ (compressed) so the futures-lead test can use all of it later
            await self._ops_tick()

    async def _ops_tick(self) -> None:
        """Hourly: keep the log small. Nightly (after 3 AM New York time): back up into Bunji/Backups/<weekday>."""
        from . import ops
        now = time.time()
        if now - self.status.get("ops_checked", 0) < 3600:
            return
        self.status["ops_checked"] = now
        if ops.rotate_log():
            log.info("engine log was over 20 MB: older lines moved to engine.log.1")
        et = datetime.fromtimestamp(now, ET)
        if et.hour >= 3 and self.status.get("backup_day") != et.date().isoformat():
            try:
                stamp = ops.BACKUPS / et.strftime("%A") / "BACKUP_TIME.txt"
                if stamp.exists() and datetime.fromtimestamp(stamp.stat().st_mtime, ET).date() == et.date():
                    self.status["backup_day"] = et.date().isoformat()
                    return
                r = await asyncio.to_thread(ops.backup, now)
                self.status["backup_day"] = et.date().isoformat()
                self.status["last_backup"] = r
                self.event("data", f"Nightly backup saved to Bunji/Backups/{et.strftime('%A')} ({len(r['files'])} files)")
            except Exception as e:
                log.warning("backup failed: %s", e)
                self.event("error", f"Nightly backup failed: {e}")

    async def run(self) -> None:
        from .server import start_server
        await self.backfill_brti()
        tasks = [asyncio.create_task(FEEDS[s](self.book)) for s in self.cfg.spot_sources]
        if self.stream:
            tasks.append(asyncio.create_task(self.stream.run()))
        tasks.append(asyncio.create_task(self.second_loop()))
        tasks.append(asyncio.create_task(self.index_gap_loop()))
        tasks.append(asyncio.create_task(self.incentives_loop()))
        tasks.append(asyncio.create_task(self.orderbook_loop()))
        tasks.append(asyncio.create_task(self.account_loop()))
        tasks.append(asyncio.create_task(self.learn_loop()))
        tasks.append(asyncio.create_task(self.live_poll_loop()))
        for job in (kraken_futures(self.futures), coinbase_market(self.futures), self.news.calendar_loop(),
                    self.news.headlines_loop(), self.news.status_loop(), self.housekeeping_loop(), self.team_jobs_loop(),
                    self.desk.board_loop(), self.uptime.loop()):
            tasks.append(asyncio.create_task(job))
        await start_server(self, self.cfg.server_port)
        async with Kalshi(self.cfg.kalshi_base, self.cfg.series_ticker) as k:
            clients = []
            for i, cs in enumerate(self.coins.values()):          # one market finder per coin, staggered
                kc = Kalshi(self.cfg.kalshi_base, cs.series)
                await kc.__aenter__()
                clients.append(kc)
                tasks.append(asyncio.create_task(self.market_loop(kc, cs, delay=i * 1.5)))
            tasks.append(asyncio.create_task(self.settle_loop(k)))
            self.event("start", f"Engine running in {self.cfg.mode.upper()} mode — app at http://127.0.0.1:{self.cfg.server_port}")
            await asyncio.gather(*tasks)


def main() -> None:
    import os
    from pathlib import Path
    os.chdir(Path(__file__).resolve().parents[1])
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    asyncio.run(Engine(Config.load()).run())


if __name__ == "__main__":
    main()

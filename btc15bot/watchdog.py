"""Data watchdog (support bot). Checks every coin's inputs once a second. A coin whose inputs are stale is held
back from new bets and resting orders, paper and real alike, until its data is healthy again; anything less
serious is only reported. Every status change is logged, and the Team page shows the details."""
from __future__ import annotations

import time
from collections import deque
from datetime import datetime
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
INDEX_MAX_AGE = 5.0        # seconds since the coin's last index value before betting stops
FEED_SILENT = 15.0         # seconds without any message on Kalshi's live feed
DELAY_WARN = 2.5           # typical gap between the index's own timestamp and our clock: reported
DELAY_MAX = 4.5            # ...and held back (past 5 s the engine already treats the index as stale)
ERRORS_WARN = 5            # Kalshi request errors in 10 minutes before it is reported
ALERT_AFTER = 120.0        # a coin held back this long gets a Mac notification


class Watchdog:
    def __init__(self, eng) -> None:
        self.eng = eng
        self.coins: dict[str, dict] = {}
        self.changes: deque = deque(maxlen=40)
        self.held_secs: dict[str, int] = {}
        self._day = None

    def blocks(self, coin: str) -> str | None:
        """Why this coin must not open anything new right now, or None."""
        x = self.coins.get(coin)
        return x["reasons"][0] if x and x["status"] == "stale" else None

    def _inspect(self, coin, cs, now) -> tuple[list, list, dict]:
        eng, st = self.eng, self.eng.stream
        block, warn, info = [], [], {}
        if st is None:
            block.append("no Kalshi key, so no live index")
        elif st._ws is None or not st.last_msg:
            block.append("Kalshi live feed not connected")
        elif now - st.last_msg > FEED_SILENT:
            block.append(f"Kalshi live feed silent for {now - st.last_msg:.0f}s")
        else:
            age = st.index_age(cs.index, now)
            info["index_age"] = None if age is None else round(age, 1)
            if age is None:
                block.append("no index value received yet")
            elif age > INDEX_MAX_AGE:
                block.append(f"{cs.index} last updated {age:.0f}s ago")
            lag = st.index_lag(cs.index)
            info["delay"] = None if lag is None else round(lag, 2)
            if lag is not None and abs(lag) > DELAY_MAX:
                block.append(f"index arrives {lag:+.1f}s off our clock (check the Mac's time or the connection)")
            elif lag is not None and abs(lag) > DELAY_WARN:
                warn.append(f"index arrives {lag:+.1f}s off our clock")
        if cs.buf.window(int(now)) is None:
            warn.append("loading 15 minutes of index history")
        errs = sum(1 for ts, _k, c in eng.errors if c == coin and now - ts < 600)
        info["errors_10m"] = errs
        if errs >= ERRORS_WARN:
            warn.append(f"{errs} Kalshi request errors in 10 minutes")
        w = eng.windows.get(cs.current) if cs.current else None
        if w and w["open"] <= now < w["close"]:
            if w.get("strike") is None and now - w["open"] > 20:
                warn.append("target price for this window not known yet")
            q = st.quotes.get(w["ticker"]) if st else None
            info["quote_age"] = None if not q else round(now - q["ts"], 1)
        if coin == "BTC":
            quiet = [s for s, (ts, _p) in eng.book.last.items() if now - ts > 30]
            if quiet:
                warn.append("spot feed quiet: " + ", ".join(quiet))
        return block, warn, info

    def check(self, now: float) -> None:
        day = datetime.fromtimestamp(now, NY).date()
        if day != self._day:
            self._day, self.held_secs = day, {}
        for coin, cs in self.eng.coins.items():
            block, warn, info = self._inspect(coin, cs, now)
            status = "stale" if block else "warn" if warn else "ok"
            prev = self.coins.get(coin)
            x = {"status": status, "reasons": block + warn, "info": info,
                 "since": prev["since"] if prev and prev["status"] == status else now,
                 "alerted": prev.get("alerted") if prev and prev["status"] == status else False}
            self.coins[coin] = x
            settling = now - (self.eng.status.get("started") or 0) < 60      # feeds still connecting after a start
            if status == "stale":
                if not settling:
                    self.held_secs[coin] = self.held_secs.get(coin, 0) + 1
                self._pull_resting(coin, x["reasons"][0], now)
                if not x["alerted"] and now - x["since"] > ALERT_AFTER:
                    x["alerted"] = True
                    self.eng.notify("Data watchdog", f"{coin} held back for {int(now - x['since'])}s: {x['reasons'][0]}")
            if (prev is None or prev["status"] != status) and not settling:
                if prev is not None or status != "ok":
                    text = (f"{coin}: data healthy again" if status == "ok" else
                            f"{coin} held back: {x['reasons'][0]}" if status == "stale" else f"{coin}: {x['reasons'][0]}")
                    self.changes.appendleft({"ts": now, "coin": coin, "status": status, "text": text})
                    if status == "stale" or (prev and prev["status"] == "stale"):
                        self.eng.event("watch", text)

    def _pull_resting(self, coin, why, now) -> None:
        for w in self.eng.windows.values():
            o = w.get("maker")
            if w.get("coin") == coin and o and o.get("status") == "resting":
                self.eng.pull_resting(w, o, now, f"data watchdog: {why}")

    def report(self, store) -> None:
        for coin, x in self.coins.items():
            store.report("watchdog", coin, x["status"], x["info"].get("index_age"), "; ".join(x["reasons"]))

    def snapshot(self, now: float) -> dict:
        return {"coins": {c: dict(x, held_today=self.held_secs.get(c, 0), for_secs=round(now - x["since"]))
                          for c, x in self.coins.items()},
                "changes": list(self.changes)[:12]}

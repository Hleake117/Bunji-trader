"""Real-money orders on Kalshi. OFF unless config.json has "live_trading": true.

Hard limits, checked before every order (the bot refuses if any would be broken):
  live_max_bet_dollars     most money on one bet
  live_daily_loss_dollars  stop for the day after losing this much (real fills)
  live_total_budget_dollars  never have more than this spent on open + settled-loss positions
Orders are immediate-or-cancel limit orders at the price the bot saw, so it never pays more.
"""
from __future__ import annotations

import logging
import time
import uuid

import aiohttp

from .auth import Signer
from .strategy import kalshi_fee

log = logging.getLogger("live")
SCHEMA = """CREATE TABLE IF NOT EXISTS live_orders (
  ts REAL, ticker TEXT, side TEXT, price REAL, count INTEGER, client_order_id TEXT, order_id TEXT,
  filled REAL, avg_price REAL, fee REAL, status TEXT, error TEXT, result TEXT, pnl REAL, kind TEXT)"""


class LiveTrader:
    def __init__(self, cfg, con, notify=None) -> None:
        self.cfg, self.con = cfg, con
        self.notify = notify or (lambda title, text: None)
        self.base = cfg.kalshi_base.rstrip("/")
        self.signer = Signer()
        con.execute(SCHEMA)
        if "kind" not in {r[1] for r in con.execute("PRAGMA table_info(live_orders)")}:
            con.execute("ALTER TABLE live_orders ADD COLUMN kind TEXT")

    async def _req(self, method, path, json=None, params=None):
        url = self.base + path
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
            async with s.request(method, url, json=json, params=params, headers=self.signer.headers(method, url)) as r:
                try:
                    body = await r.json(content_type=None)
                except Exception:
                    body = {}
                return r.status, body or {}

    async def balance(self) -> float | None:
        st, b = await self._req("GET", "/portfolio/balance")
        return float(b.get("balance_dollars")) if st == 200 else None

    def _today_loss(self) -> float:
        start = time.time() - 86400
        r = self.con.execute("SELECT COALESCE(SUM(pnl),0) FROM live_orders WHERE ts>? AND pnl IS NOT NULL", (start,)).fetchone()
        return -min(r[0], 0.0)

    def _at_risk(self) -> float:
        """Money in unsettled positions, plus resting orders that could still fill, plus realised losses."""
        open_ = self.con.execute("SELECT COALESCE(SUM(filled*avg_price + fee),0) FROM live_orders "
                                 "WHERE filled>0 AND result IS NULL").fetchone()[0]
        open_ += self.con.execute("SELECT COALESCE(SUM((count-COALESCE(filled,0))*price),0) FROM live_orders "
                                  "WHERE status='resting'").fetchone()[0]
        lost = self.con.execute("SELECT COALESCE(SUM(pnl),0) FROM live_orders WHERE pnl<0").fetchone()[0]
        return open_ - lost

    async def _check_limits(self, ticker: str, cost: float) -> str | None:
        cfg = self.cfg
        if self._today_loss() >= cfg.live_daily_loss_dollars:
            return "daily loss limit reached"
        if self._at_risk() + cost > cfg.live_total_budget_dollars:
            return "total budget would be exceeded"
        bal = await self.balance()
        if bal is None or bal < cost:
            return f"not enough balance ({bal})"
        return None

    async def place_resting(self, ticker: str, side: str, price: float, prob: float, close_ts: float) -> str | None:
        """A resting (maker) order: post-only, expires 60 s before the close, no fee on this series.
        Returns Kalshi's order id, so the bid can be moved or pulled later."""
        count = int(self.cfg.live_max_bet_dollars // price)
        if count < 1:
            return None
        why = await self._check_limits(ticker, count * price)
        if why:
            log.info("LIVE RESTING SKIPPED %s: %s", ticker, why)
            return None
        yes_px = price if side == "yes" else round(1 - price, 4)
        coid = str(uuid.uuid4())
        body = {"ticker": ticker, "side": "bid" if side == "yes" else "ask", "count": f"{count}.00",
                "price": f"{yes_px:.4f}", "time_in_force": "good_till_canceled", "post_only": True,
                "expiration_time": int(close_ts - 60), "self_trade_prevention_type": "maker", "client_order_id": coid}
        st, b = await self._req("POST", "/portfolio/events/orders", json=body)
        ok = st in (200, 201)
        filled = float(b.get("fill_count", 0) or 0) if ok else 0.0
        self.con.execute("INSERT INTO live_orders (ts,ticker,side,price,count,client_order_id,order_id,filled,avg_price,"
                         "fee,status,error,kind) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (time.time(), ticker, side, price, count, coid, b.get("order_id"), filled, price, 0.0,
                          "resting" if ok else str(st), None if ok else str(b)[:300], "resting"))
        self.con.commit()
        log.info("LIVE RESTING ORDER %s %s x%d @ %.2f -> %s", ticker, "UP" if side == "yes" else "DOWN", count, price, st)
        if ok:
            self.notify("Real order placed", f"{'Up' if side == 'yes' else 'Down'} bid x{count} at {price*100:.0f}¢ on {ticker}")
        else:
            self.notify("Real order failed", f"{ticker}: HTTP {st}")
        return b.get("order_id") if ok else None

    async def amend(self, order_id: str, ticker: str, side: str, new_price: float) -> bool:
        """Move a resting real bid to a new price (Kalshi: POST /portfolio/events/orders/{id}/amend).
        The order keeps its size; a new price puts it at the back of the queue."""
        r = self.con.execute("SELECT rowid, price, count, COALESCE(filled,0) FROM live_orders WHERE order_id=?", (order_id,)).fetchone()
        if not r:
            return False
        rowid, old, count, filled = r
        if filled >= count:
            return False
        if new_price > old and self._at_risk() + (count - filled) * (new_price - old) > self.cfg.live_total_budget_dollars:
            log.info("LIVE AMEND SKIPPED %s: total budget", ticker)
            return False
        yes_px = new_price if side == "yes" else round(1 - new_price, 4)
        body = {"ticker": ticker, "side": "bid" if side == "yes" else "ask", "count": f"{count}.00", "price": f"{yes_px:.4f}"}
        st, b = await self._req("POST", f"/portfolio/events/orders/{order_id}/amend", json=body)
        ok = st == 200
        if ok:
            got = float(b.get("fill_count") or 0)
            # a resting (maker) order fills at its limit price, so the new price is what it would fill at
            self.con.execute("UPDATE live_orders SET price=?, avg_price=?, filled=MAX(COALESCE(filled,0), ?) WHERE rowid=?",
                             (new_price, new_price, got, rowid))
        else:
            self.con.execute("UPDATE live_orders SET error=? WHERE rowid=?", (f"amend {st}: {str(b)[:200]}", rowid))
        self.con.commit()
        log.info("LIVE AMEND %s %s %.2f -> %.2f -> %s", ticker, side, old, new_price, st)
        return ok

    async def cancel(self, order_id: str, ticker: str) -> bool:
        """Pull a resting real order (Kalshi: DELETE /portfolio/events/orders/{id})."""
        st, b = await self._req("DELETE", f"/portfolio/events/orders/{order_id}", params={"market_ticker": ticker})
        ok = st == 200
        if ok:
            self.con.execute("UPDATE live_orders SET status=CASE WHEN COALESCE(filled,0)>0 THEN 'filled' ELSE 'cancelled' END "
                             "WHERE order_id=?", (order_id,))
            self.con.commit()
        log.info("LIVE CANCEL %s %s -> %s", ticker, order_id, st)
        return ok

    async def cancel_all_mine(self) -> int:
        """Cancel every resting order Bunji placed (never your own manual orders)."""
        n = 0
        for oid, tk in self.con.execute("SELECT order_id, ticker FROM live_orders WHERE status='resting' "
                                        "AND order_id IS NOT NULL").fetchall():
            if await self.cancel(oid, tk):
                n += 1
        return n

    async def poll(self) -> None:
        """Update resting real orders: fills, expiry."""
        for r in self.con.execute("SELECT rowid, order_id, side FROM live_orders WHERE status='resting' AND order_id IS NOT NULL").fetchall():
            st, b = await self._req("GET", f"/portfolio/orders/{r[1]}")
            if st != 200:
                continue
            o = b.get("order") or {}
            filled = float(o.get("fill_count_fp") or 0)
            fee = float(o.get("maker_fees_dollars") or 0) + float(o.get("taker_fees_dollars") or 0)
            status = "resting" if o.get("status") == "resting" else ("filled" if filled > 0 else "expired")
            before = self.con.execute("SELECT COALESCE(filled,0), ticker, price FROM live_orders WHERE rowid=?", (r[0],)).fetchone()
            self.con.execute("UPDATE live_orders SET filled=?, fee=?, status=? WHERE rowid=?", (filled, fee, status, r[0]))
            if filled > (before[0] or 0):
                self.notify("Real order filled", f"{'Up' if r[2] == 'yes' else 'Down'} x{filled:.0f} at {before[2]*100:.0f}¢ on {before[1]}")
        self.con.commit()

    async def place(self, ticker: str, side: str, price: float, prob: float) -> None:
        cfg = self.cfg
        count = int(min(cfg.live_max_bet_dollars, cfg.stake_dollars) // price)
        if count < 1:
            return
        cost = count * price + kalshi_fee(count, price)
        why = None
        if self._today_loss() >= cfg.live_daily_loss_dollars:
            why = "daily loss limit reached"
        elif self._at_risk() + cost > cfg.live_total_budget_dollars:
            why = "total budget would be exceeded"
        else:
            bal = await self.balance()
            if bal is None or bal < cost:
                why = f"not enough balance ({bal})"
        if why:
            log.info("LIVE SKIPPED %s: %s", ticker, why)
            return
        # V2 single book on the YES leg: buy UP = bid YES at its ask; buy DOWN = ask (sell) YES at its bid.
        yes_px = price if side == "yes" else round(1 - price, 4)
        coid = str(uuid.uuid4())
        body = {"ticker": ticker, "side": "bid" if side == "yes" else "ask", "count": f"{count}.00",
                "price": f"{yes_px:.4f}", "time_in_force": "immediate_or_cancel",
                "self_trade_prevention_type": "taker_at_cross", "client_order_id": coid}
        st, b = await self._req("POST", "/portfolio/events/orders", json=body)
        filled = float(b.get("fill_count", 0) or 0) if st in (200, 201) else 0.0
        avg = b.get("average_fill_price")
        avg_side = None if avg in (None, "") else (float(avg) if side == "yes" else round(1 - float(avg), 4))
        fee = float(b.get("average_fee_paid") or 0) * filled
        self.con.execute("INSERT INTO live_orders (ts,ticker,side,price,count,client_order_id,order_id,filled,"
                         "avg_price,fee,status,error) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                         (time.time(), ticker, side, price, count, coid, b.get("order_id"), filled,
                          avg_side or price, fee, str(st), None if st in (200, 201) else str(b)[:300]))
        self.con.commit()
        log.info("LIVE ORDER %s %s x%d @ %.2f -> status %s, filled %.0f", ticker,
                 "UP" if side == "yes" else "DOWN", count, price, st, filled)

    def settle(self, ticker: str, result: str) -> None:
        for r in self.con.execute("SELECT rowid, side, filled, avg_price, fee FROM live_orders "
                                  "WHERE ticker=? AND result IS NULL AND filled>0", (ticker,)).fetchall():
            won = (r[1] == "yes") == (result == "yes")
            pnl = (r[2] * (1 - r[3]) if won else -r[2] * r[3]) - (r[4] or 0)
            self.con.execute("UPDATE live_orders SET result=?, pnl=? WHERE rowid=?", (result, round(pnl, 2), r[0]))
            log.info("LIVE SETTLED %s -> %s  P&L %+.2f", ticker, result, pnl)
            self.notify("Real bet won" if pnl > 0 else "Real bet lost", f"{ticker}: {pnl:+.2f}")
        self.con.commit()

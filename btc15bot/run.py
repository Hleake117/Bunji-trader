"""Live loop: collect data and paper-trade. No real orders are ever sent.

    python -m btc15bot.run
"""
from __future__ import annotations

import asyncio
import logging
import time

from . import db as dbm
from .config import Config
from .feeds import FEEDS, SpotBook
from .kalshi import Kalshi
from .kws import KalshiStream
from .model import VolEstimator, p_up
from .strategy import DayState, decide, settle_pnl

log = logging.getLogger("bot")
WARMUP_SECONDS = 300


class Bot:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.con = dbm.connect(cfg.db_path)
        self.book = SpotBook()
        self.vol = VolEstimator(cfg.vol_halflife_seconds, cfg.vol_floor_annual)
        self.state = DayState()
        self._restore_day_state()
        self.stream = None
        try:
            from .auth import Signer
            self.stream = KalshiStream(Signer())
        except Exception as e:  # no key or bad key: fall back to exchange prices only
            log.warning("Kalshi live feed off (%s); using Kraken/Coinbase prices", e)
        self.live = None
        if cfg.live_trading:
            from .live import LiveTrader
            self.live = LiveTrader(cfg, self.con)
            log.warning("LIVE TRADING ON: max $%.2f/bet, $%.2f daily loss, $%.2f total budget",
                        cfg.live_max_bet_dollars, cfg.live_daily_loss_dollars, cfg.live_total_budget_dollars)
        self.con.execute("CREATE TABLE IF NOT EXISTS brti_live (ts REAL PRIMARY KEY, value REAL, avg60 REAL)")

    def _restore_day_state(self) -> None:
        """After a restart, carry today's realised P&L and bets so limits still hold."""
        now = time.time()
        self.state.roll(now)
        for r in self.con.execute("SELECT ts, ticker, pnl FROM paper_trades WHERE ts > ?", (now - 86400,)):
            s = DayState(); s.roll(r["ts"])
            if s.day == self.state.day:
                self.state.bets_by_ticker[r["ticker"]] = self.state.bets_by_ticker.get(r["ticker"], 0) + 1
                self.state.realized_pnl += r["pnl"] or 0.0

    # ---- spot: one composite price per second ----
    async def spot_loop(self) -> None:
        while True:
            await asyncio.sleep(1.0 - (time.time() % 1.0))
            ts = float(int(time.time()))
            price, n = self.book.composite()
            if price is not None:
                self.con.execute("INSERT OR REPLACE INTO spot VALUES (?,?,?)", (ts, price, n))
            brti = self.stream.fresh_brti() if self.stream else None
            if brti is not None:
                self.con.execute("INSERT OR REPLACE INTO brti_live VALUES (?,?,?)", (ts, brti, self.stream.brti_avg60))
            ref = brti if brti is not None else price      # BRTI is what Kalshi settles on
            if ref is not None:
                self.vol.update(ts, ref)
            self.con.commit()

    def _strike_fallback(self, open_ts: float) -> float | None:
        row = self.con.execute("SELECT price FROM spot WHERE ts BETWEEN ? AND ? ORDER BY ABS(ts-?) LIMIT 1",
                               (open_ts - 5, open_ts + 5, open_ts)).fetchone()
        return row["price"] if row else None

    # ---- Kalshi: quotes, model, decisions ----
    async def kalshi_loop(self, k: Kalshi) -> None:
        while True:
            try:
                await self._poll(k)
            except Exception as e:
                log.warning("kalshi poll failed: %s", e)
            await asyncio.sleep(self.cfg.kalshi_poll_seconds)

    async def _poll(self, k: Kalshi) -> None:
        now = time.time()
        markets = await k.open_markets()
        current = [m for m in markets if m["open_ts"] and m["close_ts"] and m["open_ts"] <= now < m["close_ts"]]
        spot, _ = self.book.composite()
        if self.stream:
            await self.stream.watch({q["ticker"] for q in current})
            spot = self.stream.fresh_brti() or spot
        for q in current:
            live = self.stream.fresh_quote(q["ticker"]) if self.stream else None
            if live and live["yes_bid"] is not None and live["yes_ask"] is not None:
                q.update(yes_bid=live["yes_bid"], yes_ask=live["yes_ask"],
                         no_bid=round(1 - live["yes_ask"], 4), no_ask=round(1 - live["yes_bid"], 4))
            strike = q["strike"] or self._strike_fallback(q["open_ts"])
            if spot is None or strike is None:
                continue
            tau = q["close_ts"] - now
            sigma = self.vol.sigma
            p = p_up(spot, strike, tau, sigma, self.cfg.settle_average_seconds)
            self.con.execute(
                "INSERT OR REPLACE INTO quotes VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (now, q["ticker"], q["open_ts"], q["close_ts"], strike, q["yes_bid"], q["yes_ask"],
                 q["no_bid"], q["no_ask"], spot, sigma, p))
            if self.vol.count < WARMUP_SECONDS:
                continue  # still learning volatility: record quotes, but no bets yet
            bet = decide(self.cfg, now, q, p, self.state)
            if bet:
                self.con.execute(
                    "INSERT INTO paper_trades (ts,ticker,side,price,contracts,fee,p_model,edge,secs_in) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (now, q["ticker"], bet.side, bet.price, bet.contracts, bet.fee, bet.p_model,
                     bet.edge, now - q["open_ts"]))
                log.info("PAPER BET %s %s x%d @ %.2f  model %.1f%%  edge %+.1f pts",
                         q["ticker"], "UP" if bet.side == "yes" else "DOWN", bet.contracts,
                         bet.price, 100 * bet.p_model, 100 * bet.edge)
                if self.live:
                    try:
                        await self.live.place(q["ticker"], bet.side, bet.price, bet.p_model)
                    except Exception as e:
                        log.warning("live order failed: %s", e)
        self.con.commit()

    # ---- settlement ----
    async def settle_loop(self, k: Kalshi) -> None:
        while True:
            await asyncio.sleep(30)
            try:
                await self._settle(k)
            except Exception as e:
                log.warning("settle failed: %s", e)

    async def _settle(self, k: Kalshi) -> None:
        now = time.time()
        pending = self.con.execute(
            "SELECT DISTINCT ticker, MAX(close_ts) c FROM quotes WHERE close_ts < ? AND ticker NOT IN "
            "(SELECT ticker FROM results) GROUP BY ticker", (now - 30,)).fetchall()
        for row in pending:
            m = await k.market(row["ticker"])
            if m["result"] not in ("yes", "no"):
                continue
            self.con.execute("INSERT OR REPLACE INTO results VALUES (?,?,?,?)",
                             (row["ticker"], m["close_ts"], m["result"], m["strike"]))
            if self.live:
                self.live.settle(row["ticker"], m["result"])
            for t in self.con.execute("SELECT * FROM paper_trades WHERE ticker=? AND result IS NULL",
                                      (row["ticker"],)).fetchall():
                pnl = settle_pnl(t["side"], t["price"], t["contracts"], t["fee"], m["result"])
                self.con.execute("UPDATE paper_trades SET result=?, pnl=?, settled_ts=? WHERE id=?",
                                 (m["result"], pnl, now, t["id"]))
                self.state.roll(now)
                self.state.realized_pnl += pnl
                log.info("SETTLED %s -> %s  P&L %+.2f  (today %+.2f)", row["ticker"],
                         "UP" if m["result"] == "yes" else "DOWN", pnl, self.state.realized_pnl)
        self.con.commit()

    async def run(self) -> None:
        tasks = [asyncio.create_task(FEEDS[s](self.book)) for s in self.cfg.spot_sources]
        tasks.append(asyncio.create_task(self.spot_loop()))
        if self.stream:
            tasks.append(asyncio.create_task(self.stream.run()))
        async with Kalshi(self.cfg.kalshi_base, self.cfg.series_ticker) as k:
            tasks += [asyncio.create_task(self.kalshi_loop(k)), asyncio.create_task(self.settle_loop(k))]
            log.info("running in %s mode; data -> %s", "LIVE+PAPER" if self.live else "PAPER", self.cfg.db_path)
            await asyncio.gather(*tasks)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    asyncio.run(Bot(Config.load()).run())


if __name__ == "__main__":
    main()

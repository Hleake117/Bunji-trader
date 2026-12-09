"""Real-order plumbing against a fake Kalshi (no network, no money)."""
import asyncio
import sqlite3
import time

import btc15bot.live as L
from btc15bot.config import Config


class FakeSigner:
    def headers(self, *a):
        return {}


def _trader(budget=5.0):
    L.Signer = lambda *a, **k: FakeSigner()
    cfg = Config()
    cfg.live_max_bet_dollars, cfg.live_daily_loss_dollars, cfg.live_total_budget_dollars = 1.0, 3.0, budget
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    notes, sent, state = [], [], {"filled": 0}
    t = L.LiveTrader(cfg, con, notify=lambda a, b: notes.append(a))

    async def fake_req(method, path, json=None, params=None):
        sent.append((method, path, json, params))
        if path == "/portfolio/balance":
            return 200, {"balance_dollars": "40.00"}
        if method == "POST" and path == "/portfolio/events/orders":
            return 201, {"order_id": f"o{len(sent)}", "fill_count": "0"}
        if method == "POST" and path.endswith("/amend"):
            return 200, {"order_id": path.split("/")[-2], "fill_count": "0"}
        if method == "DELETE":
            return 200, {"order_id": path.split("/")[-1], "reduced_by": "2.00", "ts_ms": 1}
        return 200, {"order": {"status": "executed" if state["filled"] else "resting",
                               "fill_count_fp": f"{state['filled']}.00", "maker_fees_dollars": "0.00"}}
    t._req = fake_req
    return t, con, sent, notes, state


def test_place_move_fill_settle():
    async def go():
        t, con, sent, notes, state = _trader()
        oid = await t.place_resting("KXBTC15M-X", "no", 0.45, 0.52, time.time() + 600)
        assert sent[-1][2]["side"] == "ask" and sent[-1][2]["price"] == "0.5500"      # a Down bid = selling YES at 55c
        assert await t.amend(oid, "KXBTC15M-X", "no", 0.41)
        assert sent[-1][1] == f"/portfolio/events/orders/{oid}/amend" and sent[-1][2]["price"] == "0.5900"
        state["filled"] = 2
        await t.poll()
        assert "Real order filled" in notes
        t.settle("KXBTC15M-X", "no")
        r = con.execute("SELECT result, pnl FROM live_orders").fetchone()
        assert r["result"] == "no" and r["pnl"] == round(2 * (1 - 0.41), 2)
    asyncio.run(go())


def test_kill_switch_cancels_only_bunjis_resting_orders():
    async def go():
        t, con, sent, notes, state = _trader()
        await t.place_resting("KXBTC15M-Y", "yes", 0.30, 0.40, time.time() + 600)
        await t.place_resting("KXETH15M-Y", "yes", 0.30, 0.40, time.time() + 600)
        assert await t.cancel_all_mine() == 2
        dels = [s for s in sent if s[0] == "DELETE"]
        assert all(s[1].startswith("/portfolio/events/orders/o") and s[3]["market_ticker"] for s in dels)
        assert not any(s[1] == "/portfolio/events/orders" for s in dels)                 # never "cancel all"
        assert {r[0] for r in con.execute("SELECT status FROM live_orders")} == {"cancelled"}
    asyncio.run(go())


def test_raise_blocked_by_budget():
    async def go():
        t, con, *_ = _trader()
        oid = await t.place_resting("KXBTC15M-Z", "yes", 0.30, 0.40, time.time() + 600)
        t.cfg.live_total_budget_dollars = 0.95
        assert not await t.amend(oid, "KXBTC15M-Z", "yes", 0.60)
    asyncio.run(go())

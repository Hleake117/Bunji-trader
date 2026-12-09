"""Phase 1 foundation: event log, agents and permissions, fees, ledger, fills, risk engine, paper broker."""
import ast
import json
import sqlite3
from pathlib import Path

import pytest

from bunji_trader import events as E
from bunji_trader.agents import CREW, AgentMessage, Confidence, MessageType as M, Perm, PermissionDenied, post_message
from bunji_trader.events import EventLog
from bunji_trader.fees import fee_cents
from bunji_trader.fills import OrderBook, Trade, pick_book, simulate_resting, simulate_taker
from bunji_trader.ledger import Ledger, LedgerError
from bunji_trader.paper import ACCOUNT_REFILLED, PaperBroker
from bunji_trader.risk import (CONFIRM_TEXT, RELEASE_TEXT, KillSwitch, MarketView, OrderRequest, RiskChangeRefused,
                               RiskLimits, change_limits, check)

T0 = 1_796_800_000.0          # a fixed clock: Dec 2026
CLOSE = T0 + 600              # market closes 10 minutes later
MKT = "KXBTC15M-TEST-00"


@pytest.fixture
def con():
    c = sqlite3.connect(":memory:")
    yield c
    c.close()


@pytest.fixture
def world(con, tmp_path):
    log, led = EventLog(con), Ledger(con)
    limits = RiskLimits.load(tmp_path / "risk_limits.json")
    led.open_account("paper", limits.initial_capital_c, limits.refill_c, ts=T0 - 3600)
    kill = KillSwitch(tmp_path / "KILL")
    return log, led, limits, kill, PaperBroker(led, log, limits, kill)


def book(ts=T0, yes_ask=45, no_ask=57, size=10):
    """A book with the YES ask at yes_ask (someone bids NO at 100 - yes_ask) and the NO ask at no_ask."""
    return OrderBook(ts, yes_bids=[(100 - no_ask, size), (100 - no_ask - 1, size)],
                     no_bids=[(100 - yes_ask, size), (100 - yes_ask - 1, size)])


def approve(log, decision="d1", market=MKT, who="gandalf"):
    return post_message(log, AgentMessage(sender=who, type=M.TRADE_APPROVAL, task_id=decision, market_id=market,
                                          findings="all mandatory checks passed",
                                          confidence=Confidence(data=0.9, analysis=0.6, recommendation=0.55)))


def req(qty=2, limit=45, side="yes", decision="d1", market=MKT):
    return OrderRequest("paper", market, side, limit, qty, CLOSE, decision_id=decision, window=str(CLOSE),
                        direction="up" if side == "yes" else "down")


def mview(b=None, status="VALID", close=CLOSE):
    return MarketView(MKT, close, status, b or book())


# ------------------------------------------------------------------ events
def test_event_log_is_append_only(con):
    log = EventLog(con)
    ev = log.append(E.AGENT_TASK_STARTED, {"task": "scan"}, agent="nami")
    with pytest.raises(sqlite3.DatabaseError):
        con.execute("UPDATE events SET kind = 'X' WHERE id = ?", (ev.id,))
    with pytest.raises(sqlite3.DatabaseError):
        con.execute("DELETE FROM events")
    assert [e.kind for e in log.since(0)] == [E.AGENT_TASK_STARTED]


def test_a_failing_reader_never_stops_the_writer(con):
    log = EventLog(con)
    log.subscribe(lambda e: 1 / 0)          # e.g. the office is down
    seen = []
    log.subscribe(seen.append)
    log.append(E.AGENT_THINKING, agent="legolas")
    assert len(seen) == 1 and len(log.since(0)) == 1


# ------------------------------------------------------------------ agents and permissions
def test_permissions_match_the_spec_table():
    assert len(CREW) == 12
    proposers = {a for a, s in CREW.items() if Perm.PROPOSE in s.perms}
    assert proposers == {"gandalf", "law"}
    assert {a for a, s in CREW.items() if Perm.FINAL_DECISION in s.perms} == {"gandalf"}
    assert {a for a, s in CREW.items() if Perm.RISK_VETO in s.perms} == {"thorin"}
    assert {a for a, s in CREW.items() if Perm.PAPER_EXECUTE in s.perms} == {"sanji"}
    assert {a for a, s in CREW.items() if Perm.OPPORTUNITY_ALERT in s.perms} == {"nami"}


@pytest.mark.parametrize("sender,mtype,ok", [
    ("law", M.STRATEGY_PROPOSAL, True), ("nami", M.STRATEGY_PROPOSAL, False),
    ("nami", M.MARKET_ALERT, True), ("legolas", M.MARKET_ALERT, False),
    ("gandalf", M.TRADE_APPROVAL, True), ("thorin", M.TRADE_APPROVAL, False), ("law", M.TRADE_APPROVAL, False),
    ("thorin", M.TRADE_REJECTION, True), ("usopp", M.TRADE_REJECTION, False),
    ("usopp", M.SKEPTIC_CHALLENGE, True), ("aragorn", M.QUANT_VALIDATION, True), ("vegapunk", M.QUANT_VALIDATION, False),
    ("franky", M.SYSTEM_ALERT, True), ("chopper", M.LESSON_LEARNED, True), ("sanji", M.TASK_ASSIGNED, False),
])
def test_message_permissions(con, sender, mtype, ok):
    log = EventLog(con)
    msg = AgentMessage(sender=sender, type=mtype, recipients=["gandalf"], task_id="d1", market_id=MKT)
    if ok:
        ev = post_message(log, msg)
        assert ev.kind == mtype.value and ev.payload["role"] == CREW[sender].title
    else:
        with pytest.raises(PermissionDenied):
            post_message(log, msg)
        assert log.since(0)[-1].kind == E.PERMISSION_DENIED


# ------------------------------------------------------------------ fees
def test_fees_match_the_engine_exactly():
    from btc15bot.strategy import kalshi_fee
    for n in (1, 2, 3, 7, 10, 25, 100):
        for p in range(1, 100):
            assert fee_cents(n, p) == round(kalshi_fee(n, p / 100) * 100), (n, p)


# ------------------------------------------------------------------ ledger
def test_buy_settle_and_audit(con):
    led = Ledger(con)
    led.open_account("a", 5000, 1000, ts=T0)
    oid = led.submit("a", MKT, "yes", "taker", 45, 2, close_ts=CLOSE, ts=T0)
    led.fill(oid, 45, 2, fee_cents(2, 45), "taker", ts=T0)
    assert led.cash_c("a") == 5000 - 90 - 4
    led.settle(MKT, "yes", ts=CLOSE)
    assert led.cash_c("a") == 5000 - 94 + 200
    a = led.audit("a")
    assert a["realized_c"] == 106 and a["open_positions"] == 0 and a["settled_positions"] == 1


def test_ledger_refuses_bad_fills_and_rewrites(con):
    led = Ledger(con)
    led.open_account("a", 5000, 1000, ts=T0)
    oid = led.submit("a", MKT, "no", "taker", 40, 3, ts=T0)
    with pytest.raises(LedgerError):
        led.fill(oid, 41, 1, 1, "taker")                     # above the limit
    with pytest.raises(LedgerError):
        led.fill(oid, 40, 4, 1, "taker")                     # more than ordered
    led.fill(oid, 40, 3, fee_cents(3, 40), "taker")
    with pytest.raises(LedgerError):
        led.set_status(oid, "OPEN")                          # FILLED cannot reopen
    with pytest.raises(sqlite3.DatabaseError):
        con.execute("UPDATE fills SET price_c = 1")
    with pytest.raises(sqlite3.DatabaseError):
        con.execute("DELETE FROM cash_entries")


def test_refill_only_when_the_account_has_run_out(con):
    led = Ledger(con)
    led.open_account("a", 100, 1000, ts=T0)
    oid = led.submit("a", MKT, "yes", "taker", 97, 1, ts=T0)
    led.fill(oid, 97, 1, fee_cents(1, 97), "taker", ts=T0)    # 97 + 1 fee
    assert led.cash_c("a") == 2
    assert not led.refill_if_needed("a", T0)                  # a position is still open
    led.settle(MKT, "no", ts=CLOSE)
    assert led.cash_c("a") == 2 and not led.refill_if_needed("a", CLOSE)   # 2c still buys 1 contract at 1c
    oid = led.submit("a", "M2", "yes", "taker", 1, 1, ts=CLOSE)
    led.fill(oid, 1, 1, fee_cents(1, 1), "taker", ts=CLOSE)
    led.settle("M2", "no", ts=CLOSE + 1)
    assert led.cash_c("a") == 0 and led.refill_if_needed("a", CLOSE + 2)
    assert led.cash_c("a") == 1000 and led.net_deposits_c("a") == 1100
    v = led.view("a", CLOSE + 2)
    assert v.perf_c == -100                                  # the refill is a deposit, not profit
    led.audit("a")


# ------------------------------------------------------------------ fills
def test_taker_fills_are_conservative():
    b = book(ts=T0 + 1, yes_ask=45, size=10)
    r = simulate_taker("yes", 45, 8, b, decided_ts=T0)
    assert r.fills == [(45, 5, fee_cents(5, 45))] and r.unfilled == 3        # half the displayed size
    r = simulate_taker("yes", 46, 8, b, decided_ts=T0)
    assert [(p, q) for p, q, _ in r.fills] == [(45, 5), (46, 3)]
    assert simulate_taker("yes", 44, 1, b, decided_ts=T0).filled == 0        # nothing at or below 44
    assert simulate_taker("yes", 45, 1, None, decided_ts=T0).reason.startswith("no order book")
    assert pick_book([book(T0 + 0.2), book(T0 + 1.5)], T0, 1.0).ts == T0 + 1.5
    assert pick_book([book(T0 + 9)], T0, 1.0) is None


def test_resting_fills_need_trades_through_the_price():
    tape = [Trade(T0 + 5, 40, 3), Trade(T0 + 6, 39, 2), Trade(T0 + 7, 38, 5)]
    r = simulate_resting("yes", 40, 4, tape, placed_ts=T0, end_ts=T0 + 60)
    assert [(p, q) for p, q, _ in r.fills] == [(40, 2), (40, 2)]             # the trade AT 40 is not counted
    r = simulate_resting("no", 61, 3, tape, placed_ts=T0, end_ts=T0 + 60)
    assert r.filled == 3          # only the YES-40 trade (NO 60) is through 61; YES 39 = NO 61 is at the price
    assert simulate_resting("yes", 40, 4, tape, placed_ts=T0 + 6.5, end_ts=T0 + 60).filled == 4


# ------------------------------------------------------------------ risk engine
def test_risk_limits_file_and_owner_only_changes(tmp_path):
    p = tmp_path / "risk_limits.json"
    lim = RiskLimits.load(p)
    assert (lim.initial_capital_c, lim.refill_c, lim.max_loss_per_trade_c, lim.daily_loss_limit_c) == (5000, 1000, 100, 300)
    with pytest.raises(RiskChangeRefused):
        change_limits(p, {"max_loss_per_trade_c": 500}, confirm=CONFIRM_TEXT, who="gandalf", why="bigger bets")
    with pytest.raises(RiskChangeRefused):
        change_limits(p, {"max_loss_per_trade_c": 500}, confirm="yes", who="owner", why="test")
    new = change_limits(p, {"max_loss_per_trade_c": 150}, confirm=CONFIRM_TEXT, who="owner", why="test")
    assert new.max_loss_per_trade_c == 150 and RiskLimits.load(p).max_loss_per_trade_c == 150
    hist = [json.loads(line) for line in (tmp_path / "risk_limits_history.jsonl").read_text().splitlines()]
    assert hist[0]["before"]["max_loss_per_trade_c"] == 100


def test_per_trade_limit_and_allowed_size(world):
    log, led, limits, kill, _ = world
    v = led.view("paper", T0)
    ok = check(req(qty=2), v, mview(), limits, now=T0, kill_engaged=False)
    assert ok.approved and ok.max_loss_c == 94
    big = check(req(qty=5), v, mview(), limits, now=T0, kill_engaged=False)
    assert not big.approved and big.allowed_qty == 2
    assert ("max_loss_per_trade" in [c for c, _ in big.reasons])


@pytest.mark.parametrize("mutate,code", [
    (lambda m: setattr(m, "data_status", "STALE"), "data_quality"),
    (lambda m: setattr(m.book, "ts", T0 - 30), "stale_data"),
    (lambda m: setattr(m, "close_ts", T0 + 30), "too_late"),
    (lambda m: setattr(m, "book", OrderBook(T0, [(30, 10)], [(55, 10)])), "spread"),     # YES 45 ask vs 30 bid
    (lambda m: setattr(m, "book", OrderBook(T0, [(40, 10)], [])), "no_liquidity"),
])
def test_market_and_data_checks(world, mutate, code):
    log, led, limits, kill, _ = world
    m = mview()
    mutate(m)
    v = check(req(), led.view("paper", T0), m, limits, now=T0, kill_engaged=False)
    assert not v.approved and code in [c for c, _ in v.reasons]


def test_kill_switch(world):
    log, led, limits, kill, _ = world
    kill.engage("owner pressed stop")
    v = check(req(), led.view("paper", T0), mview(), limits, now=T0, kill_engaged=kill.engaged)
    assert not v.approved and v.reasons[0][0] == "kill_switch"
    with pytest.raises(RiskChangeRefused):
        kill.release("ok")
    kill.release(RELEASE_TEXT)
    assert not kill.engaged


# ------------------------------------------------------------------ paper broker (spec scenarios A, C, D)
def test_scenario_a_approved_trade_fills_and_settles(world):
    log, led, limits, kill, broker = world
    ap = approve(log)
    r = broker.execute("sanji", req(qty=2), mview(), approval_id=ap.id, books_after=[book(T0 + 1)], now=T0)
    assert r.status == "FILLED" and led.cash_c("paper") == 5000 - 94
    kinds = [e.kind for e in log.for_decision("d1")]
    assert kinds == ["TRADE_APPROVAL", "RISK_CHECK", "PAPER_ORDER_SUBMITTED", "ORDER_FILLED"]
    broker.settle(MKT, "no", now=CLOSE)
    assert led.cash_c("paper") == 5000 - 94 and led.audit("paper")["realized_c"] == -94


def test_unapproved_or_vetoed_orders_never_fill(world):
    log, led, limits, kill, broker = world
    assert broker.execute("sanji", req(), mview(), approval_id="nope", books_after=[book(T0 + 1)], now=T0).status == "REJECTED"
    ap = approve(log)
    post_message(log, AgentMessage(sender="thorin", type=M.TRADE_REJECTION, task_id="d1", market_id=MKT, findings="veto"))
    r = broker.execute("sanji", req(), mview(), approval_id=ap.id, books_after=[book(T0 + 1)], now=T0)
    assert r.status == "REJECTED" and "thorin" in r.reason
    other = approve(log, decision="d2")
    assert broker.execute("sanji", req(decision="d1"), mview(), approval_id=other.id,
                          books_after=[book(T0 + 1)], now=T0).status == "REJECTED"
    with pytest.raises(PermissionDenied):
        broker.execute("gandalf", req(decision="d2"), mview(), approval_id=other.id, books_after=[book(T0 + 1)], now=T0)
    assert led.cash_c("paper") == 5000


def test_scenario_c_risk_blocks_even_an_approved_trade(world):
    log, led, limits, kill, broker = world
    ap = approve(log)
    r = broker.execute("sanji", req(qty=10), mview(), approval_id=ap.id, books_after=[book(T0 + 1)], now=T0)
    assert r.status == "REJECTED" and led.cash_c("paper") == 5000
    assert any(e.kind == E.RISK_WARNING for e in log.for_decision("d1"))
    assert led.order(r.order_id)["status"] == "REJECTED"


def test_scenario_d_bad_data_blocks_the_market(world):
    log, led, limits, kill, broker = world
    ap = approve(log)
    r = broker.execute("sanji", req(), mview(status="INVALID"), approval_id=ap.id, books_after=[book(T0 + 1)], now=T0)
    assert r.status == "REJECTED" and "data status is INVALID" in r.reason


def test_daily_loss_limit_counts_open_risk_and_settled_losses(world):
    log, led, limits, kill, broker = world
    for i, mk in enumerate(["M1", "M2", "M3"]):
        ap = approve(log, decision=f"d{i}", market=mk)
        r = broker.execute("sanji", OrderRequest("paper", mk, "yes", 45, 2, CLOSE + i, decision_id=f"d{i}"),
                           MarketView(mk, CLOSE + i, "VALID", book()), approval_id=ap.id, books_after=[book(T0 + 1)], now=T0)
        assert r.status == "FILLED", r.reason
        broker.settle(mk, "no", now=T0 + 10 + i)
    lost = -led.view("paper", T0 + 20).realized_today_c
    ap = approve(log, decision="d9", market="M9")
    r = broker.execute("sanji", OrderRequest("paper", "M9", "yes", 45, 2, CLOSE, decision_id="d9"),
                       MarketView("M9", CLOSE, "VALID", book(ts=T0 + 20)), approval_id=ap.id,
                       books_after=[book(T0 + 21)], now=T0 + 20)
    assert lost == 282 and r.status == "REJECTED" and "daily_loss" in [c for c, _ in r.verdict.reasons]


def test_running_out_refills_ten_dollars(con, tmp_path):
    log, led = EventLog(con), Ledger(con)
    limits = RiskLimits.load(tmp_path / "r.json")
    led.open_account("paper", 90, limits.refill_c, ts=T0 - 10)
    broker = PaperBroker(led, log, limits, KillSwitch(tmp_path / "K"))
    ap = approve(log)
    r = broker.execute("sanji", req(qty=1, limit=88), mview(book(yes_ask=88, no_ask=13)), approval_id=ap.id,
                       books_after=[book(T0 + 1, yes_ask=88, no_ask=13)], now=T0)
    assert r.status == "FILLED" and led.cash_c("paper") == 90 - 88 - 1
    broker.settle(MKT, "no", now=CLOSE)
    assert led.cash_c("paper") == 1 + 1000                    # 1c left could not buy anything: refilled $10
    assert [e.payload["amount_c"] for e in log.since(0) if e.kind == ACCOUNT_REFILLED] == [1000]
    assert led.view("paper", CLOSE).perf_c == -89 and led.audit("paper")["net_deposits_c"] == 1090


# ------------------------------------------------------------------ no way out to an exchange
def test_bunji_trader_has_no_network_code():
    banned = {"socket", "urllib", "http", "aiohttp", "requests", "websockets", "ssl", "btc15bot"}
    for f in (Path(__file__).resolve().parents[1] / "bunji_trader").glob("*.py"):
        if f.name == "reconcile.py":
            continue
        for node in ast.walk(ast.parse(f.read_text())):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                    [node.module or ""] if isinstance(node, ast.ImportFrom) and node.level == 0 else []
            for n in names:
                assert n.split(".")[0] not in banned, f"{f.name} imports {n}"

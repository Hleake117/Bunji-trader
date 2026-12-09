"""Phase 2: the crew and the decision pipeline, run through the spec's scenarios A-H and J."""
import json
import sqlite3

import pytest

from bunji_trader import events as E
from bunji_trader.crew import Chopper, Vegapunk
from bunji_trader.events import EventLog
from bunji_trader.fees import fee_cents
from bunji_trader.fills import OrderBook
from bunji_trader.ledger import Ledger
from bunji_trader.market import Snapshot
from bunji_trader.paper import PaperBroker
from bunji_trader.pipeline import DecisionPipeline, Outcome
from bunji_trader.risk import KillSwitch, RiskLimits
from bunji_trader.strategies import PROMOTE_CONFIRM, Registry, Strategy

T0 = 1_796_800_000.0
MKT = "KXBTC15M-TEST-00"


def book(ts=T0, yes_bid=44, no_bid=55, size=20):
    return OrderBook(ts, [(yes_bid, size)], [(no_bid, size)])        # YES ask = 100 - no_bid = 45


SERIES_INFO = {"fetched_ts": T0 - 600, "fee_type": "quadratic", "fee_multiplier": 1.0,
               "fee_rates": __import__("bunji_trader.fees", fromlist=["rates_for"]).rates_for("quadratic", 1.0),
               "settlement_sources": [{"name": "CF Benchmarks", "url": "https://www.cfbenchmarks.com/"}]}


def contract(open_ts):
    return {"fetched_ts": T0 - 60, "rules_primary": "If the BRTI 60-second average at close is above the open average, "
            "the market resolves to Yes.", "rules_secondary": "", "can_close_early": 0,
            "close_time_ts": open_ts + 900, "latest_expiration_time_ts": open_ts + 900 + 300}


def snap(market=MKT, p=0.52, mkt=0.445, minute=11, **kw):
    open_ts = T0 - minute * 60 - 5
    base = dict(market=market, series="KXBTC15M", coin="BTC", ts=T0, open_ts=open_ts, close_ts=open_ts + 900,
                book=book(), probs={"prod": p, "anchored": p, "market": mkt}, index_value=50_100.0, index_ts=T0,
                strike=50_000.0, sigma=0.5, contract=contract(open_ts), series_info=SERIES_INFO, settlement_index="BRTI")
    base.update(kw)
    return Snapshot(**base)


@pytest.fixture
def crew(tmp_path):
    con = sqlite3.connect(":memory:")
    log, led = EventLog(con), Ledger(con)
    limits = RiskLimits.load(tmp_path / "risk.json")
    led.open_account("paper", limits.initial_capital_c, limits.refill_c, ts=T0 - 86400 * 2)
    kill = KillSwitch(tmp_path / "KILL")
    reg = Registry(con)
    reg.add(Strategy("prod", "1.0", "Test production rule", "aragorn", "SHADOW", ["KXBTC15M"], "prod", 10, 14, 10, 90, 2.0,
                     evidence={"bets": 400, "edge_c": 2.5, "ci_low_c": 0.4, "ci_high_c": 4.6, "periods_positive": 3,
                               "pbo": 0.02, "source": "test fixture"}))
    reg.set_status("prod", "PAPER_PRODUCTION", who="owner", confirm=PROMOTE_CONFIRM, why="test")
    pipe = DecisionPipeline(con, log, led, PaperBroker(led, log, limits, kill), limits, kill, reg)
    return pipe


def only(recs, strategy):
    out = [r for r in recs if r["strategy"] == strategy]
    assert len(out) == 1, [(r["strategy"], r["outcome"]) for r in recs]
    return out[0]


def test_scenario_a_strong_opportunity_is_executed_and_reviewed(crew):
    recs = crew.cycle([snap()], T0, books_after={MKT: [book(T0 + 1)]})
    r = only(recs, "prod")
    assert r["outcome"] == "APPROVED" and r["execution"]["status"] == "FILLED" and r["execution"]["filled"] == 2
    assert set(r["supporters"]) >= {"franky", "law", "aragorn", "thorin", "usopp"}
    assert [s["stage"] for s in r["stages"]] == list(range(1, 11))
    assert crew.ledger.cash_c("paper") == 5000 - 94
    kinds = [e.kind for e in crew.log.for_decision(r["id"])]
    for k in ("TASK_ASSIGNED", "TECHNICAL_ANALYSIS", "NEWS_FINDING", "QUANT_VALIDATION", "MODEL_PREDICTION",
              "STRATEGY_PROPOSAL", "SKEPTIC_CHALLENGE", "RISK_ASSESSMENT", "EXECUTION_ASSESSMENT", "TRADE_APPROVAL",
              "PAPER_ORDER_SUBMITTED", "ORDER_FILLED", "DECISION_RECORDED"):
        assert k in kinds, k
    started = [e.agent for e in crew.log.since(0) if e.kind == E.AGENT_TASK_STARTED]
    done = [e.agent for e in crew.log.since(0) if e.kind == E.AGENT_TASK_COMPLETED]
    assert sorted(started) == sorted(done) and {"nami", "franky", "legolas", "robin", "aragorn", "vegapunk",
                                                 "law", "usopp", "thorin", "sanji"} <= set(started)
    crew.settle(MKT, "yes", T0 + 300)
    review = [e for e in crew.log.since(0) if e.kind == "PERFORMANCE_REVIEW" and e.decision_id == r["id"]][0]
    assert review.payload["data"]["verdict"] == "good decision, good outcome" and review.payload["data"]["realized_c"] == 106
    crew.ledger.audit("paper")


def test_shadow_strategies_never_trade_but_record_what_they_would_do(crew):
    recs = crew.cycle([snap()], T0, books_after={MKT: [book(T0 + 1)]})
    r = only(recs, "late_anchor")
    assert r["outcome"] == "NO_TRADE" and r["shadow"] and r["would_approve"] and "execution" not in r
    assert any("no validated" in c["text"] for c in r["concerns"])
    reviews = crew.settle(MKT, "no", T0 + 300)
    sh = [x for x in reviews if x["strategy"] == "late_anchor"][0]
    assert sh["shadow_pnl_c"] == -94          # 2 YES at 45c + 4c fee, lost


def test_scenario_b_usopp_finds_weaknesses(crew):
    cpi = [{"ts": T0 + 120, "name": "CPI", "kind": "cpi"}]
    recs = crew.cycle([snap(p=0.60, events=cpi)], T0, books_after={MKT: [book(T0 + 1)]})
    r = only(recs, "prod")
    assert r["outcome"] == "REJECTED" and "usopp" in r["opposers"]
    assert {c["severity"] for c in r["concerns"]} >= {"HIGH"} and crew.ledger.cash_c("paper") == 5000


def test_scenario_b_missing_information_means_more_research(crew):
    from bunji_trader.agents import Severity
    from bunji_trader.crew import Concern
    from bunji_trader.pipeline import Gandalf, Policy
    st = crew.registry.get("late_anchor")
    concerns = [Concern(Severity.HIGH, "no validated out-of-sample edge"), Concern(Severity.HIGH, "order-book depth unknown")]
    out, why, would = Gandalf.decide(strategy=st, proposal={"ev_c_per_contract": 5.0}, concerns=concerns, quant={},
                                     risk_ok=True, exec_ready=True, minute=11, policy=Policy())
    assert out == Outcome.NEEDS_MORE_RESEARCH and not would


def test_unknown_depth_never_reaches_an_order(crew):
    recs = crew.cycle([snap(depth_known=False)], T0)
    r = only(recs, "prod")                   # even a production strategy: the risk engine wants VALID data
    assert r["data_status"] == "WARNING" and r["outcome"] == "BLOCKED_BY_RISK"
    assert any(c == "data_quality" for c, _ in r["risk"]["reasons"]) and crew.ledger.cash_c("paper") == 5000


def test_scenario_c_thorin_blocks_and_nothing_executes(crew):
    led = crew.ledger
    for i in range(3):                       # $2.82 already lost today
        oid = led.submit("paper", f"OLD{i}", "yes", "taker", 45, 2, ts=T0 - 600)
        led.fill(oid, 45, 2, fee_cents(2, 45), "taker", ts=T0 - 600)
        led.settle(f"OLD{i}", "no", ts=T0 - 500)
    recs = crew.cycle([snap()], T0, books_after={MKT: [book(T0 + 1)]})
    r = only(recs, "prod")
    assert r["outcome"] == "BLOCKED_BY_RISK" and "thorin" in r["opposers"]
    assert any(c == "daily_loss" for c, _ in r["risk"]["reasons"])
    assert any(x.startswith("risk: today's losses") for x in r["reasons"])
    assert any(e.kind == "TRADE_REJECTION" and e.agent == "thorin" for e in crew.log.for_decision(r["id"]))
    assert led.cash_c("paper") == 5000 - 282


def test_thorin_resizes_when_a_smaller_order_fits(crew):
    led = crew.ledger
    oid = led.submit("paper", "OLD", "yes", "taker", 45, 2, ts=T0 - 600)
    led.fill(oid, 45, 2, fee_cents(2, 45), "taker", ts=T0 - 600)
    led.settle("OLD", "no", ts=T0 - 500)
    oid = led.submit("paper", "OLD2", "yes", "taker", 45, 3, ts=T0 - 600)
    led.fill(oid, 45, 2, fee_cents(2, 45), "taker", ts=T0 - 600)
    led.settle("OLD2", "no", ts=T0 - 500)    # $1.88 lost: $1.12 of today's limit left, so 2 contracts ($0.94) still fit
    oid = led.submit("paper", "OLD3", "yes", "taker", 20, 3, ts=T0 - 600)
    led.fill(oid, 20, 3, fee_cents(3, 20), "taker", ts=T0 - 600)
    led.settle("OLD3", "no", ts=T0 - 500)    # $0.63 more: $0.49 left, so only 1 contract ($0.47) fits
    recs = crew.cycle([snap()], T0, books_after={MKT: [book(T0 + 1)]})
    r = only(recs, "prod")
    assert r["outcome"] == "APPROVED" and r["risk"]["qty"] == 1 and r["risk"]["rounds"] == 2


@pytest.mark.parametrize("kw", [dict(book=book(ts=T0 - 30)), dict(book=OrderBook(T0, [(60, 5)], [(55, 5)])),
                                dict(index_ts=T0 - 60)])
def test_scenario_d_bad_data_blocks_the_market(crew, kw):
    recs = crew.cycle([snap(**kw)], T0)
    assert recs and all(r["outcome"] == "BLOCKED_BY_DATA_QUALITY" for r in recs)
    assert crew.ledger.cash_c("paper") == 5000


def test_scenario_e_overfit_model_stays_experimental(crew):
    v = Vegapunk.evaluate(train_score=0.71, test_score=0.49, baseline_test_score=0.50)
    assert not v["beats_baseline_out_of_sample"] and "EXPERIMENTAL" in v["verdict"]
    crew.registry.add(Strategy("ml_overfit", "0.1", "Overfit model", "vegapunk", "EXPERIMENTAL", ["KXBTC15M"], "ml",
                               10, 14, 10, 90, 2.0, evidence={"bets": 900, "edge_c": -0.3, "ci_low_c": -1.9,
                                                              "periods_positive": 0, "pbo": 0.6}))
    with pytest.raises(PermissionError, match="evidence"):
        crew.registry.set_status("ml_overfit", "VALIDATED", who="owner", confirm=PROMOTE_CONFIRM, why="try")
    with pytest.raises(PermissionError):
        crew.registry.set_status("prod", "SHADOW", who="gandalf", confirm=PROMOTE_CONFIRM, why="agent")
    assert crew.registry.get("ml_overfit").status == "EXPERIMENTAL"


def test_scenario_f_a_good_decision_can_lose(crew):
    r = only(crew.cycle([snap()], T0, books_after={MKT: [book(T0 + 1)]}), "prod")
    crew.settle(MKT, "no", T0 + 300)
    rv = [e for e in crew.log.since(0) if e.kind == "PERFORMANCE_REVIEW" and e.decision_id == r["id"]][0].payload["data"]
    assert rv["verdict"].startswith("good decision, losing outcome") and rv["realized_c"] == -94


def test_scenario_g_a_profitable_bad_decision_is_called_luck(crew):
    rec = {"market": MKT, "strategy": "prod", "outcome": "APPROVED", "policy_followed": True,
           "proposal": {"direction": "yes", "ev_c_per_contract": -3.0},
           "concerns": [{"severity": "HIGH", "text": "a scheduled release falls inside the window"}]}
    ev = Chopper(crew.log).review(rec, "yes", 106, "dG")
    assert ev.payload["data"]["verdict"] == "poor decision, profitable outcome: luck, not skill"
    lesson = [e for e in crew.log.since(0) if e.kind == "LESSON_LEARNED"][0]
    assert "not evidence" in lesson.payload["findings"]


def test_scenario_h_data_provider_down_pauses_new_orders(crew):
    recs = crew.cycle([snap(feeds_ok={"kalshi": False, "index": True})], T0)
    assert all(r["outcome"] == "BLOCKED_BY_DATA_QUALITY" for r in recs) and crew.paused
    fails = [e for e in crew.log.since(0) if e.kind == E.SYSTEM_FAILURE]
    assert fails and "kalshi" in fails[0].payload["reason"]
    recs = crew.cycle([snap(market="KXBTC15M-TEST-01")], T0 + 1, books_after={"KXBTC15M-TEST-01": [book(T0 + 2)]})
    assert crew.paused is None and only(recs, "prod")["outcome"] == "APPROVED"


def test_scenario_j_no_opportunity_means_no_decisions(crew):
    recs = crew.cycle([snap(p=0.45, mkt=0.445)], T0)
    assert recs == []
    last = [e for e in crew.log.since(0) if e.agent == "nami" and e.kind == "RESEARCH_RESULT"][-1]
    assert "nothing met the criteria" in last.payload["findings"]
    assert crew.con.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == 0


def test_decision_records_are_immutable(crew):
    crew.cycle([snap()], T0, books_after={MKT: [book(T0 + 1)]})
    with pytest.raises(sqlite3.DatabaseError):
        crew.con.execute("UPDATE decisions SET outcome = 'APPROVED'")
    with pytest.raises(sqlite3.DatabaseError):
        crew.con.execute("DELETE FROM decisions")


def test_one_bet_per_market_per_strategy(crew):
    crew.cycle([snap()], T0, books_after={MKT: [book(T0 + 1)]})
    again = crew.cycle([snap(minute=12)], T0 + 60, books_after={MKT: [book(T0 + 61)]})
    assert not any(r["strategy"] in ("prod", "late_anchor") for r in again)


def test_chopper_reviews_a_non_trade_as_a_non_trade(crew):
    cpi = [{"ts": T0 + 120, "name": "CPI", "kind": "cpi"}]
    r = only(crew.cycle([snap(p=0.60, events=cpi)], T0), "prod")
    crew.settle(MKT, "yes", T0 + 300)
    rv = [e for e in crew.log.since(0) if e.kind == "PERFORMANCE_REVIEW" and e.decision_id == r["id"]][0].payload["data"]
    assert rv["quality"] == "no trade" and rv["verdict"].startswith("no trade (REJECTED)") and rv["realized_c"] is None


def test_no_contract_rules_no_trade(crew):
    r = only(crew.cycle([snap(contract=None)], T0, books_after={MKT: [book(T0 + 1)]}), "prod")
    assert r["data_status"] == "WARNING" and r["outcome"] == "BLOCKED_BY_RISK"


def test_unknown_fee_structure_blocks_the_market(crew):
    flat = {**SERIES_INFO, "fee_type": "flat", "fee_rates": None}
    recs = crew.cycle([snap(series_info=flat)], T0)
    assert all(r["outcome"] == "BLOCKED_BY_DATA_QUALITY" for r in recs) and recs


def test_robin_quotes_the_real_rules(crew):
    r = only(crew.cycle([snap()], T0, books_after={MKT: [book(T0 + 1)]}), "prod")
    news = [e for e in crew.log.for_decision(r["id"]) if e.kind == "NEWS_FINDING"][0].payload
    assert "BRTI 60-second average" in news["findings"] and news["data"]["rules_fetched"]
    assert any(e.get("status") == "official contract text" for e in news["evidence"])

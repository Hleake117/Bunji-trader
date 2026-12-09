"""Bunji trades on paper only (Bunji Trader rules 1-3 and 11).

These tests fail the build if any code could send an order to Kalshi: no order endpoints, no write
requests to the trade API, no real-money settings, and a config that still says "live" loads as paper.
"""
import ast
import json
import re
from pathlib import Path

import pytest

PKG = Path(__file__).resolve().parents[1] / "btc15bot"
SOURCES = {p.name: p.read_text() for p in PKG.glob("*.py")}


def test_no_real_money_module():
    assert "live.py" not in SOURCES
    for name, src in SOURCES.items():
        assert "LiveTrader" not in src, name


@pytest.mark.parametrize("pattern", [r"/portfolio/orders", r"/portfolio/events/orders", r"/orders/batched",
                                     r"amend", r"decrease", r"client_order_id"])
def test_no_order_endpoints(pattern):
    hits = [n for n, s in SOURCES.items() if re.search(pattern, s)]
    assert hits == [], f"{pattern!r} found in {hits}"


def test_no_write_requests_to_kalshi():
    """Every HTTP call to Kalshi is a GET. The only signed non-GET traffic is the WebSocket login."""
    for name, src in SOURCES.items():
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                    and node.func.attr in ("post", "put", "delete", "patch"):
                seg = ast.get_source_segment(src, node) or ""
                assert "kalshi" not in seg.lower() and "self.base" not in seg, f"{name}: {seg[:120]}"
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "request":
                seg = ast.get_source_segment(src, node) or ""
                pytest.fail(f"{name}: generic request() call could send any method: {seg[:120]}")
        for m in re.finditer(r"headers\(\s*['\"](POST|PUT|DELETE|PATCH)['\"]", src):
            pytest.fail(f"{name}: signs a {m.group(1)} request")


def test_config_has_no_real_money_settings(tmp_path):
    from btc15bot.config import Config
    assert not [f for f in Config.__dataclass_fields__ if f.startswith("live_")]
    p = tmp_path / "config.json"
    p.write_text(json.dumps({"mode": "live", "live_trading": True, "live_max_bet_dollars": 100}))
    cfg = Config.load(p)
    assert cfg.mode == "paper"
    p.write_text(json.dumps({"live_trading": True}))
    assert Config.load(p).mode == "paper"


def test_engine_refuses_live_mode():
    from btc15bot.config import Config
    from btc15bot.engine import Engine
    cfg = Config()
    cfg.db_path = ":memory:"
    cfg.coins = ["BTC"]
    e = Engine(cfg)
    with pytest.raises(ValueError):
        e.set_mode("live")
    assert e.cfg.mode == "paper" and not hasattr(e, "live")

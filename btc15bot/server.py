"""Local app server (127.0.0.1 only): serves the interface in web/ and a JSON API for it."""
from __future__ import annotations

import json
import math
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from aiohttp import web

from .coins import COINS, ORDER, coin_of, paths
from .edge import TrendBook, edge_stats

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
ET = ZoneInfo("America/New_York")
EDITABLE = {"stake_dollars": float, "min_edge": float, "entry_min_secs_in": int, "entry_max_secs_in": int,
            "min_price": float, "max_price": float, "trade_hours_et": list, "daily_loss_limit_dollars": float,
            "auto_tune": bool, "call_minute": int, "live_max_bet_dollars": float,
            "live_daily_loss_dollars": float, "live_total_budget_dollars": float, "live_strategy": str,
            "maker_enabled": bool, "maker_edge": float, "maker_min_minute": int, "maker_max_minute": int,
            "maker_reprice": bool, "maker_keep_edge": float, "live_requires_edge": bool, "news_stand_aside": bool, "live_requires_gate": bool,
            "max_same_direction_per_window": int, "live_loss_streak_halt": int}
COIN_LISTS = ("coins", "live_coins")


def coin_filter(req) -> str | None:
    c = (req.query.get("coin") or "ALL").upper()
    return c if c in COINS else None


def day_et(ts):
    return datetime.fromtimestamp(ts, ET).strftime("%Y-%m-%d")


def rows(con, sql, args=()):
    return [dict(r) for r in con.execute(sql, args).fetchall()]


def trade_stats(trades):
    settled = [t for t in trades if t.get("pnl") is not None]
    wins = [t for t in settled if t["pnl"] > 0]
    staked = sum(t["staked"] for t in settled)
    pnl = sum(t["pnl"] for t in settled)
    gross_win = sum(t["pnl"] for t in wins)
    gross_loss = -sum(t["pnl"] for t in settled if t["pnl"] <= 0)
    eq, peak, mdd = 0.0, 0.0, 0.0
    for t in sorted(settled, key=lambda x: x["ts"]):
        eq += t["pnl"]
        peak = max(peak, eq)
        mdd = max(mdd, peak - eq)
    streak, cur = 0, None
    for t in sorted(settled, key=lambda x: -x["ts"]):
        w = t["pnl"] > 0
        if cur is None:
            cur = w
        if w != cur:
            break
        streak += 1
    return {"bets": len(trades), "settled": len(settled), "open": len(trades) - len(settled),
            "wins": len(wins), "losses": len(settled) - len(wins),
            "win_rate": round(len(wins) / len(settled), 4) if settled else None,
            "pnl": round(pnl, 2), "staked": round(staked, 2), "roi": round(pnl / staked, 4) if staked else None,
            "avg_win": round(gross_win / len(wins), 2) if wins else None,
            "avg_loss": round(-gross_loss / (len(settled) - len(wins)), 2) if len(settled) > len(wins) else None,
            "profit_factor": round(gross_win / gross_loss, 2) if gross_loss else None,
            "max_drawdown": round(mdd, 2), "streak": streak, "streak_kind": "win" if cur else "loss" if cur is not None else None,
            "avg_price": round(sum(t["price"] for t in trades) / len(trades), 3) if trades else None,
            "avg_edge": round(sum((t.get("edge") or 0) for t in trades) / len(trades), 4) if trades else None}


def group(trades, key):
    out = {}
    for t in trades:
        if t.get("pnl") is None:
            continue
        g = out.setdefault(key(t), {"n": 0, "wins": 0, "pnl": 0.0, "staked": 0.0})
        g["n"] += 1
        g["wins"] += t["pnl"] > 0
        g["pnl"] += t["pnl"]
        g["staked"] += t["staked"]
    return [{"key": k, "n": v["n"], "win_rate": round(v["wins"] / v["n"], 3), "pnl": round(v["pnl"], 2),
             "roi": round(v["pnl"] / v["staked"], 4) if v["staked"] else None} for k, v in sorted(out.items())]


def load_trades(con, mode, coin=None):
    trades = _load_trades(con, mode)
    for t in trades:
        t["coin"] = coin_of(t["ticker"])
    return [t for t in trades if coin is None or t["coin"] == coin]


def _load_trades(con, mode):
    if mode == "forward":
        trades = rows(con, "SELECT id, ts, ticker, side, price, contracts, fee, pnl, result, p_model, edge, minute, "
                           "rule, version FROM forward_trades ORDER BY ts DESC")
        for t in trades:
            t["staked"] = round((t["price"] or 0) * (t["contracts"] or 0) + (t["fee"] or 0), 2)
            t["day"] = day_et(t["ts"])
            t["hour"] = datetime.fromtimestamp(t["ts"], ET).hour
        return trades
    if mode == "maker":
        trades = rows(con, "SELECT id, COALESCE(fill_ts, ts) ts, ticker, side, price, contracts, 0.0 fee, pnl, result, "
                           "prob p_model, edge, minute, diagnosis, tags, replaced, first_price FROM maker_orders WHERE status='filled' ORDER BY ts DESC")
        for t in trades:
            t["p_model"] = t["p_model"] if t["side"] == "yes" else 1 - t["p_model"]
    elif mode == "live":
        try:
            lv = rows(con, "SELECT rowid id, ts, ticker, side, avg_price price, filled contracts, fee, pnl, result, "
                           "status, error, kind FROM live_orders ORDER BY ts DESC")
        except Exception:
            lv = []
        out = []
        for t in lv:
            if not t["contracts"]:
                continue
            p = con.execute("SELECT p_model, edge, minute, diagnosis, tags FROM paper_trades WHERE ticker=? ORDER BY ts LIMIT 1",
                            (t["ticker"],)).fetchone()
            t.update(dict(p) if p else {})
            out.append(t)
        trades = out
    if mode == "paper":
        trades = rows(con, "SELECT id, ts, ticker, side, price, contracts, fee, pnl, result, p_model, edge, secs_in, "
                           "minute, diagnosis, tags, mode FROM paper_trades WHERE COALESCE(mode,'') != 'void' ORDER BY ts DESC")
    for t in trades:
        t["staked"] = round((t["price"] or 0) * (t["contracts"] or 0) + (t["fee"] or 0), 2)
        t["day"] = day_et(t["ts"])
        t["hour"] = datetime.fromtimestamp(t["ts"], ET).hour
    return trades


@web.middleware
async def no_cache(request, handler):
    resp = await handler(request)
    resp.headers["Cache-Control"] = "no-cache"        # always pick up app updates
    return resp


def make_app(eng) -> web.Application:
    app = web.Application(middlewares=[no_cache])
    con = eng.con

    async def index(_):
        return web.FileResponse(WEB / "index.html", headers={"Cache-Control": "no-store"})

    async def state(_):
        cfg = eng.cfg
        today = [t for t in load_trades(con, "paper") if t["day"] == day_et(time.time())]
        bal = (eng.account.get("balance") or {})
        spec = eng.predictor.spec
        build = max(f.stat().st_mtime for f in WEB.glob("*.*"))
        return web.json_response({
            "build": build, "mode": cfg.mode, "now": time.time(), "uptime": time.time() - eng.status["started"],
            "coins": [{"coin": c, "name": cs.info["name"], "index": cs.index, "dp": cs.info["dp"],
                       "ok": bool(eng.stream and eng.stream.fresh_index(cs.index)), "current": cs.current,
                       "kalshi": bool(cs.kalshi_ok or (eng.stream and cs.current and eng.stream.fresh_quote(cs.current, 60))),
                       "verdict": cs.predictor.spec.get("verdict"), "model": cs.predictor.spec.get("kind")}
                      for c, cs in eng.coins.items()],
            "feeds": {"brti": bool(eng.stream and eng.stream.fresh_brti()), "kalshi": bool(eng.status.get("kalshi_ok") or (eng.stream and eng.current
                                and eng.stream.fresh_quote(eng.current, 60))),
                      "exchanges": {k: (time.time() - v[0] < 10) for k, v in eng.book.last.items()}},
            "balance": bal.get("balance_dollars"), "portfolio": bal.get("portfolio_value_dollars"),
            "model": {"kind": spec.get("kind"), "version": spec.get("version"), "verdict": spec.get("verdict"),
                      "watchouts": len(spec.get("filters", []))},
            "learning": eng.status.get("learning"), "rules": eng.rules(),
            "today": trade_stats(today), "key": bool(eng.signer)})

    def series_for(w, now, cs):
        """Whole-window series from saved data, so restarts don't leave gaps: [t, index, bid, ask, p]."""
        q = {int(r["ts"]): r for r in rows(con, "SELECT ts, yes_bid, yes_ask, p_up FROM quotes WHERE ticker=? ORDER BY ts",
                                             (w["ticker"],))}
        out, last = [], None
        for t in range(int(w["open"]), int(min(now, w["close"])) + 1):
            b = cs.buf.v.get(t)
            if t in q:
                last = q[t]
            if b is None:
                continue
            out.append([t, round(b, cs.info["dp"] + 2), last["yes_bid"] if last else None, last["yes_ask"] if last else None,
                        round(last["p_up"], 4) if last and last["p_up"] is not None else None])
        return out

    async def live(req):
        now = time.time()
        cs = eng.coin(coin_filter(req) or "BTC")
        eng.status["live_viewed"] = now
        eng.status["live_coin"] = cs.coin
        tk = cs.current
        w = eng.windows.get(tk) if tk else None
        out = {"now": now, "coin": cs.coin, "name": cs.info["name"], "index": cs.index, "dp": cs.info["dp"], "window": None,
               "orderbook": eng.orderbook if eng.orderbook.get("ticker") == tk else None,
               "events": list(eng.events)[:40]}
        if w:
            last = w.get("last") or {}
            f = last.get("f") or {}
            out["window"] = {
                "ticker": tk, "open": w["open"], "close": w["close"], "strike": w.get("strike"),
                "series": series_for(w, now, cs),
                "entries": w.get("entries", []), "decision": w.get("decision"), "edge": w.get("edge"),
                "maker": {k: w["maker"][k] for k in ("side", "price", "status", "ts")} | {"fill_ts": w["maker"].get("fill_ts"),
                          "replaced": w["maker"].get("replaced", 0), "first_price": w["maker"].get("first_price")} if w.get("maker") else None,
                "now": {"S": last.get("S"), "p": last.get("p"), "bid": last.get("bid"), "ask": last.get("ask"),
                        "tau": last.get("tau"), "sig": f.get("sig"), "z": f.get("z"), "mom60": f.get("mom60"),
                        "vol_ratio": f.get("vol_ratio"), "p_base": f.get("p_base")},
                "final_avg": eng.stream.final_avg_for(cs.index) if eng.stream else None,
            }
        recent = rows(con, "SELECT c.ticker, c.close_ts, c.strike, c.call, c.p_model, c.bet_side, c.result, c.correct "
                           "FROM calls c WHERE c.ticker LIKE ? ORDER BY c.close_ts DESC LIMIT 16", (cs.series + "-%",))
        for r in recent:
            p = con.execute("SELECT pnl FROM paper_trades WHERE ticker=?", (r["ticker"],)).fetchone()
            r["pnl"] = p["pnl"] if p else None
        out["recent"] = recent
        return web.json_response(out)

    async def board(_):
        """One line per coin for the Live page's coin strip."""
        now, out = time.time(), []
        for c, cs in eng.coins.items():
            w = eng.windows.get(cs.current) if cs.current else None
            last = (w or {}).get("last") or {}
            mo = (w or {}).get("maker")
            out.append({"coin": c, "name": cs.info["name"], "dp": cs.info["dp"], "ticker": cs.current,
                        "close": w["close"] if w else None, "S": last.get("S"), "K": w.get("strike") if w else None,
                        "p": last.get("p"), "bid": last.get("bid"), "ask": last.get("ask"),
                        "decision": w.get("decision") if w else None,
                        "maker": {"side": mo["side"], "price": mo["price"], "status": mo["status"]} if mo else None,
                        "entries": len(w.get("entries", [])) if w else 0,
                        "ok": bool(eng.stream and eng.stream.fresh_index(cs.index))})
        return web.json_response({"now": now, "coins": out})

    trend_book = TrendBook(con)

    async def performance(req):
        mode = req.query.get("mode", "paper")
        coin = coin_filter(req)
        trades = load_trades(con, mode, coin)
        for t in trades:
            if t.get("pnl") is not None and "trend" not in t:
                t["trend"] = trend_book.relation(t)
        def split(key, order):
            gs = {}
            for t in trades:
                if t.get("pnl") is not None:
                    gs.setdefault(key(t), []).append(t)
            return [{"key": k, **edge_stats(gs[k])} for k in order if k in gs]
        settled = sorted([t for t in trades if t.get("pnl") is not None], key=lambda t: t["ts"])
        eq, curve = 0.0, []
        for t in settled:
            eq += t["pnl"]
            curve.append([t["ts"], round(eq, 2)])
        days = group(trades, lambda t: t["day"])
        meta = None
        if mode == "maker":
            meta = {r["status"]: r["n"] for r in rows(con, "SELECT status, COUNT(*) n FROM maker_orders WHERE ticker LIKE ? "
                                                          "GROUP BY status", ((COINS[coin]["series"] if coin else "") + "%",))}
        return web.json_response({"orders": meta, "edge": edge_stats(trades),
            "edge_side": split(lambda t: "Up bets" if t["side"] == "yes" else "Down bets", ["Up bets", "Down bets"]),
            "edge_trend": split(lambda t: t.get("trend"), ["with the market", "against the market", "flat market", "unknown"]),
            "edge_price": split(lambda t: "under 35¢" if t["price"] < 0.35 else "35–65¢" if t["price"] <= 0.65 else "over 65¢",
                                ["under 35¢", "35–65¢", "over 65¢"]),
            "mode": mode, "stats": trade_stats(trades), "curve": curve, "days": days,
            "by_hour": group(trades, lambda t: t["hour"]),
            "by_minute": group(trades, lambda t: t.get("minute") if t.get("minute") is not None else int((t.get("secs_in") or 0) // 60)),
            "by_side": group(trades, lambda t: "UP" if t["side"] == "yes" else "DOWN"),
            "by_coin": group(trades, lambda t: t["coin"]),
            "by_price": group(trades, lambda t: f"{int(t['price']*10)*10}–{int(t['price']*10)*10+9}¢"),
            "trades": trades[:500]})

    async def calls(req):
        coin = coin_filter(req)
        like = (COINS[coin]["series"] + "-%") if coin else "%"
        cs = rows(con, "SELECT c.*, COALESCE(c.bet_side, (SELECT p.side FROM paper_trades p WHERE p.ticker=c.ticker "
                       "ORDER BY p.ts LIMIT 1)) AS bet_side FROM calls c WHERE c.ticker LIKE ? ORDER BY c.close_ts DESC", (like,))
        for c in cs:
            c["coin"] = coin_of(c["ticker"])
        done = [c for c in cs if c["result"]]
        right = sum(c["correct"] for c in done)
        mright = sum(c["market_correct"] or 0 for c in done)
        brier_m = sum((c["p_model"] - (c["result"] == "yes")) ** 2 for c in done) / len(done) if done else None
        brier_k = sum((c["p_market"] - (c["result"] == "yes")) ** 2 for c in done) / len(done) if done else None
        bins = []
        sn = rows(con, "SELECT s.p_model, s.bid, s.ask, r.result FROM snaps s JOIN results r ON r.ticker=s.ticker "
                       "WHERE s.ticker LIKE ?", (like,))
        for i in range(10):
            lo, hi = i / 10, (i + 1) / 10
            a = [x for x in sn if lo <= x["p_model"] < hi]
            b = [x for x in sn if lo <= (x["bid"] + x["ask"]) / 2 < hi]
            bins.append({"bin": round(lo + 0.05, 2), "model_n": len(a),
                         "model_actual": round(sum(x["result"] == "yes" for x in a) / len(a), 3) if a else None,
                         "market_n": len(b), "market_actual": round(sum(x["result"] == "yes" for x in b) / len(b), 3) if b else None})
        conf = []
        for lo, hi, label in ((0.5, 0.6, "50–60%"), (0.6, 0.7, "60–70%"), (0.7, 0.8, "70–80%"), (0.8, 0.9, "80–90%"), (0.9, 1.01, "90%+")):
            g = [c for c in done if lo <= max(c["p_model"], 1 - c["p_model"]) < hi]
            conf.append({"label": label, "n": len(g), "accuracy": round(sum(c["correct"] for c in g) / len(g), 3) if g else None})
        streak, cur = 0, None
        for c in done:
            if cur is None:
                cur = c["correct"]
            if c["correct"] != cur:
                break
            streak += 1
        return web.json_response({
            "total": len(done), "right": right, "wrong": len(done) - right,
            "accuracy": round(right / len(done), 4) if done else None,
            "market_accuracy": round(mright / len(done), 4) if done else None,
            "brier_model": round(brier_m, 4) if brier_m is not None else None,
            "brier_market": round(brier_k, 4) if brier_k is not None else None,
            "streak": streak, "streak_kind": "right" if cur else "wrong" if cur is not None else None,
            "calibration": bins, "by_confidence": conf, "calls": cs[:300],
            "by_coin": [{"coin": c, "n": len(g), "accuracy": round(sum(x["correct"] for x in g) / len(g), 3) if g else None,
                         "market_accuracy": round(sum(x["market_correct"] or 0 for x in g) / len(g), 3) if g else None}
                        for c in ORDER for g in [[x for x in done if x["coin"] == c]] if g]})

    def report(coin="BTC"):
        p = paths(coin)["learn"]
        try:
            return json.loads(p.read_text()) if p.exists() else None
        except Exception:
            return None

    def forward_stats(coin):
        fw = [t for t in load_trades(con, "forward", coin) if t.get("pnl") is not None]
        if not fw:
            return {"bets": 0}
        pnl = [t["pnl"] for t in fw]
        st = sum(t["staked"] for t in fw)
        m = sum(pnl) / len(pnl)
        sd = (sum((x - m) ** 2 for x in pnl) / (len(pnl) - 1)) ** 0.5 if len(pnl) > 2 else 0
        return {"bets": len(fw), "pnl": round(sum(pnl), 2), "roi": round(sum(pnl) / st, 4) if st else None,
                "win_rate": round(sum(1 for x in pnl if x > 0) / len(pnl), 3), "since": min(t["ts"] for t in fw),
                "t": round(m / (sd / len(pnl) ** 0.5), 2) if sd else None}

    def overview():
        out = []
        for c in eng.coins:
            r = report(c) or {}
            mk = paths(c)["maker"]
            try:
                m = json.loads(mk.read_text()) if mk.exists() else {}
            except Exception:
                m = {}
            best = ((r.get("strategy") or {}).get("best") or {})
            out.append({"coin": c, "windows": (r.get("data") or {}).get("windows"), "verdict": r.get("verdict"),
                        "skipped": r.get("skipped"), "champion": r.get("champion"),
                        "test": best.get("test"), "val": best.get("val"),
                        "model_ll": ((r.get("models") or {}).get(r.get("champion") or "", {}) or {}).get("test", {}).get("logloss"),
                        "market_ll": ((r.get("models") or {}).get("market") or {}).get("test", {}).get("logloss"),
                        "maker": (m.get("current") or {}).get("all"), "maker_windows": m.get("windows"),
                        "forward": forward_stats(c)})
        return out

    async def insights(req):
        coin = coin_filter(req) or "BTC"
        like = COINS[coin]["series"] + "-%"
        rep = report(coin)
        losses = rows(con, "SELECT id, ts, ticker, side, price, contracts, pnl, p_model, edge, diagnosis, tags, mode "
                           "FROM paper_trades WHERE pnl < 0 AND ticker LIKE ? AND COALESCE(mode,'') != 'void' "
                           "ORDER BY ts DESC LIMIT 60", (like,))
        settled = rows(con, "SELECT pnl, tags FROM paper_trades WHERE pnl IS NOT NULL AND ticker LIKE ? "
                            "AND COALESCE(mode,'') != 'void'", (like,))
        tagc = {}
        for t in settled:
            for tag in json.loads(t["tags"] or "[]"):
                g = tagc.setdefault(tag, {"n": 0, "losses": 0, "pnl": 0.0})
                g["n"] += 1
                g["losses"] += t["pnl"] <= 0
                g["pnl"] += t["pnl"]
        nl = sum(1 for t in settled if t["pnl"] <= 0)
        own = [{"tag": k, "n": v["n"], "loss_rate": round(v["losses"] / v["n"], 3), "pnl": round(v["pnl"], 2),
                "share_of_losses": round(v["losses"] / nl, 3) if nl else None} for k, v in tagc.items()]
        return web.json_response({"coin": coin, "overview": overview(),
                                  "report": rep and {k: rep.get(k) for k in ("diagnosis", "watchouts", "verdict", "skipped",
                                                                         "champion", "models", "data", "generated", "strategy",
                                                                         "vol_model", "leader", "beats_market")},
                                  "own_tags": sorted(own, key=lambda x: -(x["share_of_losses"] or 0)),
                                  "losses": losses, "model": eng.coin(coin).predictor.spec | {"coef": None, "mu": None, "sd": None,
                                                                                         "vol_model": None},
                                  "rules": eng.rules(coin), "learning": eng.status.get("learning")})

    async def research(req):
        coin = coin_filter(req) or "BTC"
        rep = report(coin) or {}
        mk = paths(coin)["maker"]
        try:
            rep["maker"] = json.loads(mk.read_text()) if mk.exists() else None
        except Exception:
            rep["maker"] = None
        rep["coin"], rep["overview"], rep["incentives"] = coin, overview(), eng.incentives
        rep["forward"] = forward_stats(coin)
        pr = ROOT / "data" / "pooled_report.json"
        try:
            rep["pooled"] = json.loads(pr.read_text()) if pr.exists() else None
        except Exception:
            rep["pooled"] = None
        return web.json_response(rep)

    async def account(_):
        return web.json_response(eng.account)

    async def get_settings(_):
        from dataclasses import asdict
        return web.json_response({"config": asdict(eng.cfg), "rules": eng.rules()})

    async def post_settings(req):
        body = await req.json()
        if "mode" in body:
            m = body["mode"]
            if m not in ("paused", "paper", "live"):
                return web.json_response({"error": "unknown mode"}, status=400)
            if m == "live" and body.get("confirm") != "LIVE":
                return web.json_response({"error": "Type LIVE to confirm real-money trading"}, status=400)
            if m == "live" and not eng.signer:
                return web.json_response({"error": "No Kalshi API key found"}, status=400)
            eng.set_mode(m)
        if body.get("live_strategy") not in (None, "resting", "taker"):
            return web.json_response({"error": "unknown strategy"}, status=400)
        for k in COIN_LISTS:
            if k in body:
                v = [c for c in ORDER if c in {str(x).upper() for x in body[k]}]
                if k == "coins" and not v:
                    return web.json_response({"error": "Pick at least one coin"}, status=400)
                setattr(eng.cfg, k, v)
        for k, typ in EDITABLE.items():
            if k in body:
                v = body[k]
                setattr(eng.cfg, k, typ(v) if typ is not list else [int(x) for x in v])
        eng.cfg.save()
        from dataclasses import asdict
        return web.json_response({"ok": True, "config": asdict(eng.cfg), "rules": eng.rules()})

    def data_status():
        import sqlite3
        out = []
        tsec = {}
        tp = ROOT / "data" / "tsec.sqlite"
        if tp.exists():
            try:
                c = sqlite3.connect(f"file:{tp}?mode=ro", uri=True, timeout=5)
                tsec = {r[0]: r[1] for r in c.execute("SELECT substr(ticker,1,instr(ticker,'-')-1), COUNT(*) FROM tsec_done GROUP BY 1")}
                c.close()
            except Exception:
                pass
        for coin in ORDER:
            hp = paths(coin)["hist"]
            row = {"coin": coin, "series": COINS[coin]["series"], "index": COINS[coin]["index"],
                   "trade_windows": tsec.get(COINS[coin]["series"], 0), "tracked": coin in eng.coins}
            if hp.exists():
                try:
                    c = sqlite3.connect(f"file:{hp}?mode=ro", uri=True, timeout=5)
                    n, lo, hi = c.execute("SELECT COUNT(*), MIN(close_ts), MAX(close_ts) FROM markets").fetchone()
                    row.update(markets=n, first=lo, last=hi,
                               priced=c.execute("SELECT COUNT(*) FROM candles_done").fetchone()[0],
                               index_hours=c.execute("SELECT COUNT(*) FROM brti_hours").fetchone()[0])
                    c.close()
                except Exception as e:
                    row["error"] = str(e)[:120]
            try:
                r = json.loads(paths(coin)["learn"].read_text())
                row.update(trained=r.get("generated"), trained_windows=(r.get("data") or {}).get("windows"),
                           verdict=r.get("verdict") or r.get("skipped"))
            except Exception:
                pass
            out.append(row)
        logs = []
        for name, label in (("coins_download_log.txt", "Other coins"), ("history120_log.txt", "Bitcoin history"),
                            ("trades_log.txt", "Bitcoin trades")):
            lp = ROOT / "data" / name
            if lp.exists():
                txt = lp.read_bytes()[-4000:].decode(errors="replace").replace("\r", "\n")
                lines = [l.strip() for l in txt.splitlines() if l.strip()]
                step = next((l for l in reversed(lines) if l.startswith("---") or l.startswith("Downloading")), None)
                logs.append({"name": label, "updated": lp.stat().st_mtime, "running": time.time() - lp.stat().st_mtime < 180,
                             "step": step, "last": lines[-1] if lines else None})
        return {"coins": out, "downloads": logs, "now": time.time()}

    async def data(_):
        return web.json_response(data_status())

    def export_csv(mode, coin):
        import csv
        import io
        trades = sorted(load_trades(con, mode, coin), key=lambda t: t["ts"])
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["time_et", "coin", "ticker", "side", "price", "contracts", "fee", "staked", "model_prob", "edge",
                    "result", "profit"])
        for t in trades:
            w.writerow([datetime.fromtimestamp(t["ts"], ET).strftime("%Y-%m-%d %H:%M:%S"), t.get("coin"), t["ticker"],
                        "UP" if t["side"] == "yes" else "DOWN", t["price"], t["contracts"], t.get("fee"), t.get("staked"),
                        t.get("p_model"), t.get("edge"), t.get("result"), t.get("pnl")])
        name = f"bunji-{mode}-{(coin or 'all').lower()}-{datetime.now(ET).strftime('%Y%m%d-%H%M')}.csv"
        return name, buf.getvalue(), len(trades)

    async def export_save(req):
        """Save the CSV into the Bunji folder's Exports and show it in Finder."""
        import asyncio as _a
        import sys
        body = await req.json()
        mode = body.get("mode", "paper")
        coin = (body.get("coin") or "ALL").upper()
        name, text, n = export_csv(mode, coin if coin in COINS else None)
        folder = ROOT.parent / "Exports"
        folder.mkdir(exist_ok=True)
        path = folder / name
        path.write_text(text)
        if sys.platform == "darwin":
            await _a.create_subprocess_exec("open", "-R", str(path))
        return web.json_response({"ok": True, "path": str(path), "rows": n, "name": name})

    async def export(req):
        import csv
        import io
        mode = req.query.get("mode", "paper")
        coin = coin_filter(req)
        trades = sorted(load_trades(con, mode, coin), key=lambda t: t["ts"])
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["time_et", "coin", "ticker", "side", "price", "contracts", "fee", "staked", "model_prob", "edge",
                    "result", "profit"])
        for t in trades:
            w.writerow([datetime.fromtimestamp(t["ts"], ET).strftime("%Y-%m-%d %H:%M:%S"), t.get("coin"), t["ticker"],
                        "UP" if t["side"] == "yes" else "DOWN", t["price"], t["contracts"], t.get("fee"), t.get("staked"),
                        t.get("p_model"), t.get("edge"), t.get("result"), t.get("pnl")])
        name = f"bunji-{mode}-{(coin or 'all').lower()}-{datetime.now(ET).strftime('%Y%m%d')}.csv"
        return web.Response(text=buf.getvalue(), content_type="text/csv",
                            headers={"Content-Disposition": f'attachment; filename="{name}"'})

    async def today_report(req):
        import asyncio as _a
        from . import today as td
        day = req.query.get("day") or None
        try:
            if day:
                datetime.strptime(day, "%Y-%m-%d")
        except ValueError:
            return None
        return await _a.to_thread(td.report, day, coin_filter(req))

    async def today_api(req):
        rep = await today_report(req)
        if rep is None:
            return web.json_response({"error": "day must look like 2026-12-08"}, status=400)
        now = time.time()
        for e in rep["open"]:                       # live price of each open bet's side, from the engine
            w = eng.windows.get(e["ticker"]) or {}
            last = w.get("last") or {}
            bid, ask = last.get("bid"), last.get("ask")
            if bid is not None and ask is not None:
                e["now"] = round((bid + ask) / 2 if e["side"] == "yes" else 1 - (bid + ask) / 2, 4)
            if w.get("close"):
                e["secs_left"] = round(w["close"] - now)
        try:
            g = json.loads(Path("data/gate.json").read_text()).get("all") or {}
            rep["gate"] = {"verdict": g.get("verdict"), "why": g.get("why")}
        except (OSError, ValueError):
            rep["gate"] = None
        return web.json_response(rep)

    async def today_export(req):
        """Save the day's bets as a CSV in the Bunji folder's Exports (one file per day, replaced each save) and show it."""
        import asyncio as _a
        import sys
        from . import today as td
        body = await req.json()
        day = body.get("day") or None
        coin = (body.get("coin") or "ALL").upper()
        try:
            if day:
                datetime.strptime(day, "%Y-%m-%d")
        except ValueError:
            return web.json_response({"error": "day must look like 2026-12-08"}, status=400)
        rep = await _a.to_thread(td.report, day, coin if coin in COINS else None, None)
        folder = ROOT.parent / "Exports"
        folder.mkdir(exist_ok=True)
        name = f"bunji-day-{rep['day']}" + ("" if coin == "ALL" else f"-{coin.lower()}") + ".csv"
        path = folder / name
        text = td.to_csv(rep)
        try:
            path.write_text(text)
        except OSError:
            name = name[:-4] + datetime.now(ET).strftime("-%H%M%S") + ".csv"
            path = folder / name
            path.write_text(text)
        if sys.platform == "darwin":
            await _a.create_subprocess_exec("open", "-R", str(path))
        return web.json_response({"ok": True, "path": str(path), "rows": len(rep["bets"]) + len(rep["open"]), "name": name})

    async def stop(_):
        n = await eng.stop_all()
        return web.json_response({"ok": True, "cancelled": n})

    async def learn_now(_):
        eng.status["learn_now"] = True
        return web.json_response({"ok": True})

    async def team(_):
        from .team import snapshot
        return web.json_response(snapshot(eng))

    async def restart(_):
        import asyncio, os
        asyncio.get_event_loop().call_later(0.5, os._exit, 0)     # the service manager starts it again
        return web.json_response({"ok": True})

    app.router.add_post("/api/restart", restart)
    app.router.add_get("/", index)
    app.router.add_get("/api/state", state)
    app.router.add_get("/api/team", team)
    app.router.add_get("/api/live", live)
    app.router.add_get("/api/board", board)
    app.router.add_get("/api/performance", performance)
    app.router.add_get("/api/calls", calls)
    app.router.add_get("/api/insights", insights)
    app.router.add_get("/api/research", research)
    app.router.add_get("/api/account", account)
    app.router.add_get("/api/settings", get_settings)
    app.router.add_post("/api/settings", post_settings)
    app.router.add_post("/api/learn", learn_now)
    app.router.add_post("/api/stop", stop)
    app.router.add_get("/api/data", data)
    app.router.add_get("/api/export.csv", export)
    app.router.add_get("/api/today", today_api)
    app.router.add_post("/api/today/export", today_export)
    app.router.add_post("/api/export", export_save)
    app.router.add_static("/static/", WEB)
    return app


async def start_server(eng, port: int) -> None:
    runner = web.AppRunner(make_app(eng), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()

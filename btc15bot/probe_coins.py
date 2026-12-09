"""One-off check of the other coins' 15-minute markets. Writes data/probe_coins.json (no secrets)."""
from __future__ import annotations

import asyncio, json, time
from datetime import datetime, timezone, timedelta
import aiohttp, websockets
from .auth import Signer

BASE = "https://external-api.kalshi.com/trade-api/v2"
WS = "wss://external-api-ws.kalshi.com/trade-api/ws/v2"
COINS = {"BTC": ("KXBTC15M", "BRTI"), "ETH": ("KXETH15M", "ETHUSD_RTI"), "SOL": ("KXSOL15M", "SOLUSD_RTI"),
         "XRP": ("KXXRP15M", "XRPUSD_RTI"), "DOGE": ("KXDOGE15M", "DOGEUSD_RTI")}
out: dict = {"ts": time.time()}


async def get(s, signer, path, auth=False, **params):
    await asyncio.sleep(0.5)
    h = signer.headers("GET", BASE + path) if auth else {}
    try:
        async with s.get(BASE + path, params=params, headers=h) as r:
            t = await r.text()
            try:
                return r.status, json.loads(t)
            except Exception:
                return r.status, t[:300]
    except Exception as e:
        return "ERR", repr(e)


def pick(m, keys):
    return {k: m.get(k) for k in keys if k in m}


async def main():
    signer = Signer()
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
        for coin, (ser, idx) in COINS.items():
            o = out.setdefault(coin, {"series": ser, "index": idx})
            st, b = await get(s, signer, f"/series/{ser}")
            o["series_status"] = st
            if st == 200:
                o["series_info"] = pick(b.get("series", {}), ["title", "frequency", "fee_type", "fee_multiplier",
                                                                "settlement_sources", "category", "contract_url"])
            st, b = await get(s, signer, "/markets", series_ticker=ser, status="open", limit=3)
            ms = b.get("markets", []) if st == 200 else []
            o["open_markets"] = [pick(m, ["ticker", "open_time", "close_time", "floor_strike", "yes_bid_dollars",
                                          "yes_ask_dollars", "volume_fp", "volume_24h_fp", "open_interest_fp",
                                          "liquidity_dollars", "tick_size", "price_level_structure"]) for m in ms]
            if ms:
                o["rules_primary"] = ms[0].get("rules_primary")
                o["rules_secondary"] = (ms[0].get("rules_secondary") or "")[:600]
            st, b = await get(s, signer, "/markets", series_ticker=ser, status="settled", limit=200)
            st_ms = b.get("markets", []) if st == 200 else []
            vols = [float(m.get("volume_fp") or m.get("volume") or 0) for m in st_ms]
            o["settled_sample"] = {"n": len(st_ms), "avg_volume": round(sum(vols) / len(vols), 1) if vols else None,
                                   "first": pick(st_ms[-1], ["ticker", "close_time", "floor_strike", "expiration_value", "result"]) if st_ms else None,
                                   "last": pick(st_ms[0], ["ticker", "close_time", "floor_strike", "expiration_value", "result"]) if st_ms else None}
            if st_ms:
                tk = st_ms[0]["ticker"]
                st2, ob = await get(s, signer, f"/markets/trades", ticker=tk, limit=1000)
                o["trades_last_settled"] = len((ob or {}).get("trades", [])) if st2 == 200 else st2
            # oldest market available (history depth)
            st, b = await get(s, signer, "/historical/markets", series_ticker=ser, limit=1)
            o["historical_probe"] = [st, pick((b.get("markets") or [{}])[0], ["ticker", "close_time"]) if st == 200 else str(b)[:200]]
            hr = (datetime.now(timezone.utc) - timedelta(hours=3)).replace(minute=0, second=0, microsecond=0)
            st, b = await get(s, signer, "/cfbenchmarks/history/values", auth=True, id=idx, timespan="HOUR",
                              timestamp=hr.strftime("%Y-%m-%dT%H:%M:%SZ"))
            pay = (b or {}).get("payload") if isinstance(b, dict) else None
            o["cf_history"] = [st, len(pay) if isinstance(pay, list) else str(b)[:200],
                               pay[:2] if isinstance(pay, list) else None]
        for p in ("/incentive_programs", "/incentive_programs?status=active", "/incentives"):
            path, _, q = p.partition("?")
            params = dict([q.split("=")]) if q else {}
            st, b = await get(s, signer, path, **params)
            progs = b.get("incentive_programs") if isinstance(b, dict) else None
            crypto = [x for x in (progs or []) if any(c[0] in json.dumps(x) for c in COINS.values())]
            out[f"incentives {p}"] = [st, len(progs) if progs is not None else str(b)[:300], crypto[:10]]
    # websocket: which indices stream, and a few ticks each
    try:
        h = signer.headers("GET", "/trade-api/ws/v2")
        async with websockets.connect(WS, additional_headers=h) as ws:
            await ws.send(json.dumps({"id": 1, "cmd": "subscribe", "params": {"channels": ["cfbenchmarks_value"],
                                      "index_ids": [i for _, i in COINS.values()]}}))
            await ws.send(json.dumps({"id": 2, "cmd": "subscribe", "params": {"channels": ["cfbenchmarks_value_5hz"],
                                      "index_ids": [i for _, i in COINS.values()]}}))
            seen, first = {}, {}
            t0 = time.time()
            while time.time() - t0 < 8:
                try:
                    m = json.loads(await asyncio.wait_for(ws.recv(), 3))
                except asyncio.TimeoutError:
                    continue
                key = (m.get("type"), (m.get("msg") or {}).get("index_id"))
                seen[str(key)] = seen.get(str(key), 0) + 1
                if str(key) not in first:
                    first[str(key)] = json.dumps(m)[:400]
            out["ws_counts_8s"], out["ws_first"] = seen, first
    except Exception as e:
        out["ws_error"] = repr(e)
    with open("data/probe_coins.json", "w") as f:
        json.dump(out, f, indent=1, default=str)
    print("wrote data/probe_coins.json")


if __name__ == "__main__":
    asyncio.run(main())

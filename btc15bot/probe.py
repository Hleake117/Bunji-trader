"""One-off check of Kalshi access. Writes data/probe.json (no secrets)."""
from __future__ import annotations

import asyncio, json, time, traceback
from datetime import datetime, timezone, timedelta
import aiohttp, websockets
from .auth import Signer

BASES = ["https://external-api.kalshi.com/trade-api/v2", "https://api.elections.kalshi.com/trade-api/v2"]
out: dict = {}


def trim(x, n=2500):
    s = json.dumps(x, default=str)
    return json.loads(s) if len(s) <= n else s[:n] + "...<cut>"


async def get(sess, signer, base, path, auth=False, **params):
    url = base + path
    h = signer.headers("GET", url) if auth else {}
    try:
        async with sess.get(url, params=params, headers=h) as r:
            txt = await r.text()
            try:
                body = json.loads(txt)
            except Exception:
                body = txt[:500]
            return r.status, body
    except Exception as e:
        return "ERR", repr(e)


async def main():
    signer = Signer()
    out["key_type"] = type(signer._key).__name__
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
        for base in BASES:
            st, b = await get(s, signer, base, "/portfolio/balance", auth=True)
            out[f"balance@{base}"] = [st, b if st != 200 else {k: b.get(k) for k in b}]
        base = BASES[0]
        st, b = await get(s, signer, base, "/series/KXBTC15M")
        out["series"] = [st, trim(b, 6000)]
        st, b = await get(s, signer, base, "/historical/cutoff", auth=True)
        out["historical_cutoff"] = [st, trim(b)]
        st, b = await get(s, signer, base, "/markets", series_ticker="KXBTC15M", status="settled", limit=3)
        out["settled_markets"] = [st, trim(b, 8000)]
        mk = (b.get("markets") or [{}])[0] if isinstance(b, dict) else {}
        out["settled_count_page"] = len(b.get("markets", [])) if isinstance(b, dict) else None
        st, b = await get(s, signer, base, "/historical/markets", series_ticker="KXBTC15M", limit=2)
        out["historical_markets"] = [st, trim(b, 5000)]
        if mk.get("ticker"):
            o = int(datetime.fromisoformat(mk["open_time"].replace("Z", "+00:00")).timestamp())
            c = int(datetime.fromisoformat(mk["close_time"].replace("Z", "+00:00")).timestamp())
            st, b = await get(s, signer, base, f"/series/KXBTC15M/markets/{mk['ticker']}/candlesticks",
                              start_ts=o, end_ts=c, period_interval=1)
            out["candles"] = [st, trim(b, 4000)]
            out["candles_n"] = len(b.get("candlesticks", [])) if isinstance(b, dict) else None
            st, b = await get(s, signer, base, "/markets/trades", ticker=mk["ticker"], limit=5)
            out["trades"] = [st, trim(b)]
        st, b = await get(s, signer, base, "/cfbenchmarks/values", auth=True, id="BRTI")
        out["cf_values"] = [st, trim(b, 3000)]
        ts = (datetime.now(timezone.utc) - timedelta(hours=2)).replace(minute=0, second=0, microsecond=0)
        st, b = await get(s, signer, base, "/cfbenchmarks/history/values", auth=True, id="BRTI",
                          timespan="HOUR", timestamp=ts.strftime("%Y-%m-%dT%H:%M:%S.000Z"))
        out["cf_history"] = [st, trim(b, 3000)]
        if isinstance(b, dict):
            p = (b.get("data") or {}).get("payload")
            out["cf_history_len"] = len(p) if isinstance(p, list) else type(p).__name__
    # WebSocket
    for url in ["wss://external-api-ws.kalshi.com/trade-api/ws/v2", "wss://external-api-ws.kalshi.com/"]:
        msgs = []
        try:
            path = "/trade-api/ws/v2"
            async with websockets.connect(url, additional_headers=signer.headers("GET", path)) as ws:
                await ws.send(json.dumps({"id": 1, "cmd": "subscribe",
                                          "params": {"channels": ["cfbenchmarks_value"], "index_ids": ["BRTI"]}}))
                await ws.send(json.dumps({"id": 2, "cmd": "subscribe",
                                          "params": {"channels": ["ticker"], "series_tickers": ["KXBTC15M"]}}))
                t0 = time.time()
                while time.time() - t0 < 12 and len(msgs) < 25:
                    try:
                        m = await asyncio.wait_for(ws.recv(), 5)
                        msgs.append(trim(json.loads(m), 1200))
                    except asyncio.TimeoutError:
                        break
            out[f"ws@{url}"] = msgs
            break
        except Exception as e:
            out[f"ws@{url}"] = repr(e)


try:
    asyncio.run(main())
except Exception:
    out["fatal"] = traceback.format_exc()[-2000:]
json.dump(out, open("data/probe.json", "w"), indent=1, default=str)
print("probe done:", {k: (v[0] if isinstance(v, list) and v and not isinstance(v[0], dict) else "...") for k, v in out.items()})

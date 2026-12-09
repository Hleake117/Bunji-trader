"""Connection check: run this first.

    python -m btc15bot.check
"""
from __future__ import annotations

import asyncio
import time

from .config import Config
from .feeds import FEEDS, SpotBook
from .kalshi import Kalshi


async def _main() -> None:
    cfg = Config.load()
    ok = True
    try:
        async with Kalshi(cfg.kalshi_base, cfg.series_ticker) as k:
            ms = await k.open_markets()
        now = time.time()
        cur = [m for m in ms if m["open_ts"] and m["open_ts"] <= now < (m["close_ts"] or 0)]
        print(f"Kalshi: OK, {len(ms)} open {cfg.series_ticker} markets")
        for m in cur[:1]:
            print(f"  current: {m['ticker']}  strike={m['strike']}  UP ask={m['yes_ask']}  DOWN ask={m['no_ask']}"
                  f"  closes in {int(m['close_ts'] - now)}s")
            if m["strike"] is None:
                print("  note: no strike in the API answer; the bot will use its own spot price at the open")
    except Exception as e:
        ok = False
        print(f"Kalshi: FAILED ({type(e).__name__}: {e})")
        if "CERTIFICATE" in str(e).upper() or "SSL" in str(e).upper():
            print("  This is the certificate problem: antivirus or a network filter is intercepting HTTPS.")
    book = SpotBook()
    tasks = [asyncio.create_task(FEEDS[s](book)) for s in cfg.spot_sources]
    await asyncio.sleep(8)
    for t in tasks:
        t.cancel()
    for s in cfg.spot_sources:
        if s in book.last:
            print(f"{s}: OK, BTC {book.last[s][1]:,.2f}")
        else:
            ok = False
            print(f"{s}: no trades received in 8s")
    print("\nAll good: start the bot with  python -m btc15bot.run" if ok else "\nFix the failures above first.")


def main() -> None:
    asyncio.run(_main())


if __name__ == "__main__":
    main()

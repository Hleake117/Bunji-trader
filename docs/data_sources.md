# Bunji Trader data sources (Phase 3, Dec 9 2026)

Every source the system reads, what it is used for, how it is reached, and what it cannot do. Facts checked
against Kalshi's documentation on Dec 8-9 2026 are marked (docs); facts measured on Bunji's own data are marked
(measured). Anything else is labeled as an assumption.

## Kalshi (all reads; Bunji has no code that writes)

| What | Endpoint | Access | Used by |
| --- | --- | --- | --- |
| Series terms: settlement sources, contract links, fee type, fee multiplier | `GET /series/{ticker}` | public | marketdata job → `series_rules`; Robin, Franky, fees |
| Market rules and lifecycle: rules_primary/secondary, open/close/expiration times, settlement timer, can_close_early, strike | `GET /markets?series_ticker=&status=open` | public | marketdata job → `market_rules`; Robin, Franky |
| Order-book depth (10 levels each side) | `GET /markets/{ticker}/orderbook?depth=10` | public | marketdata job → `book_snaps` every 10 s for the live crypto markets |
| Wider scan: top of book, volume, open interest | `GET /markets?series_ticker=&status=open` | public | marketdata job → `market_scan` every 15 min for the 36 series in `data/slowscan.json`; Nami's scanner |
| Live prices and the CF Benchmarks index feeds | WebSocket | signed key | engine (`kws.py`) |
| Settled markets, trades, candles | `GET /markets`, `/markets/trades`, `/historical/...` | public | engine history downloads |

- **Keys (docs):** Kalshi API keys carry scopes; a read-only key can only call GET endpoints. The owner chose on
  Dec 9 to keep a key with trade, transfer and block-trade scopes. Bunji has no code that uses them, and
  `tests/test_paper_only.py` fails if any order, transfer or other write call to Kalshi appears.
- **Rate limits (docs):** requests spend tokens from a per-tier budget. The marketdata job uses the engine's
  polite client: at least 0.25 s between calls, backs off on HTTP 429, and pauses from 30 s before to 45 s after
  each quarter-hour so the live engine gets through. Measured load: about 0.5 requests a second for order books,
  plus 5 a minute for open markets and 36 every 15 minutes for the scan.
- **Gap (measured design):** because of that quarter-hour pause, `book_snaps` has about a 75-second hole around
  :00, :15, :30 and :45. That is exactly when windows open and close; replays starting a window in its first
  minute have no recorded depth and are refused by the risk engine.
- **Historical cutoff (docs):** markets settled before Kalshi's cutoff move to `/historical/` endpoints; the
  engine's downloads read both.
- **Fees (docs):** `fee_type` quadratic = taker 0.07 x multiplier x P x (1-P) rounded up to the cent, no maker fee;
  quadratic_with_maker_fees adds a maker fee at 0.25 of the taker rate; quadratic_with_combo_maker_fees at 0.5;
  flat uses a specific table that is not encoded, so Franky marks such a series DEGRADED and it is not traded.
  The five crypto 15-minute series are quadratic, multiplier 1 (`data/kalshi_series.json`, Dec 8).
- **Demo exchange (docs):** separate credentials and mock funds; its order books are not production's, so it is not
  used for paper trading.

## Underlying data and settlement alignment

| Series | Settles on (Kalshi) | What Bunji reads | Aligned? |
| --- | --- | --- | --- |
| KXBTC15M, KXETH15M, KXSOL15M, KXXRP15M, KXDOGE15M | CF Benchmarks real-time indexes (BRTI, ETHUSD_RTI, SOLUSD_RTI, XRPUSD_RTI, DOGEUSD_RTI): 60-second average before the close vs before the open | the same indexes through Kalshi's own WebSocket feed, once a second | Yes. Franky warns if Kalshi's listed settlement source stops naming CF Benchmarks |
| Same | | Kraken and Coinbase spot and futures | Secondary only (lead tests, volatility). Never used as the settlement price |
| KXNASDAQ100U, KXNASDAQDUD (research only) | Nasdaq-100 index | Yahoo ^NDX 1- and 5-minute bars | Approximate: Yahoo is unofficial and can lag; research only, never traded |
| 36 slower series (weather, commodities, financials...) | per series (see `series_rules.settlement_sources`) | Kalshi prices only | No underlying data yet; leads go to research, not trades |

Known discrepancies (measured, Dec 7): Kalshi's 1 Hz and 5 Hz index feeds arrive within 0-3 ms of each other,
about 20 ms after the index timestamp; about 20% of Kalshi's price move comes before Bunji's once-a-second index
reading shows it, because market makers watch exchanges directly.

## Data quality statuses (Franky)

VALID, WARNING, DEGRADED, STALE, INVALID per market at each decision. The risk engine trades only on VALID.
WARNING: prices 2-5 s old, depth missing or more than 15 s old, contract rules missing or more than a day old,
settlement source not matching the index read. DEGRADED: a feed down, or the fee structure not encoded. STALE:
prices or the index more than 5 s old. INVALID: no prices, a bid at or above its ask, a crossed book, a closed
market.

## Equities (later phase, not built)

Nasdaq Data Link sells real-time Nasdaq Basic, Last Sale and TotalView through a streaming API (docs). That is a
paid product; a free account does not provide real-time data. The stock app uses free Yahoo data, which is
unofficial and can lag. A vendor is chosen in the equities phase.

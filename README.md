# Bunji: crypto 15-minute desk for Kalshi

Open **Bunji** (in the Bunji folder). The first launch sets everything up. After that the engine
runs as a background service: it keeps working with the window closed, restarts itself if it
crashes and keeps your Mac awake. "Stop Bunji Service" turns it off until you open Bunji again.

Coins: **BTC, ETH, SOL, XRP and DOGE**. Each settles on its CF Benchmarks real-time index
(BRTI, ETHUSD_RTI, SOLUSD_RTI, XRPUSD_RTI, DOGEUSD_RTI): the 60-second average before the close
against the 60-second average before the open. Pick a coin in the sidebar; "All" combines them.

## Pages
- **Today** (added Dec 8, `today.py`): every paper book's results for the day in New York time, updating every 15
  seconds: profit through the day per book, wins against the win rate needed, edge per contract, how many bets really
  traded at our price (Kalshi's tape) and the profit counting only those, profit by coin, open bets with Kalshi's
  price now, and every settled bet. ‹ › steps through past days; the coin picker filters it. "Save as spreadsheet"
  writes `Exports/bunji-day-YYYY-MM-DD.csv` (replaced on each save) and shows it in Finder.
- **Live**: a strip with every coin right now, then the selected coin's window: index vs target,
  Bunji's probability vs Kalshi's price, edge after fees, what the bot is doing and why, its
  resting bid (and how often it moved), order book, recent windows and activity.
- **Performance**: profit, return on money invested, win rate, profit factor, worst drop, by day,
  minute, price, coin, side and hour, every bet with an explanation, and **Export CSV** (saved to
  Bunji › Exports). Three records: paper bets, **forward test**, resting orders.
- **Calls**: the Up/Down call at minute 5 of every window, right or wrong, vs Kalshi's favorite.
- **Team**: Bunji (the leader) and the bots that report to it, with what each is doing now. The
  data watchdog's per-coin health check; futures and spot prices being recorded for the lead test;
  upcoming jobs, CPI, PPI and Fed releases; crypto headlines and relevant exchange incidents.
- **Learning**: verdict, what leads to losses, rules in use, the model and its strongest inputs,
  and a post-mortem of every losing bet.
- **Research**: every coin side by side; backtests judged on windows never used to fit or choose;
  a walk-forward check (does the rule hold in each period?); resting-order tests on real trades;
  the all-coins model; Kalshi liquidity rewards (checked every 6 hours).
- **Data**: download progress and how much history each coin has.
- **Settings**: paused / paper, trading rules, coins,
  **Stop all paper trading**, restart, your Kalshi account (read only).

## How it learns
History (minute prices + the index, per second) → a volatility forecast and a probability model per
coin → trading rules. Oldest 60% of windows fit, next 20% choose, newest 20% judge. A positive verdict
also needs the rule to make money in most walk-forward periods. Retrains every 6 hours and whenever a
download adds a lot of new history; runs in its own process so live trading never lags. New coins only
watch until their model is trained.

The **forward test** paper-trades the learner's current best rule exactly as written on new windows.
That is the honest check of whether a rule holds up.

## Bunji Trader (Phases 1-2, Dec 9 2026)
`bunji_trader/` is the organization layer from the Bunji Trader plan, built beside the engine and not yet
wired into it (the forward test runs untouched until the Dec 14-18 gate). Standard library only, no network code.
- `events.py`: append-only event log (SQLite triggers refuse updates and deletes)
- `agents.py`: the twelve runtime agents, their permissions and the structured message contract
- `risk.py`: deterministic risk engine; limits in `risk_limits.json`, changed only with the owner's typed
  confirmation; kill switch. Paper account: $50 start, $10 refill when it runs out, $1 max loss per trade,
  $3 daily loss
- `ledger.py`: the paper account in integer cents, rebuilt from immutable entries by `audit()`
- `fills.py`: conservative fills (order book after a delay, half the displayed size; resting bids only on
  trades through the price)
- `paper.py`: the only path to a paper fill: Gandalf's approval, then the risk check, then the fill
- `strategies.py`: strategy registry (EXPERIMENTAL / VALIDATED / SHADOW / PAPER_PRODUCTION) with evidence; promotion
  needs the evidence thresholds and the owner's typed confirmation. The engine's books are registered as SHADOW.
- `crew.py`: the twelve agents (deterministic in Phase 2), each sending structured messages and task events
- `pipeline.py`: the 11-stage decision pipeline and Gandalf's written policy; immutable decision records;
  SHADOW strategies run every stage but never reach the broker; Chopper reviews each decision after settlement
- `replay.py`: `python -m bunji_trader.replay data --hours 48` runs the crew over recorded windows (read-only)
- `reconcile.py`: `python -m bunji_trader.reconcile data/btc15.sqlite` replays the old paper books.
  Dec 9: all 1,120 settled bets across every book matched to the cent.

## Paper only
Bunji trades on paper only. Real-money execution (`live.py`, the LIVE mode and its limits) was removed on
Dec 8, 2026, under the Bunji Trader rules: no code here can send an order to Kalshi, and
`tests/test_paper_only.py` fails if any is added back. The Kalshi key should be read-only; Bunji checks the
key's scopes at start and warns on the Team page and with a notification if it can trade.
Stop all paper trading (Settings) pauses every book and cancels Bunji's resting paper orders.

## The bot team (started Dec 4)
Bunji is the only bot that bets. The plan is the "Bunji bot team plan" doc.
- **Data watchdog** (on): checks every coin's inputs each second. If the index or Kalshi's live feed
  goes stale, that coin opens nothing new and its resting bids are pulled until the data is healthy.
- **Price and volatility, futures** (recording): Kraken perpetuals plus Coinbase US perp-style
  futures and spot, saved once a second to `data/team.sqlite` for the Phase 2 lead test.
- **News and events** (recording): built-in BLS and Fed dates (bls.gov blocks automated calendar
  downloads), four crypto news feeds, Coinbase/Kraken/Kalshi incident pages. Nothing changes a bet yet.
- **Auditor** (on): after every training, a shuffle test of each coin's best rule, plus forward-test,
  fill and fee checks. Its verdict is evidence for review; it never adds a bet. `auditor.py`
- **Loss investigator** (on): every 30 minutes sorts each settled loss by cause and compares losses
  with what Bunji's and Kalshi's odds predicted. `losses.py`
- **News bot history test**: once a day, `event_test.py` checks event windows on all history.
- Risk manager and regime: on since Dec 4 (see the Team page).
- **Volatility fix** (added Dec 7, shadow book only): measures how far prices really moved after Bunji's
  volatility reading on recent settled windows, per coin, and answers with the corrected volatility.
  Refit every 30 minutes; `data/volfix.json`. `volfix.py`
- **Capped book** (added Dec 7, shadow book only): Bunji's probability, but skips any bet more than
  10 points away from Kalshi's price.
- **Late book** (added Dec 7 evening, shadow book only): Bunji's probability shrunk toward Kalshi's price
  (per-coin weights in `models/anchor.json`, fitted on history), minutes 10-14, 2+ points after fees,
  10-90c, decided once a minute. Picked from 300 rules replayed on history; see the project status doc.
- **Market structure, quote-lag study** (added Dec 7): once a day, measures how many seconds Kalshi's
  price takes to catch up with the index. `lagstudy.py`, `data/lag_study.json`
- EloEdge (checked Dec 7 by hand): its probabilities were worse than Kalshi's price at minute 10, so it
  is not wired in.
- **Chart volatility bot** (added Dec 7 night, `chartvol.py`, recording only): reads the chart for size, not
  direction (last hour of per-second prices: realized vol, 1-minute ranges, jumps, events, hour-of-week
  seasonality), weights in `models/chartvol.json`. Graded every minute; no paper book. See the project doc
  "chart-reading-for-crypto-binaries.md" for the research and why chart direction signals are not used.
- **Feed recorder** (added Dec 7 night, `feedrec.py`): for 3 hours after each start, logs Kalshi's 1 Hz and
  5 Hz CF Benchmarks feeds with arrival times to `data/feed5hz.sqlite`, to test whether the faster feed
  removes Bunji's index lag. Measurement only; trading still uses the 1 Hz feed.
- **Data keeper** (added Dec 7, `archive.py`): nothing recorded is deleted any more. Every night, per-second data
  older than 21 days (Kalshi prices with Bunji's probability, index, spot, futures ticks, bot reports) moves into
  compressed daily files `data/archive/<table>/<YYYY-MM-DD>.csv.gz` (read back with `archive.read_archive`).
  Every model and report version is kept in `data/archive/models/`. `data/data_report.json` shows coverage,
  archive size and disk space (warns under 10 GB free).
- **Weekly replay** (added Dec 7, `replay.py`): replays the bunji, capped and late books' rules on the newest
  4 weeks of downloaded history with out-of-sample model probabilities, one look per minute; then refits the
  late book's weights (`models/anchor.json`). Report: `data/replay_report.json`. Shown on the Team page.
- **Fill check** (added Dec 8, `fillcheck.py`): every 6 hours, each settled paper bet (Bunji's, the forward test's,
  every bot book's) is checked against Kalshi's trade tape (`data/tsec.sqlite`) for the 10 seconds from the bet:
  confirmed (someone traded that side at our price or better), within 1c, worse, quiet, or no tape. Each book is
  reported with all bets and with confirmed bets only. Tags in `data/fills.sqlite`, report `data/fill_report.json`.
  First run (Dec 8): 62% of Bunji's every-second paper fills confirmed (81% for the once-a-minute books), and the
  main paper book's profit came entirely from unconfirmed fills (+$362) while confirmed fills lost $270.
- **Paper bets decide once a minute** (Dec 8, `decide_each_minute` in config, on): Bunji's own paper bets look at
  the market once, at the first second of each minute, the way every rule was tested. The forward test keeps
  checking every second until Dec 14, as pre-registered.
- **Online learner** (added Dec 8, `online.py`, paper books `online` and `online_late`): Kalshi's price plus a
  weighted sum of each bot's disagreement with it, the weights learned after every settled window from the real
  result (log-loss, one step per window, pulled toward 0, averaged over ~500 windows). Starts at 0 = Kalshi's price.
  An upgrade of the self-learning idea in the GitHub bot reviewed Dec 8, which reweighted signals by win rate and
  never checked the new weights out of sample. State in `data/online.json`. History check: no significant skill
  out of sample (see the docstring), so it stays near Kalshi's price and bets rarely.
- **Volatility-fix book stopped** (Dec 8): -$210 overnight Dec 7-8. Its answers are still recorded and graded.
- **Nasdaq-100 download** (added Dec 8, `ndx.py`, job `ndx`, runs in the background): Kalshi's settled
  KXNASDAQDUD (daily up/down), KXNASDAQ100U (hourly levels) and KXNASDAQ100 (daily ranges) markets with minute
  prices for those that traded, plus ^NDX bars from Yahoo, into `data/history_NDX.sqlite`; resumable. Used to test
  the learning logic on a market Bunji has never traded.
- **Slower-market scan** (added Dec 8, `slowscan.py`, job `slowscan`, background): with no series in `data/slowscan.json`
  it takes a census of every Kalshi series (`data/kalshi_series.json`); with series listed it downloads every settled market of
  each (all levels of every event, last 60 days) and hourly candles for each event's last 48 hours into
  `data/history_slow.sqlite`. First run: 32 daily/weekly series, 18,406 markets. Result in the project status doc: longshots are
  overpriced, but no simple price rule beats the spread and fee.
- Ask for a job now by writing `losses`, `event_test`, `lagstudy`, `archive`, `replay`, `fillcheck`, `ndx`, `slowscan`, `team_learn`,
  `gate` or `auditor BTC` (one per line) to `data/jobs.flag`.
- To restart the engine after an update, use Settings › Restart engine, or create `data/restart.flag`.

## Where things stand (Dec 3)
No coin has a proven edge yet: BTC over ~11,400 windows makes money in some periods and loses in
others; ETH loses; SOL, XRP and DOGE are still gathering history. Resting bids lose about 1–2%.
Keep paper trading until the forward test says otherwise.

## Files
- `btc15bot/engine.py` engine · `server.py` app API · `coins.py` coin list
- `learner.py` per-coin learning · `pooled.py` all-coins model · `maker.py` resting-order research
- `features.py` / `predictor.py` model · `history.py`, `trades_dl.py` downloads
- `team.py` team roster and store · `watchdog.py` data watchdog · `futures.py` futures recorder · `newsfeed.py` events and headlines
- `desk.py` answers and paper books · `volfix.py` volatility fix · `lagstudy.py` quote-lag study
- `archive.py` data keeper · `replay.py` weekly replay and late-book refit
- `web/` interface · `data/` everything recorded (SQLite) · `models/` current models · `config.json` settings

# Bunji Trader HQ (vendored Pixel Agents)

This folder is [Pixel Agents](https://github.com/pixel-agents-hq/pixel-agents) v1.6.0 (MIT, commit 4dd14d6),
vendored unchanged except for:

- `server/src/bunji/` — the Bunji Trader HQ: the twelve agents (`crew.ts`), the six-room layout
  (`hqLayout.ts`), the activity runtime (`bunjiRuntime.ts`) and the watch-only entry point (`bunjiCli.ts`).
- `server/src/constants.ts` — the department area colours.
- `esbuild.js` — also bundles `dist/bunji-office.js` (self-contained: only Node.js is needed to run it).
- `server/__tests__/bunjiOffice.test.ts`.

Agents move only on activity the trading engine logs (`data/events.sqlite`), relayed by
`btc15bot/office_bridge.py`. The engine starts the office itself when Node.js 20+ is installed
(`OfficeKeeper`), at http://127.0.0.1:3317 with its own HOME in `data/office`.

Build: `npm ci && node esbuild.js --production && npm run build:webview`.
Test: `cd server && npx vitest run __tests__/bunjiOffice.test.ts`; `python3 -m pytest tests/test_phase4_office.py`.

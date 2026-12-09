#!/usr/bin/env node

/**
 * Bunji Trader HQ: the Pixel Agents office for the twelve Bunji Trader agents.
 *
 *   node dist/bunji-office.js [--port 3317] [--host 127.0.0.1]
 *
 * Run it with HOME pointed at a folder of its own (scripts/bunji-office.sh does):
 * the office keeps its layout, token and settings under $HOME/.pixel-agents, so
 * a Pixel Agents office the owner may run for Claude Code is never touched.
 *
 * Watch-only: no terminals, no Claude hooks, no transcript scanning. Agents
 * move only on activity posted to POST /api/hooks/bunji by
 * btc15bot/office_bridge.py, which reads the engine's event log.
 */
import * as path from 'path';

import { AgentStateStore } from '../agentStateStore.js';
import { buildAssetCache } from '../assetReload.js';
import { readConfig, writeConfig } from '../configPersistence.js';
import { FileStateAdapter } from '../fileStateAdapter.js';
import { readLayoutFromFile, writeLayoutToFile } from '../layoutPersistence.js';
import { claudeProvider } from '../providers/index.js';
import { PixelAgentsServer } from '../server.js';
import { PtySessionManager } from '../terminal/ptySessionManager.js';
import { BunjiRuntime } from './bunjiRuntime.js';
import { CREW } from './crew.js';
import { buildHqLayout, HQ_LAYOUT_REVISION } from './hqLayout.js';

const DEFAULT_PORT = 3317;
const WATCH_ONLY_REASON =
  'Bunji HQ is watch-only: the agents work inside the trading engine, not in terminals.';

interface Args {
  port: number;
  host: string;
}

export function parseBunjiArgs(argv: string[]): Args {
  const args: Args = { port: DEFAULT_PORT, host: '127.0.0.1' };
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === '--port' && argv[i + 1]) {
      const p = Number(argv[++i]);
      if (!Number.isInteger(p) || p < 1024 || p > 65535) {
        throw new Error(`Invalid --port: expected 1024-65535`);
      }
      args.port = p;
    } else if (argv[i] === '--host' && argv[i + 1]) {
      args.host = argv[++i];
    }
  }
  return args;
}

/**
 * Put the HQ in place: the layout (unless the owner's saved one is at least
 * this revision, so edits made in the layout editor survive restarts), the
 * department areas, every agent's desk, and the settings a watch-only office
 * wants. Claude hooks are declined here, in this office's own HOME only.
 */
export function prepareHq(adapter: FileStateAdapter): void {
  const hq = buildHqLayout();
  const saved = readLayoutFromFile();
  const savedRev = (saved?.['layoutRevision'] as number | undefined) ?? 0;
  if (!saved || savedRev < HQ_LAYOUT_REVISION) {
    writeLayoutToFile(hq.layout as unknown as Record<string, unknown>);
  }

  const cfg = readConfig();
  cfg.standalone.areaMappings = { ...cfg.standalone.areaMappings, ...hq.areaMappings };
  cfg.standalone.alwaysShowLabels = true;
  cfg.standalone.showAreas = true;
  cfg.standalone.soundEnabled = false;
  cfg.hooksConsent[claudeProvider.id] = 'declined';
  cfg.hooksEnabled[claudeProvider.id] = false;
  writeConfig(cfg);

  const seats: Record<string, { palette?: number; repeat?: number; seatId?: string }> = {};
  for (const m of CREW) {
    seats[String(m.officeId)] = {
      palette: m.palette,
      repeat: m.repeat,
      seatId: hq.seats[m.officeId],
    };
  }
  adapter.saveSeats(seats);
}

async function main(): Promise<void> {
  const args = parseBunjiArgs(process.argv.slice(2));
  const distRoot = __dirname;
  const packageRoot = path.dirname(distRoot);

  const assetCache = await buildAssetCache(distRoot, readConfig().externalAssetDirectories);
  const store = new AgentStateStore();
  const adapter = new FileStateAdapter({ namespace: 'standalone' });
  store.setAdapter(adapter);
  prepareHq(adapter);

  const bunji = new BunjiRuntime(store);
  bunji.install();

  const server = new PixelAgentsServer();
  server.onHookEvent((providerId, event) => {
    bunji.handleHookEvent(providerId, event);
  });
  const config = await server.start({
    store,
    embedded: false,
    host: args.host,
    port: args.port,
    staticDir: path.join(distRoot, 'webview'),
    assetCache,
    ptyManager: PtySessionManager.disabled(WATCH_ONLY_REASON),
    packageRoot,
  });
  console.log(
    `\n  Bunji Trader HQ at http://${args.host}:${config.port}/?token=${config.token}\n` +
      `  (activity in: POST /api/hooks/bunji, token in $HOME/.pixel-agents/server.json)\n`,
  );

  const stop = () => {
    server.stop();
    process.exit(0);
  };
  process.on('SIGINT', stop);
  process.on('SIGTERM', stop);
}

if (require.main === module) {
  main().catch((err) => {
    console.error('[Bunji HQ] failed to start:', err);
    process.exit(1);
  });
}

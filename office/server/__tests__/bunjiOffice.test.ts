import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { WebSocket } from 'ws';

let tmpBase: string;
vi.mock('os', async () => {
  const actual = await vi.importActual<typeof import('os')>('os');
  return { ...actual, homedir: () => tmpBase };
});

const { AgentStateStore } = await import('../src/agentStateStore.js');
const { PixelAgentsServer } = await import('../src/server.js');
const { FileStateAdapter } = await import('../src/fileStateAdapter.js');
const { readConfig } = await import('../src/configPersistence.js');
const { readLayoutFromFile } = await import('../src/layoutPersistence.js');
const { BunjiRuntime, parseActivity } = await import('../src/bunji/bunjiRuntime.js');
const { CREW, DEPARTMENTS } = await import('../src/bunji/crew.js');
const { buildHqLayout, HQ_LAYOUT_REVISION } = await import('../src/bunji/hqLayout.js');
const { prepareHq } = await import('../src/bunji/bunjiCli.js');

beforeEach(() => {
  tmpBase = fs.mkdtempSync(path.join(os.tmpdir(), 'bunji-hq-'));
});
afterEach(() => {
  fs.rmSync(tmpBase, { recursive: true, force: true });
});

// Footprints of the bundled furniture the HQ uses (dist/assets/furniture manifests).
const FOOTPRINT: Record<string, [number, number, boolean]> = {
  DESK_FRONT: [3, 2, false],
  PC_FRONT_OFF: [1, 2, false],
  CUSHIONED_BENCH: [1, 1, false],
  WHITEBOARD: [2, 2, true],
  CLOCK: [1, 2, true],
  LARGE_PAINTING: [2, 2, true],
  SMALL_PAINTING: [1, 2, true],
  SMALL_PAINTING_2: [1, 2, true],
  DOUBLE_BOOKSHELF: [2, 2, true],
  SMALL_TABLE_FRONT: [2, 2, false],
  COFFEE: [1, 1, false],
  BIN: [1, 1, false],
  PLANT: [1, 2, false],
};
const SURFACE = new Set(['PC_FRONT_OFF', 'COFFEE']);

describe('HQ layout', () => {
  const { layout, seats, areaMappings } = buildHqLayout();
  const tile = (c: number, r: number) => layout.tiles[r * layout.cols + c];

  it('has six department areas and every agent seated in its own department', () => {
    expect(layout.areas.map((a) => a.label).sort()).toEqual(
      Object.values(DEPARTMENTS)
        .map((d) => d.label)
        .sort(),
    );
    expect(Object.keys(seats)).toHaveLength(12);
    expect(new Set(Object.values(seats)).size).toBe(12);
    for (const m of CREW) {
      const seat = layout.furniture.find((f) => f.uid === seats[m.officeId])!;
      expect(seat.type).toBe('CUSHIONED_BENCH');
      expect(layout.areaTiles[seat.row * layout.cols + seat.col]).toBe(DEPARTMENTS[m.dept].label);
      // the desk is right above the seat, with a PC on it facing the seat
      const desk = layout.furniture.find(
        (f) =>
          f.type === 'DESK_FRONT' &&
          f.row === seat.row - 2 &&
          seat.col >= f.col &&
          seat.col < f.col + 3,
      );
      expect(desk).toBeDefined();
      expect(
        layout.furniture.some(
          (f) => f.type === 'PC_FRONT_OFF' && f.col === seat.col && f.row === desk!.row,
        ),
      ).toBe(true);
    }
    expect(areaMappings[DEPARTMENTS.risk.label]).toEqual([DEPARTMENTS.risk.label]);
  });

  it('places floor items on floor, wall items on walls, and nothing on top of anything else', () => {
    const taken = new Map<string, string>();
    for (const f of layout.furniture) {
      const [w, h, onWall] = FOOTPRINT[f.type];
      expect(w, f.type).toBeDefined();
      if (onWall) {
        for (let dc = 0; dc < w; dc++) expect(tile(f.col + dc, f.row + h - 1), f.uid).toBe(0);
        continue;
      }
      for (let dr = 0; dr < h; dr++) {
        for (let dc = 0; dc < w; dc++) {
          const t = tile(f.col + dc, f.row + dr);
          expect(t !== 0 && t !== 255, `${f.uid} on floor`).toBe(true);
          if (SURFACE.has(f.type)) continue;
          const k = `${f.col + dc},${f.row + dr}`;
          expect(taken.get(k), `${f.uid} overlaps ${taken.get(k)}`).toBeUndefined();
          taken.set(k, f.uid);
        }
      }
    }
  });

  it('connects every room: a walk from the Command Center reaches every seat', () => {
    const walkable = (c: number, r: number) => {
      const t = tile(c, r);
      if (t === 0 || t === 255 || t === undefined) return false;
      return true;
    };
    const seen = new Set<string>(['3,3']);
    const queue: Array<[number, number]> = [[3, 3]];
    while (queue.length) {
      const [c, r] = queue.shift()!;
      for (const [dc, dr] of [
        [1, 0],
        [-1, 0],
        [0, 1],
        [0, -1],
      ]) {
        const k = `${c + dc},${r + dr}`;
        if (!seen.has(k) && walkable(c + dc, r + dr)) {
          seen.add(k);
          queue.push([c + dc, r + dr]);
        }
      }
    }
    for (const uid of Object.values(seats)) {
      const s = layout.furniture.find((f) => f.uid === uid)!;
      expect(seen.has(`${s.col},${s.row}`), uid).toBe(true);
    }
  });
});

describe('BunjiRuntime', () => {
  function setup() {
    const store = new AgentStateStore();
    const sent: Array<Record<string, unknown>> = [];
    store.on('broadcast', (m) => sent.push(m));
    const rt = new BunjiRuntime(store);
    rt.install();
    return { store, rt, sent };
  }

  it('puts the twelve named agents in the office, each with its own look', () => {
    const { store } = setup();
    expect(store.size).toBe(12);
    const looks = new Set([...store.values()].map((a) => `${a.palette}:${a.repeat}`));
    expect(looks.size).toBe(12);
    expect(store.get(1)?.agentName).toBe('Gandalf');
    expect(store.get(12)?.directoryName).toBe('Independent Review');
  });

  it('refuses activity for agents or kinds it does not know, and tasks without an id', () => {
    expect(parseActivity({ agent: 'mallory', kind: 'task_started', task_id: 'x' })).toBeNull();
    expect(parseActivity({ agent: 'nami', kind: 'trade', task_id: 'x' })).toBeNull();
    expect(parseActivity({ agent: 'nami', kind: 'task_started' })).toBeNull();
    expect(parseActivity({ agent: 'nami', kind: 'waiting' })).toEqual({
      agent: 'nami',
      kind: 'waiting',
    });
  });

  it('shows a task exactly from its start to its end, then rests the agent', () => {
    const { rt, sent, store } = setup();
    expect(
      rt.handle({
        agent: 'franky',
        kind: 'task_started',
        task_id: 't',
        text: 'Downloading',
        tool: 'Bash',
      }),
    ).toBe(true);
    expect(rt.handle({ agent: 'franky', kind: 'task_started', task_id: 't' })).toBe(false); // repeat ignored
    expect(store.get(10)?.activeToolStatuses.get('t')).toBe('Downloading');
    expect(rt.handle({ agent: 'franky', kind: 'task_completed', task_id: 'nope' })).toBe(false);
    expect(rt.handle({ agent: 'franky', kind: 'task_completed', task_id: 't' })).toBe(true);
    expect(sent.map((m) => m.type)).toEqual([
      'agentStatus',
      'agentToolStart',
      'agentToolDone',
      'agentToolsClear',
      'agentStatus',
    ]);
    expect(sent[4]).toMatchObject({ id: 10, status: 'idle' });
    expect(store.get(10)?.turnActive).toBe(false);
  });

  it('brings back an agent closed from the office on its next activity', () => {
    const { rt, store } = setup();
    store.delete(3);
    rt.handle({ agent: 'nami', kind: 'task_started', task_id: 'w', text: 'Opened a window' });
    expect(store.get(3)?.agentName).toBe('Nami');
  });

  it('accepts only its own session and event name on the hook route', () => {
    const { rt } = setup();
    const ev = { agent: 'sanji', kind: 'waiting' };
    expect(
      rt.handleHookEvent('claude', {
        session_id: 'bunji-trader',
        hook_event_name: 'BunjiActivity',
        ...ev,
      }),
    ).toBe(false);
    expect(
      rt.handleHookEvent('bunji', { session_id: 'other', hook_event_name: 'BunjiActivity', ...ev }),
    ).toBe(false);
    expect(
      rt.handleHookEvent('bunji', {
        session_id: 'bunji-trader',
        hook_event_name: 'BunjiActivity',
        ...ev,
      }),
    ).toBe(true);
  });
});

describe('HQ server end to end', () => {
  it('serves the HQ and moves an agent only when activity is posted', async () => {
    const store = new AgentStateStore();
    const adapter = new FileStateAdapter({ namespace: 'standalone' });
    store.setAdapter(adapter);
    prepareHq(adapter);
    expect((readLayoutFromFile() as { layoutRevision: number }).layoutRevision).toBe(
      HQ_LAYOUT_REVISION,
    );
    expect(readConfig().hooksConsent['claude']).toBe('declined');

    const rt = new BunjiRuntime(store);
    rt.install();
    const server = new PixelAgentsServer();
    server.onHookEvent((p, e) => rt.handleHookEvent(p, e));
    const cfg = await server.start({ store, embedded: false });
    const ws = new WebSocket(`ws://127.0.0.1:${cfg.port}/ws?token=${cfg.token}`);
    const msgs: Array<Record<string, unknown>> = [];
    ws.on('message', (d: Buffer) => msgs.push(JSON.parse(d.toString())));
    await new Promise((r) => ws.on('open', r));
    ws.send(JSON.stringify({ type: 'webviewReady' }));
    await new Promise((r) => setTimeout(r, 500));

    const existing = msgs.find((m) => m.type === 'existingAgents') as {
      agents: number[];
      agentMeta: Record<string, { seatId: string }>;
    };
    expect(existing.agents).toHaveLength(12);
    expect(existing.agentMeta['1'].seatId).toBe('bunji-gandalf-seat');
    expect(msgs.some((m) => m.type === 'agentToolStart')).toBe(false); // idle until the engine does something

    const post = (body: Record<string, unknown>, auth = true) =>
      fetch(`http://127.0.0.1:${cfg.port}/api/hooks/bunji`, {
        method: 'POST',
        headers: {
          'content-type': 'application/json',
          ...(auth ? { authorization: `Bearer ${cfg.token}` } : {}),
        },
        body: JSON.stringify({
          session_id: 'bunji-trader',
          hook_event_name: 'BunjiActivity',
          ...body,
        }),
      });
    expect((await post({ agent: 'nami', kind: 'task_started', task_id: 'a' }, false)).status).toBe(
      401,
    );
    expect(
      (await post({ agent: 'nami', kind: 'task_started', task_id: 'a', text: 'Opened KXBTC15M' }))
        .status,
    ).toBe(200);
    await new Promise((r) => setTimeout(r, 300));
    const start = msgs.filter((m) => m.type === 'agentToolStart');
    expect(start).toHaveLength(1);
    expect(start[0]).toMatchObject({ id: 3, status: 'Opened KXBTC15M' });
    ws.terminate();
    server.stop();
  });
});

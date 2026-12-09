/**
 * Puts Bunji Trader's twelve agents in the office and moves them only on real
 * engine activity.
 *
 * The engine writes agent activity to its append-only event log
 * (bunji_trader/events.py); btc15bot/office_bridge.py reads that log and posts
 * each activity here as one BunjiActivity. Nothing in this file starts,
 * schedules or simulates work: with no activity an agent sits idle at its desk.
 *
 * Mapping onto the office protocol (the same messages Claude agents use):
 *   task_started   -> agentStatus active + agentToolStart (status = task text)
 *   task_completed -> agentToolDone; when the agent has no task left,
 *                     agentToolsClear + agentStatus idle
 *   message        -> a short-lived task: the bridge sends task_started and,
 *                     MESSAGE_SHOW_MS later, task_completed (the event happened;
 *                     the office just needs time to show it)
 *   waiting        -> agentStatus waiting (no input asked of the owner)
 *   error          -> agentToolPermission (the amber "..." bubble: needs a look)
 *   error_cleared  -> agentToolPermissionClear
 */
import { createAgentState } from '../agentState.js';
import type { AgentStateStore } from '../agentStateStore.js';
import type { AgentState } from '../types.js';
import { CREW, crewByKey, type CrewMember, DEPARTMENTS, TEAM_NAME } from './crew.js';

export const BUNJI_PROVIDER_ID = 'bunji';
export const BUNJI_SESSION_ID = 'bunji-trader';
export const BUNJI_HOOK_EVENT = 'BunjiActivity';
const MAX_STATUS_CHARS = 120;
/** Tools an agent can show at once; the oldest is closed past this (a missed completion). */
const MAX_OPEN_TASKS = 6;

export type BunjiKind = 'task_started' | 'task_completed' | 'waiting' | 'error' | 'error_cleared';

export interface BunjiActivity {
  agent: string;
  kind: BunjiKind;
  task_id?: string;
  text?: string;
  /** Short tool label the office uses to pick typing vs reading. */
  tool?: string;
}

const KINDS = new Set<BunjiKind>([
  'task_started',
  'task_completed',
  'waiting',
  'error',
  'error_cleared',
]);

/** Validate a posted body; null when it isn't a well-formed activity for a known agent. */
export function parseActivity(raw: unknown): BunjiActivity | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const r = raw as Record<string, unknown>;
  if (typeof r.agent !== 'string' || !crewByKey(r.agent)) return null;
  if (typeof r.kind !== 'string' || !KINDS.has(r.kind as BunjiKind)) return null;
  const str = (v: unknown) => (typeof v === 'string' && v.length > 0 ? v : undefined);
  const act: BunjiActivity = { agent: r.agent, kind: r.kind as BunjiKind };
  const taskId = str(r.task_id);
  const text = str(r.text);
  const tool = str(r.tool);
  if (taskId) act.task_id = taskId.slice(0, 80);
  if (text) act.text = text.slice(0, MAX_STATUS_CHARS);
  if (tool) act.tool = tool.slice(0, 24);
  if ((act.kind === 'task_started' || act.kind === 'task_completed') && !act.task_id) return null;
  return act;
}

export class BunjiRuntime {
  constructor(private readonly store: AgentStateStore) {}

  /** Add the twelve agents (idempotent). */
  install(): void {
    for (const m of CREW) {
      if (this.store.has(m.officeId)) continue;
      this.store.set(m.officeId, this.stateFor(m));
    }
    this.store.nextAgentId.current = Math.max(this.store.nextAgentId.current, CREW.length + 1);
  }

  private stateFor(m: CrewMember): AgentState {
    return createAgentState({
      id: m.officeId,
      sessionId: `${BUNJI_SESSION_ID}:${m.key}`,
      projectDir: '',
      jsonlFile: '',
      // Not a terminal this server owns; watched only.
      isExternal: true,
      hooksOnly: true,
      hookDelivered: true,
      directoryName: DEPARTMENTS[m.dept].label,
      teamName: TEAM_NAME,
      agentName: m.name,
      palette: m.palette,
      repeat: m.repeat,
    });
  }

  /** Apply one activity. Returns false when it was ignored (unknown agent, unknown task). */
  handle(act: BunjiActivity): boolean {
    const m = crewByKey(act.agent);
    if (!m) return false;
    // An agent closed from the office comes back with its next real activity.
    if (!this.store.has(m.officeId)) this.store.set(m.officeId, this.stateFor(m));
    const agent = this.store.get(m.officeId)!;
    const id = m.officeId;
    switch (act.kind) {
      case 'task_started': {
        const toolId = act.task_id!;
        if (agent.activeToolStatuses.has(toolId)) return false;
        while (agent.activeToolStatuses.size >= MAX_OPEN_TASKS) {
          const oldest = agent.activeToolStatuses.keys().next().value as string;
          this.finish(id, agent, oldest);
        }
        const status = act.text ?? 'Working';
        const toolName = act.tool ?? 'Task';
        agent.activeToolIds.add(toolId);
        agent.activeToolStatuses.set(toolId, status);
        agent.activeToolNames.set(toolId, toolName);
        agent.isWaiting = false;
        const wasActive = agent.turnActive;
        agent.turnActive = true;
        agent.lastDataAt = Date.now();
        if (!wasActive) this.store.broadcast({ type: 'agentStatus', id, status: 'active' });
        this.store.broadcast({ type: 'agentToolStart', id, toolId, status, toolName });
        return true;
      }
      case 'task_completed':
        if (!agent.activeToolStatuses.has(act.task_id!)) return false;
        this.finish(id, agent, act.task_id!);
        return true;
      case 'waiting':
        agent.isWaiting = true;
        this.store.broadcast({ type: 'agentStatus', id, status: 'waiting' });
        return true;
      case 'error':
        agent.permissionSent = true;
        this.store.broadcast({ type: 'agentToolPermission', id });
        return true;
      case 'error_cleared':
        if (!agent.permissionSent) return false;
        agent.permissionSent = false;
        this.store.broadcast({ type: 'agentToolPermissionClear', id });
        return true;
    }
  }

  private finish(id: number, agent: AgentState, toolId: string): void {
    agent.activeToolIds.delete(toolId);
    agent.activeToolStatuses.delete(toolId);
    agent.activeToolNames.delete(toolId);
    this.store.broadcast({ type: 'agentToolDone', id, toolId });
    if (agent.activeToolStatuses.size === 0) {
      agent.turnActive = false;
      this.store.broadcast({ type: 'agentToolsClear', id });
      this.store.broadcast({ type: 'agentStatus', id, status: 'idle' });
    }
  }

  /** Accept a hook POST. The body must name our session and event, then be a valid activity. */
  handleHookEvent(providerId: string, event: Record<string, unknown>): boolean {
    if (providerId !== BUNJI_PROVIDER_ID) return false;
    if (event.session_id !== BUNJI_SESSION_ID || event.hook_event_name !== BUNJI_HOOK_EVENT) {
      return false;
    }
    const act = parseActivity(event);
    return act ? this.handle(act) : false;
  }
}

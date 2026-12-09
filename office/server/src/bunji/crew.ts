/**
 * Bunji Trader's twelve runtime agents as the office shows them.
 *
 * Mirrors bunji_trader/agents.py CREW (ids, names, titles, departments). The
 * office never invents an agent and never moves one on its own: each agent's
 * look and desk are fixed here, and everything it does on screen comes from an
 * event the engine really wrote (see bunjiRuntime.ts).
 */
import { BUNJI_AREA_COLORS } from '../constants.js';

export interface Department {
  /** Area label in the HQ layout; also the agents' directoryName. */
  label: string;
  color: string;
}

export const DEPARTMENTS = {
  command: { label: 'Command Center', color: BUNJI_AREA_COLORS.command },
  risk: { label: 'Risk Management', color: BUNJI_AREA_COLORS.risk },
  intel: { label: 'Market Intelligence', color: BUNJI_AREA_COLORS.intel },
  strategy: { label: 'Strategy and Research Lab', color: BUNJI_AREA_COLORS.strategy },
  ops: { label: 'Trading Operations', color: BUNJI_AREA_COLORS.ops },
  review: { label: 'Independent Review', color: BUNJI_AREA_COLORS.review },
} as const satisfies Record<string, Department>;

export type DeptKey = keyof typeof DEPARTMENTS;

export interface CrewMember {
  /** Office agent id (stable: seats and cards key on it). */
  officeId: number;
  /** Engine id, as in bunji_trader/agents.py and the event log's `agent` column. */
  key: string;
  name: string;
  title: string;
  dept: DeptKey;
  /** Character palette (0-5) and copy (hue-shifted repeat), so no two look alike. */
  palette: number;
  repeat: number;
}

const ROWS: Array<[string, string, string, DeptKey]> = [
  ['gandalf', 'Gandalf', 'Commander / Chief Trading Officer', 'command'],
  ['thorin', 'Thorin', 'Chief Risk Officer', 'risk'],
  ['nami', 'Nami', 'Market Scout / Opportunity Detection', 'intel'],
  ['legolas', 'Legolas', 'Technical Analyst', 'intel'],
  ['robin', 'Nico Robin', 'News & Events Researcher', 'intel'],
  ['law', 'Trafalgar Law', 'Trading Strategist', 'strategy'],
  ['aragorn', 'Aragorn', 'Quantitative Researcher', 'strategy'],
  ['vegapunk', 'Vegapunk', 'Machine Learning Researcher', 'strategy'],
  ['sanji', 'Sanji', 'Execution Specialist', 'ops'],
  ['franky', 'Franky', 'Data Integrity Engineer', 'ops'],
  ['usopp', 'Usopp', "Skeptic / Devil's Advocate", 'review'],
  ['chopper', 'Chopper', 'Performance Auditor / Learning Manager', 'review'],
];

export const CREW: readonly CrewMember[] = ROWS.map(([key, name, title, dept], i) => ({
  officeId: i + 1,
  key,
  name,
  title,
  dept,
  palette: i % 6,
  repeat: Math.floor(i / 6),
}));

export function crewByKey(key: string): CrewMember | undefined {
  return CREW.find((c) => c.key === key);
}

export const TEAM_NAME = 'Bunji Trader';

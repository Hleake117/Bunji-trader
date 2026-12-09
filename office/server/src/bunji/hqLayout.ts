/**
 * The Bunji Trader HQ: six department rooms, one desk per agent.
 *
 *   row 0      void (wall decorations hang into it)
 *   row 1      outer wall
 *   rows 2-9   Command Center | Risk Management | Market Intelligence
 *   rows 10-11 wall, with a doorway into each lower room
 *   rows 12-19 Strategy and Research Lab | Trading Operations | Independent Review
 *   row 20     outer wall
 *
 * Columns: walls at 0, 14, 28, 42; rooms at 1-13, 15-27, 29-41, with doorways
 * between neighbours. A workstation is a front desk with a PC on it and a bench
 * below; the bench is the seat (its uid is the agent's seatId). Built from the
 * bundled furniture only; every uid is deterministic so a rebuilt layout keeps
 * every agent's seat.
 */
import { CREW, DEPARTMENTS, type DeptKey } from './crew.js';

export const HQ_LAYOUT_REVISION = 1001;

const COLS = 43;
const ROWS = 21;
const WALL = 0;
const VOID = 255;

type Color = { h: number; s: number; b: number; c: number };
const WALL_COLOR: Color = { h: 214, s: 30, b: -100, c: -55 };
const WOOD: Color = { h: 25, s: 48, b: -43, c: -88 };
const BLUE: Color = { h: 209, s: 39, b: -25, c: -80 };
const STONE: Color = { h: 209, s: 0, b: -16, c: -8 };

interface Room {
  dept: DeptKey;
  x0: number;
  /** first and last floor rows */
  top: number;
  bottom: number;
  /** wall rows above the room (decorations hang on the last one) */
  wallRows: number[];
  floor: number;
  color: Color;
}

const ROOMS: Room[] = [
  { dept: 'command', x0: 1, top: 2, bottom: 9, wallRows: [1], floor: 7, color: WOOD },
  { dept: 'risk', x0: 15, top: 2, bottom: 9, wallRows: [1], floor: 1, color: BLUE },
  { dept: 'intel', x0: 29, top: 2, bottom: 9, wallRows: [1], floor: 9, color: STONE },
  { dept: 'strategy', x0: 1, top: 12, bottom: 19, wallRows: [10, 11], floor: 7, color: WOOD },
  { dept: 'ops', x0: 15, top: 12, bottom: 19, wallRows: [10, 11], floor: 1, color: BLUE },
  { dept: 'review', x0: 29, top: 12, bottom: 19, wallRows: [10, 11], floor: 9, color: STONE },
];
const ROOM_W = 13;

/** Desk columns for a room with n workstations (desk is 3 wide). */
function deskCols(x0: number, n: number): number[] {
  if (n === 1) return [x0 + 5];
  if (n === 2) return [x0 + 2, x0 + 8];
  return [x0 + 1, x0 + 5, x0 + 9];
}

export interface PlacedItem {
  uid: string;
  type: string;
  col: number;
  row: number;
}

export interface HqLayout {
  version: 1;
  cols: number;
  rows: number;
  layoutRevision: number;
  tiles: number[];
  tileColors: Array<Color | null>;
  furniture: PlacedItem[];
  areas: Array<{ label: string; color: string }>;
  areaTiles: Array<string | null>;
  pets: [];
}

export interface HqBuild {
  layout: HqLayout;
  /** office agent id -> seat uid */
  seats: Record<number, string>;
  /** directoryName (department label) -> area labels */
  areaMappings: Record<string, string[]>;
}

export function buildHqLayout(): HqBuild {
  const tiles = new Array<number>(COLS * ROWS).fill(VOID);
  const colors = new Array<Color | null>(COLS * ROWS).fill(null);
  const areaTiles = new Array<string | null>(COLS * ROWS).fill(null);
  const at = (c: number, r: number) => r * COLS + c;
  const setTile = (c: number, r: number, t: number, color: Color | null) => {
    tiles[at(c, r)] = t;
    colors[at(c, r)] = color;
  };

  // Walls everywhere from row 1 to row 20, then carve the rooms.
  for (let r = 1; r < ROWS; r++) for (let c = 0; c < COLS; c++) setTile(c, r, WALL, WALL_COLOR);
  for (const room of ROOMS) {
    const label = DEPARTMENTS[room.dept].label;
    for (let r = room.top; r <= room.bottom; r++) {
      for (let c = room.x0; c < room.x0 + ROOM_W; c++) {
        setTile(c, r, room.floor, room.color);
        areaTiles[at(c, r)] = label;
      }
    }
  }
  // Doorways: between side-by-side rooms (2 tiles high) and down into each lower room (2 wide).
  for (const wc of [14, 28]) {
    for (const r of [5, 6, 15, 16]) setTile(wc, r, 9, STONE);
  }
  for (const x0 of [1, 15, 29]) {
    for (const r of [10, 11]) {
      setTile(x0 + 6, r, 9, STONE);
      setTile(x0 + 7, r, 9, STONE);
    }
  }

  const furniture: PlacedItem[] = [];
  const seats: Record<number, string> = {};
  const add = (uid: string, type: string, col: number, row: number) =>
    furniture.push({ uid: `bunji-${uid}`, type, col, row });

  for (const room of ROOMS) {
    const members = CREW.filter((m) => m.dept === room.dept);
    const cols = deskCols(room.x0, members.length);
    members.forEach((m, k) => {
      const c = cols[k];
      add(`${m.key}-desk`, 'DESK_FRONT', c, room.top + 1);
      add(`${m.key}-pc`, 'PC_FRONT_OFF', c + 1, room.top + 1);
      add(`${m.key}-seat`, 'CUSHIONED_BENCH', c + 1, room.top + 3);
      seats[m.officeId] = `bunji-${m.key}-seat`;
    });

    // Decorations: hung on the wall above the room (2-high items need two wall
    // rows or a void row above the wall), a plant in the far corner.
    const hang = room.wallRows[room.wallRows.length - 1] - 1;
    const d = room.dept;
    if (d === 'command') {
      add(`${d}-whiteboard`, 'WHITEBOARD', room.x0 + 1, hang);
      add(`${d}-clock`, 'CLOCK', room.x0 + 10, hang);
      add(`${d}-table`, 'SMALL_TABLE_FRONT', room.x0 + 9, room.top + 5);
      add(`${d}-coffee`, 'COFFEE', room.x0 + 9, room.top + 5);
    } else if (d === 'risk') {
      add(`${d}-clock`, 'CLOCK', room.x0 + 1, hang);
      add(`${d}-painting`, 'LARGE_PAINTING', room.x0 + 9, hang);
    } else if (d === 'intel' || d === 'strategy') {
      add(`${d}-shelf`, 'DOUBLE_BOOKSHELF', room.x0 + 4, hang);
      add(`${d}-whiteboard`, 'WHITEBOARD', room.x0 + 9, hang);
    } else if (d === 'ops') {
      add(`${d}-painting`, 'SMALL_PAINTING', room.x0 + 1, hang);
      add(`${d}-clock`, 'CLOCK', room.x0 + 10, hang);
      add(`${d}-bin`, 'BIN', room.x0 + 1, room.bottom);
    } else {
      add(`${d}-painting`, 'SMALL_PAINTING_2', room.x0 + 2, hang);
      add(`${d}-shelf`, 'DOUBLE_BOOKSHELF', room.x0 + 9, hang);
    }
    add(`${d}-plant`, 'PLANT', room.x0 + ROOM_W - 1, room.bottom - 1);
  }

  const areas = ROOMS.map((r) => ({
    label: DEPARTMENTS[r.dept].label,
    color: DEPARTMENTS[r.dept].color,
  }));
  const areaMappings: Record<string, string[]> = {};
  for (const a of areas) areaMappings[a.label] = [a.label];

  return {
    layout: {
      version: 1,
      cols: COLS,
      rows: ROWS,
      layoutRevision: HQ_LAYOUT_REVISION,
      tiles,
      tileColors: colors,
      furniture,
      areas,
      areaTiles,
      pets: [],
    },
    seats,
    areaMappings,
  };
}

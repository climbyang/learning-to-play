import { el } from "./dom";

const SVG_NS = "http://www.w3.org/2000/svg";

interface BarSpec {
  type: "bar";
  title?: string;
  data?: { label: unknown; value: unknown }[];
  labels?: unknown[];
  values?: unknown[];
}
interface TableSpec {
  type: "table";
  title?: string;
  headers?: unknown[];
  rows?: unknown[][];
}

interface ChessSpec {
  type: "chess";
  title?: string;
  fen?: unknown;
}

// Pieces are drawn as shapes on a 100x100 grid, because TV fonts draw the chess glyphs inconsistently.
const PIECE_BASE = "M20 90H80V81H20Z";
const PIECE_PATH: Record<string, string> = {
  k: "M45 5H55V12H62V22H55V30H45V22H38V12H45ZM31 81L23 48Q22 32 37 32Q50 32 50 46Q50 32 63 32Q78 32 77 48L69 81Z",
  q: "M31 81L19 34L35 54L38 24L50 52L62 24L65 54L81 34L69 81ZM19 26a5 5 0 1 0 .01 0ZM38 16a5 5 0 1 0 .01 0ZM62 16a5 5 0 1 0 .01 0ZM81 26a5 5 0 1 0 .01 0Z",
  r: "M27 16H38V25H45V16H55V25H62V16H73V38H66L69 81H31L34 38H27Z",
  b: "M50 8a5 5 0 1 0 .01 0ZM50 20Q70 40 60 58H40Q30 40 50 20ZM41 60H59L66 81H34ZM56 32L47 46",
  n: "M29 81Q30 58 46 50L35 55L23 50L20 40L40 23L41 10L52 19Q78 28 73 81ZM39 33h.01",
  p: "M50 16a13 13 0 1 0 .01 0ZM39 45H61L58 52Q68 64 71 81H29Q32 64 42 52Z",
};

/** Board rows from a FEN (rank 8 first), each 8 entries of a piece letter or "". */
export function parseFenBoard(fen: unknown): { rows: string[][]; whiteToMove: boolean } | null {
  if (typeof fen !== "string") return null;
  const fields = fen.trim().split(/\s+/);
  const ranks = fields[0].split("/");
  if (ranks.length !== 8) return null;
  const rows: string[][] = [];
  for (const rank of ranks) {
    const row: string[] = [];
    for (const ch of rank) {
      if (ch >= "1" && ch <= "8") {
        for (let i = 0; i < Number(ch); i++) row.push("");
      } else if (/^[kqrbnpKQRBNP]$/.test(ch)) {
        row.push(ch);
      } else return null;
    }
    if (row.length !== 8) return null;
    rows.push(row);
  }
  return { rows, whiteToMove: fields[1] !== "b" };
}

function renderChess(spec: ChessSpec): HTMLElement | null {
  const parsed = parseFenBoard(spec.fen);
  if (!parsed) return null;
  const sq = 56;
  const margin = 32;
  const size = sq * 8 + margin * 2;
  const files = "abcdefgh";
  const root = svg("svg", { viewBox: `0 0 ${size} ${size}`, width: size, height: size, class: "figure-svg figure-chess" });
  // Drawn from the side to move's point of view.
  const flip = !parsed.whiteToMove;
  for (let r = 0; r < 8; r++) {
    for (let c = 0; c < 8; c++) {
      const row = flip ? 7 - r : r;
      const col = flip ? 7 - c : c;
      const x = margin + c * sq;
      const y = margin + r * sq;
      const light = (row + col) % 2 === 0;
      root.appendChild(svg("rect", { x, y, width: sq, height: sq, fill: light ? "#eed8b0" : "#b07a4f" }));
      const piece = parsed.rows[row][col];
      if (piece) {
        const white = piece === piece.toUpperCase();
        root.appendChild(svg("path", {
          d: PIECE_PATH[piece.toLowerCase()] + PIECE_BASE,
          transform: `translate(${x} ${y}) scale(${sq / 100})`,
          fill: white ? "#ffffff" : "#161616", stroke: white ? "#161616" : "#ffffff",
          "stroke-width": white ? 4.5 : 3, "stroke-linejoin": "round", "stroke-linecap": "round",
          class: "chess-piece " + (white ? "chess-white" : "chess-black"),
        }));
      }
    }
  }
  for (let i = 0; i < 8; i++) {
    const file = files[flip ? 7 - i : i];
    const rank = String(flip ? i + 1 : 8 - i);
    root.appendChild(svg("text", { x: margin + i * sq + sq / 2, y: size - 8, "text-anchor": "middle", fill: "#fff", "font-size": 22 }, file));
    root.appendChild(svg("text", { x: margin / 2, y: margin + i * sq + sq * 0.62, "text-anchor": "middle", fill: "#fff", "font-size": 22 }, rank));
  }
  const wrap = el("div", "figure");
  if (spec.title) wrap.appendChild(el("div", "figure-title", String(spec.title)));
  wrap.appendChild(root);
  return wrap;
}

function svg(tag: string, attrs: Record<string, string | number>, text?: string): SVGElement {
  const e = document.createElementNS(SVG_NS, tag);
  for (const k of Object.keys(attrs)) e.setAttribute(k, String(attrs[k]));
  if (text !== undefined) e.textContent = text;
  return e;
}

function barPoints(spec: BarSpec): { label: string; value: number }[] | null {
  let pts: { label: string; value: number }[] = [];
  if (Array.isArray(spec.data)) {
    pts = spec.data.map((d) => ({ label: String(d?.label), value: Number(d?.value) }));
  } else if (Array.isArray(spec.labels) && Array.isArray(spec.values)) {
    pts = spec.labels.map((l, i) => ({ label: String(l), value: Number(spec.values?.[i]) }));
  } else return null;
  if (pts.length === 0 || pts.some((p) => !isFinite(p.value) || p.value < 0)) return null;
  return pts;
}

function renderBar(spec: BarSpec): HTMLElement | null {
  const pts = barPoints(spec);
  if (!pts) return null;
  const W = 760;
  const H = 360;
  const top = 20;
  const bottom = 60;
  const max = Math.max(...pts.map((p) => p.value)) || 1;
  const slot = W / pts.length;
  const root = svg("svg", { viewBox: `0 0 ${W} ${H}`, width: W, height: H, class: "figure-svg" });
  pts.forEach((p, i) => {
    const h = ((H - top - bottom) * p.value) / max;
    const x = i * slot + slot * 0.15;
    root.appendChild(svg("rect", { x, y: H - bottom - h, width: slot * 0.7, height: h, fill: "#4fc3f7" }));
    root.appendChild(
      svg("text", { x: x + slot * 0.35, y: H - bottom - h - 8, "text-anchor": "middle", fill: "#fff", "font-size": 32 }, String(p.value)),
    );
    root.appendChild(
      svg("text", { x: x + slot * 0.35, y: H - 20, "text-anchor": "middle", fill: "#fff", "font-size": 32 }, p.label),
    );
  });
  const wrap = el("div", "figure");
  if (spec.title) wrap.appendChild(el("div", "figure-title", String(spec.title)));
  wrap.appendChild(root);
  return wrap;
}

function renderTable(spec: TableSpec): HTMLElement | null {
  if (!Array.isArray(spec.rows) || spec.rows.length === 0 || !spec.rows.every(Array.isArray)) return null;
  const t = el("table", "figure-table");
  if (Array.isArray(spec.headers)) {
    const tr = el("tr");
    spec.headers.forEach((c) => tr.appendChild(el("th", undefined, String(c))));
    t.appendChild(tr);
  }
  spec.rows.forEach((r) => {
    const tr = el("tr");
    r.forEach((c) => tr.appendChild(el("td", undefined, String(c))));
    t.appendChild(tr);
  });
  const wrap = el("div", "figure");
  if (spec.title) wrap.appendChild(el("div", "figure-title", String(spec.title)));
  wrap.appendChild(t);
  return wrap;
}

/** Render a figure spec (JSON string) as SVG/HTML. Unknown or malformed figures return null (hidden). */
export function renderFigure(json: string | null): HTMLElement | null {
  if (!json) return null;
  let spec: { type?: unknown };
  try {
    spec = JSON.parse(json);
  } catch {
    return null;
  }
  if (!spec || typeof spec !== "object") return null;
  if (spec.type === "bar") return renderBar(spec as BarSpec);
  if (spec.type === "table") return renderTable(spec as TableSpec);
  if (spec.type === "chess") return renderChess(spec as ChessSpec);
  return null;
}

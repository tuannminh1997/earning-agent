import { render } from "@testing-library/react";
import { CircleDollarSign, Settings, TrendingUp } from "lucide-react";
import type { ComponentType } from "react";
import { describe, expect, it } from "vitest";

import { FuturesIcon } from "@/components/futures/FuturesIcon";
import { SpotIcon } from "@/components/futures/SpotIcon";
import type { TabGlyphProps } from "@/components/futures/tabIcons";

/* ------------------------------------------------------------------------------------
 * Geometry helpers — the four glyphs are measured in USER UNITS inside their viewBox,
 * so "same weight/size" is a number, not an opinion.
 * ---------------------------------------------------------------------------------- */

interface Box {
  minX: number;
  minY: number;
  maxX: number;
  maxY: number;
}

interface Point {
  x: number;
  y: number;
}

const UNIT = /[a-zA-Z]|-?(?:\d*\.\d+|\d+)(?:[eE][-+]?\d+)?/g;

function merge(a: Box | null, b: Box): Box {
  if (!a) return b;
  return {
    minX: Math.min(a.minX, b.minX),
    minY: Math.min(a.minY, b.minY),
    maxX: Math.max(a.maxX, b.maxX),
    maxY: Math.max(a.maxY, b.maxY),
  };
}

/** The ellipse points where an (unrotated) arc reaches its horizontal/vertical extreme. */
function arcExtremes(
  x1: number,
  y1: number,
  rxIn: number,
  ryIn: number,
  rotationDeg: number,
  largeArc: number,
  sweep: number,
  x2: number,
  y2: number,
): Point[] {
  if (rotationDeg !== 0) throw new Error("the extents helper only handles unrotated arcs");
  let rx = Math.abs(rxIn);
  let ry = Math.abs(ryIn);
  if (rx === 0 || ry === 0) return [{ x: x2, y: y2 }];

  const dx = (x1 - x2) / 2;
  const dy = (y1 - y2) / 2;
  const lambda = (dx * dx) / (rx * rx) + (dy * dy) / (ry * ry);
  if (lambda > 1) {
    rx *= Math.sqrt(lambda);
    ry *= Math.sqrt(lambda);
  }

  const numerator = rx * rx * ry * ry - rx * rx * dy * dy - ry * ry * dx * dx;
  const denominator = rx * rx * dy * dy + ry * ry * dx * dx;
  const factor = (largeArc === sweep ? -1 : 1) * Math.sqrt(Math.max(0, numerator / denominator));
  const cxp = (factor * rx * dy) / ry;
  const cyp = (-factor * ry * dx) / rx;
  const cx = cxp + (x1 + x2) / 2;
  const cy = cyp + (y1 + y2) / 2;

  const ux = (dx - cxp) / rx;
  const uy = (dy - cyp) / ry;
  const vx = (-dx - cxp) / rx;
  const vy = (-dy - cyp) / ry;
  const start = Math.atan2(uy, ux);
  let delta = Math.atan2(ux * vy - uy * vx, ux * vx + uy * vy);
  if (!sweep && delta > 0) delta -= 2 * Math.PI;
  if (sweep && delta < 0) delta += 2 * Math.PI;

  const points: Point[] = [{ x: x2, y: y2 }];
  for (const angle of [0, Math.PI / 2, Math.PI, (3 * Math.PI) / 2]) {
    // Does this axis angle fall inside [start, start + delta]?
    const relative = Math.atan2(Math.sin(angle - start), Math.cos(angle - start));
    const inside =
      delta >= 0 ? relative >= 0 && relative <= delta : relative <= 0 && relative >= delta;
    if (inside) points.push({ x: cx + rx * Math.cos(angle), y: cy + ry * Math.sin(angle) });
  }
  return points;
}

/** Extents of one `d` string (M/m, L/l, H/h, V/v, A/a, Z/z — what these glyphs use). */
function pathBox(d: string): Box {
  const tokens = d.match(UNIT) ?? [];
  const points: Point[] = [];
  let cx = 0;
  let cy = 0;
  let startX = 0;
  let startY = 0;
  let command = "";
  let i = 0;
  const num = () => Number(tokens[i++]);

  while (i < tokens.length) {
    const token = tokens[i] ?? "";
    if (/[a-zA-Z]/.test(token)) {
      command = token;
      i += 1;
    } else if (!command) {
      throw new Error(`path data started without a command: ${d}`);
    }
    const upper = command.toUpperCase();
    const relative = command !== upper;

    if (upper === "Z") {
      cx = startX;
      cy = startY;
      points.push({ x: cx, y: cy });
      continue;
    }
    if (upper === "M") {
      cx = num() + (relative ? cx : 0);
      cy = num() + (relative ? cy : 0);
      startX = cx;
      startY = cy;
      points.push({ x: cx, y: cy });
      command = relative ? "l" : "L";
      continue;
    }
    if (upper === "L") {
      cx = num() + (relative ? cx : 0);
      cy = num() + (relative ? cy : 0);
      points.push({ x: cx, y: cy });
      continue;
    }
    if (upper === "H") {
      cx = num() + (relative ? cx : 0);
      points.push({ x: cx, y: cy });
      continue;
    }
    if (upper === "V") {
      cy = num() + (relative ? cy : 0);
      points.push({ x: cx, y: cy });
      continue;
    }
    if (upper === "A") {
      const rx = num();
      const ry = num();
      const rotation = num();
      const largeArc = num();
      const sweep = num();
      const x = num() + (relative ? cx : 0);
      const y = num() + (relative ? cy : 0);
      points.push(
        { x: cx, y: cy },
        ...arcExtremes(cx, cy, rx, ry, rotation, largeArc, sweep, x, y),
      );
      cx = x;
      cy = y;
      continue;
    }
    throw new Error(`the extents helper does not handle "${command}" yet (in ${d})`);
  }

  if (!points.length) throw new Error(`no geometry in: ${d}`);
  return points.reduce<Box>(
    (box, point) => merge(box, { minX: point.x, minY: point.y, maxX: point.x, maxY: point.y }),
    { minX: Infinity, minY: Infinity, maxX: -Infinity, maxY: -Infinity },
  );
}

/** The ink extents of a glyph, in viewBox user units (stroke width/caps excluded). */
function inkBox(svg: SVGSVGElement): Box {
  let box: Box | null = null;
  for (const child of Array.from(svg.children)) {
    const tag = child.tagName.toLowerCase();
    if (tag === "path") {
      box = merge(box, pathBox(child.getAttribute("d") ?? ""));
      continue;
    }
    if (tag === "line") {
      const x1 = Number(child.getAttribute("x1"));
      const y1 = Number(child.getAttribute("y1"));
      const x2 = Number(child.getAttribute("x2"));
      const y2 = Number(child.getAttribute("y2"));
      box = merge(merge(box, { minX: x1, minY: y1, maxX: x1, maxY: y1 }), {
        minX: x2,
        minY: y2,
        maxX: x2,
        maxY: y2,
      });
      continue;
    }
    if (tag === "rect") {
      const x = Number(child.getAttribute("x") ?? 0);
      const y = Number(child.getAttribute("y") ?? 0);
      const w = Number(child.getAttribute("width") ?? 0);
      const h = Number(child.getAttribute("height") ?? 0);
      box = merge(merge(box, { minX: x, minY: y, maxX: x, maxY: y }), {
        minX: x + w,
        minY: y + h,
        maxX: x + w,
        maxY: y + h,
      });
      continue;
    }
    if (tag === "circle" || tag === "ellipse") {
      const cx = Number(child.getAttribute("cx") ?? 0);
      const cy = Number(child.getAttribute("cy") ?? 0);
      const rx = Number(child.getAttribute(tag === "circle" ? "r" : "rx") ?? 0);
      const ry = Number(child.getAttribute(tag === "circle" ? "r" : "ry") ?? 0);
      box = merge(merge(box, { minX: cx - rx, minY: cy - ry, maxX: cx + rx, maxY: cy + ry }), {
        minX: cx - rx,
        minY: cy - ry,
        maxX: cx + rx,
        maxY: cy + ry,
      });
      continue;
    }
    throw new Error(`the extents helper does not handle <${tag}> yet`);
  }
  if (!box) throw new Error("the glyph drew nothing");
  return box;
}

const spanX = (box: Box) => box.maxX - box.minX;
const spanY = (box: Box) => box.maxY - box.minY;
const midX = (box: Box) => (box.minX + box.maxX) / 2;
const midY = (box: Box) => (box.minY + box.maxY) / 2;

/** The four tab glyphs, exactly as TabHeader/BottomNav draw them. */
const GLYPHS: { name: string; Icon: ComponentType<TabGlyphProps> }[] = [
  { name: "futures (FuturesIcon)", Icon: FuturesIcon },
  { name: "spot (SpotIcon)", Icon: SpotIcon },
  { name: "predict (TrendingUp)", Icon: TrendingUp },
  { name: "settings (Settings)", Icon: Settings },
];

function glyphSvg(Icon: ComponentType<TabGlyphProps>): SVGSVGElement {
  const view = render(<Icon className="size-5" strokeWidth={2.2} />);
  const svg = view.container.querySelector("svg");
  if (!svg) throw new Error("the glyph rendered no <svg>");
  return svg;
}

/* ------------------------------------------------------------------------------------
 * Parity: the Spot glyph must read as the same size and weight as its three siblings.
 * ---------------------------------------------------------------------------------- */

describe("tab glyph optical parity at size-5 / strokeWidth 2.2", () => {
  it.each(GLYPHS)("$name shares the 24×24 box, the stroke tokens and currentColor", ({ Icon }) => {
    const svg = glyphSvg(Icon);

    expect(svg).toHaveAttribute("viewBox", "0 0 24 24");
    expect(svg).toHaveClass("size-5");
    expect(svg).toHaveAttribute("stroke-width", "2.2");
    expect(svg).toHaveAttribute("fill", "none");
    expect(svg).toHaveAttribute("stroke", "currentColor");
    expect(svg).toHaveAttribute("stroke-linecap", "round");
    expect(svg).toHaveAttribute("stroke-linejoin", "round");
  });

  it.each(GLYPHS)(
    "$name sits centred in the 24×24 box and fills it like its siblings",
    ({ Icon }) => {
      const box = inkBox(glyphSvg(Icon));

      // Optically centred — every sibling's ink is balanced around (12, 12).
      expect(Math.abs(midX(box) - 12)).toBeLessThanOrEqual(1.5);
      expect(Math.abs(midY(box) - 12)).toBeLessThanOrEqual(1.5);
      // Same visual size class: neither a tiny mark nor a glyph spilling out of the box.
      expect(spanX(box)).toBeGreaterThanOrEqual(9);
      expect(spanY(box)).toBeGreaterThanOrEqual(9);
      expect(box.minX).toBeGreaterThanOrEqual(1);
      expect(box.minY).toBeGreaterThanOrEqual(1);
      expect(box.maxX).toBeLessThanOrEqual(23);
      expect(box.maxY).toBeLessThanOrEqual(23);
    },
  );

  it("SpotIcon's bounding box matches FuturesIcon's candlesticks within 1.5 units", () => {
    const spot = inkBox(glyphSvg(SpotIcon));
    const futures = inkBox(glyphSvg(FuturesIcon));

    expect(Math.abs(spanX(spot) - spanX(futures))).toBeLessThanOrEqual(1.5);
    expect(Math.abs(spanY(spot) - spanY(futures))).toBeLessThanOrEqual(1.5);
    expect(Math.abs(midX(spot) - midX(futures))).toBeLessThanOrEqual(0.75);
    expect(Math.abs(midY(spot) - midY(futures))).toBeLessThanOrEqual(0.75);
  });

  it("both custom glyphs default to strokeWidth 2 when the call site passes nothing", () => {
    for (const Icon of [FuturesIcon, SpotIcon]) {
      const view = render(<Icon />);
      expect(view.container.querySelector("svg")).toHaveAttribute("stroke-width", "2");
      view.unmount();
    }
  });
});

/* ------------------------------------------------------------------------------------
 * The owner's complaint, as a guard: NO outer ring on the Spot glyph.
 * ---------------------------------------------------------------------------------- */

describe("SpotIcon has no enclosing ring", () => {
  it("draws no <circle> and no <ellipse>", () => {
    const svg = glyphSvg(SpotIcon);

    expect(svg.querySelector("circle")).toBeNull();
    expect(svg.querySelector("ellipse")).toBeNull();
    expect(svg.innerHTML).not.toMatch(/<\s*(circle|ellipse)\b/i);
    // Only open strokes — nothing that could be a filled disc.
    expect(svg.querySelectorAll("[fill]:not([fill='none'])")).toHaveLength(0);
    for (const child of Array.from(svg.children)) {
      expect(child.getAttribute("fill")).not.toBe("currentColor");
    }
  });

  it("is monoline, unfilled and colour-free: it inherits currentColor only", () => {
    const svg = glyphSvg(SpotIcon);

    expect(svg).toHaveAttribute("fill", "none");
    expect(svg).toHaveAttribute("stroke", "currentColor");
    // No hardcoded colour anywhere in the markup.
    expect(svg.outerHTML).not.toMatch(/#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(/);

    const strokes = svg.querySelectorAll("path, rect, line, polyline, polygon");
    expect(strokes.length).toBeGreaterThan(0);
    for (const stroke of Array.from(strokes)) {
      expect(stroke.getAttribute("stroke")).toBeNull(); // inherited from the <svg>
      expect(stroke.getAttribute("stroke-width")).toBeNull(); // inherited (2.2 at size-5)
      expect(stroke.getAttribute("fill")).toBeNull();
    }
  });

  it("draws a $ stroke form: a vertical stroke plus two open bowls", () => {
    const svg = glyphSvg(SpotIcon);
    const paths = Array.from(svg.querySelectorAll("path")).map((p) => p.getAttribute("d"));

    // 1) the dollar's vertical stroke, 2) the S body built from two arc bowls.
    expect(paths).toHaveLength(2);
    expect(paths[0]).toBe("M12 3v18");
    expect(paths[1]).toContain("a3.4 3.4 0 0 0");
    expect(paths[1]).toContain("a3.4 3.4 0 0 1");
  });

  it("the replaced lucide glyph WAS the ring — it still has a circle, SpotIcon does not", () => {
    expect(glyphSvg(CircleDollarSign).querySelector("circle")).not.toBeNull();
    expect(glyphSvg(SpotIcon).querySelector("circle")).toBeNull();
  });
});

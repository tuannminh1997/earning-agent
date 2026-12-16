import type { SVGProps } from "react";

/**
 * Open dollar glyph for the Spot tab: a monoline `$` (vertical stroke + two bowls)
 * and NO enclosing circle — the lucide `CircleDollarSign` ring is exactly what the
 * owner rejected. Same conventions as `FuturesIcon`: 24×24 box, `currentColor`,
 * `fill="none"`, round caps/joins, `strokeWidth` default 2 (the tab passes 2.2).
 *
 * The drawn extents (x 5.4–18.6, y 3–21) match the candlesticks (x 5–19, y 3–21),
 * so the two glyphs read as the same size and weight at `size-5`.
 * `data-glyph="spot"` is the test hook (the sibling of `data-glyph="futures"`).
 */
export function SpotIcon({
  strokeWidth = 2,
  ...props
}: SVGProps<SVGSVGElement> & { strokeWidth?: number }) {
  return (
    <svg
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={strokeWidth}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden
      data-glyph="spot"
      {...props}
    >
      {/* The dollar's vertical stroke — spans y 3–21, the candlesticks' exact height. */}
      <path d="M12 3v18" />
      {/* The S body: two open bowls, terminals at x 18.6 (top) and x 5.4 (bottom). */}
      <path d="M18.6 6.6H11.4a3.4 3.4 0 0 0 0 6.8h1.2a3.4 3.4 0 0 1 0 6.8H5.4" />
    </svg>
  );
}

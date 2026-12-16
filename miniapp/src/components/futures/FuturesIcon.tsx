import type { SVGProps } from "react";

/**
 * Two candlesticks, no chart axes. `data-glyph="futures"` is a test hook so the
 * Spot header can prove it is not drawing this glyph.
 */
export function FuturesIcon({ strokeWidth = 2, ...props }: SVGProps<SVGSVGElement> & { strokeWidth?: number }) {
  return (
    <svg
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={strokeWidth}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden
      data-glyph="futures"
      {...props}
    >
      <path d="M8 3v3.5M8 16.5V21" />
      <rect x="5" y="6.5" width="6" height="10" rx="1.5" />
      <path d="M16 5v4M16 17v2.5" />
      <rect x="13" y="9" width="6" height="8" rx="1.5" />
    </svg>
  );
}

import type { ComponentType } from "react";
import { Settings, TrendingUp } from "lucide-react";
import { FuturesIcon } from "@/components/futures/FuturesIcon";
import { SpotIcon } from "@/components/futures/SpotIcon";

/** The four tabs of the mini app, in bottom-nav order. */
export type TabId = "futures" | "spot" | "predict" | "settings";

/** The only two props the glyphs are drawn with — size and stroke are tokens, not per-call-site. */
export interface TabGlyphProps {
  className?: string;
  strokeWidth?: number;
}

export interface TabGlyph {
  Icon: ComponentType<TabGlyphProps>;
  /** Accessible name of the glyph — the same word the bottom nav prints. */
  label: string;
}

/**
 * The ONE place a tab's glyph is picked: the page header (TabHeader) and the bottom
 * nav both read it, so a tab cannot paint another tab's icon.
 *
 * Spot uses the custom open `$` glyph (`SpotIcon`): a coin/dollar stroke form with NO
 * enclosing circle — the lucide `CircleDollarSign` ring read too heavy and unlike the
 * sibling glyphs. `SpotIcon` is drawn in the same 24×24 box as `FuturesIcon` (two
 * candles, no axes) with the same extents, so both are drawn at size-5 /
 * strokeWidth 2.2 with `currentColor` and the headers stay identical in weight.
 */
export const TAB_GLYPH: Record<TabId, TabGlyph> = {
  futures: { Icon: FuturesIcon, label: "Futures" },
  spot: { Icon: SpotIcon, label: "Spot" },
  predict: { Icon: TrendingUp, label: "Dự đoán" },
  settings: { Icon: Settings, label: "Cài đặt" },
};

import type { ReactNode } from "react";
import { render } from "@testing-library/react";
import { CircleDollarSign } from "lucide-react";
import { afterEach, describe, expect, it, vi } from "vitest";

// The header only needs to know which tab is active: the router surface, the bottom
// nav's links and the dashboard's heavy children are stubbed so every page header
// can be rendered on its own, cheaply.
vi.mock("@tanstack/react-router", () => ({
  useNavigate: () => vi.fn(),
  useRouterState: ({ select }: { select: (state: unknown) => unknown }) =>
    select({ location: { pathname: "/", search: {} } }),
  Link: ({ to, children }: { to: string; children?: ReactNode }) => (
    <a href={to}>{children}</a>
  ),
}));
vi.mock("@/components/futures/AgentSlider", () => ({ AgentSlider: () => null }));
vi.mock("@/components/futures/AgentSelectSheet", () => ({ AgentSelectSheet: () => null }));
vi.mock("@/components/futures/ConfigDrawer", () => ({ ConfigDrawer: () => null }));
vi.mock("@/components/futures/TelegramSheet", () => ({ TelegramSheet: () => null }));

import { BottomNav } from "@/components/futures/BottomNav";
import { FuturesIcon } from "@/components/futures/FuturesIcon";
import { PredictionsPage } from "@/components/futures/PredictionsPage";
import { SettingsPage, resetSettingsCache } from "@/components/futures/SettingsPage";
import { SpotIcon } from "@/components/futures/SpotIcon";
import { TabHeader } from "@/components/futures/TabHeader";
import { TradingDashboard } from "@/components/futures/TradingDashboard";
import { TAB_GLYPH, type TabId } from "@/components/futures/tabIcons";

/** The futures candlestick glyph — the one that used to leak onto the Spot tab. */
const FUTURES_GLYPH = '[data-glyph="futures"]';
/** The custom Spot `$` glyph (open, no enclosing circle — see SpotIcon). */
const SPOT_GLYPH = '[data-glyph="spot"]';

const CASES: { tab: TabId; label: string }[] = [
  { tab: "futures", label: "Futures" },
  { tab: "spot", label: "Spot" },
  { tab: "predict", label: "Dự đoán" },
  { tab: "settings", label: "Cài đặt" },
];

/** The one glyph the page header drew for this tab. */
function headerGlyph(container: HTMLElement, tab: TabId): HTMLElement {
  const glyph = container.querySelector<HTMLElement>(`h1 [data-icon="${tab}"]`);
  if (!glyph) throw new Error(`the header drew no "${tab}" glyph`);
  return glyph;
}

function stubFetch() {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: false, json: async () => ({}) }));
}

afterEach(() => {
  vi.unstubAllGlobals();
  resetSettingsCache();
  vi.clearAllMocks();
});

describe("TabHeader glyph mapping", () => {
  it.each(CASES)("draws the glyph of $tab and names it $label", ({ tab, label }) => {
    const view = render(<TabHeader tab={tab} title="Tiêu đề" description="Mô tả" />);
    const glyph = view.getByTestId(`tab-header-icon-${tab}`);

    expect(glyph).toHaveAttribute("data-icon", tab);
    // The accessible label follows the tab, not a hard-coded "Futures".
    expect(view.getByRole("img", { name: label })).toBe(glyph);
    expect(glyph.querySelector("svg")).not.toBeNull();

    // Only the Futures tab draws the candlesticks; every other tab must not.
    if (tab === "futures") expect(glyph.querySelector(FUTURES_GLYPH)).not.toBeNull();
    else expect(glyph.querySelector(FUTURES_GLYPH)).toBeNull();
  });

  it("keeps the futures size/stroke tokens on every tab", () => {
    for (const { tab } of CASES) {
      const view = render(<TabHeader tab={tab} title="Tiêu đề" description="Mô tả" />);
      const svg = view.getByTestId(`tab-header-icon-${tab}`).querySelector("svg");
      expect(svg).toHaveClass("size-5");
      expect(svg).toHaveAttribute("stroke-width", "2.2");
      view.unmount();
    }
  });

  it("maps each tab to its own glyph — Spot draws the custom open SpotIcon", () => {
    expect(TAB_GLYPH.futures.Icon).toBe(FuturesIcon);
    expect(TAB_GLYPH.spot.Icon).toBe(SpotIcon);
    expect(TAB_GLYPH.spot.Icon).not.toBe(TAB_GLYPH.futures.Icon);
    // The owner's complaint: the old glyph was a circled dollar. It must be gone.
    expect(TAB_GLYPH.spot.Icon).not.toBe(CircleDollarSign);
  });
});

describe("page headers follow the active market", () => {
  it("Spot route (/spot) draws the Spot glyph and NOT the futures one", () => {
    stubFetch();
    const view = render(<TradingDashboard market="spot" initialAgents={[]} />);

    const glyph = headerGlyph(view.container, "spot");
    expect(glyph).toBe(view.getByTestId("tab-header-icon-spot"));
    expect(glyph).toHaveAccessibleName("Spot");
    expect(glyph.querySelector(SPOT_GLYPH)).not.toBeNull();

    // The regression: the Spot header used to greet the user with candlesticks.
    // (The bottom nav still draws its own futures item — that is not the header.)
    expect(glyph.querySelector(FUTURES_GLYPH)).toBeNull();
    expect(view.queryByTestId("tab-header-icon-futures")).toBeNull();
  });

  it("Futures route (/) keeps the futures candlesticks", () => {
    stubFetch();
    const view = render(<TradingDashboard market="futures" initialAgents={[]} />);

    const glyph = view.getByTestId("tab-header-icon-futures");
    expect(glyph).toHaveAttribute("data-icon", "futures");
    expect(glyph).toHaveAccessibleName("Futures");
    expect(glyph.querySelector(FUTURES_GLYPH)).not.toBeNull();
    expect(glyph.querySelector(SPOT_GLYPH)).toBeNull();
  });

  it("Dự đoán route (/du-doan) and Cài đặt route (/cai-dat) keep their own glyphs", () => {
    stubFetch();

    const predictions = render(<PredictionsPage />);
    const predictGlyph = headerGlyph(predictions.container, "predict");
    expect(predictGlyph).toHaveAccessibleName("Dự đoán");
    expect(predictGlyph.querySelector(FUTURES_GLYPH)).toBeNull();
    expect(predictGlyph.querySelector(SPOT_GLYPH)).toBeNull();
    predictions.unmount();

    const settings = render(<SettingsPage />);
    const settingsGlyph = headerGlyph(settings.container, "settings");
    expect(settingsGlyph).toHaveAccessibleName("Cài đặt");
    expect(settingsGlyph.querySelector(FUTURES_GLYPH)).toBeNull();
    expect(settingsGlyph.querySelector(SPOT_GLYPH)).toBeNull();
  });
});

describe("bottom nav glyph mapping", () => {
  it("shares the header mapping: Spot is the coin glyph, candlesticks stay on Futures", () => {
    const view = render(<BottomNav />);

    const spotLink = view.getByRole("link", { name: "Spot" });
    expect(spotLink.querySelector(SPOT_GLYPH)).not.toBeNull();

    const candlesticks = view.container.querySelectorAll(FUTURES_GLYPH);
    expect(candlesticks).toHaveLength(1);
    expect(view.getByRole("link", { name: "Futures" })).toContainElement(
      candlesticks[0] as HTMLElement,
    );
  });
});

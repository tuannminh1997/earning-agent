import { Link, useRouterState } from "@tanstack/react-router";
import { TAB_GLYPH, type TabId } from "@/components/futures/tabIcons";
import { cn } from "@/lib/utils";

/** Glyphs come from TAB_GLYPH, the same mapping the page header uses. */
const TABS = [
  { id: "futures", to: "/" },
  { id: "spot", to: "/spot" },
  { id: "predict", to: "/du-doan" },
  { id: "settings", to: "/cai-dat" },
] as const satisfies readonly { id: TabId; to: string }[];

/**
 * Footer tab bar.
 *
 * No bubble/highlight box: the selected tab is conveyed by its COLOUR (primary vs muted) plus a
 * thicker icon stroke, and switching tabs plays a short press-pop on the icon and label.
 *
 * The page content never animates — its scroll position and layout stay untouched.
 */
export function BottomNav() {
  const pathname = useRouterState({ select: (state) => state.location.pathname });
  const performanceMarket = useRouterState({
    select: (state) => (state.location.search as { market?: string }).market,
  });

  const activeIndex = TABS.findIndex(({ id }) => {
    if (id === "futures") {
      return pathname === "/" || (pathname === "/hieu-suat" && performanceMarket !== "spot");
    }
    if (id === "spot") {
      return pathname === "/spot" || (pathname === "/hieu-suat" && performanceMarket === "spot");
    }
    if (id === "settings") return pathname === "/cai-dat";
    return pathname === "/du-doan";
  });

  return (
    <nav
      aria-label="Điều hướng chính"
      className="relative shrink-0 bg-background pb-safe"
    >
      <ul className="relative mx-auto grid max-w-md grid-cols-4 px-2">
        {TABS.map(({ id, to }, index) => {
          const { Icon, label } = TAB_GLYPH[id];
          const on = index === activeIndex;
          return (
            <li key={id} className="contents">
              <Link
                to={to}
                preload="render"
                aria-current={on ? "page" : undefined}
                className={cn(
                  "relative z-10 flex w-full flex-col items-center gap-1 rounded-2xl pb-1.5 pt-2.5 text-[11px] font-semibold transition-colors duration-200",
                  on ? "text-primary-ink" : "text-subtle-foreground hover:text-foreground",
                )}
              >
                <Icon
                  key={`icon-${id}-${on}`}
                  className={cn("size-5 transition-transform duration-300", on && "nav-icon-pop")}
                  strokeWidth={on ? 2.4 : 1.8}
                />
                <span
                  key={`${id}-${on}`}
                  className={cn(
                    "transition-opacity duration-200",
                    on ? "nav-label-pop opacity-100" : "opacity-60",
                  )}
                >
                  {label}
                </span>
              </Link>
            </li>
          );
        })}
      </ul>
    </nav>
  );
}

import type { ReactNode } from "react";
import { TAB_GLYPH, type TabId } from "@/components/futures/tabIcons";

interface TabHeaderProps {
  /** Active tab — its glyph and accessibility label come from TAB_GLYPH. */
  tab: TabId;
  title: ReactNode;
  description: ReactNode;
  trailing?: ReactNode;
}

/**
 * Shared tab header: logo and title stay together; the description always sits below.
 * The logo is NOT a prop: it is read from TAB_GLYPH[tab], so the Spot tab can never
 * paint the futures candlesticks and the label always names the active tab.
 */
export function TabHeader({ tab, title, description, trailing }: TabHeaderProps) {
  const { Icon, label } = TAB_GLYPH[tab];
  return (
    <>
      <div className="flex items-center justify-between gap-3">
        <h1 className="flex shrink-0 items-center gap-2 whitespace-nowrap text-[1.25rem] font-extrabold leading-none tracking-tight min-[380px]:gap-2.5 min-[380px]:text-[1.7rem]">
          <span
            role="img"
            aria-label={label}
            data-icon={tab}
            data-testid={`tab-header-icon-${tab}`}
            className="grid size-9 place-items-center rounded-xl bg-gradient-brand text-primary-foreground shadow-glow"
          >
            <Icon className="size-5" strokeWidth={2.2} />
          </span>
          <span>{title}</span>
        </h1>
        {trailing}
      </div>
      <p className="mt-2 text-xs text-muted-foreground min-[380px]:text-sm">{description}</p>
    </>
  );
}

import type { ReactNode, RefObject } from "react";
import { BottomNav } from "@/components/futures/BottomNav";
import { cn } from "@/lib/utils";

interface AppShellProps {
  header: ReactNode;
  children: ReactNode;
  footer?: ReactNode;
  contentClassName?: string;
  contentRef?: RefObject<HTMLDivElement | null>;
}

/** Phone-sized Telegram frame: only the body scrolls; header, composer and tabs stay put. */
export function AppShell({ header, children, footer, contentClassName, contentRef }: AppShellProps) {
  return (
    <main className="flex h-dvh w-full flex-col overflow-hidden">
      <header className="pt-safe mx-auto w-full max-w-md shrink-0 px-3 pb-4 min-[380px]:px-4">{header}</header>
      <div
        ref={contentRef}
        className={cn(
          "no-scrollbar min-h-0 flex-1 overflow-y-auto overscroll-y-contain px-3 pb-6 min-[380px]:px-4",
          contentClassName,
        )}
      >
        <div className="mx-auto w-full max-w-md">{children}</div>
      </div>
      {footer && <div className="mx-auto w-full max-w-md">{footer}</div>}
      <BottomNav />
    </main>
  );
}

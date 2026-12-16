import { X } from "lucide-react";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { cn } from "@/lib/utils";
import { Button } from "@/components/ui/button";

interface TelegramSheetProps {
  title: string;
  description?: string;
  /** Server-side message shown in the header, right under the description. */
  notice?: ReactNode;
  ariaLabel: string;
  onClose: () => void;
  footer: ReactNode;

  children: ReactNode;
  tall?: boolean;
}

let openSheetCount = 0;

/**
 * Bottom sheet shared by every Telegram form popup.
 * Anchor to the visible viewport; scroll the form instead of pushing its header offscreen.
 */
export function TelegramSheet({
  title,
  description,
  notice,
  ariaLabel,
  onClose,
  footer,

  children,
  tall = false,
}: TelegramSheetProps) {
  const overlayRef = useRef<HTMLDivElement>(null);
  const sheetRef = useRef<HTMLElement>(null);
  const scrollRef = useRef<HTMLDivElement>(null);
  // Lock the sheet height once at open so the keyboard never shrinks/stretches it.
  const [lockedMaxHeight] = useState(() =>
    typeof window === "undefined" ? 0 : Math.round(window.innerHeight * (tall ? 0.88 : 0.85)),
  );

  useEffect(() => {
    openSheetCount += 1;
    document.body.classList.add("drawer-open");
    return () => {
      openSheetCount = Math.max(0, openSheetCount - 1);
      if (openSheetCount === 0) document.body.classList.remove("drawer-open");
    };
  }, []);

  // Update geometry directly, without React renders during keyboard animation.
  useEffect(() => {
    const vv = window.visualViewport;
    let raf = 0;
    let timer = 0;
    const revealField = () => {
      const scroller = scrollRef.current;
      const active = document.activeElement;
      if (!scroller || !(active instanceof HTMLElement) || !scroller.contains(active)) return;
      const box = scroller.getBoundingClientRect();
      const field = active.getBoundingClientRect();
      if (field.top < box.top + 8) scroller.scrollTop -= box.top + 8 - field.top;
      else if (field.bottom > box.bottom - 8) scroller.scrollTop += field.bottom - box.bottom + 8;
    };
    const check = () => {
      cancelAnimationFrame(raf);
      raf = requestAnimationFrame(() => {
        const height = vv?.height ?? window.innerHeight;
        const overlay = overlayRef.current;
        const sheet = sheetRef.current;
        if (!overlay || !sheet) return;
        overlay.style.top = `${vv?.offsetTop ?? 0}px`;
        overlay.style.height = `${height}px`;
        sheet.style.maxHeight = `${Math.min(lockedMaxHeight || height, Math.max(0, height - 16))}px`;
        window.clearTimeout(timer);
        timer = window.setTimeout(revealField, 200);
      });
    };
    check();
    vv?.addEventListener("resize", check);
    vv?.addEventListener("scroll", check);
    window.addEventListener("resize", check);
    const overlay = overlayRef.current;
    overlay?.addEventListener("focusin", check);
    return () => {
      cancelAnimationFrame(raf);
      window.clearTimeout(timer);
      vv?.removeEventListener("resize", check);
      vv?.removeEventListener("scroll", check);
      window.removeEventListener("resize", check);
      overlay?.removeEventListener("focusin", check);
    };
  }, [lockedMaxHeight]);

  return (
    <div ref={overlayRef} className="fixed inset-x-0 top-0 z-50 flex h-dvh flex-col justify-end overflow-hidden">
      <div
        className="absolute inset-0 bg-overlay backdrop-scrim"
        onPointerDown={(event) => {
          event.preventDefault();
          onClose();
        }}
        aria-hidden
      />
      <section
        ref={sheetRef}
        className={cn(
          "telegram-sheet relative mx-auto flex w-full flex-col rounded-t-2xl border border-border-strong bg-popover bg-gradient-card",
          tall ? "max-h-[88dvh]" : "max-h-[85dvh]",
        )}
        style={lockedMaxHeight ? { maxHeight: lockedMaxHeight } : undefined}
        role="dialog"
        aria-modal="true"
        aria-label={ariaLabel}
      >
        <div className="mx-auto mt-3 h-1 w-10 shrink-0 rounded-full bg-muted" />
        <header className="shrink-0 px-4 pb-3 pt-3">
          <div className="flex items-center justify-between gap-3">
            <h2 className="text-lg font-bold">{title}</h2>
             <Button
               variant="surface"
               size="icon"
              type="button"
              onClick={onClose}
              className="grid size-9 shrink-0 place-items-center rounded-lg bg-surface-2 text-muted-foreground hover:text-foreground"
              aria-label="Đóng"
            >
              <X className="size-5" />
             </Button>
          </div>
          {description && (
            <p className="mt-0.5 text-sm text-muted-foreground">{description}</p>
          )}
          {notice && (
            <p
              id="save-error"
              role="alert"
              className="mt-2 rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs font-semibold leading-relaxed text-destructive"
            >
              {notice}
            </p>
          )}
        </header>
        <div
          ref={scrollRef}
          className="telegram-drawer-scroll min-h-0 flex-1 overflow-y-auto px-4 pb-4"
          style={{ overscrollBehavior: "contain" }}
        >
          {children}
        </div>
        <footer
          className="grid shrink-0 grid-cols-2 gap-2 px-4 pb-8 pt-4"
        >
          {footer}
        </footer>
      </section>
    </div>
  );
}

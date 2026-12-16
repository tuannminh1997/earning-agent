import { useEffect, useState } from "react";
import { ChevronRight, Eye, EyeOff, RefreshCw } from "lucide-react";
import { cn } from "@/lib/utils";
import { formatUsdt } from "@/lib/futures";
import { Mask } from "@/components/futures/Mask";

interface Props {
  /** null = the wallet could not be read (no API key / the read failed). */
  balance: number | null;
  pnlToday: number;
  onOpenDetails: () => void;
}

export function PortfolioCard({ balance, pnlToday, onOpenDetails }: Props) {
  // Each number has its own eye; both start hidden on first paint.
  const [hideBalance, setHideBalance] = useState(true);
  const [hidePnl, setHidePnl] = useState(true);
  const [updatedAt, setUpdatedAt] = useState<string | null>(null);

  useEffect(() => {
    // Vietnam time regardless of the device timezone.
    const stamp = () =>
      setUpdatedAt(
        new Intl.DateTimeFormat("en-GB", {
          timeZone: "Asia/Ho_Chi_Minh",
          hour: "2-digit",
          minute: "2-digit",
          hour12: false,
        }).format(new Date()),
      );
    stamp();
    const id = setInterval(stamp, 60_000);
    return () => clearInterval(id);
  }, []);

  // While masked the value must stay white — a green/red mask would leak the result.
  const pnlTone = hidePnl
    ? "text-foreground"
    : pnlToday > 0
      ? "text-long"
      : pnlToday < 0
        ? "text-short"
        : "text-foreground";
  const pnlSign = pnlToday > 0 ? "+" : "";

  return (
    <section className="relative overflow-hidden rounded-2xl border border-border-strong bg-card bg-gradient-hero bg-gradient-card shadow-card">
      <div className="grid grid-cols-[1fr_1px_1fr] items-stretch gap-2 p-3 min-[380px]:gap-4 min-[380px]:p-4 min-[380px]:pb-3">
        <div className="min-w-0">
          <div className="flex items-center gap-1.5">
            <span className="eyebrow max-[359px]:text-[9px] max-[359px]:tracking-normal">Số dư khả dụng</span>
            <button
              type="button"
              onClick={() => setHideBalance((v) => !v)}
              aria-pressed={hideBalance}
              aria-label={hideBalance ? "Hiện số dư" : "Ẩn số dư"}
              className="-m-1 p-1 text-subtle-foreground transition-colors hover:text-foreground"
            >
              {hideBalance ? <EyeOff className="size-3.5" /> : <Eye className="size-3.5" />}
            </button>
          </div>
          <p className={cn("mt-1.5 flex items-baseline gap-1", hideBalance && "text-foreground")}>
            <span className="num text-[1.6rem] font-semibold leading-none">
              {hideBalance ? <Mask /> : balance === null ? "—" : formatUsdt(balance)}
            </span>
            {!hideBalance && balance !== null && (
              <span className="text-xs font-semibold text-muted-foreground">USDT</span>
            )}
          </p>
        </div>

        <div className="bg-border" aria-hidden />

        <div className="min-w-0">
          <div className="flex items-center gap-1.5">
            <span className="eyebrow max-[359px]:text-[9px] max-[359px]:tracking-normal">PNL hôm nay</span>
            <button
              type="button"
              onClick={() => setHidePnl((v) => !v)}
              aria-pressed={hidePnl}
              aria-label={hidePnl ? "Hiện PNL" : "Ẩn PNL"}
              className="-m-1 p-1 text-subtle-foreground transition-colors hover:text-foreground"
            >
              {hidePnl ? <EyeOff className="size-3.5" /> : <Eye className="size-3.5" />}
            </button>
          </div>
          <p className={cn("mt-1.5 flex items-baseline gap-1", pnlTone)}>
            <span className="num text-[1.6rem] font-semibold leading-none">
              {hidePnl ? <Mask /> : `${pnlSign}${formatUsdt(pnlToday)}`}
            </span>
            {!hidePnl && <span className="text-xs font-semibold text-muted-foreground">USDT</span>}
          </p>
        </div>
      </div>

      <button
        type="button"
        onClick={onOpenDetails}
        className="flex w-full items-center justify-between gap-2 border-t border-border px-3 py-2.5 text-left transition-colors hover:bg-accent/40 min-[380px]:px-4"
      >
        <span className="flex items-center gap-1.5 whitespace-nowrap text-[10px] text-muted-foreground min-[380px]:text-xs">
          <RefreshCw className="size-3" />
          Tự động cập nhật mỗi 3 giây
          {updatedAt && <span className="num text-subtle-foreground">· {updatedAt}</span>}
        </span>
        <span className="flex items-center gap-0.5 whitespace-nowrap text-[10px] font-semibold text-primary-ink min-[380px]:text-xs">
          Chi tiết
          <ChevronRight className="size-4" />
        </span>
      </button>
    </section>
  );
}

import { createFileRoute } from "@tanstack/react-router";
import { PerformancePage } from "@/components/futures/PerformancePage";

export const Route = createFileRoute("/hieu-suat")({
  validateSearch: (search: Record<string, unknown>) => ({
    market: search["market"] === "spot" ? ("spot" as const) : ("futures" as const),
  }),
  head: () => ({
    meta: [
      { title: "Hiệu suất giao dịch — Teopard" },
      { name: "description", content: "PNL, biểu đồ lợi nhuận, số lệnh và tỷ lệ thắng của trading agent." },
      { property: "og:title", content: "Hiệu suất giao dịch — Teopard" },
      { property: "og:description", content: "PNL, biểu đồ lợi nhuận, số lệnh và tỷ lệ thắng của trading agent." },
      { property: "og:type", content: "website" },
      { name: "twitter:card", content: "summary" },
    ],
  }),
  component: PerformanceRoute,
});

function PerformanceRoute() {
  const { market } = Route.useSearch();
  return <PerformancePage market={market} />;
}

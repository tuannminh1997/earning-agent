import { createFileRoute } from "@tanstack/react-router";
import { TradingDashboard } from "@/components/futures/TradingDashboard";

export const Route = createFileRoute("/")({
  head: () => ({
    meta: [
      { title: "Futures Agent — Teopard" },
      {
        name: "description",
        content: "Theo dõi số dư, PNL và các agent giao dịch Futures tự động của bạn.",
      },
      { property: "og:title", content: "Futures Agent — Teopard" },
      {
        property: "og:description",
        content: "Theo dõi số dư, PNL và các agent giao dịch Futures tự động của bạn.",
      },
      { property: "og:type", content: "website" },
      { name: "twitter:card", content: "summary_large_image" },
    ],
  }),
  component: FuturesPage,
});

/**
 * Futures tab. The 5 independent agents come from /api/market — no sample rows,
 * so state, config and plans are always the bot's own data.
 */
function FuturesPage() {
  return <TradingDashboard market="futures" initialAgents={[]} />;
}

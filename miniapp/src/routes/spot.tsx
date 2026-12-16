import { createFileRoute } from "@tanstack/react-router";
import { TradingDashboard } from "@/components/futures/TradingDashboard";

export const Route = createFileRoute("/spot")({
  head: () => ({
    meta: [
      { title: "Spot Agent — Teopard" },
      {
        name: "description",
        content: "Theo dõi số dư, PNL và các agent giao dịch Spot tự động của bạn.",
      },
      { property: "og:title", content: "Spot Agent — Teopard" },
      {
        property: "og:description",
        content: "Theo dõi số dư, PNL và các agent giao dịch Spot tự động của bạn.",
      },
      { property: "og:type", content: "website" },
      { name: "twitter:card", content: "summary_large_image" },
    ],
  }),
  component: SpotPage,
});

/**
 * Spot tab. Same deal as Futures: the 5 agents are read from /api/market,
 * each with its own config and its own coin.
 */
function SpotPage() {
  return <TradingDashboard market="spot" initialAgents={[]} />;
}

import { createFileRoute } from "@tanstack/react-router";
import { PredictionsPage } from "@/components/futures/PredictionsPage";

export const Route = createFileRoute("/du-doan")({
  head: () => ({
    meta: [
      { title: "Dự đoán — Teopard" },
      {
        name: "description",
        content: "Trò chuyện với trợ lý Dự đoán để phân tích coin theo chu kỳ ngắn hạn hoặc dài hạn.",
      },
      { property: "og:title", content: "Dự đoán — Teopard" },
      {
        property: "og:description",
        content: "Trò chuyện với trợ lý Dự đoán để phân tích coin theo chu kỳ ngắn hạn hoặc dài hạn.",
      },
      { property: "og:type", content: "website" },
      { name: "twitter:card", content: "summary" },
    ],
  }),
  component: PredictionsPage,
});

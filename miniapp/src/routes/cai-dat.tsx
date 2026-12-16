import { createFileRoute } from "@tanstack/react-router";
import { SettingsPage } from "@/components/futures/SettingsPage";

export const Route = createFileRoute("/cai-dat")({
  head: () => ({
    meta: [
      { title: "Cài đặt — Teopard" },
      {
        name: "description",
        content: "Quản lý kết nối API, quyền giao dịch, thông báo và khu vực quản trị Teopard.",
      },
      { property: "og:title", content: "Cài đặt — Teopard" },
      {
        property: "og:description",
        content: "Quản lý kết nối API, quyền giao dịch, thông báo và khu vực quản trị Teopard.",
      },
      { property: "og:type", content: "website" },
      { name: "twitter:card", content: "summary" },
    ],
  }),
  component: SettingsPage,
});

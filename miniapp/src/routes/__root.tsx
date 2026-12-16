import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  Outlet,
  Link,
  createRootRouteWithContext,
  useRouter,
  HeadContent,
  Scripts,
  type ErrorComponentProps,
} from "@tanstack/react-router";
import { useEffect, type ReactNode } from "react";

import appCss from "../styles.css?url";
import { setupTelegramWebApp } from "@/lib/telegram";
import { applyTheme, readStoredTheme } from "@/lib/theme";
import { Toaster } from "@/components/ui/sonner";
import { prefetchSettings } from "@/components/futures/SettingsPage";

const avatarUrls = Object.values(
  import.meta.glob("../assets/*.jpg", { eager: true, query: "?url", import: "default" }),
) as string[];

function NotFoundComponent() {
  return (
    <div className="flex min-h-screen items-center justify-center bg-background px-4">
      <div className="max-w-md text-center">
        <h1 className="text-7xl font-bold text-foreground">404</h1>
        <h2 className="mt-4 text-xl font-semibold text-foreground">Page not found</h2>
        <p className="mt-2 text-sm text-muted-foreground">
          The page you're looking for doesn't exist or has been moved.
        </p>
        <div className="mt-6">
          <Link
            to="/"
            className="inline-flex items-center justify-center rounded-md bg-primary px-4 py-2 text-sm font-medium text-primary-foreground transition-colors hover:bg-primary/90"
          >
            Go home
          </Link>
        </div>
      </div>
    </div>
  );
}

function ErrorComponent({ error, reset }: ErrorComponentProps) {
  console.error(error);
  const router = useRouter();

  return (
    <div className="flex min-h-screen items-center justify-center bg-background px-4">
      <div className="max-w-md text-center">
        <h1 className="text-xl font-semibold tracking-tight text-foreground">
          This page didn't load
        </h1>
        <p className="mt-2 text-sm text-muted-foreground">
          Something went wrong on our end. You can try refreshing or head back home.
        </p>
        <div className="mt-6 flex flex-wrap justify-center gap-2">
          <button
            onClick={() => {
              router.invalidate();
              reset();
            }}
            className="inline-flex items-center justify-center rounded-md bg-primary px-4 py-2 text-sm font-medium text-primary-foreground transition-colors hover:bg-primary/90"
          >
            Try again
          </button>
          <a
            href="/"
            className="inline-flex items-center justify-center rounded-md border border-input bg-background px-4 py-2 text-sm font-medium text-foreground transition-colors hover:bg-accent"
          >
            Go home
          </a>
        </div>
      </div>
    </div>
  );
}

export const Route = createRootRouteWithContext<{ queryClient: QueryClient }>()({
  head: () => ({
    // Each content route, / included, sets its own head(). Never add a shared preview image here.
    meta: [
      { charSet: "utf-8" },
      {
        name: "viewport",
        content:
          "width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover",
      },
      // Dark is the default, so the chrome colour starts at the dark page background and the
      // anti-flash script swaps it to the aqua wash when a light user is stored (see RootShell).
      { name: "theme-color", content: "#050e10" },
      { title: "Teopard — Futures Agent" },
      { name: "description", content: "Agent giao dịch Futures tự động trong Telegram." },
      { property: "og:title", content: "Teopard — Futures Agent" },
      { property: "og:description", content: "Agent giao dịch Futures tự động trong Telegram." },
      { property: "og:type", content: "website" },
      { name: "twitter:card", content: "summary_large_image" },
      { name: "twitter:site", content: "@Lovable" },
    ],
    links: [
      ...avatarUrls.map((href) => ({ rel: "preload", as: "image", href })),
      {
        rel: "stylesheet",
        href: appCss,
      },
      { rel: "icon", href: "/favicon.ico", type: "image/x-icon" },
      { rel: "preconnect", href: "https://fonts.googleapis.com" },
      { rel: "preconnect", href: "https://fonts.gstatic.com", crossOrigin: "anonymous" },
      {
        rel: "stylesheet",
        href: "https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;500;600;700&family=Manrope:wght@400;500;600;700;800&display=swap",
      },
    ],
  }),
  shellComponent: RootShell,
  component: RootComponent,
  notFoundComponent: NotFoundComponent,
  errorComponent: ErrorComponent,
});

function RootShell({ children }: { children: ReactNode }) {
  // Dark is the DEFAULT, so the class must be present before the first paint; only a user who
  // explicitly stored "light" gets it removed. React runs after paint, so doing this in an
  // effect would flash the dark default for a frame every time a light-mode user opens the app.
  const themeScript = `(function(){var d=document.documentElement;var light=false;try{light=localStorage.getItem("teopard-theme")==="light"}catch(e){}
if(light){d.classList.remove("dark")}else{d.classList.add("dark")}
var m=document.querySelector('meta[name="theme-color"]');if(m){m.setAttribute("content",light?"#b8ebed":"#050e10")}
try{var tg=window.Telegram&&window.Telegram.WebApp;if(tg&&tg.setHeaderColor){tg.setHeaderColor(light?"#b8ebed":"#050e10")}}catch(e){}})();`;
  return (
    <html lang="vi" className="dark" suppressHydrationWarning>
      <head>
        <script src="https://telegram.org/js/telegram-web-app.js" />
        <script dangerouslySetInnerHTML={{ __html: themeScript }} />
        <HeadContent />
      </head>
      <body>
        {children}
        <Scripts />
      </body>
    </html>
  );
}

function RootComponent() {
  const { queryClient } = Route.useRouteContext();
  const router = useRouter();

  useEffect(() => {
    // Preload all tab routes on mount so switching tabs doesn't wait for chunk download
    const routes = ["/", "/spot", "/du-doan", "/cai-dat", "/hieu-suat"] as const;
    routes.forEach((to) => {
      try { router.preloadRoute({ to }); } catch { /* preload is best-effort */ }
    });
    // Load API key / admin status early so the Settings tab opens already filled in.
    void prefetchSettings();
  }, [router]);

  useEffect(() => {
    // Re-assert after hydration in case the inline script was blocked.
    applyTheme(readStoredTheme());
    const cleanupTelegram = setupTelegramWebApp();
    const preventGestureZoom = (event: Event) => event.preventDefault();
    document.addEventListener("gesturestart", preventGestureZoom, { passive: false });
    document.addEventListener("gesturechange", preventGestureZoom, { passive: false });
    document.addEventListener("gestureend", preventGestureZoom, { passive: false });

    return () => {
      cleanupTelegram();
      document.removeEventListener("gesturestart", preventGestureZoom);
      document.removeEventListener("gesturechange", preventGestureZoom);
      document.removeEventListener("gestureend", preventGestureZoom);
    };
  }, []);

  return (
    <QueryClientProvider client={queryClient}>
      {/* Required: nested routes render here. Removing <Outlet /> breaks all child routes. */}
      <Outlet />
      <Toaster position="top-center" theme="dark" />
    </QueryClientProvider>
  );
}

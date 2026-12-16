import { useCallback, useEffect, useState } from "react";
import {
  BellOff,
  ChevronRight,
  KeyRound,
  Link2,
  Loader2,
  LockKeyhole,
  Plus,
  Server,
  ShieldAlert,
  ShieldCheck,
  Unlink,
  UserRoundCog,
} from "lucide-react";
import { toast } from "sonner";
import { AppShell } from "@/components/futures/AppShell";
import {
  AgentActivationSheet,
  UserManagerSheet,
} from "@/components/futures/AdminSheets";
import { TabHeader } from "@/components/futures/TabHeader";
import { TelegramSheet } from "@/components/futures/TelegramSheet";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import { serverErrorMessage } from "@/lib/serverMessage";
import { applyTheme, readStoredTheme, saveTheme } from "@/lib/theme";
import { cn } from "@/lib/utils";

function initDataHeader(): Record<string, string> {
  const tg = (window as any)?.Telegram?.WebApp;
  return { "X-Telegram-Init-Data": tg?.initData || "" };
}

type ApiStatus = "ok" | "missing" | "broken" | "invalid";

interface SettingsData {
  api_status?: string;
  permissions?: { futures?: boolean; spot?: boolean };
  permission_errors?: { futures?: string; spot?: string };
  is_admin?: boolean;
  authorized?: boolean;
  user_id?: number | string;
  username?: string;
  bot_ip?: string;
  plan_notifications_enabled?: boolean;
  agent_count?: number;
}

// Last known settings, shared across tab switches so Settings renders instantly.
let settingsCache: SettingsData | null = null;
let settingsRequest: Promise<SettingsData | null> | null = null;

export function getCachedSettings(): SettingsData | null {
  return settingsCache;
}

export function resetSettingsCache() {
  settingsCache = null;
  settingsRequest = null;
}

/** Fetches /api/settings once at a time and remembers the result. */
export function prefetchSettings(): Promise<SettingsData | null> {
  if (settingsRequest) return settingsRequest;
  settingsRequest = (async () => {
    try {
      const res = await fetch("/api/settings", { headers: initDataHeader() });
      if (!res.ok) return settingsCache;
      const json: SettingsData = await res.json();
      settingsCache = json;
      return json;
    } catch {
      return settingsCache;
    } finally {
      settingsRequest = null;
    }
  })();
  return settingsRequest;
}

export function SettingsPage() {
  // Admin section stays hidden until the backend explicitly reports is_admin.
  const cached = settingsCache;
  const [data, setData] = useState<SettingsData>(cached ?? { is_admin: false });
  const [keyModalOpen, setKeyModalOpen] = useState(false);
  const [keyModalMode, setKeyModalMode] = useState<"add" | "remove">("remove");
  const [notifications, setNotifications] = useState(cached?.plan_notifications_enabled === true);
  const [notifLoading, setNotifLoading] = useState(false);
  const [confirmMuteOpen, setConfirmMuteOpen] = useState(false);
  const [darkMode, setDarkMode] = useState(() => readStoredTheme() === "dark");
  const [adminSheet, setAdminSheet] = useState<"users" | "agents" | null>(null);
  const [agentCount, setAgentCount] = useState(
    Number.isInteger(cached?.agent_count) ? (cached!.agent_count as number) : 5,
  );

  const fetchSettings = useCallback(async () => {
    {
      const json = await prefetchSettings();
      if (json) {
        setData(json);
        setNotifications(json.plan_notifications_enabled === true);
        if (Number.isInteger(json.agent_count)) setAgentCount(json.agent_count as number);
      }
    }
  }, []);

  useEffect(() => {
    fetchSettings();
  }, [fetchSettings]);

  const keyStatus: ApiStatus =
    data.api_status === "ok" ||
    data.api_status === "broken" ||
    data.api_status === "missing"
      ? data.api_status
      : "invalid";
  const hasValidKey = keyStatus === "ok";
  const isBrokenKey = keyStatus === "broken";
  const keyBadgeText = hasValidKey
    ? "Đã kết nối"
    : isBrokenKey
      ? "Cần nhập lại"
      : keyStatus === "missing"
        ? "Chưa kết nối"
        : "Cần kiểm tra";
  const keySubtitle = hasValidKey
    ? "Đã liên kết với tài khoản giao dịch"
    : isBrokenKey
      ? "Không đọc được API key đã lưu — vui lòng nhập lại"
      : keyStatus === "missing"
        ? "Chưa thêm API key"
        : "API key không hợp lệ hoặc cần kiểm tra lại";
  const perms = data.permissions || { futures: false, spot: false };
  const permErrors = data.permission_errors || {};
  const isAdmin = data.is_admin === true;

  const handleOpenKeyModal = (mode: "add" | "remove") => {
    setKeyModalMode(mode);
    setKeyModalOpen(true);
  };

  const saveNotifications = async (checked: boolean) => {
    setNotifLoading(true);
    const prev = notifications;
    setNotifications(checked);
    let rejected = false;

    try {
      const res = await fetch("/api/notification-settings", {
        method: "POST",
        headers: { "Content-Type": "application/json", ...initDataHeader() },
        body: JSON.stringify({ plan_notifications_enabled: checked }),
      });
      const contentType = res.headers?.get("content-type") ?? "";
      if (contentType.includes("application/json")) {
        const payload = (await res.json()) as { error?: unknown };
        rejected = !res.ok || Boolean(payload?.error);
      } else if (typeof res.status === "number" && res.status >= 500) {
        rejected = true;
      }
      // A non-500 non-JSON response means the static preview has no settings API; keep local state.
    } catch {
      if (data.user_id !== undefined) {
        rejected = true;
      }
    }

    if (rejected) {
      setNotifications(prev);
      toast.error("Không lưu được cài đặt thông báo");
    } else {
      toast.success(checked ? "Đã bật thông báo" : "Đã tắt thông báo");
    }
    setNotifLoading(false);
  };

  // Turning notifications OFF silently drops plan/PNL alerts, so ask first — same confirmation
  // sheet the admin uses before deleting a user. Turning them back ON needs no confirmation.
  const handleToggleNotifications = (checked: boolean) => {
    if (!checked) {
      setConfirmMuteOpen(true);
      return;
    }
    saveNotifications(true);
  };

  // Local-only preference: no server round-trip, and no confirmation (fully reversible).
  const handleToggleDarkMode = (checked: boolean) => {
    setDarkMode(checked);
    applyTheme(checked ? "dark" : "light");
    saveTheme(checked ? "dark" : "light");
  };

  return (
    <AppShell
      header={
        <TabHeader
          tab="settings"
          title={<span className="text-gradient-brand">Cài đặt</span>}
          description="Cấu hình các chức năng cần thiết để sử dụng agent."
        />
      }
    >

      <div className="space-y-3">
        {/* Not on the admin list yet → say clearly what to do instead of letting the user
            fumble around when pressing "Add API key" and getting a 401. */}
        {data.authorized === false && (
          <div className="flex gap-3 rounded-2xl border border-warning/25 bg-warning/[0.06] p-4 text-warning">
            <ShieldAlert className="mt-0.5 size-5 shrink-0" />
            <div className="text-[13px] leading-relaxed">
              <p className="font-semibold">Tài khoản chưa được kích hoạt.</p>
              <p className="mt-1 text-muted-foreground">
                Bạn chưa nằm trong danh sách user của Admin. Hãy gửi User ID của bạn
                cho Admin để được thêm vào — sau đó mới thêm API key và bật giao dịch được.
              </p>
            </div>
          </div>
        )}

        <SettingsSection icon={KeyRound} title="Kết nối API">
          <div className="flex items-center justify-between gap-3">
            <div>
              <p className="text-sm font-semibold">API key của bạn</p>
              <p className={cn("mt-0.5 text-xs", isBrokenKey ? "text-warning" : "text-muted-foreground")}>
                {keySubtitle}
              </p>
            </div>
            <StatusPill tone={hasValidKey ? "ok" : isBrokenKey ? "warn" : "off"}>
              {keyBadgeText}
            </StatusPill>
          </div>
          {hasValidKey ? (
            <Button
              type="button"
              variant="surface"
              size="xl"
              className="mt-4 w-full border-short/25 bg-short/10 text-short hover:bg-short/15"
              onClick={() => handleOpenKeyModal("remove")}
            >
              <Unlink className="text-short" />
              Gỡ API key
            </Button>
          ) : isBrokenKey ? (
            <div className="mt-4 grid grid-cols-2 gap-2">
              <Button
                type="button"
                variant="soft"
                size="xl"
                className="w-full font-bold"
                onClick={() => handleOpenKeyModal("add")}
              >
                <Plus />
                Nhập lại API key
              </Button>
              <Button
                type="button"
                variant="surface"
                size="xl"
                className="w-full border-short/25 bg-short/10 text-short hover:bg-short/15"
                onClick={() => handleOpenKeyModal("remove")}
              >
                <Unlink className="text-short" />
                Gỡ API key
              </Button>
            </div>
          ) : (
            <Button
              type="button"
              variant="soft"
              size="xl"
              className="mt-4 w-full font-bold"
              onClick={() => handleOpenKeyModal("add")}
            >
              <Plus />
              Thêm API key
            </Button>
          )}
        </SettingsSection>

        <SettingsSection icon={Link2} title="Quyền hạn API">
          <div className="divide-y divide-border">
            <PermissionRow
              title="Futures"
              description={permErrors.futures || "Cho phép giao dịch Futures"}
              hasError={Boolean(permErrors.futures)}
              enabled={!!perms.futures}
            />
            <PermissionRow
              title="Spot"
              description={permErrors.spot || "Cho phép giao dịch Spot"}
              hasError={Boolean(permErrors.spot)}
              enabled={!!perms.spot}
            />
          </div>
        </SettingsSection>

        {isAdmin && (
          <SettingsSection icon={ShieldCheck} title="Khu vực Admin">
            <div className="space-y-2">
              <AdminButton
                label="Thêm/Xóa user"
                onClick={() => setAdminSheet("users")}
              />
              <AdminButton
                label="Kích hoạt agent"
                onClick={() => setAdminSheet("agents")}
              />
            </div>
          </SettingsSection>
        )}

        <SettingsSection icon={UserRoundCog} title="Khu vực User">
          <div className="divide-y divide-border">
            <InfoRow label="User id" value={String(data.user_id ?? "—")} mono />
            <InfoRow label="User name" value={data.username ?? "—"} />
            <div className="flex items-center justify-between gap-3 py-3.5">
              <div>
                <label htmlFor="notifications" className="text-sm font-semibold">
                  Bật/Tắt thông báo
                </label>
                <p className="mt-0.5 text-xs text-muted-foreground">
                  Nhận tin khi tìm thấy plan và chốt PNL
                </p>
              </div>
              <Switch
                id="notifications"
                checked={notifications}
                disabled={notifLoading}
                onCheckedChange={handleToggleNotifications}
                aria-label="Bật/Tắt thông báo"
              />
            </div>
            <div className="flex items-center justify-between gap-3 py-3.5">
              <div>
                <label htmlFor="dark-mode" className="text-sm font-semibold">
                  Bật/Tắt chế độ tối
                </label>
                <p className="mt-0.5 text-xs text-muted-foreground">
                  Giao diện tối cho ban đêm, mặc định là tối
                </p>
              </div>
              <Switch
                id="dark-mode"
                checked={darkMode}
                onCheckedChange={handleToggleDarkMode}
                aria-label="Bật/Tắt chế độ tối"
              />
            </div>
          </div>
        </SettingsSection>

        {/* Only users the admin actually added (or an admin) may see server info. */}
        {data.authorized === true && (
          <SettingsSection icon={Server} title="Thông tin máy chủ">
            <InfoRow label="IP" value={data.bot_ip ?? "—"} mono />
          </SettingsSection>
        )}

        <aside className="flex gap-3 rounded-2xl border border-warning/20 bg-warning/[0.06] p-4 text-warning">
          <LockKeyhole className="mt-0.5 size-5 shrink-0" />
          <div className="text-[13px] leading-relaxed">
            <p className="font-semibold">Không chia sẻ API key của bạn với bất kỳ ai.</p>
            <p className="mt-1 text-muted-foreground">
              Chúng tôi chỉ sử dụng key để giao dịch, không lưu trữ thông tin nhạy cảm.
            </p>
          </div>
        </aside>
      </div>

      <ApiKeyModal
        open={keyModalOpen}
        mode={keyModalMode}
        onOpenChange={setKeyModalOpen}
        onSuccess={() => fetchSettings()}
      />

      <UserManagerSheet open={adminSheet === "users"} onClose={() => setAdminSheet(null)} />
      <AgentActivationSheet
        open={adminSheet === "agents"}
        value={agentCount}
        onClose={() => setAdminSheet(null)}
        onSave={setAgentCount}
      />

      {confirmMuteOpen && (
        <TelegramSheet
          title="Tắt thông báo?"
          description="Bạn có muốn tắt thông báo không?"
          ariaLabel="Xác nhận tắt thông báo"
          onClose={() => setConfirmMuteOpen(false)}
          footer={
            <>
              <Button variant="surface" size="xl" onClick={() => setConfirmMuteOpen(false)}>
                Huỷ
              </Button>
              <Button
                variant="default"
                size="xl"
                className="bg-short font-bold text-destructive-foreground hover:bg-short/80"
                disabled={notifLoading}
                onClick={() => {
                  setConfirmMuteOpen(false);
                  saveNotifications(false);
                }}
              >
                {notifLoading ? <Loader2 className="animate-spin" /> : <BellOff />}
                Tắt thông báo
              </Button>
            </>
          }
        >
          <div className="rounded-xl border border-short/20 bg-short/[0.06] p-4">
            <p className="text-sm font-bold">Bật/Tắt thông báo</p>
            <p className="mt-3 text-sm leading-relaxed text-muted-foreground">
              Sau khi tắt, bạn sẽ không còn nhận tin khi tìm thấy plan và chốt PNL. Bạn có thể bật
              lại bất cứ lúc nào trong Cài đặt.
            </p>
          </div>
        </TelegramSheet>
      )}
    </AppShell>
  );
}

/* ─────────── API Key Modal ─────────── */

interface ApiKeyModalProps {
  open: boolean;
  mode: "add" | "remove";
  onOpenChange: (open: boolean) => void;
  onSuccess: () => void;
}

/**
 * The ONLY place a Binance key/secret exists in the browser.
 *
 * Traceability (do not regress without a test):
 *  - both values live in React state of this component and nowhere else: no
 *    localStorage / sessionStorage / IndexedDB / cookie, no URL parameter,
 *    no console.log, no analytics;
 *  - they leave the device exactly once, in the JSON body of a same-origin
 *    POST /api/key (never in the query string, so it cannot reach a log or a
 *    Referer);
 *  - state is wiped on success, on every failure and on reopen — a closed sheet
 *    never keeps the secret in memory for the next render.
 */
export function ApiKeyModal({ open, mode, onOpenChange, onSuccess }: ApiKeyModalProps) {
  const [pubKey, setPubKey] = useState("");
  const [secretKey, setSecretKey] = useState("");
  const [error, setError] = useState("");
  const [submitting, setSubmitting] = useState(false);

  // Wipe both fields; called on every terminal path so nothing survives.
  const clearFields = useCallback(() => {
    setPubKey("");
    setSecretKey("");
  }, []);

  const handleClose = useCallback(() => {
    if (document.activeElement instanceof HTMLElement) document.activeElement.blur();
    clearFields();
    setError("");
    setSubmitting(false);
    onOpenChange(false);
  }, [clearFields, onOpenChange]);

  useEffect(() => {
    if (open) {
      clearFields();
      setError("");
      setSubmitting(false);
    }
  }, [open, clearFields]);

  if (!open) return null;

  const handleSubmit = async () => {
    if (mode === "add") {
      if (!pubKey.trim() || !secretKey.trim()) {
        setError("API key không hợp lệ");
        clearFields();
        return;
      }
      setSubmitting(true);
      try {
        const res = await fetch("/api/key", {
          method: "POST",
          headers: { "Content-Type": "application/json", ...initDataHeader() },
          body: JSON.stringify({ api_key: pubKey.trim(), secret: secretKey.trim() }),
        });
        // Drop the credential from state BEFORE anything else can await: from
        // here on the browser holds no copy of what the user typed.
        clearFields();
        const payload = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(serverErrorMessage(payload, "API key không hợp lệ"));
        setSubmitting(false);
        handleClose();
        onSuccess();
        toast.success("Đã thêm API key");
      } catch (e: unknown) {
        setError(e instanceof Error ? e.message : "API key không hợp lệ");
        clearFields();
        setSubmitting(false);
      }
    } else {
      setSubmitting(true);
      try {
        const res = await fetch("/api/key/delete", {
          method: "POST",
          headers: { "Content-Type": "application/json", ...initDataHeader() },
          body: "{}",
        });
        const payload = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(serverErrorMessage(payload, "Không gỡ được API key"));
        setSubmitting(false);
        handleClose();
        onSuccess();
        toast.success("Đã gỡ API key");
      } catch (e: unknown) {
        setError(e instanceof Error ? e.message : "Không gỡ được API key");
        setSubmitting(false);
      }
    }
  };

  return (
    <TelegramSheet
      title={mode === "add" ? "Thêm API key" : "Gỡ API key"}
      description={
        mode === "add"
          ? "Kết nối tài khoản giao dịch của bạn với Teopard."
          : "Agent sẽ dừng giao dịch cho đến khi bạn thêm lại key."
      }
      ariaLabel={mode === "add" ? "Thêm API key" : "Gỡ API key"}
      onClose={handleClose}
      footer={
        <>
          <Button
            type="button"
            variant="surface"
            size="xl"
            onClick={handleClose}
            disabled={submitting}
          >
            Huỷ
          </Button>
          <Button
            type="button"
            variant="default"
            size="xl"
            className={
              mode === "remove"
                ? "bg-short font-bold text-destructive-foreground hover:bg-short/80 disabled:opacity-40"
                : "bg-primary font-bold text-primary-foreground hover:bg-primary/90 disabled:opacity-40"
            }
            onClick={handleSubmit}
            disabled={
              submitting ||
              (mode === "add" && (!pubKey.trim() || !secretKey.trim()))
            }
          >
            {submitting ? (
              <Loader2 className="size-4 animate-spin" />
            ) : mode === "add" ? (
              <Plus />
            ) : (
              <Unlink />
            )}
            {mode === "add" ? "Lưu API key" : "Đồng ý gỡ"}
          </Button>
        </>
      }
    >
      {mode === "add" ? (
        <div className="space-y-4 py-2">
          <div>
            <label htmlFor="keyPublic" className="mb-2.5 block text-sm font-semibold">
              Public API key
            </label>
            <input
              id="keyPublic"
              type="text"
              autoCapitalize="off"
              autoCorrect="off"
              autoComplete="off"
              spellCheck={false}
              placeholder="Dán public API key vào đây"
              value={pubKey}
              onChange={(e) => setPubKey(e.target.value)}
              className="num h-11 w-full rounded-xl border border-input bg-surface px-3 text-base font-semibold outline-none placeholder:font-sans placeholder:text-sm placeholder:font-medium placeholder:normal-case placeholder:text-subtle-foreground focus:border-primary/60"
            />
          </div>
          <div>
            <label htmlFor="keySecret" className="mb-2.5 block text-sm font-semibold">
              Secret API key
            </label>
            <input
              id="keySecret"
              type="password"
              autoComplete="new-password"
              spellCheck={false}
              placeholder="Dán secret API key vào đây"
              value={secretKey}
              onChange={(e) => setSecretKey(e.target.value)}
              className="h-11 w-full rounded-xl border border-input bg-surface px-3 text-base font-semibold outline-none placeholder:font-sans placeholder:text-sm placeholder:font-medium placeholder:text-subtle-foreground focus:border-primary/60"
            />
          </div>
          {error && <p className="text-xs font-semibold text-destructive">{error}</p>}
        </div>
      ) : (
        <div className="py-2">
          <p className="text-sm leading-relaxed text-muted-foreground">
            Bạn có chắc muốn gỡ API key không? Thao tác này không thể hoàn tác.
          </p>
          {error && <p className="mt-3 text-xs font-semibold text-destructive">{error}</p>}
        </div>
      )}
    </TelegramSheet>
  );
}

/* ─────────── Helper components ─────────── */

function SettingsSection({
  icon: Icon,
  title,
  children,
}: {
  icon: typeof KeyRound;
  title: string;
  children: React.ReactNode;
}) {
  const headingId = `settings-${title.toLowerCase().replaceAll(" ", "-")}`;
  return (
    <section
      aria-labelledby={headingId}
      className="rounded-2xl border border-border bg-card bg-gradient-card p-4 shadow-card"
    >
      <div className="mb-3 flex items-center gap-2 border-b border-border pb-3">
        <Icon className="size-4 text-primary-ink" />
        <h2 id={headingId} className="text-[15px] font-bold">
          {title}
        </h2>
      </div>
      {children}
    </section>
  );
}

function StatusPill({
  tone,
  children,
}: {
  tone?: "ok" | "warn" | "off";
  children: React.ReactNode;
}) {
  return (
    <span
      className={cn(
        "inline-flex shrink-0 items-center gap-1.5 rounded-full border px-2.5 py-1 text-[11px] font-bold",
        tone === "ok" || tone === undefined
          ? "border-primary/25 bg-primary/10 text-primary-ink"
          : tone === "warn"
            ? "border-warning/30 bg-warning/10 text-warning"
            : "border-border-strong bg-muted text-muted-foreground",
      )}
    >
      <span
        className={cn(
          "size-1.5 rounded-full",
          tone === "ok" || tone === undefined
            ? "bg-primary"
            : tone === "warn"
              ? "bg-warning"
              : "bg-subtle-foreground",
        )}
      />
      {children}
    </span>
  );
}

function PermissionRow({
  title,
  description,
  enabled,
  hasError = false,
}: {
  title: string;
  description: string;
  enabled: boolean;
  hasError?: boolean;
}) {
  return (
    <div className="flex items-center gap-3 py-3 first:pt-0 last:pb-0">
      <div className="min-w-0 flex-1">
        <p className="text-sm font-bold">{title}</p>
        <p className={cn("mt-0.5 text-xs", hasError && !enabled ? "text-warning" : "text-muted-foreground")}>
          {description}
        </p>
      </div>
      <StatusPill tone={enabled ? "ok" : "off"}>{enabled ? "Đã bật" : "Chưa bật"}</StatusPill>
    </div>
  );
}

function AdminButton({
  label,
  onClick,
}: {
  label: string;
  onClick: () => void;
}) {
  return (
    <Button
      type="button"
      variant="surface"
      size="xl"
      className="w-full justify-start px-3"
      onClick={onClick}
    >
      <span className="flex-1 text-left">{label}</span>
      <ChevronRight className="text-subtle-foreground" />
    </Button>
  );
}

function InfoRow({ label, value, mono = false }: { label: string; value: string; mono?: boolean }) {
  return (
    <div className="flex items-center justify-between gap-3 py-3 first:pt-0 last:pb-0">
      <span className="shrink-0 text-sm font-semibold text-muted-foreground">{label}</span>
      <span className={cn("min-w-0 break-all text-right text-sm font-bold", mono && "num")}>{value}</span>
    </div>
  );
}
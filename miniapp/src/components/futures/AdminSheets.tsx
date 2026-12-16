import { useCallback, useEffect, useState } from "react";
import { Loader2, Minus, Plus, Trash2, UserPlus } from "lucide-react";
import { toast } from "sonner";
import { TelegramSheet } from "@/components/futures/TelegramSheet";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import {
  adminUserError,
  clampAgentCount,
  MAX_AGENT_COUNT,
  MIN_AGENT_COUNT,
} from "@/lib/admin";

export interface AdminUser {
  id: string;
  name: string;
}

/**
 * The static preview has no backend, so the list starts empty and says so —
 * it must never ship a hard-coded (real) Telegram user id in the bundle, which
 * is what a "sample row" would do: the compiled JS is public.
 */
const SAMPLE_USERS: AdminUser[] = [];

/** Shared row-action size so the Add and Delete buttons in the user list are identical. */
const ROW_ACTION = "h-8 w-[86px] shrink-0 justify-center rounded-md px-0 text-xs font-bold";

function initDataHeader(): Record<string, string> {
  const tg = (window as any)?.Telegram?.WebApp;
  return { "X-Telegram-Init-Data": tg?.initData || "" };
}

type AdminResponse = {
  available: boolean;
  error?: string;
  data?: Record<string, unknown>;
};

/** Uses the real bot endpoint when present; the static preview falls back to local sample state. */
async function postAdmin(
  path: string,
  body: Record<string, unknown>,
  apiConnected = false,
): Promise<AdminResponse> {
  try {
    const response = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json", ...initDataHeader() },
      body: JSON.stringify(body),
    });
    const contentType = response.headers?.get("content-type") ?? "";
    if (!contentType.includes("application/json")) {
      if (typeof response.status === "number" && response.status >= 500) {
        return { available: true, error: "Máy chủ gặp sự cố, vui lòng thử lại sau." };
      }
      return { available: false };
    }
    const payload = await response.json();
    if (!response.ok || payload.error) {
      return { available: true, error: adminUserError(payload, response.status) };
    }
    return { available: true, data: payload };
  } catch {
    if (apiConnected) {
      return { available: true, error: "Không kết nối được máy chủ." };
    }
    return { available: false };
  }
}

export function UserManagerSheet({ open, onClose }: { open: boolean; onClose: () => void }) {
  const [users, setUsers] = useState(SAMPLE_USERS);
  const [apiConnected, setApiConnected] = useState(false);
  const [userId, setUserId] = useState("");
  const [error, setError] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<AdminUser | null>(null);
  const [deleteError, setDeleteError] = useState("");

  // Pull the live whitelist; the static preview keeps SAMPLE_USERS untouched.
  const loadUsers = useCallback(async () => {
    try {
      const response = await fetch("/api/users", { headers: initDataHeader() });
      if (!response.ok) return;
      const contentType = response.headers?.get("content-type") ?? "";
      if (!contentType.includes("application/json")) return;
      const payload = (await response.json()) as { users?: Array<{ user_id?: unknown; username?: unknown }> };
      if (!Array.isArray(payload.users)) return;
      setApiConnected(true);
      setUsers(
        payload.users.map((user) => ({
          id: String(user.user_id ?? ""),
          name: user.username ? String(user.username) : String(user.user_id ?? ""),
        })),
      );
    } catch {
      /* Network error: keep the local preview list. */
    }
  }, []);

  useEffect(() => {
    if (!open) return;
    setUserId("");
    setError("");
    setDeleteTarget(null);
    setDeleteError("");
    void loadUsers();
  }, [open, loadUsers]);

  const close = useCallback(() => {
    if (document.activeElement instanceof HTMLElement) document.activeElement.blur();
    onClose();
  }, [onClose]);

  if (!open) return null;

  const addUser = async () => {
    const id = userId.trim();
    if (!id) return setError("Vui lòng nhập User ID.");
    if (!/^\d+$/.test(id)) return setError("User ID chỉ được gồm chữ số.");
    if (users.some((user) => user.id === id)) return setError("User đã có trong danh sách.");

    setSubmitting(true);
    setError("");
    // Backend validates the id against Telegram and resolves the username.
    const result = await postAdmin("/api/users", { user_id: id }, apiConnected);
    if (result.error) {
      setError(result.error);
    } else {
      const saved = (result.data?.["user"] ?? {}) as { username?: unknown };
      const name = saved.username ? String(saved.username) : `User ${id}`;
      setUsers((current) => [...current, { id, name }]);
      setUserId("");
      toast.success("Đã thêm user");
    }
    setSubmitting(false);
  };

  const removeUser = async () => {
    if (!deleteTarget) return;
    setSubmitting(true);
    setDeleteError("");
    const result = await postAdmin("/api/users/delete", { user_id: deleteTarget.id }, apiConnected);
    if (result.error) {
      setDeleteError(result.error);
    } else {
      setUsers((current) => current.filter((user) => user.id !== deleteTarget.id));
      toast.success(`Đã xóa ${deleteTarget.name}`);
      setDeleteTarget(null);
    }
    setSubmitting(false);
  };

  return (
    <>
      <TelegramSheet
        title="Danh sách user"
        description="Quản lý những người được phép sử dụng agent."
        ariaLabel="Danh sách user"
        onClose={close}
        tall
        footer={
          <Button variant="surface" size="xl" className="col-span-2" onClick={close}>
            Đóng
          </Button>
        }
      >
        <div className="space-y-5 pt-1">
          <div>
            <p className="mb-2.5 flex items-center gap-2 text-sm font-semibold">
              User đang hoạt động
              <span className="num text-xs text-muted-foreground">({users.length})</span>
            </p>
            <div className="max-h-[min(38vh,300px)] divide-y divide-border overflow-y-auto overscroll-contain rounded-xl border border-border bg-surface px-3">
              {users.map((user) => (
                <div key={user.id} className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-3 py-3">
                  <div className="min-w-0">
                    <p className="truncate text-sm font-bold">{user.name}</p>
                    <p className="num mt-0.5 truncate text-xs text-muted-foreground">{user.id}</p>
                  </div>
                  <Button
                    variant="surface"
                    size="sm"
                    className={cn(ROW_ACTION, "border-short/25 bg-short/10 text-short hover:bg-short/15")}
                    onClick={() => {
                      setDeleteError("");
                      setDeleteTarget(user);
                    }}
                  >
                    <Trash2 className="size-4" />
                    Xóa
                  </Button>
                </div>
              ))}
              {!users.length && (
                <p className="py-6 text-center text-sm text-muted-foreground">Chưa có user nào.</p>
              )}
            </div>
          </div>

          <div>
            <label htmlFor="new-user-id" className="mb-2 block text-sm font-semibold">
              Thêm User ID
            </label>
            <div className="flex h-11 items-center rounded-xl border border-input bg-surface pl-3 pr-3 focus-within:border-primary/60">
              <input
                id="new-user-id"
                type="text"
                inputMode="numeric"
                autoComplete="off"
                autoCorrect="off"
                spellCheck={false}
                placeholder="Nhập User ID"
                value={userId}
                onChange={(event) => {
                  setUserId(event.target.value);
                  setError("");
                }}
                aria-invalid={!!error}
                aria-describedby={error ? "add-user-error" : undefined}
                className="num h-full min-w-0 flex-1 bg-transparent pr-2 text-base font-semibold outline-none placeholder:font-sans placeholder:text-sm placeholder:font-medium placeholder:text-subtle-foreground"
              />
              <Button
                variant="default"
                size="sm"
                className={cn(ROW_ACTION, "bg-primary text-primary-foreground hover:bg-primary/90 disabled:bg-muted disabled:text-muted-foreground disabled:opacity-60")}
                disabled={!userId.trim() || submitting}
                onClick={addUser}
              >
                {submitting && !deleteTarget ? <Loader2 className="animate-spin" /> : <UserPlus />}
                Thêm
              </Button>
            </div>
            {error && (
              <p id="add-user-error" role="alert" className="mt-2 text-xs font-semibold text-destructive">
                {error}
              </p>
            )}
          </div>
        </div>
      </TelegramSheet>

      {deleteTarget && (
        <TelegramSheet
          title="Xóa user?"
          description={`Bạn có muốn xóa ${deleteTarget.name} khỏi danh sách không?`}
          ariaLabel={`Xác nhận xóa ${deleteTarget.name}`}
          onClose={() => setDeleteTarget(null)}
          footer={
            <>
              <Button variant="surface" size="xl" onClick={() => setDeleteTarget(null)}>
                Huỷ
              </Button>
              <Button
                variant="default"
                size="xl"
                className="bg-short font-bold text-destructive-foreground hover:bg-short/80"
                disabled={submitting}
                onClick={removeUser}
              >
                {submitting ? <Loader2 className="animate-spin" /> : <Trash2 />}
                Xóa user
              </Button>
            </>
          }
        >
          <div className="rounded-xl border border-short/20 bg-short/[0.06] p-4">
            <p className="text-sm font-bold">{deleteTarget.name}</p>
            <p className="num mt-1 text-xs text-muted-foreground">User ID: {deleteTarget.id}</p>
            <p className="mt-3 text-sm leading-relaxed text-muted-foreground">
              User này sẽ mất quyền sử dụng agent sau khi xóa.
            </p>
            {deleteError && <p role="alert" className="mt-3 text-xs font-semibold text-destructive">{deleteError}</p>}
          </div>
        </TelegramSheet>
      )}
    </>
  );
}

export function AgentActivationSheet({
  open,
  value,
  onClose,
  onSave,
}: {
  open: boolean;
  value: number;
  onClose: () => void;
  onSave: (value: number) => void;
}) {
  const [count, setCount] = useState(clampAgentCount(value));
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    if (open) {
      setCount(clampAgentCount(value));
      setError("");
    }
  }, [open, value]);

  if (!open) return null;

  const save = async () => {
    setSubmitting(true);
    const result = await postAdmin("/api/agent-count", { count });
    if (result.error) setError(result.error);
    else {
      onSave(count);
      toast.success(`Đã kích hoạt ${count} agent`);
      onClose();
    }
    setSubmitting(false);
  };

  return (
    <TelegramSheet
      title="Kích hoạt agent"
      description={`Chọn số lượng agent hoạt động, từ ${MIN_AGENT_COUNT} đến ${MAX_AGENT_COUNT}.`}
      ariaLabel="Kích hoạt agent"
      onClose={onClose}
      footer={
        <>
          <Button variant="surface" size="xl" onClick={onClose}>Huỷ</Button>
          <Button
            variant="default"
            size="xl"
            className="bg-primary font-bold text-primary-foreground hover:bg-primary/90 disabled:opacity-40"
            disabled={submitting || count === clampAgentCount(value)}
            onClick={save}
          >
            {submitting ? <Loader2 className="animate-spin" /> : <Plus />}
            Kích hoạt
          </Button>
        </>
      }
    >
      <div className="pt-1">
        <p className="mb-2 text-sm font-semibold">Số lượng agent</p>
        <div className="grid grid-cols-[auto_minmax(0,1fr)_auto] items-center gap-2">
          <Button
            variant="surface"
            size="xl"
            aria-label="Giảm số lượng agent"
            disabled={count <= MIN_AGENT_COUNT}
            onClick={() => setCount((current) => clampAgentCount(current - 1))}
          >
            <Minus />
          </Button>
          <div className="flex h-11 items-center justify-center rounded-xl border border-input bg-muted/40 px-3">
            <input
              aria-label="Số lượng agent"
              type="text"
              inputMode="numeric"
              readOnly
              value={count}
              className="num w-full bg-transparent text-center text-lg font-bold outline-none"
            />
          </div>
          <Button
            variant="surface"
            size="xl"
            aria-label="Tăng số lượng agent"
            disabled={count >= MAX_AGENT_COUNT}
            onClick={() => setCount((current) => clampAgentCount(current + 1))}
          >
            <Plus />
          </Button>
        </div>
        <p className="mt-2 text-center text-xs text-muted-foreground">Ô số lượng chỉ xem, dùng hai nút để thay đổi.</p>
        {error && <p role="alert" className="mt-3 text-xs font-semibold text-destructive">{error}</p>}
      </div>
    </TelegramSheet>
  );
}

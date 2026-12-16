# AD — `SettingsPage.tsx` (+ `AdminSheets.tsx`)

## Purpose
The Settings tab («Cài đặt»): Binance API key connection/removal, per-market permission status and
error display, notification preference (with mute confirmation), dark/light theme toggle, admin
sheets (whitelist user manager + agent-count stepper), server IP display for authorized users, and
the shared settings cache.

## Public API / entry points
* `SettingsPage`, `ApiKeyModal`, `prefetchSettings()`, `getCachedSettings()`,
  `resetSettingsCache()` — `miniapp/src/components/futures/SettingsPage.tsx`.
* `UserManagerSheet`, `AgentActivationSheet` — `miniapp/src/components/futures/AdminSheets.tsx`.
* Endpoints consumed: `GET /api/settings`, `POST /api/key`, `POST /api/key/delete`,
  `POST /api/notification-settings`, `GET /api/users` (admin), `POST /api/users` (admin),
  `POST /api/users/delete` (admin), `POST /api/agent-count` (admin).
  (`/api/sleep-settings` and the rest-hours editor were retired.)

## Behaviour & failure modes
* **Unauthorized banner & server IP**: when `data.authorized === false`, displays the warning banner
  `"Tài khoản chưa được kích hoạt."` while keeping `User id` visible so the user can send it to an
  admin; the `"Thông tin máy chủ"` (`bot_ip`) section renders **only** when `data.authorized === true`.
* **API key states (`api_status`)**:
  * `"ok"` → green pill `"Đã kết nối"`, subtitle `"Đã liên kết với tài khoản giao dịch"`, button
    `"Gỡ API key"`.
  * `"broken"` (undecryptable stored key) → warning pill `"Cần nhập lại"`, subtitle
    `"Không đọc được API key đã lưu — vui lòng nhập lại"`, and both `"Nhập lại API key"` and
    `"Gỡ API key"` buttons.
  * `"missing"` → muted pill `"Chưa kết nối"`, button `"Thêm API key"`.
  * `"invalid"` → muted pill `"Cần kiểm tra"`, subtitle `"API key không hợp lệ hoặc cần kiểm tra lại"`,
    button `"Thêm API key"`.
* **API key secrecy (`A2`)**: `ApiKeyModal` holds `pubKey` / `secretKey` only in local React state,
  never writes them to storage/URL/console, and wipes both fields immediately on submit, error and
  close.
* **Per-market permissions**: displays `Futures` and `Spot` toggles plus any per-market diagnostic
  from `permission_errors.futures` / `permission_errors.spot`.
* **Notifications & theme**: turning notifications OFF opens the `"Tắt thông báo?"` confirmation
  `TelegramSheet` before posting; turning ON saves immediately. `"Bật/Tắt chế độ tối"` toggles
  dark/light mode locally (`lib/theme.ts`; **Dark is the default**).
* **Admin controls**: guarded by `data.is_admin === true`. `UserManagerSheet` validates numeric IDs
  and confirms user deletion in a `TelegramSheet`; `AgentActivationSheet` uses a read-only numeric
  input with `-` / `+` stepper buttons clamped to `1..5` (`clampAgentCount`).

## Dependencies
* **Depends on**: `AppShell`, `TabHeader`, `TelegramSheet`, `AdminSheets`, `lib/admin.ts`,
  `lib/serverMessage.ts`, `lib/theme.ts`, UI `Button` / `Switch`, `sonner`.
* **Depended on by**: `TradingDashboard.tsx`, `routes/__root.tsx`, `routes/cai-dat.tsx`.

## Tests
`miniapp/src/test/settings.test.tsx`, `miniapp/src/test/api-key-secrecy.test.tsx`,
`miniapp/src/test/admin.test.ts`, `miniapp/src/test/theme.test.ts`.

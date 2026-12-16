# AD — `PerformancePage.tsx` (`miniapp/src/components/futures/PerformancePage.tsx`)

## Purpose
The performance screen (`/hieu-suat?market=futures|spot`): cumulative PnL chart, period metrics for
`today | 7d | 30d | all`, the four period metrics («Đòn bẩy trung bình», «Tỷ lệ Long/Short»,
«R/R trung bình», «Khối lượng trung bình») alongside «Lãi lớn nhất» / «Lỗ lớn nhất», and the
per-coin breakdown table («Hiệu suất từng mã»). Only money values are coloured green/red; counts
and ratios remain neutral.

## Public API / entry points
* `export function PerformancePage({ market })` — **named** export rendered by
  `miniapp/src/routes/hieu-suat.tsx` (`validateSearch` reads `?market=spot|futures`).
* Data source: reads `recallMarketPayload(market)` immediately if cached, and fetches
  `GET /api/market?market=…` on mount, mapping `payload.pnl_detail` via `mapPnlDetail`.

## Behaviour & layout
* **Stat grids**:
  * Section 1: `Số lệnh`, `Tỷ lệ thắng`.
  * Section 2 (`grid-cols-2`): `Lệnh thắng`, `Lệnh thua`, `Lãi lớn nhất`, `Lỗ lớn nhất`,
    `Đòn bẩy trung bình` (`avg_leverage` → `x30` / `x20.3`, always `-` on Spot or when `null`),
    `Tỷ lệ Long/Short` (`long_pct` / `short_pct` → `66.7% / 33.3%`, always `-` on Spot or when `null`),
    `R/R trung bình` (`avg_rr` → `1:2.50`, `-` when `null`),
    `Khối lượng trung bình` (`avg_volume` → `100.00 USDT`, `-` when `null`).
* **Per-coin table («Hiệu suất từng mã»)**: renders **only** coins that actually have trade data in
  the selected period (`today` / `7d` / `30d` / `all`); coins without data are not shown, and the
  section is omitted when the period has no trades.
* **Privacy mask**: eye toggle masks numeric values with `<Mask />` while leaving `-` empty states
  readable.

## Dependencies
* **Depends on**: `lib/api` (`recallMarketPayload`, `mapPnlDetail`), `lib/futures` (`formatUsdt`),
  `recharts`, `AppShell`, `Mask.tsx`, `MaxLossIcon.tsx`.
* **Depended on by**: `miniapp/src/routes/hieu-suat.tsx`.

## Tests
`miniapp/src/test/performance.test.tsx` (and backend `tests/test_agent_settings.py -k pnl_detail`).

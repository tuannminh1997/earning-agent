# Testing — Performance page (frontend)

**Validates**: [AD fe_performance](../AD/fe_performance.md), [AD fe_api_mapper](../AD/fe_api_mapper.md),
[AD api_readers](../AD/api_readers.md)

## Covered
The Performance page's stat boxes and tables: the four period metrics ("Đòn bẩy trung bình",
"Tỷ lệ Long/Short", "R/R trung bình", "Khối lượng trung bình") in the same grid as "Lãi lớn nhất"
/ "Lỗ lớn nhất", their `-` empty states, period switching across `today` / `7d` / `30d` / `all`,
the neutral colour rule for counts/ratios (only money values turn green/red), the removal of the
per-agent table, the data-driven per-coin table ("Hiệu suất từng mã" showing only coins with trade
data) and the `pnl_detail` mapping (`mapPnlDetail`) that feeds them.

## Test cases (`src/test/performance.test.tsx`)
| id | given → when → then |
|---|---|
| order | a payload with `avg_leverage: 30`, `long_pct: 66.67` / `short_pct: 33.33`, `avg_rr: 2.5`, `avg_volume: 100` → renders Lãi lớn nhất, Lỗ lớn nhất, Đòn bẩy trung bình, Tỷ lệ Long/Short, R/R trung bình, Khối lượng trung bình in order inside the SAME grid `section` |
| format | the same payload → "Đòn bẩy trung bình" reads `x30`, "Tỷ lệ Long/Short" reads `66.7% / 33.3%`, "R/R trung bình" reads `1:2.50`, "Khối lượng trung bình" reads `100.00 USDT` |
| periods | switching `Hôm nay` → `7 ngày` → `30 ngày` → `Trọn đời` updates `Tỷ lệ Long/Short` for each selected period |
| empty | `trades: 0`, metrics `null` → chart shows «Không có dữ liệu», all four metric boxes read `-` (never masked), and «Hiệu suất từng mã» is omitted |
| mask | closing the eye masks all six boxes (`*****`), reveals formatted values on open |
| spot | `market="spot"` → "Đòn bẩy trung bình" and "Tỷ lệ Long/Short" read `-`, while "R/R trung bình" (`1:2.00`) and "Khối lượng trung bình" (`80.00 USDT`) still paint |
| no-agent-table | any payload → no «Theo Agent» heading and no agent name (`ToTo`, `BoBo`) painted |
| coin-heading | fixture trades on `BTCUSDT` and `ETHUSDT` only → «Hiệu suất từng mã» shows `BTC` and `ETH` and omits idle coins (`BNB`, `XRP`, `SOL`) |
| mapper | `mapPnlDetail` keeps `avg_leverage`, `long_pct`, `short_pct`, `avg_rr`, `avg_volume`, coerces absent/NaN fields to `null`, and returns `null` when no period exists |

Note: the colour rule in [AD fe_performance](../AD/fe_performance.md) (only money values use
`text-long` / `text-short`; counts and ratios stay neutral) is a presentational rule pinned by
code review/render inspection rather than a dedicated assertion in this test file yet.

## Command
```bash
cd miniapp && npx vitest run src/test/performance.test.tsx
```

## Execution flow
1. `@tanstack/react-router` is mocked down to a `<span>`-only `Link` and `BottomNav` is stubbed,
   so the page renders without a router.
2. `fetch` is stubbed to answer `/api/market?market=…` with a scripted `pnl_detail` (three trades:
   2 LONG + 1 SHORT on `BTCUSDT`/`ETHUSDT`, x20/x30/x40, R/R 2.5, volume 100 USDT).
3. The test awaits the async re-render (`findByText("x30")`) and then asserts per card, using
   `closest("div.rounded-2xl")` to prove the value sits in the same `Stat` card as its label.
4. Recharts logs a `width(0) height(0)` warning in jsdom — harmless, the chart is not under test.

## Backend counterpart
`python -m pytest tests/test_agent_settings.py -k pnl_detail` covers the same numbers end to end
from the ledger: `avg_leverage`, `long_pct` / `short_pct`, `avg_rr`, `avg_volume`, unknown values
skipped, Spot → `avg_leverage` and `long_pct`/`short_pct` are `None`, empty period → all `None`.

# AD — `AgentCard.tsx` (+ `AgentStateBadge.tsx`, `agentTone.ts`)

## Purpose
Renders one agent card inside `AgentSlider`: avatar with `AgentStateBadge`, name, market/coin badge,
3-way visual state (`on` / `off` / `locked`), live position legs (single chosen `TP`), `R/R` and
`PNL`, the 3-cell config strip, and the «Thay đổi» button. Pure presentational component.

## Public API / entry points
* `AgentCard({ agent, market, editable = true, onEdit })` — `miniapp/src/components/futures/AgentCard.tsx`;
  `market` is `"futures" | "spot"`.
* `AgentStateBadge({ state, size = "lg", placement = "overlay", surface = "card" })` —
  `miniapp/src/components/futures/AgentStateBadge.tsx`: glyph-only Power icon (`on` → `text-success`
  stroke 3; `off` → `text-muted-foreground` stroke 2; `locked` → `text-subtle-foreground` stroke 2)
  over a neutral surface disc (`bg-card` or `bg-background`).
* `agentTone(state)` / `TONE_CLASS` — `miniapp/src/components/futures/agentTone.ts`: maps backend
  states onto display chip labels (`"Đang quét"` → `"Tìm kiếm"`, `"Lệnh chờ"` → `"Chờ đợi"`, etc.)
  used by `AgentSlider`'s avatar strip.

## Inputs / outputs
Input: mapped `Agent` from `lib/api.ts::mapApiAgent`. Output: markup + `onEdit()` callback when
«Thay đổi» is tapped while `editable` is true.

* **3-way card state** (`agentVisualState(agent, editable)`):
  * `on` (`editable && agent.enabled`): `ring-primary/70`, green Power glyph, live status message.
  * `off` (`editable && !agent.enabled`): full-contrast avatar/name with `ring-border-strong`, muted
    Power glyph, and `"Đang tắt"` chip (never dimmed like `locked`).
  * `locked` (`!editable`, beyond admin `agent_count`): dimmed/grayscale card, disabled «Thay đổi».
* **Position grid** (`2 cols × 3 rows`): `Entry | SL` / `TP | R/R` / `Giá hiện tại | PNL`.
  * Single `TP`: `tpRatio === 0` with finite `tp2` renders `tp2`, else `tp1`.
  * `R/R`: `1:<reward/risk>` in neutral foreground (never coloured as money).
  * `PNL`: prefers backend `pnlText` (with trailing `USDT` stripped once so the unit badge never
    duplicates) else `calcPnl(position, volume, leverage || 1)`; green when positive, red when
    negative, neutral at zero/unknown.
* **Config strip** (`grid-cols-3`): Futures shows `Coin | Khối lượng | Đòn bẩy`; Spot shows
  `Coin | Khối lượng | Chế độ`.

## Dependencies
* **Depends on**: `lib/futures`, `lib/utils` (`cn`), `AgentStateBadge`, UI `Button`.
* **Depended on by**: `AgentSlider.tsx`.

## Tests
`miniapp/src/test/agent-card.test.tsx`, `miniapp/src/test/agent-state-badge.test.tsx`,
`miniapp/src/test/agent-visual-state.test.ts`, `miniapp/src/test/tp-ratio-removed.test.ts`.

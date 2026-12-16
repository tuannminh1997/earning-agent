<!-- LOVABLE:BEGIN -->
> [!IMPORTANT]
> This project is connected to [Lovable](https://lovable.dev). Avoid rewriting
> published git history — force pushing, or rebasing/amending/squashing commits
> that are already pushed — as it rewrites history on Lovable's side and the
> user will likely lose their project history.
>
> Commits you push to the connected branch sync back to Lovable and show up in
> the editor, so keep the branch in a working state.

## What Lovable manages

Rules outside this block are the project's own. Change the pieces below in
Lovable, not by hand. With the [Lovable MCP](https://mcp.lovable.dev)
connected, `send_message` asks Lovable to do it; otherwise ask the user to
use the editor.

- **Database.** Do not add or edit `supabase/migrations/` or `drizzle/`.
  Ask Lovable to change the schema.
- **Generated files.** Do not edit a file whose header says it is automatically
  generated.
- **AI gateway.** Keep model calls on Lovable's gateway, and keep
  `LOVABLE_API_KEY` out of browser code.
- **Connectors.** Lovable provides native connectors. `list_connectors` shows
  which are enabled; `add_connector` only returns the dashboard link. When a
  connector is enabled, calls go through the connector gateway and need
  `LOVABLE_API_KEY`. When Lovable does not provide one, users can bring their
  own key and store it in Secrets.
- **Secrets.** Lovable manages them. Do not put secret values in the repo.
<!-- LOVABLE:END -->

## Project rules
- Bound shared form sheets to visualViewport height and offset, scrolling only the form body, because a frozen height can exceed the keyboard-visible screen.
- Store text input values unchanged while typing; never reconstruct Telex keystrokes, because rewriting IME composition duplicates mobile input.
- Futures tab UI lives in `src/components/futures/*` (agents shown one per slide via `AgentSlider`), pure trading math (side, % from entry, R:R) in `src/lib/futures.ts` — keeps calculations testable and separate from presentation.
- Agent data is local sample state in `src/routes/index.tsx` until wired to the real bot API — swap the state source, not the components.
- Futures and Spot routes feed local sample agents into the shared `TradingDashboard`; keep their UI identical and vary only market labels, sample data, and performance search state.

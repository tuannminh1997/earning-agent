import { useCallback, useEffect, useRef, useState } from "react";
import { useNavigate } from "@tanstack/react-router";
import { Power, Users } from "lucide-react";
import { toast } from "sonner";
import { AgentSlider } from "@/components/futures/AgentSlider";
import { AgentSelectSheet } from "@/components/futures/AgentSelectSheet";
import { AgentStateBadge } from "@/components/futures/AgentStateBadge";
import { AppShell } from "@/components/futures/AppShell";
import { ConfigDrawer } from "@/components/futures/ConfigDrawer";
import { PortfolioCard } from "@/components/futures/PortfolioCard";
import { TabHeader } from "@/components/futures/TabHeader";
import { TelegramSheet } from "@/components/futures/TelegramSheet";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { initDataHeader, isJsonResponse, mapApiAgent, rememberMarket, type ApiAgentRow } from "@/lib/api";
import { serverErrorMessage } from "@/lib/serverMessage";
import { getCachedSettings, prefetchSettings } from "@/components/futures/SettingsPage";
import { agentActivated, agentQuota, type Agent, type AgentConfig } from "@/lib/futures";

type Market = "futures" | "spot";

interface TradingDashboardProps {
  market: Market;
  initialAgents: Agent[];
}

interface Portfolio {
  /** Wallet balance in USDT; null while the API has no key or the read failed. */
  balance: number | null;
  pnlToday: number;
}

interface MarketPayload {
  balance?: unknown;
  pnl_today?: unknown;
  agents?: ApiAgentRow[];
  symbols?: unknown;
}

/** Narrow payload of /api/market?light=1 — the two numbers on the wallet card. */
interface PortfolioPayload {
  balance?: unknown;
  pnl_today?: unknown;
}

interface Snapshot {
  agents: Agent[];
  portfolio: Portfolio;
}

const EMPTY_PORTFOLIO: Portfolio = { balance: null, pnlToday: 0 };

/**
 * "Số dư khả dụng" + "PNL hôm nay" refresh every 3s. They come from the narrow
 * /api/market?light=1 payload: the full /api/market builds every agent row, the
 * PNL series/detail and the guard alert, which is far too heavy for a 3s poll,
 * so that one keeps its own 60s cadence.
 */
const PORTFOLIO_POLL_MS = 3_000;
const MARKET_POLL_MS = 60_000;

/** Switching tabs remounts the dashboard — these hold the last painted data. */
const snapshots: Partial<Record<Market, Snapshot>> = {};
const prefetched = new Set<Market>();

/** States that mean an agent is holding an order; switching those off asks first. */
const ACTIVE_ORDER_STATES = new Set(["Long", "Short", "Lệnh chờ"]);

async function fetchMarketSnapshot(market: Market): Promise<Snapshot | null> {
  try {
    const res = await fetch(`/api/market?market=${market}`, { headers: initDataHeader() });
    if (!res.ok || !isJsonResponse(res)) return null;
    const json = (await res.json()) as MarketPayload;
    // Share the raw payload: the performance page paints from this instantly.
    rememberMarket(market, json as unknown as Record<string, unknown>);
    const portfolio: Portfolio = {
      balance: typeof json.balance === "number" ? json.balance : null,
      pnlToday: typeof json.pnl_today === "number" ? json.pnl_today : 0,
    };
    if (!Array.isArray(json.agents)) {
      return { agents: snapshots[market]?.agents ?? [], portfolio };
    }
    const selected = new Set(
      (Array.isArray(json.symbols) ? json.symbols : []).map((s) => String(s).toUpperCase()),
    );
    return {
      agents: json.agents.map((row) => mapApiAgent(row, market, selected)),
      portfolio,
    };
  } catch {
    /* Preview mode keeps the last known values. */
    return null;
  }
}

/**
 * Balance + today's PNL only, from the narrow /api/market variant. Deliberately
 * does NOT touch the remembered market snapshot: the performance page paints
 * from the full payload, which must never be replaced by this one.
 */
async function fetchPortfolio(market: Market): Promise<Portfolio | null> {
  try {
    const res = await fetch(`/api/market?market=${market}&light=1`, {
      headers: initDataHeader(),
    });
    if (!res.ok || !isJsonResponse(res)) return null;
    const json = (await res.json()) as PortfolioPayload;
    return {
      balance: typeof json.balance === "number" ? json.balance : null,
      pnlToday: typeof json.pnl_today === "number" ? json.pnl_today : 0,
    };
  } catch {
    /* keep the last painted numbers */
    return null;
  }
}

/** Warm the other tab once so the first switch to it paints immediately. */
function prefetchOtherTab(market: Market) {
  const other: Market = market === "futures" ? "spot" : "futures";
  if (prefetched.has(other) || snapshots[other]) return;
  prefetched.add(other);
  void fetchMarketSnapshot(other).then((snapshot) => {
    if (snapshot && !snapshots[other]) snapshots[other] = snapshot;
  });
}

export function TradingDashboard({ market, initialAgents }: TradingDashboardProps) {
  const navigate = useNavigate();
  // Start from the cached snapshot: a tab switch must not blank the cards while
  // /api/market (a live Binance read) is still in flight.
  const [agents, setAgents] = useState<Agent[]>(
    () => snapshots[market]?.agents ?? initialAgents,
  );
  const [editId, setEditId] = useState<string | null>(null);
  const [selectOpen, setSelectOpen] = useState(false);
  const [selectDraft, setSelectDraft] = useState<Record<string, boolean>>({});
  // A dry_run validation is in flight: the Save button must NOT light up during
  // that time (avoids flickering on→off on error), it only lights up when the FINAL state differs.
  const [selectValidatingCount, setSelectValidatingCount] = useState(0);
  const selectValidating = selectValidatingCount > 0;
  const [confirmQueue, setConfirmQueue] = useState<Agent[]>([]);
  const [selectSaving, setSelectSaving] = useState(false);
  const [focusName, setFocusName] = useState("");
  const [portfolio, setPortfolio] = useState<Portfolio>(
    () => snapshots[market]?.portfolio ?? EMPTY_PORTFOLIO,
  );
  const label = market === "spot" ? "Spot" : "Futures";
  const balance = portfolio.balance;
  const pnlToday = portfolio.pnlToday;
  const active = agents.filter((agent) => agent.enabled).length;
  // Latest rows for the 60s merge below without re-creating loadMarket.
  const agentsRef = useRef(agents);
  useEffect(() => {
    agentsRef.current = agents;
  }, [agents]);

  // The ONE poll behind both wallet cards ("Số dư khả dụng" and "PNL hôm nay"):
  // one narrow request every 3s feeds the two numbers together — no per-card timers.
  const loadPortfolio = useCallback(async () => {
    // A hidden tab keeps its last values instead of burning API quota.
    if (document.hidden) return;
    const next = await fetchPortfolio(market);
    if (!next) return;
    // Keep the agent rows the full payload painted: only the numbers move here.
    snapshots[market] = {
      agents: snapshots[market]?.agents ?? agentsRef.current,
      portfolio: next,
    };
    setPortfolio(next);
  }, [market]);

  useEffect(() => {
    void loadPortfolio();
    const id = setInterval(() => {
      void loadPortfolio();
    }, PORTFOLIO_POLL_MS);
    return () => clearInterval(id);
  }, [loadPortfolio]);

  // Agent rows + the performance-page snapshot, refreshed every minute. The full
  // /api/market payload stays on this cadence: it costs several DB passes and can
  // cost Binance reads, so it must NOT ride the 3s wallet-card poll above.
  const loadMarket = useCallback(async () => {
    // A hidden tab keeps its last values instead of burning API quota.
    if (document.hidden) return;
    const snapshot = await fetchMarketSnapshot(market);
    if (!snapshot) return;
    // /api/market carries no live mark price — that belongs to the 3s status
    // poll. Keep the last known price/PNL so the card never flashes "—".
    const merged = snapshot.agents.map((next) => {
      const previous = agentsRef.current.find((item) => item.id === next.id);
      if (!previous?.position || !next.position) return next;
      return {
        ...next,
        position: {
          ...next.position,
          markPrice:
            next.position.markPrice > 0
              ? next.position.markPrice
              : previous.position.markPrice,
        },
        ...(next.pnlText ? {} : { pnlText: previous.pnlText }),
      };
    });
    snapshots[market] = { ...snapshot, agents: merged };
    setPortfolio(snapshot.portfolio);
    setAgents(merged);
    prefetchOtherTab(market);
  }, [market]);

  useEffect(() => {
    void loadMarket();
    const id = setInterval(() => {
      void loadMarket();
    }, MARKET_POLL_MS);
    return () => clearInterval(id);
  }, [loadMarket]);

  // Order legs, live price and PNL of the card currently on screen, refreshed
  // every 3 seconds. Every other agent still gets its state and scan time (both
  // database reads) — only the focused card pays for the Binance calls.
  useEffect(() => {
    let cancelled = false;
    const tick = async () => {
      if (document.hidden || !focusName) return;
      try {
        const res = await fetch(
          `/api/agent-status?market=${market}&focus=${encodeURIComponent(focusName)}`,
          { headers: initDataHeader() },
        );
        if (cancelled || !res.ok || !isJsonResponse(res)) return;
        const json = (await res.json()) as { agents?: ApiAgentRow[] };
        if (!Array.isArray(json.agents)) return;
        const rows = new Map(
          json.agents.map((row) => [String(row.name ?? ""), row]),
        );
        setAgents((list) =>
          list.map((agent) => {
            const row = rows.get(agent.name);
            if (!row) return agent;
            const selected = new Set(
              list.filter((item) => item.enabled).map((item) => `${item.coin}USDT`),
            );
            const next = mapApiAgent(row, market, selected);
            // /api/market owns balance locks and permissions: never let this
            // payload wake an agent it has resting.
            const resting =
              next.state === "Đang quét" && agent.state === "Nghỉ ngơi";
            const focused = agent.name === focusName;
            // Leg labels (Filled / Not filled) are pure database reads — they
            // refresh on EVERY card each tick, so a fill shows up in ≤3s.
            const previous = agent.position;
            const position = next.position
              ? {
                  ...next.position,
                  // Only the focused row carries a live price; keep the last
                  // known one elsewhere instead of flashing "—" (NaN = unknown,
                  // never 0 — 0 would fake a −100% PnL in calcPnl).
                  markPrice:
                    next.position.markPrice > 0
                      ? next.position.markPrice
                      : (previous?.markPrice ?? Number.NaN),
                }
              : null;
            return {
              ...agent,
              state: resting ? agent.state : next.state,
              lastScan: next.lastScan,
              position,
              // Live PNL costs a Binance call: only the card on screen pays.
              ...(focused ? { pnlText: next.pnlText } : {}),
            };
          }),
        );
      } catch {
        /* keep the last snapshot */
      }
    };
    void tick();
    const id = setInterval(() => {
      void tick();
    }, 3_000);
    return () => {
      cancelled = true;
      clearInterval(id);
    };
  }, [market, focusName]);

  // The admin "Enable agent" count limits which toggles are usable in both tabs.
  // Reuse the settings loaded at app start so the limit is right on first paint.
  const [maxAgents, setMaxAgents] = useState<number | undefined>(() => {
    const count = getCachedSettings()?.agent_count;
    return Number.isInteger(count) ? (count as number) : undefined;
  });
  useEffect(() => {
    let cancelled = false;
    void prefetchSettings().then((json) => {
      if (!cancelled && Number.isInteger(json?.agent_count)) setMaxAgents(json!.agent_count as number);
    });
    return () => {
      cancelled = true;
    };
  }, []);

  // The quota chip counts against the agents the ADMIN activated — the same
  // `agent_count` ceiling `agentActivated()` uses for the three-way state — not the
  // whole roster. A 5-row payload with 2 activated agents reads "1/2", and the
  // numerator is clamped so a stale payload can never paint "5/2", let alone "6/5".
  // The sheet's «Đang chọn x/y» line renders the same `agentQuota()` pair.
  const quota = agentQuota(active, agents.length, maxAgents);

  // Agents past the activation limit are switched OFF, not merely disabled —
  // the "Select employees" list must never show them as running. Re-runs on every
  // refetch too, so a payload that still carries them gets corrected at once.
  useEffect(() => {
    if (maxAgents === undefined) return;
    setAgents((list) => {
      const next = list.map((agent, index) =>
        index < maxAgents! ? agent : { ...agent, enabled: false },
      );
      const changed = next.some((agent, index) => agent.enabled !== list[index]?.enabled);
      return changed ? next : list;
    });
  }, [maxAgents, agents]);

  const openSelect = () => {
    setSelectDraft(
      Object.fromEntries(
        agents
          .filter((_, index) => agentActivated(index, maxAgents))
          .map((agent) => [agent.id, agent.enabled]),
      ),
    );
    setSelectOpen(true);
  };

  const draftToggle = (id: string, enabled: boolean) => {
    const targetIndex = agents.findIndex((agent) => agent.id === id);
    if (targetIndex < 0 || !agentActivated(targetIndex, maxAgents)) return;
    const target = agents[targetIndex];
    // Turning off an agent that holds any live plan (`position` or Short/Long/Pending order)
    // asks BEFORE the switch moves: only "Turn off agent" flips it, "Cancel" leaves it on.
    if (!enabled && target && (Boolean(target.position) || ACTIVE_ORDER_STATES.has(target.state))) {
      setConfirmQueue([target]);
      return;
    }
    // Enabling an agent: flip IMMEDIATELY (optimistic) so the switch responds at once, then
    // check key/permission/config/missing capital — ONLY when the agent is not already saved as ON
    // (reverting an unsaved OFF draft back to its saved ON state must never be blocked).
    if (enabled) {
      const nextDraft = { ...selectDraft, [id]: true };
      setSelectDraft(nextDraft);
      if (target?.enabled) return;
      const symbols = agents
        .filter(
          (agent, index) =>
            agentActivated(index, maxAgents) && (nextDraft[agent.id] ?? agent.enabled),
        )
        .map((agent) => `${agent.coin}USDT`);
      const revert = () => setSelectDraft((current) => ({ ...current, [id]: false }));
      setSelectValidatingCount((n) => n + 1);
      void (async () => {
        try {
          const res = await fetch("/api/market-agents", {
            method: "POST",
            headers: { "Content-Type": "application/json", ...initDataHeader() },
            body: JSON.stringify({ market, symbols, dry_run: true }),
          });
          const payload = await res.json().catch(() => ({}));
          if (!res.ok || payload.error) {
            revert();
            toast.error(serverErrorMessage(payload, "Không bật được agent lúc này."));
          }
        } catch {
          revert();
          toast.error("Không kết nối được máy chủ.");
        } finally {
          setSelectValidatingCount((n) => Math.max(0, n - 1));
        }
      })();
      return;
    }
    setSelectDraft((draft) => ({ ...draft, [id]: enabled }));
  };

  const applyDraft = async (draft: Record<string, boolean>) => {
    const previous = agents;
    const next = agents.map((agent, index) => {
      if (!agentActivated(index, maxAgents)) return { ...agent, enabled: false };
      return agent.id in draft ? { ...agent, enabled: draft[agent.id] ?? agent.enabled } : agent;
    });
    setSelectSaving(true);
    setAgents(next); // optimistic — rolled back when the server rejects

    try {
      const res = await fetch("/api/market-agents", {
        method: "POST",
        headers: { "Content-Type": "application/json", ...initDataHeader() },
        body: JSON.stringify({
          market,
          symbols: next
            .filter((agent, index) => agentActivated(index, maxAgents) && agent.enabled)
            .map((agent) => `${agent.coin}USDT`),
        }),
      });
      const payload = await res.json().catch(() => ({}));
      if (!res.ok || payload.error) {
        setAgents(previous);
        toast.error(serverErrorMessage(payload, "Không đổi được trạng thái agent."));
        return;
      }
      const changed = next.filter(
        (agent) =>
          draft[agent.id] !== previous.find((item) => item.id === agent.id)?.enabled,
      );
      setSelectOpen(false);
      toast.success(
        changed.length
          ? `Đã cập nhật: ${changed.map((agent) => agent.name).join(", ")}`
          : "Không có thay đổi",
      );
      await loadMarket();
    } catch {
      setAgents(previous);
      toast.error("Không kết nối được máy chủ.");
    } finally {
      setSelectSaving(false);
    }
  };

  const commitSelect = () => {
    const turningOn = agents.filter((agent) => !agent.enabled && selectDraft[agent.id]);
    const notConfigured = turningOn.find((agent) => agent.configured === false);
    if (notConfigured) {
      toast.error(
        `Agent ${notConfigured.name} chưa cấu hình đủ. Vào Thay đổi để nhập đủ trước khi bật.`,
      );
      return;
    }
    void applyDraft(selectDraft);
  };

  const confirmTarget = confirmQueue[0] ?? null;

  // Agreement is what switches the agent off; cancelling leaves it on.
  const confirmOff = () => {
    const [first, ...rest] = confirmQueue;
    setConfirmQueue(rest);
    if (first) setSelectDraft((draft) => ({ ...draft, [first.id]: false }));
  };

  const cancelConfirm = () => setConfirmQueue([]);

  const openConfig = (id: string) => {
    // Admin-locked cards have their Change button disabled; this guard keeps
    // any other path (keyboard, future callers) from opening the drawer anyway.
    const index = agents.findIndex((agent) => agent.id === id);
    if (maxAgents !== undefined && index >= maxAgents) {
      toast.error("Agent chưa được kích hoạt.");
      return;
    }
    setEditId(id);
  };

  const saveConfig = (id: string, config: AgentConfig) => {
    // The backend just accepted a complete config — mark it so Select employees
    // does not keep reporting "not configured" until the next 60s refresh.
    const next = agents.map((agent) =>
      agent.id === id ? { ...agent, ...config, configured: true } : agent,
    );
    setAgents(next);
    if (snapshots[market]) snapshots[market] = { ...snapshots[market], agents: next };
    setEditId(null);
  };

  return (
    <AppShell
      header={
        <TabHeader
          tab={market}
          title={
            <>
              <span className="text-gradient-brand">{label}</span> Agent
            </>
          }
          description={
            <>
              <span className="num font-semibold text-foreground">{active}</span> nhân viên đã
              chấm công.
            </>
          }
          trailing={
            <span
              className={cn(
                "inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-full border px-2 py-1 text-[10px] font-semibold min-[380px]:px-2.5 min-[380px]:text-xs",
                // The chip stays a plain outlined pill in both states — only the glyph/glyph
                // colour inside it carries "running" vs "paused". Tinting the whole pill made
                // the two states read as the same chip on the light page.
                active
                  ? "border-success/45 bg-card text-success"
                  : "border-border-strong bg-card text-muted-foreground",
              )}
            >
              {/* Same Power badge as a single agent, as a flex child (no avatar overlay),
                  so `placement="inline"`; the chip sits on the page background. */}
              <AgentStateBadge
                state={active ? "on" : "off"}
                surface="background"
                size="sm"
                placement="inline"
              />
              {active ? "Hoạt động" : "Tạm dừng"}
            </span>
          }
        />
      }
    >
      <PortfolioCard
        balance={balance}
        pnlToday={pnlToday}
        onOpenDetails={() => navigate({ to: "/hieu-suat", search: { market } })}
      />

      <section className="mt-6">
        <div className="mb-3 flex items-center justify-between gap-3">
          <h2 className="whitespace-nowrap text-sm font-bold min-[380px]:text-base">
            Nhân viên giao dịch
          </h2>
          <Button
            variant="surface"
            size="sm"
            className="h-8 shrink-0 gap-1.5 rounded-lg px-2.5 text-xs shadow-none"
            onClick={openSelect}
          >
            <Users className="size-3.5 text-primary-ink" />
            Chọn nhân viên
            <span className="num rounded bg-muted px-1.5 py-0.5 text-[10px] text-muted-foreground">
              {quota.active}/{quota.total}
            </span>
          </Button>
        </div>
        <AgentSlider
          agents={agents}
          market={market}
          onEdit={openConfig}
          onFocusChange={(agent) => setFocusName(agent.name)}
          {...(maxAgents !== undefined ? { maxAgents } : {})}
        />
      </section>

      <ConfigDrawer
        agent={agents.find((agent) => agent.id === editId) ?? null}
        market={market}
        balance={balance}
        // Only admin-activated agents own coins; locked agents are unassigned.
        otherAgents={agents
          .filter((agent, index) => agentActivated(index, maxAgents) && agent.id !== editId)
          .map((agent) => ({ name: agent.name, coin: agent.coin }))}
        onOpenChange={(open) => !open && setEditId(null)}
        onSave={saveConfig}
      />

      <AgentSelectSheet
        agents={agents}
        draft={selectDraft}
        open={selectOpen}
        dirty={
          !selectValidating &&
          Object.keys(selectDraft).some(
            (id) => selectDraft[id] !== agents.find((a) => a.id === id)?.enabled,
          )
        }
        saving={selectSaving}
        onOpenChange={setSelectOpen}
        onToggle={draftToggle}
        onSave={commitSelect}
        {...(maxAgents !== undefined ? { maxAgents } : {})}
      />

      {confirmTarget && (
        <TelegramSheet
          title="Tắt agent?"
          description={`Bạn có muốn tắt ${confirmTarget.name} không?`}
          ariaLabel={`Xác nhận tắt ${confirmTarget.name}`}
          onClose={cancelConfirm}
          footer={
            <>
              <Button variant="surface" size="xl" onClick={cancelConfirm}>
                Huỷ
              </Button>
              <Button
                variant="default"
                size="xl"
                className="bg-short font-bold text-destructive-foreground hover:bg-short/80"
                onClick={confirmOff}
              >
                <Power />
                Tắt agent
              </Button>
            </>
          }
        >
          <div className="rounded-xl border border-short/20 bg-short/[0.06] p-4">
            <p className="text-sm font-bold">{confirmTarget.name}</p>
            <p className="num mt-1 text-xs text-muted-foreground">
              Trạng thái: {confirmTarget.state}
            </p>
            <p className="mt-3 text-sm leading-relaxed text-muted-foreground">
              Agent đang giữ lệnh. Tắt bây giờ thì bot ngừng theo dõi lệnh của agent này.
            </p>
          </div>
        </TelegramSheet>
      )}
    </AppShell>
  );
}

import { Check } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { Slider } from "@/components/ui/slider";
import { TelegramSheet } from "@/components/futures/TelegramSheet";
import { cn } from "@/lib/utils";
import { fetchCapitalPreview, initDataHeader, isJsonResponse } from "@/lib/api";
import { serverErrorMessage } from "@/lib/serverMessage";
import {
  normalizeCoin,
  validateAgentConfig,
  type Agent,
  type AgentConfig,
  type CapitalPreview,
  type SpotMode,
} from "@/lib/futures";

interface Props {
  agent: Agent | null;
  market: "futures" | "spot";
  /** Live wallet balance in USDT; null when the bot could not read it. */
  balance: number | null;
  /**
   * Other agents in the tab — used ONLY to report a DUPLICATE coin. Their capital is not
   * summed here any more: the server returns the whole tab's total (`need`) from
   * `GET /api/capital-preview`, so Futures and Spot share one authoritative number.
   */
  otherAgents?: {
    name: string;
    coin: string;
  }[];
  onOpenChange: (open: boolean) => void;
  onSave: (id: string, config: AgentConfig) => void;
}

const LEVERAGE_PRESETS = [5, 10, 20, 50];
const VOLUME_PRESETS = [25, 50, 100, 200];
/**
 * Debounce of the server preview: the drawer asks the backend after the user stops
 * typing/sliding for this long (one request per settled value, never per keystroke).
 */
export const CAPITAL_PREVIEW_DEBOUNCE_MS = 300;
/**
 * Shown under "Khối lượng mỗi lệnh" when `GET /api/capital-preview` cannot answer.
 * The drawer must never fall back to its own arithmetic (that is what under-stated the
 * money a losing position still needs) and it must never silently allow the save either:
 * an unverified candidate is a BLOCKED save, with the reason printed where the wallet
 * error lives.
 */
export const CAPITAL_PREVIEW_FAILED_MESSAGE =
  "Không kiểm tra được vốn lúc này — chưa thể lưu, vui lòng thử lại.";
/**
 * A15 — the wallet (or the server's verdict) could not be read. The drawer must fail CLOSED,
 * exactly like `api.server.CAPITAL_BALANCE_UNREADABLE_REASON` / `_capital_preview_verdict`:
 * an unverified candidate is a BLOCKED save, never "no red line, Save enabled".
 */
export const CAPITAL_BALANCE_UNREADABLE_MESSAGE =
  "Không đọc được số dư — chưa thể kiểm tra vốn, thử lại sau.";
/**
 * A16 — shown under "Tổng vốn yêu cầu" while the answer for the CURRENT candidate is still on
 * its way (the debounce or the request). The last server number stays visible, but the field
 * says out loud that it does not describe this form yet.
 */
export const CAPITAL_PREVIEW_PENDING_TEXT = "đang tính…";
/**
 * A17 — a wallet move smaller than one cent cannot change the verdict, so it must not cost a
 * request (the 3 s poll re-hands the same balance many times per typing session).
 */
export const CAPITAL_PREVIEW_BALANCE_EPSILON = 0.01;

/** True when `next` is the same comparison base as `current` (A17, ± one cent). */
function sameBalanceBase(current: number | null, next: number | null): boolean {
  if (current == null || next == null) return current == null && next == null;
  // One CENT is the smallest amount this module prints, so a move smaller than that cannot
  // change the verdict. Compared in milli-cents: `Math.round(x * 100)` would turn a 0.005
  // drift into a whole cent (float noise) and fire a request that cannot answer differently.
  return Math.round(Math.abs(current - next) * 1000) < 10;
}
// "Chế độ" — Spot only. `long` is today's behaviour, so it is the default.
const SPOT_MODE_PRESETS: { value: SpotMode; label: string }[] = [
  { value: "short", label: "Ngắn hạn" },
  { value: "long", label: "Dài hạn" },
];
const DEFAULT_SPOT_MODE: SpotMode = "long";

/** One candidate config the preview endpoint is asked about. */
interface PreviewCandidate {
  market: "futures" | "spot";
  agent: string;
  symbol: string;
  qty: number;
  leverage: number;
  mode?: SpotMode;
}

/**
 * Identity of a candidate: a verdict is only shown while it still describes the form.
 * Spot is scored at x1 (`_capital_leverage`), so its leverage is not part of the key.
 */
function candidateKey(candidate: PreviewCandidate): string {
  const leverage = candidate.market === "spot" ? 1 : candidate.leverage;
  return [
    candidate.market,
    candidate.agent,
    candidate.symbol,
    candidate.qty,
    leverage,
    candidate.mode ?? "",
  ].join("|");
}

/** The server's answer for one candidate (`data === null` → it could not answer). */
interface PreviewVerdict {
  key: string;
  data: CapitalPreview | null;
}

// Valid symbol list per market — loaded1 time per session, cached at module level
// to validate the coin AS YOU TYPE instead of waiting for Save.
const symbolCache: Record<string, string[]> = {};

async function loadSymbols(market: string): Promise<string[]> {
  if (symbolCache[market]?.length) return symbolCache[market];
  try {
    const res = await fetch(`/api/symbols?market=${market}`, {
      headers: initDataHeader(),
    });
    if (!res.ok) return [];
    const json = (await res.json()) as { symbols?: string[] };
    const list = Array.isArray(json.symbols) ? json.symbols : [];
    if (list.length) symbolCache[market] = list;
    return list;
  } catch {
    return [];
  }
}

export function ConfigDrawer({
  agent,
  market,
  balance,
  otherAgents,
  onOpenChange,
  onSave,
}: Props) {
  const [cfg, setCfg] = useState<AgentConfig | null>(null);
  const [volumeText, setVolumeText] = useState("");
  const [saving, setSaving] = useState(false);
  const [serverError, setServerError] = useState<string | undefined>(undefined);
  // Server error about the coin (duplicate with another agent) shown inline under the Coin field,
  // in the same format as a Volume error, cleared as soon as the user edits the coin.
  const [coinServerError, setCoinServerError] = useState("");
  // TOTAL CAPITAL error (checked against the other enabled agents) inline under the Volume field.
  const [volumeServerError, setVolumeServerError] = useState("");
  // Snapshot taken when the drawer opens: the Save button only lights up when the form DIFFERS from the saved state.
  const [baseline, setBaseline] = useState("");
  // Valid symbol list used to flag "not a pair" as you type (null = not loaded yet).
  const [knownSymbols, setKnownSymbols] = useState<Set<string> | null>(null);
  // SERVER score of the CANDIDATE config (required / reserved / need / per-coin parts).
  // `null` while it has not answered yet or when the config is invalid — the drawer then
  // shows no capital verdict instead of guessing one. `data === null` = the endpoint could
  // not answer for a scoreable candidate (request failure) → the save is blocked.
  const [verdict, setVerdict] = useState<PreviewVerdict | null>(null);
  // Ordering guard: a slow answer for an older candidate must never overwrite the
  // numbers of the config the user is looking at now.
  const previewSeq = useRef(0);
  // The request currently on its way. A newer keystroke aborts it so the LAST value wins
  // and only one preview is ever in flight (no queue, nothing cached).
  const previewAbort = useRef<AbortController | null>(null);
  // A17 — the wallet the preview is KEYED on. The 3 s poll hands over the same balance (and
  // drifts by fractions of a cent) many times per typing session; a move under one cent cannot
  // change the verdict, so it must not cost a request.
  const [previewBalance, setPreviewBalance] = useState<number | null>(balance);
  useEffect(() => {
    setPreviewBalance((current) => (sameBalanceBase(current, balance) ? current : balance));
  }, [balance]);

  const agentId = agent?.id ?? null;
  const agentName = agent?.name ?? "";
  useEffect(() => {
    if (!agent) return;
    const { coin, leverage, volume, tpRatio } = agent;
    // "Chế độ" exists on Spot only: Futures has no mode, so its config keeps the
    // exact same 4 fields (and the same dirty-state snapshot) as before.
    const mode: SpotMode | undefined =
      market === "spot" ? (agent.mode ?? DEFAULT_SPOT_MODE) : undefined;
    setCfg({ coin, leverage, volume, tpRatio, ...(mode ? { mode } : {}) });
    setVolumeText(String(volume));
    setBaseline(
      JSON.stringify({
        coin: normalizeCoin(coin),
        leverage,
        volume: Number(volume),
        tpRatio,
        ...(mode ? { mode } : {}),
      }),
    );
    setServerError(undefined);
    setCoinServerError("");
    setVolumeServerError("");
    // Switching cards: an answer still on its way describes the PREVIOUS agent — cancel it
    // and move the ordering counter on so it can never paint a number here.
    previewAbort.current?.abort();
    previewAbort.current = null;
    previewSeq.current += 1;
    setVerdict(null);
    setSaving(false);
    let alive = true;
    loadSymbols(market).then((list) => {
      if (alive && list.length) setKnownSymbols(new Set(list));
    });
    return () => {
      alive = false;
    };
    // Keyed on the id (null while closed), NOT on the object: the 3s status
    // poll hands over a new agent object every tick and must never wipe what
    // the user is typing. Switching card or reopening re-initialises.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [agentId]);

  /**
   * Ask the backend to score ONE candidate (`GET /api/capital-preview`).
   *
   * The endpoint runs `core.analyze.capital_save_plan` — the very function the save gate
   * (`POST /api/agent-settings`) runs — so this returns the number the save would compare,
   * never a client-side re-derivation. `null` = the server could not answer; the caller
   * decides (the debounced effect paints the failure, `handleSave` blocks on it).
   */
  const requestPreview = useCallback(
    async (candidate: PreviewCandidate): Promise<CapitalPreview | null> => {
      // LAST VALUE WINS: the request still on its way is cancelled before the new one
      // starts, so a slow answer for "1" can never land after the user typed "200". No
      // response is cached and no request is skipped because another one is in flight.
      previewAbort.current?.abort();
      const controller = new AbortController();
      previewAbort.current = controller;
      const key = candidateKey(candidate);
      const seq = ++previewSeq.current;
      const data = await fetchCapitalPreview({
        market: candidate.market,
        agent: candidate.agent,
        symbol: candidate.symbol,
        qty: candidate.qty,
        leverage: candidate.leverage,
        ...(candidate.mode ? { mode: candidate.mode } : {}),
        signal: controller.signal,
      });
      // A cancelled or superseded answer is dropped: the request that owns the form now is
      // the one that paints, and an abort must never look like a server failure.
      if (controller.signal.aborted || previewSeq.current !== seq) return data;
      if (previewAbort.current === controller) previewAbort.current = null;
      setVerdict({ key, data });
      return data;
    },
    [],
  );

  // Leaving the drawer must not leave a request (and a state update) behind.
  useEffect(() => () => previewAbort.current?.abort(), []);

  /**
   * THE capital check. The candidate config (coin / volume / leverage, plus "Chế độ" on
   * Spot) is scored by the BACKEND and the drawer only prints what comes back. No client
   * formula, no `agent.volume` estimate: a position at a LOSS holds `equity < volume`, so
   * an estimate here under-stated the shortfall and let an unaffordable change through.
   *
   * Re-runs on EVERY edit of the candidate — each settled keystroke, the leverage slider /
   * presets, "Chế độ", the coin, switching market and a wallet balance that really moved
   * (≥ `CAPITAL_PREVIEW_BALANCE_EPSILON`, A17) — debounced by
   * `CAPITAL_PREVIEW_DEBOUNCE_MS`, cancelling the previous request.
   */
  useEffect(() => {
    if (!agentId || !cfg) return;
    const symbol = normalizeCoin(cfg.coin);
    const candidateVolume = Number(volumeText);
    if (!symbol || !Number.isFinite(candidateVolume) || candidateVolume <= 0) {
      // Nothing scoreable (empty coin / cleared volume / a half-typed "1,"): ask the server
      // NOTHING, keep the last number on screen and paint no capital verdict at all — the
      // local field errors cover this state.
      previewAbort.current?.abort();
      previewAbort.current = null;
      return;
    }
    const candidate: PreviewCandidate = {
      market,
      agent: agentName,
      symbol,
      qty: candidateVolume,
      leverage: cfg.leverage,
      ...(market === "spot" ? { mode: cfg.mode ?? DEFAULT_SPOT_MODE } : {}),
    };
    const timer = setTimeout(() => {
      void requestPreview(candidate);
    }, CAPITAL_PREVIEW_DEBOUNCE_MS);
    return () => clearTimeout(timer);
    // Keyed on the CANDIDATE values only (plus the wallet the server compares against): a
    // new agent object from the 3s poll must not re-trigger the request, while every edit
    // to coin/volume/leverage/mode — and every wallet that really moved (A17: `previewBalance`
    // ignores a drift under one cent) — must.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    agentId,
    agentName,
    cfg?.coin,
    volumeText,
    cfg?.leverage,
    cfg?.mode,
    market,
    previewBalance,
    requestPreview,
  ]);

  const set = <K extends keyof AgentConfig>(key: K, value: AgentConfig[K]) => {
    if (key === "volume") setVolumeText(String(value));
    // Editing the coin clears the old duplicate error — do not leave a stale red line.
    if (key === "coin") setCoinServerError("");
    // Volume OR leverage (Futures) changes the required capital, so the previous
    // total-capital error is stale. The server preview below re-evaluates the candidate
    // config on its own (debounced) — no Save press needed.
    if (key === "volume" || key === "leverage") setVolumeServerError("");
    setCfg((current) => (current ? { ...current, [key]: value } : current));
  };

  const handleClose = useCallback(() => {
    // Dismiss the keyboard before unmounting the focused input in Telegram's WebView.
    if (document.activeElement instanceof HTMLElement) document.activeElement.blur();
    onOpenChange(false);
  }, [onOpenChange]);

  if (!agent || !cfg) return null;

  const normalized = { ...cfg, coin: normalizeCoin(cfg.coin), volume: Number(volumeText) };
  const dirty = JSON.stringify(normalized) !== baseline;
  const errors = validateAgentConfig(normalized, market);
  // ── Capital: SERVER numbers only ────────────────────────────────────────────
  // The candidate the preview must describe (exactly what Save will post, Spot leverage 0).
  const candidate: PreviewCandidate = {
    market,
    agent: agentName,
    symbol: normalized.coin,
    qty: normalized.volume,
    leverage: cfg.leverage,
    ...(market === "spot" ? { mode: normalized.mode ?? DEFAULT_SPOT_MODE } : {}),
  };
  // A verdict only COUNTS while it still describes the form on screen (`scored`).
  const scored =
    verdict != null && verdict.key === candidateKey(candidate) ? verdict : null;
  // The SERVER's answer for the candidate the user is looking at RIGHT NOW.
  const answer = scored?.data ?? null;
  // …and the last number the server produced for ANY candidate. It is what the field paints
  // while the next answer is on its way (a pending request must never flash empty) and it is
  // ALWAYS flagged as pending (A16), so it can never pass for this form's verdict: the red
  // line, the wallet comparison and the save gate read `answer` only.
  const shown = answer ?? verdict?.data ?? null;
  // `scored` without data = the endpoint could not answer for a scoreable candidate.
  const previewFailed = scored != null && scored.data == null;
  // A candidate the effect will really ask about (empty coin / cleared volume never leaves).
  const scoreable =
    Boolean(normalized.coin) && Number.isFinite(normalized.volume) && normalized.volume > 0;
  // A16 — the answer on screen does not describe the form yet (debounce or request in flight).
  const previewPending = scoreable && !previewFailed && scored == null;
  // "Tổng vốn yêu cầu" = the CANDIDATE's own requirement. NEVER `agent.capital.required`
  // (that is the STORED config's answer — another candidate), so an unanswered preview paints
  // "—" instead of a number the save would not compare (A16).
  const required = shown ? shown.required : null;
  // The wallet comparison uses the CANDIDATE total the save would compare
  // (`need` = every enabled agent's uncovered part, fee + step included) and the balance the
  // poll hands over. The server's own read is used ONLY from THIS candidate's answer — a
  // previous verdict's balance belongs to another candidate and must never stand in (A16).
  const wallet = balance ?? answer?.balance ?? null;
  // A15 — an UNKNOWN wallet is a blocked save, exactly like `_capital_preview_verdict`: the
  // server refuses to call a config affordable when it could not read the money, and so must
  // the drawer (it used to paint no red line at all and leave Save enabled).
  const walletUnknown = answer != null && wallet == null;
  const capitalShort = answer != null && wallet != null && answer.need > wallet + 1e-9;
  if (capitalShort && !errors.volume && answer?.message) {
    // Verbatim: the sentence the save would reject with (same formatter, server-side).
    errors.volume = answer.message;
  } else if (previewFailed && !errors.volume) {
    // The endpoint could not be read: block with a clear reason instead of allowing the
    // save on an unverified candidate (fail-closed, exactly like the server's own gate).
    errors.volume = CAPITAL_PREVIEW_FAILED_MESSAGE;
  } else if (walletUnknown && !errors.volume) {
    // Same sentence as `api.server.CAPITAL_BALANCE_UNREADABLE_REASON` — fail closed.
    errors.volume = CAPITAL_BALANCE_UNREADABLE_MESSAGE;
  }
  // Duplicate coin with another agent → reported AS YOU TYPE, in the same place as the Volume error.
  const duplicate = otherAgents?.find(
    (item) => item.coin === normalized.coin && item.coin !== agent.coin,
  );
  if (duplicate) {
    errors.coin =
      `${normalized.coin} đã được agent ${duplicate.name} trong tab này sử dụng — ` +
      "mỗi coin chỉ được gán cho1 agent.";
  } else if (
    knownSymbols &&
    !knownSymbols.has(`${normalized.coin}USDT`) &&
    !(market === "futures" && knownSymbols.has(`1000${normalized.coin}USDT`))
  ) {
    // The exchange list is BTCUSDT (or 1000SHIBUSDT on Futures) while the input field is "BTC" / "SHIB".
    // Reported IMMEDIATELY for any wrong string, even 1 character ("L" → LUSDT does not exist).
    errors.coin = `${normalized.coin} không phải cặp USDT hợp lệ trên ${market.toUpperCase()}.`;
  }
  const isValid = Object.keys(errors).length === 0;

  const handleSave = async () => {
    if (!isValid || saving) return;
    if (document.activeElement instanceof HTMLElement) document.activeElement.blur();
    setSaving(true);
    setServerError(undefined);
    try {
      // Never post an UNVERIFIED candidate. The debounced preview normally already holds
      // the answer for this exact config; if it does not (the user pressed Save inside the
      // debounce window, the candidate is still pending, or the last attempt failed) the
      // drawer asks the SAME endpoint one more time — a failure blocks the save instead of
      // silently allowing it. Only the answer for THIS candidate counts: `shown` may be the
      // figure of an earlier one and must never let a save through.
      const checked = answer ?? (await requestPreview(candidate));
      if (!checked) {
        setVolumeServerError(CAPITAL_PREVIEW_FAILED_MESSAGE);
        return;
      }
      const walletNow = balance ?? checked.balance ?? null;
      if (walletNow == null) {
        // A15 — an unreadable wallet is never "affordable": the server's gate would refuse the
        // same candidate with this exact sentence, so the drawer refuses it here too.
        setVolumeServerError(CAPITAL_BALANCE_UNREADABLE_MESSAGE);
        return;
      }
      if (checked.need > walletNow + 1e-9) {
        // The server's own sentence, in the server's own place (under the Volume field).
        setVolumeServerError(checked.message);
        return;
      }
      const res = await fetch("/api/agent-settings", {
        method: "POST",
        headers: { "Content-Type": "application/json", ...initDataHeader() },
        body: JSON.stringify({
          market,
          agent: agent.name,
          symbol: normalized.coin,
          // Spot has no leverage — always send 0 so the row stays unleveraged.
          leverage: market === "spot" ? 0 : normalized.leverage,
          qty: normalized.volume,
          // Spot-only "Chế độ"; the backend stores it on the agent's settings row.
          ...(market === "spot" ? { mode: normalized.mode ?? DEFAULT_SPOT_MODE } : {}),
        }),
      });
      if (!isJsonResponse(res)) {
        setServerError("Không nhận được phản hồi từ máy chủ.");
        return;
      }
      const payload = (await res.json()) as { error?: string | null; symbol?: string | null };
      if (!res.ok || payload.error) {
        // Sanitized first: the drawer decides WHERE the message goes by matching
        // text, so an internal/stack-trace payload must never reach either slot.
        const message = serverErrorMessage(payload, "Không lưu được cấu hình.");
        const lower = message.toLowerCase();
        if (message.includes("Tổng vốn") || message.includes("Cần ít nhất")) {
          // Capital error → inline under the Volume field (the same place as the current wallet error).
          setVolumeServerError(message);
        } else if (
          message.includes("đã được agent") ||
          message.includes("mỗi coin chỉ được gán") ||
          lower.includes("coin") ||
          message.includes(normalized.coin)
        ) {
          // An error about the coin → inline under the Coin field, not in the header.
          setCoinServerError(message);
        } else {
          setServerError(message);
        }
        return;
      }
      const savedCoin = payload.symbol
        ? normalizeCoin(String(payload.symbol))
        : normalized.coin;
      onSave(agent.id, { ...normalized, coin: savedCoin || normalized.coin });
      toast.success("Đã lưu cấu hình agent");
    } catch {
      setServerError("Không kết nối được máy chủ.");
    } finally {
      setSaving(false);
    }
  };

  return (
    <TelegramSheet
      title={`Cấu hình ${agent.name}`}
      description="Thay đổi sẽ áp dụng cho lệnh tiếp theo."
      notice={serverError}
      ariaLabel={`Cấu hình ${agent.name}`}
      onClose={handleClose}
      tall
      footer={
        <>
          <Button variant="surface" size="xl" onClick={handleClose}>
            Huỷ
          </Button>
          <Button
            variant="default"
            className="bg-primary font-bold text-primary-foreground hover:bg-primary/90 disabled:opacity-40"
            size="xl"
            disabled={!isValid || saving || !dirty}
            onClick={() => {
              void handleSave();
            }}
          >
            <Check />
            {saving ? "Đang lưu…" : "Lưu thay đổi"}
          </Button>
        </>
      }
    >
      <div className="space-y-6 pt-1">
          <Field
            label="Tiền điện tử"
            error={errors.coin || coinServerError}
            errorId="coin-error"
          >
            <input
              type="text"
              inputMode="text"
              autoCapitalize="off"
              autoCorrect="off"
              autoComplete="off"
              spellCheck={false}
              maxLength={10}
              placeholder="Nhập coin bạn muốn, ví dụ DOGE"
              aria-label="Nhập coin"
              aria-invalid={!!(errors.coin || coinServerError)}
              aria-describedby={errors.coin || coinServerError ? "coin-error" : undefined}
              value={cfg.coin}
              onChange={(event) => set("coin", event.target.value)}
              className={cn(
                "num h-11 w-full rounded-xl border border-input bg-surface px-3 text-base font-semibold outline-none placeholder:font-sans placeholder:text-sm placeholder:font-medium placeholder:text-subtle-foreground focus:border-primary/60",
                (errors.coin || coinServerError) &&
                  "border-destructive/60 focus:border-destructive",
              )}
            />
          </Field>

          <Field
            label="Khối lượng mỗi lệnh"
            error={errors.volume || volumeServerError}
            errorId="volume-error"
          >
            <div
              className={cn(
                "flex h-11 items-center rounded-xl border border-input bg-surface px-3 focus-within:border-primary/60",
                (errors.volume || volumeServerError) &&
                  "border-destructive/60 focus-within:border-destructive",
              )}
            >
              <input
                type="number"
                inputMode="decimal"
                min={1}
                aria-label="Khối lượng mỗi lệnh"
                aria-invalid={!!(errors.volume || volumeServerError)}
                aria-describedby={errors.volume || volumeServerError ? "volume-error" : undefined}
                value={volumeText}
                onChange={(event) => setVolumeText(event.target.value)}
                className="num w-full bg-transparent text-base font-semibold outline-none"
              />
              <span className="text-xs font-semibold text-muted-foreground">USDT</span>
            </div>
            <div className="mt-2 grid grid-cols-4 gap-2">
              {VOLUME_PRESETS.map((volume) => (
                <Chip
                  key={volume}
                  active={normalized.volume === volume}
                  onClick={() => set("volume", volume)}
                >
                  {volume}
                </Chip>
              ))}
            </div>
          </Field>

          {/* Spot only — "Chế độ" sits directly under the volume section. Two presets
              stretch over the SAME row width as the four volume presets above:
              identical wrapper (mt-2 grid gap-2) with 2 columns instead of 4. */}
          {market === "spot" && (
            <Field label="Chế độ">
              <div
                data-testid="spot-mode-grid"
                className="mt-2 grid grid-cols-2 gap-2"
              >
                {SPOT_MODE_PRESETS.map((preset) => (
                  <Chip
                    key={preset.value}
                    active={(cfg.mode ?? DEFAULT_SPOT_MODE) === preset.value}
                    onClick={() => set("mode", preset.value)}
                    numeric={false}
                  >
                    {preset.label}
                  </Chip>
                ))}
              </div>
            </Field>
          )}

          {/* Spot is unleveraged — the whole leverage block only exists on Futures. */}
          {market === "futures" && (
            <Field
              label="Đòn bẩy"
              value={`x${cfg.leverage}`}
              error={errors.leverage}
              errorId="leverage-error"
            >
              <SliderTrack>
              <Slider
                min={1}
                max={50}
                step={1}
                value={[cfg.leverage]}
                onValueChange={([value]) => set("leverage", value ?? cfg.leverage)}
                aria-invalid={!!errors.leverage}
                aria-describedby={errors.leverage ? "leverage-error" : undefined}
              />
              </SliderTrack>
              <div className="mt-2 grid grid-cols-4 gap-2">
                {LEVERAGE_PRESETS.map((leverage) => (
                  <Chip
                    key={leverage}
                    active={cfg.leverage === leverage}
                    onClick={() => set("leverage", leverage)}
                  >
                    x{leverage}
                  </Chip>
                ))}
              </div>
            </Field>
          )}

          {/* The "Tỷ trọng TP1" slider is gone: the model now picks, per plan, whether the
              whole position exits at TP1 or at TP2 (`muc_tieu_chot`). The user configures only
              coin, volume, leverage (Futures) and mode (Spot). */}

          {/* The number itself is the SERVER's `required` for this agent's candidate
              config (no local `qty × 1.4`, and never the STORED config's answer). "—" while
              no answer exists; while the current candidate is still being scored the last
              answer stays visible with an explicit "đang tính…" state (A16). */}
          <Field label="Tổng vốn yêu cầu">
            <div
              className={cn(
                "flex h-11 items-center rounded-xl border border-input bg-muted/40 px-3 opacity-70",
                capitalShort && "border-destructive/60",
              )}
            >
              <input
                type="text"
                value={required == null ? "—" : required.toFixed(2)}
                disabled
                aria-label="Tổng vốn yêu cầu"
                aria-busy={previewPending}
                aria-describedby={serverError ? "save-error" : undefined}
                className="num w-full bg-transparent text-base font-semibold outline-none disabled:cursor-not-allowed"
              />
              <span className="text-xs font-semibold text-muted-foreground">USDT</span>
            </div>
            {previewPending && (
              <p
                id="capital-pending"
                aria-live="polite"
                className="num mt-2 text-[11px] leading-4 text-subtle-foreground"
              >
                {CAPITAL_PREVIEW_PENDING_TEXT}
              </p>
            )}
          </Field>
      </div>
    </TelegramSheet>
  );
}

function Field({
  label,
  value,
  error,
  errorId,
  children,
}: {
  label: string;
  value?: string;
  error?: string | undefined;
  errorId?: string | undefined;
  children: React.ReactNode;
}) {
  return (
    <div>
      <div className="mb-2 flex h-5 items-center justify-between">
        <span className="text-sm font-semibold">{label}</span>
        {value && <span className="num text-sm font-semibold text-primary-ink">{value}</span>}
      </div>
      {children}
      {error && (
        <p id={errorId} className="mt-2 text-xs font-semibold text-destructive">
          {error}
        </p>
      )}
    </div>
  );
}

/** Gives sliders the same 44px row height as text inputs so every field lines up. */
function SliderTrack({ children }: { children: React.ReactNode }) {
  return <div className="flex h-11 items-center px-1">{children}</div>;
}

function Chip({
  active,
  onClick,
  children,
  numeric = true,
}: {
  active: boolean;
  onClick: () => void;
  children: React.ReactNode;
  /** Presets showing a NUMBER use the mono/tabular `.num` face; text presets ("Ngắn hạn") do not. */
  numeric?: boolean;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      aria-pressed={active}
      className={cn(
        "h-9 rounded-lg border text-sm font-semibold",
        numeric && "num",
        active
          ? "border-primary/60 bg-primary/15 text-primary-ink"
          : "border-border bg-surface text-muted-foreground",
      )}
    >
      {children}
    </button>
  );
}

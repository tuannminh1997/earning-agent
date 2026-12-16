import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { CalendarClock, Send, Zap } from "lucide-react";
import { AppShell } from "@/components/futures/AppShell";
import { TabHeader } from "@/components/futures/TabHeader";
import { Button } from "@/components/ui/button";
import botAvatar from "@/assets/teopard-bot-avatar.jpg";
import { cn } from "@/lib/utils";
import { initDataHeader, isJsonResponse } from "@/lib/api";
import { serverErrorMessage } from "@/lib/serverMessage";
import {
  PREDICT_HORIZON_LABEL,
  predictHorizonFromText,
  type PredictHorizon,
} from "@/lib/futures";

type ChatMessage = {
  id: number;
  from: "bot" | "user";
  text: string;
  time: string;
  /** A new reply from the bot: typed out character by character (older/user messages appear at once). */
  typing?: boolean;
  /** The coin-confirmation message: the horizon buttons unlock only after it finishes typing. */
  revealHorizons?: boolean;
};

function nowTime(): string {
  return new Date().toLocaleTimeString("vi-VN", { hour: "2-digit", minute: "2-digit" });
}

/** "xoa" / "xoá" / "XOA" / "xoá cho tôi" → clear everything, keep the greeting. */
function isClearChat(text: string): boolean {
  const normalized = text
    .toLowerCase()
    .normalize("NFD")
    .replace(/[̀-ͯ]/g, "");
  return /\bxoa\b/.test(normalized);
}

const GREETING = "Xin chào! Mình là trợ lý Dự đoán — nhắn mã coin bạn muốn phân tích (VD: BTC, ETH) nhé.";

/** Every chat open (or chat clear) starts a new set of messages, with the time taken at that moment. */
function initialMessages(): ChatMessage[] {
  return [{ id: 1, from: "bot", text: GREETING, time: nowTime() }];
}

/**
 * Lives for the whole mini app session: switching tabs (Futures/Spot/Predictions) unmounts/remounts
 * the component so local state is lost — kept at module level so messages are only lost when
 * the user closes the mini app / Telegram.
 */
let chatCache: { messages: ChatMessage[]; pendingCoin: string | null; jobRunning: boolean } | null = null;

/** Test-only: every test must start from an empty chat. */
export function resetPredictionsChatCache() {
  chatCache = null;
}

/** Type out one character at a time; onProgress fires on every added character so the view scrolls along,
 *  and onDone fires ONCE when the bubble is fully shown (or was interrupted/settled). */
function useTypewriter(
  text: string,
  enabled: boolean,
  onProgress?: () => void,
  onDone?: () => void,
): string {
  const [count, setCount] = useState(enabled ? 0 : text.length);
  const progressRef = useRef(onProgress);
  const doneRef = useRef(onDone);
  useEffect(() => {
    progressRef.current = onProgress;
  }, [onProgress]);
  useEffect(() => {
    doneRef.current = onDone;
  }, [onDone]);

  useEffect(() => {
    if (!enabled) {
      setCount(text.length);
      doneRef.current?.();
      return;
    }
    setCount(0);
    let shown = 0;
    const id = window.setInterval(() => {
      shown += 1;
      setCount(shown);
      progressRef.current?.();
      if (shown >= text.length) {
        window.clearInterval(id);
        doneRef.current?.();
      }
    }, 25);
    return () => window.clearInterval(id);
  }, [text, enabled]);

  return enabled ? text.slice(0, count) : text;
}

export function PredictionsPage() {
  // Messages live for the session: switching tabs does not lose them, only closing the mini app does.
  const [messages, setMessages] = useState<ChatMessage[]>(() =>
    (chatCache?.messages ?? initialMessages()).map((m) => ({
      ...m,
      typing: false,
    })),
  );
  const [draft, setDraft] = useState("");
  // Set once a coin is accepted: the next message is answered as the horizon.
  const [pendingCoin, setPendingCoin] = useState<string | null>(
    () => chatCache?.pendingCoin ?? null,
  );
  const [jobRunning, setJobRunning] = useState(
    () => chatCache?.jobRunning ?? false,
  );
  // Waiting for the bot to answer: true when a message is sent, false when a bot message arrives (errors included).
  const [thinking, setThinking] = useState(false);
  const scrollRef = useRef<HTMLDivElement>(null);
  /** 1px sentinel after the last bubble: `scrollIntoView` is the reliable pin on mobile webviews. */
  const bottomRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    chatCache = { messages, pendingCoin, jobRunning };
  }, [messages, pendingCoin, jobRunning]);

  const scrollToLatest = useCallback(() => {
    const container = scrollRef.current;
    if (container) container.scrollTop = container.scrollHeight;
  }, []);

  /** Tapping the composer must bring the newest message back into view. On mobile the keyboard
   *  shrinks the scroll container over ~300ms, so a single `scrollTop` assignment lands at the OLD
   *  maximum and is then left mid-chat. Re-pin during the slide, and use the end sentinel. */
  const pinToLatest = useCallback(() => {
    scrollToLatest();
    bottomRef.current?.scrollIntoView?.({ block: "end" });
    for (const delay of [80, 200, 400, 700, 1000]) {
      window.setTimeout(scrollToLatest, delay);
    }
  }, [scrollToLatest]);

  useEffect(() => {
    scrollToLatest();
  }, [messages, scrollToLatest]);

  useEffect(() => {
    if (thinking) scrollToLatest();
  }, [thinking, scrollToLatest]);

  // Ride the keyboard: shrink the shell only while the visual viewport is ACTUALLY smaller than
  // the layout viewport, and hand control back to CSS (`h-dvh`) the moment it closes again.
  // Leaving a stale pixel height behind made the layout jump on the next focus.
  // Only `resize` is observed — `scroll` also fires for the user's own swipes.
  useEffect(() => {
    const viewport = window.visualViewport;
    const shell = scrollRef.current?.closest("main");
    if (!viewport || !shell) return;
    let raf = 0;
    const sync = () => {
      cancelAnimationFrame(raf);
      raf = requestAnimationFrame(() => {
        // 60px of slack absorbs the browser-chrome/address-bar jitter on mobile.
        const keyboardOpen = viewport.height < window.innerHeight - 60;
        if (!keyboardOpen) {
          shell.style.height = "";
          shell.style.transform = "";
          return;
        }
        shell.style.height = `${viewport.height}px`;
        shell.style.transform = viewport.offsetTop ? `translateY(${viewport.offsetTop}px)` : "";
        // The container just shrank, so its scrollHeight maximum changed — pin AFTER the resize
        // layout, and once more when the keyboard animation has settled.
        requestAnimationFrame(() => {
          scrollToLatest();
          window.setTimeout(scrollToLatest, 120);
        });
      });
    };
    sync();
    viewport.addEventListener("resize", sync);
    return () => {
      cancelAnimationFrame(raf);
      viewport.removeEventListener("resize", sync);
      shell.style.height = "";
      shell.style.transform = "";
    };
  }, [scrollToLatest]);

  const pushMessage = useCallback((from: "bot" | "user", text: string, extra?: Partial<ChatMessage>) => {
    if (from === "bot") setThinking(false);
    setMessages((current) => {
      // A new message interrupts any running typewriter: settle the older bubbles first, so two
      // animations never run at once and a confirmation message reveals its buttons immediately.
      const settled = current.some((m) => m.typing)
        ? current.map((m) => (m.typing ? { ...m, typing: false } : m))
        : current;
      const nextId = (settled[settled.length - 1]?.id ?? 0) + 1;
      return [...settled, { id: nextId, from, text, time: nowTime(), ...(from === "bot" ? { typing: true } : {}), ...extra }];
    });
  }, []);

  /** A bubble finished typing (or was settled): mark it done so the horizon buttons can unlock. */
  const markTypingDone = useCallback((id: number) => {
    setMessages((current) =>
      current.map((m) => (m.id === id && m.typing ? { ...m, typing: false } : m)),
    );
  }, []);

  // Poll the running analysis until the backend finishes.
  useEffect(() => {
    if (!jobRunning) return;
    let stopped = false;
    const tick = async () => {
      try {
        const res = await fetch("/api/predict/status", { headers: initDataHeader() });
        if (stopped || !res.ok || !isJsonResponse(res)) return;
        const json = (await res.json()) as { state?: string; text?: string; error?: string };
        if (json.state === "idle") {
          // A restored session may carry a finished/absent job: stop polling.
          setJobRunning(false);
          return;
        }
        if (json.state === "done") {
          setJobRunning(false);
          pushMessage("bot", json.text || "Không có kết quả phân tích.");
        } else if (json.state === "error") {
          setJobRunning(false);
          pushMessage("bot", serverErrorMessage(json, "Không phân tích được lúc này, thử lại sau."));
        }
      } catch {
        /* keep polling */
      }
    };
    void tick();
    const id = window.setInterval(tick, 1500);
    return () => {
      stopped = true;
      window.clearInterval(id);
    };
  }, [jobRunning, pushMessage]);

  /** Step2: the user answers the horizon → start the real analysis.
   *
   * The button/label the user picks ("Ngắn hạn" / "Dài hạn" — the same names the Spot agent's
   * "Chế độ" uses) is mapped to the canonical `short` / `long` value the bot backend needs to pick
   * its frame set (short = 4H/1H/15m, long = 1D/1W/1M).
   */
  const startAnalysis = useCallback(
    async (coin: string, horizon: PredictHorizon) => {
      pushMessage("bot", `Đang kiểm tra khung "${PREDICT_HORIZON_LABEL[horizon]}" cho ${coin}…`);
      try {
        const res = await fetch("/api/predict/start", {
          method: "POST",
          headers: { "Content-Type": "application/json", ...initDataHeader() },
          body: JSON.stringify({ coin, horizon }),
        });
        const json = (await res.json().catch(() => ({}))) as { message?: string };
        if (res.status === 409) {
          setJobRunning(true);
          return; // already running → the poll above owns it
        }
        if (!res.ok) {
          setJobRunning(false);
          // Bad horizon keeps the coin so the user can simply answer again.
          pushMessage("bot", serverErrorMessage(json, "Không khởi tạo được phân tích."));
          return;
        }
        setPendingCoin(null);
        setJobRunning(true);
      } catch {
        setJobRunning(false);
        pushMessage("bot", "Không kết nối được máy chủ.");
      }
    },
    [pushMessage],
  );

  /** Step1: accept the coin (validated as a Spot USDT pair by the backend). */
  const askCoin = useCallback(
    async (text: string) => {
      try {
        const res = await fetch("/api/predict/coin", {
          method: "POST",
          headers: { "Content-Type": "application/json", ...initDataHeader() },
          body: JSON.stringify({ coin: text }),
        });
        const json = (await res.json().catch(() => ({}))) as {
          valid?: boolean;
          symbol?: string;
          message?: string;
        };
        if (json.valid && json.symbol) {
          setPendingCoin(json.symbol);
          pushMessage(
            "bot",
            `${json.symbol} đúng là cặp Spot/USDT. Bạn muốn phân tích ngắn hạn hay dài hạn? ` +
              `Chọn "${PREDICT_HORIZON_LABEL.short}" hoặc "${PREDICT_HORIZON_LABEL.long}" nhé.`,
            { revealHorizons: true },
          );
        } else {
          pushMessage("bot", serverErrorMessage(json, "Không đọc được coin, thử lại sau."));
        }
      } catch {
        pushMessage("bot", "Không kết nối được máy chủ.");
      }
    },
    [pushMessage],
  );

  const submitText = useCallback(
    (text: string) => {
      const value = text.trim();
      if (!value || jobRunning) return;
      // Clear-chat command: keep only the greeting line.
      if (isClearChat(value)) {
        setMessages(initialMessages());
        setPendingCoin(null);
        return;
      }
      pushMessage("user", value);
      setThinking(true);
      if (pendingCoin) {
        // Step2: the coin is already accepted, so this answer is the horizon — map the label the
        // user picked ("Ngắn hạn" / "Dài hạn", typed or tapped) to `short` / `long` for the API.
        const horizon = predictHorizonFromText(value);
        if (!horizon) {
          // Not a horizon: keep the coin so the user can simply answer again.
          pushMessage(
            "bot",
            `Mình chưa rõ "${value}". Chọn "Ngắn hạn" hoặc "Dài hạn" nhé.`,
          );
          return;
        }
        void startAnalysis(pendingCoin, horizon);
        return;
      }
      void askCoin(value);
    },
    [jobRunning, pendingCoin, pushMessage, startAnalysis, askCoin],
  );

  const sendMessage = (event: FormEvent) => {
    event.preventDefault();
    const text = draft;
    setDraft("");
    submitText(text);
  };

  // The horizon buttons belong to the coin-confirmation bubble: unlock them only once that bubble
  // has finished typing (or was settled by a newer message), never mid-animation.
  const horizonsReady = messages.some((m) => m.revealHorizons === true && m.typing !== true);

  return (
    <AppShell
      header={
        <TabHeader
          tab="predict"
          title={<span className="text-gradient-brand">Dự đoán</span>}
          description="Phân tích nhanh một mã theo chu kỳ ngắn hạn hoặc dài hạn."
        />
      }
      contentClassName="flex flex-col"
      contentRef={scrollRef}
      footer={
        <>
          {pendingCoin && !jobRunning && horizonsReady && (
            <div className="grid grid-cols-2 gap-2 px-3 pb-2 min-[380px]:px-4">
              <button
                type="button"
                onClick={() => submitText(PREDICT_HORIZON_LABEL.short)}
                aria-label={PREDICT_HORIZON_LABEL.short}
                className="flex h-11 items-center justify-center gap-2 rounded-xl border border-border bg-card bg-gradient-card text-sm font-semibold text-foreground transition-colors active:border-primary/50 active:bg-surface-2"
              >
                <Zap className="size-4 text-primary-ink" aria-hidden />
                {PREDICT_HORIZON_LABEL.short}
              </button>
              <button
                type="button"
                onClick={() => submitText(PREDICT_HORIZON_LABEL.long)}
                aria-label={PREDICT_HORIZON_LABEL.long}
                className="flex h-11 items-center justify-center gap-2 rounded-xl border border-border bg-card bg-gradient-card text-sm font-semibold text-foreground transition-colors active:border-primary/50 active:bg-surface-2"
              >
                <CalendarClock className="size-4 text-primary-ink" aria-hidden />
                {PREDICT_HORIZON_LABEL.long}
              </button>
            </div>
          )}
          <form
            onSubmit={sendMessage}
            className="shrink-0 bg-transparent px-3 pb-3 pt-2 min-[380px]:px-4"
          >
            <div className="flex items-center gap-2 rounded-2xl border border-input bg-card bg-gradient-card p-1.5 focus-within:border-primary/60">
              <input
                type="text"
                value={draft}
                onChange={(event) => setDraft(event.target.value.slice(0, 40))}
                onFocus={pinToLatest}
                onClick={pinToLatest}
                onPointerDown={pinToLatest}
                onTouchStart={pinToLatest}
                maxLength={40}
                placeholder={
                  pendingCoin
                    ? `Chọn "${PREDICT_HORIZON_LABEL.short}" hoặc "${PREDICT_HORIZON_LABEL.long}"…`
                    : "Nhắn mã coin cho bot..."
                }
                aria-label="Nhắn tin cho bot"
                className="h-10 min-w-0 flex-1 bg-transparent px-2 text-base outline-none placeholder:text-subtle-foreground"
              />
              <Button
                type="submit"
                variant="default"
                size="icon"
                aria-label="Gửi tin nhắn"
                disabled={!draft.trim() || jobRunning}
                className="size-10 shrink-0 rounded-xl disabled:bg-muted disabled:text-muted-foreground disabled:opacity-60"
              >
                <Send className="size-4.5" strokeWidth={2.4} />
              </Button>
            </div>
          </form>
        </>
      }
    >
      <div className="my-auto flex w-full flex-col gap-4 py-2" aria-live="polite" aria-label="Tin nhắn Dự đoán">
        <p className="self-center rounded-full bg-surface px-3 py-1 text-[11px] font-medium text-subtle-foreground">
          Hôm nay
        </p>
        {messages.map((message) => (
          <ChatBubble key={message.id} message={message} onProgress={scrollToLatest} onTypingDone={markTypingDone} />
        ))}
        {(thinking || jobRunning) && <TypingIndicator />}
        <div ref={bottomRef} aria-hidden className="h-px w-full shrink-0" />
      </div>
    </AppShell>
  );
}

function BotAvatar() {
  return (
    <span
      className="size-8 shrink-0 overflow-hidden rounded-full border border-primary/20 bg-surface-2 ring-1 ring-primary/10"
      aria-hidden
    >
      <img
        src={botAvatar}
        alt=""
        width={32}
        height={32}
        loading="eager" decoding="sync"
        className="size-full object-cover"
      />
    </span>
  );
}

/** Shown while waiting for the bot: avatar +3 blinking dots. */
function TypingIndicator() {
  return (
    <div className="flex items-end gap-2" role="status" aria-label="Bot đang phân tích">
      <BotAvatar />
      <div className="flex items-center gap-1 rounded-2xl rounded-bl-md border border-border bg-card bg-gradient-card px-4 py-3.5">
        {[0, 150, 300].map((delay) => (
          <span
            key={delay}
            className="typing-dot size-2 rounded-full bg-muted-foreground"
            style={{ animationDelay: `${delay}ms` }}
          />
        ))}
      </div>
    </div>
  );
}

function ChatBubble({
  message,
  onProgress,
  onTypingDone,
}: {
  message: ChatMessage;
  onProgress?: () => void;
  onTypingDone?: (id: number) => void;
}) {
  const isUser = message.from === "user";
  const shownText = useTypewriter(
    message.text,
    message.typing === true,
    onProgress,
    () => onTypingDone?.(message.id),
  );
  return (
    <div className={cn("flex flex-col", isUser ? "items-end" : "items-start")}>
      <div className="flex max-w-[85%] items-end gap-2">
        {!isUser && <BotAvatar />}
        <div
          className={cn(
            "rounded-2xl px-3.5 py-2.5 text-left text-[14px] leading-relaxed whitespace-pre-line",
            isUser
              ? "rounded-br-md border border-primary/15 bg-primary/[0.12] text-foreground"
              : "rounded-bl-md border border-border bg-card bg-gradient-card text-card-foreground",
          )}
        >
          {shownText}
        </div>
      </div>
      <p
        className={cn(
          "num mt-1 px-1 text-[10px] text-subtle-foreground",
          isUser ? "text-right" : "pl-10 text-left",
        )}
      >
        {message.time}
      </p>
    </div>
  );
}

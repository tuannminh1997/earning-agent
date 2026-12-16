"""OpenRouter calls, retries/continuations and the plan reviewer.

Split out of core/analyze.py; the public entry point re-exports every name below.
"""

import asyncio
import json
import math
import re
import requests
import threading
import time
from core.analyze_config import (
    OPENROUTER_API_KEY,
    OPENROUTER_BASE_URL,
    PLANNER_API_RETRIES,
    PLANNER_MAX_CONTINUATIONS,
    PLANNER_MAX_OUTPUT_TOKENS,
    PLANNER_MODEL,
    PLANNER_OUTPUT_TOKEN_CAP,
    PLANNER_REASONING_EFFORT,
    PLANNER_RETRY_LIMIT,
    PLANNER_RETRY_REASONING_EFFORT,
    PLANNER_RETRY_SLEEP_SECONDS,
    PLANNER_RETRY_TIMEOUT_SECONDS,
    PLANNER_SUPPLIER,
    PLANNER_TEMPERATURE,
    PLANNER_TIMEOUT_SECONDS,
    PLAN_REVIEWER_ENABLED,
    PLAN_REVIEWER_MIN_TOTAL,
    PLAN_REVIEWER_MODEL,
    PLAN_REVIEWER_TIMEOUT_SECONDS,
    _PLAN_REVIEW_QUESTIONS,
    _REVIEW_SCORE_CRITERIA,
)
from core.analyze_utils import _truncate_text
from core.analyze_prompts import _mode_frame_roles, sanitize_user_output




# ─── C2 — the reviewer's HARD RULE (production runs with PLAN_REVIEWER=1) ─────────────────
#
# Besides the five scored questions the reviewer gets one veto it must answer with REJECT
# (NEVER "REDUCE" — the bot does not resize a plan, it either places it or skips the slot).
#
# The old `trend_conflict` veto was REMOVED together with the Python C1 gate: a counter-trend
# entry at a broken/pulled-back level is a legitimate setup, so the reviewer must not refuse it
# mechanically. The ATR veto was removed with A1 for the same reason (no volatility veto).
#
# The veto is now the SL/TP geometry audit (`invalid_level_geometry`): a plan whose stop sits
# inside trigger noise, whose TP1 is pushed through the first unbroken structure instead of
# front-running it, or whose exit choice contradicts the structure, is refused outright.
#
# The veto is a SEPARATE question from `_PLAN_REVIEW_QUESTIONS` (which stays five scored
# questions summing to 50) so the score threshold keeps its meaning. A response without the
# verdict field is NOT an error: the Python gates remain the deterministic backstop.
_REVIEW_VERDICT_KEY = "verdict"
_REVIEW_VERDICT_OPTIONS = ("PASS", "REJECT")
_REVIEW_HARD_RULES = (
    {
        "id": "invalid_level_geometry",
        "rule": (
            "Từ chối (REJECT) nếu kế hoạch mắc một trong các lỗi cấu trúc nghiêm trọng sau: "
            "(1) SL gốc đặt lơ lửng trong nhiễu râu nến của khung trigger mà chưa nằm ngoài "
            "đỉnh/đáy swing bảo vệ trên khung cấu trúc hoặc cực trị cú quét thanh khoản đã xác nhận; "
            "(2) TP1 đặt phóng xuyên qua vùng cản lớn chưa bị phá của khung bối cảnh hoặc biên range chính "
            "trên đường đi của giá mà không có căn cứ xung lực phá vỡ (lưu ý: một đỉnh/đáy phụ nhỏ trên khung "
            "cấu trúc nằm sát ngay cạnh Entry trong nhịp phá vỡ/tiếp diễn hợp lệ KHÔNG bị coi là tường cản bắt buộc chặn TP1); "
            "(3) chọn muc_tieu_chot là TP2 khi tp2 trống, hoặc chọn TP2 trong bối cảnh đi ngang hẹp "
            "hoặc ngược xu hướng khung bối cảnh mà không có xác nhận phá vỡ cấu trúc trên nến đóng."
        ),
        "on_violation": "REJECT",
    },
)
_REVIEW_VERDICT_INSTRUCTIONS = (
    "Trả lời PASS nếu kế hoạch KHÔNG vi phạm hard rule nào; trả lời REJECT nếu vi phạm bất kỳ "
    "hard rule nào trong state.hard_rules. Chỉ có hai lựa chọn PASS/REJECT — KHÔNG được trả lời "
    "REDUCE: bot không giảm khối lượng, kế hoạch hoặc được đặt hoặc bị bỏ."
)


def _plan_reviewer_payload(mode: str, symbol: str, market_packet: str, plan: dict,
                           roles: tuple[str, str, str] | None = None) -> dict:
    """Build the reviewer request; the frame names follow the RUN's actual role set.

    `roles` is ``(trigger, structure, context)``. Futures always uses 15m/1H/4H; Spot uses the
    caller's roles (default 1H/4H/1D, "Ngắn hạn" agents 15m/1H/4H, "Dài hạn" 1D/1W/1M) so the
    reviewer never looks for a frame the packet does not contain.
    """
    mode = "spot" if str(mode).lower() == "spot" else "futures"
    if mode == "spot":
        trigger, structure, context = roles or _mode_frame_roles("spot")
        label = "Spot"
    else:
        trigger, structure, context = _mode_frame_roles("futures")
        label = "Futures"
    frames = f"{label}: bối cảnh {context}, cấu trúc {structure}, trigger {trigger}."

    def _filled(text: str) -> str:
        return (text.replace("{context}", context)
                    .replace("{structure}", structure)
                    .replace("{trigger}", trigger))

    criteria = list(_REVIEW_SCORE_CRITERIA)
    return {
        "model": PLAN_REVIEWER_MODEL,
        "questions": {
            key: {"type": "score", "instructions": _filled(instruction), "criteria": criteria}
            for key, instruction in _PLAN_REVIEW_QUESTIONS.items()
        },
        # C2 — the hard rule + the PASS/REJECT veto question.
        "hard_rules": [dict(rule) for rule in _REVIEW_HARD_RULES],
        _REVIEW_VERDICT_KEY: {
            "type": "choice",
            "instructions": _REVIEW_VERDICT_INSTRUCTIONS,
            "options": list(_REVIEW_VERDICT_OPTIONS),
        },
        "state": {
            "mode": mode,
            "symbol": symbol,
            "timeframe_roles": frames,
            "review_policy": "Đánh giá độc lập trên dữ liệu được cung cấp. Kế hoạch của Planner là đối tượng cần kiểm tra, không phải bằng chứng. Mỗi câu chấm số nguyên kỳ vọng 1–10 theo rubric; không dùng dữ liệu ngoài packet hoặc diễn biến tương lai. Trả lời thiếu/không đọc được được xử lý là từ chối.",
            "hard_rules": [dict(rule) for rule in _REVIEW_HARD_RULES],
            "hard_rule_policy": _REVIEW_VERDICT_INSTRUCTIONS,
            "market_packet": market_packet,
            "planner_plan": plan,
        },
    }




def _review_verdict_answer(payload) -> tuple[str | None, str]:
    """`(verdict, reason)` from whatever shape the Decisions API returns for the C2 veto.

    Accepts a plain string, or a dict under any of ``choice`` / ``answer`` / ``verdict`` /
    ``value`` / ``text``, at the top level or under ``answers`` (keyed ``verdict`` or
    ``hard_veto``). Anything else → ``(None, "")``: no verdict is NOT an error, the Python
    gates enforce the same two rules deterministically.
    """
    if not isinstance(payload, dict):
        return None, ""
    containers = [payload, payload.get("answers") or {}, payload.get("state") or {}]
    reason = ""
    for container in containers:
        if not isinstance(container, dict):
            continue
        for key in (_REVIEW_VERDICT_KEY, "hard_veto", "hard_rule_verdict"):
            raw = container.get(key)
            if raw is None:
                continue
            candidate = raw
            if isinstance(candidate, dict):
                reason = str(candidate.get("reason") or candidate.get("ly_do") or "").strip()
                candidate = next(
                    (candidate.get(name) for name in ("choice", "answer", "verdict", "value", "text")
                     if candidate.get(name) is not None), None)
            if candidate is None:
                continue
            text = str(candidate).strip().upper()
            if text in _REVIEW_VERDICT_OPTIONS:
                return text, reason
            if text in ("REDUCE", "ADJUST"):
                # The owner's rule: the reviewer may never answer REDUCE — a plan is placed as
                # approved or skipped. Treat it as a refusal instead of silently resizing.
                return "REJECT", reason or f"reviewer trả lời {text} (không được phép)"
    return None, reason




def _review_verdict_fields(review) -> tuple[str, str]:
    """`(verdict, reason)` of one reviewer answer — the two ledger columns (C2).

    ``OFF`` = the reviewer is disabled (`PLAN_REVIEWER=0`), ``ERROR`` = the reviewer call failed
    and the fail-closed path rejected the plan, otherwise ``PASS`` / ``REJECT``.
    """
    review = review or {}
    if not review.get("enabled"):
        return "OFF", ""
    verdict = str(review.get("verdict") or
                  ("PASS" if review.get("passed") else "REJECT")).strip().upper()
    if verdict not in _REVIEW_VERDICT_OPTIONS + ("ERROR", "OFF"):
        verdict = "PASS" if review.get("passed") else "REJECT"
    reason = str(review.get("reason") or review.get("error") or "").strip()
    if not reason and review.get("total") is not None:
        reason = f"total={float(review['total']):g}/{10 * len(_PLAN_REVIEW_QUESTIONS)}"
    return verdict, _truncate_text(reason, 240)




def _review_rejection_reason(review, after_repair: bool = False) -> str:
    """The DB/log reason of a reviewer refusal, carrying the C2 verdict (never shown to the user)."""
    verdict, reason = _review_verdict_fields(review)
    suffix = " sau khi sửa" if after_repair else ""
    text = f"Kế hoạch không đạt ngưỡng đánh giá độc lập{suffix} (reviewer={verdict}"
    if reason:
        text += f": {reason}"
    return text + ")."




def _openrouter_review_plan(mode: str, symbol: str, market_packet: str, plan: dict,
                            roles: tuple[str, str, str] | None = None) -> dict:
    """Score one proposed plan through OpenRouter Decisions; never fail open."""
    if not OPENROUTER_API_KEY:
        raise RuntimeError("Missing OPENROUTER_API_KEY for PLAN_REVIEWER=1.")
    response = requests.post(
        "https://openrouter.ai/api/alpha/decisions",
        headers={"Authorization": f"Bearer {OPENROUTER_API_KEY}", "Content-Type": "application/json"},
        json=_plan_reviewer_payload(mode, symbol, market_packet, plan, roles=roles),
        timeout=max(1, PLAN_REVIEWER_TIMEOUT_SECONDS),
    )
    response.raise_for_status()
    payload = response.json()
    answers = payload.get("answers") or {}
    scores: dict[str, float] = {}
    for key in _PLAN_REVIEW_QUESTIONS:
        answer = answers.get(key) or {}
        if answer.get("type") != "score" or answer.get("score") is None:
            raise RuntimeError(f"Reviewer response missing score for {key}.")
        score = float(answer["score"])
        if not math.isfinite(score) or score < 1 or score > 10:
            raise RuntimeError(f"Reviewer returned invalid score for {key}: {score!r}.")
        scores[key] = score
    total = sum(scores.values())
    # C2 — the hard-rule veto can only ever LOWER the outcome: a REJECT refuses the plan even
    # when the score would have passed. A missing verdict field leaves the score decision as is.
    veto, veto_reason = _review_verdict_answer(payload)
    passed = total >= PLAN_REVIEWER_MIN_TOTAL
    if veto == "REJECT":
        passed = False
    reason = veto_reason or f"total={total:g}/{10 * len(_PLAN_REVIEW_QUESTIONS)}"
    return {
        "scores": scores,
        "total": total,
        "passed": passed,
        "verdict": "PASS" if passed else "REJECT",
        "veto": veto,
        "reason": reason,
        "model": payload.get("model", PLAN_REVIEWER_MODEL),
    }




async def _review_plan_if_enabled(mode: str, symbol: str, market_packet: str, plan: dict,
                                  roles: tuple[str, str, str] | None = None) -> dict:
    if not PLAN_REVIEWER_ENABLED:
        return {"enabled": False, "passed": True, "scores": {}, "total": None,
                "verdict": "OFF", "reason": ""}
    try:
        result = await asyncio.to_thread(_openrouter_review_plan, mode, symbol, market_packet, plan, roles)
        result["enabled"] = True
        try:
            scored_plan_text = json.dumps(plan, ensure_ascii=False)[:1000]
        except Exception:
            scored_plan_text = str(plan)[:1000]
        print(
            f"[PLAN_REVIEWER] mode={mode} symbol={symbol} total={result['total']:.2f}/50 "
            f"verdict={result.get('verdict')} passed={result['passed']} "
            f"reason={result.get('reason') or '-'} scores={result['scores']} "
            f"plan={scored_plan_text}",
            flush=True,
        )
        return result
    except Exception as exc:
        try:
            plan_text = json.dumps(plan, ensure_ascii=False)[:1000]
        except Exception:
            plan_text = str(plan)[:1000]
        print(
            f"[PLAN_REVIEWER_ERROR] mode={mode} symbol={symbol} "
            f"error={type(exc).__name__}: {str(exc)[:300]} plan={plan_text}",
            flush=True,
        )
        return {"enabled": True, "passed": False, "scores": {}, "total": None,
                "verdict": "ERROR", "reason": f"{type(exc).__name__}: {str(exc)[:200]}",
                "error": str(exc), "failed_closed": True}





def get_ai_model_name() -> str:
    return PLANNER_MODEL




def get_ai_provider_label() -> str:
    return "openrouter"




def ensure_ai_config() -> None:
    if not OPENROUTER_API_KEY:
        raise RuntimeError("Missing OpenRouter API key. Set OPENROUTER_API_KEY in Railway variables.")




def _openrouter_create_once(
    system: str | None,
    messages: list,
    model: str,
    max_tokens: int,
    timeout: int | None = None,
    temperature: float | None = None,
    response_format: dict | None = None,
    reasoning_effort: str | None = None,
    provider_slug: str | None = None,
) -> dict:
    """Call OpenRouter's OpenAI-compatible Chat Completions API for the Planner call.

    `provider_slug` (from PLANNER_SUPPLIER) restricts the request to EXACTLY 1 provider:
    it sends `provider: {"only": [slug], "allow_fallbacks": false}` so OpenRouter does not
    switch itself to a provider outside the list. Trying the next provider is the bot's job (failover).
    """
    if not OPENROUTER_API_KEY:
        raise RuntimeError("Missing OPENROUTER_API_KEY. Set it in Railway variables.")

    payload_messages = []
    if system:
        payload_messages.append({"role": "system", "content": system})
    payload_messages.extend(messages or [])

    effective_model = (model or "").strip()
    if not effective_model:
        raise RuntimeError("Missing OpenRouter model id.")

    payload: dict = {
        "model": effective_model,
        "messages": payload_messages,
        "max_tokens": int(max_tokens),
    }
    if temperature is not None:
        payload["temperature"] = float(temperature)
    if response_format:
        payload["response_format"] = response_format
    if provider_slug:
        # allow_fallbacks=false: if this provider dies return an error so the bot moves to the next provider,
        # instead of letting OpenRouter silently switch to a provider outside PLANNER_SUPPLIER.
        payload["provider"] = {"only": [provider_slug], "allow_fallbacks": False}

    effort_norm = (reasoning_effort or "").strip().lower()
    # OpenRouter's unified reasoning param (docs: openrouter.ai/docs/use-cases/reasoning-tokens)
    # natively supports 7 tiers: none/minimal/low/medium/high/xhigh/max. Forward the configured
    # value as-is instead of collapsing it — "max" must reach the API as "max", not get downgraded.
    valid_tiers = {"none", "minimal", "low", "medium", "high", "xhigh", "max"}
    if effort_norm in {"", "off", "false", "0", "disabled"}:
        payload["reasoning"] = {"effort": "none"}
    elif effort_norm in valid_tiers:
        payload["reasoning"] = {"effort": effort_norm}
    else:
        payload["reasoning"] = {"effort": "high"}

    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
    }
    request_timeout = max(1, int(timeout or PLANNER_TIMEOUT_SECONDS))
    # requests' timeout is per connect/read operation, not a wall-clock deadline:
    # a provider can stream one tiny chunk every few seconds and keep the call alive
    # for far longer than request_timeout. Read the body ourselves with a hard
    # monotonic deadline so a hung/slow provider always reaches the retry path.
    deadline = time.monotonic() + request_timeout
    connect_timeout = max(1, min(20, request_timeout))
    try:
        r = requests.post(
            f"{OPENROUTER_BASE_URL}/chat/completions",
            headers=headers,
            json=payload,
            timeout=(connect_timeout, request_timeout),
            stream=True,
        )
    except Exception:
        # Network/timeout errors have no status code → keep the original error type so
        # _is_transient_llm_error recognises it and fails over to the next supplier.
        raise

    chunks: list[bytes] = []
    timed_out = threading.Event()

    def _abort_hung_request() -> None:
        timed_out.set()
        try:
            r.close()
        except Exception:
            pass

    remaining = max(0.0, deadline - time.monotonic())
    abort_timer = threading.Timer(remaining, _abort_hung_request) if remaining > 0 else None
    if abort_timer is not None:
        abort_timer.daemon = True
        abort_timer.start()
    try:
        for chunk in r.iter_content(chunk_size=64 * 1024):
            if chunk:
                chunks.append(chunk)
            if timed_out.is_set() or time.monotonic() >= deadline:
                raise requests.exceptions.Timeout(
                    f"OpenRouter hard timeout after {request_timeout}s "
                    f"(provider={provider_slug or 'auto'})"
                )
        if timed_out.is_set() or time.monotonic() >= deadline:
            raise requests.exceptions.Timeout(
                f"OpenRouter hard timeout after {request_timeout}s "
                f"(provider={provider_slug or 'auto'})"
            )
        body = b"".join(chunks)
    except Exception as exc:
        if timed_out.is_set() and not isinstance(exc, requests.exceptions.Timeout):
            raise requests.exceptions.Timeout(
                f"OpenRouter hard timeout after {request_timeout}s "
                f"(provider={provider_slug or 'auto'})"
            ) from exc
        raise
    finally:
        if abort_timer is not None:
            abort_timer.cancel()
        try:
            r.close()
        except Exception:
            pass

    if r.status_code >= 400:
        text = body.decode("utf-8", errors="replace")
        raise RuntimeError(f"OpenRouter API error: {r.status_code} - {text[:1000]}")

    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except Exception as exc:
        raise RuntimeError(
            f"OpenRouter invalid JSON response: {body[:500]!r}"
        ) from exc
    choice = (data.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    content = message.get("content") or ""
    reasoning_content = message.get("reasoning") or message.get("reasoning_content") or ""
    if isinstance(content, list):
        content = "".join(
            part.get("text", "") if isinstance(part, dict) else str(part) for part in content
        )
    if isinstance(reasoning_content, list):
        reasoning_content = "".join(
            part.get("text", "") if isinstance(part, dict) else str(part) for part in reasoning_content
        )
    result = {
        "text": str(content or ""),
        "reasoning_text": str(reasoning_content or ""),
        "stop_reason": choice.get("finish_reason"),
        "usage": data.get("usage"),
        "model": effective_model,
        "provider": provider_slug,
    }
    return result




def _is_no_provider_error(exc: Exception) -> bool:
    """The 'no allowed providers' error — i.e. the provider.only config is wrong.

    OpenRouter returns 404 with the message "No allowed providers are available for the
    selected model". This is a CONFIG error (wrong slug / model not available on that provider),
    not a transient error, so retrying is pointless.
    """
    text = str(exc).lower()
    return "no allowed providers" in text or "provider.only" in text




def _is_supplier_retryable(exc: Exception) -> bool:
    """Error that means we should try the NEXT supplier in PLANNER_SUPPLIER.

    Failover only for "this provider is dead/slow" errors — timeout, connection loss, 5xx, 429.
    4xx errors (400/401/403/404/422) are config/key/model errors: another provider behaves the same,
    so raise immediately to report the real cause instead of switching provider and reporting a false one.
    """
    status = getattr(exc, "status_code", None)
    if status is None:
        match = re.search(r"OpenRouter API error: (\d+)", str(exc))
        if match:
            status = int(match.group(1))
    if isinstance(status, int):
        # 404 "no allowed providers" van cho thu supplier TIEP THEO: nha nay khong phuc vu
        # model khong co nghia la nha khac cung khong. Neu moi nha deu khong duoc thi lop
        # fallback cuoi cung se bo gioi han provider.
        if status == 404 and _is_no_provider_error(exc):
            return True
        return status >= 500 or status == 429
    return _is_transient_llm_error(exc)




def _remaining_llm_timeout(timeout: int, deadline: float | None) -> int:
    """Seconds left in the current attempt, never exceeding the configured timeout."""
    if deadline is None:
        return max(1, int(timeout))
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return 0
    return max(1, min(int(timeout), int(remaining)))




def llm_create_once(
    system: str | None,
    messages: list,
    max_tokens: int,
    timeout: int,
    reasoning_effort: str | None = None,
    response_format: dict | None = None,
    supplier_offset: int = 0,
    deadline: float | None = None,
    temperature: float | None = None,
) -> dict:
    """Call the Planner once, failing over between the suppliers in PLANNER_SUPPLIER.

    No PLANNER_SUPPLIER → a single request, OpenRouter picks the provider itself (as before).
    With PLANNER_SUPPLIER → try each provider in ORDER; a provider with a network/timeout/5xx/429
    error moves on to the next one. 4xx errors raise immediately (no provider switch, it would fail the same way).
    Each supplier is tried only once per call — the outer retry loop (create_with_continuation)
    is still responsible for the overall retry if EVERY supplier fails.
    """
    ensure_ai_config()
    effective_reasoning_effort = (
        reasoning_effort if reasoning_effort is not None else PLANNER_REASONING_EFFORT
    )
    suppliers = list(PLANNER_SUPPLIER)
    if suppliers:
        offset = supplier_offset % len(suppliers)
        suppliers = suppliers[offset:] + suppliers[:offset]

    temp_kw = {"temperature": temperature} if temperature is not None else {}
    if not suppliers:
        effective_timeout = _remaining_llm_timeout(timeout, deadline)
        if effective_timeout <= 0:
            raise requests.exceptions.Timeout("OpenRouter attempt deadline exhausted.")
        return _openrouter_create_once(
            system, messages, model=PLANNER_MODEL, max_tokens=max_tokens,
            timeout=effective_timeout,
            reasoning_effort=effective_reasoning_effort, response_format=response_format,
            **temp_kw,
        )

    last_exc: Exception | None = None
    no_provider_matches = True   # True = chua co supplier nao that su chay duoc
    for idx, slug in enumerate(suppliers):
        is_last = idx == len(suppliers) - 1
        supplier_timeout = _remaining_llm_timeout(timeout, deadline)
        if supplier_timeout <= 0:
            if last_exc is not None:
                raise last_exc
            raise requests.exceptions.Timeout("OpenRouter attempt deadline exhausted.")
        try:
            result = _openrouter_create_once(
                system, messages, model=PLANNER_MODEL, max_tokens=max_tokens,
                timeout=supplier_timeout,
                reasoning_effort=effective_reasoning_effort,
                response_format=response_format, provider_slug=slug,
                **temp_kw,
            )
            if idx:
                print(f"[LLM_SUPPLIER] failover {slug} thanh cong sau {idx} lan that bai",
                      flush=True)
            return result
        except Exception as exc:
            last_exc = exc
            # 404 "No allowed providers" = cau hinh sai (slug khong dung / model khong co
            # tren nha do). Day la loi cau hinh, khong phai loi trong gian -> khong co gia
            # tri gi khi thu supplier tiep theo voi cung mot model.
            if not _is_no_provider_error(exc):
                no_provider_matches = False
            # Loi cau hinh ro rang (401/403/422...) -> raise ngay, doi nha cung vay.
            if not _is_supplier_retryable(exc):
                raise
            # Het danh sach / het thoi gian cua attempt -> break de xuong lop fallback
            # cuoi cung hoac de vong retry ngoai doi supplier, KHONG raise o day.
            if is_last or _remaining_llm_timeout(timeout, deadline) <= 0:
                break
            print(
                f"[LLM_SUPPLIER] {slug} that bai ({type(exc).__name__}: {str(exc)[:200]}) "
                f"-> thu {suppliers[idx + 1]}",
                flush=True,
            )

    # MOI supplier deu khong khop -> thu lai MOT LAN khong gioi han provider de user
    # van nhan duoc ket qua. Khong lam the nay thi mot chu thai trong PLANNER_SUPPLIER
    # lam chet toan bo phan tich (ke ca luong manual).
    if no_provider_matches and suppliers:
        effective_timeout = _remaining_llm_timeout(timeout, deadline)
        if effective_timeout <= 0:
            raise last_exc or requests.exceptions.Timeout("OpenRouter attempt deadline exhausted.")
        print(
            f"[LLM_SUPPLIER] KHONG supplier nao trong {PLANNER_SUPPLIER} phuc vu "
            f"model {PLANNER_MODEL} — thu lai không giới hạn provider. "
            "Kiểm tra lại tên supplier trong PLANNER_SUPPLIER "
            "(slug OpenRouter dùng dấu gạch, ví dụ inference-net chứ không phải inference.net).",
            flush=True,
        )
        try:
            return _openrouter_create_once(
                system, messages, model=PLANNER_MODEL, max_tokens=max_tokens,
                timeout=effective_timeout,
                reasoning_effort=effective_reasoning_effort, response_format=response_format,
                **temp_kw,
            )
        except Exception:
            pass   # Keep the original error to report to the user
    raise last_exc




def _is_length_stop(stop_reason) -> bool:
    if stop_reason is None:
        return False
    return str(stop_reason).lower() in ("max_tokens", "length", "token_limit", "output_limit")




def _is_transient_llm_error(exc: Exception) -> bool:
    text = str(exc).lower()
    transient_markers = (
        "timeout", "timed out", "read timed out", "connection aborted",
        "connection reset", "temporarily unavailable", "bad gateway",
        "gateway timeout", "rate limit", "too many requests",
        "429", "500", "502", "503", "504",
        "empty final content", "retryable",
    )
    return isinstance(exc, requests.exceptions.RequestException) or any(m in text for m in transient_markers)




def create_with_continuation(
    *,
    system: str | None,
    messages: list,
    max_tokens: int = PLANNER_MAX_OUTPUT_TOKENS,
    timeout: int = PLANNER_TIMEOUT_SECONDS,
    allow_continuation: bool = True,
    reasoning_effort: str | None = None,
    call_type: str = "main",
    response_format: dict | None = None,
    temperature: float | None = None,
) -> str:
    """
    Call the current model; if the provider reports a max-token cutoff, call again to continue the output.
    Includes retry for transient network/timeout errors from the AI provider.
    Python never edits the strategic content, it only asks the model to continue the cut-off part.
    """
    convo = list(messages)
    full_text = ""
    max_attempts = PLANNER_MAX_CONTINUATIONS + 1 if allow_continuation else 1
    retry_count = max(0, PLANNER_API_RETRIES)
    if call_type in ("main", "main_json"):
        # Don't let the old PLANNER_API_RETRIES=2/3 Railway variable make manual analysis hang for 9-20 minutes.
        retry_count = min(retry_count, max(0, PLANNER_RETRY_LIMIT))
    elif call_type == "summary":
        # Summary is just secondary metadata; not worth making the user wait longer for a retry.
        retry_count = 0

    for attempt in range(max_attempts):
        result = None
        last_exc: Exception | None = None
        for retry_idx in range(retry_count + 1):
            effective_timeout = timeout
            effective_reasoning_effort = reasoning_effort
            if retry_idx > 0 and call_type in ("main", "main_json"):
                effective_timeout = max(30, min(timeout, PLANNER_RETRY_TIMEOUT_SECONDS))
                effective_reasoning_effort = PLANNER_RETRY_REASONING_EFFORT or "max"
            attempt_deadline = time.monotonic() + effective_timeout
            try:
                effort_for_log = effective_reasoning_effort or PLANNER_REASONING_EFFORT or "max"
                supplier_for_log = PLANNER_SUPPLIER[0] if PLANNER_SUPPLIER else "auto"
                print(
                    f"[LLM_CALL] call_type={call_type} provider={get_ai_provider_label()} "
                    f"model={get_ai_model_name()} supplier={supplier_for_log} "
                    f"attempt={attempt + 1} try={retry_idx + 1}/{retry_count + 1} "
                    f"timeout={effective_timeout}s max_tokens={max_tokens} "
                    f"effort={effort_for_log or 'default'}",
                    flush=True,
                )
                result = llm_create_once(
                    system,
                    convo,
                    max_tokens=max_tokens,
                    timeout=effective_timeout,
                    reasoning_effort=effective_reasoning_effort,
                    response_format=response_format,
                    supplier_offset=retry_idx,
                    deadline=attempt_deadline,
                    temperature=temperature,
                )
                if not (result.get("text") or "").strip() and not full_text.strip() and not _is_length_stop(result.get("stop_reason")):
                    # Provider returned 200 OK with a genuinely empty final answer (not a length
                    # cutoff to continue from) — observed live: a couple of calls finished in ~24s
                    # (far faster than a normal analysis) with nothing usable, silently burning the
                    # whole scan as a parse error. _is_transient_llm_error already had a marker for
                    # exactly this ("empty final content") but nothing ever raised it — wire it up
                    # so this routes through the same retry path as a network failure.
                    raise RuntimeError(f"Empty final content from provider (stop_reason={result.get('stop_reason')}).")
                break
            except Exception as exc:
                last_exc = exc
                if retry_idx >= retry_count or not _is_transient_llm_error(exc):
                    raise
                try:
                    print(
                        f"[LLM_RETRY] call_type={call_type} provider={get_ai_provider_label()} "
                        f"model={get_ai_model_name()} attempt={attempt + 1} retry={retry_idx + 1}/{retry_count} "
                        f"error={exc}",
                        flush=True,
                    )
                except Exception:
                    pass
                try:
                    time.sleep(max(0.0, PLANNER_RETRY_SLEEP_SECONDS) * (retry_idx + 1))
                except Exception:
                    pass
        if result is None:
            if last_exc is not None:
                raise last_exc
            raise RuntimeError("LLM call failed without response.")

        chunk = result.get("text") or ""
        full_text += chunk
        stop_reason = result.get("stop_reason")
        try:
            print(
                f"[LLM_RESPONSE] call_type={call_type} provider={get_ai_provider_label()} model={get_ai_model_name()} "
                f"effort={result.get('effort')} attempt={attempt + 1} stop_reason={stop_reason} usage={result.get('usage')}",
                flush=True,
            )
        except Exception:
            pass
        if not _is_length_stop(stop_reason):
            break
        if not allow_continuation:
            print(
                "[LLM_LENGTH_NO_CONTINUE] Model trả stop_reason=length nhưng call này không continuation.",
                flush=True,
            )
            break
        print("[LLM_TRUNCATED] Model trả stop_reason=length, gọi tiếp để nối phần còn lại...", flush=True)
        convo = convo + [
            {"role": "assistant", "content": chunk},
            {
                "role": "user",
                "content": (
                    "Tiếp tục viết nốt phần còn lại ngay từ chỗ bị ngắt, "
                    "không lặp lại nội dung đã viết, không giải thích gì thêm."
                ),
            },
        ]
    return full_text.strip()




def build_local_reasoning_summary(full_response: str, limit: int = 420) -> str:
    """Build a short metadata summary from JSON fields (kich_hoat/rui_ro/ly_do) or legacy headings."""
    raw = str(full_response or "").strip()
    if not raw:
        return ""
    from trading.engine_plan import _extract_json_object

    parsed = _extract_json_object(raw)
    if isinstance(parsed, dict):
        json_parts: list[str] = []
        for key in ("kich_hoat", "ly_do"):
            val = str(parsed.get(key) or "").strip()
            if val:
                json_parts.append(val)
        risks = parsed.get("rui_ro")
        if isinstance(risks, list):
            risk_text = "; ".join(str(item).strip() for item in risks if str(item).strip())
            if risk_text:
                json_parts.append(risk_text)
        elif isinstance(risks, str) and risks.strip():
            json_parts.append(risks.strip())
        if json_parts:
            summary = re.sub(r"\s+", " ", " | ".join(json_parts)).strip()
            return _truncate_text(summary, limit)

    text = sanitize_user_output(raw).strip()
    if not text:
        return ""
    parts: list[str] = []
    for pattern in (
        r"(?:^|\n)\s*Kích\s*hoạt\s*:\s*(.*?)(?=\n|\Z)",
        r"(?:^|\n)\s*⚠️\s*Rủi\s*ro\s*:\s*(.*?)(?=\n\s*\[\[TEOPARD_|\Z)",
    ):
        match = re.search(pattern, text, flags=re.IGNORECASE | re.DOTALL)
        if match:
            value = re.sub(r"\s+", " ", match.group(1)).strip(" -")
            if value:
                parts.append(value)
    summary = " | ".join(parts) if parts else text
    summary = re.sub(r"\s+", " ", summary).strip()
    return _truncate_text(summary, limit)




def request_json_analysis(system_prompt: str, user_prompt: str) -> str:
    max_tokens = max(800, min(PLANNER_MAX_OUTPUT_TOKENS, PLANNER_OUTPUT_TOKEN_CAP))
    try:
        return create_with_continuation(
            system=system_prompt,
            messages=[{"role": "user", "content": user_prompt}],
            max_tokens=max_tokens,
            timeout=PLANNER_TIMEOUT_SECONDS,
            allow_continuation=False,
            call_type="main_json",
            response_format={"type": "json_object"},
            temperature=PLANNER_TEMPERATURE,
        )
    except Exception as exc:
        err_lower = str(exc).lower()
        if "400" in str(exc) and ("response_format" in err_lower or "temperature" in err_lower):
            keep_fmt = None if "response_format" in err_lower else {"type": "json_object"}
            keep_temp = None if "temperature" in err_lower else PLANNER_TEMPERATURE
            return create_with_continuation(
                system=system_prompt,
                messages=[{"role": "user", "content": user_prompt}],
                max_tokens=max_tokens,
                timeout=PLANNER_TIMEOUT_SECONDS,
                allow_continuation=False,
                call_type="main_json",
                response_format=keep_fmt,
                temperature=keep_temp,
            )
        raise

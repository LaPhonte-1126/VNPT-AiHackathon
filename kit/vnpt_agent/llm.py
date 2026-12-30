"""Small LLM routing and resilient async call helpers."""
from __future__ import annotations

import asyncio
import os
import time
import weakref
from dataclasses import dataclass
from typing import Any, Callable

from openai import APIError, APITimeoutError, RateLimitError


TASK_TIMEOUT_SEC = max(120, int(os.environ.get("VNPT_TASK_TIMEOUT_SEC", "600")))
TASK_SOFT_BUDGET_SEC = max(60, TASK_TIMEOUT_SEC - 60)
MAX_STEPS = 85
_VALID_PRO_EFFORTS = {"low", "medium", "xhigh"}


def _safe_pro_effort(effort: str) -> str:
    low = (effort or "").strip().lower()
    if low in _VALID_PRO_EFFORTS:
        return low
    if low in ("high", "max"):
        return "xhigh"
    if low == "minimal":
        return "low"
    return ""


class GatewayPacer:
    def __init__(self) -> None:
        self.window = 60.0
        self.rpm = int(os.environ.get("VNPT_PACER_RPM", "0"))
        self.tpm = int(os.environ.get("VNPT_PACER_TPM", "190000"))
        self.model_tpm = {"flash": 80000, "swift": 66700, "pro": 53300}
        self.enabled = os.environ.get("VNPT_PACER", "1") != "0"
        self.pace_tpm = os.environ.get("VNPT_PACER_TPM_SLEEP", "0") == "1"
        self.events: list[dict] = []
        self.cooldown_until: dict[str, float] = {}
        self.consec_429: dict[str, int] = {}
        self._locks: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()

    def _lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if loop not in self._locks:
            self._locks[loop] = asyncio.Lock()
        return self._locks[loop]

    def cooldown_left(self, model: str) -> float:
        return max(0.0, self.cooldown_until.get(model, 0.0) - time.monotonic())

    def mark_429(self, model: str, wait_sec: float, *, match_pending: bool = True, err_text: str = "") -> None:
        wait = float(wait_sec)
        self.consec_429[model] = self.consec_429.get(model, 0) + 1
        text = (err_text or "").lower()
        daily = ("daily" in text) or ("quota" in text and "day" in text)
        if daily:
            wait = max(wait, 600.0)
        elif self.consec_429[model] >= 3:
            wait = max(wait, 45.0)
        self.cooldown_until[model] = time.monotonic() + wait
        if not match_pending:
            return
        # HTTP 429 hit RPM but consumed 0 tokens; settle latest pending reservation in-place.
        for entry in reversed(self.events):
            if entry["model"] == model and not entry.get("recorded"):
                entry["tokens"] = 0
                entry["recorded"] = True
                return

    def note_success(self, model: str) -> None:
        self.consec_429[model] = 0

    def record_usage(self, model: str, total_tokens: int, *, role: str = "", match_pending: bool = True) -> None:
        if total_tokens > 0:
            self.consec_429[model] = 0
        if not self.enabled:
            return
        now = time.monotonic()
        if match_pending:
            for entry in reversed(self.events):
                if entry["model"] == model and not entry.get("recorded"):
                    entry["tokens"] = total_tokens
                    entry["recorded"] = True
                    return
        self.events.append({"ts": now, "model": model, "role": role, "tokens": total_tokens, "recorded": True})

    def reset(self) -> None:
        self.events.clear()
        self.cooldown_until.clear()
        self.consec_429.clear()

    def _wait_for_budget(self, current: int, est: int, limit: int, now: float, role: str = "") -> float:
        if current + est <= limit:
            return 0.0
        acc = current
        for e in sorted(self.events, key=lambda x: x["ts"]):
            if role and e["role"] != role:
                continue
            acc -= e["tokens"]
            if acc + est <= limit:
                return max(0.0, e["ts"] + self.window - now)
        return self.window

    async def acquire(self, model: str, est_tokens: int = 2000, *, remaining_sec: float = 300.0, role: str = "") -> float:
        if not self.enabled:
            return 0.0
        est = max(500, est_tokens)
        slept = 0.0
        while True:
            async with self._lock():
                now = time.monotonic()
                self.events[:] = [e for e in self.events if now - e["ts"] < self.window]
                need = self.cooldown_left(model)
                total_tokens = sum(e["tokens"] for e in self.events)
                role_tokens = sum(e["tokens"] for e in self.events if e["role"] == role) if role else 0
                if self.rpm > 0 and len(self.events) >= self.rpm:
                    oldest = min(e["ts"] for e in self.events)
                    need = max(need, oldest + self.window - now)
                if self.pace_tpm:
                    need = max(need, self._wait_for_budget(total_tokens, est, self.tpm, now))
                    if role:
                        need = max(need, self._wait_for_budget(role_tokens, est, self.model_tpm.get(role, self.tpm), now, role))
                cap = max(0.0, remaining_sec - 25.0)
                if need <= 0 or cap <= 0:
                    self.events.append({"ts": now, "model": model, "role": role, "tokens": est, "recorded": False})
                    return slept
            wait = min(need, 5.0)
            if slept + wait > cap:
                wait = max(0.0, cap - slept)
            if wait <= 0:
                async with self._lock():
                    self.events.append({"ts": time.monotonic(), "model": model, "role": role, "tokens": est, "recorded": False})
                return slept
            await asyncio.sleep(wait)
            slept += wait
            if slept >= cap:
                async with self._lock():
                    self.events.append({"ts": time.monotonic(), "model": model, "role": role, "tokens": est, "recorded": False})
                return slept


pacer = GatewayPacer()


def pick_models(raw_env: str | None, fallback_model: str) -> dict[str, str]:
    """Parse VNPTAI_MODELS into flash, swift, and pro routes."""
    items = [item.strip() for item in (raw_env or "").split(",") if item.strip()]
    fallback = fallback_model.strip() if isinstance(fallback_model, str) else ""
    if not items and fallback:
        items = [fallback]
    if not items:
        items = [""]

    def find(substring: str) -> str:
        lowered = substring.lower()
        # exact token/suffix match first, then substring fallback
        for item in items:
            low = item.lower()
            if low == f"v-{lowered}" or low.endswith(f"/v-{lowered}") or low == lowered:
                return item
        return next((item for item in items if lowered in item.lower()), fallback or items[0])

    return {
        "flash": find("flash"),
        "swift": find("swift"),
        "pro": find("pro"),
    }


def rate_limit_wait(exc: Exception, attempt: int, remaining_sec: float) -> float:
    """Wait until the next minute boundary, within the remaining task budget."""
    is_rate_limit = isinstance(exc, RateLimitError)
    status = getattr(exc, "status_code", None)
    if not is_rate_limit and status != 429:
        return 0.0
    del attempt
    boundary_wait = max(3.0, 62.0 - time.localtime().tm_sec)
    return min(boundary_wait, max(0.0, remaining_sec - 25.0))


@dataclass
class RouteState:
    step: int
    route_mode: str
    last_tool: str = ""
    has_image: bool = False
    recent_errors: int = 0
    pro_turns: int = 0
    pro_turn_cap: int = 24
    remaining_sec: float = 540.0
    after_ocr: bool = False
    after_pin: bool = False
    verify_now: bool = False
    repeated_action: bool = False
    exec_issue: str = ""
    cooldown_until: dict[str, float] | None = None
    has_gui: bool = False  # kept for backward compat; routing uses actual turn work
    after_length_trunc: bool = False


def _alt_pool(selected: str, models: dict[str, str], cooldown_until: dict[str, float] | None = None, *, remaining_sec: float = 300.0, allow_flash: bool = True) -> tuple[str, str]:
    """Cross-pool alternate for 429 failover: pro<->swift (flash only when explicitly allowed)."""
    role = _model_role(selected, models)
    order = {"pro": ("swift", "flash"), "swift": ("pro", "flash"), "flash": ("swift", "pro")}.get(role, ())
    now = time.monotonic()
    for alt_role in order:
        if alt_role == "flash" and not allow_flash:
            continue
        alt = models.get(alt_role, "")
        if alt and alt != selected and _effective_cooldown_left(alt, cooldown_until) <= 0.0:
            if alt_role == "flash" and not allow_flash:
                continue
            return alt, "low" if alt_role == "pro" else ""
    return "", ""


def is_critical_route(st: RouteState) -> bool:
    """Rows 1-5 are pro-critical; row 6 (normal execution) is not."""
    gui_active = st.last_tool == "gui_act"
    return bool(
        st.step == 1
        or st.after_pin
        or st.verify_now
        or st.last_tool == "finish"
        or st.has_image
        or gui_active
        or st.recent_errors >= 1
        or st.repeated_action
        or st.exec_issue
        or st.last_tool == "extract_vision"
        or st.after_ocr
    )


def _allow_flash(models: dict[str, str], cooldown_until: dict[str, float] | None, remaining_sec: float = 300.0, *, critical: bool = False) -> bool:
    # Main loop must never fail over to v-flash; kept only for non-main-loop callers.
    return False


def _model_role(name: str, alt_models: dict[str, str] | None = None) -> str:
    """Detect model role: exact match against alt_models first, substring fallback."""
    if alt_models:
        for role, value in alt_models.items():
            if value and name == value:
                return role
    lowered = name.lower()
    if "pro" in lowered:
        return "pro"
    if "swift" in lowered:
        return "swift"
    if "flash" in lowered:
        return "flash"
    return ""


def _effective_cooldown_left(model: str, cooldown_until: dict[str, float] | None) -> float:
    now = time.monotonic()
    local_cd = (cooldown_until.get(model, 0.0) - now) if cooldown_until else 0.0
    shared_cd = pacer.cooldown_left(model)
    return max(0.0, local_cd, shared_cd)


def should_hold_pro(st: RouteState) -> bool:
    """Rows 1-4 wait for pro briefly (capped at hold_pro_cap), except row 1 when remaining < 100s."""
    gui_active = st.last_tool == "gui_act"
    row1 = st.step == 1 or st.after_pin
    row2 = st.verify_now or st.last_tool == "finish"
    row3 = st.has_image or gui_active
    row4 = st.recent_errors >= 1 or st.repeated_action or bool(st.exec_issue)
    if row1 and st.remaining_sec < 100.0:
        return False
    return bool(row1 or row2 or row3 or row4)


def choose_model(
    st: RouteState,
    models: dict[str, str],
) -> tuple[str, str, str]:
    """Choose model by the single decision table (top-down, first match wins)."""
    if st.route_mode == "pro" and models.get("pro"):
        pro_eff = "low" if (st.after_length_trunc or st.remaining_sec < 180.0) else ("xhigh" if st.step == 1 and st.remaining_sec >= 120.0 else "medium")
        return models["pro"], pro_eff, "forced pro route"
    chosen = models["swift"]
    effort = ""
    reason = "row6 normal execution"
    gui_active = st.last_tool == "gui_act"
    row1 = st.step == 1 or st.after_pin
    row2 = st.verify_now or st.last_tool == "finish"
    row3 = st.has_image or gui_active
    row4 = st.recent_errors >= 1 or st.repeated_action or bool(st.exec_issue)
    row5 = st.last_tool == "extract_vision" or st.after_ocr

    if row1:
        chosen = models["pro"]
        if st.after_length_trunc or st.remaining_sec < 120.0:
            effort = "low"
        elif st.step == 1:
            effort = "xhigh"
        else:
            effort = "medium"
        reason = "row1 step1/after_pin"
    elif row2:
        chosen = models["pro"]
        effort = "low" if (st.after_length_trunc or st.remaining_sec < 200.0) else "medium"
        reason = "row2 verify/finish"
    elif row3:
        if st.pro_turns < st.pro_turn_cap:
            chosen = models["pro"]
            effort = "low"
            reason = "row3 image/gui turn"
        else:
            chosen = models["swift"]
            effort = ""
            reason = "row3 gui pro-turn cap reached"
    elif row4:
        chosen = models["pro"]
        effort = "low" if (st.after_length_trunc or st.step > 4 or st.remaining_sec < 240.0) else "medium"
        if st.exec_issue:
            reason = f"exec issue ({st.exec_issue})"
        elif st.repeated_action:
            reason = "repeated identical action"
        else:
            reason = "error recovery"
    elif row5:
        if st.pro_turns < st.pro_turn_cap:
            chosen = models["pro"]
            effort = "medium" if (st.step <= 4 and st.remaining_sec >= 240.0 and not st.after_length_trunc) else "low"
            reason = "row5 after extract_vision"
        else:
            chosen = models["swift"]
            effort = ""
            reason = "row5 ocr pro-turn cap reached"
    else:
        chosen = models["swift"]
        effort = ""
        reason = "row6 normal execution"

    # 429 failover (main loop blocks flash completely).
    cd_left = _effective_cooldown_left(chosen, st.cooldown_until)
    if cd_left > 0.0:
        if chosen == models.get("pro"):
            # Row 1 special: if remaining < 100s then fall to swift.
            row1_fallback_swift = row1 and st.remaining_sec < 100.0
            # Row 5: wait short or fall to swift if pro busy.
            row5_fallback_swift = row5
            hold_cap = 8.0 if (row1 or row2) else 5.0
            if (not row1_fallback_swift) and (not row5_fallback_swift) and should_hold_pro(st) and cd_left <= hold_cap and st.remaining_sec - cd_left >= 60.0:
                return chosen, effort, reason + " (hold pro)"
            alt, alt_effort = _alt_pool(chosen, models, cooldown_until=st.cooldown_until, allow_flash=False)
            if alt:
                return alt, alt_effort, reason + " (429 failover)"
        else:
            # Row 6: avoid burning v-pro RPM/quota on brief swift cooldowns (<=12s);
            # only fail over to v-pro when swift has a long/daily cooldown (>12s) and pro budget remains.
            if cd_left > 12.0 and st.pro_turns < st.pro_turn_cap:
                alt, alt_effort = _alt_pool(chosen, models, cooldown_until=st.cooldown_until, allow_flash=False)
                if alt and _model_role(alt, models) == "pro":
                    return alt, alt_effort, reason + " (429 failover)"
            # Brief swift cooldown (or pro unavailable) -> keep swift; call_llm sleeps briefly through cooldown.
            return chosen, effort, reason + " (wait swift)"
    return chosen, effort, reason


def _status_code(exc: BaseException) -> int | None:
    value = getattr(exc, "status_code", None)
    return value if isinstance(value, int) else None


async def call_llm(
    client,
    model: str,
    messages: list[dict],
    tools: list[dict] | None,
    *,
    effort: str = "",
    max_tokens: int = 4096,
    remaining_sec: float = 300.0,
    fallback_model: str = "",
    route_reason: str = "",
    cooldown_until: dict[str, float] | None = None,
    alt_models: dict[str, str] | None = None,
    allow_flash_on_failover: bool = True,
    hold_pro_on_429: bool = False,
    hold_pro_cap: float = 8.0,
    env_get: Callable[[str, str], str] | None = None,
) -> tuple[Any, str, str, float, bool]:
    """Call the chat completions API with bounded retries and timeout fallback."""
    del route_reason
    started = time.monotonic()
    actual_model = model
    actual_effort = effort

    def _env(key: str, default: str = "") -> str:
        if env_get is not None:
            return env_get(key, default)
        return os.environ.get(key, default)

    # Single cooldown wait path (counted in llm_sec): hold pro on critical rows, or wait briefly for swift on short 429 cooldowns.
    if cooldown_until is not None:
        cd_left = _effective_cooldown_left(actual_model, cooldown_until)
        if hold_pro_on_429 and 0.0 < cd_left <= hold_pro_cap and (remaining_sec - cd_left) >= 60.0:
            await asyncio.sleep(cd_left)
        elif (not hold_pro_on_429) and _model_role(actual_model, alt_models) == "swift" and 0.0 < cd_left <= 12.0 and (remaining_sec - cd_left) >= 60.0:
            await asyncio.sleep(cd_left)

    def timeout_cap() -> float:
        base = (75.0 if actual_effort == "xhigh" else 52.0) if "pro" in actual_model.lower() else 50.0
        left = max(0.0, remaining_sec - (time.monotonic() - started))
        return min(base, max(12.0, left - 15.0))

    def sampling_kwargs(selected_model: str) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        role = _model_role(selected_model, alt_models)
        if role == "pro":
            kwargs["temperature"] = float(_env("VNPT_PRO_TEMP", "0"))
        elif role == "swift":
            kwargs["temperature"] = float(_env("VNPT_SWIFT_TEMP", "0"))
        else:
            kwargs["temperature"] = 0.0
        top_p = _env("VNPT_TOP_P", "")
        if top_p and top_p.strip():
            kwargs["top_p"] = float(top_p)

        if role != "pro":
            thinking_env = "VNPT_FLASH_THINKING" if role == "flash" else "VNPT_SWIFT_THINKING"
            default_think = "0" if role == "flash" else "1"
            if _env(thinking_env, default_think) != "1":
                kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": False}}
        elif actual_effort:
            safe_e = _safe_pro_effort(actual_effort)
            if safe_e:
                kwargs["reasoning_effort"] = safe_e
        return kwargs

    for attempt in range(1, 4):
        call_kwargs: dict[str, Any] = {
            "model": actual_model,
            "messages": messages,
            "max_tokens": max_tokens,
            "timeout": timeout_cap(),
        }
        if tools is not None:
            call_kwargs["tools"] = tools
        call_kwargs.update(sampling_kwargs(actual_model))
        if "reasoning_effort" not in call_kwargs and actual_effort and _model_role(actual_model, alt_models) == "pro":
            safe_e = _safe_pro_effort(actual_effort)
            if safe_e:
                call_kwargs["reasoning_effort"] = safe_e
        if _model_role(actual_model, alt_models) == "flash":
            call_kwargs["max_tokens"] = min(max_tokens, 4096)

        est = 0
        for m in messages:
            c = m.get("content", "")
            if isinstance(c, list):
                for part in c:
                    if isinstance(part, dict) and part.get("type") == "image_url":
                        est += 1500
                    else:
                        est += len(str(part)) // 4
            else:
                est += len(str(c)) // 4
        est_tokens = max(500, est)
        # Do NOT proactively sleep on estimated TPM in call_llm (throttled -n 2 to 15-48s/step in b0023).
        # GatewayPacer gates OCR bursts in vision.py; main turns rely on real 429 cooldown + instant failover.

        try:
            response = await client.chat.completions.create(**call_kwargs)
            elapsed = time.monotonic() - started
            usage = getattr(response, "usage", None)
            total = 0
            if usage is not None:
                total = getattr(usage, "total_tokens", None) or ((getattr(usage, "prompt_tokens", 0) or 0) + (getattr(usage, "completion_tokens", 0) or 0))
            if total:
                pacer.record_usage(actual_model, int(total), role=_model_role(actual_model, alt_models), match_pending=False)
            pacer.note_success(actual_model)
            return response, actual_model, actual_effort, elapsed, False
        except (APITimeoutError, asyncio.TimeoutError, OSError):
            pacer.record_usage(actual_model, 0, role=_model_role(actual_model, alt_models), match_pending=False)
            elapsed = time.monotonic() - started
            fb_model, fb_effort = "", ""
            if alt_models:
                fb_model, fb_effort = _alt_pool(
                    actual_model, alt_models, cooldown_until=cooldown_until,
                    allow_flash=(allow_flash_on_failover and _allow_flash(
                        alt_models, cooldown_until, max(0.0, remaining_sec - elapsed),
                        critical=not allow_flash_on_failover)))
            elif fallback_model and fallback_model != actual_model:
                fb_model, fb_effort = fallback_model, ""
            if not fb_model or remaining_sec - elapsed < 35.0:
                raise
            actual_model = fb_model
            actual_effort = fb_effort
            fallback_timeout = min(30.0, max(12.0, remaining_sec - elapsed - 15.0))
            call_kwargs = {
                "model": actual_model,
                "messages": messages,
                "max_tokens": max_tokens,
                "timeout": fallback_timeout,
            }
            if tools is not None:
                call_kwargs["tools"] = tools
            call_kwargs.update(sampling_kwargs(actual_model))
            fb_role = _model_role(actual_model, alt_models)
            if fb_role == "pro":
                call_kwargs["reasoning_effort"] = "low"
            elif fb_role == "swift":
                call_kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": False}}
                call_kwargs["max_tokens"] = min(max_tokens, 4096)
            elif fb_role == "flash":
                call_kwargs["max_tokens"] = min(max_tokens, 4096)
            try:
                response = await client.chat.completions.create(**call_kwargs)
                elapsed2 = time.monotonic() - started
                usage = getattr(response, "usage", None)
                total = 0
                if usage is not None:
                    total = getattr(usage, "total_tokens", None) or ((getattr(usage, "prompt_tokens", 0) or 0) + (getattr(usage, "completion_tokens", 0) or 0))
                pacer.record_usage(actual_model, int(total or 0), role=_model_role(actual_model, alt_models), match_pending=False)
                pacer.note_success(actual_model)
                return response, actual_model, actual_effort, elapsed2, True
            except (RateLimitError, APIError) as exc:
                if not (isinstance(exc, RateLimitError) or _status_code(exc) == 429):
                    pacer.record_usage(actual_model, 0, role=_model_role(actual_model, alt_models), match_pending=False)
                    raise
                fb_wait = max(rate_limit_wait(exc, 1, max(0.0, remaining_sec - elapsed)), 5.0)
                pacer.mark_429(fb_model, fb_wait, match_pending=False, err_text=str(exc))
                if cooldown_until is not None:
                    cooldown_until[fb_model] = pacer.cooldown_until.get(fb_model, time.monotonic() + fb_wait)
                return _empty_timeout_response(), fb_model, fb_effort, time.monotonic() - started, True
            except (APITimeoutError, asyncio.TimeoutError, OSError):
                pacer.record_usage(actual_model, 0, role=_model_role(actual_model, alt_models), match_pending=False)
                return _empty_timeout_response(), actual_model, actual_effort, time.monotonic() - started, True
        except (RateLimitError, APIError) as exc:
            status_code = _status_code(exc)
            err_low = str(exc).lower()
            is_429 = isinstance(exc, RateLimitError) or status_code == 429
            is_5xx = status_code in (500, 502, 503, 504)
            is_vk_expired = (status_code == 400 and "virtual key expired" in err_low)
            if not is_429 and not is_5xx and not is_vk_expired:
                pacer.record_usage(actual_model, 0, role=_model_role(actual_model, alt_models), match_pending=False)
                raise
            elapsed = time.monotonic() - started
            left = max(0.0, remaining_sec - elapsed)
            if is_5xx or is_vk_expired:
                pacer.record_usage(actual_model, 0, role=_model_role(actual_model, alt_models), match_pending=False)
                if is_5xx:
                    pacer.mark_429(actual_model, 15.0, match_pending=False, err_text=str(exc))
                    if cooldown_until is not None:
                        cooldown_until[actual_model] = time.monotonic() + 15.0
                if attempt >= 3:
                    raise
                backoff = min((2.0 if is_vk_expired else 2.5) * attempt, max(0.0, left - 25.0))
                if backoff > 0:
                    await asyncio.sleep(backoff)
                if alt_models:
                    alt, alt_effort = _alt_pool(actual_model, alt_models, cooldown_until=cooldown_until, allow_flash=False)
                    if alt and _effective_cooldown_left(alt, cooldown_until) <= 0.0:
                        actual_model = alt
                        actual_effort = alt_effort
                continue
            wait = rate_limit_wait(exc, attempt, left)
            pacer.mark_429(actual_model, max(wait, 5.0), match_pending=False, err_text=str(exc))
            actual_cd = pacer.cooldown_until.get(actual_model, time.monotonic() + max(wait, 5.0))
            if cooldown_until is not None:
                cooldown_until[actual_model] = actual_cd
            if attempt >= 3:
                pacer.record_usage(actual_model, 0, role=_model_role(actual_model, alt_models), match_pending=False)
                raise
            # If model is tripped (daily quota / multi-minute lockout), don't hold; fail over immediately.
            tripped = actual_cd > time.monotonic() + 180.0
            hold_pro = (not tripped and hold_pro_on_429 and _model_role(actual_model, alt_models) == "pro"
                        and wait <= hold_pro_cap and left - wait >= 60.0)
            if (not hold_pro) and attempt < 3 and (wait > 4.0 or tripped) and alt_models:
                alt, alt_effort = _alt_pool(actual_model, alt_models, cooldown_until=cooldown_until,
                                            allow_flash=(allow_flash_on_failover and _allow_flash(alt_models, cooldown_until, left, critical=not allow_flash_on_failover)))
                if alt and _effective_cooldown_left(alt, cooldown_until) <= 0.0:
                    actual_model = alt
                    actual_effort = alt_effort
                    continue
            if wait > 0 and not tripped:
                await asyncio.sleep(wait if hold_pro else (min(wait, 6.0) if (attempt < 3 and alt_models) else min(wait, 12.0)))
            elif tripped:
                # daily/quota trip: fail over immediately if possible, else stop retrying this model
                if alt_models:
                    alt, alt_effort = _alt_pool(actual_model, alt_models, cooldown_until=cooldown_until,
                                                allow_flash=(allow_flash_on_failover and _allow_flash(alt_models, cooldown_until, left, critical=not allow_flash_on_failover)))
                    if alt and _effective_cooldown_left(alt, cooldown_until) <= 0.0:
                        actual_model = alt
                        actual_effort = alt_effort
                        continue
                pacer.record_usage(actual_model, 0, role=_model_role(actual_model, alt_models), match_pending=False)
                raise
            if (not hold_pro) and alt_models:
                alt, alt_effort = _alt_pool(actual_model, alt_models, cooldown_until=cooldown_until,
                                            allow_flash=(allow_flash_on_failover and _allow_flash(alt_models, cooldown_until, left, critical=not allow_flash_on_failover)))
                if alt and _effective_cooldown_left(alt, cooldown_until) <= 0.0:
                    actual_model = alt
                    actual_effort = alt_effort

    raise RuntimeError("LLM retry loop exited unexpectedly")


def _empty_timeout_response() -> Any:
    """Placeholder is only used after a timeout fallback; callers may still inspect/raise."""
    return None

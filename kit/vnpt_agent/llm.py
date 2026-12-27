"""Small LLM routing and resilient async call helpers."""
from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass
from typing import Any

from openai import APIError, APITimeoutError, RateLimitError


TASK_TIMEOUT_SEC = max(120, int(os.environ.get("VNPT_TASK_TIMEOUT_SEC", "600")))
TASK_SOFT_BUDGET_SEC = max(60, TASK_TIMEOUT_SEC - 60)
MAX_STEPS = 75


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


def _alt_pool(selected: str, models: dict[str, str], cooldown_until: dict[str, float] | None = None) -> tuple[str, str]:
    """Cross-pool alternate for 429 failover: pro<->swift<->flash, skipping cooling-down models."""
    role = _model_role(selected, models)
    order = {"pro": ("swift", "flash"), "swift": ("pro", "flash"), "flash": ("swift", "pro")}.get(role, ())
    now = time.monotonic()
    for alt_role in order:
        alt = models.get(alt_role, "")
        if alt and alt != selected and (not cooldown_until or cooldown_until.get(alt, 0.0) <= now):
            return alt, "low" if alt_role == "pro" else ""
    return "", ""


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


def choose_model(
    st: RouteState,
    models: dict[str, str],
) -> tuple[str, str, str]:
    """Choose a VNPT model and gateway-safe reasoning effort."""
    chosen = models["swift"]
    effort = ""
    reason = "clean standard turn"
    if st.route_mode == "pro":
        chosen = models["pro"]
        effort = "xhigh" if st.step == 1 or st.after_pin else ("medium" if st.recent_errors >= 1 or st.has_image else "low")
        reason = "forced pro route"
    elif st.verify_now:
        chosen = models["pro"]
        effort = "medium"
        reason = "verification turn"
    elif st.pro_turns >= st.pro_turn_cap and st.remaining_sec < 180.0:
        if st.recent_errors < 2 and not st.has_image:
            chosen = models["swift"]
            effort = ""
            reason = "pro-turn cap with low remaining time"
    elif st.step == 1 or st.after_pin:
        chosen = models["pro"]
        effort = "xhigh" if st.step == 1 and st.remaining_sec >= 120.0 else "medium"
        reason = "step 1 or after pin"
    elif st.has_image or st.recent_errors >= 1 or (st.repeated_action and st.pro_turns < st.pro_turn_cap):
        chosen = models["pro"]
        effort = "medium" if st.recent_errors >= 1 or st.repeated_action else "low"
        reason = ("repeated identical action" if st.repeated_action and st.pro_turns < st.pro_turn_cap
                  else ("image or error recovery" if st.has_image else "error recovery"))
    elif st.last_tool == "extract_vision" or st.after_ocr:
        if st.pro_turns < st.pro_turn_cap:
            chosen = models["pro"]
            effort = "low"
            reason = "OCR or vision follow-up"
        else:
            chosen = models["swift"]
            effort = ""
            reason = "vision pro-turn cap reached"
    elif st.exec_issue and st.pro_turns < st.pro_turn_cap:
        chosen = models["pro"]
        effort = "medium"
        reason = f"exec issue ({st.exec_issue})"
    # Cross-pool 429 failover: skip a cooling-down chosen model.
    if st.cooldown_until and st.cooldown_until.get(chosen, 0.0) > time.monotonic():
        alt, alt_effort = _alt_pool(chosen, models, cooldown_until=st.cooldown_until)
        if alt and (not st.cooldown_until or st.cooldown_until.get(alt, 0.0) <= time.monotonic()):
            chosen, effort = alt, alt_effort
            reason += " (429 failover)"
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
) -> tuple[Any, str, str, float, bool]:
    """Call the chat completions API with bounded retries and timeout fallback."""
    del route_reason
    started = time.monotonic()
    actual_model = model
    actual_effort = effort

    def timeout_cap() -> float:
        base = 48.0 if "pro" in actual_model.lower() else 35.0
        left = max(0.0, remaining_sec - (time.monotonic() - started))
        return min(base, max(12.0, left - 20.0))

    def sampling_kwargs(selected_model: str) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        role = _model_role(selected_model, alt_models)
        if role == "pro":
            kwargs["temperature"] = float(os.environ.get("VNPT_PRO_TEMP", "0"))
        elif role == "swift":
            kwargs["temperature"] = float(os.environ.get("VNPT_SWIFT_TEMP", "0"))
        else:
            kwargs["temperature"] = 0.0
        top_p = os.environ.get("VNPT_TOP_P")
        if top_p is not None and top_p.strip():
            kwargs["top_p"] = float(top_p)

        if role != "pro":
            thinking_env = "VNPT_FLASH_THINKING" if role == "flash" else "VNPT_SWIFT_THINKING"
            default_think = "0" if role == "flash" else "1"
            if os.environ.get(thinking_env, default_think) != "1":
                kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": False}}
        elif effort:
            kwargs["reasoning_effort"] = effort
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
            call_kwargs["reasoning_effort"] = actual_effort

        try:
            response = await client.chat.completions.create(**call_kwargs)
            elapsed = time.monotonic() - started
            return response, actual_model, actual_effort, elapsed, False
        except (APITimeoutError, asyncio.TimeoutError, OSError):
            elapsed = time.monotonic() - started
            if remaining_sec - elapsed >= 60.0 and fallback_model:
                actual_model = fallback_model
                actual_effort = ""
                fallback_timeout = min(35.0, max(12.0, remaining_sec - elapsed - 20.0))
                call_kwargs = {
                    "model": actual_model,
                    "messages": messages,
                    "max_tokens": max_tokens,
                    "timeout": fallback_timeout,
                }
                if tools is not None:
                    call_kwargs["tools"] = tools
                call_kwargs.update(sampling_kwargs(actual_model))
                try:
                    response = await client.chat.completions.create(**call_kwargs)
                    return response, actual_model, actual_effort, time.monotonic() - started, True
                except (APITimeoutError, asyncio.TimeoutError, OSError):
                    return _empty_timeout_response(), actual_model, actual_effort, time.monotonic() - started, True
            raise
        except (RateLimitError, APIError) as exc:
            is_429 = isinstance(exc, RateLimitError) or _status_code(exc) == 429
            if not is_429:
                raise
            if attempt >= 3:
                raise
            elapsed = time.monotonic() - started
            left = max(0.0, remaining_sec - elapsed)
            wait = rate_limit_wait(exc, attempt, left)
            if cooldown_until is not None:
                cooldown_until[actual_model] = time.monotonic() + max(wait, 5.0)
            if attempt < 3 and wait > 10.0 and alt_models:
                alt, alt_effort = _alt_pool(actual_model, alt_models, cooldown_until=cooldown_until)
                if alt and (cooldown_until or {}).get(alt, 0.0) <= time.monotonic():
                    actual_model = alt
                    actual_effort = alt_effort
                    continue
            await asyncio.sleep(wait)

    raise RuntimeError("LLM retry loop exited unexpectedly")


def _empty_timeout_response() -> Any:
    """Placeholder is only used after a timeout fallback; callers may still inspect/raise."""
    return None

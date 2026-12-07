"""Single entry point for all LLM calls in the pipeline.

Models are selected per-task. Defaults live in MODELS below. Pass `model=`
explicitly to override (used by the --model CLI flag for experimentation).

Calls inside `with llm.run_context(step_dir):` are persisted as JSON to
`<step_dir>/llm_calls/<task>_<ms>.json` for debugging and replay. Outside
a run_context, persistence is a no-op (e.g., during tests).
"""

import contextvars
import hashlib
import json
import os
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import litellm
from litellm import ModelResponse

# Canonical model assignments. Edit here for permanent swaps.
MODELS: dict[str, str] = {
    "essay_single":   "openrouter/deepseek/deepseek-v4.1-flash-1017",
    "essay_multi":    "openrouter/deepseek/deepseek-v4.1-flash-1017",
    "style_profile":  "openrouter/deepseek/deepseek-v4.1-flash-1017",
    "sponsor_filter": "openrouter/deepseek/deepseek-v4.1-flash-1017",
    "frame_classify": "openrouter/deepseek/deepseek-v4.1-flash-1017",
    "diarize_helper": "openrouter/deepseek/deepseek-v4.1-flash-1017",
    "place_images":   "openrouter/deepseek/deepseek-v4.1-flash-1017",
    "score":          "openrouter/deepseek/deepseek-v4-pro-0813",
    "summarize":      "openrouter/deepseek/deepseek-v4.1-flash-1017",
}

# Models that reason by default. Our prompts and max_tokens budgets were tuned
# for non-reasoning models, so hidden reasoning can exhaust max_tokens and
# return empty content. Disable it unless the caller passes its own setting.
REASONING_OFF_MODELS: set[str] = {
    "openrouter/deepseek/deepseek-v4.1-flash-1017",
}


# Per-token prices (USD) for models LiteLLM's price table doesn't know yet, so
# persisted llm_calls carry cost_usd. Source: OpenRouter /api/v1/models.
CUSTOM_PRICES: dict[str, tuple[float, float]] = {
    "openrouter/deepseek/deepseek-v4.1-flash-1017": (0.02e-6, 0.20e-6),
    "openrouter/deepseek/deepseek-v4-pro-0813": (0.30e-6, 4.40e-6),
}


def _register_custom_prices() -> None:
    entries: dict[str, dict[str, Any]] = {}
    for model, (input_cost, output_cost) in CUSTOM_PRICES.items():
        info = {
            "input_cost_per_token": input_cost,
            "output_cost_per_token": output_cost,
            "litellm_provider": "openrouter",
            "mode": "chat",
        }
        entries[model] = info
        # Responses report the model without the "openrouter/" prefix.
        entries[model.removeprefix("openrouter/")] = info
    litellm.register_model(entries)


_register_custom_prices()


# HTTP statuses that mean "our account can't make calls right now" rather than
# "this video is bad": bad/revoked key, out of credits, rate limited.
ACCOUNT_ERROR_STATUSES = {401, 402, 429}
ACCOUNT_ERROR_MARKERS = (
    "insufficient credits",
    "exceed your available credits",
    "in_flight_budget_exhausted",
    "user not found",
    "payment required",
    "insufficient_quota",
    "credit balance",
)


def _status_code(exc: BaseException) -> int | None:
    for candidate in (exc, getattr(exc, "response", None)):
        code = getattr(candidate, "status_code", None)
        if isinstance(code, int):
            return code
    return None


def is_account_error(exc: BaseException) -> bool:
    """True if `exc` (or anything in its cause chain) is a key/billing/rate-limit error.

    Work hitting these should be paused and retried later, never marked as a
    permanent failure of the video being processed.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if _status_code(current) in ACCOUNT_ERROR_STATUSES:
            return True
        message = str(current).lower()
        if any(marker in message for marker in ACCOUNT_ERROR_MARKERS):
            return True
        current = current.__cause__ or current.__context__
    return False


def _reasoning_on_tasks() -> set[str]:
    """Tasks that keep reasoning on, from LLM_REASONING_TASKS (comma-separated, or "all")."""
    raw = os.environ.get("LLM_REASONING_TASKS", "")
    return {t.strip() for t in raw.split(",") if t.strip()}


def _apply_model_defaults(task: str, model: str, kwargs: dict[str, Any]) -> None:
    kwargs.setdefault("timeout", 120)
    on_tasks = _reasoning_on_tasks()
    if (
        model in REASONING_OFF_MODELS
        and task not in on_tasks
        and "all" not in on_tasks
        and "reasoning_effort" not in kwargs
    ):
        extra_body = dict(kwargs.get("extra_body") or {})
        extra_body.setdefault("reasoning", {"enabled": False})
        kwargs["extra_body"] = extra_body


_step_dir: contextvars.ContextVar[Path | None] = contextvars.ContextVar(
    "step_dir", default=None
)


@contextmanager
def run_context(step_dir: Path) -> Generator[None, None, None]:
    """Persist LLM calls inside this block to `<step_dir>/llm_calls/`."""
    token = _step_dir.set(Path(step_dir))
    try:
        yield
    finally:
        _step_dir.reset(token)


def current_step_dir() -> Path | None:
    """Return the active run_context step_dir, or None if not inside one.

    Use this when spawning worker threads/tasks: capture the value in the
    parent and re-enter `run_context(captured)` inside each worker, since
    ContextVar values are not propagated to threads automatically.
    """
    return _step_dir.get()


def complete(
    task: str,
    messages: list[dict[str, Any]],
    *,
    model: str | None = None,
    **kwargs: Any,
) -> ModelResponse:
    """Non-streaming LLM call. Returns the full litellm ModelResponse."""
    resolved = model or MODELS[task]
    _apply_model_defaults(task, resolved, kwargs)
    t0 = time.monotonic()
    response = litellm.completion(model=resolved, messages=messages, **kwargs)
    wall_ms = int((time.monotonic() - t0) * 1000)
    _persist(task, resolved, messages, kwargs, response, wall_ms=wall_ms)
    return response


def stream(
    task: str,
    messages: list[dict[str, Any]],
    *,
    model: str | None = None,
    **kwargs: Any,
) -> Generator[str, None, None]:
    """Streaming LLM call. Yields delta strings.

    Used for long-running essay/place_images requests to avoid the
    non-streaming long-request timeout. Persists the assembled response
    after the stream drains.
    """
    resolved = model or MODELS[task]
    _apply_model_defaults(task, resolved, kwargs)
    t0 = time.monotonic()
    response = litellm.completion(
        model=resolved, messages=messages, stream=True, **kwargs
    )
    chunks: list[Any] = []
    for chunk in response:
        chunks.append(chunk)
        delta = chunk.choices[0].delta.content
        if delta:
            yield delta
    wall_ms = int((time.monotonic() - t0) * 1000)
    assembled = litellm.stream_chunk_builder(chunks, messages=messages)
    if assembled is not None:
        _persist(task, resolved, messages, kwargs, assembled, wall_ms=wall_ms)


def _safe_completion_cost(response: ModelResponse) -> float | None:
    """Best-effort wrapper around litellm.completion_cost.

    Returns None for self-hosted models, models with stale pricing data,
    or any other case where litellm cannot price the call.
    """
    try:
        return litellm.completion_cost(completion_response=response)
    except Exception:
        return None


def _persist(
    task: str,
    resolved_model: str,
    messages: list[dict[str, Any]],
    kwargs: dict[str, Any],
    response: ModelResponse,
    *,
    wall_ms: int | None = None,
) -> None:
    step_dir = _step_dir.get()
    if step_dir is None:
        return

    calls_dir = step_dir / "llm_calls"
    calls_dir.mkdir(parents=True, exist_ok=True)

    timestamp_ms = int(time.time() * 1000)
    path = calls_dir / f"{task}_{timestamp_ms}.json"

    usage = getattr(response, "usage", None)
    payload = {
        "task": task,
        "model": resolved_model,
        "timestamp_ms": timestamp_ms,
        "wall_ms": wall_ms,
        "cost_usd": _safe_completion_cost(response),
        "request_id": _extract_request_id(response),
        "input_tokens": getattr(usage, "prompt_tokens", None) if usage else None,
        "output_tokens": (
            getattr(usage, "completion_tokens", None) if usage else None
        ),
        "messages": _strip_image_bytes(messages),
        "kwargs": _serialize_kwargs(kwargs),
        "response": response.model_dump() if hasattr(response, "model_dump") else None,
    }
    path.write_text(json.dumps(payload, indent=2, default=str))


def _extract_request_id(response: ModelResponse) -> str | None:
    """Pull the provider's request ID from response headers if present.

    LiteLLM nests provider headers in `_hidden_params['additional_headers']`
    with an `llm_provider-` prefix. Anthropic uses `request-id`; OpenAI uses
    `x-request-id`.
    """
    hidden = getattr(response, "_hidden_params", None) or {}
    headers = hidden.get("additional_headers") or {}
    return (
        headers.get("llm_provider-request-id")
        or headers.get("llm_provider-x-request-id")
        or headers.get("request-id")
        or headers.get("x-request-id")
    )


def _strip_image_bytes(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Replace base64 image data URLs with size+hash references.

    Leaves https:// URLs alone. Avoids storing tens of MB of redundant
    image bytes in persisted call logs (frames are already on S3).
    """
    out: list[dict[str, Any]] = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            new_content = [_strip_image_block(block) for block in content]
            out.append({**msg, "content": new_content})
        else:
            out.append(msg)
    return out


def _strip_image_block(block: Any) -> Any:
    if not isinstance(block, dict):
        return block
    if block.get("type") != "image_url":
        return block
    url_obj = block.get("image_url") or {}
    url = url_obj.get("url", "")
    if not url.startswith("data:"):
        return block

    try:
        header, b64 = url.split(",", 1)
    except ValueError:
        return block

    raw = b64.encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()[:16]
    size_kb = len(raw) * 3 // 4 // 1024  # rough decoded size
    placeholder = f"<base64 image, sha256:{digest}, ~{size_kb}kb>"
    return {
        **block,
        "image_url": {**url_obj, "url": placeholder, "_stripped_header": header},
    }


def _serialize_kwargs(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Make kwargs JSON-serializable (strip unhashable / non-serializable values)."""
    out: dict[str, Any] = {}
    for k, v in kwargs.items():
        try:
            json.dumps(v)
            out[k] = v
        except (TypeError, ValueError):
            out[k] = repr(v)
    return out

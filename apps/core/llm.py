"""One door to the language model for everything Nasuru AI does.

Why a shared module rather than each app calling the SDK:

* **Tiers, not model names, at call sites.** A call site says what kind of work
  it is doing (``extract``, ``write``, ``judge``); settings decide which model
  that is. Swapping a model is a settings change, not a code search.
* **Structured output is validated, always.** Callers pass a Pydantic model and
  get an instance back, or an exception. Nothing downstream ever sees raw JSON
  the model invented.
* **Errors are classified.** The job queue retries :class:`LlmTransientError`
  and dead-letters :class:`LlmPermanentError`; it never string-matches SDK
  exceptions (docs/nasuru-ai/job-queue.md §3.6).
* **Every call is metered.** Tokens, latency and outcome land in ``LlmCall``,
  which is what the per-candidate cost ledger and the budget alerts read.
* **Tests never reach the network.** ``AI_LLM_BACKEND = "fake"`` swaps in
  :class:`FakeLlm`, which returns scripted responses and records every request.

The model decides nothing that matters. Eligibility, trust scores and factual
answer fields are computed by code; this module only ever drafts words, extracts
candidates for a human to confirm, or classifies.
"""

from __future__ import annotations

import json
import logging
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any, Protocol

from django.conf import settings
from pydantic import BaseModel, ValidationError

logger = logging.getLogger(__name__)

# The API shipped structured outputs as a beta in the SDK version this project
# pins (anthropic 0.75): ``output_config.format`` is only on ``client.beta``.
STRUCTURED_OUTPUTS_BETA = "structured-outputs-2025-11-13"

TIERS = ("extract", "write", "judge")

DEFAULT_MODELS = {
    # Classification and extraction: high volume, short outputs.
    "extract": "claude-haiku-4-5",
    # Answer drafts, CV bullets, explanations.
    "write": "claude-sonnet-5",
    # Grounding checks and evaluations, where being right matters most.
    "judge": "claude-opus-5-5",
}

# Haiku 4.5 rejects ``effort``; the others accept it. None means "don't send".
DEFAULT_EFFORT = {"extract": None, "write": "medium", "judge": "high"}


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class LlmError(RuntimeError):
    """Base class. ``code`` is stable and safe to show in logs and APIs."""

    code = "llm_error"


class LlmUnavailable(LlmError):
    """No key configured, or the SDK is missing. Permanent until someone acts."""

    code = "llm_unavailable"


class LlmTransientError(LlmError):
    """Rate limit, overload, timeout, connection. Retry with backoff."""

    code = "llm_transient"

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class LlmPermanentError(LlmError):
    """Bad request, auth, not found. Retrying will not help."""

    code = "llm_permanent"


class LlmRefused(LlmPermanentError):
    """The model declined. Carries the category when the API gives one."""

    code = "llm_refused"

    def __init__(self, message: str, category: str | None = None):
        super().__init__(message)
        self.category = category


class LlmTruncated(LlmTransientError):
    """Output hit ``max_tokens``. Transient: a retry with more room can succeed."""

    code = "llm_truncated"


class LlmInvalidOutput(LlmTransientError):
    """The output did not validate against the schema we asked for."""

    code = "llm_invalid_output"


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


@dataclass
class LlmUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0


@dataclass
class LlmResult:
    text: str
    model: str
    tier: str
    stop_reason: str | None
    usage: LlmUsage = field(default_factory=LlmUsage)
    parsed: Any = None
    request_id: str | None = None
    latency_ms: int = 0


@dataclass
class LlmRequest:
    """What a call site asks for. Kept as a value so tests can assert on it."""

    tier: str
    purpose: str
    system: str
    messages: list[dict]
    max_tokens: int
    schema: type[BaseModel] | None = None
    subject: str = ""


class LlmBackend(Protocol):
    def send(self, request: LlmRequest) -> LlmResult: ...


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def model_for(tier: str) -> str:
    if tier not in TIERS:
        raise ValueError(f"Unknown LLM tier {tier!r}; expected one of {TIERS}.")
    configured = getattr(settings, "AI_MODELS", {}) or {}
    return configured.get(tier) or DEFAULT_MODELS[tier]


def is_enabled() -> bool:
    backend = getattr(settings, "AI_LLM_BACKEND", "anthropic")
    if backend == "fake":
        return True
    if backend == "vercel":
        return bool(getattr(settings, "AI_GATEWAY_API_KEY", ""))
    return bool(getattr(settings, "ANTHROPIC_API_KEY", ""))


def complete(
    *,
    tier: str,
    purpose: str,
    system: str,
    prompt: str | list[dict],
    max_tokens: int = 4000,
    subject: str = "",
) -> LlmResult:
    """Free-text completion. ``purpose`` names the call site for the ledger."""
    return _run(
        LlmRequest(
            tier=tier,
            purpose=purpose,
            system=system,
            messages=_as_messages(prompt),
            max_tokens=max_tokens,
            subject=subject,
        )
    )


def structured[T: BaseModel](
    schema: type[T],
    *,
    tier: str,
    purpose: str,
    system: str,
    prompt: str | list[dict],
    max_tokens: int = 4000,
    subject: str = "",
) -> T:
    """Completion constrained to ``schema``. Returns a validated instance."""
    result = _run(
        LlmRequest(
            tier=tier,
            purpose=purpose,
            system=system,
            messages=_as_messages(prompt),
            max_tokens=max_tokens,
            schema=schema,
            subject=subject,
        )
    )
    return result.parsed


def get_backend() -> LlmBackend:
    backend = getattr(settings, "AI_LLM_BACKEND", "anthropic")
    if backend == "fake":
        return FakeLlm.instance()
    if backend == "vercel":
        return VercelBackend()
    if backend == "anthropic":
        return AnthropicBackend()
    raise LlmUnavailable(f"Unknown AI_LLM_BACKEND {backend!r}.")


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _as_messages(prompt: str | list[dict]) -> list[dict]:
    if isinstance(prompt, str):
        return [{"role": "user", "content": prompt}]
    return prompt


def _run(request: LlmRequest) -> LlmResult:
    model_for(request.tier)  # validates the tier before any I/O
    started = time.monotonic()
    result: LlmResult | None = None
    error: LlmError | None = None
    try:
        result = get_backend().send(request)
        if request.schema is not None:
            result.parsed = _validate(request.schema, result.text)
        return result
    except LlmError as exc:
        error = exc
        raise
    finally:
        _record(request, result, error, int((time.monotonic() - started) * 1000))


def _validate[T: BaseModel](schema: type[T], text: str) -> T:
    try:
        return schema.model_validate_json(text)
    except ValidationError as exc:
        raise LlmInvalidOutput(f"Output did not match {schema.__name__}: {exc.error_count()} errors") from exc


# Keywords structured outputs does not accept. They are removed from what we
# send, and still enforced: the response is validated against the Pydantic
# model, which keeps every constraint.
_UNSUPPORTED_KEYWORDS = {
    "minLength",
    "maxLength",
    "pattern",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "multipleOf",
    "minItems",
    "maxItems",
    "uniqueItems",
    "default",
}


def json_schema_for(schema: type[BaseModel]) -> dict:
    """Pydantic's schema, reshaped to what structured outputs accepts.

    * every object gets ``additionalProperties: false`` and lists every
      property in ``required``;
    * unsupported constraint keywords are dropped (they are still checked
      client-side, on validation);
    * free-form maps (``dict[str, X]``) are refused outright — the API cannot
      express them, so the model must use a list of named items instead.
    """
    raw = schema.model_json_schema()

    def tighten(node: Any) -> Any:
        if isinstance(node, dict):
            if isinstance(node.get("additionalProperties"), dict):
                raise ValueError(
                    f"{schema.__name__} has a free-form map; structured outputs needs named fields or a list."
                )
            for keyword in _UNSUPPORTED_KEYWORDS & node.keys():
                del node[keyword]
            if node.get("type") == "object" and "properties" in node:
                node["additionalProperties"] = False
                node["required"] = sorted(node["properties"])
            for value in node.values():
                tighten(value)
        elif isinstance(node, list):
            for value in node:
                tighten(value)
        return node

    return tighten(raw)


def _record(request: LlmRequest, result: LlmResult | None, error: LlmError | None, latency_ms: int) -> None:
    """Write the ledger row. Never lets metering break the caller."""
    from apps.core.models import LlmCall

    usage = result.usage if result else LlmUsage()
    try:
        LlmCall.objects.create(
            tier=request.tier,
            model=result.model if result else model_for(request.tier),
            purpose=request.purpose[:64],
            subject=request.subject[:128],
            ok=error is None,
            error_code=error.code if error else "",
            stop_reason=(result.stop_reason or "") if result else "",
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_read_input_tokens=usage.cache_read_input_tokens,
            cache_creation_input_tokens=usage.cache_creation_input_tokens,
            latency_ms=latency_ms,
            request_id=(result.request_id or "") if result else "",
        )
    except Exception:  # pragma: no cover - metering is best effort by design
        logger.exception("Could not record LLM call for %s", request.purpose)


# ---------------------------------------------------------------------------
# Anthropic backend
# ---------------------------------------------------------------------------


class AnthropicBackend:
    def __init__(self, client=None):
        self._client = client

    def client(self):
        if self._client is not None:
            return self._client
        key = getattr(settings, "ANTHROPIC_API_KEY", "")
        if not key:
            raise LlmUnavailable("ANTHROPIC_API_KEY is not set.")
        try:
            import anthropic
        except ImportError as exc:  # pragma: no cover - declared dependency
            raise LlmUnavailable("The anthropic package is not installed.") from exc
        self._client = anthropic.Anthropic(
            api_key=key,
            timeout=float(getattr(settings, "AI_LLM_TIMEOUT_SECONDS", 60)),
            # The job queue owns retries, with jitter and a dead-letter state.
            # SDK retries on top of that would multiply the attempts silently.
            max_retries=int(getattr(settings, "AI_LLM_SDK_RETRIES", 0)),
        )
        return self._client

    def build_params(self, request: LlmRequest) -> dict:
        tier = request.tier
        params: dict[str, Any] = {
            "model": model_for(tier),
            "max_tokens": request.max_tokens,
            # The system prompt is the stable prefix of every call from one
            # call site, so it is the cache breakpoint.
            "system": [{"type": "text", "text": request.system, "cache_control": {"type": "ephemeral"}}],
            "messages": request.messages,
        }
        output_config: dict[str, Any] = {}
        effort = (getattr(settings, "AI_EFFORT", {}) or {}).get(tier, DEFAULT_EFFORT[tier])
        if effort:
            output_config["effort"] = effort
        if request.schema is not None:
            output_config["format"] = {"type": "json_schema", "schema": json_schema_for(request.schema)}
            params["betas"] = [STRUCTURED_OUTPUTS_BETA]
        if output_config:
            params["output_config"] = output_config
        return params

    def send(self, request: LlmRequest) -> LlmResult:
        import anthropic

        params = self.build_params(request)
        client = self.client()
        started = time.monotonic()
        try:
            # The beta surface carries output_config in this SDK version; it
            # accepts plain requests too, so one code path serves both.
            response = client.beta.messages.create(**params)
        except anthropic.RateLimitError as exc:
            retry_after = _retry_after(exc)
            raise LlmTransientError("Rate limited by the model provider.", retry_after) from exc
        except anthropic.APITimeoutError as exc:
            raise LlmTransientError("Model request timed out.") from exc
        except anthropic.APIConnectionError as exc:
            raise LlmTransientError("Could not reach the model provider.") from exc
        except anthropic.APIStatusError as exc:
            if exc.status_code in (408, 409) or exc.status_code >= 500:
                raise LlmTransientError(f"Provider error {exc.status_code}.") from exc
            raise LlmPermanentError(f"Provider rejected the request ({exc.status_code}).") from exc

        return self._to_result(request, response, int((time.monotonic() - started) * 1000))

    def _to_result(self, request: LlmRequest, response, latency_ms: int) -> LlmResult:
        stop_reason = getattr(response, "stop_reason", None)
        if stop_reason == "refusal":
            details = getattr(response, "stop_details", None)
            raise LlmRefused("The model declined this request.", getattr(details, "category", None))
        if stop_reason == "max_tokens":
            raise LlmTruncated("The model ran out of output room.")

        text = "".join(block.text for block in response.content if getattr(block, "type", "") == "text")
        raw_usage = getattr(response, "usage", None)
        usage = LlmUsage(
            input_tokens=getattr(raw_usage, "input_tokens", 0) or 0,
            output_tokens=getattr(raw_usage, "output_tokens", 0) or 0,
            cache_read_input_tokens=getattr(raw_usage, "cache_read_input_tokens", 0) or 0,
            cache_creation_input_tokens=getattr(raw_usage, "cache_creation_input_tokens", 0) or 0,
        )
        return LlmResult(
            text=text,
            model=getattr(response, "model", model_for(request.tier)),
            tier=request.tier,
            stop_reason=stop_reason,
            usage=usage,
            request_id=getattr(response, "_request_id", None),
            latency_ms=latency_ms,
        )


# ---------------------------------------------------------------------------
# Vercel AI Gateway backend (OpenAI-compatible)
# ---------------------------------------------------------------------------


class VercelBackend:
    """Vercel AI Gateway backend using OpenAI-compatible API.

    Set AI_LLM_BACKEND="vercel" and AI_GATEWAY_API_KEY in settings.
    Models are configured via AI_MODELS per tier.
    """

    def __init__(self, client=None):
        self._client = client

    def client(self):
        if self._client is not None:
            return self._client
        key = getattr(settings, "AI_GATEWAY_API_KEY", "")
        if not key:
            raise LlmUnavailable("AI_GATEWAY_API_KEY is not set.")
        try:
            from openai import OpenAI
        except ImportError as exc:  # pragma: no cover - declared dependency
            raise LlmUnavailable("The openai package is not installed.") from exc
        base_url = getattr(settings, "AI_GATEWAY_BASE_URL", "https://ai-gateway.vercel.sh/v1")
        timeout = float(getattr(settings, "AI_LLM_TIMEOUT_SECONDS", 60))
        max_retries = int(getattr(settings, "AI_LLM_SDK_RETRIES", 0))
        self._client = OpenAI(
            api_key=key,
            base_url=base_url,
            timeout=timeout,
            max_retries=max_retries,
        )
        return self._client

    def build_params(self, request: LlmRequest) -> dict:
        tier = request.tier
        params: dict[str, Any] = {
            "model": model_for(tier),
            "max_tokens": request.max_tokens,
            "messages": [
                {"role": "system", "content": request.system},
                *request.messages,
            ],
        }
        if request.schema is not None:
            # OpenAI structured outputs via response_format
            params["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": request.schema.__name__,
                    "schema": json_schema_for(request.schema),
                    "strict": True,
                },
            }
        return params

    def send(self, request: LlmRequest) -> LlmResult:
        import openai

        params = self.build_params(request)
        client = self.client()
        started = time.monotonic()
        try:
            response = client.chat.completions.create(**params)
        except openai.RateLimitError as exc:
            raise LlmTransientError("Rate limited by the model provider.") from exc
        except openai.APITimeoutError as exc:
            raise LlmTransientError("Model request timed out.") from exc
        except openai.APIConnectionError as exc:
            raise LlmTransientError("Could not reach the model provider.") from exc
        except openai.APIStatusError as exc:
            if exc.status_code in (408, 409) or exc.status_code >= 500:
                raise LlmTransientError(f"Provider error {exc.status_code}.") from exc
            if exc.status_code == 403:
                raise LlmPermanentError("Provider requires billing setup or valid credentials.") from exc
            raise LlmPermanentError(f"Provider rejected the request ({exc.status_code}).") from exc

        return self._to_result(request, response, int((time.monotonic() - started) * 1000))

    def _to_result(self, request: LlmRequest, response, latency_ms: int) -> LlmResult:
        choice = response.choices[0]
        finish_reason = getattr(choice, "finish_reason", None)
        if finish_reason == "refusal":
            raise LlmRefused("The model declined this request.")
        if finish_reason == "length":
            raise LlmTruncated("The model ran out of output room.")

        text = choice.message.content or ""
        usage_data = getattr(response, "usage", None)
        usage = LlmUsage(
            input_tokens=getattr(usage_data, "prompt_tokens", 0) or 0,
            output_tokens=getattr(usage_data, "completion_tokens", 0) or 0,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=0,
        )
        return LlmResult(
            text=text,
            model=getattr(response, "model", model_for(request.tier)),
            tier=request.tier,
            stop_reason=finish_reason,
            usage=usage,
            request_id=getattr(response, "id", None),
            latency_ms=latency_ms,
        )


def _retry_after(exc) -> float | None:
    try:
        return float(exc.response.headers.get("retry-after"))
    except (AttributeError, TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Fake backend for tests and local development without a key
# ---------------------------------------------------------------------------


class FakeLlm:
    """Scripted responses, keyed by purpose.

    ``FakeLlm.instance().script("answerpacks.why_us", "text")`` queues a
    response; a dict or a Pydantic instance is serialised to JSON. Queue an
    :class:`LlmError` instance to simulate a failure. Unscripted calls get a
    deterministic placeholder, or ``{}`` when a schema was requested.
    """

    _instance: FakeLlm | None = None

    def __init__(self):
        self.scripts: dict[str, deque] = defaultdict(deque)
        self.requests: list[LlmRequest] = []

    @classmethod
    def instance(cls) -> FakeLlm:
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    @classmethod
    def reset(cls) -> FakeLlm:
        cls._instance = cls()
        return cls._instance

    def script(self, purpose: str, *responses: Any) -> FakeLlm:
        for response in responses:
            self.scripts[purpose].append(response)
        return self

    def calls(self, purpose: str | None = None) -> list[LlmRequest]:
        return [r for r in self.requests if purpose is None or r.purpose == purpose]

    def send(self, request: LlmRequest) -> LlmResult:
        self.requests.append(request)
        queue = self.scripts.get(request.purpose)
        response: Any = queue.popleft() if queue else None
        if isinstance(response, LlmError):
            raise response
        if response is None:
            text = "{}" if request.schema is not None else f"[fake {request.purpose}]"
        elif isinstance(response, BaseModel):
            text = response.model_dump_json()
        elif isinstance(response, (dict, list)):
            text = json.dumps(response)
        else:
            text = str(response)
        return LlmResult(
            text=text,
            model=model_for(request.tier),
            tier=request.tier,
            stop_reason="end_turn",
            usage=LlmUsage(input_tokens=len(request.system) // 4, output_tokens=len(text) // 4),
            request_id="fake",
        )

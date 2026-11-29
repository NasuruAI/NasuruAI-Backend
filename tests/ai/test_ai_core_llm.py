"""apps.core.llm: tiers, validation, error classification and metering."""

from types import SimpleNamespace

import httpx2
import openai
import pytest
from pydantic import BaseModel

from apps.core import llm
from apps.core.models import LlmCall


class Verdict(BaseModel):
    label: str
    confidence: float


class Outer(BaseModel):
    verdict: Verdict
    notes: list[str]


pytestmark = pytest.mark.django_db


def test_tiers_map_to_configured_models(settings):
    settings.AI_MODELS = {"extract": "model-a", "write": "", "judge": "model-c"}
    assert llm.model_for("extract") == "model-a"
    assert llm.model_for("write") == llm.DEFAULT_MODELS["write"]  # blank falls back
    assert llm.model_for("judge") == "model-c"


def test_an_unknown_tier_is_refused_before_any_call(fake_llm):
    with pytest.raises(ValueError):
        llm.complete(tier="creative", purpose="x", system="s", prompt="p")
    assert fake_llm.requests == []


def test_structured_output_is_validated_into_the_schema(fake_llm):
    fake_llm.script("jobs.classify", {"label": "genuine", "confidence": 0.9})
    result = llm.structured(Verdict, tier="extract", purpose="jobs.classify", system="s", prompt="p")
    assert isinstance(result, Verdict)
    assert result.label == "genuine"


def test_output_that_does_not_match_the_schema_raises_and_is_metered(fake_llm):
    fake_llm.script("jobs.classify", {"label": "genuine"})  # confidence missing
    with pytest.raises(llm.LlmInvalidOutput):
        llm.structured(Verdict, tier="extract", purpose="jobs.classify", system="s", prompt="p")
    call = LlmCall.objects.get()
    assert call.ok is False
    assert call.error_code == "llm_invalid_output"


def test_every_successful_call_is_metered(fake_llm):
    llm.complete(
        tier="write", purpose="answerpacks.why_us", system="s" * 400, prompt="p", subject="candidate:1"
    )
    call = LlmCall.objects.get()
    assert (call.ok, call.purpose, call.subject, call.tier) == (
        True,
        "answerpacks.why_us",
        "candidate:1",
        "write",
    )
    assert call.input_tokens == 100


def test_scripted_errors_propagate_with_their_class(fake_llm):
    fake_llm.script("x", llm.LlmTransientError("busy", retry_after=3))
    with pytest.raises(llm.LlmTransientError) as info:
        llm.complete(tier="write", purpose="x", system="s", prompt="p")
    assert info.value.retry_after == 3
    assert LlmCall.objects.get().error_code == "llm_transient"


def test_json_schema_is_tightened_at_every_level():
    schema = llm.json_schema_for(Outer)
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["notes", "verdict"]
    nested = schema["$defs"]["Verdict"]
    assert nested["additionalProperties"] is False
    assert nested["required"] == ["confidence", "label"]


def test_unsupported_constraints_are_stripped_but_still_enforced(fake_llm):
    from pydantic import Field

    class Bounded(BaseModel):
        name: str = Field(min_length=2, max_length=5)
        count: int = Field(ge=0, le=3)

    schema = llm.json_schema_for(Bounded)
    assert "minLength" not in str(schema) and "maximum" not in str(schema)
    fake_llm.script("bounded", {"name": "a", "count": 9})
    with pytest.raises(llm.LlmInvalidOutput):
        llm.structured(Bounded, tier="extract", purpose="bounded", system="s", prompt="p")


def test_free_form_maps_are_refused_at_build_time():
    class Mapping(BaseModel):
        scores: dict[str, str]

    with pytest.raises(ValueError):
        llm.json_schema_for(Mapping)


# --- Vercel AI Gateway backend (OpenAI-compatible), without the network ------


def _request(tier="write", schema=None):
    return llm.LlmRequest(
        tier=tier,
        purpose="p",
        system="stable prompt",
        messages=[{"role": "user", "content": "hi"}],
        max_tokens=100,
        schema=schema,
    )


def test_the_system_prompt_is_prepended_as_a_message():
    params = llm.VercelBackend(client=object()).build_params(_request())
    assert params["messages"][0] == {"role": "system", "content": "stable prompt"}
    assert params["messages"][1] == {"role": "user", "content": "hi"}
    assert params["model"] == llm.model_for("write")


def test_a_plain_call_sends_no_response_format():
    params = llm.VercelBackend(client=object()).build_params(_request(tier="extract"))
    assert "response_format" not in params


def test_a_schema_turns_on_structured_outputs():
    params = llm.VercelBackend(client=object()).build_params(_request(schema=Verdict))
    fmt = params["response_format"]
    assert fmt["type"] == "json_schema"
    assert fmt["json_schema"]["strict"] is True
    assert fmt["json_schema"]["schema"]["additionalProperties"] is False


def _response(finish_reason="stop", text="hello"):
    choice = SimpleNamespace(finish_reason=finish_reason, message=SimpleNamespace(content=text))
    return SimpleNamespace(
        choices=[choice],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
        model="openai/gpt-4o-mini",
        id="req_1",
    )


def test_text_and_usage_are_read_from_the_response():
    result = llm.VercelBackend(client=object())._to_result(_request(), _response(), 12)
    assert result.text == "hello"
    assert (result.usage.input_tokens, result.usage.output_tokens) == (10, 5)
    assert result.request_id == "req_1"


def test_a_refusal_is_permanent():
    with pytest.raises(llm.LlmRefused) as info:
        llm.VercelBackend(client=object())._to_result(_request(), _response("refusal"), 1)
    assert isinstance(info.value, llm.LlmPermanentError)


def test_hitting_the_length_limit_is_transient():
    with pytest.raises(llm.LlmTruncated):
        llm.VercelBackend(client=object())._to_result(_request(), _response("length"), 1)


class _RaisingClient:
    def __init__(self, exc):
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._raise))
        self._exc = exc

    def _raise(self, **kwargs):
        raise self._exc


def _status_error(cls, status):
    request = httpx2.Request("POST", "https://ai-gateway.vercel.sh/v1/chat/completions")
    return cls("error", response=httpx2.Response(status, request=request), body=None)


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (_status_error(openai.RateLimitError, 429), llm.LlmTransientError),
        (_status_error(openai.InternalServerError, 500), llm.LlmTransientError),
        (_status_error(openai.BadRequestError, 400), llm.LlmPermanentError),
        (_status_error(openai.PermissionDeniedError, 403), llm.LlmPermanentError),
        (openai.APIConnectionError(request=httpx2.Request("POST", "https://x")), llm.LlmTransientError),
    ],
)
def test_provider_errors_are_classified_for_the_job_queue(exc, expected):
    backend = llm.VercelBackend(client=_RaisingClient(exc))
    with pytest.raises(expected):
        backend.send(_request())


def test_no_key_means_unavailable(settings):
    settings.AI_LLM_BACKEND = "vercel"
    settings.AI_GATEWAY_API_KEY = ""
    assert llm.is_enabled() is False
    with pytest.raises(llm.LlmUnavailable):
        llm.complete(tier="write", purpose="x", system="s", prompt="p")

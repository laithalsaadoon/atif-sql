# SPDX-License-Identifier: Apache-2.0

"""The pydantic-ai adapter against a scripted model: what it asks for and how it maps answers.

A pydantic-ai ``FunctionModel`` stands in for the host, so every test here
is offline and free. The scripted function receives the settings and request
parameters the adapter sent, and returns a normalized response or raises one
of pydantic-ai's errors. What each host's real model class puts on the wire
is the subject of ``test_provider_wire.py``.

One class per concern of the adapter's contract: construction, the request,
the output cap, finish-reason mapping, the enum-case fold, usage, retries,
error mapping, concurrency, event loops, logging and the factory.
"""

from __future__ import annotations

import asyncio
import enum
import os
import sys
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import anyio
import pytest
from openai import OpenAIError
from pydantic import BaseModel, Field
from pydantic_ai import ModelRequest, ModelResponse, TextPart, ThinkingPart, UserPromptPart
from pydantic_ai.capabilities import TRANSIENT_MODEL_ERRORS
from pydantic_ai.exceptions import (
    ModelAuthenticationError,
    ModelConnectionError,
    ModelContextWindowExceededError,
    ModelEmptyResponseError,
    ModelFeatureUnsupportedError,
    ModelHTTPError,
    ModelInvalidResponseError,
    ModelNotFoundError,
    ModelQuotaExceededError,
    ModelRateLimitError,
    ModelRequestRejectedError,
    ModelServerError,
    ModelUnavailableError,
    UserError,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.profiles import ModelProfile
from pydantic_ai.profiles.google import GoogleModelProfile
from pydantic_ai.usage import RequestUsage
from tenacity import RetryCallState, Retrying, wait_exponential

from atif_models.domain import ports
from atif_models.domain.ports import (
    CallUsage,
    ProviderMisconfigured,
    ProviderUnavailable,
    RefusalError,
    UsageAccumulator,
)
from atif_models.domain.registry import (
    ReasoningEffort,
    resolve,
    resolve_model,
    with_full_output,
)
from atif_models.infrastructure.providers import build_structured_provider
from atif_models.infrastructure.pydantic_ai_provider import (
    EFFORT_DEGRADE,
    MAX_ATTEMPTS,
    REQUEST_TIMEOUT_SECONDS,
    RETRY_WAIT,
    PydanticAiStructuredProvider,
    build_model,
    fold_enum_case,
    is_retryable,
    provider_tag,
    request_parameters,
    request_settings,
    sent_effort,
    to_call_usage,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from pydantic_ai import ModelMessage

    from atif_models.domain.registry import ModelSpec

REGION = "us-east-1"

#: One model per route the adapter has, as ``host:name``.
ROUTES = (
    "bedrock:gpt-6-luna",
    "bedrock:claude-haiku-5-5",
    "openai:gpt-6-luna",
    "anthropic:claude-haiku-5-5",
    "google:gemini-4-hydrogen",
)

#: What a stand-in model must declare to accept native structured output.
NATIVE_PROFILE: ModelProfile = {"supports_json_schema_output": True, "supports_thinking": True}

OK_JSON = '{"verdict":"bug","reason":"crash on empty table","inner":{"n":2,"note":null},"tags":[]}'

#: The retry policy's wait as declared, read before the ``no_backoff`` fixture zeroes it.
DECLARED_WAIT = (RETRY_WAIT.multiplier, RETRY_WAIT.min, RETRY_WAIT.max)

RATE_LIMIT = ModelRateLimitError("fake-model", "429 slow down")


class Verdict(enum.StrEnum):
    BUG = "bug"
    FEATURE = "feature"
    QUESTION = "question"


class Inner(BaseModel):
    n: int = Field(ge=0, le=5)
    note: str | None = None


class Triage(BaseModel):
    """A schema with an enum behind ``$defs``, a nested object, bounds and defaults."""

    verdict: Verdict
    reason: str = Field(max_length=200, description="One short sentence.")
    inner: Inner
    tags: list[str] = []


class Pair(BaseModel):
    kind: Verdict


class Pairs(BaseModel):
    pairs: list[Pair]
    lead: Verdict | None = None


def usage(*, tokens_in: int = 120, tokens_out: int = 40, reasoning: int = 25, cached: int = 100):
    """A normalized usage block in pydantic-ai's terms."""
    return RequestUsage(
        input_tokens=tokens_in,
        output_tokens=tokens_out,
        output_reasoning_tokens=reasoning,
        cache_read_tokens=cached,
    )


def reply(
    text: str | None = OK_JSON,
    *,
    finish_reason: Any = "stop",
    request_usage: RequestUsage | None = None,
    provider_details: dict[str, Any] | None = None,
) -> ModelResponse:
    """One normalized response; ``text=None`` is a response with no text part."""
    return ModelResponse(
        parts=[TextPart(text)] if text is not None else [],
        usage=request_usage if request_usage is not None else usage(),
        finish_reason=finish_reason,
        provider_details=provider_details,
    )


class Script:
    """A ``FunctionModel`` body that answers from a list and records what it was asked.

    Each entry is a response to return or an exception to raise; the last
    entry repeats. ``calls`` holds one ``AgentInfo`` per request, whose
    ``model_settings`` and ``model_request_parameters`` are what the adapter
    sent.
    """

    def __init__(self, *outcomes: ModelResponse | BaseException) -> None:
        self._outcomes = list(outcomes) or [reply()]
        self.calls: list[AgentInfo] = []
        self.messages: list[list[ModelMessage]] = []

    def __call__(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        self.calls.append(info)
        self.messages.append(messages)
        outcome = self._outcomes[min(len(self.calls), len(self._outcomes)) - 1]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def settings(self, index: int = -1) -> dict[str, Any]:
        """The model settings of one recorded request, as a plain dict."""
        return dict(self.calls[index].model_settings or {})


def function_provider(
    script: Callable[[list[ModelMessage], AgentInfo], ModelResponse | Awaitable[ModelResponse]],
    target: str | ModelSpec = "bedrock:gpt-6-luna",
    *,
    concurrency: int = 2,
    usage_into: UsageAccumulator | None = None,
) -> PydanticAiStructuredProvider:
    """The adapter over a ``FunctionModel`` that runs ``script``."""
    spec = resolve_model(target) if isinstance(target, str) else target
    return PydanticAiStructuredProvider(
        spec,
        region=REGION,
        concurrency=concurrency,
        usage=usage_into,
        model_factory=lambda: FunctionModel(script, profile=NATIVE_PROFILE),
    )


def run(provider: PydanticAiStructuredProvider, schema: type[BaseModel] = Triage) -> Any:
    """One ``classify_structured`` call in a fresh event loop."""
    return anyio.run(
        lambda: provider.classify_structured(
            system="sys prompt", prompt="user prompt", schema=schema
        )
    )


def _attempt(number: int) -> RetryCallState:
    """The state tenacity hands a wait function before attempt ``number`` + 1."""
    state = RetryCallState(retry_object=Retrying(), fn=None, args=(), kwargs={})
    state.attempt_number = number
    return state


def _rejected(body: object) -> ModelHTTPError:
    """A host's HTTP 400 with ``body``, in the class pydantic-ai gives a rejection with no category."""
    return ModelHTTPError.for_category(
        ModelRequestRejectedError, status_code=400, model_name="fake-model", body=body
    )


#: botocore failures a wait can repair, by the name each test is known by.
BOTOCORE_TRANSIENT = {
    "EndpointConnectionError",
    "ConnectTimeoutError",
    "ReadTimeoutError",
    "ConnectionClosedError",
    "ThrottledClientError",
    "ServerClientError",
}


def _botocore_transient(kind: str) -> Exception:
    import botocore.exceptions as boto

    sts = "https://sts.us-east-1.amazonaws.com/"
    if kind == "ThrottledClientError":
        return boto.ClientError(
            {"Error": {"Code": "Throttling", "Message": "Rate exceeded"}}, "AssumeRole"
        )
    if kind == "ServerClientError":
        return boto.ClientError(
            {
                "Error": {"Code": "InternalFailure", "Message": "try again"},
                "ResponseMetadata": {"HTTPStatusCode": 500},
            },
            "AssumeRole",
        )
    network: dict[str, Exception] = {
        "EndpointConnectionError": boto.EndpointConnectionError(endpoint_url=sts),
        "ConnectTimeoutError": boto.ConnectTimeoutError(endpoint_url=sts),
        "ReadTimeoutError": boto.ReadTimeoutError(endpoint_url=sts),
        "ConnectionClosedError": boto.ConnectionClosedError(endpoint_url=sts),
    }
    return network[kind]


def _refresh_failure(kind: str, *, wrapped: bool = True) -> Exception:
    """A credential refresh that failed for a transient reason, as each SDK surfaces it.

    ``wrapped`` is pydantic-ai's connection error with botocore's as its
    cause; otherwise botocore's own error, which the Anthropic SDK lets
    through.
    """
    cause = _botocore_transient(kind)
    if not wrapped:
        return cause
    outer = ModelConnectionError("fake-model", "Failed to resolve AWS credentials for Bedrock.")
    outer.__cause__ = cause
    return outer


def _run_credential_helper(command: str) -> None:
    """Run ``command`` as botocore runs a profile's ``credential_process``; raises as it does."""
    from botocore.credentials import ProcessProvider

    profiles = {"profiles": {"helper": {"credential_process": command}}}
    ProcessProvider(profile_name="helper", load_config=lambda: profiles).load()


def _effort_of(settings: dict[str, Any]) -> Any:
    """The effort one recorded request carried, whichever family's field holds it."""
    for key in ("openai_reasoning_effort", "anthropic_effort", "thinking"):
        if key in settings:
            return settings[key]
    return None


class TestConstruction:
    def test_building_a_provider_builds_no_model_and_reads_no_credential(self):
        """A dry run holds a provider: no client, no key, no network until the first call."""
        built: list[str] = []

        def factory() -> FunctionModel:
            built.append("model")
            return FunctionModel(Script(), profile=NATIVE_PROFILE)

        provider = PydanticAiStructuredProvider(
            resolve("small"), region="us-east-1", model_factory=factory
        )
        assert built == []
        assert provider._bound is None
        run(provider)
        assert built == ["model"]

    @pytest.mark.parametrize("target", ROUTES)
    def test_every_route_constructs_with_no_credential_in_the_environment(self, target: str):
        spec = resolve_model(target)
        provider = PydanticAiStructuredProvider(spec, region="us-east-1")
        assert provider.spec is spec

    def test_the_bedrock_host_needs_a_region_and_no_other_host_reads_one(self):
        with pytest.raises(ValueError, match="AWS Region"):
            PydanticAiStructuredProvider(resolve("small"))
        for target in ("openai:gpt-6-luna", "anthropic:claude-haiku-5-5", "google:gemini-4-carbon"):
            PydanticAiStructuredProvider(resolve_model(target))

    def test_a_shared_accumulator_is_used_and_a_private_one_is_made_otherwise(self):
        shared = UsageAccumulator()
        provider = function_provider(Script(), usage_into=shared)
        assert provider.usage is shared
        other = function_provider(Script())
        assert isinstance(other.usage, UsageAccumulator)
        assert other.usage is not shared

    @pytest.mark.parametrize(
        ("target", "tag"),
        [
            ("bedrock:gpt-6-luna", "openai-bedrock"),
            ("bedrock:claude-haiku-5-5", "anthropic-bedrock"),
            ("openai:gpt-6-luna", "openai"),
            ("anthropic:claude-haiku-5-5", "anthropic"),
            ("google:gemini-4-hydrogen", "google"),
        ],
    )
    def test_the_provider_tag_names_family_and_host_on_bedrock_and_the_host_elsewhere(
        self, target: str, tag: str
    ):
        spec = resolve_model(target)
        assert provider_tag(spec) == tag
        assert function_provider(Script(), spec).provider == tag


class TestRequest:
    """What one call asks the model for, whatever the host."""

    def test_system_goes_in_as_instructions_and_prompt_as_the_user_message(self):
        script = Script()
        run(function_provider(script))
        (request,) = script.messages[0]
        assert isinstance(request, ModelRequest)
        assert request.instructions == "sys prompt"
        assert [part.content for part in request.parts if isinstance(part, UserPromptPart)] == [
            "user prompt"
        ]
        assert script.calls[0].instructions == "sys prompt"

    def test_native_structured_output_in_strict_mode_with_the_schemas_own_name(self):
        script = Script()
        run(function_provider(script))
        parameters = script.calls[0].model_request_parameters
        assert parameters.output_mode == "native"
        assert parameters.allow_text_output is True
        assert parameters.function_tools == []
        assert parameters.output_object is not None
        assert parameters.output_object.strict is True
        assert parameters.output_object.name == "Triage"
        assert parameters.output_object.json_schema == Triage.model_json_schema()
        assert request_parameters(Triage).output_object == parameters.output_object

    @pytest.mark.parametrize(
        ("target", "effort_key"),
        [
            ("bedrock:gpt-6-luna", "openai_reasoning_effort"),
            ("openai:gpt-6.1-terra", "openai_reasoning_effort"),
            ("bedrock:claude-sonnet-5-5", "anthropic_effort"),
            ("anthropic:claude-opus-5-5", "anthropic_effort"),
            ("bedrock:claude-sonnet-5-6", "anthropic_effort"),
            ("anthropic:claude-opus-5-6", "anthropic_effort"),
        ],
    )
    def test_the_effort_is_sent_alone_in_the_familys_own_field(self, target: str, effort_key: str):
        script = Script()
        run(function_provider(script, replace(resolve_model(target), reasoning_effort="xhigh")))
        settings = script.settings()
        assert settings[effort_key] == "xhigh"
        # The unified setting would add a thinking block that asks for summaries.
        assert "thinking" not in settings
        assert script.calls[0].model_request_parameters.thinking is None

    @pytest.mark.parametrize(
        ("effort", "thinking"),
        [("none", False), ("low", "low"), ("medium", "medium"), ("high", "high"), ("max", "max")],
    )
    def test_gemini_gets_the_unified_thinking_level_and_no_thought_summaries(
        self, effort: ReasoningEffort, thinking: object
    ):
        spec = replace(resolve_model("google:gemini-4-hydrogen"), reasoning_effort=effort)
        settings = dict(request_settings(spec, effort))
        assert settings["thinking"] == thinking
        assert settings["thinking_summary"] is False
        assert settings["timeout"] == REQUEST_TIMEOUT_SECONDS == 600.0
        assert "openai_reasoning_effort" not in settings
        assert "anthropic_effort" not in settings

    def test_gemini_turns_its_sdks_own_retries_off_in_the_settings(self):
        """pydantic-ai builds that client, so the setting is the only place to say it."""
        spec = resolve_model("google:gemini-4-hydrogen")
        assert dict(request_settings(spec, "high"))["max_retries"] == 0
        script = Script()
        run(function_provider(script, spec))
        assert script.settings()["max_retries"] == 0

    @pytest.mark.parametrize("target", [route for route in ROUTES if "google" not in route])
    def test_a_claude_or_gpt_request_carries_no_retry_setting(self, target: str):
        """Their clients are built with retries off; the setting would copy the client per request.

        A copy reads the SDK's environment variables again, which brings back
        the headers the adapter left out. ``test_provider_wire.py`` reads the
        client's own retry count and the attempts on the wire.
        """
        spec = resolve_model(target)
        assert "max_retries" not in request_settings(spec, "high")
        script = Script()
        run(function_provider(script, spec))
        assert "max_retries" not in script.settings()

    @pytest.mark.parametrize("target", ROUTES)
    def test_no_sampling_parameter_is_ever_sent(self, target: str):
        """The Claude 5.5 and 5.6 models reject ``temperature`` and ``top_p``; no route sends either."""
        settings = dict(request_settings(resolve_model(target), "high"))
        assert not {"temperature", "top_p", "top_k", "seed", "stop_sequences"} & set(settings)

    def test_gpt_asks_the_host_not_to_store_the_response(self):
        for target in ("openai:gpt-6-luna", "bedrock:gpt-6-luna"):
            settings = dict(request_settings(resolve_model(target), "high"))
            assert settings["openai_store"] is False


class TestOutputCap:
    @pytest.mark.parametrize("target", ROUTES)
    def test_every_call_sends_the_specs_cap(self, target: str):
        script = Script()
        run(function_provider(script, resolve_model(target)))
        assert script.settings()["max_tokens"] == 32_000

    @pytest.mark.parametrize(
        ("target", "limit"),
        [
            ("bedrock:gpt-6-luna", 128_000),
            ("bedrock:claude-sonnet-5-5", 128_000),
            ("bedrock:claude-sonnet-5-6", 128_000),
            ("google:gemini-4-carbon", 65_536),
        ],
    )
    def test_a_full_output_spec_sends_the_models_own_limit(self, target: str, limit: int):
        script = Script()
        run(function_provider(script, with_full_output(resolve_model(target))))
        assert script.settings()["max_tokens"] == limit


class TestFinishReasonMapping:
    def test_stop_parses_and_validates_the_text(self):
        verdict = run(function_provider(Script(reply())))
        assert isinstance(verdict, Triage)
        assert (verdict.verdict, verdict.inner.n) == (Verdict.BUG, 2)

    def test_a_thinking_part_before_the_text_is_skipped(self):
        response = ModelResponse(
            parts=[ThinkingPart("the user wants a verdict"), TextPart(OK_JSON)],
            usage=usage(),
            finish_reason="stop",
        )
        assert run(function_provider(Script(response))).verdict is Verdict.BUG

    def test_text_split_across_parts_is_joined(self):
        half = len(OK_JSON) // 2
        response = ModelResponse(
            parts=[TextPart(OK_JSON[:half]), TextPart(OK_JSON[half:])],
            usage=usage(),
            finish_reason="stop",
        )
        assert run(function_provider(Script(response))).reason == "crash on empty table"

    def test_a_response_with_no_stated_finish_reason_is_judged_by_its_text(self):
        assert run(function_provider(Script(reply(finish_reason=None)))).verdict is Verdict.BUG

    @pytest.mark.parametrize("text", [None, "I can't help with that."])
    def test_a_content_filter_is_a_terminal_refusal_with_or_without_text(self, text: str | None):
        script = Script(reply(text, finish_reason="content_filter"))
        with pytest.raises(RefusalError, match="finish_reason=content_filter"):
            run(function_provider(script))
        assert len(script.calls) == 1, "a refusal is never retried"

    def test_a_refusal_names_the_hosts_own_reason_and_not_the_models_words(self):
        script = Script(
            reply(
                "I can't help with that.",
                finish_reason="content_filter",
                provider_details={"finish_reason": "refusal"},
            )
        )
        with pytest.raises(RefusalError) as caught:
            run(function_provider(script))
        assert "host reason='refusal'" in str(caught.value)
        assert "can't help" not in str(caught.value)

    @pytest.mark.parametrize(
        ("effort", "degraded"),
        [("max", "xhigh"), ("xhigh", "high"), ("high", "medium"), ("medium", "low")],
    )
    def test_a_length_stop_retries_once_at_one_effort_step_lower(
        self, effort: ReasoningEffort, degraded: str
    ):
        script = Script(reply('{"verdict":"bug","reas', finish_reason="length"), reply())
        spec = replace(resolve("small"), reasoning_effort=effort)
        assert run(function_provider(script, spec)).verdict is Verdict.BUG
        assert [_effort_of(dict(call.model_settings or {})) for call in script.calls] == [
            effort,
            degraded,
        ]
        assert EFFORT_DEGRADE[effort] == degraded

    def test_the_degraded_retry_changes_the_effort_and_nothing_else(self):
        script = Script(reply(None, finish_reason="length"), reply())
        run(function_provider(script))
        first, second = (dict(call.model_settings or {}) for call in script.calls)
        assert {key for key in first if first[key] != second[key]} == {"openai_reasoning_effort"}
        assert (
            script.calls[0].model_request_parameters.output_object
            == script.calls[1].model_request_parameters.output_object
        )

    def test_a_length_stop_twice_is_provider_unavailable(self):
        script = Script(reply(None, finish_reason="length"))
        with pytest.raises(ProviderUnavailable, match="finish_reason=length") as caught:
            run(function_provider(script))
        assert len(script.calls) == 2, "one degraded retry, then the retry queue's turn"
        assert type(caught.value) is ProviderUnavailable, "the internal marker never escapes"

    @pytest.mark.parametrize("effort", ["low", "none"])
    def test_a_length_stop_at_the_effort_floor_is_not_retried(self, effort: ReasoningEffort):
        script = Script(reply(None, finish_reason="length"))
        spec = replace(resolve("small"), reasoning_effort=effort)
        with pytest.raises(ProviderUnavailable, match="currently 32000") as caught:
            run(function_provider(script, spec))
        assert len(script.calls) == 1
        assert type(caught.value) is ProviderUnavailable

    @pytest.mark.parametrize(
        ("effort", "sent"),
        [("max", ["max", "medium"]), ("xhigh", ["xhigh", "medium"]), ("high", ["high", "medium"])],
    )
    def test_the_retry_steps_past_every_effort_the_model_would_get_as_the_same_level(
        self, effort: ReasoningEffort, sent: list[str], captured_logs: list[str]
    ):
        """A Gemini model with no level above HIGH gets max, xhigh and high as one request."""
        script = Script(reply(None, finish_reason="length"), reply())
        spec = replace(resolve_model("google:gemini-4-carbon"), reasoning_effort=effort)
        levels = GoogleModelProfile(
            **NATIVE_PROFILE, google_thinking_levels=frozenset({"LOW", "MEDIUM", "HIGH"})
        )
        provider = PydanticAiStructuredProvider(
            spec, model_factory=lambda: FunctionModel(script, profile=levels)
        )
        assert run(provider).verdict is Verdict.BUG
        assert [call.model_request_parameters.thinking for call in script.calls] == sent
        [warning] = [line for line in captured_logs if "length stop" in line]
        assert "at effort=high " in warning, "the level the cut request carried"
        assert "once at effort=medium " in warning

    def test_no_second_call_is_made_when_no_lower_effort_changes_the_request(
        self, captured_logs: list[str]
    ):
        script = Script(reply(None, finish_reason="length"))
        spec = replace(resolve_model("google:gemini-4-carbon"), reasoning_effort="max")
        one_level = GoogleModelProfile(**NATIVE_PROFILE, google_thinking_levels=frozenset({"HIGH"}))
        provider = PydanticAiStructuredProvider(
            spec, model_factory=lambda: FunctionModel(script, profile=one_level)
        )
        with pytest.raises(ProviderUnavailable, match="finish_reason=length") as caught:
            run(provider)
        assert type(caught.value) is ProviderUnavailable
        assert len(script.calls) == 1
        assert not [line for line in captured_logs if "length stop" in line]

    @pytest.mark.parametrize("target", ["bedrock:gpt-6-luna", "anthropic:claude-opus-5-5"])
    @pytest.mark.parametrize("effort", ["none", "low", "medium", "high", "xhigh", "max"])
    def test_gpt_and_claude_get_the_effort_as_it_is_spelled(
        self, target: str, effort: ReasoningEffort
    ):
        assert sent_effort(resolve_model(target), effort, NATIVE_PROFILE) == effort

    @pytest.mark.parametrize(
        ("profile", "effort", "level"),
        [
            # No level set stated: the default four, MINIMAL to HIGH.
            (GoogleModelProfile(), "max", "high"),
            (GoogleModelProfile(), "none", "minimal"),
            (GoogleModelProfile(google_supports_minimal_thinking_level=False), "none", "low"),
            # A tie between two levels goes to the lower one.
            (
                GoogleModelProfile(google_thinking_levels=frozenset({"LOW", "HIGH"})),
                "medium",
                "low",
            ),
            (
                GoogleModelProfile(google_thinking_levels=frozenset({"MINIMAL", "HIGH"})),
                "low",
                "minimal",
            ),
            # A model that takes a thinking budget, or names no level, gets no level at all.
            (GoogleModelProfile(google_supports_thinking_level=False), "xhigh", "xhigh"),
            (GoogleModelProfile(google_thinking_levels=frozenset()), "high", "high"),
        ],
    )
    def test_a_gemini_effort_is_the_nearest_level_in_the_models_profile(
        self, profile: GoogleModelProfile, effort: ReasoningEffort, level: str
    ):
        spec = resolve_model("google:gemini-4-hydrogen")
        assert sent_effort(spec, effort, profile) == level

    def test_the_degrade_retry_logs_one_warning(self, captured_logs: list[str]):
        run(function_provider(Script(reply(None, finish_reason="length"), reply())))
        warnings = [line for line in captured_logs if "length stop" in line]
        assert len(warnings) == 1
        assert "effort=high" in warnings[0]
        assert "effort=medium" in warnings[0]

    @pytest.mark.parametrize("finish_reason", ["tool_call", "error"])
    def test_any_other_finish_reason_is_provider_unavailable(self, finish_reason: str):
        script = Script(reply(finish_reason=finish_reason))
        with pytest.raises(
            ProviderUnavailable, match=f"unexpected finish_reason='{finish_reason}'"
        ):
            run(function_provider(script))

    def test_no_text_part_is_provider_unavailable(self):
        response = ModelResponse(parts=[ThinkingPart("...")], usage=usage(), finish_reason="stop")
        with pytest.raises(
            ProviderUnavailable, match=r"no text content \(part kinds: \['thinking'\]\)"
        ):
            run(function_provider(Script(response)))

    def test_text_that_is_not_json_is_provider_unavailable(self):
        with pytest.raises(ProviderUnavailable, match="not valid JSON") as caught:
            run(function_provider(Script(reply("not json at all"))))
        assert "not json at all" not in str(caught.value)

    def test_json_that_fails_the_schema_is_provider_unavailable(self):
        with pytest.raises(ProviderUnavailable, match="failed pydantic validation"):
            run(function_provider(Script(reply('{"wrong": "shape"}'))))

    def test_pydantic_is_the_second_gate_behind_the_hosts_schema(self):
        """A bound the host's strict mode drops from the wire schema still holds."""
        over = OK_JSON.replace('"n":2', '"n":9')
        with pytest.raises(ProviderUnavailable, match=r"inner\.n: less_than_equal") as caught:
            run(function_provider(Script(reply(over))))
        assert "9" not in str(caught.value).split("validation", 1)[1], (
            "no response value in the error"
        )


class TestEnumCaseFold:
    """Claude may answer an enum value in another letter case than the schema declares."""

    def test_a_case_variant_folds_onto_the_declared_member(self):
        script = Script(reply(OK_JSON.replace('"bug"', '"Bug"')))
        assert run(function_provider(script, "bedrock:claude-haiku-5-5")).verdict is Verdict.BUG

    def test_fold_reaches_enums_behind_defs_inside_lists_and_optionals(self):
        script = Script(reply('{"pairs":[{"kind":"BUG"},{"kind":"Feature"}],"lead":"QUESTION"}'))
        result = run(function_provider(script), Pairs)
        assert [pair.kind for pair in result.pairs] == [Verdict.BUG, Verdict.FEATURE]
        assert result.lead is Verdict.QUESTION

    def test_a_value_matching_no_member_passes_through_for_pydantic(self):
        script = Script(reply(OK_JSON.replace('"bug"', '"defect"')))
        with pytest.raises(ProviderUnavailable, match="verdict: enum"):
            run(function_provider(script))

    def test_an_ambiguous_fold_is_left_alone(self):
        node = {"enum": ["a", "A"], "type": "string"}
        assert fold_enum_case("a", node, {}) == "a"
        assert fold_enum_case("A", node, {}) == "A"
        node = {"enum": ["ab", "AB"], "type": "string"}
        assert fold_enum_case("Ab", node, {}) == "Ab"

    def test_a_non_string_or_exact_value_is_untouched(self):
        schema = Triage.model_json_schema()
        data = {"verdict": "bug", "reason": "BUG", "inner": {"n": 1, "note": None}, "tags": ["BUG"]}
        assert fold_enum_case(data, schema, schema["$defs"]) == data


class TestUsageAccounting:
    def test_every_counter_maps_onto_the_ports_fields(self):
        mapped = to_call_usage(usage(tokens_in=120, tokens_out=40, reasoning=25, cached=100))
        assert mapped == CallUsage(
            input_tokens=120, output_tokens=40, reasoning_tokens=25, cached_tokens=100
        )

    def test_a_response_that_reports_nothing_counts_zero(self):
        assert to_call_usage(RequestUsage()) == CallUsage()

    def test_usage_accumulates_across_calls(self):
        provider = function_provider(Script())
        run(provider)
        run(provider)
        assert provider.usage.summary() == {
            "calls": 2,
            "input_tokens": 240,
            "output_tokens": 80,
            "reasoning_tokens": 50,
            "cached_tokens": 200,
            "long_input_tokens": 0,
            "long_output_tokens": 0,
        }

    def test_a_refused_call_is_counted_before_the_refusal_is_raised(self):
        provider = function_provider(Script(reply(None, finish_reason="content_filter")))
        with pytest.raises(RefusalError):
            run(provider)
        assert provider.usage.summary()["calls"] == 1
        assert provider.usage.summary()["input_tokens"] == 120

    def test_a_truncated_call_and_its_degraded_retry_are_both_counted(self):
        provider = function_provider(Script(reply(None, finish_reason="length")))
        with pytest.raises(ProviderUnavailable):
            run(provider)
        assert provider.usage.summary()["calls"] == 2
        assert provider.usage.summary()["output_tokens"] == 80

    def test_a_call_that_fails_validation_is_counted(self):
        provider = function_provider(Script(reply("not json")))
        with pytest.raises(ProviderUnavailable):
            run(provider)
        assert provider.usage.summary()["calls"] == 1

    def test_two_providers_can_feed_one_accumulator(self):
        shared = UsageAccumulator()
        run(function_provider(Script(), usage_into=shared))
        run(function_provider(Script(), "bedrock:claude-haiku-5-5", usage_into=shared))
        assert shared.summary()["calls"] == 2

    @pytest.mark.parametrize(
        ("target", "tokens_in", "long"),
        [
            ("bedrock:gpt-6-luna", 272_001, True),
            ("bedrock:gpt-6-luna", 272_000, False),
            ("openai:gpt-6.3-astra", 272_001, True),
            ("bedrock:claude-haiku-5-5", 100_001, True),
            ("anthropic:claude-haiku-5-5", 100_000, False),
            ("bedrock:claude-sonnet-5-5", 900_000, False),
            ("google:gemini-4-carbon", 900_000, False),
        ],
    )
    def test_a_call_over_the_models_threshold_is_marked_long(
        self, target: str, tokens_in: int, long: bool
    ):
        script = Script(reply(request_usage=usage(tokens_in=tokens_in, tokens_out=500)))
        provider = function_provider(script, target)
        run(provider)
        summary = provider.usage.summary()
        assert summary["long_input_tokens"] == (tokens_in if long else 0)
        assert summary["long_output_tokens"] == (500 if long else 0)


class TestRetry:
    """One owner: the adapter's tenacity policy, over pydantic-ai's transient errors."""

    def test_the_declared_policy_is_ten_attempts_exponential_two_to_sixty_seconds(self):
        assert MAX_ATTEMPTS == 10
        assert isinstance(RETRY_WAIT, wait_exponential)
        assert DECLARED_WAIT == (2, 2, 60)

    def test_the_waits_grow_from_two_seconds_to_a_sixty_second_ceiling(self):
        declared = wait_exponential(DECLARED_WAIT[0], min=DECLARED_WAIT[1], max=DECLARED_WAIT[2])
        waits = [declared(_attempt(number)) for number in range(1, 10)]
        assert waits == [2, 4, 8, 16, 32, 60, 60, 60, 60]

    def test_the_transient_set_is_the_one_the_policy_was_written_for(self):
        """A change to pydantic-ai's set changes what gets ten attempts: decide, then move this."""
        assert {error.__name__ for error in TRANSIENT_MODEL_ERRORS} == {
            "ModelRateLimitError",
            "ModelUnavailableError",
            "ModelServerError",
            "ModelConnectionError",
            "ModelEmptyResponseError",
        }

    @pytest.mark.parametrize(
        "error",
        [
            RATE_LIMIT,
            ModelUnavailableError("fake-model", "503"),
            ModelServerError("fake-model", "500"),
            ModelConnectionError("fake-model", "connection reset"),
            ModelEmptyResponseError("fake-model", "empty"),
        ],
        ids=lambda error: type(error).__name__,
    )
    def test_each_transient_error_is_retried_until_the_host_answers(self, error: Exception):
        script = Script(error, error, reply())
        assert run(function_provider(script)).verdict is Verdict.BUG
        assert len(script.calls) == 3

    @pytest.mark.parametrize("target", ["bedrock:gpt-6-luna", "bedrock:claude-haiku-5-5"])
    def test_bedrocks_model_error_status_is_retried_until_the_host_answers(self, target: str):
        """HTTP 424 has no category in pydantic-ai, so it is not in the transient set."""
        failed = ModelHTTPError(424, "fake-model", {"message": "The model returned an error."})
        script = Script(failed, failed, reply())
        assert run(function_provider(script, target)).verdict is Verdict.BUG
        assert len(script.calls) == 3

    def test_a_424_from_another_host_is_not_retried(self):
        failed = ModelHTTPError(424, "fake-model", {"message": "failed dependency"})
        script = Script(failed)
        with pytest.raises(ProviderUnavailable):
            run(function_provider(script, "openai:gpt-6-luna"))
        assert len(script.calls) == 1

    def test_a_transient_error_that_never_clears_is_wrapped_after_ten_attempts(self):
        script = Script(RATE_LIMIT)
        with pytest.raises(
            ProviderUnavailable, match="ModelRateLimitError: 429 slow down"
        ) as caught:
            run(function_provider(script))
        assert len(script.calls) == 10
        assert caught.value.__cause__ is RATE_LIMIT

    def test_each_backoff_logs_one_warning_that_names_the_attempt(self, captured_logs: list[str]):
        run(function_provider(Script(RATE_LIMIT, RATE_LIMIT, reply())))
        warnings = [line for line in captured_logs if "model request retry" in line]
        assert [line.split(" in ")[0] for line in warnings] == [
            "model request retry 1/10",
            "model request retry 2/10",
        ]
        assert all("ModelRateLimitError" in line for line in warnings)

    @pytest.mark.parametrize(
        "error",
        [
            ModelAuthenticationError("fake-model", "401"),
            ModelRequestRejectedError("fake-model", "400"),
            ModelInvalidResponseError("fake-model", "garbled"),
        ],
        ids=lambda error: type(error).__name__,
    )
    def test_an_error_no_resend_can_fix_is_raised_on_the_first_attempt(self, error: Exception):
        script = Script(error)
        with pytest.raises((ProviderMisconfigured, ProviderUnavailable)):
            run(function_provider(script))
        assert len(script.calls) == 1


class TestErrorMapping:
    """Which failures end the run, and which go to the retry queue."""

    @pytest.mark.parametrize(
        "error",
        [
            ModelAuthenticationError("fake-model", "401 invalid key"),
            ModelNotFoundError("fake-model", "404 no such model"),
            ModelQuotaExceededError("fake-model", "insufficient_quota"),
            ModelFeatureUnsupportedError("fake-model", "native_output", "no JSON schema output"),
            UserError("an invalid setting"),
        ],
        ids=lambda error: type(error).__name__,
    )
    def test_an_account_or_configuration_failure_ends_the_run(self, error: Exception):
        script = Script(reply(), error)
        provider = function_provider(script, "openai:gpt-6-luna")
        run(provider)  # even after the host has answered once
        with pytest.raises(ProviderMisconfigured, match=type(error).__name__) as caught:
            run(provider)
        assert caught.value.host == "openai"
        assert caught.value.hint
        assert caught.value.__cause__ is error

    def test_a_rejected_credential_hint_names_the_variable_and_the_model(self):
        script = Script(ModelAuthenticationError("fake-model", "401"))
        with pytest.raises(ProviderMisconfigured) as caught:
            run(function_provider(script, "google:gemini-4-hydrogen"))
        assert caught.value.hint == (
            "set GOOGLE_API_KEY or GEMINI_API_KEY to a Gemini API key, "
            "and check that it may call gemini-4-hydrogen"
        )

    def test_a_denied_gpt_call_on_bedrock_names_the_project_resource_the_responses_api_checks(
        self,
    ):
        """A policy scoped to model ARNs passes InvokeModel and is denied here; say why."""
        script = Script(ModelAuthenticationError("fake-model", "403 AccessDeniedException"))
        with pytest.raises(ProviderMisconfigured) as caught:
            run(function_provider(script, "bedrock:gpt-6-luna"))
        assert "may call global.openai.gpt-6-luna" in caught.value.hint
        assert "bedrock:InvokeModel" in caught.value.hint
        assert "project/default" in caught.value.hint
        script = Script(ModelAuthenticationError("fake-model", "403 AccessDeniedException"))
        with pytest.raises(ProviderMisconfigured) as caught:
            run(function_provider(script, "bedrock:claude-haiku-5-5"))
        assert "project/default" not in caught.value.hint

    def test_a_used_up_quota_says_so(self):
        script = Script(ModelQuotaExceededError("fake-model", "daily quota"))
        with pytest.raises(ProviderMisconfigured) as caught:
            run(function_provider(script, "google:gemini-3.5-flash-lite"))
        assert caught.value.hint == "the account's quota or credit on the google host is used up"

    @pytest.mark.parametrize("answered_first", [False, True])
    def test_bedrocks_wording_for_an_unknown_model_ends_the_run(self, answered_first: bool):
        """Bedrock's 400 for a model id it does not know has no category; its message names it."""
        rejected = _rejected({"message": "The provided model identifier is invalid."})
        script = Script(reply(), rejected) if answered_first else Script(rejected)
        provider = function_provider(script, "bedrock:gpt-6.3-astra")
        if answered_first:
            run(provider)
        with pytest.raises(ProviderMisconfigured, match="model identifier is invalid") as caught:
            run(provider)
        assert caught.value.host == "bedrock"
        assert caught.value.hint == (
            "check that the bedrock host serves global.openai.gpt-6.3-astra to this account"
        )

    def test_that_wording_from_another_host_is_an_ordinary_rejection(self):
        rejected = _rejected({"message": "The provided model identifier is invalid."})
        with pytest.raises(ProviderUnavailable) as caught:
            run(function_provider(Script(rejected), "openai:gpt-6-luna"))
        assert type(caught.value) is ports.RequestRejected

    @pytest.mark.parametrize(
        "body",
        [
            {"message": "The provided model identifier is invalid."},
            {"message": "  the provided model identifier is invalid"},
            {"error": {"message": "The provided model identifier is invalid.", "code": None}},
        ],
        ids=["plain", "padded-lowercase", "nested-in-error"],
    )
    def test_the_wording_is_read_from_the_start_of_the_bodys_message(self, body: dict[str, Any]):
        with pytest.raises(ProviderMisconfigured, match="model identifier is invalid"):
            run(function_provider(Script(_rejected(body)), "bedrock:claude-haiku-5-5"))

    @pytest.mark.parametrize(
        "body",
        [
            {
                "message": "Malformed input request: #/messages/0/content: 'the provided model "
                "identifier is invalid' is not valid, please reformat your input and try again."
            },
            {
                "message": "Malformed input request",
                "detail": "the provided model identifier is invalid",
            },
            {"note": "The provided model identifier is invalid."},
            {"message": {"text": "The provided model identifier is invalid."}},
            "<html>The provided model identifier is invalid.</html>",
        ],
        ids=[
            "quoted-later-in-the-message",
            "in-another-field",
            "no-message-field",
            "a-message-that-is-no-string",
            "a-body-that-is-no-object",
        ],
    )
    def test_the_wording_anywhere_else_in_a_rejection_does_not_end_the_run(self, body: object):
        """A validation error can quote the prompt, and a prompt can hold any sentence."""
        with pytest.raises(ProviderUnavailable) as caught:
            run(function_provider(Script(_rejected(body)), "bedrock:claude-haiku-5-5"))
        assert type(caught.value) is ports.RequestRejected

    def test_an_overflow_wording_quoted_later_in_a_message_is_not_an_overflow(self):
        body = {"message": "Malformed input request: 'prompt is too long' is not a valid value"}
        with pytest.raises(ProviderUnavailable) as caught:
            run(function_provider(Script(_rejected(body)), "bedrock:gpt-6-luna"))
        assert "context window" not in str(caught.value)

    @pytest.mark.parametrize("target", ROUTES)
    def test_a_rejection_with_no_named_cause_is_about_its_one_request_on_a_first_call(
        self, target: str
    ):
        """No answer has come back yet, and that is no evidence about the configuration."""
        script = Script(ModelRequestRejectedError("fake-model", "400 input rejected"))
        with pytest.raises(ProviderUnavailable, match="ModelRequestRejectedError") as caught:
            run(function_provider(script, target))
        assert type(caught.value) is ports.RequestRejected, "queued like any failure, and countable"
        assert caught.value.host == resolve_model(target).host
        assert len(script.calls) == 1

    @pytest.mark.parametrize(
        "error",
        [
            ModelHTTPError(424, "fake-model", {"message": "dependency failed"}),
            ModelHTTPError(409, "fake-model", {"message": "conflict"}),
            ModelHTTPError.for_category(
                ModelRequestRejectedError,
                status_code=400,
                model_name="fake-model",
                body={"message": "Operation not allowed"},
            ),
        ],
        ids=["424", "409", "400"],
    )
    def test_a_status_the_host_gives_no_category_and_no_wait_repairs_is_a_rejection(
        self, error: Exception
    ):
        with pytest.raises(ProviderUnavailable) as caught:
            run(function_provider(Script(error), "openai:gpt-6-luna"))
        assert type(caught.value) is ports.RequestRejected

    @pytest.mark.parametrize(
        "error",
        [
            ModelRateLimitError("fake-model", "429"),
            ModelUnavailableError("fake-model", "503"),
            ModelServerError("fake-model", "500"),
            ModelConnectionError("fake-model", "connection reset"),
            ModelEmptyResponseError("fake-model", "empty"),
            ModelInvalidResponseError("fake-model", "garbled"),
            ModelContextWindowExceededError("fake-model", "prompt is too long"),
        ],
        ids=lambda error: type(error).__name__,
    )
    def test_a_transient_failure_an_overflow_and_an_unusable_answer_are_not_rejections(
        self, error: Exception
    ):
        """Only a rejection with no name counts toward "the host takes nothing"."""
        with pytest.raises(ProviderUnavailable) as caught:
            run(function_provider(Script(error), "openai:gpt-6-luna"))
        assert type(caught.value) is ProviderUnavailable

    def test_an_input_over_the_context_window_never_ends_the_run(self):
        script = Script(ModelContextWindowExceededError("fake-model", "prompt is too long"))
        with pytest.raises(ProviderUnavailable, match="ModelContextWindowExceededError"):
            run(function_provider(script))

    @pytest.mark.parametrize("target", ROUTES)
    def test_an_error_an_sdk_raises_while_sending_one_request_is_about_that_request(
        self, target: str
    ):
        """The client is built by then; what one request raises says nothing about the next."""
        script = Script(ValueError("could not serialize the request"))
        with pytest.raises(ProviderUnavailable, match="ValueError") as caught:
            run(function_provider(script, target))
        assert type(caught.value) is ProviderUnavailable
        assert len(script.calls) == 1

    @pytest.mark.parametrize("target", ROUTES)
    @pytest.mark.parametrize(
        "error",
        [
            ValueError("Invalid endpoint: https://bedrock-runtime..amazonaws.com"),
            OpenAIError("The Bedrock AWS `region` is invalid."),
            ModelConnectionError("fake-model", "looks transient, is raised by the factory"),
            TypeError("unexpected keyword argument"),
        ],
        ids=lambda error: type(error).__name__,
    )
    def test_a_client_that_cannot_be_built_ends_the_run(self, target: str, error: Exception):
        """Building a client reads settings and never the unit, so every unit would fail alike."""
        built: list[int] = []

        def factory() -> Any:
            built.append(1)
            raise error

        spec = resolve_model(target)
        provider = PydanticAiStructuredProvider(spec, region=REGION, model_factory=factory)
        with pytest.raises(ProviderMisconfigured, match="could not be built") as caught:
            run(provider)
        assert caught.value.host == spec.host
        assert type(error).__name__ in str(caught.value)
        assert caught.value.hint
        assert caught.value.__cause__ is error
        assert built == [1], "never retried: the settings are the same on the next attempt"
        assert provider.usage.summary()["calls"] == 0

    def test_a_domain_error_from_building_the_client_passes_through_as_it_is(self):
        refused = ProviderMisconfigured("no API key for the openai host", host="openai", hint="h")

        def factory() -> Any:
            raise refused

        provider = PydanticAiStructuredProvider(
            resolve_model("openai:gpt-6-luna"), model_factory=factory
        )
        with pytest.raises(ProviderMisconfigured) as caught:
            run(provider)
        assert caught.value is refused

    def test_the_text_of_a_build_error_is_redacted_and_bounded(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-live-0123456789")

        def factory() -> Any:
            msg = "bad header value sk-live-0123456789 " + "y" * 2000
            raise ValueError(msg)

        provider = PydanticAiStructuredProvider(
            resolve_model("openai:gpt-6-luna"), model_factory=factory
        )
        with pytest.raises(ProviderMisconfigured) as caught:
            run(provider)
        assert "sk-live" not in str(caught.value)
        assert len(str(caught.value)) <= 600

    @pytest.mark.parametrize("answered_first", [False, True])
    @pytest.mark.parametrize(
        ("target", "error"),
        [
            (
                "bedrock:claude-haiku-5-5",
                RuntimeError("Could not resolve AWS credentials from session"),
            ),
            (
                "bedrock:gpt-6-luna",
                OpenAIError("Could not find credentials for Bedrock. Pass a bearer credential."),
            ),
        ],
        ids=["anthropic-sdk", "openai-sdk"],
    )
    def test_an_sdk_that_finds_no_aws_credentials_ends_the_run(
        self, target: str, error: Exception, answered_first: bool
    ):
        script = Script(reply(), error) if answered_first else Script(error)
        provider = function_provider(script, target)
        if answered_first:
            run(provider)
        with pytest.raises(ProviderMisconfigured, match="AWS credentials") as caught:
            run(provider)
        assert "AWS_BEARER_TOKEN_BEDROCK" in caught.value.hint

    def test_a_credential_failure_inside_a_transient_error_is_not_retried(self):
        """pydantic-ai reports a failed credential refresh as a connection error."""
        from botocore.exceptions import CredentialRetrievalError

        transient = ModelConnectionError("fake-model", "Failed to retrieve AWS credentials")
        transient.__cause__ = CredentialRetrievalError(provider="process", error_msg="stderr")
        script = Script(transient)
        with pytest.raises(ProviderMisconfigured, match="CredentialRetrievalError") as caught:
            run(function_provider(script, "bedrock:gpt-6-luna"))
        assert len(script.calls) == 1
        assert "stderr" not in str(caught.value)

    @pytest.mark.parametrize("wrapped", [True, False], ids=["inside-a-connection-error", "raw"])
    @pytest.mark.parametrize("kind", sorted(BOTOCORE_TRANSIENT))
    def test_a_transient_botocore_error_while_refreshing_credentials_is_retried(
        self, kind: str, wrapped: bool, captured_logs: list[str]
    ):
        """The token service being unreachable for a moment is no fault of the configuration."""
        script = Script(_refresh_failure(kind, wrapped=wrapped), _refresh_failure(kind), reply())
        assert run(function_provider(script, "bedrock:claude-haiku-5-5")).verdict is Verdict.BUG
        assert len(script.calls) == 3
        assert len([line for line in captured_logs if "model request retry" in line]) == 2

    @pytest.mark.parametrize("kind", sorted(BOTOCORE_TRANSIENT))
    def test_a_transient_refresh_failure_that_never_clears_goes_to_the_retry_queue(self, kind: str):
        script = Script(_refresh_failure(kind))
        with pytest.raises(ProviderUnavailable) as caught:
            run(function_provider(script, "bedrock:gpt-6-luna"))
        assert type(caught.value) is ProviderUnavailable
        assert len(script.calls) == MAX_ATTEMPTS

    def test_a_denied_client_error_while_refreshing_credentials_still_ends_the_run(self):
        from botocore.exceptions import ClientError

        denied = ClientError(
            {"Error": {"Code": "AccessDenied", "Message": "not authorized to assume the role"}},
            "AssumeRole",
        )
        script = Script(denied)
        with pytest.raises(ProviderMisconfigured, match="ClientError") as caught:
            run(function_provider(script, "bedrock:gpt-6-luna"))
        assert len(script.calls) == 1
        assert "not authorized" not in str(caught.value)

    def test_a_transient_botocore_error_from_another_host_is_not_this_rules_business(self):
        script = Script(_refresh_failure("EndpointConnectionError", wrapped=False))
        with pytest.raises(ProviderUnavailable):
            run(function_provider(script, "openai:gpt-6-luna"))
        assert len(script.calls) == 1

    @pytest.mark.parametrize("target", ["bedrock:claude-haiku-5-5", "bedrock:gpt-6-luna"])
    @pytest.mark.parametrize(
        ("command", "kind"),
        [
            ("/nonexistent/bin/helper --json", "FileNotFoundError"),
            (f"{sys.executable} -c \"print('HELPER-OUTPUT')\"", "JSONDecodeError"),
        ],
        ids=["missing-program", "output-that-is-not-json"],
    )
    def test_a_credential_helper_that_fails_ends_the_run_on_both_routes(
        self, target: str, command: str, kind: str
    ):
        """botocore lets a helper's own error through; raised from inside it, it is a credential's."""
        calls: list[int] = []

        def script(_messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            calls.append(1)
            _run_credential_helper(command)
            raise AssertionError

        with pytest.raises(ProviderMisconfigured, match="AWS credentials") as caught:
            run(function_provider(script, target))
        assert kind in str(caught.value)
        assert "HELPER-OUTPUT" not in str(caught.value)
        assert "/nonexistent" not in str(caught.value)
        assert caught.value.host == "bedrock"
        assert calls == [1]

    def test_the_same_error_raised_outside_botocore_is_about_its_one_request(self):
        script = Script(FileNotFoundError(2, "No such file or directory"))
        with pytest.raises(ProviderUnavailable) as caught:
            run(function_provider(script, "bedrock:claude-haiku-5-5"))
        assert type(caught.value) is ProviderUnavailable

    def test_a_domain_error_is_never_retried(self):
        from botocore.exceptions import EndpointConnectionError

        error = ProviderMisconfigured("the AWS configuration did not load", host="bedrock")
        error.__cause__ = EndpointConnectionError(endpoint_url="https://sts.amazonaws.com/")
        assert is_retryable(error, "bedrock") is False

    def test_a_feature_the_model_lacks_names_the_model_and_not_the_key(self):
        error = ModelFeatureUnsupportedError("fake-model", "native_output", "no JSON schema output")
        with pytest.raises(ProviderMisconfigured) as caught:
            run(function_provider(Script(error), "openai:gpt-6-luna"))
        assert "gpt-6-luna" in caught.value.hint
        assert "OPENAI_API_KEY" not in caught.value.hint

    @pytest.mark.parametrize(
        "error",
        [ModelInvalidResponseError("fake-model", "garbled"), ModelServerError("fake-model", "500")],
        ids=lambda error: type(error).__name__,
    )
    def test_everything_else_is_provider_unavailable(self, error: Exception):
        with pytest.raises(ProviderUnavailable) as caught:
            run(function_provider(Script(error)))
        assert type(caught.value) is ProviderUnavailable

    def test_a_rejected_credential_is_reported_by_status_and_class_alone(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """A host can echo the key, or part of it, in the body of the very error that refuses it."""
        monkeypatch.setenv("OPENAI_API_KEY", "sk-live-0123456789")
        echoed = ModelHTTPError.for_category(
            ModelAuthenticationError,
            status_code=401,
            model_name="fake-model",
            body={"message": "Incorrect API key provided: sk-live-********6789."},
        )
        with pytest.raises(ProviderMisconfigured) as caught:
            run(function_provider(Script(echoed), "openai:gpt-6-luna"))
        assert str(caught.value) == (
            "ModelAuthenticationError: HTTP 401 from the openai host for gpt-6-luna"
        )

    def test_the_error_text_is_redacted_and_then_cut_to_one_bounded_line(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-live-0123456789")
        echoed = ModelRequestRejectedError(
            "fake-model", "bad request\n" + "x" * 455 + " sk-live-0123456789 " + "y" * 2000
        )
        with pytest.raises(ProviderUnavailable) as caught:
            run(function_provider(Script(echoed), "openai:gpt-6-luna"))
        text = str(caught.value)
        assert "sk-live" not in text, "a cut made first would have left the key's opening"
        assert "\n" not in text
        assert len(text) <= 500

    @pytest.mark.parametrize("value", [" ", "abc", "1234567"], ids=repr)
    def test_a_value_too_short_to_be_a_credential_is_left_in_the_text(
        self, value: str, monkeypatch: pytest.MonkeyPatch
    ):
        """Replacing a one-space token would turn every space of the message into a marker."""
        monkeypatch.setenv("AWS_SESSION_TOKEN", value)
        text = f"input rejected for a reason: abc 1234567{value}."
        with pytest.raises(ProviderUnavailable) as caught:
            run(
                function_provider(
                    Script(ModelRequestRejectedError("fake-model", text)), "bedrock:gpt-6-luna"
                )
            )
        assert text in str(caught.value)
        assert "[credential]" not in str(caught.value)

    def test_a_value_of_eight_characters_is_still_replaced(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("AWS_SESSION_TOKEN", "12345678")
        error = ModelRequestRejectedError("fake-model", "token 12345678 was echoed")
        with pytest.raises(ProviderUnavailable) as caught:
            run(function_provider(Script(error), "bedrock:gpt-6-luna"))
        assert "12345678" not in str(caught.value)
        assert "token [credential] was echoed" in str(caught.value)

    @pytest.mark.parametrize(
        ("target", "variable"),
        [
            ("openai:gpt-6-luna", "OPENAI_API_KEY"),
            ("anthropic:claude-haiku-5-5", "ANTHROPIC_API_KEY"),
            ("google:gemini-4-hydrogen", "GOOGLE_API_KEY or GEMINI_API_KEY"),
            ("bedrock:gpt-6-luna", "AWS_BEARER_TOKEN_BEDROCK"),
            ("bedrock:claude-haiku-5-5", "AWS_BEARER_TOKEN_BEDROCK"),
        ],
    )
    def test_a_host_with_no_credential_ends_the_run_on_the_first_call(
        self, target: str, variable: str
    ):
        """No request leaves: the model is never built without something to authenticate with."""
        spec = resolve_model(target)
        provider = PydanticAiStructuredProvider(spec, region="us-east-1")
        with pytest.raises(ProviderMisconfigured) as caught:
            run(provider)
        assert caught.value.host == spec.host
        assert variable in caught.value.hint
        assert provider.usage.summary()["calls"] == 0

    def test_a_missing_host_sdk_ends_the_run_with_an_install_hint(
        self, monkeypatch: pytest.MonkeyPatch, host_credentials: None
    ):
        def missing(*_: object) -> None:
            msg = "Please install `google-genai` to use the Google model"
            raise ImportError(msg)

        monkeypatch.setattr(
            "atif_models.infrastructure.pydantic_ai_provider._google_model", missing
        )
        with pytest.raises(
            ProviderMisconfigured, match="SDK for the google host is not installed"
        ) as caught:
            build_model(resolve_model("google:gemini-4-carbon"))
        assert "reinstall atif-sql" in caught.value.hint


class TestConcurrency:
    def test_the_limiter_bounds_calls_in_flight(self):
        in_flight = 0
        peak = 0

        async def slow(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            await asyncio.sleep(0.01)
            in_flight -= 1
            return reply()

        provider = function_provider(slow, concurrency=3)

        async def many() -> list[Any]:
            return await asyncio.gather(
                *(
                    provider.classify_structured(system="s", prompt="p", schema=Triage)
                    for _ in range(12)
                )
            )

        assert len(asyncio.run(many())) == 12
        assert peak == 3

    def test_the_degraded_retry_runs_inside_the_slot_its_first_attempt_took(self):
        """With one slot, a retry that asked for a second slot would wait on itself forever."""
        order: list[str] = []

        async def truncated_then_ok(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            effort = (info.model_settings or {}).get("openai_reasoning_effort")
            part = messages[0].parts[0]
            assert isinstance(part, UserPromptPart)
            order.append(f"{part.content}@{effort}")
            await asyncio.sleep(0)
            return reply(None, finish_reason="length") if effort == "high" else reply()

        provider = function_provider(truncated_then_ok, concurrency=1)

        async def two() -> None:
            with anyio.fail_after(5):
                await asyncio.gather(
                    provider.classify_structured(system="s", prompt="a", schema=Triage),
                    provider.classify_structured(system="s", prompt="b", schema=Triage),
                )

        asyncio.run(two())
        assert order == ["a@high", "a@medium", "b@high", "b@medium"]


class TestEventLoops:
    """One provider serves one ``asyncio.run``; a client never crosses into another loop."""

    def test_the_model_is_built_once_per_event_loop(self):
        built: list[int] = []

        def factory() -> FunctionModel:
            built.append(len(built))
            return FunctionModel(Script(), profile=NATIVE_PROFILE)

        provider = PydanticAiStructuredProvider(
            resolve("small"), region="us-east-1", model_factory=factory
        )

        async def twice() -> None:
            await provider.classify_structured(system="s", prompt="p", schema=Triage)
            await provider.classify_structured(system="s", prompt="p", schema=Triage)

        asyncio.run(twice())
        assert built == [0], "two calls in one loop share the model"
        asyncio.run(twice())
        assert built == [0, 1], "a second loop gets a model, and a client, of its own"


class TestLogging:
    def test_no_log_line_or_error_carries_prompt_or_response_text(self, captured_logs: list[str]):
        secret_prompt = "the user's private transcript"
        outcomes: list[ModelResponse | BaseException] = [
            reply(),
            reply("refusal words the model wrote", finish_reason="content_filter"),
            reply('{"verdict":"bug","reason":"cut off he', finish_reason="length"),
            reply('{"verdict":"bug","reason":"cut off he', finish_reason="length"),
            reply('{"verdict":"nonsense-value","reason":"leaky reason text"}'),
            RATE_LIMIT,
            reply("leaky non-json text"),
        ]
        provider = function_provider(Script(*outcomes))
        errors: list[str] = []
        for _ in range(5):
            try:
                anyio.run(
                    lambda: provider.classify_structured(
                        system="the system prompt text", prompt=secret_prompt, schema=Triage
                    )
                )
            except (RefusalError, ProviderUnavailable) as exc:
                errors.append(str(exc))
        assert len(errors) == 4
        for line in (*captured_logs, *errors):
            for leaked in (
                secret_prompt,
                "system prompt text",
                "refusal words",
                "cut off he",
                "leaky",
            ):
                assert leaked not in line

    def test_the_adapter_switches_pydantic_ais_banner_and_version_check_off(self):
        """Importing the adapter is what sets them, and each is read by presence."""
        assert "PYDANTIC_AI_NO_BANNER" in os.environ
        assert "PYDANTIC_AI_NO_VERSION_CHECK" in os.environ


class TestFactory:
    @pytest.mark.parametrize("target", ROUTES)
    def test_every_host_gets_the_one_adapter_bound_to_its_spec(self, target: str):
        spec = resolve_model(target)
        shared = UsageAccumulator()
        provider = build_structured_provider(spec, region="us-east-1", concurrency=4, usage=shared)
        assert isinstance(provider, PydanticAiStructuredProvider)
        assert provider.spec is spec
        assert provider.usage is shared
        assert provider.provider == provider_tag(spec)

    def test_the_region_is_optional_for_every_host_but_bedrock(self):
        for target in ("openai:gpt-6-luna", "anthropic:claude-haiku-5-5", "google:gemini-4-carbon"):
            build_structured_provider(resolve_model(target))
        with pytest.raises(ValueError, match="AWS Region"):
            build_structured_provider(resolve_model("bedrock:gpt-6-luna"))

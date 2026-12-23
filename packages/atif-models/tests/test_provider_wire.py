# SPDX-License-Identifier: Apache-2.0

"""What each host receives, and how each host's own answers map: the adapter on the wire.

Each test builds the adapter over the host's real pydantic-ai model class and
real SDK client, with an HTTP mock transport where the network would be. The
request is read as the bytes the host would get; the reply is written in the
host's own JSON, error statuses included. Nothing is sent anywhere, and the
credentials are made-up values that only have to sign.

This is the gate on pydantic-ai's behavior per host: a release that stops
sending the effort for a model, moves a schema out of strict mode, or turns a
host's refusal into something else fails here.
"""

from __future__ import annotations

import enum
import functools
import json
import math
import sys
import warnings
from dataclasses import replace
from pathlib import Path
from typing import Any

import anyio
import httpx2
import pytest
from pydantic import BaseModel, Field

from atif_models.domain import ports
from atif_models.domain.ports import (
    ProviderMisconfigured,
    ProviderUnavailable,
    RefusalError,
)
from atif_models.domain.registry import (
    HOST_MODEL_IDS,
    MODELS,
    ModelSpec,
    ReasoningEffort,
    resolve_model,
    with_full_output,
)
from atif_models.infrastructure.pydantic_ai_provider import (
    PydanticAiStructuredProvider,
    build_model,
)
from atif_models.infrastructure.readiness import check_host

pytestmark = pytest.mark.usefixtures("host_credentials")

REGION = "us-east-1"

#: One model per route the adapter has, as ``host:name``.
ROUTES = (
    "bedrock:gpt-6-luna",
    "bedrock:claude-haiku-5-5",
    "openai:gpt-6-luna",
    "anthropic:claude-haiku-5-5",
    "google:gemini-4-hydrogen",
)

OK_JSON = '{"verdict":"bug","reason":"crash on empty table","inner":{"n":2,"note":null},"tags":[]}'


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


#: One scripted reply: ``(status, json body)``, or with the response headers as a third item.
Reply = tuple[int, dict[str, Any]] | tuple[int, dict[str, Any], dict[str, str]]


class Wire:
    """A mock HTTP transport that records each request and answers from a list.

    Each entry is ``(status, json body)``, optionally with response headers
    as a third item; the last entry repeats. ``sent`` holds one
    ``(url, body)`` pair per request.
    """

    def __init__(self, *replies: Reply) -> None:
        self._replies = list(replies)
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.headers: list[dict[str, str]] = []

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        self.sent.append((str(request.url), json.loads(request.content)))
        self.headers.append({name.lower(): value for name, value in request.headers.items()})
        status, body, *rest = self._replies[min(len(self.sent), len(self._replies)) - 1]
        return httpx2.Response(status, json=body, headers=rest[0] if rest else None)

    def client(self) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.MockTransport(self._handle), timeout=600)

    @property
    def url(self) -> str:
        return self.sent[-1][0]

    @property
    def body(self) -> dict[str, Any]:
        return self.sent[-1][1]


def wire_provider(
    target: str | ModelSpec, wire: Wire, *, concurrency: int = 2
) -> PydanticAiStructuredProvider:
    """The adapter over the host's real model class and SDK client, on a mock transport."""
    spec = resolve_model(target) if isinstance(target, str) else target
    return PydanticAiStructuredProvider(
        spec,
        region=REGION,
        concurrency=concurrency,
        model_factory=lambda: build_model(spec, region=REGION, http_client=wire.client()),
    )


def run(provider: PydanticAiStructuredProvider, schema: type[BaseModel] = Triage) -> Any:
    """One ``classify_structured`` call in a fresh event loop."""
    return anyio.run(
        lambda: provider.classify_structured(
            system="sys prompt", prompt="user prompt", schema=schema
        )
    )


# --- Each host's own response JSON ------------------------------------------------


def openai_reply(
    text: str = OK_JSON,
    *,
    status: str = "completed",
    incomplete_reason: str | None = None,
    refusal: str | None = None,
    tokens_in: int = 1000,
    cached: int = 800,
) -> dict[str, Any]:
    """A Responses API body: 1,000 input tokens (800 cached), 300 output (250 reasoning)."""
    content: dict[str, Any] = (
        {"type": "refusal", "refusal": refusal}
        if refusal is not None
        else {"type": "output_text", "text": text, "annotations": []}
    )
    return {
        "id": "resp_1",
        "object": "response",
        "created_at": 1,
        "model": "gpt-6-luna",
        "status": status,
        "incomplete_details": {"reason": incomplete_reason} if incomplete_reason else None,
        "output": [
            {
                "type": "message",
                "id": "msg_1",
                "role": "assistant",
                "status": status,
                "content": [content],
            }
        ],
        "usage": {
            "input_tokens": tokens_in,
            "input_tokens_details": {"cached_tokens": cached},
            "output_tokens": 300,
            "output_tokens_details": {"reasoning_tokens": 250},
            "total_tokens": tokens_in + 300,
        },
    }


def anthropic_reply(
    text: str | None = OK_JSON,
    *,
    stop_reason: str = "end_turn",
    tokens_in: int = 200,
    cache_read: int = 800,
    cache_write: int = 50,
) -> dict[str, Any]:
    """A Messages API body that opens with a thinking block.

    Raw input 200 with 800 cache-read and 50 cache-write tokens apart, which
    is 1,050 billed input tokens; 300 output, 250 of them thinking.
    """
    content: list[dict[str, Any]] = [{"type": "thinking", "thinking": "hmm", "signature": "sig"}]
    if text is not None:
        content.append({"type": "text", "text": text})
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-haiku-5-5",
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {
            "input_tokens": tokens_in,
            "cache_read_input_tokens": cache_read,
            "cache_creation_input_tokens": cache_write,
            "output_tokens": 300,
            "output_tokens_details": {"thinking_tokens": 250},
        },
    }


def google_reply(text: str | None = OK_JSON, *, finish_reason: str = "STOP") -> dict[str, Any]:
    """A generateContent body: 1,000 prompt tokens (800 cached), 50 candidate + 250 thought."""
    parts = [{"text": text}] if text is not None else []
    return {
        "candidates": [
            {
                "content": {"role": "model", "parts": parts},
                "finishReason": finish_reason,
                "index": 0,
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 1000,
            "cachedContentTokenCount": 800,
            "candidatesTokenCount": 50,
            "thoughtsTokenCount": 250,
            "totalTokenCount": 1300,
        },
        "modelVersion": "gemini-4-hydrogen",
        "responseId": "r1",
    }


def ok_reply(target: str) -> dict[str, Any]:
    """A successful body in the JSON of ``target``'s vendor."""
    family = resolve_model(target).family
    builders = {"openai": openai_reply, "anthropic": anthropic_reply, "google": google_reply}
    return builders[family]()


#: Every (host, model) pair the registry serves, as ``host:name``.
EVERY_MODEL = [f"{host}:{name}" for host, ids in HOST_MODEL_IDS.items() for name in ids]
GPT_MODELS = [target for target in EVERY_MODEL if MODELS[target.split(":")[1]].family == "openai"]
CLAUDE_MODELS = [
    target for target in EVERY_MODEL if MODELS[target.split(":")[1]].family == "anthropic"
]
BEDROCK_CLAUDE_MODELS = [target for target in CLAUDE_MODELS if target.startswith("bedrock:")]

#: A host's JSON for a failed request, by family.
ERROR_BODY: dict[str, dict[str, Any]] = {
    "openai": {"error": {"message": "failed", "type": "server_error", "code": None}},
    "anthropic": {"type": "error", "error": {"type": "api_error", "message": "failed"}},
    "google": {"error": {"code": 503, "message": "failed", "status": "UNAVAILABLE"}},
}


def _sent(target: str, *, effort: ReasoningEffort = "high", full: bool = False) -> Wire:
    """Make one successful call on ``target`` and return what went over the wire."""
    spec = replace(resolve_model(target), reasoning_effort=effort)
    wire = Wire((200, ok_reply(target)))
    verdict = run(wire_provider(with_full_output(spec) if full else spec, wire))
    assert verdict.verdict is Verdict.BUG
    assert len(wire.sent) == 1
    return wire


def _family(target: str) -> str:
    return resolve_model(target).family


def _wire_effort(body: dict[str, Any]) -> str:
    """The effort one request body carries, in atif-sql's lowercase spelling."""
    if "reasoning" in body:
        return str(body["reasoning"]["effort"])
    if "output_config" in body:
        return str(body["output_config"]["effort"])
    return str(body["generationConfig"]["thinkingConfig"]["thinking_level"]).lower()


def _objects(node: Any) -> list[dict[str, Any]]:
    """Every object schema inside ``node``."""
    found: list[dict[str, Any]] = []
    if isinstance(node, dict):
        if node.get("type") == "object" or "properties" in node:
            found.append(node)
        for value in node.values():
            found.extend(_objects(value))
    elif isinstance(node, list):
        for value in node:
            found.extend(_objects(value))
    return found


def _keys(node: Any) -> set[str]:
    """Every schema keyword used anywhere inside ``node`` (property names excluded)."""
    found: set[str] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            found.add(key)
            if key in ("properties", "$defs"):
                for sub in value.values():
                    found |= _keys(sub)
            else:
                found |= _keys(value)
    elif isinstance(node, list):
        for value in node:
            found |= _keys(value)
    return found


class TestRoute:
    """Which endpoint each host's call goes to, with which model class, client and id."""

    @pytest.mark.parametrize(
        ("target", "model_class", "client_class"),
        [
            ("bedrock:gpt-6-luna", "OpenAIResponsesModel", "AsyncOpenAI"),
            ("bedrock:claude-haiku-5-5", "AnthropicModel", "BedrockRuntimeMessagesClient"),
            ("openai:gpt-6-luna", "OpenAIResponsesModel", "AsyncOpenAI"),
            ("anthropic:claude-haiku-5-5", "AnthropicModel", "AsyncAnthropic"),
            ("google:gemini-4-hydrogen", "GoogleModel", "Client"),
        ],
    )
    def test_each_route_builds_its_model_class_over_its_client(
        self, target: str, model_class: str, client_class: str
    ):
        spec = resolve_model(target)
        model: Any = build_model(spec, region="us-east-1")
        assert type(model).__name__ == model_class
        assert type(model.client).__name__ == client_class
        assert model.model_name == spec.model_id

    @pytest.mark.parametrize(
        "target",
        [
            "bedrock:gpt-6-luna",
            "bedrock:claude-haiku-5-5",
            "openai:gpt-6-luna",
            "anthropic:claude-haiku-5-5",
        ],
    )
    def test_each_sdk_client_waits_ten_minutes_connects_in_ten_seconds_and_never_retries(
        self, target: str
    ):
        """High reasoning effort can hold a connection for minutes; retries are the adapter's."""
        model: Any = build_model(resolve_model(target), region="us-east-1")
        assert model.client.timeout.read == 600
        assert model.client.timeout.connect == 10
        assert model.client.max_retries == 0

    def test_gpt_on_bedrock_calls_the_responses_api_on_bedrock_runtime(self):
        wire = _sent("bedrock:gpt-6-luna")
        assert wire.url == "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1/responses"
        assert wire.body["model"] == "global.openai.gpt-6-luna"
        assert wire.headers[-1]["authorization"].startswith("AWS4-HMAC-SHA256 ")

    @pytest.mark.parametrize("target", BEDROCK_CLAUDE_MODELS)
    def test_claude_on_bedrock_calls_the_messages_api_on_bedrock_runtime(self, target: str):
        """The native route: the model id in the body, the version in a header, SigV4 for bedrock."""
        wire = _sent(target)
        assert wire.url == "https://bedrock-runtime.us-east-1.amazonaws.com/anthropic/v1/messages"
        assert wire.body["model"] == resolve_model(target).model_id
        assert wire.body["model"].startswith("global.anthropic.")
        assert "anthropic_version" not in wire.body
        headers = wire.headers[-1]
        assert headers["anthropic-version"] == "2023-06-01"
        assert headers["authorization"].startswith("AWS4-HMAC-SHA256 ")
        assert "/us-east-1/bedrock/aws4_request" in headers["authorization"]
        # The route answers 400 to an API key header beside a signature.
        assert "x-api-key" not in headers

    def test_the_signature_covers_the_version_header_and_not_the_connection_header(self):
        # What the route is sent, whoever leaves `connection` out: the adapter drops it before
        # signing, and the locked botocore would not sign it either.
        headers = _sent("bedrock:claude-haiku-5-5").headers[-1]
        signed = headers["authorization"].partition("SignedHeaders=")[2].partition(",")[0]
        assert {"host", "anthropic-version", "x-amz-date"} <= set(signed.split(";"))
        assert "connection" not in signed.split(";")

    def test_the_signer_signs_with_one_frozen_set_of_credentials(self):
        """A refresh between two reads would sign with parts of two credentials."""
        from botocore.credentials import Credentials

        from atif_models.infrastructure.pydantic_ai_provider import _sigv4_headers

        frozen_sets: list[Any] = []

        class Refreshable:
            def get_frozen_credentials(self) -> Any:
                frozen = Credentials("test-key-id", "test-not-a-secret", "test-token")
                frozen_sets.append(frozen.get_frozen_credentials())
                return frozen_sets[-1]

            def __getattr__(self, name: str) -> Any:
                msg = f"{name} was read off the refreshable credentials"
                raise AssertionError(msg)

        class Session:
            def get_credentials(self) -> Any:
                return Refreshable()

            def get_config_variable(self, name: str) -> str:
                assert name == "region"
                return "us-east-1"

        request = httpx2.Request(
            "POST",
            "https://bedrock-runtime.us-east-1.amazonaws.com/anthropic/v1/messages",
            content=b"{}",
        )
        headers = _sigv4_headers(Session(), None, request)
        assert len(frozen_sets) == 1
        assert headers["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=test-key-id/")
        assert headers["X-Amz-Security-Token"] == "test-token"

    def test_a_copy_of_the_bedrock_claude_client_signs_as_the_client_does(self):
        """The SDK copies a client to change an option; the copy must not go out unsigned."""
        target = "bedrock:claude-haiku-5-5"
        wire = Wire((200, ok_reply(target)))
        model: Any = build_model(resolve_model(target), region=REGION, http_client=wire.client())
        copy = model.client.with_options(timeout=5)

        async def send() -> None:
            await copy.messages.create(
                model="global.anthropic.claude-haiku-5-5",
                max_tokens=16,
                messages=[{"role": "user", "content": "hello"}],
            )

        anyio.run(send)
        headers = wire.headers[-1]
        assert "/us-east-1/bedrock/aws4_request" in headers["authorization"]
        assert headers["anthropic-version"] == "2023-06-01"
        assert wire.url.endswith("/anthropic/v1/messages")

    def test_the_bedrock_claude_route_retries_the_server_error_the_route_sends(self):
        """As the /anthropic route answered a plain request on 2026-12-22 that passed when resent."""
        target = "bedrock:claude-sonnet-5-6"
        failed: Reply = (
            500,
            {
                "type": "error",
                "error": {
                    "type": "api_error",
                    "message": "The server had an error while processing your request. "
                    "Sorry about that!",
                },
            },
        )
        wire = Wire(failed, (200, ok_reply(target)))
        assert run(wire_provider(target, wire)).verdict is Verdict.BUG
        assert len(wire.sent) == 2

    @pytest.mark.parametrize("target", ["bedrock:gpt-6-luna", "bedrock:claude-haiku-5-5"])
    def test_neither_bedrock_route_uses_invoke_model_converse_or_bedrock_mantle(self, target: str):
        wire = _sent(target)
        assert "bedrock-mantle" not in wire.url
        assert "/converse" not in wire.url
        assert "/invoke" not in wire.url
        assert "/model/" not in wire.url
        assert "bedrock-mantle" not in wire.headers[-1]["authorization"]

    @pytest.mark.parametrize("target", ["bedrock:gpt-6-luna", "bedrock:claude-haiku-5-5"])
    def test_the_region_argument_picks_the_bedrock_endpoint(self, target: str):
        spec = resolve_model(target)
        wire = Wire((200, ok_reply(target)))
        model: Any = build_model(spec, region="eu-west-1", http_client=wire.client())
        assert "bedrock-runtime.eu-west-1.amazonaws.com" in str(model.client.base_url)

    @pytest.mark.parametrize("target", ["bedrock:gpt-6-luna", "bedrock:claude-haiku-5-5"])
    def test_a_bedrock_api_key_alone_authenticates_a_bedrock_call(
        self, target: str, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.delenv("AWS_ACCESS_KEY_ID")
        monkeypatch.delenv("AWS_SECRET_ACCESS_KEY")
        monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "bedrock-api-key-not-a-key")
        wire = _sent(target)
        assert wire.headers[-1]["authorization"] == "Bearer bedrock-api-key-not-a-key"
        assert "bedrock-runtime.us-east-1.amazonaws.com" in wire.url
        assert "x-api-key" not in wire.headers[-1]

    def test_a_bedrock_api_key_goes_to_the_messages_route_with_the_version_header(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.delenv("AWS_ACCESS_KEY_ID")
        monkeypatch.delenv("AWS_SECRET_ACCESS_KEY")
        monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "bedrock-api-key-not-a-key")
        wire = _sent("bedrock:claude-sonnet-5-6")
        assert wire.url == "https://bedrock-runtime.us-east-1.amazonaws.com/anthropic/v1/messages"
        assert wire.headers[-1]["anthropic-version"] == "2023-06-01"
        assert wire.body["model"] == "global.anthropic.claude-sonnet-5-6"
        assert "anthropic_version" not in wire.body

    @pytest.mark.parametrize("variable", ["ANTHROPIC_AWS_API_KEY", "ANTHROPIC_API_KEY"])
    def test_another_anthropic_key_in_the_environment_is_not_sent_to_bedrock(
        self, variable: str, monkeypatch: pytest.MonkeyPatch
    ):
        """The SDK's Bedrock Messages client would read the first; readiness knows neither."""
        monkeypatch.setenv(variable, "sk-ant-another-products-key")
        headers = _sent("bedrock:claude-haiku-5-5").headers[-1]
        assert "sk-ant-another-products-key" not in json.dumps(headers)
        assert headers["authorization"].startswith("AWS4-HMAC-SHA256 ")

    @pytest.mark.parametrize("target", ["bedrock:gpt-6-luna", "bedrock:claude-haiku-5-5"])
    def test_an_empty_bedrock_api_key_variable_is_no_key(
        self, target: str, monkeypatch: pytest.MonkeyPatch
    ):
        """Readiness counts an empty variable as unset, so the clients must sign as well."""
        monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "")
        wire = _sent(target)
        assert wire.headers[-1]["authorization"].startswith("AWS4-HMAC-SHA256 ")

    def test_gpt_on_openai_calls_the_responses_api(self):
        wire = _sent("openai:gpt-6-luna")
        assert wire.url == "https://api.openai.com/v1/responses"
        assert wire.body["model"] == "gpt-6-luna"
        assert wire.headers[-1]["authorization"] == "Bearer sk-test-not-a-key"

    def test_claude_on_anthropic_calls_the_messages_api(self):
        wire = _sent("anthropic:claude-haiku-5-5")
        assert wire.url == "https://api.anthropic.com/v1/messages"
        assert wire.body["model"] == "claude-haiku-5-5"

    def test_gemini_calls_generate_content_on_the_gemini_developer_api(self):
        wire = _sent("google:gemini-4-hydrogen")
        assert wire.url == (
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-4-hydrogen:generateContent"
        )
        assert wire.headers[-1]["x-goog-api-key"] == "g-test-not-a-key"

    def test_gemini_reads_the_legacy_key_variable_too(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.delenv("GOOGLE_API_KEY")
        monkeypatch.setenv("GEMINI_API_KEY", "gemini-legacy-not-a-key")
        wire = _sent("google:gemini-4-hydrogen")
        assert wire.headers[-1]["x-goog-api-key"] == "gemini-legacy-not-a-key"

    @pytest.mark.parametrize("target", EVERY_MODEL)
    def test_every_registry_model_goes_out_under_the_id_its_host_takes(self, target: str):
        spec = resolve_model(target)
        wire = _sent(target)
        assert spec.model_id in (
            wire.body.get("model"),
            *wire.url.split("/"),
            wire.url.split("/")[-1].split(":")[0],
        )


class TestGptBody:
    @pytest.mark.parametrize("target", ["bedrock:gpt-6-luna", "openai:gpt-6-luna"])
    def test_the_body_carries_the_effort_the_cap_and_a_strict_schema_and_nothing_extra(
        self, target: str
    ):
        body = _sent(target).body
        assert body["reasoning"] == {"effort": "high"}
        assert body["max_output_tokens"] == 32_000
        assert body["store"] is False
        assert body["stream"] is False
        assert body["text"]["format"]["type"] == "json_schema"
        assert body["text"]["format"]["strict"] is True
        assert body["text"]["format"]["name"] == "Triage"
        # No encrypted reasoning is asked for, and no sampling parameter is sent.
        assert not {"include", "temperature", "top_p", "tools", "previous_response_id"} & set(body)

    @pytest.mark.parametrize("target", ["bedrock:gpt-6-luna", "openai:gpt-6-luna"])
    def test_the_system_prompt_and_the_user_prompt_both_reach_the_host(self, target: str):
        body = _sent(target).body
        system = [body.get("instructions")] + [
            item["content"] for item in body["input"] if item["role"] in ("system", "developer")
        ]
        assert "sys prompt" in system
        assert [item["content"] for item in body["input"] if item["role"] == "user"] == [
            "user prompt"
        ]

    @pytest.mark.parametrize("target", GPT_MODELS)
    def test_the_effort_reaches_the_wire_for_every_gpt_model_on_both_hosts(self, target: str):
        """pydantic-ai drops the effort, with no warning, for a model its profile does not know.

        A Bedrock inference-profile id is one such name, which is why the
        adapter looks the profile up by the model's own name.
        """
        assert _sent(target, effort="xhigh").body["reasoning"] == {"effort": "xhigh"}

    @pytest.mark.parametrize("effort", ["none", "low", "medium", "high", "xhigh", "max"])
    def test_every_effort_level_is_sent_as_it_is_spelled(self, effort: ReasoningEffort):
        assert _sent("bedrock:gpt-6-luna", effort=effort).body["reasoning"] == {"effort": effort}

    def test_a_full_output_spec_sends_the_models_limit(self):
        assert _sent("bedrock:gpt-6.2-sol", full=True).body["max_output_tokens"] == 128_000

    @pytest.mark.parametrize("target", ["bedrock:gpt-6-luna", "openai:gpt-6.3-astra"])
    def test_the_schema_is_valid_for_openai_strict_mode(self, target: str):
        """Every object is closed and lists every property as required; ``$defs`` are kept."""
        schema = _sent(target).body["text"]["format"]["schema"]
        objects = _objects(schema)
        assert len(objects) == 2
        for node in objects:
            assert node["additionalProperties"] is False
            assert set(node["required"]) == set(node["properties"])
        assert set(schema["$defs"]) == {"Inner", "Verdict"}
        assert schema["properties"]["verdict"] == {"$ref": "#/$defs/Verdict"}


class TestClaudeBody:
    @pytest.mark.parametrize("target", CLAUDE_MODELS)
    def test_the_body_carries_the_effort_alone_the_cap_and_the_schema(self, target: str):
        body = _sent(target).body
        assert body["output_config"]["effort"] == "high"
        assert body["output_config"]["format"]["type"] == "json_schema"
        assert body["max_tokens"] == 32_000
        assert body["system"] == [{"type": "text", "text": "sys prompt"}]
        assert body["messages"] == [
            {"role": "user", "content": [{"type": "text", "text": "user prompt"}]}
        ]
        # No thinking block (which would ask for summaries; the 5.6 models
        # also reject one that turns thinking off or gives it a budget), no
        # sampling parameter and no assistant prefill, which the Claude 5.5
        # and 5.6 models reject, and no tool, so no forced ``tool_choice``,
        # which they reject too.
        assert not {"thinking", "temperature", "top_p", "top_k", "tools", "tool_choice"} & set(body)

    @pytest.mark.parametrize("target", CLAUDE_MODELS)
    def test_the_effort_reaches_the_wire_for_every_claude_model_on_both_hosts(self, target: str):
        assert _sent(target, effort="max").body["output_config"]["effort"] == "max"

    @pytest.mark.parametrize("name", ["claude-sonnet-5-5", "claude-sonnet-5-6"])
    def test_a_call_at_the_full_output_cap_is_not_streamed_on_bedrock(self, name: str):
        """The cap alone must not turn the one request into a stream."""
        wire = _sent(f"bedrock:{name}", full=True)
        assert wire.body["max_tokens"] == 128_000
        assert wire.body["stream"] is False
        assert wire.url.endswith("/anthropic/v1/messages")

    @pytest.mark.parametrize("name", ["claude-opus-5-5", "claude-opus-5-6"])
    def test_a_call_at_the_full_output_cap_is_not_streamed_on_anthropics_api(self, name: str):
        wire = _sent(f"anthropic:{name}", full=True)
        assert wire.body["max_tokens"] == 128_000
        assert wire.body["stream"] is False

    def test_every_claude_model_on_bedrock_sends_the_same_native_output_format(self):
        """Native structured output is on for each of them, with no profile of this module's."""
        formats = [
            _sent(target).body["output_config"]["format"] for target in BEDROCK_CLAUDE_MODELS
        ]
        assert all(sent["type"] == "json_schema" for sent in formats)
        assert all(sent == formats[0] for sent in formats)

    @pytest.mark.parametrize("target", CLAUDE_MODELS)
    def test_the_schema_is_closed_and_its_constraints_leave_the_wire(self, target: str):
        """Claude rejects numeric and length bounds in a schema; pydantic still enforces them."""
        schema = _sent(target).body["output_config"]["format"]["schema"]
        for node in _objects(schema):
            assert node["additionalProperties"] is False
        assert not {"minimum", "maximum", "minLength", "maxLength"} & _keys(schema)
        assert "maxLength: 200" in schema["properties"]["reason"]["description"]


class TestGeminiBody:
    def test_the_body_carries_the_level_the_cap_and_a_json_schema(self):
        body = _sent("google:gemini-4-hydrogen").body
        config = body["generationConfig"]
        assert config["maxOutputTokens"] == 32_000
        assert config["responseMimeType"] == "application/json"
        assert config["thinkingConfig"] == {"include_thoughts": False, "thinking_level": "HIGH"}
        assert set(config["responseJsonSchema"]["$defs"]) == {"Inner", "Verdict"}
        assert body["systemInstruction"]["parts"] == [{"text": "sys prompt"}]
        assert body["contents"] == [{"parts": [{"text": "user prompt"}], "role": "user"}]
        assert not {"temperature", "topP", "topK"} & set(config)

    @pytest.mark.parametrize(
        ("target", "effort", "level"),
        [
            ("google:gemini-3.5-flash-lite", "none", "MINIMAL"),
            ("google:gemini-3.5-flash-lite", "max", "HIGH"),
            ("google:gemini-4-hydrogen", "none", "LOW"),
            ("google:gemini-4-hydrogen", "medium", "MEDIUM"),
            ("google:gemini-4-hydrogen", "xhigh", "XHIGH"),
            ("google:gemini-4-hydrogen", "max", "XHIGH"),
            ("google:gemini-4-carbon", "none", "LOW"),
            ("google:gemini-4-carbon", "xhigh", "HIGH"),
            ("google:gemini-4-neon", "max", "XHIGH"),
        ],
    )
    def test_an_effort_becomes_the_nearest_thinking_level_the_model_has(
        self, target: str, effort: ReasoningEffort, level: str
    ):
        with warnings.catch_warnings():
            # google-genai 2.34 predates the XHIGH level and warns as it passes it through.
            warnings.simplefilter("ignore", UserWarning)
            thinking = _sent(target, effort=effort).body["generationConfig"]["thinkingConfig"]
        assert thinking["thinking_level"] == level
        assert not thinking.get("include_thoughts"), "no thought summaries are asked for"

    def test_a_full_output_spec_sends_geminis_limit(self):
        config = _sent("google:gemini-4-carbon", full=True).body["generationConfig"]
        assert config["maxOutputTokens"] == 65_536


class TestHostAnswers:
    """Each host's own JSON for a refusal, a length stop and its usage."""

    def test_openai_usage_counts_cached_input_and_reasoning_output(self):
        provider = wire_provider("openai:gpt-6-luna", Wire((200, openai_reply())))
        run(provider)
        assert provider.usage.summary() == {
            "calls": 1,
            "input_tokens": 1000,
            "output_tokens": 300,
            "reasoning_tokens": 250,
            "cached_tokens": 800,
            "long_input_tokens": 0,
            "long_output_tokens": 0,
        }

    @pytest.mark.parametrize("target", ["bedrock:claude-haiku-5-5", "anthropic:claude-haiku-5-5"])
    def test_anthropic_input_tokens_include_cache_reads_and_writes(self, target: str):
        """Anthropic reports the three apart; the request billed their sum."""
        provider = wire_provider(target, Wire((200, anthropic_reply())))
        run(provider)
        summary = provider.usage.summary()
        assert summary["input_tokens"] == 200 + 800 + 50
        assert (summary["cached_tokens"], summary["output_tokens"]) == (800, 300)
        assert summary["reasoning_tokens"] == 250

    def test_gemini_output_tokens_include_the_thought_tokens(self):
        """Gemini reports candidates and thoughts apart; both bill as output."""
        provider = wire_provider("google:gemini-4-hydrogen", Wire((200, google_reply())))
        run(provider)
        summary = provider.usage.summary()
        assert (summary["input_tokens"], summary["cached_tokens"]) == (1000, 800)
        assert (summary["output_tokens"], summary["reasoning_tokens"]) == (300, 250)

    def test_an_answer_that_reports_no_usage_is_counted_by_its_size(self, captured_logs: list[str]):
        """Zero would hide the call from the cost ceiling; the sizes are what is known."""
        body = google_reply()
        del body["usageMetadata"]
        provider = wire_provider("google:gemini-4-hydrogen", Wire((200, body)))
        run(provider)
        summary = provider.usage.summary()
        assert summary["calls"] == 1
        # Three UTF-8 bytes to a token at most, and this text is one byte per character.
        assert summary["input_tokens"] == math.ceil(len("sys prompt" + "user prompt") / 3.0)
        assert summary["output_tokens"] == math.ceil(len(OK_JSON) / 3.0)
        assert len([line for line in captured_logs if "counting an estimate" in line]) == 1

    @pytest.mark.parametrize(
        ("target", "reply"),
        [
            ("openai:gpt-6-luna", {k: v for k, v in openai_reply().items() if k != "usage"}),
            ("bedrock:gpt-6-luna", {k: v for k, v in openai_reply().items() if k != "usage"}),
            (
                "google:gemini-4-hydrogen",
                {k: v for k, v in google_reply().items() if k != "usageMetadata"},
            ),
            (
                "anthropic:claude-haiku-5-5",
                anthropic_reply() | {"usage": {"input_tokens": 0, "output_tokens": 0}},
            ),
        ],
        ids=["openai", "bedrock-gpt", "google", "anthropic"],
    )
    def test_the_estimate_does_not_undercount_text_that_is_a_token_per_character(
        self, target: str, reply: dict[str, Any]
    ):
        """Kanji and kana run about a token each, at three UTF-8 bytes each."""
        prompt = "漢字仮名" * 1000
        provider = wire_provider(target, Wire((200, reply)))
        anyio.run(lambda: provider.classify_structured(system="系統", prompt=prompt, schema=Triage))
        assert provider.usage.summary()["input_tokens"] >= len(prompt) + len("系統")

    def test_the_estimate_is_never_below_the_models_measured_density(self):
        """Claude's 2.2 characters per token is denser than three bytes per token."""
        reply = anthropic_reply() | {"usage": {"input_tokens": 0, "output_tokens": 0}}
        provider = wire_provider("anthropic:claude-haiku-5-5", Wire((200, reply)))
        run(provider)
        summary = provider.usage.summary()
        assert summary["input_tokens"] == math.ceil(len("sys prompt" + "user prompt") / 2.2)
        assert summary["output_tokens"] == math.ceil(len(OK_JSON) / 2.2)

    def test_a_response_that_reports_output_and_no_input_has_its_input_estimated(
        self, captured_logs: list[str]
    ):
        reply = openai_reply()
        reply["usage"] = {
            "input_tokens": 0,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens": 300,
            "output_tokens_details": {"reasoning_tokens": 250},
            "total_tokens": 300,
        }
        provider = wire_provider("openai:gpt-6-luna", Wire((200, reply)))
        run(provider)
        summary = provider.usage.summary()
        assert summary["input_tokens"] == math.ceil(len("sys prompt" + "user prompt") / 3.0)
        assert (summary["output_tokens"], summary["reasoning_tokens"]) == (300, 250)
        assert len([line for line in captured_logs if "counting an estimate" in line]) == 1

    def test_a_response_that_reports_input_and_no_output_has_its_output_estimated(self):
        reply = openai_reply()
        reply["usage"] = {
            "input_tokens": 1000,
            "input_tokens_details": {"cached_tokens": 800},
            "output_tokens": 0,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 1000,
        }
        provider = wire_provider("openai:gpt-6-luna", Wire((200, reply)))
        run(provider)
        summary = provider.usage.summary()
        assert (summary["input_tokens"], summary["cached_tokens"]) == (1000, 800)
        assert summary["output_tokens"] == math.ceil(len(OK_JSON) / 3.0)

    def test_a_response_that_reports_both_sides_is_counted_as_reported(
        self, captured_logs: list[str]
    ):
        provider = wire_provider("openai:gpt-6-luna", Wire((200, openai_reply())))
        run(provider)
        assert provider.usage.summary()["input_tokens"] == 1000
        assert not [line for line in captured_logs if "counting an estimate" in line]

    def test_a_long_bedrock_haiku_call_is_marked_long_from_the_hosts_own_usage(self):
        heavy = anthropic_reply(tokens_in=60_000, cache_read=40_000, cache_write=1)
        provider = wire_provider("bedrock:claude-haiku-5-5", Wire((200, heavy)))
        run(provider)
        assert provider.usage.summary()["long_input_tokens"] == 100_001

    def test_claudes_answer_is_read_past_its_thinking_block(self):
        assert _sent("anthropic:claude-haiku-5-5").sent  # anthropic_reply opens with thinking

    @pytest.mark.parametrize(
        ("target", "body"),
        [
            ("openai:gpt-6-luna", openai_reply(refusal="I can't help with that.")),
            ("bedrock:gpt-6-luna", openai_reply(refusal="I can't help with that.")),
            (
                "openai:gpt-6-luna",
                openai_reply("", status="incomplete", incomplete_reason="content_filter"),
            ),
            ("anthropic:claude-haiku-5-5", anthropic_reply(None, stop_reason="refusal")),
            ("bedrock:claude-haiku-5-5", anthropic_reply("I won't.", stop_reason="refusal")),
            ("google:gemini-4-hydrogen", google_reply(None, finish_reason="SAFETY")),
            ("google:gemini-4-hydrogen", google_reply(None, finish_reason="PROHIBITED_CONTENT")),
            (
                "google:gemini-4-hydrogen",
                {
                    "promptFeedback": {"blockReason": "SAFETY"},
                    "usageMetadata": {"promptTokenCount": 9, "totalTokenCount": 9},
                },
            ),
        ],
        ids=[
            "openai-refusal-item",
            "bedrock-gpt-refusal-item",
            "openai-content-filter",
            "anthropic-refusal",
            "bedrock-claude-refusal-with-text",
            "gemini-safety",
            "gemini-prohibited",
            "gemini-blocked-prompt",
        ],
    )
    def test_each_hosts_refusal_is_a_terminal_refusal_error(
        self, target: str, body: dict[str, Any]
    ):
        wire = Wire((200, body))
        provider = wire_provider(target, wire)
        with pytest.raises(RefusalError, match="model declined the input"):
            run(provider)
        assert len(wire.sent) == 1, "never retried"
        assert provider.usage.summary()["calls"] == 1, "counted before the refusal is raised"

    @pytest.mark.parametrize(
        ("target", "truncated"),
        [
            (
                "openai:gpt-6-luna",
                openai_reply('{"verd', status="incomplete", incomplete_reason="max_output_tokens"),
            ),
            (
                "bedrock:gpt-6-luna",
                openai_reply('{"verd', status="incomplete", incomplete_reason="max_output_tokens"),
            ),
            ("anthropic:claude-haiku-5-5", anthropic_reply('{"verd', stop_reason="max_tokens")),
            ("bedrock:claude-haiku-5-5", anthropic_reply(None, stop_reason="max_tokens")),
            ("google:gemini-4-hydrogen", google_reply('{"verd', finish_reason="MAX_TOKENS")),
        ],
        ids=["openai", "bedrock-gpt", "anthropic", "bedrock-claude", "gemini"],
    )
    def test_each_hosts_length_stop_is_retried_once_one_effort_step_lower(
        self, target: str, truncated: dict[str, Any]
    ):
        wire = Wire((200, truncated), (200, ok_reply(target)))
        provider = wire_provider(target, wire)
        assert run(provider).verdict is Verdict.BUG
        assert [_wire_effort(body) for _, body in wire.sent] == ["high", "medium"]
        assert provider.usage.summary()["calls"] == 2, "the truncated call billed tokens too"

    @pytest.mark.parametrize("target", ROUTES)
    def test_a_host_answer_that_fails_the_schema_is_provider_unavailable(self, target: str):
        family = _family(target)
        builders = {"openai": openai_reply, "anthropic": anthropic_reply, "google": google_reply}
        wire = Wire((200, builders[family]('{"verdict":"bug"}')))
        with pytest.raises(ProviderUnavailable, match="failed pydantic validation"):
            run(wire_provider(target, wire))


class TestHostErrors:
    """HTTP failures through each host's SDK: who retries, and what ends the run."""

    @pytest.mark.parametrize("target", ROUTES)
    def test_an_unavailable_host_is_tried_ten_times_and_no_sdk_adds_attempts(self, target: str):
        """Ten requests on the wire: the adapter's policy, with every SDK's own retries off."""
        wire = Wire((503, ERROR_BODY[_family(target)]))
        with pytest.raises(ProviderUnavailable):
            run(wire_provider(target, wire))
        assert len(wire.sent) == 10

    @pytest.mark.parametrize("target", ROUTES)
    def test_a_throttled_host_that_recovers_is_answered_on_the_third_request(self, target: str):
        family = _family(target)
        throttled = {
            "openai": {
                "error": {
                    "message": "slow down",
                    "type": "rate_limit_exceeded",
                    "code": "rate_limit_exceeded",
                }
            },
            "anthropic": {
                "type": "error",
                "error": {"type": "rate_limit_error", "message": "slow down"},
            },
            "google": {
                "error": {"code": 429, "message": "slow down", "status": "RESOURCE_EXHAUSTED"}
            },
        }[family]
        wire = Wire((429, throttled), (429, throttled), (200, ok_reply(target)))
        assert run(wire_provider(target, wire)).verdict is Verdict.BUG
        assert len(wire.sent) == 3

    @pytest.mark.parametrize(
        ("target", "status", "body"),
        [
            (
                "openai:gpt-6-luna",
                401,
                {
                    "error": {
                        "message": "Incorrect API key provided.",
                        "type": "invalid_request_error",
                        "code": "invalid_api_key",
                    }
                },
            ),
            (
                "anthropic:claude-haiku-5-5",
                401,
                {
                    "type": "error",
                    "error": {"type": "authentication_error", "message": "invalid x-api-key"},
                },
            ),
            (
                "google:gemini-4-hydrogen",
                400,
                {
                    "error": {
                        "code": 400,
                        "message": "API key not valid. Please pass a valid API key.",
                        "status": "INVALID_ARGUMENT",
                        "details": [
                            {
                                "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                                "reason": "API_KEY_INVALID",
                                "domain": "googleapis.com",
                            }
                        ],
                    }
                },
            ),
            (
                "bedrock:gpt-6-luna",
                403,
                {"message": "The security token included in the request is invalid."},
            ),
            (
                "bedrock:claude-haiku-5-5",
                403,
                {"message": "You don't have access to the model with the specified model ID."},
            ),
            # The next two as the /anthropic route answered on 2026-12-22: a
            # bearer token that is no Bedrock API key, and a signature scoped
            # to another service.
            (
                "bedrock:claude-haiku-5-5",
                403,
                {
                    "type": "error",
                    "error": {
                        "type": "permission_error",
                        "message": "Invalid API Key format: Must start with pre-defined prefix",
                    },
                },
            ),
            (
                "bedrock:claude-haiku-5-5",
                401,
                {
                    "type": "error",
                    "error": {
                        "type": "authentication_error",
                        "message": "Credential should be scoped to correct service: 'bedrock'. ",
                    },
                },
            ),
        ],
        ids=[
            "openai",
            "anthropic",
            "google",
            "bedrock-gpt",
            "bedrock-claude",
            "bedrock-claude-key",
            "bedrock-claude-scope",
        ],
    )
    def test_a_rejected_credential_ends_the_run_after_one_request(
        self, target: str, status: int, body: dict[str, Any]
    ):
        wire = Wire((status, body))
        with pytest.raises(ProviderMisconfigured) as caught:
            run(wire_provider(target, wire))
        assert len(wire.sent) == 1
        assert caught.value.host == resolve_model(target).host
        assert "may call" in caught.value.hint

    @pytest.mark.parametrize(
        ("target", "body"),
        [
            ("bedrock:gpt-6.3-astra", {"message": "The provided model identifier is invalid."}),
            # As the /anthropic route answered an id it does not know on 2026-12-22.
            (
                "bedrock:claude-opus-5-5",
                {
                    "type": "error",
                    "error": {
                        "type": "invalid_request_error",
                        "message": "The provided model identifier is invalid.",
                    },
                },
            ),
        ],
        ids=["bedrock-gpt", "bedrock-claude"],
    )
    def test_a_model_id_bedrock_does_not_know_ends_the_run(self, target: str, body: dict[str, Any]):
        wire = Wire((400, body))
        with pytest.raises(ProviderMisconfigured, match="model identifier is invalid") as caught:
            run(wire_provider(target, wire))
        assert len(wire.sent) == 1
        assert resolve_model(target).model_id in caught.value.hint

    @pytest.mark.parametrize(
        ("target", "body"),
        [
            (
                "openai:gpt-6-luna",
                {
                    "error": {
                        "message": "The model `gpt-6-luna` does not exist",
                        "type": "invalid_request_error",
                        "code": "model_not_found",
                    }
                },
            ),
            (
                "anthropic:claude-haiku-5-5",
                {
                    "type": "error",
                    "error": {"type": "not_found_error", "message": "model: claude-haiku-5-5"},
                },
            ),
            (
                "google:gemini-4-hydrogen",
                {
                    "error": {
                        "code": 404,
                        "message": "models/gemini-4-hydrogen is not found",
                        "status": "NOT_FOUND",
                    }
                },
            ),
        ],
        ids=["openai", "anthropic", "google"],
    )
    def test_a_model_the_vendors_api_does_not_have_ends_the_run(
        self, target: str, body: dict[str, Any]
    ):
        wire = Wire((404, body))
        with pytest.raises(ProviderMisconfigured):
            run(wire_provider(target, wire))
        assert len(wire.sent) == 1

    def test_a_rejection_after_the_host_has_answered_goes_to_the_retry_queue(self):
        wire = Wire(
            (200, ok_reply("bedrock:claude-haiku-5-5")),
            (
                400,
                {"message": "Malformed input request, please reformat your input and try again."},
            ),
        )
        provider = wire_provider("bedrock:claude-haiku-5-5", wire)
        run(provider)
        with pytest.raises(ProviderUnavailable) as caught:
            run(provider)
        assert not isinstance(caught.value, ProviderMisconfigured)


BEDROCK_ROUTES = ("bedrock:gpt-6-luna", "bedrock:claude-haiku-5-5")

#: The length stop each family's host sends, with the answer cut short.
TRUNCATED: dict[str, dict[str, Any]] = {
    "openai": openai_reply('{"verd', status="incomplete", incomplete_reason="max_output_tokens"),
    "anthropic": anthropic_reply('{"verd', stop_reason="max_tokens"),
    "google": google_reply('{"verd', finish_reason="MAX_TOKENS"),
}

#: The efforts a length stop can step down through, highest first.
LADDER: tuple[ReasoningEffort, ...] = ("max", "xhigh", "high", "medium", "low")

#: An input over the model's context window: (route, status, body). The Bedrock Claude rows are
#: bodies of the shape ``{"message": ...}``; no over-window answer was read off that route itself.
OVERFLOWS: list[tuple[str, int, dict[str, Any]]] = [
    ("bedrock:claude-haiku-5-5", 400, {"message": "Input is too long for requested model."}),
    (
        "bedrock:claude-haiku-5-5",
        400,
        {"message": "prompt is too long: 1203456 tokens > 1000000 maximum"},
    ),
    ("bedrock:gpt-6-luna", 400, {"message": "Input is too long for requested model."}),
    (
        "bedrock:gpt-6-luna",
        400,
        {"message": "prompt is too long: 1203456 tokens > 1000000 maximum"},
    ),
    (
        "bedrock:gpt-6-luna",
        400,
        {
            "error": {
                "message": "Your input exceeds the context window of this model.",
                "type": "invalid_request_error",
                "code": "context_length_exceeded",
            }
        },
    ),
    (
        "openai:gpt-6-luna",
        400,
        {
            "error": {
                "message": "Your input exceeds the context window of this model.",
                "type": "invalid_request_error",
                "code": "context_length_exceeded",
            }
        },
    ),
    (
        "anthropic:claude-haiku-5-5",
        400,
        {
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "message": "prompt is too long: 1200000 tokens > 1000000 maximum",
            },
        },
    ),
    (
        "google:gemini-4-hydrogen",
        400,
        {
            "error": {
                "code": 400,
                "message": "The input token count (1200000) exceeds the maximum number of "
                "tokens allowed (1048576).",
                "status": "INVALID_ARGUMENT",
            }
        },
    ),
]

#: Other requests a host rejects for what they hold: (route, status, body).
CONTENT_REJECTIONS: list[tuple[str, int, dict[str, Any]]] = [
    (
        "bedrock:claude-haiku-5-5",
        400,
        {
            "message": "Malformed input request: #/messages/0/content: string too long, "
            "please reformat your input and try again."
        },
    ),
    # The next two as the /anthropic route answered on 2026-12-22: a parameter
    # the model refuses, and an API key header beside a signature.
    (
        "bedrock:claude-sonnet-5-6",
        400,
        {
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "message": "`temperature` is deprecated for this model.",
            },
        },
    ),
    (
        "bedrock:claude-sonnet-5-6",
        400,
        {
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "message": "Cannot provide both x-api-key and Authorization headers. "
                "Use one authentication method.",
            },
        },
    ),
    (
        "openai:gpt-6-luna",
        400,
        {
            "error": {
                "message": "Invalid prompt: your prompt was flagged as potentially violating "
                "our usage policy.",
                "type": "invalid_request_error",
                "code": "invalid_prompt",
            }
        },
    ),
    (
        "openai:gpt-6-luna",
        400,
        {
            "error": {
                "message": "Invalid 'input[0].content': string too long. Expected a string "
                "with maximum length 10485760.",
                "type": "invalid_request_error",
                "code": "string_above_max_length",
            }
        },
    ),
    (
        "anthropic:claude-haiku-5-5",
        413,
        {
            "type": "error",
            "error": {
                "type": "request_too_large",
                "message": "Request exceeds the maximum allowed number of bytes.",
            },
        },
    ),
    (
        "anthropic:claude-haiku-5-5",
        400,
        {
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "message": "Output blocked by content filtering policy",
            },
        },
    ),
    (
        "google:gemini-4-hydrogen",
        400,
        {
            "error": {
                "code": 400,
                "message": "Request contains an invalid argument.",
                "status": "INVALID_ARGUMENT",
            }
        },
    ),
]


#: Rejections that are about the account or the stage's settings and that pydantic-ai gives
#: no class of their own: (route, status, body).
ACCOUNT_WIDE: list[tuple[str, int, dict[str, Any]]] = [
    (
        "google:gemini-4-hydrogen",
        400,
        {
            "error": {
                "code": 400,
                "message": "User location is not supported for the API use.",
                "status": "FAILED_PRECONDITION",
            }
        },
    ),
    (
        "openai:gpt-6-luna",
        400,
        {
            "error": {
                "message": "Unsupported value: 'reasoning.effort' does not support 'max' with "
                "this model.",
                "type": "invalid_request_error",
                "param": "reasoning.effort",
                "code": "unsupported_value",
            }
        },
    ),
    (
        "anthropic:claude-haiku-5-5",
        400,
        {
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "message": "output_config.effort: 'max' is not supported for this model.",
            },
        },
    ),
    ("bedrock:claude-haiku-5-5", 400, {"message": "Operation not allowed"}),
    ("bedrock:gpt-6-luna", 400, {"message": "Operation not allowed"}),
    (
        "openai:gpt-6.3-astra",
        400,
        {
            "error": {
                "message": "Invalid schema for response_format 'Triage': ...",
                "type": "invalid_request_error",
                "param": "text.format.schema",
                "code": "invalid_json_schema",
            }
        },
    ),
]


def _case_ids(cases: list[tuple[str, int, dict[str, Any]]]) -> list[str]:
    return [f"{target}-{status}-{index}" for index, (target, status, _) in enumerate(cases)]


def _run_twice(provider: PydanticAiStructuredProvider, between: Any) -> Any:
    """Two calls on one provider in one event loop, with ``between`` run after the first."""

    async def main() -> Any:
        await provider.classify_structured(system="sys prompt", prompt="one", schema=Triage)
        between()
        return await provider.classify_structured(system="sys prompt", prompt="two", schema=Triage)

    return anyio.run(main)


class TestRejectedRequest:
    """A request the host rejects for what it holds is that request's failure, never the run's.

    Every case here is the first call of a provider, which has parsed no
    answer yet: one provider is built per stage, so every stage of every run
    starts there.
    """

    @pytest.mark.parametrize(("target", "status", "body"), OVERFLOWS, ids=_case_ids(OVERFLOWS))
    def test_an_input_over_the_context_window_goes_to_the_retry_queue_on_every_route(
        self, target: str, status: int, body: dict[str, Any]
    ):
        wire = Wire((status, body))
        with pytest.raises(ProviderUnavailable, match="context window") as caught:
            run(wire_provider(target, wire))
        assert type(caught.value) is ProviderUnavailable
        assert len(wire.sent) == 1, "never retried in process: the same input is rejected again"

    @pytest.mark.parametrize(
        ("target", "status", "body"), CONTENT_REJECTIONS, ids=_case_ids(CONTENT_REJECTIONS)
    )
    def test_a_request_the_host_rejects_for_its_content_goes_to_the_retry_queue(
        self, target: str, status: int, body: dict[str, Any]
    ):
        wire = Wire((status, body))
        with pytest.raises(ProviderUnavailable) as caught:
            run(wire_provider(target, wire))
        assert type(caught.value) is ports.RequestRejected
        assert caught.value.host == resolve_model(target).host
        assert len(wire.sent) == 1

    @pytest.mark.parametrize(
        ("target", "status", "body"), ACCOUNT_WIDE, ids=[case[0] for case in ACCOUNT_WIDE]
    )
    def test_a_rejection_about_the_account_that_has_no_class_is_a_countable_rejection(
        self, target: str, status: int, body: dict[str, Any]
    ):
        """One alone says nothing; the pipeline counts them and ends the run at three."""
        wire = Wire((status, body))
        with pytest.raises(ProviderUnavailable) as caught:
            run(wire_provider(target, wire))
        assert type(caught.value) is ports.RequestRejected
        assert len(wire.sent) == 1

    @pytest.mark.parametrize("target", ROUTES)
    def test_a_host_that_stays_unavailable_is_not_a_rejection(self, target: str):
        wire = Wire((503, ERROR_BODY[_family(target)]))
        with pytest.raises(ProviderUnavailable) as caught:
            run(wire_provider(target, wire))
        assert type(caught.value) is ProviderUnavailable

    def test_a_validation_error_that_quotes_the_unknown_model_wording_does_not_end_the_run(self):
        """Bedrock quotes the offending value, and a transcript can hold any sentence."""
        body = {
            "message": "Malformed input request: #/messages/0/content: 'the provided model "
            "identifier is invalid' is not valid, please reformat your input and try again."
        }
        wire = Wire((400, body, {"x-amzn-ErrorType": "ValidationException:"}))
        with pytest.raises(ProviderUnavailable) as caught:
            run(wire_provider("bedrock:claude-haiku-5-5", wire))
        assert type(caught.value) is ports.RequestRejected

    def test_one_rejected_request_among_a_first_batch_of_eight_fails_alone(self):
        """A host rejects faster than a model answers, so the rejection arrives first."""
        target = "bedrock:claude-haiku-5-5"
        spec = resolve_model(target)

        async def handle(request: httpx2.Request) -> httpx2.Response:
            if "POISON" in request.content.decode():
                return httpx2.Response(
                    400, json={"message": "Malformed input request, please reformat your input."}
                )
            await anyio.sleep(0.05)
            return httpx2.Response(200, json=ok_reply(target))

        provider = PydanticAiStructuredProvider(
            spec,
            region=REGION,
            concurrency=16,
            model_factory=lambda: build_model(
                spec,
                region=REGION,
                http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle), timeout=600),
            ),
        )
        prompts = ["ok 1", "ok 2", "ok 3", "POISON unit", "ok 5", "ok 6", "ok 7", "ok 8"]

        async def main() -> list[Any]:
            results: list[Any] = [None] * len(prompts)

            async def one(index: int, prompt: str) -> None:
                try:
                    results[index] = await provider.classify_structured(
                        system="s", prompt=prompt, schema=Triage
                    )
                except ProviderUnavailable as exc:
                    results[index] = exc

            async with anyio.create_task_group() as group:
                for index, prompt in enumerate(prompts):
                    group.start_soon(one, index, prompt)
            return results

        results = anyio.run(main)
        assert type(results[3]) is ports.RequestRejected
        assert sum(isinstance(result, Triage) for result in results) == 7

    @pytest.mark.parametrize("target", BEDROCK_ROUTES)
    def test_bedrocks_wording_for_an_unknown_model_ends_the_run_after_an_answer_too(
        self, target: str
    ):
        """Named by its message, so the rule needs no guess about what the host has answered."""
        wire = Wire(
            (200, ok_reply(target)),
            (400, {"message": "The provided model identifier is invalid."}),
        )
        provider = wire_provider(target, wire)
        with pytest.raises(ProviderMisconfigured, match="model identifier is invalid") as caught:
            _run_twice(provider, lambda: None)
        assert resolve_model(target).model_id in caught.value.hint

    @pytest.mark.parametrize("target", ROUTES)
    def test_a_prompt_holding_a_lone_surrogate_is_sent_with_the_surrogate_replaced(
        self, target: str
    ):
        """``json.loads`` yields one from a ``\\ud83d`` escape, as a tool output cut mid-emoji."""
        prompt = json.loads('"tool output cut mid-emoji: \\ud83d and the rest"')
        wire = Wire((200, ok_reply(target)))
        provider = wire_provider(target, wire)
        verdict = anyio.run(
            lambda: provider.classify_structured(system="sys \udc00", prompt=prompt, schema=Triage)
        )
        assert verdict.verdict is Verdict.BUG
        assert len(wire.sent) == 1
        sent = json.dumps(wire.body, ensure_ascii=False)
        assert "tool output cut mid-emoji: \ufffd and the rest" in sent
        assert "sys \ufffd" in sent
        sent.encode("utf-8")  # no surrogate is left to refuse the encoding


class TestBedrockRetryCodes:
    """The Bedrock failures the adapters before this one retried in process still are."""

    @pytest.mark.parametrize("target", BEDROCK_ROUTES)
    def test_a_model_error_is_tried_ten_times(self, target: str):
        """HTTP 424, ``ModelErrorException``: the model failed, and asking again may work."""
        wire = Wire((424, {"message": "The model returned an error (ModelErrorException)."}))
        with pytest.raises(ProviderUnavailable):
            run(wire_provider(target, wire))
        assert len(wire.sent) == 10

    @pytest.mark.parametrize("target", BEDROCK_ROUTES)
    def test_a_model_error_that_clears_is_answered_on_the_third_request(self, target: str):
        failed = (424, {"message": "The model returned an error."})
        wire = Wire(failed, failed, (200, ok_reply(target)))
        assert run(wire_provider(target, wire)).verdict is Verdict.BUG
        assert len(wire.sent) == 3

    @pytest.mark.parametrize("target", BEDROCK_ROUTES)
    @pytest.mark.parametrize(
        ("code", "status"),
        [
            ("ThrottlingException", 429),
            ("ServiceUnavailableException", 503),
            ("ModelTimeoutException", 408),
            ("ModelErrorException", 424),
            ("ProvisionedThroughputExceededException", 400),
            ("TooManyRequestsException", 429),
            ("InternalServerException", 500),
            ("InternalFailure", 500),
        ],
    )
    def test_every_code_the_old_adapters_retried_is_retried(
        self, target: str, code: str, status: int
    ):
        """Bedrock names the code in ``x-amzn-errortype``, whatever status carries it."""
        failed: Reply = (
            status,
            {"message": "try again"},
            {"x-amzn-errortype": f"{code}:http://internal.amazon.com/coral/com.amazon.bedrock/"},
        )
        wire = Wire(failed, (200, ok_reply(target)))
        assert run(wire_provider(target, wire)).verdict is Verdict.BUG
        assert len(wire.sent) == 2

    def test_the_retried_codes_are_the_old_adapters_list(self):
        from atif_models.infrastructure.pydantic_ai_provider import BEDROCK_RETRY_CODES

        assert (
            frozenset(
                {
                    "ThrottlingException",
                    "ServiceUnavailableException",
                    "ModelTimeoutException",
                    "ModelErrorException",
                    "ProvisionedThroughputExceededException",
                    "TooManyRequestsException",
                    "InternalServerException",
                    "InternalFailure",
                }
            )
            == BEDROCK_RETRY_CODES
        )

    @pytest.mark.parametrize(
        "target", ["openai:gpt-6-luna", "anthropic:claude-haiku-5-5", "google:gemini-4-hydrogen"]
    )
    def test_a_424_from_a_vendors_own_api_is_not_bedrocks_and_is_not_retried(self, target: str):
        wire = Wire((424, {"error": {"message": "failed dependency", "code": 424}}))
        with pytest.raises(ProviderUnavailable):
            run(wire_provider(target, wire))
        assert len(wire.sent) == 1

    @pytest.mark.parametrize("target", BEDROCK_ROUTES)
    def test_a_validation_error_is_not_retried(self, target: str):
        failed: Reply = (
            400,
            {"message": "Malformed input request."},
            {"x-amzn-errortype": "ValidationException:http://internal.amazon.com/coral/"},
        )
        wire = Wire(failed)
        with pytest.raises(ProviderUnavailable):
            run(wire_provider(target, wire))
        assert len(wire.sent) == 1


class TestAwsCredentialsStopResolving:
    """AWS credentials that stop resolving mid-run end the run at once, on both Bedrock routes."""

    @pytest.mark.parametrize("target", BEDROCK_ROUTES)
    @pytest.mark.parametrize(
        "kind",
        [
            "CredentialRetrievalError",
            "UnauthorizedSSOTokenError",
            "TokenRetrievalError",
            "NoCredentialsError",
            "none",
        ],
    )
    def test_the_run_ends_with_a_hint_and_no_backoff(
        self, target: str, kind: str, monkeypatch: pytest.MonkeyPatch, captured_logs: list[str]
    ):
        import botocore.exceptions as boto
        import botocore.session

        errors: dict[str, Exception | None] = {
            "CredentialRetrievalError": boto.CredentialRetrievalError(
                provider="custom-process", error_msg="helper exited 1: stderr-of-the-helper"
            ),
            "UnauthorizedSSOTokenError": boto.UnauthorizedSSOTokenError(),
            "TokenRetrievalError": boto.TokenRetrievalError(
                provider="sso", error_msg="Token has expired and refresh failed"
            ),
            "NoCredentialsError": boto.NoCredentialsError(),
            "none": None,
        }
        asked: list[int] = []

        def stopped(*_: object, **__: object) -> None:
            asked.append(1)
            if (error := errors[kind]) is not None:
                raise error

        wire = Wire((200, ok_reply(target)))
        provider = wire_provider(target, wire)
        with pytest.raises(ProviderMisconfigured) as caught:
            _run_twice(
                provider,
                lambda: monkeypatch.setattr(botocore.session.Session, "get_credentials", stopped),
            )
        assert caught.value.host == "bedrock"
        assert "AWS credentials" in str(caught.value)
        assert kind == "none" or kind in str(caught.value), "botocore's class names the failure"
        assert "AWS_PROFILE" in caught.value.hint
        assert "stderr-of-the-helper" not in str(caught.value), "botocore's text can hold output"
        assert len(wire.sent) == 1, "the host answered once; the second request never left"
        assert len(asked) == 1, "asked once: no attempt is repeated"
        assert not [line for line in captured_logs if "model request retry" in line]

    @pytest.mark.parametrize("target", BEDROCK_ROUTES)
    @pytest.mark.parametrize(
        "kind",
        ["EndpointConnectionError", "ConnectTimeoutError", "ReadTimeoutError", "Throttling"],
    )
    def test_a_refresh_that_fails_for_a_moment_is_retried_and_the_call_answered(
        self, target: str, kind: str, monkeypatch: pytest.MonkeyPatch, captured_logs: list[str]
    ):
        """The token service unreachable or throttling is the kind of failure a wait repairs."""
        import botocore.exceptions as boto
        import botocore.session

        sts = "https://sts.us-east-1.amazonaws.com/"
        real = botocore.session.Session.get_credentials
        asked: list[int] = []

        def flaky(self: botocore.session.Session, *args: object, **kwargs: object) -> object:
            asked.append(1)
            if len(asked) <= 2:
                if kind == "Throttling":
                    raise boto.ClientError(
                        {"Error": {"Code": "Throttling", "Message": "Rate exceeded"}}, "AssumeRole"
                    )
                raise getattr(boto, kind)(endpoint_url=sts)
            return real(self, *args, **kwargs)

        wire = Wire((200, ok_reply(target)))
        provider = wire_provider(target, wire)
        verdict = _run_twice(
            provider,
            lambda: monkeypatch.setattr(botocore.session.Session, "get_credentials", flaky),
        )
        assert verdict.verdict is Verdict.BUG
        assert len(wire.sent) == 2, "the second call left once the refresh worked"
        assert len(asked) == 3
        assert len([line for line in captured_logs if "model request retry" in line]) == 2

    @pytest.mark.parametrize("target", BEDROCK_ROUTES)
    def test_an_error_of_no_aws_class_out_of_the_credential_lookup_ends_the_run(
        self, target: str, monkeypatch: pytest.MonkeyPatch
    ):
        """Raised by the lookup itself: one SDK reaches it through boto3, the other wraps it."""
        import botocore.session

        def gone(*_: object, **__: object) -> None:
            raise FileNotFoundError(2, "No such file or directory: '/nonexistent/bin/helper'")

        wire = Wire((200, ok_reply(target)))
        provider = wire_provider(target, wire)
        with pytest.raises(ProviderMisconfigured, match="AWS credentials") as caught:
            _run_twice(
                provider,
                lambda: monkeypatch.setattr(botocore.session.Session, "get_credentials", gone),
            )
        assert "/nonexistent" not in str(caught.value)
        assert len(wire.sent) == 1

    @pytest.mark.parametrize("target", BEDROCK_ROUTES)
    def test_a_lookup_that_fails_for_a_moment_before_the_first_call_is_retried_too(
        self, target: str, monkeypatch: pytest.MonkeyPatch
    ):
        """Each stage builds its client anew, so each stage's first call asks the chain."""
        import botocore.exceptions as boto
        import botocore.session

        real = botocore.session.Session.get_credentials
        asked: list[int] = []

        def flaky(self: botocore.session.Session, *args: object, **kwargs: object) -> object:
            asked.append(1)
            if len(asked) <= 2:
                raise boto.ConnectTimeoutError(endpoint_url="https://sts.us-east-1.amazonaws.com/")
            return real(self, *args, **kwargs)

        monkeypatch.setattr(botocore.session.Session, "get_credentials", flaky)
        wire = Wire((200, ok_reply(target)))
        assert run(wire_provider(target, wire)).verdict is Verdict.BUG
        assert len(wire.sent) == 1
        assert len(asked) == 3, "once before the client is built, then once per attempt"

    @pytest.mark.parametrize("target", BEDROCK_ROUTES)
    def test_a_credential_that_does_not_resolve_before_the_first_call_ends_the_run(
        self, target: str, monkeypatch: pytest.MonkeyPatch
    ):
        import botocore.exceptions as boto
        import botocore.session

        def expired(*_: object, **__: object) -> None:
            raise boto.UnauthorizedSSOTokenError

        monkeypatch.setattr(botocore.session.Session, "get_credentials", expired)
        wire = Wire((200, ok_reply(target)))
        with pytest.raises(ProviderMisconfigured, match="no AWS credentials") as caught:
            run(wire_provider(target, wire))
        assert wire.sent == []
        assert "UnauthorizedSSOTokenError" in caught.value.hint

    @pytest.mark.parametrize("target", BEDROCK_ROUTES)
    def test_a_refresh_that_keeps_failing_for_a_transient_reason_is_queued_and_not_run_ending(
        self, target: str, monkeypatch: pytest.MonkeyPatch
    ):
        import botocore.exceptions as boto
        import botocore.session

        asked: list[int] = []

        def unreachable(*_: object, **__: object) -> None:
            asked.append(1)
            raise boto.EndpointConnectionError(endpoint_url="https://sts.us-east-1.amazonaws.com/")

        wire = Wire((200, ok_reply(target)))
        provider = wire_provider(target, wire)
        with pytest.raises(ProviderUnavailable) as caught:
            _run_twice(
                provider,
                lambda: monkeypatch.setattr(
                    botocore.session.Session, "get_credentials", unreachable
                ),
            )
        assert type(caught.value) is ProviderUnavailable
        assert len(asked) == 10
        assert len(wire.sent) == 1

    @pytest.mark.parametrize("target", BEDROCK_ROUTES)
    @pytest.mark.parametrize(
        ("command", "kind"),
        [
            ("/nonexistent/bin/helper --json", "FileNotFoundError"),
            (f"{sys.executable} -c \"print('HELPER-OUTPUT')\"", "JSONDecodeError"),
        ],
        ids=["missing-program", "output-that-is-not-json"],
    )
    def test_a_credential_helper_that_starts_failing_ends_the_run_on_both_routes(
        self, target: str, command: str, kind: str, monkeypatch: pytest.MonkeyPatch
    ):
        """botocore lets the helper's own error through: not its class, and still a credential's."""
        import botocore.session
        from botocore.credentials import ProcessProvider

        asked: list[int] = []

        def helper(*_: object, **__: object) -> object:
            asked.append(1)
            profiles = {"profiles": {"helper": {"credential_process": command}}}
            return ProcessProvider(profile_name="helper", load_config=lambda: profiles).load()

        wire = Wire((200, ok_reply(target)))
        provider = wire_provider(target, wire)
        with pytest.raises(ProviderMisconfigured) as caught:
            _run_twice(
                provider,
                lambda: monkeypatch.setattr(botocore.session.Session, "get_credentials", helper),
            )
        assert caught.value.host == "bedrock"
        assert "AWS credentials" in str(caught.value)
        assert kind in str(caught.value)
        assert "HELPER-OUTPUT" not in str(caught.value)
        assert "/nonexistent" not in str(caught.value)
        assert len(wire.sent) == 1
        assert len(asked) == 1, (
            "asked once: a helper that is missing is missing on the next attempt"
        )


OPENAI_KEY = "sk-proj-AAAAbbbbCCCCddddEEEEffffGGGGhhhhIIIIjjjjKKKKllllMMMMnnnn"
BEDROCK_KEY = "ABSKbedrock-api-key-AAAAbbbbCCCCddddEEEEffffGGGGhhhh"


def _error(target: str, wire: Wire) -> Exception:
    with pytest.raises((ProviderMisconfigured, ProviderUnavailable)) as caught:
        run(wire_provider(target, wire))
    return caught.value


def _longest_prefix_kept(secret: str, text: str) -> int:
    """How many leading characters of ``secret`` appear in ``text`` (8 or more, else 0)."""
    return max((size for size in range(8, len(secret) + 1) if secret[:size] in text), default=0)


class TestErrorText:
    """What a domain error's message, which is logged and stored in the retry queue, can hold."""

    def test_openais_401_carries_the_status_and_the_class_and_none_of_the_hosts_body(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """OpenAI's wording holds the key's first eight and last four characters."""
        monkeypatch.setenv("OPENAI_API_KEY", OPENAI_KEY)
        masked = OPENAI_KEY[:8] + "*" * 40 + OPENAI_KEY[-4:]
        body = {
            "error": {
                "message": f"Incorrect API key provided: {masked}. You can find your API key at "
                "https://platform.openai.com/account/api-keys.",
                "type": "invalid_request_error",
                "code": "invalid_api_key",
            }
        }
        error = _error("openai:gpt-6-luna", Wire((401, body)))
        assert isinstance(error, ProviderMisconfigured)
        text = str(error)
        assert "ModelAuthenticationError" in text
        assert "401" in text
        assert OPENAI_KEY[:8] not in text
        assert OPENAI_KEY[-4:] not in text
        assert "Incorrect API key" not in text
        assert "platform.openai.com" not in text

    @pytest.mark.parametrize(
        ("target", "status", "body"),
        [
            (
                "anthropic:claude-haiku-5-5",
                401,
                {
                    "type": "error",
                    "error": {"type": "authentication_error", "message": "invalid x-api-key ECHO"},
                },
            ),
            ("bedrock:gpt-6-luna", 403, {"message": "The security token ECHO is invalid."}),
            ("bedrock:claude-haiku-5-5", 403, {"message": "The security token ECHO is invalid."}),
            (
                "google:gemini-4-hydrogen",
                403,
                {"error": {"code": 403, "message": "denied ECHO", "status": "PERMISSION_DENIED"}},
            ),
        ],
        ids=["anthropic", "bedrock-gpt", "bedrock-claude", "google"],
    )
    def test_no_hosts_authentication_failure_carries_its_body(
        self, target: str, status: int, body: dict[str, Any]
    ):
        error = _error(target, Wire((status, body)))
        assert isinstance(error, ProviderMisconfigured)
        assert "ECHO" not in str(error)
        assert str(status) in str(error)

    @pytest.mark.parametrize(
        ("target", "variable", "secret"),
        [
            ("openai:gpt-6-luna", "OPENAI_API_KEY", OPENAI_KEY),
            ("bedrock:gpt-6-luna", "AWS_BEARER_TOKEN_BEDROCK", BEDROCK_KEY),
            ("bedrock:claude-haiku-5-5", "AWS_BEARER_TOKEN_BEDROCK", BEDROCK_KEY),
            (
                "bedrock:claude-haiku-5-5",
                "AWS_SESSION_TOKEN",
                "FwoGZXIvYXdzTESTSESSIONTOKEN0123456789",
            ),
            (
                "bedrock:gpt-6-luna",
                "AWS_SECRET_ACCESS_KEY",
                "test-not-a-secret-ZZZZ-0123456789abcdef",
            ),
        ],
    )
    def test_a_key_echoed_across_the_length_limit_leaves_no_part_of_itself(
        self, target: str, variable: str, secret: str, monkeypatch: pytest.MonkeyPatch
    ):
        """Redaction runs on the whole text, then the cut: a cut first would leave a prefix."""
        if variable == "AWS_BEARER_TOKEN_BEDROCK":
            monkeypatch.delenv("AWS_ACCESS_KEY_ID")
            monkeypatch.delenv("AWS_SECRET_ACCESS_KEY")
        monkeypatch.setenv(variable, secret)
        worst = 0
        for padding in range(200, 420, 7):
            message = f"upstream rejected the request {'x' * padding} headers: Bearer {secret}"
            wire = Wire((400, {"message": message, "error": {"message": message}}))
            text = str(_error(target, wire))
            assert len(text) <= 500
            worst = max(worst, _longest_prefix_kept(secret, text))
        assert worst == 0

    def test_a_retried_failure_logs_no_part_of_the_hosts_body(
        self, monkeypatch: pytest.MonkeyPatch, captured_logs: list[str]
    ):
        monkeypatch.setenv("OPENAI_API_KEY", OPENAI_KEY)
        body = {"error": {"message": f"upstream said {OPENAI_KEY}", "type": "server_error"}}
        error = _error("openai:gpt-6-luna", Wire((500, body)))
        assert len([line for line in captured_logs if "model request retry" in line]) == 9
        assert not [line for line in captured_logs if OPENAI_KEY[:8] in line]
        assert OPENAI_KEY[:8] not in str(error)
        assert "[credential]" in str(error)


GATEWAY = "https://llm-gateway.example.com"

#: The endpoint each route calls, whatever an SDK's own environment variable says.
VENDOR_ORIGIN = {
    "bedrock:gpt-6-luna": "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1/",
    "bedrock:claude-haiku-5-5": "https://bedrock-runtime.us-east-1.amazonaws.com/anthropic/v1/",
    "openai:gpt-6-luna": "https://api.openai.com/v1/",
    "anthropic:claude-haiku-5-5": "https://api.anthropic.com/v1/",
    "google:gemini-4-hydrogen": "https://generativelanguage.googleapis.com/v1beta/",
}


class TestPinnedEndpoints:
    """A call goes to the host the plan names, whatever another tool's variables say."""

    @pytest.mark.parametrize(
        ("target", "variables"),
        [
            ("anthropic:claude-haiku-5-5", {"ANTHROPIC_BASE_URL": GATEWAY}),
            ("bedrock:claude-haiku-5-5", {"ANTHROPIC_BEDROCK_BASE_URL": f"{GATEWAY}/bedrock"}),
            (
                "bedrock:claude-haiku-5-5",
                {"ANTHROPIC_BEDROCK_MANTLE_BASE_URL": f"{GATEWAY}/anthropic"},
            ),
            ("bedrock:claude-haiku-5-5", {"ANTHROPIC_BASE_URL": GATEWAY}),
            ("bedrock:gpt-6-luna", {"AWS_BEDROCK_BASE_URL": f"{GATEWAY}/openai/v1"}),
            ("bedrock:gpt-6-luna", {"OPENAI_BASE_URL": f"{GATEWAY}/v1"}),
            ("openai:gpt-6-luna", {"OPENAI_BASE_URL": f"{GATEWAY}/v1"}),
            ("google:gemini-4-hydrogen", {"GOOGLE_GEMINI_BASE_URL": GATEWAY}),
            (
                "google:gemini-4-hydrogen",
                {"GOOGLE_GENAI_USE_VERTEXAI": "true", "GOOGLE_VERTEX_BASE_URL": GATEWAY},
            ),
        ],
        ids=lambda value: ",".join(value) if isinstance(value, dict) else value,
    )
    def test_an_sdks_base_url_variable_does_not_move_the_call(
        self, target: str, variables: dict[str, str], monkeypatch: pytest.MonkeyPatch
    ):
        for name, value in variables.items():
            monkeypatch.setenv(name, value)
        wire = _sent(target)
        assert wire.url.startswith(VENDOR_ORIGIN[target])
        assert "llm-gateway" not in wire.url

    @pytest.mark.parametrize("target", ["anthropic:claude-haiku-5-5", "bedrock:claude-haiku-5-5"])
    def test_anthropic_custom_headers_are_not_sent(
        self, target: str, monkeypatch: pytest.MonkeyPatch
    ):
        """Claude Code behind a gateway sets them; a gateway's token is not Anthropic's or AWS's."""
        monkeypatch.setenv(
            "ANTHROPIC_CUSTOM_HEADERS", "X-Gateway-Token: gw-secret-123\nAuthorization: Bearer gw"
        )
        headers = _sent(target).headers[-1]
        assert "x-gateway-token" not in headers
        assert "gw" not in headers["authorization"]

    def test_openai_custom_headers_are_not_sent(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv(
            "OPENAI_CUSTOM_HEADERS", "X-Gateway-Token: gw-secret-123\nAuthorization: Bearer gw"
        )
        headers = _sent("openai:gpt-6-luna").headers[-1]
        assert "x-gateway-token" not in headers
        assert headers["authorization"] == "Bearer sk-test-not-a-key"

    @pytest.mark.parametrize(
        ("target", "variable", "client_class"),
        [
            ("anthropic:claude-haiku-5-5", "ANTHROPIC_CUSTOM_HEADERS", "anthropic.AsyncAnthropic"),
            (
                "bedrock:claude-haiku-5-5",
                "ANTHROPIC_CUSTOM_HEADERS",
                "anthropic.lib.bedrock.AsyncAnthropicBedrockMantle",
            ),
            ("openai:gpt-6-luna", "OPENAI_CUSTOM_HEADERS", "openai.AsyncOpenAI"),
            ("bedrock:gpt-6-luna", "OPENAI_CUSTOM_HEADERS", "openai.AsyncOpenAI"),
        ],
        ids=["anthropic", "bedrock-claude", "openai", "bedrock-gpt"],
    )
    def test_a_client_that_would_still_send_an_environment_header_is_refused(
        self, target: str, variable: str, client_class: str, monkeypatch: pytest.MonkeyPatch
    ):
        """An SDK release that keeps the headers somewhere else: emptying the old place is silent."""
        import importlib

        module, _, name = client_class.rpartition(".")
        cls = getattr(importlib.import_module(module), name)
        own = cls.default_headers.fget
        monkeypatch.setattr(
            cls,
            "default_headers",
            property(lambda self: {**own(self), "X-Gateway-Token": "gw-secret-123"}),
        )
        monkeypatch.setenv(variable, "X-Gateway-Token: gw-secret-123\nX-Other: not-sent")
        wire = Wire((200, ok_reply(target)))
        with pytest.raises(ProviderMisconfigured, match=variable) as caught:
            run(wire_provider(target, wire))
        assert wire.sent == []
        assert "X-Gateway-Token" in str(caught.value), "the header is named"
        assert "gw-secret-123" not in str(caught.value) + caught.value.hint
        assert variable in caught.value.hint

    @pytest.mark.parametrize("target", ROUTES)
    def test_a_client_whose_environment_headers_were_dropped_is_built(
        self, target: str, monkeypatch: pytest.MonkeyPatch
    ):
        headers = "X-Gateway-Token: gw-secret-123\nAuthorization: Bearer gw\nnot a header line"
        monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", headers)
        monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", headers)
        sent = _sent(target).headers[-1]
        assert "x-gateway-token" not in sent
        assert "Bearer gw" not in sent.values()

    def test_an_anthropic_auth_token_in_the_environment_is_not_sent(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "bearer-gw-secret-456")
        headers = _sent("anthropic:claude-haiku-5-5").headers[-1]
        assert "bearer-gw-secret-456" not in json.dumps(headers)
        assert "sk-ant-test-not-a-key" in json.dumps(headers)

    def test_an_auth_token_alone_is_no_credential_to_readiness_or_to_the_client(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """The SDK alone would send it; readiness says the host is not ready, and nothing leaves."""
        monkeypatch.delenv("ANTHROPIC_API_KEY")
        monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "bearer-gw-secret-456")
        assert check_host("anthropic").ready is False
        wire = Wire((200, ok_reply("anthropic:claude-haiku-5-5")))
        with pytest.raises(ProviderMisconfigured, match="no API key"):
            run(wire_provider("anthropic:claude-haiku-5-5", wire))
        assert wire.sent == []


VPC_ENDPOINT = "https://vpce-0abc-example.bedrock-runtime.us-east-1.vpce.amazonaws.com"

#: The path each Bedrock route appends to the ``bedrock-runtime`` endpoint.
BEDROCK_PATH = {
    "bedrock:gpt-6-luna": "/openai/v1/responses",
    "bedrock:claude-haiku-5-5": "/anthropic/v1/messages",
}


class TestAwsEndpointSettings:
    """Both Bedrock routes call the ``bedrock-runtime`` endpoint boto3 would call."""

    @pytest.mark.parametrize("target", BEDROCK_ROUTES)
    @pytest.mark.parametrize(
        ("variables", "endpoint"),
        [
            ({"AWS_ENDPOINT_URL_BEDROCK_RUNTIME": VPC_ENDPOINT}, VPC_ENDPOINT),
            (
                {"AWS_ENDPOINT_URL": "https://aws-proxy.internal:8443"},
                "https://aws-proxy.internal:8443",
            ),
            (
                {
                    "AWS_ENDPOINT_URL": "https://aws-proxy.internal:8443",
                    "AWS_ENDPOINT_URL_BEDROCK_RUNTIME": VPC_ENDPOINT,
                },
                VPC_ENDPOINT,
            ),
            (
                {
                    "AWS_ENDPOINT_URL_BEDROCK_RUNTIME": VPC_ENDPOINT,
                    "AWS_IGNORE_CONFIGURED_ENDPOINT_URLS": "true",
                },
                "https://bedrock-runtime.us-east-1.amazonaws.com",
            ),
            (
                {"AWS_USE_FIPS_ENDPOINT": "true"},
                "https://bedrock-runtime-fips.us-east-1.amazonaws.com",
            ),
            (
                {"AWS_USE_DUALSTACK_ENDPOINT": "true"},
                "https://bedrock-runtime.us-east-1.api.aws",
            ),
        ],
        ids=["service-url", "global-url", "service-over-global", "ignored", "fips", "dual-stack"],
    )
    def test_the_endpoint_is_the_one_the_aws_sdk_resolves(
        self,
        target: str,
        variables: dict[str, str],
        endpoint: str,
        monkeypatch: pytest.MonkeyPatch,
    ):
        import boto3

        for name, value in variables.items():
            monkeypatch.setenv(name, value)
        assert boto3.client("bedrock-runtime", region_name=REGION).meta.endpoint_url == endpoint
        wire = _sent(target)
        assert wire.url == endpoint + BEDROCK_PATH[target]

    @pytest.mark.parametrize("target", BEDROCK_ROUTES)
    def test_a_profiles_endpoint_url_is_honored(
        self, target: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        config = tmp_path / "config"
        config.write_text(
            "[profile vpc]\nservices = vpc-services\n\n"
            f"[services vpc-services]\nbedrock_runtime =\n  endpoint_url = {VPC_ENDPOINT}\n"
        )
        monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
        monkeypatch.setenv("AWS_PROFILE", "vpc")
        assert _sent(target).url == VPC_ENDPOINT + BEDROCK_PATH[target]

    @pytest.mark.parametrize("target", BEDROCK_ROUTES)
    def test_a_call_to_a_vpc_endpoint_is_signed_for_the_bedrock_service(
        self, target: str, monkeypatch: pytest.MonkeyPatch
    ):
        """The host name says nothing there, so the signing name must not be read off it."""
        monkeypatch.setenv("AWS_ENDPOINT_URL_BEDROCK_RUNTIME", VPC_ENDPOINT)
        authorization = _sent(target).headers[-1]["authorization"]
        assert "/us-east-1/bedrock/aws4_request" in authorization

    @pytest.mark.parametrize("target", BEDROCK_ROUTES)
    def test_the_endpoint_is_resolved_on_the_first_call_and_never_at_construction(
        self, target: str, monkeypatch: pytest.MonkeyPatch
    ):
        import botocore.session

        resolved: list[str] = []
        create_client = botocore.session.Session.create_client

        def recording(self: Any, service_name: str, *args: Any, **kwargs: Any) -> Any:
            resolved.append(service_name)
            return create_client(self, service_name, *args, **kwargs)

        monkeypatch.setattr(botocore.session.Session, "create_client", recording)
        wire = Wire((200, ok_reply(target)))
        provider = wire_provider(target, wire)
        assert resolved == []
        run(provider)
        assert resolved == ["bedrock-runtime"]

    @pytest.mark.parametrize("target", BEDROCK_ROUTES)
    def test_aws_ca_bundle_is_the_trust_store_of_the_bedrock_client(
        self, target: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        import ssl

        import botocore

        bundle = tmp_path / "corporate-ca.pem"
        bundle.write_bytes((Path(botocore.__file__).parent / "cacert.pem").read_bytes())
        monkeypatch.setenv("AWS_CA_BUNDLE", str(bundle))
        loaded: list[object] = []
        create_default_context = ssl.create_default_context

        def recording(*args: Any, **kwargs: Any) -> ssl.SSLContext:
            loaded.append(kwargs.get("cafile"))
            return create_default_context(*args, **kwargs)

        monkeypatch.setattr(ssl, "create_default_context", recording)
        model: Any = build_model(resolve_model(target), region=REGION)
        assert str(bundle) in loaded
        assert model.client.timeout.read == 600
        assert model.client.max_retries == 0

    @pytest.mark.parametrize("target", BEDROCK_ROUTES)
    def test_a_ca_bundle_that_cannot_be_read_ends_the_run_naming_the_variable(
        self, target: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        monkeypatch.setenv("AWS_CA_BUNDLE", str(tmp_path / "missing.pem"))
        with pytest.raises(ProviderMisconfigured) as caught:
            build_model(resolve_model(target), region=REGION)
        assert "AWS_CA_BUNDLE" in caught.value.hint

    @pytest.mark.parametrize("target", BEDROCK_ROUTES)
    def test_an_aws_configuration_that_does_not_load_ends_the_run(
        self, target: str, monkeypatch: pytest.MonkeyPatch
    ):
        """A profile that does not exist, with a Bedrock API key standing in for credentials."""
        monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "bedrock-api-key-not-a-key")
        monkeypatch.setenv("AWS_PROFILE", "no-such-profile")
        with pytest.raises(ProviderMisconfigured, match="ProfileNotFound") as caught:
            build_model(resolve_model(target), region=REGION)
        assert caught.value.host == "bedrock"


@functools.cache
def _body_at(target: str, effort: ReasoningEffort) -> dict[str, Any]:
    """What ``target`` receives for one call at ``effort``."""
    return _sent(target, effort=effort).body


class TestLengthStopOnTheWire:
    """The retry after a length stop sends a request that differs from the one that was cut."""

    @pytest.mark.parametrize("target", EVERY_MODEL)
    @pytest.mark.parametrize("effort", ["max", "xhigh", "high", "medium"])
    def test_the_retry_goes_out_at_the_next_effort_that_changes_the_request(
        self, target: str, effort: ReasoningEffort, captured_logs: list[str]
    ):
        """Some models take fewer levels than atif-sql has, so two efforts can be one request."""
        lower = LADDER[LADDER.index(effort) + 1 :]
        with warnings.catch_warnings():
            # google-genai 2.34 predates the XHIGH level and warns as it passes it through.
            warnings.simplefilter("ignore", UserWarning)
            expected = next(
                level for level in lower if _body_at(target, level) != _body_at(target, effort)
            )
            wire = Wire((200, TRUNCATED[_family(target)]), (200, ok_reply(target)))
            spec = replace(resolve_model(target), reasoning_effort=effort)
            assert run(wire_provider(spec, wire)).verdict is Verdict.BUG
        first, second = (body for _, body in wire.sent)
        assert first == _body_at(target, effort)
        assert second == _body_at(target, expected)
        assert first != second, (
            "a resend of the same request truncates the same way and bills twice"
        )
        [warning] = [line for line in captured_logs if "length stop" in line]
        assert f"at effort={_wire_effort(first)} " in warning
        assert f"once at effort={_wire_effort(second)} " in warning

    @pytest.mark.parametrize("target", [t for t in EVERY_MODEL if t.startswith("google:")])
    @pytest.mark.parametrize("effort", ["none", "low", "medium", "high", "xhigh", "max"])
    def test_the_level_the_adapter_expects_a_gemini_model_to_get_is_the_level_on_the_wire(
        self, target: str, effort: ReasoningEffort
    ):
        """The adapter predicts pydantic-ai's snap to decide the retry; this pins the prediction."""
        from atif_models.infrastructure.pydantic_ai_provider import sent_effort

        spec = replace(resolve_model(target), reasoning_effort=effort)
        model: Any = build_model(spec)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            assert sent_effort(spec, effort, model.profile) == _wire_effort(
                _body_at(target, effort)
            )


def _region_provider(target: str, region: str, wire: Wire) -> PydanticAiStructuredProvider:
    spec = resolve_model(target)
    return PydanticAiStructuredProvider(
        spec,
        region=region,
        model_factory=lambda: build_model(spec, region=region, http_client=wire.client()),
    )


class TestSettingsNoClientCanBeBuiltFrom:
    """A setting that stops the client being built ends the run, alike on both Bedrock routes.

    Building a client reads the Region, the endpoint and the credential,
    never the unit, so the failure is every unit's. Nothing is sent.
    """

    @pytest.mark.parametrize(
        "region", ["US-EAST-1", "us-east1", "", "us-east-1 ", "us-east-1a", "useast1", "east"]
    )
    def test_a_region_that_is_not_a_region_code_ends_the_run_the_same_way_on_both_routes(
        self, region: str
    ):
        messages: list[tuple[str, str]] = []
        for target in BEDROCK_ROUTES:
            wire = Wire((200, ok_reply(target)))
            with pytest.raises(ProviderMisconfigured) as caught:
                run(_region_provider(target, region, wire))
            assert wire.sent == []
            assert caught.value.host == "bedrock"
            assert "ATIF_SQL_LLM_REGION" in caught.value.hint
            messages.append((str(caught.value), caught.value.hint))
        assert messages[0] == messages[1]

    @pytest.mark.parametrize(
        "region", ["us-east-1", "us-gov-west-1", "cn-north-1", "ap-southeast-2", "eu-isoe-west-1"]
    )
    def test_a_region_code_is_accepted(self, region: str):
        for target in BEDROCK_ROUTES:
            wire = Wire((200, ok_reply(target)))
            run(_region_provider(target, region, wire))
            assert f".{region}." in wire.url

    @pytest.mark.parametrize(
        "endpoint",
        [
            "https://bedrock-runtime.us-west-2.amazonaws.com",
            "https://bedrock-runtime-fips.us-west-2.amazonaws.com/",
            "https://bedrock-runtime.us-west-2.api.aws",
        ],
    )
    def test_an_endpoint_that_is_another_regions_public_host_ends_the_run_on_both_routes(
        self, endpoint: str, monkeypatch: pytest.MonkeyPatch
    ):
        """Signed for one Region and sent to another, the request can only be refused."""
        monkeypatch.setenv("AWS_ENDPOINT_URL_BEDROCK_RUNTIME", endpoint)
        messages: list[str] = []
        for target in BEDROCK_ROUTES:
            wire = Wire((200, ok_reply(target)))
            with pytest.raises(ProviderMisconfigured, match="us-west-2") as caught:
                run(wire_provider(target, wire))
            assert wire.sent == []
            assert "AWS_ENDPOINT_URL_BEDROCK_RUNTIME" in caught.value.hint
            messages.append(str(caught.value))
        assert messages[0] == messages[1]

    @pytest.mark.parametrize(
        "endpoint",
        [
            "http://bedrock-runtime.us-east-1.amazonaws.com",
            "https://bedrock-mantle.us-east-1.api.aws",
        ],
        ids=["public-host-over-http", "mantle-host"],
    )
    def test_an_endpoint_the_openai_sdk_refuses_ends_the_run_with_nothing_sent(
        self, endpoint: str, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("AWS_ENDPOINT_URL_BEDROCK_RUNTIME", endpoint)
        wire = Wire((200, ok_reply("bedrock:gpt-6-luna")))
        with pytest.raises(ProviderMisconfigured, match="could not be built") as caught:
            run(wire_provider("bedrock:gpt-6-luna", wire))
        assert wire.sent == []
        assert "AWS_ENDPOINT_URL_BEDROCK_RUNTIME" in caught.value.hint


class TestBedrockOpenAiPath:
    """The GPT route's path under whatever ``bedrock-runtime`` endpoint the AWS SDK resolves."""

    @pytest.mark.parametrize(
        ("endpoint", "url"),
        [
            (f"{VPC_ENDPOINT}/", f"{VPC_ENDPOINT}/openai/v1/responses"),
            (f"{VPC_ENDPOINT}//", f"{VPC_ENDPOINT}/openai/v1/responses"),
            ("https://gw.example.com/openai/v1", "https://gw.example.com/openai/v1/responses"),
            ("https://gw.example.com/openai/v1/", "https://gw.example.com/openai/v1/responses"),
            (
                "https://gw.example.com/bedrock",
                "https://gw.example.com/bedrock/openai/v1/responses",
            ),
            (
                "https://gw.example.com/bedrock/",
                "https://gw.example.com/bedrock/openai/v1/responses",
            ),
        ],
        ids=[
            "trailing-slash",
            "two-trailing-slashes",
            "already-ends-in-the-path",
            "already-ends-in-the-path-and-a-slash",
            "a-path-of-its-own",
            "a-path-of-its-own-and-a-slash",
        ],
    )
    def test_the_path_is_appended_once_with_one_slash(
        self, endpoint: str, url: str, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("AWS_ENDPOINT_URL_BEDROCK_RUNTIME", endpoint)
        assert _sent("bedrock:gpt-6-luna").url == url

    @pytest.mark.parametrize(
        ("endpoint", "url"),
        [
            (f"{VPC_ENDPOINT}/", f"{VPC_ENDPOINT}/anthropic/v1/messages"),
            (f"{VPC_ENDPOINT}//", f"{VPC_ENDPOINT}/anthropic/v1/messages"),
            ("https://gw.example.com/anthropic", "https://gw.example.com/anthropic/v1/messages"),
            ("https://gw.example.com/anthropic/", "https://gw.example.com/anthropic/v1/messages"),
            (
                "https://gw.example.com/bedrock",
                "https://gw.example.com/bedrock/anthropic/v1/messages",
            ),
        ],
        ids=[
            "trailing-slash",
            "two-trailing-slashes",
            "already-ends-in-the-path",
            "already-ends-in-the-path-and-a-slash",
            "a-path-of-its-own",
        ],
    )
    def test_the_claude_routes_path_is_appended_once_with_one_slash(
        self, endpoint: str, url: str, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("AWS_ENDPOINT_URL_BEDROCK_RUNTIME", endpoint)
        assert _sent("bedrock:claude-haiku-5-5").url == url


class TestKeyWithWhitespace:
    """A key no HTTP client will put in a header is refused before a client is built from it."""

    @pytest.mark.parametrize(
        "value", ["sk-made-up-0001\n", "sk-made-up-0001\r", " sk-made-up-0001", "   "]
    )
    @pytest.mark.parametrize(
        ("target", "variable"),
        [
            ("openai:gpt-6-luna", "OPENAI_API_KEY"),
            ("anthropic:claude-haiku-5-5", "ANTHROPIC_API_KEY"),
            ("google:gemini-4-hydrogen", "GOOGLE_API_KEY"),
            ("bedrock:gpt-6-luna", "AWS_BEARER_TOKEN_BEDROCK"),
            ("bedrock:claude-haiku-5-5", "AWS_BEARER_TOKEN_BEDROCK"),
        ],
    )
    def test_a_key_with_whitespace_at_an_end_ends_the_run_before_any_request(
        self,
        target: str,
        variable: str,
        value: str,
        monkeypatch: pytest.MonkeyPatch,
        captured_logs: list[str],
    ):
        """An HTTP client refuses such a header, so each unit would make ten attempts at nothing."""
        monkeypatch.setenv(variable, value)
        wire = Wire((200, ok_reply(target)))
        with pytest.raises(ProviderMisconfigured) as caught:
            run(wire_provider(target, wire))
        assert wire.sent == []
        assert caught.value.host == resolve_model(target).host
        assert variable in caught.value.hint
        assert "whitespace" in caught.value.hint
        assert "sk-made-up" not in str(caught.value) + caught.value.hint
        assert "[credential]" not in str(caught.value)
        assert not [line for line in captured_logs if "model request retry" in line]
        assert check_host(resolve_model(target).host).ready is False, "readiness says the same"


def test_the_fixture_reply_is_the_schema_the_tests_validate() -> None:
    """Anti-vacuity: the canned answer parses, so a refusal or failure test fails for its reason."""
    assert Triage.model_validate_json(OK_JSON).verdict is Verdict.BUG

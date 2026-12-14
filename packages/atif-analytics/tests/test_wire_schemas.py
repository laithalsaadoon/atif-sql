# SPDX-License-Identifier: Apache-2.0

"""Every pipeline's answer schema, as each kind of host receives it, is one that host accepts.

The adapter hands pydantic's own JSON schema to pydantic-ai, whose model
class for each vendor rewrites it for that vendor's strict mode. This reads
the rewritten schema off the wire (an HTTP mock transport under the real
model class; nothing is sent) for the nine schemas the pipelines ask for, and
holds it to the rules each vendor documents:

* OpenAI strict mode: every object closed with ``additionalProperties:
  false`` and every property listed in ``required``.
* Anthropic ``output_config.format``: every object closed, and no numeric or
  length bound, which the Claude 5.5 models reject (pydantic enforces them on
  the answer instead).
* Gemini ``responseJsonSchema``: the schema arrives whole, ``$defs`` kept.

A schema that grows a shape a host cannot take (an open ``dict[str, X]``
mapping, for one) fails here, before any paid run finds out.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import anyio
import httpx2
import pytest

from atif_analytics.domain.models import (
    ConflictsResult,
    PerceivedErrorsResult,
    ReviewFindings,
    ReviewTriage,
    SessionClassification,
    SessionStory,
    SubagentStory,
    UserFrictionSignal,
    WindowNarration,
)
from atif_models.domain.ports import ProviderMisconfigured
from atif_models.domain.registry import resolve_model
from atif_models.infrastructure.pydantic_ai_provider import (
    PydanticAiStructuredProvider,
    build_model,
)

if TYPE_CHECKING:
    from pydantic import BaseModel

#: Every schema a pipeline passes to ``classify_structured``.
SCHEMAS: tuple[type[BaseModel], ...] = (
    SessionClassification,
    ConflictsResult,
    UserFrictionSignal,
    PerceivedErrorsResult,
    WindowNarration,
    SubagentStory,
    SessionStory,
    ReviewTriage,
    ReviewFindings,
)

by_schema = pytest.mark.parametrize("schema", SCHEMAS, ids=lambda schema: schema.__name__)


@pytest.fixture(autouse=True)
def made_up_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """Values that sign and authenticate nothing; the AWS chain finds only these."""
    for name in ("AWS_BEARER_TOKEN_BEDROCK", "AWS_SESSION_TOKEN", "AWS_PROFILE", "GEMINI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIATESTTESTTESTTEST")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test-not-a-secret")
    monkeypatch.setenv("AWS_CONFIG_FILE", "/nonexistent/aws/config")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/nonexistent/aws/credentials")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("GOOGLE_API_KEY", "g-test-not-a-key")


def _body_sent(target: str, schema: type[BaseModel]) -> dict[str, Any]:
    """The request body one call for ``schema`` on ``target`` would send.

    The mock host answers 400, so the call ends there; the request is what
    this file reads.
    """
    sent: list[dict[str, Any]] = []

    def refuse(request: httpx2.Request) -> httpx2.Response:
        sent.append(json.loads(request.content))
        return httpx2.Response(400, json={"message": "this test reads the request only"})

    spec = resolve_model(target)
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(refuse), timeout=600)
    provider = PydanticAiStructuredProvider(
        spec,
        region="us-east-1",
        model_factory=lambda: build_model(spec, region="us-east-1", http_client=client),
    )
    with pytest.raises(ProviderMisconfigured):
        anyio.run(lambda: provider.classify_structured(system="s", prompt="p", schema=schema))
    (body,) = sent
    return body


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


def _keywords(node: Any) -> set[str]:
    """Every schema keyword used inside ``node``; property and definition names are not keywords."""
    found: set[str] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            found.add(key)
            if key in ("properties", "$defs"):
                for sub in value.values():
                    found |= _keywords(sub)
            else:
                found |= _keywords(value)
    elif isinstance(node, list):
        for value in node:
            found |= _keywords(value)
    return found


@by_schema
def test_gpt_receives_a_schema_valid_for_openai_strict_mode(schema: type[BaseModel]) -> None:
    text_format = _body_sent("bedrock:gpt-6-luna", schema)["text"]["format"]
    assert (text_format["type"], text_format["strict"], text_format["name"]) == (
        "json_schema",
        True,
        schema.__name__,
    )
    objects = _objects(text_format["schema"])
    assert objects, "the schema has at least its root object"
    for node in objects:
        assert node.get("additionalProperties") is False
        assert set(node.get("required", [])) == set(node.get("properties", {}))


@by_schema
def test_claude_receives_closed_objects_and_no_bound_it_would_reject(
    schema: type[BaseModel],
) -> None:
    sent = _body_sent("bedrock:claude-haiku-5-5", schema)["output_config"]["format"]
    assert sent["type"] == "json_schema"
    objects = _objects(sent["schema"])
    assert objects
    for node in objects:
        assert node.get("additionalProperties") is False
    rejected = {
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "minLength",
        "maxLength",
    }
    assert not rejected & _keywords(sent["schema"])


@by_schema
def test_gemini_receives_the_schema_as_a_json_schema(schema: type[BaseModel]) -> None:
    config = _body_sent("google:gemini-4-hydrogen", schema)["generationConfig"]
    assert config["responseMimeType"] == "application/json"
    sent = config["responseJsonSchema"]
    assert set(sent["properties"]) == set(schema.model_json_schema()["properties"])
    assert set(sent.get("$defs", {})) == set(schema.model_json_schema().get("$defs", {}))


def test_the_schema_list_is_every_schema_the_pipelines_ask_for() -> None:
    """Anti-vacuity: a pipeline that starts asking for a tenth schema has to add it here."""
    from pathlib import Path

    use_cases = Path(__file__).parents[1] / "src/atif_analytics/application/use_cases"
    asked: set[str] = set()
    for path in use_cases.glob("*.py"):
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith("schema=") and stripped.endswith(","):
                asked.add(stripped.removeprefix("schema=").removesuffix(","))
    assert asked == {schema.__name__ for schema in SCHEMAS}

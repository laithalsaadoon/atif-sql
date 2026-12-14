# SPDX-License-Identifier: Apache-2.0

"""LIVE smoke: one structured-output call per model, on the host you name.

Calls each named model once through the adapter
:func:`atif_models.infrastructure.providers.build_structured_provider`
builds, with a tiny schema at the registry defaults (reasoning effort high,
output cap 32,000), verifies the output parses through pydantic, and prints
per-model latency, usage and estimated cost. With no ``--model`` it calls the
small, medium and large model of the host's own family.

Costs real money (fractions of a cent per call) and needs the host's
credential in the environment: ``OPENAI_API_KEY``, ``ANTHROPIC_API_KEY``,
``GOOGLE_API_KEY`` or ``GEMINI_API_KEY``, or for ``bedrock`` AWS credentials
(or ``AWS_BEARER_TOKEN_BEDROCK``) with bedrock-runtime access in the Region.
Run from the workspace root:

    uv run python scripts/dev/smoke_llm_models.py --host bedrock
    uv run python scripts/dev/smoke_llm_models.py --host bedrock --model gpt-6.2-sol --wire
    uv run python scripts/dev/smoke_llm_models.py --host google --model gemini-3.5-flash-lite

``--wire`` also prints the fields of each request body that carry the effort,
the output cap and the structured-output format, read by an HTTP request
hook, so a run shows what reached the host and not only what was asked for.
It prints no header and no prompt.

A model the host refuses prints the domain error's class, message and hint,
and the script exits 1 after trying the rest. A key the host rejects is the
cheapest way to see that: the endpoint answers 401 and nothing is billed.

Deliberately NOT a pytest test — it must never run inside the gate suite.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import TYPE_CHECKING, Any, get_args

import anyio
import httpx2
from pydantic import BaseModel, Field

from atif_models.domain.ports import DomainError, ProviderMisconfigured, UsageAccumulator
from atif_models.domain.registry import (
    DEFAULT_REASONING_EFFORT,
    HOST_DEFAULT_FAMILY,
    HOSTS,
    Host,
    ModelSpec,
    ReasoningEffort,
    estimate_cost,
    resolve,
    resolve_model,
    with_full_output,
)
from atif_models.infrastructure.providers import build_structured_provider
from atif_models.infrastructure.pydantic_ai_provider import (
    CONNECT_TIMEOUT_SECONDS,
    REQUEST_TIMEOUT_SECONDS,
    PydanticAiStructuredProvider,
    build_model,
)

if TYPE_CHECKING:
    from atif_models.domain.ports import LlmStructuredProvider

SYSTEM = (
    "You classify one software-engineering work session. "
    "Answer strictly in the requested JSON schema."
)
PROMPT = (
    "Session summary: the agent renamed a flaky integration test, fixed the "
    "underlying race by adding a lock around a shared counter, and re-ran the "
    "suite twice until green. Classify this session."
)


class WorkCategory(StrEnum):
    """The enum the smoke schema nests, to exercise ``$defs`` generation."""

    BUGFIX = "bugfix"
    FEATURE = "feature"
    REFACTOR = "refactor"
    OTHER = "other"


class SmokeVerdict(BaseModel):
    """Tiny schema exercising enum + $defs + optional->nullable + bounds."""

    category: WorkCategory
    confidence: float = Field(ge=0.0, le=1.0)
    summary: str
    caveat: str | None = None


@dataclass(frozen=True, slots=True)
class Options:
    """What the command line asked for."""

    host: Host
    models: tuple[str, ...]
    region: str
    effort: ReasoningEffort
    wire: bool
    full_output: bool


def _say(line: str) -> None:
    sys.stdout.write(line + "\n")


def wire_fields(path: str, body: dict[str, Any]) -> dict[str, Any]:
    """The fields of one request body that say how the call was shaped.

    The effort, the output cap, whether the response is stored, and the
    structured-output format with its schema reduced to a count of
    properties. Messages and instructions are left out.
    """
    kept: dict[str, Any] = {"path": path}
    for key in ("model", "reasoning", "max_output_tokens", "store", "include", "max_tokens"):
        if key in body:
            kept[key] = body[key]
    for key in ("thinking", "temperature", "stream"):
        if key in body:
            kept[key] = body[key]
    text_format = (body.get("text") or {}).get("format")
    if isinstance(text_format, dict):
        kept["text.format"] = _without_schema(text_format)
    output_config = body.get("output_config")
    if isinstance(output_config, dict):
        kept["output_config"] = {
            key: _without_schema(value) if isinstance(value, dict) else value
            for key, value in output_config.items()
        }
    generation = body.get("generationConfig")
    if isinstance(generation, dict):
        kept["generationConfig"] = {
            key: f"<schema, {len((value or {}).get('properties', {}))} properties>"
            if key == "responseJsonSchema"
            else value
            for key, value in generation.items()
        }
    return kept


def _without_schema(node: dict[str, Any]) -> dict[str, Any]:
    return {
        key: f"<schema, {len(value.get('properties', {}))} properties>"
        if key == "schema" and isinstance(value, dict)
        else value
        for key, value in node.items()
    }


def _provider(spec: ModelSpec, options: Options, usage: UsageAccumulator) -> LlmStructuredProvider:
    """The factory's provider, or with ``--wire`` the same adapter over a hooked client."""
    if not options.wire:
        return build_structured_provider(spec, region=options.region, concurrency=1, usage=usage)

    async def record(request: httpx2.Request) -> None:
        _say(
            f"  wire        : {json.dumps(wire_fields(request.url.path, json.loads(request.content)))}"
        )

    def hooked_model() -> Any:
        client = httpx2.AsyncClient(
            event_hooks={"request": [record]},
            timeout=httpx2.Timeout(REQUEST_TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_SECONDS),
        )
        return build_model(spec, region=options.region, http_client=client)

    return PydanticAiStructuredProvider(
        spec, region=options.region, concurrency=1, usage=usage, model_factory=hooked_model
    )


async def _smoke_one(spec: ModelSpec, options: Options) -> bool:
    """Call ``spec`` once; print the result or the domain error. True when it answered."""
    usage = UsageAccumulator()
    provider = _provider(spec, options, usage)
    _say(f"\n=== {spec.host} / {spec.name} -> {spec.model_id} (effort={spec.reasoning_effort}) ===")
    t0 = time.monotonic()
    try:
        verdict = await provider.classify_structured(
            system=SYSTEM, prompt=PROMPT, schema=SmokeVerdict
        )
    except DomainError as exc:
        _say(f"  error       : {type(exc).__name__}: {exc}")
        if isinstance(exc, ProviderMisconfigured):
            _say(f"  hint        : {exc.hint}")
        _say(f"  usage       : {usage.summary()}")
        return False
    elapsed = time.monotonic() - t0
    totals = usage.summary()
    cost = estimate_cost(
        spec, input_tokens=totals["input_tokens"], output_tokens=totals["output_tokens"]
    )
    _say(f"  parse ok    : {verdict!r}")
    _say(f"  latency     : {elapsed:.2f}s")
    _say(f"  usage       : {totals}")
    _say(f"  est. cost   : ${cost:.6f}" if cost is not None else "  est. cost   : n/a")
    return True


def _specs(options: Options) -> list[ModelSpec]:
    """The named models on the host, or the three sizes of the host's own family."""
    if options.models:
        specs = [resolve_model(name, options.host) for name in options.models]
    else:
        family = HOST_DEFAULT_FAMILY[options.host]
        specs = [resolve(size, family, options.host) for size in ("small", "medium", "large")]
    specs = [replace(spec, reasoning_effort=options.effort) for spec in specs]
    return [with_full_output(spec) for spec in specs] if options.full_output else specs


def _options(argv: list[str]) -> Options:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--host", choices=HOSTS, default="bedrock", help="who receives the call")
    parser.add_argument(
        "--model",
        action="append",
        default=[],
        help="a model name the host serves (repeatable); default: the host's three sizes",
    )
    parser.add_argument("--region", default="us-east-1", help="AWS Region, for --host bedrock")
    parser.add_argument(
        "--effort",
        choices=get_args(ReasoningEffort),
        default=DEFAULT_REASONING_EFFORT,
        help="reasoning effort to send",
    )
    parser.add_argument(
        "--wire", action="store_true", help="print the shaping fields of each request body"
    )
    parser.add_argument(
        "--full-output",
        action="store_true",
        help="send the model's own output limit as the cap, as narrate and review do",
    )
    args = parser.parse_args(argv)
    return Options(
        host=args.host,
        models=tuple(args.model),
        region=args.region,
        effort=args.effort,
        wire=args.wire,
        full_output=args.full_output,
    )


async def _main(options: Options) -> int:
    try:
        specs = _specs(options)
    except KeyError as exc:
        _say(f"error: {exc.args[0]}")
        return 2
    answered = [await _smoke_one(spec, options) for spec in specs]
    return 0 if all(answered) else 1


if __name__ == "__main__":
    sys.exit(anyio.run(_main, _options(sys.argv[1:])))

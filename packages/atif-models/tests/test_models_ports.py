# SPDX-License-Identifier: Apache-2.0

"""`LlmStructuredProvider` has a proven implementation.

A declared `Protocol` with nothing asserted against it is worse than no port at
all: it reads as a contract, the type checker never sees a candidate to compare
it to, and an adapter can lose a member without a single gate going red. This
port is satisfied structurally, with no import in either direction, so nothing
else in the workspace connects it to its adapter.

Three assertions, because they fail on different mistakes: the annotated
binding, which pyright and ty check statically; the `runtime_checkable`
``isinstance``, which checks member presence at run time; and the member sweep,
which reports WHICH member went missing rather than just that the check failed.

Constructing the provider builds no client, reads no credential and reaches no
network: the model and its client are made on the first call.
"""

from __future__ import annotations

from typing import get_protocol_members, is_protocol

import pytest

from atif_models.domain import ports
from atif_models.domain.ports import LlmStructuredProvider, ProviderUnavailable, UsageAccumulator
from atif_models.domain.registry import HOST_DEFAULT_FAMILY, HOSTS, Host, resolve
from atif_models.infrastructure.providers import build_structured_provider
from atif_models.infrastructure.pydantic_ai_provider import PydanticAiStructuredProvider


@pytest.mark.parametrize("host", HOSTS)
def test_the_adapter_satisfies_llm_structured_provider_on_every_host(host: Host) -> None:
    spec = resolve("medium", HOST_DEFAULT_FAMILY[host], host)
    provider: LlmStructuredProvider = PydanticAiStructuredProvider(
        spec, region="us-east-1", concurrency=1
    )
    assert isinstance(provider, LlmStructuredProvider)
    assert is_protocol(LlmStructuredProvider)
    members = get_protocol_members(LlmStructuredProvider)
    assert members >= {"classify_structured", "usage"}
    for member in members:
        assert hasattr(provider, member), f"PydanticAiStructuredProvider is missing {member}"
    assert isinstance(provider.usage, UsageAccumulator)


def test_the_factory_returns_the_port() -> None:
    provider: LlmStructuredProvider = build_structured_provider(
        resolve("small"), region="us-east-1"
    )
    assert isinstance(provider, LlmStructuredProvider)


def test_a_provider_with_no_usage_is_not_the_port() -> None:
    """``usage`` is a port member: the cost ceiling reads it, so a double must carry it."""

    class NoUsage:
        async def classify_structured(self, *, system: str, prompt: str, schema: type) -> object:
            raise NotImplementedError

    assert not isinstance(NoUsage(), LlmStructuredProvider)


def test_an_unnamed_rejection_is_a_retryable_failure_that_names_its_host() -> None:
    """A caller that only knows ``ProviderUnavailable`` queues it; one that counts can tell it."""
    rejected = ports.RequestRejected(
        "status_code: 400, body: Operation not allowed", host="bedrock"
    )
    assert isinstance(rejected, ProviderUnavailable)
    assert not isinstance(rejected, ports.ProviderMisconfigured)
    assert rejected.host == "bedrock"
    assert str(rejected) == "status_code: 400, body: Operation not allowed"
    assert "RequestRejected" in ports.__all__

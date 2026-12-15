# SPDX-License-Identifier: Apache-2.0

"""Build the structured-output adapter for a resolved :class:`ModelSpec`.

One adapter serves every host. Its module, and pydantic-ai with it, is
imported only when a provider is built, so ``import atif_models`` and the
settings stay off that import; each host's SDK is imported later still, on
the provider's first call.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from atif_models.domain.ports import LlmStructuredProvider, UsageAccumulator
    from atif_models.domain.registry import ModelSpec


def build_structured_provider(
    spec: ModelSpec,
    *,
    region: str | None = None,
    concurrency: int = 16,
    usage: UsageAccumulator | None = None,
) -> LlmStructuredProvider:
    """The adapter for ``spec``'s host and family, bound to ``spec`` at construction.

    ``region`` is the AWS Region of the ``bedrock-runtime`` endpoint. The
    bedrock host needs it and no other host reads it. Building the provider
    makes no client and reads no credential, so a dry run can hold one.
    """
    from atif_models.infrastructure.pydantic_ai_provider import PydanticAiStructuredProvider

    return PydanticAiStructuredProvider(spec, region=region, concurrency=concurrency, usage=usage)


__all__ = ["build_structured_provider"]

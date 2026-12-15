# SPDX-License-Identifier: Apache-2.0

"""Build the embedder ``ATIF_SQL_EMBED_PROVIDER`` selects, and say whether it can run.

The one place that names a concrete :class:`~atif_embed.domain.ports.EmbeddingProvider`.
The selected provider's table row names its kind, and each kind has one
adapter. An adapter is imported only when selected, so the Bedrock path never
loads ONNX Runtime or pydantic-ai, the local path never loads boto3 or
pydantic-ai, and a vendor API's path loads neither boto3 nor ONNX Runtime.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from atif_embed.domain.errors import EmbeddingProviderMisconfigured
from atif_embed.domain.provider_table import PROVIDERS

if TYPE_CHECKING:
    from atif_embed.domain.ports import EmbeddingProvider
    from atif_embed.domain.provider_table import ProviderSpec
    from atif_embed.infrastructure.settings import EmbedSettings


def _spec(settings: EmbedSettings) -> ProviderSpec:
    """The selected provider's row.

    Raises
    ------
    EmbeddingProviderMisconfigured
        The settings name a provider the table has no row for. Nothing is
        substituted for it: every other provider bills someone or writes
        another store.
    """
    spec = PROVIDERS.get(settings.embed_provider)
    if spec is None:
        msg = f"ATIF_SQL_EMBED_PROVIDER names no embedding provider: {settings.embed_provider!r}"
        raise EmbeddingProviderMisconfigured(msg, hint=f"use one of {', '.join(PROVIDERS)}")
    return spec


def build_embedder(settings: EmbedSettings) -> EmbeddingProvider:
    """The selected provider's embedder, constructed without loading a model or a client.

    Raises
    ------
    EmbeddingProviderMisconfigured
        The settings name a provider the table has no row for.
    """
    spec = _spec(settings)
    if spec.kind == "local":
        from atif_embed.infrastructure.gemma_local import EmbeddingGemmaLocalEmbedder

        return EmbeddingGemmaLocalEmbedder(settings)
    if spec.kind == "bedrock":
        from atif_embed.infrastructure.cohere_bedrock import CohereBedrockEmbedder

        return CohereBedrockEmbedder(settings)
    from atif_embed.infrastructure.pydantic_ai_embedder import PydanticAiEmbedder

    return PydanticAiEmbedder(settings)


def ensure_provider_installed(settings: EmbedSettings) -> None:
    """Raise unless the selected provider can be called; import none of its libraries.

    Two checks, in this order: the provider's libraries are installed, and,
    for a vendor API, its API key is set and has no whitespace at either end
    (the adapter refuses such a key before any request). The local
    provider's libraries come from the optional ``local`` extra and Cohere's
    own API's from the optional ``cohere`` extra, and a machine without one
    is the ordinary state of an install that never asked for it. A real run
    asks this before it downloads the lance extension, reads the corpus or
    touches the store, so such a machine, and one with no usable key, stops
    at once with what to install or set and the providers to select instead.
    The Bedrock provider's libraries are requirements of the package itself,
    and its credentials come from the AWS chain, which only a call can test.

    Raises
    ------
    EmbeddingProviderNotInstalled
        The selected provider's extra is absent.
    EmbeddingProviderMisconfigured
        A vendor API is selected and none of its key variables is set, or
        its key begins or ends with whitespace; or the settings name a
        provider the table has no row for.
    """
    spec = _spec(settings)
    if spec.kind == "local":
        from atif_embed.infrastructure.gemma_local import ensure_local_extra

        ensure_local_extra()
    elif spec.kind == "api":
        from atif_embed.infrastructure.pydantic_ai_embedder import ensure_api_provider_ready

        ensure_api_provider_ready(spec)


def provider_installed(settings: EmbedSettings) -> bool:
    """Whether the selected provider's libraries are installed, importing none of them."""
    spec = _spec(settings)
    if spec.kind == "local":
        from atif_embed.infrastructure.gemma_local import missing_local_modules

        return not missing_local_modules()
    if spec.kind == "api":
        from atif_embed.infrastructure.pydantic_ai_embedder import missing_sdk_module

        return missing_sdk_module(spec) is None
    return True


def missing_provider_key(settings: EmbedSettings) -> tuple[str, ...]:
    """The variables the selected provider has no usable API key in, else ``()``.

    Every key variable of a vendor API when none of them is set, and the one
    variable its key is read from when that value begins or ends with
    whitespace, which the adapter refuses before any request. Empty for the
    local provider, which needs no credential, and for Bedrock, whose
    credentials come from the AWS chain. No value is returned.
    """
    spec = _spec(settings)
    if spec.kind != "api":
        return ()
    from atif_embed.infrastructure.pydantic_ai_embedder import missing_key_variables

    return missing_key_variables(spec)


def provider_ready(settings: EmbedSettings) -> bool:
    """Whether :func:`ensure_provider_installed` would pass: libraries installed, a usable key set."""
    return provider_installed(settings) and not missing_provider_key(settings)


#: The lowest cosine similarity at which ``atif-sql search --mode hybrid``
#: counts a step as found by meaning, per provider. A nearest neighbor always
#: exists, however far, so without a floor the dense side of a hybrid search
#: returns something for any query, and a search could never come back empty.
#:
#: The value is specific to the embedding model: each model spreads its
#: similarities over its own range, and EmbeddingGemma's sit high and close
#: together. ``gemma``'s floor was set with the pinned ``q4`` model on a
#: synthetic history of 4,024 steps (3,018 embedded messages about ten
#: software topics). Of 20 questions about nothing in that history
#: (gibberish, cooking, weather, and software topics it does not hold), the
#: nearest step to 18 had a similarity of 0.61 to 0.75, and to the other two,
#: which named a topic next to one it does hold, 0.76 and 0.82. The planted
#: answer to 14 paraphrases that share few or no words with it had 0.77 to
#: 0.91. So the floor screens out most questions about nothing in the
#: history and keeps the paraphrases. It does not make a hit an answer:
#: steps beside a planted answer clear it too, and so can a near topic.
#:
#: A provider with no entry has no floor. No paid provider's has been
#: measured, because nothing in this project's tests makes a paid call.
HYBRID_SIM_FLOORS: dict[str, float] = {"gemma": 0.76}


def hybrid_sim_floor(settings: EmbedSettings) -> float | None:
    """The similarity floor of a hybrid search under the selected provider, or ``None`` for none."""
    return HYBRID_SIM_FLOORS.get(settings.embed_provider)


__all__ = [
    "HYBRID_SIM_FLOORS",
    "build_embedder",
    "ensure_provider_installed",
    "hybrid_sim_floor",
    "missing_provider_key",
    "provider_installed",
    "provider_ready",
]

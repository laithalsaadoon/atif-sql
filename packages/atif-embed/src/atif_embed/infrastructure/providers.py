# SPDX-License-Identifier: Apache-2.0

"""Build the embedder ``ATIF_SQL_EMBED_PROVIDER`` selects.

The one place that names a concrete :class:`~atif_embed.domain.ports.EmbeddingProvider`.
Each adapter is imported only when selected, so the Cohere path never loads
ONNX Runtime and the Gemma path never loads boto3.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from atif_embed.domain.ports import EmbeddingProvider
    from atif_embed.infrastructure.settings import EmbedSettings


def build_embedder(settings: EmbedSettings) -> EmbeddingProvider:
    """The selected provider's embedder, constructed without loading a model or a client."""
    if settings.embed_provider == "gemma":
        from atif_embed.infrastructure.gemma_local import EmbeddingGemmaLocalEmbedder

        return EmbeddingGemmaLocalEmbedder(settings)
    from atif_embed.infrastructure.cohere_bedrock import CohereBedrockEmbedder

    return CohereBedrockEmbedder(settings)


def ensure_provider_installed(settings: EmbedSettings) -> None:
    """Raise unless the selected provider's libraries are installed; import none of them.

    The local provider's come from the optional ``local`` extra, and a
    machine without it is the ordinary state of an install that never asked
    for local embeddings. A real run asks this before it downloads the lance
    extension, reads the corpus or touches the store, so such a machine
    stops at once, with the install to run and the provider to select
    instead, and no call is made to the provider that bills. Cohere's
    libraries are requirements of the package itself.

    Raises
    ------
    EmbeddingProviderNotInstalled
        The local provider is selected and the ``local`` extra is absent.
    """
    if settings.embed_provider == "gemma":
        from atif_embed.infrastructure.gemma_local import ensure_local_extra

        ensure_local_extra()


def provider_installed(settings: EmbedSettings) -> bool:
    """Whether the selected provider's libraries are installed, importing none of them."""
    if settings.embed_provider == "gemma":
        from atif_embed.infrastructure.gemma_local import missing_local_modules

        return not missing_local_modules()
    return True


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
#: A provider with no entry has no floor. Cohere's has not been measured,
#: because nothing in this project's tests makes a paid call.
HYBRID_SIM_FLOORS: dict[str, float] = {"gemma": 0.76}


def hybrid_sim_floor(settings: EmbedSettings) -> float | None:
    """The similarity floor of a hybrid search under the selected provider, or ``None`` for none."""
    return HYBRID_SIM_FLOORS.get(settings.embed_provider)


__all__ = [
    "HYBRID_SIM_FLOORS",
    "build_embedder",
    "ensure_provider_installed",
    "hybrid_sim_floor",
    "provider_installed",
]

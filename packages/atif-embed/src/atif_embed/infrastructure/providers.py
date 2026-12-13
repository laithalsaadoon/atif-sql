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


__all__ = ["build_embedder", "ensure_provider_installed", "provider_installed"]

# SPDX-License-Identifier: Apache-2.0

"""Every port in :mod:`atif_embed.domain.ports` has a proven implementation.

A declared `Protocol` with nothing asserted against it is worse than no port
at all: it reads as a contract, the type checker never sees a candidate to
compare it to, and an adapter can lose a method without a single gate going
red. The three ports here are satisfied STRUCTURALLY, with no import in either
direction, so nothing else in the workspace connects them to their adapters.
The embedding port has three adapters, one per kind of provider, and each is
held to it. The port beside it, :class:`ReportsShortenedTexts`, is optional:
the use case reads it from an embedder that has it, so the one adapter that
shortens a text is held to it and the two that never do are shown not to
claim it.

Two assertions per port, because they fail on different mistakes:

* the annotated binding, which pyright and ty check statically — it catches a
  changed signature, a wrong return type, a property that became a method;
* the runtime member sweep, which catches an adapter that dropped a method
  while someone deleted the annotation along with it.

Nothing here reaches the network. Constructing each adapter is cheap and lazy:
an embedder holds settings and builds no client and loads no model, the store
binds a path until first use, and the text reader holds the callable it is
handed and calls it only when its rows are pulled.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, get_protocol_members, is_protocol

from embed_fixtures import fixture_step_texts

from atif_embed.domain.ports import (
    EmbeddingProvider,
    ReportsShortenedTexts,
    TextRowsPort,
    VectorStorePort,
)
from atif_embed.infrastructure.cohere_bedrock import CohereBedrockEmbedder
from atif_embed.infrastructure.corpus_text_rows import CorpusTextRows
from atif_embed.infrastructure.gemma_local import EmbeddingGemmaLocalEmbedder
from atif_embed.infrastructure.lance_store import LanceVectorStore
from atif_embed.infrastructure.pydantic_ai_embedder import PydanticAiEmbedder
from atif_embed.infrastructure.settings import EmbedSettings

if TYPE_CHECKING:
    from pathlib import Path


def _protocol_members(protocol: type) -> frozenset[str]:
    """The member names a ``Protocol`` requires, via :mod:`typing`'s own reader.

    Asserting it is a protocol first means the sweep below cannot pass by
    reading zero members off a class that stopped being one.
    """
    assert is_protocol(protocol), f"{protocol.__name__} is not a Protocol"
    members = get_protocol_members(protocol)
    assert members, f"{protocol.__name__} declares no members"
    return members


def test_cohere_embedder_satisfies_embedding_provider() -> None:
    provider: EmbeddingProvider = CohereBedrockEmbedder(EmbedSettings(embed_provider="cohere"))
    for member in _protocol_members(EmbeddingProvider):
        assert hasattr(provider, member), f"CohereBedrockEmbedder is missing {member}"


def test_gemma_embedder_satisfies_embedding_provider() -> None:
    provider: EmbeddingProvider = EmbeddingGemmaLocalEmbedder(EmbedSettings(embed_provider="gemma"))
    for member in _protocol_members(EmbeddingProvider):
        assert hasattr(provider, member), f"EmbeddingGemmaLocalEmbedder is missing {member}"


def test_pydantic_ai_embedder_satisfies_embedding_provider() -> None:
    provider: EmbeddingProvider = PydanticAiEmbedder(EmbedSettings(embed_provider="openai"))
    for member in _protocol_members(EmbeddingProvider):
        assert hasattr(provider, member), f"PydanticAiEmbedder is missing {member}"


def test_pydantic_ai_embedder_reports_the_texts_it_shortened() -> None:
    embedder = PydanticAiEmbedder(EmbedSettings(embed_provider="openai"))
    reporter: ReportsShortenedTexts = embedder
    for member in _protocol_members(ReportsShortenedTexts):
        assert hasattr(reporter, member), f"PydanticAiEmbedder is missing {member}"
    # The use case finds the port with ``isinstance``, so that check has to hold too.
    assert isinstance(embedder, ReportsShortenedTexts)
    assert embedder.shortened_slots() == frozenset()


def test_the_adapters_that_never_shorten_a_text_do_not_claim_to_report_one() -> None:
    """They send a text whole up to the character cap, which the use case already flags."""
    for provider in (
        CohereBedrockEmbedder(EmbedSettings(embed_provider="cohere")),
        EmbeddingGemmaLocalEmbedder(EmbedSettings(embed_provider="gemma")),
    ):
        assert not isinstance(provider, ReportsShortenedTexts)


def test_lance_store_satisfies_vector_store_port(tmp_path: Path) -> None:
    store: VectorStorePort = LanceVectorStore(tmp_path / "vectors.lance", dim=1024)
    for member in _protocol_members(VectorStorePort):
        assert hasattr(store, member), f"LanceVectorStore is missing {member}"


def test_corpus_text_rows_satisfies_text_rows_port() -> None:
    rows: TextRowsPort = CorpusTextRows(fixture_step_texts)
    for member in _protocol_members(TextRowsPort):
        assert hasattr(rows, member), f"CorpusTextRows is missing {member}"

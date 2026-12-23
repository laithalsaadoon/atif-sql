# SPDX-License-Identifier: Apache-2.0

"""atif-embed: embedding providers + Lance vector store + embed backfill.

The VSS write path over the ATIF corpus: the embedding providers of
``domain/provider_table.py`` behind one port (EmbeddingGemma 2 on this machine
in ``infrastructure/gemma_local.py``, Cohere Embed v4 on Bedrock in
``infrastructure/cohere_bedrock.py``, and a vendor's own API through
pydantic-ai in ``infrastructure/pydantic_ai_embedder.py``), a local Lance
embeddings store written through DuckDB's lance extension
(``infrastructure/lance_store.py``), the selection of a corpus's step texts
that still need embedding, behind the
:class:`~atif_embed.domain.ports.TextRowsPort`
(``infrastructure/corpus_text_rows.py`` over a reader the caller hands over,
``infrastructure/lake_text_rows.py`` over the lake), and the backfill use case
(``application/embed.py``). Independent of every sibling package — only
atif-cli composes (import-linter independence contract).
"""

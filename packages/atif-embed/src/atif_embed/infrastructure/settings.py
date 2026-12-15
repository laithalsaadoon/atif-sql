# SPDX-License-Identifier: Apache-2.0

"""Runtime configuration for atif-embed.

Pydantic v2 ``BaseSettings`` populated from env vars prefixed with
``ATIF_SQL_`` (workspace convention). Every provider shares one vector-store
contract, and ``ATIF_SQL_EMBED_PROVIDER`` selects one row of
:data:`atif_embed.domain.provider_table.PROVIDERS`:

* ``gemma``: EmbeddingGemma 2 on this machine through ONNX Runtime, 768-dim
  (MRL widths 512/256/128 too), through the optional ``local`` extra. Free.
  ``ATIF_SQL_GEMMA_VARIANT`` picks its weights: ``q4`` or ``fp32``.
* ``cohere``: Cohere Embed v4 on Bedrock via the global CRIS profile,
  1024-dim Matryoshka, int8 documents, batch 96, concurrency 8. Paid.
* ``openai``, ``google``, ``cohere-api``: the vendor's own API with an API
  key, through pydantic-ai. Paid. The row holds each one's model, widths,
  batch size and key variable.

With the provider or the variant unset, the corpus's own stores decide
(:meth:`EmbedSettings.for_corpus`, which applies
:func:`atif_embed.domain.provider_default.choose_provider`).

Each provider, and each variant of the local one, keeps its own default store
under the corpus root, so switching never meets the fail-loud ``(model,
dim)`` guard on another's vectors, and the stores can live side by side.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Literal, Self

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from atif_embed.domain.errors import DomainError, EmbeddingProviderUndecided
from atif_embed.domain.provider_default import (
    NO_STORE_PROVIDER,
    NO_STORE_VARIANT,
    choose_provider,
)
from atif_embed.domain.provider_table import (
    PAID_PROVIDERS,
    PROVIDERS,
    STORE_DIRNAME,
    VARIANT_STORE_DIRNAME,
    Provider,
    ProviderSpec,
    Variant,
    cost_note,
    provider_of_stamp,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

#: The Lance dataset inside a store directory, and the directory inside it
#: that holds its data files. Equal to
#: ``atif_embed.infrastructure.lance_store.DATASET_DIR``, which a test holds,
#: and spelled here so reading settings loads neither duckdb nor pyarrow.
STORE_DATASET_DIR = "embeddings.lance"
_DATA_DIR = "data"

#: The Hugging Face repository the local model's ONNX files download from,
#: and the commit they are pinned to.
GEMMA_ONNX_REPO = "onnx-community/embeddinggemma-2-ONNX"
GEMMA_ONNX_REVISION = "daa72c51243991dfcaf9f9137d2c573d8f7790c0"

#: The model stamp of the full precision space. It is the name of the model
#: the ONNX files export (``google/embeddinggemma-2``), which is the stamp on
#: every local store written through PyTorch, so the ``fp32`` variant reads
#: and extends those stores: its vectors match theirs.
GEMMA_SPACE = PROVIDERS["gemma"].default_model

#: The one revision whose full precision file may write that bare stamp. A
#: store written through PyTorch records no revision, so its identity is this
#: one by evidence and not by record: ``tests/test_gemma_parity.py`` runs this
#: revision's ``fp32`` file against vectors recorded from the PyTorch model,
#: and every cosine rounds to 1.0000000. Every other stamp carries its
#: revision. A release that moves :data:`GEMMA_ONNX_REVISION` runs that test
#: again and moves this with it, or leaves it, and ``fp32`` then stamps the
#: revision it runs and starts a store of its own.
GEMMA_PARITY_REVISION = "daa72c51243991dfcaf9f9137d2c573d8f7790c0"

#: Suffix that marks the stamp of a variant in another space than ``fp32``.
_VARIANT_STAMP_SUFFIX: dict[str, str] = {"fp32": "", "q4": ":q4"}

#: Characters of the revision a stamp carries after ``@``.
_STAMP_REVISION_CHARS = 8

#: The most tokens of one text each variant reads when
#: ``ATIF_SQL_GEMMA_MAX_TOKENS`` is unset. ``fp32`` keeps the model's whole
#: window, which is what the stores it extends were written with. ``q4``
#: starts its own stores, and a quarter of the window keeps one long step at
#: about 1 GB of memory and a few seconds on a CPU, where the whole window
#: takes several gigabytes. The cap is not part of the stamp: a text cut
#: sooner is a vector for less of the same text, in the same space, so the
#: guard has nothing to refuse, and rows written under two caps rank together.
VARIANT_MAX_TOKENS: dict[str, int] = {"fp32": 8192, "q4": 2048}


def store_holds_vectors(store: Path) -> bool:
    """True once vectors have been written to the Lance store at ``store``.

    Read off the dataset's data files, with no DuckDB and no lance extension:
    the first rows written create ``embeddings.lance/data/``. A directory a
    dry run left, and an empty dataset a run that embedded nothing created,
    hold none, so neither counts as a store. A store whose every row was
    deleted afterwards still counts: vectors were written there.
    """
    data = store / STORE_DATASET_DIR / _DATA_DIR
    try:
        return any(data.iterdir())
    except OSError:
        return False


def _default_model_dir() -> Path:
    """``~/.atif-sql/models``: beside the default corpus and lake directories."""
    return Path.home() / ".atif-sql" / "models"


def _width_problem(provider: str, width: int | None) -> str | None:
    """Why ``provider`` cannot emit ``width``, or ``None`` when it can."""
    spec = PROVIDERS[provider]
    if width is None or spec.allows(width):
        return None
    return (
        f"ATIF_SQL_OUTPUT_DIMENSION={width} is not a width the "
        f"{provider} provider emits; use {spec.widths_text()} "
        f"or leave it unset for {spec.default_width}"
    )


class EmbedSettings(BaseSettings):
    """Env-driven settings for the embedding pipeline."""

    model_config = SettingsConfigDict(
        env_prefix="ATIF_SQL_",
        env_file=".env",
        extra="ignore",
    )

    #: Which embedder writes and queries the store: EmbeddingGemma 2 on this
    #: machine, Cohere on Bedrock, or a vendor's own API. Unset,
    #: :meth:`for_corpus` decides from the corpus's stores; this default is
    #: what a corpus with none gets.
    embed_provider: Provider = NO_STORE_PROVIDER
    #: The model a paid provider embeds with: a Bedrock model id under
    #: ``cohere``, the vendor's model name under the others. ``None`` takes the
    #: provider's own (its ``default_model`` in the table). The local provider
    #: reads ``gemma_model_id`` instead.
    embed_model_id: str | None = None
    #: Matryoshka output width; ``None`` takes the provider's default (its
    #: ``default_width`` in the table: 768 for Gemma, 1024 for Cohere). An
    #: ``int`` checked against the provider's widths rather than a
    #: ``Literal``, because pydantic refuses the string an environment
    #: variable carries for an integer ``Literal``.
    output_dimension: int | None = None
    #: Cohere document storage type. int8 documents + float queries is the
    #: adapter's asymmetry: docs are float-widened on the way out for the
    #: FLOAT[dim] Lance column, queries always embed as float for the distance
    #: math.
    embedding_type: Literal["int8", "float", "uint8", "binary", "ubinary"] = "int8"
    #: Max texts per request to a paid provider. 96 is the Cohere Embed v4
    #: batch ceiling on Bedrock. Left unset, each provider takes its own
    #: ``batch_size`` from the table, and a value set here never raises a
    #: request above that (:attr:`active_batch_size`).
    batch_size: int = 96
    #: Concurrent requests to a paid provider. 8 × batch 96 ran without
    #: throttling on Bedrock in testing — Cohere's TPM bucket is the binding
    #: constraint. Left unset, each provider takes its own ``concurrency``
    #: from the table (:attr:`active_concurrency`).
    embed_concurrency: int = 8
    #: AWS region for the bedrock-runtime client.
    region: str = "us-east-1"
    #: Which weights the local model runs with. ``q4`` (4-bit weights) is the
    #: smaller download; ``fp32`` is the space of a local store written
    #: through PyTorch. Unset, :meth:`for_corpus` decides from the
    #: corpus's stores; this default is what a corpus with none gets.
    gemma_variant: Variant = NO_STORE_VARIANT
    #: Hugging Face repository the local model's ONNX files download from.
    gemma_model_id: str = GEMMA_ONNX_REPO
    #: Repository commit the local model loads, pinned so a later upload under
    #: the same name cannot change the vectors a store already holds.
    gemma_revision: str = GEMMA_ONNX_REVISION
    #: Directory the local model's files are kept in, one subdirectory per
    #: repository and revision. Plain files, not the Hugging Face cache.
    gemma_model_dir: Path = Field(default_factory=_default_model_dir)
    #: Where the local model runs. ``auto`` takes CUDA when the installed
    #: ONNX Runtime build offers it (``onnxruntime-gpu``), else the CPU.
    #: ``mps`` is accepted, because a store written through PyTorch on a Mac
    #: may have it set, and runs on the CPU.
    gemma_device: Literal["auto", "cpu", "cuda", "mps"] = "auto"
    #: CPU threads one local forward pass may use.
    gemma_threads: int = Field(default=4, ge=1)
    #: The most tokens of one text the local model reads; the rest is cut.
    #: 8,192 is the model's window. A pass's memory grows with the square of
    #: its longest text, so this is what bounds the memory one long step takes.
    #: ``None`` takes the variant's default (:data:`VARIANT_MAX_TOKENS`).
    gemma_max_tokens: int | None = Field(default=None, ge=8, le=8192)
    #: Texts per local forward pass, at most. A pass also closes at the
    #: adapter's padded-token budget, which is what bounds its memory.
    gemma_batch_size: int = Field(default=32, ge=1)
    #: Local Lance store directory. ``None`` (the default) resolves per corpus
    #: and per provider via :meth:`resolve_lance_uri` — one vector store per
    #: corpus, so re-pointing the source root never mixes two corpora's
    #: vectors (the corpus-scoping rule). ``ATIF_SQL_HNSW_METRIC``, which
    #: picked the metric of a vector index embed no longer builds, is ignored
    #: like any other unknown key (``extra="ignore"``).
    lance_uri: Path | None = None

    @model_validator(mode="after")
    def _width_fits_provider(self) -> Self:
        """Refuse a width the named provider cannot emit.

        Checked here only when the provider was set. Left to
        :meth:`for_corpus`, the provider is not known yet: a corpus with a
        Cohere store and ``ATIF_SQL_OUTPUT_DIMENSION=1536`` is valid, and the
        instance :meth:`for_corpus` returns names its provider, so the check
        runs on it.
        """
        if "embed_provider" in self.model_fields_set:
            problem = _width_problem(self.embed_provider, self.output_dimension)
            if problem is not None:
                raise ValueError(problem)
        return self

    def for_corpus(self, corpus_root: Path, *, install_extension: bool = False) -> Self:
        """These settings with the provider and the variant decided for one corpus.

        A variable the environment set is kept. One it left unset is decided
        by :func:`~atif_embed.domain.provider_default.choose_provider` from
        the stores the corpus holds vectors in: with the per-corpus layout,
        each paid provider's directory and the local full precision directory
        under ``corpus_root``; with ``ATIF_SQL_LANCE_URI``, whose name says
        nothing about who wrote it, the store's own model stamp. Reading that
        stamp needs DuckDB's lance extension, which ``install_extension``
        lets this call download (a real embed run passes it).

        Raises
        ------
        EmbeddingProviderUndecided
            The corpus holds stores from two or more paid providers, or
            ``ATIF_SQL_LANCE_URI`` names a store that holds vectors and whose
            stamp cannot be read or belongs to no provider. Nothing is
            guessed: any provider could be the wrong one, and all but one
            bill.
        pydantic.ValidationError
            ``ATIF_SQL_OUTPUT_DIMENSION`` is a width the decided provider
            cannot emit.
        """
        paid_stores, fp32_store = self._stores_present(
            corpus_root, install_extension=install_extension
        )
        return self._decided(paid_stores=paid_stores, fp32_store=fp32_store)

    def for_corpora(self, corpus_roots: Sequence[Path]) -> Self:
        """These settings with one provider and variant for a read across several corpora.

        Each corpus that holds vectors decides for itself as
        :meth:`for_corpus` would, and the answers are combined so that the
        order of the corpora, and which one is selected, change nothing: a
        paid provider only when every such corpus decides that same
        provider, and ``fp32`` only when every corpus that decides ``gemma``
        decides ``fp32``. A mix therefore reads with the local provider,
        never with one that bills, and the caller says which corpora that
        leaves out. One corpus alone decides as :meth:`for_corpus` does,
        which includes being undecided. With ``ATIF_SQL_LANCE_URI`` one store
        serves every corpus, and this is :meth:`for_corpus`.
        """
        if self.lance_uri is not None or not corpus_roots:
            return self.for_corpus(corpus_roots[0]) if corpus_roots else self
        votes = [
            (paid, fp32)
            for paid, fp32, q4 in (self._layout_stores(root) for root in corpus_roots)
            if paid or fp32 or q4
        ]
        if len(votes) == 1:
            paid, fp32 = votes[0]
            return self._decided(paid_stores=paid, fp32_store=fp32)
        agreed = {paid for paid, _ in votes}
        unanimous = next(iter(agreed)) if len(agreed) == 1 else ()
        local = [fp32 for paid, fp32 in votes if len(paid) != 1]
        return self._decided(
            paid_stores=unanimous if len(unanimous) == 1 else (),
            fp32_store=bool(local) and all(local),
        )

    def stores_with_vectors(self, corpus_root: Path) -> list[str]:
        """The per-corpus stores under ``corpus_root`` that hold vectors, by :data:`STORE_DIRNAME` key."""
        return [
            key
            for key, dirname in STORE_DIRNAME.items()
            if store_holds_vectors(corpus_root / dirname)
        ]

    def _decided(self, *, paid_stores: tuple[Provider, ...], fp32_store: bool) -> Self:
        """These settings with what the environment left unset decided from the stores."""
        explicit = self.model_dump(exclude_unset=True)
        if "embed_provider" in explicit and "gemma_variant" in explicit:
            return self
        provider, variant = choose_provider(
            provider=explicit.get("embed_provider"),
            variant=explicit.get("gemma_variant"),
            paid_stores=paid_stores,
            fp32_store=fp32_store,
        )
        return self.model_validate(
            {**explicit, "embed_provider": provider, "gemma_variant": variant}
        )

    @staticmethod
    def _layout_stores(corpus_root: Path) -> tuple[tuple[Provider, ...], bool, bool]:
        """``(paid providers, local fp32, local q4)``: which per-corpus stores hold vectors."""
        return (
            tuple(
                name
                for name in PAID_PROVIDERS
                if store_holds_vectors(corpus_root / PROVIDERS[name].store_dirname)
            ),
            store_holds_vectors(corpus_root / VARIANT_STORE_DIRNAME["fp32"]),
            store_holds_vectors(corpus_root / VARIANT_STORE_DIRNAME["q4"]),
        )

    def _stores_present(
        self, corpus_root: Path, *, install_extension: bool
    ) -> tuple[tuple[Provider, ...], bool]:
        """``(the paid providers with a store, a local full precision store)`` for ``corpus_root``."""
        explicit = self.model_fields_set
        named = "embed_provider" in explicit
        if named and ("gemma_variant" in explicit or self.embed_provider != "gemma"):
            return ((), False)
        if self.lance_uri is None:
            paid, fp32, _ = self._layout_stores(corpus_root)
            return (paid, fp32)
        stamp = self._named_store_stamp(
            self.lance_uri, install_extension=install_extension, provider_named=named
        )
        if stamp is None:
            return ((), False)
        variant = self._local_variant_of(stamp)
        if variant is not None or named:
            return ((), variant == "fp32")
        provider = provider_of_stamp(stamp)
        if provider is None:
            msg = (
                f"ATIF_SQL_LANCE_URI names a store at {self.lance_uri} whose vectors are "
                f"stamped {stamp!r}, a model no embedding provider writes, so the embedding "
                "provider can't be decided from it"
            )
            hint = (
                "name the provider that wrote it with ATIF_SQL_EMBED_PROVIDER, and its model "
                f"with ATIF_SQL_EMBED_MODEL_ID when it is not the provider's own: {cost_note()}"
            )
            raise EmbeddingProviderUndecided(msg, hint=hint, store=self.lance_uri)
        return ((provider,), False)

    def _named_store_stamp(
        self, store: Path, *, install_extension: bool, provider_named: bool
    ) -> str | None:
        """The model recorded in the store ``ATIF_SQL_LANCE_URI`` names; ``None`` with no vectors."""
        if not store_holds_vectors(store):
            return None
        from atif_embed.infrastructure.lance_store import table_identity

        try:
            identity = table_identity(store, install_extension=install_extension)
        except DomainError as exc:
            if provider_named:
                # The provider is named, so only the local variant is open. Both
                # variants are free, and the guard checks the stamp once it can
                # be read, so the smaller one stands in.
                return None
            msg = (
                f"ATIF_SQL_LANCE_URI names a store at {store} that holds vectors, "
                f"and the model that wrote them can't be read ({exc}), so the embedding "
                "provider can't be decided from it"
            )
            hint = (
                "run `atif-sql embed --install-extension` so the store can be read, or name "
                f"the provider that wrote it with ATIF_SQL_EMBED_PROVIDER: {cost_note()}"
            )
            raise EmbeddingProviderUndecided(msg, hint=hint, store=store) from exc
        return None if identity is None else identity[0]

    def _stamp_base(self) -> str:
        """The name local stamps start with: the model's, or another repository's own."""
        return GEMMA_SPACE if self.gemma_model_id == GEMMA_ONNX_REPO else self.gemma_model_id

    def _local_variant_of(self, stamp: str) -> str | None:
        """The local variant a stored stamp names at any revision, or ``None`` for another model."""
        base = self._stamp_base()
        if stamp == base or stamp.startswith(f"{base}@"):
            return "fp32"
        if stamp.startswith(f"{base}{_VARIANT_STAMP_SUFFIX['q4']}"):
            return "q4"
        return None

    def _gemma_stamp(self, variant: str) -> str:
        """The model stamp the local provider writes under ``variant``.

        The stamp names the model, the variant and the revision of the files,
        so the ``(model, dim)`` guard refuses vectors from another variant or
        another revision: a re-export under the same repository name can be
        another space. The pinned repository exports
        ``google/embeddinggemma-2``; another repository is stamped under its
        own name, since nothing here knows whose space its files write. One
        stamp carries no revision: ``fp32`` at
        :data:`GEMMA_PARITY_REVISION`, which is the stamp of the stores it
        was shown to extend.
        """
        base = self._stamp_base()
        if (
            variant == "fp32"
            and base == GEMMA_SPACE
            and self.gemma_revision == GEMMA_PARITY_REVISION
        ):
            return base
        revision = self.gemma_revision[:_STAMP_REVISION_CHARS]
        return f"{base}{_VARIANT_STAMP_SUFFIX[variant]}@{revision}"

    @property
    def provider_spec(self) -> ProviderSpec:
        """The selected provider's row of the table."""
        return PROVIDERS[self.embed_provider]

    @property
    def embedding_dim(self) -> int:
        """The vector width the selected provider writes and queries."""
        problem = _width_problem(self.embed_provider, self.output_dimension)
        if problem is not None:
            raise ValueError(problem)
        if self.output_dimension is None:
            return self.provider_spec.default_width
        return int(self.output_dimension)

    @property
    def embed_model(self) -> str:
        """The model a paid provider is asked for: ``ATIF_SQL_EMBED_MODEL_ID``, or the provider's own."""
        return self.embed_model_id or self.provider_spec.default_model

    @property
    def active_model_id(self) -> str:
        """The model identity the selected provider stamps on every row."""
        spec = self.provider_spec
        if spec.kind == "local":
            return self._gemma_stamp(self.gemma_variant)
        return spec.stamp(self.embed_model)

    @property
    def active_batch_size(self) -> int:
        """Texts per provider call: one request to a paid provider, or one local forward pass.

        A paid provider takes its row's ``batch_size``, which is the most it
        accepts in one request; ``ATIF_SQL_BATCH_SIZE`` lowers that and never
        raises it.
        """
        spec = self.provider_spec
        if spec.kind == "local":
            return self.gemma_batch_size
        if "batch_size" in self.model_fields_set:
            return min(self.batch_size, spec.batch_size)
        return spec.batch_size

    @property
    def active_concurrency(self) -> int:
        """Batches in flight at once; the local model runs one at a time."""
        spec = self.provider_spec
        if spec.kind == "local" or "embed_concurrency" not in self.model_fields_set:
            return spec.concurrency
        return self.embed_concurrency

    @property
    def max_tokens(self) -> int:
        """The most tokens of one text the local model reads under the selected variant."""
        if self.gemma_max_tokens is not None:
            return self.gemma_max_tokens
        return VARIANT_MAX_TOKENS[self.gemma_variant]

    @property
    def gemma_model_path(self) -> Path:
        """The directory holding the pinned revision's files: tokenizer and ``onnx/``."""
        return self.gemma_model_dir / self.gemma_model_id.replace("/", "--") / self.gemma_revision

    def resolve_lance_uri(self, corpus_root: Path) -> Path:
        """Effective Lance dataset directory for ``corpus_root``."""
        if self.lance_uri is not None:
            return self.lance_uri
        spec = self.provider_spec
        if spec.kind == "local":
            return corpus_root / VARIANT_STORE_DIRNAME[self.gemma_variant]
        return corpus_root / spec.store_dirname

    def expected_embedding_identity(self) -> tuple[str, int]:
        """Return ``(model_id, dim)`` without building the embedder.

        Dependency-free identity for the fail-loud store guard: callers that
        only need to BIND the store (e.g. the search path) can enforce the
        provider stamp without importing boto3, ONNX Runtime or pydantic-ai.
        """
        return (self.active_model_id, self.embedding_dim)


__all__ = [
    "GEMMA_ONNX_REPO",
    "GEMMA_ONNX_REVISION",
    "GEMMA_PARITY_REVISION",
    "GEMMA_SPACE",
    "STORE_DATASET_DIR",
    "STORE_DIRNAME",
    "VARIANT_MAX_TOKENS",
    "EmbedSettings",
    "store_holds_vectors",
]

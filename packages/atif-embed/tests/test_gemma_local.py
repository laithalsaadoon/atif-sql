# SPDX-License-Identifier: Apache-2.0

"""EmbeddingGemma 2 on this machine, without the model, the network, or ONNX Runtime.

The encode side runs against a fake tokenizer and a fake ONNX session that
take and return real numpy arrays, so these tests check what the adapter
feeds the graph (prompt, ids, padding, mask, the zero-row feature inputs) and
what it does with the answer (width, normalization, order). The adapter's
real loader is driven through fake ``onnxruntime``, ``tokenizers`` and
``huggingface_hub`` modules placed in ``sys.modules``, so those tests check
what it ASKS the libraries for (the pinned revision, the variant's files, a
plain directory, threads, providers) whether or not the ``local`` extra is
installed. ``test_gemma_parity.py`` is the one test that runs the real model.
"""

from __future__ import annotations

import asyncio
import importlib.machinery
import math
import os
import subprocess
import sys
import types
from pathlib import Path
from typing import Any, override

import numpy as np
import pytest
from embed_fixtures import EXPECTED_EMBEDDABLE_UUIDS, FakeEmbedder, fixture_text_rows
from loguru import logger

from atif_embed.application.embed import embed_query, run_backfill
from atif_embed.domain.errors import (
    EmbeddingProviderMismatch,
    EmbeddingProviderNotInstalled,
    EmbeddingProviderUnavailable,
    EmbeddingResponseInvalid,
)
from atif_embed.domain.ports import EmbeddingProvider
from atif_embed.infrastructure import gemma_local
from atif_embed.infrastructure.cohere_bedrock import CohereBedrockEmbedder
from atif_embed.infrastructure.gemma_local import (
    BATCH_TOKEN_BUDGET,
    DOCUMENT_PROMPT,
    INSTALL_HINT,
    LOCAL_MODULES,
    MAX_TOKENS,
    QUERY_PROMPT,
    SENTENCE_OUTPUT,
    TOKENIZER_FILE,
    VARIANT_FILES,
    EmbeddingGemmaLocalEmbedder,
    LoadedModel,
    ensure_local_extra,
    ensure_model_files,
    load_onnx_model,
    missing_local_modules,
    model_files,
    pick_providers,
    plan_batches,
)
from atif_embed.infrastructure.lance_store import DATASET_DIR, LanceVectorStore
from atif_embed.infrastructure.providers import (
    HYBRID_SIM_FLOORS,
    build_embedder,
    ensure_provider_installed,
    hybrid_sim_floor,
)
from atif_embed.infrastructure.settings import (
    GEMMA_ONNX_REPO,
    GEMMA_ONNX_REVISION,
    GEMMA_PARITY_REVISION,
    STORE_DATASET_DIR,
    VARIANT_MAX_TOKENS,
    EmbedSettings,
)

#: The stamp of the full precision space: the model's own name, which is what
#: a store written through PyTorch carries.
GEMMA_MODEL = "google/embeddinggemma-2"
GEMMA_Q4_MODEL = "google/embeddinggemma-2:q4@daa72c51"
COHERE_MODEL = "global.cohere.embed-v4:0"

#: The fake tokenizer's ids: a start and an end token around one id per character.
BOS, EOS, PAD = 2, 1, 0
NATIVE_DIM = 768


def _settings(**overrides: Any) -> EmbedSettings:
    """Gemma settings that ignore the developer's own environment and .env."""
    values: dict[str, Any] = {"embed_provider": "gemma", "lance_uri": None, **overrides}
    return EmbedSettings(_env_file=None, **values)  # pyright: ignore[reportCallIssue]


class FakeOrtError(Exception):
    """Stands in for ONNX Runtime's own exceptions, which derive from Exception directly."""


class FakeEncoding:
    def __init__(self, ids: list[int]) -> None:
        self.ids = ids


class FakeTokenizer:
    """One id per character between a start and an end token; records what it is given."""

    def __init__(self, *, refuse: str | None = None) -> None:
        self.texts: list[list[str]] = []
        self.truncation: int | None = None
        self.padding_off = False
        self._refuse = refuse

    def encode_batch(self, texts: list[str]) -> list[FakeEncoding]:
        if self._refuse is not None and any(self._refuse in text for text in texts):
            # What tokenizers raises for a lone surrogate.
            msg = "TextEncodeInput must be Union[TextInputSequence, Tuple[InputSequence, InputSequence]]"
            raise TypeError(msg)
        self.texts.append(list(texts))
        return [FakeEncoding([BOS, *(ord(c) + 10 for c in text), EOS]) for text in texts]

    def enable_truncation(self, *, max_length: int) -> None:
        self.truncation = max_length

    def no_padding(self) -> None:
        self.padding_off = True

    def token_to_id(self, token: str) -> int | None:
        return PAD if token == "<pad>" else None


class FakeInput:
    def __init__(self, name: str, shape: list[Any]) -> None:
        self.name = name
        self.shape = shape


def _ids_of(text: str, prompt: str = DOCUMENT_PROMPT) -> list[int]:
    return [BOS, *(ord(c) + 10 for c in prompt + text), EOS]


def _row_vector(ids: list[int]) -> np.ndarray:
    """A unit vector of the native width that depends on every id of one text."""
    seed = sum((i + 1) * token for i, token in enumerate(ids)) or 1
    raw = np.array(
        [((seed * (i + 1)) % 97) / 97.0 + 0.01 for i in range(NATIVE_DIM)], dtype=np.float32
    )
    return raw / np.linalg.norm(raw)


class FakeSession:
    """Records every feed; each row's vector depends on its unpadded ids only.

    ``fail_on`` makes a pass holding that id row raise as ONNX Runtime
    would; ``nan_on`` returns a NaN vector for that row. ``width`` and
    ``drop_rows`` return an array of another shape than the adapter asked for.
    """

    def __init__(
        self,
        *,
        fail_on: list[int] | None = None,
        nan_on: list[int] | None = None,
        width: int = NATIVE_DIM,
        drop_rows: int = 0,
    ) -> None:
        self.feeds: list[dict[str, np.ndarray]] = []
        self.outputs: list[list[str]] = []
        self._fail_on = fail_on
        self._nan_on = nan_on
        self._width = width
        self._drop_rows = drop_rows

    def get_inputs(self) -> list[FakeInput]:
        return [
            FakeInput("input_ids", ["batch_size", "sequence_length"]),
            FakeInput("attention_mask", ["batch_size", "sequence_length"]),
            FakeInput("image_features", ["num_image_tokens", 512]),
            FakeInput("video_features", ["num_video_tokens", 512]),
            FakeInput("audio_features", ["num_audio_tokens", 512]),
        ]

    def get_outputs(self) -> list[FakeInput]:
        return [FakeInput("last_hidden_state", []), FakeInput(SENTENCE_OUTPUT, [])]

    def rows(self) -> list[list[list[int]]]:
        """Each pass's id rows with the padding taken off, in feed order."""
        return [
            [
                [int(t) for t, keep in zip(ids, mask, strict=True) if keep]
                for ids, mask in zip(feed["input_ids"], feed["attention_mask"], strict=True)
            ]
            for feed in self.feeds
        ]

    def run(self, outputs: list[str], feed: dict[str, np.ndarray]) -> list[np.ndarray]:
        self.outputs.append(list(outputs))
        self.feeds.append(feed)
        rows = self.rows()[-1]
        if self._fail_on is not None and self._fail_on in rows:
            msg = "[ONNXRuntimeError] : 6 : RUNTIME_EXCEPTION : failed to allocate"
            raise FakeOrtError(msg)
        out = np.stack(
            [
                np.full(NATIVE_DIM, np.nan, dtype=np.float32)
                if row == self._nan_on
                else _row_vector(row)
                for row in rows
            ]
        )
        return [out[: len(rows) - self._drop_rows, : self._width]]


def _model(session: FakeSession, tokenizer: FakeTokenizer | None = None) -> LoadedModel:
    return LoadedModel(
        tokenizer=tokenizer or FakeTokenizer(),
        session=session,
        pad_id=PAD,
        extra_inputs=(
            ("image_features", (0, 512)),
            ("video_features", (0, 512)),
            ("audio_features", (0, 512)),
        ),
        errors=(RuntimeError, ValueError, OSError, FakeOrtError),
        np=np,
    )


def _embedder(
    session: FakeSession, **overrides: Any
) -> tuple[EmbeddingGemmaLocalEmbedder, FakeTokenizer, list[EmbedSettings]]:
    """An embedder whose loader hands back a fake model and counts the loads."""
    loads: list[EmbedSettings] = []
    tokenizer = FakeTokenizer()

    def factory(settings: EmbedSettings) -> LoadedModel:
        loads.append(settings)
        return _model(session, tokenizer)

    embedder = EmbeddingGemmaLocalEmbedder(_settings(**overrides), model_factory=factory)
    return embedder, tokenizer, loads


class TestSettings:
    def test_with_nothing_set_the_local_provider_and_its_small_variant(self) -> None:
        settings = EmbedSettings(_env_file=None)  # pyright: ignore[reportCallIssue]
        assert (settings.embed_provider, settings.gemma_variant) == ("gemma", "q4")
        assert settings.expected_embedding_identity() == (GEMMA_Q4_MODEL, 768)
        assert settings.resolve_lance_uri(Path("/c")) == Path("/c/embeddings_lance_gemma_q4")
        assert (settings.active_batch_size, settings.active_concurrency) == (32, 1)

    def test_fp32_keeps_the_stamp_and_the_directory_of_existing_local_stores(self) -> None:
        settings = _settings(gemma_variant="fp32")
        assert settings.expected_embedding_identity() == (GEMMA_MODEL, 768)
        assert settings.resolve_lance_uri(Path("/c")) == Path("/c/embeddings_lance_gemma")

    def test_the_two_variants_never_share_a_stamp_or_a_directory(self) -> None:
        fp32, q4 = _settings(gemma_variant="fp32"), _settings(gemma_variant="q4")
        assert fp32.active_model_id != q4.active_model_id
        assert fp32.resolve_lance_uri(Path("/c")) != q4.resolve_lance_uri(Path("/c"))

    def test_cohere_keeps_its_identity_and_store(self) -> None:
        settings = _settings(embed_provider="cohere")
        assert settings.expected_embedding_identity() == (COHERE_MODEL, 1024)
        assert settings.resolve_lance_uri(Path("/c")) == Path("/c/embeddings_lance")
        assert (settings.active_batch_size, settings.active_concurrency) == (96, 8)

    def test_the_onnx_export_is_pinned(self) -> None:
        settings = _settings()
        assert settings.gemma_model_id == GEMMA_ONNX_REPO == "onnx-community/embeddinggemma-2-ONNX"
        assert settings.gemma_revision == GEMMA_ONNX_REVISION
        assert len(GEMMA_ONNX_REVISION) == 40
        assert int(GEMMA_ONNX_REVISION, 16) >= 0

    def test_model_files_live_under_a_directory_per_repository_and_revision(
        self, tmp_path: Path
    ) -> None:
        settings = _settings(gemma_model_dir=tmp_path)
        assert settings.gemma_model_path == (
            tmp_path / "onnx-community--embeddinggemma-2-ONNX" / GEMMA_ONNX_REVISION
        )
        assert _settings().gemma_model_dir == Path.home() / ".atif-sql" / "models"

    def test_another_repository_is_stamped_under_its_own_name(self) -> None:
        """Nothing says whose space a different export writes, so it never claims Google's."""
        settings = _settings(gemma_model_id="someone/their-export", gemma_variant="fp32")
        assert settings.active_model_id == "someone/their-export@daa72c51"
        assert _settings(gemma_model_id="someone/their-export").active_model_id == (
            "someone/their-export:q4@daa72c51"
        )

    def test_a_stamp_carries_the_revision_so_the_guard_sees_a_pin_move(self) -> None:
        """A re-export under one repository name can be another space."""
        other = "0123456789abcdef0123456789abcdef01234567"
        assert _settings(gemma_revision=other).active_model_id == (
            "google/embeddinggemma-2:q4@01234567"
        )
        assert _settings(gemma_revision=other, gemma_variant="fp32").active_model_id == (
            "google/embeddinggemma-2@01234567"
        )

    def test_only_the_revision_checked_against_pytorch_writes_the_bare_stamp(self) -> None:
        """Stores written through PyTorch record no revision; parity is their identity."""
        assert GEMMA_PARITY_REVISION == GEMMA_ONNX_REVISION
        assert _settings(gemma_variant="fp32").active_model_id == GEMMA_MODEL
        assert "@" not in GEMMA_MODEL

    def test_each_variant_has_its_own_token_cap(self) -> None:
        assert VARIANT_MAX_TOKENS == {"fp32": 8192, "q4": 2048}
        assert _settings().max_tokens == 2048
        assert _settings(gemma_variant="fp32").max_tokens == 8192
        assert _settings(gemma_max_tokens=512).max_tokens == 512
        assert _settings(gemma_variant="fp32", gemma_max_tokens=512).max_tokens == 512

    def test_lance_uri_overrides_either_provider(self, tmp_path: Path) -> None:
        assert _settings(lance_uri=tmp_path).resolve_lance_uri(Path("/c")) == tmp_path

    @pytest.mark.parametrize("dim", [768, 512, 256, 128])
    def test_gemma_takes_its_matryoshka_widths(self, dim: int) -> None:
        assert _settings(output_dimension=dim).embedding_dim == dim

    @pytest.mark.parametrize(("provider", "dim"), [("gemma", 1024), ("cohere", 768)])
    def test_a_width_the_provider_cannot_emit_is_refused(self, provider: str, dim: int) -> None:
        with pytest.raises(ValueError, match="is not a width"):
            _settings(embed_provider=provider, output_dimension=dim)

    def test_a_width_is_not_judged_before_the_provider_is_known(self) -> None:
        """1536 is Cohere's; with no provider named it waits for the corpus to decide."""
        settings = EmbedSettings(_env_file=None, output_dimension=1536)  # pyright: ignore[reportCallIssue]
        with pytest.raises(ValueError, match="is not a width the gemma provider emits"):
            _ = settings.embedding_dim

    def test_provider_variant_and_width_read_from_the_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An environment variable is a string; the width must still parse from one."""
        monkeypatch.setenv("ATIF_SQL_EMBED_PROVIDER", "gemma")
        monkeypatch.setenv("ATIF_SQL_GEMMA_VARIANT", "fp32")
        monkeypatch.setenv("ATIF_SQL_OUTPUT_DIMENSION", "256")
        monkeypatch.setenv("ATIF_SQL_GEMMA_THREADS", "2")
        settings = EmbedSettings(_env_file=None)  # pyright: ignore[reportCallIssue]
        assert settings.expected_embedding_identity() == (GEMMA_MODEL, 256)
        assert settings.gemma_threads == 2
        monkeypatch.setenv("ATIF_SQL_EMBED_PROVIDER", "cohere")
        monkeypatch.setenv("ATIF_SQL_OUTPUT_DIMENSION", "512")
        cohere = EmbedSettings(_env_file=None)  # pyright: ignore[reportCallIssue]
        assert cohere.expected_embedding_identity() == (COHERE_MODEL, 512)

    @pytest.mark.parametrize(
        ("variable", "value"),
        [
            ("ATIF_SQL_GEMMA_VARIANT", "q8"),
            ("ATIF_SQL_GEMMA_DEVICE", "metal"),
            ("ATIF_SQL_GEMMA_THREADS", "0"),
            ("ATIF_SQL_GEMMA_MAX_TOKENS", "8193"),
            ("ATIF_SQL_GEMMA_MAX_TOKENS", "0"),
        ],
    )
    def test_a_value_the_adapter_cannot_run_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, variable: str, value: str
    ) -> None:
        monkeypatch.setenv(variable, value)
        with pytest.raises(ValueError):
            EmbedSettings(_env_file=None)  # pyright: ignore[reportCallIssue]

    def test_the_dataset_directory_is_the_one_the_store_writes(self) -> None:
        assert STORE_DATASET_DIR == DATASET_DIR


class TestBuildEmbedder:
    def test_dispatches_on_the_provider(self) -> None:
        assert isinstance(build_embedder(_settings()), EmbeddingGemmaLocalEmbedder)
        assert isinstance(build_embedder(_settings(embed_provider="cohere")), CohereBedrockEmbedder)

    def test_gemma_embedder_satisfies_the_port_and_loads_nothing(self) -> None:
        loads: list[EmbedSettings] = []

        def factory(settings: EmbedSettings) -> LoadedModel:
            loads.append(settings)
            return _model(FakeSession())

        provider: EmbeddingProvider = EmbeddingGemmaLocalEmbedder(
            _settings(gemma_variant="fp32"), model_factory=factory
        )
        assert (provider.model_id, provider.dimension) == (GEMMA_MODEL, 768)
        for member in ("model_id", "dimension", "embed_documents", "embed_query"):
            assert hasattr(provider, member)
        assert loads == []

    def test_the_default_factory_is_the_real_loader(self) -> None:
        embedder = EmbeddingGemmaLocalEmbedder(_settings())
        assert embedder._factory is gemma_local.load_onnx_model


class TestEncode:
    def test_documents_go_in_under_the_document_prompt_untouched(self) -> None:
        session = FakeSession()
        embedder, tokenizer, loads = _embedder(session)
        texts = ["alpha text", "  spaces and a newline stay  \n"]
        vectors = asyncio.run(embedder.embed_documents(texts))

        assert len(loads) == 1
        assert DOCUMENT_PROMPT == "title: none | text: "
        assert tokenizer.texts == [[DOCUMENT_PROMPT + t for t in texts]]
        assert session.outputs == [[SENTENCE_OUTPUT]]
        assert all(v is not None and len(v) == 768 for v in vectors)

    def test_query_goes_in_under_the_search_prompt(self) -> None:
        session = FakeSession()
        embedder, tokenizer, _ = _embedder(session, output_dimension=256)
        vector = embedder.embed_query("where is the flaky test")
        assert QUERY_PROMPT == "task: search result | query: "
        assert tokenizer.texts == [[QUERY_PROMPT + "where is the flaky test"]]
        assert len(vector) == 256
        assert math.isclose(sum(x * x for x in vector), 1.0, rel_tol=1e-5)

    def test_query_and_document_of_one_text_differ(self) -> None:
        """A missing prompt would make the two sides one vector."""
        embedder, _, _ = _embedder(FakeSession())
        doc = asyncio.run(embedder.embed_documents(["same words"]))[0]
        assert doc != embedder.embed_query("same words")

    def test_the_feed_is_int64_ids_right_padded_under_a_mask(self) -> None:
        session = FakeSession()
        embedder, _, _ = _embedder(session)
        asyncio.run(embedder.embed_documents(["abcdef", "ab"]))

        (feed,) = session.feeds
        short, long = _ids_of("ab"), _ids_of("abcdef")
        assert feed["input_ids"].dtype == np.int64
        assert feed["attention_mask"].dtype == np.int64
        assert feed["input_ids"].shape == feed["attention_mask"].shape == (2, len(long))
        assert feed["input_ids"].tolist() == [short + [PAD] * (len(long) - len(short)), long]
        assert feed["attention_mask"].tolist() == [
            [1] * len(short) + [0] * (len(long) - len(short)),
            [1] * len(long),
        ]

    def test_the_image_video_and_audio_inputs_are_fed_zero_rows(self) -> None:
        session = FakeSession()
        embedder, _, _ = _embedder(session)
        embedder.embed_query("text only")
        (feed,) = session.feeds
        assert set(feed) == {
            "input_ids",
            "attention_mask",
            "image_features",
            "video_features",
            "audio_features",
        }
        for name in ("image_features", "video_features", "audio_features"):
            assert feed[name].shape == (0, 512)
            assert feed[name].dtype == np.float32

    @pytest.mark.parametrize("dim", [768, 512, 256, 128])
    def test_a_vector_is_the_head_of_the_native_one_renormalized(self, dim: int) -> None:
        embedder, _, _ = _embedder(FakeSession(), output_dimension=dim)
        (vector,) = asyncio.run(embedder.embed_documents(["matryoshka"]))
        assert vector is not None
        head = _row_vector(_ids_of("matryoshka"))[:dim]
        expected = head / np.linalg.norm(head)
        assert np.allclose(np.array(vector), expected, atol=1e-6)
        assert math.isclose(sum(x * x for x in vector), 1.0, rel_tol=1e-5)

    def test_the_model_loads_once_across_calls(self) -> None:
        embedder, _, loads = _embedder(FakeSession())
        asyncio.run(embedder.embed_documents(["one"]))
        asyncio.run(embedder.embed_documents(["two"]))
        embedder.embed_query("three")
        assert len(loads) == 1

    def test_batches_shortest_first_and_answers_in_input_order(self) -> None:
        session = FakeSession()
        embedder, _, _ = _embedder(session, gemma_batch_size=2)
        texts = ["cccccc", "a", "bbbb", "dd"]
        vectors = asyncio.run(embedder.embed_documents(texts))

        assert session.rows() == [
            [_ids_of("a"), _ids_of("dd")],
            [_ids_of("bbbb"), _ids_of("cccccc")],
        ]
        alone = [asyncio.run(_embedder(FakeSession())[0].embed_documents([t])) for t in texts]
        assert vectors == [a[0] for a in alone]

    def test_a_long_text_never_pads_a_whole_batch(self) -> None:
        """A pass holds its text count times its longest text, in tokens."""
        full = BATCH_TOKEN_BUDGET
        lengths = [100] * 40 + [full, full // 2, full // 2, full * 3]
        batches = plan_batches(lengths, max_texts=32)
        assert sorted(i for b in batches for i in b) == list(range(len(lengths)))
        for batch in batches:
            longest = max(lengths[i] for i in batch)
            assert len(batch) <= 32
            assert len(batch) == 1 or len(batch) * longest <= BATCH_TOKEN_BUDGET
        assert [len(b) for b in batches] == [32, 8, 2, 1, 1]
        assert BATCH_TOKEN_BUDGET == MAX_TOKENS == 8192

    def test_long_texts_go_alone_through_the_session(self) -> None:
        session = FakeSession()
        embedder, _, _ = _embedder(session)
        long_text = "x" * BATCH_TOKEN_BUDGET
        asyncio.run(
            embedder.embed_documents([long_text, "short one", "short two", long_text + "y"])
        )
        assert [len(rows) for rows in session.rows()] == [2, 1, 1]

    def test_a_failing_batch_leaves_none_slots_and_keeps_the_rest(self) -> None:
        session = FakeSession(fail_on=_ids_of("bbbb"))
        embedder, _, _ = _embedder(session, gemma_batch_size=2)
        vectors = asyncio.run(embedder.embed_documents(["cccccc", "a", "bbbb", "dd"]))
        assert vectors[1] is not None
        assert vectors[3] is not None
        assert vectors[0] is None
        assert vectors[2] is None

    def test_a_non_finite_vector_is_dropped_not_stored(self) -> None:
        embedder, _, _ = _embedder(FakeSession(nan_on=_ids_of("bad")))
        vectors = asyncio.run(embedder.embed_documents(["good text", "bad"]))
        assert vectors[0] is not None
        assert vectors[1] is None

    @pytest.mark.parametrize("session", [FakeSession(width=64), FakeSession(drop_rows=1)])
    def test_an_answer_of_the_wrong_shape_is_refused(self, session: FakeSession) -> None:
        embedder, _, _ = _embedder(session)
        assert asyncio.run(embedder.embed_documents(["one text"])) == [None]
        with pytest.raises(EmbeddingResponseInvalid, match="shape"):
            embedder.embed_query("one text")

    def test_a_non_finite_query_vector_raises(self) -> None:
        embedder, _, _ = _embedder(FakeSession(nan_on=_ids_of("bad", QUERY_PROMPT)))
        with pytest.raises(EmbeddingResponseInvalid):
            embedder.embed_query("bad")

    def test_a_failing_query_is_a_domain_error(self) -> None:
        embedder, _, _ = _embedder(FakeSession(fail_on=_ids_of("q", QUERY_PROMPT)))
        with pytest.raises(EmbeddingProviderUnavailable, match="failed to allocate"):
            embedder.embed_query("q")

    def test_a_text_the_tokenizer_refuses_costs_its_own_slot_only(self) -> None:
        session = FakeSession()
        tokenizer = FakeTokenizer(refuse="\ud83d")

        def factory(_settings: EmbedSettings) -> LoadedModel:
            return _model(session, tokenizer)

        embedder = EmbeddingGemmaLocalEmbedder(_settings(), model_factory=factory)
        vectors = asyncio.run(
            embedder.embed_documents(["fine text", "lone \ud83d surrogate", "ok"])
        )
        assert vectors[0] is not None
        assert vectors[1] is None
        assert vectors[2] is not None
        with pytest.raises(EmbeddingProviderUnavailable, match="tokenizer refused"):
            embedder.embed_query("lone \ud83d surrogate")

    def test_texts_cut_at_the_token_cap_are_reported(self) -> None:
        lines: list[str] = []
        sink = logger.add(lambda message: lines.append(str(message)), level="WARNING")
        try:
            embedder, _, _ = _embedder(FakeSession(), gemma_max_tokens=40)
            asyncio.run(embedder.embed_documents(["short", "x" * 40]))
        finally:
            logger.remove(sink)
        assert any("1 of 2 texts reached the 40-token cap" in line for line in lines)

    def test_no_texts_loads_no_model(self) -> None:
        embedder, _, loads = _embedder(FakeSession())
        assert asyncio.run(embedder.embed_documents([])) == []
        assert loads == []


def _module(name: str, **members: Any) -> types.ModuleType:
    """A stand-in module that ``importlib`` treats as installed."""
    module = types.ModuleType(name)
    module.__spec__ = importlib.machinery.ModuleSpec(name, None)
    for key, value in members.items():
        setattr(module, key, value)
    return module


class _SessionOptions:
    intra_op_num_threads = 0
    inter_op_num_threads = 0
    log_severity_level = 2


@pytest.fixture
def libraries(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Fake ``onnxruntime``, ``tokenizers`` and ``huggingface_hub``, recording what is asked.

    ``snapshot_download`` writes the files it was asked for into ``local_dir``
    as plain files, the way the real one does with that argument.
    """
    calls: dict[str, Any] = {
        "downloads": [],
        "sessions": [],
        "tokenizer_files": [],
        "tokenizer": FakeTokenizer(),
        "available": ["AzureExecutionProvider", "CPUExecutionProvider"],
        "preloads": 0,
    }

    def snapshot_download(**kwargs: Any) -> str:
        calls["downloads"].append(kwargs)
        root = Path(kwargs["local_dir"])
        for name in kwargs["allow_patterns"]:
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_bytes(b"x")
        return str(root)

    def inference_session(path: str, **kwargs: Any) -> FakeSession:
        calls["sessions"].append({"path": path, **kwargs})
        return FakeSession()

    def from_file(path: str) -> Any:
        calls["tokenizer_files"].append(path)
        return calls["tokenizer"]

    def preload_dlls() -> None:
        calls["preloads"] += 1

    state = types.SimpleNamespace(Fail=FakeOrtError, NotAnError=int, version="1")
    monkeypatch.setitem(
        sys.modules,
        "onnxruntime",
        _module(
            "onnxruntime",
            SessionOptions=_SessionOptions,
            InferenceSession=inference_session,
            get_available_providers=lambda: list(calls["available"]),
            preload_dlls=preload_dlls,
            capi=types.SimpleNamespace(onnxruntime_pybind11_state=state),
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "tokenizers",
        _module("tokenizers", Tokenizer=types.SimpleNamespace(from_file=from_file)),
    )
    monkeypatch.setitem(
        sys.modules,
        "huggingface_hub",
        _module("huggingface_hub", snapshot_download=snapshot_download),
    )
    return calls


class TestLoader:
    def test_downloads_the_q4_files_at_the_pinned_revision_into_a_plain_directory(
        self, libraries: dict[str, Any], tmp_path: Path
    ) -> None:
        settings = _settings(gemma_model_dir=tmp_path)
        model = load_onnx_model(settings)

        (download,) = libraries["downloads"]
        assert download == {
            "repo_id": GEMMA_ONNX_REPO,
            "revision": GEMMA_ONNX_REVISION,
            "allow_patterns": ["tokenizer.json", "onnx/model_q4.onnx", "onnx/model_q4.onnx_data"],
            "local_dir": str(settings.gemma_model_path),
        }
        (session,) = libraries["sessions"]
        graph = Path(session["path"])
        assert graph == settings.gemma_model_path / "onnx" / "model_q4.onnx"
        # The weights file sits beside the graph as a real file: a symlink out of
        # the directory is what onnxruntime-gpu refuses.
        for name in ("onnx/model_q4.onnx", "onnx/model_q4.onnx_data", "tokenizer.json"):
            path = settings.gemma_model_path / name
            assert path.is_file()
            assert not path.is_symlink()
            assert path.resolve().is_relative_to(settings.gemma_model_path.resolve())
        assert libraries["tokenizer_files"] == [str(settings.gemma_model_path / "tokenizer.json")]
        assert model.pad_id == PAD
        assert model.np is np

    def test_fp32_loads_the_full_precision_graph(
        self, libraries: dict[str, Any], tmp_path: Path
    ) -> None:
        settings = _settings(gemma_model_dir=tmp_path, gemma_variant="fp32")
        load_onnx_model(settings)
        assert libraries["downloads"][0]["allow_patterns"] == [
            "tokenizer.json",
            "onnx/model.onnx",
            "onnx/model.onnx_data",
        ]
        assert libraries["sessions"][0]["path"] == str(
            settings.gemma_model_path / "onnx" / "model.onnx"
        )

    def test_files_already_in_place_are_loaded_without_asking_the_hub(
        self, libraries: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings = _settings(gemma_model_dir=tmp_path)
        load_onnx_model(settings)
        # The second load must not even import the hub client.
        monkeypatch.setitem(sys.modules, "huggingface_hub", None)
        load_onnx_model(settings)
        assert len(libraries["downloads"]) == 1
        assert len(libraries["sessions"]) == 2

    def test_the_other_variant_downloads_only_its_own_graph(
        self, libraries: dict[str, Any], tmp_path: Path
    ) -> None:
        load_onnx_model(_settings(gemma_model_dir=tmp_path))
        load_onnx_model(_settings(gemma_model_dir=tmp_path, gemma_variant="fp32"))
        assert [d["allow_patterns"][1] for d in libraries["downloads"]] == [
            "onnx/model_q4.onnx",
            "onnx/model.onnx",
        ]

    def test_the_tokenizer_is_capped_at_the_window_and_never_pads(
        self, libraries: dict[str, Any], tmp_path: Path
    ) -> None:
        load_onnx_model(_settings(gemma_model_dir=tmp_path))
        assert libraries["tokenizer"].truncation == 2048
        assert libraries["tokenizer"].padding_off is True
        load_onnx_model(_settings(gemma_model_dir=tmp_path, gemma_variant="fp32"))
        assert libraries["tokenizer"].truncation == MAX_TOKENS == 8192
        load_onnx_model(_settings(gemma_model_dir=tmp_path, gemma_max_tokens=512))
        assert libraries["tokenizer"].truncation == 512

    def test_threads_come_from_the_setting_capped_at_the_machine(
        self, libraries: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(os, "cpu_count", lambda: 8)
        load_onnx_model(_settings(gemma_model_dir=tmp_path))
        load_onnx_model(_settings(gemma_model_dir=tmp_path, gemma_threads=2))
        load_onnx_model(_settings(gemma_model_dir=tmp_path, gemma_threads=64))
        options = [s["sess_options"] for s in libraries["sessions"]]
        assert [o.intra_op_num_threads for o in options] == [4, 2, 8]
        assert {o.inter_op_num_threads for o in options} == {1}

    def test_the_cpu_build_runs_on_the_cpu_provider(
        self, libraries: dict[str, Any], tmp_path: Path
    ) -> None:
        load_onnx_model(_settings(gemma_model_dir=tmp_path))
        assert libraries["sessions"][0]["providers"] == ["CPUExecutionProvider"]
        assert libraries["preloads"] == 0

    @pytest.mark.parametrize(
        ("device", "available", "expected"),
        [
            ("auto", ["CPUExecutionProvider"], ["CPUExecutionProvider"]),
            (
                "auto",
                ["CUDAExecutionProvider", "CPUExecutionProvider"],
                ["CUDAExecutionProvider", "CPUExecutionProvider"],
            ),
            (
                "cuda",
                ["CUDAExecutionProvider", "CPUExecutionProvider"],
                ["CUDAExecutionProvider", "CPUExecutionProvider"],
            ),
            ("cpu", ["CUDAExecutionProvider", "CPUExecutionProvider"], ["CPUExecutionProvider"]),
        ],
    )
    def test_the_provider_follows_the_device_and_the_build(
        self, device: str, available: list[str], expected: list[str]
    ) -> None:
        assert pick_providers(device, available) == expected

    def test_mps_is_accepted_and_runs_on_the_cpu(self) -> None:
        """A Mac that set it for the PyTorch model keeps working; ONNX Runtime has no MPS."""
        assert _settings(gemma_device="mps").gemma_device == "mps"
        assert pick_providers("mps", ["CoreMLExecutionProvider", "CPUExecutionProvider"]) == [
            "CPUExecutionProvider"
        ]

    def test_cuda_by_name_on_a_cpu_build_is_refused(self) -> None:
        with pytest.raises(EmbeddingProviderUnavailable, match="onnxruntime-gpu"):
            pick_providers("cuda", ["CPUExecutionProvider"])

    def test_a_gpu_build_loads_on_cuda_and_preloads_its_libraries(
        self, libraries: dict[str, Any], tmp_path: Path
    ) -> None:
        libraries["available"] = ["CUDAExecutionProvider", "CPUExecutionProvider"]
        load_onnx_model(_settings(gemma_model_dir=tmp_path))
        assert libraries["sessions"][0]["providers"] == [
            "CUDAExecutionProvider",
            "CPUExecutionProvider",
        ]
        assert libraries["preloads"] == 1

    def test_inputs_text_does_not_fill_get_zero_row_shapes(
        self, libraries: dict[str, Any], tmp_path: Path
    ) -> None:
        model = load_onnx_model(_settings(gemma_model_dir=tmp_path))
        assert model.extra_inputs == (
            ("image_features", (0, 512)),
            ("video_features", (0, 512)),
            ("audio_features", (0, 512)),
        )

    def test_a_pass_absorbs_the_runtimes_own_exceptions(
        self, libraries: dict[str, Any], tmp_path: Path
    ) -> None:
        model = load_onnx_model(_settings(gemma_model_dir=tmp_path))
        assert FakeOrtError in model.errors
        assert RuntimeError in model.errors
        assert int not in model.errors

    def test_no_network_is_a_domain_error_that_names_the_directory(
        self, libraries: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def offline(**_kwargs: Any) -> None:
            msg = "Cannot reach https://huggingface.co: offline mode is enabled"
            raise ConnectionError(msg)

        monkeypatch.setattr(sys.modules["huggingface_hub"], "snapshot_download", offline)
        settings = _settings(gemma_model_dir=tmp_path)
        with pytest.raises(EmbeddingProviderUnavailable, match="offline mode") as excinfo:
            load_onnx_model(settings)
        assert str(settings.gemma_model_path) in str(excinfo.value)
        assert libraries["sessions"] == []

    def test_a_revision_without_the_files_is_a_domain_error(
        self, libraries: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def nothing_fetched(**_kwargs: Any) -> str:
            return str(tmp_path)

        monkeypatch.setattr(sys.modules["huggingface_hub"], "snapshot_download", nothing_fetched)
        with pytest.raises(EmbeddingProviderUnavailable, match=r"has no tokenizer\.json"):
            load_onnx_model(_settings(gemma_model_dir=tmp_path))

    def test_a_load_failure_is_a_domain_error(
        self, libraries: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def broken(_path: str, **_kwargs: Any) -> None:
            msg = "[ONNXRuntimeError] : 7 : INVALID_PROTOBUF : Load model failed"
            raise FakeOrtError(msg)

        monkeypatch.setattr(sys.modules["onnxruntime"], "InferenceSession", broken)
        with pytest.raises(EmbeddingProviderUnavailable, match="INVALID_PROTOBUF"):
            load_onnx_model(_settings(gemma_model_dir=tmp_path))

    def test_a_graph_without_the_sentence_output_is_refused(
        self, libraries: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Headless(FakeSession):
            @override
            def get_outputs(self) -> list[FakeInput]:
                return [FakeInput("last_hidden_state", [])]

        def headless(_path: str, **_kwargs: Any) -> Headless:
            return Headless()

        monkeypatch.setattr(sys.modules["onnxruntime"], "InferenceSession", headless)
        with pytest.raises(EmbeddingProviderUnavailable, match=SENTENCE_OUTPUT):
            load_onnx_model(_settings(gemma_model_dir=tmp_path))

    @pytest.mark.parametrize("missing", ["onnxruntime", "tokenizers", "numpy", "huggingface_hub"])
    def test_a_missing_extra_names_the_install_and_the_other_provider(
        self,
        libraries: dict[str, Any],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        missing: str,
    ) -> None:
        monkeypatch.setitem(sys.modules, missing, None)
        with pytest.raises(EmbeddingProviderNotInstalled, match=missing) as excinfo:
            load_onnx_model(_settings(gemma_model_dir=tmp_path))
        assert excinfo.value.terminal is True
        assert excinfo.value.hint == INSTALL_HINT
        assert "uv tool install 'atif-sql[local]'" in INSTALL_HINT
        assert "--extra local" in INSTALL_HINT
        assert "ATIF_SQL_EMBED_PROVIDER" in INSTALL_HINT
        for paid in ("cohere on Amazon Bedrock", "openai", "google", "cohere-api"):
            assert paid in INSTALL_HINT
        assert "bills its own account" in INSTALL_HINT
        assert "torch" not in INSTALL_HINT
        assert libraries["sessions"] == []


class TestModelFiles:
    def test_a_variant_runs_from_the_tokenizer_its_graph_and_the_weights_beside_it(self) -> None:
        assert TOKENIZER_FILE == "tokenizer.json"
        assert set(VARIANT_FILES) == {"fp32", "q4"}
        for variant, (graph, weights) in VARIANT_FILES.items():
            assert model_files(_settings(gemma_variant=variant)) == [TOKENIZER_FILE, graph, weights]
            # ONNX Runtime looks for a graph's external weights under this name, in its directory.
            assert weights == f"{graph}_data"
            assert Path(graph).parent == Path(weights).parent

    def test_the_directory_is_answered_and_fetched_once(
        self, libraries: dict[str, Any], tmp_path: Path
    ) -> None:
        settings = _settings(gemma_model_dir=tmp_path)
        assert ensure_model_files(settings) == settings.gemma_model_path
        assert ensure_model_files(settings) == settings.gemma_model_path
        assert len(libraries["downloads"]) == 1
        assert libraries["sessions"] == []


class TestInstalledCheck:
    def test_every_module_of_the_extra_is_looked_up_and_none_imported(
        self, libraries: dict[str, Any]
    ) -> None:
        assert LOCAL_MODULES == ("onnxruntime", "tokenizers", "numpy", "huggingface_hub")
        assert missing_local_modules() == []
        ensure_local_extra()
        ensure_provider_installed(_settings())
        assert libraries["sessions"] == []
        assert libraries["downloads"] == []

    def test_absent_modules_are_named_together(
        self, libraries: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(sys.modules, "onnxruntime", None)
        monkeypatch.setitem(sys.modules, "tokenizers", None)
        with pytest.raises(EmbeddingProviderNotInstalled) as excinfo:
            ensure_provider_installed(_settings())
        assert "onnxruntime, tokenizers, which are not installed" in str(excinfo.value)
        assert excinfo.value.hint == INSTALL_HINT
        assert excinfo.value.terminal is True

    def test_cohere_needs_nothing_from_the_extra(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in LOCAL_MODULES:
            monkeypatch.setitem(sys.modules, name, None)
        ensure_provider_installed(_settings(embed_provider="cohere"))


class TestHybridSimFloor:
    def test_the_local_model_has_a_floor_and_an_unmeasured_provider_has_none(self) -> None:
        """The floor is the local model's: a similarity means something else under another."""
        assert hybrid_sim_floor(_settings()) == HYBRID_SIM_FLOORS["gemma"] == 0.76
        assert hybrid_sim_floor(_settings(gemma_variant="fp32")) == 0.76
        assert hybrid_sim_floor(_settings(embed_provider="cohere")) is None
        assert set(HYBRID_SIM_FLOORS) == {"gemma"}


class _UnreadCorpus:
    """A text-rows port that fails the test when a run reaches the corpus."""

    discovery = "corpus"

    def iter_unembedded(self, *_args: Any, **_kwargs: Any) -> Any:
        msg = "the run read the corpus"
        raise AssertionError(msg)

    def commit(self, *, stored_rows: int) -> None:
        msg = f"the run committed a watermark ({stored_rows})"
        raise AssertionError(msg)


class TestBackfill:
    def test_writes_rows_stamped_with_the_variants_identity(
        self, corpus_root: Path, tmp_path: Path
    ) -> None:
        settings = _settings(lance_uri=tmp_path / "lance", output_dimension=128)
        embedder, _, _ = _embedder(FakeSession(), output_dimension=128)
        store = LanceVectorStore(settings.resolve_lance_uri(corpus_root), dim=128)
        written = asyncio.run(
            run_backfill(
                corpus_root=corpus_root,
                settings=settings,
                embedder=embedder,
                store=store,
                text_rows=fixture_text_rows(),
            )
        )
        assert written == len(EXPECTED_EMBEDDABLE_UUIDS)
        assert store.table_identity() == (GEMMA_Q4_MODEL, 128)

    def test_dry_run_plans_the_local_provider(self, corpus_root: Path) -> None:
        settings = _settings()
        plan = asyncio.run(
            run_backfill(
                corpus_root=corpus_root,
                settings=settings,
                dry_run=True,
                text_rows=fixture_text_rows(),
            )
        )
        assert isinstance(plan, dict)
        assert plan["provider"] == "gemma"
        assert (plan["model"], plan["dim"]) == (GEMMA_Q4_MODEL, 768)
        assert plan["store"] == str(corpus_root / "embeddings_lance_gemma_q4")
        assert (plan["batch_size"], plan["concurrency"]) == (32, 1)
        assert not (corpus_root / "embeddings_lance").exists()
        assert not (corpus_root / "embeddings_lance_gemma_q4").exists()

    def test_fp32_extends_a_store_stamped_with_the_models_own_name(
        self, corpus_root: Path, tmp_path: Path
    ) -> None:
        """The guard lets fp32 append: its stamp is the one such a store carries.

        The vectors here are fakes on both sides. That fp32's real vectors
        match the PyTorch model's is ``test_gemma_parity.py``'s to show.
        """
        uri = tmp_path / "written-through-torch"
        earlier = _settings(lance_uri=uri, gemma_variant="fp32", output_dimension=128)
        asyncio.run(
            run_backfill(
                corpus_root=corpus_root,
                settings=earlier,
                embedder=FakeEmbedder(model_id=GEMMA_MODEL, dim=128),
                store=LanceVectorStore(uri, dim=128),
                limit=1,
                text_rows=fixture_text_rows(),
            )
        )
        embedder, _, _ = _embedder(FakeSession(), gemma_variant="fp32", output_dimension=128)
        store = LanceVectorStore(uri, dim=128)
        written = asyncio.run(
            run_backfill(
                corpus_root=corpus_root,
                settings=earlier,
                embedder=embedder,
                store=store,
                text_rows=fixture_text_rows(),
            )
        )
        assert written == len(EXPECTED_EMBEDDABLE_UUIDS) - 1
        assert store.table_identity() == (GEMMA_MODEL, 128)
        assert store.count_rows() == len(EXPECTED_EMBEDDABLE_UUIDS)

    def test_q4_vectors_are_refused_by_a_full_precision_store(
        self, corpus_root: Path, tmp_path: Path
    ) -> None:
        """The two variants are two spaces; one store never holds both."""
        uri = tmp_path / "shared"
        fp32 = _settings(lance_uri=uri, gemma_variant="fp32", output_dimension=128)
        asyncio.run(
            run_backfill(
                corpus_root=corpus_root,
                settings=fp32,
                embedder=_embedder(FakeSession(), gemma_variant="fp32", output_dimension=128)[0],
                store=LanceVectorStore(uri, dim=128),
                limit=1,
                text_rows=fixture_text_rows(),
            )
        )
        q4 = _settings(lance_uri=uri, gemma_variant="q4", output_dimension=128)
        with pytest.raises(EmbeddingProviderMismatch) as excinfo:
            asyncio.run(
                run_backfill(
                    corpus_root=corpus_root,
                    settings=q4,
                    embedder=_embedder(FakeSession(), gemma_variant="q4", output_dimension=128)[0],
                    store=LanceVectorStore(uri, dim=128),
                    text_rows=fixture_text_rows(),
                )
            )
        assert excinfo.value.terminal is True
        assert GEMMA_Q4_MODEL in str(excinfo.value)

    def test_another_revisions_vectors_are_refused_by_the_store(
        self, corpus_root: Path, tmp_path: Path
    ) -> None:
        uri = tmp_path / "shared"
        pinned = _settings(lance_uri=uri, output_dimension=128)
        asyncio.run(
            run_backfill(
                corpus_root=corpus_root,
                settings=pinned,
                embedder=_embedder(FakeSession(), output_dimension=128)[0],
                store=LanceVectorStore(uri, dim=128),
                limit=1,
                text_rows=fixture_text_rows(),
            )
        )
        moved = {"gemma_revision": "0123456789abcdef0123456789abcdef01234567"}
        with pytest.raises(EmbeddingProviderMismatch, match="q4@01234567"):
            asyncio.run(
                run_backfill(
                    corpus_root=corpus_root,
                    settings=_settings(lance_uri=uri, output_dimension=128, **moved),
                    embedder=_embedder(FakeSession(), output_dimension=128, **moved)[0],
                    store=LanceVectorStore(uri, dim=128),
                    text_rows=fixture_text_rows(),
                )
            )

    def test_a_run_that_embeds_nothing_leaves_no_dataset_behind(
        self, corpus_root: Path, tmp_path: Path
    ) -> None:
        """An empty dataset would read as a store this provider had written."""
        uri = tmp_path / "lance"
        settings = _settings(lance_uri=uri, output_dimension=128)
        embedder, _, _ = _embedder(FakeSession(fail_on=None, width=8), output_dimension=128)
        written = asyncio.run(
            run_backfill(
                corpus_root=corpus_root,
                settings=settings,
                embedder=embedder,
                store=LanceVectorStore(uri, dim=128),
                text_rows=fixture_text_rows(),
            )
        )
        assert written == 0
        assert not (uri / DATASET_DIR).exists()

    def test_appending_gemma_vectors_to_a_cohere_store_is_refused(
        self, corpus_root: Path, tmp_path: Path
    ) -> None:
        uri = tmp_path / "shared"
        cohere = _settings(embed_provider="cohere", lance_uri=uri, output_dimension=256)
        asyncio.run(
            run_backfill(
                corpus_root=corpus_root,
                settings=cohere,
                embedder=FakeEmbedder(model_id=COHERE_MODEL, dim=256),
                store=LanceVectorStore(uri, dim=256),
                limit=1,
                text_rows=fixture_text_rows(),
            )
        )
        gemma = _settings(lance_uri=uri, output_dimension=256)
        embedder, _, _ = _embedder(FakeSession(), output_dimension=256)
        with pytest.raises(EmbeddingProviderMismatch) as excinfo:
            asyncio.run(
                run_backfill(
                    corpus_root=corpus_root,
                    settings=gemma,
                    embedder=embedder,
                    store=LanceVectorStore(uri, dim=256),
                    text_rows=fixture_text_rows(),
                )
            )
        assert excinfo.value.terminal is True

    def test_a_real_run_without_the_extra_stops_before_it_reads_or_writes(
        self, corpus_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(sys.modules, "onnxruntime", None)
        settings = _settings()
        with pytest.raises(EmbeddingProviderNotInstalled) as excinfo:
            asyncio.run(
                run_backfill(
                    corpus_root=corpus_root, settings=settings, text_rows=_UnreadCorpus(), limit=5
                )
            )
        assert excinfo.value.hint == INSTALL_HINT
        assert not settings.resolve_lance_uri(corpus_root).exists()

    def test_a_dry_run_needs_no_extra(
        self, corpus_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name in LOCAL_MODULES:
            monkeypatch.setitem(sys.modules, name, None)
        plan = asyncio.run(
            run_backfill(
                corpus_root=corpus_root,
                settings=_settings(),
                dry_run=True,
                text_rows=fixture_text_rows(),
            )
        )
        assert isinstance(plan, dict)
        assert plan["candidates"] == len(EXPECTED_EMBEDDABLE_UUIDS)

    def test_embed_query_goes_through_the_selected_provider(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        session = FakeSession()
        tokenizer = FakeTokenizer()

        def load(_settings: EmbedSettings) -> LoadedModel:
            return _model(session, tokenizer)

        monkeypatch.setattr(gemma_local, "load_onnx_model", load)
        vector = embed_query("flaky test", settings=_settings(output_dimension=512))
        assert len(vector) == 512
        assert tokenizer.texts == [[QUERY_PROMPT + "flaky test"]]


def test_a_missing_extra_is_a_typed_error_with_no_module_of_it_importable() -> None:
    """Nothing of the extra may be needed to say that the extra is missing.

    In a fresh interpreter, with all four modules unimportable before
    anything of atif-embed loads: the adapter module still imports, the
    install check raises the typed error, and so does a real run. An
    ``import numpy`` at the adapter's module scope fails here and nowhere
    else, because every other test has numpy from the dev group.
    """
    probe = (
        "import asyncio, sys, tempfile\n"
        "from pathlib import Path\n"
        "for name in ('onnxruntime', 'tokenizers', 'numpy', 'huggingface_hub'):\n"
        "    sys.modules[name] = None\n"
        "from atif_embed.application.embed import embed_query, run_backfill\n"
        "from atif_embed.domain.errors import EmbeddingProviderNotInstalled\n"
        "from atif_embed.infrastructure import gemma_local\n"
        "from atif_embed.infrastructure.corpus_text_rows import CorpusTextRows\n"
        "from atif_embed.infrastructure.providers import ensure_provider_installed\n"
        "from atif_embed.infrastructure.settings import EmbedSettings\n"
        "settings = EmbedSettings(_env_file=None, embed_provider='gemma')\n"
        "root = Path(tempfile.mkdtemp())\n"
        "rows = CorpusTextRows(lambda corpus_root, min_chars: ())\n"
        "def backfill():\n"
        "    return run_backfill(corpus_root=root, settings=settings, text_rows=rows, limit=1)\n"
        "calls = (\n"
        "    lambda: ensure_provider_installed(settings),\n"
        "    lambda: asyncio.run(backfill()),\n"
        "    lambda: embed_query('q', settings=settings),\n"
        ")\n"
        "for call in calls:\n"
        "    try:\n"
        "        call()\n"
        "    except EmbeddingProviderNotInstalled as exc:\n"
        "        assert exc.terminal and exc.hint == gemma_local.INSTALL_HINT\n"
        "        print('typed')\n"
        "print(sorted(p.name for p in root.iterdir()))\n"
    )
    result = subprocess.run(  # noqa: S603 — argv is this interpreter plus a literal probe
        [sys.executable, "-c", probe], capture_output=True, text=True, timeout=120, check=False
    )
    assert result.returncode == 0, result.stderr[-800:]
    assert result.stdout.split() == ["typed", "typed", "typed", "[]"]


def test_the_cohere_path_loads_no_local_model_library() -> None:
    """Building and planning with the Cohere provider imports nothing of the local extra.

    Meaningful when the ``local`` extra is installed, where an eager import
    would cost every Cohere run its load time; without the extra the import
    could not succeed anyway. numpy is left out of the list: pyarrow and
    polars import it themselves when it is installed.
    """
    probe = (
        "import sys\n"
        "from atif_embed.application import embed\n"
        "from atif_embed.infrastructure.providers import build_embedder\n"
        "from atif_embed.infrastructure.settings import EmbedSettings\n"
        "build_embedder(EmbedSettings(_env_file=None, embed_provider='cohere'))\n"
        "from atif_embed.infrastructure import gemma_local\n"
        "heavy = ('onnxruntime', 'tokenizers', 'huggingface_hub')\n"
        "print('|'.join(sorted(m for m in sys.modules if m.split('.')[0] in heavy)))\n"
    )
    result = subprocess.run(  # noqa: S603 — argv is this interpreter plus a literal probe
        [sys.executable, "-c", probe], capture_output=True, text=True, timeout=120, check=False
    )
    assert result.returncode == 0, result.stderr[-500:]
    assert result.stdout.strip() == ""

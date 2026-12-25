# SPDX-License-Identifier: Apache-2.0

"""Which provider embeds a corpus when the environment names none.

The rule decides who pays: a corpus with one paid provider's store keeps the
provider it already uses, a corpus with stores from two of them is undecided,
and every other corpus gets the local one. These tests hold each case of it,
first as the pure rule and then as ``EmbedSettings.for_corpus`` reads it off
a corpus directory or off the stamp of a store ``ATIF_SQL_LANCE_URI`` names.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, get_args

import pytest
from embed_fixtures import FakeEmbedder, fixture_text_rows
from pydantic import ValidationError

from atif_embed.application.embed import run_backfill
from atif_embed.domain.errors import EmbeddingProviderUndecided, LanceExtensionMissing
from atif_embed.domain.provider_default import (
    NO_STORE_PROVIDER,
    NO_STORE_VARIANT,
    choose_provider,
)
from atif_embed.domain.provider_table import (
    PAID_PROVIDERS,
    PROVIDERS,
    STORE_DIRNAME,
    STORE_PROVIDER,
    Provider,
    cost_note,
    provider_of_stamp,
)
from atif_embed.infrastructure import lance_store
from atif_embed.infrastructure.lance_store import DATASET_DIR, LanceVectorStore
from atif_embed.infrastructure.settings import EmbedSettings, store_holds_vectors

COHERE_MODEL = "global.cohere.embed-v4:0"
GEMMA_MODEL = "google/embeddinggemma-2"
GEMMA_Q4_MODEL = "google/embeddinggemma-2:q4@daa72c51"

COHERE_DIR = "embeddings_lance"
FP32_DIR = "embeddings_lance_gemma"
Q4_DIR = "embeddings_lance_gemma_q4"
OPENAI_DIR = "embeddings_lance_openai"
GOOGLE_DIR = "embeddings_lance_google"
COHERE_API_DIR = "embeddings_lance_cohere_api"

#: Every variable a vendor API's key is read from.
KEY_VARIABLES = ("OPENAI_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY", "CO_API_KEY")


@pytest.fixture(autouse=True)
def _no_embed_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """A developer's own provider, variant, width or store must not decide a case."""
    for name in (
        "ATIF_SQL_EMBED_PROVIDER",
        "ATIF_SQL_EMBED_MODEL_ID",
        "ATIF_SQL_GEMMA_VARIANT",
        "ATIF_SQL_OUTPUT_DIMENSION",
        "ATIF_SQL_BATCH_SIZE",
        "ATIF_SQL_EMBED_CONCURRENCY",
        "ATIF_SQL_LANCE_URI",
        *KEY_VARIABLES,
    ):
        monkeypatch.delenv(name, raising=False)


def _settings(**values: Any) -> EmbedSettings:
    return EmbedSettings(_env_file=None, **values)  # pyright: ignore[reportCallIssue]


def _with_store(corpus: Path, *dirnames: str) -> Path:
    """``corpus`` holding a Lance dataset with a data file in each named store directory."""
    for dirname in dirnames:
        data = corpus / dirname / DATASET_DIR / "data"
        data.mkdir(parents=True)
        (data / "0.lance").write_bytes(b"rows")
    return corpus


def _with_empty_dataset(corpus: Path, dirname: str) -> Path:
    """``corpus`` with a real Lance dataset of zero rows, as a run that embedded nothing left."""
    store = LanceVectorStore(corpus / dirname, dim=8)
    store.optimize()
    store.close()
    assert (corpus / dirname / DATASET_DIR).is_dir()
    assert store_holds_vectors(corpus / dirname) is False
    return corpus


class TestTheTable:
    """The rows every other switch reads: what the two original providers always had."""

    def test_the_providers_are_the_five_rows_in_printing_order(self) -> None:
        assert list(PROVIDERS) == ["gemma", "cohere", "openai", "google", "cohere-api"]
        assert all(name == spec.name for name, spec in PROVIDERS.items())
        assert PAID_PROVIDERS == ("cohere", "openai", "google", "cohere-api")

    def test_gemma_and_cohere_keep_what_existing_stores_were_written_with(self) -> None:
        gemma, cohere = PROVIDERS["gemma"], PROVIDERS["cohere"]
        assert (gemma.kind, gemma.paid, gemma.extra, gemma.key_variables) == (
            "local",
            False,
            "local",
            (),
        )
        assert (gemma.widths, gemma.default_width) == ((768, 512, 256, 128), 768)
        assert (gemma.batch_size, gemma.concurrency, gemma.max_chars) == (32, 1, 50_000)
        assert (cohere.kind, cohere.paid, cohere.extra, cohere.key_variables) == (
            "bedrock",
            True,
            None,
            (),
        )
        assert cohere.default_model == COHERE_MODEL
        assert cohere.stamp(cohere.default_model) == COHERE_MODEL
        assert (cohere.widths, cohere.default_width) == ((256, 512, 1024, 1536), 1024)
        assert (cohere.batch_size, cohere.concurrency, cohere.max_chars) == (96, 8, 50_000)

    @pytest.mark.parametrize(
        ("name", "model", "width", "low", "high", "dirname", "keys", "extra"),
        [
            (
                "openai",
                "text-embedding-3-large",
                1024,
                256,
                3072,
                OPENAI_DIR,
                ("OPENAI_API_KEY",),
                None,
            ),
            (
                "google",
                "gemini-embedding-2",
                768,
                128,
                3072,
                GOOGLE_DIR,
                ("GOOGLE_API_KEY", "GEMINI_API_KEY"),
                None,
            ),
            (
                "cohere-api",
                "embed-v5.0-pro",
                1024,
                256,
                2048,
                COHERE_API_DIR,
                ("CO_API_KEY",),
                "cohere",
            ),
        ],
    )
    def test_a_vendor_api_row_is_the_one_the_design_names(
        self,
        name: str,
        model: str,
        width: int,
        low: int,
        high: int,
        dirname: str,
        keys: tuple[str, ...],
        extra: str | None,
    ) -> None:
        spec = PROVIDERS[name]
        assert (spec.kind, spec.paid) == ("api", True)
        assert (spec.default_model, spec.default_width) == (model, width)
        assert (min(spec.widths), max(spec.widths)) == (low, high)
        assert spec.allows(width)
        assert not spec.allows(low - 1)
        assert not spec.allows(high + 1)
        assert spec.store_dirname == dirname
        assert spec.stamp(model) == f"{name}:{model}"
        assert (spec.key_variables, spec.extra) == (keys, extra)
        assert 0 < spec.max_chars <= 50_000

    def test_cohere_on_its_own_api_takes_six_widths_and_no_other(self) -> None:
        assert PROVIDERS["cohere-api"].widths == (256, 512, 768, 1024, 1536, 2048)

    def test_every_vector_space_has_its_own_store_directory(self) -> None:
        assert dict(STORE_DIRNAME) == {
            "cohere": COHERE_DIR,
            "gemma": FP32_DIR,
            "gemma-q4": Q4_DIR,
            "openai": OPENAI_DIR,
            "google": GOOGLE_DIR,
            "cohere-api": COHERE_API_DIR,
        }
        assert len(set(STORE_DIRNAME.values())) == len(STORE_DIRNAME)
        assert set(STORE_PROVIDER) == set(STORE_DIRNAME)
        assert STORE_PROVIDER["gemma-q4"] == "gemma"
        assert all(STORE_PROVIDER[name] == name for name in PROVIDERS)

    @pytest.mark.parametrize(
        ("stamp", "provider"),
        [
            (COHERE_MODEL, "cohere"),
            ("us.cohere.embed-v4:0", "cohere"),
            ("cohere.embed-english-v3", "cohere"),
            ("openai:text-embedding-3-large", "openai"),
            ("openai:text-embedding-3-small", "openai"),
            ("google:gemini-embedding-2", "google"),
            ("cohere-api:embed-v5.0-pro", "cohere-api"),
            ("cohere-api:embed-v4.0", "cohere-api"),
            # A model no row writes, a Bedrock id of another vendor, and a
            # vendor's bare model name are each nobody's.
            ("some.other-bedrock-model:1", None),
            ("global.amazon.titan-embed-text-v2:0", None),
            ("text-embedding-3-large", None),
            ("embed-v5.0-pro", None),
            (GEMMA_MODEL, None),
        ],
    )
    def test_a_stamp_maps_to_the_paid_provider_that_writes_it(
        self, stamp: str, provider: str | None
    ) -> None:
        assert provider_of_stamp(stamp) == provider

    def test_the_cost_note_names_every_provider_and_who_bills(self) -> None:
        note = cost_note()
        assert note.startswith("gemma runs on this machine and is free")
        for name in PAID_PROVIDERS:
            assert f"{name} on {PROVIDERS[name].host}" in note
        assert "paid" in note


class TestTheRule:
    def test_a_corpus_with_no_store_gets_the_local_provider(self) -> None:
        assert choose_provider(provider=None, variant=None, paid_stores=(), fp32_store=False) == (
            "gemma",
            "q4",
        )
        assert (NO_STORE_PROVIDER, NO_STORE_VARIANT) == ("gemma", "q4")

    @pytest.mark.parametrize("paid", PAID_PROVIDERS)
    def test_one_paid_providers_store_keeps_that_provider(self, paid: Provider) -> None:
        provider, _ = choose_provider(
            provider=None, variant=None, paid_stores=(paid,), fp32_store=False
        )
        assert provider == paid

    @pytest.mark.parametrize("paid", PAID_PROVIDERS)
    def test_a_paid_provider_wins_over_a_local_store_beside_it(self, paid: Provider) -> None:
        """Both stores on disk and nothing set meant the paid one before the rule, and still does."""
        assert choose_provider(
            provider=None, variant=None, paid_stores=(paid,), fp32_store=True
        ) == (paid, "fp32")

    @pytest.mark.parametrize(
        "held",
        [("cohere", "openai"), ("google", "openai"), ("cohere-api", "cohere", "google")],
    )
    def test_stores_from_two_paid_providers_are_undecided_and_named(
        self, held: tuple[Provider, ...]
    ) -> None:
        """Each bills another account, so neither is picked: the caller is told which they are."""
        with pytest.raises(EmbeddingProviderUndecided) as excinfo:
            choose_provider(provider=None, variant=None, paid_stores=held, fp32_store=False)
        error = excinfo.value
        assert error.terminal is True
        assert error.store is None
        # Table order, whatever order the stores were found in.
        assert error.candidates == tuple(name for name in PAID_PROVIDERS if name in held)
        assert ", ".join(error.candidates) in str(error)
        assert error.hint is not None
        assert "ATIF_SQL_EMBED_PROVIDER" in error.hint
        assert cost_note() in error.hint

    def test_a_full_precision_local_store_keeps_fp32(self) -> None:
        assert choose_provider(provider=None, variant=None, paid_stores=(), fp32_store=True) == (
            "gemma",
            "fp32",
        )

    @pytest.mark.parametrize(
        "paid_stores", [(), ("cohere",), ("openai",), ("cohere", "openai", "google")]
    )
    @pytest.mark.parametrize("fp32_store", [False, True])
    def test_a_provider_the_environment_names_always_wins(
        self, paid_stores: tuple[Provider, ...], fp32_store: bool
    ) -> None:
        assert set(get_args(Provider)) == set(PROVIDERS)
        for named in get_args(Provider):
            provider, _ = choose_provider(
                provider=named, variant=None, paid_stores=paid_stores, fp32_store=fp32_store
            )
            assert provider == named

    @pytest.mark.parametrize("fp32_store", [False, True])
    def test_a_variant_the_environment_names_always_wins(self, fp32_store: bool) -> None:
        for named in ("fp32", "q4"):
            _, variant = choose_provider(
                provider=None, variant=named, paid_stores=(), fp32_store=fp32_store
            )
            assert variant == named


class TestForCorpus:
    def test_no_store_is_local_and_free(self, tmp_path: Path) -> None:
        settings = _settings().for_corpus(tmp_path)
        assert (settings.embed_provider, settings.gemma_variant) == ("gemma", "q4")
        assert settings.expected_embedding_identity() == (GEMMA_Q4_MODEL, 768)
        assert settings.resolve_lance_uri(tmp_path) == tmp_path / Q4_DIR

    def test_a_cohere_store_behaves_as_it_did(self, tmp_path: Path) -> None:
        settings = _settings().for_corpus(_with_store(tmp_path, COHERE_DIR))
        assert settings.embed_provider == "cohere"
        assert settings.expected_embedding_identity() == (COHERE_MODEL, 1024)
        assert settings.resolve_lance_uri(tmp_path) == tmp_path / COHERE_DIR
        assert (settings.active_batch_size, settings.active_concurrency) == (96, 8)

    def test_a_store_directory_with_no_dataset_decides_nothing(self, tmp_path: Path) -> None:
        """A dry run can leave the directory; only written vectors make a store."""
        (tmp_path / COHERE_DIR).mkdir()
        (tmp_path / COHERE_DIR / "lake_watermark.json").write_text("{}")
        assert _settings().for_corpus(tmp_path).embed_provider == "gemma"

    @pytest.mark.parametrize("dirname", [COHERE_DIR, FP32_DIR])
    def test_an_empty_dataset_decides_nothing(self, tmp_path: Path, dirname: str) -> None:
        """A run whose every batch failed wrote no vector: that is not a store.

        Under Cohere it would keep a machine that never embedded anything on
        the provider that bills; under fp32 it would turn a 207 MB download
        into a 1,117 MB one.
        """
        settings = _settings().for_corpus(_with_empty_dataset(tmp_path, dirname))
        assert (settings.embed_provider, settings.gemma_variant) == ("gemma", "q4")
        assert settings.resolve_lance_uri(tmp_path) == tmp_path / Q4_DIR

    def test_a_store_counts_once_it_holds_one_real_row(self, corpus_root: Path) -> None:
        _write_one_row(corpus_root, corpus_root / COHERE_DIR, COHERE_MODEL)
        assert store_holds_vectors(corpus_root / COHERE_DIR) is True
        assert _settings().for_corpus(corpus_root).embed_provider == "cohere"

    def test_a_local_store_written_at_full_precision_keeps_fp32(self, tmp_path: Path) -> None:
        settings = _settings().for_corpus(_with_store(tmp_path, FP32_DIR))
        assert (settings.embed_provider, settings.gemma_variant) == ("gemma", "fp32")
        assert settings.expected_embedding_identity() == (GEMMA_MODEL, 768)
        assert settings.resolve_lance_uri(tmp_path) == tmp_path / FP32_DIR

    def test_a_q4_store_keeps_q4(self, tmp_path: Path) -> None:
        settings = _settings().for_corpus(_with_store(tmp_path, Q4_DIR))
        assert (settings.embed_provider, settings.gemma_variant) == ("gemma", "q4")
        assert settings.resolve_lance_uri(tmp_path) == tmp_path / Q4_DIR

    def test_cohere_and_local_side_by_side_stay_on_cohere(self, tmp_path: Path) -> None:
        settings = _settings().for_corpus(_with_store(tmp_path, COHERE_DIR, FP32_DIR, Q4_DIR))
        assert settings.embed_provider == "cohere"

    @pytest.mark.parametrize(
        ("dirname", "provider", "identity", "batch", "concurrency"),
        [
            (OPENAI_DIR, "openai", ("openai:text-embedding-3-large", 1024), 64, 4),
            (GOOGLE_DIR, "google", ("google:gemini-embedding-2", 768), 100, 2),
            (COHERE_API_DIR, "cohere-api", ("cohere-api:embed-v5.0-pro", 1024), 96, 2),
        ],
    )
    def test_a_vendor_apis_store_keeps_that_provider(
        self,
        tmp_path: Path,
        dirname: str,
        provider: str,
        identity: tuple[str, int],
        batch: int,
        concurrency: int,
    ) -> None:
        settings = _settings().for_corpus(_with_store(tmp_path, dirname, Q4_DIR))
        assert settings.embed_provider == provider
        assert settings.expected_embedding_identity() == identity
        assert settings.resolve_lance_uri(tmp_path) == tmp_path / dirname
        assert (settings.active_batch_size, settings.active_concurrency) == (batch, concurrency)

    def test_stores_from_two_paid_providers_leave_the_corpus_undecided(
        self, tmp_path: Path
    ) -> None:
        corpus = _with_store(tmp_path, COHERE_DIR, OPENAI_DIR, Q4_DIR)
        with pytest.raises(EmbeddingProviderUndecided) as excinfo:
            _settings().for_corpus(corpus)
        assert excinfo.value.candidates == ("cohere", "openai")
        named = _settings(embed_provider="openai").for_corpus(corpus)
        assert named.resolve_lance_uri(corpus) == corpus / OPENAI_DIR

    @pytest.mark.parametrize("variable", KEY_VARIABLES)
    def test_an_api_key_in_the_environment_never_changes_the_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable: str
    ) -> None:
        """Holding a key is not asking to be billed: a corpus with no store stays local."""
        monkeypatch.setenv(variable, "a-key")
        settings = _settings().for_corpus(tmp_path)
        assert (settings.embed_provider, settings.gemma_variant) == ("gemma", "q4")
        assert _settings().for_corpus(_with_store(tmp_path, COHERE_DIR)).embed_provider == "cohere"

    def test_an_explicit_local_provider_wins_over_a_cohere_store(self, tmp_path: Path) -> None:
        settings = _settings(embed_provider="gemma").for_corpus(_with_store(tmp_path, COHERE_DIR))
        assert (settings.embed_provider, settings.gemma_variant) == ("gemma", "q4")
        assert settings.resolve_lance_uri(tmp_path) == tmp_path / Q4_DIR

    def test_an_explicit_local_provider_still_finds_its_full_precision_store(
        self, tmp_path: Path
    ) -> None:
        settings = _settings(embed_provider="gemma").for_corpus(_with_store(tmp_path, FP32_DIR))
        assert settings.gemma_variant == "fp32"

    def test_an_explicit_cohere_wins_with_no_store(self, tmp_path: Path) -> None:
        settings = _settings(embed_provider="cohere").for_corpus(tmp_path)
        assert settings.embed_provider == "cohere"
        assert settings.resolve_lance_uri(tmp_path) == tmp_path / COHERE_DIR

    def test_an_explicit_variant_wins_over_the_store(self, tmp_path: Path) -> None:
        q4 = _settings(gemma_variant="q4").for_corpus(_with_store(tmp_path, FP32_DIR))
        assert (q4.embed_provider, q4.gemma_variant) == ("gemma", "q4")
        fp32 = _settings(gemma_variant="fp32").for_corpus(tmp_path / "another")
        assert (fp32.embed_provider, fp32.gemma_variant) == ("gemma", "fp32")

    def test_the_environment_is_what_explicit_means(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        corpus = _with_store(tmp_path, COHERE_DIR)
        monkeypatch.setenv("ATIF_SQL_EMBED_PROVIDER", "gemma")
        assert _settings().for_corpus(corpus).embed_provider == "gemma"
        monkeypatch.setenv("ATIF_SQL_EMBED_PROVIDER", "cohere")
        assert _settings().for_corpus(tmp_path / "empty").embed_provider == "cohere"

    def test_deciding_keeps_every_other_setting_and_is_stable(self, tmp_path: Path) -> None:
        corpus = _with_store(tmp_path, COHERE_DIR)
        first = _settings(batch_size=7, region="eu-west-1", gemma_threads=2).for_corpus(corpus)
        assert (first.batch_size, first.region, first.gemma_threads) == (7, "eu-west-1", 2)
        # Decided settings carry their answer to another corpus: `--all-corpora`
        # reads every corpus's store under the selected corpus's provider.
        assert first.for_corpus(tmp_path / "another") is first

    def test_a_cohere_width_is_valid_once_the_store_says_cohere(self, tmp_path: Path) -> None:
        settings = _settings(output_dimension=1536).for_corpus(_with_store(tmp_path, COHERE_DIR))
        assert settings.expected_embedding_identity() == (COHERE_MODEL, 1536)

    def test_a_cohere_width_with_no_store_is_refused_by_name(self, tmp_path: Path) -> None:
        with pytest.raises(ValidationError, match="is not a width the gemma provider emits"):
            _settings(output_dimension=1536).for_corpus(tmp_path)

    def test_a_width_a_vendor_api_takes_is_valid_once_its_store_decides(
        self, tmp_path: Path
    ) -> None:
        corpus = _with_store(tmp_path, OPENAI_DIR)
        settings = _settings(output_dimension=3072).for_corpus(corpus)
        assert settings.expected_embedding_identity() == ("openai:text-embedding-3-large", 3072)
        with pytest.raises(ValidationError, match="use a width from 256 to 3072"):
            _settings(output_dimension=128).for_corpus(corpus)
        with pytest.raises(
            ValidationError, match=r"use one of \[256, 512, 768, 1024, 1536, 2048\]"
        ):
            _settings(embed_provider="cohere-api", output_dimension=3072)


class TestModelAndRequestSettings:
    """``ATIF_SQL_EMBED_MODEL_ID``, ``ATIF_SQL_BATCH_SIZE`` and ``ATIF_SQL_EMBED_CONCURRENCY``."""

    def test_the_model_id_is_unset_by_default_and_each_provider_has_its_own(self) -> None:
        assert _settings().embed_model_id is None
        assert _settings(embed_provider="cohere").embed_model == COHERE_MODEL
        assert _settings(embed_provider="openai").embed_model == "text-embedding-3-large"
        assert _settings(embed_provider="google").embed_model == "gemini-embedding-2"
        assert _settings(embed_provider="cohere-api").embed_model == "embed-v5.0-pro"

    def test_a_model_id_that_is_set_is_the_model_and_is_in_the_stamp(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATIF_SQL_EMBED_MODEL_ID", "text-embedding-3-small")
        openai = _settings(embed_provider="openai")
        assert openai.embed_model == "text-embedding-3-small"
        assert openai.active_model_id == "openai:text-embedding-3-small"
        monkeypatch.setenv("ATIF_SQL_EMBED_MODEL_ID", "us.cohere.embed-v4:0")
        assert _settings(embed_provider="cohere").active_model_id == "us.cohere.embed-v4:0"

    def test_the_model_id_never_reaches_the_local_stamp(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATIF_SQL_EMBED_MODEL_ID", "text-embedding-3-small")
        assert _settings(embed_provider="gemma").active_model_id == GEMMA_Q4_MODEL

    @pytest.mark.parametrize(
        ("provider", "asked", "used"),
        [
            ("cohere", 7, 7),
            ("cohere", 96, 96),
            ("openai", 7, 7),
            # Above what the provider takes in one request: the row's size stands.
            ("openai", 500, 64),
            ("google", 500, 100),
            ("cohere-api", 500, 96),
        ],
    )
    def test_a_batch_size_that_is_set_lowers_the_request_and_never_raises_it(
        self, provider: str, asked: int, used: int
    ) -> None:
        assert _settings(embed_provider=provider, batch_size=asked).active_batch_size == used

    @pytest.mark.parametrize("provider", PAID_PROVIDERS)
    def test_a_concurrency_that_is_set_wins_under_every_paid_provider(self, provider: str) -> None:
        settings = _settings(embed_provider=provider, embed_concurrency=3)
        assert settings.active_concurrency == 3

    def test_the_local_provider_keeps_its_own_batch_knob_and_runs_one_at_a_time(self) -> None:
        settings = _settings(embed_provider="gemma", batch_size=7, embed_concurrency=3)
        assert (settings.active_batch_size, settings.active_concurrency) == (32, 1)


def _write_one_row(corpus_root: Path, uri: Path, model: str) -> None:
    asyncio.run(
        run_backfill(
            corpus_root=corpus_root,
            settings=_settings(embed_provider="cohere", lance_uri=uri, output_dimension=256),
            embedder=FakeEmbedder(model_id=model, dim=256),
            store=LanceVectorStore(uri, dim=256),
            limit=1,
            text_rows=fixture_text_rows(),
        )
    )


class TestOneStoreForEverything:
    """``ATIF_SQL_LANCE_URI``: the directory's name says nothing, so its stamp decides."""

    def test_no_store_there_yet_is_local(self, tmp_path: Path) -> None:
        settings = _settings(lance_uri=tmp_path / "store").for_corpus(tmp_path)
        assert (settings.embed_provider, settings.gemma_variant) == ("gemma", "q4")
        assert not (tmp_path / "store").exists()

    @pytest.mark.parametrize(
        ("stamp", "provider", "variant"),
        [
            (COHERE_MODEL, "cohere", "q4"),
            ("us.cohere.embed-v4:0", "cohere", "q4"),
            ("openai:text-embedding-3-large", "openai", "q4"),
            ("google:gemini-embedding-2", "google", "q4"),
            ("cohere-api:embed-v5.0-pro", "cohere-api", "q4"),
            (GEMMA_MODEL, "gemma", "fp32"),
            (GEMMA_Q4_MODEL, "gemma", "q4"),
            # Another revision's stamp is still the local model's: the guard, not
            # the provider rule, is what refuses its vectors.
            ("google/embeddinggemma-2@01234567", "gemma", "fp32"),
            ("google/embeddinggemma-2:q4@01234567", "gemma", "q4"),
        ],
    )
    def test_the_stores_stamp_names_its_provider(
        self, corpus_root: Path, tmp_path: Path, stamp: str, provider: str, variant: str
    ) -> None:
        uri = tmp_path / "store"
        _write_one_row(corpus_root, uri, stamp)
        settings = _settings(lance_uri=uri).for_corpus(corpus_root)
        assert (settings.embed_provider, settings.gemma_variant) == (provider, variant)
        assert settings.resolve_lance_uri(corpus_root) == uri

    def test_a_stamp_no_provider_writes_is_undecided_and_never_read_as_cohere(
        self, corpus_root: Path, tmp_path: Path
    ) -> None:
        """Reading it as Cohere would send a paid query to Bedrock for a store Bedrock never wrote."""
        uri = tmp_path / "store"
        _write_one_row(corpus_root, uri, "some.other-bedrock-model:1")
        with pytest.raises(EmbeddingProviderUndecided) as excinfo:
            _settings(lance_uri=uri).for_corpus(corpus_root)
        error = excinfo.value
        assert error.terminal is True
        assert error.store == uri
        assert error.candidates == ()
        assert "'some.other-bedrock-model:1'" in str(error)
        assert error.hint is not None
        assert "ATIF_SQL_EMBED_PROVIDER" in error.hint
        assert "ATIF_SQL_EMBED_MODEL_ID" in error.hint

    @pytest.mark.parametrize("provider", ["gemma", "cohere", "openai"])
    def test_a_named_provider_is_not_asked_about_a_stamp_it_does_not_know(
        self, corpus_root: Path, tmp_path: Path, provider: str
    ) -> None:
        """The guard, not the provider rule, is what refuses the store's vectors."""
        uri = tmp_path / "store"
        _write_one_row(corpus_root, uri, "some.other-bedrock-model:1")
        settings = _settings(lance_uri=uri, embed_provider=provider).for_corpus(corpus_root)
        assert settings.embed_provider == provider

    def test_an_empty_dataset_there_is_no_store(self, tmp_path: Path) -> None:
        uri = tmp_path / "store"
        LanceVectorStore(uri, dim=8).optimize()
        settings = _settings(lance_uri=uri).for_corpus(tmp_path)
        assert (settings.embed_provider, settings.gemma_variant) == ("gemma", "q4")

    def _unreadable(
        self, corpus_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[Path, list[bool]]:
        """A Cohere store whose stamp can't be read unless the extension may be installed."""
        uri = tmp_path / "store"
        _write_one_row(corpus_root, uri, COHERE_MODEL)
        asked: list[bool] = []

        def no_extension(_uri: Path, *, install_extension: bool = False) -> tuple[str, int]:
            asked.append(install_extension)
            if install_extension:
                return (COHERE_MODEL, 256)
            msg = "the lance extension is not installed"
            raise LanceExtensionMissing(msg)

        monkeypatch.setattr(lance_store, "table_identity", no_extension)
        return uri, asked

    def test_a_store_that_cannot_be_read_is_never_guessed_at(
        self, corpus_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Either guess is wrong for someone: gemma strands a Cohere user, cohere bills."""
        uri, _ = self._unreadable(corpus_root, tmp_path, monkeypatch)
        with pytest.raises(EmbeddingProviderUndecided) as excinfo:
            _settings(lance_uri=uri).for_corpus(corpus_root)
        error = excinfo.value
        assert error.terminal is True
        assert error.store == uri
        assert "the lance extension is not installed" in str(error)
        assert error.hint is not None
        assert "atif-sql embed --install-extension" in error.hint
        assert "ATIF_SQL_EMBED_PROVIDER" in error.hint

    def test_a_run_allowed_to_install_the_extension_reads_the_stamp(
        self, corpus_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        uri, asked = self._unreadable(corpus_root, tmp_path, monkeypatch)
        settings = _settings(lance_uri=uri).for_corpus(corpus_root, install_extension=True)
        assert settings.embed_provider == "cohere"
        assert asked == [True]

    @pytest.mark.parametrize("provider", list(PROVIDERS))
    def test_a_named_provider_needs_no_stamp(
        self,
        corpus_root: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        provider: str,
    ) -> None:
        uri, _ = self._unreadable(corpus_root, tmp_path, monkeypatch)
        settings = _settings(lance_uri=uri, embed_provider=provider).for_corpus(corpus_root)
        assert settings.embed_provider == provider


class TestSeveralCorpora:
    """One provider for a read across corpora, whichever of them is selected."""

    def _corpora(self, tmp_path: Path, **stores: tuple[str, ...]) -> list[Path]:
        return [_with_store(tmp_path / name, *dirnames) for name, dirnames in stores.items()]

    def test_every_store_cohere_reads_with_cohere(self, tmp_path: Path) -> None:
        roots = self._corpora(tmp_path, a=(COHERE_DIR,), b=(COHERE_DIR,), c=())
        assert _settings().for_corpora(roots).embed_provider == "cohere"

    def test_a_mix_reads_with_the_local_provider_in_either_order(self, tmp_path: Path) -> None:
        """Selection order must never be what bills."""
        roots = self._corpora(tmp_path, a=(COHERE_DIR,), b=(Q4_DIR,))
        for order in (roots, roots[::-1]):
            settings = _settings().for_corpora(order)
            assert (settings.embed_provider, settings.gemma_variant) == ("gemma", "q4")

    @pytest.mark.parametrize("dirname", [OPENAI_DIR, GOOGLE_DIR, COHERE_API_DIR])
    def test_every_store_one_vendor_apis_reads_with_that_provider(
        self, tmp_path: Path, dirname: str
    ) -> None:
        roots = self._corpora(tmp_path, a=(dirname,), b=(dirname, Q4_DIR), c=())
        settings = _settings().for_corpora(roots)
        assert settings.resolve_lance_uri(roots[0]) == roots[0] / dirname

    def test_two_paid_providers_across_corpora_read_with_the_local_one(
        self, tmp_path: Path
    ) -> None:
        """Neither account is billed for a read the other's vectors can't serve."""
        roots = self._corpora(tmp_path, a=(COHERE_DIR,), b=(OPENAI_DIR,))
        for order in (roots, roots[::-1]):
            assert _settings().for_corpora(order).embed_provider == "gemma"

    def test_a_corpus_with_two_paid_stores_among_others_reads_with_the_local_one(
        self, tmp_path: Path
    ) -> None:
        roots = self._corpora(tmp_path, a=(COHERE_DIR, OPENAI_DIR), b=(COHERE_DIR,))
        for order in (roots, roots[::-1]):
            assert _settings().for_corpora(order).embed_provider == "gemma"
        same = self._corpora(
            tmp_path / "same", a=(COHERE_DIR, OPENAI_DIR), b=(COHERE_DIR, OPENAI_DIR)
        )
        assert _settings().for_corpora(same).embed_provider == "gemma"

    def test_one_corpus_with_two_paid_stores_is_undecided_as_it_is_alone(
        self, tmp_path: Path
    ) -> None:
        roots = self._corpora(tmp_path, a=(COHERE_DIR, OPENAI_DIR), b=())
        with pytest.raises(EmbeddingProviderUndecided) as excinfo:
            _settings().for_corpora(roots)
        assert excinfo.value.candidates == ("cohere", "openai")

    def test_no_store_anywhere_is_local(self, tmp_path: Path) -> None:
        roots = self._corpora(tmp_path, a=(), b=())
        assert _settings().for_corpora(roots).embed_provider == "gemma"

    def test_fp32_only_when_every_local_corpus_is_fp32(self, tmp_path: Path) -> None:
        only = self._corpora(tmp_path / "x", a=(FP32_DIR,), b=())
        assert _settings().for_corpora(only).gemma_variant == "fp32"
        mixed = self._corpora(tmp_path / "y", a=(FP32_DIR,), b=(Q4_DIR,))
        for order in (mixed, mixed[::-1]):
            assert _settings().for_corpora(order).gemma_variant == "q4"

    def test_one_corpus_decides_as_it_does_alone(self, tmp_path: Path) -> None:
        layouts = [(), (COHERE_DIR,), (FP32_DIR,), (COHERE_DIR, Q4_DIR), (OPENAI_DIR, FP32_DIR)]
        for index, dirnames in enumerate(layouts):
            root = _with_store(tmp_path / str(index), *dirnames)
            alone = _settings().for_corpus(root)
            together = _settings().for_corpora([root])
            assert (together.embed_provider, together.gemma_variant) == (
                alone.embed_provider,
                alone.gemma_variant,
            )

    def test_the_variable_still_wins(self, tmp_path: Path) -> None:
        roots = self._corpora(tmp_path, a=(Q4_DIR,), b=(Q4_DIR,))
        assert _settings(embed_provider="cohere").for_corpora(roots).embed_provider == "cohere"

    def test_the_stores_that_hold_vectors_are_named(self, tmp_path: Path) -> None:
        root = _with_store(tmp_path, COHERE_DIR, Q4_DIR)
        assert _settings().stores_with_vectors(root) == ["cohere", "gemma-q4"]
        every = _with_store(tmp_path / "every", *STORE_DIRNAME.values())
        assert _settings(embed_provider="gemma").stores_with_vectors(every) == list(STORE_DIRNAME)


class TestTheUseCaseAppliesIt:
    def test_a_plan_over_a_cohere_store_names_cohere(self, corpus_root: Path) -> None:
        uri = corpus_root / COHERE_DIR
        asyncio.run(
            run_backfill(
                corpus_root=corpus_root,
                settings=_settings(embed_provider="cohere", output_dimension=256),
                embedder=FakeEmbedder(model_id=COHERE_MODEL, dim=256),
                store=LanceVectorStore(uri, dim=256),
                limit=1,
                text_rows=fixture_text_rows(),
            )
        )
        plan = asyncio.run(
            run_backfill(
                corpus_root=corpus_root,
                settings=_settings(),
                dry_run=True,
                text_rows=fixture_text_rows(),
            )
        )
        assert isinstance(plan, dict)
        assert (plan["provider"], plan["model"], plan["store"]) == (
            "cohere",
            COHERE_MODEL,
            str(uri),
        )

    def test_a_plan_over_a_corpus_with_no_store_names_the_local_provider(
        self, corpus_root: Path
    ) -> None:
        plan = asyncio.run(
            run_backfill(
                corpus_root=corpus_root,
                settings=_settings(),
                dry_run=True,
                text_rows=fixture_text_rows(),
            )
        )
        assert isinstance(plan, dict)
        assert (plan["provider"], plan["model"]) == ("gemma", GEMMA_Q4_MODEL)
        assert plan["store"] == str(corpus_root / Q4_DIR)

# SPDX-License-Identifier: Apache-2.0

"""Which provider embeds a corpus when the environment names none.

The rule decides who pays: a corpus with a Cohere store keeps the paid
provider it already uses, and every other corpus gets the local one. These
tests hold each case of it, first as the pure rule and then as
``EmbedSettings.for_corpus`` reads it off a corpus directory or off the stamp
of a store ``ATIF_SQL_LANCE_URI`` names.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from embed_fixtures import FakeEmbedder
from pydantic import ValidationError

from atif_embed.application.embed import run_backfill
from atif_embed.domain.errors import EmbeddingProviderUndecided, LanceExtensionMissing
from atif_embed.domain.provider_default import (
    NO_STORE_PROVIDER,
    NO_STORE_VARIANT,
    choose_provider,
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


@pytest.fixture(autouse=True)
def _no_embed_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """A developer's own provider, variant, width or store must not decide a case."""
    for name in (
        "ATIF_SQL_EMBED_PROVIDER",
        "ATIF_SQL_GEMMA_VARIANT",
        "ATIF_SQL_OUTPUT_DIMENSION",
        "ATIF_SQL_LANCE_URI",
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


class TestTheRule:
    def test_a_corpus_with_no_store_gets_the_local_provider(self) -> None:
        assert choose_provider(
            provider=None, variant=None, cohere_store=False, fp32_store=False
        ) == ("gemma", "q4")
        assert (NO_STORE_PROVIDER, NO_STORE_VARIANT) == ("gemma", "q4")

    def test_a_cohere_store_keeps_cohere(self) -> None:
        provider, _ = choose_provider(
            provider=None, variant=None, cohere_store=True, fp32_store=False
        )
        assert provider == "cohere"

    def test_cohere_wins_over_a_local_store_beside_it(self) -> None:
        """Both stores on disk and nothing set meant Cohere before the rule, and still does."""
        assert choose_provider(provider=None, variant=None, cohere_store=True, fp32_store=True) == (
            "cohere",
            "fp32",
        )

    def test_a_full_precision_local_store_keeps_fp32(self) -> None:
        assert choose_provider(
            provider=None, variant=None, cohere_store=False, fp32_store=True
        ) == ("gemma", "fp32")

    @pytest.mark.parametrize("cohere_store", [False, True])
    @pytest.mark.parametrize("fp32_store", [False, True])
    def test_a_provider_the_environment_names_always_wins(
        self, cohere_store: bool, fp32_store: bool
    ) -> None:
        for named in ("cohere", "gemma"):
            provider, _ = choose_provider(
                provider=named, variant=None, cohere_store=cohere_store, fp32_store=fp32_store
            )
            assert provider == named

    @pytest.mark.parametrize("fp32_store", [False, True])
    def test_a_variant_the_environment_names_always_wins(self, fp32_store: bool) -> None:
        for named in ("fp32", "q4"):
            _, variant = choose_provider(
                provider=None, variant=named, cohere_store=False, fp32_store=fp32_store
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


def _write_one_row(corpus_root: Path, uri: Path, model: str) -> None:
    asyncio.run(
        run_backfill(
            corpus_root=corpus_root,
            settings=_settings(embed_provider="cohere", lance_uri=uri, output_dimension=256),
            embedder=FakeEmbedder(model_id=model, dim=256),
            store=LanceVectorStore(uri, dim=256),
            limit=1,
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
            ("some.other-bedrock-model:1", "cohere", "q4"),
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

    @pytest.mark.parametrize("provider", ["cohere", "gemma"])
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
        for index, dirnames in enumerate([(), (COHERE_DIR,), (FP32_DIR,), (COHERE_DIR, Q4_DIR)]):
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
            )
        )
        plan = asyncio.run(
            run_backfill(corpus_root=corpus_root, settings=_settings(), dry_run=True)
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
            run_backfill(corpus_root=corpus_root, settings=_settings(), dry_run=True)
        )
        assert isinstance(plan, dict)
        assert (plan["provider"], plan["model"]) == ("gemma", GEMMA_Q4_MODEL)
        assert plan["store"] == str(corpus_root / Q4_DIR)

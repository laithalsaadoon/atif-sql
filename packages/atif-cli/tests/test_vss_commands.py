# SPDX-License-Identifier: Apache-2.0

"""CLI tests for the VSS commands: embed (dry-run + fake provider) and search.

NO live Bedrock calls and no model download: the real-embed path swaps a
FakeEmbedder in for the Cohere adapter via monkeypatch (the deferred in-body
import resolves the attribute at call time), search's query embedding is
patched the same way, and the EmbeddingGemma 2 path loads a fake tokenizer
and ONNX session in place of the real ones. Lance runs for real over tmp
dirs — it's a local library.

Every test here runs with ``ATIF_SQL_EMBED_PROVIDER=cohere`` unless it sets
the variable itself, so the Cohere cases don't depend on which store a corpus
happens to hold. ``TestProviderDefaultByStore`` unsets it and holds the rule
that decides the provider from the corpus's stores.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, override

import numpy as np
import pytest
from cli_fixtures import truncate_newest_manifest
from loguru import logger

from atif_cli.app import embed, query, search
from atif_cli.errors import EMBED_COST, EMBED_HINT, EXIT_CODES
from atif_cli.output import OutputFormat
from atif_cli.search_text import SearchMode
from atif_embed.domain.provider_table import PROVIDERS, paid_providers_text
from atif_embed.infrastructure.gemma_local import (
    DOCUMENT_PROMPT,
    QUERY_PROMPT,
    LoadedModel,
    load_onnx_model,
)

MODEL = "global.cohere.embed-v4:0"
DIM = 1024

STEP_TEXT = "A qualifying step text with clearly more than thirty-two characters."


def _write_contract_corpus(root: Path) -> Path:
    """One contract-shaped session with a single embeddable step."""
    sid = "11111111-1111-1111-1111-111111111111"
    sdir = root / "sessions" / sid
    sdir.mkdir(parents=True)
    trajectory = {
        "schema_version": "ATIF-v1.7",
        "session_id": sid,
        "agent": {"name": "claude-code", "version": "2.1.218", "model_name": "m"},
        "steps": [
            {
                "step_id": 1,
                "timestamp": "2026-08-20T10:00:00.000Z",
                "source": "user",
                "message": STEP_TEXT,
                "extra": {"is_sidechain": False, "source_uuids": ["u-1"]},
            }
        ],
        "final_metrics": {"total_steps": 1},
    }
    edge: dict[str, Any] = {
        "uuid": "u-1",
        "parent_uuid": None,
        "message_id": None,
        "type": "user",
        "ts": "2026-08-20T10:00:00.000Z",
        "is_sidechain": False,
        "is_compact_summary": False,
        "source_file": "transcript.jsonl",
        "tool_use_ids": [],
    }
    loss: dict[str, Any] = {
        "record_counts": {"user": 1},
        "records_total": 1,
        "records_converted": 1,
        "records_dropped": 0,
        "gaps_observed": [],
        "subagent_files_found": 0,
        "subagent_files_convertible": 0,
        "workflow_subagent_files_found": 0,
    }
    meta = {
        "session_id": sid,
        "source_mtime_ns": 1,
        "source_files": ["transcript.jsonl"],
        "harbor_version": "0.22.0",
        "converter_version": "0.1.0",
        "materialized_at": "2026-08-22T00:00:00Z",
    }
    (sdir / "trajectory.json").write_text(json.dumps(trajectory, separators=(",", ":")))
    (sdir / "edges.jsonl").write_text(json.dumps(edge) + "\n")
    (sdir / "loss_report.json").write_text(json.dumps(loss, separators=(",", ":")))
    (sdir / "meta.json").write_text(json.dumps(meta, separators=(",", ":")))
    return root


class _FakeCohere:
    """Stands in for CohereBedrockEmbedder — identity matches EmbedSettings."""

    def __init__(self, settings: object) -> None:
        del settings

    @property
    def model_id(self) -> str:
        return MODEL

    @property
    def dimension(self) -> int:
        return DIM

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [[1.0] + [0.0] * (DIM - 1) for _ in texts]

    def embed_query(self, text: str) -> list[float]:
        del text
        return [1.0] + [0.0] * (DIM - 1)


@pytest.fixture
def corpus(tmp_path: Path) -> Path:
    return _write_contract_corpus(tmp_path / "corpus")


@pytest.fixture(autouse=True)
def _cohere_by_name(monkeypatch: pytest.MonkeyPatch) -> None:  # pyright: ignore[reportUnusedFunction]
    """Name the Cohere provider, and keep a developer's own embedding variables out."""
    for var in (
        "ATIF_SQL_LANCE_URI",
        "ATIF_SQL_OUTPUT_DIMENSION",
        "ATIF_SQL_EMBED_MODEL_ID",
        "ATIF_SQL_GEMMA_VARIANT",
        "ATIF_SQL_GEMMA_MODEL_ID",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ATIF_SQL_EMBED_PROVIDER", "cohere")


# Requested by name through `@pytest.mark.usefixtures`, never by reference, so
# `reportUnusedFunction` is suppressed here rather than answered by a rename —
# the name IS the fixture's identity.
@pytest.fixture
def _fake_cohere(monkeypatch: pytest.MonkeyPatch) -> None:  # pyright: ignore[reportUnusedFunction]
    monkeypatch.setattr(
        "atif_embed.infrastructure.cohere_bedrock.CohereBedrockEmbedder", _FakeCohere
    )


class TestEmbedCommand:
    def test_dry_run_emits_plan_without_bedrock(
        self, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        embed(dry_run=True, corpus_root=corpus, fmt=OutputFormat.JSON)
        payload = json.loads(capsys.readouterr().out)
        assert payload["pipeline"] == "embed"
        assert payload["candidates"] == 1
        assert payload["dry_run"] is True
        assert payload["model"] == MODEL

    @pytest.mark.usefixtures("_fake_cohere")
    def test_real_run_writes_rows(self, corpus: Path, capsys: pytest.CaptureFixture[str]) -> None:
        embed(all_steps=True, corpus_root=corpus, fmt=OutputFormat.JSON)
        payload = json.loads(capsys.readouterr().out)
        assert payload == {"pipeline": "embed", "rows_processed": 1, "dry_run": False}
        assert (corpus / "embeddings_lance").is_dir()

    @pytest.mark.usefixtures("_fake_cohere")
    def test_limit_flag_caps_run(self, corpus: Path, capsys: pytest.CaptureFixture[str]) -> None:
        embed(limit=0, corpus_root=corpus, fmt=OutputFormat.JSON)
        payload = json.loads(capsys.readouterr().out)
        assert payload["rows_processed"] == 0

    def test_bare_real_run_is_refused_with_hint(
        self, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """No --limit and no --all: exit 64 + hint, no Bedrock call, no store."""
        with pytest.raises(SystemExit) as excinfo:
            embed(corpus_root=corpus, fmt=OutputFormat.JSON)
        assert excinfo.value.code == EXIT_CODES["invalid_input"]
        err = json.loads(capsys.readouterr().err)
        assert err["error"]["kind"] == "invalid_input"
        hint = err["error"]["hint"]
        # The free preview comes first, then the two scopes, then what a real run costs.
        assert hint.index("--dry-run") < hint.index("--limit N") < hint.index("--all")
        assert EMBED_COST in hint
        assert not (corpus / "embeddings_lance").is_dir()

    def test_dry_run_needs_no_scope(self, corpus: Path, capsys: pytest.CaptureFixture[str]) -> None:
        embed(dry_run=True, corpus_root=corpus, fmt=OutputFormat.JSON)
        payload = json.loads(capsys.readouterr().out)
        assert payload["dry_run"] is True

    @pytest.mark.usefixtures("_fake_cohere")
    def test_real_run_installs_the_lance_extension_first(
        self, corpus: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The network is already a deliberate act here, so this is where the download belongs."""
        from atif_duck.infrastructure import registry as registry_mod

        calls: list[object] = []

        def recording_install(con: object) -> str:
            calls.append(con)
            return "/ext/lance"

        monkeypatch.setattr(registry_mod, "install_lance_extension", recording_install)
        embed(all_steps=True, corpus_root=corpus, fmt=OutputFormat.JSON)
        assert json.loads(capsys.readouterr().out)["rows_processed"] == 1
        assert len(calls) == 1

    def test_dry_run_installs_nothing(
        self, corpus: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from atif_duck.infrastructure import registry as registry_mod

        def forbidden_install(con: object) -> str:
            del con
            pytest.fail("a dry run must not reach the extension repository")

        monkeypatch.setattr(registry_mod, "install_lance_extension", forbidden_install)
        embed(dry_run=True, corpus_root=corpus, fmt=OutputFormat.JSON)
        assert json.loads(capsys.readouterr().out)["dry_run"] is True

    @pytest.mark.usefixtures("_fake_cohere")
    def test_a_failed_install_only_warns_and_the_backfill_still_runs(
        self, corpus: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import duckdb
        from loguru import logger

        from atif_duck.infrastructure import registry as registry_mod

        def failing(con: object) -> str:
            del con
            problem = "Failed to download extension"
            raise duckdb.IOException(problem)

        monkeypatch.setattr(registry_mod, "install_lance_extension", failing)
        warnings: list[str] = []
        sink_id = logger.add(lambda message: warnings.append(str(message)), level="WARNING")
        try:
            embed(all_steps=True, corpus_root=corpus, fmt=OutputFormat.JSON)
        finally:
            logger.remove(sink_id)
        assert json.loads(capsys.readouterr().out)["rows_processed"] == 1
        assert any("--install-extension" in w for w in warnings)

    def test_install_extension_flag_exits_70_when_the_download_fails(
        self, corpus: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import duckdb

        from atif_duck.infrastructure import registry as registry_mod

        def failing(con: object) -> str:
            del con
            problem = "Failed to download extension"
            raise duckdb.IOException(problem)

        monkeypatch.setattr(registry_mod, "install_lance_extension", failing)
        with pytest.raises(SystemExit) as excinfo:
            embed(install_extension=True, corpus_root=corpus, fmt=OutputFormat.JSON)
        assert excinfo.value.code == EXIT_CODES["runtime_error"]
        assert json.loads(capsys.readouterr().err)["error"]["kind"] == "runtime_error"


class TestSearchCommand:
    def test_empty_store_exits_2(self, corpus: Path, capsys: pytest.CaptureFixture[str]) -> None:
        with pytest.raises(SystemExit) as excinfo:
            search("anything", mode=SearchMode.DENSE, corpus_root=corpus, fmt=OutputFormat.JSON)
        assert excinfo.value.code == EXIT_CODES["no_embeddings"]
        err = json.loads(capsys.readouterr().err)
        assert err["error"]["kind"] == "no_embeddings"
        assert err["error"]["hint"] == f"embed first: {EMBED_HINT}"

    @pytest.mark.usefixtures("_fake_cohere")
    def test_search_returns_hit_with_snippet(
        self, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        embed(all_steps=True, corpus_root=corpus, fmt=OutputFormat.JSON)
        capsys.readouterr()  # discard embed output
        search(
            "what was the qualifying step?",
            mode=SearchMode.DENSE,
            k=5,
            corpus_root=corpus,
            fmt=OutputFormat.JSON,
        )
        hits = json.loads(capsys.readouterr().out)["hits"]
        assert len(hits) == 1
        hit = hits[0]
        assert hit["uuid"] == "u-1"
        assert hit["session_id"] == "11111111-1111-1111-1111-111111111111"
        assert hit["snippet"].startswith(STEP_TEXT[:50])
        assert hit["sim"] == pytest.approx(1.0)

    @pytest.mark.usefixtures("_fake_cohere")
    def test_a_hit_says_which_step_it_is(
        self, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        embed(all_steps=True, corpus_root=corpus, fmt=OutputFormat.JSON)
        capsys.readouterr()
        search(
            "what was the qualifying step?",
            mode=SearchMode.DENSE,
            corpus_root=corpus,
            fmt=OutputFormat.JSON,
        )
        (hit,) = json.loads(capsys.readouterr().out)["hits"]
        sid = "11111111-1111-1111-1111-111111111111"
        assert list(hit) == [
            "uuid",
            "session_id",
            "snippet",
            "sim",
            "step_id",
            "ts",
            "source",
            "kind",
            "ref",
        ]
        assert (hit["step_id"], hit["source"]) == (1, "user")
        assert hit["ts"] == "2026-08-20T10:00:00.000Z"
        assert hit["kind"] == "one_shot_job"
        assert hit["ref"] == f"atif://{corpus.name}/{sid}#1-1"

    @pytest.mark.usefixtures("_fake_cohere")
    def test_session_filter_excludes_other_sessions(
        self, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        embed(all_steps=True, corpus_root=corpus, fmt=OutputFormat.JSON)
        capsys.readouterr()
        search(
            "anything",
            mode=SearchMode.DENSE,
            session_id="nonexistent",
            corpus_root=corpus,
            fmt=OutputFormat.JSON,
        )
        hits = json.loads(capsys.readouterr().out)["hits"]
        assert hits == []


#: The local provider's two model stamps: the full precision space, which is the
#: model's own name, and the 4-bit one.
GEMMA_MODEL = "google/embeddinggemma-2"
GEMMA_Q4_MODEL = "google/embeddinggemma-2:q4@daa72c51"


class TestUnreadableStore:
    """A store the extension can't open: embed and search stop, query keeps working."""

    @pytest.fixture
    def damaged(
        self, corpus: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> Path:
        # The fake provider is patched here too, so this setup run can't reach
        # Bedrock whatever order pytest sets fixtures up in.
        monkeypatch.setattr(
            "atif_embed.infrastructure.cohere_bedrock.CohereBedrockEmbedder", _FakeCohere
        )
        embed(all_steps=True, corpus_root=corpus, fmt=OutputFormat.JSON)
        capsys.readouterr()
        truncate_newest_manifest(corpus / "embeddings_lance")
        return corpus

    @pytest.mark.usefixtures("_fake_cohere")
    def test_embed_exits_78_so_the_lane_stops_retrying(
        self, damaged: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as excinfo:
            embed(all_steps=True, corpus_root=damaged, fmt=OutputFormat.JSON)
        assert excinfo.value.code == EXIT_CODES["terminal_state"] == 78
        err = json.loads(capsys.readouterr().err)["error"]
        assert err["kind"] == "terminal_state"
        assert "can't open" in err["message"]

    @pytest.mark.usefixtures("_fake_cohere")
    def test_search_names_the_store_instead_of_asking_for_an_embed(
        self, damaged: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as excinfo:
            search("anything", mode=SearchMode.DENSE, corpus_root=damaged, fmt=OutputFormat.JSON)
        assert excinfo.value.code == EXIT_CODES["terminal_state"]
        err = json.loads(capsys.readouterr().err)["error"]
        assert err["kind"] == "terminal_state"
        assert str(damaged / "embeddings_lance") in err["message"]
        assert "can't open" in err["message"]

    @pytest.mark.usefixtures("_fake_cohere")
    def test_query_binds_empty_and_warns_that_the_store_cant_be_opened(
        self, damaged: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        lines: list[str] = []
        sink = logger.add(lambda message: lines.append(str(message)), level="WARNING")
        try:
            query(
                "SELECT count(*) AS n FROM message_embeddings",
                corpus_root=damaged,
                fmt=OutputFormat.JSON,
            )
        finally:
            logger.remove(sink)
        assert json.loads(capsys.readouterr().out) == [{"n": 0}]
        store_lines = [line for line in lines if "embeddings_lance" in line]
        assert any("can't open" in line for line in store_lines)
        assert not any("the run that fills it" in line for line in store_lines)


class _FakeGemma:
    """A tokenizer and an ONNX session stand-in: one unit vector per text, 768 wide.

    ``prompts`` records which of the model's two prompts each call's texts
    were given under.
    """

    def __init__(self) -> None:
        self.prompts: list[str] = []

    def encode_batch(self, texts: list[str]) -> list[Any]:
        for prompt in (DOCUMENT_PROMPT, QUERY_PROMPT):
            if all(text.startswith(prompt) for text in texts):
                self.prompts.append(prompt)
        return [
            type("Encoding", (), {"ids": [2, *range(10, 10 + len(text) % 7), 1]}) for text in texts
        ]

    def run(self, _outputs: list[str], feed: dict[str, Any]) -> list[Any]:
        rows = np.zeros((len(feed["input_ids"]), 768), dtype=np.float32)
        rows[:, 0] = 1.0
        return [rows]

    def loaded(self) -> LoadedModel:
        return LoadedModel(
            tokenizer=self, session=self, pad_id=0, extra_inputs=(), errors=(RuntimeError,), np=np
        )


@pytest.fixture
def gemma(monkeypatch: pytest.MonkeyPatch) -> _FakeGemma:
    """Select the local provider, as if its extra were installed, with a fake model."""
    model = _FakeGemma()
    monkeypatch.setenv("ATIF_SQL_EMBED_PROVIDER", "gemma")

    def load(_settings: object) -> LoadedModel:
        return model.loaded()

    monkeypatch.setattr("atif_embed.infrastructure.gemma_local.load_onnx_model", load)
    monkeypatch.setattr("atif_embed.infrastructure.gemma_local.missing_local_modules", list)
    return model


class TestGemmaProvider:
    """``ATIF_SQL_EMBED_PROVIDER=gemma`` end to end through the CLI, with no model download."""

    def test_dry_run_plans_the_local_store(
        self, corpus: Path, gemma: _FakeGemma, capsys: pytest.CaptureFixture[str]
    ) -> None:
        embed(dry_run=True, corpus_root=corpus, fmt=OutputFormat.JSON)
        payload = json.loads(capsys.readouterr().out)
        assert payload["provider"] == "gemma"
        assert (payload["model"], payload["dim"]) == (GEMMA_Q4_MODEL, 768)
        assert payload["store"] == str(corpus / "embeddings_lance_gemma_q4")
        assert gemma.prompts == []

    def test_the_full_precision_variant_plans_the_store_existing_installs_have(
        self,
        corpus: Path,
        gemma: _FakeGemma,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("ATIF_SQL_GEMMA_VARIANT", "fp32")
        embed(dry_run=True, corpus_root=corpus, fmt=OutputFormat.JSON)
        payload = json.loads(capsys.readouterr().out)
        assert (payload["model"], payload["dim"]) == (GEMMA_MODEL, 768)
        assert payload["store"] == str(corpus / "embeddings_lance_gemma")
        assert gemma.prompts == []

    @pytest.mark.usefixtures("_fake_cohere")
    def test_embed_and_search_use_their_own_store_beside_cohere(
        self,
        corpus: Path,
        gemma: _FakeGemma,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("ATIF_SQL_EMBED_PROVIDER", "cohere")
        embed(all_steps=True, corpus_root=corpus, fmt=OutputFormat.JSON)
        cohere_files = sorted(p.name for p in (corpus / "embeddings_lance").rglob("*"))
        monkeypatch.setenv("ATIF_SQL_EMBED_PROVIDER", "gemma")
        capsys.readouterr()

        embed(all_steps=True, corpus_root=corpus, fmt=OutputFormat.JSON)
        assert json.loads(capsys.readouterr().out)["rows_processed"] == 1
        assert (corpus / "embeddings_lance_gemma_q4").is_dir()
        assert sorted(p.name for p in (corpus / "embeddings_lance").rglob("*")) == cohere_files

        search(
            "what was the qualifying step?",
            mode=SearchMode.DENSE,
            corpus_root=corpus,
            fmt=OutputFormat.JSON,
        )
        (hit,) = json.loads(capsys.readouterr().out)["hits"]
        assert hit["uuid"] == "u-1"
        assert hit["sim"] == pytest.approx(1.0)
        assert gemma.prompts == [DOCUMENT_PROMPT, QUERY_PROMPT]

    @pytest.mark.usefixtures("gemma")
    def test_a_width_gemma_cannot_emit_exits_64(
        self, corpus: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setenv("ATIF_SQL_OUTPUT_DIMENSION", "1024")
        with pytest.raises(SystemExit) as excinfo:
            embed(dry_run=True, corpus_root=corpus, fmt=OutputFormat.JSON)
        assert excinfo.value.code == EXIT_CODES["invalid_input"]
        err = json.loads(capsys.readouterr().err)["error"]
        assert err["kind"] == "invalid_input"
        assert "[768, 512, 256, 128]" in err["message"]

    @pytest.mark.usefixtures("_fake_cohere")
    def test_search_against_a_cohere_store_exits_65(
        self,
        corpus: Path,
        gemma: _FakeGemma,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Pointing the gemma provider at a Cohere store is refused, never ranked."""
        monkeypatch.setenv("ATIF_SQL_EMBED_PROVIDER", "cohere")
        embed(all_steps=True, corpus_root=corpus, fmt=OutputFormat.JSON)
        monkeypatch.setenv("ATIF_SQL_EMBED_PROVIDER", "gemma")
        monkeypatch.setenv("ATIF_SQL_LANCE_URI", str(corpus / "embeddings_lance"))
        capsys.readouterr()

        with pytest.raises(SystemExit) as excinfo:
            search("anything", mode=SearchMode.DENSE, corpus_root=corpus, fmt=OutputFormat.JSON)
        assert excinfo.value.code == EXIT_CODES["embedding_mismatch"] == 65
        assert json.loads(capsys.readouterr().err)["error"]["kind"] == "embedding_mismatch"
        assert gemma.prompts == []

    def test_search_without_the_extra_exits_78_naming_the_install(
        self,
        corpus: Path,
        gemma: _FakeGemma,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        embed(all_steps=True, corpus_root=corpus, fmt=OutputFormat.JSON)
        capsys.readouterr()
        # The real loader again, now with ONNX Runtime unimportable.
        monkeypatch.setattr(
            "atif_embed.infrastructure.gemma_local.load_onnx_model", load_onnx_model
        )
        monkeypatch.setitem(sys.modules, "onnxruntime", None)

        with pytest.raises(SystemExit) as excinfo:
            search("anything", mode=SearchMode.DENSE, corpus_root=corpus, fmt=OutputFormat.JSON)
        assert excinfo.value.code == EXIT_CODES["terminal_state"] == 78
        err = json.loads(capsys.readouterr().err)["error"]
        assert err["kind"] == "terminal_state"
        assert "onnxruntime, which is not installed" in err["message"]
        assert "uv tool install 'atif-sql[local]'" in err["hint"]
        # The other way out: every provider that bills, each with where its calls go.
        assert f"a provider that bills its own account: {paid_providers_text()}" in err["hint"]


class _ForbiddenCohere:
    """Fails the test the moment anything builds the provider that bills."""

    def __init__(self, settings: object) -> None:
        del settings
        pytest.fail("the paid provider was built")


def _forbid(*_args: object, **_kwargs: object) -> None:
    pytest.fail("the local model was loaded")


class TestProviderDefaultByStore:
    """``ATIF_SQL_EMBED_PROVIDER`` unset: the corpus's own stores decide who embeds.

    This is the rule that decides who pays, so each case is held through the
    commands: a corpus with no store, one with a Cohere store, one with a
    local store, and the variable set by hand.
    """

    @pytest.fixture(autouse=True)
    def _unset(self, monkeypatch: pytest.MonkeyPatch) -> None:  # pyright: ignore[reportUnusedFunction]
        monkeypatch.delenv("ATIF_SQL_EMBED_PROVIDER")

    @pytest.fixture
    def no_paid_provider(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "atif_embed.infrastructure.cohere_bedrock.CohereBedrockEmbedder", _ForbiddenCohere
        )

    @pytest.fixture
    def local(self, monkeypatch: pytest.MonkeyPatch) -> _FakeGemma:
        """The local extra as if installed, with a fake model, and no provider named."""
        model = _FakeGemma()

        def load(_settings: object) -> LoadedModel:
            return model.loaded()

        monkeypatch.setattr("atif_embed.infrastructure.gemma_local.load_onnx_model", load)
        monkeypatch.setattr("atif_embed.infrastructure.gemma_local.missing_local_modules", list)
        return model

    @pytest.mark.usefixtures("no_paid_provider")
    def test_no_store_plans_the_local_provider(
        self, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        embed(dry_run=True, corpus_root=corpus, fmt=OutputFormat.JSON)
        payload = json.loads(capsys.readouterr().out)
        assert payload["provider"] == "gemma"
        assert payload["model"] == GEMMA_Q4_MODEL
        assert payload["store"] == str(corpus / "embeddings_lance_gemma_q4")

    @pytest.mark.usefixtures("no_paid_provider")
    def test_no_store_embeds_and_searches_on_this_machine(
        self, corpus: Path, local: _FakeGemma, capsys: pytest.CaptureFixture[str]
    ) -> None:
        embed(limit=20, corpus_root=corpus, fmt=OutputFormat.JSON)
        assert json.loads(capsys.readouterr().out)["rows_processed"] == 1
        assert (corpus / "embeddings_lance_gemma_q4").is_dir()
        assert not (corpus / "embeddings_lance").exists()

        search(
            "what was the qualifying step?",
            mode=SearchMode.DENSE,
            corpus_root=corpus,
            fmt=OutputFormat.JSON,
        )
        (hit,) = json.loads(capsys.readouterr().out)["hits"]
        assert hit["uuid"] == "u-1"
        assert local.prompts == [DOCUMENT_PROMPT, QUERY_PROMPT]

    @pytest.mark.usefixtures("no_paid_provider")
    def test_no_store_and_no_extra_stops_with_the_install_and_never_pays(
        self, corpus: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A machine that never asked for local embeddings: one typed error, nothing fetched."""
        from atif_duck.infrastructure import registry as registry_mod

        def forbidden_install(con: object) -> str:
            del con
            pytest.fail("the lance extension was downloaded for a run that can't embed")

        monkeypatch.setattr(registry_mod, "install_lance_extension", forbidden_install)
        monkeypatch.setitem(sys.modules, "onnxruntime", None)

        with pytest.raises(SystemExit) as excinfo:
            embed(limit=500, corpus_root=corpus, fmt=OutputFormat.JSON)
        assert excinfo.value.code == EXIT_CODES["terminal_state"] == 78
        err = json.loads(capsys.readouterr().err)["error"]
        assert err["kind"] == "terminal_state"
        assert "onnxruntime" in err["message"]
        assert "not installed" in err["message"]
        assert "uv tool install 'atif-sql[local]'" in err["hint"]
        # The other way out: every provider that bills, each with where its calls go.
        assert f"a provider that bills its own account: {paid_providers_text()}" in err["hint"]
        assert not (corpus / "embeddings_lance_gemma_q4").exists()
        assert not (corpus / "embeddings_lance").exists()

    @pytest.mark.usefixtures("no_paid_provider")
    def test_search_with_no_store_asks_for_an_embed_and_calls_nothing(
        self, corpus: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr("atif_embed.infrastructure.gemma_local.load_onnx_model", _forbid)
        with pytest.raises(SystemExit) as excinfo:
            search("anything", mode=SearchMode.DENSE, corpus_root=corpus, fmt=OutputFormat.JSON)
        assert excinfo.value.code == EXIT_CODES["no_embeddings"]

    def test_a_cohere_store_keeps_cohere_for_embed_and_search(
        self, corpus: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """What a machine that embedded with Cohere before the rule sees: no change."""
        monkeypatch.setattr(
            "atif_embed.infrastructure.cohere_bedrock.CohereBedrockEmbedder", _FakeCohere
        )
        monkeypatch.setattr("atif_embed.infrastructure.gemma_local.load_onnx_model", _forbid)
        monkeypatch.setenv("ATIF_SQL_EMBED_PROVIDER", "cohere")
        embed(all_steps=True, corpus_root=corpus, fmt=OutputFormat.JSON)
        monkeypatch.delenv("ATIF_SQL_EMBED_PROVIDER")
        capsys.readouterr()

        embed(dry_run=True, corpus_root=corpus, fmt=OutputFormat.JSON)
        plan = json.loads(capsys.readouterr().out)
        assert (plan["provider"], plan["model"], plan["dim"]) == ("cohere", MODEL, DIM)
        assert plan["store"] == str(corpus / "embeddings_lance")

        embed(limit=500, corpus_root=corpus, fmt=OutputFormat.JSON)
        assert json.loads(capsys.readouterr().out)["rows_processed"] == 0
        search(
            "what was the qualifying step?",
            mode=SearchMode.DENSE,
            corpus_root=corpus,
            fmt=OutputFormat.JSON,
        )
        (hit,) = json.loads(capsys.readouterr().out)["hits"]
        assert hit["uuid"] == "u-1"
        assert not (corpus / "embeddings_lance_gemma_q4").exists()

    @pytest.mark.usefixtures("no_paid_provider")
    def test_a_local_store_written_at_full_precision_keeps_fp32(
        self,
        corpus: Path,
        local: _FakeGemma,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A store the PyTorch model wrote sits in this directory under this stamp."""
        monkeypatch.setenv("ATIF_SQL_EMBED_PROVIDER", "gemma")
        monkeypatch.setenv("ATIF_SQL_GEMMA_VARIANT", "fp32")
        embed(all_steps=True, corpus_root=corpus, fmt=OutputFormat.JSON)
        monkeypatch.delenv("ATIF_SQL_EMBED_PROVIDER")
        monkeypatch.delenv("ATIF_SQL_GEMMA_VARIANT")
        capsys.readouterr()

        embed(dry_run=True, corpus_root=corpus, fmt=OutputFormat.JSON)
        plan = json.loads(capsys.readouterr().out)
        assert (plan["provider"], plan["model"]) == ("gemma", GEMMA_MODEL)
        assert plan["store"] == str(corpus / "embeddings_lance_gemma")

        search(
            "what was the qualifying step?",
            mode=SearchMode.DENSE,
            corpus_root=corpus,
            fmt=OutputFormat.JSON,
        )
        (hit,) = json.loads(capsys.readouterr().out)["hits"]
        assert hit["uuid"] == "u-1"
        assert not (corpus / "embeddings_lance_gemma_q4").exists()

    def test_the_variable_set_by_hand_wins_over_the_store(
        self, corpus: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(
            "atif_embed.infrastructure.cohere_bedrock.CohereBedrockEmbedder", _FakeCohere
        )
        monkeypatch.setenv("ATIF_SQL_EMBED_PROVIDER", "cohere")
        embed(dry_run=True, corpus_root=corpus, fmt=OutputFormat.JSON)
        assert json.loads(capsys.readouterr().out)["provider"] == "cohere"
        embed(all_steps=True, corpus_root=corpus, fmt=OutputFormat.JSON)
        capsys.readouterr()

        monkeypatch.setenv("ATIF_SQL_EMBED_PROVIDER", "gemma")
        embed(dry_run=True, corpus_root=corpus, fmt=OutputFormat.JSON)
        plan = json.loads(capsys.readouterr().out)
        assert (plan["provider"], plan["store"]) == (
            "gemma",
            str(corpus / "embeddings_lance_gemma_q4"),
        )

    def test_status_names_the_provider_and_store_the_rule_chose(
        self, corpus: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from atif_cli.app import _vector_surface

        surface = _vector_surface(corpus, OutputFormat.JSON)
        assert surface["embed_provider"] == "gemma"
        assert surface["embeddings_store"] == str(corpus / "embeddings_lance_gemma_q4")

        monkeypatch.setattr(
            "atif_embed.infrastructure.cohere_bedrock.CohereBedrockEmbedder", _FakeCohere
        )
        monkeypatch.setenv("ATIF_SQL_EMBED_PROVIDER", "cohere")
        embed(all_steps=True, corpus_root=corpus, fmt=OutputFormat.JSON)
        monkeypatch.delenv("ATIF_SQL_EMBED_PROVIDER")
        capsys.readouterr()
        surface = _vector_surface(corpus, OutputFormat.JSON)
        assert surface["embed_provider"] == "cohere"
        assert surface["embeddings_store"] == str(corpus / "embeddings_lance")

    def test_a_cohere_run_that_wrote_nothing_does_not_make_a_cohere_corpus(
        self, corpus: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A machine that only ever failed to embed (no credentials) must not stay on Bedrock."""

        class FailingCohere(_FakeCohere):
            @override
            async def embed_documents(self, texts: list[str]) -> list[Any]:
                return [None for _ in texts]

        monkeypatch.setattr(
            "atif_embed.infrastructure.cohere_bedrock.CohereBedrockEmbedder", FailingCohere
        )
        monkeypatch.setenv("ATIF_SQL_EMBED_PROVIDER", "cohere")
        embed(limit=5, corpus_root=corpus, fmt=OutputFormat.JSON)
        assert json.loads(capsys.readouterr().out)["rows_processed"] == 0
        assert not (corpus / "embeddings_lance" / "embeddings.lance").exists()
        monkeypatch.delenv("ATIF_SQL_EMBED_PROVIDER")

        embed(dry_run=True, corpus_root=corpus, fmt=OutputFormat.JSON)
        assert json.loads(capsys.readouterr().out)["provider"] == "gemma"

    def test_an_empty_cohere_dataset_left_by_an_older_release_decides_nothing(
        self, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Releases through 0.10.0 created the dataset at the end of a run that wrote no row."""
        from atif_embed.infrastructure.lance_store import LanceVectorStore

        LanceVectorStore(corpus / "embeddings_lance", dim=DIM).optimize()
        assert (corpus / "embeddings_lance" / "embeddings.lance").is_dir()
        embed(dry_run=True, corpus_root=corpus, fmt=OutputFormat.JSON)
        plan = json.loads(capsys.readouterr().out)
        assert (plan["provider"], plan["store"]) == (
            "gemma",
            str(corpus / "embeddings_lance_gemma_q4"),
        )

    def test_status_prints_the_store_the_refresh_script_keys_its_marker_on(
        self, corpus: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The script reads `embeddings_store` off `status` to tell when a terminal state cleared."""
        from atif_cli.app import status

        source = tmp_path / "source"
        source.mkdir()
        status(source_root=source, corpus_root=corpus, fmt=OutputFormat.JSON)
        payload = json.loads(capsys.readouterr().out)
        assert payload["embed_provider"] == "gemma"
        assert payload["embeddings_store"] == str(corpus / "embeddings_lance_gemma_q4")
        assert payload["embeddings_store_present"] is False

    def test_status_says_whether_the_providers_libraries_are_installed(
        self, corpus: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """What lets the refresh script retry once the extra is installed, with no store to watch."""
        from atif_cli.app import _vector_surface

        monkeypatch.setattr(
            "atif_embed.infrastructure.gemma_local.missing_local_modules", lambda: ["onnxruntime"]
        )
        assert _vector_surface(corpus, OutputFormat.JSON)["embed_provider_installed"] is False
        monkeypatch.setattr("atif_embed.infrastructure.gemma_local.missing_local_modules", list)
        assert _vector_surface(corpus, OutputFormat.JSON)["embed_provider_installed"] is True
        monkeypatch.setenv("ATIF_SQL_EMBED_PROVIDER", "cohere")
        assert _vector_surface(corpus, OutputFormat.JSON)["embed_provider_installed"] is True


class TestNamedStoreThatCannotBeRead:
    """``ATIF_SQL_LANCE_URI`` at a Cohere store, the lance extension gone, no provider named.

    The store's recorded model is the only thing that says who wrote it. With
    it unreadable nothing is guessed: ``gemma`` would stop a paying user's
    embedding with an error about a provider they never chose.
    """

    @pytest.fixture
    def unreadable(
        self, corpus: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> Path:
        from atif_embed.domain.errors import LanceExtensionMissing

        uri = corpus / "one-store"
        monkeypatch.setenv("ATIF_SQL_LANCE_URI", str(uri))
        monkeypatch.setattr(
            "atif_embed.infrastructure.cohere_bedrock.CohereBedrockEmbedder", _FakeCohere
        )
        embed(all_steps=True, corpus_root=corpus, fmt=OutputFormat.JSON)
        capsys.readouterr()
        monkeypatch.delenv("ATIF_SQL_EMBED_PROVIDER")

        def needs_the_extension(_uri: Path, *, install_extension: bool = False) -> tuple[str, int]:
            if install_extension:
                return (MODEL, DIM)
            msg = "the lance DuckDB extension is not installed"
            raise LanceExtensionMissing(msg)

        monkeypatch.setattr(
            "atif_embed.infrastructure.lance_store.table_identity", needs_the_extension
        )
        return uri

    @pytest.mark.parametrize("command", ["dry-run", "search"])
    def test_a_command_that_may_not_install_stops_and_says_what_to_run(
        self, corpus: Path, unreadable: Path, capsys: pytest.CaptureFixture[str], command: str
    ) -> None:
        def run() -> None:
            if command == "search":
                search("anything", mode=SearchMode.DENSE, corpus_root=corpus, fmt=OutputFormat.JSON)
            else:
                embed(dry_run=True, corpus_root=corpus, fmt=OutputFormat.JSON)

        with pytest.raises(SystemExit) as excinfo:
            run()
        assert excinfo.value.code == EXIT_CODES["terminal_state"] == 78
        err = json.loads(capsys.readouterr().err)["error"]
        assert err["kind"] == "terminal_state"
        assert str(unreadable) in err["message"]
        assert "gemma embedding provider" not in err["message"]
        assert "atif-sql embed --install-extension" in err["hint"]
        assert "ATIF_SQL_EMBED_PROVIDER" in err["hint"]

    @pytest.mark.usefixtures("unreadable")
    def test_a_real_run_installs_the_extension_first_and_stays_on_cohere(
        self, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        embed(limit=5, corpus_root=corpus, fmt=OutputFormat.JSON)
        assert json.loads(capsys.readouterr().out) == {
            "pipeline": "embed",
            "rows_processed": 0,
            "dry_run": False,
        }
        assert not (corpus / "embeddings_lance_gemma_q4").exists()

    def test_status_and_query_keep_working_with_the_provider_undecided(
        self, corpus: Path, unreadable: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from atif_cli.app import _vector_surface

        surface = _vector_surface(corpus, OutputFormat.JSON)
        assert surface["embed_provider"] is None
        assert surface["embed_provider_installed"] is None
        assert surface["embeddings_store"] == str(unreadable)
        query("SELECT count(*) AS n FROM steps", corpus_root=corpus, fmt=OutputFormat.JSON)
        assert json.loads(capsys.readouterr().out) == [{"n": 1}]


#: The providers that call a vendor's own API, each with the variables its key is read from.
_API_PROVIDERS = [
    (name, spec.key_variables) for name, spec in PROVIDERS.items() if spec.kind == "api"
]


def _forbid_the_hosted_embedder(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test the moment anything builds the adapter that calls a vendor's API."""

    class _Forbidden:
        def __init__(self, settings: object) -> None:
            del settings
            pytest.fail("the hosted embedder was built for a command that must not call it")

    monkeypatch.setattr(
        "atif_embed.infrastructure.pydantic_ai_embedder.PydanticAiEmbedder", _Forbidden
    )


def _mark_store_as_holding_vectors(corpus: Path, provider: str) -> Path:
    """Make ``provider``'s store look written to, as the settings read it: a data file exists."""
    data = corpus / PROVIDERS[provider].store_dirname / "embeddings.lance" / "data"
    data.mkdir(parents=True)
    (data / "0.lance").write_bytes(b"")
    return data.parents[1]


class TestVendorApiProviders:
    """``ATIF_SQL_EMBED_PROVIDER`` at a provider that reads an API key, with no key and no call."""

    def test_the_table_has_the_three_vendor_apis(self) -> None:
        assert [name for name, _ in _API_PROVIDERS] == ["openai", "google", "cohere-api"]

    @pytest.mark.parametrize(("provider", "variables"), _API_PROVIDERS)
    @pytest.mark.parametrize("mode", [SearchMode.DENSE, SearchMode.HYBRID])
    def test_a_search_that_embeds_stops_on_a_missing_key_before_it_opens_anything(
        self,
        corpus: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        provider: str,
        variables: tuple[str, ...],
        mode: SearchMode,
    ) -> None:
        import duckdb

        def no_connection(*args: object, **kwargs: object) -> Any:
            del args, kwargs
            pytest.fail("a connection was opened for a search that can't embed its query")

        monkeypatch.setenv("ATIF_SQL_EMBED_PROVIDER", provider)
        _forbid_the_hosted_embedder(monkeypatch)
        monkeypatch.setattr(duckdb, "connect", no_connection)
        with pytest.raises(SystemExit) as excinfo:
            search("anything", mode=mode, corpus_root=corpus, fmt=OutputFormat.JSON)
        assert excinfo.value.code == EXIT_CODES["terminal_state"] == 78
        err = json.loads(capsys.readouterr().err)["error"]
        assert err["kind"] == "terminal_state"
        assert f"{' or '.join(variables)} is not set" in err["message"]
        assert f"set {' or '.join(variables)} in the environment" in err["hint"]

    def test_a_lexical_search_never_asks_for_the_key(
        self, corpus: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The default mode embeds nothing, so a provider with no key does not stop it."""
        monkeypatch.setenv("ATIF_SQL_EMBED_PROVIDER", "openai")
        _forbid_the_hosted_embedder(monkeypatch)
        with pytest.raises(SystemExit) as excinfo:
            search("anything", corpus_root=corpus, fmt=OutputFormat.JSON)
        # No text index in this corpus: the lexical mode's own answer, not the key's.
        assert excinfo.value.code == EXIT_CODES["no_text_index"] == 2
        assert json.loads(capsys.readouterr().err)["error"]["kind"] == "no_text_index"

    @pytest.mark.parametrize(("provider", "variables"), _API_PROVIDERS)
    def test_a_real_embed_run_stops_on_a_missing_key_and_a_dry_run_plans(
        self,
        corpus: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        provider: str,
        variables: tuple[str, ...],
    ) -> None:
        monkeypatch.setenv("ATIF_SQL_EMBED_PROVIDER", provider)
        _forbid_the_hosted_embedder(monkeypatch)
        with pytest.raises(SystemExit) as excinfo:
            embed(limit=5, corpus_root=corpus, fmt=OutputFormat.JSON)
        assert excinfo.value.code == EXIT_CODES["terminal_state"] == 78
        err = json.loads(capsys.readouterr().err)["error"]
        assert variables[0] in err["message"]
        assert not (corpus / PROVIDERS[provider].store_dirname).exists()

    @pytest.mark.parametrize(("provider", "variables"), _API_PROVIDERS)
    def test_status_says_which_key_is_missing_and_never_its_value(
        self,
        corpus: Path,
        monkeypatch: pytest.MonkeyPatch,
        provider: str,
        variables: tuple[str, ...],
    ) -> None:
        from atif_cli.app import _vector_surface

        monkeypatch.setenv("ATIF_SQL_EMBED_PROVIDER", provider)
        surface = _vector_surface(corpus, OutputFormat.JSON)
        assert surface["embed_provider"] == provider
        assert surface["embed_provider_installed"] is True
        assert surface["embed_provider_ready"] is False
        assert surface["embed_provider_missing_key"] == list(variables)
        assert surface["embeddings_store"] == str(corpus / PROVIDERS[provider].store_dirname)

        made_up = "made-up-key-for-a-test"
        monkeypatch.setenv(variables[-1], made_up)
        surface = _vector_surface(corpus, OutputFormat.JSON)
        assert surface["embed_provider_ready"] is True
        assert surface["embed_provider_missing_key"] == []
        assert made_up not in json.dumps(surface)

    def test_the_providers_that_read_no_key_report_none_missing(
        self, corpus: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from atif_cli.app import _vector_surface

        for provider in ("cohere", "gemma"):
            monkeypatch.setenv("ATIF_SQL_EMBED_PROVIDER", provider)
            assert _vector_surface(corpus, OutputFormat.JSON)["embed_provider_missing_key"] == []


class TestTwoPaidStoresAndNoProviderNamed:
    """A corpus that holds two paid providers' stores, with ``ATIF_SQL_EMBED_PROVIDER`` unset.

    Nothing says which store to read, and every candidate bills, so nothing
    is guessed: the commands that embed stop, and the two that never embed
    keep working with no store bound.
    """

    @pytest.fixture
    def two_stores(self, corpus: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        monkeypatch.delenv("ATIF_SQL_EMBED_PROVIDER")
        _mark_store_as_holding_vectors(corpus, "cohere")
        _mark_store_as_holding_vectors(corpus, "openai")
        return corpus

    def test_status_reports_the_state_and_no_store_path(self, two_stores: Path) -> None:
        from atif_cli.app import _vector_surface

        surface = _vector_surface(two_stores, OutputFormat.JSON)
        assert surface["embed_provider"] is None
        assert surface["embed_provider_installed"] is None
        assert surface["embed_provider_ready"] is None
        assert surface["embed_provider_missing_key"] is None
        assert surface["embeddings_store"] is None
        assert surface["embeddings_store_present"] is False
        assert surface["vector_search"] == "provider_undecided"
        assert "more than one paid provider (cohere, openai)" in surface["note"]
        assert "ATIF_SQL_EMBED_PROVIDER" in surface["note"]

    def test_query_binds_no_store_says_why_and_reads_no_path_named_none(
        self, two_stores: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # A directory called "None" in the working directory is what a store
        # path built from a missing value would read.
        monkeypatch.chdir(two_stores.parent)
        decoy = two_stores.parent / "None"
        decoy.mkdir()
        lines: list[str] = []
        sink = logger.add(lambda message: lines.append(str(message)), level="WARNING")
        try:
            query(
                "SELECT (SELECT count(*) FROM steps) AS steps, "
                "(SELECT count(*) FROM message_embeddings) AS vectors",
                corpus_root=two_stores,
                fmt=OutputFormat.JSON,
            )
        finally:
            logger.remove(sink)
        assert json.loads(capsys.readouterr().out) == [{"steps": 1, "vectors": 0}]
        (line,) = [line for line in lines if "binds no embeddings store" in line]
        assert "query binds no embeddings store" in line
        assert "more than one paid provider (cohere, openai)" in line
        assert not any(str(decoy) in line or "at None" in line for line in lines)

    @pytest.mark.parametrize("command", ["dry-run", "search"])
    def test_a_command_that_embeds_stops_and_names_the_candidates(
        self, two_stores: Path, capsys: pytest.CaptureFixture[str], command: str
    ) -> None:
        def run() -> None:
            if command == "search":
                search(
                    "anything", mode=SearchMode.DENSE, corpus_root=two_stores, fmt=OutputFormat.JSON
                )
            else:
                embed(dry_run=True, corpus_root=two_stores, fmt=OutputFormat.JSON)

        with pytest.raises(SystemExit) as excinfo:
            run()
        assert excinfo.value.code == EXIT_CODES["terminal_state"] == 78
        err = json.loads(capsys.readouterr().err)["error"]
        assert "cohere, openai" in err["message"]
        assert "ATIF_SQL_EMBED_PROVIDER" in err["hint"]

    def test_naming_one_of_them_decides(
        self, two_stores: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from atif_cli.app import _vector_surface

        monkeypatch.setenv("ATIF_SQL_EMBED_PROVIDER", "cohere")
        surface = _vector_surface(two_stores, OutputFormat.JSON)
        assert surface["embed_provider"] == "cohere"
        assert surface["embeddings_store"] == str(two_stores / "embeddings_lance")

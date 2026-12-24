# SPDX-License-Identifier: Apache-2.0

"""The storage layout through the CLI: what materialize writes, and that an older layout still reads.

materialize stores each session as one ATIF v2 trajectories document, zstd
compressed, beside its compressed sidecars, and writes no per-session
parquet. A session an earlier version stored (an ATIF v1 ``trajectory.json``,
plain or compressed, with or without the five parquet files of that time;
built here by ``to_legacy_layout``) keeps reading: ``query`` without the lake
reads every spelling of it, and a corpus holding several, to the same bytes.

Everything goes through the REAL converter into a tmp corpus (seconds, not
minutes), because the composition is the point.
"""

from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import Any

import pytest
from cli_fixtures import to_legacy_layout, write_synthetic_session

from atif_cli.app import materialize, query, status
from atif_cli.corpus import storage_layout
from atif_cli.errors import EXIT_CODES
from atif_cli.output import OutputFormat

SESSION_A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
SESSION_B = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"

#: The exact panel statements the lever is measured on, plus two more windows.
PANEL_QUERIES: tuple[str, ...] = (
    "SELECT count(*) AS n, count(DISTINCT model_name) AS models FROM sessions",
    (
        "SELECT tool_name, count(*) AS n FROM tool_calls "
        "WHERE ts >= TIMESTAMP '2026-03-01' AND ts < TIMESTAMP '2026-09-01' "
        "AND tool_name IS NOT NULL GROUP BY 1 ORDER BY n DESC, tool_name LIMIT 40"
    ),
    (
        "SELECT source, sum(prompt_tokens) AS prompt, sum(completion_tokens) AS completion, "
        "sum(cached_tokens) AS cached, count(*) AS steps FROM steps "
        "WHERE ts >= TIMESTAMP '2026-03-01' AND ts < TIMESTAMP '2026-09-01' GROUP BY 1 ORDER BY 1"
    ),
    (
        "SELECT session_id, step_id, ts, source, model_name, message, is_sidechain, "
        "prompt_tokens, completion_tokens, cached_tokens, cache_creation, llm_call_count, "
        "source_uuids FROM steps ORDER BY session_id, step_id"
    ),
    (
        "SELECT session_id, step_id, tool_name, tool_use_id, tool_input FROM tool_calls "
        "ORDER BY session_id, step_id, tool_use_id"
    ),
)


@pytest.fixture
def source_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for var in ("ATIF_SQL_CORPUS_ROOT", "ATIF_SQL_LANCE_URI", "ATIF_SQL_EMBED_MODEL_ID"):
        monkeypatch.delenv(var, raising=False)
    root = tmp_path / "projects"
    write_synthetic_session(root, SESSION_A)
    write_synthetic_session(root, SESSION_B)
    return root


def _materialize(
    source_root: Path, corpus_root: Path, capsys: pytest.CaptureFixture[str], **kw: object
) -> dict[str, Any]:
    materialize(source_root=source_root, corpus_root=corpus_root, fmt=OutputFormat.JSON, **kw)  # type: ignore[arg-type]
    payload = json.loads(capsys.readouterr().out)
    assert isinstance(payload, dict)
    return payload


def _status(
    source_root: Path, corpus_root: Path, capsys: pytest.CaptureFixture[str]
) -> dict[str, Any]:
    status(source_root=source_root, corpus_root=corpus_root, fmt=OutputFormat.JSON)
    payload = json.loads(capsys.readouterr().out)
    assert isinstance(payload, dict)
    return payload


def _query_json(sql: str, corpus_root: Path, capsys: pytest.CaptureFixture[str]) -> str:
    """The raw ``--format json`` bytes ``query`` writes, for byte-identity checks."""
    query(sql, corpus_root=corpus_root, lake=False, fmt=OutputFormat.JSON)
    return capsys.readouterr().out


NEW_LAYOUT = [
    "edges.jsonl.zst",
    "loss_report.json",
    "meta.json",
    "session_events.jsonl.zst",
    "source",
    "trajectory.atif.jsonl.zst",
]
#: What ``corpus slim`` leaves of a session an earlier version stored as an ATIF v1 trajectory.
SLIMMED_OLD_LAYOUT = [
    "edges.jsonl.zst",
    "loss_report.json",
    "meta.json",
    "session_events.jsonl.zst",
    "source",
    "trajectory.json.zst",
]
PARQUET = (
    "session.parquet",
    "steps.parquet",
    "tool_calls.parquet",
    "tool_results.parquet",
    "session_events.parquet",
)


@pytest.mark.integration
class TestMaterializeWritesTheCompressedLayout:
    def test_a_pass_writes_the_compressed_document_and_no_parquet(
        self, source_root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        corpus = tmp_path / "corpus"
        report = _materialize(source_root, corpus, capsys)
        assert report["materialized"] == 2
        assert report["failed"] == 0
        assert report["findings"] == 0
        assert report["artifact_seconds"] == 0.0
        for session_id in (SESSION_A, SESSION_B):
            session_dir = corpus / "sessions" / session_id
            assert sorted(p.name for p in session_dir.iterdir()) == NEW_LAYOUT
            meta = json.loads((session_dir / "meta.json").read_text())
            assert "columnar_schema" not in meta
            assert "atif_findings" not in meta
        st = _status(source_root, corpus, capsys)
        assert "query_path" not in st
        assert st["layout"] == {
            "sessions": 2,
            "legacy_sessions": 0,
            "v1_sessions": 0,
            "plain_bytes": 0,
            "parquet_bytes": 0,
        }
        # Nothing is stale: the layout is not part of what "current" means.
        assert st["staleness"]["stale"] == 0

    def test_the_stored_document_is_a_valid_atif_v2_trajectories_document(
        self, source_root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from cli_fixtures import read_artifact_bytes

        from atif_converter.infrastructure.atif_sdk import strict_findings

        corpus = tmp_path / "corpus"
        _materialize(source_root, corpus, capsys)
        for session_id in (SESSION_A, SESSION_B):
            stored = corpus / "sessions" / session_id / "trajectory.atif.jsonl.zst"
            document = read_artifact_bytes(stored)
            first = json.loads(document.splitlines()[0])
            assert first["type"] == "meta"
            assert first["meta"]["schema_version"] == "ATIF-v2.0"
            assert first["meta"]["document_type"] == "trajectories"
            assert strict_findings(document) == ()
            # The loss report travels in the document as well as beside it.
            namespaces = {
                record["extension"]["namespace"]
                for record in map(json.loads, document.splitlines())
                if record["type"] == "extension"
            }
            assert "io.github.laithalsaadoon.atif-sql.loss_report" in namespaces

    def test_a_reconverted_session_drops_the_trajectory_an_earlier_version_stored(
        self, source_root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        corpus = tmp_path / "corpus"
        _materialize(source_root, corpus, capsys)
        legacy = to_legacy_layout(corpus, SESSION_A)
        assert (legacy / "trajectory.json").is_file()
        report = _materialize(source_root, corpus, capsys, force=True)
        assert report["materialized"] == 2
        assert sorted(p.name for p in legacy.iterdir()) == NEW_LAYOUT

    def test_an_old_layout_session_is_current_and_not_rewritten(
        self, source_root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The layout alone makes nothing stale: only the source or the generation does."""
        corpus = tmp_path / "corpus"
        _materialize(source_root, corpus, capsys)
        legacy = to_legacy_layout(corpus, SESSION_A)
        before = {p.name: p.read_bytes() for p in legacy.iterdir() if p.is_file()}
        st = _status(source_root, corpus, capsys)
        assert st["staleness"]["stale"] == 0
        assert st["layout"]["legacy_sessions"] == 1
        # The session an earlier version stored holds an ATIF v1 trajectory and no document.
        assert st["layout"]["v1_sessions"] == 1
        assert storage_layout(corpus).summary.endswith("; 1 stored as an ATIF v1 trajectory")
        assert st["layout"]["plain_bytes"] > 0
        assert st["layout"]["parquet_bytes"] > 0
        report = _materialize(source_root, corpus, capsys)
        assert report["materialized"] == 0
        assert {p.name: p.read_bytes() for p in legacy.iterdir() if p.is_file()} == before


@pytest.mark.integration
class TestQueryReadsEitherLayout:
    def test_panel_output_is_byte_identical_across_the_spellings_of_an_old_session(
        self, source_root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        compressed = tmp_path / "compressed"
        legacy = tmp_path / "legacy"
        plain = tmp_path / "plain"
        mixed = tmp_path / "mixed"
        for corpus in (compressed, legacy, plain, mixed):
            _materialize(source_root, corpus, capsys)
        for session_id in (SESSION_A, SESSION_B):
            to_legacy_layout(compressed, session_id, parquet=False, plain=False)
            to_legacy_layout(legacy, session_id)
            to_legacy_layout(plain, session_id, parquet=False)
        to_legacy_layout(mixed, SESSION_A)
        to_legacy_layout(mixed, SESSION_B, parquet=False, plain=False)

        for sql in PANEL_QUERIES:
            expected = _query_json(sql, compressed, capsys)
            for corpus in (legacy, plain, mixed):
                assert _query_json(sql, corpus, capsys) == expected, (corpus.name, sql)
        # Not vacuous: the synthetic sessions produce rows on every panel.
        assert json.loads(_query_json(PANEL_QUERIES[0], compressed, capsys)) == [
            {"n": 2, "models": 1}
        ]
        assert json.loads(_query_json(PANEL_QUERIES[4], compressed, capsys))
        # The path column names the logical document on every layout.
        paths = json.loads(
            _query_json("SELECT trajectory_path FROM sessions ORDER BY 1", compressed, capsys)
        )
        assert [row["trajectory_path"] for row in paths] == [
            str(compressed / "sessions" / sid / "trajectory.json") for sid in (SESSION_A, SESSION_B)
        ]

    def test_a_corpus_holding_both_generations_reads_every_session(
        self, source_root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """One loader: a session stored as an ATIF v1 trajectory beside one stored as a v2 document."""
        corpus = tmp_path / "corpus"
        _materialize(source_root, corpus, capsys)
        to_legacy_layout(corpus, SESSION_A)
        rows = json.loads(
            _query_json(
                "SELECT session_id, trajectory_path, step_count FROM sessions ORDER BY 1",
                corpus,
                capsys,
            )
        )
        sessions = corpus / "sessions"
        assert [(row["session_id"], row["trajectory_path"]) for row in rows] == [
            (SESSION_A, str(sessions / SESSION_A / "trajectory.json")),
            (SESSION_B, str(sessions / SESSION_B / "trajectory.atif.jsonl")),
        ]
        assert all(row["step_count"] > 0 for row in rows)

    def test_old_parquet_beside_a_session_is_never_read(
        self, source_root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Every answer comes from the stored document, whatever the parquet beside it holds."""
        corpus = tmp_path / "corpus"
        _materialize(source_root, corpus, capsys)
        for session_id in (SESSION_A, SESSION_B):
            to_legacy_layout(corpus, session_id, parquet=False)
        expected = [_query_json(sql, corpus, capsys) for sql in PANEL_QUERIES]
        for session_id in (SESSION_A, SESSION_B):
            for name in PARQUET:
                (corpus / "sessions" / session_id / name).write_bytes(b"not parquet")
        for sql, before in zip(PANEL_QUERIES, expected, strict=True):
            assert _query_json(sql, corpus, capsys) == before, sql

    def test_the_sandbox_grants_no_file_of_a_session(
        self, source_root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The rows are held by the connection: injected SQL can neither read nor rewrite a session's files."""
        corpus = tmp_path / "corpus"
        _materialize(source_root, corpus, capsys)
        to_legacy_layout(corpus, SESSION_A)
        target = corpus / "sessions" / SESSION_A / "session_events.parquet"
        assert stat.S_IMODE(target.stat().st_mode) == 0o444
        before = target.read_bytes()
        document = corpus / "sessions" / SESSION_B / "trajectory.atif.jsonl.zst"

        for statement in (
            f"SELECT count(*) AS n FROM read_parquet('{target}')",
            f"SELECT content FROM read_text('{document}')",
            f"COPY (SELECT 1 AS a) TO '{target}' (USE_TMP_FILE false)",
            f"COPY (SELECT 1 AS a) TO '{target}'",
            f"COPY (SELECT 1 AS a) TO '{target.with_name('pwned.parquet')}'",
        ):
            with pytest.raises(SystemExit) as excinfo:
                query(statement, corpus_root=corpus, lake=False, fmt=OutputFormat.JSON)
            assert excinfo.value.code == EXIT_CODES["runtime_error"], statement
            capsys.readouterr()
        assert target.read_bytes() == before
        assert not target.with_name("pwned.parquet").exists()


class TestPerSessionMemoryHint:
    """A per-session query that runs out of memory points at the lake.

    The per-session path holds each document it reads in memory, so a full
    scan of a large compressed corpus can exceed the query cap; the error
    must name the fix.
    """

    def test_an_out_of_memory_error_on_the_per_session_path_names_the_lake(
        self,
        source_root: Path,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import duckdb

        import atif_cli.app as app_mod

        corpus = tmp_path / "corpus"
        _materialize(source_root, corpus, capsys)

        def out_of_memory(*_args: object, **_kwargs: object) -> None:
            msg = "could not allocate block"
            raise duckdb.OutOfMemoryException(msg)

        monkeypatch.setattr(app_mod, "emit_cursor", out_of_memory)
        with pytest.raises(SystemExit) as excinfo:
            query(
                "SELECT count(*) FROM tool_calls",
                corpus_root=corpus,
                lake=False,
                fmt=OutputFormat.JSON,
            )
        assert excinfo.value.code == EXIT_CODES["runtime_error"]
        error = json.loads(capsys.readouterr().err.strip().splitlines()[-1])["error"]
        assert error["hint"] == app_mod.PER_SESSION_MEMORY_HINT

    def test_other_errors_and_the_lake_path_keep_their_hint(self) -> None:
        import duckdb

        from atif_cli.app import _per_session_memory_hint
        from atif_cli.errors import ClassifiedError

        err = ClassifiedError(kind="runtime_error", exit_code=70, message="m")
        oom = duckdb.OutOfMemoryException("x")
        assert _per_session_memory_hint(err, oom, object()) is err
        assert _per_session_memory_hint(err, duckdb.InvalidInputException("x"), None) is err
        assert _per_session_memory_hint(err, oom, None).hint is not None

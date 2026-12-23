# SPDX-License-Identifier: Apache-2.0

"""The staged ``session_events.parquet``: the one typed file a session's document does not make.

A session's steps, calls and results are staged as spine rows. Its session
events come from the ``session_events.jsonl`` sidecar, and
:class:`~atif_duck.infrastructure.columnar.ColumnarArtifactProducer` types
them: these tests hold the file's columns to the catalog, its rows to the
sidecar's lines, and its mode to read-only.
"""

from __future__ import annotations

import json
import stat
from pathlib import Path

import duckdb
from duck_fixtures import CODEX_SESSION_ID, SESSION_IDS, build_corpus, write_codex_session

from atif_duck.domain.catalog import VIEW_SCHEMA
from atif_duck.domain.columnar import (
    COLUMNAR_FILENAMES,
    COLUMNAR_SCHEMAS,
    SESSION_EVENTS_PARQUET,
    columnar_paths,
)
from atif_duck.infrastructure.columnar import ColumnarArtifactProducer

ALL_SESSION_IDS = (*SESSION_IDS, CODEX_SESSION_ID)


def write_three_sessions(root: Path) -> Path:
    """The two Claude Code sessions and the Codex one under ``root``."""
    build_corpus(root)
    write_codex_session(root)
    return root


def write_old_layout_parquet(corpus_root: Path, session_ids: tuple[str, ...]) -> list[Path]:
    """Leave the five files of the old layout in each session's directory, holding no parquet.

    An older materialize wrote them as a cache of the views' rows. No reader
    opens them now, so their bytes do not matter; a reader that did open one
    would fail on these.
    """
    written: list[Path] = []
    for session_id in session_ids:
        for path in columnar_paths(corpus_root / "sessions" / session_id):
            path.write_bytes(b"not a parquet file")
            written.append(path)
    return written


def _staged_events(tmp_path: Path, events_path: Path | None) -> Path:
    target = tmp_path / "staged"
    target.mkdir(parents=True)
    ColumnarArtifactProducer(durable=False).produce_events(
        target, session_id=SESSION_IDS[0], events_path=events_path
    )
    return target / SESSION_EVENTS_PARQUET


class TestEventsProducer:
    def test_it_writes_the_events_file_alone_and_read_only(self, tmp_path: Path) -> None:
        root = build_corpus(tmp_path / "corpus")
        staged = _staged_events(
            tmp_path, root / "sessions" / SESSION_IDS[0] / "session_events.jsonl"
        )
        assert [path.name for path in staged.parent.iterdir()] == [SESSION_EVENTS_PARQUET]
        assert stat.S_IMODE(staged.stat().st_mode) == 0o444

    def test_the_files_columns_are_the_views(self, tmp_path: Path) -> None:
        root = build_corpus(tmp_path / "corpus")
        staged = _staged_events(
            tmp_path, root / "sessions" / SESSION_IDS[0] / "session_events.jsonl"
        )
        described = duckdb.connect().execute(
            "DESCRIBE SELECT * FROM read_parquet(?)", [str(staged)]
        )
        columns = tuple((str(row[0]), str(row[1])) for row in described.fetchall())
        assert columns == VIEW_SCHEMA["session_events"] == COLUMNAR_SCHEMAS[SESSION_EVENTS_PARQUET]

    def test_every_line_of_the_sidecar_is_a_row(self, tmp_path: Path) -> None:
        root = build_corpus(tmp_path / "corpus")
        sidecar = root / "sessions" / SESSION_IDS[0] / "session_events.jsonl"
        lines = [json.loads(line) for line in sidecar.read_text().splitlines() if line.strip()]
        staged = _staged_events(tmp_path, sidecar)
        rows = (
            duckdb.connect()
            .execute(
                "SELECT session_id, seq, event_type, subtype FROM read_parquet(?) ORDER BY seq",
                [str(staged)],
            )
            .fetchall()
        )
        assert lines
        assert rows == [
            (SESSION_IDS[0], line["seq"], line["event_type"], line.get("subtype")) for line in lines
        ]

    def test_a_compressed_sidecar_reads_to_the_same_rows(self, tmp_path: Path) -> None:
        import zstandard

        root = build_corpus(tmp_path / "corpus")
        sidecar = root / "sessions" / SESSION_IDS[0] / "session_events.jsonl"
        compressed = tmp_path / "session_events.jsonl.zst"
        compressed.write_bytes(zstandard.ZstdCompressor().compress(sidecar.read_bytes()))
        plain = _staged_events(tmp_path / "plain", sidecar)
        packed = _staged_events(tmp_path / "zst", compressed)
        con = duckdb.connect()
        read = "SELECT * FROM read_parquet(?) ORDER BY ALL"
        assert (
            con.execute(read, [str(packed)]).fetchall()
            == con.execute(read, [str(plain)]).fetchall()
        )

    def test_no_sidecar_is_an_empty_typed_file(self, tmp_path: Path) -> None:
        staged = _staged_events(tmp_path, None)
        assert duckdb.connect().execute(
            "SELECT count(*) FROM read_parquet(?)", [str(staged)]
        ).fetchone() == (0,)


def test_the_old_layouts_five_names_are_still_known() -> None:
    """``corpus slim`` finds an old-layout session's parquet by these names."""
    assert COLUMNAR_FILENAMES == (
        "session.parquet",
        "steps.parquet",
        "tool_calls.parquet",
        "tool_results.parquet",
        "session_events.parquet",
    )

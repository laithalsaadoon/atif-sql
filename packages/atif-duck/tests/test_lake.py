# SPDX-License-Identifier: Apache-2.0

"""The DuckLake writer, reader, verifier and maintenance (atif_duck.*.lake).

The views over the lake are covered where the views are: every view test
module takes its connection through ``duck_fixtures.register_via``, which
runs it over the per-session artifacts and over a lake loaded from them.
This module covers what only the lake has: its schema identity, the sink's
per-session replace, the published reader catalog, the writer lock, rebuild,
verify and compact.
"""

from __future__ import annotations

import contextlib
import errno
import gc
import json
import os
import shutil
from collections.abc import Generator
from pathlib import Path
from typing import Any

import duckdb
import pytest
from duck_fixtures import SESSION_IDS, build_corpus, write_codex_session, write_document_records
from spine_fixtures import META_RECORD, step_record, trajectory_record

from atif_duck.domain import atif_v2, lake as lake_domain
from atif_duck.domain.catalog import VIEW_SCHEMA
from atif_duck.domain.lake import (
    LAKE_ALIAS,
    LAKE_SCHEMA_VERSION,
    LAKE_TABLES,
    lake_schema_digest,
)
from atif_duck.domain.raw_readers import EDGE_COLUMNS, META_COLUMNS
from atif_duck.domain.spine import SPINE_TABLE_NAMES, SPINE_TABLES
from atif_duck.infrastructure import lake as lake_mod
from atif_duck.infrastructure.lake import (
    DuckLakeSessionSink,
    LakeCorpus,
    LakeCorpusConflictError,
    LakeLayout,
    LakeLockTimeoutError,
    LakeReader,
    LakeUnavailable,
    SessionStagingError,
    attach_lake_for_query,
    compact_lake,
    lake_status,
    rebuild_lake,
    verify_lake,
    writer_lock,
)
from atif_duck.infrastructure.registry import register, register_raw

#: The pinned identity of the lake schema. A change to any shape the lake
#: derives from (the catalog's step views, the raw reader columns, a
#: partition spec) moves the digest. Decide whether the change also needs
#: LAKE_SCHEMA_VERSION bumped, then re-pin: a lake recording another digest is
#: rebuilt by the next materialize, so the digest alone already forces the
#: rebuild; the version is for a change the definitions do not show.
PINNED_SCHEMA = (2, "54ed132ad86f2bb107353c3b35343f8b9ae827659da788b65ce91cae34089f60")


def _corpus(root: Path) -> LakeCorpus:
    return LakeCorpus(root=build_corpus(root), agent="claude-code")


def _lake(tmp_path: Path, *corpora: LakeCorpus) -> LakeLayout:
    layout = LakeLayout(tmp_path / "lake")
    rebuild_lake(layout, list(corpora))
    return layout


def _rows(con: duckdb.DuckDBPyConnection, sql: str, params: list[Any] | None = None) -> list[Any]:
    return con.execute(sql, params or []).fetchall()


def _reader(
    layout: LakeLayout, corpus_root: Path, *, all_corpora: bool = False
) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    reader = attach_lake_for_query(con, layout, corpus_root=corpus_root, all_corpora=all_corpora)
    assert isinstance(reader, LakeReader), reader
    register(con, corpus_root, lake=reader, skip_vss=True)
    return con


def _writer(layout: LakeLayout) -> duckdb.DuckDBPyConnection:
    """A raw read-write attach of the writer catalog, for tampering in tests."""
    con = duckdb.connect()
    lake_mod.load_ducklake(con)
    lake_mod._attach(con, layout.catalog_path, layout.data_dir, read_only=False)
    return con


def _publish(con: duckdb.DuckDBPyConnection, layout: LakeLayout) -> None:
    con.execute(f"DETACH {LAKE_ALIAS}")
    con.close()
    lake_mod._publish_reader_catalog(layout)


def _all_rows(con: duckdb.DuckDBPyConnection) -> dict[str, list[tuple[Any, ...]]]:
    return {
        table.name: sorted(
            _rows(con, f"SELECT * FROM {LAKE_ALIAS}.{table.name}"),
            key=repr,
        )
        for table in LAKE_TABLES
    }


# ---------------------------------------------------------------------------
# Schema: derived, pinned, recorded
# ---------------------------------------------------------------------------


class TestSchema:
    def test_the_tables_are_the_spine_then_the_sidecars(self) -> None:
        assert [table.name for table in LAKE_TABLES] == [
            *SPINE_TABLE_NAMES,
            "session_events",
            "edges",
            "loss_reports",
            "session_meta",
        ]
        for table in LAKE_TABLES:
            assert table.columns[:3] == (
                ("corpus", "VARCHAR"),
                ("agent", "VARCHAR"),
                ("session_id", "VARCHAR"),
            )

    def test_a_spine_table_carries_upstreams_columns_after_the_identity(self) -> None:
        """Upstream's columns in upstream's order, the two that collide renamed, then the lake's own."""
        by_name = {table.name: table for table in LAKE_TABLES}
        for name in SPINE_TABLE_NAMES:
            spine = SPINE_TABLES[name]
            payload = by_name[name].payload
            assert tuple((c.source, c.sql_type) for c in payload) == spine.columns
            renamed = {c.source: c.name for c in payload if c.name != c.source}
            assert renamed == {
                source: f"src_{source}"
                for source, _ in spine.columns
                if source in {"session_id", "agent"}
            }
            assert all(name.startswith("lake_") for name, _ in spine.local_columns)
        upstream = {
            name: tuple(c.source for c in by_name[name].payload)[: len(columns)]
            for name, columns in atif_v2.spine_columns().items()
        }
        assert upstream == {
            name: tuple(column for column, _ in columns)
            for name, columns in atif_v2.spine_columns().items()
        }

    def test_the_session_events_table_carries_its_views_columns_after_the_identity(self) -> None:
        by_name = {table.name: table for table in LAKE_TABLES}
        table = by_name["session_events"]
        assert table.columns[3:] == tuple(
            c for c in VIEW_SCHEMA["session_events"] if c[0] != "session_id"
        )

    def test_json_artifact_tables_carry_the_raw_reader_columns(self) -> None:
        by_name = {table.name: table for table in LAKE_TABLES}
        assert tuple((c.source, c.sql_type) for c in by_name["edges"].payload) == tuple(
            EDGE_COLUMNS.items()
        )
        # meta.json's own session_id and agent collide with the identity
        # columns, so they are stored under the prefix and read back renamed.
        meta = by_name["session_meta"].payload
        assert tuple((c.source, c.sql_type) for c in meta) == tuple(META_COLUMNS.items())
        renamed = {c.source: c.name for c in meta if c.name != c.source}
        assert renamed == {"session_id": "src_session_id", "agent": "src_agent"}

    def test_the_schema_identity_is_pinned(self) -> None:
        assert (LAKE_SCHEMA_VERSION, lake_schema_digest()) == PINNED_SCHEMA

    def test_a_column_change_moves_the_digest(self, monkeypatch: pytest.MonkeyPatch) -> None:
        before = lake_schema_digest()
        steps = next(t for t in LAKE_TABLES if t.name == "steps")
        widened = lake_domain.LakeTable(
            name=steps.name,
            relation=steps.relation,
            load_source=steps.load_source,
            key_source=steps.key_source,
            payload=(*steps.payload, lake_domain.LakeColumn("extra_col", "VARCHAR", "extra_col")),
            partition_by=steps.partition_by,
        )
        monkeypatch.setattr(
            lake_domain,
            "LAKE_TABLES",
            tuple(widened if t.name == "steps" else t for t in LAKE_TABLES),
        )
        assert lake_schema_digest() != before

    @pytest.mark.parametrize(
        ("name", "value"),
        [("LAKE_ROW_GROUP_SIZE", 122_880), ("SOURCE_ORDERED_TABLES", ("steps",))],
    )
    def test_a_file_layout_change_moves_the_digest(
        self, monkeypatch: pytest.MonkeyPatch, name: str, value: object
    ) -> None:
        """A lake written in another layout reads back slow or misordered, so it must be stale."""
        before = lake_schema_digest()
        monkeypatch.setattr(lake_domain, name, value)
        assert lake_schema_digest() != before

    def test_a_lake_records_its_identity_and_partitions_by_agent_corpus_month(
        self, tmp_path: Path
    ) -> None:
        corpus = _corpus(tmp_path / "corpus-a")
        layout = _lake(tmp_path, corpus)
        state = lake_status(layout)
        assert state.stale == ()
        assert state.schema == lake_domain.expected_lake_info()
        con = duckdb.connect()
        lake_mod.load_ducklake(con)
        lake_mod._attach(con, layout.reader_catalog_path, layout.data_dir, read_only=True)
        steps_files = [
            str(row[0])
            for row in _rows(
                con, "SELECT data_file FROM ducklake_list_files(?, 'steps')", [LAKE_ALIAS]
            )
        ]
        assert steps_files
        assert all("agent=claude-code/corpus=corpus-a/year=2026/month=" in f for f in steps_files)
        meta_files = [
            str(row[0])
            for row in _rows(
                con, "SELECT data_file FROM ducklake_list_files(?, 'session_meta')", [LAKE_ALIAS]
            )
        ]
        assert all("agent=claude-code/corpus=corpus-a/ducklake-" in f for f in meta_files)
        # Nothing is inlined into the catalog: every row lives in a data file.
        inlined = _rows(
            con,
            "SELECT count(*) FROM duckdb_tables() WHERE database_name = ? "
            "AND table_name LIKE 'ducklake_inlined_data%'",
            [lake_domain.LAKE_METADATA_ALIAS],
        )
        assert inlined == [(0,)]


# ---------------------------------------------------------------------------
# Loading: the lake holds exactly the per-session rows
# ---------------------------------------------------------------------------


class TestLoad:
    def test_a_filtered_registration_holds_only_the_named_sessions(self, tmp_path: Path) -> None:
        root = build_corpus(tmp_path / "corpus")
        con = duckdb.connect()
        register_raw(con, root, session_ids=[SESSION_IDS[1], "no-such-session", "bad id"])
        assert _rows(con, "SELECT DISTINCT session_id_path FROM v_raw_meta") == [(SESSION_IDS[1],)]
        assert _rows(con, "SELECT DISTINCT session_id FROM v_raw_steps") == [(SESSION_IDS[1],)]
        assert _rows(con, "SELECT DISTINCT session_id_path FROM v_raw_edges") == [(SESSION_IDS[1],)]
        register_raw(con, root, session_ids=[])
        for relation in ("v_raw_meta", "v_raw_steps", "v_raw_edges", "v_raw_loss_reports"):
            assert _rows(con, f"SELECT count(*) FROM {relation}") == [(0,)], relation


# ---------------------------------------------------------------------------
# The sink
# ---------------------------------------------------------------------------


def _drop_last_step(session_dir: Path) -> None:
    path = session_dir / "trajectory.json"
    trajectory = json.loads(path.read_text())
    trajectory["steps"] = trajectory["steps"][:-1]
    path.write_text(json.dumps(trajectory, separators=(",", ":")))


class TestSink:
    def test_without_a_lake_it_writes_nothing(self, tmp_path: Path) -> None:
        corpus = _corpus(tmp_path / "corpus")
        layout = LakeLayout(tmp_path / "lake")
        sink = DuckLakeSessionSink(layout)
        sink.sync_sessions(corpus_root=corpus.root, agent="claude-code", session_ids=SESSION_IDS)
        assert not layout.root.exists()
        assert sink.writes == 0

    def test_a_sync_replaces_exactly_the_named_sessions_rows(self, tmp_path: Path) -> None:
        corpus = _corpus(tmp_path / "corpus")
        layout = _lake(tmp_path, corpus)
        before = _rows(
            _reader(layout, corpus.root),
            "SELECT session_id, count(*) FROM steps GROUP BY 1 ORDER BY 1",
        )
        _drop_last_step(corpus.root / "sessions" / SESSION_IDS[0])
        _drop_last_step(corpus.root / "sessions" / SESSION_IDS[1])
        # Only the first session is handed over: the lake must change for it
        # alone, and verify must then name the second.
        DuckLakeSessionSink(layout).sync_sessions(
            corpus_root=corpus.root, agent="claude-code", session_ids=[SESSION_IDS[0]]
        )
        after = dict(
            _rows(_reader(layout, corpus.root), "SELECT session_id, count(*) FROM steps GROUP BY 1")
        )
        assert after[SESSION_IDS[0]] == dict(before)[SESSION_IDS[0]] - 1
        assert after[SESSION_IDS[1]] == dict(before)[SESSION_IDS[1]]
        report = verify_lake(layout)
        assert {m.session_id for m in report.mismatches} == {SESSION_IDS[1]}
        DuckLakeSessionSink(layout).sync_sessions(
            corpus_root=corpus.root, agent="claude-code", session_ids=[SESSION_IDS[1]]
        )
        assert verify_lake(layout).clean

    def test_a_corpus_the_lake_does_not_hold_is_loaded_whole(self, tmp_path: Path) -> None:
        first = _corpus(tmp_path / "corpus-a")
        layout = _lake(tmp_path, first)
        second_root = tmp_path / "corpus-codex"
        write_codex_session(second_root)
        DuckLakeSessionSink(layout).sync_sessions(
            corpus_root=second_root, agent="codex", session_ids=["not-even-a-session"]
        )
        state = lake_status(layout)
        assert [(name, agent, n) for name, agent, _, n in state.corpora] == [
            ("corpus-a", "claude-code", 2),
            ("corpus-codex", "codex", 1),
        ]
        assert verify_lake(layout).clean
        both = _reader(layout, first.root, all_corpora=True)
        assert _rows(
            both, "SELECT corpus, agent, count(*) FROM sessions GROUP BY 1, 2 ORDER BY 1"
        ) == [
            ("corpus-a", "claude-code", 2),
            ("corpus-codex", "codex", 1),
        ]
        scoped = _reader(layout, first.root)
        assert _rows(scoped, "SELECT DISTINCT corpus FROM sessions") == [("corpus-a",)]
        assert _rows(scoped, "SELECT count(DISTINCT session_id) FROM steps") == [(2,)]

    def test_a_stale_schema_is_rebuilt_by_the_next_sync(self, tmp_path: Path) -> None:
        corpus = _corpus(tmp_path / "corpus")
        layout = _lake(tmp_path, corpus)
        con = _writer(layout)
        con.execute(
            f"UPDATE {LAKE_ALIAS}.lake_info SET value = 'old' WHERE key = 'lake_schema_digest'"
        )
        _publish(con, layout)
        assert lake_status(layout).stale == ("lake_schema_digest",)
        refused = attach_lake_for_query(
            duckdb.connect(), layout, corpus_root=corpus.root, all_corpora=False
        )
        assert isinstance(refused, LakeUnavailable)
        assert "stale" in refused.reason
        DuckLakeSessionSink(layout).sync_sessions(
            corpus_root=corpus.root, agent="claude-code", session_ids=[SESSION_IDS[0]]
        )
        assert lake_status(layout).stale == ()
        assert verify_lake(layout).clean

    def test_two_roots_with_one_name_are_refused(self, tmp_path: Path) -> None:
        corpus = _corpus(tmp_path / "a" / "corpus")
        layout = _lake(tmp_path, corpus)
        other = build_corpus(tmp_path / "b" / "corpus")
        with pytest.raises(LakeCorpusConflictError):
            DuckLakeSessionSink(layout).sync_sessions(
                corpus_root=other, agent="claude-code", session_ids=[SESSION_IDS[0]]
            )
        with pytest.raises(LakeCorpusConflictError):
            rebuild_lake(layout, [corpus, LakeCorpus(other, "claude-code")])

    def test_the_lock_file_is_private_to_its_owner(self, tmp_path: Path) -> None:
        layout = LakeLayout(tmp_path / "lake")
        with writer_lock(layout, timeout_seconds=1):
            pass
        assert layout.lock_path.stat().st_mode & 0o077 == 0

    def test_a_held_writer_lock_times_the_sink_out(self, tmp_path: Path) -> None:
        corpus = _corpus(tmp_path / "corpus")
        layout = _lake(tmp_path, corpus)
        sink = DuckLakeSessionSink(layout, lock_timeout_seconds=0.3)
        with writer_lock(layout, timeout_seconds=1), pytest.raises(LakeLockTimeoutError):
            sink.sync_sessions(
                corpus_root=corpus.root, agent="claude-code", session_ids=[SESSION_IDS[0]]
            )


# ---------------------------------------------------------------------------
# Readers never wait on a writer
# ---------------------------------------------------------------------------


#: A session whose stored trajectory the ATIF SDK's v1 model refuses (no step).
REFUSED_V1 = "5e551000-0000-4000-8000-00000000bad1"
#: A session stored as an ATIF v2 document whose trajectory has no agent.
REFUSED_V2 = "5e551000-0000-4000-8000-00000000bad2"


def _write_refused_sessions(root: Path) -> None:
    """Add two sessions no loader can stage to the corpus at ``root``, each with its ``meta.json``."""
    v1_dir = root / "sessions" / REFUSED_V1
    v1_dir.mkdir(parents=True)
    trajectory = {
        "schema_version": "ATIF-v1.6",
        "session_id": REFUSED_V1,
        "agent": {"name": "claude-code", "version": "2.0.0"},
        "steps": [],
    }
    (v1_dir / "trajectory.json").write_text(json.dumps(trajectory), encoding="utf-8")
    (v1_dir / "session_events.jsonl").write_text("", encoding="utf-8")
    (v1_dir / "meta.json").write_text(
        json.dumps({"session_id": REFUSED_V1, "agent": "claude-code"}), encoding="utf-8"
    )
    agentless = trajectory_record(REFUSED_V2, "root")
    del agentless["trajectory"]["agent"]
    write_document_records(
        root, REFUSED_V2, [META_RECORD, agentless, step_record(REFUSED_V2, "root", 1, "user")]
    )


def _session_ids(con: duckdb.DuckDBPyConnection) -> dict[str, set[str]]:
    """Which sessions each lake table holds a row for."""
    return {
        table.name: {
            row[0]
            for row in _rows(con, f"SELECT DISTINCT session_id FROM {LAKE_ALIAS}.{table.name}")
        }
        for table in LAKE_TABLES
    }


class TestRefusedSessions:
    """A session whose document cannot be staged is left out, named and counted; the rest loads."""

    def test_a_rebuild_loads_every_other_session_and_reports_the_refused_ones(
        self, tmp_path: Path
    ) -> None:
        corpus = _corpus(tmp_path / "corpus")
        _write_refused_sessions(corpus.root)
        layout = LakeLayout(tmp_path / "lake")
        report = rebuild_lake(layout, [corpus])
        assert report.corpora == (("corpus", "claude-code", len(SESSION_IDS)),)
        assert [(r.corpus, r.session_id) for r in report.refused] == [
            ("corpus", REFUSED_V1),
            ("corpus", REFUSED_V2),
        ]
        v1_reason, v2_reason = (r.reason for r in report.refused)
        assert "not an ATIF v1 trajectory the SDK can upgrade" in v1_reason
        assert "not an ATIF document the SDK can read" in v2_reason
        # A refused session has no row in any table: not a step, not a meta row, not an edge.
        held = _session_ids(_writer(layout))
        assert set().union(*held.values()) == set(SESSION_IDS)
        assert held["session_meta"] == set(SESSION_IDS)
        con = _reader(layout, corpus.root)
        assert _rows(con, "SELECT count(*) FROM sessions") == [(len(SESSION_IDS),)]

    def test_verify_reports_a_refused_session_as_a_difference(self, tmp_path: Path) -> None:
        corpus = _corpus(tmp_path / "corpus")
        _write_refused_sessions(corpus.root)
        layout = _lake(tmp_path, corpus)
        report = verify_lake(layout)
        assert not report.clean
        assert {r.session_id for r in report.refused} == {REFUSED_V1, REFUSED_V2}
        # The lake holds no row of either, and neither do the staged artifacts:
        # without the refusals this comparison would come back clean.
        assert report.mismatches == ()
        assert dict(report.corpora) == {"corpus": len(SESSION_IDS) + 2}

    def test_a_sync_removes_a_session_that_stopped_loading_and_takes_the_rest(
        self, tmp_path: Path
    ) -> None:
        corpus = _corpus(tmp_path / "corpus")
        layout = _lake(tmp_path, corpus)
        first, second = SESSION_IDS[:2]
        broken = corpus.root / "sessions" / first / "trajectory.json"
        document = json.loads(broken.read_text(encoding="utf-8"))
        document["steps"] = []
        broken.write_text(json.dumps(document), encoding="utf-8")
        _drop_last_step(corpus.root / "sessions" / second)
        sink = DuckLakeSessionSink(layout)
        sink.sync_sessions(corpus_root=corpus.root, agent="claude-code", session_ids=SESSION_IDS)
        assert [(r.corpus, r.session_id) for r in sink.refused] == [("corpus", first)]
        held = _session_ids(_writer(layout))
        assert set().union(*held.values()) == {second}
        # The session loads again: the next sync takes it, and it is off the list.
        document["steps"] = [
            {
                "step_id": 1,
                "source": "user",
                "message": "again",
                "timestamp": "2026-08-20T10:00:00Z",
            }
        ]
        broken.write_text(json.dumps(document), encoding="utf-8")
        sink.sync_sessions(corpus_root=corpus.root, agent="claude-code", session_ids=[first])
        assert sink.refused == []
        assert verify_lake(layout).clean

    @staticmethod
    def _document_corpus(root: Path) -> LakeCorpus:
        """A corpus of two sessions, each stored as an ATIF v2 document."""
        for session_id in ("kept", "unread"):
            write_document_records(
                root,
                session_id,
                [
                    META_RECORD,
                    trajectory_record(session_id, "root"),
                    step_record(session_id, "root", 1),
                ],
            )
        return LakeCorpus(root=root, agent="atif")

    @pytest.mark.parametrize(
        "error",
        [
            PermissionError(errno.EACCES, "Permission denied"),
            OSError(errno.EIO, "Input/output error"),
            OSError(errno.EMFILE, "Too many open files"),
            FileNotFoundError(errno.ENOENT, "No such file or directory"),
        ],
        ids=["EACCES", "EIO", "EMFILE", "ENOENT"],
    )
    def test_a_stored_document_the_machine_cannot_read_stops_the_sync_and_keeps_its_rows(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: OSError
    ) -> None:
        """A failed read says nothing against the document: no refusal, and no row is deleted."""
        corpus = self._document_corpus(tmp_path / "ingest")
        layout = _lake(tmp_path, corpus)
        before = _all_rows(_writer(layout))
        document = corpus.root / "sessions" / "unread" / "trajectory.atif.jsonl"
        real_open = Path.open

        def failing_open(path: Path, *args: Any, **kwargs: Any) -> Any:
            if path == document:
                raise error
            return real_open(path, *args, **kwargs)

        sink = DuckLakeSessionSink(layout)
        with monkeypatch.context() as patched:
            patched.setattr(Path, "open", failing_open)
            with pytest.raises(SessionStagingError, match="session unread") as info:
                sink.sync_sessions(
                    corpus_root=corpus.root, agent="atif", session_ids=["kept", "unread"]
                )
        assert type(error).__name__ in str(info.value)
        assert sink.refused == []
        assert _all_rows(_writer(layout)) == before
        # The read works again: the next sync takes the session, and nothing was lost meanwhile.
        sink.sync_sessions(corpus_root=corpus.root, agent="atif", session_ids=["kept", "unread"])
        assert sink.refused == []
        assert verify_lake(layout).clean

    def test_a_stored_document_the_reader_read_and_cannot_load_is_refused_and_its_rows_go(
        self, tmp_path: Path
    ) -> None:
        """What the file holds is not a document: that is a refusal, the same on every read."""
        corpus = self._document_corpus(tmp_path / "ingest")
        layout = _lake(tmp_path, corpus)
        document = corpus.root / "sessions" / "unread" / "trajectory.atif.jsonl"
        document.write_text("no document at all\n", encoding="utf-8")
        sink = DuckLakeSessionSink(layout)
        sink.sync_sessions(corpus_root=corpus.root, agent="atif", session_ids=["kept", "unread"])
        assert [(r.corpus, r.session_id) for r in sink.refused] == [("ingest", "unread")]
        held = _session_ids(_writer(layout))
        assert set().union(*held.values()) == {"kept"}

    def test_a_session_with_no_stored_document_is_refused(self, tmp_path: Path) -> None:
        """A missing document is what the corpus holds, not a failed read."""
        corpus = self._document_corpus(tmp_path / "ingest")
        (corpus.root / "sessions" / "unread" / "trajectory.atif.jsonl").unlink()
        reason = lake_mod._stage_session(corpus.root, tmp_path / "staged", "unread")
        assert reason == "the session has no stored trajectory or document"

    @staticmethod
    @contextlib.contextmanager
    def _unreadable(document: Path, error: OSError) -> Generator[None]:
        """While the block runs, the operating system fails every read of ``document`` with ``error``."""
        real_open = Path.open

        def failing_open(path: Path, *args: Any, **kwargs: Any) -> Any:
            if path == document:
                raise error
            return real_open(path, *args, **kwargs)

        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(Path, "open", failing_open)
            yield

    @pytest.mark.parametrize(
        "error",
        [
            PermissionError(errno.EACCES, "Permission denied"),
            OSError(errno.EIO, "Input/output error"),
            OSError(errno.EMFILE, "Too many open files"),
            FileNotFoundError(errno.ENOENT, "No such file or directory"),
        ],
        ids=["EACCES", "EIO", "EMFILE", "ENOENT"],
    )
    def test_a_rebuild_into_a_fresh_lake_leaves_out_a_document_it_cannot_read_and_names_it(
        self, tmp_path: Path, error: OSError
    ) -> None:
        """A fresh lake holds no row to protect: the rebuild finishes, and says what it lacks."""
        corpus = self._document_corpus(tmp_path / "ingest")
        document = corpus.root / "sessions" / "unread" / "trajectory.atif.jsonl"
        layout = LakeLayout(tmp_path / "lake")
        with self._unreadable(document, error):
            report = rebuild_lake(layout, [corpus])
        assert report.corpora == (("ingest", "atif", 1),)
        assert report.session_ids == {"ingest": ("kept",)}
        [left_out] = report.refused
        assert (left_out.corpus, left_out.session_id, left_out.unread) == ("ingest", "unread", True)
        assert left_out.reason.startswith("the stored document could not be read: ")
        assert type(error).__name__ in left_out.reason
        held = _session_ids(_writer(layout))
        assert set().union(*held.values()) == {"kept"}
        # The corpus holds the session and the lake does not: a difference, not a clean lake.
        assert not verify_lake(layout).clean
        # The read works again: the next rebuild takes the session.
        assert rebuild_lake(layout, [corpus]).refused == ()
        assert verify_lake(layout).clean

    def test_a_registration_that_reads_no_lake_leaves_a_document_it_cannot_read_unstaged(
        self, tmp_path: Path
    ) -> None:
        """The connection holds the other session's rows, and the caller is told which one it lacks."""
        corpus = self._document_corpus(tmp_path / "ingest")
        document = corpus.root / "sessions" / "unread" / "trajectory.atif.jsonl"
        con = duckdb.connect()
        with self._unreadable(document, PermissionError(errno.EACCES, "Permission denied")):
            sources = register_raw(con, corpus.root)
        assert sources.staged_session_ids == ("kept",)
        assert sources.unstaged_session_ids == ("unread",)
        assert _rows(con, "SELECT session_id_path FROM v_raw_meta") == [("kept",)]

    def test_verify_reports_a_document_it_cannot_read_as_a_difference_and_changes_nothing(
        self, tmp_path: Path
    ) -> None:
        corpus = self._document_corpus(tmp_path / "ingest")
        layout = _lake(tmp_path, corpus)
        before = _all_rows(_writer(layout))
        document = corpus.root / "sessions" / "unread" / "trajectory.atif.jsonl"
        with self._unreadable(document, PermissionError(errno.EACCES, "Permission denied")):
            report = verify_lake(layout)
        assert not report.clean
        assert [(r.session_id, r.unread) for r in report.refused] == [("unread", True)]
        assert _all_rows(_writer(layout)) == before

    @pytest.mark.parametrize("plan", ["rebuild", "load_corpus"])
    def test_a_sync_that_writes_a_fresh_lake_without_an_unread_session_keeps_it_owed(
        self, tmp_path: Path, plan: str
    ) -> None:
        """The lake ends current and holds every other session; the unread one is handed over again."""
        corpus = self._document_corpus(tmp_path / "ingest")
        if plan == "rebuild":
            layout = _lake(tmp_path, corpus)
            con = _writer(layout)
            con.execute(
                f"UPDATE {LAKE_ALIAS}.lake_info SET value = 'old' WHERE key = 'lake_schema_digest'"
            )
            _publish(con, layout)
        else:
            layout = _lake(tmp_path, _corpus(tmp_path / "corpus"))
        document = corpus.root / "sessions" / "unread" / "trajectory.atif.jsonl"
        sink = DuckLakeSessionSink(layout)

        def hand_over() -> None:
            sink.sync_sessions(
                corpus_root=corpus.root, agent="atif", session_ids=["kept", "unread"]
            )

        with (
            self._unreadable(document, OSError(errno.EIO, "Input/output error")),
            pytest.raises(SessionStagingError, match="session unread") as info,
        ):
            hand_over()
        assert "stays owed to the lake" in str(info.value)
        # The lake was written and published all the same: it is current and holds the rest.
        assert lake_status(layout).stale == ()
        assert sink.writes == 1
        assert sink.refused == []
        assert _rows(_reader(layout, corpus.root), "SELECT session_id FROM sessions") == [("kept",)]
        # The next pass finds a lake that holds the corpus: it stops, and deletes nothing.
        before = _all_rows(_writer(layout))
        with (
            self._unreadable(document, OSError(errno.EIO, "Input/output error")),
            pytest.raises(SessionStagingError, match="session unread"),
        ):
            hand_over()
        assert _all_rows(_writer(layout)) == before
        # The read works again: the pass after that takes the session.
        hand_over()
        assert sink.refused == []
        assert verify_lake(layout).clean

    def test_a_stale_lake_is_rebuilt_around_an_unread_session_no_pass_handed_over(
        self, tmp_path: Path
    ) -> None:
        """Not owed by this pass, so not an error of it: the sink's report names the session."""
        corpus = self._document_corpus(tmp_path / "ingest")
        layout = _lake(tmp_path, corpus)
        con = _writer(layout)
        con.execute(
            f"UPDATE {LAKE_ALIAS}.lake_info SET value = 'old' WHERE key = 'lake_schema_digest'"
        )
        _publish(con, layout)
        document = corpus.root / "sessions" / "unread" / "trajectory.atif.jsonl"
        sink = DuckLakeSessionSink(layout)
        with self._unreadable(document, OSError(errno.EIO, "Input/output error")):
            sink.sync_sessions(corpus_root=corpus.root, agent="atif", session_ids=["kept"])
        assert lake_status(layout).stale == ()
        assert [(r.session_id, r.unread) for r in sink.refused] == [("unread", True)]

    def test_a_stored_v1_trajectory_the_machine_cannot_read_is_unread_like_a_document(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Either stored form: a failed read is not a refusal, and stops only a loader that holds rows."""
        corpus = _corpus(tmp_path / "corpus")
        trajectory = corpus.root / "sessions" / SESSION_IDS[0] / "trajectory.json"
        real_read = lake_mod.read_bytes

        def failing_read(path: Path) -> bytes:
            if path == trajectory:
                raise PermissionError(errno.EACCES, "Permission denied")
            return real_read(path)

        monkeypatch.setattr(lake_mod, "read_bytes", failing_read)
        staged = tmp_path / "staged"
        reason = lake_mod._stage_session(corpus.root, staged, SESSION_IDS[0])
        assert isinstance(reason, lake_mod.UnreadReason)
        assert "trajectory.json: PermissionError" in reason
        with pytest.raises(SessionStagingError, match=f"session {SESSION_IDS[0]}"):
            lake_mod._stage_session(corpus.root, staged, SESSION_IDS[0], unread_stops=True)
        report = rebuild_lake(LakeLayout(tmp_path / "lake"), [corpus])
        assert [(r.session_id, r.unread) for r in report.refused] == [(SESSION_IDS[0], True)]
        assert report.session_ids == {"corpus": (SESSION_IDS[1],)}

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file whatever its mode")
    @pytest.mark.parametrize("workers", [1, 2])
    def test_a_pool_reports_the_same_unread_session(self, tmp_path: Path, workers: int) -> None:
        """The mark crosses the staging pool with the reason: file permissions fail the read in any process."""
        corpus = self._document_corpus(tmp_path / "ingest")
        document = corpus.root / "sessions" / "unread" / "trajectory.atif.jsonl"
        document.chmod(0)
        try:
            report = rebuild_lake(LakeLayout(tmp_path / "lake"), [corpus], stage_workers=workers)
        finally:
            document.chmod(0o644)
        assert [(r.session_id, r.unread) for r in report.refused] == [("unread", True)]
        assert "PermissionError" in report.refused[0].reason
        assert report.session_ids == {"ingest": ("kept",)}

    def test_a_stale_lake_is_rebuilt_once_around_a_refused_session(self, tmp_path: Path) -> None:
        """The pass that finds a stale lake must end with a current one, or every pass rebuilds."""
        corpus = _corpus(tmp_path / "corpus")
        layout = _lake(tmp_path, corpus)
        _write_refused_sessions(corpus.root)
        con = _writer(layout)
        con.execute(
            f"UPDATE {LAKE_ALIAS}.lake_info SET value = 'old' WHERE key = 'lake_schema_digest'"
        )
        _publish(con, layout)
        sink = DuckLakeSessionSink(layout)
        sink.sync_sessions(corpus_root=corpus.root, agent="claude-code", session_ids=[REFUSED_V1])
        assert lake_status(layout).stale == ()
        assert {r.session_id for r in sink.refused} == {REFUSED_V1, REFUSED_V2}
        assert _rows(_reader(layout, corpus.root), "SELECT count(*) FROM sessions") == [
            (len(SESSION_IDS),)
        ]

    @pytest.mark.parametrize("workers", [1, 2])
    def test_a_pool_reports_the_same_refusals(self, tmp_path: Path, workers: int) -> None:
        corpus = _corpus(tmp_path / "corpus")
        _write_refused_sessions(corpus.root)
        report = rebuild_lake(LakeLayout(tmp_path / "lake"), [corpus], stage_workers=workers)
        assert [r.session_id for r in report.refused] == [REFUSED_V1, REFUSED_V2]

    @pytest.mark.parametrize(
        ("where", "reason"),
        [
            ("message", "Lone UTF-16 surrogate"),
            ("builder", "KeyError"),
            ("typing", "ConversionException"),
        ],
    )
    def test_every_way_a_document_fails_to_stage_refuses_that_session_and_names_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str, reason: str
    ) -> None:
        """The SDK's writer, the row builder and DuckDB's typing each fail inside the same guard."""
        corpus = _corpus(tmp_path / "corpus")
        target = SESSION_IDS[0]
        if where == "message":
            path = corpus.root / "sessions" / target / "trajectory.json"
            document = json.loads(path.read_text(encoding="utf-8"))
            document["steps"][0]["message"] = "broken \ud83d text"
            path.write_text(json.dumps(document), encoding="utf-8")
        elif where == "builder":
            from atif_duck.domain import spine_rows

            real_build = spine_rows.build_rows

            def build(documents: Any, **kwargs: Any) -> Any:
                if target in str(documents[0][1]):
                    raise KeyError(target)
                return real_build(documents, **kwargs)

            monkeypatch.setattr(spine_rows, "build_rows", build)
        else:
            from atif_duck.infrastructure import spine_stage

            real_write = spine_stage.write_staged_spine

            def write(rows: Any, directory: Path, *, session_key: str) -> Any:
                if session_key == target:
                    raise duckdb.ConversionException(target)
                return real_write(rows, directory, session_key=session_key)

            monkeypatch.setattr(spine_stage, "write_staged_spine", write)
        report = rebuild_lake(LakeLayout(tmp_path / "lake"), [corpus])
        (refused,) = report.refused
        assert refused.session_id == target
        assert reason in refused.reason
        assert report.corpora == (("corpus", "claude-code", len(SESSION_IDS) - 1),)

    def test_a_stored_document_cut_short_is_refused_and_not_loaded_as_a_shorter_session(
        self, tmp_path: Path
    ) -> None:
        """A partial copy of a compressed document still decodes, to the lines before the cut."""
        import zstandard

        from atif_duck.domain.session_documents import document_text

        # The two leading records one kibibyte together and every step one
        # kibibyte, so each block of the frame ends on a line end and the cut
        # file decodes to whole records.
        opening = trajectory_record("cut", "root")
        head = len(document_text([META_RECORD, opening]).encode())
        version = opening["trajectory"]["agent"]["version"]
        opening["trajectory"]["agent"]["version"] = "1" * (len(version) + 1024 - head)
        lines = [document_text([META_RECORD, opening])]
        for number in range(1, 601):
            step = step_record("cut", "root", number, text="x", start_time="2026-03-01T10:00:00Z")
            size = len(document_text([step]).encode())
            step["step"]["content"][0]["text"] = "x" * (1 + 1024 - size)
            lines.append(document_text([step]))
        assert {len(line.encode()) for line in lines} == {1024}
        session_dir = write_document_records(tmp_path / "ingest", "cut", [META_RECORD])
        (session_dir / "trajectory.atif.jsonl").unlink()
        stored = session_dir / "trajectory.atif.jsonl.zst"
        whole = zstandard.ZstdCompressor().compress("".join(lines).encode())
        stored.write_bytes(whole)
        staged = tmp_path / "staged"
        assert lake_mod._stage_session(tmp_path / "ingest", staged, "cut") is None
        stored.write_bytes(whole[: len(whole) * 6 // 10])
        reason = lake_mod._stage_session(tmp_path / "ingest", staged, "cut")
        assert reason is not None
        assert "an incomplete zstd frame" in reason
        assert not (staged / "cut").exists()

    def test_a_document_that_holds_only_its_meta_record_is_refused(self, tmp_path: Path) -> None:
        """Nothing a view could show: staged, it would count as a session the lake holds."""
        write_document_records(tmp_path / "ingest", "empty", [META_RECORD])
        reason = lake_mod._stage_session(tmp_path / "ingest", tmp_path / "staged", "empty")
        assert reason == "the document holds no trajectory and no step"

    @pytest.mark.parametrize("error", [OSError("No space left on device"), MemoryError()])
    def test_a_failure_that_is_the_machines_stops_the_load_and_names_the_session(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: BaseException
    ) -> None:
        """Out of disk or memory is not the document's fault: refusing would empty the lake."""
        from atif_duck.infrastructure import spine_stage

        def write(*_args: object, **_kwargs: object) -> None:
            raise error

        corpus = _corpus(tmp_path / "corpus")
        layout = _lake(tmp_path, corpus)
        before = _all_rows(_writer(layout))
        monkeypatch.setattr(spine_stage, "write_staged_spine", write)
        with pytest.raises(SessionStagingError, match=f"session {SESSION_IDS[0]}"):
            rebuild_lake(layout, [corpus])
        # The lake that was there is the lake that is there.
        assert _all_rows(_writer(layout)) == before

    def test_a_staging_worker_that_dies_stops_the_load_and_names_the_batch(
        self, tmp_path: Path
    ) -> None:
        """A killed worker breaks the pool: that is a lake error with the sessions in it, not a traceback."""
        from concurrent.futures import ProcessPoolExecutor
        from concurrent.futures.process import BrokenProcessPool

        class DeadPool(ProcessPoolExecutor):
            def map(self, *_args: Any, **_kwargs: Any) -> Any:
                raise BrokenProcessPool

        corpus = _corpus(tmp_path / "corpus")
        with DeadPool(max_workers=1) as pool:
            stager = lake_mod._Stager(
                corpus_root=corpus.root, stage_root=tmp_path / "staged", pool=pool
            )
            with pytest.raises(SessionStagingError, match="a staging worker died") as info:
                stager(sorted(SESSION_IDS))
        assert all(session_id in str(info.value) for session_id in SESSION_IDS)
        assert isinstance(info.value, lake_mod.LakeError)

    def test_a_session_the_stager_does_not_return_is_in_no_relation(self, tmp_path: Path) -> None:
        corpus = _corpus(tmp_path / "corpus")
        kept, left_out = SESSION_IDS[:2]
        staged_root = tmp_path / "staged"

        def stage(session_ids: Any) -> dict[str, Path]:
            assert sorted(session_ids) == sorted(SESSION_IDS)
            assert lake_mod._stage_session(corpus.root, staged_root, kept) is None
            return {kept: staged_root / kept}

        con = duckdb.connect()
        sources = register_raw(con, corpus.root, stage_columnar=stage)
        assert sources.staged_session_ids == (kept,)
        assert sources.unstaged_session_ids == (left_out,)
        for relation in (
            "v_raw_meta",
            "v_raw_edges",
            "v_raw_loss_reports",
            "v_raw_session_events",
            "v_raw_trajectories",
            "v_raw_steps",
            "v_raw_atif_steps",
        ):
            key = (
                "session_id"
                if relation in {"v_raw_steps", "v_raw_session_events"}
                else "session_id_path"
            )
            ids = {row[0] for row in _rows(con, f"SELECT DISTINCT {key} FROM {relation}")}
            assert ids <= {kept}, relation
        assert _rows(con, "SELECT count(*) FROM v_raw_steps") != [(0,)]

    @pytest.mark.parametrize("found_enabled", [True, False])
    def test_the_collector_is_paused_while_a_session_is_staged_and_left_as_found(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, found_enabled: bool
    ) -> None:
        corpus = _corpus(tmp_path / "corpus")
        seen: list[bool] = []
        stage_files = lake_mod._stage_files

        def watched(corpus_root: Path, target: Path, session_id: str) -> None:
            seen.append(gc.isenabled())
            stage_files(corpus_root, target, session_id)

        monkeypatch.setattr(lake_mod, "_stage_files", watched)
        was_enabled = gc.isenabled()
        try:
            if found_enabled:
                gc.enable()
            else:
                gc.disable()
            assert lake_mod._stage_session(corpus.root, tmp_path / "staged", SESSION_IDS[0]) is None
            assert seen == [False]
            assert gc.isenabled() is found_enabled
            # A session that is refused leaves the collector as it was found too.
            assert lake_mod._stage_session(corpus.root, tmp_path / "staged", "no-such-session")
            assert gc.isenabled() is found_enabled
        finally:
            if was_enabled:
                gc.enable()
            else:
                gc.disable()

    def test_the_rows_staged_with_the_collector_paused_are_the_ones_staged_with_it_running(
        self, tmp_path: Path
    ) -> None:
        corpus = _corpus(tmp_path / "corpus")
        running, paused = tmp_path / "running", tmp_path / "paused"
        con = duckdb.connect()
        assert gc.isenabled()
        for session_id in SESSION_IDS:
            lake_mod._stage_files(corpus.root, running / session_id, session_id)
            assert lake_mod._stage_session(corpus.root, paused, session_id) is None
            names = sorted(path.name for path in (running / session_id).iterdir())
            assert names == sorted(path.name for path in (paused / session_id).iterdir())
            for name in names:
                rows = [
                    _rows(con, f"SELECT * FROM read_parquet('{root / session_id / name}')")
                    for root in (running, paused)
                ]
                assert rows[0] == rows[1], name
                assert rows[0] or name != "atif_steps.parquet"

    def test_a_v1_session_is_staged_as_its_spine_rows_and_its_events(self, tmp_path: Path) -> None:
        """The trajectory is typed once, as spine rows; the events come from their sidecar."""
        corpus = _corpus(tmp_path / "corpus")
        staged = tmp_path / "staged"
        assert lake_mod._stage_session(corpus.root, staged, SESSION_IDS[0]) is None
        assert sorted(path.name for path in (staged / SESSION_IDS[0]).iterdir()) == [
            "atif_actions.parquet",
            "atif_extensions.parquet",
            "atif_sessions.parquet",
            "atif_steps.parquet",
            "atif_trajectories.parquet",
            "session_events.parquet",
        ]


class TestConcurrentReader:
    def test_a_reader_during_an_open_write_sees_the_last_published_state(
        self, tmp_path: Path
    ) -> None:
        corpus = _corpus(tmp_path / "corpus")
        layout = _lake(tmp_path, corpus)
        writer = _writer(layout)
        writer.execute("BEGIN TRANSACTION")
        writer.execute(f"DELETE FROM {LAKE_ALIAS}.steps WHERE session_id = ?", [SESSION_IDS[0]])
        # The write is open on catalog.duckdb; a reader attaches the published
        # copy and sees every step.
        during = _reader(layout, corpus.root)
        assert _rows(during, "SELECT count(DISTINCT session_id) FROM steps") == [(2,)]
        writer.execute("COMMIT")
        _publish(writer, layout)
        # The reader that attached before the publish keeps its snapshot; a
        # new one sees the commit.
        assert _rows(during, "SELECT count(DISTINCT session_id) FROM steps") == [(2,)]
        after = _reader(layout, corpus.root)
        assert _rows(after, "SELECT count(DISTINCT session_id) FROM steps") == [(1,)]

    def test_the_reader_catalog_is_read_only_on_disk(self, tmp_path: Path) -> None:
        layout = _lake(tmp_path, _corpus(tmp_path / "corpus"))
        assert layout.reader_catalog_path.stat().st_mode & 0o222 == 0


# ---------------------------------------------------------------------------
# The query-side attach
# ---------------------------------------------------------------------------


class TestAttachForQuery:
    def test_no_lake_is_a_reason_not_an_error(self, tmp_path: Path) -> None:
        corpus = _corpus(tmp_path / "corpus")
        result = attach_lake_for_query(
            duckdb.connect(),
            LakeLayout(tmp_path / "none"),
            corpus_root=corpus.root,
            all_corpora=False,
        )
        assert isinstance(result, LakeUnavailable)
        assert "no lake" in result.reason

    def test_a_corpus_the_lake_does_not_hold_falls_back(self, tmp_path: Path) -> None:
        layout = _lake(tmp_path, _corpus(tmp_path / "corpus-a"))
        other = build_corpus(tmp_path / "corpus-b")
        result = attach_lake_for_query(
            duckdb.connect(), layout, corpus_root=other, all_corpora=False
        )
        assert isinstance(result, LakeUnavailable)
        assert "no corpus 'corpus-b'" in result.reason

    def test_a_same_named_corpus_elsewhere_falls_back(self, tmp_path: Path) -> None:
        layout = _lake(tmp_path, _corpus(tmp_path / "a" / "corpus"))
        moved = build_corpus(tmp_path / "b" / "corpus")
        result = attach_lake_for_query(
            duckdb.connect(), layout, corpus_root=moved, all_corpora=False
        )
        assert isinstance(result, LakeUnavailable)

    def test_grants_name_every_live_data_and_delete_file(self, tmp_path: Path) -> None:
        corpus = _corpus(tmp_path / "corpus")
        layout = _lake(tmp_path, corpus)
        _drop_last_step(corpus.root / "sessions" / SESSION_IDS[0])
        DuckLakeSessionSink(layout).sync_sessions(
            corpus_root=corpus.root, agent="claude-code", session_ids=[SESSION_IDS[0]]
        )
        con = duckdb.connect()
        reader = attach_lake_for_query(con, layout, corpus_root=corpus.root, all_corpora=False)
        assert isinstance(reader, LakeReader)
        on_disk = set(layout.data_dir.rglob("*.parquet"))
        assert reader.grants
        assert set(reader.grants) <= on_disk
        # The sync's DELETE left delete files, and a scan must open them too.
        assert any(p.name.endswith("-delete.parquet") for p in reader.grants)


# ---------------------------------------------------------------------------
# Verify
# ---------------------------------------------------------------------------


class TestVerify:
    def test_a_fresh_lake_verifies_clean(self, tmp_path: Path) -> None:
        corpus = _corpus(tmp_path / "corpus")
        report = verify_lake(_lake(tmp_path, corpus))
        assert report.clean
        assert report.corpora == (("corpus", 2),)

    def test_a_row_missing_from_the_lake_is_named(self, tmp_path: Path) -> None:
        corpus = _corpus(tmp_path / "corpus")
        layout = _lake(tmp_path, corpus)
        con = _writer(layout)
        con.execute(
            f"DELETE FROM {LAKE_ALIAS}.actions WHERE session_id = ? AND lake_step_id = 2",
            [SESSION_IDS[0]],
        )
        _publish(con, layout)
        report = verify_lake(layout)
        assert not report.clean
        assert {(m.table, m.session_id) for m in report.mismatches} == {("actions", SESSION_IDS[0])}

    def test_a_changed_value_with_the_same_row_count_is_named(self, tmp_path: Path) -> None:
        corpus = _corpus(tmp_path / "corpus")
        layout = _lake(tmp_path, corpus)
        edges = corpus.root / "sessions" / SESSION_IDS[1] / "edges.jsonl"
        lines = edges.read_text().splitlines()
        first = json.loads(lines[0])
        first["type"] = "tampered"
        edges.write_text("\n".join([json.dumps(first), *lines[1:]]) + "\n")
        report = verify_lake(layout)
        assert [
            (m.table, m.session_id, m.artifact_rows, m.lake_rows) for m in report.mismatches
        ] == [("edges", SESSION_IDS[1], len(lines), len(lines))]

    def test_a_stale_lake_does_not_verify(self, tmp_path: Path) -> None:
        corpus = _corpus(tmp_path / "corpus")
        layout = _lake(tmp_path, corpus)
        con = _writer(layout)
        con.execute(
            f"UPDATE {LAKE_ALIAS}.lake_info SET value = '0' WHERE key = 'lake_schema_version'"
        )
        _publish(con, layout)
        assert verify_lake(layout).stale == ("lake_schema_version",)


# ---------------------------------------------------------------------------
# Rebuild and compact
# ---------------------------------------------------------------------------


class TestRebuildAndCompact:
    def test_rebuild_swaps_the_root_and_sweeps_dead_leftovers(self, tmp_path: Path) -> None:
        corpus = _corpus(tmp_path / "corpus")
        layout = _lake(tmp_path, corpus)
        first_files = set(layout.data_dir.rglob("*.parquet"))
        dead = layout.root.with_name(f"{layout.root.name}.rebuild-999999999")
        dead.mkdir()
        rebuild_lake(layout, [corpus])
        assert not dead.exists()
        assert not (set(layout.data_dir.rglob("*.parquet")) & first_files)
        assert [p.name for p in layout.root.parent.iterdir() if p.name.startswith("lake.")] == [
            "lake.lock"
        ]
        assert verify_lake(layout).clean

    def test_compact_merges_small_files_and_expires_old_snapshots(self, tmp_path: Path) -> None:
        corpus = _corpus(tmp_path / "corpus")
        layout = _lake(tmp_path, corpus)
        sink = DuckLakeSessionSink(layout)
        for _ in range(4):
            for session_id in SESSION_IDS:
                sink.sync_sessions(
                    corpus_root=corpus.root, agent="claude-code", session_ids=[session_id]
                )
        grown = lake_status(layout)
        report = compact_lake(layout, expire_older_than_days=0)
        assert report.files_after < report.files_before == grown.data_files
        assert report.snapshots_after < report.snapshots_before
        assert verify_lake(layout).clean
        assert lake_status(layout).data_files == report.files_after


# ---------------------------------------------------------------------------
# The writer's memory cap
# ---------------------------------------------------------------------------

#: A planted ``edges.jsonl`` of short lines, as the converter writes them. A
#: long session's file runs well past this size, of lines under 1 KB.
_PLANTED_EDGES_BYTES = 64 * 1024**2

#: The writer cap the planted corpus loads and verifies under. Measured
#: 2026-10-25 on DuckDB 2.0.0, rebuild then verify of that corpus needs
#: 207 MiB with the edges bound sized from the longest line, and 972 MiB with
#: it sized from the largest file. This sits about twice away from both.
_PLANTED_WRITER_CAP = 448 * 1024**2


def _corpus_with_large_edges(root: Path) -> LakeCorpus:
    """The contract corpus, six copies of its second session, and a 64 MiB ``edges.jsonl``."""
    build_corpus(root)
    sessions = root / "sessions"
    for index in range(6):
        session_id = f"33333333-3333-3333-3333-{index:012d}"
        target = sessions / session_id
        shutil.copytree(sessions / SESSION_IDS[1], target)
        meta = json.loads((target / "meta.json").read_text())
        meta["session_id"] = session_id
        (target / "meta.json").write_text(json.dumps(meta, separators=(",", ":")))
    edges = sessions / SESSION_IDS[0] / "edges.jsonl"
    record = json.loads(edges.read_text().splitlines()[0])
    template = json.dumps({**record, "uuid": "UUID", "parent_uuid": None}, separators=(",", ":"))
    with edges.open("a") as out:
        index = 0
        while out.tell() < _PLANTED_EDGES_BYTES:
            out.write(
                "".join(
                    template.replace('"UUID"', f'"planted-{index + n}"') + "\n"
                    for n in range(10_000)
                )
            )
            index += 10_000
    return LakeCorpus(root=root, agent="claude-code")


class TestWriterMemoryCap:
    def test_a_large_edges_file_loads_and_verifies_under_a_small_cap(self, tmp_path: Path) -> None:
        """One large ``edges.jsonl`` doesn't size the read buffers of its whole batch.

        Its bound used to follow the largest file, and DuckDB allocates every
        read buffer at twice the bound, so a batch holding the very large file
        of one long session needed more than the writer's 2 GiB cap on
        DuckDB 2.0, and ``lake rebuild`` and ``lake verify`` both ran out of
        memory. This is the same failure at a 64 MiB file and a 448 MiB cap.
        """
        corpus = _corpus_with_large_edges(tmp_path / "corpus")
        layout = LakeLayout(tmp_path / "lake")
        rebuild_lake(layout, [corpus], memory_limit_bytes=_PLANTED_WRITER_CAP)
        report = verify_lake(layout, [corpus], memory_limit_bytes=_PLANTED_WRITER_CAP)
        assert report.clean
        assert report.corpora == (("corpus", 8),)
        con = _reader(layout, corpus.root)
        try:
            planted = _rows(
                con,
                f"SELECT count(*) FROM {LAKE_ALIAS}.edges "
                "WHERE session_id = ? AND uuid LIKE 'planted-%'",
                [SESSION_IDS[0]],
            )
        finally:
            con.close()
        assert planted[0][0] > _PLANTED_EDGES_BYTES // 1024


class _ThreadsAtMaintenance:
    """A writer connection that records DuckDB's thread count at every file merge or rewrite."""

    def __init__(self, con: duckdb.DuckDBPyConnection, seen: list[int]) -> None:
        self._con = con
        self._seen = seen

    def execute(self, sql: str, *args: Any) -> Any:
        if "merge_adjacent_files" in sql or "rewrite_data_files" in sql:
            row = self._con.execute("SELECT current_setting('threads')").fetchone()
            assert row is not None
            self._seen.append(int(row[0]))
        return self._con.execute(sql, *args)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._con, name)


def test_file_merges_and_rewrites_run_on_one_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Merging ``tool_results`` at more than one thread outgrew the writer's memory cap."""
    corpus = _corpus(tmp_path / "corpus")
    layout = _lake(tmp_path, corpus)
    seen: list[int] = []
    real = lake_mod._writer_connection  # pyright: ignore[reportPrivateUsage]

    @contextlib.contextmanager
    def recording(memory_limit_bytes: int | None) -> Generator[Any]:
        with real(memory_limit_bytes) as con:
            yield _ThreadsAtMaintenance(con, seen)

    monkeypatch.setattr(lake_mod, "_writer_connection", recording)
    rebuild_lake(layout, [corpus])
    compact_lake(layout)
    # One merge in rebuild; merge, rewrite, merge in compact.
    assert seen == [1, 1, 1, 1]
    assert verify_lake(layout).clean

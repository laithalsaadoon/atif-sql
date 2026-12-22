# SPDX-License-Identifier: Apache-2.0

"""The views every existing query reads still hold, now that the lake's base is the ATIF v2 spine.

Three things are held here:

* THE CONSUMER CONTRACT. :data:`CONSUMER_COLUMNS` pins, by name and type, the
  columns that programs outside this repository select: drill-down queries
  over a session's steps, calls and results, reads of what a person typed, a
  count of a session by its id, and a join on a tool call's id. A change that
  renames, retypes or removes one fails here before it fails there. The same
  statements run over the per-session readers and over a lake.
* EXACTNESS. A session the converter wrote reads back from the lake's
  compatibility relations row for row as the ATIF v1 readers return it: every
  column of ``v_raw_trajectories``, ``v_raw_steps``, ``v_raw_tool_calls`` and
  ``v_raw_tool_results``.
* DERIVATION. A document that never was ATIF v1 (a native v2 trajectories
  document with a subagent) fills the same views from the typed v2 fields.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pytest
from duck_fixtures import (
    SESSION_IDS,
    build_corpus,
    register_via,
    write_codex_session,
    write_document_sessions,
)
from spine_fixtures import REFERENCE_TRAJECTORIES, UPSTREAM

from atif_duck.domain.catalog import (
    ANALYTICS_MACRO_SIGNATURES,
    ANALYTICS_VIEW_SCHEMA,
    MACRO_SIGNATURES,
    VIEW_SCHEMA,
)
from atif_duck.domain.compat import RAW_COMPAT_COLUMNS
from atif_duck.domain.raw_readers import (
    RAW_STEPS,
    RAW_TOOL_CALLS,
    RAW_TOOL_RESULTS,
    RAW_TRAJECTORIES,
)
from atif_duck.infrastructure.lake import (
    LakeCorpus,
    LakeLayout,
    LakeReader,
    attach_lake_for_query,
    rebuild_lake,
    verify_lake,
)
from atif_duck.infrastructure.registry import register

MULTI_TRAJECTORY = (
    UPSTREAM
    / "conformance"
    / "v2"
    / "trajectories"
    / "valid"
    / "multi-trajectory-manifest"
    / "input.atif.jsonl"
)

#: The columns programs outside this repository select, as ``{view: {column: type}}``.
#: Collected from their queries; a view listed here keeps these names and types.
CONSUMER_COLUMNS: dict[str, dict[str, str]] = {
    # Drill-down queries: what a session did, which calls failed, what it cost.
    "steps": {
        "session_id": "VARCHAR",
        "step_id": "BIGINT",
        "ts": "TIMESTAMP",
        "source": "VARCHAR",
        "message": "VARCHAR",
        "is_sidechain": "BOOLEAN",
        "agent_id": "VARCHAR",
    },
    "tool_calls": {
        "session_id": "VARCHAR",
        "step_id": "BIGINT",
        "ts": "TIMESTAMP",
        "tool_name": "VARCHAR",
        "tool_use_id": "VARCHAR",
        "tool_input": "JSON",
    },
    "tool_results": {
        "session_id": "VARCHAR",
        "step_id": "BIGINT",
        "ts": "TIMESTAMP",
        "tool_use_id": "VARCHAR",
        "content": "JSON",
        "is_error": "BOOLEAN",
        "exit_code": "BIGINT",
    },
    # Session listings, and a count of a session by its id.
    "sessions": {
        "session_id": "VARCHAR",
        "corpus": "VARCHAR",
        "cwd": "VARCHAR",
        "started_at": "TIMESTAMP",
        "agent_steps": "BIGINT",
        "model_name": "VARCHAR",
        "total_cost_usd": "DOUBLE",
        "reported_cost_usd": "DOUBLE",
    },
    "todo_state_current": {"subject": "VARCHAR", "status": "VARCHAR"},
    "loss_reports": {"records_dropped": "BIGINT", "workflow_subagent_files_found": "BIGINT"},
    "session_events": {"session_id": "VARCHAR", "ts": "TIMESTAMP", "event_type": "VARCHAR"},
    "subagents": {"parent_tool_call_id": "VARCHAR", "parent_step_id": "BIGINT"},
    # What a person typed, and how each session ended.
    "human_turns": {"session_id": "VARCHAR", "ts": "TIMESTAMP", "message": "VARCHAR"},
    "session_outcomes": {"kind": "VARCHAR", "outcome": "VARCHAR"},
}

#: The same for the views the analyze stages write, held to the catalog (the
#: catalog is held to the bound views by the analytics drift test).
CONSUMER_ANALYTICS_COLUMNS: dict[str, dict[str, str]] = {
    "user_friction": {
        "ts": "TIMESTAMP WITH TIME ZONE",
        "session_id": "VARCHAR",
        "label": "VARCHAR",
    },
    "session_goals": {"goal": "VARCHAR"},
}

#: The macros those programs call, with their parameters.
CONSUMER_MACROS: dict[str, tuple[str, ...]] = {
    "tool_rank": ("last_n_days",),
    "perceived_counts": ("since_days",),
    "perceived_examples": ("signal_name", "n"),
}

#: The join those programs depend on: a call and its result share one id.
CONSUMER_JOIN = (
    "SELECT c.tool_name, r.content, r.is_error, r.exit_code "
    "FROM tool_calls c JOIN tool_results r USING (tool_use_id)"
)


@pytest.fixture
def con(corpus_root: Path, read_path: str, shared_lakes_dir: Path) -> duckdb.DuckDBPyConnection:
    connection = duckdb.connect(":memory:")
    register_via(connection, corpus_root, read_path, lakes_dir=shared_lakes_dir, skip_vss=True)
    return connection


class TestConsumerContract:
    @pytest.mark.parametrize("view", sorted(CONSUMER_COLUMNS))
    def test_a_view_keeps_the_columns_consumers_select(
        self, con: duckdb.DuckDBPyConnection, view: str
    ) -> None:
        wanted = CONSUMER_COLUMNS[view]
        described = {
            str(row[0]): str(row[1])
            for row in con.execute(f"DESCRIBE SELECT {', '.join(wanted)} FROM {view}").fetchall()
        }
        assert described == wanted

    def test_the_catalog_says_the_same(self) -> None:
        for view, wanted in CONSUMER_COLUMNS.items():
            listed = dict(VIEW_SCHEMA[view])
            assert {name: listed.get(name) for name in wanted} == wanted, view
        for view, wanted in CONSUMER_ANALYTICS_COLUMNS.items():
            listed = dict(ANALYTICS_VIEW_SCHEMA[view])
            assert {name: listed.get(name) for name in wanted} == wanted, view
        signatures = {**MACRO_SIGNATURES, **ANALYTICS_MACRO_SIGNATURES}
        assert {name: signatures.get(name) for name in CONSUMER_MACROS} == CONSUMER_MACROS

    def test_a_call_joins_its_result_on_tool_use_id(self, con: duckdb.DuckDBPyConnection) -> None:
        rows = con.execute(CONSUMER_JOIN).fetchall()
        calls = con.execute(
            "SELECT count(*) FROM tool_calls WHERE tool_use_id IN (SELECT tool_use_id FROM tool_results)"
        ).fetchone()
        assert calls is not None
        assert rows
        assert len(rows) == calls[0]

    def test_a_session_is_found_by_its_id(self, con: duckdb.DuckDBPyConnection) -> None:
        for session_id in SESSION_IDS:
            row = con.execute(
                "SELECT count(*) AS n FROM sessions WHERE session_id = ?", [session_id]
            ).fetchone()
            assert row == (1,)

    def test_a_missing_column_fails_the_pin(self, con: duckdb.DuckDBPyConnection) -> None:
        """GUARD: the DESCRIBE the pin runs refuses a column the view does not have."""
        with pytest.raises(duckdb.Error):
            con.execute("DESCRIBE SELECT session_id, renamed_away FROM steps")


def _rows(connection: duckdb.DuckDBPyConnection, relation: str) -> list[str]:
    names = [name for name, _ in RAW_COMPAT_COLUMNS[relation]]
    if relation == RAW_TOOL_CALLS:
        names = [name for name in names if not name.startswith("canonical_")]
    return sorted(
        map(repr, connection.execute(f"SELECT {', '.join(names)} FROM {relation}").fetchall())
    )


class TestExactness:
    @pytest.mark.parametrize(
        "relation", [RAW_TRAJECTORIES, RAW_STEPS, RAW_TOOL_CALLS, RAW_TOOL_RESULTS]
    )
    def test_the_lake_returns_the_v1_readers_rows(self, tmp_path: Path, relation: str) -> None:
        """Both agents' fixture sessions, every column, through the v1 ingestion path and back."""
        root = build_corpus(tmp_path / "corpus")
        write_codex_session(root)
        per_session = duckdb.connect(":memory:")
        register_via(per_session, root, "per-session", skip_vss=True)
        # A lake of its own, beside the corpus: a shared lake is loaded from
        # a copy of the corpus, and ``trajectory_path`` names that copy.
        lake = duckdb.connect(":memory:")
        register_via(lake, root, "lake", skip_vss=True)
        expected = _rows(per_session, relation)
        assert expected
        assert _rows(lake, relation) == expected

    def test_the_canonical_columns_are_filled_only_from_the_lake(
        self, corpus_root: Path, shared_lakes_dir: Path
    ) -> None:
        per_session = duckdb.connect(":memory:")
        register_via(per_session, corpus_root, "per-session", skip_vss=True)
        lake = duckdb.connect(":memory:")
        register_via(lake, corpus_root, "lake", lakes_dir=shared_lakes_dir, skip_vss=True)
        query = f"SELECT count(*), count(canonical_type) FROM {RAW_TOOL_CALLS}"
        total, typed = per_session.execute(query).fetchone() or (0, 0)
        assert (total > 0, typed) == (True, 0)
        lake_total, lake_typed = lake.execute(query).fetchone() or (0, 0)
        assert lake_total == total
        assert lake_typed > 0


def _document_lake(tmp_path: Path, *sources: Path) -> tuple[duckdb.DuckDBPyConnection, list[str]]:
    root = tmp_path / "ingest"
    sessions: list[str] = []
    for source in sources:
        sessions.extend(write_document_sessions(root, source))
    layout = LakeLayout(tmp_path / "lake")
    corpus = LakeCorpus(root=root, agent="atif")
    rebuild_lake(layout, [corpus])
    assert verify_lake(layout).clean
    connection = duckdb.connect(":memory:")
    reader = attach_lake_for_query(connection, layout, corpus_root=root, all_corpora=False)
    assert isinstance(reader, LakeReader), reader
    register(connection, root, lake=reader, skip_vss=True)
    return connection, sessions


def _all(connection: duckdb.DuckDBPyConnection, sql: str) -> list[tuple[Any, ...]]:
    return connection.execute(sql).fetchall()


class TestNativeDocuments:
    def test_a_document_with_a_subagent_reads_as_one_session(self, tmp_path: Path) -> None:
        con, sessions = _document_lake(tmp_path, MULTI_TRAJECTORY)
        assert sessions == ["sess-multi"]
        assert _all(con, "SELECT session_id, agent, step_count, corpus FROM sessions") == [
            ("sess-multi", "coordinator", 4, "ingest")
        ]
        # Four steps in two trajectories, numbered as one sequence; the child's are sidechain.
        assert _all(
            con, "SELECT step_id, source, is_sidechain, agent_id FROM steps ORDER BY step_id"
        ) == [
            (1, "user", False, None),
            (2, "agent", False, None),
            (3, "user", True, "sub-1"),
            (4, "agent", True, "sub-1"),
        ]
        assert _all(
            con, "SELECT trajectory_id, step_id, lake_session_id FROM atif_steps ORDER BY 1, 2"
        ) == [
            ("root-1", 1, "sess-multi"),
            ("root-1", 2, "sess-multi"),
            ("sub-1", 1, "sess-multi"),
            ("sub-1", 2, "sess-multi"),
        ]
        assert _all(
            con, "SELECT agent_id, link_source, spawn_depth, step_count FROM subagents"
        ) == [("sub-1", "lineage", 1, 2)]
        assert _all(con, "SELECT count(*) FROM subagent_steps") == [(2,)]

    def test_the_reference_session_fills_calls_results_and_the_spine_views(
        self, tmp_path: Path
    ) -> None:
        con, sessions = _document_lake(tmp_path, REFERENCE_TRAJECTORIES)
        (session_id,) = sessions
        (call,) = _all(con, "SELECT session_id, tool_name, tool_use_id FROM tool_calls")
        assert call[0] == session_id
        (result,) = _all(con, CONSUMER_JOIN)
        assert result[0] == call[1]
        assert _all(
            con, "SELECT count(*) FROM atif_actions WHERE canonical.type = 'shell_command'"
        ) == [(1,)]
        assert _all(con, "SELECT action_id FROM atif_actions") == [(call[2],)]
        counts = {
            view: _all(con, f"SELECT count(*) FROM {view}")[0][0]
            for view in (
                "atif_sessions",
                "atif_trajectories",
                "atif_steps",
                "atif_actions",
                "atif_extensions",
            )
        }
        assert counts == {
            "atif_sessions": 1,
            "atif_trajectories": 2,
            "atif_steps": 4,
            "atif_actions": 1,
            "atif_extensions": 1,
        }
        # A timestamp with an offset is stored as the instant it names.
        assert _all(con, "SELECT count(*) FROM steps WHERE ts IS NOT NULL") == [(4,)]

    def test_two_documents_of_one_session_are_one_session(self, tmp_path: Path) -> None:
        """The same file stored twice changes nothing: sessions are upserted on their id."""
        con, sessions = _document_lake(tmp_path, REFERENCE_TRAJECTORIES, REFERENCE_TRAJECTORIES)
        assert len(set(sessions)) == 1
        assert _all(con, "SELECT count(*) FROM sessions") == [(1,)]
        assert _all(con, "SELECT count(*) FROM atif_steps") == [(4,)]

    def test_the_per_session_readers_leave_a_document_session_out(self, tmp_path: Path) -> None:
        """Without a lake a v2 document session is skipped, and the spine views bind empty."""
        root = build_corpus(tmp_path / "corpus")
        write_document_sessions(root, REFERENCE_TRAJECTORIES)
        connection = duckdb.connect(":memory:")
        register(connection, root, skip_vss=True)
        assert _all(connection, "SELECT count(*) FROM sessions") == [(len(SESSION_IDS),)]
        assert _all(connection, "SELECT count(*) FROM atif_steps") == [(0,)]

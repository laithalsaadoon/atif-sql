# SPDX-License-Identifier: Apache-2.0

"""The views every existing query reads still hold, now that the lake's base is the ATIF v2 spine.

Three things are held here:

* THE CONSUMER CONTRACT. :data:`CONSUMER_COLUMNS` pins, by name and type, the
  columns that programs outside this repository select: drill-down queries
  over a session's steps, calls and results, reads of what a person typed, a
  count of a session by its id, and a join on a session's tool call id. A change that
  renames, retypes or removes one fails here before it fails there. The same
  statements run over the per-session path and over a lake.
* EXACTNESS. A session stored as an ATIF v1 trajectory reads back from the
  compatibility relations, on both read paths, row for row as the ATIF v1
  readers returned it (rows frozen from the last version that had them):
  every column of ``v_raw_trajectories``, ``v_raw_steps``,
  ``v_raw_tool_calls`` and ``v_raw_tool_results``.
* DERIVATION. A document that never was ATIF v1 (a native v2 trajectories
  document with a subagent) fills the same views from the typed v2 fields.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import duckdb
import pytest
from duck_fixtures import (
    SESSION_IDS,
    build_corpus,
    codex_trajectory,
    register_via,
    write_codex_session,
    write_document_records,
    write_document_sessions,
)
from spine_fixtures import (
    META_RECORD,
    REFERENCE_TRAJECTORIES,
    UPSTREAM,
    step_record,
    tool_action,
    trajectory_record,
)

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
from atif_duck.domain.spine import EXTENSION_NAMESPACE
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

#: The join those programs depend on: a call and its result share one id
#: inside their session.
CONSUMER_JOIN = (
    "SELECT c.tool_name, r.content, r.is_error, r.exit_code "
    "FROM tool_calls c JOIN tool_results r USING (session_id, tool_use_id)"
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
            "SELECT count(*) FROM tool_calls WHERE (session_id, tool_use_id) IN "
            "(SELECT (session_id, tool_use_id) FROM tool_results)"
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


#: The rows DuckDB's JSON readers returned for the fixture corpus (the two
#: Claude Code sessions and the Codex one) from their ATIF v1 trajectories,
#: every column of the four relations but ``trajectory_path``, which names a
#: temporary directory. Frozen from the last version that had those readers:
#: a stored v1 session must read back as exactly these rows.
V1_READER_ROWS: dict[str, dict[str, list[str]]] = json.loads(
    (Path(__file__).resolve().parent / "fixtures" / "v1_reader_rows.json").read_text()
)


def _rows(connection: duckdb.DuckDBPyConnection, relation: str) -> list[str]:
    names = V1_READER_ROWS[relation]["columns"]
    return sorted(
        map(repr, connection.execute(f"SELECT {', '.join(names)} FROM {relation}").fetchall())
    )


class TestExactness:
    @pytest.mark.parametrize(
        "relation", [RAW_TRAJECTORIES, RAW_STEPS, RAW_TOOL_CALLS, RAW_TOOL_RESULTS]
    )
    @pytest.mark.parametrize("path", ["per-session", "lake"])
    def test_a_stored_v1_session_reads_as_the_v1_readers_read_it(
        self, tmp_path: Path, relation: str, path: str
    ) -> None:
        """Both agents' fixture sessions, every column, through the v1 ingestion path and back."""
        root = build_corpus(tmp_path / "corpus")
        write_codex_session(root)
        connection = duckdb.connect(":memory:")
        register_via(connection, root, path, skip_vss=True)
        assert _rows(connection, relation) == V1_READER_ROWS[relation]["rows"]

    @pytest.mark.parametrize("path", ["per-session", "lake"])
    def test_a_cached_count_above_the_input_count_reads_back(
        self, tmp_path: Path, path: str
    ) -> None:
        """A v1 producer that counts input without its cached part keeps its cached count.

        ATIF v2 makes ``input_tokens`` include the cached tokens, so the SDK's
        upgrade does not promote a v1 ``cached_tokens`` larger than
        ``prompt_tokens``: it sets the number aside under the v1 extension.
        The compatibility relations read it from there, so a stored v1
        session answers what its file says.
        """
        trajectory = codex_trajectory()
        metered = [step for step in trajectory["steps"] if step.get("metrics")]
        metered[0]["metrics"].update(prompt_tokens=2, cached_tokens=10_000)
        trajectory["final_metrics"].update(total_prompt_tokens=1_102, total_cached_tokens=11_000)
        root = tmp_path / "corpus"
        write_codex_session(root, trajectory)
        connection = duckdb.connect(":memory:")
        register_via(connection, root, path, skip_vss=True)
        cached = connection.execute(
            f"SELECT cached_tokens FROM {RAW_STEPS} WHERE prompt_tokens = 2"
        ).fetchall()
        assert cached == [(10_000,)]
        (totals,) = connection.execute(
            f"SELECT final_metrics.total_cached_tokens FROM {RAW_TRAJECTORIES}"
        ).fetchall()
        assert totals == (11_000,)

    def test_the_frozen_rows_cover_every_column_but_the_path(self) -> None:
        for relation, columns in RAW_COMPAT_COLUMNS.items():
            names = [
                name
                for name, _ in columns
                if not name.startswith("canonical_") and name != "trajectory_path"
            ]
            assert V1_READER_ROWS[relation]["columns"] == names, relation
            assert V1_READER_ROWS[relation]["rows"], relation

    def test_both_read_paths_carry_the_canonical_kind(
        self, corpus_root: Path, shared_lakes_dir: Path
    ) -> None:
        counts = []
        for path in ("per-session", "lake"):
            connection = duckdb.connect(":memory:")
            register_via(connection, corpus_root, path, lakes_dir=shared_lakes_dir, skip_vss=True)
            counts.append(
                connection.execute(
                    f"SELECT count(*), count(canonical_type) FROM {RAW_TOOL_CALLS}"
                ).fetchone()
            )
        assert counts[0] == counts[1]
        assert counts[0] is not None
        assert counts[0][0] > 0
        assert counts[0][1] > 0


def _document_lake(
    tmp_path: Path, *sources: Path, records: dict[str, list[dict[str, Any]]] | None = None
) -> tuple[duckdb.DuckDBPyConnection, list[str]]:
    """A lake over the sessions of ``sources`` and of ``records`` (``{session id: document}``)."""
    root = tmp_path / "ingest"
    sessions: list[str] = []
    for source in sources:
        sessions.extend(write_document_sessions(root, source))
    for session_id, document in (records or {}).items():
        write_document_records(root, session_id, document)
        sessions.append(session_id)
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


#: The two ways a stored document reaches the views: staged for one query, or loaded into a lake.
DOCUMENT_READ_PATHS = ("per-session", "lake")


def _document_views(
    tmp_path: Path, path: str, records: dict[str, list[dict[str, Any]]]
) -> duckdb.DuckDBPyConnection:
    """The views over the sessions of ``records``, read as ``path`` says (:data:`DOCUMENT_READ_PATHS`)."""
    root = tmp_path / "ingest"
    for session_id, document in records.items():
        write_document_records(root, session_id, document)
    connection = duckdb.connect(":memory:")
    register_via(connection, root, path, skip_vss=True)
    return connection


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
            # The document's one extension record, and what its meta record carried.
            "atif_extensions": 2,
        }
        # A timestamp with an offset is stored as the instant it names.
        assert _all(con, "SELECT count(*) FROM steps WHERE ts IS NOT NULL") == [(4,)]

    def test_two_documents_of_one_session_are_one_session(self, tmp_path: Path) -> None:
        """The same file stored twice changes nothing: sessions are upserted on their id."""
        con, sessions = _document_lake(tmp_path, REFERENCE_TRAJECTORIES, REFERENCE_TRAJECTORIES)
        assert len(set(sessions)) == 1
        assert _all(con, "SELECT count(*) FROM sessions") == [(1,)]
        assert _all(con, "SELECT count(*) FROM atif_steps") == [(4,)]

    def test_a_document_session_reads_the_same_without_a_lake(self, tmp_path: Path) -> None:
        """One loader: a v2 document beside v1 sessions is read on the per-session path too."""
        root = build_corpus(tmp_path / "corpus")
        documents = write_document_sessions(root, REFERENCE_TRAJECTORIES)
        per_session = duckdb.connect(":memory:")
        sources = register_via(per_session, root, "per-session", skip_vss=True)
        assert sources.staged_session_ids == tuple(sorted([*SESSION_IDS, *documents]))
        lake = duckdb.connect(":memory:")
        register_via(lake, root, "lake", skip_vss=True)
        assert _all(per_session, "SELECT count(*) FROM sessions") == [(len(SESSION_IDS) + 1,)]
        for view in (
            "sessions",
            "steps",
            "tool_calls",
            "tool_results",
            "atif_steps",
            "atif_actions",
        ):
            query = f"SELECT * FROM {view} ORDER BY ALL"
            rows = _all(per_session, query)
            assert rows, view
            assert _all(lake, query) == rows, view


def _tokens(prompt: int, completion: int, cost: float) -> dict[str, Any]:
    return {"input_tokens": prompt, "output_tokens": completion, "cost_usd": cost}


def _totals(prompt: int, completion: int, cost: float, steps: int) -> dict[str, Any]:
    return {
        "total_input_tokens": prompt,
        "total_output_tokens": completion,
        "total_cost_usd": cost,
        "total_steps": steps,
    }


#: A root of three steps and a self-contained fork that copies the first two
#: and adds one of its own: four native steps, one native tool call.
FORK_DOCUMENT: list[dict[str, Any]] = [
    META_RECORD,
    {
        "type": "session",
        "session_id": "fork-session",
        "session": {"final_metrics": _totals(250, 25, 0.025, 4)},
    },
    trajectory_record("fork-session", "root", final_metrics=_totals(200, 20, 0.02, 3)),
    step_record("fork-session", "root", 1, "user", "do it"),
    step_record(
        "fork-session", "root", 2, actions=[tool_action("call_1")], metrics=_tokens(100, 10, 0.01)
    ),
    step_record("fork-session", "root", 3, text="done", metrics=_tokens(100, 10, 0.01)),
    trajectory_record(
        "fork-session",
        "fork",
        parent_trajectory_id="root",
        parent_reason="fork",
        parent_step_id=2,
        trajectory_depth=1,
        final_metrics=_totals(150, 15, 0.015, 3),
    ),
    step_record(
        "fork-session",
        "fork",
        1,
        "user",
        "do it",
        original_trajectory_id="root",
        original_trajectory_reason="fork",
    ),
    step_record(
        "fork-session",
        "fork",
        2,
        actions=[tool_action("call_1")],
        metrics=_tokens(100, 10, 0.01),
        original_trajectory_id="root",
        original_trajectory_reason="fork",
    ),
    step_record("fork-session", "fork", 3, text="other way", metrics=_tokens(50, 5, 0.005)),
]


class TestCopiedSteps:
    """A step a self-contained child copied from its parent is counted once in the session."""

    def test_a_copied_step_is_not_a_row_of_the_step_level_views(self, tmp_path: Path) -> None:
        con, _ = _document_lake(tmp_path, records={"fork-session": FORK_DOCUMENT})
        assert _all(con, "SELECT message FROM steps ORDER BY step_id") == [
            ("do it",),
            ("text",),
            ("done",),
            ("other way",),
        ]
        # The session record's own totals: 250 prompt tokens, 25 completion tokens.
        assert _all(con, "SELECT sum(prompt_tokens), sum(completion_tokens) FROM steps") == [
            (250, 25)
        ]
        assert _all(con, "SELECT step_count FROM sessions") == [(4,)]
        assert _all(con, "SELECT count(*) FROM tool_calls") == [(1,)]
        assert _all(con, "SELECT count(*) FROM tool_results") == [(1,)]
        assert len(_all(con, CONSUMER_JOIN)) == 1

    def test_the_spine_views_keep_every_copy(self, tmp_path: Path) -> None:
        con, _ = _document_lake(tmp_path, records={"fork-session": FORK_DOCUMENT})
        assert _all(con, "SELECT count(*) FROM atif_steps") == [(6,)]
        assert _all(con, "SELECT count(*) FROM atif_actions") == [(2,)]
        assert _all(
            con, "SELECT count(*) FROM atif_steps WHERE original_trajectory_id IS NOT NULL"
        ) == [(2,)]


#: A root whose first call spawns a subagent, and a subagent whose own first
#: call carries the same ``action_id``: ATIF v2 asks for no more than an id
#: that is unique inside its trajectory.
SHARED_ID_DOCUMENT: list[dict[str, Any]] = [
    META_RECORD,
    trajectory_record("shared-ids", "root"),
    step_record("shared-ids", "root", 1, "user", "go", event_ids=["ev-1"]),
    step_record(
        "shared-ids",
        "root",
        2,
        event_ids=["ev-2"],
        actions=[
            tool_action(
                "call_1",
                name="invoke_subagent",
                arguments={"prompt": "review"},
                canonical={
                    "type": "subagent",
                    "subagent": {"trajectory_id": "sub", "agent_name": "reviewer"},
                },
            )
        ],
    ),
    trajectory_record(
        "shared-ids",
        "sub",
        parent_trajectory_id="root",
        parent_reason="subagent",
        parent_action_id="call_1",
        parent_step_id=2,
        trajectory_depth=1,
    ),
    step_record("shared-ids", "sub", 1, "user", "review", event_ids=["ev-1"]),
    step_record(
        "shared-ids",
        "sub",
        2,
        event_ids=["ev-3"],
        actions=[
            tool_action("call_1", arguments={"command": "pytest"}, output="1 failed", errored=True)
        ],
    ),
]


class TestSessionKeys:
    """``tool_use_id`` names one call across a session whose trajectories reuse an ``action_id``."""

    def test_a_call_joins_its_own_result_and_no_other(self, tmp_path: Path) -> None:
        con, _ = _document_lake(tmp_path, records={"shared-ids": SHARED_ID_DOCUMENT})
        assert _all(con, "SELECT step_id, tool_name, tool_use_id FROM tool_calls ORDER BY 1") == [
            (3, "invoke_subagent", "root:call_1"),
            (4, "Bash", "sub:call_1"),
        ]
        assert _all(
            con,
            "SELECT c.step_id, r.step_id, r.is_error FROM tool_calls c "
            "JOIN tool_results r USING (session_id, tool_use_id) ORDER BY 1",
        ) == [(3, 3, None), (4, 4, True)]
        assert _all(con, "SELECT action_id FROM atif_actions") == [("call_1",), ("call_1",)]

    def test_a_subagent_is_joined_to_the_call_that_spawned_it(self, tmp_path: Path) -> None:
        con, _ = _document_lake(tmp_path, records={"shared-ids": SHARED_ID_DOCUMENT})
        assert _all(con, "SELECT agent_id, parent_tool_call_id, parent_step_id FROM subagents") == [
            ("sub", "root:call_1", 3)
        ]

    def test_a_converter_session_whose_subagent_reuses_a_call_id_reads_as_before(
        self, tmp_path: Path
    ) -> None:
        """An ATIF v1 session keeps its call ids: the lake returns what the v1 readers return."""
        root = build_corpus(tmp_path / "corpus")
        session = json.loads(
            (root / "sessions" / SESSION_IDS[0] / "trajectory.json").read_text(encoding="utf-8")
        )
        reused = "toolu_02"
        assert any(
            call["tool_call_id"] == reused
            for step in session["steps"]
            if not (step.get("extra") or {}).get("agent_id")
            for call in step.get("tool_calls") or []
        ), "the fixture session's own thread makes this call"
        subagent_step = next(
            step
            for step in session["steps"]
            if (step.get("extra") or {}).get("agent_id") and step["source"] == "agent"
        )
        subagent_step["tool_calls"] = [
            {"tool_call_id": reused, "function_name": "Grep", "arguments": {"pattern": "frob"}}
        ]
        subagent_step["observation"] = {
            "results": [{"source_call_id": reused, "content": "main.py\ncli.py"}]
        }
        (root / "sessions" / SESSION_IDS[0] / "trajectory.json").write_text(
            json.dumps(session, separators=(",", ":")), encoding="utf-8"
        )
        per_session = duckdb.connect(":memory:")
        register_via(per_session, root, "per-session", skip_vss=True)
        lake = duckdb.connect(":memory:")
        register_via(lake, root, "lake", skip_vss=True)
        for relation in (RAW_TOOL_CALLS, RAW_TOOL_RESULTS, RAW_STEPS):
            assert _rows(lake, relation) == _rows(per_session, relation), relation
        ids = [row[0] for row in _all(lake, "SELECT tool_use_id FROM tool_calls")]
        assert ids.count(reused) == 2


def _task_document(session_id: str, task_number: int) -> list[dict[str, Any]]:
    """A session whose one call, ``call_1``, creates the task its result numbers ``task_number``."""
    return [
        META_RECORD,
        trajectory_record(session_id, "root"),
        step_record(session_id, "root", 1, "user", "go"),
        step_record(
            session_id,
            "root",
            2,
            actions=[
                tool_action(
                    "call_1",
                    name="TaskCreate",
                    arguments={"subject": f"task of {session_id}", "description": "d"},
                    output=f"Task #{task_number} created successfully",
                )
            ],
        ),
    ]


class TestIdsAcrossSessions:
    """A call id is unique inside its session: two sessions of one corpus may hold the same one."""

    @pytest.fixture(params=DOCUMENT_READ_PATHS)
    def two_sessions(
        self, tmp_path: Path, request: pytest.FixtureRequest
    ) -> duckdb.DuckDBPyConnection:
        con = _document_views(
            tmp_path,
            str(request.param),
            {
                "session-a": _task_document("session-a", 7),
                "session-b": _task_document("session-b", 9),
            },
        )
        assert _all(con, "SELECT session_id, tool_use_id FROM tool_calls ORDER BY 1") == [
            ("session-a", "call_1"),
            ("session-b", "call_1"),
        ]
        return con

    def test_a_task_takes_its_number_from_its_own_sessions_result(
        self, two_sessions: duckdb.DuckDBPyConnection
    ) -> None:
        assert _all(
            two_sessions,
            "SELECT session_id, task_id, subject FROM tasks_state_current ORDER BY 1, 2",
        ) == [
            ("session-a", "7", "task of session-a"),
            ("session-b", "9", "task of session-b"),
        ]

    def test_the_consumer_join_pairs_a_call_with_its_own_sessions_result(
        self, two_sessions: duckdb.DuckDBPyConnection
    ) -> None:
        contents = sorted(json.loads(row[1]) for row in _all(two_sessions, CONSUMER_JOIN))
        assert contents == ["Task #7 created successfully", "Task #9 created successfully"]


#: A context rollover: the thread carries on in a child trajectory that copies
#: the first request, and the person's second request is typed there.
ROLLOVER_DOCUMENT: list[dict[str, Any]] = [
    META_RECORD,
    trajectory_record("rollover", "r1"),
    step_record("rollover", "r1", 1, "user", "first ask"),
    step_record("rollover", "r1", 2, text="working"),
    trajectory_record(
        "rollover",
        "r2",
        parent_trajectory_id="r1",
        parent_reason="continuation",
        trajectory_depth=1,
    ),
    step_record(
        "rollover",
        "r2",
        1,
        "user",
        "first ask",
        original_trajectory_id="r1",
        original_trajectory_reason="continuation",
    ),
    step_record("rollover", "r2", 2, "user", "second ask, typed after the rollover"),
    step_record("rollover", "r2", 3, text="answer"),
]


def _lineage_document(*, depths: bool) -> list[dict[str, Any]]:
    """A rollover, a subagent the thread spawned after it, that subagent's own subagent and rollover.

    ``depths`` states each child's ``trajectory_depth``, which counts the
    rollover too; without it the member is left out, as ATIF v2 allows.
    """

    def child(trajectory_id: str, parent: str, reason: str, depth: int, **members: Any) -> Any:
        stated = {"trajectory_depth": depth} if depths else {}
        return trajectory_record(
            "lineage",
            trajectory_id,
            parent_trajectory_id=parent,
            parent_reason=reason,
            **stated,
            **members,
        )

    def spawn(action_id: str, trajectory_id: str) -> dict[str, Any]:
        return tool_action(
            action_id,
            name="invoke_subagent",
            arguments={"prompt": "review"},
            canonical={"type": "subagent", "subagent": {"trajectory_id": trajectory_id}},
        )

    return [
        META_RECORD,
        trajectory_record("lineage", "r1"),
        step_record("lineage", "r1", 1, "user", "first ask"),
        child("r2", "r1", "continuation", 1),
        step_record("lineage", "r2", 1, "user", "second ask"),
        step_record("lineage", "r2", 2, actions=[spawn("spawn-1", "sub")]),
        child("sub", "r2", "subagent", 2, parent_action_id="spawn-1"),
        step_record("lineage", "sub", 1, "user", "review"),
        step_record("lineage", "sub", 2, actions=[spawn("spawn-2", "nested")]),
        child("nested", "sub", "subagent", 3, parent_action_id="spawn-2"),
        step_record("lineage", "nested", 1, "user", "review one file"),
        child("sub-2", "sub", "continuation", 3),
        step_record("lineage", "sub-2", 1, text="the review, after the subagent's own rollover"),
    ]


class TestSidechainLineage:
    """A step is a subagent's because its trajectory was spawned as one, not because it is deep."""

    @pytest.mark.parametrize("path", DOCUMENT_READ_PATHS)
    @pytest.mark.parametrize("depths", [True, False], ids=["depth-stated", "depth-left-out"])
    def test_a_subagents_depth_and_parent_are_counted_in_spawns(
        self, tmp_path: Path, depths: bool, path: str
    ) -> None:
        """The thread's subagent is a first-level one, though a rollover sits above it."""
        con = _document_views(tmp_path, path, {"lineage": _lineage_document(depths=depths)})
        assert _all(
            con,
            "SELECT agent_id, spawn_depth, parent_agent_id, parent_tool_call_id, step_count "
            "FROM subagents ORDER BY agent_id",
        ) == [
            ("nested", 2, "sub", "spawn-2", 1),
            ("sub", 1, None, "spawn-1", 3),
        ]
        assert _all(con, "SELECT message FROM human_turns ORDER BY step_id") == [
            ("first ask",),
            ("second ask",),
        ]

    def test_the_thread_after_a_context_rollover_is_still_the_sessions_own(
        self, tmp_path: Path
    ) -> None:
        con, _ = _document_lake(tmp_path, records={"rollover": ROLLOVER_DOCUMENT})
        assert _all(
            con, "SELECT source, is_sidechain, agent_id, message FROM steps ORDER BY step_id"
        ) == [
            ("user", False, None, "first ask"),
            ("agent", False, None, "working"),
            ("user", False, None, "second ask, typed after the rollover"),
            ("agent", False, None, "answer"),
        ]
        assert _all(con, "SELECT message FROM human_turns ORDER BY step_id") == [
            ("first ask",),
            ("second ask, typed after the rollover",),
        ]
        assert _all(con, "SELECT human_turns FROM session_outcomes") == [(2,)]
        assert _all(con, "SELECT count(*) FROM subagents") == [(0,)]

    def test_a_discarded_retry_is_not_presented_as_a_subagent(self, tmp_path: Path) -> None:
        """Upstream's reference session holds a retry branch that was abandoned."""
        con, _ = _document_lake(tmp_path, REFERENCE_TRAJECTORIES)
        assert _all(con, "SELECT DISTINCT is_sidechain, agent_id FROM steps") == [(False, None)]
        assert _all(
            con, "SELECT count(*) FROM atif_trajectories WHERE parent_reason = 'retry'"
        ) == [(1,)]


def _cost_document(session_id: str, *, sub_total: float | None) -> list[dict[str, Any]]:
    """A root that cost 1.0 and a subagent that cost ``sub_total``, with no session record."""
    sub_metrics: dict[str, Any] = (
        {} if sub_total is None else {"final_metrics": _totals(400, 40, sub_total, 1)}
    )
    return [
        META_RECORD,
        trajectory_record(session_id, "root", final_metrics=_totals(100, 10, 1.0, 1)),
        step_record(session_id, "root", 1, metrics=_tokens(100, 10, 1.0)),
        trajectory_record(
            session_id,
            "sub",
            parent_trajectory_id="root",
            parent_reason="subagent",
            trajectory_depth=1,
            **sub_metrics,
        ),
        step_record(session_id, "sub", 1, metrics=_tokens(400, 40, sub_total or 0.0)),
    ]


class TestSessionCost:
    """``sessions.total_cost_usd`` of a native document is the whole session's."""

    def test_with_no_session_total_the_trajectories_totals_are_summed(self, tmp_path: Path) -> None:
        con, _ = _document_lake(
            tmp_path, records={"cost-session": _cost_document("cost-session", sub_total=2.0)}
        )
        assert _all(con, "SELECT total_cost_usd FROM sessions") == [(3.0,)]

    def test_a_trajectory_with_no_total_leaves_the_session_without_one(
        self, tmp_path: Path
    ) -> None:
        con, _ = _document_lake(
            tmp_path, records={"cost-session": _cost_document("cost-session", sub_total=None)}
        )
        assert _all(con, "SELECT total_cost_usd FROM sessions") == [(None,)]

    def test_the_session_records_total_wins(self, tmp_path: Path) -> None:
        con, _ = _document_lake(tmp_path, records={"fork-session": FORK_DOCUMENT})
        assert _all(con, "SELECT total_cost_usd FROM sessions") == [(0.025,)]

    def test_a_copied_steps_cost_is_counted_once(self, tmp_path: Path) -> None:
        """The fork's total includes the step it copied; the session's does not."""
        document = [record for record in FORK_DOCUMENT if record["type"] != "session"]
        con, _ = _document_lake(tmp_path, records={"fork-session": document})
        ((total,),) = _all(con, "SELECT total_cost_usd FROM sessions")
        assert total == pytest.approx(0.02 + 0.015 - 0.01)

    @staticmethod
    def _without_step_costs(*, copied_only: bool) -> list[dict[str, Any]]:
        """The fork document with no session record and no ``cost_usd`` on its copies, or on any step."""
        document = json.loads(json.dumps(FORK_DOCUMENT))
        for record in document:
            step = record.get("step") or {}
            if "metrics" in step and not (copied_only and "original_trajectory_id" not in step):
                del step["metrics"]["cost_usd"]
        return [record for record in document if record["type"] != "session"]

    @pytest.mark.parametrize("path", DOCUMENT_READ_PATHS)
    def test_a_copy_that_states_no_cost_is_not_counted_at_all(
        self, tmp_path: Path, path: str
    ) -> None:
        """Nothing can be taken off the fork's total, so the native steps' costs are summed."""
        document = self._without_step_costs(copied_only=True)
        con = _document_views(tmp_path, path, {"fork-session": document})
        ((total,),) = _all(con, "SELECT total_cost_usd FROM sessions")
        assert total == pytest.approx(0.01 + 0.01 + 0.005)

    @pytest.mark.parametrize("path", DOCUMENT_READ_PATHS)
    def test_a_step_outside_the_numbered_list_still_costs_what_it_states(
        self, tmp_path: Path, path: str
    ) -> None:
        """A native step with no number in its session is no copy: its cost is the session's."""
        document = self._without_step_costs(copied_only=True)
        for record in document:
            step = record.get("step")
            if step is None or "original_trajectory_id" in step:
                continue
            if (record["trajectory_id"], step["step_id"]) != ("fork", 3):
                step["extensions"] = {EXTENSION_NAMESPACE: {"session_step_id": step["step_id"]}}
        con = _document_views(tmp_path, path, {"fork-session": document})
        assert _all(con, "SELECT step_id FROM steps ORDER BY step_id") == [(1,), (2,), (3,)]
        ((total,),) = _all(con, "SELECT total_cost_usd FROM sessions")
        assert total == pytest.approx(0.01 + 0.01 + 0.005)

    @pytest.mark.parametrize("path", DOCUMENT_READ_PATHS)
    def test_the_first_source_uuid_of_a_stored_document_is_its_scoped_key(
        self, tmp_path: Path, path: str
    ) -> None:
        """A record id two stored documents state as a step's key names neither step alone."""
        documents = {}
        for session_id in ("stated-a", "stated-b"):
            documents[session_id] = [
                META_RECORD,
                trajectory_record(session_id, "root"),
                step_record(
                    session_id,
                    "root",
                    1,
                    event_ids=["ev-1", "ev-1b"],
                    extensions={EXTENSION_NAMESPACE: {"primary_uuid": "ev-1b"}},
                ),
            ]
        con = _document_views(tmp_path, path, documents)
        assert _all(
            con, "SELECT session_id, CAST(source_uuids AS VARCHAR[]) FROM steps ORDER BY 1"
        ) == [
            ("stated-a", ["stated-a:ev-1", "ev-1b"]),
            ("stated-b", ["stated-b:ev-1", "ev-1b"]),
        ]

    @pytest.mark.parametrize("path", DOCUMENT_READ_PATHS)
    def test_a_cost_stated_per_trajectory_only_is_not_split_by_guessing(
        self, tmp_path: Path, path: str
    ) -> None:
        """The fork's 0.015 holds its copy and its own step, and no step says how much is whose."""
        document = self._without_step_costs(copied_only=False)
        con = _document_views(tmp_path, path, {"fork-session": document})
        assert _all(con, "SELECT total_cost_usd FROM sessions") == [(None,)]
        assert _all(con, "SELECT sum(final_metrics.total_cost_usd) FROM atif_trajectories") == [
            (pytest.approx(0.02 + 0.015),)
        ]


#: One step whose calls end every way a native action can: an error with no
#: flag and no output, nothing at all, structured data, text beside an image.
OUTCOMES_DOCUMENT: list[dict[str, Any]] = [
    META_RECORD,
    trajectory_record("outcomes", "root"),
    step_record(
        "outcomes",
        "root",
        1,
        actions=[
            tool_action("timed-out", output=None, error={"code": "E_TIMEOUT", "message": "slow"}),
            tool_action("no-outcome", output=None),
            {
                **tool_action("data", name="fetch", output=None),
                "output": [{"type": "data", "data": {"rows": 3}}],
            },
            {
                **tool_action("image", name="shot", output=None),
                "output": [
                    {"type": "text", "text": "see"},
                    {"type": "image", "source": {"media_type": "image/png", "uri": "x.png"}},
                ],
            },
        ],
    ),
]


class TestToolOutcomes:
    def test_an_action_that_failed_with_an_error_and_no_flag_is_a_failed_result(
        self, tmp_path: Path
    ) -> None:
        con, _ = _document_lake(tmp_path, records={"outcomes": OUTCOMES_DOCUMENT})
        text_part = '{"type":"text","text":"see"}'
        image_part = '{"type":"image","source":{"media_type":"image/png","path":"x.png"}}'
        assert _all(
            con, "SELECT tool_use_id, content, is_error FROM tool_results ORDER BY tool_use_id"
        ) == [
            ("data", '[{"type":"data","data":{"rows":3}}]', None),
            ("image", f"[{text_part},{image_part}]", None),
            ("timed-out", None, True),
        ]
        # The spec's rule is an implication, not a column: the flag itself is as written.
        assert _all(con, "SELECT errored FROM atif_actions WHERE action_id = 'timed-out'") == [
            (None,)
        ]
        assert _all(con, "SELECT count(*) FROM tool_calls") == [(4,)]

    def test_a_call_that_returned_nothing_is_a_result_and_one_that_never_returned_is_not(
        self, tmp_path: Path
    ) -> None:
        document = [
            META_RECORD,
            trajectory_record("returns", "root"),
            step_record(
                "returns",
                "root",
                1,
                actions=[
                    tool_action("returned-nothing", output=None, end_time="2026-11-02T12:00:05Z"),
                    tool_action("never-returned", output=None),
                ],
            ),
        ]
        con, _ = _document_lake(tmp_path, records={"returns": document})
        assert _all(con, "SELECT tool_use_id FROM tool_calls ORDER BY 1") == [
            ("never-returned",),
            ("returned-nothing",),
        ]
        assert _all(con, "SELECT tool_use_id, content, is_error FROM tool_results") == [
            ("returned-nothing", None, None)
        ]


_OURS = "io.github.laithalsaadoon.atif-sql"
_PNG = {"media_type": "image/png", "sha256": "ab" * 32, "bytes": 68, "width": 3, "height": 2}

#: A session as atif-sql's converter writes one: what ATIF v2 has no typed
#: field for sits under the project's extension namespace, on the object it
#: describes.
CONVERTER_DOCUMENT: list[dict[str, Any]] = [
    META_RECORD,
    {
        "type": "session",
        "session_id": "converted",
        "session": {"extensions": {_OURS: {"reported_cost_usd": 0.25}}},
    },
    trajectory_record("converted", "converted", agent="claude-code"),
    step_record(
        "converted",
        "converted",
        1,
        "user",
        "look at this",
        event_ids=["u1"],
        extensions={_OURS: {"origin": {"kind": "human"}, "images": [_PNG]}},
    ),
    step_record(
        "converted",
        "converted",
        2,
        "user",
        "a reminder the harness wrote",
        event_ids=["m1"],
        extensions={_OURS: {"is_meta": True, "origin": {"kind": "coordinator"}}},
    ),
    step_record(
        "converted",
        "converted",
        3,
        event_ids=["a1"],
        actions=[
            tool_action(
                "toolu_spawn",
                name="Agent",
                arguments={"prompt": "survey"},
                extensions={_OURS: {"interrupted": False}},
            ),
            tool_action(
                "toolu_stdin",
                name="write_stdin",
                extensions={_OURS: {"exit_code": 3, "interrupted": True, "images": [_PNG]}},
            ),
        ],
    ),
    trajectory_record(
        "converted",
        "converted#sub-aaa",
        agent="claude-code",
        parent_trajectory_id="converted",
        parent_reason="subagent",
        parent_action_id="toolu_spawn",
        trajectory_depth=1,
        extensions={
            _OURS: {
                "agent_id": "aaa",
                "link_source": "meta",
                "agent_type": "Explore",
                "description": "survey the repo",
                "spawn_depth": 1,
            }
        },
    ),
    step_record("converted", "converted#sub-aaa", 1, "user", "survey", event_ids=["s1"]),
    step_record("converted", "converted#sub-aaa", 2, text="one file", event_ids=["s2"]),
    trajectory_record(
        "converted",
        "converted#sub-bbb",
        agent="claude-code",
        parent_trajectory_id="converted#sub-aaa",
        parent_reason="subagent",
        trajectory_depth=2,
        extensions={_OURS: {"agent_id": "bbb", "link_source": "tool_result"}},
    ),
    step_record("converted", "converted#sub-bbb", 1, text="counted", event_ids=["t1"]),
]


class TestConverterExtension:
    """The columns ATIF v2 has no typed field for are read from atif-sql's extension members."""

    def test_a_step_keeps_who_wrote_it_and_what_it_carried(self, tmp_path: Path) -> None:
        con, _ = _document_lake(tmp_path, records={"converted": CONVERTER_DOCUMENT})
        assert _all(
            con,
            "SELECT message, origin, is_meta, images IS NOT NULL FROM steps "
            "WHERE source = 'user' AND NOT is_sidechain ORDER BY step_id",
        ) == [
            ("look at this", "human", False, True),
            ("a reminder the harness wrote", "coordinator", True, False),
        ]
        assert _all(con, "SELECT message FROM human_turns") == [("look at this",)]

    def test_a_result_keeps_its_exit_code_and_whether_it_was_interrupted(
        self, tmp_path: Path
    ) -> None:
        con, _ = _document_lake(tmp_path, records={"converted": CONVERTER_DOCUMENT})
        assert _all(
            con,
            "SELECT tool_use_id, exit_code, interrupted, images IS NOT NULL "
            "FROM tool_results ORDER BY tool_use_id",
        ) == [("toolu_spawn", None, False, False), ("toolu_stdin", 3, True, True)]

    def test_an_image_names_its_blob(self, tmp_path: Path) -> None:
        con, _ = _document_lake(tmp_path, records={"converted": CONVERTER_DOCUMENT})
        digest = "ab" * 32
        assert _all(con, "SELECT origin, blob_path FROM images ORDER BY origin") == [
            ("tool_result", f"blobs/sha256/ab/{digest}.png"),
            ("user_message", f"blobs/sha256/ab/{digest}.png"),
        ]

    def test_a_subagent_is_named_by_the_agents_own_id(self, tmp_path: Path) -> None:
        con, _ = _document_lake(tmp_path, records={"converted": CONVERTER_DOCUMENT})
        assert _all(
            con,
            "SELECT DISTINCT agent_id FROM steps WHERE is_sidechain ORDER BY agent_id",
        ) == [("aaa",), ("bbb",)]
        assert _all(
            con,
            "SELECT agent_id, agent_type, description, parent_tool_call_id, link_source, "
            "spawn_depth, parent_agent_id, step_count FROM subagents ORDER BY agent_id",
        ) == [
            ("aaa", "Explore", "survey the repo", "toolu_spawn", "meta", 1, None, 2),
            ("bbb", None, None, None, "tool_result", 2, "aaa", 1),
        ]

    def test_the_session_keeps_the_cost_its_agent_reported(self, tmp_path: Path) -> None:
        con, _ = _document_lake(tmp_path, records={"converted": CONVERTER_DOCUMENT})
        assert _all(con, "SELECT reported_cost_usd FROM sessions") == [(0.25,)]

    def test_an_agent_step_counts_as_one_model_call_unless_it_says(self, tmp_path: Path) -> None:
        document = [
            META_RECORD,
            trajectory_record("calls", "calls"),
            step_record("calls", "calls", 1, "user", "go"),
            step_record("calls", "calls", 2),
            step_record(
                "calls",
                "calls",
                3,
                text="a notice no model wrote",
                extensions={"com.harborframework.v1": {"llm_call_count": 0}},
            ),
        ]
        con, _ = _document_lake(tmp_path, records={"calls": document})
        assert _all(con, "SELECT llm_call_count FROM steps ORDER BY step_id") == [
            (None,),
            (1,),
            (0,),
        ]


#: A root and a subagent whose steps interleave in time.
INTERLEAVED_DOCUMENT: list[dict[str, Any]] = [
    META_RECORD,
    trajectory_record("interleaved", "root"),
    step_record("interleaved", "root", 1, "user", "root asks", start_time="2026-03-01T10:00:01Z"),
    step_record("interleaved", "root", 2, text="root spawns", start_time="2026-03-01T10:00:02Z"),
    step_record("interleaved", "root", 3, text="root ends", start_time="2026-03-01T12:00:09+02:00"),
    trajectory_record("interleaved", "sub", parent_trajectory_id="root", parent_reason="subagent"),
    step_record("interleaved", "sub", 1, "user", "sub asked", start_time="2026-03-01T10:00:03Z"),
    {
        "type": "step",
        "session_id": "interleaved",
        "trajectory_id": "sub",
        "step": {"step_id": 2, "source": "agent", "content": [{"type": "text", "text": "untimed"}]},
    },
    step_record("interleaved", "sub", 3, text="sub ends", start_time="2026-03-01T10:00:05Z"),
]


class TestSessionOrder:
    """A session's steps are numbered in the order they started, across its trajectories."""

    def test_a_subagents_steps_sit_among_the_roots(self, tmp_path: Path) -> None:
        con, _ = _document_lake(tmp_path, records={"interleaved": INTERLEAVED_DOCUMENT})
        assert _all(con, "SELECT step_id, message FROM steps ORDER BY step_id") == [
            (1, "root asks"),
            (2, "root spawns"),
            (3, "sub asked"),
            (4, "untimed"),
            (5, "sub ends"),
            (6, "root ends"),
        ]

    def test_a_step_the_session_gains_later_moves_no_earlier_number(self, tmp_path: Path) -> None:
        grown = [
            *INTERLEAVED_DOCUMENT,
            step_record(
                "interleaved", "root", 4, "user", "root again", start_time="2026-03-01T10:00:20Z"
            ),
            step_record(
                "interleaved", "sub", 4, text="sub again", start_time="2026-03-01T10:00:21Z"
            ),
        ]
        before, _ = _document_lake(tmp_path / "a", records={"interleaved": INTERLEAVED_DOCUMENT})
        after, _ = _document_lake(tmp_path / "b", records={"interleaved": grown})
        numbered = "SELECT step_id, message FROM steps ORDER BY step_id"
        assert _all(after, numbered)[:6] == _all(before, numbered)
        assert _all(after, numbered)[6:] == [(7, "root again"), (8, "sub again")]


class TestAStepWrittenAsSeveralSteps:
    """A later step that states a number already taken is read through the step that holds it."""

    @staticmethod
    def _document() -> list[dict[str, Any]]:
        def numbered(step_id: int, number: int, text: str, **members: Any) -> dict[str, Any]:
            stated = {EXTENSION_NAMESPACE: {"session_step_id": number}}
            return step_record("parts", "root", step_id, text=text, extensions=stated, **members)

        return [
            META_RECORD,
            trajectory_record("parts", "root"),
            numbered(1, 1, "the ask", source="user", event_ids=["ev-1"]),
            numbered(
                2,
                2,
                "first words",
                event_ids=["ev-2", "ev-2b"],
                model={"name": "some-model"},
                actions=[tool_action("call_a")],
            ),
            numbered(
                3,
                2,
                "the answer",
                event_ids=["ev-3"],
                metrics={"input_tokens": 1300, "output_tokens": 12, "cache_read_tokens": 100},
            ),
            numbered(4, 3, "the next ask", source="user", event_ids=["ev-4"]),
            step_record("parts", "root", 5, "system", "outside the list", event_ids=["ev-5"]),
        ]

    @pytest.mark.parametrize("path", DOCUMENT_READ_PATHS)
    def test_its_message_is_the_text_of_every_part(self, tmp_path: Path, path: str) -> None:
        con = _document_views(tmp_path, path, {"parts": self._document()})
        assert _all(con, "SELECT step_id, message FROM steps ORDER BY step_id") == [
            (1, "the ask"),
            (2, "first words\n\nthe answer"),
            (3, "the next ask"),
        ]

    @pytest.mark.parametrize("path", DOCUMENT_READ_PATHS)
    def test_its_tokens_are_its_parts_summed_and_its_records_are_every_parts(
        self, tmp_path: Path, path: str
    ) -> None:
        con = _document_views(tmp_path, path, {"parts": self._document()})
        assert _all(
            con,
            "SELECT prompt_tokens, completion_tokens, cached_tokens, cache_creation, "
            "CAST(source_uuids AS VARCHAR[]) FROM steps WHERE step_id = 2",
        ) == [(1300, 12, 100, None, ["parts:ev-2", "ev-2b", "ev-3"])]
        assert _all(con, "SELECT sum(prompt_tokens), sum(completion_tokens) FROM steps") == _all(
            con,
            "SELECT sum(metrics.input_tokens), sum(metrics.output_tokens) FROM atif_steps",
        )

    @pytest.mark.parametrize("path", DOCUMENT_READ_PATHS)
    def test_every_other_column_is_the_first_parts_and_it_counts_once(
        self, tmp_path: Path, path: str
    ) -> None:
        con = _document_views(tmp_path, path, {"parts": self._document()})
        assert _all(
            con,
            "SELECT model_name, llm_call_count, CAST(ts AS VARCHAR) FROM steps WHERE step_id = 2",
        ) == [("some-model", 1, "2026-03-01 10:00:02")]
        assert _all(con, "SELECT agent_steps FROM sessions") == [(1,)]
        assert _all(con, "SELECT step_id, tool_use_id FROM tool_calls") == [(2, "call_a")]

    @pytest.mark.parametrize("path", DOCUMENT_READ_PATHS)
    def test_the_spine_views_keep_each_part_as_it_was_written(
        self, tmp_path: Path, path: str
    ) -> None:
        con = _document_views(tmp_path, path, {"parts": self._document()})
        assert _all(con, "SELECT step_id, content_text FROM atif_steps ORDER BY step_id") == [
            (1, "the ask"),
            (2, "first words"),
            (3, "the answer"),
            (4, "the next ask"),
            (5, "outside the list"),
        ]


class TestSpawnedSession:
    """A session whose root another session spawned is that session's own thread."""

    def test_its_steps_are_not_a_subagents_and_it_is_listed_under_its_parent(
        self, tmp_path: Path
    ) -> None:
        document = [
            META_RECORD,
            trajectory_record(
                "child-thread",
                "child-thread",
                agent="codex",
                parent_trajectory_id="parent-thread",
                parent_reason="subagent",
                extensions={_OURS: {"spawn_depth": 2}},
            ),
            step_record("child-thread", "child-thread", 1, "user", "count the files"),
            step_record("child-thread", "child-thread", 2, text="three"),
        ]
        con, _ = _document_lake(tmp_path, records={"child-thread": document})
        assert _all(con, "SELECT DISTINCT is_sidechain, agent_id FROM steps") == [(False, None)]
        assert _all(con, "SELECT message FROM human_turns") == [("count the files",)]
        assert _all(
            con, "SELECT session_id, agent_id, link_source, spawn_depth, step_count FROM subagents"
        ) == [("parent-thread", "child-thread", "session_meta", 2, 2)]

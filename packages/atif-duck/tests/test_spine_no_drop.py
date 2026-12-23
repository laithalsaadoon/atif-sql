# SPDX-License-Identifier: Apache-2.0

"""Nothing a document holds is dropped on its way into the spine tables, and a reader's duties hold.

The loader walks each record beside the table's column types and DuckDB types
the rows from JSON. DuckDB skips a key the declared struct has no field for,
silently, so the walk has to set such a key aside first. These tests read the
staged tables back and compare them with the records, leaf by leaf
(``spine_fixtures.dropped_paths``):

* over the upstream reference session and every valid upstream conformance
  document;
* over documents Hypothesis builds from the spine's own column types, with
  keys no table has a place for planted at random depths;
* and with the router taken away, to show the check reports a planted key.

The reader's duties from the specification are properties here too: an
unknown record type is skipped, steps interleaved across trajectories load to
the same tables, and a session record that arrives again is one row.
"""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import duckdb
import pytest
from hypothesis import given, settings as hyp_settings, strategies as st
from spine_fixtures import (
    REFERENCE_TRAJECTORIES,
    VALID_TRAJECTORIES,
    dropped_paths,
    read_records,
    read_staged,
)

from atif_duck.domain.spine import (
    ACTIONS,
    EXTENSIONS,
    LAKE_SESSION_ROOT,
    LAKE_STEP_ID,
    META_NAMESPACE,
    SESSIONS,
    SPINE_TABLES,
    STEPS,
    TRAJECTORIES,
    UNMAPPED_NAMESPACE,
    SpineType,
)
from atif_duck.domain.spine_rows import SpineDocumentError, SpineRowBuilder, SpineRows, build_rows
from atif_duck.infrastructure.spine_stage import write_staged_spine

META = {"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "trajectories"}}


def _staged(rows: SpineRows, directory: Path) -> dict[str, list[dict[str, Any]]]:
    directory.mkdir(parents=True, exist_ok=True)
    write_staged_spine(rows, directory, session_key="session")
    return read_staged(directory)


def _load(
    documents: list[list[dict[str, Any]]], directory: Path
) -> dict[str, list[dict[str, Any]]]:
    return _staged(build_rows([(records, None) for records in documents]), directory)


# ---------------------------------------------------------------------------
# The upstream documents
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path", [REFERENCE_TRAJECTORIES, *VALID_TRAJECTORIES], ids=lambda p: p.parent.name
)
def test_an_upstream_document_loads_with_nothing_dropped(path: Path, tmp_path: Path) -> None:
    records = read_records(path)
    tables = _load([records], tmp_path / "staged")
    assert dropped_paths([records], tables) == []
    steps = [record for record in records if record["type"] == "step"]
    assert len(tables[STEPS]) == len(steps)
    assert len(tables[ACTIONS]) == sum(len(record["step"].get("actions") or []) for record in steps)


def test_the_reference_session_fills_the_tables_as_the_projection_describes(tmp_path: Path) -> None:
    records = read_records(REFERENCE_TRAJECTORIES)
    tables = _load([records], tmp_path / "staged")
    assert {name: len(rows) for name, rows in tables.items()} == {
        SESSIONS: 1,
        TRAJECTORIES: 2,
        STEPS: 4,
        ACTIONS: 1,
        EXTENSIONS: 2,
    }
    (action,) = tables[ACTIONS]
    assert action["action_index"] == 0
    assert action["canonical"]["type"] == "shell_command"
    assert [row[LAKE_SESSION_ROOT] for row in tables[TRAJECTORIES]] == [True, False]
    assert sorted(row[LAKE_STEP_ID] for row in tables[STEPS]) == [1, 2, 3, 4]
    # The document's one extension record, then what its meta record carried.
    extension, meta = tables[EXTENSIONS]
    assert extension["extension_index"] == 0
    assert extension["namespace"]
    assert meta["namespace"] == META_NAMESPACE
    assert meta["extension_index"] is None
    assert meta["data"] == {"create_time": records[0]["meta"]["create_time"]}


# ---------------------------------------------------------------------------
# How the rows reach parquet
# ---------------------------------------------------------------------------


def _many_results(count: int, size: int) -> list[dict[str, Any]]:
    """One trajectory whose every step holds one tool output of ``size`` characters."""
    records: list[dict[str, Any]] = [
        META,
        {"type": "trajectory", "trajectory_id": "t", "trajectory": {"agent": {"name": "a"}}},
    ]
    records.extend(
        {
            "type": "step",
            "trajectory_id": "t",
            "step": {
                "step_id": number,
                "source": "agent",
                "actions": [
                    {
                        "action_id": f"call-{number}",
                        "name": "Read",
                        "output": [{"type": "text", "text": f"{number}:" + "x" * size}],
                    }
                ],
            },
        }
        for number in range(1, count + 1)
    )
    return records


def test_a_sessions_rows_are_written_a_few_megabytes_at_a_time(tmp_path: Path) -> None:
    """A row group is sized from the longest row, so typing never holds a whole session."""
    records = _many_results(count=64, size=512 * 1024)
    directory = tmp_path / "staged"
    directory.mkdir()
    write_staged_spine(build_rows([(records, None)]), directory, session_key="session")
    con = duckdb.connect(":memory:")
    actions = str(directory / SPINE_TABLES[ACTIONS].staged_filename)
    groups = con.execute(
        "SELECT count(DISTINCT row_group_id), max(row_group_num_rows) FROM parquet_metadata(?)",
        [actions],
    ).fetchone()
    assert groups is not None
    assert groups[0] > 1
    assert groups[1] < 64
    # Every row is there, in the order it was written.
    written = con.execute("SELECT step_id, length(output_text) FROM read_parquet(?)", [actions])
    assert written.fetchall() == [
        (number, 512 * 1024 + len(f"{number}:")) for number in range(1, 65)
    ]
    assert dropped_paths([records], read_staged(directory)) == []


def test_a_path_that_holds_a_placeholders_text_is_written_as_it_is(tmp_path: Path) -> None:
    """The statement's placeholders are filled in one pass: a value is never rewritten."""
    directory = tmp_path / "<parquet-file>" / "it's <session-key>"
    directory.mkdir(parents=True)
    records = read_records(REFERENCE_TRAJECTORIES)
    write_staged_spine(build_rows([(records, None)]), directory, session_key="session")
    assert dropped_paths([records], read_staged(directory)) == []


# ---------------------------------------------------------------------------
# The meta record
# ---------------------------------------------------------------------------


def _with_meta_members() -> list[dict[str, Any]]:
    """The reference session with a meta record that carries everything a meta record may."""
    records = copy.deepcopy(read_records(REFERENCE_TRAJECTORIES))
    records[0]["meta"]["extensions"] = {"com.example.converter": {"converted_from": "ATIF-v1.6"}}
    records[0]["meta"]["future_hint"] = "v2.1-preview"
    records[0]["envelope_key"] = {"kept": True}
    return records


def test_what_the_meta_record_carries_is_kept_in_one_row(tmp_path: Path) -> None:
    records = _with_meta_members()
    tables = _load([records], tmp_path / "staged")
    assert dropped_paths([records], tables) == []
    (meta,) = [row for row in tables[EXTENSIONS] if row["namespace"] == META_NAMESPACE]
    assert meta["data"] == {
        "create_time": records[0]["meta"]["create_time"],
        "extensions": {"com.example.converter": {"converted_from": "ATIF-v1.6"}},
        "future_hint": "v2.1-preview",
    }
    assert meta["schema_version"] == "ATIF-v2.0"
    # The manifest is the one member that is not kept: it previews the file's own records.
    assert "manifest" in records[0]["meta"]
    assert "manifest" not in json.dumps([row["data"] for row in tables[EXTENSIONS]])
    (envelope,) = [
        row["data"]
        for row in tables[EXTENSIONS]
        if row["namespace"] == UNMAPPED_NAMESPACE and row["data"]["record"] == "meta"
    ]
    assert envelope == {"record": "meta", "path": "envelope_key", "value": {"kept": True}}


def test_a_meta_record_with_nothing_of_its_own_adds_no_row(tmp_path: Path) -> None:
    records = [META, *read_records(REFERENCE_TRAJECTORIES)[1:]]
    tables = _load([records], tmp_path / "staged")
    assert [
        row["namespace"] for row in tables[EXTENSIONS] if row["namespace"] == META_NAMESPACE
    ] == []
    assert dropped_paths([records], tables) == []


def test_the_check_reports_a_meta_member_when_the_meta_row_is_taken_away(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GUARD: the comparison reads the first record too, and names what is missing from it."""
    records = _with_meta_members()

    def keep_nothing(*_args: object) -> None:
        """Stand in for the meta row: keep nothing of the meta record."""

    monkeypatch.setattr(SpineRowBuilder, "_add_meta", keep_nothing)
    dropped = dropped_paths([records], _load([records], tmp_path / "staged"))
    assert dropped == [
        "meta.create_time",
        "meta.extensions.com.example.converter.converted_from",
        "meta.future_hint",
        "meta.envelope_key.kept",
    ]


# ---------------------------------------------------------------------------
# The check can fail
# ---------------------------------------------------------------------------


def _planted() -> list[dict[str, Any]]:
    records = copy.deepcopy(read_records(REFERENCE_TRAJECTORIES))
    step = next(r for r in records if r["type"] == "step" and r["step"].get("metrics"))
    step["step"]["bogus_planted"] = {"kept": ["a", 1]}
    step["step"]["metrics"]["bogus_nested"] = 7
    action_step = next(r for r in records if r["type"] == "step" and r["step"].get("actions"))
    action_step["step"]["actions"][0]["bogus_action_key"] = "x"
    trajectory = next(r for r in records if r["type"] == "trajectory")
    trajectory["trajectory"]["agent"]["bogus_agent_key"] = True
    return records


def test_a_key_no_table_has_a_place_for_is_kept_in_the_unmapped_namespace(tmp_path: Path) -> None:
    records = _planted()
    rows = build_rows([(records, None)])
    assert rows.unmapped_values == 4
    tables = _staged(rows, tmp_path / "staged")
    assert dropped_paths([records], tables) == []
    kept = {
        row["data"]["path"]: row["data"]
        for row in tables[EXTENSIONS]
        if row["namespace"] == UNMAPPED_NAMESPACE
    }
    assert set(kept) == {
        "bogus_planted",
        "metrics.bogus_nested",
        "bogus_action_key",
        "agent.bogus_agent_key",
    }
    assert kept["bogus_planted"]["value"] == {"kept": ["a", 1]}
    assert kept["bogus_action_key"]["record"] == "action"
    assert kept["bogus_action_key"]["action_id"]


def test_the_check_reports_a_planted_key_when_the_router_is_taken_away(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GUARD: without the router DuckDB drops the planted keys, and the check names each one."""
    records = _planted()

    def keep_nothing(*_args: object) -> None:
        """Stand in for the router: set nothing aside."""

    monkeypatch.setattr(SpineRowBuilder, "_keep_unmapped", keep_nothing)
    tables = _load([records], tmp_path / "staged")
    dropped = dropped_paths([records], tables)
    assert len(dropped) == 5
    assert {path.rsplit(".", 1)[-1] for path in dropped} == {
        "kept[0]",
        "kept[1]",
        "bogus_nested",
        "bogus_action_key",
        "bogus_agent_key",
    }


def test_the_check_reports_a_typed_value_that_changed(tmp_path: Path) -> None:
    """GUARD: a leaf that reads back as another value is a dropped path too."""
    records = read_records(REFERENCE_TRAJECTORIES)
    rows = build_rows([(records, None)])
    rows.tables[STEPS][0]["source"] = "someone-else"
    rows.tables[ACTIONS][0]["name"] = "another-tool"
    dropped = dropped_paths([records], _staged(rows, tmp_path / "staged"))
    assert [path.rsplit(".", 1)[-1] for path in dropped] == ["source", "name"]


# ---------------------------------------------------------------------------
# Generated documents
# ---------------------------------------------------------------------------

_TEXT = st.text(alphabet=st.characters(codec="utf-8", exclude_characters="\x00"), max_size=12)
_NAMES = st.text(alphabet="abcdefghij_", min_size=1, max_size=6)
_INTS = st.integers(min_value=-(2**62), max_value=2**62)
_FLOATS = st.floats(allow_nan=False, allow_infinity=False, width=64)
_OFFSETS = st.sampled_from(
    [UTC, timezone(timedelta(hours=2)), timezone(timedelta(hours=-7, minutes=-30))]
)


def _stamp(moment: datetime, offset: timezone) -> str:
    """``moment`` (naive, read as UTC) as an RFC 3339 timestamp in ``offset``."""
    return moment.replace(tzinfo=UTC).astimezone(offset).isoformat()


_TIMES = st.builds(
    _stamp,
    st.datetimes(min_value=datetime(1971, 1, 1), max_value=datetime(2099, 1, 1)),  # noqa: DTZ001 - made aware in _stamp
    _OFFSETS,
)
_JSON = st.recursive(
    st.one_of(st.none(), st.booleans(), _INTS, _FLOATS, _TEXT),
    lambda inner: st.one_of(
        st.lists(inner, max_size=3), st.dictionaries(_NAMES, inner, max_size=3)
    ),
    max_leaves=6,
)
_JSON_OBJECTS = st.dictionaries(_NAMES, _JSON, max_size=3)

_SCALARS: dict[str, st.SearchStrategy[Any]] = {
    "VARCHAR": _TEXT,
    "BIGINT": _INTS,
    "DOUBLE": _FLOATS,
    "BOOLEAN": st.booleans(),
    "TIMESTAMP WITH TIME ZONE": _TIMES,
}

#: A key no spine struct declares.
_UNKNOWN_KEYS = st.sampled_from(["zz_future_field", "zz_vendor_key"])


def _with_extra(value: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    return {**value, **extra}


def _values(column: SpineType, depth: int = 0) -> st.SearchStrategy[Any]:
    """Values a column of this type accepts, structs sometimes carrying a key the type lacks."""
    if column.kind == "json":
        return _JSON_OBJECTS
    if column.kind == "scalar":
        return _SCALARS[column.sql]
    if column.kind == "list":
        assert column.element is not None
        return st.lists(_values(column.element, depth + 1), max_size=2)
    members = {name: _values(member, depth + 1) for name, member in column.fields}
    known = st.fixed_dictionaries({}, optional=members)
    if depth > 3:
        return known
    return st.builds(
        _with_extra,
        known,
        st.dictionaries(_UNKNOWN_KEYS, _JSON, max_size=1),
    )


def _payloads(table: str, without: frozenset[str]) -> st.SearchStrategy[dict[str, Any]]:
    row_type = SPINE_TABLES[table].row_type()
    members = {name: _values(member, 1) for name, member in row_type.fields if name not in without}
    return st.builds(
        _with_extra,
        st.fixed_dictionaries({}, optional=members),
        st.dictionaries(_UNKNOWN_KEYS, _JSON, max_size=1),
    )


_SESSION_PAYLOADS = _payloads(SESSIONS, frozenset({"schema_version", "session_id"}))
_TRAJECTORY_PAYLOADS = _payloads(
    TRAJECTORIES, frozenset({"schema_version", "session_id", "trajectory_id"})
)
_STEP_PAYLOADS = _payloads(
    STEPS,
    frozenset({"session_id", "trajectory_id", "step_id", "content_text", "content_reasoning"}),
)
_ACTION_PAYLOADS = _payloads(
    ACTIONS,
    frozenset(
        {
            "session_id",
            "trajectory_id",
            "step_id",
            "action_index",
            "original_trajectory_id",
            "output_text",
            "action_id",
        }
    ),
)


@st.composite
def _documents(draw: st.DrawFn) -> list[dict[str, Any]]:
    """One trajectories document: maybe a session record, one to three trajectories, their steps."""
    session_id = draw(st.one_of(st.none(), st.just("session-1")))
    records: list[dict[str, Any]] = [copy.deepcopy(META)]
    if session_id is not None:
        records.append(
            {"type": "session", "session_id": session_id, "session": draw(_SESSION_PAYLOADS)}
        )
    steps: list[dict[str, Any]] = []
    for number in range(draw(st.integers(min_value=1, max_value=3))):
        trajectory_id = f"trajectory-{number}"
        envelope = {} if session_id is None else {"session_id": session_id}
        records.append(
            {
                "type": "trajectory",
                **envelope,
                "trajectory_id": trajectory_id,
                "trajectory": draw(_TRAJECTORY_PAYLOADS),
            }
        )
        for step_id in range(1, draw(st.integers(min_value=0, max_value=3)) + 1):
            step = draw(_STEP_PAYLOADS)
            step["step_id"] = step_id
            actions = draw(st.lists(_ACTION_PAYLOADS, max_size=2))
            for index, action in enumerate(actions):
                action["action_id"] = f"{trajectory_id}-{step_id}-{index}"
            if actions:
                step["actions"] = actions
            steps.append({"type": "step", **envelope, "trajectory_id": trajectory_id, "step": step})
    # A reader accepts steps in any order after their trajectory record.
    records.extend(draw(st.permutations(steps)))
    records.extend(
        {
            "type": "extension",
            "extension": {"namespace": "com.example.generated", "data": data},
        }
        for data in draw(st.lists(_JSON_OBJECTS, max_size=2))
    )
    return records


@hyp_settings(max_examples=40, deadline=None)
@given(records=_documents())
def test_a_generated_document_loads_with_nothing_dropped(
    records: list[dict[str, Any]], tmp_path_factory: pytest.TempPathFactory
) -> None:
    tables = _load([records], tmp_path_factory.mktemp("generated"))
    assert dropped_paths([records], tables) == []


@hyp_settings(max_examples=25, deadline=None)
@given(records=_documents(), data=st.data())
def test_step_order_and_unknown_records_do_not_change_the_tables(
    records: list[dict[str, Any]],
    data: st.DataObject,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """Interleaved steps load to the same rows, and a record of an unknown type is skipped."""
    head = [r for r in records if r["type"] != "step"]
    steps = [r for r in records if r["type"] == "step"]
    shuffled = [*head, *data.draw(st.permutations(steps))]
    unknown = {
        "type": "future_checkpoint",
        "trajectory_id": "trajectory-0",
        "future_checkpoint": {"n": 1},
    }
    for _ in range(data.draw(st.integers(min_value=1, max_value=3))):
        shuffled.insert(data.draw(st.integers(min_value=1, max_value=len(shuffled))), unknown)

    plain = build_rows([(records, None)])
    lenient = build_rows([(shuffled, None)])
    assert lenient.skipped_records == {"future_checkpoint": len(shuffled) - len(records)}
    assert plain.skipped_records == {}
    assert json.dumps(lenient.tables, sort_keys=True) == json.dumps(plain.tables, sort_keys=True)


# ---------------------------------------------------------------------------
# Upserts and dispatch
# ---------------------------------------------------------------------------


def test_a_session_that_arrives_in_two_documents_is_one_row(tmp_path: Path) -> None:
    """Each file repeats the session record; the trajectories of both are kept."""
    session = {"type": "session", "session_id": "s", "session": {"title": "first"}}
    later = {"type": "session", "session_id": "s", "session": {"title": "second"}}

    def trajectory(tid: str, parent: str | None = None) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {"agent": {"name": "a"}}
        if parent is not None:
            payload.update(parent_trajectory_id=parent, parent_reason="subagent")
        return [
            {"type": "trajectory", "session_id": "s", "trajectory_id": tid, "trajectory": payload},
            {
                "type": "step",
                "session_id": "s",
                "trajectory_id": tid,
                "step": {
                    "step_id": 1,
                    "source": "user",
                    "content": [{"type": "text", "text": tid}],
                },
            },
        ]

    first = [META, session, *trajectory("root")]
    second = [META, later, *trajectory("child", parent="root")]
    tables = _load([first, second], tmp_path / "staged")
    assert [row["title"] for row in tables[SESSIONS]] == ["second"]
    assert [row["trajectory_id"] for row in tables[TRAJECTORIES]] == ["root", "child"]
    assert [(row["trajectory_id"], row[LAKE_STEP_ID]) for row in tables[STEPS]] == [
        ("root", 1),
        ("child", 2),
    ]
    assert [row[LAKE_SESSION_ROOT] for row in tables[TRAJECTORIES]] == [True, False]


def test_a_trajectory_that_arrives_again_replaces_its_row() -> None:
    def document(status: str) -> list[dict[str, Any]]:
        return [
            META,
            {
                "type": "trajectory",
                "trajectory_id": "t",
                "trajectory": {"agent": {"name": "a"}, "status": status},
            },
        ]

    rows = build_rows([(document("running"), None), (document("completed"), None)])
    assert [row["status"] for row in rows.tables[TRAJECTORIES]] == ["completed"]


@pytest.mark.parametrize(
    "records",
    [
        [],
        [{"type": "step", "trajectory_id": "t", "step": {"step_id": 1, "source": "user"}}],
        [{"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"}}],
    ],
    ids=["empty", "no-meta", "events-document"],
)
def test_a_document_is_dispatched_on_its_first_record(records: list[dict[str, Any]]) -> None:
    with pytest.raises(SpineDocumentError):
        build_rows([(records, None)])


def test_the_derived_text_columns_join_the_parts() -> None:
    step = {
        "step_id": 1,
        "source": "agent",
        "content": [
            {"type": "reasoning", "reasoning": {"text": "think"}},
            {"type": "text", "text": "one"},
            {"type": "action", "action_id": "a"},
            {"type": "text", "text": "two"},
        ],
        "actions": [
            {"action_id": "a", "name": "tool", "output": [{"type": "text", "text": "out"}]}
        ],
    }
    records = [
        META,
        {"type": "trajectory", "trajectory_id": "t", "trajectory": {"agent": {"name": "a"}}},
        {"type": "step", "trajectory_id": "t", "step": step},
    ]
    rows = build_rows([(records, None)])
    (stored,) = rows.tables[STEPS]
    assert stored["content_text"] == "one\n\ntwo"
    assert stored["content_reasoning"] == "think"
    assert rows.tables[ACTIONS][0]["output_text"] == "out"

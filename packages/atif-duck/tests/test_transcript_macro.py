# SPDX-License-Identifier: Apache-2.0

"""The ``transcript`` table macro: one session's steps with their calls and results joined.

Runs over the fixture corpus on both read paths (the per-session artifacts
and a lake loaded from them). The order of a step's tool calls is pinned on
the lake only: a step's calls carry no ordinal, the lake keeps them in the
order they were inserted, and the per-session reader unnests them through a
join whose output order is DuckDB's to pick.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from typing import Any

import duckdb
import pytest
from duck_fixtures import SESSION_IDS, build_corpus

from atif_duck.domain.catalog import MACRO_SIGNATURES, TABLE_MACRO_NAMES
from atif_duck.infrastructure.lake import (
    LakeCorpus,
    LakeLayout,
    LakeReader,
    attach_lake_for_query,
    rebuild_lake,
)
from atif_duck.infrastructure.registry import register

RICH, SMALL = SESSION_IDS

COLUMNS = [
    "session_id",
    "step_id",
    "ts",
    "source",
    "uuid",
    "is_sidechain",
    "agent_id",
    "message",
    "tool_calls",
    "tool_results",
]


@pytest.fixture(scope="module", params=["per-session", "lake"])
def macro_con(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[duckdb.DuckDBPyConnection]:
    """The fixture corpus registered without the embeddings surface, on one read path."""
    root = tmp_path_factory.mktemp("transcript-corpus")
    corpus = build_corpus(root / "corpus")
    con = duckdb.connect(":memory:")
    reader = None
    if request.param == "lake":
        layout = LakeLayout(root / "lake")
        rebuild_lake(layout, [LakeCorpus(root=corpus, agent="claude-code")])
        attached = attach_lake_for_query(con, layout, corpus_root=corpus, all_corpora=False)
        assert isinstance(attached, LakeReader), attached
        reader = attached
    sources = register(con, corpus, skip_vss=True, lake=reader)
    assert sources.from_lake is (request.param == "lake")
    yield con
    con.close()


def _rows(
    con: duckdb.DuckDBPyConnection, sid: str, lo: int | None, hi: int | None
) -> list[dict[str, Any]]:
    cursor = con.execute("SELECT * FROM transcript(?, ?, ?)", [sid, lo, hi])
    columns = [d[0] for d in cursor.description or ()]
    return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]


def test_the_catalog_declares_a_table_macro() -> None:
    assert MACRO_SIGNATURES["transcript"] == ("sid", "from_step", "to_step")
    assert "transcript" in TABLE_MACRO_NAMES


def test_a_range_returns_its_steps_in_order(macro_con: duckdb.DuckDBPyConnection) -> None:
    rows = _rows(macro_con, RICH, 2, 5)
    assert [list(row) for row in rows[:1]] == [COLUMNS]
    assert [row["step_id"] for row in rows] == [2, 3, 4, 5]
    assert {row["session_id"] for row in rows} == {RICH}
    assert rows[0]["ts"] == datetime(2026, 8, 20, 10, 0, 10)  # noqa: DTZ001 - the views' TIMESTAMP is naive UTC
    assert [row["source"] for row in rows] == ["agent", "user", "agent", "agent"]
    assert rows[0]["message"] == "Planning the work."
    assert rows[0]["uuid"] == "a-1"


def test_null_bounds_leave_an_end_open(macro_con: duckdb.DuckDBPyConnection) -> None:
    assert [row["step_id"] for row in _rows(macro_con, RICH, None, None)] == [1, 2, 3, 4, 5, 6, 7]
    assert [row["step_id"] for row in _rows(macro_con, RICH, 6, None)] == [6, 7]
    assert [row["step_id"] for row in _rows(macro_con, RICH, None, 2)] == [1, 2]
    assert _rows(macro_con, RICH, 40, 50) == []
    assert _rows(macro_con, "no-such-session", None, None) == []


def test_a_step_carries_every_call_and_result(macro_con: duckdb.DuckDBPyConnection) -> None:
    (step,) = _rows(macro_con, RICH, 5, 5)
    names = {call["tool_use_id"]: call["tool_name"] for call in step["tool_calls"]}
    assert names == {
        "toolu_03": "Skill",
        "toolu_04": "TaskCreate",
        "toolu_07": "TaskCreate",
        "toolu_08": "TaskCreate",
        "toolu_05": "TodoWrite",
    }
    assert len(step["tool_calls"]) == len(step["tool_results"]) == 5
    assert {result["tool_use_id"] for result in step["tool_results"]} == set(names)


@pytest.mark.parametrize("macro_con", ["lake"], indirect=True)
def test_the_lake_keeps_calls_and_results_in_source_order(
    macro_con: duckdb.DuckDBPyConnection,
) -> None:
    (step,) = _rows(macro_con, RICH, 5, 5)
    order = ["toolu_03", "toolu_04", "toolu_07", "toolu_08", "toolu_05"]
    assert [call["tool_use_id"] for call in step["tool_calls"]] == order
    assert [result["tool_use_id"] for result in step["tool_results"]] == order


def test_arguments_stay_json_and_a_string_result_is_its_text(
    macro_con: duckdb.DuckDBPyConnection,
) -> None:
    (step,) = _rows(macro_con, RICH, 5, 5)
    row = macro_con.execute(
        "SELECT json_extract_string(call.tool_input, '$.skill') "
        "FROM (SELECT unnest(tool_calls) AS call FROM transcript(?, 5, 5)) "
        "WHERE call.tool_name = 'Skill'",
        [RICH],
    ).fetchone()
    assert row == ("personal-plugins:erpaval",)
    contents = {result["tool_use_id"]: result["content"] for result in step["tool_results"]}
    assert contents["toolu_03"] == "Skill loaded"
    assert contents["toolu_07"] == '{"taskId":"42"}'


def test_a_step_without_tools_has_empty_lists(macro_con: duckdb.DuckDBPyConnection) -> None:
    (step,) = _rows(macro_con, RICH, 4, 4)
    assert step["tool_calls"] == []
    assert step["tool_results"] == []


def test_the_error_flag_is_what_the_transcript_stated(
    macro_con: duckdb.DuckDBPyConnection,
) -> None:
    (planned,) = _rows(macro_con, RICH, 2, 2)
    flags = {result["tool_use_id"]: result["is_error"] for result in planned["tool_results"]}
    assert flags == {"toolu_01": None, "toolu_02": False}
    (failed,) = _rows(macro_con, SMALL, 2, 2)
    assert [result["is_error"] for result in failed["tool_results"]] == [True]


def test_a_subagent_step_names_its_agent(macro_con: duckdb.DuckDBPyConnection) -> None:
    main, side = _rows(macro_con, RICH, 2, 3)
    assert (main["is_sidechain"], main["agent_id"]) == (False, None)
    assert (side["is_sidechain"], side["agent_id"]) == (True, "agent-r1")

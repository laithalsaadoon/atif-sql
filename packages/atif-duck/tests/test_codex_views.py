# SPDX-License-Identifier: Apache-2.0

"""The view surface over a CODEX corpus: agent identity and the cache split.

A separate fixture corpus rather than a third session in ``duck_fixtures``: the
two-session fixture's counts are asserted all over ``test_duck_views.py``, and a
Codex session added to it would restate every one of those numbers for no gain.
The trajectory (``duck_fixtures.codex_trajectory``) is handwritten in harbor's
Codex shape (no dependency on atif-converter — the independence contract), so
what these tests pin is the SQL's reading of that shape.
"""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest
from duck_fixtures import (
    CODEX_CHILD_SESSION_ID,
    CODEX_GRANDCHILD_SESSION_ID,
    CODEX_SESSION_ID,
    codex_subagent_trajectory,
    register_via,
    write_codex_session,
)

from atif_duck.domain.catalog import VIEW_SCHEMA


@pytest.fixture
def codex_corpus_root(tmp_path: Path) -> Path:
    """A one-session Codex corpus in the CONTRACT layout (see duck_fixtures)."""
    write_codex_session(tmp_path)
    return tmp_path


@pytest.fixture
def codex_con(
    codex_corpus_root: Path, read_path: str, shared_lakes_dir: Path
) -> duckdb.DuckDBPyConnection:
    connection = duckdb.connect(":memory:")
    register_via(connection, codex_corpus_root, read_path, lakes_dir=shared_lakes_dir)
    return connection


def test_sessions_reports_the_producing_agent(codex_con: duckdb.DuckDBPyConnection) -> None:
    """The one column every agent-aware query reads, straight from the trajectory."""
    row = codex_con.execute("SELECT agent, agent_version, model_name FROM sessions").fetchone()
    assert row is not None
    assert row[0] == "codex"
    assert row[1] == "0.154.0"
    assert row[2] == "bedrock-native/global.openai.gpt-6-astra"


def test_sessions_reads_codex_cwd_and_git_branch(codex_con: duckdb.DuckDBPyConnection) -> None:
    """Codex writes a cwd STRING and a git STRUCT where Claude Code writes sets."""
    row = codex_con.execute("SELECT cwd, git_branch FROM sessions").fetchone()
    assert row == ("/home/alice/proj", "feature/x")


def test_sessions_schema_still_matches_the_catalog(codex_con: duckdb.DuckDBPyConnection) -> None:
    """The drift catcher, re-run against a Codex corpus rather than a Claude Code one."""
    rows = codex_con.execute("DESCRIBE sessions").fetchall()
    assert tuple((str(r[0]), str(r[1])) for r in rows) == VIEW_SCHEMA["sessions"]


def test_cache_creation_reads_the_codex_spelling(codex_con: duckdb.DuckDBPyConnection) -> None:
    """``cache_write_input_tokens`` must reach the same column as Claude Code's key."""
    total = codex_con.execute("SELECT sum(cache_creation) FROM steps").fetchone()
    assert total is not None
    assert total[0] == 900


def test_steps_and_tool_calls_read_a_codex_trajectory(
    codex_con: duckdb.DuckDBPyConnection,
) -> None:
    counts = codex_con.execute(
        "SELECT count(*) FILTER (WHERE source = 'agent'), count(*) FROM steps"
    ).fetchone()
    assert counts == (2, 3)
    tool = codex_con.execute("SELECT tool_name, tool_use_id FROM tool_calls").fetchone()
    assert tool == ("exec_command", "call_1")


def test_tool_results_join_tool_calls_on_the_call_id(
    codex_con: duckdb.DuckDBPyConnection,
) -> None:
    row = codex_con.execute(
        """
        SELECT tc.tool_name, tr.content::VARCHAR
        FROM tool_calls tc JOIN tool_results tr USING (tool_use_id)
        """
    ).fetchone()
    assert row is not None
    assert row[0] == "exec_command"
    assert "marker-ok" in row[1]


def test_messages_keeps_the_developer_role_the_steps_flatten(
    codex_con: duckdb.DuckDBPyConnection,
) -> None:
    """The distinction harbor loses in the steps survives in the corpus."""
    types = {row[0] for row in codex_con.execute("SELECT DISTINCT type FROM messages").fetchall()}
    assert {"developer", "user", "assistant", "reasoning", "compacted"} <= types


def test_messages_flags_the_compaction_record(codex_con: duckdb.DuckDBPyConnection) -> None:
    row = codex_con.execute("SELECT uuid FROM messages WHERE is_compact_summary").fetchone()
    assert row == ("compacted:L17",)


def test_source_uuids_join_steps_back_to_messages(codex_con: duckdb.DuckDBPyConnection) -> None:
    """What the enrichment bought: step-to-raw-record identity, in SQL."""
    joined = codex_con.execute(
        """
        SELECT count(*)
        FROM steps s,
             UNNEST(json_extract(s.source_uuids, '$[*]')) AS u(source_uuid)
        JOIN messages m ON m.uuid = json_extract_string(source_uuid, '$')
        """
    ).fetchone()
    assert joined is not None
    assert joined[0] == 5


def test_loss_reports_carries_the_codex_gaps(codex_con: duckdb.DuckDBPyConnection) -> None:
    row = codex_con.execute(
        "SELECT records_total, gaps_observed::VARCHAR FROM loss_reports"
    ).fetchone()
    assert row is not None
    assert row[0] == 12
    assert "codex_" in row[1]


def test_model_used_and_cost_estimate_still_bind(codex_con: duckdb.DuckDBPyConnection) -> None:
    """Both macros bind over a Codex corpus, and the unpriced model is REPORTED.

    ``DEFAULT_PRICING`` carries Claude rates only, so a Codex session's steps
    are unpriced — and ``cost_estimate``'s trust signal is what says so, rather
    than a zero that reads like "free". The session's real spend is in
    ``sessions.total_cost_usd``, which harbor computes per API call.

    ``model_used`` is a SCALAR macro and ``cost_estimate`` a table macro, so
    they are called in the two different shapes the catalog declares.
    """
    from atif_duck.infrastructure.registry import register_macros

    register_macros(codex_con)
    model = codex_con.execute("SELECT model_used(?)", [CODEX_SESSION_ID]).fetchone()
    assert model is not None
    assert model[0] == "bedrock-native/global.openai.gpt-6-astra"
    estimate = codex_con.execute(
        "SELECT est_cost_usd, priced_steps, unpriced_steps FROM cost_estimate(?)",
        [CODEX_SESSION_ID],
    ).fetchone()
    assert estimate is not None
    assert estimate[1] == 0, "no Codex model is in DEFAULT_PRICING"
    assert estimate[2] == 2, "both agent steps are reported unpriced rather than free"

    total_cost = codex_con.execute("SELECT total_cost_usd FROM sessions").fetchone()
    assert total_cost is not None
    assert total_cost[0] == pytest.approx(0.0256)


def test_cost_estimate_prices_a_codex_session_from_a_caller_s_five_rate_row(
    codex_con: duckdb.DuckDBPyConnection,
) -> None:
    """A Codex step's cached input and cache writes land in the same token classes.

    The two agent steps hold 2,100 prompt tokens: 1,000 cached, 900 written to
    the cache (Codex's ``cache_write_input_tokens``) and 200 neither, with 48
    completion tokens. At (10, 50, 1, 12.5, 12.5) per million that is
    (200 * 10 + 1000 * 1 + 900 * 12.5 + 48 * 50) / 1e6, and one write rate
    makes the two estimates one.
    """
    from atif_duck.infrastructure.registry import register_macros

    model = "bedrock-native/global.openai.gpt-6-astra"
    register_macros(codex_con, pricing={model: (10.0, 50.0, 1.0, 12.5, 12.5)})
    estimate = codex_con.execute(
        "SELECT est_cost_usd, priced_steps, unpriced_steps, est_cost_usd_high "
        "FROM cost_estimate(?)",
        [CODEX_SESSION_ID],
    ).fetchone()
    assert estimate is not None
    assert (estimate[1], estimate[2]) == (2, 0)
    assert estimate[0] == pytest.approx(0.01665)
    assert estimate[3] == pytest.approx(0.01665)


_SUBAGENT_COLUMNS = (
    "session_id, agent_id, agent_type, description, parent_tool_call_id, parent_step_id, "
    "link_source, spawn_depth, parent_agent_id, first_ts::VARCHAR, last_ts::VARCHAR, step_count"
)


@pytest.fixture
def codex_family_con(
    tmp_path: Path, read_path: str, shared_lakes_dir: Path
) -> duckdb.DuckDBPyConnection:
    """A Codex corpus holding a session and the sub-agent session it spawned."""
    write_codex_session(tmp_path)
    write_codex_session(tmp_path, codex_subagent_trajectory())
    connection = duckdb.connect(":memory:")
    register_via(connection, tmp_path, read_path, lakes_dir=shared_lakes_dir)
    return connection


def test_subagents_lists_a_codex_sub_agent_under_its_parent(
    codex_family_con: duckdb.DuckDBPyConnection,
) -> None:
    """The parent is ``session_id`` as for Claude Code; the sub-agent is a session of its own."""
    rows = codex_family_con.execute(f"SELECT {_SUBAGENT_COLUMNS} FROM subagents").fetchall()
    assert rows == [
        (
            CODEX_SESSION_ID,
            CODEX_CHILD_SESSION_ID,
            None,
            None,
            None,
            None,
            "session_meta",
            1,
            None,
            "2026-09-11 17:27:01.5",
            "2026-09-11 17:27:03",
            3,
        )
    ]


def test_a_nested_codex_sub_agent_is_listed_under_the_sub_agent_that_spawned_it(
    tmp_path: Path, read_path: str, shared_lakes_dir: Path
) -> None:
    """Rows are keyed by the direct parent, and ``spawn_depth`` says how far down each is."""
    write_codex_session(tmp_path)
    write_codex_session(tmp_path, codex_subagent_trajectory())
    write_codex_session(
        tmp_path,
        codex_subagent_trajectory(
            CODEX_CHILD_SESSION_ID, session_id=CODEX_GRANDCHILD_SESSION_ID, spawn_depth=2
        ),
    )
    connection = duckdb.connect(":memory:")
    register_via(connection, tmp_path, read_path, lakes_dir=shared_lakes_dir)
    rows = connection.execute(
        "SELECT session_id, agent_id, spawn_depth, parent_agent_id FROM subagents ORDER BY spawn_depth"
    ).fetchall()
    assert rows == [
        (CODEX_SESSION_ID, CODEX_CHILD_SESSION_ID, 1, None),
        (CODEX_CHILD_SESSION_ID, CODEX_GRANDCHILD_SESSION_ID, 2, None),
    ]


def test_a_codex_sub_agent_with_no_stated_depth_has_none(
    tmp_path: Path, read_path: str, shared_lakes_dir: Path
) -> None:
    """A rollout whose lineage sits only at the top of ``session_meta`` states no depth."""
    trajectory = codex_subagent_trajectory()
    del trajectory["agent"]["extra"]["spawn_depth"]
    write_codex_session(tmp_path, trajectory)
    connection = duckdb.connect(":memory:")
    register_via(connection, tmp_path, read_path, lakes_dir=shared_lakes_dir)
    rows = connection.execute("SELECT agent_id, spawn_depth FROM subagents").fetchall()
    assert rows == [(CODEX_CHILD_SESSION_ID, None)]


def test_a_codex_sub_agents_steps_are_its_own_sessions(
    codex_family_con: duckdb.DuckDBPyConnection,
) -> None:
    """``agent_id`` is the sub-agent's session id, so that is the key its steps join on."""
    row = codex_family_con.execute(
        """
        SELECT p.session_id, count(*)
        FROM subagents sa
        JOIN sessions p ON p.session_id = sa.session_id
        JOIN steps s ON s.session_id = sa.agent_id
        GROUP BY p.session_id
        """
    ).fetchone()
    assert row == (CODEX_SESSION_ID, 3)


def test_subagents_schema_holds_with_codex_rows(
    codex_family_con: duckdb.DuckDBPyConnection,
) -> None:
    rows = codex_family_con.execute("DESCRIBE subagents").fetchall()
    assert tuple((str(r[0]), str(r[1])) for r in rows) == VIEW_SCHEMA["subagents"]


def test_a_root_codex_session_is_nobodys_subagent(codex_con: duckdb.DuckDBPyConnection) -> None:
    count = codex_con.execute("SELECT count(*) FROM subagents").fetchone()
    assert count == (0,)


def test_a_codex_sub_agent_is_listed_when_its_parent_is_not_in_the_corpus(
    tmp_path: Path, read_path: str, shared_lakes_dir: Path
) -> None:
    """Codex expires old rollouts, so the link must not depend on the parent being there."""
    write_codex_session(tmp_path, codex_subagent_trajectory("01a09182-0000-7000-8000-00000000dead"))
    connection = duckdb.connect(":memory:")
    register_via(connection, tmp_path, read_path, lakes_dir=shared_lakes_dir)
    rows = connection.execute("SELECT session_id, agent_id, step_count FROM subagents").fetchall()
    assert rows == [("01a09182-0000-7000-8000-00000000dead", CODEX_CHILD_SESSION_ID, 3)]

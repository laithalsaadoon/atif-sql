# SPDX-License-Identifier: Apache-2.0

"""Tests for the atif-duck registry — drift catchers + functional coverage.

Drift tests — the static catalog can lie, so these compare it to the DDL:

* ``test_view_schema_matches_describe`` — DESCRIBE per view over the fixture
  corpus must equal the static ``VIEW_SCHEMA`` dict column-for-column.
* ``test_macro_signatures_match_ddl`` — regex-parses ``CREATE OR REPLACE
  MACRO <name>(<args>)`` from the registry source and asserts equality with
  ``MACRO_SIGNATURES`` (and that its keys equal ``MACRO_NAMES``).

Functional tests run over the synthetic contract-shaped corpus built in
``conftest.py``.
"""

from __future__ import annotations

import inspect
import json
import re
from pathlib import Path
from typing import Any

import duckdb
import pytest
from duck_fixtures import EDGE_COUNTS, SESSION_IDS, register_via
from loguru import logger

from atif_duck.domain.catalog import (
    DEFAULT_PRICING,
    MACRO_NAMES,
    MACRO_OPTIONAL_PARAMS,
    MACRO_SIGNATURES,
    VIEW_NAMES,
    VIEW_SCHEMA,
)
from atif_duck.infrastructure import (
    find_text as find_text_module,
    hybrid_search as hybrid_search_module,
    text_search as text_search_module,
)
from atif_duck.infrastructure.authorship import register_authorship
from atif_duck.infrastructure.registry import register, register_macros


@pytest.fixture
def con(corpus_root: Path, read_path: str, shared_lakes_dir: Path) -> duckdb.DuckDBPyConnection:
    connection = duckdb.connect(":memory:")
    register_via(connection, corpus_root, read_path, lakes_dir=shared_lakes_dir)
    return connection


# ---------------------------------------------------------------------------
# Drift catchers
# ---------------------------------------------------------------------------


def test_view_schema_matches_describe(con: duckdb.DuckDBPyConnection) -> None:
    """Every entry in ``VIEW_SCHEMA`` must match an inline ``DESCRIBE``."""
    for view_name, expected_cols in VIEW_SCHEMA.items():
        rows = con.execute(f"DESCRIBE {view_name}").fetchall()
        observed_cols = tuple((str(r[0]), str(r[1])) for r in rows)
        assert observed_cols == expected_cols, (
            f"VIEW_SCHEMA[{view_name!r}] diverges from DESCRIBE output.\n"
            f"  expected: {expected_cols}\n  observed: {observed_cols}"
        )


def test_view_names_match_schema_keys() -> None:
    """``VIEW_NAMES`` and ``VIEW_SCHEMA`` must cover the same views."""
    assert set(VIEW_NAMES) == set(VIEW_SCHEMA)


def test_macro_signatures_match_ddl() -> None:
    """``MACRO_SIGNATURES`` must equal the args parsed from the DDL strings.

    The core macros live in four places: ``register_macros``,
    ``register_authorship`` (``step_author``, beside the views it feeds), the
    ``find_text`` module, whose DDL is a module constant, and the
    ``search_text`` module, which writes the macro twice (over the text index,
    and as the one that refuses when there is none). A parameter the DDL
    gives a default (``name := NULL``) is optional, and
    ``MACRO_OPTIONAL_PARAMS`` must list it.
    """
    source = (
        inspect.getsource(register_macros)
        + inspect.getsource(register_authorship)
        + inspect.getsource(find_text_module)
        + inspect.getsource(text_search_module)
        + inspect.getsource(hybrid_search_module)
    )
    pattern = re.compile(
        r"CREATE\s+OR\s+REPLACE\s+MACRO\s+(\w+)\s*\(([^)]*)\)",
        re.IGNORECASE,
    )
    parsed: dict[str, tuple[str, ...]] = {}
    optional: dict[str, tuple[str, ...]] = {}
    for match in pattern.finditer(source):
        name = match.group(1)
        raw_args = match.group(2).strip()
        args = [arg.strip() for arg in raw_args.split(",")] if raw_args else []
        required = tuple(arg for arg in args if ":=" not in arg)
        defaulted = tuple(arg.split(":=")[0].strip() for arg in args if ":=" in arg)
        # A macro written more than once is written the same way each time.
        assert parsed.setdefault(name, required) == required, name
        assert optional.setdefault(name, defaulted) == defaulted, name
    assert {name: params for name, params in optional.items() if params} == MACRO_OPTIONAL_PARAMS
    assert parsed == MACRO_SIGNATURES, (
        f"DDL-parsed macro signatures diverge from MACRO_SIGNATURES.\n"
        f"  DDL: {parsed}\n  static: {MACRO_SIGNATURES}"
    )
    assert set(MACRO_SIGNATURES) == set(MACRO_NAMES), (
        f"MACRO_SIGNATURES keys must match MACRO_NAMES.\n"
        f"  signatures: {set(MACRO_SIGNATURES)}\n  names: {set(MACRO_NAMES)}"
    )


def test_all_macros_registered(con: duckdb.DuckDBPyConnection) -> None:
    """Every catalog macro must exist on the registered connection."""
    rows = con.execute(
        """
        SELECT DISTINCT function_name
        FROM duckdb_functions()
        WHERE schema_name = 'main'
          AND function_type IN ('macro', 'table_macro')
        """
    ).fetchall()
    registered = {str(r[0]) for r in rows}
    assert set(MACRO_NAMES) <= registered


# ---------------------------------------------------------------------------
# Functional coverage — sessions and steps
# ---------------------------------------------------------------------------


def test_sessions_count_and_fields(con: duckdb.DuckDBPyConnection) -> None:
    rows = con.execute(
        "SELECT session_id, cwd, git_branch, agent_steps, step_count "
        "FROM sessions ORDER BY session_id"
    ).fetchall()
    assert [r[0] for r in rows] == SESSION_IDS
    assert rows[0][1] == "/home/alice/proj"
    assert rows[0][2] == "main"
    assert rows[0][3] == 4  # agent-source steps in session 1
    assert rows[0][4] == 7
    assert rows[1][4] == 2


def test_steps_count(con: duckdb.DuckDBPyConnection) -> None:
    total = con.execute("SELECT count(*) FROM steps").fetchone()
    assert total is not None
    assert total[0] == 9  # 7 + 2


def test_steps_token_columns_including_cache_creation(
    con: duckdb.DuckDBPyConnection,
) -> None:
    """cache_creation must be recovered from metrics.extra (fidelity gap 6)."""
    row = con.execute(
        "SELECT prompt_tokens, completion_tokens, cached_tokens, cache_creation, "
        "llm_call_count FROM steps WHERE session_id = ? AND step_id = 5",
        [SESSION_IDS[0]],
    ).fetchone()
    assert row == (63073, 396, 60118, 2953, 1)


def test_steps_sidechain_and_compact_flags(con: duckdb.DuckDBPyConnection) -> None:
    sidechain = con.execute(
        "SELECT step_id FROM steps WHERE session_id = ? AND is_sidechain ORDER BY step_id",
        [SESSION_IDS[0]],
    ).fetchall()
    assert [r[0] for r in sidechain] == [3, 4]
    compact = con.execute(
        "SELECT step_id, message FROM steps WHERE session_id = ? AND is_compact_summary",
        [SESSION_IDS[0]],
    ).fetchall()
    assert len(compact) == 1
    # List-typed ContentPart message flattens text parts with blank lines.
    assert compact[0] == (7, "Session summary part one.\n\nPart two.")


def test_steps_source_uuids_enrichment(con: duckdb.DuckDBPyConnection) -> None:
    row = con.execute(
        "SELECT source_uuids FROM steps WHERE session_id = ? AND step_id = 2",
        [SESSION_IDS[0]],
    ).fetchone()
    assert row is not None
    assert row[0] == '["a-1","a-2"]'


def test_subagent_steps_is_sidechain_filter(con: duckdb.DuckDBPyConnection) -> None:
    total = con.execute("SELECT count(*) FROM subagent_steps").fetchone()
    assert total is not None
    assert total[0] == 2


# ---------------------------------------------------------------------------
# Functional coverage — messages COMPAT view (edges-derived)
# ---------------------------------------------------------------------------


def test_messages_rows_equal_edges_lines(con: duckdb.DuckDBPyConnection) -> None:
    rows = con.execute("SELECT session_id, count(*) FROM messages GROUP BY session_id").fetchall()
    assert dict(rows) == EDGE_COUNTS


def test_messages_carries_raw_record_identity(con: duckdb.DuckDBPyConnection) -> None:
    """The dropped attachment record survives in messages (not in steps)."""
    row = con.execute(
        "SELECT type, parent_uuid, is_compact_summary FROM messages WHERE uuid = 'att-1'"
    ).fetchone()
    assert row == ("attachment", None, False)
    compact = con.execute("SELECT is_compact_summary FROM messages WHERE uuid = 'u-2'").fetchone()
    assert compact is not None
    assert compact[0] is True


def test_messages_parent_uuid_is_varchar(con: duckdb.DuckDBPyConnection) -> None:
    """parent_uuid must be VARCHAR, not a JSON union, so recursive-CTE walks work."""
    cols = {row[0]: row[1] for row in con.execute("DESCRIBE messages").fetchall()}
    assert cols["parent_uuid"] == "VARCHAR"


# ---------------------------------------------------------------------------
# Functional coverage — tool_calls and tool_results
# ---------------------------------------------------------------------------


def test_tool_calls_count_and_mapping(con: duckdb.DuckDBPyConnection) -> None:
    total = con.execute("SELECT count(*) FROM tool_calls").fetchone()
    assert total is not None
    assert total[0] == 9  # 8 in session 1 + 1 in session 2
    row = con.execute(
        "SELECT tool_name, tool_use_id, json_extract_string(tool_input, '$.subagent_type') "
        "FROM tool_calls WHERE tool_use_id = 'toolu_02'"
    ).fetchone()
    assert row == ("Task", "toolu_02", "general-purpose")


def test_tool_results_join_tool_calls(con: duckdb.DuckDBPyConnection) -> None:
    total = con.execute("SELECT count(*) FROM tool_results").fetchone()
    assert total is not None
    assert total[0] == 9
    joined = con.execute(
        "SELECT count(*) FROM tool_calls tc JOIN tool_results tr USING (tool_use_id)"
    ).fetchone()
    assert joined is not None
    assert joined[0] == 9


# ---------------------------------------------------------------------------
# Functional coverage — todos and tasks
# ---------------------------------------------------------------------------


def test_todo_events_count(con: duckdb.DuckDBPyConnection) -> None:
    total = con.execute("SELECT count(*) FROM todo_events").fetchone()
    assert total is not None
    assert total[0] == 5  # 2 + 2 in session 1, 1 in session 2


def test_todo_state_current_latest_wins(con: duckdb.DuckDBPyConnection) -> None:
    rows = dict(
        con.execute(
            "SELECT subject, status FROM todo_state_current WHERE session_id = ?",
            [SESSION_IDS[0]],
        ).fetchall()
    )
    # The second TodoWrite snapshot (step 5) is the current state.
    assert rows == {"Task A": "completed", "Task B": "in_progress"}


def test_subagent_spawns_detected(con: duckdb.DuckDBPyConnection) -> None:
    rows = con.execute(
        "SELECT spawn_tool, subagent_type, description FROM subagent_spawns"
    ).fetchall()
    assert rows == [("Task", "general-purpose", "Research the API")]


def test_tasks_state_current_recovers_task_id(con: duckdb.DuckDBPyConnection) -> None:
    """Every COALESCE branch of the task_id recovery must be reachable.

    ``regexp_extract`` returns '' rather than NULL on a no-match, and ''
    satisfies COALESCE — so without the NULLIF guard the $.taskId and
    creation-order branches are dead code and the two non-prose results both
    key on ''. Asserting all three subjects pins each branch.
    """
    rows = dict(
        con.execute(
            "SELECT subject, task_id FROM tasks_state_current WHERE session_id = ?",
            [SESSION_IDS[0]],
        ).fetchall()
    )
    assert rows == {
        "Ship duck views": "1",  # "Task #1 created successfully"
        "Wire the CLI": "42",  # {"taskId": "42"}
        "Write the docs": "3",  # no id in the result -> creation order
    }
    empty = con.execute(
        "SELECT count(*) FROM tasks_state_current WHERE task_id = '' OR task_id IS NULL"
    ).fetchone()
    assert empty is not None
    assert empty[0] == 0


def test_tasks_state_current_does_not_collide_task_ids(
    con: duckdb.DuckDBPyConnection,
) -> None:
    """Distinct tasks must not share one key, or they share one status.

    A collapsed-to-'' task_id makes every colliding row match the same
    latest_status row in the join, so a status set on one task leaks onto the
    others. Session 1's TaskUpdate targets task 1 only.
    """
    ids = con.execute(
        "SELECT count(*), count(DISTINCT task_id) FROM tasks_state_current WHERE session_id = ?",
        [SESSION_IDS[0]],
    ).fetchone()
    assert ids is not None
    assert ids[0] == ids[1] == 3
    statuses = dict(
        con.execute(
            "SELECT subject, status FROM tasks_state_current WHERE session_id = ?",
            [SESSION_IDS[0]],
        ).fetchall()
    )
    assert statuses == {
        "Ship duck views": "completed",
        "Wire the CLI": "pending",
        "Write the docs": "pending",
    }


# ---------------------------------------------------------------------------
# Functional coverage — skills
# ---------------------------------------------------------------------------


def test_skill_invocations_both_shapes(con: duckdb.DuckDBPyConnection) -> None:
    rows = con.execute(
        "SELECT source, skill_id, args FROM skill_invocations ORDER BY source"
    ).fetchall()
    assert rows == [
        ("slash_command", "foo", "--fast now"),
        ("tool", "personal-plugins:erpaval", "implement the duck views"),
    ]


def test_skill_usage_builtin_heuristic(con: duckdb.DuckDBPyConnection) -> None:
    rows = con.execute(
        "SELECT skill_id, skill_name, plugin, is_builtin FROM skill_usage ORDER BY skill_id"
    ).fetchall()
    assert rows == [
        ("foo", "foo", None, True),
        ("personal-plugins:erpaval", "erpaval", "personal-plugins", False),
    ]


# ---------------------------------------------------------------------------
# Functional coverage — loss reports
# ---------------------------------------------------------------------------


def test_loss_reports_per_session(con: duckdb.DuckDBPyConnection) -> None:
    rows = con.execute(
        "SELECT session_id, records_total, records_converted, records_dropped "
        "FROM loss_reports ORDER BY session_id"
    ).fetchall()
    assert rows == [(SESSION_IDS[0], 9, 8, 1), (SESSION_IDS[1], 3, 2, 1)]
    gaps = con.execute(
        "SELECT json_extract_string(gaps_observed, '$[0]') FROM loss_reports LIMIT 1"
    ).fetchone()
    assert gaps is not None
    assert gaps[0] == "parent_chain_flattened"


def test_loss_reports_carry_records_captured_or_null(con: duckdb.DuckDBPyConnection) -> None:
    """A report written before records_captured existed reads NULL, not 0."""
    rows = con.execute(
        "SELECT session_id, records_captured FROM loss_reports ORDER BY session_id"
    ).fetchall()
    assert rows == [(SESSION_IDS[0], None), (SESSION_IDS[1], None)]


# ---------------------------------------------------------------------------
# Functional coverage — session events and reported cost
# ---------------------------------------------------------------------------


def test_session_events_rows_in_seq_order(con: duckdb.DuckDBPyConnection) -> None:
    rows = con.execute(
        "SELECT session_id, seq, event_type, subtype, ts IS NULL, tool_use_id, "
        "payload_truncated FROM session_events ORDER BY session_id, seq"
    ).fetchall()
    assert rows == [
        (SESSION_IDS[0], 0, "attachment", "hook_success", False, "toolu_1", False),
        (SESSION_IDS[0], 1, "system", "api_error", False, None, True),
        (SESSION_IDS[0], 2, "cost-state", None, True, None, False),
    ]


def test_session_events_payload_is_parsed_json(con: duckdb.DuckDBPyConnection) -> None:
    row = con.execute(
        "SELECT json_extract_string(payload, '$.content'), payload_bytes "
        "FROM session_events WHERE subtype = 'hook_success'"
    ).fetchone()
    assert row == ("ok — ünïcode", 72)


def test_session_events_join_their_step_through_source_uuids(
    con: duckdb.DuckDBPyConnection,
) -> None:
    rows = con.execute(
        "SELECT e.subtype, s.step_id FROM session_events e "
        "JOIN steps s ON s.session_id = e.session_id "
        "AND list_contains(CAST(s.source_uuids AS VARCHAR[]), e.parent_uuid) "
        "ORDER BY e.seq"
    ).fetchall()
    assert [subtype for subtype, _ in rows] == ["hook_success", "api_error"]


def test_sessions_report_both_costs(con: duckdb.DuckDBPyConnection) -> None:
    rows = con.execute(
        "SELECT session_id, total_cost_usd, reported_cost_usd FROM sessions ORDER BY session_id"
    ).fetchall()
    assert rows == [(SESSION_IDS[0], 1.79, 0.4125), (SESSION_IDS[1], 0.0016, None)]


# ---------------------------------------------------------------------------
# Functional coverage — macros
# ---------------------------------------------------------------------------


def test_ago_macro_returns_past_timestamp(con: duckdb.DuckDBPyConnection) -> None:
    row = con.execute("SELECT ago('14 days') < current_timestamp").fetchone()
    assert row is not None
    assert row[0] is True


def test_model_used(con: duckdb.DuckDBPyConnection) -> None:
    row = con.execute("SELECT model_used(?)", [SESSION_IDS[0]]).fetchone()
    assert row is not None
    assert row[0] == "claude-opus-4-6"


def test_cost_estimate_positive_and_prefix_matched(
    con: duckdb.DuckDBPyConnection,
) -> None:
    """Session 2 carries a DATED model id; the pricing join must strip it.

    haiku pricing (1.0, 5.0, 0.1, 1.25, 2.0): of the step's 1000 prompt
    tokens 300 are cache hits and 100 cache writes, so 600 are uncached.
    (600 * 1.0 + 300 * 0.1 + 100 * 1.25 + 200 * 5.0) / 1e6 = 0.001755 USD,
    and 0.00183 with the writes at the 1-hour rate.

    Also pins the trust signal's reachability: both counters skip steps with
    no model_name, so session 2's USER step lands in NEITHER bucket and
    unpriced_steps is 0 at full pricing coverage. Counting user turns as
    unpriced would make the documented ``unpriced_steps = 0`` condition
    unreachable for any session containing a single user message.
    """
    row = con.execute(
        "SELECT est_cost_usd, priced_steps, unpriced_steps, est_cost_usd_high "
        "FROM cost_estimate(?)",
        [SESSION_IDS[1]],
    ).fetchone()
    assert row is not None
    assert row[0] == pytest.approx(0.001755)
    assert (row[1], row[2]) == (1, 0)
    assert row[3] == pytest.approx(0.00183)
    # Session 2 has a user step that carries no model; it must not inflate
    # either counter.
    user_steps = con.execute(
        "SELECT count(*) FROM steps WHERE session_id = ? AND model_name IS NULL",
        [SESSION_IDS[1]],
    ).fetchone()
    assert user_steps is not None
    assert user_steps[0] == 1
    # Session 1 is all claude-opus-4-6 at (5.0, 25.0, 0.5, 6.25, 10.0). Its four
    # agent steps sum to 106 uncached input, 123,118 cache-hit, 97,847
    # cache-write and 1,244 completion tokens, so the estimate is
    # (106 * 5.0 + 123118 * 0.5 + 97847 * 6.25 + 1244 * 25.0) / 1e6, and the
    # high one has the writes at 10.0. Asserted EXACTLY, not merely positive: a
    # positivity check passes at any rate, so a 20x error on the one model every
    # cost test exercises would go unseen.
    opus = con.execute(
        "SELECT est_cost_usd, est_cost_usd_high FROM cost_estimate(?)", [SESSION_IDS[0]]
    ).fetchone()
    assert opus is not None
    assert opus[0] == pytest.approx(0.70473275)
    assert opus[1] == pytest.approx(1.071659)


def test_cost_estimate_charges_each_token_class_at_its_own_rate(corpus_root: Path) -> None:
    """One rate at a time: the estimate moves by that class's tokens and no others.

    Session 2's one agent step holds 600 uncached input, 300 cache-hit, 100
    cache-write and 200 completion tokens. A row with a single rate set to 1.0
    per million and the rest 0 prices exactly that class, so a rate applied to
    the wrong column, or a class charged twice, shows as a wrong count here. A
    row may not put the 1-hour write rate below the 5-minute one, so the
    5-minute rate is told apart by the row that sets both.
    """
    expected = {
        (1.0, 0.0, 0.0, 0.0, 0.0): (600, 600),
        (0.0, 1.0, 0.0, 0.0, 0.0): (200, 200),
        (0.0, 0.0, 1.0, 0.0, 0.0): (300, 300),
        (0.0, 0.0, 0.0, 0.0, 1.0): (0, 100),
        (0.0, 0.0, 0.0, 1.0, 1.0): (100, 100),
    }
    for rates, (low_tokens, high_tokens) in expected.items():
        connection = duckdb.connect(":memory:")
        register(connection, corpus_root, pricing={"claude-haiku-4-5": rates})
        row = connection.execute(
            "SELECT est_cost_usd, est_cost_usd_high FROM cost_estimate(?)", [SESSION_IDS[1]]
        ).fetchone()
        assert row is not None
        assert row[0] == pytest.approx(low_tokens / 1e6), rates
        assert row[1] == pytest.approx(high_tokens / 1e6), rates


def test_cost_estimate_keeps_a_two_rate_row_at_the_estimate_it_gave(corpus_root: Path) -> None:
    """A caller's (in_rate, out_rate) row prices as it did before cache rates.

    That holds for a step whose cached and written counts fit inside its
    prompt count, as every step here does; where they do not fit, uncached
    input is zero where it used to be negative.
    Cache hits are charged nothing and cache writes the input rate, so session
    1 at (5.0, 25.0) is (97953 * 5.0 + 1244 * 25.0) / 1e6: the 106 uncached
    and 97,847 cache-write tokens at the input rate, the 123,118 cache hits at
    nothing. With one write rate there is one estimate, so the two columns
    agree.
    """
    connection = duckdb.connect(":memory:")
    register(connection, corpus_root, pricing={"claude-opus-4-6": (5.0, 25.0)})
    row = connection.execute(
        "SELECT est_cost_usd, est_cost_usd_high FROM cost_estimate(?)", [SESSION_IDS[0]]
    ).fetchone()
    assert row is not None
    assert row[0] == pytest.approx(0.520865)
    assert row[1] == pytest.approx(0.520865)


def _reprice_session_two(corpus_root: Path, model: str, metrics: dict[str, int]) -> None:
    """Put session 2's one agent step on ``model`` with the given token counts."""
    path = corpus_root / "sessions" / SESSION_IDS[1] / "trajectory.json"
    trajectory = json.loads(path.read_text())
    trajectory["agent"]["model_name"] = model
    (step,) = [step for step in trajectory["steps"] if step["source"] == "agent"]
    step["model_name"] = model
    step["metrics"]["prompt_tokens"] = metrics["prompt"]
    step["metrics"]["cached_tokens"] = metrics["reads"]
    step["metrics"]["completion_tokens"] = metrics["completion"]
    step["metrics"]["extra"]["cache_creation_input_tokens"] = metrics["writes"]
    path.write_text(json.dumps(trajectory, separators=(",", ":")))


@pytest.mark.parametrize(
    ("metrics", "low", "high"),
    [
        # 100,000 prompt tokens is not over the length: the first row's rates.
        # (30000 * 0.1 + 60000 * 0.01 + 10000 * 0.125 + 1000 * 0.5) / 1e6, and the
        # writes at 0.2.
        (
            {"prompt": 100_000, "reads": 60_000, "writes": 10_000, "completion": 1_000},
            0.00535,
            0.0061,
        ),
        # One token more is over it, cache hits and writes counted: the second row's.
        # (30001 * 0.5 + 60000 * 0.05 + 10000 * 0.625 + 1000 * 2.5) / 1e6, and the
        # writes at 1.0.
        (
            {"prompt": 100_001, "reads": 60_000, "writes": 10_000, "completion": 1_000},
            0.0267505,
            0.0305005,
        ),
        # (30000 * 0.5 + 100000 * 0.05 + 20000 * 0.625 + 1000 * 2.5) / 1e6, and the
        # writes at 1.0.
        (
            {"prompt": 150_000, "reads": 100_000, "writes": 20_000, "completion": 1_000},
            0.035,
            0.0425,
        ),
    ],
)
def test_cost_estimate_prices_a_long_haiku_5_5_prompt_at_its_higher_rates(
    corpus_root: Path, metrics: dict[str, int], low: float, high: float
) -> None:
    """Claude Haiku 5.5 is priced by prompt length, and the default table holds both rows.

    The length is every input token of the request, so a prompt that is long
    only because of its cache hits pays the higher rates on all of it.
    """
    _reprice_session_two(corpus_root, "claude-haiku-5-5", metrics)
    connection = duckdb.connect(":memory:")
    register(connection, corpus_root)
    row = connection.execute(
        "SELECT est_cost_usd, priced_steps, unpriced_steps, est_cost_usd_high "
        "FROM cost_estimate(?)",
        [SESSION_IDS[1]],
    ).fetchone()
    assert row is not None
    assert (row[1], row[2]) == (1, 0)
    assert row[0] == pytest.approx(low)
    assert row[3] == pytest.approx(high)


def test_a_caller_s_eleven_number_row_prices_a_second_tier(corpus_root: Path) -> None:
    """The tier is a form of a row, not a property of one model's name."""
    row = (1.0, 0.0, 0.0, 0.0, 0.0, 500, 3.0, 0.0, 0.0, 0.0, 0.0)
    connection = duckdb.connect(":memory:")
    register(connection, corpus_root, pricing={"claude-haiku-4-5": row})
    # Session 2's step has a 1,000-token prompt, 600 of it uncached: over 500, so 3.0.
    got = connection.execute(
        "SELECT est_cost_usd, est_cost_usd_high FROM cost_estimate(?)", [SESSION_IDS[1]]
    ).fetchone()
    assert got is not None
    assert got[0] == pytest.approx(600 * 3.0 / 1e6)
    assert got[1] == pytest.approx(600 * 3.0 / 1e6)


@pytest.mark.parametrize(
    "row",
    [
        (),
        (5.0,),
        (5.0, 25.0, 0.5),
        (5.0, 25.0, 0.5, 6.25),
        (5.0, 25.0, 0.5, 6.25, 10.0, 200_000),
        (5.0, 25.0, 0.5, 6.25, 10.0, 200_000, 10.0, 37.5, 1.0, 12.5),
        (5.0, 25.0, 0.5, 6.25, 10.0, 200_000, 10.0, 37.5, 1.0, 12.5, 20.0, 1.0),
        "12345",
        ("5.0", "25.0"),
        (5.0, None),
        (True, 25.0),
        (-5.0, 25.0),
        (float("nan"), 25.0),
        (5.0, float("inf")),
        (10**400, 25.0),
        (5.0, 25.0, 0.5, 10.0, 6.25),
        (5.0, 25.0, 0.5, 6.25, 10.0, 0, 10.0, 37.5, 1.0, 12.5, 20.0),
        (5.0, 25.0, 0.5, 6.25, 10.0, 200_000, 10.0, 37.5, 1.0, 20.0, 12.5),
    ],
)
def test_a_pricing_row_that_is_no_row_of_rates_is_refused(corpus_root: Path, row: Any) -> None:
    """A row with a rate missing, or a value that is no rate, is an error that names the model.

    Never a token class priced at nothing, a rate read out of a string, or a
    second estimate that is the lower one.
    """
    connection = duckdb.connect(":memory:")
    with pytest.raises(ValueError, match="claude-opus-4-6"):
        register(connection, corpus_root, pricing={"claude-opus-4-6": row})


def test_cost_estimate_high_is_never_below_the_estimate(con: duckdb.DuckDBPyConnection) -> None:
    """The 1-hour write rate is the higher one, so the second estimate is the upper one."""
    for session_id in SESSION_IDS:
        row = con.execute(
            "SELECT est_cost_usd, est_cost_usd_high FROM cost_estimate(?)", [session_id]
        ).fetchone()
        assert row is not None
        assert row[0] <= row[1], session_id


def test_cost_estimate_takes_a_session_id_from_a_caller_s_alias(
    con: duckdb.DuckDBPyConnection,
) -> None:
    """A correlated call prices each session alone.

    DuckDB puts the argument into the macro's body as written. A body that
    read ``steps s`` and filtered on ``session_id`` took a caller's
    ``s.session_id``, or its bare ``session_id``, for its own column and
    returned the sum over every session on each row.
    """
    for argument in ("s.session_id", "session_id"):
        rows = con.execute(
            "SELECT s.session_id, c.est_cost_usd, c.est_cost_usd_high "
            "FROM (SELECT DISTINCT session_id FROM steps) s, "
            f"LATERAL cost_estimate({argument}) c"
        ).fetchall()
        assert {row[0] for row in rows} >= set(SESSION_IDS[:2]), argument
        for session_id, low, high in rows:
            alone = con.execute(
                "SELECT est_cost_usd, est_cost_usd_high FROM cost_estimate(?)", [session_id]
            ).fetchone()
            assert alone == (low, high), (argument, session_id)
        assert len({row[1] for row in rows if row[0] in SESSION_IDS[:2]}) == 2, argument


@pytest.mark.parametrize(
    ("pricing", "priced", "low"),
    [
        # No row holds a tier, and the model's own five-rate row prices its step:
        # (600 * 5.0 + 300 * 0.5 + 100 * 6.25 + 50 * 25.0) / 1e6.
        ({"__no_tier__": (5.0, 25.0, 0.5, 6.25, 10.0)}, 1, 0.005025),
        # No row at all: the step is unpriced, not priced at nothing.
        ({}, 0, None),
    ],
)
def test_a_placeholder_row_matches_no_model_name(
    corpus_root: Path, pricing: dict[str, tuple[float, ...]], priced: int, low: float | None
) -> None:
    """An empty ``VALUES`` list is not SQL, so each list gets a row when it has none.

    That row's model is NULL, which no name equals: a step whose model is
    named as the placeholder once was is priced from its own row or counted
    unpriced.
    """
    name = "__no_tier__" if pricing else "__no_pricing__"
    _reprice_session_two(
        corpus_root, name, {"prompt": 1_000, "reads": 300, "writes": 100, "completion": 50}
    )
    connection = duckdb.connect(":memory:")
    register(connection, corpus_root, pricing=pricing)
    row = connection.execute(
        "SELECT est_cost_usd, priced_steps, unpriced_steps FROM cost_estimate(?)",
        [SESSION_IDS[1]],
    ).fetchone()
    assert row is not None
    assert (row[1], row[2]) == (priced, 1 - priced)
    assert row[0] == (pytest.approx(low) if low is not None else None)


def test_cost_estimate_reports_unpriced_steps(corpus_root: Path) -> None:
    """An unpriced model must be COUNTED, not silently dropped.

    An inner join drops unmatched steps, so a session mixing a priced and an
    unpriced model returns a partial number indistinguishable from a complete
    one. Pricing session 1's opus but not session 2's haiku makes session 2's
    only priced step vanish: est_cost_usd must go NULL with unpriced_steps > 0
    rather than reporting a confident zero-cost estimate.

    unpriced_steps is 1, not 2: the haiku agent step is the genuine pricing
    gap, while the user step carries no model and is excluded from both
    counters.
    """
    connection = duckdb.connect(":memory:")
    register(connection, corpus_root, pricing={"claude-opus-4-6": (5.0, 25.0)})
    row = connection.execute(
        "SELECT est_cost_usd, priced_steps, unpriced_steps FROM cost_estimate(?)",
        [SESSION_IDS[1]],
    ).fetchone()
    assert row is not None
    assert row[0] is None
    assert (row[1], row[2]) == (0, 1)
    # Session 1 IS priced, so its estimate stands and announces completeness
    # over its agent steps.
    priced = connection.execute(
        "SELECT est_cost_usd, unpriced_steps FROM cost_estimate(?)", [SESSION_IDS[0]]
    ).fetchone()
    assert priced is not None
    assert priced[0] > 0


def test_cost_estimate_leaves_a_synthetic_step_out_of_unpriced_steps(corpus_root: Path) -> None:
    """A step Claude Code wrote itself is no pricing gap.

    Claude Code records an API error or an interruption notice as an assistant
    message from the model ``<synthetic>``. No model was called for it, so no
    price is missing: counted as unpriced, one such step would keep its session
    from ever reaching ``unpriced_steps = 0``. Session 2 is one user step and
    one haiku step; with a notice appended it reports the same priced step,
    none unpriced, and the same dollars.
    """
    query = "SELECT est_cost_usd, priced_steps, unpriced_steps FROM cost_estimate(?)"
    before = duckdb.connect(":memory:")
    register(before, corpus_root)
    expected = before.execute(query, [SESSION_IDS[1]]).fetchone()
    assert expected is not None
    assert (expected[1], expected[2]) == (1, 0)

    path = corpus_root / "sessions" / SESSION_IDS[1] / "trajectory.json"
    trajectory = json.loads(path.read_text())
    trajectory["steps"].append(
        {
            "step_id": len(trajectory["steps"]) + 1,
            "timestamp": "2026-08-21T09:00:09.000Z",
            "source": "agent",
            "model_name": "<synthetic>",
            "message": "API Error: 529 Overloaded",
            "extra": {"is_sidechain": False, "source_uuids": ["a2-synthetic"]},
        }
    )
    path.write_text(json.dumps(trajectory, separators=(",", ":")))

    after = duckdb.connect(":memory:")
    register(after, corpus_root)
    notices = after.execute(
        "SELECT count(*) FROM steps WHERE session_id = ? AND model_name = '<synthetic>'",
        [SESSION_IDS[1]],
    ).fetchone()
    assert notices == (1,)
    row = after.execute(query, [SESSION_IDS[1]]).fetchone()
    assert row is not None
    assert row[0] == pytest.approx(expected[0])
    assert (row[1], row[2]) == (1, 0)


#: Every model DEFAULT_PRICING is expected to carry, with the published per-1M
#: list rates: (input, output, cache hit, 5-minute cache write, 1-hour cache
#: write). Transcribed from Anthropic's pricing page rather than from the table
#: under test, so this is an independent oracle. Compared for EQUALITY, not
#: containment: a subset check lets an entry be deleted or mispriced without
#: any test noticing, and the fixture corpus's own model (claude-opus-4-6) sits
#: in exactly that blind spot.
#:
#: Every row was read 2026-12-22T19:56Z in the "Model pricing" table of
#: platform.claude.com/docs/en/about-claude/pricing.md, whose columns are base
#: input, 5-minute cache writes, 1-hour cache writes, cache hits and output.
#: Claude Haiku 5.5 has two rows there, "for prompts up to 100,000 tokens" and
#: "for prompts over 100,000 tokens"; its row here is the first, the length,
#: then the second.
_EXPECTED_PRICING: dict[str, tuple[float, ...]] = {
    "claude-fable-5-2": (8.0, 40.0, 0.20, 10.0, 16.0),
    "claude-mythos-5-2": (8.0, 40.0, 0.20, 10.0, 16.0),
    "claude-fable-5-1": (10.0, 50.0, 0.25, 12.50, 20.0),
    "claude-mythos-5-1": (10.0, 50.0, 0.25, 12.50, 20.0),
    "claude-fable-5": (10.0, 50.0, 1.0, 12.50, 20.0),
    "claude-mythos-5": (10.0, 50.0, 1.0, 12.50, 20.0),
    "claude-opus-5-6": (4.0, 20.0, 0.20, 5.0, 8.0),
    "claude-opus-5-5": (4.0, 20.0, 0.20, 5.0, 8.0),
    "claude-opus-5": (5.0, 25.0, 0.50, 6.25, 10.0),
    "claude-opus-4-8": (5.0, 25.0, 0.50, 6.25, 10.0),
    "claude-opus-4-7": (5.0, 25.0, 0.50, 6.25, 10.0),
    "claude-opus-4-6": (5.0, 25.0, 0.50, 6.25, 10.0),
    "claude-opus-4-5": (5.0, 25.0, 0.50, 6.25, 10.0),
    "claude-sonnet-5-6": (2.0, 10.0, 0.10, 2.50, 4.0),
    "claude-sonnet-5-5": (2.0, 10.0, 0.10, 2.50, 4.0),
    "claude-sonnet-5": (2.0, 10.0, 0.20, 2.50, 4.0),
    "claude-sonnet-4-6": (3.0, 15.0, 0.30, 3.75, 6.0),
    "claude-sonnet-4-5": (3.0, 15.0, 0.30, 3.75, 6.0),
    "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125, 0.20, 100_000, 0.50, 2.50, 0.05, 0.625, 1.0),
    "claude-haiku-4-5": (1.0, 5.0, 0.10, 1.25, 2.0),
}


def test_default_pricing_matches_published_list_rates_exactly() -> None:
    """DEFAULT_PRICING must equal the oracle key-for-key and rate-for-rate.

    Equality catches all three drift directions a containment check misses: a
    deleted model (its steps silently become unpriced_steps), a mispriced model
    (a confidently wrong estimate), and an invented model absent from the
    published table.
    """
    assert DEFAULT_PRICING == _EXPECTED_PRICING


def test_default_pricing_rates_are_sane() -> None:
    """Every row holds five rates in the order the vendor's prices put them.

    A cache hit costs less than input, a 5-minute write more than input, a
    1-hour write more than a 5-minute one, and output more than input. A
    transposed or zeroed rate still joins cleanly and still reports
    unpriced_steps = 0, so the only thing standing between a typo and a
    confidently wrong cost estimate is this check.
    """
    for model, row in DEFAULT_PRICING.items():
        assert len(row) in (5, 11), model
        tiers = [row[:5]] if len(row) == 5 else [row[:5], row[6:]]
        for in_rate, out_rate, read_rate, write_5m_rate, write_1h_rate in tiers:
            assert 0 < read_rate < in_rate < write_5m_rate < write_1h_rate, model
            assert out_rate > in_rate, model
        if len(row) == 11:
            # The second tier starts at a real prompt length and costs more.
            assert row[5] >= 1, model
            assert all(above > below for below, above in zip(row[:5], row[6:], strict=True)), model


def test_cost_estimate_trust_signal_is_reachable_and_discriminating(
    corpus_root: Path,
) -> None:
    """unpriced_steps must separate a REAL pricing gap from ordinary user turns.

    The macro documents est_cost_usd as meaningful only when unpriced_steps = 0,
    so that condition has to be reachable at full coverage AND has to break when
    coverage is actually incomplete. Both sessions carry user steps, so a
    counter that included them would report unpriced_steps > 0 in every case
    below and the signal would carry no information.

    Session 1 is all-opus; session 2 is all-haiku. Pricing only opus therefore
    makes session 1 fully priced and session 2 fully unpriced, and the two
    columns must disagree accordingly.
    """
    complete = duckdb.connect(":memory:")
    register(complete, corpus_root)
    both_covered = complete.execute(
        """
        SELECT (SELECT unpriced_steps FROM cost_estimate($a)),
               (SELECT unpriced_steps FROM cost_estimate($b))
        """,
        {"a": SESSION_IDS[0], "b": SESSION_IDS[1]},
    ).fetchone()
    assert both_covered is not None
    # Full coverage: the documented trust condition is actually attainable.
    assert both_covered == (0, 0)

    partial = duckdb.connect(":memory:")
    register(partial, corpus_root, pricing={"claude-opus-4-6": (5.0, 25.0)})
    gap = partial.execute(
        """
        SELECT (SELECT unpriced_steps FROM cost_estimate($a)),
               (SELECT unpriced_steps FROM cost_estimate($b)),
               (SELECT priced_steps   FROM cost_estimate($a))
        """,
        {"a": SESSION_IDS[0], "b": SESSION_IDS[1]},
    ).fetchone()
    assert gap is not None
    # Session 1 stays trustworthy; session 2's real gap is announced.
    assert gap[0] == 0
    assert gap[1] > 0
    # The priced count tracks agent steps only, never the user turns.
    agent_steps = partial.execute(
        "SELECT count(*) FROM steps WHERE session_id = ? AND model_name IS NOT NULL",
        [SESSION_IDS[0]],
    ).fetchone()
    assert agent_steps is not None
    assert gap[2] == agent_steps[0]


def test_default_pricing_covers_no_unpriced_agent_steps(
    con: duckdb.DuckDBPyConnection,
) -> None:
    """Every model the fixture corpus actually uses must be priced.

    Guards the DEFAULT_PRICING/corpus drift that once left nearly every
    model-carrying step of a real store unpriced. Only agent
    steps carry a model_name.
    """
    unpriced = con.execute(
        """
        SELECT DISTINCT regexp_replace(model_name, '-\\d{8}$', '')
        FROM steps
        WHERE model_name IS NOT NULL
          AND regexp_replace(model_name, '-\\d{8}$', '') NOT IN (
              SELECT unnest($models)
          )
        """,
        {"models": list(DEFAULT_PRICING)},
    ).fetchall()
    assert unpriced == []


def test_tool_rank_orders_by_count(con: duckdb.DuckDBPyConnection) -> None:
    rows = con.execute("SELECT * FROM tool_rank(36500)").fetchall()
    counts = [int(r[1]) for r in rows]
    assert counts == sorted(counts, reverse=True)
    # TodoWrite (3, across both sessions) and TaskCreate (3) tie for the top,
    # so assert the tied SET rather than a nondeterministic first row.
    assert {r[0] for r in rows if r[1] == counts[0]} == {"TodoWrite", "TaskCreate"}
    assert counts[0] == 3


def test_todo_velocity(con: duckdb.DuckDBPyConnection) -> None:
    row = con.execute("SELECT todo_velocity(?)", [SESSION_IDS[0]]).fetchone()
    assert row is not None
    assert row[0] == pytest.approx(0.5)  # 1 completed of 2 subjects


def test_subagent_fanout_counts_spawns(con: duckdb.DuckDBPyConnection) -> None:
    row = con.execute("SELECT subagent_fanout(?)", [SESSION_IDS[0]]).fetchone()
    assert row is not None
    assert row[0] == 1
    row2 = con.execute("SELECT subagent_fanout(?)", [SESSION_IDS[1]]).fetchone()
    assert row2 is not None
    assert row2[0] == 0


def test_skill_rank_and_source_mix(con: duckdb.DuckDBPyConnection) -> None:
    rank = con.execute("SELECT skill_id, n FROM skill_rank(36500)").fetchall()
    assert set(rank) == {("foo", 1), ("personal-plugins:erpaval", 1)}
    # skill_source_mix excludes builtins — only the plugin skill remains.
    mix = con.execute("SELECT skill_id, n_tool, n_slash FROM skill_source_mix(36500)").fetchall()
    assert mix == [("personal-plugins:erpaval", 1, 0)]


# ---------------------------------------------------------------------------
# Registration behavior
# ---------------------------------------------------------------------------


def test_pricing_model_names_are_escaped(corpus_root: Path) -> None:
    """A quote in a model name must be a literal, not DDL.

    The pricing rows are interpolated into macro DDL, so an unescaped
    apostrophe closes the string literal and the rest of the name is parsed as
    SQL. Registration must succeed and the row must match by exact name.
    """
    connection = duckdb.connect(":memory:")
    hostile = "o'brien', 1.0, 2.0), ('injected"
    register(connection, corpus_root, pricing={hostile: (7.0, 11.0)})
    row = connection.execute(
        "SELECT est_cost_usd, priced_steps, unpriced_steps FROM cost_estimate(?)",
        [SESSION_IDS[1]],
    ).fetchone()
    assert row is not None
    # No real step carries that name, so nothing prices and the one
    # model-carrying step counts as unpriced.
    assert row[0] is None
    assert (row[1], row[2]) == (0, 1)


def test_register_is_idempotent(corpus_root: Path, con: duckdb.DuckDBPyConnection) -> None:
    """CREATE OR REPLACE everywhere: re-registering must not raise."""
    register(con, corpus_root)
    total = con.execute("SELECT count(*) FROM sessions").fetchone()
    assert total is not None
    assert total[0] == 2


def test_register_fails_loud_on_empty_corpus(tmp_path: Path) -> None:
    """An unmaterialized corpus is an error, not an empty result set."""
    connection = duckdb.connect(":memory:")
    with pytest.raises(duckdb.Error):
        register(connection, tmp_path)


def test_torn_session_dir_without_meta_is_invisible(corpus_root: Path) -> None:
    """A crashed writer (artifacts present, meta.json missing) contributes
    NOTHING to any view — the corpus stays queryable at the old generation
    instead of surfacing a torn artifact set — and the exclusion is LOGGED
    as skipped-incomplete (a silent gap is undiagnosable)."""
    torn_id = "33333333-3333-3333-3333-333333333333"
    complete = corpus_root / "sessions" / SESSION_IDS[0]
    torn = corpus_root / "sessions" / torn_id
    torn.mkdir(parents=True)
    # trajectory + edges written, crash before loss_report/meta.
    (torn / "trajectory.json").write_text(
        (complete / "trajectory.json").read_text().replace(SESSION_IDS[0], torn_id)
    )
    (torn / "edges.jsonl").write_text((complete / "edges.jsonl").read_text())

    warnings: list[str] = []
    sink_id = logger.add(lambda message: warnings.append(str(message)), level="WARNING")
    try:
        connection = duckdb.connect(":memory:")
        register(connection, corpus_root)
    finally:
        logger.remove(sink_id)

    session_rows = connection.execute("SELECT session_id FROM sessions ORDER BY 1").fetchall()
    assert [row[0] for row in session_rows] == SESSION_IDS
    for view, key in (("steps", "session_id"), ("messages", "session_id")):
        torn_rows = connection.execute(
            f"SELECT count(*) FROM {view} WHERE {key} = ?", [torn_id]
        ).fetchone()
        assert torn_rows is not None
        assert torn_rows[0] == 0
    skip_warnings = [w for w in warnings if "incomplete session dir" in w and torn_id in w]
    assert len(skip_warnings) == 1

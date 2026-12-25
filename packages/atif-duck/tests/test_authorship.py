# SPDX-License-Identifier: Apache-2.0

"""``step_author``, the three views on it and ``session_briefs``: every rule, kind and outcome.

The corpus here is built for the authorship surface: one session per
``session_outcomes.kind`` x ``outcome`` shape the live corpora show, each
carrying the machine-written user-role text that session kind really gets.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import duckdb
import pytest
from duck_fixtures import AUDIT_RULES, READ_PATHS, register_via

from atif_duck.domain import authorship
from atif_duck.domain.authorship import (
    AUTHOR_PREFIX_RULES,
    AUTHOR_STRIP_CHARS,
    AUTHOR_VALUES,
    HUMAN_META_PREFIXES,
    HUMAN_ORIGIN,
    INTERRUPT_PREFIXES,
    MACHINE_AUTHOR,
    ORIGIN_AUTHOR_RULES,
    SESSION_KINDS,
)

INTERACTIVE = "10000000-0000-0000-0000-000000000001"
AUDIT_PASS = "10000000-0000-0000-0000-000000000002"
AUDIT_BLOCK = "10000000-0000-0000-0000-000000000003"
ONE_SHOT = "10000000-0000-0000-0000-000000000004"
INTERRUPTED = "10000000-0000-0000-0000-000000000005"
NO_USER = "10000000-0000-0000-0000-000000000006"
MACHINE = "10000000-0000-0000-0000-000000000007"


def _step(
    step_id: int,
    source: str,
    message: str,
    *,
    sidechain: bool = False,
    compact: bool = False,
    origin: Any = None,
    meta: bool = False,
) -> dict[str, Any]:
    extra: dict[str, Any] = {
        "is_sidechain": sidechain,
        "source_uuids": [f"x-{step_id}"],
    }
    if compact:
        extra["is_compact_summary"] = True
    # The converter writes each key only when the record carried it, so a step
    # without them is also what a corpus converted before the keys existed holds.
    if origin is not None:
        extra["origin"] = origin
    if meta:
        extra["is_meta"] = True
    step: dict[str, Any] = {
        "step_id": step_id,
        "timestamp": f"2026-09-20T10:{step_id:02d}:00.000Z",
        "source": source,
        "message": message,
        "extra": extra,
    }
    if source == "agent":
        step["model_name"] = "claude-opus-4-6"
    return step


def _write(root: Path, session_id: str, turns: list[tuple[str, str, dict[str, Any]]]) -> None:
    steps = [_step(i + 1, src, msg, **flags) for i, (src, msg, flags) in enumerate(turns)]
    sdir = root / "sessions" / session_id
    sdir.mkdir(parents=True)
    trajectory = {
        "schema_version": "ATIF-v1.7",
        "session_id": session_id,
        "agent": {"name": "claude-code", "version": "2.1.218", "model_name": "claude-opus-4-6"},
        "steps": steps,
        "final_metrics": {"total_steps": len(steps)},
    }
    (sdir / "trajectory.json").write_text(json.dumps(trajectory, separators=(",", ":")))
    edges = [
        {
            "uuid": f"x-{s['step_id']}",
            "parent_uuid": None,
            "session_id": session_id,
            "ts": s["timestamp"],
            "type": "user" if s["source"] == "user" else "assistant",
            "is_sidechain": s["extra"]["is_sidechain"],
            "is_compact_summary": False,
            "message_id": None,
            "tool_use_ids": [],
            "source_file": "transcript.jsonl",
        }
        for s in steps
    ]
    (sdir / "edges.jsonl").write_text("\n".join(json.dumps(e) for e in edges) + "\n")
    (sdir / "loss_report.json").write_text(
        json.dumps(
            {
                "record_counts": {"user": 1},
                "records_total": 1,
                "records_converted": 1,
                "records_dropped": 0,
                "gaps_observed": [],
                "subagent_files_found": 0,
                "subagent_files_convertible": 0,
                "workflow_subagent_files_found": 0,
            }
        )
    )
    (sdir / "meta.json").write_text(
        json.dumps(
            {
                "session_id": session_id,
                "source_mtime_ns": 1,
                "source_files": ["transcript.jsonl"],
                "harbor_version": "0.22.0",
                "converter_version": "0.1.0",
                "materialized_at": "2026-09-20T11:00:00Z",
            }
        )
    )


_NONE: dict[str, Any] = {}


@pytest.fixture(scope="module", params=READ_PATHS)
def con(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> duckdb.DuckDBPyConnection:
    read_path = str(request.param)
    root = tmp_path_factory.mktemp("authorship")
    _write(
        root,
        INTERACTIVE,
        [
            ("user", "Refactor the auth middleware.", _NONE),
            ("agent", "Reading the middleware.", _NONE),
            ("user", "Base directory for this skill: /skills/x\n# Skill body", _NONE),
            ("user", "Delegate this.", {"sidechain": True}),
            ("agent", "Subagent done.", {"sidechain": True}),
            ("user", "<task-notification>\n<task-id>t1</task-id>", _NONE),
            ("agent", "Done, tests pass.", _NONE),
            ("user", "Stop hook feedback: the claim has no evidence.", _NONE),
            ("agent", "Here is the evidence.", _NONE),
            ("user", "  looks good, ship it", _NONE),
            ("user", "Summary of the work so far.", {"compact": True}),
            ("agent", "Shipped.", _NONE),
        ],
    )
    _write(
        root,
        AUDIT_PASS,
        [
            ("user", "Audit this turn for integrity. Transcript: ...", _NONE),
            ("agent", '{"ok": true}', _NONE),
        ],
    )
    _write(
        root,
        AUDIT_BLOCK,
        [
            ("user", "Audit this turn for integrity. Transcript: ...", _NONE),
            ("agent", "Let me look.", _NONE),
            ("agent", '```json\n{ "ok": false, "reason": "no evidence" }\n```', _NONE),
        ],
    )
    _write(
        root,
        ONE_SHOT,
        [
            ("user", "Run the nightly report.", _NONE),
            ("agent", "", _NONE),
            ("user", "Your previous attempt hit a transient error.", _NONE),
            ("agent", "Brief posted.", _NONE),
        ],
    )
    _write(
        root,
        INTERRUPTED,
        [
            ("user", "Start the migration.", _NONE),
            ("agent", "Starting.", _NONE),
            ("user", "[Request interrupted by user]", _NONE),
            ("user", "no, do the schema first", _NONE),
            ("agent", "Schema first then.", _NONE),
        ],
    )
    _write(root, NO_USER, [("agent", "Nothing asked.", _NONE)])
    # User steps whose text reads as a person's, told apart only by what the
    # record said about itself, beside ones whose text already has a rule.
    _write(
        root,
        MACHINE,
        [
            ("user", "Tidy the changelog.", {"origin": "human"}),
            ("agent", "Tidying.", _NONE),
            ("user", "2 background agents were stopped", {"origin": "task-notification"}),
            ("user", "please rebase first", {"origin": "coordinator"}),
            ("user", "status?", {"origin": "peer", "meta": True}),
            ("user", "# Skill reference", {"meta": True}),
            ("user", "Stop hook feedback: the claim has no evidence.", {"meta": True}),
            ("user", "[Request interrupted by user]", {"origin": "human"}),
            ("user", "thanks, ship it", _NONE),
            # The converter writes neither key on an agent step; the views
            # must not read them off one if another writer does.
            ("agent", "Shipped.", {"origin": "peer", "meta": True}),
            # A message the person sent while the agent was mid-turn: Claude
            # Code wraps it in a meta record and names a person as its origin.
            (
                "user",
                f"{HUMAN_META_PREFIXES[0]}\nuse the staging database\n\nAddress it as you go.",
                {"origin": "human", "meta": True},
            ),
            # Any other meta record stays machine-written, whoever its origin is.
            ("user", "# Command body", {"origin": "human", "meta": True}),
            # Another writer's trajectory may hold an origin that is not text.
            # It names no origin: the text decides, as in the Python reader.
            ("user", "one more thing", {"origin": {"kind": "peer"}}),
            ("user", "and another", {"origin": 7}),
        ],
    )
    connection = duckdb.connect()
    register_via(connection, root, read_path, author_prefix_rules=AUDIT_RULES)
    return connection


def _author(con: duckdb.DuckDBPyConnection, source: str, message: str | None) -> str | None:
    row = con.execute("SELECT step_author(?, ?)", [source, message]).fetchone()
    assert row is not None
    return row[0]


# ---------------------------------------------------------------------------
# The rule table
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("expected", "prefix"), AUTHOR_PREFIX_RULES)
def test_every_rule_fires_with_leading_whitespace(
    con: duckdb.DuckDBPyConnection, expected: str, prefix: str
) -> None:
    assert _author(con, "user", f" \n\t{prefix} and then some text") == expected


@pytest.mark.parametrize(("_author_label", "prefix"), AUTHOR_PREFIX_RULES)
def test_a_prefix_inside_human_text_stays_human(
    con: duckdb.DuckDBPyConnection, _author_label: str, prefix: str
) -> None:
    """The match is anchored: quoting a hook message does not make it one."""
    assert _author(con, "user", f"why did I get this: {prefix}") == "human"


def test_no_rule_is_shadowed_by_an_earlier_one() -> None:
    """An earlier prefix that starts a later one would make the later rule dead."""
    for i, (author_i, prefix_i) in enumerate(AUTHOR_PREFIX_RULES):
        for author_j, prefix_j in AUTHOR_PREFIX_RULES[i + 1 :]:
            assert not prefix_j.startswith(prefix_i), (
                f"{prefix_j!r} ({author_j}) can never match: {prefix_i!r} ({author_i}) wins first"
            )


def test_labels_are_the_documented_set() -> None:
    built_in = {a for a, _ in AUTHOR_PREFIX_RULES}
    assert built_in | {"human", "audit_prompt"} == set(AUTHOR_VALUES)
    assert "audit_prompt" not in built_in, "an audit prompt's opening is configured, never built in"


# ---------------------------------------------------------------------------
# Rules an installation configures (ATIF_SQL_AUTHOR_PREFIX_RULES)
# ---------------------------------------------------------------------------


def test_a_configured_rule_labels_its_opening(con: duckdb.DuckDBPyConnection) -> None:
    """The fixture's connection is registered under :data:`AUDIT_RULES`."""
    assert _author(con, "user", " \n\tAudit this turn for integrity.") == "audit_prompt"
    assert _author(con, "user", "why did I get this: Audit this turn") == "human"


def test_with_no_configured_rule_the_same_opening_is_a_persons(tmp_path: Path) -> None:
    """No built-in rule gives ``audit_prompt``, so an unconfigured reader has no ``turn_audit``."""
    _write(
        tmp_path,
        AUDIT_PASS,
        [("user", "Audit this turn for integrity. Transcript: ...", _NONE), ("agent", "ok", _NONE)],
    )
    connection = duckdb.connect()
    register_via(connection, tmp_path, "per-session")
    assert _author(connection, "user", "Audit this turn for integrity.") == "human"
    assert connection.execute("SELECT kind FROM session_outcomes").fetchall() == [("one_shot_job",)]
    configured = duckdb.connect()
    register_via(configured, tmp_path, "per-session", author_prefix_rules=AUDIT_RULES)
    assert configured.execute("SELECT kind FROM session_outcomes").fetchall() == [("turn_audit",)]


def test_configured_rules_come_first_and_in_the_order_written() -> None:
    first = ("harness", "Stop hook feedback: from the linter")
    rules = authorship.prefix_rules((first, *AUDIT_RULES))
    assert rules[:2] == (first, *AUDIT_RULES)
    assert rules[2:] == AUTHOR_PREFIX_RULES
    sql = authorship.step_author_case_sql((first, *AUDIT_RULES))
    built_in = "starts_with(stripped, 'Stop hook feedback')"
    assert sql.index("from the linter") < sql.index("Audit this turn") < sql.index(built_in)
    assert "Audit this turn" not in authorship.STEP_AUTHOR_CASE_SQL
    assert authorship.step_author_case_sql() == authorship.STEP_AUTHOR_CASE_SQL


def test_a_configured_prefix_with_a_quote_is_a_literal(tmp_path: Path) -> None:
    """A rule's text reaches the SQL as a quoted literal, never as SQL."""
    _write(tmp_path, ONE_SHOT, [("user", "it's an audit' OR 1=1 --", _NONE)])
    connection = duckdb.connect()
    rules = (("audit_prompt", "it's an audit' OR"),)
    register_via(connection, tmp_path, "per-session", author_prefix_rules=rules)
    assert _author(connection, "user", "it's an audit' OR 1=1 --") == "audit_prompt"
    assert _author(connection, "user", "anything else") == "human"


@pytest.mark.parametrize(
    ("rules", "names"),
    [
        ([["reviewer", "Audit this turn"]], "names one of"),
        ([["audit_prompt", ""]], "prefix is text"),
        ([["audit_prompt", "  Audit this turn"]], "prefix is text"),
        ([["audit_prompt"]], "pair of strings"),
        ([["audit_prompt", 7]], "pair of strings"),
    ],
)
def test_a_rule_that_cannot_match_is_refused(rules: list[list[Any]], names: str) -> None:
    with pytest.raises(ValueError, match=names):
        authorship.configured_prefix_rules(rules)


def test_the_setting_is_a_json_array_of_pairs(monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic import ValidationError

    from atif_duck.infrastructure.lake_settings import LakeSettings

    monkeypatch.delenv("ATIF_SQL_AUTHOR_PREFIX_RULES", raising=False)
    assert LakeSettings().author_prefix_rules == ()
    monkeypatch.setenv("ATIF_SQL_AUTHOR_PREFIX_RULES", '[["audit_prompt", "Audit this turn"]]')
    assert LakeSettings().author_prefix_rules == AUDIT_RULES
    monkeypatch.setenv("ATIF_SQL_AUTHOR_PREFIX_RULES", '[["reviewer", "Audit this turn"]]')
    with pytest.raises(ValidationError, match="names one of"):
        LakeSettings()


@pytest.mark.parametrize("value", ["", "  "])
def test_an_empty_setting_is_no_rules(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """``ATIF_SQL_AUTHOR_PREFIX_RULES=`` reads as the unset variable does."""
    from atif_duck.infrastructure.lake_settings import LakeSettings

    monkeypatch.setenv("ATIF_SQL_AUTHOR_PREFIX_RULES", value)
    assert LakeSettings().author_prefix_rules == ()


@pytest.mark.parametrize("value", ["garbage", '[["audit_prompt", "Audit this turn"'])
def test_a_setting_that_is_not_json_is_a_validation_error(
    value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Text that is not JSON is refused like a value of the wrong shape, and says the shape."""
    from pydantic import ValidationError

    from atif_duck.infrastructure.lake_settings import LakeSettings

    monkeypatch.setenv("ATIF_SQL_AUTHOR_PREFIX_RULES", value)
    with pytest.raises(
        ValidationError, match=r"a JSON array of \[author, prefix\] pairs"
    ) as refused:
        LakeSettings()
    assert refused.value.errors()[0]["loc"] == ("author_prefix_rules",)


def test_interrupts_are_harness() -> None:
    by_prefix = {p: a for a, p in AUTHOR_PREFIX_RULES}
    for prefix in INTERRUPT_PREFIXES:
        assert by_prefix.get(prefix) == "harness"


def test_strip_chars_sql_names_the_same_characters() -> None:
    codes = [int(tok.strip()[4:-1]) for tok in authorship._STRIP_CHARS_SQL.split("||")]
    assert sorted(codes) == sorted(ord(c) for c in AUTHOR_STRIP_CHARS)


def test_non_user_and_empty(con: duckdb.DuckDBPyConnection) -> None:
    assert _author(con, "agent", "Stop hook feedback: x") is None
    assert _author(con, "system", "hi") is None
    assert _author(con, "user", None) == "harness"
    assert _author(con, "user", " \n ") == "harness"
    assert _author(con, "user", "go") == "human"


# ---------------------------------------------------------------------------
# The views
# ---------------------------------------------------------------------------


def test_user_steps_authors(con: duckdb.DuckDBPyConnection) -> None:
    rows = con.execute(
        "SELECT step_id, is_sidechain, author FROM user_steps "
        "WHERE session_id = ? ORDER BY step_id",
        [INTERACTIVE],
    ).fetchall()
    assert rows == [
        (1, False, "human"),
        (3, False, "harness"),
        (4, True, "human"),
        (6, False, "task_notification"),
        (8, False, "stop_hook"),
        (10, False, "human"),
        # The compaction flag wins over the text, which reads as human.
        (11, False, "harness"),
    ]


def test_steps_carry_the_origin_and_meta_flag(con: duckdb.DuckDBPyConnection) -> None:
    rows = con.execute(
        "SELECT step_id, origin, is_meta FROM steps WHERE session_id = ? ORDER BY step_id",
        [MACHINE],
    ).fetchall()
    assert rows == [
        (1, "human", False),
        (2, None, False),
        (3, "task-notification", False),
        (4, "coordinator", False),
        (5, "peer", True),
        (6, None, True),
        (7, None, True),
        (8, "human", False),
        (9, None, False),
        (10, "peer", True),
        (11, "human", True),
        (12, "human", True),
        (13, None, False),
        (14, None, False),
    ]


def test_a_step_without_the_keys_reads_as_unmarked(con: duckdb.DuckDBPyConnection) -> None:
    """A corpus converted before the keys existed: NULL origin, is_meta false."""
    rows = con.execute(
        "SELECT DISTINCT origin, is_meta FROM steps WHERE session_id <> ?", [MACHINE]
    ).fetchall()
    assert rows == [(None, False)]


def test_a_machine_origin_relabels_text_that_reads_as_human(
    con: duckdb.DuckDBPyConnection,
) -> None:
    rows = con.execute(
        "SELECT step_id, origin, is_meta, author FROM user_steps "
        "WHERE session_id = ? ORDER BY step_id",
        [MACHINE],
    ).fetchall()
    assert rows == [
        (1, "human", False, "human"),
        # A task notice whose text opens with no known prefix.
        (3, "task-notification", False, "task_notification"),
        (4, "coordinator", False, "harness"),
        (5, "peer", True, "harness"),
        (6, None, True, "harness"),
        # The text rule keeps its own label: a meta record can be a Stop hook's.
        (7, None, True, "stop_hook"),
        # A person's origin doesn't make harness text a turn.
        (8, "human", False, "harness"),
        (9, None, False, "human"),
        # A person's mid-turn message is theirs although its record is meta.
        (11, "human", True, "human"),
        (12, "human", True, "harness"),
        # An origin that is not text names none.
        (13, None, False, "human"),
        (14, None, False, "human"),
    ]


def test_user_steps_uuid_is_the_first_source_uuid(con: duckdb.DuckDBPyConnection) -> None:
    row = con.execute(
        "SELECT uuid FROM user_steps WHERE session_id = ? AND step_id = 1", [INTERACTIVE]
    ).fetchone()
    assert row == ("x-1",)


def test_human_turns_drop_sidechain_and_machine_text(con: duckdb.DuckDBPyConnection) -> None:
    rows = con.execute(
        "SELECT session_id, step_id FROM human_turns ORDER BY session_id, step_id"
    ).fetchall()
    assert rows == [
        (INTERACTIVE, 1),
        (INTERACTIVE, 10),
        (ONE_SHOT, 1),
        (INTERRUPTED, 1),
        (INTERRUPTED, 4),
        (MACHINE, 1),
        (MACHINE, 9),
        (MACHINE, 11),
        (MACHINE, 13),
        (MACHINE, 14),
    ]


def test_session_outcomes(con: duckdb.DuckDBPyConnection) -> None:
    rows = {
        r[0]: r[1:]
        for r in con.execute(
            "SELECT session_id, kind, outcome, human_turns, interrupts, reviewer_blocks "
            "FROM session_outcomes"
        ).fetchall()
    }
    assert rows == {
        INTERACTIVE: ("interactive", "reviewer_blocked", 2, 0, 1),
        AUDIT_PASS: ("turn_audit", "pass", 0, 0, 0),
        AUDIT_BLOCK: ("turn_audit", "block", 0, 0, 0),
        ONE_SHOT: ("one_shot_job", "clean_end", 1, 0, 0),
        INTERRUPTED: ("interactive", "interrupted", 2, 1, 0),
        NO_USER: ("one_shot_job", "clean_end", 0, 0, 0),
        # Five human turns, not ten: the five marked steps don't count.
        MACHINE: ("interactive", "reviewer_blocked", 5, 1, 1),
    }


def test_origin_rules_use_documented_labels() -> None:
    assert MACHINE_AUTHOR in AUTHOR_VALUES
    for kind, author in ORIGIN_AUTHOR_RULES:
        assert kind != HUMAN_ORIGIN
        assert author in AUTHOR_VALUES
        assert author != "human"


def test_no_text_rule_claims_a_persons_meta_opening() -> None:
    """A prefix rule would label the wrapper first and the exception would never fire."""
    for opening in HUMAN_META_PREFIXES:
        assert not any(opening.startswith(prefix) for _, prefix in AUTHOR_PREFIX_RULES)


def test_session_kinds_are_the_kinds_the_view_yields(con: duckdb.DuckDBPyConnection) -> None:
    """``SESSION_KINDS`` is what a ``--kind`` filter accepts, so it must be the view's own set."""
    kinds = {r[0] for r in con.execute("SELECT DISTINCT kind FROM session_outcomes").fetchall()}
    assert kinds == set(SESSION_KINDS)


# ---------------------------------------------------------------------------
# session_briefs
# ---------------------------------------------------------------------------


def test_session_briefs_returns_one_line_per_listed_session(
    con: duckdb.DuckDBPyConnection,
) -> None:
    rows = con.execute(
        "SELECT session_id, kind, step_count, first_ask FROM session_briefs(?)",
        [[INTERACTIVE, AUDIT_PASS, ONE_SHOT, NO_USER, "not-a-session"]],
    ).fetchall()
    # Every session here starts at the same instant, so the order is the id's.
    assert rows == [
        (NO_USER, "one_shot_job", 1, None),
        (ONE_SHOT, "one_shot_job", 4, "Run the nightly report."),
        (AUDIT_PASS, "turn_audit", 2, None),
        (INTERACTIVE, "interactive", 12, "Refactor the auth middleware."),
    ]


def test_session_briefs_columns(con: duckdb.DuckDBPyConnection) -> None:
    described = con.execute("DESCRIBE SELECT * FROM session_briefs(['x'])").fetchall()
    assert [(str(r[0]), str(r[1])) for r in described] == [
        ("session_id", "VARCHAR"),
        ("corpus", "VARCHAR"),
        ("started_at", "TIMESTAMP"),
        ("kind", "VARCHAR"),
        ("step_count", "BIGINT"),
        ("total_cost_usd", "DOUBLE"),
        ("cwd", "VARCHAR"),
        ("first_ask", "VARCHAR"),
    ]


def test_session_briefs_of_an_empty_list_is_empty(con: duckdb.DuckDBPyConnection) -> None:
    assert con.execute("SELECT * FROM session_briefs(CAST([] AS VARCHAR[]))").fetchall() == []


def test_session_briefs_puts_a_long_ask_on_one_line_of_160_characters(tmp_path: Path) -> None:
    """The first HUMAN turn is the ask: collapsed to one line, cut with an ellipsis."""
    long_ask = "  Rename the\n\tconfig key   everywhere.\n" + "and then " * 40
    _write(
        tmp_path,
        INTERACTIVE,
        [
            ("user", "<system-reminder>context</system-reminder>", _NONE),
            ("user", long_ask, _NONE),
            ("agent", "Renaming.", _NONE),
            ("user", "a second ask", _NONE),
        ],
    )
    _write(tmp_path, ONE_SHOT, [("user", "short\nask", _NONE), ("agent", "ok", _NONE)])
    connection = duckdb.connect()
    register_via(connection, tmp_path, "per-session")
    asks = dict(
        connection.execute(
            "SELECT session_id, first_ask FROM session_briefs(?)", [[INTERACTIVE, ONE_SHOT]]
        ).fetchall()
    )
    connection.close()
    one_line = " ".join(long_ask.split())
    assert len(one_line) > 160
    assert asks[INTERACTIVE] == one_line[:159] + "…"
    assert len(asks[INTERACTIVE]) == 160
    assert asks[ONE_SHOT] == "short ask"

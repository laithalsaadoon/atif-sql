# SPDX-License-Identifier: Apache-2.0

"""``find_text``: keyword search over messages, tool arguments and tool results.

The corpus is built for the macro: an interactive session whose keywords are
spread over all three surfaces, an older one-shot job outside the usual
window, an audit session that quotes the first, and a session whose text
carries the characters that would matter if a term were SQL or a LIKE pattern.
Every test runs over the per-session artifacts, their compressed form, and a
lake loaded from them.
"""

from __future__ import annotations

import inspect
import json
from datetime import datetime
from pathlib import Path
from typing import Any

import duckdb
import pytest
from duck_fixtures import AUDIT_RULES, READ_PATHS, register_via

from atif_duck.domain.authorship import SESSION_KIND_CASE_SQL
from atif_duck.domain.catalog import DESCRIPTIONS
from atif_duck.domain.find_text import (
    AUDIT_KINDS,
    FIND_SURFACES,
    MATCH_END,
    MATCH_START,
    SESSION_KINDS,
    SNIPPET_CONTEXT_CHARS,
    SNIPPET_ELLIPSIS,
    SNIPPET_MATCH_CHARS,
)
from atif_duck.infrastructure import authorship as authorship_infra

WORK = "20000000-0000-0000-0000-000000000001"
OLD_JOB = "20000000-0000-0000-0000-000000000002"
AUDIT = "20000000-0000-0000-0000-000000000003"
HOSTILE = "20000000-0000-0000-0000-000000000004"

ALL_SURFACES = list(FIND_SURFACES)

#: 300 characters on each side of the one keyword the centering test looks for.
_FILLER = "lorem ipsum dolor sit amet " * 12
LONG_TEXT = f"{_FILLER}\nthe needle-in-haystack marker\n{_FILLER}"

#: A message that would end a string literal, start a comment, or act as a
#: LIKE wildcard if a term reached the statement as text.
HOSTILE_TEXT = "progress is 100% and it's \"quoted\"; a_b ' OR 1=1 -- DROP"


def _step(step_id: int, day: str, source: str, message: str, **members: Any) -> dict[str, Any]:
    step: dict[str, Any] = {
        "step_id": step_id,
        "timestamp": f"{day}T10:{step_id:02d}:00.000Z",
        "source": source,
        "message": message,
        "extra": {"is_sidechain": False, "source_uuids": [f"f-{step_id}"]},
        **members,
    }
    if source == "agent":
        step["model_name"] = "claude-opus-4-6"
    return step


def _call(call_id: str, name: str, arguments: dict[str, Any], result: str) -> dict[str, Any]:
    return {
        "tool_calls": [{"tool_call_id": call_id, "function_name": name, "arguments": arguments}],
        "observation": {"results": [{"source_call_id": call_id, "content": result}]},
    }


def _write(root: Path, session_id: str, steps: list[dict[str, Any]]) -> None:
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
            "uuid": step["extra"]["source_uuids"][0],
            "parent_uuid": None,
            "session_id": session_id,
            "ts": step["timestamp"],
            "type": "user" if step["source"] == "user" else "assistant",
            "is_sidechain": False,
            "is_compact_summary": False,
            "message_id": None,
            "tool_use_ids": [],
            "source_file": "transcript.jsonl",
        }
        for step in steps
    ]
    (sdir / "edges.jsonl").write_text("\n".join(json.dumps(edge) for edge in edges) + "\n")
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
                "materialized_at": "2026-10-02T00:00:00Z",
            }
        )
    )


def build_find_corpus(root: Path) -> Path:
    """Write the four-session search corpus under ``root``; return it."""
    day = "2026-10-01"
    _write(
        root,
        WORK,
        [
            _step(1, day, "user", "Please fix the Docker build timeout on the runner."),
            _step(
                2,
                day,
                "agent",
                "Looking at the build.",
                **_call(
                    "toolu_f1",
                    "Bash",
                    {
                        "command": 'grep -rn "connect timeout" ci/',
                        "description": "Search the CI config",
                    },
                    "ci/build.yml:12:  docker build --network host\n"
                    "ci/build.yml:40:  connect\n   timeout: 30",
                ),
            ),
            _step(3, day, "user", "also check the cache key"),
            _step(
                4,
                day,
                "agent",
                "The docker layer cache key was stale; the Timeout came from a cold pull.",
            ),
            _step(5, day, "agent", LONG_TEXT),
        ],
    )
    _write(
        root,
        OLD_JOB,
        [
            _step(1, "2026-08-01", "user", "Run the nightly docker prune."),
            _step(2, "2026-08-01", "agent", "Pruned."),
        ],
    )
    _write(
        root,
        AUDIT,
        [
            _step(
                1,
                day,
                "user",
                "Audit this turn for integrity. Transcript: "
                "fix the Docker build timeout on the runner.",
            ),
            _step(2, day, "agent", '{"ok": true}'),
        ],
    )
    _write(
        root,
        HOSTILE,
        [
            _step(1, day, "user", HOSTILE_TEXT),
            _step(
                2,
                day,
                "agent",
                "",
                **_call("toolu_f2", "Bash", {"command": 'echo "it\'s 100% ready"'}, "aXb and 1000"),
            ),
            _step(3, day, "user", "thanks"),
        ],
    )
    return root


@pytest.fixture(scope="module", params=READ_PATHS)
def con(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> duckdb.DuckDBPyConnection:
    root = build_find_corpus(tmp_path_factory.mktemp("find-text"))
    connection = duckdb.connect()
    register_via(connection, root, str(request.param), author_prefix_rules=AUDIT_RULES)
    return connection


def _find(
    con: duckdb.DuckDBPyConnection,
    terms: list[str],
    *,
    match_any: bool = False,
    as_regex: bool = False,
    surfaces: list[str] | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    session: str | None = None,
) -> list[dict[str, Any]]:
    """Every hit, as dicts, in a stable order. Every argument is a bound parameter."""
    cursor = con.execute(
        "SELECT * FROM find_text(?, ?, ?, ?, ?, ?, ?) ORDER BY session_id, step_id, matched_in",
        [
            terms,
            match_any,
            as_regex,
            ALL_SURFACES if surfaces is None else surfaces,
            since,
            until,
            session,
        ],
    )
    columns = [d[0] for d in cursor.description or ()]
    return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]


def _at(text: str) -> datetime:
    """A naive instant, the form ``steps.ts`` has (UTC, no offset)."""
    return datetime.fromisoformat(text)


def _where(hits: list[dict[str, Any]]) -> set[tuple[str, int, str]]:
    return {(hit["session_id"], hit["step_id"], hit["matched_in"]) for hit in hits}


# ---------------------------------------------------------------------------
# Shape
# ---------------------------------------------------------------------------


def test_columns(con: duckdb.DuckDBPyConnection) -> None:
    hits = _find(con, ["docker"])
    assert list(hits[0]) == [
        "session_id",
        "step_id",
        "ts",
        "source",
        "matched_in",
        "tool_name",
        "terms_matched",
        "snippet",
        "kind",
    ]


def test_a_hit_names_its_step_its_surface_and_its_tool(con: duckdb.DuckDBPyConnection) -> None:
    by_surface = {hit["matched_in"]: hit for hit in _find(con, ["connect timeout"], session=WORK)}
    assert set(by_surface) == {"arguments", "results"}
    arguments, results = by_surface["arguments"], by_surface["results"]
    assert (arguments["step_id"], arguments["source"], arguments["tool_name"]) == (
        2,
        "agent",
        "Bash",
    )
    assert (results["step_id"], results["source"], results["tool_name"]) == (2, "agent", None)
    assert arguments["ts"] == _at("2026-10-01 10:02")
    message = _find(con, ["cache key"], session=WORK, surfaces=["message"])
    assert [(hit["step_id"], hit["source"], hit["tool_name"]) for hit in message] == [
        (3, "user", None),
        (4, "agent", None),
    ]


# ---------------------------------------------------------------------------
# Terms: all, any, phrase, regex
# ---------------------------------------------------------------------------


def test_every_term_must_match_by_default(con: duckdb.DuckDBPyConnection) -> None:
    hits = _find(con, ["docker", "timeout"])
    assert _where(hits) == {
        (WORK, 1, "message"),
        (WORK, 2, "results"),
        (WORK, 4, "message"),
        (AUDIT, 1, "message"),
    }
    assert {hit["terms_matched"] for hit in hits} == {2}


def test_matching_ignores_case(con: duckdb.DuckDBPyConnection) -> None:
    assert _where(_find(con, ["DOCKER", "tImEoUt"])) == _where(_find(con, ["docker", "timeout"]))


def test_any_takes_a_text_holding_one_term_and_counts_how_many(
    con: duckdb.DuckDBPyConnection,
) -> None:
    hits = _find(con, ["docker", "timeout"], match_any=True)
    counted = {(h["session_id"], h["step_id"], h["matched_in"]): h["terms_matched"] for h in hits}
    assert counted == {
        (WORK, 1, "message"): 2,
        (WORK, 2, "arguments"): 1,
        (WORK, 2, "results"): 2,
        (WORK, 4, "message"): 2,
        (OLD_JOB, 1, "message"): 1,
        (AUDIT, 1, "message"): 2,
    }


def test_a_repeated_term_counts_once(con: duckdb.DuckDBPyConnection) -> None:
    hits = _find(con, ["docker", "Docker", " docker "], session=OLD_JOB)
    assert [hit["terms_matched"] for hit in hits] == [1]


def test_a_phrase_matches_its_words_in_order_across_any_whitespace(
    con: duckdb.DuckDBPyConnection,
) -> None:
    # "build timeout" (step 1) and "Timeout came" (step 4) hold both words but
    # not the phrase; the tool result holds it across a line break.
    assert _where(_find(con, ["connect timeout"])) == {
        (WORK, 2, "arguments"),
        (WORK, 2, "results"),
    }


def test_a_regular_expression(con: duckdb.DuckDBPyConnection) -> None:
    hits = _find(con, [r"dock\w+ (build|prune)"], as_regex=True)
    assert _where(hits) == {
        (WORK, 1, "message"),
        (WORK, 2, "results"),
        (OLD_JOB, 1, "message"),
        (AUDIT, 1, "message"),
    }
    assert f"{MATCH_START}docker prune{MATCH_END}" in next(
        hit["snippet"] for hit in hits if hit["session_id"] == OLD_JOB
    )


def test_regular_expressions_combine_like_terms(con: duckdb.DuckDBPyConnection) -> None:
    patterns = [r"night\w+", r"cache\s+key"]
    assert _where(_find(con, patterns, as_regex=True)) == set()
    assert _where(_find(con, patterns, as_regex=True, match_any=True)) == {
        (WORK, 3, "message"),
        (WORK, 4, "message"),
        (OLD_JOB, 1, "message"),
    }


def test_a_term_is_text_and_not_a_pattern_unless_asked(con: duckdb.DuckDBPyConnection) -> None:
    # As a regular expression "ci.build" matches "ci/build"; as a term it does not.
    assert _find(con, ["ci.build"]) == []
    assert _where(_find(con, ["ci.build"], as_regex=True)) == {(WORK, 2, "results")}


def test_no_usable_term_finds_nothing(con: duckdb.DuckDBPyConnection) -> None:
    assert _find(con, []) == []
    assert _find(con, ["", "   "]) == []
    assert _find(con, [], match_any=True) == []


def test_a_pattern_that_matches_the_empty_string_finds_nothing(
    con: duckdb.DuckDBPyConnection,
) -> None:
    assert _find(con, ["z*"], as_regex=True) == []


# ---------------------------------------------------------------------------
# Surfaces
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("surface", FIND_SURFACES)
def test_each_surface_alone(con: duckdb.DuckDBPyConnection, surface: str) -> None:
    hits = _find(con, ["timeout"], surfaces=[surface], session=WORK)
    expected = {
        "message": {(WORK, 1, "message"), (WORK, 4, "message")},
        "arguments": {(WORK, 2, "arguments")},
        "results": {(WORK, 2, "results")},
    }
    assert _where(hits) == expected[surface]


def test_surfaces_combine(con: duckdb.DuckDBPyConnection) -> None:
    hits = _find(con, ["timeout"], surfaces=["arguments", "results"], session=WORK)
    assert _where(hits) == {(WORK, 2, "arguments"), (WORK, 2, "results")}
    assert _find(con, ["timeout"], surfaces=[]) == []


def test_arguments_are_searched_as_their_values_not_as_json(
    con: duckdb.DuckDBPyConnection,
) -> None:
    # The command holds a double quote, which its JSON form writes as \".
    hits = _find(con, ['echo "it'], surfaces=["arguments"])
    assert _where(hits) == {(HOSTILE, 2, "arguments")}
    assert f'{MATCH_START}echo "it{MATCH_END}' in hits[0]["snippet"]
    # A key of the arguments object is not text anyone wrote.
    assert _find(con, ["description"], surfaces=["arguments"]) == []


# ---------------------------------------------------------------------------
# Window and session
# ---------------------------------------------------------------------------


def test_the_window_is_half_open(con: duckdb.DuckDBPyConnection) -> None:
    october = _at("2026-10-01")
    recent = _find(con, ["docker"], since=october)
    assert OLD_JOB not in {hit["session_id"] for hit in recent}
    assert WORK in {hit["session_id"] for hit in recent}
    earlier = _find(con, ["docker"], until=october)
    assert {hit["session_id"] for hit in earlier} == {OLD_JOB}
    # A step stamped exactly at a bound is inside ``since`` and outside ``until``.
    first_step = _at("2026-10-01 10:01")
    assert (WORK, 1, "message") in _where(_find(con, ["docker"], since=first_step))
    assert (WORK, 1, "message") not in _where(_find(con, ["docker"], until=first_step))


def test_the_window_bounds_every_surface(con: duckdb.DuckDBPyConnection) -> None:
    after = _at("2026-10-01 10:03")
    assert _where(_find(con, ["timeout"], since=after, session=WORK)) == {(WORK, 4, "message")}


def test_one_session(con: duckdb.DuckDBPyConnection) -> None:
    hits = _find(con, ["docker"], session=AUDIT)
    assert {hit["session_id"] for hit in hits} == {AUDIT}
    assert _find(con, ["docker"], session="no-such-session") == []


# ---------------------------------------------------------------------------
# Session kind
# ---------------------------------------------------------------------------


def test_every_hit_carries_its_session_kind(con: duckdb.DuckDBPyConnection) -> None:
    kinds = {hit["session_id"]: hit["kind"] for hit in _find(con, ["docker"], match_any=True)}
    assert kinds == {WORK: "interactive", OLD_JOB: "one_shot_job", AUDIT: "turn_audit"}


def test_kind_is_the_session_outcomes_kind(con: duckdb.DuckDBPyConnection) -> None:
    rows = con.execute(
        """
        SELECT count(*), count(*) FILTER (WHERE f.kind IS NOT DISTINCT FROM o.kind)
          FROM find_text(['docker', 'thanks', 'cache'], true, false,
                         ['message', 'arguments', 'results'], NULL, NULL, NULL) f
          LEFT JOIN session_outcomes o USING (session_id)
        """
    ).fetchone()
    assert rows is not None
    assert rows[0] > 0
    assert rows[0] == rows[1]


def test_the_kinds_are_the_ones_session_outcomes_assigns() -> None:
    """The rule is stated once, in the domain, and the view reads that statement."""
    for kind in SESSION_KINDS:
        assert f"'{kind}'" in SESSION_KIND_CASE_SQL
        assert kind in DESCRIPTIONS["session_outcomes"]
    assert "{SESSION_KIND_CASE_SQL} AS kind" in inspect.getsource(authorship_infra)
    assert set(AUDIT_KINDS) < set(SESSION_KINDS)


# ---------------------------------------------------------------------------
# Snippet
# ---------------------------------------------------------------------------


def test_the_snippet_is_centered_on_the_match(con: duckdb.DuckDBPyConnection) -> None:
    (hit,) = _find(con, ["needle-in-haystack"])
    snippet = hit["snippet"]
    marked = f"{MATCH_START}needle-in-haystack{MATCH_END}"
    assert marked in snippet
    before, after = snippet.split(marked)
    assert before.startswith(SNIPPET_ELLIPSIS)
    assert after.endswith(SNIPPET_ELLIPSIS)
    context = SNIPPET_CONTEXT_CHARS + len(SNIPPET_ELLIPSIS)
    assert context - 2 <= len(before) <= context
    assert context - 2 <= len(after) <= context
    # One line: the line breaks around the keyword read as spaces.
    assert "\n" not in snippet
    assert f"the {marked} marker" in snippet


def test_a_snippet_marks_the_first_match_and_says_nothing_was_cut_when_nothing_was(
    con: duckdb.DuckDBPyConnection,
) -> None:
    (hit,) = _find(con, ["cache", "also"], match_any=True, session=WORK, surfaces=["message"])[:1]
    assert hit["snippet"] == f"{MATCH_START}also{MATCH_END} check the cache key"


def test_a_long_match_is_marked_up_to_a_bound(con: duckdb.DuckDBPyConnection) -> None:
    (hit,) = _find(con, [r"lorem[\s\S]+amet"], as_regex=True)
    marked = hit["snippet"].split(MATCH_START)[1].split(MATCH_END)[0]
    assert len(marked) <= SNIPPET_MATCH_CHARS
    assert len(hit["snippet"]) < 2 * SNIPPET_CONTEXT_CHARS + SNIPPET_MATCH_CHARS + 20


# ---------------------------------------------------------------------------
# A term is data
# ---------------------------------------------------------------------------


def test_quotes_and_percent_signs_are_matched_as_written(con: duckdb.DuckDBPyConnection) -> None:
    hits = _find(con, ["it's", "100%"])
    assert _where(hits) == {(HOSTILE, 1, "message"), (HOSTILE, 2, "arguments")}
    assert _where(_find(con, ['"quoted";'])) == {(HOSTILE, 1, "message")}
    assert _where(_find(con, ["' OR 1=1 --"])) == {(HOSTILE, 1, "message")}


def test_percent_and_underscore_are_not_wildcards(con: duckdb.DuckDBPyConnection) -> None:
    # As LIKE patterns these would match "1000" and "aXb" in the tool result.
    assert _where(_find(con, ["1%0"])) == set()
    assert _where(_find(con, ["a_b"])) == {(HOSTILE, 1, "message")}
    assert _where(_find(con, ["100%"], surfaces=["results"])) == set()


def test_a_term_spliced_as_a_literal_is_still_data(con: duckdb.DuckDBPyConnection) -> None:
    """The ``query`` path: a caller writes the list literal, quotes doubled."""
    rows = con.execute(
        """
        SELECT session_id, step_id FROM find_text(
            ['it''s', '100%'], false, false, ['message'], NULL, NULL, NULL)
        """
    ).fetchall()
    assert rows == [(HOSTILE, 1)]
    count = con.execute("SELECT count(*) FROM steps").fetchone()
    assert count is not None
    assert count[0] == 12

# SPDX-License-Identifier: Apache-2.0

"""``atif-sql find``: the flags, the defaults, the rank, the cap and the output.

The macro's matching is pinned in atif-duck's ``test_find_text.py``; this file
pins what the command adds. One synthetic corpus is built for the module and
searched twice by every command test: through a lake rebuilt over it, and
through the per-session artifacts (``--no-lake``). The clock is fixed at
2026-10-10, so the default 30-day window holds the October sessions and not
the August one.
"""

from __future__ import annotations

import contextlib
import inspect
import io
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from atif_cli import find as find_module
from atif_cli.app import app
from atif_cli.errors import EXIT_CODES
from atif_cli.find import (
    DEFAULT_SURFACES,
    HIT_COLUMNS,
    K_DEFAULT,
    K_MAX,
    build_request,
    find,
    parse_terms,
)
from atif_cli.lake import rebuild
from atif_cli.output import OutputFormat
from atif_cli.scope import ScopeError
from atif_duck.domain.catalog import DESCRIPTIONS
from atif_duck.domain.find_text import (
    AUDIT_KINDS,
    FIND_SURFACES,
    MATCH_END,
    MATCH_START,
    SESSION_KINDS,
    SNIPPET_CONTEXT_CHARS,
    SNIPPET_ELLIPSIS,
)

pytestmark = pytest.mark.integration

WORK = "30000000-0000-0000-0000-000000000001"
OLD_JOB = "30000000-0000-0000-0000-000000000002"
AUDIT = "30000000-0000-0000-0000-000000000003"
HOSTILE = "30000000-0000-0000-0000-000000000004"
RECENT_JOB = "30000000-0000-0000-0000-000000000005"

BATCH_ONE = "30000000-0000-0000-0000-000000000006"
BATCH_TWO = "30000000-0000-0000-0000-000000000007"

CORPUS_NAME = "find-corpus"
NOW = datetime(2026, 10, 10, tzinfo=UTC)

_FILLER = "lorem ipsum dolor sit amet " * 12
LONG_TEXT = f"{_FILLER}\nthe needle-in-haystack marker\n{_FILLER}"
HOSTILE_TEXT = "progress is 100% and it's \"quoted\"; a_b ' OR 1=1 -- DROP"


def _step(step_id: int, day: str, source: str, message: str, **members: Any) -> dict[str, Any]:
    step: dict[str, Any] = {
        "step_id": step_id,
        "timestamp": f"{day}T10:{step_id:02d}:00.000Z",
        "source": source,
        "message": message,
        "extra": {"is_sidechain": False, "source_uuids": [f"c-{step_id}"]},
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


#: Four tool calls one agent step makes together, each with a result, every
#: argument and every result holding the word ``quokka``. Session, step and
#: surface are the same for all four, so only the tool name and the snippet
#: tell the hits apart. Listed in the order ``find`` returns them: by tool
#: name, then by snippet.
BATCH_CALLS: tuple[tuple[str, str, str], ...] = (
    ("Bash", "ls habitat/quokka", "quokka: 3 files"),
    ("Bash", "wc -l habitat/quokka/notes.md", "quokka notes: 12 lines"),
    ("Grep", "quokka", "habitat/quokka/notes.md:1: about the quokka"),
    ("Read", "habitat/quokka/notes.md", "the quokka is a small wallaby"),
)

#: The order each batch session's step holds the calls in: neither is the
#: order above, and they differ from each other.
BATCH_ORDERS: dict[str, tuple[int, ...]] = {BATCH_ONE: (3, 1, 2, 0), BATCH_TWO: (2, 0, 3, 1)}


def _batch(order: tuple[int, ...]) -> dict[str, Any]:
    """The members of one step that makes :data:`BATCH_CALLS` in ``order``."""
    calls = [(f"toolu_b{index}", *BATCH_CALLS[index]) for index in order]
    return {
        "tool_calls": [
            {"tool_call_id": call_id, "function_name": name, "arguments": {"input": argument}}
            for call_id, name, argument, _ in calls
        ],
        "observation": {
            "results": [
                {"source_call_id": call_id, "content": result} for call_id, _, _, result in calls
            ]
        },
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
            "message_id": None,
            "type": "user" if step["source"] == "user" else "assistant",
            "ts": step["timestamp"],
            "is_sidechain": False,
            "is_compact_summary": False,
            "source_file": "transcript.jsonl",
            "tool_use_ids": [],
        }
        for step in steps
    ]
    (sdir / "edges.jsonl").write_text("\n".join(json.dumps(edge) for edge in edges) + "\n")
    loss = {
        "record_counts": {"user": 1},
        "records_total": 1,
        "records_converted": 1,
        "records_dropped": 0,
        "gaps_observed": [],
        "subagent_files_found": 0,
        "subagent_files_convertible": 0,
        "workflow_subagent_files_found": 0,
    }
    (sdir / "loss_report.json").write_text(json.dumps(loss, separators=(",", ":")))
    meta = {
        "session_id": session_id,
        "source_mtime_ns": 1,
        "source_files": ["transcript.jsonl"],
        "harbor_version": "0.22.0",
        "converter_version": "0.1.0",
        "materialized_at": "2026-10-06T00:00:00Z",
    }
    (sdir / "meta.json").write_text(json.dumps(meta, separators=(",", ":")))


def _build_corpus(root: Path) -> Path:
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
                    "toolu_c1",
                    "Bash",
                    {"command": 'grep -rn "connect timeout" ci/'},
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
                "You are auditing an agent turn for integrity. Transcript: "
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
                **_call("toolu_c2", "Bash", {"command": 'echo "it\'s 100% ready"'}, "aXb and 1000"),
            ),
            _step(3, day, "user", "thanks"),
        ],
    )
    _write(
        root,
        RECENT_JOB,
        [
            _step(1, "2026-10-05", "user", "Check the docker timeout settings again."),
            _step(2, "2026-10-05", "agent", "The docker daemon is fine."),
        ],
    )
    for session_id, order in BATCH_ORDERS.items():
        _write(
            root,
            session_id,
            [
                _step(1, "2026-10-03", "user", "Survey the habitat notes."),
                _step(2, "2026-10-03", "agent", "", **_batch(order)),
            ],
        )
    return root


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """``(corpus, lake)``: the search corpus and a lake rebuilt over it, once for the module."""
    base = tmp_path_factory.mktemp("find-cli")
    corpus = _build_corpus(base / CORPUS_NAME)
    lake_root = base / "lake"
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ATIF_SQL_LAKE_ROOT", str(lake_root))
        patch.setenv("ATIF_SQL_CORPUS_BASE", str(base / "corpus-base"))
        with contextlib.redirect_stdout(io.StringIO()):
            rebuild(corpus_root=[corpus], fmt="json")  # type: ignore[arg-type]
    return corpus, lake_root


class Searcher:
    """Runs ``find`` over the module's corpus on one read path and parses what it prints."""

    def __init__(self, corpus: Path, *, lake: bool, capsys: pytest.CaptureFixture[str]) -> None:
        self.corpus = corpus
        self.lake = lake
        self.capsys = capsys

    def run(self, terms: str, **flags: Any) -> dict[str, Any]:
        find(terms, corpus_root=self.corpus, lake=self.lake, fmt=OutputFormat.JSON, **flags)
        payload = json.loads(self.capsys.readouterr().out)
        assert isinstance(payload, dict)
        return payload

    def where(self, terms: str, **flags: Any) -> list[tuple[str, int, str]]:
        """Each hit's session, step and surface, in the order ``find`` ranked them."""
        return [
            (hit["session_id"], hit["step_id"], hit["matched_in"])
            for hit in self.run(terms, **flags)["hits"]
        ]

    def refused(self, terms: str, **flags: Any) -> dict[str, Any]:
        """The error envelope of a search that must exit 64."""
        with pytest.raises(SystemExit) as excinfo:
            find(terms, corpus_root=self.corpus, lake=self.lake, fmt=OutputFormat.JSON, **flags)
        assert excinfo.value.code == EXIT_CODES["invalid_input"]
        captured = self.capsys.readouterr()
        assert captured.out == ""
        error = json.loads(captured.err)["error"]
        assert error["kind"] == "invalid_input"
        return error


@pytest.fixture(params=["lake", "per-session"])
def search(
    request: pytest.FixtureRequest,
    built: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Searcher:
    corpus, lake_root = built
    for var in ("ATIF_SQL_CORPUS_ROOT", "ATIF_SQL_AGENT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ATIF_SQL_LAKE_ROOT", str(lake_root))
    monkeypatch.setattr(find_module, "_utc_now", lambda: NOW)
    return Searcher(corpus, lake=request.param == "lake", capsys=capsys)


# ---------------------------------------------------------------------------
# Reading the flags (no corpus)
# ---------------------------------------------------------------------------


class TestParseTerms:
    def test_whitespace_separates_terms(self) -> None:
        assert parse_terms("docker  timeout\tbuild") == ("docker", "timeout", "build")

    def test_double_quotes_make_a_phrase(self) -> None:
        assert parse_terms('docker "connect timeout" build') == (
            "docker",
            "connect timeout",
            "build",
        )

    def test_a_quote_without_a_partner_runs_to_the_end(self) -> None:
        assert parse_terms('docker "connect timeout') == ("docker", "connect timeout")

    def test_an_escaped_quote_is_a_literal_quote(self) -> None:
        assert parse_terms(r"echo \"hi\"") == ("echo", '"hi"')

    def test_single_quotes_and_percent_signs_are_ordinary_characters(self) -> None:
        assert parse_terms("it's 100%") == ("it's", "100%")

    def test_nothing_but_whitespace_and_quotes_is_no_terms(self) -> None:
        assert parse_terms('  ""  " " ') == ()


def _request(terms: str = "docker", **flags: Any) -> Any:
    defaults: dict[str, Any] = {
        "any_term": False,
        "regex": False,
        "k": K_DEFAULT,
        "since": None,
        "until": None,
        "session": None,
        "source": None,
        "surfaces": DEFAULT_SURFACES,
        "kind": None,
        "now": NOW,
    }
    return build_request(terms, **{**defaults, **flags})


class TestBuildRequest:
    def test_the_defaults(self) -> None:
        request = _request('docker "connect timeout"')
        assert request.terms == ("docker", "connect timeout")
        assert (request.match_any, request.as_regex) == (False, False)
        assert request.surfaces == FIND_SURFACES
        assert request.since == datetime.fromisoformat("2026-09-10T00:00:00")
        assert request.until is None
        assert request.only_kinds is None
        assert request.excluded_kinds == AUDIT_KINDS
        assert request.k == K_DEFAULT == 20

    def test_the_default_surfaces_are_every_surface(self) -> None:
        assert tuple(DEFAULT_SURFACES.split(",")) == FIND_SURFACES

    def test_one_session_is_searched_whole_unless_a_window_is_given(self) -> None:
        assert _request(session=WORK).since is None
        assert _request(session=WORK, since="7d").since == datetime.fromisoformat("2026-10-03")

    def test_one_session_is_searched_whatever_its_kind_unless_kinds_are_given(self) -> None:
        named = _request(session=AUDIT)
        assert (named.only_kinds, named.excluded_kinds) == (None, ())
        narrowed = _request(session=AUDIT, kind="interactive")
        assert (narrowed.only_kinds, narrowed.excluded_kinds) == (("interactive",), ())

    def test_since_all_lifts_the_window(self) -> None:
        assert _request(since="all").since is None

    def test_a_regular_expression_is_one_term_as_written(self) -> None:
        request = _request('dock\\w+ "x y"', regex=True)
        assert request.terms == ('dock\\w+ "x y"',)
        assert request.as_regex

    def test_k_is_capped(self) -> None:
        assert _request(k=K_MAX + 400).k == K_MAX == 100
        assert _request(k=7).k == 7

    def test_kind_all_lifts_the_audit_rule_and_a_list_replaces_it(self) -> None:
        lifted = _request(kind="all")
        assert (lifted.only_kinds, lifted.excluded_kinds) == (None, ())
        chosen = _request(kind="turn_audit, interactive")
        assert chosen.only_kinds == ("interactive", "turn_audit")
        assert chosen.excluded_kinds == ()

    def test_a_user_search_reads_messages_only(self) -> None:
        assert _request(source="user").surfaces == ("message",)
        assert _request(source="user", surfaces="results,message").surfaces == ("message",)
        assert _request(source="agent").surfaces == FIND_SURFACES

    def test_surfaces_come_back_in_catalog_order(self) -> None:
        assert _request(surfaces="results, message").surfaces == ("message", "results")

    @pytest.mark.parametrize(
        ("flags", "message"),
        [
            ({"terms": "   "}, "no search terms"),
            ({"terms": '""'}, "no search terms"),
            ({"terms": " ", "regex": True}, "no search terms"),
            ({"k": 0}, "-k must be at least 1"),
            ({"surfaces": "message,stdout"}, "--in takes one or more of message, arguments"),
            ({"surfaces": ""}, "--in takes"),
            ({"kind": "audit"}, "--kind takes one or more of interactive, one_shot_job"),
            ({"kind": "all,interactive"}, "--kind takes one or more of"),
            ({"source": "system"}, "--source takes user or agent"),
            (
                {"source": "user", "surfaces": "arguments,results"},
                "--source user with --in arguments,results leaves nothing to search",
            ),
            ({"since": "999999999d"}, "--since names an instant outside the years 1 to 9999"),
            ({"since": "last week"}, "--since takes a span back from now"),
            ({"until": "soon"}, "--until takes a span back from now"),
            ({"since": "2026-10-05", "until": "2026-10-01"}, "is not after --since"),
        ],
    )
    def test_a_value_it_cant_use_is_refused_by_name(
        self, flags: dict[str, Any], message: str
    ) -> None:
        with pytest.raises(ScopeError, match=message):
            _request(**flags)


def test_the_help_text_names_the_markers_the_bounds_and_the_kinds() -> None:
    doc = find.__doc__
    assert doc is not None
    for needle in (
        MATCH_START,
        MATCH_END,
        f"about {SNIPPET_CONTEXT_CHARS} characters",
        f"at most {K_MAX}",
        *FIND_SURFACES,
        *SESSION_KINDS,
        "atif://<corpus>/<session>#<step>-<step>",
        "Ranked by how many distinct terms a hit holds, then newest first",
    ):
        assert needle in doc, needle
    # The default number of hits is not in the prose: the flag's row prints it from the signature.
    assert inspect.signature(find).parameters["k"].default == K_DEFAULT
    description = DESCRIPTIONS["find_text"]
    assert MATCH_START in description
    assert MATCH_END in description
    assert f"about {SNIPPET_CONTEXT_CHARS} characters" in description


# ---------------------------------------------------------------------------
# Terms
# ---------------------------------------------------------------------------


def test_a_hit_holds_every_term(search: Searcher) -> None:
    payload = search.run("docker timeout")
    assert [(h["session_id"], h["step_id"], h["matched_in"]) for h in payload["hits"]] == [
        (RECENT_JOB, 1, "message"),
        (WORK, 4, "message"),
        (WORK, 2, "results"),
        (WORK, 1, "message"),
    ]
    assert payload["more"] is False
    assert payload["query"] == {
        "terms": ["docker", "timeout"],
        "match": "all",
        "in": ["message", "arguments", "results"],
        "since": "2026-09-10T00:00:00Z",
        "until": None,
        "session": None,
        "source": None,
        "kinds": None,
        "excluded_kinds": ["turn_audit"],
        "k": 20,
    }
    assert payload["ranking"] == "terms_matched descending, then newest first"


def test_a_hit_carries_its_step_its_surface_its_kind_and_a_reference(search: Searcher) -> None:
    (hit,) = search.run('"connect timeout"', surfaces="arguments")["hits"]
    assert list(hit) == [*HIT_COLUMNS, "ref"]
    assert hit == {
        "session_id": WORK,
        "step_id": 2,
        "ts": "2026-10-01T10:02:00.000Z",
        "source": "agent",
        "matched_in": "arguments",
        "tool_name": "Bash",
        "terms_matched": 1,
        "kind": "interactive",
        "snippet": f'grep -rn "{MATCH_START}connect timeout{MATCH_END}" ci/',
        "ref": f"atif://{CORPUS_NAME}/{WORK}#2-2",
    }


def test_a_phrase_is_found_across_a_line_break_and_not_as_loose_words(search: Searcher) -> None:
    assert search.where('"connect timeout"') == [(WORK, 2, "arguments"), (WORK, 2, "results")]
    assert (WORK, 1, "message") in search.where("connect timeout", any_term=True)


def test_any_ranks_by_terms_held_then_by_recency(search: Searcher) -> None:
    payload = search.run("docker timeout", any_term=True)
    ranked = [
        (h["terms_matched"], h["session_id"], h["step_id"], h["matched_in"])
        for h in payload["hits"]
    ]
    assert ranked == [
        (2, RECENT_JOB, 1, "message"),
        (2, WORK, 4, "message"),
        (2, WORK, 2, "results"),
        (2, WORK, 1, "message"),
        (1, RECENT_JOB, 2, "message"),
        (1, WORK, 2, "arguments"),
    ]
    assert payload["query"]["match"] == "any"


def test_hits_of_one_step_and_surface_come_in_tool_name_then_snippet_order(
    search: Searcher,
) -> None:
    """Terms, time, session, step and surface all tie; the calls sit in two other orders."""
    payload = search.run("quokka")
    hits = payload["hits"]
    assert len(hits) == 2 * 2 * len(BATCH_CALLS)
    assert {(h["terms_matched"], h["ts"], h["step_id"]) for h in hits} == {
        (1, "2026-10-03T10:02:00.000Z", 2)
    }
    for position, session_id in enumerate((BATCH_ONE, BATCH_TWO)):
        of_session = hits[position * 8 : position * 8 + 8]
        assert {h["session_id"] for h in of_session} == {session_id}
        arguments, results = of_session[:4], of_session[4:]
        assert [h["matched_in"] for h in of_session] == ["arguments"] * 4 + ["results"] * 4
        assert [h["tool_name"] for h in arguments] == [name for name, _, _ in BATCH_CALLS]
        assert [h["snippet"] for h in arguments] == [
            argument.replace("quokka", f"{MATCH_START}quokka{MATCH_END}", 1)
            for _, argument, _ in BATCH_CALLS
        ]
        assert [h["snippet"] for h in results] == sorted(
            result.replace("quokka", f"{MATCH_START}quokka{MATCH_END}", 1)
            for _, _, result in BATCH_CALLS
        )
    for _ in range(3):
        assert search.run("quokka") == payload
    # The cap cuts at the same hits whatever it is set to.
    for k in range(1, len(hits)):
        assert search.run("quokka", k=k)["hits"] == hits[:k]


def test_a_regular_expression(search: Searcher) -> None:
    payload = search.run(r"dock\w+ (build|daemon)", regex=True)
    assert [(h["session_id"], h["step_id"], h["matched_in"]) for h in payload["hits"]] == [
        (RECENT_JOB, 2, "message"),
        (WORK, 2, "results"),
        (WORK, 1, "message"),
    ]
    assert payload["query"]["match"] == "regex"
    assert payload["query"]["terms"] == [r"dock\w+ (build|daemon)"]
    assert f"{MATCH_START}docker daemon{MATCH_END}" in payload["hits"][0]["snippet"]


def test_a_regular_expression_it_cant_compile_is_refused(search: Searcher) -> None:
    error = search.refused("docker(", regex=True)
    assert error["message"].startswith("--regex: ")


def test_a_regular_expression_that_matches_nothing_at_all_is_refused(search: Searcher) -> None:
    error = search.refused("z*", regex=True)
    assert "matches the empty string" in error["message"]


def test_no_terms_is_refused(search: Searcher) -> None:
    assert search.refused("   ")["message"] == "no search terms"


# ---------------------------------------------------------------------------
# A term is data
# ---------------------------------------------------------------------------


def test_quotes_and_percent_signs_in_a_term_are_searched_for(search: Searcher) -> None:
    assert search.where("it's 100%") == [(HOSTILE, 2, "arguments"), (HOSTILE, 1, "message")]
    assert search.where("' OR 1=1 --") == [(HOSTILE, 1, "message")]
    assert search.where(r"\"quoted\";") == [(HOSTILE, 1, "message")]


def test_percent_and_underscore_are_not_wildcards(search: Searcher) -> None:
    assert search.where("1%0") == []
    assert search.where("a_b") == [(HOSTILE, 1, "message")]
    assert search.where("100%", surfaces="results") == []


def test_statement_text_in_a_term_changes_nothing(search: Searcher) -> None:
    hostile = "'); DROP VIEW steps; SELECT ('"
    assert search.where(hostile) == []
    # As a regular expression it has an unmatched parenthesis, and is refused as one.
    assert search.refused(hostile, regex=True)["message"].startswith("--regex: ")
    assert len(search.where("docker timeout")) == 4


# ---------------------------------------------------------------------------
# Scope
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("surfaces", "expected"),
    [
        ("message", [(WORK, 4, "message"), (WORK, 1, "message")]),
        ("arguments", [(WORK, 2, "arguments")]),
        ("results", [(WORK, 2, "results")]),
        ("arguments,results", [(WORK, 2, "arguments"), (WORK, 2, "results")]),
    ],
)
def test_in_picks_the_surfaces(
    search: Searcher, surfaces: str, expected: list[tuple[str, int, str]]
) -> None:
    payload = search.run("timeout", surfaces=surfaces, session=WORK)
    assert [(h["session_id"], h["step_id"], h["matched_in"]) for h in payload["hits"]] == expected
    assert payload["query"]["in"] == surfaces.split(",")


def test_the_default_window_is_thirty_days(search: Searcher) -> None:
    sessions = {session for session, _, _ in search.where("docker", any_term=True)}
    assert sessions == {WORK, RECENT_JOB}


def test_since_and_until_move_the_window(search: Searcher) -> None:
    everything = search.run("docker", since="all", kind="all")
    assert {hit["session_id"] for hit in everything["hits"]} == {WORK, OLD_JOB, AUDIT, RECENT_JOB}
    assert everything["query"]["since"] is None
    old = search.run("docker", since="all", until="2026-10-01")
    assert {hit["session_id"] for hit in old["hits"]} == {OLD_JOB}
    assert old["query"]["until"] == "2026-10-01T00:00:00Z"
    assert search.where("docker", since="2026-10-01T10:04:00Z", until="2026-10-05") == [
        (WORK, 4, "message")
    ]
    assert search.where("docker", since="6d") == [
        (RECENT_JOB, 2, "message"),
        (RECENT_JOB, 1, "message"),
    ]


def test_session_takes_one_session_and_its_whole_history(search: Searcher) -> None:
    payload = search.run("docker", session=OLD_JOB)
    assert [hit["session_id"] for hit in payload["hits"]] == [OLD_JOB]
    assert payload["query"]["since"] is None
    assert payload["query"]["session"] == OLD_JOB
    assert search.where("docker", session=OLD_JOB, since="30d") == []


def test_a_named_session_is_searched_whatever_its_kind(search: Searcher) -> None:
    """A reference from ``search`` or ``sessions --kind turn_audit`` leads here."""
    payload = search.run("docker", session=AUDIT)
    assert [(hit["session_id"], hit["step_id"], hit["kind"]) for hit in payload["hits"]] == [
        (AUDIT, 1, "turn_audit")
    ]
    assert payload["query"]["kinds"] == "all"
    assert payload["query"]["excluded_kinds"] == []
    # --kind still narrows a named session.
    assert search.where("docker", session=AUDIT, kind="interactive") == []


def test_a_user_search_of_tool_surfaces_is_refused(search: Searcher) -> None:
    error = search.refused("docker", source="user", surfaces="arguments")
    assert "--source user with --in arguments leaves nothing to search" in error["message"]
    assert "agent steps" in error["message"]


def test_source_takes_one_side_of_the_conversation(search: Searcher) -> None:
    assert search.where("timeout", source="user") == [
        (RECENT_JOB, 1, "message"),
        (WORK, 1, "message"),
    ]
    assert search.where("timeout", source="agent") == [
        (WORK, 4, "message"),
        (WORK, 2, "arguments"),
        (WORK, 2, "results"),
    ]


# ---------------------------------------------------------------------------
# Session kind
# ---------------------------------------------------------------------------


def test_audit_sessions_are_left_out_unless_asked_for(search: Searcher) -> None:
    default = search.run("docker build timeout")
    assert {hit["session_id"] for hit in default["hits"]} == {WORK}
    assert {hit["kind"] for hit in default["hits"]} == {"interactive"}

    lifted = search.run("docker build timeout", kind="all")
    assert {hit["session_id"] for hit in lifted["hits"]} == {WORK, AUDIT}
    assert lifted["query"]["kinds"] == "all"
    assert lifted["query"]["excluded_kinds"] == []

    audits = search.run("docker build timeout", kind="turn_audit")
    assert {(hit["session_id"], hit["kind"]) for hit in audits["hits"]} == {(AUDIT, "turn_audit")}
    assert audits["query"]["kinds"] == ["turn_audit"]


def test_kind_takes_a_list(search: Searcher) -> None:
    payload = search.run("docker", kind="one_shot_job,turn_audit", since="all")
    assert {hit["kind"] for hit in payload["hits"]} == {"one_shot_job", "turn_audit"}
    assert {hit["session_id"] for hit in payload["hits"]} == {OLD_JOB, AUDIT, RECENT_JOB}


# ---------------------------------------------------------------------------
# Snippet, cap, formats
# ---------------------------------------------------------------------------


def test_the_snippet_is_centered_on_the_match_and_marked(search: Searcher) -> None:
    (hit,) = search.run("needle-in-haystack")["hits"]
    marked = f"{MATCH_START}needle-in-haystack{MATCH_END}"
    before, after = hit["snippet"].split(marked)
    assert before.startswith(SNIPPET_ELLIPSIS)
    assert after.endswith(SNIPPET_ELLIPSIS)
    context = SNIPPET_CONTEXT_CHARS + len(SNIPPET_ELLIPSIS)
    assert context - 2 <= len(before) <= context
    assert context - 2 <= len(after) <= context
    assert 190 <= len(hit["snippet"]) <= 215
    assert "\n" not in hit["snippet"]


def test_the_cap_cuts_and_says_so(search: Searcher) -> None:
    capped = search.run("docker timeout", any_term=True, k=2)
    assert [(h["session_id"], h["step_id"]) for h in capped["hits"]] == [
        (RECENT_JOB, 1),
        (WORK, 4),
    ]
    assert capped["more"] is True
    assert capped["query"]["k"] == 2

    exact = search.run("docker timeout", any_term=True, k=6)
    assert len(exact["hits"]) == 6
    assert exact["more"] is False

    huge = search.run("docker timeout", any_term=True, k=5000)
    assert huge["query"]["k"] == K_MAX
    assert huge["more"] is False


def test_no_hits_is_an_empty_list_and_exit_zero(search: Searcher) -> None:
    payload = search.run("no-such-word-anywhere")
    assert payload["hits"] == []
    assert payload["more"] is False


def test_the_table_layout_is_two_lines_a_hit(search: Searcher) -> None:
    find(
        "docker timeout",
        any_term=True,
        k=2,
        corpus_root=search.corpus,
        lake=search.lake,
        fmt=OutputFormat.TABLE,
    )
    lines = search.capsys.readouterr().out.splitlines()
    assert lines[0] == (
        f"2026-10-05T10:01:00.000Z  message  user  one_shot_job  terms 2  "
        f"atif://{CORPUS_NAME}/{RECENT_JOB}#1-1"
    )
    assert lines[1] == (f"    Check the {MATCH_START}docker{MATCH_END} timeout settings again.")
    assert lines[2].startswith("2026-10-01T10:04:00.000Z  message  agent  interactive  terms 2  ")
    assert lines[-1].startswith(
        "(2 hits; more matched: raise -k (the most is 100, this run used 2)"
    )
    assert lines[-1].endswith("; turn_audit sessions left out: --kind all searches them too)")
    assert len(lines) == 5


@pytest.mark.parametrize(
    ("flags", "footer"),
    [
        ({}, "(0 hits; turn_audit sessions left out: --kind all searches them too)"),
        ({"kind": "all"}, "(0 hits)"),
        ({"kind": "interactive"}, "(0 hits)"),
        ({"session": WORK}, "(0 hits)"),
    ],
)
def test_the_table_footer_names_the_kinds_left_out(
    search: Searcher, flags: dict[str, Any], footer: str
) -> None:
    find(
        "no-such-word-anywhere",
        corpus_root=search.corpus,
        lake=search.lake,
        fmt=OutputFormat.TABLE,
        **flags,
    )
    assert search.capsys.readouterr().out.splitlines() == [footer]


def test_csv_is_the_hit_rows_and_a_note_when_cut(search: Searcher) -> None:
    find(
        "docker timeout",
        any_term=True,
        k=2,
        corpus_root=search.corpus,
        lake=search.lake,
        fmt=OutputFormat.CSV,
    )
    captured = search.capsys.readouterr()
    lines = captured.out.split("\r\n")
    assert lines[0] == ",".join([*HIT_COLUMNS, "ref"])
    assert lines[1].startswith(
        f"{RECENT_JOB},1,2026-10-05T10:01:00.000Z,user,message,,2,one_shot_job,"
    )
    # The cut is reported on stdout, as `query --format csv` reports one.
    assert lines[3:] == ["# truncated: more_hits=true k=2", ""]
    assert "more than 2 hits matched" in captured.err


def test_csv_that_holds_every_hit_has_no_notice(search: Searcher) -> None:
    find(
        "docker timeout",
        any_term=True,
        k=6,
        corpus_root=search.corpus,
        lake=search.lake,
        fmt=OutputFormat.CSV,
    )
    captured = search.capsys.readouterr()
    lines = captured.out.split("\r\n")
    assert len(lines) == 8
    assert not [line for line in lines if line.startswith("#")]
    assert captured.err == ""


# ---------------------------------------------------------------------------
# The command line, and every corpus
# ---------------------------------------------------------------------------


def _cli(argv: list[str]) -> None:
    """Run the app as ``main`` does; cyclopts exits 0 once the command returns."""
    with pytest.raises(SystemExit) as excinfo:
        app(argv, exit_on_error=False)
    assert excinfo.value.code == 0


def test_the_flags_parse_through_the_app(search: Searcher) -> None:
    argv = [
        "find",
        'docker "build timeout"',
        "--any",
        "-k",
        "3",
        "--in",
        "message,results",
        "--since",
        "2026-10-01",
        "--until",
        "2026-10-02",
        "--source",
        "user",
        "--kind",
        "all",
        "--corpus-root",
        str(search.corpus),
        "--format",
        "json",
        *([] if search.lake else ["--no-lake"]),
    ]
    _cli(argv)
    payload = json.loads(search.capsys.readouterr().out)
    assert payload["query"]["terms"] == ["docker", "build timeout"]
    assert payload["query"]["match"] == "any"
    assert payload["query"]["in"] == ["message"]
    assert payload["query"]["k"] == 3
    assert [(h["session_id"], h["step_id"]) for h in payload["hits"]] == [(WORK, 1), (AUDIT, 1)]

    _cli(
        [
            "find",
            r"night\w+",
            "--regex",
            "--session",
            OLD_JOB,
            "--corpus-root",
            str(search.corpus),
            "--format",
            "json",
            *([] if search.lake else ["--no-lake"]),
        ]
    )
    payload = json.loads(search.capsys.readouterr().out)
    assert [(h["session_id"], h["step_id"]) for h in payload["hits"]] == [(OLD_JOB, 1)]


def test_all_corpora_names_each_hits_corpus(
    built: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    corpus, lake_root = built
    monkeypatch.setenv("ATIF_SQL_LAKE_ROOT", str(lake_root))
    monkeypatch.setattr(find_module, "_utc_now", lambda: NOW)
    find("docker timeout", corpus_root=corpus, all_corpora=True, fmt=OutputFormat.JSON)
    hits = json.loads(capsys.readouterr().out)["hits"]
    assert [(h["session_id"], h["step_id"]) for h in hits] == [
        (RECENT_JOB, 1),
        (WORK, 4),
        (WORK, 2),
        (WORK, 1),
    ]
    assert {hit["corpus"] for hit in hits} == {CORPUS_NAME}
    assert hits[0]["ref"] == f"atif://{CORPUS_NAME}/{RECENT_JOB}#1-1"


def test_all_corpora_lists_a_session_two_corpora_hold_in_corpus_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The same step in two corpora ties on every key of the rank but the corpus."""
    names = ("corpus-b", "corpus-a")
    for name in names:
        _write(
            tmp_path / name,
            RECENT_JOB,
            [
                _step(1, "2026-10-05", "user", "Check the docker timeout settings again."),
                _step(2, "2026-10-05", "agent", "The docker daemon is fine."),
            ],
        )
    monkeypatch.setenv("ATIF_SQL_LAKE_ROOT", str(tmp_path / "lake"))
    monkeypatch.setenv("ATIF_SQL_CORPUS_BASE", str(tmp_path / "corpus-base"))
    monkeypatch.setattr(find_module, "_utc_now", lambda: NOW)
    rebuild(corpus_root=[tmp_path / name for name in names], fmt=OutputFormat.JSON)
    capsys.readouterr()

    def run() -> list[dict[str, Any]]:
        find("docker", corpus_root=tmp_path / "corpus-a", all_corpora=True, fmt=OutputFormat.JSON)
        hits = json.loads(capsys.readouterr().out)["hits"]
        assert isinstance(hits, list)
        return hits

    hits = run()
    placed = [(hit["step_id"], hit["corpus"]) for hit in hits]
    assert set(placed) == {(step, name) for step in (1, 2) for name in names}
    # The steps are a minute apart, so the newer one leads; within a step the
    # corpus name orders the copies.
    assert placed == sorted(placed, key=lambda item: (-item[0], item[1]))
    for _ in range(3):
        assert run() == hits


def test_all_corpora_needs_the_lake(
    built: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    corpus, _ = built
    with pytest.raises(SystemExit) as excinfo:
        find("docker", corpus_root=corpus, all_corpora=True, lake=False, fmt=OutputFormat.JSON)
    assert excinfo.value.code == EXIT_CODES["invalid_input"]
    assert "--all-corpora reads the lake" in json.loads(capsys.readouterr().err)["error"]["message"]

    # The autouse fixture points this test at a lake root that holds no lake.
    with pytest.raises(SystemExit) as excinfo:
        find("docker", corpus_root=corpus, all_corpora=True, fmt=OutputFormat.JSON)
    assert excinfo.value.code == EXIT_CODES["lake_unavailable"]
    assert json.loads(capsys.readouterr().err)["error"]["kind"] == "lake_unavailable"

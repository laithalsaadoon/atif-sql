# SPDX-License-Identifier: Apache-2.0

"""The report: one row shape in the JSON, a work list in the Markdown, and the exit codes."""

from __future__ import annotations

import json
from pathlib import Path

from conformance_helpers import make_options

from atif_conformance.allowlist import load_known_shapes
from atif_conformance.model import FixHere, Point, Result, Status
from atif_conformance.report import (
    EXIT_DRIFT,
    EXIT_NOT_RUN,
    EXIT_PASS,
    REPORT_SCHEMA,
    Report,
)
from atif_conformance.runner import run
from atif_converter.domain.agents import AgentSource

#: The CLI version each agent's fixtures are stamped with: the allowlist's ``verified_through``.
_VERIFIED = {agent: load_known_shapes().for_agent(agent).verified_through for agent in AgentSource}

_PASS = Result(Point.CODEX, "0.175.0", "keys", Status.PASS, ("every key | is listed",), source="x")
_DRIFT = Result(
    Point.CLAUDE_CODE,
    "2.1.400",
    "record-types",
    Status.DRIFT,
    ("record_types: `holo-frame` in 2 record(s), first in a.jsonl",),
    (
        FixHere("conformance/known_shapes.json", "claude_code.record_types", "add `holo-frame`"),
        FixHere("packages/x/fidelity.py", "RecordType", "add a member"),
    ),
    "live",
)
_NOT_RUN = Result(
    Point.ATIF, None, "atif", Status.NOT_RUN, ("no network",), (FixHere("conformance/x.py"),)
)


def _report(tmp_path: Path, *results: Result) -> Report:
    return Report(
        options=make_options(tmp_path, agents=(AgentSource.CODEX,)),
        pins={"claude-code": "2.1.337", "codex": "0.175.0", "harbor": "0.24.0"},
        session_sets=(),
        session_versions=(),
        sources=("fixtures", "local"),
        legs=("shapes",),
        results=tuple(results),
        generated_at="2026-01-01T00:00:00Z",
    )


def test_the_exit_code_is_drift_before_not_run_before_pass(tmp_path: Path) -> None:
    assert _report(tmp_path, _PASS).exit_code == EXIT_PASS == 0
    assert _report(tmp_path, _PASS, _NOT_RUN).exit_code == EXIT_NOT_RUN == 3
    assert _report(tmp_path, _PASS, _NOT_RUN, _DRIFT).exit_code == EXIT_DRIFT == 1


def test_every_json_row_has_the_one_shape(tmp_path: Path) -> None:
    document = json.loads(_report(tmp_path, _PASS, _DRIFT, _NOT_RUN).to_json_text())
    assert document["schema"] == REPORT_SCHEMA
    assert set(document) == {
        "schema",
        "generated_at",
        "selection",
        "pins",
        "sessions",
        "summary",
        "results",
    }
    assert document["summary"] == {"pass": 1, "drift": 1, "not_run": 1, "exit_code": 1}
    assert document["selection"] == {
        "agents": ["codex"],
        "sources": ["fixtures", "local"],
        "legs": ["shapes"],
        "offline": False,
    }
    for row in document["results"]:
        assert set(row) == {
            "point",
            "version",
            "check",
            "status",
            "source",
            "evidence",
            "fix_here",
        }
        assert row["status"] in {"pass", "drift", "not-run"}
        assert row["point"] in {"claude-code", "codex", "atif", "engine"}
        for fix in row["fix_here"]:
            assert set(fix) == {"file", "where", "change"}
    drift = document["results"][1]
    assert drift["fix_here"][0] == {
        "file": "conformance/known_shapes.json",
        "where": "claude_code.record_types",
        "change": "add `holo-frame`",
    }
    assert document["results"][2]["version"] is None


def test_the_markdown_is_a_work_list_drift_first(tmp_path: Path) -> None:
    markdown = _report(tmp_path, _PASS, _NOT_RUN, _DRIFT).to_markdown()
    lines = markdown.splitlines()
    assert lines[0] == "# Conformance report"
    assert lines[2].startswith("Result: drift. 1 row(s) to fix")
    drift = markdown.index("## Drift: 1 to fix")
    not_run = markdown.index("## Not run: 1")
    passed = markdown.index("## Passed: 1")
    assert drift < not_run < passed
    assert "### 1. claude-code 2.1.400: record-types (live sessions)" in markdown
    assert "- record_types: `holo-frame` in 2 record(s), first in a.jsonl" in markdown
    assert (
        "- `conformance/known_shapes.json`, `claude_code.record_types`: add `holo-frame`"
        in markdown
    )
    assert "### atif: atif" in markdown
    assert "- `conformance/x.py`" in markdown
    assert "every key \\| is listed" in markdown, "a pipe in evidence can't break the table"
    assert "| claude-code | 2.1.400 | 0 | 1 | 0 |" in markdown
    assert "Claude Code 2.1.337, Codex 0.175.0, harbor 0.24.0" in markdown


def test_a_report_with_no_row_is_not_a_pass(tmp_path: Path) -> None:
    empty = _report(tmp_path)
    assert empty.exit_code == EXIT_NOT_RUN
    assert empty.to_json()["summary"] == {"pass": 0, "drift": 0, "not_run": 0, "exit_code": 3}
    markdown = empty.to_markdown()
    assert "nothing was checked, so nothing is known (exit 3)" in markdown
    assert "the chain holds" not in markdown


def test_the_verdict_says_when_the_chain_was_not_checked_in_full(tmp_path: Path) -> None:
    assert "could not run, so the chain was not checked in full (exit 3)" in (
        _report(tmp_path, _PASS, _NOT_RUN).to_markdown()
    )
    assert "the chain holds at every point checked (exit 0)" in (
        _report(tmp_path, _PASS).to_markdown()
    )


def test_a_real_run_lists_its_sessions_with_their_versions(tmp_path: Path) -> None:
    report = run(make_options(tmp_path, sources=("fixtures",), legs=("shapes",)))
    document = report.to_json()
    assert [
        (entry["source"], entry["agent"], entry["version"], entry["sessions"], entry["files"])
        for entry in document["sessions"]
    ] == [
        ("fixtures", "claude-code", _VERIFIED[AgentSource.CLAUDE_CODE], 8, 12),
        ("fixtures", "codex", _VERIFIED[AgentSource.CODEX], 10, 10),
    ]
    assert "## Sessions" in report.to_markdown()

# SPDX-License-Identifier: Apache-2.0

"""The tool's command line, its entry point, and where it sits in the repository.

The last group pins the placement: the tool is development tooling, so it is
in no wheel and no shipped module imports it, and the mise tasks a maintainer
and the workflow call exist.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from conformance_helpers import (
    CLAUDE_SESSION,
    REPO_ROOT,
    append_record,
    copy_claude_fixtures,
    read_records,
    write_records,
)
from loguru import logger

from atif_conformance.cli import main
from atif_conformance.report import EXIT_DRIFT, EXIT_NOT_RUN, EXIT_PASS, EXIT_USAGE

#: The legs that read session files and their conversions, and need no lake.
_SESSION_LEGS = ["--leg", "shapes", "--leg", "convert"]


def test_an_offline_run_of_the_session_legs_passes_and_writes_both_reports(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    json_out = tmp_path / "report.json"
    markdown_out = tmp_path / "report.md"
    code = main(
        [
            "--offline",
            *_SESSION_LEGS,
            "--json-out",
            str(json_out),
            "--markdown-out",
            str(markdown_out),
        ]
    )
    printed = capsys.readouterr().out
    assert code == EXIT_PASS
    assert printed.startswith("# Conformance report\n")
    assert markdown_out.read_text(encoding="utf-8") in printed
    document = json.loads(json_out.read_text(encoding="utf-8"))
    assert document["summary"]["exit_code"] == EXIT_PASS
    assert document["selection"] == {
        "agents": ["claude-code", "codex"],
        "sources": ["fixtures"],
        "legs": ["shapes", "convert"],
        "offline": True,
    }
    assert {entry["source"] for entry in document["sessions"]} == {"fixtures"}


def test_a_planted_record_type_in_a_named_directory_exits_drift(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = copy_claude_fixtures(tmp_path / "projects")
    append_record(root / CLAUDE_SESSION, {"type": "holo-frame"})
    code = main(
        ["--agent", "claude-code", "--source", "local", "--claude-dir", str(root), *_SESSION_LEGS]
    )
    printed = capsys.readouterr().out
    assert code == EXIT_DRIFT
    assert "## Drift: 1 to fix" in printed
    assert "`conformance/known_shapes.json`, `claude_code.record_types`" in printed


@pytest.mark.parametrize(
    "arguments",
    [
        ["--claude-dir", "/nonexistent/projects"],
        ["--newest", "-1"],
        ["--leg", "no-such-leg"],
        ["--source", "no-such-source"],
    ],
)
def test_a_bad_argument_is_a_usage_error(arguments: list[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        main(arguments)
    assert raised.value.code == EXIT_USAGE


@pytest.mark.parametrize(
    ("arguments", "said"),
    [
        # What `mise run conformance:atif --offline` comes to: the one leg needs the network.
        (["--offline", "--leg", "atif"], "no leg is left to run"),
        (["--offline", "--source", "live", *_SESSION_LEGS], "no session source is left to run"),
        (["--offline", "--source", "local"], "no session source is left to run"),
    ],
)
def test_a_selection_that_leaves_nothing_to_run_is_a_usage_error_not_a_pass(
    arguments: list[str], said: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as raised:
        main(arguments)
    assert raised.value.code == EXIT_USAGE
    captured = capsys.readouterr()
    assert said in captured.err
    assert "the chain holds" not in captured.out


def test_the_local_source_named_on_a_machine_without_sessions_exits_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "no-claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "no-codex"))
    assert main(["--source", "local", *_SESSION_LEGS]) == EXIT_NOT_RUN
    printed = capsys.readouterr().out
    assert "the chain holds" not in printed
    assert "could not run, so the chain was not checked in full (exit 3)" in printed
    assert "### claude-code: sessions (local sessions)" in printed


_PLANTED = "PLANTED-SESSION-VALUE-1"


def _session_with_a_value_duckdb_refuses(tmp_path: Path) -> Path:
    """A copy of the fixtures where one session's timestamps are a string no timestamp is."""
    root = copy_claude_fixtures(tmp_path / "projects")
    session = root / "-home-dev-example" / "00000000-0000-7000-8000-000000000002.jsonl"
    records = read_records(session)
    for record in records:
        if record["type"] == "assistant":
            record["timestamp"] = _PLANTED
    write_records(session, records)
    return root


def _local(root: Path) -> list[str]:
    return ["--agent", "claude-code", "--source", "local", "--claude-dir", str(root)]


def test_an_error_over_a_developers_sessions_keeps_its_message_out_of_the_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _session_with_a_value_duckdb_refuses(tmp_path)
    json_out = tmp_path / "report.json"
    code = main([*_local(root), "--leg", "convert", "--leg", "engine", "--json-out", str(json_out)])
    captured = capsys.readouterr()
    assert code == EXIT_DRIFT
    # DuckDB quotes the value it could not read. Over real sessions that is session content,
    # so neither the report nor stderr carries it; the row still says what kind of error.
    assert "the lake did not load: InvalidInputException: (message withheld" in captured.out
    assert "--quote-errors" in captured.out
    for text in (captured.out, captured.err, json_out.read_text(encoding="utf-8")):
        assert _PLANTED not in text


def test_quote_errors_puts_the_message_back(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _session_with_a_value_duckdb_refuses(tmp_path)
    code = main([*_local(root), "--leg", "engine", "--quote-errors"])
    assert code == EXIT_DRIFT
    assert _PLANTED in capsys.readouterr().out


def _raise_over(piece: str) -> None:
    raise ValueError(len(piece))


def test_a_logged_traceback_does_not_print_the_values_of_local_variables(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Over real sessions a local variable of a failed load holds a piece of a trajectory.
    assert main(["--offline", "--leg", "shapes"]) == EXIT_PASS
    capsys.readouterr()
    piece = "text-that-stands-for-session-content"
    try:
        _raise_over(piece)
    except ValueError:
        logger.exception("the load raised")
    logged = capsys.readouterr().err
    assert "the load raised" in logged
    assert "ValueError" in logged
    assert piece not in logged


def test_the_entry_point_runs_by_path_from_another_directory(tmp_path: Path) -> None:
    completed = subprocess.run(  # noqa: S603 - this interpreter, a script in this repository
        [sys.executable, str(REPO_ROOT / "conformance" / "run.py"), "--offline", "--leg", "shapes"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == EXIT_PASS, completed.stderr
    assert completed.stdout.startswith("# Conformance report\n")


class TestPlacement:
    def test_the_tool_is_in_no_wheel_and_no_sdist(self) -> None:
        pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        targets = pyproject["tool"]["hatch"]["build"]["targets"]
        assert not [path for path in targets["wheel"]["packages"] if "conformance" in path]
        assert not [path for path in targets["sdist"]["include"] if "conformance" in path]

    def test_no_shipped_module_imports_the_tool_or_carries_the_allowlist(self) -> None:
        offenders = [
            str(path.relative_to(REPO_ROOT))
            for path in sorted((REPO_ROOT / "packages").glob("*/src/**/*.py"))
            if "atif_conformance" in path.read_text(encoding="utf-8")
        ]
        assert offenders == []
        assert not list((REPO_ROOT / "packages").glob("*/src/**/known_shapes.json"))

    def test_the_mise_tasks_a_maintainer_and_the_workflow_call_exist(self) -> None:
        tasks = tomllib.loads((REPO_ROOT / "mise.toml").read_text(encoding="utf-8"))["tasks"]
        for name in (
            "conformance",
            "conformance:offline",
            "conformance:upstream",
            "conformance:claude-code",
            "conformance:codex",
            "conformance:atif",
            "conformance:engine",
            "conformance:oracle",
            "conformance:test",
        ):
            assert name in tasks, name
        assert tasks["conformance:oracle"]["run"].endswith("--source fixtures --leg oracle")
        assert "--leg oracle" in tasks["conformance:claude-code"]["run"]
        assert "--leg oracle" in tasks["conformance:codex"]["run"]
        assert "conformance" not in tasks["check"]["depends"], "it reads the network and CLIs"
        assert "conformance/run.py --offline" in tasks["conformance:offline"]["run"]

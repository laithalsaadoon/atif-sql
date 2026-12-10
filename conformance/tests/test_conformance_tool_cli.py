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
from conformance_helpers import CLAUDE_SESSION, REPO_ROOT, append_record, copy_claude_fixtures
from loguru import logger

from atif_conformance.cli import main
from atif_conformance.report import EXIT_DRIFT, EXIT_PASS, EXIT_USAGE

_BUILT = ["--leg", "shapes", "--leg", "convert"]


def test_an_offline_run_of_the_built_legs_passes_and_writes_both_reports(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    json_out = tmp_path / "report.json"
    markdown_out = tmp_path / "report.md"
    code = main(
        ["--offline", *_BUILT, "--json-out", str(json_out), "--markdown-out", str(markdown_out)]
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
    code = main(["--agent", "claude-code", "--source", "local", "--claude-dir", str(root), *_BUILT])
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
            "conformance:test",
        ):
            assert name in tasks, name
        assert "conformance" not in tasks["check"]["depends"], "it reads the network and CLIs"
        assert "conformance/run.py --offline" in tasks["conformance:offline"]["run"]

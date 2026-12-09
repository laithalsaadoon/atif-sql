# SPDX-License-Identifier: Apache-2.0

"""The isolated runner: the command it builds, and failures it reports instead of raising.

Nothing here builds an environment: that needs the network. The command is
checked as text, and the run through a stand-in for ``subprocess.run``.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from atif_conformance.isolated import (
    RETURNCODE_NOT_STARTED,
    RETURNCODE_TIMED_OUT,
    isolated_command,
    run_isolated,
)

_SCRIPT = Path("conformance/isolated/probe.py")


def test_the_command_installs_only_the_requirements_and_never_the_project() -> None:
    command = isolated_command(_SCRIPT, ["validate", "a.json"], ["harbor==0.28.0", "extra"])
    assert command == (
        "uv",
        "run",
        "--isolated",
        "--no-project",
        "--with",
        "harbor==0.28.0",
        "--with",
        "extra",
        "python",
        "conformance/isolated/probe.py",
        "validate",
        "a.json",
    )


def test_a_run_returns_the_exit_code_and_output_without_the_workspace_venv(
    monkeypatch: Any,
) -> None:
    monkeypatch.setenv("VIRTUAL_ENV", "/workspace/.venv")
    seen: dict[str, Any] = {}

    def runner(command: list[str], **keywords: Any) -> subprocess.CompletedProcess[str]:
        seen.update(keywords, command=command)
        return subprocess.CompletedProcess(command, 3, stdout='{"ok": false}', stderr="why")

    outcome = run_isolated(_SCRIPT, ["x"], requirements=["harbor"], timeout=5, runner=runner)
    assert (outcome.returncode, outcome.stdout, outcome.stderr) == (3, '{"ok": false}', "why")
    assert not outcome.ok
    assert outcome.command == tuple(seen["command"])
    assert seen["timeout"] == 5
    assert seen["check"] is False
    assert "VIRTUAL_ENV" not in seen["env"]
    assert "PATH" in seen["env"]


def test_a_missing_uv_and_a_timeout_are_results_not_exceptions() -> None:
    def no_uv(command: list[str], **_keywords: Any) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError(command[0])

    def too_slow(command: list[str], **keywords: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(command, keywords["timeout"])

    missing = run_isolated(_SCRIPT, requirements=["harbor"], runner=no_uv)
    assert missing.returncode == RETURNCODE_NOT_STARTED
    assert "uv is not installed" in missing.stderr
    slow = run_isolated(_SCRIPT, requirements=["harbor"], timeout=2, runner=too_slow)
    assert slow.returncode == RETURNCODE_TIMED_OUT
    assert "stopped after 2 seconds" in slow.stderr
    assert not slow.ok

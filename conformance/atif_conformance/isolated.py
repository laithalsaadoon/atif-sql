# SPDX-License-Identifier: Apache-2.0

"""Run a script in a throwaway environment that holds a chosen upstream release.

Checking against upstream's latest harbor can't use the workspace
environment: that one holds the harbor release ``uv.lock`` pins. So a leg
that needs another release runs a small script through
``uv run --isolated --no-project --with <requirement>``, which builds an
environment for that one command and leaves the workspace's alone. The same
pattern backs ``mise run release:lancedb-rollback``.

THE SCRIPTS live under ``conformance/isolated/``. Each is a single file run
by path that imports the standard library and the requirement it is run
with, and nothing from this repository: the isolated environment has no
workspace package in it. A script talks to its caller through its arguments,
its exit code and what it prints, usually one JSON document.

Building the environment downloads the requirement, so every caller is a
network leg, and a run that could not build it is ``not-run``, never a pass.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from pathlib import Path

#: The seconds an isolated run gets before it is stopped, unless the caller says otherwise.
DEFAULT_TIMEOUT: Final = 600.0

#: The return code of a run that never started (``uv`` is not installed).
RETURNCODE_NOT_STARTED: Final = 127
#: The return code of a run that was stopped at its timeout.
RETURNCODE_TIMED_OUT: Final = 124


@dataclass(frozen=True, slots=True)
class IsolatedRun:
    """What an isolated run did: its command, its exit code and what it printed."""

    command: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        """Whether the script ran and exited 0."""
        return self.returncode == 0


def isolated_command(
    script: Path, arguments: Sequence[str], requirements: Sequence[str]
) -> tuple[str, ...]:
    """The ``uv`` command that runs ``script`` with ``requirements`` and nothing else installed."""
    with_flags = [part for requirement in requirements for part in ("--with", requirement)]
    return (
        "uv",
        "run",
        "--isolated",
        "--no-project",
        *with_flags,
        "python",
        str(script),
        *arguments,
    )


def _environment() -> dict[str, str]:
    # An inherited VIRTUAL_ENV would make uv build on the workspace's environment.
    return {key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"}


def run_isolated(
    script: Path,
    arguments: Sequence[str] = (),
    *,
    requirements: Sequence[str],
    timeout: float = DEFAULT_TIMEOUT,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    environment: Mapping[str, str] | None = None,
) -> IsolatedRun:
    """Run ``script`` in an environment holding ``requirements``, and return what happened.

    ``requirements`` are pip requirement strings: ``harbor==0.28.0`` for one
    release, ``harbor`` for the newest. Nothing is raised for a run that
    failed: a missing ``uv`` returns code 127 and a timeout 124, each with the
    reason in ``stderr``, so the caller decides what the failure means for its
    row.
    """
    command = isolated_command(script, arguments, requirements)
    try:
        completed = runner(
            list(command),
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
            env=dict(environment) if environment is not None else _environment(),
        )
    except FileNotFoundError as exc:
        return IsolatedRun(command, RETURNCODE_NOT_STARTED, "", f"uv is not installed: {exc}")
    except subprocess.TimeoutExpired:
        return IsolatedRun(command, RETURNCODE_TIMED_OUT, "", f"stopped after {timeout:g} seconds")
    return IsolatedRun(command, completed.returncode, completed.stdout, completed.stderr)


__all__ = [
    "DEFAULT_TIMEOUT",
    "RETURNCODE_NOT_STARTED",
    "RETURNCODE_TIMED_OUT",
    "IsolatedRun",
    "isolated_command",
    "run_isolated",
]

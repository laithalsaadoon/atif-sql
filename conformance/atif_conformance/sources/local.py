# SPDX-License-Identifier: Apache-2.0

"""A directory of real sessions on the developer's machine, read in place.

By default this is the developer's own session folder:
``<CLAUDE_CONFIG_DIR>/projects`` (``~/.claude/projects``) for Claude Code and
``<CODEX_HOME>/sessions`` (``~/.codex/sessions``) for Codex. ``--claude-dir``
and ``--codex-dir`` point it somewhere else. The files are opened for
reading where they are: nothing is copied into the repository, and what a leg
writes about them goes to the run's working directory.

A default folder that does not exist is not a finding: the source does not
apply on that machine and reports nothing. A folder the caller named has to
be there.

A session folder can hold years of sessions, so the source takes the newest
ones (``--newest``, 20 by default; 0 takes all). Old sessions were written by
old releases, whose shapes the allowlist may never have listed.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Final

from atif_conformance.model import NotRun, Source
from atif_conformance.sessions import session_set_from_root
from atif_converter.domain.agents import AgentSource

if TYPE_CHECKING:
    from atif_conformance.model import Options, SessionSet

NAME: Final = "local"


def default_claude_dir() -> Path:
    """Where Claude Code keeps its sessions for this user."""
    config = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(config) if config else Path.home() / ".claude") / "projects"


def default_codex_dir() -> Path:
    """Where Codex keeps its sessions for this user."""
    home = os.environ.get("CODEX_HOME")
    return (Path(home) if home else Path.home() / ".codex") / "sessions"


def _collect(
    agent: AgentSource, named: Path | None, default: Path, newest: int
) -> SessionSet | NotRun | None:
    if named is None and not default.is_dir():
        return None
    root = named if named is not None else default
    return session_set_from_root(agent, NAME, root, newest=newest)


def _collect_claude_code(options: Options) -> SessionSet | NotRun | None:
    return _collect(
        AgentSource.CLAUDE_CODE, options.claude_dir, default_claude_dir(), options.newest
    )


def _collect_codex(options: Options) -> SessionSet | NotRun | None:
    return _collect(AgentSource.CODEX, options.codex_dir, default_codex_dir(), options.newest)


CLAUDE_CODE: Final = Source(
    name=NAME, agent=AgentSource.CLAUDE_CODE, collect=_collect_claude_code, offline=False
)
CODEX: Final = Source(name=NAME, agent=AgentSource.CODEX, collect=_collect_codex, offline=False)

__all__ = ["CLAUDE_CODE", "CODEX", "NAME", "default_claude_dir", "default_codex_dir"]

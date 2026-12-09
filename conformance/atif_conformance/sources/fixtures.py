# SPDX-License-Identifier: Apache-2.0

"""The committed fixtures: synthetic sessions of each agent, in the agent's own layout.

``conformance/fixtures/claude-code/projects/`` is a Claude Code ``projects``
root and ``conformance/fixtures/codex/sessions/`` a Codex ``sessions`` root.
Both are written by hand for this tool: every name in them is one the
allowlist lists, every value is made up, and the CLI version stamped in them
is the one the allowlist was verified through. They are what a pull request
runs the chain over, so a change to the converter or the engine that breaks
the chain fails before any real session is involved.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from atif_conformance.model import Source
from atif_conformance.sessions import session_set_from_root
from atif_converter.domain.agents import AgentSource

if TYPE_CHECKING:
    from atif_conformance.model import NotRun, Options, SessionSet

NAME: Final = "fixtures"

#: Each agent's fixture root, relative to the repository root.
FIXTURE_ROOTS: Final[dict[AgentSource, str]] = {
    AgentSource.CLAUDE_CODE: "conformance/fixtures/claude-code/projects",
    AgentSource.CODEX: "conformance/fixtures/codex/sessions",
}


def _collect(agent: AgentSource, options: Options) -> SessionSet | NotRun:
    relative = FIXTURE_ROOTS[agent]
    return session_set_from_root(agent, NAME, options.repo_root / relative, shown_root=relative)


def _collect_claude_code(options: Options) -> SessionSet | NotRun:
    return _collect(AgentSource.CLAUDE_CODE, options)


def _collect_codex(options: Options) -> SessionSet | NotRun:
    return _collect(AgentSource.CODEX, options)


CLAUDE_CODE: Final = Source(
    name=NAME, agent=AgentSource.CLAUDE_CODE, collect=_collect_claude_code, offline=True
)
CODEX: Final = Source(name=NAME, agent=AgentSource.CODEX, collect=_collect_codex, offline=True)

__all__ = ["CLAUDE_CODE", "CODEX", "FIXTURE_ROOTS", "NAME"]

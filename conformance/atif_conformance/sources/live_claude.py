# SPDX-License-Identifier: Apache-2.0

"""Fresh Claude Code sessions, recorded by driving the installed CLI. Not built yet.

When built, this source runs the real ``claude`` binary through a small set
of scripted scenarios in a throwaway config directory, with
``ANTHROPIC_BASE_URL`` pointed at a local stand-in for the Anthropic Messages
endpoint that replays scripted responses. The CLI then writes real session
files at its own version with no model call and no secret, and the source
hands them over as a session set.

Until then it reports ``not-run``, so a run never reads as having checked a
live Claude Code session.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from atif_conformance.model import FixHere, NotRun, Source
from atif_converter.domain.agents import AgentSource

if TYPE_CHECKING:
    from atif_conformance.model import Options, SessionSet

NAME: Final = "live"


def _collect(options: Options) -> SessionSet | NotRun | None:
    del options
    return NotRun(
        "the live recording source for Claude Code is not built yet",
        (FixHere("conformance/atif_conformance/sources/live_claude.py", "_collect"),),
    )


SOURCE: Final = Source(name=NAME, agent=AgentSource.CLAUDE_CODE, collect=_collect, offline=False)

__all__ = ["NAME", "SOURCE"]

# SPDX-License-Identifier: Apache-2.0

"""Build a session set from a transcript root: which files are sessions, and which go with them.

Every source ends the same way: it has a directory laid out the way an agent
lays out its sessions, and it needs the main session files in it (what a
conversion takes) and the side files that belong to them (what a shape scan
also has to read). :func:`session_set_from_root` is that step, shared by the
fixtures, a developer's own directory, and a fresh recording.

A Claude Code main transcript sits at ``<root>/<project>/<session>.jsonl``
(or ``<root>/<session>.jsonl`` when the root is one project directory), and
its side files sit under the directory named after it. Every Codex rollout is
a session of its own, in either form Codex stores it in: ``rollout-*.jsonl``
or the zstd-compressed ``rollout-*.jsonl.zst``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from atif_conformance.model import NotRun, SessionSet
from atif_conformance.scan import DiscoveryErrors, TranscriptFile, discover_transcripts
from atif_converter.domain.agents import AgentSource

if TYPE_CHECKING:
    from pathlib import Path

#: How deep a Claude Code main transcript can sit under its root.
_CLAUDE_CODE_MAIN_DEPTH: Final = 2
_TRANSCRIPT_SUFFIX: Final = ".jsonl"


def _is_main(transcript: TranscriptFile, root: Path, agent: AgentSource) -> bool:
    if agent is AgentSource.CODEX:
        return True
    return len(transcript.path.relative_to(root).parts) <= _CLAUDE_CODE_MAIN_DEPTH


def _side_directory(main: Path) -> str:
    """The directory a Claude Code session's side files sit under, with a trailing separator."""
    return str(main)[: -len(_TRANSCRIPT_SUFFIX)] + "/"


def session_set_from_root(
    agent: AgentSource,
    source: str,
    root: Path,
    *,
    newest: int = 0,
    version: str | None = None,
    shown_root: str | None = None,
) -> SessionSet | NotRun:
    """The sessions under ``root`` as a set, or why there are none to hand over.

    ``newest`` keeps that many main sessions, the most recently modified
    ones, and the side files of those; 0 keeps every session. ``shown_root``
    is how the description names the root (the fixtures pass their path
    relative to the repository). A directory or
    file that could not be looked at makes the set a :class:`NotRun`: a check
    over a selection nobody could list in full hasn't looked at everything.
    """
    if not root.is_dir():
        return NotRun(f"{root} is not a directory")
    errors = DiscoveryErrors()
    found = discover_transcripts(root, agent, errors=errors)
    if errors.directories or errors.files:
        return NotRun(
            f"{errors.directories} directory(ies) and {errors.files} file(s) under {root} "
            "could not be listed or read"
        )
    mains = [transcript for transcript in found if _is_main(transcript, root, agent)]
    if not mains:
        return NotRun(f"no session file under {root}")
    total = len(mains)
    if newest and total > newest:
        mains = sorted(mains, key=lambda transcript: transcript.mtime, reverse=True)[:newest]
        mains.sort(key=lambda transcript: transcript.path)
    main_paths = {transcript.path for transcript in mains}
    side_directories = tuple(_side_directory(transcript.path) for transcript in mains)
    files = tuple(
        transcript
        for transcript in found
        if transcript.path in main_paths
        or (agent is not AgentSource.CODEX and str(transcript.path).startswith(side_directories))
    )
    chosen = f"the {len(mains)} newest of {total}" if len(mains) < total else f"all {total}"
    return SessionSet(
        agent=agent,
        source=source,
        root=root,
        sessions=tuple(transcript.path for transcript in mains),
        files=files,
        description=(
            f"{chosen} session(s), {len(files)} transcript file(s), under {shown_root or root}"
        ),
        version=version,
    )


__all__ = ["session_set_from_root"]

# SPDX-License-Identifier: Apache-2.0

"""The shapes every part of the conformance tool exchanges.

ONE RESULT SHAPE. Every leg reports rows of :class:`Result`: the point of the
chain it tested, the upstream version it tested at, the check, a status, the
evidence, and where to fix it. A row is one item of a maintainer's work list,
so a drift row always names a file to edit, and a row that could not run says
why instead of passing.

SESSIONS. A session source hands over a :class:`SessionSet`: one agent's
session files under a root laid out the way that agent lays them out, so a
leg can scan the files, convert the sessions one by one, or point
``materialize`` at the root.

THE CONTEXT. A leg receives a :class:`LegContext`: the run's options, the
session sets, the allowlist, the pins, and two memoized readings every leg
would otherwise repeat (the inventory of a session set, and its sessions
converted to ATIF).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from atif_converter.domain.agents import AgentSource

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from pathlib import Path

    from atif_conformance.allowlist import Inventory, KnownShapes
    from atif_conformance.conversion import Conversion
    from atif_conformance.scan import ScanStats, TranscriptFile


class Point(StrEnum):
    """A point of the chain that can stop holding."""

    CLAUDE_CODE = "claude-code"
    CODEX = "codex"
    ATIF = "atif"
    ENGINE = "engine"


#: The point a session set of each agent is reported under.
AGENT_POINTS: dict[AgentSource, Point] = {
    AgentSource.CLAUDE_CODE: Point.CLAUDE_CODE,
    AgentSource.CODEX: Point.CODEX,
}


class Status(StrEnum):
    """What a check found.

    ``pass`` means it ran and the chain holds there. ``drift`` means it ran
    and something has to change in this repository. ``not-run`` means it did
    not look, so it says nothing either way.
    """

    PASS = "pass"  # noqa: S105 - a status name, not a credential
    DRIFT = "drift"
    NOT_RUN = "not-run"


@dataclass(frozen=True, slots=True)
class FixHere:
    """One place to edit: a file, the symbol or allowlist section in it, and the change.

    ``file`` is relative to the repository root. ``where`` is ``None`` when
    the file is known and the place in it is not.
    """

    file: str
    where: str | None = None
    change: str = ""

    def to_json(self) -> dict[str, str | None]:
        """The entry as it appears under a result's ``fix_here``."""
        return {"file": self.file, "where": self.where, "change": self.change}


@dataclass(frozen=True, slots=True)
class Result:
    """One row of the report.

    ``version`` is the upstream version the check ran against (a CLI version
    for the two harness points, a harbor release for the ATIF point), or
    ``None`` when no version could be read. ``check`` is a stable short name;
    with ``point`` and ``source`` it identifies the row. ``source`` names the
    session source the check ran over, and is ``None`` for a check that reads
    no session.
    """

    point: Point
    version: str | None
    check: str
    status: Status
    evidence: tuple[str, ...] = ()
    fix_here: tuple[FixHere, ...] = ()
    source: str | None = None

    def to_json(self) -> dict[str, Any]:
        """The row as it appears under the report's ``results``."""
        return {
            "point": self.point.value,
            "version": self.version,
            "check": self.check,
            "status": self.status.value,
            "source": self.source,
            "evidence": list(self.evidence),
            "fix_here": [fix.to_json() for fix in self.fix_here],
        }


@dataclass(frozen=True, slots=True)
class SessionSet:
    """One agent's sessions from one source.

    ``root`` is a transcript root in the agent's own layout
    (``<root>/<project>/<session>.jsonl`` for Claude Code,
    ``<root>/<YYYY>/<MM>/<DD>/rollout-*.jsonl`` for Codex). ``sessions`` are
    the main session files, the ones a conversion takes, and ``files`` are
    every transcript file of those sessions, side files included. A source
    that selects (the newest of a large directory) lists only what it
    selected, so a leg that needs a root holding exactly this set builds one
    from ``files``.

    ``version`` is set by a source that knows which CLI wrote the files (a
    recording); otherwise the version is read from the records
    (:meth:`LegContext.version`). ``description`` says how the set was chosen.
    """

    agent: AgentSource
    source: str
    root: Path
    sessions: tuple[Path, ...]
    files: tuple[TranscriptFile, ...]
    description: str
    version: str | None = None


@dataclass(frozen=True, slots=True)
class NotRun:
    """Why a source has no sessions to hand over, and what would let it run."""

    reason: str
    fix_here: tuple[FixHere, ...] = ()


@dataclass(frozen=True, slots=True)
class Options:
    """What one run was asked to do.

    ``agents``, ``sources`` and ``legs`` are the selection, each in the order
    the registry lists them. ``offline`` keeps the sources that read only the
    repository and the legs that need no network. ``claude_dir`` and ``codex_dir``
    override where the ``local`` source looks, and ``newest`` bounds how many
    sessions it takes per agent (0 takes all). ``expected_versions`` maps an
    upstream (``claude-code``, ``codex``, ``harbor``) to the version a caller
    wants tested: an installed CLI must report it, and the ATIF leg installs
    that harbor release. ``real_model`` lets a recording talk to the real
    model instead of the local stand-in; it is never set by default.
    """

    repo_root: Path
    workdir: Path
    agents: tuple[AgentSource, ...]
    sources: tuple[str, ...]
    legs: tuple[str, ...]
    offline: bool = False
    claude_dir: Path | None = None
    codex_dir: Path | None = None
    newest: int = 20
    claude_bin: str | None = None
    codex_bin: str | None = None
    expected_versions: Mapping[str, str] = field(default_factory=dict)
    real_model: bool = False


@dataclass(frozen=True, slots=True)
class Source:
    """A registered session source for one agent.

    ``collect`` returns the sessions, a :class:`NotRun` when it was asked and
    could not deliver (reported as a ``not-run`` row), or ``None`` when it
    does not apply here and nobody asked for it by name (no row: a developer
    without a ``~/.codex`` has no local Codex sessions, and that is not a
    finding). ``offline`` is true for a source that reads nothing outside the
    repository, which is what a pull request can run.
    """

    name: str
    agent: AgentSource
    collect: Callable[[Options], SessionSet | NotRun | None]
    offline: bool


@dataclass(slots=True)
class LegContext:
    """What a leg receives.

    ``session_sets`` are the sets the selected sources delivered, already
    limited to the selected agents. ``pins`` maps each upstream of
    ``.github/conformance-pins.json`` to the version this repository was last
    verified against. :meth:`inventory` and :meth:`conversions` are memoized
    per session set, so two legs that read the same set scan and convert it
    once. :meth:`shown` is how a path goes into evidence. :meth:`scratch` is a
    directory of the leg's own under the run's working directory, outside the
    repository and removed when the run ends.
    """

    options: Options
    session_sets: tuple[SessionSet, ...]
    known_shapes: KnownShapes
    pins: Mapping[str, str]
    _inventories: dict[tuple[str, str], tuple[Inventory, ScanStats]] = field(default_factory=dict)
    _conversions: dict[tuple[str, str], tuple[Conversion, ...]] = field(default_factory=dict)

    def inventory(self, session_set: SessionSet) -> tuple[Inventory, ScanStats]:
        """The names, keys and CLI versions in a session set's files, and what was read."""
        from atif_conformance.scan import scan_transcripts

        key = (session_set.source, session_set.agent.value)
        cached = self._inventories.get(key)
        if cached is None:
            cached = self._inventories[key] = scan_transcripts(
                list(session_set.files), session_set.agent
            )
        return cached

    def version(self, session_set: SessionSet) -> str | None:
        """The CLI version a session set was written by: the newest one stamped in it."""
        from atif_conformance.allowlist import version_key

        if session_set.version is not None:
            return session_set.version
        inventory, _stats = self.inventory(session_set)
        versions = sorted(
            inventory.version_sources, key=lambda version: version_key(version) or (0, 0, 0)
        )
        return versions[-1] if versions else None

    def conversions(self, session_set: SessionSet) -> tuple[Conversion, ...]:
        """Every session of a set converted to ATIF, one :class:`Conversion` each."""
        from atif_conformance.conversion import convert_session

        key = (session_set.source, session_set.agent.value)
        cached = self._conversions.get(key)
        if cached is None:
            out_root = self.scratch("converted") / session_set.source / session_set.agent.value
            cached = self._conversions[key] = tuple(
                convert_session(session, session_set.agent, out_root / f"{index:04d}")
                for index, session in enumerate(session_set.sessions)
            )
        return cached

    def shown(self, path: Path | str) -> str:
        """``path`` as evidence prints it: relative to the repository when it is inside it."""
        text = str(path)
        prefix = f"{self.options.repo_root}/"
        return text.removeprefix(prefix)

    def scratch(self, name: str) -> Path:
        """A directory named ``name`` under the run's working directory, created on demand."""
        path = self.options.workdir / name
        path.mkdir(parents=True, exist_ok=True)
        return path


@dataclass(frozen=True, slots=True)
class Leg:
    """A registered leg: a named group of checks.

    ``run`` returns the rows it has to report. ``points`` are the points its
    rows can carry, which is where a leg that raised is reported. ``offline``
    is true for a leg that needs no network.
    """

    name: str
    summary: str
    points: tuple[Point, ...]
    run: Callable[[LegContext], Sequence[Result]]
    offline: bool


__all__ = [
    "AGENT_POINTS",
    "FixHere",
    "Leg",
    "LegContext",
    "NotRun",
    "Options",
    "Point",
    "Result",
    "SessionSet",
    "Source",
    "Status",
]

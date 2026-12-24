# SPDX-License-Identifier: Apache-2.0

"""Which trajectory each transcript of a Claude Code session is, and which call spawned it.

A session is its main transcript and every transcript under its side
directory: one ``agent-<id>.jsonl`` per subagent, nested ones and the ones a
workflow run started (``workflows/<run>/agent-<id>.jsonl``) included, each
beside an ``agent-<id>.meta.json`` sidecar. :func:`plan_session` reads them as
one unit and answers three questions before a single event is written.

**Which trajectory.** The main transcript is the root, and its trajectory id
is the session id. A subagent transcript is ``<session id>#sub-<agent id>``,
the form the official ``claude-code`` adapter derives from one file, so the
two outputs name the same trajectory the same way. Records an old release
wrote into the main transcript with ``isSidechain`` set are taken out of it
and grouped by ``agentId`` into trajectories of the same form. A subagent the
log names (a sidecar, or a spawning call's result) whose transcript is not
there still gets its trajectory, with no steps.

**Which call spawned it**, in order of trust, recorded as ``link_source``:

``meta``
    the sidecar's ``toolUseId``;
``tool_result``
    the ``Task`` / ``Agent`` result whose ``toolUseResult.agentId`` names the
    subagent;
``workflow_run``
    for a transcript under ``workflows/<run>/``, the ``Workflow`` call whose
    result's ``toolUseResult.runId`` names that run.

**In what order the transcripts are read.** A forked subagent's transcript
starts with a copy of its parent's history (the same ``uuid``, the same
``message.id``, the same ``tool_use`` ids), and a later fork copies the
earlier fork's spawning call with it. Each of those is written once, in the
trajectory that made it, which is the first one to hold it when parents are
read before their children. So the order is the spawn tree, depth first: the
main transcript, then each child after its parent, siblings by path. A
child's parent is the transcript its sidecar's ``parentAgentId`` names, else
the first transcript other than itself that declares its spawning call, else
the main one.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Final

type Record = dict[str, Any]

LINK_META: Final = "meta"
LINK_TOOL_RESULT: Final = "tool_result"
LINK_WORKFLOW_RUN: Final = "workflow_run"

#: The tools whose call starts one subagent, and the one that starts a run of them.
SPAWN_TOOLS: Final = frozenset({"Task", "Agent"})
WORKFLOW_TOOL: Final = "Workflow"

_AGENT_PREFIX: Final = "agent-"
_WORKFLOWS_DIR: Final = "workflows"
_INLINE_AGENT: Final = "sidechain"
_STEP_TYPES: Final = frozenset({"user", "assistant"})


@dataclass(frozen=True, slots=True)
class Transcript:
    """One transcript file: its path under the session's directory, and its records in file order."""

    source_file: str
    records: Sequence[Any]


@dataclass(slots=True)
class Unit:
    """One trajectory to write: a transcript's records, and where it hangs in the session."""

    trajectory_id: str
    source_file: str
    records: list[Record]
    #: The subagent's own id; ``None`` for the main transcript.
    agent_id: str | None = None
    sidecar: Mapping[str, Any] = field(default_factory=dict[str, Any])
    #: The spawning call's ``tool_use`` id and how it was found.
    link_id: str | None = None
    link_source: str | None = None
    #: The unit read before this one because it spawned it (``None`` for the root).
    parent: Unit | None = None

    @property
    def is_root(self) -> bool:
        """Whether this is the main transcript."""
        return self.agent_id is None


@dataclass(frozen=True, slots=True)
class SessionPlan:
    """A session's trajectories in the order they are written."""

    session_id: str
    #: The root first, then every other unit after its parent.
    units: tuple[Unit, ...]
    #: Each spawning call's child trajectories, in unit order.
    children_by_call: Mapping[str, tuple[str, ...]]


@dataclass(slots=True)
class _Scan:
    """What one pass over every record finds: who declares each call, and what the spawn results name."""

    tool_names: dict[str, str] = field(default_factory=dict[str, str])
    #: ``tool_use`` id -> the units that hold a declaration of it, in base order.
    declared_in: dict[str, list[int]] = field(default_factory=dict[str, list[int]])
    #: ``(agentId or runId, tool_use id)`` candidates, each from a spawning call's result.
    agent_results: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    run_results: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _content_blocks(record: Record) -> list[Record]:
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return []
    return [block for block in content if isinstance(block, dict)]


def session_id_of(main: Transcript) -> str:
    """The session's id: the first ``sessionId`` its main transcript states, else the file's name."""
    for record in main.records:
        session_id = _text(record.get("sessionId")) if isinstance(record, dict) else None
        if session_id is not None:
            return session_id
    return PurePosixPath(main.source_file).stem


def _agent_id_of(source_file: str) -> str:
    stem = PurePosixPath(source_file).stem
    return stem.removeprefix(_AGENT_PREFIX) or stem


def _workflow_run_of(source_file: str) -> str | None:
    parts = PurePosixPath(source_file).parts
    for position, part in enumerate(parts[:-2]):
        if part == _WORKFLOWS_DIR:
            return parts[position + 1]
    return None


def _has_steps(records: Iterable[Record]) -> bool:
    return any(_text(record.get("type")) in _STEP_TYPES for record in records)


def _inline_agent(record: Record, chains: dict[str, str]) -> str:
    """The name of the inline subagent a sidechain record with no ``agentId`` belongs to.

    Such records say which subagent wrote them only through the record they
    continue from, so each chain of them is one subagent: a record takes the
    name of the record its ``parentUuid`` names, and one that continues from
    none of them starts the next (``sidechain``, ``sidechain-2``, ...).
    """
    parent = record.get("parentUuid")
    name = chains.get(parent) if isinstance(parent, str) else None
    if name is None:
        started = len(set(chains.values()))
        name = _INLINE_AGENT if started == 0 else f"{_INLINE_AGENT}-{started + 1}"
    uuid = _text(record.get("uuid"))
    if uuid is not None:
        chains[uuid] = name
    return name


def _split_main(records: Sequence[Any]) -> tuple[list[Record], dict[str, list[Record]]]:
    """The main transcript's own records, and the sidechain records in it by subagent."""
    own: list[Record] = []
    inline: dict[str, list[Record]] = {}
    chains: dict[str, str] = {}
    for record in records:
        if not isinstance(record, dict):
            continue
        sidechain = record.get("isSidechain") is True
        agent_id = _text(record.get("agentId"))
        if sidechain and agent_id is None:
            agent_id = _inline_agent(record, chains)
        if sidechain and agent_id is not None and _text(record.get("type")) in _STEP_TYPES:
            inline.setdefault(agent_id, []).append(record)
        else:
            own.append(record)
    return own, inline


def _base_units(
    session_id: str,
    main: Transcript,
    side: Sequence[Transcript],
    sidecars: Mapping[str, Any],
) -> list[Unit]:
    """The root, then one unit per subagent transcript by path, then the inline sidechains."""
    own, inline = _split_main(main.records)
    units = [Unit(trajectory_id=session_id, source_file=main.source_file, records=own)]
    taken = {session_id}

    def add(agent_id: str, source_file: str, records: list[Record]) -> None:
        trajectory_id = f"{session_id}#sub-{agent_id}"
        ordinal = 1
        while trajectory_id in taken:
            ordinal += 1
            trajectory_id = f"{session_id}#sub-{agent_id}~{ordinal}"
        taken.add(trajectory_id)
        sidecar = sidecars.get(agent_id)
        units.append(
            Unit(
                trajectory_id=trajectory_id,
                source_file=source_file,
                records=records,
                agent_id=agent_id,
                sidecar=sidecar if isinstance(sidecar, dict) else {},
            )
        )

    for transcript in sorted(side, key=lambda item: item.source_file):
        records = [record for record in transcript.records if isinstance(record, dict)]
        named = PurePosixPath(transcript.source_file).name.startswith(_AGENT_PREFIX)
        if named or _has_steps(records):
            add(_agent_id_of(transcript.source_file), transcript.source_file, records)
    for agent_id in sorted(inline):
        add(agent_id, main.source_file, inline[agent_id])
    return units


def _scan_result(record: Record, blocks: list[Record], scan: _Scan) -> None:
    result = record.get("toolUseResult")
    if record.get("type") != "user" or not isinstance(result, dict):
        return
    answered = [
        call_id
        for block in blocks
        if block.get("type") == "tool_result"
        and (call_id := _text(block.get("tool_use_id"))) is not None
    ]
    if len(answered) != 1:
        return
    agent_id = _text(result.get("agentId"))
    if agent_id is not None:
        scan.agent_results.append((agent_id, answered[0]))
    run_id = _text(result.get("runId"))
    if run_id is not None:
        scan.run_results.append((run_id, answered[0]))


def _scan(units: Sequence[Unit]) -> _Scan:
    scan = _Scan()
    for position, unit in enumerate(units):
        for record in unit.records:
            blocks = _content_blocks(record)
            if record.get("type") == "assistant":
                for block in blocks:
                    call_id = _text(block.get("id")) if block.get("type") == "tool_use" else None
                    if call_id is None:
                        continue
                    name = _text(block.get("name"))
                    if name is not None:
                        scan.tool_names.setdefault(call_id, name)
                    holders = scan.declared_in.setdefault(call_id, [])
                    if not holders or holders[-1] != position:
                        holders.append(position)
            _scan_result(record, blocks, scan)
    return scan


def _links(scan: _Scan) -> tuple[dict[str, str], dict[str, str]]:
    """``(agent id -> spawning call, workflow run -> spawning call)`` from the spawn results."""
    by_agent: dict[str, str] = {}
    for agent_id, call_id in scan.agent_results:
        if scan.tool_names.get(call_id) in SPAWN_TOOLS:
            by_agent.setdefault(agent_id, call_id)
    by_run: dict[str, str] = {}
    for run_id, call_id in scan.run_results:
        if scan.tool_names.get(call_id) == WORKFLOW_TOOL:
            by_run.setdefault(run_id, call_id)
    return by_agent, by_run


def _link(unit: Unit, by_agent: Mapping[str, str], by_run: Mapping[str, str]) -> None:
    """Set the unit's spawning call from its sidecar, a spawn result, or its workflow run."""
    from_meta = _text(unit.sidecar.get("toolUseId"))
    if from_meta is not None:
        unit.link_id, unit.link_source = from_meta, LINK_META
        return
    if unit.agent_id is not None and unit.agent_id in by_agent:
        unit.link_id, unit.link_source = by_agent[unit.agent_id], LINK_TOOL_RESULT
        return
    run = _workflow_run_of(unit.source_file)
    if run is None:
        return
    for run_id, call_id in by_run.items():
        if run in {run_id, f"wf_{run_id}"}:
            unit.link_id, unit.link_source = call_id, LINK_WORKFLOW_RUN
            return


def _parent_of(unit: Unit, position: int, units: Sequence[Unit], scan: _Scan) -> Unit:
    named = _text(unit.sidecar.get("parentAgentId"))
    if named is not None:
        for candidate in units:
            if candidate.agent_id == named and candidate is not unit:
                return candidate
    if unit.link_id is not None:
        for holder in scan.declared_in.get(unit.link_id, ()):
            if holder != position:
                return units[holder]
    return units[0]


def _spawn_order(units: Sequence[Unit]) -> list[Unit]:
    """The units depth first from the root; one a cycle keeps from the root hangs off the root."""
    children: dict[int, list[Unit]] = {}
    for unit in units[1:]:
        if unit.parent is not None:
            children.setdefault(id(unit.parent), []).append(unit)
    ordered: list[Unit] = []
    reached: set[int] = set()
    pending = [units[0]]
    while pending:
        unit = pending.pop()
        if id(unit) in reached:
            continue
        reached.add(id(unit))
        ordered.append(unit)
        pending.extend(reversed(children.get(id(unit), [])))
    for unit in units:
        if id(unit) not in reached:
            unit.parent = units[0]
            ordered.append(unit)
    return ordered


def plan_session(
    main: Transcript,
    side: Sequence[Transcript],
    sidecars: Mapping[str, Any],
) -> SessionPlan:
    """The session's trajectories, each with its spawning call, in the order to write them.

    ``sidecars`` maps a subagent's id to its parsed ``agent-<id>.meta.json``.
    """
    session_id = session_id_of(main)
    units = _base_units(session_id, main, side, sidecars)
    scan = _scan(units)
    by_agent, by_run = _links(scan)

    known = {unit.agent_id for unit in units}
    for agent_id in sorted({*sidecars, *by_agent} - known):
        sidecar = sidecars.get(agent_id)
        units.append(
            Unit(
                trajectory_id=f"{session_id}#sub-{agent_id}",
                source_file="",
                records=[],
                agent_id=agent_id,
                sidecar=sidecar if isinstance(sidecar, dict) else {},
            )
        )

    for position, unit in enumerate(units):
        if unit.is_root:
            continue
        _link(unit, by_agent, by_run)
        unit.parent = _parent_of(unit, position, units, scan)
    ordered = _spawn_order(units)

    children: dict[str, list[str]] = {}
    for unit in ordered:
        if unit.link_id is not None:
            children.setdefault(unit.link_id, []).append(unit.trajectory_id)
    return SessionPlan(
        session_id=session_id,
        units=tuple(ordered),
        children_by_call={call_id: tuple(ids) for call_id, ids in children.items()},
    )


__all__ = [
    "LINK_META",
    "LINK_TOOL_RESULT",
    "LINK_WORKFLOW_RUN",
    "SPAWN_TOOLS",
    "WORKFLOW_TOOL",
    "Record",
    "SessionPlan",
    "Transcript",
    "Unit",
    "plan_session",
    "session_id_of",
]

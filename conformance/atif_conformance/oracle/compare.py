# SPDX-License-Identifier: Apache-2.0

"""The differences between the two converters' outputs for one session.

:func:`compare` takes this repository's side, the official adapter's side and
the session's raw index, and returns every :class:`Difference`, each on a
field of one check (:data:`atif_conformance.oracle.classification.SIGNATURES`):

``oracle-trajectories``
    The set of trajectories by id, and for one both sides hold: its
    ``parent_reason``, its parent trajectory and the action that spawned it.
``oracle-steps``
    Which trajectory holds each step, and under which ``source``.
``oracle-actions``
    Each action by ``action_id``: how often each side holds it, under which
    tool name, in which trajectory.
``oracle-action-fields``
    For an action both sides hold under one name: the kind of its canonical
    overlay, and whether it states an exit code, an approval and ``errored``.
``oracle-tokens``
    For a step both sides hold: the four token counts, and whether it states
    a cost and a response id. A step only one side holds is a difference of
    ``oracle-steps``; its tokens are part of that difference.
``oracle-compaction``
    Whether one compaction is one compaction step on each side.

HOW STEPS ARE TIED TOGETHER. Both converters give a Claude Code record's
``uuid`` as its event id, so a step is compared event by event: each event id
is held by some steps on each side, each in a trajectory and under a source.
The official Codex adapter numbers its events, so a Codex step is tied by
where it starts instead: its trajectory, its ``start_time`` (the stamp of the
record that opened it), and its position among the steps of that trajectory
that start at the same instant.

Every fact of a difference is a word from a closed vocabulary. Nothing a
session holds is copied into one.
"""

from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING, Final

from atif_conformance.oracle.classification import (
    CHECK_ACTION_FIELDS,
    CHECK_ACTIONS,
    CHECK_COMPACTION,
    CHECK_STEPS,
    CHECK_TOKENS,
    CHECK_TRAJECTORIES,
    Difference,
    difference,
)
from atif_conformance.oracle.documents import ROOT, TOKEN_FIELDS
from atif_conformance.oracle.raw import COPIED, LINE_SEPARATOR, parse_instant
from atif_converter.domain.agents import AgentSource

if TYPE_CHECKING:
    from collections.abc import Hashable, Sequence

    from atif_conformance.oracle.documents import ActionFact, Side, StepFact, TrajectoryFact
    from atif_conformance.oracle.raw import RawIndex

OURS_ONLY: Final = "ours-only"
THEIRS_ONLY: Final = "theirs-only"
OURS_MORE: Final = "ours-more"
THEIRS_MORE: Final = "theirs-more"
DIFFERS: Final = "differs"
SET: Final = "set"
UNSET: Final = "unset"
NONE: Final = "none"
#: What stands for a raw record where a difference has none to name.
NO_RECORD: Final = "-"
#: The name the consolidator gives an action that was only ever updated, never declared.
PLACEHOLDER_NAME: Final = "tool_output"
OTHER: Final = "other"
#: What a call is, where a difference depends on it: a script that runs other calls, or a tool.
SCRIPT: Final = "script"
TOOL: Final = "tool"
_SCRIPT_KIND: Final = "script_exec"
_SUBAGENT_MARK: Final = "#sub-"
_MANY: Final = 2


def _stated(value: object) -> str:
    return UNSET if value is None or value is False else SET


def _flag(value: bool) -> str:  # noqa: FBT001 - the one argument
    return "true" if value else "false"


def _side_of(ours: int, theirs: int) -> str | None:
    """Which way two counts of the same thing lean, or ``None`` when they are equal."""
    if ours == theirs:
        return None
    if not theirs:
        return OURS_ONLY
    if not ours:
        return THEIRS_ONLY
    return OURS_MORE if ours > theirs else THEIRS_MORE


def _base(event_id: str) -> str:
    """The record an event id names: a record's later events are ``<id>#<suffix>``."""
    return event_id.partition("#")[0]


def _own_calls(step: StepFact) -> list[str]:
    return [action.action_id for action in step.actions if not action.nested]


# --------------------------------------------------------------------------- trajectories


def _trajectory_record(trajectory_id: str, raw: RawIndex) -> str:
    """Whether a Claude Code subagent trajectory has a transcript file behind it."""
    _, mark, agent_id = trajectory_id.partition(_SUBAGENT_MARK)
    if raw.agent is not AgentSource.CLAUDE_CODE or not mark:
        return NO_RECORD
    return "transcript" if agent_id in raw.transcripts else "no-transcript"


def _parent_kind(parent_id: str | None, side: Side) -> str:
    parent = side.trajectories.get(parent_id) if parent_id is not None else None
    if parent is None:
        return "absent"
    return ROOT if parent.parent_reason == ROOT else "child"


def _link_differences(mine: TrajectoryFact, other: TrajectoryFact, ours: Side) -> list[Difference]:
    found: list[Difference] = []
    subject = mine.trajectory_id
    if mine.parent_reason != other.parent_reason:
        found.append(
            difference(
                CHECK_TRAJECTORIES,
                "parent_reason",
                subject,
                ours=mine.parent_reason,
                theirs=other.parent_reason,
            )
        )
    if mine.parent_trajectory_id != other.parent_trajectory_id:
        if other.parent_trajectory_id is None:
            relation = OURS_ONLY
        elif mine.parent_trajectory_id is None:
            relation = THEIRS_ONLY
        else:
            relation = DIFFERS
        found.append(
            difference(
                CHECK_TRAJECTORIES,
                "parent_trajectory_id",
                subject,
                relation=relation,
                parent_reason=mine.parent_reason,
                parent=_parent_kind(mine.parent_trajectory_id, ours),
            )
        )
    if mine.parent_action_id != other.parent_action_id:
        both = mine.parent_action_id is not None and other.parent_action_id is not None
        found.append(
            difference(
                CHECK_TRAJECTORIES,
                "parent_action_id",
                subject,
                ours=_stated(mine.parent_action_id),
                theirs=DIFFERS if both else _stated(other.parent_action_id),
                parent_reason=mine.parent_reason,
            )
        )
    return found


def _trajectory_differences(ours: Side, theirs: Side, raw: RawIndex) -> list[Difference]:
    found: list[Difference] = []
    for trajectory_id in sorted(set(ours.trajectories) | set(theirs.trajectories)):
        mine = ours.trajectories.get(trajectory_id)
        other = theirs.trajectories.get(trajectory_id)
        if mine is not None and other is not None:
            found.extend(_link_differences(mine, other, ours))
            continue
        present = mine if mine is not None else other
        if present is None:
            continue
        found.append(
            difference(
                CHECK_TRAJECTORIES,
                "trajectory",
                trajectory_id,
                side=OURS_ONLY if mine is not None else THEIRS_ONLY,
                parent_reason=present.parent_reason,
                record=_trajectory_record(trajectory_id, raw),
            )
        )
    return found


# --------------------------------------------------------------------------- steps


def _step_keys(step: StepFact, agent: AgentSource, seen: Counter[Hashable]) -> list[Hashable]:
    """What ties ``step`` to the other side's step: its event ids, or where it starts."""
    if agent is AgentSource.CLAUDE_CODE:
        return list(dict.fromkeys(_base(event_id) for event_id in step.event_ids))
    start = (step.trajectory_id, parse_instant(step.start_time) or step.start_time)
    seen[start] += 1
    return [(*start, seen[start])]


def _placements(side: Side, agent: AgentSource) -> dict[Hashable, list[StepFact]]:
    placed: dict[Hashable, list[StepFact]] = {}
    seen: Counter[Hashable] = Counter()
    for step in side.steps:
        for key in _step_keys(step, agent, seen):
            placed.setdefault(key, []).append(step)
    return placed


def _record_of(
    key: Hashable, mine: Sequence[StepFact], others: Sequence[StepFact], raw: RawIndex
) -> str:
    """The name of the raw record a step difference sits on."""
    if raw.agent is AgentSource.CLAUDE_CODE:
        event_ids = [str(key)]
        name = raw.record_name(event_ids)
        # A record the official output holds more often than this repository's is a copy
        # when several transcript files hold it; nothing else about it explains the count.
        if len(others) > len(mine) and name != LINE_SEPARATOR and raw.copied(event_ids):
            return COPIED
        return name
    if mine:
        return raw.record_name(mine[0].event_ids, _own_calls(mine[0]))
    return raw.instant_name(others[0].start_time)


def _surplus_source(mine: Sequence[StepFact], others: Sequence[StepFact]) -> str:
    """The source of a step the side with more of them holds and the other does not."""
    larger, smaller = (mine, others) if len(mine) > len(others) else (others, mine)
    surplus = Counter(step.source for step in larger) - Counter(step.source for step in smaller)
    return next(iter(surplus), larger[0].source)


def _step_differences(
    ours: Side, theirs: Side, raw: RawIndex
) -> tuple[list[Difference], list[tuple[StepFact, StepFact]]]:
    """The step differences, and each pair of steps both sides hold in one trajectory."""
    found: list[Difference] = []
    pairs: dict[tuple[int, int], tuple[StepFact, StepFact]] = {}
    mine_by_key, others_by_key = _placements(ours, raw.agent), _placements(theirs, raw.agent)
    for key in dict.fromkeys((*mine_by_key, *others_by_key)):
        mine, others = mine_by_key.get(key, []), others_by_key.get(key, [])
        subject = str(key) if raw.agent is AgentSource.CLAUDE_CODE else ""
        record = _record_of(key, mine, others, raw)
        side = _side_of(len(mine), len(others))
        if side is not None:
            found.append(
                difference(
                    CHECK_STEPS,
                    "step",
                    subject,
                    side=side,
                    source=_surplus_source(mine, others),
                    record=record,
                )
            )
        placed_mine = sorted((step.trajectory_id, step.source) for step in mine)
        placed_others = sorted((step.trajectory_id, step.source) for step in others)
        if side is None and placed_mine != placed_others:
            homes_mine = [home for home, _source in placed_mine]
            homes_others = [home for home, _source in placed_others]
            if homes_mine == homes_others:
                found.append(
                    difference(
                        CHECK_STEPS,
                        "source",
                        subject,
                        ours=mine[0].source,
                        theirs=others[0].source,
                        record=record,
                    )
                )
            else:
                found.append(
                    difference(
                        CHECK_STEPS, "trajectory", subject, source=mine[0].source, record=record
                    )
                )
        for step in mine:
            match = next(
                (
                    other
                    for other in others
                    if (other.trajectory_id, other.source) == (step.trajectory_id, step.source)
                ),
                None,
            )
            if match is not None:
                pairs.setdefault((id(step), id(match)), (step, match))
    return found, list(pairs.values())


# --------------------------------------------------------------------------- tokens


def _token_differences(
    pairs: Sequence[tuple[StepFact, StepFact]], raw: RawIndex
) -> list[Difference]:
    found: list[Difference] = []
    for mine, other in pairs:
        subject = mine.event_ids[0] if mine.event_ids else ""
        condition = raw.condition(mine.event_ids, _own_calls(mine))
        for name in TOKEN_FIELDS:
            ours_count, theirs_count = mine.tokens.get(name, 0), other.tokens.get(name, 0)
            if ours_count != theirs_count:
                found.append(
                    difference(
                        CHECK_TOKENS,
                        name,
                        subject,
                        relation=OURS_MORE if ours_count > theirs_count else THEIRS_MORE,
                        theirs=SET if name in other.tokens else UNSET,
                        condition=condition,
                    )
                )
        if mine.cost != other.cost:
            found.append(
                difference(
                    CHECK_TOKENS,
                    "cost_usd",
                    subject,
                    ours=_stated(mine.cost),
                    theirs=_stated(other.cost),
                )
            )
        if mine.response_id != other.response_id:
            both = mine.response_id is not None and other.response_id is not None
            found.append(
                difference(
                    CHECK_TOKENS,
                    "response_id",
                    subject,
                    ours=_stated(mine.response_id),
                    theirs=DIFFERS if both else _stated(other.response_id),
                    condition=condition,
                )
            )
    return found


# --------------------------------------------------------------------------- actions


def _field_differences(mine: ActionFact, other: ActionFact) -> list[Difference]:
    found: list[Difference] = []
    subject = mine.action_id
    kind = mine.canonical or NONE
    if mine.canonical != other.canonical:
        found.append(
            difference(
                CHECK_ACTION_FIELDS,
                "canonical.type",
                subject,
                ours=kind,
                theirs=other.canonical or NONE,
            )
        )
    if mine.exit_code != other.exit_code:
        found.append(
            difference(
                CHECK_ACTION_FIELDS,
                "exit_code",
                subject,
                ours=_stated(mine.exit_code),
                theirs=_stated(other.exit_code),
                canonical=kind,
            )
        )
    if mine.approval != other.approval:
        found.append(
            difference(
                CHECK_ACTION_FIELDS,
                "approval",
                subject,
                ours=_stated(mine.approval),
                theirs=_stated(other.approval),
            )
        )
    if mine.errored != other.errored:
        found.append(
            difference(
                CHECK_ACTION_FIELDS,
                "errored",
                subject,
                ours=_flag(mine.errored),
                theirs=_flag(other.errored),
                decision=mine.decision or NONE,
                call=SCRIPT if mine.canonical == _SCRIPT_KIND else TOOL,
            )
        )
    return found


def _action_differences(ours: Side, theirs: Side, raw: RawIndex) -> list[Difference]:
    found: list[Difference] = []
    mine_by_id: dict[str, list[ActionFact]] = {}
    others_by_id: dict[str, list[ActionFact]] = {}
    for action in ours.actions():
        mine_by_id.setdefault(action.action_id, []).append(action)
    for action in theirs.actions():
        others_by_id.setdefault(action.action_id, []).append(action)
    for action_id in dict.fromkeys((*mine_by_id, *others_by_id)):
        mine, others = mine_by_id.get(action_id, []), others_by_id.get(action_id, [])
        nested = bool(mine) and mine[0].nested
        record = raw.call_name(action_id, nested=nested)
        side = _side_of(len(mine), len(others))
        if side is not None:
            found.append(difference(CHECK_ACTIONS, "action", action_id, side=side, record=record))
        if not mine or not others:
            continue
        first, other = mine[0], others[0]
        if first.name != other.name:
            theirs_name = PLACEHOLDER_NAME if other.name == PLACEHOLDER_NAME else OTHER
            found.append(
                difference(CHECK_ACTIONS, "name", action_id, theirs=theirs_name, record=record)
            )
            continue
        if side is None and first.trajectory_id != other.trajectory_id:
            found.append(difference(CHECK_ACTIONS, "trajectory", action_id, record=record))
        found.extend(_field_differences(first, other))
    return found


# --------------------------------------------------------------------------- compaction


def _compaction_keys(step: StepFact, agent: AgentSource) -> set[Hashable]:
    if agent is AgentSource.CLAUDE_CODE:
        return {(step.trajectory_id, _base(event_id)) for event_id in step.event_ids}
    return {(step.trajectory_id, parse_instant(step.start_time) or step.start_time)}


def _count_word(count: int) -> str:
    return str(count) if count <= _MANY else "many"


def _compaction_differences(ours: Side, theirs: Side, agent: AgentSource) -> list[Difference]:
    """Whether each compaction is one compaction step on both sides."""
    found: list[Difference] = []
    others = [(step, _compaction_keys(step, agent)) for step in theirs.steps if step.compaction]
    matched: set[int] = set()
    for step in ours.steps:
        if not step.compaction:
            continue
        keys = _compaction_keys(step, agent)
        same = [index for index, (_other, other_keys) in enumerate(others) if keys & other_keys]
        matched.update(same)
        if len(same) != 1:
            subject = step.event_ids[0] if step.event_ids else ""
            found.append(
                difference(
                    CHECK_COMPACTION, "steps", subject, ours="1", theirs=_count_word(len(same))
                )
            )
    for index, (other, _keys) in enumerate(others):
        if index not in matched:
            subject = other.event_ids[0] if other.event_ids else ""
            found.append(difference(CHECK_COMPACTION, "steps", subject, ours="0", theirs="1"))
    return found


def compare(ours: Side, theirs: Side, raw: RawIndex) -> list[Difference]:
    """Every difference between the two sides of one session, in check order."""
    steps, pairs = _step_differences(ours, theirs, raw)
    return [
        *_trajectory_differences(ours, theirs, raw),
        *steps,
        *_action_differences(ours, theirs, raw),
        *_token_differences(pairs, raw),
        *_compaction_differences(ours, theirs, raw.agent),
    ]


__all__ = [
    "DIFFERS",
    "NONE",
    "NO_RECORD",
    "OTHER",
    "OURS_MORE",
    "OURS_ONLY",
    "PLACEHOLDER_NAME",
    "SCRIPT",
    "SET",
    "THEIRS_MORE",
    "THEIRS_ONLY",
    "TOOL",
    "UNSET",
    "compare",
]

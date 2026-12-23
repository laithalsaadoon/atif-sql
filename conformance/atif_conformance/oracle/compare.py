# SPDX-License-Identifier: Apache-2.0

"""The differences between the two converters' outputs for one session.

:func:`compare` takes this repository's side, the official adapter's side and
the session's raw index, and returns every :class:`Difference`, each on a
field of one check (:data:`atif_conformance.oracle.classification.SIGNATURES`):

``oracle-trajectories``
    The set of trajectories by id, and for one both sides hold: its
    ``parent_reason``, its parent trajectory and the action that spawned it.
``oracle-steps``
    Which trajectory holds each step, how often, and under which ``source``;
    and for a step both sides hold, when it starts.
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

WHAT THE LOG SAYS. Where this repository's output states a value the official
output does not, the difference says whether that value is the one the
session's own records state (:mod:`atif_conformance.oracle.raw`): a token
count and a response id are ``logged`` or ``other``; the action that spawned
a subagent is ``logged`` or ``other``; an approval is ``logged`` when the
record that answers the call states a decision; ``errored`` carries what the
log says of the call's failure; a record several transcripts hold is ``copied``
only where this output keeps it in the transcript it belongs to; a call made
from inside a script is ``nested`` only when the log holds its completed item
under that script; a subagent's parent and a rollout's ``parent_reason`` read
``other-than-logged`` when the log names another. An entry accepts the word
for the logged value, so a wrong value is drift. What has no such word is
compared by presence only: a cost, an exit code, the kind of an overlay.

HOW STEPS ARE TIED TOGETHER. Both converters give a Claude Code record's
``uuid`` as its event id, so a step is compared event by event: each event id
is held by some steps on each side, each in a trajectory and under a source.
The official Codex adapter numbers its events, so a Codex step is tied by
where it starts instead: its trajectory, its ``start_time`` (the stamp of the
record that opened it), and its position among the steps of that trajectory
that start at the same instant. A step that states a ``recorded_time`` is
tied by that time, which is its record's.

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
from atif_conformance.oracle.raw import COPIED, LINE_SEPARATOR, MAIN, parse_instant
from atif_converter.domain.agents import AgentSource

if TYPE_CHECKING:
    from collections.abc import Hashable, Mapping, Sequence

    from atif_conformance.oracle.documents import ActionFact, Side, StepFact, TrajectoryFact
    from atif_conformance.oracle.raw import RawCall, RawIndex

OURS_ONLY: Final = "ours-only"
THEIRS_ONLY: Final = "theirs-only"
OURS_MORE: Final = "ours-more"
THEIRS_MORE: Final = "theirs-more"
DIFFERS: Final = "differs"
SET: Final = "set"
UNSET: Final = "unset"
NONE: Final = "none"
#: This repository's value is the one the session's own records state.
LOGGED: Final = "logged"
#: This repository's output states a value where the log states none the oracle can read.
UNREAD: Final = "unread"
#: A parent or a ``parent_reason`` of this repository's output, where the log names another.
OTHER_THAN_LOGGED: Final = "other-than-logged"
#: A record or a call several transcripts hold, kept by this repository's output in a
#: trajectory other than the one of the transcript it belongs to.
COPIED_ELSEWHERE: Final = "copied-elsewhere"
#: A subagent trajectory with no transcript, for an agent no spawn result of the log names.
UNNAMED: Final = "unnamed"
#: How this repository's ``start_time`` of a step stands to the official one.
LATER: Final = "later"
EARLIER: Final = "earlier"
#: Whether a step states its record's own time as ``recorded_time``.
KEPT: Final = "kept"
ABSENT: Final = "absent"
#: What a result's ``is_error`` says.
ERROR: Final = "error"
NO_ERROR: Final = "no-error"
#: What stands for a raw record where a difference has none to name.
NO_RECORD: Final = "-"
#: The name the consolidator gives an action that was only ever updated, never declared.
PLACEHOLDER_NAME: Final = "tool_output"
#: Where a difference names a tool: any name but the placeholder. Where it says whether a value
#: of this repository's is the one the log states: a value that is not.
OTHER: Final = "other"
#: What a call is, where a difference depends on it: a script that runs other calls, or a tool.
SCRIPT: Final = "script"
TOOL: Final = "tool"
_SCRIPT_KIND: Final = "script_exec"
_SUBAGENT_MARK: Final = "#sub-"
_BRANCH_MARK: Final = "#"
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


def _count_word(count: int) -> str:
    return str(count) if count <= _MANY else "many"


def _transcript_of(trajectory_id: str) -> str:
    """The Claude Code transcript a trajectory is written from: a subagent's id, or the main one."""
    _, mark, rest = trajectory_id.partition(_SUBAGENT_MARK)
    return rest.partition(_BRANCH_MARK)[0] if mark else MAIN


def _kept_at_home(trajectory_ids: Sequence[str], home: str | None) -> bool:
    """Whether every trajectory of ``trajectory_ids`` is the one of the transcript ``home``."""
    return home is not None and all(
        _transcript_of(trajectory_id) == home for trajectory_id in trajectory_ids
    )


# --------------------------------------------------------------------------- trajectories


def _trajectory_record(trajectory_id: str, raw: RawIndex) -> str:
    """Whether a Claude Code subagent trajectory has a transcript file behind it."""
    _, mark, agent_id = trajectory_id.partition(_SUBAGENT_MARK)
    if raw.agent is not AgentSource.CLAUDE_CODE or not mark:
        return NO_RECORD
    if agent_id in raw.transcripts:
        return "transcript"
    # A subagent with no transcript is in the log only as the agent a spawn result names.
    return "no-transcript" if agent_id in raw.spawned_by else UNNAMED


def _parent_kind(parent_id: str | None, side: Side) -> str:
    parent = side.trajectories.get(parent_id) if parent_id is not None else None
    if parent is None:
        return "absent"
    return ROOT if parent.parent_reason == ROOT else "child"


def _is_rollout(trajectory_id: str, raw: RawIndex) -> bool:
    """Whether a trajectory is a Codex rollout itself, and not a branch inside it."""
    return raw.agent is AgentSource.CODEX and _BRANCH_MARK not in trajectory_id


def _reason_word(mine: TrajectoryFact, raw: RawIndex) -> str:
    """The ``parent_reason`` this side states, unless a rollout's ``session_meta`` says another."""
    logged = raw.lineage if _is_rollout(mine.trajectory_id, raw) else None
    return mine.parent_reason if logged in {None, mine.parent_reason} else OTHER_THAN_LOGGED


def _parent_word(mine: TrajectoryFact, ours: Side, raw: RawIndex) -> str:
    """What this repository's parent trajectory is, unless the log names another."""
    stated = mine.parent_trajectory_id
    if stated is not None and raw.agent is AgentSource.CLAUDE_CODE:
        logged = raw.parents.get(_transcript_of(mine.trajectory_id))
        if logged is not None and _transcript_of(stated) != logged:
            return OTHER_THAN_LOGGED
    if stated is not None and _is_rollout(mine.trajectory_id, raw):
        logged = raw.parent_thread
        if logged is not None and stated != logged:
            return OTHER_THAN_LOGGED
    return _parent_kind(stated, ours)


def _spawn_word(mine: TrajectoryFact, raw: RawIndex) -> str:
    """Whether this repository's ``parent_action_id`` is the call the log says spawned the agent."""
    if mine.parent_action_id is None:
        return UNSET
    logged = raw.spawned_by.get(_transcript_of(mine.trajectory_id))
    return LOGGED if mine.parent_action_id == logged else OTHER


def _link_differences(
    mine: TrajectoryFact, other: TrajectoryFact, ours: Side, raw: RawIndex
) -> list[Difference]:
    found: list[Difference] = []
    subject = mine.trajectory_id
    if mine.parent_reason != other.parent_reason:
        found.append(
            difference(
                CHECK_TRAJECTORIES,
                "parent_reason",
                subject,
                ours=_reason_word(mine, raw),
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
                parent=_parent_word(mine, ours, raw),
            )
        )
    if mine.parent_action_id != other.parent_action_id:
        both = mine.parent_action_id is not None and other.parent_action_id is not None
        found.append(
            difference(
                CHECK_TRAJECTORIES,
                "parent_action_id",
                subject,
                ours=_spawn_word(mine, raw),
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
            found.extend(_link_differences(mine, other, ours, raw))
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
    stamp = step.recorded_time or step.start_time
    start = (step.trajectory_id, parse_instant(stamp) or stamp)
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
        # This repository's output keeps it once, in the transcript it belongs to.
        if len(others) > len(mine) and name != LINE_SEPARATOR and raw.copied(event_ids):
            homes = [step.trajectory_id for step in mine]
            return COPIED if _kept_at_home(homes, raw.home(event_ids[0])) else COPIED_ELSEWHERE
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
                    ours=_count_word(len(mine)),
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


def _recorded_word(step: StepFact, raw: RawIndex) -> str:
    """Whether a step states, as ``recorded_time``, the stamp of the record that opened it."""
    if step.recorded_time is None:
        return ABSENT
    opened = raw.record(step.event_ids[0]) if step.event_ids else None
    stamp = opened.instant if opened is not None else None
    return KEPT if stamp is not None and parse_instant(step.recorded_time) == stamp else OTHER


def _time_differences(
    pairs: Sequence[tuple[StepFact, StepFact]], raw: RawIndex
) -> list[Difference]:
    """Each step both sides hold whose ``start_time`` is another instant on this side."""
    found: list[Difference] = []
    for mine, other in pairs:
        ours_start, theirs_start = parse_instant(mine.start_time), parse_instant(other.start_time)
        if ours_start == theirs_start:
            continue
        if ours_start is None or theirs_start is None:
            relation = UNSET if ours_start is None else SET
        else:
            relation = LATER if ours_start > theirs_start else EARLIER
        found.append(
            difference(
                CHECK_STEPS,
                "start_time",
                mine.event_ids[0] if mine.event_ids else "",
                ours=relation,
                recorded=_recorded_word(mine, raw),
                record=raw.record_name(mine.event_ids, _own_calls(mine)),
            )
        )
    return found


# --------------------------------------------------------------------------- tokens


def _logged_count(count: int, logged: Mapping[str, int] | None, name: str) -> str:
    """Whether a token count of this repository's is the one the step's usage states."""
    if logged is None:
        return UNREAD if count else LOGGED
    return LOGGED if count == logged.get(name, 0) else OTHER


def _token_differences(
    pairs: Sequence[tuple[StepFact, StepFact]], raw: RawIndex
) -> list[Difference]:
    found: list[Difference] = []
    for mine, other in pairs:
        subject = mine.event_ids[0] if mine.event_ids else ""
        condition = raw.condition(mine.event_ids, _own_calls(mine))
        logged = raw.expected_tokens(mine.event_ids)
        for name in TOKEN_FIELDS:
            ours_count, theirs_count = mine.tokens.get(name, 0), other.tokens.get(name, 0)
            if ours_count != theirs_count:
                found.append(
                    difference(
                        CHECK_TOKENS,
                        name,
                        subject,
                        relation=OURS_MORE if ours_count > theirs_count else THEIRS_MORE,
                        ours=_logged_count(ours_count, logged, name),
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
            if mine.response_id is None:
                stated = UNSET
            else:
                known = mine.response_id in raw.response_ids(mine.event_ids)
                stated = LOGGED if known else OTHER
            found.append(
                difference(
                    CHECK_TOKENS,
                    "response_id",
                    subject,
                    ours=stated,
                    theirs=DIFFERS if both else _stated(other.response_id),
                    condition=condition,
                )
            )
    return found


# --------------------------------------------------------------------------- actions


def _error_word(call: RawCall | None) -> str:
    """What the log's first result for a call says of ``is_error``."""
    if call is None or call.errored is None:
        return UNREAD
    return ERROR if call.errored else NO_ERROR


def _field_differences(mine: ActionFact, other: ActionFact, raw: RawIndex) -> list[Difference]:
    found: list[Difference] = []
    subject = mine.action_id
    kind = mine.canonical or NONE
    call = raw.calls.get(subject)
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
        decided = LOGGED if call is not None and call.decided else OTHER
        found.append(
            difference(
                CHECK_ACTION_FIELDS,
                "approval",
                subject,
                ours=decided if mine.approval else UNSET,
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
                log=_error_word(call),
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
        record = raw.call_name(action_id, mine[0].parent_action_id if mine else None)
        if record == COPIED and mine:
            # A call several transcripts hold is one action, in the transcript it belongs to.
            call = raw.calls.get(action_id)
            homes = [action.trajectory_id for action in mine]
            if not _kept_at_home(homes, call.home if call is not None else None):
                record = COPIED_ELSEWHERE
        side = _side_of(len(mine), len(others))
        if side is not None:
            found.append(
                difference(
                    CHECK_ACTIONS,
                    "action",
                    action_id,
                    side=side,
                    ours=_count_word(len(mine)),
                    record=record,
                )
            )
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
        found.extend(_field_differences(first, other, raw))
    return found


# --------------------------------------------------------------------------- compaction


def _compaction_keys(step: StepFact, agent: AgentSource) -> set[Hashable]:
    if agent is AgentSource.CLAUDE_CODE:
        return {(step.trajectory_id, _base(event_id)) for event_id in step.event_ids}
    return {(step.trajectory_id, parse_instant(step.start_time) or step.start_time)}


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
        *_time_differences(pairs, raw),
        *_action_differences(ours, theirs, raw),
        *_token_differences(pairs, raw),
        *_compaction_differences(ours, theirs, raw.agent),
    ]


__all__ = [
    "ABSENT",
    "COPIED_ELSEWHERE",
    "DIFFERS",
    "EARLIER",
    "ERROR",
    "KEPT",
    "LATER",
    "LOGGED",
    "NONE",
    "NO_ERROR",
    "NO_RECORD",
    "OTHER",
    "OTHER_THAN_LOGGED",
    "OURS_MORE",
    "OURS_ONLY",
    "PLACEHOLDER_NAME",
    "SCRIPT",
    "SET",
    "THEIRS_MORE",
    "THEIRS_ONLY",
    "TOOL",
    "UNNAMED",
    "UNREAD",
    "UNSET",
    "compare",
]

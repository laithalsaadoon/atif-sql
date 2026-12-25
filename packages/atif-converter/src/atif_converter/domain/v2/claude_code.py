# SPDX-License-Identifier: Apache-2.0

"""A Claude Code session's raw records as the events of one ATIF v2 events document.

:func:`claude_code_events` is the whole map, a pure function: the parsed
records of a session's main transcript and of every subagent transcript,
their sidecars and the index of lifted attachments go in, and the records of
one events document come out, in the order the SDK's consolidator must read
them. Nothing here consolidates, validates or reads a file.

The session is one unit. :mod:`atif_converter.domain.v2.claude_code_lineage`
says which trajectory each transcript is and which call spawned it;
:mod:`atif_converter.domain.v2.claude_code_paths` says when a record starts a
sibling path; :mod:`atif_converter.domain.v2.claude_code_parts` maps single
values. This module walks the records.

Raw field to ATIF v2 field
--------------------------
"ours" is ``extensions["io.github.laithalsaadoon.atif-sql"]`` on the object
named.

==========================================  ==========================================================
Raw                                         ATIF v2
==========================================  ==========================================================
record ``uuid``                             ``event_id`` (a record's later events are ``<uuid>#<n>``),
                                            so ``step.event_ids`` / ``action.event_ids``; a user
                                            record's id names the step of its own content, and
                                            the results beside it are the later events
``sessionId``                               ``session_id``; the root's ``trajectory_id``
subagent transcript ``agent-<id>.jsonl``    trajectory ``<session id>#sub-<id>``,
                                            ``parent_reason: "subagent"``
sidecar ``toolUseId``, spawn result         ``parent_action_id``, ``parent_trajectory_id`` (the
``toolUseResult.agentId`` / ``runId``       trajectory that holds the call); ours ``link_source``
sidecar ``agentType``, ``description``,     trajectory ours ``agent_type``, ``description``,
``spawnDepth``, ``parentAgentId``           ``spawn_depth``, ``parent_agent_id``; ``agent_id``
``parentUuid`` / ``logicalParentUuid``      ``branch.after_event_id`` where a path is abandoned
``version``                                 ``agent.version``
``cwd``, ``gitBranch``                      ``environments[]`` (named ``env-<n>`` when a trajectory
                                            has several); ``action.environment_name``; step ours
                                            ``environment``
``timestamp``                               event ``timestamp``; step and action times
``message.id``                              ``response_id``: one step per response
``message.model``, record ``effort``        ``step.model.name``, ``step.model.reasoning_effort``
``text`` block                              ``text`` part
``thinking`` block, ``signature``           ``reasoning`` part with ``signature``
``redacted_thinking`` ``data``              ``reasoning`` part, ``signature``; part ours ``redacted``
``tool_use`` block                          ``action`` (``action_id``, ``name``, ``arguments``,
                                            ``start_time``) and an ``action`` part
any other block                             ``data`` part
``tool_result`` block                       update of its action: ``output``, ``errored``,
                                            ``end_time``
record ``permissionDecision``               ``action.approval`` (the object under approval ours);
                                            in logs without one, a refusal the harness marked
``toolUseResult``                           action ours ``tool_use_result``, ``interrupted``,
                                            ``exit_code`` (a failed ``Bash``'s first line)
inline image or document                    ``image`` / ``document`` part naming the blob; ours
                                            ``images`` on the step or action
``message.usage`` (last per response)       ``step.metrics``: ``input_tokens`` (cache read and
                                            write included), ``cache_read_tokens``,
                                            ``cache_write_tokens``, ``output_tokens``,
                                            ``reasoning_tokens``; the rest under metrics ours ``usage``
price table                                 ``metrics.cost_usd``, ``cost_source: "estimated"``;
                                            metrics ours ``price_source``
``cost-state`` ``totalCostUSD``             session ours ``reported_cost_usd`` and its source
``message.stop_reason``                     ``step.stop_reason``; step ours ``stop_reason_raw`` when
                                            the map is not one to one
``message.stop_sequence``, ``requestId``,   step ours ``stop_sequence``, ``request_id``,
``userType``                                ``user_type``
``isMeta``, ``origin``                      step ours ``is_meta``, ``origin``
``isApiErrorMessage``                       ``step.error``, ``stop_reason: "errored"``
``<synthetic>`` model                       no ``model``, no ``metrics``; step ours ``synthetic``
``system`` / ``compact_boundary`` and the   one ``system`` step with ``compaction`` (``trigger``,
``isCompactSummary`` user record            ``boundary: "replace"``, ``tokens_before``,
                                            ``tokens_after``, ``summary``)
``system`` / ``api_error``                  ``system`` step with ``error``, ``stop_reason: "errored"``
==========================================  ==========================================================

Rules a reader should know
--------------------------
*Copied history is written once.* A forked subagent's transcript repeats its
parent's records. A record whose ``uuid`` an earlier trajectory wrote, and an
assistant record whose ``message.id`` an earlier trajectory owns, is not
written again: no step, no tokens. Only a ``tool_use`` it holds that nothing
declared yet is still declared.

*Every call is one action.* The first ``tool_use`` block with an id declares
the action, in the trajectory that reads it first; a later block with that id
declares nothing. The first ``tool_result`` for an id is the action's result,
whichever transcript holds it; a later one is dropped. A result written
before its call in the same transcript waits for the call. A result whose
call is nowhere in the session is kept as an action named ``tool_output``
(ours ``orphan_result``), in an agent step of its own that counts no model
call. A call with no result is an action with no output.

*A repeated ``uuid``* is one event id: one record is written and the other is
treated as copied history. Of two ``user`` or ``assistant`` records, the one
written is the first in the order the session's steps are numbered in (the
main transcript, then each side file by its name:
:mod:`.claude_code_step_keys`), whichever trajectory is written first.

*One compaction is one step.* The boundary record opens it and the summary
record that follows is its second event, so both record ids are in the
step's ``event_ids``. Its ``start_time`` is the earlier of the two times:
Claude Code stamps the summary before the boundary it follows. A compaction
never starts a sibling path.

*A record continues from the record it names.* One that names a record
other than the last one written starts a sibling path
(:mod:`atif_converter.domain.v2.claude_code_paths`): what was written after
that record becomes a ``retry`` or ``rewind`` trajectory, unless those
records had added to the step that holds the record named: the consolidator
would leave that whole step in the sibling trajectory as a copy, with what
they added in no step of the session's own, so the record is written after
the last one and the step stays whole. Three kinds of
record are exceptions. A tool result updates its call wherever it is, and
what its record holds beside it (an interruption notice, a hook's note) is
written after it, where the stream stands. A
compaction continues the conversation it compacts. And an ``isMeta`` record,
which the harness queues while a response is still being written and which
therefore names the record that was last when it was queued: it is written
where it stands when nothing continues from it; when a later record does
continue from it, it is written just before that record, as the first event
of the path they form; and it is never, by itself, an abandoned path.

*Step times never go backward.* See
:mod:`atif_converter.domain.v2.claude_code_paths`. A step whose record is
stamped earlier than the step before it states that step's time, and keeps
its record's own under ours ``recorded_time``. A record with no readable
``timestamp`` takes the last time its transcript stated, and one before the
first dated record takes that record's time; only a session none of whose
records is dated reads the epoch.

*Session numbers and keys.* Every step the session has when it is read as one
transcript states its number there (ours ``session_step_id``) and, where it
is not the step's first event id, the record the step is keyed by (ours
``primary_uuid``): :mod:`atif_converter.domain.v2.claude_code_step_keys`. A
step that reading does not have (an API error, a compaction boundary with no
summary, a result that names neither a call nor a tool) states neither.

*Status* is stated for each trajectory from its last records: ``completed``
when the last response ended its turn, ``cancelled`` after an interruption
notice (or a subagent the user stopped), ``failed`` after an API error, a
refusal or a response cut at the token limit, else ``running``.

*An assistant record with no ``message.id``* has no ``response_id``; the
consolidator makes one step of such records that follow each other, and the
text of each starts a new paragraph. The step keeps the number and the key
of the first of them.

Still not carried: a tool result's raw ``is_error`` when it is absent (it
reads ``false``), and ``toolUseResult`` of a record that answers several
calls (it cannot say which).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from atif_converter.domain.blobs import BlobIndex
from atif_converter.domain.session_events import claude_reported_cost
from atif_converter.domain.v2 import (
    ACTION_EXIT_CODE,
    ACTION_INTERRUPTED,
    AGENT_CLAUDE_CODE,
    EXTENSION_NAMESPACE,
    IMAGES,
    MEMBER_RECORDED_TIME,
    STEP_IS_META,
    STEP_ORIGIN,
    STEP_PRIMARY_UUID,
    STEP_SESSION_STEP_ID,
    TRAJECTORY_AGENT_ID,
    TRAJECTORY_LINK_SOURCE,
)
from atif_converter.domain.v2.claude_code_lineage import (
    SPAWN_TOOLS,
    Record,
    SessionPlan,
    Transcript,
    Unit,
    plan_session,
)
from atif_converter.domain.v2.claude_code_parts import (
    INTERRUPT_MARKERS,
    SYNTHETIC_MODEL,
    V1_NAMESPACE,
    Part,
    api_error_of,
    approval_of,
    assistant_part,
    compaction_of,
    epoch,
    exit_code_of,
    image_entries,
    instant_of,
    mapping_of,
    metrics_of,
    model_of,
    ours,
    result_parts,
    stop_reason_of,
    text_of,
    tool_arguments,
    unmapped_effort,
    user_parts,
    user_rejection_of,
    user_text,
)
from atif_converter.domain.v2.claude_code_paths import Instant, Placement, TrajectoryPath
from atif_converter.domain.v2.claude_code_step_keys import (
    StepKey,
    StepKeys,
    claude_code_step_keys,
    flat_side_name,
    response_id_of,
)
from atif_converter.domain.v2.events import (
    REASON_SUBAGENT,
    SOURCE_AGENT,
    SOURCE_SYSTEM,
    SOURCE_USER,
    action_event,
    meta_record,
    session_event,
    step_event,
    sub_event_id,
    trajectory_event,
    without_none,
)

#: Why a raw record is in no step (:attr:`Emission.unplaced`), and why a block was not written.
COPIED_HISTORY: Final = "copied_history"
REPEATED_UUID: Final = "repeated_uuid"
EMPTY_RECORD: Final = "empty_record"
NO_MESSAGE: Final = "no_message"
DUPLICATE_TOOL_USE: Final = "duplicate_tool_use"
DUPLICATE_TOOL_RESULT: Final = "duplicate_tool_result"
TOOL_BLOCK_WITHOUT_ID: Final = "tool_block_without_id"

#: The name of an action known only by its result.
ORPHAN_ACTION_NAME: Final = "tool_output"
_UNNAMED_TOOL: Final = "unknown_tool"

_STATUS_BY_STOP_REASON: Final[Mapping[str, str]] = {
    "completed": "completed",
    "refused": "failed",
    "max_tokens": "failed",
    "errored": "failed",
    "context_limit": "context_limit",
}


@dataclass(frozen=True, slots=True)
class ClaudeCodeSession:
    """One session as read: its transcripts, sidecars and lifted attachments.

    The records are the ones
    :func:`~atif_converter.domain.blobs.extract_claude_code_blobs` rewrote, and
    ``blobs`` is the index that pass returned.
    """

    main: Transcript
    side: Sequence[Transcript] = ()
    #: Subagent id -> its parsed ``agent-<id>.meta.json``.
    sidecars: Mapping[str, Any] = field(default_factory=dict[str, Any])
    blobs: BlobIndex = field(default_factory=BlobIndex)


@dataclass(frozen=True, slots=True)
class Emission:
    """The events of one session, and what the map left out."""

    session_id: str
    #: The records of the events document, ``meta`` first.
    events: list[dict[str, Any]]
    #: The time of the last record that states one: the document's ``create_time``.
    last_timestamp: str | None
    #: Whether any step or action was written.
    has_steps: bool
    #: Raw record ``uuid`` -> why the record is in no step.
    unplaced: Mapping[str, str]
    #: How many records and blocks were not written, by reason.
    skipped: Mapping[str, int]
    #: Event id -> the session number and primary record of the step its record
    #: is of, for an event of a numbered record whose id names one such record.
    step_keys: Mapping[str, StepKey] = field(default_factory=dict[str, StepKey])


@dataclass(slots=True)
class _Walk:
    """The state of one trajectory while its transcript is read."""

    unit: Unit
    path: TrajectoryPath = field(default_factory=TrajectoryPath)
    #: The event ids written to this trajectory, and the record ``uuid`` values first read in it.
    used: set[str] = field(default_factory=set[str])
    own: set[str] = field(default_factory=set[str])
    #: Record ``uuid`` -> (the ``uuid`` it continues from, its last event here).
    links: dict[str, tuple[str | None, str | None]] = field(
        default_factory=dict[str, tuple[str | None, str | None]]
    )
    #: The last time a record of this transcript stated, and the time of a
    #: record before the first that states one: the first stated time.
    clock: Instant | None = None
    start: Instant | None = None
    #: ``message.id`` -> the last ``usage`` the transcript has for it.
    usage: dict[str, Any] = field(default_factory=dict[str, Any])
    #: The responses whose metrics were written.
    metered: set[str] = field(default_factory=set[str])
    #: ``message.id`` -> the members written under ours on its step so far.
    members: dict[str, dict[str, Any]] = field(default_factory=dict[str, dict[str, Any]])
    #: ``message.id`` -> whether the last part written for it is text.
    text_tail: dict[str, bool] = field(default_factory=dict[str, bool])
    #: ``(cwd, gitBranch)`` -> the environment's name (``None`` when it is the only one).
    environments: dict[tuple[str | None, str | None], str | None] = field(
        default_factory=dict[tuple[str | None, str | None], str | None]
    )
    #: The ``tool_use`` ids this transcript declares, for a result that precedes its call.
    declares: set[str] = field(default_factory=set[str])
    waiting: dict[str, list[tuple[Record, Record, Instant, bool]]] = field(
        default_factory=dict[str, list[tuple[Record, Record, Instant, bool]]]
    )
    #: The ``isMeta`` records a later record continues from, and the ones held
    #: back until that record is read: ``uuid`` -> what its step needs.
    continued: set[str] = field(default_factory=set[str])
    held: dict[str, tuple[int, Record, Instant]] = field(
        default_factory=dict[str, tuple[int, Record, Instant]]
    )
    #: Compaction boundary index -> its summary's index; and the summaries already written.
    summaries: dict[int, int] = field(default_factory=dict[int, int])
    done: set[int] = field(default_factory=set[int])
    #: Whether the last agent step written has no stop reason of its own.
    agent_open: bool = False
    #: The last event of an assistant record with no ``message.id`` that ended in text,
    #: while it is still the last event written, and the members its step states.
    loose_text: str | None = None
    loose_members: dict[str, Any] = field(default_factory=dict[str, Any])
    #: The step keys of the record that opened the step ``loose_members`` are of.
    loose_key: StepKey | None = None
    status: str | None = None

    @property
    def trajectory_id(self) -> str:
        return self.unit.trajectory_id


def _is_boundary(record: Record) -> bool:
    return (record.get("type"), record.get("subtype")) == ("system", "compact_boundary")


def _is_summary(record: Record) -> bool:
    return record.get("isCompactSummary") is True and bool(record.get("type") == "user")


def _pair_compactions(records: Sequence[Record]) -> dict[int, int]:
    """Each boundary's index -> the index of the summary record that follows it.

    The summary is the next record that makes a step; attachments and other
    bookkeeping records may sit between the two.
    """
    pairs: dict[int, int] = {}
    boundary: int | None = None
    for index, record in enumerate(records):
        if _is_boundary(record):
            boundary = index
        elif _is_summary(record):
            if boundary is not None:
                pairs[boundary] = index
            boundary = None
        elif text_of(record.get("type")) in {"user", "assistant"}:
            boundary = None
    return pairs


def _environment_key(record: Record) -> tuple[str | None, str | None] | None:
    cwd = text_of(record.get("cwd"))
    return None if cwd is None else (cwd, text_of(record.get("gitBranch")))


def _makes_step(record: Record) -> bool:
    """Whether a record can start a path: an assistant record, a prompt, an API error."""
    kind = record.get("type")
    if kind == "assistant":
        return True
    if kind == "system":
        return bool(record.get("subtype") == "api_error")
    message = record.get("message")
    content = message.get("content") if kind == "user" and isinstance(message, dict) else None
    if isinstance(content, list):
        return any(
            not (isinstance(block, dict) and block.get("type") == "tool_result")
            for block in content
        )
    return isinstance(content, str)


def _continued_meta(records: Sequence[Record]) -> set[str]:
    """The ``uuid`` of every ``isMeta`` user record a later step-making record continues from.

    "Continues from" looks through the records between them that write no
    event (attachments and other bookkeeping).
    """
    parents: dict[str, object] = {}
    #: The records that write events: ``uuid`` -> whether it is an ``isMeta`` user record.
    writers: dict[str, bool] = {}
    continued: set[str] = set()
    for record in records:
        if _makes_step(record) and not _is_summary(record):
            parent = record.get("logicalParentUuid") or record.get("parentUuid")
            visited: set[str] = set()
            while isinstance(parent, str) and parent in parents and parent not in visited:
                visited.add(parent)
                if parent in writers:
                    if writers[parent]:
                        continued.add(parent)
                    break
                parent = parents[parent]
        uuid = text_of(record.get("uuid"))
        if uuid is None or uuid in parents:
            continue
        parents[uuid] = record.get("logicalParentUuid") or record.get("parentUuid")
        kind = text_of(record.get("type"))
        if kind in {"user", "assistant"} or _is_boundary(record) or _makes_step(record):
            writers[uuid] = kind == "user" and record.get("isMeta") is True
    return continued


def _prepare(unit: Unit) -> _Walk:
    """One pass over a transcript for what a record's event needs from later records."""
    walk = _Walk(
        unit=unit,
        summaries=_pair_compactions(unit.records),
        continued=_continued_meta(unit.records),
    )
    keys: list[tuple[str | None, str | None]] = []
    for record in unit.records:
        key = _environment_key(record)
        if key is not None and key not in keys:
            keys.append(key)
        message = record.get("message")
        if record.get("type") != "assistant" or not isinstance(message, dict):
            continue
        message_id = response_id_of(message)
        if message_id is not None and message.get("usage") is not None:
            walk.usage[message_id] = message["usage"]
        content = message.get("content")
        for block in content if isinstance(content, list) else ():
            call_id = text_of(block.get("id")) if isinstance(block, dict) else None
            if call_id is not None and block.get("type") == "tool_use":
                walk.declares.add(call_id)
    several = len(keys) > 1
    walk.environments = {
        key: f"env-{number}" if several else None for number, key in enumerate(keys, start=1)
    }
    return walk


def _first_text(records: Iterable[Record], key: str) -> str | None:
    for record in records:
        value = text_of(record.get(key))
        if value is not None:
            return value
    return None


def _first_model(records: Iterable[Record]) -> str | None:
    for record in records:
        message = record.get("message")
        name = text_of(message.get("model")) if isinstance(message, dict) else None
        if name is not None and name != SYNTHETIC_MODEL and record.get("type") == "assistant":
            return name
    return None


def _first_instant(records: Iterable[Record]) -> Instant | None:
    for record in records:
        when = instant_of(record.get("timestamp"))
        if when is not None:
            return when
    return None


def _environment_list(walk: _Walk) -> list[dict[str, Any]]:
    return [
        without_none(
            {
                "name": name,
                "cwd": cwd,
                "vcs": {"system": "git", "branch": branch} if branch else None,
            }
        )
        for (cwd, branch), name in walk.environments.items()
    ]


class _Emitter:
    """Writes a session's events, one trajectory after its parent."""

    def __init__(
        self,
        plan: SessionPlan,
        blobs: BlobIndex,
        keys: StepKeys,
        linear_after: frozenset[str] = frozenset(),
    ) -> None:
        self._plan = plan
        self._blobs = blobs
        #: The events no trajectory branches after (:func:`claude_code_events`).
        self._linear_after = linear_after
        #: Each step's number and primary record across the session.
        self._keys = keys
        self._session_id = plan.session_id
        self.events: list[dict[str, Any]] = [meta_record()]
        self.unplaced: dict[str, str] = {}
        self.skipped: dict[str, int] = {}
        #: Event id -> the step keys of its record; ``None`` where two trajectories use
        #: the id for records of different steps.
        self.event_keys: dict[str, StepKey | None] = {}
        self.has_steps = False
        self.last: Instant | None = None
        #: Every record ``uuid`` read so far, and the trajectory that owns each ``message.id``.
        self._seen: set[str] = set()
        self._responses: dict[str, str] = {}
        #: ``tool_use`` id -> the walk that declared it, its tool's name and its start.
        self._calls: dict[str, _Walk] = {}
        self._names: dict[str, str] = {}
        self._starts: dict[str, Instant] = {}
        self._answered: set[str] = set()

    # ------------------------------------------------------------------ bookkeeping

    def _skip(self, uuid: str | None, reason: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1
        if uuid is not None:
            self.unplaced.setdefault(uuid, reason)

    def _count(self, reason: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1

    def _when(self, walk: _Walk, record: Record) -> Instant:
        """The record's time; without one, the last its transcript stated, or the first it will."""
        when = instant_of(record.get("timestamp")) or walk.clock or walk.start or epoch()
        walk.clock = when
        if self.last is None or when.moment > self.last.moment:
            self.last = when
        return when

    def _copy_reason(
        self,
        walk: _Walk,
        uuid: str | None,
        message_id: str | None,
        record: Record | None = None,
    ) -> str | None:
        """Why this record is copied history, or ``None`` when it is this trajectory's own.

        Which of two ``user`` or ``assistant`` records with one ``uuid`` is
        the copy is decided where the steps are numbered
        (:mod:`.claude_code_step_keys`): the session's numbered list reads
        the ``uuid`` from one of them, whichever trajectory is written
        first, and the other is the copy. A record of any other type is a
        copy when its ``uuid`` was read before it.
        """
        repeats = None
        if uuid is not None and record is not None:
            repeats = self._keys.repeats(uuid, record)
        repeated = uuid is not None and (uuid in self._seen if repeats is None else repeats)
        if uuid is not None:
            self._seen.add(uuid)
        owner = None
        if message_id is not None:
            owner = self._responses.setdefault(message_id, walk.trajectory_id)
        if repeated:
            return REPEATED_UUID if uuid in walk.own else COPIED_HISTORY
        if uuid is not None:
            walk.own.add(uuid)
        if owner is not None and owner != walk.trajectory_id:
            return COPIED_HISTORY
        return None

    def _unnamed(self, walk: _Walk, index: int) -> str:
        """The event id of a record with no ``uuid``: its place in its transcript.

        A subagent's names its trajectory too, so that no two records of
        the session share one: the step keys are looked up by event id.
        """
        return f"{walk.trajectory_id.removeprefix(self._session_id)}#{index}"

    @staticmethod
    def _event_id(walk: _Walk, base: str, ordinal: int) -> str:
        """The ``ordinal``-th event id of a record (from 0), unique in the walk's trajectory."""
        event_id = base if ordinal == 0 else sub_event_id(base, ordinal)
        while event_id in walk.used:
            event_id = f"{event_id}~"
        walk.used.add(event_id)
        return event_id

    def _continues(self, walk: _Walk, record: Record) -> str | None:
        """The last event of the record this one continues from, through records that wrote none.

        A held ``isMeta`` record on the way is written first: this record is
        the one that continues from it.
        """
        parent = record.get("logicalParentUuid") or record.get("parentUuid")
        visited: set[str] = set()
        while isinstance(parent, str) and parent in walk.links and parent not in visited:
            visited.add(parent)
            if parent in walk.held:
                self._release(walk, parent, linear=False)
            grandparent, event = walk.links[parent]
            if event is not None:
                return event
            parent = grandparent
        return None

    @staticmethod
    def _note(walk: _Walk, record: Record) -> None:
        uuid = text_of(record.get("uuid"))
        if uuid is not None and uuid not in walk.links:
            parent = record.get("logicalParentUuid") or record.get("parentUuid")
            walk.links[uuid] = (parent if isinstance(parent, str) else None, None)

    @staticmethod
    def _wrote(walk: _Walk, uuid: str | None, event_id: str) -> None:
        if uuid is not None:
            parent = walk.links.get(uuid, (None, None))[0]
            walk.links[uuid] = (parent, event_id)

    def _ids(self, walk: _Walk) -> dict[str, Any]:
        return {"session_id": self._session_id, "trajectory_id": walk.trajectory_id}

    @staticmethod
    def _recorded(placement: Placement, when: Instant) -> dict[str, Any]:
        """The member that keeps a record's own time where its step states a later one."""
        return {MEMBER_RECORDED_TIME: when.text} if placement.stated is not None else {}

    @staticmethod
    def _add_members(step: dict[str, Any], members: Mapping[str, Any]) -> None:
        """Add ``members`` to what a step payload states under ours."""
        if members:
            extensions: dict[str, Any] = step.get("extensions") or {}
            extensions[EXTENSION_NAMESPACE] = {**extensions.get(EXTENSION_NAMESPACE, {}), **members}
            step["extensions"] = extensions

    def _key_members(self, key: StepKey | None, event_id: str) -> dict[str, Any]:
        """The members that state a step's session number and primary record on its first event.

        The primary record is stated only where it is not the event's own id.
        The key is noted for the event: the consolidator can put the event in
        a step whose last event states no number, and that step takes its
        number from its events
        (:func:`~atif_converter.application.v2_conversion.build_documents`).
        """
        if key is None:
            return {}
        known = self.event_keys.setdefault(event_id, key)
        if known != key:
            self.event_keys[event_id] = None
        primary = key.primary if key.primary != event_id else None
        return without_none({STEP_SESSION_STEP_ID: key.number, STEP_PRIMARY_UUID: primary})

    # ------------------------------------------------------------------ trajectories

    def open_session(self, records: Iterable[tuple[Record, str]], when: Instant) -> None:
        """Write the session's reported cost, when Claude Code recorded one."""
        reported = claude_reported_cost(records)
        extensions = ours(reported)
        if extensions is not None:
            self.events.append(
                session_event(
                    session_id=self._session_id,
                    event_id="#session",
                    timestamp=when.text,
                    patch={"extensions": extensions},
                )
            )

    def _lineage(self, unit: Unit) -> dict[str, Any]:
        """The trajectory patch members that tie a subagent to its spawning call."""
        owner = self._calls.get(unit.link_id) if unit.link_id is not None else None
        resolved = owner is not None and owner.unit is not unit
        parent = owner.trajectory_id if owner is not None and resolved else None
        if parent is None and unit.parent is not None:
            parent = unit.parent.trajectory_id
        sidecar = unit.sidecar
        return {
            "parent_trajectory_id": parent,
            "parent_reason": REASON_SUBAGENT,
            "parent_action_id": unit.link_id if resolved else None,
            "extensions": ours(
                {
                    TRAJECTORY_AGENT_ID: unit.agent_id,
                    TRAJECTORY_LINK_SOURCE: unit.link_source,
                    "agent_type": text_of(sidecar.get("agentType")),
                    "description": text_of(sidecar.get("description")),
                    "spawn_depth": sidecar.get("spawnDepth"),
                    "parent_agent_id": text_of(sidecar.get("parentAgentId")),
                    "spawn_tool_use_id": None if resolved else unit.link_id,
                }
            ),
        }

    def _open(self, walk: _Walk, start: Instant) -> None:
        unit = walk.unit
        model = _first_model(unit.records)
        patch: dict[str, Any] = {
            "agent": without_none(
                {
                    "name": AGENT_CLAUDE_CODE,
                    "version": _first_text(unit.records, "version"),
                    "model": {"name": model} if model is not None else None,
                }
            ),
            "environments": _environment_list(walk),
        }
        if not unit.is_root:
            patch.update(self._lineage(unit))
        self.events.append(
            trajectory_event(
                **self._ids(walk),
                event_id=self._event_id(walk, "#init", 0),
                timestamp=start.text,
                patch=patch,
            )
        )

    def _close(self, walk: _Walk) -> None:
        status = walk.status
        if walk.unit.sidecar.get("stoppedByUser") is True:
            status = "cancelled"
        if status is None or walk.clock is None:
            return
        self.events.append(
            trajectory_event(
                **self._ids(walk),
                event_id=self._event_id(walk, "#end", 0),
                timestamp=walk.clock.text,
                patch={"status": status},
            )
        )

    def write_unit(self, unit: Unit, fallback: Instant) -> None:
        """Write one trajectory: its header, an event per thing its records say, its status."""
        walk = _prepare(unit)
        walk.path = TrajectoryPath(linear_after=self._linear_after)
        walk.start = _first_instant(unit.records) or fallback
        self._open(walk, walk.start)
        for index, record in enumerate(unit.records):
            self._note(walk, record)
            kind = record.get("type")
            if kind == "assistant":
                self._assistant(walk, index, record)
            elif kind == "user":
                self._user(walk, index, record)
            elif kind == "system":
                self._system(walk, index, record)
        for uuid in list(walk.held):
            self._release(walk, uuid, linear=True)
        pending = [early for waiting in walk.waiting.values() for early in waiting]
        walk.waiting, walk.declares = {}, set()
        for block, record, when, single in pending:
            self._result(walk, block, record, when, ordinal=0, single=single)
        self._close(walk)

    # ------------------------------------------------------------------ assistant records

    def _spawn_overlay(self, call_id: str, name: str, block: Record) -> dict[str, Any] | None:
        """The canonical overlay of a call that started a subagent: it names the child trajectory."""
        children = self._plan.children_by_call.get(call_id)
        if not children or name not in SPAWN_TOOLS:
            return None
        arguments = mapping_of(block.get("input")) or {}
        subagent = without_none(
            {
                "trajectory_id": children[0],
                "agent_name": text_of(arguments.get("subagent_type")),
                "prompt": text_of(arguments.get("prompt")),
            }
        )
        return {"type": "subagent", "subagent": subagent}

    def _declare(
        self, walk: _Walk, block: Record, record: Record, when: Instant
    ) -> dict[str, Any] | None:
        """The action a ``tool_use`` block declares, or ``None`` when it declares none."""
        call_id = text_of(block.get("id")) or text_of(block.get("tool_use_id"))
        if call_id is None:
            self._count(TOOL_BLOCK_WITHOUT_ID)
            return None
        if call_id in self._calls:
            self._count(DUPLICATE_TOOL_USE)
            return None
        name = text_of(block.get("name")) or _UNNAMED_TOOL
        self._calls[call_id] = walk
        self._names[call_id] = name
        self._starts[call_id] = when
        key = _environment_key(record)
        return without_none(
            {
                "action_id": call_id,
                "type": "tool",
                "name": name,
                "environment_name": walk.environments.get(key) if key is not None else None,
                "arguments": tool_arguments(block),
                "canonical": self._spawn_overlay(call_id, name, block),
                "start_time": when.text,
            }
        )

    @staticmethod
    def _joins_loose_step(walk: _Walk) -> bool:
        """Whether an assistant record with no ``message.id`` joins the step of the one before it.

        The consolidator adds an agent event with no response id to the agent
        step it is building, when that step has no stop reason yet.
        """
        return walk.loose_text is not None and walk.loose_text == walk.path.head and walk.agent_open

    def _add_part(self, walk: _Walk, message_id: str | None, parts: list[Part], part: Part) -> None:
        """Add a part of a response; text after text starts a new paragraph."""
        is_text = part.get("type") == "text" and "extensions" not in part
        if is_text:
            if parts and parts[-1].get("type") == "text":
                parts[-1]["text"] = f"{parts[-1]['text']}\n\n{part['text']}"
                return
            after_text = (
                walk.text_tail.get(message_id)
                if message_id is not None
                else self._joins_loose_step(walk)
            )
            if not parts and after_text:
                part = {**part, "text": f"\n\n{part['text']}"}
        parts.append(part)

    def _response_members(
        self, walk: _Walk, record: Record, message: Record, raw_stop: str | None
    ) -> dict[str, Any]:
        """What the response's step keeps under ours, added to what its earlier records gave.

        The consolidator replaces a namespace's members with each event's, so
        every event of a response carries everything the response has so far.
        """
        message_id = response_id_of(message)
        members = walk.members.setdefault(message_id, {}) if message_id is not None else {}
        key = _environment_key(record)
        fresh = {
            "request_id": text_of(record.get("requestId")),
            "user_type": record.get("userType") if record.get("userType") != "external" else None,
            "stop_sequence": message.get("stop_sequence"),
            "stop_reason_raw": raw_stop,
            "environment": walk.environments.get(key) if key is not None else None,
            "effort": unmapped_effort(record),
            "synthetic": True if message.get("model") == SYNTHETIC_MODEL else None,
            "api_error": text_of(record.get("error")) or text_of(record.get("apiError")),
        }
        members.update(without_none(fresh))
        return members

    def _assistant(self, walk: _Walk, index: int, record: Record) -> None:
        uuid = text_of(record.get("uuid"))
        message = mapping_of(record.get("message"))
        if message is None:
            self._skip(uuid, NO_MESSAGE)
            return
        when = self._when(walk, record)
        message_id = response_id_of(message)
        copied = self._copy_reason(walk, uuid, message_id, record)
        joins = message_id is None and self._joins_loose_step(walk)
        content = message.get("content")
        blocks: list[Any] = content if isinstance(content, list) else [content]
        parts: list[Part] = []
        actions: list[dict[str, Any]] = []
        for block in blocks:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                action = self._declare(walk, block, record, when)
                if action is not None:
                    actions.append(action)
                    parts.append({"type": "action", "action_id": action["action_id"]})
            elif copied is None:
                part = assistant_part(block)
                if part is not None:
                    self._add_part(walk, message_id, parts, part)
        step = self._agent_step(walk, record, message, parts, actions, own=copied is None)
        if step is None:
            self._skip(uuid, copied or EMPTY_RECORD)
            return
        base = uuid or self._unnamed(walk, index)
        event_id = self._event_id(walk, base if copied is None else f"{base}#copy", 0)
        placement = walk.path.place_step(
            event_id, parent=self._continues(walk, record), when=when, response=message_id
        )
        walk.path.declare(event_id, [action["action_id"] for action in actions])
        step["start_time"] = step["end_time"] = placement.stated_time
        if copied is None:
            # Kept with the response's members, so its later events state them again.
            if message_id is not None:
                kept = walk.members.get(message_id, {})
                key = self._keys.of_response(message_id, record)
            else:
                # A record that joins the step before it states that step's keys again.
                kept = walk.loose_members if joins else {}
                walk.loose_members = kept
                if not joins:
                    walk.loose_key = self._keys.of_response(None, record)
                key = walk.loose_key
            fresh = self._recorded(placement, when) if MEMBER_RECORDED_TIME not in kept else {}
            # Every event of the step notes its keys, whichever of them states them.
            stated = self._key_members(key, event_id)
            if STEP_SESSION_STEP_ID not in kept:
                fresh.update(stated)
            kept.update(fresh)
            self._add_members(step, fresh if message_id is not None else kept)
        else:
            # A copy holds only the calls no other record of the session declares, and is the
            # one step that holds them: it states its response's number, as a part of that
            # step, where the numbered list has the response.
            self._add_members(
                step, self._key_members(self._keys.of_response(message_id, record), event_id)
            )
        self.events.append(
            step_event(
                **self._ids(walk),
                event_id=event_id,
                timestamp=when.text,
                step=step,
                response_id=message_id,
                branch_after=placement.branch_after,
            )
        )
        self.has_steps = True
        self._wrote(walk, uuid, event_id)
        if message_id is not None and parts:
            walk.text_tail[message_id] = parts[-1].get("type") == "text"
        ends_in_text = bool(parts) and parts[-1].get("type") == "text" and copied is None
        walk.loose_text = event_id if message_id is None and ends_in_text else None
        for action in actions:
            for block, source, at, single in walk.waiting.pop(action["action_id"], ()):
                self._result(walk, block, source, at, ordinal=0, single=single)

    def _agent_step(
        self,
        walk: _Walk,
        record: Record,
        message: Record,
        parts: list[Part],
        actions: list[dict[str, Any]],
        *,
        own: bool,
    ) -> dict[str, Any] | None:
        """The step payload of one assistant record, or ``None`` when it has nothing to say."""
        if not own:
            if not actions:
                return None
            return {"source": SOURCE_AGENT, "content": parts, "actions": actions}
        message_id = response_id_of(message)
        synthetic = message.get("model") == SYNTHETIC_MODEL
        api_error = record.get("isApiErrorMessage") is True
        stop, raw_stop = stop_reason_of(message, api_error=api_error)
        model = model_of(record, message)
        metrics = None
        if not synthetic and (message_id is None or message_id not in walk.metered):
            usage = walk.usage.get(message_id) if message_id is not None else None
            usage = message.get("usage") if usage is None else usage
            metrics = metrics_of(usage, model["name"] if model is not None else None)
            if message_id is not None:
                walk.metered.add(message_id)
            elif metrics is not None:
                # The consolidator can add this record to the step of the record before it,
                # and a count this one leaves unsaid would stay beside its output count.
                metrics.setdefault("reasoning_tokens", 0)
        if not (parts or actions or metrics or stop):
            return None
        extensions = ours(self._response_members(walk, record, message, raw_stop)) or {}
        if synthetic:
            extensions[V1_NAMESPACE] = {"llm_call_count": 0}
        error = None
        if api_error:
            error = without_none({"message": user_text(parts) or None})
        walk.agent_open = stop is None
        if synthetic and api_error:
            walk.status = "failed"
        elif not synthetic:
            walk.status = _STATUS_BY_STOP_REASON.get(stop or "", "running")
        return {
            "source": SOURCE_AGENT,
            "model": model,
            "content": parts,
            "actions": actions,
            "error": error,
            "stop_reason": stop,
            "metrics": metrics,
            "extensions": extensions,
        }

    # ------------------------------------------------------------------ user records

    def _result(
        self,
        walk: _Walk,
        block: Record,
        record: Record,
        when: Instant,
        *,
        ordinal: int,
        single: bool,
    ) -> bool:
        """Write one ``tool_result`` block; whether an event of ``walk``'s trajectory holds it.

        A result that is dropped names its record in :attr:`unplaced`, unless
        the record wrote something else.
        """
        call_id = text_of(block.get("tool_use_id"))
        uuid = text_of(record.get("uuid"))
        if call_id is None or call_id in self._answered:
            reason = TOOL_BLOCK_WITHOUT_ID if call_id is None else DUPLICATE_TOOL_RESULT
            self._count(reason)
            if uuid is not None and walk.links.get(uuid, (None, None))[1] is None:
                self.unplaced.setdefault(uuid, reason)
            return False
        owner = self._calls.get(call_id)
        if owner is None and call_id in walk.declares:
            walk.waiting.setdefault(call_id, []).append((block, record, when, single))
            return False
        self._answered.add(call_id)
        result = record.get("toolUseResult") if single else None
        refs = self._blobs.by_tool_call_id.get(call_id, ())
        start = self._starts.get(call_id)
        end = when if start is None or when.moment >= start.moment else start
        interrupted = result.get("interrupted") if isinstance(result, dict) else None
        approval = None
        if single:
            approval = approval_of(record.get("permissionDecision")) or user_rejection_of(
                block, result
            )
        members = {
            "tool_use_result": result if isinstance(result, dict) else None,
            ACTION_INTERRUPTED: interrupted if isinstance(interrupted, bool) else None,
            ACTION_EXIT_CODE: exit_code_of(self._names.get(call_id), block, result),
            IMAGES: image_entries(refs),
            "orphan_result": True if owner is None else None,
        }
        action = without_none(
            {
                "action_id": call_id,
                "type": "tool" if owner is None else None,
                "name": None
                if owner is not None
                else text_of(block.get("name")) or ORPHAN_ACTION_NAME,
                "approval": approval,
                "output": result_parts(block.get("content"), refs),
                "end_time": end.text,
                "extensions": ours(members),
            }
        )
        action["errored"] = block.get("is_error") is True
        target = owner or walk
        event_id = self._event_id(target, uuid or f"#result-{call_id}", ordinal)
        if owner is None:
            self._orphan(walk, event_id, action, when, record)
        else:
            owner.path.place_result(event_id, call_id)
            self.events.append(
                action_event(
                    **self._ids(owner), event_id=event_id, timestamp=when.text, action=action
                )
            )
        self.has_steps = True
        if uuid is not None:
            self.unplaced.pop(uuid, None)
        if target is not walk:
            return False
        self._wrote(walk, uuid, event_id)
        return True

    def _orphan(
        self, walk: _Walk, event_id: str, action: dict[str, Any], when: Instant, record: Record
    ) -> None:
        """Write a result whose call is not in the session as an agent step holding one action."""
        call_id = str(action["action_id"])
        self._calls[call_id] = walk
        self._names[call_id] = str(action["name"])
        placement = walk.path.place_step(event_id, parent=None, when=when)
        walk.path.declare(event_id, [call_id])
        members = {
            **self._key_members(self._keys.of_orphan(record, call_id), event_id),
            **self._recorded(placement, when),
        }
        step = {
            "source": SOURCE_AGENT,
            "start_time": placement.stated_time,
            "end_time": placement.stated_time,
            "content": [{"type": "action", "action_id": call_id}],
            "actions": [action],
            # No model call is behind this step: the log holds a result and not the response
            # that asked for it.
            "extensions": {**(ours(members) or {}), V1_NAMESPACE: {"llm_call_count": 0}},
        }
        self.events.append(
            step_event(**self._ids(walk), event_id=event_id, timestamp=when.text, step=step)
        )

    def _user(self, walk: _Walk, index: int, record: Record) -> None:
        uuid = text_of(record.get("uuid"))
        message = mapping_of(record.get("message"))
        if message is None:
            self._skip(uuid, NO_MESSAGE)
            return
        if index in walk.done:
            return
        when = self._when(walk, record)
        copied = self._copy_reason(walk, uuid, None, record)
        if _is_summary(record) and copied is None:
            self._compaction(walk, index, None, record)
        elif _is_summary(record):
            self._skip(uuid, copied or COPIED_HISTORY)
        else:
            self._user_content(walk, index, record, message, when, copied)

    def _user_content(
        self,
        walk: _Walk,
        index: int,
        record: Record,
        message: Record,
        when: Instant,
        copied: str | None,
    ) -> None:
        """Write a user record's tool results, then the step of what else it holds."""
        uuid = text_of(record.get("uuid"))
        content = message.get("content")
        results = [
            block
            for block in (content if isinstance(content, list) else ())
            if isinstance(block, dict) and block.get("type") == "tool_result"
        ]
        refs = self._blobs.by_record_key.get(uuid, ()) if uuid is not None else ()
        own = copied is None and bool(user_parts(content, refs))
        # The record's id names the step of its own content, when it has any;
        # its results then take the ids after it.
        written = 0
        for block in results:
            written += self._result(
                walk, block, record, when, ordinal=written + int(own), single=len(results) == 1
            )
        if copied is not None:
            if not results:
                self._skip(uuid, copied)
            return
        if not own:
            if not results:
                self._skip(uuid, EMPTY_RECORD)
            return
        # What a record holds beside a result it wrote continues from that
        # result: the record names the record of its own call, which for one
        # of several parallel calls is not the last one written.
        linear = written > 0
        if not linear and record.get("isMeta") is True and uuid is not None:
            parent = self._continues(walk, record)
            if walk.path.branch_target(parent) is not None:
                if uuid in walk.continued:
                    walk.held[uuid] = (index, record, when)
                    return
                linear = True
        self._user_step(walk, index, record, when, linear=linear)

    def _release(self, walk: _Walk, uuid: str, *, linear: bool) -> None:
        """Write a held ``isMeta`` record: before the record that continues from it, or at the end."""
        index, record, when = walk.held.pop(uuid)
        self._user_step(walk, index, record, when, linear=linear)

    def _user_step(
        self,
        walk: _Walk,
        index: int,
        record: Record,
        when: Instant,
        *,
        linear: bool,
    ) -> None:
        """Write the step of a user record's own content (its tool results are written already)."""
        uuid = text_of(record.get("uuid"))
        message = mapping_of(record.get("message")) or {}
        refs = self._blobs.by_record_key.get(uuid, ()) if uuid is not None else ()
        parts = user_parts(message.get("content"), refs)
        base = uuid or self._unnamed(walk, index)
        meta = record.get("isMeta") is True
        interrupted = user_text(parts) in INTERRUPT_MARKERS
        if interrupted and walk.agent_open:
            cancel = self._event_id(walk, f"{base}#cancel", 0)
            walk.path.place_patch(cancel)
            self.events.append(
                step_event(
                    **self._ids(walk),
                    event_id=cancel,
                    timestamp=when.text,
                    step={"source": SOURCE_AGENT, "stop_reason": "cancelled"},
                )
            )
        event_id = self._event_id(walk, base, 0)
        placement = walk.path.place_step(
            event_id,
            parent=None if linear else self._continues(walk, record),
            when=when,
            linear=linear,
            quiet=meta,
        )
        key = _environment_key(record)
        origin = record.get("origin")
        members = {
            STEP_IS_META: True if meta else None,
            STEP_ORIGIN: origin if isinstance(origin, dict | str) else None,
            IMAGES: image_entries(refs),
            "user_type": record.get("userType") if record.get("userType") != "external" else None,
            "environment": walk.environments.get(key) if key is not None else None,
            **self._key_members(self._keys.of_record(record), event_id),
            **self._recorded(placement, when),
        }
        step = {
            "source": SOURCE_USER,
            "start_time": placement.stated_time,
            "end_time": placement.stated_time,
            "content": parts,
            "extensions": ours(members),
        }
        self.events.append(
            step_event(
                **self._ids(walk),
                event_id=event_id,
                timestamp=when.text,
                step=step,
                branch_after=placement.branch_after,
            )
        )
        self.has_steps = True
        self._wrote(walk, uuid, event_id)
        if uuid is not None:
            self.unplaced.pop(uuid, None)
        walk.agent_open = False
        if interrupted:
            walk.status = "cancelled"
        elif not meta:
            walk.status = "running"

    # ------------------------------------------------------------------ system records

    def _system(self, walk: _Walk, index: int, record: Record) -> None:
        subtype = text_of(record.get("subtype"))
        if subtype not in {"compact_boundary", "api_error"}:
            return
        uuid = text_of(record.get("uuid"))
        copied = self._copy_reason(walk, uuid, None)
        if copied is not None:
            self._skip(uuid, copied)
            paired = walk.summaries.get(index)
            summary_uuid = (
                text_of(walk.unit.records[paired].get("uuid")) if paired is not None else None
            )
            if paired is not None:
                walk.done.add(paired)
            if summary_uuid is not None:
                self._seen.add(summary_uuid)
                self._skip(summary_uuid, copied)
            return
        if subtype == "compact_boundary":
            paired = walk.summaries.get(index)
            self._compaction(
                walk, index, record, walk.unit.records[paired] if paired is not None else None
            )
            return
        when = self._when(walk, record)
        text, error, kept = api_error_of(record)
        event_id = self._event_id(walk, uuid or self._unnamed(walk, index), 0)
        placement = walk.path.place_step(event_id, parent=self._continues(walk, record), when=when)
        step = {
            "source": SOURCE_SYSTEM,
            "start_time": placement.stated_time,
            "end_time": placement.stated_time,
            "content": [{"type": "text", "text": text}],
            "error": error,
            "stop_reason": "errored",
            "extensions": ours({"api_error": kept, **self._recorded(placement, when)}),
        }
        self.events.append(
            step_event(
                **self._ids(walk),
                event_id=event_id,
                timestamp=when.text,
                step=step,
                branch_after=placement.branch_after,
            )
        )
        self.has_steps = True
        self._wrote(walk, uuid, event_id)
        walk.agent_open = False
        walk.status = "failed"

    def _compaction(
        self, walk: _Walk, index: int, boundary: Record | None, summary: Record | None
    ) -> None:
        """Write one compaction: the boundary's event, then the summary's, as one ``system`` step."""
        first = boundary if boundary is not None else summary
        if first is None:
            return
        opened = self._when(walk, first)
        closed = opened
        if boundary is not None and summary is not None:
            closed = self._when(walk, summary)
        earliest = min(opened, closed, key=lambda instant: instant.moment)
        latest = max(opened, closed, key=lambda instant: instant.moment)
        first_uuid = text_of(first.get("uuid"))
        first_id = self._event_id(walk, first_uuid or self._unnamed(walk, index), 0)
        ended = self._continues(walk, first)
        placement = walk.path.place_step(first_id, parent=None, when=earliest, linear=True)
        compaction = compaction_of(boundary, None)
        if ended is not None and walk.path.on_live_path(ended):
            compaction["event_id_end"] = ended
        stated = placement.stated
        if stated is not None and stated.moment > latest.moment:
            latest = stated
        # The step is numbered and keyed as its summary record: the boundary is no step of that list.
        key = self._keys.of_record(summary) if summary is not None else None
        step: dict[str, Any] = {
            "source": SOURCE_SYSTEM,
            "start_time": (stated or earliest).text,
            "end_time": latest.text,
            "compaction": compaction,
            "extensions": ours(
                {**self._key_members(key, first_id), **self._recorded(placement, earliest)}
            ),
        }
        if boundary is None:
            self._summarize(step, first)
        self.events.append(
            step_event(**self._ids(walk), event_id=first_id, timestamp=opened.text, step=step)
        )
        self._wrote(walk, first_uuid, first_id)
        if boundary is not None and summary is not None:
            summary_uuid = text_of(summary.get("uuid"))
            if summary_uuid is not None:
                self._seen.add(summary_uuid)
            paired = walk.summaries.get(index)
            if paired is not None:
                walk.done.add(paired)
            last_id = self._event_id(
                walk, summary_uuid or f"{self._unnamed(walk, index)}-summary", 0
            )
            walk.path.place_step(last_id, parent=None, when=earliest, linear=True)
            second: dict[str, Any] = {"source": SOURCE_SYSTEM, "compaction": {}}
            self._summarize(second, summary)
            self.events.append(
                step_event(**self._ids(walk), event_id=last_id, timestamp=closed.text, step=second)
            )
            self._note(walk, summary)
            self._wrote(walk, summary_uuid, last_id)
            self._wrote(walk, first_uuid, last_id)
        self.has_steps = True
        walk.agent_open = False

    def _summarize(self, step: dict[str, Any], summary: Record) -> None:
        """Put a summary record's text on a compaction step: its content and ``compaction.summary``."""
        message = mapping_of(summary.get("message")) or {}
        uuid = text_of(summary.get("uuid"))
        refs = self._blobs.by_record_key.get(uuid, ()) if uuid is not None else ()
        parts = user_parts(message.get("content"), refs)
        step["content"] = parts
        step["compaction"] = {
            **step["compaction"],
            "boundary": "replace",
            "summary": user_text(parts),
        }


def claude_code_events(
    session: ClaudeCodeSession, *, linear_after: frozenset[str] = frozenset()
) -> Emission:
    """The events document records of one Claude Code session, ``meta`` first.

    The root trajectory is written first and every subagent's after the one
    that spawned it, each as its transcript's records in file order.

    ``linear_after`` names events no branch is taken after: a record that
    continues from one of them is written after the last one. The caller
    passes the events the consolidator showed to be inside a step that the
    records written after them had added to
    (:func:`atif_converter.application.v2_conversion.forks_inside_a_step`).
    """
    plan = plan_session(session.main, session.side, session.sidecars)
    keys = claude_code_step_keys(
        session.main.records,
        [
            (flat_side_name(transcript.source_file), transcript.records)
            for transcript in session.side
        ],
    )
    emitter = _Emitter(plan, session.blobs, keys, linear_after)
    every = [session.main, *session.side]
    start = next(
        (
            when
            for transcript in every
            if (when := _first_instant(r for r in transcript.records if isinstance(r, dict)))
        ),
        epoch(),
    )
    emitter.open_session(
        (
            (record, transcript.source_file)
            for transcript in every
            for record in transcript.records
            if isinstance(record, dict)
        ),
        start,
    )
    for unit in plan.units:
        emitter.write_unit(unit, start)
    return Emission(
        session_id=plan.session_id,
        events=emitter.events,
        last_timestamp=emitter.last.text if emitter.last is not None else None,
        has_steps=emitter.has_steps,
        unplaced=emitter.unplaced,
        skipped=emitter.skipped,
        step_keys={
            event_id: key for event_id, key in emitter.event_keys.items() if key is not None
        },
    )


__all__ = [
    "COPIED_HISTORY",
    "DUPLICATE_TOOL_RESULT",
    "DUPLICATE_TOOL_USE",
    "EMPTY_RECORD",
    "NO_MESSAGE",
    "ORPHAN_ACTION_NAME",
    "REPEATED_UUID",
    "TOOL_BLOCK_WITHOUT_ID",
    "ClaudeCodeSession",
    "Emission",
    "Transcript",
    "claude_code_events",
]

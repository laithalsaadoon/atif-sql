# SPDX-License-Identifier: Apache-2.0

"""What a session's own records say about the record a difference sits on.

When the two converters disagree about a step or an action, whether the
disagreement is an accepted one depends on the raw record behind it: a user
step only this repository's emitter writes is accepted when the record is one
the harness marked ``isMeta``, and is a finding when it is anything else. So
each difference carries a short name for the record it sits on, and the
matcher in :mod:`.classification` compares that name. This module derives the
names. It reads the session files itself, with the tool's own line reader, and
takes nothing from either converter's output, so a name is a fact about the
log.

Only structure is read: types, roles, ids, flags, counts and the two Unicode
line separators. No text of a session leaves this module.

CLAUDE CODE. A record is known by its ``uuid``, which is also the event id
both converters give it. :data:`CLAUDE_KINDS` lists the names. Two facts sit
beside the kind: how many of the session's transcript files hold the record
(a forked subagent's transcript repeats its parent's records), and whether
the record's line holds U+2028 or U+2029, which a reader that splits on every
Unicode line boundary cuts in two.

CODEX. A record is known by the id the converter's edges give it
(:func:`atif_converter.domain.codex_edges.codex_edge_ids`), which is the
event id this repository's emitter writes. The official adapter numbers its
events, so a step of its output is tied to the records stamped with the
step's start time instead. :data:`CODEX_KINDS` lists the names.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final, cast

from atif_conformance.scan import transcript_lines
from atif_converter.domain.agents import AgentSource
from atif_converter.domain.codex_edges import codex_edge_ids

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from pathlib import Path

#: What a record or a call nobody could place reads as.
UNKNOWN: Final = "unknown"

#: The names a Claude Code record can have.
CLAUDE_KINDS: Final = (
    "user",
    "user-meta",
    "user-interruption",
    "tool-result",
    "tool-result-repeat",
    "compact-summary",
    "assistant",
    "assistant-synthetic",
    "compact-boundary",
    "api-error",
    "system",
    "other",
)

#: The names a Codex record can have.
CODEX_KINDS: Final = (
    "message-user",
    "message-context",
    "message-unlabeled",
    "message-developer",
    "message-assistant",
    "message-assistant-empty",
    "reasoning",
    "call",
    "call-output",
    "usage",
    "usage-exclusive",
    "compacted",
    "event",
    "other",
)

#: A record, or a call, of the part of a Codex sub-agent rollout copied from its parent.
INHERITED: Final = "inherited"
#: A record whose line holds a Unicode line separator.
LINE_SEPARATOR: Final = "line-separator"
#: A record or a call that more than one transcript file of the session holds.
COPIED: Final = "copied"
#: A call made from inside another call (a command a script ran).
NESTED: Final = "nested"
#: A call made on a ``call_id`` an earlier call of the rollout already used.
REPEATED_CALL_ID: Final = "repeated-call-id"
#: A tool call, when nothing else is to be said about it.
CALL: Final = "call"
#: A Codex assistant message with no text.
EMPTY_ASSISTANT: Final = "message-assistant-empty"
#: A Codex usage block whose ``input_tokens`` leaves the cache tokens out.
EXCLUSIVE_USAGE: Final = "usage-exclusive"
#: A Claude Code assistant record the harness wrote itself, under the ``<synthetic>`` model.
SYNTHETIC_ASSISTANT: Final = "assistant-synthetic"
#: What :meth:`RawIndex.condition` gives a step whose records say nothing about its metrics.
NO_CONDITION: Final = "-"

#: What the harness writes into a user record when a person interrupts a turn.
_INTERRUPTIONS: Final = frozenset(
    {"[Request interrupted by user]", "[Request interrupted by user for tool use]"}
)
_SEPARATORS: Final = (b"\xe2\x80\xa8", b"\xe2\x80\xa9")
_SUBAGENT_PREFIX: Final = "agent-"
_TRANSCRIPT_SUFFIX: Final = ".jsonl"
_SYNTHETIC_MODEL: Final = "<synthetic>"
_PASSTHROUGH: Final = "internal_chat_message_metadata_passthrough"
_CALL_ITEMS: Final = frozenset({"function_call", "custom_tool_call", "local_shell_call"})
#: The kinds of Codex record that never start a step: bookkeeping, usage, a call's output.
_NEVER_OPENS_A_STEP: Final = frozenset({"other", "usage", EXCLUSIVE_USAGE, "call-output"})
_OUTPUT_ITEMS: Final = frozenset({"function_call_output", "custom_tool_call_output"})


@dataclass(frozen=True, slots=True)
class RawRecord:
    """One raw record: its name, and the facts beside it."""

    kind: str
    #: How many transcript files of the session hold the record (Claude Code).
    files: int = 1
    #: Whether the record's line holds U+2028 or U+2029.
    separator: bool = False
    #: Whether the record is part of a sub-agent rollout's copied prefix (Codex).
    inherited: bool = False


@dataclass(frozen=True, slots=True)
class RawCall:
    """One tool call id: where the log makes the call, and how often."""

    #: How many transcript files hold a call with this id (Claude Code).
    files: int = 1
    separator: bool = False
    #: How many calls the rollout makes on this id (Codex).
    calls: int = 1
    inherited: bool = False

    def name(self) -> str:
        """What there is to say about the call: the first of these facts that holds."""
        if self.separator:
            return LINE_SEPARATOR
        if self.inherited:
            return INHERITED
        if self.calls > 1:
            return REPEATED_CALL_ID
        return COPIED if self.files > 1 else CALL


@dataclass(slots=True)
class RawIndex:
    """What one session's files say, by record id and by call id."""

    agent: AgentSource
    records: dict[str, RawRecord] = field(default_factory=dict[str, RawRecord])
    calls: dict[str, RawCall] = field(default_factory=dict[str, RawCall])
    #: The ids of the subagents that have a transcript file (Claude Code).
    transcripts: frozenset[str] = frozenset()
    #: Each stamped instant, and the records stamped with it (Codex).
    instants: dict[datetime, list[RawRecord]] = field(
        default_factory=dict[datetime, list[RawRecord]]
    )

    def record(self, event_id: str) -> RawRecord | None:
        """The record an event id names; a record's later events are ``<id>#<suffix>``."""
        found = self.records.get(event_id)
        if found is None and "#" in event_id:
            found = self.records.get(event_id.partition("#")[0])
        return found

    def _known(self, event_ids: Sequence[str]) -> list[RawRecord]:
        return [found for event_id in event_ids if (found := self.record(event_id)) is not None]

    def _outranking(
        self, known: Sequence[RawRecord], action_ids: Sequence[str], kinds: Sequence[str]
    ) -> str | None:
        """What about a step's records says more than the kind of the first, if anything does.

        In this order: a line separator, an inherited record, a record of one
        of ``kinds``, a call on a ``call_id`` the rollout uses more than once.
        """
        if any(found.separator for found in known):
            return LINE_SEPARATOR
        if any(found.inherited for found in known):
            return INHERITED
        held = {found.kind for found in known}
        for kind in kinds:
            if kind in held:
                return kind
        if any(self.call_name(action_id) == REPEATED_CALL_ID for action_id in action_ids):
            return REPEATED_CALL_ID
        return None

    def record_name(self, event_ids: Sequence[str], action_ids: Sequence[str] = ()) -> str:
        """The name of the record a step sits on, for a difference about the step itself.

        It is the kind of the first of ``event_ids`` this index knows, unless
        something about the step outranks it. A line separator does, because
        it decides what a reader that splits on it sees of the record. So do,
        in a Codex step: an inherited record, an assistant message with no
        text, and a call on a ``call_id`` the rollout uses more than once
        (``action_ids`` are the step's own calls).
        """
        known = self._known(event_ids)
        if not known:
            return UNKNOWN
        return self._outranking(known, action_ids, (EMPTY_ASSISTANT,)) or known[0].kind

    def condition(self, event_ids: Sequence[str], action_ids: Sequence[str] = ()) -> str:
        """What about a step's records bears on its metrics, or :data:`NO_CONDITION`.

        One of: a line separator, an inherited record, a usage block that
        leaves the cache tokens out, a message the harness wrote under the
        ``<synthetic>`` model, a call on a ``call_id`` used more than once. A
        difference in a token count or a response id carries this and not the
        record's kind, which says nothing about a count.
        """
        telling = (EXCLUSIVE_USAGE, SYNTHETIC_ASSISTANT)
        return self._outranking(self._known(event_ids), action_ids, telling) or NO_CONDITION

    def copied(self, event_ids: Sequence[str]) -> bool:
        """Whether more than one transcript file holds a record of ``event_ids``."""
        return any(
            found.files > 1
            for event_id in event_ids
            if (found := self.record(event_id)) is not None
        )

    def instant_name(self, start_time: str | None) -> str:
        """The name of the records stamped with ``start_time``, for a step tied to no record id.

        Only a step the official output holds alone is named this way. An
        inherited record at that instant names it: this repository's emitter
        reads every record that is the rollout's own, so the step is the copy's.
        Otherwise the name is the kind of the first record there that can open a
        step, and of the first record when none can.
        """
        instant = parse_instant(start_time)
        stamped = self.instants.get(instant) if instant is not None else None
        if not stamped:
            return UNKNOWN
        if any(found.inherited for found in stamped):
            return INHERITED
        opening = [found.kind for found in stamped if found.kind not in _NEVER_OPENS_A_STEP]
        return opening[0] if opening else stamped[0].kind

    def call_name(self, action_id: str, *, nested: bool = False) -> str:
        """The name of a tool call, for an action only one side holds or holds more often."""
        if nested:
            return NESTED
        found = self.calls.get(action_id)
        if found is None:
            # This repository's emitter names the n-th call on one id ``<call_id>#<n>``.
            base, _, ordinal = action_id.rpartition("#")
            found = self.calls.get(base) if ordinal.isdigit() else None
            if found is None or found.calls == 1:
                return UNKNOWN
        return found.name()


def parse_instant(value: str | None) -> datetime | None:
    """An RFC 3339 time as an instant, so ``…03Z`` and ``…03.000Z`` are one key."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _object(value: object) -> dict[str, Any]:
    return cast("dict[str, Any]", value) if isinstance(value, dict) else {}


def _blocks(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [
        cast("dict[str, Any]", block)
        for block in cast("list[Any]", value)
        if isinstance(block, dict)
    ]


def _parsed(line: bytes) -> dict[str, Any] | None:
    if not line.strip():
        return None
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return cast("dict[str, Any]", record) if isinstance(record, dict) else None


def _has_separator(line: bytes) -> bool:
    return any(mark in line for mark in _SEPARATORS)


# --------------------------------------------------------------------------- Claude Code


def subagent_transcripts(session: Path) -> list[Path]:
    """Every ``agent-*.jsonl`` under a Claude Code session's side directory, sorted."""
    side = session.parent / session.name.removesuffix(_TRANSCRIPT_SUFFIX)
    if not side.is_dir():
        return []
    return sorted(side.rglob(f"{_SUBAGENT_PREFIX}*{_TRANSCRIPT_SUFFIX}"))


def _claude_user_kind(record: dict[str, Any], answered: set[str]) -> str:
    if record.get("isMeta") is True:
        return "user-meta"
    if record.get("isCompactSummary") is True:
        return "compact-summary"
    content = _object(record.get("message")).get("content")
    blocks = _blocks(content)
    results = [
        str(block.get("tool_use_id")) for block in blocks if block.get("type") == "tool_result"
    ]
    if results and len(results) == len(blocks):
        repeat = all(call_id in answered for call_id in results)
        answered.update(results)
        return "tool-result-repeat" if repeat else "tool-result"
    texts = [block.get("text") for block in blocks if block.get("type") == "text"]
    if isinstance(content, str):
        texts = [content]
    if len(texts) == 1 and texts[0] in _INTERRUPTIONS:
        return "user-interruption"
    return "user"


def _claude_kind(record: dict[str, Any], answered: set[str]) -> str:
    kind = record.get("type")
    if kind == "user":
        return _claude_user_kind(record, answered)
    if kind == "assistant":
        synthetic = _object(record.get("message")).get("model") == _SYNTHETIC_MODEL
        return "assistant-synthetic" if synthetic else "assistant"
    if kind == "system":
        subtype = record.get("subtype")
        if subtype == "compact_boundary":
            return "compact-boundary"
        return "api-error" if subtype == "api_error" else "system"
    return "other"


def _claude_file(
    path: Path, index: RawIndex, answered: set[str], calls: dict[str, tuple[set[Path], bool]]
) -> None:
    seen: set[str] = set()
    for line in transcript_lines(path, AgentSource.CLAUDE_CODE):
        record = _parsed(line)
        if record is None:
            continue
        separator = _has_separator(line)
        uuid = record.get("uuid")
        if isinstance(uuid, str) and uuid not in seen:
            seen.add(uuid)
            known = index.records.get(uuid)
            if known is None:
                index.records[uuid] = RawRecord(_claude_kind(record, answered), separator=separator)
            else:
                index.records[uuid] = RawRecord(known.kind, known.files + 1, known.separator)
        if record.get("type") != "assistant":
            continue
        for block in _blocks(_object(record.get("message")).get("content")):
            call_id = block.get("id")
            if block.get("type") == "tool_use" and isinstance(call_id, str):
                files, separated = calls.setdefault(call_id, (set(), separator))
                files.add(path)
                calls[call_id] = (files, separated)


def claude_code_index(session: Path) -> RawIndex:
    """What a Claude Code session's main transcript and subagent transcripts say.

    Raises
    ------
    OSError
        A transcript could not be read.
    """
    index = RawIndex(AgentSource.CLAUDE_CODE)
    agents = subagent_transcripts(session)
    index.transcripts = frozenset(
        path.name.removeprefix(_SUBAGENT_PREFIX).removesuffix(_TRANSCRIPT_SUFFIX) for path in agents
    )
    answered: set[str] = set()
    calls: dict[str, tuple[set[Path], bool]] = {}
    for path in (session, *agents):
        _claude_file(path, index, answered, calls)
    index.calls = {
        call_id: RawCall(files=len(files), separator=separator)
        for call_id, (files, separator) in calls.items()
    }
    return index


# --------------------------------------------------------------------------- Codex


def _count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _excludes_cache(usage: dict[str, Any]) -> bool:
    """Whether a usage block's ``input_tokens`` leaves its cache tokens out."""
    cache = _count(usage.get("cached_input_tokens")) + _count(usage.get("cache_write_input_tokens"))
    if not cache:
        return False
    uncached, output = _count(usage.get("input_tokens")), _count(usage.get("output_tokens"))
    total = usage.get("total_tokens")
    if total == uncached + cache + output and total != uncached + output:
        return True
    return uncached < cache


def _codex_message_kind(payload: dict[str, Any]) -> str:
    role = payload.get("role")
    if role == "assistant":
        has_text = any(block.get("text") for block in _blocks(payload.get("content")))
        return "message-assistant" if has_text else "message-assistant-empty"
    if role != "user":
        return "message-developer"
    kinds = _object(payload.get(_PASSTHROUGH)).get("content_item_kinds")
    if not isinstance(kinds, list):
        return "message-unlabeled"
    labels = [label for label in cast("list[Any]", kinds) if isinstance(label, str)]
    return (
        "message-user" if any(label.startswith("user.") for label in labels) else "message-context"
    )


def _codex_item_kind(payload: dict[str, Any]) -> str:
    item = payload.get("type")
    if item == "message":
        return _codex_message_kind(payload)
    if item == "reasoning":
        return "reasoning"
    if item in _CALL_ITEMS:
        return CALL
    return "call-output" if item in _OUTPUT_ITEMS else "other"


def _usage_kind(usage: object) -> str:
    return EXCLUSIVE_USAGE if _excludes_cache(_object(usage)) else "usage"


def _codex_kind(record: dict[str, Any]) -> str:
    kind = record.get("type")
    payload = _object(record.get("payload"))
    if kind == "response_item":
        return _codex_item_kind(payload)
    if kind == "token_usage_record":
        return _usage_kind(payload.get("usage"))
    if kind == "event_msg" and payload.get("type") == "token_count":
        return _usage_kind(_object(payload.get("info")).get("last_token_usage"))
    if kind == "compacted":
        return "compacted"
    return "event" if kind == "event_msg" else "other"


def _whole(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _own_history_start(records: Iterable[dict[str, Any]]) -> int | None:
    for record in records:
        if record.get("type") == "session_meta":
            return _whole(_object(record.get("payload")).get("subagent_history_start_ordinal"))
    return None


def codex_index(rollout: Path) -> RawIndex:
    """What a Codex rollout says, plain or zstd-compressed.

    Raises
    ------
    OSError
        The rollout could not be read.
    """
    index = RawIndex(AgentSource.CODEX)
    records = [
        record
        for line in transcript_lines(rollout, AgentSource.CODEX)
        if (record := _parsed(line)) is not None
    ]
    start = _own_history_start(records)
    ids = codex_edge_ids([(record, rollout.name) for record in records])
    made: dict[str, tuple[int, bool]] = {}
    for record, record_id in zip(records, ids, strict=True):
        ordinal = _whole(record.get("ordinal"))
        inherited = (
            start is not None
            and record.get("type") != "session_meta"
            and (ordinal is None or ordinal < start)
        )
        found = RawRecord(_codex_kind(record), inherited=inherited)
        index.records[record_id] = found
        stamp = record.get("timestamp")
        instant = parse_instant(stamp if isinstance(stamp, str) else None)
        if instant is not None:
            index.instants.setdefault(instant, []).append(found)
        call_id = _object(record.get("payload")).get("call_id")
        if found.kind == CALL and isinstance(call_id, str):
            count, first_inherited = made.get(call_id, (0, inherited))
            made[call_id] = (count + 1, first_inherited)
    index.calls = {
        call_id: RawCall(calls=count, inherited=inherited)
        for call_id, (count, inherited) in made.items()
    }
    return index


def raw_index(session: Path, agent: AgentSource) -> RawIndex:
    """The raw index of one session of ``agent``."""
    return codex_index(session) if agent is AgentSource.CODEX else claude_code_index(session)


__all__ = [
    "CALL",
    "CLAUDE_KINDS",
    "CODEX_KINDS",
    "COPIED",
    "EMPTY_ASSISTANT",
    "EXCLUSIVE_USAGE",
    "INHERITED",
    "LINE_SEPARATOR",
    "NESTED",
    "NO_CONDITION",
    "REPEATED_CALL_ID",
    "SYNTHETIC_ASSISTANT",
    "UNKNOWN",
    "RawCall",
    "RawIndex",
    "RawRecord",
    "claude_code_index",
    "codex_index",
    "parse_instant",
    "raw_index",
    "subagent_transcripts",
]

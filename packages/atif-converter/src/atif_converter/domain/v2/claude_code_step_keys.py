# SPDX-License-Identifier: Apache-2.0

"""The number and the key each step of a Claude Code session has across the session.

Programs and notes outside a corpus hold two things they read from it: a
step's number in the session (``atif://<corpus>/<session>#3-7``, a narration
window's first and last step) and a step's primary record id (the embedding
store, hybrid search and review findings key a step by it). Both were first
given by the ATIF v1 conversion, and a session that is converted again gives
the same ones wherever both conversions make the step: this module states
the rule that conversion follows in this release
and :mod:`atif_converter.domain.v2.claude_code` writes its result on each
step, under :data:`~atif_converter.domain.v2.STEP_SESSION_STEP_ID` and
:data:`~atif_converter.domain.v2.STEP_PRIMARY_UUID`.

The rule. The session is read as one transcript: the main file's records,
then each side file's in the order of its flat name, every ``uuid`` once (the
first record that has it), sorted by ``timestamp`` as text with ties in read
order. Only a ``user`` or ``assistant`` record with a ``message`` can be a
step, and only such a record takes a ``uuid``: one that can be no step and
shares its ``uuid`` with a later record does not cost that record its step,
which the emitter writes. Walking that list, a step is numbered from 1 where
one of these is first met:

* a response: the first assistant record of a ``message.id``. Its primary
  record is that record. An assistant record with no ``message.id`` is a
  step of its own;
* a user record with content of its own (text, an attachment: anything but
  tool results). Its primary record is the record;
* a tool result that names its tool and answers no call read so far. Its
  primary record is the first record that holds a result for the call.

Nothing else is numbered: a tool result joins its call's step, and a record
with no ``message`` (a compaction boundary, an API error) is no step of that
list. The emitter writes steps the list does not have (an API error, a
compaction boundary with no summary, a result that names neither a call nor a
tool, the calls and results only a record with a repeated ``uuid`` holds); those state
no number, which is how a reader tells them from the numbered steps.

Pure functions over parsed records: no I/O.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, NamedTuple

from atif_converter.domain.v2.json_values import json_array, json_object

type Record = dict[str, Any]

#: The directory part a side file's flat name leaves out.
_SUBAGENTS_DIR = "subagents"
#: The record types a step of the numbered list is made of. A tuple: a record's
#: ``type`` can be any JSON value, and membership here compares without hashing it.
_STEP_RECORD_TYPES = ("user", "assistant")


class StepKey(NamedTuple):
    """One step's keys across its session."""

    #: The step's number in the session, from 1.
    number: int
    #: The id of the raw record the step is keyed by, when one has an id.
    primary: str | None


@dataclass(frozen=True, slots=True)
class StepKeys:
    """Every numbered step of one session, by what the emitter makes a step from.

    Records are looked up by identity (``id(record)``): a record with no
    ``uuid`` is still a step.
    """

    #: ``message.id`` -> the response's step.
    responses: Mapping[str, StepKey] = field(default_factory=dict[str, StepKey])
    #: A record -> the step of its own content.
    records: Mapping[int, StepKey] = field(default_factory=dict[int, StepKey])
    #: (a record, a ``tool_use_id``) -> the step of a result that answers no call.
    orphans: Mapping[tuple[int, str], StepKey] = field(
        default_factory=dict[tuple[int, str], StepKey]
    )
    #: ``uuid`` -> the one record of the list that has it: the first that can be a step.
    holders: Mapping[str, int] = field(default_factory=dict[str, int])
    #: A ``tool_use_id`` -> the step of the result that answers no call, whichever record holds it.
    orphan_calls: Mapping[str, StepKey] = field(default_factory=dict[str, StepKey])

    def of_response(self, message_id: str | None, record: Record) -> StepKey | None:
        """The step of an assistant record: its response's, or its own when it names no response."""
        if message_id is not None:
            return self.responses.get(message_id)
        return self.records.get(id(record))

    def of_record(self, record: Record) -> StepKey | None:
        """The step of a user record's own content."""
        return self.records.get(id(record))

    def of_orphan(self, record: Record, call_id: str) -> StepKey | None:
        """The step of a tool result whose call the session does not hold.

        The numbered list has one step for such a call, made where it first
        reads a result for it. Where two records hold one, the emitter can
        write the other record's (it reads a file in file order, the list
        in timestamp order), and that result is the same step.
        """
        return self.orphans.get((id(record), call_id)) or self.orphan_calls.get(call_id)

    def repeats(self, uuid: str, record: Record) -> bool | None:
        """Whether ``record`` repeats a ``uuid`` the list read from another record.

        ``None`` when no record that can be a step has the ``uuid``.
        """
        holder = self.holders.get(uuid)
        return None if holder is None else holder != id(record)


def flat_side_name(source_file: str) -> str:
    """A side file's path under the session's directory, as one name.

    The path's parts after the session directory joined with ``__``, a
    leading ``subagents`` left out: ``<session>/subagents/workflows/wf_1/agent-a.jsonl``
    is ``workflows__wf_1__agent-a.jsonl``. Side files are read in the order
    of these names.
    """
    parts = PurePosixPath(source_file).parts[1:]
    if parts and parts[0] == _SUBAGENTS_DIR:
        parts = parts[1:]
    return "__".join(parts)


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _in_reading_order(
    main: Sequence[Any], side: Sequence[tuple[str, Sequence[Any]]]
) -> list[Record]:
    """The records that can be steps as one list: each ``uuid`` once, sorted by timestamp text."""
    seen: set[str] = set()
    records: list[Record] = []
    files = [main, *(records for _name, records in sorted(side, key=lambda item: item[0]))]
    for file_records in files:
        for record in file_records:
            entry = json_object(record)
            if entry is None or entry.get("type") not in _STEP_RECORD_TYPES:
                continue
            if json_object(entry.get("message")) is None:
                continue
            uuid = _text(entry.get("uuid"))
            if uuid is not None:
                if uuid in seen:
                    continue
                seen.add(uuid)
            records.append(entry)
    records.sort(key=lambda entry: _text(entry.get("timestamp")) or "")
    return records


def _as_text(value: object) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False)
    except TypeError:
        return str(value)


def has_own_content(content: object) -> bool:
    """Whether a user record's ``content`` holds anything but tool results and blank text."""
    if isinstance(content, str):
        return bool(content.strip())
    blocks = json_array(content)
    if blocks is not None:
        for block in blocks:
            entry = json_object(block) or {}
            if entry.get("type") == "tool_result":
                continue
            text = entry.get("text")
            is_text = entry.get("type") == "text"
            shown = text if is_text and isinstance(text, str) else _as_text(block)
            if shown.strip():
                return True
        return False
    return content not in (None, "") and bool(_as_text(content).strip())


def _blocks(content: object, kind: str) -> list[Record]:
    return [
        block
        for block in map(json_object, json_array(content) or ())
        if block is not None and block.get("type") == kind
    ]


def response_id_of(message: Mapping[str, Any]) -> str | None:
    """The response an assistant record's ``message.id`` names, or ``None`` when it names none.

    Claude Code writes a string. Any other value that is not empty (a number,
    a list) names a response by its text, as the ATIF v1 conversion grouped
    records by it. The numbered list and the emitter both read the id here,
    so a record is of one response to both.
    """
    message_id = message.get("id")
    if not message_id:
        return None
    return message_id if isinstance(message_id, str) else str(message_id)


@dataclass(slots=True)
class _Walk:
    """The steps met so far, and the calls that wait for a result."""

    responses: dict[str, StepKey] = field(default_factory=dict[str, StepKey])
    records: dict[int, StepKey] = field(default_factory=dict[int, StepKey])
    orphans: dict[tuple[int, str], StepKey] = field(default_factory=dict[tuple[int, str], StepKey])
    orphan_calls: dict[str, StepKey] = field(default_factory=dict[str, StepKey])
    count: int = 0
    pending: set[str] = field(default_factory=set[str])
    answered: set[str] = field(default_factory=set[str])

    def next_key(self, primary: str | None) -> StepKey:
        self.count += 1
        return StepKey(self.count, primary)

    def assistant(self, record: Record, message: Record) -> None:
        message_id = response_id_of(message)
        if message_id is not None:
            if message_id not in self.responses:
                self.responses[message_id] = self.next_key(_text(record.get("uuid")))
        else:
            self.records[id(record)] = self.next_key(_text(record.get("uuid")))
        for block in _blocks(message.get("content"), "tool_use"):
            call_id = block.get("id") or block.get("tool_use_id")
            if isinstance(call_id, str) and call_id not in self.answered:
                self.pending.add(call_id)

    def user(self, record: Record, message: Record, first_result: Mapping[str, str | None]) -> None:
        content = message.get("content")
        for block in _blocks(content, "tool_result"):
            call_id = _text(block.get("tool_use_id"))
            if call_id is None:
                continue
            if call_id in self.pending:
                self.pending.discard(call_id)
                self.answered.add(call_id)
            elif call_id not in self.answered and (block.get("name") or block.get("tool_name")):
                key = self.next_key(first_result.get(call_id))
                self.orphans[id(record), call_id] = self.orphan_calls[call_id] = key
                self.answered.add(call_id)
        if has_own_content(content):
            self.records[id(record)] = self.next_key(_text(record.get("uuid")))


def claude_code_step_keys(
    main: Sequence[Any], side: Sequence[tuple[str, Sequence[Any]]] = ()
) -> StepKeys:
    """The numbered steps of one session (module docstring).

    ``main`` is the main transcript's records in file order; ``side`` is each
    side file's flat name (:func:`flat_side_name`) with its records.
    """
    records = _in_reading_order(main, side)
    first_result: dict[str, str | None] = {}
    for record in records:
        message = json_object(record.get("message"))
        if record.get("type") != "user" or message is None:
            continue
        for block in _blocks(message.get("content"), "tool_result"):
            call_id = block.get("tool_use_id")
            uuid = _text(record.get("uuid"))
            if isinstance(call_id, str) and call_id and uuid is not None:
                first_result.setdefault(call_id, uuid)
    walk = _Walk()
    for record in records:
        message = json_object(record.get("message"))
        if message is None:
            continue
        if record.get("type") == "assistant":
            walk.assistant(record, message)
        elif record.get("type") == "user":
            walk.user(record, message, first_result)
    holders = {
        uuid: id(record) for record in records if (uuid := _text(record.get("uuid"))) is not None
    }
    return StepKeys(
        responses=walk.responses,
        records=walk.records,
        orphans=walk.orphans,
        holders=holders,
        orphan_calls=walk.orphan_calls,
    )


__all__ = [
    "StepKey",
    "StepKeys",
    "claude_code_step_keys",
    "flat_side_name",
    "has_own_content",
    "response_id_of",
]

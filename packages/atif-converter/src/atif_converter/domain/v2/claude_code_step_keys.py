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
order. Walking that list, a step is numbered from 1 where one of these is
first met:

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
tool); those state no number, which is how a reader tells them from the
numbered steps.

Pure functions over parsed records: no I/O.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, NamedTuple

type Record = dict[str, Any]

#: The directory part a side file's flat name leaves out.
_SUBAGENTS_DIR = "subagents"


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

    def of_response(self, message_id: str | None, record: Record) -> StepKey | None:
        """The step of an assistant record: its response's, or its own when it names no response."""
        if message_id is not None:
            return self.responses.get(message_id)
        return self.records.get(id(record))

    def of_record(self, record: Record) -> StepKey | None:
        """The step of a user record's own content."""
        return self.records.get(id(record))

    def of_orphan(self, record: Record, call_id: str) -> StepKey | None:
        """The step of a tool result whose call the session does not hold."""
        return self.orphans.get((id(record), call_id))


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
    """The session's records as one list: each ``uuid`` once, sorted by timestamp text."""
    seen: set[str] = set()
    records: list[Record] = []
    files = [main, *(records for _name, records in sorted(side, key=lambda item: item[0]))]
    for file_records in files:
        for record in file_records:
            if not isinstance(record, dict):
                continue
            entry: Record = record  # pyright: ignore[reportUnknownVariableType]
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
    if isinstance(content, list):
        for block in content:  # pyright: ignore[reportUnknownVariableType]
            if isinstance(block, dict) and block.get("type") == "tool_result":  # pyright: ignore[reportUnknownMemberType]
                continue
            text: object = block.get("text") if isinstance(block, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            is_text = isinstance(block, dict) and block.get("type") == "text"  # pyright: ignore[reportUnknownMemberType]
            shown = text if is_text and isinstance(text, str) else _as_text(block)
            if shown.strip():
                return True
        return False
    return content not in (None, "") and bool(_as_text(content).strip())


def _blocks(content: object, kind: str) -> list[Record]:
    if not isinstance(content, list):
        return []
    return [
        block  # pyright: ignore[reportUnknownVariableType]
        for block in content  # pyright: ignore[reportUnknownVariableType]
        if isinstance(block, dict) and block.get("type") == kind  # pyright: ignore[reportUnknownMemberType]
    ]


@dataclass(slots=True)
class _Walk:
    """The steps met so far, and the calls that wait for a result."""

    responses: dict[str, StepKey] = field(default_factory=dict[str, StepKey])
    records: dict[int, StepKey] = field(default_factory=dict[int, StepKey])
    orphans: dict[tuple[int, str], StepKey] = field(default_factory=dict[tuple[int, str], StepKey])
    count: int = 0
    pending: set[str] = field(default_factory=set[str])
    answered: set[str] = field(default_factory=set[str])

    def next_key(self, primary: str | None) -> StepKey:
        self.count += 1
        return StepKey(self.count, primary)

    def assistant(self, record: Record, message: Record) -> None:
        message_id = message.get("id")
        if message_id:
            if not isinstance(message_id, str):
                message_id = str(message_id)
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
                self.orphans[id(record), call_id] = self.next_key(first_result.get(call_id))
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
        message = record.get("message")
        if record.get("type") != "user" or not isinstance(message, dict):
            continue
        for block in _blocks(message.get("content"), "tool_result"):  # pyright: ignore[reportUnknownMemberType]
            call_id = block.get("tool_use_id")
            uuid = _text(record.get("uuid"))
            if isinstance(call_id, str) and call_id and uuid is not None:
                first_result.setdefault(call_id, uuid)
    walk = _Walk()
    for record in records:
        message = record.get("message")
        if not isinstance(message, dict):
            continue
        entry: Record = message  # pyright: ignore[reportUnknownVariableType]
        if record.get("type") == "assistant":
            walk.assistant(record, entry)
        elif record.get("type") == "user":
            walk.user(record, entry, first_result)
    return StepKeys(responses=walk.responses, records=walk.records, orphans=walk.orphans)


__all__ = ["StepKey", "StepKeys", "claude_code_step_keys", "flat_side_name", "has_own_content"]

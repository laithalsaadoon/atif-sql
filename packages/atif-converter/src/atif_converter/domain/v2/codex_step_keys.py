# SPDX-License-Identifier: Apache-2.0

"""The number and the key each step of a Codex rollout has across the session.

The Codex counterpart of
:mod:`atif_converter.domain.v2.claude_code_step_keys`: programs and notes
outside a corpus hold a step's number in its session and a step's primary
record id, both first given by the ATIF v1 conversion, and a rollout that is
converted again gives the same ones wherever both conversions make the step.
This module states the rule that conversion follows in this release;
:mod:`atif_converter.domain.v2.codex` writes its result
on each step (:data:`~atif_converter.domain.v2.STEP_SESSION_STEP_ID`,
:data:`~atif_converter.domain.v2.STEP_PRIMARY_UUID`).

The rule, over the rollout's own records in file order:

* *Model requests are counted by* ``token_count`` *events.* A request is the
  records between two of them; an event that follows no model output (an
  assistant message, a web search, a tool call) closes nothing.
* *A step is one request's output between two messages that are not the
  assistant's.* Its members are the request's assistant messages, its web
  searches and its tool calls. A tool call is a member once its output is
  read, under the request that made the call, and so is an output that
  answers no call. A call that never gets an output is no member.
* *Every other message* (``user``, ``developer``) *is a step of its own.*
* Steps are numbered from 1 in the order their first member is read (a
  call's place is its output's), requests in the order they were first
  seen, each block of them ending at the next message that is not the
  assistant's.

A step's primary record is, for a message that is not the assistant's, the
message; for any other step with tool calls, the first record of the rollout
that carries the least ``call_id`` among them; else the request's first
assistant message or web search. A record is the primary of one step only:
where an earlier step has it, the later step states none.

The result names a step by each record that is a member of it, and by the
output record that placed a call: where a ``call_id`` is used twice before
its first output, that output places the newer call, so the output's record
is the one that says which step holds the result.

Pure functions over parsed records: no I/O.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from atif_converter.domain.v2.claude_code_step_keys import StepKey
from atif_converter.domain.v2.json_values import json_object

_CALLS: Final = frozenset({"function_call", "custom_tool_call"})
_OUTPUTS: Final = frozenset({"function_call_output", "custom_tool_call_output"})
_WEB_SEARCH: Final = "web_search_call"
#: Response items that are neither a member of a step nor a record of a call.
_UNKEYED: Final = frozenset({"reasoning", "agent_message", "additional_tools", "message"})


@dataclass(slots=True)
class _Member:
    """One record that belongs to a step: a message, a web search, or a call (placed at its output)."""

    position: int
    request: int
    #: A message that is not the assistant's: a step of its own.
    alone: bool = False
    call_id: str | None = None
    #: The position of the output record that placed a call.
    output: int | None = None


@dataclass(slots=True)
class _Step:
    members: list[_Member] = field(default_factory=list[_Member])


def _members(records: Sequence[Any], own: Sequence[bool]) -> list[_Member]:
    """The step members in the order they are placed: file order, a call at its output."""
    placed: list[_Member] = []
    pending: dict[str, _Member] = {}
    request = 1
    output_seen = False
    for position, record in enumerate(records):
        entry = json_object(record)
        if not own[position] or entry is None:
            continue
        payload = json_object(entry.get("payload"))
        if payload is None:
            continue
        kind = payload.get("type")
        if not isinstance(kind, str):
            continue
        record_type = entry.get("type")
        if record_type == "event_msg":
            if kind == "token_count" and output_seen:
                request += 1
                output_seen = False
            continue
        if record_type != "response_item":
            continue
        call_id = payload.get("call_id")
        named = call_id if isinstance(call_id, str) and call_id else None
        if kind == "message":
            assistant = payload.get("role", "user") == "assistant"
            placed.append(_Member(position, request, alone=not assistant))
            output_seen = output_seen or assistant
        elif kind == _WEB_SEARCH:
            placed.append(_Member(position, request))
            output_seen = True
        elif kind in _CALLS and named is not None:
            pending[named] = _Member(position, request, call_id=named)
            output_seen = True
        elif kind in _OUTPUTS:
            call = pending.pop(named, None) if named is not None else None
            if call is not None:
                call.output = position
            placed.append(call or _Member(position, request, call_id=named))
    return placed


def _steps(members: Sequence[_Member]) -> list[_Step]:
    """The members as steps, in step order."""
    steps: list[_Step] = []
    open_steps: dict[int, _Step] = {}
    for member in members:
        if member.alone:
            open_steps = {}
            steps.append(_Step([member]))
            continue
        step = open_steps.get(member.request)
        if step is None:
            step = open_steps[member.request] = _Step()
        if not step.members:
            # A request's step takes its place when the block it is in ends:
            # requests in the order first seen, which is the order appended here.
            steps.append(step)
        step.members.append(member)
    return steps


def codex_step_keys(
    records: Sequence[Any], own: Sequence[bool], keys: Sequence[str]
) -> dict[int, StepKey]:
    """Each member record's position, and each placing output's -> its step's number and primary record.

    The module docstring has the rule.

    ``own`` flags the rollout's own records (an inherited prefix is not
    read), and ``keys`` is each record's id, parallel to ``records``.
    """
    by_call: dict[str, str] = {}
    for position, record in enumerate(records):
        entry = json_object(record)
        if not own[position] or entry is None:
            continue
        payload = json_object(entry.get("payload"))
        if entry.get("type") != "response_item" or payload is None:
            continue
        call_id = payload.get("call_id")
        kind = payload.get("type")
        keyed = isinstance(kind, str) and kind not in _UNKEYED and kind != _WEB_SEARCH
        if isinstance(call_id, str) and call_id and keyed:
            by_call.setdefault(call_id, keys[position])

    result: dict[int, StepKey] = {}
    taken: set[str] = set()
    for number, step in enumerate(_steps(_members(records, own)), start=1):
        call_ids = sorted({m.call_id for m in step.members if m.call_id is not None})
        primary: str | None = None
        if step.members[0].alone:
            primary = keys[step.members[0].position]
        elif call_ids and call_ids[0] in by_call:
            primary = by_call[call_ids[0]]
        else:
            first = min(
                (m.position for m in step.members if m.call_id is None and not m.alone),
                default=None,
            )
            primary = keys[first] if first is not None else None
        if primary is not None:
            if primary in taken:
                primary = None
            else:
                taken.add(primary)
        key = StepKey(number, primary)
        for member in step.members:
            result.setdefault(member.position, key)
            if member.output is not None:
                result.setdefault(member.output, key)
    return result


__all__ = ["codex_step_keys"]

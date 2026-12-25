# SPDX-License-Identifier: Apache-2.0

"""What a Codex rollout says about its calls, read once before any event is written.

The emitter (:mod:`atif_converter.domain.v2.codex`) writes one event per raw
record, in file order. Four things about a record are only known from records
that come later, so this module reads the rollout first and hands the emitter
a :class:`CallPlan`:

**The response id of a model call.** A ``token_usage_record`` carries the
provider's ``response_id`` and is written when the response ends, after the
items of that response. Every reasoning item, assistant message and tool call
since the previous call ended gets that id, so the consolidator puts them in
one step however the records interleave. A rollout without those records
gets no response id: nothing is invented. A response id names one response.
A record that states the id of a response an earlier record ended is that
response's record written again when no item waits, and it ends nothing: the
first record's usage stands. With items waiting it ends their call like any
other record and states no response id for it, so the consolidator keeps the
two calls apart.

**Where a model call ends, and its usage.** A call ends at its
``token_usage_record``, or, where no record ends it, at the first
``token_count`` event after its items whose running total moved. Codex
also writes ``token_count`` events whose totals did not change, and such a
repeat ends nothing. Nor does the event of a call a record ended. Codex
writes one event for each response, in the order of the responses, and an
event can arrive after the next response began or after its record. So an
event is the event of the oldest record still waiting for one that states
the same counts, whichever members each of the two blocks spells out, and
it ends nothing. A ``token_count`` that states the counts of no waiting
record, written before any item of a later response, is the event of the
oldest record still waiting and states that call's usage in place of the
record's, so each step's metrics are written once and each response is
counted once. Until a rollout's first ``token_usage_record``, a
``token_count`` whose total moved while no item waits is a response none
of whose items the emitter models (a ``tool_search_call``, say): it ends a
call without items, so the tokens it states are counted. A record that is
a ``user`` or ``system`` step (a message that is not the assistant's, a
compaction, an ``error`` event) ends the call open before it with no
usage: usage written after it belongs to what the model produced after it.

**The action a record belongs to.** ATIF asks for an ``action_id`` that is
unique in its trajectory, and a rollout can use one ``call_id`` for several
calls. The first call of an id keeps it; the *n*-th gets ``<call_id>#<n>``.
An output answers the oldest call of its id that has no output yet (a
``custom_tool_call_output`` a ``custom_tool_call`` first, a
``function_call_output`` a ``function_call`` first), else the newest call of
that id, else it declares an action of its own. A call record
with no ``call_id`` is named by its record id.

**What a code-mode script ran.** ``exec`` (a ``custom_tool_call`` whose input
is JavaScript) calls other tools from inside the script. The rollout records
each as an ``item_completed`` event (``CommandExecution`` or ``McpToolCall``)
with an id of its own and no link to the script, between the script's call
and its output. An item that completes while exactly one script of its turn
is open is that script's; an item that could be two scripts' makes both
ambiguous, and an ambiguous script claims none. A script is open until its
output, or until its turn ends without one: a script left unanswered when a
turn begins, is aborted or is undone claims no later item, whether or not
its call names its turn. The script's own outcome is
its header (``Script completed``, ``Script failed``, ``Script running``)
folded with what its items said: it errored when the header says so or an
item failed, and its exit code is the first non-zero one its commands
reported, else 0, else absent when it ran no command.

A call's outcome otherwise comes from its completed item (the item's id is
the ``call_id``), then from the ``Process exited with code N`` / ``Exit code:
N`` header or the legacy ``metadata.exit_code`` of its output. Any statement
of failure wins, and the item's exit code outranks the header's. A call
with more than one output failed when any of them says so, and its exit
code is the first that is not zero, else the first stated.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Final

from atif_converter.domain.codex_nested_calls import NESTED_CALL_ITEM_TYPES
from atif_converter.domain.v2.json_values import json_array

#: Codex's output headers that state an exit code, within the first lines.
_EXIT_RE: Final = re.compile(r"^(?:Process exited with code|Exit code:) (-?\d+)\b", re.MULTILINE)
#: How much of an output the header search reads, so an exit code printed
#: deep inside a command's own output is not taken for the process's.
_HEADER_CHARS: Final = 512
#: The first line of an ``exec`` script's output: how the script itself ended.
_SCRIPT_RE: Final = re.compile(r"\AScript (completed|failed|running)\b")

#: Codex's code-mode tool.
EXEC_TOOL: Final = "exec"
#: Where a call record names its turn.
_PASSTHROUGH_KEY: Final = "internal_chat_message_metadata_passthrough"

CALL_ITEM_TYPES: Final[frozenset[str]] = frozenset({"function_call", "custom_tool_call"})
OUTPUT_ITEM_TYPES: Final[frozenset[str]] = frozenset(
    {"function_call_output", "custom_tool_call_output"}
)
WEB_SEARCH_ITEM: Final = "web_search_call"
#: The three records Codex can write for one compaction: the record type that
#: holds the summary, the bare event, and the completed item.
COMPACTED_RECORD: Final = "compacted"
COMPACTED_EVENT: Final = "context_compacted"
COMPACTION_ITEM: Final = "ContextCompaction"
#: The events, beside a message that is not the assistant's, that are a ``system`` step.
_SYSTEM_STEP_EVENTS: Final[frozenset[str]] = frozenset({COMPACTED_EVENT, "error"})
#: Completed items whose only outcome signal is a ``status``.
_STATUS_ITEM_TYPES: Final[frozenset[str]] = frozenset({"FileChange", "CollabAgentToolCall"})


@dataclass(frozen=True, slots=True)
class Outcome:
    """How a call ended, as far as the rollout says."""

    errored: bool | None
    exit_code: int | None


@dataclass(frozen=True, slots=True)
class Closing:
    """The end of one model call: where its metrics come from."""

    #: The provider's id for the response, or ``None`` when the rollout states none.
    response_id: str | None
    #: The raw usage block.
    usage: Any
    #: How many tool calls the response made.
    actions: int
    #: The record closes a call none of whose items the rollout holds.
    without_items: bool


@dataclass(slots=True)
class CallPlan:
    """What the emitter needs to know about a record before it reaches it, by record position."""

    #: Model-output and nested-item records -> the response id of their call.
    response_ids: dict[int, str] = field(default_factory=dict[int, str])
    #: Call, output, web-search and approval records -> the action they declare or update.
    action_ids: dict[int, str] = field(default_factory=dict[int, str])
    #: Output records that answer no call the rollout holds, and so declare an action.
    orphan_outputs: set[int] = field(default_factory=set[int])
    #: ``item_completed`` records of a script's nested calls -> the script's action id.
    nested_parents: dict[int, str] = field(default_factory=dict[int, str])
    #: Action id -> how the call ended.
    outcomes: dict[str, Outcome] = field(default_factory=dict[str, Outcome])
    #: ``token_usage_record`` and ``token_count`` records that end a model call.
    closings: dict[int, Closing] = field(default_factory=dict[int, Closing])


def _obj(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _refuse_constant(literal: str) -> Any:
    raise ValueError(literal)


def _finite_float(literal: str) -> float:
    number = float(literal)
    if not math.isfinite(number):
        raise ValueError(literal)
    return number


def strict_loads(text: Any) -> Any:
    """``text`` parsed as RFC 8259 JSON, which has no ``NaN``, no ``Infinity`` and no number past a float's range.

    Python's parser reads all three, and ATIF refuses a document that holds
    one. Text a model or a tool wrote is parsed with this, so such text is
    not JSON to the emitter and takes the caller's path for text that is not.

    Raises
    ------
        ValueError: ``text`` is not JSON, or holds a number that is not finite.
        TypeError: ``text`` is not a string.
    """
    return json.loads(text, parse_constant=_refuse_constant, parse_float=_finite_float)


#: The counts of a usage block that say how large a response was. ``total_tokens``
#: is their sum, and a block may leave it or a zero count out.
_USAGE_COUNTS: Final = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
)


def _same_counts(left: Any, right: Any) -> bool:
    """Whether two usage blocks state the same response: equal counts, an absent one read as zero."""
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False
    one: dict[str, Any] = left
    other: dict[str, Any] = right
    return one == other or all(
        (one.get(name) or 0) == (other.get(name) or 0) for name in _USAGE_COUNTS
    )


def _counts_tokens(usage: dict[str, Any]) -> bool:
    """Whether a usage block states a token: Codex also writes blocks of zeros, which are no response."""
    return any(
        isinstance(count, int) and not isinstance(count, bool) and count > 0
        for name, count in usage.items()
        if name != "total_tokens"
    )


def _parse_int(text: str) -> int | None:
    try:
        return int(text)
    except ValueError:
        return None


def _command_outcome(item: dict[str, Any]) -> Outcome:
    status = item.get("status")
    exit_code = _int(item.get("exit_code"))
    errored: bool | None = None
    if status == "failed" or (exit_code is not None and exit_code != 0):
        errored = True
    elif status == "completed" or exit_code == 0:
        errored = False
    return Outcome(errored=errored, exit_code=exit_code)


def _status_outcome(item: dict[str, Any], *, mcp: bool) -> Outcome | None:
    status = item.get("status")
    result = item.get("result")
    failed_result = (
        mcp and isinstance(result, dict) and (result.get("isError") is True or "Err" in result)
    )
    if status == "failed" or failed_result:
        return Outcome(errored=True, exit_code=None)
    if status == "completed":
        return Outcome(errored=False, exit_code=None)
    return None


def item_outcome(item: dict[str, Any]) -> Outcome | None:
    """What a completed tool item says about the call it belongs to."""
    item_type = item.get("type")
    if item_type == "CommandExecution":
        return _command_outcome(item)
    if item_type == "McpToolCall":
        return _status_outcome(item, mcp=True)
    if isinstance(item_type, str) and item_type in _STATUS_ITEM_TYPES:
        return _status_outcome(item, mcp=False)
    return None


def _combine(primary: Outcome, fallback: Outcome) -> Outcome:
    """Two statements about one call: any failure wins, ``primary``'s exit code first."""
    if primary.errored is True or fallback.errored is True:
        errored: bool | None = True
    else:
        errored = primary.errored if primary.errored is not None else fallback.errored
    exit_code = primary.exit_code if primary.exit_code is not None else fallback.exit_code
    return Outcome(errored=errored, exit_code=exit_code)


def _fold(first: Outcome, later: Outcome) -> Outcome:
    """Two outputs of one call: any failure wins, and the first exit code that is not zero."""
    if first.errored is True or later.errored is True:
        errored: bool | None = True
    else:
        errored = first.errored if first.errored is not None else later.errored
    codes = [code for code in (first.exit_code, later.exit_code) if code is not None]
    exit_code = next((code for code in codes if code != 0), codes[0] if codes else None)
    return Outcome(errored=errored, exit_code=exit_code)


def _output_text(output: Any) -> str | None:
    if isinstance(output, str):
        return output
    for item in json_array(output) or ():
        text = _obj(item).get("text")
        if isinstance(text, str):
            return text
    return None


def _legacy_metadata_outcome(output: str) -> Outcome | None:
    """``{"output": ..., "metadata": {"exit_code": N}}``, the older output shape.

    Only the integer is read, so a number elsewhere in the output that is not
    finite does not cost the call its exit code.
    """
    try:
        parsed = json.loads(output)
    except (json.JSONDecodeError, RecursionError):
        return None
    code = _int(_obj(_obj(parsed).get("metadata")).get("exit_code"))
    return None if code is None else Outcome(errored=code != 0, exit_code=code)


def _output_outcome(output: Any) -> Outcome | None:
    """The exit code a tool output's own header or legacy metadata states."""
    if isinstance(output, str) and output.startswith("{"):
        return _legacy_metadata_outcome(output)
    text = _output_text(output)
    match = _EXIT_RE.search(text[:_HEADER_CHARS]) if text is not None else None
    exit_code = _parse_int(match.group(1)) if match is not None else None
    return None if exit_code is None else Outcome(errored=exit_code != 0, exit_code=exit_code)


@dataclass(slots=True)
class _Script:
    """One ``exec`` call, from its call record to its output record."""

    action_id: str
    turn_id: str | None
    nested: list[Outcome] = field(default_factory=list[Outcome])
    #: Positions of the ``item_completed`` records of its nested calls.
    items: list[int] = field(default_factory=list[int])
    ambiguous: bool = False


def _script_outcome(output: Any, script: _Script) -> Outcome | None:
    text = _output_text(output)
    match = _SCRIPT_RE.match(text) if text is not None else None
    if match is None or match.group(1) == "running":
        return None
    failed = match.group(1) == "failed"
    if script.ambiguous:
        return Outcome(errored=True, exit_code=None) if failed else None
    codes = [outcome.exit_code for outcome in script.nested if outcome.exit_code is not None]
    exit_code = next((code for code in codes if code != 0), 0 if codes else None)
    errored = failed or any(outcome.errored is True for outcome in script.nested)
    return Outcome(errored=errored, exit_code=exit_code)


def is_model_output(record_type: Any, payload: dict[str, Any]) -> bool:
    """Whether a record is something the model produced in a response."""
    if record_type != "response_item":
        return False
    item_type = payload.get("type")
    if item_type == "message":
        return bool(payload.get("role") == "assistant")
    return isinstance(item_type, str) and (
        item_type in CALL_ITEM_TYPES or item_type in {"reasoning", WEB_SEARCH_ITEM}
    )


class _Planner:
    """One pass over a rollout's own records, in file order."""

    def __init__(self, keys: Sequence[str]) -> None:
        self.plan = CallPlan()
        self._keys = keys
        self._used: set[str] = set()
        #: Wanted id -> the ordinal its next action is tried under.
        self._next_ordinal: dict[str, int] = {}
        self._raw_ids: set[str] = set()
        #: Raw call id -> the newest action declared under it.
        self._newest: dict[str, str] = {}
        #: Raw call id -> its actions that have no output yet, oldest first, each
        #: with whether a ``custom_tool_call`` declared it.
        self._unanswered: dict[str, list[tuple[str, bool]]] = {}
        #: Every script by its action id, in file order, and the ones with no output yet.
        self._scripts: dict[str, _Script] = {}
        self._open_scripts: dict[str, _Script] = {}
        self._item_outcomes: dict[str, Outcome] = {}
        self._output_outcomes: dict[str, Outcome] = {}
        #: The open model call: its records, and the actions it declared.
        self._pending: list[int] = []
        self._pending_actions: list[str] = []
        self._action_response: dict[str, str] = {}
        self._previous_total: Any = None
        #: Whether a ``token_usage_record`` closed a call and no model output was written since.
        self._after_record = False
        #: The calls of this turn that a ``token_usage_record`` closed and whose
        #: ``token_count`` event has not arrived, oldest first, by where each closed.
        self._awaiting_event: list[int] = []
        #: The usage the last ``token_usage_record`` stated, or what replaced it.
        self._record_usage: Any = None
        #: The response ids the closings so far carry.
        self._closed_ids: set[str] = set()

    def _unique(self, wanted: str) -> str:
        """``wanted``, or ``wanted#<n>`` for the first *n* from 2 that names no action yet.

        The search for an id's next ordinal starts where its last one ended,
        so many calls on one ``call_id`` cost one probe each.
        """
        ordinal = self._next_ordinal.get(wanted, 1)
        action_id = wanted if ordinal == 1 else f"{wanted}#{ordinal}"
        while action_id in self._used:
            ordinal += 1
            action_id = f"{wanted}#{ordinal}"
        self._next_ordinal[wanted] = ordinal + 1
        self._used.add(action_id)
        return action_id

    # --- response items -----------------------------------------------------
    def model_output(self, position: int) -> None:
        self._pending.append(position)
        self._after_record = False

    def call(self, position: int, payload: dict[str, Any]) -> None:
        raw_id = _text(payload.get("call_id"))
        action_id = self._unique(raw_id or self._keys[position])
        self.plan.action_ids[position] = action_id
        self._pending_actions.append(action_id)
        if raw_id is not None:
            self._raw_ids.add(raw_id)
            self._newest[raw_id] = action_id
            custom = payload.get("type") == "custom_tool_call"
            self._unanswered.setdefault(raw_id, []).append((action_id, custom))
        if payload.get("type") == "custom_tool_call" and payload.get("name") == EXEC_TOOL:
            turn_id = _text(_obj(payload.get(_PASSTHROUGH_KEY)).get("turn_id"))
            script = _Script(action_id=action_id, turn_id=turn_id)
            self._scripts[action_id] = script
            self._open_scripts[action_id] = script

    def web_search(self, position: int) -> None:
        action_id = self._unique(self._keys[position])
        self.plan.action_ids[position] = action_id
        self._pending_actions.append(action_id)

    def output(self, position: int, payload: dict[str, Any]) -> None:
        raw_id = _text(payload.get("call_id"))
        waiting = self._unanswered.get(raw_id, []) if raw_id is not None else []
        if waiting:
            custom = payload.get("type") == "custom_tool_call_output"
            index = next((i for i, (_, declared) in enumerate(waiting) if declared == custom), 0)
            action_id, _ = waiting.pop(index)
        elif raw_id is not None and raw_id in self._newest:
            action_id = self._newest[raw_id]
        else:
            action_id = self._unique(raw_id or self._keys[position])
            self.plan.orphan_outputs.add(position)
            if raw_id is not None:
                self._raw_ids.add(raw_id)
                self._newest[raw_id] = action_id
        self.plan.action_ids[position] = action_id
        self._open_scripts.pop(action_id, None)
        script = self._scripts.get(action_id)
        outcome = (
            _script_outcome(payload.get("output"), script)
            if script is not None
            else _output_outcome(payload.get("output"))
        )
        if outcome is not None:
            known = self._output_outcomes.get(action_id)
            self._output_outcomes[action_id] = outcome if known is None else _fold(known, outcome)

    # --- events -------------------------------------------------------------
    def item_completed(self, position: int, payload: dict[str, Any]) -> None:
        item = _obj(payload.get("item"))
        item_id = item.get("id")
        outcome = item_outcome(item) if isinstance(item_id, str) else None
        if outcome is None or not isinstance(item_id, str):
            return
        if item_id in self._raw_ids:
            action_id = self._newest.get(item_id, item_id)
            known = self._item_outcomes.get(action_id)
            self._item_outcomes[action_id] = outcome if known is None else _combine(known, outcome)
            return
        turn_id = _text(payload.get("turn_id"))
        candidates = [
            script
            for script in self._open_scripts.values()
            if turn_id is None or script.turn_id is None or script.turn_id == turn_id
        ]
        if len(candidates) == 1:
            candidates[0].nested.append(outcome)
            if item.get("type") in NESTED_CALL_ITEM_TYPES:
                candidates[0].items.append(position)
        else:
            for script in candidates:
                script.ambiguous = True

    def turn_boundary(self) -> None:
        """A turn began, was aborted or was undone: a call still open then is over, and no later usage is its.

        Nor is a later item a script's that the turn left unanswered.
        """
        self._pending = []
        self._pending_actions = []
        self._after_record = False
        self._awaiting_event = []
        self._open_scripts.clear()

    def step_boundary(self) -> None:
        """A ``user`` or ``system`` step is written here: the items before it are not part of a later response."""
        self._pending = []
        self._pending_actions = []

    def approval(self, position: int, payload: dict[str, Any]) -> None:
        raw_id = _text(payload.get("call_id"))
        if raw_id is not None and raw_id in self._newest:
            self.plan.action_ids[position] = self._newest[raw_id]

    def _close(self, position: int, response_id: str | None, usage: Any) -> Closing:
        closing = Closing(
            response_id=response_id,
            usage=usage,
            actions=len(self._pending_actions),
            without_items=not self._pending,
        )
        self.plan.closings[position] = closing
        if response_id is not None:
            self._closed_ids.add(response_id)
            for pending in self._pending:
                self.plan.response_ids[pending] = response_id
            for action_id in self._pending_actions:
                self._action_response[action_id] = response_id
        self._pending = []
        self._pending_actions = []
        return closing

    def usage_record(self, position: int, payload: dict[str, Any]) -> None:
        if not isinstance(payload.get("usage"), dict):
            return
        response_id = _text(payload.get("response_id"))
        if response_id in self._closed_ids:
            if not self._pending:
                return
            response_id = None
        self._record_usage = payload.get("usage")
        self._close(position, response_id, self._record_usage)
        self._after_record = True
        self._awaiting_event.append(position)

    def _event_of_record(self, usage: dict[str, Any]) -> bool:
        """Whether ``usage`` is the event of a call a record closed, which it then states.

        The oldest waiting record with the same counts is the event's own, and
        no event of an older record comes after it. With no such record, an
        event written while no model output follows the last record states the
        oldest waiting record's call with other counts: events come in the
        order of the responses.
        """
        for index, closed_at in enumerate(self._awaiting_event):
            closed = self.plan.closings[closed_at]
            if _same_counts(closed.usage, usage):
                del self._awaiting_event[: index + 1]
                break
        else:
            if not self._after_record or not self._awaiting_event:
                return False
            closed_at = self._awaiting_event.pop(0)
            closed = self.plan.closings[closed_at]
        if closed.usage != usage and _counts_tokens(usage):
            self.plan.closings[closed_at] = replace(closed, usage=usage)
            if not self._awaiting_event:
                self._record_usage = usage
        return True

    def token_count(self, position: int, payload: dict[str, Any]) -> None:
        info = _obj(payload.get("info"))
        total = info.get("total_token_usage")
        usage = info.get("last_token_usage")
        repeat = isinstance(total, dict) and total == self._previous_total
        if isinstance(total, dict):
            self._previous_total = total
        if repeat or not isinstance(usage, dict) or not usage:
            return
        if self._event_of_record(usage):
            return
        if self._pending:
            if not _same_counts(usage, self._record_usage):
                self._close(position, None, usage)
        elif self._record_usage is None and _counts_tokens(usage):
            self._close(position, None, usage)

    # --- result -------------------------------------------------------------
    def finish(self, item_ids: dict[int, str]) -> CallPlan:
        plan = self.plan
        for action_id in sorted({*self._item_outcomes, *self._output_outcomes}):
            item = self._item_outcomes.get(action_id)
            output = self._output_outcomes.get(action_id)
            if item is None:
                chosen = output
            elif output is None:
                chosen = item
            else:
                chosen = _combine(item, output)
            if chosen is not None:
                plan.outcomes[action_id] = chosen
        taken = self._used | self._raw_ids
        for script in self._scripts.values():
            if script.ambiguous:
                continue
            response_id = self._action_response.get(script.action_id)
            for position in script.items:
                item_id = item_ids[position]
                if item_id in taken:
                    continue
                taken.add(item_id)
                plan.nested_parents[position] = script.action_id
                plan.action_ids[position] = item_id
                if response_id is not None:
                    plan.response_ids[position] = response_id
        return plan


def plan_calls(
    records: Sequence[Any],
    own: Sequence[bool],
    keys: Sequence[str],
    *,
    copied_end: int | None = None,
) -> CallPlan:
    """Read ``records`` once and say what the emitter must know ahead of each one.

    ``own`` marks the records that are the rollout's own (a sub-agent's
    inherited records are not read), and ``keys`` names each record the way
    ``edges.jsonl`` does. ``copied_end`` is the position of the first record
    after the ones a fork copied from its parent thread: what is open there
    is the parent's, and ends there as it does where a turn begins.
    """
    planner = _Planner(keys)
    item_ids: dict[int, str] = {}
    for position, record in enumerate(records):
        if position == copied_end:
            planner.turn_boundary()
        if not own[position] or not isinstance(record, dict):
            continue
        entry: dict[str, Any] = record
        payload = _obj(entry.get("payload"))
        record_type = entry.get("type")
        kind = payload.get("type")
        if record_type == "token_usage_record":
            planner.usage_record(position, payload)
        elif record_type == "event_msg":
            _plan_event(planner, position, kind, payload, item_ids)
        elif is_model_output(record_type, payload):
            planner.model_output(position)
            if isinstance(kind, str) and kind in CALL_ITEM_TYPES:
                planner.call(position, payload)
            elif kind == WEB_SEARCH_ITEM:
                planner.web_search(position)
        elif record_type == "response_item" and isinstance(kind, str) and kind in OUTPUT_ITEM_TYPES:
            planner.output(position, payload)
        elif record_type == COMPACTED_RECORD or (
            record_type == "response_item" and kind == "message"
        ):
            planner.step_boundary()
    return planner.finish(item_ids)


def _plan_event(
    planner: _Planner, position: int, kind: Any, payload: dict[str, Any], item_ids: dict[int, str]
) -> None:
    if not isinstance(kind, str):
        return
    if kind == "token_count":
        planner.token_count(position, payload)
    elif kind == "item_completed":
        item_id = _obj(payload.get("item")).get("id")
        if isinstance(item_id, str):
            item_ids[position] = item_id
        if _obj(payload.get("item")).get("type") == COMPACTION_ITEM:
            planner.step_boundary()
        planner.item_completed(position, payload)
    elif kind in {"task_started", "turn_started", "turn_aborted", "thread_rolled_back"}:
        planner.turn_boundary()
    elif kind in _SYSTEM_STEP_EVENTS:
        planner.step_boundary()
    elif "approval" in kind:
        planner.approval(position, payload)


__all__ = [
    "CALL_ITEM_TYPES",
    "COMPACTED_EVENT",
    "COMPACTED_RECORD",
    "COMPACTION_ITEM",
    "EXEC_TOOL",
    "OUTPUT_ITEM_TYPES",
    "WEB_SEARCH_ITEM",
    "CallPlan",
    "Closing",
    "Outcome",
    "is_model_output",
    "item_outcome",
    "plan_calls",
    "strict_loads",
]

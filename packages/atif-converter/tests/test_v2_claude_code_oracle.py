# SPDX-License-Identifier: Apache-2.0

"""The official ``claude-code`` adapter as the oracle of the Claude Code emitter.

Each synthetic session is converted twice: by this package's emitter (the
session as one unit, one trajectories document), and by the adapter built
into the official ``atif`` SDK, which converts one file at a time (the main
transcript, then each ``agent-*.jsonl`` under its original name). The two
outputs are compared by id: which trajectory each raw record's step is in,
how often each tool call is an action, the token totals, and the lineage of
each subagent.

Every difference found has to be one this module names, and each name is
classified:

``OURS_CARRIES_MORE``
    the emitter keeps something the raw log states and the official adapter
    does not write; the entry names the field.
``THEIRS_WRONG``
    the official output misstates the log; the entry says how, with the SDK
    file and line (``atif`` 2.0.0).

A difference no detector names fails the test, and so does a fixture whose
differences are not exactly the ones listed for it: a difference where the
emitter is the wrong one is fixed, never listed.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from v2_claude_code_fixtures import FIXTURES, Document, Record, Session, read_document

from atif_converter.application.emit_claude_code import emit_claude_code_v2
from atif_converter.infrastructure.atif_sdk import strict_findings

OURS_CARRIES_MORE = {
    "meta_step": "a step for an isMeta user record, extensions is_meta / origin "
    "(dropped at atif/adapters/claude_code/translator.py:267)",
    "interruption_step": "the harness's interruption notice stays a user step beside the "
    "cancelled stop reason (atif/adapters/claude_code/steps.py:273 writes the stop reason only)",
    "parent_action_id": "trajectory.parent_action_id, from which the SDK derives parent_step_id "
    "(atif/adapters/claude_code/events.py:158 writes parent_trajectory_id and parent_reason only)",
    "subagent_overlay": "action.canonical.subagent.trajectory_id from the sidecar's toolUseId "
    "(atif/adapters/claude_code/norm.py:91 reads toolUseResult.agentId only)",
    "approval": "action.approval from the record's permissionDecision (never read by the adapter)",
    "cost": "metrics.cost_usd with cost_source estimated (the adapter prices nothing)",
}

THEIRS_WRONG = {
    "compaction_two_steps": "one compaction is two system steps, and the summary's is stamped "
    "before the boundary's it follows, which --strict reports as chronology-inversion "
    "(atif/adapters/claude_code/events.py:259 and steps.py:288 each open a step)",
    "copied_history": "a fork's transcript is converted as if its copy of the parent's history "
    "were its own: steps, actions and tokens counted once per file "
    "(atif/adapters/claude_code/translator.py:317 translates one file with no view of the others)",
    "nested_parent": "a nested subagent's parent_trajectory_id is the session, not the subagent "
    "whose transcript holds the spawning call (atif/adapters/claude_code/norm.py:232)",
    "line_separator": "a JSONL line that holds U+2028 or U+2029 inside a string is split in two "
    "and both halves are dropped: the record's call and tokens are lost "
    "(atif/adapters/_common/_helpers.py:248 uses str.splitlines)",
    "repeated_result": "a second result for one call is appended to the first one's output, so "
    "the action's output is text the tool never returned as one result "
    "(atif/consolidation.py:986 appends every update's output; the emitter keeps the first)",
    "fails_strict": "the adapter's own output does not pass atif validate --strict",
}

#: The differences each fixture shows. Anything else, and anything missing, fails.
EXPECTED: dict[str, frozenset[str]] = {
    "plain_exchange": frozenset({"approval", "cost"}),
    "split_response": frozenset({"cost"}),
    "subagent_with_sidecar": frozenset({"parent_action_id", "cost"}),
    "nested_subagent": frozenset({"parent_action_id", "nested_parent", "cost"}),
    "copied_history": frozenset({"parent_action_id", "nested_parent", "copied_history", "cost"}),
    "rewind": frozenset({"cost"}),
    "retry": frozenset({"cost"}),
    "compaction": frozenset({"compaction_two_steps", "fails_strict", "cost"}),
    "meta_and_origin": frozenset({"meta_step", "cost"}),
    "api_error": frozenset({"cost"}),
    "approval_and_rejection": frozenset({"approval", "cost"}),
    "images": frozenset({"cost"}),
    "orphan_result": frozenset({"repeated_result", "cost"}),
    "synthetic_response": frozenset({"interruption_step", "cost"}),
    "line_separator_in_input": frozenset({"line_separator", "cost"}),
    "repeated_uuid": frozenset({"cost"}),
    "workflow_run": frozenset({"parent_action_id", "cost"}),
    "backward_clock": frozenset({"fails_strict", "cost"}),
    "queued_meta_continued": frozenset({"meta_step", "cost"}),
    "queued_meta_dead_end": frozenset({"meta_step", "cost"}),
}

_SEPARATORS = "\u2028\u2029"
_INTERRUPTIONS = {"[Request interrupted by user]", "[Request interrupted by user for tool use]"}
_TOTALS = (
    "total_input_tokens",
    "total_output_tokens",
    "total_cache_read_tokens",
    "total_cache_write_tokens",
)


@dataclass(slots=True)
class Side:
    """One adapter's output for a session, by id."""

    #: Trajectory id -> its record.
    trajectories: dict[str, Record] = field(default_factory=dict[str, Record])
    #: Event id -> the trajectory and source of each of its own steps that holds it.
    events: dict[str, list[tuple[str, str]]] = field(
        default_factory=dict[str, list[tuple[str, str]]]
    )
    #: Action id -> the trajectory that holds it.
    homes: dict[str, str] = field(default_factory=dict[str, str])
    actions: Counter[str] = field(default_factory=Counter[str])
    names: dict[str, str] = field(default_factory=dict[str, str])
    tokens: Counter[str] = field(default_factory=Counter[str])
    approvals: int = 0
    overlays: set[str] = field(default_factory=set[str])
    priced: int = 0
    strict: int = 0

    def add(self, document: Document) -> None:
        self.trajectories.update(document.trajectories)
        for trajectory_id, steps in document.steps.items():
            for step in steps:
                if step.get("original_trajectory_id") is not None:
                    continue
                ids = set(step.get("event_ids", ()))
                metrics = step.get("metrics", {})
                self.priced += "cost_usd" in metrics
                for total in _TOTALS:
                    self.tokens[total] += metrics.get(total.removeprefix("total_"), 0)
                for action in step.get("actions", ()):
                    ids.update(action.get("event_ids", ()))
                    self.actions[action["action_id"]] += 1
                    self.names[action["action_id"]] = action["name"]
                    self.homes.setdefault(action["action_id"], trajectory_id)
                    self.approvals += "approval" in action
                    child = action.get("canonical", {}).get("subagent", {}).get("trajectory_id")
                    if child is not None:
                        self.overlays.add(action["action_id"])
                for event_id in ids:
                    self.events.setdefault(event_id, []).append((trajectory_id, step["source"]))


def _official(main: Path) -> Side:
    """The official adapter over the main transcript and every ``agent-*.jsonl`` beside it."""
    from atif import adapters

    side = Side()
    files = [main, *sorted((main.parent / main.stem).rglob("agent-*.jsonl"))]
    for position, source in enumerate(files):
        destination = main.parent / f"official-{position}.atif.jsonl"
        adapters.convert(source, destination, from_format="claude-code")
        document = destination.read_bytes()
        side.strict += len(strict_findings(document))
        side.add(read_document(document))
    return side


def _ours(main: Path) -> Side:
    conversion, _report = emit_claude_code_v2(main)
    assert conversion.findings == ()
    side = Side()
    side.add(read_document(conversion.trajectories_document))
    return side


def _kind(record: Record) -> str:
    """What a raw record is, as far as a difference's class depends on it."""
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if record.get("type") == "user" and record.get("isMeta") is True:
        return "meta"
    if isinstance(content, list) and [b.get("text") for b in content if "text" in b] in (
        [marker] for marker in _INTERRUPTIONS
    ):
        return "interruption"
    if any(mark in json.dumps(message, ensure_ascii=False) for mark in _SEPARATORS):
        return "line_separator"
    return str(record.get("type"))


def _step_records(session: Session) -> dict[str, tuple[Record, int]]:
    """Each step-making record by ``uuid``: its first occurrence, and how many files hold it."""
    found: dict[str, tuple[Record, int]] = {}
    for records in (session.main, *(v for k, v in session.side.items() if "agent-" in k)):
        seen: set[str] = set()
        for record in records:
            kind, uuid = record.get("type"), record.get("uuid")
            makes_step = kind in {"user", "assistant"} or (
                kind == "system" and record.get("subtype") in {"compact_boundary", "api_error"}
            )
            if not makes_step or uuid is None or uuid in seen:
                continue
            seen.add(uuid)
            first, files = found.get(uuid, (record, 0))
            found[uuid] = (first, files + 1)
    return found


def _answered_calls(record: Record) -> list[str]:
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [
        block["tool_use_id"]
        for block in (content if isinstance(content, list) else ())
        if isinstance(block, dict) and block.get("type") == "tool_result"
    ]


def _official_only(record: Record, ours: Side, placed: list[tuple[str, str]]) -> str:
    """Why only the official output holds a record: all it has is results the emitter did not write.

    ``placed`` is where the official output holds it. In another trajectory
    than the one the emitter gave the call, it is a result of copied history.
    """
    calls = _answered_calls(record)
    if calls and all(call_id in ours.homes for call_id in calls):
        homes = {ours.homes[call_id] for call_id in calls}
        elsewhere = {trajectory for trajectory, _source in placed} != homes
        return "copied_history" if elsewhere else "repeated_result"
    return f"official only: {_kind(record)}"


def _record_differences(session: Session, ours: Side, theirs: Side) -> set[str]:
    named = {**OURS_CARRIES_MORE, **THEIRS_WRONG}
    found: set[str] = set()
    for uuid, (record, _files) in _step_records(session).items():
        mine, others = ours.events.get(uuid, []), theirs.events.get(uuid, [])
        kind = _kind(record)
        if mine and not others:
            label = {"meta": "meta_step"}.get(kind, kind)
            found.add(label if label in named else f"ours only: {kind}")
        elif others and not mine:
            found.add(_official_only(record, ours, others))
        elif len(others) > len(mine):
            copied = len({trajectory for trajectory, _source in others}) > 1
            found.add("copied_history" if copied else f"official twice: {kind}")
        elif mine and set(mine) != set(others):
            moved = {trajectory for trajectory, _ in mine} != {
                trajectory for trajectory, _ in others
            }
            if kind == "interruption" and not moved:
                found.add("interruption_step")
            else:
                found.add(f"another step: {kind} {mine} {others}")
    return found


def _compaction_differences(session: Session, ours: Side, theirs: Side) -> set[str]:
    """Whether a boundary and its summary are one step: both sides hold both ids either way."""
    pairs = [
        (record["uuid"], later["uuid"])
        for index, record in enumerate(session.main)
        if record.get("subtype") == "compact_boundary"
        for later in session.main[index + 1 :]
        if later.get("isCompactSummary")
    ]
    found: set[str] = set()
    for boundary, summary in pairs:
        assert ours.events[boundary] == ours.events[summary]
        assert len(ours.events[boundary]) == 1
        if theirs.events.get(boundary) and theirs.events.get(summary):
            found.add("compaction_two_steps")
    return found


def _action_differences(ours: Side, theirs: Side, separated: set[str]) -> set[str]:
    found: set[str] = set()
    for action_id in set(ours.actions) | set(theirs.actions):
        mine, others = ours.actions[action_id], theirs.actions[action_id]
        assert mine <= 1, action_id
        lost_line = action_id in separated
        if mine and not others:
            found.add("line_separator" if lost_line else f"action ours only: {action_id}")
        elif others and not mine:
            found.add(f"action official only: {action_id}")
        elif others > mine:
            found.add("copied_history")
        elif ours.names[action_id] != theirs.names[action_id]:
            found.add("line_separator" if lost_line else f"action name: {action_id}")
    return found


def _lineage_differences(ours: Side, theirs: Side) -> set[str]:
    found: set[str] = set()
    if set(ours.trajectories) != set(theirs.trajectories):
        found.add(f"trajectories: {sorted(set(ours.trajectories) ^ set(theirs.trajectories))}")
    for trajectory_id, mine in ours.trajectories.items():
        other = theirs.trajectories.get(trajectory_id, {})
        if mine.get("parent_reason") != other.get("parent_reason"):
            found.add(f"parent_reason: {trajectory_id}")
        if mine.get("parent_action_id") is not None and other.get("parent_action_id") is None:
            found.add("parent_action_id")
        if mine.get("parent_reason") == "subagent" and (
            mine.get("parent_trajectory_id") != other.get("parent_trajectory_id")
        ):
            found.add("nested_parent")
    return found


def differences(session: Session, main: Path) -> set[str]:
    """Every named difference between the two adapters' outputs for ``session``."""
    ours, theirs = _ours(main), _official(main)
    separated = {
        block["id"]
        for record in session.main
        if record.get("type") == "assistant" and _kind(record) == "line_separator"
        for block in record["message"]["content"]
        if block.get("type") == "tool_use"
    }
    found = _record_differences(session, ours, theirs)
    found |= _compaction_differences(session, ours, theirs)
    found |= _action_differences(ours, theirs, separated)
    found |= _lineage_differences(ours, theirs)
    if ours.tokens != theirs.tokens and not found & {"copied_history", "line_separator"}:
        found.add(f"tokens: {dict(ours.tokens)} {dict(theirs.tokens)}")
    if ours.approvals != theirs.approvals:
        found.add("approval" if ours.approvals > theirs.approvals else "approval official only")
    if ours.overlays != theirs.overlays:
        found.add(
            "subagent_overlay" if ours.overlays > theirs.overlays else "overlay official only"
        )
    if ours.priced and not theirs.priced:
        found.add("cost")
    if theirs.strict:
        found.add("fails_strict")
    return found


def test_every_named_difference_is_classified_once() -> None:
    assert not set(OURS_CARRIES_MORE) & set(THEIRS_WRONG)
    named = set(OURS_CARRIES_MORE) | set(THEIRS_WRONG)
    assert set().union(*EXPECTED.values()) <= named
    assert sorted(EXPECTED) == sorted(FIXTURES)


@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_the_differences_from_the_official_adapter_are_the_classified_ones(
    name: str, tmp_path: Path
) -> None:
    session = FIXTURES[name]()
    found = differences(session, session.write(tmp_path))
    assert found == EXPECTED[name]


def test_the_official_adapter_loses_the_call_the_emitter_keeps(tmp_path: Path) -> None:
    """The scale comparison's missing calls: a line separator inside a JSON string."""
    session = FIXTURES["line_separator_in_input"]()
    main = session.write(tmp_path)
    ours, theirs = _ours(main), _official(main)
    assert ours.names == {"toolu_sep": "Write"}
    # The call's line is gone; its result's line survived and is an action of no known tool.
    assert theirs.names == {"toolu_sep": "tool_output"}
    assert ours.tokens["total_output_tokens"] > theirs.tokens["total_output_tokens"]

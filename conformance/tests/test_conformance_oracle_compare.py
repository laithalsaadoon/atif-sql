# SPDX-License-Identifier: Apache-2.0

"""The comparison of two trajectories documents, on documents small enough to read.

Each test writes the two sides by hand, changes one thing on one of them, and
asks for exactly the difference that change is: its check, its field and its
facts. The raw index is written by hand too, so a difference's ``record`` is
the name a test gave the record, and no session file is read.
"""

from __future__ import annotations

import json
from typing import Any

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
from atif_conformance.oracle.compare import compare
from atif_conformance.oracle.documents import DocumentError, read_side
from atif_conformance.oracle.raw import RawCall, RawIndex, RawRecord, parse_instant
from atif_converter.domain.agents import AgentSource

_SESSION = "session-1"
_CHILD = "session-1#sub-a1"

Record = dict[str, Any]


def _trajectory(trajectory_id: str = _SESSION, **fields: Any) -> Record:
    return {"type": "trajectory", "trajectory_id": trajectory_id, "trajectory": fields}


def _step(
    source: str, event_ids: list[str], trajectory_id: str = _SESSION, **fields: Any
) -> Record:
    step = {"source": source, "event_ids": event_ids, **fields}
    return {"type": "step", "trajectory_id": trajectory_id, "step": step}


def _action(action_id: str, name: str = "Bash", **fields: Any) -> Record:
    return {"action_id": action_id, "name": name, "event_ids": [], **fields}


def _document(*records: Record) -> bytes:
    return "".join(json.dumps(record) + "\n" for record in ({"type": "meta"}, *records)).encode()


def _metrics(**members: Any) -> Record:
    return {"input_tokens": 100, "output_tokens": 10, "cache_read_tokens": 50, **members}


def _session(*, agent_tokens: Record | None = None) -> list[Record]:
    """One prompt, one response with a shell call, in one trajectory."""
    shell = _action(
        "toolu_1",
        canonical={"type": "shell_command", "shell_command": {"command": "ls"}},
        event_ids=["a-1", "r-1"],
    )
    return [
        _trajectory(),
        _step("user", ["u-1"]),
        _step("agent", ["a-1"], metrics=agent_tokens or _metrics(), actions=[shell]),
    ]


def _raw(**records: str) -> RawIndex:
    """A Claude Code index in which each event id has the kind given, and one known call."""
    kinds = {"u-1": "user", "a-1": "assistant", "r-1": "tool-result", **records}
    index = RawIndex(AgentSource.CLAUDE_CODE)
    index.records = {
        event_id.replace("_", "-"): RawRecord(kind) for event_id, kind in kinds.items()
    }
    index.calls = {"toolu_1": RawCall()}
    return index


def _differences(ours: list[Record], theirs: list[Record], raw: RawIndex) -> list[Difference]:
    return compare(read_side([_document(*ours)]), read_side([_document(*theirs)]), raw)


def _same(found: list[Difference]) -> list[tuple[str, str, tuple[tuple[str, str], ...]]]:
    return [(item.check, item.field, item.facts) for item in found]


def test_two_sides_that_state_the_same_have_no_difference() -> None:
    assert _differences(_session(), _session(), _raw()) == []


def test_a_tool_call_this_side_dropped_is_an_action_only_the_official_side_holds() -> None:
    ours = _session()
    ours[2]["step"]["actions"] = []
    found = _differences(ours, _session(), _raw())
    assert (
        difference(CHECK_ACTIONS, "action", "toolu_1", side="theirs-only", record="call") in found
    )
    # The result's record went with the action, so the step no longer holds its event.
    assert _same(found) == [
        (
            CHECK_STEPS,
            "step",
            (("side", "theirs-only"), ("source", "agent"), ("record", "tool-result")),
        ),
        (CHECK_ACTIONS, "action", (("side", "theirs-only"), ("record", "call"))),
    ]


def test_a_step_only_this_side_holds_is_named_by_its_raw_record() -> None:
    ours = [*_session(), _step("user", ["m-1"])]
    found = _differences(ours, _session(), _raw(m_1="user-meta"))
    assert found == [
        difference(CHECK_STEPS, "step", "m-1", side="ours-only", source="user", record="user-meta")
    ]


def test_a_record_under_another_source_and_one_in_another_trajectory() -> None:
    theirs = _session()
    theirs[1]["step"]["source"] = "system"
    assert _differences(_session(), theirs, _raw()) == [
        difference(CHECK_STEPS, "source", "u-1", ours="user", theirs="system", record="user")
    ]
    moved = [*_session()[:2], _trajectory(_CHILD), _step("agent", ["a-1"], _CHILD)]
    kept = [*_session()[:2], _step("agent", ["a-1"]), _trajectory(_CHILD)]
    found = _differences(kept, moved, _raw())
    assert difference(CHECK_STEPS, "trajectory", "a-1", source="agent", record="assistant") in found


def test_a_record_several_files_hold_and_the_official_side_repeats_is_a_copy() -> None:
    raw = _raw()
    raw.records["u-1"] = RawRecord("user", files=2)
    theirs = [*_session(), _trajectory(_CHILD), _step("user", ["u-1"], _CHILD)]
    ours = [*_session(), _trajectory(_CHILD)]
    assert _differences(ours, theirs, raw) == [
        difference(CHECK_STEPS, "step", "u-1", side="theirs-more", source="user", record="copied")
    ]


def test_one_more_token_on_one_step_is_a_token_difference_and_nothing_else() -> None:
    ours = _session(agent_tokens=_metrics(input_tokens=101))
    assert _differences(ours, _session(), _raw()) == [
        difference(
            CHECK_TOKENS, "input_tokens", "a-1", relation="ours-more", theirs="set", condition="-"
        )
    ]


def test_a_count_the_official_side_does_not_state_is_told_from_one_it_states_lower() -> None:
    ours = _session(agent_tokens=_metrics(cache_write_tokens=7, cost_usd=0.01, response_id="r1"))
    found = _differences(ours, _session(), _raw())
    assert _same(found) == [
        (
            CHECK_TOKENS,
            "cache_write_tokens",
            (("relation", "ours-more"), ("theirs", "unset"), ("condition", "-")),
        ),
        (CHECK_TOKENS, "cost_usd", (("ours", "set"), ("theirs", "unset"))),
        (CHECK_TOKENS, "response_id", (("ours", "set"), ("theirs", "unset"), ("condition", "-"))),
    ]


def test_an_actions_typed_members_are_compared_one_by_one() -> None:
    ours = _session()
    action = ours[2]["step"]["actions"][0]
    action["canonical"]["shell_command"]["exit_code"] = 1
    action["approval"] = {"decision": "rejected"}
    action["errored"] = True
    found = _differences(ours, _session(), _raw())
    assert _same(found) == [
        (
            CHECK_ACTION_FIELDS,
            "exit_code",
            (("ours", "set"), ("theirs", "unset"), ("canonical", "shell_command")),
        ),
        (CHECK_ACTION_FIELDS, "approval", (("ours", "set"), ("theirs", "unset"))),
        (
            CHECK_ACTION_FIELDS,
            "errored",
            (("ours", "true"), ("theirs", "false"), ("decision", "rejected"), ("call", "tool")),
        ),
    ]


def test_an_unset_errored_is_false_and_another_overlay_kind_is_a_difference() -> None:
    theirs = _session()
    theirs[2]["step"]["actions"][0]["errored"] = False
    assert _differences(_session(), theirs, _raw()) == []
    theirs[2]["step"]["actions"][0]["canonical"] = {"type": "search", "search": {}}
    assert _same(_differences(_session(), theirs, _raw())) == [
        (CHECK_ACTION_FIELDS, "canonical.type", (("ours", "shell_command"), ("theirs", "search")))
    ]


def test_an_action_under_another_name_is_not_compared_member_by_member() -> None:
    theirs = _session()
    theirs[2]["step"]["actions"][0] = _action("toolu_1", "tool_output", event_ids=["a-1", "r-1"])
    assert _same(_differences(_session(), theirs, _raw())) == [
        (CHECK_ACTIONS, "name", (("theirs", "tool_output"), ("record", "call")))
    ]


def test_a_dropped_subagent_link_is_a_difference_in_the_parent_and_its_reason() -> None:
    spawn = _action("toolu_1", "Agent", event_ids=["a-1", "r-1"])
    linked = [
        _trajectory(),
        _step("agent", ["a-1"], actions=[spawn]),
        _trajectory(
            _CHILD,
            parent_trajectory_id=_SESSION,
            parent_reason="subagent",
            parent_action_id="toolu_1",
        ),
    ]
    unlinked = [*linked[:2], _trajectory(_CHILD)]
    assert _same(_differences(unlinked, linked, _raw())) == [
        (CHECK_TRAJECTORIES, "parent_reason", (("ours", "root"), ("theirs", "subagent"))),
        (
            CHECK_TRAJECTORIES,
            "parent_trajectory_id",
            (("relation", "theirs-only"), ("parent_reason", "root"), ("parent", "absent")),
        ),
        (
            CHECK_TRAJECTORIES,
            "parent_action_id",
            (("ours", "unset"), ("theirs", "set"), ("parent_reason", "root")),
        ),
    ]
    absent = linked[:2]
    assert _same(_differences(absent, linked, _raw())) == [
        (
            CHECK_TRAJECTORIES,
            "trajectory",
            (("side", "theirs-only"), ("parent_reason", "subagent"), ("record", "no-transcript")),
        )
    ]


def test_one_compaction_in_two_steps_is_a_compaction_difference() -> None:
    summary = {"summary": "kept"}
    ours = [_trajectory(), _step("system", ["b-1", "s-1"], compaction=summary)]
    theirs = [
        _trajectory(),
        _step("system", ["b-1"], compaction=summary),
        _step("system", ["s-1"], compaction=summary),
    ]
    raw = _raw(b_1="compact-boundary", s_1="compact-summary")
    assert _differences(ours, theirs, raw) == [
        difference(CHECK_COMPACTION, "steps", "b-1", ours="1", theirs="2")
    ]
    assert _differences(ours, theirs[:1], raw)[-1] == difference(
        CHECK_COMPACTION, "steps", "b-1", ours="1", theirs="0"
    )


def test_a_branchs_copies_of_its_parents_steps_are_not_a_sides_own() -> None:
    branch = [
        *_session(),
        _trajectory(f"{_SESSION}#retry-1", parent_trajectory_id=_SESSION, parent_reason="retry"),
        _step("user", ["u-1"], f"{_SESSION}#retry-1", original_trajectory_id=_SESSION),
    ]
    side = read_side([_document(*branch)])
    assert [step.event_ids for step in side.steps] == [("u-1",), ("a-1", "r-1")]
    assert _differences(branch, branch, _raw()) == []


def test_a_codex_step_is_tied_by_where_it_starts() -> None:
    def rollout(source: str) -> list[Record]:
        return [
            _trajectory(),
            _step(source, ["anything"], start_time="2026-01-01T00:00:01.000Z"),
            _step("agent", ["other"], start_time="2026-01-01T00:00:02Z", metrics=_metrics()),
        ]

    raw = RawIndex(AgentSource.CODEX)
    raw.records = {"msg_1": RawRecord("message-context"), "msg_2": RawRecord("message-assistant")}
    ours = rollout("system")
    ours[1]["step"]["event_ids"] = ["msg_1"]
    ours[2]["step"]["event_ids"] = ["msg_2"]
    theirs = rollout("user")
    theirs[1]["step"]["start_time"] = "2026-01-01T00:00:01Z"
    assert _differences(ours, theirs, raw) == [
        difference(CHECK_STEPS, "source", ours="system", theirs="user", record="message-context")
    ]
    # A step the official side holds alone is named by the records stamped at its start.
    inherited = RawRecord("message-user", inherited=True)
    instant = parse_instant("2026-01-01T00:00:00Z")
    assert instant is not None
    raw.instants = {instant: [inherited]}
    extra = [theirs[0], _step("user", ["cx-1"], start_time="2026-01-01T00:00:00.000Z"), *theirs[1:]]
    assert difference(
        CHECK_STEPS, "step", side="theirs-only", source="user", record="inherited"
    ) in _differences(ours, extra, raw)


def test_a_document_that_is_not_ndjson_of_objects_is_refused() -> None:
    for broken in (b"{not json}\n", b"[1, 2]\n"):
        try:
            read_side([broken])
        except DocumentError:
            continue
        raise AssertionError(broken)

# SPDX-License-Identifier: Apache-2.0

"""The comparison of two trajectories documents, on documents small enough to read.

Each test writes the two sides by hand, changes one thing on one of them, and
asks for exactly the difference that change is: its check, its field and its
facts. The raw index is written by hand too, so a difference's ``record`` is
the name a test gave the record, and no session file is read.

Where this side states a value the official side does not, the difference
says whether the value is the one the raw index holds. The tests at the end
plant a wrong value behind a difference an entry of the committed file
accepts, and ask that no entry accepts it.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from conformance_helpers import REPO_ROOT

from atif_conformance.oracle.classification import (
    CHECK_ACTION_FIELDS,
    CHECK_ACTIONS,
    CHECK_COMPACTION,
    CHECK_STEPS,
    CHECK_TOKENS,
    CHECK_TRAJECTORIES,
    Difference,
    difference,
    load_classification,
)
from atif_conformance.oracle.compare import compare
from atif_conformance.oracle.documents import DocumentError, read_side
from atif_conformance.oracle.raw import MAIN, RawCall, RawIndex, RawRecord, parse_instant
from atif_converter.domain.agents import AgentSource
from atif_converter.domain.v2 import EXTENSION_NAMESPACE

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
    """A Claude Code index in which each event id has the kind given, and one known call.

    The response ``a-1`` states the usage :func:`_metrics` gives a step.
    """
    kinds = {"u-1": "user", "a-1": "assistant", "r-1": "tool-result", **records}
    index = RawIndex(AgentSource.CLAUDE_CODE)
    index.records = {
        event_id.replace("_", "-"): RawRecord(kind) for event_id, kind in kinds.items()
    }
    index.records["a-1"] = RawRecord("assistant", tokens=_metrics(), response_id="msg_1")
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
    dropped = difference(
        CHECK_ACTIONS, "action", "toolu_1", side="theirs-only", ours="0", record="call"
    )
    assert dropped in found
    # The result's record went with the action, so the step no longer holds its event.
    assert _same(found) == [
        (
            CHECK_STEPS,
            "step",
            (
                ("side", "theirs-only"),
                ("ours", "0"),
                ("source", "agent"),
                ("record", "tool-result"),
            ),
        ),
        (CHECK_ACTIONS, "action", (("side", "theirs-only"), ("ours", "0"), ("record", "call"))),
    ]


def test_a_step_only_this_side_holds_is_named_by_its_raw_record() -> None:
    ours = [*_session(), _step("user", ["m-1"])]
    found = _differences(ours, _session(), _raw(m_1="user-meta"))
    assert found == [
        difference(
            CHECK_STEPS,
            "step",
            "m-1",
            side="ours-only",
            ours="1",
            source="user",
            record="user-meta",
        )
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
    raw.records["u-1"] = RawRecord("user", files=2, home=MAIN)
    theirs = [*_session(), _trajectory(_CHILD), _step("user", ["u-1"], _CHILD)]
    ours = [*_session(), _trajectory(_CHILD)]
    assert _differences(ours, theirs, raw) == [
        difference(
            CHECK_STEPS,
            "step",
            "u-1",
            side="theirs-more",
            ours="1",
            source="user",
            record="copied",
        )
    ]


def test_one_more_token_on_one_step_is_a_token_difference_and_nothing_else() -> None:
    ours = _session(agent_tokens=_metrics(input_tokens=101))
    assert _differences(ours, _session(), _raw()) == [
        difference(
            CHECK_TOKENS,
            "input_tokens",
            "a-1",
            relation="ours-more",
            ours="other",
            theirs="set",
            condition="-",
        )
    ]


def test_a_count_the_official_side_does_not_state_is_told_from_one_it_states_lower() -> None:
    stated = _metrics(cache_write_tokens=7, cost_usd=0.01, response_id="msg_1")
    raw = _raw()
    raw.records["a-1"] = RawRecord(
        "assistant", tokens=_metrics(cache_write_tokens=7), response_id="msg_1"
    )
    found = _differences(_session(agent_tokens=stated), _session(), raw)
    assert _same(found) == [
        (
            CHECK_TOKENS,
            "cache_write_tokens",
            (
                ("relation", "ours-more"),
                ("ours", "logged"),
                ("theirs", "unset"),
                ("condition", "-"),
            ),
        ),
        (CHECK_TOKENS, "cost_usd", (("ours", "set"), ("theirs", "unset"))),
        (
            CHECK_TOKENS,
            "response_id",
            (("ours", "logged"), ("theirs", "unset"), ("condition", "-")),
        ),
    ]


def test_an_actions_typed_members_are_compared_one_by_one() -> None:
    ours = _session()
    action = ours[2]["step"]["actions"][0]
    action["canonical"]["shell_command"]["exit_code"] = 1
    action["approval"] = {"decision": "rejected"}
    action["errored"] = True
    raw = _raw()
    raw.calls["toolu_1"] = RawCall(errored=True, decided=True)
    found = _differences(ours, _session(), raw)
    assert _same(found) == [
        (
            CHECK_ACTION_FIELDS,
            "exit_code",
            (("ours", "set"), ("theirs", "unset"), ("canonical", "shell_command")),
        ),
        (CHECK_ACTION_FIELDS, "approval", (("ours", "logged"), ("theirs", "unset"))),
        (
            CHECK_ACTION_FIELDS,
            "errored",
            (
                ("ours", "true"),
                ("theirs", "false"),
                ("decision", "rejected"),
                ("call", "tool"),
                ("log", "error"),
            ),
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
    raw = _raw()
    raw.spawned_by = {"a1": "toolu_1"}
    assert _same(_differences(absent, linked, raw)) == [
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
        CHECK_STEPS, "step", side="theirs-only", ours="0", source="user", record="inherited"
    ) in _differences(ours, extra, raw)


def test_a_document_that_is_not_ndjson_of_objects_is_refused() -> None:
    for broken in (b"{not json}\n", b"[1, 2]\n"):
        try:
            read_side([broken])
        except DocumentError:
            continue
        raise AssertionError(broken)


# --------------------------------------------------------------------------- a wrong value of ours
#
# Each test below states a difference an entry of the committed file accepts when this side's
# value is the one the log states, and the same difference with a value the log does not state.


def _accepted(agent: AgentSource, found: list[Difference]) -> list[str | None]:
    """The id of the committed entry that accepts each difference, or ``None``."""
    classification = load_classification(REPO_ROOT)
    return [
        accepted[0].id if (accepted := classification.entry_for(agent, item)) is not None else None
        for item in found
    ]


def _script_rollout(*children: Record) -> list[Record]:
    """A Codex rollout in which one ``exec`` script made ``children``."""
    script = _action("call_script", "exec", event_ids=["ctc_1"])
    return [
        _trajectory(),
        _step("agent", ["ctc_1"], start_time="2026-01-01T00:00:01Z", actions=[script, *children]),
    ]


def _child(action_id: str, parent: str = "call_script") -> Record:
    return _action(action_id, "exec_command", parent_action_id=parent)


def _script_index() -> RawIndex:
    """The log of :func:`_script_rollout`: the script ran one command, ``exec-0001``."""
    raw = RawIndex(AgentSource.CODEX)
    raw.records = {"ctc_1": RawRecord("call")}
    raw.calls = {"call_script": RawCall()}
    raw.nested = {"exec-0001": frozenset({"call_script"})}
    return raw


def test_a_scripts_own_call_is_nested_only_when_the_log_holds_its_completed_item() -> None:
    theirs = _script_rollout()
    found = _differences(_script_rollout(_child("exec-0001")), theirs, _script_index())
    assert found == [
        difference(
            CHECK_ACTIONS, "action", "exec-0001", side="ours-only", ours="1", record="nested"
        )
    ]
    assert _accepted(AgentSource.CODEX, found) == ["codex/nested-actions"]


@pytest.mark.parametrize(
    "children",
    [
        # A child the log holds no completed item for.
        [_child("exec-0001"), _child("invented")],
        # A child of a script that was not open when the item completed.
        [_child("exec-0001", parent="call_other")],
        # The log's item, written twice.
        [_child("exec-0001"), _child("exec-0001")],
    ],
)
def test_a_child_action_the_log_does_not_hold_is_not_accepted(children: list[Record]) -> None:
    ours = _script_rollout(*children)
    found = _differences(ours, _script_rollout(), _script_index())
    assert None in _accepted(AgentSource.CODEX, found)


def _exclusive_rollout(input_tokens: int) -> list[Record]:
    metrics = {"input_tokens": input_tokens, "output_tokens": 5, "cache_read_tokens": 900}
    return [
        _trajectory(),
        _step(
            "agent",
            ["msg_1", "token_usage_record:2"],
            start_time="2026-01-01T00:00:01Z",
            metrics=metrics,
        ),
    ]


def _exclusive_index() -> RawIndex:
    """A usage block whose ``input_tokens`` (100) leaves its 900 cache tokens out."""
    raw = RawIndex(AgentSource.CODEX)
    logged = {"input_tokens": 1000, "output_tokens": 5, "cache_read_tokens": 900}
    raw.records = {
        "msg_1": RawRecord("message-assistant"),
        "token_usage_record:2": RawRecord("usage-exclusive", order=1, tokens=logged),
    }
    return raw


def test_a_token_count_is_accepted_only_when_it_is_the_one_the_usage_block_states() -> None:
    theirs = _exclusive_rollout(900)
    found = _differences(_exclusive_rollout(1000), theirs, _exclusive_index())
    assert found == [
        difference(
            CHECK_TOKENS,
            "input_tokens",
            "msg_1",
            relation="ours-more",
            ours="logged",
            theirs="set",
            condition="usage-exclusive",
        )
    ]
    assert _accepted(AgentSource.CODEX, found) == ["codex/exclusive-input-tokens"]
    for wrong in (1900, 1_000_000):
        found = _differences(_exclusive_rollout(wrong), theirs, _exclusive_index())
        assert [dict(item.facts)["ours"] for item in found] == ["other"]
        assert _accepted(AgentSource.CODEX, found) == [None]


def test_a_count_on_a_step_whose_records_state_no_usage_is_not_accepted() -> None:
    raw = _exclusive_index()
    raw.records["token_usage_record:2"] = RawRecord("usage-exclusive", order=1)
    found = _differences(_exclusive_rollout(1000), _exclusive_rollout(900), raw)
    assert [dict(item.facts)["ours"] for item in found] == ["unread"]
    assert _accepted(AgentSource.CODEX, found) == [None]


def test_the_last_usage_a_steps_records_state_is_the_one_expected() -> None:
    raw = _exclusive_index()
    later = {"input_tokens": 1200, "output_tokens": 5, "cache_read_tokens": 900}
    raw.records["event_msg:3"] = RawRecord("usage-exclusive", order=2, tokens=later)
    ours = _exclusive_rollout(1200)
    ours[1]["step"]["event_ids"].append("event_msg:3")
    found = _differences(ours, _exclusive_rollout(900), raw)
    assert [dict(item.facts)["ours"] for item in found] == ["logged"]


def test_a_response_id_the_log_does_not_state_is_not_accepted() -> None:
    raw = RawIndex(AgentSource.CODEX)
    raw.records = {"token_usage_record:2": RawRecord("usage", response_id="resp_1")}

    def rollout(response_id: str | None) -> list[Record]:
        metrics = _metrics() if response_id is None else _metrics(response_id=response_id)
        return [
            _trajectory(),
            _step(
                "agent",
                ["token_usage_record:2"],
                start_time="2026-01-01T00:00:01Z",
                metrics=metrics,
            ),
        ]

    found = _differences(rollout("resp_1"), rollout(None), raw)
    assert _accepted(AgentSource.CODEX, found) == ["codex/response-id"]
    found = _differences(rollout("resp_9"), rollout(None), raw)
    assert [dict(item.facts)["ours"] for item in found] == ["other"]
    assert _accepted(AgentSource.CODEX, found) == [None]


def _copied(*, kept_in: str) -> tuple[list[Record], list[Record]]:
    """A record two transcripts hold: the official side has it twice, this side in ``kept_in``."""
    child = _trajectory(_CHILD, parent_trajectory_id=_SESSION, parent_reason="subagent")
    theirs = [_trajectory(), child, _step("user", ["u-1"]), _step("user", ["u-1"], _CHILD)]
    return [_trajectory(), child, _step("user", ["u-1"], kept_in)], theirs


def test_a_copied_record_is_accepted_only_in_the_transcript_it_belongs_to() -> None:
    raw = RawIndex(AgentSource.CLAUDE_CODE)
    raw.records = {"u-1": RawRecord("user", files=2, home=MAIN)}
    raw.transcripts = frozenset({"a1"})
    found = _differences(*_copied(kept_in=_SESSION), raw)
    assert _accepted(AgentSource.CLAUDE_CODE, found) == ["claude-code/copied-history"]
    found = _differences(*_copied(kept_in=_CHILD), raw)
    assert found == [
        difference(
            CHECK_STEPS,
            "step",
            "u-1",
            side="theirs-more",
            ours="1",
            source="user",
            record="copied-elsewhere",
        )
    ]
    assert _accepted(AgentSource.CLAUDE_CODE, found) == [None]
    # A log that does not settle where the record belongs accepts neither place.
    raw.records = {"u-1": RawRecord("user", files=2)}
    assert _accepted(AgentSource.CLAUDE_CODE, _differences(*_copied(kept_in=_SESSION), raw)) == [
        None
    ]


def test_a_copied_call_is_accepted_only_in_the_transcript_it_belongs_to() -> None:
    raw = RawIndex(AgentSource.CLAUDE_CODE)
    raw.records = {"a-1": RawRecord("assistant", files=2, home=MAIN)}
    raw.calls = {"toolu_1": RawCall(files=2, home=MAIN)}
    child = _trajectory(_CHILD, parent_trajectory_id=_SESSION, parent_reason="subagent")

    def call_in(*trajectory_ids: str) -> list[Record]:
        steps = [
            _step("agent", ["a-1"], trajectory_id, actions=[_action("toolu_1", event_ids=["a-1"])])
            for trajectory_id in trajectory_ids
        ]
        return [_trajectory(), child, *steps]

    theirs = call_in(_SESSION, _CHILD)
    kept = [item for item in _differences(call_in(_SESSION), theirs, raw) if item.field == "action"]
    assert _accepted(AgentSource.CLAUDE_CODE, kept) == ["claude-code/copied-history"]
    moved = [item for item in _differences(call_in(_CHILD), theirs, raw) if item.field == "action"]
    assert [dict(item.facts)["record"] for item in moved] == ["copied-elsewhere"]
    assert _accepted(AgentSource.CLAUDE_CODE, moved) == [None]


def test_a_record_this_side_holds_twice_is_not_the_step_an_entry_accepts() -> None:
    once = [*_session(), _step("user", ["m-1"])]
    twice = [*once, _step("user", ["m-1"])]
    raw = _raw(m_1="user-meta")
    assert _accepted(AgentSource.CLAUDE_CODE, _differences(once, _session(), raw)) == [
        "claude-code/meta-step"
    ]
    found = _differences(twice, _session(), raw)
    assert [dict(item.facts)["ours"] for item in found] == ["2"]
    assert _accepted(AgentSource.CLAUDE_CODE, found) == [None]


def _restated(extensions: Record | None = None) -> tuple[list[Record], list[Record]]:
    """A record stamped before the one it follows: this side states the earlier step's time."""

    def session(start_time: str, **fields: Any) -> list[Record]:
        return [
            _trajectory(),
            _step("user", ["u-1"], start_time="2026-01-01T00:00:05Z"),
            _step("user", ["u-2"], start_time=start_time, **fields),
        ]

    fields = {} if extensions is None else {"extensions": {EXTENSION_NAMESPACE: extensions}}
    return session("2026-01-01T00:00:05.000Z", **fields), session("2026-01-01T00:00:04Z")


def _clock_index() -> RawIndex:
    raw = RawIndex(AgentSource.CLAUDE_CODE)
    raw.records = {
        "u-1": RawRecord("user", instant=parse_instant("2026-01-01T00:00:05Z")),
        "u-2": RawRecord("user", instant=parse_instant("2026-01-01T00:00:04Z")),
    }
    return raw


@pytest.mark.parametrize(
    ("extensions", "recorded"),
    [
        (None, "absent"),
        ({"recorded_time": "2026-01-01T00:00:04.000Z"}, "kept"),
        ({"recorded_time": "2026-01-01T00:00:03Z"}, "other"),
    ],
)
def test_a_restated_step_time_says_whether_the_records_own_time_is_kept(
    extensions: Record | None, recorded: str
) -> None:
    found = _differences(*_restated(extensions), _clock_index())
    assert found == [
        difference(CHECK_STEPS, "start_time", "u-2", ours="later", recorded=recorded, record="user")
    ]


def test_steps_that_start_at_one_instant_written_two_ways_do_not_differ() -> None:
    ours = [_trajectory(), _step("user", ["u-1"], start_time="2026-01-01T00:00:05.000Z")]
    theirs = [_trajectory(), _step("user", ["u-1"], start_time="2026-01-01T00:00:05Z")]
    assert _differences(ours, theirs, _clock_index()) == []


def test_a_codex_step_with_a_recorded_time_is_tied_by_it() -> None:
    raw = RawIndex(AgentSource.CODEX)
    raw.records = {
        "msg_2": RawRecord("message-user", instant=parse_instant("2026-01-01T00:00:04Z"))
    }
    recorded = {EXTENSION_NAMESPACE: {"recorded_time": "2026-01-01T00:00:04Z"}}
    ours = [
        _trajectory(),
        _step("user", ["msg_2"], start_time="2026-01-01T00:00:05Z", extensions=recorded),
    ]
    theirs = [_trajectory(), _step("user", ["cx-2"], start_time="2026-01-01T00:00:04.000Z")]
    assert _differences(ours, theirs, raw) == [
        difference(
            CHECK_STEPS, "start_time", "msg_2", ours="later", recorded="kept", record="message-user"
        )
    ]


def _spawned(parent_action_id: str, parent_trajectory_id: str = _SESSION) -> list[Record]:
    grandchild = f"{_SESSION}#sub-b1"
    return [
        _trajectory(),
        _trajectory(_CHILD, parent_trajectory_id=_SESSION, parent_reason="subagent"),
        _trajectory(
            grandchild,
            parent_trajectory_id=parent_trajectory_id,
            parent_reason="subagent",
            parent_action_id=parent_action_id,
        ),
    ]


def test_a_subagents_links_are_accepted_only_when_they_are_the_ones_the_log_names() -> None:
    raw = RawIndex(AgentSource.CLAUDE_CODE)
    raw.transcripts = frozenset({"a1", "b1"})
    raw.spawned_by = {"b1": "toolu_9"}
    raw.parents = {"b1": "a1"}
    theirs = _spawned("toolu_9")
    del theirs[2]["trajectory"]["parent_action_id"]
    found = _differences(_spawned("toolu_9", _CHILD), theirs, raw)
    assert _accepted(AgentSource.CLAUDE_CODE, found) == [
        "claude-code/nested-parent",
        "claude-code/parent-action-id",
    ]
    # Another call, and another parent, than the ones the log names.
    found = _differences(_spawned("toolu_1", _CHILD), theirs, raw)
    assert _accepted(AgentSource.CLAUDE_CODE, found) == ["claude-code/nested-parent", None]
    raw.parents = {"b1": MAIN}
    found = _differences(_spawned("toolu_9", _CHILD), theirs, raw)
    assert dict(found[0].facts)["parent"] == "other-than-logged"
    assert _accepted(AgentSource.CLAUDE_CODE, found) == [None, "claude-code/parent-action-id"]


def test_a_subagent_no_spawn_result_names_is_not_the_one_an_entry_accepts() -> None:
    raw = RawIndex(AgentSource.CLAUDE_CODE)
    ours = [
        _trajectory(),
        _trajectory(_CHILD, parent_trajectory_id=_SESSION, parent_reason="subagent"),
    ]
    found = _differences(ours, [_trajectory()], raw)
    assert dict(found[0].facts)["record"] == "unnamed"
    assert _accepted(AgentSource.CLAUDE_CODE, found) == [None]
    raw.spawned_by = {"a1": "toolu_1"}
    assert _accepted(AgentSource.CLAUDE_CODE, _differences(ours, [_trajectory()], raw)) == [
        "claude-code/subagent-without-transcript"
    ]


def test_a_rollouts_lineage_is_accepted_only_when_its_session_meta_says_so() -> None:
    def rollout(**fields: Any) -> list[Record]:
        return [_trajectory(**fields)]

    ours = rollout(parent_reason="subagent", parent_trajectory_id="thread-1")
    theirs = rollout(parent_reason="fork", parent_trajectory_id="thread-1")
    raw = RawIndex(AgentSource.CODEX, lineage="subagent", parent_thread="thread-1")
    assert _accepted(AgentSource.CODEX, _differences(ours, theirs, raw)) == [
        "codex/subagent-lineage"
    ]
    raw = RawIndex(AgentSource.CODEX, lineage="fork", parent_thread="thread-1")
    found = _differences(ours, theirs, raw)
    assert dict(found[0].facts)["ours"] == "other-than-logged"
    assert _accepted(AgentSource.CODEX, found) == [None]


def test_an_approval_and_an_error_flag_carry_what_the_log_says_of_the_call() -> None:
    ours = _session()
    action = ours[2]["step"]["actions"][0]
    action["approval"] = {"decision": "rejected"}
    action["errored"] = True
    theirs = _session()
    theirs[2]["step"]["actions"][0]["approval"] = {"decision": "rejected"}
    raw = _raw()
    raw.calls["toolu_1"] = RawCall(errored=True, decided=True)
    found = _differences(ours, theirs, raw)
    assert _accepted(AgentSource.CLAUDE_CODE, found) == ["claude-code/rejected-call-errored"]
    # The result says the call did not fail, and this side says it did.
    raw.calls["toolu_1"] = RawCall(errored=False, decided=True)
    found = _differences(ours, theirs, raw)
    assert dict(found[0].facts)["log"] == "no-error"
    assert _accepted(AgentSource.CLAUDE_CODE, found) == [None]
    # An approval on a call whose result states no decision.
    raw.calls["toolu_1"] = RawCall(errored=True)
    found = _differences(ours, _session(), raw)
    assert [dict(item.facts)["ours"] for item in found if item.field == "approval"] == ["other"]


def test_the_nth_call_on_one_id_is_known_only_up_to_the_calls_the_rollout_makes() -> None:
    raw = RawIndex(AgentSource.CODEX)
    raw.calls = {"call_a": RawCall(calls=2)}
    assert raw.call_name("call_a#2") == "repeated-call-id"
    assert raw.call_name("call_a#3") == "unknown"
    assert raw.call_name("call_a#1") == "unknown"


def test_a_user_message_written_as_a_system_step_is_accepted_only_for_the_harnesss() -> None:
    def rollout(source: str, event_id: str) -> list[Record]:
        return [_trajectory(), _step(source, [event_id], start_time="2026-01-01T00:00:01Z")]

    ours, theirs = rollout("system", "msg_1"), rollout("user", "cx-1")
    raw = RawIndex(AgentSource.CODEX)
    # One whole fragment the harness writes, such as ``<turn_aborted>``.
    raw.records = {"msg_1": RawRecord("message-harness-context")}
    assert _accepted(AgentSource.CODEX, _differences(ours, theirs, raw)) == [
        "codex/injected-context-as-user"
    ]
    # A prompt that is one element of the person's own, such as ``<task>``.
    raw.records = {"msg_1": RawRecord("message-user")}
    found = _differences(ours, theirs, raw)
    assert found == [
        difference(CHECK_STEPS, "source", ours="system", theirs="user", record="message-user")
    ]
    assert _accepted(AgentSource.CODEX, found) == [None]


def test_a_sibling_trajectory_only_this_side_holds_is_not_accepted() -> None:
    """A ``rewind`` the official output does not make, for a result record that also holds text."""
    branch = f"{_SESSION}#rewind-1"
    ours = [
        *_session(),
        _trajectory(branch, parent_trajectory_id=_SESSION, parent_reason="rewind"),
        _step("user", ["i-1"], branch),
    ]
    theirs = [*_session(), _step("user", ["i-1"])]
    found = _differences(ours, theirs, _raw(i_1="user"))
    assert _same(found) == [
        (
            CHECK_TRAJECTORIES,
            "trajectory",
            (("side", "ours-only"), ("parent_reason", "rewind"), ("record", "-")),
        ),
        (CHECK_STEPS, "trajectory", (("source", "user"), ("record", "user"))),
    ]
    assert _accepted(AgentSource.CLAUDE_CODE, found) == [None, None]

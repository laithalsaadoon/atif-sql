# SPDX-License-Identifier: Apache-2.0

"""What a Claude Code step is called across its session, and what a record's own time is.

A step states its number in the session read as one transcript and, where it
is not the step's first event id, the record it is keyed by
(:mod:`atif_converter.domain.v2.claude_code_step_keys`), so that a session
converted again answers to the same numbers and record ids. The
sessions are hand-built, most in :mod:`v2_claude_code_fixtures`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from v2_claude_code_fixtures import (
    FIXTURES,
    SESSION_ID,
    Log,
    Session,
    at,
    subagent_path,
    text,
    tool_result,
    tool_use,
)

from atif_converter.application.emit_claude_code import emit_claude_code_v2
from atif_converter.domain.v2 import (
    EXTENSION_NAMESPACE,
    MEMBER_RECORDED_TIME,
    STEP_PRIMARY_UUID,
    STEP_SESSION_STEP_ID,
)
from atif_converter.domain.v2.claude_code_step_keys import (
    StepKey,
    claude_code_step_keys,
    flat_side_name,
    has_own_content,
    response_id_of,
)
from atif_converter.infrastructure.atif_sdk import strict_findings

V1 = "com.harborframework.v1"


def _steps(session: Session, root: Path) -> dict[str, list[dict[str, Any]]]:
    """Each trajectory's steps, in document order, with the document held to strict validation."""
    conversion, _ = emit_claude_code_v2(session.write(root))
    assert strict_findings(conversion.trajectories_document) == ()
    steps: dict[str, list[dict[str, Any]]] = {}
    for line in conversion.trajectories_document.split(b"\n"):
        record = json.loads(line) if line else {}
        if record.get("type") == "step":
            steps.setdefault(record["trajectory_id"], []).append(record["step"])
    return steps


def _ours(step: dict[str, Any]) -> dict[str, Any]:
    return step.get("extensions", {}).get(EXTENSION_NAMESPACE, {})


def _numbers(steps: list[dict[str, Any]]) -> list[int | None]:
    return [_ours(step).get(STEP_SESSION_STEP_ID) for step in steps]


class TestTheRule:
    def test_steps_are_numbered_in_timestamp_order_one_per_response(self) -> None:
        log = Log()
        late = log.user("u2", 9, "asked second, stamped first")
        late["timestamp"] = at(0)
        first = log.user("u1", 1, "first")
        log.assistant("a1", 2, [text("one")], message_id="msg_1", stop=None)
        log.assistant("a2", 3, [tool_use("toolu_1")], message_id="msg_1", stop="tool_use")
        log.user("r1", 4, [tool_result("toolu_1")])
        keys = claude_code_step_keys(log.records)
        assert keys.of_record(late) == StepKey(1, "u2")
        assert keys.of_record(first) == StepKey(2, "u1")
        assert keys.responses == {"msg_1": StepKey(3, "a1")}
        assert keys.orphans == {}

    @pytest.mark.parametrize("message_id", [7, ["a"], {"n": 1}, 1.5, True])
    def test_a_message_id_that_is_no_string_names_its_response_by_its_text(
        self, message_id: object
    ) -> None:
        log = Log()
        log.user("u1", 1, "go")
        first = log.assistant("a1", 2, [text("one")], message_id="msg_1", stop=None)
        second = log.assistant("a2", 3, [text("two")], message_id="msg_1")
        for record in (first, second):
            record["message"]["id"] = message_id
        keys = claude_code_step_keys(log.records)
        assert keys.responses == {str(message_id): StepKey(2, "a1")}
        assert response_id_of(first["message"]) == str(message_id)
        assert keys.of_response(response_id_of(second["message"]), second) == StepKey(2, "a1")

    @pytest.mark.parametrize("message_id", [None, "", 0, [], {}, False])
    def test_an_empty_message_id_names_no_response(self, message_id: object) -> None:
        log = Log()
        record = log.assistant("a1", 1, [text("one")], message_id="msg_1")
        record["message"]["id"] = message_id
        keys = claude_code_step_keys(log.records)
        assert keys.responses == {}
        assert response_id_of(record["message"]) is None
        assert keys.of_response(None, record) == StepKey(1, "a1")

    def test_a_uuid_is_read_once_and_side_files_follow_the_main_file_by_flat_name(self) -> None:
        main = Log()
        main.user("u1", 1, "go")
        side = Log(agent_id="aaa")
        copy = side.user("u1", 1, "go")
        own = side.user("s1", 1, "the subagent's task")
        keys = claude_code_step_keys(
            main.records, [(flat_side_name("session/subagents/agent-aaa.jsonl"), side.records)]
        )
        assert keys.of_record(copy) is None
        assert keys.of_record(own) == StepKey(2, "s1")
        assert flat_side_name("session/subagents/workflows/wf_1/agent-a.jsonl") == (
            "workflows__wf_1__agent-a.jsonl"
        )

    def test_a_result_with_no_call_is_a_step_only_when_it_names_its_tool(self) -> None:
        log = Log()
        named = {**tool_result("toolu_x", "late"), "name": "Bash"}
        record = log.user("r0", 1, [tool_result("toolu_gone", "lost"), named, text("and a note")])
        keys = claude_code_step_keys(log.records)
        assert keys.of_orphan(record, "toolu_gone") is None
        assert keys.of_orphan(record, "toolu_x") == StepKey(1, "r0")
        assert keys.of_record(record) == StepKey(2, "r0")

    def test_a_record_with_only_results_or_blank_text_has_no_content_of_its_own(self) -> None:
        assert not has_own_content([tool_result("toolu_1")])
        assert not has_own_content("  \n")
        assert not has_own_content([text(" ")])
        assert has_own_content([tool_result("toolu_1"), text("note")])
        assert has_own_content([{"type": "image", "source": {}}])


class TestSessionNumbers:
    def test_an_api_error_states_no_number_and_moves_none(self, tmp_path: Path) -> None:
        log = Log()
        log.user("u1", 1, "go")
        log.system("e1", 2, "api_error", error={"status": 529, "message": "Overloaded"})
        log.assistant("a1", 3, [text("done")], message_id="msg_1")
        steps = _steps(Session(main=log.records), tmp_path)[SESSION_ID]
        assert [step["source"] for step in steps] == ["user", "system", "agent"]
        assert _numbers(steps) == [1, None, 2]

    @pytest.mark.parametrize("message_id", [7, ["a"]])
    def test_a_response_whose_id_is_no_string_states_its_number(
        self, message_id: object, tmp_path: Path
    ) -> None:
        """The emitter reads the id as the numbered list does: one response, one numbered step."""
        log = Log()
        log.user("u1", 1, "go")
        first = log.assistant("a1", 2, [text("one")], message_id="msg_1", stop=None)
        second = log.assistant("a2", 3, [text("two")], message_id="msg_1")
        for record in (first, second):
            record["message"]["id"] = message_id
        steps = _steps(Session(main=log.records), tmp_path)[SESSION_ID]
        assert _numbers(steps) == [1, 2]
        assert steps[1]["event_ids"] == ["a1", "a2"]

    def test_a_record_with_no_uuid_keeps_its_number_beside_one_in_another_transcript(
        self, tmp_path: Path
    ) -> None:
        """Each is the second record of its transcript, and their event ids still differ.

        The step keys are looked up by event id. The result written onto the
        first one's step states the namespace again, so the step has its
        number only if that lookup finds it.
        """
        main = Log()
        main.user("u1", 1, "look at both files")
        loose = main.assistant("a1", 5, [text("reading them")], message_id="unused", stop=None)
        del loose["uuid"], loose["message"]["id"]
        main.user("r1", 3, [tool_result("toolu_gone", "late")], parent="u1")
        side = Log(agent_id="w1")
        side.user("s_u1", 2, "side", parent=None)
        named = side.assistant("s_a1", 4, [text("side answer")], message_id="msg_2")
        del named["uuid"]
        steps = _steps(
            Session(main=main.records, side={subagent_path("w1"): side.records}), tmp_path
        )
        holder = steps[SESSION_ID][-1]
        assert holder["event_ids"] == ["#1", "r1"]
        assert _ours(holder)[STEP_SESSION_STEP_ID] == 4
        (other,) = [
            step for listed in steps.values() for step in listed if "#sub-w1#1" in step["event_ids"]
        ]
        assert _ours(other)[STEP_SESSION_STEP_ID] == 3

    def test_a_compaction_is_numbered_and_keyed_as_its_summary_record(self, tmp_path: Path) -> None:
        steps = _steps(FIXTURES["compaction"](), tmp_path)[SESSION_ID]
        compaction = next(step for step in steps if "compaction" in step)
        assert compaction["event_ids"] == ["b1", "s1"]
        assert _ours(compaction)[STEP_PRIMARY_UUID] == "s1"
        assert _numbers(steps) == [1, 2, 3, 4]

    def test_a_response_states_its_number_once_whatever_its_records_add(
        self, tmp_path: Path
    ) -> None:
        steps = _steps(FIXTURES["split_response"](), tmp_path)[SESSION_ID]
        assert _numbers(steps) == [1, 2, 3]
        assert STEP_PRIMARY_UUID not in _ours(steps[1])

    def test_numbers_follow_the_records_own_times_where_the_file_order_differs(
        self, tmp_path: Path
    ) -> None:
        steps = _steps(FIXTURES["backward_clock"](), tmp_path)[SESSION_ID]
        assert [step["event_ids"][0] for step in steps] == ["u1", "a1", "u2", "a2"]
        assert _numbers(steps) == [2, 3, 1, 4]

    def test_a_subagents_steps_are_numbered_among_the_sessions(self, tmp_path: Path) -> None:
        steps = _steps(FIXTURES["subagent_with_sidecar"](), tmp_path)
        every = [number for listed in steps.values() for number in _numbers(listed)]
        stated = sorted(number for number in every if number is not None)
        assert stated == list(range(1, len(every) + 1))
        assert len(steps) == 2


class TestTextBesideAToolResult:
    """A record that answers one of several parallel calls and also holds text."""

    def test_an_interruption_notice_beside_a_result_starts_no_sibling_path(
        self, tmp_path: Path
    ) -> None:
        steps = _steps(FIXTURES["interrupted_parallel_call"](), tmp_path)
        assert list(steps) == [SESSION_ID]
        root = steps[SESSION_ID]
        assert [step["source"] for step in root] == ["user", "agent", "user", "user", "agent"]
        assert [action["action_id"] for action in root[1]["actions"]] == ["toolu_a", "toolu_b"]
        assert root[1]["stop_reason"] == "tools"
        notice = root[2]
        assert notice["content"] == [
            {"type": "text", "text": "[Request interrupted by user for tool use]"}
        ]
        assert notice["event_ids"] == ["r_a"]
        assert root[1]["actions"][0]["event_ids"] == ["a2", "r_a#1"]
        # The refusal is read from the result whatever else its record holds.
        assert [action["approval"]["decision"] for action in root[1]["actions"]] == [
            "rejected",
            "rejected",
        ]
        assert [action["errored"] for action in root[1]["actions"]] == [True, True]
        assert _ours(notice) == {STEP_SESSION_STEP_ID: 3}

    def test_a_note_beside_a_result_starts_no_sibling_path(self, tmp_path: Path) -> None:
        steps = _steps(FIXTURES["note_beside_parallel_result"](), tmp_path)
        assert list(steps) == [SESSION_ID]
        root = steps[SESSION_ID]
        assert [step["source"] for step in root] == ["user", "agent", "user", "agent"]
        assert [len(action["output"]) for action in root[1]["actions"]] == [1, 1]
        assert root[2]["content"] == [{"type": "text", "text": "lint: no findings"}]


class TestRecordedTime:
    def test_a_step_stamped_before_the_one_before_it_keeps_its_own_time(
        self, tmp_path: Path
    ) -> None:
        log = Log()
        log.user("u1", 1, "go")
        ahead = log.assistant("a1", 2, [text("one")], message_id="msg_1")
        ahead["timestamp"] = at(600)
        log.user("u2", 3, "next")
        log.assistant("a2", 4, [text("two")], message_id="msg_2")
        steps = _steps(Session(main=log.records), tmp_path)[SESSION_ID]
        assert [step["start_time"] for step in steps] == [at(1), at(600), at(600), at(600)]
        assert [_ours(step).get(MEMBER_RECORDED_TIME) for step in steps] == [
            None,
            None,
            at(3),
            at(4),
        ]

    def test_a_record_before_the_first_dated_one_takes_that_records_time(
        self, tmp_path: Path
    ) -> None:
        log = Log()
        undated = log.user("u1", 1, "go")
        del undated["timestamp"]
        unreadable = log.user("u2", 1, "and this", isMeta=True)
        unreadable["timestamp"] = "not a time"
        log.assistant("a1", 2, [text("one")], message_id="msg_1")
        steps = _steps(Session(main=log.records), tmp_path)[SESSION_ID]
        assert [step["start_time"] for step in steps] == [at(2), at(2), at(2)]
        assert all(MEMBER_RECORDED_TIME not in _ours(step) for step in steps)

    def test_a_session_with_no_dated_record_reads_the_epoch(self, tmp_path: Path) -> None:
        log = Log()
        for record in (
            log.user("u1", 1, "go"),
            log.assistant("a1", 2, [text("x")], message_id="m"),
        ):
            del record["timestamp"]
        steps = _steps(Session(main=log.records), tmp_path)[SESSION_ID]
        assert {step["start_time"] for step in steps} == {"1970-01-01T00:00:00Z"}


class TestSmallerRules:
    def test_a_result_with_no_call_is_a_step_that_counts_no_model_call(
        self, tmp_path: Path
    ) -> None:
        steps = _steps(FIXTURES["orphan_result"](), tmp_path)[SESSION_ID]
        orphan = next(
            step
            for step in steps
            if any(action["name"] == "tool_output" for action in step.get("actions", []))
        )
        assert orphan["extensions"][V1] == {"llm_call_count": 0}
        assert STEP_SESSION_STEP_ID not in _ours(orphan)

    def test_assistant_records_with_no_message_id_join_as_paragraphs_of_one_step(
        self, tmp_path: Path
    ) -> None:
        log = Log()
        log.user("u1", 1, "go")
        for uuid, second, words in (("a1", 2, "part one"), ("a2", 3, "part two")):
            record = log.assistant(uuid, second, [text(words)], message_id="unused", stop=None)
            del record["message"]["id"]
        steps = _steps(Session(main=log.records), tmp_path)[SESSION_ID]
        assert [step["source"] for step in steps] == ["user", "agent"]
        assert steps[1]["content"] == [{"type": "text", "text": "part one\n\npart two"}]
        assert steps[1]["event_ids"] == ["a1", "a2"]
        assert _ours(steps[1])[STEP_SESSION_STEP_ID] == 2

    def test_a_transcript_line_with_a_number_json_cannot_hold_converts(
        self, tmp_path: Path
    ) -> None:
        log = Log()
        log.user("u1", 1, "go")
        log.assistant(
            "a1",
            2,
            [tool_use("toolu_1", timeout=float("nan"), limit=float("inf"))],
            message_id="msg_1",
            stop="tool_use",
        )
        steps = _steps(Session(main=log.records), tmp_path)[SESSION_ID]
        assert steps[1]["actions"][0]["arguments"] == {"timeout": "NaN", "limit": "Infinity"}


class TestAStepKeepsTheNumberItsRecordsHave:
    """The step-level relations read numbered steps, so a step with text or a call states its number."""

    def test_a_side_file_record_of_a_main_response_states_that_responses_number(
        self, tmp_path: Path
    ) -> None:
        """The record is a copy; the call only it declares is a part of the response's step."""
        log = Log()
        log.user("u1", 1, "look at both files")
        log.assistant("a1", 2, [text("Reading.")], message_id="msg_1", stop=None)
        side = Log(last="a1")
        side.assistant("a4", 3, [tool_use("toolu_b", "Read")], message_id="msg_1", stop="tool_use")
        session = Session(main=log.records, side={subagent_path("w1"): side.records})
        steps = _steps(session, tmp_path)
        assert _numbers(steps[SESSION_ID]) == [1, 2]
        (copy,) = next(found for name, found in steps.items() if name != SESSION_ID)
        assert [action["action_id"] for action in copy["actions"]] == ["toolu_b"]
        assert copy["event_ids"] == ["a4#copy"]
        assert _ours(copy) == {STEP_SESSION_STEP_ID: 2, STEP_PRIMARY_UUID: "a1"}

    def test_a_record_that_can_be_no_step_does_not_take_a_uuid_from_a_later_one(
        self, tmp_path: Path
    ) -> None:
        log = Log()
        log.user("u1", 1, "go")
        empty = log.assistant("a1", 2, [text("unused")], message_id="unused")
        del empty["message"]
        log.assistant("a1", 3, [text("working")], message_id="msg_1", parent="u1")
        assert claude_code_step_keys(log.records).responses == {"msg_1": StepKey(2, "a1")}
        steps = _steps(Session(main=log.records), tmp_path)[SESSION_ID]
        assert [step["source"] for step in steps] == ["user", "agent"]
        assert steps[1]["content"] == [{"type": "text", "text": "working"}]
        assert _numbers(steps) == [1, 2]

    def test_a_message_between_two_results_with_no_call_keeps_its_number(
        self, tmp_path: Path
    ) -> None:
        """Three records with no response id are one step; its last event states no number."""
        log = Log()
        log.user("u1", 1, "edit and push")
        log.user("r_no", 4, [tool_result("toolu_no", "refused")])
        loose = log.assistant("a2", 5, [text("Pushed.")], message_id="unused", stop=None)
        del loose["message"]["id"]
        log.user("r_ok", 3, [tool_result("toolu_ok", "done")])
        steps = _steps(Session(main=log.records), tmp_path)[SESSION_ID]
        (holder,) = [step for step in steps if step["source"] == "agent"]
        assert holder["event_ids"] == ["r_no", "a2", "r_ok"]
        assert [action["action_id"] for action in holder["actions"]] == ["toolu_no", "toolu_ok"]
        assert MEMBER_RECORDED_TIME in _ours(holder)
        assert _ours(holder)[STEP_SESSION_STEP_ID] == 2

    def test_a_second_message_on_a_sibling_path_stays_in_the_step_the_first_added_to(
        self, tmp_path: Path
    ) -> None:
        """The first message added to the result's step, so no branch is taken inside that step.

        A branch after ``r_no`` would leave the step in a retry's trajectory
        as a copy, with the first message's text in no step of the session's
        own.
        """
        log = Log()
        log.user("r_no", 4, [tool_result("toolu_no", "refused")])
        for uuid, said in (("a2", "Pushed once."), ("a1", "Pushed again.")):
            loose = log.assistant(
                uuid, 5, [text(said)], message_id="unused", stop=None, parent="r_no"
            )
            del loose["message"]["id"]
        log.user("r_ok", 3, [tool_result("toolu_ok", "done")], parent="a2")
        steps = _steps(Session(main=log.records), tmp_path)
        assert list(steps) == [SESSION_ID]
        (holder,) = steps[SESSION_ID]
        assert holder["event_ids"] == ["r_no", "a2", "a1", "r_ok"]
        assert "original_trajectory_id" not in holder
        said = "".join(part.get("text", "") for part in holder["content"])
        assert said == "Pushed once.\n\nPushed again."
        assert _ours(holder)[STEP_SESSION_STEP_ID] == 1
        assert _ours(holder)[STEP_PRIMARY_UUID] == "a2"

    def test_a_branch_inside_a_response_keeps_its_call_in_a_step_of_the_sessions_own(
        self, tmp_path: Path
    ) -> None:
        """A record that names the first part of a response whose later part declared a call."""
        log = Log()
        log.user("u1", 1, "go")
        log.assistant("a1", 2, [text("I will list it.")], message_id="msg_1", stop=None)
        log.assistant("a2", 3, [tool_use("toolu_ls")], message_id="msg_1", stop="tool_use")
        log.user("r1", 4, [tool_result("toolu_ls", "a.txt")])
        log.assistant("b1", 5, [text("Another way.")], message_id="msg_2", parent="a1")
        steps = _steps(Session(main=log.records), tmp_path)
        own = [
            step
            for listed in steps.values()
            for step in listed
            if "original_trajectory_id" not in step
        ]
        calls = [action["action_id"] for step in own for action in step.get("actions", [])]
        assert calls == ["toolu_ls"]
        assert [step for listed in steps.values() for step in listed] == own
        assert _numbers(steps[SESSION_ID]) == [1, 2, 3]

    def test_a_result_with_no_call_that_two_records_hold_is_one_numbered_step(
        self, tmp_path: Path
    ) -> None:
        """The file's first record is the later one by its timestamp, which the numbered list reads second."""
        log = Log()
        log.user("u1", 1, "go")
        named = {**tool_result("toolu_gone", "late"), "name": "Bash"}
        log.user("r_late", 9, [named])
        log.user("r_early", 2, [{**named, "content": "early"}])
        steps = _steps(Session(main=log.records), tmp_path)[SESSION_ID]
        (holder,) = [step for step in steps if step.get("actions")]
        assert holder["event_ids"] == ["r_late"]
        assert _ours(holder)[STEP_SESSION_STEP_ID] == 2
        assert _numbers(steps) == [1, 2]

    def test_of_two_records_with_one_uuid_the_numbered_one_is_written(self, tmp_path: Path) -> None:
        """A side file is written before the main file's inline sidechain; the main file is read first."""
        main = Log()
        main.user("u1", 1, "survey the repo")
        inline = Log(agent_id="w1", last="s_u1")
        main.add(inline.assistant("s_a1", 4, [tool_use("toolu_ls")], message_id="msg_s1"))
        side = Log(agent_id="w1")
        side.user("s_u1", 3, "survey the repo")
        again = side.assistant("s_a1", 2, [text("Surveying.")], message_id="unused", stop=None)
        del again["message"]["id"]
        session = Session(main=main.records, side={subagent_path("w1"): side.records})
        steps = [step for found in _steps(session, tmp_path).values() for step in found]
        assert "Surveying." not in json.dumps(steps)
        (holder,) = [step for step in steps if step.get("actions")]
        assert [action["action_id"] for action in holder["actions"]] == ["toolu_ls"]
        assert holder["event_ids"] == ["s_a1"]
        assert set(_numbers(steps)) == {1, 2, 3}

    def test_the_calls_only_a_repeated_record_declares_state_no_number(
        self, tmp_path: Path
    ) -> None:
        """The numbered list reads a ``uuid`` once, so it has no step for the second record's call."""
        log = Log()
        log.user("u1", 1, "go")
        log.assistant("a1", 2, [text("one")], message_id="msg_1")
        log.assistant("a1", 3, [tool_use("toolu_x")], message_id="msg_9", stop="tool_use")
        steps = _steps(Session(main=log.records), tmp_path)[SESSION_ID]
        (copy,) = [step for step in steps if step.get("actions")]
        assert copy["event_ids"] == ["a1#copy"]
        assert STEP_SESSION_STEP_ID not in _ours(copy)
        assert _numbers(steps) == [1, 2, None]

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

from v2_claude_code_fixtures import (
    FIXTURES,
    SESSION_ID,
    Log,
    Session,
    at,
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

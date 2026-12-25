# SPDX-License-Identifier: Apache-2.0

"""The Claude Code emitter on hand-built sessions: one test per thing a raw record says.

Every session comes from :mod:`v2_claude_code_fixtures`. Each is converted
through the use case, so what is asserted is the trajectories document the
official SDK consolidated from the emitter's events, and for every fixture
that ``atif validate --strict`` has nothing to say about it.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from v2_claude_code_fixtures import (
    FIXTURES,
    PASTED_PNG,
    READ_PNG,
    SESSION_ID,
    Document,
    Log,
    Session,
    at,
    read_document,
    text,
)

from atif_converter.application.emit_claude_code import emit_claude_code_v2
from atif_converter.application.v2_conversion import V2Conversion
from atif_converter.domain.errors import EmptySessionError
from atif_converter.domain.fidelity import FidelityGap, LossReport
from atif_converter.domain.v2 import (
    ADAPTER_CLAUDE_CODE,
    EXTENSION_NAMESPACE,
    LOSS_REPORT_NAMESPACE,
)
from atif_converter.infrastructure.atif_sdk import strict_findings

NS = EXTENSION_NAMESPACE


def convert(
    session: Session, root: Path, **options: Any
) -> tuple[Document, V2Conversion, LossReport]:
    conversion, report = emit_claude_code_v2(session.write(root), **options)
    return read_document(conversion.trajectories_document), conversion, report


def ours(holder: dict[str, Any]) -> dict[str, Any]:
    return holder.get("extensions", {}).get(NS, {})


def sub(agent_id: str) -> str:
    return f"{SESSION_ID}#sub-{agent_id}"


@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_every_fixture_passes_strict_validation(name: str, tmp_path: Path) -> None:
    document, conversion, _report = convert(FIXTURES[name](), tmp_path)
    assert conversion.findings == ()
    assert conversion.is_clean
    assert conversion.session_id == SESSION_ID
    assert SESSION_ID in document.trajectories


@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_the_same_session_gives_the_same_bytes(name: str, tmp_path: Path) -> None:
    session = FIXTURES[name]()
    first, _ = emit_claude_code_v2(session.write(tmp_path / "a"))
    second, _ = emit_claude_code_v2(session.write(tmp_path / "b"))
    assert first.events_document == second.events_document
    assert first.trajectories_document == second.trajectories_document


@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_every_call_is_one_action(name: str, tmp_path: Path) -> None:
    session = FIXTURES[name]()
    document, _conversion, _report = convert(session, tmp_path)
    actions = document.actions()
    assert session.tool_use_ids() <= set(actions)


class TestIdentity:
    def test_a_record_uuid_is_its_event_id_and_names_its_step(self, tmp_path: Path) -> None:
        document, _, _ = convert(FIXTURES["plain_exchange"](), tmp_path)
        steps = document.steps[SESSION_ID]
        assert [step["event_ids"] for step in steps] == [["u1"], ["a1"], ["a2"]]
        assert [step["source"] for step in steps] == ["user", "agent", "agent"]

    def test_the_records_of_one_response_are_one_step(self, tmp_path: Path) -> None:
        document, _, _ = convert(FIXTURES["split_response"](), tmp_path)
        steps = document.steps[SESSION_ID]
        assert [step["event_ids"] for step in steps] == [["u1"], ["a1", "a2", "a3", "a4"], ["a5"]]
        response = steps[1]
        assert response["metrics"]["response_id"] == "msg_1"
        assert [part["type"] for part in response["content"]] == [
            "reasoning",
            "text",
            "action",
            "action",
        ]
        assert list(document.trajectories) == [SESSION_ID]

    def test_a_result_updates_its_call(self, tmp_path: Path) -> None:
        document, _, _ = convert(FIXTURES["plain_exchange"](), tmp_path)
        _, action = document.actions()["toolu_1"]
        assert action["name"] == "Bash"
        assert action["arguments"] == {"command": "pytest -q"}
        assert action["start_time"] == at(2)
        assert action["end_time"] == at(4)
        assert action["errored"] is False
        assert action["output"] == [{"type": "text", "text": "2 passed"}]
        assert action["event_ids"] == ["a1", "r1"]
        kept = ours(action)
        assert kept["tool_use_result"]["stdout"] == "2 passed"
        assert kept["interrupted"] is False

    def test_results_that_answer_out_of_order_start_no_branch(self, tmp_path: Path) -> None:
        document, _, _ = convert(FIXTURES["split_response"](), tmp_path)
        actions = document.actions()
        assert actions["toolu_a"][1]["end_time"] == at(4)
        assert actions["toolu_b"][1]["end_time"] == at(3)


class TestBranches:
    def test_a_rewind_is_a_sibling_trajectory(self, tmp_path: Path) -> None:
        document, _, _ = convert(FIXTURES["rewind"](), tmp_path)
        child = f"{SESSION_ID}#rewind-1"
        assert list(document.trajectories) == [SESSION_ID, child]
        assert [step["event_ids"] for step in document.steps[SESSION_ID]] == [
            ["u1"],
            ["a1"],
            ["u3"],
            ["a3"],
        ]
        assert [step["event_ids"] for step in document.steps[child]] == [["u2"], ["a2"]]
        trajectory = document.trajectories[child]
        assert trajectory["parent_trajectory_id"] == SESSION_ID
        assert trajectory["parent_reason"] == "rewind"
        assert trajectory["parent_event_id"] == "a1"

    def test_a_retry_is_a_sibling_trajectory(self, tmp_path: Path) -> None:
        document, _, _ = convert(FIXTURES["retry"](), tmp_path)
        child = f"{SESSION_ID}#retry-1"
        assert document.trajectories[child]["parent_reason"] == "retry"
        assert [step["event_ids"] for step in document.steps[child]] == [["a1"]]
        assert [step["event_ids"] for step in document.steps[SESSION_ID]] == [["u1"], ["a2"]]

    def test_a_queued_record_is_written_before_the_record_that_continues_from_it(
        self, tmp_path: Path
    ) -> None:
        document, _, _ = convert(FIXTURES["queued_meta_continued"](), tmp_path)
        child = f"{SESSION_ID}#retry-1"
        assert list(document.trajectories) == [SESSION_ID, child]
        assert [step["event_ids"] for step in document.steps[SESSION_ID]] == [
            ["u1"],
            ["m1"],
            ["a3"],
        ]
        # The response it interrupted is whole, in the path the new turn left behind.
        assert [step["event_ids"] for step in document.steps[child]] == [["a1", "a2"]]

    def test_a_queued_record_nothing_continues_from_starts_no_path(self, tmp_path: Path) -> None:
        document, _, _ = convert(FIXTURES["queued_meta_dead_end"](), tmp_path)
        assert list(document.trajectories) == [SESSION_ID]
        assert [step["event_ids"] for step in document.steps[SESSION_ID]] == [
            ["u1"],
            ["a1", "a2"],
            ["m1"],
            ["m2"],
            ["a3"],
        ]

    def test_tokens_of_an_abandoned_path_are_counted_once(self, tmp_path: Path) -> None:
        document, _, _ = convert(FIXTURES["rewind"](), tmp_path)
        totals = document.session["final_metrics"]
        assert totals["total_input_tokens"] == 3 * 130
        assert totals["total_output_tokens"] == 3 * 5


class TestSubagents:
    def test_a_subagent_is_a_trajectory_tied_to_its_spawning_call(self, tmp_path: Path) -> None:
        document, _, _ = convert(FIXTURES["subagent_with_sidecar"](), tmp_path)
        assert list(document.trajectories) == [SESSION_ID, sub("aaa")]
        child = document.trajectories[sub("aaa")]
        assert child["parent_trajectory_id"] == SESSION_ID
        assert child["parent_reason"] == "subagent"
        assert child["parent_action_id"] == "toolu_spawn"
        assert child["parent_step_id"] == 2
        assert child["trajectory_depth"] == 1
        assert child["agent"]["model"]["name"] == "claude-haiku-4-5"
        assert ours(child) == {
            "agent_id": "aaa",
            "link_source": "meta",
            "agent_type": "general-purpose",
            "description": "survey",
            "spawn_depth": 1,
        }

    def test_the_spawning_action_names_the_child_trajectory(self, tmp_path: Path) -> None:
        document, _, _ = convert(FIXTURES["subagent_with_sidecar"](), tmp_path)
        trajectory_id, action = document.actions()["toolu_spawn"]
        assert trajectory_id == SESSION_ID
        assert action["canonical"]["type"] == "subagent"
        assert action["canonical"]["subagent"] == {
            "trajectory_id": sub("aaa"),
            "agent_name": "general-purpose",
            "prompt": "survey the repo",
        }

    def test_a_nested_subagent_hangs_off_the_subagent_that_spawned_it(self, tmp_path: Path) -> None:
        document, _, _ = convert(FIXTURES["nested_subagent"](), tmp_path)
        inner = document.trajectories[sub("bbb")]
        assert inner["parent_trajectory_id"] == sub("aaa")
        assert inner["parent_action_id"] == "toolu_inner"
        assert inner["trajectory_depth"] == 2
        assert ours(inner)["link_source"] == "tool_result"
        assert document.actions()["toolu_inner"][0] == sub("aaa")

    def test_copied_history_is_written_once(self, tmp_path: Path) -> None:
        session = FIXTURES["copied_history"]()
        document, _, _ = convert(session, tmp_path)
        actions = document.actions()
        assert actions["toolu_ls"][0] == sub("aaa")
        assert actions["toolu_fork"][0] == sub("aaa")
        assert actions["toolu_fork"][1]["output"] == [{"type": "text", "text": "survey done"}]
        fork = document.trajectories[sub("fff")]
        assert fork["parent_trajectory_id"] == sub("aaa")
        assert fork["parent_action_id"] == "toolu_fork"
        assert [step["event_ids"] for step in document.steps[sub("fff")]] == [["f_a1"]]
        # Six responses in three transcripts, two of them copied into the fork.
        assert document.session["final_metrics"]["total_input_tokens"] == 6 * 130

    def test_copied_history_is_named_in_the_loss_report(self, tmp_path: Path) -> None:
        document, _, _ = convert(FIXTURES["copied_history"](), tmp_path)
        (report,) = [e for e in document.extensions if e["namespace"] == LOSS_REPORT_NAMESPACE]
        # The fork copies four records: three are no step of its own, the fourth
        # holds a result its parent wrote. The fork's own first record is a
        # second result for its spawning call. Two copied calls declare nothing.
        assert report["data"]["records_without_step"] == {
            "copied_history": 3,
            "duplicate_tool_result": 2,
            "duplicate_tool_use": 2,
        }

    def test_a_workflow_agent_is_tied_to_the_workflow_call(self, tmp_path: Path) -> None:
        document, _, report = convert(FIXTURES["workflow_run"](), tmp_path)
        worker = document.trajectories[sub("w1")]
        assert worker["parent_action_id"] == "toolu_wf"
        assert ours(worker)["link_source"] == "workflow_run"
        assert report.workflow_subagent_files_found == 2

    def test_without_subagents_each_one_is_a_trajectory_with_no_steps(self, tmp_path: Path) -> None:
        document, conversion, _ = convert(
            FIXTURES["subagent_with_sidecar"](), tmp_path, include_subagents=False
        )
        assert conversion.findings == ()
        assert document.steps[sub("aaa")] == []
        assert document.trajectories[sub("aaa")]["parent_action_id"] == "toolu_spawn"


class TestCompaction:
    def test_a_compaction_is_one_system_step(self, tmp_path: Path) -> None:
        document, _, _ = convert(FIXTURES["compaction"](), tmp_path)
        steps = document.steps[SESSION_ID]
        assert [step["source"] for step in steps] == ["user", "agent", "system", "agent"]
        step = steps[2]
        assert step["event_ids"] == ["b1", "s1"]
        assert step["compaction"]["trigger"] == "limit"
        assert step["compaction"]["boundary"] == "replace"
        assert step["compaction"]["tokens_before"] == 1000
        assert step["compaction"]["tokens_after"] == 100
        assert step["compaction"]["summary"] == "Summary: the task so far."
        assert step["compaction"]["event_id_end"] == "a1"
        assert ours(step["compaction"]) == {"compact_metadata": {"durationMs": 9}}
        assert step["content"] == [{"type": "text", "text": "Summary: the task so far."}]

    def test_its_time_is_the_earlier_of_the_two_records(self, tmp_path: Path) -> None:
        document, _, _ = convert(FIXTURES["compaction"](), tmp_path)
        step = document.steps[SESSION_ID][2]
        assert step["start_time"] == at(3, 1)
        assert step["end_time"] == at(3, 2)

    def test_a_compaction_starts_no_sibling_path(self, tmp_path: Path) -> None:
        document, _, _ = convert(FIXTURES["compaction"](), tmp_path)
        assert list(document.trajectories) == [SESSION_ID]


class TestSteps:
    def test_meta_records_stay_steps(self, tmp_path: Path) -> None:
        document, _, _ = convert(FIXTURES["meta_and_origin"](), tmp_path)
        steps = document.steps[SESSION_ID]
        assert [step["source"] for step in steps] == ["user"] * 3 + ["agent", "user", "agent"]
        assert ours(steps[0]) == {"origin": {"kind": "human"}, "session_step_id": 1}
        assert ours(steps[1]) == {"is_meta": True, "session_step_id": 2}
        assert ours(steps[2]) == {
            "is_meta": True,
            "origin": {"kind": "coordinator", "name": "lead"},
            "session_step_id": 3,
        }
        assert ours(steps[4]) == {"origin": {"kind": "task-notification"}, "session_step_id": 5}

    def test_an_api_error_is_a_system_step(self, tmp_path: Path) -> None:
        document, _, _ = convert(FIXTURES["api_error"](), tmp_path)
        _, step = document.step_of("e1")
        assert step["source"] == "system"
        assert step["stop_reason"] == "errored"
        assert step["error"] == {"code": "529", "message": "Overloaded"}
        assert ours(step) == {
            "api_error": {
                "retry_attempt": 1,
                "max_retries": 10,
                "retry_in_ms": 500,
                "level": "error",
            }
        }

    def test_a_synthetic_message_is_no_model_call(self, tmp_path: Path) -> None:
        document, _, _ = convert(FIXTURES["api_error"](), tmp_path)
        _, step = document.step_of("x1")
        assert step["source"] == "agent"
        assert "metrics" not in step
        assert "model" not in step
        assert step["stop_reason"] == "errored"
        assert step["error"] == {"message": "API Error: 500 internal error"}
        assert ours(step)["synthetic"] is True
        assert ours(step)["api_error"] == "server_error"
        assert ours(step)["stop_reason_raw"] == "stop_sequence"
        totals = document.trajectories[SESSION_ID]["final_metrics"]
        assert totals["total_llm_calls"] == 1
        assert totals["total_cost_usd"] > 0
        assert document.trajectories[SESSION_ID]["status"] == "failed"

    def test_thinking_keeps_its_signature(self, tmp_path: Path) -> None:
        document, _, _ = convert(FIXTURES["plain_exchange"](), tmp_path)
        _, step = document.step_of("a1")
        assert step["content"][0] == {
            "type": "reasoning",
            "reasoning": {"text": "plan the run", "signature": "c2lnbmF0dXJl"},
        }
        assert step["model"] == {"name": "claude-sonnet-4-5", "reasoning_effort": "high"}
        assert step["stop_reason"] == "tools"
        assert ours(step)["request_id"] == "req_msg_1"

    def test_an_interruption_cancels_the_response_it_stops(self, tmp_path: Path) -> None:
        document, _, _ = convert(FIXTURES["synthetic_response"](), tmp_path)
        _, interrupted = document.step_of("a1")
        assert interrupted["stop_reason"] == "cancelled"
        _, notice = document.step_of("i1")
        assert notice["source"] == "user"
        assert document.trajectories[SESSION_ID]["status"] == "cancelled"

    def test_step_times_never_go_backward(self, tmp_path: Path) -> None:
        document, conversion, _ = convert(FIXTURES["backward_clock"](), tmp_path)
        starts = [step["start_time"] for step in document.steps[SESSION_ID]]
        assert starts == [at(5), at(6), at(6), at(7)]
        events = [json.loads(line) for line in conversion.events_document.split(b"\n") if line]
        (early,) = [e for e in events if e.get("event", {}).get("event_id") == "u2"]
        assert early["event"]["timestamp"] == at(4)


class TestActions:
    def test_a_permission_decision_is_an_approval(self, tmp_path: Path) -> None:
        document, _, _ = convert(FIXTURES["approval_and_rejection"](), tmp_path)
        actions = document.actions()
        approved = actions["toolu_ok"][1]["approval"]
        assert (approved["decision"], approved["authority"], approved["reason"]) == (
            "approved",
            "policy",
            "mode",
        )
        refused = actions["toolu_no"][1]
        assert refused["errored"] is True
        assert refused["approval"]["decision"] == "rejected"
        assert refused["approval"]["reason"] == "hook: hook:PreToolUse"
        assert ours(refused["approval"])["permission_decision"]["source"] == "hook"

    def test_a_refusal_with_no_recorded_decision_is_read_from_the_harness_marker(
        self, tmp_path: Path
    ) -> None:
        document, _, _ = convert(FIXTURES["synthetic_response"](), tmp_path)
        approval = document.actions()["toolu_1"][1]["approval"]
        assert (approval["decision"], approval["authority"]) == ("rejected", "user")

    def test_an_image_is_a_blob_named_by_its_digest(self, tmp_path: Path) -> None:
        document, conversion, _ = convert(FIXTURES["images"](), tmp_path)
        pasted = hashlib.sha256(PASTED_PNG).hexdigest()
        read = hashlib.sha256(READ_PNG).hexdigest()
        assert {blob.ref.sha256 for blob in conversion.blobs} == {pasted, read}
        _, prompt = document.step_of("u1")
        assert prompt["content"] == [
            {"type": "text", "text": "what is this?"},
            {
                "type": "image",
                "source": {
                    "digest": f"urn:sha256:{pasted}",
                    "media_type": "image/png",
                    "size_bytes": len(PASTED_PNG),
                },
            },
        ]
        assert ours(prompt)["images"] == [
            {
                "media_type": "image/png",
                "sha256": pasted,
                "bytes": len(PASTED_PNG),
                "width": 5,
                "height": 4,
            }
        ]
        _, action = document.actions()["toolu_read"]
        assert action["output"][0]["source"]["digest"] == f"urn:sha256:{read}"
        assert [image["sha256"] for image in ours(action)["images"]] == [read]
        assert "base64" not in ours(action)["tool_use_result"]["file"]
        assert b"iVBOR" not in conversion.trajectories_document

    def test_a_result_with_no_call_is_kept(self, tmp_path: Path) -> None:
        document, _, _ = convert(FIXTURES["orphan_result"](), tmp_path)
        _, orphan = document.actions()["toolu_gone"]
        assert orphan["name"] == "tool_output"
        assert orphan["output"] == [{"type": "text", "text": "output of a lost call"}]
        assert ours(orphan) == {"orphan_result": True}

    def test_the_first_result_wins_and_a_call_may_have_none(self, tmp_path: Path) -> None:
        document, _, _ = convert(FIXTURES["orphan_result"](), tmp_path)
        actions = document.actions()
        assert actions["toolu_1"][1]["output"] == [{"type": "text", "text": "first"}]
        assert "output" not in actions["toolu_never"][1]
        assert "end_time" not in actions["toolu_never"][1]
        (report,) = [e for e in document.extensions if e["namespace"] == LOSS_REPORT_NAMESPACE]
        assert report["data"]["records_without_step"] == {"duplicate_tool_result": 1}

    def test_a_repeated_uuid_is_written_once(self, tmp_path: Path) -> None:
        document, _, _ = convert(FIXTURES["repeated_uuid"](), tmp_path)
        steps = document.steps[SESSION_ID]
        assert [step["event_ids"] for step in steps] == [["u1"], ["a1"], ["a2"]]
        assert steps[0]["content"] == [{"type": "text", "text": "go"}]
        assert list(document.actions()) == ["toolu_1"]

    def test_a_call_whose_line_holds_a_line_separator_is_kept(self, tmp_path: Path) -> None:
        """A JSON string may hold U+2028 or U+2029 raw: such a line is one record, never two halves."""
        session = FIXTURES["line_separator_in_input"]()
        main = session.write(tmp_path)
        assert "\u2028" in main.read_text(encoding="utf-8")
        conversion, _ = emit_claude_code_v2(main)
        document = read_document(conversion.trajectories_document)
        _, action = document.actions()["toolu_sep"]
        assert action["name"] == "Write"
        assert action["arguments"]["content"] == "one\u2028two\u2029three"
        assert action["output"] == [{"type": "text", "text": "wrote the note"}]
        assert conversion.findings == ()


class TestMetrics:
    def test_one_snapshot_per_response_with_inclusive_input(self, tmp_path: Path) -> None:
        document, _, _ = convert(FIXTURES["split_response"](), tmp_path)
        _, step = document.step_of("a1")
        metrics = step["metrics"]
        assert metrics["input_tokens"] == 10 + 100 + 20
        assert metrics["cache_read_tokens"] == 100
        assert metrics["cache_write_tokens"] == 20
        assert metrics["output_tokens"] == 60
        assert metrics["reasoning_tokens"] == 12
        assert metrics["cost_source"] == "estimated"
        assert metrics["cost_usd"] > 0
        assert ours(metrics)["usage"]["service_tier"] == "standard"
        assert ours(metrics)["price_source"] == "litellm_estimate"

    def test_a_record_with_no_message_id_leaves_no_reasoning_count_of_the_one_before_it(
        self, tmp_path: Path
    ) -> None:
        """The consolidator adds the second record to the first one's step, member by member.

        The first states a reasoning count and the second none: left unsaid,
        the first one's count would stand beside the second one's output
        count, and the validator refuses a step that reasons more than it
        writes.
        """
        log = Log()
        log.user("u1", 1, "go")
        counts = (
            {
                "input_tokens": 10,
                "output_tokens": 5,
                "output_tokens_details": {"thinking_tokens": 1},
            },
            {"input_tokens": 10, "output_tokens": 0},
        )
        for number, tokens in enumerate(counts, start=1):
            loose = log.assistant(
                f"a{number}", 1 + number, [text(f"part {number}")], message_id="unused", stop=None
            )
            del loose["message"]["id"]
            loose["message"]["usage"] = tokens
        document, conversion, _ = convert(Session(main=log.records), tmp_path)
        assert strict_findings(conversion.trajectories_document) == ()
        _, step = document.step_of("a1")
        assert step["event_ids"] == ["a1", "a2"]
        assert (step["metrics"]["output_tokens"], step["metrics"]["reasoning_tokens"]) == (0, 0)

    def test_the_session_totals_are_the_sum_over_responses(self, tmp_path: Path) -> None:
        document, _, _ = convert(FIXTURES["subagent_with_sidecar"](), tmp_path)
        totals = document.session["final_metrics"]
        assert totals["total_input_tokens"] == 4 * 130
        assert totals["total_cache_read_tokens"] == 4 * 100
        assert totals["total_cache_write_tokens"] == 4 * 20
        assert totals["total_output_tokens"] == 4 * 5
        assert totals["cost_source"] == "estimated"

    def test_the_reported_cost_is_on_the_session(self, tmp_path: Path) -> None:
        document, _, _ = convert(FIXTURES["plain_exchange"](), tmp_path)
        assert ours(document.session) == {
            "reported_cost_usd": 0.25,
            "reported_cost_source": "claude_code_cost_state",
        }


class TestTrajectory:
    def test_agent_environment_and_status(self, tmp_path: Path) -> None:
        document, _, _ = convert(FIXTURES["plain_exchange"](), tmp_path)
        trajectory = document.trajectories[SESSION_ID]
        assert trajectory["agent"] == {
            "name": "claude-code",
            "version": "2.1.300",
            "model": {"name": "claude-sonnet-4-5"},
        }
        assert trajectory["environments"] == [
            {"cwd": "/work/repo", "vcs": {"system": "git", "branch": "main"}}
        ]
        assert trajectory["status"] == "completed"

    def test_several_working_directories_are_named_environments(self, tmp_path: Path) -> None:
        session = FIXTURES["plain_exchange"]()
        for record in session.main[2:4]:
            record["cwd"] = "/work/other"
        session.main[1]["cwd"] = "/work/other"
        document, conversion, _ = convert(session, tmp_path)
        assert conversion.findings == ()
        assert document.trajectories[SESSION_ID]["environments"] == [
            {"name": "env-1", "cwd": "/work/repo", "vcs": {"system": "git", "branch": "main"}},
            {"name": "env-2", "cwd": "/work/other", "vcs": {"system": "git", "branch": "main"}},
        ]
        assert document.actions()["toolu_1"][1]["environment_name"] == "env-2"
        assert ours(document.step_of("a1")[1])["environment"] == "env-2"


class TestSidecarsAndLoss:
    def test_the_sidecars_are_the_ones_the_v1_use_case_returns(self, tmp_path: Path) -> None:
        from atif_converter.application.convert_and_audit import convert_and_audit

        session = FIXTURES["compaction"]()
        conversion, _ = emit_claude_code_v2(session.write(tmp_path / "v2"))
        v1, _ = convert_and_audit(session.write(tmp_path / "v1"))
        assert conversion.edges_lines == v1.edges_lines
        assert conversion.events_lines == v1.events_lines
        assert conversion.blobs == v1.blobs

    def test_every_record_is_converted_captured_or_dropped(self, tmp_path: Path) -> None:
        _document, _conversion, report = convert(FIXTURES["compaction"](), tmp_path)
        assert report.records_total == 6
        # Two user and two assistant records, and the boundary, which is a step now
        # (its session_events row is still written, and is not counted twice).
        assert report.records_converted == 5
        assert report.records_captured == 0
        assert report.records_dropped == 1
        assert report.gaps_observed == frozenset({FidelityGap.NON_MESSAGE_RECORDS_DROPPED})

    def test_the_gaps_a_v2_document_closes_are_not_reported(self, tmp_path: Path) -> None:
        _document, _conversion, report = convert(FIXTURES["subagent_with_sidecar"](), tmp_path)
        assert report.gaps_observed == frozenset()
        assert report.subagent_files_found == 1

    def test_the_registered_adapter_converts_a_session_through_the_sdk(
        self, tmp_path: Path
    ) -> None:
        from atif import adapters

        main = FIXTURES["subagent_with_sidecar"]().write(tmp_path)
        destination = tmp_path / "session.atif.jsonl"
        adapters.convert(main, destination, from_format=ADAPTER_CLAUDE_CODE)
        written = destination.read_bytes()
        assert strict_findings(written) == ()
        assert list(read_document(written).trajectories) == [SESSION_ID, sub("aaa")]

    def test_a_session_with_no_step_is_refused(self, tmp_path: Path) -> None:
        session = Session(main=[{"type": "mode", "mode": "plan", "sessionId": SESSION_ID}])
        with pytest.raises(EmptySessionError):
            emit_claude_code_v2(session.write(tmp_path))

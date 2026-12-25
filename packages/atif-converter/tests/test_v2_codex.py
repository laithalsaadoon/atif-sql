# SPDX-License-Identifier: Apache-2.0

"""The Codex emitter: one rollout to one ATIF v2 events document, then the SDK's consolidation.

Each test converts a hand-built rollout (``v2_codex_fixtures``) through
``emit_codex_v2`` and reads the trajectories document the SDK made of the
events. What is held: the SDK's validator has nothing to say under
``--strict`` about any of them; a record's event id is its id in
``edges.jsonl``; a model call is one step with the provider's response id; a
tool output reaches its call; a code-mode script's nested calls are its child
actions with their exit codes; a sub-agent rollout names its parent and
leaves the inherited records out; a reused ``call_id`` keeps every call; a
compaction is a step; harness-written context is not a ``user`` step; token
counts are inclusive whichever way the provider wrote them; and a compressed
rollout converts to the same bytes as the plain one.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any, Final, override

import pytest
from atif import adapters
from v2_codex_fixtures import (
    CLI_VERSION,
    ENVIRONMENT_CONTEXT,
    MODEL,
    PARENT_ID,
    PROVIDER,
    ROLLOUTS,
    SCRIPT,
    SESSION_ID,
    Document,
    Rollout,
    step_text,
    usage_block,
    write_rollout,
)

from atif_converter.application.emit_codex import emit_codex_v2
from atif_converter.application.v2_conversion import V2Conversion
from atif_converter.domain.codex_fidelity import CodexFidelityGap
from atif_converter.domain.errors import EmptySessionError
from atif_converter.domain.fidelity import LossReport
from atif_converter.domain.v2 import (
    ADAPTER_CODEX,
    EXTENSION_NAMESPACE,
    LOSS_REPORT_NAMESPACE,
    codex_calls,
)
from atif_converter.domain.v2.codex import HARNESS_MARKERS, typed_by_person
from atif_converter.domain.v2.codex_usage import normalize_usage
from atif_converter.infrastructure.atif_sdk import strict_findings

NS = EXTENSION_NAMESPACE
#: A one-pixel PNG, for the blob store.
PNG = base64.b64encode(
    bytes.fromhex(
        "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
        "0000000d49444154789c6360000002000001e221bc330000000049454e44ae426082"
    )
).decode()


def convert(
    tmp_path: Path, records: list[dict[str, Any]], *, compressed: bool = False
) -> tuple[V2Conversion, LossReport]:
    return emit_codex_v2(write_rollout(tmp_path, records, compressed=compressed))


def document(tmp_path: Path, name: str) -> Document:
    conversion, _report = convert(tmp_path, ROLLOUTS[name]())
    return Document(conversion.trajectories_document)


def user_message(text: str, kinds: list[str] | None = None) -> dict[str, Any]:
    """A ``role: user`` message payload of one text block, labeled with ``kinds`` when given."""
    payload: dict[str, Any] = {"role": "user", "content": [{"type": "input_text", "text": text}]}
    if kinds is not None:
        payload["internal_chat_message_metadata_passthrough"] = {"content_item_kinds": kinds}
    return payload


def ours(holder: dict[str, Any]) -> dict[str, Any]:
    """What the emitter wrote under its namespace on a trajectory, step, action or part."""
    return holder.get("extensions", {}).get(NS, {})


@pytest.mark.parametrize("name", sorted(ROLLOUTS))
class TestEveryRollout:
    def test_strict_validation_has_nothing_to_say(self, tmp_path: Path, name: str) -> None:
        conversion, _report = convert(tmp_path, ROLLOUTS[name]())
        assert conversion.findings == ()
        assert strict_findings(conversion.trajectories_document) == ()
        assert conversion.is_clean

    def test_same_rollout_gives_the_same_bytes(self, tmp_path: Path, name: str) -> None:
        first, _ = convert(tmp_path / "a", ROLLOUTS[name]())
        second, _ = convert(tmp_path / "b", ROLLOUTS[name]())
        assert first.events_document == second.events_document
        assert first.trajectories_document == second.trajectories_document

    def test_every_record_is_converted_captured_or_dropped(self, tmp_path: Path, name: str) -> None:
        records = ROLLOUTS[name]()
        conversion, report = convert(tmp_path, records)
        assert report.records_total == len(records) == len(conversion.edges_lines)
        assert (
            report.records_converted + report.records_captured + report.records_dropped
            == report.records_total
        )
        last = json.loads(conversion.events_document.splitlines()[-1])
        assert last["extension"] == {"namespace": LOSS_REPORT_NAMESPACE, "data": report.to_json()}

    def test_an_event_is_named_by_its_record_or_a_numbered_part_of_it(
        self, tmp_path: Path, name: str
    ) -> None:
        conversion, _report = convert(tmp_path, ROLLOUTS[name]())
        edge_ids = {json.loads(line)["uuid"] for line in conversion.edges_lines}
        events = [json.loads(line) for line in conversion.events_document.splitlines()]
        event_ids = [record["event"]["event_id"] for record in events if record["type"] == "event"]
        assert len(event_ids) == len(set(event_ids))
        assert {event_id.split("#")[0] for event_id in event_ids} <= edge_ids
        assert {record["session_id"] for record in events if record["type"] == "event"} == {
            SESSION_ID
        }


class TestPlainExchange:
    def test_one_step_per_model_call_with_the_real_response_id(self, tmp_path: Path) -> None:
        doc = document(tmp_path, "plain_exchange")
        assert [step["source"] for step in doc.root_steps] == ["system", "user", "agent", "agent"]
        first, second = doc.root_steps[2:]
        assert first["metrics"]["response_id"] == "resp_1"
        assert second["metrics"]["response_id"] == "resp_2"
        assert [part["type"] for part in first["content"]] == ["reasoning", "text", "action"]
        assert first["stop_reason"] == "tools"
        assert second["stop_reason"] == "completed"
        assert step_text(second) == "All tests pass."

    def test_the_output_is_an_update_of_its_call(self, tmp_path: Path) -> None:
        doc = document(tmp_path, "plain_exchange")
        action = doc.action("call_test")
        assert action["name"] == "exec_command"
        assert action["arguments"] == {"cmd": "make test"}
        assert action["start_time"] == "2026-11-02T10:00:07.000Z"
        assert action["end_time"] == "2026-11-02T10:00:10.000Z"
        assert action["errored"] is False
        assert action["output"][0]["text"].endswith("ok\n")
        assert action["canonical"]["shell_command"]["exit_code"] == 0
        assert ours(action) == {"item_type": "function_call", "status": "completed", "exit_code": 0}

    def test_the_trajectory_says_where_and_how_it_ran(self, tmp_path: Path) -> None:
        root = document(tmp_path, "plain_exchange").root
        assert root["agent"] == {
            "name": "codex",
            "version": CLI_VERSION,
            "model": {"name": MODEL, "provider": PROVIDER, "reasoning_effort": "high"},
            "system_instructions": "You are a coding agent.",
        }
        assert root["environments"] == [
            {
                "cwd": "/work/demo",
                "sandbox": {
                    "type": "workspace-write",
                    "network_restricted": True,
                    "writable_roots": ["/work/demo"],
                    "approval_mode": "on-request",
                },
                "vcs": {
                    "system": "git",
                    "repo_uri": "https://example.com/demo.git",
                    "branch": "main",
                    "commit": "0123abc",
                },
            }
        ]
        assert root["status"] == "completed"
        assert "parent_reason" not in root
        assert ours(root) == {
            "originator": "codex_exec",
            "thread_source": "user",
            "history_mode": "paginated",
        }

    def test_tokens_and_cost_per_call(self, tmp_path: Path) -> None:
        doc = document(tmp_path, "plain_exchange")
        metrics = doc.root_steps[2]["metrics"]
        assert metrics["input_tokens"] == 1200
        assert metrics["cache_read_tokens"] == 1000
        assert metrics["cache_write_tokens"] == 150
        assert metrics["cost_source"] == "estimated"
        assert metrics["cost_usd"] > 0
        totals = doc.root["final_metrics"]
        assert totals["total_input_tokens"] == 2500
        assert totals["total_cache_write_tokens"] == 210
        assert totals["cost_source"] == "estimated"
        assert totals["total_llm_calls"] == 2

    def test_a_developer_message_is_a_system_step_that_keeps_its_role(self, tmp_path: Path) -> None:
        step = document(tmp_path, "plain_exchange").root_steps[0]
        assert step["source"] == "system"
        assert ours(step)["role"] == "developer"


class TestCodeMode:
    def test_the_script_is_a_script_exec_with_its_calls_as_children(self, tmp_path: Path) -> None:
        doc = document(tmp_path, "code_mode")
        script = doc.action("call_script")
        assert script["name"] == "exec"
        assert script["canonical"] == {
            "type": "script_exec",
            "script_exec": {"language": "javascript", "source": SCRIPT, "exit_code": 2},
        }
        children = [action for action in doc.actions() if "parent_action_id" in action]
        assert [(child["action_id"], child["name"]) for child in children] == [
            ("exec-0001", "exec_command"),
            ("exec-0002", "exec_command"),
            ("exec-0003", "mcp__docs__search"),
        ]
        assert {child["parent_action_id"] for child in children} == {"call_script"}

    def test_each_nested_command_has_its_exit_code(self, tmp_path: Path) -> None:
        doc = document(tmp_path, "code_mode")
        passed, failed = doc.action("exec-0001"), doc.action("exec-0002")
        assert passed["canonical"]["shell_command"]["exit_code"] == 0
        assert passed["errored"] is False
        assert passed["arguments"] == {"cmd": "make test"}
        assert failed["canonical"]["shell_command"]["exit_code"] == 2
        assert failed["errored"] is True
        assert failed["output"][0]["text"] == "E501 line too long\n"
        assert ours(failed) == {"via": "exec", "duration_ms": 400.0, "exit_code": 2}
        assert failed["start_time"] < failed["end_time"]

    def test_a_failed_nested_command_fails_the_script(self, tmp_path: Path) -> None:
        doc = document(tmp_path, "code_mode")
        assert doc.action("call_script")["errored"] is True
        assert doc.action("exec-0003")["errored"] is False
        assert doc.action("exec-0003")["output"][0]["text"] == "Retries are capped at three."

    def test_the_script_and_its_calls_are_one_step(self, tmp_path: Path) -> None:
        doc = document(tmp_path, "code_mode")
        step = doc.root_steps[1]
        assert [action["action_id"] for action in step["actions"]] == [
            "call_script",
            "exec-0001",
            "exec-0002",
            "exec-0003",
        ]
        assert step["metrics"]["response_id"] == "resp_1"

    def test_an_item_two_open_scripts_could_own_belongs_to_neither(self, tmp_path: Path) -> None:
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("Run both.")
        rollout.script("await tools.exec_command({cmd: 'a'})", "call_one")
        rollout.script("await tools.exec_command({cmd: 'b'})", "call_two")
        rollout.respond("resp_1", usage_block(100, 10))
        rollout.command_item("exec-0001", "a", 0, "a\n")
        rollout.output("call_one", "Script completed\n", custom=True)
        rollout.output("call_two", "Script completed\n", custom=True)
        rollout.token_count()
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        assert [action["action_id"] for action in doc.actions()] == ["call_one", "call_two"]
        assert conversion.findings == ()

    def test_a_script_its_turn_left_unanswered_claims_no_later_item(self, tmp_path: Path) -> None:
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("Wait for the server.")
        rollout.item(
            "custom_tool_call",
            id="ctc_0001",
            name="exec",
            input="await tools.exec_command({cmd: 'sleep 100'})",
            call_id="call_wait",
            status="completed",
        )
        rollout.respond("resp_1", usage_block(100, 5))
        rollout.command_item("exec-0001", "sleep 100", 0, "")
        rollout.event("turn_aborted", turn_id="turn-1", reason="interrupted")
        rollout.start_turn("turn-2")
        rollout.user("Check the build.")
        rollout.item(
            "custom_tool_call",
            id="ctc_0002",
            name="exec",
            input=SCRIPT,
            call_id="call_script",
            status="completed",
        )
        rollout.respond("resp_2", usage_block(100, 5))
        rollout.command_item("exec-0002", "make test", 0, "ok\n", turn_id="turn-2")
        rollout.command_item("exec-0003", "make lint", 2, "E501 line too long\n", turn_id="turn-2")
        rollout.output(
            "call_script", [{"type": "input_text", "text": "Script completed\nok\n"}], custom=True
        )
        rollout.token_count()
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        assert {
            action["action_id"]: action["parent_action_id"]
            for action in doc.actions()
            if "parent_action_id" in action
        } == {"exec-0001": "call_wait", "exec-0002": "call_script", "exec-0003": "call_script"}
        script = doc.action("call_script")
        assert script["errored"] is True
        assert script["canonical"]["script_exec"]["exit_code"] == 2
        assert "output" not in doc.action("call_wait")
        assert conversion.findings == ()


class TestSubagent:
    def test_it_names_its_parent_and_is_a_subagent(self, tmp_path: Path) -> None:
        root = document(tmp_path, "subagent_with_inherited_prefix").root
        assert root["parent_reason"] == "subagent"
        assert root["parent_trajectory_id"] == PARENT_ID
        assert ours(root) == {
            "originator": "codex_exec",
            "thread_source": "subagent",
            "history_mode": "paginated",
            "multi_agent_version": "v2",
            "agent_nickname": "Ada",
            "agent_path": "/root/ada",
            "agent_role": "worker",
            "spawn_depth": 1,
            "agent_id": SESSION_ID,
            "link_source": "session_meta",
            "inherited_record_count": 4,
        }

    def test_one_rollout_is_one_document_and_one_session(self, tmp_path: Path) -> None:
        doc = document(tmp_path, "subagent_with_inherited_prefix")
        assert list(doc.trajectories) == [SESSION_ID]
        assert [record["session_id"] for record in doc.records if record["type"] == "session"] == [
            SESSION_ID
        ]

    def test_the_inherited_records_are_dropped_and_counted(self, tmp_path: Path) -> None:
        conversion, report = convert(tmp_path, ROLLOUTS["subagent_with_inherited_prefix"]())
        doc = Document(conversion.trajectories_document)
        assert [step_text(step) for step in doc.root_steps] == [
            "Count the files.",
            "",
            "Seven files.",
        ]
        assert [action["action_id"] for action in doc.actions()] == ["call_count"]
        assert CodexFidelityGap.INHERITED_HISTORY_DROPPED in report.gaps_observed
        assert report.records_dropped >= 4
        assert b"copied" not in conversion.events_document

    def test_a_fork_that_is_not_a_subagent_is_a_fork(self, tmp_path: Path) -> None:
        root = document(tmp_path, "fork").root
        assert root["parent_reason"] == "fork"
        assert root["parent_trajectory_id"] == PARENT_ID
        assert "agent_id" not in ours(root)


class TestForkWithCopiedHistory:
    """A fork's rollout can open with its parent's records: their steps say where they are from."""

    def test_the_copied_steps_name_the_thread_they_came_from(self, tmp_path: Path) -> None:
        doc = document(tmp_path, "fork_with_copied_history")
        assert [
            (step["source"], step_text(step), step.get("original_trajectory_id"))
            for step in doc.root_steps
        ] == [
            ("user", "The parent's question, copied.", PARENT_ID),
            ("agent", "", PARENT_ID),
            ("agent", "The parent's answer, copied.", PARENT_ID),
            ("user", "Try the other approach.", None),
            ("agent", "Trying it.", None),
        ]
        assert {step.get("original_trajectory_reason") for step in doc.root_steps[:3]} == {"fork"}
        assert doc.root["parent_reason"] == "fork"
        assert doc.root["parent_trajectory_id"] == PARENT_ID
        assert ours(doc.root)["copied_record_count"] == 12

    def test_the_sessions_totals_are_the_forks_own(self, tmp_path: Path) -> None:
        doc = document(tmp_path, "fork_with_copied_history")
        assert_totals_are_the_documents(doc)
        assert doc.session["final_metrics"]["total_input_tokens"] == 500
        assert doc.session["final_metrics"]["total_llm_calls"] == 1
        assert doc.root["final_metrics"]["total_input_tokens"] == 5000 + 5200 + 500

    def test_what_the_copy_left_open_ends_with_it(self, tmp_path: Path) -> None:
        doc = document(tmp_path, "fork_with_copied_history")
        copied_answer, own_answer = doc.root_steps[2], doc.root_steps[4]
        assert copied_answer["metrics"]["response_id"] == "resp_parent_2"
        assert own_answer["metrics"]["response_id"] == "resp_1"
        assert own_answer["model"]["name"] == MODEL
        assert ours(own_answer)["turn_id"] == "turn-1"

    def test_a_settings_event_in_a_fork_that_copied_nothing_marks_nothing(
        self, tmp_path: Path
    ) -> None:
        rollout = Rollout(forked_from_id=PARENT_ID, source="cli", originator="codex-tui")
        rollout.start_turn()
        rollout.user("Try the other approach.")
        rollout.assistant("Trying it.")
        rollout.close("resp_1", usage_block(500, 10))
        rollout.event(
            "thread_settings_applied", thread_id=SESSION_ID, thread_settings={"model": MODEL}
        )
        rollout.complete()
        doc = Document(convert(tmp_path, rollout.records)[0].trajectories_document)
        assert all("original_trajectory_id" not in step for step in doc.root_steps)
        assert "copied_record_count" not in ours(doc.root)
        assert doc.session["final_metrics"]["total_input_tokens"] == 500


class TestRepeatedCallId:
    def test_every_call_is_an_action_with_an_id_of_its_own(self, tmp_path: Path) -> None:
        doc = document(tmp_path, "repeated_call_id")
        assert [action["action_id"] for action in doc.actions()] == ["call_a", "call_a#2", "call_b"]
        assert [action["arguments"]["cmd"] for action in doc.actions()] == ["ls", "ls -a", "pwd"]
        assert ours(doc.action("call_a#2"))["call_id"] == "call_a"
        assert "call_id" not in ours(doc.action("call_a"))

    def test_each_output_reaches_the_call_it_answers(self, tmp_path: Path) -> None:
        doc = document(tmp_path, "repeated_call_id")
        assert [action["output"][0]["text"].splitlines()[-1] for action in doc.actions()] == [
            "run 0",
            "run 1",
            "run 2",
        ]

    def test_naming_many_calls_on_one_id_probes_each_name_once(self) -> None:
        class CountingSet(set[str]):
            probes = 0

            @override
            def __contains__(self, item: object) -> bool:
                CountingSet.probes += 1
                return super().__contains__(item)

        calls = 400
        records = Rollout(usage_records=False)
        for number in range(calls):
            records.call("exec_command", {"cmd": f"echo {number}"}, "call_a")
        own = [True] * len(records.records)
        keys = [f"record-{position}" for position in range(len(records.records))]
        planner = codex_calls._Planner(keys)
        planner._used = CountingSet()
        for position, record in enumerate(records.records):
            if record["payload"].get("type") == "function_call":
                planner.call(position, record["payload"])
        named = list(planner.plan.action_ids.values())
        assert named == ["call_a", *(f"call_a#{ordinal}" for ordinal in range(2, calls + 1))]
        assert CountingSet.probes <= 2 * calls
        assert (
            codex_calls.plan_calls(records.records, own, keys).action_ids == planner.plan.action_ids
        )

    def test_without_response_ids_a_call_is_still_one_step(self, tmp_path: Path) -> None:
        doc = document(tmp_path, "repeated_call_id")
        agent_steps = [step for step in doc.root_steps if step["source"] == "agent"]
        assert [len(step.get("actions", [])) for step in agent_steps] == [1, 1, 1, 0]
        assert all("response_id" not in step["metrics"] for step in agent_steps)
        assert [step["metrics"]["input_tokens"] for step in agent_steps] == [300, 301, 302, 310]


class TestCompaction:
    def test_it_is_a_system_step_with_the_summary(self, tmp_path: Path) -> None:
        conversion, report = convert(tmp_path, ROLLOUTS["compaction"]())
        doc = Document(conversion.trajectories_document)
        steps = [step for step in doc.root_steps if "compaction" in step]
        assert len(steps) == 1
        step = steps[0]
        assert step["source"] == "system"
        assert step["compaction"]["boundary"] == "replace"
        assert step["compaction"]["summary"].startswith("The user asked for a summary")
        assert ours(step["compaction"]) == {
            "window_number": 2,
            "window_id": "window-2",
            "compaction_response_id": "resp_compact",
            "replacement_history_items": 1,
        }
        assert CodexFidelityGap.COMPACTION_UNHANDLED not in report.gaps_observed
        assert doc.root_steps.index(step) == 2

    @pytest.mark.parametrize("form", ["context_compacted", "ContextCompaction"])
    def test_a_rollout_with_only_the_event_form_still_gets_the_step(
        self, tmp_path: Path, form: str
    ) -> None:
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("Go on.")
        rollout.assistant("Going.")
        rollout.close("resp_1", usage_block(100, 5))
        if form == "context_compacted":
            rollout.event("context_compacted")
        else:
            rollout.event("item_completed", item={"type": "ContextCompaction", "id": "cc_1"})
        rollout.user("And then?")
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        assert ["compaction" in step for step in doc.root_steps] == [False, False, True, False]
        assert conversion.findings == ()

    def test_each_compaction_is_a_step_whichever_record_holds_it(self, tmp_path: Path) -> None:
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("First.")
        rollout.assistant("One.")
        rollout.close("resp_1", usage_block(300, 5))
        rollout.complete()
        rollout.add("compacted", {"message": "The first summary.", "replacement_history": []})
        rollout.event("item_completed", item={"type": "ContextCompaction", "id": "cc_1"})
        rollout.event("context_compacted")
        rollout.start_turn("turn-2")
        rollout.user("Second.")
        rollout.assistant("Two.")
        rollout.close("resp_2", usage_block(300, 5))
        rollout.complete("turn-2")
        rollout.event("context_compacted")
        rollout.start_turn("turn-3")
        rollout.user("Third.")
        rollout.assistant("Three.")
        rollout.close("resp_3", usage_block(300, 5))
        rollout.complete("turn-3")
        rollout.add("compacted", {"message": "The third summary.", "replacement_history": []})
        rollout.add("compacted", {"message": "The fourth summary.", "replacement_history": []})
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        assert [
            step["compaction"].get("summary") if "compaction" in step else step_text(step)
            for step in doc.root_steps
        ] == [
            "First.",
            "One.",
            "The first summary.",
            "Second.",
            "Two.",
            None,
            "Third.",
            "Three.",
            "The third summary.",
            "The fourth summary.",
        ]
        assert conversion.findings == ()


#: One whole fragment the Codex harness writes, each a text block of a
#: ``role: user`` message. The conformance tool's own reader is held to the
#: same list (``conformance/tests/test_conformance_oracle_raw.py``).
HARNESS_FRAGMENTS: Final = (
    "<turn_aborted>\nThe user interrupted the previous turn.\n</turn_aborted>",
    "  <turn_aborted>\ninterrupted\n</turn_aborted>\n",
    "<TURN_ABORTED>interrupted</TURN_ABORTED>",
    "<environment_context>\n  <cwd>/work</cwd>\n</environment_context>",
    "<user_instructions>Use tabs.</user_instructions>",
    "<user_shell_command>\n<command>\nls\n</command>\n</user_shell_command>",
    "<subagent_notification>{}</subagent_notification>",
    "<skill>\n<name>lint</name>\n</skill>",
    "<recommended_plugins>\n- lint\n</recommended_plugins>",
    "<agent_message_board_notification>one new note</agent_message_board_notification>",
    "<user_action>\n  <action>review</action>\n</user_action>",
    "# AGENTS.md instructions for /work\n\n<INSTRUCTIONS>\nUse tabs.\n</INSTRUCTIONS>",
    "# agents.md instructions for /work\n\n<instructions>\nUse tabs.\n</instructions>",
    "<goal_context>Keep going.</goal_context>",
    '<codex_internal_context source="goal">\nKeep going.\n</codex_internal_context>',
    '<codex_internal_context source="goal_2">x</codex_internal_context>',
    '<hook_prompt hook_run_id="run-1">Retry with tests.</hook_prompt>',
    "<external_notes>Remember the deadline.</external_notes>",
    "<external_calendar>busy until noon</external_calendar>",
    "Warning: The maximum number of unified exec processes you can keep open is 4.",
    "Warning: apply_patch was requested via sh. Use the apply_patch tool instead of exec_command.",
    "Warning: Your account was flagged for potentially high-risk cyber activity.",
)
#: Text a person typed, an element of their own and a near miss of each
#: harness form included.
PERSONS_TEXTS: Final = (
    "fix the login bug",
    "<task>Fix the login check and add a test.</task>",
    "<div>why does this render twice?</div>",
    "<p>one</p>\nplease explain\n<p>two</p>",
    "<turn_aborted>interrupted</turn_aborted> and then what?",
    "Is <turn_aborted>this</turn_aborted> yours?",
    "<turn_aborted>one</turn_aborted> and then <skill>two</skill> more",
    "what does <turn_aborted> mean?",
    "<turn_aborted_twice>interrupted</turn_aborted_twice>",
    '<turn_aborted reason="user">interrupted</turn_aborted>',
    "<environment_context>x</turn_aborted>",
    "<environment_contexts>x</environment_contexts>",
    "# AGENTS.md instructions are hard to follow",
    "<GOAL_CONTEXT>Keep going.</GOAL_CONTEXT>",
    "<codex_internal_context>no source</codex_internal_context>",
    '<codex_internal_context source="Goal">x</codex_internal_context>',
    '<codex_internal_context source="">x</codex_internal_context>',
    "<hook_prompt>no run</hook_prompt>",
    '<hook_prompt hook_run_id=" ">blank run</hook_prompt>',
    "<external_notes>never closed",
    "<external_calendar>busy until noon</external_notes>",
    "<EXTERNAL_notes>x</EXTERNAL_notes>",
    "Warning: apply_patch was requested via sh.",
    "Warning: the build is slow today",
)


class TestStepSources:
    def test_injected_context_is_a_system_step(self, tmp_path: Path) -> None:
        doc = document(tmp_path, "injected_context_and_empty_message")
        assert [step["source"] for step in doc.root_steps[:3]] == ["system", "system", "user"]
        assert step_text(doc.root_steps[0]) == ENVIRONMENT_CONTEXT
        assert ours(doc.root_steps[0])["role"] == "user"
        assert ours(doc.root_steps[1])["content_kinds"] == ["goal.internal_context"]
        assert "role" not in ours(doc.root_steps[2])

    def test_what_a_person_typed_is_exactly_the_user_steps(self, tmp_path: Path) -> None:
        doc = document(tmp_path, "injected_context_and_empty_message")
        typed = [step_text(step) for step in doc.root_steps if step["source"] == "user"]
        assert typed == ["Fix the flaky test."]

    @pytest.mark.parametrize(
        ("text", "kinds", "person"),
        [
            ("Fix it.", None, True),
            ("<environment_context>x</environment_context>", None, False),
            ("<div>is this valid html?", None, True),
            ("<b>bold</b> or <i>italic</i>?", None, True),
            ("<environment_context>x</environment_context>", ["user.text"], True),
            ("Keep going.", ["goal.internal_context"], False),
            ("", None, True),
            *((text, None, False) for text in HARNESS_FRAGMENTS),
            *((text, None, True) for text in PERSONS_TEXTS),
        ],
    )
    def test_the_rule(self, text: str, kinds: list[str] | None, person: bool) -> None:
        assert typed_by_person(user_message(text, kinds)) is person

    def test_the_marked_fragments_are_a_closed_list(self) -> None:
        assert HARNESS_MARKERS == (
            ("# AGENTS.md instructions", "</INSTRUCTIONS>"),
            ("<environment_context>", "</environment_context>"),
            ("<agent_message_board_notification>", "</agent_message_board_notification>"),
            ("<skill>", "</skill>"),
            ("<user_shell_command>", "</user_shell_command>"),
            ("<turn_aborted>", "</turn_aborted>"),
            ("<subagent_notification>", "</subagent_notification>"),
            ("<recommended_plugins>", "</recommended_plugins>"),
            ("<user_instructions>", "</user_instructions>"),
            ("<user_action>", "</user_action>"),
        )

    @pytest.mark.parametrize(("opening", "closing"), HARNESS_MARKERS)
    def test_a_message_that_is_one_marked_fragment_is_not_the_persons(
        self, opening: str, closing: str
    ) -> None:
        fragment = f"{opening}\nwritten by Codex\n{closing}"
        assert not typed_by_person(user_message(fragment))
        assert not typed_by_person(user_message(f"  {fragment.upper()}\n"))
        assert typed_by_person(user_message(f"{fragment} and me"))
        assert typed_by_person(user_message(f"me and {fragment}"))

    @pytest.mark.parametrize(
        "prompt",
        [
            "<task>Fix the login check and add a test.</task>",
            "<div>why does this render twice?</div>",
            "<p>one</p>\nplease explain\n<p>two</p>",
        ],
    )
    def test_a_prompt_that_is_an_element_of_the_persons_own_is_a_user_step(
        self, tmp_path: Path, prompt: str
    ) -> None:
        rollout = Rollout()
        rollout.start_turn()
        rollout.message("user", ENVIRONMENT_CONTEXT)
        rollout.message("user", prompt)
        rollout.assistant("On it.")
        rollout.close("resp_1", usage_block(100, 5))
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        assert [step["source"] for step in doc.root_steps] == ["system", "user", "agent"]
        assert step_text(doc.root_steps[1]) == prompt
        assert "role" not in ours(doc.root_steps[1])

    def test_an_empty_assistant_message_is_a_step_that_holds_its_call(self, tmp_path: Path) -> None:
        doc = document(tmp_path, "injected_context_and_empty_message")
        empty, answer = doc.root_steps[3:]
        assert empty["source"] == "agent"
        assert "content" not in empty
        assert ours(empty)["empty_message"] is True
        assert empty["metrics"]["input_tokens"] == 400
        assert empty["metrics"]["response_id"] == "resp_1"
        assert answer["metrics"]["input_tokens"] == 450
        assert doc.root["final_metrics"]["total_input_tokens"] == 850


#: A ``metrics`` member and the ``final_metrics`` member that totals it.
TOTALS = (
    ("input_tokens", "total_input_tokens"),
    ("output_tokens", "total_output_tokens"),
    ("cache_read_tokens", "total_cache_read_tokens"),
    ("cache_write_tokens", "total_cache_write_tokens"),
    ("reasoning_tokens", "total_reasoning_tokens"),
)


def assert_totals_are_the_documents(doc: Document) -> None:
    """Every trajectory's totals are its steps', and the session's are every native step's.

    Each cost is an estimate, and the count of model calls is the count of
    steps that state metrics.
    """
    native: list[dict[str, Any]] = []
    for trajectory_id, trajectory in doc.trajectories.items():
        steps = doc.steps[trajectory_id]
        native += [step for step in steps if "original_trajectory_id" not in step]
        _assert_totals(trajectory.get("final_metrics", {}), steps)
    _assert_totals(doc.session.get("final_metrics", {}), native)


def _assert_totals(totals: dict[str, Any], steps: list[dict[str, Any]]) -> None:
    metered = [step["metrics"] for step in steps if "metrics" in step]
    for member, total in TOTALS:
        assert totals.get(total, 0) == sum(metrics.get(member, 0) for metrics in metered)
    assert totals.get("total_llm_calls", 0) == len(metered)
    assert totals.get("cost_source", "estimated") == "estimated"
    assert {metrics.get("cost_source", "estimated") for metrics in metered} <= {"estimated"}
    if "total_cost_usd" in totals:
        assert totals["total_cost_usd"] == pytest.approx(
            sum(metrics["cost_usd"] for metrics in metered)
        )


def agent_steps(doc: Document) -> list[dict[str, Any]]:
    return [step for step in doc.root_steps if step["source"] == "agent"]


class TestWhereAModelCallEnds:
    """A ``user`` or ``system`` step and a tool output each end the model call before them."""

    def test_a_rollout_of_response_items_only(self, tmp_path: Path) -> None:
        rollout = Rollout(usage_records=False, ordinals=False)
        rollout.add("turn_context", {"cwd": "/work/demo", "model": MODEL})
        rollout.message("user", "First question.")
        rollout.assistant("First answer.", phase=None)
        rollout.message("user", "Second question.")
        rollout.assistant("Second answer.", phase=None)
        rollout.message("user", "Third question.")
        rollout.call("shell", {"command": ["ls"]}, "call_list")
        rollout.output("call_list", json.dumps({"output": "a\n", "metadata": {"exit_code": 0}}))
        rollout.assistant("Third answer.", phase=None)
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        assert [(step["source"], step_text(step)) for step in doc.root_steps] == [
            ("user", "First question."),
            ("agent", "First answer."),
            ("user", "Second question."),
            ("agent", "Second answer."),
            ("user", "Third question."),
            ("agent", ""),
            ("agent", "Third answer."),
        ]
        assert [step["model"]["name"] for step in agent_steps(doc)] == [MODEL] * 4
        assert conversion.findings == ()

    @pytest.mark.parametrize("usage_records", [True, False])
    def test_a_response_with_no_usage_is_not_joined_to_the_one_after_the_next_prompt(
        self, tmp_path: Path, usage_records: bool
    ) -> None:
        rollout = Rollout(usage_records=usage_records)
        rollout.start_turn()
        rollout.user("First question.")
        rollout.assistant("A partial answer.", phase=None)
        rollout.user("Second question.")
        rollout.assistant("The answer to the second.", phase=None)
        rollout.close("resp_2", usage_block(700, 9))
        rollout.complete()
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        assert [(step["source"], step_text(step)) for step in doc.root_steps] == [
            ("user", "First question."),
            ("agent", "A partial answer."),
            ("user", "Second question."),
            ("agent", "The answer to the second."),
        ]
        partial, answer = agent_steps(doc)
        assert "metrics" not in partial
        assert answer["metrics"]["input_tokens"] == 700
        assert answer["metrics"].get("response_id") == ("resp_2" if usage_records else None)
        assert [step["model"]["name"] for step in (partial, answer)] == [MODEL, MODEL]
        assert doc.root["final_metrics"]["total_llm_calls"] == 2
        assert conversion.findings == ()

    def test_an_error_between_a_partial_answer_and_its_retry(self, tmp_path: Path) -> None:
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("Go.")
        rollout.assistant("A partial answer.", phase=None)
        rollout.event("error", message="stream disconnected")
        rollout.assistant("The whole answer.", phase=None)
        rollout.close("resp_1", usage_block(100, 5))
        rollout.complete()
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        assert [(step["source"], step_text(step)) for step in doc.root_steps] == [
            ("user", "Go."),
            ("agent", "A partial answer."),
            ("system", "stream disconnected"),
            ("agent", "The whole answer."),
        ]
        partial, answer = agent_steps(doc)
        assert "metrics" not in partial
        assert answer["metrics"]["response_id"] == "resp_1"
        assert conversion.findings == ()

    def test_a_tool_output_ends_the_step_where_the_rollout_states_no_usage(
        self, tmp_path: Path
    ) -> None:
        rollout = Rollout(usage_records=False)
        rollout.start_turn()
        rollout.user("Go.")
        rollout.call("exec_command", {"cmd": "ls"}, "call_list")
        rollout.event("token_count", info=None)
        rollout.output("call_list", "Process exited with code 0\nOutput:\na\n")
        rollout.call("exec_command", {"cmd": "pwd"}, "call_where")
        rollout.event("token_count", info=None)
        rollout.output("call_where", "Process exited with code 0\nOutput:\n/work/demo\n")
        rollout.assistant("Done.", phase=None)
        rollout.complete()
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        steps = agent_steps(doc)
        assert [[action["action_id"] for action in step.get("actions", [])] for step in steps] == [
            ["call_list"],
            ["call_where"],
            [],
        ]
        assert [step["model"]["name"] for step in steps] == [MODEL] * 3
        assert conversion.findings == ()


class TestApproval:
    def test_a_decision_the_rollout_states_is_the_actions_approval(self, tmp_path: Path) -> None:
        doc = document(tmp_path, "approval")
        denied = doc.action("call_clean")
        assert denied["approval"] == {
            "decision": "rejected",
            "authority": "user",
            "decision_time": "2026-11-02T10:00:09.000Z",
        }
        assert ours(denied)["approval_decision"] == "denied"

    def test_a_request_with_no_answer_is_kept_without_a_decision(self, tmp_path: Path) -> None:
        asked = document(tmp_path, "approval").action("call_deploy")
        assert "approval" not in asked
        assert ours(asked) == {
            "item_type": "function_call",
            "status": "completed",
            "approval_event": "exec_approval_request",
            "approval_reason": "writes outside the workspace",
            "exit_code": 0,
        }


class TestReasoning:
    def test_reasoning_items_are_reasoning_parts(self, tmp_path: Path) -> None:
        step = document(tmp_path, "reasoning").root_steps[1]
        summarized, sealed, text = step["content"]
        assert summarized == {
            "type": "reasoning",
            "reasoning": {
                "text": "The loop is quadratic.",
                "summarized": True,
                "signature": "gAAAA-sealed",
            },
        }
        assert sealed == {"type": "reasoning", "reasoning": {"signature": "gAAAA-sealed"}}
        assert text["text"] == "The loop is quadratic."
        assert ours(text) == {"phase": "final_answer"}

    def test_reasoning_tokens_are_inside_the_output_tokens(self, tmp_path: Path) -> None:
        metrics = document(tmp_path, "reasoning").root_steps[1]["metrics"]
        assert metrics["reasoning_tokens"] == 250
        assert metrics["output_tokens"] == 300

    def test_the_gap_it_closes_is_no_longer_reported(self, tmp_path: Path) -> None:
        _conversion, report = convert(tmp_path, ROLLOUTS["reasoning"]())
        assert report.gaps_observed == frozenset({CodexFidelityGap.NON_ITEM_RECORDS_DROPPED})


class TestRollback:
    def test_the_undone_turn_is_a_sibling_trajectory(self, tmp_path: Path) -> None:
        doc = document(tmp_path, "rollback")
        branch = f"{SESSION_ID}#rewind-1"
        assert list(doc.trajectories) == [SESSION_ID, branch]
        assert [step_text(step) for step in doc.root_steps] == [
            "Name the function.",
            "Call it parse.",
            "Now rename it.",
            "Renamed.",
        ]
        assert [step_text(step) for step in doc.steps[branch]] == ["Now delete it.", "Deleted."]
        assert doc.trajectories[branch]["parent_reason"] == "rewind"
        assert doc.trajectories[branch]["parent_trajectory_id"] == SESSION_ID
        assert doc.trajectories[branch]["agent"]["name"] == "codex"

    def test_a_rollback_to_a_point_inside_a_step_starts_no_sibling_trajectory(
        self, tmp_path: Path
    ) -> None:
        """The undone turn added to the step before it, so that step stays whole and the session's own.

        An output for a call the rollout does not hold is a step, and the
        undone turn's second output for that call is added to it. A branch
        after the first output would leave the step in a rewind's trajectory
        as a copy, with the second output in no step of the session's own.
        """
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("Go.")
        rollout.output("call_lost", "the first output")
        rollout.complete()
        rollout.start_turn("turn-2")
        rollout.user("Again.")
        rollout.output("call_lost", "the second output")
        rollout.complete("turn-2")
        rollout.event("thread_rolled_back", num_turns=1)
        rollout.start_turn("turn-3")
        rollout.user("Now rename it.")
        rollout.assistant("Renamed.")
        rollout.close("resp_3", usage_block(330, 6))
        rollout.complete("turn-3")
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        assert list(doc.trajectories) == [SESSION_ID]
        assert b"original_trajectory_id" not in conversion.trajectories_document
        assert b"the second output" in conversion.trajectories_document
        assert [step["source"] for step in doc.root_steps] == [
            "user",
            "agent",
            "user",
            "user",
            "agent",
        ]

    def test_the_undone_calls_tokens_leave_the_trunk(self, tmp_path: Path) -> None:
        doc = document(tmp_path, "rollback")
        assert_totals_are_the_documents(doc)
        assert doc.root["final_metrics"]["total_input_tokens"] == 300 + 330
        assert (
            doc.trajectories[f"{SESSION_ID}#rewind-1"]["final_metrics"]["total_input_tokens"] == 320
        )
        assert doc.session["final_metrics"]["total_input_tokens"] == 300 + 320 + 330
        assert doc.session["final_metrics"]["total_llm_calls"] == 3


class TestStatusAndStopReason:
    def test_an_aborted_turn_is_cancelled(self, tmp_path: Path) -> None:
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("Start the long job.")
        rollout.assistant("Starting.", phase="commentary")
        rollout.call("exec_command", {"cmd": "sleep 600"}, "call_sleep")
        rollout.respond("resp_1", usage_block(200, 9))
        rollout.event("turn_aborted", reason="interrupted")
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        assert doc.root["status"] == "cancelled"
        assert doc.root_steps[-1]["stop_reason"] == "cancelled"
        assert "end_time" not in doc.action("call_sleep")
        assert conversion.findings == ()

    def test_an_abort_before_any_output_leaves_the_last_turn_alone(self, tmp_path: Path) -> None:
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("Say hi.")
        rollout.assistant("Hi.")
        rollout.close("resp_1", usage_block(100, 2))
        rollout.complete()
        rollout.start_turn("turn-2")
        rollout.user("Now wait.")
        rollout.event("turn_aborted", reason="interrupted")
        doc = Document(convert(tmp_path, rollout.records)[0].trajectories_document)
        assert doc.root_steps[1]["stop_reason"] == "completed"
        assert doc.root["status"] == "cancelled"

    def test_an_open_turn_is_running(self, tmp_path: Path) -> None:
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("Begin.")
        rollout.call("exec_command", {"cmd": "make"}, "call_make")
        doc = Document(convert(tmp_path, rollout.records)[0].trajectories_document)
        assert doc.root["status"] == "running"

    def test_an_error_event_is_a_system_step_and_a_failed_trajectory(self, tmp_path: Path) -> None:
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("Begin.")
        rollout.event("error", message="stream disconnected")
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        assert doc.root_steps[-1]["error"] == {"message": "stream disconnected"}
        assert doc.root_steps[-1]["source"] == "system"
        assert doc.root["status"] == "failed"
        assert conversion.findings == ()


class TestTimes:
    """No step starts before the step ahead of it, and a record's own time is never lost."""

    def test_a_step_dated_before_the_one_ahead_keeps_its_records_time(self, tmp_path: Path) -> None:
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("Go.")
        ahead = "2026-11-02T12:00:00.000Z"
        rollout.records[-1]["timestamp"] = ahead
        rollout.message("developer", "<permissions>sandboxed</permissions>")
        rollout.assistant("Going.")
        rollout.close("resp_1", usage_block(100, 5))
        rollout.respond("resp_2", usage_block(40, 1))
        rollout.event("error", message="stream disconnected")
        rollout.add("compacted", {"message": "A summary.", "replacement_history": []})
        developer, answer, usage, error, compacted = (
            rollout.records[index]["timestamp"] for index in (4, 5, 8, 9, 10)
        )
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        assert [step["source"] for step in doc.root_steps] == [
            "user",
            "system",
            "agent",
            "agent",
            "system",
            "system",
        ]
        assert [step["start_time"] for step in doc.root_steps] == [ahead] * 6
        assert [ours(step).get("recorded_time") for step in doc.root_steps] == [
            None,
            developer,
            answer,
            usage,
            error,
            compacted,
        ]
        assert developer < answer < usage < error < compacted < ahead
        assert conversion.findings == ()

    def test_a_step_an_output_with_no_call_opens_keeps_its_records_time(
        self, tmp_path: Path
    ) -> None:
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("Go.")
        ahead = "2026-11-02T12:00:00.000Z"
        rollout.records[-1]["timestamp"] = ahead
        rollout.output("call_gone", "late")
        late = rollout.records[-1]["timestamp"]
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        _user, opened = doc.root_steps
        assert late < ahead
        assert opened["start_time"] == ahead
        assert ours(opened).get("recorded_time") == late
        assert [action["action_id"] for action in opened["actions"]] == ["call_gone"]
        assert conversion.findings == ()

    def test_a_record_with_no_time_ahead_of_every_dated_one_takes_the_first_time(
        self, tmp_path: Path
    ) -> None:
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("Go.")
        rollout.assistant("Going.")
        rollout.close("resp_1", usage_block(100, 5))
        for record in rollout.records[:4]:
            del record["timestamp"]
        first_dated = rollout.records[4]["timestamp"]
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        user, answer = doc.root_steps
        assert user["start_time"] == first_dated
        assert answer["start_time"] == first_dated
        assert "recorded_time" not in ours(user)
        assert doc.session["start_time"] == first_dated
        assert conversion.findings == ()

    def test_a_rollout_with_no_dated_record_reads_the_epoch(self, tmp_path: Path) -> None:
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("Go.")
        rollout.assistant("Going.")
        for record in rollout.records:
            del record["timestamp"]
        doc = Document(convert(tmp_path, rollout.records)[0].trajectories_document)
        assert {step["start_time"] for step in doc.root_steps} == {"1970-01-01T00:00:00Z"}


class TestTokens:
    """The inclusive rule, and the totals of a session whose provider excludes cache tokens."""

    def test_input_tokens_that_exclude_the_cache_are_made_inclusive(self, tmp_path: Path) -> None:
        doc = document(tmp_path, "exclusive_input_tokens")
        first, second = (step["metrics"] for step in doc.root_steps if step["source"] == "agent")
        assert (first["input_tokens"], first["cache_read_tokens"], first["cache_write_tokens"]) == (
            10_002,
            0,
            10_000,
        )
        assert (
            second["input_tokens"],
            second["cache_read_tokens"],
            second["cache_write_tokens"],
        ) == (
            10_102,
            10_000,
            100,
        )
        assert ours(first) == {"total_tokens": 10_032, "reported_input_tokens": 2}

    def test_the_session_total_is_the_sum_of_its_calls(self, tmp_path: Path) -> None:
        totals = document(tmp_path, "exclusive_input_tokens").root["final_metrics"]
        assert totals["total_input_tokens"] == 10_002 + 10_102
        assert totals["total_cache_read_tokens"] == 10_000
        assert totals["total_cache_write_tokens"] == 10_100
        assert totals["total_output_tokens"] == 40
        assert totals["total_input_tokens"] >= (
            totals["total_cache_read_tokens"] + totals["total_cache_write_tokens"]
        )

    def test_the_uncached_remainder_is_priced_as_input(self, tmp_path: Path) -> None:
        exclusive = document(tmp_path / "x", "exclusive_input_tokens").root_steps[1]["metrics"]
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("Read the file.")
        rollout.call("exec_command", {"cmd": "cat notes.txt"}, "call_read")
        rollout.close("resp_1", usage_block(10_002, 30, cache_write=10_000))
        inclusive = Document(convert(tmp_path / "i", rollout.records)[0].trajectories_document)
        assert exclusive["cost_usd"] == inclusive.root_steps[1]["metrics"]["cost_usd"]

    @pytest.mark.parametrize(
        ("usage", "input_tokens", "reported"),
        [
            (usage_block(1200, 40, cached=1000, cache_write=150), 1200, None),
            (usage_block(2, 30, cache_write=10_000, exclusive=True), 10_002, 2),
            (usage_block(9000, 5, cached=4000, exclusive=True), 13_000, 9000),
            ({"input_tokens": 3, "cached_input_tokens": 500, "output_tokens": 1}, 503, 3),
            ({"input_tokens": 700, "output_tokens": 9, "total_tokens": 99_999}, 700, None),
            (usage_block(0, 0), 0, None),
            (
                {
                    "input_tokens": 1000,
                    "cached_input_tokens": 80,
                    "output_tokens": 90,
                    "reasoning_output_tokens": 80,
                    "total_tokens": 1170,
                },
                1080,
                1000,
            ),
            (
                {
                    "input_tokens": 1000,
                    "cached_input_tokens": 600,
                    "output_tokens": 90,
                    "reasoning_output_tokens": 80,
                    "total_tokens": 1770,
                },
                1600,
                1000,
            ),
        ],
    )
    def test_how_a_usage_block_is_read(
        self, usage: dict[str, int], input_tokens: int, reported: int | None
    ) -> None:
        normalized = normalize_usage(usage)
        assert normalized is not None
        assert normalized.input_tokens == input_tokens
        assert normalized.reported_input_tokens == reported
        assert normalized.input_tokens >= (normalized.cache_read_tokens or 0) + (
            normalized.cache_write_tokens or 0
        )

    @pytest.mark.parametrize(
        ("usage", "output_tokens", "reported"),
        [
            (usage_block(500, 300, reasoning=250), 300, None),
            (
                {
                    "input_tokens": 100,
                    "output_tokens": 20,
                    "reasoning_output_tokens": 300,
                    "total_tokens": 420,
                },
                320,
                20,
            ),
            (
                {
                    "input_tokens": 100,
                    "output_tokens": 200,
                    "reasoning_output_tokens": 150,
                    "total_tokens": 450,
                },
                350,
                200,
            ),
            ({"input_tokens": 10, "output_tokens": 4, "reasoning_output_tokens": 9}, 13, 4),
            (
                {
                    "input_tokens": 2,
                    "cached_input_tokens": 900,
                    "output_tokens": 30,
                    "reasoning_output_tokens": 70,
                    "total_tokens": 1002,
                },
                100,
                30,
            ),
            (
                {
                    "input_tokens": 1000,
                    "cached_input_tokens": 80,
                    "output_tokens": 90,
                    "reasoning_output_tokens": 80,
                    "total_tokens": 1170,
                },
                90,
                None,
            ),
            (
                {
                    "input_tokens": 1000,
                    "cached_input_tokens": 600,
                    "output_tokens": 90,
                    "reasoning_output_tokens": 80,
                    "total_tokens": 1770,
                },
                170,
                90,
            ),
        ],
    )
    def test_how_a_usage_blocks_output_is_read(
        self, usage: dict[str, int], output_tokens: int, reported: int | None
    ) -> None:
        normalized = normalize_usage(usage)
        assert normalized is not None
        assert normalized.output_tokens == output_tokens
        assert normalized.reported_output_tokens == reported
        assert normalized.output_tokens >= (normalized.reasoning_tokens or 0)

    def test_reasoning_tokens_outside_the_output_are_added_to_it(self, tmp_path: Path) -> None:
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("Think it through.")
        rollout.reasoning(summary="Thinking.")
        rollout.assistant("Done.")
        rollout.close(
            "resp_1",
            {
                "input_tokens": 100,
                "cached_input_tokens": 0,
                "output_tokens": 20,
                "reasoning_output_tokens": 300,
                "total_tokens": 420,
            },
        )
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        metrics = agent_steps(doc)[0]["metrics"]
        assert (metrics["output_tokens"], metrics["reasoning_tokens"]) == (320, 300)
        assert ours(metrics) == {"total_tokens": 420, "reported_output_tokens": 20}
        assert doc.root["final_metrics"]["total_output_tokens"] == 320
        assert conversion.findings == ()

    def test_what_is_not_a_usage_block_has_no_counts(self) -> None:
        assert normalize_usage("not a usage block") is None

    def test_a_repeated_token_count_closes_nothing(self, tmp_path: Path) -> None:
        rollout = Rollout(usage_records=False)
        rollout.start_turn()
        rollout.user("Two things.")
        rollout.assistant("First.", phase=None)
        rollout.close("unused", usage_block(100, 5))
        rollout.assistant("Second,", phase=None)
        rollout.token_count()
        rollout.assistant("continued.", phase=None)
        rollout.close("unused", usage_block(120, 7))
        doc = Document(convert(tmp_path, rollout.records)[0].trajectories_document)
        agent_steps = [step for step in doc.root_steps if step["source"] == "agent"]
        assert [step_text(step) for step in agent_steps] == ["First.", "Second,\n\ncontinued."]
        assert [step["metrics"]["input_tokens"] for step in agent_steps] == [100, 120]
        assert doc.root["final_metrics"]["total_input_tokens"] == 220

    def test_a_usage_record_with_no_items_is_a_step_of_its_own(self, tmp_path: Path) -> None:
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("Hello.")
        rollout.assistant("Hi.")
        rollout.close("resp_1", usage_block(100, 5))
        rollout.close("resp_2", usage_block(40, 0))
        doc = Document(convert(tmp_path, rollout.records)[0].trajectories_document)
        first, second = doc.root_steps[1:]
        assert first["metrics"]["input_tokens"] == 100
        assert second["metrics"] | {"response_id": "resp_2"} == second["metrics"]
        assert second["metrics"]["input_tokens"] == 40
        assert ours(second) == {"response_without_items": True}

    @pytest.mark.parametrize("place", ["after_its_record", "after_its_event", "after_the_output"])
    @pytest.mark.parametrize("again", [usage_block(1000, 50), usage_block(1000, 55)])
    def test_a_usage_record_written_again_for_an_ended_response_ends_nothing(
        self, tmp_path: Path, place: str, again: dict[str, int]
    ) -> None:
        """One ``response_id`` in two records, no item between them: the response is one step, counted once."""
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("Run the tests.")
        rollout.assistant("Running them now.", phase="commentary")
        rollout.call("exec_command", {"cmd": "make test"}, "call_test")
        rollout.respond("resp_1", usage_block(1000, 50))
        repeat = {"response_id": "resp_1", "turn_id": "turn-1", "usage": dict(again)}
        if place == "after_its_record":
            rollout.add("token_usage_record", repeat)
        rollout.token_count()
        if place == "after_its_event":
            rollout.add("token_usage_record", repeat)
        rollout.output("call_test", "Process exited with code 0\nOutput:\nok\n")
        if place == "after_the_output":
            rollout.add("token_usage_record", repeat)
        rollout.assistant("All tests pass.")
        rollout.close("resp_2", usage_block(1100, 10))
        rollout.complete()
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        first, second = agent_steps(doc)
        assert step_text(first) == "Running them now."
        assert [action["action_id"] for action in first["actions"]] == ["call_test"]
        assert ours(first)["session_step_id"] == 2
        assert "response_without_items" not in ours(first)
        assert (
            first["metrics"]
            | {
                "response_id": "resp_1",
                "input_tokens": 1000,
                "output_tokens": 50,
            }
            == (first["metrics"])
        )
        assert (step_text(second), ours(second)["session_step_id"]) == ("All tests pass.", 3)
        totals = doc.root["final_metrics"]
        assert (totals["total_input_tokens"], totals["total_output_tokens"]) == (2100, 60)
        assert totals["total_llm_calls"] == 2
        assert conversion.findings == ()

    def test_a_usage_record_that_repeats_a_response_id_after_new_items_ends_their_call(
        self, tmp_path: Path
    ) -> None:
        """The second call is a step of its own with its usage, and the id names the first alone."""
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("Run the tests.")
        rollout.assistant("Running them now.", phase="commentary")
        rollout.call("exec_command", {"cmd": "make test"}, "call_test")
        rollout.close("resp_1", usage_block(1000, 50, cached=900))
        rollout.output("call_test", "Process exited with code 0\nOutput:\nok\n")
        rollout.assistant("All tests pass.")
        rollout.close("resp_1", usage_block(400, 10, cache_write=None))
        rollout.complete()
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        first, second = agent_steps(doc)
        assert (step_text(first), ours(first)["session_step_id"]) == ("Running them now.", 2)
        assert (first["metrics"]["response_id"], first["metrics"]["input_tokens"]) == (
            "resp_1",
            1000,
        )
        assert (step_text(second), ours(second)["session_step_id"]) == ("All tests pass.", 3)
        assert (second["metrics"]["input_tokens"], second["metrics"]["output_tokens"]) == (400, 10)
        assert "response_id" not in second["metrics"]
        assert (first["metrics"]["cache_read_tokens"], second["metrics"]["cache_read_tokens"]) == (
            900,
            0,
        )
        totals = doc.root["final_metrics"]
        assert (totals["total_input_tokens"], totals["total_output_tokens"]) == (1400, 60)
        assert totals["total_llm_calls"] == 2
        assert conversion.findings == ()
        assert conversion.is_clean

    @pytest.mark.parametrize("item", ["tool_search_call", "local_shell_call"])
    def test_a_token_count_with_no_modeled_item_is_a_step_of_its_own(
        self, tmp_path: Path, item: str
    ) -> None:
        rollout = Rollout(usage_records=False)
        rollout.start_turn()
        rollout.user("Find the tool.")
        rollout.item(item, call_id="call_search", status="completed")
        rollout.close("unused", usage_block(1000, 50))
        rollout.assistant("Found it.")
        rollout.close("unused", usage_block(1100, 10))
        rollout.complete()
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        search, answer = agent_steps(doc)
        assert ours(search) == {"response_without_items": True}
        assert search["model"]["name"] == MODEL
        assert (search["metrics"]["input_tokens"], search["metrics"]["output_tokens"]) == (1000, 50)
        assert step_text(answer) == "Found it."
        assert (answer["metrics"]["input_tokens"], answer["metrics"]["output_tokens"]) == (1100, 10)
        totals = doc.root["final_metrics"]
        assert (totals["total_input_tokens"], totals["total_output_tokens"]) == (2100, 60)
        assert conversion.findings == ()

    def test_a_token_count_of_zeros_is_no_step(self, tmp_path: Path) -> None:
        rollout = Rollout(usage_records=False)
        rollout.start_turn()
        rollout.user("Hello.")
        rollout.assistant("Hi.")
        rollout.close("unused", usage_block(100, 5))
        rollout.event(
            "token_count",
            info={
                "total_token_usage": {**usage_block(0, 0), "total_tokens": 258_400},
                "last_token_usage": {**usage_block(0, 0), "total_tokens": 258_295},
            },
        )
        doc = Document(convert(tmp_path, rollout.records)[0].trajectories_document)
        assert [step_text(step) for step in agent_steps(doc)] == ["Hi."]
        assert doc.root["final_metrics"]["total_input_tokens"] == 100

    def test_a_token_count_that_arrives_after_the_next_response_began_ends_nothing(
        self, tmp_path: Path
    ) -> None:
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("List the files.")
        rollout.call("exec_command", {"cmd": "ls"}, "call_list")
        rollout.respond("resp_1", usage_block(1000, 50))
        rollout.output("call_list", "Process exited with code 0\nOutput:\na\n")
        rollout.reasoning(summary="One file.")
        rollout.token_count()
        rollout.assistant("One file.")
        rollout.close("resp_2", usage_block(1100, 10))
        rollout.complete()
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        first, second = agent_steps(doc)
        assert (first["metrics"]["response_id"], first["metrics"]["input_tokens"]) == (
            "resp_1",
            1000,
        )
        assert [part["type"] for part in second["content"]] == ["reasoning", "text"]
        assert (second["metrics"]["response_id"], second["metrics"]["input_tokens"]) == (
            "resp_2",
            1100,
        )
        totals = doc.root["final_metrics"]
        assert (totals["total_input_tokens"], totals["total_output_tokens"]) == (2100, 60)
        assert totals["total_llm_calls"] == 2
        assert conversion.findings == ()

    def test_a_token_count_that_arrives_after_the_next_responses_record_is_its_own_calls(
        self, tmp_path: Path
    ) -> None:
        """Two responses end before either event is written: each event is its own record's."""
        first, second = usage_block(1000, 50), usage_block(1100, 10)
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("List the files.")
        rollout.call("exec_command", {"cmd": "ls"}, "call_list")
        rollout.respond("resp_1", first)
        rollout.output("call_list", "Process exited with code 0\nOutput:\na\n")
        rollout.assistant("One file.")
        rollout.respond("resp_2", second)
        rollout.event(
            "token_count", info={"total_token_usage": dict(first), "last_token_usage": dict(first)}
        )
        rollout.token_count()
        rollout.complete()
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        assert [
            (step["metrics"]["response_id"], step["metrics"]["input_tokens"])
            for step in agent_steps(doc)
        ] == [("resp_1", 1000), ("resp_2", 1100)]
        totals = doc.root["final_metrics"]
        assert (totals["total_input_tokens"], totals["total_output_tokens"]) == (2100, 60)
        assert totals["total_llm_calls"] == 2
        assert conversion.findings == ()

    def test_token_counts_that_trail_two_records_with_other_counts_are_each_their_own_calls(
        self, tmp_path: Path
    ) -> None:
        """Both events state reasoning tokens their records leave out: the first is the first record's."""
        first, second = usage_block(1000, 50), usage_block(1100, 10)
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("List the files.")
        rollout.call("exec_command", {"cmd": "ls"}, "call_list")
        rollout.respond("resp_1", first)
        rollout.output("call_list", "Process exited with code 0\nOutput:\na\n")
        rollout.assistant("One file.")
        rollout.respond("resp_2", second)
        first_event = {**first, "reasoning_output_tokens": 7}
        second_event = {**second, "reasoning_output_tokens": 3}
        running = {name: count + second_event[name] for name, count in first_event.items()}
        rollout.event(
            "token_count",
            info={"total_token_usage": dict(first_event), "last_token_usage": first_event},
        )
        rollout.event(
            "token_count", info={"total_token_usage": running, "last_token_usage": second_event}
        )
        rollout.complete()
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        assert [
            (
                step["metrics"]["response_id"],
                step["metrics"]["input_tokens"],
                step["metrics"]["output_tokens"],
                step["metrics"]["reasoning_tokens"],
            )
            for step in agent_steps(doc)
        ] == [("resp_1", 1000, 50, 7), ("resp_2", 1100, 10, 3)]
        totals = doc.root["final_metrics"]
        assert (totals["total_input_tokens"], totals["total_output_tokens"]) == (2100, 60)
        assert totals["total_reasoning_tokens"] == 10
        assert totals["total_llm_calls"] == 2
        assert conversion.findings == ()

    @pytest.mark.parametrize("left_out", ["cache_write_input_tokens", "total_tokens"])
    def test_a_late_token_count_that_spells_out_a_member_its_record_leaves_out_ends_nothing(
        self, tmp_path: Path, left_out: str
    ) -> None:
        """The event states the counts of its record, so it is that record's however each is spelled."""
        first, second = usage_block(1000, 50), usage_block(1100, 10)
        rollout = Rollout(usage_records=False)
        rollout.start_turn()
        rollout.user("List the files.")
        rollout.call("exec_command", {"cmd": "ls"}, "call_list")
        rollout.respond("unused", first)
        rollout.add(
            "token_usage_record",
            {
                "response_id": "resp_1",
                "usage": {name: count for name, count in first.items() if name != left_out},
            },
        )
        rollout.output("call_list", "Process exited with code 0\nOutput:\na\n")
        rollout.reasoning(summary="One file.")
        rollout.token_count()
        rollout.assistant("One file.")
        rollout.respond("unused", second)
        rollout.add("token_usage_record", {"response_id": "resp_2", "usage": dict(second)})
        rollout.token_count()
        rollout.complete()
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        assert [
            (step["metrics"]["response_id"], step["metrics"]["input_tokens"])
            for step in agent_steps(doc)
        ] == [("resp_1", 1000), ("resp_2", 1100)]
        totals = doc.root["final_metrics"]
        assert (totals["total_input_tokens"], totals["total_output_tokens"]) == (2100, 60)
        assert totals["total_llm_calls"] == 2
        assert conversion.findings == ()

    def test_a_token_count_ends_a_response_that_no_usage_record_ends(self, tmp_path: Path) -> None:
        rollout = Rollout(usage_records=False)
        rollout.start_turn()
        rollout.user("Count to two.")
        rollout.assistant("One.")
        first = usage_block(100, 5)
        rollout.respond("unused", first)
        rollout.add("token_usage_record", {"response_id": "resp_1", "usage": dict(first)})
        rollout.token_count()
        rollout.assistant("Two.")
        rollout.close("unused", usage_block(120, 7))
        rollout.complete()
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        one, two = agent_steps(doc)
        assert (step_text(one), one["metrics"]["response_id"]) == ("One.", "resp_1")
        assert (step_text(two), two["metrics"]["input_tokens"]) == ("Two.", 120)
        assert "response_id" not in two["metrics"]
        assert doc.root["final_metrics"]["total_input_tokens"] == 220
        assert conversion.findings == ()

    def test_a_token_count_with_other_counts_is_the_calls_usage_in_place_of_the_records(
        self, tmp_path: Path
    ) -> None:
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("Hello.")
        rollout.assistant("Hi.")
        rollout.respond("resp_1", usage_block(1000, 50, cached=900, cache_write=None))
        stated = {"input_tokens": 500, "output_tokens": 5, "total_tokens": 505}
        rollout.event("token_count", info={"total_token_usage": stated, "last_token_usage": stated})
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        (step,) = agent_steps(doc)
        assert step["metrics"]["response_id"] == "resp_1"
        assert step["metrics"]["input_tokens"] == 500
        assert step["metrics"]["output_tokens"] == 5
        assert "cache_read_tokens" not in step["metrics"]
        assert ours(step["metrics"]) == {"total_tokens": 505}
        assert doc.root["final_metrics"]["total_input_tokens"] == 500
        assert conversion.findings == ()

    def test_a_token_count_of_zeros_after_a_usage_record_changes_nothing(
        self, tmp_path: Path
    ) -> None:
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("Hello.")
        rollout.assistant("Hi.")
        rollout.respond("resp_1", usage_block(100, 5))
        rollout.event(
            "token_count",
            info={
                "total_token_usage": {**usage_block(0, 0), "total_tokens": 258_400},
                "last_token_usage": {**usage_block(0, 0), "total_tokens": 258_295},
            },
        )
        doc = Document(convert(tmp_path, rollout.records)[0].trajectories_document)
        (step,) = agent_steps(doc)
        assert (step["metrics"]["input_tokens"], step["metrics"]["output_tokens"]) == (100, 5)

    def test_a_cost_member_in_a_token_count_is_not_read(self, tmp_path: Path) -> None:
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("Name the function.")
        rollout.assistant("Call it parse.")
        rollout.close("resp_1", usage_block(300, 5, cached=60))
        rollout.complete()
        rollout.start_turn("turn-2")
        rollout.user("Now delete it.")
        rollout.assistant("Deleted.")
        rollout.close("resp_2", usage_block(320, 4))
        rollout.complete("turn-2")
        rollout.event("thread_rolled_back", num_turns=1)
        rollout.start_turn("turn-3")
        rollout.user("Now rename it.")
        rollout.assistant("Renamed.")
        rollout.respond("resp_3", usage_block(330, 6))
        rollout.token_count(total_cost=1.25, cost_usd=1.25)
        rollout.complete("turn-3")
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        assert_totals_are_the_documents(doc)
        assert doc.root["final_metrics"]["total_input_tokens"] == 630
        assert doc.session["final_metrics"]["total_input_tokens"] == 950
        assert b"1.25" not in conversion.trajectories_document
        assert conversion.findings == ()

    def test_a_model_the_table_does_not_price_has_no_cost(self, tmp_path: Path) -> None:
        rollout = Rollout()
        rollout.start_turn(model="made-up-model-9")
        rollout.user("Hello.")
        rollout.assistant("Hi.")
        rollout.close("resp_1", usage_block(100, 5))
        metrics = Document(convert(tmp_path, rollout.records)[0].trajectories_document).root_steps[
            1
        ]["metrics"]
        assert "cost_usd" not in metrics
        assert "cost_source" not in metrics


#: What Python's JSON parser reads and RFC 8259 has no place for.
NOT_FINITE = ["NaN", "Infinity", "-Infinity", "1e999"]


@pytest.mark.parametrize("literal", NOT_FINITE)
class TestNumbersJsonCannotHold:
    """Text a model or a tool wrote that holds a number ATIF refuses: it is kept as text."""

    def test_a_function_calls_arguments(self, tmp_path: Path, literal: str) -> None:
        arguments = f'{{"timeout": {literal}}}'
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("Wait for it.")
        rollout.item(
            "function_call",
            id="fc_0001",
            name="exec_command",
            arguments=arguments,
            call_id="call_wait",
            status="completed",
        )
        rollout.close("resp_1", usage_block(100, 5))
        conversion, _report = convert(tmp_path, rollout.records)
        action = Document(conversion.trajectories_document).action("call_wait")
        assert action["arguments"] == {"input": arguments}
        assert conversion.findings == ()

    def test_a_custom_tool_calls_input(self, tmp_path: Path, literal: str) -> None:
        source = f'{{"retries": {literal}}}'
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("Configure it.")
        rollout.item(
            "custom_tool_call",
            id="ctc_0001",
            name="configure",
            input=source,
            call_id="call_configure",
            status="completed",
        )
        rollout.close("resp_1", usage_block(100, 5))
        conversion, _report = convert(tmp_path, rollout.records)
        action = Document(conversion.trajectories_document).action("call_configure")
        assert action["arguments"] == {"input": source}
        assert conversion.findings == ()

    def test_a_legacy_outputs_metadata(self, tmp_path: Path, literal: str) -> None:
        output = (
            f'{{"output": "ok", "metadata": {{"exit_code": 0, "duration_seconds": {literal}}}}}'
        )
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("List the files.")
        rollout.call("shell", {"command": ["ls"]}, "call_list")
        rollout.respond("resp_1", usage_block(100, 5))
        rollout.output("call_list", output)
        rollout.token_count()
        conversion, _report = convert(tmp_path, rollout.records)
        action = Document(conversion.trajectories_document).action("call_list")
        assert action["output"][0]["text"] == output
        assert ours(action) == {"item_type": "function_call", "status": "completed", "exit_code": 0}
        assert action["errored"] is False
        assert conversion.findings == ()

    def test_a_nested_calls_arguments(self, tmp_path: Path, literal: str) -> None:
        arguments = f'{{"limit": {literal}}}'
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("Search the docs.")
        rollout.script("await tools.mcp__docs__search({limit: 1 / 0})", "call_script")
        rollout.respond("resp_1", usage_block(100, 5))
        rollout.event(
            "item_completed",
            turn_id="turn-1",
            item={
                "type": "McpToolCall",
                "id": "exec-0001",
                "server": "docs",
                "tool": "search",
                "status": "completed",
                "arguments": arguments,
                "result": {"content": [{"type": "text", "text": "found"}]},
            },
        )
        rollout.output("call_script", "Script completed\nfound\n", custom=True)
        rollout.token_count()
        conversion, _report = convert(tmp_path, rollout.records)
        action = Document(conversion.trajectories_document).action("exec-0001")
        assert action["arguments"] == {"input": arguments}
        assert conversion.findings == ()


class TestCompressedRollout:
    @pytest.mark.parametrize("name", sorted(ROLLOUTS))
    def test_it_converts_to_the_same_bytes_as_the_plain_rollout(
        self, tmp_path: Path, name: str
    ) -> None:
        plain, plain_report = convert(tmp_path / "plain", ROLLOUTS[name]())
        packed, packed_report = convert(tmp_path / "zst", ROLLOUTS[name](), compressed=True)
        assert packed.events_document == plain.events_document
        assert packed.trajectories_document == plain.trajectories_document
        assert packed.edges_lines == plain.edges_lines
        assert packed.events_lines == plain.events_lines
        assert packed_report == plain_report


class TestSidecars:
    def test_images_go_to_the_blob_store(self, tmp_path: Path) -> None:
        rollout = Rollout()
        rollout.start_turn()
        rollout.item(
            "message",
            id="msg_image",
            role="user",
            content=[
                {"type": "input_text", "text": "What is this?"},
                {"type": "input_image", "image_url": f"data:image/png;base64,{PNG}"},
            ],
        )
        rollout.call("view_image", {"path": "shot.png"}, "call_view")
        rollout.output(
            "call_view", [{"type": "input_image", "image_url": f"data:image/png;base64,{PNG}"}]
        )
        rollout.close("resp_1", usage_block(100, 5))
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        assert len(conversion.blobs) == 1
        blob = conversion.blobs[0].ref
        entry = {"media_type": "image/png", "sha256": blob.sha256, "bytes": blob.byte_count}
        assert ours(doc.root_steps[0])["images"] == [entry | {"width": 1, "height": 1}]
        assert ours(doc.action("call_view"))["images"] == [entry | {"width": 1, "height": 1}]
        assert PNG.encode() not in conversion.events_document
        assert blob.sha256 in step_text(doc.root_steps[0])
        assert conversion.findings == ()

    def test_session_events_and_edges_are_the_ones_the_v1_use_case_writes(
        self, tmp_path: Path
    ) -> None:
        from atif_converter.application.convert_codex import convert_codex_and_audit

        path = write_rollout(tmp_path, ROLLOUTS["compaction"]())
        v1, _ = convert_codex_and_audit(path)
        v2, _ = emit_codex_v2(path)
        assert v2.edges_lines == v1.edges_lines
        assert v2.events_lines == v1.events_lines
        assert len(v2.events_lines) == 2


def numbers(steps: list[dict[str, Any]]) -> list[int | None]:
    """The session number each step states, ``None`` for a step that states none."""
    return [ours(step).get("session_step_id") for step in steps]


class TestAStepKeepsTheNumberItsRecordsHave:
    """The consolidator places each event; a step it makes states the number of the records in it.

    The step-level relations read the steps that state a number, so each of
    these shapes, where an event lands on a step the emitter did not open
    for it, would cost a step its rows.
    """

    def test_an_output_with_no_call_opens_a_numbered_step(self, tmp_path: Path) -> None:
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("Go.")
        rollout.output("call_lost", "Process exited with code 3\nOutput:\nboom\n")
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        (opened,) = agent_steps(doc)
        assert [action["action_id"] for action in opened["actions"]] == ["call_lost"]
        assert numbers(doc.root_steps) == [1, 2]
        assert "primary_uuid" not in ours(opened)
        assert conversion.findings == ()

    def test_usage_with_no_items_after_an_output_with_no_call_leaves_its_step_numbered(
        self, tmp_path: Path
    ) -> None:
        rollout = Rollout(usage_records=False)
        rollout.start_turn()
        rollout.user("Go.")
        rollout.output("call_lost", "Process exited with code 0\nOutput:\nok\n")
        rollout.close("unused", usage_block(600, 5))
        rollout.assistant("Done.")
        rollout.close("unused", usage_block(700, 8))
        rollout.complete()
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        holder = next(step for step in agent_steps(doc) if step.get("actions"))
        assert [action["action_id"] for action in holder["actions"]] == ["call_lost"]
        assert ours(holder)["session_step_id"] == 2
        assert doc.root["final_metrics"]["total_input_tokens"] == 1300
        assert conversion.findings == ()

    def test_usage_with_no_items_after_a_turn_that_never_ended_leaves_the_open_step_numbered(
        self, tmp_path: Path
    ) -> None:
        rollout = Rollout(usage_records=False)
        rollout.start_turn()
        rollout.user("Start.")
        rollout.assistant("Working on it.", phase=None)
        rollout.start_turn("turn-2")
        rollout.close("unused", usage_block(600, 5))
        rollout.complete("turn-2")
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        (answer,) = [step for step in agent_steps(doc) if step_text(step)]
        assert (step_text(answer), ours(answer)["session_step_id"]) == ("Working on it.", 2)
        assert doc.root["final_metrics"]["total_input_tokens"] == 600
        assert conversion.findings == ()

    def test_a_record_with_no_number_after_a_turn_that_never_ended_leaves_the_open_step_numbered(
        self, tmp_path: Path
    ) -> None:
        rollout = Rollout(usage_records=False)
        rollout.start_turn()
        rollout.user("Start.")
        rollout.assistant("Working on it.", phase=None)
        rollout.start_turn("turn-2")
        rollout.reasoning(summary="Thinking it over.")
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        (answer,) = [step for step in agent_steps(doc) if step_text(step)]
        assert (step_text(answer), ours(answer)["session_step_id"]) == ("Working on it.", 2)
        assert conversion.findings == ()

    def test_a_call_whose_id_is_used_again_before_its_output_is_in_that_outputs_step(
        self, tmp_path: Path
    ) -> None:
        """The numbered list places the output with the newer call; the output answers the older."""
        rollout = Rollout(usage_records=False)
        rollout.start_turn()
        rollout.user("List twice.")
        rollout.call("exec_command", {"cmd": "ls"}, "call_a")
        rollout.close("unused", usage_block(300, 5))
        rollout.call("exec_command", {"cmd": "ls -a"}, "call_a")
        rollout.output("call_a", "Process exited with code 0\nOutput:\na\n")
        rollout.close("unused", usage_block(301, 5))
        rollout.assistant("Done.")
        rollout.close("unused", usage_block(310, 4))
        rollout.complete()
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        older, newer, answer = agent_steps(doc)
        assert [action["action_id"] for action in older["actions"]] == ["call_a"]
        assert "output" in older["actions"][0]
        assert [action["action_id"] for action in newer["actions"]] == ["call_a#2"]
        assert numbers([older, newer, answer]) == [2, 2, 3]
        assert conversion.findings == ()

    def test_a_scripts_call_written_after_a_system_message_is_of_the_scripts_step(
        self, tmp_path: Path
    ) -> None:
        rollout = Rollout(usage_records=False)
        rollout.start_turn()
        rollout.user("Check the build.")
        rollout.script(SCRIPT, "call_script")
        rollout.message("developer", "<permissions>sandboxed</permissions>")
        rollout.command_item("exec-0001", "make test", 0, "ok\n")
        rollout.output("call_script", "Script completed\nOutput:\nok\n", custom=True)
        rollout.close("unused", usage_block(900, 30))
        rollout.assistant("It builds.")
        rollout.close("unused", usage_block(1100, 9))
        rollout.complete()
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        script = next(step for step in agent_steps(doc) if step.get("actions"))
        nested = doc.action("exec-0001")
        assert nested["parent_action_id"] == "call_script"
        holders = [
            step
            for step in agent_steps(doc)
            if any(action["action_id"] == "exec-0001" for action in step.get("actions", []))
        ]
        assert numbers(holders) == [ours(script)["session_step_id"]]
        assert conversion.findings == ()

    def test_a_scripts_call_is_of_the_scripts_step_when_the_scripts_output_numbers_it(
        self, tmp_path: Path
    ) -> None:
        """The script's ``call_id`` is used again before its output, so the output numbers the script."""
        rollout = Rollout(usage_records=False)
        rollout.start_turn()
        rollout.user("Check the build.")
        rollout.script(SCRIPT, "call_script")
        rollout.message("developer", "<permissions>sandboxed</permissions>")
        rollout.call("exec_command", {"cmd": "make"}, "call_script")
        rollout.message("developer", "<permissions>sandboxed</permissions>")
        rollout.command_item("exec-0001", "make test", 0, "ok\n")
        rollout.output("call_script", "Script completed\nOutput:\nok\n", custom=True)
        rollout.close("unused", usage_block(900, 30))
        rollout.assistant("It builds.")
        rollout.close("unused", usage_block(1100, 9))
        rollout.complete()
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        assert doc.action("exec-0001")["parent_action_id"] == "call_script"

        def holder(action_id: str) -> dict[str, Any]:
            return next(
                step
                for step in agent_steps(doc)
                if any(action["action_id"] == action_id for action in step.get("actions", []))
            )

        assert "output" in doc.action("call_script")
        number = ours(holder("call_script"))["session_step_id"]
        assert number is not None
        assert ours(holder("exec-0001"))["session_step_id"] == number
        assert conversion.findings == ()

    def test_a_response_of_calls_no_output_answers_states_no_number(self, tmp_path: Path) -> None:
        """The numbered list has no step for it, so it is a step of the document alone."""
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("Deploy it.")
        rollout.reasoning()
        rollout.call("exec_command", {"cmd": "make deploy"}, "call_deploy")
        rollout.close("resp_1", usage_block(600, 5))
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        (unanswered,) = agent_steps(doc)
        assert [action["action_id"] for action in unanswered["actions"]] == ["call_deploy"]
        assert "output" not in unanswered["actions"][0]
        assert numbers(doc.root_steps) == [1, None]
        assert conversion.findings == ()

    @pytest.mark.parametrize(
        "meta",
        [
            {"forked_from_id": SESSION_ID},
            {"source": {"subagent": {"thread_spawn": {"parent_thread_id": SESSION_ID}}}},
        ],
        ids=["forked-from-itself", "spawned-by-itself"],
    )
    def test_a_rollout_that_names_itself_as_its_parent_has_no_parent(
        self, tmp_path: Path, meta: dict[str, Any]
    ) -> None:
        rollout = Rollout(SESSION_ID, usage_records=True, ordinals=True, **meta)
        rollout.start_turn()
        rollout.user("Hello.")
        rollout.assistant("Hi.")
        rollout.close("resp_1", usage_block(100, 5))
        rollout.complete()
        conversion, _report = convert(tmp_path, rollout.records)
        doc = Document(conversion.trajectories_document)
        assert "parent_trajectory_id" not in doc.root
        assert conversion.findings == ()
        assert conversion.errors == ()


class TestRefusals:
    def test_a_rollout_with_no_step_is_empty(self, tmp_path: Path) -> None:
        with pytest.raises(EmptySessionError):
            convert(tmp_path, Rollout().records)

    def test_an_output_with_no_call_declares_its_action(self, tmp_path: Path) -> None:
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("Go.")
        rollout.output("call_lost", "Process exited with code 3\nOutput:\nboom\n")
        conversion, _report = convert(tmp_path, rollout.records)
        action = Document(conversion.trajectories_document).action("call_lost")
        assert action["name"] == "unknown"
        assert action["errored"] is True
        assert ours(action) == {"item_type": "function_call_output", "exit_code": 3}
        assert conversion.findings == ()

    def test_a_second_output_for_one_call_can_fail_it(self, tmp_path: Path) -> None:
        rollout = Rollout()
        rollout.start_turn()
        rollout.user("Run it.")
        rollout.call("exec_command", {"cmd": "make"}, "call_make")
        rollout.respond("resp_1", usage_block(100, 5))
        rollout.output("call_make", "Process exited with code 0\nOutput:\nfirst\n")
        rollout.output("call_make", "Process exited with code 7\nOutput:\nsecond\n")
        rollout.token_count()
        conversion, _report = convert(tmp_path, rollout.records)
        action = Document(conversion.trajectories_document).action("call_make")
        text = "".join(part["text"] for part in action["output"])
        assert "first" in text
        assert "second" in text
        assert action["errored"] is True
        assert ours(action)["exit_code"] == 7
        assert action["canonical"]["shell_command"]["exit_code"] == 7
        assert conversion.findings == ()


class TestSdkAdapter:
    def test_the_registered_adapter_writes_the_stored_document(self, tmp_path: Path) -> None:
        path = write_rollout(tmp_path, ROLLOUTS["code_mode"]())
        destination = tmp_path / "out.atif.jsonl"
        adapter: Any = adapters.get_adapter(ADAPTER_CODEX)
        adapter.import_path(path, destination)
        conversion, _report = emit_codex_v2(path)
        assert destination.read_bytes() == conversion.trajectories_document

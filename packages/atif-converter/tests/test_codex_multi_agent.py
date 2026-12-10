# SPDX-License-Identifier: Apache-2.0

"""What a multi-agent Codex rollout keeps: namespaces, parentage, named gaps and events.

The rollout below is synthetic, in the record shapes of ``openai/codex`` at
``rust-v0.175.0`` (``codex-rs/protocol/src/models.rs`` for the response items,
``protocol.rs`` for ``SessionMeta`` and the events, ``items.rs`` for the
completed items). It is a sub-agent's own rollout: Codex writes one file per
agent thread, so the child is a session of its own and its ``session_meta``
is the only place that names the thread that spawned it.

The harbor port (``convert_codex_session``) is not exercised here and is not
changed: everything these tests pin is written by the passes that run after
it, so parity with the harbor oracle holds.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from atif_converter.application.convert_codex import convert_codex_and_audit
from atif_converter.domain.codex_enrichment import enrich_codex_trajectory
from atif_converter.domain.codex_fidelity import CodexFidelityGap, CodexRecordType
from atif_converter.domain.fidelity import LossReport
from atif_converter.domain.session_events import codex_session_events
from atif_converter.infrastructure.codex_adapter import convert_codex_session
from atif_converter.infrastructure.harbor_adapter import ConversionResult

Converted = tuple[ConversionResult, LossReport]

PARENT_THREAD_ID = "01a2b3c4-0000-7000-8000-00000000000a"
CHILD_THREAD_ID = "01a2b3c4-0000-7000-8000-00000000000b"
OTHER_THREAD_ID = "00000000-0000-7000-8000-00000000000c"
AGENT_PATH = "/root/reviewer"
AGENT_NICKNAME = "Juniper"
MODEL = "openai/gpt-5.1-codex"

_ROLLOUT_NAME = f"rollout-2026-12-09T10-00-00-{CHILD_THREAD_ID}.jsonl"


def _item(payload: dict[str, Any], second: int) -> dict[str, Any]:
    return {
        "timestamp": f"2026-12-09T10:00:{second:02d}.000Z",
        "type": "response_item",
        "payload": payload,
    }


def _event(payload: dict[str, Any], second: int) -> dict[str, Any]:
    return {
        "timestamp": f"2026-12-09T10:00:{second:02d}.000Z",
        "type": "event_msg",
        "payload": payload,
    }


def _token_count() -> dict[str, Any]:
    usage = {
        "input_tokens": 100,
        "cached_input_tokens": 0,
        "output_tokens": 10,
        "reasoning_output_tokens": 0,
        "total_tokens": 110,
    }
    return {
        "type": "token_count",
        "info": {"total_token_usage": dict(usage), "last_token_usage": dict(usage)},
    }


def _session_meta() -> dict[str, Any]:
    """A spawned sub-agent's ``session_meta``: the lineage sits under ``source`` and at the top."""
    return {
        "timestamp": "2026-12-09T10:00:00.000Z",
        "type": "session_meta",
        "payload": {
            "id": CHILD_THREAD_ID,
            "session_id": PARENT_THREAD_ID,
            "timestamp": "2026-12-09T10:00:00.000Z",
            "cwd": "/home/alice/proj",
            "originator": "codex_exec",
            "cli_version": "0.175.0",
            "source": {
                "subagent": {
                    "thread_spawn": {
                        "parent_thread_id": PARENT_THREAD_ID,
                        "depth": 1,
                        "agent_path": AGENT_PATH,
                        "agent_nickname": AGENT_NICKNAME,
                    }
                }
            },
            "thread_source": "subagent",
            "parent_thread_id": PARENT_THREAD_ID,
            "agent_nickname": AGENT_NICKNAME,
            "agent_path": AGENT_PATH,
            "multi_agent_version": "v2",
        },
    }


def multi_agent_records() -> list[dict[str, Any]]:
    """The sub-agent rollout's records, in file order."""
    return [
        _session_meta(),
        _event({"type": "task_started", "turn_id": "turn-1"}, 1),
        {
            "timestamp": "2026-12-09T10:00:01.000Z",
            "type": "turn_context",
            "payload": {"turn_id": "turn-1", "model": MODEL, "multi_agent_version": "v2"},
        },
        _event(
            {
                "type": "thread_settings_applied",
                "thread_id": CHILD_THREAD_ID,
                "thread_settings": {
                    "model": MODEL,
                    "approval_policy": "never",
                    "reasoning_effort": "low",
                    "cwd": "/home/alice/proj",
                },
            },
            2,
        ),
        _item(
            {
                "type": "additional_tools",
                "id": "at_1",
                "role": "developer",
                "tools": [
                    {
                        "type": "namespace",
                        "name": "functions",
                        "description": "",
                        "tools": [{"type": "custom", "name": "exec", "description": "Run code"}],
                    }
                ],
            },
            3,
        ),
        _item(
            {
                "type": "message",
                "id": "msg_user_1",
                "role": "user",
                "content": [{"type": "input_text", "text": "review the patch"}],
            },
            4,
        ),
        _item(
            {
                "type": "custom_tool_call",
                "id": "ctc_1",
                "status": "completed",
                "call_id": "call_exec",
                "name": "exec",
                "namespace": "functions",
                "input": "text('ok')",
            },
            5,
        ),
        _item(
            {
                "type": "custom_tool_call_output",
                "id": "ctco_1",
                "call_id": "call_exec",
                "output": "Script completed\nok",
            },
            6,
        ),
        _item(
            {
                "type": "function_call",
                "id": "fc_1",
                "status": "completed",
                "call_id": "call_send",
                "name": "send_message",
                "namespace": "collaboration",
                "arguments": '{"recipient":"/root","message":"done"}',
            },
            7,
        ),
        _item({"type": "function_call_output", "call_id": "call_send", "output": "sent"}, 8),
        _item(
            {
                "type": "function_call",
                "id": "fc_2",
                "status": "completed",
                "call_id": "call_plain",
                "name": "exec_command",
                "arguments": '{"cmd":"true"}',
            },
            9,
        ),
        _item({"type": "function_call_output", "call_id": "call_plain", "output": "ok"}, 10),
        _event(
            {
                "type": "item_completed",
                "thread_id": CHILD_THREAD_ID,
                "turn_id": "turn-1",
                "item": {
                    "type": "SubAgentActivity",
                    "id": "call_spawn",
                    "kind": "started",
                    "agent_thread_id": "01a2b3c4-0000-7000-8000-00000000000c",
                    "agent_path": "/root/reviewer/helper",
                },
                "started_at_ms": 1_796_810_411_000,
                "completed_at_ms": 1_796_810_411_001,
            },
            11,
        ),
        {
            "timestamp": "2026-12-09T10:00:12.000Z",
            "type": "inter_agent_communication_metadata",
            "payload": {"trigger_turn": False},
        },
        _item(
            {
                "type": "agent_message",
                "id": "amsg_1",
                "author": "/root/reviewer/helper",
                "recipient": AGENT_PATH,
                "content": [
                    {"type": "input_text", "text": "Message Type: MESSAGE\nPayload:\n"},
                    {"type": "encrypted_content", "encrypted_content": "opaque"},
                ],
            },
            12,
        ),
        _event(
            {
                "type": "item_completed",
                "thread_id": CHILD_THREAD_ID,
                "turn_id": "turn-1",
                "item": {"type": "ContextCompaction", "id": "cmp_1"},
                "started_at_ms": 1_796_810_413_000,
                "completed_at_ms": 1_796_810_414_000,
            },
            14,
        ),
        _event(
            {
                "type": "item_completed",
                "thread_id": CHILD_THREAD_ID,
                "turn_id": "turn-1",
                "item": {"type": "AgentMessage", "id": "item_msg_1", "content": []},
            },
            15,
        ),
        _event(_token_count(), 16),
        _item(
            {
                "type": "message",
                "id": "msg_agent_1",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "looks fine"}],
            },
            17,
        ),
        _event(_token_count(), 18),
        _event({"type": "task_complete", "turn_id": "turn-1"}, 19),
    ]


def _write(tmp_path: Path, records: list[dict[str, Any]]) -> Path:
    day_dir = tmp_path / "sessions" / "2026" / "12" / "09"
    day_dir.mkdir(parents=True)
    rollout = day_dir / _ROLLOUT_NAME
    rollout.write_text("".join(json.dumps(record) + "\n" for record in records))
    return rollout


@pytest.fixture
def rollout(tmp_path: Path) -> Path:
    return _write(tmp_path, multi_agent_records())


@pytest.fixture
def converted(rollout: Path) -> Converted:
    return convert_codex_and_audit(rollout)


def _tool_calls(result: ConversionResult) -> dict[str, dict[str, Any]]:
    return {
        call["tool_call_id"]: call
        for step in result.trajectory["steps"]
        for call in (step.get("tool_calls") or [])
    }


def _pairs(records: list[dict[str, Any]]) -> list[tuple[dict[str, Any], str]]:
    return [(record, _ROLLOUT_NAME) for record in records]


class TestToolNamespace:
    def test_the_namespace_rides_on_the_tool_call(self, converted: Converted) -> None:
        result, _ = converted
        calls = _tool_calls(result)
        assert calls["call_exec"]["extra"]["namespace"] == "functions"
        assert calls["call_send"]["extra"]["namespace"] == "collaboration"

    def test_the_tool_name_is_unchanged(self, converted: Converted) -> None:
        """Queries key on ``function_name``, so it stays the bare name Codex wrote."""
        result, _ = converted
        calls = _tool_calls(result)
        assert calls["call_exec"]["function_name"] == "exec"
        assert calls["call_send"]["function_name"] == "send_message"

    def test_a_call_with_no_namespace_gains_no_key(self, converted: Converted) -> None:
        result, _ = converted
        assert "namespace" not in (_tool_calls(result)["call_plain"].get("extra") or {})

    def test_one_tool_name_in_two_namespaces_stays_two_tools(self, tmp_path: Path) -> None:
        records = [
            _session_meta(),
            _item(
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "search both"}],
                },
                1,
            ),
        ]
        for second, (call_id, namespace) in enumerate(
            (("call_a", "mcp__alpha"), ("call_b", "mcp__beta")), start=2
        ):
            records.append(
                _item(
                    {
                        "type": "function_call",
                        "call_id": call_id,
                        "name": "search",
                        "namespace": namespace,
                        "arguments": "{}",
                    },
                    second * 2,
                )
            )
            records.append(
                _item(
                    {"type": "function_call_output", "call_id": call_id, "output": "[]"},
                    second * 2 + 1,
                )
            )
        result, _ = convert_codex_and_audit(_write(tmp_path, records))
        calls = _tool_calls(result)
        assert {call["function_name"] for call in calls.values()} == {"search"}
        assert calls["call_a"]["extra"]["namespace"] == "mcp__alpha"
        assert calls["call_b"]["extra"]["namespace"] == "mcp__beta"

    def test_a_namespace_that_is_not_text_is_ignored(self) -> None:
        trajectory: dict[str, Any] = {
            "steps": [
                {
                    "step_id": 1,
                    "source": "agent",
                    "tool_calls": [
                        {"tool_call_id": "c1", "function_name": "search", "arguments": {}}
                    ],
                }
            ]
        }
        records = _pairs(
            [
                {
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "call_id": "c1",
                        "name": "search",
                        "namespace": {"not": "text"},
                    },
                }
            ]
        )
        enriched = enrich_codex_trajectory(trajectory, records)
        assert "extra" not in enriched["steps"][0]["tool_calls"][0]

    def test_the_harbor_port_writes_no_namespace(self, rollout: Path) -> None:
        """The port stays harbor's: the namespace is the enrichment pass's addition."""
        bare = convert_codex_session(rollout)
        assert all(
            "namespace" not in (call.get("extra") or {}) for call in _tool_calls(bare).values()
        )


class TestParentage:
    def test_a_sub_agent_names_its_parent_and_itself(self, converted: Converted) -> None:
        result, _ = converted
        extra = result.trajectory["agent"]["extra"]
        assert extra["parent_thread_id"] == PARENT_THREAD_ID
        assert extra["agent_nickname"] == AGENT_NICKNAME
        assert extra["agent_path"] == AGENT_PATH
        assert extra["multi_agent_version"] == "v2"
        assert extra["spawn_depth"] == 1

    def test_the_ports_own_keys_are_kept(self, converted: Converted) -> None:
        result, _ = converted
        extra = result.trajectory["agent"]["extra"]
        assert extra["originator"] == "codex_exec"
        assert extra["cwd"] == "/home/alice/proj"

    def test_the_session_is_still_the_sub_agents_own(self, converted: Converted) -> None:
        """One rollout is one session; the parent is a link, not the session id."""
        result, _ = converted
        assert result.trajectory["session_id"] == CHILD_THREAD_ID
        assert result.is_valid, result.validation_errors

    def test_lineage_under_source_alone_is_read(self) -> None:
        """harbor reads ``source.subagent.thread_spawn``; a rollout with only that still links."""
        meta = _session_meta()
        for key in ("parent_thread_id", "agent_nickname", "agent_path"):
            del meta["payload"][key]
        trajectory: dict[str, Any] = {"agent": {"name": "codex", "version": "0.175.0"}, "steps": []}
        enriched = enrich_codex_trajectory(trajectory, _pairs([meta]))
        assert enriched["agent"]["extra"] == {
            "parent_thread_id": PARENT_THREAD_ID,
            "agent_nickname": AGENT_NICKNAME,
            "agent_path": AGENT_PATH,
            "multi_agent_version": "v2",
            "spawn_depth": 1,
        }

    def test_top_level_lineage_alone_is_read(self) -> None:
        meta = _session_meta()
        meta["payload"]["source"] = "exec"
        trajectory: dict[str, Any] = {"agent": {"name": "codex", "version": "0.175.0"}, "steps": []}
        enriched = enrich_codex_trajectory(trajectory, _pairs([meta]))
        assert enriched["agent"]["extra"]["parent_thread_id"] == PARENT_THREAD_ID
        assert enriched["agent"]["extra"]["agent_path"] == AGENT_PATH
        # The depth is stated under ``thread_spawn`` alone, so this rollout names none.
        assert "spawn_depth" not in enriched["agent"]["extra"]

    def test_thread_spawn_wins_where_the_two_places_disagree(self) -> None:
        """``thread_spawn`` is read first, key by key; the top level only fills what it lacks."""
        meta = _session_meta()
        spawn = meta["payload"]["source"]["subagent"]["thread_spawn"]
        spawn["agent_path"] = "/root/from_thread_spawn"
        spawn["parent_thread_id"] = OTHER_THREAD_ID
        del spawn["agent_nickname"]
        trajectory: dict[str, Any] = {"agent": {"name": "codex", "version": "0.175.0"}, "steps": []}
        extra = enrich_codex_trajectory(trajectory, _pairs([meta]))["agent"]["extra"]
        assert extra["agent_path"] == "/root/from_thread_spawn"
        assert extra["parent_thread_id"] == OTHER_THREAD_ID
        assert extra["agent_nickname"] == AGENT_NICKNAME

    @pytest.mark.parametrize("depth", [2, 0])
    def test_the_depth_is_the_one_the_rollout_states(self, depth: int) -> None:
        meta = _session_meta()
        meta["payload"]["source"]["subagent"]["thread_spawn"]["depth"] = depth
        trajectory: dict[str, Any] = {"agent": {"name": "codex", "version": "0.175.0"}, "steps": []}
        extra = enrich_codex_trajectory(trajectory, _pairs([meta]))["agent"]["extra"]
        assert extra["spawn_depth"] == depth

    @pytest.mark.parametrize("depth", [None, "1", 1.5, True, [1]])
    def test_a_depth_that_is_not_a_whole_number_is_ignored(self, depth: Any) -> None:
        meta = _session_meta()
        meta["payload"]["source"]["subagent"]["thread_spawn"]["depth"] = depth
        trajectory: dict[str, Any] = {"agent": {"name": "codex", "version": "0.175.0"}, "steps": []}
        extra = enrich_codex_trajectory(trajectory, _pairs([meta]))["agent"]["extra"]
        assert "spawn_depth" not in extra
        assert extra["parent_thread_id"] == PARENT_THREAD_ID

    def test_a_root_session_gains_no_lineage_keys(self) -> None:
        meta = {
            "type": "session_meta",
            "payload": {"id": PARENT_THREAD_ID, "cli_version": "0.175.0", "source": "exec"},
        }
        trajectory: dict[str, Any] = {"agent": {"name": "codex", "version": "0.175.0"}, "steps": []}
        enriched = enrich_codex_trajectory(trajectory, _pairs([meta]))
        assert "extra" not in enriched["agent"]


class TestNamedGaps:
    def test_inter_agent_messages_are_a_named_gap(self, converted: Converted) -> None:
        result, report = converted
        assert CodexFidelityGap.AGENT_MESSAGES_DROPPED in report.gaps_observed
        assert result.trajectory["extra"]["codex_agent_message_count"] == 1
        assert all("Message Type" not in (step.get("message") or "") for step in _steps(result))

    def test_additional_tools_are_a_named_gap(self, converted: Converted) -> None:
        result, report = converted
        assert CodexFidelityGap.ADDITIONAL_TOOLS_DROPPED in report.gaps_observed
        assert result.trajectory["extra"]["codex_additional_tools_count"] == 1

    def test_the_metadata_record_is_named_not_other(self, converted: Converted) -> None:
        _result, report = converted
        assert report.record_counts[CodexRecordType.INTER_AGENT_COMMUNICATION_METADATA] == 1
        assert CodexRecordType.OTHER not in report.record_counts
        assert CodexFidelityGap.INTER_AGENT_METADATA_DROPPED in report.gaps_observed

    def test_the_audit_document_names_all_three(self, converted: Converted) -> None:
        _result, report = converted
        document = report.to_json()
        assert isinstance(document["gaps_observed"], list)
        assert {
            "codex_agent_messages_dropped",
            "codex_additional_tools_dropped",
            "codex_inter_agent_metadata_dropped",
        } <= set(document["gaps_observed"])
        assert isinstance(document["record_counts"], dict)
        assert document["record_counts"]["inter_agent_communication_metadata"] == 1

    def test_a_rollout_without_them_reports_none(self, tmp_path: Path) -> None:
        records = [
            record
            for record in multi_agent_records()
            if record["type"] != "inter_agent_communication_metadata"
            and record["payload"].get("type") not in {"agent_message", "additional_tools"}
        ]
        result, report = convert_codex_and_audit(_write(tmp_path, records))
        assert (
            not {
                CodexFidelityGap.AGENT_MESSAGES_DROPPED,
                CodexFidelityGap.ADDITIONAL_TOOLS_DROPPED,
                CodexFidelityGap.INTER_AGENT_METADATA_DROPPED,
            }
            & report.gaps_observed
        )
        extra = result.trajectory.get("extra") or {}
        assert "codex_agent_message_count" not in extra
        assert "codex_additional_tools_count" not in extra

    def test_the_dropped_items_are_not_counted_converted(self, converted: Converted) -> None:
        _result, report = converted
        # Two messages, three calls and their three outputs.
        assert report.records_converted == 8


def _steps(result: ConversionResult) -> list[dict[str, Any]]:
    steps = result.trajectory["steps"]
    assert isinstance(steps, list)
    return steps


class TestEvents:
    def test_settings_sub_agent_activity_and_compaction_are_rows(self) -> None:
        rows = codex_session_events(_pairs(multi_agent_records()))
        assert [(row["event_type"], row["subtype"]) for row in rows] == [
            ("event_msg", "thread_settings_applied"),
            ("event_msg", "SubAgentActivity"),
            ("event_msg", "ContextCompaction"),
        ]

    def test_thread_settings_keep_what_the_thread_ran_with(self) -> None:
        row = codex_session_events(_pairs(multi_agent_records()))[0]
        assert row["payload"] == {
            "thread_id": CHILD_THREAD_ID,
            "thread_settings": {
                "model": MODEL,
                "approval_policy": "never",
                "reasoning_effort": "low",
                "cwd": "/home/alice/proj",
            },
        }
        assert row["ts"] == "2026-12-09T10:00:02.000Z"

    def test_a_completed_item_row_keeps_the_item_and_its_timing(self) -> None:
        row = codex_session_events(_pairs(multi_agent_records()))[1]
        assert row["payload"]["item"] == {
            "type": "SubAgentActivity",
            "id": "call_spawn",
            "kind": "started",
            "agent_thread_id": "01a2b3c4-0000-7000-8000-00000000000c",
            "agent_path": "/root/reviewer/helper",
        }
        assert row["payload"]["turn_id"] == "turn-1"
        assert row["payload"]["completed_at_ms"] == 1_796_810_411_001

    def test_other_completed_items_are_not_rows(self) -> None:
        subtypes = {row["subtype"] for row in codex_session_events(_pairs(multi_agent_records()))}
        assert "AgentMessage" not in subtypes
        assert "item_completed" not in subtypes

    @pytest.mark.parametrize("item", [None, "text", {"type": ["SubAgentActivity"]}, {}])
    def test_a_malformed_completed_item_is_not_a_row(self, item: Any) -> None:
        record = {"type": "event_msg", "payload": {"type": "item_completed", "item": item}}
        assert codex_session_events(_pairs([record])) == []

    def test_the_use_case_counts_them_captured(self, converted: Converted) -> None:
        result, report = converted
        assert len(result.events_lines) == 3
        assert report.records_captured == 3
        assert report.records_dropped == report.records_total - report.records_converted - 3

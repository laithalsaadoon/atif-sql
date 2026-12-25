# SPDX-License-Identifier: Apache-2.0

"""The shared half of the ATIF v2 output: the event builders and the step every emitter ends with.

Held here: a stream written with the builders consolidates, through the
official SDK, into a trajectories document its validator has nothing to say
about; the things the consolidator decides from the stream (one step per
response id, a result reaching its call, a branch becoming a sibling) come
out as the builders' docstrings say; and the two adapters are registered
under names the SDK cannot take for its built-ins.
"""

from __future__ import annotations

import json
from importlib import metadata
from typing import Any

import pytest

from atif_converter.application.v2_conversion import build_documents
from atif_converter.domain.errors import ConversionError
from atif_converter.domain.v2 import (
    ACTION_EXIT_CODE,
    ADAPTER_CLAUDE_CODE,
    ADAPTER_CODEX,
    EXTENSION_NAMESPACE,
)
from atif_converter.domain.v2.canonical_gap import (
    BUILTIN_NORMALIZER_NAME,
    KIND_TODO_WRITE,
    NORMALIZER_KEY,
    NORMALIZER_NAME,
    NORMALIZER_VERSION,
    extension_namespace,
)
from atif_converter.domain.v2.events import (
    REASON_SUBAGENT,
    SOURCE_AGENT,
    SOURCE_USER,
    action_event,
    action_part,
    events_document,
    extension_record,
    image_part,
    meta_record,
    namespaced,
    reasoning_part,
    step_event,
    sub_event_id,
    text_part,
    trajectory_event,
    utc_timestamp,
    without_none,
)
from atif_converter.infrastructure.atif_sdk import (
    ConsolidationError,
    consolidate_events,
    strict_findings,
)

SESSION = "5e551000-0000-4000-8000-000000000002"
CHILD = f"{SESSION}#sub-a1"


def _refuse_constant(name: str) -> Any:
    msg = f"{name} is not JSON"
    raise AssertionError(msg)


def _at(second: int) -> str:
    return f"2026-11-02T10:00:{second:02d}Z"


def _stream() -> list[dict[str, Any]]:
    """A root that asks, runs one command, answers; a subagent spawned by that command's call."""
    root = {"session_id": SESSION, "trajectory_id": SESSION}
    child = {"session_id": SESSION, "trajectory_id": CHILD}
    return [
        meta_record(),
        trajectory_event(
            **root,
            event_id="init",
            timestamp=_at(0),
            patch={"agent": {"name": "claude-code", "version": "2.1.0"}},
        ),
        step_event(
            **root,
            event_id="u1",
            timestamp=_at(1),
            step={"source": SOURCE_USER, "content": [text_part("run the tests")]},
        ),
        step_event(
            **root,
            event_id="a1",
            timestamp=_at(2),
            response_id="msg_1",
            step={"source": SOURCE_AGENT, "content": [reasoning_part("think", signature="sig")]},
        ),
        action_event(
            **root,
            event_id=sub_event_id("a1", 1),
            timestamp=_at(2),
            response_id="msg_1",
            action={
                "action_id": "toolu_1",
                "name": "Bash",
                "arguments": {"command": "pytest -q"},
                "start_time": _at(2),
            },
        ),
        step_event(
            **root,
            event_id=sub_event_id("a1", 2),
            timestamp=_at(2),
            response_id="msg_1",
            step={
                "source": SOURCE_AGENT,
                "metrics": {"input_tokens": 120, "cache_read_tokens": 100, "output_tokens": 9},
            },
        ),
        trajectory_event(
            **child,
            event_id="init",
            timestamp=_at(3),
            patch={
                "agent": {"name": "claude-code"},
                "parent_trajectory_id": SESSION,
                "parent_reason": REASON_SUBAGENT,
                "parent_action_id": "toolu_1",
            },
        ),
        step_event(
            **child,
            event_id="s1",
            timestamp=_at(3),
            step={"source": SOURCE_USER, "content": [text_part("look at the failure")]},
        ),
        action_event(
            **root,
            event_id="r1",
            timestamp=_at(4),
            action={
                "action_id": "toolu_1",
                "output": [text_part("1 failed")],
                "errored": True,
                "end_time": _at(4),
                "extensions": namespaced(EXTENSION_NAMESPACE, {ACTION_EXIT_CODE: 1}),
            },
        ),
        step_event(
            **root,
            event_id="a2",
            timestamp=_at(5),
            response_id="msg_2",
            step={"source": SOURCE_AGENT, "content": [text_part("One test fails.")]},
        ),
        extension_record(
            f"{EXTENSION_NAMESPACE}.loss_report", {"records_total": 5}, session_id=SESSION
        ),
    ]


def _records(document: bytes) -> list[dict[str, Any]]:
    return [json.loads(line) for line in document.splitlines()]


class TestBuildDocuments:
    def test_the_stream_consolidates_to_a_document_the_strict_validator_passes(self) -> None:
        events, trajectories, findings = build_documents(_stream())
        assert findings == ()
        assert strict_findings(trajectories) == ()
        assert _records(events)[0]["meta"]["document_type"] == "events"
        assert _records(trajectories)[0]["meta"]["document_type"] == "trajectories"

    def test_one_response_is_one_step_and_a_result_reaches_its_call(self) -> None:
        _, trajectories, _ = build_documents(_stream())
        steps = [
            record["step"]
            for record in _records(trajectories)
            if record["type"] == "step" and record["trajectory_id"] == SESSION
        ]
        assert [step["source"] for step in steps] == ["user", "agent", "agent"]
        agent = steps[1]
        assert agent["metrics"]["response_id"] == "msg_1"
        assert agent["metrics"]["input_tokens"] == 120
        (action,) = agent["actions"]
        assert action["action_id"] == "toolu_1"
        assert action["errored"] is True
        assert [part["text"] for part in action["output"]] == ["1 failed"]
        assert set(agent["event_ids"]) >= {"a1", "a1#1", "a1#2"}

    def test_the_exit_code_reaches_the_canonical_overlay(self) -> None:
        _, trajectories, _ = build_documents(_stream())
        action = next(
            record["step"]["actions"][0]
            for record in _records(trajectories)
            if record["type"] == "step" and record["step"].get("actions")
        )
        assert action["canonical"]["type"] == "shell_command"
        assert action["canonical"]["shell_command"]["exit_code"] == 1
        assert action["extensions"][EXTENSION_NAMESPACE][ACTION_EXIT_CODE] == 1

    def test_a_call_the_sdk_table_leaves_untyped_gets_atif_sqls_kind(self) -> None:
        """The SDK's table first, then atif-sql's; each overlay names the table that made it."""
        root = {"session_id": SESSION, "trajectory_id": SESSION}

        def call(
            action_id: str, name: str, arguments: dict[str, Any], **more: Any
        ) -> dict[str, Any]:
            return action_event(
                **root,
                event_id=f"e-{action_id}",
                timestamp=_at(2),
                response_id="msg_1",
                action={"action_id": action_id, "name": name, "arguments": arguments, **more},
            )

        own = {"type": "script_exec", "script_exec": {"language": "javascript", "source": "run()"}}
        stream = [
            *_stream()[:3],
            call("c1", "TodoWrite", {"todos": [{"content": "ship it", "status": "pending"}]}),
            call("c2", "Bash", {"command": "ls"}),
            call("c3", "exec", {"input": "run()"}, canonical=own),
            call("c4", "NoSuchTool", {"x": 1}),
        ]
        _, trajectories, findings = build_documents(stream)
        assert findings == ()
        actions = {
            action["action_id"]: action
            for record in _records(trajectories)
            if record["type"] == "step"
            for action in record["step"].get("actions", [])
        }
        todo = actions["c1"]["canonical"]
        assert todo["type"] == "extension"
        assert todo["extension"]["namespace"] == extension_namespace(KIND_TODO_WRITE)
        assert todo["extensions"][EXTENSION_NAMESPACE][NORMALIZER_KEY] == {
            "name": NORMALIZER_NAME,
            "version": NORMALIZER_VERSION,
        }
        shell = actions["c2"]["canonical"]
        assert shell["type"] == "shell_command"
        assert (
            shell["extensions"][EXTENSION_NAMESPACE][NORMALIZER_KEY]["name"]
            == BUILTIN_NORMALIZER_NAME
        )
        assert actions["c3"]["canonical"] == own
        assert "canonical" not in actions["c4"]

    def test_a_shell_command_gets_the_working_directory_of_the_environment_it_names(self) -> None:
        root = {"session_id": SESSION, "trajectory_id": SESSION}
        stream = [
            meta_record(),
            trajectory_event(
                **root,
                event_id="init",
                timestamp=_at(0),
                patch={
                    "agent": {"name": "claude-code"},
                    "environments": [
                        {"name": "env-1", "cwd": "/work/app"},
                        {"name": "env-2", "cwd": "/work/app/docs"},
                    ],
                },
            ),
            step_event(
                **root,
                event_id="u1",
                timestamp=_at(1),
                step={"source": SOURCE_USER, "content": [text_part("build both")]},
            ),
            *(
                action_event(
                    **root,
                    event_id=f"e-{action_id}",
                    timestamp=_at(2),
                    response_id="msg_1",
                    action=without_none(
                        {
                            "action_id": action_id,
                            "name": "Bash",
                            "arguments": {"command": "make"},
                            "environment_name": environment,
                        }
                    ),
                )
                for action_id, environment in (("c1", "env-2"), ("c2", None), ("c3", "env-9"))
            ),
        ]
        _, trajectories, findings = build_documents(stream)
        assert findings == ()
        overlays = {
            action["action_id"]: action["canonical"]["shell_command"]
            for record in _records(trajectories)
            if record["type"] == "step"
            for action in record["step"].get("actions", [])
        }
        assert overlays["c1"]["cwd"] == "/work/app/docs"
        assert "cwd" not in overlays["c2"]
        assert "cwd" not in overlays["c3"]

    def test_a_child_is_tied_to_the_call_that_spawned_it(self) -> None:
        _, trajectories, _ = build_documents(_stream())
        child = next(
            record["trajectory"]
            for record in _records(trajectories)
            if record["type"] == "trajectory" and record["trajectory_id"] == CHILD
        )
        assert child["parent_trajectory_id"] == SESSION
        assert child["parent_reason"] == "subagent"
        assert child["parent_action_id"] == "toolu_1"
        assert child["parent_step_id"] == 2
        assert child["trajectory_depth"] == 1

    @pytest.mark.parametrize(("abandoned_steps", "reason"), [(1, "retry"), (3, "rewind")])
    def test_a_branch_makes_the_abandoned_path_a_sibling(
        self, abandoned_steps: int, reason: str
    ) -> None:
        """The stream continues from an earlier event; what it had written after that is the child.

        The consolidator names the reason: one abandoned agent step is a
        retry, anything longer a rewind. The target has to be a step or an
        action event; a trajectory patch is not one.
        """
        root = {"session_id": SESSION, "trajectory_id": SESSION}
        abandoned = [
            step_event(
                **root,
                event_id="a1",
                timestamp=_at(2),
                response_id="msg_1",
                step={"source": SOURCE_AGENT, "content": [text_part("first answer")]},
            ),
            step_event(
                **root,
                event_id="u1b",
                timestamp=_at(3),
                step={"source": SOURCE_USER, "content": [text_part("and then?")]},
            ),
            step_event(
                **root,
                event_id="a1b",
                timestamp=_at(4),
                response_id="msg_1b",
                step={"source": SOURCE_AGENT, "content": [text_part("second answer")]},
            ),
        ]
        stream = [
            *_stream()[:3],
            *abandoned[:abandoned_steps],
            step_event(
                **root,
                event_id="u2",
                timestamp=_at(6),
                branch_after="u1",
                step={"source": SOURCE_USER, "content": [text_part("ask it differently")]},
            ),
        ]
        _, trajectories, findings = build_documents(stream)
        assert findings == ()
        records = _records(trajectories)
        reasons = {
            record["trajectory_id"]: record["trajectory"].get("parent_reason")
            for record in records
            if record["type"] == "trajectory"
        }
        assert sorted(reasons.values(), key=str) == sorted([None, reason], key=str)
        trunk = [
            part["text"]
            for record in records
            if record["type"] == "step" and record["trajectory_id"] == SESSION
            for part in record["step"]["content"]
        ]
        assert trunk == ["run the tests", "ask it differently"]

    def test_a_branch_from_a_trajectory_patch_is_refused_by_the_consolidator(self) -> None:
        root = {"session_id": SESSION, "trajectory_id": SESSION}
        stream = [
            *_stream()[:3],
            step_event(
                **root,
                event_id="u2",
                timestamp=_at(6),
                branch_after="init",
                step={"source": SOURCE_USER, "content": [text_part("ask it differently")]},
            ),
        ]
        _, _, findings = build_documents(stream)
        assert [finding.rule for finding in findings] == ["consolidation-unknown-branch-target"]

    def test_the_same_stream_gives_the_same_bytes(self) -> None:
        assert build_documents(_stream()) == build_documents(_stream())

    def test_a_number_json_cannot_hold_is_written_as_its_name(self) -> None:
        arguments = {
            "timeout": float("nan"),
            "limits": [float("inf"), float("-inf"), 1.5],
            "nested": {"budget": float("inf")},
        }
        stream = _stream()
        stream[4]["event"]["action"]["arguments"] = arguments
        events, trajectories, findings = build_documents(stream)
        assert findings == ()
        for document in (events, trajectories):
            for line in document.split(b"\n"):
                if line:
                    json.loads(line, parse_constant=_refuse_constant)
        action = next(
            record["step"]["actions"][0]
            for record in map(json.loads, trajectories.splitlines())
            if record["type"] == "step" and record["step"].get("actions")
        )
        assert action["arguments"] == {
            "timeout": "NaN",
            "limits": ["Infinity", "-Infinity", 1.5],
            "nested": {"budget": "Infinity"},
        }

    def test_every_line_end_in_a_document_ends_a_record(self) -> None:
        stream = _stream()
        stream[2]["event"]["step"]["content"] = [text_part("a\u0085b\u2028c\u2029d\x0be\x1cf")]
        events, trajectories, findings = build_documents(stream)
        assert findings == ()
        for document in (events, trajectories):
            text = document.decode("utf-8")
            assert len(text.splitlines()) == text.count("\n")
        step = next(
            record["step"]
            for record in map(json.loads, trajectories.split(b"\n")[:-1])
            if record["type"] == "step"
        )
        assert step["content"][0]["text"] == "a\u0085b\u2028c\u2029d\x0be\x1cf"

    def test_a_stream_the_sdk_cannot_read_raises_a_conversion_error(self) -> None:
        with pytest.raises(ConsolidationError) as raised:
            consolidate_events(b"not json at all\n")
        assert isinstance(raised.value, ConversionError)

    def test_a_trajectory_with_no_agent_is_a_finding(self) -> None:
        stream = [record for record in _stream() if "trajectory" not in record.get("event", {})]
        _, _, findings = build_documents(stream)
        assert any(finding.rule == "consolidation-missing-agent-name" for finding in findings)


class TestBuilders:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("2026-11-02T10:00:01.967Z", "2026-11-02T10:00:01.967Z"),
            ("2026-11-02T12:00:01+02:00", "2026-11-02T12:00:01+02:00"),
            ("2026-11-02T10:00:01", "2026-11-02T10:00:01Z"),
            ("2026-11-02T10:00:01.5", "2026-11-02T10:00:01.500Z"),
            ("2026-11-02t10:00:01.123456789z", "2026-11-02t10:00:01.123456789z"),
            ("2026-11-02 10:00:01Z", "2026-11-02T10:00:01Z"),
            ("2026-11-02_10:00:01.250+00:00", "2026-11-02T10:00:01.250Z"),
            ("2026-11-02T100001Z", "2026-11-02T10:00:01Z"),
            ("2026-11-02T12:00:01+0200", "2026-11-02T10:00:01Z"),
            ("2026-11-02T12:00:01+02:00:30", "2026-11-02T09:59:31Z"),
            ("0001-01-01 00:00:00+05:00", None),
            (1_793_613_601, "2026-11-02T10:00:01Z"),
            ("", None),
            ("yesterday", None),
            (None, None),
            (True, None),
        ],
    )
    def test_a_timestamp_always_states_its_offset(
        self, value: object, expected: str | None
    ) -> None:
        assert utc_timestamp(value) == expected

    @pytest.mark.parametrize(
        "written", ["2026-11-02 10:00:01Z", "2026-11-02T100001Z", "2026-11-02[10:00:01.000Z"]
    )
    def test_a_time_that_is_not_rfc_3339_still_consolidates(self, written: str) -> None:
        """The SDK reads RFC 3339 only: a time written any other way is stated again, not passed on."""

        def stamped(timestamp: str) -> list[dict[str, Any]]:
            return [
                {**record, "event": {**record["event"], "timestamp": timestamp}}
                if "event" in record
                else record
                for record in _stream()
            ]

        with pytest.raises(ConsolidationError, match="RFC 3339"):
            build_documents(stamped(written))
        stamp = utc_timestamp(written)
        assert stamp is not None
        _events, trajectories, _findings = build_documents(stamped(stamp))
        assert stamp.encode() in trajectories

    def test_empty_members_are_left_out(self) -> None:
        assert without_none({"a": 1, "b": None, "c": [], "d": {}, "e": 0, "f": ""}) == {
            "a": 1,
            "e": 0,
            "f": "",
        }
        assert namespaced("ns", {"x": None}) is None
        assert namespaced("ns", {"x": 1}) == {"ns": {"x": 1}}

    def test_a_lone_surrogate_is_written_as_the_replacement_character(self) -> None:
        record = step_event(
            session_id=SESSION,
            trajectory_id=SESSION,
            event_id="u1",
            timestamp=_at(1),
            step={"source": SOURCE_USER, "content": [text_part("bad \ud800 text")]},
        )
        line = events_document([record])
        assert json.loads(line)["event"]["step"]["content"][0]["text"] == "bad � text"

    def test_a_line_separator_inside_a_string_does_not_end_a_line(self) -> None:
        record = step_event(
            session_id=SESSION,
            trajectory_id=SESSION,
            event_id="u1",
            timestamp=_at(1),
            step={"source": SOURCE_USER, "content": [text_part("one\u2028two\u2029three")]},
        )
        document = events_document([record]).decode("utf-8")
        assert document.splitlines() == [document.rstrip("\n")]
        assert (
            json.loads(document)["event"]["step"]["content"][0]["text"] == "one\u2028two\u2029three"
        )

    def test_an_image_part_names_its_blob_by_a_digest_the_validator_accepts(self) -> None:
        part = image_part(sha256="ab" * 32, media_type="image/png", size_bytes=3)
        assert part == {
            "type": "image",
            "source": {
                "digest": f"urn:sha256:{'ab' * 32}",
                "media_type": "image/png",
                "size_bytes": 3,
            },
        }
        stream = [
            *_stream()[:2],
            step_event(
                session_id=SESSION,
                trajectory_id=SESSION,
                event_id="u1",
                timestamp=_at(1),
                step={"source": SOURCE_USER, "content": [text_part("see"), part]},
            ),
        ]
        _, _, findings = build_documents(stream)
        assert findings == ()

    def test_an_action_part_names_its_action(self) -> None:
        assert action_part("toolu_1") == {"type": "action", "action_id": "toolu_1"}

    def test_an_event_carries_one_payload_and_its_ids(self) -> None:
        record = action_event(
            session_id=SESSION,
            trajectory_id=SESSION,
            event_id="e1",
            timestamp=_at(1),
            action={"action_id": "c1", "name": "Read", "arguments": None},
            response_id="msg_1",
        )
        assert record == {
            "type": "event",
            "session_id": SESSION,
            "trajectory_id": SESSION,
            "event": {
                "event_id": "e1",
                "timestamp": _at(1),
                "response_id": "msg_1",
                "action": {"action_id": "c1", "name": "Read"},
            },
        }


class TestAdapters:
    def test_both_adapters_are_registered_under_names_of_their_own(self) -> None:
        registered = {point.name: point for point in metadata.entry_points(group="atif.adapters")}
        assert {ADAPTER_CLAUDE_CODE, ADAPTER_CODEX} <= set(registered)
        for name in (ADAPTER_CLAUDE_CODE, ADAPTER_CODEX):
            adapter = registered[name].load()
            assert adapter.format == name
            for builtin in ("claude-code", "codex"):
                assert name != builtin
                assert not name.startswith(f"{builtin}-")

    def test_the_sdk_resolves_them_by_name(self) -> None:
        from atif import adapters

        for name in (ADAPTER_CLAUDE_CODE, ADAPTER_CODEX):
            assert adapters.get_adapter(name).format == name
        assert type(adapters.get_adapter("claude-code")).__module__.startswith("atif.")

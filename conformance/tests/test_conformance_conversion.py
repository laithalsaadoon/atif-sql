# SPDX-License-Identifier: Apache-2.0

"""One session through the converter: what is kept, what is skipped, and what is a finding."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from conformance_helpers import (
    CLAUDE_FIXTURES,
    CLAUDE_SESSION,
    CODEX_FIXTURES,
    CODEX_ROLLOUT,
    write_records,
)

from atif_conformance import conversion as conversion_module
from atif_conformance.conversion import (
    STORED_IMAGE_COUNT_MEMBER,
    StepOrigins,
    convert_session,
    document_records,
    flat_trajectory,
    read_document,
    step_origins,
    stored_images_named,
    unattributed_steps,
    unpriced_models,
)
from atif_converter.domain.agents import AgentSource
from atif_converter.domain.atif import Trajectory
from atif_converter.domain.errors import EmptySessionError
from atif_converter.domain.v2 import EXTENSION_NAMESPACE, SCHEMA_VERSION, TRAJECTORY_STORED_IMAGES


def test_a_fixture_session_of_each_agent_converts_valid_and_priced(tmp_path: Path) -> None:
    for agent, session in (
        (AgentSource.CLAUDE_CODE, CLAUDE_FIXTURES / CLAUDE_SESSION),
        (AgentSource.CODEX, CODEX_FIXTURES / CODEX_ROLLOUT),
    ):
        conversion = convert_session(session, agent, tmp_path / agent.value)
        assert conversion.error is None
        assert conversion.skipped is None
        assert conversion.validation_errors == ()
        assert conversion.unpriced_models == ()
        assert conversion.unattributed_steps == 0
        # What the trajectory carries is counted with the conversion, for the `values` row.
        assert conversion.carried.agent_steps_with_model == conversion.carried.agent_steps > 0
        assert conversion.carried.agent_steps_with_tokens == conversion.carried.agent_steps
        assert conversion.trajectory_path is not None
        assert conversion.loss_report_path is not None
        trajectory = json.loads(conversion.trajectory_path.read_text(encoding="utf-8"))
        assert trajectory["agent"]["name"] == agent.value
        assert trajectory["steps"]
        loss_report = json.loads(conversion.loss_report_path.read_text(encoding="utf-8"))
        assert "other" not in loss_report["record_counts"], "no record type the converter lacks"
        assert tmp_path in conversion.trajectory_path.parents, "written under the scratch dir"
        # Beside the flat reading: the ATIF v2 document the corpus stores, which the flat
        # reading is a reading of, and the ATIF v1 trajectory a harbor release validates.
        assert conversion.document_path is not None
        document = conversion.document_path.read_bytes()
        meta = document_records(document)[0]
        assert (meta["type"], meta["meta"]["schema_version"]) == ("meta", SCHEMA_VERSION)
        assert read_document(document) == trajectory
        assert trajectory["schema_version"] == SCHEMA_VERSION
        assert conversion.v1_trajectory_path is not None
        v1 = json.loads(conversion.v1_trajectory_path.read_text(encoding="utf-8"))
        Trajectory.model_validate(v1)
        assert {
            conversion.trajectory_path.parent,
            conversion.document_path.parent,
            conversion.v1_trajectory_path.parent,
        } == {tmp_path / agent.value}
        # Every step of a fixture is the session's own, in text and in time.
        assert conversion.origins.steps == conversion.carried.steps
        assert conversion.origins.steps_at_epoch == 0
        assert conversion.origins.message_steps == conversion.origins.message_steps_with_text > 0


def test_a_session_with_nothing_to_convert_is_skipped_not_failed(tmp_path: Path) -> None:
    session = write_records(
        tmp_path / "00000000-0000-7000-8000-000000000009.jsonl",
        [{"type": "mode", "mode": "normal", "sessionId": "s"}],
    )
    conversion = convert_session(session, AgentSource.CLAUDE_CODE, tmp_path / "out")
    assert conversion.skipped == "nothing to convert"
    assert conversion.error is None
    assert conversion.trajectory_path is None
    assert not (tmp_path / "out").exists()


def test_a_file_the_converter_rejects_is_an_error_with_its_message(tmp_path: Path) -> None:
    session = tmp_path / "00000000-0000-7000-8000-000000000009.jsonl"
    session.write_bytes(b'{"type": "user", "message": {"role": "user", "content": "\xff"}}\n')
    conversion = convert_session(session, AgentSource.CLAUDE_CODE, tmp_path / "out")
    assert conversion.error
    assert conversion.error_type
    assert conversion.skipped is None
    assert conversion.trajectory_path is None


def test_a_converter_that_crashes_is_an_error_and_never_a_skipped_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A crash on a record the converter never met is the finding. Recorded as skipped it
    # would read as a session with nothing to convert.
    def crash(_session: Path) -> None:
        message = "a record of a shape nobody handled"
        raise KeyError(message)

    monkeypatch.setattr(conversion_module, "emit_claude_code_v2", crash)
    monkeypatch.setattr(conversion_module, "emit_codex_v2", crash)
    for agent, session in (
        (AgentSource.CLAUDE_CODE, CLAUDE_FIXTURES / CLAUDE_SESSION),
        (AgentSource.CODEX, CODEX_FIXTURES / CODEX_ROLLOUT),
    ):
        conversion = convert_session(session, agent, tmp_path / agent.value)
        assert conversion.skipped is None
        assert conversion.trajectory_path is None
        assert conversion.error_type == "KeyError"
        assert conversion.error is not None
        assert conversion.error.startswith("KeyError: ")
        assert "a record of a shape nobody handled" in conversion.error
        assert not (tmp_path / agent.value).exists()


def test_the_v1_use_case_crashing_leaves_the_conversion_standing_without_a_v1_trajectory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The document the corpus stores is the ATIF v2 one. The ATIF v1 trajectory is written
    # beside it for a harbor release's validator, and a session only that use case cannot
    # get through still converted.
    def crash(_session: Path) -> None:
        message = "a record of a shape the v1 conversion never handled"
        raise KeyError(message)

    monkeypatch.setattr(conversion_module, "convert_and_audit", crash)
    monkeypatch.setattr(conversion_module, "convert_codex_and_audit", crash)
    for agent, session in (
        (AgentSource.CLAUDE_CODE, CLAUDE_FIXTURES / CLAUDE_SESSION),
        (AgentSource.CODEX, CODEX_FIXTURES / CODEX_ROLLOUT),
    ):
        conversion = convert_session(session, agent, tmp_path / agent.value)
        assert (conversion.error, conversion.skipped) == (None, None)
        assert conversion.trajectory_path is not None
        assert conversion.document_path is not None
        assert conversion.v1_trajectory_path is None
        # What it raised is kept, so the leg that needs the ATIF v1 trajectory can say so.
        assert conversion.v1_error_type == "KeyError"
        assert conversion.v1_error is not None
        assert "a record of a shape the v1 conversion never handled" in conversion.v1_error


def test_only_an_empty_session_is_skipped_as_having_nothing_to_convert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def empty(_session: Path) -> None:
        raise EmptySessionError

    monkeypatch.setattr(conversion_module, "emit_claude_code_v2", empty)
    conversion = convert_session(
        CLAUDE_FIXTURES / CLAUDE_SESSION, AgentSource.CLAUDE_CODE, tmp_path / "out"
    )
    assert (conversion.skipped, conversion.error) == ("nothing to convert", None)


def test_a_model_is_unpriced_when_it_used_tokens_and_has_no_cost() -> None:
    steps = [
        {"model_name": "model-b", "metrics": {"prompt_tokens": 5, "cost_usd": None}},
        {"model_name": "model-a", "metrics": {"completion_tokens": 1}},
        {"model_name": "priced", "metrics": {"prompt_tokens": 5, "cost_usd": 0.1}},
        {"model_name": "<synthetic>", "metrics": {"prompt_tokens": 0}},
        {"model_name": "no-metrics"},
        "not a step",
    ]
    assert unpriced_models(steps) == ("model-a", "model-b")


def test_a_step_that_used_tokens_and_names_no_model_is_counted() -> None:
    steps = [
        {"metrics": {"prompt_tokens": 5}},
        {"model_name": "", "metrics": {"completion_tokens": 1}},
        {"model_name": None, "metrics": {"prompt_tokens": 2, "cost_usd": 0.1}},
        {"model_name": "named", "metrics": {"prompt_tokens": 5}},
        {"metrics": {"prompt_tokens": 0, "completion_tokens": 0}},
        {"source": "user"},
        "not a step",
    ]
    assert unattributed_steps(steps) == 3
    # Such a step has no model to name, so the list of unpriced models alone would be empty.
    assert unpriced_models(steps) == ("named",)


_SESSION = "00000000-0000-7000-8000-00000000000a"
_CHILD = f"{_SESSION}#child"


def _record(
    kind: str, body: dict[str, Any], trajectory_id: str | None = _SESSION
) -> dict[str, Any]:
    record: dict[str, Any] = {"type": kind, "session_id": _SESSION, kind: body}
    if trajectory_id is not None and kind != "session":
        record["trajectory_id"] = trajectory_id
    return record


def _document(
    *steps: dict[str, Any], session: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    """A made-up ATIF v2 trajectories document: a root, a child that names it, and ``steps``."""
    agent = {"name": "an-agent", "version": "1.2.3", "model": {"name": "a-model"}}
    return [
        {"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "trajectories"}},
        _record("session", session or {}),
        _record(
            "trajectory",
            {"parent_trajectory_id": _SESSION, "agent": {"name": "a-child"}},
            trajectory_id=_CHILD,
        ),
        _record("trajectory", {"agent": agent, "final_metrics": {"total_cost_usd": 0.25}}),
        *steps,
        _record("extension", {"namespace": "made.up", "data": {}}, trajectory_id=None),
    ]


class TestFlatReading:
    """The members the checks read out of an ATIF v2 document, under the names ATIF v1 gives them."""

    def test_a_steps_text_time_model_and_tokens_are_read_under_the_v1_names(self) -> None:
        step = {
            "step_id": 7,
            "source": "agent",
            "start_time": "2026-01-01T00:00:01Z",
            "model": {"name": "a-model"},
            "content": [
                {"type": "reasoning", "reasoning": {"text": "first thought"}},
                {"type": "text", "text": "one"},
                {"type": "action", "action_id": "call-1"},
                {"type": "reasoning", "reasoning": {"text": "second thought"}},
                {"text": "two"},
            ],
            "metrics": {
                "input_tokens": 10,
                "output_tokens": 3,
                "cache_read_tokens": 4,
                "cost_usd": 0.5,
            },
        }
        flat = flat_trajectory(_document(_record("step", step)))
        assert flat["steps"] == [
            {
                "step_id": 1,
                "timestamp": "2026-01-01T00:00:01Z",
                "source": "agent",
                # Text parts are joined the way the `steps` view joins them; a part that
                # states no type is text.
                "message": "one\n\ntwo",
                "model_name": "a-model",
                "reasoning_content": "first thought\n\nsecond thought",
                "metrics": {
                    "prompt_tokens": 10,
                    "completion_tokens": 3,
                    "cached_tokens": 4,
                    "cost_usd": 0.5,
                },
            }
        ]

    def test_an_action_is_a_tool_call_and_holds_a_result_when_it_has_an_outcome(self) -> None:
        actions = [
            {
                "action_id": "one",
                "name": "shell",
                "arguments": {"cmd": "ls"},
                "errored": False,
                "output": [{"type": "text", "text": "a file"}],
                "canonical": {"type": "shell_command", "shell_command": {"exit_code": 0}},
            },
            {
                "action_id": "two",
                "name": "fetch",
                "output": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}],
                "extensions": {EXTENSION_NAMESPACE: {"exit_code": 3}},
            },
            {"action_id": "three", "name": "write", "error": {"message": "refused"}},
            {"action_id": "four", "name": "wait", "arguments": {}},
        ]
        step = {"step_id": 1, "source": "agent", "actions": actions}
        (flat,) = flat_trajectory(_document(_record("step", step)))["steps"]
        assert [call["tool_call_id"] for call in flat["tool_calls"]] == [
            "one",
            "two",
            "three",
            "four",
        ]
        assert flat["tool_calls"][0] == {
            "tool_call_id": "one",
            "function_name": "shell",
            "arguments": {"cmd": "ls"},
        }
        assert flat["observation"]["results"] == [
            # One text part is that text, and the canonical overlay states the exit code.
            {
                "source_call_id": "one",
                "content": "a file",
                "extra": {"is_error": False, "exit_code": 0},
            },
            # Any other output is the list of its parts; the exit code is the extension's.
            {
                "source_call_id": "two",
                "content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}],
                "extra": {"exit_code": 3},
            },
            # An error with no flag is a failed call with no content.
            {"source_call_id": "three", "content": None, "extra": {"is_error": True}},
            # The fourth call has no output, no flag and no error: it holds no result.
        ]

    def test_a_call_id_two_of_the_sessions_calls_share_is_qualified_by_its_trajectory(
        self,
    ) -> None:
        def step(*action_ids: str) -> dict[str, Any]:
            actions = [{"action_id": action_id, "errored": False} for action_id in action_ids]
            return {"step_id": 1, "source": "agent", "actions": actions}

        document = _document(
            _record("step", step("shared", "only-here")),
            _record("step", step("shared"), trajectory_id=_CHILD),
            # A copy of the parent's step is not a second call of the session.
            _record(
                "step",
                {**step("only-here"), "step_id": 2, "original_trajectory_id": _SESSION},
                trajectory_id=_CHILD,
            ),
        )
        root, child = flat_trajectory(document)["steps"]
        assert [call["tool_call_id"] for call in root["tool_calls"]] == [
            f"{_SESSION}:shared",
            "only-here",
        ]
        assert [call["tool_call_id"] for call in child["tool_calls"]] == [f"{_CHILD}:shared"]
        # A result answers its call under the same id.
        for flat in (root, child):
            assert [result["source_call_id"] for result in flat["observation"]["results"]] == [
                call["tool_call_id"] for call in flat["tool_calls"]
            ]

    def test_every_trajectorys_steps_are_one_list_and_a_copied_step_is_left_out(self) -> None:
        document = _document(
            _record("step", {"step_id": 1, "source": "user"}),
            _record(
                "step",
                {"step_id": 1, "source": "user", "original_trajectory_id": _SESSION},
                trajectory_id=_CHILD,
            ),
            _record("step", {"step_id": 2, "source": "agent"}, trajectory_id=_CHILD),
        )
        flat = flat_trajectory(document)
        assert [(step["step_id"], step["source"]) for step in flat["steps"]] == [
            (1, "user"),
            (2, "agent"),
        ]
        assert step_origins(document) == StepOrigins(steps=2, message_steps=1)

    def test_the_listed_reading_holds_the_steps_the_session_numbers(self) -> None:
        def step(step_id: int, source: str, number: int | None, *action_ids: str) -> dict[str, Any]:
            payload: dict[str, Any] = {"step_id": step_id, "source": source}
            if number is not None:
                payload["extensions"] = {
                    "io.github.laithalsaadoon.atif-sql": {"session_step_id": number}
                }
            if action_ids:
                payload["actions"] = [{"action_id": action_id} for action_id in action_ids]
            return payload

        document = _document(
            _record("step", step(1, "user", 1)),
            # A step the session's numbered list does not hold: an API error.
            _record("step", step(2, "system", None, "outside")),
            _record("step", step(3, "agent", 2, "call_a")),
            # A part of step 2: its call is that step's.
            _record("step", step(4, "agent", 2, "call_b")),
        )
        every = flat_trajectory(document)["steps"]
        assert [step["source"] for step in every] == ["user", "system", "agent", "agent"]
        listed = flat_trajectory(document, listed=True)["steps"]
        assert [step["source"] for step in listed] == ["user", "agent"]
        assert [call["tool_call_id"] for call in listed[1]["tool_calls"]] == ["call_a", "call_b"]
        # A document that states no number lists every step.
        plain = _document(
            _record("step", step(1, "user", None)), _record("step", step(2, "agent", None))
        )
        assert flat_trajectory(plain, listed=True) == flat_trajectory(plain)

    def test_the_listed_reading_holds_a_parts_text_and_tokens_in_its_step(self) -> None:
        def step(step_id: int, text: str | None, **members: Any) -> dict[str, Any]:
            stated = {"io.github.laithalsaadoon.atif-sql": {"session_step_id": 1}}
            content = [] if text is None else [{"type": "text", "text": text}]
            return {
                "step_id": step_id,
                "source": "agent",
                "content": content,
                "extensions": stated,
                **members,
            }

        document = _document(
            _record("step", step(1, None, actions=[{"action_id": "call_a"}])),
            _record("step", step(2, "first words", metrics={"input_tokens": 1000})),
            # A part whose text opens with the blank line that joins it.
            _record(
                "step",
                step(3, "\n\nthe answer", metrics={"input_tokens": 300, "output_tokens": 12}),
            ),
        )
        (listed,) = flat_trajectory(document, listed=True)["steps"]
        assert listed["message"] == "first words\n\nthe answer"
        assert listed["metrics"] == {
            "prompt_tokens": 1300,
            "completion_tokens": 12,
            "cached_tokens": None,
            "cost_usd": None,
        }
        assert [call["tool_call_id"] for call in listed["tool_calls"]] == ["call_a"]

    def test_the_agent_is_the_root_trajectorys_and_the_cost_the_sessions(self) -> None:
        # The child comes first in the document and names a parent the document holds.
        flat = flat_trajectory(_document())
        assert flat["agent"] == {"name": "an-agent", "version": "1.2.3", "model_name": "a-model"}
        assert (flat["schema_version"], flat["session_id"]) == ("ATIF-v2.0", _SESSION)
        # One trajectory states no cost, so the session's is unknown and not a partial sum.
        assert "final_metrics" not in flat
        stated = _document(session={"final_metrics": {"total_cost_usd": 1.5}})
        assert flat_trajectory(stated)["final_metrics"] == {"total_cost_usd": 1.5}
        summed = _document()
        summed[2]["trajectory"]["final_metrics"] = {"total_cost_usd": 0.5}
        assert flat_trajectory(summed)["final_metrics"] == {"total_cost_usd": 0.75}

    def test_a_stored_document_is_read_by_its_first_record(self) -> None:
        lines = b"\n".join(json.dumps(record).encode() for record in _document())
        assert read_document(lines + b"\n\n") == flat_trajectory(_document())
        # An ATIF v1 trajectory stored as it arrived is the object itself.
        v1 = {"schema_version": "ATIF-v1.8", "steps": []}
        assert read_document(json.dumps(v1).encode()) == v1
        assert read_document(b"") is None
        assert read_document(b"[1, 2]\n") is None
        assert read_document(json.dumps(v1).encode() + b"\n" + json.dumps(v1).encode()) is None


class TestStepOrigins:
    """What a document's steps are made from, where the flat reading cannot say."""

    def test_a_compaction_and_an_error_are_system_steps_no_message_made(self) -> None:
        text = [{"type": "text", "text": "some text"}]
        document = _document(
            _record("step", {"step_id": 1, "source": "user", "content": text}),
            _record("step", {"step_id": 2, "source": "system"}),
            _record("step", {"step_id": 3, "source": "system", "content": text, "compaction": {}}),
            _record(
                "step",
                {"step_id": 4, "source": "system", "content": text, "error": {"message": "x"}},
            ),
            _record("step", {"step_id": 5, "source": "agent", "content": text}),
            _record("step", {"step_id": 6, "source": "user", "content": [{"text": "  "}]}),
        )
        assert step_origins(document) == StepOrigins(
            steps=6, steps_at_epoch=0, message_steps=3, message_steps_with_text=1
        )

    @pytest.mark.parametrize(
        ("start_time", "at_epoch"),
        [
            ("1970-01-01T00:00:00Z", 1),
            ("1970-01-01T00:00:00.000+00:00", 1),
            ("1970-01-01T01:00:00+01:00", 1),
            ("1970-01-01T00:00:01Z", 0),
            ("2026-01-01T00:00:00Z", 0),
            ("not a time", 0),
            (None, 0),
            (0, 0),
        ],
    )
    def test_a_step_at_the_epoch_is_one_the_conversion_stamped(
        self, start_time: object, at_epoch: int
    ) -> None:
        document = _document(_record("step", {"step_id": 1, "start_time": start_time}))
        assert step_origins(document).steps_at_epoch == at_epoch

    def test_the_counts_of_two_documents_add(self) -> None:
        assert StepOrigins(5, 1, 3, 2) + StepOrigins(2, 2, 1, 0) == StepOrigins(7, 3, 4, 2)


class TestStoredImagesNamed:
    """How many images a document's trajectories say their rollout keeps outside it."""

    def test_the_member_is_the_one_the_converter_writes(self) -> None:
        assert STORED_IMAGE_COUNT_MEMBER == TRAJECTORY_STORED_IMAGES

    def test_a_document_that_states_no_count_names_none(self) -> None:
        assert stored_images_named(_document()) == 0
        assert stored_images_named([]) == 0
        assert stored_images_named(["not a record", None, 3]) == 0

    def test_the_count_is_read_under_the_converters_namespace(self) -> None:
        ours = {EXTENSION_NAMESPACE: {STORED_IMAGE_COUNT_MEMBER: 2}}
        document = [*_document(), _record("trajectory", {"extensions": ours}, "another")]
        assert stored_images_named(document) == 2

    @pytest.mark.parametrize(
        "extensions",
        [
            None,
            "made up",
            {},
            {EXTENSION_NAMESPACE: "made up"},
            {EXTENSION_NAMESPACE: {STORED_IMAGE_COUNT_MEMBER: "2"}},
            {EXTENSION_NAMESPACE: {STORED_IMAGE_COUNT_MEMBER: True}},
            {EXTENSION_NAMESPACE: {STORED_IMAGE_COUNT_MEMBER: 2.5}},
            {"another.namespace": {STORED_IMAGE_COUNT_MEMBER: 2}},
        ],
    )
    def test_a_member_of_another_kind_or_place_names_none(self, extensions: object) -> None:
        document = [_record("trajectory", {"extensions": extensions})]
        assert stored_images_named(document) == 0

    def test_a_step_that_carries_the_member_is_not_a_trajectory(self) -> None:
        ours = {EXTENSION_NAMESPACE: {STORED_IMAGE_COUNT_MEMBER: 4}}
        assert stored_images_named([_record("step", {"step_id": 1, "extensions": ours})]) == 0

    def test_the_fixture_rollout_that_lists_two_images_converts_to_a_count_of_two(
        self, tmp_path: Path
    ) -> None:
        listing = sorted(CODEX_FIXTURES.rglob("rollout-2026-01-10T*.jsonl"))
        assert len(listing) == 1
        conversion = convert_session(listing[0], AgentSource.CODEX, tmp_path / "out")
        assert (conversion.stored_images, conversion.stored_images_named) == (2, 2)
        plain = convert_session(
            CODEX_FIXTURES / CODEX_ROLLOUT, AgentSource.CODEX, tmp_path / "plain"
        )
        assert (plain.stored_images, plain.stored_images_named) == (0, 0)

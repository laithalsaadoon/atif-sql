# SPDX-License-Identifier: Apache-2.0

"""One session through the converter: what is kept, what is skipped, and what is a finding."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conformance_helpers import (
    CLAUDE_FIXTURES,
    CLAUDE_SESSION,
    CODEX_FIXTURES,
    CODEX_ROLLOUT,
    write_records,
)

from atif_conformance import conversion as conversion_module
from atif_conformance.conversion import convert_session, unattributed_steps, unpriced_models
from atif_converter.domain.agents import AgentSource
from atif_converter.domain.errors import EmptySessionError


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

    monkeypatch.setattr(conversion_module, "convert_and_audit", crash)
    monkeypatch.setattr(conversion_module, "convert_codex_and_audit", crash)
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


def test_only_an_empty_session_is_skipped_as_having_nothing_to_convert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def empty(_session: Path) -> None:
        raise EmptySessionError

    monkeypatch.setattr(conversion_module, "convert_and_audit", empty)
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

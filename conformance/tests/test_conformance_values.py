# SPDX-License-Identifier: Apache-2.0

"""What a trajectory carries, and what a recording's script asks it for.

The trajectories here are small and made up. Each scripted value has its own
planted loss, so a check that stopped looking for one of them fails a test.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from atif_conformance.model import Scripted, ScriptedCall
from atif_conformance.values import Carried, carried, missing_kinds, scripted_problems

if TYPE_CHECKING:
    from collections.abc import Callable

_MODEL = "a-model"


def _trajectory() -> dict[str, Any]:
    """A session of one prompt, one tool call with its result, reasoning, and an answer."""
    return {
        "steps": [
            {
                "step_id": 1,
                "source": "user",
                "timestamp": "2026-01-01T00:00:00Z",
                "message": "the prompt of the scenario",
            },
            {
                "step_id": 2,
                "source": "agent",
                "timestamp": "2026-01-01T00:00:01Z",
                "model_name": _MODEL,
                "message": "",
                "reasoning_content": "why the file is read first",
                "metrics": {"prompt_tokens": 100, "completion_tokens": 10, "cached_tokens": 60},
                "tool_calls": [
                    {
                        "tool_call_id": "call-1",
                        "function_name": "Read",
                        "arguments": {"file_path": "/project/notes.txt", "limit": 5},
                    }
                ],
                "observation": {
                    "results": [
                        {
                            "source_call_id": "call-1",
                            "content": "first line\nsecond line",
                            "extra": {"is_error": False},
                        }
                    ]
                },
            },
            {
                "step_id": 3,
                "source": "agent",
                "timestamp": "2026-01-01T00:00:02Z",
                "model_name": _MODEL,
                "message": "the file holds two lines",
                "metrics": {"prompt_tokens": 120, "completion_tokens": 8, "cached_tokens": 100},
            },
        ]
    }


def _scripted(**changes: Any) -> Scripted:
    values: dict[str, Any] = {
        "scenario": "tool-call",
        "file": "conformance/scenarios/claude-code/02-tool-call.json",
        "session": Path("session.jsonl"),
        "model": _MODEL,
        "agent_texts": ("the file holds two lines",),
        "other_texts": ("the prompt of the scenario",),
        "reasoning": ("why the file is read first",),
        "calls": (
            ScriptedCall(
                name="Read",
                arguments={"file_path": "/project/notes.txt"},
                result_holds="second line",
            ),
        ),
        "prompt_tokens": 220,
        "completion_tokens": 18,
        "cached_tokens": 160,
    }
    values.update(changes)
    return Scripted(**values)


def _change(function: Callable[[dict[str, Any]], object]) -> Callable[[dict[str, Any]], object]:
    """A planted change to a trajectory or a step, typed so each case can be one line."""
    return function


def _agent_step(trajectory: dict[str, Any], number: int) -> dict[str, Any]:
    return [step for step in trajectory["steps"] if step["source"] == "agent"][number]


def _call(trajectory: dict[str, Any]) -> dict[str, Any]:
    return _agent_step(trajectory, 0)["tool_calls"][0]


def _result(trajectory: dict[str, Any]) -> dict[str, Any]:
    return _agent_step(trajectory, 0)["observation"]["results"][0]


class TestCarried:
    def test_it_counts_what_holds_each_kind_of_value(self) -> None:
        assert carried(_trajectory()) == Carried(
            steps=3,
            steps_with_timestamp=3,
            agent_steps=2,
            agent_steps_with_content=2,
            agent_steps_with_text=1,
            agent_steps_with_model=2,
            agent_steps_with_tokens=2,
            other_steps=1,
            other_steps_with_text=1,
            tool_calls=1,
            tool_calls_with_name=1,
            tool_calls_with_result=1,
            tool_results=1,
            tool_results_with_content=1,
        )

    def test_two_trajectories_add_up(self) -> None:
        total = carried(_trajectory()) + carried(_trajectory())
        assert (total.steps, total.agent_steps_with_model, total.tool_calls) == (6, 4, 2)

    def test_a_message_of_parts_is_text(self) -> None:
        trajectory = _trajectory()
        _agent_step(trajectory, 1)["message"] = [{"type": "text", "text": "two lines"}]
        assert carried(trajectory).agent_steps_with_text == 1

    def test_a_healthy_set_misses_no_kind(self) -> None:
        assert missing_kinds(carried(_trajectory())) == []

    def test_an_empty_set_misses_nothing_it_could_hold(self) -> None:
        # Nothing could hold a value, so nothing is missing: the convert row says nothing
        # converted, and that is the finding.
        assert missing_kinds(Carried()) == []

    @pytest.mark.parametrize(
        ("lose", "said"),
        [
            (
                _change(lambda step: step.pop("timestamp")),
                "no step carries a timestamp, in 3 of them",
            ),
            (
                _change(lambda step: step.pop("model_name", None)),
                "no agent step names a model, in 2",
            ),
            (
                _change(lambda step: step.pop("metrics", None)),
                "no agent step carries token counts, in 2",
            ),
            (_change(lambda step: step.pop("tool_calls", None)), "no tool call has a result, in 0"),
        ],
    )
    def test_a_kind_every_step_lost_is_named(
        self, lose: Callable[[dict[str, Any]], object], said: str
    ) -> None:
        trajectory = _trajectory()
        for step in trajectory["steps"]:
            lose(step)
        found = missing_kinds(carried(trajectory))
        if said.endswith("in 0"):
            # With no tool call left there is nothing a result could be missing from.
            assert not any(line.startswith("no tool call") for line in found)
        else:
            assert any(line.startswith(said) for line in found), found

    def test_text_names_and_results_lost_everywhere_are_each_named(self) -> None:
        trajectory = _trajectory()
        for step in trajectory["steps"]:
            step["message"] = None
            step.pop("reasoning_content", None)
        _call(trajectory)["function_name"] = ""
        _result(trajectory)["content"] = None
        _result(trajectory)["source_call_id"] = "another-call"
        found = missing_kinds(carried(trajectory))
        for said in (
            "no agent step carries answer text",
            "no user or system step carries text",
            "no tool call names its tool",
            "no tool call has a result",
            "no tool result carries content",
        ):
            assert any(line.startswith(said) for line in found), (said, found)
        # The agent step still calls a tool, so it carries something.
        assert not any("text, reasoning or a tool call" in line for line in found)

    def test_one_step_that_holds_a_kind_is_enough(self) -> None:
        # The floor is for a whole set: a single session can end before its first answer.
        trajectory = _trajectory()
        _agent_step(trajectory, 0).pop("model_name")
        assert missing_kinds(carried(trajectory)) == []


class TestScripted:
    def test_a_trajectory_that_carries_the_script_has_no_problem(self) -> None:
        assert scripted_problems(_trajectory(), _scripted()) == []

    @pytest.mark.parametrize(
        ("lose", "said"),
        [
            (
                _change(lambda t: _agent_step(t, 1).update(message="")),
                "scripted answer 1 is in no step that should carry it",
            ),
            (
                _change(lambda t: t["steps"][0].update(message=None)),
                "scripted prompt or summary 1 is in no step that should carry it",
            ),
            (
                _change(lambda t: _agent_step(t, 0).pop("reasoning_content")),
                "scripted reasoning 1 is in no step that should carry it",
            ),
            (
                _change(lambda t: _call(t).update(function_name="Write")),
                "tool call 1 (`Read`) is in no step with the scripted name and arguments",
            ),
            (
                _change(lambda t: _call(t).update(arguments={"path": "/project/notes.txt"})),
                "tool call 1 (`Read`) is in no step with the scripted name and arguments",
            ),
            (
                _change(lambda t: _agent_step(t, 0).update(observation=None)),
                "tool call 1 (`Read`) has no result",
            ),
            (
                _change(lambda t: _result(t).update(content="")),
                "the result of tool call 1 (`Read`) carries no content",
            ),
            (
                _change(lambda t: _result(t).update(content="another file")),
                "the result of tool call 1 (`Read`) does not hold what the scenario says",
            ),
            (
                _change(lambda t: _result(t).update(extra={"is_error": True})),
                "the result of tool call 1 (`Read`) is not marked not failed",
            ),
            (
                _change(lambda t: _result(t).update(extra={})),
                "the result of tool call 1 (`Read`) is not marked not failed",
            ),
            (
                _change(lambda t: _agent_step(t, 1).update(model_name="another-model")),
                "1 of 2 agent step(s) do not name the scripted model `a-model`",
            ),
            (
                _change(lambda t: _agent_step(t, 0)["metrics"].update(prompt_tokens=None)),
                "`prompt_tokens` sums to 120 over the agent steps and the stand-in reported 220",
            ),
            (
                _change(lambda t: _agent_step(t, 1)["metrics"].update(completion_tokens=0)),
                "`completion_tokens` sums to 10 over the agent steps and the stand-in reported 18",
            ),
            (
                _change(lambda t: _agent_step(t, 1)["metrics"].pop("cached_tokens")),
                "`cached_tokens` sums to 60 over the agent steps and the stand-in reported 160",
            ),
        ],
    )
    def test_each_scripted_value_the_trajectory_lost_is_a_problem(
        self, lose: Callable[[dict[str, Any]], object], said: str
    ) -> None:
        trajectory = _trajectory()
        lose(trajectory)
        problems = scripted_problems(trajectory, _scripted())
        assert len(problems) == 1, problems
        assert problems[0].startswith(said), problems

    def test_an_answer_in_a_user_step_is_not_an_answer(self) -> None:
        trajectory = _trajectory()
        _agent_step(trajectory, 1)["source"] = "user"
        problems = scripted_problems(trajectory, _scripted())
        assert "scripted answer 1 is in no step that should carry it" in problems

    def test_two_scripted_answers_with_the_same_words_need_two_steps(self) -> None:
        twice = _scripted(agent_texts=("the file holds two lines", "the file holds two lines"))
        assert scripted_problems(_trajectory(), twice) == [
            "scripted answer 2 is in no step that should carry it"
        ]

    def test_two_scripted_calls_with_the_same_arguments_need_two_calls(self) -> None:
        call = _scripted().calls[0]
        problems = scripted_problems(_trajectory(), _scripted(calls=(call, call)))
        assert problems == [
            "tool call 2 (`Read`) is in no step with the scripted name and arguments"
        ]

    def test_a_call_the_stand_in_named_is_found_by_the_text_of_its_arguments(self) -> None:
        trajectory = _trajectory()
        _call(trajectory).update(function_name="exec_command", arguments={"cmd": "cat notes.txt"})
        shell = ScriptedCall(argument_text="cat notes.txt", result_holds="first line")
        assert scripted_problems(trajectory, _scripted(calls=(shell,))) == []
        other = ScriptedCall(argument_text="cat other.txt")
        assert scripted_problems(trajectory, _scripted(calls=(other,))) == [
            "tool call 1 is in no step with the scripted name and arguments"
        ]
        # A call whose name was lost is no call the script made.
        _call(trajectory)["function_name"] = ""
        assert scripted_problems(trajectory, _scripted(calls=(shell,))) != []

    def test_a_failing_tool_must_be_marked_failed(self) -> None:
        failing = ScriptedCall(name="Read", result_is_error=True)
        problems = scripted_problems(_trajectory(), _scripted(calls=(failing,)))
        assert problems == [
            "the result of tool call 1 (`Read`) is not marked failed (`extra.is_error`)"
        ]
        trajectory = _trajectory()
        _result(trajectory)["extra"] = {"is_error": True}
        assert scripted_problems(trajectory, _scripted(calls=(failing,))) == []

    def test_no_problem_quotes_a_scripted_value(self) -> None:
        trajectory = copy.deepcopy(_trajectory())
        for step in trajectory["steps"]:
            step["message"] = None
            step.pop("reasoning_content", None)
        scripted = _scripted()
        said = "\n".join(scripted_problems(trajectory, scripted))
        for text in (*scripted.agent_texts, *scripted.other_texts, *scripted.reasoning):
            assert text not in said

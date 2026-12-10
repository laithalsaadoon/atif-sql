# SPDX-License-Identifier: Apache-2.0

"""Whether a converted trajectory still carries the values its session held.

A release can rename a member the conversion reads, and the conversion then
converts cleanly and validates: the step is there, and its text, its model or
its token counts are not. Two readings of a trajectory look for that.

WHAT A TRAJECTORY CARRIES, :func:`carried`: counts of the steps, tool calls
and tool results that hold each kind of value (text, a model name, token
counts, a timestamp, a tool name, a result). :func:`missing_kinds` then
names every kind that a whole set of sessions holds nowhere: agent steps and
not one of them names a model, tool calls and not one has a name. One
session can end before its first answer; twenty that carry no answer text
between them were converted by something that reads the wrong member. This
reading needs nothing but the trajectories, so it runs over every source.

WHAT A SCRIPT PUT IN, :func:`scripted_problems`: a session recorded against
the stand-in holds exactly what its scenario scripted, so the trajectory is
asked for each scripted value back: every answer, prompt and reasoning text,
every tool call with its arguments and its result, the model, and the sums
of the token counts the stand-in reported.

Both speak in counts and in scenario and turn numbers. Neither puts text
from a session into what it returns.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, fields
from typing import TYPE_CHECKING, Any, Final, cast

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from atif_conformance.model import Scripted, ScriptedCall

_AGENT: Final = "agent"


@dataclass(frozen=True, slots=True)
class Carried:
    """How many steps, tool calls and tool results of a trajectory hold each kind of value."""

    steps: int = 0
    steps_with_timestamp: int = 0
    agent_steps: int = 0
    agent_steps_with_content: int = 0
    agent_steps_with_text: int = 0
    agent_steps_with_model: int = 0
    agent_steps_with_tokens: int = 0
    other_steps: int = 0
    other_steps_with_text: int = 0
    tool_calls: int = 0
    tool_calls_with_name: int = 0
    tool_calls_with_result: int = 0
    tool_results: int = 0
    tool_results_with_content: int = 0

    def __add__(self, other: Carried) -> Carried:
        """The counts of two trajectories together."""
        return Carried(
            **{
                item.name: getattr(self, item.name) + getattr(other, item.name)
                for item in fields(self)
            }
        )


#: Each kind of value a set of sessions has to hold somewhere: the count of what could hold
#: it, the count of what does, and how a finding words it.
_KINDS: Final[tuple[tuple[str, str, str], ...]] = (
    ("steps", "steps_with_timestamp", "no step carries a timestamp"),
    (
        "agent_steps",
        "agent_steps_with_content",
        "no agent step carries text, reasoning or a tool call",
    ),
    ("agent_steps", "agent_steps_with_text", "no agent step carries answer text"),
    ("agent_steps", "agent_steps_with_model", "no agent step names a model"),
    ("agent_steps", "agent_steps_with_tokens", "no agent step carries token counts"),
    ("other_steps", "other_steps_with_text", "no user or system step carries text"),
    ("tool_calls", "tool_calls_with_name", "no tool call names its tool"),
    ("tool_calls", "tool_calls_with_result", "no tool call has a result"),
    ("tool_results", "tool_results_with_content", "no tool result carries content"),
)


def _objects(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [item for item in cast("list[Any]", value) if isinstance(item, dict)]


def _text(value: object) -> str:
    """A step's ``message`` or a result's ``content`` as text: ATIF allows text or parts."""
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    return json.dumps(value, ensure_ascii=False)


def _results(step: Mapping[str, Any]) -> list[dict[str, Any]]:
    observation = step.get("observation")
    return _objects(observation.get("results")) if isinstance(observation, dict) else []


def _count(metrics: object, key: str) -> int:
    value = metrics.get(key) if isinstance(metrics, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _steps(trajectory: Mapping[str, Any]) -> list[dict[str, Any]]:
    return _objects(trajectory.get("steps"))


def carried(trajectory: Mapping[str, Any]) -> Carried:
    """What one trajectory carries, in counts."""
    counts = dict.fromkeys((item.name for item in fields(Carried)), 0)
    for step in _steps(trajectory):
        counts["steps"] += 1
        counts["steps_with_timestamp"] += step.get("timestamp") is not None
        text = bool(_text(step.get("message")).strip())
        calls = _objects(step.get("tool_calls"))
        results = _results(step)
        answered = {result.get("source_call_id") for result in results}
        if step.get("source") == _AGENT:
            metrics = step.get("metrics")
            model = step.get("model_name")
            counts["agent_steps"] += 1
            counts["agent_steps_with_text"] += text
            counts["agent_steps_with_content"] += bool(
                text or calls or _text(step.get("reasoning_content")).strip()
            )
            counts["agent_steps_with_model"] += isinstance(model, str) and bool(model)
            counts["agent_steps_with_tokens"] += (
                _count(metrics, "prompt_tokens") + _count(metrics, "completion_tokens") > 0
            )
        else:
            counts["other_steps"] += 1
            counts["other_steps_with_text"] += text
        counts["tool_calls"] += len(calls)
        counts["tool_calls_with_name"] += sum(
            1
            for call in calls
            if isinstance(call.get("function_name"), str) and call["function_name"]
        )
        counts["tool_calls_with_result"] += sum(
            1 for call in calls if call.get("tool_call_id") in answered
        )
        counts["tool_results"] += len(results)
        counts["tool_results_with_content"] += sum(
            1 for result in results if _text(result.get("content")).strip()
        )
    return Carried(**counts)


def missing_kinds(total: Carried) -> list[str]:
    """Every kind of value a set's trajectories could hold and hold nowhere."""
    return [
        f"{wording}, in {getattr(total, could)} of them"
        for could, does, wording in _KINDS
        if getattr(total, could) and not getattr(total, does)
    ]


def _holds(arguments: object, call: ScriptedCall) -> bool:
    if not isinstance(arguments, dict):
        return False
    held = cast("dict[str, Any]", arguments)
    if any(held.get(key) != value for key, value in call.arguments.items()):
        return False
    if call.argument_text is None:
        return True
    return any(call.argument_text in _text(value) for value in held.values())


def _result_problem(named: str, call: ScriptedCall, result: Mapping[str, Any] | None) -> str | None:
    """What is wrong with the result the trajectory holds for one scripted call, or ``None``."""
    if result is None:
        return f"{named} has no result"
    content = _text(result.get("content"))
    extra = result.get("extra")
    failed = extra.get("is_error") if isinstance(extra, dict) else None
    problem = None
    if not content.strip():
        problem = f"the result of {named} carries no content"
    elif call.result_holds is not None and call.result_holds not in content:
        problem = f"the result of {named} does not hold what the scenario says it prints"
    elif failed is not call.result_is_error:
        wanted = "failed" if call.result_is_error else "not failed"
        problem = f"the result of {named} is not marked {wanted} (`extra.is_error`)"
    return problem


def _call_problem(
    number: int, call: ScriptedCall, steps: Sequence[Mapping[str, Any]], taken: set[int]
) -> str | None:
    """What is wrong with how the trajectory carries one scripted call, or ``None``.

    ``taken`` are the calls earlier scripted calls were matched with, so two
    scripted calls with one name and the same arguments need two calls.
    """
    named = f"tool call {number}" + (f" (`{call.name}`)" if call.name else "")
    for step in steps:
        results = {result.get("source_call_id"): result for result in _results(step)}
        for found in _objects(step.get("tool_calls")):
            name = found.get("function_name")
            matches = (
                id(found) not in taken
                and isinstance(name, str)
                and bool(name)
                and call.name in (None, name)
                and _holds(found.get("arguments"), call)
            )
            if matches:
                taken.add(id(found))
                return _result_problem(named, call, results.get(found.get("tool_call_id")))
    return f"{named} is in no step with the scripted name and arguments"


def _unheld(wanted: Iterable[str], held: Sequence[str]) -> list[int]:
    """The 1-based positions of ``wanted`` texts that no text of ``held`` contains.

    Each held text answers for one wanted text, so two scripted answers with
    the same words need two steps.
    """
    free = list(held)
    missing: list[int] = []
    for number, text in enumerate(wanted, start=1):
        match = next((index for index, candidate in enumerate(free) if text in candidate), None)
        if match is None:
            missing.append(number)
        else:
            del free[match]
    return missing


def scripted_problems(trajectory: Mapping[str, Any], scripted: Scripted) -> list[str]:
    """Every scripted value the trajectory of a recorded session does not carry."""
    steps = _steps(trajectory)
    agent = [step for step in steps if step.get("source") == _AGENT]
    others = [step for step in steps if step.get("source") != _AGENT]
    problems: list[str] = []

    def numbered(kind: str, missing: list[int]) -> None:
        if missing:
            listed = ", ".join(str(number) for number in missing)
            problems.append(f"scripted {kind} {listed} is in no step that should carry it")

    numbered(
        "answer",
        _unheld(scripted.agent_texts, [_text(step.get("message")) for step in agent]),
    )
    numbered(
        "prompt or summary",
        _unheld(scripted.other_texts, [_text(step.get("message")) for step in others]),
    )
    numbered(
        "reasoning",
        _unheld(scripted.reasoning, [_text(step.get("reasoning_content")) for step in agent]),
    )
    taken: set[int] = set()
    for number, call in enumerate(scripted.calls, start=1):
        problem = _call_problem(number, call, steps, taken)
        if problem is not None:
            problems.append(problem)
    models = {step.get("model_name") for step in agent}
    if models != {scripted.model}:
        problems.append(
            f"{sum(1 for step in agent if step.get('model_name') != scripted.model)} of "
            f"{len(agent)} agent step(s) do not name the scripted model `{scripted.model}`"
        )
    for key, wanted in (
        ("prompt_tokens", scripted.prompt_tokens),
        ("completion_tokens", scripted.completion_tokens),
        ("cached_tokens", scripted.cached_tokens),
    ):
        found = sum(_count(step.get("metrics"), key) for step in agent)
        if found != wanted:
            problems.append(
                f"`{key}` sums to {found} over the agent steps and the stand-in reported {wanted}"
            )
    return problems


__all__ = ["Carried", "carried", "missing_kinds", "scripted_problems"]

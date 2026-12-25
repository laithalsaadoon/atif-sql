# SPDX-License-Identifier: Apache-2.0

"""What must agree between a stored trajectory and the rows the views give for it.

The lake's own verifier compares the lake with what the loader read, so it
can't see a column mapping that loses something on the way in: both sides
would lose it alike. These facts are taken twice instead, once from the
ATIF document with plain Python and once through the views with SQL:

* steps: how many, how many per source, how many distinct ids, how many
  carry a timestamp; how many carry a message and a model name, and what
  those are;
* tokens: the sums of prompt, completion and cached tokens over the steps;
* tool calls: how many, how many carry a name and arguments, what the names
  and call ids are, and how many argument members there are;
* tool results: how many, how many carry content, what the text ones hold,
  which call each answers, how many are marked failed and not failed, and
  their exit codes;
* the session row: the agent's name and version, the model, the step counts
  the ``sessions`` view derives, and the session's cost.

A document's steps are its own and those of every subagent trajectory
embedded in it: the lake keeps an embedded trajectory as a trajectory of the
same session, and the views read the session's steps as one sequence.

WHAT A VALUE IS COMPARED AS. A count catches a column that came out NULL.
It does not catch a column that reads the wrong member, so the values
themselves are compared, as a digest: the MD5 of every value, sorted and
hashed once more, computed here from the document and in SQL from the view.
Two digests agree only when the view holds exactly the values the document
does, and neither digest says what a value was. Every fact is therefore a
count, a name the agent block carries, or a digest, never text from a
session.

A digest is not taken for a session that holds a string Python and DuckDB
may encode differently (a NUL character or an unpaired surrogate):
:func:`uncompared` counts those sessions, so a caller can say how many were
left out. No view has a column for a step's reasoning, so reasoning is not
among the facts.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, cast

if TYPE_CHECKING:
    from collections.abc import Mapping

    import duckdb

#: The kinds a fact belongs to; a leg maps each to the code that carries it.
STEPS: Final = "steps"
TOKENS: Final = "tokens"
TOOL_CALLS: Final = "tool calls"
TOOL_RESULTS: Final = "tool results"
SESSION: Final = "session"

_STEP_FACTS: Final = (
    ("steps", STEPS),
    ("distinct step ids", STEPS),
    ("agent steps", STEPS),
    ("user steps", STEPS),
    ("system steps", STEPS),
    ("steps with a timestamp", STEPS),
    ("prompt tokens", TOKENS),
    ("completion tokens", TOKENS),
    ("cached tokens", TOKENS),
    ("steps with a message", STEPS),
    ("message digest", STEPS),
    ("steps with a model", STEPS),
    ("model name digest", STEPS),
)


def _digest_sql(expression: str, condition: str | None = None) -> str:
    """SQL for the digest of ``expression`` over a group: see :func:`digest`."""
    where = f"{expression} IS NOT NULL" + (f" AND {condition}" if condition else "")
    return (
        f"md5(coalesce(string_agg(md5({expression}), '' ORDER BY md5({expression})) "
        f"FILTER (WHERE {where}), ''))"
    )


_STEPS_SQL: Final = f"""
    SELECT session_id,
           count(*),
           count(DISTINCT step_id),
           count(*) FILTER (WHERE source = 'agent'),
           count(*) FILTER (WHERE source = 'user'),
           count(*) FILTER (WHERE source = 'system'),
           count(ts),
           coalesce(sum(prompt_tokens), 0),
           coalesce(sum(completion_tokens), 0),
           coalesce(sum(cached_tokens), 0),
           count(*) FILTER (WHERE message IS NOT NULL AND message <> ''),
           {_digest_sql("message", "message <> ''")},
           count(*) FILTER (WHERE model_name IS NOT NULL AND model_name <> ''),
           {_digest_sql("model_name", "model_name <> ''")}
    FROM steps GROUP BY session_id
"""  # noqa: S608 - fixed column names, no input

_SESSION_FACTS: Final = (
    ("agent", SESSION),
    ("agent version", SESSION),
    ("model", SESSION),
    ("steps counted by `sessions`", SESSION),
    ("agent steps counted by `sessions`", SESSION),
    ("cost", SESSION),
)
_SESSIONS_SQL: Final = """
    SELECT session_id, agent, agent_version, model_name, step_count, agent_steps, total_cost_usd
    FROM sessions
"""

_CALL_FACTS: Final = (
    (TOOL_CALLS, TOOL_CALLS),
    ("tool calls with a name", TOOL_CALLS),
    ("tool name digest", TOOL_CALLS),
    ("tool call id digest", TOOL_CALLS),
    ("tool calls with arguments", TOOL_CALLS),
    ("argument members", TOOL_CALLS),
)
_CALLS_SQL: Final = f"""
    SELECT session_id,
           count(*),
           count(*) FILTER (WHERE tool_name IS NOT NULL AND tool_name <> ''),
           {_digest_sql("tool_name", "tool_name <> ''")},
           {_digest_sql("tool_use_id")},
           count(*) FILTER (WHERE tool_input IS NOT NULL AND json_type(tool_input) <> 'NULL'),
           coalesce(sum(CASE WHEN json_type(tool_input) = 'OBJECT'
                             THEN len(json_keys(tool_input)) END), 0)
    FROM tool_calls GROUP BY session_id
"""  # noqa: S608 - fixed column names, no input

_TEXT_CONTENT: Final = "json_extract_string(content, '$')"
_RESULT_FACTS: Final = (
    (TOOL_RESULTS, TOOL_RESULTS),
    ("tool results with content", TOOL_RESULTS),
    ("text result digest", TOOL_RESULTS),
    ("result call id digest", TOOL_RESULTS),
    ("results marked failed", TOOL_RESULTS),
    ("results marked not failed", TOOL_RESULTS),
    ("results with an exit code", TOOL_RESULTS),
    ("exit code sum", TOOL_RESULTS),
)
_RESULTS_SQL: Final = f"""
    SELECT session_id,
           count(*),
           count(*) FILTER (WHERE content IS NOT NULL AND json_type(content) <> 'NULL'),
           {_digest_sql(_TEXT_CONTENT, "json_type(content) = 'VARCHAR'")},
           {_digest_sql("tool_use_id")},
           count(*) FILTER (WHERE is_error),
           count(*) FILTER (WHERE NOT is_error),
           count(exit_code),
           coalesce(sum(exit_code), 0)
    FROM tool_results GROUP BY session_id
"""  # noqa: S608 - fixed column names, no input

#: What separates the text parts of a message that is a list, in the ``steps`` view.
_PART_SEPARATOR: Final = "\n\n"


@dataclass(frozen=True, slots=True)
class Disagreement:
    """One fact a trajectory and its rows differ on."""

    session_id: str
    kind: str
    message: str


def _members(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [item for item in cast("list[Any]", value) if isinstance(item, dict)]


def _token_sum(steps: list[dict[str, Any]], key: str) -> int:
    total = 0
    for step in steps:
        metrics = step.get("metrics")
        value = metrics.get(key) if isinstance(metrics, dict) else None
        if isinstance(value, int) and not isinstance(value, bool):
            total += value
    return total


def _comparable(text: str) -> bool:
    """Whether Python and DuckDB hold ``text`` as the same bytes."""
    if "\x00" in text:
        return False
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def digest(values: list[str]) -> str | None:
    """One digest for a bag of strings: the MD5 of their sorted MD5s.

    ``None`` when a value can't be compared across Python and DuckDB.
    """
    if not all(_comparable(value) for value in values):
        return None
    each = sorted(hashlib.md5(value.encode("utf-8")).hexdigest() for value in values)  # noqa: S324 - a checksum, not a secret
    return hashlib.md5("".join(each).encode("ascii")).hexdigest()  # noqa: S324 - a checksum


def _message_text(message: object) -> str | None:
    """A step's message as the ``steps`` view flattens it: text, or the text parts joined."""
    if isinstance(message, str):
        return message
    if isinstance(message, list):
        texts: list[str] = [
            text
            for part in _members(cast("list[Any]", message))
            if isinstance(text := part.get("text"), str)
        ]
        return _PART_SEPARATOR.join(texts)
    return None


def _strings(values: list[object]) -> list[str]:
    return [value for value in values if isinstance(value, str) and value]


def _step_values(steps: list[dict[str, Any]]) -> dict[str, object]:
    messages = _strings([_message_text(step.get("message")) for step in steps])
    models = _strings([step.get("model_name") for step in steps])
    return {
        "steps with a message": len(messages),
        "message digest": digest(messages),
        "steps with a model": len(models),
        "model name digest": digest(models),
    }


def _call_values(calls: list[dict[str, Any]]) -> dict[str, object]:
    names = _strings([call.get("function_name") for call in calls])
    arguments = [call.get("arguments") for call in calls]
    return {
        TOOL_CALLS: len(calls),
        "tool calls with a name": len(names),
        "tool name digest": digest(names),
        "tool call id digest": digest(
            [value for call in calls if isinstance(value := call.get("tool_call_id"), str)]
        ),
        "tool calls with arguments": sum(1 for value in arguments if value is not None),
        "argument members": sum(
            len(cast("dict[str, Any]", value)) for value in arguments if isinstance(value, dict)
        ),
    }


def _flag(result: dict[str, Any], key: str) -> object:
    extra = result.get("extra")
    return cast("dict[str, Any]", extra).get(key) if isinstance(extra, dict) else None


def _result_values(results: list[dict[str, Any]]) -> dict[str, object]:
    codes = [
        code
        for result in results
        if isinstance(code := _flag(result, "exit_code"), int) and not isinstance(code, bool)
    ]
    return {
        TOOL_RESULTS: len(results),
        "tool results with content": sum(
            1 for result in results if result.get("content") is not None
        ),
        "text result digest": digest(
            [value for result in results if isinstance(value := result.get("content"), str)]
        ),
        "result call id digest": digest(
            [value for result in results if isinstance(value := result.get("source_call_id"), str)]
        ),
        "results marked failed": sum(1 for result in results if _flag(result, "is_error") is True),
        "results marked not failed": sum(
            1 for result in results if _flag(result, "is_error") is False
        ),
        "results with an exit code": len(codes),
        "exit code sum": sum(codes),
    }


def _session_steps(trajectory: Mapping[str, Any]) -> list[dict[str, Any]]:
    """A trajectory's steps, then those of every subagent trajectory embedded in it, at any depth.

    The lake holds an embedded ``subagent_trajectories`` entry as a trajectory
    of the same session, and the ``steps`` view numbers a session's steps as
    one sequence, so the embedded steps are the session's too.
    """
    steps = _members(trajectory.get("steps"))
    for embedded in _members(trajectory.get("subagent_trajectories")):
        steps.extend(_session_steps(embedded))
    return steps


def trajectory_facts(trajectory: Mapping[str, Any]) -> dict[str, object]:
    """The facts as the ATIF document states them."""
    own = _members(trajectory.get("steps"))
    steps = _session_steps(trajectory)
    agent = trajectory.get("agent")
    agent = agent if isinstance(agent, dict) else {}
    final_metrics = trajectory.get("final_metrics")
    sources = [step.get("source") for step in steps]
    calls = [call for step in steps for call in _members(step.get("tool_calls"))]
    results: list[dict[str, Any]] = []
    for step in steps:
        observation = step.get("observation")
        if isinstance(observation, dict):
            results.extend(_members(observation.get("results")))
    return {
        "steps": len(steps),
        # A step id is distinct inside its trajectory; each embedded step
        # is one more in the session's own numbering.
        "distinct step ids": len({step.get("step_id") for step in own}) + len(steps) - len(own),
        "agent steps": sources.count("agent"),
        "user steps": sources.count("user"),
        "system steps": sources.count("system"),
        "steps with a timestamp": sum(1 for step in steps if step.get("timestamp") is not None),
        "prompt tokens": _token_sum(steps, "prompt_tokens"),
        "completion tokens": _token_sum(steps, "completion_tokens"),
        "cached tokens": _token_sum(steps, "cached_tokens"),
        **_step_values(steps),
        **_call_values(calls),
        **_result_values(results),
        "agent": agent.get("name"),
        "agent version": agent.get("version"),
        "model": agent.get("model_name"),
        "steps counted by `sessions`": len(steps),
        "agent steps counted by `sessions`": sources.count("agent"),
        "cost": final_metrics.get("total_cost_usd") if isinstance(final_metrics, dict) else None,
    }


def _row_facts(connection: duckdb.DuckDBPyConnection) -> dict[str, dict[str, object]]:
    """The same facts per session id, as the views give them."""
    facts: dict[str, dict[str, object]] = {}
    for row in connection.execute(_SESSIONS_SQL).fetchall():
        names = (name for name, _kind in _SESSION_FACTS)
        facts[str(row[0])] = dict(zip(names, row[1:], strict=True))
    for row in connection.execute(_STEPS_SQL).fetchall():
        names = (name for name, _kind in _STEP_FACTS)
        facts.setdefault(str(row[0]), {}).update(zip(names, row[1:], strict=True))
    for sql, described in ((_CALLS_SQL, _CALL_FACTS), (_RESULTS_SQL, _RESULT_FACTS)):
        for row in connection.execute(sql).fetchall():
            names = (name for name, _kind in described)
            facts.setdefault(str(row[0]), {}).update(zip(names, row[1:], strict=True))
    return facts


_ALL_FACTS: Final = (*_STEP_FACTS, *_CALL_FACTS, *_RESULT_FACTS)

#: The digest of no value at all.
_EMPTY_DIGEST: Final = hashlib.md5(b"").hexdigest()  # noqa: S324 - a checksum, not a secret

#: What a view gives for a session it has no row for: nothing counted, and no value.
_ABSENT: Final[dict[str, object]] = {
    name: _EMPTY_DIGEST if name.endswith("digest") else 0 for name, _kind in _ALL_FACTS
}

_KINDS: Final[dict[str, str]] = {**dict(_ALL_FACTS), **dict(_SESSION_FACTS)}


def _same(expected: object, actual: object) -> bool:
    if isinstance(expected, float) and isinstance(actual, (int, float)):
        return math.isclose(expected, float(actual), rel_tol=1e-9, abs_tol=1e-12)
    return expected == actual


def _uncompared(name: str, expected: object) -> bool:
    """Whether a fact is a digest that could not be taken from the document."""
    return expected is None and name.endswith("digest")


def uncompared(trajectories: Mapping[str, Mapping[str, Any]]) -> int:
    """How many trajectories hold a string no digest was taken of."""
    return sum(
        1
        for trajectory in trajectories.values()
        if any(_uncompared(name, value) for name, value in trajectory_facts(trajectory).items())
    )


def disagreements(
    connection: duckdb.DuckDBPyConnection, trajectories: Mapping[str, Mapping[str, Any]]
) -> list[Disagreement]:
    """Every fact on which a stored trajectory and its rows differ, session by session."""
    rows = _row_facts(connection)
    found: list[Disagreement] = []
    for session_id, trajectory in trajectories.items():
        row = rows.get(session_id)
        if row is None or "agent" not in row:
            found.append(Disagreement(session_id, SESSION, "the `sessions` view has no row for it"))
            continue
        actual = {**_ABSENT, **row}
        found.extend(
            Disagreement(
                session_id,
                _KINDS[name],
                f"{name}: {expected!r} in the trajectory, {actual.get(name)!r} in the rows",
            )
            for name, expected in trajectory_facts(trajectory).items()
            if not _uncompared(name, expected) and not _same(expected, actual.get(name))
        )
    unexpected = sorted(set(rows) - set(trajectories))
    found.extend(
        Disagreement(session_id, SESSION, "the views hold rows for it and the corpus no trajectory")
        for session_id in unexpected
    )
    return found


__all__ = [
    "SESSION",
    "STEPS",
    "TOKENS",
    "TOOL_CALLS",
    "TOOL_RESULTS",
    "Disagreement",
    "digest",
    "disagreements",
    "trajectory_facts",
    "uncompared",
]

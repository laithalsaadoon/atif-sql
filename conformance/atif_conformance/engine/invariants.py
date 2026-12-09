# SPDX-License-Identifier: Apache-2.0

"""What must agree between a stored trajectory and the rows the views give for it.

The lake's own verifier compares the lake with what the loader read, so it
can't see a column mapping that loses something on the way in: both sides
would lose it alike. These facts are counted twice instead, once from the
ATIF document with plain Python and once through the views with SQL:

* steps: how many, how many per source, how many distinct ids, how many
  carry a timestamp;
* tokens: the sums of prompt, completion and cached tokens over the steps;
* tool calls and tool results: how many;
* the session row: the agent's name and version, the model, the step counts
  the ``sessions`` view derives, and the session's cost.

Every fact is a count or a name, never text from a session.
"""

from __future__ import annotations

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
)
_STEPS_SQL: Final = """
    SELECT session_id,
           count(*),
           count(DISTINCT step_id),
           count(*) FILTER (WHERE source = 'agent'),
           count(*) FILTER (WHERE source = 'user'),
           count(*) FILTER (WHERE source = 'system'),
           count(ts),
           coalesce(sum(prompt_tokens), 0),
           coalesce(sum(completion_tokens), 0),
           coalesce(sum(cached_tokens), 0)
    FROM steps GROUP BY session_id
"""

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

_CALLS_SQL: Final = "SELECT session_id, count(*) FROM tool_calls GROUP BY session_id"
_RESULTS_SQL: Final = "SELECT session_id, count(*) FROM tool_results GROUP BY session_id"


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


def trajectory_facts(trajectory: Mapping[str, Any]) -> dict[str, object]:
    """The facts as the ATIF document states them."""
    steps = _members(trajectory.get("steps"))
    agent = trajectory.get("agent")
    agent = agent if isinstance(agent, dict) else {}
    final_metrics = trajectory.get("final_metrics")
    sources = [step.get("source") for step in steps]
    results = 0
    for step in steps:
        observation = step.get("observation")
        if isinstance(observation, dict):
            results += len(_members(observation.get("results")))
    return {
        "steps": len(steps),
        "distinct step ids": len({step.get("step_id") for step in steps}),
        "agent steps": sources.count("agent"),
        "user steps": sources.count("user"),
        "system steps": sources.count("system"),
        "steps with a timestamp": sum(1 for step in steps if step.get("timestamp") is not None),
        "prompt tokens": _token_sum(steps, "prompt_tokens"),
        "completion tokens": _token_sum(steps, "completion_tokens"),
        "cached tokens": _token_sum(steps, "cached_tokens"),
        TOOL_CALLS: sum(len(_members(step.get("tool_calls"))) for step in steps),
        TOOL_RESULTS: results,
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
    for sql, name in ((_CALLS_SQL, TOOL_CALLS), (_RESULTS_SQL, TOOL_RESULTS)):
        for session_id, count in connection.execute(sql).fetchall():
            facts.setdefault(str(session_id), {})[name] = count
    return facts


#: What a view gives for a session it has no row for.
_ABSENT: Final[dict[str, object]] = {
    **dict.fromkeys((name for name, _kind in _STEP_FACTS), 0),
    TOOL_CALLS: 0,
    TOOL_RESULTS: 0,
}

_KINDS: Final[dict[str, str]] = {
    **dict(_STEP_FACTS),
    **dict(_SESSION_FACTS),
    TOOL_CALLS: TOOL_CALLS,
    TOOL_RESULTS: TOOL_RESULTS,
}


def _same(expected: object, actual: object) -> bool:
    if isinstance(expected, float) and isinstance(actual, (int, float)):
        return math.isclose(expected, float(actual), rel_tol=1e-9, abs_tol=1e-12)
    return expected == actual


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
            if not _same(expected, actual.get(name))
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
    "disagreements",
    "trajectory_facts",
]

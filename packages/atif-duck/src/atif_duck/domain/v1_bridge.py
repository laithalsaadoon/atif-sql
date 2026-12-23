# SPDX-License-Identifier: Apache-2.0

"""THE V1 INGESTION PATH: what atif-sql's ATIF v1 conventions become in ATIF v2.

A session an earlier version of the converter stored is an ATIF-v1.7
trajectory, and so is a v1 file from another tool; the lake's base is ATIF
v2. A v1 trajectory reaches the lake through the official SDK's
``upgrade_v1``, which is lossless: it keeps every ``extra`` payload verbatim
under ``extensions["com.harborframework.v1"]``. It cannot know what this
project put in those payloads, so on its own it leaves the typed v2 fields
empty: one flat trajectory, no error flag, no stop reason, no event ids. The
two passes here sit on either side of that call
(:func:`atif_duck.infrastructure.atif_documents.records_from_v1`), and both
are pure functions over JSON:

* :func:`embed_inlined_subagents`, BEFORE the upgrade, on the v1 document. The
  converter inlines a subagent's steps into its parent's flat step list, each
  marked ``extra.agent_id``, and declares the subagents in
  ``trajectory.extra.subagents``. This re-expresses them the way ATIF-v1.7
  itself does: each declared subagent's steps become an embedded
  ``subagent_trajectories`` entry, referenced from the result of the tool call
  that spawned it. The SDK then emits one v2 trajectory per subagent with its
  lineage filled (``parent_trajectory_id``, ``parent_reason: "subagent"``,
  ``parent_action_id``, ``parent_step_id``, ``trajectory_depth``). A subagent
  that a subagent spawned is embedded in that subagent's trajectory.
* :func:`promote_v1_extras`, AFTER the upgrade, on the v2 records. It copies
  what the converter recorded in ``extra`` into the typed v2 field that
  carries the same fact: ``is_error`` to ``Action.errored``, ``exit_code`` to
  ``canonical.shell_command.exit_code`` (or ``script_exec``), ``stop_reason``
  to ``Step.stop_reason``, ``source_uuids`` to ``Step.event_ids``,
  ``is_compact_summary`` to ``Step.compaction``, ``nested_in`` to
  ``Action.parent_action_id``, and the agent's working directory and branch
  to ``Trajectory.environments``. Nothing is removed from the v1 extension:
  the compatibility views read a column from it first, so a session reads
  back exactly as it did.

A step's number changes when its subagent's steps leave the flat list, and
every stored reference to a step (``atif://...#<from>-<to>``) uses the old
number. The first pass records it and the second moves it to
``Step.extensions[EXTENSION_NAMESPACE]``, where the row builder reads it
(:data:`atif_duck.domain.spine_rows.SESSION_STEP_ID_KEY`).

This path stays once the converter writes v2 itself: a third party's v1 file
goes through it too, and the passes do nothing to a document that carries
none of these conventions.

Pure functions over JSON values: no SDK import, no I/O.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

from atif_duck.domain.spine import EXTENSION_NAMESPACE, V1_NAMESPACE
from atif_duck.domain.spine_rows import SESSION_STEP_ID_KEY

#: The ``Step.extra`` key the first pass records a step's flat-list number
#: under, until the second pass moves it out of the v1 extension.
INLINE_STEP_ID_KEY: Final = "atif_sql_inline_step_id"

#: How a provider's stop reason reads in ATIF v2's vocabulary. A value outside
#: this table is left in the v1 extension and ``Step.stop_reason`` stays unset.
STOP_REASONS: dict[str, str] = {
    "tool_use": "tools",
    "end_turn": "completed",
    "stop_sequence": "completed",
    "stop": "completed",
    "max_tokens": "max_tokens",
    "refusal": "refused",
    "model_context_window_exceeded": "context_limit",
}

#: The canonical kinds that carry a process exit code.
_EXIT_CODE_KINDS: tuple[str, ...] = ("shell_command", "script_exec")


def subagent_trajectory_id(session_id: str, agent_id: str) -> str:
    """The trajectory id of a subagent: the form the SDK's Claude Code adapter writes."""
    return f"{session_id}#sub-{agent_id}"


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _renumber(steps: list[dict[str, Any]]) -> None:
    """Number ``steps`` from 1, each keeping its flat-list number in a ``extra`` of its own."""
    for number, step in enumerate(steps, start=1):
        extra = step.get("extra")
        step["extra"] = {
            **(extra if isinstance(extra, Mapping) else {}),
            INLINE_STEP_ID_KEY: step.get("step_id"),
        }
        step["step_id"] = number


def _call_owner(steps: Sequence[Mapping[str, Any]], call_id: object) -> dict[str, Any] | None:
    for step in steps:
        calls = step.get("tool_calls")
        if not isinstance(calls, list) or not isinstance(step, dict):
            continue
        if any(isinstance(call, Mapping) and call.get("tool_call_id") == call_id for call in calls):
            return step
    return None


def _add_reference(owner: dict[str, Any], call_id: object, reference: dict[str, Any]) -> None:
    """Name a subagent trajectory from the result of the call that spawned it.

    ``owner`` is a step this module copied. Its observation, the result list
    and the one result that changes are the caller's still, so each is
    replaced by a copy that holds the reference; nothing the caller handed in
    is written to.
    """
    observation = owner.get("observation")
    results = observation.get("results") if isinstance(observation, Mapping) else None
    listed: list[Any] = list(results) if isinstance(results, list) else []
    at = next(
        (
            index
            for index, result in enumerate(listed)
            if isinstance(result, Mapping) and result.get("source_call_id") == call_id
        ),
        None,
    )
    result: dict[str, Any] = {"source_call_id": call_id} if at is None else dict(listed[at])
    references = result.get("subagent_trajectory_ref")
    result["subagent_trajectory_ref"] = [
        *(references if isinstance(references, list) else []),
        reference,
    ]
    if at is None:
        listed.append(result)
    else:
        listed[at] = result
    owner["observation"] = {
        **(observation if isinstance(observation, Mapping) else {}),
        "results": listed,
    }


def embed_inlined_subagents(trajectory: Mapping[str, Any]) -> dict[str, Any]:
    """``trajectory`` with each declared subagent's inlined steps as an embedded v1.7 trajectory.

    Returns a new document; ``trajectory`` is left as it was. The copy is
    shallow where it can be: a step's messages, tool calls and results, which
    are most of a session's bytes, are shared with ``trajectory``, and only
    the containers this function writes to are its own (the document, each
    step it renumbers, a step's ``extra``, the observation a reference is
    added to). A document that declares no subagent, or whose declared
    subagents have no step, comes back unchanged apart from being a copy. A
    step whose ``agent_id`` no declaration names stays where it is.
    """
    document = dict(trajectory)
    declared = _mapping(document.get("extra")).get("subagents")
    steps = document.get("steps")
    session_id = document.get("session_id")
    if (
        not isinstance(declared, list)
        or not isinstance(steps, list)
        or not isinstance(session_id, str)
    ):
        return document
    known: dict[str, Mapping[str, Any]] = {
        entry["agent_id"]: entry
        for entry in declared
        if isinstance(entry, Mapping) and isinstance(entry.get("agent_id"), str)
    }
    if not any(
        isinstance(step, Mapping) and _mapping(step.get("extra")).get("agent_id") in known
        for step in steps
    ):
        return document
    main: list[dict[str, Any]] = []
    by_agent: dict[str, list[dict[str, Any]]] = {}
    for original in steps:
        if not isinstance(original, dict):
            continue
        step: dict[str, Any] = dict(original)
        agent_id = _mapping(step.get("extra")).get("agent_id")
        if isinstance(agent_id, str) and agent_id in known:
            by_agent.setdefault(agent_id, []).append(step)
        else:
            main.append(step)

    agent = _mapping(document.get("agent"))
    embedded: dict[str, dict[str, Any]] = {}
    for agent_id, agent_steps in by_agent.items():
        meta = known[agent_id]
        model_name = next(
            (step["model_name"] for step in agent_steps if isinstance(step.get("model_name"), str)),
            agent.get("model_name"),
        )
        child_agent: dict[str, Any] = {
            "name": agent.get("name"),
            "version": agent.get("version", "unknown"),
            "extra": {
                key: meta[key]
                for key in (
                    "agent_id",
                    "agent_type",
                    "description",
                    "link_source",
                    "spawn_depth",
                    "parent_agent_id",
                )
                if meta.get(key) is not None
            },
        }
        if isinstance(model_name, str):
            child_agent["model_name"] = model_name
        embedded[agent_id] = {
            "schema_version": document.get("schema_version"),
            "session_id": session_id,
            "trajectory_id": subagent_trajectory_id(session_id, agent_id),
            "agent": child_agent,
            "steps": agent_steps,
        }

    # Where each subagent hangs: under the trajectory that holds the call that
    # spawned it, the root when no step holds that call.
    children: dict[str | None, list[str]] = {}
    for agent_id in embedded:
        call_id = known[agent_id].get("parent_tool_call_id")
        parent: str | None = None
        owner = _call_owner(main, call_id) if call_id is not None else None
        if owner is None and call_id is not None:
            for other_id, other_steps in by_agent.items():
                if other_id == agent_id:
                    continue
                owner = _call_owner(other_steps, call_id)
                if owner is not None:
                    parent = other_id
                    break
        if owner is not None:
            _add_reference(
                owner,
                call_id,
                {"trajectory_id": embedded[agent_id]["trajectory_id"], "session_id": session_id},
            )
        children.setdefault(parent, []).append(agent_id)

    for agent_id, child in embedded.items():
        nested = [embedded[other] for other in children.get(agent_id, [])]
        if nested:
            child["subagent_trajectories"] = nested
        _renumber(by_agent[agent_id])
    _renumber(main)
    document["steps"] = main
    document["subagent_trajectories"] = [embedded[agent_id] for agent_id in children.get(None, [])]
    return document


def _v1(holder: Mapping[str, Any]) -> Mapping[str, Any]:
    return _mapping(_mapping(holder.get("extensions")).get(V1_NAMESPACE))


def _promote_trajectory(trajectory: dict[str, Any]) -> None:
    if trajectory.get("environments"):
        return
    extra = _mapping(_v1(_mapping(trajectory.get("agent"))).get("extra"))
    cwds, branches = extra.get("cwds"), extra.get("git_branches")
    cwd = cwds[0] if isinstance(cwds, list) and cwds else extra.get("cwd")
    branch = (
        branches[0]
        if isinstance(branches, list) and branches
        else _mapping(extra.get("git")).get("branch")
    )
    environment: dict[str, Any] = {}
    if isinstance(cwd, str):
        environment["cwd"] = cwd
    if isinstance(branch, str):
        environment["vcs"] = {"branch": branch}
    if environment:
        trajectory["environments"] = [environment]


def _promote_action(action: dict[str, Any], action_ids: frozenset[str]) -> None:
    v1 = _v1(action)
    observed = _mapping(v1.get("observation_extra"))
    is_error = observed.get("is_error")
    if isinstance(is_error, bool) and "errored" not in action:
        action["errored"] = is_error
    exit_code = observed.get("exit_code")
    canonical = action.get("canonical")
    if (
        isinstance(exit_code, int)
        and not isinstance(exit_code, bool)
        and isinstance(canonical, dict)
    ):
        kind = canonical.get("type")
        if kind in _EXIT_CODE_KINDS:
            variant = canonical.get(kind)
            if not isinstance(variant, dict):
                variant = {}
                canonical[kind] = variant
            variant.setdefault("exit_code", exit_code)
    nested_in = _mapping(v1.get("tool_call_extra")).get("nested_in")
    if (
        isinstance(nested_in, str)
        and nested_in in action_ids
        and nested_in != action.get("action_id")
        and "parent_action_id" not in action
    ):
        action["parent_action_id"] = nested_in


def _promote_step(step: dict[str, Any], action_ids: frozenset[str]) -> None:
    extensions = step.get("extensions")
    v1 = extensions.get(V1_NAMESPACE) if isinstance(extensions, dict) else None
    extra = v1.get("extra") if isinstance(v1, dict) else None
    if isinstance(extensions, dict) and isinstance(v1, dict) and isinstance(extra, dict):
        if INLINE_STEP_ID_KEY in extra:
            inline_id = extra.pop(INLINE_STEP_ID_KEY)
            if isinstance(inline_id, int) and not isinstance(inline_id, bool):
                ours = extensions.get(EXTENSION_NAMESPACE)
                if not isinstance(ours, dict):
                    ours = {}
                    extensions[EXTENSION_NAMESPACE] = ours
                ours[SESSION_STEP_ID_KEY] = inline_id
            if not extra:
                del v1["extra"]
            if not v1:
                del extensions[V1_NAMESPACE]
        uuids = extra.get("source_uuids")
        if isinstance(uuids, list) and uuids and "event_ids" not in step:
            step["event_ids"] = [uuid for uuid in uuids if isinstance(uuid, str)]
        stop_reason = extra.get("stop_reason")
        if isinstance(stop_reason, str) and "stop_reason" not in step:
            mapped = STOP_REASONS.get(stop_reason)
            if mapped is not None:
                step["stop_reason"] = mapped
        if extra.get("is_compact_summary") is True and "compaction" not in step:
            texts = [
                part["text"]
                for part in step.get("content") or []
                if isinstance(part, Mapping)
                and part.get("type") == "text"
                and isinstance(part.get("text"), str)
            ]
            compaction: dict[str, Any] = {"boundary": "replace"}
            if texts:
                compaction["summary"] = "\n\n".join(texts)
            step["compaction"] = compaction
    for action in step.get("actions") or []:
        if isinstance(action, dict):
            _promote_action(action, action_ids)


def promote_v1_extras(records: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """``records`` with atif-sql's v1 extras copied into the typed v2 fields that mean the same.

    Works in place on the records' payloads and returns them. A record that
    carries none of the conventions is left exactly as it was.
    """
    action_ids: dict[str, set[str]] = {}
    for record in records:
        step = record.get("step")
        trajectory_id = record.get("trajectory_id")
        if (
            record.get("type") != "step"
            or not isinstance(step, dict)
            or not isinstance(trajectory_id, str)
        ):
            continue
        for action in step.get("actions") or []:
            if isinstance(action, Mapping) and isinstance(action.get("action_id"), str):
                action_ids.setdefault(trajectory_id, set()).add(action["action_id"])
    for record in records:
        kind = record.get("type")
        payload = record.get(kind) if isinstance(kind, str) else None
        if not isinstance(payload, dict):
            continue
        if kind == "trajectory":
            _promote_trajectory(payload)
        elif kind == "step":
            trajectory_id = record.get("trajectory_id")
            known = (
                action_ids.get(trajectory_id, set()) if isinstance(trajectory_id, str) else set()
            )
            _promote_step(payload, frozenset(known))
    return list(records)


__all__ = [
    "INLINE_STEP_ID_KEY",
    "STOP_REASONS",
    "V1_NAMESPACE",
    "embed_inlined_subagents",
    "promote_v1_extras",
    "subagent_trajectory_id",
]

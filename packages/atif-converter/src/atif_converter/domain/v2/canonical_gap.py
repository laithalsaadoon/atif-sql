# SPDX-License-Identifier: Apache-2.0

"""The canonical kinds atif-sql gives the tool calls the ATIF SDK's rule table leaves untyped.

The converter's copy of the rule table the lake's loader holds
(``atif_duck.domain.canonical_gap``, whose docstring argues each rule). The
two packages may not import each other, so the table lives once in each and
a test pins the two files' code to each other.

The converter applies it after consolidation
(:mod:`atif_converter.infrastructure.atif_sdk`): the SDK's built-in table
first, then :data:`ALIASES`, then :func:`gap_canonical` for the calls the
SDK's table does not type (to-do and task tools, plans, structured output,
agent waits, and three calls with a catalog kind that fits). Every overlay
added that way names the table and version that made it
(:func:`normalizer_stamp`). :func:`override_canonical`, the one rule that
runs before the SDK's table, is for a document that arrives with a Codex
code-mode ``exec`` untyped; the Codex emitter types that call itself, as a
``script_exec`` with its nested calls as child actions, so the rule has
nothing to do on what this package writes.

Pure functions over a tool name and its arguments: no SDK import.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, Final

from atif_converter.domain.v2 import EXTENSION_NAMESPACE

#: The name this project's rule table records beside an overlay it produced.
NORMALIZER_NAME: Final = "atif-sql"
#: Bump with any change to a rule below: a stored overlay names the version that made it.
NORMALIZER_VERSION: Final = "1"
#: The name recorded beside an overlay the SDK's table produced.
BUILTIN_NORMALIZER_NAME: Final = "atif.BuiltinActionNormalizer"
#: The key of the stamp inside ``canonical.extensions[EXTENSION_NAMESPACE]``.
NORMALIZER_KEY: Final = "normalizer"

KIND_TODO_WRITE: Final = "todo_write"
KIND_TASK_CREATE: Final = "task_create"
KIND_TASK_UPDATE: Final = "task_update"
KIND_TASK_LIST: Final = "task_list"
KIND_STRUCTURED_OUTPUT: Final = "structured_output"
KIND_PLAN_EXIT: Final = "plan_exit"
KIND_AGENT_WAIT: Final = "agent_wait"

#: Every ``extension`` kind this table writes.
EXTENSION_KINDS: tuple[str, ...] = (
    KIND_TODO_WRITE,
    KIND_TASK_CREATE,
    KIND_TASK_UPDATE,
    KIND_TASK_LIST,
    KIND_STRUCTURED_OUTPUT,
    KIND_PLAN_EXIT,
    KIND_AGENT_WAIT,
)

#: A call the SDK's table types under another name: ``{raw name: the name it knows}``.
ALIASES: dict[str, str] = {"ListAgents": "list_agents"}

#: The agent whose ``exec`` tool takes a code-mode script: ``Trajectory.agent.name``
#: of a Codex session, as this project's converter and Codex itself write it.
CODE_MODE_AGENT: Final = "codex"
#: The language of a Codex code-mode script.
CODE_MODE_LANGUAGE: Final = "javascript"
#: The Codex tool whose argument is a code-mode script, and the argument that holds it.
CODE_MODE_TOOL: Final = "exec"
CODE_MODE_SOURCE_ARGUMENT: Final = "input"

_MS_PER_SECOND: Final = 1000.0


def extension_namespace(kind: str) -> str:
    """The ``canonical.extension.namespace`` of one of this table's kinds."""
    return f"{EXTENSION_NAMESPACE}.{kind}"


def normalizer_stamp(name: str, version: str) -> dict[str, dict[str, dict[str, str]]]:
    """The ``canonical.extensions`` value that records which rule table made an overlay."""
    return {EXTENSION_NAMESPACE: {NORMALIZER_KEY: {"name": name, "version": version}}}


def _extension(kind: str, data: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "extension",
        "extension": {"namespace": extension_namespace(kind), "data": data},
    }


def _strings(
    source: Mapping[str, Any], mapping: tuple[tuple[str, tuple[str, ...]], ...]
) -> dict[str, Any]:
    """``{target: first string found under one of its source keys}``, absent keys left out."""
    out: dict[str, Any] = {}
    for target, keys in mapping:
        for key in keys:
            value = source.get(key)
            if isinstance(value, str):
                out[target] = value
                break
    return out


def _todo_items(
    entries: object, mapping: tuple[tuple[str, tuple[str, ...]], ...]
) -> list[dict[str, Any]] | None:
    """The list's entries as items, or ``None`` when ``entries`` is not a list at all."""
    if not isinstance(entries, list):
        return None
    return [_strings(entry, mapping) for entry in entries if isinstance(entry, Mapping)]


def _seconds(arguments: Mapping[str, Any], key: str) -> float | None:
    value = arguments.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) / _MS_PER_SECOND


def _todo_write(arguments: Mapping[str, Any]) -> dict[str, Any] | None:
    mapping = (("subject", ("content",)), ("status", ("status",)), ("active_form", ("activeForm",)))
    items = _todo_items(arguments.get("todos"), mapping)
    return None if items is None else _extension(KIND_TODO_WRITE, {"items": items})


def _update_plan(arguments: Mapping[str, Any]) -> dict[str, Any] | None:
    mapping = (("subject", ("step",)), ("status", ("status",)))
    items = _todo_items(arguments.get("plan"), mapping)
    return None if items is None else _extension(KIND_TODO_WRITE, {"items": items})


def _task_create(arguments: Mapping[str, Any]) -> dict[str, Any]:
    mapping = (
        ("subject", ("subject",)),
        ("description", ("description",)),
        ("active_form", ("activeForm",)),
    )
    return _extension(KIND_TASK_CREATE, _strings(arguments, mapping))


#: The arguments a task update may name its task under, in the order they are tried.
_TASK_ID_KEYS: tuple[str, ...] = ("taskId", "task_id", "id")


def _task_id(arguments: Mapping[str, Any]) -> str | None:
    """The task a call names, as text: a runtime may write the id as a string or as a number."""
    for key in _TASK_ID_KEYS:
        value = arguments.get(key)
        if isinstance(value, str):
            return value
        if isinstance(value, int) and not isinstance(value, bool):
            return str(value)
    return None


def _task_update(arguments: Mapping[str, Any]) -> dict[str, Any]:
    data = _strings(arguments, (("status", ("status",)), ("owner", ("owner",))))
    task_id = _task_id(arguments)
    return _extension(KIND_TASK_UPDATE, data if task_id is None else {"task_id": task_id, **data})


def _task_list(arguments: Mapping[str, Any]) -> dict[str, Any]:
    del arguments
    return _extension(KIND_TASK_LIST, {})


def _structured_output(arguments: Mapping[str, Any]) -> dict[str, Any]:
    return _extension(KIND_STRUCTURED_OUTPUT, {"fields": sorted(str(key) for key in arguments)})


def _plan_exit(arguments: Mapping[str, Any]) -> dict[str, Any]:
    return _extension(KIND_PLAN_EXIT, _strings(arguments, (("plan_file_path", ("planFilePath",)),)))


def _agent_wait(arguments: Mapping[str, Any]) -> dict[str, Any]:
    timeout = _seconds(arguments, "timeout_ms")
    return _extension(KIND_AGENT_WAIT, {} if timeout is None else {"timeout_sec": timeout})


def _followup_task(arguments: Mapping[str, Any]) -> dict[str, Any] | None:
    target, message = arguments.get("target"), arguments.get("message")
    if not isinstance(message, str):
        return None
    send: dict[str, Any] = {"message": message}
    if isinstance(target, str):
        send["recipients"] = [{"name": target}]
    return {"type": "message_send", "message_send": send}


def _monitor(arguments: Mapping[str, Any]) -> dict[str, Any] | None:
    command = arguments.get("command")
    if not isinstance(command, str):
        return None
    shell: dict[str, Any] = {"command": command}
    timeout = _seconds(arguments, "timeout_ms")
    if timeout is not None:
        shell["timeout_sec"] = timeout
    return {"type": "shell_command", "shell_command": shell}


def _workflow(arguments: Mapping[str, Any]) -> dict[str, Any] | None:
    script = arguments.get("script")
    if not isinstance(script, str):
        return None
    return {"type": "script_exec", "script_exec": {"source": script}}


#: The gap rules, by raw tool name. Each takes the call's arguments and returns
#: the overlay as JSON, or ``None`` when the arguments are not the shape the
#: rule was written for.
GAP_RULES: dict[str, Callable[[Mapping[str, Any]], dict[str, Any] | None]] = {
    "TodoWrite": _todo_write,
    "update_plan": _update_plan,
    "TaskCreate": _task_create,
    "TaskUpdate": _task_update,
    "TaskList": _task_list,
    "StructuredOutput": _structured_output,
    "ExitPlanMode": _plan_exit,
    "wait_agent": _agent_wait,
    "followup_task": _followup_task,
    "Monitor": _monitor,
    "Workflow": _workflow,
}


def is_code_mode_agent(agent_name: str | None) -> bool:
    """True when ``agent_name`` names Codex: ``codex``, in any case, alone or before a separator."""
    if agent_name is None:
        return False
    folded = agent_name.strip().lower()
    return folded == CODE_MODE_AGENT or folded.startswith(
        tuple(f"{CODE_MODE_AGENT}{separator}" for separator in "-_ /")
    )


def override_canonical(
    name: str, arguments: Mapping[str, Any] | None, *, agent_name: str | None
) -> dict[str, Any] | None:
    """The overlay that replaces the SDK table's answer, or ``None`` to let its answer stand.

    One rule: a Codex code-mode ``exec`` call, recognized by the trajectory's
    agent (``agent_name``), its one string argument ``input`` (the script) and
    no command argument.
    """
    if name != CODE_MODE_TOOL or arguments is None or not is_code_mode_agent(agent_name):
        return None
    source = arguments.get(CODE_MODE_SOURCE_ARGUMENT)
    if not isinstance(source, str) or "cmd" in arguments or "command" in arguments:
        return None
    return {
        "type": "script_exec",
        "script_exec": {"language": CODE_MODE_LANGUAGE, "source": source},
    }


def gap_canonical(name: str, arguments: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The overlay for a call the SDK's table left untyped, or ``None`` when no rule knows it."""
    rule = GAP_RULES.get(name)
    if rule is None:
        return None
    return rule(arguments if arguments is not None else {})


__all__ = [
    "ALIASES",
    "BUILTIN_NORMALIZER_NAME",
    "CODE_MODE_AGENT",
    "CODE_MODE_LANGUAGE",
    "CODE_MODE_SOURCE_ARGUMENT",
    "CODE_MODE_TOOL",
    "EXTENSION_KINDS",
    "GAP_RULES",
    "KIND_AGENT_WAIT",
    "KIND_PLAN_EXIT",
    "KIND_STRUCTURED_OUTPUT",
    "KIND_TASK_CREATE",
    "KIND_TASK_LIST",
    "KIND_TASK_UPDATE",
    "KIND_TODO_WRITE",
    "NORMALIZER_KEY",
    "NORMALIZER_NAME",
    "NORMALIZER_VERSION",
    "extension_namespace",
    "gap_canonical",
    "is_code_mode_agent",
    "normalizer_stamp",
    "override_canonical",
]

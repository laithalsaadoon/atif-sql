# SPDX-License-Identifier: Apache-2.0

"""The canonical kinds atif-sql gives the tool calls the ATIF SDK's rule table leaves untyped.

ATIF v2 attaches a typed overlay, ``Action.canonical``, to a tool call, and
the views that used to match Claude Code tool names (``todo_events``,
``task_creations``, ``task_updates``, ``skill_invocations``,
``subagent_spawns``) read ``canonical.type`` so the same view answers for
Codex. The SDK's own table (``atif.BuiltinActionNormalizer``) types most
calls. This module is the rule table for the rest: the calls it returns
nothing for on the sessions this project reads, and one call it types in a way
that counts a command twice.

Three kinds of rule, applied in this order by
:mod:`atif_duck.infrastructure.atif_documents`:

1. :func:`override_canonical` runs BEFORE the SDK's table, for one call of
   one agent only. Codex in code mode calls one ``exec`` tool whose argument
   is a JavaScript program, and that program's ``exec_command`` calls are
   recorded as nested actions of their own. The rule is scoped to a
   trajectory whose agent is Codex (:func:`is_code_mode_agent`): another
   producer's ``exec`` may take a shell command or a program in any
   language, and gets whatever the SDK's table says. The SDK's table types both as ``shell_command``, so
   every command is counted once for the script and once for itself. The
   catalog has two candidates for the script: ``multi`` ("ordered or
   concurrent batch of canonical actions dispatched within a single wrapper
   or code-mode action") and ``script_exec`` ("executing a script file,
   notebook cell, or inline workflow program"). The catalog's own example
   mappings for ``multi`` name "code-mode action batches", so ``multi`` is
   the kind the catalog points a code-mode call at, and typing the script
   ``script_exec`` departs from that example on purpose: the script is a
   program with its own source and exit status, and ``multi`` would hold the
   nested actions a second time inside ``multi.actions`` while they are
   already rows of their own, linked by ``parent_action_id``, which is the
   field the specification names for "nested, code-mode" actions. A chain of normalizers is first match wins, so
   a rule that corrects the SDK's answer has to run before it.
2. :data:`ALIASES` name a call the SDK's table knows under another spelling
   (``ListAgents`` is its ``list_agents``); the overlay is the SDK's own.
3. :func:`gap_canonical` runs AFTER the SDK's table, for the calls it does not
   type. A call with a catalog kind that fits gets that kind (``followup_task``
   sends a message, ``Monitor`` runs a command, ``Workflow`` runs an inline
   program). A to-do or plan call has none: the catalog's ``task_*`` kinds are
   background processes. Those get the catalog's ``extension`` kind under this
   project's namespace, one namespace per kind (:func:`extension_namespace`),
   with the fields the views read in ``data``.

Every overlay atif-sql's loader adds records who made it:
``canonical.extensions[EXTENSION_NAMESPACE]`` holds :data:`NORMALIZER_KEY`, with
the rule table's name and version (:func:`normalizer_stamp`), so a stored
overlay can be told from a producer's own and regenerated when a table moves.

Pure functions over a tool name and its arguments: no SDK import.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, Final

from atif_duck.domain.spine import EXTENSION_NAMESPACE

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

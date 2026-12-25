# SPDX-License-Identifier: Apache-2.0

"""A Codex rollout's records as the records of one ATIF v2 events document.

One rollout is one session and one trajectory, both named by the rollout's
own id. Every record that says something becomes an event whose ``event_id``
is the record's id in ``edges.jsonl``
(:func:`~atif_converter.domain.codex_edges.build_codex_edges`), so a step's
``event_ids``, an edge and a session event name a record the same way. A
record that yields a second event gets ``<id>#1``. Events are written in file
order; the SDK's consolidator makes the steps.

Every event carries its record's time, except that no event is dated before
the one ahead of it: ATIF asks that a step not start before the step before
it, and a rollout's clock can step back. A record dated earlier than the
latest time read takes that latest time, and the step it opens keeps the
record's own time under the namespace as ``recorded_time``. A record with no
time takes the time of the record before it, and one ahead of every dated
record takes the first dated record's; only a rollout with no dated record
at all reads the epoch.

Steps
-----
One step per model call. The items of one response carry the provider's
response id where the rollout states it (:mod:`.codex_calls`), and the
consolidator joins events that share one. Where it states none, the step is
the run of agent events up to the first tool output, which is one response
in every rollout shape Codex writes. A ``user`` or ``system`` step ends the
model call before it as well: what the model writes after it is a new step
that states its model again, and never a continuation of the earlier text.

A ``role: user`` message is a ``user`` step when a person typed it and a
``system`` step when the harness wrote it into the conversation (the
environment block, ``AGENTS.md``, a goal's internal context, a notice that a
turn was aborted): ATIF's ``user`` is the human side of the exchange, and a
view of what a person typed must not show injected context. Codex labels the
parts of a message (``content_item_kinds`` beside the turn id); a message with
a ``user.*`` kind is the person's. A message without labels is the harness's
only when every text block is one whole fragment the harness writes (below);
anything else is the person's, an element of their own such as
``<task>…</task>`` included. A ``developer`` message is a ``system`` step. The
raw role is kept whenever the source does not say it.

Which text is a fragment of the harness is read the way Codex reads it
(``codex-rs/`` at release ``rust-v0.179.0``): ``is_contextual_user_fragment``
(``core/src/context/contextual_user_message.rs:98-103``) takes a hook prompt
or any matcher of ``CONTEXTUAL_USER_FRAGMENT_MATCHERS`` (the same file,
``:21-34``). Every test is on the block without the whitespace around it.

* *A marked fragment* (:data:`HARNESS_MARKERS`) starts with its opening and
  ends with its closing, each compared without ASCII case
  (``matches_marked_text``, ``context-fragments/src/fragment.rs:163-177``).
  The opening is the whole of the tag, so ``<turn_aborted reason="x">`` is
  not one.
* *The internal context* is ``<codex_internal_context source="NAME">`` to
  ``</codex_internal_context>``, ``NAME`` a lowercase letter and then
  lowercase letters, digits and underscores, or ``<goal_context>`` to
  ``</goal_context>``; case counts
  (``core/src/context/internal_model_context.rs:98-135``).
* *Additional context* is ``<external_KEY>`` to ``</external_KEY>`` for one
  ``KEY``; case counts
  (``core/src/context/world_state/additional_context.rs:96-101``).
* *A hook prompt* is one ``hook_prompt`` element whose ``hook_run_id`` is not
  blank (``parse_hook_prompt_fragment``, ``protocol/src/items.rs:822-830``,
  which parses the XML; here the element is read by its opening tag and its
  end).
* *A warning of an earlier release* is one of three texts
  (``is_legacy_warning``, ``contextual_user_message.rs:37-45``).

====================================  ==========================================================
marked fragment                       where the Codex source states its markers
====================================  ==========================================================
``# AGENTS.md instructions`` to       ``core/src/context/user_instructions.rs:30-32``
``</INSTRUCTIONS>``
``environment_context``               ``protocol/src/protocol.rs:132-133``
``agent_message_board_notification``  ``core/src/context/agent_message_board_notification.rs:23-24``
``skill``                             ``ext/skills/src/fragments.rs:105``
``user_shell_command``                ``core/src/context/user_shell_command.rs:46``
``turn_aborted``                      ``core/src/context/turn_aborted.rs:36``
``subagent_notification``             ``core/src/context/subagent_notification.rs:37``
``recommended_plugins``               ``core/src/context/recommended_plugins_instructions.rs:52``
``user_instructions``                 ``protocol/src/protocol.rs:130-131``
``user_action``                       ``core/templates/review/history_message_completed.md:1-7``
====================================  ==========================================================

The last two are fragments the harness writes that its own matcher list does
not hold: the instructions block of releases that predate
``# AGENTS.md instructions``, and the note a finished or interrupted review
leaves in the history. They are read like the others.

An assistant message with no text still is a step: the model call behind it
used tokens, and its metrics need a step of their own.

Forks
-----
A thread a person forked from another names it in ``forked_from_id``. Codex
writes a fork's rollout one of two ways (``codex-rs/core/src/session/mod.rs``
at ``rust-v0.179.0``, where a session starts from forked history). It keeps
the parent's records behind ``history_base`` and writes none of them. Or it
copies them into the fork's own rollout, the parent's ``session_meta`` among
them (``codex-rs/rollout/src/recorder.rs`` reads the first ``session_meta``
as the rollout's and says the later ones can be copied fork history), and
ends the copy, in the same write, with a ``thread_settings_applied`` event
that names the fork.

So the copied records are the ones between the rollout's own ``session_meta``
and the first ``thread_settings_applied`` event whose ``thread_id`` is the
rollout's, when a ``session_meta`` of another thread is among them. Their
steps are written and stamped ``original_trajectory_id`` (the thread forked
from) with ``original_trajectory_reason: "fork"``, which is how ATIF marks
the prefix of a fork that stands alone: the trajectory is whole, and the
session's totals, which count native steps only, are the fork's own. What
the copy left open ends where it ends. A rollout without both markers holds
no copied record the emitter can tell from its own.

Raw field to ATIF v2
--------------------
==========================================  ====================================================
raw                                         ATIF v2
==========================================  ====================================================
``session_meta.id``                         ``session_id`` and ``trajectory_id``
``session_meta.cli_version``                ``trajectory.agent.version``
``session_meta.model_provider``             ``agent.model.provider``
``session_meta.instructions``,              ``agent.system_instructions``
``base_instructions.text``
``session_meta.cwd``, ``turn_context.cwd``  ``environments[0].cwd``
``session_meta.git``                        ``environments[0].vcs`` (``branch``, ``commit``,
                                            ``repo_uri``)
``turn_context.sandbox_policy``             ``environments[0].sandbox`` (``type``,
                                            ``network_restricted``, ``writable_roots``)
``turn_context.approval_policy``            ``environments[0].sandbox.approval_mode``
``turn_context.model``, ``.effort``         ``agent.model.name`` / ``.reasoning_effort``, and
                                            ``step.model`` of each call made under it
``source.subagent`` with                    ``parent_reason: "subagent"``,
``thread_spawn.parent_thread_id``           ``parent_trajectory_id``
``forked_from_id`` (not a sub-agent)        ``parent_reason: "fork"``, ``parent_trajectory_id``
the records a fork copied from its parent   steps with ``original_trajectory_id`` and
                                            ``original_trajectory_reason: "fork"``;
                                            ``trajectory.extensions[ns].copied_record_count``
``originator``, ``thread_source``,          ``trajectory.extensions[ns]`` under the same names
``history_mode``, ``agent_nickname``,       (``thread_spawn.depth`` as ``spawn_depth``)
``agent_path``, ``agent_role``,
``multi_agent_version``,
``thread_spawn.depth``
message ``content[].text``                  one ``text`` part
message ``role``                            ``step.source``; ``step.extensions[ns].role`` when
                                            the source does not say it
message ``phase``                           the text part's ``extensions[ns].phase``
``content_item_kinds``                      ``step.extensions[ns].content_kinds``
``turn_id`` of the open turn                ``step.extensions[ns].turn_id``
record ``timestamp``                        ``event.timestamp``; ``step.extensions[ns]``
                                            ``.recorded_time`` where the event's is a later time
``reasoning.summary`` / ``.content``        a ``reasoning`` part (``summarized`` for a summary)
``reasoning.encrypted_content``             the reasoning part's ``signature``
``function_call`` / ``custom_tool_call``    an action: ``name``, ``arguments``, ``start_time``;
                                            ``namespace``, ``status`` and the item type under
                                            ``action.extensions[ns]``
``call_id``                                 ``action_id`` (``<call_id>#<n>`` for the *n*-th call
                                            of one id, with ``extensions[ns].call_id``)
``exec`` ``input``                          ``canonical.script_exec`` (``language``, ``source``)
``item_completed`` inside an ``exec``       a child action (``parent_action_id``) with its
                                            output, ``errored``, times and ``exit_code``
``*_output.output``                         ``action.output``, ``end_time``, ``errored``;
                                            ``extensions[ns].exit_code``, ``.tool_metadata``
inline images                               the blob store; ``extensions[ns].images``
``web_search_call``                         an action named ``web_search_call``
``token_usage_record.response_id``          ``event.response_id`` (``metrics.response_id``)
``usage`` / ``last_token_usage``            ``step.metrics`` (:mod:`.codex_usage`)
``compacted``, else ``context_compacted``,  a ``system`` step with ``compaction``, one for each
else a completed ``ContextCompaction``      compaction, made from the richest record of it
``thread_rolled_back``                      ``event.branch`` on the next step, unless the undone
                                            turns had added to the step that holds the event
                                            it would branch after
``*approval*`` events                       ``action.approval`` when the event states a decision
                                            ATIF has; the event type, the raw decision and an
                                            unanswered request's reason under
                                            ``action.extensions[ns]``
``task_complete`` / ``turn_aborted``        ``step.stop_reason``, ``trajectory.status``
``error`` events                            a ``system`` step with ``error``
a line's top-level ``images`` list          ``trajectory.extensions[ns].stored_image_count``:
                                            how many images the rollout's own lines list
==========================================  ====================================================

``ns`` is :data:`~atif_converter.domain.v2.EXTENSION_NAMESPACE`. The
consolidator replaces a namespace's object whenever a later event of the same
step or action carries one, so each event repeats what the earlier ones said.
It also decides which events make a step, and a rollout can be written so
that an event lands on a step the emitter did not open for it (an agent
record after a turn that never ended, usage with no items after an output
that answers no call). A step's session number must survive that, because
the step-level relations read the steps that state one: the emitter returns
the step keys of each event's record and of each action's
(:attr:`CodexEvents.step_keys`, :attr:`CodexEvents.action_step_keys`), and a
consolidated step that states no number takes the keys of the first of its
events that has them, else of the first of its actions
(:func:`~atif_converter.application.v2_conversion.build_documents`).

Not carried: a tool call's unparsed argument text beside its parsed
``arguments`` (the same content), a compaction's ``replacement_history``, a
cost member in ``token_count.info`` (Codex writes none:
:mod:`.codex_usage`), and the records the loss report names as dropped. A sub-agent rollout's inherited
records are not read at all (:func:`~atif_converter.domain.codex_fidelity.inherited_record_flags`).

A line that lists ``images`` names images Codex kept in its image store, and
its record holds a stand-in picture where each one was. That store is not
read: the stand-in is the image the step or the action carries, and the
trajectory counts the listed images
(:func:`~atif_converter.domain.codex_fidelity.stored_image_count`).
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final

from atif_converter.domain.blobs import BlobIndex, BlobRef
from atif_converter.domain.codex_conversion import structured_output_text
from atif_converter.domain.codex_enrichment import message_text
from atif_converter.domain.codex_fidelity import inherited_record_flags, stored_image_count
from atif_converter.domain.codex_nested_calls import (
    VIA_EXEC,
    nested_result_content,
    nested_tool_call,
)
from atif_converter.domain.v2 import (
    ACTION_EXIT_CODE,
    AGENT_CODEX,
    EXTENSION_NAMESPACE,
    IMAGES,
    MEMBER_RECORDED_TIME,
    STEP_PRIMARY_UUID,
    STEP_SESSION_STEP_ID,
    TRAJECTORY_AGENT_ID,
    TRAJECTORY_LINK_SOURCE,
    TRAJECTORY_STORED_IMAGES,
)
from atif_converter.domain.v2.claude_code_step_keys import StepKey
from atif_converter.domain.v2.codex_calls import (
    CALL_ITEM_TYPES,
    COMPACTED_EVENT,
    COMPACTED_RECORD,
    COMPACTION_ITEM,
    EXEC_TOOL,
    OUTPUT_ITEM_TYPES,
    WEB_SEARCH_ITEM,
    CallPlan,
    item_outcome,
    plan_calls,
    strict_loads,
)
from atif_converter.domain.v2.codex_step_keys import codex_step_keys
from atif_converter.domain.v2.codex_usage import normalize_usage, step_metrics
from atif_converter.domain.v2.events import (
    REASON_FORK,
    REASON_SUBAGENT,
    SOURCE_AGENT,
    SOURCE_SYSTEM,
    SOURCE_USER,
    action_event,
    meta_record,
    namespaced,
    step_event,
    sub_event_id,
    text_part,
    trajectory_event,
    utc_timestamp,
    without_none,
)
from atif_converter.domain.v2.json_values import json_array, json_object

# --- members of ``extensions[EXTENSION_NAMESPACE]`` this emitter adds ---------
#: On a step: the raw message role, when ``source`` does not say it.
STEP_ROLE: Final = "role"
#: On a step: the Codex turn the record was written in.
STEP_TURN_ID: Final = "turn_id"
#: On a step: Codex's own labels for the parts of the message.
STEP_CONTENT_KINDS: Final = "content_kinds"
#: On a step: the assistant message that is this step had no text.
STEP_EMPTY_MESSAGE: Final = "empty_message"
#: On a step: the reasoning item that is this step carried neither text nor content.
STEP_EMPTY_REASONING: Final = "empty_reasoning"
#: On a step: the rollout holds the usage of a response and none of its items.
STEP_NO_ITEMS: Final = "response_without_items"
#: On a step: the ``event_msg`` type a system step was made from.
STEP_EVENT: Final = "event"
#: On a text part: the assistant message's ``phase``.
PART_PHASE: Final = "phase"
#: On an action: the namespace Codex filed the tool under.
ACTION_NAMESPACE: Final = "namespace"
#: On an action: the response item type that declared it.
ACTION_ITEM_TYPE: Final = "item_type"
#: On an action: the item's own ``status``.
ACTION_STATUS: Final = "status"
#: On an action: the raw ``call_id``, when ``action_id`` is not it.
ACTION_CALL_ID: Final = "call_id"
#: On an action: the ``metadata`` object of a legacy tool output.
ACTION_TOOL_METADATA: Final = "tool_metadata"
#: On a nested action: the tool that ran it, and how long it took.
ACTION_VIA: Final = "via"
ACTION_DURATION_MS: Final = "duration_ms"
#: On an action: the approval event's type and its raw decision.
ACTION_APPROVAL_EVENT: Final = "approval_event"
ACTION_APPROVAL_DECISION: Final = "approval_decision"
#: On an action: why approval was asked, when the rollout records no decision to hold it.
ACTION_APPROVAL_REASON: Final = "approval_reason"
#: On a compaction: Codex's window bookkeeping and the size of the history it kept.
COMPACTION_WINDOW_NUMBER: Final = "window_number"
COMPACTION_WINDOW_ID: Final = "window_id"
COMPACTION_RESPONSE_ID: Final = "compaction_response_id"
COMPACTION_HISTORY_ITEMS: Final = "replacement_history_items"
#: On the trajectory.
TRAJECTORY_SPAWN_DEPTH: Final = "spawn_depth"
TRAJECTORY_FORKED_FROM: Final = "forked_from_id"
TRAJECTORY_INHERITED_RECORDS: Final = "inherited_record_count"
#: On the trajectory of a fork: how many records its rollout copied from its parent's.
TRAJECTORY_COPIED_RECORDS: Final = "copied_record_count"
TRAJECTORY_AGENT_MESSAGES: Final = "agent_message_count"
TRAJECTORY_ADDITIONAL_TOOLS: Final = "additional_tools_count"
#: ``link_source`` of a sub-agent rollout: its own ``session_meta`` names the parent.
LINK_SESSION_META: Final = "session_meta"

#: ``session_meta`` members copied to the trajectory under their own names.
_META_MEMBERS: Final = ("originator", "thread_source", "history_mode", "multi_agent_version")
#: ``thread_spawn`` members, read there first and at the top of ``session_meta`` second.
_SPAWN_MEMBERS: Final = ("agent_nickname", "agent_path", "agent_role")
#: Response items no event is built from, counted on the trajectory.
_COUNTED_ITEMS: Final = {
    "agent_message": TRAJECTORY_AGENT_MESSAGES,
    "additional_tools": TRAJECTORY_ADDITIONAL_TOOLS,
}

#: The event id of the trajectory's first event when the rollout has no ``session_meta``.
_HEADER_EVENT: Final = "trajectory"
#: The timestamp of a rollout none of whose records carries one.
_EPOCH: Final = "1970-01-01T00:00:00Z"
_PASSTHROUGH_KEY: Final = "internal_chat_message_metadata_passthrough"
#: The fragments the Codex harness writes as the whole of a ``role: user`` text
#: block, each as ``(opening, closing)`` (module docstring), read from the
#: Codex source at ``rust-v0.179.0``. The ends are compared without ASCII case.
HARNESS_MARKERS: Final = (
    ("# AGENTS.md instructions", "</INSTRUCTIONS>"),
    ("<environment_context>", "</environment_context>"),
    ("<agent_message_board_notification>", "</agent_message_board_notification>"),
    ("<skill>", "</skill>"),
    ("<user_shell_command>", "</user_shell_command>"),
    ("<turn_aborted>", "</turn_aborted>"),
    ("<subagent_notification>", "</subagent_notification>"),
    ("<recommended_plugins>", "</recommended_plugins>"),
    ("<user_instructions>", "</user_instructions>"),
    ("<user_action>", "</user_action>"),
)
_GOAL_CONTEXT: Final = ("<goal_context>", "</goal_context>")
_INTERNAL_CONTEXT: Final = re.compile(
    r'\A<codex_internal_context source="[a-z][a-z0-9_]*">.*</codex_internal_context>\Z',
    re.DOTALL,
)
_EXTERNAL_CONTEXT: Final = re.compile(r"\A<external_([^>]*)>.*</external_\1>\Z", re.DOTALL)
_HOOK_PROMPT: Final = re.compile(
    r'\A<hook_prompt\s+hook_run_id="([^"]*)"\s*>.*</hook_prompt>\Z', re.DOTALL
)
#: How the three warnings an earlier release stored as user messages start,
#: and how the second of them ends.
_LEGACY_WARNINGS: Final = (
    ("Warning: The maximum number of unified exec processes you can keep open is", ""),
    (
        "Warning: apply_patch was requested via ",
        "Use the apply_patch tool instead of exec_command.",
    ),
    ("Warning: Your account was flagged for potentially high-risk cyber activity", ""),
)
_ASCII_LOWER: Final = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
#: What the emitter writes as a ``system`` step of its own, by the kind of
#: name a record has: its type, the type of its ``event_msg`` payload, the
#: type of a completed item. A compaction is one step whichever record holds
#: it: the ``compacted`` record, else the ``context_compacted`` event, else
#: the completed ``ContextCompaction`` item (a record of a compaction that a
#: richer record also holds writes nothing). A stream ``error`` is a step too.
STEP_RECORD_TYPES: Final = frozenset({COMPACTED_RECORD})
STEP_EVENT_TYPES: Final = frozenset({COMPACTED_EVENT, "error"})
STEP_ITEM_TYPES: Final = frozenset({COMPACTION_ITEM})
_MS_PER_SECOND: Final = 1000

STOP_COMPLETED: Final = "completed"
STOP_TOOLS: Final = "tools"
STOP_CANCELLED: Final = "cancelled"
STATUS_RUNNING: Final = "running"
STATUS_FAILED: Final = "failed"

_APPROVED: Final = frozenset(
    {"approved", "approved_for_session", "approved_execpolicy_amendment", "allow", "accept"}
)
_REJECTED: Final = frozenset({"denied", "abort", "reject", "rejected", "deny"})
_TIMED_OUT: Final = frozenset({"timed_out", "timeout"})

#: The event Codex writes when a thread's settings are applied; one that names
#: a fork ends the records the fork copied (module docstring).
_SETTINGS_APPLIED: Final = "thread_settings_applied"
#: The events that begin a turn: a compaction's records never span one.
_TURN_STARTS: Final = frozenset({"task_started", "turn_started"})


@dataclass(frozen=True, slots=True)
class CopiedPrefix:
    """The records a fork's rollout copied from the thread it was forked from (module docstring)."""

    #: The thread they were copied from.
    source: str
    #: The position of the rollout's own ``session_meta``, which they follow.
    start: int
    #: The position of the ``thread_settings_applied`` event that ends them.
    end: int

    def holds(self, position: int) -> bool:
        return self.start < position < self.end


@dataclass(frozen=True, slots=True)
class CodexEvents:
    """One rollout as the records of an events document, with what the loss report needs."""

    session_id: str
    #: The ``meta`` record, then the events, in file order.
    records: tuple[dict[str, Any], ...]
    #: The time of the rollout's last record, for the document's ``create_time``.
    create_time: str | None
    #: Positions of the records that became at least one event.
    converted: frozenset[int]
    #: How many events are a step's content or declare an action.
    content_events: int
    #: Event id -> the session number and primary record of the step its record
    #: belongs to (:mod:`.codex_step_keys`), for the events of a record that has them.
    step_keys: Mapping[str, StepKey] = field(default_factory=dict[str, StepKey])
    #: Action id -> the same, by the call's record or else the output record that answers it.
    action_step_keys: Mapping[str, StepKey] = field(default_factory=dict[str, StepKey])


def _obj(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _moment(stamp: str) -> datetime | None:
    try:
        return datetime.fromisoformat(stamp)
    except ValueError:
        return None


def _from_ms(value: Any) -> str | None:
    millis = _int(value)
    try:
        return None if millis is None else utc_timestamp(millis / _MS_PER_SECOND)
    except OverflowError:
        return None


def _text_blocks(payload: dict[str, Any]) -> list[str]:
    content = payload.get("content")
    blocks: list[str] = []
    for block in json_array(content) or ():
        text = _obj(block).get("text")
        if isinstance(text, str):
            blocks.append(text)
    return blocks


def _content_kinds(payload: dict[str, Any]) -> list[str]:
    kinds = _obj(payload.get(_PASSTHROUGH_KEY)).get("content_item_kinds")
    return [kind for kind in json_array(kinds) or () if isinstance(kind, str)]


def _marked(text: str, opening: str, closing: str) -> bool:
    """Whether ``text`` starts with ``opening`` and ends with ``closing``, without ASCII case."""
    lowered = text.translate(_ASCII_LOWER)
    return lowered.startswith(opening.translate(_ASCII_LOWER)) and lowered.endswith(
        closing.translate(_ASCII_LOWER)
    )


def _injected(text: str) -> bool:
    """Whether a text block is one whole fragment the Codex harness writes (module docstring)."""
    stripped = text.strip()
    if any(_marked(stripped, opening, closing) for opening, closing in HARNESS_MARKERS):
        return True
    if stripped.startswith(_GOAL_CONTEXT[0]) and stripped.endswith(_GOAL_CONTEXT[1]):
        return True
    if _INTERNAL_CONTEXT.match(stripped) or _EXTERNAL_CONTEXT.match(stripped):
        return True
    hook = _HOOK_PROMPT.match(stripped)
    if hook is not None and hook.group(1).strip():
        return True
    return any(
        stripped.startswith(start) and stripped.endswith(end) for start, end in _LEGACY_WARNINGS
    )


def typed_by_person(payload: dict[str, Any]) -> bool:
    """Whether a ``role: user`` message holds something a person typed (module docstring)."""
    kinds = _content_kinds(payload)
    if kinds:
        return any(kind.startswith("user.") for kind in kinds)
    blocks = _text_blocks(payload)
    return not blocks or not all(_injected(block) for block in blocks)


def _arguments(raw: Any) -> dict[str, Any]:
    """A call's arguments as an object: its JSON, else the text under ``input``.

    Arguments holding a number that is not finite are not JSON
    (:func:`~atif_converter.domain.v2.codex_calls.strict_loads`), so they are
    kept as the text the model wrote.
    """
    try:
        parsed = strict_loads(raw)
    except (ValueError, TypeError, RecursionError):
        if isinstance(raw, str):
            return {"input": raw}
        return {} if raw is None else {"value": raw}
    arguments = json_object(parsed)
    return arguments if arguments is not None else {"value": parsed}


def _web_search_arguments(action: dict[str, Any]) -> dict[str, Any]:
    arguments: dict[str, Any] = {"action_type": action.get("type", "")}
    for key in ("query", "queries", "url"):
        if key in action:
            arguments[key] = action[key]
    return arguments


def _output_content(raw: Any) -> tuple[str | None, dict[str, Any] | None]:
    """A tool output's text and, for the legacy ``{"output", "metadata"}`` shape, its metadata.

    A JSON object yields its ``output`` (as JSON text when that is not a
    string, or the whole object when it has none); a list of content blocks
    becomes their text; anything else is the output as written, and so is an
    output holding a number that is not finite.
    """
    if raw is None:
        return None, None
    if isinstance(raw, str):
        try:
            parsed = strict_loads(raw)
        except (ValueError, RecursionError):
            return raw, None
    else:
        parsed = raw
    entry = json_object(parsed)
    if entry is not None:
        output = entry.get("output")
        if output is None and entry:
            output = json.dumps(entry, ensure_ascii=False)
        elif output is not None and not isinstance(output, str):
            output = json.dumps(output, ensure_ascii=False)
        return output, json_object(entry.get("metadata"))
    blocks = structured_output_text(parsed)
    if blocks is not None:
        return blocks, None
    return (raw if isinstance(raw, str) else json.dumps(parsed, ensure_ascii=False)), None


def _reasoning_texts(value: Any) -> str | None:
    """The text of a reasoning item's ``summary`` or ``content`` list."""
    texts: list[str] = []
    for item in json_array(value) or ():
        text = item if isinstance(item, str) else _obj(item).get("text")
        if isinstance(text, str) and text:
            texts.append(text)
    return "\n".join(texts) if texts else None


def _reasoning_parts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """A reasoning item as parts: its summary, its text, and the encrypted content as the signature."""
    signature = _text(payload.get("encrypted_content"))
    parts: list[dict[str, Any]] = []
    for key, summarized in (("content", None), ("summary", True)):
        text = _reasoning_texts(payload.get(key))
        if text is None:
            continue
        body = without_none({"text": text, "summarized": summarized, "signature": signature})
        signature = None
        parts.append({"type": "reasoning", "reasoning": body})
    if not parts and signature is not None:
        parts.append({"type": "reasoning", "reasoning": {"signature": signature}})
    return parts


def _image_entries(refs: Sequence[BlobRef]) -> list[dict[str, Any]]:
    return [
        without_none(
            {
                "media_type": ref.media_type,
                "sha256": ref.sha256,
                "bytes": ref.byte_count,
                "width": ref.width,
                "height": ref.height,
            }
        )
        for ref in refs
        if ref.is_image
    ]


def _decision(raw: Any) -> tuple[str | None, str | None]:
    """``(approval.decision, the raw decision)`` for an approval event's ``decision``.

    ATIF's decisions are a closed set, so a decision outside it, and a request
    the rollout records no answer to, give no ``approval.decision``.
    """
    keyed = json_object(raw)
    if keyed is not None:
        raw = next(iter(keyed), None)
    stated = str(raw).strip().lower() if isinstance(raw, str) else ""
    if not stated:
        return None, None
    if stated in _APPROVED:
        return "approved", stated
    if stated in _REJECTED:
        return "rejected", stated
    if stated in _TIMED_OUT:
        return "timeout", stated
    return None, stated


def _is_subagent(meta: dict[str, Any]) -> bool:
    source = _text(meta.get("thread_source"))
    return _obj(meta.get("source")).get("subagent") is not None or source == "subagent"


def _other_thread(value: Any, session_id: str) -> str | None:
    """``value`` as the id of a thread that is not this rollout's own, else ``None``."""
    thread = _text(value)
    return None if thread == session_id else thread


def _lineage(meta: dict[str, Any], session_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """``(the lineage members of the trajectory patch, the members kept under the namespace)``.

    A rollout that names itself as its parent or as the thread it was forked
    from has no parent: a trajectory's lineage holds no cycle.
    """
    source = meta.get("source")
    subagent = _obj(source).get("subagent")
    spawn = _obj(_obj(subagent).get("thread_spawn"))
    is_subagent = _is_subagent(meta)
    forked_from = _other_thread(meta.get("forked_from_id"), session_id)
    parent = _other_thread(spawn.get("parent_thread_id"), session_id) or _other_thread(
        meta.get("parent_thread_id"), session_id
    )

    ours: dict[str, Any] = {key: _text(meta.get(key)) for key in _META_MEMBERS}
    for key in _SPAWN_MEMBERS:
        ours[key] = _text(spawn.get(key)) or _text(meta.get(key))
    ours[TRAJECTORY_SPAWN_DEPTH] = _int(spawn.get("depth"))

    patch: dict[str, Any] = {}
    if is_subagent and (parent or forked_from):
        patch = {"parent_trajectory_id": parent or forked_from, "parent_reason": REASON_SUBAGENT}
        ours[TRAJECTORY_AGENT_ID] = _text(meta.get("id"))
        ours[TRAJECTORY_LINK_SOURCE] = LINK_SESSION_META
        if parent and forked_from and forked_from != parent:
            ours[TRAJECTORY_FORKED_FROM] = forked_from
    elif forked_from:
        patch = {"parent_trajectory_id": forked_from, "parent_reason": REASON_FORK}
    return patch, ours


def _vcs(meta: dict[str, Any]) -> dict[str, Any]:
    git = _obj(meta.get("git"))
    vcs = without_none(
        {
            "branch": _text(git.get("branch")),
            "commit": _text(git.get("commit_hash")) or _text(git.get("commit")),
            "repo_uri": _text(git.get("repository_url")),
        }
    )
    return {"system": "git", **vcs} if vcs else {}


def _sandbox(payload: dict[str, Any]) -> dict[str, Any]:
    policy = payload.get("sandbox_policy")
    entry = _obj(policy)
    network = entry.get("network_access")
    roots = json_array(entry.get("writable_roots"))
    return without_none(
        {
            "type": _text(entry.get("type")) or _text(policy),
            "network_restricted": (not network) if isinstance(network, bool) else None,
            "writable_roots": (
                [root for root in roots if isinstance(root, str)] if roots is not None else None
            ),
            "approval_mode": _text(payload.get("approval_policy")),
        }
    )


def _instructions(meta: dict[str, Any]) -> str | None:
    return _text(meta.get("instructions")) or _text(_obj(meta.get("base_instructions")).get("text"))


class _Emitter:
    """The walk over a rollout's own records, in file order (module docstring)."""

    def __init__(
        self,
        session_id: str,
        keys: Sequence[str],
        plan: CallPlan,
        blobs: BlobIndex,
        compactions: frozenset[int],
        step_keys: dict[int, StepKey],
        copied: CopiedPrefix | None = None,
        linear_after: frozenset[str] = frozenset(),
    ) -> None:
        self.session_id = session_id
        #: The events no rollback branches after (:func:`codex_events`).
        self._linear_after = linear_after
        self._step_keys = step_keys
        self.events: list[dict[str, Any]] = []
        self.converted: set[int] = set()
        self.content_events = 0
        #: Event id -> the step keys of its record, for the records that have them.
        self.event_keys: dict[str, StepKey] = {}
        #: Action id -> the step keys of its call's record, else of the output that answers it.
        self.action_keys: dict[str, StepKey] = {}
        #: A script's own call -> the script's action id.
        self._script_of: dict[str, str] = {}
        self._keys = keys
        self._plan = plan
        self._blobs = blobs
        self._compactions = compactions
        self._copied = copied
        self._uses: dict[str, int] = {}
        self._now = _EPOCH
        self._moment: datetime | None = None
        #: The current record's own time, when ``_now`` is a later one.
        self._recorded: str | None = None
        self.saw_time = False
        # the trajectory
        self._model: str | None = None
        self._provider: str | None = None
        self._effort: str | None = None
        self._reviewer: str | None = None
        self._environment: dict[str, Any] = {}
        self._trajectory_ours: dict[str, Any] = {}
        self._sent_patch = ""
        self._status: str | None = None
        # the open turn and the open model call
        self._turn_id: str | None = None
        self._turn_has_agent = False
        self._last_response_id: str | None = None
        self._call_open = False
        self._call_model: str | None = None
        self._call_ours: dict[str, Any] = {}
        self._call_ends_in_plain_text = False
        self._action_ours: dict[str, dict[str, Any]] = {}
        # rollbacks
        self._last_exec_event: str | None = None
        self._user_anchors: list[str | None] = []
        self._pending_branch: str | None = None

    # --- ids and time ---------------------------------------------------------
    def _event_id(self, key: str) -> str:
        used = self._uses.get(key, 0)
        self._uses[key] = used + 1
        return key if used == 0 else sub_event_id(key, used)

    def _record_event_id(self, position: int) -> str:
        """The id of the next event of the record at ``position``, noted with the record's step keys."""
        event_id = self._event_id(self._keys[position])
        key = self._step_keys.get(position)
        if key is not None:
            self.event_keys[event_id] = key
        return event_id

    def _note_action(self, position: int, action: dict[str, Any]) -> None:
        """Note the step keys of the record at ``position`` for the action it declares or updates."""
        key = self._step_keys.get(position)
        if key is not None:
            self.action_keys.setdefault(str(action["action_id"]), key)

    def action_step_keys(self) -> dict[str, StepKey]:
        """Each action's step keys once every record is read: a script's own call has its script's.

        A script can be numbered by the output that answers it, which is
        written after the calls the script made, and its call is of the
        script's step whichever step its event lands on.
        """
        keys = dict(self.action_keys)
        for action_id, script in self._script_of.items():
            if script in self.action_keys:
                keys.setdefault(action_id, self.action_keys[script])
        return keys

    def _stamp(self, value: Any) -> str:
        """``value`` as this record's time: never earlier than the record before it.

        A time that is earlier is kept as ``_recorded``, for the step the
        record opens.
        """
        self._recorded = None
        stamp = utc_timestamp(value)
        moment = _moment(stamp) if stamp is not None else None
        if stamp is None or moment is None:
            return self._now
        self.saw_time = True
        if self._moment is not None and moment < self._moment:
            self._recorded = stamp
            return self._now
        self._moment = moment
        return stamp

    @property
    def last_time(self) -> str | None:
        """The time of the last record read, or ``None`` when no record carried one."""
        return self._now if self.saw_time else None

    # --- writers --------------------------------------------------------------
    def _trajectory(self, key: str, patch: dict[str, Any]) -> None:
        self.events.append(
            trajectory_event(
                session_id=self.session_id,
                trajectory_id=self.session_id,
                event_id=self._event_id(key),
                timestamp=self._now,
                patch=patch,
            )
        )

    def _step(
        self,
        position: int,
        step: dict[str, Any],
        *,
        response_id: str | None = None,
        patch: bool = False,
    ) -> None:
        branch = None
        if not patch and self._pending_branch is not None:
            branch, self._pending_branch = self._pending_branch, None
        if not patch and self._copied is not None and self._copied.holds(position):
            # Only an event with content is stamped: one that states metrics or a
            # stop reason alone joins its step by what it leaves unsaid.
            step = {
                **step,
                "original_trajectory_id": self._copied.source,
                "original_trajectory_reason": REASON_FORK,
            }
        event_id = self._record_event_id(position)
        self.events.append(
            step_event(
                session_id=self.session_id,
                trajectory_id=self.session_id,
                event_id=event_id,
                timestamp=self._now,
                step=step,
                response_id=response_id,
                branch_after=branch,
            )
        )
        self._last_exec_event = event_id
        self.converted.add(position)
        if not patch:
            self.content_events += 1

    def _action(
        self, position: int, action: dict[str, Any], *, response_id: str | None = None
    ) -> None:
        event_id = self._record_event_id(position)
        self._note_action(position, action)
        self.events.append(
            action_event(
                session_id=self.session_id,
                trajectory_id=self.session_id,
                event_id=event_id,
                timestamp=self._now,
                action=action,
                response_id=response_id,
            )
        )
        self._last_exec_event = event_id
        self.converted.add(position)
        if "name" in action:
            self.content_events += 1

    def _session_key(self, position: int, *, opening: bool) -> dict[str, Any]:
        """The members that state the session number and primary record of the step a record is in.

        :mod:`.codex_step_keys` has the rule. The primary record is left out
        where it is the id of the event that opens the step, which a reader
        takes anyway.
        """
        key = self._step_keys.get(position)
        if key is None:
            return {}
        primary = None if opening and key.primary == self._keys[position] else key.primary
        return without_none({STEP_SESSION_STEP_ID: key.number, STEP_PRIMARY_UUID: primary})

    def _model_meta(self, name: str | None) -> dict[str, Any]:
        if name is None:
            return {}
        return without_none(
            {"name": name, "provider": self._provider, "reasoning_effort": self._effort}
        )

    def _patch_trajectory(self, key: str, extra: dict[str, Any] | None = None) -> None:
        """Write the agent, the environment and the namespace members, when any of them moved."""
        agent = without_none({"name": AGENT_CODEX, "model": self._model_meta(self._model)})
        patch = without_none(
            {
                "agent": agent,
                "environments": [dict(self._environment)] if self._environment else None,
                "extensions": namespaced(EXTENSION_NAMESPACE, self._trajectory_ours),
            }
        )
        signature = json.dumps(patch, sort_keys=True, ensure_ascii=False)
        if extra is None and signature == self._sent_patch:
            return
        self._sent_patch = signature
        if extra is not None:
            patch["agent"] = {**agent, **_obj(extra.get("agent"))}
            patch.update({name: value for name, value in extra.items() if name != "agent"})
        self._trajectory(key, patch)

    def _set_status(self, position: int, status: str) -> None:
        if status == self._status:
            return
        self._status = status
        self._trajectory(self._keys[position], {"status": status})
        self.converted.add(position)

    # --- the header -----------------------------------------------------------
    def header(
        self, position: int | None, meta: dict[str, Any], first_time: Any, counts: dict[str, int]
    ) -> None:
        self._now = self._stamp(first_time)
        self._provider = _text(meta.get("model_provider"))
        lineage, ours = _lineage(meta, self.session_id)
        self._trajectory_ours = without_none({**ours, **counts})
        self._environment = without_none({"cwd": _text(meta.get("cwd")), "vcs": _vcs(meta)})
        extra = {
            "agent": without_none(
                {
                    "version": _text(meta.get("cli_version")),
                    "system_instructions": _instructions(meta),
                }
            ),
            **lineage,
        }
        self._patch_trajectory(_HEADER_EVENT if position is None else self._keys[position], extra)
        if position is not None:
            self.converted.add(position)

    # --- records --------------------------------------------------------------
    def feed(self, position: int, record: dict[str, Any]) -> None:
        self._now = self._stamp(record.get("timestamp"))
        if self._copied is not None and position == self._copied.end:
            # The copied records end here: the turn and the call they left open are the parent's.
            self._call_ended(abandoned=True)
            self._turn_id = None
            self._turn_has_agent = False
            self._last_response_id = None
        payload = _obj(record.get("payload"))
        record_type = record.get("type")
        kind = payload.get("type")
        if record_type == "turn_context":
            self._turn_context(position, payload)
        elif record_type == COMPACTED_RECORD:
            if position in self._compactions:
                self._compaction(position, payload)
        elif record_type == "token_usage_record":
            self._closing(position)
        elif record_type == "event_msg":
            self._event(position, kind, payload)
        elif record_type == "response_item" and isinstance(kind, str):
            self._item(position, kind, payload)

    def _turn_context(self, position: int, payload: dict[str, Any]) -> None:
        turn_id = _text(payload.get("turn_id"))
        if turn_id is not None and self._turn_id is None:
            self._turn_id = turn_id
        settings = _obj(_obj(payload.get("collaboration_mode")).get("settings"))
        self._model = _text(payload.get("model")) or self._model
        self._effort = (
            _text(payload.get("effort")) or _text(settings.get("reasoning_effort")) or self._effort
        )
        self._reviewer = _text(payload.get("approvals_reviewer")) or self._reviewer
        cwd = _text(payload.get("cwd"))
        if cwd is not None:
            self._environment["cwd"] = cwd
        sandbox = _sandbox(payload)
        if sandbox:
            self._environment["sandbox"] = sandbox
        before = len(self.events)
        self._patch_trajectory(self._keys[position])
        if len(self.events) > before:
            self.converted.add(position)

    def _event(self, position: int, kind: Any, payload: dict[str, Any]) -> None:
        if not isinstance(kind, str):
            return
        if kind in {"task_started", "turn_started"}:
            self._turn_id = _text(payload.get("turn_id"))
            self._turn_has_agent = False
            self._last_response_id = None
            self._call_open = False
            if self._status is not None:
                self._set_status(position, STATUS_RUNNING)
        elif kind in {"task_complete", "turn_complete"}:
            self._end_turn(position, STOP_COMPLETED)
        elif kind == "turn_aborted":
            self._end_turn(position, STOP_CANCELLED)
        elif kind == "token_count":
            self._closing(position)
        elif kind == "item_completed":
            self._item_completed(position, payload)
        elif kind == COMPACTED_EVENT:
            if position in self._compactions:
                self._compaction(position, payload)
        elif kind == "thread_rolled_back":
            self._rollback(position, payload)
        elif kind == "error":
            self._error(position, payload)
        elif "approval" in kind:
            self._approval(position, kind, payload)

    def _item(self, position: int, kind: str, payload: dict[str, Any]) -> None:
        if kind == "message":
            self._message(position, payload)
        elif kind == "reasoning":
            parts = _reasoning_parts(payload)
            self._agent_step(position, parts, {} if parts else {STEP_EMPTY_REASONING: True})
        elif kind in CALL_ITEM_TYPES:
            self._call(position, kind, payload)
        elif kind == WEB_SEARCH_ITEM:
            self._web_search(position, payload)
        elif kind in OUTPUT_ITEM_TYPES:
            self._output(position, payload)

    # --- steps ----------------------------------------------------------------
    def _call_ended(self, *, abandoned: bool) -> None:
        """The open model call takes no more records: the next agent record begins a step.

        A tool output ends the call's step and leaves its usage to come. A
        ``user`` or ``system`` step abandons the call: no later usage is its.
        """
        self._call_open = False
        self._call_ends_in_plain_text = False
        if abandoned:
            self._call_model = None

    def _agent_step(
        self,
        position: int,
        content: list[dict[str, Any]],
        ours: dict[str, Any],
        actions: list[dict[str, Any]] | None = None,
    ) -> None:
        """One record of a model call: the call's step gains ``content`` (and ``actions``)."""
        first = not self._call_open
        if first:
            self._call_open = True
            self._call_model = self._model
            self._call_ours = without_none({MEMBER_RECORDED_TIME: self._recorded})
        if self._turn_id is not None:
            self._call_ours[STEP_TURN_ID] = self._turn_id
        self._call_ours.update(ours)
        if STEP_SESSION_STEP_ID not in self._call_ours:
            self._call_ours.update(self._session_key(position, opening=first))
        step: dict[str, Any] = {
            "source": SOURCE_AGENT,
            "model": self._model_meta(self._call_model) if first else None,
            "content": content,
            "actions": actions,
            "extensions": namespaced(EXTENSION_NAMESPACE, self._call_ours),
        }
        response_id = self._plan.response_ids.get(position)
        self._step(position, step, response_id=response_id)
        self._turn_has_agent = True
        self._last_response_id = response_id
        self._call_ends_in_plain_text = False

    def _message(self, position: int, payload: dict[str, Any]) -> None:
        role = payload.get("role", "user")
        text = message_text(payload)
        if role == "assistant":
            self._assistant(position, payload, text)
            return
        person = role == "user" and typed_by_person(payload)
        source = SOURCE_USER if person else SOURCE_SYSTEM
        refs = self._blobs.by_record_key.get(self._keys[position], ())
        ours = {
            STEP_ROLE: role if isinstance(role, str) and role != source else None,
            STEP_TURN_ID: self._turn_id,
            STEP_CONTENT_KINDS: _content_kinds(payload),
            IMAGES: _image_entries(refs),
            MEMBER_RECORDED_TIME: self._recorded,
            **self._session_key(position, opening=True),
        }
        if person:
            self._user_anchors.append(self._last_exec_event)
            self._turn_has_agent = False
            self._last_response_id = None
        self._call_ended(abandoned=True)
        self._step(
            position,
            {
                "source": source,
                "content": [text_part(text)] if text else None,
                "extensions": namespaced(EXTENSION_NAMESPACE, ours),
            },
        )

    def _assistant(self, position: int, payload: dict[str, Any], text: str) -> None:
        if not text:
            self._agent_step(position, [], {STEP_EMPTY_MESSAGE: True})
            return
        phase = _text(payload.get("phase"))
        if phase is not None:
            part = text_part(text)
            part["extensions"] = {EXTENSION_NAMESPACE: {PART_PHASE: phase}}
        else:
            # Two plain text parts of one step fold into one with no separator;
            # a blank line keeps the second message apart from the first.
            joined = self._call_open and self._call_ends_in_plain_text
            part = text_part(f"\n\n{text}" if joined else text)
        self._agent_step(position, [part], {})
        self._call_ends_in_plain_text = phase is None

    def _declare(self, position: int, action: dict[str, Any], ours: dict[str, Any]) -> None:
        action_id = str(action["action_id"])
        self._action_ours[action_id] = without_none(ours)
        action["extensions"] = namespaced(EXTENSION_NAMESPACE, self._action_ours[action_id])
        self._note_action(position, action)
        self._agent_step(
            position, [{"type": "action", "action_id": action_id}], {}, [without_none(action)]
        )

    def _call(self, position: int, kind: str, payload: dict[str, Any]) -> None:
        action_id = self._plan.action_ids[position]
        name = _text(payload.get("name")) or kind
        raw = payload.get("arguments" if kind == "function_call" else "input")
        canonical = None
        if kind == "custom_tool_call" and name == EXEC_TOOL and isinstance(raw, str):
            canonical = {
                "type": "script_exec",
                "script_exec": {"language": "javascript", "source": raw},
            }
        raw_id = _text(payload.get("call_id"))
        self._declare(
            position,
            {
                "action_id": action_id,
                "type": "tool",
                "name": name,
                "arguments": _arguments(raw),
                "start_time": self._now,
                "canonical": canonical,
            },
            {
                ACTION_NAMESPACE: _text(payload.get("namespace")),
                ACTION_ITEM_TYPE: kind,
                ACTION_STATUS: _text(payload.get("status")),
                ACTION_CALL_ID: raw_id if raw_id != action_id else None,
            },
        )

    def _web_search(self, position: int, payload: dict[str, Any]) -> None:
        self._declare(
            position,
            {
                "action_id": self._plan.action_ids[position],
                "type": "tool",
                "name": WEB_SEARCH_ITEM,
                "arguments": _web_search_arguments(_obj(payload.get("action"))),
                "start_time": self._now,
            },
            {ACTION_ITEM_TYPE: WEB_SEARCH_ITEM, ACTION_STATUS: _text(payload.get("status"))},
        )

    def _output(self, position: int, payload: dict[str, Any]) -> None:
        action_id = self._plan.action_ids[position]
        text, metadata = _output_content(payload.get("output"))
        outcome = self._plan.outcomes.get(action_id)
        raw_id = _text(payload.get("call_id"))
        refs = self._blobs.by_tool_call_id.get(raw_id, ()) if raw_id is not None else ()
        ours = self._action_ours.setdefault(action_id, {})
        ours.update(
            without_none(
                {
                    ACTION_EXIT_CODE: outcome.exit_code if outcome is not None else None,
                    ACTION_TOOL_METADATA: metadata,
                    IMAGES: _image_entries(refs),
                }
            )
        )
        action: dict[str, Any] = {
            "action_id": action_id,
            "output": [text_part(text)] if text else None,
            "errored": outcome.errored if outcome is not None else None,
            "end_time": self._now,
            "extensions": namespaced(EXTENSION_NAMESPACE, ours),
        }
        if position in self._plan.orphan_outputs:
            if self._recorded is not None and not self._call_open:
                # No call is open for this output to join, so it opens a step
                # of its own, which states the record's time like any other.
                self._step(
                    position,
                    {
                        "source": SOURCE_AGENT,
                        "extensions": namespaced(
                            EXTENSION_NAMESPACE, {MEMBER_RECORDED_TIME: self._recorded}
                        ),
                    },
                    patch=True,
                )
            ours[ACTION_ITEM_TYPE] = payload.get("type")
            if raw_id is not None and raw_id != action_id:
                ours[ACTION_CALL_ID] = raw_id
            action.update(
                type="tool",
                name=_text(payload.get("name")) or "unknown",
                start_time=self._now,
                extensions=namespaced(EXTENSION_NAMESPACE, ours),
            )
        self._action(position, action)
        self._call_ended(abandoned=False)

    def _item_completed(self, position: int, payload: dict[str, Any]) -> None:
        parent = self._plan.nested_parents.get(position)
        if parent is not None:
            self._nested(position, payload, parent)
        elif position in self._compactions:
            self._compaction(position, {})

    def _nested(self, position: int, payload: dict[str, Any], parent: str) -> None:
        """A call a code-mode script made: a child action of the script's, whole in one event."""
        item = _obj(payload.get("item"))
        call = nested_tool_call(payload, parent)
        # An MCP item can state its arguments as JSON text, which the model wrote.
        stated = item.get("arguments")
        arguments = call["arguments"]
        if isinstance(stated, str) and item.get("type") != "CommandExecution":
            arguments = _arguments(stated)
        outcome = item_outcome(item)
        content = nested_result_content(item)
        action_id = self._plan.action_ids[position]
        self._script_of[action_id] = parent
        end = _from_ms(payload.get("completed_at_ms")) or self._now
        start = _from_ms(payload.get("started_at_ms")) or end
        first, last = _moment(start), _moment(end)
        if first is None or last is None or first > last:
            start = end
        ours = {
            ACTION_VIA: VIA_EXEC,
            ACTION_DURATION_MS: _obj(call.get("extra")).get("duration_ms"),
            ACTION_EXIT_CODE: outcome.exit_code if outcome is not None else None,
            IMAGES: _image_entries(self._blobs.by_tool_call_id.get(action_id, ())),
        }
        self._action(
            position,
            {
                "action_id": action_id,
                "type": "tool",
                "name": str(call["function_name"]),
                "arguments": arguments,
                "parent_action_id": parent,
                "start_time": start,
                "end_time": end,
                "output": [text_part(content)] if content else None,
                "errored": outcome.errored if outcome is not None else None,
                "extensions": namespaced(EXTENSION_NAMESPACE, ours),
            },
            response_id=self._plan.response_ids.get(position),
        )

    def _approval(self, position: int, kind: str, payload: dict[str, Any]) -> None:
        action_id = self._plan.action_ids.get(position)
        if action_id is None:
            return
        decision, stated = _decision(payload.get("decision"))
        reason = _text(payload.get("reason"))
        ours = self._action_ours.setdefault(action_id, {})
        ours[ACTION_APPROVAL_EVENT] = kind
        if stated is not None:
            ours[ACTION_APPROVAL_DECISION] = stated
        approval = None
        if decision is None:
            if reason is not None:
                ours[ACTION_APPROVAL_REASON] = reason
        else:
            approval = without_none(
                {
                    "decision": decision,
                    "authority": "user" if self._reviewer in {None, "user"} else "agent",
                    "reason": reason,
                    "decision_time": self._now,
                }
            )
        self._action(
            position,
            {
                "action_id": action_id,
                "approval": approval,
                "extensions": namespaced(EXTENSION_NAMESPACE, ours),
            },
        )

    # --- the end of a call and of a turn ---------------------------------------
    def _closing(self, position: int) -> None:
        closing = self._plan.closings.get(position)
        usage = normalize_usage(closing.usage) if closing is not None else None
        if closing is None or usage is None:
            return
        model = self._model if closing.without_items else self._call_model or self._model
        step: dict[str, Any] = {
            "source": SOURCE_AGENT,
            "metrics": step_metrics(usage, model),
            "stop_reason": STOP_TOOLS if closing.actions else STOP_COMPLETED,
        }
        if closing.without_items:
            step["model"] = self._model_meta(model)
            step["extensions"] = namespaced(
                EXTENSION_NAMESPACE, {STEP_NO_ITEMS: True, MEMBER_RECORDED_TIME: self._recorded}
            )
        self._step(position, step, response_id=closing.response_id, patch=not closing.without_items)
        self._turn_has_agent = True
        self._last_response_id = closing.response_id
        self._call_open = False
        self._call_model = None

    def _end_turn(self, position: int, stop_reason: str) -> None:
        if self._turn_has_agent:
            self._step(
                position,
                {"source": SOURCE_AGENT, "stop_reason": stop_reason},
                response_id=self._last_response_id,
                patch=True,
            )
        self._set_status(position, stop_reason)
        self._turn_id = None
        if stop_reason == STOP_CANCELLED:
            self._call_open = False

    def _compaction(self, position: int, payload: dict[str, Any]) -> None:
        summary = _text(payload.get("message"))
        history = json_array(payload.get("replacement_history"))
        ours = {
            COMPACTION_WINDOW_NUMBER: _int(payload.get("window_number")),
            COMPACTION_WINDOW_ID: _text(payload.get("window_id")),
            COMPACTION_RESPONSE_ID: _text(payload.get("compaction_response_id")),
            COMPACTION_HISTORY_ITEMS: len(history) if history is not None else None,
        }
        compaction = without_none(
            {
                "boundary": "replace",
                "summary": summary,
                "extensions": namespaced(EXTENSION_NAMESPACE, ours),
            }
        )
        self._call_ended(abandoned=True)
        self._step(
            position,
            {
                "source": SOURCE_SYSTEM,
                "compaction": compaction,
                "content": [text_part(summary)] if summary else None,
                "extensions": namespaced(
                    EXTENSION_NAMESPACE, {MEMBER_RECORDED_TIME: self._recorded}
                ),
            },
        )

    def _rollback(self, position: int, payload: dict[str, Any]) -> None:
        """``num_turns`` user turns are undone: the next step continues from before the first of them."""
        turns = max(1, _int(payload.get("num_turns")) or 1)
        if not self._user_anchors:
            return
        index = max(0, len(self._user_anchors) - turns)
        anchor = self._user_anchors[index]
        del self._user_anchors[index:]
        self._call_open = False
        self._turn_has_agent = False
        self._last_response_id = None
        if anchor is not None:
            self.converted.add(position)
            if anchor in self._linear_after:
                # The undone turns had added to the step that holds the anchor, so a branch
                # after it would leave that step in the sibling trajectory as a copy: the
                # next step is written after the last one.
                return
            self._pending_branch = anchor
            self._last_exec_event = anchor

    def _error(self, position: int, payload: dict[str, Any]) -> None:
        message = _text(payload.get("message")) or "error"
        self._call_ended(abandoned=True)
        self._step(
            position,
            {
                "source": SOURCE_SYSTEM,
                "content": [text_part(message)],
                "error": {"message": message},
                "extensions": namespaced(
                    EXTENSION_NAMESPACE,
                    {STEP_EVENT: "error", MEMBER_RECORDED_TIME: self._recorded},
                ),
            },
        )
        self._set_status(position, STATUS_FAILED)


def _compaction_rank(entry: dict[str, Any]) -> int | None:
    """How rich a record of a compaction is, richest first, or ``None`` for any other record."""
    record_type = entry.get("type")
    if record_type == COMPACTED_RECORD:
        return 0
    if record_type != "event_msg":
        return None
    payload = _obj(entry.get("payload"))
    if payload.get("type") == COMPACTED_EVENT:
        return 1
    is_item = payload.get("type") == "item_completed"
    return 2 if is_item and _obj(payload.get("item")).get("type") == COMPACTION_ITEM else None


def _ends_compaction(entry: dict[str, Any]) -> bool:
    """Whether a record is past a compaction's own: a response item, or the start of a turn."""
    if entry.get("type") == "response_item":
        return True
    if entry.get("type") != "event_msg":
        return False
    return _text(_obj(entry.get("payload")).get("type")) in _TURN_STARTS


def _compaction_steps(records: Sequence[Any], own: Sequence[bool]) -> frozenset[int]:
    """The records that each become a compaction's step.

    Codex writes up to three records for one compaction, next to each other:
    the ``compacted`` record with the summary, a ``context_compacted`` event
    and a completed ``ContextCompaction`` item. Which of them a rollout holds
    depends on the release that wrote that part of it. The records of one
    compaction are the run of them that no response item and no turn start
    interrupts, and the step is made from the richest form in the run: once
    for each record of that form, so two compactions in a row stay two.
    """
    chosen: set[int] = set()
    run: dict[int, list[int]] = {}
    for position, record in enumerate(records):
        entry = json_object(record)
        if not own[position] or entry is None:
            continue
        rank = _compaction_rank(entry)
        if rank is not None:
            run.setdefault(rank, []).append(position)
        elif run and _ends_compaction(entry):
            chosen.update(run[min(run)])
            run = {}
    if run:
        chosen.update(run[min(run)])
    return frozenset(chosen)


def _copied_prefix(
    records: Sequence[Any], own: Sequence[bool], meta_position: int | None, meta: dict[str, Any]
) -> CopiedPrefix | None:
    """The records a person's fork copied from its parent thread, if its rollout holds them."""
    forked_from, own_id = _text(meta.get("forked_from_id")), _text(meta.get("id"))
    if meta_position is None or forked_from is None or own_id is None or _is_subagent(meta):
        return None
    if forked_from == own_id:
        return None
    holds_another_thread = False
    for position in range(meta_position + 1, len(records)):
        entry = json_object(records[position])
        if not own[position] or entry is None:
            continue
        payload = _obj(entry.get("payload"))
        if entry.get("type") == "session_meta":
            holds_another_thread = holds_another_thread or _text(payload.get("id")) not in {
                None,
                own_id,
            }
        elif (
            entry.get("type") == "event_msg"
            and payload.get("type") == _SETTINGS_APPLIED
            and payload.get("thread_id") == own_id
        ):
            if not holds_another_thread:
                return None
            return CopiedPrefix(source=forked_from, start=meta_position, end=position)
    return None


def _counts(
    records: Sequence[Any], own: Sequence[bool], copied: CopiedPrefix | None
) -> dict[str, int]:
    """The trajectory's counts of what no event is built from, and of what a fork copied."""
    counts: dict[str, int] = {}
    inherited = sum(1 for flag in own if not flag)
    if inherited:
        counts[TRAJECTORY_INHERITED_RECORDS] = inherited
    if copied is not None:
        counts[TRAJECTORY_COPIED_RECORDS] = sum(
            1 for position in range(copied.start + 1, copied.end) if own[position]
        )
    stored_images = 0
    for position, record in enumerate(records):
        entry = json_object(record)
        if not own[position] or entry is None:
            continue
        stored_images += stored_image_count(entry)
        kind = _obj(entry.get("payload")).get("type")
        member = _COUNTED_ITEMS.get(kind) if isinstance(kind, str) else None
        if entry.get("type") == "response_item" and member is not None:
            counts[member] = counts.get(member, 0) + 1
    if stored_images:
        counts[TRAJECTORY_STORED_IMAGES] = stored_images
    return counts


def codex_events(
    records: Sequence[Any],
    keys: Sequence[str],
    *,
    fallback_session_id: str,
    blob_index: BlobIndex | None = None,
    linear_after: frozenset[str] = frozenset(),
) -> CodexEvents:
    """Map one rollout's parsed records to the records of an ATIF v2 events document.

    Parameters
    ----------
    records
        The rollout's JSON records in file order, inline images already
        lifted out by :func:`~atif_converter.domain.blobs.extract_codex_blobs`.
    keys
        Each record's id, parallel to ``records``: the ``uuid`` of its edge.
    fallback_session_id
        The session id of a rollout whose ``session_meta`` states none: the
        file's stem.
    blob_index
        Where each lifted image sat, for ``extensions[ns].images``.
    linear_after
        The events no rollback branches after: the caller passes the ones the
        consolidator showed to be inside a step that the undone turns had
        added to
        (:func:`atif_converter.application.v2_conversion.forks_inside_a_step`).
    """
    flags = inherited_record_flags(records)
    own = [True] * len(records) if flags is None else [not flag for flag in flags]
    meta_position = next(
        (
            position
            for position, record in enumerate(records)
            if own[position] and _obj(record).get("type") == "session_meta"
        ),
        None,
    )
    meta = _obj(_obj(records[meta_position]).get("payload")) if meta_position is not None else {}
    session_id = _text(meta.get("id")) or fallback_session_id
    copied = _copied_prefix(records, own, meta_position, meta)
    plan = plan_calls(records, own, keys, copied_end=None if copied is None else copied.end)
    emitter = _Emitter(
        session_id,
        keys,
        plan,
        blob_index or BlobIndex(),
        _compaction_steps(records, own),
        codex_step_keys(records, own, keys),
        copied,
        linear_after,
    )
    first_time = next(
        (
            _obj(record).get("timestamp")
            for position, record in enumerate(records)
            if own[position] and utc_timestamp(_obj(record).get("timestamp")) is not None
        ),
        None,
    )
    emitter.header(meta_position, meta, first_time, _counts(records, own, copied))
    for position, record in enumerate(records):
        entry = json_object(record)
        if own[position] and entry is not None:
            emitter.feed(position, entry)
    return CodexEvents(
        session_id=session_id,
        records=(meta_record(), *emitter.events),
        create_time=emitter.last_time,
        converted=frozenset(emitter.converted),
        content_events=emitter.content_events,
        step_keys=emitter.event_keys,
        action_step_keys=emitter.action_step_keys(),
    )


__all__ = [
    "HARNESS_MARKERS",
    "STEP_EVENT_TYPES",
    "STEP_ITEM_TYPES",
    "STEP_RECORD_TYPES",
    "CodexEvents",
    "codex_events",
    "typed_by_person",
]

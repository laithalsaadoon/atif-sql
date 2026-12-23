# SPDX-License-Identifier: Apache-2.0

"""What a session's own records say, for the oracle to hold a difference to.

When the two converters disagree about a step or an action, whether the
disagreement is an accepted one depends on the raw record behind it: a user
step only this repository's emitter writes is accepted when the record is one
the harness marked ``isMeta``, and is a finding when it is anything else. So
each difference carries facts about the record it sits on, and the matcher in
:mod:`.classification` compares them. This module derives the facts. It reads
the session files itself, with the tool's own line reader, and takes nothing
from either converter's output, so a fact is a fact about the log.

Two kinds of fact come from here. A NAME says what a record or a call is
(:data:`CLAUDE_KINDS`, :data:`CODEX_KINDS`, :meth:`RawIndex.call_name`). An
EXPECTATION says what the log states where this repository's output states a
value the official output does not: the token counts of a model call, its
response id, the transcript a copied record belongs to, the call that spawned
a subagent, the calls a script ran. A difference is accepted only when this
repository's value is the one the log states, so a wrong value cannot pass
behind an entry written for a right one.

Structure is read: types, roles, ids, flags, counts, times and the three
Unicode line boundaries a JSON string may hold unescaped. Of a Codex message's
text only its first and last tag are read, and compared with the tags the
Codex harness writes; of a Claude Code user record's text, whether it is an
interruption notice and whether its two ends are the elements Claude Code
wraps a command in. No text of a session leaves this module.

CLAUDE CODE. A record is known by its ``uuid``, which is also the event id
both converters give it. Beside its kind sit: how many of the session's
transcript files hold the record (a forked subagent's transcript repeats its
parent's records) and which of them it belongs to; whether its line holds
U+2028, U+2029 or U+0085, which a reader that splits on every Unicode line
boundary cuts in two; and, for an assistant record, the usage and the
response id it states.

A CLAUDE CODE COMMAND. When a person runs a slash command, Claude Code writes
user records of its own into the transcript: one that names the command
(``<command-name>``, ``<command-message>`` and ``<command-args>``, in that
order) and one with what the command printed (``<local-command-stdout>``).
Neither is marked ``isMeta``. Such a record is ``user-command``
(:func:`command_markup`): its text, without the white space around it, opens
with one of :data:`CLAUDE_COMMAND_ELEMENTS` and closes with one. A recording
of Claude Code 2.1.357 that types ``/compact`` holds the first four elements;
``local-command-stderr`` is the other stream of the same wrapper, listed with
them by the lake's authorship rules
(``atif_duck.domain.authorship.AUTHOR_PREFIX_RULES``). The caveat that release
writes ahead of the command (``<local-command-caveat>``) is marked ``isMeta``
and is ``user-meta`` like any other such record.

CODEX. A record is known by the id the converter's edges give it
(:func:`atif_converter.domain.codex_edges.codex_edge_ids`), which is the
event id this repository's emitter writes. The official adapter numbers its
events, so a step of its output is tied to the records stamped with the
step's start time instead.

A CODEX USAGE BLOCK states ``input_tokens``, ``output_tokens``, and often
``cached_input_tokens``, ``cache_write_input_tokens``,
``reasoning_output_tokens`` and ``total_tokens``. ATIF counts inclusively:
the input holds the cache tokens and the output holds the reasoning tokens.
Whether a block's ``input_tokens`` already holds its cache tokens, and its
``output_tokens`` its reasoning tokens, is read off the block: of the
readings, the one whose input and output add up to the block's own
``total_tokens``. A count smaller than the part it would have to hold is
never the inclusive one. When the block's total settles nothing, the counts
are read as written (:func:`codex_usage`).

A CODEX ``role: user`` MESSAGE is the harness's, not a person's, when every
text block it holds is one whole fragment the harness writes into the
conversation (:func:`harness_fragment`). The test is the one Codex itself
uses to tell such a message from a prompt, read from its source at release
``rust-v0.179.0`` (paths under ``codex-rs/``): ``is_contextual_user_fragment``
(``core/src/context/contextual_user_message.rs:98-103``) takes a hook prompt
or any matcher of ``CONTEXTUAL_USER_FRAGMENT_MATCHERS`` (``:21-34``), each on
the block without the white space around it:

* a marked fragment (:data:`CODEX_HARNESS_MARKERS`) starts with its opening
  and ends with its closing, compared without ASCII case
  (``context-fragments/src/fragment.rs:163-177``);
* the internal context is ``<codex_internal_context source="NAME">`` to its
  closing tag, ``NAME`` a lowercase letter and then lowercase letters, digits
  and underscores, or ``<goal_context>`` to its closing tag, and case counts
  (``core/src/context/internal_model_context.rs:98-135``);
* additional context is ``<external_KEY>`` to ``</external_KEY>`` for one
  ``KEY``, and case counts
  (``core/src/context/world_state/additional_context.rs:96-101``);
* a hook prompt is one ``hook_prompt`` element whose ``hook_run_id`` is not
  blank (``protocol/src/items.rs:822-830``, which parses the XML; here the
  element is read by its opening tag and its end);
* a warning an earlier release stored as a user message is one of three texts
  (``contextual_user_message.rs:37-45``).

Two marked fragments are written by the harness and absent from that matcher
list: ``<user_instructions>`` (``protocol/src/protocol.rs:130-131``) and the
``<user_action>`` note of a review
(``core/templates/review/history_message_completed.md:1-7``). They are read
like the others. A message whose labels (``content_item_kinds``) name a
``user.*`` kind is a person's whatever its text, and one whose labels name
only other kinds is context.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final, cast

from atif_conformance.scan import transcript_lines
from atif_converter.domain.agents import AgentSource
from atif_converter.domain.codex_edges import codex_edge_ids

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence
    from pathlib import Path

#: What a record or a call nobody could place reads as.
UNKNOWN: Final = "unknown"

#: The names a Claude Code record can have.
CLAUDE_KINDS: Final = (
    "user",
    "user-meta",
    "user-interruption",
    "user-command",
    "tool-result",
    "tool-result-repeat",
    "compact-summary",
    "assistant",
    "assistant-synthetic",
    "compact-boundary",
    "api-error",
    "system",
    "other",
)

#: The names a Codex record can have.
CODEX_KINDS: Final = (
    "message-user",
    "message-context",
    "message-harness-context",
    "message-developer",
    "message-assistant",
    "message-assistant-empty",
    "reasoning",
    "call",
    "call-output",
    "usage",
    "usage-exclusive",
    "usage-reasoning-outside",
    "compacted",
    "event",
    "other",
)

#: The marked fragments the Codex harness writes into a ``role: user`` message:
#: ``(opening, closing)`` -> the place in the Codex source (``codex-rs/`` at
#: ``rust-v0.179.0``) that states the two markers. The first eight are markers of
#: ``CONTEXTUAL_USER_FRAGMENT_MATCHERS``; the last two are written by the harness and
#: read by no matcher of that list (module docstring).
CODEX_HARNESS_MARKERS: Final[dict[tuple[str, str], str]] = {
    ("# AGENTS.md instructions", "</INSTRUCTIONS>"): "core/src/context/user_instructions.rs:30-32",
    ("<environment_context>", "</environment_context>"): "protocol/src/protocol.rs:132-133",
    (
        "<agent_message_board_notification>",
        "</agent_message_board_notification>",
    ): "core/src/context/agent_message_board_notification.rs:23-24",
    ("<skill>", "</skill>"): "ext/skills/src/fragments.rs:105",
    ("<user_shell_command>", "</user_shell_command>"): "core/src/context/user_shell_command.rs:46",
    ("<turn_aborted>", "</turn_aborted>"): "core/src/context/turn_aborted.rs:36",
    (
        "<subagent_notification>",
        "</subagent_notification>",
    ): "core/src/context/subagent_notification.rs:37",
    (
        "<recommended_plugins>",
        "</recommended_plugins>",
    ): "core/src/context/recommended_plugins_instructions.rs:52",
    ("<user_instructions>", "</user_instructions>"): "protocol/src/protocol.rs:130-131",
    (
        "<user_action>",
        "</user_action>",
    ): "core/templates/review/history_message_completed.md:1-7",
}
#: The legacy goal context (``core/src/context/internal_model_context.rs:12-13``, ``:122-125``).
_GOAL_CONTEXT: Final = ("<goal_context>", "</goal_context>")
#: ``core/src/context/internal_model_context.rs:98-116`` and ``:127-135``.
_INTERNAL_CONTEXT: Final = re.compile(
    r'\A<codex_internal_context source="[a-z][a-z0-9_]*">.*</codex_internal_context>\Z',
    re.DOTALL,
)
#: ``core/src/context/world_state/additional_context.rs:96-101``.
_EXTERNAL_CONTEXT: Final = re.compile(r"\A<external_([^>]*)>.*</external_\1>\Z", re.DOTALL)
#: ``protocol/src/items.rs:822-830``.
_HOOK_PROMPT: Final = re.compile(
    r'\A<hook_prompt\s+hook_run_id="([^"]*)"\s*>.*</hook_prompt>\Z', re.DOTALL
)
#: ``core/src/context/contextual_user_message.rs:37-45``: how each warning starts, and how
#: the second ends.
_LEGACY_WARNINGS: Final = (
    ("Warning: The maximum number of unified exec processes you can keep open is", ""),
    (
        "Warning: apply_patch was requested via ",
        "Use the apply_patch tool instead of exec_command.",
    ),
    ("Warning: Your account was flagged for potentially high-risk cyber activity", ""),
)
_ASCII_LOWER: Final = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")

#: A record, or a call, of the part of a Codex sub-agent rollout copied from its parent.
INHERITED: Final = "inherited"
#: A record whose line holds a Unicode line separator.
LINE_SEPARATOR: Final = "line-separator"
#: A record or a call that more than one transcript file of the session holds.
COPIED: Final = "copied"
#: A call made from inside another call (a command a script ran).
NESTED: Final = "nested"
#: A call made on a ``call_id`` an earlier call of the rollout already used.
REPEATED_CALL_ID: Final = "repeated-call-id"
#: A tool call, when nothing else is to be said about it.
CALL: Final = "call"
#: A Codex assistant message with no text.
EMPTY_ASSISTANT: Final = "message-assistant-empty"
#: A Codex usage block whose ``input_tokens`` leaves the cache tokens out.
EXCLUSIVE_USAGE: Final = "usage-exclusive"
#: A Codex usage block whose ``output_tokens`` leaves the reasoning tokens out (and whose
#: ``input_tokens`` holds its cache tokens: a block that leaves both out is the kind above).
REASONING_OUTSIDE_USAGE: Final = "usage-reasoning-outside"
#: A Claude Code assistant record the harness wrote itself, under the ``<synthetic>`` model.
SYNTHETIC_ASSISTANT: Final = "assistant-synthetic"
#: What :meth:`RawIndex.condition` gives a step whose records say nothing about its metrics.
NO_CONDITION: Final = "-"

#: The main transcript of a Claude Code session, where a subagent's transcript is its agent id.
MAIN: Final = ""
#: How a Codex rollout came to be, by its ``session_meta``.
LINEAGE_ROOT: Final = "root"
LINEAGE_FORK: Final = "fork"
LINEAGE_SUBAGENT: Final = "subagent"

#: What the harness writes into a user record when a person interrupts a turn.
_INTERRUPTIONS: Final = frozenset(
    {"[Request interrupted by user]", "[Request interrupted by user for tool use]"}
)
#: The elements Claude Code wraps a command a person ran in, in the user records it writes
#: for one (module docstring): the command's name, message and arguments, and its output.
CLAUDE_COMMAND_ELEMENTS: Final = (
    "command-name",
    "command-message",
    "command-args",
    "local-command-stdout",
    "local-command-stderr",
)
#: What the harness writes for a call the user refused, in the record and in the result.
_REJECTION_RESULT: Final = "User rejected tool use"
_REJECTION_TEXT: Final = "The user doesn't want to proceed with this tool use."
#: U+2028, U+2029 and U+0085 as UTF-8: JSON lets a string hold each unescaped.
_SEPARATORS: Final = (b"\xe2\x80\xa8", b"\xe2\x80\xa9", b"\xc2\x85")
_SUBAGENT_PREFIX: Final = "agent-"
_TRANSCRIPT_SUFFIX: Final = ".jsonl"
_SIDECAR_SUFFIX: Final = ".meta.json"
_SYNTHETIC_MODEL: Final = "<synthetic>"
_PASSTHROUGH: Final = "internal_chat_message_metadata_passthrough"
_CALL_ITEMS: Final = frozenset({"function_call", "custom_tool_call", "local_shell_call"})
#: The kinds of Codex record that never start a step: bookkeeping, usage, a call's output.
_NEVER_OPENS_A_STEP: Final = frozenset(
    {"other", "usage", EXCLUSIVE_USAGE, REASONING_OUTSIDE_USAGE, "call-output"}
)
_OUTPUT_ITEMS: Final = frozenset({"function_call_output", "custom_tool_call_output"})
#: The completed items a code-mode script's own calls are recorded as.
_NESTED_ITEMS: Final = frozenset({"CommandExecution", "McpToolCall"})
_SCRIPT_TOOL: Final = "exec"
#: How the output of a script that failed starts.
_SCRIPT_FAILED: Final = "Script failed"


@dataclass(frozen=True, slots=True)
class RawRecord:
    """One raw record: its name, and the facts beside it."""

    kind: str
    #: How many transcript files of the session hold the record (Claude Code).
    files: int = 1
    #: Whether the record's line holds U+2028, U+2029 or U+0085.
    separator: bool = False
    #: Whether the record is part of a sub-agent rollout's copied prefix (Codex).
    inherited: bool = False
    #: The transcript the record belongs to: :data:`MAIN` or a subagent's id (Claude Code).
    #: ``None`` when the log does not settle it.
    home: str | None = None
    #: Where the record stands among the records read, first to last.
    order: int = 0
    #: The instant the record is stamped with.
    instant: datetime | None = None
    #: The token counts the record's usage states, read inclusively; ``None`` for a record
    #: that states no usage, or whose usage block does not say how it counts.
    tokens: Mapping[str, int] | None = None
    #: The provider's id for the response the record belongs to, when it states one.
    response_id: str | None = None


@dataclass(frozen=True, slots=True)
class RawCall:
    """One tool call id: where the log makes the call, how often, and how it was answered."""

    #: How many transcript files hold a call with this id (Claude Code).
    files: int = 1
    separator: bool = False
    #: How many calls the rollout makes on this id (Codex).
    calls: int = 1
    inherited: bool = False
    #: The transcript the call belongs to, as :attr:`RawRecord.home` (Claude Code).
    home: str | None = None
    #: What the log says of the call's failure: the ``is_error`` of its first result (Claude
    #: Code); for a script, whether a call it ran failed or its output says it did (Codex).
    #: ``None`` when nothing says.
    errored: bool | None = None
    #: Whether the record that answers the call states a permission decision.
    decided: bool = False

    def name(self) -> str:
        """What there is to say about the call: the first of these facts that holds."""
        if self.separator:
            return LINE_SEPARATOR
        if self.inherited:
            return INHERITED
        if self.calls > 1:
            return REPEATED_CALL_ID
        return COPIED if self.files > 1 else CALL


@dataclass(slots=True)
class RawIndex:
    """What one session's files say, by record id and by call id."""

    agent: AgentSource
    records: dict[str, RawRecord] = field(default_factory=dict[str, RawRecord])
    calls: dict[str, RawCall] = field(default_factory=dict[str, RawCall])
    #: The ids of the subagents that have a transcript file (Claude Code).
    transcripts: frozenset[str] = frozenset()
    #: Each stamped instant, and the records stamped with it (Codex).
    instants: dict[datetime, list[RawRecord]] = field(
        default_factory=dict[datetime, list[RawRecord]]
    )
    #: Each completed item of a script's own call, with the scripts open when it completed (Codex).
    nested: dict[str, frozenset[str]] = field(default_factory=dict[str, frozenset[str]])
    #: Each subagent a spawn result or a sidecar names, with the call that spawned it (Claude Code).
    spawned_by: dict[str, str] = field(default_factory=dict[str, str])
    #: Each subagent with the transcript its spawning call belongs to (Claude Code).
    parents: dict[str, str] = field(default_factory=dict[str, str])
    #: How the rollout came to be, and the thread it names as its parent (Codex).
    lineage: str | None = None
    parent_thread: str | None = None

    def record(self, event_id: str) -> RawRecord | None:
        """The record an event id names; a record's later events are ``<id>#<suffix>``."""
        found = self.records.get(event_id)
        if found is None and "#" in event_id:
            found = self.records.get(event_id.partition("#")[0])
        return found

    def _known(self, event_ids: Sequence[str]) -> list[RawRecord]:
        return [found for event_id in event_ids if (found := self.record(event_id)) is not None]

    def _outranking(
        self, known: Sequence[RawRecord], action_ids: Sequence[str], kinds: Sequence[str]
    ) -> str | None:
        """What about a step's records says more than the kind of the first, if anything does.

        In this order: a line separator, an inherited record, a record of one
        of ``kinds``, a call on a ``call_id`` the rollout uses more than once.
        """
        if any(found.separator for found in known):
            return LINE_SEPARATOR
        if any(found.inherited for found in known):
            return INHERITED
        held = {found.kind for found in known}
        for kind in kinds:
            if kind in held:
                return kind
        if any(self.call_name(action_id) == REPEATED_CALL_ID for action_id in action_ids):
            return REPEATED_CALL_ID
        return None

    def record_name(self, event_ids: Sequence[str], action_ids: Sequence[str] = ()) -> str:
        """The name of the record a step sits on, for a difference about the step itself.

        It is the kind of the first of ``event_ids`` this index knows, unless
        something about the step outranks it. A line separator does, because
        it decides what a reader that splits on it sees of the record. So do,
        in a Codex step: an inherited record, an assistant message with no
        text, and a call on a ``call_id`` the rollout uses more than once
        (``action_ids`` are the step's own calls).
        """
        known = self._known(event_ids)
        if not known:
            return UNKNOWN
        return self._outranking(known, action_ids, (EMPTY_ASSISTANT,)) or known[0].kind

    def condition(self, event_ids: Sequence[str], action_ids: Sequence[str] = ()) -> str:
        """What about a step's records bears on its metrics, or :data:`NO_CONDITION`.

        One of: a line separator, an inherited record, a usage block that
        leaves the cache tokens out of its input, one that leaves the
        reasoning tokens out of its output, a message the harness wrote under the
        ``<synthetic>`` model, a call on a ``call_id`` used more than once. A
        difference in a token count or a response id carries this and not the
        record's kind, which says nothing about a count.
        """
        telling = (EXCLUSIVE_USAGE, REASONING_OUTSIDE_USAGE, SYNTHETIC_ASSISTANT)
        return self._outranking(self._known(event_ids), action_ids, telling) or NO_CONDITION

    def copied(self, event_ids: Sequence[str]) -> bool:
        """Whether more than one transcript file holds a record of ``event_ids``."""
        return any(
            found.files > 1
            for event_id in event_ids
            if (found := self.record(event_id)) is not None
        )

    def home(self, event_id: str) -> str | None:
        """The transcript the record ``event_id`` names belongs to, when the log settles it."""
        found = self.record(event_id)
        return found.home if found is not None else None

    def expected_tokens(self, event_ids: Sequence[str]) -> Mapping[str, int] | None:
        """The token counts the log states for the model call a step is.

        They are those of the last of the step's records that states a usage:
        a response written as several records states it on each, and a Codex
        ``token_count`` event restates what the ``token_usage_record`` before
        it said. ``None`` when none of the records states a usage this index
        can read.
        """
        stating = [found for found in self._known(event_ids) if found.tokens is not None]
        if not stating:
            return None
        return max(stating, key=lambda found: found.order).tokens

    def response_ids(self, event_ids: Sequence[str]) -> frozenset[str]:
        """The response ids the records of a step state."""
        return frozenset(
            found.response_id for found in self._known(event_ids) if found.response_id is not None
        )

    def instant_name(self, start_time: str | None) -> str:
        """The name of the records stamped with ``start_time``, for a step tied to no record id.

        Only a step the official output holds alone is named this way. An
        inherited record at that instant names it: this repository's emitter
        reads every record that is the rollout's own, so the step is the copy's.
        Otherwise the name is the kind of the first record there that can open a
        step, and of the first record when none can.
        """
        instant = parse_instant(start_time)
        stamped = self.instants.get(instant) if instant is not None else None
        if not stamped:
            return UNKNOWN
        if any(found.inherited for found in stamped):
            return INHERITED
        opening = [found.kind for found in stamped if found.kind not in _NEVER_OPENS_A_STEP]
        return opening[0] if opening else stamped[0].kind

    def call_name(self, action_id: str, parent_action_id: str | None = None) -> str:
        """The name of a tool call, for an action only one side holds or holds more often.

        ``parent_action_id`` is the action this repository's output nests the
        call in, when it nests it. Such a call is :data:`NESTED` only when the
        log holds a completed item of that id, and that script was open when
        the item completed; any other nested call is :data:`UNKNOWN`.
        """
        if parent_action_id is not None:
            scripts = self.nested.get(action_id)
            return NESTED if scripts is not None and parent_action_id in scripts else UNKNOWN
        found = self.calls.get(action_id)
        if found is None:
            # This repository's emitter names the n-th call on one id ``<call_id>#<n>``.
            base, _, ordinal = action_id.rpartition("#")
            found = self.calls.get(base) if ordinal.isdigit() else None
            if found is None or not 1 < int(ordinal) <= found.calls:
                return UNKNOWN
        return found.name()


def parse_instant(value: str | None) -> datetime | None:
    """An RFC 3339 time as an instant, so ``…03Z`` and ``…03.000Z`` are one key."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _object(value: object) -> dict[str, Any]:
    return cast("dict[str, Any]", value) if isinstance(value, dict) else {}


def _blocks(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [
        cast("dict[str, Any]", block)
        for block in cast("list[Any]", value)
        if isinstance(block, dict)
    ]


def _parsed(line: bytes) -> dict[str, Any] | None:
    if not line.strip():
        return None
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return cast("dict[str, Any]", record) if isinstance(record, dict) else None


def _has_separator(line: bytes) -> bool:
    return any(mark in line for mark in _SEPARATORS)


def _count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _whole(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _stamp(record: dict[str, Any]) -> datetime | None:
    stamp = record.get("timestamp")
    return parse_instant(stamp if isinstance(stamp, str) else None)


# --------------------------------------------------------------------------- Claude Code


def subagent_transcripts(session: Path) -> list[Path]:
    """Every ``agent-*.jsonl`` under a Claude Code session's side directory, sorted."""
    side = session.parent / session.name.removesuffix(_TRANSCRIPT_SUFFIX)
    if not side.is_dir():
        return []
    return sorted(side.rglob(f"{_SUBAGENT_PREFIX}*{_TRANSCRIPT_SUFFIX}"))


def claude_usage(usage: object) -> dict[str, int] | None:
    """A Claude Code ``message.usage`` block as the four counts, the input read inclusively.

    Claude Code states the uncached input, the cache reads and the cache
    writes as three counts, so the inclusive input is their sum.
    """
    if not isinstance(usage, dict):
        return None
    block = cast("dict[str, Any]", usage)
    cache_read = _count(block.get("cache_read_input_tokens"))
    cache_write = _count(block.get("cache_creation_input_tokens"))
    return {
        "input_tokens": _count(block.get("input_tokens")) + cache_read + cache_write,
        "output_tokens": _count(block.get("output_tokens")),
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write,
    }


def command_markup(text: str) -> bool:
    """Whether a Claude Code user record's text is the markup of a command a person ran.

    The text, without the white space around it, opens with one of
    :data:`CLAUDE_COMMAND_ELEMENTS` and closes with one: a command record
    opens with the command's name and closes with its arguments, and an
    output record is one element.
    """
    block = text.strip()
    return any(block.startswith(f"<{name}>") for name in CLAUDE_COMMAND_ELEMENTS) and any(
        block.endswith(f"</{name}>") for name in CLAUDE_COMMAND_ELEMENTS
    )


def _claude_text_kind(texts: Sequence[object]) -> str:
    """What a user record that answers no call is, by its one text."""
    only = texts[0] if len(texts) == 1 else None
    if not isinstance(only, str):
        return "user"
    if only in _INTERRUPTIONS:
        return "user-interruption"
    return "user-command" if command_markup(only) else "user"


def _claude_user_kind(record: dict[str, Any], answered: set[str]) -> str:
    if record.get("isMeta") is True:
        return "user-meta"
    if record.get("isCompactSummary") is True:
        return "compact-summary"
    content = _object(record.get("message")).get("content")
    blocks = _blocks(content)
    results = [
        str(block.get("tool_use_id")) for block in blocks if block.get("type") == "tool_result"
    ]
    if results and len(results) == len(blocks):
        repeat = all(call_id in answered for call_id in results)
        answered.update(results)
        return "tool-result-repeat" if repeat else "tool-result"
    texts = [block.get("text") for block in blocks if block.get("type") == "text"]
    if isinstance(content, str):
        texts = [content]
    return _claude_text_kind(texts)


def _claude_kind(record: dict[str, Any], answered: set[str]) -> str:
    kind = record.get("type")
    if kind == "user":
        return _claude_user_kind(record, answered)
    if kind == "assistant":
        synthetic = _object(record.get("message")).get("model") == _SYNTHETIC_MODEL
        return "assistant-synthetic" if synthetic else "assistant"
    if kind == "system":
        subtype = record.get("subtype")
        if subtype == "compact_boundary":
            return "compact-boundary"
        return "api-error" if subtype == "api_error" else "system"
    return "other"


@dataclass(slots=True)
class _Sidecar:
    """What a subagent's ``agent-<id>.meta.json`` says about where it came from."""

    fork: bool = False
    parent: str | None = None
    spawning_call: str | None = None


def _sidecar(transcript: Path) -> _Sidecar:
    path = transcript.with_name(transcript.name.removesuffix(_TRANSCRIPT_SUFFIX) + _SIDECAR_SUFFIX)
    try:
        stated = _object(json.loads(path.read_bytes()))
    except (OSError, ValueError, RecursionError):
        return _Sidecar()
    return _Sidecar(
        fork=stated.get("isFork") is True,
        parent=_text(stated.get("parentAgentId")),
        spawning_call=_text(stated.get("toolUseId")),
    )


@dataclass(slots=True)
class _ClaudeScan:
    """What the transcripts of one Claude Code session hold, before any of it is settled."""

    #: Record ``uuid`` -> the record as first read, and the transcripts that hold it.
    records: dict[str, RawRecord] = field(default_factory=dict[str, RawRecord])
    holders: dict[str, list[str]] = field(default_factory=dict[str, list[str]])
    #: Call id -> the transcripts that hold its ``tool_use``, and whether its line is cut.
    call_holders: dict[str, list[str]] = field(default_factory=dict[str, list[str]])
    separated: set[str] = field(default_factory=set[str])
    #: Call id -> what its first result says of ``is_error``; the calls with a decision.
    errored: dict[str, bool | None] = field(default_factory=dict[str, "bool | None"])
    decided: set[str] = field(default_factory=set[str])
    #: Subagent id -> the call whose result names it.
    named: dict[str, str] = field(default_factory=dict[str, str])
    answered: set[str] = field(default_factory=set[str])
    read: int = 0


def _claude_results(record: dict[str, Any], scan: _ClaudeScan) -> None:
    """What a user record's ``tool_result`` blocks say of the calls they answer."""
    blocks = _blocks(_object(record.get("message")).get("content"))
    results = [block for block in blocks if block.get("type") == "tool_result"]
    result = record.get("toolUseResult")
    decision = _object(record.get("permissionDecision")).get("decision")
    for block in results:
        call_id = block.get("tool_use_id")
        if not isinstance(call_id, str) or call_id in scan.errored:
            continue
        flag = block.get("is_error")
        scan.errored[call_id] = flag if isinstance(flag, bool) else None
        if len(results) != 1:
            continue
        said = block.get("content")
        texts = [said] if isinstance(said, str) else [item.get("text") for item in _blocks(said)]
        refused = flag is True and (
            result == _REJECTION_RESULT
            or any(isinstance(text, str) and text.startswith(_REJECTION_TEXT) for text in texts)
        )
        if isinstance(decision, str) or refused:
            scan.decided.add(call_id)
        agent_id = _text(_object(result).get("agentId"))
        if agent_id is not None:
            scan.named.setdefault(agent_id, call_id)


def _claude_record(record: dict[str, Any], line: bytes, scan: _ClaudeScan) -> RawRecord:
    message = _object(record.get("message"))
    assistant = record.get("type") == "assistant"
    return RawRecord(
        _claude_kind(record, scan.answered),
        separator=_has_separator(line),
        order=scan.read,
        instant=_stamp(record),
        tokens=claude_usage(message.get("usage")) if assistant else None,
        response_id=_text(message.get("id")) if assistant else None,
    )


def _claude_file(path: Path, agent_id: str, scan: _ClaudeScan) -> None:
    seen: set[str] = set()
    for line in transcript_lines(path, AgentSource.CLAUDE_CODE):
        record = _parsed(line)
        if record is None:
            continue
        scan.read += 1
        uuid = record.get("uuid")
        if isinstance(uuid, str) and uuid not in seen:
            seen.add(uuid)
            if uuid not in scan.records:
                scan.records[uuid] = _claude_record(record, line, scan)
                if record.get("type") == "user":
                    _claude_results(record, scan)
            scan.holders.setdefault(uuid, []).append(agent_id)
        if record.get("type") != "assistant":
            continue
        for block in _blocks(_object(record.get("message")).get("content")):
            call_id = block.get("id")
            if block.get("type") == "tool_use" and isinstance(call_id, str):
                holders = scan.call_holders.setdefault(call_id, [])
                if not holders and _has_separator(line):
                    scan.separated.add(call_id)
                if agent_id not in holders:
                    holders.append(agent_id)


def _home(holders: Sequence[str], sidecars: Mapping[str, _Sidecar]) -> str | None:
    """The transcript a record several transcripts hold belongs to.

    A fork's transcript repeats its parent's records, so a record is the
    fork's own only when the fork's parent does not hold it. The record
    belongs to the one holder that is left; ``None`` when that is not one.
    """
    own = [
        agent_id
        for agent_id in holders
        if not (
            (sidecar := sidecars.get(agent_id)) is not None
            and sidecar.fork
            and (sidecar.parent or MAIN) in holders
        )
    ]
    return own[0] if len(own) == 1 else None


def claude_code_index(session: Path) -> RawIndex:
    """What a Claude Code session's main transcript and subagent transcripts say.

    Raises
    ------
    OSError
        A transcript could not be read.
    """
    index = RawIndex(AgentSource.CLAUDE_CODE)
    agents = subagent_transcripts(session)
    names = [
        path.name.removeprefix(_SUBAGENT_PREFIX).removesuffix(_TRANSCRIPT_SUFFIX) for path in agents
    ]
    index.transcripts = frozenset(names)
    sidecars = {name: _sidecar(path) for name, path in zip(names, agents, strict=True)}
    scan = _ClaudeScan()
    for agent_id, path in ((MAIN, session), *zip(names, agents, strict=True)):
        _claude_file(path, agent_id, scan)
    for uuid, found in scan.records.items():
        holders = scan.holders[uuid]
        index.records[uuid] = RawRecord(
            found.kind,
            len(holders),
            found.separator,
            home=_home(holders, sidecars),
            order=found.order,
            instant=found.instant,
            tokens=found.tokens,
            response_id=found.response_id,
        )
    for call_id, holders in scan.call_holders.items():
        index.calls[call_id] = RawCall(
            files=len(holders),
            separator=call_id in scan.separated,
            home=_home(holders, sidecars),
            errored=scan.errored.get(call_id),
            decided=call_id in scan.decided,
        )
    index.spawned_by = dict(scan.named)
    for agent_id, sidecar in sidecars.items():
        if sidecar.spawning_call is not None:
            index.spawned_by[agent_id] = sidecar.spawning_call
    for agent_id, call_id in index.spawned_by.items():
        sidecar = sidecars.get(agent_id)
        stated = sidecar.parent if sidecar is not None else None
        call = index.calls.get(call_id)
        parent = stated if stated is not None else (call.home if call is not None else None)
        if parent is not None:
            index.parents[agent_id] = parent
    return index


# --------------------------------------------------------------------------- Codex


def _usage_readings(
    usage: Mapping[str, Any],
) -> tuple[dict[bool, int], dict[bool, int], list[tuple[bool, bool]]]:
    """The readings of a block: its input and output counts by whether a part is added.

    A reading is ``(the cache tokens are added to the input, the reasoning
    tokens are added to the output)``. The third value lists the readings the
    block allows. One that leaves a count smaller than the part it would have
    to hold is never allowed. Of the rest, those whose input and output add
    up to the block's own ``total_tokens`` are, when any does; else all are.
    """
    stated, output = _count(usage.get("input_tokens")), _count(usage.get("output_tokens"))
    cache = _count(usage.get("cached_input_tokens")) + _count(usage.get("cache_write_input_tokens"))
    reasoning = _count(usage.get("reasoning_output_tokens"))
    inputs = {False: stated, **({True: stated + cache} if cache else {})}
    outputs = {False: output, **({True: output + reasoning} if reasoning else {})}
    possible = [
        (adds_cache, adds_reasoning)
        for adds_cache in inputs
        for adds_reasoning in outputs
        if (adds_cache or stated >= cache) and (adds_reasoning or output >= reasoning)
    ]
    total = _whole(usage.get("total_tokens"))
    fitting = [
        (adds_cache, adds_reasoning)
        for adds_cache, adds_reasoning in possible
        if inputs[adds_cache] + outputs[adds_reasoning] == total
    ]
    return inputs, outputs, fitting or possible


def codex_usage(usage: object) -> tuple[dict[str, int] | None, bool]:
    """A Codex usage block as ``(the four counts read inclusively, whether its input left the cache out)``.

    Where the block allows a count to be read both ways, it is read as
    written. The counts are ``None`` when ``usage`` is not an object, or when
    reading both counts that way gives a reading the block does not allow
    (module docstring).
    """
    if not isinstance(usage, dict):
        return None, False
    block = cast("dict[str, Any]", usage)
    inputs, outputs, allowed = _usage_readings(block)
    adds_cache = all(reading[0] for reading in allowed)
    adds_reasoning = all(reading[1] for reading in allowed)
    if (adds_cache, adds_reasoning) not in allowed:
        return None, False
    counts = {"input_tokens": inputs[adds_cache], "output_tokens": outputs[adds_reasoning]}
    for name, key in (
        ("cache_read_tokens", "cached_input_tokens"),
        ("cache_write_tokens", "cache_write_input_tokens"),
    ):
        if key in block:
            counts[name] = _count(block[key])
    return counts, adds_cache


def codex_reasoning_outside(usage: object) -> bool:
    """Whether a Codex usage block counts its reasoning tokens outside its ``output_tokens``.

    True when every reading the block allows adds them: the output is
    smaller than the reasoning it would have to hold, or the block's own
    total is its input plus the two (:func:`_usage_readings`).
    """
    if not isinstance(usage, dict):
        return False
    _inputs, _outputs, allowed = _usage_readings(cast("dict[str, Any]", usage))
    return bool(allowed) and all(reading[1] for reading in allowed)


def _marked(text: str, opening: str, closing: str) -> bool:
    """Whether ``text`` starts with ``opening`` and ends with ``closing``, without ASCII case."""
    lowered = text.translate(_ASCII_LOWER)
    return lowered.startswith(opening.translate(_ASCII_LOWER)) and lowered.endswith(
        closing.translate(_ASCII_LOWER)
    )


def harness_fragment(text: str) -> bool:
    """Whether one text block of a ``role: user`` message is a fragment the Codex harness writes.

    The block is read without the white space around it, by the tests of
    the module docstring.
    """
    stripped = text.strip()
    if any(_marked(stripped, opening, closing) for opening, closing in CODEX_HARNESS_MARKERS):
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


def _codex_user_kind(payload: dict[str, Any]) -> str:
    kinds = _object(payload.get(_PASSTHROUGH)).get("content_item_kinds")
    labels = [
        label
        for label in (cast("list[Any]", kinds) if isinstance(kinds, list) else ())
        if isinstance(label, str)
    ]
    if labels:
        person = any(label.startswith("user.") for label in labels)
        return "message-user" if person else "message-context"
    texts = [
        text
        for block in _blocks(payload.get("content"))
        if isinstance(text := block.get("text"), str)
    ]
    harness = bool(texts) and all(harness_fragment(text) for text in texts)
    return "message-harness-context" if harness else "message-user"


def _codex_message_kind(payload: dict[str, Any]) -> str:
    role = payload.get("role")
    if role == "assistant":
        has_text = any(block.get("text") for block in _blocks(payload.get("content")))
        return "message-assistant" if has_text else "message-assistant-empty"
    return _codex_user_kind(payload) if role == "user" else "message-developer"


def _codex_item_kind(payload: dict[str, Any]) -> str:
    item = payload.get("type")
    if item == "message":
        return _codex_message_kind(payload)
    if item == "reasoning":
        return "reasoning"
    if item in _CALL_ITEMS:
        return CALL
    return "call-output" if item in _OUTPUT_ITEMS else "other"


def _codex_usage_block(record: dict[str, Any]) -> object:
    """The usage block a record states, or ``None`` for a record that states none."""
    kind = record.get("type")
    payload = _object(record.get("payload"))
    if kind == "token_usage_record":
        return payload.get("usage")
    if kind == "event_msg" and payload.get("type") == "token_count":
        return _object(payload.get("info")).get("last_token_usage")
    return None


def _codex_kind(record: dict[str, Any]) -> str:
    kind = record.get("type")
    payload = _object(record.get("payload"))
    if kind == "response_item":
        return _codex_item_kind(payload)
    if kind == "token_usage_record" or (
        kind == "event_msg" and payload.get("type") == "token_count"
    ):
        block = _codex_usage_block(record)
        if codex_usage(block)[1]:
            return EXCLUSIVE_USAGE
        return REASONING_OUTSIDE_USAGE if codex_reasoning_outside(block) else "usage"
    if kind == "compacted":
        return "compacted"
    return "event" if kind == "event_msg" else "other"


def _session_meta(records: Iterable[dict[str, Any]]) -> dict[str, Any]:
    for record in records:
        if record.get("type") == "session_meta":
            return _object(record.get("payload"))
    return {}


def _codex_lineage(meta: dict[str, Any]) -> tuple[str, str | None]:
    """How a rollout came to be and the thread it names as its parent, by its ``session_meta``."""
    spawn = _object(_object(_object(meta.get("source")).get("subagent")).get("thread_spawn"))
    forked_from = _text(meta.get("forked_from_id"))
    if isinstance(_object(meta.get("source")).get("subagent"), dict):
        return LINEAGE_SUBAGENT, _text(spawn.get("parent_thread_id")) or forked_from
    return (LINEAGE_FORK, forked_from) if forked_from is not None else (LINEAGE_ROOT, None)


def _script_header(output: object) -> str:
    """The start of a script's output: the text, or the first text block."""
    if isinstance(output, str):
        return output
    return next(
        (text for block in _blocks(output) if isinstance(text := block.get("text"), str)), ""
    )


def _item_failed(item: dict[str, Any]) -> bool:
    """Whether a completed item says its call failed: its status, its exit code or its error."""
    failed = _text(item.get("status")) == "failed" or item.get("error") is not None
    return failed or _whole(item.get("exit_code")) not in {None, 0}


@dataclass(slots=True)
class _CodexCalls:
    """The calls of a rollout as its records make them, and the scripts open at each record."""

    #: Call id -> how many calls the rollout makes on it, and whether the first is inherited.
    made: dict[str, tuple[int, bool]] = field(default_factory=dict[str, "tuple[int, bool]"])
    #: The call ids whose first call is on a line that holds a line separator.
    separated: set[str] = field(default_factory=set[str])
    #: The open ``exec`` scripts, by raw call id: the action ids this repository's emitter
    #: gives them (the n-th call on one id is ``<call_id>#<n>``), oldest first.
    scripts: dict[str, list[str]] = field(default_factory=dict[str, list[str]])
    nested: dict[str, frozenset[str]] = field(default_factory=dict[str, frozenset[str]])
    #: The raw call ids of the scripts the log says failed: by an item that completed while
    #: the script was open, or by the first line of the script's own output.
    failed: set[str] = field(default_factory=set[str])
    #: The raw call ids of every script.
    ran: set[str] = field(default_factory=set[str])

    def read(self, record: dict[str, Any], found: RawRecord) -> None:
        payload = _object(record.get("payload"))
        call_id = payload.get("call_id")
        kind, inherited = found.kind, found.inherited
        if kind == CALL and isinstance(call_id, str):
            count, first_inherited = self.made.get(call_id, (0, inherited))
            self.made[call_id] = (count + 1, first_inherited)
            if not count and found.separator:
                self.separated.add(call_id)
            script = (
                payload.get("type") == "custom_tool_call" and payload.get("name") == _SCRIPT_TOOL
            )
            if script and not inherited:
                action_id = call_id if not count else f"{call_id}#{count + 1}"
                self.scripts.setdefault(call_id, []).append(action_id)
                self.ran.add(call_id)
        elif payload.get("type") == "custom_tool_call_output" and isinstance(call_id, str):
            if self.scripts.get(call_id):
                self.scripts[call_id].pop(0)
            if _script_header(payload.get("output")).startswith(_SCRIPT_FAILED):
                self.failed.add(call_id)
        elif kind == "event" and payload.get("type") == "item_completed" and not inherited:
            item = _object(payload.get("item"))
            item_id = item.get("id")
            if item.get("type") in _NESTED_ITEMS and isinstance(item_id, str):
                running = frozenset(script for open_ in self.scripts.values() for script in open_)
                self.nested.setdefault(item_id, running)
                if _item_failed(item):
                    self.failed.update(call_id for call_id, open_ in self.scripts.items() if open_)


def codex_index(rollout: Path) -> RawIndex:
    """What a Codex rollout says, plain or zstd-compressed.

    Raises
    ------
    OSError
        The rollout could not be read.
    """
    index = RawIndex(AgentSource.CODEX)
    read = [
        (record, _has_separator(line))
        for line in transcript_lines(rollout, AgentSource.CODEX)
        if (record := _parsed(line)) is not None
    ]
    records = [record for record, _separator in read]
    meta = _session_meta(records)
    start = _whole(meta.get("subagent_history_start_ordinal"))
    index.lineage, index.parent_thread = _codex_lineage(meta)
    ids = codex_edge_ids([(record, rollout.name) for record in records])
    calls = _CodexCalls()
    for order, ((record, separator), record_id) in enumerate(zip(read, ids, strict=True)):
        ordinal = _whole(record.get("ordinal"))
        inherited = (
            start is not None
            and record.get("type") != "session_meta"
            and (ordinal is None or ordinal < start)
        )
        payload = _object(record.get("payload"))
        usage = _codex_usage_block(record)
        found = RawRecord(
            _codex_kind(record),
            separator=separator,
            inherited=inherited,
            order=order,
            instant=_stamp(record),
            tokens=codex_usage(usage)[0] if usage is not None else None,
            response_id=(
                _text(payload.get("response_id"))
                if record.get("type") == "token_usage_record"
                else None
            ),
        )
        index.records[record_id] = found
        if found.instant is not None:
            index.instants.setdefault(found.instant, []).append(found)
        calls.read(record, found)
    index.calls = {
        call_id: RawCall(
            separator=call_id in calls.separated,
            calls=count,
            inherited=first_inherited,
            errored=call_id in calls.failed if call_id in calls.ran else None,
        )
        for call_id, (count, first_inherited) in calls.made.items()
    }
    index.nested = {
        item_id: scripts for item_id, scripts in calls.nested.items() if item_id not in calls.made
    }
    return index


def raw_index(session: Path, agent: AgentSource) -> RawIndex:
    """The raw index of one session of ``agent``."""
    return codex_index(session) if agent is AgentSource.CODEX else claude_code_index(session)


__all__ = [
    "CALL",
    "CLAUDE_COMMAND_ELEMENTS",
    "CLAUDE_KINDS",
    "CODEX_HARNESS_MARKERS",
    "CODEX_KINDS",
    "COPIED",
    "EMPTY_ASSISTANT",
    "EXCLUSIVE_USAGE",
    "INHERITED",
    "LINEAGE_FORK",
    "LINEAGE_ROOT",
    "LINEAGE_SUBAGENT",
    "LINE_SEPARATOR",
    "MAIN",
    "NESTED",
    "NO_CONDITION",
    "REASONING_OUTSIDE_USAGE",
    "REPEATED_CALL_ID",
    "SYNTHETIC_ASSISTANT",
    "UNKNOWN",
    "RawCall",
    "RawIndex",
    "RawRecord",
    "claude_code_index",
    "claude_usage",
    "codex_index",
    "codex_reasoning_outside",
    "codex_usage",
    "command_markup",
    "harness_fragment",
    "parse_instant",
    "raw_index",
    "subagent_transcripts",
]

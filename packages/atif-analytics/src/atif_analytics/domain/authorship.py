# SPDX-License-Identifier: Apache-2.0

"""Who wrote a user-role step, and what kind of session the steps make.

This is the atif-analytics TWIN of ``atif_duck.domain.authorship``. The
independence contract forbids importing atif-duck, so the rule tables below
are a copy, and ``packages/atif-duck/tests/test_authorship_twin_pin.py``
reads this file as source text and fails on any difference from the
canonical ones. Edit both or neither.

Claude Code and Codex deliver machine-written text in the USER role: Stop
hook feedback, task notifications, retry and continuation nudges, skill
bodies, slash-command wrappers, screenshot metadata, and the prompts of
automated review sessions. The LLM pipelines read a session through
:func:`step_author` so that only ``human`` steps count as the user speaking:
friction candidates, the perceived-error pair gate and uuid universe, the
rendered transcript's role labels, and the session-kind gate every pipeline
applies before it spends anything.

Matching is a prefix test over the message with leading whitespace
stripped; first rule wins; an empty message is ``harness``. The table holds
the openings Claude Code and Codex write themselves. An installation names
the openings its own tooling writes in ``ATIF_SQL_AUTHOR_PREFIX_RULES``, and
those rules are tried first (:func:`prefix_rules`): no built-in rule gives
``audit_prompt``, so a session is a ``turn_audit`` only where a configured
rule says which opening an audit prompt has.
:func:`step_author` sees only source and text, like the SQL macro.
:func:`user_step_author` is the whole decision for a user step, the one
atif-duck's ``user_steps.author`` makes: a step flagged
``is_compact_summary`` is ``harness`` whatever its text, and a step whose
text reads as ``human`` is still machine-written when its record named a
machine ``origin`` (a background task's notice, a coordinator's or a peer
session's message) or was ``is_meta``. The text rules go first because they
name the more specific author: a Stop hook's feedback is a meta record, and
it stays ``stop_hook``. One meta record stays ``human``: the wrapper Claude
Code puts around a message a person sends while a turn is running
(:data:`HUMAN_META_PREFIXES`).

Pure domain module: stdlib only.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

AUTHOR_VALUES: tuple[str, ...] = (
    "human",
    "stop_hook",
    "task_notification",
    "harness",
    "audit_prompt",
)

#: Characters stripped from the left of a message before matching.
AUTHOR_STRIP_CHARS: str = " \t\r\n"

#: ``(author, prefix)``, first match wins. Each prefix is the opening of a
#: text Claude Code or Codex writes in the user role; the comment beside each
#: says what writes it. Rules an installation configures come before these.
AUTHOR_PREFIX_RULES: tuple[tuple[str, str], ...] = (
    # Claude Code Stop / SubagentStop hooks that blocked the agent's stop.
    ("stop_hook", "Stop hook feedback"),
    ("stop_hook", "SubagentStop hook feedback"),
    # Background task completion notices.
    ("task_notification", "<task-notification>"),
    ("task_notification", "[SYSTEM NOTIFICATION"),
    # Claude Code bookkeeping: interrupts, continuation and retry nudges,
    # compaction summaries, skill bodies, image metadata for a screenshot the
    # agent read, workflow-computed tasks, reminders and hook output.
    ("harness", "[Request interrupted"),
    ("harness", "Continue from where you left off"),
    ("harness", "Your previous attempt hit a transient"),
    ("harness", "This session is being continued from a previous conversation"),
    ("harness", "Base directory for this skill:"),
    ("harness", "[Image: original "),
    ("harness", '{"type": "image"'),
    ("harness", "[Workflow harness"),
    ("harness", "[structured-output-enforce]"),
    ("harness", "<system-reminder>"),
    ("harness", "<user-prompt-submit-hook>"),
    ("harness", "UserPromptSubmit operation blocked by hook"),
    ("harness", "<fork-boilerplate>"),
    ("harness", "Another Claude session sent a message"),
    ("harness", "The coordinator sent a message"),
    # Claude Code's /goal: the notice that its Stop hook is armed, and the
    # periodic check-in that restates the goal while background work runs.
    ("harness", "A session-scoped Stop hook is now active"),
    ("harness", "Goal check-in:"),
    # Slash-command and local-shell wrappers.
    ("harness", "<command-name>"),
    ("harness", "<command-message>"),
    ("harness", "<command-args>"),
    ("harness", "<local-command-stdout>"),
    ("harness", "<local-command-stderr>"),
    ("harness", "<local-command-caveat>"),
    ("harness", "Caveat: The messages below were generated"),
    ("harness", "<bash-input>"),
    ("harness", "<bash-stdout>"),
    ("harness", "<bash-stderr>"),
    # Codex CLI context injections.
    ("harness", "<environment_context>"),
    ("harness", "<codex_internal_context"),
    ("harness", "<user_instructions>"),
    ("harness", "# AGENTS.md instructions"),
    ("harness", "<turn_aborted>"),
    ("harness", "The following is the Codex agent history"),
)

#: Prefixes that mark an interrupted turn (``session_outcomes.interrupts``).
#: Both are also ``harness`` rules above, so an interrupt never counts as a
#: human turn.
INTERRUPT_PREFIXES: tuple[str, ...] = ("[Request interrupted", "<turn_aborted>")

#: The ``origin`` Claude Code writes on a user record a person typed.
HUMAN_ORIGIN: str = "human"

#: ``(origin, author)`` for every machine origin Claude Code is known to
#: write. ``origin`` is the ``kind`` of the user record's ``origin`` object, as
#: Claude Code spells it (the converter's ``step.extra.origin``).
ORIGIN_AUTHOR_RULES: tuple[tuple[str, str], ...] = (
    # A background task or agent reporting that it finished or was stopped.
    ("task-notification", "task_notification"),
    # A message from the session coordinating this one, or from a peer session.
    ("coordinator", "harness"),
    ("peer", "harness"),
)

#: The author of a user step its record marked machine-written without a rule
#: of its own: an origin that is neither :data:`HUMAN_ORIGIN` nor named in
#: :data:`ORIGIN_AUTHOR_RULES`, and an ``is_meta`` record.
MACHINE_AUTHOR: str = "harness"

#: Openings of an ``is_meta`` record that carries a person's own words, so the
#: meta flag does not make it machine-written.
HUMAN_META_PREFIXES: tuple[str, ...] = (
    # A message sent while the agent was mid-turn: Claude Code delivers it
    # inside the running turn under this line, with a closing note of its own.
    "The user sent a new message while you were working:",
)

#: ``session_outcomes.kind`` values (atif-duck's view computes the same).
SessionKind = Literal["interactive", "one_shot_job", "turn_audit"]


def prefix_rules(configured: Sequence[tuple[str, str]] = ()) -> tuple[tuple[str, str], ...]:
    """The rules in force, first match wins: the configured ones, then the built-in table."""
    return (*configured, *AUTHOR_PREFIX_RULES)


def step_author(
    source: str, message: str | None, configured: Sequence[tuple[str, str]] = ()
) -> str | None:
    """The author label for one step; ``None`` when ``source`` is not ``user``.

    ``source`` is the ATIF ``Step.source`` (``user`` / ``agent`` /
    ``system``). Mirrors atif-duck's ``step_author(src, msg)`` macro, and
    ``configured`` is the installation's own rules, as the macro takes them.
    """
    if source != "user":
        return None
    text = (message or "").lstrip(AUTHOR_STRIP_CHARS)
    if not text:
        return "harness"
    for author, prefix in prefix_rules(configured):
        if text.startswith(prefix):
            return author
    return "human"


def user_step_author(
    message: str | None,
    *,
    is_compact_summary: bool = False,
    origin: str | None = None,
    is_meta: bool = False,
    configured: Sequence[tuple[str, str]] = (),
) -> str:
    """The author label for one USER step, from its text and what its record said.

    Mirrors atif-duck's ``user_steps.author``, rule for rule and in the same
    order: the compaction flag, any text label but ``human``, a machine
    ``origin``, a meta record that carries a person's words, the meta flag,
    then ``human``. ``origin`` and ``is_meta`` are
    ``None`` and ``False`` for a step whose record said nothing (every Codex
    step, and a Claude Code step converted before the converter kept them),
    which leaves the text to decide alone.
    """
    if is_compact_summary:
        return "harness"
    text_author = step_author("user", message, configured)
    if text_author is not None and text_author != "human":
        return text_author
    if origin is not None and origin != HUMAN_ORIGIN:
        return dict(ORIGIN_AUTHOR_RULES).get(origin, MACHINE_AUTHOR)
    if is_meta and not (message or "").lstrip(AUTHOR_STRIP_CHARS).startswith(HUMAN_META_PREFIXES):
        return MACHINE_AUTHOR
    return "human"


def is_interrupt(message: str | None) -> bool:
    """True when ``message`` opens with one of :data:`INTERRUPT_PREFIXES`."""
    return (message or "").lstrip(AUTHOR_STRIP_CHARS).startswith(INTERRUPT_PREFIXES)


def session_kind(first_user_author: str | None, human_turns: int) -> SessionKind:
    """``turn_audit`` | ``one_shot_job`` | ``interactive``, as ``session_outcomes`` computes it.

    ``first_user_author`` is the author of the session's first main-chain
    user step (``None`` when it has none); ``human_turns`` counts main-chain
    human steps.
    """
    if first_user_author == "audit_prompt":
        return "turn_audit"
    if human_turns <= 1:
        return "one_shot_job"
    return "interactive"


def kind_of(authors: Iterable[str]) -> SessionKind:
    """:func:`session_kind` over one session's main-chain user-step authors, in order."""
    first: str | None = None
    humans = 0
    for author in authors:
        if first is None:
            first = author
        if author == "human":
            humans += 1
    return session_kind(first, humans)


__all__ = [
    "AUTHOR_PREFIX_RULES",
    "AUTHOR_STRIP_CHARS",
    "AUTHOR_VALUES",
    "HUMAN_META_PREFIXES",
    "HUMAN_ORIGIN",
    "INTERRUPT_PREFIXES",
    "MACHINE_AUTHOR",
    "ORIGIN_AUTHOR_RULES",
    "SessionKind",
    "is_interrupt",
    "kind_of",
    "prefix_rules",
    "session_kind",
    "step_author",
    "user_step_author",
]

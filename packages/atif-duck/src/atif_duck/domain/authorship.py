# SPDX-License-Identifier: Apache-2.0

"""Who wrote a user-role step: the ``author`` rule table and its SQL form.

Claude Code and Codex deliver a lot of machine-written text in the USER role:
Stop hook feedback, ``<task-notification>`` blocks, retry and continuation
nudges, skill bodies, slash-command wrappers, image metadata from a screenshot
the agent read, and the prompts of automated review sessions. Counted as
user turns they drown the human ones (on a busy agent's sessions a large
share of the main-chain user steps is machine-written), so every analytics reader
classifies a user step first and treats only ``human`` as the user
speaking.

The classification is a PREFIX match over the message with leading
whitespace stripped, first rule wins, in :data:`AUTHOR_PREFIX_RULES` order.
Prefixes only, so the SQL macro (``starts_with``) and the Python twin
(``str.startswith``) cannot disagree on a regex dialect. An empty message is
``harness``: nothing a human typed.

The table holds the openings Claude Code and Codex write themselves. A text
one installation's own tooling writes (the prompt of a hook that audits a
turn, a wrapper a team's scripts add) is not in it: that installation names
its openings in ``ATIF_SQL_AUTHOR_PREFIX_RULES``, and those rules are tried
before the table (:func:`prefix_rules`). No built-in rule gives
``audit_prompt``, so a session is a ``turn_audit`` only where a configured
rule says which opening an audit prompt has.

Three rules sit outside the text, on what the converter recorded about the
step (``user_steps.author`` and the Python twin both apply them, in
:data:`USER_STEP_AUTHOR_SQL` order; the bare ``step_author`` macro sees only
source and text):

* a step flagged ``is_compact_summary`` is ``harness`` whatever it says;
* a step the text rules call ``human`` whose record named a machine
  ``origin`` takes that origin's label (:data:`ORIGIN_AUTHOR_RULES`, else
  :data:`MACHINE_AUTHOR` for a kind the table doesn't name): Claude Code says
  which user records a background task, a coordinator or a peer session
  wrote, and their text has no fixed opening;
* a step the text rules call ``human`` whose record was ``is_meta`` is
  :data:`MACHINE_AUTHOR`, unless its text opens with one of
  :data:`HUMAN_META_PREFIXES`: Claude Code wraps a message a person sends
  while a turn is running in a meta record, and that turn is still theirs.

The text rules go first because they name the more specific author: a Stop
hook's feedback is an ``is_meta`` record, and it stays ``stop_hook``. A step
with no ``origin`` and no ``is_meta`` (every Codex step, and every Claude Code
step converted before the converter kept them) is decided by its text alone,
as before. An ``origin`` of :data:`HUMAN_ORIGIN` never overrides the text
either: a slash command a person typed is still a wrapper, not a turn.

These tables are the ONE definition. atif-analytics may not import atif-duck
(independence contract), so ``atif_analytics.domain.authorship`` carries a
twin of the tuples and labels below, and ``tests/test_authorship_twin_pin.py``
reads that twin as source text and fails on any difference (the
``session_id`` precedent).

Pure domain module: stdlib only, no duckdb.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from atif_duck.domain.sql_literal import SqlFragment, sql_literal

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

#: The author labels, in the order the docs list them.
AUTHOR_VALUES: tuple[str, ...] = (
    "human",
    "stop_hook",
    "task_notification",
    "harness",
    "audit_prompt",
)

#: The ``session_outcomes.kind`` values: a session a person steered, a session
#: with at most one human turn (a scheduled or scripted job), and an automated
#: review of another agent's turn. ``test_authorship.py`` pins the tuple
#: against the view's ``CASE``.
SESSION_KINDS: tuple[str, ...] = ("interactive", "one_shot_job", "turn_audit")

#: The kinds that are automated audits of other sessions. An audit session's
#: prompt quotes the turn it reviews, so text that appears once in real work
#: appears again in every audit of it. ``atif-sql find`` and ``atif-sql
#: sessions`` leave these out unless asked.
AUDIT_KINDS: tuple[str, ...] = ("turn_audit",)

#: A rule is an author and a prefix.
_PAIR = 2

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

#: The ``origin`` Claude Code writes on a user record a person typed.
HUMAN_ORIGIN: str = "human"

#: ``(origin, author)`` for every machine origin Claude Code is known to
#: write. ``origin`` is the ``steps.origin`` column: the ``kind`` of the user
#: record's ``origin`` object, as Claude Code spells it. The conformance
#: allowlist lists the same kinds beside :data:`HUMAN_ORIGIN`
#: (``claude_code.origin_kinds``), so a session with a kind this table lacks
#: is reported as drift and its author is decided here.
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

#: Prefixes that mark an interrupted turn (``session_outcomes.interrupts``).
#: Both are also ``harness`` rules above, so an interrupt never counts as a
#: human turn.
INTERRUPT_PREFIXES: tuple[str, ...] = ("[Request interrupted", "<turn_aborted>")


#: ``ltrim`` argument naming :data:`AUTHOR_STRIP_CHARS` by code point (space,
#: tab, CR, LF); ``test_authorship.py`` pins the two against each other.
_STRIP_CHARS_SQL = "chr(32) || chr(9) || chr(13) || chr(10)"

#: The stripped message inside the ``step_author(src, msg)`` macro body.
_MACRO_MSG_STRIPPED = f"ltrim(msg, {_STRIP_CHARS_SQL})"

#: The stripped ``message`` column, for predicates over ``steps`` rows.
_COLUMN_MSG_STRIPPED = f"ltrim(message, {_STRIP_CHARS_SQL})"


def configured_prefix_rules(rules: Iterable[Sequence[object]]) -> tuple[tuple[str, str], ...]:
    """``rules`` as ``(author, prefix)`` pairs, or a ``ValueError`` naming the first bad one.

    What ``ATIF_SQL_AUTHOR_PREFIX_RULES`` may hold: each rule is a pair, its
    author is one of :data:`AUTHOR_VALUES`, and its prefix is text that can
    open a stripped message (not empty, and not starting with a character
    the match strips first).
    """
    checked: list[tuple[str, str]] = []
    for rule in rules:
        pair = tuple(rule)
        author, prefix = pair if len(pair) == _PAIR else (None, None)
        if not isinstance(author, str) or not isinstance(prefix, str):
            msg = f"an author prefix rule is an [author, prefix] pair of strings (got {rule!r})"
            raise ValueError(msg)  # noqa: TRY004 - a bad setting is a value error to its reader
        if author not in AUTHOR_VALUES:
            msg = f"an author prefix rule names one of {', '.join(AUTHOR_VALUES)} (got {author!r})"
            raise ValueError(msg)
        if not prefix or prefix[0] in AUTHOR_STRIP_CHARS:
            msg = (
                "an author prefix rule's prefix is text a message can open with once its "
                f"leading whitespace is stripped (got {prefix!r})"
            )
            raise ValueError(msg)
        checked.append((author, prefix))
    return tuple(checked)


def prefix_rules(configured: Sequence[tuple[str, str]] = ()) -> tuple[tuple[str, str], ...]:
    """The rules in force, first match wins: the configured ones, then the built-in table."""
    return (*configured, *AUTHOR_PREFIX_RULES)


def _author_arms(configured: Sequence[tuple[str, str]]) -> SqlFragment:
    """One ``WHEN starts_with(stripped, ...) THEN '<author>'`` arm per rule, in order."""
    return SqlFragment(
        "\n".join(
            f"        WHEN starts_with(stripped, {sql_literal(prefix)}) THEN {sql_literal(author)}"
            for author, prefix in prefix_rules(configured)
        )
    )


def step_author_case_sql(configured: Sequence[tuple[str, str]] = ()) -> SqlFragment:
    """The ``CASE`` expression behind the ``step_author(src, msg)`` macro.

    ``configured`` is the installation's own rules
    (:func:`configured_prefix_rules`), tried before the built-in table.

    ``NULL`` for a step whose source is not ``user``; otherwise ``harness`` for
    an empty message, the first matching rule's author, and ``human`` when
    nothing matches.

    The message is stripped once, into a one-element list, and the rules run
    over that element as a lambda parameter, so no rule strips it again. A
    human message reaches every rule, and stripping a long message is the
    costly part of labeling it. The stripped text appears once in the
    expression, so no plan rewrite can copy the strip into each rule.
    """
    return SqlFragment(
        "CASE\n    WHEN src IS DISTINCT FROM 'user' THEN NULL\n"
        "    WHEN msg IS NULL THEN 'harness'\n"
        f"    ELSE list_extract(list_transform([{_MACRO_MSG_STRIPPED}], lambda stripped: CASE\n"
        "        WHEN stripped = '' THEN 'harness'\n"
        f"{_author_arms(configured)}\n        ELSE 'human'\n    END), 1)\nEND"
    )


def _interrupt_predicate() -> SqlFragment:
    """``starts_with`` over :data:`INTERRUPT_PREFIXES` for the ``message`` column."""
    return SqlFragment(
        "("
        + " OR ".join(
            f"starts_with({_COLUMN_MSG_STRIPPED}, {sql_literal(prefix)})"
            for prefix in INTERRUPT_PREFIXES
        )
        + ")"
    )


def _user_step_author_case() -> SqlFragment:
    """The ``CASE`` expression that decides ``author`` for one ``steps`` row.

    Reads the row's ``source``, ``message``, ``is_compact_summary``,
    ``origin`` and ``is_meta`` columns plus ``text_author``, which the caller
    projects as ``step_author(source, message)`` so the prefix scan runs once
    per row. ``NULL`` for a step whose source is not ``user``. The arms are
    the module docstring's rules in order: the compaction flag, any text label
    but ``human``, a machine origin, a meta record that carries a person's
    words, the meta flag, then ``human``.
    """
    origin_arms = "\n".join(
        f"    WHEN origin = {sql_literal(origin)} THEN {sql_literal(author)}"
        for origin, author in ORIGIN_AUTHOR_RULES
    )
    person_meta = " OR ".join(
        f"starts_with({_COLUMN_MSG_STRIPPED}, {sql_literal(prefix)})"
        for prefix in HUMAN_META_PREFIXES
    )
    machine = sql_literal(MACHINE_AUTHOR)
    return SqlFragment(
        "CASE\n    WHEN source IS DISTINCT FROM 'user' THEN NULL\n"
        "    WHEN is_compact_summary THEN 'harness'\n"
        "    WHEN text_author <> 'human' THEN text_author\n"
        f"{origin_arms}\n"
        f"    WHEN origin IS NOT NULL AND origin <> {sql_literal(HUMAN_ORIGIN)} THEN {machine}\n"
        f"    WHEN is_meta AND ({person_meta}) THEN 'human'\n"
        f"    WHEN is_meta THEN {machine}\n"
        "    ELSE 'human'\nEND"
    )


#: The macro body under the built-in table alone, the per-row author and the
#: interrupt test, rendered once from the tables above.
STEP_AUTHOR_CASE_SQL: SqlFragment = step_author_case_sql()
USER_STEP_AUTHOR_SQL: SqlFragment = _user_step_author_case()
INTERRUPT_PREDICATE_SQL: SqlFragment = _interrupt_predicate()

#: A session's kind from its opening user step's author and its human-turn
#: count (``first_user_author``, ``human_turns``): the one statement of the
#: rule, read by ``session_outcomes`` and by the text index's passages.
SESSION_KIND_CASE_SQL: SqlFragment = SqlFragment(
    "CASE WHEN first_user_author = 'audit_prompt' THEN 'turn_audit' "
    "WHEN human_turns <= 1 THEN 'one_shot_job' ELSE 'interactive' END"
)


def session_kinds_select(
    steps: SqlFragment, configured: Sequence[tuple[str, str]] = ()
) -> SqlFragment:
    """``(session_id, kind)`` for every session of ``steps`` that has a main-chain step.

    ``steps`` is a relation shaped like the ``steps`` view. The kind is the
    one ``session_outcomes`` reports, worked out the same way, with the
    ``step_author`` rule written inline so the statement needs no macro: the
    text index's writer runs it on a connection that registers no catalog.
    ``configured`` is the installation's own rules, as the macro takes them.
    """
    return SqlFragment(
        f"SELECT session_id, {SESSION_KIND_CASE_SQL} AS kind FROM ("  # noqa: S608  # nosec B608 - module constants and a SqlFragment relation
        "SELECT session_id, "
        "arg_min(author, step_id) FILTER (WHERE source = 'user') AS first_user_author, "
        "count(*) FILTER (WHERE author = 'human') AS human_turns FROM ("
        f"SELECT session_id, step_id, source, {USER_STEP_AUTHOR_SQL} AS author FROM ("
        f"SELECT *, {step_author_case_sql(configured)} AS text_author FROM ("
        f"SELECT *, source AS src, message AS msg FROM {steps} WHERE NOT is_sidechain"
        "))) GROUP BY session_id)"
    )


__all__ = [
    "AUDIT_KINDS",
    "AUTHOR_PREFIX_RULES",
    "AUTHOR_STRIP_CHARS",
    "AUTHOR_VALUES",
    "HUMAN_META_PREFIXES",
    "HUMAN_ORIGIN",
    "INTERRUPT_PREDICATE_SQL",
    "INTERRUPT_PREFIXES",
    "MACHINE_AUTHOR",
    "ORIGIN_AUTHOR_RULES",
    "SESSION_KINDS",
    "SESSION_KIND_CASE_SQL",
    "STEP_AUTHOR_CASE_SQL",
    "USER_STEP_AUTHOR_SQL",
    "configured_prefix_rules",
    "prefix_rules",
    "session_kinds_select",
    "step_author_case_sql",
]

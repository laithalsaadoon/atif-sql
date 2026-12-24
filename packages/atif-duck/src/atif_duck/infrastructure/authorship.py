# SPDX-License-Identifier: Apache-2.0

"""The ``step_author`` macro and the three deterministic views built on it.

Every object here reads only the core ``steps`` view, so it registers on
every corpus, before any analytics pipeline has run (``requires: core``):

* ``step_author(src, msg)`` — scalar macro: who wrote a step
  (:mod:`atif_duck.domain.authorship` holds the rule table).
* ``user_steps`` — every user-role step with its ``author``, and the
  ``origin`` and ``is_meta`` its record carried.
* ``human_turns`` — main-chain user steps a human wrote. The analytics rate
  macros count their denominators from here.
* ``session_outcomes`` — one row per session: ``kind`` (interactive |
  one_shot_job | turn_audit), ``outcome`` (pass | block | reviewer_blocked |
  interrupted | clean_end) and the three counts behind them.
* ``session_briefs(sids)``: a table macro, one line per listed session, with
  its kind and the first thing a human typed in it. ``atif-sql sessions``
  builds its listing from it.

Must run after ``register_views`` (the bodies bind against ``steps`` and
``sessions`` at CREATE time) and before the analytics macros, which read
``human_turns``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from loguru import logger

from atif_duck.domain.authorship import (
    INTERRUPT_PREDICATE_SQL,
    SESSION_KIND_CASE_SQL,
    USER_STEP_AUTHOR_SQL,
    step_author_case_sql,
)
from atif_duck.domain.sql_literal import SqlFragment

if TYPE_CHECKING:
    from collections.abc import Sequence

    import duckdb

#: Leading ``{"ok": true`` / ``{"ok": false`` on an audit verdict, allowing a
#: code fence and any whitespace. Turn-audit sessions end on one of these.
_VERDICT_OK_TRUE_RE = r"""^\s*(```(json)?\s*)?\{\s*"ok"\s*:\s*true"""
_VERDICT_OK_FALSE_RE = r"""^\s*(```(json)?\s*)?\{\s*"ok"\s*:\s*false"""

#: Longest ``session_briefs.first_ask``, in characters. A longer ask ends on an
#: ellipsis at this length.
_FIRST_ASK_CHARS = 160

#: A run of whitespace, collapsed to one space so ``first_ask`` is one line.
_WHITESPACE_RUN_RE = r"\s+"


#: The relation ``session_outcomes`` reads: every step of every session.
_STEPS_VIEW = SqlFragment("steps")


def session_outcomes_select(steps: SqlFragment) -> SqlFragment:
    """The ``session_outcomes`` query over ``steps``, a relation shaped like the ``steps`` view.

    One row per session with a main-chain step. ``kind`` comes from the
    opening user step and the human-turn count; ``outcome`` is the FIRST of
    these that holds: an audit verdict (pass / block) as the last agent
    message, any Stop hook block, any interrupt, else clean_end. The three
    counts are over the whole session, so ``reviewer_blocked`` means the
    reviewer blocked at least once, not that it ended blocked.

    The view passes the whole ``steps`` view. A caller that needs the kind of
    a few sessions passes ``steps`` narrowed to them, so only those sessions'
    steps are read; a filter on the view's output is applied after every
    session has been classified.
    """
    return SqlFragment(
        f"""
            WITH authored AS (
                SELECT session_id, step_id, source, message,
                       {USER_STEP_AUTHOR_SQL} AS author
                  FROM (
                      SELECT *, step_author(source, message) AS text_author
                        FROM {steps}
                       WHERE NOT is_sidechain
                  )
            ),
            per_session AS (
                SELECT session_id,
                       arg_min(author, step_id) FILTER (WHERE source = 'user')
                           AS first_user_author,
                       arg_max(message, step_id)
                           FILTER (WHERE source = 'agent' AND length(message) > 0)
                           AS last_agent_message,
                       count(*) FILTER (WHERE author = 'human') AS human_turns,
                       count(*) FILTER (
                           WHERE author = 'harness' AND {INTERRUPT_PREDICATE_SQL}
                       ) AS interrupts,
                       count(*) FILTER (WHERE author = 'stop_hook') AS reviewer_blocks
                  FROM authored
                 GROUP BY session_id
            )
            SELECT session_id,
                   {SESSION_KIND_CASE_SQL} AS kind,
                   CASE
                       WHEN regexp_matches(last_agent_message, '{_VERDICT_OK_TRUE_RE}') THEN 'pass'
                       WHEN regexp_matches(last_agent_message, '{_VERDICT_OK_FALSE_RE}') THEN 'block'
                       WHEN reviewer_blocks > 0 THEN 'reviewer_blocked'
                       WHEN interrupts > 0 THEN 'interrupted'
                       ELSE 'clean_end'
                   END AS outcome,
                   human_turns,
                   interrupts,
                   reviewer_blocks
              FROM per_session
        """  # noqa: S608  # nosec B608 - module constants, domain SqlFragment constants, and a SqlFragment relation
    )


def register_authorship(
    con: duckdb.DuckDBPyConnection, author_prefix_rules: Sequence[tuple[str, str]] = ()
) -> None:
    """Create ``step_author``, its three views, then ``session_briefs``.

    In order: ``step_author``, ``user_steps``, ``human_turns``,
    ``session_outcomes``, ``session_briefs``. ``author_prefix_rules`` is the
    installation's own rules (``ATIF_SQL_AUTHOR_PREFIX_RULES``), which the
    macro tries before the built-in table.

    Raises
    ------
    duckdb.Error
        If any DDL fails (register-or-fail-loud).
    """
    try:
        con.execute(
            "CREATE OR REPLACE MACRO step_author(src, msg) AS "
            f"({step_author_case_sql(author_prefix_rules)});"
        )

        # Every user-role step, sidechain included (flagged), with its author.
        # The text rules decide first; what the converter recorded about the
        # step (a compaction summary, a machine origin, a meta record) then
        # overrides a text that reads as a person's
        # (domain.authorship.USER_STEP_AUTHOR_SQL). ``origin`` and ``is_meta``
        # are returned so a reader can see which of them decided.
        # ``uuid`` is the step's FIRST source uuid, the key user_friction.uuid
        # and perceived_errors.turn_uuid carry, so either joins here directly.
        con.execute(
            f"""
            CREATE OR REPLACE VIEW user_steps AS
            SELECT session_id,
                   step_id,
                   ts,
                   json_extract_string(source_uuids, '$[0]') AS uuid,
                   is_sidechain,
                   is_compact_summary,
                   {USER_STEP_AUTHOR_SQL} AS author,
                   message,
                   origin,
                   is_meta
              FROM (
                  SELECT *, step_author(source, message) AS text_author
                    FROM steps
                   WHERE source = 'user'
              );
            """  # noqa: S608  # nosec B608 - domain SqlFragment constant only
        )

        # What the user actually said: main chain only (a sidechain's "user"
        # turn is the parent agent's prompt to a subagent).
        con.execute(
            """
            CREATE OR REPLACE VIEW human_turns AS
            SELECT session_id, step_id, ts, uuid, message
              FROM user_steps
             WHERE author = 'human'
               AND NOT is_sidechain;
            """
        )

        con.execute(
            f"CREATE OR REPLACE VIEW session_outcomes AS {session_outcomes_select(_STEPS_VIEW)};"  # nosec B608 - module constants and domain SqlFragment constants only
        )
        # One line per session whose id is in ``sids``. Every filter is
        # ``list_contains`` over the argument rather than a join on the id:
        # with a list literal (or a bound list) DuckDB folds it to a constant
        # and pushes it into each scan, so the steps of the listed sessions
        # are read and no others. A join against the unnested list reads
        # every user step of the corpus to classify the few it keeps.
        con.execute(
            f"""
            CREATE OR REPLACE MACRO session_briefs(sids) AS TABLE (
                SELECT s.session_id,
                       s.corpus,
                       s.started_at,
                       o.kind,
                       s.step_count,
                       s.total_cost_usd,
                       s.cwd,
                       CASE WHEN length(a.ask) > {_FIRST_ASK_CHARS}
                            THEN left(a.ask, {_FIRST_ASK_CHARS} - 1) || '…'
                            ELSE a.ask END AS first_ask
                  FROM sessions s
                  LEFT JOIN (
                      SELECT session_id, kind
                        FROM session_outcomes
                       WHERE list_contains(sids, session_id)
                  ) o ON o.session_id = s.session_id
                  LEFT JOIN (
                      SELECT session_id,
                             trim(regexp_replace(
                                 arg_min(message, step_id), '{_WHITESPACE_RUN_RE}', ' ', 'g'
                             )) AS ask
                        FROM human_turns
                       WHERE list_contains(sids, session_id)
                       GROUP BY session_id
                  ) a ON a.session_id = s.session_id
                 WHERE list_contains(sids, s.session_id)
                 ORDER BY s.started_at DESC, s.session_id DESC
            );
            """  # noqa: S608  # nosec B608 - module constants only
        )
        logger.debug(
            "Registered step_author, user_steps, human_turns, session_outcomes, session_briefs"
        )
    except Exception:
        logger.exception("Failed to register the authorship surface")
        raise


__all__ = ["register_authorship", "session_outcomes_select"]

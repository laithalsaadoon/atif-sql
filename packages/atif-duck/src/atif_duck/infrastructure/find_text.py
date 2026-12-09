# SPDX-License-Identifier: Apache-2.0

"""The ``find_text`` table macro: keyword search over what a session said and ran.

``find_text(terms, match_any, as_regex, surfaces, since_ts, until_ts, only_session)``
scans three surfaces (:data:`atif_duck.domain.find_text.FIND_SURFACES`) and
returns one row per matching text: a step's message, one tool call's
arguments, or one tool result's content.

It is a scan, with no index and no second copy of the text. What keeps it
fast is that most of the work is one precompiled regular expression per text:

* Every term becomes a pattern. A plain term is escaped, and each run of
  whitespace in it matches any run of whitespace, so a phrase is found across
  a line break. With ``as_regex`` a term is used as written.
* The first test on a text is ONE pattern built from the arguments alone: the
  alternation of every pattern under ``match_any``, else the longest pattern
  (a text must hold every term, so it holds that one, and the longest is
  usually the rarest). DuckDB folds that expression to a constant when the
  arguments are literals or bound values and compiles it once.
* Only a text that passes is tested against each pattern in turn, which
  compiles a pattern per row. A ``CASE`` keeps that order: two conditions
  joined by ``AND`` are run in whichever order DuckDB measures as cheaper,
  and it measures by trying both.

The hits are read twice, for the rows and for their sessions' kinds, so they
are one ``MATERIALIZED`` set: session, step, snippet, never the text itself.
Without the keyword DuckDB materializes the three scans instead, every
candidate text included, and matches each one once per reader. That is also
why the scope (``since_ts``, ``until_ts``, ``only_session``) is arguments
where a caller might expect to filter the result: a filter on the macro's
output is applied to the materialized hits, after the scan.

Must run after :func:`~atif_duck.infrastructure.authorship.register_authorship`:
the body binds ``steps``, ``tool_calls``, ``tool_results`` and ``step_author``
at CREATE time.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from loguru import logger

from atif_duck.domain.find_text import (
    MATCH_END,
    MATCH_START,
    SNIPPET_CONTEXT_CHARS,
    SNIPPET_ELLIPSIS,
    SNIPPET_MATCH_CHARS,
)
from atif_duck.domain.sql_literal import SqlFragment, sql_literal
from atif_duck.infrastructure.authorship import session_outcomes_select

if TYPE_CHECKING:
    import duckdb

#: The terms to look for. A plain term is lower-cased with its whitespace runs
#: reduced to one space, so "Docker", "docker" and " docker " are one term; a
#: regular expression is kept as written. Blank terms are dropped.
_NEEDLES = SqlFragment(
    r"""list_distinct(list_filter(
            list_transform(
                CAST(terms AS VARCHAR[]),
                lambda t: CASE WHEN as_regex THEN t
                               ELSE lower(array_to_string(
                                        list_filter(string_split_regex(t, '\s+'), lambda w: w <> ''),
                                        ' ')) END),
            lambda t: t <> ''))"""
)

#: One regular expression per term, in term order.
_PATTERNS = SqlFragment(
    rf"""list_transform(
            {_NEEDLES},
            lambda t: CASE WHEN as_regex THEN '(?:' || t || ')'
                           ELSE array_to_string(
                                    list_transform(string_split(t, ' '), lambda w: regexp_escape(w)),
                                    '\s+') END)"""
)

#: Matches a text that holds any term; its leftmost match is what a snippet marks.
_ANY_PATTERN = SqlFragment(f"array_to_string({_PATTERNS}, '|')")

#: The longest pattern: what a text holding every term must hold.
_LONGEST_PATTERN = SqlFragment(
    f"""list_reduce(
            {_PATTERNS},
            lambda longest, p: CASE WHEN length(p) > length(longest) THEN p ELSE longest END,
            '')"""
)

#: The window and session bounds, written against each surface's own columns
#: so they reach its scan. A NULL bound is no bound.
_SCOPE = SqlFragment(
    """(since_ts IS NULL OR ts >= CAST(since_ts AS TIMESTAMP))
           AND (until_ts IS NULL OR ts < CAST(until_ts AS TIMESTAMP))
           AND (only_session IS NULL OR session_id = CAST(only_session AS VARCHAR))"""
)

#: The steps of the sessions that have a hit: what the kind rules read.
_HIT_SESSION_STEPS = SqlFragment(
    "(SELECT * FROM steps WHERE session_id IN (SELECT session_id FROM hits))"
)

#: The number of distinct terms.
_WANTED = SqlFragment(f"len({_NEEDLES})")

#: How many of the terms a text holds.
_HELD = SqlFragment(f"len(list_filter({_PATTERNS}, lambda p: regexp_matches(body, p, 'i')))")

_CONTEXT = int(SNIPPET_CONTEXT_CHARS)

#: ``texts`` puts the three surfaces in one shape. A tool call's arguments are
#: searched as their top-level values joined by line breaks (a nested value as
#: its JSON text), and a result as its text, so a quote or a line break in
#: either matches as written and a JSON key never matches. Both tool surfaces
#: are the agent's: ATIF allows tool calls on agent steps only, and both
#: converters attach a result to the step that made the call.
#:
#: ``candidates`` keeps the texts the mode accepts. Nothing matches when no
#: term is left, or when a pattern can match the empty string: its leftmost
#: match could be no text at all, and there would be nothing to show.
#: ``terms_matched`` is every term unless ``match_any`` asked for less.
#:
#: ``located`` takes the leftmost match of any term, and ``strpos`` of that
#: text is where the snippet centers: for a plain term that is the match
#: itself, and for a regular expression with an anchor or a word boundary it
#: can be an earlier copy of the same text.
#:
#: ``kind`` is ``session_outcomes.kind``, computed for the sessions with a hit
#: only: the view classifies every step of every session before any filter on
#: its output applies.
FIND_TEXT_DDL = SqlFragment(
    rf"""
    CREATE OR REPLACE MACRO find_text(terms, match_any, as_regex, surfaces, since_ts, until_ts, only_session) AS TABLE (
        WITH hits AS MATERIALIZED (
            WITH texts AS (
                SELECT session_id, step_id, ts, source,
                       'message'              AS matched_in,
                       CAST(NULL AS VARCHAR)  AS tool_name,
                       message                AS body
                  FROM steps
                 WHERE list_contains(CAST(surfaces AS VARCHAR[]), 'message')
                   AND {_SCOPE}
                UNION ALL
                SELECT session_id, step_id, ts, 'agent',
                       'arguments',
                       tool_name,
                       array_to_string(json_extract_string(tool_input, '$.*'), chr(10))
                  FROM tool_calls
                 WHERE list_contains(CAST(surfaces AS VARCHAR[]), 'arguments')
                   AND {_SCOPE}
                UNION ALL
                SELECT session_id, step_id, ts, 'agent',
                       'results',
                       CAST(NULL AS VARCHAR),
                       json_extract_string(content, '$')
                  FROM tool_results
                 WHERE list_contains(CAST(surfaces AS VARCHAR[]), 'results')
                   AND {_SCOPE}
            ),
            candidates AS (
                SELECT *,
                       CASE WHEN match_any AND {_WANTED} > 1 THEN {_HELD}
                            ELSE {_WANTED} END AS terms_matched
                  FROM texts
                 WHERE {_WANTED} > 0
                   AND NOT regexp_matches('', {_ANY_PATTERN}, 'i')
                   AND CASE WHEN regexp_matches(
                                     body,
                                     CASE WHEN match_any THEN {_ANY_PATTERN}
                                          ELSE {_LONGEST_PATTERN} END,
                                     'i')
                            THEN match_any OR {_WANTED} = 1 OR {_HELD} = {_WANTED}
                            ELSE false END
            ),
            located AS (
                SELECT *, regexp_extract(body, {_ANY_PATTERN}, 0, 'i') AS hit FROM candidates
            ),
            placed AS (
                SELECT *,
                       strpos(body, hit)                               AS pos,
                       least(length(hit), {int(SNIPPET_MATCH_CHARS)})  AS shown
                  FROM located
            )
            SELECT session_id, step_id, ts, source, matched_in, tool_name, terms_matched,
                   regexp_replace(
                       CASE WHEN pos > {_CONTEXT} + 1 THEN {sql_literal(SNIPPET_ELLIPSIS)} ELSE '' END
                       || substr(body, greatest(1, pos - {_CONTEXT}), least({_CONTEXT}, pos - 1))
                       || {sql_literal(MATCH_START)} || substr(body, pos, shown) || {sql_literal(MATCH_END)}
                       || substr(body, pos + shown, {_CONTEXT})
                       || CASE WHEN length(substr(body, pos + shown, {_CONTEXT} + 1)) > {_CONTEXT}
                               THEN {sql_literal(SNIPPET_ELLIPSIS)} ELSE '' END,
                       '\s+', ' ', 'g') AS snippet
              FROM placed
        )
        SELECT h.session_id, h.step_id, h.ts, h.source, h.matched_in, h.tool_name,
               h.terms_matched, h.snippet, k.kind
          FROM hits h
          LEFT JOIN ({session_outcomes_select(_HIT_SESSION_STEPS)}) k
            ON k.session_id = h.session_id
    );
    """  # noqa: S608  # nosec B608 - module constants, domain constants through int() and sql_literal, and the authorship query
)


def register_find_text(con: duckdb.DuckDBPyConnection) -> None:
    """Create the ``find_text`` table macro.

    Raises
    ------
    duckdb.Error
        If the DDL fails (register-or-fail-loud).
    """
    try:
        con.execute(FIND_TEXT_DDL)
        logger.debug("Registered macro: find_text")
    except Exception:
        logger.exception("Failed to register find_text")
        raise


__all__ = ["FIND_TEXT_DDL", "register_find_text"]

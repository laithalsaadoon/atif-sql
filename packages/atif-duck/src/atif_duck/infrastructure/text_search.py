# SPDX-License-Identifier: Apache-2.0

"""The ``search_text`` table macro: ranked full-text search over the text index.

``search_text(query_text, top_k)`` returns the ``top_k`` steps whose passages
score highest for ``query_text`` under BM25, as the lance extension computes
it over the index :mod:`atif_duck.infrastructure.text_index` keeps: words are
lower-cased, English stop words dropped, and the rest stemmed, so ``migrate``
finds ``migrations``. A passage that holds any of the words can match, and
one that holds more of them, or rarer ones, scores higher. There is no
phrase, boolean or fuzzy matching, and no model call.

A step's score is its best passage's score, and ``matched_in``, ``tool_name``
and ``snippet`` are that one passage's: its surface (``message``,
``arguments`` or ``results``), its tool for an ``arguments`` passage and NULL
otherwise, and about 200 characters of it (:data:`SNIPPET_CHARS`).

The snippet is placed by the query's content words: those of three letters
or more that are not stop words, the longest first. It starts a little
before the first one the passage holds as a whole word; failing that, before
the first word of the passage that begins as one of them does (which is how
``migrate`` places a snippet at ``migrations``); failing that, at the
passage's opening.

Scope
-----
Five optional arguments, passed by name, narrow the passages BEFORE they are
ranked: ``surfaces := ['message']``, ``since_ts := ...``, ``until_ts := ...``
(half open), ``only_session := '<id>'`` and ``excluded_kinds :=
['turn_audit']`` (session kinds to leave out; ``''`` is a session with no
kind). A ``WHERE`` on the macro's result filters after the ranking, over the
``top_k`` it returned.

They are written so the lance extension can take each one into its own
scan (``prefilter = true``): it refuses a filter it cannot push down, and it
cannot push down ``IN`` over two or more values, ``OR``, or a function of a
column. A comparison with a constant it can, which is why the surfaces are
not ``surface IN (...)``: the surfaces left OUT (at most three) become
``surface <> '<name>'``, each folded to a constant from the argument, and the
kinds left out become ``kind <> '<name>'`` the same way.

The candidate pool
------------------
The index returns passages, and a step can have many: the macro asks for
``pool`` of them (``pool := N``; ``greatest(100, 10 * top_k)`` when it is not
given), and ranks the steps they belong to. One step with more matching
passages than the pool holds fills it, and then fewer than ``top_k`` steps
come back though more match. ``candidates`` on every row says how many
passages the index returned: when it equals the pool, a larger ``pool`` can
find more steps, and ``atif-sql search`` asks again with one until it has
``top_k`` steps or the pool was not filled.

How it reads the index
----------------------
* The dataset is named by its path, through :func:`sql_literal`, and nothing
  is attached: with no attached table caller SQL has nothing to ``DELETE``
  from.
* No parameter is named ``k``: inside the macro ``k = ...`` would then read
  as a comparison instead of ``lance_fts``'s own argument.
* The macro is created before the query sandbox locks the connection, and
  runs after it. ``atif-sql query`` refuses a caller's statement that names
  a lance function or a Lance dataset itself, so this macro is the one way
  from ``query`` to the index.

When the index cannot be read
-----------------------------
The macro is still created, with the same parameters and columns, so the
catalog holds on every connection; calling it raises an error that says what
is missing and which free command builds it. A silent empty result would
read as "no match".
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from loguru import logger

from atif_duck.domain.authorship import SESSION_KINDS
from atif_duck.domain.find_text import FIND_SURFACES, SNIPPET_ELLIPSIS
from atif_duck.domain.raw_readers import CORPUS_COLUMN
from atif_duck.domain.sql_literal import SqlFragment, sql_literal
from atif_duck.domain.text_index import NO_KIND, TEXT_COLUMN
from atif_duck.infrastructure.registry import (
    LANCE_EXTENSION,
    lance_extension_installed,
    load_lance_extension,
)

if TYPE_CHECKING:
    from pathlib import Path

    import duckdb

    from atif_duck.infrastructure.text_index import TextIndexLayout

#: The macro's result columns, in order.
SEARCH_TEXT_COLUMNS: tuple[tuple[str, str], ...] = (
    ("session_id", "VARCHAR"),
    ("step_id", "BIGINT"),
    ("ts", "TIMESTAMP"),
    ("source", "VARCHAR"),
    ("matched_in", "VARCHAR"),
    ("tool_name", "VARCHAR"),
    ("score", "FLOAT"),
    ("kind", "VARCHAR"),
    ("snippet", "VARCHAR"),
    (CORPUS_COLUMN, "VARCHAR"),
    ("candidates", "BIGINT"),
)

#: The fewest passages the index is asked for, and how many per step wanted.
MIN_POOL: int = 100
POOL_PER_STEP: int = 10

#: Characters of a snippet, and how many of them come before the word it is
#: placed by.
SNIPPET_CHARS: int = 200
_SNIPPET_LEAD: int = 60

#: English stop words the index drops (``remove_stop_words``), which a snippet
#: is never placed by. The extension does not publish its list, so this one
#: is held to it by test: ``test_search_text.py`` searches for each word in a
#: text that holds it and finds nothing. A word the index drops and this list
#: lacks can still place a snippet, at a word the ranking did not score.
STOP_WORDS: tuple[str, ...] = (
    "i", "me", "my", "myself", "we", "our", "ours", "you", "your", "yours", "yourself", "he",
    "him", "his", "himself", "she", "her", "hers", "herself", "it", "its", "itself", "they",
    "them", "their", "theirs", "what", "which", "who", "whom", "this", "that", "these", "those",
    "am", "is", "are", "was", "were", "be", "been", "being", "have", "has", "had", "having",
    "do", "did", "doing", "should", "a", "an", "the", "and", "but", "if", "or", "as", "until",
    "while", "of", "at", "by", "for", "with", "about", "against", "between", "into", "through",
    "after", "below", "to", "from", "up", "down", "in", "out", "on", "off", "over", "under",
    "again", "further", "then", "here", "there", "when", "where", "how", "all", "both", "each",
    "few", "more", "most", "other", "some", "such", "no", "nor", "not", "own", "same", "so",
    "than", "too",
)  # fmt: skip

#: The shortest query word a snippet is placed by.
_CONTENT_WORD_CHARS: int = 3

#: A character that is not part of a word, or the text's edge on that side.
_BEFORE_WORD: str = r"(?:^|[^\p{L}\p{N}_])"
_AFTER_WORD: str = r"(?:$|[^\p{L}\p{N}_])"

_LOWER_TEXT = SqlFragment(f"lower({TEXT_COLUMN})")

#: The query's content words, longest first: ``{n, w}`` structs, so the sort
#: is by length and then by spelling.
_CONTENT_WORDS = SqlFragment(
    rf"""list_reverse_sort(list_transform(list_filter(
                list_distinct(string_split_regex(lower(CAST(query_text AS VARCHAR)),
                                                 '[^\p{{L}}\p{{N}}_]+')),
                lambda w: length(w) >= {int(_CONTENT_WORD_CHARS)}
                          AND NOT list_contains([{", ".join(sql_literal(word) for word in STOP_WORDS)}], w)),
                lambda w: {{'n': length(w), 'w': w}}))"""
)


def _position(pattern: str, start: str) -> SqlFragment:
    """Where ``pattern`` first matches the passage, 1-based, or 0; ``start`` is what a match at the text's edge begins with.

    The pattern takes the character before the word with it, so the match is
    looked up as a whole (a word found inside another word is not a match),
    and the position steps past that character.
    """
    return SqlFragment(
        f"list_transform([regexp_extract({_LOWER_TEXT}, {pattern})], lambda found: "
        f"CASE WHEN found = '' THEN 0 "
        f"ELSE strpos({_LOWER_TEXT}, found) + CASE WHEN starts_with(found, {start}) THEN 0 ELSE 1 END "
        f"END)[1]"
    )


#: Where the snippet is placed: the first content word the passage holds
#: whole, else the first word that begins as a content word does (all but
#: its last three letters, and three at least), else 0 for the opening.
_STEM = "left(s.w, greatest(3, length(s.w) - 3))"
_HIT_AT = SqlFragment(
    f"""coalesce(list_filter(
                list_concat(
                    list_transform({_CONTENT_WORDS}, lambda s: {
        _position(
            f"{sql_literal(_BEFORE_WORD)} || regexp_escape(s.w) || {sql_literal(_AFTER_WORD)}",
            "s.w",
        )
    }),
                    list_transform({_CONTENT_WORDS}, lambda s: {
        _position(f"{sql_literal(_BEFORE_WORD)} || regexp_escape({_STEM})", _STEM)
    })),
                lambda place: place > 0)[1], 0)"""
)

#: The surfaces the ``surfaces`` argument leaves out; none when it is NULL.
_EXCLUDED_SURFACES = SqlFragment(
    f"""list_filter(
                [{", ".join(sql_literal(name) for name in FIND_SURFACES)}],
                lambda s: surfaces IS NOT NULL
                          AND NOT list_contains(CAST(surfaces AS VARCHAR[]), s))"""
)

#: One comparison per surface that can be left out. An absent one compares
#: with the empty string, which no passage's surface is.
_SURFACE_SCOPE = SqlFragment(
    "\n               AND ".join(
        f"surface <> coalesce({_EXCLUDED_SURFACES}[{int(index)}], '')"
        for index in range(1, len(FIND_SURFACES) + 1)
    )
)

#: A value no passage's ``kind`` is, for a comparison that leaves nothing out.
_NOT_A_KIND: str = "-"

#: One comparison per kind that can be left out: every session kind, and
#: :data:`NO_KIND` for a session without one.
_KIND_SCOPE = SqlFragment(
    "\n               AND ".join(
        f"kind <> coalesce(CAST(excluded_kinds AS VARCHAR[])[{int(index)}], {sql_literal(_NOT_A_KIND)})"
        for index in range(1, len(SESSION_KINDS) + 2)
    )
)

_LEAD = int(_SNIPPET_LEAD)
_SHOWN = int(SNIPPET_CHARS)

#: About :data:`SNIPPET_CHARS` characters of a passage around ``hit_at``, on one line.
_SNIPPET = SqlFragment(
    rf"""regexp_replace(
                   CASE WHEN hit_at > {_LEAD} + 1 THEN {sql_literal(SNIPPET_ELLIPSIS)} ELSE '' END
                   || substr({TEXT_COLUMN}, greatest(1, hit_at - {_LEAD}), {_SHOWN})
                   || CASE WHEN length({TEXT_COLUMN}) > greatest(1, hit_at - {_LEAD}) + {_SHOWN} - 1
                           THEN {sql_literal(SNIPPET_ELLIPSIS)} ELSE '' END,
                   '\s+', ' ', 'g')"""
)

#: The ranking, over the candidate passages ``passages`` names. ``top`` is
#: one passage of the step, the best, so its three members never mix two.
#: The snippet is placed and cut for the ``top_k`` steps that are returned
#: and for no other: placing one runs several regular expressions over a
#: passage, and the pool holds ten passages or more per step returned.
_RANKED = SqlFragment(
    f"""
        , best AS (
            SELECT {CORPUS_COLUMN}, session_id, step_id,
                   any_value(ts)     AS ts,
                   any_value(source) AS source,
                   any_value(kind)   AS kind,
                   max(_score)       AS score,
                   count(*)          AS held,
                   arg_max(struct_pack(surface := surface, tool_name := tool_name,
                                       passage := {TEXT_COLUMN}),
                           _score)   AS top
              FROM passages
             GROUP BY {CORPUS_COLUMN}, session_id, step_id
        ),
        kept AS (
            SELECT {CORPUS_COLUMN}, session_id, step_id, ts, source, kind, score,
                   top.surface   AS matched_in,
                   top.tool_name AS tool_name,
                   top.passage   AS {TEXT_COLUMN},
                   CAST(sum(held) OVER () AS BIGINT) AS candidates
              FROM best
             ORDER BY score DESC, session_id, step_id, {CORPUS_COLUMN}
             LIMIT top_k
        ),
        placed AS (
            SELECT *, {_HIT_AT} AS hit_at
              FROM kept
        )
        SELECT session_id, step_id, ts, source, matched_in, tool_name, score,
               nullif(kind, {sql_literal(NO_KIND)}) AS kind,
               {_SNIPPET}    AS snippet,
               {CORPUS_COLUMN},
               candidates
          FROM placed
         ORDER BY score DESC, session_id, step_id, {CORPUS_COLUMN}
    """  # noqa: S608  # nosec B608 - module and domain constants, through int() and sql_literal
)


def _search_text_ddl(dataset: Path, corpus: str | None) -> SqlFragment:
    """``CREATE MACRO search_text`` over the dataset at ``dataset``, scoped to ``corpus`` if given.

    ``CREATE MACRO`` cannot be prepared, so the path and the corpus name
    enter the text through :func:`sql_literal`.
    """
    corpus_scope = (
        SqlFragment("")
        if corpus is None
        else SqlFragment(f"{CORPUS_COLUMN} = {sql_literal(corpus)}\n               AND ")
    )
    return SqlFragment(
        f"""
    CREATE OR REPLACE MACRO search_text(query_text, top_k, surfaces := NULL, since_ts := NULL, until_ts := NULL, only_session := NULL, excluded_kinds := NULL, pool := NULL) AS TABLE (
        WITH passages AS (
            SELECT {CORPUS_COLUMN}, session_id, step_id, ts, source, surface, tool_name, kind,
                   {TEXT_COLUMN}, _score
              FROM lance_fts({sql_literal(str(dataset))}, {sql_literal(TEXT_COLUMN)},
                             CAST(query_text AS VARCHAR),
                             k = coalesce(CAST(pool AS INTEGER),
                                          greatest({int(MIN_POOL)}, {int(POOL_PER_STEP)} * CAST(top_k AS INTEGER))),
                             prefilter = true)
             WHERE {corpus_scope}{_SURFACE_SCOPE}
               AND {_KIND_SCOPE}
               AND (since_ts IS NULL OR ts >= CAST(since_ts AS TIMESTAMP))
               AND (until_ts IS NULL OR ts < CAST(until_ts AS TIMESTAMP))
               AND (only_session IS NULL OR session_id = CAST(only_session AS VARCHAR))
        ){_RANKED}
    );
    """  # noqa: S608  # nosec B608 - module constants; the path and the corpus are sql_literals
    )


#: The result columns as typed NULLs: what the refusing macro selects.
_NO_ROW = SqlFragment(
    ", ".join(f"CAST(NULL AS {sql_type}) AS {name}" for name, sql_type in SEARCH_TEXT_COLUMNS)
)


def _refusing_ddl(reason: str) -> SqlFragment:
    """``CREATE MACRO search_text`` with the real one's shape, raising ``reason`` when called."""
    return SqlFragment(
        f"""
    CREATE OR REPLACE MACRO search_text(query_text, top_k, surfaces := NULL, since_ts := NULL, until_ts := NULL, only_session := NULL, excluded_kinds := NULL, pool := NULL) AS TABLE (
        SELECT {_NO_ROW} WHERE error({sql_literal(reason)})
    );
    """  # nosec B608 - a module constant and a sql_literal
    )


#: Why ``search_text`` cannot read an index, as :attr:`Refusal.cause`.
CAUSE_NOT_REQUESTED: str = "not_requested"
CAUSE_NO_INDEX: str = "no_index"
CAUSE_EXTENSION_MISSING: str = "extension_missing"
#: A refusal read back from an error message, which does not carry its cause.
CAUSE_UNKNOWN: str = "unknown"

#: How a refusal is written into the error the macro raises, so a caller that
#: catches the error can take it apart again (:meth:`Refusal.parse`).
REFUSAL_PREFIX: str = "search_text: "
REFUSAL_FIX: str = ". To fix: "


@dataclass(frozen=True, slots=True)
class Refusal:
    """Why ``search_text`` cannot read an index here, and the free command that changes that."""

    cause: str
    message: str
    hint: str

    @property
    def text(self) -> str:
        """What the refusing macro raises: the name, what is missing, what to run."""
        return f"{REFUSAL_PREFIX}{self.message}{REFUSAL_FIX}{self.hint}"

    @classmethod
    def parse(cls, error_text: str) -> Refusal | None:
        """The refusal inside a DuckDB error message the refusing macro raised, if it is one."""
        _, found, rest = error_text.partition(REFUSAL_PREFIX)
        message, split, hint = rest.partition(REFUSAL_FIX)
        if not found or not split:
            return None
        return cls(CAUSE_UNKNOWN, message.strip(), hint.strip())


def unavailable(
    con: duckdb.DuckDBPyConnection, text_index: TextIndexLayout | None
) -> Refusal | None:
    """Why ``search_text`` cannot read ``text_index`` on this connection, or ``None`` when it can.

    Reads the directory and DuckDB's local extension listing: nothing is
    loaded, opened or installed. ``atif-sql search`` asks this before it
    runs, so its error is the one the macro would raise.
    """
    if text_index is None:
        return Refusal(
            CAUSE_NOT_REQUESTED,
            "this connection was registered without the text index",
            "`atif-sql query` registers it for a statement that calls the macro by name",
        )
    installed = lance_extension_installed(con)
    if not installed:
        # With no extension no index can be built either, so this comes
        # first: the hint that says to build an index would send a reader to
        # a command that cannot.
        held = (
            f"the text index at {text_index.dataset_path} cannot be read"
            if text_index.exists()
            else "there is no text index and none can be built"
        )
        return Refusal(
            CAUSE_EXTENSION_MISSING,
            f"DuckDB's {LANCE_EXTENSION} extension is not installed, so {held}",
            "`atif-sql find` searches without an index and works here. For ranked search, "
            "`atif-sql embed --install-extension` installs the extension (a one-time download, "
            "where this machine reaches the network and DuckDB publishes a build for it), and "
            "the next `atif-sql materialize` builds the index; neither calls a model",
        )
    if not text_index.exists():
        return Refusal(
            CAUSE_NO_INDEX,
            f"there is no text index at {text_index.dataset_path}",
            "`atif-sql materialize` builds it once a lake exists (`atif-sql lake rebuild` "
            "creates the lake); neither calls a model",
        )
    return None


def register_search_text(
    con: duckdb.DuckDBPyConnection,
    text_index: TextIndexLayout | None,
    corpus: str | None,
) -> Refusal | None:
    """Create the ``search_text`` table macro; return why it refuses, or ``None`` when it reads an index.

    With ``text_index`` it loads the lance extension when that is installed
    (never installing it) and binds the macro over the dataset, scoped to
    ``corpus`` (``None``: every corpus the index holds). Without one, without
    the extension, or without a dataset, it creates the macro that refuses
    with the reason (:func:`unavailable`), so the name is on every registered
    connection.

    Raises
    ------
    duckdb.Error
        If the DDL fails (register-or-fail-loud).
    """
    refusal = unavailable(con, text_index)
    try:
        if refusal is None and text_index is not None:
            load_lance_extension(con)
            # The body binds when the macro is called, so this opens nothing:
            # a dataset the extension cannot open raises on the caller's
            # statement, as an unreadable file does for any view.
            con.execute(_search_text_ddl(text_index.dataset_path, corpus))
        elif refusal is not None:
            con.execute(_refusing_ddl(refusal.text))
    except Exception:
        logger.exception("Failed to register search_text")
        raise
    if refusal is None:
        logger.debug("Registered macro: search_text")
    else:
        logger.debug("Registered macro: search_text (refusing: {})", refusal.cause)
    return refusal


__all__ = [
    "CAUSE_EXTENSION_MISSING",
    "CAUSE_NOT_REQUESTED",
    "CAUSE_NO_INDEX",
    "CAUSE_UNKNOWN",
    "MIN_POOL",
    "POOL_PER_STEP",
    "REFUSAL_FIX",
    "REFUSAL_PREFIX",
    "SEARCH_TEXT_COLUMNS",
    "SNIPPET_CHARS",
    "STOP_WORDS",
    "Refusal",
    "register_search_text",
    "unavailable",
]

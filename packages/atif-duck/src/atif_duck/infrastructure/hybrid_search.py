# SPDX-License-Identifier: Apache-2.0

"""The ``hybrid_search`` table macro: the lexical and the dense ranking fused by rank.

``hybrid_search(query_text, query_vec, top_k)`` ranks steps twice and fuses
the two rankings (:mod:`atif_duck.domain.fusion`, which has the rule, its
constants and what they cost):

* the lexical arm is ``search_text``: BM25 over the text index's passages,
  one row per step, any surface;
* the dense arm is the cosine ranking ``atif-sql search --mode dense`` runs:
  step messages by the similarity of their stored embedding to
  ``query_vec``, the query's embedding, which the caller computes (the
  ``search`` command embeds the text with the corpus's provider).

Each arm contributes its first :func:`atif_duck.domain.fusion.arm_candidates`
steps, steps that tie in an arm share a rank, and a step is one row
whichever arms found it: the dense arm reads messages only and the lexical
arm any surface, so the two are joined on the step, not on a text. The
lexical arm leads: the dense arm raises a step the lexical arm found and
never lowers it, and a step only the dense arm found comes after the
lexical arm's leading steps. ``arms`` says which arms found a hit, ``rrf``
is the fused value the rows are ordered by, ``score`` and ``matched_in`` are
the lexical arm's (NULL when it did not find the step), and ``sim`` is the
dense arm's (NULL when it did not). The two scores are not comparable with
each other, and ``rrf`` compares hits of one call only.

What the dense arm finds
------------------------
A step is in the dense arm when all of this holds:

* ``query_vec`` is not NULL (a scalar subquery that finds no vector is);
* the step's own message could have been embedded: it has
  :data:`EMBEDDED_MESSAGE_MIN_CHARS` characters or more. A vector is joined
  to a step by the step's first source uuid, and a step with no message can
  share that uuid with one that has;
* ``surfaces`` is NULL or names ``message``, the one surface the arm reads:
  a search of tool arguments or results alone has no dense arm;
* its similarity is ``min_sim`` or more, when ``min_sim`` is given. A
  nearest neighbor always exists, however far, so without a floor the arm
  finds something for any query. The floor depends on the embedding model:
  the ``search`` command passes its provider's, and a call from SQL that
  passes none gets every neighbor.

Scope
-----
The optional scope arguments are ``search_text``'s, and each narrows BOTH
arms before they are ranked: ``since_ts``, ``until_ts``, ``only_session``
and ``excluded_kinds``. ``surfaces`` narrows the lexical arm and decides
whether there is a dense arm, and ``pool`` is the lexical arm's candidate
pool.

A session's kind comes from the text index in both arms, so the arms agree
on it, and the dense arm reads it with one scan of the index's ``session_id``
and ``kind`` columns in place of a pass over every step's text. A session
the index has not taken yet has no kind there and reads as a session with
none, and a dense hit from it is fused as a step the lexical arm could not
have ranked.

When it cannot run
------------------
The macro needs the text index and the embeddings surface. Without the
index it is created with the same shape and refuses as ``search_text``
does, with the same words, so the catalog holds and the error names what to
run. Without embeddings ``message_embeddings`` is empty and the dense arm
finds nothing: the result is the lexical ranking, with ``arms`` saying so. A
connection registered without the embeddings surface (``skip_vss``) has no
``hybrid_search``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from loguru import logger

from atif_duck.domain.find_text import FIND_SURFACES
from atif_duck.domain.fusion import (
    ARM_CANDIDATES_PER_HIT,
    ARM_MIN_CANDIDATES,
    ASSUMED_BEHIND,
    DENSE,
    DENSE_WEIGHT,
    LEXICAL,
    LEXICAL_WEIGHT,
    RRF_K,
)
from atif_duck.domain.raw_readers import CORPUS_COLUMN
from atif_duck.domain.sql_literal import SqlFragment, sql_literal
from atif_duck.domain.text_index import NO_KIND
from atif_duck.infrastructure.registry import load_lance_extension
from atif_duck.infrastructure.text_search import SNIPPET_CHARS, unavailable

if TYPE_CHECKING:
    from pathlib import Path

    import duckdb

    from atif_duck.infrastructure.text_index import TextIndexLayout

#: The macro's result columns, in order.
HYBRID_SEARCH_COLUMNS: tuple[tuple[str, str], ...] = (
    ("session_id", "VARCHAR"),
    ("step_id", "BIGINT"),
    ("ts", "TIMESTAMP"),
    ("source", "VARCHAR"),
    ("arms", "VARCHAR[]"),
    ("rrf", "DOUBLE"),
    ("matched_in", "VARCHAR"),
    ("tool_name", "VARCHAR"),
    ("score", "FLOAT"),
    ("sim", "FLOAT"),
    ("kind", "VARCHAR"),
    ("snippet", "VARCHAR"),
    (CORPUS_COLUMN, "VARCHAR"),
    ("candidates", "BIGINT"),
    ("lexical_steps", "BIGINT"),
)

#: The shortest message ``atif-sql embed`` gives a vector: atif-embed's
#: ``MIN_TEXT_CHARS``. The import contract keeps atif-duck from reading it
#: there, so it is written twice, and a test in atif-cli compares the two.
EMBEDDED_MESSAGE_MIN_CHARS: int = 32

#: The surface the dense arm reads.
_MESSAGE: str = FIND_SURFACES[0]

#: How many steps each arm ranks, as SQL over the macro's ``top_k``: the rule
#: of :func:`atif_duck.domain.fusion.arm_candidates`.
_ARM = SqlFragment(
    f"greatest({int(ARM_MIN_CANDIDATES)}, {int(ARM_CANDIDATES_PER_HIT)} * CAST(top_k AS INTEGER))"
)

_K = int(RRF_K)
_BEHIND = int(ASSUMED_BEHIND)
_LEXICAL_WEIGHT = SqlFragment(repr(float(LEXICAL_WEIGHT)))
_DENSE_WEIGHT = SqlFragment(repr(float(DENSE_WEIGHT)))

#: The fused value of a row of ``lex FULL OUTER JOIN den``: the rule of
#: :func:`atif_duck.domain.fusion.fuse`. A lexical hit counts its lexical
#: rank and the better of its dense rank and that rank (one place behind it
#: with no dense rank); a hit the dense arm alone found counts its dense
#: rank, and one place behind it for the lexical arm when the index does
#: not hold its session.
_FUSED = SqlFragment(
    f"""CASE WHEN lex.place IS NOT NULL
                    THEN {_LEXICAL_WEIGHT} / ({_K} + lex.place)
                         + {_DENSE_WEIGHT} / ({_K} + CASE WHEN den.place IS NULL
                                                          THEN lex.place + {_BEHIND}
                                                          ELSE least(den.place, lex.place) END)
                    ELSE {_DENSE_WEIGHT} / ({_K} + den.place)
                         + CASE WHEN den.unindexed
                                THEN {_LEXICAL_WEIGHT} / ({_K} + den.place + {_BEHIND})
                                ELSE 0 END
               END"""
)

_SHOWN = int(SNIPPET_CHARS)


def _hybrid_search_ddl(dataset: Path, corpus: str | None) -> SqlFragment:
    """``CREATE MACRO hybrid_search`` over the dataset at ``dataset``, scoped to ``corpus`` if given.

    With ``corpus`` the connection reads one corpus: the dense arm's rows
    are that corpus's, and the kinds are read for it alone. Without one the
    connection spans every corpus the lake holds, and a dense hit's corpus is
    its session's (``sessions.corpus``), as ``search --all-corpora`` has it.
    """
    one_corpus = corpus is not None
    dense_corpus = SqlFragment(sql_literal(corpus) if one_corpus else "c.corpus")
    corpus_join = SqlFragment(
        "" if one_corpus else "\n              JOIN sessions c ON c.session_id = s.session_id"
    )
    kinds_scope = SqlFragment(
        f"\n             WHERE {CORPUS_COLUMN} = {sql_literal(corpus)}" if one_corpus else ""
    )
    return SqlFragment(
        rf"""
    CREATE OR REPLACE MACRO hybrid_search(query_text, query_vec, top_k, surfaces := NULL, since_ts := NULL, until_ts := NULL, only_session := NULL, excluded_kinds := NULL, pool := NULL, min_sim := NULL) AS TABLE (
        WITH lex AS (
            SELECT *, rank() OVER (ORDER BY score DESC) AS place
              FROM search_text(CAST(query_text AS VARCHAR), {_ARM},
                               surfaces := surfaces, since_ts := since_ts, until_ts := until_ts,
                               only_session := only_session, excluded_kinds := excluded_kinds,
                               pool := pool)
        ),
        kinds AS (
            SELECT {CORPUS_COLUMN}, session_id, any_value(kind) AS kind
              FROM {sql_literal(str(dataset))}{kinds_scope}
             GROUP BY {CORPUS_COLUMN}, session_id
        ),
        nearest AS (
            SELECT {dense_corpus} AS {CORPUS_COLUMN}, s.session_id, s.step_id, s.ts, s.source,
                   s.message,
                   list_cosine_similarity(me.embedding, query_vec) AS sim,
                   list_cosine_distance(me.embedding, query_vec)   AS distance
              FROM message_embeddings me
              JOIN steps s ON json_extract_string(s.source_uuids, '$[0]') = me.uuid{corpus_join}
             WHERE query_vec IS NOT NULL
               AND (surfaces IS NULL
                    OR list_contains(CAST(surfaces AS VARCHAR[]), {sql_literal(_MESSAGE)}))
               AND length(s.message) >= {int(EMBEDDED_MESSAGE_MIN_CHARS)}
               AND (since_ts IS NULL OR s.ts >= CAST(since_ts AS TIMESTAMP))
               AND (until_ts IS NULL OR s.ts < CAST(until_ts AS TIMESTAMP))
               AND (only_session IS NULL OR s.session_id = CAST(only_session AS VARCHAR))
        ),
        den AS (
            SELECT nearest.*, coalesce(kinds.kind, {sql_literal(NO_KIND)}) AS kind,
                   kinds.session_id IS NULL AS unindexed,
                   rank() OVER (ORDER BY distance) AS place
              FROM nearest
              LEFT JOIN kinds ON kinds.{CORPUS_COLUMN} = nearest.{CORPUS_COLUMN}
                             AND kinds.session_id = nearest.session_id
             WHERE sim IS NOT NULL
               AND (min_sim IS NULL OR sim >= CAST(min_sim AS DOUBLE))
               AND (excluded_kinds IS NULL
                    OR NOT list_contains(CAST(excluded_kinds AS VARCHAR[]),
                                         coalesce(kinds.kind, {sql_literal(NO_KIND)})))
           QUALIFY place <= {_ARM}
        )
        SELECT coalesce(lex.session_id, den.session_id) AS session_id,
               coalesce(lex.step_id, den.step_id)       AS step_id,
               coalesce(lex.ts, den.ts)                 AS ts,
               coalesce(lex.source, den.source)         AS source,
               list_filter([CASE WHEN lex.place IS NOT NULL THEN {sql_literal(LEXICAL)} END,
                            CASE WHEN den.place IS NOT NULL THEN {sql_literal(DENSE)} END],
                           lambda arm: arm IS NOT NULL) AS arms,
               {_FUSED}                                 AS rrf,
               lex.matched_in                           AS matched_in,
               lex.tool_name                            AS tool_name,
               lex.score                                AS score,
               CAST(den.sim AS FLOAT)                   AS sim,
               coalesce(lex.kind, nullif(den.kind, {sql_literal(NO_KIND)})) AS kind,
               coalesce(lex.snippet,
                        regexp_replace(substr(den.message, 1, {_SHOWN}), '\s+', ' ', 'g')) AS snippet,
               coalesce(lex.{CORPUS_COLUMN}, den.{CORPUS_COLUMN}) AS {CORPUS_COLUMN},
               coalesce((SELECT max(candidates) FROM lex), 0) AS candidates,
               (SELECT count(*) FROM lex)               AS lexical_steps
          FROM lex
          FULL OUTER JOIN den
            ON lex.{CORPUS_COLUMN} = den.{CORPUS_COLUMN}
           AND lex.session_id = den.session_id
           AND lex.step_id = den.step_id
         ORDER BY rrf DESC, session_id, step_id, {CORPUS_COLUMN}
         LIMIT top_k
    );
    """  # noqa: S608  # nosec B608 - module and domain constants; the path and the corpus are sql_literals
    )


#: The result columns as typed NULLs: what the refusing macro selects.
_NO_ROW = SqlFragment(
    ", ".join(f"CAST(NULL AS {sql_type}) AS {name}" for name, sql_type in HYBRID_SEARCH_COLUMNS)
)


def _refusing_ddl(reason: str) -> SqlFragment:
    """``CREATE MACRO hybrid_search`` with the real one's shape, raising ``reason`` when called."""
    return SqlFragment(
        f"""
    CREATE OR REPLACE MACRO hybrid_search(query_text, query_vec, top_k, surfaces := NULL, since_ts := NULL, until_ts := NULL, only_session := NULL, excluded_kinds := NULL, pool := NULL, min_sim := NULL) AS TABLE (
        SELECT {_NO_ROW} WHERE error({sql_literal(reason)})
    );
    """  # nosec B608 - module constants and a sql_literal
    )


def register_hybrid_search(
    con: duckdb.DuckDBPyConnection,
    text_index: TextIndexLayout | None,
    corpus: str | None,
) -> None:
    """Create the ``hybrid_search`` table macro, after ``search_text`` and the embeddings surface.

    With a text index that can be read it binds the macro over the index
    and ``message_embeddings``, scoped to ``corpus`` (``None``: every corpus
    the lake holds). Otherwise it creates the macro that refuses with
    ``search_text``'s reason (:func:`atif_duck.infrastructure.text_search.unavailable`).

    Raises
    ------
    duckdb.Error
        If the DDL fails (register-or-fail-loud).
    """
    refusal = unavailable(con, text_index)
    try:
        if refusal is None and text_index is not None:
            load_lance_extension(con)
            con.execute(_hybrid_search_ddl(text_index.dataset_path, corpus))
        elif refusal is not None:
            con.execute(_refusing_ddl(refusal.text))
    except Exception:
        logger.exception("Failed to register hybrid_search")
        raise
    logger.debug(
        "Registered macro: hybrid_search{}",
        "" if refusal is None else f" (refusing: {refusal.cause})",
    )


__all__ = ["EMBEDDED_MESSAGE_MIN_CHARS", "HYBRID_SEARCH_COLUMNS", "register_hybrid_search"]

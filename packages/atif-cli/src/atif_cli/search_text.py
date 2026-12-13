# SPDX-License-Identifier: Apache-2.0

"""``atif-sql search`` in its default mode: ranked full-text search, with no model call.

``search`` has modes (:class:`SearchMode`). ``lexical`` is this module: the
``search_text`` table macro (:mod:`atif_duck.infrastructure.text_search`)
with the command's flags as its scope and a step reference per hit. ``dense``
is the cosine search over embeddings in :mod:`atif_cli.app`. A mode is a
value of one flag.

What both modes share is here too: the request (:func:`build_request`, which
checks the query text and ``-k`` before anything is opened or embedded), the
kind rule, and the output (:func:`emit_hits`).

Scope
-----
``--since``, ``--until``, ``--session-id``, ``--in`` and ``--kind`` are all
``search_text``'s own scope arguments in lexical mode: they narrow the
passages before they are ranked, so nothing that matches is dropped after
the ranking. The session's kind is a column of the index for that reason.

Session kinds
-------------
Automated audits (``turn_audit``) quote the turn they review, so text that
appears once in real work appears again in every audit of it and outranks
it. ``search`` leaves them out unless ``--kind`` asks, in both modes, as
``find`` and ``sessions`` do; ``--session-id`` searches the one session
whatever its kind. The output says which kinds were left out.

The candidate pool
------------------
The index returns passages and the command wants steps. It asks for
:data:`atif_duck.infrastructure.text_search.POOL_PER_STEP` passages per step
wanted; when that pool comes back full and holds fewer than ``-k`` steps (one
long step can fill it), it asks again with :data:`POOL_GROWTH` times as many,
until it has ``-k`` steps, the index returns fewer passages than asked for
(nothing else matches), or the pool reaches :data:`MAX_POOL`. Stopping at
:data:`MAX_POOL` short of ``-k`` is said in the output.

Lean at import: ``atif_cli.app`` imports this module to declare the flag, so
everything heavy is imported inside the functions.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from atif_cli.errors import EXIT_CODES, ClassifiedError
from atif_cli.output import OutputFormat, emit_error, emit_json, emit_rows, resolve_format
from atif_cli.read import format_ref, format_ts
from atif_cli.scope import ALL, KindScope, ScopeError

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime
    from pathlib import Path


class SearchMode(StrEnum):
    """How ``atif-sql search`` ranks: the values of ``--mode``."""

    #: BM25 over the text index. No model call.
    LEXICAL = "lexical"
    #: Cosine similarity over the embeddings store. Embeds the query first.
    DENSE = "dense"


#: The mode when ``--mode`` is not given.
DEFAULT_MODE = SearchMode.LEXICAL

#: The most hits ``-k`` may ask for in lexical mode.
K_MAX = 100

#: How much larger each next candidate pool is, and the most passages one is.
POOL_GROWTH = 4
MAX_POOL = 25_600

#: Decimal places of ``score`` in the output. A score orders the hits of one
#: search; it is not comparable across searches, so more digits say nothing.
SCORE_DIGITS = 3

#: The hit columns, in output order (``corpus`` is added under ``--all-corpora``).
HIT_COLUMNS: tuple[str, ...] = (
    "session_id",
    "step_id",
    "ts",
    "source",
    "matched_in",
    "tool_name",
    "score",
    "kind",
    "snippet",
)

#: What ``ranking`` says in the JSON output, by mode.
RANKINGS: dict[SearchMode, str] = {
    SearchMode.LEXICAL: "BM25 score of the step's best passage, descending; ties by session_id, "
    "step_id",
    SearchMode.DENSE: "cosine similarity of the step message's embedding to the query's, "
    "descending; ties by session_id, step_id",
}

#: The ranking, scoped by ``search_text``'s own arguments (params: query, k,
#: surfaces, since, until, session, kinds left out, pool). The macro orders
#: its rows; the outer ORDER BY keeps that order through the projection.
_LEXICAL_SQL = """
    SELECT session_id, step_id, ts, source, matched_in, tool_name, score, kind, snippet,
           corpus, candidates
      FROM search_text(?, ?, surfaces := ?, since_ts := ?, until_ts := ?, only_session := ?,
                       excluded_kinds := ?, pool := ?)
     ORDER BY score DESC, session_id, step_id, corpus
"""


class SearchInputError(ScopeError):
    """A flag value ``search`` can't use; the message says which and why."""


@dataclass(frozen=True, slots=True)
class SearchRequest:
    """One search, every flag resolved to the value the statement binds."""

    mode: SearchMode
    query: str
    k: int
    #: ``None`` for every surface, else the ones ``--in`` named (lexical mode).
    surfaces: tuple[str, ...] | None
    since: datetime | None
    until: datetime | None
    session: str | None
    kinds: KindScope


@dataclass(frozen=True, slots=True)
class Pool:
    """The last candidate pool a lexical search read."""

    #: How many passages were asked for, and how many the index returned.
    asked: int
    returned: int
    #: How many steps those passages belong to, capped at ``-k``.
    steps: int

    @property
    def cut_short(self) -> bool:
        """True when the pool was full: steps beyond these may match."""
        return self.returned >= self.asked


def parse_surfaces(value: str | None) -> tuple[str, ...] | None:
    """``--in`` as the surfaces to search; ``None`` when it names all of them (or is absent)."""
    from atif_duck.domain.find_text import FIND_SURFACES

    if value is None:
        return None
    chosen = {part.strip() for part in value.split(",") if part.strip()}
    unknown = sorted(chosen - set(FIND_SURFACES))
    if unknown or not chosen:
        problem = f"--in takes one or more of {', '.join(FIND_SURFACES)} (got {value!r})"
        raise SearchInputError(problem)
    if chosen == set(FIND_SURFACES):
        return None
    return tuple(name for name in FIND_SURFACES if name in chosen)


def default_kinds(kind: str | None, session: str | None) -> KindScope:
    """``--kind`` as a scope, with the default rule: no automated audits.

    The rule is ``find``'s: an audit quotes the turn it reviews, so it is
    left out unless ``--kind`` names it or ``all``, and a search of one
    session (``--session-id``) reads that session whatever its kind.
    """
    from atif_cli.scope import kind_scope
    from atif_duck.domain.authorship import AUDIT_KINDS

    return kind_scope(kind, default_excluded=() if session is not None else AUDIT_KINDS)


def build_request(
    query_text: str,
    *,
    k: int,
    surfaces: str | None,
    since: datetime | None,
    until: datetime | None,
    session: str | None,
    kinds: KindScope,
    mode: SearchMode = DEFAULT_MODE,
) -> SearchRequest:
    """Resolve the flags; raises :class:`SearchInputError` on a value the search can't use.

    Both modes pass through here before anything is opened, so an empty
    query or a ``-k`` below 1 never reaches an index or an embedding model.
    """
    if not query_text.strip():
        problem = "no query text"
        raise SearchInputError(problem)
    if k < 1:
        problem = f"-k must be at least 1 (got {k})"
        raise SearchInputError(problem)
    if mode is SearchMode.DENSE and surfaces is not None:
        problem = "--in applies to --mode lexical; dense mode reads step messages only"
        raise SearchInputError(problem)
    return SearchRequest(
        mode=mode,
        query=query_text,
        k=min(k, K_MAX) if mode is SearchMode.LEXICAL else k,
        surfaces=parse_surfaces(surfaces),
        since=since,
        until=until,
        session=session,
        kinds=kinds,
    )


def _ranked(con: Any, request: SearchRequest, pool: int) -> list[dict[str, Any]]:
    from atif_duck.domain.authorship import SESSION_KINDS
    from atif_duck.domain.text_index import excluded_kind_values

    left_out = excluded_kind_values(request.kinds.only, request.kinds.excluded, SESSION_KINDS)
    cursor = con.execute(
        _LEXICAL_SQL,
        [
            request.query,
            request.k,
            None if request.surfaces is None else list(request.surfaces),
            request.since,
            request.until,
            request.session,
            list(left_out) or None,
            pool,
        ],
    )
    columns = [d[0] for d in cursor.description or ()]
    return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]


def lexical_rows(
    con: Any, request: SearchRequest, *, with_corpus: bool = False, corpus: str | None = None
) -> tuple[list[str], list[tuple[Any, ...]], Pool]:
    """Run one lexical search on a registered connection; return ``(columns, rows, pool)``.

    Rows are in rank order: highest score first, ties by session id, step id,
    then corpus. Each carries :data:`HIT_COLUMNS`, the hit's ``corpus`` when
    ``with_corpus`` says the connection spans several, and ``ref``, the step
    reference ``atif-sql read`` accepts. ``pool`` is the last candidate pool
    read (see the module docstring). Separate from the command so a test can
    search a connection it built itself.
    """
    from atif_duck.infrastructure.text_search import MIN_POOL, POOL_PER_STEP

    asked = max(MIN_POOL, POOL_PER_STEP * request.k)
    while True:
        hits = _ranked(con, request, asked)
        pool = Pool(
            asked=asked, returned=int(hits[0]["candidates"]) if hits else 0, steps=len(hits)
        )
        if len(hits) >= request.k or not pool.cut_short or asked >= MAX_POOL:
            break
        asked = min(asked * POOL_GROWTH, MAX_POOL)
    columns = [*HIT_COLUMNS, *(("corpus",) if with_corpus else ()), "ref"]
    rows: list[tuple[Any, ...]] = []
    for hit in hits:
        hit_corpus = hit["corpus"] if with_corpus else corpus
        hit["ts"] = format_ts(hit["ts"])
        hit["score"] = round(float(hit["score"]), SCORE_DIGITS)
        hit["ref"] = (
            None
            if hit_corpus is None
            else format_ref(str(hit_corpus), str(hit["session_id"]), hit["step_id"], hit["step_id"])
        )
        rows.append(tuple(hit[column] for column in columns))
    return columns, rows, pool


def _kinds_searched(kinds: KindScope) -> list[str] | str | None:
    """``query.kinds`` of the JSON output, as ``find`` writes it.

    The list ``--kind`` named; ``"all"`` when no kind was left out; ``None``
    when the default rule left out ``excluded_kinds``, which then says which.
    """
    if kinds.only is not None:
        return list(kinds.only)
    return None if kinds.excluded else ALL


def _utc_text(moment: datetime | None) -> str | None:
    """A naive UTC instant as ISO 8601 with its ``Z``, or ``None``."""
    return None if moment is None else moment.isoformat(timespec="seconds") + "Z"


def _notes(request: SearchRequest, hits: int, pool: Pool | None) -> list[str]:
    """What the search left out, one clause each; empty when it left out nothing."""
    notes: list[str] = []
    if request.kinds.excluded:
        notes.append(
            f"{', '.join(request.kinds.excluded)} sessions left out: --kind all searches them too"
        )
    if pool is not None and pool.cut_short and hits < request.k:
        notes.append(
            f"the best {pool.asked} passages belong to {hits} step{'s' if hits != 1 else ''}, "
            "and more may match: narrow with --since, --until, --session-id or --in"
        )
    return notes


def emit_hits(
    request: SearchRequest,
    columns: Sequence[str],
    rows: Sequence[Sequence[Any]],
    fmt: OutputFormat,
    *,
    pool: Pool | None = None,
) -> None:
    """Print the hits of either mode, and say what the search left out.

    JSON is one object, shaped as ``find``'s: ``query`` (the search as it
    ran, with ``kinds`` and ``excluded_kinds``), ``ranking``, ``more`` and
    ``hits``, an array of row objects. ``more`` is true when a lexical search
    stopped at :data:`MAX_POOL` passages with fewer than ``-k`` steps, so
    steps it did not reach may match. A table ends with a line that counts
    the hits and names the same things. CSV is the rows alone.
    """
    resolved = resolve_format(fmt)
    notes = _notes(request, len(rows), pool)
    if resolved is OutputFormat.JSON:
        query: dict[str, Any] = {
            "text": request.query,
            "mode": request.mode.value,
            "since": _utc_text(request.since),
            "until": _utc_text(request.until),
            "session": request.session,
            "kinds": _kinds_searched(request.kinds),
            "excluded_kinds": list(request.kinds.excluded),
            "k": request.k,
        }
        if request.mode is SearchMode.LEXICAL:
            from atif_duck.domain.find_text import FIND_SURFACES

            query["in"] = list(request.surfaces or FIND_SURFACES)
        emit_json(
            {
                "query": query,
                "ranking": RANKINGS[request.mode],
                "more": bool(pool is not None and pool.cut_short and len(rows) < request.k),
                "hits": [dict(zip(columns, row, strict=True)) for row in rows],
            },
            fmt,
        )
        return
    emit_rows(columns, rows, fmt)
    if resolved is OutputFormat.TABLE and notes:
        sys.stdout.write(f"({'; '.join(notes)})\n")


def no_text_index(message: str, hint: str) -> ClassifiedError:
    """The typed error for a search with no index to rank: exit 2, and the command that builds one."""
    return ClassifiedError(
        kind="no_text_index",
        exit_code=EXIT_CODES["no_text_index"],
        message=message[:1].upper() + message[1:],
        hint=hint,
    )


def run_lexical(
    request: SearchRequest,
    *,
    corpus_root: Path | None,
    all_corpora: bool,
    lake: bool,
    fmt: OutputFormat,
) -> None:
    """Open the corpus, check there is an index to rank, run the search, and print the hits."""
    import duckdb

    from atif_cli.app import registered_connection
    from atif_cli.duck_errors import classify_duckdb_error
    from atif_cli.text_index import text_index_layout, warn_if_behind
    from atif_duck.infrastructure.text_search import unavailable

    def fail(err: ClassifiedError) -> SystemExit:
        emit_error(err, fmt)
        return SystemExit(err.exit_code)

    with registered_connection(
        "search",
        agent=None,
        corpus_root=corpus_root,
        all_corpora=all_corpora,
        lake=lake,
        fmt=fmt,
        text_index=True,
    ) as registered:
        refusal = unavailable(registered.con, text_index_layout())
        if refusal is not None:
            raise fail(no_text_index(refusal.message, refusal.hint))
        try:
            if registered.from_lake:
                warn_if_behind(registered.con, "search")
            columns, rows, pool = lexical_rows(
                registered.con, request, with_corpus=all_corpora, corpus=registered.corpus
            )
        except duckdb.Error as exc:
            raise fail(classify_duckdb_error(exc)) from exc
    emit_hits(request, columns, rows, fmt, pool=pool)


__all__ = [
    "DEFAULT_MODE",
    "HIT_COLUMNS",
    "K_MAX",
    "MAX_POOL",
    "POOL_GROWTH",
    "RANKINGS",
    "Pool",
    "SearchInputError",
    "SearchMode",
    "SearchRequest",
    "build_request",
    "default_kinds",
    "emit_hits",
    "lexical_rows",
    "no_text_index",
    "parse_surfaces",
    "run_lexical",
]

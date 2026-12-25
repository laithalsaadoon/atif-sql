# SPDX-License-Identifier: Apache-2.0

"""``atif-sql search``: its modes, the ranked full-text search, and what every mode shares.

``search`` has modes (:class:`SearchMode`), the values of one flag:

* ``lexical``, the default, is this module: the ``search_text`` table macro
  (:mod:`atif_duck.infrastructure.text_search`) with the command's flags as
  its scope and a step reference per hit. No model call.
* ``dense`` is the cosine search over embeddings in :mod:`atif_cli.app`.
* ``hybrid`` is the ``hybrid_search`` macro
  (:mod:`atif_duck.infrastructure.hybrid_search`): the two rankings fused by
  rank, the lexical one leading. It embeds the query with the corpus's
  provider, so it is the dense mode's command as far as credentials, errors
  and exit codes go, and :mod:`atif_cli.app` runs it beside that mode. Its
  rows are read here (:func:`hybrid_rows`).

A search costs money only when a mode that embeds the query (``hybrid`` or
``dense``) runs on a corpus whose embedding provider is a paid one, which is
every row of atif-embed's provider table but ``gemma``. The mode comes from
``--mode``, else from :data:`SEARCH_MODE_ENV`, else it is ``lexical``
(:func:`resolve_mode`).

What the modes share is here too: the request (:func:`build_request`, which
checks the query text and ``-k`` before anything is opened or embedded), the
kind rule, and the output (:func:`emit_hits`).

Scope
-----
``--since``, ``--until``, ``--session-id``, ``--in`` and ``--kind`` are all
``search_text``'s own scope arguments in lexical mode: they narrow the
passages before they are ranked, so nothing that matches is dropped after
the ranking. The session's kind is a column of the index for that reason.
``hybrid_search`` takes the same arguments and narrows both of its rankings
with them. Its dense ranking reads step messages only, so an ``--in`` that
leaves ``message`` out leaves that ranking out: such a search is the lexical
one, embeds nothing, and says so (:data:`NO_DENSE_ARM`).

Session kinds
-------------
Automated audits (``turn_audit``) quote the turn they review, so text that
appears once in real work appears again in every audit of it and outranks
it. ``search`` leaves them out unless ``--kind`` asks, in every mode, as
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
:data:`MAX_POOL` short of ``-k`` is said in the output. A hybrid search
widens the same way, for the steps its lexical ranking contributes, by
running its one statement again: the macro returns how many passages the
index gave and how many steps they belong to.

Lean at import: ``atif_cli.app`` imports this module to declare the flag, so
everything heavy is imported inside the functions.
"""

from __future__ import annotations

import os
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
    #: The lexical and the dense ranking fused by rank. Embeds the query first.
    HYBRID = "hybrid"
    #: Cosine similarity over the embeddings store. Embeds the query first.
    DENSE = "dense"


#: The mode when neither ``--mode`` nor :data:`SEARCH_MODE_ENV` names one.
DEFAULT_MODE = SearchMode.LEXICAL

#: The variable that names a person's own default mode. ``hybrid`` or
#: ``dense`` there makes a ``search`` with no ``--mode`` embed its query,
#: which is paid on a corpus whose provider is a paid one.
SEARCH_MODE_ENV = "ATIF_SQL_SEARCH_MODE"

#: The modes that embed the query, and so cost money under a paid provider.
EMBEDDING_MODES: frozenset[SearchMode] = frozenset({SearchMode.HYBRID, SearchMode.DENSE})

#: The most hits ``-k`` may ask for in the lexical and hybrid modes.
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

#: The hit columns of ``hybrid``: the lexical ones, with ``arms`` (which
#: rankings found the step) and ``sim`` (the dense ranking's similarity).
HYBRID_HIT_COLUMNS: tuple[str, ...] = (
    "session_id",
    "step_id",
    "ts",
    "source",
    "arms",
    "matched_in",
    "tool_name",
    "score",
    "sim",
    "kind",
    "snippet",
)

#: How each ranking orders its hits, as ``ranking`` says it in the JSON output.
RANKINGS: dict[SearchMode, str] = {
    SearchMode.LEXICAL: "BM25 score of the step's best passage, descending; ties by session_id, "
    "step_id",
    SearchMode.DENSE: "cosine similarity of the step message's embedding to the query's, "
    "descending; ties by session_id, step_id",
    SearchMode.HYBRID: "the lexical ranking (BM25 over passages) leads; the dense ranking (cosine "
    "similarity of step message embeddings, {floor}) raises a step both found and adds its own "
    "after the lexical ones; ties by session_id, step_id",
}


def provider_note(provider: str) -> str:
    """What ``ranking`` calls ``provider``: its name, where the query was embedded, and the cost.

    Read from the provider's row in atif-embed's table, so a provider added
    there is labeled here: ``gemma, on this machine, free`` or ``cohere, on
    Amazon Bedrock, one paid query embedding``. A name with no row comes
    back as it is. The table is imported here, in a call only a search that
    embedded its query makes, so the lexical mode stays off atif-embed.
    """
    from atif_embed.domain.provider_table import PROVIDERS

    spec = PROVIDERS.get(provider)
    if spec is None:
        return provider
    cost = "one paid query embedding" if spec.paid else "free"
    return f"{spec.name}, on {spec.host}, {cost}"


#: Why a hybrid search ran as the lexical one, as ``ranking`` says it.
NO_DENSE_ARM = "--in leaves out message, the one surface the dense ranking reads"


def ranking_text(
    ran: SearchMode,
    *,
    provider: str | None = None,
    floor: float | None = None,
    why: str | None = None,
) -> str:
    """The output's ``ranking``: what ran, a parenthesis that qualifies it, and the order.

    ``ran`` is the ranking that produced the hits. ``provider`` is the
    embedding provider that embedded the query, ``floor`` the similarity a
    step needs for the dense ranking of a hybrid search to count it, and
    ``why`` the reason a hybrid search ran as the lexical one. A lexical
    search with none of them is the bare order.
    """
    order = RANKINGS[ran]
    if ran is SearchMode.HYBRID:
        order = order.format(
            floor="no similarity floor for this provider" if floor is None else f"{floor} or more"
        )
    note = provider_note(provider) if provider else why
    return f"{ran.value} ({note}): {order}" if note else order


def ranking_label(ranking: str) -> str:
    """What ran, without the order: what the line under a table says."""
    return ranking.partition(":")[0]


def resolve_mode(flag: SearchMode | None) -> SearchMode:
    """The mode a search runs in: ``--mode``, else :data:`SEARCH_MODE_ENV`, else the default.

    Raises :class:`SearchInputError` when the variable names no mode. The
    message gives the value's length and never the value: a variable can
    hold a secret by mistake.
    """
    if flag is not None:
        return flag
    named = os.environ.get(SEARCH_MODE_ENV, "").strip().lower()
    if not named:
        return DEFAULT_MODE
    try:
        return SearchMode(named)
    except ValueError:
        problem = (
            f"{SEARCH_MODE_ENV} takes one of {', '.join(mode.value for mode in SearchMode)} "
            f"(got a value of {len(named)} characters)"
        )
        raise SearchInputError(problem) from None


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


#: The fused ranking, scoped by ``hybrid_search``'s own arguments (params:
#: query, vector, k, surfaces, since, until, session, kinds left out, pool,
#: similarity floor).
_HYBRID_SQL = """
    SELECT session_id, step_id, ts, source, arms, matched_in, tool_name, score, sim, kind,
           snippet, corpus, candidates, lexical_steps
      FROM hybrid_search(?, ?, ?, surfaces := ?, since_ts := ?, until_ts := ?,
                         only_session := ?, excluded_kinds := ?, pool := ?, min_sim := ?)
     ORDER BY rrf DESC, session_id, step_id, corpus
"""


class SearchInputError(ScopeError):
    """A flag value ``search`` can't use; the message says which and why."""


@dataclass(frozen=True, slots=True)
class SearchRequest:
    """One search, every flag resolved to the value the statement binds."""

    mode: SearchMode
    query: str
    k: int
    #: ``None`` for every surface, else the ones ``--in`` named (not in dense mode).
    surfaces: tuple[str, ...] | None
    since: datetime | None
    until: datetime | None
    session: str | None
    kinds: KindScope


@dataclass(frozen=True, slots=True)
class Pool:
    """The last candidate pool a lexical ranking read."""

    #: How many passages were asked for, and how many the index returned.
    asked: int
    returned: int
    #: How many steps those passages belong to, capped at ``wanted``.
    steps: int
    #: How many steps the ranking was asked for: ``-k``, or what the lexical
    #: ranking of a hybrid search contributes.
    wanted: int

    @property
    def cut_short(self) -> bool:
        """True when the pool was full: steps beyond these may match."""
        return self.returned >= self.asked

    @property
    def short(self) -> bool:
        """True when the pool was full and held fewer steps than the ranking wanted."""
        return self.cut_short and self.steps < self.wanted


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

    Every mode passes through here before anything is opened, so an empty
    query or a ``-k`` below 1 never reaches an index or an embedding model.
    """
    if not query_text.strip():
        problem = "no query text"
        raise SearchInputError(problem)
    if k < 1:
        problem = f"-k must be at least 1 (got {k})"
        raise SearchInputError(problem)
    if mode is SearchMode.DENSE and surfaces is not None:
        problem = "--in applies to the lexical ranking; dense mode reads step messages only"
        raise SearchInputError(problem)
    return SearchRequest(
        mode=mode,
        query=query_text,
        k=k if mode is SearchMode.DENSE else min(k, K_MAX),
        surfaces=parse_surfaces(surfaces),
        since=since,
        until=until,
        session=session,
        kinds=kinds,
    )


def reads_messages(request: SearchRequest) -> bool:
    """Whether the search's scope admits step messages, the one surface a dense ranking reads."""
    from atif_duck.domain.find_text import FIND_SURFACES

    return request.surfaces is None or FIND_SURFACES[0] in request.surfaces


def _left_out_kinds(request: SearchRequest) -> list[str] | None:
    """The kinds the statement leaves out, as the macros take them; ``None`` for none."""
    from atif_duck.domain.authorship import SESSION_KINDS
    from atif_duck.domain.text_index import excluded_kind_values

    left_out = excluded_kind_values(request.kinds.only, request.kinds.excluded, SESSION_KINDS)
    return list(left_out) or None


def _fetch(cursor: Any) -> list[dict[str, Any]]:
    columns = [d[0] for d in cursor.description or ()]
    return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]


def _hit_rows(
    hits: list[dict[str, Any]],
    names: Sequence[str],
    *,
    with_corpus: bool,
    corpus: str | None,
) -> tuple[list[str], list[tuple[Any, ...]]]:
    """Ranked hits as output rows: ``names``, the corpus when several are read, and ``ref``."""
    columns = [*names, *(("corpus",) if with_corpus else ()), "ref"]
    rows: list[tuple[Any, ...]] = []
    for hit in hits:
        hit_corpus = hit["corpus"] if with_corpus else corpus
        hit["ts"] = format_ts(hit["ts"])
        for scored in ("score", "sim"):
            if hit.get(scored) is not None:
                hit[scored] = round(float(hit[scored]), SCORE_DIGITS)
        hit["ref"] = (
            None
            if hit_corpus is None
            else format_ref(str(hit_corpus), str(hit["session_id"]), hit["step_id"], hit["step_id"])
        )
        rows.append(tuple(hit[column] for column in columns))
    return columns, rows


def _ranked(con: Any, request: SearchRequest, pool: int) -> list[dict[str, Any]]:
    cursor = con.execute(
        _LEXICAL_SQL,
        [
            request.query,
            request.k,
            None if request.surfaces is None else list(request.surfaces),
            request.since,
            request.until,
            request.session,
            _left_out_kinds(request),
            pool,
        ],
    )
    return _fetch(cursor)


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
            asked=asked,
            returned=int(hits[0]["candidates"]) if hits else 0,
            steps=len(hits),
            wanted=request.k,
        )
        if not pool.short or asked >= MAX_POOL:
            break
        asked = min(asked * POOL_GROWTH, MAX_POOL)
    columns, rows = _hit_rows(hits, HIT_COLUMNS, with_corpus=with_corpus, corpus=corpus)
    return columns, rows, pool


def hybrid_rows(
    con: Any,
    request: SearchRequest,
    vector: list[float],
    *,
    floor: float | None,
    with_corpus: bool = False,
    corpus: str | None = None,
) -> tuple[list[str], list[tuple[Any, ...]], Pool]:
    """Run one hybrid search on a registered connection; return ``(columns, rows, pool)``.

    ``vector`` is the query's embedding and ``floor`` the similarity below
    which the dense ranking does not count a step (``None`` for no floor).
    Rows are in the fused order, each with :data:`HYBRID_HIT_COLUMNS`, the
    hit's ``corpus`` when ``with_corpus`` says the connection spans several,
    and ``ref``.

    The lexical ranking contributes :func:`atif_duck.domain.fusion.arm_candidates`
    steps from a pool of passages. The macro says how many passages the
    index returned and how many steps they belong to, so when one long step
    filled the pool the statement runs again with a larger one, as
    :func:`lexical_rows` does, and never otherwise.
    """
    from atif_duck.domain.fusion import arm_candidates
    from atif_duck.infrastructure.text_search import MIN_POOL, POOL_PER_STEP

    wanted = arm_candidates(request.k)
    asked = max(MIN_POOL, POOL_PER_STEP * wanted)
    while True:
        hits = _fetch(
            con.execute(
                _HYBRID_SQL,
                [
                    request.query,
                    vector,
                    request.k,
                    None if request.surfaces is None else list(request.surfaces),
                    request.since,
                    request.until,
                    request.session,
                    _left_out_kinds(request),
                    asked,
                    floor,
                ],
            )
        )
        pool = Pool(
            asked=asked,
            returned=int(hits[0]["candidates"]) if hits else 0,
            steps=int(hits[0]["lexical_steps"]) if hits else 0,
            wanted=wanted,
        )
        if not pool.short or asked >= MAX_POOL:
            break
        asked = min(asked * POOL_GROWTH, MAX_POOL)
    columns, rows = _hit_rows(hits, HYBRID_HIT_COLUMNS, with_corpus=with_corpus, corpus=corpus)
    return columns, rows, pool


def as_hybrid_rows(
    columns: Sequence[str], rows: Sequence[Sequence[Any]]
) -> tuple[list[str], list[tuple[Any, ...]]]:
    """Lexical rows in the hybrid search's shape: every hit found by the lexical ranking alone.

    For a hybrid search whose scope leaves the dense ranking out, so the
    mode prints one set of columns whatever ran.
    """
    from atif_duck.domain.fusion import LEXICAL

    extra = [column for column in columns if column not in HIT_COLUMNS]
    names = [*HYBRID_HIT_COLUMNS, *extra]
    reshaped: list[tuple[Any, ...]] = []
    for row in rows:
        hit = dict(zip(columns, row, strict=True)) | {"arms": [LEXICAL], "sim": None}
        reshaped.append(tuple(hit[name] for name in names))
    return names, reshaped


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


def _notes(request: SearchRequest, ranking: str, pool: Pool | None) -> list[str]:
    """What the search ran and left out, one clause each; empty when there is nothing to say.

    A lexical search says what it left out. A search that embedded its
    query, or a hybrid one that ran without its dense ranking, says first
    which ranking ran and with which provider.
    """
    notes: list[str] = []
    if request.mode is not SearchMode.LEXICAL:
        notes.append(f"ranking: {ranking_label(ranking)}")
    if request.kinds.excluded:
        notes.append(
            f"{', '.join(request.kinds.excluded)} sessions left out: --kind all searches them too"
        )
    if pool is not None and pool.short:
        notes.append(
            f"the best {pool.asked} passages belong to {pool.steps} "
            f"step{'s' if pool.steps != 1 else ''}, and more may match: narrow with --since, "
            "--until, --session-id or --in"
        )
    return notes


def emit_hits(
    request: SearchRequest,
    columns: Sequence[str],
    rows: Sequence[Sequence[Any]],
    fmt: OutputFormat,
    *,
    ranking: str,
    pool: Pool | None = None,
) -> None:
    """Print the hits of any mode, and say what the search ran and left out.

    JSON is one object, shaped as ``find``'s: ``query`` (the search as it
    was asked for, with ``kinds`` and ``excluded_kinds``), ``ranking``
    (:func:`ranking_text`), ``more`` and ``hits``, an array of row objects.
    ``more`` is true when the lexical ranking stopped at :data:`MAX_POOL`
    passages with fewer steps than it wanted, so steps it did not reach may
    match. A table ends with a line that names the same things. CSV is the
    rows alone. In a table and in CSV a hit's ``arms`` is one cell, its
    values joined with ``+`` (``lexical+dense``).
    """
    resolved = resolve_format(fmt)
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
        if request.mode is not SearchMode.DENSE:
            from atif_duck.domain.find_text import FIND_SURFACES

            query["in"] = list(request.surfaces or FIND_SURFACES)
        emit_json(
            {
                "query": query,
                "ranking": ranking,
                "more": bool(pool is not None and pool.short),
                "hits": [dict(zip(columns, row, strict=True)) for row in rows],
            },
            fmt,
        )
        return
    cells = [
        tuple("+".join(cell) if isinstance(cell, list) else cell for cell in row) for row in rows
    ]
    emit_rows(columns, cells, fmt)
    notes = _notes(request, ranking, pool)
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
    """Open the corpus, check there is an index to rank, run the lexical ranking, and print the hits.

    The ``lexical`` mode, and a ``hybrid`` search whose ``--in`` leaves the
    dense ranking nothing to read: that one prints the hybrid columns, and
    its ``ranking`` says why it is the lexical one (:data:`NO_DENSE_ARM`).
    """
    import duckdb

    from atif_cli.app import fail_if_sessions_refused, registered_connection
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
    ranking = ranking_text(SearchMode.LEXICAL)
    if request.mode is SearchMode.HYBRID:
        columns, rows = as_hybrid_rows(columns, rows)
        ranking = ranking_text(SearchMode.LEXICAL, why=NO_DENSE_ARM)
    emit_hits(request, columns, rows, fmt, ranking=ranking, pool=pool)
    fail_if_sessions_refused("search", registered.refused_session_ids, fmt)


__all__ = [
    "DEFAULT_MODE",
    "EMBEDDING_MODES",
    "HIT_COLUMNS",
    "HYBRID_HIT_COLUMNS",
    "K_MAX",
    "MAX_POOL",
    "NO_DENSE_ARM",
    "POOL_GROWTH",
    "RANKINGS",
    "SEARCH_MODE_ENV",
    "Pool",
    "SearchInputError",
    "SearchMode",
    "SearchRequest",
    "as_hybrid_rows",
    "build_request",
    "default_kinds",
    "emit_hits",
    "hybrid_rows",
    "lexical_rows",
    "no_text_index",
    "parse_surfaces",
    "provider_note",
    "ranking_label",
    "ranking_text",
    "reads_messages",
    "resolve_mode",
    "run_lexical",
]

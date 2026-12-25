# SPDX-License-Identifier: Apache-2.0

"""``atif-sql find``: keyword search over messages, tool arguments and tool results.

``search`` ranks the steps that best match a query and returns the best few,
from an index that holds only the opening and ending of a long tool result.
``find`` looks for the words themselves, in messages, tool arguments and
whole tool results, and returns every step that holds them. It is
the ``find_text`` table macro (:mod:`atif_duck.infrastructure.find_text`)
with a default window, a default session-kind rule, a rank and a cap: no
index, no model call, nothing written.

Lean at import like the sub-app modules: ``atif_cli.app`` imports this module
to register the command, so everything heavy (duckdb, atif-duck, and
``atif_cli.app`` itself) is imported inside the command body.
"""

from __future__ import annotations

import csv
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import cyclopts

from atif_cli.errors import EXIT_CODES, ClassifiedError
from atif_cli.output import OutputFormat, emit_error, emit_json, emit_rows, resolve_format
from atif_cli.read import SessionLookupError, format_ref, format_ts, resolve_session
from atif_cli.scope import ALL, ScopeError, kind_scope, parse_window, utc_now as _utc_now

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

#: Hits returned when ``-k`` is not given, and the most ``-k`` may ask for.
K_DEFAULT = 20
K_MAX = 100

#: How far back ``find`` looks when ``--since`` is not given.
DEFAULT_SINCE = "30d"

#: ``--in`` when it is not given: every surface, in ``matched_in`` order.
#: ``tests/test_find_cli.py`` pins this to atif-duck's ``FIND_SURFACES``.
DEFAULT_SURFACES = "message,arguments,results"

#: The hit columns, in output order.
HIT_COLUMNS: tuple[str, ...] = (
    "session_id",
    "step_id",
    "ts",
    "source",
    "matched_in",
    "tool_name",
    "terms_matched",
    "kind",
    "snippet",
)

#: The rank, spelled once: most distinct terms first, then newest. The keys
#: after ``ts`` only make the order of equal hits repeatable. Session, step
#: and surface don't name one hit: a step can hold several tool calls, and
#: each matching call and each matching result is a hit of its own, so the
#: tool name and the snippet finish the order. Two hits that still tie are
#: the same in every column.
_RANK = "terms_matched DESC, ts DESC, session_id, step_id, matched_in, tool_name, snippet"

#: One more row than asked for is fetched, so ``more`` costs no second query.
#: ``{where}`` is filled from the constant fragments below; every value is a
#: bound parameter.
_FIND_SQL = f"""
    SELECT {", ".join(HIT_COLUMNS)}
      FROM find_text(?, ?, ?, ?, ?, ?, ?)
     {{where}}
     ORDER BY {_RANK}
     LIMIT ?
"""  # noqa: S608  # nosec B608 - module constants only; every value is bound

#: Under ``--all-corpora`` each hit also names its corpus, looked up for the
#: returned hits only. The corpus is the last sort key: a session id two
#: corpora hold joins both.
_FIND_ALL_CORPORA_SQL = f"""
    SELECT f.*, c.corpus
      FROM ({{inner}}) f
      LEFT JOIN sessions c ON c.session_id = f.session_id
     ORDER BY {_RANK}, corpus
"""  # noqa: S608  # nosec B608 - module constants only; every value is bound

_WHERE_SOURCE = "source = ?"
_WHERE_KIND_IN = "list_contains(CAST(? AS VARCHAR[]), kind)"
#: A session with no main-chain step has no kind, and is not an audit.
_WHERE_KIND_NOT_IN = "(kind IS NULL OR NOT list_contains(CAST(? AS VARCHAR[]), kind))"


class FindInputError(ScopeError):
    """A flag value ``find`` can't use; the message says which and why."""


@dataclass(frozen=True, slots=True)
class FindRequest:
    """One search, every flag resolved to the value the statement binds."""

    terms: tuple[str, ...]
    match_any: bool
    as_regex: bool
    surfaces: tuple[str, ...]
    since: datetime | None
    until: datetime | None
    session: str | None
    source: str | None
    #: ``--kind`` as given: the only kinds a hit's session may have.
    only_kinds: tuple[str, ...] | None
    #: The kinds left out when neither ``--kind`` nor ``--session`` is given.
    #: A session with no kind (no main-chain step) is not one of them, so it
    #: stays.
    excluded_kinds: tuple[str, ...]
    k: int


def parse_terms(text: str) -> tuple[str, ...]:
    r"""Split a search string into terms: whitespace separates, double quotes make a phrase.

    ``docker "connect timeout"`` is two terms, the second a phrase. A quote
    with no partner runs to the end of the string, and ``\"`` is a literal
    double quote.
    """
    terms: list[str] = []
    current: list[str] = []
    in_phrase = False
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\" and text[index + 1 : index + 2] == '"':
            current.append('"')
            index += 2
            continue
        if char == '"':
            in_phrase = not in_phrase
        elif char.isspace() and not in_phrase:
            terms.append("".join(current))
            current = []
        else:
            current.append(char)
        index += 1
    terms.append("".join(current))
    return tuple(term for term in terms if term.strip())


def _choices(flag: str, value: str, allowed: Sequence[str]) -> tuple[str, ...]:
    """A comma-separated flag value as its distinct choices, in ``allowed`` order."""
    chosen = {part.strip() for part in value.split(",") if part.strip()}
    unknown = sorted(chosen - set(allowed))
    if unknown or not chosen:
        problem = f"{flag} takes one or more of {', '.join(allowed)} (got {value!r})"
        raise FindInputError(problem)
    return tuple(name for name in allowed if name in chosen)


def build_request(
    terms_text: str,
    *,
    any_term: bool,
    regex: bool,
    k: int,
    since: str | None,
    until: str | None,
    session: str | None,
    source: str | None,
    surfaces: str,
    kind: str | None,
    now: datetime,
) -> FindRequest:
    """Resolve the flags into a :class:`FindRequest`.

    Raises :class:`~atif_cli.scope.ScopeError` (:class:`FindInputError` for
    the flags only ``find`` has) on a value it can't use. The window and the
    kinds are parsed by :mod:`atif_cli.scope`, as for ``sessions`` and
    ``search``. The default kind rule leaves the automated audits out and the
    default window is 30 days; naming a session lifts both defaults.
    """
    from atif_duck.domain.find_text import AUDIT_KINDS, FIND_SURFACES

    terms = (terms_text,) if regex else parse_terms(terms_text)
    if not any(term.strip() for term in terms):
        problem = "no search terms"
        raise FindInputError(problem)
    if k < 1:
        problem = f"-k must be at least 1 (got {k})"
        raise FindInputError(problem)
    if source is not None and source not in {"user", "agent"}:
        problem = f"--source takes user or agent (got {source!r})"
        raise FindInputError(problem)
    chosen_surfaces = _choices("--in", surfaces, FIND_SURFACES)
    if source == "user":
        # Tool calls and their results belong to agent steps.
        asked = ",".join(chosen_surfaces)
        chosen_surfaces = tuple(name for name in chosen_surfaces if name == "message")
        if not chosen_surfaces:
            problem = (
                f"--source user with --in {asked} leaves nothing to search: tool arguments "
                "and results belong to agent steps, so a user step holds a message only"
            )
            raise FindInputError(problem)

    # A session named by id is the one the caller means to read, whatever its
    # kind; the audit rule is for a search that didn't choose its sessions.
    kinds = kind_scope(kind, default_excluded=() if session is not None else AUDIT_KINDS)

    # One session is small, so its whole history is the natural scope.
    since_text = since if since is not None else (None if session is not None else DEFAULT_SINCE)
    since_at, until_at = parse_window(since_text, until, now=now)
    return FindRequest(
        terms=tuple(terms),
        match_any=any_term,
        as_regex=regex,
        surfaces=chosen_surfaces,
        since=since_at,
        until=until_at,
        session=session,
        source=source,
        only_kinds=kinds.only,
        excluded_kinds=kinds.excluded,
        k=min(k, K_MAX),
    )


def check_pattern(con: Any, pattern: str) -> None:
    """Raise :class:`FindInputError` for a regular expression ``find_text`` can't search with.

    DuckDB compiles it (RE2 syntax, so the check is the engine's own), and a
    pattern that matches the empty string is refused: the macro returns
    nothing for one, which would read as "no hits".
    """
    import duckdb

    try:
        row = con.execute("SELECT regexp_matches('', ?, 'i')", [pattern]).fetchone()
    except duckdb.Error as exc:
        problem = f"--regex: {exc}"
        raise FindInputError(problem) from exc
    if row is not None and row[0]:
        problem = f"--regex: {pattern!r} matches the empty string, so it would match everywhere"
        raise FindInputError(problem)


def find_rows(
    con: Any, request: FindRequest, *, with_corpus: bool = False
) -> tuple[list[str], list[tuple[Any, ...]], bool]:
    """Run one search on a registered connection: ``(columns, rows, more)``.

    ``rows`` holds at most ``request.k`` hits in rank order, and ``more`` says
    whether the cap cut any off. Separate from the command so a test can
    search a connection it built itself.
    """
    params: list[object] = [
        list(request.terms),
        request.match_any,
        request.as_regex,
        list(request.surfaces),
        request.since,
        request.until,
        request.session,
    ]
    conditions: list[str] = []
    if request.source is not None:
        conditions.append(_WHERE_SOURCE)
        params.append(request.source)
    if request.only_kinds is not None:
        conditions.append(_WHERE_KIND_IN)
        params.append(list(request.only_kinds))
    if request.excluded_kinds:
        conditions.append(_WHERE_KIND_NOT_IN)
        params.append(list(request.excluded_kinds))
    params.append(request.k + 1)
    sql = _FIND_SQL.format(where=f"WHERE {' AND '.join(conditions)}" if conditions else "")
    if with_corpus:
        sql = _FIND_ALL_CORPORA_SQL.format(inner=sql)
    cursor = con.execute(sql, params)
    columns = [d[0] for d in cursor.description or ()]
    rows = cursor.fetchall()
    return columns, rows[: request.k], len(rows) > request.k


def _kinds_searched(request: FindRequest) -> list[str] | str | None:
    """``query.kinds`` of the JSON output: what the search read, by session kind.

    The list ``--kind`` named; ``"all"`` when no kind was left out; ``None``
    when the default rule left out ``excluded_kinds``, which then says which.
    Not a list in that case, because a session with no kind is searched too.
    """
    if request.only_kinds is not None:
        return list(request.only_kinds)
    return None if request.excluded_kinds else ALL


def _utc_text(moment: datetime | None) -> str | None:
    """A naive UTC instant as ISO 8601 with its ``Z``, or ``None``."""
    return None if moment is None else moment.isoformat(timespec="seconds") + "Z"


def _hits(
    columns: Sequence[str], rows: Sequence[Sequence[Any]], corpus: str | None
) -> list[dict[str, Any]]:
    """Rows as hit objects: the columns, ``ts`` as text, and the step reference.

    ``ts`` and ``ref`` are written by the functions ``read`` and ``search``
    use, so a hit's reference is one ``atif-sql read`` opens and its
    timestamp reads the same in all three.
    """
    hits: list[dict[str, Any]] = []
    for row in rows:
        hit = dict(zip(columns, row, strict=True))
        hit_corpus = hit.get("corpus", corpus)
        hit["ts"] = format_ts(hit["ts"])
        hit["ref"] = (
            None
            if hit_corpus is None
            else format_ref(str(hit_corpus), str(hit["session_id"]), hit["step_id"], hit["step_id"])
        )
        hits.append(hit)
    return hits


def _print_hits(
    hits: Sequence[dict[str, Any]], *, more: bool, k: int, excluded_kinds: Sequence[str]
) -> None:
    """The TTY layout: two lines a hit, where and when above the snippet.

    The last line counts the hits and names what the search left out: hits
    past the cap, and the session kinds the default rule skipped.
    """
    lines: list[str] = []
    for hit in hits:
        tool = f" ({hit['tool_name']})" if hit["tool_name"] else ""
        kind = hit["kind"] or "no kind"
        lines.append(
            f"{hit['ts']}  {hit['matched_in']}{tool}  {hit['source']}  {kind}  "
            f"terms {hit['terms_matched']}  {hit['ref']}"
        )
        lines.append(f"    {hit['snippet']}")
    notes = [f"{len(hits)} hit{'s' if len(hits) != 1 else ''}"]
    if more:
        notes.append(
            f"more matched: raise -k (the most is {K_MAX}, this run used {k}), "
            "add a term, or narrow --since / --until"
        )
    if excluded_kinds:
        notes.append(f"{', '.join(excluded_kinds)} sessions left out: --kind all searches them too")
    lines.append(f"({'; '.join(notes)})")
    sys.stdout.write("\n".join(lines) + "\n")


def find(
    terms: str,
    /,
    *,
    any_term: Annotated[bool, cyclopts.Parameter(name="--any", negative=())] = False,
    regex: Annotated[bool, cyclopts.Parameter(negative=())] = False,
    k: Annotated[int, cyclopts.Parameter(name=["-k", "--k"])] = K_DEFAULT,
    since: str | None = None,
    until: str | None = None,
    session: Annotated[str | None, cyclopts.Parameter(name=["--session", "--session-id"])] = None,
    source: str | None = None,
    surfaces: Annotated[str, cyclopts.Parameter(name="--in")] = DEFAULT_SURFACES,
    kind: str | None = None,
    agent: str | None = None,
    corpus_root: Path | None = None,
    all_corpora: bool = False,
    lake: Annotated[bool, cyclopts.Parameter(negative="--no-lake")] = True,
    fmt: Annotated[OutputFormat, cyclopts.Parameter(name="--format")] = OutputFormat.AUTO,
) -> None:
    """Find steps by the words in them: messages, tool arguments, and tool results.

    Exact keyword search: use it for an identifier, a path or an error string,
    and when you need every occurrence. ``search`` is the ranked finder, for a
    topic in your own words. ``find`` reads what was said (step messages), what
    was run (tool call arguments) and what came back (whole tool results), so a
    command, a file path or an error string is found wherever it sits. It makes
    no model call and costs nothing.

    ## Terms

    ``TERMS`` is one string. Whitespace separates terms and double quotes make a
    phrase: ``'docker "connect timeout"'`` is two terms. Matching ignores case,
    and whitespace inside a phrase matches any whitespace, so a phrase is found
    across a line break. A hit must hold every term; ``--any`` takes a hit that
    holds at least one. ``--regex`` reads the whole string as one regular
    expression (RE2 syntax, case-insensitive; ``--any`` has nothing to choose
    between then).

    ## Scope

    The search is a scan with no index, so it is bounded unless you widen it.
    Without ``--since`` it looks back 30 days. Without ``--kind`` it leaves out
    ``turn_audit`` sessions: an audit session is an automated review of another
    session's turn and quotes it, so words from real work come back once per
    audit of that work. ``--session`` lifts both defaults for the session it
    names. ``--agent``, ``--corpus-root``, ``--all-corpora`` and ``--no-lake``
    pick what is read, as they do for ``query``. Without a lake the per-session
    files are parsed on every run, which is slow on a large corpus.

    ## Output

    Ranked by how many distinct terms a hit holds, then newest first. There is
    no relevance model: the order says only that. Hits that tie on both come in
    ``session_id``, ``step_id``, ``matched_in``, ``tool_name`` and ``snippet``
    order, so the same search over the same data lists them the same way every
    time. Each hit carries ``session_id``, ``step_id``, ``ts`` (UTC),
    ``source``, ``matched_in`` (message, arguments or results), ``tool_name``
    (for arguments), ``terms_matched``, ``kind``, ``snippet`` (the first match
    between ``>>>`` and ``<<<`` with about 90 characters on each side, line
    breaks as spaces) and ``ref``, the step reference
    ``atif://<corpus>/<session>#<step>-<step>``, which ``atif-sql read`` takes
    in place of a session id to show the steps around the hit.

    JSON is one object: ``query`` (the search as it ran), ``ranking``, ``more``
    (true when the cap cut hits off) and ``hits``. In ``query``, ``kinds`` is
    the list ``--kind`` named, ``"all"`` when every kind was searched, or null
    when the default rule left out the kinds listed under ``excluded_kinds``. On
    a terminal the last line counts the hits and names what was left out. CSV is
    the hit rows, and when hits were cut off it ends with the record ``#
    truncated: more_hits=true k=<k>`` (the same note goes to stderr).

    The same search is the ``find_text`` table macro for ``atif-sql query`` (see
    ``atif-sql examples``).

    ## Exit codes

    - 0: success; no hits is success
    - 64 ``invalid_input``: no terms, an unknown ``--in``, ``--kind`` or
      ``--source`` value, ``--source user`` with an ``--in`` that has no
      message, a ``--since`` or ``--until`` it can't read, a regular expression
      that is invalid or matches the empty string, or ``--all-corpora`` with
      ``--no-lake``
    - 64 ``ambiguous_session``: the ``--session`` prefix starts more than one
      session id
    - 65 ``session_not_found``: no session id starts with ``--session``
    - 70 ``runtime_error``: a DuckDB error
    - 77 ``root_refused``: running as uid 0 without ``ATIF_SQL_ALLOW_ROOT=1``
    - 78 ``lake_unavailable``: ``--all-corpora`` without a usable lake

    Parameters
    ----------
    terms
        The words to look for, as one argument: terms separated by whitespace,
        with double quotes around a phrase.
    any_term
        Take a hit that holds at least one term, in place of every term.
    regex
        Read ``TERMS`` as one regular expression (RE2 syntax, case-insensitive).
    k
        The most hits to return, at most 100.
    since
        Only steps at or after this time: a span back from now (90m, 12h, 30d,
        2w), an ISO 8601 date or timestamp (UTC unless it carries an offset; a
        bare date is its midnight), or ``all``. Default: ``30d``, or all of a
        session when ``--session`` is given.
    until
        Only steps before this time, in the same forms. The bound itself is
        excluded.
    session
        Only this session: its id, or a prefix of it that no other session
        shares, as for ``read``.
    source
        ``user`` or ``agent``: whose step it is. Tool calls and results belong
        to agent steps, so ``user`` searches messages only and is refused with
        an ``--in`` that names no message.
    surfaces
        Where to look, separated by commas: ``message``, ``arguments``,
        ``results``.
    kind
        Only sessions of these kinds, separated by commas (``interactive``,
        ``one_shot_job``, ``turn_audit``), or ``all``. Default: every kind
        except ``turn_audit``, or every kind when ``--session`` is given.
    agent
        Which agent's corpus to read: ``claude-code`` or ``codex``. Default:
        ``ATIF_SQL_AGENT``, else ``claude-code``.
    corpus_root
        The corpus directory to read, in place of the one ``--agent`` selects.
    all_corpora
        Search every corpus the lake holds, in place of one; each hit names its
        ``corpus``. It needs the lake: exit 78 without a usable one, and 64
        together with ``--no-lake``.
    lake
        Read from the lake when it holds the corpus (the default). ``--no-lake``
        reads the per-session files, which is slow on a large corpus.
    fmt
        ``auto`` is a table on a terminal and JSON on a pipe.
    """
    import duckdb

    from atif_cli.app import fail_if_sessions_refused, registered_connection
    from atif_cli.duck_errors import classify_duckdb_error

    def refuse(problem: ScopeError) -> SystemExit:
        err = ClassifiedError(
            kind="invalid_input",
            exit_code=EXIT_CODES["invalid_input"],
            message=str(problem),
            hint="atif-sql find --help lists every flag and the forms it takes",
        )
        emit_error(err, fmt)
        return SystemExit(err.exit_code)

    try:
        request = build_request(
            terms,
            any_term=any_term,
            regex=regex,
            k=k,
            since=since,
            until=until,
            session=session,
            source=source,
            surfaces=surfaces,
            kind=kind,
            now=_utc_now(),
        )
    except ScopeError as problem:
        raise refuse(problem) from problem

    with registered_connection(
        "find",
        agent=agent,
        corpus_root=corpus_root,
        all_corpora=all_corpora,
        lake=lake,
        fmt=fmt,
        session=request.session,
    ) as registered:
        try:
            if request.session is not None:
                # A prefix is resolved the way `read` resolves one.
                session_id, *_ = resolve_session(registered.con, request.session)
                request = replace(request, session=session_id)
            if request.as_regex:
                check_pattern(registered.con, request.terms[0])
            columns, rows, more = find_rows(registered.con, request, with_corpus=all_corpora)
        except SessionLookupError as miss:
            err = ClassifiedError(
                kind=miss.kind,
                exit_code=EXIT_CODES[miss.kind],
                message=miss.message,
                hint=miss.hint,
            )
            emit_error(err, fmt)
            raise SystemExit(err.exit_code) from miss
        except ScopeError as problem:
            raise refuse(problem) from problem
        except duckdb.Error as exc:
            err = classify_duckdb_error(exc)
            emit_error(err, fmt)
            raise SystemExit(err.exit_code) from exc
        hits = _hits(columns, rows, registered.corpus)

    resolved = resolve_format(fmt)
    if resolved is OutputFormat.TABLE:
        _print_hits(hits, more=more, k=request.k, excluded_kinds=request.excluded_kinds)
        fail_if_sessions_refused("find", registered.refused_session_ids, fmt)
        return
    if resolved is OutputFormat.CSV:
        keys = [*columns, "ref"]
        emit_rows(keys, [[hit[key] for key in keys] for hit in hits], fmt)
        if more:
            # A reader of stdout alone has to see the cut, so it is a record
            # of the CSV, written as `query` writes its own.
            csv.writer(sys.stdout).writerow([f"# truncated: more_hits=true k={request.k}"])
            sys.stderr.write(f"find: more than {request.k} hits matched; these are the first\n")
        fail_if_sessions_refused("find", registered.refused_session_ids, fmt)
        return
    emit_json(
        {
            "query": {
                "terms": list(request.terms),
                "match": "regex" if request.as_regex else ("any" if request.match_any else "all"),
                "in": list(request.surfaces),
                "since": _utc_text(request.since),
                "until": _utc_text(request.until),
                "session": request.session,
                "source": request.source,
                "kinds": _kinds_searched(request),
                "excluded_kinds": list(request.excluded_kinds),
                "k": request.k,
            },
            "ranking": "terms_matched descending, then newest first",
            "more": more,
            "hits": hits,
        },
        fmt,
    )
    fail_if_sessions_refused("find", registered.refused_session_ids, fmt)


__all__ = [
    "DEFAULT_SINCE",
    "DEFAULT_SURFACES",
    "HIT_COLUMNS",
    "K_DEFAULT",
    "K_MAX",
    "FindInputError",
    "FindRequest",
    "build_request",
    "check_pattern",
    "find",
    "find_rows",
    "parse_terms",
]

# SPDX-License-Identifier: Apache-2.0

"""``atif-sql sessions``: one line per session, newest first, a page at a time.

The listing an agent starts from when it knows roughly when something
happened and not which session held it: id, start time, kind, step count,
cost, the first thing a human typed, and the opening sentence of the
session's story when the narrate stage has written one.

Two statements, in this order, because of where the cost is:

1. The page: ids only, from ``sessions``, filtered and ordered, ``LIMIT``
   one more than the page so the reply knows whether another page exists.
   A kind filter has to classify every session before the limit can apply,
   so it reads every main-chain step's text; the default rule (the automated
   audits left out) is one, and ``--kind all`` skips it.
2. The lines: ``session_briefs`` over exactly those ids (atif-duck's macro,
   which pushes the id list into each scan), joined to ``session_stories``
   when that view is bound. The story view resolves its step range through
   one pass over every step's id columns, whatever a query selects from it,
   so on a narrated corpus this statement scans those two columns of
   ``steps`` for every session, not for the page alone.

Paging is by keyset, not offset: the cursor is the sort key of the last line
shown, so a session materialized between two calls can't shift a page.

Lean at import: cyclopts, the output helpers and the stdlib. DuckDB and the
catalog load inside the command body.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, NoReturn

import cyclopts

from atif_cli.errors import EXIT_CODES, ClassifiedError
from atif_cli.output import OutputFormat, emit_error, emit_json, emit_rows, resolve_format
from atif_cli.read import format_ref
from atif_cli.scope import KindScope, ScopeError, kind_scope, parse_window, utc_now as _utc_now

#: Lines per page unless ``--limit`` says otherwise.
DEFAULT_LIMIT = 50

#: Largest ``--limit``. A page is meant to be read whole by an agent; past
#: this the caller pages with the cursor.
MAX_LIMIT = 500

#: Longest ``story`` cell, in characters. The first sentence of a story is
#: usually far shorter; this bounds one that never ends a sentence.
STORY_CHARS = 240

#: Sort position of a session with no step timestamp: after every dated one.
_UNDATED = "TIMESTAMP '1970-01-01 00:00:00'"

#: The page's sort key, newest first. ``session_id`` and ``corpus`` break
#: ties, so the order is total and a cursor names exactly one position.
_SORT_KEY = f"(coalesce(s.started_at, {_UNDATED}), s.session_id, s.corpus)"

#: Filter clauses, each over bound parameters only.
_SINCE_CLAUSE = "s.started_at >= ?::TIMESTAMP"
_UNTIL_CLAUSE = "s.started_at < ?::TIMESTAMP"
_CWD_CLAUSE = "contains(s.cwd, ?::VARCHAR)"
_CURSOR_CLAUSE = f"{_SORT_KEY} < (?::TIMESTAMP, ?::VARCHAR, ?::VARCHAR)"
_KIND_JOIN = "LEFT JOIN session_outcomes o ON o.session_id = s.session_id"
_KIND_ONLY_CLAUSE = "list_contains(?::VARCHAR[], o.kind)"
#: A session with no main-chain step has no kind, and is not an audit.
_KIND_EXCLUDED_CLAUSE = "(o.kind IS NULL OR NOT list_contains(?::VARCHAR[], o.kind))"

#: The lines of one page. ``{story}`` and ``{story_join}`` are the two
#: constants below, chosen by whether ``session_stories`` is bound.
_LINES_SQL = """
    SELECT b.session_id, b.corpus, b.started_at, b.kind, b.step_count,
           b.total_cost_usd, b.cwd, b.first_ask, {story} AS story
      FROM session_briefs(?::VARCHAR[]) b
      {story_join}
"""
_STORY_COLUMN = "st.story"
_NO_STORY_COLUMN = "CAST(NULL AS VARCHAR)"
_STORY_JOIN = """LEFT JOIN (
          SELECT session_id, story FROM session_stories
           WHERE list_contains(?::VARCHAR[], session_id)
      ) st ON st.session_id = b.session_id"""

_STORIES_BOUND_SQL = (
    "SELECT count(*) FROM duckdb_views() WHERE NOT internal AND view_name = 'session_stories'"
)

#: Where a story's first sentence ends: closing punctuation, then whitespace,
#: then something a sentence starts with. "v1.2 of" and "e.g. this" don't match.
_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(\[])")


def _invalid(message: str, hint: str, fmt: OutputFormat) -> NoReturn:
    err = ClassifiedError(
        kind="invalid_input", exit_code=EXIT_CODES["invalid_input"], message=message, hint=hint
    )
    emit_error(err, fmt)
    raise SystemExit(err.exit_code)


def encode_cursor(sort_ts: datetime, session_id: str, corpus: str) -> str:
    """The page position after one line, as URL-safe text with no padding."""
    payload = json.dumps([sort_ts.isoformat(), session_id, corpus], separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, str, str]:
    """Inverse of :func:`encode_cursor`; ``ValueError`` on anything it didn't write."""
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode()))
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(str(exc)) from exc
    if (
        not isinstance(payload, list)
        or len(payload) != 3  # noqa: PLR2004 - the three parts of the sort key
        or not all(isinstance(part, str) for part in payload)
    ):
        msg = "not a sessions cursor"
        raise ValueError(msg)
    return datetime.fromisoformat(str(payload[0])), str(payload[1]), str(payload[2])


def one_line(text: str | None, limit: int) -> str | None:
    """``text`` with whitespace runs collapsed, cut to ``limit`` characters with an ellipsis."""
    if text is None:
        return None
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def first_sentence(story: str | None) -> str | None:
    """The opening sentence of a story, on one line, at most :data:`STORY_CHARS` long."""
    flat = one_line(story, limit=10**9)
    if not flat:
        return None
    return one_line(_SENTENCE_BREAK.split(flat, maxsplit=1)[0], STORY_CHARS)


def session_ref(corpus: str | None, session_id: str, step_count: int | None) -> str | None:
    """The step reference of a whole session: ``atif://<corpus>/<session>#1-<steps>``.

    Step ids count from 1 with no gaps, so the range ``1-<step_count>`` is
    every step. ``None`` for a session with no steps or no corpus name.
    Written by :func:`atif_cli.read.format_ref`, so ``atif-sql read`` opens it.
    """
    if not corpus or not step_count:
        return None
    return format_ref(corpus, session_id, 1, step_count)


def _page_sql(
    *, since: bool, until: bool, cwd: bool, cursor: bool, only_kinds: bool, excluded_kinds: bool
) -> str:
    """The id page for the filters in play. Every piece is a module constant."""
    clauses = [
        clause
        for clause, present in (
            (_SINCE_CLAUSE, since),
            (_UNTIL_CLAUSE, until),
            (_CWD_CLAUSE, cwd),
            (_KIND_ONLY_CLAUSE, only_kinds),
            (_KIND_EXCLUDED_CLAUSE, excluded_kinds),
            (_CURSOR_CLAUSE, cursor),
        )
        if present
    ]
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return (
        f"SELECT s.session_id, s.corpus, coalesce(s.started_at, {_UNDATED}) AS sort_ts "  # noqa: S608  # nosec B608 - module constants only; every value is bound
        f"FROM sessions s {_KIND_JOIN if only_kinds or excluded_kinds else ''} {where} "
        f"ORDER BY {_SORT_KEY} DESC LIMIT ?"
    )


def list_sessions(
    con: Any,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    kinds: KindScope | None = None,
    cwd: str | None = None,
    limit: int = DEFAULT_LIMIT,
    after: tuple[datetime, str, str] | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """One page of session lines on a registered connection, and the next cursor.

    ``until`` is exclusive. ``kinds`` is the kind filter
    (:func:`atif_cli.scope.kind_scope`); ``None`` lists every kind. ``after``
    is a decoded cursor. The second value is ``None`` on the last page.
    Separate from the command so it runs on any connection
    ``atif_duck.register`` has prepared.
    """
    kinds = kinds or KindScope()
    params: list[object] = [
        value
        for value in (
            since,
            until,
            cwd,
            list(kinds.only) if kinds.only is not None else None,
            list(kinds.excluded) if kinds.excluded else None,
        )
        if value is not None
    ]
    if after is not None:
        params.extend(after)
    params.append(limit + 1)
    page = con.execute(
        _page_sql(
            since=since is not None,
            until=until is not None,
            cwd=cwd is not None,
            cursor=after is not None,
            only_kinds=kinds.only is not None,
            excluded_kinds=bool(kinds.excluded),
        ),
        params,
    ).fetchall()
    more = len(page) > limit
    page = page[:limit]
    if not page:
        return [], None

    ids = list(dict.fromkeys(str(row[0]) for row in page))
    stories_bound = bool(con.execute(_STORIES_BOUND_SQL).fetchone()[0])
    cursor = con.execute(
        _LINES_SQL.format(
            story=_STORY_COLUMN if stories_bound else _NO_STORY_COLUMN,
            story_join=_STORY_JOIN if stories_bound else "",
        ),
        [ids, ids] if stories_bound else [ids],
    )
    columns = [d[0] for d in cursor.description]
    by_key = {
        (line["corpus"], line["session_id"]): line
        for line in (dict(zip(columns, row, strict=True)) for row in cursor.fetchall())
    }

    lines: list[dict[str, Any]] = []
    for session_id, corpus, _sort_ts in page:
        line = by_key.get((corpus, session_id))
        if line is None:
            continue
        line["story"] = first_sentence(line["story"])
        line["ref"] = session_ref(corpus, session_id, line["step_count"])
        lines.append(line)
    last = page[-1]
    return lines, encode_cursor(last[2], str(last[0]), str(last[1])) if more else None


def _emit_table(lines: list[dict[str, Any]], next_cursor: str | None) -> None:
    columns = ["started_at", "kind", "steps", "cost_usd", "session_id", "first_ask", "story"]
    rows = [
        (
            line["started_at"],
            line["kind"],
            line["step_count"],
            None if line["total_cost_usd"] is None else f"{line['total_cost_usd']:.4f}",
            line["session_id"],
            line["first_ask"],
            line["story"],
        )
        for line in lines
    ]
    emit_rows(columns, rows, OutputFormat.TABLE)
    if next_cursor is not None:
        sys.stdout.write(f"more: repeat with --cursor {next_cursor}\n")


def sessions(
    *,
    since: str | None = None,
    until: str | None = None,
    kind: str | None = None,
    cwd: str | None = None,
    limit: int = DEFAULT_LIMIT,
    cursor: str | None = None,
    agent: str | None = None,
    corpus_root: Path | None = None,
    all_corpora: bool = False,
    lake: Annotated[bool, cyclopts.Parameter(negative="--no-lake")] = True,
    fmt: Annotated[OutputFormat, cyclopts.Parameter(name="--format")] = OutputFormat.AUTO,
) -> None:
    """List sessions, newest first, one line each, a page at a time.

    Each line: the session id, when it started, its kind (``interactive``,
    ``one_shot_job`` or ``turn_audit``, from ``session_outcomes``), its step
    count, its estimated cost (empty when a step's model has no price), the
    first thing a human typed in it cut to 160 characters, and the first
    sentence of its story when ``atif-sql analyze --narrate`` has written one.
    It reads the lake when it holds the corpus, as ``query`` does. It makes no
    model call and costs nothing.

    Without ``--since``, the listing pages back from the newest session through
    every session the corpus holds. Without ``--kind``, it leaves out
    ``turn_audit`` sessions, the automated reviews of other sessions' turns, as
    ``find`` does. Where stories exist, every listing also makes one pass over
    the step ids to read them.

    ## Output

    On a terminal: a table, then ``more: repeat with --cursor <cursor>`` when
    another page exists. On a pipe or with ``--format json``: ``{"sessions":
    [{session_id, corpus, started_at, kind, step_count, total_cost_usd, cwd,
    first_ask, story, ref}, ...], "count", "limit", "next_cursor", "filters"}``.
    ``next_cursor`` is null on the last page. ``filters`` is the listing as it
    ran: ``since``, ``until``, ``kind`` (the kinds asked for, or null),
    ``excluded_kinds`` (the kinds the default rule left out) and ``cwd``.
    ``ref`` is the session's step reference,
    ``atif://<corpus>/<session>#1-<steps>``, which ``atif-sql read`` takes in
    place of a session id.

    ## Examples

    ```sh
    atif-sql sessions --since 7d
    atif-sql sessions --since 2026-03-01 --until 2026-03-08
    atif-sql sessions --kind interactive --limit 20 --format json
    atif-sql sessions --cwd /work/api --cursor <next_cursor>
    ```

    ## Exit codes

    - 0: success; an empty page is success
    - 64 ``invalid_input``: a malformed flag value, or ``--all-corpora`` with
      ``--no-lake``
    - 70 ``runtime_error``: a DuckDB error
    - 77 ``root_refused``: running as uid 0 without ``ATIF_SQL_ALLOW_ROOT=1``
    - 78 ``lake_unavailable``: ``--all-corpora`` without a usable lake

    Parameters
    ----------
    since
        Only sessions that started at or after this time: a span back from now
        (90m, 12h, 30d, 2w), an ISO 8601 date (``2026-03-01``, its midnight) or
        timestamp, or ``all``. No offset means UTC.
    until
        Only sessions that started before this time, in the same forms. The
        bound itself is excluded, so a week is ``--since 2026-03-01 --until
        2026-03-08``.
    kind
        Keep one kind, or several separated by commas, or ``all``. Default:
        every kind except ``turn_audit``. A kind filter, the default included,
        classifies every session before it can cut the page, so it reads every
        main-chain step's text, which takes seconds on a large corpus; ``--kind
        all`` skips that.
    cwd
        Keep sessions whose working directory contains this text.
    limit
        Lines per page, from 1 to 500.
    cursor
        Continue after the last line of an earlier page: the ``next_cursor``
        that page printed. Pass the same filters.
    agent
        Which agent's corpus to read: ``claude-code`` or ``codex``. Default:
        ``ATIF_SQL_AGENT``, else ``claude-code``.
    corpus_root
        The corpus directory to read, in place of the one ``--agent`` selects.
    all_corpora
        List the sessions of every corpus the lake holds, in place of one; each
        line names its ``corpus``. It needs the lake: exit 78 without a usable
        one, and 64 together with ``--no-lake``.
    lake
        Read from the lake when it holds the corpus (the default). ``--no-lake``
        reads the per-session files, which is slow on a large corpus.
    fmt
        ``auto`` is a table on a terminal and JSON on a pipe.
    """
    from atif_duck.domain.authorship import AUDIT_KINDS

    try:
        since_ts, until_ts = parse_window(since, until, now=_utc_now())
        kinds = kind_scope(kind, default_excluded=AUDIT_KINDS)
    except ScopeError as problem:
        _invalid(str(problem), "atif-sql sessions --help lists every flag and its forms", fmt)
    if not 1 <= limit <= MAX_LIMIT:
        _invalid(
            f"--limit must be between 1 and {MAX_LIMIT}, not {limit}",
            "page through a longer listing with --cursor",
            fmt,
        )
    try:
        after = decode_cursor(cursor) if cursor is not None else None
    except ValueError:
        _invalid(
            "--cursor is not a cursor this command printed",
            "pass the next_cursor of the previous page unchanged",
            fmt,
        )

    import duckdb

    from atif_cli.app import fail_if_sessions_refused, registered_connection
    from atif_cli.duck_errors import classify_duckdb_error

    with registered_connection(
        "sessions",
        agent=agent,
        corpus_root=corpus_root,
        all_corpora=all_corpora,
        lake=lake,
        fmt=fmt,
    ) as catalog:
        try:
            lines, next_cursor = list_sessions(
                catalog.con,
                since=since_ts,
                until=until_ts,
                kinds=kinds,
                cwd=cwd,
                limit=limit,
                after=after,
            )
        except duckdb.Error as exc:
            err = classify_duckdb_error(exc)
            emit_error(err, fmt)
            raise SystemExit(err.exit_code) from exc

    if resolve_format(fmt) is OutputFormat.TABLE:
        _emit_table(lines, next_cursor)
        fail_if_sessions_refused("sessions", catalog.refused_session_ids, fmt)
        return
    emit_json(
        {
            "sessions": lines,
            "count": len(lines),
            "limit": limit,
            "next_cursor": next_cursor,
            "filters": {
                "since": since_ts.isoformat() if since_ts is not None else None,
                "until": until_ts.isoformat() if until_ts is not None else None,
                "kind": list(kinds.only) if kinds.only is not None else None,
                "excluded_kinds": list(kinds.excluded),
                "cwd": cwd,
            },
        },
        fmt,
    )
    fail_if_sessions_refused("sessions", catalog.refused_session_ids, fmt)


__all__ = [
    "DEFAULT_LIMIT",
    "MAX_LIMIT",
    "decode_cursor",
    "encode_cursor",
    "first_sentence",
    "list_sessions",
    "one_line",
    "session_ref",
    "sessions",
]

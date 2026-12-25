# SPDX-License-Identifier: Apache-2.0

"""``atif-sql describe <view>``: what one view holds, with two rows to look at.

``schema`` answers from the static catalog and never opens the corpus, so it
can say which columns a view has and not what is in them. This command opens
the corpus for one view and reports its columns and types as bound, how many
rows it has, the span of its first timestamp column, and two sample rows with
every long cell clipped by the helper ``query --max-cell-chars`` uses, which
is usually enough to write the next query without a trial ``SELECT *``.

The name is checked against the catalog before anything is opened: only a
catalog view name ever reaches a statement, and a miss costs no DuckDB start.

Lean at import: cyclopts, the output helpers and the stdlib.
"""

from __future__ import annotations

import difflib
import json
import sys
from pathlib import Path
from typing import Annotated, Any, NoReturn

import cyclopts

from atif_cli.errors import EMBED_HINT, EXIT_CODES, ClassifiedError
from atif_cli.output import OutputFormat, clip_cell, emit_error, emit_json, resolve_format

#: Sample rows shown.
SAMPLE_ROWS = 2

#: Longest sample cell, in characters. A longer one keeps its start and its
#: end around ``...[N chars clipped]...`` (:func:`atif_cli.output.clip_cell`),
#: and the reply counts how many were clipped.
SAMPLE_CELL_CHARS = 200

#: How many near names an unknown view's error offers.
_NEAREST = 3

#: What each ``requires`` value needs before its views bind.
_REQUIRES_HINT: dict[str, str] = {
    "analytics": "it binds once `atif-sql analyze --no-dry-run` has written its parquet "
    "(the narration views need --narrate, the review views --review); that run calls paid "
    "models on the model host ATIF_SQL_LLM_HOST names (Amazon Bedrock unless it is set), and a "
    "bare `atif-sql analyze` previews it at no cost",
    "vss": f"it needs the embeddings store: {EMBED_HINT}",
    "core": "is the corpus materialized? run `atif-sql materialize`",
    "text": "it needs the text index: run `atif-sql materialize` over a lake "
    "(`atif-sql lake rebuild` creates one); neither calls a model",
    "text+vss": "it needs the text index (`atif-sql materialize` over a lake keeps it, and "
    f"calls no model) and the embeddings store: {EMBED_HINT}",
}


def _catalog_error(message: str, hint: str, fmt: OutputFormat) -> NoReturn:
    err = ClassifiedError(
        kind="catalog_error", exit_code=EXIT_CODES["catalog_error"], message=message, hint=hint
    )
    emit_error(err, fmt)
    raise SystemExit(err.exit_code)


def nearest_names(name: str, known: list[str]) -> list[str]:
    """Up to three catalog names close to ``name``, best first.

    Spelling distance first, then names that contain the word typed, so
    ``stories`` finds ``session_stories`` and ``subagent_stories``.
    """
    lowered = name.lower()
    close = difflib.get_close_matches(lowered, known, n=_NEAREST, cutoff=0.6)
    containing = [k for k in known if lowered and lowered in k and k not in close]
    return (close + containing)[:_NEAREST]


def describe_view(con: Any, view: str) -> dict[str, Any]:
    """Columns, row count, time range and sample rows of one catalog view.

    ``view`` must be a catalog view name: it is spliced into the statements
    below, which is safe for a name out of the static catalog and for
    nothing else. Raises ``duckdb.CatalogException`` when the view isn't
    bound on this connection.
    """
    described = con.execute(f"DESCRIBE {view}").fetchall()
    columns = [(str(row[0]), str(row[1])) for row in described]
    time_column = next((name for name, typ in columns if typ.startswith("TIMESTAMP")), None)
    if time_column is None:
        counted = con.execute(f"SELECT count(*) FROM {view}").fetchone()  # noqa: S608  # nosec B608 - a catalog view name
        time_range = None
    else:
        quoted = '"' + time_column.replace('"', '""') + '"'
        counted = con.execute(
            f"SELECT count(*), min({quoted}), max({quoted}) FROM {view}"  # noqa: S608  # nosec B608 - a catalog view name and a column DESCRIBE named
        ).fetchone()
        time_range = {"column": time_column, "min": counted[1], "max": counted[2]}

    cursor = con.execute(f"SELECT * FROM {view} LIMIT {SAMPLE_ROWS}")  # noqa: S608  # nosec B608 - a catalog view name and a module constant
    names = [d[0] for d in cursor.description]
    samples: list[dict[str, Any]] = []
    clipped_cells = 0
    for row in cursor.fetchall():
        sample: dict[str, Any] = {}
        for name, value in zip(names, row, strict=True):
            sample[name], omitted = clip_cell(value, SAMPLE_CELL_CHARS)
            clipped_cells += omitted > 0
        samples.append(sample)

    return {
        "columns": [{"column": name, "type": typ} for name, typ in columns],
        "row_count": int(counted[0]),
        "time_range": time_range,
        "samples": samples,
        "sample_cell_chars": SAMPLE_CELL_CHARS,
        "clipped_cells": clipped_cells,
    }


def _emit_table(report: dict[str, Any]) -> None:
    span = report["time_range"]
    when = f"   {span['column']}: {span['min']} .. {span['max']}" if span else ""
    lines = [
        f"{report['view']} (requires: {report['requires']})",
        f"  {report['description']}",
        "",
        f"rows: {report['row_count']}{when}",
        "",
        f"columns ({len(report['columns'])})",
        *(f"  {column['column']:<28} {column['type']}" for column in report["columns"]),
        "",
        (
            f"sample rows ({len(report['samples'])}, cells clipped to "
            f"{report['sample_cell_chars']} characters, {report['clipped_cells']} clipped)"
        ),
    ]
    for index, sample in enumerate(report["samples"], start=1):
        lines.append(f"[{index}]")
        for name, value in sample.items():
            if value is None:
                shown = "∅"
            elif isinstance(value, list | dict):
                shown = json.dumps(value, default=str, ensure_ascii=False)
            else:
                shown = str(value).replace("\n", "\\n")
            lines.append(f"  {name:<28} {shown}")
    sys.stdout.write("\n".join(lines) + "\n")


def describe(
    view: str,
    /,
    *,
    agent: str | None = None,
    corpus_root: Path | None = None,
    all_corpora: bool = False,
    lake: Annotated[bool, cyclopts.Parameter(negative="--no-lake")] = True,
    fmt: Annotated[OutputFormat, cyclopts.Parameter(name="--format")] = OutputFormat.AUTO,
) -> None:
    """Describe one view: columns and types, row count, time range, two sample rows.

    The look at real data that ``schema`` can't give. Columns and types come
    from the bound view (``DESCRIBE``), the row count from ``count(*)``, the
    time range from the view's first timestamp column when it has one, and the
    samples from ``LIMIT 2`` with every cell clipped to 200 characters: a longer
    one keeps its start and its end around ``...[N chars clipped]...``, and a
    clipped list or struct becomes that text. The samples are the first two rows
    the scan yields, in no particular order. It makes no model call and costs
    nothing. A view computed from every step (``session_outcomes``, the story
    views) takes as long to count as to query.

    ## Output

    On a terminal: a short report. On a pipe or with ``--format json``:
    ``{"view", "requires", "description", "columns": [{column, type}],
    "row_count", "time_range": {column, min, max} or null, "samples": [{column:
    value}], "sample_cell_chars", "clipped_cells"}``.

    ## Examples

    ```sh
    atif-sql describe steps
    atif-sql describe tool_calls --format json
    ```

    ## Exit codes

    - 0: success
    - 64 ``invalid_input``: ``--all-corpora`` with ``--no-lake``
    - 65 ``catalog_error``: a name that isn't a view (the hint lists the nearest
      view names), a macro, or a catalog view that isn't bound on this corpus
      yet (the hint says what it requires)
    - 70 ``runtime_error``: a DuckDB error
    - 77 ``root_refused``: running as uid 0 without ``ATIF_SQL_ALLOW_ROOT=1``
    - 78 ``lake_unavailable``: ``--all-corpora`` without a usable lake

    Parameters
    ----------
    view
        The view to describe: a name ``atif-sql schema`` lists.
    agent
        Which agent's corpus to read: ``claude-code`` or ``codex``. Default:
        ``ATIF_SQL_AGENT``, else ``claude-code``.
    corpus_root
        The corpus directory to read, in place of the one ``--agent`` selects.
    all_corpora
        Read every corpus the lake holds, in place of one. It needs the lake:
        exit 78 without a usable one, and 64 together with ``--no-lake``.
    lake
        Read from the lake when it holds the corpus (the default). ``--no-lake``
        reads the per-session files, which is slow on a large corpus.
    fmt
        ``auto`` is a short report on a terminal and JSON on a pipe.
    """
    from atif_duck.domain.catalog import (
        ANALYTICS_MACRO_SIGNATURES,
        ANALYTICS_VIEW_SCHEMA,
        DESCRIPTIONS,
        MACRO_SIGNATURES,
        VIEW_SCHEMA,
    )
    from atif_duck.domain.examples import object_requires

    views = [*VIEW_SCHEMA, *ANALYTICS_VIEW_SCHEMA]
    macros = {**MACRO_SIGNATURES, **ANALYTICS_MACRO_SIGNATURES}
    if view in macros:
        _catalog_error(
            f"{view} is a macro, not a view: {view}({', '.join(macros[view])})",
            "describe takes a view; `atif-sql examples` has a tested call of every macro",
            fmt,
        )
    if view not in views:
        near = nearest_names(view, views)
        _catalog_error(
            f"unknown view: {view!r}",
            (f"nearest: {', '.join(near)}; " if near else "")
            + "list every view with `atif-sql schema`",
            fmt,
        )
    requires = object_requires(view)

    import duckdb

    from atif_cli.app import fail_if_sessions_refused, registered_connection
    from atif_cli.duck_errors import classify_duckdb_error

    with registered_connection(
        "describe",
        agent=agent,
        corpus_root=corpus_root,
        all_corpora=all_corpora,
        lake=lake,
        fmt=fmt,
        vss=requires == "vss",
    ) as catalog:
        try:
            report = describe_view(catalog.con, view)
        except duckdb.CatalogException:
            _catalog_error(
                f"{view} is in the catalog but not bound on this corpus (requires: {requires})",
                _REQUIRES_HINT[requires],
                fmt,
            )
        except duckdb.Error as exc:
            err = classify_duckdb_error(exc)
            emit_error(err, fmt)
            raise SystemExit(err.exit_code) from exc

    report = {
        "view": view,
        "requires": requires,
        "description": DESCRIPTIONS[view],
        **report,
    }
    if resolve_format(fmt) is OutputFormat.TABLE:
        _emit_table(report)
    else:
        emit_json(report, fmt)
    fail_if_sessions_refused("describe", catalog.refused_session_ids, fmt)


__all__ = [
    "SAMPLE_CELL_CHARS",
    "SAMPLE_ROWS",
    "describe",
    "describe_view",
    "nearest_names",
]

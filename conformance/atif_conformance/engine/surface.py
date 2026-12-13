# SPDX-License-Identifier: Apache-2.0

"""The query surface over a lake: attach it as ``query`` does, then hold it to the catalog.

:func:`open_surface` attaches a lake read-only and runs the registry's
``register`` over it, which is the connection ``atif-sql query`` answers
from. When a statement of the registration fails, the object it was creating
is read off the statement, so the finding names the view or macro and not
only DuckDB's message.

:func:`catalog_problems` then asks, for every view and macro the static
catalog lists for a corpus alone, whether it is on the connection and
whether a view's columns are the ones the catalog declares.
:func:`run_examples` runs the derived, test-executed example queries and
says which failed and which returned no row. A query over a view that holds
no row for these sessions has run and has shown nothing, so the leg reports
those by name, and over the Claude Code fixtures, which call every tool a
view reads, an empty one is not a pass (:func:`fixture_populated`).

THE TEXT INDEX. ``search_text`` reads the index the lake's writers keep under
``<lake>/text/``, so the surface registers it over that directory. The macro
is on the connection either way (it refuses, by name, when there is no index
to read), so it binds like any other. Its examples run only when the lake
holds an index; :func:`run_examples` is told when it does not, and the leg
says how many were left out and why.

OUT OF SCOPE HERE: the analytics views and macros. They read the parquet
files the ``analyze`` pipelines write, which no session and no ATIF document
produces, so a corpus built from sessions never registers them. Their
binding is tested in ``packages/atif-duck/tests/test_analytics_views.py``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, cast

import duckdb
from loguru import logger

from atif_conformance.evidence import errors_withheld, quoted, raised
from atif_duck.domain.catalog import MACRO_NAMES, VIEW_NAMES, VIEW_SCHEMA
from atif_duck.domain.examples import build_examples, object_requires
from atif_duck.domain.sql_literal import sql_literal
from atif_duck.infrastructure.lake import LakeReader, attach_lake_for_query
from atif_duck.infrastructure.registry import register
from atif_duck.infrastructure.text_index import TextIndexLayout

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from atif_duck.domain.examples import ExampleQuery
    from atif_duck.infrastructure.lake import LakeLayout

#: What an object needs registered that a corpus of sessions never has.
_ANALYTICS: Final = "analytics"
#: What an object needs when the views over sessions are enough.
_CORE: Final = "core"
#: What an object needs when it reads the lake's text index.
TEXT: Final = "text"

#: What an object needs when it reads the text index and the embeddings store.
TEXT_AND_VSS: Final = "text+vss"

#: Every requirement that includes the text index.
NEEDS_TEXT_INDEX: Final = frozenset({TEXT, TEXT_AND_VSS})

#: Objects whose example looks back from today: three macros that take a
#: number of days, and ``find_text``, whose example passes a window that
#: starts 30 days ago, with the hop that opens a ``find_text`` hit.
_LOOKS_BACK_FROM_TODAY: Final = frozenset(
    {"find_text", "find_text_to_transcript", "skill_rank", "skill_source_mix", "tool_rank"}
)

#: The loguru name the registry logs under.
_REGISTRY_LOGGER: Final = "atif_duck.infrastructure.registry"

_CREATED_OBJECT: Final = re.compile(
    r"CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP(?:ORARY)?\s+)?(?:VIEW|MACRO|TABLE)\s+(\w+)",
    re.IGNORECASE,
)

type Columns = Sequence[tuple[str, str]]


class SurfaceError(Exception):
    """The lake did not attach, or the registration stopped at a statement.

    ``created`` is the view, macro or table the failed statement was
    creating, when the statement said.
    """

    def __init__(self, message: str, *, created: str | None = None) -> None:
        super().__init__(message)
        self.created = created


class _StatementRecorder:
    """A connection that remembers the last statement it was asked to execute."""

    def __init__(self, connection: duckdb.DuckDBPyConnection) -> None:
        self._connection = connection
        self.last_statement = ""

    def execute(self, statement: Any, *arguments: Any, **options: Any) -> Any:
        if isinstance(statement, str):
            self.last_statement = statement
        return self._connection.execute(statement, *arguments, **options)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)


def core_views() -> dict[str, Columns]:
    """The catalog's views a corpus alone registers, each with its declared columns."""
    return {name: VIEW_SCHEMA[name] for name in VIEW_NAMES if object_requires(name) != _ANALYTICS}


def core_examples() -> tuple[ExampleQuery, ...]:
    """The derived examples that run over a corpus alone."""
    return tuple(example for example in build_examples() if example.requires != _ANALYTICS)


def analytics_example_count() -> int:
    """How many derived examples need the analyze pipelines' output."""
    return sum(1 for example in build_examples() if example.requires == _ANALYTICS)


def _attach(
    connection: duckdb.DuckDBPyConnection, layout: LakeLayout, corpus_root: Path
) -> LakeReader:
    attached = attach_lake_for_query(connection, layout, corpus_root=corpus_root, all_corpora=False)
    if not isinstance(attached, LakeReader):
        msg = f"the lake did not attach for a query: {attached.reason}"
        raise SurfaceError(msg)
    return attached


def _register(
    connection: duckdb.DuckDBPyConnection,
    corpus_root: Path,
    reader: LakeReader,
    text_index: TextIndexLayout,
) -> None:
    recorder = _StatementRecorder(connection)
    # The registry warns that a corpus has no embeddings store on every
    # registration, and logs a failed statement before it raises. Neither
    # belongs on this tool's stderr: no temporary corpus has a store, and the
    # failed statement comes back as the finding.
    logger.disable(_REGISTRY_LOGGER)
    try:
        register(
            cast("duckdb.DuckDBPyConnection", recorder),
            corpus_root,
            lake=reader,
            text_index=text_index,
        )
    except duckdb.Error as exc:
        created = _CREATED_OBJECT.search(recorder.last_statement)
        name = created.group(1) if created else None
        what = f"creating `{name}`" if name else "a statement that creates no named object"
        msg = f"the registration stopped at {what}: {raised(exc)}"
        raise SurfaceError(msg, created=name) from exc
    finally:
        # While error messages are withheld the shipped packages' loggers stay off as a whole.
        if not errors_withheld():
            logger.enable(_REGISTRY_LOGGER)


def open_surface(
    layout: LakeLayout, corpus_root: Path, *, temp_directory: Path
) -> duckdb.DuckDBPyConnection:
    """A connection with the lake attached and every view and macro registered over it.

    The caller closes it. ``temp_directory`` is where DuckDB may spill; an
    in-memory connection would otherwise use the working directory.
    """
    connection = duckdb.connect()
    try:
        connection.execute(f"SET temp_directory={sql_literal(str(temp_directory))}")
        _register(
            connection,
            corpus_root,
            _attach(connection, layout, corpus_root),
            TextIndexLayout.under(layout.root),
        )
    except BaseException:
        connection.close()
        raise
    return connection


def _view_problems(connection: duckdb.DuckDBPyConnection, name: str, declared: Columns) -> str:
    try:
        described = connection.execute(f"DESCRIBE {name}").fetchall()  # nosec B608 - a catalog view name
    except duckdb.Error as exc:
        return f"it does not bind: {raised(exc)}"
    actual = {str(row[0]): str(row[1]) for row in described}
    expected = dict(declared)
    notes = [
        f"the catalog lists column `{column}` and the view has none"
        for column in expected
        if column not in actual
    ]
    notes.extend(
        f"column `{column}` is {expected[column]} in the catalog and {actual[column]} in the view"
        for column in expected
        if column in actual and actual[column] != expected[column]
    )
    notes.extend(
        f"the view has column `{column}`, which the catalog doesn't list"
        for column in actual
        if column not in expected
    )
    if not notes and list(actual) != list(expected):
        notes.append("its columns are in another order than the catalog lists them")
    return "; ".join(notes)


def catalog_problems(
    connection: duckdb.DuckDBPyConnection,
    *,
    views: Mapping[str, Columns] | None = None,
    macros: Sequence[str] = MACRO_NAMES,
) -> list[tuple[str, str]]:
    """``(object, what is wrong)`` for every catalog view and macro the connection disagrees on."""
    problems: list[tuple[str, str]] = []
    for name, declared in (core_views() if views is None else views).items():
        problem = _view_problems(connection, name, declared)
        if problem:
            problems.append((name, f"view `{name}`: {problem}"))
    registered = {
        str(row[0])
        for row in connection.execute(
            "SELECT function_name FROM duckdb_functions() "
            "WHERE function_type IN ('macro', 'table_macro')"
        ).fetchall()
    }
    problems.extend(
        (name, f"macro `{name}` is in the catalog and not on the connection")
        for name in macros
        if name not in registered
    )
    return problems


@dataclass(frozen=True, slots=True)
class ExampleRun:
    """What running the examples came to.

    ``ran`` is how many were run, ``failures`` are ``(object, what failed)``
    for each that did not run to its last row, ``empty`` are the objects
    whose example ran and returned no row, and ``left_out`` are the objects
    whose example was not run because what it requires is not there.
    """

    ran: int
    failures: tuple[tuple[str, str], ...]
    empty: tuple[str, ...]
    left_out: tuple[str, ...] = ()


def run_examples(
    connection: duckdb.DuckDBPyConnection,
    examples: Sequence[ExampleQuery] | None = None,
    *,
    without: frozenset[str] = frozenset(),
) -> ExampleRun:
    """Run every example to its last row; say which failed and which returned nothing.

    ``without`` names requirements this connection lacks (:data:`NEEDS_TEXT_INDEX` for a
    lake with no text index): an example that needs one is left out and
    named, since running it would only report the missing requirement.
    """
    offered = core_examples() if examples is None else examples
    chosen = [example for example in offered if example.requires not in without]
    left_out = tuple(example.name for example in offered if example.requires in without)
    failures: list[tuple[str, str]] = []
    empty: list[str] = []
    for example in chosen:
        try:
            cursor = connection.execute(example.sql)
            if not cursor.description:
                failures.append(
                    (example.name, f"the example of `{example.name}` returns no columns")
                )
                continue
            # Reading every row is what surfaces a projection that fails lazily.
            if not cursor.fetchall():
                empty.append(example.name)
        except duckdb.Error as exc:
            failures.append(
                (example.name, f"the example of `{example.name}` fails: {quoted(str(exc))}")
            )
    return ExampleRun(len(chosen), tuple(failures), tuple(empty), left_out)


def example_failures(
    connection: duckdb.DuckDBPyConnection, examples: Sequence[ExampleQuery] | None = None
) -> list[tuple[str, str]]:
    """``(object, what failed)`` for every example that does not run to its last row."""
    return list(run_examples(connection, examples).failures)


def fixture_populated() -> frozenset[str]:
    """The objects whose example must return rows over the Claude Code fixtures.

    Every core example, since those fixtures hold a call of every tool a
    view reads, a subagent, a compaction and an image, except the examples
    that look back from today: the fixtures are dated, so those return
    nothing on any later day whatever the views do. And the examples that
    read the text index: the fixtures hold the words they search for, so when
    the lake has an index they return rows (when it has none they are left
    out of the run, and so are never empty). The fused ranking is one of
    them: the fixtures have no embeddings, so its dense arm finds nothing and
    its rows are the lexical arm's.
    """
    return (
        frozenset(
            example.name
            for example in build_examples()
            if example.requires in {_CORE, *NEEDS_TEXT_INDEX}
        )
        - _LOOKS_BACK_FROM_TODAY
    )


__all__ = [
    "NEEDS_TEXT_INDEX",
    "TEXT",
    "TEXT_AND_VSS",
    "Columns",
    "ExampleRun",
    "SurfaceError",
    "analytics_example_count",
    "catalog_problems",
    "core_examples",
    "core_views",
    "example_failures",
    "fixture_populated",
    "open_surface",
    "run_examples",
]

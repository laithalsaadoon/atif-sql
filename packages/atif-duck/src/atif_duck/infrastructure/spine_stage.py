# SPDX-License-Identifier: Apache-2.0

"""Type one session's spine rows and write them as parquet, one file per table.

:mod:`atif_duck.domain.spine_rows` builds a session's rows as JSON objects.
This module hands them to DuckDB, which types each column as the spine DDL
declares it (:mod:`atif_duck.domain.spine`), and writes the result under one
directory: ``atif_sessions.parquet``, ``atif_trajectories.parquet``,
``atif_steps.parquet``, ``atif_actions.parquet`` and
``atif_extensions.parquet``. The lake loader stages every session it loads
this way (:mod:`atif_duck.infrastructure.lake`) and the registry binds the
files as the raw spine relations.

Why DuckDB types the rows, and through ``read_json`` with explicit columns:

* A struct column is declared key by key, so a row's object lands in it
  whatever keys the document left out. DuckDB's inferring reader builds the
  struct from the keys it happens to see and then fails a query that names an
  absent one.
* A timestamp is parsed as ``TIMESTAMP WITH TIME ZONE``, so a producer that
  writes ``+02:00`` and one that writes ``Z`` store the same instant.
* A ``JSON`` column comes back as DuckDB's own serialization of the value,
  which is the text the JSON reader gives for the same value in a v1
  trajectory, so the compatibility views return the bytes they always did.

The reader skips a key the declared struct has no field for, without an error.
That is why the row builder sets such keys aside first; the no-drop test holds
the two together.

Each staged file ends with ``session_id_path``, the lake's key for the
session, which every raw reader keys a session on.
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from atif_duck.domain.raw_readers import SESSION_ID_PATH
from atif_duck.domain.spine import (
    COMPUTED_LOCAL_COLUMNS,
    SPINE_TABLE_NAMES,
    SPINE_TABLES,
    STAGE_HELPER_COLUMNS,
    SpineTable,
)
from atif_duck.domain.sql_literal import SqlFragment, sql_literal

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    import duckdb

    from atif_duck.domain.spine_rows import SpineRows

#: The smallest ``maximum_object_size`` handed to the reader (DuckDB's own default).
_OBJECT_SIZE_FLOOR: Final = 16 * 1024 * 1024
#: Headroom over the longest staged line.
_OBJECT_SIZE_HEADROOM: Final = 1024 * 1024

#: Threads the typing connection runs on. A staging worker holds one session
#: at a time, and the pool is what makes a batch parallel.
_STAGE_THREADS: Final = 2


def staged_spine_paths(directory: Path) -> tuple[Path, ...]:
    """The five parquet files a staged session holds, in table order."""
    return tuple(directory / SPINE_TABLES[name].staged_filename for name in SPINE_TABLE_NAMES)


def _computed(table: SpineTable) -> dict[str, str]:
    return dict(COMPUTED_LOCAL_COLUMNS.get(table.name, ()))


def _reader_columns(table: SpineTable) -> tuple[tuple[str, str], ...]:
    """The columns the reader types: the table's own minus the computed ones, plus the helpers."""
    computed = _computed(table)
    return (
        *((name, sql_type) for name, sql_type in table.columns if name not in computed),
        *STAGE_HELPER_COLUMNS.get(table.name, ()),
    )


def _columns_clause(columns: Sequence[tuple[str, str]]) -> SqlFragment:
    return SqlFragment(
        ", ".join(f"{sql_literal(name)}: {sql_literal(typ)}" for name, typ in columns)
    )


def _select_list(table: SpineTable) -> SqlFragment:
    """Every table column in order, then the session key (:data:`_KEY_PLACEHOLDER`)."""
    computed = _computed(table)
    parts = [
        f'CAST({computed[name]} AS {sql_type}) AS "{name}"' if name in computed else f'"{name}"'
        for name, sql_type in table.columns
    ]
    parts.append(f"CAST({_KEY_PLACEHOLDER} AS VARCHAR) AS {SESSION_ID_PATH}")
    return SqlFragment(", ".join(parts))


def _empty_select(table: SpineTable) -> SqlFragment:
    parts = [f'CAST(NULL AS {sql_type}) AS "{name}"' for name, sql_type in table.columns]
    parts.append(f"CAST(? AS VARCHAR) AS {SESSION_ID_PATH}")
    return SqlFragment(f"SELECT {', '.join(parts)} WHERE false")


#: The directory, inside a session's staging directory, the staged NDJSON is written to.
_SCRATCH_DIRNAME: Final = ".rows"

#: The scratch table an empty table's typed columns pass through on their way to parquet.
_SCRATCH_TABLE: Final = "staged_spine_rows"

#: Stand in a statement for the values ``COPY`` will not take as parameters.
#: Each is replaced, in :func:`write_staged_spine`, by a ``sql_literal`` or an
#: integer: the session key, the staged NDJSON file, the parquet file to
#: write, the reader's ``maximum_object_size`` and the rows of a row group.
_KEY_PLACEHOLDER: Final = "<session-key>"
_SOURCE_PLACEHOLDER: Final = "<staged-rows-file>"
_TARGET_PLACEHOLDER: Final = "<parquet-file>"
_OBJECT_SIZE_PLACEHOLDER: Final = "<object-size-bound>"
_ROW_GROUP_PLACEHOLDER: Final = "<row-group-rows>"

#: What one parquet row group of a staged file should hold, in bytes of
#: staged JSON. DuckDB's parquet writer buffers a whole row group, and its
#: default group is 122,880 rows, which for a session's actions is every tool
#: output it has. Sized from the longest staged line, a group is a few
#: megabytes whatever the session holds.
_ROW_GROUP_BYTES: Final = 8 * 1024 * 1024
#: The most rows a row group of a staged file holds, however short its lines.
_ROW_GROUP_MAX_ROWS: Final = 2048

#: Type one table's rows from a staged NDJSON file and write them to parquet,
#: in one statement: the rows go from the reader to the file a row group at a
#: time, and are never held as a table.
_TYPED_ROWS_SQL: dict[str, SqlFragment] = {
    name: SqlFragment(
        f"COPY (SELECT {_select_list(SPINE_TABLES[name])} "  # noqa: S608  # nosec B608 - module constants only; each placeholder becomes a sql_literal or an integer
        f"FROM read_json({_SOURCE_PLACEHOLDER}, format='newline_delimited', "
        f"columns={{{_columns_clause(_reader_columns(SPINE_TABLES[name]))}}}, "
        f"maximum_object_size={_OBJECT_SIZE_PLACEHOLDER})) "
        f"TO {_TARGET_PLACEHOLDER} (FORMAT parquet, COMPRESSION zstd, "
        f"ROW_GROUP_SIZE {_ROW_GROUP_PLACEHOLDER})"
    )
    for name in SPINE_TABLE_NAMES
}

#: The same table with no row, for a table a session has nothing for. Param: the session key.
_EMPTY_ROWS_SQL: dict[str, SqlFragment] = {
    name: SqlFragment(
        f"CREATE OR REPLACE TEMP TABLE {_SCRATCH_TABLE} AS {_empty_select(SPINE_TABLES[name])}"  # nosec B608 - module constants only; the key is bound
    )
    for name in SPINE_TABLE_NAMES
}


_PLACEHOLDERS: Final = re.compile(
    "|".join(
        re.escape(placeholder)
        for placeholder in (
            _KEY_PLACEHOLDER,
            _SOURCE_PLACEHOLDER,
            _TARGET_PLACEHOLDER,
            _OBJECT_SIZE_PLACEHOLDER,
            _ROW_GROUP_PLACEHOLDER,
        )
    )
)


def _filled(statement: SqlFragment, values: Mapping[str, str]) -> SqlFragment:
    """``statement`` with each placeholder replaced by its value, in one pass.

    One pass, so a value that happens to hold another placeholder's text (a
    directory may be named anything) is never itself rewritten.
    """
    return SqlFragment(_PLACEHOLDERS.sub(lambda found: values[found.group(0)], statement))


def _write_lines(path: Path, rows: Sequence[Mapping[str, Any]]) -> int:
    """Write ``rows`` as NDJSON; return the longest line's size in bytes."""
    longest = 0
    with path.open("wb") as handle:
        for row in rows:
            line = json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8", "surrogatepass"
            )
            longest = max(longest, len(line))
            handle.write(line)
            handle.write(b"\n")
    return longest


def _write_parquet(con: duckdb.DuckDBPyConnection, target: Path) -> None:
    """Write the scratch table to ``target``. ``COPY`` cannot be prepared, so the path is a literal."""
    con.execute(
        f"COPY {_SCRATCH_TABLE} TO {sql_literal(str(target))} (FORMAT parquet, COMPRESSION zstd)"  # nosec B608 - a module-constant table; the target is a sql_literal
    )


def write_staged_spine(rows: SpineRows, directory: Path, *, session_key: str) -> tuple[Path, ...]:
    """Write ``rows`` as the five spine parquet files under ``directory``; return their paths.

    ``directory`` must exist. The NDJSON the rows pass through is written to a
    scratch directory beside the targets and removed before this returns.
    Each table is typed and written by one ``COPY`` over the reader, in row
    groups of a few megabytes, so DuckDB holds a row group of the session at
    a time and never the whole table.

    Raises
    ------
    duckdb.Error
        A value does not fit its column's declared type.
    """
    import duckdb

    targets = staged_spine_paths(directory)
    con = duckdb.connect(":memory:")
    try:
        con.execute(f"SET threads = {_STAGE_THREADS}")
        con.execute("SET TimeZone = 'UTC'")
        # ``directory`` is one session's own staging directory, so a fixed
        # name inside it is private to this call.
        scratch = directory / _SCRATCH_DIRNAME
        scratch.mkdir()
        try:
            for name, target in zip(SPINE_TABLE_NAMES, targets, strict=True):
                table_rows = rows.tables[name]
                if table_rows:
                    source = scratch / f"{name}.jsonl"
                    longest = _write_lines(source, table_rows)
                    bound = max(_OBJECT_SIZE_FLOOR, longest + _OBJECT_SIZE_HEADROOM)
                    group = max(1, min(_ROW_GROUP_MAX_ROWS, _ROW_GROUP_BYTES // max(longest, 1)))
                    con.execute(
                        _filled(
                            _TYPED_ROWS_SQL[name],
                            {
                                _KEY_PLACEHOLDER: sql_literal(session_key),
                                _SOURCE_PLACEHOLDER: sql_literal(str(source)),
                                _TARGET_PLACEHOLDER: sql_literal(str(target)),
                                _OBJECT_SIZE_PLACEHOLDER: str(int(bound)),
                                _ROW_GROUP_PLACEHOLDER: str(int(group)),
                            },
                        )
                    )
                else:
                    con.execute(_EMPTY_ROWS_SQL[name], [session_key])
                    _write_parquet(con, target)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
    finally:
        con.close()
    return targets


__all__ = ["staged_spine_paths", "write_staged_spine"]

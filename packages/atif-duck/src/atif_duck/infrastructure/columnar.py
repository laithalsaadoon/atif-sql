# SPDX-License-Identifier: Apache-2.0

r"""Type one session's ``session_events.jsonl`` into ``session_events.parquet``.

A session's steps, tool calls and tool results are staged as ATIF v2 spine
rows (:mod:`atif_duck.infrastructure.spine_stage`). Its session events are
the one typed relation that comes from a sidecar and not from the stored
document, and :class:`ColumnarArtifactProducer` stages them: one row per kept
non-message record, exactly the ``session_events`` view's columns
(:mod:`atif_duck.domain.columnar`). The loader runs it for every session it
stages (:mod:`atif_duck.infrastructure.lake`).

Why one DuckDB statement per batch and a pyarrow writer, rather than one
``COPY ... TO`` per file: everything DuckDB allocates outside its buffer
manager (yyjson documents, string heaps, exported Arrow buffers) stays
resident in its bundled allocator until the statement ends. Fetching each
batch's typed rows as Python objects (glibc-allocated, freed on the spot) and
appending them to the parquet file as one row group each keeps the peak at
about a batch.

Why DuckDB does the typing: the ``payload`` column is JSON, and its bytes are
yyjson's re-serialization of the value. Python's ``json.dumps`` output differs
(``\u`` escapes, number spelling), but DuckDB re-parses whatever text it is
handed and re-serializes it, so handing a line in as text and reading a JSON
column out lands on the bytes ``json_extract`` gives for the same line. The
column expressions are :data:`atif_duck.infrastructure.projections.EVENT_COLUMNS`.
TIMESTAMP columns cross into Python as ``epoch_us`` integers and are cast back
on the Arrow side, so the value never passes through ``datetime`` and its
range.

File mode: the parquet is written ``0o444``. A reader that grants a staged
file by path (the lake's loader binds each one lazily) also permits
``COPY ... TO <path> (USE_TMP_FILE false)`` on it, and a read-only file turns
that write into an ``IO Error`` for any non-root user.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Iterator, Sequence
from typing import TYPE_CHECKING, Any

from loguru import logger

from atif_duck.domain.columnar import COLUMNAR_SCHEMAS, SESSION_EVENTS_PARQUET
from atif_duck.domain.sql_literal import SqlFragment
from atif_duck.infrastructure.projections import EVENT_COLUMNS, render
from atif_duck.infrastructure.stored_artifacts import iter_lines

if TYPE_CHECKING:
    from pathlib import Path

    import duckdb

# pyarrow ships no type information, so its schema and batch objects are
# annotated ``Any`` here (the same treatment atif-analytics gives them); the
# checker would otherwise report every one of them as Unknown.

#: Rows are batched into Arrow record batches by JSON text size, not row
#: count, so a session of a few huge tool results and a session of thousands
#: of tiny ones both stay inside a few MB of transient memory. One batch is
#: one DuckDB statement and one parquet row group. On a session whose size
#: is nearly all tool-result text, 1 MiB batches hold the producer's peak
#: well under the session's own size above the trajectory dict, 4 MiB
#: batches cost noticeably more, and 512 KiB batches saved nothing further.
_BATCH_BYTES: int = 1024 * 1024

#: The relation every projection reads. One Arrow batch is registered under
#: this name per statement and unregistered right after.
_SOURCE: str = "batch_src"

#: Read-only for owner, group, and world: see the module docstring.
_ARTIFACT_MODE: int = 0o444

#: Parquet compression for every artifact.
_COMPRESSION: str = "zstd"


def _event_rows(session_id: str, events_jsonl: Path | None) -> Iterator[tuple[str | None, ...]]:
    """One ``(session_id, line)`` row per non-blank line of the events file.

    The file may be stored compressed. A missing file yields nothing, so the
    artifact is an empty parquet with the right columns: a session written
    before the events artifact existed has none.
    """
    if events_jsonl is None:
        return
    for line in iter_lines(events_jsonl):
        text = line.strip()
        if text:
            yield (session_id, text)


def _batches(rows: Iterable[tuple[str | None, ...]], schema: Any) -> Iterator[Any]:
    """Group rows into ``pyarrow.RecordBatch``es of about :data:`_BATCH_BYTES` of text."""
    import pyarrow as pa

    width = len(schema)
    columns: list[list[str | None]] = [[] for _ in range(width)]
    size = 0
    for row in rows:
        for index, value in enumerate(row):
            columns[index].append(value)
            if value is not None:
                size += len(value)
        if size >= _BATCH_BYTES:
            yield pa.record_batch(columns, schema=schema)
            columns = [[] for _ in range(width)]
            size = 0
    # Always emit the tail, even when empty: an empty parquet with the right
    # columns is the correct artifact for a session with no tool calls.
    yield pa.record_batch(columns, schema=schema)


def _string_schema(names: Iterable[str]) -> Any:
    import pyarrow as pa

    return pa.schema([pa.field(name, pa.string()) for name in names])


def _arrow_type(sql_type: str) -> Any:
    """The Arrow type DuckDB's ``read_parquet`` maps back to exactly ``sql_type``.

    JSON is the canonical ``arrow.json`` extension (parquet's JSON logical
    type, which DuckDB reads as JSON) and TIMESTAMP is microseconds without a
    zone (DuckDB's own TIMESTAMP). Anything else the catalog might grow is a
    hard error here rather than a silently wrong file.
    """
    import pyarrow as pa

    if sql_type == "JSON":
        return pa.json_(pa.string())
    if sql_type == "TIMESTAMP":
        return pa.timestamp("us")
    flat = {
        "VARCHAR": pa.string(),
        "BIGINT": pa.int64(),
        "DOUBLE": pa.float64(),
        "BOOLEAN": pa.bool_(),
    }
    if sql_type in flat:
        return flat[sql_type]
    msg = f"the events producer has no Arrow mapping for DuckDB type {sql_type!r}"
    raise ValueError(msg)


def _arrow_schema(columns: Sequence[tuple[str, str]]) -> Any:
    import pyarrow as pa

    return pa.schema([pa.field(name, _arrow_type(sql_type)) for name, sql_type in columns])


def _fetch_select(columns: Sequence[tuple[str, str]], inner_sql: SqlFragment) -> SqlFragment:
    """Wrap a projection so its rows cross into Python losslessly.

    Columns are picked by name in catalog order, so the file's column order is
    the catalog's whatever order the projection spells them in. TIMESTAMP
    columns travel as ``epoch_us`` integers (see the module docstring).
    """
    picks = [
        f'epoch_us("{name}") AS "{name}"' if sql_type == "TIMESTAMP" else f'"{name}"'
        for name, sql_type in columns
    ]
    # Column names are catalog constants; inner_sql is built from constants.
    return SqlFragment(f"SELECT {', '.join(picks)} FROM ({inner_sql})")  # noqa: S608  # nosec B608 - catalog column names over a constant-built inner SELECT


def _arrow_array(values: list[Any], sql_type: str) -> Any:
    """Type one fetched column (Python objects from DuckDB) as :func:`_arrow_type` says."""
    import pyarrow as pa

    if sql_type == "JSON":
        # DuckDB hands JSON to Python as its normalized text.
        return pa.ExtensionArray.from_storage(pa.json_(pa.string()), pa.array(values, pa.string()))
    if sql_type == "TIMESTAMP":
        return pa.array(values, pa.int64()).cast(pa.timestamp("us"))
    return pa.array(values, _arrow_type(sql_type))


def _arrow_table(
    rows: list[tuple[Any, ...]], columns: Sequence[tuple[str, str]], schema: Any
) -> Any:
    import pyarrow as pa

    fetched: list[list[Any]] = [[] for _ in columns]
    for row in rows:
        for index, value in enumerate(row):
            fetched[index].append(value)
    arrays = [
        _arrow_array(values, sql_type)
        for values, (_, sql_type) in zip(fetched, columns, strict=True)
    ]
    return pa.table(arrays, schema=schema)


class ColumnarArtifactProducer:
    """Write a session's typed ``session_events.parquet`` into its staged directory.

    Each call opens its own in-memory DuckDB connection and closes it before
    returning: DuckDB's allocator keeps a connection's freed memory resident,
    so a connection shared across a pass holds more memory at its peak and
    between sessions than a fresh one does, and opening one is cheap.
    ``duckdb`` and ``pyarrow`` are imported on first use so importing this
    module stays cheap.
    """

    def __init__(self, *, threads: int = 2, durable: bool = True) -> None:
        #: DuckDB worker threads for the per-batch projections. Two is enough
        #: to overlap Python's batch production with DuckDB's parsing; more
        #: only adds in-flight allocations to the peak.
        self.threads = threads
        #: fsync the file before returning. A loader stages files it deletes
        #: a moment later and turns this off.
        self.durable = durable

    def _connection(self) -> duckdb.DuckDBPyConnection:
        import duckdb

        con = duckdb.connect()
        con.execute(f"SET threads={int(self.threads)}")
        return con

    def produce_events(
        self, session_dir: Path, *, session_id: str, events_path: Path | None
    ) -> None:
        """Write ``session_events.parquet`` into ``session_dir``, from the session's events file.

        ``events_path`` may be ``None`` or name no file (a session written
        before the sidecar existed, or one that arrived as a document from
        another producer): the artifact is then an empty parquet with the
        right columns.

        Raises
        ------
        duckdb.Error, OSError, pyarrow.ArrowException
            Propagated to the caller.
        """
        con = self._connection()
        try:
            events_schema = _string_schema(("session_id", "ev"))
            self._write(
                con,
                _batches(_event_rows(session_id, events_path), events_schema),
                SqlFragment(
                    f"SELECT session_id, {render(EVENT_COLUMNS)} FROM {_SOURCE}"  # noqa: S608  # nosec B608 - projections constants only
                ),
                COLUMNAR_SCHEMAS[SESSION_EVENTS_PARQUET],
                session_dir / SESSION_EVENTS_PARQUET,
                durable=self.durable,
            )
        finally:
            con.close()
        logger.debug("columnar: wrote {} for session {}", SESSION_EVENTS_PARQUET, session_id)

    @staticmethod
    def _write(
        con: duckdb.DuckDBPyConnection,
        batches: Iterator[Any],
        select_sql: SqlFragment,
        columns: Sequence[tuple[str, str]],
        target: Path,
        *,
        durable: bool = True,
    ) -> None:
        """Project each batch through DuckDB and append it to ``target`` as one row group."""
        import pyarrow.parquet as pq

        schema = _arrow_schema(columns)
        fetch_sql = _fetch_select(columns, select_sql)
        writer = pq.ParquetWriter(str(target), schema, compression=_COMPRESSION)
        try:
            for batch in batches:
                con.register(_SOURCE, batch)
                try:
                    rows = con.execute(fetch_sql).fetchall()
                finally:
                    con.unregister(_SOURCE)
                writer.write_table(_arrow_table(rows, columns, schema))
        finally:
            writer.close()
        # Then read-only, per the module docstring.
        if durable:
            fd = os.open(target, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        target.chmod(_ARTIFACT_MODE)


__all__ = ["ColumnarArtifactProducer"]

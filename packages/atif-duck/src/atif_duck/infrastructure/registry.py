# SPDX-License-Identifier: Apache-2.0

"""DuckDB view and macro registry over the materialized ATIF corpus.

Wires a DuckDB connection to a ``<corpus_root>/sessions/<id>/`` tree (per
docs/CONTRACT.md: ``trajectory.json``, ``edges.jsonl``, ``session_events.jsonl``,
each stored as ``<name>.zst`` or, in an older corpus, plain, plus
``loss_report.json`` and ``meta.json``) and exposes it as a stable set of SQL views and analytical
macros. Every view reads ATIF-v1.7, never raw Claude Code JSONL, so a
column's meaning comes from the ATIF schema rather than from a transcript
field that happens to share its name.

Design notes
------------
* Raw readers are ``CREATE TEMP TABLE`` over ``read_json`` with an explicit
  ``columns={...}`` projection. In DuckDB 1.5+ the dict is a *strict
  projection filter*: every field any downstream view touches must appear in
  the dict or it silently disappears (the strict-filter lesson). Listing the
  fields also skips JSON schema inference — the dominant cost on a large
  corpus, otherwise paid on every ``DESCRIBE``/view bind.
* ``filename=true`` + a path regexp derive ``session_id_path`` from the
  ``sessions/<id>/`` directory, which is the canonical session key (the
  in-document ``session_id`` is advisory; the directory name is what
  atif-corpus keyed the materialization on).
* ``trajectory.json`` is ONE document per file (``format='auto'``, compact
  JSON), NOT newline-delimited; ``steps`` is projected as a ``JSON[]``
  column so views unnest it lazily at query time. ``edges.jsonl`` is
  ``format='newline_delimited'``. DuckDB decompresses a ``.zst`` file on its
  own, so the readers take the stored file of each session
  (:mod:`atif_duck.infrastructure.stored_artifacts`), and the path columns
  strip ``.zst`` so a row names the same logical file before and after a
  slim.
* Two sources per session, chosen per session. A session whose
  ``meta.json`` names the current ``columnar_schema`` and whose parquet
  artifacts are present (:mod:`atif_duck.domain.columnar`) is read through
  lazy views over ``read_parquet``, so no JSON is parsed for it at query
  time; every other session is read from its trajectory exactly as
  before. A caller that passes ``stage_columnar`` (the lake loader) reads
  neither: every session is staged from its stored document first, the four
  relations are ``SELECT``s over the staged spine rows, and a session the
  stager could not stage is in no relation at all. When a corpus holds both kinds the two branches ``UNION ALL`` into
  one relation per raw reader (``v_raw_trajectories``, ``v_raw_steps``,
  ``v_raw_tool_calls``, ``v_raw_tool_results``), and the business views
  never learn which branch a row came from. The parquet branch is lazy on
  purpose: loading the tool-result text eagerly measured at 2.1 s per
  process on a 300-session corpus, which is what the JSON path already
  costs, whereas a lazy view answers the panel queries in about 20 ms.
  :func:`register_raw` returns which sessions took which path and every
  parquet the views will open, so the query sandbox can grant exactly those
  files.
* All views use ``CREATE OR REPLACE`` so callers may safely re-register.
* No corpus path is ever part of a statement's text. The TEMP TABLE readers
  take their glob or file list as a bound parameter (``read_json(?)``); the
  parquet readers are relations built through the connection's
  ``read_parquet`` API (the file list is a Python value) and registered as
  views, because ``CREATE VIEW`` itself cannot be prepared. Every remaining interpolation is
  a module constant, a catalog constant, or a projection expression, and the
  AST test in ``tests/test_sql_text_boundaries.py`` fails on anything else.
* A session directory whose name fails the boundary in
  :mod:`atif_duck.domain.session_id` registers nothing: the name is the one
  piece of outside text that becomes a path, so it is checked before any path
  is built, once per registration, and reported in
  :attr:`RawSources.rejected_session_ids`.
* register-or-fail-loud: every registration function logs via
  ``logger.exception`` and re-raises on any DDL failure.

Semantics a transcript-shaped reader gets wrong (documented per-view below)
--------------------------------------------------------------------------
* ``steps``, not ``messages``, is the primary per-turn surface: one row
  per ATIF step (harbor bundles all events sharing an assistant
  ``message.id`` into one step, so step count < raw message count by design).
* ``messages`` is a uuid-keyed view reconstructed from ``edges.jsonl``,
  which carries the raw-record identity the trajectory itself cannot
  provide (fidelity gap 7: UUID_NOT_PRESERVED).
* Token columns follow ATIF ``Metrics`` semantics: ``prompt_tokens`` is the
  TOTAL input (non-cached + cache_read + cache_creation), ``cached_tokens``
  is the cache-read subset, and ``cache_creation`` is recovered from
  ``metrics.extra`` (fidelity gap 6: CACHE_SPLIT_PARTIAL).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from loguru import logger

from atif_duck.domain.artifacts import EDGES_JSONL, TRAJECTORY_ATIF_JSONL, TRAJECTORY_JSON
from atif_duck.domain.atif_sql_extension import BLOB_EXTENSION_FALLBACK, BLOB_EXTENSIONS
from atif_duck.domain.canonical_gap import (
    KIND_TASK_CREATE,
    KIND_TASK_UPDATE,
    KIND_TODO_WRITE,
    extension_namespace,
)
from atif_duck.domain.catalog import DEFAULT_PRICING, SPINE_SESSION_KEY_COLUMN, VIEW_SCHEMA
from atif_duck.domain.columnar import (
    META_COLUMNAR_KEY,
    SESSION_COLUMNS,
    SESSION_EVENTS_JSONL,
    SESSION_EVENTS_PARQUET,
    SESSION_PARQUET,
    STEPS_PARQUET,
    TOOL_CALLS_PARQUET,
    TOOL_RESULTS_PARQUET,
)
from atif_duck.domain.compat import (
    LAKE_READER_COMPAT_SQL,
    RAW_COMPAT_COLUMNS,
    TOOL_CALL_CANONICAL_COLUMNS,
)
from atif_duck.domain.embedding_guard import EmbeddingProviderMismatch, ensure_store_matches
from atif_duck.domain.raw_readers import (
    CORPUS_COLUMN,
    EDGE_COLUMNS,
    LOSS_REPORT_COLUMNS,
    META_COLUMNS,
    RAW_EDGES,
    RAW_LOSS_REPORTS,
    RAW_META,
    RAW_SESSION_EVENTS,
    RAW_STEPS,
    RAW_TOOL_CALLS,
    RAW_TOOL_RESULTS,
    RAW_TRAJECTORIES,
    SESSION_ID_PATH,
    TRAJECTORY_RELATION_COLUMNS,
)
from atif_duck.domain.session_id import session_id_rejection
from atif_duck.domain.spine import SPINE_TABLE_NAMES, SPINE_TABLES
from atif_duck.domain.sql_literal import SqlFragment, sql_literal
from atif_duck.infrastructure.columnar import ColumnarCoverage, session_has_columnar
from atif_duck.infrastructure.projections import (
    CALL_COLUMNS,
    EVENT_COLUMNS,
    RESULT_COLUMNS,
    WHOLE_STEP,
    render,
    step_columns,
    step_key_columns,
)
from atif_duck.infrastructure.spine_stage import staged_spine_paths
from atif_duck.infrastructure.stored_artifacts import decoded_size, longest_line, stored_artifact

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
    from pathlib import Path

    import duckdb

    from atif_duck.infrastructure.lake import LakeReader
    from atif_duck.infrastructure.text_index import TextIndexLayout

# ---------------------------------------------------------------------------
# Raw-reader object names
# ---------------------------------------------------------------------------
#: The materialized raw readers. Named constants rather than inline literals
#: so a DDL interpolation site cannot typo a second table into existence.
#: Deliberately absent from :data:`atif_duck.domain.catalog.VIEW_NAMES`:
#: they describe corpus files rather than being queryable business surface.
#:
#: ``v_raw_trajectories`` carries the trajectory's top-level members minus
#: ``steps``; the step-level surface is ``v_raw_steps`` /
#: ``v_raw_tool_calls`` / ``v_raw_tool_results``, each already in its view's
#: column shape whichever source it came from. The JSON-path TEMP TABLE that
#: still holds ``steps JSON[]`` is ``v_raw_trajectories_json``.
_RAW_TRAJECTORIES_TABLE: str = RAW_TRAJECTORIES
_RAW_TRAJECTORIES_JSON_TABLE: str = "v_raw_trajectories_json"
_RAW_STEPS_TABLE: str = RAW_STEPS
_RAW_TOOL_CALLS_TABLE: str = RAW_TOOL_CALLS
_RAW_TOOL_RESULTS_TABLE: str = RAW_TOOL_RESULTS
_RAW_EDGES_TABLE: str = RAW_EDGES
_RAW_LOSS_REPORTS_TABLE: str = RAW_LOSS_REPORTS
_RAW_META_TABLE: str = RAW_META
#: ``session_events`` rows from either source, in the view's column shape. The
#: JSON path's TEMP TABLE is the parsed ``session_events.jsonl`` lines.
_RAW_SESSION_EVENTS_TABLE: str = RAW_SESSION_EVENTS
_RAW_SESSION_EVENTS_JSON_TABLE: str = "v_raw_session_events_json"
#: One row, one column: the corpus's ``sessions/`` directory, inserted as a
#: bound parameter. The columnar branch derives ``trajectory_path`` from it,
#: so the path is data rather than statement text, and it reads the same for a
#: session whose parquet the lake loader staged elsewhere.
_RAW_SESSIONS_DIR_TABLE: str = "v_raw_sessions_dir"

#: The columnar branch's parquet readers: one parameterized ``read_parquet``
#: relation per artifact kind, registered as a view under these names and
#: selected from by the union views above. They exist only while at least one
#: session is read from parquet.
_RAW_SESSIONS_PARQUET_TABLE: str = "v_raw_sessions_parquet"
_RAW_STEPS_PARQUET_TABLE: str = "v_raw_steps_parquet"
_RAW_TOOL_CALLS_PARQUET_TABLE: str = "v_raw_tool_calls_parquet"
_RAW_TOOL_RESULTS_PARQUET_TABLE: str = "v_raw_tool_results_parquet"
_RAW_SESSION_EVENTS_PARQUET_TABLE: str = "v_raw_session_events_parquet"


@dataclass(frozen=True, slots=True)
class RawSources:
    """Which source each complete session was registered from.

    Returned by :func:`register_raw` (and :func:`register`) so the
    composition root can grant the sandbox exactly the files the views read
    lazily, and so a test can prove the columnar path was taken rather than
    silently falling back to JSON.
    """

    #: Sessions read through lazy views over their parquet artifacts.
    columnar_session_ids: tuple[str, ...]
    #: Sessions read from ``trajectory.json`` (no or stale columnar artifacts).
    json_session_ids: tuple[str, ...]
    #: Every parquet a registered raw reader opens at caller-query time.
    lazy_read_paths: tuple[Path, ...]
    #: Session directory names that failed the session id boundary and so
    #: contribute to no view (sorted). Logged once each at registration.
    rejected_session_ids: tuple[str, ...] = ()
    #: True when the raw relations are views over the lake rather than over
    #: the per-session artifacts (:func:`atif_duck.infrastructure.lake.register_lake_raw`).
    from_lake: bool = False
    #: The corpus a lake registration is scoped to (``None``: every corpus,
    #: or not a lake registration).
    lake_corpus: str | None = None
    #: Sessions read from the files the caller staged from their stored
    #: document (``stage_columnar``, the lake loader's path).
    staged_session_ids: tuple[str, ...] = ()
    #: Sessions whose spine rows the caller staged: the ones the raw spine
    #: relations (``v_raw_atif_*``) hold.
    spine_session_ids: tuple[str, ...] = ()
    #: Sessions handed to the caller's stager that it did not stage. They are
    #: in no relation of this registration, ``v_raw_meta`` included, so a
    #: load built on it holds nothing of them.
    unstaged_session_ids: tuple[str, ...] = ()

    @property
    def coverage(self) -> ColumnarCoverage:
        """The same counts ``atif-sql status`` reports."""
        return ColumnarCoverage(
            columnar_sessions=len(self.columnar_session_ids),
            json_sessions=len(self.json_session_ids),
        )


#: Ceiling for a ``read_json`` ``maximum_object_size``. Live trajectory.json
#: files reach 436 MB because harbor inlines subagent sidechains and tool
#: outputs; 1 GiB is about 2.3x headroom over the largest observed document.
_OBJECT_SIZE_CAP: int = 1_073_741_824

#: Floor for the same bound: DuckDB's own default.
_OBJECT_SIZE_FLOOR: int = 16_777_216

#: Headroom over the largest file when sizing the bound: a quarter of the file
#: plus one MiB, so a file that grows a little between the stat and the read
#: still parses.
_OBJECT_SIZE_HEADROOM_DIVISOR: int = 4
_OBJECT_SIZE_HEADROOM_BYTES: int = 1_048_576

#: The DuckDB extension that reads the Lance embeddings store.
LANCE_EXTENSION: str = "lance"

#: The Lance dataset's directory inside an embeddings store directory. The same
#: name as atif-embed's ``lance_store.DATASET_DIR``, kept here because the
#: independence contract forbids importing it.
LANCE_DATASET_DIR: str = "embeddings.lance"

#: The vector width of ``message_embeddings`` when it binds as an empty table.
#: A store that holds rows binds at its own recorded width instead.
EMPTY_EMBEDDINGS_DIM: int = 1024


def _bounded(largest: int) -> int:
    """``largest`` plus headroom, floored at DuckDB's default and capped at :data:`_OBJECT_SIZE_CAP`."""
    with_headroom = largest + largest // _OBJECT_SIZE_HEADROOM_DIVISOR + _OBJECT_SIZE_HEADROOM_BYTES
    return max(_OBJECT_SIZE_FLOOR, min(_OBJECT_SIZE_CAP, with_headroom))


def _object_size_bound(paths: Iterable[Path]) -> int:
    """``maximum_object_size`` for a one-document ``read_json`` over ``paths``, sized from the files.

    The bound is not free. DuckDB's JSON reader allocates each read buffer
    at twice this many bytes, and holds at least one a thread, so the 1 GiB
    constant this replaced cost 2 GiB a thread: over 300 ``edges.jsonl``
    files of under 8 MB each it exhausted a 6 GB ``memory_limit`` at four
    threads and a 25 GB one at sixteen, while 16 MiB read the same rows in
    0.10 s (measured on the 300-session panel corpus). An earlier note here
    claimed lowering it changed nothing; that measurement held the thread
    count at one.

    A one-document file IS its object, so the largest file present bounds
    every object the reader meets. That size plus headroom
    (:func:`_bounded`) is the bound. A compressed file is measured by its
    decompressed size (read from its frame header), because that's what the
    reader holds. A path that vanished between the listing and the stat
    counts as zero. A newline-delimited reader takes
    :func:`_line_size_bound` instead.
    """
    return _bounded(max((decoded_size(path) for path in paths), default=0))


def _line_size_bound(paths: Iterable[Path]) -> int:
    """``maximum_object_size`` for a newline-delimited ``read_json`` over ``paths``: its longest line.

    A newline-delimited file's objects are its lines, so the bound follows
    the longest line, not the largest file. Sized from the file, one large
    file set the buffers of every file in the statement: a lake batch of 512
    sessions holding the 120 MB ``edges.jsonl`` of the largest live session
    read all 512 files with 302 MB buffers (twice a 151 MB bound). That read
    alone needed 2,046 MiB at four threads on DuckDB 2.0.0 (1,342 MiB on
    1.5.6), all but 2 MiB of the lake writer's 2 GiB cap, so ``lake
    rebuild`` and ``lake verify`` ran out of memory (measured 2026-10-25).
    DuckDB 2.0 scans each file of a list as its own parallel scan
    (``read_single_json_file.cpp``) and opens files ahead of the scan, so
    more of those buffers are live at once than on 1.5, which gave a list at
    least as long as the thread count one buffer a thread. The longest line
    of the 13,071 ``edges.jsonl`` files in the copied corpora (1.9 GB) is
    960 bytes, and of their ``session_events.jsonl`` files 8,913 bytes, so in
    practice the bound is DuckDB's default.

    A file that fits under the floor with its headroom can't hold a longer
    line, so only a larger file is read, once, to find its longest line
    (:func:`~atif_duck.infrastructure.stored_artifacts.longest_line`). The
    same headroom, floor and cap apply.
    """
    longest = 0
    for path in paths:
        size = decoded_size(path)
        if _bounded(size) > _OBJECT_SIZE_FLOOR:
            size = longest_line(path)
        longest = max(longest, size)
    return _bounded(longest)


# Explicit projection for ``v_raw_trajectories``.
#
# ATIF-v1.7 ``Trajectory`` is ``extra='forbid'``, so the top level is a
# closed set; we project exactly what the views touch. ``steps`` stays
# ``JSON[]`` (not a deep STRUCT) because Step.message is a union
# (str | ContentPart[]) and Step.extra / metrics.extra are free-form —
# a STRUCT projection would force one shape and silently null the other.
_TRAJECTORY_COLUMNS: dict[str, str] = {
    "schema_version": "VARCHAR",
    "session_id": "VARCHAR",
    "trajectory_id": "VARCHAR",
    "agent": "STRUCT(name VARCHAR, version VARCHAR, model_name VARCHAR, extra JSON)",
    "steps": "JSON[]",
    "final_metrics": (
        "STRUCT(total_prompt_tokens BIGINT, total_completion_tokens BIGINT, "
        "total_cached_tokens BIGINT, total_cost_usd DOUBLE, total_steps BIGINT, "
        "extra JSON)"
    ),
    "extra": "JSON",
}

# The explicit ``read_json`` projections for ``v_raw_edges``,
# ``v_raw_loss_reports`` and ``v_raw_meta`` live in
# :mod:`atif_duck.domain.raw_readers`, beside the lake tables derived from them.
_EDGE_COLUMNS: dict[str, str] = EDGE_COLUMNS
_LOSS_REPORT_COLUMNS: dict[str, str] = LOSS_REPORT_COLUMNS
_META_COLUMNS: dict[str, str] = META_COLUMNS


def _typed_empty(columns: Sequence[tuple[str, str]]) -> SqlFragment:
    """A zero-row SELECT carrying the declared column names and types."""
    projected = ", ".join(f"CAST(NULL AS {sql_type}) AS {name}" for name, sql_type in columns)
    return SqlFragment(f"SELECT {projected} WHERE false")


def _typed_parquet_select(reader: str, columns: Sequence[tuple[str, str]]) -> SqlFragment:
    """SELECT the declared columns, cast to their declared types, from a parquet reader.

    ``reader`` is one of the ``_RAW_*_PARQUET_TABLE`` names bound by
    :func:`_bind_parquet_reader`; the paths themselves never appear here. The
    casts are belt and braces: the producer wrote these exact types, and a
    ``UNION ALL`` against the JSON branch needs both sides to agree on every
    column, so the declared type is asserted here rather than inferred from
    the first file.
    """
    projected = ", ".join(f"CAST({name} AS {sql_type}) AS {name}" for name, sql_type in columns)
    return SqlFragment(f"SELECT {projected} FROM {reader}")  # noqa: S608  # nosec B608 - reader is a module constant; columns are catalog constants


def _union_or_empty(
    branches: Sequence[SqlFragment], columns: Sequence[tuple[str, str]]
) -> SqlFragment:
    """Join the present source branches, or an empty typed relation if none is."""
    return SqlFragment("\nUNION ALL\n".join(branches)) if branches else _typed_empty(columns)


def _json_steps_select() -> SqlFragment:
    """The JSON path's ``steps`` projection over ``v_raw_trajectories_json``."""
    return SqlFragment(
        f"SELECT t.session_id_path AS session_id,\n    {render(step_columns(WHOLE_STEP))}\n"  # nosec B608 - projection constants over a module-constant table
        f"FROM {_RAW_TRAJECTORIES_JSON_TABLE} t, UNNEST(t.steps) AS s(step)"
    )


#: The canonical columns of ``v_raw_tool_calls`` as the per-session readers
#: fill them: an ATIF v1 trajectory holds no canonical overlay.
_NO_CANONICAL: SqlFragment = SqlFragment(
    ", ".join(
        f"CAST(NULL AS {sql_type}) AS {name}" for name, sql_type in TOOL_CALL_CANONICAL_COLUMNS
    )
)


def _json_tool_calls_select() -> SqlFragment:
    """The JSON path's ``tool_calls`` projection.

    The inner query narrows each step to (ids, ts, calls list) BEFORE the
    second UNNEST: a step's JSON string is megabytes on harbor trajectories
    that inline subagent sidechains, and unnesting it directly replicates
    that string once per tool call.
    """
    return SqlFragment(
        f"SELECT session_id, step_id, ts, {render(CALL_COLUMNS)}, {_NO_CANONICAL}\n"  # noqa: S608  # nosec B608 - constants only
        "FROM (\n"
        f"    SELECT t.session_id_path AS session_id, {render(step_key_columns(WHOLE_STEP))},\n"
        f"           {WHOLE_STEP.json('tool_calls', '[*]')} AS calls\n"
        f"    FROM {_RAW_TRAJECTORIES_JSON_TABLE} t, UNNEST(t.steps) AS s(step)\n"
        f"    WHERE {WHOLE_STEP.json('tool_calls')} IS NOT NULL\n"
        ") step_calls, UNNEST(calls) AS c(call)"
    )


def _json_tool_results_select() -> SqlFragment:
    """The JSON path's ``tool_results`` projection (same early narrowing)."""
    return SqlFragment(
        f"SELECT session_id, step_id, ts, {render(RESULT_COLUMNS)}\n"  # noqa: S608  # nosec B608 - constants only
        "FROM (\n"
        f"    SELECT t.session_id_path AS session_id, {render(step_key_columns(WHOLE_STEP))},\n"
        f"           {WHOLE_STEP.json('observation', '.results[*]')} AS results\n"
        f"    FROM {_RAW_TRAJECTORIES_JSON_TABLE} t, UNNEST(t.steps) AS s(step)\n"
        f"    WHERE {WHOLE_STEP.json('observation', '.results')} IS NOT NULL\n"
        ") step_results, UNNEST(results) AS r(res)"
    )


def _events_json_select() -> SqlFragment:
    """The JSON path's ``session_events`` rows over ``v_raw_session_events_json``."""
    return SqlFragment(
        f"SELECT {_catalog_columns('session_events')} FROM {_RAW_SESSION_EVENTS_JSON_TABLE}"  # noqa: S608  # nosec B608 - catalog columns over a module-constant table
    )


def _register_events_json(con: duckdb.DuckDBPyConnection, paths: Sequence[Path]) -> None:
    """Parse the JSON-path sessions' ``session_events.jsonl`` into a TEMP TABLE.

    ``read_json_objects`` hands each line over whole as the ``ev`` JSON value,
    so the typed columns come from :data:`EVENT_COLUMNS`, the same expressions
    the columnar producer applies, and the two sources agree byte for byte.
    The file list is the statement's one parameter.
    """
    bound = _line_size_bound(paths)
    con.execute(
        f"""
        CREATE OR REPLACE TEMP TABLE {_RAW_SESSION_EVENTS_JSON_TABLE} AS
        SELECT regexp_extract(filename, '/sessions/([^/]+)/session_events\\.jsonl(\\.zst)?$', 1)
                   AS session_id,
               {render(EVENT_COLUMNS)}
        FROM (
            SELECT json AS ev, filename
            FROM read_json_objects(
                ?,
                format='newline_delimited',
                filename=true,
                maximum_object_size={int(bound)}
            )
        );
        """,  # noqa: S608  # nosec B608 - file list is a bound parameter; table and projections are constants; the bound is an int
        [[str(path) for path in paths]],
    )
    logger.debug(
        "Registered {} over {} session_events.jsonl file(s)",
        _RAW_SESSION_EVENTS_JSON_TABLE,
        len(paths),
    )


#: ``v_raw_trajectories`` columns, in order: the trajectory's top-level
#: members minus ``steps``, plus the two path-derived keys (the ``corpus``
#: column the union view appends is not part of either branch).
_TRAJECTORY_RELATION_COLUMNS: tuple[tuple[str, str], ...] = TRAJECTORY_RELATION_COLUMNS


def _json_trajectories_select() -> SqlFragment:
    names = ", ".join(name for name, _ in _TRAJECTORY_RELATION_COLUMNS)
    return SqlFragment(f"SELECT {names} FROM {_RAW_TRAJECTORIES_JSON_TABLE}")  # noqa: S608  # nosec B608 - constants only


def _columnar_trajectories_select() -> SqlFragment:
    """``session.parquet`` rows in ``v_raw_trajectories`` shape.

    ``trajectory_path`` is the logical ATIF document path
    (``<sessions_dir>/<id>/trajectory.json``), the value the JSON branch
    reports too, so the ``sessions`` view's path column reads the same
    whichever branch produced the row and whether the document is stored
    compressed. The sessions directory comes from the one-row
    :data:`_RAW_SESSIONS_DIR_TABLE`, filled by bound parameter, so the corpus
    root never has to be spliced into the statement, and a session whose
    parquet the lake loader staged outside the corpus still names its own
    document.
    """
    casts = ", ".join(
        f"CAST({name} AS {sql_type}) AS {name}"
        for name, sql_type in SESSION_COLUMNS
        if name != "session_id_path"
    )
    path_expr = (
        f"(SELECT sessions_dir FROM {_RAW_SESSIONS_DIR_TABLE}) || '/' || session_id_path "  # noqa: S608  # nosec B608 - module constant
        f"|| '/{TRAJECTORY_JSON}'"
    )
    return SqlFragment(
        f"SELECT {casts}, {path_expr} AS trajectory_path, session_id_path "  # noqa: S608  # nosec B608 - catalog constants over a module-constant reader
        f"FROM {_RAW_SESSIONS_PARQUET_TABLE}"
    )


def _render_columns_clause(columns: dict[str, str]) -> SqlFragment:
    """Render a ``columns={...}`` clause body for ``read_json``.

    Keys are bare DuckDB identifiers (no quoting); values are SQL type
    strings wrapped in single quotes. Both halves come from code-side
    constants — never user input — so escaping is defensive only.
    """
    return SqlFragment(", ".join(f"{name}: {sql_literal(typ)}" for name, typ in columns.items()))


def _catalog_columns(view_name: str) -> SqlFragment:
    """The catalog's column names for ``view_name``, comma-joined in catalog order."""
    return SqlFragment(", ".join(name for name, _ in VIEW_SCHEMA[view_name]))


def _bind_parquet_reader(
    con: duckdb.DuckDBPyConnection,
    reader: str,
    paths: Sequence[Path],
    *,
    with_filename: bool = False,
) -> None:
    """Register ``reader`` as a lazy ``read_parquet`` relation over ``paths``.

    ``CREATE VIEW ... read_parquet(?)`` is refused ("this type of statement
    can't be prepared"), so the file list goes through the connection's own
    ``read_parquet`` relation API, which takes it as a Python value, and that
    relation is registered as the view. It plans as the same ``PARQUET_SCAN``
    a hand-written view would (projection and filter pushdown included) and
    opens the files per query, not at registration. Measured on the 300
    session panel corpus it matches the inlined-literal view on both wall
    time and peak memory; a relation built from ``sql("... read_parquet(?)",
    params=...)`` instead did NOT (about 3x the memory), so that shape is
    deliberately not used here.
    """
    files = [str(path) for path in paths]
    con.read_parquet(files, filename=with_filename).create_view(reader, replace=True)


# ---------------------------------------------------------------------------
# Raw readers
# ---------------------------------------------------------------------------


def _gate_session_dirs(
    con: duckdb.DuckDBPyConnection,
    sessions_dir: Path,
    wanted: Collection[str] | None = None,
) -> tuple[str, ...]:
    """Apply the two per-directory gates; return the names the boundary rejected.

    Walks ``sessions_dir`` once, right after ``v_raw_meta`` is read and
    before any per-session path is built:

    * A directory whose name fails the session id boundary
      (:mod:`atif_duck.domain.session_id`) is REJECTED: its row is deleted
      from ``v_raw_meta`` (by bound parameter, so the offending name is data
      even here), which keeps it out of every other reader through the meta
      gate and out of :func:`_split_sources`, and it is logged once. A corpus
      an older version wrote may hold such a dir; it is reported in
      :attr:`RawSources.rejected_session_ids` and never read.
    * A well-named directory without a ``meta.json`` is INCOMPLETE (torn
      writer, partial cleanup). The meta gate already excludes it; this makes
      the exclusion OBSERVABLE, because a session silently missing from
      ``sessions`` is much harder to diagnose than a logged skip.
    """
    if not sessions_dir.is_dir():
        return ()
    # The one interpolation is the module constant _RAW_META_TABLE.
    rows = con.execute(f"SELECT session_id_path FROM {_RAW_META_TABLE}").fetchall()  # noqa: S608  # nosec B608 - module constant
    with_meta = {row[0] for row in rows}
    rejected: list[str] = []
    # A filtered registration is handed names rather than a listing; either
    # way a name is checked before it becomes a path.
    names = (
        sorted(entry.name for entry in sessions_dir.iterdir() if entry.is_dir())
        if wanted is None
        else sorted(set(wanted))
    )
    for name in names:
        rejection = session_id_rejection(name)
        if rejection is not None:
            logger.warning(
                "Rejecting session dir {!r} ({}); nothing from it is registered", name, rejection
            )
            con.execute(f"DELETE FROM {_RAW_META_TABLE} WHERE session_id_path = ?", [name])  # noqa: S608  # nosec B608 - module constant; the name is bound
            rejected.append(name)
            continue
        session_dir = sessions_dir / name
        if name not in with_meta and session_dir.is_dir():
            logger.warning(
                "Skipping incomplete session dir {} (no meta.json — "
                "crashed writer or partial cleanup); excluded from all views",
                session_dir,
            )
    return tuple(sorted(rejected))


def _split_sources(
    con: duckdb.DuckDBPyConnection, sessions_dir: Path, *, use_session_parquet: bool = True
) -> tuple[list[str], dict[str, Path], dict[str, Path]]:
    """Partition the meta-bearing sessions: columnar ids, ``{JSON id: trajectory file}``, ``{id: v2 document}``.

    A session is columnar when :func:`session_has_columnar` says so (and
    ``use_session_parquet`` is on); every other session with a stored
    trajectory (``trajectory.json.zst`` or ``trajectory.json``) is JSON. A
    session stored as an ATIF v2 trajectories document
    (``trajectory.atif.jsonl``, what ``atif-sql ingest`` writes) is the third
    kind: no per-session reader parses it, so it is read only where the
    caller stages it (the lake loader). A meta-bearing dir with no readable
    source is skipped with a warning rather than failing the whole
    registration: ``read_json`` over an explicit path list errors on one
    missing file, and one broken session must not take the corpus offline.

    Runs after :func:`_gate_session_dirs`, so every id read here has passed
    the session id boundary and may become a path component.
    """
    # The one interpolation is the module constant _RAW_META_TABLE plus the
    # contract's meta key.
    rows = con.execute(
        f"SELECT session_id_path, {META_COLUMNAR_KEY} FROM {_RAW_META_TABLE} ORDER BY 1"  # noqa: S608  # nosec B608 - module constants
    ).fetchall()
    columnar_ids: list[str] = []
    json_ids: dict[str, Path] = {}
    document_ids: dict[str, Path] = {}
    for session_id, columnar_schema in rows:
        session_dir = sessions_dir / str(session_id)
        document = stored_artifact(session_dir, TRAJECTORY_ATIF_JSONL)
        if document is not None:
            document_ids[str(session_id)] = document
            continue
        if use_session_parquet and session_has_columnar(session_dir, columnar_schema):
            columnar_ids.append(str(session_id))
            continue
        trajectory = stored_artifact(session_dir, TRAJECTORY_JSON)
        if trajectory is not None:
            json_ids[str(session_id)] = trajectory
        else:
            logger.warning(
                "Skipping session dir {} (meta.json present but no readable "
                "trajectory or columnar artifacts); excluded from all views",
                session_dir,
            )
    return columnar_ids, json_ids, document_ids


def _bind_spine(
    con: duckdb.DuckDBPyConnection, corpus_root: Path, spine_dirs: Mapping[str, Path]
) -> list[Path]:
    """Bind the raw spine relations over the staged sessions' parquet; return the files they open.

    Each relation is the table's columns, the session key, then ``corpus``
    (:mod:`atif_duck.domain.spine`). With no staged session every relation is
    bound empty and typed, so the catalog's ``atif_*`` views bind on a
    connection that reads no lake.
    """
    opened: list[Path] = []
    for name in SPINE_TABLE_NAMES:
        table = SPINE_TABLES[name]
        reader = f"{table.relation}_parquet"
        columns = (*table.columns, (SESSION_ID_PATH, "VARCHAR"))
        if spine_dirs:
            paths = [spine_dirs[sid] / table.staged_filename for sid in sorted(spine_dirs)]
            _bind_parquet_reader(con, reader, paths)
            opened.extend(paths)
            body = _typed_parquet_select(reader, columns)
        else:
            con.execute(f"DROP VIEW IF EXISTS {reader};")
            body = _typed_empty(columns)
        con.execute(
            f"CREATE OR REPLACE VIEW {table.relation} AS\n{_with_corpus(body, corpus_root)};"
        )  # nosec B608 - constants only; the corpus is a sql_literal
    return opened


def _typed_empty_table(
    con: duckdb.DuckDBPyConnection, table: str, columns: Sequence[tuple[str, str]]
) -> None:
    """Create ``table`` as a zero-row TEMP TABLE of ``columns`` (a filtered pass found no file)."""
    con.execute(f"CREATE OR REPLACE TEMP TABLE {table} AS {_typed_empty(columns)};")  # nosec B608 - module constant over catalog constants


def _json_reader_columns(columns: dict[str, str], path_column: str) -> tuple[tuple[str, str], ...]:
    """What ``SELECT *, filename AS <path>, <key>`` over a ``read_json(filename=true)`` yields."""
    return (
        *columns.items(),
        ("filename", "VARCHAR"),
        (path_column, "VARCHAR"),
        ("session_id_path", "VARCHAR"),
    )


def _existing(paths: Iterable[Path]) -> list[str]:
    return [str(path) for path in paths if path.is_file()]


def register_raw(
    con: duckdb.DuckDBPyConnection,
    corpus_root: Path,
    *,
    session_ids: Collection[str] | None = None,
    use_session_parquet: bool = True,
    stage_columnar: Callable[[Sequence[str]], Mapping[str, Path]] | None = None,
) -> RawSources:
    """Create the raw readers over ``corpus_root``.

    ``v_raw_meta`` / ``v_raw_edges`` / ``v_raw_loss_reports`` are TEMP TABLEs
    over ``read_json`` of the CONTRACT corpus layout
    ``<corpus_root>/sessions/<session_id>/...``, with ``session_id_path``
    derived from the directory component via regexp over ``filename``. Each
    glob or file list is ONE bound parameter, never statement text. (Meta and
    loss reports go through a glob rather than an explicit file list because
    DuckDB reads 300 small files about twice as fast through a glob; the cost
    is that a corpus root containing a glob metacharacter such as ``[`` or a
    backslash is not readable, which was already so. Edges are a list of each
    session's stored file, since the file may carry either spelling.)

    ``v_raw_trajectories`` / ``v_raw_steps`` / ``v_raw_tool_calls`` /
    ``v_raw_tool_results`` are VIEWs that union up to two sources, chosen
    per session by :func:`_split_sources`: the session's parquet artifacts
    (read lazily through the ``_RAW_*_PARQUET_TABLE`` readers, each a
    ``read_parquet`` relation over a Python file list, no JSON touched at
    query time) or its ``trajectory.json`` (parsed once into the TEMP TABLE
    ``v_raw_trajectories_json`` from a bound file list and unnested per
    query, as every version before the columnar artifacts did). A corpus
    with no columnar session registers exactly as before; a corpus with no
    JSON session never opens a ``trajectory.json``. ``v_raw_trajectories``
    ends with a ``corpus`` column: the corpus directory's name, the same
    value the lake stores, so the ``sessions`` view names its corpus on
    either path.

    STORED NAMES: ``trajectory.json``, ``edges.jsonl`` and
    ``session_events.jsonl`` may each be stored as ``<name>.zst``
    (:mod:`atif_duck.domain.artifacts`); each session's stored file is
    resolved once and DuckDB decompresses it. Their path columns
    (``trajectory_path``, ``edges_path``) name the logical artifact either
    way.

    TORN-SET GUARD: ``meta.json`` is written last by the corpus writer, so
    its presence marks a session dir as complete. Every other reader is
    restricted to meta-bearing session dirs (the JSON path list is built
    from ``v_raw_meta``; edges and loss use a semi-join), so a session dir
    missing its meta (crashed writer) contributes nothing to any view
    instead of a partial artifact set.

    SESSION ID BOUNDARY: a session dir whose name fails
    :mod:`atif_duck.domain.session_id` is removed from ``v_raw_meta`` by
    :func:`_gate_session_dirs` before any per-session path is built, so the
    meta gate excludes it everywhere. A corpus an older version wrote may
    hold such a dir; it is logged once and reported, never read.

    Parameters
    ----------
    con
        Open DuckDB connection.
    corpus_root
        Materialized corpus root (the directory containing ``sessions/``).
    session_ids
        Register only these sessions (the lake writer loads a batch at a
        time). The globs become explicit lists of the files that exist, and a
        batch with no complete session registers every relation empty rather
        than failing. ``None`` (the default) registers the whole corpus.
    use_session_parquet
        Read a session from its own parquet artifacts when they're current
        (the default). ``False`` ignores them, so every session is read from
        its trajectory: ``corpus slim`` verifies the lake that way before it
        deletes them.
    stage_columnar
        Called once with the id of every session that has a stored
        trajectory or document; returns ``{id: directory}`` for each one it
        staged: the five spine parquet files
        (:mod:`atif_duck.infrastructure.spine_stage`) and, for a session
        stored as an ATIF v1 trajectory, ``session_events.parquet``. The lake
        loader passes one: parsing a large trajectory in DuckDB needs far
        more than the writer's memory cap. With a stager no session is read
        through DuckDB's JSON reader or from parquet of its own: the raw
        spine relations hold the staged rows, ``v_raw_trajectories``,
        ``v_raw_steps``, ``v_raw_tool_calls`` and ``v_raw_tool_results`` are
        the compatibility ``SELECT``s over them
        (:mod:`atif_duck.domain.compat`), and a session the stager did not
        return is removed from ``v_raw_meta``, which keeps it out of every
        relation: a load never holds half of a session it could not stage.

    Returns
    -------
    RawSources
        Which sessions took which path, every parquet the views open at
        query time (for the sandbox's file allowlist), and the rejected names.

    Raises
    ------
    duckdb.Error
        If any DDL fails (including an empty/absent corpus on an unfiltered
        pass — ``read_json`` errors on a glob with zero matches, which is the
        honest failure mode for "nothing materialized yet"). Logged via
        ``logger.exception`` before re-raise.
    """
    sessions_dir = corpus_root / "sessions"
    wanted = None if session_ids is None else sorted(set(session_ids))
    # A filtered pass names its files. Every id is checked against the
    # boundary before it becomes a path, and only files that exist are
    # listed, because read_json errors on one missing file in a list.
    wanted_ok = [sid for sid in wanted or () if session_id_rejection(sid) is None]
    meta_source: str | list[str] = (
        str(sessions_dir / "*" / "meta.json")
        if wanted is None
        else _existing(sessions_dir / sid / "meta.json" for sid in wanted_ok)
    )

    # meta.json is written LAST by atif-corpus — its presence marks a
    # session dir as COMPLETE. The edges and loss readers are restricted to
    # meta-bearing session dirs via this semi-join predicate, so a torn
    # session dir (crashed writer, partial cleanup) is invisible to every
    # view rather than surfacing a partial artifact set.
    # The one interpolation is the module constant _RAW_META_TABLE.
    meta_gate = f"session_id_path IN (SELECT session_id_path FROM {_RAW_META_TABLE})"  # noqa: S608  # nosec B608 - module constant

    try:
        # meta FIRST: every other reader derives from it. The glob (or file
        # list) is the statement's one parameter.
        if meta_source:
            con.execute(
                f"""
                CREATE OR REPLACE TEMP TABLE {_RAW_META_TABLE} AS
                SELECT *,
                       filename AS meta_path,
                       regexp_extract(filename, '/sessions/([^/]+)/meta\\.json$', 1)
                           AS session_id_path
                FROM read_json(
                    ?,
                    format='auto',
                    filename=true,
                    columns={{{_render_columns_clause(_META_COLUMNS)}}}
                );
                """,  # noqa: S608  # nosec B608 - glob is a bound parameter; table and columns are constants
                [meta_source],
            )
        else:
            _typed_empty_table(
                con, _RAW_META_TABLE, _json_reader_columns(_META_COLUMNS, "meta_path")
            )
        logger.debug("Registered {} from {}", _RAW_META_TABLE, "glob" if wanted is None else "list")
        rejected = _gate_session_dirs(con, sessions_dir, wanted)

        # A caller that stages wants every session's spine rows, so a
        # session's own parquet (which holds none) is not read then.
        columnar_ids, json_trajectories, documents = _split_sources(
            con,
            sessions_dir,
            use_session_parquet=use_session_parquet and stage_columnar is None,
        )
        columnar_dirs = {sid: sessions_dir / sid for sid in columnar_ids}
        spine_dirs: dict[str, Path] = {}
        event_dirs: dict[str, Path] = {}
        unstaged: list[str] = []
        if stage_columnar is not None:
            handed = [*json_trajectories, *documents]
            staged = dict(stage_columnar(handed)) if handed else {}
            for sid, directory in staged.items():
                if not all(path.is_file() for path in staged_spine_paths(directory)):
                    continue
                spine_dirs[sid] = directory
                if (directory / SESSION_EVENTS_PARQUET).is_file():
                    event_dirs[sid] = directory
            unstaged = sorted(set(handed) - set(spine_dirs))
            if unstaged:
                # The meta gate keeps a session out of every other reader, so
                # this one delete leaves nothing of an unstaged session behind.
                con.execute(
                    f"DELETE FROM {_RAW_META_TABLE} "  # noqa: S608  # nosec B608 - module constant; the names are bound
                    "WHERE session_id_path IN (SELECT unnest(?::VARCHAR[]))",
                    [unstaged],
                )
            json_trajectories = {}
        elif documents:
            logger.warning(
                "{} session(s) are stored as ATIF v2 documents and are read through the lake "
                "only (run `atif-sql lake rebuild`); excluded from this registration",
                len(documents),
            )
        json_ids = list(json_trajectories)
        logger.info(
            "register_raw: {} session(s) read from columnar artifacts, {} from their "
            "trajectory, {} from staged files ({} not staged)",
            len(columnar_ids),
            len(json_ids),
            len(spine_dirs),
            len(unstaged),
        )
        con.execute(
            f"CREATE OR REPLACE TEMP TABLE {_RAW_SESSIONS_DIR_TABLE} AS "  # nosec B608 - module constant; the directory is a bound parameter
            "SELECT CAST(? AS VARCHAR) AS sessions_dir",
            [str(sessions_dir)],
        )

        trajectory_branches: list[SqlFragment] = []
        steps_branches: list[SqlFragment] = []
        calls_branches: list[SqlFragment] = []
        results_branches: list[SqlFragment] = []
        events_branches: list[SqlFragment] = []
        lazy_paths: list[Path] = _bind_spine(con, corpus_root, spine_dirs)

        parquet_readers: tuple[tuple[str, str, bool], ...] = (
            (_RAW_SESSIONS_PARQUET_TABLE, SESSION_PARQUET, True),
            (_RAW_STEPS_PARQUET_TABLE, STEPS_PARQUET, False),
            (_RAW_TOOL_CALLS_PARQUET_TABLE, TOOL_CALLS_PARQUET, False),
            (_RAW_TOOL_RESULTS_PARQUET_TABLE, TOOL_RESULTS_PARQUET, False),
            (_RAW_SESSION_EVENTS_PARQUET_TABLE, SESSION_EVENTS_PARQUET, False),
        )
        if columnar_ids:
            for reader, artifact, with_filename in parquet_readers:
                paths = [columnar_dirs[sid] / artifact for sid in columnar_ids]
                _bind_parquet_reader(con, reader, paths, with_filename=with_filename)
                lazy_paths.extend(paths)
            trajectory_branches.append(_columnar_trajectories_select())
            steps_branches.append(
                _typed_parquet_select(_RAW_STEPS_PARQUET_TABLE, VIEW_SCHEMA["steps"])
            )
            calls_branches.append(
                SqlFragment(
                    f"SELECT *, {_NO_CANONICAL} FROM ("  # noqa: S608  # nosec B608 - constants only
                    f"{_typed_parquet_select(_RAW_TOOL_CALLS_PARQUET_TABLE, VIEW_SCHEMA['tool_calls'])})"
                )
            )
            results_branches.append(
                _typed_parquet_select(_RAW_TOOL_RESULTS_PARQUET_TABLE, VIEW_SCHEMA["tool_results"])
            )
            events_branches.append(
                _typed_parquet_select(
                    _RAW_SESSION_EVENTS_PARQUET_TABLE, VIEW_SCHEMA["session_events"]
                )
            )
        else:
            # A connection re-registered after every columnar session lost
            # its artifacts must not keep the previous generation's readers.
            for reader, _, _ in parquet_readers:
                con.execute(f"DROP VIEW IF EXISTS {reader};")
        if event_dirs:
            # A staged ATIF v1 session's events: the one staged file that is
            # not a spine table.
            paths = [event_dirs[sid] / SESSION_EVENTS_PARQUET for sid in sorted(event_dirs)]
            _bind_parquet_reader(con, _RAW_SESSION_EVENTS_PARQUET_TABLE, paths)
            lazy_paths.extend(paths)
            events_branches.append(
                _typed_parquet_select(
                    _RAW_SESSION_EVENTS_PARQUET_TABLE, VIEW_SCHEMA["session_events"]
                )
            )

        if json_ids:
            # One trajectory document per file -> format='auto' (NOT NDJSON).
            # The explicit projection keeps `steps` as a lazy JSON[] column.
            # An explicit path list rather than a glob: the glob would parse
            # the columnar sessions' trajectory.json too, which is the cost
            # this whole arrangement exists to avoid. The list is the
            # statement's one parameter.
            # A compressed document is decompressed by the reader (detected
            # from the .zst suffix, per file); trajectory_path drops the
            # suffix so it names the logical document either way.
            trajectory_paths = [json_trajectories[sid] for sid in json_ids]
            json_files = [str(path) for path in trajectory_paths]
            trajectory_bound = _object_size_bound(trajectory_paths)
            con.execute(
                f"""
                CREATE OR REPLACE TEMP TABLE {_RAW_TRAJECTORIES_JSON_TABLE} AS
                SELECT *,
                       regexp_replace(filename, '\\.zst$', '') AS trajectory_path,
                       regexp_extract(filename, '/sessions/([^/]+)/trajectory\\.json(\\.zst)?$', 1)
                           AS session_id_path
                FROM read_json(
                    ?,
                    format='auto',
                    filename=true,
                    columns={{{_render_columns_clause(_TRAJECTORY_COLUMNS)}}},
                    maximum_object_size={int(trajectory_bound)}
                );
                """,  # noqa: S608  # nosec B608 - file list is a bound parameter; table/columns are constants; the bound is an int
                [json_files],
            )
            logger.debug(
                "Registered {} over {} trajectory.json file(s)",
                _RAW_TRAJECTORIES_JSON_TABLE,
                len(json_ids),
            )
            trajectory_branches.append(_json_trajectories_select())
            steps_branches.append(_json_steps_select())
            calls_branches.append(_json_tool_calls_select())
            results_branches.append(_json_tool_results_select())
        else:
            # A connection re-registered after every session gained its
            # artifacts must not keep the previous generation's parsed JSON.
            con.execute(f"DROP TABLE IF EXISTS {_RAW_TRAJECTORIES_JSON_TABLE};")

        # A JSON-path session's events come from its session_events.jsonl
        # (stored compressed or plain). A session materialized before that
        # artifact existed has none and contributes no rows; an empty one (no
        # kept records) is skipped here rather than handed to the reader.
        event_files = [
            path
            for path in (
                stored_artifact(sessions_dir / sid, SESSION_EVENTS_JSONL) for sid in json_ids
            )
            if path is not None and decoded_size(path) > 0
        ]
        if event_files:
            _register_events_json(con, event_files)
            events_branches.append(_events_json_select())
        else:
            con.execute(f"DROP TABLE IF EXISTS {_RAW_SESSION_EVENTS_JSON_TABLE};")

        for table, branches, columns in (
            (_RAW_TRAJECTORIES_TABLE, trajectory_branches, _TRAJECTORY_RELATION_COLUMNS),
            (_RAW_STEPS_TABLE, steps_branches, VIEW_SCHEMA["steps"]),
            (_RAW_TOOL_CALLS_TABLE, calls_branches, RAW_COMPAT_COLUMNS[RAW_TOOL_CALLS]),
            (_RAW_TOOL_RESULTS_TABLE, results_branches, VIEW_SCHEMA["tool_results"]),
            (_RAW_SESSION_EVENTS_TABLE, events_branches, VIEW_SCHEMA["session_events"]),
        ):
            # Table names are module constants; every branch is built above
            # from catalog constants over module-constant readers.
            if stage_columnar is not None and table in LAKE_READER_COMPAT_SQL:
                # With a stager the four relations are what the lake's reader
                # binds: SELECTs over the staged spine rows, the trajectories
                # one ending with the row's own corpus.
                body = LAKE_READER_COMPAT_SQL[table]
            else:
                body = _union_or_empty(branches, columns)
                if table == _RAW_TRAJECTORIES_TABLE:
                    body = _with_corpus(body, corpus_root)
            con.execute(f"CREATE OR REPLACE VIEW {table} AS\n{body};")  # nosec B608 - constants only
            logger.debug("Registered {} ({} source branch(es))", table, len(branches))

        # edges.jsonl is one line per RAW record -> newline_delimited.
        # The record's own `source_file` (the raw transcript path) is kept;
        # the edges.jsonl path itself is aliased to `edges_path`, without the
        # .zst suffix a compressed file carries. A list of each complete
        # session's stored file rather than a glob: a glob per spelling would
        # fail on the one with no match, and would read a session caught
        # mid-slim twice.
        meta_ids = [
            str(row[0])
            for row in con.execute(
                f"SELECT session_id_path FROM {_RAW_META_TABLE} ORDER BY 1"  # noqa: S608  # nosec B608 - module constant
            ).fetchall()
        ]
        edge_paths = [
            path
            for path in (stored_artifact(sessions_dir / sid, EDGES_JSONL) for sid in meta_ids)
            if path is not None
        ]
        edges_source: list[str] = [str(path) for path in edge_paths]
        edges_bound = _line_size_bound(edge_paths)
        if wanted is None:
            # A corpus of ingested documents holds no loss report (nothing was
            # converted), and ``read_json`` fails on a glob that matches nothing.
            has_report = next(sessions_dir.glob("*/loss_report.json"), None) is not None
            loss_source: str | list[str] = (
                str(sessions_dir / "*" / "loss_report.json") if has_report else []
            )
        else:
            loss_source = _existing(sessions_dir / sid / "loss_report.json" for sid in wanted_ok)
        if edges_source:
            con.execute(
                f"""
                CREATE OR REPLACE TEMP TABLE {_RAW_EDGES_TABLE} AS
                SELECT * FROM (
                    SELECT *,
                           regexp_replace(filename, '\\.zst$', '') AS edges_path,
                           regexp_extract(filename, '/sessions/([^/]+)/edges\\.jsonl(\\.zst)?$', 1)
                               AS session_id_path
                    FROM read_json(
                        ?,
                        format='newline_delimited',
                        filename=true,
                        columns={{{_render_columns_clause(_EDGE_COLUMNS)}}},
                        maximum_object_size={int(edges_bound)}
                    )
                ) WHERE {meta_gate};
                """,  # noqa: S608  # nosec B608 - file list is a bound parameter; table/columns/gate are constants; the bound is an int
                [edges_source],
            )
        else:
            _typed_empty_table(
                con, _RAW_EDGES_TABLE, _json_reader_columns(_EDGE_COLUMNS, "edges_path")
            )
        logger.debug("Registered {}", _RAW_EDGES_TABLE)

        if loss_source:
            con.execute(
                f"""
                CREATE OR REPLACE TEMP TABLE {_RAW_LOSS_REPORTS_TABLE} AS
                SELECT * FROM (
                    SELECT *,
                           filename AS report_path,
                           regexp_extract(filename, '/sessions/([^/]+)/loss_report\\.json$', 1)
                               AS session_id_path
                    FROM read_json(
                        ?,
                        format='auto',
                        filename=true,
                        columns={{{_render_columns_clause(_LOSS_REPORT_COLUMNS)}}}
                    )
                ) WHERE {meta_gate};
                """,  # noqa: S608  # nosec B608 - glob is a bound parameter; table/columns/gate are constants
                [loss_source],
            )
        else:
            _typed_empty_table(
                con,
                _RAW_LOSS_REPORTS_TABLE,
                _json_reader_columns(_LOSS_REPORT_COLUMNS, "report_path"),
            )
        logger.debug("Registered {}", _RAW_LOSS_REPORTS_TABLE)
    except Exception:
        # register-or-fail-loud — any DuckDB error must surface to the caller.
        logger.exception("Failed to register raw readers over {}", corpus_root)
        raise
    return RawSources(
        columnar_session_ids=tuple(columnar_ids),
        json_session_ids=tuple(json_ids),
        lazy_read_paths=tuple(lazy_paths),
        rejected_session_ids=rejected,
        staged_session_ids=tuple(sorted(spine_dirs)),
        spine_session_ids=tuple(sorted(spine_dirs)),
        unstaged_session_ids=tuple(unstaged),
    )


def _with_corpus(body: SqlFragment, corpus_root: Path) -> SqlFragment:
    """Append the ``corpus`` column (the corpus directory's name) to the trajectory rows.

    ``CREATE VIEW`` cannot be prepared, so the name enters the statement
    through :func:`sql_literal`, as ``ATTACH`` paths do.
    """
    return SqlFragment(
        f"SELECT *, {sql_literal(corpus_root.name)} AS {CORPUS_COLUMN} FROM (\n{body}\n)"  # noqa: S608  # nosec B608 - the constant-built union plus a sql_literal
    )


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------


def _spine_view_columns(table_name: str) -> SqlFragment:
    """A spine view's select list: the catalog's columns for it, the last two renamed."""
    table = SPINE_TABLES[table_name]
    names = [f'"{name}"' for name, _ in table.document_columns]
    names.extend((CORPUS_COLUMN, f"{SESSION_ID_PATH} AS {SPINE_SESSION_KEY_COLUMN}"))
    return SqlFragment(", ".join(names))


#: The file extension of a stored blob, over one ``images`` entry ``img``: the
#: one the entry states (an ATIF v1 session's does), else the one the
#: converter's blob store gives the entry's media type.
_BLOB_EXTENSION_SQL: SqlFragment = SqlFragment(
    "coalesce(json_extract_string(img, '$.extension'), "
    "CASE json_extract_string(img, '$.media_type') "
    + " ".join(
        f"WHEN {sql_literal(media_type)} THEN {sql_literal(extension)}"
        for media_type, extension in BLOB_EXTENSIONS.items()
    )
    + f" ELSE {sql_literal(BLOB_EXTENSION_FALLBACK)} END)"
)


def _is_extension(kind: str) -> SqlFragment:
    """A predicate over ``v_raw_tool_calls``: the call's overlay is atif-sql's ``kind``."""
    return SqlFragment(
        "coalesce(canonical_type = 'extension' AND "
        f"json_extract_string(canonical_payload, '$.namespace') = {sql_literal(extension_namespace(kind))}, "
        "false)"
    )


def register_views(con: duckdb.DuckDBPyConnection) -> None:
    """Create the business-level views on top of the raw readers.

    Must be called after :func:`register_raw`. Creates, in dependency order:
    ``steps``, ``sessions``, ``messages``, ``tool_calls``, ``tool_results``,
    ``todo_events``, ``todo_state_current``, ``subagent_spawns``,
    ``task_creations``, ``task_updates``, ``tasks_state_current``,
    ``skill_invocations``, ``skill_usage``, ``subagent_steps``,
    ``loss_reports``, ``session_events``.

    Parameters
    ----------
    con
        Open DuckDB connection with raw readers already registered.

    Raises
    ------
    duckdb.Error
        If any view DDL fails. Logged via ``logger.exception`` before
        re-raise.
    """
    try:
        # The ATIF v2 spine, one view per table, in upstream's column order
        # (:mod:`atif_duck.domain.spine`), then the corpus and the lake's key
        # for the session. They hold rows where the raw spine relations do:
        # on a connection that reads the lake. On the per-session path they
        # bind empty, so a query that names one runs and returns no row.
        for name in SPINE_TABLE_NAMES:
            table = SPINE_TABLES[name]
            con.execute(
                f"CREATE OR REPLACE VIEW {table.view} AS SELECT {_spine_view_columns(name)} "  # noqa: S608  # nosec B608 - spine constants over a module-constant relation
                f"FROM {table.relation};"
            )
            logger.debug("Registered view: {}", table.view)

        # One row per ATIF step, and the per-turn surface the contract names
        # ("messages-parity view name: steps"). The column expressions live
        # in :mod:`atif_duck.infrastructure.projections` (shared with the
        # columnar producer, so both sources agree byte for byte) and are
        # applied by register_raw when it builds ``v_raw_steps``; this view
        # pins the catalog's column order over that relation.
        con.execute(
            f"CREATE OR REPLACE VIEW steps AS SELECT {_catalog_columns('steps')} "  # noqa: S608  # nosec B608 - catalog columns over a module-constant table
            f"FROM {_RAW_STEPS_TABLE};"
        )
        logger.debug("Registered view: steps")

        # One row per materialized session. ``agent`` / ``agent_version`` come
        # from the trajectory's own ``agent`` struct, which harbor stamps per
        # adapter — ``claude-code`` with the Claude Code version, ``codex`` with
        # the codex-cli version. That is the ONE place the producing agent is
        # recorded inside an artifact, so every agent-aware query reads this
        # column rather than inferring the agent from a corpus path.
        #
        # cwd / git_branch come from the harbor adapter's ``agent.extra``; the
        # key differs per agent and both are read here because ``agent.extra``
        # is free-form: Claude Code writes LISTS in first-seen order (``cwds`` /
        # ``git_branches``) while Codex writes one ``cwd`` string and a ``git``
        # struct. A Claude Code session spanning two cwds reports the one it
        # started in; the later ones stay in ``agent.extra``.
        #
        # ``corpus`` names the corpus the session belongs to (the corpus
        # directory's name). Scoped to one corpus it is one value; over the
        # lake with every corpus attached it is how a query tells them apart.
        con.execute(
            """
            CREATE OR REPLACE VIEW sessions AS
            SELECT
                t.session_id_path                                     AS session_id,
                t.agent.name                                          AS agent,
                t.agent.version                                       AS agent_version,
                coalesce(
                    json_extract_string(t.agent.extra, '$.cwds[0]'),
                    json_extract_string(t.agent.extra, '$.cwd')
                )                                                     AS cwd,
                coalesce(
                    json_extract_string(t.agent.extra, '$.git_branches[0]'),
                    json_extract_string(t.agent.extra, '$.git.branch')
                )                                                     AS git_branch,
                s.started_at,
                s.ended_at,
                s.agent_steps,
                s.step_count,
                t.agent.model_name                                    AS model_name,
                t.final_metrics.total_cost_usd                        AS total_cost_usd,
                CAST(json_extract(t.final_metrics.extra, '$.reported_cost_usd') AS DOUBLE)
                                                                      AS reported_cost_usd,
                t.trajectory_path,
                t.corpus
            FROM v_raw_trajectories t
            LEFT JOIN (
                SELECT
                    session_id,
                    min(ts)                                    AS started_at,
                    max(ts)                                    AS ended_at,
                    count(*) FILTER (WHERE source = 'agent')   AS agent_steps,
                    count(*)                                   AS step_count
                FROM steps
                GROUP BY session_id
            ) s ON s.session_id = t.session_id_path;
            """
        )
        logger.debug("Registered view: sessions")

        # COMPAT view: uuid-keyed raw-record identity reconstructed from
        # edges.jsonl. The trajectory cannot provide this (fidelity gap 7:
        # harbor never lands the event uuid in Step.extra), so parent-chain
        # walks and per-record counts run against the census-derived edges.
        # ``type`` carries the raw record role (user/assistant/system/...);
        # a separate role column would be redundant with it.
        con.execute(
            """
            CREATE OR REPLACE VIEW messages AS
            SELECT
                uuid,
                parent_uuid,
                session_id_path AS session_id,
                ts,
                type,
                is_sidechain,
                coalesce(is_compact_summary, false) AS is_compact_summary,
                message_id,
                source_file
            FROM v_raw_edges;
            """
        )
        logger.debug("Registered view: messages")

        # One row per ToolCall in any step. The columns are renamed off the
        # ATIF field names: function_name -> tool_name, tool_call_id ->
        # tool_use_id, arguments -> tool_input. ``tool_input`` is an already
        # parsed JSON value, NOT a JSON string, so a query must not
        # json_extract it twice. Expressions: projections.CALL_COLUMNS.
        con.execute(
            f"CREATE OR REPLACE VIEW tool_calls AS SELECT {_catalog_columns('tool_calls')} "  # noqa: S608  # nosec B608 - catalog columns over a module-constant table
            f"FROM {_RAW_TOOL_CALLS_TABLE};"
        )
        logger.debug("Registered view: tool_calls")

        # One row per ObservationResult. ``source_call_id`` is ATIF's join
        # key back to the tool_calls array, surfaced under the SAME name
        # ``tool_use_id`` that ``tool_calls`` exposes, so the two views join
        # with `USING (tool_use_id)` and neither side needs a rename.
        # Expressions: projections.RESULT_COLUMNS.
        con.execute(
            f"CREATE OR REPLACE VIEW tool_results AS SELECT {_catalog_columns('tool_results')} "  # noqa: S608  # nosec B608 - catalog columns over a module-constant table
            f"FROM {_RAW_TOOL_RESULTS_TABLE};"
        )
        logger.debug("Registered view: tool_results")

        # DuckDB's UNNEST requires a LIST, and the ``$.todos[*]`` wildcard
        # path yields JSON[] that UNNEST accepts natively — a bare
        # ``$.todos`` yields a scalar JSON value that it rejects.
        # ``step_id`` is the snapshot tie-break: steps are unique and ordered
        # per session, so no uuid column is needed to sequence the snapshots.
        #
        # WHICH CALLS. This view and the four after it (``subagent_spawns``,
        # ``task_creations``, ``task_updates``, ``skill_invocations``) select
        # a call by its canonical kind, ``v_raw_tool_calls.canonical_type``,
        # so a Codex call of the same kind is a row too
        # (:mod:`atif_duck.domain.canonical_gap` has the kinds atif-sql adds).
        # Each also keeps the Claude Code tool names it matched before the
        # overlay existed: the per-session path reads ATIF v1 trajectories,
        # which carry no overlay, and a call the name rule finds reads its
        # own arguments, so the two paths return the same rows for it.
        todo_write = _is_extension(KIND_TODO_WRITE)
        con.execute(
            f"""
            CREATE OR REPLACE VIEW todo_events AS
            SELECT
                tc.session_id,
                tc.ts                                      AS written_at,
                tc.step_id,
                coalesce(json_extract_string(todo, '$.content'),
                         json_extract_string(todo, '$.subject'))      AS subject,
                json_extract_string(todo, '$.status')      AS status,
                coalesce(json_extract_string(todo, '$.activeForm'),
                         json_extract_string(todo, '$.active_form'))  AS active_form,
                row_number() OVER (
                    PARTITION BY tc.session_id
                    ORDER BY tc.ts, tc.step_id
                ) AS snapshot_ix
            FROM (
                SELECT session_id, ts, step_id,
                       CASE WHEN tool_name = 'TodoWrite'
                            THEN json_extract(tool_input, '$.todos[*]')
                            ELSE json_extract(canonical_payload, '$.data.items[*]')
                       END AS todos
                FROM {_RAW_TOOL_CALLS_TABLE}
                WHERE tool_name = 'TodoWrite' OR {todo_write}
            ) tc,
                 UNNEST(tc.todos) AS t(todo);
            """  # noqa: S608  # nosec B608 - a module-constant table and a predicate built from constants
        )
        logger.debug("Registered view: todo_events")

        # Latest snapshot wins per (session_id, subject) — TodoWrite always
        # rewrites the full list, so the newest row is the current state.
        con.execute(
            """
            CREATE OR REPLACE VIEW todo_state_current AS
            SELECT session_id, subject, status, active_form, written_at
            FROM (
                SELECT *,
                       row_number() OVER (
                           PARTITION BY session_id, subject
                           ORDER BY snapshot_ix DESC
                       ) AS rn
                FROM todo_events
            )
            WHERE rn = 1;
            """
        )
        logger.debug("Registered view: todo_state_current")

        # Subagent launchers: ``Task`` (pre-v2.1.63) and ``Agent`` (v2.1.63+).
        # Input shape: {subagent_type, description, prompt, run_in_background?}.
        con.execute(
            """
            CREATE OR REPLACE VIEW subagent_spawns AS
            SELECT
                session_id,
                ts AS spawned_at,
                step_id,
                tool_use_id,
                tool_name AS spawn_tool,
                coalesce(json_extract_string(tool_input, '$.subagent_type'),
                         json_extract_string(canonical_payload, '$.agent_name'))
                                                                        AS subagent_type,
                json_extract_string(tool_input, '$.description')        AS description,
                coalesce(json_extract_string(tool_input, '$.prompt'),
                         json_extract_string(canonical_payload, '$.prompt'))
                                                                        AS prompt,
                json_extract_string(tool_input, '$.run_in_background')  AS run_in_background
            FROM v_raw_tool_calls
            WHERE tool_name IN ('Task', 'Agent')
               OR coalesce(canonical_type = 'subagent', false);
            """
        )
        logger.debug("Registered view: subagent_spawns")

        # Persistent task creation: ``TaskCreate`` (Claude Code v2.1.16+) and
        # the SDK-py mirror ``mcp__tasks__task_create``. Distinct from
        # subagent_spawns — no subagent_type / prompt fields.
        con.execute(
            f"""
            CREATE OR REPLACE VIEW task_creations AS
            SELECT
                session_id,
                ts AS created_at,
                step_id,
                tool_use_id,
                tool_name                                              AS create_tool,
                json_extract_string(tool_input, '$.subject')           AS subject,
                json_extract_string(tool_input, '$.description')       AS description,
                json_extract_string(tool_input, '$.activeForm')        AS active_form,
                json_extract(tool_input, '$.metadata')                 AS metadata
            FROM {_RAW_TOOL_CALLS_TABLE}
            WHERE tool_name IN ('TaskCreate', 'mcp__tasks__task_create')
               OR {_is_extension(KIND_TASK_CREATE)};
            """  # noqa: S608  # nosec B608 - a module-constant table and a predicate built from constants
        )
        logger.debug("Registered view: task_creations")

        # Task lifecycle updates. The native tool spells the key ``taskId``
        # (camel) and the mcp variant spells it ``id``, so both are extracted
        # and COALESCEd: reading only one silently drops half the updates.
        con.execute(
            f"""
            CREATE OR REPLACE VIEW task_updates AS
            SELECT
                session_id,
                ts AS updated_at,
                step_id,
                tool_use_id,
                tool_name AS update_tool,
                COALESCE(
                    json_extract_string(tool_input, '$.taskId'),
                    json_extract_string(tool_input, '$.id')
                )                                                       AS task_id,
                json_extract_string(tool_input, '$.status')             AS status,
                json_extract(tool_input, '$.addBlockedBy')              AS add_blocked_by,
                json_extract_string(tool_input, '$.owner')              AS owner
            FROM {_RAW_TOOL_CALLS_TABLE}
            WHERE tool_name IN ('TaskUpdate', 'mcp__tasks__task_update')
               OR {_is_extension(KIND_TASK_UPDATE)};
            """  # noqa: S608  # nosec B608 - a module-constant table and a predicate built from constants
        )
        logger.debug("Registered view: task_updates")

        # Latest status per (session_id, task_id). The runtime assigns the
        # task id and returns it only in the tool RESULT, so we recover it
        # from ``tool_results`` via the source_call_id join, parsing the
        # "Task #N" / {taskId} shapes the result text carries, and falling
        # back to per-session creation order when neither shape matches. A
        # result is a JSON string, so the {taskId} shape is JSON text inside
        # it: the text is read out and parsed, and text that is not JSON
        # parses to NULL.
        #
        # NULLIF is required because DuckDB's regexp_extract returns '' (not
        # NULL) on no-match, and '' satisfies COALESCE — without it every later
        # fallback branch is unreachable and non-"Task #N" results all collapse
        # onto the same empty task_id, colliding in the latest_status join.
        #
        # The creation-order fallback orders by ``created_at`` and then by
        # ``step_id, tool_use_id``: several TaskCreate calls in one step share a
        # timestamp, and a window with a tied ORDER BY numbers them in physical
        # scan order, which differs between the JSON reader (a hash join
        # reorders the unnested calls) and the parquet reader. The tiebreaker
        # makes the number a function of the data, not of the source format.
        con.execute(
            """
            CREATE OR REPLACE VIEW tasks_state_current AS
            WITH creates AS (
                SELECT
                    tc.session_id,
                    tc.created_at,
                    tc.subject,
                    tc.active_form,
                    tc.tool_use_id,
                    COALESCE(
                        NULLIF(
                            regexp_extract(
                                CAST(tr.content AS VARCHAR), 'Task #(\\d+)', 1
                            ),
                            ''
                        ),
                        json_extract_string(
                            TRY_CAST(json_extract_string(tr.content, '$') AS JSON), '$.taskId'
                        ),
                        CAST(row_number() OVER (
                            PARTITION BY tc.session_id
                            ORDER BY tc.created_at, tc.step_id, tc.tool_use_id
                        ) AS VARCHAR)
                    ) AS task_id
                FROM task_creations tc
                LEFT JOIN tool_results tr USING (tool_use_id)
            ),
            latest_status AS (
                SELECT session_id, task_id, status, updated_at,
                       row_number() OVER (
                           PARTITION BY session_id, task_id
                           ORDER BY updated_at DESC
                       ) AS rn
                FROM task_updates
                WHERE task_id IS NOT NULL
            )
            SELECT
                c.session_id,
                c.task_id,
                c.subject,
                c.active_form,
                COALESCE(ls.status, 'pending') AS status,
                c.created_at,
                ls.updated_at AS last_updated_at
            FROM creates c
            LEFT JOIN latest_status ls
              ON ls.session_id = c.session_id
             AND ls.task_id = c.task_id
             AND ls.rn = 1;
            """
        )
        logger.debug("Registered view: tasks_state_current")

        # Every Skill / slash-command invocation, unioned across both shapes:
        # * ``tool`` — the assistant invokes the built-in ``Skill`` tool with
        #   ``arguments.skill = '<name>'``. Lives in ``tool_calls`` already.
        # * ``slash_command`` — the user types ``/<name>``, which Claude Code
        #   serializes into the message text as
        #   ``<command-name>/<name></command-name>`` (sometimes with
        #   ``<command-args>``). ATIF flattens user content to one text
        #   message per step, so ONE regex over ``steps.message`` covers both
        #   raw serializations (list-typed content blocks and bare VARCHAR
        #   content) without branching on the content type.
        # ``skill_id`` is the raw identifier, NOT a normalized name:
        # ``erpaval`` and ``personal-plugins:erpaval`` are distinct rows, so a
        # per-skill aggregate has to decide for itself whether to fold them.
        cmd_name_re = SqlFragment("<command-name>/([A-Za-z0-9_:.-]+)</command-name>")
        args_re = SqlFragment("<command-args>([^<]*)</command-args>")
        con.execute(
            f"""
            CREATE OR REPLACE VIEW skill_invocations AS
            SELECT
                tc.session_id,
                tc.ts,
                tc.step_id,
                'tool'                                         AS source,
                coalesce(json_extract_string(tc.tool_input, '$.skill'),
                         json_extract_string(tc.canonical_payload, '$.skill_name'))
                                                               AS skill_id,
                json_extract_string(tc.tool_input, '$.args')   AS args,
                tc.tool_use_id
            FROM {_RAW_TOOL_CALLS_TABLE} tc
            WHERE (tc.tool_name = 'Skill' OR coalesce(tc.canonical_type = 'skill_activate', false))
              AND coalesce(json_extract_string(tc.tool_input, '$.skill'),
                           json_extract_string(tc.canonical_payload, '$.skill_name')) IS NOT NULL
            UNION ALL
            SELECT
                s.session_id,
                s.ts,
                s.step_id,
                'slash_command'                                     AS source,
                regexp_extract(s.message, '{cmd_name_re}', 1)       AS skill_id,
                NULLIF(regexp_extract(s.message, '{args_re}', 1), '') AS args,
                NULL                                                AS tool_use_id
            FROM steps s
            WHERE s.source = 'user'
              AND s.message LIKE '%<command-name>/%'
              AND regexp_extract(s.message, '{cmd_name_re}', 1) != '';
            """  # noqa: S608  # nosec B608 - a module-constant table and two regexes that are local literals defined above
        )
        logger.debug("Registered view: skill_invocations")

        # Labels derive from the skill_id string alone — there is no skills
        # catalog in the corpus to join against. The heuristic: a skill_id
        # WITHOUT a ':' has no plugin namespace and is labelled builtin
        # (`erpaval`, `review`, ...); a `plugin:skill` id splits into plugin +
        # skill_name and is not builtin. ``is_builtin`` therefore OVER-marks a
        # user-local non-plugin skill as builtin. That is tolerable only
        # because the rank/mix macros use the flag to damp slash-only noise;
        # a query that treats it as ground truth about provenance is wrong.
        con.execute(
            """
            CREATE OR REPLACE VIEW skill_usage AS
            SELECT
                si.session_id,
                si.ts,
                si.step_id,
                si.source,
                si.skill_id,
                si.args,
                si.tool_use_id,
                CASE WHEN strpos(si.skill_id, ':') > 0
                     THEN substr(si.skill_id, strpos(si.skill_id, ':') + 1)
                     ELSE si.skill_id
                END                                            AS skill_name,
                CASE WHEN strpos(si.skill_id, ':') > 0
                     THEN split_part(si.skill_id, ':', 1)
                     ELSE NULL
                END                                            AS plugin,
                strpos(si.skill_id, ':') = 0                   AS is_builtin
            FROM skill_invocations si;
            """
        )
        logger.debug("Registered view: skill_usage")

        # Harbor INLINES subagent transcripts into the flat step list
        # (fidelity gap 4), marking them only via ``extra.is_sidechain`` — so
        # the subagent surface is a filter over ``steps`` and there is no
        # separate subagent raw reader to read. A consequence worth knowing:
        # a session-level aggregate over ``steps`` already includes subagent
        # work unless it filters ``is_sidechain`` out.
        con.execute(
            """
            CREATE OR REPLACE VIEW subagent_steps AS
            SELECT *
            FROM steps
            WHERE is_sidechain;
            """
        )
        logger.debug("Registered view: subagent_steps")

        # One row per subagent, declared by the converter in
        # ``trajectory.extra.subagents`` (from each ``agent-*.meta.json``
        # sidecar, else from the spawning call's own result). The converter
        # lists every agent id a sidechain step carries, so joining the step
        # activity onto the declared list loses no agent. ``description``
        # falls back to the spawning call's own input when the sidecar has
        # none.
        #
        # A Codex sub-agent is not inlined: it writes a rollout of its own, so
        # it is a session of its own, and the converter copies the thread that
        # spawned it from its ``session_meta`` into ``agent.extra``
        # (``parent_thread_id``). The second half lists each such session under
        # its parent: ``session_id`` is the session that spawned it, and
        # ``agent_id`` is the sub-agent's own session id, so its steps are the
        # ``steps`` rows of that session. ``link_source`` says ``session_meta``,
        # and ``spawn_depth`` is the depth the rollout states (1 under the
        # root). The row is keyed by the DIRECT parent: a sub-agent that a
        # sub-agent spawned is listed under that sub-agent's session, not
        # under the root as a Claude Code row is, so walking a Codex tree
        # follows ``agent_id`` to the next row's ``session_id``. The rollout
        # names no spawning call or type in a form these columns mean, so
        # those stay NULL, and ``parent_agent_id`` with them because
        # ``session_id`` already is the direct parent. The step aggregate is
        # limited to the spawned sessions, which keeps a corpus with none from
        # paying for a pass over every step.
        con.execute(
            """
            CREATE OR REPLACE VIEW subagents AS
            WITH declared AS (
                SELECT
                    t.session_id_path                                   AS session_id,
                    json_extract_string(a, '$.agent_id')                AS agent_id,
                    json_extract_string(a, '$.agent_type')              AS agent_type,
                    json_extract_string(a, '$.description')             AS description,
                    json_extract_string(a, '$.parent_tool_call_id')     AS parent_tool_call_id,
                    json_extract_string(a, '$.link_source')             AS link_source,
                    json_extract(a, '$.spawn_depth')::BIGINT            AS spawn_depth,
                    json_extract_string(a, '$.parent_agent_id')         AS parent_agent_id
                FROM v_raw_trajectories t,
                     UNNEST(json_extract(t.extra, '$.subagents[*]')) AS s(a)
                WHERE json_extract(t.extra, '$.subagents') IS NOT NULL
            ),
            activity AS (
                SELECT session_id, agent_id,
                       min(ts)   AS first_ts,
                       max(ts)   AS last_ts,
                       count(*)  AS step_count
                FROM steps
                WHERE agent_id IS NOT NULL
                GROUP BY session_id, agent_id
            ),
            codex_spawned AS (
                SELECT
                    json_extract_string(t.agent.extra, '$.parent_thread_id')  AS session_id,
                    t.session_id_path                                         AS agent_id,
                    TRY_CAST(json_extract(t.agent.extra, '$.spawn_depth') AS BIGINT)
                                                                              AS spawn_depth
                FROM v_raw_trajectories t
                WHERE json_extract_string(t.agent.extra, '$.parent_thread_id') IS NOT NULL
            ),
            codex_activity AS (
                SELECT session_id,
                       min(ts)   AS first_ts,
                       max(ts)   AS last_ts,
                       count(*)  AS step_count
                FROM steps
                WHERE session_id IN (SELECT agent_id FROM codex_spawned)
                GROUP BY session_id
            )
            SELECT
                d.session_id,
                d.agent_id,
                coalesce(d.agent_type, sp.subagent_type)   AS agent_type,
                coalesce(d.description, sp.description)    AS description,
                d.parent_tool_call_id,
                sp.step_id                                 AS parent_step_id,
                d.link_source,
                d.spawn_depth,
                d.parent_agent_id,
                a.first_ts,
                a.last_ts,
                coalesce(a.step_count, 0)                  AS step_count
            FROM declared d
            LEFT JOIN activity a
              ON a.session_id = d.session_id AND a.agent_id = d.agent_id
            LEFT JOIN subagent_spawns sp
              ON sp.session_id = d.session_id AND sp.tool_use_id = d.parent_tool_call_id
            UNION ALL
            SELECT
                c.session_id,
                c.agent_id,
                CAST(NULL AS VARCHAR)                      AS agent_type,
                CAST(NULL AS VARCHAR)                      AS description,
                CAST(NULL AS VARCHAR)                      AS parent_tool_call_id,
                CAST(NULL AS BIGINT)                       AS parent_step_id,
                'session_meta'                             AS link_source,
                c.spawn_depth,
                CAST(NULL AS VARCHAR)                      AS parent_agent_id,
                a.first_ts,
                a.last_ts,
                coalesce(a.step_count, 0)                  AS step_count
            FROM codex_spawned c
            LEFT JOIN codex_activity a
              ON a.session_id = c.agent_id;
            """
        )
        logger.debug("Registered view: subagents")

        # One row per attachment the converter moved to the blob store:
        # tool-result images from ``tool_results.images``, pasted user images
        # from ``steps.images``. ``blob_path`` is relative to the corpus root
        # (``blobs/sha256/<ab>/<sha256>.<ext>``), the layout atif-corpus writes.
        con.execute(
            f"""
            CREATE OR REPLACE VIEW images AS
            WITH listed AS (
                SELECT session_id, step_id, ts, 'tool_result' AS origin, tool_use_id,
                       img
                FROM tool_results, UNNEST(json_extract(images, '$[*]')) AS i(img)
                WHERE images IS NOT NULL
                UNION ALL
                SELECT session_id, step_id, ts, 'user_message' AS origin,
                       CAST(NULL AS VARCHAR) AS tool_use_id, img
                FROM steps, UNNEST(json_extract(images, '$[*]')) AS i(img)
                WHERE images IS NOT NULL
            )
            SELECT
                session_id,
                step_id,
                ts,
                origin,
                tool_use_id,
                json_extract_string(img, '$.sha256')        AS sha256,
                json_extract_string(img, '$.media_type')    AS media_type,
                json_extract(img, '$.bytes')::BIGINT        AS size_bytes,
                json_extract(img, '$.width')::BIGINT        AS width,
                json_extract(img, '$.height')::BIGINT       AS height,
                'blobs/sha256/' || substr(json_extract_string(img, '$.sha256'), 1, 2) || '/'
                    || json_extract_string(img, '$.sha256') || '.'
                    || {_BLOB_EXTENSION_SQL} AS blob_path
            FROM listed;
            """  # noqa: S608  # nosec B608 - a module constant built from the blob extension table
        )
        logger.debug("Registered view: images")

        # Per-session conversion loss accounting from atif-converter's
        # LossReport: record counts by raw type plus the fidelity gaps this
        # session actually exhibits. Any count taken from the other views is
        # only as complete as this view says the conversion was, so a
        # discrepancy between a raw record count and a step count is explained
        # here rather than being a defect in the view that reports it.
        con.execute(
            """
            CREATE OR REPLACE VIEW loss_reports AS
            SELECT
                session_id_path AS session_id,
                records_total,
                records_converted,
                records_captured,
                records_dropped,
                gaps_observed,
                record_counts,
                subagent_files_found,
                subagent_files_convertible,
                workflow_subagent_files_found,
                report_path
            FROM v_raw_loss_reports;
            """
        )
        logger.debug("Registered view: loss_reports")

        # One row per kept non-message record (hooks, injected context, API
        # errors, compaction boundaries, cost-state, mode changes; Codex
        # compactions and aborted turns), from session_events.jsonl or its
        # parquet. Order within a session by ``seq``: cost-state and mode rows
        # have no timestamp. ``parent_uuid`` is the raw record's parentUuid, so
        # a row joins the step that owns that uuid in ``steps.source_uuids``.
        con.execute(
            f"CREATE OR REPLACE VIEW session_events AS SELECT {_catalog_columns('session_events')} "  # noqa: S608  # nosec B608 - catalog columns over a module-constant table
            f"FROM {_RAW_SESSION_EVENTS_TABLE};"
        )
        logger.debug("Registered view: session_events")
    except Exception:
        # register-or-fail-loud — any DuckDB error must surface to the caller.
        logger.exception("Failed to register derived views")
        raise


# ---------------------------------------------------------------------------
# VSS
# ---------------------------------------------------------------------------


def _lance_table_present(con: duckdb.DuckDBPyConnection) -> bool:
    """True iff the ATTACHed ``lance_store`` catalog exposes ``embeddings``.

    Probed via ``duckdb_tables()`` rather than a speculative SELECT: a Lance
    directory that exists with metadata but no embeddings table (legitimate
    intermediate state: the store directory holds its sidecar or lake
    watermark before the first write creates the table) ATTACHes cleanly but
    then blows up at view-bind time with a catalog error. The right gate is
    "is the table actually there?".
    """
    row = con.execute(
        """
        SELECT count(*)
        FROM duckdb_tables()
        WHERE database_name = 'lance_store' AND table_name = 'embeddings'
        """
    ).fetchone()
    return row is not None and int(row[0]) > 0


def lance_extension_installed(con: duckdb.DuckDBPyConnection) -> bool:
    """True when the lance extension is present in this connection's extension directory.

    Read from ``duckdb_extensions()``, which lists the local directory and
    never reaches the network, so the answer costs a few milliseconds and no
    download.
    """
    row = con.execute(
        "SELECT installed FROM duckdb_extensions() WHERE extension_name = ?", [LANCE_EXTENSION]
    ).fetchone()
    return row is not None and bool(row[0])


def load_lance_extension(con: duckdb.DuckDBPyConnection) -> bool:
    """``LOAD`` the lance extension when it is installed; never install it.

    Returns ``False`` when the extension is absent, and executes no
    ``INSTALL`` in that case whatever ``autoinstall_known_extensions`` says,
    because the installed check runs first. Registration at query time must
    never reach the network: the extension is a 93 MB download, fetched by name from
    the default repository, and ``query`` runs unattended.
    """
    if not lance_extension_installed(con):
        return False
    con.execute(f"LOAD {LANCE_EXTENSION};")
    return True


def install_lance_extension(con: duckdb.DuckDBPyConnection) -> str:
    """``INSTALL`` then ``LOAD`` the lance extension; return its install path.

    The one place atif-duck reaches the network, so it belongs to explicit
    commands only (``atif-sql embed --install-extension``, or a real embed
    run, which an operator started on purpose). A query-time registration calls
    :func:`load_lance_extension` instead.
    """
    con.execute(f"INSTALL {LANCE_EXTENSION};")
    con.execute(f"LOAD {LANCE_EXTENSION};")
    row = con.execute(
        "SELECT install_path FROM duckdb_extensions() WHERE extension_name = ?", [LANCE_EXTENSION]
    ).fetchone()
    return str(row[0]) if row and row[0] is not None else ""


def register_vss(
    con: duckdb.DuckDBPyConnection,
    *,
    lance_uri: Path,
    expected_model: str | None = None,
    expected_dim: int | None = None,
    dim: int = EMPTY_EMBEDDINGS_DIM,
) -> bool:
    """Bind ``message_embeddings`` over a local Lance dataset.

    atif-embed's backfill writes the embeddings as a Lance dataset through
    DuckDB's lance core extension, and reads come back through the same
    extension (``LOAD lance; ATTACH (TYPE LANCE)``). The extension is
    only LOADed, never INSTALLed, here: :func:`load_lance_extension` checks
    the local extension directory first and a missing extension degrades to
    the empty fallback table with a warning, so registration never reaches
    the network. Installing is an explicit act
    (:func:`install_lance_extension`, behind ``atif-sql embed``). When no
    store directory exists the extension is not loaded at all, which is the
    state of every corpus that has not run ``embed``.
    The store probe runs through DuckDB itself. The independence contract
    forbids an import edge between atif-duck and atif-embed, which writes the
    store, so atif-duck reads it only through the lance extension, never
    through atif-embed's store module.

    Parameters
    ----------
    con
        Open DuckDB connection.
    lance_uri
        Local Lance store directory (the namespace holding ``embeddings.lance``).
    expected_model
        When supplied (by the composition root), the active embedder's
        ``model_id``. Read against the store's stamped ``model`` column via
        the fail-loud provider guard: a mismatch raises
        :class:`atif_duck.domain.embedding_guard.EmbeddingProviderMismatch`
        rather than letting a cross-provider query silently return garbage
        cosine scores (guard-before-bind).
    expected_dim
        The active embedder's dimension, checked alongside
        ``expected_model``. ``None`` trusts ``model_id`` alone.
    dim
        Fixed-length embedding dimension for the empty-fallback table. When a
        populated Lance store is present its own stamped ``dim`` drives the
        ``CAST(embedding AS FLOAT[dim])`` view instead, so a store written by
        a different-width provider binds correctly regardless of this
        argument.

    Returns
    -------
    bool
        ``True`` when the Lance table is reachable through the
        ``message_embeddings`` view; ``False`` when no embeddings exist yet,
        or the store exists but the lance extension is not installed (the
        name is created as an empty TABLE with the right schema so a
        downstream ``CREATE MACRO semantic_search`` can still bind).
    """
    dim_i = int(dim)

    import duckdb as _duckdb

    attached = False
    loaded = False
    if lance_uri.is_dir() and not load_lance_extension(con):
        logger.warning(
            "Lance store at {} cannot be read: the {} extension is not installed, so "
            "message_embeddings binds empty. Run `atif-sql embed --install-extension` "
            "(a one-time download) to enable vector search.",
            lance_uri,
            LANCE_EXTENSION,
        )
    elif lance_uri.is_dir():
        loaded = True
        try:
            # ATTACH is one of the statement kinds DuckDB will not prepare, so
            # this is the one corpus path that still enters statement text; it
            # does so only through sql_literal, and the boundary test registers
            # a store under a quoted path to keep it that way.
            con.execute(
                f"ATTACH IF NOT EXISTS {sql_literal(str(lance_uri))} AS lance_store (TYPE LANCE);"
            )
            attached = True
        except _duckdb.Error:
            # register-or-fail-loud applies to DDL over a healthy store; a
            # directory the lance extension cannot ATTACH is equivalent to
            # "no store yet" and falls through to the empty-fallback table.
            logger.exception("Lance ATTACH failed for {}; treating as empty store", lance_uri)

    if not attached or not _lance_table_present(con):
        if loaded and (lance_uri / LANCE_DATASET_DIR).exists():
            # The extension leaves a dataset it can't open out of the catalog
            # instead of failing the ATTACH, so "no table" with the dataset on
            # disk means a damaged store, and embedding into it can't help.
            logger.warning(
                "Lance store at {} holds a dataset the {} extension can't open (its newest "
                "manifest may be damaged or partly written), so message_embeddings binds "
                "empty. Restore the store from a backup, or move it aside and embed again: "
                "`atif-sql embed --all --dry-run` previews the run, which is free under the "
                "gemma provider and calls a paid model under each of the others.",
                lance_uri,
                LANCE_EXTENSION,
            )
        else:
            logger.warning(
                "No Lance embeddings table at {}; creating empty message_embeddings "
                "table so semantic_search binds. `atif-sql embed --all --dry-run` previews the "
                "run that fills it; embedding is free under the gemma provider, which runs on "
                "this machine, and calls a paid model under each of the others.",
                lance_uri,
            )
        _bind_empty_embeddings(con, dim_i)
        return False

    # Fail-loud provider/dimension guard: the store stamps ``(model, dim)``
    # on every row; read it back and refuse to bind a view over vectors
    # written by a different provider (even at matching width, cross-model
    # vectors live in incompatible spaces and produce numerically valid but
    # garbage cosine scores). The stored width also drives the CAST below.
    row = con.execute("SELECT model, dim FROM lance_store.main.embeddings LIMIT 1;").fetchone()
    if row is not None:
        stored_model, stored_dim = str(row[0]), int(row[1])
        if expected_model is not None:
            ensure_store_matches(
                stored_model=stored_model,
                stored_dim=stored_dim,
                expected_model=expected_model,
                expected_dim=expected_dim,
            )
        dim_i = stored_dim

    # Project the embeddings table as a top-level view named
    # ``message_embeddings``, casting the embedding column to FLOAT[dim] so
    # the fixed-size ARRAY type is what downstream vector functions see.
    con.execute(
        f"""
        CREATE OR REPLACE VIEW message_embeddings AS
        SELECT
            uuid,
            model,
            dim,
            CAST(embedding AS FLOAT[{dim_i}]) AS embedding,
            embedded_at
        FROM lance_store.main.embeddings;
        """  # noqa: S608  # nosec B608 - the only interpolation is the width, through int() coercion
    )
    count_row = con.execute("SELECT count(*) FROM message_embeddings;").fetchone()
    count = int(count_row[0]) if count_row else 0
    logger.debug("Bound message_embeddings over Lance ({} rows, dim={})", count, dim_i)
    return True


def _bind_empty_embeddings(con: duckdb.DuckDBPyConnection, dim: int) -> None:
    """Create ``message_embeddings`` as an empty table ``dim`` wide, so ``semantic_search`` binds."""
    con.execute(
        f"""
        CREATE OR REPLACE TABLE message_embeddings (
            uuid        VARCHAR PRIMARY KEY,
            model       VARCHAR,
            dim         INTEGER,
            embedding   FLOAT[{int(dim)}],
            embedded_at TIMESTAMPTZ
        );
        """  # nosec B608 - the only interpolation is the width, through int() coercion
    )


def _attached_lance_table_present(con: duckdb.DuckDBPyConnection, alias: str) -> bool:
    """True iff the Lance catalog attached as ``alias`` exposes ``embeddings``."""
    row = con.execute(
        "SELECT count(*) FROM duckdb_tables() WHERE database_name = ? AND table_name = 'embeddings'",
        [alias],
    ).fetchone()
    return row is not None and int(row[0]) > 0


def lance_store_unreadable(con: duckdb.DuckDBPyConnection, lance_uri: Path) -> bool:
    """True when ``lance_uri`` holds :data:`LANCE_DATASET_DIR` but the lance extension can't open it.

    The extension leaves a dataset it can't open (a truncated manifest, for
    one) out of the catalog instead of failing the ATTACH, so such a store
    binds as an empty one. ``search`` asks this when it finds no rows, so it
    can say the store is damaged instead of asking for an embed run. The
    store is ATTACHed under its own alias and DETACHed again. Needs the
    extension loaded; without a dataset on disk the answer is ``False`` and
    nothing is attached.
    """
    import duckdb as _duckdb

    if not (lance_uri / LANCE_DATASET_DIR).exists():
        return False
    alias = "lance_store_check"
    try:
        con.execute(f"ATTACH {sql_literal(str(lance_uri))} AS {alias} (TYPE LANCE);")
    except _duckdb.Error:
        return True
    try:
        return not _attached_lance_table_present(con, alias)
    finally:
        con.execute(f"DETACH {alias};")


def register_vss_stores(
    con: duckdb.DuckDBPyConnection,
    *,
    lance_uris: Sequence[Path],
    expected_model: str | None = None,
    expected_dim: int | None = None,
) -> bool:
    """Bind ``message_embeddings`` over the union of several Lance stores (one per corpus).

    ``query --all-corpora`` and ``search --all-corpora`` read every corpus
    the lake holds, and each corpus keeps its own store, so the view is the
    ``UNION ALL`` of every store that exists. Its shape is
    :func:`register_vss`'s, so ``semantic_search`` binds unchanged. Every
    store passes the same provider guard, and they must agree on the vector
    width. With one store, or with paths of which none exists, this is
    :func:`register_vss`.

    An empty ``lance_uris`` binds the empty table and reads no directory: the
    caller has no store to name (the corpus holds stores from several
    embedding providers and nothing says which to read), and says so itself.
    """
    if not lance_uris:
        _bind_empty_embeddings(con, EMPTY_EMBEDDINGS_DIM)
        return False
    present = [uri for uri in lance_uris if uri.is_dir()]
    if len(present) <= 1 or not lance_extension_installed(con):
        # One store, none, or no extension to read them with: register_vss
        # covers each (a missing extension binds the empty table and warns).
        return register_vss(
            con,
            lance_uri=present[0] if present else lance_uris[0],
            expected_model=expected_model,
            expected_dim=expected_dim,
        )
    con.execute(f"LOAD {LANCE_EXTENSION};")
    widths: set[int] = set()
    selects: list[str] = []
    for index, uri in enumerate(present):
        alias = f"lance_store_{int(index)}"
        con.execute(f"ATTACH IF NOT EXISTS {sql_literal(str(uri))} AS {alias} (TYPE LANCE);")
        if not _attached_lance_table_present(con, alias):
            if (uri / LANCE_DATASET_DIR).exists():
                logger.warning(
                    "Lance store at {} holds a dataset the {} extension can't open (its "
                    "newest manifest may be damaged or partly written); leaving it out",
                    uri,
                    LANCE_EXTENSION,
                )
            else:
                logger.info("No Lance embeddings table at {}; leaving it out", uri)
            continue
        row = con.execute(f"SELECT model, dim FROM {alias}.main.embeddings LIMIT 1;").fetchone()  # noqa: S608  # nosec B608 - the alias is an int-derived name
        if row is None:
            continue
        stored_model, stored_dim = str(row[0]), int(row[1])
        if expected_model is not None:
            ensure_store_matches(
                stored_model=stored_model,
                stored_dim=stored_dim,
                expected_model=expected_model,
                expected_dim=expected_dim,
            )
        widths.add(stored_dim)
        selects.append(alias)
    if len(widths) > 1:
        msg = f"the corpora's Lance stores disagree on the vector width: {sorted(widths)}"
        raise EmbeddingProviderMismatch(msg)
    if not selects:
        return register_vss(con, lance_uri=present[0], expected_model=None)
    width = int(widths.pop())
    union = " UNION ALL ".join(
        f"SELECT uuid, model, dim, CAST(embedding AS FLOAT[{width}]) AS embedding, embedded_at "  # noqa: S608  # nosec B608 - int width and int-derived aliases
        f"FROM {alias}.main.embeddings"
        for alias in selects
    )
    con.execute(f"CREATE OR REPLACE VIEW message_embeddings AS {union};")
    logger.debug("Bound message_embeddings over {} Lance stores (dim={})", len(selects), width)
    return True


# ---------------------------------------------------------------------------
# Macros
# ---------------------------------------------------------------------------


def _pricing_values_clause(pricing: dict[str, tuple[float, float]]) -> SqlFragment:
    """Render a pricing dict as an inline SQL ``VALUES`` row list.

    Parameters
    ----------
    pricing
        Mapping of ``model_name -> (input_rate, output_rate)`` per 1M tokens.

    Returns
    -------
    str
        Comma-separated ``('model', in, out)`` rows. Emits a sentinel row
        that matches no real model if ``pricing`` is empty (DuckDB rejects
        empty ``VALUES`` lists).
    """
    if not pricing:
        return SqlFragment(f"({sql_literal('__no_pricing__')}, 0.0, 0.0)")
    # The model NAME is escaped and the two rates are coerced with `float()`
    # rather than interpolated as they arrive. Both are the declared type of the
    # `pricing` parameter, and atif-cli never passes one — but this is a library
    # meant to be embedded in-process, so a caller that reaches DuckDB with a
    # `str` rate past the type checker gets a ValueError here instead of an
    # injected VALUES row.
    rows = [
        f"({sql_literal(model)}, {float(in_rate)}, {float(out_rate)})"
        for model, (in_rate, out_rate) in sorted(pricing.items())
    ]
    return SqlFragment(", ".join(rows))


def register_macros(
    con: duckdb.DuckDBPyConnection,
    pricing: dict[str, tuple[float, float]] | None = None,
    *,
    skip_vss: bool = False,
) -> None:
    """Create the SQL macros declared in the static catalog.

    Every signature here must match its ``MACRO_SIGNATURES`` entry in
    :mod:`atif_duck.domain.catalog`: the catalog is what ``atif-sql schema``
    prints and what the derived examples are built from, and the drift test
    fails on any divergence.

    Must be called after :func:`register_views` — DuckDB binds macro bodies
    at CREATE time, so every referenced view must already exist. The
    ``semantic_search`` macro additionally requires ``message_embeddings``
    (view or empty fallback table from :func:`register_vss`) to be bound
    first; ``skip_vss=True`` skips it for connections that never call
    :func:`register_vss`.

    Parameters
    ----------
    con
        Open DuckDB connection with views already registered.
    pricing
        Optional pricing override; falls back to
        :data:`atif_duck.domain.catalog.DEFAULT_PRICING`.
    skip_vss
        When ``True``, skip the ``semantic_search`` macro registration.

    Raises
    ------
    duckdb.Error
        If any macro DDL fails. Logged via ``logger.exception`` before
        re-raise.
    """
    pricing_rows = _pricing_values_clause(pricing if pricing is not None else DEFAULT_PRICING)

    try:
        # ``ago('14 days')`` -> ``current_timestamp - INTERVAL 14 DAY``.
        # The CAST handles every interval-unit shape DuckDB recognizes.
        con.execute(
            """
            CREATE OR REPLACE MACRO ago(interval_text) AS (
                current_timestamp - CAST(interval_text AS INTERVAL)
            );
            """
        )

        con.execute(
            """
            CREATE OR REPLACE MACRO model_used(sid) AS (
                SELECT any_value(model_name)
                FROM steps
                WHERE session_id = sid AND model_name IS NOT NULL
            );
            """
        )

        # COORDINATE SPACE: ATIF's ``prompt_tokens`` is the TOTAL input
        # (non-cached + cache_read + cache_creation), so it is NOT the
        # billable uncached base. The charged base here is
        # (prompt_tokens - cached_tokens) = non-cached + cache_creation.
        # Billing cache_creation at the input rate and leaving cache reads
        # uncharged is an approximation: it over-charges a cache write and
        # under-charges a cache read relative to a provider's real rate card.
        # The prefix match strips dated model suffixes
        # (``claude-haiku-4-5-20251001`` -> ``claude-haiku-4-5``).
        #
        # LEFT JOIN plus ``unpriced_steps`` is the honest-accounting shape: an
        # inner join silently drops steps whose model has no pricing row, so a
        # session mixing priced and unpriced models would return a PARTIAL
        # number indistinguishable from a complete one. ``est_cost_usd``
        # covers the priced steps only and is meaningful ONLY when
        # ``unpriced_steps = 0``.
        #
        # Both counters filter on ``model_name IS NOT NULL``: USER steps carry
        # no model and cost nothing, so counting them as unpriced would put
        # every session with a user turn above zero and make a real pricing
        # gap indistinguishable from an ordinary conversation.
        # ``unpriced_steps`` leaves out ``<synthetic>`` for the same reason:
        # Claude Code writes an API error or an interruption notice as an
        # assistant record from that name, no model was called for it and the
        # converter gives it no metrics, so no price is missing and a session
        # that holds one can still reach ``unpriced_steps = 0``. No row of
        # ``DEFAULT_PRICING`` matches the name, so ``priced_steps`` never counts it.
        con.execute(
            f"""
            CREATE OR REPLACE MACRO cost_estimate(sid) AS TABLE (
                SELECT sum(
                           (coalesce(s.prompt_tokens, 0) - coalesce(s.cached_tokens, 0))
                               * p.in_rate
                           + coalesce(s.completion_tokens, 0) * p.out_rate
                       ) / 1e6                                   AS est_cost_usd,
                       count(*) FILTER (
                           WHERE s.model_name IS NOT NULL AND p.model IS NOT NULL
                       )                                          AS priced_steps,
                       count(*) FILTER (
                           WHERE s.model_name IS NOT NULL
                             AND s.model_name <> '<synthetic>'
                             AND p.model IS NULL
                       )                                          AS unpriced_steps
                FROM steps s
                LEFT JOIN (VALUES {pricing_rows}) p(model, in_rate, out_rate)
                  ON regexp_replace(s.model_name, '-\\d{{8}}$', '') = p.model
                WHERE s.session_id = sid
            );
            """  # noqa: S608  # nosec B608 - pricing model names escaped by sql_literal; the rates are floats
        )

        con.execute(
            """
            CREATE OR REPLACE MACRO tool_rank(last_n_days) AS TABLE (
                SELECT tool_name, count(*) AS n
                FROM tool_calls
                WHERE ts >= current_timestamp - (last_n_days * INTERVAL 1 DAY)
                  AND tool_name IS NOT NULL
                GROUP BY 1
                ORDER BY n DESC
            );
            """
        )

        con.execute(
            """
            CREATE OR REPLACE MACRO todo_velocity(sid) AS (
                SELECT count(*) FILTER (WHERE status = 'completed')::DOUBLE
                     / NULLIF(count(DISTINCT subject), 0)
                FROM todo_state_current
                WHERE session_id = sid
            );
            """
        )

        # SCOPE: fan-out counts spawn INTENT — the number of Task/Agent
        # launches the session issued — not the number of subagent transcripts
        # that resulted. ATIF inlines sidechains, so there is no per-subagent
        # file to census, and a launch that produced no steps still counts
        # here. Read this as an upper bound on subagents realized.
        con.execute(
            """
            CREATE OR REPLACE MACRO subagent_fanout(sid) AS (
                SELECT count(*)
                FROM subagent_spawns
                WHERE session_id = sid
            );
            """
        )

        # Semantic top-k nearest neighbors over ``message_embeddings``.
        # ``query_vec`` must have the bound view's width.
        #
        # COSINE, not L2, throughout: stored document vectors are int8-cast
        # and un-normalized (observed norms 1206-1419 on the live store) while
        # ``embed_query`` returns unit-norm probes, so L2 ranks partly by
        # MAGNITUDE and puts lower-similarity rows above higher ones. ``sim``
        # and ``distance`` are the two halves of the SAME metric
        # (distance = 1 - sim); mixing cosine ``sim`` with L2 ``distance``
        # would make the two columns disagree about which hit is nearest.
        #
        # ``list_cosine_*`` rather than ``array_cosine_*``: the list variants
        # accept a fixed-size ARRAY and a variable-length LIST on either side,
        # so a caller-computed probe binds without knowing the store's width
        # at DDL time. Neither variant pushes down into the Lance index (both
        # plan a full __LANCE_TABLE_SCAN), so this costs no index lookup.
        if not skip_vss:
            con.execute(
                """
                CREATE OR REPLACE MACRO semantic_search(query_vec, k) AS TABLE (
                    SELECT me.uuid,
                           list_cosine_similarity(me.embedding, query_vec) AS sim,
                           list_cosine_distance(me.embedding, query_vec)   AS distance
                    FROM message_embeddings me
                    ORDER BY list_cosine_distance(me.embedding, query_vec)
                    LIMIT k
                );
                """
            )
        else:
            logger.debug("Skipped semantic_search macro (skip_vss=True)")

        # Skill / slash-command leaderboard over the last N days.
        con.execute(
            """
            CREATE OR REPLACE MACRO skill_rank(last_n_days) AS TABLE (
                SELECT skill_id,
                       skill_name,
                       plugin,
                       is_builtin,
                       count(*)                   AS n,
                       count(DISTINCT session_id) AS sessions
                  FROM skill_usage
                 WHERE ts >= current_timestamp - (last_n_days * INTERVAL 1 DAY)
                 GROUP BY 1, 2, 3, 4
                 ORDER BY n DESC
            );
            """
        )

        # How is each skill invoked? Built-ins excluded — they're almost
        # always slash-only and would drown everything else out.
        con.execute(
            """
            CREATE OR REPLACE MACRO skill_source_mix(last_n_days) AS TABLE (
                SELECT skill_id,
                       skill_name,
                       count(*) FILTER (WHERE source = 'tool')          AS n_tool,
                       count(*) FILTER (WHERE source = 'slash_command') AS n_slash,
                       count(*)                                         AS n_total
                  FROM skill_usage
                 WHERE ts >= current_timestamp - (last_n_days * INTERVAL 1 DAY)
                   AND NOT is_builtin
                 GROUP BY 1, 2
                 ORDER BY n_total DESC
            );
            """
        )

        # One session's steps in order, each with its tool calls and results:
        # the three-table join a reader of a transcript needs, written once.
        # Most steps carry no message text because the step IS a tool call, so
        # ``steps`` alone reads as a run of blanks.
        #
        # Every scan filters on the session and the step range BEFORE the
        # join, and with a literal or bound ``sid`` those filters reach the
        # stored rows, so a window costs a few row groups rather than three
        # scans of the corpus. A NULL bound leaves that end of the range open.
        #
        # A step's calls and results have no ordinal column: their order is
        # the order the relation yields them in, which ``row_number() OVER ()``
        # numbers before the aggregate, since ``list`` alone promises no
        # order. Over the lake that is source order (its writer inserts the
        # step-level tables on one thread). The per-session reader unnests
        # each step's calls through a join, so there the order within a step
        # is DuckDB's to pick.
        #
        # ``content`` is the result's text when the transcript holds a string
        # and its JSON otherwise, so a reader never unquotes it; ``tool_input``
        # stays the parsed JSON value ``tool_calls`` exposes.
        con.execute(
            """
            CREATE OR REPLACE MACRO transcript(sid, from_step, to_step) AS TABLE (
                WITH calls AS (
                    SELECT step_id, tool_use_id, tool_name, tool_input,
                           row_number() OVER () AS ord
                      FROM tool_calls
                     WHERE session_id = sid
                       AND step_id BETWEEN coalesce(from_step, 0)
                                       AND coalesce(to_step, 9223372036854775807)
                ),
                results AS (
                    SELECT step_id, tool_use_id,
                           CASE WHEN json_type(content) = 'VARCHAR' THEN content ->> '$'
                                ELSE CAST(content AS VARCHAR) END AS content,
                           is_error,
                           row_number() OVER () AS ord
                      FROM tool_results
                     WHERE session_id = sid
                       AND step_id BETWEEN coalesce(from_step, 0)
                                       AND coalesce(to_step, 9223372036854775807)
                )
                SELECT s.session_id,
                       s.step_id,
                       s.ts,
                       s.source,
                       json_extract_string(s.source_uuids, '$[0]') AS uuid,
                       s.is_sidechain,
                       s.agent_id,
                       s.message,
                       coalesce(c.tool_calls, [])   AS tool_calls,
                       coalesce(r.tool_results, []) AS tool_results
                  FROM steps s
                  LEFT JOIN (
                      SELECT step_id,
                             list({'tool_use_id': tool_use_id,
                                   'tool_name': tool_name,
                                   'tool_input': tool_input} ORDER BY ord) AS tool_calls
                        FROM calls
                       GROUP BY step_id
                  ) c USING (step_id)
                  LEFT JOIN (
                      SELECT step_id,
                             list({'tool_use_id': tool_use_id,
                                   'content': content,
                                   'is_error': is_error} ORDER BY ord) AS tool_results
                        FROM results
                       GROUP BY step_id
                  ) r USING (step_id)
                 WHERE s.session_id = sid
                   AND s.step_id BETWEEN coalesce(from_step, 0)
                                     AND coalesce(to_step, 9223372036854775807)
                 ORDER BY s.step_id
            );
            """
        )

        _semantic_search_part = "" if skip_vss else "semantic_search, "
        logger.debug(
            "Registered macros: ago, model_used, cost_estimate, tool_rank, "
            f"todo_velocity, subagent_fanout, {_semantic_search_part}skill_rank, "
            "skill_source_mix, transcript"
        )
    except Exception:
        # register-or-fail-loud — any DuckDB error must surface to the caller.
        logger.exception("Failed to register macros")
        raise


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def analytics_roots(corpus_root: Path, lake: LakeReader | None) -> tuple[Path, ...]:
    """The corpus roots whose ``analytics/`` parquets a registration binds.

    ``corpus_root`` alone, unless ``lake`` spans every corpus: then every
    corpus the lake holds, in name order. atif-cli grants the query sandbox
    the same set.
    """
    if lake is not None and lake.corpus is None and lake.corpus_roots:
        return lake.corpus_roots
    return (corpus_root,)


def register(
    con: duckdb.DuckDBPyConnection,
    corpus_root: Path,
    pricing: dict[str, tuple[float, float]] | None = None,
    *,
    skip_vss: bool = False,
    lance_uri: Path | None = None,
    expected_model: str | None = None,
    expected_dim: int | None = None,
    lake: LakeReader | None = None,
    lance_uris: Sequence[Path] | None = None,
    text_index: TextIndexLayout | None = None,
) -> RawSources:
    """Register raw readers, views, VSS, and macros over ``corpus_root``, in order.

    Every call re-scans the corpus, and re-parses every session that has no
    columnar artifacts into TEMP tables, so cost is O(JSON sessions) per
    connection: reuse one connection per process rather than registering per
    query. Returns :func:`register_raw`'s :class:`RawSources` so the caller
    knows which path each session took and which parquet files the views
    will open lazily.

    Order matters: raw TEMP tables first (views bind against them at CREATE
    time), then views, then VSS (``semantic_search``'s body binds against
    ``message_embeddings`` at CREATE time), then macros (macro bodies bind
    against views at CREATE time), then the authorship surface
    (``step_author`` and the ``user_steps`` / ``human_turns`` /
    ``session_outcomes`` views over ``steps``), then ``find_text`` (its body
    binds ``step_author``), then the v2 analytics views +
    macros (which bind against the analytics parquets AND the base views —
    ``friction_rate`` counts ``human_turns``, ``conflicts_over_time`` joins
    ``messages``). ``search_text`` goes last: it reads the text index and no
    view.

    Parameters
    ----------
    con
        Open DuckDB connection.
    corpus_root
        Materialized corpus root (the directory containing ``sessions/``).
    pricing
        Optional pricing override for :func:`register_macros`.
    skip_vss
        When ``True``, neither :func:`register_vss` nor the
        ``semantic_search`` macro registers. The embed backfill needs this:
        it WRITES the store that ``message_embeddings`` reads, so a
        connection opened to run the backfill cannot bind that view first.
        Default ``False`` — an empty or absent store degrades to the empty
        fallback table, so registration is otherwise always safe.
    lance_uri
        Local Lance store directory; defaults to
        ``<corpus_root>/embeddings_lance`` (atif-embed's per-corpus default).
    expected_model, expected_dim
        Active embedder identity for :func:`register_vss`'s fail-loud guard.
    lake
        A lake already attached by
        :func:`atif_duck.infrastructure.lake.attach_lake_for_query`. When given,
        the raw relations are views over its tables (scoped as it says)
        instead of readers over ``corpus_root``'s per-session artifacts, and
        nothing is loaded eagerly. ``corpus_root`` still locates the
        default embeddings store, and the analytics parquets unless the lake
        spans every corpus: then each analytics view reads every lake
        corpus's parquets, so ``--all-corpora`` covers them as it covers the
        transcripts.
    lance_uris
        Several stores to bind ``message_embeddings`` over at once (one per
        corpus, for ``--all-corpora``); see :func:`register_vss_stores`.
        Overrides ``lance_uri``. An empty sequence binds no store:
        ``message_embeddings`` is the empty table.
    text_index
        The text index ``search_text`` reads
        (:class:`atif_duck.infrastructure.text_index.TextIndexLayout`), scoped
        as the lake is, or to ``corpus_root``'s name without one. ``None``
        (the default) loads nothing and creates the macro that refuses when
        called: a connection that never ranks text shouldn't load the lance
        extension for it.

    Raises
    ------
    duckdb.Error
        If any registration step fails (register-or-fail-loud).
    """
    from atif_duck.infrastructure.analytics import (
        register_analytics,
        register_analytics_macros,
    )
    from atif_duck.infrastructure.authorship import register_authorship
    from atif_duck.infrastructure.find_text import register_find_text
    from atif_duck.infrastructure.hybrid_search import register_hybrid_search
    from atif_duck.infrastructure.text_search import register_search_text

    if lake is not None:
        from atif_duck.infrastructure.lake import register_lake_raw

        sources = register_lake_raw(con, lake)
    else:
        sources = register_raw(con, corpus_root)
    register_views(con)
    if not skip_vss and lance_uris is not None:
        register_vss_stores(
            con, lance_uris=lance_uris, expected_model=expected_model, expected_dim=expected_dim
        )
    elif not skip_vss:
        register_vss(
            con,
            lance_uri=lance_uri if lance_uri is not None else corpus_root / "embeddings_lance",
            expected_model=expected_model,
            expected_dim=expected_dim,
        )
    register_macros(con, pricing=pricing, skip_vss=skip_vss)
    register_authorship(con)
    register_find_text(con)
    registered = register_analytics(con, *analytics_roots(corpus_root, lake))
    register_analytics_macros(con, registered)
    corpus = lake.corpus if lake is not None else corpus_root.name
    register_search_text(con, text_index, corpus)
    if not skip_vss:
        # After both of its arms: ``search_text`` and ``message_embeddings``.
        register_hybrid_search(con, text_index, corpus)
    return sources

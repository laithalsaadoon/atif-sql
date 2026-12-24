# SPDX-License-Identifier: Apache-2.0

"""The typed columnar files: names, schema version, column shapes.

``session_events.parquet`` is what the loader stages for a session beside its
spine rows (:mod:`atif_duck.infrastructure.columnar`): one row per kept
non-message record, exactly the ``session_events`` view's columns, built from
the session's ``session_events.jsonl``.

The other four names are an older corpus layout's. Materialize once wrote
five parquet files into each session directory (``session.parquet``,
``steps.parquet``, ``tool_calls.parquet``, ``tool_results.parquet`` and
``session_events.parquet``), a cache of what the views then computed from
``trajectory.json``, claimed by ``meta.json``'s ``columnar_schema``. Nothing
writes them now and no reader opens them: every session is read from its
stored document. The names stay so that ``atif-sql corpus slim`` can find the
files and remove them.

:data:`COLUMNAR_SCHEMA_VERSION` is part of the lake's recorded identity
(:mod:`atif_duck.domain.lake`): bump it with a change to the staged events
file's columns.

Pure constants and path arithmetic: no duckdb import, no filesystem access.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from atif_duck.domain import artifacts
from atif_duck.domain.catalog import VIEW_SCHEMA

if TYPE_CHECKING:
    from pathlib import Path

#: Bump when a column or type of the staged events file changes. The lake
#: records the value it was loaded under, so a bump rebuilds it.
#:
#: 2: ``session_events.parquet`` added. 3: the last version whose value an
#: old-layout session's ``meta.json`` can carry.
COLUMNAR_SCHEMA_VERSION: int = 3

#: The ``meta.json`` key an old-layout session records its parquet files'
#: schema under. Absent on every session materialize writes now.
META_COLUMNAR_KEY: str = "columnar_schema"

SESSION_PARQUET: str = "session.parquet"
STEPS_PARQUET: str = "steps.parquet"
TOOL_CALLS_PARQUET: str = "tool_calls.parquet"
TOOL_RESULTS_PARQUET: str = "tool_results.parquet"
#: The ``session_events`` view's rows, built from the session's
#: ``session_events.jsonl``.
SESSION_EVENTS_PARQUET: str = "session_events.parquet"

#: Every columnar filename of the old layout.
COLUMNAR_FILENAMES: tuple[str, ...] = (
    SESSION_PARQUET,
    STEPS_PARQUET,
    TOOL_CALLS_PARQUET,
    TOOL_RESULTS_PARQUET,
    SESSION_EVENTS_PARQUET,
)

#: The JSON artifact the ``session_events`` rows come from (atif-corpus writes
#: it, compressed on a current corpus: see :mod:`atif_duck.domain.artifacts`).
SESSION_EVENTS_JSONL: str = artifacts.SESSION_EVENTS_JSONL

#: The session row's columns: ``session_id_path`` is the session directory
#: name, the canonical key every view uses as ``session_id``; the rest are
#: what the ``sessions`` view reads of a session's root trajectory, the shape
#: :data:`atif_duck.domain.raw_readers.TRAJECTORY_RELATION_COLUMNS` is built
#: from.
SESSION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("session_id_path", "VARCHAR"),
    ("schema_version", "VARCHAR"),
    ("session_id", "VARCHAR"),
    ("trajectory_id", "VARCHAR"),
    ("agent", "STRUCT(name VARCHAR, version VARCHAR, model_name VARCHAR, extra JSON)"),
    (
        "final_metrics",
        (
            "STRUCT(total_prompt_tokens BIGINT, total_completion_tokens BIGINT, "
            "total_cached_tokens BIGINT, total_cost_usd DOUBLE, total_steps BIGINT, extra JSON)"
        ),
    ),
    ("extra", "JSON"),
)

#: Column shape of the staged events file: its view's catalog columns, so
#: the catalog stays the one place a column is declared.
COLUMNAR_SCHEMAS: dict[str, tuple[tuple[str, str], ...]] = {
    SESSION_EVENTS_PARQUET: VIEW_SCHEMA["session_events"],
}


def columnar_paths(session_dir: Path) -> tuple[Path, ...]:
    """The five old-layout columnar paths inside one session directory."""
    return tuple(session_dir / name for name in COLUMNAR_FILENAMES)

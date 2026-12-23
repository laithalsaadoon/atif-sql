# SPDX-License-Identifier: Apache-2.0

"""The statements that read one corpus's sessions back out of the lake, a batch at a time.

The LLM pipelines (atif-analytics) walk a corpus session by session: bounds
for every session, then the steps of the ones a gate or the renderer needs.
:class:`atif_duck.infrastructure.lake_sessions.LakeSessionReader` runs these
statements for them (atif-cli adapts its rows to atif-analytics' session
port, since the two packages may not import each other).

Every statement is a module constant over the lake tables of
:mod:`atif_duck.domain.lake`, so the AST audit in
``tests/test_sql_text_boundaries.py`` reads them like any other constant. The
corpus and the session ids are bound parameters; a batch of ids is one
``VARCHAR[]`` parameter.

Row order. A step's tool calls and results have no ordinal column; their
order is the order the writer inserted them in, which the lake keeps as
``rowid`` (DuckLake numbers a data file's rows from its ``row_id_start``, and
merges keep the numbers). The writer inserts the step-level tables
(:data:`atif_duck.domain.lake.SOURCE_ORDERED_TABLES`) on one thread so that order is the source
order; the statements below sort by ``step_id`` and then ``rowid``.

Pure constants: no duckdb import, no filesystem access.
"""

from __future__ import annotations

from atif_duck.domain.compat import ORDER_COLUMN, RAW_ORDERED_SQL
from atif_duck.domain.lake import LAKE_ALIAS, LAKE_COMPAT_SOURCE, SESSION_KEY
from atif_duck.domain.raw_readers import (
    CORPUS_COLUMN,
    RAW_EDGES,
    RAW_SESSION_EVENTS,
    RAW_STEPS,
    RAW_TOOL_CALLS,
    RAW_TOOL_RESULTS,
    RAW_TRAJECTORIES,
    SESSION_ID_PATH,
)
from atif_duck.domain.sql_literal import SqlFragment

_SCOPE: str = f"{CORPUS_COLUMN} = ? AND {SESSION_KEY} IN (SELECT unnest(?::VARCHAR[]))"
_STEP_ORDER: str = f"ORDER BY {SESSION_KEY}, step_id"
#: A step's calls and results in the order the document holds them.
_ORDER: str = f"{_STEP_ORDER}, {ORDER_COLUMN}"

#: ``(session_id, materialized_at, source_mtime_ns)`` for every session of a
#: corpus (param: corpus). What a session's ``meta.json`` said when the lake
#: loaded it, so a reader can tell a current session from one the lake holds an
#: older write of.
SESSION_FRESHNESS_SQL: SqlFragment = SqlFragment(
    f"SELECT {SESSION_KEY}, materialized_at, source_mtime_ns "  # noqa: S608  # nosec B608 - constants only; corpus is bound
    f"FROM {LAKE_ALIAS}.session_meta WHERE {CORPUS_COLUMN} = ?"
)

#: ``(session_id, newest record ts)`` for every session of a corpus (param:
#: corpus): the checkpoint's first bound, from ``edges`` like the file path.
LAST_EDGE_TS_SQL: SqlFragment = SqlFragment(
    f"SELECT {SESSION_KEY}, max(ts) FROM {LAKE_ALIAS}.edges "  # noqa: S608  # nosec B608 - constants only; corpus is bound
    f"WHERE {CORPUS_COLUMN} = ? GROUP BY 1"
)

#: Every step of a batch of sessions without its tool payloads (params:
#: corpus, ids): ``(session_id, step_id, ts, source, message, is_sidechain,
#: is_compact_summary, source_uuids, agent_id, origin, is_meta)``.
TURNS_SQL: SqlFragment = SqlFragment(
    "SELECT "  # noqa: S608  # nosec B608 - constants only; corpus and ids are bound
    f"{SESSION_KEY}, step_id, ts, source, message, is_sidechain, is_compact_summary, "
    "CAST(source_uuids AS VARCHAR), agent_id, origin, is_meta "
    f"FROM {LAKE_COMPAT_SOURCE['steps']} WHERE {_SCOPE} {_STEP_ORDER}"
)

#: ``(session_id, step_id)`` of every step with an error result in a batch
#: (params: corpus, ids). The gates need the flag, not the result bodies.
ERROR_STEPS_SQL: SqlFragment = SqlFragment(
    f"SELECT DISTINCT {SESSION_KEY}, step_id FROM {LAKE_COMPAT_SOURCE['tool_results']} "  # noqa: S608  # nosec B608 - constants only; corpus and ids are bound
    f"WHERE {_SCOPE} AND is_error"
)

#: Every tool call of a batch, in source order (params: corpus, ids):
#: ``(session_id, step_id, tool_name, tool_input, tool_use_id)`` with the input
#: as JSON text.
TOOL_CALLS_SQL: SqlFragment = SqlFragment(
    f"SELECT {SESSION_KEY}, step_id, tool_name, CAST(tool_input AS VARCHAR), tool_use_id "  # noqa: S608  # nosec B608 - constants only; corpus and ids are bound
    f"FROM {LAKE_COMPAT_SOURCE['tool_calls']} WHERE {_SCOPE} {_ORDER}"
)

#: The declared subagents of one session (params: corpus, session id): the
#: ``subagents`` member of the trajectory's ``extra``, as JSON text (NULL when
#: the session declared none). The list the ``subagents`` view unnests.
SUBAGENTS_SQL: SqlFragment = SqlFragment(
    "SELECT CAST(json_extract(extra, '$.subagents') AS VARCHAR) "  # noqa: S608  # nosec B608 - constants only; corpus and the id are bound
    f"FROM {LAKE_COMPAT_SOURCE['sessions']} WHERE {CORPUS_COLUMN} = ? AND {SESSION_KEY} = ?"
)

#: Every tool result of a batch, in source order (params: corpus, ids):
#: ``(session_id, step_id, tool_use_id, content, is_error)`` with the content
#: as JSON text.
TOOL_RESULTS_SQL: SqlFragment = SqlFragment(
    f"SELECT {SESSION_KEY}, step_id, tool_use_id, CAST(content AS VARCHAR), is_error "  # noqa: S608  # nosec B608 - constants only; corpus and ids are bound
    f"FROM {LAKE_COMPAT_SOURCE['tool_results']} WHERE {_SCOPE} {_ORDER}"
)

#: The queued-command events of one session, in source order (params: corpus,
#: session id): ``(ts, payload)`` with the payload as JSON text. A background
#: task's completion notice is one of these.
QUEUED_COMMANDS_SQL: SqlFragment = SqlFragment(
    f"SELECT ts, CAST(payload AS VARCHAR) FROM {LAKE_ALIAS}.session_events "  # noqa: S608  # nosec B608 - constants only; corpus and the id are bound
    f"WHERE {CORPUS_COLUMN} = ? AND {SESSION_KEY} = ? "
    "AND event_type = 'attachment' AND subtype = 'queued_command' ORDER BY seq"
)

#: The non-empty raw-record uuids of one session (params: corpus, session id).
EDGE_UUIDS_SQL: SqlFragment = SqlFragment(
    f"SELECT DISTINCT uuid FROM {LAKE_ALIAS}.edges "  # noqa: S608  # nosec B608 - constants only; corpus and the id are bound
    f"WHERE {CORPUS_COLUMN} = ? AND {SESSION_KEY} = ? AND uuid IS NOT NULL AND uuid <> ''"
)

# ---------------------------------------------------------------------------
# The same reads over a registration that staged the sessions itself
# ---------------------------------------------------------------------------
# A reader with no lake stages the sessions it is asked about from their
# stored documents (:func:`atif_duck.infrastructure.registry.register_raw`
# with ``session_ids``) and runs these over the raw relations that
# registration binds. They return the columns of their lake counterparts, in
# the same order. The connection holds one corpus, so only the session ids
# are bound.

_STAGED_SCOPE: str = "session_id IN (SELECT unnest(?::VARCHAR[]))"
_STAGED_STEP_ORDER: str = "ORDER BY session_id, step_id"
_STAGED_ORDER: str = f"{_STAGED_STEP_ORDER}, {ORDER_COLUMN}"

#: :data:`TURNS_SQL` over the staged rows (param: ids).
STAGED_TURNS_SQL: SqlFragment = SqlFragment(
    "SELECT session_id, step_id, ts, source, message, is_sidechain, is_compact_summary, "  # noqa: S608  # nosec B608 - constants only; the ids are bound
    "CAST(source_uuids AS VARCHAR), agent_id, origin, is_meta "
    f"FROM {RAW_STEPS} WHERE {_STAGED_SCOPE} {_STAGED_STEP_ORDER}"
)

#: :data:`ERROR_STEPS_SQL` over the staged rows (param: ids).
STAGED_ERROR_STEPS_SQL: SqlFragment = SqlFragment(
    f"SELECT DISTINCT session_id, step_id FROM {RAW_TOOL_RESULTS} "  # noqa: S608  # nosec B608 - constants only; the ids are bound
    f"WHERE {_STAGED_SCOPE} AND is_error"
)

#: :data:`TOOL_CALLS_SQL` over the staged rows (param: ids).
STAGED_TOOL_CALLS_SQL: SqlFragment = SqlFragment(
    "SELECT session_id, step_id, tool_name, CAST(tool_input AS VARCHAR), tool_use_id "  # noqa: S608  # nosec B608 - constants only; the ids are bound
    f"FROM {RAW_ORDERED_SQL[RAW_TOOL_CALLS]} WHERE {_STAGED_SCOPE} {_STAGED_ORDER}"
)

#: :data:`TOOL_RESULTS_SQL` over the staged rows (param: ids).
STAGED_TOOL_RESULTS_SQL: SqlFragment = SqlFragment(
    "SELECT session_id, step_id, tool_use_id, CAST(content AS VARCHAR), is_error "  # noqa: S608  # nosec B608 - constants only; the ids are bound
    f"FROM {RAW_ORDERED_SQL[RAW_TOOL_RESULTS]} WHERE {_STAGED_SCOPE} {_STAGED_ORDER}"
)

#: :data:`SUBAGENTS_SQL` over the staged rows (param: session id).
STAGED_SUBAGENTS_SQL: SqlFragment = SqlFragment(
    "SELECT CAST(json_extract(extra, '$.subagents') AS VARCHAR) "  # noqa: S608  # nosec B608 - constants only; the id is bound
    f"FROM {RAW_TRAJECTORIES} WHERE {SESSION_ID_PATH} = ?"
)

#: :data:`QUEUED_COMMANDS_SQL` over the staged rows (param: session id).
STAGED_QUEUED_COMMANDS_SQL: SqlFragment = SqlFragment(
    f"SELECT ts, CAST(payload AS VARCHAR) FROM {RAW_SESSION_EVENTS} "  # noqa: S608  # nosec B608 - constants only; the id is bound
    "WHERE session_id = ? AND event_type = 'attachment' AND subtype = 'queued_command' "
    "ORDER BY seq"
)

#: :data:`EDGE_UUIDS_SQL` over the staged rows (param: session id).
STAGED_EDGE_UUIDS_SQL: SqlFragment = SqlFragment(
    f"SELECT DISTINCT uuid FROM {RAW_EDGES} "  # noqa: S608  # nosec B608 - constants only; the id is bound
    f"WHERE {SESSION_ID_PATH} = ? AND uuid IS NOT NULL AND uuid <> ''"
)

__all__ = [
    "EDGE_UUIDS_SQL",
    "ERROR_STEPS_SQL",
    "LAST_EDGE_TS_SQL",
    "QUEUED_COMMANDS_SQL",
    "SESSION_FRESHNESS_SQL",
    "STAGED_EDGE_UUIDS_SQL",
    "STAGED_ERROR_STEPS_SQL",
    "STAGED_QUEUED_COMMANDS_SQL",
    "STAGED_SUBAGENTS_SQL",
    "STAGED_TOOL_CALLS_SQL",
    "STAGED_TOOL_RESULTS_SQL",
    "STAGED_TURNS_SQL",
    "SUBAGENTS_SQL",
    "TOOL_CALLS_SQL",
    "TOOL_RESULTS_SQL",
    "TURNS_SQL",
]

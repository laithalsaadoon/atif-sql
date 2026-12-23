# SPDX-License-Identifier: Apache-2.0

"""The ``session_events`` column expressions, written once.

A session's steps, tool calls and tool results reach every reader as ATIF v2
spine rows (:mod:`atif_duck.domain.spine_rows`), and the relations the views
read are ``SELECT`` statements over those
(:mod:`atif_duck.domain.compat`). ``session_events`` is the one typed
relation no trajectory holds: its rows come from the session's
``session_events.jsonl`` sidecar, and these are the expressions that type one
line of it (:mod:`atif_duck.infrastructure.columnar` applies them).

Pure string building. No duckdb import; the caller owns the connection.
Every expression comes back typed :data:`~atif_duck.domain.sql_literal.SqlFragment`:
this module is one of the three producers of SQL text (with the catalog and
``sql_literal``), and nothing here reads a value from outside the process.
"""

from __future__ import annotations

from atif_duck.domain.sql_literal import SqlFragment

#: ``session_events`` columns after ``session_id``, over an ``ev`` JSON column
#: holding one whole ``session_events.jsonl`` line, which the producer hands
#: in as text.
#: ``payload`` is the bounded record body (a parsed JSON value); ``ts`` is NULL
#: for the record types that carry no timestamp (``cost-state``, ``mode``).
EVENT_COLUMNS: tuple[tuple[str, str], ...] = (
    ("json_extract(ev, '$.seq')::BIGINT", "seq"),
    ("json_extract_string(ev, '$.ts')::TIMESTAMP", "ts"),
    ("json_extract_string(ev, '$.event_type')", "event_type"),
    ("json_extract_string(ev, '$.subtype')", "subtype"),
    ("json_extract_string(ev, '$.uuid')", "uuid"),
    ("json_extract_string(ev, '$.parent_uuid')", "parent_uuid"),
    ("json_extract_string(ev, '$.tool_use_id')", "tool_use_id"),
    ("coalesce(json_extract(ev, '$.is_sidechain')::BOOLEAN, false)", "is_sidechain"),
    ("json_extract_string(ev, '$.source_file')", "source_file"),
    ("json_extract(ev, '$.payload')", "payload"),
    ("json_extract(ev, '$.payload_bytes')::BIGINT", "payload_bytes"),
    ("coalesce(json_extract(ev, '$.payload_truncated')::BOOLEAN, false)", "payload_truncated"),
)


def render(columns: tuple[tuple[str, str], ...]) -> SqlFragment:
    """Join ``(expression, alias)`` pairs into a SELECT list body."""
    return SqlFragment(",\n    ".join(f"{expression} AS {alias}" for expression, alias in columns))


__all__ = ["EVENT_COLUMNS", "render"]

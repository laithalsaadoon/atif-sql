# SPDX-License-Identifier: Apache-2.0

"""Shared helpers for the spine tests: the vendored upstream fixtures and the no-drop check.

``dropped_paths`` is the check the loader is held to. Given the records of one
or more ATIF v2 trajectories documents and the spine tables read back from
disk, it returns every non-null leaf of every record that cannot be found
where the loader's rules put it:

* a session, trajectory or step member in its table row, at the same path;
* a member of ``step.actions[i]`` in the ``actions`` row with that
  ``action_index``;
* a top-level extension record in ``extensions`` under its namespace;
* a value the typed tables have no column for in ``extensions`` under the
  unmapped namespace, with the record and path it came from;
* a member of the ``meta`` record in the ``extensions`` row under the meta
  namespace, at the same path. Its ``schema_version`` is a column of every
  row; its ``document_type`` and its ``manifest`` are the two members the
  loader does not keep (:data:`META_NOT_KEPT`).

An empty list is "nothing was dropped". The tests that use it also plant a
key and take the loader's router away, to show the list is not always empty.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

import duckdb

from atif_duck.domain.spine import (
    ACTIONS,
    EXTENSIONS,
    META_NAMESPACE,
    SESSIONS,
    SPINE_TABLE_NAMES,
    SPINE_TABLES,
    STEPS,
    TRAJECTORIES,
    UNMAPPED_NAMESPACE,
    SpineType,
)
from atif_duck.infrastructure.spine_stage import staged_spine_paths

#: The upstream files vendored for these tests, under the paths they have upstream.
UPSTREAM = Path(__file__).resolve().parent / "fixtures" / "atif_upstream"
REFERENCE_TRAJECTORIES = UPSTREAM / "spec" / "v2.0" / "examples" / "session.atif.jsonl"
REFERENCE_EVENTS = UPSTREAM / "spec" / "v2.0" / "examples" / "session.atif-e.jsonl"
VALID_TRAJECTORIES = sorted(
    (UPSTREAM / "conformance" / "v2" / "trajectories" / "valid").glob("*/input.atif.jsonl")
)
INVALID_TRAJECTORIES = sorted(
    (UPSTREAM / "conformance" / "v2" / "trajectories" / "invalid").glob("*/input.atif.jsonl")
)
READER_CASES = sorted((UPSTREAM / "conformance" / "v2" / "reader").glob("*/input.*"))
V1_CASES = sorted((UPSTREAM / "conformance" / "v1" / "valid").glob("*/input.json"))


#: The first record of a trajectories document.
META_RECORD: dict[str, Any] = {
    "type": "meta",
    "meta": {"schema_version": "ATIF-v2.0", "document_type": "trajectories"},
}


def trajectory_record(
    session_id: str | None, trajectory_id: str, *, agent: str = "some-harness", **members: Any
) -> dict[str, Any]:
    """A ``trajectory`` record; ``members`` are the trajectory's own (lineage, metrics)."""
    record: dict[str, Any] = {"type": "trajectory", "trajectory_id": trajectory_id}
    if session_id is not None:
        record["session_id"] = session_id
    record["trajectory"] = {"agent": {"name": agent, "version": "1.0"}, **members}
    return record


def step_record(
    session_id: str | None,
    trajectory_id: str,
    step_id: int,
    source: str = "agent",
    text: str = "text",
    **members: Any,
) -> dict[str, Any]:
    """A ``step`` record with one text part, started ``step_id`` seconds into a fixed minute."""
    step = {
        "step_id": step_id,
        "source": source,
        "content": [{"type": "text", "text": text}],
        "start_time": f"2026-03-01T10:00:{step_id:02d}Z",
        **members,
    }
    record: dict[str, Any] = {"type": "step", "trajectory_id": trajectory_id, "step": step}
    if session_id is not None:
        record["session_id"] = session_id
    return record


def tool_action(
    action_id: str,
    name: str = "Bash",
    arguments: dict[str, Any] | None = None,
    output: str | None = "ok",
    **members: Any,
) -> dict[str, Any]:
    """A tool action with a text output (``output=None``: no output at all)."""
    action: dict[str, Any] = {
        "action_id": action_id,
        "type": "tool",
        "name": name,
        "arguments": {"command": "ls"} if arguments is None else arguments,
        **members,
    }
    if output is not None:
        action["output"] = [{"type": "text", "text": output}]
    return action


def read_records(path: Path) -> list[dict[str, Any]]:
    """The JSON records of an NDJSON file, as written."""
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def _parsed(value: Any, column: SpineType) -> Any:
    """``value`` as read from DuckDB with every JSON column parsed back into a JSON value."""
    if value is None:
        return None
    if column.kind == "json":
        return json.loads(value) if isinstance(value, str) else value
    if column.kind == "struct" and isinstance(value, Mapping):
        return {
            name: _parsed(value.get(name), member)
            for name, member in column.fields
            if name in value
        }
    if column.kind == "list" and isinstance(value, list) and column.element is not None:
        return [_parsed(member, column.element) for member in value]
    return value


def read_staged(directory: Path) -> dict[str, list[dict[str, Any]]]:
    """Every staged spine table as rows keyed by column, JSON columns parsed."""
    tables: dict[str, list[dict[str, Any]]] = {}
    con = duckdb.connect(":memory:")
    try:
        con.execute("SET TimeZone = 'UTC'")
        for name, path in zip(SPINE_TABLE_NAMES, staged_spine_paths(directory), strict=True):
            cursor = con.execute("SELECT * FROM read_parquet(?)", [str(path)])
            columns = [description[0] for description in cursor.description]
            row_type = SPINE_TABLES[name].row_type()
            rows = []
            for values in cursor.fetchall():
                row = dict(zip(columns, values, strict=True))
                for column, column_type in row_type.fields:
                    row[column] = _parsed(row.get(column), column_type)
                rows.append(row)
            tables[name] = rows
    finally:
        con.close()
    return tables


def _leaves(value: Any, path: tuple[Any, ...] = ()) -> Iterator[tuple[tuple[Any, ...], Any]]:
    if isinstance(value, Mapping):
        for key, member in value.items():
            yield from _leaves(member, (*path, key))
    elif isinstance(value, list):
        for index, member in enumerate(value):
            yield from _leaves(member, (*path, index))
    elif value is not None:
        yield path, value


def _same(expected: Any, stored: Any) -> bool:
    if isinstance(stored, datetime) and isinstance(expected, str):
        return datetime.fromisoformat(expected) == stored
    if isinstance(expected, bool) or isinstance(stored, bool):
        return expected is stored
    return bool(expected == stored)


_MISSING = object()


def _walk(value: Any, path: Sequence[Any]) -> Any:
    for part in path:
        if (isinstance(part, int) and isinstance(value, list) and part < len(value)) or (
            isinstance(value, Mapping) and part in value
        ):
            value = value[part]
        else:
            return _MISSING
    return value


def _path_text(path: Sequence[Any]) -> str:
    """A path the way the row builder spells it in an unmapped row."""
    text = ""
    for part in path:
        if isinstance(part, int):
            text += f"[{part}]"
        else:
            text += f".{part}" if text else str(part)
    return text


#: The ``meta`` members the loader does not keep as a value of their own.
META_NOT_KEPT = frozenset({"schema_version", "document_type", "manifest"})


def dropped_paths(
    documents: Sequence[Sequence[Mapping[str, Any]]],
    tables: Mapping[str, Sequence[Mapping[str, Any]]],
) -> list[str]:
    """Every non-null leaf of every record of ``documents`` that ``tables`` do not hold."""
    sessions = {row["session_id"]: row for row in tables[SESSIONS]}
    trajectories = {row["trajectory_id"]: row for row in tables[TRAJECTORIES]}
    steps = {(row["trajectory_id"], row["step_id"]): row for row in tables[STEPS]}
    actions = {
        (row["trajectory_id"], row["step_id"], row["action_index"]): row for row in tables[ACTIONS]
    }
    extensions = [
        row
        for row in tables[EXTENSIONS]
        if row["namespace"] not in {UNMAPPED_NAMESPACE, META_NAMESPACE}
    ]
    metas = [row["data"] for row in tables[EXTENSIONS] if row["namespace"] == META_NAMESPACE]
    unmapped: dict[tuple[Any, ...], Any] = {}
    for row in tables[EXTENSIONS]:
        if row["namespace"] == UNMAPPED_NAMESPACE:
            data = row["data"]
            key = (
                data["record"],
                row["trajectory_id"],
                data.get("step_id"),
                data.get("action_id"),
                data["path"],
            )
            unmapped[key] = data["value"]

    dropped: list[str] = []

    def check(
        label: str,
        record_kind: str,
        trajectory_id: str | None,
        step_id: int | None,
        row: Mapping[str, Any] | None,
        payload: Any,
        action_id: str | None = None,
    ) -> None:
        for path, leaf in _leaves(payload):
            stored = _walk(row, path) if row is not None else _MISSING
            if stored is not _MISSING and _same(leaf, stored):
                continue
            for cut in range(1, len(path) + 1):
                key = (record_kind, trajectory_id, step_id, action_id, _path_text(path[:cut]))
                held = unmapped.get(key, _MISSING)
                if held is not _MISSING and _same(leaf, _walk(held, path[cut:])):
                    break
            else:
                dropped.append(f"{label}.{_path_text(path)}")

    for records in documents:
        head = records[0]
        meta = {key: value for key, value in head["meta"].items() if key not in META_NOT_KEPT}
        for path, leaf in _leaves(meta):
            if not any(_same(leaf, _walk(data, path)) for data in metas):
                dropped.append(f"meta.{_path_text(path)}")
        envelope = {key: value for key, value in head.items() if key not in {"type", "meta"}}
        check("meta", "meta", None, None, None, envelope)
        versions = {
            row["schema_version"]
            for name in (SESSIONS, TRAJECTORIES, EXTENSIONS)
            for row in tables[name]
        }
        if versions and head["meta"].get("schema_version") not in versions:
            dropped.append("meta.schema_version")
        for record in records[1:]:
            kind = record.get("type")
            session_id, trajectory_id = record.get("session_id"), record.get("trajectory_id")
            if kind == "session":
                check(
                    f"session[{session_id}]",
                    "session",
                    None,
                    None,
                    sessions.get(session_id),
                    record["session"],
                )
            elif kind == "trajectory":
                check(
                    f"trajectory[{trajectory_id}]",
                    "trajectory",
                    trajectory_id,
                    None,
                    trajectories.get(trajectory_id),
                    record["trajectory"],
                )
            elif kind == "step":
                step = record["step"]
                step_id = step["step_id"]
                label = f"step[{trajectory_id}/{step_id}]"
                body = {key: value for key, value in step.items() if key != "actions"}
                check(
                    label, "step", trajectory_id, step_id, steps.get((trajectory_id, step_id)), body
                )
                for index, action in enumerate(step.get("actions") or []):
                    check(
                        f"{label}.actions[{index}]",
                        "action",
                        trajectory_id,
                        step_id,
                        actions.get((trajectory_id, step_id, index)),
                        action,
                        action.get("action_id"),
                    )
            elif kind == "extension":
                payload = record["extension"]
                held = any(
                    row["namespace"] == payload.get("namespace")
                    and row["data"] == payload.get("data")
                    and row["trajectory_id"] == trajectory_id
                    and row["session_id"] == session_id
                    for row in extensions
                )
                if not held:
                    dropped.append(f"extension[{payload.get('namespace')}]")
    return dropped


__all__ = [
    "INVALID_TRAJECTORIES",
    "META_NOT_KEPT",
    "META_RECORD",
    "READER_CASES",
    "REFERENCE_EVENTS",
    "REFERENCE_TRAJECTORIES",
    "UPSTREAM",
    "V1_CASES",
    "VALID_TRAJECTORIES",
    "dropped_paths",
    "read_records",
    "read_staged",
    "step_record",
    "tool_action",
    "trajectory_record",
]

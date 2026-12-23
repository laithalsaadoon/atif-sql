# SPDX-License-Identifier: Apache-2.0

"""Turn the records of ATIF v2 trajectories documents into rows of the spine tables.

One :class:`SpineRowBuilder` holds one lake session. It is handed each of the
session's documents as a list of JSON records, the first a ``meta`` record
(:meth:`SpineRowBuilder.add_document`), and :meth:`SpineRowBuilder.finish`
returns the rows of the five spine tables (:mod:`atif_duck.domain.spine`).

What a reader of ATIF v2 owes a document, and where each is kept here:

* Dispatch is on the first record, never on a file name: a document whose
  first record is not a ``meta`` record of ``document_type: "trajectories"``
  is refused (:class:`SpineDocumentError`). The SDK's loader has already
  turned a v1 file or an events document into such records by then.
* A record of a type this module does not know is skipped and counted
  (:attr:`SpineRows.skipped_records`); so is a ``meta`` record after the first.
* ``step`` records are taken in any order, interleaved across trajectories.
* A ``session`` record is upserted on its ``session_id``, a ``trajectory``
  record on its ``trajectory_id`` and a ``step`` record on its
  ``(trajectory_id, step_id)``: the last one read wins, so a session whose
  trajectories arrive in several documents, each repeating the session record,
  ends as one ``sessions`` row.

Nothing a record holds is dropped, with two exceptions that are stated
rather than silent: the ``meta`` record's ``manifest`` (a preview of the
document's own records, which goes stale the moment a stored document is
upserted), and a record of an unknown type, which the SDK's reader removes
before this module sees the document. Every other member of the ``meta``
record is kept as one ``extensions`` row under
:data:`~atif_duck.domain.spine.META_NAMESPACE`. Every value of every other
record is placed by walking the record
beside the table's column types (:class:`~atif_duck.domain.spine.SpineType`):
a key the table has a column or a struct field for goes there, a ``JSON``
column takes its whole value, ``step.actions[]`` becomes ``actions`` rows with
``step_id`` and ``action_index``, and a top-level ``extension`` record becomes
an ``extensions`` row under its own namespace. A key with no place (a field a
later ATIF minor added, a producer's own key outside ``extensions``) becomes an
``extensions`` row under :data:`~atif_duck.domain.spine.UNMAPPED_NAMESPACE`
whose ``data`` names the record, the path and the value. The no-drop test in
``tests/test_spine_no_drop.py`` reads the tables back and checks every non-null
leaf of every input record against them.

The lake's own columns (``lake_*``) are filled here too, from the same
records: the step's number across the session, the owning trajectory's depth,
which subagent it belongs to, which trajectory is the session's root, the
stored document's path, the keys a step and an action have across the session
(:data:`~atif_duck.domain.spine.LAKE_STEP_KEY`,
:data:`~atif_duck.domain.spine.LAKE_ACTION_KEY`), and, for a step its
document writes as several steps, the whole step on the first of them
(:data:`~atif_duck.domain.spine.LAKE_PARTS`).

Pure functions over JSON values: no duckdb import, no SDK import, no I/O.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final

from atif_duck.domain.atif_sql_extension import STEP_PRIMARY_UUID, TRAJECTORY_AGENT_ID
from atif_duck.domain.spine import (
    ACTIONS,
    EXTENSION_NAMESPACE,
    EXTENSIONS,
    LAKE_ACTION_KEY,
    LAKE_DEPTH,
    LAKE_DOCUMENT_PATH,
    LAKE_PARENT_ACTION_KEY,
    LAKE_PARENT_SUBAGENT_ID,
    LAKE_PARTS,
    LAKE_PARTS_TOKEN_COUNTS,
    LAKE_SESSION_ROOT,
    LAKE_SPAWN_DEPTH,
    LAKE_STEP_ID,
    LAKE_STEP_KEY,
    LAKE_SUBAGENT_ID,
    META_NAMESPACE,
    SESSIONS,
    SPINE_TABLE_NAMES,
    SPINE_TABLES,
    STEP_START_HELPER,
    STEPS,
    TEXT_PART_SEPARATOR,
    TRAJECTORIES,
    UNMAPPED_NAMESPACE,
    V1_NAMESPACE,
    SpineType,
)

#: The ``document_type`` this builder takes.
TRAJECTORIES_DOCUMENT: Final = "trajectories"

#: The key, inside a step's ``extensions[EXTENSION_NAMESPACE]``, of the number
#: the step has in the session read as one flat list of steps. The v1
#: ingestion path sets it on every step and the converter states it on every
#: step that list holds, so a step keeps the number its references and stored
#: narrations were written against wherever a later conversion makes the step.
SESSION_STEP_ID_KEY: Final = "session_step_id"

#: The ``parent_reason`` of a trajectory another one spawned to do delegated work.
SUBAGENT_REASON: Final = "subagent"

_META: Final = "meta"
#: The ``meta`` members that are not kept as the meta row's ``data``: the two
#: the builder reads (the version is a column of every row, and the document
#: type is the one this builder takes), and the manifest.
_META_NOT_KEPT: frozenset[str] = frozenset({"schema_version", "document_type", "manifest"})
_SESSION: Final = "session"
_TRAJECTORY: Final = "trajectory"
_STEP: Final = "step"
_EXTENSION: Final = "extension"

#: The columns of each table that the builder fills itself: the envelope's
#: identifiers and the derived ones. A payload key of the same name has no
#: place of its own and is kept as an unmapped value.
_BUILDER_COLUMNS: dict[str, frozenset[str]] = {
    SESSIONS: frozenset({"schema_version", "session_id"}),
    TRAJECTORIES: frozenset({"schema_version", "session_id", "trajectory_id"}),
    STEPS: frozenset({"session_id", "trajectory_id", "content_text", "content_reasoning"}),
    ACTIONS: frozenset(
        {
            "session_id",
            "trajectory_id",
            "step_id",
            "action_index",
            "original_trajectory_id",
            "output_text",
        }
    ),
}

#: The step member that is exploded into ``actions`` rows.
_STEP_ACTIONS: Final = "actions"


class SpineDocumentError(ValueError):
    """A document the builder cannot place: no leading ``meta``, or not a trajectories document."""


@dataclass(frozen=True, slots=True)
class SpineRows:
    """One session's rows, table by table, and what the builder left out of the typed tables."""

    #: ``{table: rows}`` for every spine table, each row a JSON object keyed by column.
    tables: dict[str, list[dict[str, Any]]]
    #: ``{record type: count}`` of the records skipped as unknown (a later ``meta`` included).
    skipped_records: dict[str, int]
    #: How many values went to the unmapped namespace of ``extensions``.
    unmapped_values: int


@dataclass(slots=True)
class _Context:
    """Where an unmapped value was found."""

    record: str
    schema_version: str | None
    session_id: str | None
    trajectory_id: str | None
    step_id: int | None = None
    action_id: str | None = None


@dataclass(slots=True)
class SpineRowBuilder:
    """Collects one lake session's documents and builds its spine rows."""

    #: What every step key of the session starts with, followed by a colon,
    #: or ``None`` to leave the keys as the session makes them. A loader names
    #: the session here when the session's ids are its producer's and nothing
    #: makes them differ from another session's
    #: (:data:`~atif_duck.domain.spine.LAKE_STEP_KEY`).
    step_key_scope: str | None = None
    _sessions: dict[str, dict[str, Any]] = field(default_factory=dict[str, dict[str, Any]])
    _trajectories: dict[str, dict[str, Any]] = field(default_factory=dict[str, dict[str, Any]])
    _steps: dict[tuple[str, int], dict[str, Any]] = field(
        default_factory=dict[tuple[str, int], dict[str, Any]]
    )
    _actions: dict[tuple[str, int], list[dict[str, Any]]] = field(
        default_factory=dict[tuple[str, int], list[dict[str, Any]]]
    )
    _extensions: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    _unmapped: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    _meta_rows: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    _skipped: dict[str, int] = field(default_factory=dict[str, int])

    def add_document(
        self, records: Iterable[Mapping[str, Any]], *, document_path: str | None = None
    ) -> None:
        """Take one document's records, the ``meta`` record first.

        Raises
        ------
        SpineDocumentError
            The first record is not a ``meta`` record of a trajectories document.
        """
        iterator = iter(records)
        first = next(iterator, None)
        meta = first.get(_META) if first is not None and first.get("type") == _META else None
        if not isinstance(meta, Mapping):
            msg = "a trajectories document starts with a meta record"
            raise SpineDocumentError(msg)
        if meta.get("document_type") != TRAJECTORIES_DOCUMENT:
            msg = f"document_type is {meta.get('document_type')!r}, not {TRAJECTORIES_DOCUMENT!r}"
            raise SpineDocumentError(msg)
        schema_version = meta.get("schema_version")
        version = schema_version if isinstance(schema_version, str) else None
        self._add_meta(first or {}, meta, version)
        for record in iterator:
            self._add_record(record, version, document_path)

    def _add_meta(
        self, record: Mapping[str, Any], meta: Mapping[str, Any], schema_version: str | None
    ) -> None:
        """Keep what the ``meta`` record carries beside its version, its type and its manifest."""
        kept = {
            key: value
            for key, value in meta.items()
            if key not in _META_NOT_KEPT and value is not None
        }
        if kept:
            self._meta_rows.append(
                {
                    "schema_version": schema_version,
                    "session_id": None,
                    "trajectory_id": None,
                    "namespace": META_NAMESPACE,
                    "data": kept,
                }
            )
        context = _Context(_META, schema_version, None, None)
        for key, value in record.items():
            if key not in {"type", _META}:
                self._keep_unmapped(context, key, value)

    def _add_record(
        self, record: Mapping[str, Any], schema_version: str | None, document_path: str | None
    ) -> None:
        kind = record.get("type")
        session_id = _text(record.get("session_id"))
        trajectory_id = _text(record.get("trajectory_id"))
        payload = record.get(kind) if isinstance(kind, str) else None
        if (
            not isinstance(kind, str)
            or not isinstance(payload, Mapping)
            or kind not in {_SESSION, _TRAJECTORY, _STEP, _EXTENSION}
            or (kind == _SESSION and session_id is None)
            or (kind in {_TRAJECTORY, _STEP} and trajectory_id is None)
        ):
            label = kind if isinstance(kind, str) else "(untyped)"
            self._skipped[label] = self._skipped.get(label, 0) + 1
            return
        context = _Context(kind, schema_version, session_id, trajectory_id)
        for key, value in record.items():
            if key not in {"type", "session_id", "trajectory_id", kind}:
                self._keep_unmapped(context, key, value)
        if kind == _SESSION and session_id is not None:
            row = self._typed_row(SESSIONS, payload, context)
            row.update(schema_version=schema_version, session_id=session_id)
            self._sessions[session_id] = row
        elif kind == _TRAJECTORY and trajectory_id is not None:
            row = self._typed_row(TRAJECTORIES, payload, context)
            row.update(
                schema_version=schema_version, session_id=session_id, trajectory_id=trajectory_id
            )
            row[LAKE_DOCUMENT_PATH] = document_path
            self._trajectories[trajectory_id] = row
        elif kind == _STEP and trajectory_id is not None:
            self._add_step(payload, context, trajectory_id)
        else:
            self._extensions.append(
                {
                    "schema_version": schema_version,
                    "session_id": session_id,
                    "trajectory_id": trajectory_id,
                    "namespace": _text(payload.get("namespace")),
                    "data": payload.get("data"),
                }
            )
            for key, value in payload.items():
                if key not in {"namespace", "data"}:
                    self._keep_unmapped(context, f"{_EXTENSION}.{key}", value)

    def _add_step(self, payload: Mapping[str, Any], context: _Context, trajectory_id: str) -> None:
        raw_step_id = payload.get("step_id")
        if isinstance(raw_step_id, bool) or not isinstance(raw_step_id, int):
            self._skipped[_STEP] = self._skipped.get(_STEP, 0) + 1
            return
        context.step_id = raw_step_id
        key = (trajectory_id, raw_step_id)
        row = self._typed_row(STEPS, payload, context, skip=frozenset({_STEP_ACTIONS}))
        row.update(session_id=context.session_id, trajectory_id=trajectory_id)
        row["content_text"] = _joined_text(payload.get("content"))
        row["content_reasoning"] = _joined_reasoning(payload.get("content"))
        self._steps[key] = row
        actions: list[dict[str, Any]] = []
        raw_actions = payload.get(_STEP_ACTIONS)
        if isinstance(raw_actions, list):
            for index, action in enumerate(raw_actions):
                if not isinstance(action, Mapping):
                    self._keep_unmapped(context, f"{_STEP_ACTIONS}[{index}]", action)
                    continue
                action_context = _Context(
                    "action",
                    context.schema_version,
                    context.session_id,
                    trajectory_id,
                    raw_step_id,
                    _text(action.get("action_id")),
                )
                action_row = self._typed_row(ACTIONS, action, action_context)
                action_row.update(
                    session_id=context.session_id,
                    trajectory_id=trajectory_id,
                    step_id=raw_step_id,
                    action_index=index,
                    original_trajectory_id=payload.get("original_trajectory_id"),
                    output_text=_joined_text(action.get("output")),
                )
                action_row[STEP_START_HELPER] = payload.get("start_time")
                actions.append(action_row)
        elif raw_actions is not None:
            self._keep_unmapped(context, _STEP_ACTIONS, raw_actions)
        self._actions[key] = actions

    def _typed_row(
        self,
        table: str,
        payload: Mapping[str, Any],
        context: _Context,
        *,
        skip: frozenset[str] = frozenset(),
    ) -> dict[str, Any]:
        row_type = SPINE_TABLES[table].row_type()
        reserved = _BUILDER_COLUMNS[table]
        row: dict[str, Any] = {}
        for key, value in payload.items():
            if key in skip:
                continue
            column = None if key in reserved else row_type.field_type(key)
            if column is None:
                self._keep_unmapped(context, key, value)
            else:
                row[key] = self._placed(value, column, key, context)
        return row

    def _placed(self, value: Any, column: SpineType, path: str, context: _Context) -> Any:
        """``value`` as the column holds it, with every key the type has no field for set aside."""
        if value is None or column.kind in {"json", "scalar"}:
            return value
        if column.kind == "struct":
            if not isinstance(value, Mapping):
                self._keep_unmapped(context, path, value)
                return None
            placed: dict[str, Any] = {}
            for key, member in value.items():
                member_type = column.field_type(key)
                if member_type is None:
                    self._keep_unmapped(context, f"{path}.{key}", member)
                else:
                    placed[key] = self._placed(member, member_type, f"{path}.{key}", context)
            return placed
        element = column.element
        if not isinstance(value, list) or element is None:
            self._keep_unmapped(context, path, value)
            return None
        return [
            self._placed(member, element, f"{path}[{index}]", context)
            for index, member in enumerate(value)
        ]

    def _keep_unmapped(self, context: _Context, path: str, value: Any) -> None:
        if value is None:
            return
        data: dict[str, Any] = {"record": context.record, "path": path, "value": value}
        if context.step_id is not None:
            data["step_id"] = context.step_id
        if context.action_id is not None:
            data["action_id"] = context.action_id
        self._unmapped.append(
            {
                "schema_version": context.schema_version,
                "session_id": context.session_id,
                "trajectory_id": context.trajectory_id,
                "namespace": UNMAPPED_NAMESPACE,
                "data": data,
            }
        )

    def finish(self) -> SpineRows:
        """The session's rows. The builder can take no more documents after this."""
        order = list(self._trajectories)
        for trajectory_id, _ in self._steps:
            if trajectory_id not in self._trajectories and trajectory_id not in order:
                order.append(trajectory_id)
        depths = {tid: _depth(tid, self._trajectories) for tid in order}
        root = _session_root(order, self._trajectories)
        spawns = {tid: _spawn_chain(tid, self._trajectories, root) for tid in order}
        subagents = {tid: chain[0] if chain else None for tid, chain in spawns.items()}
        for trajectory_id, row in self._trajectories.items():
            row[LAKE_SESSION_ROOT] = trajectory_id == root
            chain = spawns[trajectory_id]
            row[LAKE_SPAWN_DEPTH] = len(chain)
            row[LAKE_PARENT_SUBAGENT_ID] = chain[1] if len(chain) > 1 else None

        position = {tid: index for index, tid in enumerate(order)}
        keys = sorted(self._steps, key=lambda key: (position[key[0]], key[1]))
        in_order = _in_session_order(keys, self._steps)
        numbers, filed = _session_step_ids(in_order, self._steps)
        rank = {key: index for index, key in enumerate(in_order)}
        from_v1 = frozenset(
            tid for tid, row in self._trajectories.items() if _upgraded_from_v1(row)
        )
        _set_session_keys(self._steps, self._actions, from_v1, self.step_key_scope)
        _set_parent_action_keys(self._trajectories, self._steps, self._actions)
        parts = _parts_of(in_order, numbers, filed)
        steps: list[dict[str, Any]] = []
        actions: list[dict[str, Any]] = []
        for key in sorted(keys, key=lambda key: _numbered_first(numbers[key], rank[key])):
            row = self._steps[key]
            row[LAKE_STEP_ID] = numbers[key]
            row[LAKE_DEPTH] = depths[key[0]]
            row[LAKE_SUBAGENT_ID] = subagents[key[0]]
            row[LAKE_PARTS] = (
                _whole_step([row, *(self._steps[part] for part in parts[key])])
                if key in parts
                else None
            )
            steps.append(row)
            for action in self._actions[key]:
                action[LAKE_STEP_ID] = filed[key]
                actions.append(action)

        extensions: list[dict[str, Any]] = []
        for index, row in enumerate(self._extensions):
            extensions.append({**row, "extension_index": index})
        extensions.extend(self._meta_rows)
        # In an order the records' own order does not decide: a reader takes
        # steps interleaved, and the same document must load to the same rows.
        extensions.extend(sorted(self._unmapped, key=_unmapped_order))
        tables = {
            SESSIONS: list(self._sessions.values()),
            TRAJECTORIES: [self._trajectories[tid] for tid in order if tid in self._trajectories],
            STEPS: steps,
            ACTIONS: actions,
            EXTENSIONS: extensions,
        }
        return SpineRows(
            tables={name: tables[name] for name in SPINE_TABLE_NAMES},
            skipped_records=dict(self._skipped),
            unmapped_values=len(self._unmapped),
        )


def build_rows(
    documents: Sequence[tuple[Iterable[Mapping[str, Any]], str | None]],
    *,
    step_key_scope: str | None = None,
) -> SpineRows:
    """The rows of one lake session whose documents are ``(records, document path)`` pairs.

    ``step_key_scope`` is :attr:`SpineRowBuilder.step_key_scope`.
    """
    builder = SpineRowBuilder(step_key_scope=step_key_scope)
    for records, document_path in documents:
        builder.add_document(records, document_path=document_path)
    return builder.finish()


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _unmapped_order(row: Mapping[str, Any]) -> tuple[str, str, int, str, str]:
    data: Mapping[str, Any] = row["data"]
    return (
        str(data["record"]),
        str(row["trajectory_id"] or ""),
        int(data.get("step_id") or 0),
        str(data.get("action_id") or ""),
        str(data["path"]),
    )


def _joined_text(parts: object) -> str | None:
    """The ``text`` of every text part, joined; ``None`` when there is none."""
    if not isinstance(parts, list):
        return None
    texts: list[str] = []
    for part in parts:
        if not isinstance(part, Mapping) or part.get("type", "text") != "text":
            continue
        text = part.get("text")
        if isinstance(text, str):
            texts.append(text)
    return TEXT_PART_SEPARATOR.join(texts) if texts else None


def _joined_reasoning(parts: object) -> str | None:
    """The reasoning text of every reasoning part, joined; ``None`` when there is none."""
    if not isinstance(parts, list):
        return None
    texts: list[str] = []
    for part in parts:
        reasoning = part.get("reasoning") if isinstance(part, Mapping) else None
        text = reasoning.get("text") if isinstance(reasoning, Mapping) else None
        if isinstance(text, str):
            texts.append(text)
    return TEXT_PART_SEPARATOR.join(texts) if texts else None


def _parent(trajectory_id: str, trajectories: Mapping[str, Mapping[str, Any]]) -> str | None:
    row = trajectories.get(trajectory_id)
    parent: object = row.get("parent_trajectory_id") if row is not None else None
    return parent if isinstance(parent, str) and parent in trajectories else None


def _depth(trajectory_id: str, trajectories: Mapping[str, Mapping[str, Any]]) -> int:
    """The trajectory's stated depth, else how many parents it has among the session's own."""
    row = trajectories.get(trajectory_id)
    stated = row.get("trajectory_depth") if row is not None else None
    if isinstance(stated, int) and not isinstance(stated, bool):
        return stated
    depth = 0
    seen = {trajectory_id}
    parent = _parent(trajectory_id, trajectories)
    while parent is not None and parent not in seen:
        seen.add(parent)
        depth += 1
        parent = _parent(parent, trajectories)
    return depth


def _spawn_chain(
    trajectory_id: str, trajectories: Mapping[str, Mapping[str, Any]], root: str | None
) -> list[str]:
    """The subagents on the way up from this trajectory, the one its steps belong to first.

    Each is a trajectory, this one or an ancestor, that was spawned as a
    subagent, named by the id its producer gave the agent
    (``extensions[EXTENSION_NAMESPACE].agent_id``, which the converter writes)
    and by its ``trajectory_id`` otherwise. The first is the subagent the
    trajectory's steps belong to
    (:data:`~atif_duck.domain.spine.LAKE_SUBAGENT_ID`), the second the
    subagent that spawned that one, and the length is how deep the
    trajectory sits in subagents. Empty for the session's own thread. The
    session's root is never a subagent: a session whose root another session
    spawned (a Codex sub-agent's rollout is a session of its own) is that
    session's own thread.
    """
    chain: list[str] = []
    seen: set[str] = set()
    current: str | None = trajectory_id
    while current is not None and current not in seen and current != root:
        seen.add(current)
        row = trajectories.get(current)
        if row is not None and row.get("parent_reason") == SUBAGENT_REASON:
            chain.append(_agent_id(row) or current)
        current = _parent(current, trajectories)
    return chain


def _agent_id(trajectory: Mapping[str, Any]) -> str | None:
    """The agent's own id for a subagent trajectory, where its producer recorded one."""
    extensions = trajectory.get("extensions")
    ours = extensions.get(EXTENSION_NAMESPACE) if isinstance(extensions, Mapping) else None
    stated = ours.get(TRAJECTORY_AGENT_ID) if isinstance(ours, Mapping) else None
    return stated if isinstance(stated, str) and stated else None


def _session_root(
    order: Sequence[str], trajectories: Mapping[str, Mapping[str, Any]]
) -> str | None:
    """The first trajectory with no parent among the session's own (the first one, failing that)."""
    known = [tid for tid in order if tid in trajectories]
    for trajectory_id in known:
        if _parent(trajectory_id, trajectories) is None:
            return trajectory_id
    return known[0] if known else None


def _stated_step_id(row: Mapping[str, Any]) -> int | None:
    extensions = row.get("extensions")
    ours = extensions.get(EXTENSION_NAMESPACE) if isinstance(extensions, Mapping) else None
    stated = ours.get(SESSION_STEP_ID_KEY) if isinstance(ours, Mapping) else None
    return stated if isinstance(stated, int) and not isinstance(stated, bool) else None


def _stated_primary(row: Mapping[str, Any]) -> str | None:
    """The record id a step's producer states as the step's key, if it states one."""
    extensions = row.get("extensions")
    ours = extensions.get(EXTENSION_NAMESPACE) if isinstance(extensions, Mapping) else None
    stated = ours.get(STEP_PRIMARY_UUID) if isinstance(ours, Mapping) else None
    return stated if isinstance(stated, str) and stated else None


def _instant(value: object) -> datetime | None:
    """An RFC 3339 timestamp as an instant; ``None`` for anything else."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _in_session_order(
    keys: Sequence[tuple[str, int]], steps: Mapping[tuple[str, int], Mapping[str, Any]]
) -> list[tuple[str, int]]:
    """``keys`` in the order a session's steps are numbered in when they state no number.

    By the time each step started, so a session reads as one transcript with
    its subagents' steps among the root's, and a step a session gains later
    takes a later number and moves no earlier one. ``keys`` arrive trajectory
    by trajectory, each one's steps in ``step_id`` order, and that order
    breaks a tie. A step that states no time takes the time of the step
    before it in its trajectory (the first stated time, for a trajectory's
    opening steps), and the steps of a trajectory that states none come last.
    A copy a self-contained child holds of its parent's step is numbered
    after the session's own steps: it is no row of the step-level views, and
    numbered among them it would leave a gap.
    """
    times: dict[tuple[str, int], datetime | None] = {}
    current_trajectory: str | None = None
    last: datetime | None = None
    pending: list[tuple[str, int]] = []
    for key in keys:
        if key[0] != current_trajectory:
            current_trajectory, last = key[0], None
            pending = []
        stated = _instant(steps[key].get("start_time"))
        if stated is not None:
            last = stated
            for earlier in pending:
                times[earlier] = stated
            pending = []
        elif last is None:
            pending.append(key)
        times[key] = last
    position = {key: index for index, key in enumerate(keys)}
    epoch = datetime.fromtimestamp(0, tz=UTC)

    def order(key: tuple[str, int]) -> tuple[bool, bool, datetime, int]:
        when = times[key]
        copied = steps[key].get("original_trajectory_id") is not None
        return (copied, when is None, when or epoch, position[key])

    return sorted(keys, key=order)


def _session_step_ids(
    keys: Sequence[tuple[str, int]], steps: Mapping[tuple[str, int], Mapping[str, Any]]
) -> tuple[dict[tuple[str, int], int | None], dict[tuple[str, int], int | None]]:
    """Each step's number across the session, and the number its actions are filed under.

    The two differ only for a step outside the session's numbered list, whose
    own number is ``None``.

    Where no step of the session's own states a number: 1, 2, 3 and on, over
    ``keys`` in the order given (:func:`_in_session_order`).

    Where any does, the stated numbers are the session's. The converter
    numbers the steps a session has when it is read as one transcript, so
    that a number names the same step each time one release converts it,
    and it writes steps that list does not hold as they are:

    * a step keeps the number it states, the first in that order when
      several state one;
    * a later step that states a number already taken is a part of that
      step (one step of the list written as two): it has no number of its
      own, its actions are filed under the number it states, and its text,
      its event ids and its token counts are read through the step that
      holds the number (:func:`_whole_step`);
    * a step that states none (an API error, a compaction record with no
      summary) has no number, and neither have its actions.

    A step with no number is a row of the spine and no row of the
    compatibility relations. A copy a self-contained child holds of its
    parent's step is numbered after the highest stated number, as it is
    after the session's own steps in the other case.
    """
    native = [key for key in keys if steps[key].get("original_trajectory_id") is None]
    stated = {key: _stated_step_id(steps[key]) for key in native}
    if all(number is None for number in stated.values()):
        counted: dict[tuple[str, int], int | None] = {
            key: index for index, key in enumerate(keys, start=1)
        }
        return counted, counted
    numbers: dict[tuple[str, int], int | None] = {}
    filed: dict[tuple[str, int], int | None] = {}
    taken: set[int] = set()
    for key in native:
        number = stated[key]
        filed[key] = number
        if number is not None and number not in taken:
            taken.add(number)
            numbers[key] = number
        else:
            numbers[key] = None
    after = max(taken)
    for key in keys:
        if key not in numbers:
            after += 1
            numbers[key] = filed[key] = after
    return numbers, filed


def _parts_of(
    keys: Sequence[tuple[str, int]],
    numbers: Mapping[tuple[str, int], int | None],
    filed: Mapping[tuple[str, int], int | None],
) -> dict[tuple[str, int], list[tuple[str, int]]]:
    """Each step that has parts, with its parts in the order of ``keys``.

    A part is a step with no number of its own that is filed under a number
    (:func:`_session_step_ids`); the step it is a part of holds that number.
    """
    holder = {number: key for key, number in numbers.items() if number is not None}
    parts: dict[tuple[str, int], list[tuple[str, int]]] = {}
    for key in keys:
        number = filed[key]
        if numbers[key] is None and number is not None:
            parts.setdefault(holder[number], []).append(key)
    return parts


def _whole_step(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """A step and its parts, in session order, as the one step they are.

    The value of :data:`~atif_duck.domain.spine.LAKE_PARTS`. The texts are
    joined with one separator between two that are not empty: a part whose
    text already opens with the separator (a producer that continues a
    response's text writes it so) is not given a second one.
    """
    texts: list[str] = []
    event_ids: dict[str, None] = {}
    for index, row in enumerate(rows):
        text = row.get("content_text")
        if isinstance(text, str):
            text = text.removeprefix(TEXT_PART_SEPARATOR) if index else text
            if text:
                texts.append(text)
        stated = row.get("event_ids")
        if isinstance(stated, list):
            event_ids.update((event_id, None) for event_id in stated if isinstance(event_id, str))
    whole: dict[str, Any] = {
        "text": TEXT_PART_SEPARATOR.join(texts) if texts else None,
        "event_ids": list(event_ids) or None,
    }
    for name in LAKE_PARTS_TOKEN_COUNTS:
        counts = [count for row in rows if (count := _token_count(row, name)) is not None]
        whole[name] = sum(counts) if counts else None
    return whole


def _token_count(row: Mapping[str, Any], name: str) -> int | None:
    """The count a step's ``metrics`` states under ``name``, if it states one."""
    metrics = row.get("metrics")
    count = metrics.get(name) if isinstance(metrics, Mapping) else None
    return count if isinstance(count, int) and not isinstance(count, bool) else None


def _numbered_first(number: int | None, position: int) -> tuple[bool, int]:
    """The order of the step rows: by number, then the steps that have none in session order."""
    return (number is None, position if number is None else number)


def _upgraded_from_v1(trajectory: Mapping[str, Any]) -> bool:
    extensions = trajectory.get("extensions")
    return isinstance(extensions, Mapping) and V1_NAMESPACE in extensions


def _first_event_id(step: Mapping[str, Any]) -> str | None:
    event_ids = step.get("event_ids")
    first: object = event_ids[0] if isinstance(event_ids, list) and event_ids else None
    return first if isinstance(first, str) and first else None


def _qualified(trajectory_id: str, local: str) -> str:
    """``<trajectory_id>:<local>``, with the trajectory id's own colons escaped.

    The first colon of the result always ends the trajectory id, so two
    different pairs never give one key.
    """
    return f"{trajectory_id.replace('%', '%25').replace(':', '%3A')}:{local}"


def _unique_keys(entries: Sequence[tuple[str, str | None, str | None, bool]]) -> list[str | None]:
    """One key for each ``(trajectory_id, id, fallback, copied)``, no two of them equal.

    An id is the key where no other entry of the session's own (a copy is
    not one) holds it and no qualified key of the session spells the same
    text. Otherwise, and for a copy, the key is the id qualified by its
    trajectory (:func:`_qualified`). An entry with no id is keyed by its
    ``fallback``, qualified, and has no key when it has neither.
    """
    uses: dict[str, int] = {}
    for _, raw, _, copied in entries:
        if raw is not None and not copied:
            uses[raw] = uses.get(raw, 0) + 1
    keys: list[str | None] = []
    bare: list[int] = []
    for index, (trajectory_id, raw, fallback, copied) in enumerate(entries):
        if raw is None:
            keys.append(None if fallback is None else _qualified(trajectory_id, fallback))
        elif copied or uses[raw] > 1:
            keys.append(_qualified(trajectory_id, raw))
        else:
            keys.append(raw)
            bare.append(index)
    # An id that reads as another entry's qualified key is qualified too,
    # which can in turn spell a third entry's id: repeat until none does.
    qualified = {key for index, key in enumerate(keys) if key is not None and index not in bare}
    while True:
        clashing = [index for index in bare if keys[index] in qualified]
        if not clashing:
            return keys
        for index in clashing:
            trajectory_id, raw, _, _ = entries[index]
            keys[index] = _qualified(trajectory_id, raw or "")
            qualified.add(str(keys[index]))
            bare.remove(index)


def _set_session_keys(
    steps: Mapping[tuple[str, int], dict[str, Any]],
    actions: Mapping[tuple[str, int], Sequence[dict[str, Any]]],
    from_v1: frozenset[str],
    step_key_scope: str | None = None,
) -> None:
    """Fill ``lake_step_key`` and ``lake_action_key`` on every step and action row.

    An id is the key where the session's own steps hold it once, and is
    qualified by its trajectory otherwise; the rule, and why a trajectory
    upgraded from ATIF v1 keeps its ids as they are, is on
    :data:`~atif_duck.domain.spine.LAKE_STEP_KEY` and
    :data:`~atif_duck.domain.spine.LAKE_ACTION_KEY`. With a
    ``step_key_scope`` every step key that is not a v1 trajectory's starts
    with it. With none, a step of the session's own that states the record
    it is keyed by (:func:`_stated_primary`) has that record id as its key.
    """
    step_entries: list[tuple[str, str | None, str | None, bool]] = []
    action_entries: list[tuple[str, str | None, str | None, bool]] = []
    action_rows: list[dict[str, Any]] = []
    for (trajectory_id, step_id), step in steps.items():
        copied = step.get("original_trajectory_id") is not None
        step_entries.append((trajectory_id, _first_event_id(step), f"step-{step_id}", copied))
        for action in actions.get((trajectory_id, step_id), ()):
            action_entries.append((trajectory_id, _text(action.get("action_id")), None, copied))
            action_rows.append(action)
    step_keys = _unique_keys(step_entries)
    for (trajectory_id, _), step, key, entry in zip(
        steps, steps.values(), step_keys, step_entries, strict=True
    ):
        if trajectory_id in from_v1:
            step[LAKE_STEP_KEY] = entry[1]
        elif step_key_scope is not None:
            step[LAKE_STEP_KEY] = f"{step_key_scope}:{key}"
        elif entry[3]:
            step[LAKE_STEP_KEY] = key
        else:
            step[LAKE_STEP_KEY] = _stated_primary(step) or key
    for action, key, entry in zip(
        action_rows, _unique_keys(action_entries), action_entries, strict=True
    ):
        action[LAKE_ACTION_KEY] = entry[1] if entry[0] in from_v1 else key


def _set_parent_action_keys(
    trajectories: Mapping[str, dict[str, Any]],
    steps: Mapping[tuple[str, int], Mapping[str, Any]],
    actions: Mapping[tuple[str, int], Sequence[Mapping[str, Any]]],
) -> None:
    """Fill ``lake_parent_action_key`` on every trajectory row that names the action that spawned it.

    The key is the spawning action's :data:`~atif_duck.domain.spine.LAKE_ACTION_KEY`,
    found among the parent trajectory's own steps; a ``parent_action_id`` no
    such action carries is kept as it is.
    """
    keys: dict[tuple[str, str], object] = {}
    for (trajectory_id, step_id), rows in actions.items():
        if steps[trajectory_id, step_id].get("original_trajectory_id") is not None:
            continue
        for action in rows:
            action_id = _text(action.get("action_id"))
            if action_id is not None:
                keys.setdefault((trajectory_id, action_id), action.get(LAKE_ACTION_KEY))
    for row in trajectories.values():
        parent, action_id = (
            _text(row.get("parent_trajectory_id")),
            _text(row.get("parent_action_id")),
        )
        row[LAKE_PARENT_ACTION_KEY] = (
            action_id
            if parent is None or action_id is None
            else keys.get((parent, action_id), action_id)
        )


__all__ = [
    "SESSION_STEP_ID_KEY",
    "TRAJECTORIES_DOCUMENT",
    "SpineDocumentError",
    "SpineRowBuilder",
    "SpineRows",
    "build_rows",
]

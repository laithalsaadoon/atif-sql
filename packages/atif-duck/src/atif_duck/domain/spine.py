# SPDX-License-Identifier: Apache-2.0

"""The ATIF v2 spine: the lake's base tables, their columns, and their types as trees.

The lake's base is the four tables of upstream's warehouse projection
(``sessions``, ``trajectories``, ``steps``, ``actions``; see
:mod:`atif_duck.domain.atif_v2`), plus one table of this project's own,
``extensions``, for the top-level ``extension`` records the projection leaves
to each deployment. This module turns the generated column listing into what
the loader and the lake need:

* :data:`SPINE_TABLES`: each table's upstream columns, then the few columns
  the lake adds (:data:`LAKE_LOCAL_COLUMNS`). The added ones are all named
  ``lake_*`` so a column a later ATIF minor adds cannot collide with one, and
  each is derived at load time from the same document: nothing in them is
  read from anywhere else.
* :class:`SpineType`: a column type parsed into a tree, so the row builder
  can walk a record beside it and tell a key the table has a place for from
  one it has none for (:mod:`atif_duck.domain.spine_rows`).

Names on the query surface: the catalog exposes the five tables as the views
``atif_sessions``, ``atif_trajectories``, ``atif_steps``, ``atif_actions`` and
``atif_extensions`` (:data:`SPINE_VIEW_PREFIX`). Upstream's own names cannot be
used there, because ``sessions`` and ``steps`` are the names of the
compatibility views every existing query reads.

Pure constants and string parsing: no duckdb import, no filesystem access
beyond the package data :mod:`atif_duck.domain.atif_v2` reads.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from atif_duck.domain.atif_v2 import spine_columns

SESSIONS: Final = "sessions"
TRAJECTORIES: Final = "trajectories"
STEPS: Final = "steps"
ACTIONS: Final = "actions"
#: This project's own table: one row per top-level ``extension`` record, and
#: one per value the typed tables have no column for (:data:`UNMAPPED_NAMESPACE`).
EXTENSIONS: Final = "extensions"

#: Every spine table, in load order.
SPINE_TABLE_NAMES: tuple[str, ...] = (SESSIONS, TRAJECTORIES, STEPS, ACTIONS, EXTENSIONS)

#: The prefix a spine table's catalog view carries (``atif_steps`` for ``steps``).
SPINE_VIEW_PREFIX: Final = "atif_"

#: The raw relation each spine table is bound as (``v_raw_atif_steps``), by the
#: registry from staged parquet and by the lake reader from the lake's tables.
SPINE_RELATION_PREFIX: Final = "v_raw_atif_"

#: The reverse-DNS namespace of every extension this project writes.
EXTENSION_NAMESPACE: Final = "io.github.laithalsaadoon.atif-sql"

#: The namespace of an ``extensions`` row that holds a value a document
#: carried and the typed tables have no column for: a field a later ATIF minor
#: added, or a producer's own key outside ``extensions``. ``data`` is
#: ``{record, trajectory_id, step_id, action_id, path, value}``.
UNMAPPED_NAMESPACE: Final = f"{EXTENSION_NAMESPACE}.unmapped"

#: The namespace of the ``extensions`` row that holds what a document's
#: ``meta`` record carried beside its ``schema_version`` and ``document_type``
#: (``create_time``, the document's own ``extensions``, a field a later ATIF
#: minor added): ``data`` is those members as they were written. The
#: ``manifest`` is not among them: it is a preview of the document's own
#: records, and a stored session's document is upserted record by record.
META_NAMESPACE: Final = f"{EXTENSION_NAMESPACE}.meta"

#: ``extensions`` columns. ``extension_index`` is the record's position among
#: the document's extension records, so their order survives the load.
EXTENSION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("schema_version", "VARCHAR"),
    ("session_id", "VARCHAR"),
    ("trajectory_id", "VARCHAR"),
    ("extension_index", "BIGINT"),
    ("namespace", "VARCHAR"),
    ("data", "JSON"),
)

#: The step a row belongs to, numbered across the whole session: what the
#: compatibility views call ``step_id``. A v2 ``step_id`` restarts in every
#: trajectory, and a session read back as one transcript needs one sequence.
#: A session upgraded from ATIF v1 keeps the number each step had in its flat
#: list, and a session whose steps state their numbers keeps those (NULL on a
#: step such a session leaves out of its list); any other session's steps are
#: numbered in the order they started, across its trajectories
#: (:mod:`atif_duck.domain.spine_rows`).
LAKE_STEP_ID: Final = "lake_step_id"
#: The owning step's start as a timezone-naive UTC ``TIMESTAMP``: what the
#: compatibility views call ``ts``, and what the table is partitioned by.
LAKE_TS: Final = "lake_ts"
#: The owning trajectory's depth (0 on a root).
LAKE_DEPTH: Final = "lake_depth"
#: The subagent a step belongs to: the nearest trajectory, the step's own or
#: an ancestor of it, whose ``parent_reason`` is ``subagent``, named by the
#: agent id its producer recorded (the converter writes one under this
#: project's extension namespace) and by its ``trajectory_id`` otherwise; NULL
#: for a step of the session's own thread. Lineage decides it, not depth: a
#: ``continuation``, ``fork``, ``retry`` or ``rewind`` child carries on its
#: parent's thread and is no subagent, however deep it sits. The session's
#: root is the session's own thread whatever its ``parent_reason``: a session
#: another session spawned is listed under that session, not under itself.
LAKE_SUBAGENT_ID: Final = "lake_subagent_id"
#: How many subagent spawns lie between the session's own thread and a
#: trajectory, its own included: 0 on the session's own thread (a root, and a
#: ``continuation``, ``fork``, ``retry`` or ``rewind`` of it), 1 on a subagent
#: that thread spawned, 2 on a subagent of that one. Counted along
#: ``parent_trajectory_id`` from each trajectory's ``parent_reason``, never
#: read from ``trajectory_depth``, which counts every kind of child and which
#: a producer may leave out.
LAKE_SPAWN_DEPTH: Final = "lake_spawn_depth"
#: The subagent that spawned the subagent a trajectory belongs to: the second
#: trajectory with ``parent_reason: "subagent"`` on the way up from it, the
#: trajectory itself counted, named as :data:`LAKE_SUBAGENT_ID` names one. NULL
#: for a subagent the session's own thread
#: spawned, and for that thread.
LAKE_PARENT_SUBAGENT_ID: Final = "lake_parent_subagent_id"
#: True on the one trajectory a session's row in the ``sessions`` view is read from.
LAKE_SESSION_ROOT: Final = "lake_session_root"
#: The logical path of the stored document the row was loaded from.
LAKE_DOCUMENT_PATH: Final = "lake_document_path"

#: A step's key: what the embedding store keys a step's text by when the step
#: kept no ATIF v1 record uuid, and the first entry of ``steps.source_uuids``
#: for such a step. ATIF v2 makes an ``event_id`` unique inside one trajectory
#: only, so the bare id is the key only where no other step of the session
#: starts with the same one:
#:
#: * the step's first event id, when no other step of the session's own
#:   (a copy a child trajectory holds of its parent's step is not one) has it
#:   and it does not read as another step's qualified key;
#: * ``<trajectory_id>:<event id>`` otherwise, and for every copied step;
#: * ``<trajectory_id>:step-<step_id>`` for a step with no event id.
#:
#: A colon in the trajectory id is written ``%3A`` (and a ``%`` as ``%25``),
#: so the first colon ends the trajectory id and no two steps of a session
#: share a key.
#:
#: Where the key is unique. Inside its session, always. Across a corpus, when
#: the corpus's ids are: a session the converter wrote is keyed by its agent's
#: own record uuids. A session stored from a document (``atif-sql ingest``)
#: keeps the ids its producer chose, which another session may repeat, so
#: its loader puts the session's directory name and a colon in front of every
#: step key (:attr:`~atif_duck.domain.spine_rows.SpineRowBuilder.step_key_scope`).
#: The embedding store holds one corpus and keys a vector by this value
#: alone, which is why the key has to be the corpus's.
#:
#: A step of a trajectory upgraded from ATIF v1 keeps its first event id as it
#: is, and NULL when it has none: those are the uuids its session was embedded
#: and narrated under. For the same reason a step the converter wrote is keyed
#: by the record id it states (``primary_uuid`` under atif-sql's extension)
#: where it states one: the record the ATIF v1 conversion keyed the step by.
#: A session stored from a document is not read for that member: its keys
#: are the scoped ones.
LAKE_STEP_KEY: Final = "lake_step_key"
#: An action's key across the lake session: what the compatibility views call
#: ``tool_use_id`` when the action kept no ATIF v1 call id. ATIF v2 makes an
#: ``action_id`` unique inside one trajectory only, so a root and its subagent
#: may both hold ``call_1``:
#:
#: * the ``action_id``, when no other action of the session's own steps has it
#:   and it does not read as another action's qualified key;
#: * ``<trajectory_id>:<action_id>`` otherwise, and for an action of a copied
#:   step (the trajectory id escaped as in :data:`LAKE_STEP_KEY`).
#:
#: The key is unique inside its session and no further: two sessions may hold
#: the same one, so a join on ``tool_use_id`` carries ``session_id``.
#:
#: An action of a trajectory upgraded from ATIF v1 keeps its ``action_id``: a
#: v1 session's call ids are the ones its readers have always returned.
LAKE_ACTION_KEY: Final = "lake_action_key"
#: The :data:`LAKE_ACTION_KEY` of the action that spawned a trajectory (its
#: ``parent_action_id``, looked up among the parent trajectory's own actions),
#: so a subagent is joined to the call that started it by one key.
LAKE_PARENT_ACTION_KEY: Final = "lake_parent_action_key"

#: A step that its document writes as several steps, read as the one step it
#: is. A producer that numbers a session's steps itself may write one of them
#: as several steps that state the same number
#: (:mod:`atif_duck.domain.spine_rows`): the first holds the number and the
#: later ones are its parts, rows with no number of their own. On the first,
#: this column holds the whole step:
#:
#: * ``text``: the text of the step and of each part, in session order, joined
#:   with :data:`TEXT_PART_SEPARATOR` as a step's own text parts are;
#: * ``event_ids``: the step's event ids, then each part's;
#: * the four token counts: for each, the sum over the step and its parts of
#:   the ones that state it, NULL where none does. A part's usage is its own
#:   model call's, so no count is taken twice.
#:
#: NULL on every other step, a part included: a step written once reads from
#: its own columns, and a part is read through the step it is a part of.
LAKE_PARTS: Final = "lake_parts"
#: The token counts of ``metrics`` that :data:`LAKE_PARTS` sums.
LAKE_PARTS_TOKEN_COUNTS: tuple[str, ...] = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
)
_LAKE_PARTS_TYPE: Final = (
    'STRUCT("text" VARCHAR, event_ids VARCHAR[], '
    + ", ".join(f"{name} BIGINT" for name in LAKE_PARTS_TOKEN_COUNTS)
    + ")"
)

#: The namespace the SDK keeps an ATIF v1 document's own members under. A
#: trajectory upgraded from v1 always carries it (its ``schema_version`` is there).
V1_NAMESPACE: Final = "com.harborframework.v1"

#: The columns the lake adds after a table's upstream ones.
LAKE_LOCAL_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    SESSIONS: (),
    TRAJECTORIES: (
        (LAKE_SESSION_ROOT, "BOOLEAN"),
        (LAKE_DOCUMENT_PATH, "VARCHAR"),
        (LAKE_PARENT_ACTION_KEY, "VARCHAR"),
        (LAKE_SPAWN_DEPTH, "BIGINT"),
        (LAKE_PARENT_SUBAGENT_ID, "VARCHAR"),
    ),
    STEPS: (
        (LAKE_STEP_ID, "BIGINT"),
        (LAKE_TS, "TIMESTAMP"),
        (LAKE_DEPTH, "BIGINT"),
        (LAKE_STEP_KEY, "VARCHAR"),
        (LAKE_SUBAGENT_ID, "VARCHAR"),
        (LAKE_PARTS, _LAKE_PARTS_TYPE),
    ),
    ACTIONS: ((LAKE_STEP_ID, "BIGINT"), (LAKE_TS, "TIMESTAMP"), (LAKE_ACTION_KEY, "VARCHAR")),
    EXTENSIONS: (),
}

#: A staged row's helper columns: values the row builder hands to DuckDB that
#: are not table columns, as ``(name, type)``. An action row carries its
#: step's start, which the lake column is computed from.
STEP_START_HELPER: Final = "lake_step_start"
STAGE_HELPER_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    ACTIONS: ((STEP_START_HELPER, "TIMESTAMP WITH TIME ZONE"),),
}

#: Lake columns DuckDB computes while it types a staged row, from another
#: column of the same row, as ``(column, expression)``. ``timezone('UTC', ...)``
#: and not a cast: a cast to ``TIMESTAMP`` reads the session's ``TimeZone``.
COMPUTED_LOCAL_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    STEPS: ((LAKE_TS, "timezone('UTC', start_time)"),),
    ACTIONS: ((LAKE_TS, f"timezone('UTC', {STEP_START_HELPER})"),),
}

#: Upstream's derived text columns. The projection leaves the separator open
#: ("concatenating"); the loader joins the parts with a blank line, which is
#: how a v1 list message was flattened, so a step's text reads the same.
TEXT_PART_SEPARATOR: Final = "\n\n"


class SpineTypeError(ValueError):
    """A column type the parser does not understand."""


@dataclass(frozen=True, slots=True)
class SpineType:
    """One DuckDB column type as a tree."""

    #: ``scalar`` (one typed value), ``json`` (any JSON value), ``struct`` or ``list``.
    kind: str
    #: The type as DuckDB spells it.
    sql: str
    #: A struct's fields, in order.
    fields: tuple[tuple[str, SpineType], ...] = ()
    #: A list's element type.
    element: SpineType | None = None

    def field_type(self, name: str) -> SpineType | None:
        """The type of struct field ``name``, or ``None`` when the struct has no such field."""
        for field_name, field_type in self.fields:
            if field_name == name:
                return field_type
        return None


def _struct(sql: str, fields: tuple[tuple[str, SpineType], ...]) -> SpineType:
    return SpineType(kind="struct", sql=sql, fields=fields)


class _Parser:
    """A recursive-descent reader of one DuckDB type string."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.pos = 0

    def parse(self) -> SpineType:
        parsed = self._type()
        if self.pos != len(self.text):
            msg = f"trailing text at {self.pos} in type {self.text!r}"
            raise SpineTypeError(msg)
        return parsed

    def _type(self) -> SpineType:
        start = self.pos
        if self.text.startswith("STRUCT(", self.pos):
            self.pos += len("STRUCT(")
            fields: list[tuple[str, SpineType]] = []
            while True:
                name = self._name()
                self._expect(" ")
                fields.append((name, self._type()))
                if self.text.startswith(", ", self.pos):
                    self.pos += 2
                    continue
                self._expect(")")
                break
            parsed = _struct(self.text[start : self.pos], tuple(fields))
        else:
            while self.pos < len(self.text) and self.text[self.pos] not in ",)[":
                self.pos += 1
            sql = self.text[start : self.pos]
            if not sql:
                msg = f"empty type at {start} in {self.text!r}"
                raise SpineTypeError(msg)
            parsed = SpineType(kind="json" if sql == "JSON" else "scalar", sql=sql)
        while self.text.startswith("[]", self.pos):
            self.pos += 2
            parsed = SpineType(kind="list", sql=self.text[start : self.pos], element=parsed)
        return parsed

    def _name(self) -> str:
        if self.text.startswith('"', self.pos):
            end = self.text.index('"', self.pos + 1)
            name = self.text[self.pos + 1 : end]
            self.pos = end + 1
            return name
        start = self.pos
        while self.pos < len(self.text) and self.text[self.pos] != " ":
            self.pos += 1
        return self.text[start : self.pos]

    def _expect(self, token: str) -> None:
        if not self.text.startswith(token, self.pos):
            msg = f"expected {token!r} at {self.pos} in type {self.text!r}"
            raise SpineTypeError(msg)
        self.pos += len(token)


def parse_type(sql: str) -> SpineType:
    """Parse one DuckDB type string (as ``DESCRIBE`` prints it) into a :class:`SpineType`."""
    return _Parser(sql).parse()


@dataclass(frozen=True, slots=True)
class SpineTable:
    """One spine table: its upstream columns and the columns the lake adds."""

    name: str
    #: The columns a document's records fill: upstream's, or this project's own
    #: for ``extensions``.
    document_columns: tuple[tuple[str, str], ...]
    #: The ``lake_*`` columns, after the document columns.
    local_columns: tuple[tuple[str, str], ...]

    @property
    def columns(self) -> tuple[tuple[str, str], ...]:
        """Every column, document columns first."""
        return (*self.document_columns, *self.local_columns)

    @property
    def view(self) -> str:
        """The table's name on the query surface."""
        return f"{SPINE_VIEW_PREFIX}{self.name}"

    @property
    def relation(self) -> str:
        """The raw relation the table is bound as."""
        return f"{SPINE_RELATION_PREFIX}{self.name}"

    @property
    def staged_filename(self) -> str:
        """The parquet file a staged session holds this table's rows in."""
        return f"{SPINE_VIEW_PREFIX}{self.name}.parquet"

    def row_type(self) -> SpineType:
        """The table's document columns as one struct type."""
        return _row_type(self.name)


def _document_columns(table: str) -> tuple[tuple[str, str], ...]:
    return EXTENSION_COLUMNS if table == EXTENSIONS else spine_columns()[table]


_ROW_TYPES: dict[str, SpineType] = {}


def _row_type(table: str) -> SpineType:
    cached = _ROW_TYPES.get(table)
    if cached is None:
        fields = tuple((name, parse_type(sql)) for name, sql in _document_columns(table))
        cached = _struct(f"<{table}>", fields)
        _ROW_TYPES[table] = cached
    return cached


#: Every spine table, keyed by name, in load order.
SPINE_TABLES: dict[str, SpineTable] = {
    name: SpineTable(
        name=name,
        document_columns=_document_columns(name),
        local_columns=LAKE_LOCAL_COLUMNS[name],
    )
    for name in SPINE_TABLE_NAMES
}

#: The catalog view of each spine table.
SPINE_VIEW_NAMES: tuple[str, ...] = tuple(SPINE_TABLES[name].view for name in SPINE_TABLE_NAMES)

__all__ = [
    "ACTIONS",
    "COMPUTED_LOCAL_COLUMNS",
    "EXTENSIONS",
    "EXTENSION_COLUMNS",
    "EXTENSION_NAMESPACE",
    "LAKE_ACTION_KEY",
    "LAKE_DEPTH",
    "LAKE_DOCUMENT_PATH",
    "LAKE_LOCAL_COLUMNS",
    "LAKE_PARENT_ACTION_KEY",
    "LAKE_PARENT_SUBAGENT_ID",
    "LAKE_PARTS",
    "LAKE_PARTS_TOKEN_COUNTS",
    "LAKE_SESSION_ROOT",
    "LAKE_SPAWN_DEPTH",
    "LAKE_STEP_ID",
    "LAKE_STEP_KEY",
    "LAKE_SUBAGENT_ID",
    "LAKE_TS",
    "META_NAMESPACE",
    "SESSIONS",
    "SPINE_RELATION_PREFIX",
    "SPINE_TABLES",
    "SPINE_TABLE_NAMES",
    "SPINE_VIEW_NAMES",
    "SPINE_VIEW_PREFIX",
    "STAGE_HELPER_COLUMNS",
    "STEPS",
    "STEP_START_HELPER",
    "TEXT_PART_SEPARATOR",
    "TRAJECTORIES",
    "UNMAPPED_NAMESPACE",
    "V1_NAMESPACE",
    "SpineTable",
    "SpineType",
    "SpineTypeError",
    "parse_type",
]

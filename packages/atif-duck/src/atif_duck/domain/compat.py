# SPDX-License-Identifier: Apache-2.0

"""The compatibility relations: today's ``steps``, ``tool_calls``, ``tool_results`` and session rows, read from the spine.

The lake's base tables are the ATIF v2 spine (:mod:`atif_duck.domain.spine`).
Every view and macro in the catalog, and every query written against them,
reads the four relations an ATIF v1 trajectory used to be unpacked into:
one row per session, per step, per tool call and per tool result. This module
defines those four as ``SELECT`` statements over the spine, with the columns
those relations have always had, so nothing above them changes.

How a column is derived. Three sources, in this order. Where the spine row
came from an ATIF v1 trajectory, the member the SDK kept under
``extensions["com.harborframework.v1"]``: a stored v1 session reads back
exactly as it did. Then the typed v2 field that carries the fact. Then, for
what ATIF v2 has no typed field for, the member atif-sql's converter writes
under ``extensions["io.github.laithalsaadoon.atif-sql"]`` on the step, the
action, the trajectory or the session ("ours" below;
:mod:`atif_duck.domain.atif_sql_extension` has the names):

=====================  ==========================================================
Column                 Source, first that is not null
=====================  ==========================================================
``step_id``            ``lake_step_id``: the step's number across the session
``ts``                 ``lake_ts``: the step's ``start_time`` in UTC
``message``            ``content_text``: the step's text parts, joined; the whole
                       step's text where the document writes it as several steps
``is_sidechain``       v1 ``extra.is_sidechain``; the step belongs to a subagent
``is_compact_summary`` v1 ``extra.is_compact_summary``; ``compaction`` is set
``prompt_tokens``      ``metrics.input_tokens`` (and so on for the token columns);
                       the sum over the step's parts where it has parts
``cached_tokens``      ``metrics.cache_read_tokens``; v1 ``cached_tokens`` where the SDK
                       left it unpromoted (a count larger than the input count)
``cache_creation``     v1 ``metrics.extra``; ``metrics.cache_write_tokens``
``llm_call_count``     v1 ``llm_call_count``; 1 for an agent step that states none
``source_uuids``       v1 ``extra.source_uuids``; the step's key, then its other
                       ``event_ids``, then its parts' ``event_ids``
``agent_id``           v1 ``extra.agent_id``; the subagent the step belongs to, by
                       the agent id its trajectory states (ours), else its trajectory id
``images``             v1 ``extra.images``; ours ``images``
``origin``, ``is_meta``  v1 ``extra``; ours ``origin`` (its ``kind``) and ``is_meta``
``tool_use_id``        the v1 call id when the SDK had to make it unique; ``lake_action_key``
``tool_input``         ``arguments``
``content``            ``output``, as the JSON string or the list of parts v1 held
``is_error``           v1 ``is_error``; ``errored``; true when ``error`` is set
``exit_code``          v1 ``exit_code``; the canonical overlay's ``exit_code``; ours
``interrupted``        v1 ``interrupted``; ours ``interrupted``
``images`` (result)    v1 ``images``; ours ``images`` on the action
``cwd``, ``git_branch``  v1 ``agent.extra``; ``environments[1]``
``reported_cost_usd``  v1 ``final_metrics.extra``; ours, on the session record
``subagents`` rows     v1 ``extra.subagents``; the session's subagent trajectories,
                       each with what ours says of it (``agent_id``, ``agent_type``,
                       ``description``, ``link_source``, ``spawn_depth``,
                       ``parent_agent_id``)
``total_cost_usd``     v1 root ``final_metrics``; the session record's total; the
                       trajectories' totals summed, less the copied steps' cost;
                       the native steps' cost summed (see below)
=====================  ==========================================================

What a native session cost, when its session record states no total. The
specification counts a copied step in its own trajectory's total and not in
the session's, so the session's cost is the trajectories' totals summed
(when every trajectory states one) less what the copied steps cost. That
holds while every copied step that has ``metrics`` states its ``cost_usd``.
Where one does not, the subtraction would leave its cost counted twice, so
the total is instead the sum of the native steps' ``cost_usd``, which is
what the specification defines a session's total as, and is NULL when a
native step with ``metrics`` states no cost either: a cost stated per
trajectory only cannot be split between a copy and the steps after it.

``tool_use_id`` and the step key the embedding store uses
(:data:`PRIMARY_UUID_SQL`) name one call and one step across the session.
ATIF v2 makes an ``action_id`` and an ``event_id`` unique inside one
trajectory only, so the loader computes a key for each
(:data:`~atif_duck.domain.spine.LAKE_ACTION_KEY`,
:data:`~atif_duck.domain.spine.LAKE_STEP_KEY`): the id itself where the
session holds it once, the id qualified by its trajectory otherwise. A
step of a session the converter wrote that
states the record it is keyed by (``primary_uuid``) has that record id as
its key. ``tool_use_id`` is unique
inside its session, so a join on it carries ``session_id``. The step key is
unique in its corpus, because the embedding store keys a vector by it alone:
a session stored from a document has its session in front of every step key.
``source_uuids[0]`` is that same key for every step, which is how a vector
is joined back to its step.

A tool result is an action that holds one: an output, an error flag, an
error, or one of the marks the SDK leaves for a v1 result. A v1 result with
no call (the SDK keeps it as an action of its own) is a result row with no
call row.

Which steps are a subagent's. ``is_sidechain`` and ``agent_id``, and the
``subagents`` view's ``spawn_depth`` and ``parent_agent_id``, follow
lineage, not depth (:data:`~atif_duck.domain.spine.LAKE_SUBAGENT_ID`): a step
belongs to the nearest trajectory, its own or an ancestor, whose
``parent_reason`` is ``subagent``. The session's root is never one: a session
another session spawned (a Codex sub-agent's rollout) is listed in
``subagents`` under the session that spawned it, and its own steps are its
own thread. A ``continuation``, ``fork``, ``retry`` or
``rewind`` child carries on its parent's thread, so what a person typed after
a context rollover is still a turn of the session. A discarded ``retry`` or
``rewind`` branch is in ``steps`` like any other trajectory: the views do not
tell an abandoned branch from the one that was kept.

A step outside the numbered list is not a row. A producer that numbers a
session's steps itself (the converter does:
``extensions["io.github.laithalsaadoon.atif-sql"].session_step_id``) may
write a step that states no number, and the loader gives it none. The three
step-level relations leave it and its actions out, so ``step_id`` values
stay the ones every earlier reading of the session returned; the ``atif_*``
views have it. A document none of whose steps states a number is numbered
whole, by when each step started.

A step written as several steps is one row. Such a producer may also write
one step of its list as several steps that state the same number (the
converter does where a model call ends inside what the ATIF v1 conversion
read as one step). The first is the row and the later ones are its parts:
the loader files a part's actions under the number, and puts the whole step
on the first row (:data:`~atif_duck.domain.spine.LAKE_PARTS`). So for such a
step ``message`` is the text of every part in session order, joined with a
blank line; ``source_uuids`` lists every part's records; and each token
column is the sum over the parts that state it, each part's usage being its
own model call's. Every other column is the first part's: ``ts`` is when the
step began, ``model_name`` its first call's model, and ``llm_call_count``
counts the step once, as the ``agent_steps`` of its session does. No text,
record or token count of a part is left out of the step-level relations, and
none is counted twice.

A copied step is not a row. A self-contained child trajectory (a fork, a
context rollover, a document written self-contained) repeats its parent's
steps and marks each copy with ``original_trajectory_id``. The specification
counts a copy in its own trajectory's ``final_metrics`` and tells a consumer
of the session to filter on ``original_trajectory_id == null``, so the three
step-level relations do (:data:`NATIVE_STEP_FILTER`): a step, its tokens and
its tool calls are counted once in a session. The ``atif_*`` views keep every
row.

Three renderings of each relation, from the same expressions:

* :data:`LAKE_READER_COMPAT_SQL` reads the raw spine relations
  (``v_raw_atif_*``) and yields the raw relation the registry's views read
  (``v_raw_steps``, ...): what the lake's reader binds, and what the registry
  binds over the rows a loader staged.
* :data:`RAW_ORDERED_SQL` is a session's calls and results over the same raw
  relations with the ordinal a step's calls and results are walked in.
* :func:`lake_compat_sources` reads the lake's own tables and yields the
  shape the lake's own readers expect, the session's ``corpus`` and
  ``session_id`` in front: the text index, the embedding discovery and the
  analytics reader. :mod:`atif_duck.domain.lake` holds the result as
  ``LAKE_COMPAT_SOURCE``.

Pure constants and string building: no duckdb import.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from atif_duck.domain.atif_sql_extension import (
    ACTION_EXIT_CODE,
    ACTION_INTERRUPTED,
    IMAGES,
    SESSION_REPORTED_COST,
    STEP_IS_META,
    STEP_ORIGIN,
    STEP_PRIMARY_UUID,
    TRAJECTORY_AGENT_ID,
    TRAJECTORY_AGENT_TYPE,
    TRAJECTORY_DESCRIPTION,
    TRAJECTORY_LINK_SOURCE,
    TRAJECTORY_PARENT_AGENT_ID,
    TRAJECTORY_SPAWN_DEPTH,
)
from atif_duck.domain.catalog import VIEW_SCHEMA
from atif_duck.domain.raw_readers import (
    CORPUS_COLUMN,
    RAW_STEPS,
    RAW_TOOL_CALLS,
    RAW_TOOL_RESULTS,
    RAW_TRAJECTORIES,
    SESSION_ID_PATH,
    TRAJECTORY_RELATION_COLUMNS,
)
from atif_duck.domain.spine import (
    ACTIONS,
    EXTENSION_NAMESPACE,
    LAKE_ACTION_KEY,
    LAKE_DOCUMENT_PATH,
    LAKE_PARENT_ACTION_KEY,
    LAKE_PARENT_SUBAGENT_ID,
    LAKE_PARTS,
    LAKE_SESSION_ROOT,
    LAKE_SPAWN_DEPTH,
    LAKE_STEP_ID,
    LAKE_STEP_KEY,
    LAKE_SUBAGENT_ID,
    LAKE_TS,
    SESSIONS,
    SPINE_TABLES,
    STEPS,
    TRAJECTORIES,
    V1_NAMESPACE,
)
from atif_duck.domain.sql_literal import SqlFragment

#: The JSONPath of the namespace the SDK keeps a v1 document's members under.
_V1: Final = f'$."{V1_NAMESPACE}"'

#: The JSONPath of the namespace atif-sql's converter writes its own members
#: under (:mod:`atif_duck.domain.atif_sql_extension`).
_OURS: Final = f'$."{EXTENSION_NAMESPACE}"'

#: The extra columns ``v_raw_tool_calls`` carries after the ``tool_calls``
#: view's own: the canonical kind, and the overlay's payload as JSON for the
#: kinds a view reads.
TOOL_CALL_CANONICAL_COLUMNS: tuple[tuple[str, str], ...] = (
    ("canonical_type", "VARCHAR"),
    ("canonical_payload", "JSON"),
)

#: The canonical kinds whose payload ``canonical_payload`` holds.
PAYLOAD_KINDS: tuple[str, ...] = ("subagent", "skill_activate", "extension")

#: The column that orders a session's tool calls and results inside a step.
ORDER_COLUMN: Final = "ord"

_AGENT_TYPE: Final = dict(TRAJECTORY_RELATION_COLUMNS)["agent"]
_FINAL_METRICS_TYPE: Final = dict(TRAJECTORY_RELATION_COLUMNS)["final_metrics"]


def _v1(column: str, path: str = "") -> str:
    """``json_extract`` of a member of the v1 extension held in ``column``."""
    suffix = f".{path}" if path else ""
    return f"json_extract({column}, '{_V1}{suffix}')"


def _v1_string(column: str, path: str) -> str:
    return f"json_extract_string({column}, '{_V1}.{path}')"


def _v1_flag(column: str, path: str) -> str:
    return f"CAST({_v1(column, path)} AS BOOLEAN)"


def _ours(column: str, member: str) -> str:
    """``json_extract`` of a member of atif-sql's extension held in ``column``."""
    return f"json_extract({column}, '{_OURS}.{member}')"


def _ours_string(column: str, member: str) -> str:
    return f"json_extract_string({column}, '{_OURS}.{member}')"


def _ours_flag(column: str, member: str) -> str:
    return f"CAST({_ours(column, member)} AS BOOLEAN)"


#: The record id a step is keyed by where its producer states one that is
#: not the first of its ``event_ids`` (the converter does, so that a step two
#: conversions both make has one key: a compaction's is its summary record, a
#: Codex response's the record of one of its calls).
_STATED_PRIMARY: Final = _ours_string("extensions", STEP_PRIMARY_UUID)

#: A step's text, never NULL, over a row of the spine's ``steps`` table: the
#: whole step's where its document writes it as several steps
#: (:data:`~atif_duck.domain.spine.LAKE_PARTS`), else the row's own. What the
#: ``steps`` view calls ``message``, and what every reader of a step's text
#: selects, so a part's text is in each of them.
STEP_MESSAGE_SQL: Final = f"coalesce({LAKE_PARTS}.\"text\", content_text, '')"

#: A step's event ids: the whole step's where it has parts, else the row's own.
_EVENT_IDS: Final = f"coalesce({LAKE_PARTS}.event_ids, event_ids)"


def _token_count(name: str) -> str:
    """A token count of ``metrics``: the whole step's where it has parts, else the row's own."""
    return f"coalesce({LAKE_PARTS}.{name}, metrics.{name})"


#: ``steps`` columns after the session key, as ``(expression, alias)``.
STEP_COLUMNS: tuple[tuple[str, str], ...] = (
    (LAKE_STEP_ID, "step_id"),
    (LAKE_TS, "ts"),
    ("source", "source"),
    ('model."name"', "model_name"),
    (STEP_MESSAGE_SQL, "message"),
    (
        f"coalesce({_v1_flag('extensions', 'extra.is_sidechain')}, {LAKE_SUBAGENT_ID} IS NOT NULL)",
        "is_sidechain",
    ),
    (
        f"coalesce({_v1_flag('extensions', 'extra.is_compact_summary')}, compaction IS NOT NULL)",
        "is_compact_summary",
    ),
    (_token_count("input_tokens"), "prompt_tokens"),
    (_token_count("output_tokens"), "completion_tokens"),
    (
        (
            f"coalesce({_token_count('cache_read_tokens')}, "
            f"CAST({_v1('metrics.extensions', 'unpromoted_cached_tokens')} AS BIGINT))"
        ),
        "cached_tokens",
    ),
    (
        (
            f"coalesce(CAST({_v1('metrics.extensions', 'extra.cache_creation_input_tokens')} AS BIGINT), "
            f"CAST({_v1('metrics.extensions', 'extra.cache_write_input_tokens')} AS BIGINT), "
            f"{_token_count('cache_write_tokens')})"
        ),
        "cache_creation",
    ),
    (
        # The specification counts an agent step as one model call unless the
        # step states a count; a step upgraded from ATIF v1 keeps what it said.
        (
            f"coalesce(CAST({_v1('extensions', 'llm_call_count')} AS BIGINT), "
            f"CASE WHEN source = 'agent' AND {_v1('extensions')} IS NULL THEN 1 END)"
        ),
        "llm_call_count",
    ),
    (
        # The first entry is the step's primary uuid (PRIMARY_UUID_SQL): a
        # native step's key stands where its first event id was, and before
        # every event id where the key is the record its producer states.
        # The event ids are the whole step's, its parts' after its own, and
        # the key stands for the row's own first event id where it has one.
        (
            f"coalesce({_v1('extensions', 'extra.source_uuids')}, "
            f"CASE WHEN {LAKE_STEP_KEY} = {_STATED_PRIMARY} THEN to_json(list_prepend("
            f"{LAKE_STEP_KEY}, list_filter(coalesce({_EVENT_IDS}, []), "
            f"lambda event_id: event_id <> {_STATED_PRIMARY}))) "
            f"WHEN {LAKE_STEP_KEY} IS NOT NULL THEN to_json(list_prepend("
            f"{LAKE_STEP_KEY}, coalesce(({_EVENT_IDS})[CASE WHEN len(event_ids) > 0 "
            "THEN 2 ELSE 1 END:], CAST([] AS VARCHAR[])))) "
            f"WHEN {_EVENT_IDS} IS NOT NULL THEN to_json({_EVENT_IDS}) END)"
        ),
        "source_uuids",
    ),
    (
        (f"coalesce({_v1_string('extensions', 'extra.agent_id')}, {LAKE_SUBAGENT_ID})"),
        "agent_id",
    ),
    (f"coalesce({_v1('extensions', 'extra.images')}, {_ours('extensions', IMAGES)})", "images"),
    (
        # The kind of the record's origin: the text an ATIF v1 step kept, or
        # the ``kind`` of the object the converter writes (the kind alone,
        # where it wrote text).
        (
            f"CASE WHEN json_type(extensions, '{_V1}.extra.origin') = 'VARCHAR' "
            f"THEN {_v1_string('extensions', 'extra.origin')} "
            f"WHEN json_type(extensions, '{_OURS}.{STEP_ORIGIN}') = 'VARCHAR' "
            f"THEN {_ours_string('extensions', STEP_ORIGIN)} "
            f"WHEN json_type(extensions, '{_OURS}.{STEP_ORIGIN}.kind') = 'VARCHAR' "
            f"THEN {_ours_string('extensions', f'{STEP_ORIGIN}.kind')} END"
        ),
        "origin",
    ),
    (
        (
            f"coalesce({_v1_flag('extensions', 'extra.is_meta')}, "
            f"{_ours_flag('extensions', STEP_IS_META)}, false)"
        ),
        "is_meta",
    ),
)

#: A step's primary uuid, the key the embedding store uses, over a ``steps``
#: row: the first raw record uuid an ATIF v1 step kept, else the step's key
#: (:data:`~atif_duck.domain.spine.LAKE_STEP_KEY`, unique in its corpus; the
#: loader makes it the record id a converter-written step states as its key).
#: It is ``source_uuids[0]`` of the same step in the ``steps`` view.
PRIMARY_UUID_SQL: Final = (
    f"coalesce(json_extract_string(extensions, '{_V1}.extra.source_uuids[0]'), {LAKE_STEP_KEY})"
)

_SYNTHETIC: Final = f"coalesce({_v1_flag('extensions', 'synthetic_observation')}, false)"
_CALL_ID: Final = (
    f"coalesce({_v1_string('extensions', 'original_tool_call_id')}, {LAKE_ACTION_KEY})"
)

#: ``tool_calls`` columns after the session key, then the canonical columns.
TOOL_CALL_COLUMNS: tuple[tuple[str, str], ...] = (
    (LAKE_STEP_ID, "step_id"),
    (LAKE_TS, "ts"),
    (f'coalesce({_v1_string("extensions", "original_function_name")}, "name")', "tool_name"),
    (_CALL_ID, "tool_use_id"),
    ("arguments", "tool_input"),
    ('canonical."type"', "canonical_type"),
    (
        'CASE canonical."type" '
        + " ".join(f"WHEN '{kind}' THEN to_json(canonical.{kind})" for kind in PAYLOAD_KINDS)
        + " END",
        "canonical_payload",
    ),
)

#: Which actions are tool calls: every one but a v1 result that had no call.
TOOL_CALL_FILTER: Final = f"NOT {_SYNTHETIC}"

_RESULT_MARKS: tuple[str, ...] = (
    "observation_content_was_string",
    "observation_content_was_empty_list",
    "observation_extra",
    "has_empty_observation_result",
    "observation_results",
    "synthetic_observation",
)

#: Which actions hold a tool result: one with an output, an error flag or an
#: error (a call that failed with no output still has an outcome), an end
#: time (a call that returned nothing still returned), or a mark the SDK
#: leaves for a v1 result.
TOOL_RESULT_FILTER: Final = (
    "((output IS NOT NULL AND len(output) > 0) OR errored IS NOT NULL OR error IS NOT NULL OR "
    "end_time IS NOT NULL OR "
    + " OR ".join(f"{_v1('extensions', mark)} IS NOT NULL" for mark in _RESULT_MARKS)
    + ")"
)

#: One output part as the JSON object an ATIF v1 content part is. A part that
#: carries structured ``data`` keeps it; a v1 part never has one.
_V1_PART: Final = (
    "CASE WHEN part.\"type\" = 'text' THEN json_object('type', 'text', 'text', part.\"text\") "
    'WHEN part."data" IS NOT NULL THEN json_object(\'type\', part."type", \'data\', part."data") '
    "ELSE json_object('type', part.\"type\", 'source', json_object("
    "'media_type', part.source.media_type, "
    "'path', coalesce(part.source.uri, part.source.digest))) END"
)

_CONTENT: Final = (
    "CASE "
    f"WHEN {_v1_flag('extensions', 'observation_content_was_string')} "
    'THEN to_json(output[1]."text") '
    f"WHEN {_v1_flag('extensions', 'observation_content_was_empty_list')} "
    "THEN CAST('[]' AS JSON) "
    "WHEN output IS NULL OR len(output) = 0 THEN NULL "
    f"WHEN {_v1('extensions')} IS NULL AND len(output) = 1 AND output[1].\"type\" = 'text' "
    'THEN to_json(output[1]."text") '
    f"ELSE to_json(list_transform(output, lambda part: {_V1_PART})) END"
)

#: ``tool_results`` columns after the session key.
TOOL_RESULT_COLUMNS: tuple[tuple[str, str], ...] = (
    (LAKE_STEP_ID, "step_id"),
    (LAKE_TS, "ts"),
    (f"CASE WHEN {_SYNTHETIC} THEN NULL ELSE {_CALL_ID} END", "tool_use_id"),
    (_CONTENT, "content"),
    (
        # ``errored`` is "implied true when ``error`` is set"; an action that
        # states neither keeps NULL, as a v1 result with no flag does.
        (
            f"coalesce({_v1_flag('extensions', 'observation_extra.is_error')}, errored, "
            "CASE WHEN error IS NOT NULL THEN true END)"
        ),
        "is_error",
    ),
    (
        (
            f"coalesce(CAST({_v1('extensions', 'observation_extra.exit_code')} AS BIGINT), "
            "canonical.shell_command.exit_code, canonical.script_exec.exit_code, "
            f"TRY_CAST({_ours('extensions', ACTION_EXIT_CODE)} AS BIGINT))"
        ),
        "exit_code",
    ),
    (
        (
            f"coalesce({_v1_flag('extensions', 'observation_extra.interrupted')}, "
            f"{_ours_flag('extensions', ACTION_INTERRUPTED)})"
        ),
        "interrupted",
    ),
    (
        (
            f"coalesce({_v1('extensions', 'observation_extra.images')}, "
            f"{_ours('extensions', IMAGES)})"
        ),
        "images",
    ),
)

#: Which steps are copies a self-contained child trajectory holds of its
#: parent's steps. The column has the same name on ``steps`` and,
#: denormalized, on ``actions``.
_COPIED_STEP: Final = "original_trajectory_id IS NOT NULL"

#: Which steps, and which actions, are rows of the step-level relations: the
#: session's own (not a copy) that have a number across the session. A step
#: with no number is one its producer left out of the session's numbered
#: list (:func:`atif_duck.domain.spine_rows.build_rows`): the converter
#: numbers the steps a session has when read as one transcript, and writes an
#: API error or a compaction record with no summary as a step outside that
#: list, so no number after it moves. Such a step is a row of ``atif_steps``
#: only. Its actions are rows of ``atif_actions`` only, unless the step is a
#: part of a numbered step: its actions then carry that number, and its text,
#: its event ids and its token counts are on that step's row
#: (:data:`~atif_duck.domain.spine.LAKE_PARTS`).
NATIVE_STEP_FILTER: Final = f"original_trajectory_id IS NULL AND {LAKE_STEP_ID} IS NOT NULL"

#: The order of a step's calls, and of its results (a v1 document says when
#: its results were not in call order).
_CALL_ORDER: Final = "action_index"
_RESULT_ORDER: Final = (
    f"coalesce(CAST({_v1('extensions', 'observation_result_index')} AS BIGINT), action_index)"
)


_CALL_WHERE: Final = f"{NATIVE_STEP_FILTER} AND {TOOL_CALL_FILTER}"
_RESULT_WHERE: Final = f"{NATIVE_STEP_FILTER} AND {TOOL_RESULT_FILTER}"


@dataclass(frozen=True, slots=True)
class SpineSource:
    """Where the spine is read from, and what its renamed columns are called there."""

    #: ``{spine table: what to select it from}``.
    tables: dict[str, str]
    #: The column holding the lake's session key.
    session_key: str
    #: The trajectory's own ``session_id`` and ``agent`` columns.
    upstream_session_id: str
    agent: str
    #: The columns that together name one session (the key alone, or the
    #: corpus and the key where one relation holds every corpus).
    session_columns: tuple[str, ...] = ()

    @property
    def join_columns(self) -> tuple[str, ...]:
        """The columns a session's rows are joined and grouped on."""
        return self.session_columns or (self.session_key,)


def _trajectory_columns(source: SpineSource) -> tuple[tuple[str, str], ...]:
    """``v_raw_trajectories`` columns before the session key, over ``t`` joined to ``s`` and ``k``."""
    agent = f"t.{source.agent}"
    # What a document that never was ATIF v1 says where a v1 trajectory's
    # ``agent.extra`` said it: where the session started, and, for a session
    # another session spawned as a subagent, which one and how deep.
    spawned = "t.parent_reason = 'subagent'"
    environment = (
        "CASE WHEN (t.environments IS NOT NULL AND len(t.environments) > 0) "
        f"OR coalesce({spawned}, false) THEN json_object("
        "'cwd', t.environments[1].cwd, 'git', json_object('branch', t.environments[1].vcs.branch), "
        f"'parent_thread_id', CASE WHEN {spawned} THEN t.parent_trajectory_id END, "
        f"'spawn_depth', CASE WHEN {spawned} THEN "
        f"{_ours('t.extensions', TRAJECTORY_SPAWN_DEPTH)} END) END"
    )
    reported = _ours("s.extensions", SESSION_REPORTED_COST)
    metrics_extra = (
        f"coalesce({_v1('t.final_metrics.extensions', 'extra')}, "
        f"CASE WHEN {reported} IS NOT NULL "
        f"THEN json_object('{SESSION_REPORTED_COST}', {reported}) END)"
    )
    from_v1 = f"{_v1('t.extensions')} IS NOT NULL"
    # A v1 root's total is the session's already. A native session's is its
    # session record's, else the sum over its trajectories less what the
    # copied steps cost (a copy counts in its own trajectory's total), else,
    # where a copy states no cost to take off, the native steps' own.
    cost = (
        f"CASE WHEN {from_v1} THEN t.final_metrics.total_cost_usd "
        "ELSE coalesce(s.final_metrics.total_cost_usd, CASE WHEN coalesce(p.unpriced, 0) = 0 "
        "THEN c.cost - coalesce(p.cost, 0) ELSE n.cost END) END"
    )
    return (
        (
            f"coalesce({_v1_string('t.extensions', 'schema_version')}, t.schema_version)",
            "schema_version",
        ),
        (f"t.{source.upstream_session_id}", "session_id"),
        (
            (
                f"CASE WHEN coalesce({_v1_flag('t.extensions', 'omitted_trajectory_id')}, false) "
                "THEN NULL ELSE t.trajectory_id END"
            ),
            "trajectory_id",
        ),
        (
            (
                f'CAST(struct_pack("name" := {agent}."name", "version" := {agent}."version", '
                f'model_name := {agent}.model."name", '
                f"extra := coalesce({_v1(f'{agent}.extensions', 'extra')}, {environment})) "
                f"AS {_AGENT_TYPE})"
            ),
            "agent",
        ),
        (
            (
                f"CASE WHEN coalesce({_v1_flag('t.extensions', 'omitted_final_metrics')}, false) "
                f"OR (t.final_metrics IS NULL AND {cost} IS NULL AND {metrics_extra} IS NULL) "
                "THEN NULL ELSE CAST(struct_pack("
                "total_prompt_tokens := t.final_metrics.total_input_tokens, "
                "total_completion_tokens := t.final_metrics.total_output_tokens, "
                "total_cached_tokens := coalesce(t.final_metrics.total_cache_read_tokens, CAST("
                f"{_v1('t.final_metrics.extensions', 'unpromoted_total_cached_tokens')} AS BIGINT)), "
                f"total_cost_usd := {cost}, "
                "total_steps := t.final_metrics.total_steps, "
                f"extra := {metrics_extra}) "
                f"AS {_FINAL_METRICS_TYPE}) END"
            ),
            "final_metrics",
        ),
        (f"coalesce({_v1('t.extensions', 'extra')}, k.extra)", "extra"),
        (f"t.{LAKE_DOCUMENT_PATH}", "trajectory_path"),
    )


def _subagent_id(alias: str) -> str:
    """What a subagent trajectory is called: the agent id its producer recorded, else its own id.

    The same rule the loader names a subagent's steps by
    (:data:`~atif_duck.domain.spine.LAKE_SUBAGENT_ID`).
    """
    return f"coalesce({_ours_string(f'{alias}.extensions', TRAJECTORY_AGENT_ID)}, {alias}.trajectory_id)"


def _trajectory_from(source: SpineSource) -> str:
    """The ``FROM`` of the session rows: the root trajectory, its session record, its children, its cost.

    ``c`` holds the sum of the session's trajectories' total cost, ``p`` what
    its copied steps cost and how many of them have ``metrics`` and no cost,
    and ``n`` what the native steps cost in a session that has such a copy
    (NULL when a native step is unpriced too), for a session whose session
    record states no total of its own.

    ``k`` holds, per session, the subagent trajectories as the JSON list a v1
    trajectory declares under ``extra.subagents``, for a session whose root
    carries no v1 ``extra`` of its own: the inverse of how the SDK turns a
    v1.7 embedded subagent into a child trajectory. ``spawn_depth`` and
    ``parent_agent_id`` are what the trajectory's producer states under this
    project's namespace, and otherwise follow lineage like ``agent_id`` does
    (:data:`~atif_duck.domain.spine.LAKE_SPAWN_DEPTH`,
    :data:`~atif_duck.domain.spine.LAKE_PARENT_SUBAGENT_ID`): a subagent the
    thread spawned after a context rollover is a first-level one with no
    parent agent, whatever its ``trajectory_depth``.
    """
    keys = source.join_columns
    trajectories = source.tables[TRAJECTORIES]
    child_keys = ", ".join(f"c.{key}" for key in keys)
    children = (
        f"SELECT {child_keys}, to_json(struct_pack(subagents := list(struct_pack("  # noqa: S608  # nosec B608 - module constants only
        f"agent_id := {_subagent_id('c')}, "
        f"agent_type := {_ours_string('c.extensions', TRAJECTORY_AGENT_TYPE)}, "
        f"description := {_ours_string('c.extensions', TRAJECTORY_DESCRIPTION)}, "
        f"parent_tool_call_id := c.{LAKE_PARENT_ACTION_KEY}, "
        f"link_source := coalesce({_ours_string('c.extensions', TRAJECTORY_LINK_SOURCE)}, 'lineage'), "
        f"spawn_depth := coalesce(TRY_CAST({_ours('c.extensions', TRAJECTORY_SPAWN_DEPTH)} AS BIGINT), "
        f"c.{LAKE_SPAWN_DEPTH}), "
        f"parent_agent_id := coalesce({_ours_string('c.extensions', TRAJECTORY_PARENT_AGENT_ID)}, "
        f"c.{LAKE_PARENT_SUBAGENT_ID})) "
        "ORDER BY c.start_time, c.trajectory_id))) AS extra "
        f"FROM {trajectories} c "
        f"WHERE c.parent_reason = 'subagent' AND NOT c.{LAKE_SESSION_ROOT} GROUP BY {child_keys}"
    )
    # The specification's all-or-nothing rule: a total exists only when every
    # trajectory of the session states one.
    totals = (
        f"SELECT {', '.join(keys)}, CASE WHEN count(*) = count(final_metrics.total_cost_usd) "  # noqa: S608  # nosec B608 - module constants only
        "THEN sum(final_metrics.total_cost_usd) END AS cost "
        f"FROM {trajectories} GROUP BY {', '.join(keys)}"
    )
    steps = source.tables[STEPS]
    unpriced = "metrics IS NOT NULL AND metrics.cost_usd IS NULL"
    copies = (
        f"SELECT {', '.join(keys)}, sum(metrics.cost_usd) AS cost, "  # noqa: S608  # nosec B608 - module constants only
        f"count(*) FILTER (WHERE {unpriced}) AS unpriced "
        f"FROM {steps} WHERE {_COPIED_STEP} GROUP BY {', '.join(keys)}"
    )
    # Read only for a session with an unpriced copy, which is the one case
    # the subtraction cannot serve. Every step that is no copy counts, one
    # with no number in the session included: its cost is the session's.
    natives = (
        f"SELECT {', '.join(keys)}, CASE WHEN count(*) FILTER (WHERE {unpriced}) = 0 "  # noqa: S608  # nosec B608 - module constants only
        f"THEN sum(metrics.cost_usd) END AS cost FROM {steps} WHERE NOT ({_COPIED_STEP}) "
        f"AND ({', '.join(keys)}) IN (SELECT {', '.join(keys)} FROM {steps} "
        f"WHERE {_COPIED_STEP} AND {unpriced}) GROUP BY {', '.join(keys)}"
    )
    return (
        f"{trajectories} t "
        f"LEFT JOIN {source.tables[SESSIONS]} s ON {_on('s', keys)} "
        f"LEFT JOIN ({children}) k ON {_on('k', keys)} "
        f"LEFT JOIN ({totals}) c ON {_on('c', keys)} "
        f"LEFT JOIN ({copies}) p ON {_on('p', keys)} "
        f"LEFT JOIN ({natives}) n ON {_on('n', keys)} "
        f"WHERE t.{LAKE_SESSION_ROOT}"
    )


def _on(alias: str, keys: tuple[str, ...]) -> str:
    return " AND ".join(f"{alias}.{key} = t.{key}" for key in keys)


def _select(columns: tuple[tuple[str, str], ...]) -> str:
    return ", ".join(f"{expression} AS {alias}" for expression, alias in columns)


def _raw_relation(source: SpineSource, relation: str) -> SqlFragment:
    key = source.session_key
    if relation == RAW_TRAJECTORIES:
        corpus = f", t.{CORPUS_COLUMN}" if CORPUS_COLUMN in source.session_columns else ""
        return SqlFragment(
            f"SELECT {_select(_trajectory_columns(source))}, t.{key} AS {SESSION_ID_PATH}{corpus} "  # noqa: S608  # nosec B608 - module constants only
            f"FROM {_trajectory_from(source)}"
        )
    columns, table, where = {
        RAW_STEPS: (STEP_COLUMNS, STEPS, NATIVE_STEP_FILTER),
        RAW_TOOL_CALLS: (TOOL_CALL_COLUMNS, ACTIONS, _CALL_WHERE),
        RAW_TOOL_RESULTS: (TOOL_RESULT_COLUMNS, ACTIONS, _RESULT_WHERE),
    }[relation]
    return SqlFragment(
        f"SELECT {key} AS session_id, {_select(columns)} FROM {source.tables[table]} WHERE {where}"  # noqa: S608  # nosec B608 - module constants only
    )


#: The raw spine relations, as the registry and the lake reader bind them.
RAW_SPINE_SOURCE: SpineSource = SpineSource(
    tables={name: table.relation for name, table in SPINE_TABLES.items()},
    session_key=SESSION_ID_PATH,
    upstream_session_id="session_id",
    agent="agent",
)

#: Each compatibility raw relation over the raw spine relations, which hold
#: every corpus their registration does (the lake reader's hold every corpus
#: of the lake, a staging registration's the one it staged): a session is the
#: corpus and the key together, and the trajectories relation ends with the
#: row's own ``corpus``.
LAKE_READER_COMPAT_SQL: dict[str, SqlFragment] = {
    relation: _raw_relation(
        SpineSource(
            tables=RAW_SPINE_SOURCE.tables,
            session_key=SESSION_ID_PATH,
            upstream_session_id="session_id",
            agent="agent",
            session_columns=(CORPUS_COLUMN, SESSION_ID_PATH),
        ),
        relation,
    )
    for relation in (RAW_TRAJECTORIES, RAW_STEPS, RAW_TOOL_CALLS, RAW_TOOL_RESULTS)
}

#: A session's tool calls and its tool results over the raw spine relations,
#: each ``session_id``, the relation's columns, then :data:`ORDER_COLUMN`:
#: what a reader that walks a step's calls and results in document order
#: selects from (the raw relations the views read carry no ordinal).
RAW_ORDERED_SQL: dict[str, SqlFragment] = {
    relation: SqlFragment(
        f"(SELECT {SESSION_ID_PATH} AS session_id, {_select(columns)}, {order} AS {ORDER_COLUMN} "  # noqa: S608  # nosec B608 - module constants only
        f"FROM {RAW_SPINE_SOURCE.tables[ACTIONS]} WHERE {where})"
    )
    for relation, columns, order, where in (
        (RAW_TOOL_CALLS, TOOL_CALL_COLUMNS, _CALL_ORDER, _CALL_WHERE),
        (RAW_TOOL_RESULTS, TOOL_RESULT_COLUMNS, _RESULT_ORDER, _RESULT_WHERE),
    )
}

#: Each compatibility raw relation's columns: a raw reader may carry more than its view shows.
RAW_COMPAT_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    RAW_TRAJECTORIES: TRAJECTORY_RELATION_COLUMNS,
    RAW_STEPS: VIEW_SCHEMA["steps"],
    RAW_TOOL_CALLS: (*VIEW_SCHEMA["tool_calls"], *TOOL_CALL_CANONICAL_COLUMNS),
    RAW_TOOL_RESULTS: VIEW_SCHEMA["tool_results"],
}


def lake_compat_sources(
    lake_alias: str, *, agent_column: str, session_key: str, collision_prefix: str
) -> dict[str, SqlFragment]:
    """Each compatibility relation as a parenthesized subquery over the lake's own tables.

    The keys are the names the lake's tables had before the spine
    (``sessions``, ``steps``, ``tool_calls``, ``tool_results``), and each
    subquery yields what that table held: ``corpus``, ``agent`` and
    ``session_id`` first, then the relation's columns. The two step-level ones
    end with :data:`ORDER_COLUMN`, which orders a step's calls and results.
    """
    source = SpineSource(
        tables={name: f"{lake_alias}.{name}" for name in SPINE_TABLES},
        session_key=session_key,
        upstream_session_id=f"{collision_prefix}session_id",
        agent=f"{collision_prefix}{agent_column}",
        session_columns=(CORPUS_COLUMN, session_key),
    )
    identity = f"{CORPUS_COLUMN}, {agent_column}, {session_key}"
    t_identity = f"t.{CORPUS_COLUMN}, t.{agent_column}, t.{session_key}"
    trajectory_from = _trajectory_from(source)
    actions = source.tables[ACTIONS]
    return {
        "sessions": SqlFragment(
            f"(SELECT {t_identity}, {_select(_trajectory_columns(source))} "  # noqa: S608  # nosec B608 - module constants only
            f"FROM {trajectory_from})"
        ),
        "steps": SqlFragment(
            f"(SELECT {identity}, {_select(STEP_COLUMNS)} FROM {source.tables[STEPS]} "  # noqa: S608  # nosec B608 - module constants only
            f"WHERE {NATIVE_STEP_FILTER})"
        ),
        "tool_calls": SqlFragment(
            f"(SELECT {identity}, {_select(TOOL_CALL_COLUMNS)}, {_CALL_ORDER} AS {ORDER_COLUMN} "  # noqa: S608  # nosec B608 - module constants only
            f"FROM {actions} WHERE {_CALL_WHERE})"
        ),
        "tool_results": SqlFragment(
            f"(SELECT {identity}, {_select(TOOL_RESULT_COLUMNS)}, {_RESULT_ORDER} AS {ORDER_COLUMN} "  # noqa: S608  # nosec B608 - module constants only
            f"FROM {actions} WHERE {_RESULT_WHERE})"
        ),
    }


__all__ = [
    "LAKE_READER_COMPAT_SQL",
    "NATIVE_STEP_FILTER",
    "ORDER_COLUMN",
    "PAYLOAD_KINDS",
    "PRIMARY_UUID_SQL",
    "RAW_COMPAT_COLUMNS",
    "RAW_ORDERED_SQL",
    "RAW_SPINE_SOURCE",
    "STEP_COLUMNS",
    "STEP_MESSAGE_SQL",
    "TOOL_CALL_CANONICAL_COLUMNS",
    "TOOL_CALL_COLUMNS",
    "TOOL_CALL_FILTER",
    "TOOL_RESULT_COLUMNS",
    "TOOL_RESULT_FILTER",
    "SpineSource",
    "lake_compat_sources",
]

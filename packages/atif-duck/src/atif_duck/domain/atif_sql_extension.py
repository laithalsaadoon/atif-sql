# SPDX-License-Identifier: Apache-2.0

"""The members atif-sql's converter writes under its extension namespace, as the lake reads them.

ATIF v2 has no typed field for some of what a Claude Code or Codex log
states: that a user record was injected by the harness, which attachments a
step carried, a subagent's own id. The converter writes each under
``extensions["io.github.laithalsaadoon.atif-sql"]`` on the object it
describes, and the compatibility relations
(:mod:`atif_duck.domain.compat`) read them from there, after the member the
SDK keeps for a document upgraded from ATIF v1 and after the typed v2 field.

The names are the converter's (``atif_converter.domain.v2``). The two
packages may not import each other, so this module holds a copy, and
``packages/atif-cli/tests/test_extension_names_twin_pin.py`` holds the two
together and reads each name back from a document the converter wrote.

Pure constants: no duckdb import.
"""

from __future__ import annotations

from typing import Final

# --- on a step ---------------------------------------------------------------
#: The raw record was marked ``isMeta``: text the harness wrote in the user role.
STEP_IS_META: Final = "is_meta"
#: The raw record's ``origin``: the object as written (its ``kind`` names who
#: wrote the record), or the kind alone as text.
STEP_ORIGIN: Final = "origin"
#: The step's number across its session, as the converter states it for the
#: steps of the session read as one transcript; the row builder numbers a
#: session by it (``atif_duck.domain.spine_rows.SESSION_STEP_ID_KEY`` is the
#: same name).
STEP_SESSION_STEP_ID: Final = "session_step_id"
#: The id of the raw record the step is keyed by, stated when it is not the
#: first of the step's ``event_ids``.
STEP_PRIMARY_UUID: Final = "primary_uuid"
#: The time of the step's own record, stated when ``start_time`` is a later one.
STEP_RECORDED_TIME: Final = "recorded_time"
#: On a step or an action: the inline attachments moved to the blob store,
#: each ``{"media_type", "sha256", "bytes", "width"?, "height"?}``.
IMAGES: Final = "images"

# --- on an action ------------------------------------------------------------
#: The tool result said whether the call was interrupted.
ACTION_INTERRUPTED: Final = "interrupted"
#: The exit code the log gives for the call.
ACTION_EXIT_CODE: Final = "exit_code"

# --- on a trajectory ---------------------------------------------------------
#: The agent's own id for a subagent (Claude Code's ``agentId``, a Codex thread id).
TRAJECTORY_AGENT_ID: Final = "agent_id"
#: How the subagent's link to the call that spawned it was found.
TRAJECTORY_LINK_SOURCE: Final = "link_source"
#: What a subagent's sidecar says of it.
TRAJECTORY_AGENT_TYPE: Final = "agent_type"
TRAJECTORY_DESCRIPTION: Final = "description"
TRAJECTORY_SPAWN_DEPTH: Final = "spawn_depth"
TRAJECTORY_PARENT_AGENT_ID: Final = "parent_agent_id"

# --- on a session ------------------------------------------------------------
#: The session's cost as the agent's own log reports it.
SESSION_REPORTED_COST: Final = "reported_cost_usd"

#: File extension per media type of a blob the converter stored; any other
#: type is stored as :data:`BLOB_EXTENSION_FALLBACK`. The converter's table
#: (``atif_converter.domain.blobs``), held equal by the same test.
BLOB_EXTENSIONS: Final[dict[str, str]] = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/gif": "gif",
    "image/webp": "webp",
    "application/pdf": "pdf",
}
BLOB_EXTENSION_FALLBACK: Final = "bin"

__all__ = [
    "ACTION_EXIT_CODE",
    "ACTION_INTERRUPTED",
    "BLOB_EXTENSIONS",
    "BLOB_EXTENSION_FALLBACK",
    "IMAGES",
    "SESSION_REPORTED_COST",
    "STEP_IS_META",
    "STEP_ORIGIN",
    "STEP_PRIMARY_UUID",
    "STEP_RECORDED_TIME",
    "STEP_SESSION_STEP_ID",
    "TRAJECTORY_AGENT_ID",
    "TRAJECTORY_AGENT_TYPE",
    "TRAJECTORY_DESCRIPTION",
    "TRAJECTORY_LINK_SOURCE",
    "TRAJECTORY_PARENT_AGENT_ID",
    "TRAJECTORY_SPAWN_DEPTH",
]

# SPDX-License-Identifier: Apache-2.0

"""ATIF v2 output: the names every emitter in this package shares.

A session log becomes an ATIF v2 *events* document, one event per thing a raw
record says (:mod:`atif_converter.domain.v2.events` builds the records), and
the official ``atif`` SDK consolidates that into the *trajectories* document
(:mod:`atif_converter.infrastructure.atif_sdk`). Consolidation, validation and
format detection are the SDK's. What is ours is the map from an agent's raw
records to events: :mod:`atif_converter.domain.v2.claude_code` and
:mod:`atif_converter.domain.v2.codex`.

What ATIF v2 has no typed field for is written under one extension namespace,
:data:`EXTENSION_NAMESPACE`, on the object it describes. The member names are
constants here because a reader in another package (the lake's compatibility
relations) reads them by name.
"""

from __future__ import annotations

from typing import Final

#: The ATIF version every emitter here writes.
SCHEMA_VERSION: Final = "ATIF-v2.0"

#: The reverse-DNS namespace of everything atif-sql adds to a document. The
#: lake's loader holds the same string (``atif_duck.domain.spine``); a test
#: pins the two together.
EXTENSION_NAMESPACE: Final = "io.github.laithalsaadoon.atif-sql"

#: The names the emitters are registered under in the ``atif.adapters``
#: entry-point group. Neither equals a built-in format name (``claude-code``,
#: ``codex``) nor starts with one followed by a dash, which is how the SDK
#: matches a plugin to a built-in name, so ``atif convert --from claude-code``
#: still means the SDK's own adapter.
ADAPTER_CLAUDE_CODE: Final = "atif-sql-claude-code"
ADAPTER_CODEX: Final = "atif-sql-codex"

#: The agent names written to ``trajectory.agent.name``.
AGENT_CLAUDE_CODE: Final = "claude-code"
AGENT_CODEX: Final = "codex"

# --- members of ``extensions[EXTENSION_NAMESPACE]`` ---------------------------
#: On a step: the raw record was marked ``isMeta`` (text the harness injected
#: as a user record: a command's expansion, a reminder, a coordinator message).
STEP_IS_META: Final = "is_meta"
#: On a step: the raw record's ``origin`` object, as written.
STEP_ORIGIN: Final = "origin"
#: On a step or an action: the inline attachments lifted into the blob store,
#: each ``{"media_type", "sha256", "bytes", "width"?, "height"?}``.
IMAGES: Final = "images"
#: On an action: the tool result said the call was interrupted.
ACTION_INTERRUPTED: Final = "interrupted"
#: On an action: the exit code the raw log gives for the call. It is also
#: copied into the canonical overlay when the overlay's kind has a place for
#: one (``shell_command``, ``script_exec``).
ACTION_EXIT_CODE: Final = "exit_code"
#: On a trajectory: the agent's own id for a subagent (Claude Code ``agentId``,
#: a Codex thread id), and how the link to its spawning call was found.
TRAJECTORY_AGENT_ID: Final = "agent_id"
TRAJECTORY_LINK_SOURCE: Final = "link_source"

#: The namespaces of top-level ``extension`` records the emitters write.
LOSS_REPORT_NAMESPACE: Final = f"{EXTENSION_NAMESPACE}.loss_report"

__all__ = [
    "ACTION_EXIT_CODE",
    "ACTION_INTERRUPTED",
    "ADAPTER_CLAUDE_CODE",
    "ADAPTER_CODEX",
    "AGENT_CLAUDE_CODE",
    "AGENT_CODEX",
    "EXTENSION_NAMESPACE",
    "IMAGES",
    "LOSS_REPORT_NAMESPACE",
    "SCHEMA_VERSION",
    "STEP_IS_META",
    "STEP_ORIGIN",
    "TRAJECTORY_AGENT_ID",
    "TRAJECTORY_LINK_SOURCE",
]

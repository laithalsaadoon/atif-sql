# SPDX-License-Identifier: Apache-2.0

"""The names and bounds of keyword search (the ``find_text`` macro and ``atif-sql find``).

Three surfaces hold the text of a session, and a keyword can sit in any of
them: what was said (a step's ``message``), what was run (a tool call's
arguments), and what came back (a tool result's content). Commands, file
paths and error strings mostly live in the last two, which is why the search
covers all three.

Pure domain module: stdlib only, no duckdb, so the CLI reads these on its
lean import path.
"""

from __future__ import annotations

#: Where a hit matched, in ``matched_in`` order: a step's message, a tool
#: call's arguments, a tool result's content.
FIND_SURFACES: tuple[str, ...] = ("message", "arguments", "results")

#: What brackets the matched text inside a snippet. ASCII, so a snippet
#: survives any JSON encoder and any terminal unchanged.
MATCH_START: str = ">>>"
MATCH_END: str = "<<<"

#: Characters of context kept on each side of the match.
SNIPPET_CONTEXT_CHARS: int = 90

#: The most of a long match a snippet marks; the text after it is context.
SNIPPET_MATCH_CHARS: int = 120

#: What stands for text cut off either end of a snippet.
SNIPPET_ELLIPSIS: str = "..."

#: Every value ``session_outcomes.kind`` takes.
SESSION_KINDS: tuple[str, ...] = ("interactive", "one_shot_job", "turn_audit")

#: The kinds that are automated audits of other sessions. An audit session's
#: prompt quotes the turn it reviews, so text that appears once in real work
#: appears again in every audit of it. ``atif-sql find`` leaves these out
#: unless asked.
AUDIT_KINDS: tuple[str, ...] = ("turn_audit",)

__all__ = [
    "AUDIT_KINDS",
    "FIND_SURFACES",
    "MATCH_END",
    "MATCH_START",
    "SESSION_KINDS",
    "SNIPPET_CONTEXT_CHARS",
    "SNIPPET_ELLIPSIS",
    "SNIPPET_MATCH_CHARS",
]

# SPDX-License-Identifier: Apache-2.0

"""The names and bounds of keyword search (the ``find_text`` macro and ``atif-sql find``).

Three surfaces hold the text of a session, and a keyword can sit in any of
them: what was said (a step's ``message``), what was run (a tool call's
arguments), and what came back (a tool result's content). Commands, file
paths and error strings mostly live in the last two, which is why the search
covers all three.

Pure domain module: the stdlib, the authorship names and SQL text, no duckdb, so the
CLI reads these on its lean import path.
"""

from __future__ import annotations

# The session kinds are the authorship module's; they are re-exported here
# because a hit's ``kind`` column takes them.
from atif_duck.domain.authorship import AUDIT_KINDS, SESSION_KINDS
from atif_duck.domain.sql_literal import SqlFragment

#: Where a hit matched, in ``matched_in`` order: a step's message, a tool
#: call's arguments, a tool result's content.
FIND_SURFACES: tuple[str, ...] = ("message", "arguments", "results")

#: A tool call's arguments as the text that is searched: its top-level values
#: joined by line breaks (a nested value as its JSON text), so a quote or a
#: line break in a value matches as written and a JSON key never matches. An
#: expression over ``tool_calls.tool_input``. The text index cuts its
#: passages from the same expression, so ``find`` and ``search`` read one text.
ARGUMENTS_TEXT_SQL: SqlFragment = SqlFragment(
    "array_to_string(json_extract_string(tool_input, '$.*'), chr(10))"
)

#: A tool result as the text that is searched: its content when that is a
#: string, its JSON text otherwise. An expression over ``tool_results.content``.
RESULT_TEXT_SQL: SqlFragment = SqlFragment("json_extract_string(content, '$')")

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

__all__ = [
    "ARGUMENTS_TEXT_SQL",
    "AUDIT_KINDS",
    "FIND_SURFACES",
    "MATCH_END",
    "MATCH_START",
    "RESULT_TEXT_SQL",
    "SESSION_KINDS",
    "SNIPPET_CONTEXT_CHARS",
    "SNIPPET_ELLIPSIS",
    "SNIPPET_MATCH_CHARS",
]

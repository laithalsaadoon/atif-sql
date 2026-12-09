# SPDX-License-Identifier: Apache-2.0

"""How the engine leg words what it found: one line per finding, and a bounded list of them."""

from __future__ import annotations

from typing import Final

#: How many lines of one kind a row lists before it says how many more there are.
EVIDENCE_LIMIT: Final = 10

#: The longest an error's line is quoted at.
_LINE_LIMIT: Final = 300


def first_line(text: str) -> str:
    """The first non-empty line of ``text``, bounded: what an error says before its detail."""
    for line in text.strip().splitlines():
        if line.strip():
            return line.strip()[:_LINE_LIMIT]
    return ""


def raised(exc: BaseException) -> str:
    """An exception as evidence: its type and the first line of its message."""
    return f"{type(exc).__name__}: {first_line(str(exc))}"


def clipped(lines: list[str]) -> tuple[str, ...]:
    """``lines``, cut at :data:`EVIDENCE_LIMIT` with a count of what was left out."""
    if len(lines) <= EVIDENCE_LIMIT:
        return tuple(lines)
    return (*lines[:EVIDENCE_LIMIT], f"and {len(lines) - EVIDENCE_LIMIT} more")


__all__ = ["EVIDENCE_LIMIT", "clipped", "first_line", "raised"]

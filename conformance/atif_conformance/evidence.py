# SPDX-License-Identifier: Apache-2.0

"""How a leg words what it found: one line per finding, a bounded list, and no session text.

ERROR TEXT CAN QUOTE A SESSION. A converter, a validator and DuckDB each say
what they choked on, and what they choked on is a value: a timestamp that is
not one, the input a model refused. Over the committed fixtures and over a
recording against the stand-in that value is synthetic, so the message is
quoted, which is what makes a report from a pull request or the release
workflow useful. Over a developer's own sessions it would put session
content into a report that gets pasted into an issue. So while
:func:`session_errors_withheld` is active, :func:`raised` and :func:`quoted`
give the error's type and leave its message out, and the shipped packages'
loggers are silenced, since they log the same messages to stderr. The tool's
``--quote-errors`` flag turns the withholding off.
"""

from __future__ import annotations

import contextlib
from contextvars import ContextVar
from typing import TYPE_CHECKING, Final

from loguru import logger

if TYPE_CHECKING:
    from collections.abc import Generator

#: How many lines of one kind a row lists before it says how many more there are.
EVIDENCE_LIMIT: Final = 10

#: The longest an error's line is quoted at.
_LINE_LIMIT: Final = 300

#: What stands where an error's message would be while messages are withheld.
WITHHELD: Final = (
    "(message withheld: it can quote text from a session; rerun with --quote-errors to see it)"
)

#: The shipped packages, whose loggers print error messages of their own.
_LIBRARY_LOGGERS: Final = ("atif_cli", "atif_converter", "atif_corpus", "atif_duck")

_withheld: ContextVar[bool] = ContextVar("atif_conformance_errors_withheld", default=False)


def errors_withheld() -> bool:
    """Whether error messages are being left out of evidence right now."""
    return _withheld.get()


@contextlib.contextmanager
def session_errors_withheld(active: bool) -> Generator[None]:  # noqa: FBT001 - the one argument
    """Leave error messages out of evidence and off stderr meanwhile, when ``active``."""
    if not active:
        yield
        return
    token = _withheld.set(True)
    for name in _LIBRARY_LOGGERS:
        logger.disable(name)
    try:
        yield
    finally:
        for name in _LIBRARY_LOGGERS:
            logger.enable(name)
        _withheld.reset(token)


def first_line(text: str) -> str:
    """The first non-empty line of ``text``, bounded: what an error says before its detail."""
    for line in text.strip().splitlines():
        if line.strip():
            return line.strip()[:_LINE_LIMIT]
    return ""


def quoted(text: str) -> str:
    """An error message as evidence: its first line, or a note that it is withheld."""
    return WITHHELD if errors_withheld() else first_line(text)


def raised(exc: BaseException) -> str:
    """An exception as evidence: its type, and the first line of its message unless withheld."""
    return f"{type(exc).__name__}: {quoted(str(exc))}"


def clipped(lines: list[str]) -> tuple[str, ...]:
    """``lines``, cut at :data:`EVIDENCE_LIMIT` with a count of what was left out."""
    if len(lines) <= EVIDENCE_LIMIT:
        return tuple(lines)
    return (*lines[:EVIDENCE_LIMIT], f"and {len(lines) - EVIDENCE_LIMIT} more")


__all__ = [
    "EVIDENCE_LIMIT",
    "WITHHELD",
    "clipped",
    "errors_withheld",
    "first_line",
    "quoted",
    "raised",
    "session_errors_withheld",
]

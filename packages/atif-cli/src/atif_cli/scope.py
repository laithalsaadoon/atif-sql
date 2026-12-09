# SPDX-License-Identifier: Apache-2.0

"""The scope flags the retrieval commands share: a time window and a session-kind filter.

``sessions``, ``find`` and ``search`` each take ``--since``, ``--until`` and
``--kind``. They are parsed here once, so a value one command accepts means
the same thing to the other two:

* ``--since`` / ``--until`` name instants. ``--since`` is inclusive and
  ``--until`` exclusive, so two calls whose windows meet never return the
  same row twice. A value is a span back from now (``90m``, ``12h``, ``30d``,
  ``2w``), an ISO 8601 date or timestamp (UTC unless it carries an offset; a
  bare date is its midnight), or ``all`` for no bound.
* ``--kind`` names session kinds, the values of ``session_outcomes.kind``:
  one, several separated by commas, or ``all``.

Which kinds a command reads when ``--kind`` is absent is the command's own
rule, passed to :func:`kind_scope`. ``find`` and ``sessions`` leave out the
automated audits (:data:`atif_duck.domain.authorship.AUDIT_KINDS`); ``search``
ranks every kind.

Lean at import: the stdlib only. The kind names load from atif-duck's pure
domain module inside the functions that need them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

#: ``--since`` / ``--until`` value for no bound, and ``--kind`` value for every kind.
ALL = "all"

#: A span back from now: a count and a unit.
_SPAN_RE = re.compile(r"(\d+)\s*(m|h|d|w)")
_SPAN_UNITS = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}

#: The most of a rejected value an out-of-range message repeats.
_ECHO_CHARS = 40


class ScopeError(ValueError):
    """A scope flag value a command can't use; the message names the flag and says why."""


def utc_now() -> datetime:
    """The wall clock a span such as ``30d`` counts back from."""
    return datetime.now(tz=UTC)


def _outside_calendar(flag: str, value: str) -> ScopeError:
    """The refusal for a value that reads but names an instant ``datetime`` can't hold."""
    shown = value if len(value) <= _ECHO_CHARS else f"{value[:_ECHO_CHARS]}..."
    return ScopeError(f"{flag} names an instant outside the years 1 to 9999; got {shown!r}")


def parse_when(flag: str, value: str | None, *, now: datetime) -> datetime | None:
    """A ``--since`` / ``--until`` value as a naive UTC instant, the form the views' timestamps have.

    ``None`` when the flag is absent or says ``all``. Raises
    :class:`ScopeError` naming ``flag`` for anything else it can't read, and
    for a value that reads but names an instant ``datetime`` can't hold: a
    span longer than the calendar, or an offset timestamp whose UTC instant
    falls before year 1 or after year 9999.
    """
    if value is None:
        return None
    text = value.strip()
    if text.lower() == ALL:
        return None
    span = _SPAN_RE.fullmatch(text.lower())
    if span is not None:
        try:
            # int() refuses a digit run past the interpreter's limit with ValueError.
            moment = now - timedelta(**{_SPAN_UNITS[span.group(2)]: int(span.group(1))})
        except (OverflowError, ValueError):
            raise _outside_calendar(flag, value) from None
    else:
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            problem = (
                f"{flag} takes a span back from now (90m, 12h, 30d, 2w), an ISO 8601 date or "
                f"timestamp (2026-11-30, 2026-11-30T14:00:00Z), or {ALL}; got {value!r}"
            )
            raise ScopeError(problem) from None
    if moment.tzinfo is not None:
        try:
            moment = moment.astimezone(UTC)
        except OverflowError:
            raise _outside_calendar(flag, value) from None
    return moment.replace(tzinfo=None)


def parse_window(
    since: str | None, until: str | None, *, now: datetime
) -> tuple[datetime | None, datetime | None]:
    """``--since`` and ``--until`` together; an ``--until`` at or before ``--since`` is refused."""
    since_at = parse_when("--since", since, now=now)
    until_at = parse_when("--until", until, now=now)
    if since_at is not None and until_at is not None and until_at <= since_at:
        problem = f"--until ({until}) is not after --since ({since})"
        raise ScopeError(problem)
    return since_at, until_at


@dataclass(frozen=True, slots=True)
class KindScope:
    """Which session kinds a command reads.

    ``only`` is the kinds ``--kind`` named, or ``None`` when it named none.
    ``excluded`` is the kinds the command's default rule leaves out, empty
    once ``--kind`` is given. A session with no kind (no main-chain step) is
    never one of ``excluded``, so a default rule keeps it.
    """

    only: tuple[str, ...] | None = None
    excluded: tuple[str, ...] = ()

    @property
    def filters(self) -> bool:
        """Whether any session is left out."""
        return self.only is not None or bool(self.excluded)


def kind_scope(value: str | None, *, default_excluded: tuple[str, ...] = ()) -> KindScope:
    """A ``--kind`` value as a :class:`KindScope`.

    Absent: the command's default rule, ``default_excluded``. ``all``: every
    kind. Otherwise the kinds named, in the catalog's order, each once.
    Raises :class:`ScopeError` naming the accepted values.
    """
    from atif_duck.domain.authorship import SESSION_KINDS

    if value is None:
        return KindScope(excluded=default_excluded)
    chosen = {part.strip() for part in value.split(",") if part.strip()}
    if chosen == {ALL}:
        return KindScope()
    unknown = sorted(chosen - set(SESSION_KINDS))
    if unknown or not chosen:
        problem = (
            f"--kind takes one or more of {', '.join(SESSION_KINDS)}, separated by commas, "
            f"or {ALL} (got {value!r})"
        )
        raise ScopeError(problem)
    return KindScope(only=tuple(kind for kind in SESSION_KINDS if kind in chosen))


__all__ = [
    "ALL",
    "KindScope",
    "ScopeError",
    "kind_scope",
    "parse_when",
    "parse_window",
    "utc_now",
]

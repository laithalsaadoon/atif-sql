# SPDX-License-Identifier: Apache-2.0

"""Agent-friendly output formatting for the atif-sql CLI.

One rule holds across every command: output goes through :func:`emit_rows`
(tabular) or :func:`emit_json` (structured), ``--format auto`` resolves to a
human table on a TTY and machine-readable JSON on a pipe, and classified
errors land on stderr as one readable line (TTY) or a JSON envelope (pipe)
with a stable exit code. A command that writes to stdout directly breaks the
pipe contract an agent depends on.

No dataframe library. The tabular surface is ``(columns, rows)`` straight off
the DuckDB cursor, so the table renderer is a small width-aligned formatter
and JSON/CSV go through the stdlib. That is what keeps this module importable
on the lean path — no duckdb, no dataframe stack — which the
fresh-interpreter lean-import test pins.

Unbounded results go through :func:`emit_cursor`, which walks the cursor in
``fetchmany`` batches and writes each batch straight to stdout, so the
client holds one batch of Python tuples instead of every row. DuckDB's
``memory_limit`` does not bound that client-side copy at all — it caps the
engine's own heap.

What streaming buys is measured, and it is narrower than "less memory
always". It wins when a large result comes off a cheap scan: 3,000,000 rows
out of ``range()`` peak near 18 MB of RSS above baseline streamed, against
roughly 540 MB under ``fetchall``. It does NOT win on a JSON-parsing view.
``SELECT * FROM steps`` over a corpus of ordinary size parses every stored
document, holds the view's scan resident for the whole write, and paired
runs put streaming and ``fetchall`` in one overlapping band with no
consistent ordering between them. Streaming is the default because it is
the mode whose client-side cost stays flat as a result grows, not because
it lowers the peak on every query.

Caps are the other bound, and they are opt-in: an :class:`OutputCaps` handed
to an emitter stops the read after ``max_rows`` rows and clips each cell past
``max_cell_chars`` characters in the middle (:func:`clip_cell`). One rule
covers every format: output that was cut never has the shape of complete
output. The table and CSV end with a ``truncated:`` notice line, and
``--format json`` writes the :data:`OutputFormat.JSON_ENVELOPE` object in
place of the bare array, so a bare array is always the whole result. With no
cap in force, or a cap nothing reached, each format writes its plain form
byte for byte.
"""

from __future__ import annotations

import csv
import json
import sys
import unicodedata
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence

    from atif_cli.errors import ClassifiedError

#: Cell truncation width, TABLE format ONLY. JSON and CSV emit the full value
#: unless the caller set ``max_cell_chars``: this width is a terminal-legibility
#: device nobody asked for, and silently shortening a value on a
#: machine-readable path would corrupt the data an agent reads back. A caller's
#: cap is different on both counts: it is requested, and the output reports it.
_TABLE_CELL_MAX = 120

#: Smallest ``max_cell_chars`` accepted. A clipped cell is head + marker +
#: tail, and the marker (:func:`clip_middle`) runs to about 30 characters, so
#: a smaller cap could not hold the marker and any of the cell's own text.
MIN_CELL_CHARS = 40

#: Characters of the clip marker other than the count's digits.
_CLIP_MARKER_FIXED = len("...[ chars clipped]...")

_ZERO_WIDTH_JOINER = "\u200d"

#: Unicode general categories of combining marks, which render as part of the
#: character before them. Variation selectors are in ``Mn``.
_MARK_CATEGORIES = frozenset({"Mn", "Mc", "Me"})

#: Rows per ``fetchmany`` in :func:`emit_cursor`. Big enough that the
#: per-batch overhead is noise and the table renderer measures its column
#: widths over a representative sample; small enough that peak resident rows
#: stay bounded regardless of result size.
_STREAM_BATCH_ROWS = 10_000


class OutputFormat(StrEnum):
    """Supported output formats.

    ``AUTO`` resolves to ``TABLE`` when stdout is a TTY and ``JSON``
    otherwise. A string Enum is what lets cyclopts parse ``--format json``
    with no custom converter. The contract names ``auto|json|csv``; ``table``
    is what ``auto`` resolves to on a TTY, and it is accepted explicitly so a
    caller can force the human grid onto a pipe. ``json-envelope`` is never
    what ``auto`` resolves to: it is the one-shape form for a parser that
    wants the cap report as fields whether or not anything was cut.
    """

    AUTO = "auto"
    TABLE = "table"
    JSON = "json"
    JSON_ENVELOPE = "json-envelope"
    CSV = "csv"


def resolve_format(fmt: OutputFormat | str) -> OutputFormat:
    """Resolve ``AUTO`` against the current stdout; no-op for explicit formats."""
    # `OutputFormat` is a `StrEnum`, so a member IS a str and the constructor is
    # the identity on one — no branch is needed to accept either input shape.
    resolved = OutputFormat(fmt)
    if resolved is not OutputFormat.AUTO:
        return resolved
    return OutputFormat.TABLE if sys.stdout.isatty() else OutputFormat.JSON


@dataclass(frozen=True, slots=True)
class OutputCaps:
    """How much of a tabular result an emitter may write. ``None`` is no cap.

    ``max_rows`` bounds the rows written (and the rows read: one past the cap,
    to learn whether more exist). ``max_cell_chars`` bounds each cell, in
    characters, by :func:`clip_cell`.
    """

    max_rows: int | None = None
    max_cell_chars: int | None = None

    def __post_init__(self) -> None:
        """Refuse a cap no result could be written under."""
        if self.max_rows is not None and self.max_rows < 1:
            problem = "max_rows must be a positive integer, or 0 for no cap"
            raise ValueError(problem)
        if self.max_cell_chars is not None and self.max_cell_chars < MIN_CELL_CHARS:
            problem = f"max_cell_chars must be at least {MIN_CELL_CHARS}, or 0 for no cap"
            raise ValueError(problem)

    @classmethod
    def from_limits(cls, max_rows: int | None, max_cell_chars: int | None) -> OutputCaps:
        """Build caps from a flag or setting pair, where ``0`` and ``None`` both mean no cap.

        ``0`` is how a caller lifts a default it inherited. Raises
        ``ValueError`` on a negative limit or a cell cap below
        :data:`MIN_CELL_CHARS`.
        """
        return cls(max_rows=max_rows or None, max_cell_chars=max_cell_chars or None)

    @property
    def in_force(self) -> bool:
        """Whether either cap is set."""
        return self.max_rows is not None or self.max_cell_chars is not None


#: No cap on rows or cells: what every emitter runs under by default.
NO_CAPS = OutputCaps()


@dataclass(slots=True)
class _CapTally:
    """What the caps cut from one result, filled in as its rows are read."""

    more_rows: bool = False
    clipped_cells: int = 0

    @property
    def cut(self) -> bool:
        return self.more_rows or self.clipped_cells > 0


def _joins_previous(char: str) -> bool:
    """Whether ``char`` renders as part of the character before it."""
    return (
        char == _ZERO_WIDTH_JOINER
        or unicodedata.category(char) in _MARK_CATEGORIES
        # Emoji skin-tone modifiers.
        or "\U0001f3fb" <= char <= "\U0001f3ff"
    )


def _splits_a_character(text: str, index: int) -> bool:
    """Whether cutting ``text`` before ``index`` would separate one rendered character."""
    return _joins_previous(text[index]) or text[index - 1] == _ZERO_WIDTH_JOINER


def clip_middle(text: str, max_chars: int) -> tuple[str, int]:
    """Clip ``text`` to at most ``max_chars`` characters by removing its middle.

    Returns ``(clipped, omitted)``. Text within the cap comes back unchanged
    with ``omitted == 0``. Longer text keeps its start and its end around a
    marker, ``...[N chars clipped]...``, where ``N`` is ``omitted``, the
    number of characters left out. The middle goes because both ends carry
    signal: the start of a tool result says what ran, and the end says how it
    finished. The marker counts toward ``max_chars``, so the result is never
    longer than the cap or than ``text``.

    A character here is a Unicode code point, the unit ``len`` and DuckDB's
    ``length`` both count, so multi-byte text is never cut inside an encoded
    character. Each cut also moves outward past any combining mark, variation
    selector, emoji modifier or zero-width joiner, so an accent or a joined
    emoji stays with its base and the kept text can fall a little short of
    the cap. Full grapheme segmentation (flag pairs, Hangul jamo) is not
    attempted.

    Raises ``ValueError`` when ``max_chars`` is below :data:`MIN_CELL_CHARS`.
    """
    if max_chars < MIN_CELL_CHARS:
        problem = f"max_chars must be at least {MIN_CELL_CHARS}"
        raise ValueError(problem)
    length = len(text)
    if length <= max_chars:
        return text, 0
    # Budget the marker by the digits of the whole length: the omitted count
    # can't have more, and it isn't known until both cuts have settled.
    keep = max(max_chars - _CLIP_MARKER_FIXED - len(str(length)), 0)
    head_end = (keep + 1) // 2
    tail_start = length - keep // 2
    while head_end > 0 and _splits_a_character(text, head_end):
        head_end -= 1
    while tail_start < length and _splits_a_character(text, tail_start):
        tail_start += 1
    omitted = tail_start - head_end
    return f"{text[:head_end]}...[{omitted} chars clipped]...{text[tail_start:]}", omitted


def clip_cell(value: Any, max_chars: int) -> tuple[Any, int]:
    """Clip one result cell to at most ``max_chars`` characters.

    Returns ``(value, omitted)``. ``omitted`` is ``0`` and ``value`` is the
    object passed in when it fits; otherwise ``value`` is a ``str`` clipped by
    :func:`clip_middle` and ``omitted`` is the number of characters left out.

    NULL and numbers are never clipped. A string is measured as it is. A
    nested value (list, struct, map) is measured as its JSON text and, when
    that is too long, replaced by the clipped text, so a clipped cell is
    always a string. A nested value JSON can't write (a map keyed by dates:
    a JSON object's keys are strings and numbers) is measured as
    ``str(value)``, the text CSV and the table print for it. Anything else
    (a timestamp, a blob, a decimal) is measured as ``str(value)``, the text
    the JSON writer emits for it.
    """
    if value is None or isinstance(value, (bool, int, float)):
        return value, 0
    if isinstance(value, str):
        text = value
    elif isinstance(value, (list, tuple, dict)):
        try:
            text = json.dumps(value, default=str, ensure_ascii=False)
        except TypeError:
            text = str(value)
    else:
        text = str(value)
    if len(text) <= max_chars:
        return value, 0
    return clip_middle(text, max_chars)


def _cap_notice(caps: OutputCaps, tally: _CapTally) -> str:
    """The one-line report the table and CSV end with when a cap cut something."""
    return (
        f"truncated: more_rows={'true' if tally.more_rows else 'false'} "
        f"clipped_cells={tally.clipped_cells} "
        f"max_rows={caps.max_rows or 'none'} "
        f"max_cell_chars={caps.max_cell_chars or 'none'}"
    )


def _capped(
    batches: Iterable[Sequence[Sequence[Any]]],
    caps: OutputCaps,
    tally: _CapTally,
) -> Iterator[Sequence[Sequence[Any]]]:
    """Apply ``caps`` to a batch stream, recording in ``tally`` what was cut.

    Stops pulling batches at the first row past ``max_rows``. A row past the
    cap is neither clipped nor counted.
    """
    remaining = caps.max_rows
    for batch in batches:
        kept = batch
        if remaining is not None:
            if len(batch) > remaining:
                tally.more_rows = True
                kept = batch[:remaining]
            remaining -= len(kept)
        if caps.max_cell_chars is not None:
            clipped_rows: list[Sequence[Any]] = []
            for row in kept:
                cells = [clip_cell(value, caps.max_cell_chars) for value in row]
                tally.clipped_cells += sum(1 for _, omitted in cells if omitted)
                clipped_rows.append([value for value, _ in cells])
            kept = clipped_rows
        if kept:
            yield kept
        if tally.more_rows:
            return


def _cell(value: Any) -> str:
    """Render one table cell: NULL marker, truncated, newline-flattened."""
    if value is None:
        return "∅"
    text = str(value).replace("\n", "\\n")
    if len(text) > _TABLE_CELL_MAX:
        return text[: _TABLE_CELL_MAX - 1] + "…"
    return text


def json_object_keys(columns: Sequence[str]) -> list[str]:
    """Column names made unique, so a JSON row object keeps every column.

    A JSON row object is keyed by column name, and SQL column names are not
    unique: any un-aliased self-join
    (``SELECT s.session_id, m.session_id FROM sessions s JOIN messages m
    USING (session_id)``) returns two columns with one name. Keying a dict
    by them keeps only the LAST value and returns fewer columns than were
    asked for, with no error. Repeats get a ``_<n>`` suffix instead, counting
    from 1 in column order and skipping suffixes already taken by an
    explicit alias, so the mapping is a pure function of ``columns``.
    """
    taken = set(columns)
    seen: set[str] = set()
    keys: list[str] = []
    for column in columns:
        if column not in seen:
            seen.add(column)
            keys.append(column)
            continue
        suffix = 1
        while f"{column}_{suffix}" in taken or f"{column}_{suffix}" in seen:
            suffix += 1
        key = f"{column}_{suffix}"
        seen.add(key)
        keys.append(key)
    return keys


def _batched(rows: Sequence[Sequence[Any]], size: int) -> Iterator[Sequence[Sequence[Any]]]:
    """Slice an in-memory row sequence into batches of at most ``size``."""
    for start in range(0, len(rows), size):
        yield rows[start : start + size]


def emit_rows(
    columns: Sequence[str],
    rows: Sequence[Sequence[Any]],
    fmt: OutputFormat | str = OutputFormat.AUTO,
    caps: OutputCaps = NO_CAPS,
) -> None:
    """Write an in-memory query result to stdout in the requested format.

    Parameters
    ----------
    columns
        Column names, from ``cursor.description``.
    rows
        Row tuples, from ``cursor.fetchall()``.
    fmt
        One of :class:`OutputFormat`; ``AUTO`` resolves per
        :func:`resolve_format`.
    caps
        Row and cell caps; see :func:`emit_row_batches` for what each format
        writes when one cuts something.

    JSON emits an ARRAY OF ROW OBJECTS, not a columns/rows pair: an agent
    parsing the result should not have to zip two lists to read a field. CSV
    emits a header + rows; TABLE a width-aligned plain-text grid with a
    trailing row count. Results whose size is not known to be small belong in
    :func:`emit_cursor`.
    """
    emit_row_batches(columns, _batched(rows, _STREAM_BATCH_ROWS), fmt, caps)


def emit_cursor(
    cursor: Any,
    fmt: OutputFormat | str = OutputFormat.AUTO,
    caps: OutputCaps = NO_CAPS,
) -> None:
    """Write a DuckDB cursor's result to stdout without materializing it.

    Reads ``cursor.description`` for the column names, then drains
    ``cursor.fetchmany`` in :data:`_STREAM_BATCH_ROWS` batches through
    :func:`emit_row_batches`. Duck-typed on purpose: this module stays off
    the ``import duckdb`` path.

    Output is written as batches arrive, so a driver error raised partway
    through the scan surfaces AFTER some rows are already on stdout.

    Under a row cap the cursor is read ``max_rows + 1`` rows and no further:
    the extra row is what says more exist, and the rest of the scan never
    reaches the client.
    """
    columns = [d[0] for d in cursor.description or ()]

    def batches() -> Iterator[Sequence[Sequence[Any]]]:
        budget = None if caps.max_rows is None else caps.max_rows + 1
        while budget is None or budget > 0:
            size = _STREAM_BATCH_ROWS if budget is None else min(_STREAM_BATCH_ROWS, budget)
            batch = cursor.fetchmany(size)
            if not batch:
                return
            if budget is not None:
                budget -= len(batch)
            yield batch

    emit_row_batches(columns, batches(), fmt, caps)


def emit_row_batches(
    columns: Sequence[str],
    batches: Iterable[Sequence[Sequence[Any]]],
    fmt: OutputFormat | str = OutputFormat.AUTO,
    caps: OutputCaps = NO_CAPS,
) -> None:
    """Write successive row batches to stdout in the requested format.

    Each batch is serialized and written before the next is pulled, so peak
    memory is one batch rather than the whole result. The JSON array
    brackets and commas, the CSV header, and the TABLE header/rule/row-count
    are emitted around the stream.

    With ``caps`` in force, rows past ``max_rows`` are not written and cells
    past ``max_cell_chars`` are clipped, and a result that lost anything says
    so on stdout in a form a reader of the complete shape cannot take for it:

    * TABLE and CSV still stream, and end with one ``truncated:`` line
      (prefixed ``# `` in CSV) naming what was cut and the caps in force.
    * JSON writes the envelope object in place of the bare array. Which of
      the two to open with is only known once the last row is read, so under
      caps the JSON formats hold the capped result until then: at most
      ``max_rows`` rows, or every clipped row when only a cell cap is set.
    * JSON_ENVELOPE always writes the envelope, cut or not.

    A result the caps did not touch is written exactly as it is without them.
    """
    resolved = resolve_format(fmt)
    tally = _CapTally()
    if caps.in_force:
        batches = _capped(batches, caps, tally)
    if resolved in (OutputFormat.JSON, OutputFormat.JSON_ENVELOPE):
        if caps.in_force:
            # Drain first: the tally is final only after the last row.
            batches = [[row for batch in batches for row in batch]]
        if resolved is OutputFormat.JSON_ENVELOPE or tally.cut:
            _write_json_envelope(columns, batches, caps, tally)
        else:
            _write_json_stream(columns, batches)
        return
    if resolved is OutputFormat.CSV:
        writer = csv.writer(sys.stdout)
        writer.writerow(columns)
        for batch in batches:
            writer.writerows(batch)
        if tally.cut:
            writer.writerow([f"# {_cap_notice(caps, tally)}"])
        return
    _write_table_stream(columns, batches)
    if tally.cut:
        sys.stdout.write(_cap_notice(caps, tally) + "\n")


def _write_json_array(
    keys: Sequence[str],
    batches: Iterable[Sequence[Sequence[Any]]],
) -> None:
    """Emit a JSON array of row objects, one batch of elements at a time."""
    sys.stdout.write("[")
    first = True
    for batch in batches:
        for row in batch:
            if not first:
                sys.stdout.write(", ")
            first = False
            sys.stdout.write(json.dumps(dict(zip(keys, row, strict=True)), default=str))
    sys.stdout.write("]")


def _write_json_stream(
    columns: Sequence[str],
    batches: Iterable[Sequence[Sequence[Any]]],
) -> None:
    """Emit the bare JSON array of row objects ``--format json`` promises."""
    _write_json_array(json_object_keys(columns), batches)
    sys.stdout.write("\n")


def _write_json_envelope(
    columns: Sequence[str],
    batches: Iterable[Sequence[Sequence[Any]]],
    caps: OutputCaps,
    tally: _CapTally,
) -> None:
    """Emit one JSON object: the cap report, the column names, then the rows.

    ``rows`` is the array ``--format json`` writes, and ``columns`` holds its
    object keys in order (so an empty result still names them). The report
    comes first so a reader that sees only the start of the output still
    learns the result was cut. That requires ``tally`` to be final before the
    first row is written: the caller drains a capped stream first, and an
    uncapped stream cannot cut anything.
    """
    keys = json_object_keys(columns)
    report = {
        "truncated": tally.cut,
        "more_rows": tally.more_rows,
        "clipped_cells": tally.clipped_cells,
        "max_rows": caps.max_rows,
        "max_cell_chars": caps.max_cell_chars,
        "columns": keys,
    }
    sys.stdout.write(json.dumps(report)[:-1] + ', "rows": ')
    _write_json_array(keys, batches)
    sys.stdout.write("}\n")


def _write_table_stream(
    columns: Sequence[str],
    batches: Iterable[Sequence[Sequence[Any]]],
) -> None:
    """Emit a width-aligned plain-text grid, sizing columns off the first batch.

    Column widths are fixed by the header plus the first batch, which is the
    widest window available without holding the whole result. A later batch
    with a wider cell overflows its column rather than being truncated —
    misalignment is preferable to hiding a value.
    """
    stream = iter(batches)
    head = [[_cell(v) for v in row] for row in next(stream, ())]
    widths = [
        max(len(str(col)), *(len(r[i]) for r in head)) if head else len(str(col))
        for i, col in enumerate(columns)
    ]

    def line(cells: Sequence[str]) -> str:
        return " | ".join(cell.ljust(w) for cell, w in zip(cells, widths, strict=True))

    sys.stdout.write(line([str(col) for col in columns]) + "\n")
    sys.stdout.write("-+-".join("-" * w for w in widths) + "\n")
    total = 0
    for row in head:
        sys.stdout.write(line(row) + "\n")
        total += 1
    for batch in stream:
        for raw_row in batch:
            sys.stdout.write(line([_cell(v) for v in raw_row]) + "\n")
            total += 1
    sys.stdout.write(f"({total} row{'s' if total != 1 else ''})\n")


def emit_json(payload: Any, fmt: OutputFormat | str = OutputFormat.AUTO) -> None:
    """Write a non-tabular payload as pretty JSON (schema, status, reports).

    Every format reduces to one JSON document here, because CSV over a nested
    dict has no meaning. ``fmt`` is accepted for call-site symmetry with
    :func:`emit_rows` and is never branched on.
    Callers that want a bespoke human layout handle the TABLE branch
    themselves before calling this.
    """
    del fmt
    sys.stdout.write(json.dumps(payload, indent=2, default=str))
    sys.stdout.write("\n")


def emit_error(err: ClassifiedError, fmt: OutputFormat | str = OutputFormat.AUTO) -> None:
    """Write a classified error to stderr in the requested format.

    Agents running ``--format json`` (or piping) get the structured
    envelope; humans on a TTY get a readable line plus the hint. The caller
    exits with :attr:`ClassifiedError.exit_code`.
    """
    resolved = resolve_format(fmt)
    if resolved is OutputFormat.TABLE:
        sys.stderr.write(f"[{err.kind}] {err.message}\n")
        if err.hint:
            sys.stderr.write(f"hint: {err.hint}\n")
    else:
        sys.stderr.write(json.dumps(err.to_payload(), default=str))
        sys.stderr.write("\n")


__all__ = [
    "MIN_CELL_CHARS",
    "NO_CAPS",
    "OutputCaps",
    "OutputFormat",
    "clip_cell",
    "clip_middle",
    "emit_cursor",
    "emit_error",
    "emit_json",
    "emit_row_batches",
    "emit_rows",
    "json_object_keys",
    "resolve_format",
]

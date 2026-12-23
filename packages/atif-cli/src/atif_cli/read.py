# SPDX-License-Identifier: Apache-2.0

"""``atif-sql read``: one session's steps, verbatim, in one call.

A search hit or an analytics row names a step; this command shows what
happened around it. Most steps hold no message text because the step is a
tool call, so a readable window is ``steps`` joined to ``tool_calls`` and
``tool_results``. That join is atif-duck's ``transcript`` table macro, and
this module adds what a reader in a terminal or an agent's context needs on
top of it: a session named by a unique prefix, a window named by range,
anchor step or uuid, and output caps that always say what they cut.

Step references
---------------
``atif://<corpus>/<session>#<from>-<to>`` names a passage: the corpus (the
corpus directory's name, which is what ``sessions.corpus`` holds,
percent-encoded), the session id, and an inclusive step range. ``#<step>``
is one step and no fragment is the whole session. ``read`` accepts one in
place of a session id and prints the reference of the window it returned,
and ``search`` prints one per hit, so a note can cite a passage and a later
call can reopen it.

Caps
----
A window is at most :data:`DEFAULT_MAX_STEPS` steps and
:data:`DEFAULT_MAX_CHARS` characters of transcript text (messages, tool
arguments, tool results; the text format's labels aren't counted). The
character budget is shared: a step under its share keeps all of its text and
what it didn't use goes to the longer steps, and no step is cut below
:data:`MIN_STEP_CHARS` (so a window of many long steps can exceed the budget
by that floor). A text over its share is cut by
:func:`atif_cli.output.clip_middle`, the cut every command makes: it keeps
its opening and its ending around ``...[N chars clipped]...``, and the
marker counts toward the share. That helper cuts no text below
:data:`~atif_cli.output.MIN_CELL_CHARS` characters, so a step made of many
long texts can run over its share by that much a text. The payload reports
every cut: ``truncated``, each step's ``truncated`` and full ``chars``,
``more_before`` / ``more_after`` and the flags that continue.

Repeated results
----------------
Claude Code records a Bash result twice: as the result the model saw and as
a structured copy with the command's ``stdout``. A session stored as an ATIF
v2 document holds the result alone. A session an earlier version stored as an
ATIF v1 trajectory holds both in the one stored text, the result first and
the copy after it as a ``[stdout]`` block, so a reader of that text meets the
output twice. The text format prints it once
(:func:`collapse_stdout_repeat`) and counts only what it prints against the
character budget. JSON carries the stored text unchanged and marks the
result ``stdout_repeat``.

The pure parts (references, the budget, rendering) import nothing heavy, so
registering the command keeps ``atif_cli.app`` on its lean import path;
DuckDB loads inside the command body.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from enum import StrEnum

# cyclopts resolves the command's annotations when it runs, so ``Path`` has to
# be importable here and not only while type checking.
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, NoReturn
from urllib.parse import quote, unquote

import cyclopts

from atif_cli.errors import EXIT_CODES, ClassifiedError
from atif_cli.output import MIN_CELL_CHARS, OutputFormat, clip_middle, emit_error, emit_json

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

#: The most steps one call returns unless ``--max-steps`` says otherwise.
DEFAULT_MAX_STEPS = 60

#: The transcript characters one call returns unless ``--max-chars`` or
#: ``--full`` says otherwise.
DEFAULT_MAX_CHARS = 32_000

#: The characters a step keeps however tight the budget is.
MIN_STEP_CHARS = 256

#: Steps shown on each side of ``--around`` / ``--uuid`` by default.
DEFAULT_CONTEXT = 5

#: How many candidate ids an ambiguous-prefix error lists.
_AMBIGUOUS_LISTED = 5

REF_SCHEME = "atif://"

_REF_RE = re.compile(
    r"atif://(?P<corpus>[^/#\s]+)/(?P<session>[A-Za-z0-9][A-Za-z0-9._-]*)"
    r"(?:#(?P<lo>\d+)(?:-(?P<hi>\d+))?)?"
)

#: What opens a step in the text format, and what a body's own copy of it
#: becomes, so a transcript pasted into a step can't pass for a step header.
_STEP_HEADER = "[step "
_STEP_HEADER_ESCAPE = "(step "
_STEP_HEADER_RE = re.compile(r"\[step ", re.IGNORECASE)


#: What the Claude Code converter writes between a tool result and the
#: ``[stdout]`` block it renders from the structured copy of the same result.
_STDOUT_BLOCK = "\n\n[stdout]\n"

#: Where the text of a ``[stdout]`` block can end: before the next block the
#: converter renders from the same structured copy, before the line it adds
#: to a failed result, or at the end of the stored text.
_STDOUT_END_RE = re.compile(
    r"\n\[(?:stderr\]\n|exit_code\] |interrupted\] |is_image\] |metadata\] )"
    r"|\n\n\[error\] tool reported failure\Z"
    r"|\Z"
)


class ReadFormat(StrEnum):
    """``read``'s output formats: ``auto`` is ``text`` on a TTY and ``json`` on a pipe."""

    AUTO = "auto"
    JSON = "json"
    TEXT = "text"


# ---------------------------------------------------------------------------
# Step references
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StepRef:
    """A parsed step reference; ``from_step`` and ``to_step`` are ``None`` without a fragment."""

    corpus: str
    session: str
    from_step: int | None = None
    to_step: int | None = None


def format_ref(corpus: str, session_id: str, from_step: int | None, to_step: int | None) -> str:
    """The reference for steps ``from_step`` to ``to_step`` of a session (no fragment when ``None``)."""
    base = f"{REF_SCHEME}{quote(corpus, safe='')}/{session_id}"
    if from_step is None or to_step is None:
        return base
    return f"{base}#{from_step}-{to_step}"


def is_ref(text: str) -> bool:
    """Whether ``text`` claims to be a step reference (it may still be malformed)."""
    return text.startswith(REF_SCHEME)


def parse_ref(text: str) -> StepRef:
    """Parse a step reference; raises ``ValueError`` saying what is wrong with it."""
    match = _REF_RE.fullmatch(text)
    if match is None:
        problem = (
            f"not a step reference: {text!r} (expected "
            "atif://<corpus>/<session>#<from>-<to>, where the fragment may be one step or absent)"
        )
        raise ValueError(problem)
    lo = match.group("lo")
    hi = match.group("hi")
    from_step = None if lo is None else int(lo)
    to_step = from_step if hi is None else int(hi)
    if from_step is not None and to_step is not None and to_step < from_step:
        problem = f"the reference's range ends before it starts: {text!r}"
        raise ValueError(problem)
    return StepRef(
        corpus=unquote(match.group("corpus")),
        session=match.group("session"),
        from_step=from_step,
        to_step=to_step,
    )


def format_ts(ts: datetime | None) -> str | None:
    """A step timestamp as ``2026-08-20T10:00:00.000Z`` (the views' TIMESTAMP is naive UTC)."""
    if ts is None:
        return None
    if ts.tzinfo is not None:
        from datetime import UTC

        ts = ts.astimezone(UTC).replace(tzinfo=None)
    micros = ts.microsecond
    fraction = f"{micros // 1000:03d}" if micros % 1000 == 0 else f"{micros:06d}"
    return f"{ts:%Y-%m-%dT%H:%M:%S}.{fraction}Z"


# ---------------------------------------------------------------------------
# The window: which steps one call returns
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Window:
    """The inclusive step range one call returns, already clamped to the session and the cap."""

    from_step: int
    to_step: int
    more_before: bool
    more_after: bool

    @property
    def empty(self) -> bool:
        """True when the requested range holds no step of the session."""
        return self.to_step < self.from_step


def plan_window(
    *,
    first: int,
    last: int,
    from_step: int | None,
    to_step: int | None,
    anchor: int | None,
    context: int,
    max_steps: int,
) -> Window:
    """Clamp a requested range to the session's steps ``first``..``last`` and to ``max_steps``.

    With an ``anchor`` the window is ``context`` steps on each side of it,
    and a cap smaller than that shrinks both sides so the anchor stays in.
    A range given by its end alone keeps the LAST ``max_steps`` steps before
    it (reading backwards from a known step); every other range keeps the
    first ``max_steps``.
    """
    if anchor is not None:
        side = min(context, (max_steps - 1) // 2)
        lo, hi = anchor - side, anchor + side
    else:
        lo = first if from_step is None else from_step
        hi = last if to_step is None else to_step
    lo, hi = max(lo, first), min(hi, last)
    if hi - lo + 1 > max_steps:
        if from_step is None and to_step is not None and anchor is None:
            lo = hi - max_steps + 1
        else:
            hi = lo + max_steps - 1
    return Window(from_step=lo, to_step=hi, more_before=lo > first, more_after=hi < last)


# ---------------------------------------------------------------------------
# The character budget
# ---------------------------------------------------------------------------


def share_budget(sizes: Sequence[int], budget: int, floor: int = 0) -> list[int]:
    """How many characters each of ``sizes`` keeps when together they may keep ``budget``.

    Everything is kept when it fits. Otherwise the budget is shared evenly,
    except that an item smaller than its share keeps all of itself and
    leaves the rest to the larger ones; every larger item is cut to one
    common length. ``floor`` is the least any item is cut to, which wins
    over the budget.
    """
    if sum(sizes) <= budget:
        return list(sizes)
    remaining = max(budget, 0)
    level = 0
    for position, size in enumerate(sorted(sizes)):
        level = remaining // (len(sizes) - position)
        if size > level:
            break
        remaining -= size
    level = max(level, floor)
    return [min(size, level) for size in sizes]


def collapse_stdout_repeat(content: str) -> str | None:
    """A stored tool result without the ``[stdout]`` block that repeats it, or ``None``.

    The stored text of a Claude Code Bash result is the result the model
    saw, a blank line, then the blocks the converter renders from Claude
    Code's structured copy of it: ``[stdout]`` first, then any of
    ``[stderr]``, ``[exit_code]``, ``[interrupted]``, ``[is_image]`` and
    ``[metadata]``, and last ``[error] tool reported failure`` for a failed
    call. The ``[stdout]`` block repeats the result when the result is the
    block's text, or starts with it and goes on from the next line (Claude
    Code appends stderr to the result it shows the model). Then the block
    is left out and everything else stays, the other blocks included. The
    converter strips the result's surrounding whitespace, so the whitespace
    the block's text opens with is no difference.

    ``None`` says the text is printed as stored: it holds no such block, or
    the block's text isn't in the result (a preview of an output too long
    to keep, an image), so each says something the other doesn't.

    The test is on the text alone, whichever tool or agent wrote it. What
    it leaves out is the block's label and text the result already opens
    with.
    """
    start = 0
    while (at := content.find(_STDOUT_BLOCK, start)) > 0:
        result = content[:at]
        block = content[at + len(_STDOUT_BLOCK) :].lstrip()
        for end in _STDOUT_END_RE.finditer(block):
            cut = end.start()
            if cut > len(result):
                break
            if (
                cut > 0
                and (cut == len(result) or result[cut] == "\n")
                and result.startswith(block[:cut])
            ):
                rest = block[cut:].lstrip("\n")
                return f"{result}\n\n{rest}" if rest else result
        # A result that quotes a block of its own: its real block starts later.
        start = at + 1
    return None


@dataclass(slots=True)
class ReadStep:
    """One step of the window, as read: its text, calls and results in order."""

    step_id: int
    ts: str | None
    source: str
    uuid: str | None
    is_sidechain: bool
    agent_id: str | None
    message: str
    #: ``(tool_use_id, name, arguments)`` with the arguments as JSON text.
    tool_calls: list[tuple[str | None, str | None, str]] = field(
        default_factory=list[tuple[str | None, str | None, str]]
    )
    #: ``(tool_use_id, content, is_error)``; ``is_error`` is ``None`` when the
    #: transcript didn't say.
    tool_results: list[tuple[str | None, str, bool | None]] = field(
        default_factory=list[tuple[str | None, str, bool | None]]
    )
    #: The positions in ``tool_results`` of the results whose stored text
    #: holds a ``[stdout]`` block that repeats the result.
    stdout_repeats: frozenset[int] = frozenset()
    #: The step's transcript characters before any cut.
    chars: int = 0
    truncated: bool = False

    def texts(self) -> list[str]:
        """Every text of the step the budget counts: message, arguments, results."""
        return [
            self.message,
            *(arguments for _, _, arguments in self.tool_calls),
            *(content for _, content, _ in self.tool_results),
        ]


def step_from_row(row: Sequence[Any], *, collapse_repeats: bool = False) -> ReadStep:
    """One ``transcript`` row (in the column order :data:`WINDOW_SQL` selects) as a :class:`ReadStep`.

    A result's content is the stored text. With ``collapse_repeats`` (the
    text format) a result that :func:`collapse_stdout_repeat` shortens holds
    the shortened text instead, and the step's ``chars`` count that. Either
    way ``stdout_repeats`` says which results those are.
    """
    step_id, ts, source, uuid, is_sidechain, agent_id, message, calls, results = row
    tool_results: list[tuple[str | None, str, bool | None]] = []
    repeats: set[int] = set()
    for position, result in enumerate(results or ()):
        content = str(result["content"] or "")
        once = collapse_stdout_repeat(content)
        if once is not None:
            repeats.add(position)
            if collapse_repeats:
                content = once
        tool_results.append((result["tool_use_id"], content, result["is_error"]))
    step = ReadStep(
        step_id=int(step_id),
        ts=format_ts(ts),
        source=str(source or "unknown"),
        uuid=None if uuid is None else str(uuid),
        is_sidechain=bool(is_sidechain),
        agent_id=None if agent_id is None else str(agent_id),
        message="" if message is None else str(message),
        tool_calls=[
            (call["tool_use_id"], call["tool_name"], str(call["tool_input"] or ""))
            for call in calls or ()
        ],
        tool_results=tool_results,
        stdout_repeats=frozenset(repeats),
    )
    step.chars = sum(len(text) for text in step.texts())
    return step


def apply_budget(steps: Sequence[ReadStep], max_chars: int | None) -> None:
    """Cut the steps' texts in place so the window fits ``max_chars`` (``None`` cuts nothing).

    The window's budget is shared across steps (:func:`share_budget`, with
    the :data:`MIN_STEP_CHARS` floor), then each step's share across its own
    texts the same way, with the floor the shared clip helper needs
    (:data:`~atif_cli.output.MIN_CELL_CHARS`), and a text over its share is
    cut in the middle by :func:`~atif_cli.output.clip_middle`.
    """
    if max_chars is None:
        return
    shares = share_budget([step.chars for step in steps], max_chars, MIN_STEP_CHARS)
    for step, share in zip(steps, shares, strict=True):
        if share >= step.chars:
            continue
        texts = step.texts()
        keeps = share_budget([len(text) for text in texts], share, MIN_CELL_CHARS)
        cut = [
            clip_middle(text, keep)[0] if len(text) > keep else text
            for text, keep in zip(texts, keeps, strict=True)
        ]
        step.message = cut[0]
        calls = len(step.tool_calls)
        step.tool_calls = [
            (call_id, name, text)
            for (call_id, name, _), text in zip(step.tool_calls, cut[1 : 1 + calls], strict=True)
        ]
        step.tool_results = [
            (call_id, text, is_error)
            for (call_id, _, is_error), text in zip(
                step.tool_results, cut[1 + calls :], strict=True
            )
        ]
        step.truncated = True


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ReadResult:
    """Everything one ``read`` call reports."""

    corpus: str
    session_id: str
    first_step: int
    last_step: int
    step_count: int
    window: Window
    steps: Sequence[ReadStep]
    max_steps: int
    max_chars: int | None

    @property
    def ref(self) -> str:
        """The reference that reopens this window (the whole session when the window is empty)."""
        if self.window.empty:
            return format_ref(self.corpus, self.session_id, None, None)
        return format_ref(self.corpus, self.session_id, self.window.from_step, self.window.to_step)

    @property
    def truncated(self) -> bool:
        """Whether any step's text was cut to fit the character budget."""
        return any(step.truncated for step in self.steps)

    @property
    def next_from(self) -> int | None:
        """The ``--from`` that continues after this window, or ``None`` at the session's end."""
        return self.window.to_step + 1 if self.window.more_after else None

    @property
    def prev_to(self) -> int | None:
        """The ``--to`` that reads the steps before this window, or ``None`` at its start."""
        return self.window.from_step - 1 if self.window.more_before else None

    def payload(self) -> dict[str, Any]:
        """The JSON document ``--format json`` prints."""
        empty = self.window.empty
        return {
            "ref": self.ref,
            "corpus": self.corpus,
            "session_id": self.session_id,
            "from": None if empty else self.window.from_step,
            "to": None if empty else self.window.to_step,
            "session": {
                "first_step": self.first_step,
                "last_step": self.last_step,
                "steps": self.step_count,
            },
            "more_before": self.window.more_before,
            "more_after": self.window.more_after,
            "prev_to": self.prev_to,
            "next_from": self.next_from,
            "truncated": self.truncated,
            "chars": sum(len(text) for step in self.steps for text in step.texts()),
            "chars_total": sum(step.chars for step in self.steps),
            "policy": {
                "max_steps": self.max_steps,
                "max_chars": self.max_chars,
                "min_step_chars": MIN_STEP_CHARS,
            },
            "steps": [
                {
                    "step_id": step.step_id,
                    "ts": step.ts,
                    "source": step.source,
                    "uuid": step.uuid,
                    "is_sidechain": step.is_sidechain,
                    "agent_id": step.agent_id,
                    "message": step.message,
                    "tool_calls": [
                        {"tool_use_id": call_id, "name": name, "arguments": arguments}
                        for call_id, name, arguments in step.tool_calls
                    ],
                    "tool_results": [
                        {
                            "tool_use_id": call_id,
                            "content": content,
                            "is_error": is_error,
                            "stdout_repeat": position in step.stdout_repeats,
                        }
                        for position, (call_id, content, is_error) in enumerate(step.tool_results)
                    ],
                    "chars": step.chars,
                    "truncated": step.truncated,
                }
                for step in self.steps
            ],
        }

    def summary(self) -> str:
        """One line saying which steps these are and how to get the rest."""
        span = (
            "no steps in the requested range"
            if self.window.empty
            else f"steps {self.window.from_step}-{self.window.to_step}"
        )
        parts = [f"{span} of {self.first_step}-{self.last_step}"]
        if self.prev_to is not None:
            parts.append(f"more before: --to {self.prev_to}")
        if self.next_from is not None:
            parts.append(f"more after: --from {self.next_from}")
        if self.truncated:
            parts.append(
                f"truncated to {self.max_chars} chars where marked: --max-chars N or --full"
            )
        return " | ".join(parts)

    def text(self) -> str:
        """The labeled transcript ``--format text`` prints.

        Two ``#`` lines (the reference, then :meth:`summary`), then each step
        under a ``[step N]`` line: its message as ``[source ts] text``, each
        call as ``[tool_use:name ts] arguments`` and each result as
        ``[tool_result id ts] content`` (``error`` after the timestamp when
        the transcript flagged it). The summary is repeated last when
        anything was left out, so it's the line a reader ends on.

        The steps are printed as they are held: a result prints once when
        they were built with ``collapse_repeats`` (:func:`step_from_row`).
        """
        lines = [f"# {self.ref}", f"# {self.summary()}"]
        for step in self.steps:
            whose = ""
            if step.is_sidechain:
                whose = f" subagent {step.agent_id}" if step.agent_id else " subagent"
            lines.append(f"{_STEP_HEADER}{step.step_id}{whose}]")
            stamp = step.ts or "-"
            if step.message:
                lines.append(f"[{step.source} {stamp}] {_escape(step.message)}")
            lines.extend(
                f"[tool_use:{name or 'tool'} {stamp}] {_escape(arguments)}"
                for _, name, arguments in step.tool_calls
            )
            lines.extend(
                f"[tool_result {call_id or '?'} {stamp}{' error' if is_error else ''}] "
                f"{_escape(content)}"
                for call_id, content, is_error in step.tool_results
            )
        if self.window.more_before or self.window.more_after or self.truncated:
            lines.append(f"# {self.summary()}")
        return "\n".join(lines) + "\n"


def _escape(text: str) -> str:
    """Neutralize ``[step `` inside a step's own text; the length is unchanged."""
    return _STEP_HEADER_RE.sub(_STEP_HEADER_ESCAPE, text)


# ---------------------------------------------------------------------------
# The statements
# ---------------------------------------------------------------------------

#: Sessions whose id starts with the given text, with their step bounds
#: (param: the prefix). The limit is one more row than an ambiguous-prefix
#: error lists (:data:`_AMBIGUOUS_LISTED`), so the error can say there are more.
SESSIONS_BY_PREFIX_SQL = """
    SELECT session_id, min(step_id), max(step_id), count(*)
      FROM steps
     WHERE starts_with(session_id, ?)
     GROUP BY session_id
     ORDER BY session_id
     LIMIT 6
"""

#: The step of a session one of whose raw-record uuids is the given one
#: (params: session id, uuid). A step built from several records answers to
#: each of them.
STEP_BY_UUID_SQL = """
    SELECT step_id
      FROM steps
     WHERE session_id = ?
       AND list_contains(CAST(source_uuids AS VARCHAR[]), ?)
     ORDER BY step_id
     LIMIT 1
"""

#: The step that holds the call whose result the record with the given uuid
#: is (params: session id, session id, uuid). An ATIF v2 document names a tool
#: result's record on the action, not on the step, so ``source_uuids`` does
#: not list it; ``tool_use_id`` is the action's id, alone or after its
#: trajectory's id.
STEP_BY_RESULT_UUID_SQL = """
    SELECT c.step_id
      FROM atif_actions a
      JOIN tool_calls c
        ON c.session_id = ?
       AND c.tool_use_id IN (a.action_id, a.trajectory_id || ':' || a.action_id)
     WHERE a.lake_session_id = ?
       AND list_contains(a.event_ids, ?)
     ORDER BY c.step_id
     LIMIT 1
"""

#: The step that holds a call the raw record with the given uuid names (params:
#: session id, uuid). A record that repeats a tool result made neither a step
#: nor an action of its own, so no ``event_ids`` list holds its uuid; the edge
#: of the record still names the call it answered.
STEP_BY_RECORD_CALL_SQL = """
    SELECT c.step_id
      FROM v_raw_edges e
      JOIN atif_actions a
        ON a.lake_session_id = e.session_id_path
       AND list_contains(CAST(e.tool_use_ids AS VARCHAR[]), a.action_id)
      JOIN tool_calls c
        ON c.session_id = a.lake_session_id
       AND c.tool_use_id IN (a.action_id, a.trajectory_id || ':' || a.action_id)
     WHERE e.session_id_path = ?
       AND e.uuid = ?
     ORDER BY c.step_id
     LIMIT 1
"""

#: The window itself (params: session id, first step, last step).
WINDOW_SQL = """
    SELECT step_id, ts, source, uuid, is_sidechain, agent_id, message, tool_calls, tool_results
      FROM transcript(?, ?, ?)
"""


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------


def _fail(kind: str, message: str, hint: str | None, fmt: OutputFormat) -> NoReturn:
    err = ClassifiedError(kind=kind, exit_code=EXIT_CODES[kind], message=message, hint=hint)
    emit_error(err, fmt)
    raise SystemExit(err.exit_code)


def _error_format(fmt: ReadFormat) -> OutputFormat:
    """The shape ``read``'s errors take: a readable line for ``text``, the JSON envelope for ``json``."""
    if fmt is ReadFormat.TEXT:
        return OutputFormat.TABLE
    return OutputFormat.JSON if fmt is ReadFormat.JSON else OutputFormat.AUTO


class SessionLookupError(LookupError):
    """A session id or prefix that names no session, or more than one.

    ``kind`` is the ``EXIT_CODES`` key (``session_not_found`` or
    ``ambiguous_session``), ``message`` and ``hint`` what the error envelope
    carries.
    """

    def __init__(self, *, kind: str, message: str, hint: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.hint = hint


def resolve_session(con: Any, wanted: str) -> tuple[str, int, int, int]:
    """``(session_id, first step, last step, step count)`` for a full id or a unique prefix.

    The one resolver every command that takes a session uses. ``con`` is a
    registered connection; the lookup is over the corpus (or corpora) its
    ``steps`` view reads. A full id wins over longer ids that start with it.
    Raises :class:`SessionLookupError` when nothing starts with ``wanted`` or
    when more than one session does.
    """
    rows = con.execute(SESSIONS_BY_PREFIX_SQL, [wanted]).fetchall()
    exact = [row for row in rows if row[0] == wanted]
    if not rows:
        raise SessionLookupError(
            kind="session_not_found",
            message=f"no session id in this corpus starts with {wanted!r}",
            hint="the id may belong to another corpus (--agent, --corpus-root, or a step "
            "reference that names it), or the session isn't materialized yet",
        )
    if not exact and len(rows) > 1:
        listed = ", ".join(str(row[0]) for row in rows[:_AMBIGUOUS_LISTED])
        more = " and more" if len(rows) > _AMBIGUOUS_LISTED else ""
        raise SessionLookupError(
            kind="ambiguous_session",
            message=f"{wanted!r} is the start of more than one session id: {listed}{more}",
            hint="give more of the id",
        )
    session_id, first, last, count = (exact or rows)[0]
    return str(session_id), int(first), int(last), int(count)


def read(
    session: str,
    /,
    *,
    from_step: Annotated[int | None, cyclopts.Parameter(name="--from")] = None,
    to_step: Annotated[int | None, cyclopts.Parameter(name="--to")] = None,
    around: int | None = None,
    uuid: str | None = None,
    context: int = DEFAULT_CONTEXT,
    max_steps: int = DEFAULT_MAX_STEPS,
    max_chars: int = DEFAULT_MAX_CHARS,
    full: bool = False,
    agent: str | None = None,
    corpus_root: Path | None = None,
    lake: Annotated[bool, cyclopts.Parameter(negative="--no-lake")] = True,
    fmt: Annotated[ReadFormat, cyclopts.Parameter(name="--format")] = ReadFormat.AUTO,
) -> None:
    """Read the steps of one session in order, verbatim, with their tool calls and results.

    One call returns what happened in a stretch of a session: each step's id,
    timestamp, source and message, every tool call (name, arguments) and every
    tool result (content, error flag). No model is called and nothing is
    written.

    ## Which session

    ``SESSION`` is a session id, a prefix of one that no other session in the
    corpus shares, or a step reference ``atif://<corpus>/<session>#<from>-<to>``
    (``#<step>`` is one step, and no fragment is the whole session). A reference
    names its corpus, so it opens without ``--agent`` or ``--corpus-root`` when
    that corpus is the selected one or one the lake holds. ``sessions``,
    ``find`` and ``search`` print a reference per line, and every ``read``
    prints the reference of the window it returned.

    ## Which steps

    ``--from`` and ``--to`` give a range, ``--around`` gives a step with its
    neighbors, and ``--uuid`` gives the step built from one raw record. Give one
    of the three. With none, the session is read from its first step. A
    reference's fragment is its range, so it can't be combined with them.

    ## Caps

    One call returns at most ``--max-steps`` steps and ``--max-chars``
    characters of transcript text, and its output says what was left out:
    ``truncated`` (text was cut; each cut is marked in place as ``...[N chars
    clipped]...``, the marker ``query --max-cell-chars`` leaves),
    ``more_before`` and ``more_after`` with ``prev_to`` and ``next_from`` (the
    ``--to`` and ``--from`` that continue), and the ``policy`` in force.

    ## Output

    ``--format json`` (the default on a pipe) is one object: ``ref``,
    ``corpus``, ``session_id``, ``from``, ``to``, ``session`` (its first and
    last step id and step count), the fields above, ``chars`` and
    ``chars_total`` (returned and before cuts), and ``steps``: each with
    ``step_id``, ``ts``, ``source``, ``uuid``, ``is_sidechain``, ``agent_id``,
    ``message``, ``tool_calls`` (``tool_use_id``, ``name``, ``arguments`` as
    JSON text), ``tool_results`` (``tool_use_id``, ``content``, ``is_error``,
    ``stdout_repeat``), ``chars`` and ``truncated``.

    ``--format text`` (the default on a terminal) is the same window as a
    labeled transcript: a ``[step N]`` line, then ``[source ts] message``,
    ``[tool_use:name ts] arguments`` and ``[tool_result id ts] content`` lines.
    Where a step's own text holds ``[step`` and a space, the text form prints
    ``(step`` in its place, so only a real header starts that way; JSON carries
    the text unchanged.

    ## A Bash result prints once

    Claude Code records a Bash result twice, as the result the model saw and as
    a structured copy of the command's output. A session stored as an ATIF v2
    document holds the result alone, and it prints as stored. A session an
    earlier version stored as an ATIF v1 trajectory holds both in one text:
    the result, then the copy as a ``[stdout]`` block. Text leaves that block
    out when the result already holds its text (the result is that text, or
    starts with it and goes on, as it does when the command also wrote to
    stderr). Every other block stays (``[stderr]``, ``[exit_code]``,
    ``[interrupted]``, ``[metadata]``, the ``[error]`` line of a failed call),
    and a block whose text isn't in the result, such as the full output behind a
    preview, prints as stored. The character budget then counts what is printed.
    JSON is the verbatim form: ``content`` is the stored text with both copies,
    ``chars`` and the budget count all of it, and ``stdout_repeat`` is true on a
    result whose ``[stdout]`` block text leaves out.

    ## Where the rows come from

    The lake when it holds the corpus, as for ``query``; otherwise, after a
    one-line warning or with ``--no-lake``, the per-session files, which is slow
    on a large corpus and yields a step's tool calls in no fixed order. The rows
    are the ``transcript`` table macro's, so ``atif-sql query "SELECT * FROM
    transcript('<session id>', 1, 30)"`` returns the same window uncapped, as
    stored.

    ## Examples

    ```sh
    atif-sql read 0a1b2c3d --around 120
    atif-sql read 0a1b2c3d --from 61 --format text
    atif-sql read 'atif://projects-1a2b3c4d/0a1b2c3d-...#118-122' --full
    ```

    ## Exit codes

    - 0: success; ``steps`` is empty when the range holds none
    - 64 ``invalid_input``: conflicting or malformed flags, a malformed
      reference, or a reference to a corpus that isn't available
    - 64 ``ambiguous_session``: the prefix starts more than one session id
    - 65 ``session_not_found``: no session id starts with the text given
    - 65 ``sessions_refused``: without a lake, the session is stored and its
      document could not be read
    - 65 ``step_not_found``: ``--around`` or ``--uuid`` names no step of the
      session
    - 70 ``runtime_error``: a DuckDB error
    - 77 ``root_refused``: running as uid 0 without ``ATIF_SQL_ALLOW_ROOT=1``

    Parameters
    ----------
    session
        A session id, a prefix of one that no other session shares, or a step
        reference ``atif://<corpus>/<session>#<from>-<to>``.
    from_step
        The first step to read. Without ``--to``, it reads on from here.
    to_step
        The last step to read, inclusive. Without ``--from``, it reads the steps
        that end here.
    around
        Read this step with ``--context`` steps on each side.
    uuid
        Read the step built from the raw record with this uuid (what ``search``
        and the analytics views call ``uuid``), with ``--context`` steps on each
        side.
    context
        How many steps to read on each side of ``--around`` or ``--uuid``.
    max_steps
        The most steps one call returns.
    max_chars
        The most characters of transcript text one call returns. The budget is
        shared across the window, so short steps stay whole and long ones are
        cut in the middle, never below 256 characters a step or 40 a text.
    full
        No character budget: every step whole. ``--max-steps`` still applies.
    agent
        Which agent's corpus to read: ``claude-code`` or ``codex``. Default:
        ``ATIF_SQL_AGENT``, else ``claude-code``.
    corpus_root
        The corpus directory to read, in place of the one ``--agent`` selects.
    lake
        Read from the lake when it holds the corpus (the default). ``--no-lake``
        reads the per-session files, which is slow on a large corpus.
    fmt
        ``json`` is one object and ``text`` is a labeled transcript. ``auto`` is
        ``text`` on a terminal and ``json`` on a pipe.
    """
    error_fmt = _error_format(fmt)
    target = session
    corpus: str | None = None
    if is_ref(session):
        try:
            ref = parse_ref(session)
        except ValueError as exc:
            _fail("invalid_input", str(exc), None, error_fmt)
        if ref.from_step is not None and (
            from_step is not None or to_step is not None or around is not None or uuid is not None
        ):
            _fail(
                "invalid_input",
                "the reference already names its steps",
                "drop --from / --to / --around / --uuid, or drop the reference's #fragment",
                error_fmt,
            )
        target, corpus = ref.session, ref.corpus
        if ref.from_step is not None:
            from_step, to_step = ref.from_step, ref.to_step
    selectors = sum(
        (from_step is not None or to_step is not None, around is not None, uuid is not None)
    )
    if selectors > 1:
        _fail(
            "invalid_input",
            "--from / --to, --around and --uuid each pick the steps; give one of them",
            None,
            error_fmt,
        )
    if from_step is not None and to_step is not None and to_step < from_step:
        _fail("invalid_input", f"--to {to_step} is before --from {from_step}", None, error_fmt)
    if context < 0 or max_steps < 1 or max_chars < 1:
        _fail(
            "invalid_input",
            "--context takes 0 or more, --max-steps and --max-chars 1 or more",
            None,
            error_fmt,
        )

    import duckdb

    from atif_cli.app import registered_connection
    from atif_cli.duck_errors import classify_duckdb_error

    with registered_connection(
        "read",
        agent=agent,
        corpus_root=corpus_root,
        all_corpora=False,
        lake=lake,
        fmt=error_fmt,
        corpus=corpus,
        session=target,
    ) as catalog:
        con = catalog.con
        try:
            try:
                session_id, first, last, count = resolve_session(con, target)
            except SessionLookupError as miss:
                _fail(miss.kind, miss.message, miss.hint, error_fmt)
            anchor = around
            if uuid is not None:
                row = con.execute(STEP_BY_UUID_SQL, [session_id, uuid]).fetchone()
                if row is None:
                    row = con.execute(
                        STEP_BY_RESULT_UUID_SQL, [session_id, session_id, uuid]
                    ).fetchone()
                if row is None:
                    row = con.execute(STEP_BY_RECORD_CALL_SQL, [session_id, uuid]).fetchone()
                if row is None:
                    _fail(
                        "step_not_found",
                        f"no step of session {session_id} was built from a record with "
                        f"uuid {uuid!r}",
                        "the uuid may belong to another session, or to a record the "
                        "converter turned into no step",
                        error_fmt,
                    )
                anchor = int(row[0])
            elif around is not None and not first <= around <= last:
                _fail(
                    "step_not_found",
                    f"session {session_id} has steps {first} to {last}, not step {around}",
                    None,
                    error_fmt,
                )
            window = plan_window(
                first=first,
                last=last,
                from_step=from_step,
                to_step=to_step,
                anchor=anchor,
                context=context,
                max_steps=max_steps,
            )
            rows = (
                []
                if window.empty
                else con.execute(
                    WINDOW_SQL, [session_id, window.from_step, window.to_step]
                ).fetchall()
            )
        except duckdb.Error as exc:
            err = classify_duckdb_error(exc)
            emit_error(err, error_fmt)
            raise SystemExit(err.exit_code) from exc
        as_text = fmt is ReadFormat.TEXT or (fmt is ReadFormat.AUTO and sys.stdout.isatty())
        steps = [step_from_row(row, collapse_repeats=as_text) for row in rows]
        budget = None if full else max_chars
        apply_budget(steps, budget)
        result = ReadResult(
            corpus=catalog.corpus or "",
            session_id=session_id,
            first_step=first,
            last_step=last,
            step_count=count,
            window=window,
            steps=steps,
            max_steps=max_steps,
            max_chars=budget,
        )
    if as_text:
        sys.stdout.write(result.text())
    else:
        emit_json(result.payload(), OutputFormat.JSON)


__all__ = [
    "DEFAULT_CONTEXT",
    "DEFAULT_MAX_CHARS",
    "DEFAULT_MAX_STEPS",
    "MIN_STEP_CHARS",
    "ReadFormat",
    "ReadResult",
    "ReadStep",
    "SessionLookupError",
    "StepRef",
    "Window",
    "apply_budget",
    "collapse_stdout_repeat",
    "format_ref",
    "format_ts",
    "is_ref",
    "parse_ref",
    "plan_window",
    "read",
    "resolve_session",
    "share_budget",
    "step_from_row",
]

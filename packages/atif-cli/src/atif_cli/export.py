# SPDX-License-Identifier: Apache-2.0

"""``atif-sql export``: one session of the corpus as an ATIF document, in the form asked for.

The corpus stores each session as one ATIF v2 trajectories document. This
command hands that out, or one of the two other forms a consumer may want,
each made by the code that owns it:

* ``atif`` (the default): the stored trajectories document, as it is. A
  session an earlier version stored as an ATIF v1 trajectory is upgraded on
  the way out, through the loader's v1 ingestion path.
* ``atif-events``: the ATIF v2 events document. The corpus does not store it:
  it is a function of the session's source, so it is made again from the
  session's source archive by the converter that is installed. For a session
  that converter stored, that is the document the stored one was
  consolidated from. For a session an earlier converter schema stored, it is
  the events document of what ``materialize`` would store now, and standard
  error says so. A session with no archive has no events document to give.
* ``atif-v1``: one ATIF v1 trajectory, the session's root with its subagents
  embedded, written from the stored document by the official ``atif`` SDK's
  ``downgrade_to_v1``. ATIF v1 has no place for some of what v2 holds; the
  SDK says what it left out, and this command repeats it on standard error,
  one line per kind of loss with its count. How each call ended is kept: a
  v1 observation result has an ``extra`` object, and the call's ``is_error``,
  ``exit_code`` and ``interrupted`` are written there.

:func:`render` is the part ``convert --to`` shares: one conversion's result in
the form asked for.

Lean at import like the other command modules: the converter, the corpus and
the SDK are imported inside the function bodies.
"""

from __future__ import annotations

import json
import sys
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, NoReturn

import cyclopts

from atif_cli.errors import EXIT_CODES, ClassifiedError
from atif_cli.output import OutputFormat, emit_error

if TYPE_CHECKING:
    from collections.abc import Sequence

    from atif_converter.application.v2_conversion import V2Conversion

#: How many session ids an ambiguous-prefix error lists.
_LISTED_CANDIDATES = 5


class ExportForm(StrEnum):
    """The forms ``export`` and ``convert --to`` write a session in."""

    #: The ATIF v2 trajectories document.
    ATIF = "atif"
    #: The ATIF v2 events document the trajectories document is consolidated from.
    ATIF_EVENTS = "atif-events"
    #: One ATIF v1 trajectory: the root, its subagents embedded.
    ATIF_V1 = "atif-v1"


def _fail(kind: str, message: str, hint: str | None, fmt: OutputFormat) -> NoReturn:
    err = ClassifiedError(kind=kind, exit_code=EXIT_CODES[kind], message=message, hint=hint)
    emit_error(err, fmt)
    raise SystemExit(err.exit_code)


def downgraded(document: bytes) -> tuple[bytes, list[str]]:
    """``document`` as one ATIF v1 trajectory (JSON, one line), and what ATIF v1 could not hold.

    The trajectory is the session's root; the SDK embeds subagent
    trajectories in it. Each tool result carries how its call ended
    (``is_error``, ``exit_code``, ``interrupted``) in its ``extra``. The
    second value is one line per kind of thing the SDK left out, naming
    where it was, what it was and how many times, for standard error.

    Raises
    ------
    atif_converter.infrastructure.atif_sdk.ConsolidationError
        The SDK could not read the document or write ATIF v1 from it.
    """
    from atif_converter.infrastructure.atif_sdk import downgrade_to_v1

    trajectories, losses = downgrade_to_v1(document)
    notes = [str(loss) for loss in losses]
    if len(trajectories) > 1:
        notes.append(
            f"document: root trajectories beyond the first, not written ({len(trajectories) - 1})"
        )
    root: dict[str, Any] = trajectories[0] if trajectories else {}
    text = json.dumps(root, ensure_ascii=False, separators=(",", ":")) + "\n"
    return text.encode("utf-8"), notes


def render(conversion: V2Conversion, form: ExportForm) -> tuple[bytes, list[str]]:
    """One conversion in ``form``: the document's bytes, and the notes for standard error."""
    if form is ExportForm.ATIF_EVENTS:
        return conversion.events_document, []
    if form is ExportForm.ATIF_V1:
        return downgraded(conversion.trajectories_document)
    return conversion.trajectories_document, []


def print_notes(notes: Sequence[str]) -> None:
    """Say on standard error what a downgrade to ATIF v1 left out, and what it kept."""
    if notes:
        lines = [
            "atif-v1 has no place for, and the SDK left out (where: what (times)):",
            *(f"  {note}" for note in notes),
            "kept in each tool result's `extra`: is_error, exit_code, interrupted",
        ]
        sys.stderr.write("\n".join(lines) + "\n")


def write_document(data: bytes, output: Path | None) -> None:
    """Write ``data`` to ``output``, or to standard output when there is none."""
    if output is None:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
        return
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(data)


def _resolve(sessions_dir: Path, wanted: str, fmt: OutputFormat) -> Path:
    """The session directory ``wanted`` names: its id, or a prefix no other session shares."""
    names = (
        sorted(entry.name for entry in sessions_dir.iterdir() if entry.is_dir())
        if sessions_dir.is_dir()
        else []
    )
    if wanted in names:
        return sessions_dir / wanted
    matches = [name for name in names if name.startswith(wanted)] if wanted else []
    if not matches:
        _fail(
            "session_not_found",
            f"no session id in {sessions_dir.parent} starts with {wanted!r}",
            "`atif-sql sessions` lists the sessions of a corpus; --agent and --corpus-root "
            "choose the corpus",
            fmt,
        )
    if len(matches) > 1:
        listed = ", ".join(matches[:_LISTED_CANDIDATES])
        more = len(matches) - _LISTED_CANDIDATES
        _fail(
            "ambiguous_session",
            f"{len(matches)} session ids start with {wanted!r}: {listed}"
            + (f", and {more} more" if more > 0 else ""),
            "give more of the id",
            fmt,
        )
    return sessions_dir / matches[0]


def _stored_document(session_dir: Path, fmt: OutputFormat) -> tuple[bytes, bool]:
    """The session's stored document, and whether it is an ATIF v1 trajectory.

    Read the way the lake's loader reads it: under the reader's bound, and
    refused when the file ends before its last zstd frame does, so a cut
    file is never printed as a shorter session.
    """
    from atif_duck.domain.artifacts import TRAJECTORY_ATIF_JSONL, TRAJECTORY_JSON
    from atif_duck.infrastructure.atif_documents import DocumentRefusedError, read_document_bytes
    from atif_duck.infrastructure.stored_artifacts import stored_artifact

    for name, is_v1 in ((TRAJECTORY_ATIF_JSONL, False), (TRAJECTORY_JSON, True)):
        stored = stored_artifact(session_dir, name)
        if stored is None:
            continue
        try:
            return read_document_bytes(stored), is_v1
        except DocumentRefusedError as exc:
            _fail(
                "sessions_refused",
                f"session {session_dir.name}: its stored document cannot be read: {exc}",
                "`atif-sql materialize` converts the session again while its source is there",
                fmt,
            )
    _fail(
        "session_not_found",
        f"session {session_dir.name} holds no stored document",
        "`atif-sql materialize` converts a session whose source is still there",
        fmt,
    )


def _upgraded(trajectory: bytes, session_id: str, fmt: OutputFormat) -> bytes:
    """A stored ATIF v1 trajectory as the v2 trajectories document the loader makes of it."""
    from atif_duck.domain.session_documents import document_text
    from atif_duck.infrastructure.atif_documents import DocumentRefusedError, records_from_v1

    try:
        loaded = records_from_v1(json.loads(trajectory), fallback_trajectory_id=session_id)
    except (DocumentRefusedError, ValueError) as exc:
        _fail(
            "validation_error",
            f"session {session_id} is stored as an ATIF v1 trajectory the SDK cannot upgrade: "
            f"{exc}",
            None,
            fmt,
        )
    return document_text(loaded.records).encode("utf-8")


def _events_from_archive(session_dir: Path, fmt: OutputFormat) -> tuple[bytes, list[str]]:
    """The session's events document, converted again from its source archive.

    The second value is what standard error has to say about it: nothing for
    a session the installed converter stored, and one line when the stored
    document came from another converter schema, since these events are then
    not the ones it was consolidated from.
    """
    import shutil
    import tempfile

    from atif_cli.converter_adapter import convert_session
    from atif_converter.domain.agents import DEFAULT_AGENT, AgentSource
    from atif_converter.domain.errors import DomainError
    from atif_converter.domain.schema_version import CONVERTER_SCHEMA_VERSION
    from atif_corpus.infrastructure.source_archive import (
        SourceArchiveError,
        restore_session_sources,
    )

    try:
        meta = json.loads((session_dir / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        meta = {}
    named = meta.get("agent") if isinstance(meta, dict) else None
    try:
        agent = AgentSource(named) if isinstance(named, str) else DEFAULT_AGENT
    except ValueError:
        _fail(
            "invalid_input",
            f"session {session_dir.name} was not converted by atif-sql (its corpus is "
            f"{named!r}), so it has no source to make an events document from",
            "`--to atif` prints the document the corpus stores for it",
            fmt,
        )
    restored = Path(tempfile.mkdtemp(prefix="atif-sql-export-"))
    try:
        try:
            main = restore_session_sources(session_dir, restored)
        except (SourceArchiveError, OSError) as exc:
            _fail(
                "validation_error",
                f"the events document is made from a session's source archive, and session "
                f"{session_dir.name} has none that can be restored: {exc}",
                "the corpus stores the trajectories document only; `atif-sql convert <transcript> "
                "--to atif-events` makes the events document from a transcript that still exists",
                fmt,
            )
        try:
            conversion, _report = convert_session(main, agent=agent)
        except DomainError as exc:
            _fail(
                "runtime_error",
                f"converting session {session_dir.name} from its source archive failed: {exc}",
                None,
                fmt,
            )
        stored_by = meta.get("converter_schema") if isinstance(meta, dict) else None
        notes: list[str] = []
        if stored_by != CONVERTER_SCHEMA_VERSION:
            notes.append(
                f"session {session_dir.name} was stored by converter schema {stored_by}, and "
                f"these events are made by schema {CONVERTER_SCHEMA_VERSION} from its source "
                "archive: they are the events of what `atif-sql materialize` would store now, "
                "not the ones the stored document was consolidated from"
            )
        return conversion.events_document, notes
    finally:
        shutil.rmtree(restored, ignore_errors=True)


def export(
    session: str,
    /,
    *,
    to: ExportForm = ExportForm.ATIF,
    output: Annotated[Path | None, cyclopts.Parameter(name=["--output", "-o"])] = None,
    agent: str | None = None,
    corpus_root: Path | None = None,
    fmt: Annotated[OutputFormat, cyclopts.Parameter(name="--format")] = OutputFormat.AUTO,
) -> None:
    """Write one session of the corpus as an ATIF document.

    The corpus stores each session as one ATIF v2 trajectories document, and
    ``--to atif`` prints it as it is stored. ``--to atif-events`` prints the
    ATIF v2 events document: the corpus does not keep it, so the installed
    converter makes it again from the session's source archive. That is the
    document the stored one was consolidated from when the same converter
    schema stored the session; when an earlier one did, standard error says
    these are the events of what ``materialize`` would store now.
    ``--to atif-v1`` prints one ATIF v1 trajectory, the session's
    root with its subagents embedded, written by the official ``atif`` SDK;
    what ATIF v1 has no place for (a retried or rewound branch, the cache
    write and reasoning token counts, a canonical action, the records a step
    was made from, the working directory and branch) is left out, and
    standard error names each kind of loss and how many times. Whether a
    call failed, its exit code and whether it was interrupted are kept, in
    the ``extra`` of its result. The corpus is read and nothing is written
    to it. No model is called.

    A session an earlier version stored as an ATIF v1 trajectory is printed
    as it is under ``--to atif-v1``, and upgraded by the SDK under
    ``--to atif``.

    ## Exit codes

    - 0: the document was written
    - 64 ``ambiguous_session``: the prefix starts more than one session id
    - 64 ``invalid_input``: ``--agent`` names no agent, or ``--to atif-events``
      for a session another tool's document was ingested for
    - 65 ``session_not_found``: no session id starts with the text given
    - 65 ``validation_error``: ``--to atif-events`` for a session with no
      source archive, or a stored document the SDK cannot read
    - 70 ``runtime_error``: the conversion from the source archive failed

    Parameters
    ----------
    session
        A session id, or a prefix of one that no other session of the corpus
        shares.
    to
        The form: ``atif`` (the default), ``atif-events`` or ``atif-v1``.
    output
        Write the document to this file in place of standard output.
    agent
        Which agent's corpus to read: ``claude-code`` or ``codex``. Default:
        ``ATIF_SQL_AGENT``, else ``claude-code``.
    corpus_root
        The corpus directory, in place of the default: ``ATIF_SQL_CORPUS_ROOT``,
        else the corpus of the agent.
    fmt
        The document is written as it is in every format. The flag sets how
        an error is printed: a line under ``table``, or under ``auto`` on a
        terminal, and JSON otherwise.
    """
    from atif_cli.app import corpus_settings
    from atif_converter.infrastructure.atif_sdk import ConsolidationError

    settings = corpus_settings(agent, corpus_root)
    session_dir = _resolve(settings.corpus_root / "sessions", session, fmt)
    notes: list[str] = []
    remarks: list[str] = []
    if to is ExportForm.ATIF_EVENTS:
        data, remarks = _events_from_archive(session_dir, fmt)
    else:
        stored, is_v1 = _stored_document(session_dir, fmt)
        if to is ExportForm.ATIF:
            data = _upgraded(stored, session_dir.name, fmt) if is_v1 else stored
        elif is_v1:
            data = stored
        else:
            try:
                data, notes = downgraded(stored)
            except ConsolidationError as exc:
                _fail("validation_error", str(exc), None, fmt)
    write_document(data, output)
    print_notes(notes)
    for remark in remarks:
        sys.stderr.write(f"note: {remark}\n")


__all__ = ["ExportForm", "downgraded", "export", "print_notes", "render", "write_document"]

# SPDX-License-Identifier: Apache-2.0

"""``atif-sql ingest``: store ATIF documents from any producer and load them into the lake.

materialize reads an agent's own transcripts. This command reads ATIF itself:
a trajectories document another tool wrote (``*.atif.jsonl``, such as the
``agent/trajectory.atif.jsonl`` of a harbor trial), an events document
(``*.atif-e.jsonl``), or an ATIF v1 ``trajectory.json``. The official ``atif``
SDK reads every one of them (:mod:`atif_duck.infrastructure.atif_documents`),
so a file is recognized by its first line and never by its name. A file may
be plain, gzipped, or zstd-compressed (one frame or several), which is how
this command's own corpus stores a document. A zstd file whose last frame is
cut off is refused, not read as the part that is there.

A file is someone else's until it is stored, so it is read under the SDK's
default bounds (16 MiB a line, 512 MiB a document, 1 GiB in all), and a file
larger than that is refused before it is held in memory. ``--raise-limits``
reads under the bounds the lake's loader reads the corpus with.

What it does with a document, in order:

1. Reads it into ATIF v2 trajectory records, and asks the SDK's validator
   what it thinks of the file.
2. Splits the records by session and upserts each part into the session's
   stored document in the ingest corpus
   (:mod:`atif_duck.domain.session_documents`): a file ingested twice changes
   nothing, and a newer copy of a trajectory replaces the older one.
3. Reads each session's document back through the reader the lake's loader
   uses before it is stored. The corpus is what the lake is rebuilt from, so
   a document the loader would refuse is never written: the file it came
   from is refused instead, with the reason.
4. Hands the sessions that changed to the lake through the same sink
   materialize uses, so their rows are replaced in one transaction, together
   with every session an earlier run stored and did not write to the lake.
   The corpus keeps that list in ``sink_pending.json``, as a materialized
   corpus does: a session is on it from before it is stored until a lake
   write has taken it, whether the write was skipped (``--no-lake``), had no
   lake to go to, or failed.

The ingest corpus is one more corpus under ``ATIF_SQL_CORPUS_BASE``
(``ingest`` by default), so ``lake rebuild`` finds it and
``query --all-corpora`` spans it. Its sessions are read like any other
corpus's: from the lake, or from their stored documents when no lake holds
the corpus.

Nothing here calls a model, and nothing leaves the machine.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Final

import cyclopts

from atif_cli.errors import EXIT_CODES, ClassifiedError
from atif_cli.output import OutputFormat, emit_error, emit_json, resolve_format

if TYPE_CHECKING:
    from atif_corpus.domain.layout import CorpusLayout

#: The ingest corpus's directory under ``ATIF_SQL_CORPUS_BASE``.
INGEST_CORPUS_NAME: Final = "ingest"

#: What a directory argument is searched for: trajectories documents, plain,
#: gzipped or zstd-compressed.
DOCUMENT_GLOBS: tuple[str, ...] = ("*.atif.jsonl", "*.atif.jsonl.gz", "*.atif.jsonl.zst")

STATUS_INGESTED: Final = "ingested"
STATUS_UNCHANGED: Final = "unchanged"
STATUS_REFUSED: Final = "refused"

LAKE_SYNCED: Final = "synced"
LAKE_ABSENT: Final = "no_lake"
LAKE_FAILED: Final = "failed"
LAKE_NOTHING: Final = "nothing_to_sync"
LAKE_SKIPPED: Final = "skipped"

_REBUILD_HINT: Final = "run `atif-sql lake rebuild`: it loads every corpus, this one included"

#: How many bytes of input one run holds as records before it writes the
#: sessions it has read. A run over a directory of thousands of documents
#: would otherwise hold every one until the last was read. A session whose
#: trajectories arrive on both sides of a write is merged with what the first
#: write stored, which is the upsert the command does between runs.
WRITE_EVERY_INPUT_BYTES: Final = 64 * 1024 * 1024


@dataclass(slots=True)
class DocumentReport:
    """What ingest did with one input file."""

    path: str
    status: str = STATUS_REFUSED
    source_format: str | None = None
    schema_version: str | None = None
    sessions: list[str] = field(default_factory=list[str])
    records: int = 0
    findings: dict[str, int] = field(default_factory=dict[str, int])
    reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        """The report as the JSON object the command prints."""
        return {
            "path": self.path,
            "status": self.status,
            "format": self.source_format,
            "schema_version": self.schema_version,
            "sessions": self.sessions,
            "records": self.records,
            "findings": self.findings,
            "reason": self.reason,
        }


def default_ingest_corpus_root() -> Path:
    """``<ATIF_SQL_CORPUS_BASE>/ingest``."""
    from atif_duck.infrastructure.lake_settings import LakeSettings

    return LakeSettings().corpus_base / INGEST_CORPUS_NAME


def discover_documents(paths: list[Path]) -> tuple[list[Path], list[Path]]:
    """``(files to read, arguments that name nothing)``.

    A file is taken as given, whatever it is called. A directory is searched,
    at any depth, for :data:`DOCUMENT_GLOBS`; an events document or a v1
    trajectory in it is not picked up, because a harness that writes a
    trajectories document writes those two beside it for the same session.
    """
    files: list[Path] = []
    missing: list[Path] = []
    for path in paths:
        if path.is_dir():
            found = sorted({match for glob in DOCUMENT_GLOBS for match in path.rglob(glob)})
            files.extend(match for match in found if match.is_file())
        elif path.is_file():
            files.append(path)
        else:
            missing.append(path)
    return files, missing


def _stored_document(layout: CorpusLayout, session_id: str) -> list[dict[str, Any]] | None:
    """The session's stored v2 document as records, or ``None`` when it has none."""
    from atif_duck.domain.artifacts import TRAJECTORY_ATIF_JSONL
    from atif_duck.domain.session_documents import parse_document_text
    from atif_duck.infrastructure.atif_documents import read_document_bytes
    from atif_duck.infrastructure.stored_artifacts import stored_artifact

    stored = stored_artifact(layout.session_dir(session_id), TRAJECTORY_ATIF_JSONL)
    if stored is None:
        return None
    return parse_document_text(read_document_bytes(stored).decode("utf-8"))


def reload_refusal(document: list[dict[str, Any]], text: str) -> str | None:
    """Why the lake's loader would refuse a session's document, or ``None`` when it loads.

    ``document`` is the session's records and ``text`` the same as the NDJSON
    that would be stored. The text goes through the reader the lake's staging
    uses (:func:`atif_duck.infrastructure.atif_documents.records_from_bytes`).
    One refusal is named before the reader is asked, because its own message
    says less: a trajectory with no ``agent``. The SDK consolidates an events
    stream that never carried a ``trajectory.agent`` into such a trajectory,
    and its trajectories reader requires the member. No agent is invented for
    it.
    """
    from atif_duck.domain.artifacts import TRAJECTORY_ATIF_JSONL
    from atif_duck.infrastructure.atif_documents import DocumentRefusedError, records_from_bytes

    for record in document:
        payload = record.get("trajectory") if record.get("type") == "trajectory" else None
        if isinstance(payload, dict) and not isinstance(payload.get("agent"), dict):
            return (
                f"trajectory {record.get('trajectory_id')!r} has no agent: the stream it was "
                "read from carried no `trajectory.agent`, and a stored trajectory needs one "
                "to be read again"
            )
    try:
        records_from_bytes(text.encode("utf-8"), name=TRAJECTORY_ATIF_JSONL)
    except DocumentRefusedError as exc:
        return f"the stored document would not load again ({exc})"
    return None


def ingest_documents(
    files: list[Path],
    corpus_root: Path,
    *,
    strict: bool,
    materialized_at: str,
    version: str,
    raised_limits: bool = False,
) -> tuple[list[DocumentReport], list[str]]:
    """Store ``files`` in the corpus at ``corpus_root``; return each file's report and the sessions written.

    A file the SDK cannot read is reported as refused, and so is one its
    validator has an error for when ``strict`` is set. A session whose
    document the lake's loader would not read back (:func:`reload_refusal`)
    is not written, and neither is one the corpus could not store; every
    file that contributed to such a session is reported as refused with the
    reason. Every other session is stored, whatever else was refused.

    A file is read under the SDK's default bounds, or under the lake loader's
    raised ones with ``raised_limits``. Sessions are written as the run goes,
    each time it has read :data:`WRITE_EVERY_INPUT_BYTES` of input, so what
    the run holds does not grow with the number of files.

    Each write is made under the corpus's ingest lock, and reads what it
    changes inside it: the session's stored document, which what this run
    read is merged into, and the pending list. A second run into the same
    corpus therefore adds to what this one stored and to what it left owed.
    """
    import hashlib

    from atif_corpus.application.ingest import (
        IngestedSession,
        InvalidIngestSessionError,
        ingest_lock,
        pending_sessions,
        set_pending_sessions,
        stored_document_sha256,
        write_ingested_session,
    )
    from atif_corpus.domain.layout import CorpusLayout
    from atif_duck.domain.session_documents import (
        SessionDocumentError,
        directory_name,
        document_text,
        merge_session_document,
        split_sessions,
    )
    from atif_duck.infrastructure.atif_documents import (
        SEVERITY_ERROR,
        DocumentRefusedError,
        read_document_bytes,
        records_from_bytes,
        validate_bytes,
    )

    layout = CorpusLayout(corpus_root)
    reports: list[DocumentReport] = []
    # What this run has read of each session since its last write, not yet
    # merged into what the corpus stores.
    pending: dict[str, list[dict[str, Any]]] = {}
    keys: dict[str, str] = {}
    sources: dict[str, list[dict[str, Any]]] = {}
    written: list[str] = []
    refused: dict[str, str] = {}
    held_bytes = 0

    def store(session_id: str, incoming: list[dict[str, Any]]) -> bool:
        """Merge ``incoming`` into the session's stored document and write it; say whether it was."""
        try:
            held = _stored_document(layout, session_id)
        except (DocumentRefusedError, OSError, ValueError) as exc:
            # A stored document that cannot be read back cannot be merged
            # into, and is not replaced by guessing: `lake rebuild` reports
            # the same session, and removing its directory lets it be stored
            # anew.
            refused[session_id] = f"its stored document could not be read ({exc})"
            return False
        document = merge_session_document(held, incoming)
        text = document_text(document)
        session = IngestedSession(
            session_id=session_id,
            session_key=keys[session_id],
            document=text,
            sources=tuple(sources[session_id]),
        )
        if session.document_sha256 == stored_document_sha256(layout, session_id):
            return False
        reason = reload_refusal(document, text)
        if reason is not None:
            refused[session_id] = reason
            return False
        try:
            write_ingested_session(
                layout, session, materialized_at=materialized_at, converter_version=version
            )
        except (OSError, InvalidIngestSessionError) as exc:
            # One session the corpus cannot hold is that session's refusal,
            # not the end of the run: the others are stored and synced.
            refused[session_id] = f"it could not be stored ({type(exc).__name__}: {exc})"
            return False
        refused.pop(session_id, None)
        return True

    def write_pending() -> None:
        if not pending:
            return
        with ingest_lock(layout):
            # Every session this write may store is owed to the lake from
            # before it is stored, so a run that dies between the two leaves
            # it recorded. The list is read here, inside the lock: it holds
            # what every run before this write left owed.
            owed = pending_sessions(layout)
            set_pending_sessions(layout, [*owed, *pending])
            stored = [sid for sid, incoming in pending.items() if store(sid, incoming)]
            # The exact list replaces the wider one: what it holds now, less
            # the sessions this write put on it and did not store.
            not_stored = {sid for sid in pending if sid not in owed and sid not in stored}
            set_pending_sessions(
                layout, [sid for sid in pending_sessions(layout) if sid not in not_stored]
            )
        written.extend(sid for sid in stored if sid not in written)
        pending.clear()

    for path in files:
        report = DocumentReport(path=str(path))
        reports.append(report)
        try:
            data = read_document_bytes(path, raised_limits=raised_limits)
            for finding in validate_bytes(data, raised_limits=raised_limits):
                report.findings[finding.severity] = report.findings.get(finding.severity, 0) + 1
            if strict and report.findings.get(SEVERITY_ERROR):
                report.reason = "the ATIF validator reported an error, and --strict refuses one"
                continue
            loaded = records_from_bytes(data, name=path.name, raised_limits=raised_limits)
            parts = split_sessions(loaded.records)
        except (DocumentRefusedError, SessionDocumentError, OSError) as exc:
            report.reason = str(exc)
            continue
        report.source_format = loaded.source_format
        report.schema_version = loaded.source_schema_version
        report.records = len(loaded.records)
        source = {
            "name": path.name,
            "sha256": hashlib.sha256(data).hexdigest(),
            "format": loaded.source_format,
            "schema_version": loaded.source_schema_version,
        }
        for key, document in parts.items():
            session_id = directory_name(key)
            keys[session_id] = key
            pending[session_id] = merge_session_document(pending.get(session_id), document)
            sources.setdefault(session_id, []).append(source)
            report.sessions.append(session_id)
        if not parts:
            report.reason = "the document holds no session"
        held_bytes += len(data)
        if held_bytes >= WRITE_EVERY_INPUT_BYTES:
            write_pending()
            held_bytes = 0
    write_pending()
    for report in reports:
        if not report.sessions:
            continue
        not_stored = [sid for sid in report.sessions if sid in refused]
        if not_stored:
            report.status = STATUS_REFUSED
            report.reason = "; ".join(f"session {sid}: {refused[sid]}" for sid in not_stored)
            report.sessions = [sid for sid in report.sessions if sid not in refused]
        elif any(sid in written for sid in report.sessions):
            report.status = STATUS_INGESTED
        else:
            report.status = STATUS_UNCHANGED
    return reports, sorted(written)


def _sync_lake(corpus_root: Path, lake_root: Path | None, *, write: bool) -> dict[str, Any]:
    """Hand every session the corpus owes the lake to it; say what came of it.

    The sessions are the corpus's pending list: what this run wrote and what
    earlier runs left. A write that takes them clears the list. With
    ``write`` off (``--no-lake``), with no lake, or when the write fails,
    they stay on it and the outcome's ``pending`` counts them.
    """
    from atif_cli.lake import (
        lake_layout,
        refused_payload,
        stage_worker_setup,
        writer_memory_limit,
    )
    from atif_cli.text_index import text_index_config
    from atif_corpus.application.ingest import (
        INGEST_AGENT,
        ingest_lock,
        pending_sessions,
        set_pending_sessions,
        stored_document_sha256,
    )
    from atif_corpus.domain.layout import CorpusLayout
    from atif_duck.infrastructure.lake import DuckLakeSessionSink, LakeError

    corpus = CorpusLayout(corpus_root)
    session_ids = list(pending_sessions(corpus))
    if not write:
        return {"state": LAKE_SKIPPED, "pending": len(session_ids)}
    layout, settings = lake_layout(lake_root)
    outcome: dict[str, Any] = {"root": str(layout.root)}
    if not layout.exists():
        return {
            **outcome,
            "state": LAKE_ABSENT,
            "pending": len(session_ids),
            "hint": _REBUILD_HINT,
        }
    if not session_ids:
        return {**outcome, "state": LAKE_NOTHING, "pending": 0}
    sink = DuckLakeSessionSink(
        layout,
        lock_timeout_seconds=settings.lake_lock_timeout_seconds,
        load_batch_size=settings.lake_load_batch_size,
        memory_limit_bytes=writer_memory_limit(),
        stage_workers=settings.lake_stage_workers,
        stage_worker_setup=stage_worker_setup(),
        text_index=text_index_config(settings),
    )
    import duckdb

    from atif_duck.infrastructure.atif_documents import DocumentRefusedError

    # What each session's document is as the hand-over starts. A session
    # another run stores again while the lake is being written is still owed.
    handed = {sid: stored_document_sha256(corpus, sid) for sid in session_ids}
    try:
        sink.sync_sessions(corpus_root=corpus_root, agent=INGEST_AGENT, session_ids=session_ids)
    except (LakeError, duckdb.Error, OSError, DocumentRefusedError, ValueError) as exc:
        # Every way a lake write can fail ends here, a document the loader
        # could not place included: the sessions are stored and still owed,
        # and the command says so and exits 78 rather than dying with a
        # traceback.
        return {
            **outcome,
            "state": LAKE_FAILED,
            "pending": len(session_ids),
            "error": f"{type(exc).__name__}: {exc}",
            "hint": _REBUILD_HINT,
        }
    # Taken off the list as they were handed over, so a session a concurrent
    # run added while this one held the lake stays owed, and so does one whose
    # document it replaced.
    with ingest_lock(corpus):
        taken = {
            sid for sid, digest in handed.items() if stored_document_sha256(corpus, sid) == digest
        }
        still_owed = set_pending_sessions(
            corpus, [sid for sid in pending_sessions(corpus) if sid not in taken]
        )
    left_out = {
        session.session_id for session in sink.refused if session.corpus == corpus_root.name
    }
    # What the lake took: a listed session whose directory is gone had its
    # rows removed, and is not one the lake holds.
    took = [sid for sid in session_ids if sid not in left_out and corpus.meta_path(sid).is_file()]
    return {
        **outcome,
        "state": LAKE_SYNCED,
        "sessions": len(took),
        "pending": len(still_owed),
        "refused": refused_payload(sink.refused),
    }


def ingest(
    paths: Annotated[list[Path], cyclopts.Parameter(consume_multiple=True)],
    /,
    *,
    corpus_root: Path | None = None,
    lake_root: Path | None = None,
    strict: bool = False,
    raise_limits: Annotated[bool, cyclopts.Parameter(negative="")] = False,
    lake: Annotated[bool, cyclopts.Parameter(negative="--no-lake")] = True,
    fmt: Annotated[OutputFormat, cyclopts.Parameter(name="--format")] = OutputFormat.AUTO,
) -> None:
    """Store ATIF documents from any producer and load their sessions into the lake.

    Takes ATIF v2 trajectories documents (``*.atif.jsonl``), ATIF v2 events
    documents (``*.atif-e.jsonl``) and ATIF v1 trajectories
    (``trajectory.json``), plain, gzipped or zstd-compressed, read through the
    official ``atif`` SDK. Each session is stored as one ATIF v2 trajectories document in the
    ingest corpus and upserted on its ``session_id``: a file ingested twice
    changes nothing, a newer copy of a trajectory replaces the older one, and
    a session whose trajectories arrive in several files ends as one session.
    The sessions that changed are then written to the lake, where ``sessions``,
    ``find``, ``search``, ``read``, ``describe`` and ``query`` read them like
    any other. No model is called.

    A session that was stored and not written to the lake stays owed to it:
    the run was given ``--no-lake``, there was no lake yet, or the lake write
    failed. The next ``ingest`` that writes the lake hands over every owed
    session with its own, even when its own documents are all unchanged, and
    ``lake rebuild`` loads them like the rest of the corpus. The output's
    ``lake.pending`` counts the sessions still owed when the command ends.

    ## Exit codes

    - 0: every document was stored, or was already stored unchanged
    - 64 ``invalid_input``: a path names nothing, or no document was found
    - 78 ``lake_unavailable``: the documents were stored and the lake write
      failed; ``atif-sql lake rebuild`` loads them. This is the exit code
      whether or not a document was also refused: the output's ``refused``
      and each document's ``reason`` say so
    - 65 ``validation_error``: at least one document was refused (the SDK
      could not read it, the session it holds would not load from the corpus
      again, or ``--strict`` and its validator reported an error); the others
      were stored
    - 65 ``sessions_refused``: every document was stored and the lake was
      written, and the lake's loader left at least one session out; the
      output's ``lake.refused`` names each one with the reason

    Parameters
    ----------
    paths
        Files and directories. A file is read whatever its name. A directory
        is searched at any depth for ``*.atif.jsonl``, ``*.atif.jsonl.gz`` and
        ``*.atif.jsonl.zst``, so a harbor job directory can be given whole; an
        events document or a v1 trajectory is ingested only when it is named.
    corpus_root
        The corpus the sessions are stored in. Default: ``ingest`` under
        ``ATIF_SQL_CORPUS_BASE`` (``~/.atif-sql/corpus/ingest``).
    lake_root
        The lake to write. Default: ``ATIF_SQL_LAKE_ROOT``.
    strict
        Refuse a document the SDK's validator reports an error for. Without
        it such a document is stored when the SDK's reader accepts it, and
        the errors are counted in the output: the specification asks a reader
        to accept documents its strict schema rejects, such as one with an
        unknown record type.
    raise_limits
        Read each file under the bounds the lake's loader reads the corpus
        with (128 MiB a line, 8 GiB a document) rather than the SDK's defaults
        (16 MiB a line, 512 MiB a document, 1 GiB in all). A file over the
        bound in force is refused. The defaults are the safe choice for a file
        from somewhere else: compressed input expands to whatever the bound
        allows, and all of it is held in memory.
    lake
        Write the changed sessions to the lake (the default), with every
        session an earlier run left owed. ``--no-lake`` only stores them and
        leaves them owed: the next ``ingest`` without the flag writes them,
        and so does ``lake rebuild``.
    fmt
        ``auto`` is human lines on a terminal and JSON on a pipe.
    """
    from atif_cli.app import now_iso, version_of

    files, missing = discover_documents(paths)
    if missing or not files:
        message = (
            f"no such file or directory: {', '.join(str(path) for path in missing)}"
            if missing
            else "no ATIF document found"
        )
        err = ClassifiedError(
            kind="invalid_input",
            exit_code=EXIT_CODES["invalid_input"],
            message=message,
            hint="name a file, or a directory that holds *.atif.jsonl files",
        )
        emit_error(err, fmt)
        raise SystemExit(err.exit_code)

    root = corpus_root if corpus_root is not None else default_ingest_corpus_root()
    reports, written = ingest_documents(
        files,
        root,
        strict=strict,
        materialized_at=now_iso(),
        version=version_of("atif-sql"),
        raised_limits=raise_limits,
    )
    lake_outcome = _sync_lake(root, lake_root, write=lake)
    refused = [report for report in reports if report.status == STATUS_REFUSED]
    payload = {
        "corpus_root": str(root),
        "documents": [report.as_dict() for report in reports],
        "sessions_written": len(written),
        "refused": len(refused),
        "lake": lake_outcome,
    }
    if resolve_format(fmt) is OutputFormat.TABLE:
        lines = []
        for report in reports:
            detail = (
                report.reason
                if report.status == STATUS_REFUSED
                else f"{report.schema_version}, {len(report.sessions)} session(s)"
            )
            lines.append(f"{report.status}: {report.path} ({detail})")
        owed = lake_outcome.get("pending", 0)
        waiting = f" ({owed} session(s) still owed to the lake)" if owed else ""
        lines.append(
            f"{len(written)} session(s) written to {root}; lake: {lake_outcome['state']}{waiting}"
        )
        sys.stdout.write("".join(f"{line}\n" for line in lines))
        if "hint" in lake_outcome:
            sys.stderr.write(f"  {lake_outcome['hint']}\n")
        for left_out in lake_outcome.get("refused", ()):
            sys.stderr.write(
                f"  REFUSED {left_out['corpus']}/{left_out['session_id']}: {left_out['reason']}\n"
            )
    else:
        emit_json(payload, fmt)
    # A failed lake write comes first: it leaves every stored session out of
    # the lake until something is done about it, and the output names each
    # refused document either way.
    if lake_outcome["state"] == LAKE_FAILED:
        raise SystemExit(EXIT_CODES["lake_unavailable"])
    if refused:
        raise SystemExit(EXIT_CODES["validation_error"])
    if lake_outcome.get("refused"):
        raise SystemExit(EXIT_CODES["sessions_refused"])


__all__ = [
    "DOCUMENT_GLOBS",
    "INGEST_CORPUS_NAME",
    "DocumentReport",
    "default_ingest_corpus_root",
    "discover_documents",
    "ingest",
    "ingest_documents",
    "reload_refusal",
]

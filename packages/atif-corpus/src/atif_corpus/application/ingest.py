# SPDX-License-Identifier: Apache-2.0

"""Store a session that arrived as an ATIF v2 document: the writer behind ``atif-sql ingest``.

materialize converts an agent's own transcripts and writes each session as an
ATIF v1 trajectory with its side artifacts. A document another producer wrote
has no transcript here to convert, so its sessions are stored as they
arrived: ``sessions/<id>/trajectory.atif.jsonl.zst``, one ATIF v2 trajectories
document per session, and the ``meta.json`` that marks the session complete.
There is no loss report, no edge list and no session events, because nothing
was converted.

The write is the one materialize makes: both files go into a staging
directory under ``<corpus_root>/.staging/`` and the directory is swapped into
place, so a reader sees the whole previous session or the whole new one.

A corpus written this way holds sessions from any producer, so its
``meta.agent`` is :data:`INGEST_AGENT` and not an agent's name. materialize
refuses a corpus whose ``meta.agent`` is not the agent it was started for,
which is what keeps a pass aimed at this corpus by mistake from marking every
session in it as removed.

atif-corpus may not import atif-duck, which reads documents through the ATIF
SDK. The composition root does the reading, splitting and upserting, and
hands each session here as text.

Sessions owed to the lake. A session is stored first and written to the lake
after, and the second step can be skipped (``--no-lake``), impossible (no
lake yet) or fail. The corpus keeps the same list materialize keeps for that,
``sink_pending.json`` (:func:`pending_sessions`, :func:`set_pending_sessions`):
a session is on it from before it is written until a lake write has taken it,
so a later run hands it over whether or not its document changed again.

Two runs into one corpus. A run reads a session's stored document, merges
what it was given into it, and writes it back; it reads the pending list,
adds to it, and writes that back. Two runs doing so at once would each undo
the other's write, so each does it under the corpus's ingest lock
(:func:`ingest_lock`), and reads both inside the lock.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from atif_corpus.application.materialize import read_sink_pending, write_sink_pending
from atif_corpus.domain.layout import (
    META_FILENAME,
    TRAJECTORY_DOCUMENT_FILENAME,
    CorpusLayout,
    stored_filename,
)
from atif_corpus.domain.session_id import session_id_rejection
from atif_corpus.infrastructure.atomic import (
    replace_dir_atomic,
    write_json_atomic,
    write_text_zstd_atomic,
)
from atif_corpus.infrastructure.locking import exclusive_lock

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping, Sequence

#: ``meta.agent`` of a session stored from a document, and the agent a corpus
#: of such sessions is registered under in the lake.
INGEST_AGENT: Final = "atif"

#: ``meta.json`` keys this writer adds beside the contract's.
META_DOCUMENT_SHA256: Final = "document_sha256"
META_SESSION_KEY: Final = "session_key"
META_SOURCES: Final = "ingested_from"


class InvalidIngestSessionError(ValueError):
    """A session id that must not become a corpus path."""


@dataclass(frozen=True, slots=True)
class IngestedSession:
    """One session to store: its directory name, its document, and where it came from."""

    #: The ``sessions/<session_id>/`` directory name. Checked against the
    #: session id boundary before it becomes a path.
    session_id: str
    #: The session's key in the documents it came from (its ``session_id``
    #: there, or its root ``trajectory_id``), which may differ from the
    #: directory name.
    session_key: str
    #: The ATIF v2 trajectories document, as NDJSON text.
    document: str
    #: What the document was built from, for ``meta.json``: one JSON object
    #: per source file.
    sources: tuple[Mapping[str, Any], ...] = field(default=())

    @property
    def document_sha256(self) -> str:
        """Hex sha256 of the document's bytes: what an unchanged session is recognized by."""
        return hashlib.sha256(self.document.encode("utf-8")).hexdigest()


def write_ingested_session(
    layout: CorpusLayout,
    session: IngestedSession,
    *,
    materialized_at: str,
    converter_version: str,
) -> None:
    """Write ``session``'s document and ``meta.json`` and swap them into ``sessions/<id>/``.

    Raises
    ------
    InvalidIngestSessionError
        ``session.session_id`` fails the session id boundary.
    """
    rejection = session_id_rejection(session.session_id)
    if rejection is not None:
        msg = f"session id {session.session_id!r} {rejection}"
        raise InvalidIngestSessionError(msg)
    staging = layout.staging_dir / f"{session.session_id}.tmp-{os.getpid()}"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    try:
        write_text_zstd_atomic(
            staging / stored_filename(TRAJECTORY_DOCUMENT_FILENAME), session.document
        )
        write_json_atomic(
            staging / META_FILENAME,
            {
                "session_id": session.session_id,
                "source_mtime_ns": None,
                "source_files": [],
                "converter_version": converter_version,
                "materialized_at": materialized_at,
                "agent": INGEST_AGENT,
                META_SESSION_KEY: session.session_key,
                META_DOCUMENT_SHA256: session.document_sha256,
                META_SOURCES: [dict(source) for source in session.sources],
            },
        )
        layout.sessions_dir.mkdir(parents=True, exist_ok=True)
        replace_dir_atomic(staging, layout.session_dir(session.session_id))
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


@contextlib.contextmanager
def ingest_lock(layout: CorpusLayout) -> Generator[None]:
    """Hold the corpus's ingest lock until the block ends, waiting while another run has it.

    What a run reads inside the block (a session's stored document, its
    ``meta.json``, the pending list) is what the last run to hold the lock
    left, and stays so until the block ends.
    """
    with exclusive_lock(layout.ingest_lock_path):
        yield


def stored_document_sha256(layout: CorpusLayout, session_id: str) -> str | None:
    """The digest ``meta.json`` records for a session's stored document, or ``None`` with none."""
    import json

    try:
        meta = json.loads(layout.meta_path(session_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    digest = meta.get(META_DOCUMENT_SHA256) if isinstance(meta, dict) else None
    return digest if isinstance(digest, str) else None


def pending_sessions(layout: CorpusLayout) -> tuple[str, ...]:
    """The sessions of the corpus that are stored and not yet written to the lake, oldest first."""
    return read_sink_pending(layout.sink_pending_path)


def set_pending_sessions(layout: CorpusLayout, session_ids: Sequence[str]) -> tuple[str, ...]:
    """Make ``session_ids`` the corpus's pending list, each id once, in order; return the list.

    An empty list removes the file. The file is only rewritten when the list
    changes.
    """
    owed = tuple(dict.fromkeys(session_ids))
    if owed != pending_sessions(layout):
        write_sink_pending(layout.sink_pending_path, owed)
    return owed


__all__ = [
    "INGEST_AGENT",
    "META_DOCUMENT_SHA256",
    "META_SESSION_KEY",
    "META_SOURCES",
    "IngestedSession",
    "InvalidIngestSessionError",
    "ingest_lock",
    "pending_sessions",
    "set_pending_sessions",
    "stored_document_sha256",
    "write_ingested_session",
]

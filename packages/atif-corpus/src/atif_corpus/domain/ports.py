# SPDX-License-Identifier: Apache-2.0

"""The ports materialization needs filled: a converter and, optionally, an artifact producer and a session sink.

atif-corpus may never import atif-converter or atif-duck (import-linter
independence contract), so both Protocols are typed to CONTRACT.md's artifact
shapes rather than to either package's internals. atif-cli adapts the real
converter to its port and wires no artifact producer; tests use
:class:`atif_corpus.infrastructure.fake_converter.FakeConverter` and a fake
producer of their own.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path


class EmptySourceError(Exception):
    """The session holds nothing to convert (no user or assistant record).

    Not a failure: the transcript is well-formed and simply empty, and it stays
    empty until something writes to it. An adapter translates its converter's
    own "empty" verdict into this so the use case can record the session as
    empty, keyed on its source mtimes, instead of retrying it every pass. Any
    OTHER exception is a real failure.
    """


@dataclass(frozen=True, slots=True)
class ArchivedSource:
    """One file of a session's raw source archive, as the converter wrote it.

    The compressed copy lives at ``<archive_dir>/<relative_path>.zst``;
    ``size`` and ``sha256`` describe the UNCOMPRESSED bytes, so a restore can
    prove it got the original back.
    """

    #: POSIX path relative to the main transcript's parent directory.
    relative_path: str
    #: Uncompressed size in bytes.
    size: int
    #: Hex sha256 of the uncompressed bytes.
    sha256: str


@dataclass(frozen=True, slots=True)
class BlobOutput:
    """One attachment's bytes, content-addressed, for the corpus blob store.

    ``sha256`` is the lowercase hex digest of ``data`` and ``extension`` the
    file extension its media type maps to (``png``, ``jpg``, ``pdf``, ``bin``);
    the writer validates both before either becomes part of a path.
    """

    sha256: str
    extension: str
    data: bytes


@dataclass(frozen=True, slots=True)
class ConversionOutput:
    """Everything one conversion yields that the corpus writes to disk.

    Shapes are the contract's, pre-serialized by the adapter:

    * ``trajectory_document`` — the session as one ATIF v2 trajectories
      document: the bytes of the NDJSON file, the ``meta`` record first. The
      writer stores them as they are (compressed), and reads none of them.
    * ``findings`` — the rule id of each thing the ATIF validator noted about
      the document below the severity that refuses it (a warning), one entry
      a finding. The writer records how many of each in ``meta.json`` and the
      pass reports the session. An adapter raises, instead of returning, for
      a document the validator calls an error.
    * ``loss_report_dict`` — ``LossReport.to_json()``-shaped dict.
    * ``edges_lines`` — one already-serialized JSON line per RAW record
      (uuid, parent_uuid, message_id, type, ts, is_sidechain,
      is_compact_summary, source_file, tool_use_ids), WITHOUT trailing
      newlines; the writer owns line termination.
    * ``events_lines`` — one already-serialized JSON line per kept
      NON-MESSAGE record (``session_events.jsonl``: seq, ts, event_type,
      subtype, uuid, parent_uuid, tool_use_id, is_sidechain, source_file,
      payload, payload_bytes, payload_truncated), same termination rule.
      Empty by default, so a converter that has none writes an empty file.
    * ``source_archive`` — the files the converter archived into the
      ``archive_dir`` it was handed (empty when it was handed none, or when
      the adapter does not archive). Every entry must exist on disk as
      ``<archive_dir>/<relative_path>.zst``; the use case checks that.
    * ``blobs`` — the inline attachments the converter replaced with a
      ``[image sha256:<hash> ...]`` placeholder, one per distinct hash. The
      writer stores each under ``<corpus_root>/blobs/`` BEFORE it publishes
      the session that references it.
    * ``sdk_version`` — the release of the official ``atif`` SDK that
      consolidated and validated the document, when the adapter used one.
      The writer records it in ``meta.json`` as ``atif_sdk_version``. It is
      provenance: the release is stamped into every canonical overlay the
      SDK's own table made, so two releases can give different bytes for one
      source, and this says which a stored document came from.
    """

    trajectory_document: bytes
    loss_report_dict: dict[str, Any]
    edges_lines: list[str]
    events_lines: list[str] = field(default_factory=list)
    source_archive: tuple[ArchivedSource, ...] = ()
    blobs: tuple[BlobOutput, ...] = ()
    findings: tuple[str, ...] = ()
    sdk_version: str | None = None


class ConverterPort(Protocol):
    """Anything that can turn one session JSONL into corpus artifacts.

    Implementations may raise any exception: the materialize use case
    records the failure against the session and continues — one broken
    transcript must never abort a corpus sync. :class:`EmptySourceError` is
    the one exception with its own meaning: the session is empty, not broken.
    """

    def convert(self, session_jsonl: Path, *, archive_dir: Path | None = None) -> ConversionOutput:
        """Convert one session (main JSONL + its side-files) to artifacts.

        With ``archive_dir``, also write a zstd copy of every source file of the
        session under it, named by its path relative to ``session_jsonl``'s
        parent plus ``.zst``, and list them in
        :attr:`ConversionOutput.source_archive`. The copy must be of the bytes
        the artifacts were built from; an adapter that cannot promise that
        should archive nothing rather than something else.
        """
        ...


class ArtifactProducer(Protocol):
    """Anything that writes EXTRA per-session artifacts beside the contract ones.

    The materialize use case calls :meth:`produce` once per session, inside
    the staged session directory, after ``trajectory.atif.jsonl`` /
    ``loss_report.json`` / ``edges.jsonl`` / ``session_events.jsonl`` are
    written (so a producer may read those staged files) and before
    ``meta.json`` is. Whatever the producer writes therefore publishes
    atomically with the contract artifacts (the whole directory is
    swapped into place) and is covered by the same completeness marker.

    The producer returns extra keys for ``meta.json``. They must not collide
    with the contract's own keys; the use case treats a collision as a
    programming error and fails the session.

    Implementations may raise any exception: the use case records the
    failure against the session, never publishes the staged directory, and
    retries the session next pass, exactly as it does for a converter
    failure.
    """

    def produce(
        self,
        session_dir: Path,
        *,
        session_id: str,
        document: bytes,
    ) -> Mapping[str, Any]:
        """Write extra artifacts for ``session_id`` into ``session_dir``; return meta extras.

        ``document`` is the session's ATIF v2 trajectories document, the bytes
        the writer has just stored.
        """
        ...


class SessionSink(Protocol):
    """Anything that keeps a copy of published sessions in step with the corpus.

    atif-cli plugs atif-duck's DuckLake writer in here. The materialize use
    case calls :meth:`sync_sessions` in the PARENT process only (never in a
    pool worker, so an implementation need not pickle), after every session
    in ``session_ids`` has been swapped into ``sessions/<id>/`` (or had its
    ``meta.json`` rewritten as source-removed), one batch at a time, in plan
    order.

    Returning normally means the copy now matches those sessions' published
    artifacts (an implementation with no copy to keep, say because none has
    been created yet, may simply return). Raising means it may not: the use
    case records every session of the batch, and every later batch, in
    ``<corpus_root>/sink_pending.json`` and hands them to the sink again next
    pass, so the copy never silently diverges from the corpus.
    """

    def sync_sessions(self, *, corpus_root: Path, agent: str, session_ids: Sequence[str]) -> None:
        """Make the copy's rows for ``session_ids`` equal their published artifacts."""
        ...

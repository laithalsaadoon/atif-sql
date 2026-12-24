# SPDX-License-Identifier: Apache-2.0

"""Read any ATIF document as ATIF v2 trajectory records, through the official SDK.

The lake's rows are built from the records of a v2 trajectories document
(:mod:`atif_duck.domain.spine_rows`). This module is the one place a document
becomes those records, and the official ``atif`` package does the reading:

* format detection, on the document's first line and never on its file name
  (``atif.detect_format``);
* decoding, with the reader behavior the specification asks for: an unknown
  record type is skipped, ``step`` records may be interleaved across
  trajectories, a line may be 16 MiB, and an integer may arrive as a decimal
  string (``atif.load_trajectories``);
* the upgrade of a v1 trajectory (``atif.upgrade_v1``) and the consolidation
  of an events document (``atif.consolidate``);
* validation (``atif.validate``);
* the built-in canonical action table (``atif.BuiltinActionNormalizer``).

None of those is reimplemented here. What this module adds is the chain of
normalizers (:class:`AtifSqlActionNormalizer`), which runs atif-sql's own rule
table around the SDK's and records which table produced an overlay, and the
two entry points:

* :func:`records_from_v1` is THE V1 INGESTION PATH: a v1 trajectory as a JSON
  object, through :mod:`atif_duck.domain.v1_bridge` and ``upgrade_v1``. The
  lake loader calls it for every session the converter wrote, and
  :func:`records_from_file` calls it for a v1 file from anywhere.
* :func:`records_from_file` reads a file of either major version and either
  v2 document type.

An overlay a producer already wrote is never replaced: the normalizers fill
``Action.canonical`` only where it is absent.

``atif`` is imported inside the functions. The package is on every query's
import path through :mod:`atif_duck`, and a query that reads the lake needs
neither it nor the pydantic models it loads.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from atif_duck.domain.canonical_gap import (
    ALIASES,
    BUILTIN_NORMALIZER_NAME,
    NORMALIZER_NAME,
    NORMALIZER_VERSION,
    gap_canonical,
    is_code_mode_agent,
    normalizer_stamp,
    override_canonical,
)
from atif_duck.domain.v1_bridge import embed_inlined_subagents, promote_v1_extras

if TYPE_CHECKING:
    from pathlib import Path

#: ``atif.detect_format`` kinds.
FORMAT_V1: Final = "v1_trajectory"
FORMAT_V2_TRAJECTORIES: Final = "v2_trajectories"
FORMAT_V2_EVENTS: Final = "v2_events"

#: The finding severity that refuses a document.
SEVERITY_ERROR: Final = "ERROR"

#: The reader's RAISED bounds, in bytes: what the lake's loader reads a
#: corpus's own stored documents under. The specification's floor for a line
#: is 16 MiB and the SDK's default for a document is 512 MiB; a long session
#: with hundreds of subagents can be larger than that as one document. The
#: line bound is the one the converter reads a transcript line under.
#:
#: A file from anywhere else is read under the SDK's own defaults unless the
#: caller raises them (``raised_limits``): a few megabytes of compressed
#: input can expand to whatever the bound allows, and every byte read is
#: then held as records.
MAX_LINE_BYTES: Final = 128 * 1024 * 1024
MAX_DOCUMENT_BYTES: Final = 8 * 1024 * 1024 * 1024

#: The first four bytes of a zstd frame.
_ZSTD_MAGIC: Final = b"\x28\xb5\x2f\xfd"
#: How much of a file is read, or decompressed, at a time while it is measured against its bound.
_READ_CHUNK_BYTES: Final = 4 * 1024 * 1024
#: How much compressed input is handed to the decompressor at a time while a
#: file's frames are checked for an end. Small, because the output of one
#: piece is held until the next.
_FRAME_CHECK_CHUNK_BYTES: Final = 64 * 1024


def _limits(*, raised: bool = True) -> Any:
    import atif

    if not raised:
        return atif.ReadLimits()
    return atif.ReadLimits(
        max_line_bytes=MAX_LINE_BYTES,
        max_document_bytes=MAX_DOCUMENT_BYTES,
        max_total_bytes=MAX_DOCUMENT_BYTES,
    )


#: What the ``trajectory_id`` of a v1 file that names neither itself nor its
#: session starts with; the rest is 32 hex digits of the file's sha256, so the
#: same file is the same trajectory every time it is read.
UNNAMED_PREFIX: Final = "atif-"


@dataclass(frozen=True, slots=True)
class DocumentFinding:
    """One diagnostic the SDK reported while reading, upgrading or validating a document."""

    rule_id: str
    severity: str
    message: str
    trajectory_id: str | None = None
    step_id: int | None = None

    def as_dict(self) -> dict[str, Any]:
        """The finding as a JSON object, absent members left out."""
        out: dict[str, Any] = {
            "rule_id": self.rule_id,
            "severity": self.severity,
            "message": self.message,
        }
        if self.trajectory_id is not None:
            out["trajectory_id"] = self.trajectory_id
        if self.step_id is not None:
            out["step_id"] = self.step_id
        return out


@dataclass(frozen=True, slots=True)
class LoadedDocument:
    """One document as v2 trajectory records, and what the SDK said on the way."""

    #: The records, the ``meta`` record first, each a JSON object.
    records: list[dict[str, Any]]
    #: What the source was: :data:`FORMAT_V1`, :data:`FORMAT_V2_TRAJECTORIES`
    #: or :data:`FORMAT_V2_EVENTS`.
    source_format: str
    #: The ``schema_version`` the source declared (``ATIF-v1.7``, ``ATIF-v2.0``).
    source_schema_version: str | None
    findings: tuple[DocumentFinding, ...] = ()

    @property
    def errors(self) -> tuple[DocumentFinding, ...]:
        """The findings that make the document unfit to load."""
        return tuple(f for f in self.findings if f.severity == SEVERITY_ERROR)


class DocumentRefusedError(Exception):
    """A document the SDK could not read, upgrade or validate."""

    def __init__(self, message: str, findings: tuple[DocumentFinding, ...] = ()) -> None:
        super().__init__(message)
        self.findings = findings


class DocumentUnreadableError(DocumentRefusedError):
    """A document file the reader could not read from disk.

    The operating system failed the read (no permission, no free file
    descriptor, an I/O error, a file removed between its listing and its
    read), so the reader never saw the document and nothing is known against
    it. To a caller that reads one file for a person it is a refusal like any
    other. A loader that holds rows for the session must not take it for one:
    the rows describe a document that may be as good as it was, and the read
    can succeed the next time (the lake's sync stops its batch). A loader
    that holds no rows for the session leaves it out, loads the rest, and
    reports it as unread (a rebuild into a fresh lake, a verify, a
    registration that reads no lake).
    """


#: The most of an SDK error's own text a refusal repeats.
_BRIEF_CHARS: Final = 240


def _brief(exc: BaseException) -> str:
    """``exc`` as one short line: its type, then the first line of what it says."""
    lines = str(exc).strip().splitlines()
    text = " ".join(lines[0].split()) if lines else ""
    if len(text) > _BRIEF_CHARS:
        text = f"{text[:_BRIEF_CHARS]}..."
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def _finding(raw: Any) -> DocumentFinding:
    severity = getattr(raw.severity, "value", raw.severity)
    return DocumentFinding(
        rule_id=str(raw.rule_id),
        severity=str(severity),
        message=str(raw.message),
        trajectory_id=raw.trajectory_id,
        step_id=raw.step_id,
    )


class AtifSqlActionNormalizer:
    """The chain of rule tables atif-sql types an action with, as one ``atif.ActionNormalizer``.

    In order, first answer wins: atif-sql's override rule, the SDK's built-in
    table, the built-in table again under an alias, atif-sql's gap rules
    (:mod:`atif_duck.domain.canonical_gap` says why the override runs first).
    The overlay it returns carries, in ``canonical.extensions``, the name and
    version of the table that produced it.

    ``agent_name`` is the ``agent.name`` of the trajectory whose actions the
    chain is typing. The override rule is one agent's, so a chain built
    without a name, or with another agent's, has no override at all.
    """

    def __init__(self, agent_name: str | None = None) -> None:
        import atif

        self._builtin = atif.BuiltinActionNormalizer()
        self._builtin_version = str(atif.__version__)
        self._agent_name = agent_name

    @property
    def overrides(self) -> bool:
        """True when this chain's agent has a rule that runs before the SDK's table."""
        return is_code_mode_agent(self._agent_name)

    def override(self, action: Any) -> Any:
        """The overlay atif-sql's override rule gives ``action``, stamped, or ``None``."""
        from atif.v2.canonical_actions import CanonicalAction

        arguments = dict(action.arguments) if isinstance(action.arguments, Mapping) else None
        overridden = override_canonical(action.name or "", arguments, agent_name=self._agent_name)
        if overridden is None:
            return None
        return self._stamped(
            CanonicalAction.model_validate(overridden), NORMALIZER_NAME, NORMALIZER_VERSION
        )

    def normalize(self, action: Any) -> Any:
        """The canonical overlay for ``action``, or ``None`` when no table knows the call."""
        from atif.v2.canonical_actions import CanonicalAction

        name = action.name or ""
        arguments = dict(action.arguments) if isinstance(action.arguments, Mapping) else None
        overridden = self.override(action)
        if overridden is not None:
            return overridden
        builtin = self._builtin.normalize(action)
        alias = ALIASES.get(name)
        if builtin is None and alias is not None:
            builtin = self._builtin.normalize(action.model_copy(update={"name": alias}))
        if builtin is not None:
            return self._stamped(builtin, BUILTIN_NORMALIZER_NAME, self._builtin_version)
        gap = gap_canonical(name, arguments)
        if gap is None:
            return None
        return self._stamped(
            CanonicalAction.model_validate(gap), NORMALIZER_NAME, NORMALIZER_VERSION
        )

    @staticmethod
    def _stamped(canonical: Any, name: str, version: str) -> Any:
        extensions: dict[str, dict[str, Any]] = dict(canonical.extensions or {})
        extensions.update(normalizer_stamp(name, version))
        canonical.extensions = extensions
        return canonical


def _agent_name(holder: Any) -> str | None:
    """``agent.name`` of a trajectory, given as a JSON object or as the SDK's model."""
    agent = holder.get("agent") if isinstance(holder, Mapping) else getattr(holder, "agent", None)
    name = agent.get("name") if isinstance(agent, Mapping) else getattr(agent, "name", None)
    return name if isinstance(name, str) else None


def _normalized(document: Any) -> Any:
    """``document`` with every action that has no canonical overlay given one, where a table knows it.

    The SDK hands a normalizer one action and never its trajectory, and
    atif-sql's override rule belongs to one agent, so each trajectory's
    actions are typed by a chain built for that trajectory's agent.

    The document is the one this module has just loaded and owns, so it is
    changed where it stands and never copied whole. An action that has an
    overlay is left as it is, which is every action of a document whose
    producer typed its own calls. An action that has none, and whose call
    the chain knows, is replaced by the SDK's own copy of it with the
    overlay set (``atif.normalize_action``); one no table knows is not
    copied either. What a session costs to load therefore grows with the
    calls that still need typing, not with the size of the document.
    """
    import atif

    for entry in document.trajectories:
        chain = AtifSqlActionNormalizer(_agent_name(entry.trajectory))
        for step in entry.steps:
            actions = step.actions
            if not actions:
                continue
            for index, action in enumerate(actions):
                if action.canonical is None and chain.normalize(action) is not None:
                    actions[index] = atif.normalize_action(action, chain)
    return document


def _dump_records(document: Any) -> list[dict[str, Any]]:
    """The document's records as JSON objects: what ``atif.dump_record`` writes, parsed.

    The SDK's writer checks a record (no lone surrogate, no non-finite
    number) and serializes it; reading those bytes back gives these objects.
    Here the same check runs and pydantic builds the objects directly, so a
    session is not also held as its serialized text. ``tests/test_atif_documents.py``
    holds the two equal over every document the loader's tests read.
    """
    from atif.v2.primitives import assert_model_json_serializable

    records: list[dict[str, Any]] = []
    for record in document.to_records():
        assert_model_json_serializable(record)
        records.append(record.model_dump(mode="json", exclude_none=True))
    return records


def _names_itself(trajectory: Mapping[str, Any]) -> bool:
    return any(
        isinstance(trajectory.get(key), str) and trajectory.get(key)
        for key in ("session_id", "trajectory_id")
    )


def records_from_v1(
    trajectory: Any,
    *,
    source_schema_version: str | None = None,
    fallback_trajectory_id: str | None = None,
) -> LoadedDocument:
    """THE V1 INGESTION PATH: an ATIF v1 trajectory, as a JSON object, to v2 records.

    Runs :func:`~atif_duck.domain.v1_bridge.embed_inlined_subagents`, the
    SDK's ``upgrade_v1`` with :class:`AtifSqlActionNormalizer`, then
    :func:`~atif_duck.domain.v1_bridge.promote_v1_extras`.

    ATIF v1 lets a trajectory state neither a ``session_id`` nor a
    ``trajectory_id``, and ATIF v2 needs a ``trajectory_id``: the migration
    reference leaves it to the caller. ``fallback_trajectory_id`` is what such
    a trajectory is given (the lake loader passes the session's directory
    name); the SDK records that the v1 document had none.

    A session is held several times over on the way: as the JSON object, as
    the SDK's v1 model, as its v2 document, and as the records. Each form is
    let go as soon as the next one exists, so a caller that hands over its
    only reference to ``trajectory`` (the lake loader does) has the object
    freed before the v2 document is built.

    Raises
    ------
    DocumentRefusedError
        The value is not a JSON object, is not a v1 trajectory the SDK's
        model accepts, or the SDK could not upgrade it or write its records.
    """
    import atif
    from atif.v1 import Trajectory as V1Trajectory

    if not isinstance(trajectory, Mapping):
        msg = f"not an ATIF v1 trajectory: a JSON {type(trajectory).__name__}, not an object"
        raise DocumentRefusedError(msg)
    findings: list[DocumentFinding] = []
    declared = trajectory.get("schema_version")
    trajectory_id = None if _names_itself(trajectory) else fallback_trajectory_id
    # One chain for the whole document: an embedded subagent's actions are
    # typed under the root's agent, which is the agent the converter gives
    # every subagent it inlines.
    normalizer = AtifSqlActionNormalizer(_agent_name(trajectory))
    try:
        prepared = embed_inlined_subagents(trajectory)
        del trajectory
        model = V1Trajectory.model_validate(prepared)
        del prepared
        document = atif.upgrade_v1(
            model,
            trajectory_id=trajectory_id,
            normalizer=normalizer,
            on_finding=lambda raw: findings.append(_finding(raw)),
        )
        del model
        # The SDK's writer raises a plain ValueError for text it cannot
        # encode (a lone UTF-16 surrogate); a pydantic error is one too.
        records = _dump_records(document)
    except (atif.AtifError, ValueError) as exc:
        msg = f"not an ATIF v1 trajectory the SDK can upgrade: {_brief(exc)}"
        raise DocumentRefusedError(msg, tuple(findings)) from exc
    del document
    return LoadedDocument(
        records=promote_v1_extras(records),
        source_format=FORMAT_V1,
        source_schema_version=source_schema_version
        or (declared if isinstance(declared, str) else None),
        findings=tuple(findings),
    )


def _zstd_frames_end(path: Path) -> bool:
    """True when the zstd file at ``path`` is whole frames: its last frame ends where the file does.

    The decompressor returns what a cut-off frame held without a word, and
    only some frames record how much they hold, so each frame is followed to
    its end marker. What is decompressed on the way is let go piece by piece.
    """
    import zstandard

    decompressor = zstandard.ZstdDecompressor()
    frame = decompressor.decompressobj()
    open_frame = False
    with path.open("rb") as raw:
        while piece := raw.read(_FRAME_CHECK_CHUNK_BYTES):
            data = piece
            while data:
                frame.decompress(data)
                if frame.eof:
                    data = frame.unused_data
                    frame = decompressor.decompressobj()
                    open_frame = False
                else:
                    data = b""
                    open_frame = True
    return not open_frame


def read_document_bytes(path: Path, *, raised_limits: bool = True) -> bytes:
    """A document file's bytes, zstd frames decompressed, and never more than the reader's bound.

    The SDK reads plain and gzipped documents and bounds what a gzip stream
    expands to. It does not read zstd, which is how this project stores a
    document (``trajectory.atif.jsonl.zst``), so a file that starts with a
    zstd frame is decompressed here, under the same bound: the smaller of
    the SDK's bound on one document and its bound on a whole read, which is
    what its own reader stops at. A file of several frames is their contents
    in order, as it is for the zstd tool. The file is read a
    chunk at a time and the read stops one byte past the bound, so a file
    larger than the reader would accept is refused before it is held whole.

    Raises
    ------
    DocumentUnreadableError
        The operating system failed the read. A :class:`DocumentRefusedError`,
        so a caller that makes no difference between the two catches both.
    DocumentRefusedError
        The file was read and is zstd that does not decode, zstd whose last
        frame is cut off, or larger than the bound.
    """
    import zstandard

    limits = _limits(raised=raised_limits)
    bound = min(int(limits.max_document_bytes), int(limits.max_total_bytes))
    chunks: list[bytes] = []
    size = 0
    try:
        with path.open("rb") as raw:
            compressed = raw.read(len(_ZSTD_MAGIC)) == _ZSTD_MAGIC
            raw.seek(0)
            stream: Any = (
                zstandard.ZstdDecompressor().stream_reader(raw, read_across_frames=True)
                if compressed
                else raw
            )
            while size <= bound:
                chunk = stream.read(min(_READ_CHUNK_BYTES, bound + 1 - size))
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
        if size > bound:
            raising = (
                "" if raised_limits else "; --raise-limits reads it under the lake loader's bounds"
            )
            msg = f"{path.name}: larger than the reader's bound of {bound} bytes{raising}"
            raise DocumentRefusedError(msg)
        if compressed and not _zstd_frames_end(path):
            msg = (
                f"{path.name}: an incomplete zstd frame: the file ends before its last frame "
                f"does, {size} bytes in"
            )
            raise DocumentRefusedError(msg)
    except zstandard.ZstdError as exc:
        msg = f"{path.name}: {_brief(exc)}"
        raise DocumentRefusedError(msg) from exc
    except OSError as exc:
        msg = f"{path.name}: {_brief(exc)}"
        raise DocumentUnreadableError(msg) from exc
    return b"".join(chunks)


def records_from_bytes(
    data: bytes, *, name: str = "document", raised_limits: bool = True
) -> LoadedDocument:
    """Any ATIF document as v2 trajectory records: either major version, either v2 document type.

    A v1 trajectory goes through :func:`records_from_v1`. A v2 events document
    is consolidated by the SDK. A v2 trajectories document is read as it is.
    In every case an action with no canonical overlay is given one where a
    rule table knows the call. ``name`` only labels the error.

    ``raised_limits`` picks the reader's bounds: the raised ones the lake's
    loader reads a corpus under (the default), or the SDK's own for a file
    from anywhere else.

    Raises
    ------
    DocumentRefusedError
        The SDK could not detect, decode, upgrade or consolidate the document.
    """
    import io

    import atif

    findings: list[DocumentFinding] = []

    def collect(raw: Any) -> None:
        findings.append(_finding(raw))

    try:
        limits = _limits(raised=raised_limits)
        detected = atif.detect_format(io.BytesIO(data), limits=limits)
        if detected.kind == FORMAT_V1:
            loaded = atif.load(io.BytesIO(data), on_finding=collect, limits=limits)
            trajectory = json.loads(loaded.model_dump_json(exclude_none=True))
        else:
            document = atif.load_trajectories(io.BytesIO(data), on_finding=collect, limits=limits)
            document = _normalized(document)
            return LoadedDocument(
                records=_dump_records(document),
                source_format=str(detected.kind),
                source_schema_version=detected.schema_version,
                findings=tuple(findings),
            )
    except (atif.AtifError, ValueError) as exc:
        msg = f"{name}: not an ATIF document the SDK can read: {_brief(exc)}"
        raise DocumentRefusedError(msg, tuple(findings)) from exc
    upgraded = records_from_v1(
        trajectory,
        source_schema_version=detected.schema_version,
        fallback_trajectory_id=f"{UNNAMED_PREFIX}{hashlib.sha256(data).hexdigest()[:32]}",
    )
    return LoadedDocument(
        records=upgraded.records,
        source_format=FORMAT_V1,
        source_schema_version=upgraded.source_schema_version,
        findings=(*findings, *upgraded.findings),
    )


def records_from_file(path: Path, *, raised_limits: bool = True) -> LoadedDocument:
    """:func:`records_from_bytes` over the file at ``path`` (:func:`read_document_bytes`).

    Raises
    ------
    DocumentRefusedError
        The file could not be read, or the SDK refused what it holds.
    """
    data = read_document_bytes(path, raised_limits=raised_limits)
    return records_from_bytes(data, name=path.name, raised_limits=raised_limits)


def validate_bytes(data: bytes, *, raised_limits: bool = True) -> tuple[DocumentFinding, ...]:
    """Every finding the SDK's validator has for a document's bytes, as they are on disk.

    A document the validator cannot read at all is one finding of severity
    :data:`SEVERITY_ERROR`, never an exception: the caller is asking what is
    wrong with a document, and "it cannot be read" is an answer.
    """
    import atif

    try:
        limits = _limits(raised=raised_limits)
        return tuple(_finding(raw) for raw in atif.validate_bytes(data, limits=limits))
    except (atif.AtifError, ValueError) as exc:
        return (
            DocumentFinding(
                rule_id="unreadable", severity=SEVERITY_ERROR, message=type(exc).__name__
            ),
        )


def validate_records(records: list[dict[str, Any]]) -> tuple[DocumentFinding, ...]:
    """Every finding the SDK's validator has for ``records`` written as one v2 document."""
    import atif

    payload = b"".join(
        json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        for record in records
    )
    return tuple(_finding(raw) for raw in atif.validate_bytes(payload, limits=_limits()))


__all__ = [
    "FORMAT_V1",
    "FORMAT_V2_EVENTS",
    "FORMAT_V2_TRAJECTORIES",
    "MAX_DOCUMENT_BYTES",
    "MAX_LINE_BYTES",
    "SEVERITY_ERROR",
    "UNNAMED_PREFIX",
    "AtifSqlActionNormalizer",
    "DocumentFinding",
    "DocumentRefusedError",
    "DocumentUnreadableError",
    "LoadedDocument",
    "read_document_bytes",
    "records_from_bytes",
    "records_from_file",
    "records_from_v1",
    "validate_bytes",
    "validate_records",
]

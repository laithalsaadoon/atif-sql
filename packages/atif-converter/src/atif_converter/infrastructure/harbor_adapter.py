# SPDX-License-Identifier: Apache-2.0

"""The Claude Code conversion seam: our converter in, a validated ATIF dict out.

The ATIF validator and data classes are harbor's, vendored as
:mod:`atif_converter.domain.atif` (the module keeps its historical name; harbor
itself isn't a runtime dependency). The raw-JSONL -> ``Trajectory`` conversion
is ours, in :mod:`atif_converter.domain.claude_code_conversion` via
:mod:`atif_converter.infrastructure.claude_code_converter`, ported from harbor
and held to parity with harbor 0.28.0 by the oracle in this package's tests.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger

if TYPE_CHECKING:
    from atif_converter.domain.atif import Trajectory

from atif_converter.domain.blobs import Blob
from atif_converter.domain.errors import (
    ConversionError,
    EmptySessionError,
    InvalidSessionInput,
)
from atif_converter.infrastructure.raw_records import (
    LoadedSession,
    is_transcript_name,
    load_session,
)


@dataclass(frozen=True, slots=True)
class ConversionResult:
    """Output of one conversion: trajectory dict + validation verdict.

    ``convert_session`` returns the raw harbor output (``edges_lines`` and
    ``events_lines`` empty); ``convert_and_audit`` returns the ENRICHED
    trajectory plus the ready-to-write edges.jsonl and session_events.jsonl
    lines derived from the raw records, and the inline attachments it lifted
    out of the trajectory (``blobs``, one per distinct content hash) for the
    corpus to store.
    """

    trajectory: dict[str, Any]
    validation_errors: tuple[str, ...]
    edges_lines: tuple[str, ...] = ()
    #: session_events.jsonl lines (:mod:`atif_converter.domain.session_events`).
    events_lines: tuple[str, ...] = ()
    blobs: tuple[Blob, ...] = ()

    @property
    def is_valid(self) -> bool:
        """True when the ATIF ``TrajectoryValidator`` accepted the trajectory."""
        return not self.validation_errors


def require_transcript_file(path: Path, *, compressed_ok: bool = False) -> None:
    """Refuse anything that is not an existing ``.jsonl`` transcript.

    ``compressed_ok`` also admits ``.jsonl.zst``, the form Codex stores a cold
    rollout in. Claude Code writes no such file, so its use case leaves it off.

    Called at the TOP of each use case, before the fingerprint snapshot: the
    snapshot stats every discovered file, so a path that does not exist reached
    ``OSError`` from inside the snapshot and surfaced as an uncaught
    ``FileNotFoundError`` — exit 1 from the CLI, indistinguishable from a crash
    — instead of the terminal input verdict the caller can act on.

    Raises
    ------
        InvalidSessionInput: the path is absent, or not a ``.jsonl`` file.
    """
    if not is_transcript_name(path, compressed_ok=compressed_ok) or not path.is_file():
        forms = " (.jsonl, or .jsonl.zst for a compressed Codex rollout)" if compressed_ok else ""
        msg = f"not a session JSONL file{forms}: {path}"
        raise InvalidSessionInput(msg)


def validate_trajectory(trajectory: dict[str, Any]) -> tuple[str, ...]:
    """Run the ATIF ``TrajectoryValidator``; return its errors (empty = valid).

    Used to re-validate after the enrichment pass mutates ``extra`` fields
    (contract: TrajectoryValidator MUST pass post-enrichment).
    """
    from atif_converter.domain.atif.trajectory_validator import (
        TrajectoryValidator,
    )

    validator = TrajectoryValidator()
    ok = validator.validate(trajectory)
    return () if ok else tuple(str(e) for e in validator.errors)


def read_session(session_jsonl: Path, *, compressed_ok: bool = False) -> LoadedSession:
    """Read one session's files once, fingerprinted and parsed in the same pass.

    The reader half of the seam: :func:`convert_loaded_session` converts what
    this returns, and the use case audits the same records, so the files are
    read once for everything. A transcript that is not UTF-8 is classified as
    a ``ConversionError`` here, as it was when the converter did its own read,
    so a materialize pass records one per-session failure and continues.

    Raises
    ------
        InvalidSessionInput: ``session_jsonl`` is not an existing ``.jsonl`` file
            (or, with ``compressed_ok``, ``.jsonl.zst``).
        ConversionError: a discovered file is not UTF-8, or a compressed one is
            damaged or decodes past the reader's bound.
    """
    require_transcript_file(session_jsonl, compressed_ok=compressed_ok)
    try:
        return load_session(session_jsonl)
    except UnicodeDecodeError as exc:
        msg = f"conversion failed for {session_jsonl}"
        raise ConversionError(msg) from exc


def _result_from(trajectory: Trajectory | None, session_jsonl: Path) -> ConversionResult:
    """Validate a converted trajectory into the seam's result, or raise on ``None``."""
    if trajectory is None:
        msg = f"no convertible events in {session_jsonl}"
        raise EmptySessionError(msg)

    trajectory_dict: dict[str, Any] = trajectory.model_dump(mode="json", exclude_none=True)

    errors = validate_trajectory(trajectory_dict)
    if errors:
        logger.warning("trajectory for {} failed validation: {}", session_jsonl, errors)

    return ConversionResult(trajectory=trajectory_dict, validation_errors=errors)


def convert_loaded_session(
    loaded: LoadedSession,
    *,
    include_subagents: bool = True,
) -> ConversionResult:
    """Convert an already-read Claude Code session into a validated ATIF trajectory.

    The records are :func:`read_session`'s; nothing is read from disk here.

    Raises
    ------
        EmptySessionError: the converter found no convertible events.
        ConversionError: any unexpected failure inside the converter.
    """
    from atif_converter.infrastructure.claude_code_converter import (
        convert_loaded_claude_code_session,
    )

    session_jsonl = loaded.snapshot.session_jsonl
    try:
        trajectory = convert_loaded_claude_code_session(loaded, include_subagents=include_subagents)
    except (
        Exception
    ) as exc:  # the converter is a port of untyped upstream code; classify at the seam
        msg = f"conversion failed for {session_jsonl}"
        raise ConversionError(msg) from exc
    return _result_from(trajectory, session_jsonl)


def convert_session(
    session_jsonl: Path,
    *,
    include_subagents: bool = True,
) -> ConversionResult:
    """Convert one Claude Code session JSONL into a validated ATIF trajectory.

    Reads the session and its side files through our converter and validates
    the result with the ATIF ``TrajectoryValidator``. The use case goes through
    :func:`read_session` + :func:`convert_loaded_session` instead so the audit
    shares the read; this is the plain path for a caller that wants the
    trajectory alone.

    Raises
    ------
        InvalidSessionInput: ``session_jsonl`` is not an existing ``.jsonl`` file.
        EmptySessionError: the converter found no convertible events.
        ConversionError: any unexpected failure inside the converter.
    """
    from atif_converter.infrastructure.claude_code_converter import convert_claude_code_session

    require_transcript_file(session_jsonl)

    try:
        trajectory = convert_claude_code_session(session_jsonl, include_subagents=include_subagents)
    except (
        Exception
    ) as exc:  # the converter is a port of untyped upstream code; classify at the seam
        msg = f"conversion failed for {session_jsonl}"
        raise ConversionError(msg) from exc
    return _result_from(trajectory, session_jsonl)

# SPDX-License-Identifier: Apache-2.0

"""atif-sql's converters as adapters of the official ``atif`` SDK.

The SDK finds adapters in the ``atif.adapters`` entry-point group, and the
``atif-sql`` distribution registers two there: ``atif-sql-claude-code`` and
``atif-sql-codex``. So
``atif convert --from atif-sql-claude-code <session.jsonl> -o out.atif.jsonl``
runs this package's emitter, and a caller can switch between this adapter and
the SDK's built-in one by name. The names cannot be taken for the built-ins:
the SDK matches a plugin to a built-in format when the plugin's name equals it
or starts with it and a dash.

WHAT AN ADAPTER WRITES is the ATIF v2 trajectories document (``atif@2.0``),
the one ``atif-sql materialize`` stores for the session: the SDK's
consolidation of the emitter's events, with a canonical overlay on every call
a rule table knows, ``meta.create_time`` taken from the session's last record,
and each exit code and working directory placed in the overlay that has a
field for it. Both adapters are path importers that declare that format, so
when the target is ``atif@2.0`` and the output is a file (``-o``), the SDK has
the adapter write the destination itself and the file is the stored document
byte for byte.

A document the validator has an ERROR for is one the corpus refuses to store,
and the adapter refuses it the same way. A WARNING leaves a valid document:
it is written, and the finding is returned to the SDK, whose command line
prints it. Every failure of the converter is raised as the SDK's
``AtifError``, which that command line prints as one line.

WHAT STILL DIFFERS, each because of how the SDK calls an adapter:

* Standard output (``atif convert`` with no ``-o``), ``--self-contained``,
  ``normalizer=`` and a target other than ``atif@2.0`` go through the SDK's
  own document model: it loads what the adapter wrote, under its default
  read limits, and writes it again. The records are the stored document's;
  the bytes are the SDK's serialization of them. A ``normalizer=`` the
  caller passes replaces each overlay it has an answer for.
* ``--to atif-e@2.0`` and ``--events-out`` are refused by the SDK, which
  takes an events document only from an adapter that declares one.
  ``atif-sql convert <transcript> --to atif-events`` writes it.
* ``ConvertOptions`` is not applied: the session and trajectory ids, the
  model and the agent version come from the session, and ``normalize=False``
  does not remove the overlays, which are part of the stored document.
* Given a stream, the SDK copies the one file into a temporary directory and
  hands the adapter the copy. A Claude Code session is its main transcript
  and the directory of subagent transcripts beside it, so the adapter reads
  the file the SDK's ``filename`` hint names when that file has the copy's
  bytes. Standard input has no such file, and a Claude Code session read
  from it is converted without its subagents.

A Codex rollout may be zstd-compressed, which is why it too is read by path
and not from an anonymous byte stream.

This module imports nothing from the SDK: the result and the error it hands
back are made by :mod:`atif_converter.infrastructure.atif_sdk`.
"""

from __future__ import annotations

import filecmp
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, override

from atif_converter.domain.errors import DomainError
from atif_converter.domain.v2 import ADAPTER_CLAUDE_CODE, ADAPTER_CODEX

if TYPE_CHECKING:
    from atif_converter.application.v2_conversion import V2Conversion

_TRAJECTORIES_FORMAT = "atif@2.0"
_DISTRIBUTIONS = ("atif-sql", "atif-converter")
#: The most findings a refusal's message lists.
_LISTED_FINDINGS = 5


def _version() -> str:
    for name in _DISTRIBUTIONS:
        try:
            return metadata.version(name)
        except metadata.PackageNotFoundError:
            continue
    return "0.0.0"


def _reason(error: BaseException) -> str:
    """``error`` and the errors it was raised from, as one line."""
    parts: list[str] = []
    current: BaseException | None = error
    while current is not None:
        text = " ".join(str(current).split())
        if text and text not in parts:
            parts.append(text)
        current = current.__cause__
    return ": ".join(parts) or type(error).__name__


def _session_file(source: Path, options: Any) -> Path:
    """The file to convert: ``source``, or the original the SDK copied it from.

    The SDK's ``filename`` hint names the file a stream was opened on. When
    that is another file with the same bytes, ``source`` is the SDK's
    temporary copy of it, and the original is the one with the session's
    other files beside it.
    """
    hint = getattr(options, "filename", None)
    if not isinstance(hint, str) or not hint:
        return source
    named = Path(hint)
    try:
        if (
            named.is_file()
            and not named.samefile(source)
            and filecmp.cmp(named, source, shallow=False)
        ):
            return named
    except OSError:
        pass
    return source


class _SessionAdapter:
    """What the two adapters share: write the document the corpus stores for the session."""

    format: ClassVar[str]
    label: ClassVar[str]
    description: ClassVar[str]
    supported_versions: ClassVar[str | None] = None
    emits_format: ClassVar[str] = _TRAJECTORIES_FORMAT

    @property
    def version(self) -> str:
        """The version of the distribution this adapter ships in."""
        return _version()

    def _convert(self, source: Path) -> V2Conversion:
        raise NotImplementedError

    def import_path(self, source: Path, destination: Path, *, options: Any = None) -> Any:
        """Convert the session at ``source`` and write its ATIF v2 trajectories document to ``destination``.

        ``options`` is the SDK's ``ConvertOptions``. Only its ``filename`` is
        read, to find the session a stream was opened on; the ids, the model
        and the agent version come from the session itself.

        Raises
        ------
        atif.AtifError
            The session cannot be converted, or the validator has an ERROR
            for the document. Nothing is written.
        """
        from atif_converter.infrastructure.atif_sdk import adapter_failure, adapter_result

        try:
            conversion = self._convert(_session_file(Path(source), options))
        except DomainError as error:
            raise adapter_failure(_reason(error)) from error
        errors = conversion.errors
        if errors:
            listed = "; ".join(errors[:_LISTED_FINDINGS])
            more = len(errors) - _LISTED_FINDINGS
            suffix = f"; and {more} more" if more > 0 else ""
            message = f"the ATIF validator refuses the converted document: {listed}{suffix}"
            raise adapter_failure(message)
        Path(destination).write_bytes(conversion.trajectories_document)
        return adapter_result(
            records_written=conversion.trajectories_document.count(b"\n"),
            from_format=self.format,
            to_format=_TRAJECTORIES_FORMAT,
            findings=conversion.findings,
        )


class ClaudeCodeSessionAdapter(_SessionAdapter):
    """A Claude Code session (its transcript and its subagents' transcripts) to its stored document."""

    format: ClassVar[str] = ADAPTER_CLAUDE_CODE
    label: ClassVar[str] = "Claude Code (atif-sql)"
    description: ClassVar[str] = (
        "Claude Code session transcripts, each with its subagent transcripts as one unit."
    )

    @override
    def _convert(self, source: Path) -> V2Conversion:
        from atif_converter.application.emit_claude_code import emit_claude_code_v2

        conversion, _loss_report = emit_claude_code_v2(source)
        return conversion


class CodexRolloutAdapter(_SessionAdapter):
    """A Codex rollout, plain or zstd-compressed, to its stored document."""

    format: ClassVar[str] = ADAPTER_CODEX
    label: ClassVar[str] = "Codex (atif-sql)"
    description: ClassVar[str] = "Codex rollout files, plain or zstd-compressed."

    @override
    def _convert(self, source: Path) -> V2Conversion:
        from atif_converter.application.emit_codex import emit_codex_v2

        conversion, _loss_report = emit_codex_v2(source)
        return conversion


__all__ = ["ClaudeCodeSessionAdapter", "CodexRolloutAdapter"]

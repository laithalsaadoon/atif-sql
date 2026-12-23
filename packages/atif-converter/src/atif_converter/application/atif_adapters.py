# SPDX-License-Identifier: Apache-2.0

"""atif-sql's converters as adapters of the official ``atif`` SDK.

The SDK finds adapters in the ``atif.adapters`` entry-point group, and this
package registers two there (the root ``pyproject.toml``):
``atif-sql-claude-code`` and ``atif-sql-codex``. So
``atif convert --from atif-sql-claude-code <session.jsonl> out.atif.jsonl``
runs this package's emitter and the SDK's own consolidation, and a caller can
switch between this adapter and the SDK's built-in one by name. The names
cannot be taken for the built-ins: the SDK matches a plugin to a built-in
format when the plugin's name equals it or starts with it and a dash.

Both adapters are path importers. A Claude Code session is its main
transcript and the directory of subagent transcripts beside it, read as one
unit, and a Codex rollout may be zstd-compressed, so neither can be read from
an anonymous byte stream. What an adapter writes is the events document; the
SDK consolidates it.
"""

from __future__ import annotations

from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, override

from atif_converter.domain.v2 import ADAPTER_CLAUDE_CODE, ADAPTER_CODEX

if TYPE_CHECKING:
    from atif_converter.application.v2_conversion import V2Conversion

_EVENTS_FORMAT = "atif-e@2.0"
_DISTRIBUTIONS = ("atif-sql", "atif-converter")


def _version() -> str:
    for name in _DISTRIBUTIONS:
        try:
            return metadata.version(name)
        except metadata.PackageNotFoundError:
            continue
    return "0.0.0"


class _SessionAdapter:
    """What the two adapters share: write the emitter's events document to the destination."""

    format: ClassVar[str]
    label: ClassVar[str]
    description: ClassVar[str]
    supported_versions: ClassVar[str | None] = None
    emits_format: ClassVar[str] = _EVENTS_FORMAT

    @property
    def version(self) -> str:
        """The version of the distribution this adapter ships in."""
        return _version()

    def _convert(self, source: Path) -> V2Conversion:
        raise NotImplementedError

    def import_path(self, source: Path, destination: Path, *, options: Any = None) -> Any:
        """Convert the session at ``source`` and write its ATIF v2 events document to ``destination``.

        ``options`` is the SDK's ``ConvertOptions``. The session and trajectory
        ids come from the session itself, so the two id options are not read.
        """
        del options
        from atif.adapters import ConvertResult

        conversion = self._convert(Path(source))
        Path(destination).write_bytes(conversion.events_document)
        return ConvertResult(
            records_written=conversion.events_document.count(b"\n"),
            from_format=self.format,
            to_format=_EVENTS_FORMAT,
        )


class ClaudeCodeSessionAdapter(_SessionAdapter):
    """A Claude Code session (its transcript and its subagents' transcripts) to ATIF v2 events."""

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
    """A Codex rollout, plain or zstd-compressed, to ATIF v2 events."""

    format: ClassVar[str] = ADAPTER_CODEX
    label: ClassVar[str] = "Codex (atif-sql)"
    description: ClassVar[str] = "Codex rollout files, plain or zstd-compressed."

    @override
    def _convert(self, source: Path) -> V2Conversion:
        from atif_converter.application.emit_codex import emit_codex_v2

        conversion, _loss_report = emit_codex_v2(source)
        return conversion


__all__ = ["ClaudeCodeSessionAdapter", "CodexRolloutAdapter"]

# SPDX-License-Identifier: Apache-2.0

"""The port-adapter seam: atif-converter's real converters behind atif-corpus's port.

atif-corpus may never import atif-converter (import-linter independence
contract), so its materialize use case is written against
:class:`atif_corpus.domain.ports.ConverterPort`. This module — living in the
one package allowed to import both — adapts the converter's ATIF v2 use cases,
:func:`atif_converter.application.emit_claude_code.emit_claude_code_v2`
(Claude Code) and :func:`atif_converter.application.emit_codex.emit_codex_v2`
(Codex CLI), to that port.

ONE PORT, TWO AGENTS. The port takes a path and returns contract-shaped
artifacts, and that is all materialization needs to know: which agent wrote the
transcript changes which use case runs, not what comes back. So the agent is
chosen once, here, when the adapter is constructed — a corpus root holds one
agent's sessions by construction, so no per-session dispatch is needed and a
mixed pass is not a state this seam can reach.

THE AGENT ARGUMENT IS NORMALIZED BY VALUE, and that is load-bearing rather than
defensive. ``AgentSource`` is a deliberate TWIN: atif-converter has one copy and
atif-corpus has another, because the independence contract forbids either from
importing the other. Two enum classes with equal values are still two classes,
so ``settings.agent is AgentSource.CODEX`` is FALSE when ``settings`` came from
atif-corpus — which silently routed a Codex pass into the Claude Code converter
until this seam started converting the value instead of comparing the object.

Mapping decisions (V2Conversion -> ConversionOutput):

* ``trajectory_document`` <- ``V2Conversion.trajectories_document``: the
  session as one ATIF v2 trajectories document, the bytes the official SDK
  consolidated from the converter's events. The corpus stores them as they
  are. The events document is not stored: it is a function of the archived
  source, and ``atif-sql export --to atif-events`` makes it again.
* ``findings``         <- the rule id of each finding of
  ``V2Conversion.findings`` below the severity that refuses a document.
* ``loss_report_dict`` <- ``LossReport.to_json()`` (the contract's
  loss_report.json shape, enum members flattened to strings). The document
  carries the same report as an ``extension`` record.
* ``edges_lines``      <- ``V2Conversion.edges_lines`` (already-serialized
  JSON lines derived from the RAW records, per the contract; the writer owns
  line termination).
* ``events_lines``     <- ``V2Conversion.events_lines`` (session_events.jsonl,
  same serialization and termination rules as the edges).
* ``blobs``            <- ``V2Conversion.blobs`` (the inline attachments the
  converter replaced with placeholders), one ``BlobOutput`` per content hash.
* ``source_archive``   <- the files a
  :class:`~atif_converter.infrastructure.source_archive.SourceArchiveWriter`
  wrote into ``archive_dir`` while the use case re-verified its input, so the
  archive holds the parsed bytes and costs no extra open of a transcript.
* ``sdk_version``      <- the release of the ``atif`` SDK this process runs,
  the one that consolidated and validated the document and whose name is
  stamped into its built-in canonical overlays. ``meta.json`` records it as
  ``atif_sdk_version``.
* ``EmptySessionError`` -> :class:`atif_corpus.domain.ports.EmptySourceError`:
  the port's "nothing to convert" verdict, which materialize records instead
  of retrying every pass.

Validation posture. The SDK validates the document it consolidated, and the
adapter reads its verdict the way ``atif validate`` does. A finding at ERROR
severity means the document is not valid ATIF: the adapter raises
:class:`DocumentFindingsError` rather than returning it, and the materialize
use case records the failure against the session and continues (its
documented port contract), so one invalid document degrades to a per-session
failure line instead of a stored artifact no reader should trust. A finding at
WARNING severity leaves a valid document: it is stored, the rule is recorded
in the session's ``meta.json`` and the pass names the session. Storing it is
what keeps a WARNING rule a later SDK release adds from stopping every new
session. An events stream the SDK cannot consolidate at all raises the
converter's ``ConsolidationError``, a ``DomainError`` like any other
conversion failure.

A LATER SDK RELEASE. The converter requires one release of the SDK, the one
the conformance oracle was run against, and a release of atif-sql moves it.
The verdict is always the installed release's. A release that adds an ERROR
rule refuses, from then on, each session whose document trips it, and that
is the posture on purpose: the corpus holds only documents the SDK that
reads them calls valid, and a refusal loses nothing. The session is named
under ``failed`` with the rule, the generation an earlier pass stored stays
in place and readable, the source is untouched, and every later pass tries
again, so the session converts as soon as the emitter or the SDK is
corrected. Which release judged a stored document is in its ``meta.json``.

NOTE: importing this module imports the converter's use cases, so it must
only be imported inside command bodies — never at ``atif_cli.app`` module top
(pinned by the lean-import test).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from atif_converter.application.emit_claude_code import emit_claude_code_v2
from atif_converter.application.emit_codex import emit_codex_v2
from atif_converter.domain.agents import DEFAULT_AGENT, AgentSource
from atif_converter.domain.errors import ConversionError, EmptySessionError
from atif_converter.infrastructure.atif_sdk import sdk_version
from atif_converter.infrastructure.source_archive import SourceArchiveWriter
from atif_corpus.domain.ports import (
    ArchivedSource,
    BlobOutput,
    ConversionOutput,
    EmptySourceError,
)

if TYPE_CHECKING:
    from pathlib import Path

    from atif_converter.application.v2_conversion import V2Conversion
    from atif_converter.domain.fidelity import LossReport

#: The most findings a refusal's message lists.
_LISTED_FINDINGS = 5


class DocumentFindingsError(ConversionError):
    """The ATIF validator calls the document the converter wrote invalid."""

    def __init__(self, findings: list[str]) -> None:
        listed = "; ".join(findings[:_LISTED_FINDINGS])
        more = len(findings) - _LISTED_FINDINGS
        suffix = f"; and {more} more" if more > 0 else ""
        super().__init__(f"the ATIF validator refuses the converted document: {listed}{suffix}")
        self.findings = findings


def convert_session(
    session_jsonl: Path,
    *,
    agent: AgentSource,
    include_subagents: bool = True,
    archive: SourceArchiveWriter | None = None,
) -> tuple[V2Conversion, LossReport]:
    """One session through its agent's ATIF v2 use case.

    Raises
    ------
    DocumentFindingsError
        The SDK's validator has a finding at ERROR severity for the document.
    atif_converter.domain.errors.DomainError
        The converter's own refusals: an empty session, an invalid input, an
        events stream the SDK cannot consolidate.
    """
    if agent is AgentSource.CODEX:
        conversion, report = emit_codex_v2(session_jsonl, archive=archive)
    else:
        conversion, report = emit_claude_code_v2(
            session_jsonl, include_subagents=include_subagents, archive=archive
        )
    errors = list(conversion.errors)
    if errors:
        raise DocumentFindingsError(errors)
    return conversion, report


class RealConverter:
    """The production :class:`~atif_corpus.domain.ports.ConverterPort` adapter."""

    def __init__(
        self,
        *,
        include_subagents: bool = True,
        agent: AgentSource | str = DEFAULT_AGENT,
    ) -> None:
        #: Stage subagent side-files alongside the main chain (contract default).
        #: Claude Code only — a Codex rollout has no side-files to stage.
        self.include_subagents = include_subagents
        #: Which agent wrote the transcripts this adapter will be handed. Coerced
        #: through the enum by VALUE so atif-corpus's twin member, or a plain
        #: string from a caller, resolves to THIS package's member — see the
        #: module docstring.
        self.agent = AgentSource(str(agent))

    def convert(self, session_jsonl: Path, *, archive_dir: Path | None = None) -> ConversionOutput:
        """Convert one session through its agent's use case; raise on invalid output.

        With ``archive_dir``, the session's source files are archived there as
        a by-product of the use case's verifying re-read.

        Raises
        ------
        EmptySourceError
            The session holds no convertible record (the converter's
            ``EmptySessionError``, translated to the port's type).
        DocumentFindingsError
            The ATIF validator calls the converted document invalid — the
            materialize use case records this against the session.
        atif_converter.domain.errors.DomainError
            For invalid sessions or adapter failures (same handling).
        """
        archive = (
            None
            if archive_dir is None
            else SourceArchiveWriter(archive_dir, base=session_jsonl.parent)
        )
        try:
            conversion, report = convert_session(
                session_jsonl,
                agent=self.agent,
                include_subagents=self.include_subagents,
                archive=archive,
            )
        except EmptySessionError as error:
            raise EmptySourceError(str(error)) from error
        return ConversionOutput(
            trajectory_document=conversion.trajectories_document,
            loss_report_dict=report.to_json(),
            edges_lines=list(conversion.edges_lines),
            events_lines=list(conversion.events_lines),
            blobs=tuple(
                BlobOutput(sha256=blob.ref.sha256, extension=blob.ref.extension, data=blob.data)
                for blob in conversion.blobs
            ),
            source_archive=(
                ()
                if archive is None
                else tuple(
                    ArchivedSource(relative_path=f.relative_path, size=f.size, sha256=f.sha256)
                    for f in archive.files
                )
            ),
            findings=tuple(finding.rule for finding in conversion.findings),
            sdk_version=sdk_version(),
        )


__all__ = ["DocumentFindingsError", "RealConverter", "convert_session"]

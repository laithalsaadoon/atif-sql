# SPDX-License-Identifier: Apache-2.0

"""A Codex rollout to ATIF v2: the events its records say, then the SDK's consolidation.

The ATIF v2 counterpart of
:mod:`atif_converter.application.convert_codex`, under the same discipline:
the rollout is read once, fingerprinted and parsed in the same pass, every
artifact is built from that one list of records, and the fingerprints are
checked again once the artifacts exist. The map from records to events is
:mod:`atif_converter.domain.v2.codex`; the trajectories document is the
SDK's consolidation of those events
(:func:`~atif_converter.application.v2_conversion.build_documents`).

The sidecars are the ones the ATIF v1 use case returns: ``edges.jsonl`` and
``session_events.jsonl`` lines built from the raw records, and the inline
images lifted into blobs. The loss report counts every record once: as
converted (it became at least one event), captured (it is a session event
and nothing else) or dropped. It no longer names what ATIF v2 has a place
for: a compaction is a step, a record's id is its event's id, encrypted
reasoning is a reasoning part, and a ``developer`` message keeps its role.
It names one loss the ATIF v1 use case does not: the images a rollout's own
lines list as kept in Codex's image store, which no reader here opens
(``CodexFidelityGap.IMAGES_STORED_OUTSIDE_ROLLOUT``).
"""

from __future__ import annotations

from pathlib import Path

from loguru import logger

from atif_converter.application.v2_conversion import (
    V2Conversion,
    build_documents,
    forks_inside_a_step,
)
from atif_converter.domain.blobs import BlobCollector, extract_codex_blobs
from atif_converter.domain.codex_edges import build_codex_edges
from atif_converter.domain.codex_fidelity import (
    CodexFidelityGap,
    CodexRecordType,
    inherited_record_flags,
)
from atif_converter.domain.edges import edge_to_jsonl_line
from atif_converter.domain.errors import (
    ConversionError,
    EmptySessionError,
    SourceMutatedDuringConversion,
)
from atif_converter.domain.fidelity import AnyFidelityGap, AnyRecordType, LossReport
from atif_converter.domain.session_events import (
    codex_session_events,
    is_codex_session_event,
    session_events_jsonl_lines,
)
from atif_converter.domain.v2 import LOSS_REPORT_NAMESPACE
from atif_converter.domain.v2.codex import codex_events
from atif_converter.domain.v2.events import extension_record
from atif_converter.infrastructure.atif_sdk import ConsolidationError
from atif_converter.infrastructure.codex_census import (
    CodexSessionCensus,
    codex_census_from_records,
)
from atif_converter.infrastructure.harbor_adapter import read_session
from atif_converter.infrastructure.raw_records import (
    SessionSnapshot,
    mutated_files,
    plain_transcript_path,
)
from atif_converter.infrastructure.source_archive import SourceArchiveWriter

#: Response-item payload types no event is built from, and the gap each one is.
_ITEM_TYPE_GAPS: dict[str, CodexFidelityGap] = {
    "tool_search_call": CodexFidelityGap.TOOL_SEARCH_CALLS_DROPPED,
    "tool_search_output": CodexFidelityGap.TOOL_SEARCH_CALLS_DROPPED,
    "agent_message": CodexFidelityGap.AGENT_MESSAGES_DROPPED,
    "additional_tools": CodexFidelityGap.ADDITIONAL_TOOLS_DROPPED,
}


def _loss_report(census: CodexSessionCensus, *, converted: int, captured: int) -> LossReport:
    """Every record of the rollout as converted, captured or dropped, with the gaps that remain."""
    total = sum(census.record_counts.values())
    dropped = total - converted - captured
    gaps: set[AnyFidelityGap] = set()
    if dropped:
        gaps.add(CodexFidelityGap.NON_ITEM_RECORDS_DROPPED)
    if census.record_counts.get(CodexRecordType.INTER_AGENT_COMMUNICATION_METADATA):
        gaps.add(CodexFidelityGap.INTER_AGENT_METADATA_DROPPED)
    if census.inherited_records:
        gaps.add(CodexFidelityGap.INHERITED_HISTORY_DROPPED)
    if census.stored_images:
        gaps.add(CodexFidelityGap.IMAGES_STORED_OUTSIDE_ROLLOUT)
    for item_type, gap in _ITEM_TYPE_GAPS.items():
        if census.item_type_counts.get(item_type):
            gaps.add(gap)
    record_counts: dict[AnyRecordType, int] = {**census.record_counts}
    return LossReport(
        record_counts=record_counts,
        records_converted=converted,
        records_captured=captured,
        records_dropped=dropped,
        gaps_observed=frozenset(gaps),
        # A Codex sub-agent writes a rollout of its own, so a rollout has no side file.
        subagent_files_found=0,
        subagent_files_convertible=0,
        workflow_subagent_files_found=0,
    )


def _refuse_if_mutated(snapshot: SessionSnapshot, archive: SourceArchiveWriter | None) -> None:
    mutated = mutated_files(snapshot, archive=archive)
    if not mutated:
        if archive is not None:
            archive.archive_side_files(
                snapshot.session_jsonl,
                already=(*snapshot.files, *snapshot.sidecar_fingerprints),
            )
        return
    logger.warning(
        "emit_codex: {} source file(s) changed while converting {}; refusing",
        len(mutated),
        snapshot.session_jsonl,
    )
    raise SourceMutatedDuringConversion(snapshot.session_jsonl, mutated)


def emit_codex_v2(
    rollout_jsonl: Path, *, archive: SourceArchiveWriter | None = None
) -> tuple[V2Conversion, LossReport]:
    """Convert the rollout at ``rollout_jsonl`` (plain or zstd-compressed) to ATIF v2.

    The returned :class:`~atif_converter.application.v2_conversion.V2Conversion`
    holds the events document, the trajectories document the SDK consolidated
    from it, what the SDK's validator says under ``--strict``, and the
    sidecars. The loss report is also the last record of the events document,
    an ``extension`` record.

    With ``archive``, the verifying re-read streams the rollout into that
    writer, as the ATIF v1 use case does; the archive is complete only when
    this function returns.

    Raises
    ------
        InvalidSessionInput: ``rollout_jsonl`` is not an existing ``.jsonl`` or
            ``.jsonl.zst`` file.
        EmptySessionError: no record of the rollout is a step or a tool call.
        ConversionError: a compressed rollout is damaged, cut short or decodes
            past the reader's bound, or the SDK refused the events.
        SourceMutatedDuringConversion: the rollout changed between the read
            and the end of the conversion.
    """
    loaded = read_session(rollout_jsonl, compressed_ok=True)
    snapshot = loaded.snapshot
    pairs = loaded.record_pairs()
    records = [record for record, _source_file in pairs]
    edges = build_codex_edges(pairs)
    keys = [str(edge["uuid"]) for edge in edges]

    # A sub-agent's rollout opens with a copy of its parent's turns, which are
    # the parent session's and are not read. The edges and the census take
    # every record; everything that reads content takes the rollout's own.
    inherited = inherited_record_flags(records)
    own = [
        position for position in range(len(records)) if inherited is None or not inherited[position]
    ]
    collector = BlobCollector()
    blob_index = extract_codex_blobs(
        [records[position] for position in own],
        collector,
        record_keys=[keys[position] for position in own],
    )
    events = codex_events(
        records,
        keys,
        fallback_session_id=plain_transcript_path(rollout_jsonl).stem,
        blob_index=blob_index,
    )
    if not events.content_events:
        msg = f"no convertible events in {rollout_jsonl}"
        raise EmptySessionError(msg)

    session_events = codex_session_events(pairs)
    captured = sum(
        1
        for position in own
        if position not in events.converted and is_codex_session_event(records[position])
    )
    report = _loss_report(
        codex_census_from_records(rollout_jsonl, pairs),
        converted=len(events.converted),
        captured=captured,
    )
    loss_record = extension_record(
        LOSS_REPORT_NAMESPACE, report.to_json(), session_id=events.session_id
    )
    # A rollback that branches after an event inside a step the undone turns had added to
    # leaves that step in the sibling trajectory as a copy, which no step-level relation
    # reads. Only the consolidated document shows one, so the events are written again
    # without that branch. The same records are read either way, so the report stands.
    linear: frozenset[str] = frozenset()
    while True:
        try:
            events_document, trajectories_document, findings = build_documents(
                (*events.records, loss_record),
                create_time=events.create_time,
                step_keys=events.step_keys,
                action_step_keys=events.action_step_keys,
            )
        except ConsolidationError as exc:
            msg = f"conversion failed for {rollout_jsonl}"
            raise ConversionError(msg) from exc
        inside = forks_inside_a_step(trajectories_document) - linear
        if not inside:
            break
        linear |= inside
        events = codex_events(
            records,
            keys,
            fallback_session_id=plain_transcript_path(rollout_jsonl).stem,
            blob_index=blob_index,
            linear_after=linear,
        )
    edges_lines = tuple(edge_to_jsonl_line(edge) for edge in edges)
    events_lines = tuple(session_events_jsonl_lines(session_events))
    del records, pairs, loaded, edges, session_events
    _refuse_if_mutated(snapshot, archive)

    return (
        V2Conversion(
            session_id=events.session_id,
            events_document=events_document,
            trajectories_document=trajectories_document,
            findings=findings,
            edges_lines=edges_lines,
            events_lines=events_lines,
            blobs=collector.blobs,
        ),
        report,
    )

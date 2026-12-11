# SPDX-License-Identifier: Apache-2.0

"""Use case: convert one Codex rollout AND account for what conversion lost.

The Codex counterpart of
:mod:`atif_converter.application.convert_and_audit`, composed the same way and
under the same discipline: the rollout is read once, fingerprinted and parsed
in the same pass, the converter and the audit consume that one list of
records, and the fingerprints are re-checked once the artifacts are built, so
the census, the trajectory and ``edges.jsonl`` all describe the same bytes of a
rollout that Codex may still be appending to.

What differs is only what a rollout IS. One file, no side-file tree, a record
taxonomy of its own, and a set of gaps of its own — so the census, the edges
and the enrichment come from the Codex modules while the snapshot machinery,
the error taxonomy and the returned ``(ConversionResult, LossReport)`` pair are
shared with the Claude Code path.
"""

from __future__ import annotations

from pathlib import Path

from loguru import logger

from atif_converter.domain.blobs import BlobCollector, extract_codex_blobs
from atif_converter.domain.codex_edges import build_codex_edges, codex_edges_jsonl_lines
from atif_converter.domain.codex_enrichment import enrich_codex_trajectory
from atif_converter.domain.codex_fidelity import (
    CODEX_STRUCTURAL_GAPS,
    CodexFidelityGap,
    CodexRecordType,
    inherited_record_flags,
)
from atif_converter.domain.errors import SourceMutatedDuringConversion
from atif_converter.domain.fidelity import AnyRecordType, LossReport
from atif_converter.domain.result_signals import annotate_codex_trajectory
from atif_converter.domain.session_events import (
    codex_session_events,
    session_events_jsonl_lines,
)
from atif_converter.infrastructure.codex_adapter import convert_loaded_codex_session
from atif_converter.infrastructure.codex_census import (
    CodexSessionCensus,
    codex_census_from_records,
)
from atif_converter.infrastructure.harbor_adapter import (
    ConversionResult,
    read_session,
    validate_trajectory,
)
from atif_converter.infrastructure.raw_records import SessionSnapshot, mutated_files
from atif_converter.infrastructure.source_archive import SourceArchiveWriter

#: Response-item payload types whose presence in a rollout means a specific
#: content-shaped gap was actually exercised, rather than merely being possible.
_ITEM_TYPE_GAPS: dict[str, CodexFidelityGap] = {
    "reasoning": CodexFidelityGap.REASONING_ENCRYPTED_DROPPED,
    "tool_search_call": CodexFidelityGap.TOOL_SEARCH_CALLS_DROPPED,
    "tool_search_output": CodexFidelityGap.TOOL_SEARCH_CALLS_DROPPED,
    "agent_message": CodexFidelityGap.AGENT_MESSAGES_DROPPED,
    "additional_tools": CodexFidelityGap.ADDITIONAL_TOOLS_DROPPED,
}


def _loss_report(
    census: CodexSessionCensus, *, developer_messages: int, captured: int = 0
) -> LossReport:
    """Loss accounting for one rollout: total records vs items that convert.

    ``records_converted`` counts the CONVERTIBLE RESPONSE ITEMS, not every
    response item and not every record: ``event_msg`` and ``turn_context``
    records are read for token counts and turn ids while producing no step of
    their own, so counting them as converted would claim the trajectory
    carries content it does not. The records a sub-agent rollout inherited
    from its parent thread are in the total and convert to nothing, so they
    count as dropped, under a gap of their own.
    """
    total = sum(census.record_counts.values())
    converted = census.convertible_items
    dropped = total - converted - captured

    gaps = set(CODEX_STRUCTURAL_GAPS)
    if dropped:
        gaps.add(CodexFidelityGap.NON_ITEM_RECORDS_DROPPED)
    if census.record_counts.get(CodexRecordType.COMPACTED):
        gaps.add(CodexFidelityGap.COMPACTION_UNHANDLED)
    if census.record_counts.get(CodexRecordType.INTER_AGENT_COMMUNICATION_METADATA):
        gaps.add(CodexFidelityGap.INTER_AGENT_METADATA_DROPPED)
    if census.inherited_records:
        gaps.add(CodexFidelityGap.INHERITED_HISTORY_DROPPED)
    if developer_messages:
        gaps.add(CodexFidelityGap.DEVELOPER_ROLE_FLATTENED_TO_SYSTEM)
    for item_type, gap in _ITEM_TYPE_GAPS.items():
        if census.item_type_counts.get(item_type):
            gaps.add(gap)

    # Named rather than inlined: LossReport is shared by both agents, so its
    # key type is the UNION of the two record taxonomies and a same-typed dict
    # of one agent's members does not match the constructor overload without
    # being widened here.
    record_counts: dict[AnyRecordType, int] = {**census.record_counts}
    return LossReport(
        record_counts=record_counts,
        records_converted=converted,
        records_captured=captured,
        records_dropped=dropped,
        gaps_observed=frozenset(gaps),
        # A Codex sub-agent writes its OWN rollout under its own session id, so
        # a rollout never carries a subagent side-file. Zero here is a fact
        # about the format, not an unmeasured field.
        subagent_files_found=0,
        subagent_files_convertible=0,
        workflow_subagent_files_found=0,
    )


def _developer_message_count(records: list[tuple[dict[str, object], str]]) -> int:
    """How many ``developer``-role messages the rollout carried."""
    count = 0
    for record, _source_file in records:
        if record.get("type") != "response_item":
            continue
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        if payload.get("type") == "message" and payload.get("role") == "developer":
            count += 1
    return count


def _refuse_if_mutated(
    snapshot: SessionSnapshot, archive: SourceArchiveWriter | None = None
) -> None:
    mutated = mutated_files(snapshot, archive=archive)
    if not mutated:
        if archive is not None:
            # The verifying read already archived the transcripts AND the
            # parsed sidecars; the sweep takes only files nothing parsed.
            archive.archive_side_files(
                snapshot.session_jsonl,
                already=(*snapshot.files, *snapshot.sidecar_fingerprints),
            )
        return
    logger.warning(
        "convert_codex: {} source file(s) changed while converting {}; refusing",
        len(mutated),
        snapshot.session_jsonl,
    )
    raise SourceMutatedDuringConversion(snapshot.session_jsonl, mutated)


def convert_codex_and_audit(
    rollout_jsonl: Path,
    *,
    archive: SourceArchiveWriter | None = None,
) -> tuple[ConversionResult, LossReport]:
    """Convert ``rollout_jsonl`` to ATIF and produce its loss accounting.

    The returned :class:`ConversionResult` carries the ENRICHED trajectory
    (``source_uuids`` on steps, ``cache_creation_total`` and the compaction
    count on the trajectory — see
    :func:`~atif_converter.domain.codex_enrichment.enrich_codex_trajectory`)
    plus the ready-to-write ``edges.jsonl`` lines derived from the RAW records.
    Validation is re-run post-enrichment.

    With ``archive``, the verifying re-read also streams every source file
    into that writer (see
    :mod:`atif_converter.infrastructure.source_archive`): the archive costs
    no extra open of a transcript and holds exactly the bytes that were
    parsed. It is complete only when this function returns; on any raise the
    caller must discard it.

    Raises
    ------
        InvalidSessionInput: ``rollout_jsonl`` is not an existing ``.jsonl`` or
            ``.jsonl.zst`` file.
        ConversionError: a compressed rollout is damaged, cut short, or decodes
            to more than the reader's bound.
        SourceMutatedDuringConversion: the rollout changed between the
            read and the end of the audit, so the artifacts would not
            describe the rollout as it stands.
    """
    loaded = read_session(rollout_jsonl, compressed_ok=True)
    snapshot = loaded.snapshot
    # Attachments out BEFORE conversion, named by the same record ids the
    # enrichment pass writes into ``source_uuids`` (an edge's uuid depends on
    # the record's ids and position, never on the content being rewritten).
    records = loaded.record_pairs()
    record_keys = [str(edge["uuid"]) for edge in build_codex_edges(records)]
    # A sub-agent's rollout opens with a copy of its parent's turns, which the
    # conversion drops (the maintainer's decision, following harbor 0.28.0).
    # Every pass that reads content takes the rollout's own records, each under
    # the id it has in the whole file; the census and the edges take them all.
    inherited = inherited_record_flags([record for record, _src in records])
    own = (
        list(range(len(records)))
        if inherited is None
        else [position for position, flag in enumerate(inherited) if not flag]
    )
    own_records = [records[position][0] for position in own]
    collector = BlobCollector()
    blob_index = extract_codex_blobs(
        own_records, collector, record_keys=[record_keys[position] for position in own]
    )
    result = convert_loaded_codex_session(loaded)

    census = codex_census_from_records(rollout_jsonl, records)
    events = codex_session_events(records)
    report = _loss_report(
        census,
        developer_messages=_developer_message_count([records[position] for position in own]),
        captured=len(events),
    )
    edges_lines = tuple(codex_edges_jsonl_lines(records))
    events_lines = tuple(session_events_jsonl_lines(events))
    # The harbor trajectory has no other consumer, so enrich in place rather
    # than deep-copying a whole rollout's worth of steps.
    enriched = enrich_codex_trajectory(result.trajectory, records, copy_input=False)
    annotate_codex_trajectory(enriched, own_records, blob_index)
    del records, own_records, loaded, events
    _refuse_if_mutated(snapshot, archive)

    return (
        ConversionResult(
            trajectory=enriched,
            validation_errors=validate_trajectory(enriched),
            edges_lines=edges_lines,
            events_lines=events_lines,
            blobs=collector.blobs,
        ),
        report,
    )

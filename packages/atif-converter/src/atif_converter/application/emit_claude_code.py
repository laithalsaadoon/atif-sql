# SPDX-License-Identifier: Apache-2.0

"""A Claude Code session to ATIF v2: the events its records say, then the SDK's consolidation.

The use case beside :mod:`atif_converter.application.convert_and_audit`, which
still writes ATIF v1. It reads the session the same way (one read of the main
transcript, every subagent transcript and their sidecars, fingerprinted and
re-checked once the artifacts are built), lifts inline attachments into blobs
the same way, and returns the same sidecars (``edges.jsonl``,
``session_events.jsonl``, the blobs). What differs is the trajectory: the
pure map in :mod:`atif_converter.domain.v2.claude_code` turns the records into
the events of one ATIF v2 events document, and the official SDK consolidates
it into the trajectories document and validates it.

LOSS ACCOUNTING. Every raw record is still counted as converted, captured or
dropped. Converted now means "became a step or an action": user and assistant
records, and the two ``system`` subtypes that are steps in ATIF v2
(``compact_boundary`` and ``api_error``). Those two keep their
``session_events.jsonl`` rows as well, so the sidecar is what it was; they
are counted once, as converted. The gaps a v2 document closes are no longer
reported: the parent chain (sibling trajectories), subagents (trajectories of
their own), the record ids (``event_ids``), compaction summaries (a
``compaction`` step) and the cache split (``cache_write_tokens``). The
report, with how many records the map left out of every step and why, is
also written into the events document as an ``extension`` record.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from loguru import logger

from atif_converter.application.v2_conversion import (
    V2Conversion,
    build_documents,
    forks_inside_a_step,
)
from atif_converter.domain.blobs import BlobCollector, extract_claude_code_blobs
from atif_converter.domain.edges import edges_jsonl_lines
from atif_converter.domain.errors import EmptySessionError, SourceMutatedDuringConversion
from atif_converter.domain.fidelity import (
    CONVERTIBLE_RECORD_TYPES,
    AnyRecordType,
    FidelityGap,
    LossReport,
    RecordType,
)
from atif_converter.domain.session_events import claude_session_events, session_events_jsonl_lines
from atif_converter.domain.v2 import LOSS_REPORT_NAMESPACE
from atif_converter.domain.v2.claude_code import (
    ClaudeCodeSession,
    Emission,
    Transcript,
    claude_code_events,
)
from atif_converter.domain.v2.events import extension_record
from atif_converter.infrastructure.census import SessionCensus, census_from_snapshot
from atif_converter.infrastructure.harbor_adapter import read_session
from atif_converter.infrastructure.raw_records import (
    LoadedSession,
    SessionSnapshot,
    mutated_files,
    plain_transcript_path,
)
from atif_converter.infrastructure.source_archive import SourceArchiveWriter

#: ``agent-<id>.meta.json``: the sidecar's name carries the subagent id.
_SIDECAR_PREFIX = "agent-"
_SIDECAR_SUFFIX = ".meta.json"

#: The ``system`` subtypes that are steps in ATIF v2.
_STEP_SUBTYPES = frozenset({"compact_boundary", "api_error"})


def _sidecars_by_agent_id(loaded: LoadedSession) -> dict[str, Any]:
    """Parsed ``agent-<id>.meta.json`` sidecars keyed by ``<id>``; the first path wins."""
    by_agent: dict[str, Any] = {}
    for path, value in loaded.sidecars.items():
        name = path.name
        if name.startswith(_SIDECAR_PREFIX) and name.endswith(_SIDECAR_SUFFIX):
            agent_id = name[len(_SIDECAR_PREFIX) : -len(_SIDECAR_SUFFIX)]
            if agent_id:
                by_agent.setdefault(agent_id, value)
    return by_agent


def _transcripts(loaded: LoadedSession) -> tuple[Transcript, list[Transcript]]:
    """The loaded files as the map's transcripts: the main one, then the side files."""
    main_path = loaded.snapshot.session_jsonl
    base = main_path.parent
    main = Transcript(main_path.name, loaded.main_records)
    side = [
        Transcript(plain_transcript_path(path).relative_to(base).as_posix(), records)
        for path, records in loaded.records_by_file.items()
        if path != main_path
    ]
    return main, side


def _same_json(left: Any, right: Any) -> bool:
    """Whether two parsed JSON values are the same value of the same kind (``1`` is not ``True``)."""
    pending = [(left, right)]
    while pending:
        a, b = pending.pop()
        if type(a) is not type(b):
            return False
        if isinstance(a, dict):
            if a.keys() != b.keys():
                return False
            pending.extend((value, b[key]) for key, value in a.items())
        elif isinstance(a, list):
            if len(a) != len(b):
                return False
            pending.extend(zip(a, b, strict=True))
        elif a != b and not (a != a and b != b):  # noqa: PLR0124 - NaN is the one value unequal to itself
            return False
    return True


def _wire_inputs_differ(records: list[dict[str, Any]]) -> bool:
    """Whether an assistant record's ``wireToolInputs`` holds another input than its blocks.

    The same question :mod:`atif_converter.application.convert_and_audit`
    asks: the copy is compared with the ``tool_use`` block of its id and never
    stored.
    """
    for record in records:
        if record.get("type") != "assistant" or "wireToolInputs" not in record:
            continue
        wire = record["wireToolInputs"]
        if not isinstance(wire, dict):
            return True
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        inputs: dict[str, Any] = {}
        for block in content if isinstance(content, list) else ():
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            block_id = block.get("id")
            if isinstance(block_id, str):
                inputs.setdefault(block_id, block.get("input"))
        for call_id, copy in wire.items():
            if call_id not in inputs or not _same_json(copy, inputs[call_id]):
                return True
    return False


def _loss_report(
    census: SessionCensus,
    records: list[dict[str, Any]],
    *,
    event_rows: int,
) -> LossReport:
    step_systems = sum(
        1
        for record in records
        if record.get("type") == "system"
        and isinstance(record.get("subtype"), str)
        and record.get("subtype") in _STEP_SUBTYPES
    )
    converted = step_systems + sum(
        count
        for record_type, count in census.record_counts.items()
        if record_type in CONVERTIBLE_RECORD_TYPES
    )
    captured = event_rows - step_systems
    total = sum(census.record_counts.values())
    dropped = total - converted - captured

    gaps: set[FidelityGap] = set()
    if dropped:
        gaps.add(FidelityGap.NON_MESSAGE_RECORDS_DROPPED)
    if census.model_call_files:
        gaps.add(FidelityGap.MODEL_CALL_RECORDS_UNREAD)
    if census.record_counts.get(RecordType.CALL_STARTED):
        gaps.add(FidelityGap.CALL_STARTED_RECORDS_UNREAD)
    if _wire_inputs_differ(records):
        gaps.add(FidelityGap.WIRE_TOOL_INPUTS_UNREAD)
    record_counts: dict[AnyRecordType, int] = {**census.record_counts}
    side_files = len(census.subagent_files) + len(census.workflow_subagent_files)
    return LossReport(
        record_counts=record_counts,
        records_converted=converted,
        records_captured=captured,
        records_dropped=dropped,
        gaps_observed=frozenset(gaps),
        subagent_files_found=side_files,
        subagent_files_convertible=side_files,
        workflow_subagent_files_found=len(census.workflow_subagent_files),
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
        "emit_claude_code_v2: {} source file(s) changed while converting {}; refusing",
        len(mutated),
        snapshot.session_jsonl,
    )
    raise SourceMutatedDuringConversion(snapshot.session_jsonl, mutated)


def _report_record(emission: Emission, report: LossReport) -> dict[str, Any]:
    """The loss report as the events document's ``extension`` record."""
    data: dict[str, Any] = dict(report.to_json())
    data["records_without_step"] = {
        reason: emission.skipped[reason] for reason in sorted(emission.skipped)
    }
    return extension_record(LOSS_REPORT_NAMESPACE, data, session_id=emission.session_id)


def emit_claude_code_v2(
    session_jsonl: Path,
    *,
    include_subagents: bool = True,
    archive: SourceArchiveWriter | None = None,
) -> tuple[V2Conversion, LossReport]:
    """Convert the session whose main transcript is ``session_jsonl``, with its subagents, to ATIF v2.

    The session is one unit: the main transcript is the root trajectory and
    every subagent transcript under its side directory a trajectory of its
    own, tied to the call that spawned it. With ``include_subagents`` false
    only the main transcript's records are written; the subagents the log
    names are then trajectories with no steps.

    With ``archive``, the verifying re-read also streams every source file
    into that writer; it is complete only when this function returns.

    Raises
    ------
        InvalidSessionInput: ``session_jsonl`` is not an existing ``.jsonl`` file.
        EmptySessionError: no record of the session makes a step or an action.
        ConversionError: a file is not UTF-8.
        ConsolidationError: the SDK could not consolidate the events.
        SourceMutatedDuringConversion: a source file changed between the read
            and the end of the audit.
    """
    loaded = read_session(session_jsonl)
    snapshot = loaded.snapshot
    collector = BlobCollector()
    blob_index = extract_claude_code_blobs(
        (record for records in loaded.records_by_file.values() for record in records),
        collector,
    )
    main, side = _transcripts(loaded)
    session = ClaudeCodeSession(
        main=main,
        side=side if include_subagents else (),
        sidecars=_sidecars_by_agent_id(loaded),
        blobs=blob_index,
    )
    emission = claude_code_events(session)
    if not emission.has_steps:
        msg = f"no convertible events in {session_jsonl}"
        raise EmptySessionError(msg)

    pairs = loaded.record_pairs()
    census = census_from_snapshot(snapshot, pairs)
    edges_lines = tuple(edges_jsonl_lines(pairs))
    rows = claude_session_events(pairs)
    events_lines = tuple(session_events_jsonl_lines(rows))
    report = _loss_report(census, [record for record, _source in pairs], event_rows=len(rows))
    del pairs, loaded, rows

    # A branch after an event inside a step the abandoned records had added to leaves that
    # step in the sibling trajectory as a copy, which no step-level relation reads. Only the
    # consolidated document shows one, so the events are written again without that branch.
    linear: frozenset[str] = frozenset()
    while True:
        events = [*emission.events, _report_record(emission, report)]
        events_bytes, trajectories_bytes, findings = build_documents(
            events, create_time=emission.last_timestamp, step_keys=emission.step_keys
        )
        inside = forks_inside_a_step(trajectories_bytes) - linear
        if not inside:
            break
        linear |= inside
        emission = claude_code_events(session, linear_after=linear)
    _refuse_if_mutated(snapshot, archive)
    conversion = V2Conversion(
        session_id=emission.session_id,
        events_document=events_bytes,
        trajectories_document=trajectories_bytes,
        findings=findings,
        edges_lines=edges_lines,
        events_lines=events_lines,
        blobs=collector.blobs,
    )
    return conversion, report


__all__ = ["emit_claude_code_v2"]

# SPDX-License-Identifier: Apache-2.0
"""Fuzz targets for the two transcript converters, free of any fuzzing engine.

A target takes one fuzzer input, writes it to disk the way the agent writes a
transcript, and runs every use case that reads such a file. First the one
``atif-sql materialize`` runs, called the way the corpus adapter calls it, with
the source archive writer:
:func:`~atif_converter.application.emit_claude_code.emit_claude_code_v2` for a
Claude Code session and
:func:`~atif_converter.application.emit_codex.emit_codex_v2` for a Codex
rollout. Each turns the records into ATIF v2 events, has the official SDK
consolidate and validate them, and returns the document the corpus stores.
Then the ATIF v1 use case of the same agent,
:func:`~atif_converter.application.convert_and_audit.convert_and_audit` or
:func:`~atif_converter.application.convert_codex.convert_codex_and_audit`,
which the package still exports and the conformance tool still runs. The whole
read path is under test: the UTF-8 decode, the JSONL split, attachment
extraction, both conversions, the SDK's consolidation and validation, the
census, the edges and events emitters, the source archive, enrichment and the
snapshot re-check.

THE CONTRACT. The converter's application layer surfaces only
:class:`~atif_converter.domain.errors.DomainError` subtypes (an empty session,
a non-UTF-8 file, a converter failure classified at the seam), and that is the
documented rejection of bad input that atif-cli's ``RealConverter`` relies on
to record a per-session failure and move on. Any other exception escapes the
target and is a finding. So is a document the SDK's validator has an ERROR
for: the emitters wrote every event of it, and the adapter would refuse the
session, which then has no rows. Only a rule in :data:`INPUT_REFUSALS` passes
as a :class:`DocumentRefused`. An events stream the SDK cannot consolidate is
a finding for the same reason, one stage earlier, though the use case raises
it as a ``DomainError`` (:func:`_fail_if_not_consolidated`). A conversion that
succeeds must also hand the corpus writer what it can store:

- ATIF v2: both documents are strict JSON Lines (one object a line, no
  ``NaN`` or ``Infinity``) that open with a ``meta`` record, every later record
  names the conversion's session, the
  stored document is one the SDK's validator reads again without an ERROR, the
  loss report's three counts are whole numbers that sum to its census, and
  every archived source file decompresses to the size and the sha256 the
  archive lists for it, the main transcript's to the input's own bytes. And
  no step falls out of the session's numbered list by accident
  (:func:`unnumbered_steps`): the step-level relations read the steps that
  state their number, so a step with text or an action and no number is in
  none of them. Nor does a step marked as a copy hold what the session's own
  steps do not (:func:`copies_that_hold_their_own`): those relations do not
  read a copy.
- ATIF v1: the trajectory encodes as JSON with the writer's encoder.
- Both: the loss report encodes, every edges and events line decodes to one
  JSON object, and every lifted attachment's bytes hash to the sha256 it is
  filed under.

INPUT LAYOUT. A NUL byte can't occur in a JSONL line (JSON rejects a raw control
character inside a string and outside one), so it splits one input into files.
For Claude Code the bytes up to the first NUL are the main
``<session-id>.jsonl``, the bytes up to the second NUL are a subagent
transcript at ``<session-id>/subagents/agent-fuzz.jsonl``, and the rest is that
subagent's ``agent-fuzz.meta.json`` sidecar. A Codex rollout has no side files,
so the whole input is one ``rollout-<ts>-<uuid>.jsonl``.

Codex can also store a rollout zstd-compressed, as
``rollout-<ts>-<uuid>.jsonl.zst``. The ``codex`` layout writes plain JSONL and
can't express that file, so ``codex_compressed`` is a target of its own: the
whole input is the compressed file's bytes, written as they are. That puts the
zstd decode, its truncation check and its output bounds under the fuzzer, ahead
of the same conversions. The target runs with those bounds lowered
(:data:`FUZZ_DECODE_BOUNDS`): a fuzz input is a few kilobytes, which decodes to
half a gigabyte at most, so under the shipped bounds it could never pass the
byte bound and would spend seconds and gigabytes reaching the others.

The atheris entrypoints beside this module (``fuzz_claude_code.py``,
``fuzz_codex.py``, ``fuzz_codex_compressed.py``) instrument and drive these functions; ``test_fuzz_seed_corpus.py``
replays the committed seeds under ``corpus/`` through them in ``mise run check``,
where atheris is not installed.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
from contextlib import contextmanager
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import zstandard

from atif_converter.application.convert_and_audit import convert_and_audit
from atif_converter.application.convert_codex import convert_codex_and_audit
from atif_converter.application.emit_claude_code import emit_claude_code_v2
from atif_converter.application.emit_codex import emit_codex_v2
from atif_converter.domain.errors import ConversionError, DomainError
from atif_converter.domain.v2 import AGENT_CODEX, EXTENSION_NAMESPACE, STEP_SESSION_STEP_ID
from atif_converter.infrastructure import raw_records
from atif_converter.infrastructure.atif_sdk import (
    SEVERITY_ERROR,
    ConsolidationError,
    validate_document,
)
from atif_converter.infrastructure.source_archive import ARCHIVE_SUFFIX, SourceArchiveWriter

if TYPE_CHECKING:
    from collections.abc import Generator, Iterable

    from atif_converter.application.v2_conversion import V2Conversion
    from atif_converter.domain.blobs import Blob
    from atif_converter.domain.fidelity import LossReport
    from atif_converter.infrastructure.harbor_adapter import ConversionResult

#: The exceptions a target lets through as the converter's verdict on bad input.
EXPECTED_REJECTIONS: tuple[type[Exception], ...] = (DomainError,)

#: The validator rules whose ERROR is the input's doing and no defect of an
#: emitter: the document is refused, as the corpus adapter refuses it, and the
#: target moves on. Every other rule is one the emitters are built to satisfy
#: for any input they convert, so its refusal is a finding. A rule is listed
#: here with the input that trips it, kept under ``regressions/``:
#:
#: ``integer-out-of-range``
#:     The input states an integer outside the signed 64-bit range (a token
#:     count, an exit code), which no ATIF document holds. The emitters carry
#:     a raw integer as it is written, and the session is refused by name.
INPUT_REFUSALS: frozenset[str] = frozenset({"integer-out-of-range"})

#: The session id the Claude Code input is filed under; any id passes discovery.
CLAUDE_SESSION_ID = "00000000-0000-4000-8000-000000000000"

#: A Codex rollout filename, which ``codex_session_id`` parses for its trailing uuid.
CODEX_ROLLOUT_NAME = f"rollout-2026-01-01T00-00-00-{CLAUDE_SESSION_ID}.jsonl"

#: The same rollout as Codex names it once compressed.
CODEX_COMPRESSED_ROLLOUT_NAME = f"{CODEX_ROLLOUT_NAME}.zst"

#: The compressed reader's bounds while a fuzz input runs, by the name each has
#: in ``raw_records``. Small enough that an input of fuzzing size can land on
#: either side of every one of them, and that what the conversion then does
#: with the admitted records stays well inside the harness's time and memory
#: limits; the shipped values are held by ``regressions/codex_compressed/`` in
#: ``test_fuzz_seed_corpus.py``.
FUZZ_DECODE_BOUNDS: dict[str, int] = {
    "MAX_DECODED_TRANSCRIPT_BYTES": 8 * 1024 * 1024,
    "MAX_DECODED_TRANSCRIPT_LINE_BYTES": 1024 * 1024,
    "MAX_DECODED_TRANSCRIPT_LINES": 20_000,
    "MAX_DECODED_TRANSCRIPT_VALUES": 100_000,
}

_SEPARATOR = b"\x00"

#: The corpus writer's encoder (``atif_corpus.infrastructure.atomic``): compact,
#: and NaN allowed, as the writer allows it.
_ENCODER = json.JSONEncoder(separators=(",", ":"))


class FuzzTarget(Protocol):
    """One target: libFuzzer calls it with the input alone, the replay test adds a directory."""

    def __call__(self, data: bytes, workdir: Path | None = None, /) -> None:
        """Convert ``data``; raise on anything but an expected rejection."""
        ...


class InvariantViolation(AssertionError):  # noqa: N818 - names the finding, as the domain errors do
    """A conversion succeeded but produced an artifact the corpus could not write."""


@cache
def _scratch_root() -> Path:
    """One scratch directory per process, reused by every input."""
    return Path(tempfile.mkdtemp(prefix="atif-fuzz-"))


def _fresh(workdir: Path | None, name: str) -> Path:
    """An empty directory for one input: ``workdir`` when given, else the process scratch."""
    root = (workdir if workdir is not None else _scratch_root()) / name
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    return root


class DocumentRefused(ConversionError):  # noqa: N818 - names the verdict, as the domain errors do
    """The SDK's validator has an ERROR for the document, so the corpus adapter refuses to store it."""


def _refuse_constant(name: str) -> None:
    msg = f"a document line holds {name}, which is not JSON"
    raise InvariantViolation(msg)


def _strict_records(document: bytes, what: str) -> list[dict[str, Any]]:
    """The records of a JSON Lines document; fail unless each line is one strict JSON object."""
    records: list[dict[str, Any]] = []
    for line in document.decode("utf-8").split("\n"):
        if not line:
            continue
        record = json.loads(line, parse_constant=_refuse_constant)
        if not isinstance(record, dict):
            msg = f"a line of the {what} document is not a JSON object: {line[:200]!r}"
            raise InvariantViolation(msg)
        records.append(record)
    if not records:
        msg = f"the {what} document holds no record"
        raise InvariantViolation(msg)
    return records


def _check_sidecars(lines: Iterable[str], blobs: Iterable[Blob], report: LossReport) -> None:
    """Fail when the loss report, an edges or events line or a blob is one the corpus can't store."""
    _ENCODER.encode(report.to_json())
    for line in lines:
        if not isinstance(json.loads(line), dict):
            msg = f"an edges or events line is not a JSON object: {line[:200]!r}"
            raise InvariantViolation(msg)
    for blob in blobs:
        if hashlib.sha256(blob.data).hexdigest() != blob.ref.sha256:
            msg = f"blob filed under {blob.ref.sha256} hashes to something else"
            raise InvariantViolation(msg)
        if len(blob.data) != blob.ref.byte_count:
            msg = f"blob {blob.ref.sha256} holds {len(blob.data)} bytes, not {blob.ref.byte_count}"
            raise InvariantViolation(msg)


def _check_artifacts(result: ConversionResult, report: LossReport) -> None:
    """Fail when a successful ATIF v1 conversion hands the corpus something it can't store."""
    _ENCODER.encode(result.trajectory)
    _check_sidecars((*result.edges_lines, *result.events_lines), result.blobs, report)


def _check_loss_partition(report: LossReport) -> None:
    """Fail unless converted, captured and dropped are whole counts that sum to the census."""
    counts = (report.records_converted, report.records_captured, report.records_dropped)
    if min(counts) < 0 or sum(counts) != report.records_total:
        msg = (
            f"the loss report counts {counts} (converted, captured, dropped) "
            f"for {report.records_total} records"
        )
        raise InvariantViolation(msg)


def _check_archive(archive: SourceArchiveWriter, main: Path) -> None:
    """Fail unless every archived file holds the bytes the archive lists, the input's for ``main``."""
    listed = {member.relative_path: member for member in archive.files}
    if main.name not in listed:
        msg = f"the source archive does not list the transcript: {sorted(listed)}"
        raise InvariantViolation(msg)
    for relative_path, member in listed.items():
        stored = (archive.archive_dir / f"{relative_path}{ARCHIVE_SUFFIX}").read_bytes()
        data = zstandard.ZstdDecompressor().decompressobj().decompress(stored)
        if len(data) != member.size or hashlib.sha256(data).hexdigest() != member.sha256:
            msg = f"archived {relative_path} is not the {member.size} bytes the archive lists"
            raise InvariantViolation(msg)
    if hashlib.sha256(main.read_bytes()).hexdigest() != listed[main.name].sha256:
        msg = "the archived transcript is not the transcript that was converted"
        raise InvariantViolation(msg)


def _ours(holder: dict[str, Any]) -> dict[str, Any]:
    """What the converter wrote under its namespace on a step or an action."""
    extensions = holder.get("extensions")
    ours = extensions.get(EXTENSION_NAMESPACE) if isinstance(extensions, dict) else None
    return ours if isinstance(ours, dict) else {}


#: How the Claude Code emitter ends the event id of a record whose ``uuid`` or response another holds.
_COPY_EVENT = "#copy"


def _of_a_repeated_record(event_id: object) -> bool:
    """Whether an event id is one the Claude Code emitter gives a record whose ``uuid`` was read before.

    The assistant record of a repeated ``uuid`` or of another trajectory's
    response writes ``<uuid>#copy``, and any event whose id its trajectory
    has already used gets ``~`` appended.
    """
    return isinstance(event_id, str) and event_id.endswith(("~", _COPY_EVENT))


def _no_output(action: dict[str, Any]) -> bool:
    return "end_time" not in action and not action.get("output")


def _documented_outside(
    step: dict[str, Any], *, has_text: bool, agent: object, unanswered: frozenset[object]
) -> bool:
    """Whether a step with no number is a kind the converter documents as outside the numbered list.

    A ``system`` step that is an error or a compaction; the agent step the
    Claude Code emitter makes of a result that answers no call and that the
    numbered list does not have (it names no tool, or only a record with a
    repeated ``uuid`` holds it: the action is marked ``orphan_result``), or
    of the calls only such a record declares
    (:func:`_of_a_repeated_record`); a Codex response that holds no
    text and only calls no output answers, a script's own calls with it
    (``unanswered`` names every call of the document with no output). The
    ATIF v1 conversion made no step of these, so they take no number.
    """
    if step.get("source") == "system":
        return "error" in step or "compaction" in step
    actions = step.get("actions") or []
    if step.get("source") != "agent" or has_text or not actions:
        return False
    if agent == AGENT_CODEX:
        return all(
            _no_output(action) or action.get("parent_action_id") in unanswered for action in actions
        )
    repeated = any(_of_a_repeated_record(event_id) for event_id in step.get("event_ids") or [])
    return all(repeated or _ours(action).get("orphan_result") is True for action in actions)


def unnumbered_steps(records: Iterable[dict[str, Any]]) -> list[str]:
    """Each step that holds text or an action, states no session number and is not documented as such.

    ``records`` are the records of a trajectories document. A copy of
    another trajectory's step (``original_trajectory_id``) is not the
    session's own and is not read.
    """
    agents: dict[object, object] = {}
    steps: list[tuple[object, dict[str, Any]]] = []
    unanswered: set[object] = set()
    for record in records:
        trajectory = record.get("trajectory") if record.get("type") == "trajectory" else None
        if isinstance(trajectory, dict):
            agent = trajectory.get("agent")
            agents[record.get("trajectory_id")] = (
                agent.get("name") if isinstance(agent, dict) else None
            )
        step = record.get("step") if record.get("type") == "step" else None
        if not isinstance(step, dict):
            continue
        # A script with no output is one wherever its step is, a copied step included.
        unanswered.update(
            action.get("action_id") for action in step.get("actions") or [] if _no_output(action)
        )
        if step.get("original_trajectory_id") is None:
            steps.append((record.get("trajectory_id"), step))
    found: list[str] = []
    for trajectory_id, step in steps:
        if _ours(step).get(STEP_SESSION_STEP_ID) is not None:
            continue
        has_text = any(
            part.get("type", "text") == "text" and bool(part.get("text"))
            for part in step.get("content") or []
        )
        if (has_text or step.get("actions")) and not _documented_outside(
            step,
            has_text=has_text,
            agent=agents.get(trajectory_id),
            unanswered=frozenset(unanswered),
        ):
            found.append(
                f"step {step.get('step_id')} of {trajectory_id} "
                f"({step.get('source')}, marks {sorted(_ours(step))})"
            )
    return found


def _event_ids(step: dict[str, Any]) -> list[object]:
    """The id of every event a step was made of, its actions' included."""
    ids: list[object] = list(step.get("event_ids") or [])
    for action in step.get("actions") or []:
        ids.extend(action.get("event_ids") or [])
    return ids


def copies_that_hold_their_own(records: Iterable[dict[str, Any]]) -> list[str]:
    """Each step marked as a copy of a trajectory of the document that holds an event of no own step.

    ``records`` are the records of a trajectories document. Where a record
    continues from an earlier one, the consolidator makes a sibling
    trajectory of what was written since and gives it the steps before that
    point marked as copies (``original_trajectory_id``) of the trajectory
    they were written to. A copy holds what that trajectory's step held, so
    each of its events is an event of a step that is no copy. A copy with
    any other event holds text, a call or a result that is in no step of the
    session's own, and so in no row of the step-level relations. A step
    marked as a copy of a thread outside the document (the history a Codex
    fork copied from its parent) is not held to this.
    """
    trajectories: set[object] = set()
    own: set[object] = set()
    copies: list[tuple[object, dict[str, Any]]] = []
    for record in records:
        if record.get("type") == "trajectory":
            trajectories.add(record.get("trajectory_id"))
        step = record.get("step") if record.get("type") == "step" else None
        if not isinstance(step, dict):
            continue
        if step.get("original_trajectory_id") is None:
            own.update(_event_ids(step))
        else:
            copies.append((record.get("trajectory_id"), step))
    found: list[str] = []
    for trajectory_id, step in copies:
        if step.get("original_trajectory_id") not in trajectories:
            continue
        added = [event_id for event_id in _event_ids(step) if event_id not in own]
        if added:
            found.append(
                f"step {step.get('step_id')} of {trajectory_id}, a copy of "
                f"{step.get('original_trajectory_id')}, holds {added[:3]}"
            )
    return found


def _fail_if_not_consolidated(rejection: BaseException) -> None:
    """Fail when a use case's rejection is the SDK refusing to consolidate the emitter's events.

    The emitters write every event of the stream the SDK consolidates, so a
    stream it cannot consolidate is their defect and no verdict on the
    input: the session converts to nothing and has no rows. The Codex use
    case raises it as the cause of its own ``ConversionError``.
    """
    cause: BaseException | None = rejection
    while cause is not None:
        if isinstance(cause, ConsolidationError):
            msg = f"the SDK cannot consolidate the events the emitter wrote: {cause}"
            raise InvariantViolation(msg) from rejection
        cause = cause.__cause__


def _check_v2(
    conversion: V2Conversion, report: LossReport, archive: SourceArchiveWriter, main: Path
) -> None:
    """Fail when a successful ATIF v2 conversion hands the corpus something it can't store."""
    for what, document in (
        ("events", conversion.events_document),
        ("trajectories", conversion.trajectories_document),
    ):
        meta, *records = _strict_records(document, what)
        if meta.get("type") != "meta":
            msg = f"the {what} document opens with a {meta.get('type')!r} record, not its meta"
            raise InvariantViolation(msg)
        for record in records:
            if record.get("session_id") != conversion.session_id:
                msg = (
                    f"a record of the {what} document names session "
                    f"{record.get('session_id')!r}, not {conversion.session_id!r}"
                )
                raise InvariantViolation(msg)
        if what == "trajectories":
            left_out = unnumbered_steps(records)
            if left_out:
                msg = f"a step with text or an action states no session number: {left_out[:3]}"
                raise InvariantViolation(msg)
            held = copies_that_hold_their_own(records)
            if held:
                msg = f"a step marked as a copy holds an event of no own step: {held[:3]}"
                raise InvariantViolation(msg)
    refused = [
        str(finding)
        for finding in validate_document(conversion.trajectories_document)
        if finding.severity == SEVERITY_ERROR
    ]
    if refused:
        msg = f"the stored document does not validate: {refused[:3]}"
        raise InvariantViolation(msg)
    _check_sidecars((*conversion.edges_lines, *conversion.events_lines), conversion.blobs, report)
    _check_loss_partition(report)
    _check_archive(archive, main)


def check_stored(
    conversion: V2Conversion,
    report: LossReport,
    archive: SourceArchiveWriter,
    main: Path,
) -> None:
    """What the corpus adapter does with a conversion: refuse a document with an ERROR, else store it.

    A refusal is the emitter's defect, and a finding, unless every rule
    behind it is in :data:`INPUT_REFUSALS`.
    """
    refused = [finding for finding in conversion.findings if finding.severity == SEVERITY_ERROR]
    unexpected = [str(finding) for finding in refused if finding.rule not in INPUT_REFUSALS]
    if unexpected:
        msg = f"the validator refuses a document the emitter wrote: {unexpected[:3]}"
        raise InvariantViolation(msg)
    if refused:
        raise DocumentRefused("; ".join(str(finding) for finding in refused[:3]))
    _check_v2(conversion, report, archive, main)


def _archive_for(session: Path, workdir: Path | None, name: str) -> SourceArchiveWriter:
    """An empty source archive beside the session's directory, as materialize stages one."""
    return SourceArchiveWriter(_fresh(workdir, f"{name}.archive"), base=session.parent)


def write_claude_code_session(data: bytes, root: Path) -> Path:
    """Lay one input out as a Claude Code session under ``root``; return the main JSONL."""
    main, _, rest = data.partition(_SEPARATOR)
    session_jsonl = root / f"{CLAUDE_SESSION_ID}.jsonl"
    session_jsonl.write_bytes(main)
    if rest:
        subagent, _, sidecar = rest.partition(_SEPARATOR)
        side_dir = root / CLAUDE_SESSION_ID / "subagents"
        side_dir.mkdir(parents=True)
        (side_dir / "agent-fuzz.jsonl").write_bytes(subagent)
        if sidecar:
            (side_dir / "agent-fuzz.meta.json").write_bytes(sidecar)
    return session_jsonl


def claude_code_one_input(data: bytes, workdir: Path | None = None) -> None:
    """Convert one input as a Claude Code session, to ATIF v2 and to v1; raise on anything but a DomainError."""
    session_jsonl = write_claude_code_session(data, _fresh(workdir, "claude_code"))
    archive = _archive_for(session_jsonl, workdir, "claude_code")
    try:
        conversion, report = emit_claude_code_v2(session_jsonl, archive=archive)
        check_stored(conversion, report, archive, session_jsonl)
    except EXPECTED_REJECTIONS as rejection:
        _fail_if_not_consolidated(rejection)
    try:
        result, report = convert_and_audit(session_jsonl)
    except EXPECTED_REJECTIONS:
        return
    _check_artifacts(result, report)


def _codex_rollout(rollout: Path, workdir: Path | None, name: str) -> None:
    """One rollout file through the ATIF v2 use case, then the ATIF v1 one."""
    archive = _archive_for(rollout, workdir, name)
    try:
        conversion, report = emit_codex_v2(rollout, archive=archive)
        check_stored(conversion, report, archive, rollout)
    except EXPECTED_REJECTIONS as rejection:
        _fail_if_not_consolidated(rejection)
    try:
        result, report = convert_codex_and_audit(rollout)
    except EXPECTED_REJECTIONS:
        return
    _check_artifacts(result, report)


def codex_one_input(data: bytes, workdir: Path | None = None) -> None:
    """Convert one input as a Codex rollout, to ATIF v2 and to v1; raise on anything but a DomainError."""
    rollout = _fresh(workdir, "codex") / CODEX_ROLLOUT_NAME
    rollout.write_bytes(data)
    _codex_rollout(rollout, workdir, "codex")


@contextmanager
def _fuzz_decode_bounds() -> Generator[None]:
    """Run with the compressed reader's bounds at :data:`FUZZ_DECODE_BOUNDS`, then put them back."""
    shipped = {name: getattr(raw_records, name) for name in FUZZ_DECODE_BOUNDS}
    for name, value in FUZZ_DECODE_BOUNDS.items():
        setattr(raw_records, name, value)
    try:
        yield
    finally:
        for name, value in shipped.items():
            setattr(raw_records, name, value)


def codex_compressed_one_input(data: bytes, workdir: Path | None = None) -> None:
    """Convert one input as a zstd-compressed Codex rollout; raise on anything but a DomainError."""
    rollout = _fresh(workdir, "codex_compressed") / CODEX_COMPRESSED_ROLLOUT_NAME
    rollout.write_bytes(data)
    with _fuzz_decode_bounds():
        _codex_rollout(rollout, workdir, "codex_compressed")


#: Every target by name: the name is its seed directory under ``corpus/`` and its
#: harness ``fuzz_<name>.py``, and ``run_fuzzers.py`` fails when either is missing.
TARGETS: dict[str, FuzzTarget] = {
    "claude_code": claude_code_one_input,
    "codex": codex_one_input,
    "codex_compressed": codex_compressed_one_input,
}

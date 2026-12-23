# SPDX-License-Identifier: Apache-2.0
"""Replay the committed seed corpus through the fuzz targets, with no fuzzing engine.

This is the half of the fuzzing that runs in ``mise run check``: every seed
under ``corpus/<target>/`` goes through the same function the Atheris harness
drives, so a converter change that makes a seed raise anything but a
``DomainError`` fails here before a fuzzer ever runs. The seeds must also reach
a successful conversion in every use case a target runs (a corpus the converter
rejects outright would start the fuzzer at the front door), a planted
unexpected exception must escape the target, which is what makes the harness
report a crash, and each thing a target checks about a stored ATIF v2 document
must fail on a planted defect.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest
import transcript_targets
import zstandard
from transcript_targets import TARGETS, DocumentRefused, InvariantViolation

from atif_converter.domain.errors import ConversionError
from atif_converter.infrastructure.atif_sdk import SEVERITY_ERROR, SEVERITY_WARNING, SdkFinding
from atif_converter.infrastructure.source_archive import SourceArchiveWriter

CORPUS = Path(__file__).resolve().parent / "corpus"


def _seeds() -> list[tuple[str, Path]]:
    return [
        (name, seed)
        for name in sorted(TARGETS)
        for seed in sorted((CORPUS / name).iterdir())
        if seed.is_file()
    ]


def test_every_target_has_seeds() -> None:
    """Each registered target ships at least two seeds, and no seed directory is unregistered."""
    by_target = {name: [seed for target, seed in _seeds() if target == name] for name in TARGETS}
    assert all(len(seeds) >= 2 for seeds in by_target.values()), by_target
    assert sorted(path.name for path in CORPUS.iterdir() if path.is_dir()) == sorted(TARGETS)


@pytest.mark.parametrize(
    ("name", "seed"), _seeds(), ids=lambda value: getattr(value, "name", value)
)
def test_seed_replays_without_unexpected_exception(name: str, seed: Path, tmp_path: Path) -> None:
    """A seed raises nothing but the converter's own rejection."""
    TARGETS[name](seed.read_bytes(), tmp_path)


@pytest.mark.parametrize(
    ("name", "seed"), _seeds(), ids=lambda value: getattr(value, "name", value)
)
def test_seed_converts(
    name: str, seed: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every seed converts, to ATIF v2 and to v1: none is rejected, so each starts the fuzzer past the reader."""
    monkeypatch.setattr(transcript_targets, "EXPECTED_REJECTIONS", ())
    TARGETS[name](seed.read_bytes(), tmp_path)


@pytest.mark.parametrize("name", sorted(TARGETS))
@pytest.mark.parametrize(
    "data", [b"", b"\xff\xfe not utf-8\n", b'[]\n1\n"x"\nnull\n{\n', b"\x00\x00\x00"]
)
def test_malformed_input_is_rejected_or_converted(name: str, data: bytes, tmp_path: Path) -> None:
    """Empty, non-UTF-8, non-object and truncated JSONL never escape as a crash."""
    TARGETS[name](data, tmp_path)


@pytest.mark.parametrize("use_case", ["emit_claude_code_v2", "convert_and_audit"])
def test_empty_session_is_an_expected_rejection(use_case: str, tmp_path: Path) -> None:
    """An empty transcript is the converter's ``EmptySessionError``, a ``DomainError``."""
    with pytest.raises(transcript_targets.EXPECTED_REJECTIONS):
        getattr(transcript_targets, use_case)(
            transcript_targets.write_claude_code_session(b"", tmp_path)
        )


#: Each target with the use cases it runs: the ATIF v2 one materialize calls, then the v1 one.
USE_CASES = [
    ("claude_code", "emit_claude_code_v2"),
    ("claude_code", "convert_and_audit"),
    ("codex", "emit_codex_v2"),
    ("codex", "convert_codex_and_audit"),
    ("codex_compressed", "emit_codex_v2"),
    ("codex_compressed", "convert_codex_and_audit"),
]


def test_every_target_runs_the_use_case_materialize_runs() -> None:
    """The use cases the targets drive include the two the corpus adapter imports."""
    adapter = (
        Path(__file__).resolve().parents[1] / "packages/atif-cli/src/atif_cli/converter_adapter.py"
    ).read_text(encoding="utf-8")
    production = {name for _target, name in USE_CASES if f"import {name}\n" in adapter}
    assert production == {"emit_claude_code_v2", "emit_codex_v2"}
    assert {target for target, name in USE_CASES if name in production} == set(TARGETS)


@pytest.mark.parametrize(("name", "use_case"), USE_CASES)
def test_unexpected_exception_escapes(
    name: str, use_case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A planted ``KeyError`` in the use case reaches the caller: the harness reports it."""

    def explode(*_args: object, **_kwargs: object) -> None:
        raise KeyError(use_case)

    monkeypatch.setattr(transcript_targets, use_case, explode)
    with pytest.raises(KeyError, match=use_case):
        TARGETS[name](b"{}\n", tmp_path)


@pytest.mark.parametrize(("name", "use_case"), USE_CASES)
def test_domain_error_is_swallowed(
    name: str, use_case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``DomainError`` from a use case is the documented rejection, not a finding."""

    def reject(*_args: object, **_kwargs: object) -> None:
        msg = "refused"
        raise ConversionError(msg)

    monkeypatch.setattr(transcript_targets, use_case, reject)
    TARGETS[name](b"{}\n", tmp_path)


# ---------------------------------------------------------------------------
# What a target checks about a stored ATIF v2 document, each on a planted defect
# ---------------------------------------------------------------------------

SEED = Path(__file__).resolve().parent / "corpus" / "codex" / "rollout"


@pytest.fixture
def converted(tmp_path: Path) -> tuple[Any, Any, SourceArchiveWriter, Path]:
    """One seed rollout converted to ATIF v2 the way the target converts it, with its archive."""
    rollout = tmp_path / "source" / transcript_targets.CODEX_ROLLOUT_NAME
    rollout.parent.mkdir()
    rollout.write_bytes(SEED.read_bytes())
    archive = SourceArchiveWriter(tmp_path / "archive", base=rollout.parent)
    conversion, report = transcript_targets.emit_codex_v2(rollout, archive=archive)
    return conversion, report, archive, rollout


def _with_members(document: bytes, position: int, **members: Any) -> bytes:
    """``document`` with ``members`` set on the record at ``position``."""
    lines = document.split(b"\n")
    lines[position] = json.dumps({**json.loads(lines[position]), **members}).encode()
    return b"\n".join(lines)


def test_a_clean_conversion_passes_every_check(
    converted: tuple[Any, Any, SourceArchiveWriter, Path],
) -> None:
    """Anti-vacuity for the planted defects below: the conversion they alter passes as it is."""
    transcript_targets.check_stored(*converted)


def test_a_document_with_an_error_is_refused_as_the_adapter_refuses_it(
    converted: tuple[Any, Any, SourceArchiveWriter, Path],
) -> None:
    """An ERROR finding is a ``DomainError``, a rejection; a WARNING leaves a document to check."""
    conversion, report, archive, rollout = converted
    warned = dataclasses.replace(
        conversion, findings=(SdkFinding(SEVERITY_WARNING, "planted", "a warning"),)
    )
    transcript_targets.check_stored(warned, report, archive, rollout)
    refused = dataclasses.replace(
        conversion, findings=(SdkFinding(SEVERITY_ERROR, "planted", "an error"),)
    )
    with pytest.raises(DocumentRefused, match="planted") as raised:
        transcript_targets.check_stored(refused, report, archive, rollout)
    assert isinstance(raised.value, transcript_targets.EXPECTED_REJECTIONS)


@pytest.mark.parametrize("document", ["events_document", "trajectories_document"])
@pytest.mark.parametrize(
    ("line", "reason"),
    [
        (b'{"type": "extension", "value": NaN}\n', "holds NaN"),
        (b'{"type": "extension", "value": -Infinity}\n', "holds -Infinity"),
        (b"[1]\n", "is not a JSON object"),
    ],
)
def test_a_document_line_that_is_not_a_strict_json_object_is_a_finding(
    document: str,
    line: bytes,
    reason: str,
    converted: tuple[Any, Any, SourceArchiveWriter, Path],
) -> None:
    """A line no strict JSON reader takes fails the target, in either document."""
    conversion, report, archive, rollout = converted
    planted = dataclasses.replace(conversion, **{document: getattr(conversion, document) + line})
    with pytest.raises(InvariantViolation, match=reason):
        transcript_targets.check_stored(planted, report, archive, rollout)


def test_a_record_of_another_session_is_a_finding(
    converted: tuple[Any, Any, SourceArchiveWriter, Path],
) -> None:
    """Both documents open with their meta record, and every later record names the session."""
    conversion, report, archive, rollout = converted
    planted = dataclasses.replace(
        conversion,
        events_document=_with_members(conversion.events_document, 1, session_id="other"),
    )
    with pytest.raises(InvariantViolation, match="names session 'other'"):
        transcript_targets.check_stored(planted, report, archive, rollout)
    headless = dataclasses.replace(
        conversion, events_document=conversion.events_document.partition(b"\n")[2]
    )
    with pytest.raises(InvariantViolation, match="opens with a 'event' record"):
        transcript_targets.check_stored(headless, report, archive, rollout)


def test_a_stored_document_the_validator_refuses_is_a_finding(
    converted: tuple[Any, Any, SourceArchiveWriter, Path],
) -> None:
    """The bytes handed to the corpus are validated again: a use case that reports none of it fails."""
    conversion, report, archive, rollout = converted
    planted = dataclasses.replace(
        conversion,
        trajectories_document=_with_members(
            conversion.trajectories_document, 0, meta={"schema_version": "ATIF-v0.0"}
        ),
    )
    with pytest.raises(InvariantViolation, match="does not validate"):
        transcript_targets.check_stored(planted, report, archive, rollout)


@pytest.mark.parametrize(
    "counts",
    [
        {"records_dropped": -1},
        {"records_converted": 0},
        {"records_captured": 10_000},
    ],
)
def test_a_loss_report_that_does_not_partition_its_census_is_a_finding(
    counts: dict[str, int], converted: tuple[Any, Any, SourceArchiveWriter, Path]
) -> None:
    """Converted, captured and dropped are whole counts that sum to the records counted."""
    conversion, report, archive, rollout = converted
    assert report.records_converted > 0
    with pytest.raises(InvariantViolation, match="the loss report counts"):
        transcript_targets.check_stored(
            conversion, dataclasses.replace(report, **counts), archive, rollout
        )


def test_an_archive_that_is_not_the_converted_bytes_is_a_finding(
    converted: tuple[Any, Any, SourceArchiveWriter, Path],
) -> None:
    """The archive holds the transcript that was converted, at the size and digest it lists."""
    conversion, report, archive, rollout = converted
    rollout.write_bytes(rollout.read_bytes() + b"\n")
    with pytest.raises(InvariantViolation, match="is not the transcript that was converted"):
        transcript_targets.check_stored(conversion, report, archive, rollout)
    rollout.write_bytes(SEED.read_bytes())
    transcript_targets.check_stored(conversion, report, archive, rollout)
    (member,) = archive.files
    stored = archive.archive_dir / f"{member.relative_path}.zst"
    stored.write_bytes(zstandard.ZstdCompressor().compress(b"other bytes\n"))
    with pytest.raises(InvariantViolation, match=r"is not the \d+ bytes the archive lists"):
        transcript_targets.check_stored(conversion, report, archive, rollout)
    empty = SourceArchiveWriter(archive.archive_dir, base=rollout.parent)
    assert not empty.files
    with pytest.raises(InvariantViolation, match="does not list the transcript"):
        transcript_targets.check_stored(conversion, report, empty, rollout)


def test_claude_code_layout_splits_on_nul(tmp_path: Path) -> None:
    """Main transcript, then subagent transcript, then its sidecar, split on NUL."""
    main = transcript_targets.write_claude_code_session(b"a\x00b\x00c", tmp_path)
    side = tmp_path / transcript_targets.CLAUDE_SESSION_ID / "subagents"
    assert main.read_bytes() == b"a"
    assert (side / "agent-fuzz.jsonl").read_bytes() == b"b"
    assert (side / "agent-fuzz.meta.json").read_bytes() == b"c"


def test_codex_compressed_layout_is_the_file_as_stored(tmp_path: Path) -> None:
    """The whole input is written, byte for byte, under Codex's compressed rollout name."""
    transcript_targets.codex_compressed_one_input(b"not zstd", tmp_path)
    (written,) = (tmp_path / "codex_compressed").iterdir()
    assert written.name == transcript_targets.CODEX_COMPRESSED_ROLLOUT_NAME
    assert written.name.endswith(".jsonl.zst")
    assert written.read_bytes() == b"not zstd"


#: Every hostile compressed rollout under ``regressions/codex_compressed/``, with the
#: reader's reason for refusing it under the shipped bounds.
HOSTILE_COMPRESSED_ROLLOUTS = {
    "a-file-of-no-bytes": "holds no zstd frame",
    "a-number-longer-than-the-parser-converts": "holds a number longer",
    "bytes-after-the-last-frame": "is not readable zstd data",
    "countless-tiny-records": "decodes to more than 4194304 lines",
    "expands-far-past-its-size": "holds a line longer than 134217728 bytes",
    "frame-cut-short": "ends inside a zstd frame",
    "nested-deeper-than-the-parser-reads": "nests a line deeper",
    "one-line-of-empty-containers": "holds more than 16777216 JSON values",
    "plain-jsonl-under-the-compressed-name": "is not readable zstd data",
}


def test_every_hostile_compressed_rollout_has_its_reason() -> None:
    """A file added to the directory without a reason here would be replayed for no assertion."""
    directory = Path(__file__).resolve().parent / "regressions" / "codex_compressed"
    assert sorted(path.name for path in directory.iterdir()) == sorted(HOSTILE_COMPRESSED_ROLLOUTS)


@pytest.mark.parametrize("use_case", ["emit_codex_v2", "convert_codex_and_audit"])
@pytest.mark.parametrize(("name", "reason"), sorted(HOSTILE_COMPRESSED_ROLLOUTS.items()))
def test_hostile_compressed_rollout_is_refused_for_its_own_reason(
    name: str, reason: str, use_case: str, tmp_path: Path
) -> None:
    """Each hostile compressed rollout is refused by the guard it was written for.

    Under the shipped bounds, and with the refusal's own words: a reader with
    the guard removed refuses some of these files for another reason (a cut
    frame as an empty session), and that must not pass.
    """
    crash = Path(__file__).resolve().parent / "regressions" / "codex_compressed" / name
    rollout = tmp_path / transcript_targets.CODEX_COMPRESSED_ROLLOUT_NAME
    rollout.write_bytes(crash.read_bytes())
    with pytest.raises(ConversionError, match=reason):
        getattr(transcript_targets, use_case)(rollout)


def test_the_compressed_target_lowers_the_decode_bounds_only_while_it_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fuzz input can pass every bound it runs under, and nothing else sees those bounds."""
    raw_records = transcript_targets.raw_records
    names = list(transcript_targets.FUZZ_DECODE_BOUNDS)
    shipped = {name: getattr(raw_records, name) for name in names}
    seen: dict[str, dict[str, int]] = {}

    def watch(use_case: str) -> None:
        real = getattr(transcript_targets, use_case)

        def watching(rollout: Path, **kwargs: Any) -> object:
            seen[use_case] = {name: getattr(raw_records, name) for name in names}
            return real(rollout, **kwargs)

        monkeypatch.setattr(transcript_targets, use_case, watching)

    watch("emit_codex_v2")
    watch("convert_codex_and_audit")
    seed = Path(__file__).resolve().parent / "corpus" / "codex_compressed" / "rollout"
    transcript_targets.codex_compressed_one_input(seed.read_bytes(), tmp_path)
    assert seen == {
        "emit_codex_v2": transcript_targets.FUZZ_DECODE_BOUNDS,
        "convert_codex_and_audit": transcript_targets.FUZZ_DECODE_BOUNDS,
    }
    assert all(transcript_targets.FUZZ_DECODE_BOUNDS[name] < shipped[name] for name in names)
    assert {name: getattr(raw_records, name) for name in names} == shipped
    transcript_targets.codex_compressed_one_input(b"not zstd", tmp_path)
    assert {name: getattr(raw_records, name) for name in names} == shipped


#: Inputs the fuzzer crashed the converters with, kept so each fix stays fixed. They sit
#: outside ``corpus/`` because the converter rejects them, and a seed must convert.
#: ``regressions/codex_compressed/`` holds the hostile shapes of the compressed form instead:
#: written by hand from the committed seeds, each one a file the reader must refuse.
#: ``regressions/codex/subagent-history-*`` are hand-written too: a sub-agent rollout that is
#: all inherited history, one whose records are not objects, and one whose last token count
#: carries totals of the wrong kind, each a rollout the converter must reject as a ``DomainError``.
REGRESSIONS = Path(__file__).resolve().parent / "regressions"


def _regressions() -> list[tuple[str, Path]]:
    return [
        (target.name, crash)
        for target in sorted(REGRESSIONS.iterdir())
        if target.is_dir()
        for crash in sorted(target.iterdir())
        if crash.is_file()
    ]


def test_every_regression_names_a_target() -> None:
    """Anti-vacuity: the regressions exist, and each sits under a registered target."""
    found = _regressions()
    assert len(found) >= 2, found
    assert {name for name, _ in found} <= set(TARGETS)


@pytest.mark.parametrize(
    ("name", "crash"), _regressions(), ids=lambda value: getattr(value, "name", value)
)
def test_fuzzer_crash_stays_fixed(name: str, crash: Path, tmp_path: Path) -> None:
    """A crash the fuzzer found is now rejected or converted.

    A non-string ``uuid`` or ``timestamp`` broke the Claude Code edges sort, and an unhashable
    payload ``type`` broke the Codex tool-use ids; both raised ``TypeError`` past the converter.
    A record ``type``, a ``system`` record's ``subtype`` or a content block's ``type`` that is a
    list did the same in the Claude Code ATIF v2 emitter, which looked each up in a set.
    """
    TARGETS[name](crash.read_bytes(), tmp_path)

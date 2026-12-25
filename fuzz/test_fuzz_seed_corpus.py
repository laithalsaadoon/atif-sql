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

from atif_converter.application import v2_conversion
from atif_converter.domain.errors import ConversionError
from atif_converter.infrastructure.atif_sdk import (
    SEVERITY_ERROR,
    SEVERITY_WARNING,
    ConsolidationError,
    SdkFinding,
)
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


def test_a_document_the_validator_refuses_is_a_finding_unless_the_input_is_to_blame(
    converted: tuple[Any, Any, SourceArchiveWriter, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ERROR finding fails the target; a listed rule is a rejection; a WARNING leaves a document to check."""
    conversion, report, archive, rollout = converted
    warned = dataclasses.replace(
        conversion, findings=(SdkFinding(SEVERITY_WARNING, "planted", "a warning"),)
    )
    transcript_targets.check_stored(warned, report, archive, rollout)
    planted = SdkFinding(SEVERITY_ERROR, "planted", "an error")
    refused = dataclasses.replace(conversion, findings=(planted,))
    with pytest.raises(InvariantViolation, match=r"refuses a document the emitter wrote.*planted"):
        transcript_targets.check_stored(refused, report, archive, rollout)

    monkeypatch.setattr(transcript_targets, "INPUT_REFUSALS", frozenset({"planted"}))
    with pytest.raises(DocumentRefused, match="planted") as raised:
        transcript_targets.check_stored(refused, report, archive, rollout)
    assert isinstance(raised.value, transcript_targets.EXPECTED_REJECTIONS)
    other = dataclasses.replace(
        conversion, findings=(planted, SdkFinding(SEVERITY_ERROR, "unlisted", "another error"))
    )
    with pytest.raises(InvariantViolation, match="unlisted"):
        transcript_targets.check_stored(other, report, archive, rollout)


def test_an_integer_no_document_holds_is_the_inputs_refusal(tmp_path: Path) -> None:
    """The one listed rule, on the input kept for it: the validator refuses, and the target moves on."""
    assert {"integer-out-of-range"} == transcript_targets.INPUT_REFUSALS
    crash = CORPUS.parent / "regressions" / "codex" / "token-count-past-a-64-bit-integer"
    rollout = tmp_path / transcript_targets.CODEX_ROLLOUT_NAME
    rollout.write_bytes(crash.read_bytes())
    conversion, _report = transcript_targets.emit_codex_v2(rollout)
    assert conversion.errors
    assert all("integer-out-of-range" in error for error in conversion.errors)
    TARGETS["codex"](crash.read_bytes(), tmp_path / "target")


@pytest.mark.parametrize("name", ["codex", "codex_compressed", "claude_code"])
def test_a_refused_document_escapes_the_target(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document the validator refuses is not swallowed with the converter's own rejections."""
    use_case = "emit_claude_code_v2" if name == "claude_code" else "emit_codex_v2"
    real = getattr(transcript_targets, use_case)

    def refused(path: Path, **kwargs: Any) -> tuple[Any, Any]:
        conversion, report = real(path, **kwargs)
        finding = SdkFinding(SEVERITY_ERROR, "planted", "an error")
        return dataclasses.replace(conversion, findings=(finding,)), report

    monkeypatch.setattr(transcript_targets, use_case, refused)
    seed = CORPUS / name / ("user-and-assistant" if name == "claude_code" else "rollout")
    with pytest.raises(InvariantViolation, match="planted"):
        TARGETS[name](seed.read_bytes(), tmp_path)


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


NAMESPACE = transcript_targets.EXTENSION_NAMESPACE


def _without_its_number(document: bytes, wanted: str) -> bytes:
    """``document`` with the session number taken off its first agent step that holds ``wanted``."""
    lines = document.split(b"\n")
    for position, line in enumerate(lines):
        record = json.loads(line) if line else {}
        step = record.get("step") or {}
        holds = step.get("actions") if wanted == "action" else _has_text(step)
        if step.get("source") == "agent" and holds:
            ours = step["extensions"][NAMESPACE]
            assert ours.pop("session_step_id") is not None
            ours["response_without_items"] = True
            lines[position] = json.dumps(record).encode()
            return b"\n".join(lines)
    msg = f"the seed has no agent step with {wanted}"
    raise AssertionError(msg)


def _has_text(step: dict[str, Any]) -> bool:
    return any(part.get("type") == "text" and part.get("text") for part in step.get("content", []))


@pytest.mark.parametrize("wanted", ["text", "action"])
def test_a_step_with_text_or_an_action_and_no_number_is_a_finding(
    wanted: str, converted: tuple[Any, Any, SourceArchiveWriter, Path]
) -> None:
    """The step-level relations read numbered steps: one without its number is in none of them."""
    conversion, report, archive, rollout = converted
    planted = dataclasses.replace(
        conversion,
        trajectories_document=_without_its_number(conversion.trajectories_document, wanted),
    )
    with pytest.raises(InvariantViolation, match="states no session number"):
        transcript_targets.check_stored(planted, report, archive, rollout)


def _step(source: str, **members: Any) -> dict[str, Any]:
    step = {"step_id": 1, "source": source, "content": [{"type": "text", "text": "words"}]}
    return {"type": "step", "trajectory_id": "t", "step": {**step, **members}}


def _result_with_no_call(source: str = "agent", **members: Any) -> dict[str, Any]:
    action = {
        "action_id": "toolu_gone",
        "name": "tool_output",
        "output": [{"type": "text", "text": "words"}],
        "extensions": {NAMESPACE: {"orphan_result": True}},
    }
    content = [{"type": "action", "action_id": "toolu_gone"}]
    return _step(source, content=content, actions=[{**action, **members}])


def _calls(*actions: dict[str, Any], **members: Any) -> dict[str, Any]:
    """An agent step that holds no text and ``actions``."""
    content = [{"type": "action", "action_id": action["action_id"]} for action in actions]
    return _step("agent", content=content, actions=list(actions), **members)


def _trajectory(agent: str) -> dict[str, Any]:
    return {"type": "trajectory", "trajectory_id": "t", "trajectory": {"agent": {"name": agent}}}


CODEX = _trajectory("codex")
CLAUDE_CODE = _trajectory("claude-code")
_SCRIPT = {"action_id": "call_script", "name": "exec"}
_ANSWERED = {"action_id": "call_a", "name": "exec_command", "end_time": "2026-11-02T10:00:09Z"}
_CHILD = {**_ANSWERED, "parent_action_id": "call_script"}


@pytest.mark.parametrize(
    ("trajectory", "record"),
    [
        (CODEX, _step("system", error={"message": "words"})),
        (CODEX, _step("system", compaction={"boundary": "replace"})),
        (CLAUDE_CODE, _result_with_no_call()),
        (CLAUDE_CODE, _result_with_no_call(name="Bash")),
        (CLAUDE_CODE, _calls({"action_id": "toolu_a", "name": "Bash"}, event_ids=["a1#copy"])),
        (CLAUDE_CODE, _calls({"action_id": "toolu_a", "name": "Bash"}, event_ids=["a1#copy~"])),
        (CLAUDE_CODE, _calls({**_ANSWERED, "name": "Read"}, event_ids=["u1~"])),
        (CODEX, _calls({"action_id": "call_a", "name": "exec_command"})),
        (CODEX, _calls(_SCRIPT, _CHILD)),
        (CODEX, _step("agent", original_trajectory_id="parent")),
        (CODEX, _step("user", extensions={NAMESPACE: {"session_step_id": 1}})),
        (CODEX, _step("agent", content=[{"type": "reasoning", "reasoning": {"text": "why"}}])),
        (CODEX, _step("agent", content=[], metrics={"input_tokens": 1})),
    ],
    ids=[
        "error",
        "compaction",
        "result-with-no-call",
        "named-result-with-no-call",
        "calls-of-a-repeated-record",
        "calls-of-a-record-repeated-twice",
        "named-result-of-a-repeated-record",
        "unanswered-call",
        "unanswered-script-and-its-call",
        "copy",
        "numbered",
        "reasoning",
        "usage",
    ],
)
def test_a_step_that_may_state_no_number_is_no_finding(
    trajectory: dict[str, Any], record: dict[str, Any]
) -> None:
    """The kinds the converter documents as outside the numbered list, and a step that holds nothing to lose."""
    assert transcript_targets.unnumbered_steps([trajectory, record]) == []


@pytest.mark.parametrize(
    ("trajectory", "record"),
    [
        (CODEX, _step("user")),
        (CODEX, _step("agent")),
        (CODEX, _step("system")),
        (CODEX, _step("agent", error={"message": "words"})),
        (CLAUDE_CODE, _result_with_no_call(extensions={})),
        (CLAUDE_CODE, _result_with_no_call("user")),
        (CODEX, _calls(_ANSWERED)),
        (CODEX, _calls(_SCRIPT, {**_CHILD, "parent_action_id": "call_other"})),
        (CODEX, _calls({**_SCRIPT, "output": [{"type": "text", "text": "ok"}]}, _CHILD)),
        (CLAUDE_CODE, _calls({"action_id": "toolu_a", "name": "Bash"})),
        (CODEX, _calls({**_ANSWERED, "action_id": "call_b"}, event_ids=["fc_1#copy"])),
    ],
    ids=[
        "user",
        "agent",
        "system",
        "agent-error",
        "unmarked-result",
        "user-result",
        "answered-call",
        "call-of-another-script",
        "call-of-an-answered-script",
        "claude-code-unanswered-call",
        "codex-answered-call-of-a-copy",
    ],
)
def test_any_other_step_with_no_number_is_a_finding(
    trajectory: dict[str, Any], record: dict[str, Any]
) -> None:
    """Each kind is told by what makes it that kind, so nothing near one passes as it."""
    (found,) = transcript_targets.unnumbered_steps([trajectory, record])
    assert found.startswith("step 1 of t")


def test_a_scripts_call_is_outside_the_list_with_its_script_in_whichever_step() -> None:
    """A script with no output and the call it made can be two steps: neither is a finding."""
    alone = _calls(_CHILD)
    assert transcript_targets.unnumbered_steps([CODEX, _calls(_SCRIPT), alone]) == []
    copied = _calls(_SCRIPT, original_trajectory_id="parent")
    assert transcript_targets.unnumbered_steps([CODEX, copied, alone]) == []
    answered = _calls(
        {**_SCRIPT, "end_time": "2026-11-02T10:00:09Z"},
        extensions={NAMESPACE: {"session_step_id": 2}},
    )
    (found,) = transcript_targets.unnumbered_steps([CODEX, answered, alone])
    assert found.startswith("step 1 of t")


def _events(trajectory_id: str, *event_ids: str, **members: Any) -> dict[str, Any]:
    """A step of ``trajectory_id`` made of ``event_ids``."""
    record = _step("agent", event_ids=list(event_ids), **members)
    return {**record, "trajectory_id": trajectory_id}


_SIBLING = {**_trajectory("claude-code"), "trajectory_id": "t#retry-1"}


def test_a_copy_that_holds_an_event_of_no_own_step_is_a_finding() -> None:
    """A copy is what its trajectory's step held: an event of its own is in no row."""
    own = _events("t", "result", "second answer")
    copy = _events("t#retry-1", "result", "first answer", original_trajectory_id="t")
    (found,) = transcript_targets.copies_that_hold_their_own([CLAUDE_CODE, own, _SIBLING, copy])
    assert found == "step 1 of t#retry-1, a copy of t, holds ['first answer']"
    answered = {"action_id": "toolu_a", "name": "Bash", "event_ids": ["call", "late result"]}
    calls = _events("t#retry-1", "call", original_trajectory_id="t", actions=[answered])
    declared = _events("t", "call", actions=[{**answered, "event_ids": ["call"]}])
    (found,) = transcript_targets.copies_that_hold_their_own(
        [CLAUDE_CODE, declared, _SIBLING, calls]
    )
    assert found.endswith("holds ['late result']")


def test_a_copy_of_what_the_sessions_own_steps_hold_is_no_finding() -> None:
    """The step as it stood before the branch, and a Codex fork's copy of another thread."""
    own = _events("t", "result", "second answer", "late result")
    left = _events("t#retry-1", "first answer")
    as_it_stood = _events("t#retry-1", "result", original_trajectory_id="t")
    records = [CLAUDE_CODE, own, _SIBLING, as_it_stood, left]
    assert transcript_targets.copies_that_hold_their_own(records) == []
    of_another_thread = _events("t", "copied", original_trajectory_id="parent thread")
    assert transcript_targets.copies_that_hold_their_own([CODEX, of_another_thread, own]) == []


def test_a_stored_copy_that_holds_its_own_event_fails_the_check(
    converted: tuple[Any, Any, SourceArchiveWriter, Path],
) -> None:
    """The check runs on what a conversion stores: a planted copy fails the target."""
    conversion, report, archive, rollout = converted
    sibling = json.dumps({**_SIBLING, "session_id": conversion.session_id})
    copy = _events(
        "t#retry-1",
        "an event of no other step",
        original_trajectory_id="t#retry-1",
        extensions={NAMESPACE: {"session_step_id": 1}},
    )
    planted = dataclasses.replace(
        conversion,
        trajectories_document=conversion.trajectories_document
        + f"{sibling}\n".encode()
        + f"{json.dumps({**copy, 'session_id': conversion.session_id})}\n".encode(),
    )
    with pytest.raises(InvariantViolation, match="marked as a copy holds an event of no own step"):
        transcript_targets.check_stored(planted, report, archive, rollout)


@pytest.mark.parametrize("name", ["codex", "codex_compressed", "claude_code"])
def test_a_stream_the_sdk_cannot_consolidate_is_a_finding(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The emitters wrote the stream: its refusal is theirs, however the use case raises it."""

    def refuse(*_args: object, **_kwargs: object) -> None:
        msg = "the SDK could not consolidate the events document: planted"
        raise ConsolidationError(msg)

    monkeypatch.setattr(v2_conversion, "consolidate_events", refuse)
    seed = CORPUS / name / ("user-and-assistant" if name == "claude_code" else "rollout")
    with pytest.raises(InvariantViolation, match=r"cannot consolidate.*planted"):
        TARGETS[name](seed.read_bytes(), tmp_path)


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
    A Claude Code ``message.id`` that is a number or a list left its step with no number:
    the numbered list filed the response under the id's text and the emitter read no id.
    A ``timestamp`` that ``datetime`` reads and RFC 3339 does not (a space for the ``T``, a
    time with no colons) was written to the events as it stood, and the SDK consolidated
    nothing of the session. A Codex rollback to a point inside a step the undone turn had
    added to (a second output for a call the rollout does not hold) left that step in the
    sibling trajectory as a copy, with the second output in no step of the session's own.
    Two Claude Code records with no ``uuid``, each at the same place of its own transcript,
    had one event id, so the step of one came out of the consolidation with no number.
    A Claude Code record with no ``message.id`` and no reasoning count, added to the step
    of a record that states one, left a step that reasons more than it writes.
    """
    TARGETS[name](crash.read_bytes(), tmp_path)

# SPDX-License-Identifier: Apache-2.0
"""Replay the committed seed corpus through the fuzz targets, with no fuzzing engine.

This is the half of the fuzzing that runs in ``mise run check``: every seed
under ``corpus/<target>/`` goes through the same function the Atheris harness
drives, so a converter change that makes a seed raise anything but a
``DomainError`` fails here before a fuzzer ever runs. The seeds must also reach
a successful conversion (a corpus the converter rejects outright would start
the fuzzer at the front door), and a planted unexpected exception must escape
the target, which is what makes the harness report a crash.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import transcript_targets
from transcript_targets import TARGETS

from atif_converter.domain.errors import ConversionError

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
    """Every seed converts: none is rejected, so each starts the fuzzer past the reader."""
    monkeypatch.setattr(transcript_targets, "EXPECTED_REJECTIONS", ())
    TARGETS[name](seed.read_bytes(), tmp_path)


@pytest.mark.parametrize("name", sorted(TARGETS))
@pytest.mark.parametrize(
    "data", [b"", b"\xff\xfe not utf-8\n", b'[]\n1\n"x"\nnull\n{\n', b"\x00\x00\x00"]
)
def test_malformed_input_is_rejected_or_converted(name: str, data: bytes, tmp_path: Path) -> None:
    """Empty, non-UTF-8, non-object and truncated JSONL never escape as a crash."""
    TARGETS[name](data, tmp_path)


def test_empty_session_is_an_expected_rejection(tmp_path: Path) -> None:
    """An empty transcript is the converter's ``EmptySessionError``, a ``DomainError``."""
    with pytest.raises(transcript_targets.EXPECTED_REJECTIONS):
        transcript_targets.convert_and_audit(
            transcript_targets.write_claude_code_session(b"", tmp_path)
        )


@pytest.mark.parametrize(
    ("name", "use_case"),
    [
        ("claude_code", "convert_and_audit"),
        ("codex", "convert_codex_and_audit"),
        ("codex_compressed", "convert_codex_and_audit"),
    ],
)
def test_unexpected_exception_escapes(
    name: str, use_case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A planted ``KeyError`` in the use case reaches the caller: the harness reports it."""

    def explode(*_args: object, **_kwargs: object) -> None:
        raise KeyError(use_case)

    monkeypatch.setattr(transcript_targets, use_case, explode)
    with pytest.raises(KeyError, match=use_case):
        TARGETS[name](b"{}\n", tmp_path)


def test_domain_error_is_swallowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A ``DomainError`` from the use case is the documented rejection, not a finding."""

    def reject(*_args: object, **_kwargs: object) -> None:
        msg = "refused"
        raise ConversionError(msg)

    monkeypatch.setattr(transcript_targets, "convert_and_audit", reject)
    TARGETS["claude_code"](b"{}\n", tmp_path)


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


@pytest.mark.parametrize(("name", "reason"), sorted(HOSTILE_COMPRESSED_ROLLOUTS.items()))
def test_hostile_compressed_rollout_is_refused_for_its_own_reason(
    name: str, reason: str, tmp_path: Path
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
        transcript_targets.convert_codex_and_audit(rollout)


def test_the_compressed_target_lowers_the_decode_bounds_only_while_it_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fuzz input can pass every bound it runs under, and nothing else sees those bounds."""
    raw_records = transcript_targets.raw_records
    names = list(transcript_targets.FUZZ_DECODE_BOUNDS)
    shipped = {name: getattr(raw_records, name) for name in names}
    seen: dict[str, int] = {}
    real = transcript_targets.convert_codex_and_audit

    def watching(rollout: Path) -> object:
        seen.update({name: getattr(raw_records, name) for name in names})
        return real(rollout)

    monkeypatch.setattr(transcript_targets, "convert_codex_and_audit", watching)
    seed = Path(__file__).resolve().parent / "corpus" / "codex_compressed" / "rollout"
    transcript_targets.codex_compressed_one_input(seed.read_bytes(), tmp_path)
    assert seen == transcript_targets.FUZZ_DECODE_BOUNDS
    assert all(seen[name] < shipped[name] for name in names)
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
    """
    TARGETS[name](crash.read_bytes(), tmp_path)

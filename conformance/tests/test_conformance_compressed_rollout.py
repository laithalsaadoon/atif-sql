# SPDX-License-Identifier: Apache-2.0

"""The tool reads a Codex rollout stored zstd-compressed, and sees a reader that does not.

Codex stores a cold rollout as ``rollout-<ts>-<uuid>.jsonl.zst``
(``codex-rs/rollout/src/compression.rs`` at ``rust-v0.177.1``, behind the
``local_thread_store_compression`` feature). A form one reader was taught and
another was not fails nowhere: the session is simply not listed. These tests
hold the tool's own scan to the form, and hold the report to drift when the
converter or the corpus's discovery stops reading it.
"""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING

import pytest
from conformance_engine_helpers import ensure_ducklake, run_engine, without_reference
from conformance_helpers import (
    CODEX_COMPRESSED_ROLLOUT,
    CODEX_FIXTURES,
    CODEX_ROLLOUT,
    codex_frame,
    copy_codex_fixtures,
    make_options,
    read_records,
)

from atif_conformance import scan
from atif_conformance.live_codex.recorder import _Tree
from atif_conformance.model import SessionSet, Status
from atif_conformance.runner import run
from atif_conformance.scan import discover_transcripts, scan_transcripts
from atif_conformance.sessions import session_set_from_root
from atif_converter.domain.agents import AgentSource
from atif_corpus.domain import source_layout

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from atif_conformance.model import Result
    from atif_conformance.report import Report

_COMPRESSED_NAME = CODEX_COMPRESSED_ROLLOUT.rsplit("/", 1)[1]


def _scan(root: Path) -> tuple[scan.Inventory, scan.ScanStats]:
    return scan_transcripts(discover_transcripts(root, AgentSource.CODEX), AgentSource.CODEX)


def _rows(report: Report) -> dict[str, Result]:
    return {row.check: row for row in report.results}


def _local(tmp_path: Path, root: Path, *legs: str) -> Report:
    options = make_options(
        tmp_path / "work",
        agents=(AgentSource.CODEX,),
        sources=("local",),
        legs=legs,
        codex_dir=root,
        offline=False,
    )
    return run(options)


def _cut_short(frame: bytes) -> bytes:
    return frame[: len(frame) // 2]


def _bytes_after_the_frame(frame: bytes) -> bytes:
    return frame + b"trailing bytes that are not a frame"


def _plain_jsonl(_frame: bytes) -> bytes:
    return b'{"type": "session_meta"}\n'


def _no_bytes(_frame: bytes) -> bytes:
    return b""


def _plain_names_only(path: Path, *, compressed_ok: bool = False) -> bool:
    """The suffix check as it was before the compressed form was taught."""
    del compressed_ok
    return path.name.endswith(".jsonl")


class TestTheScanReadsTheCompressedForm:
    def test_the_fixture_is_what_codex_writes(self) -> None:
        """One frame at level 3 whose header carries the content size, as ``encode_zstd_to_writer`` writes."""
        stored = (CODEX_FIXTURES / CODEX_COMPRESSED_ROLLOUT).read_bytes()
        records = read_records(CODEX_FIXTURES / CODEX_COMPRESSED_ROLLOUT)
        plain = "".join(line for line in _plain_text(stored))
        assert stored == codex_frame(plain.encode("utf-8"))
        assert records[0]["type"] == "session_meta"

    def test_a_compressed_rollout_is_a_session_and_every_record_is_read(
        self, tmp_path: Path
    ) -> None:
        root = copy_codex_fixtures(tmp_path / "sessions")
        found = session_set_from_root(AgentSource.CODEX, "local", root)
        assert isinstance(found, SessionSet)
        assert root / CODEX_COMPRESSED_ROLLOUT in found.sessions
        inventory, stats = _scan(root)
        expected = sum(len(read_records(path)) for path in found.sessions)
        assert (inventory.records, stats.files, stats.unparsed_lines) == (expected, 10, 0)
        assert stats.unreadable_files == 0

    def test_the_plain_file_hides_its_compressed_sibling(self, tmp_path: Path) -> None:
        """Codex's ``should_skip_compressed_sibling``: while both exist, the plain file is the session."""
        root = copy_codex_fixtures(tmp_path / "sessions")
        plain = root / CODEX_ROLLOUT
        plain.with_name(plain.name + ".zst").write_bytes(codex_frame(plain.read_bytes()))
        names = [found.path.name for found in discover_transcripts(root, AgentSource.CODEX)]
        assert names.count(plain.name) == 1
        assert plain.name + ".zst" not in names

    def test_a_broken_link_under_the_plain_name_does_not_hide_the_compressed_rollout(
        self, tmp_path: Path
    ) -> None:
        root = copy_codex_fixtures(tmp_path / "sessions")
        compressed = root / CODEX_COMPRESSED_ROLLOUT
        compressed.with_name(compressed.name.removesuffix(".zst")).symlink_to("not-there")
        names = [found.path.name for found in discover_transcripts(root, AgentSource.CODEX)]
        assert compressed.name in names

    def test_only_a_rollout_has_the_form(self, tmp_path: Path) -> None:
        (tmp_path / "notes.jsonl.zst").write_bytes(codex_frame(b"{}\n"))
        (tmp_path / "rollout-a.zst").write_bytes(codex_frame(b"{}\n"))
        (tmp_path / "session.jsonl.zst").write_bytes(codex_frame(b"{}\n"))
        assert discover_transcripts(tmp_path, AgentSource.CODEX) == []
        assert discover_transcripts(tmp_path, AgentSource.CLAUDE_CODE) == []

    def test_a_last_line_cut_short_inside_the_frame_is_counted(self, tmp_path: Path) -> None:
        path = tmp_path / "rollout-a.jsonl.zst"
        path.write_bytes(codex_frame(b'{"type": "session_meta", "payload": {}}\n{"type": "ev'))
        inventory, stats = _scan(tmp_path)
        assert (inventory.records, stats.unparsed_lines, stats.partial_last_lines) == (1, 1, 1)

    def test_a_line_longer_than_many_decode_steps_is_read_whole(self, tmp_path: Path) -> None:
        """A line arrives in pieces when it compresses badly: it is still one record."""
        noise = b"".join(
            hashlib.sha256(bytes([n % 256, n // 256])).digest() for n in range(750)
        ).hex()
        lines = [
            json.dumps({"type": "session_meta", "payload": {}}),
            json.dumps({"type": "event_msg", "payload": {"type": "made_up", "text": noise}}),
            json.dumps({"type": "event_msg", "payload": {"type": "made_up", "text": noise[::-1]}}),
        ]
        path = tmp_path / "rollout-a.jsonl.zst"
        path.write_bytes(codex_frame(("\n".join(lines) + "\n").encode("utf-8")))
        assert path.stat().st_size > 8 * 4096, "several decode steps per line"
        inventory, stats = _scan(tmp_path)
        assert (inventory.records, stats.unparsed_lines, stats.partial_last_lines) == (3, 0, 0)

    @pytest.mark.parametrize(
        "damage",
        [_cut_short, _bytes_after_the_frame, _plain_jsonl, _no_bytes],
        ids=lambda f: f.__name__,
    )
    def test_a_damaged_compressed_rollout_is_not_run_never_a_pass(
        self, tmp_path: Path, damage: Callable[[bytes], bytes]
    ) -> None:
        root = copy_codex_fixtures(tmp_path / "sessions")
        path = root / CODEX_COMPRESSED_ROLLOUT
        path.write_bytes(damage(path.read_bytes()))
        _inventory, stats = _scan(root)
        assert (stats.files, stats.unreadable_files) == (9, 1)
        report = _local(tmp_path, root, "shapes")
        assert _rows(report)["read-sessions"].status is Status.NOT_RUN

    def test_output_past_the_bound_is_unreadable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(scan, "MAX_DECODED_BYTES", 64 * 1024)
        path = tmp_path / "rollout-a.jsonl.zst"
        path.write_bytes(codex_frame(b" " * (8 * 1024 * 1024)))
        _inventory, stats = _scan(tmp_path)
        assert (stats.files, stats.unreadable_files) == (0, 1)

    def test_the_recorder_lists_a_rollout_in_either_form(self, tmp_path: Path) -> None:
        tree = _Tree(tmp_path)
        day = tree.sessions / "2026" / "01" / "03"
        day.mkdir(parents=True)
        (day / "rollout-a.jsonl").write_bytes(b"{}\n")
        (day / "rollout-b.jsonl.zst").write_bytes(codex_frame(b"{}\n"))
        (day / "rollout-compress-locked-c.tmp").write_bytes(b"")
        assert sorted(path.name for path in tree.rollouts()) == [
            "rollout-a.jsonl",
            "rollout-b.jsonl.zst",
        ]


def _plain_text(stored: bytes) -> list[str]:
    import zstandard

    data = zstandard.ZstdDecompressor().decompressobj().decompress(stored)
    return data.decode("utf-8").splitlines(keepends=True)


class TestAReaderThatWasNotTaughtIsDrift:
    """Rule 13: each reader of the form, untaught, is a drift row naming where to teach it."""

    def test_a_converter_that_refuses_the_form_is_convert_drift(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from atif_converter.infrastructure import harbor_adapter

        monkeypatch.setattr(
            harbor_adapter,
            "is_transcript_name",
            _plain_names_only,
        )
        root = copy_codex_fixtures(tmp_path / "sessions")
        row = _rows(_local(tmp_path, root, "shapes", "convert"))["convert"]
        assert row.status is Status.DRIFT
        assert any(_COMPRESSED_NAME in line for line in row.evidence)

    def test_a_corpus_that_never_lists_the_form_is_materialize_drift(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ensure_ducklake()
        monkeypatch.setattr(source_layout, "_COMPRESSED_SUFFIX", ".not-taught")
        without_reference(monkeypatch)
        row = _rows(run_engine(tmp_path))["materialize"]
        assert row.status is Status.DRIFT
        (line,) = row.evidence
        assert _COMPRESSED_NAME in line
        assert "reads no session id from its file name" in line
        assert row.fix_here[0].file == (
            "packages/atif-corpus/src/atif_corpus/domain/source_layout.py"
        )

    def test_taught_everywhere_the_compressed_session_reaches_the_corpus(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ensure_ducklake()
        without_reference(monkeypatch)
        row = _rows(run_engine(tmp_path))["materialize"]
        assert row.status is Status.PASS
        assert any(line.startswith("codex: 10 of 10 session(s)") for line in row.evidence)

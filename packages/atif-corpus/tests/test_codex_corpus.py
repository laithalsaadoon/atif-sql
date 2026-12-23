# SPDX-License-Identifier: Apache-2.0

"""Codex discovery and materialization: the depth-3 layout end to end.

The Claude Code equivalents live in ``test_infrastructure.py`` and
``test_materialize.py``; this module covers what a three-level source root
changes, and pins the behaviors that would silently destroy a corpus if the
generalized scanner lost them: a directory that cannot be LISTED at ANY level
must not make its sessions look deleted.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest
from corpus_fixtures import LIVE_NS, NOW_NS, STALE_NS, write_session

from atif_corpus.application.materialize import CorpusAgentMismatchError, materialize
from atif_corpus.domain.agents import AgentSource
from atif_corpus.domain.layout import CorpusLayout
from atif_corpus.domain.source_layout import CLAUDE_CODE_LAYOUT, CODEX_LAYOUT
from atif_corpus.infrastructure.fake_converter import FakeConverter
from atif_corpus.infrastructure.scanner import scan_source_root, scan_sources

SESSION_A = "01a09182-2858-7f42-936b-7f027b341fdf"
SESSION_B = "01a08db0-09a9-7b02-b690-62b5323644ff"


def write_rollout(
    sessions_root: Path,
    session_id: str,
    *,
    mtime_ns: int,
    day: tuple[str, str, str] = ("2026", "09", "11"),
) -> Path:
    """Create one rollout in Codex's ``<YYYY>/<MM>/<DD>/`` layout with a fixed mtime."""
    day_dir = sessions_root.joinpath(*day)
    day_dir.mkdir(parents=True, exist_ok=True)
    rollout = day_dir / f"rollout-{day[0]}-{day[1]}-{day[2]}T00-00-00-{session_id}.jsonl"
    rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": session_id}}) + "\n")
    os.utime(rollout, ns=(mtime_ns, mtime_ns))
    return rollout


@pytest.fixture
def codex_source_root(tmp_path: Path) -> Path:
    root = tmp_path / "sessions"
    root.mkdir()
    return root


class TestCodexDiscovery:
    def test_finds_rollouts_three_levels_down(self, codex_source_root: Path) -> None:
        write_rollout(codex_source_root, SESSION_A, mtime_ns=STALE_NS)
        write_rollout(codex_source_root, SESSION_B, mtime_ns=STALE_NS, day=("2026", "09", "10"))
        sessions = scan_source_root(codex_source_root, CODEX_LAYOUT)
        assert {session.session_id for session in sessions} == {SESSION_A, SESSION_B}

    def test_session_id_is_the_filename_uuid_not_the_stem(self, codex_source_root: Path) -> None:
        write_rollout(codex_source_root, SESSION_A, mtime_ns=STALE_NS)
        session = scan_source_root(codex_source_root, CODEX_LAYOUT)[0]
        assert session.session_id == SESSION_A
        assert Path(session.session_jsonl).stem != SESSION_A

    def test_a_rollout_carries_exactly_one_source_file(self, codex_source_root: Path) -> None:
        """No side-file tree exists for a rollout, so the watermark has one entry."""
        rollout = write_rollout(codex_source_root, SESSION_A, mtime_ns=STALE_NS)
        session = scan_source_root(codex_source_root, CODEX_LAYOUT)[0]
        assert session.source_files == (str(rollout),)

    def test_a_sibling_directory_named_after_a_rollout_is_not_walked(
        self, codex_source_root: Path
    ) -> None:
        """``has_side_files=False`` means a lookalike dir cannot inflate the watermark."""
        rollout = write_rollout(codex_source_root, SESSION_A, mtime_ns=STALE_NS)
        decoy = rollout.parent / rollout.stem
        decoy.mkdir()
        (decoy / "agent-x.jsonl").write_text("{}\n")
        session = scan_source_root(codex_source_root, CODEX_LAYOUT)[0]
        assert session.source_files == (str(rollout),)

    def test_a_non_rollout_jsonl_is_skipped(self, codex_source_root: Path) -> None:
        """Codex keeps other JSONL beside its rollouts; only rollouts are sessions."""
        write_rollout(codex_source_root, SESSION_A, mtime_ns=STALE_NS)
        (codex_source_root / "2026" / "09" / "11" / "history.jsonl").write_text("{}\n")
        sessions = scan_source_root(codex_source_root, CODEX_LAYOUT)
        assert [session.session_id for session in sessions] == [SESSION_A]

    def test_a_missing_root_yields_an_empty_scan(self, tmp_path: Path) -> None:
        assert scan_source_root(tmp_path / "nope", CODEX_LAYOUT) == ()

    def test_scan_is_sorted_by_session_id(self, codex_source_root: Path) -> None:
        write_rollout(codex_source_root, SESSION_B, mtime_ns=STALE_NS)
        write_rollout(codex_source_root, SESSION_A, mtime_ns=STALE_NS)
        sessions = scan_source_root(codex_source_root, CODEX_LAYOUT)
        assert [session.session_id for session in sessions] == sorted(
            [session.session_id for session in sessions]
        )


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
class TestUnlistableIntermediateDirectories:
    def test_an_unlistable_day_dir_is_reported_not_treated_as_empty(
        self, codex_source_root: Path
    ) -> None:
        """Three levels means three chances to mistake 'cannot open' for 'empty'."""
        write_rollout(codex_source_root, SESSION_A, mtime_ns=STALE_NS)
        day_dir = codex_source_root / "2026" / "09" / "11"
        day_dir.chmod(0o000)
        try:
            scan = scan_sources(codex_source_root, CODEX_LAYOUT)
        finally:
            day_dir.chmod(stat.S_IRWXU)
        assert scan.sessions == ()
        assert str(day_dir) in scan.unlistable_dirs

    def test_an_unlistable_month_dir_is_reported(self, codex_source_root: Path) -> None:
        write_rollout(codex_source_root, SESSION_A, mtime_ns=STALE_NS)
        month_dir = codex_source_root / "2026" / "09"
        month_dir.chmod(0o000)
        try:
            scan = scan_sources(codex_source_root, CODEX_LAYOUT)
        finally:
            month_dir.chmod(stat.S_IRWXU)
        assert scan.sessions == ()
        assert str(month_dir) in scan.unlistable_dirs

    def test_an_unlistable_day_dir_does_not_ghost_its_sessions(
        self, codex_source_root: Path, tmp_path: Path
    ) -> None:
        """The data-loss case: absence behind a closed door is not deletion."""
        corpus_root = tmp_path / "corpus"
        write_rollout(codex_source_root, SESSION_A, mtime_ns=STALE_NS)
        first = _materialize_codex(codex_source_root, corpus_root)
        assert first.materialized_count == 1
        session_dir = CorpusLayout(corpus_root=corpus_root).session_dir(SESSION_A)
        assert session_dir.is_dir()

        day_dir = codex_source_root / "2026" / "09" / "11"
        day_dir.chmod(0o000)
        try:
            second = _materialize_codex(codex_source_root, corpus_root)
        finally:
            day_dir.chmod(stat.S_IRWXU)
        assert second.removed_session_ids == ()
        assert session_dir.is_dir(), "artifacts were removed over a permission error"
        assert SESSION_A in second.unreadable_session_ids


def _materialize_codex(source_root: Path, corpus_root: Path, **kwargs: object):
    """One Codex materialization pass with the fake converter and a pinned clock."""
    return materialize(
        source_root=source_root,
        corpus_root=corpus_root,
        converter=FakeConverter(),
        materialized_at="2026-09-11T00:00:00Z",
        harbor_version="0.22.0",
        converter_version="0.1.0",
        now_ns=NOW_NS,
        source_layout=CODEX_LAYOUT,
        **kwargs,  # type: ignore[arg-type]
    )


class TestCodexMaterialization:
    def test_materializes_a_rollout_with_the_full_contract_layout(
        self, codex_source_root: Path, tmp_path: Path
    ) -> None:
        corpus_root = tmp_path / "corpus"
        write_rollout(codex_source_root, SESSION_A, mtime_ns=STALE_NS)
        report = _materialize_codex(codex_source_root, corpus_root)
        assert report.materialized_count == 1
        layout = CorpusLayout(corpus_root=corpus_root)
        for path in (
            layout.trajectory_document_path(SESSION_A),
            layout.loss_report_path(SESSION_A),
            layout.edges_path(SESSION_A),
            layout.meta_path(SESSION_A),
        ):
            assert path.is_file(), f"missing artifact {path.name}"

    def test_meta_json_records_the_agent(self, codex_source_root: Path, tmp_path: Path) -> None:
        """Provenance: a corpus copied out of place still says what wrote it."""
        corpus_root = tmp_path / "corpus"
        write_rollout(codex_source_root, SESSION_A, mtime_ns=STALE_NS)
        _materialize_codex(codex_source_root, corpus_root)
        meta = json.loads(CorpusLayout(corpus_root=corpus_root).meta_path(SESSION_A).read_text())
        assert meta["agent"] == AgentSource.CODEX.value
        assert meta["session_id"] == SESSION_A

    def test_a_live_rollout_is_skipped_then_materialized_once_quiescent(
        self, codex_source_root: Path, tmp_path: Path
    ) -> None:
        corpus_root = tmp_path / "corpus"
        rollout = write_rollout(codex_source_root, SESSION_A, mtime_ns=LIVE_NS)
        first = _materialize_codex(codex_source_root, corpus_root)
        assert first.materialized_count == 0
        assert first.skipped_live_count == 1
        os.utime(rollout, ns=(STALE_NS, STALE_NS))
        second = _materialize_codex(codex_source_root, corpus_root)
        assert second.materialized_count == 1

    def test_a_second_pass_is_a_noop(self, codex_source_root: Path, tmp_path: Path) -> None:
        corpus_root = tmp_path / "corpus"
        write_rollout(codex_source_root, SESSION_A, mtime_ns=STALE_NS)
        _materialize_codex(codex_source_root, corpus_root)
        second = _materialize_codex(codex_source_root, corpus_root)
        assert second.materialized_count == 0
        assert second.up_to_date_count == 1

    def test_a_deleted_rollout_keeps_its_corpus_dir_marked(
        self, codex_source_root: Path, tmp_path: Path
    ) -> None:
        corpus_root = tmp_path / "corpus"
        rollout = write_rollout(codex_source_root, SESSION_A, mtime_ns=STALE_NS)
        write_rollout(codex_source_root, SESSION_B, mtime_ns=STALE_NS)
        _materialize_codex(codex_source_root, corpus_root)
        rollout.unlink()
        report = _materialize_codex(codex_source_root, corpus_root)
        assert report.removed_session_ids == (SESSION_A,)
        layout = CorpusLayout(corpus_root=corpus_root)
        assert layout.trajectory_document_path(SESSION_A).is_file()
        meta = json.loads(layout.meta_path(SESSION_A).read_text(encoding="utf-8"))
        assert meta["source_present"] is False

    def test_a_touched_rollout_rematerializes(
        self, codex_source_root: Path, tmp_path: Path
    ) -> None:
        corpus_root = tmp_path / "corpus"
        rollout = write_rollout(codex_source_root, SESSION_A, mtime_ns=STALE_NS)
        _materialize_codex(codex_source_root, corpus_root)
        newer = STALE_NS + 1_000_000_000
        os.utime(rollout, ns=(newer, newer))
        report = _materialize_codex(codex_source_root, corpus_root)
        assert report.materialized_count == 1


def compress_rollout(rollout: Path) -> Path:
    """Replace a plain rollout with its ``.jsonl.zst`` form, as Codex does: same mtime.

    The corpus reads names and mtimes only, so the bytes here need not be zstd.
    """
    mtime_ns = rollout.stat().st_mtime_ns
    compressed = rollout.with_name(rollout.name + ".zst")
    compressed.write_bytes(rollout.read_bytes())
    os.utime(compressed, ns=(mtime_ns, mtime_ns))
    rollout.unlink()
    return compressed


class TestCompressedRollouts:
    """Codex stores a cold rollout as ``rollout-<ts>-<uuid>.jsonl.zst`` (0.177.1, flag-gated)."""

    def test_a_compressed_rollout_is_discovered_under_the_same_session_id(
        self, codex_source_root: Path
    ) -> None:
        compressed = compress_rollout(
            write_rollout(codex_source_root, SESSION_A, mtime_ns=STALE_NS)
        )
        (session,) = scan_source_root(codex_source_root, CODEX_LAYOUT)
        assert session.session_id == SESSION_A
        assert session.session_jsonl == str(compressed)
        assert dict(session.source_mtimes) == {str(compressed): STALE_NS}

    def test_the_plain_file_wins_while_both_forms_exist(self, codex_source_root: Path) -> None:
        rollout = write_rollout(codex_source_root, SESSION_A, mtime_ns=STALE_NS)
        rollout.with_name(rollout.name + ".zst").write_bytes(b"made-up bytes")
        (session,) = scan_source_root(codex_source_root, CODEX_LAYOUT)
        assert session.session_jsonl == str(rollout)
        assert list(session.source_mtimes) == [str(rollout)]

    def test_names_that_only_resemble_a_compressed_rollout_are_skipped(
        self, codex_source_root: Path
    ) -> None:
        day = codex_source_root / "2026" / "09" / "11"
        day.mkdir(parents=True)
        for name in (
            f"rollout-2026-09-11T00-00-00-{SESSION_A}.zst",
            f"rollout-2026-09-11T00-00-00-{SESSION_A}.jsonl.zst.tmp",
            "rollout-compress-locked-abc123.tmp",
            ".rollout-materialize-abc123",
            f"notes-{SESSION_A}.jsonl.zst",
        ):
            (day / name).write_bytes(b"made-up bytes")
        assert scan_source_root(codex_source_root, CODEX_LAYOUT) == ()

    def test_a_directory_named_like_the_plain_file_does_not_hide_the_compressed_rollout(
        self, codex_source_root: Path, tmp_path: Path
    ) -> None:
        """The plain name wins as a regular file only: a directory under it is no rollout."""
        compressed = compress_rollout(
            write_rollout(codex_source_root, SESSION_A, mtime_ns=STALE_NS)
        )
        decoy = compressed.with_name(compressed.name.removesuffix(".zst"))
        decoy.mkdir()
        (decoy / "inside.jsonl").write_bytes(b"{}\n")
        (session,) = scan_source_root(codex_source_root, CODEX_LAYOUT)
        assert session.session_jsonl == str(compressed)
        assert list(session.source_mtimes) == [str(compressed)]
        report = _materialize_codex(codex_source_root, tmp_path / "corpus")
        assert (report.materialized_count, report.failures) == (1, ())

    def test_a_symlink_to_a_plain_file_still_wins(self, codex_source_root: Path) -> None:
        """A link that resolves to a regular file is read as the plain rollout, as before."""
        rollout = write_rollout(codex_source_root, SESSION_A, mtime_ns=STALE_NS)
        target = rollout.with_name("stored-elsewhere")
        rollout.rename(target)
        rollout.symlink_to(target)
        rollout.with_name(rollout.name + ".zst").write_bytes(b"made-up bytes")
        (session,) = scan_source_root(codex_source_root, CODEX_LAYOUT)
        assert session.session_jsonl == str(rollout)

    def test_a_plain_name_that_cannot_be_examined_still_wins(
        self, codex_source_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A stat error is not proof of a directory: the plain file stays the session, unread."""
        rollout = write_rollout(codex_source_root, SESSION_A, mtime_ns=STALE_NS)
        rollout.with_name(rollout.name + ".zst").write_bytes(b"made-up bytes")
        real = Path.stat

        def failing_stat(self: Path, **kwargs: bool) -> os.stat_result:
            if self == rollout:
                raise PermissionError(13, "Permission denied", str(self))
            return real(self, **kwargs)

        monkeypatch.setattr(Path, "stat", failing_stat)
        scan = scan_sources(codex_source_root, CODEX_LAYOUT)
        assert scan.sessions == ()
        assert dict(scan.unreadable) == {SESSION_A: str(rollout)}

    def test_a_plain_file_that_vanishes_during_the_scan_leaves_the_compressed_one(
        self, codex_source_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Codex removes the plain file once the compressed one is published: the session stays."""
        rollout = write_rollout(codex_source_root, SESSION_A, mtime_ns=STALE_NS)
        compressed = rollout.with_name(rollout.name + ".zst")
        compressed.write_bytes(b"made-up bytes")
        os.utime(compressed, ns=(STALE_NS, STALE_NS))
        real = Path.stat

        def stat_after_removal(self: Path, **kwargs: bool) -> os.stat_result:
            if self == rollout:
                rollout.unlink(missing_ok=True)
            return real(self, **kwargs)

        monkeypatch.setattr(Path, "stat", stat_after_removal)
        (session,) = scan_source_root(codex_source_root, CODEX_LAYOUT)
        assert session.session_jsonl == str(compressed)

    def test_a_rollout_swapped_to_its_other_form_after_the_listing_is_still_found(
        self, codex_source_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The listed file is gone by the time it is read, and the session is under the other name."""
        rollout = write_rollout(codex_source_root, SESSION_A, mtime_ns=STALE_NS)
        compressed = rollout.with_name(rollout.name + ".zst")
        content = rollout.read_bytes()
        real = Path.stat
        stats = 0

        def stat_then_compress(self: Path, **kwargs: bool) -> os.stat_result:
            nonlocal stats
            if self == rollout:
                stats += 1
                if stats == 1:
                    compressed.write_bytes(content)
                    os.utime(compressed, ns=(STALE_NS, STALE_NS))
                    rollout.unlink()
            return real(self, **kwargs)

        monkeypatch.setattr(Path, "stat", stat_then_compress)
        (session,) = scan_source_root(codex_source_root, CODEX_LAYOUT)
        assert (session.session_id, session.session_jsonl) == (SESSION_A, str(compressed))
        assert dict(session.source_mtimes) == {str(compressed): STALE_NS}

    def test_a_compressed_rollout_resumed_after_the_listing_is_still_found(
        self, codex_source_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        compressed = compress_rollout(
            write_rollout(codex_source_root, SESSION_A, mtime_ns=STALE_NS)
        )
        plain = compressed.with_name(compressed.name.removesuffix(".zst"))
        content = compressed.read_bytes()
        real = Path.stat
        resumed = False

        def stat_then_resume(self: Path, **kwargs: bool) -> os.stat_result:
            nonlocal resumed
            if self == compressed and not resumed:
                resumed = True
                plain.write_bytes(content)
                os.utime(plain, ns=(STALE_NS, STALE_NS))
                compressed.unlink()
            return real(self, **kwargs)

        monkeypatch.setattr(Path, "stat", stat_then_resume)
        (session,) = scan_source_root(codex_source_root, CODEX_LAYOUT)
        assert (session.session_id, session.session_jsonl) == (SESSION_A, str(plain))

    def test_a_rollout_gone_in_both_forms_is_simply_not_in_the_scan(
        self, codex_source_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rollout = write_rollout(codex_source_root, SESSION_A, mtime_ns=STALE_NS)
        real = Path.stat

        def stat_after_removal(self: Path, **kwargs: bool) -> os.stat_result:
            if self == rollout:
                rollout.unlink(missing_ok=True)
            return real(self, **kwargs)

        monkeypatch.setattr(Path, "stat", stat_after_removal)
        scan = scan_sources(codex_source_root, CODEX_LAYOUT)
        assert (scan.sessions, dict(scan.unreadable)) == ((), {})

    def test_claude_code_has_no_compressed_form(self) -> None:
        assert not CLAUDE_CODE_LAYOUT.is_transcript(f"{SESSION_A}.jsonl.zst")
        assert CLAUDE_CODE_LAYOUT.session_id(f"{SESSION_A}.jsonl.zst") is None
        assert CODEX_LAYOUT.session_id(f"rollout-2026-09-11T00-00-00-{SESSION_A}.jsonl.zst") == (
            SESSION_A
        )

    def test_a_claude_code_tree_lists_no_compressed_file(self, tmp_path: Path) -> None:
        """Claude Code stays plain-only: a ``.jsonl.zst`` is neither a session nor a side file."""
        root = tmp_path / "projects"
        main = write_session(root, SESSION_A, mtime_ns=STALE_NS)
        main.with_name(f"{SESSION_B}.jsonl.zst").write_bytes(b"made-up bytes")
        main.with_name(main.name + ".zst").write_bytes(b"made-up bytes")
        side = main.with_suffix("") / "subagents"
        side.mkdir(parents=True)
        (side / "agent-x.jsonl.zst").write_bytes(b"made-up bytes")
        (session,) = scan_source_root(root, CLAUDE_CODE_LAYOUT)
        assert session.session_id == SESSION_A
        assert list(session.source_mtimes) == [str(main)]

    def test_an_unlistable_day_dir_resolves_a_compressed_watermark_path(
        self, codex_source_root: Path
    ) -> None:
        path = f"{codex_source_root}/2026/09/11/rollout-2026-09-11T00-00-00-{SESSION_A}.jsonl.zst"
        assert CODEX_LAYOUT.session_from_watermark_path(str(codex_source_root), path) == (
            SESSION_A,
            path,
        )

    def test_a_rollout_codex_compresses_stays_one_session_and_is_not_marked_removed(
        self, codex_source_root: Path, tmp_path: Path
    ) -> None:
        corpus_root = tmp_path / "corpus"
        rollout = write_rollout(codex_source_root, SESSION_A, mtime_ns=STALE_NS)
        _materialize_codex(codex_source_root, corpus_root)
        compressed = compress_rollout(rollout)

        second = _materialize_codex(codex_source_root, corpus_root)
        assert second.removed_session_ids == ()
        assert second.materialized_count == 1, "the session's source path changed"
        layout = CorpusLayout(corpus_root=corpus_root)
        meta = json.loads(layout.meta_path(SESSION_A).read_text(encoding="utf-8"))
        assert meta["source_present"] is True
        assert meta["source_files"] == [str(compressed)]
        assert [path.name for path in layout.sessions_dir.iterdir()] == [SESSION_A]

        third = _materialize_codex(codex_source_root, corpus_root)
        assert (third.materialized_count, third.up_to_date_count) == (0, 1)

    def test_a_session_marked_removed_when_codex_compressed_it_comes_back(
        self, codex_source_root: Path, tmp_path: Path
    ) -> None:
        """A corpus written before this form was read: the session returns on the next pass."""
        corpus_root = tmp_path / "corpus"
        rollout = write_rollout(codex_source_root, SESSION_A, mtime_ns=STALE_NS)
        write_rollout(codex_source_root, SESSION_B, mtime_ns=STALE_NS)
        _materialize_codex(codex_source_root, corpus_root)
        content = rollout.read_bytes()
        rollout.unlink()
        removed = _materialize_codex(codex_source_root, corpus_root)
        assert removed.removed_session_ids == (SESSION_A,)

        compressed = rollout.with_name(rollout.name + ".zst")
        compressed.write_bytes(content)
        os.utime(compressed, ns=(STALE_NS, STALE_NS))
        back = _materialize_codex(codex_source_root, corpus_root)
        assert (back.materialized_count, back.removed_session_ids) == (1, ())
        meta = json.loads(
            CorpusLayout(corpus_root=corpus_root).meta_path(SESSION_A).read_text(encoding="utf-8")
        )
        assert meta["source_present"] is True
        assert meta["source_files"] == [str(compressed)]

    def test_a_compressed_rollout_codex_resumes_goes_back_to_plain(
        self, codex_source_root: Path, tmp_path: Path
    ) -> None:
        corpus_root = tmp_path / "corpus"
        compressed = compress_rollout(
            write_rollout(codex_source_root, SESSION_A, mtime_ns=STALE_NS)
        )
        first = _materialize_codex(codex_source_root, corpus_root)
        assert first.materialized_count == 1
        plain = compressed.with_name(compressed.name.removesuffix(".zst"))
        plain.write_bytes(compressed.read_bytes())
        os.utime(plain, ns=(STALE_NS, STALE_NS))
        compressed.unlink()
        second = _materialize_codex(codex_source_root, corpus_root)
        assert second.removed_session_ids == ()
        assert second.materialized_count == 1


class TestOneCorpusHoldsOneAgent:
    """The corpus's own ``meta.agent`` is a discriminator, not just provenance.

    Per-agent default roots keep the two agents apart on their own, but an
    explicit ``--corpus-root`` / ``ATIF_SQL_CORPUS_ROOT`` defeats them. Aimed at
    the other agent's corpus, every session there is a ghost by construction, so
    the pass would delete all of them and report it as "source vanished".
    """

    def test_a_codex_pass_refuses_a_claude_corpus(
        self, tmp_path: Path, codex_source_root: Path
    ) -> None:
        claude_source = tmp_path / "projects"
        claude_source.mkdir()
        write_session(claude_source, SESSION_A, mtime_ns=STALE_NS)
        corpus_root = tmp_path / "corpus"
        first = materialize(
            source_root=claude_source,
            corpus_root=corpus_root,
            converter=FakeConverter(),
            materialized_at="2026-09-11T00:00:00Z",
            harbor_version="0.22.0",
            converter_version="0.1.0",
            now_ns=NOW_NS,
            source_layout=CLAUDE_CODE_LAYOUT,
        )
        assert first.materialized_count == 1

        write_rollout(codex_source_root, SESSION_B, mtime_ns=STALE_NS)
        with pytest.raises(CorpusAgentMismatchError) as caught:
            _materialize_codex(codex_source_root, corpus_root)

        assert "one agent" in str(caught.value)
        layout = CorpusLayout(corpus_root)
        assert layout.session_dir(SESSION_A).is_dir(), "the Claude session was deleted"
        assert not layout.session_dir(SESSION_B).exists(), "the refusal wrote anyway"

    def test_a_claude_pass_refuses_a_codex_corpus(
        self, tmp_path: Path, codex_source_root: Path
    ) -> None:
        corpus_root = tmp_path / "corpus"
        write_rollout(codex_source_root, SESSION_B, mtime_ns=STALE_NS)
        assert _materialize_codex(codex_source_root, corpus_root).materialized_count == 1

        claude_source = tmp_path / "projects"
        claude_source.mkdir()
        write_session(claude_source, SESSION_A, mtime_ns=STALE_NS)
        with pytest.raises(CorpusAgentMismatchError):
            materialize(
                source_root=claude_source,
                corpus_root=corpus_root,
                converter=FakeConverter(),
                materialized_at="2026-09-11T00:00:00Z",
                harbor_version="0.22.0",
                converter_version="0.1.0",
                now_ns=NOW_NS,
                source_layout=CLAUDE_CODE_LAYOUT,
            )
        assert CorpusLayout(corpus_root).session_dir(SESSION_B).is_dir()

    def test_a_corpus_written_before_the_agent_key_reads_as_claude_code(
        self, tmp_path: Path, codex_source_root: Path
    ) -> None:
        """No corpus predating Codex support can hold Codex sessions.

        So a ``meta.json`` with no ``agent`` key answers ``claude-code`` — which
        is what protects the corpora that were on disk before this feature.
        """
        claude_source = tmp_path / "projects"
        claude_source.mkdir()
        write_session(claude_source, SESSION_A, mtime_ns=STALE_NS)
        corpus_root = tmp_path / "corpus"
        materialize(
            source_root=claude_source,
            corpus_root=corpus_root,
            converter=FakeConverter(),
            materialized_at="2026-09-11T00:00:00Z",
            harbor_version="0.22.0",
            converter_version="0.1.0",
            now_ns=NOW_NS,
            source_layout=CLAUDE_CODE_LAYOUT,
        )
        meta_path = CorpusLayout(corpus_root).meta_path(SESSION_A)
        meta = json.loads(meta_path.read_text())
        del meta["agent"]
        meta_path.write_text(json.dumps(meta))

        write_rollout(codex_source_root, SESSION_B, mtime_ns=STALE_NS)
        with pytest.raises(CorpusAgentMismatchError):
            _materialize_codex(codex_source_root, corpus_root)
        assert CorpusLayout(corpus_root).session_dir(SESSION_A).is_dir()

    def test_the_same_agent_twice_is_not_a_mismatch(
        self, tmp_path: Path, codex_source_root: Path
    ) -> None:
        """The guard must not fire on the normal case: two passes, one agent."""
        corpus_root = tmp_path / "corpus"
        write_rollout(codex_source_root, SESSION_A, mtime_ns=STALE_NS)
        assert _materialize_codex(codex_source_root, corpus_root).materialized_count == 1
        write_rollout(codex_source_root, SESSION_B, mtime_ns=STALE_NS)
        second = _materialize_codex(codex_source_root, corpus_root)
        assert second.materialized_count == 1
        assert second.removed_session_ids == ()

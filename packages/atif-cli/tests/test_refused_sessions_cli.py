# SPDX-License-Identifier: Apache-2.0

"""A stored session that cannot be read is never a silently shorter answer.

Without a lake a command stages each session from its stored document. A
session whose document cannot be staged is in no relation of the connection,
so a count is short by it and a read of it finds nothing. ``lake rebuild``
names such a session and exits 65 ``sessions_refused``. Held here, on a corpus
of two sessions, one of them stored as bytes that are no ATIF document: the
commands that read the per-session files say so the same way.

The same holds for a stored document the operating system will not let a
process read, however the command came to read the per-session files: no lake
was ever built, the caller passed ``--no-lake``, or the lake's schema is
stale. ``lake rebuild`` finishes without the session and names it.
"""

from __future__ import annotations

import errno
import json
import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb
import pytest
from cli_fixtures import write_artifact_text, write_synthetic_session

from atif_cli.app import materialize, query, search
from atif_cli.describe import describe
from atif_cli.errors import EXIT_CODES
from atif_cli.find import find
from atif_cli.lake import rebuild, verify
from atif_cli.output import OutputFormat
from atif_cli.read import ReadFormat, read
from atif_cli.sessions import sessions
from atif_duck.domain.lake import LAKE_ALIAS
from atif_duck.infrastructure import lake as lake_mod
from atif_duck.infrastructure.lake import LakeLayout
from atif_duck.infrastructure.lake_settings import LakeSettings

pytestmark = pytest.mark.integration

READABLE = "00000000-0000-7000-8000-000000000191"
UNREADABLE = "00000000-0000-7000-8000-000000000192"
#: The session whose stored document the operating system will not let a process read.
UNREAD = "00000000-0000-7000-8000-000000000193"


@pytest.fixture
def corpus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Path:
    for var in ("ATIF_SQL_CORPUS_ROOT", "ATIF_SQL_AGENT"):
        monkeypatch.delenv(var, raising=False)
    source = tmp_path / "projects"
    write_synthetic_session(source, READABLE)
    write_synthetic_session(source, UNREADABLE)
    root = tmp_path / "corpus"
    materialize(source_root=source, corpus_root=root, lake=False, fmt=OutputFormat.JSON)
    stored = root / "sessions" / UNREADABLE / "trajectory.atif.jsonl.zst"
    write_artifact_text(stored, "these bytes are no ATIF document\n")
    capsys.readouterr()
    return root


def _refused(capsys: pytest.CaptureFixture[str], call: Any) -> tuple[str, dict[str, Any]]:
    """What a command that must exit ``sessions_refused`` printed, and its error."""
    with pytest.raises(SystemExit) as info:
        call()
    assert info.value.code == EXIT_CODES["sessions_refused"] == 65
    captured = capsys.readouterr()
    error = json.loads(captured.err.strip().splitlines()[-1])["error"]
    assert error["kind"] == "sessions_refused"
    return captured.out, error


class TestWithoutALake:
    def test_query_prints_its_rows_and_then_says_which_session_they_lack(
        self, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        out, error = _refused(
            capsys,
            lambda: query(
                "SELECT count(*) AS n FROM sessions",
                corpus_root=corpus,
                lake=False,
                fmt=OutputFormat.JSON,
            ),
        )
        assert json.loads(out) == [{"n": 1}]
        assert UNREADABLE in error["message"]
        assert READABLE not in error["message"]
        assert "1 stored session(s) could not be read" in error["message"]

    def test_read_of_that_session_says_it_is_stored_and_unreadable(
        self, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        out, error = _refused(
            capsys,
            lambda: read(UNREADABLE, corpus_root=corpus, lake=False, fmt=ReadFormat.JSON),
        )
        assert out == ""
        assert UNREADABLE in error["message"]

    def test_read_of_the_other_session_is_not_troubled(
        self, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        read(READABLE, corpus_root=corpus, lake=False, fmt=ReadFormat.JSON)
        assert json.loads(capsys.readouterr().out)["session_id"] == READABLE

    def test_a_listing_prints_what_it_read_and_says_what_it_lacks(
        self, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        out, error = _refused(
            capsys, lambda: sessions(corpus_root=corpus, lake=False, fmt=OutputFormat.JSON)
        )
        assert READABLE in out
        assert UNREADABLE not in out
        assert UNREADABLE in error["message"]


#: How a command comes to read the per-session files.
NO_LAKE = "no lake was built"
LAKE_OFF = "--no-lake over a current lake"
STALE_LAKE = "the lake's schema is stale"


@dataclass(frozen=True, slots=True)
class Unread:
    """A corpus of two stored sessions, one of them unread, and how a command reads it."""

    corpus: Path
    way: str

    @property
    def lake(self) -> bool:
        """What the command's ``--lake`` flag is: off only when the caller turned it off."""
        return self.way != LAKE_OFF

    @property
    def stored(self) -> Path:
        """The document the operating system refuses to read."""
        return self.corpus / "sessions" / UNREAD / "trajectory.atif.jsonl.zst"


def _make_stale(layout: LakeLayout) -> None:
    """Record another schema digest in the lake, as a lake an earlier version wrote holds."""
    con = duckdb.connect()
    lake_mod.load_ducklake(con)
    lake_mod._attach(con, layout.catalog_path, layout.data_dir, read_only=False)
    con.execute(f"UPDATE {LAKE_ALIAS}.lake_info SET value = 'old' WHERE key = 'lake_schema_digest'")
    con.execute(f"DETACH {LAKE_ALIAS}")
    con.close()
    lake_mod._publish_reader_catalog(layout)


@pytest.fixture(params=[NO_LAKE, LAKE_OFF, STALE_LAKE])
def unread(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Iterator[Unread]:
    for var in ("ATIF_SQL_CORPUS_ROOT", "ATIF_SQL_AGENT", "ATIF_SQL_SEARCH_MODE"):
        monkeypatch.delenv(var, raising=False)
    source = tmp_path / "projects"
    write_synthetic_session(source, READABLE)
    write_synthetic_session(source, UNREAD)
    case = Unread(corpus=tmp_path / "corpus", way=request.param)
    materialize(source_root=source, corpus_root=case.corpus, lake=False, fmt=OutputFormat.JSON)
    if case.way != NO_LAKE:
        rebuild(corpus_root=[case.corpus], fmt=OutputFormat.JSON)
    if case.way == STALE_LAKE:
        _make_stale(LakeLayout(LakeSettings().lake_root))
    case.stored.chmod(0)
    capsys.readouterr()
    try:
        yield case
    finally:
        case.stored.chmod(0o644)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file whatever its mode")
class TestADocumentTheSystemWillNotLetAProcessRead:
    """Each command prints what the readable session holds, then exits 65 naming the other."""

    def test_query(self, unread: Unread, capsys: pytest.CaptureFixture[str]) -> None:
        out, error = _refused(
            capsys,
            lambda: query(
                "SELECT session_id, count(*) AS steps FROM steps GROUP BY 1",
                corpus_root=unread.corpus,
                lake=unread.lake,
                fmt=OutputFormat.JSON,
            ),
        )
        assert json.loads(out) == [{"session_id": READABLE, "steps": 3}]
        assert UNREAD in error["message"]
        assert "1 stored session(s) could not be read" in error["message"]

    def test_sessions(self, unread: Unread, capsys: pytest.CaptureFixture[str]) -> None:
        out, error = _refused(
            capsys,
            lambda: sessions(corpus_root=unread.corpus, lake=unread.lake, fmt=OutputFormat.JSON),
        )
        assert [row["session_id"] for row in json.loads(out)["sessions"]] == [READABLE]
        assert UNREAD in error["message"]

    def test_find(self, unread: Unread, capsys: pytest.CaptureFixture[str]) -> None:
        out, error = _refused(
            capsys,
            lambda: find(
                "hello",
                since="2026-01-01",
                corpus_root=unread.corpus,
                lake=unread.lake,
                fmt=OutputFormat.JSON,
            ),
        )
        assert READABLE in out
        assert UNREAD not in out
        assert UNREAD in error["message"]

    def test_describe(self, unread: Unread, capsys: pytest.CaptureFixture[str]) -> None:
        out, error = _refused(
            capsys,
            lambda: describe(
                "steps", corpus_root=unread.corpus, lake=unread.lake, fmt=OutputFormat.JSON
            ),
        )
        assert json.loads(out)["view"] == "steps"
        assert UNREAD not in out
        assert UNREAD in error["message"]

    def test_read_of_that_session(self, unread: Unread, capsys: pytest.CaptureFixture[str]) -> None:
        out, error = _refused(
            capsys,
            lambda: read(UNREAD, corpus_root=unread.corpus, lake=unread.lake, fmt=ReadFormat.JSON),
        )
        assert out == ""
        assert UNREAD in error["message"]

    def test_search(self, unread: Unread, capsys: pytest.CaptureFixture[str]) -> None:
        def run() -> None:
            search("hello", corpus_root=unread.corpus, lake=unread.lake, fmt=OutputFormat.JSON)

        if unread.way == NO_LAKE:
            # The text index lives in the lake, so there is none to rank: the
            # command says that, as it does on a corpus where every session reads.
            with pytest.raises(SystemExit) as info:
                run()
            assert info.value.code == EXIT_CODES["no_text_index"]
            error = json.loads(capsys.readouterr().err.strip().splitlines()[-1])["error"]
            assert error["kind"] == "no_text_index"
            return
        # The hits are ranked from the lake's text index, which was built
        # while the document could still be read.
        out, error = _refused(capsys, run)
        assert READABLE in out
        assert UNREAD in error["message"]

    def test_lake_rebuild_finishes_without_the_session_and_names_it(
        self, unread: Unread, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as info:
            rebuild(corpus_root=[unread.corpus], fmt=OutputFormat.JSON)
        assert info.value.code == EXIT_CODES["sessions_refused"]
        report = json.loads(capsys.readouterr().out)
        assert [(c["sessions"], c["refused"]) for c in report["corpora"]] == [(1, 1)]
        [left_out] = report["refused_sessions"]
        assert left_out["session_id"] == UNREAD
        assert left_out["reason"].startswith("the stored document could not be read: ")
        assert "PermissionError" in left_out["reason"]
        # The lake is in place and answers for the session it holds.
        query("SELECT session_id FROM sessions", corpus_root=unread.corpus, fmt=OutputFormat.JSON)
        assert json.loads(capsys.readouterr().out) == [{"session_id": READABLE}]
        # The corpus holds a session the lake lacks: a difference, by name.
        with pytest.raises(SystemExit) as differs:
            verify(corpus_root=[unread.corpus], fmt=OutputFormat.JSON)
        assert differs.value.code == EXIT_CODES["lake_mismatch"]
        verified = json.loads(capsys.readouterr().out)
        assert [r["session_id"] for r in verified["refused_sessions"]] == [UNREAD]
        # Once the file can be read, the next rebuild takes the session.
        unread.stored.chmod(0o644)
        rebuild(corpus_root=[unread.corpus], fmt=OutputFormat.JSON)
        report = json.loads(capsys.readouterr().out)
        assert [(c["sessions"], c["refused"]) for c in report["corpora"]] == [(2, 0)]


class TestAMachineFailureWhileStaging:
    def test_a_command_that_reads_no_lake_exits_with_a_classified_error_that_names_the_session(
        self, corpus: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Out of disk is the machine's failure: no session is left out, and no traceback is the answer."""
        from atif_duck.infrastructure import spine_stage

        def no_space(*_args: object, **_kwargs: object) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(spine_stage, "write_staged_spine", no_space)
        with pytest.raises(SystemExit) as info:
            query(
                "SELECT count(*) AS n FROM sessions",
                corpus_root=corpus,
                lake=False,
                fmt=OutputFormat.JSON,
            )
        assert info.value.code == EXIT_CODES["runtime_error"] == 70
        captured = capsys.readouterr()
        assert captured.out == ""
        error = json.loads(captured.err.strip().splitlines()[-1])["error"]
        assert error["kind"] == "runtime_error"
        assert f"session {READABLE}" in error["message"]
        assert "No space left on device" in error["message"]
        assert "atif-sql lake rebuild" in error["hint"]

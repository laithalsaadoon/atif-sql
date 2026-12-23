# SPDX-License-Identifier: Apache-2.0

"""A stored session that cannot be read is never a silently shorter answer.

Without a lake a command stages each session from its stored document. A
session whose document cannot be staged is in no relation of the connection,
so a count is short by it and a read of it finds nothing. ``lake rebuild``
names such a session and exits 65 ``sessions_refused``. Held here, on a corpus
of two sessions, one of them stored as bytes that are no ATIF document: the
commands that read the per-session files say so the same way.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from cli_fixtures import write_artifact_text, write_synthetic_session

from atif_cli.app import materialize, query
from atif_cli.errors import EXIT_CODES
from atif_cli.output import OutputFormat
from atif_cli.read import ReadFormat, read
from atif_cli.sessions import sessions

pytestmark = pytest.mark.integration

READABLE = "00000000-0000-7000-8000-000000000191"
UNREADABLE = "00000000-0000-7000-8000-000000000192"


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

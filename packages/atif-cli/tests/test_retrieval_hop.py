# SPDX-License-Identifier: Apache-2.0

"""The hop between the retrieval commands: what one prints, the next one opens.

``sessions`` and ``find`` each print a step reference per row, and ``read``
takes one in place of a session id. These tests run the commands end to end
over :mod:`listing_fixtures`' corpus and pass each printed reference on
unchanged, which is what an agent does. (``search`` prints the same
reference; its hop is tested beside its store, in ``test_embed_lake.py``.)
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from listing_fixtures import AUDIT, STEERED_EARLY, STEERED_LATE, run_error, run_json

from atif_cli.errors import EXIT_CODES
from atif_cli.find import find
from atif_cli.read import ReadFormat, format_ref, parse_ref, read
from atif_cli.sessions import sessions

pytestmark = pytest.mark.integration


def _read(capsys: pytest.CaptureFixture[str], session: str, **flags: Any) -> dict[str, Any]:
    capsys.readouterr()
    read(session, fmt=ReadFormat.JSON, **flags)
    payload = json.loads(capsys.readouterr().out)
    assert isinstance(payload, dict)
    return payload


def test_a_session_line_opens_in_read(
    listing_corpus: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lines = run_json(capsys, sessions, corpus_root=listing_corpus)["sessions"]
    assert lines
    for line in lines:
        window = _read(capsys, line["ref"], corpus_root=listing_corpus)
        assert window["session_id"] == line["session_id"]
        assert window["corpus"] == line["corpus"]
        assert (window["from"], window["to"]) == (1, line["step_count"])
        assert window["ref"] == line["ref"]
        assert (window["more_before"], window["more_after"]) == (False, False)


def test_a_reference_names_its_corpus_so_read_needs_no_corpus_flag(
    listing_corpus: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The lake knows the corpus by name, which is all the reference carries."""
    (line,) = run_json(capsys, sessions, corpus_root=listing_corpus, limit=1)["sessions"]
    window = _read(capsys, line["ref"])
    assert window["session_id"] == line["session_id"]


def test_a_find_hit_opens_in_read_at_its_step(
    listing_corpus: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    payload = run_json(capsys, find, "importer", corpus_root=listing_corpus, since="all")
    (hit,) = payload["hits"]
    assert hit["session_id"] == STEERED_LATE.session_id
    assert parse_ref(hit["ref"]).corpus == listing_corpus.name
    window = _read(capsys, hit["ref"], corpus_root=listing_corpus)
    (step,) = window["steps"]
    assert step["step_id"] == hit["step_id"]
    # One timestamp format across the commands, so a hit and its step compare as text.
    assert step["ts"] == hit["ts"]
    assert step["source"] == hit["source"]
    assert "importer" in step["message"]
    # The steps around the hit: the same session, a window on the hit's step.
    around = _read(
        capsys,
        hit["session_id"],
        around=hit["step_id"],
        context=1,
        corpus_root=listing_corpus,
    )
    assert [s["step_id"] for s in around["steps"]] == [1, 2]


def test_find_and_sessions_leave_the_same_sessions_out(
    listing_corpus: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """One default rule: an automated audit shows in neither unless ``--kind`` asks."""
    listed = {
        line["session_id"]
        for line in run_json(capsys, sessions, corpus_root=listing_corpus)["sessions"]
    }
    assert AUDIT.session_id not in listed
    found = run_json(capsys, find, "integrity", corpus_root=listing_corpus, since="all")
    assert found["hits"] == []
    assert found["query"]["excluded_kinds"] == ["turn_audit"]
    asked = run_json(capsys, find, "integrity", corpus_root=listing_corpus, since="all", kind="all")
    assert {hit["session_id"] for hit in asked["hits"]} == {AUDIT.session_id}
    everything = run_json(capsys, sessions, corpus_root=listing_corpus, kind="all")
    assert AUDIT.session_id in {line["session_id"] for line in everything["sessions"]}


class TestOneSessionResolver:
    """``find --session`` takes what ``read`` takes: an id or a prefix no other session shares."""

    def test_a_unique_prefix_is_the_session(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        prefix = STEERED_EARLY.session_id[:2]
        payload = run_json(capsys, find, "request", corpus_root=listing_corpus, session=prefix)
        assert payload["hits"]
        assert {hit["session_id"] for hit in payload["hits"]} == {STEERED_EARLY.session_id}
        assert payload["query"]["session"] == STEERED_EARLY.session_id
        assert _read(capsys, prefix, corpus_root=listing_corpus)["session_id"] == (
            STEERED_EARLY.session_id
        )

    def test_a_prefix_of_several_sessions_exits_64_in_both(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, error = run_error(capsys, find, "request", corpus_root=listing_corpus, session="a")
        assert code == EXIT_CODES["ambiguous_session"] == 64
        assert error["kind"] == "ambiguous_session"
        assert STEERED_EARLY.session_id in error["message"]
        capsys.readouterr()
        with pytest.raises(SystemExit) as info:
            read("a", corpus_root=listing_corpus, fmt=ReadFormat.JSON)
        assert info.value.code == EXIT_CODES["ambiguous_session"]
        assert json.loads(capsys.readouterr().err)["error"]["kind"] == "ambiguous_session"

    def test_an_id_no_session_has_exits_65_in_both(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, error = run_error(capsys, find, "request", corpus_root=listing_corpus, session="zz")
        assert code == EXIT_CODES["session_not_found"] == 65
        assert error["kind"] == "session_not_found"
        capsys.readouterr()
        with pytest.raises(SystemExit) as info:
            read("zz", corpus_root=listing_corpus, fmt=ReadFormat.JSON)
        assert info.value.code == EXIT_CODES["session_not_found"]
        assert json.loads(capsys.readouterr().err)["error"]["kind"] == "session_not_found"


def test_every_printed_reference_is_one_format(
    listing_corpus: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``sessions``, ``find`` and ``read`` all print what ``format_ref`` writes."""
    corpus = listing_corpus.name
    (line,) = run_json(capsys, sessions, corpus_root=listing_corpus, limit=1)["sessions"]
    assert line["ref"] == format_ref(corpus, line["session_id"], 1, line["step_count"])
    (hit,) = run_json(capsys, find, "importer", corpus_root=listing_corpus, since="all")["hits"]
    assert hit["ref"] == format_ref(corpus, hit["session_id"], hit["step_id"], hit["step_id"])
    window = _read(capsys, hit["ref"], corpus_root=listing_corpus)
    assert window["ref"] == hit["ref"]

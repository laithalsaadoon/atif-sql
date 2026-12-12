# SPDX-License-Identifier: Apache-2.0

"""The files under a Claude Code session's side directory, of any name, are listed and known.

Claude Code 2.1.339 started to write ``subagents/model-calls/calls.jsonl.record``
beside a session that made a model call outside its main thread. No record
changed, so no record-level row could see it, and its suffix keeps it out of
every ``*.jsonl`` reader. These tests hold the three things that make such a
file visible:

* the scan lists every file under a side directory by its form, whatever its
  name, and opens none of them;
* a form the allowlist's ``side_files`` section lacks is a ``side-files``
  drift row that names the allowlist, the converter's discovery and the
  corpus's watch list;
* each listed form's disposition is what the readers do with a file of that
  form: the converter's discovery functions and the corpus scanner are asked,
  and the loss report names the form the converter leaves unread.
"""

from __future__ import annotations

import fnmatch
import json
from pathlib import Path
from typing import cast

import pytest
from conformance_helpers import CLAUDE_FIXTURES, copy_claude_fixtures, make_options

from atif_conformance.allowlist import (
    SIDE_FILES_SECTION,
    Disposition,
    diff_inventory,
    load_known_shapes,
)
from atif_conformance.model import Result, SessionSet, Status
from atif_conformance.runner import run
from atif_conformance.scan import discover_transcripts, scan_transcripts, side_file_form
from atif_conformance.sessions import session_set_from_root
from atif_converter.application.convert_and_audit import convert_and_audit
from atif_converter.domain.agents import AgentSource
from atif_converter.domain.fidelity import FidelityGap
from atif_converter.infrastructure.raw_records import (
    discover_model_call_files,
    discover_session_files,
    discover_sidecar_files,
)
from atif_corpus.infrastructure.scanner import WATCHED_SIDE_FILE_GLOBS

_CLAUDE = load_known_shapes().for_agent(AgentSource.CLAUDE_CODE)
_MODEL_CALLS_FORM = "subagents/*.jsonl.record"
_MODEL_CALLS_FILE = "subagents/model-calls/calls.jsonl.record"
_COMPACTED = "-home-dev-example/00000000-0000-7000-8000-000000000002"

#: A file of each listed form, as a release names it.
_EXAMPLES = {
    "subagents/*.jsonl": "subagents/agent-a1.jsonl",
    "subagents/*.meta.json": "subagents/agent-a1.meta.json",
    _MODEL_CALLS_FORM: _MODEL_CALLS_FILE,
    "tool-results/*.txt": "tool-results/b0example.txt",
}


@pytest.mark.parametrize(
    ("relative", "form"),
    [
        ("subagents/agent-a1.jsonl", "subagents/*.jsonl"),
        ("subagents/agent-a1.meta.json", "subagents/*.meta.json"),
        ("subagents/workflows/wf_1/agent-b2.jsonl", "subagents/*.jsonl"),
        (_MODEL_CALLS_FILE, _MODEL_CALLS_FORM),
        ("tool-results/b0example.txt", "tool-results/*.txt"),
        ("notes.txt", "*.txt"),
        ("subagents/LOCK", "subagents/*(no suffix)"),
        ("subagents/.hidden", "subagents/*(no suffix)"),
    ],
)
def test_a_side_files_form_is_its_first_directory_and_its_suffix(relative: str, form: str) -> None:
    assert side_file_form(Path(relative)) == form


def _session_set(root: Path) -> SessionSet:
    found = session_set_from_root(AgentSource.CLAUDE_CODE, "fixtures", root)
    assert isinstance(found, SessionSet)
    return found


def _scan(root: Path) -> tuple[list[tuple[str, int]], int]:
    session_set = _session_set(root)
    inventory, stats = scan_transcripts(
        list(session_set.files), AgentSource.CLAUDE_CODE, sessions=session_set.sessions
    )
    forms = sorted(
        (name, sighting.count) for name, sighting in inventory.names[SIDE_FILES_SECTION].items()
    )
    assert diff_inventory(inventory, _CLAUDE).new_subtypes == ()
    return forms, stats.side_files


def test_the_scan_lists_every_side_file_of_the_fixtures_by_form() -> None:
    forms, listed = _scan(CLAUDE_FIXTURES)
    assert forms == [
        ("subagents/*.jsonl", 1),
        (_MODEL_CALLS_FORM, 1),
        ("subagents/*.meta.json", 1),
    ]
    assert listed == 3


def test_a_scan_given_no_session_lists_no_side_file() -> None:
    files = discover_transcripts(CLAUDE_FIXTURES, AgentSource.CLAUDE_CODE)
    inventory, stats = scan_transcripts(files, AgentSource.CLAUDE_CODE)
    assert SIDE_FILES_SECTION not in inventory.names
    assert stats.side_files == 0


def test_a_side_file_is_listed_and_never_opened(tmp_path: Path) -> None:
    root = copy_claude_fixtures(tmp_path / "projects")
    # Not JSON, not UTF-8: a scan that parsed it would count an unparsed line.
    (root / _COMPACTED / _MODEL_CALLS_FILE).write_bytes(b"\xff\xfe not a record\n")
    found = _session_set(root)
    _inventory, stats = scan_transcripts(
        list(found.files), AgentSource.CLAUDE_CODE, sessions=found.sessions
    )
    assert (stats.unparsed_lines, stats.unreadable_files, stats.side_files) == (0, 0, 3)


def _side_files_row(tmp_path: Path, root: Path) -> Result:
    report = run(
        make_options(
            tmp_path / "work",
            agents=(AgentSource.CLAUDE_CODE,),
            sources=("local",),
            legs=("shapes",),
            claude_dir=root,
            offline=False,
        )
    )
    rows = {row.check: row for row in report.results}
    return rows["side-files"]


def test_the_fixtures_side_files_pass(tmp_path: Path) -> None:
    row = _side_files_row(tmp_path, copy_claude_fixtures(tmp_path / "projects"))
    assert row.status is Status.PASS, row.evidence
    assert "3 side file(s)" in row.evidence[0]


def test_a_side_file_of_a_form_nobody_listed_is_drift(tmp_path: Path) -> None:
    root = copy_claude_fixtures(tmp_path / "projects")
    unknown = root / _COMPACTED / "subagents" / "ledger" / "entries.jsonl.journal"
    unknown.parent.mkdir(parents=True)
    unknown.write_text("{}\n", encoding="utf-8")

    row = _side_files_row(tmp_path, root)

    assert row.status is Status.DRIFT
    assert len(row.evidence) == 1
    assert "`subagents/*.jsonl.journal` is the form of 1 file(s)" in row.evidence[0]
    assert str(unknown) in row.evidence[0]
    places = [(fix.file, fix.where) for fix in row.fix_here]
    assert places[0] == ("conformance/known_shapes.json", "claude_code.side_files")
    assert {Path(file).name for file, _where in places[1:]} == {"raw_records.py", "scanner.py"}


def test_the_model_call_record_is_drift_for_an_allowlist_without_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # What the report said of Claude Code 2.1.339 to 2.1.346 before the form was listed.
    entries = dict(_CLAUDE.names[SIDE_FILES_SECTION])
    del entries[_MODEL_CALLS_FORM]
    monkeypatch.setitem(
        cast("dict[str, dict[str, Disposition]]", _CLAUDE.names), SIDE_FILES_SECTION, entries
    )

    row = _side_files_row(tmp_path, copy_claude_fixtures(tmp_path / "projects"))

    assert row.status is Status.DRIFT
    assert [line.split("`")[1] for line in row.evidence] == [_MODEL_CALLS_FORM]


class TestTheListAgreesWithTheReaders:
    def test_every_listed_form_has_an_example(self) -> None:
        assert set(_EXAMPLES) == set(_CLAUDE.names[SIDE_FILES_SECTION])
        for form, example in _EXAMPLES.items():
            assert side_file_form(Path(example)) == form

    def test_no_entry_is_a_prefix(self) -> None:
        # The form already ends in the suffix: a trailing `*` would list a whole directory.
        assert not [name for name in _CLAUDE.names[SIDE_FILES_SECTION] if name.endswith("*")]

    @pytest.mark.parametrize("form", sorted(_EXAMPLES))
    def test_converted_means_the_converter_reads_the_file(self, form: str, tmp_path: Path) -> None:
        session = tmp_path / "s1.jsonl"
        session.write_text("", encoding="utf-8")
        example = tmp_path / "s1" / _EXAMPLES[form]
        example.parent.mkdir(parents=True)
        example.write_text("{}\n", encoding="utf-8")

        read = example in {*discover_session_files(session), *discover_sidecar_files(session)}

        disposition = _CLAUDE.disposition(SIDE_FILES_SECTION, form)
        assert (disposition is Disposition.CONVERTED) == read
        assert disposition in {Disposition.CONVERTED, Disposition.DROPPED}
        # A file the output depends on (read, or named in the loss report) is one
        # the corpus has to watch, or a session that gains it is never converted again.
        named = example in discover_model_call_files(session)
        watched = any(fnmatch.fnmatchcase(example.name, glob) for glob in WATCHED_SIDE_FILE_GLOBS)
        assert watched == (read or named)

    def test_the_loss_report_names_the_form_the_converter_leaves_unread(
        self, tmp_path: Path
    ) -> None:
        root = copy_claude_fixtures(tmp_path / "projects")
        session = root / f"{_COMPACTED}.jsonl"
        record_file = root / _COMPACTED / _MODEL_CALLS_FILE
        held = sum(1 for line in record_file.read_text("utf-8").splitlines() if line)
        assert held == 3

        _result, with_file = convert_and_audit(session)
        record_file.unlink()
        result, without = convert_and_audit(session)

        assert FidelityGap.MODEL_CALL_RECORDS_UNREAD in with_file.gaps_observed
        assert FidelityGap.MODEL_CALL_RECORDS_UNREAD not in without.gaps_observed
        # Unread: its records are in no count, and no step carries its prompt.
        assert with_file.records_total == without.records_total
        assert with_file.record_counts == without.record_counts
        assert "model-calls" not in json.dumps(result.trajectory)

# SPDX-License-Identifier: Apache-2.0

"""The files under a Claude Code session's side directory, of any name, are listed and known.

Claude Code 2.1.339 and later write ``subagents/model-calls/calls.jsonl.record``
beside a session that made a model call outside its main thread. No record
of the main transcript says so, no record-level row can see the file, and
its suffix keeps it out of every ``*.jsonl`` reader. These tests hold the
three things that make such a file visible:

* the scan lists every file under a side directory by its form, whatever its
  name, and opens none of them;
* a form the allowlist's ``side_files`` section lacks is a ``side-files``
  drift row that names the allowlist, the converter's discovery and the
  corpus's watch list;
* each listed form's disposition is what the readers do with a file of that
  form: the converter's discovery functions and the corpus scanner are asked,
  and the loss report names the form the converter leaves unread.

They also hold what leaving the model-call record unread costs: the tokens of
its call are in no step, and Claude Code's own cost record counts them.
"""

from __future__ import annotations

import fnmatch
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple, cast

import pytest
from conformance_helpers import (
    CLAUDE_FIXTURES,
    copy_claude_fixtures,
    make_options,
    read_records,
    write_records,
)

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
from atif_converter.application.emit_claude_code import emit_claude_code_v2
from atif_converter.domain.agents import AgentSource
from atif_converter.domain.fidelity import FidelityGap
from atif_converter.domain.v2 import EXTENSION_NAMESPACE
from atif_converter.infrastructure.raw_records import (
    discover_model_call_files,
    discover_session_files,
    discover_sidecar_files,
)
from atif_corpus.infrastructure.scanner import WATCHED_SIDE_FILE_GLOBS, scan_source_root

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
        ("subagents/*.jsonl", 4),
        (_MODEL_CALLS_FORM, 1),
        ("subagents/*.meta.json", 4),
    ]
    assert listed == 9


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
    assert (stats.unparsed_lines, stats.unreadable_files, stats.side_files) == (0, 0, 9)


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
    (evidence,) = row.evidence
    assert evidence == (
        "the form of each of the 9 side file(s) is listed: `subagents/*.jsonl`, "
        f"`{_MODEL_CALLS_FORM}`, `subagents/*.meta.json`"
    )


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
    # What the report says of Claude Code 2.1.339 to 2.1.346 without the entry.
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

    @pytest.mark.parametrize(
        "relative",
        [
            _MODEL_CALLS_FILE,
            "subagents/calls.jsonl.record",
            "subagents/workflows/wf_1/model-calls/calls.jsonl.record",
            "tool-results/calls.jsonl.record",
            "calls.jsonl.record",
        ],
    )
    def test_a_record_file_is_named_wherever_the_corpus_watches_it(
        self, relative: str, tmp_path: Path
    ) -> None:
        # One width for both readers: a file the scanner watches and the
        # converter does not name would convert again and say nothing new.
        root = tmp_path / "projects"
        session = root / "-proj" / "00000000-0000-7000-8000-00000000000a.jsonl"
        session.parent.mkdir(parents=True)
        session.write_text("", encoding="utf-8")
        record_file = session.with_suffix("") / relative
        record_file.parent.mkdir(parents=True)
        record_file.write_text("{}\n", encoding="utf-8")

        (scanned,) = scan_source_root(root)

        assert str(record_file) in scanned.source_files
        assert discover_model_call_files(session) == [record_file]

    def test_the_loss_report_names_the_form_the_converter_leaves_unread(
        self, tmp_path: Path
    ) -> None:
        root = copy_claude_fixtures(tmp_path / "projects")
        session = root / f"{_COMPACTED}.jsonl"
        record_file = root / _COMPACTED / _MODEL_CALLS_FILE
        held = sum(1 for line in record_file.read_text("utf-8").splitlines() if line)
        assert held == 3

        # The ATIF v2 use case, which is what a corpus stores, and the ATIF v1 one.
        kept, with_file = emit_claude_code_v2(session)
        _trajectory, with_file_v1 = convert_and_audit(session)
        record_file.unlink()
        conversion, without = emit_claude_code_v2(session)
        result, without_v1 = convert_and_audit(session)

        for before, after in ((with_file, without), (with_file_v1, without_v1)):
            assert FidelityGap.MODEL_CALL_RECORDS_UNREAD in before.gaps_observed
            assert FidelityGap.MODEL_CALL_RECORDS_UNREAD not in after.gaps_observed
            # Unread: its records are in no count, and no step carries its prompt.
            assert before.records_total == after.records_total
            assert before.record_counts == after.record_counts
        assert "model-calls" not in json.dumps(result.trajectory)
        assert b"model-calls" not in conversion.trajectories_document
        # The document says in its own loss report that the file was left unread, and
        # nothing else about the session changes with the file.
        assert b"model_call_records_unread" in kept.trajectories_document
        assert b"model_call_records_unread" not in conversion.trajectories_document


#: The token counts a Messages API usage block and a ``cost-state`` record's
#: ``modelUsage`` entry both carry, under their two spellings.
_USAGE_KEYS = {
    "input_tokens": "inputTokens",
    "output_tokens": "outputTokens",
    "cache_read_input_tokens": "cacheReadInputTokens",
    "cache_creation_input_tokens": "cacheCreationInputTokens",
}


def _usage_sum(usages: list[dict[str, Any]]) -> dict[str, int]:
    return {
        counted: sum(usage.get(key, 0) for usage in usages) for key, counted in _USAGE_KEYS.items()
    }


class _Totals(NamedTuple):
    """A session's token totals and its two cost figures, as one conversion states them."""

    prompt_tokens: int
    completion_tokens: int
    estimated_cost: float
    reported_cost: float


def _stored_totals(session: Path) -> _Totals:
    """The totals of the ATIF v2 document a corpus stores for ``session``."""
    conversion, _report = emit_claude_code_v2(session)
    records = [json.loads(line) for line in conversion.trajectories_document.splitlines()]
    (stated,) = [record["session"] for record in records if record["type"] == "session"]
    metrics = stated["final_metrics"]
    return _Totals(
        metrics["total_input_tokens"],
        metrics["total_output_tokens"],
        metrics["total_cost_usd"],
        stated["extensions"][EXTENSION_NAMESPACE]["reported_cost_usd"],
    )


def _v1_totals(session: Path) -> _Totals:
    """The totals of the ATIF v1 trajectory the v1 use case writes for ``session``."""
    result, _report = convert_and_audit(session)
    assert isinstance(result.trajectory, dict)
    metrics = cast("dict[str, Any]", result.trajectory["final_metrics"])
    return _Totals(
        metrics["total_prompt_tokens"],
        metrics["total_completion_tokens"],
        metrics["total_cost_usd"],
        metrics["extra"]["reported_cost_usd"],
    )


class TestWhatTheUnreadRecordCosts:
    """The tokens of the record file's call: in no step, and in Claude Code's own total.

    A recording of 2.1.346 shows it: a session that compacted holds two
    assistant records, and its last ``cost-state`` record counts three calls,
    the third being the summary request the record file itemizes. The fixture
    session is written the same way, so these tests can hold the consequence
    for the two cost figures of a trajectory without a recording.
    """

    def _session(self, root: Path) -> tuple[Path, list[dict[str, Any]], dict[str, Any]]:
        session = root / f"{_COMPACTED}.jsonl"
        records = read_records(session)
        (came,) = [
            record["attachment"]["came"]
            for record in read_records(root / _COMPACTED / _MODEL_CALLS_FILE)
            if "came" in record.get("attachment", {})
        ]
        return session, records, came["usage"]

    def test_the_fixtures_cost_state_counts_the_record_files_call(self) -> None:
        _session, records, record_usage = self._session(CLAUDE_FIXTURES)
        answers = [
            record["message"]["usage"] for record in records if record["type"] == "assistant"
        ]
        (cost_state,) = [record for record in records if record["type"] == "cost-state"]
        (counted,) = cost_state["modelUsage"].values()

        assert len(answers) == 2
        in_the_transcript = _usage_sum(answers)
        with_the_record = _usage_sum([*answers, record_usage])
        assert {key: counted[key] for key in with_the_record} == with_the_record
        assert in_the_transcript != with_the_record

    @pytest.mark.parametrize("totals", [_stored_totals, _v1_totals])
    def test_no_step_carries_those_tokens_and_the_reported_cost_includes_them(
        self, tmp_path: Path, totals: Callable[[Path], _Totals]
    ) -> None:
        root = copy_claude_fixtures(tmp_path / "projects")
        session, records, record_usage = self._session(root)
        answers = [
            record["message"]["usage"] for record in records if record["type"] == "assistant"
        ]
        in_the_transcript = _usage_sum(answers)

        unread = totals(session)

        # ATIF's input tokens are the uncached, cache-read and cache-creation input together.
        assert unread.prompt_tokens == (
            in_the_transcript["inputTokens"]
            + in_the_transcript["cacheReadInputTokens"]
            + in_the_transcript["cacheCreationInputTokens"]
        )
        assert unread.completion_tokens == in_the_transcript["outputTokens"]
        assert unread.reported_cost > unread.estimated_cost

        # The same session with the record file's call stored as an answer of the main
        # transcript: the estimate then reaches what Claude Code reported.
        position, last = next(
            (index, record)
            for index, record in reversed(list(enumerate(records)))
            if record["type"] == "assistant"
        )
        summary_call = {
            **last,
            "uuid": "a-summary",
            "parentUuid": last["uuid"],
            "requestId": "req-summary",
            "message": {**last["message"], "id": "msg-summary", "usage": record_usage},
        }
        write_records(session, [*records[: position + 1], summary_call, *records[position + 1 :]])

        counted = totals(session)

        assert counted.completion_tokens == (
            unread.completion_tokens + record_usage["output_tokens"]
        )
        assert counted.reported_cost == unread.reported_cost
        assert counted.estimated_cost == pytest.approx(unread.reported_cost, abs=1e-9)

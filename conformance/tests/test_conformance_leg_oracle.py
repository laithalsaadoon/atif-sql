# SPDX-License-Identifier: Apache-2.0

"""The oracle leg: this repository's ATIF v2 output against the official ``atif`` adapters.

The official side is the real one: the probe runs with this interpreter
against the ``atif`` SDK ``uv.lock`` pins, so nothing here reaches the
network. A release other than the installed one is a stand-in for the
isolated environment.

What must hold: over the committed fixtures and the committed
classification every row passes and every entry is shown; a defect planted
in this repository's output is a drift row that names the emitter and the
classification file; the classification is held in both directions; a
release that could not be reached is ``not-run`` on every row that needs it;
and over a developer's own sessions a row carries no id and no message.
"""

from __future__ import annotations

import ast
import dataclasses
import json
import shutil
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
from conformance_helpers import (
    CLAUDE_FIXTURES,
    REPO_ROOT,
    codex_fixture_records,
    make_options,
    write_codex_rollout,
)

from atif_conformance.allowlist import load_known_shapes
from atif_conformance.cli import build_parser
from atif_conformance.evidence import WITHHELD
from atif_conformance.isolated import RETURNCODE_NOT_STARTED, IsolatedRun
from atif_conformance.legs import oracle
from atif_conformance.legs.oracle import (
    CHECK_CLASSIFICATION,
    CHECK_EMIT,
    EMITTER_MODULES,
    LEG,
    oracle_rows,
)
from atif_conformance.model import LegContext, Options, Point, Result, SessionSet, Status
from atif_conformance.oracle import official
from atif_conformance.oracle.classification import (
    CHECK_ACTIONS,
    CHECK_ADAPTER,
    CHECK_STEPS,
    CHECK_STRICT,
    CHECK_TOKENS,
    CHECK_TRAJECTORIES,
    CLASSIFICATION_FILE,
    COMPARISON_CHECKS,
    OURS_CARRIES_MORE,
    OURS_DECIDES,
    THEIRS_WRONG,
    Classification,
    ClassificationError,
    load_classification,
    parse_classification,
)
from atif_conformance.pins import load_pins
from atif_conformance.runner import selected_legs, selected_sources
from atif_converter.domain.agents import AgentSource
from atif_converter.domain.errors import EmptySessionError

_ALL_CHECKS = (CHECK_EMIT, *COMPARISON_CHECKS, CHECK_CLASSIFICATION)
_INSTALLED = official.installed_version()
_OTHER = "9.9.9"

#: A change a test plants in this repository's trajectories document: its records, edited.
Plant = Callable[[list[dict[str, Any]]], None]


def _context(
    tmp_path: Path,
    *,
    agents: tuple[AgentSource, ...] = tuple(AgentSource),
    sources: tuple[str, ...] = ("fixtures",),
    **overrides: Any,
) -> LegContext:
    """A leg context as the runner builds it, over the fixtures unless told otherwise."""
    options = make_options(
        tmp_path / "work", agents=agents, sources=sources, legs=("oracle",), **overrides
    )
    outcomes = [source.collect(options) for source in selected_sources(options)]
    session_sets = tuple(outcome for outcome in outcomes if isinstance(outcome, SessionSet))
    assert len(session_sets) == len(outcomes), "every source asked delivered"
    return LegContext(
        options=options,
        session_sets=session_sets,
        known_shapes=load_known_shapes(),
        pins=load_pins(REPO_ROOT),
    )


def _rows(rows: Sequence[Result], agent: AgentSource) -> dict[str, Result]:
    """One agent's rows by check."""
    point = Point(agent.value)
    by_check = {row.check: row for row in rows if row.point is point}
    assert len(by_check) == len([row for row in rows if row.point is point])
    return by_check


def _statuses(rows: Sequence[Result], agent: AgentSource) -> dict[str, Status]:
    return {check: row.status for check, row in _rows(rows, agent).items()}


def _plant(monkeypatch: pytest.MonkeyPatch, agent: AgentSource, session: str, plant: Plant) -> None:
    """Make the emitter of ``agent`` write an edited document for the session named ``session``."""
    name = "emit_codex_v2" if agent is AgentSource.CODEX else "emit_claude_code_v2"
    real = getattr(oracle, name)

    def edited(path: Path) -> tuple[Any, Any]:
        conversion, report = real(path)
        if session not in path.name:
            return conversion, report
        records = [
            json.loads(line) for line in conversion.trajectories_document.split(b"\n") if line
        ]
        plant(records)
        document = "".join(json.dumps(record) + "\n" for record in records).encode()
        return dataclasses.replace(conversion, trajectories_document=document), report

    monkeypatch.setattr(oracle, name, edited)


def _steps(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [record["step"] for record in records if record["type"] == "step"]


def _assert_drift_names_real_files(row: Result, agent: AgentSource) -> None:
    assert row.status is Status.DRIFT, row.evidence
    assert [fix.file for fix in row.fix_here] == [EMITTER_MODULES[agent], CLASSIFICATION_FILE]
    for fix in row.fix_here:
        assert (REPO_ROOT / fix.file).is_file(), fix.file


class TestOverTheFixtures:
    def test_every_row_passes_with_the_committed_classification(self, tmp_path: Path) -> None:
        context = _context(tmp_path)
        rows = oracle_rows(context)
        for agent in AgentSource:
            assert _statuses(rows, agent) == dict.fromkeys(_ALL_CHECKS, Status.PASS), [
                row.to_json() for row in rows if row.status is not Status.PASS
            ]
        assert {row.source for row in rows} == {"fixtures"}
        adapter = _rows(rows, AgentSource.CODEX)[CHECK_ADAPTER]
        assert f"atif {_INSTALLED} (the SDK installed in this environment" in adapter.evidence[0]
        # The compressed rollout was refused as stored and compared from a decompressed copy.
        assert "`codex/compressed-rollout` 1" in adapter.evidence[0]
        assert adapter.evidence[1] == "the adapter converted 10 file(s)"

    def test_every_entry_of_the_committed_file_is_shown_by_a_fixture(self, tmp_path: Path) -> None:
        rows = oracle_rows(_context(tmp_path))
        classification = load_classification(REPO_ROOT)
        for agent in AgentSource:
            row = _rows(rows, agent)[CHECK_CLASSIFICATION]
            assert row.evidence[0] == (
                "every matcher of every entry matched a difference of these sessions"
            )
            table = row.evidence[1:]
            entries = classification.for_agent(agent)
            assert len(table) == len(entries)
            for line, entry in zip(table, entries, strict=True):
                assert line.startswith(f"{entry.kind}: `{entry.id}` in ")
                assert " in 0 session(s)" not in line
            assert {THEIRS_WRONG, OURS_CARRIES_MORE} <= {entry.kind for entry in entries}
        assert OURS_DECIDES in {entry.kind for entry in classification.entries}

    def test_the_token_row_states_both_totals(self, tmp_path: Path) -> None:
        rows = oracle_rows(_context(tmp_path, agents=(AgentSource.CODEX,)))
        tokens = _rows(rows, AgentSource.CODEX)[CHECK_TOKENS]
        assert tokens.evidence[1].startswith(
            "token totals, this repository's / the official adapter's: input "
        )
        assert "cache write 10220 / 0" in tokens.evidence[1]

    def test_the_documents_are_written_under_the_scratch_directory(self, tmp_path: Path) -> None:
        context = _context(tmp_path, agents=(AgentSource.CODEX,))
        oracle_rows(context)
        scratch = context.options.workdir / "oracle" / "fixtures" / "codex"
        assert sorted(path.name for path in scratch.glob("0000/*")) == [
            "official-0.atif.jsonl",
            "ours.atif.jsonl",
        ]
        assert not list(REPO_ROOT.glob("conformance/fixtures/**/*.atif.jsonl"))


class TestADefectPlantedInThisRepositorysOutput:
    def test_a_dropped_tool_call_is_drift_in_the_actions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def drop_a_call(records: list[dict[str, Any]]) -> None:
            step = next(step for step in _steps(records) if step.get("actions"))
            step["actions"].pop(0)

        _plant(monkeypatch, AgentSource.CODEX, "000000000003", drop_a_call)
        rows = oracle_rows(_context(tmp_path, agents=(AgentSource.CODEX,)))
        row = _rows(rows, AgentSource.CODEX)[CHECK_ACTIONS]
        _assert_drift_names_real_files(row, AgentSource.CODEX)
        assert (
            "1 unclassified difference(s) on `action` (side=theirs-only, ours=0, record=call)"
            in (row.evidence[0])
        )
        assert "000000000003.jsonl" in row.evidence[0]

    def test_a_dropped_subagent_link_is_drift_in_the_trajectories(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def drop_the_link(records: list[dict[str, Any]]) -> None:
            child = next(
                record["trajectory"]
                for record in records
                if record["type"] == "trajectory" and "#sub-" in record["trajectory_id"]
            )
            for member in ("parent_trajectory_id", "parent_reason", "parent_action_id"):
                child.pop(member, None)

        _plant(monkeypatch, AgentSource.CLAUDE_CODE, "000000000001", drop_the_link)
        rows = oracle_rows(_context(tmp_path, agents=(AgentSource.CLAUDE_CODE,)))
        row = _rows(rows, AgentSource.CLAUDE_CODE)[CHECK_TRAJECTORIES]
        _assert_drift_names_real_files(row, AgentSource.CLAUDE_CODE)
        said = "\n".join(row.evidence)
        assert "on `parent_reason` (ours=root, theirs=subagent)" in said
        assert "at 00000000-0000-7000-8000-000000000001#sub-a1" in said

    def test_one_token_more_is_drift_in_the_tokens_and_nowhere_else(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def add_a_token(records: list[dict[str, Any]]) -> None:
            step = next(step for step in _steps(records) if "metrics" in step)
            step["metrics"]["output_tokens"] += 1

        _plant(monkeypatch, AgentSource.CLAUDE_CODE, "000000000001", add_a_token)
        rows = oracle_rows(_context(tmp_path, agents=(AgentSource.CLAUDE_CODE,)))
        statuses = _statuses(rows, AgentSource.CLAUDE_CODE)
        assert [check for check, status in statuses.items() if status is not Status.PASS] == [
            CHECK_TOKENS
        ]
        row = _rows(rows, AgentSource.CLAUDE_CODE)[CHECK_TOKENS]
        _assert_drift_names_real_files(row, AgentSource.CLAUDE_CODE)
        assert (
            "on `output_tokens` (relation=ours-more, ours=other, theirs=set, condition=-)"
            in row.evidence[0]
        )

    def test_a_document_the_validator_warns_about_is_drift_in_the_strict_row(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def start_a_step_after_it_ends(records: list[dict[str, Any]]) -> None:
            step = _steps(records)[0]
            step["start_time"], step["end_time"] = "2026-01-01T00:00:09Z", "2026-01-01T00:00:01Z"

        _plant(monkeypatch, AgentSource.CODEX, "000000000003", start_a_step_after_it_ends)
        rows = oracle_rows(_context(tmp_path, agents=(AgentSource.CODEX,)))
        row = _rows(rows, AgentSource.CODEX)[CHECK_STRICT]
        _assert_drift_names_real_files(row, AgentSource.CODEX)
        assert "(side=ours, severity=WARNING, rule=chronology-inversion, step=" in row.evidence[0]

    def test_a_session_the_emitter_raises_on_is_drift_at_the_emitter(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def refuse(_path: Path) -> tuple[Any, Any]:
            msg = "no such record"
            raise KeyError(msg)

        monkeypatch.setattr(oracle, "emit_codex_v2", refuse)
        rows = oracle_rows(_context(tmp_path, agents=(AgentSource.CODEX,)))
        by_check = _rows(rows, AgentSource.CODEX)
        row = by_check[CHECK_EMIT]
        assert row.status is Status.DRIFT
        assert row.evidence[0].startswith("0 of 10 session(s) written as ATIF v2")
        assert "KeyError: 'no such record'" in row.evidence[1]
        assert [fix.file for fix in row.fix_here] == [EMITTER_MODULES[AgentSource.CODEX]]
        # Nothing was written, so nothing was asked of the official adapter.
        assert by_check[CHECK_ADAPTER].status is Status.NOT_RUN
        assert by_check[CHECK_ADAPTER].evidence == (
            "no session was written as ATIF v2, so nothing was asked",
        )


class TestAValueTheLogDoesNotState:
    """A wrong value of this repository's, behind a difference an entry accepts for a right one."""

    def test_a_child_action_the_log_does_not_hold_is_drift_in_the_actions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def invent_a_child(records: list[dict[str, Any]]) -> None:
            step = next(
                step
                for step in _steps(records)
                if any(action["action_id"] == "call_script" for action in step.get("actions", ()))
            )
            child = {**step["actions"][1], "action_id": "exec-9999", "event_ids": []}
            assert child["parent_action_id"] == "call_script"
            step["actions"].append(child)

        _plant(monkeypatch, AgentSource.CODEX, "000000000010", invent_a_child)
        rows = oracle_rows(_context(tmp_path, agents=(AgentSource.CODEX,)))
        row = _rows(rows, AgentSource.CODEX)[CHECK_ACTIONS]
        _assert_drift_names_real_files(row, AgentSource.CODEX)
        assert (
            "1 unclassified difference(s) on `action` (side=ours-only, ours=1, record=unknown), "
            "at exec-9999"
        ) in row.evidence[0]

    def test_a_cache_counted_twice_is_drift_in_the_tokens(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def count_the_cache_twice(records: list[dict[str, Any]]) -> None:
            metrics = next(
                step["metrics"]
                for step in _steps(records)
                if step.get("metrics", {}).get("cache_read_tokens")
            )
            metrics["input_tokens"] += metrics["cache_read_tokens"]

        _plant(monkeypatch, AgentSource.CODEX, "000000000012", count_the_cache_twice)
        rows = oracle_rows(_context(tmp_path, agents=(AgentSource.CODEX,)))
        statuses = _statuses(rows, AgentSource.CODEX)
        assert [check for check, status in statuses.items() if status is not Status.PASS] == [
            CHECK_TOKENS
        ]
        row = _rows(rows, AgentSource.CODEX)[CHECK_TOKENS]
        _assert_drift_names_real_files(row, AgentSource.CODEX)
        assert (
            "on `input_tokens` (relation=ours-more, ours=other, theirs=set, "
            "condition=usage-exclusive)"
        ) in row.evidence[0]

    def test_a_copied_record_kept_in_the_fork_is_drift_in_the_steps(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def move_to_the_fork(records: list[dict[str, Any]]) -> None:
            moved = next(
                record
                for record in records
                if record["type"] == "step" and record["step"]["event_ids"] == ["su-1"]
            )
            assert moved["trajectory_id"].endswith("#sub-b1")
            moved["trajectory_id"] = moved["trajectory_id"].replace("#sub-b1", "#sub-f1")

        _plant(monkeypatch, AgentSource.CLAUDE_CODE, "000000000013", move_to_the_fork)
        rows = oracle_rows(_context(tmp_path, agents=(AgentSource.CLAUDE_CODE,)))
        row = _rows(rows, AgentSource.CLAUDE_CODE)[CHECK_STEPS]
        _assert_drift_names_real_files(row, AgentSource.CLAUDE_CODE)
        assert (
            "on `step` (side=theirs-more, ours=1, source=user, record=copied-elsewhere), at su-1"
        ) in "\n".join(row.evidence)


class TestASessionTheEmitterCallsEmpty:
    def test_one_the_official_adapter_converts_is_drift(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = oracle.emit_codex_v2

        def empty_for_one(path: Path) -> tuple[Any, Any]:
            if "000000000003" in path.name:
                raise EmptySessionError(path.name)
            return real(path)

        monkeypatch.setattr(oracle, "emit_codex_v2", empty_for_one)
        rows = oracle_rows(_context(tmp_path, agents=(AgentSource.CODEX,)))
        by_check = _rows(rows, AgentSource.CODEX)
        assert by_check[CHECK_EMIT].status is Status.PASS
        assert by_check[CHECK_EMIT].evidence[0].startswith("9 of 10 session(s) written as ATIF v2")
        for check in (CHECK_TRAJECTORIES, CHECK_STEPS, CHECK_ACTIONS):
            _assert_drift_names_real_files(by_check[check], AgentSource.CODEX)
            assert "000000000003.jsonl" in by_check[check].evidence[0]
        assert (
            "on `trajectory` (side=theirs-only, parent_reason=root, record=-)"
            in by_check[CHECK_TRAJECTORIES].evidence[0]
        )
        assert by_check[CHECK_STEPS].evidence[-1].startswith("10 session(s) compared")

    def test_one_the_official_adapter_writes_no_step_for_is_skipped(self, tmp_path: Path) -> None:
        sessions = tmp_path / "sessions"
        rollout = write_codex_rollout(sessions, codex_fixture_records()[:1])
        with pytest.raises(EmptySessionError):
            oracle.emit_codex_v2(rollout)
        context = _context(
            tmp_path, agents=(AgentSource.CODEX,), sources=("local",), codex_dir=sessions, newest=0
        )
        by_check = _rows(oracle_rows(context), AgentSource.CODEX)
        assert by_check[CHECK_EMIT].evidence[0].startswith("0 of 1 session(s) written as ATIF v2")
        assert {row.status for row in by_check.values()} == {Status.NOT_RUN}


def _without(classification: Classification, entry_id: str) -> Classification:
    kept = tuple(entry for entry in classification.entries if entry.id != entry_id)
    assert len(kept) == len(classification.entries) - 1
    return dataclasses.replace(classification, entries=kept)


def _reads(classification: Classification) -> Callable[[Path], Classification]:
    """A stand-in for reading the classification file: ``classification``, whatever the root."""

    def read(_root: Path) -> Classification:
        return classification

    return read


class TestTheClassificationIsHeldBothWays:
    def test_a_difference_no_entry_accepts_is_drift_where_it_belongs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        committed = load_classification(REPO_ROOT)
        without = _without(committed, "claude-code/meta-step")
        monkeypatch.setattr(oracle, "load_classification", _reads(without))
        rows = oracle_rows(_context(tmp_path, agents=(AgentSource.CLAUDE_CODE,)))
        statuses = _statuses(rows, AgentSource.CLAUDE_CODE)
        assert [check for check, status in statuses.items() if status is not Status.PASS] == [
            CHECK_STEPS
        ]
        row = _rows(rows, AgentSource.CLAUDE_CODE)[CHECK_STEPS]
        _assert_drift_names_real_files(row, AgentSource.CLAUDE_CODE)
        assert row.evidence[0].endswith(
            "000000000007.jsonl: 1 unclassified difference(s) on `step` "
            "(side=ours-only, ours=1, source=user, record=user-meta), at m-1"
        )

    def test_a_matcher_no_fixture_shows_is_drift_naming_the_entry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        committed = load_classification(REPO_ROOT)
        document = json.loads((REPO_ROOT / CLASSIFICATION_FILE).read_text(encoding="utf-8"))
        entry = next(item for item in document["entries"] if item["id"] == "codex/cost")
        entry["matchers"].append(
            {"check": CHECK_TOKENS, "field": "cost_usd", "when": {"ours": "unset", "theirs": "set"}}
        )
        stale = parse_classification(document)
        assert len(stale.entries) == len(committed.entries)
        monkeypatch.setattr(oracle, "load_classification", _reads(stale))
        rows = oracle_rows(_context(tmp_path, agents=(AgentSource.CODEX,)))
        statuses = _statuses(rows, AgentSource.CODEX)
        assert [check for check, status in statuses.items() if status is not Status.PASS] == [
            CHECK_CLASSIFICATION
        ]
        row = _rows(rows, AgentSource.CODEX)[CHECK_CLASSIFICATION]
        assert row.status is Status.DRIFT
        assert row.evidence[0] == (
            "`codex/cost` matched nothing on `cost_usd` of `oracle-tokens` (ours=unset, theirs=set)"
        )
        assert [fix.file for fix in row.fix_here] == [
            CLASSIFICATION_FILE,
            "conformance/fixtures/codex/",
        ]
        assert (REPO_ROOT / row.fix_here[1].file).is_dir()

    def test_a_file_the_reader_refuses_is_drift_naming_the_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def refuse(_root: Path) -> Classification:
            msg = f"{CLASSIFICATION_FILE}: schema is 2; this reader takes 1"
            raise ClassificationError(msg)

        monkeypatch.setattr(oracle, "load_classification", refuse)
        rows = oracle_rows(_context(tmp_path))
        assert [(row.check, row.status) for row in rows] == [
            (CHECK_CLASSIFICATION, Status.DRIFT)
        ] * 2
        assert rows[0].evidence == (f"{CLASSIFICATION_FILE}: schema is 2; this reader takes 1",)
        assert rows[0].fix_here[0].file == CLASSIFICATION_FILE


class _Isolated:
    """A stand-in for the throwaway environment: records what was asked, answers as told."""

    def __init__(self, answer: Callable[[Path, Sequence[str], float], IsolatedRun]) -> None:
        self.answer = answer
        self.requirements: list[list[str]] = []

    def __call__(
        self, script: Path, arguments: Sequence[str], *, requirements: Sequence[str], timeout: float
    ) -> IsolatedRun:
        self.requirements.append(list(requirements))
        return self.answer(script, arguments, timeout)


def _not_started(_script: Path, _arguments: Sequence[str], _timeout: float) -> IsolatedRun:
    return IsolatedRun(("uv",), RETURNCODE_NOT_STARTED, "", "uv is not installed: uv")


def _as_release(release: str) -> Callable[[Path, Sequence[str], float], IsolatedRun]:
    """The real probe, answering under another release's name."""

    def answer(script: Path, arguments: Sequence[str], timeout: float) -> IsolatedRun:
        outcome = official.run_installed(script, arguments, timeout)
        document = json.loads(outcome.stdout.splitlines()[-1])
        document["atif_version"] = release
        return IsolatedRun(outcome.command, outcome.returncode, json.dumps(document), "")

    return answer


def _options(tmp_path: Path, **overrides: Any) -> Options:
    return make_options(tmp_path, sources=("fixtures",), legs=("oracle",), **overrides)


class TestWhichReleaseAnswers:
    def test_the_pin_is_the_installed_release_and_needs_no_environment(
        self, tmp_path: Path
    ) -> None:
        assert _INSTALLED is not None
        pins = load_pins(REPO_ROOT)
        assert pins["atif"] == _INSTALLED
        assert official.plan(_options(tmp_path), pins) == official.Plan(_INSTALLED, isolated=False)
        offline = _options(tmp_path, offline=True)
        assert official.plan(offline, pins) == official.Plan(_INSTALLED, isolated=False)

    def test_another_release_is_asked_in_a_throwaway_environment(self, tmp_path: Path) -> None:
        named = _options(tmp_path, expected_versions={"atif": _OTHER})
        assert official.plan(named, load_pins(REPO_ROOT)) == official.Plan(_OTHER, isolated=True)
        moved = official.plan(_options(tmp_path), {"atif": _OTHER})
        assert moved == official.Plan(_OTHER, isolated=True)

    def test_an_offline_run_uses_the_installed_release_and_says_so(self, tmp_path: Path) -> None:
        offline = _options(tmp_path, offline=True)
        chosen = official.plan(offline, {"atif": _OTHER}, installed="2.0.0")
        assert isinstance(chosen, official.Plan)
        assert (chosen.release, chosen.isolated) == ("2.0.0", False)
        assert chosen.note == (
            f"the pin is atif {_OTHER} and the installed SDK is 2.0.0: an offline run uses the "
            "installed one"
        )

    def test_an_offline_run_asked_for_another_release_cannot_look(self, tmp_path: Path) -> None:
        asked = _options(tmp_path, offline=True, expected_versions={"atif": _OTHER})
        chosen = official.plan(asked, load_pins(REPO_ROOT), installed="2.0.0")
        assert isinstance(chosen, official.Unavailable)
        cannot = (
            f"asked for atif {_OTHER}, the installed SDK is 2.0.0, and an offline run doesn't "
            "build the environment another release needs"
        )
        assert chosen.evidence == (cannot,)

    def test_with_no_pin_the_installed_release_answers(self, tmp_path: Path) -> None:
        assert official.plan(_options(tmp_path), {}, installed="2.0.0") == official.Plan(
            "2.0.0", isolated=False
        )

    def test_a_release_that_could_not_be_built_is_not_run_on_every_row(
        self, tmp_path: Path
    ) -> None:
        context = _context(tmp_path, expected_versions={"atif": _OTHER})
        isolated = _Isolated(_not_started)
        rows = oracle_rows(context, isolated=isolated)
        assert isolated.requirements == [[f"atif[pydantic]=={_OTHER}"]]
        for agent in AgentSource:
            statuses = _statuses(rows, agent)
            assert statuses.pop(CHECK_EMIT) is Status.PASS
            assert set(statuses.values()) == {Status.NOT_RUN}
            adapter = _rows(rows, agent)[CHECK_ADAPTER]
            assert adapter.evidence[0] == (
                f"`uv run --isolated --no-project --with 'atif[pydantic]=={_OTHER}'` did not start"
            )
            nothing = (
                "no official output to compare with: the `oracle-adapter` row of these sessions "
                "has the reason"
            )
            assert _rows(rows, agent)[CHECK_STEPS].evidence == (nothing,)

    def test_a_release_inside_the_dependency_cooldown_says_so(self, tmp_path: Path) -> None:
        def refused(_script: Path, _arguments: Sequence[str], _timeout: float) -> IsolatedRun:
            return IsolatedRun(("uv",), 1, "", "error: no version satisfies exclude-newer")

        context = _context(tmp_path, expected_versions={"atif": _OTHER})
        rows = oracle_rows(context, isolated=_Isolated(refused))
        adapter = _rows(rows, AgentSource.CODEX)[CHECK_ADAPTER]
        assert adapter.status is Status.NOT_RUN
        assert "exited 1, so there is no official output" in adapter.evidence[0]
        assert "younger than the dependency cooldown" in adapter.evidence[-1]

    def test_another_release_answers_and_the_rows_say_which(self, tmp_path: Path) -> None:
        context = _context(
            tmp_path, agents=(AgentSource.CODEX,), expected_versions={"atif": _OTHER}
        )
        isolated = _Isolated(_as_release(_OTHER))
        rows = oracle_rows(context, isolated=isolated)
        assert isolated.requirements == [[f"atif[pydantic]=={_OTHER}"]]
        assert set(_statuses(rows, AgentSource.CODEX).values()) == {Status.PASS}
        adapter = _rows(rows, AgentSource.CODEX)[CHECK_ADAPTER]
        assert f"atif {_OTHER} (in an isolated environment, " in adapter.evidence[0]

    def test_an_environment_that_holds_another_release_than_asked_is_not_run(
        self, tmp_path: Path
    ) -> None:
        context = _context(
            tmp_path, agents=(AgentSource.CODEX,), expected_versions={"atif": _OTHER}
        )
        rows = oracle_rows(context, isolated=_Isolated(_as_release("9.9.8")))
        adapter = _rows(rows, AgentSource.CODEX)[CHECK_ADAPTER]
        assert adapter.status is Status.NOT_RUN
        assert adapter.evidence == (f"asked for atif {_OTHER} and the environment holds 9.9.8",)

    def test_an_answer_the_leg_cannot_read_names_the_probe(self) -> None:
        assert official.parse_answer("", "x") == "the probe printed nothing"
        assert isinstance(official.parse_answer("not json", "x"), str)
        other_layout = official.parse_answer(json.dumps({"probe": 99}), "x")
        assert other_layout == "the probe answered in layout 99; this leg reads 1"
        no_sdk = official.parse_answer(json.dumps({"probe": 1, "atif_version": None}), "x")
        assert no_sdk == "the probe found no `atif` SDK in its environment"

    def test_a_release_with_no_adapters_is_not_run_and_names_the_probe(
        self, tmp_path: Path
    ) -> None:
        def no_adapters(_script: Path, _arguments: Sequence[str], _timeout: float) -> IsolatedRun:
            answer = {
                "probe": official.PROBE_VERSION,
                "atif_version": _OTHER,
                "adapters_error": "ModuleNotFoundError: No module named 'atif.adapters'",
            }
            return IsolatedRun(("uv",), 0, json.dumps(answer), "")

        context = _context(
            tmp_path, agents=(AgentSource.CODEX,), expected_versions={"atif": _OTHER}
        )
        rows = oracle_rows(context, isolated=_Isolated(no_adapters))
        statuses = _statuses(rows, AgentSource.CODEX)
        assert statuses.pop(CHECK_EMIT) is Status.PASS
        assert set(statuses.values()) == {Status.NOT_RUN}
        adapter = _rows(rows, AgentSource.CODEX)[CHECK_ADAPTER]
        said = (
            f"atif {_OTHER} has no adapters the probe can import: ModuleNotFoundError: No "
            "module named 'atif.adapters'"
        )
        assert adapter.evidence == (said,)
        assert adapter.fix_here[0].file == official.PROBE_SCRIPT
        assert (REPO_ROOT / adapter.fix_here[0].file).is_file()


def _local_claude(tmp_path: Path) -> Path:
    """A directory of Claude Code sessions handed over as the developer's own."""
    root = tmp_path / "projects"
    shutil.copytree(CLAUDE_FIXTURES, root)
    return root


class TestOverADevelopersOwnSessions:
    def test_a_difference_is_counted_and_the_record_it_sits_on_is_not_named(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        committed = load_classification(REPO_ROOT)
        without = _without(committed, "claude-code/meta-step")
        monkeypatch.setattr(oracle, "load_classification", _reads(without))
        context = _context(
            tmp_path,
            agents=(AgentSource.CLAUDE_CODE,),
            sources=("local",),
            claude_dir=_local_claude(tmp_path),
            newest=0,
        )
        row = _rows(oracle_rows(context), AgentSource.CLAUDE_CODE)[CHECK_STEPS]
        assert (row.status, row.source) == (Status.DRIFT, "local")
        assert row.evidence[0].endswith(
            "1 unclassified difference(s) on `step` "
            "(side=ours-only, ours=1, source=user, record=user-meta)"
        )
        assert "m-1" not in "\n".join(row.evidence)

    def test_an_entry_the_sessions_do_not_show_is_no_finding(self, tmp_path: Path) -> None:
        root = _local_claude(tmp_path)
        for path in sorted(root.rglob("*0000000000[01][783]*")):
            if path.is_dir():
                shutil.rmtree(path)
            elif path.exists():
                path.unlink()
        context = _context(
            tmp_path,
            agents=(AgentSource.CLAUDE_CODE,),
            sources=("local",),
            claude_dir=root,
            newest=0,
        )
        row = _rows(oracle_rows(context), AgentSource.CLAUDE_CODE)[CHECK_CLASSIFICATION]
        assert row.status is Status.PASS
        assert row.evidence[0] == (
            "an entry these sessions do not show is no finding outside the fixtures"
        )
        assert any(
            line.endswith("`claude-code/line-separator` in 0 session(s), 0 occurrence(s)")
            for line in row.evidence
        )

    def test_an_error_keeps_its_message_out_of_the_row(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def refuse(_path: Path) -> tuple[Any, Any]:
            msg = "the secret a session held"
            raise ValueError(msg)

        monkeypatch.setattr(oracle, "emit_claude_code_v2", refuse)
        local = _context(
            tmp_path / "local",
            agents=(AgentSource.CLAUDE_CODE,),
            sources=("local",),
            claude_dir=_local_claude(tmp_path),
        )
        row = _rows(oracle_rows(local), AgentSource.CLAUDE_CODE)[CHECK_EMIT]
        assert row.status is Status.DRIFT
        assert row.evidence[1].endswith(f"ValueError {WITHHELD}")
        assert "secret" not in "\n".join(row.evidence)
        quoted = _context(
            tmp_path / "quoted",
            agents=(AgentSource.CLAUDE_CODE,),
            sources=("local",),
            claude_dir=tmp_path / "projects",
            quote_errors=True,
        )
        row = _rows(oracle_rows(quoted), AgentSource.CLAUDE_CODE)[CHECK_EMIT]
        assert "ValueError: the secret a session held" in row.evidence[1]


class TestTheProbeAndTheRegistration:
    def test_the_probe_imports_the_standard_library_and_nothing_of_this_repository(self) -> None:
        tree = ast.parse((REPO_ROOT / official.PROBE_SCRIPT).read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add((node.module or "").split(".")[0])
        assert imported <= sys.stdlib_module_names, imported - sys.stdlib_module_names

    def test_the_probe_and_the_leg_agree_on_the_answers_layout(self) -> None:
        source = (REPO_ROOT / official.PROBE_SCRIPT).read_text(encoding="utf-8")
        assert f"PROBE_VERSION = {official.PROBE_VERSION}\n" in source
        assert f'SDK_DISTRIBUTION = "{official.SDK_DISTRIBUTION}"\n' in source
        assert 'ADAPTERS_MODULE = "atif.adapters"\n' in source

    def test_the_leg_runs_offline_at_the_two_agents_points(self, tmp_path: Path) -> None:
        assert (LEG.name, LEG.offline) == ("oracle", True)
        assert LEG.points == (Point.CLAUDE_CODE, Point.CODEX)
        assert LEG in selected_legs(make_options(tmp_path, offline=True))

    def test_the_tool_takes_the_release_to_ask_as_a_flag(self) -> None:
        arguments = build_parser().parse_args(["--leg", "oracle", "--atif-version", _OTHER])
        assert arguments.atif_version == _OTHER
        assert arguments.leg == ["oracle"]

# SPDX-License-Identifier: Apache-2.0

"""The engine on its own: trajectories the reference implementation wrote, loaded and queried.

What must hold: the script writes trajectories with the locked harbor
release that set every field its models declare, at the newest schema
version they accept; a field they would leave unset is reported; a release
that was asked for and could not be run is ``not-run``; and a reference
trajectory the engine cannot type is a ``reference-load`` drift row.

No environment is built here: the isolated runner is replaced by a stand-in,
and the locked release runs with this environment's interpreter.
"""

from __future__ import annotations

import ast
import copy
import importlib.metadata
import json
import runpy
import subprocess
import sys
import typing
from pathlib import Path
from typing import Any

import pytest
from conformance_engine_helpers import (
    REFERENCE_CHECKS,
    by_check,
    ensure_ducklake,
    run_engine,
    use_reference_sets,
)
from conformance_helpers import REPO_ROOT, make_options

from atif_conformance.engine import reference
from atif_conformance.engine.reference import (
    SCRIPT_FILE,
    ReferenceSet,
    isolated_reference,
    locked_reference,
    parse_report,
    reference_sets,
)
from atif_conformance.isolated import IsolatedRun
from atif_conformance.model import Status
from atif_conformance.report import EXIT_DRIFT, EXIT_NOT_RUN, EXIT_PASS, Report
from atif_converter.domain.atif import UPSTREAM_VERSION, Trajectory
from atif_converter.domain.atif.trajectory_validator import TrajectoryValidator

_DUCK = "packages/atif-duck/src/atif_duck"
_FULL = "00000000-0000-7000-8000-0000000000a1"
_MINIMAL = "00000000-0000-7000-8000-0000000000a2"


@pytest.fixture(scope="module", autouse=True)
def ducklake_extension() -> None:
    ensure_ducklake()


@pytest.fixture(scope="module")
def locked() -> ReferenceSet:
    return locked_reference()


def _reference_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *sets: ReferenceSet, **overrides: Any
) -> Report:
    """A run of the leg over no session at all, with ``sets`` as its reference sets."""
    use_reference_sets(monkeypatch, *sets)
    return run_engine(tmp_path, sources=(), **overrides)


class TestScript:
    def test_the_locked_release_writes_both_trajectories_at_the_newest_version(
        self, locked: ReferenceSet
    ) -> None:
        assert locked.unavailable is None
        assert locked.harbor_version == importlib.metadata.version("harbor") == UPSTREAM_VERSION
        accepted = typing.get_args(Trajectory.model_fields["schema_version"].annotation)
        assert locked.schema_version == accepted[-1]
        assert list(locked.trajectories) == [_FULL, _MINIMAL]
        assert {doc["schema_version"] for doc in locked.trajectories.values()} == {accepted[-1]}
        assert locked.rejected == ()

    def test_they_set_every_field_the_locked_models_declare(self, locked: ReferenceSet) -> None:
        assert locked.unset_fields == ()

    def test_the_minimal_one_sets_only_what_is_required(self, locked: ReferenceSet) -> None:
        assert locked.trajectories[_MINIMAL] == {
            "schema_version": locked.schema_version,
            "agent": {"name": "reference-agent", "version": "1.0.0"},
            "steps": [{"step_id": 1, "source": "user", "message": "Say hello."}],
        }

    def test_the_vendored_models_and_validator_accept_what_the_reference_wrote(
        self, locked: ReferenceSet
    ) -> None:
        for document in locked.trajectories.values():
            assert Trajectory.model_validate(document).to_json_dict() == document
            validator = TrajectoryValidator()
            assert validator.validate(document), validator.errors

    def test_a_field_no_trajectory_sets_is_listed(self) -> None:
        script = runpy.run_path(str(REPO_ROOT / SCRIPT_FILE))
        model = script["Trajectory"]
        found: set[str] = set()
        script["set_fields"](model.model_validate(script["minimal_document"]("ATIF-v1.7")), found)
        assert found == {
            "Trajectory.schema_version",
            "Trajectory.agent",
            "Trajectory.steps",
            "Agent.name",
            "Agent.version",
            "Step.step_id",
            "Step.source",
            "Step.message",
        }
        unset = script["declared_fields"](model) - found
        assert {"Step.timestamp", "Metrics.prompt_tokens", "AudioSource.duration_sec"} <= unset

    def test_the_script_imports_nothing_from_this_repository(self) -> None:
        tree = ast.parse((REPO_ROOT / SCRIPT_FILE).read_text(encoding="utf-8"))
        imported = {
            (node.module or "").split(".")[0]
            if isinstance(node, ast.ImportFrom)
            else node.names[0].name.split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, (ast.Import, ast.ImportFrom))
        }
        standard_library = {"__future__", "importlib", "json", "re", "sys", "typing"}
        assert imported == {*standard_library, "harbor"}


class TestRunning:
    def test_a_report_that_is_not_one_is_unavailable(self) -> None:
        assert "the script printed no JSON document" in str(
            parse_report("x", "Traceback").unavailable
        )
        assert parse_report("x", "[1]").unavailable == (
            "the script printed something other than a report"
        )
        empty = parse_report("x", "{}")
        assert empty.unavailable is None
        assert dict(empty.trajectories) == {}

    def test_the_locked_run_uses_this_interpreter_and_reports_a_failure(self) -> None:
        commands: list[list[str]] = []

        def fails(command: list[str], **_options: Any) -> subprocess.CompletedProcess[str]:
            commands.append(command)
            return subprocess.CompletedProcess(command, 1, "", "Traceback\nImportError: harbor\n")

        outcome = locked_reference(runner=fails)
        assert commands == [[sys.executable, str(REPO_ROOT / SCRIPT_FILE)]]
        assert outcome.unavailable == "the script exited 1: ImportError: harbor"

        def missing(command: list[str], **_options: Any) -> subprocess.CompletedProcess[str]:
            raise FileNotFoundError(command[0])

        assert "the script did not run" in str(locked_reference(runner=missing).unavailable)

    def test_another_release_runs_isolated_with_that_release_pinned(self) -> None:
        asked: list[tuple[Path, list[str]]] = []
        printed = json.dumps(
            {
                "harbor_version": "0.28.0",
                "schema_version": "ATIF-v1.9",
                "trajectories": [{"id": "a", "trajectory": {"steps": []}}, {"id": "junk"}],
                "rejected": ["b: refused"],
                "unset_fields": ["Step.new_field"],
            }
        )

        def stand_in(script: Path, *, requirements: list[str]) -> IsolatedRun:
            asked.append((script, requirements))
            return IsolatedRun(("uv", "run"), 0, printed, "")

        outcome = isolated_reference("0.28.0", run=stand_in)
        assert asked == [(REPO_ROOT / SCRIPT_FILE, ["harbor==0.28.0"])]
        assert outcome == ReferenceSet(
            "harbor 0.28.0 (a throwaway environment)",
            harbor_version="0.28.0",
            schema_version="ATIF-v1.9",
            trajectories={"a": {"steps": []}},
            rejected=("b: refused",),
            unset_fields=("Step.new_field",),
        )

    def test_an_environment_that_could_not_be_built_is_unavailable(self) -> None:
        def no_network(_script: Path, *, requirements: list[str]) -> IsolatedRun:
            del requirements
            return IsolatedRun(("uv", "run", "--isolated"), 2, "", "error: no network\n")

        outcome = isolated_reference("0.28.0", run=no_network)
        assert outcome.unavailable == "`uv run --isolated` exited 2: error: no network"
        assert dict(outcome.trajectories) == {}

    def test_the_command_names_the_script_by_its_place_in_the_repository(self) -> None:
        def no_network(script: Path, *, requirements: list[str]) -> IsolatedRun:
            del requirements
            return IsolatedRun(("uv", "run", "--isolated", str(script)), 2, "", "error: none\n")

        outcome = isolated_reference("0.28.0", run=no_network)
        # The same line on every machine: no path of the checkout it ran in.
        assert outcome.unavailable == f"`uv run --isolated {SCRIPT_FILE}` exited 2: error: none"
        assert str(REPO_ROOT) not in str(outcome.unavailable)


class TestWhichReleases:
    @pytest.fixture(autouse=True)
    def stand_ins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def locked() -> ReferenceSet:
            return ReferenceSet("locked", harbor_version="0.24.0")

        def isolated(release: str) -> ReferenceSet:
            return ReferenceSet(f"isolated {release}")

        monkeypatch.setattr(reference, "locked_reference", locked)
        monkeypatch.setattr(reference, "isolated_reference", isolated)

    def _labels(self, tmp_path: Path, **overrides: Any) -> list[tuple[str, str | None]]:
        options = make_options(tmp_path, **overrides)
        return [(found.label, found.unavailable) for found in reference_sets(options)]

    def test_no_named_release_is_the_locked_one_alone(self, tmp_path: Path) -> None:
        assert self._labels(tmp_path) == [("locked", None)]

    def test_naming_the_locked_release_does_not_run_it_twice(self, tmp_path: Path) -> None:
        versions = {"harbor": "0.24.0"}
        assert self._labels(tmp_path, expected_versions=versions) == [("locked", None)]

    def test_another_named_release_runs_isolated_as_well(self, tmp_path: Path) -> None:
        versions = {"harbor": "0.28.0"}
        assert self._labels(tmp_path, expected_versions=versions) == [
            ("locked", None),
            ("isolated 0.28.0", None),
        ]

    def test_an_offline_run_says_it_did_not_run_the_named_release(self, tmp_path: Path) -> None:
        versions = {"harbor": "0.28.0"}
        assert self._labels(tmp_path, expected_versions=versions, offline=True) == [
            ("locked", None),
            ("harbor 0.28.0", "an offline run doesn't build the environment that release needs"),
        ]


class TestRows:
    def test_the_locked_reference_loads_and_queries(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, locked: ReferenceSet
    ) -> None:
        report = _reference_run(tmp_path, monkeypatch, locked)
        rows = by_check(report, None)
        assert list(rows) == list(REFERENCE_CHECKS)
        assert {row.status for row in rows.values()} == {Status.PASS}
        assert {row.version for row in rows.values()} == {locked.schema_version}
        assert rows["reference-load"].evidence == (
            (
                f"the locked harbor release (this environment): 2 trajectory(ies) at "
                f"{locked.schema_version} written by harbor {UPSTREAM_VERSION} went through the "
                "corpus writer and both lake writers; `lake verify` found no difference"
            ),
        )
        assert report.exit_code == EXIT_PASS

    @pytest.mark.parametrize(
        ("member", "value"),
        [("prompt_tokens", "many"), ("prompt_tokens", {"input": 1200})],
    )
    def test_a_field_the_loader_cannot_type_is_reference_load_drift(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        locked: ReferenceSet,
        member: str,
        value: Any,
    ) -> None:
        """The lake's writers skip a session they cannot load; over a reference set that is drift."""
        documents = copy.deepcopy(dict(locked.trajectories))
        agent_step = next(step for step in documents[_FULL]["steps"] if "metrics" in step)
        agent_step["metrics"][member] = value
        untypable = ReferenceSet(
            "a release that changed a type",
            harbor_version="9.9.9",
            schema_version=locked.schema_version,
            trajectories=documents,
        )
        report = _reference_run(tmp_path, monkeypatch, untypable)
        rows = by_check(report, None)
        load = rows["reference-load"]
        assert load.status is Status.DRIFT
        (line,) = load.evidence
        assert line.startswith(
            "a release that changed a type: the lake did not load: the rebuild refused session "
            f"{_FULL}: trajectory.atif.jsonl: not an ATIF document the SDK can read: "
            "ValidationError"
        )
        assert [fix.file for fix in load.fix_here] == [
            f"{_DUCK}/infrastructure/atif_documents.py",
            f"{_DUCK}/domain/spine_rows.py",
            f"{_DUCK}/domain/lake.py",
            f"{_DUCK}/domain/raw_readers.py",
        ]
        assert rows["reference-query"].status is Status.NOT_RUN
        assert report.exit_code == EXIT_DRIFT

    def test_a_field_the_reference_leaves_unset_is_drift_naming_the_script(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, locked: ReferenceSet
    ) -> None:
        newer = ReferenceSet(
            "harbor 0.99.0 (a throwaway environment)",
            harbor_version="0.99.0",
            schema_version=locked.schema_version,
            trajectories=locked.trajectories,
            rejected=(f"{_MINIMAL}: 1 validation error for Trajectory",),
            unset_fields=("Step.new_field", "Trajectory.other_field"),
        )
        report = _reference_run(tmp_path, monkeypatch, newer)
        load = by_check(report, None)["reference-load"]
        assert load.status is Status.DRIFT
        assert load.evidence == (
            (
                "harbor 0.99.0 (a throwaway environment): harbor 0.99.0's models refuse a reference "
                f"trajectory: {_MINIMAL}: 1 validation error for Trajectory"
            ),
            (
                "harbor 0.99.0 (a throwaway environment): harbor 0.99.0's models declare 2 field(s) "
                "no reference trajectory sets, so loading them says nothing about: Step.new_field, "
                "Trajectory.other_field"
            ),
        )
        assert [(fix.file, fix.where) for fix in load.fix_here] == [(SCRIPT_FILE, "full_document")]
        # What it did write still loads, so the query row looks at it.
        assert by_check(report, None)["reference-query"].status is Status.PASS

    def test_a_release_that_could_not_run_makes_both_rows_not_run_beside_one_that_passed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, locked: ReferenceSet
    ) -> None:
        unavailable = ReferenceSet("harbor 0.28.0", unavailable="uv is not installed")
        report = _reference_run(tmp_path, monkeypatch, locked, unavailable)
        rows = by_check(report, None)
        assert {row.status for row in rows.values()} == {Status.NOT_RUN}
        assert rows["reference-load"].evidence == (
            "the locked harbor release (this environment): passed",
            "harbor 0.28.0: uv is not installed",
        )
        assert rows["reference-query"].evidence[1] == (
            "harbor 0.28.0: no reference trajectory was loaded; see `reference-load`"
        )
        assert rows["reference-load"].fix_here == ()
        assert report.exit_code == EXIT_NOT_RUN

    def test_no_release_at_all_is_not_run_never_a_pass(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        report = _reference_run(tmp_path, monkeypatch)
        assert [(row.check, row.status) for row in report.results] == [
            (check, Status.NOT_RUN) for check in REFERENCE_CHECKS
        ]

    def test_a_release_that_wrote_nothing_is_drift(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        silent = ReferenceSet("harbor 0.99.0", harbor_version="0.99.0")
        load = by_check(_reference_run(tmp_path, monkeypatch, silent), None)["reference-load"]
        assert load.status is Status.DRIFT
        assert load.evidence == ("harbor 0.99.0: harbor 0.99.0 wrote no reference trajectory",)

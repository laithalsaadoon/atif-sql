# SPDX-License-Identifier: Apache-2.0

"""The ATIF leg: the vendored models and validator against an upstream harbor release.

Nothing here builds an environment or reaches the network. The isolated run
is replaced by a stand-in, of two kinds:

* an upstream whose files are the vendored ones (built from the vendored
  tree itself, so it needs no harbor), edited per test to plant one
  difference: a changed file, a moved schema, a new spec version, a
  rejected trajectory;
* the real probe script, run by path in this interpreter against the
  harbor release ``uv.lock`` pins, which is the release the files were
  vendored from, so every row must pass.

What must hold: each planted difference is a drift row that names the file
to edit, and a run that could not ask upstream is ``not-run`` on every row,
never a pass.
"""

from __future__ import annotations

import ast
import json
import platform
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

import pydantic
import pytest
from conformance_helpers import CODEX_FIXTURES, REPO_ROOT, make_options

from atif_conformance import conversion as conversion_module
from atif_conformance.allowlist import load_known_shapes
from atif_conformance.evidence import WITHHELD
from atif_conformance.isolated import (
    RETURNCODE_NOT_STARTED,
    RETURNCODE_TIMED_OUT,
    IsolatedRun,
)
from atif_conformance.legs import atif
from atif_conformance.legs.atif import (
    CONVERTER_STAMPS,
    HEADER_LINES,
    LEG,
    PROBE_SCRIPT,
    PROBE_VERSION,
    VENDORED_DIR,
    assigned_literals,
    atif_rows,
    parse_answer,
    schema_differences,
    spec_versions,
    upstream_equivalent,
)
from atif_conformance.model import Leg, LegContext, Point, Result, SessionSet, Status
from atif_conformance.pins import PINS_FILE, load_pins
from atif_conformance.report import EXIT_NOT_RUN, EXIT_PASS
from atif_conformance.runner import run, selected_legs, selected_sources
from atif_converter.domain import atif as vendored, claude_code_conversion, codex_conversion, v2
from atif_converter.domain.agents import AgentSource
from atif_converter.domain.atif.trajectory_validator import TrajectoryValidator

_VENDORED = REPO_ROOT / VENDORED_DIR
_RECORDED = vendored.UPSTREAM_VERSION
#: A release after the vendored one, for the rows that depend on which is newer.
_NEWER = "99.0.0"
_DOMAIN = "packages/atif-converter/src/atif_converter/domain"

#: A change a test plants in the stand-in's answer before the leg reads it.
Edit = Callable[[dict[str, Any]], None]


def _vendored_answer(trajectories: Sequence[str], release: str) -> dict[str, Any]:
    """What the probe prints for an upstream whose models and validator are the vendored ones."""
    sources = {
        path.name: upstream_equivalent(path.read_text(encoding="utf-8"))
        for path in sorted(_VENDORED.glob("*.py"))
    }
    validator_source = sources.pop("trajectory_validator.py")
    validations: list[dict[str, Any]] = []
    for path in trajectories:
        checker = TrajectoryValidator()
        valid = checker.validate(json.loads(Path(path).read_text(encoding="utf-8")))
        validations.append({"path": path, "valid": valid, "errors": list(checker.errors)})
    return {
        "probe": PROBE_VERSION,
        "harbor_version": release,
        "pydantic_version": pydantic.VERSION,
        "python_version": platform.python_version(),
        "model_sources": sources,
        "validator_source": validator_source,
        "exports": sorted(set(vendored.__all__) - {"UPSTREAM_DISTRIBUTION", "UPSTREAM_VERSION"}),
        "json_schema": vendored.Trajectory.model_json_schema(),
        "atif_majors": {
            "offered": ["1", "2"],
            "sdk_version": "2.0.0",
            "native": {"claude-code": ["1", "2"], "codex": ["1", "2"]},
        },
        "validations": validations,
        "errors": {},
    }


class _Upstream:
    """A stand-in for ``run_isolated``: answers as the vendored tree would, after ``edit``."""

    def __init__(self, release: str = _RECORDED, edit: Edit | None = None) -> None:
        self.release = release
        self.edit = edit
        self.calls: list[tuple[Path, list[str], list[str]]] = []

    def __call__(
        self, script: Path, arguments: Sequence[str] = (), *, requirements: Sequence[str]
    ) -> IsolatedRun:
        self.calls.append((script, list(arguments), list(requirements)))
        flag, list_file = arguments
        assert flag == "--trajectories"
        document = _vendored_answer(
            json.loads(Path(list_file).read_text(encoding="utf-8")), self.release
        )
        if self.edit is not None:
            self.edit(document)
        return IsolatedRun(
            ("uv",), 0, "a line a release printed on import\n" + json.dumps(document), ""
        )


def _failed(returncode: int, stderr: str = "", stdout: str = "") -> Callable[..., IsolatedRun]:
    def stand_in(*_arguments: Any, **_keywords: Any) -> IsolatedRun:
        return IsolatedRun(("uv",), returncode, stdout, stderr)

    return stand_in


def _context(
    tmp_path: Path,
    *,
    harbor: str | None = None,
    sources: tuple[str, ...] = ("fixtures",),
    agents: tuple[AgentSource, ...] = tuple(AgentSource),
) -> LegContext:
    """A leg context over the fixtures, as the runner builds it."""
    options = make_options(
        tmp_path / "work",
        agents=agents,
        sources=sources,
        legs=("atif",),
        expected_versions={"harbor": harbor} if harbor else {},
    )
    outcomes = [source.collect(options) for source in selected_sources(options)]
    session_sets = tuple(outcome for outcome in outcomes if isinstance(outcome, SessionSet))
    assert len(session_sets) == len(outcomes), "the fixtures always deliver"
    return LegContext(
        options=options,
        session_sets=session_sets,
        known_shapes=load_known_shapes(),
        pins=load_pins(REPO_ROOT),
    )


def _checks(rows: Sequence[Result]) -> dict[str, Result]:
    by_check = {row.check: row for row in rows}
    assert len(by_check) == len(rows), "one row per check when one source delivered"
    return by_check


def _statuses(rows: Sequence[Result]) -> dict[str, Status]:
    return {check: row.status for check, row in _checks(rows).items()}


_ALL_PASS = {
    "upstream-release": Status.PASS,
    "vendored-models": Status.PASS,
    "json-schema": Status.PASS,
    "spec-version": Status.PASS,
    "validate-output": Status.PASS,
}


def _files(row: Result) -> list[str]:
    return [fix.file for fix in row.fix_here]


def _assert_drift_names_a_real_file(row: Result) -> None:
    assert row.status is Status.DRIFT
    assert row.fix_here, "a drift row names where to fix it"
    for fix in row.fix_here:
        assert (REPO_ROOT / fix.file).exists() or fix.file.startswith("/"), fix.file


class TestAnUpstreamThatIsTheVendoredCopy:
    def test_every_row_passes_and_carries_the_release_tested(self, tmp_path: Path) -> None:
        upstream = _Upstream()
        rows = atif_rows(_context(tmp_path, harbor=_RECORDED), isolated=upstream)
        assert _statuses(rows) == _ALL_PASS
        assert {row.point for row in rows} == {Point.ATIF}
        assert {row.version for row in rows} == {_RECORDED}
        assert [row.source for row in rows] == [None, None, None, None, "fixtures"]
        assert not any(row.fix_here for row in rows)

    def test_it_asks_for_the_release_named_and_for_the_newest_otherwise(
        self, tmp_path: Path
    ) -> None:
        named, newest = _Upstream(), _Upstream()
        atif_rows(_context(tmp_path / "named", harbor=_RECORDED), isolated=named)
        atif_rows(_context(tmp_path / "newest"), isolated=newest)
        assert named.calls[0][2] == [f"harbor=={_RECORDED}"]
        assert newest.calls[0][2] == ["harbor"]
        assert named.calls[0][0] == REPO_ROOT / PROBE_SCRIPT
        assert len(named.calls) == len(newest.calls) == 1, "one environment per run"

    def test_the_trajectories_it_hands_over_are_the_converters_atif_v1_output_in_the_scratch_dir(
        self, tmp_path: Path
    ) -> None:
        upstream = _Upstream()
        context = _context(tmp_path)
        atif_rows(context, isolated=upstream)
        list_file = Path(upstream.calls[0][1][1])
        listed = json.loads(list_file.read_text(encoding="utf-8"))
        # A harbor release's validator reads ATIF v1, so it is handed what the ATIF v1 use
        # case writes for each session, and never the flat reading of the ATIF v2 document.
        conversions = [
            entry
            for session_set in context.session_sets
            for entry in context.conversions(session_set)
        ]
        assert listed == [str(entry.v1_trajectory_path) for entry in conversions]
        assert not {str(entry.trajectory_path) for entry in conversions} & set(listed)
        assert len(listed) == 17
        assert list_file.is_relative_to(tmp_path / "work")
        assert all(Path(path).is_relative_to(tmp_path / "work") for path in listed)
        for path in listed:
            stamp = json.loads(Path(path).read_text(encoding="utf-8"))["schema_version"]
            assert stamp in {
                claude_code_conversion.SCHEMA_VERSION,
                codex_conversion._SCHEMA_VERSION,
            }

    def test_the_newest_release_row_says_the_cooldown_it_was_resolved_under(
        self, tmp_path: Path
    ) -> None:
        rows = atif_rows(_context(tmp_path), isolated=_Upstream())
        release = _checks(rows)["upstream-release"]
        assert f"harbor {_RECORDED} is the newest release uv resolves" in release.evidence[0]
        assert "exclude-newer" in release.evidence[0]
        assert f"the vendored files record harbor {_RECORDED}" in release.evidence[2]

    @pytest.mark.parametrize(
        ("exemption", "said"),
        [
            ('exclude-newer-package = { harbor = "2026-01-02T03:04:05Z" }\n', True),
            ('exclude-newer-package = { other = "2026-01-02T03:04:05Z" }\n', False),
            ("exclude-newer-package = 7\n", False),
            ("", False),
        ],
    )
    def test_the_newest_release_row_names_an_exemption_that_admits_harbor(
        self, tmp_path: Path, exemption: str, said: bool
    ) -> None:
        """With an exemption, "keeps younger releases out" alone is not what uv resolved under."""
        context = _context(tmp_path)
        root = tmp_path / "root"
        root.mkdir()
        (root / "pyproject.toml").write_text(
            f'[tool.uv]\nexclude-newer = "72 hours"\n{exemption}', encoding="utf-8"
        )
        moved = replace(context, options=replace(context.options, repo_root=root))
        answer = parse_answer(json.dumps(_vendored_answer([], _RECORDED)))
        assert isinstance(answer, atif.Answer)
        line = atif._release_row(moved, answer, _VENDORED).evidence[0]
        assert 'exclude-newer = "72 hours"' in line
        assert ("admits harbor up to 2026-01-02T03:04:05Z" in line) is said

    @staticmethod
    def _under(tmp_path: Path, settings: str, *, harbor: str | None = None) -> LegContext:
        """A context whose repository root holds only a manifest with these uv settings."""
        context = _context(tmp_path, harbor=harbor)
        root = tmp_path / "root"
        root.mkdir()
        (root / "pyproject.toml").write_text(f"[tool.uv]\n{settings}", encoding="utf-8")
        return replace(context, options=replace(context.options, repo_root=root))

    @pytest.mark.parametrize(
        ("exemption", "said"),
        [
            ('exclude-newer-package = { harbor = "2026-01-02T03:04:05Z" }\n', True),
            ('exclude-newer-package = { other = "2026-01-02T03:04:05Z" }\n', False),
            ("", False),
        ],
    )
    def test_a_release_asked_for_by_version_names_the_exemption_too(
        self, tmp_path: Path, exemption: str, said: bool
    ) -> None:
        """`--harbor-version` is how a pin's run is made: the row says what admitted it."""
        context = self._under(tmp_path, f'exclude-newer = "72 hours"\n{exemption}', harbor="1.2.3")
        answer = parse_answer(json.dumps(_vendored_answer([], "1.2.3")))
        assert isinstance(answer, atif.Answer)
        line = atif._release_row(context, answer, _VENDORED).evidence[0]
        assert "is the release `--harbor-version` asked for" in line
        assert ("admits harbor up to 2026-01-02T03:04:05Z" in line) is said

    @pytest.mark.parametrize(
        ("settings", "now", "said"),
        [
            # 72 hours after the instant is 2026-01-05T03:04:05Z: the boundary is not past it.
            ('exclude-newer = "72 hours"\n{entry}', "2026-01-05T03:04:05+00:00", False),
            ('exclude-newer = "72 hours"\n{entry}', "2026-01-05T03:04:06+00:00", True),
            ('exclude-newer = "3 days"\n{entry}', "2026-01-05T03:04:06+00:00", True),
            ('exclude-newer = "1 week"\n{entry}', "2026-01-05T03:04:06+00:00", False),
            ('exclude-newer = "72 hours"\n{entry}', "2026-01-02T03:04:06+00:00", False),
            # Nothing to outlive, or a value in a form the leg does not read: never said.
            ('exclude-newer = "72 hours"\n', "2030-01-01T00:00:00+00:00", False),
            ('exclude-newer = "2026-01-01T00:00:00Z"\n{entry}', "2030-01-01T00:00:00+00:00", False),
            (
                'exclude-newer = "72 hours"\nexclude-newer-package = { harbor = "soon" }\n',
                "2030-01-01T00:00:00+00:00",
                False,
            ),
            # uv reads a bare date as the end of that day in the system's time zone, which
            # is not an instant this leg can state, so it says nothing.
            (
                'exclude-newer = "72 hours"\nexclude-newer-package = { harbor = "2026-01-02" }\n',
                "2030-01-01T00:00:00+00:00",
                False,
            ),
        ],
    )
    @pytest.mark.parametrize("harbor", [None, "1.2.3"])
    def test_an_exemption_the_window_has_reached_is_named_as_one_to_delete(
        self, tmp_path: Path, settings: str, now: str, said: bool, harbor: str | None
    ) -> None:
        """Past its time the entry is a cap on harbor, and a passing row has to say so."""
        entry = 'exclude-newer-package = { harbor = "2026-01-02T03:04:05Z" }\n'
        context = self._under(tmp_path, settings.replace("{entry}", entry), harbor=harbor)
        answer = parse_answer(json.dumps(_vendored_answer([], "1.2.3")))
        assert isinstance(answer, atif.Answer)
        row = atif._release_row(context, answer, _VENDORED, datetime.fromisoformat(now))
        assert row.status is Status.PASS
        expected = (
            "the `exclude-newer-package` entry for harbor in pyproject.toml is past the time "
            "the window reached it, and now keeps out every harbor release uploaded after "
            "2026-01-02T03:04:05Z, however old: delete it"
        )
        assert (row.evidence[-1] == expected) is said
        assert len(row.evidence) == (4 if said else 3)

    def test_with_no_session_set_the_four_rows_that_read_no_session_still_run(
        self, tmp_path: Path
    ) -> None:
        rows = atif_rows(_context(tmp_path, sources=()), isolated=_Upstream())
        assert _statuses(rows) == {
            check: status for check, status in _ALL_PASS.items() if check != "validate-output"
        }


class TestTheEnvironmentCouldNotBeBuilt:
    def test_no_network_is_not_run_on_every_row_and_never_a_pass(self, tmp_path: Path) -> None:
        stderr = (
            "error: Failed to fetch: `https://pypi.org/simple/harbor/`\n  Caused by: dns error\n"
        )
        rows = atif_rows(_context(tmp_path), isolated=_failed(2, stderr))
        assert _statuses(rows) == dict.fromkeys(_ALL_PASS, Status.NOT_RUN)
        release = _checks(rows)["upstream-release"]
        assert "exited 2" in release.evidence[0]
        assert "`uv run --isolated --no-project --with harbor`" in release.evidence[0]
        assert any("Failed to fetch" in line for line in release.evidence)
        for check in ("vendored-models", "json-schema", "spec-version", "validate-output"):
            assert "upstream-release" in _checks(rows)[check].evidence[0]
        assert _checks(rows)["validate-output"].source == "fixtures"

    def test_the_registered_leg_exits_not_run_when_the_environment_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(atif, "run_isolated", _failed(2, "error: no network"))
        report = run(make_options(tmp_path, sources=("fixtures",), legs=("atif",)))
        assert [row.status for row in report.results] == [Status.NOT_RUN] * 5
        assert report.exit_code == EXIT_NOT_RUN

    @pytest.mark.parametrize(
        ("returncode", "said"),
        [
            (RETURNCODE_NOT_STARTED, "did not start"),
            (RETURNCODE_TIMED_OUT, "was stopped at its time limit"),
        ],
    )
    def test_a_missing_uv_and_a_timeout_say_which(
        self, tmp_path: Path, returncode: int, said: str
    ) -> None:
        rows = atif_rows(_context(tmp_path), isolated=_failed(returncode, "the reason"))
        release = _checks(rows)["upstream-release"]
        assert release.status is Status.NOT_RUN
        assert said in release.evidence[0]
        assert release.evidence[1] == "the reason"

    @pytest.mark.parametrize(
        "exemption",
        [
            "",
            # An entry the window has not reached admits more and caps nothing yet.
            'exclude-newer-package = { harbor = "2999-01-01T00:00:00Z" }\n',
        ],
    )
    def test_a_release_inside_the_dependency_cooldown_says_so(
        self, tmp_path: Path, exemption: str
    ) -> None:
        """Over a manifest of its own: the repository's entry would tie this to the clock."""
        stderr = (
            "error: No solution found when resolving `--with` dependencies\n"
            "hint: `harbor` was filtered by `exclude-newer` to only include packages uploaded "
            "before a cutoff.\n"
        )
        context = _context(tmp_path, harbor=_NEWER)
        root = tmp_path / "root"
        root.mkdir()
        (root / "pyproject.toml").write_text(
            f'[tool.uv]\nexclude-newer = "72 hours"\n{exemption}', encoding="utf-8"
        )
        moved = replace(context, options=replace(context.options, repo_root=root))
        rows = atif_rows(moved, isolated=_failed(1, stderr))
        release = _checks(rows)["upstream-release"]
        assert release.status is Status.NOT_RUN
        assert release.version == _NEWER
        assert f"--with harbor=={_NEWER}" in release.evidence[0]
        assert "dependency cooldown" in release.evidence[-1]
        assert not release.fix_here

    def test_a_release_kept_out_by_an_exemption_the_window_has_reached_names_the_entry(
        self, tmp_path: Path
    ) -> None:
        """A release older than the window that uv still filters is the entry's doing."""
        stderr = (
            "error: No solution found when resolving `--with` dependencies\n"
            "hint: `harbor` was filtered by `exclude-newer` to only include packages uploaded "
            "before a cutoff.\n"
        )
        context = _context(tmp_path, harbor=_NEWER)
        root = tmp_path / "root"
        root.mkdir()
        (root / "pyproject.toml").write_text(
            '[tool.uv]\nexclude-newer = "72 hours"\n'
            'exclude-newer-package = { harbor = "2020-01-02T03:04:05Z" }\n',
            encoding="utf-8",
        )
        moved = replace(context, options=replace(context.options, repo_root=root))
        release = _checks(atif_rows(moved, isolated=_failed(1, stderr)))["upstream-release"]
        assert release.status is Status.NOT_RUN
        assert "uploaded after 2020-01-02T03:04:05Z, however old: delete it" in release.evidence[-1]
        assert not any("it can be tested once" in line for line in release.evidence)
        assert [(fix.file, fix.where) for fix in release.fix_here] == [
            ("pyproject.toml", "tool.uv.exclude-newer-package")
        ]

    @pytest.mark.parametrize(
        ("stdout", "said"),
        [
            ("", "printed nothing"),
            ("Traceback (most recent call last):", "is not JSON"),
            ("[1, 2]", "not a JSON object"),
            (json.dumps({"probe": PROBE_VERSION + 1}), "this leg reads layout"),
            (
                json.dumps({"probe": PROBE_VERSION, "harbor_version": None}),
                "harbor is not installed",
            ),
        ],
    )
    def test_an_answer_the_leg_cannot_read_is_not_run_and_names_the_probe(
        self, tmp_path: Path, stdout: str, said: str
    ) -> None:
        rows = atif_rows(_context(tmp_path), isolated=_failed(0, stdout=stdout))
        assert _statuses(rows) == dict.fromkeys(_ALL_PASS, Status.NOT_RUN)
        release = _checks(rows)["upstream-release"]
        assert said in release.evidence[0]
        assert _files(release) == [PROBE_SCRIPT]

    def test_an_environment_that_holds_another_release_than_asked_is_not_run(
        self, tmp_path: Path
    ) -> None:
        rows = atif_rows(_context(tmp_path, harbor=_NEWER), isolated=_Upstream(release=_RECORDED))
        release = _checks(rows)["upstream-release"]
        assert release.status is Status.NOT_RUN
        assert (
            f"asked for harbor {_NEWER} and the environment holds {_RECORDED}" in release.evidence
        )


class TestVendoredModels:
    def _copy(self, tmp_path: Path) -> Path:
        return Path(shutil.copytree(_VENDORED, tmp_path / "vendored"))

    def test_a_planted_difference_in_a_vendored_file_is_drift_naming_the_file(
        self, tmp_path: Path
    ) -> None:
        tree = self._copy(tmp_path)
        step = tree / "step.py"
        lines = step.read_text(encoding="utf-8").splitlines(keepends=True)
        planted_at = HEADER_LINES + 3
        lines.insert(planted_at, "PLANTED = 1\n")
        step.write_text("".join(lines), encoding="utf-8")
        rows = atif_rows(_context(tmp_path), vendored_dir=tree, isolated=_Upstream())
        row = _checks(rows)["vendored-models"]
        _assert_drift_names_a_real_file(row)
        assert row.evidence == (
            (
                f"`step.py` differs from harbor {_RECORDED}'s `src/harbor/models/trajectories/step.py`: "
                f"upstream adds 0 line(s) and drops 1, first at line {planted_at + 1} of the vendored "
                "file"
            ),
        )
        assert _files(row) == [
            f"{tree}/step.py",
            f"{tree}/__init__.py",
            "uv.lock",
            PINS_FILE,
        ]
        assert "under the 5 header lines" in row.fix_here[0].change
        assert row.fix_here[1].where == "UPSTREAM_VERSION"
        assert row.fix_here[3].where == "upstreams.harbor"
        others = {check: status for check, status in _statuses(rows).items() if check != row.check}
        assert set(others.values()) == {Status.PASS}

    def test_the_repositorys_own_tree_is_named_by_its_repository_path(self, tmp_path: Path) -> None:
        def change_the_validator(document: dict[str, Any]) -> None:
            document["validator_source"] += "# a line upstream added\n"

        rows = atif_rows(_context(tmp_path), isolated=_Upstream(edit=change_the_validator))
        row = _checks(rows)["vendored-models"]
        _assert_drift_names_a_real_file(row)
        assert "`trajectory_validator.py` differs" in row.evidence[0]
        assert "`src/harbor/utils/trajectory_validator.py`" in row.evidence[0]
        assert "upstream adds 1 line(s) and drops 0" in row.evidence[0]
        assert _files(row)[0] == f"{VENDORED_DIR}/trajectory_validator.py"
        assert _files(row)[1] == f"{VENDORED_DIR}/__init__.py"

    def test_a_file_only_one_side_has_and_a_name_only_one_side_exports_are_drift(
        self, tmp_path: Path
    ) -> None:
        def move_files(document: dict[str, Any]) -> None:
            document["model_sources"]["handoff.py"] = "class Handoff: ...\n"
            del document["model_sources"]["tool_call.py"]
            document["exports"] = [*document["exports"], "Handoff"]
            document["exports"].remove("ToolCall")

        rows = atif_rows(_context(tmp_path), isolated=_Upstream(edit=move_files))
        row = _checks(rows)["vendored-models"]
        assert row.status is Status.DRIFT
        assert row.evidence == (
            (
                f"harbor {_RECORDED} has `src/harbor/models/trajectories/handoff.py`, which is not "
                "vendored"
            ),
            (
                f"`tool_call.py` is vendored and harbor {_RECORDED} has no "
                "`src/harbor/models/trajectories/tool_call.py`"
            ),
            f"harbor {_RECORDED} exports `Handoff`, which `__init__.py` does not",
            f"`__init__.py` exports `ToolCall`, which harbor {_RECORDED} does not",
        )
        assert _files(row)[:3] == [
            f"{VENDORED_DIR}/handoff.py",
            f"{VENDORED_DIR}/tool_call.py",
            f"{VENDORED_DIR}/__init__.py",
        ]
        assert row.fix_here[2].where == "__all__"

    def test_files_that_match_a_newer_release_leave_the_record_of_it_to_move(
        self, tmp_path: Path
    ) -> None:
        rows = atif_rows(_context(tmp_path), isolated=_Upstream(release=_NEWER))
        row = _checks(rows)["vendored-models"]
        _assert_drift_names_a_real_file(row)
        assert f"`UPSTREAM_VERSION` still records {_RECORDED}" in row.evidence[0]
        assert [(fix.file, fix.where) for fix in row.fix_here] == [
            (f"{VENDORED_DIR}/__init__.py", "UPSTREAM_VERSION"),
            ("uv.lock", "harbor"),
            (PINS_FILE, "upstreams.harbor"),
        ]
        assert f"harbor=={_NEWER}" in row.fix_here[1].change

    def test_files_that_match_an_older_release_pass(self, tmp_path: Path) -> None:
        rows = atif_rows(_context(tmp_path), isolated=_Upstream(release="0.1.0"))
        assert _statuses(rows) == _ALL_PASS

    def test_a_part_the_release_did_not_give_is_not_run_and_the_other_rows_still_run(
        self, tmp_path: Path
    ) -> None:
        def lose_the_validator(document: dict[str, Any]) -> None:
            del document["validator_source"]
            document["errors"]["validator_source"] = "ModuleNotFoundError: No module named 'x'"

        rows = atif_rows(_context(tmp_path), isolated=_Upstream(edit=lose_the_validator))
        row = _checks(rows)["vendored-models"]
        assert row.status is Status.NOT_RUN
        assert "`validator_source`" in row.evidence[0]
        assert "ModuleNotFoundError" in row.evidence[0]
        assert _files(row) == [PROBE_SCRIPT]
        others = {check: status for check, status in _statuses(rows).items() if check != row.check}
        assert set(others.values()) == {Status.PASS}

    def test_the_header_and_import_path_are_all_that_separate_a_vendored_file_from_upstream(
        self,
    ) -> None:
        text = (_VENDORED / "trajectory_validator.py").read_text(encoding="utf-8")
        equivalent = upstream_equivalent(text)
        assert equivalent.startswith('"""Validator for Agent Trajectory Interchange Format')
        assert "from harbor.models.trajectories import Trajectory" in equivalent
        assert "atif_converter" not in equivalent


def _schema_of(document: dict[str, Any], model: str) -> dict[str, Any]:
    return document["json_schema"]["$defs"][model]


class TestJsonSchema:
    def test_a_planted_difference_is_drift_naming_the_place_and_the_models_file(
        self, tmp_path: Path
    ) -> None:
        def add_a_field(document: dict[str, Any]) -> None:
            _schema_of(document, "Step")["properties"]["handoff"] = {"type": "string"}
            _schema_of(document, "Step")["description"] = "Reworded."

        rows = atif_rows(_context(tmp_path), isolated=_Upstream(edit=add_a_field))
        row = _checks(rows)["json-schema"]
        _assert_drift_names_a_real_file(row)
        assert row.evidence == (
            "`$defs.Step.properties.handoff` is in upstream's schema and not in the vendored one",
            "`$defs.Step.description` differs",
        )
        assert _files(row)[0] == f"{VENDORED_DIR}/step.py"
        assert _files(row)[1:] == [f"{VENDORED_DIR}/__init__.py", "uv.lock", PINS_FILE]

    def test_one_source_under_two_generators_is_not_work_for_this_repository(
        self, tmp_path: Path
    ) -> None:
        def another_generator(document: dict[str, Any]) -> None:
            document["pydantic_version"] = "9.9.9"
            _schema_of(document, "Step")["title"] = "A Step"

        rows = atif_rows(_context(tmp_path), isolated=_Upstream(edit=another_generator))
        row = _checks(rows)["json-schema"]
        assert row.status is Status.PASS
        assert "are the generator's" in row.evidence[0]
        assert f"pydantic {pydantic.VERSION} generated the vendored schema" in row.evidence[0]
        assert row.evidence[1] == "`$defs.Step.title` differs"

    def test_two_generators_do_not_excuse_a_difference_when_a_model_file_differs(
        self, tmp_path: Path
    ) -> None:
        def another_generator_and_source(document: dict[str, Any]) -> None:
            document["pydantic_version"] = "9.9.9"
            document["model_sources"]["step.py"] += "# changed upstream\n"
            _schema_of(document, "Step")["title"] = "A Step"

        rows = atif_rows(_context(tmp_path), isolated=_Upstream(edit=another_generator_and_source))
        row = _checks(rows)["json-schema"]
        _assert_drift_names_a_real_file(row)
        assert "which can account for some of these" in row.evidence[-1]

    def test_differences_are_listed_by_path_with_what_a_list_gained_and_lost(self) -> None:
        ours = {"a": {"enum": ["x", "y"], "kept": 1, "gone": 2}, "b": [1, {"c": 1}]}
        theirs = {"a": {"enum": ["y", "z"], "kept": 1, "new": 3}, "b": [1, {"c": 2}]}
        assert schema_differences(ours, theirs) == [
            ("a.enum", "differs: upstream adds `z` and upstream drops `x`"),
            ("a.gone", "is in the vendored schema and not in upstream's"),
            ("a.new", "is in upstream's schema and not in the vendored one"),
            ("b", "differs: upstream adds `{'c': 2}` and upstream drops `{'c': 1}`"),
        ]
        assert schema_differences(ours, ours) == []
        assert schema_differences({"a": 1}, {"a": "1"}) == [("a", "differs")]


class TestSpecVersion:
    def test_a_version_upstream_adds_and_writes_is_drift_naming_the_model_and_the_stamps(
        self, tmp_path: Path
    ) -> None:
        def add_a_version(document: dict[str, Any]) -> None:
            field = _schema_of(document, "Trajectory")["properties"]["schema_version"]
            field["enum"] = [*field["enum"], "ATIF-v1.9"]
            field["default"] = "ATIF-v1.9"

        rows = atif_rows(_context(tmp_path), isolated=_Upstream(edit=add_a_version))
        row = _checks(rows)["spec-version"]
        _assert_drift_names_a_real_file(row)
        assert row.evidence == (
            f"harbor {_RECORDED} accepts `ATIF-v1.9`, which the vendored models reject",
            (
                f"harbor {_RECORDED} writes `ATIF-v1.9` by default and the vendored models write "
                f"`{vendored.Trajectory.model_fields['schema_version'].default}`"
            ),
        )
        assert [(fix.file, fix.where) for fix in row.fix_here[:3]] == [
            (f"{VENDORED_DIR}/trajectory.py", "Trajectory.schema_version"),
            (f"{_DOMAIN}/claude_code_conversion.py", "SCHEMA_VERSION"),
            (f"{_DOMAIN}/codex_conversion.py", "_SCHEMA_VERSION"),
        ]
        assert "decide whether the converter moves" in row.fix_here[1].change
        # The ATIF v2 stamp is not of a major version those models hold, so it is not asked to move.
        assert f"{_DOMAIN}/v2/__init__.py" not in [fix.file for fix in row.fix_here]

    def test_a_version_the_converter_stamps_that_upstream_dropped_is_drift_naming_the_stamp(
        self, tmp_path: Path
    ) -> None:
        stamped = claude_code_conversion.SCHEMA_VERSION

        def drop_the_stamped_version(document: dict[str, Any]) -> None:
            field = _schema_of(document, "Trajectory")["properties"]["schema_version"]
            field["enum"] = [version for version in field["enum"] if version != stamped]

        rows = atif_rows(_context(tmp_path), isolated=_Upstream(edit=drop_the_stamped_version))
        row = _checks(rows)["spec-version"]
        _assert_drift_names_a_real_file(row)
        assert row.evidence[0] == (
            f"the vendored models accept `{stamped}`, which harbor {_RECORDED} rejects"
        )
        assert (
            f"the converter stamps `{stamped}` (`SCHEMA_VERSION` in "
            f"`{_DOMAIN}/claude_code_conversion.py`), which harbor {_RECORDED} rejects"
        ) in row.evidence
        assert "stamp a version" in row.fix_here[1].change

    def test_a_schema_that_does_not_enumerate_its_versions_is_not_run(self, tmp_path: Path) -> None:
        def free_form(document: dict[str, Any]) -> None:
            _schema_of(document, "Trajectory")["properties"]["schema_version"] = {"type": "string"}

        rows = atif_rows(_context(tmp_path), isolated=_Upstream(edit=free_form))
        row = _checks(rows)["spec-version"]
        assert row.status is Status.NOT_RUN
        assert f"harbor {_RECORDED}'s schema does not enumerate" in row.evidence[0]
        assert _checks(rows)["json-schema"].status is Status.DRIFT

    def test_the_major_versions_a_release_offers_are_the_ones_the_converters_stamp(
        self, tmp_path: Path
    ) -> None:
        """Nothing is listed as not yet held: the release offers 1 and 2, and both are stamped."""
        assert atif.ATIF_MAJORS_NOT_YET_HELD == {}
        row = _checks(atif_rows(_context(tmp_path), isolated=_Upstream()))["spec-version"]
        assert row.status is Status.PASS
        # The row names each stamp it read: the two of the ATIF v1 use cases, which the
        # release's models accept, and the ATIF v2 emitters', which those models cannot
        # accept or reject and whose major version the release offers.
        accepted = (
            (claude_code_conversion.SCHEMA_VERSION, "SCHEMA_VERSION", "claude_code_conversion.py"),
            (codex_conversion._SCHEMA_VERSION, "_SCHEMA_VERSION", "codex_conversion.py"),
        )
        beyond = f"`{v2.SCHEMA_VERSION}` (`SCHEMA_VERSION` in `{_DOMAIN}/v2/__init__.py`)"
        assert row.evidence[1].startswith(f"harbor {_RECORDED}'s models accept what the converter")
        for stamp, constant, file in accepted:
            assert f"`{stamp}` (`{constant}` in `{_DOMAIN}/{file}`)" in row.evidence[1]
        assert beyond not in row.evidence[1]
        assert row.evidence[2].startswith(f"the converter also stamps {beyond}, of a major version")
        assert row.evidence[-1] == (
            f"harbor {_RECORDED} offers to write ATIF major version(s) `1`, `2`"
        )

    def test_no_major_version_listed_as_not_yet_held_is_one_the_converters_stamp(self) -> None:
        # An entry is deleted with the change that writes its version: one left behind would
        # say in every passing row that nothing here writes a version the converters stamp.
        stamped = {
            str(assigned_literals(REPO_ROOT / file)[constant])
            .removeprefix("ATIF-v")
            .partition(".")[0]
            for file, constant in CONVERTER_STAMPS
        }
        assert stamped == {"1", "2"}
        assert not set(atif.ATIF_MAJORS_NOT_YET_HELD) & stamped

    def test_a_major_version_listed_as_not_yet_held_passes_and_is_named_in_the_row(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A third major version a release starts to offer, once it was read and listed."""

        def offer_a_third(document: dict[str, Any]) -> None:
            document["atif_majors"]["offered"] = ["1", "2", "3"]
            document["atif_majors"]["native"]["codex"] = ["1", "2", "3"]

        monkeypatch.setitem(atif.ATIF_MAJORS_NOT_YET_HELD, "3", "what was read of it")
        rows = atif_rows(_context(tmp_path), isolated=_Upstream(edit=offer_a_third))
        row = _checks(rows)["spec-version"]
        assert row.status is Status.PASS
        assert row.evidence[-1] == (
            f"harbor {_RECORDED} also writes ATIF major version(s) `3` with the `atif` SDK "
            "2.0.0; from their own logs for `codex`. Nothing here writes it yet: "
            "`ATIF_MAJORS_NOT_YET_HELD` in `conformance/atif_conformance/legs/atif.py` says what "
            "was read, and CONFORMING.md that atif-sql follows it"
        )

    def test_a_major_version_nobody_read_is_drift_naming_the_list(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A third major version a release starts to offer, and major version 2 were it not stamped."""

        def offer_a_third(document: dict[str, Any]) -> None:
            document["atif_majors"]["offered"] = ["1", "2", "3"]

        rows = atif_rows(_context(tmp_path / "third"), isolated=_Upstream(edit=offer_a_third))
        row = _checks(rows)["spec-version"]
        _assert_drift_names_a_real_file(row)
        assert row.evidence == (
            (
                f"harbor {_RECORDED} writes ATIF major version(s) `3` (`JobConfig.atif_versions`, "
                "with the `atif` SDK 2.0.0), which nothing here reads, writes or lists as read"
            ),
        )
        assert [(fix.file, fix.where) for fix in row.fix_here] == [
            ("conformance/atif_conformance/legs/atif.py", "ATIF_MAJORS_NOT_YET_HELD")
        ]
        # Major version 2 passes above because the ATIF v2 emitters stamp it. Without that
        # stamp the same release is drift at the same place.
        v1_only = tuple(entry for entry in CONVERTER_STAMPS if "/v2/" not in entry[0])
        assert len(v1_only) == len(CONVERTER_STAMPS) - 1
        monkeypatch.setattr(atif, "CONVERTER_STAMPS", v1_only)
        row = _checks(atif_rows(_context(tmp_path / "second"), isolated=_Upstream()))[
            "spec-version"
        ]
        _assert_drift_names_a_real_file(row)
        assert row.evidence == (
            (
                f"harbor {_RECORDED} writes ATIF major version(s) `2` (`JobConfig.atif_versions`, "
                "with the `atif` SDK 2.0.0), which nothing here reads, writes or lists as read"
            ),
        )

    def test_a_release_that_stops_writing_the_converters_major_version_is_drift(
        self, tmp_path: Path
    ) -> None:
        def only_the_second(document: dict[str, Any]) -> None:
            document["atif_majors"]["offered"] = ["2"]
            document["atif_majors"]["native"]["codex"] = ["2"]

        rows = atif_rows(_context(tmp_path), isolated=_Upstream(edit=only_the_second))
        row = _checks(rows)["spec-version"]
        _assert_drift_names_a_real_file(row)
        assert row.evidence == (
            (
                f"harbor {_RECORDED} no longer offers to write ATIF major version `1`, which the "
                "converters stamp"
            ),
            (
                f"harbor {_RECORDED}'s `codex` agent no longer writes ATIF major version `1` from "
                "its own logs, so the parity oracle has nothing to compare the port with"
            ),
        )
        assert _files(row) == ["packages/atif-converter/tests/harbor_oracle.py"]

    def test_a_release_with_no_setting_writes_one_major_version_and_passes(
        self, tmp_path: Path
    ) -> None:
        def before_the_setting(document: dict[str, Any]) -> None:
            document["atif_majors"] = {"offered": None, "sdk_version": None, "native": {}}

        rows = atif_rows(_context(tmp_path), isolated=_Upstream(edit=before_the_setting))
        row = _checks(rows)["spec-version"]
        assert row.status is Status.PASS
        assert row.evidence[-1] == (
            f"harbor {_RECORDED} has no setting for the ATIF major version it writes"
        )

    @pytest.mark.parametrize(
        "part",
        [
            None,
            "2",
            {"offered": [], "sdk_version": None, "native": {}},
            {"offered": ["1", 2], "sdk_version": None, "native": {}},
            {"offered": ["1"], "sdk_version": 2, "native": {}},
            {"offered": ["1"], "sdk_version": None, "native": {"codex": "1"}},
            {"offered": ["1"], "sdk_version": None},
        ],
    )
    def test_major_versions_the_probe_did_not_give_are_not_run_and_never_a_pass(
        self, tmp_path: Path, part: object
    ) -> None:
        def plant(document: dict[str, Any]) -> None:
            document["atif_majors"] = part
            document["errors"] = {"atif_majors": "LookupError: a made-up reason"}

        rows = atif_rows(_context(tmp_path), isolated=_Upstream(edit=plant))
        row = _checks(rows)["spec-version"]
        assert row.status is Status.NOT_RUN
        assert row.evidence == (
            (
                f"the probe could not read `atif_majors` from harbor {_RECORDED}: "
                "LookupError: a made-up reason"
            ),
        )
        assert _files(row) == [PROBE_SCRIPT]

    def test_the_stamps_the_leg_reads_are_the_ones_the_converters_write(self) -> None:
        read = {
            file: assigned_literals(REPO_ROOT / file)[constant]
            for file, constant in CONVERTER_STAMPS
        }
        assert read == {
            f"{_DOMAIN}/claude_code_conversion.py": claude_code_conversion.SCHEMA_VERSION,
            f"{_DOMAIN}/codex_conversion.py": codex_conversion._SCHEMA_VERSION,
            f"{_DOMAIN}/v2/__init__.py": v2.SCHEMA_VERSION,
        }
        assert v2.SCHEMA_VERSION == "ATIF-v2.0"
        assert assigned_literals(_VENDORED / "__init__.py")["UPSTREAM_VERSION"] == _RECORDED

    def test_versions_are_read_through_a_reference_and_from_a_single_value(self) -> None:
        versions = spec_versions(vendored.Trajectory.model_json_schema())
        assert versions is not None
        accepted, default = versions
        assert accepted[0] == "ATIF-v1.0"
        assert default == vendored.Trajectory.model_fields["schema_version"].default
        only = {"properties": {"schema_version": {"const": "ATIF-v2.0", "default": "ATIF-v2.0"}}}
        assert spec_versions(only) == (("ATIF-v2.0",), "ATIF-v2.0")
        assert spec_versions({"properties": {}}) is None
        assert spec_versions({"$ref": "#/$defs/Missing", "$defs": {}}) is None


def _break_first_trajectory(context: LegContext, agent: AgentSource) -> Path:
    """Remove a required field from the first ATIF v1 trajectory the converter wrote for ``agent``."""
    session_set = next(entry for entry in context.session_sets if entry.agent is agent)
    conversion = context.conversions(session_set)[0]
    assert conversion.v1_trajectory_path is not None
    document = json.loads(conversion.v1_trajectory_path.read_text(encoding="utf-8"))
    del document["agent"]
    conversion.v1_trajectory_path.write_text(json.dumps(document), encoding="utf-8")
    return conversion.session


class TestValidateOutput:
    def test_a_planted_invalid_trajectory_is_drift_naming_the_session_and_the_converter(
        self, tmp_path: Path
    ) -> None:
        context = _context(tmp_path)
        session = _break_first_trajectory(context, AgentSource.CODEX)
        rows = atif_rows(context, isolated=_Upstream())
        row = _checks(rows)["validate-output"]
        _assert_drift_names_a_real_file(row)
        assert row.source == "fixtures"
        assert row.evidence == (
            f"claude-code: harbor {_RECORDED}'s validator accepts all 7 trajectory(ies)",
            f"codex: harbor {_RECORDED}'s validator rejects 1 of 10 trajectory(ies)",
            (
                f"codex: {context.shown(session)}: 1 error(s), first: trajectory.agent: required "
                "field is missing"
            ),
        )
        assert _files(row) == [f"{_DOMAIN}/codex_conversion.py", f"{_DOMAIN}/codex_enrichment.py"]
        others = {check: status for check, status in _statuses(rows).items() if check != row.check}
        assert set(others.values()) == {Status.PASS}

    def test_a_fixture_the_v1_use_case_raises_on_is_drift_naming_the_session_and_the_use_case(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A session with no ATIF v1 trajectory is not one the validator passed."""
        context = _context(tmp_path)
        codex = next(entry for entry in context.session_sets if entry.agent is AgentSource.CODEX)
        first = codex.sessions[0]
        use_case = conversion_module.convert_codex_and_audit

        def raise_on_the_first(session: Path) -> Any:
            if session == first:
                message = "a record of a shape the v1 conversion never handled"
                raise KeyError(message)
            return use_case(session)

        monkeypatch.setattr(conversion_module, "convert_codex_and_audit", raise_on_the_first)
        rows = atif_rows(context, isolated=_Upstream())
        row = _checks(rows)["validate-output"]
        _assert_drift_names_a_real_file(row)
        assert row.evidence == (
            f"claude-code: harbor {_RECORDED}'s validator accepts all 7 trajectory(ies)",
            (
                "codex: the ATIF v1 use case raised on 1 of 10 session(s) the ATIF v2 conversion "
                "got through, so no trajectory of theirs was validated"
            ),
            (
                f"codex: {context.shown(first)}: the ATIF v1 use case raised KeyError: "
                "'a record of a shape the v1 conversion never handled'"
            ),
        )
        assert [(fix.file, fix.where) for fix in row.fix_here] == [
            (
                "packages/atif-converter/src/atif_converter/application/convert_codex.py",
                "convert_codex_and_audit",
            )
        ]

    def test_every_session_of_a_set_raising_is_drift_and_not_a_set_with_nothing_to_validate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def crash(_session: Path) -> None:
            message = "a record of a shape the v1 conversion never handled"
            raise KeyError(message)

        monkeypatch.setattr(conversion_module, "convert_and_audit", crash)
        rows = atif_rows(
            _context(tmp_path, agents=(AgentSource.CLAUDE_CODE,)), isolated=_Upstream()
        )
        row = _checks(rows)["validate-output"]
        assert row.status is Status.DRIFT
        assert row.evidence[0] == (
            "claude-code: the ATIF v1 use case raised on 7 of 7 session(s) the ATIF v2 "
            "conversion got through, so no trajectory of theirs was validated"
        )
        assert not any("the convert leg says why" in line for line in row.evidence)
        assert _files(row) == [
            "packages/atif-converter/src/atif_converter/application/convert_and_audit.py"
        ]

    def test_a_validator_that_raises_is_drift_and_a_missing_verdict_is_not_run(
        self, tmp_path: Path
    ) -> None:
        def raise_on_the_first(document: dict[str, Any]) -> None:
            document["validations"][0] = {
                "path": document["validations"][0]["path"],
                "valid": None,
                "errors": [],
                "raised": "TypeError: unexpected keyword",
            }

        def lose_the_last(document: dict[str, Any]) -> None:
            document["validations"].pop()

        raised = _checks(
            atif_rows(_context(tmp_path / "a"), isolated=_Upstream(edit=raise_on_the_first))
        )
        row = raised["validate-output"]
        assert row.status is Status.DRIFT
        assert "the validator raised TypeError: unexpected keyword" in row.evidence[1]
        assert _files(row)[0] == f"{_DOMAIN}/claude_code_conversion.py"
        lost = _checks(atif_rows(_context(tmp_path / "b"), isolated=_Upstream(edit=lose_the_last)))
        row = lost["validate-output"]
        assert row.status is Status.NOT_RUN
        assert "the probe returned no verdict" in row.evidence[-1]

    def test_a_release_whose_validator_the_probe_could_not_reach_is_not_run(
        self, tmp_path: Path
    ) -> None:
        def lose_the_validations(document: dict[str, Any]) -> None:
            del document["validations"]
            document["errors"]["validations"] = "AttributeError: TrajectoryValidator"

        rows = atif_rows(_context(tmp_path), isolated=_Upstream(edit=lose_the_validations))
        row = _checks(rows)["validate-output"]
        assert (row.status, row.source) == (Status.NOT_RUN, "fixtures")
        assert "AttributeError: TrajectoryValidator" in row.evidence[0]

    def test_over_a_developers_own_sessions_the_validators_message_is_withheld(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "sessions"
        shutil.copytree(CODEX_FIXTURES, root)
        options = make_options(
            tmp_path / "work",
            agents=(AgentSource.CODEX,),
            sources=("local",),
            legs=("atif",),
            codex_dir=root,
            newest=0,
        )
        outcomes = [source.collect(options) for source in selected_sources(options)]
        session_sets = tuple(outcome for outcome in outcomes if isinstance(outcome, SessionSet))
        context = LegContext(
            options=options,
            session_sets=session_sets,
            known_shapes=load_known_shapes(),
            pins=load_pins(REPO_ROOT),
        )
        session = _break_first_trajectory(context, AgentSource.CODEX)

        def raise_on_the_last(document: dict[str, Any]) -> None:
            document["validations"][-1] = {
                "path": document["validations"][-1]["path"],
                "valid": None,
                "errors": [],
                "raised": "TypeError: the value a session held",
            }

        rows = atif_rows(context, isolated=_Upstream(edit=raise_on_the_last))
        row = _checks(rows)["validate-output"]
        assert (row.status, row.source) == (Status.DRIFT, "local")
        assert f"codex: {context.shown(session)}: 1 error(s) {WITHHELD}" in row.evidence
        assert any(
            line.endswith(f"the validator raised TypeError {WITHHELD}") for line in row.evidence
        )
        said = "\n".join(row.evidence)
        assert "required field is missing" not in said
        assert "the value a session held" not in said

    def test_one_agent_alone_has_one_line(self, tmp_path: Path) -> None:
        context = _context(tmp_path, agents=(AgentSource.CLAUDE_CODE,))
        row = _checks(atif_rows(context, isolated=_Upstream()))["validate-output"]
        assert row.evidence == (
            f"claude-code: harbor {_RECORDED}'s validator accepts all 7 trajectory(ies)",
        )


class TestTheProbeAgainstTheLockedHarbor:
    """The real probe script, run by path against the harbor release the dev environment holds."""

    @staticmethod
    def _run_the_probe(
        script: Path, arguments: Sequence[str] = (), *, requirements: Sequence[str]
    ) -> IsolatedRun:
        assert list(requirements) == [f"harbor=={_RECORDED}"]
        command = (sys.executable, str(script), *arguments)
        completed = subprocess.run(  # noqa: S603 - this interpreter, a script in this repository
            command, capture_output=True, text=True, check=False
        )
        return IsolatedRun(command, completed.returncode, completed.stdout, completed.stderr)

    def test_every_row_passes_at_the_release_the_files_were_vendored_from(
        self, tmp_path: Path
    ) -> None:
        pytest.importorskip("harbor")
        probed = Leg(
            "atif",
            "the leg over the real probe",
            (Point.ATIF,),
            lambda context: atif_rows(context, isolated=self._run_the_probe),
            offline=False,
        )
        options = make_options(
            tmp_path,
            sources=("fixtures",),
            legs=("atif",),
            expected_versions={"harbor": _RECORDED},
        )
        report = run(options, legs=[probed])
        assert _statuses(report.results) == _ALL_PASS, [row.to_json() for row in report.results]
        assert report.exit_code == EXIT_PASS
        assert {row.version for row in report.results} == {_RECORDED}
        # The real release answered the question about major versions: the row names the two
        # it offers to write, and both are ones the converters stamp.
        spec = _checks(report.results)["spec-version"]
        assert spec.evidence[-1] == (
            f"harbor {_RECORDED} offers to write ATIF major version(s) `1`, `2`"
        )

    def test_the_real_validator_rejects_a_planted_invalid_trajectory(self, tmp_path: Path) -> None:
        pytest.importorskip("harbor")
        context = _context(tmp_path, harbor=_RECORDED)
        session = _break_first_trajectory(context, AgentSource.CLAUDE_CODE)
        rows = atif_rows(context, isolated=self._run_the_probe)
        row = _checks(rows)["validate-output"]
        assert row.status is Status.DRIFT
        assert (
            f"claude-code: {context.shown(session)}: 1 error(s), first: trajectory.agent: "
            "required field is missing"
        ) in row.evidence

    def test_the_probe_imports_the_standard_library_and_nothing_of_this_repository(self) -> None:
        tree = ast.parse((REPO_ROOT / PROBE_SCRIPT).read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add((node.module or "").split(".")[0])
        assert imported <= sys.stdlib_module_names, imported - sys.stdlib_module_names

    def test_the_probe_and_the_leg_agree_on_the_answers_layout(self) -> None:
        literals = assigned_literals(REPO_ROOT / PROBE_SCRIPT)
        assert literals["PROBE_VERSION"] == PROBE_VERSION
        assert literals["MODELS_MODULE"] == "harbor.models.trajectories"
        assert literals["VALIDATOR_MODULE"] == "harbor.utils.trajectory_validator"


class TestRegistration:
    def test_the_leg_is_a_network_leg_at_the_atif_point(self, tmp_path: Path) -> None:
        assert (LEG.name, LEG.points, LEG.offline) == ("atif", (Point.ATIF,), False)
        offline = selected_legs(make_options(tmp_path, offline=True))
        assert "atif" not in [leg.name for leg in offline]
        assert LEG in selected_legs(make_options(tmp_path))

    def test_an_answer_is_read_from_the_last_line_printed(self) -> None:
        document = _vendored_answer([], _RECORDED)
        answer = parse_answer("warning: something on import\n" + json.dumps(document) + "\n")
        assert not isinstance(answer, str)
        assert answer.harbor_version == _RECORDED
        assert answer.validations == {}
        assert answer.model_sources is not None
        assert "step.py" in answer.model_sources

# SPDX-License-Identifier: Apache-2.0

"""CONFORMING.md, the maintainer runbook, names every check the tool can report.

A maintainer reads a row's check name in a report and looks it up in the
runbook. A leg that gains a check, or renames one, without the runbook
following leaves that row with no instructions, so the table there is held
to the rows a run over the fixtures emits.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from conformance_helpers import REPO_ROOT, make_options

from atif_conformance.isolated import RETURNCODE_NOT_STARTED, IsolatedRun
from atif_conformance.legs import atif
from atif_conformance.model import Point
from atif_conformance.registry import leg_names, source_names
from atif_conformance.runner import run

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

RUNBOOK = REPO_ROOT / "CONFORMING.md"


def _no_environment(*_arguments: object, **_options: object) -> IsolatedRun:
    """Stands in for the isolated harbor environment: the ATIF leg then reports every row not-run."""
    return IsolatedRun(("uv",), RETURNCODE_NOT_STARTED, "", "uv is not installed")


def test_the_runbook_names_every_check_leg_point_and_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(atif, "run_isolated", _no_environment)
    report = run(make_options(tmp_path, sources=("fixtures",)))
    # Every leg reported its own checks: one that raised reports a single row saying so.
    raised = [row for row in report.results if any(" leg raised " in line for line in row.evidence)]
    assert raised == [], report.to_markdown()
    assert {row.point for row in report.results} == set(Point)
    checks = {row.check for row in report.results}
    runbook = RUNBOOK.read_text(encoding="utf-8")
    names = checks | set(leg_names()) | set(source_names()) | {point.value for point in Point}
    assert sorted(name for name in names if f"`{name}`" not in runbook) == []
    # The row a source that could not deliver gets, which no run over the fixtures produces.
    assert "`sessions`" in runbook

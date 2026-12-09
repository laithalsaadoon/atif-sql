# SPDX-License-Identifier: Apache-2.0

"""The engine leg, until it is built: it says so, and never reads as a pass.

Whoever builds the leg replaces this file with the leg's own tests.
"""

from __future__ import annotations

from pathlib import Path

from conformance_helpers import make_options

from atif_conformance.model import Point, Status
from atif_conformance.runner import run


def test_the_leg_reports_not_run_and_names_the_file_to_build(tmp_path: Path) -> None:
    report = run(make_options(tmp_path, sources=("fixtures",), legs=("engine",)))
    rows = [result for result in report.results if result.point is Point.ENGINE]
    assert [row.status for row in rows] == [Status.NOT_RUN]
    assert "not built yet" in rows[0].evidence[0]
    assert rows[0].fix_here[0].file == "conformance/atif_conformance/legs/engine.py"

# SPDX-License-Identifier: Apache-2.0

"""The live Claude Code source, until it is built: it says so, and never reads as a pass.

Whoever builds the source replaces this file with the source's own tests.
"""

from __future__ import annotations

from pathlib import Path

from conformance_helpers import make_options

from atif_conformance.model import NotRun
from atif_conformance.sources import live_claude


def test_the_source_reports_not_run_and_names_the_file_to_build(tmp_path: Path) -> None:
    outcome = live_claude.SOURCE.collect(make_options(tmp_path))
    assert isinstance(outcome, NotRun)
    assert "not built yet" in outcome.reason
    assert outcome.fix_here[0].file == "conformance/atif_conformance/sources/live_claude.py"
    assert not live_claude.SOURCE.offline

# SPDX-License-Identifier: Apache-2.0

"""Error text in evidence: quoted over synthetic sessions, withheld over a developer's own."""

from __future__ import annotations

import io
import types
from pathlib import Path

from conformance_helpers import CLAUDE_FIXTURES, copy_claude_fixtures, make_options
from loguru import logger

from atif_conformance.evidence import (
    WITHHELD,
    errors_withheld,
    quoted,
    raised,
    session_errors_withheld,
)
from atif_conformance.legs.convert import LEG as CONVERT
from atif_conformance.model import Leg, LegContext, Point, Result, Status
from atif_conformance.runner import run
from atif_converter.domain.agents import AgentSource

_SECRET = "a line of a private session"


def _error() -> ValueError:
    return ValueError(f'could not read "{_SECRET}"\nwith detail below')


def test_an_error_is_quoted_by_its_type_and_first_line() -> None:
    assert not errors_withheld()
    assert raised(_error()) == f'ValueError: could not read "{_SECRET}"'
    assert quoted(f"first line\n{_SECRET}") == "first line"


def test_while_withheld_only_the_type_is_said() -> None:
    with session_errors_withheld(active=True):
        assert errors_withheld()
        assert raised(_error()) == f"ValueError: {WITHHELD}"
        assert quoted(_SECRET) == WITHHELD
    assert not errors_withheld()
    assert "--quote-errors" in WITHHELD


def test_an_inactive_block_changes_nothing() -> None:
    with session_errors_withheld(active=False):
        assert not errors_withheld()
        assert _SECRET in raised(_error())


def _log(text: str) -> None:
    logger.error("failed on {}", text)


def _logging_as(module: str) -> types.FunctionType:
    """:func:`_log` as a function of ``module``: loguru silences by the caller's module name."""
    return types.FunctionType(_log.__code__, {"__name__": module, "logger": logger})


def test_the_shipped_packages_loggers_are_silent_while_withheld() -> None:
    # They log the message of the error they are about to raise.
    sink = io.StringIO()
    handler = logger.add(sink, level="DEBUG", format="{name}: {message}")
    duck = _logging_as("atif_duck.infrastructure.registry")
    tool = _logging_as("atif_conformance.scan")
    try:
        with session_errors_withheld(active=True):
            duck(_SECRET)
            tool("a file that could not be read")
        duck("something after the block")
    finally:
        logger.remove(handler)
    assert sink.getvalue().splitlines() == [
        "atif_conformance.scan: failed on a file that could not be read",
        "atif_duck.infrastructure.registry: failed on something after the block",
    ]


def test_a_converter_error_over_a_developers_session_keeps_its_message_out(
    tmp_path: Path,
) -> None:
    root = copy_claude_fixtures(tmp_path / "projects")
    broken = root / "-home-dev-example" / "00000000-0000-7000-8000-000000000009.jsonl"
    broken.write_bytes(b'{"type": "user", "message": {"role": "user", "content": "\xff\xfe"}}\n')
    options = {
        "agents": (AgentSource.CLAUDE_CODE,),
        "sources": ("local",),
        "legs": ("convert",),
        "claude_dir": root,
    }
    withheld = run(make_options(tmp_path / "a", **options))
    (row,) = [result for result in withheld.results if result.check == "convert"]
    assert row.status is Status.DRIFT
    assert row.evidence[1].endswith(WITHHELD)
    assert "000000000009.jsonl" in row.evidence[1]
    said = run(make_options(tmp_path / "b", quote_errors=True, **options))
    (row,) = [result for result in said.results if result.check == "convert"]
    assert WITHHELD not in row.evidence[1]


def test_the_fixtures_and_a_recording_are_synthetic_so_their_errors_are_quoted(
    tmp_path: Path,
) -> None:
    def withholds(context: LegContext) -> list[Result]:
        return [
            Result(
                Point.ENGINE,
                None,
                f"probe-{session_set.source}",
                Status.PASS,
                (str(context.withholds_errors(session_set)),),
            )
            for session_set in context.session_sets
        ]

    probe = Leg("probe", "who withholds", (Point.ENGINE,), withholds, offline=True)
    report = run(
        make_options(
            tmp_path,
            agents=(AgentSource.CLAUDE_CODE,),
            sources=("fixtures", "local"),
            legs=("probe",),
            claude_dir=CLAUDE_FIXTURES,
        ),
        legs=[probe],
    )
    assert {row.check: row.evidence for row in report.results} == {
        "probe-fixtures": ("False",),
        "probe-local": ("True",),
    }


def test_a_leg_that_raises_over_a_developers_sessions_says_only_the_type(tmp_path: Path) -> None:
    def explode(_context: LegContext) -> list[Result]:
        raise ValueError(_SECRET)

    leg = Leg(CONVERT.name, "explodes", (Point.CLAUDE_CODE,), explode, offline=True)
    options = {
        "agents": (AgentSource.CLAUDE_CODE,),
        "legs": (CONVERT.name,),
        "claude_dir": CLAUDE_FIXTURES,
    }
    local = run(make_options(tmp_path / "a", sources=("local",), **options), legs=[leg])
    assert local.results[0].evidence == (f"the convert leg raised ValueError {WITHHELD}",)
    fixtures = run(make_options(tmp_path / "b", sources=("fixtures",), **options), legs=[leg])
    assert fixtures.results[0].evidence == (f"the convert leg raised ValueError: {_SECRET}",)

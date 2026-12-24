# SPDX-License-Identifier: Apache-2.0

"""The engine leg, end to end: the fixtures pass, planted defects are drift, and it stays in scratch.

What must hold: the committed fixtures and the reference trajectories go
through a corpus, a lake and the whole query surface with every row passing;
each kind of break the leg exists for (a session that does not land, a lake
that does not load or differs, a view that does not bind, an example that
fails, a row the lake lost) is a drift row that names where to fix it; a
check that could not look is ``not-run``; and nothing is written outside the
run's working directory.
"""

from __future__ import annotations

import dataclasses
import json
import os
import tempfile
import time
import typing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, override

import duckdb
import pytest
from conformance_engine_helpers import (
    REFERENCE_CHECKS,
    SESSION_CHECKS,
    by_check,
    delete_lake_rows,
    ensure_ducklake,
    run_engine,
    without_reference,
)
from conformance_helpers import (
    CLAUDE_SESSION,
    REPO_ROOT,
    copy_claude_fixtures,
    make_options,
    write_records,
)

from atif_cli.converter_adapter import RealConverter
from atif_conformance.engine import corpus as corpus_module, lake as lake_module, surface
from atif_conformance.legs import engine as engine_leg
from atif_conformance.model import Point, Status
from atif_conformance.registry import LEGS
from atif_conformance.report import EXIT_DRIFT, EXIT_NOT_RUN, EXIT_PASS, Report
from atif_conformance.runner import run
from atif_converter.application import v2_conversion
from atif_converter.domain.agents import AgentSource
from atif_converter.domain.atif import Trajectory
from atif_converter.domain.v2 import SCHEMA_VERSION
from atif_duck.domain.examples import ARG_EXEMPLARS, ExampleQuery
from atif_duck.infrastructure import authorship
from atif_duck.infrastructure.lake import LakeMismatch, VerifyReport
from atif_duck.infrastructure.text_index import TextMismatch

_DUCK = "packages/atif-duck/src/atif_duck"
_CODEX_SESSION_ID = "00000000-0000-7000-8000-000000000003"
_CODEX_SESSION_FILE = (
    "conformance/fixtures/codex/sessions/2026/01/01/"
    f"rollout-2026-01-01T00-00-01-{_CODEX_SESSION_ID}.jsonl"
)


@pytest.fixture(scope="module", autouse=True)
def ducklake_extension() -> None:
    ensure_ducklake()


def _tree(root: Path) -> list[tuple[str, int, int]]:
    """Every file under ``root`` with its size and modification time."""
    return sorted(
        (str(path.relative_to(root)), path.stat().st_size, path.stat().st_mtime_ns)
        for path in root.rglob("*")
        if path.is_file()
    )


def _not_installed(_connection: duckdb.DuckDBPyConnection) -> bool:
    return False


def _statuses(report: Report, source: str | None = "fixtures") -> dict[str, Status]:
    return {check: row.status for check, row in by_check(report, source).items()}


# ---------------------------------------------------------------------------
# The clean tree: one run of the whole leg, offline, with HOME somewhere empty
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CleanRun:
    report: Report
    home: Path
    workdir: Path
    seconds: float
    fixtures_before: list[tuple[str, int, int]]


@pytest.fixture(scope="module")
def clean_run(tmp_path_factory: pytest.TempPathFactory) -> CleanRun:
    """Both agents' fixtures and the reference trajectories, with ``HOME`` pointed elsewhere.

    The one thing the engine reads under the home directory is DuckDB's
    extension cache, so the stand-in home holds a link to it and nothing else.
    """
    home = tmp_path_factory.mktemp("home")
    workdir = tmp_path_factory.mktemp("clean-run")
    (home / ".duckdb").symlink_to(Path.home() / ".duckdb")
    fixtures_before = _tree(REPO_ROOT / "conformance" / "fixtures")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("HOME", str(home))
        for name in [name for name in os.environ if name.startswith("ATIF_SQL_")]:
            patch.delenv(name)
        started = time.perf_counter()
        report = run_engine(workdir, agents=tuple(AgentSource))
        seconds = time.perf_counter() - started
    return CleanRun(report, home, workdir, seconds, fixtures_before)


class TestCleanTree:
    def test_every_row_passes_and_the_run_exits_zero(self, clean_run: CleanRun) -> None:
        rows = [(row.check, row.source, row.status) for row in clean_run.report.results]
        assert rows == [
            *((check, "fixtures", Status.PASS) for check in SESSION_CHECKS),
            *((check, None, Status.PASS) for check in REFERENCE_CHECKS),
        ]
        assert {row.point for row in clean_run.report.results} == {Point.ENGINE}
        assert clean_run.report.exit_code == EXIT_PASS

    def test_a_session_row_holds_each_agents_part(self, clean_run: CleanRun) -> None:
        for row in by_check(clean_run.report).values():
            labels = {line.split(":", 1)[0] for line in row.evidence}
            assert labels == {"claude-code", "codex"}, row

    def test_the_version_is_the_schema_version_of_what_was_loaded(
        self, clean_run: CleanRun
    ) -> None:
        accepted = typing.get_args(Trajectory.model_fields["schema_version"].annotation)
        for row in by_check(clean_run.report).values():
            # A session's stored document is the ATIF v2 one the emitters stamp.
            assert row.version == SCHEMA_VERSION
            assert row.version not in accepted
        for row in by_check(clean_run.report, None).values():
            # The reference implementation writes the newest version its models accept.
            assert row.version == accepted[-1]

    def test_the_sidecar_of_a_subagent_reaches_the_corpus(self, clean_run: CleanRun) -> None:
        # The Claude Code fixture has a subagent with a `.meta.json` sidecar; the stored
        # document equals the converter's only when the side directory was linked whole.
        materialize = by_check(clean_run.report)["materialize"]
        assert (
            "claude-code: 8 of 8 session(s) are in a temporary corpus, each stored document "
            "equal to the converter's output"
        ) in materialize.evidence

    def test_nothing_is_created_under_the_home_directory(self, clean_run: CleanRun) -> None:
        assert sorted(path.name for path in clean_run.home.iterdir()) == [".duckdb"]

    def test_every_corpus_and_lake_is_under_the_scratch_directory(
        self, clean_run: CleanRun
    ) -> None:
        engine = clean_run.workdir / "engine"
        for directory in ("fixtures/claude-code", "fixtures/codex", "reference/00"):
            assert (engine / directory / "lake" / "catalog.duckdb").is_file()
        assert (engine / "fixtures" / "codex" / "codex" / "sessions").is_dir()
        # The lake writers' spill directories were made under scratch and removed again.
        assert list((engine / "tmp").iterdir()) == []
        assert not Path(tempfile.gettempdir()).is_relative_to(clean_run.workdir)

    def test_the_sessions_are_linked_never_copied_and_the_fixtures_are_untouched(
        self, clean_run: CleanRun
    ) -> None:
        source = clean_run.workdir / "engine" / "fixtures" / "claude-code" / "source"
        linked = source / CLAUDE_SESSION
        assert linked.is_symlink()
        assert linked.with_suffix("").is_symlink()
        # Under the built source root there are directories and links, and no file of its own.
        assert [
            path for path in source.rglob("*") if path.is_file() and not path.is_symlink()
        ] == []
        assert _tree(REPO_ROOT / "conformance" / "fixtures") == clean_run.fixtures_before

    def test_the_leg_runs_in_well_under_a_minute(self, clean_run: CleanRun) -> None:
        assert clean_run.seconds < 60

    def test_the_offline_run_of_every_leg_exits_zero(self, tmp_path: Path) -> None:
        # What a pull request runs (`mise run conformance:offline`): no row is left not-run.
        report = run(make_options(tmp_path, offline=True))
        assert report.legs == ("shapes", "convert", "oracle", "engine")
        assert {row.status for row in report.results} == {Status.PASS}
        assert report.exit_code == EXIT_PASS

    def test_the_leg_is_registered_as_an_offline_leg_of_the_engine_point(self) -> None:
        leg = next(leg for leg in LEGS if leg.name == "engine")
        assert leg is engine_leg.LEG
        assert leg.offline is True
        assert leg.points == (Point.ENGINE,)


# ---------------------------------------------------------------------------
# Planted defects, each a drift row that names where to fix it
# ---------------------------------------------------------------------------


class TestViewsBind:
    def test_a_view_whose_ddl_names_a_missing_column_is_drift_naming_the_view(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def broken(connection: duckdb.DuckDBPyConnection, *_rules: object) -> None:
            connection.execute(
                "CREATE OR REPLACE VIEW user_steps AS SELECT no_such_column FROM steps"
            )

        monkeypatch.setattr(authorship, "register_authorship", broken)
        without_reference(monkeypatch)
        report = run_engine(tmp_path)
        rows = by_check(report)
        assert _statuses(report) == {
            "materialize": Status.PASS,
            "lake": Status.PASS,
            "views-bind": Status.DRIFT,
            "examples": Status.NOT_RUN,
            "invariants": Status.NOT_RUN,
        }
        (line,) = rows["views-bind"].evidence
        assert line.startswith("codex: the registration stopped at creating `user_steps`: ")
        assert "no_such_column" in line
        fix = rows["views-bind"].fix_here[0]
        assert fix.file == f"{_DUCK}/infrastructure/authorship.py"
        assert fix.where == "register_authorship"
        assert "see `views-bind`" in rows["examples"].evidence[0]
        assert report.exit_code == EXIT_DRIFT

    def test_a_view_that_lost_a_column_the_catalog_declares_is_drift_naming_both(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = authorship.register_authorship

        def narrowed(connection: duckdb.DuckDBPyConnection, *_rules: object) -> None:
            real(connection)
            connection.execute(
                "CREATE OR REPLACE VIEW session_outcomes AS SELECT session_id FROM sessions"
            )

        monkeypatch.setattr(authorship, "register_authorship", narrowed)
        without_reference(monkeypatch)
        row = by_check(run_engine(tmp_path))["views-bind"]
        assert row.status is Status.DRIFT
        (line,) = row.evidence
        assert line.startswith("codex: view `session_outcomes`: the catalog lists column `")
        assert [fix.where for fix in row.fix_here] == ["register_authorship", "VIEW_SCHEMA"]

    def test_a_view_the_facts_are_read_from_that_stops_answering_leaves_them_not_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = authorship.register_authorship

        def narrowed(connection: duckdb.DuckDBPyConnection, *_rules: object) -> None:
            real(connection)
            connection.execute("CREATE OR REPLACE VIEW sessions AS SELECT session_id FROM steps")

        monkeypatch.setattr(authorship, "register_authorship", narrowed)
        without_reference(monkeypatch)
        rows = by_check(run_engine(tmp_path))
        assert rows["views-bind"].status is Status.DRIFT
        assert any("view `sessions`: " in line for line in rows["views-bind"].evidence)
        assert rows["invariants"].status is Status.NOT_RUN
        assert (
            rows["invariants"]
            .evidence[0]
            .startswith("codex: the views the facts are read from do not answer: BinderException")
        )


class TestExamples:
    def test_an_example_that_fails_is_drift_naming_the_object(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        broken = ExampleQuery(
            name="tool_rank",
            sql="SELECT * FROM tool_rank(30, 'one argument too many')",
            description="",
            requires="core",
            category="table-macro",
        )

        def examples() -> tuple[ExampleQuery, ...]:
            return (broken,)

        monkeypatch.setattr(surface, "build_examples", examples)
        without_reference(monkeypatch)
        report = run_engine(tmp_path)
        assert _statuses(report)["invariants"] is Status.PASS
        row = by_check(report)["examples"]
        assert row.status is Status.DRIFT
        assert row.evidence[0].startswith("codex: the example of `tool_rank` fails: ")
        assert [(fix.file, fix.where) for fix in row.fix_here] == [
            (f"{_DUCK}/infrastructure/registry.py", "register_macros"),
            (f"{_DUCK}/domain/examples.py", "ARG_EXEMPLARS"),
        ]

    def test_an_example_that_fails_only_when_its_rows_are_read_is_reported(self) -> None:
        # DuckDB hands back a result before it has computed every row, so a projection that
        # fails on a late row passes `execute` and fails on the fetch.
        lazily_failing = ExampleQuery(
            name="late_failure",
            sql=(
                "SELECT CAST(CASE WHEN i < 100000 THEN '1' ELSE 'not a number' END AS INTEGER) "
                "FROM range(200000) t(i)"
            ),
            description="",
            requires="core",
            category="view",
        )
        connection = duckdb.connect()
        try:
            assert connection.execute(lazily_failing.sql).description
            outcome = surface.run_examples(connection, [lazily_failing])
        finally:
            connection.close()
        assert outcome.ran == 1
        ((name, message),) = outcome.failures
        assert name == "late_failure"
        assert message.startswith("the example of `late_failure` fails: Conversion Error")

    def test_an_example_that_returns_no_row_is_named(self) -> None:
        def example(name: str, sql: str) -> ExampleQuery:
            return ExampleQuery(
                name=name, sql=sql, description="", requires="core", category="view"
            )

        connection = duckdb.connect()
        try:
            outcome = surface.run_examples(
                connection,
                [example("holds_rows", "SELECT 1"), example("holds_none", "SELECT 1 WHERE false")],
            )
        finally:
            connection.close()
        assert (outcome.ran, outcome.failures, outcome.empty) == (2, (), ("holds_none",))

    def test_the_row_says_how_many_examples_returned_rows_and_names_the_empty_ones(
        self, clean_run: CleanRun
    ) -> None:
        row = by_check(clean_run.report)["examples"]
        assert row.status is Status.PASS
        by_agent = {line.partition(": ")[0]: line for line in row.evidence}
        # The Claude Code fixtures call every tool a view reads; what is left empty are the
        # embeddings no temporary corpus has and the examples that look back from today.
        assert (
            "returned rows; 7 returned none, so they say nothing about these sessions"
            in (by_agent["claude-code"])
        )
        for name in ("message_embeddings", "semantic_search", "tool_rank", "find_text"):
            assert f"`{name}`" in by_agent["claude-code"]
        # Every document the converter writes ends in a top-level extension record, the loss
        # report, so that spine view holds rows for either agent.
        assert "`atif_extensions`" not in "\n".join(row.evidence)
        for name in ("todo_events", "task_creations", "skill_invocations"):
            assert f"`{name}`" not in by_agent["claude-code"]
            # A Codex rollout holds none of those tool calls, and the row says so.
            assert f"`{name}`" in by_agent["codex"]
        # Both agents' fixtures hold a picture: one Codex rollout keeps a stand-in for an
        # image stored outside it, which is an image to the view.
        assert "`images`" not in by_agent["claude-code"]
        assert "`images`" not in by_agent["codex"]

    def test_an_example_left_out_for_looking_back_from_today_does_look_back(self) -> None:
        examples = {
            example.name: example
            for example in surface.core_examples()
            if example.requires == "core"
        }
        assert set(examples) - surface.fixture_populated() == {
            "find_text",
            "find_text_to_transcript",
            "skill_rank",
            "skill_source_mix",
            "tool_rank",
        }
        # Three are macros that take a number of days. The keyword search example passes
        # its window in the statement and the hop repeats that call: an example without
        # the window would have to return rows over the fixtures like any other.
        window = ARG_EXEMPLARS["since_ts"]
        assert window.startswith("ago(")
        for name in ("find_text", "find_text_to_transcript"):
            assert window in examples[name].sql

    def test_over_the_claude_code_fixtures_an_example_with_no_row_is_not_a_pass(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # `tool_rank` looks back from today and the fixtures are dated, so it returns nothing:
        # here it stands for a view that stopped reading what a fixture session holds.
        assert "tool_rank" not in surface.fixture_populated()
        assert {"todo_events", "task_updates", "skill_usage", "images", "subagents"} <= (
            surface.fixture_populated()
        )

        def populated() -> frozenset[str]:
            return frozenset({"tool_rank", "todo_events"})

        monkeypatch.setattr(engine_leg, "fixture_populated", populated)
        without_reference(monkeypatch)
        report = run_engine(tmp_path, agents=(AgentSource.CLAUDE_CODE, AgentSource.CODEX))
        row = by_check(report)["examples"]
        assert row.status is Status.NOT_RUN, row.evidence
        assert row.evidence[0].startswith(
            "claude-code: 1 example(s) returned no row over sessions that hold what they read: "
            "`tool_rank`."
        )
        assert "conformance/fixtures/claude-code/projects" in row.evidence[0]
        # The Codex fixtures are held to nothing of the kind: its part passed.
        assert "codex: passed" in row.evidence
        assert report.exit_code == EXIT_NOT_RUN


class TestInvariants:
    @pytest.mark.parametrize(
        ("table", "where", "fact", "symbol"),
        [
            (
                "steps",
                "session_id = ? AND step_id = 1",
                "steps: 5 in the trajectory, 4",
                "STEP_COLUMNS",
            ),
            # A tool call and its result are one row of the spine's `actions`.
            ("actions", "session_id = ?", "tool calls: ", "TOOL_CALL_COLUMNS"),
            ("actions", "session_id = ?", "tool results: ", "TOOL_RESULT_COLUMNS"),
            # The `sessions` view reads a session's row from its root trajectory.
            ("trajectories", "session_id = ?", "the `sessions` view has no row", "register_views"),
        ],
    )
    def test_a_row_dropped_from_the_lake_is_drift_naming_the_session_and_the_mapping(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        table: str,
        where: str,
        fact: str,
        symbol: str,
    ) -> None:
        real = engine_leg.load_lake

        def load_then_lose_rows(*arguments: Any, **options: Any) -> Any:
            load = real(*arguments, **options)
            delete_lake_rows(load.layout, table, where, [_CODEX_SESSION_ID])
            return load

        monkeypatch.setattr(engine_leg, "load_lake", load_then_lose_rows)
        without_reference(monkeypatch)
        report = run_engine(tmp_path)
        # The verifier ran before the rows went missing, so only the invariants see it.
        assert _statuses(report)["lake"] is Status.PASS
        row = by_check(report)["invariants"]
        assert row.status is Status.DRIFT
        assert any(
            line.startswith(f"codex: {_CODEX_SESSION_FILE}: ") and fact in line
            for line in row.evidence
        ), row.evidence
        assert symbol in [fix.where for fix in row.fix_here]
        assert all(fix.file.startswith(f"{_DUCK}/") for fix in row.fix_here)

    @pytest.mark.parametrize(
        ("view", "column", "expression", "fact", "symbol"),
        [
            ("steps", "message", "CAST(NULL AS VARCHAR)", "steps with a message: ", "STEP_COLUMNS"),
            ("steps", "message", "reverse(message)", "message digest: ", "STEP_COLUMNS"),
            (
                "tool_calls",
                "tool_name",
                "CAST(NULL AS VARCHAR)",
                "tool calls with a name: ",
                "TOOL_CALL_COLUMNS",
            ),
            (
                "tool_results",
                "content",
                "CAST(NULL AS JSON)",
                "tool results with content: ",
                "TOOL_RESULT_COLUMNS",
            ),
        ],
    )
    def test_a_column_that_loses_or_misreads_its_value_is_drift_naming_the_mapping(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        view: str,
        column: str,
        expression: str,
        fact: str,
        symbol: str,
    ) -> None:
        # Every row is there and every count of rows agrees: only the value is gone or wrong.
        real = engine_leg.open_surface

        def open_then_shadow(*arguments: Any, **options: Any) -> Any:
            connection = real(*arguments, **options)
            connection.execute(f"ALTER VIEW {view} RENAME TO {view}_as_registered")
            connection.execute(
                f"CREATE VIEW {view} AS "
                f"SELECT * REPLACE ({expression} AS {column}) FROM {view}_as_registered"
            )
            return connection

        monkeypatch.setattr(engine_leg, "open_surface", open_then_shadow)
        without_reference(monkeypatch)
        report = run_engine(tmp_path)
        assert _statuses(report)["lake"] is Status.PASS
        row = by_check(report)["invariants"]
        assert row.status is Status.DRIFT, row.evidence
        assert any(fact in line for line in row.evidence), row.evidence
        assert symbol in [fix.where for fix in row.fix_here]
        assert report.exit_code == EXIT_DRIFT

    def test_an_action_id_two_trajectories_share_names_two_calls_on_both_sides(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The views name a call by an id of its own across the session, and so does the
        # tool's reading of the document: an action id two trajectories hold is qualified by
        # its trajectory on both sides, and the call id digests agree.
        consolidate = v2_conversion.consolidate_events
        shared = "toolu_01"

        def shares_an_id(events_document: bytes, *, create_time: str | None = None) -> Any:
            """Consolidates, then gives the subagent's answer a call under an id the root has."""
            records, noted = consolidate(events_document, create_time=create_time)
            for record in records:
                if record["type"] != "step" or not record["trajectory_id"].endswith("#sub-a1"):
                    continue
                step = record["step"]
                if step["source"] == "agent":
                    step["content"].append({"type": "action", "action_id": shared})
                    step["actions"] = [
                        {
                            "action_id": shared,
                            "type": "tool",
                            "name": "Bash",
                            "arguments": {"command": "pwd"},
                            "errored": False,
                            "output": [{"type": "text", "text": "a made-up directory"}],
                        }
                    ]
            return records, noted

        monkeypatch.setattr(v2_conversion, "consolidate_events", shares_an_id)
        without_reference(monkeypatch)
        report = run_engine(tmp_path, agents=(AgentSource.CLAUDE_CODE,))
        assert _statuses(report) == dict.fromkeys(SESSION_CHECKS, Status.PASS), [
            row.evidence for row in by_check(report).values()
        ]
        converted = tmp_path / "converted" / "fixtures" / "claude-code" / "0000" / "trajectory.json"
        steps = json.loads(converted.read_text(encoding="utf-8"))["steps"]
        ids = [call["tool_call_id"] for step in steps for call in step.get("tool_calls", [])]
        session_id = Path(CLAUDE_SESSION).stem
        assert [call_id for call_id in ids if call_id.endswith(shared)] == [
            f"{session_id}:{shared}",
            f"{session_id}#sub-a1:{shared}",
        ]


class TestLake:
    def test_a_load_that_raises_is_drift_and_the_later_checks_do_not_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def refuse(*_arguments: Any, **_options: Any) -> None:
            message = 'Conversion Error: Failed to cast value to numerical: "many"'
            raise duckdb.ConversionException(message)

        monkeypatch.setattr(lake_module, "rebuild_lake", refuse)
        without_reference(monkeypatch)
        report = run_engine(tmp_path)
        assert _statuses(report) == {
            "materialize": Status.PASS,
            "lake": Status.DRIFT,
            "views-bind": Status.NOT_RUN,
            "examples": Status.NOT_RUN,
            "invariants": Status.NOT_RUN,
        }
        row = by_check(report)["lake"]
        assert row.evidence == (
            (
                "codex: the lake did not load: ConversionException: Conversion Error: Failed to "
                'cast value to numerical: "many"'
            ),
        )
        assert [(fix.file, fix.where) for fix in row.fix_here] == [
            (f"{_DUCK}/infrastructure/atif_documents.py", "records_from_bytes"),
            (f"{_DUCK}/domain/spine_rows.py", "build_rows"),
            (f"{_DUCK}/domain/lake.py", "LAKE_TABLES"),
        ]
        assert by_check(report)["invariants"].evidence[0].startswith("codex: no lake to read: ")

    def test_a_difference_lake_verify_finds_is_drift_naming_the_table_and_the_session(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        differing = VerifyReport(
            stale=(),
            corpora=(("codex", 2),),
            mismatches=(
                LakeMismatch("codex", "tool_results", _CODEX_SESSION_ID, 3, 2),
                LakeMismatch("codex", "steps", _CODEX_SESSION_ID, 5, 5),
            ),
        )

        def verify(*_arguments: Any, **_options: Any) -> VerifyReport:
            return differing

        monkeypatch.setattr(lake_module, "verify_lake", verify)
        without_reference(monkeypatch)
        report = run_engine(tmp_path)
        row = by_check(report)["lake"]
        assert row.status is Status.DRIFT
        assert row.evidence[:2] == (
            (
                f"codex: after the rebuild: `tool_results` of session {_CODEX_SESSION_ID} holds 2 "
                "row(s) in the lake and 3 in the artifacts"
            ),
            (
                f"codex: after the rebuild: `steps` of session {_CODEX_SESSION_ID} holds the same 5 "
                "row(s) in the lake and the artifacts, with other values"
            ),
        )
        # A lake that differs can still be read, so the later checks look.
        assert _statuses(report)["invariants"] is Status.PASS

    def test_a_difference_only_the_sinks_replace_leaves_is_drift_too(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A real lake is written both ways. The rebuild is verified clean here, and the
        # verifier then finds a difference after the materialize sink replaced the rows.
        clean = VerifyReport(stale=(), corpora=(("codex", 2),), mismatches=())
        differing = VerifyReport(
            stale=(),
            corpora=(("codex", 2),),
            mismatches=(LakeMismatch("codex", "tool_calls", _CODEX_SESSION_ID, 3, 1),),
        )
        reports = iter((clean, differing))

        def verify(*_arguments: Any, **_options: Any) -> VerifyReport:
            return next(reports)

        monkeypatch.setattr(lake_module, "verify_lake", verify)
        without_reference(monkeypatch)
        report = run_engine(tmp_path)
        row = by_check(report)["lake"]
        assert row.status is Status.DRIFT
        (line,) = row.evidence
        assert line == (
            f"codex: after the sink's replace: `tool_calls` of session {_CODEX_SESSION_ID} "
            "holds 1 row(s) in the lake and 3 in the artifacts"
        )
        assert report.exit_code == EXIT_DRIFT

    def test_an_offline_run_without_the_extension_downloads_nothing_and_says_not_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def never(*_arguments: Any) -> None:
            pytest.fail("an offline run tried to install the ducklake extension")

        monkeypatch.setattr(lake_module, "ducklake_extension_installed", _not_installed)
        monkeypatch.setattr(lake_module, "install_ducklake_extension", never)
        report = run_engine(tmp_path)
        assert _statuses(report) == {
            "materialize": Status.PASS,
            "lake": Status.NOT_RUN,
            "views-bind": Status.NOT_RUN,
            "examples": Status.NOT_RUN,
            "invariants": Status.NOT_RUN,
        }
        assert "ducklake extension is not installed" in by_check(report)["lake"].evidence[0]
        assert _statuses(report, None) == dict.fromkeys(REFERENCE_CHECKS, Status.NOT_RUN)
        assert report.exit_code == EXIT_NOT_RUN

    def test_an_offline_run_without_lance_loads_the_lake_and_leaves_the_text_examples_out(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def never() -> str | None:
            pytest.fail("an offline run tried to install the lance extension")

        monkeypatch.setattr(lake_module, "lance_extension_installed", _not_installed)
        monkeypatch.setattr(lake_module, "install_lance_for_text_index", never)
        without_reference(monkeypatch)
        report = run_engine(tmp_path)
        assert set(_statuses(report).values()) == {Status.PASS}
        lake_row = by_check(report)["lake"]
        assert any("no text index was built" in line for line in lake_row.evidence)
        assert any("lance extension is not installed" in line for line in lake_row.evidence)
        examples = " ".join(by_check(report)["examples"].evidence)
        assert "3 example(s) read the text index and were not run" in examples
        for name in ("`search_text`", "`hybrid_search`", "`search_text_to_transcript`"):
            assert name in examples.partition("were not run")[2]
        # The macro is still on the connection, where it refuses by name.
        assert "macro(s) are registered" in " ".join(by_check(report)["views-bind"].evidence)

    def test_the_text_index_is_held_to_the_lake_after_each_writer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        without_reference(monkeypatch)
        clean = by_check(run_engine(tmp_path / "clean"))["lake"]
        assert clean.status is Status.PASS
        assert any("kept the text index" in line for line in clean.evidence)

        real = lake_module.verify_text_index

        def one_passage_short(*arguments: Any, **options: Any) -> Any:
            return dataclasses.replace(
                real(*arguments, **options),
                mismatches=(
                    TextMismatch(
                        corpus="codex",
                        session_id=_CODEX_SESSION_ID,
                        lake_passages=3,
                        stored_passages=2,
                    ),
                ),
            )

        monkeypatch.setattr(lake_module, "verify_text_index", one_passage_short)
        planted = by_check(run_engine(tmp_path / "planted"))["lake"]
        assert planted.status is Status.DRIFT
        assert any(
            "the text index holds 2 passage(s)" in line and "make 3" in line
            for line in planted.evidence
        )

    def test_a_run_with_the_network_installs_the_extension_and_says_when_it_cannot(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def unreachable() -> None:
            message = "IO Error: could not reach the extension repository"
            raise duckdb.IOException(message)

        monkeypatch.setattr(lake_module, "ducklake_extension_installed", _not_installed)
        monkeypatch.setattr(lake_module, "install_ducklake_extension", unreachable)
        without_reference(monkeypatch)
        row = by_check(run_engine(tmp_path, offline=False))["lake"]
        assert row.status is Status.NOT_RUN
        assert "could not be installed: IOException" in row.evidence[0]


class TestMaterialize:
    def test_a_session_the_pass_fails_on_is_drift_and_the_rest_still_loads(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class FailsOnOne(RealConverter):
            @override
            def convert(self, session_jsonl: Path, *, archive_dir: Path | None = None) -> Any:
                if _CODEX_SESSION_ID in session_jsonl.name:
                    message = "the adapter refused this session"
                    raise RuntimeError(message)
                return super().convert(session_jsonl, archive_dir=archive_dir)

        monkeypatch.setattr(corpus_module, "RealConverter", FailsOnOne)
        without_reference(monkeypatch)
        report = run_engine(tmp_path)
        row = by_check(report)["materialize"]
        assert row.status is Status.DRIFT
        (line,) = row.evidence
        assert line.startswith(
            f"codex: {_CODEX_SESSION_FILE} is not in the corpus: the pass failed"
        )
        assert "the adapter refused this session" in line
        assert row.fix_here[0].file == "packages/atif-cli/src/atif_cli/converter_adapter.py"
        assert _statuses(report)["invariants"] is Status.PASS
        assert by_check(report)["invariants"].evidence[0].startswith("codex: 9 session(s): ")

    def test_a_stored_document_that_is_not_the_converters_is_drift_naming_what_differs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Rewrites(RealConverter):
            """Changes a member no check reads: the id of the events the last step was made from."""

            @override
            def convert(self, session_jsonl: Path, *, archive_dir: Path | None = None) -> Any:
                output = super().convert(session_jsonl, archive_dir=archive_dir)
                records = [json.loads(line) for line in output.trajectory_document.splitlines()]
                last_step = [record for record in records if record["type"] == "step"][-1]
                last_step["step"]["event_ids"] = ["changed-on-the-way-into-the-corpus"]
                document = "".join(json.dumps(record) + "\n" for record in records)
                return dataclasses.replace(output, trajectory_document=document.encode())

        monkeypatch.setattr(corpus_module, "RealConverter", Rewrites)
        without_reference(monkeypatch)
        report = run_engine(tmp_path)
        row = by_check(report)["materialize"]
        assert row.status is Status.DRIFT
        assert len(row.evidence) == 10
        # The rollout's document has a meta, a session and a trajectory record, then five steps.
        assert row.evidence[0] == (
            f"codex: {_CODEX_SESSION_FILE}: the stored document is not the converter's "
            "output; they differ in record 8 (`step`) under `step.event_ids`"
        )
        assert "changed-on-the-way-into-the-corpus" not in "\n".join(row.evidence)
        # The flat reading of both documents is the same, so the facts still agree: only a
        # comparison of the documents themselves sees the change.
        assert _statuses(report)["invariants"] is Status.PASS

    def test_a_set_where_nothing_converts_is_not_run_on_every_check(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sessions = tmp_path / "projects"
        write_records(
            sessions / "-home-dev-example" / "00000000-0000-7000-8000-000000000009.jsonl",
            [{"type": "summary", "summary": "nothing to convert", "leafUuid": "u-1"}],
        )
        without_reference(monkeypatch)
        report = run_engine(
            tmp_path / "work",
            sources=("local",),
            agents=(AgentSource.CLAUDE_CODE,),
            claude_dir=sessions,
            offline=False,
        )
        assert _statuses(report, "local") == dict.fromkeys(SESSION_CHECKS, Status.NOT_RUN)
        assert by_check(report, "local")["materialize"].evidence == (
            "claude-code: none of the set's 1 session(s) converted, so there is nothing to load",
        )

    def test_a_selection_out_of_a_larger_directory_loads_only_what_was_selected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sessions = copy_claude_fixtures(tmp_path / "projects")
        # Every session but the second is made older than it, so the newest one is known.
        kept = "00000000-0000-7000-8000-000000000002"
        for session in sessions.glob("*/*.jsonl"):
            if session.stem != kept:
                os.utime(session, (1_600_000_000, 1_600_000_000))
        before = _tree(sessions)
        without_reference(monkeypatch)
        work = tmp_path / "work"
        report = run_engine(
            work,
            sources=("local",),
            agents=(AgentSource.CLAUDE_CODE,),
            claude_dir=sessions,
            offline=False,
            newest=1,
        )
        assert _statuses(report, "local") == dict.fromkeys(SESSION_CHECKS, Status.PASS)
        stored = work / "engine" / "local" / "claude-code" / "claude-code" / "sessions"
        assert [path.name for path in stored.iterdir()] == [kept]
        # The developer's directory is read in place: nothing in it was written or removed.
        assert _tree(sessions) == before

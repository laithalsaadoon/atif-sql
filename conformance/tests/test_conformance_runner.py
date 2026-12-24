# SPDX-License-Identifier: Apache-2.0

"""The runner with the shapes and convert legs, end to end over the fixtures and planted drift.

What must hold: the committed fixtures conform; a shape the allowlist does
not list is a drift row that names the allowlist section and the converter
symbol to edit; and nothing that did not look reads as a pass, whether a
source could not deliver, a source or a leg raised, or a file could not be
read.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from conformance_helpers import (
    CLAUDE_SESSION,
    CODEX_ROLLOUT,
    append_record,
    copy_claude_fixtures,
    copy_codex_fixtures,
    make_options,
    read_records,
    write_records,
)

from atif_conformance.allowlist import load_known_shapes
from atif_conformance.model import (
    FixHere,
    Leg,
    LegContext,
    NotRun,
    Options,
    Point,
    Result,
    SessionSet,
    Source,
    Status,
)
from atif_conformance.report import EXIT_DRIFT, EXIT_NOT_RUN, EXIT_PASS, Report
from atif_conformance.runner import run, selected_legs, selected_sources
from atif_converter.application import v2_conversion
from atif_converter.domain.agents import AgentSource

#: The CLI version each agent's fixtures are stamped with: the allowlist's ``verified_through``.
_VERIFIED = {agent: load_known_shapes().for_agent(agent).verified_through for agent in AgentSource}

#: The two legs that read session files and their conversions, and need no lake.
_SESSION_LEGS = ("shapes", "convert")
_ALLOWLIST = "conformance/known_shapes.json"
_DOMAIN = "packages/atif-converter/src/atif_converter/domain"


def _rows(report: Report, check: str, point: Point | None = None) -> list[Result]:
    return [
        result
        for result in report.results
        if result.check == check and (point is None or result.point is point)
    ]


def _one(report: Report, check: str, point: Point) -> Result:
    rows = _rows(report, check, point)
    assert len(rows) == 1, [result.to_json() for result in report.results]
    return rows[0]


def _local_claude(tmp_path: Path, record: dict[str, Any]) -> Report:
    root = copy_claude_fixtures(tmp_path / "projects")
    append_record(root / CLAUDE_SESSION, record)
    options = make_options(
        tmp_path / "work",
        agents=(AgentSource.CLAUDE_CODE,),
        sources=("local",),
        legs=_SESSION_LEGS,
        claude_dir=root,
    )
    return run(options)


def _local_codex(tmp_path: Path, record: dict[str, Any]) -> Report:
    root = copy_codex_fixtures(tmp_path / "sessions")
    append_record(root / CODEX_ROLLOUT, record)
    options = make_options(
        tmp_path / "work",
        agents=(AgentSource.CODEX,),
        sources=("local",),
        legs=_SESSION_LEGS,
        codex_dir=root,
    )
    return run(options)


class TestTheCommittedFixturesConform:
    def test_an_offline_run_finds_no_drift_and_passes_every_session_check(
        self, tmp_path: Path
    ) -> None:
        report = run(make_options(tmp_path, offline=True))
        assert report.count(Status.DRIFT) == 0, report.to_markdown()
        assert [(session_set.source, session_set.agent) for session_set in report.session_sets] == [
            ("fixtures", AgentSource.CLAUDE_CODE),
            ("fixtures", AgentSource.CODEX),
        ]
        for point in (Point.CLAUDE_CODE, Point.CODEX):
            for check in (
                "read-sessions",
                "record-types",
                "subtypes",
                "content-blocks",
                "keys",
                "cli-version",
                "convert",
                "validate",
                "price",
                "values",
            ):
                row = _one(report, check, point)
                assert row.status is Status.PASS, row.to_json()
                assert row.source == "fixtures"

    def test_each_row_carries_the_cli_version_the_sessions_were_written_by(
        self, tmp_path: Path
    ) -> None:
        report = run(make_options(tmp_path, sources=("fixtures",), legs=_SESSION_LEGS))
        assert {row.version for row in report.results if row.point is Point.CLAUDE_CODE} == {
            _VERIFIED[AgentSource.CLAUDE_CODE]
        }
        assert {row.version for row in report.results if row.point is Point.CODEX} == {
            _VERIFIED[AgentSource.CODEX]
        }
        assert report.exit_code == EXIT_PASS


class TestPlantedDrift:
    def test_an_unknown_record_type_is_drift_with_the_places_to_fix(self, tmp_path: Path) -> None:
        report = _local_claude(tmp_path, {"type": "holo-frame", "sessionId": "s"})
        row = _one(report, "record-types", Point.CLAUDE_CODE)
        assert row.status is Status.DRIFT
        assert row.source == "local"
        assert "`holo-frame` in 1 record(s)" in row.evidence[0]
        assert row.evidence[0].endswith(f"first in {tmp_path / 'projects' / CLAUDE_SESSION}")
        assert [(fix.file, fix.where) for fix in row.fix_here] == [
            (_ALLOWLIST, "claude_code.record_types"),
            (f"{_DOMAIN}/fidelity.py", "RecordType"),
        ]
        assert "`holo-frame`" in row.fix_here[0].change
        assert report.exit_code == EXIT_DRIFT
        other = [result for result in report.results if result.status is Status.DRIFT]
        assert other == [row], "one planted name is one row of work"

    @pytest.mark.parametrize(
        ("record", "check", "where", "symbol"),
        [
            (
                {"type": "system", "subtype": "tide_turned"},
                "subtypes",
                "claude_code.system_subtypes",
                "CLAUDE_SYSTEM_SUBTYPES",
            ),
            (
                {"type": "attachment", "attachment": {"type": "tide_table"}},
                "subtypes",
                "claude_code.attachment_types",
                "CLAUDE_ATTACHMENT_TYPES",
            ),
            (
                {
                    "type": "user",
                    "origin": {"kind": "tide-gauge"},
                    "message": {"role": "user", "content": "hi"},
                },
                "subtypes",
                "claude_code.origin_kinds",
                "ORIGIN_AUTHOR_RULES",
            ),
            (
                {
                    "type": "assistant",
                    "message": {"role": "assistant", "content": [{"type": "hologram"}]},
                },
                "content-blocks",
                "claude_code.content_block_types",
                None,
            ),
            (
                {"type": "mode", "mode": "normal", "sessionId": "s", "tideMark": 1},
                "keys",
                "claude_code.top_level_keys.mode",
                None,
            ),
        ],
    )
    def test_each_kind_of_new_claude_code_shape_has_its_own_row_and_pointer(
        self,
        tmp_path: Path,
        record: dict[str, Any],
        check: str,
        where: str,
        symbol: str | None,
    ) -> None:
        report = _local_claude(tmp_path, record)
        row = _one(report, check, Point.CLAUDE_CODE)
        assert row.status is Status.DRIFT, row.to_json()
        assert row.fix_here[0].file == _ALLOWLIST
        assert row.fix_here[0].where == where
        assert [fix.where for fix in row.fix_here[1:]] == ([symbol] if symbol else [])
        assert report.exit_code == EXIT_DRIFT

    @pytest.mark.parametrize(
        ("record", "check", "where", "symbol"),
        [
            (
                {"type": "tide_record", "payload": {}},
                "record-types",
                "codex.record_types",
                "CodexRecordType",
            ),
            (
                {"type": "response_item", "payload": {"type": "tide_call"}},
                "subtypes",
                "codex.response_item_types",
                "CODEX_CONVERTIBLE_ITEM_TYPES",
            ),
            (
                {"type": "event_msg", "payload": {"type": "tide_turned"}},
                "subtypes",
                "codex.event_msg_types",
                "CODEX_EVENT_MSG_TYPES",
            ),
            (
                {"type": "turn_context", "payload": {"model": "m", "tide_mark": 1}},
                "keys",
                "codex.payload_keys.turn_context",
                None,
            ),
        ],
    )
    def test_each_kind_of_new_codex_shape_has_its_own_row_and_pointer(
        self,
        tmp_path: Path,
        record: dict[str, Any],
        check: str,
        where: str,
        symbol: str | None,
    ) -> None:
        report = _local_codex(tmp_path, record)
        row = _one(report, check, Point.CODEX)
        assert row.status is Status.DRIFT, row.to_json()
        assert (row.fix_here[0].file, row.fix_here[0].where) == (_ALLOWLIST, where)
        assert [fix.where for fix in row.fix_here[1:]] == ([symbol] if symbol else [])

    def test_a_session_from_a_newer_cli_names_the_allowlist_and_the_pin(
        self, tmp_path: Path
    ) -> None:
        root = copy_claude_fixtures(tmp_path / "projects")
        session = root / CLAUDE_SESSION
        records = read_records(session)
        for record in records:
            if "version" in record:
                record["version"] = "9.0.0"
        write_records(session, records)
        report = run(
            make_options(
                tmp_path / "work",
                agents=(AgentSource.CLAUDE_CODE,),
                sources=("local",),
                legs=("shapes",),
                claude_dir=root,
            )
        )
        row = _one(report, "cli-version", Point.CLAUDE_CODE)
        assert row.status is Status.DRIFT
        assert row.version == "9.0.0", "the row is stamped with the newest version in the set"
        assert [(fix.file, fix.where) for fix in row.fix_here] == [
            (_ALLOWLIST, "claude_code.verified_through"),
            (".github/conformance-pins.json", "upstreams.claude-code.version"),
        ]

    def test_a_model_without_a_price_is_drift_at_the_price_table(self, tmp_path: Path) -> None:
        root = copy_claude_fixtures(tmp_path / "projects")
        session = root / CLAUDE_SESSION
        records = read_records(session)
        for record in records:
            if record["type"] == "assistant":
                record["message"]["model"] = "a-model-nobody-prices"
        write_records(session, records)
        report = run(
            make_options(
                tmp_path / "work",
                agents=(AgentSource.CLAUDE_CODE,),
                sources=("local",),
                legs=("convert",),
                claude_dir=root,
            )
        )
        row = _one(report, "price", Point.CLAUDE_CODE)
        assert row.status is Status.DRIFT
        assert "`a-model-nobody-prices` has no price" in row.evidence[0]
        assert row.fix_here[0].file == f"{_DOMAIN}/model_prices.json"
        assert _one(report, "convert", Point.CLAUDE_CODE).status is Status.PASS

    def test_a_session_the_converter_cannot_read_is_drift_at_the_conversion(
        self, tmp_path: Path
    ) -> None:
        root = copy_claude_fixtures(tmp_path / "projects")
        (root / "-home-dev-example" / "00000000-0000-7000-8000-000000000009.jsonl").write_bytes(
            b'{"type": "user", "message": {"role": "user", "content": "\xff\xfe"}}\n'
        )
        report = run(
            make_options(
                tmp_path / "work",
                agents=(AgentSource.CLAUDE_CODE,),
                sources=("local",),
                legs=("convert",),
                claude_dir=root,
            )
        )
        row = _one(report, "convert", Point.CLAUDE_CODE)
        assert row.status is Status.DRIFT, row.to_json()
        assert "8 of 9 session(s) converted" in row.evidence[0]
        assert "000000000009.jsonl" in row.evidence[1]
        assert row.fix_here[0].file == f"{_DOMAIN}/v2/claude_code.py"

    def test_a_document_the_sdk_validator_has_a_finding_for_is_drift_at_the_validation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        consolidate = v2_conversion.consolidate_events

        def miscounts(events_document: bytes, *, create_time: str | None = None) -> Any:
            """Consolidates, then states one step more than each trajectory holds."""
            records, noted = consolidate(events_document, create_time=create_time)
            for record in records:
                if record["type"] == "trajectory":
                    record["trajectory"]["step_count"] += 1
            return records, noted

        monkeypatch.setattr(v2_conversion, "consolidate_events", miscounts)
        report = run(
            make_options(
                tmp_path, agents=(AgentSource.CODEX,), sources=("fixtures",), legs=("convert",)
            )
        )
        row = _one(report, "validate", Point.CODEX)
        assert row.status is Status.DRIFT, row.to_json()
        assert len(row.evidence) == 10
        assert row.evidence[0] == (
            f"conformance/fixtures/codex/sessions/{CODEX_ROLLOUT}: 1 finding(s), first: ERROR "
            "step-count-mismatch: Trajectory '00000000-0000-7000-8000-000000000003' declared "
            "step_count (6) != serialized step count (5)."
        )
        assert [fix.file for fix in row.fix_here] == [f"{_DOMAIN}/v2/codex.py"]
        assert f"{_DOMAIN}/v2/events.py" in row.fix_here[0].change
        # The conversion itself got through every session: only the validator objects.
        assert _one(report, "convert", Point.CODEX).status is Status.PASS
        assert report.exit_code == EXIT_DRIFT


class TestNothingUnlookedAtPasses:
    def test_a_set_where_no_session_converts_is_not_run(self, tmp_path: Path) -> None:
        root = tmp_path / "projects"
        write_records(
            root / "-proj" / "00000000-0000-7000-8000-000000000009.jsonl",
            [{"type": "mode", "mode": "normal", "sessionId": "s"}],
        )
        report = run(
            make_options(
                tmp_path / "work",
                agents=(AgentSource.CLAUDE_CODE,),
                sources=("local",),
                legs=("convert",),
                claude_dir=root,
            )
        )
        row = _one(report, "convert", Point.CLAUDE_CODE)
        assert row.status is Status.NOT_RUN
        assert "0 of 1 session(s) converted, 1 skipped" in row.evidence[0]
        assert _rows(report, "validate") == []
        assert report.exit_code == EXIT_NOT_RUN

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file whatever its mode")
    def test_a_file_that_cannot_be_read_makes_the_scan_not_run(self, tmp_path: Path) -> None:
        root = copy_claude_fixtures(tmp_path / "projects")
        session = root / CLAUDE_SESSION
        session.chmod(0o000)
        try:
            report = run(
                make_options(
                    tmp_path / "work",
                    agents=(AgentSource.CLAUDE_CODE,),
                    sources=("local",),
                    legs=("shapes",),
                    claude_dir=root,
                )
            )
        finally:
            session.chmod(0o600)
        row = _one(report, "read-sessions", Point.CLAUDE_CODE)
        assert row.status is Status.NOT_RUN
        assert "1 file(s) could not be opened or read" in row.evidence[0]

    def test_a_source_that_cannot_deliver_is_a_not_run_row_with_its_reason(
        self, tmp_path: Path
    ) -> None:
        report = run(
            make_options(
                tmp_path,
                agents=(AgentSource.CODEX,),
                sources=("live",),
                legs=_SESSION_LEGS,
                # No binary at this path, so the outcome is the same whatever is installed here.
                codex_bin=str(tmp_path / "absent" / "codex"),
            )
        )
        # The source says why, and each leg it left with nothing to check says so as well.
        assert [(row.point, row.check, row.status, row.source) for row in report.results] == [
            (Point.CODEX, "sessions", Status.NOT_RUN, "live"),
            (Point.CODEX, "shapes", Status.NOT_RUN, None),
            (Point.CODEX, "convert", Status.NOT_RUN, None),
        ]
        assert report.exit_code == EXIT_NOT_RUN

    def test_a_source_that_does_not_apply_leaves_no_row_and_the_run_is_not_a_pass(
        self, tmp_path: Path
    ) -> None:
        absent = Source("local", AgentSource.CODEX, lambda _options: None, offline=False)
        report = run(make_options(tmp_path, legs=()), sources=[absent], legs=[])
        assert report.results == ()
        # No row at all: nothing was checked, which is not the chain holding.
        assert report.exit_code == EXIT_NOT_RUN
        assert "the chain holds" not in report.to_markdown()

    def test_a_leg_that_no_session_reached_is_not_run_at_the_selected_agents_points(
        self, tmp_path: Path
    ) -> None:
        absent = Source("local", AgentSource.CODEX, lambda _options: None, offline=False)
        report = run(
            make_options(
                tmp_path, agents=(AgentSource.CODEX,), sources=("local",), legs=_SESSION_LEGS
            ),
            sources=[absent],
        )
        assert [(row.point, row.check, row.status) for row in report.results] == [
            (Point.CODEX, "shapes", Status.NOT_RUN),
            (Point.CODEX, "convert", Status.NOT_RUN),
        ]
        assert all("had nothing to check" in row.evidence[0] for row in report.results)
        assert report.exit_code == EXIT_NOT_RUN
        assert "the chain holds" not in report.to_markdown()

    def test_the_local_source_asked_for_by_name_and_absent_is_not_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "no-claude"))
        monkeypatch.setenv("CODEX_HOME", str(tmp_path / "no-codex"))
        report = run(
            make_options(
                tmp_path / "work",
                sources=("local",),
                legs=_SESSION_LEGS,
                named_sources=("local",),
            )
        )
        sessions = _rows(report, "sessions")
        assert [(row.point, row.status, row.source) for row in sessions] == [
            (Point.CLAUDE_CODE, Status.NOT_RUN, "local"),
            (Point.CODEX, Status.NOT_RUN, "local"),
        ]
        assert "--claude-dir" in sessions[0].evidence[0]
        assert "--codex-dir" in sessions[1].evidence[0]
        assert report.count(Status.PASS) == 0
        assert report.exit_code == EXIT_NOT_RUN

    def test_a_source_that_raises_is_not_run_and_names_its_module(self, tmp_path: Path) -> None:
        def collect(_options: Options) -> SessionSet | NotRun | None:
            msg = "the CLI went away"
            raise RuntimeError(msg)

        broken = Source("live", AgentSource.CLAUDE_CODE, collect, offline=False)
        report = run(make_options(tmp_path, legs=()), sources=[broken], legs=[])
        (row,) = report.results
        assert (row.point, row.check, row.status) == (
            Point.CLAUDE_CODE,
            "sessions",
            Status.NOT_RUN,
        )
        assert "RuntimeError: the CLI went away" in row.evidence[0]
        assert row.fix_here[0].file == "conformance/test_conformance_runner.py"

    def test_a_leg_that_raises_is_not_run_at_each_of_its_points(self, tmp_path: Path) -> None:
        def explode(_context: LegContext) -> list[Result]:
            msg = "no lake"
            raise RuntimeError(msg)

        leg = Leg("engine", "explodes", (Point.ATIF, Point.ENGINE), explode, offline=True)
        report = run(make_options(tmp_path, sources=()), sources=[], legs=[leg])
        assert [(row.point, row.check, row.status) for row in report.results] == [
            (Point.ATIF, "engine", Status.NOT_RUN),
            (Point.ENGINE, "engine", Status.NOT_RUN),
        ]
        assert all("RuntimeError: no lake" in row.evidence[0] for row in report.results)
        assert report.exit_code == EXIT_NOT_RUN


class TestSelection:
    def test_offline_keeps_the_fixtures_and_the_legs_that_need_no_network(
        self, tmp_path: Path
    ) -> None:
        options = make_options(tmp_path, offline=True)
        assert {source.name for source in selected_sources(options)} == {"fixtures"}
        assert [leg.name for leg in selected_legs(options)] == [
            "shapes",
            "convert",
            "oracle",
            "engine",
        ]

    def test_an_agent_selection_limits_the_sources(self, tmp_path: Path) -> None:
        options = make_options(tmp_path, agents=(AgentSource.CODEX,))
        assert {source.agent for source in selected_sources(options)} == {AgentSource.CODEX}

    def test_two_legs_share_one_scan_and_one_conversion_of_a_session_set(
        self, tmp_path: Path
    ) -> None:
        seen: list[tuple[int, int]] = []

        def read_twice(context: LegContext) -> list[Result]:
            for session_set in context.session_sets:
                first = context.conversions(session_set)
                seen.append((id(first), id(context.conversions(session_set))))
                seen.append(
                    (id(context.inventory(session_set)), id(context.inventory(session_set)))
                )
            return [Result(Point.ENGINE, None, "probe", Status.PASS, fix_here=(FixHere("x"),))]

        leg = Leg("probe", "reads twice", (Point.ENGINE,), read_twice, offline=True)
        report = run(make_options(tmp_path, sources=("fixtures",), legs=("probe",)), legs=[leg])
        assert report.exit_code == EXIT_PASS
        assert seen
        assert all(first == second for first, second in seen)
        converted = sorted(path.name for path in (tmp_path / "converted").rglob("*.json"))
        assert converted.count("trajectory.json") == 18, "under the working directory, not the repo"


def test_evidence_names_a_file_in_the_repository_by_its_relative_path(tmp_path: Path) -> None:
    def name_a_fixture(context: LegContext) -> list[Result]:
        session = context.session_sets[0].sessions[0]
        return [Result(Point.ENGINE, None, "probe", Status.PASS, (context.shown(session),))]

    leg = Leg("probe", "names a path", (Point.ENGINE,), name_a_fixture, offline=True)
    report = run(make_options(tmp_path, sources=("fixtures",), legs=("probe",)), legs=[leg])
    assert report.results[0].evidence == (
        f"conformance/fixtures/claude-code/projects/{CLAUDE_SESSION}",
    )

# SPDX-License-Identifier: Apache-2.0

"""The engine leg's stages one by one: the source root, the catalog check, the facts.

The leg's own tests run whole passes. These hold each mechanism to what it
says it does, over one lake built once from the Codex fixtures: a source
root is links laid out as the agent lays its sessions out, a catalog entry
the connection disagrees with is named, and each fact is counted from the
trajectory and from the rows.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import duckdb
import pytest
from conformance_engine_helpers import LoadedLake, ensure_ducklake, load_codex_fixtures
from conformance_helpers import (
    CLAUDE_FIXTURES,
    CLAUDE_SESSION,
    CODEX_ROLLOUT,
    append_record,
    copy_claude_fixtures,
    copy_codex_fixtures,
)

from atif_conformance.conversion import Conversion
from atif_conformance.engine import invariants
from atif_conformance.engine.corpus import (
    differing_keys,
    link_source_root,
    session_id_of,
)
from atif_conformance.engine.evidence import EVIDENCE_LIMIT, clipped, first_line, raised
from atif_conformance.engine.lake import LakeLoad
from atif_conformance.engine.surface import (
    SurfaceError,
    analytics_example_count,
    catalog_problems,
    core_examples,
    core_views,
    example_failures,
    open_surface,
)
from atif_conformance.legs import engine as engine_leg
from atif_conformance.model import SessionSet
from atif_conformance.sessions import session_set_from_root
from atif_converter.domain.agents import AgentSource
from atif_duck.domain.catalog import (
    ANALYTICS_MACRO_SIGNATURES,
    ANALYTICS_VIEW_NAMES,
    MACRO_NAMES,
    VIEW_NAMES,
    VIEW_SCHEMA,
)
from atif_duck.domain.examples import ExampleQuery
from atif_duck.infrastructure.lake import LakeLayout

_SESSION = "00000000-0000-7000-8000-000000000003"


@pytest.fixture(scope="module", autouse=True)
def ducklake_extension() -> None:
    ensure_ducklake()


@pytest.fixture(scope="module")
def loaded(tmp_path_factory: pytest.TempPathFactory) -> LoadedLake:
    return load_codex_fixtures(tmp_path_factory.mktemp("loaded"))


@pytest.fixture
def connection(loaded: LoadedLake, tmp_path: Path) -> Any:
    opened = open_surface(loaded.layout, loaded.corpus_root, temp_directory=tmp_path)
    yield opened
    opened.close()


def _acting_step(trajectory: dict[str, Any]) -> dict[str, Any]:
    """The first step of a trajectory that used tokens, called a tool and got its result."""
    return next(
        step
        for step in trajectory["steps"]
        if step.get("metrics") and step.get("tool_calls") and step.get("observation")
    )


def _add_a_step(trajectory: dict[str, Any]) -> None:
    trajectory["steps"].append({"step_id": 99, "source": "user"})


def _inflate_the_prompt_tokens(trajectory: dict[str, Any]) -> None:
    _acting_step(trajectory)["metrics"]["prompt_tokens"] = 10**9


def _drop_the_tool_calls(trajectory: dict[str, Any]) -> None:
    _acting_step(trajectory)["tool_calls"] = []


def _drop_the_tool_results(trajectory: dict[str, Any]) -> None:
    _acting_step(trajectory)["observation"] = None


def _change_the_agent_version(trajectory: dict[str, Any]) -> None:
    trajectory["agent"]["version"] = "9.9.9"


def _change_the_agent_name(trajectory: dict[str, Any]) -> None:
    trajectory["agent"]["name"] = "other"


def _change_the_cost(trajectory: dict[str, Any]) -> None:
    trajectory["final_metrics"] = {"total_cost_usd": 99.0}


def _session_set(agent: AgentSource, root: Path) -> SessionSet:
    session_set = session_set_from_root(agent, "local", root)
    assert isinstance(session_set, SessionSet)
    return session_set


class TestSourceRoot:
    def test_a_claude_code_set_is_linked_with_each_side_directory_whole(
        self, tmp_path: Path
    ) -> None:
        root = link_source_root(_session_set(AgentSource.CLAUDE_CODE, CLAUDE_FIXTURES), tmp_path)
        main = root / CLAUDE_SESSION
        assert main.is_symlink()
        assert main.resolve() == CLAUDE_FIXTURES / CLAUDE_SESSION
        side = main.with_suffix("")
        assert side.is_symlink()
        # The sidecar a conversion reads is reachable, and it is not a transcript.
        assert (side / "subagents" / "agent-a1.meta.json").is_file()
        second = main.with_name("00000000-0000-7000-8000-000000000002.jsonl")
        assert second.is_symlink()
        assert not second.with_suffix("").exists()

    def test_a_codex_set_keeps_its_date_directories(self, tmp_path: Path) -> None:
        sessions = copy_codex_fixtures(tmp_path / "sessions")
        root = link_source_root(_session_set(AgentSource.CODEX, sessions), tmp_path / "source")
        assert (root / CODEX_ROLLOUT).is_symlink()
        assert sorted(path.name for path in (root / "2026" / "01").iterdir()) == ["01", "02"]

    def test_a_root_that_is_one_project_directory_is_given_the_layouts_depth(
        self, tmp_path: Path
    ) -> None:
        project = copy_claude_fixtures(tmp_path / "projects") / "-home-dev-example"
        root = link_source_root(_session_set(AgentSource.CLAUDE_CODE, project), tmp_path / "source")
        assert sorted(path.name for path in (root / "sessions").iterdir()) == [
            "00000000-0000-7000-8000-000000000001",
            "00000000-0000-7000-8000-000000000001.jsonl",
            "00000000-0000-7000-8000-000000000002.jsonl",
        ]

    def test_two_sessions_that_map_to_one_place_are_refused(self, tmp_path: Path) -> None:
        session_set = _session_set(AgentSource.CODEX, copy_codex_fixtures(tmp_path / "sessions"))
        link_source_root(session_set, tmp_path / "source")
        with pytest.raises(FileExistsError):
            link_source_root(session_set, tmp_path / "source")

    def test_the_session_id_is_the_one_the_corpus_gives_the_file(self) -> None:
        assert session_id_of(Path(CLAUDE_SESSION), AgentSource.CLAUDE_CODE) == (
            "00000000-0000-7000-8000-000000000001"
        )
        assert session_id_of(Path(CODEX_ROLLOUT), AgentSource.CODEX) == _SESSION
        assert session_id_of(Path("notes.jsonl"), AgentSource.CODEX) is None

    def test_a_session_written_to_after_it_was_listed_is_noticed(self, tmp_path: Path) -> None:
        sessions = copy_claude_fixtures(tmp_path / "projects")
        session_set = _session_set(AgentSource.CLAUDE_CODE, sessions)
        first, second = session_set.sessions
        assert not engine_leg._written_since_listed(first, session_set)
        append_record(first.with_suffix("") / "subagents" / "agent-a1.jsonl", {"type": "summary"})
        assert engine_leg._written_since_listed(first, session_set)
        assert not engine_leg._written_since_listed(second, session_set)
        second.unlink()
        assert engine_leg._written_since_listed(second, session_set)

    def test_files_that_share_a_session_id_are_left_out_of_the_comparison(self) -> None:
        converted = Path("trajectory.json")
        conversions = [
            Conversion(Path("project-a/one.jsonl"), trajectory_path=converted),
            Conversion(Path("project-b/one.jsonl"), trajectory_path=converted),
            Conversion(Path("project-a/two.jsonl"), trajectory_path=converted),
            Conversion(Path("project-a/three.jsonl"), skipped="nothing to convert"),
        ]
        expected, shared = engine_leg._expected_sessions(conversions, AgentSource.CLAUDE_CODE)
        assert list(expected) == ["two"]
        assert shared == 2

    def test_differing_keys_names_only_what_differs(self) -> None:
        stored = {"steps": [1], "agent": {"name": "a"}, "notes": "x"}
        assert differing_keys(stored, {"steps": [1], "agent": {"name": "b"}, "extra": {}}) == [
            "agent",
            "extra",
            "notes",
        ]


class TestSurface:
    def test_the_fixtures_agree_with_the_catalog(self, connection: Any) -> None:
        assert catalog_problems(connection) == []
        assert example_failures(connection) == []

    def test_the_scope_is_every_object_a_corpus_alone_registers(self) -> None:
        assert set(core_views()) == set(VIEW_NAMES)
        assert not set(core_views()) & set(ANALYTICS_VIEW_NAMES)
        names = {example.name for example in core_examples()}
        assert names == set(VIEW_NAMES) | set(MACRO_NAMES)
        assert analytics_example_count() == len(ANALYTICS_VIEW_NAMES) + len(
            ANALYTICS_MACRO_SIGNATURES
        )

    def test_a_catalog_column_the_view_lacks_is_named(self, connection: Any) -> None:
        declared = (*VIEW_SCHEMA["steps"], ("no_such_column", "BIGINT"))
        assert catalog_problems(connection, views={"steps": declared}, macros=()) == [
            (
                "steps",
                "view `steps`: the catalog lists column `no_such_column` and the view has none",
            )
        ]

    def test_a_type_an_unlisted_column_and_an_order_are_each_named(self, connection: Any) -> None:
        columns = VIEW_SCHEMA["tool_calls"]
        retyped = (("session_id", "BIGINT"), *columns[1:])
        ((_name, message),) = catalog_problems(
            connection, views={"tool_calls": retyped[:-1]}, macros=()
        )
        assert message == (
            "view `tool_calls`: column `session_id` is BIGINT in the catalog and VARCHAR in the "
            "view; the view has column `tool_input`, which the catalog doesn't list"
        )
        ((_name, message),) = catalog_problems(
            connection, views={"tool_calls": tuple(reversed(columns))}, macros=()
        )
        assert message == (
            "view `tool_calls`: its columns are in another order than the catalog lists them"
        )

    def test_a_view_or_a_macro_that_is_not_there_is_named(self, connection: Any) -> None:
        problems = catalog_problems(
            connection, views={"no_such_view": (("a", "BIGINT"),)}, macros=("ago", "no_such_macro")
        )
        assert [name for name, _message in problems] == ["no_such_view", "no_such_macro"]
        assert problems[0][1].startswith("view `no_such_view`: it does not bind: CatalogException")
        assert problems[1][1] == "macro `no_such_macro` is in the catalog and not on the connection"

    def test_an_example_that_fails_is_named_with_the_error(self, connection: Any) -> None:
        failing = ExampleQuery("steps", "SELECT no_such_column FROM steps", "", "core", "view")
        passing = ExampleQuery("sessions", "SELECT count(*) FROM sessions", "", "core", "view")
        ((name, message),) = example_failures(connection, [failing, passing])
        assert name == "steps"
        assert message.startswith("the example of `steps` fails: Binder Error")

    def test_a_lake_that_is_not_there_does_not_attach(self, tmp_path: Path) -> None:
        with pytest.raises(SurfaceError, match="did not attach for a query: no lake at") as caught:
            open_surface(
                LakeLayout(tmp_path / "lake"), tmp_path / "corpus", temp_directory=tmp_path
            )
        assert caught.value.created is None

    def test_the_connection_spills_where_it_was_told_to(
        self, connection: Any, tmp_path: Path
    ) -> None:
        assert connection.execute("SELECT current_setting('temp_directory')").fetchone() == (
            str(tmp_path),
        )


class TestInvariants:
    def test_the_fixtures_agree_with_their_rows(self, loaded: LoadedLake, connection: Any) -> None:
        assert invariants.disagreements(connection, loaded.trajectories) == []

    def test_the_facts_of_a_trajectory_are_counts_and_names(self) -> None:
        trajectory = {
            "agent": {"name": "codex", "version": "1.2.3", "model_name": "m"},
            "final_metrics": {"total_cost_usd": 0.5},
            "steps": [
                {"step_id": 1, "source": "user", "timestamp": "2026-01-01T00:00:00Z"},
                {
                    "step_id": 2,
                    "source": "agent",
                    "metrics": {"prompt_tokens": 10, "completion_tokens": 2, "cached_tokens": None},
                    "tool_calls": [{}, {}],
                    "observation": {"results": [{}]},
                },
            ],
        }
        assert invariants.trajectory_facts(trajectory) == {
            "steps": 2,
            "distinct step ids": 2,
            "agent steps": 1,
            "user steps": 1,
            "system steps": 0,
            "steps with a timestamp": 1,
            "prompt tokens": 10,
            "completion tokens": 2,
            "cached tokens": 0,
            "tool calls": 2,
            "tool results": 1,
            "agent": "codex",
            "agent version": "1.2.3",
            "model": "m",
            "steps counted by `sessions`": 2,
            "agent steps counted by `sessions`": 1,
            "cost": 0.5,
        }

    @pytest.mark.parametrize(
        ("change", "kind", "said"),
        [
            (_add_a_step, "steps", "steps: 6 in"),
            (_inflate_the_prompt_tokens, "tokens", "prompt tokens: "),
            (_drop_the_tool_calls, "tool calls", "tool calls: "),
            (_drop_the_tool_results, "tool results", "tool results: "),
            (_change_the_agent_version, "session", "agent version: '9.9.9' in"),
            (_change_the_agent_name, "session", "agent: 'other' in"),
            (_change_the_cost, "session", "cost: 99.0 in"),
        ],
    )
    def test_each_fact_that_differs_is_reported_under_its_kind(
        self, loaded: LoadedLake, connection: Any, change: Any, kind: str, said: str
    ) -> None:
        trajectories = copy.deepcopy(loaded.trajectories)
        change(trajectories[_SESSION])
        found = invariants.disagreements(connection, trajectories)
        assert {item.session_id for item in found} == {_SESSION}
        assert any(item.kind == kind and item.message.startswith(said) for item in found), found

    def test_a_session_on_one_side_only_is_reported(
        self, loaded: LoadedLake, connection: Any
    ) -> None:
        one = {_SESSION: loaded.trajectories[_SESSION]}
        other = next(session_id for session_id in loaded.trajectories if session_id != _SESSION)
        assert [
            (item.session_id, item.kind, item.message)
            for item in invariants.disagreements(connection, one)
        ] == [(other, "session", "the views hold rows for it and the corpus no trajectory")]
        absent = {**loaded.trajectories, "not-in-the-lake": loaded.trajectories[_SESSION]}
        assert [
            (item.session_id, item.message) for item in invariants.disagreements(connection, absent)
        ] == [("not-in-the-lake", "the `sessions` view has no row for it")]

    def test_a_cost_differing_in_the_last_bits_is_the_same_cost(self) -> None:
        assert invariants._same(0.1 + 0.2, 0.3)
        assert not invariants._same(0.3, 0.31)
        assert invariants._same(None, None)
        assert not invariants._same(0.3, None)


class TestEvidence:
    def test_a_long_list_is_cut_with_a_count(self) -> None:
        lines = [f"line {index}" for index in range(EVIDENCE_LIMIT + 3)]
        assert clipped(lines) == (*lines[:EVIDENCE_LIMIT], "and 3 more")
        assert clipped(lines[:2]) == ("line 0", "line 1")

    def test_an_error_is_its_type_and_its_first_line(self) -> None:
        error = duckdb.BinderException("\n  Binder Error: no such column\nLINE 1: SELECT x\n")
        assert raised(error) == "BinderException: Binder Error: no such column"
        assert first_line("") == ""
        assert len(first_line("x" * 1000)) == 300

    def test_a_lake_load_can_be_read_unless_it_was_not_tried_or_raised(
        self, tmp_path: Path
    ) -> None:
        layout = LakeLayout(tmp_path)
        assert LakeLoad(layout, differences=("a difference",)).queryable
        assert not LakeLoad(layout, unavailable="no extension").queryable
        assert not LakeLoad(layout, error="raised").queryable

# SPDX-License-Identifier: Apache-2.0

"""What the converter writes reads back through the views, the same on both read paths.

The corpus stores each session as the ATIF v2 trajectories document the
converter's emitters write. Three things are held here, over the converter's
own synthetic sessions (``packages/atif-converter/tests``), each put through
the REAL ``materialize`` pass:

* BOTH READ PATHS AGREE. Every view a program outside this repository
  selects, the four relations the views read, and the spine views return the
  same rows from a registration that stages the sessions itself and from a
  lake loaded from them. The same holds for sessions Hypothesis generates.
* THE CONSUMER CONTRACT. The columns pinned in atif-duck's
  ``test_compat_views.py`` (``CONSUMER_COLUMNS``) bind with their types over
  a corpus of converter output, on both paths, and a call still joins its
  result on ``tool_use_id``.
* THE COLUMNS ATIF v2 HAS NO TYPED FIELD FOR are filled from the members the
  emitters write under atif-sql's extension namespace: who wrote a user step,
  the attachments, a subagent's own id and what its sidecar says, the cost the
  agent reported, whether a call was interrupted.
"""

from __future__ import annotations

import importlib
import sys
import tempfile
from pathlib import Path
from typing import Any

import duckdb
import pytest
from hypothesis import HealthCheck, given, settings as hyp_settings

from atif_cli.converter_adapter import RealConverter
from atif_converter.domain.schema_version import CONVERTER_SCHEMA_VERSION
from atif_corpus.application.materialize import materialize
from atif_corpus.domain.agents import AgentSource
from atif_corpus.domain.source_layout import layout_for
from atif_duck.infrastructure.lake import (
    LakeCorpus,
    LakeLayout,
    LakeReader,
    attach_lake_for_query,
    corpus_agent,
    rebuild_lake,
)
from atif_duck.infrastructure.registry import register

_PACKAGES = Path(__file__).resolve().parents[2]


def _test_module(package: str, name: str) -> Any:
    """A module of another package's tests tree, imported the way pytest imports it."""
    directory = str(_PACKAGES / package / "tests")
    if directory not in sys.path:
        sys.path.insert(0, directory)
    return importlib.import_module(name)


claude = _test_module("atif-converter", "v2_claude_code_fixtures")
codex = _test_module("atif-converter", "v2_codex_fixtures")
claude_generated = _test_module("atif-converter", "test_v2_claude_code_properties")
codex_generated = _test_module("atif-converter", "test_v2_codex_properties")
consumer = _test_module("atif-duck", "test_compat_views")

#: The relations compared between the two read paths, each in full.
COMPARED: tuple[str, ...] = (
    *sorted(consumer.CONSUMER_COLUMNS),
    "tool_results",
    "subagent_spawns",
    "subagent_steps",
    "todo_events",
    "task_creations",
    "task_updates",
    "skill_invocations",
    "images",
    "messages",
    "user_steps",
    "v_raw_trajectories",
    "v_raw_steps",
    "v_raw_tool_calls",
    "v_raw_tool_results",
    "atif_sessions",
    "atif_trajectories",
    "atif_steps",
    "atif_actions",
    "atif_extensions",
)


def _materialize(source_root: Path, corpus_root: Path, agent: AgentSource) -> None:
    report = materialize(
        source_root=source_root,
        corpus_root=corpus_root,
        converter=RealConverter(agent=agent.value),
        source_layout=layout_for(agent),
        materialized_at="2026-11-02T12:00:00Z",
        harbor_version="0.31.0",
        converter_version="test",
        converter_schema=CONVERTER_SCHEMA_VERSION,
        quiesce_seconds=0,
        workers=1,
    )
    assert report.failures == ()
    assert report.finding_session_ids == ()
    assert report.materialized_count == 1


def claude_corpus(base: Path, session: Any) -> Path:
    """A corpus holding one Claude Code session, converted by the real pass."""
    session.write(base / "source")
    corpus = base / "corpus"
    _materialize(base / "source" / "projects", corpus, AgentSource.CLAUDE_CODE)
    return corpus


def codex_corpus(base: Path, records: list[dict[str, Any]]) -> Path:
    """A corpus holding one Codex rollout, converted by the real pass."""
    codex.write_rollout(base / "source" / "2026" / "11" / "02", records)
    corpus = base / "codex"
    _materialize(base / "source", corpus, AgentSource.CODEX)
    return corpus


def staged(corpus: Path) -> duckdb.DuckDBPyConnection:
    """The views over a registration that stages the corpus's sessions itself (no lake)."""
    connection = duckdb.connect(":memory:")
    sources = register(connection, corpus, skip_vss=True)
    assert sources.unstaged_session_ids == ()
    assert not sources.from_lake
    return connection


def from_lake(corpus: Path, lake_root: Path) -> duckdb.DuckDBPyConnection:
    """The views over a lake loaded from the corpus."""
    layout = LakeLayout(lake_root)
    report = rebuild_lake(layout, [LakeCorpus(root=corpus, agent=corpus_agent(corpus))])
    assert not report.refused
    connection = duckdb.connect(":memory:")
    reader = attach_lake_for_query(connection, layout, corpus_root=corpus, all_corpora=False)
    assert isinstance(reader, LakeReader), reader
    assert register(connection, corpus, lake=reader, skip_vss=True).from_lake
    return connection


def _rows(connection: duckdb.DuckDBPyConnection, relation: str) -> list[tuple[Any, ...]]:
    return connection.execute(f"SELECT * FROM {relation} ORDER BY ALL").fetchall()


def assert_paths_agree(corpus: Path, lake_root: Path) -> duckdb.DuckDBPyConnection:
    """Both read paths return the same rows of every compared relation; returns the staged one."""
    without, with_lake = staged(corpus), from_lake(corpus, lake_root)
    for relation in COMPARED:
        assert _rows(with_lake, relation) == _rows(without, relation), relation
    assert _rows(without, "steps"), "a converted session has steps"
    with_lake.close()
    return without


FIXTURES: list[tuple[str, str]] = [
    *(("claude", name) for name in claude.FIXTURES),
    *(("codex", name) for name in codex.ROLLOUTS),
]


def _corpus_of(agent: str, name: str, base: Path) -> Path:
    if agent == "claude":
        return claude_corpus(base, claude.FIXTURES[name]())
    return codex_corpus(base, codex.ROLLOUTS[name]())


def _all(connection: duckdb.DuckDBPyConnection, sql: str) -> list[tuple[Any, ...]]:
    return connection.execute(sql).fetchall()


class TestBothReadPaths:
    @pytest.mark.parametrize(("agent", "name"), FIXTURES, ids=[f"{a}-{n}" for a, n in FIXTURES])
    def test_every_fixture_reads_the_same_with_and_without_a_lake(
        self, tmp_path: Path, agent: str, name: str
    ) -> None:
        corpus = _corpus_of(agent, name, tmp_path)
        assert_paths_agree(corpus, tmp_path / "lake")

    @pytest.mark.parametrize("path", ["staged", "lake"])
    @pytest.mark.parametrize("agent", ["claude", "codex"])
    def test_the_consumer_columns_bind_over_converter_output(
        self, tmp_path: Path, agent: str, path: str
    ) -> None:
        name = "subagent_with_sidecar" if agent == "claude" else "plain_exchange"
        corpus = _corpus_of(agent, name, tmp_path)
        connection = staged(corpus) if path == "staged" else from_lake(corpus, tmp_path / "lake")
        for view, wanted in consumer.CONSUMER_COLUMNS.items():
            described = {
                str(row[0]): str(row[1])
                for row in _all(connection, f"DESCRIBE SELECT {', '.join(wanted)} FROM {view}")
            }
            assert described == wanted, view
        joined = _all(connection, consumer.CONSUMER_JOIN)
        answered = _all(
            connection,
            "SELECT count(*) FROM tool_calls WHERE tool_use_id IN "
            "(SELECT tool_use_id FROM tool_results)",
        )
        assert joined
        assert answered == [(len(joined),)]
        assert _all(connection, "SELECT count(*) FROM sessions") == [(1,)]


@hyp_settings(
    max_examples=12,
    deadline=None,
    derandomize=True,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
@given(session=claude_generated.sessions())
def test_a_generated_claude_code_session_reads_the_same_on_both_paths(session: Any) -> None:
    written = claude.Session(
        main=session.main,
        side=session.side,
        sidecars={
            claude.sidecar_path(agent_id): body for agent_id, body in session.sidecars.items()
        },
    )
    with tempfile.TemporaryDirectory() as directory:
        base = Path(directory)
        assert_paths_agree(claude_corpus(base, written), base / "lake").close()


@hyp_settings(
    max_examples=12,
    deadline=None,
    derandomize=True,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
@given(generated=codex_generated.rollouts())
def test_a_generated_codex_rollout_reads_the_same_on_both_paths(generated: Any) -> None:
    records, _expected = generated
    with tempfile.TemporaryDirectory() as directory:
        base = Path(directory)
        assert_paths_agree(codex_corpus(base, records), base / "lake").close()


class TestWhatAtifV2HasNoFieldFor:
    """Each value is read from the member the emitter wrote under atif-sql's extension namespace."""

    def test_a_record_the_harness_wrote_keeps_its_mark_and_is_no_human_turn(
        self, tmp_path: Path
    ) -> None:
        con = staged(claude_corpus(tmp_path, claude.FIXTURES["meta_and_origin"]()))
        assert _all(con, "SELECT count(*) FROM steps WHERE is_meta") != [(0,)]
        origins = {row[0] for row in _all(con, "SELECT DISTINCT origin FROM steps")}
        assert {"human", "coordinator", "task-notification"} <= origins
        assert _all(con, "SELECT message FROM human_turns") == [("start",)]

    def test_a_subagent_is_named_by_its_agent_id_and_described_by_its_sidecar(
        self, tmp_path: Path
    ) -> None:
        con = staged(claude_corpus(tmp_path, claude.FIXTURES["nested_subagent"]()))
        assert _all(con, "SELECT DISTINCT agent_id FROM steps WHERE is_sidechain ORDER BY 1") == [
            ("aaa",),
            ("bbb",),
        ]
        assert _all(
            con,
            "SELECT agent_id, description, link_source, parent_agent_id FROM subagents "
            "ORDER BY agent_id",
        ) == [("aaa", "survey", "meta", None), ("bbb", None, "tool_result", "aaa")]
        spawned = _all(con, "SELECT count(*) FROM subagent_spawns")
        linked = _all(con, "SELECT count(*) FROM subagents WHERE parent_step_id IS NOT NULL")
        assert spawned == linked == [(2,)]

    def test_an_attachment_names_the_blob_the_corpus_stores(self, tmp_path: Path) -> None:
        corpus = claude_corpus(tmp_path, claude.FIXTURES["images"]())
        con = staged(corpus)
        rows = _all(con, "SELECT origin, media_type, width, height, blob_path FROM images")
        assert sorted(row[0] for row in rows) == ["tool_result", "user_message"]
        for _origin, media_type, width, height, blob_path in rows:
            assert media_type == "image/png"
            assert (width, height) in {(5, 4), (3, 2)}
            assert (corpus / blob_path).is_file()

    def test_the_session_keeps_the_cost_its_agent_reported(self, tmp_path: Path) -> None:
        con = staged(claude_corpus(tmp_path, claude.FIXTURES["plain_exchange"]()))
        assert _all(con, "SELECT reported_cost_usd, total_cost_usd IS NOT NULL FROM sessions") == [
            (0.25, True)
        ]
        assert _all(con, "SELECT interrupted, is_error FROM tool_results") == [(False, False)]

    def test_a_compaction_is_a_system_step_and_still_a_compact_summary(
        self, tmp_path: Path
    ) -> None:
        con = staged(claude_corpus(tmp_path, claude.FIXTURES["compaction"]()))
        assert _all(con, "SELECT source FROM steps WHERE is_compact_summary") == [("system",)]
        assert _all(con, "SELECT count(*) FROM user_steps WHERE is_compact_summary") == [(0,)]

    def test_a_codex_sub_agent_is_its_own_sessions_thread_and_listed_under_its_parent(
        self, tmp_path: Path
    ) -> None:
        con = staged(codex_corpus(tmp_path, codex.ROLLOUTS["subagent_with_inherited_prefix"]()))
        assert _all(con, "SELECT DISTINCT is_sidechain, agent_id FROM steps") == [(False, None)]
        assert _all(con, "SELECT count(*) FROM human_turns") == [(1,)]
        assert _all(
            con, "SELECT session_id, agent_id, link_source, spawn_depth FROM subagents"
        ) == [(codex.PARENT_ID, codex.SESSION_ID, "session_meta", 1)]

    def test_a_codex_rollout_that_keeps_images_elsewhere_says_so_in_the_lake(
        self, tmp_path: Path
    ) -> None:
        corpus = codex_corpus(tmp_path, codex.ROLLOUTS["stored_images"]())
        con = assert_paths_agree(corpus, tmp_path / "lake")
        # The count is the trajectory's, under atif-sql's namespace: no view has a column for it.
        assert _all(
            con,
            "SELECT json_extract(extensions, "
            "'$.\"io.github.laithalsaadoon.atif-sql\".stored_image_count')::BIGINT "
            "FROM atif_trajectories",
        ) == [(2,)]
        gaps = _all(
            con,
            "SELECT count(*) FROM loss_reports WHERE "
            "gaps_observed::VARCHAR LIKE '%\"codex_images_stored_outside_rollout\"%'",
        )
        assert gaps == [(1,)]
        # What the lake holds of the attached image is the stand-in the rollout kept.
        rows = _all(con, "SELECT origin, media_type, width, height, blob_path FROM images")
        assert [row[:4] for row in rows] == [("user_message", "image/png", 6, 2)]
        assert (corpus / rows[0][4]).is_file()

    def test_a_codex_scripts_commands_keep_their_exit_codes(self, tmp_path: Path) -> None:
        con = staged(codex_corpus(tmp_path, codex.ROLLOUTS["code_mode"]()))
        codes = _all(con, "SELECT count(exit_code) FROM tool_results")
        assert codes != [(0,)]
        kinds = {row[0] for row in _all(con, "SELECT canonical_type FROM v_raw_tool_calls")}
        assert "script_exec" in kinds

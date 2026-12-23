# SPDX-License-Identifier: Apache-2.0

"""v2 analytics views + macros: registration gating, compat columns, drift.

The analytics parquets are written with DuckDB itself (``COPY TO``) so
atif-duck's test suite keeps its duckdb-only dependency surface.
"""

from __future__ import annotations

import inspect
import re
from pathlib import Path

import duckdb
import pytest
from duck_fixtures import SESSION_IDS, build_corpus, register_via

from atif_duck.domain.catalog import (
    ANALYTICS_MACRO_SIGNATURES,
    ANALYTICS_VIEW_NAMES,
    ANALYTICS_VIEW_SCHEMA,
)
from atif_duck.infrastructure import analytics as analytics_mod
from atif_duck.infrastructure.analytics import (
    register_analytics,
    register_analytics_macros,
)
from atif_duck.infrastructure.registry import register

#: The views the pipelines' parquets back row for row. ``session_stories`` is
#: backed by a parquet too, but it keeps one row per session, so it isn't in
#: the every-corpus row count below.
_ANALYTICS_SOURCE_VIEWS = frozenset(
    {
        "session_classifications",
        "session_conflicts",
        "user_friction",
        "perceived_errors",
        "session_narration",
        "session_reviews",
    }
)
#: The two story views keep one row per session (or subagent) out of several
#: on disk.


def _write_parquet(con: duckdb.DuckDBPyConnection, sql: str, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con.execute(f"COPY ({sql}) TO '{path}' (FORMAT PARQUET);")


def _populate_analytics(corpus_root: Path) -> None:
    """Hand-written analytics artifacts matching the pipeline schemas."""
    a = corpus_root / "analytics"
    scratch = duckdb.connect()
    s0, s1 = SESSION_IDS
    # Sharded LLM caches. session_classifications spans BOTH shard schemas: a
    # pre-2026-09-27 shard that still carries the LLM autonomy_tier/success
    # labels, and a current one without them. The view must read both.
    _write_parquet(
        scratch,
        f"""
        SELECT * FROM (VALUES
            ('{s0}', 'assisted', 'sde', 'success', 'Fix the flaky test.',
             CAST(0.9 AS FLOAT), TIMESTAMPTZ '2026-08-22 01:00:00+00')
        ) t(session_id, autonomy_tier, work_category, success, goal, confidence, classified_at)
        """,
        a / "session_classifications" / "part-1.parquet",
    )
    _write_parquet(
        scratch,
        f"""
        SELECT * FROM (VALUES
            ('{s1}', 'admin', 'Tidy the docs.',
             CAST(0.4 AS FLOAT), TIMESTAMPTZ '2026-09-27 01:00:00+00')
        ) t(session_id, work_category, goal, confidence, classified_at)
        """,
        a / "session_classifications" / "part-2.parquet",
    )
    _write_parquet(
        scratch,
        f"""
        SELECT * FROM (VALUES
            ('{s0}', 'u-1', 'a-3', 'correction', 'medium',
             'Keep the schema.', 'Add an index instead.',
             CAST(0.85 AS DOUBLE), TIMESTAMPTZ '2026-08-22 01:00:00+00')
        ) t(session_id, turn_a_uuid, turn_b_uuid, conflict_kind, severity,
            agent_position, user_position, confidence, detected_at)
        """,
        a / "session_conflicts" / "part-1.parquet",
    )
    _write_parquet(
        scratch,
        f"""
        SELECT * FROM (VALUES
            ('u-1', '{s0}', TIMESTAMPTZ '2026-08-20 10:00:00+00', 'why?',
             'confusion', 'questioning a completed action', 'llm',
             CAST(0.8 AS FLOAT), TIMESTAMPTZ '2026-08-22 01:00:00+00'),
            ('u-2', '{s0}', TIMESTAMPTZ '2026-08-20 10:03:00+00', 'ok',
             'none', 'ordinary', 'llm',
             CAST(0.9 AS FLOAT), TIMESTAMPTZ '2026-08-22 01:00:00+00')
        ) t(uuid, session_id, ts, text_snippet, label, rationale, source,
            confidence, classified_at)
        """,
        a / "user_friction" / "part-1.parquet",
    )
    _write_parquet(
        scratch,
        f"""
        SELECT * FROM (VALUES
            ('{s0}', 'u-1', 'correction', 'minor',
             'no — I meant the key inside the file',
             'The agent renamed the file instead of the key.',
             CAST(0.9 AS DOUBLE), TIMESTAMPTZ '2026-08-22 01:00:00+00'),
            ('{s0}', 'u-2', 'unresolved_outcome', 'major',
             'forget it, I will do it myself',
             'The session ended with the rename still wrong.',
             CAST(0.8 AS DOUBLE), TIMESTAMPTZ '2026-08-22 01:00:00+00')
        ) t(session_id, turn_uuid, signal, severity, evidence,
            agent_error_summary, confidence, detected_at)
        """,
        a / "perceived_errors" / "part-1.parquet",
    )
    # Narrate: two windows of session one, written by one run.
    _write_parquet(
        scratch,
        f"""
        SELECT * FROM (VALUES
            ('{s0}', CAST(NULL AS VARCHAR), CAST(0 AS INTEGER), 'u-1', 'a-3',
             TIMESTAMPTZ '2026-08-20 10:00:00+00', TIMESTAMPTZ '2026-08-20 10:02:00+00',
             CAST(3 AS INTEGER), 'human_turn',
             'The user asked for the flaky test to be fixed.',
             'The agent read tests/test_auth.py and ran pytest, which failed.',
             'Three tests were still failing.',
             'global.openai.gpt-6-luna', '0123456789abcdef',
             TIMESTAMPTZ '2026-08-22 02:00:00+00'),
            ('{s0}', CAST(NULL AS VARCHAR), CAST(1 AS INTEGER), 'u-2', 'a-9',
             TIMESTAMPTZ '2026-08-20 10:03:00+00', TIMESTAMPTZ '2026-08-20 10:09:00+00',
             CAST(5 AS INTEGER), 'session_end',
             'The user asked the agent to undo the change.',
             'The agent reverted the file and reran the suite.',
             'The suite passed.',
             'global.openai.gpt-6-luna', '0123456789abcdef',
             TIMESTAMPTZ '2026-08-22 02:00:01+00'),
            ('{s0}', 'agent-r1', CAST(0 AS INTEGER), 'su-1', 'sa-1',
             TIMESTAMPTZ '2026-08-20 10:00:25+00', TIMESTAMPTZ '2026-08-20 10:00:27+00',
             CAST(2 AS INTEGER), 'session_end',
             'The launching agent asked the subagent to survey the repo.',
             'The subagent listed the tests directory.',
             'It reported what it found.',
             'global.openai.gpt-6-luna', '0123456789abcdef',
             TIMESTAMPTZ '2026-08-22 02:00:02+00')
        ) t(session_id, agent_id, window_index, first_step_uuid, last_step_uuid, started_at,
            ended_at, step_count, boundary, intent, actions, outcome, model_id, prompt_digest,
            narrated_at)
        """,
        a / "session_narration" / "part-1.parquet",
    )
    # Two stories for session one: the session was narrated to one window,
    # resumed, and folded again over two. The view keeps the second.
    # The third version covers no more main-chain windows than the second:
    # only a subagent grew. It's still the newest story.
    for part, (story, windows, steps, sub_windows, last_uuid, ended, told) in enumerate(
        (
            ("An early story.", 1, 3, 0, "a-3", "10:02:00", "02:00:02"),
            ("The whole story.", 2, 8, 0, "a-9", "10:09:00", "03:00:00"),
            ("The whole story, with the subagent.", 2, 8, 1, "a-9", "10:09:00", "02:30:00"),
        ),
        start=1,
    ):
        _write_parquet(
            scratch,
            f"""
            SELECT * FROM (VALUES
                ('{s0}', '{story}', CAST({windows} AS INTEGER), CAST({steps} AS INTEGER),
                 CAST({min(sub_windows, 1)} AS INTEGER), CAST({sub_windows} AS INTEGER),
                 'u-1', '{last_uuid}',
                 TIMESTAMPTZ '2026-08-20 10:00:00+00', TIMESTAMPTZ '2026-08-20 {ended}+00',
                 'global.openai.gpt-6-luna', 'fedcba9876543210',
                 TIMESTAMPTZ '2026-08-22 {told}+00')
            ) t(session_id, story, window_count, step_count, subagent_count,
                subagent_window_count, first_step_uuid, last_step_uuid, started_at, ended_at,
                model_id, prompt_digest, narrated_at)
            """,
            a / "session_stories" / f"part-{part}.parquet",
        )
    # Two stories for the one subagent: told over one window, then over two.
    for part, (story, digest, windows, steps) in enumerate(
        (
            ("An early subagent story.", "An early digest.", 1, 2),
            ("The subagent surveyed the repo.", "It listed the tests and reported back.", 2, 4),
        ),
        start=1,
    ):
        _write_parquet(
            scratch,
            f"""
            SELECT * FROM (VALUES
                ('{s0}', 'agent-r1', '{story}', '{digest}', true,
                 CAST({windows} AS INTEGER), CAST({steps} AS INTEGER), 'su-1', 'sa-1',
                 TIMESTAMPTZ '2026-08-20 10:00:25+00', TIMESTAMPTZ '2026-08-20 10:00:27+00',
                 'global.openai.gpt-6-luna', 'aaaabbbbccccdddd',
                 TIMESTAMPTZ '2026-08-22 02:0{part}:00+00')
            ) t(session_id, agent_id, story, digest, returned, window_count, step_count,
                first_step_uuid, last_step_uuid, started_at, ended_at, model_id, prompt_digest,
                narrated_at)
            """,
            a / "subagent_stories" / f"part-{part}.parquet",
        )
    # The same finding reported by two reviews of session one (same session,
    # heading and anchor step, so the same key), and a second finding from the
    # later review only. The view keeps the newer row of the repeated one.
    for part, (key, anchor, actual, digest, told) in enumerate(
        (
            ("00000000000000aa", "u-1", "First wording.", "1111111111111111", "04:00:00"),
            ("00000000000000aa", "u-1", "Second wording.", "2222222222222222", "05:00:00"),
            ("00000000000000bb", "a-1", "Another fault.", "2222222222222222", "05:00:00"),
        ),
        start=1,
    ):
        _write_parquet(
            scratch,
            f"""
            SELECT * FROM (VALUES
                ('{s0}', CAST(NULL AS VARCHAR), CAST(0 AS INTEGER), '{anchor}', 'a-1',
                 'tool_results', 'Report the failing test.', '{actual}',
                 ['{anchor}', 'a-1'], ['1 failed, 12 passed', 'All tests pass.'],
                 '{key}', 'narration', 'global.anthropic.claude-sonnet-5-5', '{digest}',
                 'cccccccccccccccc', TIMESTAMPTZ '2026-08-22 {told}+00')
            ) t(session_id, agent_id, window_index, first_step_uuid, last_step_uuid, heading,
                expected, actual, evidence_step_uuids, evidence_quotes, finding_key, route,
                model_id, prompt_digest, rubric_digest, reviewed_at)
            """,
            a / "session_findings" / f"part-{part}.parquet",
        )
    # Two reviews of session one and one of session two, which found nothing.
    for part, (sid, findings, dropped, reasons, told) in enumerate(
        (
            (s0, 1, 1, '{"quote_not_found": 1}', "04:00:00"),
            (s0, 2, 0, "{}", "05:00:00"),
            (s1, 0, 0, "{}", "05:00:00"),
        ),
        start=1,
    ):
        _write_parquet(
            scratch,
            f"""
            SELECT * FROM (VALUES
                ('{sid}', 'narration', 'reviewed', CAST(2 AS INTEGER), CAST(2 AS INTEGER),
                 CAST(8 AS INTEGER), CAST(2 AS INTEGER), CAST({findings} AS INTEGER),
                 CAST({dropped} AS INTEGER), '{reasons}', 'u-1', 'a-9',
                 'global.anthropic.claude-sonnet-5-5', '2222222222222222', 'cccccccccccccccc',
                 TIMESTAMPTZ '2026-08-22 {told}+00')
            ) t(session_id, route, status, windows_offered, windows_opened, steps_read, calls,
                findings, dropped, dropped_reasons, first_step_uuid, last_step_uuid, model_id,
                prompt_digest, rubric_digest, reviewed_at)
            """,
            a / "session_reviews" / f"part-{part}.parquet",
        )
    scratch.close()


@pytest.fixture
def analytics_con(
    corpus_root: Path, read_path: str, shared_lakes_dir: Path
) -> duckdb.DuckDBPyConnection:
    """Full registration (base + analytics) over a populated fixture corpus."""
    _populate_analytics(corpus_root)
    con = duckdb.connect()
    register_via(con, corpus_root, read_path, lakes_dir=shared_lakes_dir)
    return con


def test_all_analytics_views_register(analytics_con: duckdb.DuckDBPyConnection) -> None:
    for view in ANALYTICS_VIEW_NAMES:
        analytics_con.execute(f"SELECT * FROM {view} LIMIT 1")


def test_fresh_corpus_registers_nothing(corpus_root: Path) -> None:
    """Without analytics parquets: no views, no macros, register() still ok."""
    con = duckdb.connect()
    register(con, corpus_root)
    registered = register_analytics(con, corpus_root)
    assert registered == set()
    with pytest.raises(duckdb.CatalogException):
        con.execute("SELECT * FROM session_classifications")
    con.close()


def test_classifications_read_both_shard_schemas(
    analytics_con: duckdb.DuckDBPyConnection,
) -> None:
    """Old and new shards union by NAME, and the dropped labels read as NULL.

    The old shard still holds ``autonomy_tier='assisted'`` and
    ``success='success'``; the view must not surface either, because those
    LLM labels were dropped as unreliable. A positional union would instead
    put the old shard's ``autonomy_tier`` text into ``work_category``.
    """
    rows = analytics_con.execute(
        "SELECT session_id, work_category, category, goal, autonomy_tier, success "
        "FROM session_classifications ORDER BY session_id"
    ).fetchall()
    assert rows == [
        (SESSION_IDS[0], "sde", "sde", "Fix the flaky test.", None, None),
        (SESSION_IDS[1], "admin", "admin", "Tidy the docs.", None, None),
    ]


def test_session_goals_projection(analytics_con: duckdb.DuckDBPyConnection) -> None:
    cols = [d[0] for d in analytics_con.execute("DESCRIBE session_goals").fetchall()]
    assert cols == ["session_id", "goal", "confidence", "classified_at"]


def test_conflicts_summary_counts(analytics_con: duckdb.DuckDBPyConnection) -> None:
    rows = analytics_con.execute(
        "SELECT session_id, conflict_count FROM conflicts_summary"
    ).fetchall()
    assert rows == [(SESSION_IDS[0], 1)]


def test_analytics_macros_bind_and_run(analytics_con: duckdb.DuckDBPyConnection) -> None:
    # work_mix over the classification rows.
    mix = dict(analytics_con.execute("SELECT * FROM work_mix(3650)").fetchall())
    assert mix == {"sde": 1, "admin": 1}
    # friction_counts excludes 'none'.
    counts = analytics_con.execute("SELECT label, n FROM friction_counts(NULL)").fetchall()
    assert counts == [("confusion", 1)]
    # friction_rate divides by HUMAN turns. Session one's user steps are a
    # slash-command wrapper (harness), a sidechain prompt and a compaction
    # summary (harness), so it has none: the rate is NULL, not 1/2 as the old
    # every-user-step denominator made it.
    rate = analytics_con.execute(
        "SELECT session_id, n_friction, n_user_msgs, rate FROM friction_rate(NULL)"
    ).fetchall()
    assert rate == [(SESSION_IDS[0], 1, 0, None)]
    # friction_examples filters by label.
    ex = analytics_con.execute("SELECT * FROM friction_examples('confusion', 5)").fetchall()
    assert len(ex) == 1
    # conflicts_over_time recovers conversation time via turn_b_uuid.
    cot = analytics_con.execute("SELECT * FROM conflicts_over_time(NULL)").fetchall()
    assert len(cot) == 1
    assert cot[0][2] == SESSION_IDS[0]  # root_session_id == session_id


def test_perceived_summary_aggregates(analytics_con: duckdb.DuckDBPyConnection) -> None:
    rows = analytics_con.execute(
        "SELECT session_id, n_errors, max_severity, signals FROM perceived_summary"
    ).fetchall()
    assert rows == [(SESSION_IDS[0], 2, "major", ["correction", "unresolved_outcome"])]


def test_perceived_macros_bind_and_run(analytics_con: duckdb.DuckDBPyConnection) -> None:
    # perceived_counts recovers conversation time via the anchor user turn.
    counts = {
        r[0]: r
        for r in analytics_con.execute(
            "SELECT signal, n, sessions, n_major, n_moderate, n_minor FROM perceived_counts(NULL)"
        ).fetchall()
    }
    assert counts["correction"][1:] == (1, 1, 0, 0, 1)
    assert counts["unresolved_outcome"][1:] == (1, 1, 1, 0, 0)
    # perceived_rate divides by human turns (none in session one, see above).
    rate = analytics_con.execute(
        "SELECT session_id, n_errors, n_user_msgs, rate FROM perceived_rate(NULL)"
    ).fetchall()
    assert rate == [(SESSION_IDS[0], 2, 0, None)]
    # perceived_examples filters by signal, confidence-ranked.
    ex = analytics_con.execute(
        "SELECT evidence FROM perceived_examples('correction', 5)"
    ).fetchall()
    assert ex == [("no — I meant the key inside the file",)]
    assert (
        analytics_con.execute("SELECT * FROM perceived_examples('rejected_action', 5)").fetchall()
        == []
    )


def test_a_finding_is_dated_by_its_own_sessions_record(tmp_path: Path, read_path: str) -> None:
    """A record uuid is unique inside its session: a resumed session repeats the first one's.

    The second session holds a record under ``u-1``, the uuid the first
    session's findings are anchored on. Each finding still joins one record,
    its own session's, so it is counted once.
    """
    root = build_corpus(tmp_path / "corpus")
    first_edges = root / "sessions" / SESSION_IDS[0] / "edges.jsonl"
    second_edges = root / "sessions" / SESSION_IDS[1] / "edges.jsonl"
    repeated = first_edges.read_text(encoding="utf-8").splitlines()[0]
    assert '"u-1"' in repeated
    second_edges.write_text(
        second_edges.read_text(encoding="utf-8") + repeated + "\n", encoding="utf-8"
    )
    _populate_analytics(root)
    con = duckdb.connect()
    register_via(con, root, read_path)
    assert con.execute("SELECT count(*) FROM messages WHERE uuid = 'u-1'").fetchall() == [(2,)]
    assert con.execute(
        "SELECT n, sessions FROM perceived_counts(NULL) WHERE signal = 'correction'"
    ).fetchall() == [(1, 1)]
    assert con.execute("SELECT session_id, n_errors FROM perceived_rate(NULL)").fetchall() == [
        (SESSION_IDS[0], 2)
    ]


def test_session_narration_lists_a_sessions_windows_in_order(
    analytics_con: duckdb.DuckDBPyConnection,
) -> None:
    rows = analytics_con.execute(
        "SELECT window_index, first_step_uuid, last_step_uuid, step_count, boundary "
        "FROM session_narration WHERE session_id = ? AND agent_id IS NULL ORDER BY window_index",
        [SESSION_IDS[0]],
    ).fetchall()
    assert rows == [(0, "u-1", "a-3", 3, "human_turn"), (1, "u-2", "a-9", 5, "session_end")]


def test_a_subagents_windows_join_the_subagents_view(
    analytics_con: duckdb.DuckDBPyConnection,
) -> None:
    """``agent_id`` is the key ``steps`` and ``subagents`` already use for a subagent."""
    rows = analytics_con.execute(
        "SELECT n.agent_id, n.window_index, n.intent, s.agent_type, s.parent_tool_call_id "
        "FROM session_narration n JOIN subagents s USING (session_id, agent_id)"
    ).fetchall()
    assert rows == [
        (
            "agent-r1",
            0,
            "The launching agent asked the subagent to survey the repo.",
            "general-purpose",
            "toolu_02",
        )
    ]
    # The window's step uuids are that subagent's steps.
    covered = analytics_con.execute(
        "SELECT count(*) FROM subagent_steps st JOIN session_narration n "
        "ON st.session_id = n.session_id AND st.agent_id = n.agent_id "
        "WHERE CAST(st.source_uuids AS VARCHAR) LIKE '%' || n.first_step_uuid || '%'"
    ).fetchone()
    assert covered == (1,)


def test_a_window_names_its_step_range_by_step_id(
    analytics_con: duckdb.DuckDBPyConnection,
) -> None:
    """``first_step_id`` and ``last_step_id`` are the ``step_id`` of the two uuids.

    The second main-chain window ends on a uuid no step of the corpus carries,
    so its last id is NULL and the row is still there.
    """
    rows = analytics_con.execute(
        "SELECT agent_id, window_index, first_step_uuid, first_step_id, last_step_uuid, "
        "last_step_id FROM session_narration ORDER BY agent_id NULLS FIRST, window_index"
    ).fetchall()
    assert rows == [
        (None, 0, "u-1", 1, "a-3", 5),
        (None, 1, "u-2", 7, "a-9", None),
        ("agent-r1", 0, "su-1", 3, "sa-1", 4),
    ]


def test_a_windows_step_range_reads_back_from_steps(
    analytics_con: duckdb.DuckDBPyConnection,
) -> None:
    """The hop a pointer exists for: a window's row opens the steps it covers."""
    rows = analytics_con.execute(
        "SELECT s.step_id, s.source FROM session_narration n JOIN steps s "
        "ON s.session_id = n.session_id AND s.step_id BETWEEN n.first_step_id AND n.last_step_id "
        "WHERE n.agent_id IS NULL AND n.window_index = 0 ORDER BY s.step_id"
    ).fetchall()
    assert [r[0] for r in rows] == [1, 2, 3, 4, 5]
    assert rows[0][1] == "user"


def test_stories_name_their_step_range_by_step_id(
    analytics_con: duckdb.DuckDBPyConnection,
) -> None:
    story = analytics_con.execute(
        "SELECT first_step_uuid, first_step_id, last_step_uuid, last_step_id FROM session_stories"
    ).fetchall()
    assert story == [("u-1", 1, "a-9", None)]
    subagent = analytics_con.execute(
        "SELECT agent_id, first_step_id, last_step_id FROM subagent_stories"
    ).fetchall()
    assert subagent == [("agent-r1", 3, 4)]


def test_resolving_step_ids_keeps_each_views_row_count(
    analytics_con: duckdb.DuckDBPyConnection,
) -> None:
    """A step range is looked up, never joined in: one row in, one row out."""
    counts = {
        view: analytics_con.execute(f"SELECT count(*) FROM {view}").fetchone()
        for view in ("session_narration", "session_stories", "subagent_stories")
    }
    assert counts == {"session_narration": (3,), "session_stories": (1,), "subagent_stories": (1,)}


def test_subagent_stories_keeps_the_newest_story_per_subagent(
    analytics_con: duckdb.DuckDBPyConnection,
) -> None:
    rows = analytics_con.execute(
        "SELECT session_id, agent_id, story, digest, returned, window_count FROM subagent_stories"
    ).fetchall()
    assert rows == [
        (
            SESSION_IDS[0],
            "agent-r1",
            "The subagent surveyed the repo.",
            "It listed the tests and reported back.",
            True,
            2,
        )
    ]


def test_session_stories_keeps_the_story_covering_the_most_windows(
    analytics_con: duckdb.DuckDBPyConnection,
) -> None:
    """The cache is append-only; a session folded twice still reads as one story."""
    rows = analytics_con.execute(
        "SELECT session_id, story, window_count, step_count, subagent_count, "
        "subagent_window_count, last_step_uuid FROM session_stories"
    ).fetchall()
    # Three versions on disk. The newest by narrated_at is the second, but
    # the third covers more (a subagent's window), so it's the one kept.
    assert rows == [(SESSION_IDS[0], "The whole story, with the subagent.", 2, 8, 1, 1, "a-9")]


def test_session_findings_keeps_the_newest_row_per_finding_key(
    analytics_con: duckdb.DuckDBPyConnection,
) -> None:
    rows = analytics_con.execute(
        "SELECT finding_key, actual, prompt_digest, evidence_step_uuids, evidence_quotes "
        "FROM session_findings ORDER BY finding_key"
    ).fetchall()
    # Three rows on disk, two findings: the repeated one reads as its later row.
    assert rows == [
        (
            "00000000000000aa",
            "Second wording.",
            "2222222222222222",
            ["u-1", "a-1"],
            ["1 failed, 12 passed", "All tests pass."],
        ),
        (
            "00000000000000bb",
            "Another fault.",
            "2222222222222222",
            ["a-1", "a-1"],
            ["1 failed, 12 passed", "All tests pass."],
        ),
    ]


def test_a_finding_joins_the_steps_it_quotes(analytics_con: duckdb.DuckDBPyConnection) -> None:
    """``evidence_step_uuids`` holds step keys: each one is a step's first source uuid."""
    row = analytics_con.execute(
        "SELECT count(*) FROM (SELECT session_id, unnest(evidence_step_uuids) AS uuid "
        "FROM session_findings WHERE finding_key = '00000000000000aa') f "
        "JOIN steps st ON st.session_id = f.session_id AND st.source_uuids->>0 = f.uuid"
    ).fetchone()
    assert row is not None
    assert row[0] == 2


def test_session_reviews_keeps_every_review_so_a_clean_read_is_visible(
    analytics_con: duckdb.DuckDBPyConnection,
) -> None:
    s0, s1 = SESSION_IDS
    rows = analytics_con.execute(
        "SELECT session_id, findings, dropped, dropped_reasons FROM session_reviews "
        "ORDER BY reviewed_at, session_id"
    ).fetchall()
    assert rows == [
        (s0, 1, 1, '{"quote_not_found": 1}'),
        (s0, 2, 0, "{}"),
        (s1, 0, 0, "{}"),
    ]
    # Session two was read and nothing was found: a review row and no finding.
    clean = analytics_con.execute(
        "SELECT r.session_id FROM session_reviews r ANTI JOIN session_findings f USING (session_id)"
    ).fetchall()
    assert clean == [(s1,)]


def test_macros_skip_when_views_missing(corpus_root: Path) -> None:
    con = duckdb.connect()
    register(con, corpus_root)  # fresh corpus: no analytics parquets
    register_analytics_macros(con, set())
    with pytest.raises(duckdb.CatalogException):
        con.execute("SELECT * FROM work_mix(30)")
    con.close()


def test_analytics_macro_signatures_match_ddl() -> None:
    """Drift catcher: DDL-parsed signatures equal the static catalog."""
    source = inspect.getsource(analytics_mod.register_analytics_macros)
    pattern = re.compile(
        r"CREATE\s+OR\s+REPLACE\s+MACRO\s+(\w+)\s*\(([^)]*)\)",
        re.IGNORECASE,
    )
    parsed: dict[str, tuple[str, ...]] = {}
    for match in pattern.finditer(source):
        name = match.group(1)
        raw_args = match.group(2).strip()
        args: tuple[str, ...] = (
            tuple(arg.strip() for arg in raw_args.split(",")) if raw_args else ()
        )
        parsed[name] = args
    assert parsed == ANALYTICS_MACRO_SIGNATURES


def test_analytics_view_schema_matches_describe(
    analytics_con: duckdb.DuckDBPyConnection,
) -> None:
    """``ANALYTICS_VIEW_SCHEMA`` equals DESCRIBE, column for column and in order.

    ``atif-sql schema`` prints this catalog for the analytics views, so a
    column added, dropped or retyped in the DDL must fail here rather than
    reach an agent as a wrong schema.
    """
    assert set(ANALYTICS_VIEW_SCHEMA) == set(ANALYTICS_VIEW_NAMES)
    for view, expected in ANALYTICS_VIEW_SCHEMA.items():
        got = tuple(
            (str(r[0]), str(r[1])) for r in analytics_con.execute(f"DESCRIBE {view}").fetchall()
        )
        assert got == expected, f"ANALYTICS_VIEW_SCHEMA[{view!r}] diverges: {got}"


def test_removed_analytics_surfaces_stay_unbound(corpus_root: Path) -> None:
    """A corpus still holding the cut pipelines' parquets binds none of them.

    The live corpora keep ``message_trajectory/`` and the structural files
    until an operator deletes them, so registration must ignore them rather
    than resurrect a view the catalog no longer lists.
    """
    _populate_analytics(corpus_root)
    a = corpus_root / "analytics"
    scratch = duckdb.connect()
    _write_parquet(
        scratch,
        "SELECT 's' AS session_id, 'u-1' AS curr_uuid",
        a / "message_trajectory" / "part-1.parquet",
    )
    _write_parquet(scratch, "SELECT 'u-1' AS uuid, 0 AS cluster_id", a / "clusters.parquet")
    _write_parquet(scratch, "SELECT 0 AS cluster_id, 't' AS term", a / "cluster_terms.parquet")
    _write_parquet(
        scratch, "SELECT 's' AS session_id, 0 AS community_id", a / "session_communities.parquet"
    )
    scratch.close()
    con = duckdb.connect()
    register(con, corpus_root)
    names = {str(r[0]) for r in con.execute("SELECT view_name FROM duckdb_views()").fetchall()} | {
        str(r[0]) for r in con.execute("SELECT function_name FROM duckdb_functions()").fetchall()
    }
    for removed in (
        "message_trajectory",
        "message_clusters",
        "cluster_terms",
        "session_communities",
        "community_profile",
        "autonomy_trend",
        "success_rate_by_work",
        "sentiment_arc",
        "cluster_top_terms",
        "community_top_topics",
    ):
        assert removed not in names, f"{removed} is still registered"
    con.close()


def test_an_every_corpus_registration_reads_every_corpus_analytics(tmp_path: Path) -> None:
    """``query --all-corpora`` covers the analytics views as it covers the transcripts."""
    from duck_fixtures import build_corpus

    from atif_duck.infrastructure.lake import (
        LakeCorpus,
        LakeLayout,
        LakeReader,
        attach_lake_for_query,
        rebuild_lake,
    )

    first = build_corpus(tmp_path / "first")
    second = build_corpus(tmp_path / "second")
    _populate_analytics(first)
    _populate_analytics(second)
    layout = LakeLayout(tmp_path / "lake")
    rebuild_lake(
        layout,
        [LakeCorpus(root=first, agent="claude-code"), LakeCorpus(root=second, agent="claude-code")],
    )
    views = sorted(_ANALYTICS_SOURCE_VIEWS)

    def counts(*, every_corpus: bool) -> dict[str, int]:
        con = duckdb.connect()
        attached = attach_lake_for_query(con, layout, corpus_root=first, all_corpora=every_corpus)
        assert isinstance(attached, LakeReader), attached
        register(con, first, lake=attached, skip_vss=True)
        out: dict[str, int] = {}
        for view in views:
            row = con.execute(f"SELECT count(*) FROM {view}").fetchone()  # nosec B608 - view names are module constants
            assert row is not None
            out[view] = int(row[0])
        con.close()
        return out

    one, every = counts(every_corpus=False), counts(every_corpus=True)
    assert all(one[view] > 0 for view in views)
    assert every == {view: 2 * n for view, n in one.items()}

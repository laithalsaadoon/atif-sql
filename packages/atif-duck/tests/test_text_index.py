# SPDX-License-Identifier: Apache-2.0

"""The text index's writers, over a lake built from synthetic sessions.

The SQL that fills the dataset is held to the pure passage rule by running
both over the same texts (``test_text_passages.py`` holds the rule itself).
Then every writer: a build inside a rebuilt lake, the sink's catch-up after
each batch, a failure that leaves the index behind and the lake write intact,
a missing extension, a stale identity, compaction, and verify. What is stored
is read straight from the dataset; ``test_search_text.py`` covers the macro
that ranks it.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import duckdb
import pytest
from duck_fixtures import AUDIT_RULES
from text_fixtures import DEFAULT_START, Call, Turn, stored_passages, write_session

from atif_duck.domain import text_index as domain
from atif_duck.domain.find_text import ARGUMENTS_TEXT_SQL, FIND_SURFACES, RESULT_TEXT_SQL
from atif_duck.domain.sql_literal import sql_literal
from atif_duck.domain.text_index import (
    DEFAULT_RESULT_CHARS,
    NO_KIND,
    PASSAGE_CHARS,
    STATE_BEHIND,
    STATE_EXTENSION_MISSING,
    STATE_NO_INDEX,
    STATE_READY,
    result_passages,
    windows,
)
from atif_duck.infrastructure import text_index as infra
from atif_duck.infrastructure.lake import (
    DuckLakeSessionSink,
    LakeCorpus,
    LakeLayout,
    LakeReader,
    attach_lake_for_query,
    compact_lake,
    rebuild_lake,
    verify_lake,
)
from atif_duck.infrastructure.registry import register
from atif_duck.infrastructure.text_index import (
    OUTCOME_BEHIND,
    OUTCOME_CURRENT,
    OUTCOME_EXTENSION_MISSING,
    OUTCOME_NO_LAKE,
    TextIndexConfig,
    TextIndexLayout,
    compact_text_index_locked,
    read_state,
    sync_text_index,
    text_index_status,
    verify_text_index,
)

CONFIG = TextIndexConfig(author_prefix_rules=AUDIT_RULES)

SESSION_A = "aaaaaaaa-0000-4000-8000-000000000001"
SESSION_B = "bbbbbbbb-0000-4000-8000-000000000002"
SESSION_C = "cccccccc-0000-4000-8000-000000000003"

#: Text with characters that are more than one byte, more than one UTF-16
#: unit, and more than one code point a glyph: what a length rule gets wrong.
_ODD = "naïve café 👨‍👩‍👧 é 中文 "


def _turns_a() -> list[Turn]:
    return [
        Turn("Please look at why the heron exporter drops rows.", source="user"),
        Turn(
            "Reading the exporter.",
            calls=(
                Call(
                    "Bash",
                    {"command": "grep -rn heron_export src/", "description": "find the exporter"},
                    "src/export/heron.py:42: def heron_export(rows):",
                ),
            ),
        ),
        Turn("The exporter skipped rows whose timestamp was null."),
    ]


def _turns_b() -> list[Turn]:
    return [
        Turn("Set up the quartz scheduler.", source="user"),
        Turn("The quartz scheduler now runs every ten minutes."),
    ]


def _corpus(root: Path) -> LakeCorpus:
    write_session(root, SESSION_A, _turns_a())
    write_session(root, SESSION_B, _turns_b(), start=DEFAULT_START + timedelta(days=1))
    return LakeCorpus(root=root, agent="claude-code")


def _lake(tmp_path: Path, *corpora: LakeCorpus, config: TextIndexConfig = CONFIG) -> LakeLayout:
    layout = LakeLayout(tmp_path / "lake")
    rebuild_lake(layout, list(corpora), text_index=config)
    return layout


def _sink(layout: LakeLayout, config: TextIndexConfig | None = CONFIG) -> DuckLakeSessionSink:
    return DuckLakeSessionSink(layout, text_index=config)


def _sync(sink: DuckLakeSessionSink, corpus: LakeCorpus, *session_ids: str) -> None:
    sink.sync_sessions(corpus_root=corpus.root, agent=corpus.agent, session_ids=list(session_ids))


def _attached(layout: LakeLayout, corpus_root: Path) -> duckdb.DuckDBPyConnection:
    """A connection with the published lake attached, as a reading command has it."""
    con = duckdb.connect()
    reader = attach_lake_for_query(con, layout, corpus_root=corpus_root, all_corpora=False)
    assert isinstance(reader, LakeReader), reader
    return con


def _fragments(layout: LakeLayout) -> int:
    """How many fragments the dataset's current version reads."""
    con = duckdb.connect()
    try:
        con.execute("LOAD lance")
        dataset = sql_literal(str(TextIndexLayout.under(layout.root).dataset_path))
        row = con.execute(
            f"SELECT count(DISTINCT _fragid) FROM (SELECT _rowid >> 32 AS _fragid FROM {dataset})"
        ).fetchone()
    finally:
        con.close()
    assert row is not None
    return int(row[0])


def _says(layout: LakeLayout, word: str) -> list[tuple[str, str, int]]:
    """``(corpus, session, step)`` of every stored passage whose text holds ``word``."""
    return sorted(
        {(row[0], row[1], row[2]) for row in stored_passages(layout) if word in row[6].lower()}
    )


# ---------------------------------------------------------------------------
# The SQL that fills the dataset is the rule
# ---------------------------------------------------------------------------


def _expected_passages(
    layout: LakeLayout, corpus: LakeCorpus, result_chars: int
) -> list[tuple[Any, ...]]:
    """The passages the pure rule makes from the texts the lake holds."""
    con = duckdb.connect()
    reader = attach_lake_for_query(con, layout, corpus_root=corpus.root, all_corpora=False)
    assert isinstance(reader, LakeReader)
    register(con, corpus.root, lake=reader, skip_vss=True, author_prefix_rules=AUDIT_RULES)
    message, arguments, results = FIND_SURFACES
    # The kind the catalog's view gives each session; none is the empty string.
    kinds: dict[str, str] = dict(
        con.execute("SELECT session_id, kind FROM session_outcomes").fetchall()
    )
    rows: list[tuple[Any, ...]] = []
    for session_id, step_id, ts, source, body in con.execute(
        "SELECT session_id, step_id, ts, source, message FROM steps"
    ).fetchall():
        rows.extend(
            (
                corpus.name,
                session_id,
                step_id,
                message,
                None,
                part,
                text,
                ts,
                source,
                kinds.get(session_id, NO_KIND),
            )
            for part, text in enumerate(windows(body or ""))
        )
    for session_id, step_id, ts, tool_name, body in con.execute(
        f"SELECT session_id, step_id, ts, tool_name, {ARGUMENTS_TEXT_SQL} FROM tool_calls"
    ).fetchall():
        rows.extend(
            (
                corpus.name,
                session_id,
                step_id,
                arguments,
                tool_name,
                part,
                text,
                ts,
                "agent",
                kinds.get(session_id, NO_KIND),
            )
            for part, text in enumerate(windows(body or ""))
        )
    for session_id, step_id, ts, body in con.execute(
        f"SELECT session_id, step_id, ts, {RESULT_TEXT_SQL} FROM tool_results"
    ).fetchall():
        rows.extend(
            (
                corpus.name,
                session_id,
                step_id,
                results,
                None,
                part,
                text,
                ts,
                "agent",
                kinds.get(session_id, NO_KIND),
            )
            for part, text in enumerate(result_passages(body or "", result_chars))
        )
    con.close()
    return sorted(rows, key=repr)


class TestTheWriterFollowsTheRule:
    @pytest.mark.parametrize("result_chars", [DEFAULT_RESULT_CHARS, 0, 5000, 7])
    def test_stored_passages_are_the_rules_passages(
        self, tmp_path: Path, result_chars: int
    ) -> None:
        corpus_root = tmp_path / "corpus"
        long_message = (_ODD + "alpha beta gamma. ") * 220
        long_result = "".join(f"{_ODD}line {n} of the build log\n" for n in range(400))
        write_session(
            corpus_root,
            SESSION_A,
            [
                Turn("short ask", source="user"),
                Turn(
                    long_message,
                    calls=(
                        Call(
                            "Write",
                            {
                                "file_path": "notes/plan.md",
                                "content": "x" * 4100 + _ODD,
                                "options": {"mode": "w", "tags": ["a", "b"]},
                            },
                            long_result,
                        ),
                        Call("Bash", {"command": "true"}, ""),
                    ),
                ),
                Turn(""),
            ],
        )
        # One session of each other kind, so the stored kind is held to the view's.
        write_session(
            corpus_root,
            SESSION_B,
            [
                Turn("Audit this turn for integrity. Transcript: ...", source="user"),
                Turn('{"ok": true}'),
            ],
        )
        write_session(
            corpus_root,
            SESSION_C,
            [
                Turn("first ask", source="user"),
                Turn("done"),
                Turn("second ask", source="user"),
            ],
        )
        corpus = LakeCorpus(root=corpus_root, agent="claude-code")
        config = TextIndexConfig(result_chars=result_chars, author_prefix_rules=AUDIT_RULES)
        layout = _lake(tmp_path, corpus, config=config)
        stored = stored_passages(layout)
        assert stored == _expected_passages(layout, corpus, result_chars)
        assert {(row[1], row[9]) for row in stored} == {
            (SESSION_A, "one_shot_job"),
            (SESSION_B, "turn_audit"),
            (SESSION_C, "interactive"),
        }
        surfaces = {row[3] for row in stored}
        assert surfaces == set(FIND_SURFACES)
        assert max(len(row[6]) for row in stored) == PASSAGE_CHARS
        assert all(row[6] for row in stored), "an empty text made a passage"
        assert verify_text_index(layout, config).clean


# ---------------------------------------------------------------------------
# Build, catch up, fall behind, catch up again
# ---------------------------------------------------------------------------


class TestRebuild:
    def test_a_rebuild_builds_the_index_inside_the_new_root(self, tmp_path: Path) -> None:
        corpus = _corpus(tmp_path / "corpus")
        layout = LakeLayout(tmp_path / "lake")
        report = rebuild_lake(layout, [corpus], text_index=CONFIG)
        assert report.text_index is not None
        assert report.text_index.state == OUTCOME_CURRENT
        assert report.text_index.rebuilt
        text = TextIndexLayout.under(layout.root)
        assert text.exists()
        assert sorted(p.name for p in layout.root.iterdir() if p.name.startswith("text")) == [
            "text"
        ]
        state = read_state(text)
        assert state is not None
        assert state.passages == {"corpus": report.text_index.passages}
        status = text_index_status(layout, CONFIG)
        assert status.state == STATE_READY
        assert status.snapshot_id == status.lake_snapshot_id
        assert {session for _, session, _ in _says(layout, "quartz")} == {SESSION_B}

    def test_without_a_configuration_the_lake_has_no_index(self, tmp_path: Path) -> None:
        corpus = _corpus(tmp_path / "corpus")
        layout = LakeLayout(tmp_path / "lake")
        assert rebuild_lake(layout, [corpus]).text_index is None
        assert not TextIndexLayout.under(layout.root).text_dir.exists()
        assert text_index_status(layout, CONFIG).state == STATE_NO_INDEX
        # The first sync that carries one builds it from the lake.
        outcome = sync_text_index(layout, CONFIG)
        assert (outcome.state, outcome.rebuilt) == (OUTCOME_CURRENT, True)
        assert text_index_status(layout, CONFIG).state == STATE_READY

    def test_a_second_rebuild_replaces_the_index_with_the_lake(self, tmp_path: Path) -> None:
        corpus = _corpus(tmp_path / "corpus")
        layout = _lake(tmp_path, corpus)
        first = stored_passages(layout)
        write_session(corpus.root, SESSION_C, [Turn("A walrus ate the migration notes.")])
        rebuild_lake(layout, [corpus], text_index=CONFIG)
        second = stored_passages(layout)
        assert len(second) == len(first) + 1
        assert verify_text_index(layout, CONFIG).clean

    def test_no_lake_is_an_outcome_not_an_error(self, tmp_path: Path) -> None:
        outcome = sync_text_index(LakeLayout(tmp_path / "lake"), CONFIG)
        assert outcome.state == OUTCOME_NO_LAKE
        assert text_index_status(LakeLayout(tmp_path / "lake"), CONFIG).state == STATE_NO_INDEX


class TestSinkKeepsItCurrent:
    def test_a_synced_session_is_replaced_and_the_others_left(self, tmp_path: Path) -> None:
        corpus = _corpus(tmp_path / "corpus")
        layout = _lake(tmp_path, corpus)
        untouched = [row for row in stored_passages(layout) if row[1] == SESSION_B]
        assert _says(layout, "heron")
        write_session(corpus.root, SESSION_A, [Turn("The pelican importer now validates rows.")])
        sink = _sink(layout)
        _sync(sink, corpus, SESSION_A)
        assert sink.text_outcome is not None
        assert (sink.text_outcome.state, sink.text_outcome.sessions) == (OUTCOME_CURRENT, 1)
        assert not sink.text_outcome.rebuilt
        assert _says(layout, "heron") == []
        assert _says(layout, "pelican") == [("corpus", SESSION_A, 1)]
        assert [row for row in stored_passages(layout) if row[1] == SESSION_B] == untouched
        assert text_index_status(layout, CONFIG).state == STATE_READY
        assert verify_text_index(layout, CONFIG).clean

    def test_incremental_syncs_leave_what_a_rebuild_would(self, tmp_path: Path) -> None:
        corpus = _corpus(tmp_path / "corpus")
        layout = _lake(tmp_path, corpus)
        sink = _sink(layout)
        write_session(corpus.root, SESSION_A, [*_turns_a(), Turn("One more step about ospreys.")])
        _sync(sink, corpus, SESSION_A)
        write_session(corpus.root, SESSION_C, [Turn("A new session about ibis nests.")])
        _sync(sink, corpus, SESSION_C)
        write_session(corpus.root, SESSION_B, [Turn("Rewritten: the quartz job was removed.")])
        _sync(sink, corpus, SESSION_B, SESSION_C)
        incremental = stored_passages(layout)
        fresh = LakeLayout(tmp_path / "fresh")
        rebuild_lake(fresh, [corpus], text_index=CONFIG)
        assert incremental == stored_passages(fresh)

    def test_a_corpus_the_lake_loads_whole_is_indexed_whole(self, tmp_path: Path) -> None:
        first = _corpus(tmp_path / "corpus")
        layout = _lake(tmp_path, first)
        second = LakeCorpus(root=tmp_path / "other", agent="claude-code")
        write_session(second.root, SESSION_C, [Turn("The kestrel cache evicts by age.")])
        sink = _sink(layout)
        _sync(sink, second, SESSION_C)
        assert sink.text_outcome is not None
        assert sink.text_outcome.corpora_loaded == 1
        state = read_state(TextIndexLayout.under(layout.root))
        assert state is not None
        assert sorted(state.corpora) == ["corpus", "other"]
        assert _says(layout, "kestrel") == [("other", SESSION_C, 1)]
        assert state.passages["other"] == 1
        assert verify_text_index(layout, CONFIG).clean

    def test_a_sink_without_a_configuration_leaves_the_index_behind(self, tmp_path: Path) -> None:
        corpus = _corpus(tmp_path / "corpus")
        layout = _lake(tmp_path, corpus)
        write_session(corpus.root, SESSION_A, [Turn("Only the lake hears about gannets.")])
        sink = _sink(layout, None)
        _sync(sink, corpus, SESSION_A)
        assert sink.text_outcome is None
        assert text_index_status(layout, CONFIG).state == STATE_BEHIND
        report = verify_text_index(layout, CONFIG)
        assert report.state == STATE_BEHIND
        assert [m.session_id for m in report.mismatches] == [SESSION_A]
        assert sync_text_index(layout, CONFIG).sessions == 1
        assert verify_text_index(layout, CONFIG).clean


class TestAFailureNeverFailsTheLakeWrite:
    def test_a_failed_text_write_leaves_the_lake_synced_and_the_index_behind(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        corpus = _corpus(tmp_path / "corpus")
        layout = _lake(tmp_path, corpus)
        before = read_state(TextIndexLayout.under(layout.root))

        def broken(_rules: object) -> str:
            return "INSERT INTO no_such_table SELECT 1"

        monkeypatch.setattr(infra, "insert_sessions_sql", broken)
        write_session(corpus.root, SESSION_A, [Turn("The lake write about puffins lands.")])
        write_session(corpus.root, SESSION_B, [Turn("And one about petrels.")])
        sink = _sink(layout)
        _sync(sink, corpus, SESSION_A)
        assert sink.writes == 1
        assert sink.text_outcome is not None
        assert sink.text_outcome.state == OUTCOME_BEHIND
        assert "no_such_table" in (sink.text_outcome.error or "")
        assert "next materialize" in sink.text_outcome.summary()
        assert verify_lake(layout).clean is False  # SESSION_B is not synced yet
        # The rest of the pass leaves the index alone and still writes the lake.
        _sync(sink, corpus, SESSION_B)
        assert sink.writes == 2
        assert verify_lake(layout).clean
        assert read_state(TextIndexLayout.under(layout.root)) == before
        assert text_index_status(layout, CONFIG).state == STATE_BEHIND

        monkeypatch.undo()
        outcome = sync_text_index(layout, CONFIG)
        assert (outcome.state, outcome.sessions) == (OUTCOME_CURRENT, 2)
        assert _says(layout, "puffins") == [("corpus", SESSION_A, 1)]
        assert _says(layout, "petrels") == [("corpus", SESSION_B, 1)]
        assert verify_text_index(layout, CONFIG).clean

    def test_an_error_outside_duckdb_is_recorded_too(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        corpus = _corpus(tmp_path / "corpus")
        layout = _lake(tmp_path, corpus)

        def explode(*_: object, **__: object) -> None:
            problem = "planted"
            raise ValueError(problem)

        monkeypatch.setattr(infra, "sync_text_index_locked", explode)
        sink = _sink(layout)
        _sync(sink, corpus, SESSION_A)
        assert sink.writes == 1
        assert sink.text_outcome is not None
        assert (sink.text_outcome.state, sink.text_outcome.error) == (OUTCOME_BEHIND, "planted")


class TestWithoutTheExtension:
    @pytest.fixture
    def no_lance(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from atif_duck.infrastructure import registry

        def absent(_con: object) -> bool:
            return False

        monkeypatch.setattr(infra, "lance_extension_installed", absent)
        monkeypatch.setattr(registry, "lance_extension_installed", absent)

    @pytest.mark.usefixtures("no_lance")
    def test_the_lake_is_built_and_synced_and_the_reports_say_what_is_missing(
        self, tmp_path: Path
    ) -> None:
        corpus = _corpus(tmp_path / "corpus")
        layout = LakeLayout(tmp_path / "lake")
        report = rebuild_lake(layout, [corpus], text_index=CONFIG)
        assert report.text_index is not None
        assert report.text_index.state == OUTCOME_EXTENSION_MISSING
        assert "lake rebuild" in report.text_index.summary()
        assert not TextIndexLayout.under(layout.root).text_dir.exists()
        sink = _sink(layout)
        _sync(sink, corpus, SESSION_A)
        assert sink.writes == 1
        assert sink.text_outcome is not None
        assert sink.text_outcome.state == OUTCOME_EXTENSION_MISSING
        assert verify_lake(layout).clean
        status = text_index_status(layout, CONFIG)
        assert status.state == STATE_EXTENSION_MISSING
        assert status.extension_installed is False
        assert verify_text_index(layout, CONFIG).state == STATE_EXTENSION_MISSING
        assert compact_lake(layout, text_index=CONFIG).text_index is not None

    def test_a_connection_with_the_lake_attached_can_tell_the_index_is_behind(
        self, tmp_path: Path
    ) -> None:
        corpus = _corpus(tmp_path / "corpus")
        layout = _lake(tmp_path, corpus)
        assert infra.text_index_lag(_attached(layout, corpus.root), layout.root, CONFIG) is None
        write_session(corpus.root, SESSION_A, [Turn("The lake moves on without the index.")])
        _sync(_sink(layout, None), corpus, SESSION_A)
        lag = infra.text_index_lag(_attached(layout, corpus.root), layout.root, CONFIG)
        assert lag is not None
        assert "behind the lake" in lag
        other = TextIndexConfig(result_chars=9, author_prefix_rules=AUDIT_RULES)
        lag = infra.text_index_lag(_attached(layout, corpus.root), layout.root, other)
        assert lag is not None
        assert "other index settings" in lag


class TestStaleIdentity:
    def test_another_version_is_behind_and_the_next_sync_rebuilds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        corpus = _corpus(tmp_path / "corpus")
        layout = _lake(tmp_path, corpus)
        monkeypatch.setattr(domain, "TEXT_INDEX_VERSION", domain.TEXT_INDEX_VERSION + 1)
        status = text_index_status(layout, CONFIG)
        assert status.state == STATE_BEHIND
        assert "rebuilds" in status.note
        sink = _sink(layout)
        _sync(sink, corpus, SESSION_A)
        assert sink.text_outcome is not None
        assert sink.text_outcome.rebuilt
        assert text_index_status(layout, CONFIG).state == STATE_READY

    def test_another_result_cap_rebuilds_with_it(self, tmp_path: Path) -> None:
        corpus_root = tmp_path / "corpus"
        write_session(
            corpus_root,
            SESSION_A,
            [Turn("Run it.", calls=(Call("Bash", {"command": "make"}, "m" * 9000),))],
        )
        corpus = LakeCorpus(root=corpus_root, agent="claude-code")
        layout = _lake(tmp_path, corpus)
        capped = [row for row in stored_passages(layout) if row[3] == "results"]
        assert [len(row[6]) for row in capped] == [2000]
        whole = TextIndexConfig(result_chars=0, author_prefix_rules=AUDIT_RULES)
        assert text_index_status(layout, whole).state == STATE_BEHIND
        assert sync_text_index(layout, whole).rebuilt
        results = [row for row in stored_passages(layout) if row[3] == "results"]
        assert sorted(len(row[6]) for row in results) == sorted(
            len(piece) for piece in windows("m" * 9000)
        )
        assert len(results) == 6
        state = read_state(TextIndexLayout.under(layout.root))
        assert state is not None
        assert state.identity.result_chars == 0


class TestCompactAndVerify:
    def test_compact_keeps_the_index_current_across_expired_snapshots(self, tmp_path: Path) -> None:
        corpus = _corpus(tmp_path / "corpus")
        layout = _lake(tmp_path, corpus)
        sink = _sink(layout)
        for round_number in range(3):
            write_session(
                corpus.root, SESSION_A, [Turn(f"Round {round_number} about the cormorant queue.")]
            )
            _sync(sink, corpus, SESSION_A)
        before = stored_passages(layout)
        fragments_before = _fragments(layout)
        assert fragments_before > 1
        report = compact_lake(layout, expire_older_than_days=0, text_index=CONFIG)
        # The index's deltas are merged before the fragments are compacted, so
        # this run folds the fragments the syncs left, not the next one.
        assert _fragments(layout) == 1
        assert report.snapshots_after < report.snapshots_before
        assert report.text_index is not None
        assert report.text_index.state == OUTCOME_CURRENT, report.text_index.error
        # The lake's file work added snapshots and expired the old ones; the
        # index is stamped at the newest, so it has nothing to reload.
        status = text_index_status(layout, CONFIG)
        assert status.state == STATE_READY
        assert stored_passages(layout) == before
        assert sync_text_index(layout, CONFIG).corpora_loaded == 0
        assert _says(layout, "cormorant") == [("corpus", SESSION_A, 1)]
        assert verify_text_index(layout, CONFIG).clean

    def test_compact_catches_a_lagging_index_up_first(self, tmp_path: Path) -> None:
        corpus = _corpus(tmp_path / "corpus")
        layout = _lake(tmp_path, corpus)
        write_session(corpus.root, SESSION_A, [Turn("Skuas were mentioned once.")])
        _sync(_sink(layout, None), corpus, SESSION_A)
        assert text_index_status(layout, CONFIG).state == STATE_BEHIND
        compact_lake(layout, text_index=CONFIG)
        assert text_index_status(layout, CONFIG).state == STATE_READY
        assert verify_text_index(layout, CONFIG).clean

    def test_compacting_without_an_index_is_reported(self, tmp_path: Path) -> None:
        corpus = _corpus(tmp_path / "corpus")
        layout = LakeLayout(tmp_path / "lake")
        rebuild_lake(layout, [corpus])
        outcome = compact_text_index_locked(layout, CONFIG)
        assert (outcome.state, outcome.error) == (OUTCOME_BEHIND, "no text index to compact")

    def test_verify_names_a_session_whose_passages_differ(self, tmp_path: Path) -> None:
        corpus = _corpus(tmp_path / "corpus")
        layout = _lake(tmp_path, corpus)
        text = TextIndexLayout.under(layout.root)
        con = duckdb.connect()
        con.execute("LOAD lance")
        con.execute(f"ATTACH '{text.text_dir}' AS tampered (TYPE LANCE)")
        con.execute(
            "DELETE FROM tampered.main.passages WHERE session_id = ? AND step_id = 3", [SESSION_A]
        )
        con.close()
        report = verify_text_index(layout, CONFIG)
        assert report.state == STATE_READY
        assert not report.clean
        assert [(m.session_id, m.lake_passages - m.stored_passages) for m in report.mismatches] == [
            (SESSION_A, 1)
        ]
        assert report.corpora == (("corpus", 2),)

    def test_verify_has_nothing_to_compare_without_an_index(self, tmp_path: Path) -> None:
        corpus = _corpus(tmp_path / "corpus")
        layout = LakeLayout(tmp_path / "lake")
        rebuild_lake(layout, [corpus])
        report = verify_text_index(layout, CONFIG)
        assert (report.state, report.compared, report.clean) == (STATE_NO_INDEX, False, True)

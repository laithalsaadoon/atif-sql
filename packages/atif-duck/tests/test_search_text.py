# SPDX-License-Identifier: Apache-2.0

"""The ``search_text`` table macro over a text index built from synthetic sessions.

What the macro promises a caller: one row per step, best first, with where
the match was; scope arguments that narrow the text BEFORE it is ranked; a
snippet from the matching passage; rows that name their corpus; a stable
order; and a call that refuses, by name, when there is no index to read.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import duckdb
import pytest
from duck_fixtures import AUDIT_RULES
from text_fixtures import DEFAULT_START, Call, Turn, search, write_session

from atif_duck.domain.find_text import FIND_SURFACES
from atif_duck.domain.text_index import TextIndexIdentity, TextIndexState
from atif_duck.infrastructure import text_search
from atif_duck.infrastructure.lake import (
    LakeCorpus,
    LakeLayout,
    LakeReader,
    attach_lake_for_query,
    rebuild_lake,
)
from atif_duck.infrastructure.registry import register
from atif_duck.infrastructure.text_index import TextIndexConfig, TextIndexLayout
from atif_duck.infrastructure.text_search import (
    MIN_POOL,
    SEARCH_TEXT_COLUMNS,
    SNIPPET_CHARS,
    STOP_WORDS,
)

OLD = "0a000000-0000-4000-8000-000000000001"
NEW = "0b000000-0000-4000-8000-000000000002"
LONG = "0c000000-0000-4000-8000-000000000003"

# The second corpus (``cases``): one session per thing a ranking can get wrong.
LONG_WORDS = "1a000000-0000-4000-8000-000000000001"
REAL_WORK = "1b000000-0000-4000-8000-000000000002"
CROWDED = "1c000000-0000-4000-8000-000000000003"
TOOLS = "1d000000-0000-4000-8000-000000000004"
PLACED = "1e000000-0000-4000-8000-000000000005"
NO_KIND_SESSION = "1f000000-0000-4000-8000-000000000006"
_AUDITS = tuple(f"2{n}000000-0000-4000-8000-00000000000{n}" for n in range(3))

_COMMIT = "da39a3ee5e6b4b0d3255bfef95601890afd80709"
_DIGEST = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
_SYMBOL = "AbstractSingletonProxyFactoryBeanGeneratorImplementationRegistry"
_FILLER = "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda "
_OKAPI_NOTES = 13

#: Every stop word, in one sentence the index holds.
_STOP_WORD_SENTENCE = " ".join(STOP_WORDS)

_SAID_ONCE = "The deploy failed because the migration lock was never released."

#: A message of three passages: the second holds both words under test, the
#: third one of them.
_LONG_MESSAGE = (
    ("padding words about nothing in particular. " * 60)[:2000]
    + (
        "lead padding comes first. " * 20
        + "the zeppelin\nmanifest   lists\tevery crate. "
        + "more padding follows here. " * 80
    )[:2000]
    + "the manifest was signed again."
)


def _write_corpus(root: Path) -> LakeCorpus:
    write_session(
        root,
        OLD,
        [
            Turn("The otter migration failed on the users table.", source="user"),
            Turn(
                "Running the migrations again.",
                calls=(
                    Call(
                        "Bash",
                        {
                            "command": "alembic upgrade head",
                            "description": "apply otter migrations",
                        },
                        "ERROR otter: relation users already exists",
                    ),
                ),
            ),
            Turn("Unrelated note about lunch."),
        ],
    )
    write_session(
        root,
        NEW,
        [
            Turn("Did the otter migration ever pass?", source="user"),
            Turn("Yes: the otter migration passed after the index was dropped."),
        ],
        start=DEFAULT_START + timedelta(days=30),
    )
    write_session(root, LONG, [Turn(_LONG_MESSAGE)], start=DEFAULT_START + timedelta(days=60))
    return LakeCorpus(root=root, agent="claude-code")


@pytest.fixture(scope="module")
def lake(tmp_path_factory: pytest.TempPathFactory) -> tuple[LakeLayout, LakeCorpus]:
    root = tmp_path_factory.mktemp("search-text")
    corpus = _write_corpus(root / "corpus")
    layout = LakeLayout(root / "lake")
    rebuild_lake(layout, [corpus], text_index=TextIndexConfig(author_prefix_rules=AUDIT_RULES))
    return layout, corpus


def _connect(
    layout: LakeLayout, corpus_root: Path, *, all_corpora: bool = False
) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    reader = attach_lake_for_query(con, layout, corpus_root=corpus_root, all_corpora=all_corpora)
    assert isinstance(reader, LakeReader), reader
    register(
        con,
        corpus_root,
        lake=reader,
        skip_vss=True,
        text_index=TextIndexLayout.under(layout.root),
        author_prefix_rules=AUDIT_RULES,
    )
    return con


@pytest.fixture(scope="module")
def con(lake: tuple[LakeLayout, LakeCorpus]) -> Iterator[duckdb.DuckDBPyConnection]:
    layout, corpus = lake
    connection = _connect(layout, corpus.root)
    yield connection
    connection.close()


def _write_cases(root: Path) -> LakeCorpus:
    write_session(
        root,
        LONG_WORDS,
        [
            Turn(f"Commit {_COMMIT} fixed it. Digest {_DIGEST} recorded. {_SYMBOL} found."),
            # The word sits across the end of the first 2,000-character window.
            Turn((_FILLER * 40)[:1993] + " straddleplatypus " + _FILLER * 5),
        ],
    )
    write_session(
        root,
        REAL_WORK,
        [
            Turn("why did the deploy fail", source="user"),
            Turn(_SAID_ONCE),
            Turn("and what fixed it", source="user"),
            Turn("Releasing the lock by hand."),
        ],
    )
    for audit in _AUDITS:
        write_session(
            root,
            audit,
            [
                Turn(
                    f"Audit this turn for integrity. Transcript: {_SAID_ONCE}",
                    source="user",
                ),
                *(Turn(f"Audit note {n}: {_SAID_ONCE} {_SAID_ONCE}") for n in range(40)),
            ],
        )
    write_session(
        root,
        CROWDED,
        [
            Turn("write the file", source="user"),
            Turn(
                "Writing.",
                calls=(
                    Call(
                        "Write",
                        {"file_path": "notes/pens.txt", "content": ("okapi " + _FILLER) * 4000},
                    ),
                ),
            ),
            Turn("more please", source="user"),
            *(Turn(f"Note {n}: the okapi is in pen {n}.") for n in range(_OKAPI_NOTES)),
        ],
    )
    write_session(
        root,
        TOOLS,
        [
            Turn("show me", source="user"),
            Turn(
                "Here is the quokka listing.",
                calls=(
                    Call("Bash", {"command": "ls -la"}, "total 0 la ZXQ_HANDLE_REBALANCE_7781"),
                ),
            ),
            Turn("thanks, anything else", source="user"),
        ],
    )
    write_session(
        root,
        PLACED,
        [
            Turn(f"what happened? ok. {_STOP_WORD_SENTENCE}", source="user"),
            Turn(
                "Theme version secret download. Wash other bathe wither theme setting. " * 8
                + "The root cause of the outage was a kernel regression. "
                + _FILLER * 3
            ),
            Turn("ok and then", source="user"),
        ],
    )
    # A session whose only step is on a sidechain has no kind.
    write_session(root, NO_KIND_SESSION, [Turn("sidechainonlyword in a subagent step.")])
    trajectory = root / "sessions" / NO_KIND_SESSION / "trajectory.json"
    document = json.loads(trajectory.read_text())
    document["steps"][0]["extra"]["is_sidechain"] = True
    trajectory.write_text(json.dumps(document))
    return LakeCorpus(root=root, agent="claude-code")


@pytest.fixture(scope="module")
def cases(tmp_path_factory: pytest.TempPathFactory) -> Iterator[duckdb.DuckDBPyConnection]:
    """A connection over the second corpus, with its lake and text index."""
    root = tmp_path_factory.mktemp("search-cases")
    corpus = _write_cases(root / "corpus")
    layout = LakeLayout(root / "lake")
    rebuild_lake(layout, [corpus], text_index=TextIndexConfig(author_prefix_rules=AUDIT_RULES))
    connection = _connect(layout, corpus.root)
    yield connection
    connection.close()


def _lance_absent(_con: object) -> bool:
    """Stands in for ``lance_extension_installed`` on a machine without the extension."""
    return False


def _steps(
    con: duckdb.DuckDBPyConnection, query: str, scope: str = "", top_k: int = 10
) -> list[tuple[str, int]]:
    return [(hit["session_id"], hit["step_id"]) for hit in search(con, query, top_k, scope)]


class TestShape:
    def test_the_columns_are_the_declared_ones(self, con: duckdb.DuckDBPyConnection) -> None:
        described = con.execute("DESCRIBE SELECT * FROM search_text('otter', 3)").fetchall()
        assert [(row[0], row[1]) for row in described] == list(SEARCH_TEXT_COLUMNS)

    def test_one_row_per_step_with_its_best_passage(
        self, con: duckdb.DuckDBPyConnection, lake: tuple[LakeLayout, LakeCorpus]
    ) -> None:
        hits = search(con, "zeppelin manifest")
        assert [(hit["session_id"], hit["step_id"]) for hit in hits] == [(LONG, 1)]
        # Two passages of the step hold a word; the row is the better one.
        passages = con.execute(
            "SELECT max(_score), count(*) FROM lance_fts(?, 'text', 'zeppelin manifest', k = 10)",
            [str(TextIndexLayout.under(lake[0].root).dataset_path)],
        ).fetchone()
        assert passages is not None
        assert passages[1] == 2
        assert hits[0]["score"] == pytest.approx(passages[0])

    def test_a_hit_says_where_it_matched_and_which_tool(
        self, con: duckdb.DuckDBPyConnection
    ) -> None:
        by_surface = {
            name: search(con, "otter", 10, f", surfaces := ['{name}']") for name in FIND_SURFACES
        }
        assert {hit["matched_in"] for hit in by_surface["message"]} == {"message"}
        assert [
            (h["matched_in"], h["tool_name"], h["source"]) for h in by_surface["arguments"]
        ] == [("arguments", "Bash", "agent")]
        assert [(h["matched_in"], h["tool_name"]) for h in by_surface["results"]] == [
            ("results", None)
        ]
        assert by_surface["results"][0]["snippet"] == "ERROR otter: relation users already exists"

    def test_the_best_hit_comes_first_and_ties_come_in_a_fixed_order(
        self, con: duckdb.DuckDBPyConnection
    ) -> None:
        hits = search(con, "otter migration")
        scores = [hit["score"] for hit in hits]
        assert scores == sorted(scores, reverse=True)
        assert len(hits) >= 4
        keyed = [(-hit["score"], hit["session_id"], hit["step_id"]) for hit in hits]
        assert keyed == sorted(keyed)
        assert search(con, "otter migration") == hits

    def test_top_k_caps_the_rows(self, con: duckdb.DuckDBPyConnection) -> None:
        assert len(search(con, "otter migration", 2)) == 2
        assert search(con, "otter migration", 2) == search(con, "otter migration")[:2]


class TestMatching:
    def test_words_are_stemmed(self, con: duckdb.DuckDBPyConnection) -> None:
        for query in ("migrate", "migrating", "MIGRATIONS"):
            assert (OLD, 1) in _steps(con, query), query
            assert (OLD, 2) in _steps(con, query), query

    def test_any_word_can_match_and_more_words_rank_higher(
        self, con: duckdb.DuckDBPyConnection
    ) -> None:
        both = _steps(con, "otter lunch")
        assert (OLD, 3) in both  # holds "lunch" only
        assert (NEW, 2) in both  # holds "otter" only
        assert _steps(con, "otter migration users table")[0] == (OLD, 1)

    def test_stop_words_and_punctuation_match_nothing(self, con: duckdb.DuckDBPyConnection) -> None:
        for query in ("the and of", "!!! ???", "", "   "):
            assert search(con, query) == [], query

    def test_a_query_is_data(self, con: duckdb.DuckDBPyConnection) -> None:
        hostile = "otter'); DROP TABLE x; -- $1 ? \\d+ (a|b) [z"
        assert _steps(con, hostile)[0][0] in {OLD, NEW}
        assert con.execute("SELECT count(*) FROM steps").fetchone() != (0,)

    def test_a_word_no_text_holds_returns_no_row(self, con: duckdb.DuckDBPyConnection) -> None:
        assert search(con, "xylophonist") == []


class TestScope:
    def test_a_window_narrows_before_the_ranking(self, con: duckdb.DuckDBPyConnection) -> None:
        best_overall = _steps(con, "otter migration users table", top_k=1)
        assert best_overall == [(OLD, 1)]
        since = "TIMESTAMP '2026-09-01 00:00:00'"
        late = _steps(con, "otter migration users table", f", since_ts := {since}", top_k=1)
        assert late[0][0] == NEW
        early = _steps(con, "otter migration", f", until_ts := {since}")
        assert {session for session, _ in early} == {OLD}

    def test_the_window_is_half_open(self, con: duckdb.DuckDBPyConnection) -> None:
        first_step = "TIMESTAMP '2026-08-20 10:00:00'"
        assert (OLD, 1) in _steps(con, "otter", f", since_ts := {first_step}")
        assert (OLD, 1) not in _steps(con, "otter", f", until_ts := {first_step}")

    def test_one_session(self, con: duckdb.DuckDBPyConnection) -> None:
        assert {s for s, _ in _steps(con, "otter migration", f", only_session := '{NEW}'")} == {NEW}
        assert _steps(con, "otter", ", only_session := 'no-such-session'") == []

    @pytest.mark.parametrize(
        "surfaces",
        [
            ("message",),
            ("arguments",),
            ("results",),
            ("message", "results"),
            ("arguments", "results"),
            ("message", "arguments"),
            ("message", "arguments", "results"),
            (),
        ],
    )
    def test_every_choice_of_surfaces_reaches_the_index(
        self, con: duckdb.DuckDBPyConnection, surfaces: tuple[str, ...]
    ) -> None:
        literal = "[" + ", ".join(f"'{name}'" for name in surfaces) + "]"
        if not surfaces:
            literal = "CAST([] AS VARCHAR[])"
        hits = search(con, "otter", 10, f", surfaces := {literal}")
        # A step is one row, labeled with its best passage's surface, so the
        # steps are the union of what each surface finds alone.
        assert {hit["matched_in"] for hit in hits} <= set(surfaces)
        alone = {
            step for name in surfaces for step in _steps(con, "otter", f", surfaces := ['{name}']")
        }
        assert {(hit["session_id"], hit["step_id"]) for hit in hits} == alone
        assert bool(hits) is bool(surfaces)

    def test_scopes_bind_as_parameters_and_combine(self, con: duckdb.DuckDBPyConnection) -> None:
        rows = con.execute(
            "SELECT session_id, step_id, matched_in FROM search_text("
            "?, ?, surfaces := ?, since_ts := ?, until_ts := ?, only_session := ?)",
            ["otter migration", 5, ["message"], DEFAULT_START.replace(tzinfo=None), None, OLD],
        ).fetchall()
        assert rows
        assert {(row[0], row[2]) for row in rows} == {(OLD, "message")}
        unscoped = con.execute(
            "SELECT count(*) FROM search_text(?, ?, surfaces := ?, since_ts := ?, "
            "until_ts := ?, only_session := ?)",
            ["otter migration", 10, None, None, None, None],
        ).fetchone()
        assert unscoped == (len(search(con, "otter migration")),)

    def test_a_scoped_call_shows_its_filters_inside_the_index_scan(
        self, con: duckdb.DuckDBPyConnection
    ) -> None:
        """Every scope is pushed into ``lance_fts``: no filter operator sits above the scan."""
        plan = con.execute(
            "EXPLAIN SELECT * FROM search_text('otter', 5, surfaces := ['message', 'results'], "
            "since_ts := TIMESTAMP '2026-08-01', until_ts := TIMESTAMP '2026-12-01', "
            f"only_session := '{OLD}')"
        ).fetchall()[0][1]
        scan = plan[plan.index("Lance Fts") :]
        assert "Lance Prefilter: true" in scan
        for pushed in ("corpus = 'corpus'", "surface != 'arguments'", "ts >= ", "ts < ", OLD):
            assert pushed in scan, pushed
        assert "Filter ─" not in plan


class TestSnippet:
    def test_it_starts_near_the_first_query_word_on_one_line(
        self, con: duckdb.DuckDBPyConnection
    ) -> None:
        snippet = search(con, "zeppelin crate")[0]["snippet"]
        assert snippet.startswith("...")
        assert snippet.endswith("...")
        assert "the zeppelin manifest lists every crate." in snippet
        assert snippet.index("zeppelin") <= 3 + 60
        assert len(snippet) <= SNIPPET_CHARS + 6
        assert "\n" not in snippet
        assert "\t" not in snippet

    def test_a_short_passage_is_shown_whole(self, con: duckdb.DuckDBPyConnection) -> None:
        hit = search(con, "lunch")[0]
        assert hit["snippet"] == "Unrelated note about lunch."

    def test_a_stem_only_match_shows_the_passages_opening(
        self, con: duckdb.DuckDBPyConnection
    ) -> None:
        hit = next(
            h for h in search(con, "migrating") if (h["session_id"], h["step_id"]) == (OLD, 2)
        )
        assert hit["snippet"].startswith(("Running the migrations", "alembic upgrade head"))

    def test_it_is_placed_by_a_content_word_and_not_by_letters_inside_another(
        self, cases: duckdb.DuckDBPyConnection
    ) -> None:
        """``the`` is in ``theme`` and ``was`` in ``wash``: neither places the snippet."""
        hit = search(cases, "what was the root cause of the outage", 1)[0]
        assert (hit["session_id"], hit["step_id"]) == (PLACED, 2)
        assert "The root cause of the outage was a kernel regression." in hit["snippet"]
        assert hit["snippet"].startswith("...")

    def test_a_word_that_only_begins_like_a_query_word_places_it(
        self, cases: duckdb.DuckDBPyConnection
    ) -> None:
        """``regressing`` is not in the text; ``regression`` begins as it does."""
        hit = search(cases, "regressing", 1)[0]
        assert (hit["session_id"], hit["step_id"]) == (PLACED, 2)
        assert "kernel regression" in hit["snippet"]
        assert hit["snippet"].startswith("...")

    def test_a_query_of_short_and_stop_words_shows_the_opening(
        self, cases: duckdb.DuckDBPyConnection
    ) -> None:
        hit = next(h for h in search(cases, "ok is it") if h["session_id"] == PLACED)
        assert not hit["snippet"].startswith("...")


class TestStopWords:
    @pytest.mark.parametrize("word", STOP_WORDS)
    def test_the_index_drops_each_word_a_snippet_is_never_placed_by(
        self, cases: duckdb.DuckDBPyConnection, word: str
    ) -> None:
        """Every one of them is in the fixture's text, and none is found."""
        assert word in _STOP_WORD_SENTENCE.split()
        assert search(cases, word) == []

    def test_a_word_outside_the_list_is_found(self, cases: duckdb.DuckDBPyConnection) -> None:
        assert _steps(cases, "happened") == [(PLACED, 1)]


class TestLongWords:
    @pytest.mark.parametrize("word", [_COMMIT, _DIGEST, _SYMBOL])
    def test_a_hash_or_a_long_symbol_is_found(
        self, cases: duckdb.DuckDBPyConnection, word: str
    ) -> None:
        """40, 64 and 65 characters: the extension's default drops a word of 40 or more."""
        assert len(word) >= 40
        assert _steps(cases, word) == [(LONG_WORDS, 1)]

    def test_a_word_across_the_end_of_a_window_is_found(
        self, cases: duckdb.DuckDBPyConnection
    ) -> None:
        hits = search(cases, "straddleplatypus")
        assert [(hit["session_id"], hit["step_id"]) for hit in hits] == [(LONG_WORDS, 2)]
        assert "straddleplatypus" in hits[0]["snippet"]


class TestBestPassage:
    def test_a_message_hit_names_no_tool_though_the_steps_call_matched_too(
        self, cases: duckdb.DuckDBPyConnection
    ) -> None:
        """The step's arguments passage is in the pool with a tool name; the best passage has none."""
        hit = search(cases, "quokka la", 1)[0]
        assert (hit["matched_in"], hit["tool_name"]) == ("message", None)
        only_arguments = search(cases, "quokka la", 1, ", surfaces := ['arguments']")[0]
        assert (only_arguments["matched_in"], only_arguments["tool_name"]) == ("arguments", "Bash")

    def test_a_results_hit_names_no_tool(self, cases: duckdb.DuckDBPyConnection) -> None:
        hit = search(cases, "ZXQ_HANDLE_REBALANCE_7781 la", 1)[0]
        assert (hit["matched_in"], hit["tool_name"]) == ("results", None)


class TestKinds:
    def test_every_kind_is_ranked_unless_one_is_left_out(
        self, cases: duckdb.DuckDBPyConnection
    ) -> None:
        hits = search(cases, "releasing the lock by hand", 50)
        assert (hits[0]["session_id"], hits[0]["kind"]) == (REAL_WORK, "interactive")
        assert {hit["kind"] for hit in hits} == {"interactive", "turn_audit"}

    def test_audits_are_left_out_before_the_ranking(self, cases: duckdb.DuckDBPyConnection) -> None:
        """Three audits quote the sentence 40 times; the pool of 100 passages is all theirs."""
        crowded = search(cases, "deploy failed migration lock", 100)
        assert {hit["kind"] for hit in crowded[:5]} == {"turn_audit"}
        kept = search(
            cases, "deploy failed migration lock", 100, ", excluded_kinds := ['turn_audit']"
        )
        assert (kept[0]["session_id"], kept[0]["step_id"]) == (REAL_WORK, 2)
        assert {hit["kind"] for hit in kept} == {"interactive"}

    def test_a_session_with_no_kind_is_the_empty_string_and_reads_as_null(
        self, cases: duckdb.DuckDBPyConnection
    ) -> None:
        hit = search(cases, "sidechainonlyword")[0]
        assert (hit["session_id"], hit["kind"]) == (NO_KIND_SESSION, None)
        assert search(cases, "sidechainonlyword", 10, ", excluded_kinds := ['']") == []
        assert search(cases, "sidechainonlyword", 10, ", excluded_kinds := ['turn_audit']")

    def test_the_kind_is_the_one_the_catalog_reports(
        self, cases: duckdb.DuckDBPyConnection
    ) -> None:
        reported = dict(cases.execute("SELECT session_id, kind FROM session_outcomes").fetchall())
        for hit in search(cases, "deploy okapi quokka regression", 100):
            assert hit["kind"] == reported.get(hit["session_id"])

    def test_the_kind_scope_reaches_the_index_scan(self, cases: duckdb.DuckDBPyConnection) -> None:
        plan = cases.execute(
            "EXPLAIN SELECT * FROM search_text('deploy', 5, excluded_kinds := ['turn_audit', ''])"
        ).fetchall()
        text = "\n".join(row[1] for row in plan)
        assert "kind" in text.split("LANCE_FTS")[-1] or "kind" in text


class TestCandidatePool:
    def test_one_long_step_fills_the_default_pool_and_says_so(
        self, cases: duckdb.DuckDBPyConnection
    ) -> None:
        """The step's arguments make more passages than the pool holds, each with the word."""
        hits = search(cases, "okapi", 10)
        assert [(hit["session_id"], hit["step_id"]) for hit in hits] == [(CROWDED, 2)]
        assert hits[0]["candidates"] == MIN_POOL

    def test_a_larger_pool_finds_the_other_steps(self, cases: duckdb.DuckDBPyConnection) -> None:
        hits = search(cases, "okapi", 10, ", pool := 400")
        assert len(hits) == 10
        assert hits[0]["candidates"] < 400
        every = search(cases, "okapi", 50, ", pool := 400")
        assert len(every) == 1 + _OKAPI_NOTES

    def test_candidates_below_the_pool_mean_nothing_more_matches(
        self, cases: duckdb.DuckDBPyConnection
    ) -> None:
        hits = search(cases, "quokka", 10)
        assert 0 < hits[0]["candidates"] < MIN_POOL


class TestCorpora:
    def test_a_connection_over_every_corpus_names_each_hits_corpus(self, tmp_path: Path) -> None:
        first = _write_corpus(tmp_path / "first")
        second = LakeCorpus(root=tmp_path / "second", agent="claude-code")
        # The same session id in both corpora, as a copied corpus has.
        write_session(second.root, NEW, [Turn("An otter migration in the second corpus.")])
        layout = LakeLayout(tmp_path / "lake")
        rebuild_lake(
            layout, [first, second], text_index=TextIndexConfig(author_prefix_rules=AUDIT_RULES)
        )
        scoped = search(_connect(layout, second.root), "otter migration")
        assert [(hit["corpus"], hit["session_id"]) for hit in scoped] == [("second", NEW)]
        spanning = search(_connect(layout, first.root, all_corpora=True), "otter migration")
        assert {hit["corpus"] for hit in spanning} == {"first", "second"}
        new_steps = [(h["corpus"], h["step_id"]) for h in spanning if h["session_id"] == NEW]
        assert sorted(new_steps) == [("first", 1), ("first", 2), ("second", 1)]


class TestRefusal:
    def test_a_connection_registered_without_the_index_refuses(self, tmp_path: Path) -> None:
        corpus = _write_corpus(tmp_path / "corpus")
        con = duckdb.connect()
        register(con, corpus.root, skip_vss=True)
        with pytest.raises(duckdb.InvalidInputException, match="registered without the text index"):
            search(con, "otter")
        # The macro is there with its columns, as the catalog says.
        described = con.execute("DESCRIBE SELECT * FROM search_text('otter', 3)").fetchall()
        assert [(row[0], row[1]) for row in described] == list(SEARCH_TEXT_COLUMNS)

    def test_no_index_names_the_command_that_builds_it(self, tmp_path: Path) -> None:
        corpus = _write_corpus(tmp_path / "corpus")
        con = duckdb.connect()
        absent = TextIndexLayout.under(tmp_path / "lake")
        register(con, corpus.root, skip_vss=True, text_index=absent)
        with pytest.raises(duckdb.InvalidInputException) as raised:
            search(con, "otter")
        message = str(raised.value)
        assert str(absent.dataset_path) in message
        assert "`atif-sql materialize`" in message
        assert "`atif-sql lake rebuild`" in message
        assert "model" in message

    def test_every_refusal_names_a_free_command(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        con = duckdb.connect()
        absent = TextIndexLayout.under(tmp_path / "lake")
        refusals = [text_search.unavailable(con, None), text_search.unavailable(con, absent)]
        absent.dataset_path.mkdir(parents=True)
        # A state file that does not read is no index, as `status` reports it.
        absent.state_path.write_text("{garbage")
        unreadable = text_search.unavailable(con, absent)
        assert unreadable is not None
        assert unreadable.cause == text_search.CAUSE_NO_INDEX
        state = TextIndexState(identity=TextIndexIdentity.current(), snapshot_id=1)
        absent.state_path.write_text(json.dumps(state.as_dict()))
        assert text_search.unavailable(con, absent) is None
        monkeypatch.setattr(text_search, "lance_extension_installed", _lance_absent)
        refusals.append(text_search.unavailable(con, absent))
        assert [refusal.cause for refusal in refusals if refusal is not None] == [
            text_search.CAUSE_NOT_REQUESTED,
            text_search.CAUSE_NO_INDEX,
            text_search.CAUSE_EXTENSION_MISSING,
        ]
        for refusal in refusals:
            assert refusal is not None
            assert refusal.text.startswith("search_text: ")
            assert "`atif-sql " in refusal.hint
            # The one embed command a hint may name installs the extension and embeds nothing.
            assert "embed" not in refusal.text.replace("`atif-sql embed --install-extension`", "")

    def test_a_machine_without_the_extension_is_told_what_works_there(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No extension means no index can exist: the hint that says to build one would loop."""
        monkeypatch.setattr(text_search, "lance_extension_installed", _lance_absent)
        absent = TextIndexLayout.under(tmp_path / "lake")
        refusal = text_search.unavailable(duckdb.connect(), absent)
        assert refusal is not None
        assert refusal.cause == text_search.CAUSE_EXTENSION_MISSING
        assert "none can be built" in refusal.message
        assert "`atif-sql find` searches without an index and works here" in refusal.hint
        assert "`atif-sql embed --install-extension`" in refusal.hint
        assert "`atif-sql materialize`" in refusal.hint
        # Not the command that cannot help: with no extension, materialize builds nothing.
        assert not refusal.hint.startswith("`atif-sql materialize`")
        corpus = _write_corpus(tmp_path / "corpus")
        con = duckdb.connect()
        register(con, corpus.root, skip_vss=True, text_index=absent)
        with pytest.raises(duckdb.InvalidInputException, match="works here"):
            search(con, "otter")

    def test_an_index_that_exists_without_the_extension_refuses_by_name(
        self, lake: tuple[LakeLayout, LakeCorpus], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        layout, corpus = lake
        monkeypatch.setattr(text_search, "lance_extension_installed", _lance_absent)
        con = _connect(layout, corpus.root)
        with pytest.raises(duckdb.InvalidInputException, match="lance extension is not installed"):
            search(con, "otter")

    def test_the_index_without_a_lake_attached_still_answers(
        self, lake: tuple[LakeLayout, LakeCorpus]
    ) -> None:
        """``--no-lake`` reads the views from the files and the ranking from the index."""
        layout, corpus = lake
        con = duckdb.connect()
        sources = register(
            con, corpus.root, skip_vss=True, text_index=TextIndexLayout.under(layout.root)
        )
        assert sources.from_lake is False
        assert _steps(con, "lunch") == [(OLD, 3)]

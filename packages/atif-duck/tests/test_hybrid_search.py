# SPDX-License-Identifier: Apache-2.0

"""``hybrid_search``: the lexical and the dense ranking of one search, fused by rank.

The corpus is synthetic and so are the vectors: each step message that has
one is given a direction by hand, and each test passes the query's vector
itself, so no embedding model is involved and every rank is known.

The cases are the ones the rule was written for
(:mod:`atif_duck.domain.fusion`):

* an exact identifier that the lexical arm ranks first stays first, in a
  tool result (which has no vector) and in a message, when the hits below it
  have vectors close to the query;
* with vectors for a few steps only, the lexical arm's best hit stays first;
* of two hits the lexical arm cannot tell apart, the one the dense arm also
  found comes first;
* a paraphrase that only the dense arm finds is returned, marked ``dense``,
  where the lexical arm found fewer steps than were asked for, and a
  neighbor below the similarity floor is not;
* a step from a session the text index has not taken is not counted as
  holding none of the words.

The pure rule is held in ``test_fusion.py``; here the macro's SQL is held to
it over the same two arms.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import duckdb
import pytest
from duck_fixtures import AUDIT_RULES
from test_vss import write_lance_rows
from text_fixtures import DEFAULT_START, Call, Turn, write_session

from atif_duck.domain.fusion import (
    ARM_MIN_CANDIDATES,
    ASSUMED_BEHIND,
    DENSE,
    DENSE_WEIGHT,
    LEXICAL,
    LEXICAL_WEIGHT,
    RRF_K,
    arm_candidates,
    fuse,
)
from atif_duck.domain.text_index import PASSAGES_TABLE
from atif_duck.infrastructure import text_search
from atif_duck.infrastructure.hybrid_search import (
    EMBEDDED_MESSAGE_MIN_CHARS,
    HYBRID_SEARCH_COLUMNS,
)
from atif_duck.infrastructure.lake import (
    LakeCorpus,
    LakeLayout,
    LakeReader,
    attach_lake_for_query,
    rebuild_lake,
)
from atif_duck.infrastructure.registry import register
from atif_duck.infrastructure.text_index import TextIndexConfig, TextIndexLayout

HEAP = "3a000000-0000-4000-8000-000000000001"
QUOTA = "3b000000-0000-4000-8000-000000000002"
CACHE = "3c000000-0000-4000-8000-000000000003"
AUDIT = "3d000000-0000-4000-8000-000000000004"
OTHER = "3e000000-0000-4000-8000-000000000005"
DEPLOY = "3f000000-0000-4000-8000-000000000006"
TWIN_A = "40000000-0000-4000-8000-000000000007"
TWIN_B = "41000000-0000-4000-8000-000000000008"

#: The directions the vectors point in. A query is one of these, so a step
#: given the same direction is the dense arm's first.
MEMORY = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0]
BILLING = [0.0, 1.0, 0.0, 0.0, 0.0, 0.0]
CACHING = [0.0, 0.0, 1.0, 0.0, 0.0, 0.0]
ELSEWHERE = [0.0, 0.0, 0.0, 1.0, 0.0, 0.0]
ROLLOUT = [0.0, 0.0, 0.0, 0.0, 1.0, 0.0]
RETRIES = [0.0, 0.0, 0.0, 0.0, 0.0, 1.0]

#: A floor between a step that leans toward the query and one that points away.
FLOOR = 0.5

_SAID = "The cache invalidation bug came from a stale key in the cache layer."
_TWIN = "The uploader gives up after three attempts and reports the last error."


def _toward(direction: list[float], other: list[float], share: float) -> list[float]:
    """A vector mostly along ``direction``, leaning ``share`` toward ``other``; not unit length."""
    return [900.0 * ((1 - share) * a + share * b) for a, b in zip(direction, other, strict=True)]


def _uuid(session_id: str, step: int) -> str:
    """The source uuid ``write_session`` gives a step, which the embeddings are keyed by."""
    return f"{session_id[:8]}-{step}"


def _write_corpus(root: Path) -> tuple[LakeCorpus, Path]:
    """The corpus and its embeddings store."""
    # A question and an answer that share no word with "jvm crashes oom killer".
    write_session(
        root,
        HEAP,
        [
            Turn("Why does the nightly build stop halfway?", source="user"),
            Turn("Raised the heap ceiling for the compiler daemon and the build finishes."),
            Turn("Good, keep it.", source="user"),
        ],
    )
    # An identifier that is only in a tool result, where the dense arm cannot
    # read. The messages around it hold one of its words and have vectors.
    write_session(
        root,
        QUOTA,
        [
            Turn(
                "The billing export keeps hitting its quota overnight, can you look?", source="user"
            ),
            Turn(
                "Checking the last run of the export.",
                calls=(Call("Bash", {"command": "tail export.log"}, "fatal: ERR_QUOTA_4471"),),
            ),
            Turn("The billing export went over its quota; I raised the limit.", source="user"),
        ],
        start=DEFAULT_START + timedelta(days=1),
    )
    # Steps about caching: one the two arms both rank, others one arm ranks.
    write_session(
        root,
        CACHE,
        [
            Turn("What was wrong with the cache layer last week?", source="user"),
            Turn(_SAID),
            Turn("Cache cache cache: the cache layer and its cache keys, a cache of caches."),
            Turn("An unrelated remark about the weather."),
            Turn("Thanks.", source="user"),
        ],
        start=DEFAULT_START + timedelta(days=2),
    )
    # An automated audit that quotes the cache sentence.
    write_session(
        root,
        AUDIT,
        [
            Turn(f"Audit this turn for integrity. Transcript: {_SAID}", source="user"),
            Turn('{"ok": true}'),
        ],
        start=DEFAULT_START + timedelta(days=3),
    )
    write_session(
        root,
        OTHER,
        [
            Turn("Please tidy the changelog.", source="user"),
            Turn("Reordered the changelog entries by release date."),
        ],
        start=DEFAULT_START + timedelta(days=4),
    )
    # An identifier in a message. Its own vector points away from the query,
    # and the messages below it lexically point straight at it.
    write_session(
        root,
        DEPLOY,
        [
            Turn("The canary went red again after lunch, can you look?", source="user"),
            Turn("The deploy stopped with ERR_DEPLOY_9902 on the canary host."),
            Turn("Paused the deploy and opened the canary's log for you.", source="user"),
            Turn("The deploy is healthy again after the canary restart."),
        ],
        start=DEFAULT_START + timedelta(days=5),
    )
    # Two steps the lexical arm cannot tell apart: the same sentence.
    for twin, day in ((TWIN_A, 6), (TWIN_B, 7)):
        write_session(
            root,
            twin,
            [Turn("How many times does the uploader try?", source="user"), Turn(_TWIN)],
            start=DEFAULT_START + timedelta(days=day),
        )
    rows = [
        (_uuid(HEAP, 1), _toward(MEMORY, ELSEWHERE, 0.3)),
        (_uuid(HEAP, 2), _toward(MEMORY, ELSEWHERE, 0.0)),
        (_uuid(QUOTA, 1), _toward(BILLING, ELSEWHERE, 0.2)),
        (_uuid(QUOTA, 3), _toward(BILLING, ELSEWHERE, 0.1)),
        (_uuid(CACHE, 1), _toward(CACHING, ELSEWHERE, 0.4)),
        (_uuid(CACHE, 2), _toward(CACHING, ELSEWHERE, 0.2)),
        (_uuid(CACHE, 4), _toward(CACHING, ELSEWHERE, 0.0)),
        # A vector under the uuid of a step too short to have been embedded.
        (_uuid(CACHE, 5), _toward(CACHING, ELSEWHERE, 0.0)),
        (_uuid(AUDIT, 1), _toward(CACHING, ELSEWHERE, 0.1)),
        (_uuid(OTHER, 2), _toward(ELSEWHERE, MEMORY, 0.0)),
        (_uuid(DEPLOY, 2), _toward(ELSEWHERE, ROLLOUT, 0.0)),
        (_uuid(DEPLOY, 3), _toward(ROLLOUT, ELSEWHERE, 0.1)),
        (_uuid(DEPLOY, 4), _toward(ROLLOUT, ELSEWHERE, 0.0)),
        (_uuid(TWIN_A, 2), _toward(ELSEWHERE, RETRIES, 0.0)),
        (_uuid(TWIN_B, 2), _toward(RETRIES, ELSEWHERE, 0.0)),
    ]
    store = write_lance_rows(root.parent / "store", rows, dim=6)
    return LakeCorpus(root=root, agent="claude-code"), store


def _connect(
    layout: LakeLayout,
    corpus_root: Path,
    store: Path | None,
    *,
    all_corpora: bool = False,
    stores: list[Path] | None = None,
) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    reader = attach_lake_for_query(con, layout, corpus_root=corpus_root, all_corpora=all_corpora)
    assert isinstance(reader, LakeReader), reader
    register(
        con,
        corpus_root,
        lake=reader,
        lance_uri=store,
        lance_uris=stores,
        text_index=TextIndexLayout.under(layout.root),
        author_prefix_rules=AUDIT_RULES,
    )
    return con


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> tuple[LakeLayout, LakeCorpus, Path]:
    root = tmp_path_factory.mktemp("hybrid")
    corpus, store = _write_corpus(root / "corpus")
    layout = LakeLayout(root / "lake")
    rebuild_lake(layout, [corpus], text_index=TextIndexConfig(author_prefix_rules=AUDIT_RULES))
    return layout, corpus, store


@pytest.fixture(scope="module")
def con(built: tuple[LakeLayout, LakeCorpus, Path]) -> Iterator[duckdb.DuckDBPyConnection]:
    layout, corpus, store = built
    connection = _connect(layout, corpus.root, store)
    yield connection
    connection.close()


def hybrid(
    con: duckdb.DuckDBPyConnection,
    text: str,
    vector: list[float] | None,
    top_k: int = 10,
    scope: str = "",
) -> list[dict[str, Any]]:
    cursor = con.execute(f"SELECT * FROM hybrid_search(?, ?, ?{scope})", [text, vector, top_k])
    columns = [d[0] for d in cursor.description or ()]
    return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]


def _steps(hits: list[dict[str, Any]]) -> list[tuple[str, int]]:
    return [(hit["session_id"], hit["step_id"]) for hit in hits]


def _lexical(con: duckdb.DuckDBPyConnection, text: str, top_k: int, scope: str = "") -> list[Any]:
    rows = con.execute(
        f"SELECT session_id, step_id FROM search_text(?, ?{scope}) "
        "ORDER BY score DESC, session_id, step_id",
        [text, top_k],
    ).fetchall()
    return [(session_id, step_id) for session_id, step_id in rows]


def _lexical_ranks(con: duckdb.DuckDBPyConnection, text: str, top_k: int) -> dict[Any, int]:
    """The lexical arm as the rule reads it: steps with one score share a rank."""
    rows = con.execute(
        "SELECT session_id, step_id, rank() OVER (ORDER BY score DESC) FROM search_text(?, ?)",
        [text, top_k],
    ).fetchall()
    return {(session_id, step_id): place for session_id, step_id, place in rows}


def _dense_ranks(
    con: duckdb.DuckDBPyConnection, vector: list[float], top_k: int, floor: float | None = None
) -> dict[Any, int]:
    """The dense arm as the rule reads it: embeddable messages, nearest first, every kind."""
    rows = con.execute(
        "SELECT session_id, step_id, place FROM ("
        " SELECT s.session_id, s.step_id, list_cosine_similarity(me.embedding, ?) AS sim,"
        "        rank() OVER (ORDER BY list_cosine_distance(me.embedding, ?)) AS place"
        "   FROM message_embeddings me"
        "   JOIN steps s ON json_extract_string(s.source_uuids, '$[0]') = me.uuid"
        "  WHERE length(s.message) >= ? AND (? IS NULL OR list_cosine_similarity(me.embedding, ?) >= ?)"
        ") WHERE place <= ?",
        [vector, vector, EMBEDDED_MESSAGE_MIN_CHARS, floor, vector, floor, top_k],
    ).fetchall()
    return {(session_id, step_id): place for session_id, step_id, place in rows}


class TestShape:
    def test_the_columns_are_the_declared_ones(self, con: duckdb.DuckDBPyConnection) -> None:
        described = con.execute(
            "DESCRIBE SELECT * FROM hybrid_search('cache', ?, 3)", [CACHING]
        ).fetchall()
        assert [(row[0], row[1]) for row in described] == list(HYBRID_SEARCH_COLUMNS)

    def test_one_row_per_step_whichever_arms_found_it(self, con: duckdb.DuckDBPyConnection) -> None:
        hits = hybrid(con, "cache invalidation bug", CACHING, 20)
        assert len(_steps(hits)) == len(set(_steps(hits)))
        for hit in hits:
            assert hit["arms"] in ([LEXICAL], [DENSE], [LEXICAL, DENSE])
            # The lexical arm's columns are there when it found the step, and only then.
            assert (hit["score"] is not None) == (LEXICAL in hit["arms"])
            assert (hit["matched_in"] is not None) == (LEXICAL in hit["arms"])
            assert (hit["sim"] is not None) == (DENSE in hit["arms"])
            assert hit["snippet"]
        fused = [hit["rrf"] for hit in hits]
        assert fused == sorted(fused, reverse=True)
        assert {hit["lexical_steps"] for hit in hits} == {
            len(_lexical(con, "cache invalidation bug", 50))
        }

    def test_top_k_caps_the_rows(self, con: duckdb.DuckDBPyConnection) -> None:
        assert len(hybrid(con, "cache", CACHING, 2)) == 2
        assert _steps(hybrid(con, "cache", CACHING, 2)) == _steps(hybrid(con, "cache", CACHING))[:2]

    def test_rows_that_tie_come_in_session_then_step_order_and_the_cap_keeps_the_first(
        self, con: duckdb.DuckDBPyConnection
    ) -> None:
        """The twins hold one sentence, so the lexical arm gives them one score and one rank."""
        hits = hybrid(con, "uploader attempts error", None, 10)
        twins = [
            hit for hit in hits if hit["step_id"] == 2 and hit["session_id"] in {TWIN_A, TWIN_B}
        ]
        assert [hit["session_id"] for hit in twins] == [TWIN_A, TWIN_B]
        assert twins[0]["rrf"] == twins[1]["rrf"]
        assert twins[0]["score"] == twins[1]["score"]
        assert _steps(hybrid(con, "uploader attempts error", None, 1)) == [(TWIN_A, 2)]


class TestWhatTheRuleIsFor:
    def test_an_identifier_in_a_tool_result_stays_first_over_hits_that_have_vectors(
        self, con: duckdb.DuckDBPyConnection
    ) -> None:
        """The dense arm cannot read a tool result, and that is not a vote against the step.

        The two messages below it hold one of the identifier's words and are
        the dense arm's first two, so both arms found them. Under plain
        reciprocal rank fusion they pass the step that holds the identifier.
        """
        lexical = _lexical(con, "ERR_QUOTA_4471", 10)
        assert lexical[0] == (QUOTA, 2)
        assert {(QUOTA, 1), (QUOTA, 3)} <= set(lexical[1:])
        assert list(_dense_ranks(con, BILLING, 2)) == [(QUOTA, 3), (QUOTA, 1)]
        hits = hybrid(con, "ERR_QUOTA_4471", BILLING, 5, f", min_sim := {FLOOR}")
        assert _steps(hits)[0] == (QUOTA, 2)
        assert (hits[0]["arms"], hits[0]["matched_in"], hits[0]["sim"]) == (
            [LEXICAL],
            "results",
            None,
        )
        found = {(hit["session_id"], hit["step_id"]): hit["arms"] for hit in hits}
        assert (found[QUOTA, 3], found[QUOTA, 1]) == ([LEXICAL, DENSE], [LEXICAL, DENSE])
        assert hits[0]["rrf"] == pytest.approx(
            LEXICAL_WEIGHT / (RRF_K + 1) + DENSE_WEIGHT / (RRF_K + 1 + ASSUMED_BEHIND)
        )

    def test_an_identifier_in_a_message_stays_first_though_the_dense_arm_ranks_others_above_it(
        self, con: duckdb.DuckDBPyConnection
    ) -> None:
        """Its message has a vector that points away; the steps below it point at the query."""
        lexical = _lexical(con, "ERR_DEPLOY_9902", 10)
        assert lexical[0] == (DEPLOY, 2)
        assert {(DEPLOY, 3), (DEPLOY, 4)} <= set(lexical[1:])
        assert list(_dense_ranks(con, ROLLOUT, 2)) == [(DEPLOY, 4), (DEPLOY, 3)]
        for scope in ("", f", min_sim := {FLOOR}"):
            hits = hybrid(con, "ERR_DEPLOY_9902", ROLLOUT, 5, scope)
            assert _steps(hits)[0] == (DEPLOY, 2), scope
            assert hits[0]["matched_in"] == "message"

    def test_with_vectors_for_a_few_steps_only_the_lexical_arms_best_hit_stays_first(
        self, con: duckdb.DuckDBPyConnection
    ) -> None:
        """The best hit for these words has no vector; weaker hits have vectors near the query."""
        text = "cache layer keys"
        lexical = _lexical(con, text, 10, ", excluded_kinds := ['turn_audit']")
        assert lexical[0] == (CACHE, 3)
        assert (CACHE, 3) not in _dense_ranks(con, CACHING, 50)
        assert {(CACHE, 1), (CACHE, 2)} <= set(lexical[1:])
        hits = hybrid(
            con, text, CACHING, 5, f", excluded_kinds := ['turn_audit'], min_sim := {FLOOR}"
        )
        assert _steps(hits)[0] == (CACHE, 3)
        assert hits[0]["arms"] == [LEXICAL]
        assert [DENSE in hit["arms"] for hit in hits[1:3]] == [True, True]

    def test_of_two_hits_the_lexical_arm_cannot_tell_apart_the_one_the_dense_arm_found_is_first(
        self, con: duckdb.DuckDBPyConnection
    ) -> None:
        """Without the dense arm the twins come in session order; with it, the found one leads."""
        text = "uploader attempts error"
        assert _lexical(con, text, 2) == [(TWIN_A, 2), (TWIN_B, 2)]
        hits = hybrid(con, text, RETRIES, 5, f", min_sim := {FLOOR}")
        assert _steps(hits)[:2] == [(TWIN_B, 2), (TWIN_A, 2)]
        assert [hit["arms"] for hit in hits[:2]] == [[LEXICAL, DENSE], [LEXICAL]]
        assert hits[0]["score"] == hits[1]["score"]
        assert hits[0]["rrf"] > hits[1]["rrf"]

    def test_a_paraphrase_only_the_dense_arm_finds_is_returned_where_the_lexical_arm_found_little(
        self, con: duckdb.DuckDBPyConnection
    ) -> None:
        """No step holds these words, and the answer's vector is the query's."""
        question = "jvm crashes oom killer"
        assert _lexical(con, question, 50) == []
        hits = hybrid(con, question, MEMORY, 3, f", min_sim := {FLOOR}")
        assert _steps(hits) == [(HEAP, 2), (HEAP, 1)]
        top = hits[0]
        assert (top["arms"], top["score"], top["matched_in"]) == ([DENSE], None, None)
        assert top["sim"] == pytest.approx(1.0)
        assert top["snippet"].startswith("Raised the heap ceiling")
        assert top["rrf"] == pytest.approx(DENSE_WEIGHT / (RRF_K + 1))
        # Two steps hold a word of this one, and the answer by meaning comes after them.
        mixed = hybrid(con, "changelog killer", MEMORY, 5, f", min_sim := {FLOOR}")
        assert [hit["arms"] for hit in mixed] == [[LEXICAL], [LEXICAL], [DENSE], [DENSE]]
        assert _steps(mixed)[2:] == [(HEAP, 2), (HEAP, 1)]

    def test_a_neighbor_below_the_floor_is_not_a_hit_and_with_no_floor_every_neighbor_is(
        self, con: duckdb.DuckDBPyConnection
    ) -> None:
        """A nearest neighbor always exists; the floor is what lets a search come back empty."""
        question = "jvm crashes oom killer"
        assert hybrid(con, question, ROLLOUT, 5, ", min_sim := 0.95") == [
            hit for hit in hybrid(con, question, ROLLOUT, 5) if hit["sim"] >= 0.95
        ]
        assert _steps(hybrid(con, question, ROLLOUT, 5, ", min_sim := 0.95")) == [
            (DEPLOY, 4),
            (DEPLOY, 3),
        ]
        away = [0.0, 0.0, 0.0, 0.0, 0.7, 0.7]
        assert hybrid(con, question, away, 5, ", min_sim := 0.95") == []
        assert len(hybrid(con, question, away, 5)) == 5
        # The floor decides what the dense arm found for a lexical hit too.
        kept = hybrid(con, "cache layer", away, 5, ", min_sim := 0.95")
        assert kept
        assert {tuple(hit["arms"]) for hit in kept} == {(LEXICAL,)}

    def test_a_vector_under_the_uuid_of_a_step_with_no_message_to_embed_is_not_a_hit(
        self, con: duckdb.DuckDBPyConnection
    ) -> None:
        """``Thanks.`` is too short to have been embedded, whatever is stored under its uuid."""
        hits = hybrid(con, "jvm crashes oom killer", CACHING, 10)
        assert (CACHE, 4) in _steps(hits)
        assert (CACHE, 5) not in _steps(hits)


class TestTheSqlIsTheRule:
    @pytest.mark.parametrize(
        ("text", "vector", "floor"),
        [
            ("cache invalidation bug stale key", CACHING, None),
            ("cache layer keys", CACHING, FLOOR),
            ("billing export quota", BILLING, None),
            ("ERR_QUOTA_4471", BILLING, FLOOR),
            ("ERR_DEPLOY_9902", ROLLOUT, None),
            ("uploader attempts error", RETRIES, FLOOR),
            ("jvm crashes oom killer", MEMORY, None),
            ("build cache export changelog deploy", ELSEWHERE, None),
        ],
    )
    def test_the_macro_ranks_as_the_pure_function_does_over_the_same_arms(
        self, con: duckdb.DuckDBPyConnection, text: str, vector: list[float], floor: float | None
    ) -> None:
        arm = arm_candidates(10)
        expected = fuse(
            {
                LEXICAL: _lexical_ranks(con, text, arm),
                DENSE: _dense_ranks(con, vector, arm, floor),
            }
        )
        scope = "" if floor is None else f", min_sim := {floor}"
        hits = hybrid(con, text, vector, 10, scope)
        assert _steps(hits) == [hit.key for hit in expected[:10]]
        assert [hit["rrf"] for hit in hits] == pytest.approx([hit.score for hit in expected[:10]])
        assert [hit["arms"] for hit in hits] == [list(hit.arms) for hit in expected[:10]]

    def test_each_arm_ranks_twenty_steps_at_least(self) -> None:
        assert arm_candidates(3) == ARM_MIN_CANDIDATES


class TestScope:
    def test_excluded_kinds_are_left_out_of_both_arms(self, con: duckdb.DuckDBPyConnection) -> None:
        """The audit quotes the sentence (lexical) and its vector points at caching (dense)."""
        text = "cache invalidation bug stale key"
        everything = hybrid(con, text, CACHING, 20)
        audit = [hit for hit in everything if hit["session_id"] == AUDIT]
        assert [hit["arms"] for hit in audit] == [[LEXICAL, DENSE]]
        assert audit[0]["kind"] == "turn_audit"
        kept = hybrid(con, text, CACHING, 20, ", excluded_kinds := ['turn_audit']")
        assert AUDIT not in {hit["session_id"] for hit in kept}
        assert _steps(kept) == [step for step in _steps(everything) if step[0] != AUDIT]
        # A dense-only hit carries its session's kind too.
        dense_only = next(hit for hit in kept if hit["arms"] == [DENSE])
        assert dense_only["kind"] in {"interactive", "one_shot_job"}

    def test_a_window_and_a_session_narrow_both_arms(self, con: duckdb.DuckDBPyConnection) -> None:
        text = "cache build export"
        third_day = f"TIMESTAMP '{DEFAULT_START + timedelta(days=2):%Y-%m-%d}'"
        fourth_day = f"TIMESTAMP '{DEFAULT_START + timedelta(days=3):%Y-%m-%d}'"
        late = hybrid(con, text, CACHING, 20, f", since_ts := {third_day}")
        assert late
        assert {hit["session_id"] for hit in late} <= {CACHE, AUDIT, OTHER, DEPLOY, TWIN_A, TWIN_B}
        assert any(hit["arms"] == [DENSE] for hit in late)
        # The dense arm's nearest steps are on the third day and after: an end before them
        # leaves it the first two days' steps, and nothing of a later one.
        early = hybrid(con, text, CACHING, 20, f", until_ts := {third_day}")
        assert early
        assert {hit["session_id"] for hit in early} <= {HEAP, QUOTA}
        assert any(DENSE in hit["arms"] for hit in early)
        one_day = hybrid(
            con, text, CACHING, 20, f", since_ts := {third_day}, until_ts := {fourth_day}"
        )
        assert {hit["session_id"] for hit in one_day} == {CACHE}
        assert any(hit["arms"] == [DENSE] for hit in one_day)
        one = hybrid(con, text, MEMORY, 20, f", only_session := '{HEAP}'")
        assert {hit["session_id"] for hit in one} == {HEAP}
        assert any(DENSE in hit["arms"] for hit in one)

    def test_surfaces_that_name_message_keep_the_dense_arm(
        self, con: duckdb.DuckDBPyConnection
    ) -> None:
        """The identifier is in a result, so a search of messages finds it by neither arm."""
        hits = hybrid(con, "ERR_QUOTA_4471", BILLING, 10, ", surfaces := ['message']")
        assert (QUOTA, 2) not in _steps(hits)
        assert any(DENSE in hit["arms"] for hit in hits)
        assert all(hit["matched_in"] in {"message", None} for hit in hits)

    @pytest.mark.parametrize(
        "surfaces", ["['results']", "['arguments']", "['arguments', 'results']"]
    )
    def test_surfaces_that_leave_message_out_leave_the_dense_arm_out(
        self, con: duckdb.DuckDBPyConnection, surfaces: str
    ) -> None:
        """The dense arm reads messages only: no message hit comes back for such a scope."""
        text = "ERR_QUOTA_4471 tail export"
        hits = hybrid(con, text, BILLING, 10, f", surfaces := {surfaces}")
        assert hits
        assert {tuple(hit["arms"]) for hit in hits} == {(LEXICAL,)}
        assert {hit["matched_in"] for hit in hits} <= {"arguments", "results"}
        assert _steps(hits) == _lexical(con, text, 10, f", surfaces := {surfaces}")


class TestWithoutOneOfItsArms:
    def test_without_embeddings_the_ranking_is_the_lexical_one(
        self, built: tuple[LakeLayout, LakeCorpus, Path], tmp_path: Path
    ) -> None:
        layout, corpus, _ = built
        con = _connect(layout, corpus.root, tmp_path / "no-store")
        hits = hybrid(con, "cache invalidation bug", CACHING, 10)
        assert hits
        assert {tuple(hit["arms"]) for hit in hits} == {(LEXICAL,)}
        assert _steps(hits) == _lexical(con, "cache invalidation bug", 10)

    def test_without_a_query_vector_the_ranking_is_the_lexical_one(
        self, con: duckdb.DuckDBPyConnection
    ) -> None:
        """A scalar subquery that finds no vector is NULL, and NULL is near nothing."""
        for vector in ("NULL", "(SELECT embedding FROM message_embeddings WHERE uuid = 'no-such')"):
            cursor = con.execute(
                f"SELECT session_id, step_id, arms, sim FROM hybrid_search('cache layer', {vector}, 20)"
            )
            rows = cursor.fetchall()
            assert rows
            assert {tuple(arms) for _, _, arms, _ in rows} == {(LEXICAL,)}
            assert {sim for *_, sim in rows} == {None}
            assert [(session_id, step_id) for session_id, step_id, *_ in rows] == _lexical(
                con, "cache layer", 20
            )
        assert hybrid(con, "jvm crashes oom killer", None, 5) == []

    def test_without_a_text_index_it_refuses_as_search_text_does(
        self, built: tuple[LakeLayout, LakeCorpus, Path], tmp_path: Path
    ) -> None:
        _, corpus, store = built
        con = duckdb.connect()
        register(
            con, corpus.root, lance_uri=store, text_index=TextIndexLayout.under(tmp_path / "none")
        )
        with pytest.raises(duckdb.InvalidInputException) as raised:
            hybrid(con, "cache", CACHING)
        refusal = text_search.Refusal.parse(str(raised.value))
        assert refusal is not None
        assert "`atif-sql materialize`" in refusal.hint
        described = con.execute("DESCRIBE SELECT * FROM hybrid_search('x', ?, 3)", [CACHING])
        assert [(row[0], row[1]) for row in described.fetchall()] == list(HYBRID_SEARCH_COLUMNS)

    def test_a_connection_without_the_embeddings_surface_has_no_hybrid_search(
        self, built: tuple[LakeLayout, LakeCorpus, Path]
    ) -> None:
        layout, corpus, _ = built
        con = duckdb.connect()
        register(con, corpus.root, skip_vss=True, text_index=TextIndexLayout.under(layout.root))
        with pytest.raises(duckdb.CatalogException):
            hybrid(con, "cache", CACHING)


def test_a_step_from_a_session_the_index_has_not_taken_is_not_counted_as_holding_no_word(
    tmp_path: Path,
) -> None:
    """What the lexical arm could not look at is taken one place behind its dense rank."""
    corpus, store = _write_corpus(tmp_path / "corpus")
    layout = LakeLayout(tmp_path / "lake")
    rebuild_lake(layout, [corpus], text_index=TextIndexConfig(author_prefix_rules=AUDIT_RULES))
    text_dir = TextIndexLayout.under(layout.root).text_dir
    writer = duckdb.connect()
    writer.execute("LOAD lance")
    writer.execute(f"ATTACH '{text_dir}' AS lagging (TYPE LANCE)")
    before = _connect(layout, corpus.root, store)
    indexed = hybrid(before, "changelog killer", MEMORY, 5, f", min_sim := {FLOOR}")
    before.close()
    writer.execute(f"DELETE FROM lagging.main.{PASSAGES_TABLE} WHERE session_id = ?", [HEAP])
    writer.close()
    con = _connect(layout, corpus.root, store)
    lagging = hybrid(con, "changelog killer", MEMORY, 5, f", min_sim := {FLOOR}")
    assert _steps(indexed) == [(OTHER, 1), (OTHER, 2), (HEAP, 2), (HEAP, 1)]
    assert _steps(lagging) == [(OTHER, 1), (HEAP, 2), (OTHER, 2), (HEAP, 1)]
    assert lagging[1]["arms"] == [DENSE]
    assert lagging[1]["rrf"] == pytest.approx(
        DENSE_WEIGHT / (RRF_K + 1) + LEXICAL_WEIGHT / (RRF_K + 1 + ASSUMED_BEHIND)
    )
    # Its kind is unknown there, so it reads as a session with none.
    assert lagging[1]["kind"] is None


def test_every_corpus_names_each_hits_corpus_in_both_arms(tmp_path: Path) -> None:
    first, first_store = _write_corpus(tmp_path / "one" / "first")
    second_root = tmp_path / "two" / "second"
    write_session(
        second_root,
        OTHER,
        [
            Turn("The cache in the second corpus was fine.", source="user"),
            Turn("Noted: the cache held up through the whole run."),
        ],
    )
    second_store = write_lance_rows(
        tmp_path / "two" / "store", [(_uuid(OTHER, 2), _toward(CACHING, ELSEWHERE, 0.05))], dim=6
    )
    second = LakeCorpus(root=second_root, agent="claude-code")
    layout = LakeLayout(tmp_path / "lake")
    rebuild_lake(
        layout, [first, second], text_index=TextIndexConfig(author_prefix_rules=AUDIT_RULES)
    )
    con = _connect(layout, first.root, None, all_corpora=True, stores=[first_store, second_store])
    hits = hybrid(con, "cache", CACHING, 30)
    by_corpus = {hit["corpus"] for hit in hits}
    assert by_corpus == {"first", "second"}
    second_hit = next(hit for hit in hits if hit["corpus"] == "second" and hit["step_id"] == 2)
    assert second_hit["arms"] == [LEXICAL, DENSE]

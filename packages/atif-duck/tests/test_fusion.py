# SPDX-License-Identifier: Apache-2.0

"""The pure fusion rule: the lexical arm leads, and the dense arm raises a step and never lowers it.

Properties first (Hypothesis), then the facts the module's docstring states
about its constants, each as arithmetic a reader can check.
``test_hybrid_search.py`` holds the SQL of ``hybrid_search`` to this function
over the same arms.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from hypothesis import given, strategies as st

from atif_duck.domain.fusion import (
    ARM_MIN_CANDIDATES,
    ARMS,
    ASSUMED_BEHIND,
    DENSE,
    DENSE_WEIGHT,
    LEXICAL,
    LEXICAL_LEAD,
    LEXICAL_WEIGHT,
    RRF_K,
    TOP_TEN_REACH,
    Rankable,
    arm_candidates,
    fuse,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

_KEYS = st.tuples(st.sampled_from(["a", "b", "c"]), st.integers(min_value=1, max_value=12))

#: An arm's ranking: distinct step keys, best first.
_RANKING = st.lists(_KEYS, unique=True, max_size=20)


def _order[Key: Rankable](lexical: Sequence[Key], dense: Sequence[Key]) -> list[Key]:
    return [hit.key for hit in fuse({LEXICAL: lexical, DENSE: dense})]


class TestProperties:
    @given(_RANKING, _RANKING)
    def test_the_order_the_arms_are_given_in_does_not_matter(
        self, lexical: list[tuple[str, int]], dense: list[tuple[str, int]]
    ) -> None:
        assert fuse({LEXICAL: lexical, DENSE: dense}) == fuse({DENSE: dense, LEXICAL: lexical})

    @given(_RANKING, _RANKING)
    def test_every_step_either_arm_found_is_ranked_once_with_the_arms_that_found_it(
        self, lexical: list[tuple[str, int]], dense: list[tuple[str, int]]
    ) -> None:
        fused = fuse({LEXICAL: lexical, DENSE: dense})
        assert sorted(hit.key for hit in fused) == sorted({*lexical, *dense})
        for hit in fused:
            assert hit.arms == tuple(
                arm for arm, found in ((LEXICAL, lexical), (DENSE, dense)) if hit.key in found
            )
            assert set(hit.ranks) == set(hit.arms)
        scores = [hit.score for hit in fused]
        assert scores == sorted(scores, reverse=True)

    @given(st.lists(_KEYS, unique=True, min_size=1, max_size=20), _RANKING)
    def test_the_lexical_arms_first_step_is_the_fused_first_step(
        self, lexical: list[tuple[str, int]], dense: list[tuple[str, int]]
    ) -> None:
        """Whatever the dense arm says, and whether or not it could rank that step."""
        assert _order(lexical, dense)[0] == lexical[0]

    @given(_RANKING, _RANKING)
    def test_a_step_passes_a_better_lexical_hit_only_if_the_dense_arm_ranks_it_above_that_hits_rank(
        self, lexical: list[tuple[str, int]], dense: list[tuple[str, int]]
    ) -> None:
        """A step that merely has a dense rank passes nothing: the rank has to beat the other's."""
        order = _order(lexical, dense)
        for rank, better in enumerate(lexical, start=1):
            for worse in lexical[rank:]:
                if order.index(worse) < order.index(better):
                    assert worse in dense
                    assert dense.index(worse) + 1 < rank

    @given(_RANKING, _RANKING)
    def test_the_dense_arm_never_lowers_a_lexical_hit(
        self, lexical: list[tuple[str, int]], dense: list[tuple[str, int]]
    ) -> None:
        """Every lexical hit scores at least what it scores with no dense arm at all."""
        alone = {hit.key: hit.score for hit in fuse({LEXICAL: lexical})}
        for hit in fuse({LEXICAL: lexical, DENSE: dense}):
            if hit.key in alone:
                assert hit.score >= alone[hit.key]

    @given(_RANKING, _RANKING, st.data())
    def test_a_better_rank_in_one_arm_never_lowers_a_steps_fused_score(
        self, lexical: list[tuple[str, int]], dense: list[tuple[str, int]], data: st.DataObject
    ) -> None:
        arm = data.draw(st.sampled_from(ARMS))
        ranking = {LEXICAL: lexical, DENSE: dense}[arm]
        if len(ranking) < 2:
            return
        at = data.draw(st.integers(min_value=1, max_value=len(ranking) - 1))
        promoted = [*ranking[: at - 1], ranking[at], ranking[at - 1], *ranking[at + 1 :]]
        before = {hit.key: hit.score for hit in fuse({LEXICAL: lexical, DENSE: dense})}
        after = {
            hit.key: hit.score for hit in fuse({LEXICAL: lexical, DENSE: dense} | {arm: promoted})
        }
        assert after[ranking[at]] >= before[ranking[at]]

    @given(
        st.integers(min_value=1, max_value=60),
        st.integers(min_value=1, max_value=60),
    )
    def test_of_two_steps_with_one_lexical_rank_the_one_the_dense_arm_found_is_first(
        self, rank: int, near: int
    ) -> None:
        """Ties in an arm share a rank, so "otherwise equal" is exact here."""
        fused = fuse({LEXICAL: {"alone": rank, "both": rank}, DENSE: {"both": near}})
        assert [hit.key for hit in fused] == ["both", "alone"]
        assert fused[0].arms == (LEXICAL, DENSE)
        assert fused[0].score > fused[1].score

    @given(st.integers(min_value=1, max_value=60), st.integers(min_value=1, max_value=60))
    def test_a_step_both_arms_found_outscores_the_same_dense_rank_found_alone(
        self, rank: int, near: int
    ) -> None:
        fused = fuse({LEXICAL: {"both": rank}, DENSE: {"both": near, "alone": near}})
        assert [hit.key for hit in fused] == ["both", "alone"]

    @given(st.integers(min_value=1, max_value=60))
    def test_what_an_arm_could_not_rank_is_taken_one_place_behind_the_other_arms_rank(
        self, rank: int
    ) -> None:
        """The same treatment for the same ignorance, in either arm."""
        behind = rank + ASSUMED_BEHIND
        no_dense = fuse({LEXICAL: {"x": rank}})[0]
        assert no_dense.score == pytest.approx(
            LEXICAL_WEIGHT / (RRF_K + rank) + DENSE_WEIGHT / (RRF_K + behind)
        )
        assert no_dense.arms == (LEXICAL,)
        no_index = fuse({DENSE: {"x": rank}}, unindexed={"x"})[0]
        assert no_index.score == pytest.approx(
            DENSE_WEIGHT / (RRF_K + rank) + LEXICAL_WEIGHT / (RRF_K + behind)
        )
        assert no_index.arms == (DENSE,)
        # Where the lexical arm did look and found none of the words, the step has its dense share.
        looked = fuse({DENSE: {"x": rank}})[0]
        assert looked.score == pytest.approx(DENSE_WEIGHT / (RRF_K + rank))


class TestWhatFollowsFromTheConstants:
    def test_an_identifier_the_dense_arm_cannot_read_stays_first(self) -> None:
        """The words are in a tool result; every hit below it has a vector and a dense rank."""
        fused = fuse({LEXICAL: ["exact", "talk-1", "talk-2"], DENSE: ["talk-1", "talk-2", "noise"]})
        assert [hit.key for hit in fused] == ["exact", "talk-1", "talk-2", "noise"]
        assert fused[0].arms == (LEXICAL,)

    def test_with_few_steps_embedded_the_lexical_arms_best_hit_is_first(self) -> None:
        """Weak hits that have vectors do not pass a strong one that has none, nor the reverse."""
        lexical = ["best", "weak-1", "weak-2", "weak-3"]
        assert _order(lexical, ["weak-2", "weak-3"])[0] == "best"
        assert _order(lexical, ["best"])[0] == "best"
        # The best hit has a vector, the dense arm ranks it last, and the others have none.
        assert _order(lexical, ["elsewhere-1", "elsewhere-2", "best"])[:2] == ["best", "weak-1"]

    def test_a_dense_rank_worse_than_the_lexical_rank_counts_as_the_lexical_rank(self) -> None:
        low = fuse({LEXICAL: {"x": 2}, DENSE: {"x": 40}})[0]
        same = fuse({LEXICAL: {"x": 2}, DENSE: {"x": 2}})[0]
        assert low.score == same.score
        assert low.ranks == {LEXICAL: 2, DENSE: 40}

    def test_the_dense_arm_moves_a_step_up_by_a_few_places(self) -> None:
        """The figures the module's docstring gives."""
        lexical = [f"l{place:02d}" for place in range(1, 31)]
        assert _order(lexical, ["l03"]).index("l03") + 1 == 2
        assert _order(lexical, ["l10"]).index("l10") + 1 == 6
        assert _order(lexical, [f"l{TOP_TEN_REACH:02d}"]).index(f"l{TOP_TEN_REACH:02d}") + 1 == 10
        below = f"l{TOP_TEN_REACH + 1:02d}"
        assert _order(lexical, [below]).index(below) + 1 == 11

    def test_a_step_only_the_dense_arm_found_never_outranks_the_lexical_arms_lead(self) -> None:
        """What fusion does not do: lift an answer that shares no word above 42 word matches."""
        lexical = [f"word-match-{place:02d}" for place in range(1, 61)]
        dense = [f"meaning-only-{place:02d}" for place in range(1, 61)]
        fused = _order(lexical, dense)
        assert fused[:LEXICAL_LEAD] == lexical[:LEXICAL_LEAD]
        assert fused[LEXICAL_LEAD] == "meaning-only-01"
        assert LEXICAL_LEAD == 42

    def test_where_the_lexical_arm_finds_little_the_dense_arm_fills_the_places_left(self) -> None:
        """What it does: three word matches, then the answer by meaning."""
        fused = fuse({LEXICAL: ["w1", "w2", "w3"], DENSE: ["answer", "near"]})
        assert [hit.key for hit in fused] == ["w1", "w2", "w3", "answer", "near"]
        assert [hit.arms for hit in fused[3:]] == [(DENSE,), (DENSE,)]

    def test_a_step_from_a_session_the_index_has_not_taken_is_not_counted_as_holding_no_word(
        self,
    ) -> None:
        indexed = [hit.key for hit in fuse({LEXICAL: ["w1", "w2", "w3"], DENSE: ["new"]})]
        lagging = [
            hit.key
            for hit in fuse({LEXICAL: ["w1", "w2", "w3"], DENSE: ["new"]}, unindexed={"new"})
        ]
        assert indexed == ["w1", "w2", "w3", "new"]
        assert lagging == ["w1", "new", "w2", "w3"]

    def test_ties_come_in_the_keys_own_order(self) -> None:
        """Session then step decides, as the SQL orders them."""
        tied = fuse({LEXICAL: {("s", 10): 1, ("s", 9): 1}})
        assert tied[0].score == tied[1].score
        assert [hit.key for hit in tied] == [("s", 9), ("s", 10)]
        dense = fuse({DENSE: {("t", 2): 3, ("s", 7): 3}})
        assert [hit.key for hit in dense] == [("s", 7), ("t", 2)]

    def test_an_arm_ranks_two_steps_per_hit_wanted_and_twenty_at_least(self) -> None:
        assert arm_candidates(1) == ARM_MIN_CANDIDATES == 20
        assert arm_candidates(10) == 20
        assert arm_candidates(100) == 200
        assert arm_candidates(10) >= TOP_TEN_REACH

    @pytest.mark.parametrize(
        ("rankings", "weights", "k"),
        [
            ({LEXICAL: ["x"]}, {LEXICAL: 2.0, DENSE: 1.0}, -1),
            ({LEXICAL: ["x"]}, {LEXICAL: 0.0, DENSE: 1.0}, 20),
            ({LEXICAL: ["x"]}, {LEXICAL: 2.0}, 20),
            ({"fuzzy": ["x"]}, {LEXICAL: 2.0, DENSE: 1.0}, 20),
            ({LEXICAL: {"x": 0}}, {LEXICAL: 2.0, DENSE: 1.0}, 20),
        ],
    )
    def test_a_rule_that_cannot_rank_is_refused(
        self, rankings: dict[str, object], weights: dict[str, float], k: int
    ) -> None:
        with pytest.raises(ValueError, match=r"arms are|positive weight|counted from 1"):
            fuse(rankings, weights=weights, k=k)  # type: ignore[arg-type]

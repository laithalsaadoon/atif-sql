# SPDX-License-Identifier: Apache-2.0

"""The text index's pure rules: what a passage is, what the state file says, what a sync does.

Everything here is :mod:`atif_duck.domain.text_index` with no lake and no
dataset. The passage rule (windows of a text, the opening and ending of a
long tool result) is held to its invariants by property tests, and so is the
plan that decides whether a sync rebuilds, reloads a corpus, or replaces the
sessions the lake changed. The last test checks the one thing the SQL twin of
the rule leans on: DuckDB cuts a text where Python does.
"""

from __future__ import annotations

import json
from typing import Any

import duckdb
import pytest
from hypothesis import given, settings as hyp_settings, strategies as st

from atif_duck.domain import text_index as domain
from atif_duck.domain.text_index import (
    DEFAULT_RESULT_CHARS,
    INDEX_OPTIONS,
    MAX_TOKEN_CHARS,
    PASSAGE_CHARS,
    PASSAGE_OVERLAP,
    RESULT_GAP,
    SyncPlan,
    TextIndexIdentity,
    TextIndexState,
    capped_result,
    parse_state,
    plan_sync,
    result_bounds,
    result_passages,
    windows,
)

# ---------------------------------------------------------------------------
# The passage rule
# ---------------------------------------------------------------------------

_TEXT = st.text(max_size=400)
_SIZE = st.integers(min_value=1, max_value=64)


@st.composite
def _size_and_overlap(draw: st.DrawFn) -> tuple[int, int]:
    size = draw(_SIZE)
    return size, draw(st.integers(min_value=0, max_value=size - 1))


class TestWindows:
    @given(text=_TEXT, cut=_size_and_overlap())
    def test_the_windows_less_their_overlaps_are_the_text(
        self, text: str, cut: tuple[int, int]
    ) -> None:
        size, overlap = cut
        pieces = windows(text, size, overlap)
        assert "".join([*pieces[:1], *(piece[overlap:] for piece in pieces[1:])]) == text

    @given(text=_TEXT, cut=_size_and_overlap())
    def test_every_window_but_the_last_is_full_and_none_is_empty(
        self, text: str, cut: tuple[int, int]
    ) -> None:
        size, overlap = cut
        pieces = windows(text, size, overlap)
        assert all(len(piece) == size for piece in pieces[:-1])
        assert all(0 < len(piece) <= size for piece in pieces)
        if len(pieces) > 1:
            # The last window is never inside the one before it.
            assert len(pieces[-1]) > overlap
        assert (len(pieces) <= 1) == (len(text) <= size)

    @given(text=_TEXT, cut=_size_and_overlap(), data=st.data())
    def test_a_run_no_longer_than_the_overlap_plus_one_is_whole_in_a_window(
        self, text: str, cut: tuple[int, int], data: st.DataObject
    ) -> None:
        size, overlap = cut
        if not text:
            return
        start = data.draw(st.integers(min_value=0, max_value=len(text) - 1))
        length = data.draw(st.integers(min_value=1, max_value=overlap + 1))
        end = min(start + length, len(text))
        stride = size - overlap
        spans = [
            (index * stride, index * stride + len(piece))
            for index, piece in enumerate(windows(text, size, overlap))
        ]
        assert any(first <= start and end <= last for first, last in spans)

    def test_a_longer_run_can_be_cut_in_every_window_that_holds_part_of_it(self) -> None:
        """What the rule does NOT promise: ``cde`` is three characters and the overlap is one."""
        pieces = windows("abcdefgh", 4, 1)
        assert pieces == ("abcd", "defg", "gh")
        assert not any("cde" in piece for piece in pieces)

    def test_a_word_across_the_end_of_a_window_is_whole_in_the_next(self) -> None:
        text = "x" * 1993 + " straddleplatypus " + "y" * 3000
        pieces = windows(text)
        assert "straddleplatypus" not in pieces[0]
        assert "straddleplatypus" in pieces[1]

    def test_the_overlap_is_the_longest_word_the_index_keeps(self) -> None:
        assert PASSAGE_OVERLAP == MAX_TOKEN_CHARS
        assert ("max_token_length", str(MAX_TOKEN_CHARS)) in INDEX_OPTIONS

    def test_an_empty_text_has_no_window(self) -> None:
        assert windows("") == ()

    def test_a_window_holds_at_least_one_character(self) -> None:
        with pytest.raises(ValueError, match="at least one character"):
            windows("abc", 0)

    def test_an_overlap_is_less_than_the_window(self) -> None:
        with pytest.raises(ValueError, match="less than their size"):
            windows("abc", 4, 4)

    def test_the_default_windows_are_a_passage_long_and_overlap(self) -> None:
        stride = PASSAGE_CHARS - PASSAGE_OVERLAP
        text = "".join(chr(ord("a") + index % 26) for index in range(2 * PASSAGE_CHARS + 5))
        pieces = windows(text)
        assert [len(piece) for piece in pieces] == [
            PASSAGE_CHARS,
            PASSAGE_CHARS,
            len(text) - 2 * stride,
        ]
        assert pieces[1] == text[stride : stride + PASSAGE_CHARS]


class TestCappedResult:
    @given(text=_TEXT, cap=st.integers(min_value=1, max_value=120))
    def test_a_long_result_is_exactly_the_cap_and_keeps_both_ends(
        self, text: str, cap: int
    ) -> None:
        capped = capped_result(text, cap)
        if len(text) <= cap:
            assert capped == text
            return
        head, tail = result_bounds(cap)
        assert len(capped) == cap
        assert capped.startswith(text[:head])
        assert capped[head] == RESULT_GAP
        assert capped.endswith(text[len(text) - tail :])
        assert head + len(RESULT_GAP) + tail == cap

    @given(text=_TEXT)
    def test_a_cap_of_zero_reads_the_whole_result(self, text: str) -> None:
        assert capped_result(text, 0) == text
        assert "".join(result_passages(text, 0)) == text

    @given(cap=st.integers(min_value=1, max_value=100_000))
    def test_the_ending_gets_a_quarter_of_the_cap(self, cap: int) -> None:
        head, tail = result_bounds(cap)
        assert tail == cap // 4
        assert head >= 0
        assert head + 1 + tail == cap

    def test_the_default_cap_is_one_passage_of_1499_and_500(self) -> None:
        assert result_bounds(DEFAULT_RESULT_CHARS) == (1499, 500)
        text = "a" * 3000 + "z" * 3000
        passages = result_passages(text)
        assert len(passages) == 1
        assert passages[0] == "a" * 1499 + "\n" + "z" * 500

    @given(text=_TEXT, cap=st.integers(min_value=0, max_value=120))
    def test_every_result_passage_fits_a_window(self, text: str, cap: int) -> None:
        assert all(len(piece) <= PASSAGE_CHARS for piece in result_passages(text, cap))

    def test_a_cap_above_the_passage_size_is_cut_into_windows(self) -> None:
        passages = result_passages("q" * 20_000, 5000)
        assert [len(piece) for piece in passages] == [2000, 2000, 5000 - 2 * (2000 - 255)]


# ---------------------------------------------------------------------------
# The state file and the sync plan
# ---------------------------------------------------------------------------


def _state(snapshot_id: int = 7, **corpora: str) -> TextIndexState:
    return TextIndexState(
        identity=TextIndexIdentity.current(),
        snapshot_id=snapshot_id,
        corpora=dict(corpora) or {"main": "t1"},
        passages=dict.fromkeys(corpora or {"main": "t1"}, 3),
        updated_at="2026-08-22T00:00:00+00:00",
    )


class TestState:
    @given(
        snapshot=st.integers(min_value=0, max_value=10**9),
        corpora=st.dictionaries(st.text(min_size=1, max_size=12), st.text(max_size=30), max_size=4),
        cap=st.integers(min_value=0, max_value=10**6),
    )
    def test_a_written_state_reads_back_equal(
        self, snapshot: int, corpora: dict[str, str], cap: int
    ) -> None:
        state = TextIndexState(
            identity=TextIndexIdentity.current(cap),
            snapshot_id=snapshot,
            corpora=corpora,
            passages={name: len(name) for name in corpora},
            updated_at="2026-08-22T00:00:00+00:00",
        )
        decoded = parse_state(json.loads(json.dumps(state.as_dict())))
        assert decoded is not None
        assert decoded.snapshot_id == snapshot
        assert decoded.corpora == corpora
        assert decoded.passages == state.passages
        assert domain.identity_matches(decoded, cap)
        assert domain.identity_matches(decoded, cap + 1) is False

    def test_the_author_rules_are_part_of_what_a_dataset_was_built_with(self) -> None:
        """Other rules give sessions other kinds, so they make another dataset."""
        rules = (("audit_prompt", "Audit this turn"),)
        plain = _state()
        assert "author_prefix_rules" not in plain.as_dict(), "no rule, the state file it always had"
        assert domain.identity_matches(plain, DEFAULT_RESULT_CHARS)
        assert not domain.identity_matches(plain, DEFAULT_RESULT_CHARS, rules)
        ruled = TextIndexState(
            identity=TextIndexIdentity.current(DEFAULT_RESULT_CHARS, rules),
            snapshot_id=7,
            corpora={"main": "t1"},
        )
        decoded = parse_state(json.loads(json.dumps(ruled.as_dict())))
        assert decoded is not None
        assert decoded.identity.author_prefix_rules == rules
        assert domain.identity_matches(decoded, DEFAULT_RESULT_CHARS, rules)
        assert not domain.identity_matches(decoded, DEFAULT_RESULT_CHARS)
        assert not domain.identity_matches(
            decoded, DEFAULT_RESULT_CHARS, (("harness", "Audit this turn"),)
        )
        broken = {**ruled.as_dict(), "author_prefix_rules": [["audit_prompt"]]}
        assert parse_state(broken) is None

    def test_a_dataset_whose_kinds_a_built_in_audit_rule_gave_is_another_identity(self) -> None:
        """A version 2 dataset with no configured rule holds ``turn_audit`` kinds no rule gives: stale."""
        record = _state().as_dict()
        assert "author_prefix_rules" not in record
        record["text_index_version"] = 2
        earlier = parse_state(record)
        assert earlier is not None
        assert not domain.identity_matches(earlier, DEFAULT_RESULT_CHARS)

    @pytest.mark.parametrize(
        "payload",
        [
            None,
            [],
            "state",
            {},
            {"text_index_version": "1"},
            _state().as_dict() | {"lake_snapshot_id": True},
            _state().as_dict() | {"corpora": ["main"]},
            _state().as_dict() | {"passages": {"main": "three"}},
            _state().as_dict() | {"index_options": {"stem": 1}},
        ],
    )
    def test_anything_else_is_no_state(self, payload: object) -> None:
        assert parse_state(payload) is None

    def test_the_file_records_the_options_the_index_was_built_with(self) -> None:
        recorded = _state().as_dict()
        assert recorded["index_options"] == {
            "base_tokenizer": "'simple'",
            "stem": "true",
            "language": "'English'",
            "remove_stop_words": "true",
            "max_token_length": "255",
        }
        assert recorded["passage_chars"] == 2000
        assert recorded["passage_overlap"] == 255
        assert recorded["result_chars"] == 2000
        assert recorded["text_index_version"] == domain.TEXT_INDEX_VERSION

    def test_a_file_from_before_windows_overlapped_is_another_identity(self) -> None:
        """An index built by the first version of the rule is stale, not missing."""
        record = _state().as_dict()
        del record["passage_overlap"]
        record["text_index_version"] = 1
        record["index_options"].pop("max_token_length")
        older = parse_state(json.loads(json.dumps(record)))
        assert older is not None
        assert older.identity.passage_overlap == 0
        assert not domain.identity_matches(older, DEFAULT_RESULT_CHARS)
        assert _plan(older).rebuild


def _plan(state: TextIndexState | None, **overrides: Any) -> SyncPlan:
    arguments: dict[str, Any] = {
        "result_chars": DEFAULT_RESULT_CHARS,
        "lake_corpora": {"main": "t1"},
        "snapshot_id": 7,
        "oldest_snapshot_id": 1,
        "dataset_present": True,
    } | overrides
    return plan_sync(state, **arguments)


class TestPlan:
    def test_no_state_or_no_dataset_or_another_identity_rebuilds(self) -> None:
        assert _plan(None).rebuild
        assert _plan(_state(), dataset_present=False).rebuild
        assert _plan(_state(), result_chars=8000).rebuild

    def test_a_state_at_the_lakes_position_has_nothing_to_do(self) -> None:
        assert _plan(_state()).idle

    def test_a_later_snapshot_is_read_from_the_change_feed(self) -> None:
        plan = _plan(_state(snapshot_id=5))
        assert plan == SyncPlan(changed=("main",))

    def test_expired_snapshots_reload_the_corpus(self) -> None:
        plan = _plan(_state(snapshot_id=3), oldest_snapshot_id=6)
        assert plan == SyncPlan(reload=("main",))

    def test_a_corpus_loaded_from_scratch_is_reloaded_and_a_new_one_loaded(self) -> None:
        plan = _plan(_state(snapshot_id=5), lake_corpora={"main": "t2", "codex": "t9"})
        assert plan == SyncPlan(reload=("codex", "main"))

    def test_a_corpus_the_lake_dropped_is_dropped(self) -> None:
        plan = _plan(_state(main="t1", gone="t0"))
        assert plan == SyncPlan(drop=("gone",))

    @given(
        recorded=st.integers(min_value=0, max_value=50),
        newest=st.integers(min_value=0, max_value=50),
        oldest=st.integers(min_value=0, max_value=50),
    )
    def test_a_plan_never_reads_a_change_feed_it_cannot(
        self, recorded: int, newest: int, oldest: int
    ) -> None:
        plan = _plan(_state(snapshot_id=recorded), snapshot_id=newest, oldest_snapshot_id=oldest)
        if plan.changed:
            assert oldest <= recorded + 1 <= newest
        assert plan.idle is (recorded == newest)


@hyp_settings(max_examples=25, deadline=None)
@given(text=st.text(alphabet=st.characters(codec="utf-8", exclude_characters="\x00"), max_size=60))
def test_duckdb_cuts_a_text_where_python_does(text: str) -> None:
    """``length``, ``substr``, ``left`` and ``right`` count code points, as the pure rule does."""
    con = duckdb.connect()
    try:
        row = con.execute(
            "SELECT length(?), left(?, 5) || chr(10) || right(?, 3), "
            "list_transform(CASE WHEN length(?) = 0 THEN [] WHEN length(?) <= 7 THEN [0] "
            "ELSE range(0, length(?) - 2, 5) END, lambda o: substr(?, o + 1, 7))",
            [text] * 7,
        ).fetchone()
    finally:
        con.close()
    assert row is not None
    assert row[0] == len(text)
    assert row[1] == text[:5] + "\n" + text[max(len(text) - 3, 0) :]
    assert tuple(row[2]) == windows(text, 7, 2)

# SPDX-License-Identifier: Apache-2.0

"""Pure-domain tests: quiescence edges, watermark delta, plan determinism, layout."""

from __future__ import annotations

import math
from pathlib import Path

from corpus_fixtures import CountingWatermark, path_check_budget
from hypothesis import given, strategies as st

from atif_corpus.domain.layout import CorpusLayout
from atif_corpus.domain.sessions import (
    NANOS_PER_SECOND,
    QuiescencePolicy,
    SessionSource,
    WatermarkIndex,
    build_plan,
    owns_path,
)
from atif_corpus.domain.watermark import diff_source_mtimes

NOW = 1_000_000 * NANOS_PER_SECOND


def _session(session_id: str, mtimes: dict[str, int]) -> SessionSource:
    main = f"/src/-proj/{session_id}.jsonl"
    return SessionSource(
        session_id=session_id,
        session_jsonl=main,
        source_mtimes={main: mtimes.pop("__main__", NOW - 3600 * NANOS_PER_SECOND), **mtimes},
    )


class TestQuiescence:
    policy = QuiescencePolicy(quiesce_seconds=300)

    def test_fresh_write_is_live(self) -> None:
        assert not self.policy.is_quiescent(NOW - 10 * NANOS_PER_SECOND, NOW)

    def test_old_write_is_quiescent(self) -> None:
        assert self.policy.is_quiescent(NOW - 3600 * NANOS_PER_SECOND, NOW)

    def test_boundary_is_inclusive(self) -> None:
        exactly = NOW - 300 * NANOS_PER_SECOND
        assert self.policy.is_quiescent(exactly, NOW)
        assert not self.policy.is_quiescent(exactly + 1, NOW)

    def test_future_mtime_stays_skipped_but_warns_loudly(self) -> None:
        """A clock step on the writing host makes is_quiescent false FOREVER,
        so the session starves in skipped_live. Staying skipped is right;
        starving MUTELY is not — the operator has to be able to see it."""
        from loguru import logger

        warnings: list[str] = []
        sink_id = logger.add(lambda message: warnings.append(str(message)), level="WARNING")
        try:
            assert not self.policy.is_quiescent(NOW + 3600 * NANOS_PER_SECOND, NOW)
        finally:
            logger.remove(sink_id)

        assert len(warnings) == 1
        assert "FUTURE" in warnings[0]
        assert "3600.0s" in warnings[0]

    def test_normal_mtime_does_not_warn(self) -> None:
        from loguru import logger

        warnings: list[str] = []
        sink_id = logger.add(lambda message: warnings.append(str(message)), level="WARNING")
        try:
            self.policy.is_quiescent(NOW - 3600 * NANOS_PER_SECOND, NOW)
            self.policy.is_quiescent(NOW, NOW)
        finally:
            logger.remove(sink_id)
        assert warnings == []


class TestWatermarkDelta:
    def test_partitions_added_modified_removed(self) -> None:
        previous = {"/a": 1, "/b": 2, "/c": 3}
        current = {"/b": 2, "/c": 9, "/d": 4}
        delta = diff_source_mtimes(previous, current)
        assert delta.added == ("/d",)
        assert delta.modified == ("/c",)
        assert delta.removed == ("/a",)
        assert delta.touched == ("/d", "/c")
        assert delta.changed_count == 3

    def test_backwards_mtime_counts_as_modified(self) -> None:
        delta = diff_source_mtimes({"/a": 100}, {"/a": 50})
        assert delta.modified == ("/a",)

    def test_identical_scans_are_empty(self) -> None:
        scan = {"/a": 1, "/b": 2}
        assert diff_source_mtimes(scan, dict(scan)).is_empty


class TestBuildPlan:
    policy = QuiescencePolicy(quiesce_seconds=300)

    def test_live_session_is_skipped(self) -> None:
        live = _session("s-live", {"__main__": NOW - 10 * NANOS_PER_SECOND})
        plan = build_plan([live], watermark={}, policy=self.policy, now_ns=NOW)
        assert plan.skipped_live == (live,)
        assert plan.is_noop

    def test_quiescent_and_stale_is_materialized(self) -> None:
        stale = _session("s-stale", {})
        plan = build_plan([stale], watermark={}, policy=self.policy, now_ns=NOW)
        assert plan.to_materialize == (stale,)

    def test_quiescent_and_fresh_is_up_to_date(self) -> None:
        fresh = _session("s-fresh", {})
        plan = build_plan(
            [fresh], watermark=dict(fresh.source_mtimes), policy=self.policy, now_ns=NOW
        )
        assert plan.up_to_date == (fresh,)
        assert plan.is_noop

    def test_force_rematerializes_fresh_but_not_live(self) -> None:
        fresh = _session("s-fresh", {})
        live = _session("s-live", {"__main__": NOW - 10 * NANOS_PER_SECOND})
        plan = build_plan(
            [fresh, live],
            watermark={**fresh.source_mtimes, **live.source_mtimes},
            policy=self.policy,
            now_ns=NOW,
            force=True,
        )
        assert plan.to_materialize == (fresh,)
        assert plan.skipped_live == (live,)

    def test_side_file_change_alone_makes_session_stale(self) -> None:
        side = "/src/-proj/s-1/subagents/workflows/wf_1/agent-a.jsonl"
        session = _session("s-1", {side: NOW - 3600 * NANOS_PER_SECOND})
        recorded = dict(session.source_mtimes)
        recorded[side] -= 1  # side-file moved; main file did not
        plan = build_plan([session], watermark=recorded, policy=self.policy, now_ns=NOW)
        assert plan.to_materialize == (session,)

    def test_deleted_side_file_makes_session_stale(self) -> None:
        session = _session("s-1", {})
        recorded = dict(session.source_mtimes)
        recorded["/src/-proj/s-1/subagents/agent-gone.jsonl"] = 123
        plan = build_plan([session], watermark=recorded, policy=self.policy, now_ns=NOW)
        assert plan.to_materialize == (session,)

    def test_plan_is_deterministic_and_sorted(self) -> None:
        sessions = [_session(f"s-{i}", {}) for i in (3, 1, 2)]
        plan_a = build_plan(sessions, watermark={}, policy=self.policy, now_ns=NOW)
        plan_b = build_plan(list(reversed(sessions)), watermark={}, policy=self.policy, now_ns=NOW)
        assert plan_a == plan_b
        assert [s.session_id for s in plan_a.to_materialize] == ["s-1", "s-2", "s-3"]


class TestStalenessConsumesTheDeltaRule:
    """_is_stale delegates to diff_source_mtimes, so the ported rule has
    exactly one home. These pin the delegation: every partition of a
    SourceDelta must be enough on its own to make a session stale, and an
    empty delta must not be."""

    policy = QuiescencePolicy(quiesce_seconds=300)

    def _stale(self, session: SessionSource, watermark: dict[str, int]) -> bool:
        plan = build_plan([session], watermark=watermark, policy=self.policy, now_ns=NOW)
        return plan.to_materialize == (session,)

    def test_each_delta_partition_alone_makes_a_session_stale(self) -> None:
        session = _session(
            "s-1", {"/src/-proj/s-1/subagents/agent-a.jsonl": NOW - 3600 * NANOS_PER_SECOND}
        )
        current = dict(session.source_mtimes)

        added = {k: v for k, v in current.items() if "agent-a" not in k}
        assert diff_source_mtimes(added, current).added
        assert self._stale(session, added)

        modified = {**current, session.session_jsonl: current[session.session_jsonl] - 1}
        assert diff_source_mtimes(modified, current).modified
        assert self._stale(session, modified)

        removed = {**current, "/src/-proj/s-1/subagents/agent-gone.jsonl": 7}
        assert diff_source_mtimes(removed, current).removed
        assert self._stale(session, removed)

    def test_empty_delta_is_not_stale(self) -> None:
        session = _session(
            "s-1", {"/src/-proj/s-1/subagents/agent-a.jsonl": NOW - 3600 * NANOS_PER_SECOND}
        )
        recorded = dict(session.source_mtimes)
        assert diff_source_mtimes(recorded, session.source_mtimes).is_empty
        assert not self._stale(session, recorded)

    def test_another_sessions_entries_never_leak_into_staleness(self) -> None:
        """Scope is owns_path: a sibling session's paths are outside it, so
        they can neither create nor mask staleness."""
        session = _session("s-1", {})
        recorded = {**session.source_mtimes, "/src/-proj/s-2.jsonl": 42}
        assert not self._stale(session, recorded)


class TestOwnsPath:
    main = "/src/-proj/s-1.jsonl"

    def test_main_and_side_files_are_owned(self) -> None:
        assert owns_path(self.main, self.main)
        assert owns_path(self.main, "/src/-proj/s-1/subagents/agent-a.jsonl")
        assert owns_path(self.main, "/src/-proj/s-1/subagents/workflows/wf_1/agent-b.jsonl")

    def test_lookalike_siblings_are_not_owned(self) -> None:
        assert not owns_path(self.main, "/src/-proj/s-10.jsonl")
        assert not owns_path(self.main, "/src/-proj/s-10/subagents/agent-a.jsonl")
        assert not owns_path(self.main, "/src/-proj/s-1-backup/subagents/agent-a.jsonl")


#: Path pieces chosen to collide: ids that prefix each other, a dot inside a
#: directory name, and the characters that sort on either side of ``/``.
_SEGMENTS = st.sampled_from(["s-1", "s-10", "s-1-backup", "s-1.d", "s", "a.b", "s-1.", "s-1 "])
_TAILS = st.sampled_from(["", ".jsonl", ".meta.json", ".jsonl.bak"])


def _path(segments: list[str], tail: str) -> str:
    return "/" + "/".join(segments) + tail


_PATHS = st.builds(_path, st.lists(_SEGMENTS, min_size=1, max_size=4), _TAILS)
_WATERMARKS = st.dictionaries(_PATHS, st.integers(min_value=0, max_value=3), max_size=12)


class TestWatermarkIndex:
    """The index answers what ``owns_path`` answers over every entry, without
    reading every entry: ``owns_path`` stays the rule and these hold the index
    to it."""

    @given(watermark=_WATERMARKS, main=_PATHS)
    def test_scope_is_exactly_the_entries_owns_path_selects(
        self, watermark: dict[str, int], main: str
    ) -> None:
        expected = {path: mtime for path, mtime in watermark.items() if owns_path(main, path)}
        assert WatermarkIndex(watermark).scope(main) == expected

    @given(watermark=_WATERMARKS, main=_PATHS)
    def test_records_says_whether_any_entry_is_owned(
        self, watermark: dict[str, int], main: str
    ) -> None:
        expected = any(owns_path(main, path) for path in watermark)
        assert WatermarkIndex(watermark).records(main) is expected

    def test_a_lookalike_sibling_between_two_side_files_is_left_out(self) -> None:
        """``s-1.jsonl`` and ``s-10/...`` sort beside ``s-1/...`` and belong to
        other sessions."""
        watermark = {
            "/src/-proj/s-1.jsonl": 1,
            "/src/-proj/s-1/subagents/agent-a.jsonl": 2,
            "/src/-proj/s-1/subagents/agent-b.meta.json": 3,
            "/src/-proj/s-10.jsonl": 4,
            "/src/-proj/s-10/subagents/agent-a.jsonl": 5,
            "/src/-proj/s-1-backup/subagents/agent-a.jsonl": 6,
        }
        assert WatermarkIndex(watermark).scope("/src/-proj/s-1.jsonl") == {
            "/src/-proj/s-1.jsonl": 1,
            "/src/-proj/s-1/subagents/agent-a.jsonl": 2,
            "/src/-proj/s-1/subagents/agent-b.meta.json": 3,
        }

    def test_later_changes_to_the_mapping_do_not_reach_the_index(self) -> None:
        watermark = {"/src/-proj/s-1.jsonl": 1}
        index = WatermarkIndex(watermark)
        watermark["/src/-proj/s-1/subagents/agent-a.jsonl"] = 2
        assert index.scope("/src/-proj/s-1.jsonl") == {"/src/-proj/s-1.jsonl": 1}


class TestWatermarkIndexLookupCost:
    """One lookup costs a binary search plus the session's own entries, however
    many other sessions the watermark records. Counted on the paths themselves
    (``CountingWatermark.path_checks``), because the index works on its own
    copy and reads of the original mapping say nothing about a walk of that."""

    sessions = 300
    side_files = 3

    def _main(self, n: int) -> str:
        return f"/src/-proj/s-{n:03d}.jsonl"

    def _index(self) -> tuple[CountingWatermark, WatermarkIndex]:
        recorded: dict[str, int] = {}
        for n in range(self.sessions):
            recorded[self._main(n)] = 1
            for side in range(self.side_files):
                recorded[f"/src/-proj/s-{n:03d}/subagents/agent-{side}.jsonl"] = 1
        watermark = CountingWatermark(recorded)
        return watermark, WatermarkIndex(watermark)

    def _search_steps(self, watermark: CountingWatermark) -> int:
        # A binary search halves the paths each step; the 4 covers the lookup
        # of the main transcript and the one path past the session's last
        # side-file that ends the walk.
        return math.ceil(math.log2(len(watermark))) + 4

    def test_scope_checks_a_search_plus_the_sessions_own_entries(self) -> None:
        watermark, index = self._index()
        # First, middle and last in sorted order, and one the watermark never recorded.
        for n in (0, self.sessions // 2, self.sessions - 1, self.sessions):
            before = watermark.path_checks
            scope = index.scope(self._main(n))
            checks = watermark.path_checks - before

            assert len(scope) == (0 if n == self.sessions else 1 + self.side_files)
            assert checks <= self._search_steps(watermark) + len(scope)

    def test_records_checks_a_search_and_nothing_per_entry(self) -> None:
        watermark, index = self._index()
        for n in (0, self.sessions // 2, self.sessions - 1, self.sessions):
            before = watermark.path_checks
            recorded = index.records(self._main(n))
            checks = watermark.path_checks - before

            assert recorded is (n != self.sessions)
            assert checks <= self._search_steps(watermark)

    def test_a_session_recorded_only_by_side_files_is_found_by_the_search(self) -> None:
        """The main transcript's entry is missing, so the answer has to come
        from the search, at the same cost."""
        watermark = CountingWatermark(
            {f"/src/-proj/s-{n:03d}/subagents/agent-a.jsonl": 1 for n in range(self.sessions)}
        )
        index = WatermarkIndex(watermark)
        before = watermark.path_checks

        assert index.records(self._main(self.sessions // 2))
        assert watermark.path_checks - before <= self._search_steps(watermark)


class TestPlanCostOnUnchangedSessions:
    policy = QuiescencePolicy(quiesce_seconds=300)

    def test_each_watermark_entry_is_read_a_fixed_number_of_times(self) -> None:
        """A plan over sessions that did not move reads the watermark a fixed
        number of times, however many sessions share it, and does not walk a
        copy of it per session either. Filtering the whole watermark once per
        session costs sessions x entries, which on a corpus of tens of
        thousands of sessions is the whole pass.

        Counted, not timed: the two differ by the session count, so the bounds
        below separate them at a size that plans in milliseconds."""
        old = NOW - 3600 * NANOS_PER_SECOND
        sessions = [
            _session(f"s-{n:03d}", {f"/src/-proj/s-{n:03d}/subagents/agent-a.jsonl": old})
            for n in range(200)
        ]
        recorded = {path: mtime for s in sessions for path, mtime in s.source_mtimes.items()}
        watermark = CountingWatermark(recorded)

        plan = build_plan(sessions, watermark=watermark, policy=self.policy, now_ns=NOW)

        assert plan.up_to_date == tuple(sessions)
        assert len(recorded) == 400
        # One pass over the paths and one lookup per entry is 2 x entries; a
        # filter per session is 200 x that.
        assert watermark.entries_read <= 2 * len(recorded)
        # The plan's own copy: one sort and one search per session. A walk of
        # the copy per session is 200 x 400 prefix checks.
        assert watermark.path_checks <= path_check_budget(len(recorded), len(sessions))
        assert path_check_budget(len(recorded), len(sessions)) < len(recorded) * len(sessions) // 4

    def test_a_moved_session_is_still_found_among_unchanged_ones(self) -> None:
        old = NOW - 3600 * NANOS_PER_SECOND
        sessions = [
            _session(f"s-{n:03d}", {f"/src/-proj/s-{n:03d}/subagents/agent-a.jsonl": old})
            for n in range(50)
        ]
        recorded = {path: mtime for s in sessions for path, mtime in s.source_mtimes.items()}
        recorded["/src/-proj/s-007/subagents/agent-a.jsonl"] -= 1  # rewritten since
        recorded["/src/-proj/s-021/subagents/agent-gone.jsonl"] = old  # deleted since
        del recorded["/src/-proj/s-033.jsonl"]  # never recorded

        plan = build_plan(sessions, watermark=recorded, policy=self.policy, now_ns=NOW)

        assert [s.session_id for s in plan.to_materialize] == ["s-007", "s-021", "s-033"]
        assert len(plan.up_to_date) == 47


class TestUnmaterializedReplan:
    policy = QuiescencePolicy(quiesce_seconds=300)

    def test_a_session_with_no_artifacts_replans_despite_a_matching_watermark(self) -> None:
        session = _session("s-1", {})
        watermark = dict(session.source_mtimes)
        plan = build_plan(
            [session],
            watermark=watermark,
            policy=self.policy,
            now_ns=NOW,
            unmaterialized_session_ids={"s-1"},
        )
        assert plan.to_materialize == (session,)

    def test_a_live_session_is_still_not_converted(self) -> None:
        """Absent artifacts do not license converting a half-written transcript."""
        live = _session("s-live", {"__main__": NOW - 10 * NANOS_PER_SECOND})
        plan = build_plan(
            [live],
            watermark=dict(live.source_mtimes),
            policy=self.policy,
            now_ns=NOW,
            unmaterialized_session_ids={"s-live"},
        )
        assert plan.skipped_live == (live,)
        assert plan.is_noop


class TestCorpusLayout:
    layout = CorpusLayout(corpus_root=Path("/corpus"))

    def test_contract_paths(self) -> None:
        sid = "11111111-1111-1111-1111-111111111111"
        # The document and the two bulk sidecars are stored zstd-compressed;
        # the small two stay plain.
        assert self.layout.trajectory_document_path(sid) == Path(
            f"/corpus/sessions/{sid}/trajectory.atif.jsonl.zst"
        )
        assert self.layout.trajectory_path(sid) == Path(
            f"/corpus/sessions/{sid}/trajectory.json.zst"
        )
        assert self.layout.loss_report_path(sid) == Path(f"/corpus/sessions/{sid}/loss_report.json")
        assert self.layout.edges_path(sid) == Path(f"/corpus/sessions/{sid}/edges.jsonl.zst")
        assert self.layout.session_events_path(sid) == Path(
            f"/corpus/sessions/{sid}/session_events.jsonl.zst"
        )
        assert self.layout.meta_path(sid) == Path(f"/corpus/sessions/{sid}/meta.json")
        assert self.layout.watermark_path == Path("/corpus/watermark.json")

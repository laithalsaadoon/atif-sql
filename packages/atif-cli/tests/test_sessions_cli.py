# SPDX-License-Identifier: Apache-2.0

"""``atif-sql sessions``: the listing, its filters, and paging, over a synthetic lake.

The corpus is :mod:`listing_fixtures`' five sessions, converted by the real
converter and read through a real DuckLake, because the command's two
statements only mean something against the views ``register`` binds.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from listing_fixtures import (
    AUDIT,
    EPOCH_START,
    JOB_EARLY,
    JOB_LATE,
    LONG_ASK,
    SPECS,
    STEERED_EARLY,
    STEERED_LATE,
    TIE_DAY,
    TIED,
    TIED_NEWEST_FIRST,
    UNDATED,
    UNDATED_WITH_NO_START,
    run_error,
    run_json,
)

from atif_cli import sessions as sessions_module
from atif_cli.app import app
from atif_cli.errors import EXIT_CODES
from atif_cli.sessions import (
    MAX_LIMIT,
    decode_cursor,
    encode_cursor,
    first_sentence,
    one_line,
    session_ref,
    sessions,
)

pytestmark = pytest.mark.integration

NEWEST_FIRST = [spec.session_id for spec in reversed(SPECS)]

#: What the listing shows unasked: every session but the automated audit.
LISTED = [sid for sid in NEWEST_FIRST if sid != AUDIT.session_id]


def _naive_utc(*parts: int) -> datetime:
    """A UTC instant without a zone, which is how the catalog stores a timestamp."""
    return datetime(*parts, tzinfo=UTC).replace(tzinfo=None)  # type: ignore[misc]


def _ids(payload: dict[str, Any]) -> list[str]:
    return [line["session_id"] for line in payload["sessions"]]


class TestListing:
    def test_the_command_is_registered(self) -> None:
        assert "sessions" in app.resolved_commands()

    def test_one_line_per_session_newest_first(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        payload = run_json(capsys, sessions, corpus_root=listing_corpus, kind="all")
        assert _ids(payload) == NEWEST_FIRST
        assert payload["count"] == len(SPECS)
        assert payload["limit"] == 50
        assert payload["next_cursor"] is None
        assert payload["filters"] == {
            "since": None,
            "until": None,
            "kind": None,
            "excluded_kinds": [],
            "cwd": None,
        }

    def test_automated_audits_are_left_out_unless_asked_for(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        payload = run_json(capsys, sessions, corpus_root=listing_corpus)
        assert _ids(payload) == LISTED
        assert payload["filters"]["kind"] is None
        assert payload["filters"]["excluded_kinds"] == ["turn_audit"]
        audits = run_json(capsys, sessions, corpus_root=listing_corpus, kind="turn_audit")
        assert _ids(audits) == [AUDIT.session_id]
        assert audits["filters"]["excluded_kinds"] == []

    def test_with_no_rule_configured_an_audit_prompt_is_a_job(
        self,
        listing_corpus: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """No built-in rule knows how an audit prompt opens: unset, that session is a job.

        ``ATIF_SQL_AUTHOR_PREFIX_RULES`` is what names the opening, and this
        package's tests run with it set.
        """
        monkeypatch.delenv("ATIF_SQL_AUTHOR_PREFIX_RULES")
        payload = run_json(capsys, sessions, corpus_root=listing_corpus)
        kinds = {line["session_id"]: line["kind"] for line in payload["sessions"]}
        assert kinds[AUDIT.session_id] == "one_shot_job"
        assert (
            run_json(capsys, sessions, corpus_root=listing_corpus, kind="turn_audit")["sessions"]
            == []
        )

    def test_a_line_carries_start_kind_steps_cost_cwd_and_ref(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        lines = {
            line["session_id"]: line
            for line in run_json(capsys, sessions, corpus_root=listing_corpus, kind="all")[
                "sessions"
            ]
        }
        steered = lines[STEERED_EARLY.session_id]
        assert set(steered) == {
            "session_id",
            "corpus",
            "started_at",
            "kind",
            "step_count",
            "total_cost_usd",
            "cwd",
            "first_ask",
            "story",
            "ref",
        }
        assert steered["started_at"] == "2026-03-01 10:00:10"
        assert steered["corpus"] == listing_corpus.name
        assert steered["step_count"] == 4
        assert steered["cwd"] == "/work/api"
        assert steered["ref"] == f"atif://{listing_corpus.name}/{STEERED_EARLY.session_id}#1-4"
        assert {sid: line["kind"] for sid, line in lines.items()} == {
            STEERED_EARLY.session_id: "interactive",
            JOB_EARLY.session_id: "one_shot_job",
            AUDIT.session_id: "turn_audit",
            JOB_LATE.session_id: "one_shot_job",
            STEERED_LATE.session_id: "interactive",
        }

    def test_cost_is_a_number_when_priced_and_null_when_not(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        lines = {
            line["session_id"]: line
            for line in run_json(capsys, sessions, corpus_root=listing_corpus)["sessions"]
        }
        assert lines[STEERED_EARLY.session_id]["total_cost_usd"] > 0
        assert lines[JOB_EARLY.session_id]["total_cost_usd"] is None

    def test_first_ask_is_the_first_human_turn_on_one_line_of_160_characters(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        lines = {
            line["session_id"]: line
            for line in run_json(capsys, sessions, corpus_root=listing_corpus, kind="all")[
                "sessions"
            ]
        }
        flat = " ".join(LONG_ASK.split())
        assert lines[STEERED_EARLY.session_id]["first_ask"] == flat[:159] + "…"
        assert len(lines[STEERED_EARLY.session_id]["first_ask"]) == 160
        assert lines[JOB_LATE.session_id]["first_ask"] == "Post the weekly digest."
        # The audit session's only user text is the audit prompt, which no person typed.
        assert lines[AUDIT.session_id]["first_ask"] is None

    def test_story_is_the_first_sentence_where_a_session_was_narrated(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        lines = {
            line["session_id"]: line
            for line in run_json(capsys, sessions, corpus_root=listing_corpus)["sessions"]
        }
        assert lines[STEERED_EARLY.session_id]["story"] == (
            "The user asked for a config key to be renamed across the codebase."
        )
        # An abbreviation and a version number inside the sentence don't end it.
        assert lines[STEERED_LATE.session_id]["story"] == (
            "A question about the importer led to a fix, e.g. the empty-row check in v1.2 of it."
        )
        assert lines[JOB_EARLY.session_id]["story"] is None

    def test_a_corpus_with_no_lake_and_no_stories_still_lists(
        self, bare_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The per-session path, and a corpus the narrate stage never ran on."""
        payload = run_json(capsys, sessions, corpus_root=bare_corpus)
        assert _ids(payload) == [JOB_EARLY.session_id, STEERED_EARLY.session_id]
        assert [line["story"] for line in payload["sessions"]] == [None, None]
        assert [line["kind"] for line in payload["sessions"]] == ["one_shot_job", "interactive"]

    def test_all_corpora_lists_the_lakes_sessions(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        payload = run_json(capsys, sessions, corpus_root=listing_corpus, all_corpora=True)
        assert _ids(payload) == LISTED
        assert {line["corpus"] for line in payload["sessions"]} == {listing_corpus.name}

    def test_table_format_prints_a_line_per_session_and_the_next_cursor(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        capsys.readouterr()
        sessions(corpus_root=listing_corpus, limit=2, fmt="table")  # type: ignore[arg-type]
        out = capsys.readouterr().out.splitlines()
        assert out[0].split(" | ")[0].strip() == "started_at"
        assert [line for line in out if STEERED_LATE.session_id in line]
        assert [line for line in out if JOB_LATE.session_id in line]
        assert not [line for line in out if AUDIT.session_id in line]
        assert "(2 rows)" in out
        assert out[-1].startswith("more: repeat with --cursor ")


class TestFilters:
    def test_since_keeps_sessions_that_started_at_or_after_it(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        payload = run_json(capsys, sessions, corpus_root=listing_corpus, since="2026-03-04")
        assert _ids(payload) == [STEERED_LATE.session_id, JOB_LATE.session_id]
        assert payload["filters"]["since"] == "2026-03-04T00:00:00"

    def test_until_is_exclusive_and_a_bare_date_is_its_midnight(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        payload = run_json(capsys, sessions, corpus_root=listing_corpus, until="2026-03-02")
        assert _ids(payload) == [STEERED_EARLY.session_id]
        assert payload["filters"]["until"] == "2026-03-02T00:00:00"

    def test_since_takes_a_span_back_from_now(
        self,
        listing_corpus: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(sessions_module, "_utc_now", lambda: datetime(2026, 3, 6, tzinfo=UTC))
        payload = run_json(capsys, sessions, corpus_root=listing_corpus, since="2d")
        assert _ids(payload) == [STEERED_LATE.session_id, JOB_LATE.session_id]
        assert payload["filters"]["since"] == "2026-03-04T00:00:00"
        assert _ids(run_json(capsys, sessions, corpus_root=listing_corpus, since="all")) == LISTED

    def test_until_with_a_timestamp_is_exclusive_and_offsets_are_converted(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 12:00:10+02:00 is 10:00:10 UTC, the instant the second session starts.
        payload = run_json(
            capsys, sessions, corpus_root=listing_corpus, until="2026-03-02T12:00:10+02:00"
        )
        assert _ids(payload) == [STEERED_EARLY.session_id]

    def test_a_window_is_since_and_until_together(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        payload = run_json(
            capsys,
            sessions,
            corpus_root=listing_corpus,
            since="2026-03-02",
            until="2026-03-04",
            kind="all",
        )
        assert _ids(payload) == [AUDIT.session_id, JOB_EARLY.session_id]

    def test_kind_keeps_one_kind(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        payload = run_json(capsys, sessions, corpus_root=listing_corpus, kind="interactive")
        assert _ids(payload) == [STEERED_LATE.session_id, STEERED_EARLY.session_id]
        assert payload["filters"]["kind"] == ["interactive"]

    def test_kind_takes_several_and_all_lifts_the_filter(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        several = run_json(
            capsys, sessions, corpus_root=listing_corpus, kind="turn_audit,one_shot_job"
        )
        assert _ids(several) == [JOB_LATE.session_id, AUDIT.session_id, JOB_EARLY.session_id]
        everything = run_json(capsys, sessions, corpus_root=listing_corpus, kind="all")
        assert _ids(everything) == NEWEST_FIRST
        assert everything["filters"]["kind"] is None
        assert several["filters"]["kind"] == ["one_shot_job", "turn_audit"]

    def test_cwd_keeps_sessions_whose_directory_contains_the_text(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        payload = run_json(
            capsys, sessions, corpus_root=listing_corpus, cwd="/work/api", kind="all"
        )
        assert _ids(payload) == [
            STEERED_LATE.session_id,
            AUDIT.session_id,
            STEERED_EARLY.session_id,
        ]
        # The text is matched literally: a LIKE wildcard matches nothing.
        assert _ids(run_json(capsys, sessions, corpus_root=listing_corpus, cwd="%")) == []

    def test_filters_combine(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        payload = run_json(
            capsys,
            sessions,
            corpus_root=listing_corpus,
            since="2026-03-02",
            kind="interactive",
            cwd="api",
        )
        assert _ids(payload) == [STEERED_LATE.session_id]

    def test_no_match_is_an_empty_page_not_an_error(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        payload = run_json(capsys, sessions, corpus_root=listing_corpus, since="2027-01-01")
        assert payload["sessions"] == []
        assert payload["count"] == 0
        assert payload["next_cursor"] is None


class TestPaging:
    def test_the_cursor_walks_every_session_once(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        seen: list[str] = []
        cursor: str | None = None
        pages = 0
        while True:
            payload = run_json(
                capsys, sessions, corpus_root=listing_corpus, kind="all", limit=2, cursor=cursor
            )
            seen.extend(_ids(payload))
            pages += 1
            if payload["next_cursor"] is None:
                break
            cursor = str(payload["next_cursor"])
            assert payload["count"] == 2
        assert seen == NEWEST_FIRST
        assert pages == 3

    def test_a_page_that_ends_the_listing_has_no_cursor(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        payload = run_json(
            capsys, sessions, corpus_root=listing_corpus, kind="all", limit=len(SPECS)
        )
        assert payload["count"] == len(SPECS)
        assert payload["next_cursor"] is None

    def test_paging_holds_under_a_kind_filter(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        first = run_json(capsys, sessions, corpus_root=listing_corpus, kind="one_shot_job", limit=1)
        assert _ids(first) == [JOB_LATE.session_id]
        second = run_json(
            capsys,
            sessions,
            corpus_root=listing_corpus,
            kind="one_shot_job",
            limit=1,
            cursor=first["next_cursor"],
        )
        assert _ids(second) == [JOB_EARLY.session_id]
        assert second["next_cursor"] is None


class TestPagingTies:
    """Sessions the start time can't order: the id is what the cursor steps over."""

    def test_the_fixture_holds_equal_starts_and_undated_sessions(
        self, tied_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        lines = {
            line["session_id"]: line
            for line in run_json(capsys, sessions, corpus_root=tied_corpus, lake=False)["sessions"]
        }
        assert {lines[spec.session_id]["started_at"] for spec in TIED} == {f"{TIE_DAY} 10:00:10"}
        # The converter stamps an undated record at the epoch; a session an
        # earlier version stored with no step timestamp has no start time.
        # The listing sorts the two at the same instant.
        assert {spec.session_id: lines[spec.session_id]["started_at"] for spec in UNDATED} == {
            UNDATED[0].session_id: EPOCH_START,
            UNDATED_WITH_NO_START.session_id: None,
        }
        assert UNDATED_WITH_NO_START.session_id > UNDATED[0].session_id

    @pytest.mark.parametrize("flags", [{"kind": "all"}, {}, {"kind": "one_shot_job"}])
    def test_a_page_of_one_walks_every_session_once_in_order(
        self, flags: dict[str, Any], tied_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        seen: list[str] = []
        cursor: str | None = None
        while True:
            payload = run_json(
                capsys,
                sessions,
                corpus_root=tied_corpus,
                lake=False,
                limit=1,
                cursor=cursor,
                **flags,
            )
            seen.extend(_ids(payload))
            if payload["next_cursor"] is None:
                break
            cursor = str(payload["next_cursor"])
            assert len(seen) <= len(TIED_NEWEST_FIRST)
        assert seen == list(TIED_NEWEST_FIRST)

    def test_a_page_that_ends_inside_a_tie_resumes_inside_it(
        self, tied_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        first = run_json(capsys, sessions, corpus_root=tied_corpus, lake=False, limit=2)
        assert _ids(first) == list(TIED_NEWEST_FIRST[:2])
        rest = run_json(
            capsys, sessions, corpus_root=tied_corpus, lake=False, cursor=first["next_cursor"]
        )
        assert _ids(rest) == list(TIED_NEWEST_FIRST[2:])
        assert rest["next_cursor"] is None


class TestRefusals:
    @pytest.mark.parametrize(
        ("flags", "needle"),
        [
            ({"since": "last tuesday"}, "--since"),
            ({"since": "999999999d"}, "--since names an instant outside the years 1 to 9999"),
            ({"until": "2026-13-45"}, "--until"),
            ({"kind": "interactive,robot"}, "--kind takes one or more of"),
            ({"since": "2026-03-05", "until": "2026-03-01"}, "is not after --since"),
            ({"limit": 0}, "--limit"),
            ({"limit": MAX_LIMIT + 1}, "--limit"),
            ({"cursor": "not-a-cursor"}, "--cursor"),
            ({"cursor": "WzEsMiwzXQ"}, "--cursor"),
        ],
    )
    def test_a_malformed_flag_exits_64_before_the_corpus_is_opened(
        self,
        flags: dict[str, Any],
        needle: str,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # The corpus root doesn't exist: validation has to refuse first.
        code, error = run_error(capsys, sessions, corpus_root=tmp_path / "absent", **flags)
        assert code == EXIT_CODES["invalid_input"]
        assert error["kind"] == "invalid_input"
        assert needle in error["message"]
        assert error["hint"]

    def test_all_corpora_with_no_lake_exits_64(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, error = run_error(
            capsys, sessions, corpus_root=listing_corpus, all_corpora=True, lake=False
        )
        assert code == EXIT_CODES["invalid_input"]
        assert error["kind"] == "invalid_input"


class TestPieces:
    def test_a_cursor_round_trips_and_rejects_other_text(self) -> None:
        position = (_naive_utc(2026, 3, 1, 10, 0, 10, 123456), "a-session", "a-corpus")
        assert decode_cursor(encode_cursor(*position)) == position
        assert "=" not in encode_cursor(*position)
        for junk in ("", "%%%", "e30", "WzEsMiwzXQ"):
            with pytest.raises(ValueError):
                decode_cursor(junk)

    def test_first_sentence(self) -> None:
        assert first_sentence(None) is None
        assert first_sentence("   ") is None
        assert first_sentence("One thing happened.\nThen another.") == "One thing happened."
        assert first_sentence("Is it done? Yes.") == "Is it done?"
        assert first_sentence("No sentence end here") == "No sentence end here"
        long = "word " * 100
        cut = first_sentence(long)
        assert cut is not None
        assert len(cut) == 240
        assert cut.endswith("…")

    def test_one_line(self) -> None:
        assert one_line("a\n\tb   c", 10) == "a b c"
        assert one_line("abcdefghij", 5) == "abcd…"
        assert one_line(None, 5) is None

    def test_session_ref(self) -> None:
        assert session_ref("projects-1", "abc", 12) == "atif://projects-1/abc#1-12"
        assert session_ref("projects-1", "abc", 0) is None
        assert session_ref(None, "abc", 3) is None

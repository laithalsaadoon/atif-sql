# SPDX-License-Identifier: Apache-2.0

"""``atif-sql describe``: one view's shape and a look at its rows, over a synthetic lake."""

from __future__ import annotations

from pathlib import Path

import pytest
from listing_fixtures import SPECS, STEERED_EARLY, STEERED_LATE, run_error, run_json

from atif_cli.app import app
from atif_cli.describe import SAMPLE_CELL_CHARS, clip_cell, describe, nearest_names
from atif_cli.errors import EXIT_CODES
from atif_duck.domain.catalog import (
    ANALYTICS_VIEW_SCHEMA,
    DESCRIPTIONS,
    MACRO_SIGNATURES,
    VIEW_SCHEMA,
)

pytestmark = pytest.mark.integration

#: Steps in the fixture corpus: two per ask, and the asks per session are 2, 1, 1, 1, 2.
STEP_ROWS = 2 * sum(len(spec.asks) for spec in SPECS)


class TestDescribe:
    def test_the_command_is_registered(self) -> None:
        assert "describe" in app.resolved_commands()

    def test_columns_and_types_are_the_bound_views(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        report = run_json(capsys, describe, "steps", corpus_root=listing_corpus)
        assert report["view"] == "steps"
        assert report["requires"] == "core"
        assert report["description"] == DESCRIPTIONS["steps"]
        assert [(c["column"], c["type"]) for c in report["columns"]] == list(VIEW_SCHEMA["steps"])

    def test_row_count_and_time_range(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        report = run_json(capsys, describe, "steps", corpus_root=listing_corpus)
        assert report["row_count"] == STEP_ROWS
        assert report["time_range"] == {
            "column": "ts",
            "min": "2026-03-01 10:00:10",
            "max": "2026-03-05 10:00:25",
        }

    def test_a_view_with_no_timestamp_column_has_no_time_range(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        report = run_json(capsys, describe, "session_outcomes", corpus_root=listing_corpus)
        assert report["row_count"] == len(SPECS)
        assert report["time_range"] is None

    def test_two_sample_rows_keyed_by_column(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        report = run_json(capsys, describe, "steps", corpus_root=listing_corpus)
        assert len(report["samples"]) == 2
        for sample in report["samples"]:
            assert list(sample) == [column for column, _ in VIEW_SCHEMA["steps"]]
            assert isinstance(sample["step_id"], int)
            assert sample["source"] in {"user", "agent"}
        assert report["sample_cell_chars"] == SAMPLE_CELL_CHARS

    def test_every_sample_cell_is_cut_to_200_characters_and_the_cuts_are_counted(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Both fixture stories run past 200 characters, so both story cells are cut."""
        report = run_json(capsys, describe, "session_stories", corpus_root=listing_corpus)
        assert report["row_count"] == 2
        stories = [sample["story"] for sample in report["samples"]]
        assert all(len(story) == SAMPLE_CELL_CHARS and story.endswith("…") for story in stories)
        assert report["clipped_cells"] == 2
        for sample in report["samples"]:
            for value in sample.values():
                assert not isinstance(value, str) or len(value) <= SAMPLE_CELL_CHARS

    def test_a_story_row_points_at_a_step_range(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """End to end over the real converter and the lake: uuid pointers resolve to step ids."""
        report = run_json(capsys, describe, "session_stories", corpus_root=listing_corpus)
        assert [(c["column"], c["type"]) for c in report["columns"]] == list(
            ANALYTICS_VIEW_SCHEMA["session_stories"]
        )
        ranges = {
            sample["session_id"]: (
                sample["first_step_uuid"],
                sample["first_step_id"],
                sample["last_step_uuid"],
                sample["last_step_id"],
            )
            for sample in report["samples"]
        }
        assert ranges == {
            spec.session_id: (f"{spec.session_id}-u1", 1, f"{spec.session_id}-a2", 4)
            for spec in (STEERED_EARLY, STEERED_LATE)
        }
        assert report["time_range"]["column"] == "started_at"

    def test_the_per_session_path_describes_too(
        self, bare_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        report = run_json(capsys, describe, "sessions", corpus_root=bare_corpus)
        assert report["row_count"] == 2
        assert {sample["cwd"] for sample in report["samples"]} == {"/work/api", "/work/web"}

    def test_the_embeddings_view_describes_as_empty_before_any_embed(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        report = run_json(capsys, describe, "message_embeddings", corpus_root=listing_corpus)
        assert report["requires"] == "vss"
        assert report["row_count"] == 0
        assert report["samples"] == []
        assert report["time_range"] == {"column": "embedded_at", "min": None, "max": None}

    def test_table_format_is_a_short_report(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        capsys.readouterr()
        describe("tool_calls", corpus_root=listing_corpus, fmt="table")  # type: ignore[arg-type]
        out = capsys.readouterr().out
        assert out.startswith("tool_calls (requires: core)\n")
        assert "\nrows: 0   ts: None .. None\n" in out
        assert f"\ncolumns ({len(VIEW_SCHEMA['tool_calls'])})\n" in out
        assert "  tool_input                   JSON\n" in out
        assert "\nsample rows (0, cells cut to 200 characters, 0 cut)\n" in out


class TestCatalogErrors:
    def test_an_unknown_view_exits_65_with_the_nearest_names(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # No corpus at this root: the name is refused from the catalog alone.
        code, error = run_error(capsys, describe, "stpes", corpus_root=tmp_path / "absent")
        assert code == EXIT_CODES["catalog_error"]
        assert error["kind"] == "catalog_error"
        assert "'stpes'" in error["message"]
        assert error["hint"].startswith("nearest: steps")
        assert "atif-sql schema" in error["hint"]

    def test_a_word_inside_view_names_finds_them(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _, error = run_error(capsys, describe, "stories", corpus_root=tmp_path / "absent")
        assert "session_stories" in error["hint"]
        assert "subagent_stories" in error["hint"]

    def test_a_name_near_nothing_still_points_at_schema(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, error = run_error(capsys, describe, "zzzzzz", corpus_root=tmp_path / "absent")
        assert code == EXIT_CODES["catalog_error"]
        assert error["hint"] == "list every view with `atif-sql schema`"

    def test_sql_in_the_name_is_an_unknown_view(
        self, listing_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Only a catalog name reaches a statement, so there is nothing to inject into."""
        code, error = run_error(
            capsys, describe, "steps; DROP VIEW steps", corpus_root=listing_corpus
        )
        assert code == EXIT_CODES["catalog_error"]
        assert error["kind"] == "catalog_error"
        assert run_json(capsys, describe, "steps", corpus_root=listing_corpus)["row_count"] > 0

    def test_a_macro_is_named_as_one_with_its_signature(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, error = run_error(capsys, describe, "tool_rank", corpus_root=tmp_path / "absent")
        assert code == EXIT_CODES["catalog_error"]
        assert f"tool_rank({', '.join(MACRO_SIGNATURES['tool_rank'])})" in error["message"]
        assert "atif-sql examples" in error["hint"]

    def test_a_catalog_view_the_corpus_has_not_bound_says_what_it_requires(
        self, bare_corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, error = run_error(capsys, describe, "session_stories", corpus_root=bare_corpus)
        assert code == EXIT_CODES["catalog_error"]
        assert error["kind"] == "catalog_error"
        assert "requires: analytics" in error["message"]
        assert "atif-sql analyze" in error["hint"]


class TestPieces:
    def test_nearest_names_ranks_spelling_then_containment(self) -> None:
        known = [*VIEW_SCHEMA, *ANALYTICS_VIEW_SCHEMA]
        assert nearest_names("tool_call", known)[0] == "tool_calls"
        assert nearest_names("STEPS", known)[0] == "steps"
        assert len(nearest_names("session", known)) == 3
        assert nearest_names("", known) == []

    def test_clip_cell_passes_scalars_and_cuts_text(self) -> None:
        assert clip_cell(None) == (None, False)
        assert clip_cell(7) == (7, False)
        assert clip_cell(0.5) == (0.5, False)
        assert clip_cell(True) == (True, False)  # noqa: FBT003 - the cell's value
        assert clip_cell("short") == ("short", False)
        text, cut = clip_cell("x" * 500)
        assert cut
        assert text == "x" * 199 + "…"

    def test_clip_cell_cuts_on_a_character_not_a_byte(self) -> None:
        text, cut = clip_cell("é" * 300)
        assert cut
        assert text == "é" * 199 + "…"

    def test_clip_cell_renders_lists_and_structs_as_json(self) -> None:
        assert clip_cell(["a", "b"]) == ('["a","b"]', False)
        assert clip_cell({"k": 1}) == ('{"k":1}', False)
        text, cut = clip_cell([0.25] * 1024)
        assert cut
        assert len(text) == SAMPLE_CELL_CHARS

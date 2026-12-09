# SPDX-License-Identifier: Apache-2.0

"""Output caps: ``--max-rows`` and ``--max-cell-chars`` on ``query``, and the shared clip helper.

Three properties are pinned for every format. With no cap in force each
format writes its plain form, pinned here byte for byte. With a cap in force
and nothing cut, the bytes are the same. And output that was cut never has
the shape of complete output: the table and CSV gain a final notice line,
and ``--format json`` writes an envelope object in place of the bare array.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from cli_fixtures import write_synthetic_session
from hypothesis import given, settings as hyp_settings, strategies as st

from atif_cli.app import materialize, query
from atif_cli.errors import EXIT_CODES
from atif_cli.output import (
    MIN_CELL_CHARS,
    OutputCaps,
    OutputFormat,
    clip_cell,
    clip_middle,
    emit_cursor,
    emit_rows,
)

SESSION_ID = "11111111-1111-1111-1111-111111111111"

COLUMNS = ["a", "b"]
ROWS: list[tuple[Any, ...]] = [(1, "x"), (2, None)]

#: The plain form of ``COLUMNS`` / ``ROWS`` in each format, byte for byte.
DEFAULT_BYTES = {
    OutputFormat.JSON: '[{"a": 1, "b": "x"}, {"a": 2, "b": null}]\n',
    OutputFormat.CSV: "a,b\r\n1,x\r\n2,\r\n",
    OutputFormat.TABLE: "a | b\n--+--\n1 | x\n2 | ∅\n(2 rows)\n",
}

LONG = "h" * 100 + "m" * 300 + "t" * 100


class _CountingCursor:
    """A cursor over ``total`` one-column rows that counts what was fetched."""

    description = (("n",),)

    def __init__(self, total: int) -> None:
        self._remaining = [(i,) for i in range(total)]
        self.fetched = 0

    def fetchall(self) -> list[tuple[int]]:
        msg = "the emitters read through fetchmany"
        raise AssertionError(msg)

    def fetchmany(self, size: int) -> list[tuple[int]]:
        batch, self._remaining = self._remaining[:size], self._remaining[size:]
        self.fetched += len(batch)
        return batch


class TestClipMiddle:
    def test_text_within_the_cap_is_returned_as_is(self) -> None:
        assert clip_middle("short", 40) == ("short", 0)
        exact = "x" * 40
        assert clip_middle(exact, 40) == (exact, 0)

    def test_long_text_keeps_both_ends_and_says_how_much_is_gone(self) -> None:
        clipped, omitted = clip_middle(LONG, 60)
        marker = f"...[{omitted} chars clipped]..."
        head, _, tail = clipped.partition(marker)
        assert omitted > 0
        assert head
        assert tail
        assert LONG.startswith(head)
        assert LONG.endswith(tail)
        assert len(head) + omitted + len(tail) == len(LONG)

    @pytest.mark.parametrize("max_chars", [40, 41, 64, 200, 499])
    def test_the_result_never_exceeds_the_cap(self, max_chars: int) -> None:
        clipped, omitted = clip_middle(LONG, max_chars)
        assert omitted > 0
        assert len(clipped) <= max_chars
        assert len(clipped) < len(LONG)

    def test_the_cap_counts_characters_not_bytes(self) -> None:
        """Three-byte characters: a byte-counting clip would keep a third as many."""
        text = "日本語のテキスト" * 50
        clipped, omitted = clip_middle(text, 100)
        marker = f"...[{omitted} chars clipped]..."
        head, _, tail = clipped.partition(marker)
        assert len(clipped) <= 100
        assert len(head) + len(tail) >= 100 - len(marker) - 1
        assert text.startswith(head)
        assert text.endswith(tail)
        assert len(head) + omitted + len(tail) == len(text)
        assert clipped.encode("utf-8").decode("utf-8") == clipped

    def test_four_byte_characters_survive_whole(self) -> None:
        text = "🙂" * 400
        clipped, omitted = clip_middle(text, 50)
        head, _, tail = clipped.partition(f"...[{omitted} chars clipped]...")
        assert set(head) == {"🙂"}
        assert set(tail) == {"🙂"}
        assert len(head) + omitted + len(tail) == 400

    def test_a_combining_mark_stays_with_its_base(self) -> None:
        """``e`` + U+0301 pairs: neither cut may fall between a base and its mark."""
        pair = "e\u0301"
        text = pair * 200
        for max_chars in range(40, 60):
            clipped, omitted = clip_middle(text, max_chars)
            head, _, tail = clipped.partition(f"...[{omitted} chars clipped]...")
            assert head == pair * (len(head) // 2), max_chars
            assert tail == pair * (len(tail) // 2), max_chars
            assert len(head) + omitted + len(tail) == len(text)

    def test_a_joined_emoji_sequence_is_not_split(self) -> None:
        """woman + ZWJ + girl, each with a skin tone: five code points, one character."""
        family = "\U0001f469\U0001f3fd\u200d\U0001f467\U0001f3fd"
        text = family * 100
        for max_chars in range(40, 60):
            clipped, omitted = clip_middle(text, max_chars)
            head, _, tail = clipped.partition(f"...[{omitted} chars clipped]...")
            assert head == family * (len(head) // 5), max_chars
            assert tail == family * (len(tail) // 5), max_chars

    def test_text_made_only_of_marks_clips_to_the_marker(self) -> None:
        text = "\u0301" * 500
        clipped, omitted = clip_middle(text, 40)
        assert omitted == 500
        assert clipped == "...[500 chars clipped]..."

    def test_a_cap_too_small_to_hold_the_marker_is_refused(self) -> None:
        with pytest.raises(ValueError, match=str(MIN_CELL_CHARS)):
            clip_middle(LONG, MIN_CELL_CHARS - 1)


#: Text weighted toward the code points a cut has to step around: combining
#: marks, the zero-width joiner, a variation selector and a skin-tone modifier.
_TEXT = st.text(
    alphabet=st.one_of(
        st.characters(exclude_categories=["Cs"]),
        st.sampled_from(["\u0301", "\u200d", "\ufe0f", "\U0001f3fd", "\U0001f469"]),
    ),
    max_size=400,
)


@given(text=_TEXT, max_chars=st.integers(min_value=MIN_CELL_CHARS, max_value=300))
@hyp_settings(max_examples=300, deadline=None)
def test_clip_middle_accounts_for_every_character(text: str, max_chars: int) -> None:
    clipped, omitted = clip_middle(text, max_chars)
    if len(text) <= max_chars:
        assert (clipped, omitted) == (text, 0)
        return
    assert len(clipped) <= max_chars
    head, marker, tail = clipped.partition(f"...[{omitted} chars clipped]...")
    assert marker
    assert text.startswith(head)
    assert text.endswith(tail)
    assert len(head) + omitted + len(tail) == len(text)


class TestClipCell:
    @pytest.mark.parametrize("value", [None, True, 7, 2**100, 1.5])
    def test_null_and_numbers_are_never_clipped(self, value: object) -> None:
        assert clip_cell(value, 40) == (value, 0)

    def test_a_short_value_is_the_same_object(self) -> None:
        text = "short"
        nested = ["a", {"b": 1}]
        assert clip_cell(text, 40)[0] is text
        assert clip_cell(nested, 40) == (nested, 0)
        assert clip_cell(nested, 40)[0] is nested

    def test_a_long_string_is_clipped_in_the_middle(self) -> None:
        clipped, omitted = clip_cell(LONG, 60)
        assert (clipped, omitted) == clip_middle(LONG, 60)
        assert omitted > 0

    def test_a_long_nested_value_becomes_its_clipped_json_text(self) -> None:
        nested = {"items": ["v" * 30 for _ in range(20)]}
        clipped, omitted = clip_cell(nested, 80)
        assert isinstance(clipped, str)
        assert clipped.startswith('{"items": ["vvv')
        assert clipped.endswith('vvv"]}')
        assert omitted > 0
        assert len(clipped) <= 80

    def test_a_nested_value_json_cant_write_is_measured_as_its_text(self) -> None:
        """A MAP keyed by dates reaches Python as a dict no JSON object can hold."""
        keyed_by_date = {date(2020, 1, 1): "x" * 100}
        clipped, omitted = clip_cell(keyed_by_date, 60)
        assert isinstance(clipped, str)
        assert clipped.startswith("{datetime.date(")
        assert clipped.endswith("xxx'}")
        assert omitted > 0
        assert len(clipped) <= 60
        short = {date(2020, 1, 1): "x"}
        assert clip_cell(short, 40) == (short, 0)
        assert clip_cell(short, 40)[0] is short

    def test_other_values_are_measured_as_the_text_json_writes(self) -> None:
        stamp = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
        assert clip_cell(stamp, 40) == (stamp, 0)
        blob = b"\x00" * 200
        clipped, omitted = clip_cell(blob, 40)
        assert isinstance(clipped, str)
        assert clipped.startswith("b'\\x00")
        assert omitted > 0


class TestOutputCaps:
    def test_no_cap_is_not_in_force(self) -> None:
        assert not OutputCaps().in_force
        assert OutputCaps(max_rows=1).in_force
        assert OutputCaps(max_cell_chars=MIN_CELL_CHARS).in_force

    def test_zero_means_no_cap(self) -> None:
        assert OutputCaps.from_limits(0, 0) == OutputCaps()
        assert OutputCaps.from_limits(None, None) == OutputCaps()
        assert OutputCaps.from_limits(5, 100) == OutputCaps(max_rows=5, max_cell_chars=100)

    @pytest.mark.parametrize(
        ("max_rows", "max_cell_chars"),
        [(-1, None), (None, -1), (None, 1), (None, MIN_CELL_CHARS - 1)],
    )
    def test_a_limit_out_of_range_is_refused(
        self, max_rows: int | None, max_cell_chars: int | None
    ) -> None:
        with pytest.raises(ValueError, match="must be"):
            OutputCaps.from_limits(max_rows, max_cell_chars)


class TestDefaultOutputIsUnchanged:
    """No cap, or a cap nothing reached: each format writes its plain form."""

    @pytest.mark.parametrize("fmt", list(DEFAULT_BYTES))
    def test_without_caps(self, fmt: OutputFormat, capsys: pytest.CaptureFixture[str]) -> None:
        emit_rows(COLUMNS, ROWS, fmt)
        assert capsys.readouterr().out == DEFAULT_BYTES[fmt]

    @pytest.mark.parametrize("fmt", list(DEFAULT_BYTES))
    def test_with_caps_nothing_reached(
        self, fmt: OutputFormat, capsys: pytest.CaptureFixture[str]
    ) -> None:
        emit_rows(COLUMNS, ROWS, fmt, OutputCaps(max_rows=2, max_cell_chars=MIN_CELL_CHARS))
        assert capsys.readouterr().out == DEFAULT_BYTES[fmt]

    @pytest.mark.parametrize("fmt", list(DEFAULT_BYTES))
    def test_an_empty_result_under_caps(
        self, fmt: OutputFormat, capsys: pytest.CaptureFixture[str]
    ) -> None:
        emit_rows(COLUMNS, [], fmt)
        plain = capsys.readouterr().out
        emit_rows(COLUMNS, [], fmt, OutputCaps(max_rows=1))
        assert capsys.readouterr().out == plain


class TestJsonCaps:
    def test_a_row_cap_that_is_hit_writes_the_envelope(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        emit_rows(["n"], [(0,), (1,), (2,)], OutputFormat.JSON, OutputCaps(max_rows=2))
        out = capsys.readouterr().out
        assert json.loads(out) == {
            "truncated": True,
            "more_rows": True,
            "clipped_cells": 0,
            "max_rows": 2,
            "max_cell_chars": None,
            "columns": ["n"],
            "rows": [{"n": 0}, {"n": 1}],
        }

    def test_the_envelope_leads_with_its_flags(self, capsys: pytest.CaptureFixture[str]) -> None:
        """A reader that sees only the first bytes still learns the result was cut."""
        emit_rows(["n"], [(0,), (1,)], OutputFormat.JSON, OutputCaps(max_rows=1))
        out = capsys.readouterr().out
        assert out.startswith('{"truncated": true, "more_rows": true, "clipped_cells": 0, ')
        assert out.endswith("}\n")

    def test_a_cell_cap_that_is_hit_writes_the_envelope(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        emit_rows(
            ["id", "text"],
            [(1, "short"), (2, LONG), (3, LONG)],
            OutputFormat.JSON,
            OutputCaps(max_cell_chars=60),
        )
        payload = json.loads(capsys.readouterr().out)
        assert payload["truncated"] is True
        assert payload["more_rows"] is False
        assert payload["clipped_cells"] == 2
        assert payload["max_cell_chars"] == 60
        assert payload["rows"][0] == {"id": 1, "text": "short"}
        assert payload["rows"][1]["text"] == clip_middle(LONG, 60)[0]
        assert "chars clipped]" in payload["rows"][2]["text"]

    def test_both_caps_hit(self, capsys: pytest.CaptureFixture[str]) -> None:
        emit_rows(
            ["text"],
            [(LONG,), (LONG,), (LONG,)],
            OutputFormat.JSON,
            OutputCaps(max_rows=2, max_cell_chars=60),
        )
        payload = json.loads(capsys.readouterr().out)
        assert payload["more_rows"] is True
        assert payload["clipped_cells"] == 2, "a row past the cap is not clipped or counted"
        assert len(payload["rows"]) == 2

    def test_a_result_of_exactly_the_cap_is_complete(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cursor = _CountingCursor(3)
        emit_cursor(cursor, OutputFormat.JSON, OutputCaps(max_rows=3))
        assert capsys.readouterr().out == '[{"n": 0}, {"n": 1}, {"n": 2}]\n'

    def test_the_cursor_is_read_one_row_past_the_cap_and_no_further(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cursor = _CountingCursor(50_000)
        emit_cursor(cursor, OutputFormat.JSON, OutputCaps(max_rows=5))
        payload = json.loads(capsys.readouterr().out)
        assert [row["n"] for row in payload["rows"]] == [0, 1, 2, 3, 4]
        assert payload["more_rows"] is True
        assert cursor.fetched == 6

    def test_the_row_cap_holds_across_batches(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from atif_cli import output as output_mod

        monkeypatch.setattr(output_mod, "_STREAM_BATCH_ROWS", 4)
        cursor = _CountingCursor(100)
        emit_cursor(cursor, OutputFormat.JSON, OutputCaps(max_rows=10))
        payload = json.loads(capsys.readouterr().out)
        assert [row["n"] for row in payload["rows"]] == list(range(10))
        assert cursor.fetched == 11

    def test_duplicate_columns_keep_their_suffixes_in_the_envelope(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        emit_rows(["a", "a"], [(1, 2), (3, 4)], OutputFormat.JSON, OutputCaps(max_rows=1))
        payload = json.loads(capsys.readouterr().out)
        assert payload["columns"] == ["a", "a_1"]
        assert payload["rows"] == [{"a": 1, "a_1": 2}]


class TestJsonEnvelopeFormat:
    """``--format json-envelope``: the same object whether or not anything was cut."""

    def test_without_caps_it_wraps_the_bare_array(self, capsys: pytest.CaptureFixture[str]) -> None:
        emit_rows(COLUMNS, ROWS, OutputFormat.JSON_ENVELOPE)
        out = capsys.readouterr().out
        assert out == (
            '{"truncated": false, "more_rows": false, "clipped_cells": 0, "max_rows": null, '
            '"max_cell_chars": null, "columns": ["a", "b"], '
            '"rows": [{"a": 1, "b": "x"}, {"a": 2, "b": null}]}\n'
        )

    def test_an_empty_result_still_names_its_columns(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        emit_rows(COLUMNS, [], OutputFormat.JSON_ENVELOPE)
        payload = json.loads(capsys.readouterr().out)
        assert payload["columns"] == COLUMNS
        assert payload["rows"] == []
        assert payload["truncated"] is False

    def test_caps_nothing_reached_reports_the_caps_and_no_cut(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        emit_rows(COLUMNS, ROWS, OutputFormat.JSON_ENVELOPE, OutputCaps(max_rows=5))
        payload = json.loads(capsys.readouterr().out)
        assert payload["truncated"] is False
        assert payload["max_rows"] == 5
        assert payload["rows"] == [{"a": 1, "b": "x"}, {"a": 2, "b": None}]

    def test_caps_hit(self, capsys: pytest.CaptureFixture[str]) -> None:
        emit_rows(COLUMNS, ROWS, OutputFormat.JSON_ENVELOPE, OutputCaps(max_rows=1))
        payload = json.loads(capsys.readouterr().out)
        assert payload["truncated"] is True
        assert payload["more_rows"] is True
        assert payload["rows"] == [{"a": 1, "b": "x"}]

    def test_without_caps_it_streams(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Nothing can be cut, so the flags are known before the first row is read."""
        from atif_cli import output as output_mod

        monkeypatch.setattr(output_mod, "_STREAM_BATCH_ROWS", 3)
        written_before_last_batch: list[int] = []

        cursor = _CountingCursor(9)
        fetch = cursor.fetchmany

        def spy_fetchmany(size: int) -> list[tuple[int]]:
            if cursor.fetched == 6:
                written_before_last_batch.append(len(capsys.readouterr().out))
            return fetch(size)

        monkeypatch.setattr(cursor, "fetchmany", spy_fetchmany)
        emit_cursor(cursor, OutputFormat.JSON_ENVELOPE)
        assert written_before_last_batch
        assert written_before_last_batch[0] > 0, "no bytes on stdout before the scan finished"


class TestCsvCaps:
    def test_a_cut_result_ends_with_a_notice_line(self, capsys: pytest.CaptureFixture[str]) -> None:
        emit_rows(
            ["id", "text"],
            [(1, LONG), (2, "b"), (3, "c")],
            OutputFormat.CSV,
            OutputCaps(max_rows=2, max_cell_chars=60),
        )
        lines = capsys.readouterr().out.split("\r\n")
        assert lines == [
            "id,text",
            f"1,{clip_middle(LONG, 60)[0]}",
            "2,b",
            "# truncated: more_rows=true clipped_cells=1 max_rows=2 max_cell_chars=60",
            "",
        ]

    def test_a_cell_cap_alone(self, capsys: pytest.CaptureFixture[str]) -> None:
        emit_rows(["text"], [(LONG,)], OutputFormat.CSV, OutputCaps(max_cell_chars=60))
        last = capsys.readouterr().out.split("\r\n")[-2]
        assert (
            last == "# truncated: more_rows=false clipped_cells=1 max_rows=none max_cell_chars=60"
        )


class TestTableCaps:
    def test_a_cut_result_ends_with_a_notice_line(self, capsys: pytest.CaptureFixture[str]) -> None:
        emit_rows(["n"], [(0,), (1,), (2,)], OutputFormat.TABLE, OutputCaps(max_rows=2))
        assert capsys.readouterr().out == (
            "n\n-\n0\n1\n(2 rows)\n"
            "truncated: more_rows=true clipped_cells=0 max_rows=2 max_cell_chars=none\n"
        )

    def test_a_clipped_cell_shows_both_ends(self, capsys: pytest.CaptureFixture[str]) -> None:
        emit_rows(["text"], [(LONG,)], OutputFormat.TABLE, OutputCaps(max_cell_chars=60))
        out = capsys.readouterr().out
        assert clip_middle(LONG, 60)[0] in out
        assert "clipped_cells=1" in out.splitlines()[-1]


@pytest.fixture
def corpus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Path:
    """One materialized synthetic session, with every query cap setting cleared."""
    for var in (
        "ATIF_SQL_CORPUS_ROOT",
        "ATIF_SQL_LANCE_URI",
        "ATIF_SQL_EMBED_MODEL_ID",
        "ATIF_SQL_QUERY_MAX_ROWS",
        "ATIF_SQL_QUERY_MAX_CELL_CHARS",
    ):
        monkeypatch.delenv(var, raising=False)
    source_root = tmp_path / "projects"
    write_synthetic_session(source_root, SESSION_ID)
    root = tmp_path / "corpus"
    materialize(source_root=source_root, corpus_root=root, fmt=OutputFormat.JSON)
    capsys.readouterr()
    return root


TEN_ROWS = "SELECT range AS n FROM range(10)"


def _query(
    sql: str,
    corpus: Path,
    *,
    fmt: OutputFormat = OutputFormat.JSON,
    max_rows: int | None = None,
    max_cell_chars: int | None = None,
) -> None:
    query(
        sql,
        corpus_root=corpus,
        lake=False,
        fmt=fmt,
        max_rows=max_rows,
        max_cell_chars=max_cell_chars,
    )


class TestQueryCaps:
    def test_without_caps_the_array_is_what_it_always_was(
        self, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _query("SELECT range AS n FROM range(3)", corpus)
        assert capsys.readouterr().out == '[{"n": 0}, {"n": 1}, {"n": 2}]\n'

    def test_max_rows_cuts_and_says_so(
        self, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _query(TEN_ROWS, corpus, max_rows=3)
        payload = json.loads(capsys.readouterr().out)
        assert payload["truncated"] is True
        assert payload["more_rows"] is True
        assert payload["max_rows"] == 3
        assert payload["rows"] == [{"n": 0}, {"n": 1}, {"n": 2}]

    def test_a_cap_the_result_fits_under_leaves_the_array(
        self, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _query(TEN_ROWS, corpus, max_rows=10, max_cell_chars=100)
        assert json.loads(capsys.readouterr().out) == [{"n": n} for n in range(10)]

    def test_max_cell_chars_clips_a_real_column(
        self, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _query("SELECT repeat('é', 500) AS text, 7 AS n", corpus, max_cell_chars=50)
        payload = json.loads(capsys.readouterr().out)
        assert payload["clipped_cells"] == 1
        (row,) = payload["rows"]
        assert row["n"] == 7
        assert len(row["text"]) <= 50
        assert row["text"].startswith("ééé")
        assert row["text"].endswith("ééé")

    @pytest.mark.parametrize("fmt", [OutputFormat.CSV, OutputFormat.TABLE])
    def test_the_text_formats_end_with_the_notice(
        self, fmt: OutputFormat, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _query(TEN_ROWS, corpus, max_rows=3, fmt=fmt)
        last = capsys.readouterr().out.splitlines()[-1]
        assert last.endswith(
            "truncated: more_rows=true clipped_cells=0 max_rows=3 max_cell_chars=none"
        )

    @pytest.mark.parametrize("fmt", [OutputFormat.CSV, OutputFormat.TABLE])
    def test_a_cell_cap_clips_a_map_keyed_by_dates(
        self, fmt: OutputFormat, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _query(
            "SELECT MAP {DATE '2020-01-01': repeat('x', 100)} AS m",
            corpus,
            max_cell_chars=40,
            fmt=fmt,
        )
        last = capsys.readouterr().out.splitlines()[-1]
        assert last.endswith(
            "truncated: more_rows=false clipped_cells=1 max_rows=none max_cell_chars=40"
        )

    def test_json_envelope_format(self, corpus: Path, capsys: pytest.CaptureFixture[str]) -> None:
        _query("SELECT 1 AS a", corpus, fmt=OutputFormat.JSON_ENVELOPE)
        payload = json.loads(capsys.readouterr().out)
        assert payload["truncated"] is False
        assert payload["columns"] == ["a"]
        assert payload["rows"] == [{"a": 1}]

    def test_the_environment_sets_the_default(
        self, corpus: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATIF_SQL_QUERY_MAX_ROWS", "4")
        monkeypatch.setenv("ATIF_SQL_QUERY_MAX_CELL_CHARS", "80")
        _query(TEN_ROWS, corpus)
        payload = json.loads(capsys.readouterr().out)
        assert payload["max_rows"] == 4
        assert payload["max_cell_chars"] == 80
        assert len(payload["rows"]) == 4

    def test_a_flag_beats_the_environment_and_zero_lifts_the_cap(
        self, corpus: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATIF_SQL_QUERY_MAX_ROWS", "4")
        _query(TEN_ROWS, corpus, max_rows=6)
        assert len(json.loads(capsys.readouterr().out)["rows"]) == 6
        _query(TEN_ROWS, corpus, max_rows=0)
        assert json.loads(capsys.readouterr().out) == [{"n": n} for n in range(10)]

    @pytest.mark.parametrize(
        ("env", "value"),
        [
            ("ATIF_SQL_QUERY_MAX_ROWS", "many"),
            ("ATIF_SQL_QUERY_MAX_ROWS", "-1"),
            ("ATIF_SQL_QUERY_MAX_CELL_CHARS", "3.5"),
            ("ATIF_SQL_QUERY_MAX_CELL_CHARS", "5"),
        ],
    )
    def test_a_malformed_environment_value_exits_64(
        self,
        env: str,
        value: str,
        corpus: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv(env, value)
        with pytest.raises(SystemExit) as excinfo:
            _query(TEN_ROWS, corpus)
        assert excinfo.value.code == EXIT_CODES["invalid_input"] == 64
        captured = capsys.readouterr()
        assert captured.out == ""
        error = json.loads(captured.err)["error"]
        assert error["kind"] == "invalid_input"
        assert env in error["message"]

    @pytest.mark.parametrize(
        ("max_rows", "max_cell_chars", "flag"),
        [(-1, None, "--max-rows"), (None, 5, "--max-cell-chars")],
    )
    def test_a_flag_out_of_range_exits_64(
        self,
        max_rows: int | None,
        max_cell_chars: int | None,
        flag: str,
        corpus: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        with pytest.raises(SystemExit) as excinfo:
            _query(TEN_ROWS, corpus, max_rows=max_rows, max_cell_chars=max_cell_chars)
        assert excinfo.value.code == EXIT_CODES["invalid_input"]
        captured = capsys.readouterr()
        assert captured.out == ""
        assert flag in json.loads(captured.err)["error"]["message"]

    def test_the_flags_parse_from_the_command_line(
        self, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from atif_cli.app import app

        command, bound, *_ = app.parse_args(
            [
                "query",
                TEN_ROWS,
                "--corpus-root",
                str(corpus),
                "--no-lake",
                "--format",
                "json-envelope",
                "--max-rows",
                "2",
                "--max-cell-chars",
                "200",
            ]
        )
        command(*bound.args, **bound.kwargs)
        payload = json.loads(capsys.readouterr().out)
        assert payload["max_rows"] == 2
        assert payload["max_cell_chars"] == 200
        assert payload["rows"] == [{"n": 0}, {"n": 1}]

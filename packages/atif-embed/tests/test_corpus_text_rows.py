# SPDX-License-Identifier: Apache-2.0

"""CorpusTextRows: which of the rows its reader yields still need embedding.

The adapter parses nothing itself. It is handed a reader of ``(uuid, text)``
step rows and adds the selection: the text floor it asks the reader for, the
content stamp, staleness against the store's hashes, the limit, one row per
uuid, and reads that stop when the consumer does. Most tests here run it over
``fixture_step_texts``, the reader of the fixture corpus; the ones about
laziness and repeated uuids hand it a reader of their own.
"""

from __future__ import annotations

from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict, Unpack

import zstandard
from embed_fixtures import (
    ARRAY_PART_ONE,
    ARRAY_PART_TWO,
    COMPRESSED_SUFFIX,
    EXPECTED_EMBEDDABLE_UUIDS,
    LONG_SIDECHAIN_TEXT,
    LONG_USER_TEXT,
    TRAJECTORY_FILENAME,
    fixture_step_texts,
    fixture_text_rows,
    rewrite_step_text,
    write_corpus,
)

from atif_embed.domain.text_stamp import PendingText, text_hash
from atif_embed.infrastructure.corpus_text_rows import MIN_TEXT_CHARS, CorpusTextRows

if TYPE_CHECKING:
    from collections.abc import Iterator


class _SelectionOverrides(TypedDict, total=False):
    """The `iter_unembedded` keywords these tests vary, with its own types."""

    embedded: dict[str, str]
    limit: int


def _rows(corpus_root: Path, **kwargs: Unpack[_SelectionOverrides]) -> list[PendingText]:
    return list(fixture_text_rows().iter_unembedded(corpus_root, **kwargs))


def _text(index: int) -> str:
    return f"step text number {index:04d}, padded past the thirty-two character floor"


class _CountingReader:
    """A lazy reader of ``total`` rows that counts the rows it has handed out.

    The count after the consumer pulled k rows is what the laziness tests
    read: a selection that drained its reader first would show ``total``.
    """

    def __init__(self, total: int) -> None:
        self._total = total
        self.yielded = 0
        self.calls: list[tuple[Path, int]] = []

    def __call__(self, corpus_root: Path, min_chars: int) -> Iterator[tuple[str, str]]:
        self.calls.append((corpus_root, min_chars))
        for index in range(self._total):
            self.yielded += 1
            yield f"u-{index}", _text(index)


class TestSelection:
    """The rows of the fixture corpus, as the fixture reader selects them."""

    def test_yields_expected_uuids_in_order(self, corpus_root: Path) -> None:
        assert [p.uuid for p in _rows(corpus_root)] == EXPECTED_EMBEDDABLE_UUIDS

    def test_short_texts_and_keyless_steps_are_skipped(self, corpus_root: Path) -> None:
        uuids = {p.uuid for p in _rows(corpus_root)}
        assert "short-1" not in uuids  # < 32 chars

    def test_sidechain_steps_are_included(self, corpus_root: Path) -> None:
        texts = {p.uuid: p.text for p in _rows(corpus_root)}
        assert texts["sa-1"] == LONG_SIDECHAIN_TEXT

    def test_uuid_is_first_source_uuid(self, corpus_root: Path) -> None:
        uuids = {p.uuid for p in _rows(corpus_root)}
        assert "ua-1" in uuids  # first entry of ["ua-1", "ua-1b"]
        assert "ua-1b" not in uuids

    def test_array_message_flattens_with_blank_lines(self, corpus_root: Path) -> None:
        texts = {p.uuid: p.text for p in _rows(corpus_root)}
        assert texts["uc-1"] == f"{ARRAY_PART_ONE}\n\n{ARRAY_PART_TWO}"

    def test_torn_session_dirs_are_excluded(self, corpus_root: Path) -> None:
        uuids = {p.uuid for p in _rows(corpus_root)}
        assert "torn-1" not in uuids  # session dir has no meta.json

    def test_empty_corpus_returns_empty(self, tmp_path: Path) -> None:
        assert _rows(tmp_path / "nowhere") == []

    def test_compressed_trajectories_yield_the_same_rows(self, tmp_path: Path) -> None:
        root = write_corpus(tmp_path / "corpus", torn_session=True)
        expected = [(p.uuid, p.text) for p in _rows(root)]
        assert expected
        for plain in sorted((root / "sessions").glob(f"*/{TRAJECTORY_FILENAME}")):
            compressed = plain.with_name(f"{TRAJECTORY_FILENAME}{COMPRESSED_SUFFIX}")
            compressed.write_bytes(zstandard.ZstdCompressor().compress(plain.read_bytes()))
            plain.unlink()
        assert [(p.uuid, p.text) for p in _rows(root)] == expected


class TestReader:
    """What the adapter asks of the reader it is handed, and when."""

    def test_the_reader_is_asked_for_the_corpus_at_the_text_floor(self, tmp_path: Path) -> None:
        reader = _CountingReader(3)
        rows = list(CorpusTextRows(reader).iter_unembedded(tmp_path))
        assert [p.uuid for p in rows] == ["u-0", "u-1", "u-2"]
        assert reader.calls == [(tmp_path, MIN_TEXT_CHARS)]
        assert MIN_TEXT_CHARS == 32

    def test_the_floor_reaches_the_fixture_reader(self, corpus_root: Path) -> None:
        """The rows the adapter yields are the reader's rows at the adapter's floor."""
        at_floor = [uuid for uuid, _ in fixture_step_texts(corpus_root, MIN_TEXT_CHARS)]
        assert [p.uuid for p in _rows(corpus_root)] == at_floor
        unfloored = [uuid for uuid, _ in fixture_step_texts(corpus_root, 0)]
        assert "short-1" in unfloored

    def test_nothing_is_read_before_the_consumer_pulls(self, tmp_path: Path) -> None:
        reader = _CountingReader(50)
        pending = CorpusTextRows(reader).iter_unembedded(tmp_path)
        assert (reader.calls, reader.yielded) == ([], 0)
        next(pending)
        assert reader.yielded == 1
        next(pending)
        assert reader.yielded == 2

    def test_a_consumer_that_stops_early_stops_the_reads(self, tmp_path: Path) -> None:
        reader = _CountingReader(50)
        pending = CorpusTextRows(reader).iter_unembedded(tmp_path)
        taken = [p.uuid for p in islice(pending, 5)]
        assert taken == [f"u-{index}" for index in range(5)]
        assert reader.yielded == 5

    def test_limit_does_not_read_rows_past_the_cap(self, tmp_path: Path) -> None:
        reader = _CountingReader(50)
        rows = list(CorpusTextRows(reader).iter_unembedded(tmp_path, limit=3))
        assert [p.uuid for p in rows] == ["u-0", "u-1", "u-2"]
        assert reader.yielded == 3

    def test_rows_already_embedded_are_read_past_to_fill_the_limit(self, tmp_path: Path) -> None:
        """The cap counts rows yielded, so the reads go on past the embedded ones."""
        reader = _CountingReader(50)
        embedded = {f"u-{index}": text_hash(_text(index)) for index in range(10)}
        rows = list(CorpusTextRows(reader).iter_unembedded(tmp_path, embedded=embedded, limit=2))
        assert [p.uuid for p in rows] == ["u-10", "u-11"]
        assert reader.yielded == 12


class TestOneRowPerUuid:
    """The store never receives two vectors for one key."""

    def test_the_first_row_for_a_uuid_wins(self, tmp_path: Path) -> None:
        repeated = [("u-1", _text(1)), ("u-2", _text(2)), ("u-1", _text(3)), ("u-3", _text(4))]
        rows = list(CorpusTextRows(lambda _root, _floor: repeated).iter_unembedded(tmp_path))
        assert [(p.uuid, p.text) for p in rows] == [
            ("u-1", _text(1)),
            ("u-2", _text(2)),
            ("u-3", _text(4)),
        ]

    def test_a_repeat_does_not_count_against_the_limit(self, tmp_path: Path) -> None:
        repeated = [("u-1", _text(1)), ("u-1", _text(2)), ("u-2", _text(3)), ("u-3", _text(4))]
        rows = CorpusTextRows(lambda _root, _floor: repeated).iter_unembedded(tmp_path, limit=2)
        assert [p.uuid for p in rows] == ["u-1", "u-2"]

    def test_a_repeat_of_an_embedded_uuid_is_not_taken_for_a_changed_text(
        self, tmp_path: Path
    ) -> None:
        repeated = [("u-1", _text(1)), ("u-1", _text(2))]
        rows = CorpusTextRows(lambda _root, _floor: repeated).iter_unembedded(
            tmp_path, embedded={"u-1": text_hash(_text(1))}
        )
        assert list(rows) == []


class TestStamping:
    def test_every_row_carries_the_hash_of_its_text(self, corpus_root: Path) -> None:
        for pending in _rows(corpus_root):
            assert pending.text_hash == text_hash(pending.text)

    def test_short_text_is_not_flagged_truncated(self, corpus_root: Path) -> None:
        assert all(not p.truncated for p in _rows(corpus_root))


class TestStaleness:
    def test_matching_hash_is_skipped(self, corpus_root: Path) -> None:
        embedded = {p.uuid: p.text_hash for p in _rows(corpus_root)}
        assert _rows(corpus_root, embedded=embedded) == []

    def test_changed_text_under_same_uuid_is_re_yielded(self, corpus_root: Path) -> None:
        """A re-converted step must not be skipped just because its uuid is known."""
        embedded = {p.uuid: p.text_hash for p in _rows(corpus_root)}
        rewrite_step_text(corpus_root, "ua-1", LONG_USER_TEXT + " Now with a corrected tail.")
        stale = _rows(corpus_root, embedded=embedded)
        assert [p.uuid for p in stale] == ["ua-1"]
        assert stale[0].replaces_existing is True
        assert stale[0].text.endswith("corrected tail.")

    def test_new_uuid_is_not_marked_as_replacing(self, corpus_root: Path) -> None:
        assert all(not p.replaces_existing for p in _rows(corpus_root, embedded={}))

    def test_unknown_hash_for_known_uuid_replaces(self, corpus_root: Path) -> None:
        stale = _rows(corpus_root, embedded={"ua-1": "0" * 32})
        by_uuid = {p.uuid: p for p in stale}
        assert by_uuid["ua-1"].replaces_existing is True
        assert by_uuid["aa-1"].replaces_existing is False


class TestExcludeAndLimit:
    def test_embedded_filter_is_applied_before_limit(self, corpus_root: Path) -> None:
        """--limit N must make N rows of forward progress past embedded rows."""
        all_rows = _rows(corpus_root)
        embedded = {p.uuid: p.text_hash for p in all_rows[:2]}
        rows = _rows(corpus_root, embedded=embedded, limit=2)
        assert [p.uuid for p in rows] == EXPECTED_EMBEDDABLE_UUIDS[2:4]

    def test_limit_caps_rows(self, corpus_root: Path) -> None:
        assert [p.uuid for p in _rows(corpus_root, limit=3)] == EXPECTED_EMBEDDABLE_UUIDS[:3]

    def test_a_limit_of_zero_reads_nothing(self, tmp_path: Path) -> None:
        reader = _CountingReader(5)
        assert list(CorpusTextRows(reader).iter_unembedded(tmp_path, limit=0)) == []
        assert reader.yielded == 0


class TestPortSurface:
    def test_discovery_names_the_corpus_path(self) -> None:
        assert fixture_text_rows().discovery == "corpus"

    def test_commit_records_nothing(self, corpus_root: Path) -> None:
        """The reader has no watermark: the next pass yields every row again."""
        rows = fixture_text_rows()
        before = [p.uuid for p in rows.iter_unembedded(corpus_root)]
        rows.commit(stored_rows=len(before))
        assert [p.uuid for p in rows.iter_unembedded(corpus_root)] == before

# SPDX-License-Identifier: Apache-2.0

"""A Codex rollout stored zstd-compressed (``rollout-<ts>-<uuid>.jsonl.zst``) converts as its plain form.

Codex compresses a cold rollout in place (``codex-rs/rollout/src/compression.rs``
at ``rust-v0.177.1``, behind the ``local_thread_store_compression`` feature,
which is under development and off by default): one zstd frame at level 3 with
the content size in its header, under the plain name plus ``.zst``, with the
plain file's mtime. These tests hold the converter to that form: the same
artifacts as the plain file, one read, an archive of the file as stored, and a
``DomainError`` for every damaged or hostile file.
"""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path

import pytest
import zstandard
from codex_fixtures import CODEX_SESSION_ID
from hypothesis import given, strategies as st

from atif_converter.application.convert_and_audit import convert_and_audit
from atif_converter.application.convert_codex import convert_codex_and_audit
from atif_converter.domain.errors import (
    ConversionError,
    DomainError,
    EmptySessionError,
    InvalidSessionInput,
)
from atif_converter.infrastructure import raw_records
from atif_converter.infrastructure.codex_adapter import codex_session_id, convert_codex_session
from atif_converter.infrastructure.codex_converter import read_codex_rollout
from atif_converter.infrastructure.raw_records import (
    load_session,
    mutated_files,
    read_snapshot_records,
    take_session_snapshot,
)
from atif_converter.infrastructure.source_archive import SourceArchiveWriter


def codex_frame(data: bytes) -> bytes:
    """``data`` as Codex's ``encode_zstd_to_writer`` stores it: one frame, level 3, size pledged."""
    return zstandard.ZstdCompressor(level=3, write_content_size=True).compress(data)


#: Any JSON value: scalars, and lists and objects of them, with text that holds
#: every character the string scan has to step over.
_JSON_TEXT = st.text(alphabet=st.sampled_from(list('ab ,:[]{}"\\\n\u00e9')), max_size=12)
_JSON_VALUES = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | _JSON_TEXT,
    lambda children: (
        st.lists(children, max_size=4) | st.dictionaries(_JSON_TEXT, children, max_size=4)
    ),
    max_leaves=25,
)


def _values_and_keys(value: object) -> int:
    """How many values a parsed JSON document holds, each object key counted with them."""
    if isinstance(value, dict):
        return 1 + len(value) + sum(_values_and_keys(item) for item in value.values())
    if isinstance(value, list):
        return 1 + sum(_values_and_keys(item) for item in value)
    return 1


def _count_parses(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every line the reader hands to ``json.loads`` from here on."""
    parsed: list[str] = []
    real = raw_records.json.loads

    def counting_loads(text: str) -> object:
        parsed.append(text)
        return real(text)

    monkeypatch.setattr(raw_records.json, "loads", counting_loads)
    return parsed


def _count_lines_taken(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every line the text layer hands to the reader's line bound from here on."""
    taken: list[str] = []
    real = raw_records._json_values_bound

    def counting_bound(line: str) -> int:
        taken.append(line)
        return real(line)

    monkeypatch.setattr(raw_records, "_json_values_bound", counting_bound)
    return taken


def compress(rollout: Path, frame: bytes | None = None) -> Path:
    """Replace a plain rollout with its compressed form, as Codex does."""
    compressed = rollout.with_name(rollout.name + ".zst")
    compressed.write_bytes(codex_frame(rollout.read_bytes()) if frame is None else frame)
    rollout.unlink()
    return compressed


class TestSameArtifactsAsThePlainRollout:
    def test_every_artifact_is_equal(self, codex_rollout: Path) -> None:
        plain_result, plain_report = convert_codex_and_audit(codex_rollout)
        result, report = convert_codex_and_audit(compress(codex_rollout))
        assert result.trajectory == plain_result.trajectory
        assert result.edges_lines == plain_result.edges_lines
        assert result.events_lines == plain_result.events_lines
        assert result.validation_errors == ()
        assert report.to_json() == plain_report.to_json()

    def test_edges_name_the_plain_file(self, codex_rollout: Path) -> None:
        """``source_file`` is Codex's canonical name, so compressing changes no edge."""
        plain_name = codex_rollout.name
        loaded = load_session(compress(codex_rollout))
        assert {source for _record, source in loaded.record_pairs()} == {plain_name}
        assert {source for _r, source in read_snapshot_records(loaded.snapshot)} == {plain_name}

    def test_the_session_id_comes_from_the_plain_name(self, codex_rollout: Path) -> None:
        assert codex_session_id(compress(codex_rollout)) == CODEX_SESSION_ID

    def test_frames_one_after_another_are_all_read(self, codex_rollout: Path) -> None:
        """Codex's reader decodes across frames; one without a content size reads too."""
        data = codex_rollout.read_bytes()
        cut = data.index(b"\n") + 1
        streamed = zstandard.ZstdCompressor(write_content_size=False).compressobj()
        frames = codex_frame(data[:cut]) + streamed.compress(data[cut:]) + streamed.flush()
        expected = load_session(codex_rollout).main_records
        assert load_session(compress(codex_rollout, frames)).main_records == expected

    def test_the_readers_outside_the_use_case_decode_it_too(self, codex_rollout: Path) -> None:
        expected = read_codex_rollout(codex_rollout)
        plain = convert_codex_session(codex_rollout).trajectory
        compressed = compress(codex_rollout)
        assert read_codex_rollout(compressed) == expected
        assert convert_codex_session(compressed).trajectory == plain


class TestOneReadAndTheFileAsStored:
    def test_the_fingerprint_is_of_the_stored_bytes(self, codex_rollout: Path) -> None:
        compressed = compress(codex_rollout)
        loaded = load_session(compressed)
        assert loaded.snapshot == take_session_snapshot(compressed)
        assert loaded.snapshot.fingerprints[compressed].size == compressed.stat().st_size
        assert mutated_files(loaded.snapshot) == ()

    def test_the_archive_holds_the_compressed_file_byte_for_byte(
        self, codex_rollout: Path, tmp_path: Path
    ) -> None:
        compressed = compress(codex_rollout)
        writer = SourceArchiveWriter(tmp_path / "archive", base=compressed.parent)
        convert_codex_and_audit(compressed, archive=writer)
        (member,) = (tmp_path / "archive").iterdir()
        assert member.name == compressed.name + ".zst"
        stored = zstandard.ZstdDecompressor().decompressobj().decompress(member.read_bytes())
        assert stored == compressed.read_bytes()
        assert [f.relative_path for f in writer.files] == [compressed.name]
        assert writer.files[0].size == compressed.stat().st_size

    def test_a_rewrite_during_conversion_is_refused(
        self, codex_rollout: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        other = codex_frame(codex_rollout.read_bytes() + b"\n")
        compressed = compress(codex_rollout)
        real = raw_records.load_session

        def load_then_rewrite(path: Path) -> raw_records.LoadedSession:
            loaded = real(path)
            compressed.write_bytes(other)
            return loaded

        monkeypatch.setattr(
            "atif_converter.infrastructure.harbor_adapter.load_session", load_then_rewrite
        )
        with pytest.raises(DomainError, match="changed"):
            convert_codex_and_audit(compressed)


class TestDamagedAndHostileFiles:
    """Rules 1 and 2: every such file is one ``DomainError``, at a bounded cost."""

    def test_a_frame_cut_short_is_refused_not_half_converted(self, codex_rollout: Path) -> None:
        frame = codex_frame(codex_rollout.read_bytes())
        for keep in (len(frame) - 1, len(frame) // 2, 5):
            path = codex_rollout.with_name(codex_rollout.name + ".zst")
            path.write_bytes(frame[:keep])
            with pytest.raises(ConversionError, match="cut short"):
                convert_codex_and_audit(path)

    def test_a_cut_frame_that_declares_no_size_is_refused(self, codex_rollout: Path) -> None:
        """The frame's own end is the evidence, so a frame with no content size is held to it too."""
        data = codex_rollout.read_bytes()
        streamed = zstandard.ZstdCompressor(write_content_size=False).compressobj()
        frame = streamed.compress(data) + streamed.flush()
        assert zstandard.get_frame_parameters(frame).content_size == zstandard.CONTENTSIZE_UNKNOWN
        path = codex_rollout.with_name(codex_rollout.name + ".zst")
        for keep in (len(frame) - 1, len(frame) // 2):
            path.write_bytes(frame[:keep])
            with pytest.raises(ConversionError, match="cut short"):
                convert_codex_and_audit(path)

    def test_a_frame_flushed_and_never_ended_is_refused(self, codex_rollout: Path) -> None:
        """Every record decodes, and the frame still has no end: the writer was interrupted."""
        data = codex_rollout.read_bytes()
        open_frame = zstandard.ZstdCompressor(write_content_size=False).compressobj()
        flushed = open_frame.compress(data) + open_frame.flush(zstandard.COMPRESSOBJ_FLUSH_BLOCK)
        decoder = zstandard.ZstdDecompressor().decompressobj()
        assert decoder.decompress(flushed) == data
        assert not decoder.eof
        with pytest.raises(ConversionError, match="cut short"):
            convert_codex_and_audit(compress(codex_rollout, flushed))

    def test_a_cut_second_frame_is_refused(self, codex_rollout: Path) -> None:
        data = codex_rollout.read_bytes()
        half = data.index(b"\n") + 1
        second = codex_frame(data[half:])
        frames = codex_frame(data[:half]) + second[: len(second) // 2]
        with pytest.raises(ConversionError, match="cut short"):
            convert_codex_and_audit(compress(codex_rollout, frames))

    def test_plain_jsonl_under_the_compressed_name_is_refused(self, codex_rollout: Path) -> None:
        compressed = compress(codex_rollout, codex_rollout.read_bytes())
        with pytest.raises(ConversionError, match="not readable zstd"):
            convert_codex_and_audit(compressed)

    def test_bytes_after_the_last_frame_are_refused(self, codex_rollout: Path) -> None:
        frame = codex_frame(codex_rollout.read_bytes())
        compressed = compress(codex_rollout, frame + b'{"type": "session_meta"}\n')
        with pytest.raises(ConversionError):
            convert_codex_and_audit(compressed)

    def test_a_file_of_no_bytes_is_refused_not_recorded_as_an_empty_session(
        self, codex_rollout: Path
    ) -> None:
        """Codex compresses even an empty rollout to a frame: no bytes is a copy that was cut off."""
        with pytest.raises(ConversionError, match="holds no zstd frame"):
            convert_codex_and_audit(compress(codex_rollout, b""))

    def test_a_frame_that_holds_nothing_is_an_empty_session(self, codex_rollout: Path) -> None:
        """What Codex writes for an empty rollout: a whole frame, and nothing to convert."""
        with pytest.raises(EmptySessionError):
            convert_codex_and_audit(compress(codex_rollout, codex_frame(b"")))

    def test_decoded_text_that_is_not_utf8_is_a_conversion_error(self, codex_rollout: Path) -> None:
        with pytest.raises(ConversionError):
            convert_codex_and_audit(compress(codex_rollout, codex_frame(b"\xff\xfe\n")))

    def test_output_past_the_bound_is_refused(
        self, codex_rollout: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A small file that decodes past the bound stops there: the frame's own size claim is not trusted."""
        monkeypatch.setattr(raw_records, "MAX_DECODED_TRANSCRIPT_BYTES", 1024 * 1024)
        blank = b" " * (4 * 1024 * 1024)
        unsized = zstandard.ZstdCompressor(write_content_size=False).compressobj()
        for frame in (codex_frame(blank), unsized.compress(blank) + unsized.flush()):
            assert len(frame) < 4096
            path = codex_rollout.with_name(codex_rollout.name + ".zst")
            path.write_bytes(frame)
            with pytest.raises(ConversionError, match="decodes to more than"):
                convert_codex_and_audit(path)

    def test_countless_tiny_records_are_refused_before_the_rest_is_parsed(
        self, codex_rollout: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Tiny records stay far under the byte bound: the count of lines is what stops them."""
        monkeypatch.setattr(raw_records, "MAX_DECODED_TRANSCRIPT_LINES", 1000)
        parsed = _count_parses(monkeypatch)
        tiny = b"{}\n" * 200_000
        assert len(tiny) < raw_records.MAX_DECODED_TRANSCRIPT_BYTES
        compressed = compress(codex_rollout, codex_frame(tiny))
        assert compressed.stat().st_size < 4096
        with pytest.raises(ConversionError, match="more than 1000 lines"):
            convert_codex_and_audit(compressed)
        assert len(parsed) == 1000
        with pytest.raises(ConversionError, match="more than 1000 lines"):
            read_codex_rollout(compressed)

    def test_every_value_counts_and_the_line_that_passes_the_bound_is_not_parsed(
        self, codex_rollout: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(raw_records, "MAX_DECODED_TRANSCRIPT_VALUES", 1000)
        parsed = _count_parses(monkeypatch)
        compressed = compress(codex_rollout, codex_frame(b'{"a": [1, 2]}\n' * 400))
        with pytest.raises(ConversionError, match="more than 1000 JSON values"):
            convert_codex_and_audit(compressed)
        assert len(parsed) == 1000 // 5, "each line counts an object, a key, a list and two numbers"

    def test_one_line_of_nothing_but_structure_is_refused_unparsed(
        self, codex_rollout: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A single line of empty containers parses to many times its size, and counts no lines."""
        monkeypatch.setattr(raw_records, "MAX_DECODED_TRANSCRIPT_VALUES", 1000)
        parsed = _count_parses(monkeypatch)
        line = b"[" + b"[]," * 100_000 + b"[]]\n"
        compressed = compress(codex_rollout, codex_frame(line))
        with pytest.raises(ConversionError, match="more than 1000 JSON values"):
            convert_codex_and_audit(compressed)
        assert parsed == []

    @pytest.mark.parametrize("separator", [b"\n", b"\r", b"\r\n"])
    def test_the_line_bound_counts_lines_as_the_parser_splits_them(
        self, codex_rollout: Path, monkeypatch: pytest.MonkeyPatch, separator: bytes
    ) -> None:
        monkeypatch.setattr(raw_records, "MAX_DECODED_TRANSCRIPT_LINES", 10)
        compressed = compress(codex_rollout, codex_frame((b"{}" + separator) * 10))
        assert len(load_session(compressed).main_records) == 10
        compressed.write_bytes(codex_frame((b"{}" + separator) * 11))
        with pytest.raises(ConversionError, match="more than 10 lines"):
            load_session(compressed)

    def test_blank_lines_count_toward_the_bound(
        self, codex_rollout: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A blank line holds no record and still costs a step, so it is counted."""
        monkeypatch.setattr(raw_records, "MAX_DECODED_TRANSCRIPT_LINES", 1000)
        compressed = compress(codex_rollout, codex_frame(b"\n" * 5000))
        with pytest.raises(ConversionError, match="more than 1000 lines"):
            convert_codex_and_audit(compressed)

    def test_json_carried_inside_a_string_counts_too(
        self, codex_rollout: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A tool call's arguments are JSON in a string, parsed again later: its structure counts."""
        monkeypatch.setattr(raw_records, "MAX_DECODED_TRANSCRIPT_VALUES", 1000)
        parsed = _count_parses(monkeypatch)
        arguments = json.dumps([[]] * 2000)
        record = {"type": "response_item", "payload": {"arguments": arguments}}
        data = (json.dumps(record) + "\n").encode("utf-8")
        with pytest.raises(ConversionError, match="more than 1000 JSON values"):
            convert_codex_and_audit(compress(codex_rollout, codex_frame(data)))
        assert parsed == []

    def test_ordinary_text_in_a_string_costs_its_punctuation_only(
        self, codex_rollout: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(raw_records, "MAX_DECODED_TRANSCRIPT_VALUES", 100)
        record = {"output": "A sentence, then another: forty words of prose. " * 20, "ok": True}
        data = (json.dumps(record) + "\n").encode("utf-8")
        compressed = compress(codex_rollout, codex_frame(data))
        assert load_session(compressed).main_records == [record]

    @given(value=_JSON_VALUES, ensure_ascii=st.booleans(), indent=st.sampled_from([None, 0, 2]))
    def test_the_bound_is_never_under_what_the_parser_builds(
        self, value: object, ensure_ascii: bool, indent: int | None
    ) -> None:
        text = json.dumps(value, ensure_ascii=ensure_ascii, indent=indent)
        assert raw_records._json_values_bound(text) >= _values_and_keys(json.loads(text))

    @given(value=_JSON_VALUES)
    def test_the_bound_covers_json_parsed_again_out_of_a_string(self, value: object) -> None:
        inner = json.dumps(value)
        outer = json.dumps({"arguments": inner})
        outer_values = _values_and_keys(json.loads(outer))
        inner_values = _values_and_keys(json.loads(inner))
        # The inner document's root is the string the outer parse already counted.
        assert raw_records._json_values_bound(outer) >= outer_values + inner_values - 1

    def test_a_line_nested_deeper_than_the_parser_reads_is_refused(
        self, codex_rollout: Path
    ) -> None:
        """Under the value bound, and the parser gives up on it: still one ``DomainError``."""
        compressed = compress(codex_rollout, codex_frame(b"[" * 200_000 + b"\n"))
        assert compressed.stat().st_size < 64
        with pytest.raises(ConversionError, match="nests a line deeper"):
            convert_codex_and_audit(compressed)
        with pytest.raises(ConversionError, match="nests a line deeper"):
            read_codex_rollout(compressed)

    def test_a_plain_file_yields_the_lines_a_text_open_yields(self, tmp_path: Path) -> None:
        """Every line ending, a separator legal inside a JSON string, and a torn last line."""
        text = 'a\r\nb\rc\n\u2028d\x0c\n{"x": 1}\n\n{"torn'
        path = tmp_path / "rollout-x.jsonl"
        path.write_bytes(text.encode("utf-8"))
        with path.open(encoding="utf-8") as handle:
            expected = list(handle)
        with raw_records.open_transcript_text(path) as lines:
            assert list(lines) == expected
        assert len(expected) == 7

    def test_the_bounds_are_for_the_compressed_form_only(
        self, codex_rollout: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A plain rollout costs what it occupies on disk and is read as it always was."""
        expected = load_session(codex_rollout).main_records
        monkeypatch.setattr(raw_records, "MAX_DECODED_TRANSCRIPT_VALUES", 1)
        monkeypatch.setattr(raw_records, "MAX_DECODED_TRANSCRIPT_LINES", 1)
        monkeypatch.setattr(raw_records, "MAX_DECODED_TRANSCRIPT_LINE_BYTES", 1)
        monkeypatch.setattr(raw_records, "MAX_DECODED_TRANSCRIPT_BYTES", 1)
        assert len(expected) > 1
        assert load_session(codex_rollout).main_records == expected
        assert read_codex_rollout(codex_rollout) == expected
        assert [
            record
            for record, _source in read_snapshot_records(load_session(codex_rollout).snapshot)
        ] == [record for record in expected if isinstance(record, dict)]

    def test_one_line_that_outgrows_the_bound_is_refused_while_it_is_still_bytes(
        self, codex_rollout: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A line costs many times its bytes once it is text, so it is stopped in the decoder."""
        monkeypatch.setattr(raw_records, "MAX_DECODED_TRANSCRIPT_LINE_BYTES", 16 * 1024)
        text_layer = _count_lines_taken(monkeypatch)
        noise = b"".join(hashlib.sha256(bytes([n % 256, n // 256])).digest() for n in range(4096))
        line = b'{"text": "' + noise.hex().encode("ascii") + b'"}\n'
        frame = codex_frame(line)
        assert len(frame) > 16 * raw_records._COMPRESSED_FEED_BYTES, "many decode steps"
        with pytest.raises(ConversionError, match="holds a line longer than 16384 bytes"):
            convert_codex_and_audit(compress(codex_rollout, frame))
        assert text_layer == []

    def test_a_long_line_inside_one_decode_step_is_refused_before_it_is_parsed(
        self, codex_rollout: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(raw_records, "MAX_DECODED_TRANSCRIPT_LINE_BYTES", 16 * 1024)
        parsed = _count_parses(monkeypatch)
        frame = codex_frame(b'{"a": 1}\n"' + b"x" * (64 * 1024) + b'"\n{"a": 2}\n')
        assert len(frame) < raw_records._COMPRESSED_FEED_BYTES, "one decode step"
        with pytest.raises(ConversionError, match="holds a line longer than 16384 bytes"):
            convert_codex_and_audit(compress(codex_rollout, frame))
        assert parsed == ['{"a": 1}']

    def test_a_line_at_the_bound_is_read(
        self, codex_rollout: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(raw_records, "MAX_DECODED_TRANSCRIPT_LINE_BYTES", 1000)
        record = '{"text": "' + "x" * 987 + '"}'
        assert len(record) == 999
        for ending in (b"\n", b"\r\n", b"\r"):
            compressed = compress(codex_rollout, codex_frame(record.encode("ascii") + ending) * 3)
            assert len(load_session(compressed).main_records) == 3
            compressed.rename(codex_rollout)

    def test_a_number_longer_than_the_parser_converts_is_refused(self, codex_rollout: Path) -> None:
        """Python refuses an integer of more than 4,300 digits with a ``ValueError`` of its own."""
        compressed = compress(codex_rollout, codex_frame(b"1" * 5000 + b"\n"))
        assert compressed.stat().st_size < 64
        with pytest.raises(ConversionError, match="holds a number longer"):
            convert_codex_and_audit(compressed)
        with pytest.raises(ConversionError, match="holds a number longer"):
            read_codex_rollout(compressed)

    def test_a_long_expansion_costs_time_in_proportion_to_its_output(
        self, codex_rollout: Path
    ) -> None:
        """One decode step can return megabytes; handing them out must not copy the rest each read."""
        compressed = compress(codex_rollout, codex_frame(b" " * (32 * 1024 * 1024) + b"\n"))
        reads = 0
        with io.FileIO(compressed) as raw:
            reader = raw_records._ZstdTranscriptReader(raw, compressed)
            buffer = bytearray(8192)
            assert reader.readinto(buffer) == len(buffer)
            decoded = reader._pending
            while reader.readinto(buffer):
                reads += 1
                assert reader._pending is decoded, "the undelivered bytes were copied"
        assert reads > 1000

    def test_a_window_larger_than_zstd_allows_by_default_is_refused(
        self, codex_rollout: Path
    ) -> None:
        params = zstandard.ZstdCompressionParameters.from_level(3, window_log=28, enable_ldm=True)
        big = zstandard.ZstdCompressor(compression_params=params).compressobj()
        frame = big.compress(b" " * (300 * 1024 * 1024)) + big.flush()
        with pytest.raises(ConversionError, match="not readable zstd"):
            convert_codex_and_audit(compress(codex_rollout, frame))


class TestOnlyCodexHasTheForm:
    def test_a_claude_code_session_named_jsonl_zst_is_not_a_session(self, tmp_path: Path) -> None:
        path = tmp_path / "00000000-0000-4000-8000-000000000000.jsonl.zst"
        path.write_bytes(codex_frame(b"{}\n"))
        with pytest.raises(InvalidSessionInput, match="not a session JSONL file"):
            convert_and_audit(path)

    def test_a_compressed_side_file_in_a_claude_code_session_is_not_read(
        self, synthetic_session: Path
    ) -> None:
        expected, _report = convert_and_audit(synthetic_session)
        side = synthetic_session.with_suffix("") / "subagents" / "agent-cold.jsonl.zst"
        side.parent.mkdir(parents=True, exist_ok=True)
        side.write_bytes(codex_frame(b'{"type": "user", "uuid": "made-up"}\n'))
        assert side not in load_session(synthetic_session).snapshot.files
        result, _report = convert_and_audit(synthetic_session)
        assert result.trajectory == expected.trajectory
        assert result.edges_lines == expected.edges_lines

    @pytest.mark.parametrize("name", ["..zst", ".zst", "x.zst"])
    def test_a_name_that_is_not_a_compressed_transcript_is_refused_not_a_crash(
        self, tmp_path: Path, name: str
    ) -> None:
        path = tmp_path / name
        path.write_bytes(codex_frame(b"{}\n"))
        assert raw_records.plain_transcript_path(path) == path
        for convert in (convert_codex_and_audit, convert_codex_session, convert_and_audit):
            with pytest.raises(InvalidSessionInput):
                convert(path)

    @pytest.mark.parametrize("name", [".jsonl", ".jsonl.zst"])
    def test_a_file_named_with_the_suffix_alone_is_not_a_transcript(
        self, tmp_path: Path, name: str
    ) -> None:
        """A transcript is told by its suffix, and a name that is only the suffix has none."""
        path = tmp_path / name
        path.write_bytes(codex_frame(b"{}\n") if name.endswith(".zst") else b"{}\n")
        with pytest.raises(InvalidSessionInput):
            convert_and_audit(path)
        with pytest.raises(InvalidSessionInput):
            convert_codex_and_audit(path)
        with pytest.raises(InvalidSessionInput):
            convert_codex_session(path)

    @pytest.mark.parametrize("name", ["rollout-x.zst", "rollout-x.jsonl.zst.tmp", "rollout-x.json"])
    def test_other_suffixes_stay_refused_and_the_message_names_both_forms(
        self, tmp_path: Path, name: str
    ) -> None:
        path = tmp_path / name
        path.write_bytes(b"{}\n")
        with pytest.raises(InvalidSessionInput, match=r"\.jsonl, or \.jsonl\.zst"):
            convert_codex_and_audit(path)

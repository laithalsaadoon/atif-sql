# SPDX-License-Identifier: Apache-2.0

"""Documents are read through the official ATIF SDK, and a v1 trajectory takes the v1 ingestion path.

Held here:

* what a reader of ATIF v2 owes a document, on upstream's own reader
  conformance cases: an unknown record type is skipped, an unknown meta field
  is ignored, an integer written as a decimal string is an integer, a line of
  more than 16 MiB is read;
* every valid upstream trajectories document, the reference events document
  and upstream's v1 cases come out as v2 trajectory records;
* the v1 ingestion path: the converter's inlined subagents become child
  trajectories with their lineage, a subagent's subagent hangs under it, each
  step keeps the number it had, and the converter's ``extra`` facts reach the
  typed v2 fields; the result is a document the SDK's validator passes;
* a session's stored document: splitting a file by session and upserting it.
"""

from __future__ import annotations

import copy
import io
import json
import tracemalloc
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings as hyp_settings, strategies as st
from spine_fixtures import (
    META_RECORD,
    READER_CASES,
    REFERENCE_EVENTS,
    REFERENCE_TRAJECTORIES,
    UPSTREAM,
    V1_CASES,
    VALID_TRAJECTORIES,
    read_records,
    step_record,
    tool_action,
    trajectory_record,
)

from atif_duck.domain.session_documents import (
    DIGEST_PREFIX,
    KEY_NAME_MAX_CHARS,
    SessionDocumentError,
    directory_name,
    document_text,
    merge_session_document,
    parse_document_text,
    session_keys,
    split_sessions,
)
from atif_duck.domain.spine import EXTENSION_NAMESPACE, META_NAMESPACE
from atif_duck.domain.spine_rows import SESSION_STEP_ID_KEY, build_rows
from atif_duck.domain.v1_bridge import (
    INLINE_STEP_ID_KEY,
    STOP_REASONS,
    V1_NAMESPACE,
    embed_inlined_subagents,
    promote_v1_extras,
    subagent_trajectory_id,
)
from atif_duck.infrastructure.atif_documents import (
    FORMAT_V1,
    FORMAT_V2_EVENTS,
    FORMAT_V2_TRAJECTORIES,
    MAX_LINE_BYTES,
    SEVERITY_ERROR,
    UNNAMED_PREFIX,
    DocumentRefusedError,
    DocumentUnreadableError,
    read_document_bytes,
    records_from_bytes,
    records_from_file,
    records_from_v1,
    validate_bytes,
    validate_records,
)

READER = UPSTREAM / "conformance" / "v2" / "reader"
SPEC_LINE_FLOOR = 16 * 1024 * 1024


def _kinds(records: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for record in records:
        counts[record["type"]] = counts.get(record["type"], 0) + 1
    return counts


def _errors(records: list[dict[str, Any]]) -> list[str]:
    return [f.rule_id for f in validate_records(records) if f.severity == SEVERITY_ERROR]


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


class TestReading:
    @pytest.mark.parametrize("path", VALID_TRAJECTORIES, ids=lambda p: p.parent.name)
    def test_a_valid_upstream_document_is_read_as_it_is(self, path: Path) -> None:
        loaded = records_from_file(path)
        assert loaded.source_format == FORMAT_V2_TRAJECTORIES
        assert loaded.source_schema_version == "ATIF-v2.0"
        written = read_records(path)
        assert _kinds(loaded.records) == _kinds(written)
        assert loaded.records[0]["type"] == "meta"
        assert _errors(loaded.records) == []

    def test_the_events_document_consolidates_to_the_trajectories_document(self) -> None:
        events = records_from_file(REFERENCE_EVENTS)
        trajectories = records_from_file(REFERENCE_TRAJECTORIES)
        assert events.source_format == FORMAT_V2_EVENTS
        assert _kinds(events.records) == _kinds(trajectories.records)
        from_events = build_rows([(events.records, None)]).tables
        from_trajectories = build_rows([(trajectories.records, None)]).tables
        # The two files were written at different times, and say so in their
        # meta records; every row a record of the session makes is the same.
        own_meta = [
            row for row in from_trajectories["extensions"] if row["namespace"] == META_NAMESPACE
        ]
        assert [row["data"] for row in own_meta] == [
            {"create_time": read_records(REFERENCE_TRAJECTORIES)[0]["meta"]["create_time"]}
        ]
        for tables in (from_events, from_trajectories):
            tables["extensions"] = [
                row for row in tables["extensions"] if row["namespace"] != META_NAMESPACE
            ]
        assert from_events == from_trajectories

    def test_a_file_is_recognized_by_its_first_line_not_its_name(self, tmp_path: Path) -> None:
        renamed = tmp_path / "notes.txt"
        renamed.write_bytes(REFERENCE_TRAJECTORIES.read_bytes())
        assert records_from_file(renamed).source_format == FORMAT_V2_TRAJECTORIES

    def test_an_unknown_record_type_is_skipped_and_an_unknown_meta_field_ignored(self) -> None:
        path = READER / "unknown-record-and-meta-field" / "input.atif.jsonl"
        written = read_records(path)
        assert "future_checkpoint" in {record["type"] for record in written}
        loaded = records_from_file(path)
        assert "future_checkpoint" not in {record["type"] for record in loaded.records}
        assert _kinds(loaded.records)["step"] == _kinds(written)["step"]
        # The strict validator rejects the same file: a reader may not gate on it.
        assert any(f.severity == SEVERITY_ERROR for f in validate_bytes(path.read_bytes()))

    def test_an_integer_written_as_a_decimal_string_is_an_integer(self) -> None:
        path = READER / "protojson-ints" / "input.atif-e.jsonl"
        assert '"1200"' in path.read_text(encoding="utf-8")
        loaded = records_from_file(path)
        metrics = [
            record["step"]["metrics"]
            for record in loaded.records
            if record["type"] == "step" and record["step"].get("metrics")
        ]
        tokens = [value for m in metrics for key, value in m.items() if key.endswith("_tokens")]
        assert tokens
        assert all(isinstance(value, int) and not isinstance(value, bool) for value in tokens)

    @pytest.mark.parametrize("path", READER_CASES, ids=lambda p: p.parent.name)
    def test_every_upstream_reader_case_loads(self, path: Path) -> None:
        rows = build_rows([(records_from_file(path).records, None)])
        assert rows.tables["trajectories"]
        assert rows.tables["steps"]

    def test_a_line_longer_than_the_specifications_floor_is_read(self) -> None:
        assert MAX_LINE_BYTES >= SPEC_LINE_FLOOR
        records = read_records(VALID_TRAJECTORIES[-1])
        step = next(record for record in records if record["type"] == "step")
        step["step"]["content"] = [{"type": "text", "text": "x" * (SPEC_LINE_FLOOR + 1024)}]
        loaded = records_from_bytes(document_text(records).encode("utf-8"))
        texts = [
            part["text"]
            for record in loaded.records
            if record["type"] == "step"
            for part in record["step"].get("content") or []
            if part.get("type") == "text"
        ]
        assert max(len(text) for text in texts) == SPEC_LINE_FLOOR + 1024

    def test_a_file_from_elsewhere_is_read_under_the_sdks_own_bounds(self) -> None:
        """The raised bounds are for a corpus's own documents; the default is the SDK's."""
        records = read_records(VALID_TRAJECTORIES[-1])
        step = next(record for record in records if record["type"] == "step")
        step["step"]["content"] = [{"type": "text", "text": "x" * (SPEC_LINE_FLOOR + 1024)}]
        data = document_text(records).encode("utf-8")
        with pytest.raises(DocumentRefusedError, match="LimitExceededError"):
            records_from_bytes(data, raised_limits=False)
        assert any(
            finding.severity == SEVERITY_ERROR
            for finding in validate_bytes(data, raised_limits=False)
        )
        assert records_from_bytes(data, raised_limits=True).records

    def test_a_zstd_frame_is_decompressed_and_a_plain_file_read_as_it_is(
        self, tmp_path: Path
    ) -> None:
        import zstandard

        plain = REFERENCE_TRAJECTORIES.read_bytes()
        packed = tmp_path / "session.atif.jsonl.zst"
        packed.write_bytes(zstandard.ZstdCompressor().compress(plain))
        assert read_document_bytes(packed) == plain
        assert read_document_bytes(REFERENCE_TRAJECTORIES) == plain
        assert (
            records_from_file(packed).records == records_from_file(REFERENCE_TRAJECTORIES).records
        )
        torn = tmp_path / "torn.zst"
        torn.write_bytes(packed.read_bytes()[:-8])
        with pytest.raises(DocumentRefusedError, match="an incomplete zstd frame"):
            read_document_bytes(torn)

    def test_a_zstd_file_of_several_frames_is_their_contents_in_order(self, tmp_path: Path) -> None:
        """What a parallel compressor or an appending writer leaves: legal, and one document."""
        import zstandard

        plain = REFERENCE_TRAJECTORIES.read_bytes()
        lines = plain.splitlines(keepends=True)
        compressor = zstandard.ZstdCompressor()
        packed = tmp_path / "frames.atif.jsonl.zst"
        packed.write_bytes(
            compressor.compress(b"".join(lines[:4])) + compressor.compress(b"".join(lines[4:]))
        )
        assert read_document_bytes(packed) == plain
        assert (
            records_from_file(packed).records == records_from_file(REFERENCE_TRAJECTORIES).records
        )
        torn = tmp_path / "torn.zst"
        torn.write_bytes(packed.read_bytes()[:-8])
        with pytest.raises(DocumentRefusedError, match="an incomplete zstd frame"):
            read_document_bytes(torn)

    def test_a_frame_that_records_no_size_is_refused_when_it_is_cut_short(
        self, tmp_path: Path
    ) -> None:
        """A streamed frame has no content size in its header: its end marker is what is checked."""
        import zstandard

        # Lines of one kibibyte, so every block of the frame ends on a line end
        # and what a cut frame still decodes to is whole lines.
        line = b'{"type":"extension","extension":{"namespace":"a.b","data":"%s"}}\n'
        plain = b"".join(
            line % f"{number:07d}".encode().rjust(1024 - len(line) + 2, b"x")
            for number in range(600)
        )
        assert len(plain) == 600 * 1024
        packed = tmp_path / "streamed.zst"
        with packed.open("wb") as raw, zstandard.ZstdCompressor().stream_writer(raw) as writer:
            writer.write(plain)
        assert zstandard.frame_content_size(packed.read_bytes()[:18]) == -1
        assert read_document_bytes(packed) == plain
        whole = packed.read_bytes()
        packed.write_bytes(whole[: len(whole) * 6 // 10])
        with pytest.raises(DocumentRefusedError, match="an incomplete zstd frame"):
            read_document_bytes(packed)

    def test_a_zstd_file_is_bounded_like_one_document_not_like_a_whole_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The SDK stops a document at the smaller of its two byte bounds, and so does this reader."""
        import atif
        import zstandard

        from atif_duck.infrastructure import atif_documents

        document_bound = 1024 * 1024
        monkeypatch.setattr(
            atif_documents,
            "_limits",
            lambda *, raised=True: atif.ReadLimits(
                max_document_bytes=document_bound, max_total_bytes=64 * document_bound
            ),
        )
        path = tmp_path / "two-bounds.zst"
        path.write_bytes(zstandard.ZstdCompressor().compress(b"\n" * (2 * document_bound)))
        with pytest.raises(DocumentRefusedError, match=f"bound of {document_bound} bytes"):
            read_document_bytes(path, raised_limits=False)

    @pytest.mark.parametrize("compressed", [False, True])
    def test_a_file_larger_than_the_bound_is_refused_before_it_is_held_whole(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, compressed: bool
    ) -> None:
        """A small file that expands past the bound is stopped one byte after it."""
        import atif
        import zstandard

        from atif_duck.infrastructure import atif_documents

        bound = 1024 * 1024
        monkeypatch.setattr(
            atif_documents,
            "_limits",
            lambda *, raised=True: atif.ReadLimits(max_total_bytes=bound if not raised else 2**40),
        )
        whole = b"\n" * (64 * bound)
        path = tmp_path / "big"
        path.write_bytes(zstandard.ZstdCompressor().compress(whole) if compressed else whole)
        del whole
        tracemalloc.start()
        try:
            with pytest.raises(
                DocumentRefusedError, match="larger than the reader's bound"
            ) as info:
                read_document_bytes(path, raised_limits=False)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert "--raise-limits" in str(info.value)
        # 64 times the bound was on offer; a few chunks of it were ever held.
        assert peak < 16 * bound
        assert len(read_document_bytes(path, raised_limits=True)) == 64 * bound

    @pytest.mark.parametrize(
        "data", [b"", b"not json\n", b'{"type":"step"}\n', b'{"schema_version":"ATIF-v9.0"}\n']
    )
    def test_what_the_sdk_cannot_read_is_refused(self, data: bytes) -> None:
        with pytest.raises(DocumentRefusedError):
            records_from_bytes(data, name="odd")

    def test_a_missing_file_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(DocumentRefusedError):
            records_from_file(tmp_path / "absent.atif.jsonl")

    def test_a_file_that_cannot_be_read_is_told_from_one_that_was_read_and_refused(
        self, tmp_path: Path
    ) -> None:
        """A failed read is a refusal that says the document was never seen."""
        import zstandard

        with pytest.raises(DocumentUnreadableError, match="FileNotFoundError"):
            read_document_bytes(tmp_path / "absent.atif.jsonl")
        directory = tmp_path / "a-directory.atif.jsonl"
        directory.mkdir()
        with pytest.raises(DocumentUnreadableError, match="IsADirectoryError"):
            read_document_bytes(directory)
        torn = tmp_path / "torn.atif.jsonl.zst"
        torn.write_bytes(zstandard.ZstdCompressor().compress(b"x" * 4096)[:-4])
        with pytest.raises(DocumentRefusedError) as refused:
            read_document_bytes(torn)
        assert not isinstance(refused.value, DocumentUnreadableError)

    def test_a_finding_reads_as_json(self) -> None:
        path = READER / "unknown-record-and-meta-field" / "input.atif.jsonl"
        (finding, *_rest) = validate_bytes(path.read_bytes())
        assert finding.as_dict()["rule_id"] == finding.rule_id
        assert set(finding.as_dict()) >= {"rule_id", "severity", "message"}
        (unreadable,) = validate_bytes(b"\x1f\x8b not gzip")
        assert unreadable.severity == SEVERITY_ERROR


def _sdk_records(document: Any) -> list[dict[str, Any]]:
    """The document's records as the SDK's own writer serializes them, parsed."""
    import atif

    return [json.loads(atif.dump_record(record)) for record in document.to_records()]


def _document_with_calls(*, typed: bool, agent: str = "some-harness") -> bytes:
    """A document of three shell calls, each with its producer's overlay or with none."""
    overlay: dict[str, Any] = (
        {"canonical": {"type": "shell_command", "shell_command": {"command": "theirs"}}}
        if typed
        else {}
    )
    records = [
        META_RECORD,
        trajectory_record("s", "root", agent=agent),
        step_record("s", "root", 1, "user", "go"),
        *(
            step_record(
                "s",
                "root",
                number,
                actions=[tool_action(f"call_{number}", arguments={"command": "ls"}, **overlay)],
            )
            for number in (2, 3, 4)
        ),
    ]
    return document_text(records).encode("utf-8")


class TestWhatStagingCosts:
    """Reading a stored document does no whole-document pass that changes nothing."""

    @pytest.mark.parametrize(
        "path",
        [*VALID_TRAJECTORIES, *READER_CASES, REFERENCE_TRAJECTORIES, REFERENCE_EVENTS],
        ids=lambda p: f"{p.parent.name}-{p.name}",
    )
    def test_the_records_are_the_ones_the_sdks_writer_serializes(self, path: Path) -> None:
        """Every upstream document: the objects built directly equal the SDK's bytes, parsed."""
        import atif

        from atif_duck.infrastructure import atif_documents

        loaded = atif.load_trajectories(
            io.BytesIO(read_document_bytes(path)), limits=atif_documents._limits()
        )
        document = atif_documents._normalized(loaded)
        direct = atif_documents._dump_records(document)
        assert direct == _sdk_records(document)
        assert direct == records_from_file(path).records
        # Not merely equal: the same JSON text, key for key and number for number.
        assert document_text(direct) == document_text(_sdk_records(document))

    @pytest.mark.parametrize("path", V1_CASES, ids=lambda p: p.parent.name)
    def test_an_upgraded_v1_trajectorys_records_are_too(
        self, path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from atif_duck.infrastructure import atif_documents

        direct = records_from_file(path).records
        monkeypatch.setattr(atif_documents, "_dump_records", _sdk_records)
        assert document_text(direct) == document_text(records_from_file(path).records)

    @given(
        value=st.recursive(
            st.none()
            | st.booleans()
            | st.integers(min_value=-(2**70), max_value=2**70)
            | st.floats(allow_nan=False, allow_infinity=False)
            | st.text(st.characters(exclude_categories=["Cs"]), max_size=8),
            lambda inner: (
                st.lists(inner, max_size=3)
                | st.dictionaries(
                    st.text(st.characters(exclude_categories=["Cs"]), max_size=4), inner, max_size=3
                )
            ),
            max_leaves=12,
        )
    )
    @hyp_settings(max_examples=150, deadline=None)
    def test_any_json_value_a_call_carries_is_the_same_either_way(self, value: Any) -> None:
        """Free-form arguments and extensions: integers of any size, floats, nesting, any text."""
        import atif

        from atif_duck.infrastructure import atif_documents

        records = [
            META_RECORD,
            trajectory_record("s", "root", extensions={"some.tool": {"value": value}}),
            step_record(
                "s",
                "root",
                1,
                actions=[tool_action("call_1", name="mystery", arguments={"value": value})],
            ),
        ]
        document = atif.load_trajectories(
            io.BytesIO(document_text(records).encode("utf-8")), limits=atif_documents._limits()
        )
        direct = atif_documents._dump_records(document)
        assert document_text(direct) == document_text(_sdk_records(document))

    def test_a_document_whose_calls_are_typed_is_not_copied(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No whole-document pass, and no copy of an action that needs nothing."""
        import atif

        def copied(*_args: object, **_kwargs: object) -> None:
            pytest.fail("a document was copied to type calls that are typed already")

        monkeypatch.setattr(atif, "normalize_document_actions", copied)
        monkeypatch.setattr(atif, "normalize_action", copied)
        loaded = records_from_bytes(_document_with_calls(typed=True))
        overlays = [
            action["canonical"]
            for record in loaded.records
            if record["type"] == "step"
            for action in record["step"].get("actions") or []
        ]
        # The producer's own overlays, as written: nothing replaced them.
        assert overlays == [{"type": "shell_command", "shell_command": {"command": "theirs"}}] * 3

    def test_a_document_whose_calls_are_untyped_is_typed_without_a_whole_copy(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Another producer's document still gets the overlays the rule tables know."""
        import atif

        def copied(*_args: object, **_kwargs: object) -> None:
            pytest.fail("the whole document was copied to type its calls")

        monkeypatch.setattr(atif, "normalize_document_actions", copied)
        loaded = records_from_bytes(_document_with_calls(typed=False))
        overlays = [
            action["canonical"]
            for record in loaded.records
            if record["type"] == "step"
            for action in record["step"].get("actions") or []
        ]
        assert [overlay["type"] for overlay in overlays] == ["shell_command"] * 3
        assert [overlay["shell_command"]["command"] for overlay in overlays] == ["ls"] * 3
        assert all(
            overlay["extensions"][EXTENSION_NAMESPACE]["normalizer"]["name"] for overlay in overlays
        )


class TestV1Files:
    @pytest.mark.parametrize("path", V1_CASES, ids=lambda p: p.parent.name)
    def test_an_upstream_v1_trajectory_is_upgraded(self, path: Path) -> None:
        loaded = records_from_file(path)
        assert loaded.source_format == FORMAT_V1
        assert loaded.source_schema_version == json.loads(path.read_text())["schema_version"]
        assert loaded.records[0]["meta"]["schema_version"] == "ATIF-v2.0"
        assert _errors(loaded.records) == []

    def test_an_embedded_subagent_becomes_a_child_trajectory(self) -> None:
        path = next(p for p in V1_CASES if p.parent.name == "embedded-subagent-v1.7")
        loaded = records_from_file(path)
        trajectories = [r for r in loaded.records if r["type"] == "trajectory"]
        assert len(trajectories) == 2
        child = next(r for r in trajectories if r["trajectory"].get("parent_trajectory_id"))
        assert child["trajectory"]["parent_reason"] == "subagent"
        assert child["trajectory"]["trajectory_depth"] == 1

    def test_a_trajectory_that_names_nothing_is_given_an_id(self) -> None:
        unnamed = {
            "schema_version": "ATIF-v1.8",
            "agent": {"name": "reference-agent", "version": "1.0.0"},
            "steps": [{"step_id": 1, "source": "user", "message": "Say hello."}],
        }
        with pytest.raises(DocumentRefusedError, match="upgrade"):
            records_from_v1(unnamed)
        named = records_from_v1(unnamed, fallback_trajectory_id="the-session")
        (trajectory,) = [r for r in named.records if r["type"] == "trajectory"]
        assert trajectory["trajectory_id"] == "the-session"
        data = json.dumps(unnamed).encode("utf-8")
        first, second = records_from_bytes(data), records_from_bytes(data)
        ids = [
            [r["trajectory_id"] for r in loaded.records if r["type"] == "trajectory"]
            for loaded in (first, second)
        ]
        assert ids[0] == ids[1]
        assert ids[0][0].startswith(UNNAMED_PREFIX)

    def test_a_fallback_never_renames_a_trajectory_that_names_itself(self) -> None:
        path = next(p for p in V1_CASES if p.parent.name == "minimal-v1.0")
        document = json.loads(path.read_text())
        loaded = records_from_v1(document, fallback_trajectory_id="unused")
        ids = {r["trajectory_id"] for r in loaded.records if r["type"] == "trajectory"}
        assert "unused" not in ids


# ---------------------------------------------------------------------------
# The v1 ingestion path
# ---------------------------------------------------------------------------

SESSION = "5e551000-0000-4000-8000-000000000001"


def _step(step_id: int, source: str, message: str, **extra: Any) -> dict[str, Any]:
    step: dict[str, Any] = {
        "step_id": step_id,
        "timestamp": f"2026-10-01T10:00:{step_id:02d}Z",
        "source": source,
        "message": message,
        "extra": {"source_uuids": [f"u-{step_id}"], **extra},
    }
    if source == "agent":
        step["model_name"] = "claude-test-1"
    return step


def _converter_trajectory() -> dict[str, Any]:
    """A session as the converter writes one: two subagents inlined, one spawned by the other."""
    spawn = _step(2, "agent", "", stop_reason="tool_use", is_sidechain=False)
    spawn["tool_calls"] = [
        {
            "tool_call_id": "toolu_spawn",
            "function_name": "Agent",
            "arguments": {"subagent_type": "explorer", "description": "look", "prompt": "Find it."},
        },
        {"tool_call_id": "toolu_ls", "function_name": "Bash", "arguments": {"command": "ls"}},
    ]
    spawn["observation"] = {
        "results": [
            {"source_call_id": "toolu_spawn", "content": "found", "extra": {"is_error": False}},
            {
                "source_call_id": "toolu_ls",
                "content": "boom",
                "extra": {"is_error": True, "exit_code": 2, "interrupted": False},
            },
        ]
    }
    outer_spawn = _step(4, "agent", "", is_sidechain=True, agent_id="outer")
    outer_spawn["tool_calls"] = [
        {
            "tool_call_id": "toolu_inner",
            "function_name": "Agent",
            "arguments": {"subagent_type": "reader", "prompt": "Read it."},
        }
    ]
    outer_spawn["observation"] = {"results": [{"source_call_id": "toolu_inner", "content": "read"}]}
    return {
        "schema_version": "ATIF-v1.7",
        "session_id": SESSION,
        "agent": {
            "name": "claude-code",
            "version": "2.1.0",
            "model_name": "claude-test-1",
            "extra": {"cwds": ["/work/api"], "git_branches": ["main"]},
        },
        "steps": [
            _step(1, "user", "Find the bug.", is_sidechain=False),
            spawn,
            _step(3, "user", "Find it.", is_sidechain=True, agent_id="outer"),
            outer_spawn,
            _step(5, "user", "Read it.", is_sidechain=True, agent_id="inner"),
            _step(6, "agent", "It is on line 3.", is_sidechain=True, agent_id="inner"),
            _step(7, "agent", "Found on line 3.", is_sidechain=True, agent_id="outer"),
            _step(8, "user", "Summary of the work so far.", is_compact_summary=True),
            _step(9, "agent", "Done.", stop_reason="end_turn", is_sidechain=False),
        ],
        "extra": {
            "subagents": [
                {
                    "agent_id": "outer",
                    "agent_type": "explorer",
                    "parent_tool_call_id": "toolu_spawn",
                    "link_source": "sidecar",
                    "spawn_depth": 1,
                },
                {
                    "agent_id": "inner",
                    "agent_type": "reader",
                    "parent_tool_call_id": "toolu_inner",
                    "link_source": "sidecar",
                    "spawn_depth": 2,
                    "parent_agent_id": "outer",
                },
                {"agent_id": "never-ran", "agent_type": "idle", "spawn_depth": 1},
            ]
        },
    }


@pytest.fixture(scope="module")
def upgraded() -> list[dict[str, Any]]:
    return records_from_v1(_converter_trajectory()).records


def _trajectories(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {r["trajectory_id"]: r["trajectory"] for r in records if r["type"] == "trajectory"}


def _steps(records: list[dict[str, Any]]) -> dict[int, tuple[str, dict[str, Any]]]:
    """``{the step's number in the flat list: (trajectory id, step)}``."""
    return {
        record["step"]["extensions"][EXTENSION_NAMESPACE][SESSION_STEP_ID_KEY]: (
            record["trajectory_id"],
            record["step"],
        )
        for record in records
        if record["type"] == "step"
    }


class TestV1IngestionPath:
    def test_each_subagent_is_a_child_trajectory_under_what_spawned_it(
        self, upgraded: list[dict[str, Any]]
    ) -> None:
        outer, inner = (subagent_trajectory_id(SESSION, name) for name in ("outer", "inner"))
        trajectories = _trajectories(upgraded)
        assert list(trajectories) == [SESSION, outer, inner]
        assert trajectories[SESSION]["trajectory_depth"] == 0
        assert (
            trajectories[outer]["parent_trajectory_id"],
            trajectories[outer]["parent_reason"],
            trajectories[outer]["parent_action_id"],
            trajectories[outer]["trajectory_depth"],
        ) == (SESSION, "subagent", "toolu_spawn", 1)
        # The subagent a subagent spawned hangs under it, linked to the call that spawned it.
        assert (
            trajectories[inner]["parent_trajectory_id"],
            trajectories[inner]["parent_action_id"],
            trajectories[inner]["trajectory_depth"],
        ) == (outer, "toolu_inner", 2)

    def test_every_step_keeps_its_number_and_lands_in_its_trajectory(
        self, upgraded: list[dict[str, Any]]
    ) -> None:
        outer, inner = (subagent_trajectory_id(SESSION, name) for name in ("outer", "inner"))
        steps = _steps(upgraded)
        assert sorted(steps) == list(range(1, 10))
        assert {number: trajectory for number, (trajectory, _) in steps.items()} == {
            1: SESSION,
            2: SESSION,
            3: outer,
            4: outer,
            5: inner,
            6: inner,
            7: outer,
            8: SESSION,
            9: SESSION,
        }
        # Inside its trajectory a step is renumbered from 1, as ATIF requires.
        assert [steps[n][1]["step_id"] for n in (3, 4, 7)] == [1, 2, 3]
        rows = build_rows([(upgraded, None)])
        assert [row["lake_step_id"] for row in rows.tables["steps"]] == list(range(1, 10))
        assert [row["lake_depth"] for row in rows.tables["steps"]] == [0, 0, 1, 1, 2, 2, 1, 0, 0]

    def test_the_converters_extras_reach_the_typed_fields(
        self, upgraded: list[dict[str, Any]]
    ) -> None:
        steps = _steps(upgraded)
        spawn = steps[2][1]
        assert spawn["stop_reason"] == "tools"
        assert spawn["event_ids"] == ["u-2"]
        actions = {action["action_id"]: action for action in spawn["actions"]}
        assert actions["toolu_spawn"]["errored"] is False
        assert actions["toolu_spawn"]["canonical"]["type"] == "subagent"
        assert actions["toolu_ls"]["errored"] is True
        assert actions["toolu_ls"]["canonical"]["shell_command"]["exit_code"] == 2
        assert steps[9][1]["stop_reason"] == "completed"
        assert steps[8][1]["compaction"] == {
            "boundary": "replace",
            "summary": "Summary of the work so far.",
        }
        root = _trajectories(upgraded)[SESSION]
        assert root["environments"] == [{"cwd": "/work/api", "vcs": {"branch": "main"}}]

    def test_nothing_the_converter_recorded_leaves_the_v1_extension(
        self, upgraded: list[dict[str, Any]]
    ) -> None:
        steps = _steps(upgraded)
        extra = steps[2][1]["extensions"][V1_NAMESPACE]["extra"]
        assert extra == {"source_uuids": ["u-2"], "stop_reason": "tool_use", "is_sidechain": False}
        assert INLINE_STEP_ID_KEY not in json.dumps(upgraded)
        observed = steps[2][1]["actions"][1]["extensions"][V1_NAMESPACE]["observation_extra"]
        assert observed == {"is_error": True, "exit_code": 2, "interrupted": False}
        root = _trajectories(upgraded)[SESSION]
        assert [s["agent_id"] for s in root["extensions"][V1_NAMESPACE]["extra"]["subagents"]] == [
            "outer",
            "inner",
            "never-ran",
        ]

    def test_the_result_is_a_document_the_validator_passes(
        self, upgraded: list[dict[str, Any]]
    ) -> None:
        assert _errors(upgraded) == []
        assert _kinds(upgraded) == {"meta": 1, "session": 1, "trajectory": 3, "step": 9}

    def test_a_document_with_no_convention_is_left_alone(self) -> None:
        records = read_records(REFERENCE_TRAJECTORIES)
        before = copy.deepcopy(records)
        assert promote_v1_extras(records) == before
        plain = json.loads(V1_CASES[0].read_text())
        assert embed_inlined_subagents(plain) == plain

    def test_the_input_is_never_changed(self) -> None:
        trajectory = _converter_trajectory()
        before = copy.deepcopy(trajectory)
        embed_inlined_subagents(trajectory)
        records_from_v1(trajectory)
        assert trajectory == before

    def test_a_steps_body_is_shared_with_the_input_not_copied(self) -> None:
        """Only the containers the pass writes to are its own: a session's bytes are held once."""
        trajectory = _converter_trajectory()
        prepared = embed_inlined_subagents(trajectory)
        spawn_in = trajectory["steps"][1]
        spawn_out = prepared["steps"][1]
        assert spawn_out is not spawn_in
        assert spawn_out["tool_calls"] is spawn_in["tool_calls"]
        assert spawn_out["message"] is spawn_in["message"]
        # The observation gained a reference, so it is a copy; the result it did not touch is not.
        assert spawn_out["observation"] is not spawn_in["observation"]
        assert spawn_out["observation"]["results"][1] is spawn_in["observation"]["results"][1]
        assert "subagent_trajectory_ref" not in spawn_in["observation"]["results"][0]
        # A document with nothing to embed shares every step.
        plain = {**trajectory, "extra": {}}
        assert embed_inlined_subagents(plain)["steps"] is plain["steps"]

    def test_an_unknown_stop_reason_stays_in_the_extension(self) -> None:
        trajectory = _converter_trajectory()
        trajectory["steps"][8]["extra"]["stop_reason"] = "something_new"
        last = _steps(records_from_v1(trajectory).records)[9][1]
        assert "stop_reason" not in last
        assert last["extensions"][V1_NAMESPACE]["extra"]["stop_reason"] == "something_new"
        assert "something_new" not in STOP_REASONS

    def test_a_step_whose_agent_no_declaration_names_stays_in_place(self) -> None:
        trajectory = _converter_trajectory()
        trajectory["steps"][2]["extra"]["agent_id"] = "undeclared"
        records = records_from_v1(trajectory).records
        assert _steps(records)[3][0] == SESSION


# ---------------------------------------------------------------------------
# One stored document per session
# ---------------------------------------------------------------------------


def _keys(rows: list[dict[str, Any]], column: str) -> dict[tuple[str, int], Any]:
    return {(row["trajectory_id"], row["step_id"]): row[column] for row in rows}


class TestSessionKeys:
    """An id ATIF v2 makes unique inside one trajectory is made a key across the session."""

    def test_an_action_id_two_trajectories_hold_is_qualified_by_its_trajectory(self) -> None:
        rows = build_rows(
            [
                (
                    [
                        META_RECORD,
                        trajectory_record("s", "root"),
                        step_record("s", "root", 1, actions=[tool_action("call_1")]),
                        step_record("s", "root", 2, actions=[tool_action("call_2")]),
                        trajectory_record(
                            "s",
                            "sub",
                            parent_trajectory_id="root",
                            parent_reason="subagent",
                            parent_action_id="call_1",
                        ),
                        step_record("s", "sub", 1, actions=[tool_action("call_1")]),
                    ],
                    None,
                )
            ]
        )
        assert _keys(rows.tables["actions"], "lake_action_key") == {
            ("root", 1): "root:call_1",
            ("root", 2): "call_2",
            ("sub", 1): "sub:call_1",
        }
        # The subagent names the call that spawned it by the same key.
        assert {
            row["trajectory_id"]: row["lake_parent_action_key"]
            for row in rows.tables["trajectories"]
        } == {"root": None, "sub": "root:call_1"}

    def test_a_step_is_keyed_by_its_first_event_id_where_the_session_holds_it_once(self) -> None:
        rows = build_rows(
            [
                (
                    [
                        META_RECORD,
                        trajectory_record("s", "root"),
                        step_record("s", "root", 1, "user", event_ids=["ev-1", "ev-1b"]),
                        step_record("s", "root", 2, event_ids=["ev-2"]),
                        step_record("s", "root", 3),
                        trajectory_record(
                            "s", "sub", parent_trajectory_id="root", parent_reason="subagent"
                        ),
                        step_record("s", "sub", 1, "user", event_ids=["ev-1"]),
                    ],
                    None,
                )
            ]
        )
        assert _keys(rows.tables["steps"], "lake_step_key") == {
            ("root", 1): "root:ev-1",
            ("root", 2): "ev-2",
            ("root", 3): "root:step-3",
            ("sub", 1): "sub:ev-1",
        }

    #: A converter-written step that states the record it is keyed by, and a
    #: fork's copy of it.
    _STATED: tuple[dict[str, Any], ...] = (
        META_RECORD,
        trajectory_record("s", "root"),
        step_record(
            "s",
            "root",
            1,
            event_ids=["ev-1", "ev-1b"],
            extensions={EXTENSION_NAMESPACE: {"primary_uuid": "ev-1b"}},
        ),
        step_record("s", "root", 2, event_ids=["ev-2"]),
        trajectory_record("s", "fork", parent_trajectory_id="root", parent_reason="fork"),
        step_record(
            "s",
            "fork",
            1,
            event_ids=["ev-1", "ev-1b"],
            extensions={EXTENSION_NAMESPACE: {"primary_uuid": "ev-1b"}},
            original_trajectory_id="root",
            original_trajectory_reason="fork",
        ),
    )

    def test_a_step_is_keyed_by_the_record_it_states(self) -> None:
        """The stated record is the key of the session's own step, never of a copy of it."""
        rows = build_rows([(self._STATED, None)])
        assert _keys(rows.tables["steps"], "lake_step_key") == {
            ("root", 1): "ev-1b",
            ("root", 2): "ev-2",
            ("fork", 1): "fork:ev-1",
        }

    def test_a_session_stored_from_a_document_keeps_its_scope_whatever_a_step_states(self) -> None:
        """Two stored documents may state one record id; each step key still starts with its session."""
        rows = build_rows([(self._STATED, None)], step_key_scope="stored-a")
        assert _keys(rows.tables["steps"], "lake_step_key") == {
            ("root", 1): "stored-a:ev-1",
            ("root", 2): "stored-a:ev-2",
            ("fork", 1): "stored-a:fork:ev-1",
        }

    def test_a_copied_step_never_takes_the_key_of_the_step_it_copies(self) -> None:
        copy_of = {"original_trajectory_id": "root", "original_trajectory_reason": "fork"}
        rows = build_rows(
            [
                (
                    [
                        META_RECORD,
                        trajectory_record("s", "root"),
                        step_record(
                            "s", "root", 1, event_ids=["ev-1"], actions=[tool_action("call_1")]
                        ),
                        trajectory_record(
                            "s", "fork", parent_trajectory_id="root", parent_reason="fork"
                        ),
                        step_record(
                            "s",
                            "fork",
                            1,
                            event_ids=["ev-1"],
                            actions=[tool_action("call_1")],
                            **copy_of,
                        ),
                    ],
                    None,
                )
            ]
        )
        assert _keys(rows.tables["steps"], "lake_step_key") == {
            ("root", 1): "ev-1",
            ("fork", 1): "fork:ev-1",
        }
        assert _keys(rows.tables["actions"], "lake_action_key") == {
            ("root", 1): "call_1",
            ("fork", 1): "fork:call_1",
        }

    def test_an_id_that_reads_as_a_qualified_key_is_qualified_too(self) -> None:
        """``b:call_1`` is one trajectory's raw id and the qualified key of another's ``call_1``."""
        rows = build_rows(
            [
                (
                    [
                        META_RECORD,
                        trajectory_record("s", "a"),
                        step_record(
                            "s",
                            "a",
                            1,
                            event_ids=["b:ev-1"],
                            actions=[tool_action("call_1"), tool_action("b:call_1")],
                        ),
                        step_record("s", "a", 2, event_ids=["ev-1"]),
                        trajectory_record(
                            "s", "b", parent_trajectory_id="a", parent_reason="subagent"
                        ),
                        step_record(
                            "s", "b", 1, event_ids=["ev-1"], actions=[tool_action("call_1")]
                        ),
                    ],
                    None,
                )
            ]
        )
        assert [row["lake_action_key"] for row in rows.tables["actions"]] == [
            "a:call_1",
            "a:b:call_1",
            "b:call_1",
        ]
        assert _keys(rows.tables["steps"], "lake_step_key") == {
            ("a", 1): "a:b:ev-1",
            ("a", 2): "a:ev-1",
            ("b", 1): "b:ev-1",
        }

    def test_a_colon_in_a_trajectory_id_is_escaped_in_a_qualified_key(self) -> None:
        """``a`` holding ``b:x`` and ``a:b`` holding ``x`` are two pairs, and two keys."""
        rows = build_rows(
            [
                (
                    [
                        META_RECORD,
                        trajectory_record("s", "a"),
                        step_record("s", "a", 1, actions=[tool_action("b:x"), tool_action("x")]),
                        trajectory_record(
                            "s", "a:b", parent_trajectory_id="a", parent_reason="subagent"
                        ),
                        step_record("s", "a:b", 1, actions=[tool_action("x"), tool_action("b:x")]),
                    ],
                    None,
                )
            ]
        )
        assert [row["lake_action_key"] for row in rows.tables["actions"]] == [
            "a:b:x",
            "a:x",
            "a%3Ab:x",
            "a%3Ab:b:x",
        ]

    @given(
        steps=st.lists(
            st.tuples(
                st.sampled_from(["a", "b", "a:b", "a%3Ab"]),
                st.sampled_from(["x", "b:x", "a:b:x", "a%3Ab:x", "step-1", "a:step-1"]),
                st.booleans(),
            ),
            max_size=12,
            unique_by=lambda step: step[:2],
        )
    )
    @hyp_settings(max_examples=200, deadline=None)
    def test_no_two_steps_or_actions_of_a_session_share_a_key(
        self, steps: list[tuple[str, str, bool]]
    ) -> None:
        """Whatever ids a producer writes, unique inside each trajectory as ATIF v2 asks."""
        records: list[dict[str, Any]] = [META_RECORD]
        numbers: dict[str, int] = {}
        for trajectory_id, local_id, copied in steps:
            if trajectory_id not in numbers:
                records.append(trajectory_record("s", trajectory_id))
            numbers[trajectory_id] = numbers.get(trajectory_id, 0) + 1
            copy_of = (
                {"original_trajectory_id": "elsewhere", "original_trajectory_reason": "fork"}
                if copied
                else {}
            )
            records.append(
                step_record(
                    "s",
                    trajectory_id,
                    numbers[trajectory_id],
                    event_ids=[local_id],
                    actions=[tool_action(local_id)],
                    **copy_of,
                )
            )
        rows = build_rows([(records, None)])
        for table, column in (("steps", "lake_step_key"), ("actions", "lake_action_key")):
            keys = [row[column] for row in rows.tables[table]]
            assert len(set(keys)) == len(steps), (table, keys)

    def test_a_step_key_scope_goes_in_front_of_every_step_key(self) -> None:
        """A session whose ids are its producer's is keyed apart from every other session."""
        records = [
            META_RECORD,
            trajectory_record("s", "root"),
            step_record("s", "root", 1, "user", event_ids=["ev-1"], actions=[tool_action("c")]),
            step_record("s", "root", 2),
            trajectory_record("s", "sub", parent_trajectory_id="root", parent_reason="subagent"),
            step_record("s", "sub", 1, "user", event_ids=["ev-1"]),
        ]
        rows = build_rows([(records, None)], step_key_scope="session-a")
        assert _keys(rows.tables["steps"], "lake_step_key") == {
            ("root", 1): "session-a:root:ev-1",
            ("root", 2): "session-a:root:step-2",
            ("sub", 1): "session-a:sub:ev-1",
        }
        # A call id is joined inside its session, so it stays as it is.
        assert [row["lake_action_key"] for row in rows.tables["actions"]] == ["c"]

    def test_a_trajectory_upgraded_from_v1_keeps_every_id_it_had(self) -> None:
        """A v1 session's uuids and call ids are session-wide already, and its readers return them."""
        document = _converter_trajectory()
        # The subagent reuses the id of the call that spawned it, and one step kept no uuid.
        document["steps"][3]["tool_calls"][0]["tool_call_id"] = "toolu_spawn"
        document["steps"][3]["observation"]["results"][0]["source_call_id"] = "toolu_spawn"
        document["extra"]["subagents"][1]["parent_tool_call_id"] = "toolu_spawn"
        del document["steps"][8]["extra"]["source_uuids"]
        rows = build_rows([(records_from_v1(document).records, None)], step_key_scope="scope")
        actions = rows.tables["actions"]
        assert [row["lake_action_key"] for row in actions] == [row["action_id"] for row in actions]
        assert sorted(row["action_id"] for row in actions).count("toolu_spawn") == 2
        assert [row["lake_step_key"] for row in rows.tables["steps"]] == [
            "u-1",
            "u-2",
            "u-3",
            "u-4",
            "u-5",
            "u-6",
            "u-7",
            "u-8",
            None,
        ]


class TestSubagentLineage:
    """Which steps are a subagent's is read from ``parent_reason``, never from depth."""

    @staticmethod
    def _subagents(records: list[dict[str, Any]]) -> dict[str, Any]:
        rows = build_rows([(records, None)])
        return {row["trajectory_id"]: row["lake_subagent_id"] for row in rows.tables["steps"]}

    @pytest.mark.parametrize("reason", ["continuation", "fork", "retry", "rewind"])
    def test_a_child_that_carries_on_its_parents_thread_is_no_subagent(self, reason: str) -> None:
        records = [
            META_RECORD,
            trajectory_record("s", "r1"),
            step_record("s", "r1", 1, "user"),
            trajectory_record(
                "s", "r2", parent_trajectory_id="r1", parent_reason=reason, trajectory_depth=1
            ),
            step_record("s", "r2", 1, "user"),
        ]
        assert self._subagents(records) == {"r1": None, "r2": None}

    def test_a_step_belongs_to_the_nearest_subagent_above_it(self) -> None:
        records = [
            META_RECORD,
            trajectory_record("s", "root"),
            step_record("s", "root", 1, "user"),
            trajectory_record("s", "sub", parent_trajectory_id="root", parent_reason="subagent"),
            step_record("s", "sub", 1),
            trajectory_record(
                "s", "sub-2", parent_trajectory_id="sub", parent_reason="continuation"
            ),
            step_record("s", "sub-2", 1),
            trajectory_record("s", "inner", parent_trajectory_id="sub-2", parent_reason="subagent"),
            step_record("s", "inner", 1),
        ]
        assert self._subagents(records) == {
            "root": None,
            "sub": "sub",
            "sub-2": "sub",
            "inner": "inner",
        }
        # How deep each trajectory sits in subagents, and which subagent spawned its own.
        rows = build_rows([(records, None)])
        assert {
            row["trajectory_id"]: (row["lake_spawn_depth"], row["lake_parent_subagent_id"])
            for row in rows.tables["trajectories"]
        } == {
            "root": (0, None),
            "sub": (1, None),
            "sub-2": (1, None),
            "inner": (2, "sub"),
        }

    def test_a_parent_cycle_ends(self) -> None:
        records = [
            META_RECORD,
            trajectory_record("s", "a", parent_trajectory_id="b", parent_reason="fork"),
            step_record("s", "a", 1),
            trajectory_record("s", "b", parent_trajectory_id="a", parent_reason="fork"),
            step_record("s", "b", 1),
        ]
        assert self._subagents(records) == {"a": None, "b": None}


class TestSessionDocuments:
    def test_a_directory_name_is_the_key_or_a_digest_of_it(self) -> None:
        assert directory_name(SESSION) == SESSION
        for key in ("run/1", "a b", "#x", "..", "x" * 300, ""):
            name = directory_name(key)
            assert name.startswith(DIGEST_PREFIX), key
            assert name == directory_name(key)
        assert directory_name("run/1") != directory_name("run/2")

    def test_a_key_too_long_to_leave_a_writer_room_is_stored_under_a_digest(self) -> None:
        """A name of 255 characters is a whole file name: nothing can be staged beside it."""
        assert directory_name("s" * KEY_NAME_MAX_CHARS) == "s" * KEY_NAME_MAX_CHARS
        for length in (KEY_NAME_MAX_CHARS + 1, 250, 255):
            name = directory_name("s" * length)
            assert name.startswith(DIGEST_PREFIX), length
            assert len(name) < KEY_NAME_MAX_CHARS

    def test_a_file_of_several_sessions_is_split_by_session(self) -> None:
        path = next(p for p in V1_CASES if p.parent.name == "subagent-multiple-embedded-v1.7")
        records = records_from_file(path).records
        parts = split_sessions(records)
        assert len(parts) == len({r["session_id"] for r in records if r["type"] == "session"}) == 3
        for key, document in parts.items():
            assert document[0]["type"] == "meta"
            assert "manifest" not in document[0]["meta"]
            assert {r.get("session_id", key) for r in document[1:]} == {key}
            assert _errors(document) == []

    def test_a_trajectory_with_no_session_is_keyed_by_its_root(self) -> None:
        path = next(p for p in VALID_TRAJECTORIES if p.parent.name == "standalone-single")
        records = read_records(path)
        (key,) = split_sessions(records)
        (trajectory_id,) = [r["trajectory_id"] for r in records if r["type"] == "trajectory"]
        assert key == trajectory_id
        child = {
            "type": "trajectory",
            "trajectory_id": "child",
            "trajectory": {"agent": {"name": "a"}, "parent_trajectory_id": trajectory_id},
        }
        assert session_keys([*records, child]) == {
            trajectory_id: trajectory_id,
            "child": trajectory_id,
        }

    def test_a_document_must_start_with_its_meta_record(self) -> None:
        with pytest.raises(SessionDocumentError):
            split_sessions([{"type": "step", "trajectory_id": "t", "step": {"step_id": 1}}])
        with pytest.raises(SessionDocumentError):
            split_sessions([])

    def test_the_stored_text_round_trips(self) -> None:
        (document,) = split_sessions(read_records(REFERENCE_TRAJECTORIES)).values()
        assert parse_document_text(document_text(document)) == document

    @given(text=st.text(st.characters(exclude_categories=["Cs"]), max_size=40))
    @hyp_settings(max_examples=200, deadline=None)
    def test_any_text_a_record_holds_round_trips(self, text: str) -> None:
        document = [META_RECORD, step_record("s", "root", 1, "user", text)]
        assert parse_document_text(document_text(document)) == document

    @pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\u0085", "\x0b", "\x0c", "\x1c"])
    def test_a_line_separator_inside_a_records_text_does_not_end_the_record(
        self, separator: str
    ) -> None:
        """The stored text holds the character as it is; only a line feed ends a record."""
        document = [META_RECORD, step_record("s", "root", 1, "user", f"one{separator}two")]
        assert parse_document_text(document_text(document)) == document

    def test_a_document_extension_goes_to_the_first_session(self) -> None:
        records = read_records(REFERENCE_TRAJECTORIES)
        loose = {"type": "extension", "extension": {"namespace": "com.example.loose", "data": {}}}
        (document,) = split_sessions([*records, loose]).values()
        assert document[-1] == loose

    @pytest.mark.parametrize(
        "path", [REFERENCE_TRAJECTORIES, *VALID_TRAJECTORIES], ids=lambda p: p.parent.name
    )
    def test_upserting_a_document_into_itself_changes_nothing(self, path: Path) -> None:
        for document in split_sessions(records_from_file(path).records).values():
            assert merge_session_document(None, document) == document
            assert merge_session_document(document, document) == document

    def test_a_newer_trajectory_replaces_the_older_one_and_its_steps(self) -> None:
        (stored,) = split_sessions(read_records(REFERENCE_TRAJECTORIES)).values()
        root = next(r["trajectory_id"] for r in stored if r["type"] == "trajectory")
        newer = [
            stored[0],
            *(r for r in stored if r["type"] == "trajectory" and r["trajectory_id"] == root),
            *[r for r in stored if r["type"] == "step" and r["trajectory_id"] == root][:1],
        ]
        merged = merge_session_document(stored, newer)
        kept = [r for r in merged if r["type"] == "step" and r["trajectory_id"] == root]
        others = [r for r in merged if r["type"] == "step" and r["trajectory_id"] != root]
        assert len(kept) == 1
        assert others == [r for r in stored if r["type"] == "step" and r["trajectory_id"] != root]
        # The session record and the extension record the newer copy lacked are kept.
        assert _kinds(merged)["session"] == 1
        assert _kinds(merged).get("extension") == _kinds(stored).get("extension")

    @hyp_settings(max_examples=50, deadline=None)
    @given(order=st.permutations(range(3)), repeats=st.lists(st.integers(0, 2), max_size=4))
    def test_the_order_and_repetition_of_ingests_do_not_change_what_is_held(
        self, order: list[int], repeats: list[int]
    ) -> None:
        """Three files of one session, in any order and any of them again: the same trajectories."""
        (whole,) = split_sessions(read_records(REFERENCE_TRAJECTORIES)).values()
        ids = [r["trajectory_id"] for r in whole if r["type"] == "trajectory"]
        head = [r for r in whole if r["type"] in {"meta", "session"}]
        files = [
            [*head, *(r for r in whole if r.get("trajectory_id") == trajectory_id)]
            for trajectory_id in ids
        ]
        files.append([*head, *(r for r in whole if r["type"] == "extension")])
        stored: list[dict[str, Any]] | None = None
        for index in [*order, *repeats]:
            stored = merge_session_document(stored, files[index])
        assert stored is not None
        assert sorted(document_text([r]) for r in stored) == sorted(
            document_text([r]) for r in whole
        )

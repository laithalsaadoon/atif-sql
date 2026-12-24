# SPDX-License-Identifier: Apache-2.0

"""The conformance inventory, its diff against the allowlist, and the scanner that feeds it.

Records here are synthetic and small on purpose: the inventory reads names,
never values, so a record needs only the keys that carry a name.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from conformance_helpers import codex_fixture_records, write_codex_rollout

from atif_conformance.allowlist import (
    MISSING_KIND,
    MISSING_TYPE,
    NOT_A_BLOCK,
    NOT_AN_OBJECT,
    NOT_BLOCKS,
    ConformanceDiff,
    Disposition,
    HarnessShapes,
    Inventory,
    diff_inventory,
    is_newer_version,
    load_known_shapes,
    version_key,
)
from atif_conformance.scan import DiscoveryErrors, discover_transcripts, scan_transcripts
from atif_converter.domain.agents import AgentSource

_CLAUDE = load_known_shapes().for_agent(AgentSource.CLAUDE_CODE)
_CODEX = load_known_shapes().for_agent(AgentSource.CODEX)


def _claude_diff(*records: dict[str, Any], source: str = "a.jsonl") -> ConformanceDiff:
    inventory = Inventory(agent=AgentSource.CLAUDE_CODE, nested=_CLAUDE.nested_paths())
    for record in records:
        inventory.observe(record, source)
    return diff_inventory(inventory, _CLAUDE)


def _codex_diff(*records: dict[str, Any], source: str = "rollout-a.jsonl") -> ConformanceDiff:
    inventory = Inventory(agent=AgentSource.CODEX, nested=_CODEX.nested_paths())
    for record in records:
        inventory.observe(record, source)
    return diff_inventory(inventory, _CODEX)


def _names(entries: Any) -> list[tuple[str, str]]:
    return [(entry.section, entry.name) for entry in entries]


class TestVersions:
    @pytest.mark.parametrize(
        ("text", "key"),
        [("2.1.337", (2, 1, 337)), ("0.175.0", (0, 175, 0)), ("2.1.341-beta.1", (2, 1, 341))],
    )
    def test_version_key_reads_the_leading_three_numbers(
        self, text: str, key: tuple[int, int, int]
    ) -> None:
        assert version_key(text) == key

    def test_a_version_with_no_number_has_no_key(self) -> None:
        assert version_key("nightly") is None

    @pytest.mark.parametrize(
        ("version", "newer"),
        [
            ("2.1.338", True),
            ("2.2.0", True),
            ("2.1.337", False),
            ("2.1.99", False),
            ("nightly", True),
        ],
    )
    def test_newer_compares_numbers_and_counts_an_unreadable_version_as_new(
        self, version: str, newer: bool
    ) -> None:
        assert is_newer_version(version, "2.1.337") is newer


class TestAllowlistLookup:
    def test_an_exact_name_wins_over_a_prefix(self) -> None:
        shapes = HarnessShapes(
            verified_through="1.0.0",
            names={"kinds": {"hook_*": Disposition.CAPTURED, "hook_quiet": Disposition.DROPPED}},
            keys={},
        )
        assert shapes.disposition("kinds", "hook_quiet") is Disposition.DROPPED
        assert shapes.disposition("kinds", "hook_loud") is Disposition.CAPTURED
        assert shapes.disposition("kinds", "other_kind") is None
        assert shapes.disposition("no_such_section", "hook_loud") is None


class TestClaudeCodeInventory:
    def test_known_records_produce_an_empty_diff(self) -> None:
        diff = _claude_diff(
            {"type": "user", "uuid": "u-1", "version": "2.1.337", "message": {"content": "hi"}},
            {
                "type": "assistant",
                "uuid": "a-1",
                "message": {
                    "content": [{"type": "text"}, {"type": "tool_use"}, {"type": "thinking"}],
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                },
            },
            {
                "type": "user",
                "uuid": "u-2",
                "message": {
                    "content": [{"type": "tool_result", "content": [{"type": "text"}]}],
                },
            },
            {"type": "system", "subtype": "api_error", "uuid": "s-1"},
            {"type": "attachment", "attachment": {"type": "hook_success"}, "uuid": "t-1"},
            {"type": "api-request", "id": "r-1"},
        )
        assert diff == ConformanceDiff()
        assert not diff.has_new_shapes

    def test_a_new_record_type_is_reported_with_its_count_and_first_source(self) -> None:
        inventory = Inventory(agent=AgentSource.CLAUDE_CODE)
        inventory.observe({"type": "holo-frame"}, "first.jsonl")
        inventory.observe({"type": "holo-frame"}, "second.jsonl")
        diff = diff_inventory(inventory, _CLAUDE)
        assert [entry.to_json() for entry in diff.new_types] == [
            {"section": "record_types", "name": "holo-frame", "count": 2, "example": "first.jsonl"}
        ]
        assert diff.has_new_shapes

    def test_a_record_with_no_type_is_a_new_type(self) -> None:
        diff = _claude_diff({"uuid": "x-1"}, {"type": 7})
        assert _names(diff.new_types) == [("record_types", MISSING_TYPE)]
        assert diff.new_types[0].count == 2

    def test_new_subtypes_come_from_system_and_attachment_records(self) -> None:
        diff = _claude_diff(
            {"type": "system", "subtype": "tide_change"},
            {"type": "attachment", "attachment": {"type": "tide_table"}},
        )
        assert _names(diff.new_subtypes) == [
            ("attachment_types", "tide_table"),
            ("system_subtypes", "tide_change"),
        ]
        assert not diff.new_types

    @pytest.mark.parametrize(
        "origin",
        [
            {"kind": "human"},
            {"kind": "task-notification", "producer": "p", "runId": "r"},
            {"kind": "coordinator"},
            {"kind": "peer", "from": "f", "name": "n"},
            "human",
            None,
        ],
    )
    def test_a_listed_origin_kind_is_not_new(self, origin: Any) -> None:
        diff = _claude_diff({"type": "user", "origin": origin, "message": {"content": "hi"}})
        assert diff == ConformanceDiff()

    def test_a_new_origin_kind_is_a_new_subtype(self) -> None:
        diff = _claude_diff(
            {"type": "user", "origin": {"kind": "tide-gauge"}, "message": {"content": "hi"}},
            {"type": "user", "origin": "tide-gauge"},
            {"type": "user", "message": {"content": "hi"}},
        )
        assert _names(diff.new_subtypes) == [("origin_kinds", "tide-gauge")]
        assert diff.new_subtypes[0].count == 2
        assert not diff.new_types

    @pytest.mark.parametrize("origin", [{"type": "human"}, {"kind": ""}, {"kind": 7}, {}, 7, []])
    def test_an_origin_that_names_no_kind_is_counted_as_one(self, origin: Any) -> None:
        """The conversion reads ``origin.kind``; a release that moves it leaves this behind."""
        diff = _claude_diff({"type": "user", "origin": origin, "message": {"content": "hi"}})
        assert _names(diff.new_subtypes) == [("origin_kinds", MISSING_KIND)]

    def test_only_a_user_records_origin_is_read(self) -> None:
        diff = _claude_diff({"type": "queue-operation", "origin": {"kind": "tide-gauge"}})
        assert not diff.new_subtypes

    def test_an_unlisted_hook_attachment_is_covered_by_the_prefix_entry(self) -> None:
        diff = _claude_diff({"type": "attachment", "attachment": {"type": "hook_never_listed"}})
        assert not diff.has_new_shapes

    def test_new_content_block_types_are_new_types(self) -> None:
        diff = _claude_diff(
            {"type": "assistant", "message": {"content": [{"type": "hologram"}]}},
            {
                "type": "user",
                "message": {
                    "content": [{"type": "tool_result", "content": [{"type": "scent"}]}],
                },
            },
        )
        assert _names(diff.new_types) == [
            ("content_block_types", "hologram"),
            ("tool_result_block_types", "scent"),
        ]

    def test_new_keys_are_warnings_and_name_their_record_type(self) -> None:
        diff = _claude_diff(
            {"type": "user", "uuid": "u-1", "tideLevel": 3},
            {"type": "assistant", "message": {"usage": {"input_tokens": 1, "moon_tokens": 2}}},
        )
        assert [entry.to_json() for entry in diff.new_keys] == [
            {
                "section": "top_level_keys",
                "scope": "user",
                "name": "tideLevel",
                "example": "a.jsonl",
            },
            {"section": "usage_keys", "scope": None, "name": "moon_tokens", "example": "a.jsonl"},
        ]
        assert not diff.has_new_shapes

    def test_keys_of_a_type_with_no_key_list_are_not_compared(self) -> None:
        assert "summary" not in _CLAUDE.keys["top_level_keys"]
        diff = _claude_diff({"type": "summary", "anyKeyAtAll": 1})
        assert diff == ConformanceDiff()

    def test_keys_of_a_new_type_are_reported_once_as_the_type(self) -> None:
        diff = _claude_diff({"type": "holo-frame", "frame": 1})
        assert _names(diff.new_types) == [("record_types", "holo-frame")]
        assert not diff.new_keys

    def test_cli_versions_past_verified_through_are_listed_oldest_first(self) -> None:
        inventory = Inventory(agent=AgentSource.CLAUDE_CODE)
        inventory.observe({"type": "user", "version": "2.1.400"}, "b.jsonl")
        inventory.observe({"type": "user", "version": "2.1.400"}, "b.jsonl")
        inventory.observe({"type": "user", "version": "2.1.400"}, "c.jsonl")
        inventory.observe({"type": "user", "version": "2.1.359"}, "c.jsonl")
        inventory.observe({"type": "user", "version": _CLAUDE.verified_through}, "d.jsonl")
        diff = diff_inventory(inventory, _CLAUDE)
        assert [entry.to_json() for entry in diff.new_cli_versions] == [
            {"version": "2.1.359", "files": 1, "example": "c.jsonl"},
            {"version": "2.1.400", "files": 2, "example": "b.jsonl"},
        ]
        assert diff.new_cli_versions[1].sources == ("b.jsonl", "c.jsonl")
        assert not diff.has_new_shapes

    def test_the_inventory_keeps_names_and_never_values(self) -> None:
        inventory = Inventory(agent=AgentSource.CLAUDE_CODE)
        inventory.observe(
            {"type": "user", "message": {"content": [{"type": "text", "text": "a private line"}]}},
            "a.jsonl",
        )
        held = json.dumps(
            {
                "names": {
                    section: {name: sighting.count for name, sighting in sightings.items()}
                    for section, sightings in inventory.names.items()
                },
                "keys": inventory.keys,
                "versions": inventory.version_sources,
            }
        )
        assert "a private line" not in held


class TestCodexInventory:
    def test_the_fixture_rollout_produces_an_empty_diff(self) -> None:
        diff = _codex_diff(*codex_fixture_records())
        assert not diff.has_new_shapes
        assert not diff.new_cli_versions

    def test_new_names_at_every_level(self) -> None:
        diff = _codex_diff(
            {"type": "tide_record", "payload": {}},
            {"type": "response_item", "payload": {"type": "tide_call"}},
            {"type": "event_msg", "payload": {"type": "tide_turned"}},
            {
                "type": "event_msg",
                "payload": {"type": "item_completed", "item": {"type": "TideGauge"}},
            },
            {
                "type": "response_item",
                "payload": {"type": "message", "content": [{"type": "input_scent"}]},
            },
        )
        assert _names(diff.new_types) == [
            ("content_block_types", "input_scent"),
            ("record_types", "tide_record"),
        ]
        assert _names(diff.new_subtypes) == [
            ("event_msg_types", "tide_turned"),
            ("item_types", "TideGauge"),
            ("response_item_types", "tide_call"),
        ]

    def test_new_payload_keys_are_warnings_scoped_to_the_payload_type(self) -> None:
        diff = _codex_diff(
            {"type": "session_meta", "payload": {"id": "s", "cli_version": "0.175.0", "tide": 1}},
            {
                "type": "response_item",
                "payload": {"type": "function_call", "name": "exec", "moon_phase": "full"},
            },
            {"type": "turn_context", "payload": {"model": "m"}, "ordinal": 1, "tide_mark": 2},
        )
        assert [(entry.section, entry.scope, entry.name) for entry in diff.new_keys] == [
            ("payload_keys", "response_item/function_call", "moon_phase"),
            ("payload_keys", "session_meta", "tide"),
            ("top_level_keys", "turn_context", "tide_mark"),
        ]
        assert not diff.has_new_shapes

    def test_the_cli_version_comes_from_session_meta(self) -> None:
        # A version no release reaches, so a pin move never turns it into a verified one.
        diff = _codex_diff({"type": "session_meta", "payload": {"cli_version": "999.0.0"}})
        assert [entry.version for entry in diff.new_cli_versions] == ["999.0.0"]
        verified = {"type": "session_meta", "payload": {"cli_version": _CODEX.verified_through}}
        assert not _codex_diff(verified).new_cli_versions


def _write(path: Path, *lines: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{line}\n" for line in lines))
    return path


class TestScanner:
    def test_claude_code_discovery_takes_every_jsonl_at_any_depth(self, tmp_path: Path) -> None:
        root = tmp_path / "projects"
        main = _write(root / "-proj" / "s1.jsonl", "{}")
        side = _write(root / "-proj" / "s1" / "subagents" / "agent-a.jsonl", "{}")
        journal = _write(
            root / "-proj" / "s1" / "subagents" / "workflows" / "wf_1" / "j.jsonl", "{}"
        )
        _write(root / "-proj" / "s1" / "subagents" / "agent-a.meta.json", "{}")
        found = discover_transcripts(root, AgentSource.CLAUDE_CODE)
        assert [transcript.path for transcript in found] == sorted([main, side, journal])

    def test_codex_discovery_takes_rollouts_only(self, tmp_path: Path) -> None:
        root = tmp_path / "sessions"
        rollout = write_codex_rollout(root)
        _write(rollout.parent / "notes.jsonl", "{}")
        found = discover_transcripts(root, AgentSource.CODEX)
        assert [transcript.path for transcript in found] == [rollout]

    def test_modified_since_leaves_out_older_files(self, tmp_path: Path) -> None:
        root = tmp_path / "projects"
        old = _write(root / "-proj" / "old.jsonl", "{}")
        new = _write(root / "-proj" / "new.jsonl", "{}")
        os.utime(old, (1_000_000, 1_000_000))
        os.utime(new, (2_000_000, 2_000_000))
        found = discover_transcripts(root, AgentSource.CLAUDE_CODE, modified_since=1_500_000)
        assert [transcript.path for transcript in found] == [new]

    def test_scan_reads_records_and_counts_what_it_could_not_parse(self, tmp_path: Path) -> None:
        root = tmp_path / "projects"
        session = _write(
            root / "-proj" / "s1.jsonl",
            json.dumps({"type": "user", "version": "2.1.359"}),
            "",
            "[1, 2]",
            '{"type": "holo-fra',
            json.dumps({"type": "holo-frame"}),
        )
        files = discover_transcripts(root, AgentSource.CLAUDE_CODE)
        inventory, stats = scan_transcripts(files, AgentSource.CLAUDE_CODE)
        assert inventory.records == 2
        assert stats.files == 1
        assert stats.bytes == session.stat().st_size
        assert stats.unparsed_lines == 2
        # Both ended in a newline: they were written in full, and neither is a session's
        # half-written last line.
        assert (stats.partial_last_lines, stats.unparsed_whole_lines) == (0, 2)
        assert stats.unparsed_files == [str(session)]
        assert stats.unreadable_files == 0
        diff = diff_inventory(inventory, _CLAUDE)
        assert _names(diff.new_types) == [("record_types", "holo-frame")]
        assert diff.new_types[0].example == str(session)
        assert [entry.version for entry in diff.new_cli_versions] == ["2.1.359"]

    def test_a_file_that_vanished_is_counted_apart_and_the_scan_goes_on(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "projects"
        gone = _write(root / "-proj" / "gone.jsonl", "{}")
        kept = _write(root / "-proj" / "kept.jsonl", json.dumps({"type": "user"}))
        files = discover_transcripts(root, AgentSource.CLAUDE_CODE)
        gone.unlink()
        inventory, stats = scan_transcripts(files, AgentSource.CLAUDE_CODE)
        assert stats.vanished_files == 1
        assert stats.unreadable_files == 0
        assert stats.files == 1
        assert inventory.records == 1
        assert kept.exists()

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file whatever its mode")
    def test_a_file_that_cannot_be_opened_is_counted_as_unreadable(self, tmp_path: Path) -> None:
        root = tmp_path / "projects"
        locked = _write(root / "-proj" / "locked.jsonl", json.dumps({"type": "holo-frame"}))
        _write(root / "-proj" / "kept.jsonl", json.dumps({"type": "user"}))
        errors = DiscoveryErrors()
        files = discover_transcripts(root, AgentSource.CLAUDE_CODE, errors=errors)
        locked.chmod(0o000)
        try:
            inventory, stats = scan_transcripts(files, AgentSource.CLAUDE_CODE)
        finally:
            locked.chmod(0o600)
        assert (errors.directories, errors.files) == (0, 0)
        assert stats.unreadable_files == 1
        assert stats.vanished_files == 0
        assert stats.files == 1
        assert inventory.records == 1

    @pytest.mark.skipif(os.geteuid() == 0, reason="root lists a directory whatever its mode")
    def test_a_directory_that_cannot_be_listed_or_searched_is_counted(self, tmp_path: Path) -> None:
        root = tmp_path / "projects"
        unlisted = _write(root / "-closed" / "a.jsonl", "{}").parent
        unsearchable = _write(root / "-listed" / "b.jsonl", "{}").parent
        _write(root / "-open" / "c.jsonl", "{}")
        errors = DiscoveryErrors()
        unlisted.chmod(0o000)
        unsearchable.chmod(0o400)
        try:
            found = discover_transcripts(root, AgentSource.CLAUDE_CODE, errors=errors)
            assert len(discover_transcripts(root, AgentSource.CLAUDE_CODE)) == 1
        finally:
            unlisted.chmod(0o700)
            unsearchable.chmod(0o700)
        assert [transcript.path.name for transcript in found] == ["c.jsonl"]
        # One directory would not list; in the other the name shows and the stat is refused.
        assert (errors.directories, errors.files) == (1, 1)

    def test_scanning_changes_nothing_on_disk(self, tmp_path: Path) -> None:
        root = tmp_path / "sessions"
        rollout = write_codex_rollout(root)
        before = (rollout.read_bytes(), rollout.stat().st_mtime_ns, sorted(root.rglob("*")))
        files = discover_transcripts(root, AgentSource.CODEX)
        inventory, _stats = scan_transcripts(files, AgentSource.CODEX)
        assert inventory.records == len(codex_fixture_records())
        assert (rollout.read_bytes(), rollout.stat().st_mtime_ns, sorted(root.rglob("*"))) == before


def _keys(diff: ConformanceDiff) -> list[tuple[str, str | None, str]]:
    return [(entry.section, entry.scope, entry.name) for entry in diff.new_keys]


class TestBelowTheFirstLevel:
    """A member renamed inside a record leaves every type and top-level key as it was."""

    def test_the_paths_come_from_the_allowlists_nested_scopes(self) -> None:
        assert _CLAUDE.nested_paths() == {"assistant": (("message",),), "user": (("message",),)}
        codex = _CODEX.nested_paths()
        assert set(codex["event_msg/token_count"]) == {
            ("info",),
            ("info", "last_token_usage"),
            ("info", "total_token_usage"),
        }
        assert codex["response_item/reasoning"] == (("summary[]",),)
        assert codex["line"] == (("images[]",),)

    def test_a_codex_line_that_lists_stored_images_is_known_on_three_record_types(self) -> None:
        image = {"pointer": "/payload/a", "digest": "0" * 64, "prefix": "", "dimensions": [1, 1]}
        diff = _codex_diff(
            {"type": "response_item", "payload": {"type": "message"}, "images": [image]},
            {"type": "event_msg", "payload": {"type": "item_completed"}, "images": [image]},
            {"type": "compacted", "payload": {"message": "made up"}, "images": [image]},
        )
        assert _keys(diff) == []

    def test_the_list_on_another_record_type_is_a_new_key(self) -> None:
        diff = _codex_diff({"type": "turn_context", "payload": {}, "images": []})
        assert _keys(diff) == [("top_level_keys", "turn_context", "images")]

    def test_a_renamed_member_of_a_stored_image_names_the_line_scope(self) -> None:
        diff = _codex_diff(
            {
                "type": "response_item",
                "payload": {"type": "message"},
                "images": [{"pointer": "/payload/a", "hash": "0" * 64, "prefix": ""}],
            }
        )
        assert _keys(diff) == [("nested_keys", "line.images[]", "hash")]

    @pytest.mark.parametrize("images", ["made up", 3, ["made up"], [7]])
    def test_a_stored_image_list_of_another_kind_is_reported(self, images: object) -> None:
        diff = _codex_diff(
            {"type": "response_item", "payload": {"type": "message"}, "images": images}
        )
        found = _keys(diff)
        assert found, "a value of another kind than the conversion counts is never silent"
        assert {(section, scope) for section, scope, _key in found} == {
            ("nested_keys", "line.images[]")
        }

    def test_a_new_key_of_a_claude_code_message_names_the_message(self) -> None:
        diff = _claude_diff(
            {"type": "assistant", "message": {"role": "assistant", "model_id": "m", "content": []}}
        )
        assert _keys(diff) == [("nested_keys", "assistant.message", "model_id")]

    def test_without_the_paths_only_the_first_level_is_read(self) -> None:
        inventory = Inventory(agent=AgentSource.CLAUDE_CODE)
        inventory.observe({"type": "assistant", "message": {"model_id": "m"}}, "a.jsonl")
        assert diff_inventory(inventory, _CLAUDE).new_keys == ()

    def test_a_new_key_of_a_content_block_names_the_block_type(self) -> None:
        diff = _claude_diff(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "text", "value": "renamed"},
                        {"type": "tool_use", "id": "t", "name": "Read", "arguments": {}},
                    ]
                },
            },
            {
                "type": "user",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "t",
                            "body": "renamed",
                            "content": [{"type": "text", "value": "renamed"}],
                        }
                    ]
                },
            },
        )
        assert _keys(diff) == [
            ("content_block_keys", "text", "value"),
            ("content_block_keys", "tool_result", "body"),
            ("content_block_keys", "tool_result/text", "value"),
            ("content_block_keys", "tool_use", "arguments"),
        ]

    def test_a_block_type_with_no_key_list_is_not_compared(self) -> None:
        assert "redacted_thinking" not in _CLAUDE.keys["content_block_keys"]
        diff = _claude_diff(
            {"type": "assistant", "message": {"content": [{"type": "redacted_thinking", "x": 1}]}}
        )
        assert diff == ConformanceDiff()

    def test_a_content_that_is_not_text_or_a_list_is_a_finding_of_its_own(self) -> None:
        diff = _claude_diff(
            {"type": "assistant", "message": {"content": {"blocks": []}}},
            {"type": "user", "message": {"content": "plain text is a content"}},
            {"type": "user", "message": {"content": None}},
        )
        assert _names(diff.new_types) == [("content_block_types", NOT_BLOCKS)]
        assert diff.new_types[0].count == 1

    def test_a_list_member_that_is_no_block_is_counted(self) -> None:
        diff = _claude_diff(
            {"type": "assistant", "message": {"content": ["loose text", {"text": "no type"}]}}
        )
        assert sorted(_names(diff.new_types)) == sorted(
            [("content_block_types", NOT_A_BLOCK), ("content_block_types", MISSING_TYPE)]
        )

    def test_a_path_that_leads_to_another_kind_of_value_is_a_key_of_its_scope(self) -> None:
        diff = _claude_diff({"type": "assistant", "message": "flattened"})
        assert _keys(diff) == [("nested_keys", "assistant.message", NOT_AN_OBJECT)]
        # A member that is absent or null is no object to read, and no finding.
        assert _claude_diff({"type": "assistant"}, {"type": "user", "message": None}).new_keys == ()

    def test_new_keys_at_each_depth_of_a_codex_token_count(self) -> None:
        usage = {"input_tokens": 1, "output_tokens": 1}
        diff = _codex_diff(
            {
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": usage,
                        "last_token_usage": {**usage, "thought_tokens": 3},
                        "window": 1,
                    },
                },
            },
            {"type": "event_msg", "payload": {"type": "token_count", "info": None}},
        )
        assert _keys(diff) == [
            ("nested_keys", "event_msg/token_count.info", "window"),
            ("nested_keys", "event_msg/token_count.info.last_token_usage", "thought_tokens"),
        ]

    def test_a_list_path_reads_every_object_of_the_list(self) -> None:
        diff = _codex_diff(
            {
                "type": "response_item",
                "payload": {
                    "type": "reasoning",
                    "summary": [
                        {"type": "summary_text", "text": "kept"},
                        {"type": "summary_text", "body": "renamed"},
                    ],
                },
            }
        )
        assert _keys(diff) == [("nested_keys", "response_item/reasoning.summary[]", "body")]

    def test_a_new_key_of_a_codex_message_block(self) -> None:
        diff = _codex_diff(
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "value": "renamed"}],
                },
            }
        )
        assert ("content_block_keys", "output_text", "value") in _keys(diff)

    def test_the_keys_of_a_sidecar_are_compared(self) -> None:
        inventory = Inventory(agent=AgentSource.CLAUDE_CODE)
        inventory.observe_sidecar({"agentType": "general-purpose", "kind": "new"}, "a.meta.json")
        diff = diff_inventory(inventory, _CLAUDE)
        assert [entry.to_json() for entry in diff.new_keys] == [
            {
                "section": "sidecar_keys",
                "scope": "agent_meta",
                "name": "kind",
                "example": "a.meta.json",
            }
        ]

    def test_no_value_from_below_the_first_level_is_kept(self) -> None:
        inventory = Inventory(agent=AgentSource.CLAUDE_CODE, nested=_CLAUDE.nested_paths())
        inventory.observe(
            {
                "type": "assistant",
                "message": {
                    "model": "a private model",
                    "content": [{"type": "text", "text": "a private line"}],
                },
            },
            "a.jsonl",
        )
        inventory.observe_sidecar({"description": "a private task"}, "a.meta.json")
        held = json.dumps({"keys": inventory.keys, "names": sorted(inventory.names)})
        assert "private" not in held


class TestScannerSidecarsAndPartialLines:
    def test_the_sidecar_of_a_subagent_transcript_is_read_with_it(self, tmp_path: Path) -> None:
        root = tmp_path / "projects"
        side = root / "-proj" / "s1" / "subagents"
        _write(side / "agent-a1.jsonl", json.dumps({"type": "user"}))
        (side / "agent-a1.meta.json").write_text(json.dumps({"agentType": "x", "odd": 1}))
        _write(side / "agent-a2.jsonl", json.dumps({"type": "user"}))
        files = discover_transcripts(root, AgentSource.CLAUDE_CODE)
        inventory, stats = scan_transcripts(files, AgentSource.CLAUDE_CODE)
        # A subagent without a sidecar is a subagent without one, not a file that went missing.
        assert (stats.files, stats.sidecars, stats.unparsed_sidecars) == (2, 1, 0)
        assert set(inventory.keys["sidecar_keys"]["agent_meta"]) == {"agentType", "odd"}

    @pytest.mark.parametrize("text", ["{", "[1]", ""])
    def test_a_sidecar_that_is_not_an_object_is_counted(self, tmp_path: Path, text: str) -> None:
        root = tmp_path / "projects"
        side = root / "-proj" / "s1" / "subagents"
        _write(side / "agent-a1.jsonl", json.dumps({"type": "user"}))
        (side / "agent-a1.meta.json").write_text(text)
        files = discover_transcripts(root, AgentSource.CLAUDE_CODE)
        _inventory, stats = scan_transcripts(files, AgentSource.CLAUDE_CODE)
        assert (stats.sidecars, stats.unparsed_sidecars) == (0, 1)
        assert stats.unparsed_files == [str(side / "agent-a1.meta.json")]

    def test_a_codex_rollout_has_no_sidecar(self, tmp_path: Path) -> None:
        rollout = write_codex_rollout(tmp_path / "sessions")
        rollout.with_name("agent-x.meta.json").write_text("{")
        files = discover_transcripts(tmp_path / "sessions", AgentSource.CODEX)
        _inventory, stats = scan_transcripts(files, AgentSource.CODEX)
        assert (stats.sidecars, stats.unparsed_sidecars) == (0, 0)

    def test_a_last_line_without_its_newline_is_counted_as_partial(self, tmp_path: Path) -> None:
        root = tmp_path / "projects"
        session = root / "-proj" / "s1.jsonl"
        session.parent.mkdir(parents=True)
        session.write_text(json.dumps({"type": "user"}) + "\n" + '{"type": "assis')
        files = discover_transcripts(root, AgentSource.CLAUDE_CODE)
        inventory, stats = scan_transcripts(files, AgentSource.CLAUDE_CODE)
        assert inventory.records == 1
        assert (stats.unparsed_lines, stats.partial_last_lines) == (1, 1)
        assert stats.unparsed_whole_lines == 0

    def test_the_scan_follows_the_paths_it_is_given(self, tmp_path: Path) -> None:
        root = tmp_path / "projects"
        _write(
            root / "-proj" / "s1.jsonl",
            json.dumps({"type": "assistant", "message": {"model_id": "m"}}),
        )
        files = discover_transcripts(root, AgentSource.CLAUDE_CODE)
        plain, _stats = scan_transcripts(files, AgentSource.CLAUDE_CODE)
        assert "nested_keys" not in plain.keys
        nested, _stats = scan_transcripts(
            files, AgentSource.CLAUDE_CODE, nested=_CLAUDE.nested_paths()
        )
        assert set(nested.keys["nested_keys"]["assistant.message"]) == {"model_id"}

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
    MISSING_TYPE,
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
    inventory = Inventory(agent=AgentSource.CLAUDE_CODE)
    for record in records:
        inventory.observe(record, source)
    return diff_inventory(inventory, _CLAUDE)


def _codex_diff(*records: dict[str, Any], source: str = "rollout-a.jsonl") -> ConformanceDiff:
    inventory = Inventory(agent=AgentSource.CODEX)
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
        inventory.observe({"type": "user", "version": "2.1.338"}, "c.jsonl")
        inventory.observe({"type": "user", "version": _CLAUDE.verified_through}, "d.jsonl")
        diff = diff_inventory(inventory, _CLAUDE)
        assert [entry.to_json() for entry in diff.new_cli_versions] == [
            {"version": "2.1.338", "files": 1, "example": "c.jsonl"},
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
        diff = _codex_diff({"type": "session_meta", "payload": {"cli_version": "0.176.0"}})
        assert [entry.version for entry in diff.new_cli_versions] == ["0.176.0"]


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
            json.dumps({"type": "user", "version": "2.1.338"}),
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
        assert stats.unreadable_files == 0
        diff = diff_inventory(inventory, _CLAUDE)
        assert _names(diff.new_types) == [("record_types", "holo-frame")]
        assert diff.new_types[0].example == str(session)
        assert [entry.version for entry in diff.new_cli_versions] == ["2.1.338"]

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

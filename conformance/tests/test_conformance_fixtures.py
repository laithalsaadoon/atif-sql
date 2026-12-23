# SPDX-License-Identifier: Apache-2.0

"""The committed fixtures are synthetic, current, and exercise what the formats carry.

They are what a pull request runs the chain over, so they have to stay at the
version the allowlist was verified through, and they must hold nothing that
reads as a real session.
"""

from __future__ import annotations

import re

from conformance_helpers import (
    CLAUDE_FIXTURES,
    CODEX_FIXTURES,
    CODEX_ROLLOUT_GLOB,
    read_records,
    read_session_text,
)

from atif_conformance.allowlist import load_known_shapes
from atif_converter.domain.agents import AgentSource

_PLACEHOLDER_ID = re.compile(r"00000000-0000-7000-8000-0000000000\d\d")
_ANY_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def test_every_session_id_is_a_placeholder() -> None:
    for root in (CLAUDE_FIXTURES, CODEX_FIXTURES):
        for path in sorted(root.rglob("*")):
            text = str(path.relative_to(root))
            if path.is_file():
                text += read_session_text(path)
            for found in _ANY_UUID.findall(text):
                assert _PLACEHOLDER_ID.fullmatch(found), f"{path}: {found}"


def test_the_fixtures_are_stamped_with_the_verified_cli_versions() -> None:
    shapes = load_known_shapes()
    # A model-call record file is no transcript (its suffix keeps it out of
    # ``*.jsonl``), and its records carry the release's stamp all the same.
    record_files = sorted(CLAUDE_FIXTURES.rglob("*.jsonl.record"))
    assert record_files, "a fixture session holds a model-call record file"
    claude = {
        record["version"]
        for path in (*sorted(CLAUDE_FIXTURES.rglob("*.jsonl")), *record_files)
        for record in read_records(path)
        if "version" in record
    }
    assert all("version" in record for path in record_files for record in read_records(path)), (
        "every record of a model-call record file is stamped"
    )
    codex = {
        record["payload"]["cli_version"]
        for path in CODEX_FIXTURES.rglob(CODEX_ROLLOUT_GLOB)
        for record in read_records(path)
        if record["type"] == "session_meta"
    }
    assert len(list(CODEX_FIXTURES.rglob(CODEX_ROLLOUT_GLOB))) == 10
    assert claude == {shapes.for_agent(AgentSource.CLAUDE_CODE).verified_through}
    assert codex == {shapes.for_agent(AgentSource.CODEX).verified_through}


def test_the_claude_code_fixtures_cover_what_a_session_carries() -> None:
    records = [record for path in CLAUDE_FIXTURES.rglob("*.jsonl") for record in read_records(path)]
    blocks = [
        block
        for record in records
        if isinstance(record.get("message"), dict)
        and isinstance(record["message"].get("content"), list)
        for block in record["message"]["content"]
    ]
    block_types = {block["type"] for block in blocks}
    assert {"text", "thinking", "tool_use", "tool_result"} <= block_types
    assert any(block.get("is_error") is True for block in blocks), "a failing tool"
    assert any(record.get("isSidechain") is True for record in records), "a subagent"
    subtypes = {record.get("subtype") for record in records if record["type"] == "system"}
    assert "compact_boundary" in subtypes, "a compaction"
    # A call of each tool a view reads by name, and an image, so no view over the fixtures
    # is empty for want of a session that exercises it.
    tools = {block["name"] for block in blocks if block["type"] == "tool_use"}
    assert {"TodoWrite", "TaskCreate", "TaskUpdate", "Skill", "Agent"} <= tools
    assert "image" in block_types


def test_the_codex_fixtures_cover_what_a_rollout_carries() -> None:
    records = [
        record for path in CODEX_FIXTURES.rglob(CODEX_ROLLOUT_GLOB) for record in read_records(path)
    ]
    items = {record["payload"]["type"] for record in records if record["type"] == "response_item"}
    assert {"message", "reasoning", "function_call", "function_call_output"} <= items
    outputs = [
        record["payload"]["output"]
        for record in records
        if record["type"] == "response_item" and record["payload"]["type"] == "function_call_output"
    ]
    assert any('"exit_code":1' in output for output in outputs), "a failing tool"
    assert any(record["type"] == "compacted" for record in records), "a compaction"

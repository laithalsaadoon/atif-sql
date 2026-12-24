# SPDX-License-Identifier: Apache-2.0

"""The allowlist and the code name the same shapes and agree on what happens to each.

``conformance/known_shapes.json`` is data the conformance tool diffs sessions
against, so it's only worth something while it says what the converter does.
These tests ask the code, not a second list: a record type's disposition
comes from the census's convertible sets and from ``is_*_session_event`` run
on a probe record, and the comparison runs both ways, so a name the code
handles and the file lacks fails as loudly as a file entry the code
contradicts.

Adding a record type, a captured subtype or a convertible item type means an
enum member or a set entry in the code AND an entry here; either one alone
turns this file red.

What is held to the code: record types, Claude Code system subtypes and
attachment types, and Codex response item, event and item types. What is not:
``content_block_types`` and ``tool_result_block_types``. The converters keep
no set of message block types a probe could ask, so those sections are kept
by hand, their dispositions are checked only for being one of the three
values, and a scan uses them for names alone.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from conformance_helpers import codex_fixture_records, write_codex_rollout

from atif_conformance.allowlist import (
    CODEX_LINE_SCOPE,
    HARNESS_KEYS,
    KNOWN_SHAPES_PATH,
    KNOWN_SHAPES_SCHEMA,
    Disposition,
    HarnessShapes,
    KnownShapesError,
    load_known_shapes,
    parse_known_shapes,
)
from atif_converter.application.convert_and_audit import convert_and_audit
from atif_converter.application.convert_codex import convert_codex_and_audit
from atif_converter.application.emit_claude_code import _STEP_SUBTYPES, emit_claude_code_v2
from atif_converter.application.emit_codex import emit_codex_v2
from atif_converter.domain.agents import AgentSource
from atif_converter.domain.codex_fidelity import (
    CODEX_CONVERTIBLE_ITEM_TYPES,
    CODEX_CONVERTIBLE_RECORD_TYPES,
    CodexRecordType,
)
from atif_converter.domain.codex_nested_calls import NESTED_CALL_ITEM_TYPES
from atif_converter.domain.fidelity import CONVERTIBLE_RECORD_TYPES, LossReport, RecordType
from atif_converter.domain.session_events import (
    CLAUDE_ATTACHMENT_TYPES,
    CLAUDE_SYSTEM_SUBTYPES,
    CLAUDE_WHOLE_RECORD_TYPES,
    CODEX_COMPLETED_ITEM_TYPES,
    CODEX_EVENT_MSG_TYPES,
    CODEX_WHOLE_RECORD_TYPES,
    is_claude_session_event,
    is_codex_session_event,
)
from atif_converter.domain.v2.codex import STEP_EVENT_TYPES, STEP_ITEM_TYPES, STEP_RECORD_TYPES
from atif_duck.domain.authorship import HUMAN_ORIGIN, ORIGIN_AUTHOR_RULES

#: The section names other tools read. Renaming one is a contract change.
_CLAUDE_SECTIONS = {
    "verified_through",
    "record_types",
    "system_subtypes",
    "attachment_types",
    "origin_kinds",
    "content_block_types",
    "top_level_keys",
    "usage_keys",
    "nested_keys",
    "content_block_keys",
    "sidecar_keys",
}
_CODEX_SECTIONS = {
    "verified_through",
    "record_types",
    "response_item_types",
    "event_msg_types",
    "item_types",
    "top_level_keys",
    "nested_keys",
    "content_block_keys",
}

#: An attachment type no release writes, to probe the ``hook_`` prefix rule.
_UNLISTED_HOOK = "hook_probe_for_the_prefix_rule"

_SHAPES = load_known_shapes()
_CLAUDE = _SHAPES.for_agent(AgentSource.CLAUDE_CODE)
_CODEX = _SHAPES.for_agent(AgentSource.CODEX)


def _document() -> dict[str, Any]:
    return json.loads(KNOWN_SHAPES_PATH.read_text(encoding="utf-8"))


def _exact_names(shapes: HarnessShapes, section: str) -> list[str]:
    return sorted(name for name in shapes.names[section] if not name.endswith("*"))


def _claude_system(subtype: str) -> dict[str, Any]:
    return {"type": "system", "subtype": subtype}


def _claude_attachment(kind: str) -> dict[str, Any]:
    return {"type": "attachment", "attachment": {"type": kind}}


def _codex_event(kind: str) -> dict[str, Any]:
    return {"type": "event_msg", "payload": {"type": kind}}


def _codex_item_event(kind: str, item_type: str) -> dict[str, Any]:
    return {"type": "event_msg", "payload": {"type": kind, "item": {"type": item_type}}}


def _codex_message(role: str, text: str) -> dict[str, Any]:
    kind = "output_text" if role == "assistant" else "input_text"
    payload = {"type": "message", "role": role, "content": [{"type": kind, "text": text}]}
    return {"type": "response_item", "payload": payload}


def _claude_record_disposition(name: str) -> Disposition:
    """What the code does with a Claude Code record of type ``name``."""
    if RecordType(name) in CONVERTIBLE_RECORD_TYPES:
        return Disposition.CONVERTED
    # A record type carries the best disposition one of its kinds gets, and some
    # ``system`` subtypes are steps of the ATIF v2 document.
    if RecordType(name) is RecordType.SYSTEM and _STEP_SUBTYPES:
        return Disposition.CONVERTED
    probes = [
        {"type": name},
        *({"type": name, "subtype": subtype} for subtype in CLAUDE_SYSTEM_SUBTYPES),
        *({"type": name, "attachment": {"type": kind}} for kind in CLAUDE_ATTACHMENT_TYPES),
    ]
    if any(is_claude_session_event(probe) for probe in probes):
        return Disposition.CAPTURED
    return Disposition.DROPPED


def _codex_record_disposition(name: str) -> Disposition:
    """What the code does with a Codex rollout line of type ``name``."""
    if CodexRecordType(name) in CODEX_CONVERTIBLE_RECORD_TYPES or name in STEP_RECORD_TYPES:
        return Disposition.CONVERTED
    probes = [
        {"type": name},
        *({"type": name, "payload": {"type": kind}} for kind in CODEX_EVENT_MSG_TYPES),
    ]
    if any(is_codex_session_event(probe) for probe in probes):
        return Disposition.CAPTURED
    return Disposition.DROPPED


class TestFileContract:
    def test_schema_and_harness_keys(self) -> None:
        document = _document()
        assert document["schema"] == KNOWN_SHAPES_SCHEMA == 1
        assert set(document) == {"schema", *HARNESS_KEYS.values()}

    def test_the_sections_other_tools_read_are_present(self) -> None:
        document = _document()
        assert set(document["claude_code"]) >= _CLAUDE_SECTIONS
        assert set(document["codex"]) >= _CODEX_SECTIONS

    def test_every_disposition_is_one_of_the_three(self) -> None:
        for shapes in (_CLAUDE, _CODEX):
            for entries in shapes.names.values():
                assert set(entries.values()) <= set(Disposition)

    def test_names_and_keys_are_sorted_so_a_diff_is_one_line(self) -> None:
        document = _document()
        for harness in HARNESS_KEYS.values():
            for section, value in document[harness].items():
                if isinstance(value, dict):
                    assert list(value) == sorted(value), f"{harness}.{section}"
                    for scope, keys in value.items():
                        if isinstance(keys, list):
                            assert keys == sorted(keys), f"{harness}.{section}.{scope}"
                elif isinstance(value, list):
                    assert value == sorted(value), f"{harness}.{section}"

    def test_key_lists_only_name_known_record_types(self) -> None:
        assert set(_CLAUDE.keys["top_level_keys"]) <= set(_CLAUDE.names["record_types"])
        assert set(_CODEX.keys["top_level_keys"]) <= set(_CODEX.names["record_types"])
        for scope in _CODEX.keys["payload_keys"]:
            record_type, _, payload_type = scope.partition("/")
            assert record_type in _CODEX.names["record_types"]
            if record_type == "response_item":
                assert payload_type in _CODEX.names["response_item_types"]
            elif record_type == "event_msg":
                assert payload_type in _CODEX.names["event_msg_types"]
            else:
                assert not payload_type

    def test_nested_scopes_start_at_a_scope_that_has_a_key_list(self) -> None:
        # A path is followed from a record the allowlist already lists keys for, and its
        # first member is one of those keys: a path nothing can reach checks nothing.
        for shapes, section in ((_CLAUDE, "top_level_keys"), (_CODEX, "payload_keys")):
            for record_scope, paths in shapes.nested_paths().items():
                if shapes is _CODEX and record_scope == CODEX_LINE_SCOPE:
                    # The line scope starts above the payload, at a member some record
                    # type's top-level key list holds.
                    listed = frozenset().union(*shapes.keys["top_level_keys"].values())
                else:
                    assert record_scope in shapes.keys[section], record_scope
                    listed = shapes.keys[section][record_scope]
                for path in paths:
                    first = path[0].removesuffix("[]")
                    assert first in listed, (record_scope, path)
                    if len(path) > 1:
                        parent = ".".join((record_scope, *path[:-1]))
                        assert path[-1].removesuffix("[]") in shapes.keys["nested_keys"][parent]

    def test_block_key_lists_only_name_known_block_types(self) -> None:
        for shapes in (_CLAUDE, _CODEX):
            for scope in shapes.keys["content_block_keys"]:
                outer, _, inner = scope.partition("/")
                assert outer in shapes.names["content_block_types"], scope
                if inner:
                    assert outer == "tool_result"
                    assert inner in shapes.names["tool_result_block_types"], scope

    def test_the_members_the_conversions_read_have_a_key_list(self) -> None:
        # What a rename would lose: the message and its blocks, the token counts, the sidecar.
        assert {"content", "model", "usage", "id"} <= _CLAUDE.keys["nested_keys"][
            "assistant.message"
        ]
        assert {"content", "role"} <= _CLAUDE.keys["nested_keys"]["user.message"]
        blocks = _CLAUDE.keys["content_block_keys"]
        assert {"text"} <= blocks["text"]
        assert {"thinking", "signature"} <= blocks["thinking"]
        assert {"id", "name", "input"} <= blocks["tool_use"]
        assert {"tool_use_id", "content", "is_error"} <= blocks["tool_result"]
        assert {"agentType", "description"} <= _CLAUDE.keys["sidecar_keys"]["agent_meta"]
        usage = {"input_tokens", "output_tokens", "cached_input_tokens"}
        nested = _CODEX.keys["nested_keys"]
        assert {"last_token_usage", "total_token_usage"} <= nested["event_msg/token_count.info"]
        assert usage <= nested["event_msg/token_count.info.last_token_usage"]
        assert usage <= nested["event_msg/token_count.info.total_token_usage"]
        assert {"text"} <= nested["response_item/reasoning.summary[]"]
        assert {"text"} <= _CODEX.keys["content_block_keys"]["output_text"]
        assert {"text"} <= _CODEX.keys["content_block_keys"]["input_text"]
        # The list the conversion counts stored images from, on every record type that
        # can hold an image, and the entries it counts.
        for record_type in ("response_item", "event_msg", "compacted"):
            assert "images" in _CODEX.keys["top_level_keys"][record_type]
        assert {"pointer", "digest"} <= nested["line.images[]"]

    def test_the_keys_the_pinned_claude_code_release_writes_are_listed(self) -> None:
        # The pin says 2.1.358 is verified, so what 2.1.358 writes has to be in the list.
        top = _CLAUDE.keys["top_level_keys"]
        for scope in ("assistant", "attachment", "user"):
            assert "toolLimits" in top[scope], scope
        assert "toolResultFileRefusal" in top["user"]
        # On the first user record of a subagent's transcript, from 2.1.339.
        assert "brief" in top["user"]
        # On the user record that carries an Agent call's result, from 2.1.352.
        assert "toolResultParts" in top["user"]
        # On the user record that carries a Write call's result, from 2.1.352.
        assert "toolResultWriteKind" in top["user"]

    def test_what_a_session_started_as_a_named_agent_holds_is_listed(self) -> None:
        """The names a release writes when a host starts it as a named agent.

        A recording writes ``agent-setting`` (the named-agent scenario),
        ``ultrathink_effort`` (the keyword scenario) and ``call-started`` (the
        write-file scenario); the two keys are in the fixtures only. None of
        them is read into a trajectory.
        """
        assert _CLAUDE.names["record_types"]["agent-setting"] == "dropped"
        assert _CLAUDE.names["record_types"]["call-started"] == "dropped"
        assert _CLAUDE.names["attachment_types"]["ultrathink_effort"] == "dropped"
        top = _CLAUDE.keys["top_level_keys"]
        assert {"staysIfReplyIsCut", "wireToolInputs"} <= top["assistant"]
        assert top["agent-setting"] == {"agentSetting", "sessionId", "type"}
        assert {"input", "name", "toolUseId", "promptUuid", "lastRowUuid"} <= top["call-started"]

    @pytest.mark.parametrize(
        "document",
        [
            [],
            {"schema": 2, "claude_code": {}, "codex": {}},
            {"schema": 1, "claude_code": {"verified_through": "2.1.337"}},
            {"schema": 1, "claude_code": {"verified_through": "new"}, "codex": {}},
            {
                "schema": 1,
                "claude_code": {"verified_through": "2.1.337", "record_types": {"user": "kept"}},
                "codex": {"verified_through": "0.175.0"},
            },
            {
                "schema": 1,
                "claude_code": {"verified_through": "2.1.337", "usage_keys": [1]},
                "codex": {"verified_through": "0.175.0"},
            },
        ],
    )
    def test_a_malformed_document_is_refused(self, document: Any) -> None:
        with pytest.raises(KnownShapesError):
            parse_known_shapes(document)


class TestClaudeCodeAgreesWithTheCode:
    def test_record_types_are_exactly_the_enum(self) -> None:
        enum_names = {member.value for member in RecordType} - {RecordType.OTHER.value}
        assert set(_CLAUDE.names["record_types"]) == enum_names

    @pytest.mark.parametrize("name", _exact_names(_CLAUDE, "record_types"))
    def test_record_type_disposition(self, name: str) -> None:
        assert _CLAUDE.names["record_types"][name] is _claude_record_disposition(name)

    def test_every_record_type_the_code_keeps_whole_is_listed_as_captured(self) -> None:
        for name in CLAUDE_WHOLE_RECORD_TYPES:
            assert _CLAUDE.disposition("record_types", name) is Disposition.CAPTURED

    @pytest.mark.parametrize("name", _exact_names(_CLAUDE, "system_subtypes"))
    def test_system_subtype_disposition(self, name: str) -> None:
        if name in _STEP_SUBTYPES:
            expected = Disposition.CONVERTED
        elif is_claude_session_event(_claude_system(name)):
            expected = Disposition.CAPTURED
        else:
            expected = Disposition.DROPPED
        assert _CLAUDE.names["system_subtypes"][name] is expected

    def test_every_captured_system_subtype_is_listed(self) -> None:
        assert set(_CLAUDE.names["system_subtypes"]) >= CLAUDE_SYSTEM_SUBTYPES

    def test_a_system_subtype_that_is_a_step_is_converted_and_its_row_is_still_written(
        self, tmp_path: Path
    ) -> None:
        """The loss report of the ATIF v2 use case, what a corpus stores, counts it converted."""
        converted = {
            name
            for name, disposition in _CLAUDE.names["system_subtypes"].items()
            if disposition is Disposition.CONVERTED
        }
        assert converted == set(_STEP_SUBTYPES)
        assert converted <= CLAUDE_SYSTEM_SUBTYPES
        session = tmp_path / "00000000-0000-7000-8000-000000000017.jsonl"
        records: list[dict[str, Any]] = [
            {"type": "user", "uuid": "u1", "message": {"role": "user", "content": "go on"}},
            {"type": "system", "subtype": "api_error", "uuid": "s1", "parentUuid": "u1"},
            {"type": "system", "subtype": "turn_duration", "uuid": "s2", "parentUuid": "u1"},
        ]
        session.write_text("".join(json.dumps(record) + "\n" for record in records))
        _conversion, report = emit_claude_code_v2(session)
        assert (report.records_converted, report.records_captured, report.records_dropped) == (
            2,
            1,
            0,
        )

    @pytest.mark.parametrize("name", _exact_names(_CLAUDE, "attachment_types"))
    def test_attachment_type_disposition(self, name: str) -> None:
        captured = is_claude_session_event(_claude_attachment(name))
        expected = Disposition.CAPTURED if captured else Disposition.DROPPED
        assert _CLAUDE.names["attachment_types"][name] is expected

    def test_every_captured_attachment_type_is_listed(self) -> None:
        assert set(_CLAUDE.names["attachment_types"]) >= CLAUDE_ATTACHMENT_TYPES

    def test_origin_kinds_are_exactly_the_kinds_the_author_rules_name(self) -> None:
        """A kind the allowlist lists has an author by rule, never by the fallback."""
        named = {HUMAN_ORIGIN, *(kind for kind, _ in ORIGIN_AUTHOR_RULES)}
        assert set(_CLAUDE.names["origin_kinds"]) == named

    def test_a_user_record_is_converted_whatever_its_origin(self) -> None:
        assert set(_CLAUDE.names["origin_kinds"].values()) == {Disposition.CONVERTED}

    def test_the_hook_prefix_rule_is_listed_as_a_prefix(self) -> None:
        assert is_claude_session_event(_claude_attachment(_UNLISTED_HOOK))
        assert _CLAUDE.disposition("attachment_types", _UNLISTED_HOOK) is Disposition.CAPTURED

    def test_a_prefix_entry_matches_what_the_code_does_with_the_prefix(self) -> None:
        for name, disposition in _CLAUDE.names["attachment_types"].items():
            if not name.endswith("*"):
                continue
            captured = is_claude_session_event(_claude_attachment(name[:-1] + "probe"))
            assert (disposition is Disposition.CAPTURED) == captured, name

    @pytest.mark.parametrize("use_case", [emit_claude_code_v2, convert_and_audit])
    def test_the_loss_report_names_every_listed_type_and_no_other(
        self, tmp_path: Path, use_case: Callable[[Path], tuple[Any, LossReport]]
    ) -> None:
        """Of the ATIF v2 use case, which is what a corpus stores, and of the ATIF v1 one."""
        names = _exact_names(_CLAUDE, "record_types")
        records: list[dict[str, Any]] = [
            {
                "type": "user",
                "uuid": "u-1",
                "timestamp": "2026-08-22T00:00:01Z",
                "message": {"role": "user", "content": "hello"},
            },
            {
                "type": "assistant",
                "uuid": "a-1",
                "parentUuid": "u-1",
                "timestamp": "2026-08-22T00:00:02Z",
                "message": {
                    "id": "msg_01",
                    "role": "assistant",
                    "model": "claude-test-1",
                    "content": [{"type": "text", "text": "hi"}],
                },
            },
            *({"type": name} for name in names if name not in {"user", "assistant"}),
            {"type": "a-type-no-release-writes"},
        ]
        session = tmp_path / "33333333-3333-3333-3333-333333333333.jsonl"
        session.write_text("".join(json.dumps(record) + "\n" for record in records))

        _result, report = use_case(session)

        counts = {record_type.value: count for record_type, count in report.record_counts.items()}
        assert counts == {**dict.fromkeys(names, 1), "other": 1}
        whole = [name for name in names if name in CLAUDE_WHOLE_RECORD_TYPES]
        assert report.records_converted == 2
        assert report.records_captured == len(whole)
        assert report.records_dropped == len(records) - 2 - len(whole)


class TestCodexAgreesWithTheCode:
    def test_record_types_are_exactly_the_enum(self) -> None:
        enum_names = {member.value for member in CodexRecordType} - {CodexRecordType.OTHER.value}
        assert set(_CODEX.names["record_types"]) == enum_names

    @pytest.mark.parametrize("name", _exact_names(_CODEX, "record_types"))
    def test_record_type_disposition(self, name: str) -> None:
        assert _CODEX.names["record_types"][name] is _codex_record_disposition(name)

    def test_every_record_type_the_code_keeps_whole_is_listed_as_captured_or_as_a_step(
        self,
    ) -> None:
        for name in CODEX_WHOLE_RECORD_TYPES:
            expected = Disposition.CONVERTED if name in STEP_RECORD_TYPES else Disposition.CAPTURED
            assert _CODEX.disposition("record_types", name) is expected

    @pytest.mark.parametrize("name", _exact_names(_CODEX, "response_item_types"))
    def test_response_item_disposition(self, name: str) -> None:
        convertible = name in CODEX_CONVERTIBLE_ITEM_TYPES
        expected = Disposition.CONVERTED if convertible else Disposition.DROPPED
        assert _CODEX.names["response_item_types"][name] is expected

    def test_every_convertible_item_type_is_listed(self) -> None:
        assert set(_CODEX.names["response_item_types"]) >= CODEX_CONVERTIBLE_ITEM_TYPES

    @pytest.mark.parametrize("name", _exact_names(_CODEX, "event_msg_types"))
    def test_event_msg_disposition(self, name: str) -> None:
        probes = [
            _codex_event(name),
            *(_codex_item_event(name, item_type) for item_type in CODEX_COMPLETED_ITEM_TYPES),
        ]
        captured = any(is_codex_session_event(probe) for probe in probes)
        expected = Disposition.CAPTURED if captured else Disposition.DROPPED
        if name in STEP_EVENT_TYPES:
            expected = Disposition.CONVERTED
        assert _CODEX.names["event_msg_types"][name] is expected

    def test_every_captured_event_msg_type_is_listed(self) -> None:
        assert set(_CODEX.names["event_msg_types"]) >= CODEX_EVENT_MSG_TYPES

    @pytest.mark.parametrize("name", _exact_names(_CODEX, "item_types"))
    def test_item_type_disposition(self, name: str) -> None:
        if name in NESTED_CALL_ITEM_TYPES or name in STEP_ITEM_TYPES:
            expected = Disposition.CONVERTED
        elif is_codex_session_event(_codex_item_event("item_completed", name)):
            expected = Disposition.CAPTURED
        else:
            expected = Disposition.DROPPED
        assert _CODEX.names["item_types"][name] is expected

    def test_every_item_type_that_becomes_a_tool_call_is_listed(self) -> None:
        assert set(_CODEX.names["item_types"]) >= NESTED_CALL_ITEM_TYPES

    def test_the_names_the_emitter_writes_as_a_step_are_the_ones_listed_converted(self) -> None:
        assert set(_CODEX.names["record_types"]) >= STEP_RECORD_TYPES
        assert set(_CODEX.names["event_msg_types"]) >= STEP_EVENT_TYPES
        assert set(_CODEX.names["item_types"]) >= STEP_ITEM_TYPES
        assert set(CODEX_WHOLE_RECORD_TYPES) >= STEP_RECORD_TYPES

    @pytest.mark.parametrize(
        ("holders", "converted", "captured"),
        [
            (("compacted",), 4, 0),
            (("context_compacted",), 4, 0),
            (("ContextCompaction",), 4, 0),
            # One compaction held by three records is one step: the richest record's.
            (("ContextCompaction", "compacted", "context_compacted"), 4, 2),
            (("error",), 4, 0),
        ],
    )
    def test_a_compaction_is_a_step_whichever_record_holds_it_and_so_is_an_error(
        self, tmp_path: Path, holders: tuple[str, ...], converted: int, captured: int
    ) -> None:
        """The loss report of the ATIF v2 use case counts the record that became the step converted.

        Four records are: the session's own, the two messages, and the step's.
        """
        written: dict[str, dict[str, Any]] = {
            "compacted": {"type": "compacted", "payload": {"message": "A summary."}},
            "context_compacted": _codex_event("context_compacted"),
            "ContextCompaction": _codex_item_event("item_completed", "ContextCompaction"),
            "error": {"type": "event_msg", "payload": {"type": "error", "message": "cut off"}},
        }
        records: list[dict[str, Any]] = [
            {
                "type": "session_meta",
                "payload": {"id": "00000000-0000-7000-8000-000000000018", "cwd": "/work"},
            },
            _codex_message("user", "go on"),
            *(written[name] for name in holders),
            _codex_message("assistant", "done"),
        ]
        for second, record in enumerate(records, start=1):
            record["timestamp"] = f"2026-01-01T00:00:{second:02d}.000Z"
        rollout = write_codex_rollout(tmp_path / "sessions", records)
        conversion, report = emit_codex_v2(rollout)
        steps = [
            json.loads(line)["step"]
            for line in conversion.trajectories_document.decode("utf-8").split("\n")
            if line and json.loads(line)["type"] == "step"
        ]
        assert [step["source"] for step in steps] == ["user", "system", "agent"]
        assert ("compaction" in steps[1]) is (holders != ("error",))
        assert (report.records_converted, report.records_captured) == (converted, captured)

    def test_every_captured_item_type_is_listed(self) -> None:
        assert set(_CODEX.names["item_types"]) >= CODEX_COMPLETED_ITEM_TYPES

    @pytest.mark.parametrize("use_case", [emit_codex_v2, convert_codex_and_audit])
    def test_the_loss_report_names_every_listed_type_and_no_other(
        self, tmp_path: Path, use_case: Callable[[Path], tuple[Any, LossReport]]
    ) -> None:
        """Of the ATIF v2 use case, which is what a corpus stores, and of the ATIF v1 one."""
        names = _exact_names(_CODEX, "record_types")
        fixture = codex_fixture_records()
        present = {record["type"] for record in fixture}
        records = [
            *fixture,
            *({"type": name, "payload": {}} for name in names if name not in present),
            {"type": "a_type_no_release_writes", "payload": {}},
        ]
        rollout = write_codex_rollout(tmp_path / "sessions", records)

        _result, report = use_case(rollout)

        counts = {record_type.value: count for record_type, count in report.record_counts.items()}
        assert set(counts) == {*names, "other"}
        assert counts["other"] == 1

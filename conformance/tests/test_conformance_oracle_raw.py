# SPDX-License-Identifier: Apache-2.0

"""What the oracle reads off a session's own records, on sessions small enough to read.

Each test writes a session by hand and asks the raw index for a fact a
difference is held to: the name of a record, the counts a usage block states,
the calls a script ran, the transcript a copied record belongs to. The index
reads the files itself, so nothing here goes through either converter.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Final

import pytest

from atif_conformance.oracle.raw import (
    CLAUDE_COMMAND_ELEMENTS,
    CODEX_HARNESS_MARKERS,
    MAIN,
    claude_code_index,
    claude_usage,
    codex_index,
    codex_reasoning_outside,
    codex_usage,
    command_markup,
    harness_fragment,
)
from atif_converter.domain.v2.codex import HARNESS_MARKERS, typed_by_person
from atif_converter.domain.v2.codex_usage import normalize_usage

Record = dict[str, Any]

_SESSION_ID = "00000000-0000-7000-8000-000000000001"


def _write(path: Path, records: list[Record]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(record, ensure_ascii=False) for record in records]
    path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
    return path


# --------------------------------------------------------------------------- Codex


def _rollout(tmp_path: Path, payloads: list[tuple[str, Record]]) -> Path:
    """A rollout whose records are ``payloads``, one stamped second apart."""
    records = [
        {"timestamp": f"2026-01-01T00:00:{second:02d}.000Z", "type": kind, "payload": payload}
        for second, (kind, payload) in enumerate(payloads, start=1)
    ]
    return _write(tmp_path / f"rollout-2026-01-01T00-00-01-{_SESSION_ID}.jsonl", records)


def _user(message_id: str, *texts: str, kinds: list[str] | None = None) -> tuple[str, Record]:
    payload: Record = {
        "type": "message",
        "id": message_id,
        "role": "user",
        "content": [{"type": "input_text", "text": text} for text in texts],
    }
    if kinds is not None:
        payload["internal_chat_message_metadata_passthrough"] = {"content_item_kinds": kinds}
    return "response_item", payload


#: One whole fragment the Codex harness writes, each a text block of a
#: ``role: user`` message. The converter's emitter is held to the same list
#: (``packages/atif-converter/tests/test_v2_codex.py``).
HARNESS_FRAGMENTS: Final = (
    "<turn_aborted>\nThe user interrupted the previous turn.\n</turn_aborted>",
    "  <turn_aborted>\ninterrupted\n</turn_aborted>\n",
    "<TURN_ABORTED>interrupted</TURN_ABORTED>",
    "<environment_context>\n  <cwd>/work</cwd>\n</environment_context>",
    "<user_instructions>Use tabs.</user_instructions>",
    "<user_shell_command>\n<command>\nls\n</command>\n</user_shell_command>",
    "<subagent_notification>{}</subagent_notification>",
    "<skill>\n<name>lint</name>\n</skill>",
    "<recommended_plugins>\n- lint\n</recommended_plugins>",
    "<agent_message_board_notification>one new note</agent_message_board_notification>",
    "<user_action>\n  <action>review</action>\n</user_action>",
    "# AGENTS.md instructions for /work\n\n<INSTRUCTIONS>\nUse tabs.\n</INSTRUCTIONS>",
    "# agents.md instructions for /work\n\n<instructions>\nUse tabs.\n</instructions>",
    "<goal_context>Keep going.</goal_context>",
    '<codex_internal_context source="goal">\nKeep going.\n</codex_internal_context>',
    '<codex_internal_context source="goal_2">x</codex_internal_context>',
    '<hook_prompt hook_run_id="run-1">Retry with tests.</hook_prompt>',
    "<external_notes>Remember the deadline.</external_notes>",
    "<external_calendar>busy until noon</external_calendar>",
    "Warning: The maximum number of unified exec processes you can keep open is 4.",
    "Warning: apply_patch was requested via sh. Use the apply_patch tool instead of exec_command.",
    "Warning: Your account was flagged for potentially high-risk cyber activity.",
)
#: Text a person typed, an element of their own and a near miss of each
#: harness form included.
PERSONS_TEXTS: Final = (
    "fix the login bug",
    "<task>Fix the login check and add a test.</task>",
    "<div>why does this render twice?</div>",
    "<p>one</p>\nplease explain\n<p>two</p>",
    "<turn_aborted>interrupted</turn_aborted> and then what?",
    "Is <turn_aborted>this</turn_aborted> yours?",
    "<turn_aborted>one</turn_aborted> and then <skill>two</skill> more",
    "what does <turn_aborted> mean?",
    "<turn_aborted_twice>interrupted</turn_aborted_twice>",
    '<turn_aborted reason="user">interrupted</turn_aborted>',
    "<environment_context>x</turn_aborted>",
    "<environment_contexts>x</environment_contexts>",
    "# AGENTS.md instructions are hard to follow",
    "<GOAL_CONTEXT>Keep going.</GOAL_CONTEXT>",
    "<codex_internal_context>no source</codex_internal_context>",
    '<codex_internal_context source="Goal">x</codex_internal_context>',
    '<codex_internal_context source="">x</codex_internal_context>',
    "<hook_prompt>no run</hook_prompt>",
    '<hook_prompt hook_run_id=" ">blank run</hook_prompt>',
    "<external_notes>never closed",
    "<external_calendar>busy until noon</external_notes>",
    "<EXTERNAL_notes>x</EXTERNAL_notes>",
    "Warning: apply_patch was requested via sh.",
    "Warning: the build is slow today",
)


class TestACodexUserMessage:
    @pytest.mark.parametrize("text", HARNESS_FRAGMENTS)
    def test_one_whole_fragment_the_harness_writes_is_the_harnesss(self, text: str) -> None:
        assert harness_fragment(text)

    @pytest.mark.parametrize("text", PERSONS_TEXTS)
    def test_anything_else_is_a_persons(self, text: str) -> None:
        assert not harness_fragment(text)

    def test_the_marked_fragments_are_the_ones_the_codex_source_states(self) -> None:
        assert list(CODEX_HARNESS_MARKERS) == [
            ("# AGENTS.md instructions", "</INSTRUCTIONS>"),
            ("<environment_context>", "</environment_context>"),
            ("<agent_message_board_notification>", "</agent_message_board_notification>"),
            ("<skill>", "</skill>"),
            ("<user_shell_command>", "</user_shell_command>"),
            ("<turn_aborted>", "</turn_aborted>"),
            ("<subagent_notification>", "</subagent_notification>"),
            ("<recommended_plugins>", "</recommended_plugins>"),
            ("<user_instructions>", "</user_instructions>"),
            ("<user_action>", "</user_action>"),
        ]
        # Each names the file and the lines of the Codex source that state its markers.
        for place in CODEX_HARNESS_MARKERS.values():
            path, _, lines = place.rpartition(":")
            assert path.endswith((".rs", ".md")), place
            assert lines.replace("-", "").isdigit(), place

    @pytest.mark.parametrize(("opening", "closing"), list(CODEX_HARNESS_MARKERS))
    def test_a_marked_fragment_is_told_by_its_two_ends_without_case(
        self, opening: str, closing: str
    ) -> None:
        fragment = f"{opening}\nwritten by Codex\n{closing}"
        assert harness_fragment(f"  {fragment.upper()}\n")
        assert not harness_fragment(f"{fragment} and me")
        assert not harness_fragment(f"me and {fragment}")

    def test_the_converters_emitter_tells_a_fragment_the_same_way(self) -> None:
        """Two copies of one rule: this reader's, and the emitter's the oracle leg checks with it."""

        def typed(text: str) -> bool:
            return typed_by_person(
                {"role": "user", "content": [{"type": "input_text", "text": text}]}
            )

        assert tuple(CODEX_HARNESS_MARKERS) == HARNESS_MARKERS
        texts = [*HARNESS_FRAGMENTS, *PERSONS_TEXTS]
        for opening, closing in HARNESS_MARKERS:
            texts += [f"{opening}x{closing}", f"{opening.lower()}x{closing.upper()}", f"x{closing}"]
        for text in texts:
            assert harness_fragment(text) is not typed(text), text

    def test_a_message_is_named_by_its_labels_first_and_by_its_text_without_them(
        self, tmp_path: Path
    ) -> None:
        aborted = "<turn_aborted>interrupted</turn_aborted>"
        rollout = _rollout(
            tmp_path,
            [
                _user("msg_1", "<task>Fix the login bug</task>"),
                _user("msg_2", aborted),
                _user("msg_3", aborted, "and a question"),
                _user("msg_4", aborted, kinds=["user.text"]),
                _user("msg_5", "Keep going.", kinds=["goal.internal_context"]),
                # Labels that name no kind say nothing, so the text decides.
                _user("msg_6", "<task>Fix it</task>", kinds=[]),
                _user("msg_7", aborted, kinds=[]),
            ],
        )
        index = codex_index(rollout)
        assert {record_id: found.kind for record_id, found in index.records.items()} == {
            "msg_1": "message-user",
            "msg_2": "message-harness-context",
            "msg_3": "message-user",
            "msg_4": "message-user",
            "msg_5": "message-context",
            "msg_6": "message-user",
            "msg_7": "message-harness-context",
        }


class TestACodexUsageBlock:
    def test_an_input_that_holds_its_cache_tokens_is_read_as_written(self) -> None:
        block = {
            "input_tokens": 900,
            "cached_input_tokens": 600,
            "cache_write_input_tokens": 120,
            "output_tokens": 80,
            "reasoning_output_tokens": 0,
            "total_tokens": 980,
        }
        assert codex_usage(block) == (
            {
                "input_tokens": 900,
                "output_tokens": 80,
                "cache_read_tokens": 600,
                "cache_write_tokens": 120,
            },
            False,
        )

    def test_an_input_that_leaves_them_out_is_the_sum_the_total_states(self) -> None:
        block = {
            "input_tokens": 100,
            "cached_input_tokens": 900,
            "output_tokens": 5,
            "total_tokens": 1005,
        }
        assert codex_usage(block) == (
            {"input_tokens": 1000, "output_tokens": 5, "cache_read_tokens": 900},
            True,
        )
        # The total settles it where the input is not smaller than the cache tokens.
        larger = {
            "input_tokens": 950,
            "cached_input_tokens": 900,
            "output_tokens": 5,
            "total_tokens": 1855,
        }
        assert codex_usage(larger)[0] == {
            "input_tokens": 1850,
            "output_tokens": 5,
            "cache_read_tokens": 900,
        }

    def test_an_input_smaller_than_its_cache_tokens_never_holds_them(self) -> None:
        block = {"input_tokens": 100, "cached_input_tokens": 900, "output_tokens": 5}
        assert codex_usage(block)[0] == {
            "input_tokens": 1000,
            "output_tokens": 5,
            "cache_read_tokens": 900,
        }
        # A total that says otherwise does not make the count hold what is larger than it.
        assert codex_usage({**block, "total_tokens": 105})[0] == {
            "input_tokens": 1000,
            "output_tokens": 5,
            "cache_read_tokens": 900,
        }

    def test_reasoning_tokens_the_output_leaves_out_are_added_when_the_total_says_so(self) -> None:
        block = {
            "input_tokens": 100,
            "output_tokens": 20,
            "reasoning_output_tokens": 300,
            "total_tokens": 420,
        }
        assert codex_usage(block)[0] == {"input_tokens": 100, "output_tokens": 320}
        inside = {**block, "output_tokens": 320}
        assert codex_usage(inside)[0] == {"input_tokens": 100, "output_tokens": 320}

    def test_a_block_whose_total_settles_nothing_is_read_as_written(self) -> None:
        block = {"input_tokens": 950, "cached_input_tokens": 900, "output_tokens": 5}
        assert codex_usage(block) == (
            {"input_tokens": 950, "output_tokens": 5, "cache_read_tokens": 900},
            False,
        )
        assert codex_usage({**block, "total_tokens": 7})[1] is False

    def test_a_block_that_allows_two_readings_and_not_the_written_one_is_not_read(self) -> None:
        # The cache tokens and the reasoning tokens are one number, so the total fits two ways.
        block = {
            "input_tokens": 100,
            "cached_input_tokens": 50,
            "output_tokens": 60,
            "reasoning_output_tokens": 50,
            "total_tokens": 210,
        }
        assert codex_usage(block) == (None, False)
        assert codex_usage("not a block") == (None, False)

    def test_an_output_smaller_than_its_reasoning_tokens_never_holds_them(self) -> None:
        """With a total that says so, and with no total at all."""
        outside = {"input_tokens": 100, "output_tokens": 20, "reasoning_output_tokens": 300}
        for block in ({**outside, "total_tokens": 420}, outside):
            assert codex_usage(block)[0] == {"input_tokens": 100, "output_tokens": 320}
            assert codex_reasoning_outside(block)
        inside = {"input_tokens": 100, "output_tokens": 320, "reasoning_output_tokens": 300}
        assert codex_usage(inside)[0] == {"input_tokens": 100, "output_tokens": 320}
        assert not codex_reasoning_outside(inside)
        assert not codex_reasoning_outside({"input_tokens": 100, "output_tokens": 20})
        assert not codex_reasoning_outside("not a block")

    def test_a_usage_record_is_named_by_what_its_block_leaves_out(self, tmp_path: Path) -> None:
        outside = {"input_tokens": 100, "output_tokens": 20, "reasoning_output_tokens": 300}
        both = {**outside, "cached_input_tokens": 900}
        rollout = _rollout(
            tmp_path,
            [
                ("token_usage_record", {"response_id": "resp_1", "usage": outside}),
                ("event_msg", {"type": "token_count", "info": {"last_token_usage": outside}}),
                ("token_usage_record", {"response_id": "resp_2", "usage": both}),
                ("token_usage_record", {"response_id": "resp_3", "usage": {"input_tokens": 1}}),
            ],
        )
        index = codex_index(rollout)
        assert [found.kind for found in index.records.values()] == [
            "usage-reasoning-outside",
            "usage-reasoning-outside",
            "usage-exclusive",
            "usage",
        ]
        ids = list(index.records)
        assert index.condition(ids[:1]) == "usage-reasoning-outside"
        assert index.condition(ids[2:3]) == "usage-exclusive"

    @pytest.mark.parametrize(
        "block",
        [
            {"input_tokens": 100, "output_tokens": 20, "reasoning_output_tokens": 300},
            {
                "input_tokens": 100,
                "output_tokens": 20,
                "reasoning_output_tokens": 300,
                "total_tokens": 420,
            },
            {"input_tokens": 10, "output_tokens": 4, "reasoning_output_tokens": 9},
            {"input_tokens": 500, "output_tokens": 300, "reasoning_output_tokens": 250},
            {
                "input_tokens": 2,
                "cached_input_tokens": 900,
                "output_tokens": 30,
                "reasoning_output_tokens": 70,
                "total_tokens": 1002,
            },
            {
                "input_tokens": 1000,
                "cached_input_tokens": 600,
                "output_tokens": 90,
                "reasoning_output_tokens": 80,
                "total_tokens": 1770,
            },
            {"input_tokens": 100, "cached_input_tokens": 900, "output_tokens": 5},
            {
                "input_tokens": 900,
                "cached_input_tokens": 600,
                "cache_write_input_tokens": 120,
                "output_tokens": 80,
                "total_tokens": 980,
            },
        ],
    )
    def test_the_converters_emitter_reads_a_block_the_same_way(self, block: Record) -> None:
        """Two copies of one reading: this reader's, and the emitter's the oracle leg checks with it."""
        expected, _exclusive = codex_usage(block)
        written = normalize_usage(block)
        assert expected is not None
        assert written is not None
        assert (written.input_tokens, written.output_tokens) == (
            expected["input_tokens"],
            expected["output_tokens"],
        )

    def test_a_steps_usage_and_response_id_are_read_off_its_records(self, tmp_path: Path) -> None:
        exclusive = {
            "input_tokens": 100,
            "cached_input_tokens": 900,
            "output_tokens": 5,
            "total_tokens": 1005,
        }
        restated = {**exclusive, "output_tokens": 7, "total_tokens": 1007}
        rollout = _rollout(
            tmp_path,
            [
                ("token_usage_record", {"response_id": "resp_1", "usage": exclusive}),
                ("event_msg", {"type": "token_count", "info": {"last_token_usage": restated}}),
            ],
        )
        index = codex_index(rollout)
        ids = list(index.records)
        assert [index.records[record_id].kind for record_id in ids] == ["usage-exclusive"] * 2
        assert index.response_ids(ids) == frozenset({"resp_1"})
        assert index.expected_tokens(ids[:1]) == {
            "input_tokens": 1000,
            "output_tokens": 5,
            "cache_read_tokens": 900,
        }
        # The event that follows restates the call's usage, and the later statement holds.
        assert index.expected_tokens(ids) == {
            "input_tokens": 1000,
            "output_tokens": 7,
            "cache_read_tokens": 900,
        }
        assert index.expected_tokens(["no-such-record"]) is None


def _script(call_id: str) -> tuple[str, Record]:
    payload = {"type": "custom_tool_call", "call_id": call_id, "name": "exec", "input": "run()"}
    return "response_item", payload


def _script_output(call_id: str) -> tuple[str, Record]:
    return "response_item", {"type": "custom_tool_call_output", "call_id": call_id, "output": "ok"}


def _item(item_id: str, kind: str = "CommandExecution") -> tuple[str, Record]:
    return "event_msg", {"type": "item_completed", "item": {"type": kind, "id": item_id}}


class TestWhatACodexScriptRan:
    def test_a_completed_item_is_the_call_of_the_scripts_open_when_it_completed(
        self, tmp_path: Path
    ) -> None:
        rollout = _rollout(
            tmp_path,
            [
                _item("exec-0000"),
                _script("call_s"),
                _item("exec-0001"),
                _item("exec-0002", "McpToolCall"),
                _item("exec-0003", "FileChange"),
                _script_output("call_s"),
                _item("exec-0004"),
                _script("call_s"),
                _item("exec-0005"),
                # The item of a call the rollout makes itself is that call's, not a script's.
                _item("call_s"),
            ],
        )
        index = codex_index(rollout)
        assert index.nested == {
            "exec-0000": frozenset(),
            "exec-0001": frozenset({"call_s"}),
            "exec-0002": frozenset({"call_s"}),
            "exec-0004": frozenset(),
            "exec-0005": frozenset({"call_s#2"}),
        }
        assert index.call_name("exec-0001", "call_s") == "nested"
        assert index.call_name("exec-0005", "call_s#2") == "nested"
        # No script was open, another script was, and no such item completed.
        assert index.call_name("exec-0004", "call_s") == "unknown"
        assert index.call_name("exec-0005", "call_s") == "unknown"
        assert index.call_name("invented", "call_s") == "unknown"

    def test_a_script_failed_when_a_call_it_ran_did_or_its_output_says_so(
        self, tmp_path: Path
    ) -> None:
        item: Record = {"type": "CommandExecution", "id": "exec-0002"}
        item.update(status="failed", exit_code=2)
        failing: tuple[str, Record] = ("event_msg", {"type": "item_completed", "item": item})
        header: Record = {"type": "input_text", "text": "Script failed\nboom\n"}
        output: Record = {"type": "custom_tool_call_output", "call_id": "call_c"}
        output["output"] = [header]
        said: tuple[str, Record] = ("response_item", output)
        plain = {"type": "function_call", "call_id": "call_d", "name": "exec_command"}
        rollout = _rollout(
            tmp_path,
            [
                _script("call_a"),
                _item("exec-0001"),
                _script_output("call_a"),
                _script("call_b"),
                failing,
                _script_output("call_b"),
                _script("call_c"),
                said,
                ("response_item", plain),
            ],
        )
        calls = codex_index(rollout).calls
        assert {call_id: call.errored for call_id, call in calls.items()} == {
            "call_a": False,
            "call_b": True,
            "call_c": True,
            "call_d": None,
        }


class TestACodexRollout:
    def test_a_line_that_holds_a_unicode_line_boundary_is_marked(self, tmp_path: Path) -> None:
        call = {
            "type": "function_call",
            "id": "fc_1",
            "call_id": "call_1",
            "name": "exec_command",
            "arguments": json.dumps({"cmd": "printf 'one\u0085two'"}, ensure_ascii=False),
        }
        rollout = _rollout(
            tmp_path,
            [
                _user("msg_1", "first,\u2028then second"),
                _user("msg_2", "a plain prompt"),
                ("response_item", call),
            ],
        )
        assert b"\xc2\x85" in rollout.read_bytes()
        index = codex_index(rollout)
        assert [found.separator for found in index.records.values()] == [True, False, True]
        assert index.record_name(["msg_1"]) == "line-separator"
        assert index.call_name("call_1") == "line-separator"

    def test_how_it_came_to_be_is_read_off_its_session_meta(self, tmp_path: Path) -> None:
        spawn = {"subagent": {"thread_spawn": {"parent_thread_id": "thread-1", "depth": 1}}}
        subagent = codex_index(
            _rollout(
                tmp_path / "a",
                [("session_meta", {"id": _SESSION_ID, "source": spawn, "forked_from_id": "x"})],
            )
        )
        assert (subagent.lineage, subagent.parent_thread) == ("subagent", "thread-1")
        fork = codex_index(
            _rollout(
                tmp_path / "b",
                [("session_meta", {"id": _SESSION_ID, "source": "cli", "forked_from_id": "x"})],
            )
        )
        assert (fork.lineage, fork.parent_thread) == ("fork", "x")
        root = codex_index(
            _rollout(tmp_path / "c", [("session_meta", {"id": _SESSION_ID, "source": "cli"})])
        )
        assert (root.lineage, root.parent_thread) == ("root", None)


# --------------------------------------------------------------------------- Claude Code


def _assistant(uuid: str, message_id: str, *blocks: Record, **usage: int) -> Record:
    message: Record = {
        "id": message_id,
        "role": "assistant",
        "model": "claude-sonnet-5",
        "content": blocks,
    }
    if usage:
        message["usage"] = usage
    return {
        "type": "assistant",
        "uuid": uuid,
        "timestamp": "2026-01-01T00:00:02.000Z",
        "message": message,
    }


def _call(call_id: str, name: str = "Agent") -> Record:
    return {"type": "tool_use", "id": call_id, "name": name, "input": {}}


def _result(uuid: str, call_id: str, **fields: Any) -> Record:
    block = {"type": "tool_result", "tool_use_id": call_id, "content": "done", "is_error": False}
    block.update({key: fields.pop(key) for key in ("content", "is_error") if key in fields})
    return {
        "type": "user",
        "uuid": uuid,
        "timestamp": "2026-01-01T00:00:03.000Z",
        "message": {"role": "user", "content": [block]},
        **fields,
    }


def _prompt(uuid: str, text: str) -> Record:
    return {
        "type": "user",
        "uuid": uuid,
        "timestamp": "2026-01-01T00:00:01.000Z",
        "message": {"role": "user", "content": text},
    }


def _session(tmp_path: Path, main: list[Record], **agents: list[Record]) -> Path:
    session = _write(tmp_path / f"{_SESSION_ID}.jsonl", main)
    for agent_id, records in agents.items():
        _write(tmp_path / _SESSION_ID / "subagents" / f"agent-{agent_id}.jsonl", records)
    return session


def _sidecar(tmp_path: Path, agent_id: str, **stated: Any) -> None:
    path = tmp_path / _SESSION_ID / "subagents" / f"agent-{agent_id}.meta.json"
    path.write_text(json.dumps(stated), encoding="utf-8")


class TestAClaudeCodeSession:
    def test_a_line_that_holds_a_unicode_line_boundary_is_marked(self, tmp_path: Path) -> None:
        session = _session(
            tmp_path,
            [
                _prompt("u-1", "one\u2028two"),
                _prompt("u-2", "one\u2029two"),
                _prompt("u-3", "one\u0085two"),
                _prompt("u-4", "one two"),
            ],
        )
        index = claude_code_index(session)
        assert [found.separator for found in index.records.values()] == [True, True, True, False]
        assert index.record_name(["u-3"]) == "line-separator"

    def test_a_responses_usage_is_read_inclusively_and_the_last_record_states_it(
        self, tmp_path: Path
    ) -> None:
        early = {"input_tokens": 40, "cache_read_input_tokens": 300, "output_tokens": 1}
        final = {**early, "cache_creation_input_tokens": 60, "output_tokens": 12}
        session = _session(
            tmp_path,
            [
                _assistant("a-1", "msg_1", {"type": "text", "text": "Reading."}, **early),
                _assistant("a-2", "msg_1", _call("toolu_1", "Bash"), **final),
            ],
        )
        index = claude_code_index(session)
        assert index.expected_tokens(["a-1", "a-2"]) == {
            "input_tokens": 400,
            "output_tokens": 12,
            "cache_read_tokens": 300,
            "cache_write_tokens": 60,
        }
        assert index.response_ids(["a-1", "a-2#cancel"]) == frozenset({"msg_1"})
        assert claude_usage(None) is None

    def test_a_copied_record_belongs_to_the_transcript_the_fork_copied_it_from(
        self, tmp_path: Path
    ) -> None:
        own = [
            _prompt("su-1", "Survey."),
            _assistant("sa-1", "msg_s1", _call("toolu_fork")),
            _result("sr-1", "toolu_fork", toolUseResult={"agentId": "f1"}),
        ]
        copied = [*own[:2], _result("fr-1", "toolu_fork"), _prompt("fu-1", "The fork's own.")]
        main = [
            _assistant("a-1", "msg_1", _call("toolu_spawn")),
            _result("r-1", "toolu_spawn", toolUseResult={"agentId": "b1"}),
        ]
        session = _session(tmp_path, main, b1=own, f1=copied)
        _sidecar(tmp_path, "f1", isFork=True, parentAgentId="b1", toolUseId="toolu_fork")
        index = claude_code_index(session)
        assert {uuid: (found.files, found.home) for uuid, found in index.records.items()} == {
            "a-1": (1, MAIN),
            "r-1": (1, MAIN),
            "su-1": (2, "b1"),
            "sa-1": (2, "b1"),
            "sr-1": (1, "b1"),
            "fr-1": (1, "f1"),
            "fu-1": (1, "f1"),
        }
        assert (index.calls["toolu_fork"].files, index.calls["toolu_fork"].home) == (2, "b1")
        # The sidecar names the fork's call; the spawn result names the other subagent's.
        assert index.spawned_by == {"b1": "toolu_spawn", "f1": "toolu_fork"}
        assert index.parents == {"b1": MAIN, "f1": "b1"}

    def test_a_record_two_unrelated_transcripts_hold_belongs_to_neither(
        self, tmp_path: Path
    ) -> None:
        shared = [_prompt("su-1", "Survey.")]
        session = _session(tmp_path, [_prompt("u-1", "Go.")], b1=shared, c1=shared)
        index = claude_code_index(session)
        assert (index.records["su-1"].files, index.records["su-1"].home) == (2, None)

    def test_what_a_calls_result_says_is_read_off_the_first_result(self, tmp_path: Path) -> None:
        refused = "The user doesn't want to proceed with this tool use."
        session = _session(
            tmp_path,
            [
                _assistant("a-1", "msg_1", _call("toolu_1", "Bash"), _call("toolu_2", "Bash")),
                _result("r-1", "toolu_1", is_error=True, content=refused),
                _result("r-1b", "toolu_1"),
                _result("r-2", "toolu_2", permissionDecision={"decision": "accept"}),
                _assistant("a-2", "msg_2", _call("toolu_3", "Bash")),
                _result("r-3", "toolu_3"),
            ],
        )
        calls = claude_code_index(session).calls
        assert (calls["toolu_1"].errored, calls["toolu_1"].decided) == (True, True)
        assert (calls["toolu_2"].errored, calls["toolu_2"].decided) == (False, True)
        assert (calls["toolu_3"].errored, calls["toolu_3"].decided) == (False, False)


_COMMAND = (
    "<command-name>/compact</command-name>\n"
    "            <command-message>compact</command-message>\n"
    "            <command-args></command-args>"
)
_COMMAND_OUTPUT = "<local-command-stdout>Compacted</local-command-stdout>"


class TestAClaudeCodeCommand:
    """The user records Claude Code writes for a command a person ran, told by their markup."""

    @pytest.mark.parametrize(
        "text",
        [
            _COMMAND,
            _COMMAND_OUTPUT,
            f"\n  {_COMMAND_OUTPUT}\n",
            "<local-command-stderr>made up</local-command-stderr>",
            "<command-message>made up</command-message>\n<command-name>/made-up</command-name>",
            *(f"<{name}>made up</{name}>" for name in CLAUDE_COMMAND_ELEMENTS),
        ],
    )
    def test_markup_opens_with_one_of_the_elements_and_closes_with_one(self, text: str) -> None:
        assert command_markup(text)

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "Run /compact for me.",
            "<command-name>/compact",
            "/compact</command-name>",
            "<command-name>/compact</command-name> and then carry on",
            "First: <local-command-stdout>Compacted</local-command-stdout>",
            "<command-name attr>/compact</command-name>",
            "<COMMAND-NAME>/compact</COMMAND-NAME>",
            "<local-command-caveat>made up</local-command-caveat>",
            "<bash-input>ls</bash-input>",
            "<task>made up</task>",
        ],
    )
    def test_anything_else_is_not(self, text: str) -> None:
        assert not command_markup(text)

    def test_a_record_is_named_a_command_by_its_text_unless_the_harness_marked_it_meta(
        self, tmp_path: Path
    ) -> None:
        caveat = _prompt("m-1", "<local-command-caveat>made up</local-command-caveat>")
        marked = {**_prompt("m-2", _COMMAND_OUTPUT), "isMeta": True}
        summary = {**_prompt("s-1", _COMMAND_OUTPUT), "isCompactSummary": True}
        in_a_block = _prompt("c-3", "")
        in_a_block["message"]["content"] = [{"type": "text", "text": _COMMAND_OUTPUT}]
        two_blocks = _prompt("u-3", "")
        two_blocks["message"]["content"] = [
            {"type": "text", "text": _COMMAND_OUTPUT},
            {"type": "text", "text": "and a prompt"},
        ]
        session = _session(
            tmp_path,
            [
                _prompt("c-1", _COMMAND),
                _prompt("c-2", _COMMAND_OUTPUT),
                in_a_block,
                {**caveat, "isMeta": True},
                marked,
                summary,
                _prompt("u-1", "Run /compact for me."),
                _prompt("u-2", "<command-name>/compact"),
                two_blocks,
                caveat | {"uuid": "u-4"},
            ],
        )
        index = claude_code_index(session)
        assert {uuid: index.record_name([uuid]) for uuid in index.records} == {
            "c-1": "user-command",
            "c-2": "user-command",
            "c-3": "user-command",
            "m-1": "user-meta",
            "m-2": "user-meta",
            "s-1": "compact-summary",
            "u-1": "user",
            "u-2": "user",
            "u-3": "user",
            "u-4": "user",
        }

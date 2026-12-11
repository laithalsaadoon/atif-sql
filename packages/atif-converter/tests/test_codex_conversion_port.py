# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the ported Codex converter, on the branches the fixture misses.

The synthetic rollout in ``codex_fixtures.py`` walks one path through
harbor's converter; the goldens pin that path. Every test here pins one
branch that path does not reach — compaction records, reasoning with a real
summary, web searches and custom tool calls, the output-blob shapes, the
``token_count`` grouping rules, a rollout with no model, a model LiteLLM
cannot price — and names the harbor behavior it holds still (0.22.0's, and
since the oracle moved to harbor 0.28.0 that release's: a model per request,
zero totals kept, the file stem as the fallback id, and a sub-agent rollout
without the records it inherited).

Each test asserts the behavior directly, so it can fail on its own after
harbor drops the private method. While that method is still there, the
``_convert`` helper ALSO diffs our trajectory against harbor's for the same
records, which is what makes each pinned expectation a measured one rather
than a reading of harbor's source.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from codex_fixtures import (
    CODEX_CLI_VERSION,
    CODEX_MODEL,
    CODEX_SESSION_ID,
    codex_rollout_records,
    write_codex_rollout,
)
from harbor_oracle import (
    diff_paths,
    harbor_codex_trajectory,
    harbor_has_private_api,
    parity_diffs,
)

from atif_converter.application.convert_codex import convert_codex_and_audit
from atif_converter.domain.blobs import BlobCollector, extract_codex_blobs
from atif_converter.domain.codex_conversion import convert_codex_records
from atif_converter.domain.codex_fidelity import (
    CodexFidelityGap,
    inherited_record_flags,
    own_records,
)
from atif_converter.infrastructure.codex_converter import convert_codex_rollout

#: A model LiteLLM's pricing table knows, for the cost branches.
PRICED_MODEL = "gpt-4o"
#: A model no pricing table will ever carry.
UNPRICED_MODEL = "nonexistent-provider/no-such-model-xyz"

_TS = "2026-09-11T17:27:02.000Z"


def _session_meta() -> dict[str, Any]:
    return codex_rollout_records()[0]


def _turn_context(model: str | None = CODEX_MODEL, turn_id: str = "turn-1") -> dict[str, Any]:
    payload: dict[str, Any] = {"turn_id": turn_id, "cwd": "/home/alice/proj"}
    if model is not None:
        payload["model"] = model
    return {"timestamp": _TS, "type": "turn_context", "payload": payload}


def _item(payload: dict[str, Any], ts: str = _TS) -> dict[str, Any]:
    return {"timestamp": ts, "type": "response_item", "payload": payload}


def _event(payload: dict[str, Any], ts: str = _TS) -> dict[str, Any]:
    return {"timestamp": ts, "type": "event_msg", "payload": payload}


def _message(role: str | None, text: str, ts: str = _TS) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "message",
        "content": [{"type": "output_text" if role == "assistant" else "input_text", "text": text}],
    }
    if role is not None:
        payload["role"] = role
    return _item(payload, ts)


def _user(text: str, ts: str = _TS) -> dict[str, Any]:
    return _message("user", text, ts)


def _assistant(text: str, ts: str = _TS) -> dict[str, Any]:
    return _message("assistant", text, ts)


def _function_call(
    call_id: str | None, name: str, arguments: Any, ts: str = _TS, status: str = "completed"
) -> dict[str, Any]:
    payload: dict[str, Any] = {"type": "function_call", "name": name, "status": status}
    if call_id is not None:
        payload["call_id"] = call_id
    if arguments is not None:
        payload["arguments"] = arguments
    return _item(payload, ts)


def _function_call_output(call_id: str, output: Any, ts: str = _TS, **more: Any) -> dict[str, Any]:
    return _item({"type": "function_call_output", "call_id": call_id, "output": output, **more}, ts)


def _token_count(
    input_tokens: int,
    output_tokens: int,
    *,
    cached: int = 0,
    cache_write: int = 0,
    total_override: dict[str, Any] | None = None,
    info_extra: dict[str, Any] | None = None,
    ts: str = _TS,
) -> dict[str, Any]:
    usage = {
        "input_tokens": input_tokens,
        "cached_input_tokens": cached,
        "cache_write_input_tokens": cache_write,
        "output_tokens": output_tokens,
        "reasoning_output_tokens": 0,
        "total_tokens": input_tokens + output_tokens,
    }
    info: dict[str, Any] = {
        "total_token_usage": total_override if total_override is not None else dict(usage),
        "last_token_usage": dict(usage),
        "model_context_window": 258_400,
    }
    if info_extra:
        info.update(info_extra)
    return _event({"type": "token_count", "info": info}, ts)


def _convert(
    tmp_path: Path, records: list[dict[str, Any]], *, cross_check: bool = True
) -> dict[str, Any] | None:
    """Write ``records`` as a rollout, convert with our port, cross-check with harbor.

    The cross-check runs only while harbor still ships the private method; a
    test that turns it off says why in its body.
    """
    rollout = write_codex_rollout(tmp_path / "sessions", records)
    ours = convert_codex_rollout(rollout)
    ours_dict = None if ours is None else ours.to_json_dict()
    if cross_check and harbor_has_private_api("codex"):
        theirs = harbor_codex_trajectory(rollout)
        if theirs is None or ours_dict is None:
            assert theirs is ours_dict, f"harbor={theirs!r} ours={ours_dict!r}"
        else:
            assert diff_paths(theirs, ours_dict) == []
    return ours_dict


def _steps(trajectory: dict[str, Any] | None) -> list[dict[str, Any]]:
    assert trajectory is not None
    steps = trajectory["steps"]
    assert isinstance(steps, list)
    return steps


def _agent_steps(trajectory: dict[str, Any] | None) -> list[dict[str, Any]]:
    return [s for s in _steps(trajectory) if s["source"] == "agent"]


class TestDroppedRecords:
    def test_compacted_records_produce_no_step(self, tmp_path: Path) -> None:
        """``compacted`` is not a ``response_item``, so harbor never looks inside it."""
        records = [
            _session_meta(),
            _turn_context(),
            _user("hello"),
            {
                "timestamp": _TS,
                "type": "compacted",
                "payload": {"message": "summary so far", "replacement_history": [_user("x")]},
            },
            _assistant("after compaction"),
            _token_count(10, 2),
        ]
        steps = _steps(_convert(tmp_path, records))
        assert [s["source"] for s in steps] == ["user", "agent"]
        assert steps[1]["message"] == "after compaction"

    def test_function_call_without_call_id_is_skipped(self, tmp_path: Path) -> None:
        """harbor ``continue``s on a falsy ``call_id`` before recording model output."""
        records = [
            _session_meta(),
            _turn_context(),
            _user("go"),
            _function_call(None, "exec_command", '{"cmd":"ls"}'),
            _token_count(10, 2),  # no model output seen -> does NOT close a call
            _assistant("done"),
            _token_count(20, 3),
        ]
        steps = _steps(_convert(tmp_path, records))
        assert len(steps) == 2
        assert steps[1]["extra"]["api_call_id"] == "api_call_1"
        assert steps[1]["metrics"]["prompt_tokens"] == 20

    def test_message_content_not_a_list_yields_empty_text(self, tmp_path: Path) -> None:
        """``_extract_message_text`` runs only on a list; anything else is ``""``."""
        records = [
            _session_meta(),
            _item({"type": "message", "role": "user", "content": "a bare string"}),
        ]
        steps = _steps(_convert(tmp_path, records))
        assert steps == [{"step_id": 1, "timestamp": _TS, "source": "user", "message": ""}]


class TestReasoning:
    def test_summary_text_attaches_to_the_next_assistant_message(self, tmp_path: Path) -> None:
        """String and ``{"text": ...}`` summary items join with a newline."""
        records = [
            _session_meta(),
            _turn_context(),
            _user("q"),
            _item(
                {
                    "type": "reasoning",
                    "summary": [{"type": "summary_text", "text": "first"}, "second", {"x": 1}],
                    "encrypted_content": "opaque",
                }
            ),
            _assistant("a"),
            _token_count(10, 2),
        ]
        (agent,) = _agent_steps(_convert(tmp_path, records))
        assert agent["reasoning_content"] == "first\nsecond"

    def test_encrypted_reasoning_with_empty_summary_is_dropped(self, tmp_path: Path) -> None:
        """Only ``summary`` is read; ``encrypted_content`` never reaches a step."""
        records = [
            _session_meta(),
            _turn_context(),
            _user("q"),
            _item({"type": "reasoning", "summary": [], "encrypted_content": "opaque"}),
            _assistant("a"),
            _token_count(10, 2),
        ]
        (agent,) = _agent_steps(_convert(tmp_path, records))
        assert "reasoning_content" not in agent

    def test_a_user_message_consumes_pending_reasoning(self, tmp_path: Path) -> None:
        """Every ``message`` clears ``pending_reasoning``, whatever its role."""
        records = [
            _session_meta(),
            _turn_context(),
            _item({"type": "reasoning", "summary": ["thinking"]}),
            _user("interjection"),
            _assistant("a"),
            _token_count(10, 2),
        ]
        steps = _steps(_convert(tmp_path, records))
        assert "reasoning_content" not in steps[0]
        assert "reasoning_content" not in steps[1]

    def test_reasoning_before_a_tool_call_lands_on_the_bundled_step(self, tmp_path: Path) -> None:
        """A tool call carries the reasoning into its group; the group keeps the first."""
        records = [
            _session_meta(),
            _turn_context(),
            _user("q"),
            _item({"type": "reasoning", "summary": ["plan"]}),
            _function_call("c1", "exec_command", '{"cmd":"ls"}'),
            _function_call_output("c1", "ok"),
            _item({"type": "reasoning", "summary": ["second thought"]}),
            _function_call("c2", "exec_command", '{"cmd":"pwd"}'),
            _function_call_output("c2", "/"),
            _token_count(10, 2),
        ]
        (agent,) = _agent_steps(_convert(tmp_path, records))
        assert agent["reasoning_content"] == "plan"
        assert [tc["tool_call_id"] for tc in agent["tool_calls"]] == ["c1", "c2"]


class TestToolCallShapes:
    def test_web_search_call_gets_a_request_scoped_id_and_null_observation(
        self, tmp_path: Path
    ) -> None:
        """harbor #2972: a ``web_search_call`` with no item id is ``<api call>_web_search_<n>``, no output."""
        records = [
            _session_meta(),
            _turn_context(),
            _user("q"),
            _item(
                {
                    "type": "web_search_call",
                    "status": "completed",
                    "action": {"type": "search", "query": "harbor atif", "url": "https://x"},
                }
            ),
            _assistant("found it"),
            _token_count(10, 2),
        ]
        (agent,) = _agent_steps(_convert(tmp_path, records))
        assert agent["tool_calls"] == [
            {
                "tool_call_id": "api_call_1_web_search_0",
                "function_name": "web_search_call",
                "arguments": {"action_type": "search", "query": "harbor atif", "url": "https://x"},
            }
        ]
        # content None: the result object carries its call id alone.
        assert agent["observation"] == {"results": [{"source_call_id": "api_call_1_web_search_0"}]}
        assert agent["extra"]["tool_call_details"] == {
            "api_call_1_web_search_0": {"status": "completed"}
        }
        assert agent["message"] == "found it"

    @pytest.mark.parametrize(
        ("native_id", "call_id"), [("ws_7", "ws_7"), ("  ", "api_call_1_web_search_0")]
    )
    def test_web_search_call_keeps_codexs_own_item_id(
        self, tmp_path: Path, native_id: str, call_id: str
    ) -> None:
        """harbor #2972: a non-blank item ``id`` is the call id; a blank one falls back."""
        records = [
            _session_meta(),
            _turn_context(),
            _user("q"),
            _item(
                {
                    "type": "web_search_call",
                    "id": native_id,
                    "status": "completed",
                    "action": {"type": "search", "query": "q"},
                }
            ),
            _assistant("done"),
            _token_count(10, 2),
        ]
        (agent,) = _agent_steps(_convert(tmp_path, records))
        assert agent["tool_calls"][0]["tool_call_id"] == call_id
        assert agent["observation"]["results"] == [{"source_call_id": call_id}]

    def test_custom_tool_call_input_string_becomes_the_input_argument(self, tmp_path: Path) -> None:
        """A non-JSON ``input`` is wrapped as ``{"input": raw}``; the raw string is kept."""
        records = [
            _session_meta(),
            _turn_context(),
            _user("q"),
            _item(
                {
                    "type": "custom_tool_call",
                    "call_id": "cu1",
                    "name": "apply_patch",
                    "input": "*** Begin Patch\n*** End Patch",
                    "status": "completed",
                }
            ),
            _item({"type": "custom_tool_call_output", "call_id": "cu1", "output": "Done!"}),
            _token_count(10, 2),
        ]
        (agent,) = _agent_steps(_convert(tmp_path, records))
        assert agent["tool_calls"] == [
            {
                "tool_call_id": "cu1",
                "function_name": "apply_patch",
                "arguments": {"input": "*** Begin Patch\n*** End Patch"},
            }
        ]
        assert agent["observation"]["results"] == [{"source_call_id": "cu1", "content": "Done!"}]
        assert agent["extra"]["tool_call_details"]["cu1"] == {
            "raw_arguments": "*** Begin Patch\n*** End Patch",
            "item_type": "custom_tool_call",
            "status": "completed",
        }

    @pytest.mark.parametrize(
        ("raw_arguments", "expected"),
        [
            ('{"cmd":"ls"}', {"cmd": "ls"}),
            ("[1, 2]", {"value": [1, 2]}),
            ('"just text"', {"value": "just text"}),
            ("null", {}),
            ("not json at all", {"input": "not json at all"}),
            (None, {}),
        ],
    )
    def test_function_call_arguments_shapes(
        self, tmp_path: Path, raw_arguments: str | None, expected: dict[str, Any]
    ) -> None:
        """JSON objects pass through; other JSON wraps in ``value``; non-JSON in ``input``."""
        records = [
            _session_meta(),
            _turn_context(),
            _user("q"),
            _function_call("c1", "tool", raw_arguments),
            _function_call_output("c1", "ok"),
            _token_count(10, 2),
        ]
        (agent,) = _agent_steps(_convert(tmp_path, records))
        assert agent["tool_calls"][0]["arguments"] == expected

    @pytest.mark.parametrize(
        ("raw_output", "content", "metadata"),
        [
            ('{"output":"x","metadata":{"exit_code":1}}', "x", {"exit_code": 1}),
            ('{"metadata":{"a":1}}', '{"metadata": {"a": 1}}', {"a": 1}),
            ('{"foo": 1}', '{"foo": 1}', None),
            ("{}", None, None),
            ("[1, 2]", "[1, 2]", None),
            ("42", "42", None),
            ("plain text", "plain text", None),
            (None, None, None),
            # harbor #3467: a JSON scalar keeps its raw text, not Python's str() of it.
            ("true", "true", None),
            ("null", "null", None),
            # harbor #3467: a non-string ``output`` is its JSON text.
            ('{"output": [1, "a"], "metadata": {"b": 2}}', '[1, "a"]', {"b": 2}),
            # a non-string output that is not content blocks is its JSON text.
            ([1, 2], "[1, 2]", None),
        ],
    )
    def test_function_call_output_blob_shapes(
        self, tmp_path: Path, raw_output: Any, content: str | None, metadata: Any
    ) -> None:
        """``_parse_output_blob``: object -> output/metadata, scalar -> its text, text -> itself."""
        records = [
            _session_meta(),
            _turn_context(),
            _user("q"),
            _function_call("c1", "tool", "{}"),
            _function_call_output("c1", raw_output),
            _token_count(10, 2),
        ]
        (agent,) = _agent_steps(_convert(tmp_path, records))
        result = agent["observation"]["results"][0]
        assert result.get("content") == content
        details = agent["extra"]["tool_call_details"]["c1"]
        assert details.get("metadata") == metadata

    def test_orphan_output_synthesizes_a_call_with_empty_arguments(self, tmp_path: Path) -> None:
        """An output whose call was never seen becomes a call named from the output."""
        records = [
            _session_meta(),
            _turn_context(),
            _user("q"),
            _assistant(""),
            _function_call_output("ghost", "spooky", name="shell"),
            _token_count(10, 2),
        ]
        (agent,) = _agent_steps(_convert(tmp_path, records))
        assert agent["tool_calls"] == [
            {"tool_call_id": "ghost", "function_name": "shell", "arguments": {}}
        ]
        assert agent["observation"]["results"] == [{"source_call_id": "ghost", "content": "spooky"}]
        assert "tool_call_details" not in agent["extra"]

    def test_tool_calls_sort_by_call_order_not_output_order(self, tmp_path: Path) -> None:
        """``tool_order`` is assigned at the CALL; reversed outputs reorder only the timestamp."""
        records = [
            _session_meta(),
            _turn_context(),
            _user("q"),
            _function_call("a", "tool", '{"n":1}', ts="2026-09-11T17:27:02.100Z"),
            _function_call("b", "tool", '{"n":2}', ts="2026-09-11T17:27:02.200Z"),
            _function_call_output("b", "B"),
            _function_call_output("a", "A"),
            _token_count(10, 2),
        ]
        (agent,) = _agent_steps(_convert(tmp_path, records))
        assert [tc["tool_call_id"] for tc in agent["tool_calls"]] == ["a", "b"]
        assert [r["content"] for r in agent["observation"]["results"]] == ["A", "B"]
        # The group's timestamp is the first NORMALIZED event's, and a call is
        # normalized when its OUTPUT arrives: b's output came first, so the
        # step carries b's call timestamp even though a sorts first.
        assert agent["timestamp"] == "2026-09-11T17:27:02.200Z"


#: A 1x1 PNG, base64, for the inline image branches.
_PNG_BASE64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
)


class TestStructuredToolOutput:
    """harbor #3467: MCP content-block lists become text, never Python's repr of the list."""

    def _content(self, tmp_path: Path, output: Any, *, cross_check: bool = True) -> Any:
        records = [
            _session_meta(),
            _turn_context(),
            _user("q"),
            _function_call("c1", "mcp__srv__tool", "{}"),
            _function_call_output("c1", output),
            _token_count(10, 2),
        ]
        (agent,) = _agent_steps(_convert(tmp_path, records, cross_check=cross_check))
        return agent["observation"]["results"][0].get("content")

    @pytest.mark.parametrize("encode", [False, True], ids=["list", "json-string"])
    def test_text_items_join_with_newlines(self, tmp_path: Path, encode: bool) -> None:
        """``input_text`` and MCP ``text`` blocks, as a list or as its JSON text, join with ``\\n``."""
        blocks = [
            {"type": "input_text", "text": "Script completed\nOutput:\n"},
            {"type": "text", "text": ""},
            {"type": "input_text", "text": '{"exit_code":0}'},
        ]
        output = json.dumps(blocks) if encode else blocks
        assert self._content(tmp_path, output) == 'Script completed\nOutput:\n\n\n{"exit_code":0}'

    def test_other_blocks_are_their_json_text(self, tmp_path: Path) -> None:
        """A resource (or audio, or encrypted) block is kept as JSON, in place."""
        blocks = [
            {"type": "text", "text": "see"},
            {"type": "resource_link", "uri": "file:///r.txt", "name": "r"},
        ]
        assert self._content(tmp_path, blocks) == (
            'see\n{"type": "resource_link", "uri": "file:///r.txt", "name": "r"}'
        )

    def test_a_list_with_an_unknown_type_is_its_json_text(self, tmp_path: Path) -> None:
        """Not content blocks: one element's ``type`` is unknown, so the list stays JSON."""
        blocks = [{"type": "text", "text": "a"}, {"type": "mystery"}]
        assert self._content(tmp_path, blocks) == json.dumps(blocks)

    @pytest.mark.parametrize(
        ("block", "text"),
        [
            ({"type": "input_image", "image_url": "https://x/y.png"}, "[image: https://x/y.png]"),
            ({"type": "input_image", "image_url": "data:image/png;base64,@@@"}, "[image omitted]"),
            ({"type": "input_image", "image_url": "data:image/bmp;base64,AAAA"}, "[image omitted]"),
            ({"type": "image", "data": _PNG_BASE64}, "[image omitted]"),
            ({"type": "input_image", "file_id": "file-1"}, "[image omitted]"),
        ],
        ids=["remote-url", "undecodable", "unsupported-type", "no-media-type", "file-id"],
    )
    def test_images_nobody_can_reference_are_harbors_text(
        self, tmp_path: Path, block: dict[str, Any], text: str
    ) -> None:
        """Remote, undecodable, unsupported or id-only images: harbor's own text, exactly."""
        assert (
            self._content(tmp_path, [{"type": "text", "text": "shot:"}, block]) == f"shot:\n{text}"
        )

    @pytest.mark.parametrize(
        "block",
        [
            {"type": "input_image", "image_url": f"data:image/png;base64,{_PNG_BASE64}"},
            {"type": "image", "data": _PNG_BASE64, "mimeType": "image/png"},
        ],
        ids=["input_image", "mcp-image"],
    )
    def test_an_inline_image_is_its_blob_placeholder(
        self, tmp_path: Path, block: dict[str, Any]
    ) -> None:
        """The one deliberate divergence: harbor saves the file, we write the blob placeholder."""
        content = self._content(
            tmp_path, [{"type": "text", "text": "shot:"}, block], cross_check=False
        )
        data = base64.b64decode(_PNG_BASE64)
        digest = hashlib.sha256(data).hexdigest()
        assert content == f"shot:\n[image sha256:{digest} image/png {len(data)} bytes]"

    def test_an_inline_image_is_the_pre_pass_placeholder(self) -> None:
        """Raw and production paths agree: the converter writes what ``extract_codex_blobs`` would."""
        output = [
            {"type": "input_text", "text": "shot:"},
            {"type": "input_image", "image_url": f"data:image/png;base64,{_PNG_BASE64}"},
        ]
        records = [
            _session_meta(),
            _turn_context(),
            _user("q"),
            _function_call("c1", "tool", "{}"),
            _function_call_output("c1", output),
            _token_count(10, 2),
        ]
        raw = convert_codex_records(copy.deepcopy(records), fallback_session_id="s")
        lifted = copy.deepcopy(records)
        extract_codex_blobs(lifted, BlobCollector())
        assert lifted[4]["payload"]["output"][1]["type"] == "input_text"
        pre_passed = convert_codex_records(lifted, fallback_session_id="s")
        assert raw is not None
        assert pre_passed is not None
        assert raw.to_json_dict() == pre_passed.to_json_dict()

    def test_harbor_differs_only_by_the_saved_image(self, tmp_path: Path) -> None:
        """While harbor ships the method: its image part and our placeholder are the ONLY diff."""
        if not harbor_has_private_api("codex"):
            pytest.skip("harbor no longer ships Codex's private converter")
        output = [
            {"type": "input_text", "text": "shot:"},
            {"type": "input_image", "image_url": f"data:image/png;base64,{_PNG_BASE64}"},
        ]
        records = [
            _session_meta(),
            _turn_context(),
            _user("q"),
            _function_call("c1", "tool", "{}"),
            _function_call_output("c1", output),
            _token_count(10, 2),
        ]
        rollout = write_codex_rollout(tmp_path / "sessions", records)
        theirs = harbor_codex_trajectory(rollout)
        ours = convert_codex_rollout(rollout)
        assert theirs is not None
        assert ours is not None
        raw = diff_paths(theirs, ours.to_json_dict())
        assert [line.split(":", 1)[0] for line in raw] == [
            "$.steps[1].observation.results[0].content"
        ]
        harbor_content = theirs["steps"][1]["observation"]["results"][0]["content"]
        assert [part["type"] for part in harbor_content] == ["text", "image"]
        assert parity_diffs(theirs, ours.to_json_dict()) == []
        # The forgiveness is narrow: another image's bytes are not forgiven.
        tampered = copy.deepcopy(ours.to_json_dict())
        result = tampered["steps"][1]["observation"]["results"][0]
        result["content"] = result["content"].replace("sha256:", "sha256:0", 1)[:-1]
        assert parity_diffs(theirs, tampered) != []


class TestApiCallGrouping:
    def test_token_count_closes_a_call_only_after_model_output(self, tmp_path: Path) -> None:
        """A ``token_count`` before any assistant output leaves the counter at 1."""
        records = [
            _session_meta(),
            _turn_context(),
            _user("q"),
            _token_count(5, 0),
            _assistant("one"),
            _token_count(10, 1),
            _assistant("two"),
            _token_count(20, 2),
        ]
        agent_steps = _agent_steps(_convert(tmp_path, records))
        assert [s["extra"]["api_call_id"] for s in agent_steps] == ["api_call_1", "api_call_2"]
        assert [s["metrics"]["prompt_tokens"] for s in agent_steps] == [10, 20]
        assert [s["metrics"]["completion_tokens"] for s in agent_steps] == [1, 2]

    def test_token_count_without_usage_still_advances_the_counter(self, tmp_path: Path) -> None:
        """No ``last_token_usage`` means no metrics for that call, but the call still closes."""
        records = [
            _session_meta(),
            _turn_context(),
            _user("q"),
            _assistant("one"),
            _event({"type": "token_count", "info": None}),
            _assistant("two"),
            _token_count(20, 2),
        ]
        agent_steps = _agent_steps(_convert(tmp_path, records))
        assert [s["extra"]["api_call_id"] for s in agent_steps] == ["api_call_1", "api_call_2"]
        assert "metrics" not in agent_steps[0]
        assert agent_steps[1]["metrics"]["prompt_tokens"] == 20

    def test_assistant_messages_in_one_call_join_with_a_blank_line(self, tmp_path: Path) -> None:
        """Bundled message parts join on ``"\\n\\n"``; empty parts are filtered."""
        records = [
            _session_meta(),
            _turn_context(),
            _user("q"),
            _assistant("first"),
            _assistant(""),
            _assistant("second"),
            _token_count(10, 2),
        ]
        (agent,) = _agent_steps(_convert(tmp_path, records))
        assert agent["message"] == "first\n\nsecond"

    def test_output_after_token_count_stays_with_its_calls_request(self, tmp_path: Path) -> None:
        """A tool call's normalized event carries the request id current at the CALL."""
        records = [
            _session_meta(),
            _turn_context(),
            _user("q"),
            _function_call("c1", "tool", "{}", ts="2026-09-11T17:27:02.100Z"),
            _token_count(10, 1),
            _function_call_output("c1", "late", ts="2026-09-11T17:27:09.000Z"),
            _assistant("done"),
            _token_count(20, 2),
        ]
        agent_steps = _agent_steps(_convert(tmp_path, records))
        assert len(agent_steps) == 2
        first, second = agent_steps
        assert first["extra"]["api_call_id"] == "api_call_1"
        assert first["metrics"]["prompt_tokens"] == 10
        assert first["timestamp"] == "2026-09-11T17:27:02.100Z"
        assert first["observation"]["results"] == [{"source_call_id": "c1", "content": "late"}]
        assert second["extra"]["api_call_id"] == "api_call_2"
        assert second["metrics"]["prompt_tokens"] == 20

    def test_zero_cached_tokens_are_omitted_but_zero_cache_write_is_kept(
        self, tmp_path: Path
    ) -> None:
        """``cached_tokens`` uses ``or None``; ``cache_write_input_tokens`` uses ``is not None``."""
        records = [
            _session_meta(),
            _turn_context(),
            _user("q"),
            _assistant("a"),
            _token_count(10, 2, cached=0, cache_write=0),
        ]
        (agent,) = _agent_steps(_convert(tmp_path, records))
        assert "cached_tokens" not in agent["metrics"]
        assert agent["metrics"]["extra"]["cache_write_input_tokens"] == 0


class TestTurnIds:
    def test_turn_id_lifecycle(self, tmp_path: Path) -> None:
        """``task_started`` sets it, ``turn_context`` only fills a gap, ``task_complete`` clears."""
        records = [
            _session_meta(),
            _event({"type": "task_started", "turn_id": "turn-A"}),
            _turn_context(turn_id="turn-ignored"),
            _user("q"),
            _assistant("a"),
            _token_count(10, 1),
            _event({"type": "task_complete", "turn_id": "turn-A"}),
            _assistant("orphan"),
            _token_count(20, 2),
            _turn_context(turn_id="turn-B"),
            _assistant("b"),
            _token_count(30, 3),
        ]
        agent_steps = _agent_steps(_convert(tmp_path, records))
        assert [s["extra"].get("codex_turn_id") for s in agent_steps] == ["turn-A", None, "turn-B"]


class TestModelAndCost:
    def test_missing_model_leaves_model_name_and_cost_unset(self, tmp_path: Path) -> None:
        """No ``turn_context`` model and no ``model_name``: nothing to stamp, nothing to price."""
        records = [
            _session_meta(),
            _turn_context(model=None),
            _user("q"),
            _assistant("a"),
            _token_count(10, 2),
        ]
        trajectory = _convert(tmp_path, records)
        assert trajectory is not None
        assert "model_name" not in trajectory["agent"]
        (agent,) = _agent_steps(trajectory)
        assert "model_name" not in agent
        assert "cost_usd" not in agent["metrics"]
        assert "total_cost_usd" not in trajectory["final_metrics"]

    def test_model_name_parameter_is_harbors_self_model_name(self) -> None:
        """The parameter fills in when ``turn_context`` names no model, and prices calls.

        Domain-only: the oracle constructs ``Codex`` without a ``model_name``,
        so there is nothing to cross-check against.
        """
        records = [
            _session_meta(),
            _user("q"),
            _assistant("a"),
            _token_count(10, 2),
        ]
        trajectory = convert_codex_records(
            records, fallback_session_id="11", model_name=PRICED_MODEL
        )
        assert trajectory is not None
        assert trajectory.agent.model_name == PRICED_MODEL
        (agent,) = [s for s in trajectory.steps if s.source == "agent"]
        assert agent.model_name == PRICED_MODEL
        assert agent.metrics is not None
        assert isinstance(agent.metrics.cost_usd, float)

    def test_turn_context_model_wins_over_the_parameter(self) -> None:
        """harbor reads ``self.model_name`` only when no ``turn_context`` carries a model."""
        records = [_session_meta(), _turn_context(), _user("q"), _assistant("a")]
        trajectory = convert_codex_records(
            records, fallback_session_id="11", model_name=PRICED_MODEL
        )
        assert trajectory is not None
        assert trajectory.agent.model_name == CODEX_MODEL

    def test_unpriced_model_leaves_every_cost_none(self, tmp_path: Path) -> None:
        """A LiteLLM pricing miss on any call makes the estimated total ``None`` too."""
        records = [
            _session_meta(),
            _turn_context(model=UNPRICED_MODEL),
            _user("q"),
            _assistant("a"),
            _token_count(10, 2),
            _assistant("b"),
            _token_count(20, 3),
        ]
        trajectory = _convert(tmp_path, records)
        assert trajectory is not None
        for agent in _agent_steps(trajectory):
            assert "cost_usd" not in agent["metrics"]
        assert "total_cost_usd" not in trajectory["final_metrics"]

    def test_priced_model_sums_per_call_costs_into_the_total(self, tmp_path: Path) -> None:
        """``total_cost_usd`` is the sum of every call's LiteLLM cost when all price."""
        records = [
            _session_meta(),
            _turn_context(model=PRICED_MODEL),
            _user("q"),
            _assistant("a"),
            _token_count(1000, 20, cached=100, cache_write=50),
            _assistant("b"),
            _token_count(2000, 30),
        ]
        trajectory = _convert(tmp_path, records)
        assert trajectory is not None
        costs = [s["metrics"]["cost_usd"] for s in _agent_steps(trajectory)]
        assert all(c > 0 for c in costs)
        assert trajectory["final_metrics"]["total_cost_usd"] == pytest.approx(sum(costs))

    def test_info_total_cost_overrides_the_estimate_even_when_zero(self, tmp_path: Path) -> None:
        """``is None`` checks: a reported ``total_cost`` of 0 is a value, not a miss."""
        records = [
            _session_meta(),
            _turn_context(model=PRICED_MODEL),
            _user("q"),
            _assistant("a"),
            _token_count(1000, 20, info_extra={"total_cost": 0.0}),
        ]
        trajectory = _convert(tmp_path, records)
        assert trajectory is not None
        assert trajectory["final_metrics"]["total_cost_usd"] == 0.0
        (agent,) = _agent_steps(trajectory)
        assert agent["metrics"]["cost_usd"] > 0


class TestFinalMetricsAndIdentity:
    def test_final_metrics_come_from_the_last_token_count_with_totals(self, tmp_path: Path) -> None:
        """The LAST ``token_count`` carrying ``total_token_usage`` wins; a zero stays (harbor 0.28.0)."""
        records = [
            _session_meta(),
            _turn_context(),
            _user("q"),
            _assistant("a"),
            _token_count(10, 2),
            _assistant("b"),
            _token_count(
                20,
                3,
                total_override={
                    "input_tokens": 0,
                    "cached_input_tokens": 7,
                    "output_tokens": 5,
                    "reasoning_output_tokens": 1,
                    "total_tokens": 12,
                },
            ),
            _event({"type": "token_count", "info": {"last_token_usage": {}}}),
        ]
        trajectory = _convert(tmp_path, records)
        assert trajectory is not None
        final = trajectory["final_metrics"]
        assert final["total_prompt_tokens"] == 0
        assert final["total_completion_tokens"] == 5
        assert final["total_cached_tokens"] == 7
        assert final["total_steps"] == 3
        assert final["extra"]["reasoning_output_tokens"] == 1
        assert final["extra"]["total_tokens"] == 12
        assert "total_cache_write_input_tokens" not in final["extra"]
        assert final["extra"]["last_token_usage"]["input_tokens"] == 20

    def test_agent_version_falls_back_to_unknown_and_extra_keeps_present_keys(
        self, tmp_path: Path
    ) -> None:
        """``cli_version`` missing -> ``"unknown"``; only the four known keys, when not None."""
        meta = _session_meta()
        del meta["payload"]["cli_version"]
        del meta["payload"]["git"]
        meta["payload"]["instructions"] = "be terse"
        meta["payload"]["ignored_key"] = "x"
        records = [meta, _user("q")]
        trajectory = _convert(tmp_path, records)
        assert trajectory is not None
        assert trajectory["agent"] == {
            "name": "codex",
            "version": "unknown",
            "extra": {
                "originator": "codex-tui",
                "cwd": "/home/alice/proj",
                "instructions": "be terse",
            },
        }
        assert trajectory["session_id"] == CODEX_SESSION_ID

    def test_cli_version_is_the_agent_version(self, tmp_path: Path) -> None:
        trajectory = _convert(tmp_path, [_session_meta(), _user("q")])
        assert trajectory is not None
        assert trajectory["agent"]["version"] == CODEX_CLI_VERSION

    def test_no_session_meta_uses_the_file_stem(self, tmp_path: Path) -> None:
        """harbor 0.28.0 falls back to the rollout file's stem (0.24.0: the directory's name)."""
        records = [_turn_context(), _user("q"), _assistant("a")]
        rollout = write_codex_rollout(tmp_path / "sessions", records)
        ours = _convert(tmp_path, records)
        assert ours is not None
        assert ours["session_id"] == rollout.stem
        assert ours["agent"]["version"] == "unknown"
        assert "extra" not in ours["agent"]

    @pytest.mark.parametrize("thread_id", [None, "", 7, ["x"]])
    def test_a_session_meta_id_that_is_no_text_uses_the_file_stem(
        self, tmp_path: Path, thread_id: object
    ) -> None:
        """Only a non-empty string ``id`` names the session; the rest of the record still counts."""
        meta = _session_meta()
        meta["payload"]["id"] = thread_id
        rollout = write_codex_rollout(tmp_path / "sessions", [meta, _user("q")])
        ours = _convert(tmp_path, [meta, _user("q")])
        assert ours is not None
        assert ours["session_id"] == rollout.stem
        assert ours["agent"]["version"] == CODEX_CLI_VERSION

    def test_a_session_meta_payload_that_is_no_object_is_not_read(self, tmp_path: Path) -> None:
        meta = _session_meta()
        meta["payload"] = "not an object"
        ours = _convert(tmp_path, [meta, _user("q")])
        assert ours is not None
        assert ours["agent"]["version"] == "unknown"

    def test_developer_role_is_system_and_missing_role_is_user(self, tmp_path: Path) -> None:
        """Any role but ``user`` / ``assistant`` -> ``system``; no role at all -> ``user``."""
        records = [_session_meta(), _message("developer", "rules"), _message(None, "no role")]
        steps = _steps(_convert(tmp_path, records))
        assert [(s["source"], s["message"]) for s in steps] == [
            ("system", "rules"),
            ("user", "no role"),
        ]


class TestModelPerRequest:
    """harbor 0.28.0: a request is named and priced with the model in force at its first output."""

    def test_each_request_takes_its_own_turns_model(self, tmp_path: Path) -> None:
        records = [
            _session_meta(),
            _turn_context(model=PRICED_MODEL),
            _user("q"),
            _assistant("a"),
            _token_count(1000, 20),
            _turn_context(model=UNPRICED_MODEL, turn_id="turn-2"),
            _assistant("b"),
            _token_count(1000, 20),
        ]
        trajectory = _convert(tmp_path, records)
        first, second = _agent_steps(trajectory)
        assert first["model_name"] == PRICED_MODEL
        assert first["metrics"]["cost_usd"] > 0
        assert second["model_name"] == UNPRICED_MODEL
        assert "cost_usd" not in second["metrics"]
        assert trajectory is not None
        # The session is named after the model of its first output.
        assert trajectory["agent"]["model_name"] == PRICED_MODEL
        assert "total_cost_usd" not in trajectory["final_metrics"]

    def test_a_turn_context_inside_a_request_does_not_rename_it(self, tmp_path: Path) -> None:
        records = [
            _session_meta(),
            _turn_context(model=PRICED_MODEL),
            _user("q"),
            _assistant("a"),
            _turn_context(model=UNPRICED_MODEL, turn_id="turn-2"),
            _assistant("still the first request"),
            _token_count(1000, 20),
            _assistant("b"),
            _token_count(1000, 20),
        ]
        first, second = _agent_steps(_convert(tmp_path, records))
        assert first["model_name"] == PRICED_MODEL
        assert second["model_name"] == UNPRICED_MODEL

    def test_a_turn_context_before_any_output_of_the_open_request_renames_it(
        self, tmp_path: Path
    ) -> None:
        records = [
            _session_meta(),
            _turn_context(model=UNPRICED_MODEL),
            _user("q"),
            _turn_context(model=PRICED_MODEL, turn_id="turn-2"),
            _assistant("a"),
            _token_count(1000, 20),
        ]
        trajectory = _convert(tmp_path, records)
        (agent,) = _agent_steps(trajectory)
        assert agent["model_name"] == PRICED_MODEL
        assert trajectory is not None
        assert trajectory["agent"]["model_name"] == PRICED_MODEL

    def test_output_before_any_turn_context_names_no_model(self, tmp_path: Path) -> None:
        """Unknown stays unknown: the first request is not given a later turn's model."""
        records = [
            _session_meta(),
            _user("q"),
            _assistant("a"),
            _token_count(1000, 20),
            _turn_context(model=PRICED_MODEL),
            _assistant("b"),
            _token_count(1000, 20),
        ]
        trajectory = _convert(tmp_path, records)
        first, second = _agent_steps(trajectory)
        assert "model_name" not in first
        assert "cost_usd" not in first["metrics"]
        assert second["model_name"] == PRICED_MODEL
        assert trajectory is not None
        assert trajectory["agent"]["model_name"] == PRICED_MODEL
        assert "total_cost_usd" not in trajectory["final_metrics"]


def _subagent_meta(history_start: object = None, **spawn: object) -> dict[str, Any]:
    meta = _session_meta()
    meta["payload"]["source"] = {
        "subagent": {"thread_spawn": {"parent_thread_id": "parent-thread", "depth": 1, **spawn}}
    }
    if history_start is not None:
        meta["payload"]["subagent_history_start_ordinal"] = history_start
    return meta


def _numbered(meta: dict[str, Any], body: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``meta`` unnumbered, then ``body`` with ordinals 1, 2, ... as a paginated rollout has."""
    return [meta, *({**record, "ordinal": n} for n, record in enumerate(body, start=1))]


class TestInheritedHistory:
    """A forked sub-agent's rollout opens with its parent's turns; harbor 0.28.0 drops them.

    The port follows harbor (the maintainer's decision), so a session holds its
    own steps only and a parent's turns are not counted again in each child.
    """

    def _rollout(self, *, prefix_context: bool) -> list[dict[str, Any]]:
        prefix = [_user("the parent's question"), _assistant("the parent's answer")]
        if prefix_context:
            prefix.insert(0, _turn_context(model=UNPRICED_MODEL, turn_id="parent-turn"))
        own = [
            _turn_context(model=PRICED_MODEL, turn_id="child-turn"),
            _user("the child's task"),
            _assistant("the child's answer"),
            _token_count(1000, 20),
        ]
        return _numbered(_subagent_meta(len(prefix) + 1), [*prefix, *own])

    @pytest.mark.parametrize("prefix_context", [True, False])
    def test_only_the_childs_own_records_become_steps(
        self, tmp_path: Path, prefix_context: bool
    ) -> None:
        trajectory = _convert(tmp_path, self._rollout(prefix_context=prefix_context))
        assert [(s["source"], s["message"]) for s in _steps(trajectory)] == [
            ("user", "the child's task"),
            ("agent", "the child's answer"),
        ]

    @pytest.mark.parametrize("prefix_context", [True, False])
    def test_the_childs_first_request_has_the_childs_model_and_a_cost(
        self, tmp_path: Path, prefix_context: bool
    ) -> None:
        """Inherited output opens no request, whether or not the prefix carries a turn context."""
        trajectory = _convert(tmp_path, self._rollout(prefix_context=prefix_context))
        assert trajectory is not None
        (agent,) = _agent_steps(trajectory)
        assert agent["model_name"] == PRICED_MODEL
        assert agent["extra"]["api_call_id"] == "api_call_1"
        assert agent["extra"]["codex_turn_id"] == "child-turn"
        assert isinstance(agent["metrics"]["cost_usd"], float)
        assert trajectory["agent"]["model_name"] == PRICED_MODEL
        assert trajectory["final_metrics"]["total_cost_usd"] == agent["metrics"]["cost_usd"]
        assert trajectory["final_metrics"]["total_steps"] == 2

    def test_a_record_with_no_ordinal_goes_with_the_prefix(self, tmp_path: Path) -> None:
        records = self._rollout(prefix_context=False)
        records.append(_assistant("no ordinal"))
        trajectory = _convert(tmp_path, records)
        assert [s["message"] for s in _agent_steps(trajectory)] == ["the child's answer"]

    def test_a_rollout_that_is_all_prefix_converts_to_nothing(self, tmp_path: Path) -> None:
        body = [_user("the parent's question"), _assistant("the parent's answer")]
        assert _convert(tmp_path, _numbered(_subagent_meta(3), body)) is None

    @pytest.mark.parametrize(
        "meta",
        [
            pytest.param(_subagent_meta(None), id="no-marker"),
            pytest.param(_subagent_meta("3"), id="marker-is-text"),
            pytest.param(_subagent_meta(3.0), id="marker-is-a-float"),
            pytest.param(_subagent_meta(3, parent_thread_id=None), id="no-parent"),
            pytest.param({**_session_meta()}, id="not-a-subagent"),
        ],
    )
    def test_without_a_whole_number_marker_on_a_spawned_thread_nothing_is_cut(
        self, tmp_path: Path, meta: dict[str, Any]
    ) -> None:
        if "source" not in meta["payload"] or not isinstance(meta["payload"]["source"], dict):
            meta["payload"]["subagent_history_start_ordinal"] = 3
        body = [_user("first"), _assistant("second"), _user("third")]
        records = _numbered(meta, body)
        assert inherited_record_flags(records) is None
        assert own_records(records) is records
        assert [s["message"] for s in _steps(_convert(tmp_path, records))] == [
            "first",
            "second",
            "third",
        ]

    @pytest.mark.parametrize("hostile", [[], "x", 3, None, {"type": "session_meta", "payload": 4}])
    def test_the_flags_take_records_of_any_kind(self, hostile: object) -> None:
        records = [hostile, *self._rollout(prefix_context=True), hostile]
        flags = inherited_record_flags(records)
        if isinstance(hostile, dict):
            assert flags is None
        else:
            assert flags is not None
            assert flags[0] is True
            assert flags[-1] is True
            assert flags[1] is False

    def test_the_audit_names_the_loss_and_keeps_the_files_ids(self, tmp_path: Path) -> None:
        """Steps, events and attribution take the child's records; edges and the census take all."""
        records = self._rollout(prefix_context=True)
        compacted = {"timestamp": _TS, "type": "compacted", "payload": {"message": "made up"}}
        # One inherited compaction (ordinal 2) and one of the child's own (ordinal 8).
        records.insert(2, {**compacted, "ordinal": 2})
        for record in records[3:]:
            record["ordinal"] += 1
        records[0]["payload"]["subagent_history_start_ordinal"] = 5
        records.append({**compacted, "ordinal": 9})
        rollout = write_codex_rollout(tmp_path / "sessions", records)

        result, report = convert_codex_and_audit(rollout)

        assert not result.validation_errors
        trajectory = result.trajectory
        assert [s["message"] for s in trajectory["steps"]] == [
            "the child's task",
            "the child's answer",
        ]
        assert trajectory["extra"]["codex_inherited_record_count"] == 4
        assert trajectory["extra"]["codex_compaction_count"] == 1
        assert "enrichment_unattributed_steps" not in trajectory["extra"]
        assert "enrichment_leftover_messages" not in trajectory["extra"]

        edges = [json.loads(line) for line in result.edges_lines]
        assert len(edges) == len(records) == report.records_total
        by_uuid = {edge["uuid"]: edge for edge in edges}
        for step in trajectory["steps"]:
            (uuid,) = step["extra"]["source_uuids"]
            assert by_uuid[uuid]["type"] in {"user", "assistant"}
        assert trajectory["steps"][0]["extra"]["source_uuids"] == ["response_item:6"]

        events = [json.loads(line) for line in result.events_lines]
        assert [event["uuid"] for event in events if event["event_type"] == "compacted"] == [
            "compacted:9"
        ]

        assert CodexFidelityGap.INHERITED_HISTORY_DROPPED in report.gaps_observed
        assert report.records_converted == 2
        assert report.records_converted + report.records_captured + report.records_dropped == (
            report.records_total
        )

    def test_a_rollout_with_no_prefix_reports_no_such_loss(self, tmp_path: Path) -> None:
        rollout = write_codex_rollout(tmp_path / "sessions")
        result, report = convert_codex_and_audit(rollout)
        assert CodexFidelityGap.INHERITED_HISTORY_DROPPED not in report.gaps_observed
        assert "codex_inherited_record_count" not in result.trajectory.get("extra", {})


class TestSubagentNesting:
    """harbor 0.28.0 nests a child thread in its parent when it is given both; the port does not.

    One rollout is one session here, and the child names its parent in
    ``agent.extra.parent_thread_id``. The oracle stages one rollout alone, so
    this difference never reaches a parity diff; this test pins what harbor
    does with two, so a change to it is seen.
    """

    def test_harbor_nests_the_child_and_adds_its_totals(self, tmp_path: Path) -> None:
        if not harbor_has_private_api("codex"):
            pytest.skip("harbor no longer exposes codex's private converter")
        from harbor.agents.installed.codex import Codex  # type: ignore[import-untyped]

        parent_records = [
            _session_meta(),
            _turn_context(model=PRICED_MODEL),
            _user("q"),
            _assistant("a"),
            _token_count(1000, 20),
        ]
        child_meta = _subagent_meta()
        child_meta["payload"]["id"] = "child-thread"
        child_meta["payload"]["source"]["subagent"]["thread_spawn"]["parent_thread_id"] = (
            CODEX_SESSION_ID
        )
        child_records = [
            child_meta,
            _turn_context(model=PRICED_MODEL),
            _user("the child's task"),
            _assistant("the child's answer"),
            _token_count(500, 10),
        ]
        session_dir = tmp_path / "both"
        session_dir.mkdir()
        parent = session_dir / "rollout-2026-09-11T17-27-02-parent.jsonl"
        child = session_dir / "rollout-2026-09-11T17-27-03-child.jsonl"
        parent.write_text("\n".join(json.dumps(r) for r in parent_records) + "\n")
        child.write_text("\n".join(json.dumps(r) for r in child_records) + "\n")
        logs_dir = tmp_path / "logs"
        logs_dir.mkdir()

        nested = Codex(logs_dir=logs_dir)._convert_events_to_trajectory(session_dir)

        assert nested is not None
        theirs = nested.to_json_dict()
        assert theirs["session_id"] == CODEX_SESSION_ID
        (theirs_child,) = theirs["subagent_trajectories"]
        assert theirs_child["trajectory_id"] == "child-thread"
        assert theirs["final_metrics"]["total_prompt_tokens"] == 1500

        ours_parent = convert_codex_rollout(parent)
        ours_child = convert_codex_rollout(child)
        assert ours_parent is not None
        assert ours_child is not None
        assert ours_parent.subagent_trajectories is None
        assert ours_parent.final_metrics is not None
        assert ours_parent.final_metrics.total_prompt_tokens == 1000
        assert ours_child.session_id == "child-thread"
        # Each rollout alone is what the oracle compares, and there the two agree.
        assert diff_paths(harbor_codex_trajectory(child), ours_child.to_json_dict()) == []


class TestNoneAndMalformedInput:
    def test_empty_rollout_returns_none(self, tmp_path: Path) -> None:
        assert _convert(tmp_path, []) is None

    def test_rollout_with_no_step_records_returns_none(self, tmp_path: Path) -> None:
        """Metadata and token counts alone produce no step, so harbor returns ``None``."""
        assert _convert(tmp_path, [_session_meta(), _turn_context(), _token_count(1, 1)]) is None

    def test_malformed_and_blank_lines_are_skipped(self, tmp_path: Path) -> None:
        """harbor logs and drops a non-JSON line and ignores blank ones."""
        rollout = write_codex_rollout(tmp_path / "sessions", [_session_meta(), _user("q")])
        body = rollout.read_text()
        rollout.write_text(
            body
            + "\n{not json\n\n"
            + '{"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"text": "a"}]}}\n'
        )
        ours = convert_codex_rollout(rollout)
        assert ours is not None
        assert [s.source for s in ours.steps] == ["user", "agent"]
        if harbor_has_private_api("codex"):
            assert diff_paths(harbor_codex_trajectory(rollout), ours.to_json_dict()) == []

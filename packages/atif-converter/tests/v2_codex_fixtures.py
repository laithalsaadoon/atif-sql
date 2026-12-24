# SPDX-License-Identifier: Apache-2.0

"""Hand-built Codex rollouts for the ATIF v2 emitter, one per thing the emitter has to get right.

Every rollout is synthetic: the ids, paths, commands and texts are made up,
and the record shapes are the ones Codex writes (``session_meta``,
``turn_context``, ``response_item``, ``event_msg``, ``token_usage_record``,
``compacted``). :class:`Rollout` writes records the way Codex does: one
second apart, each with its ``ordinal``, a ``token_usage_record`` when a
response ends and a ``token_count`` event after it carrying the running total.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import zstandard

SESSION_ID = "0a000000-0000-7000-8000-00000000c0de"
PARENT_ID = "0a000000-0000-7000-8000-0000000000aa"
MODEL = "gpt-5.1-codex"
PROVIDER = "openai"
CLI_VERSION = "0.180.0"
TURN = "turn-1"
_START = datetime(2026, 11, 2, 10, 0, 0, tzinfo=UTC)

ENVIRONMENT_CONTEXT = "<environment_context>\n  <cwd>/work/demo</cwd>\n</environment_context>"
SCRIPT = (
    'const a = await tools.exec_command({cmd: "make test"});\n'
    'const b = await tools.exec_command({cmd: "make lint"});\n'
    'const c = await tools.mcp__docs__search({query: "retry"});\n'
    "text(a.output);"
)


def usage_block(
    input_tokens: int,
    output_tokens: int,
    *,
    cached: int = 0,
    cache_write: int | None = 0,
    reasoning: int = 0,
    exclusive: bool = False,
) -> dict[str, int]:
    """One usage block. ``exclusive`` writes ``input_tokens`` without the cache tokens, as some providers do."""
    cache = cached + (cache_write or 0)
    block = {
        "input_tokens": input_tokens,
        "cached_input_tokens": cached,
        "output_tokens": output_tokens,
        "reasoning_output_tokens": reasoning,
        "total_tokens": input_tokens + output_tokens + (cache if exclusive else 0),
    }
    if cache_write is not None:
        block["cache_write_input_tokens"] = cache_write
    return block


class Rollout:
    """A rollout under construction: records in file order."""

    def __init__(
        self,
        session_id: str = SESSION_ID,
        *,
        usage_records: bool = True,
        ordinals: bool = True,
        **meta: Any,
    ) -> None:
        self.session_id = session_id
        self.records: list[dict[str, Any]] = []
        self._usage_records = usage_records
        self._ordinals = ordinals
        self._tick = 0
        self._ids = 0
        self._total: dict[str, int] = {}
        self._last: dict[str, int] | None = None
        self.add(
            "session_meta",
            {
                "id": session_id,
                "cwd": "/work/demo",
                "originator": "codex_exec",
                "cli_version": CLI_VERSION,
                "source": "exec",
                "thread_source": "user",
                "model_provider": PROVIDER,
                "history_mode": "paginated",
                "base_instructions": {"text": "You are a coding agent."},
                "git": {
                    "commit_hash": "0123abc",
                    "branch": "main",
                    "repository_url": "https://example.com/demo.git",
                },
                **meta,
            },
        )

    # --- records --------------------------------------------------------------
    def add(self, record_type: str, payload: dict[str, Any], **top: Any) -> dict[str, Any]:
        moment = _START + timedelta(seconds=self._tick)
        record: dict[str, Any] = {
            "timestamp": moment.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "type": record_type,
            "payload": payload,
            **top,
        }
        if self._ordinals:
            record["ordinal"] = len(self.records)
        self._tick += 1
        self.records.append(record)
        return record

    def _id(self, prefix: str) -> str:
        self._ids += 1
        return f"{prefix}_{self._ids:04d}"

    def event(self, kind: str, **payload: Any) -> dict[str, Any]:
        return self.add("event_msg", {"type": kind, **payload})

    def item(self, kind: str, **payload: Any) -> dict[str, Any]:
        return self.add("response_item", {"type": kind, **payload})

    # --- a turn ---------------------------------------------------------------
    def start_turn(self, turn_id: str = TURN, **context: Any) -> None:
        self.event("task_started", turn_id=turn_id)
        self.add(
            "turn_context",
            {
                "turn_id": turn_id,
                "cwd": "/work/demo",
                "approval_policy": "on-request",
                "approvals_reviewer": "user",
                "sandbox_policy": {
                    "type": "workspace-write",
                    "network_access": False,
                    "writable_roots": ["/work/demo"],
                },
                "model": MODEL,
                "effort": "high",
                **context,
            },
        )

    def message(
        self, role: str, text: str, *, kinds: list[str] | None = None, **extra: Any
    ) -> None:
        block_type = "output_text" if role == "assistant" else "input_text"
        payload: dict[str, Any] = {
            "id": self._id("msg"),
            "role": role,
            "content": [{"type": block_type, "text": text}] if text else [],
            **extra,
        }
        if kinds is not None:
            payload["internal_chat_message_metadata_passthrough"] = {
                "turn_id": TURN,
                "content_item_kinds": kinds,
            }
        self.item("message", **payload)

    def user(self, text: str) -> None:
        self.message("user", text, kinds=["user.text"])

    def assistant(self, text: str, phase: str | None = "final_answer") -> None:
        extra: dict[str, Any] = {"phase": phase} if phase else {}
        self.message("assistant", text, **extra)

    def reasoning(self, summary: str | None = None, encrypted: str | None = "gAAAA-sealed") -> None:
        self.item(
            "reasoning",
            id=self._id("rs"),
            summary=[{"type": "summary_text", "text": summary}] if summary else [],
            **({"encrypted_content": encrypted} if encrypted else {}),
        )

    def call(self, name: str, arguments: dict[str, Any], call_id: str, **extra: Any) -> None:
        self.item(
            "function_call",
            id=self._id("fc"),
            name=name,
            arguments=json.dumps(arguments),
            call_id=call_id,
            status="completed",
            **extra,
        )

    def script(self, source: str, call_id: str, turn_id: str = TURN) -> None:
        self.item(
            "custom_tool_call",
            id=self._id("ctc"),
            name="exec",
            namespace="functions",
            input=source,
            call_id=call_id,
            status="completed",
            internal_chat_message_metadata_passthrough={"turn_id": turn_id},
        )

    def output(self, call_id: str, output: Any, *, custom: bool = False) -> None:
        self.item(
            "custom_tool_call_output" if custom else "function_call_output",
            call_id=call_id,
            output=output,
        )

    def command_item(
        self, item_id: str, command: str, exit_code: int, output: str, turn_id: str = TURN
    ) -> None:
        started = int((_START + timedelta(seconds=self._tick)).timestamp() * 1000)
        self.event(
            "item_completed",
            turn_id=turn_id,
            started_at_ms=started - 400,
            completed_at_ms=started,
            item={
                "type": "CommandExecution",
                "id": item_id,
                "command": ["/bin/bash", "-lc", command],
                "status": "completed" if exit_code == 0 else "failed",
                "exit_code": exit_code,
                "aggregated_output": output,
                "duration": {"secs": 0, "nanos": 400_000_000},
            },
        )

    def mcp_item(
        self, item_id: str, server: str, tool: str, text: str, turn_id: str = TURN
    ) -> None:
        self.event(
            "item_completed",
            turn_id=turn_id,
            item={
                "type": "McpToolCall",
                "id": item_id,
                "server": server,
                "tool": tool,
                "status": "completed",
                "arguments": {"query": "retry"},
                "result": {"content": [{"type": "text", "text": text}]},
            },
        )

    # --- usage ----------------------------------------------------------------
    def respond(self, response_id: str, usage: dict[str, int]) -> None:
        """The response ended: its ``token_usage_record``, when this rollout writes them."""
        self._last = usage
        for key, value in usage.items():
            self._total[key] = self._total.get(key, 0) + value
        if self._usage_records:
            self.add(
                "token_usage_record",
                {"response_id": response_id, "turn_id": TURN, "usage": dict(usage)},
            )

    def token_count(self, **info: Any) -> None:
        """The ``token_count`` event after a response: its usage and the running total."""
        self.event(
            "token_count",
            info={
                "total_token_usage": dict(self._total),
                "last_token_usage": dict(self._last or {}),
                "model_context_window": 258_400,
                **info,
            },
        )

    def close(self, response_id: str, usage: dict[str, int]) -> None:
        self.respond(response_id, usage)
        self.token_count()

    def complete(self, turn_id: str = TURN) -> None:
        self.event("task_complete", turn_id=turn_id)


# --- the rollouts ---------------------------------------------------------------
def plain_exchange() -> list[dict[str, Any]]:
    """A person asks, the agent runs one command and answers."""
    rollout = Rollout()
    rollout.start_turn()
    rollout.message("developer", "<permissions>sandboxed</permissions>")
    rollout.user("Run the tests.")
    rollout.reasoning()
    rollout.assistant("Running them now.", phase="commentary")
    rollout.call("exec_command", {"cmd": "make test"}, "call_test")
    rollout.respond("resp_1", usage_block(1200, 40, cached=1000, cache_write=150))
    rollout.command_item("call_test", "make test", 0, "ok\n")
    rollout.output("call_test", "Process exited with code 0\nOutput:\nok\n")
    rollout.token_count()
    rollout.assistant("All tests pass.")
    rollout.close("resp_2", usage_block(1300, 12, cached=1200, cache_write=60))
    rollout.complete()
    return rollout.records


def code_mode() -> list[dict[str, Any]]:
    """One ``exec`` script that runs two commands, the second failing, and one MCP call."""
    rollout = Rollout()
    rollout.start_turn()
    rollout.user("Check the build.")
    rollout.script(SCRIPT, "call_script")
    rollout.respond("resp_1", usage_block(900, 80, cached=600))
    rollout.command_item("exec-0001", "make test", 0, "ok\n")
    rollout.command_item("exec-0002", "make lint", 2, "E501 line too long\n")
    rollout.mcp_item("exec-0003", "docs", "search", "Retries are capped at three.")
    rollout.output(
        "call_script", [{"type": "input_text", "text": "Script completed\nok\n"}], custom=True
    )
    rollout.token_count()
    rollout.assistant("Lint fails on one line.")
    rollout.close("resp_2", usage_block(1100, 20, cached=900))
    rollout.complete()
    return rollout.records


def subagent_with_inherited_prefix() -> list[dict[str, Any]]:
    """A sub-agent's rollout: four records copied from its parent's thread, then its own turn."""
    rollout = Rollout(
        forked_from_id=PARENT_ID,
        thread_source="subagent",
        multi_agent_version="v2",
        subagent_history_start_ordinal=100,
        source={
            "subagent": {
                "thread_spawn": {
                    "parent_thread_id": PARENT_ID,
                    "depth": 1,
                    "agent_nickname": "Ada",
                    "agent_path": "/root/ada",
                    "agent_role": "worker",
                }
            }
        },
    )
    rollout.user("The parent's question, copied.")
    rollout.assistant("The parent's answer, copied.")
    rollout.call("exec_command", {"cmd": "echo parent"}, "call_parent")
    rollout.output("call_parent", "Process exited with code 0\nOutput:\nparent\n")
    for record in rollout.records[1:]:
        record["ordinal"] = 10 + record["ordinal"]
    rollout.start_turn()
    rollout.user("Count the files.")
    rollout.call("exec_command", {"cmd": "ls | wc -l"}, "call_count")
    rollout.respond("resp_1", usage_block(700, 30, cached=500))
    rollout.output("call_count", "Process exited with code 0\nOutput:\n7\n")
    rollout.token_count()
    rollout.assistant("Seven files.")
    rollout.close("resp_2", usage_block(760, 9, cached=700))
    rollout.complete()
    for record in rollout.records[5:]:
        record["ordinal"] = 100 + record["ordinal"]
    return rollout.records


def fork() -> list[dict[str, Any]]:
    """A thread forked from another by a person: not a sub-agent."""
    rollout = Rollout(forked_from_id=PARENT_ID, source="cli", originator="codex-tui")
    rollout.start_turn()
    rollout.user("Try the other approach.")
    rollout.assistant("Trying it.")
    rollout.close("resp_1", usage_block(500, 10))
    rollout.complete()
    return rollout.records


def fork_with_copied_history() -> list[dict[str, Any]]:
    """A person's fork whose rollout opens with the records copied from its parent thread."""
    rollout = Rollout(forked_from_id=PARENT_ID, source="cli", originator="codex-tui")
    rollout.add(
        "session_meta",
        {
            "id": PARENT_ID,
            "cwd": "/work/demo",
            "originator": "codex-tui",
            "cli_version": CLI_VERSION,
            "source": "cli",
            "model_provider": PROVIDER,
        },
    )
    rollout.event("thread_settings_applied", thread_id=PARENT_ID, thread_settings={"model": MODEL})
    rollout.start_turn("turn-parent")
    rollout.user("The parent's question, copied.")
    rollout.call("exec_command", {"cmd": "echo parent"}, "call_parent")
    rollout.respond("resp_parent_1", usage_block(5000, 100, cached=4000))
    rollout.output("call_parent", "Process exited with code 0\nOutput:\nparent\n")
    rollout.token_count()
    rollout.assistant("The parent's answer, copied.", phase=None)
    rollout.close("resp_parent_2", usage_block(5200, 40, cached=5000))
    rollout.event(
        "thread_settings_applied", thread_id=rollout.session_id, thread_settings={"model": MODEL}
    )
    rollout.start_turn()
    rollout.user("Try the other approach.")
    rollout.assistant("Trying it.", phase=None)
    rollout.close("resp_1", usage_block(500, 10))
    rollout.complete()
    return rollout.records


def compaction() -> list[dict[str, Any]]:
    """A turn, a compaction (the record, and the item that reports it), another turn."""
    rollout = Rollout()
    rollout.start_turn()
    rollout.user("Summarize the module.")
    rollout.assistant("It parses rollouts.")
    rollout.close("resp_1", usage_block(5000, 20, cached=4000))
    rollout.complete()
    rollout.add(
        "compacted",
        {
            "message": "The user asked for a summary of the module; it parses rollouts.",
            "replacement_history": [{"type": "message", "role": "user", "content": []}],
            "window_number": 2,
            "window_id": "window-2",
            "compaction_response_id": "resp_compact",
        },
    )
    rollout.event("item_completed", turn_id=TURN, item={"type": "ContextCompaction", "id": "cc_1"})
    rollout.start_turn("turn-2")
    rollout.user("And its tests?")
    rollout.assistant("They cover the parser.")
    rollout.close("resp_2", usage_block(800, 15, cached=300))
    rollout.complete("turn-2")
    return rollout.records


def repeated_call_id() -> list[dict[str, Any]]:
    """Three calls on two ``call_id`` values: a rollout can use one id for more than one call."""
    rollout = Rollout(usage_records=False, ordinals=False)
    rollout.start_turn()
    rollout.user("List, then list again.")
    for step, (call_id, command) in enumerate(
        [("call_a", "ls"), ("call_a", "ls -a"), ("call_b", "pwd")]
    ):
        rollout.call("exec_command", {"cmd": command}, call_id)
        rollout.output(call_id, f"Process exited with code 0\nOutput:\nrun {step}\n")
        rollout.close(f"unused_{step}", usage_block(300 + step, 5))
    rollout.assistant("Done.", phase=None)
    rollout.close("unused_3", usage_block(310, 4))
    rollout.complete()
    return rollout.records


def injected_context_and_empty_message() -> list[dict[str, Any]]:
    """Harness-written ``user`` messages beside a typed one, and an assistant message with no text."""
    rollout = Rollout()
    rollout.start_turn()
    rollout.message("user", ENVIRONMENT_CONTEXT)
    rollout.message(
        "user",
        "Keep working toward the goal.",
        kinds=["goal.internal_context"],
    )
    rollout.user("Fix the flaky test.")
    rollout.message("assistant", "")
    rollout.close("resp_1", usage_block(400, 6))
    rollout.assistant("Fixed it.")
    rollout.close("resp_2", usage_block(450, 8, cached=400))
    rollout.complete()
    return rollout.records


def approval() -> list[dict[str, Any]]:
    """Two commands that needed approval: one request with no recorded answer, one that was denied."""
    rollout = Rollout()
    rollout.start_turn()
    rollout.user("Deploy it.")
    rollout.call("exec_command", {"cmd": "make deploy"}, "call_deploy")
    rollout.call("exec_command", {"cmd": "rm -rf build"}, "call_clean")
    rollout.respond("resp_1", usage_block(600, 25))
    rollout.event(
        "exec_approval_request",
        call_id="call_deploy",
        command=["make", "deploy"],
        reason="writes outside the workspace",
    )
    rollout.output("call_deploy", "Process exited with code 0\nOutput:\ndeployed\n")
    rollout.event(
        "exec_approval_request",
        call_id="call_clean",
        command=["rm", "-rf", "build"],
        decision="denied",
    )
    rollout.output("call_clean", "exec_command failed: rejected by user")
    rollout.token_count()
    rollout.assistant("Deployed; the cleanup was not allowed.")
    rollout.close("resp_2", usage_block(700, 14))
    rollout.complete()
    return rollout.records


def reasoning() -> list[dict[str, Any]]:
    """A summarized reasoning item, then an encrypted one, before the answer."""
    rollout = Rollout()
    rollout.start_turn()
    rollout.user("Why is it slow?")
    rollout.reasoning(summary="The loop is quadratic.")
    rollout.reasoning()
    rollout.assistant("The loop is quadratic.")
    rollout.close("resp_1", usage_block(500, 300, reasoning=250))
    rollout.complete()
    return rollout.records


def rollback() -> list[dict[str, Any]]:
    """Two turns, the second undone, and a new second turn."""
    rollout = Rollout()
    rollout.start_turn()
    rollout.user("Name the function.")
    rollout.assistant("Call it parse.")
    rollout.close("resp_1", usage_block(300, 5))
    rollout.complete()
    rollout.start_turn("turn-2")
    rollout.user("Now delete it.")
    rollout.assistant("Deleted.")
    rollout.close("resp_2", usage_block(320, 4))
    rollout.complete("turn-2")
    rollout.event("thread_rolled_back", num_turns=1)
    rollout.start_turn("turn-3")
    rollout.user("Now rename it.")
    rollout.assistant("Renamed.")
    rollout.close("resp_3", usage_block(330, 6))
    rollout.complete("turn-3")
    return rollout.records


def exclusive_input_tokens() -> list[dict[str, Any]]:
    """Two calls on a provider whose ``input_tokens`` leaves the cache tokens out."""
    rollout = Rollout(model_provider="relay")
    rollout.start_turn()
    rollout.user("Read the file.")
    rollout.call("exec_command", {"cmd": "cat notes.txt"}, "call_read")
    rollout.respond("resp_1", usage_block(2, 30, cache_write=10_000, exclusive=True))
    rollout.output("call_read", "Process exited with code 0\nOutput:\nnotes\n")
    rollout.token_count()
    rollout.assistant("It holds notes.")
    rollout.close("resp_2", usage_block(2, 10, cached=10_000, cache_write=100, exclusive=True))
    rollout.complete()
    return rollout.records


def response_without_items() -> list[dict[str, Any]]:
    """A rollout with ``token_count`` events only, whose first response holds no item a step is made of.

    Then a stream error and a compaction, and a second turn: three steps no
    reading of the rollout as one transcript has, between steps it has.
    """
    rollout = Rollout(usage_records=False)
    rollout.start_turn()
    rollout.user("Find the tool.")
    rollout.item("tool_search_call", call_id="call_search", status="completed")
    rollout.close("unused", usage_block(1000, 50))
    rollout.event("error", message="stream disconnected")
    rollout.add("compacted", {"message": "The tool was looked up.", "replacement_history": []})
    rollout.complete()
    rollout.start_turn("turn-2")
    rollout.user("Which one is it?")
    rollout.assistant("The search tool.")
    rollout.close("unused", usage_block(1100, 10))
    rollout.complete("turn-2")
    return rollout.records


def reasoning_outside_output() -> list[dict[str, Any]]:
    """Two calls whose usage blocks count the reasoning tokens outside ``output_tokens``.

    The first block's own total says so. The second states no total, and
    its ``output_tokens`` is smaller than the reasoning it would have to hold.
    """
    rollout = Rollout()
    rollout.start_turn()
    rollout.user("Think it through.")
    rollout.reasoning(summary="Thinking.")
    rollout.assistant("Done.")
    outside = {
        "input_tokens": 100,
        "cached_input_tokens": 0,
        "output_tokens": 20,
        "reasoning_output_tokens": 300,
    }
    rollout.close("resp_1", {**outside, "total_tokens": 420})
    rollout.complete()
    rollout.start_turn("turn-2")
    rollout.user("Once more.")
    rollout.reasoning(summary="Thinking again.")
    rollout.assistant("Done again.")
    rollout.close("resp_2", dict(outside))
    rollout.complete("turn-2")
    return rollout.records


#: A small PNG in base64: the stand-in a record holds where Codex stored the image elsewhere.
STAND_IN_PNG = "iVBORw0KGgoAAAANSUhEUgAAAAYAAAACCAIAAAD0PzoJAAAADklEQVR42mOIwgAMmEIA8J4MqZBJPyIAAAAASUVORK5CYII="


def stored_image(
    pointer: str,
    digit: str,
    *,
    prefix: str = "data:image/png;base64,",
    dimensions: tuple[int, int] | None = (8, 8),
) -> dict[str, Any]:
    """One entry of a line's ``images`` list: where the image was, and what Codex kept of it."""
    entry: dict[str, Any] = {"pointer": pointer, "digest": digit * 64, "prefix": prefix}
    if dimensions is not None:
        entry["dimensions"] = list(dimensions)
    return entry


def stored_images() -> list[dict[str, Any]]:
    """A prompt with an image attached and an image the agent drew, both kept in Codex's image store.

    Each record holds a stand-in picture where its image was, and its line
    lists the stored image under ``images``, beside ``payload``.
    """
    rollout = Rollout()
    rollout.start_turn()
    rollout.add(
        "response_item",
        {
            "type": "message",
            "id": "msg_image",
            "role": "user",
            "content": [
                {"type": "input_text", "text": '<image name=[Image #1] path="swatch.png">'},
                {
                    "type": "input_image",
                    "image_url": f"data:image/png;base64,{STAND_IN_PNG}",
                    "detail": "high",
                },
                {"type": "input_text", "text": "</image>"},
                {"type": "input_text", "text": "Say which color the swatch is, then draw one."},
            ],
        },
        images=[stored_image("/payload/content/1/image_url", "a")],
    )
    rollout.add(
        "event_msg",
        {
            "type": "item_completed",
            "turn_id": TURN,
            "item": {
                "type": "ImageGeneration",
                "id": "ig_0001",
                "status": "completed",
                "result": STAND_IN_PNG,
            },
        },
        images=[stored_image("/payload/item/result", "b", prefix="", dimensions=None)],
    )
    rollout.assistant("The swatch is a flat blue, and a second one like it is drawn.")
    rollout.close("resp_1", usage_block(700, 14))
    rollout.complete()
    return rollout.records


#: Every rollout, by name.
ROLLOUTS: dict[str, Callable[[], list[dict[str, Any]]]] = {
    "plain_exchange": plain_exchange,
    "code_mode": code_mode,
    "subagent_with_inherited_prefix": subagent_with_inherited_prefix,
    "fork": fork,
    "fork_with_copied_history": fork_with_copied_history,
    "compaction": compaction,
    "repeated_call_id": repeated_call_id,
    "injected_context_and_empty_message": injected_context_and_empty_message,
    "approval": approval,
    "reasoning": reasoning,
    "rollback": rollback,
    "exclusive_input_tokens": exclusive_input_tokens,
    "response_without_items": response_without_items,
    "reasoning_outside_output": reasoning_outside_output,
    "stored_images": stored_images,
}


def rollout_name(session_id: str = SESSION_ID) -> str:
    """A rollout's file name, in Codex's own shape."""
    return f"rollout-2026-11-02T10-00-00-{session_id}.jsonl"


def rollout_bytes(records: list[dict[str, Any]]) -> bytes:
    return "".join(json.dumps(record) + "\n" for record in records).encode()


def write_rollout(
    directory: Path, records: list[dict[str, Any]], *, compressed: bool = False
) -> Path:
    """Write ``records`` as a rollout file under ``directory``, plain or as Codex stores a cold one."""
    directory.mkdir(parents=True, exist_ok=True)
    data = rollout_bytes(records)
    if not compressed:
        path = directory / rollout_name()
        path.write_bytes(data)
        return path
    path = directory / f"{rollout_name()}.zst"
    path.write_bytes(zstandard.ZstdCompressor(level=3).compress(data))
    return path


# --- reading what the emitter wrote ----------------------------------------------
class Document:
    """A trajectories document, read back: its trajectories and each one's steps, in file order."""

    def __init__(self, data: bytes) -> None:
        self.records: list[dict[str, Any]] = [json.loads(line) for line in data.splitlines()]
        self.trajectories: dict[str, dict[str, Any]] = {}
        self.steps: dict[str, list[dict[str, Any]]] = {}
        for record in self.records:
            if record["type"] == "trajectory":
                self.trajectories[record["trajectory_id"]] = record["trajectory"]
                self.steps.setdefault(record["trajectory_id"], [])
            elif record["type"] == "step":
                self.steps.setdefault(record["trajectory_id"], []).append(record["step"])

    @property
    def root(self) -> dict[str, Any]:
        """The rollout's own trajectory."""
        return self.trajectories[SESSION_ID]

    @property
    def root_steps(self) -> list[dict[str, Any]]:
        return self.steps[SESSION_ID]

    @property
    def session(self) -> dict[str, Any]:
        """The document's one session record."""
        (session,) = (record["session"] for record in self.records if record["type"] == "session")
        return session

    def all_steps(self) -> list[dict[str, Any]]:
        return [step for steps in self.steps.values() for step in steps]

    def actions(self, trajectory_id: str | None = None) -> list[dict[str, Any]]:
        steps = self.all_steps() if trajectory_id is None else self.steps[trajectory_id]
        return [action for step in steps for action in step.get("actions", [])]

    def action(self, action_id: str) -> dict[str, Any]:
        return next(action for action in self.actions() if action["action_id"] == action_id)


def step_text(step: dict[str, Any]) -> str:
    """The text parts of a step, joined."""
    parts: list[str] = [str(part.get("text", "")) for part in step.get("content", [])]
    return "".join(parts)

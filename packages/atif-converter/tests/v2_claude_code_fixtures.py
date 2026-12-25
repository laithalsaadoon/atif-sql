# SPDX-License-Identifier: Apache-2.0

"""Small hand-built Claude Code sessions for the ATIF v2 emitter's tests.

Every session here is synthetic: the record layouts are the ones Claude Code
writes, the content is made up. A :class:`Session` is written to disk under
the names Claude Code uses (``<session id>.jsonl``, and
``<session id>/subagents/agent-<id>.jsonl`` with its ``.meta.json`` beside
it), because both the emitter and the official ``claude-code`` adapter read
files, and the official one tells a subagent by its ``agent-`` file name.

:data:`FIXTURES` names each builder by the shape it covers.
"""

from __future__ import annotations

import base64
import json
import struct
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import EllipsisType
from typing import Any

SESSION_ID = "5e551000-0000-4000-8000-0000000000c1"
MODEL = "claude-sonnet-4-5"
CWD = "/work/repo"

type Record = dict[str, Any]


def at(second: int, millisecond: int = 0) -> str:
    """A timestamp ``second`` seconds (and ``millisecond`` ms) into the fixture's minute."""
    return f"2026-11-02T10:{second // 60:02d}:{second % 60:02d}.{millisecond:03d}Z"


def png_bytes(width: int, height: int) -> bytes:
    """A real, minimal RGB PNG of ``width`` x ``height`` black pixels."""

    def chunk(kind: bytes, body: bytes) -> bytes:
        return (
            struct.pack(">I", len(body))
            + kind
            + body
            + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\x00\x00\x00" * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


PASTED_PNG = png_bytes(5, 4)
READ_PNG = png_bytes(3, 2)


def image_block(data: bytes) -> Record:
    """An inline base64 image block."""
    return {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": "image/png",
            "data": base64.b64encode(data).decode("ascii"),
        },
    }


def usage(
    fresh: int = 10, output: int = 5, *, read: int = 100, write: int = 20, thinking: int = 0
) -> Record:
    """An Anthropic ``usage`` object."""
    return {
        "input_tokens": fresh,
        "output_tokens": output,
        "cache_read_input_tokens": read,
        "cache_creation_input_tokens": write,
        "cache_creation": {"ephemeral_5m_input_tokens": write, "ephemeral_1h_input_tokens": 0},
        "service_tier": "standard",
        "output_tokens_details": {"thinking_tokens": thinking},
    }


def text(value: str) -> Record:
    return {"type": "text", "text": value}


def thinking(value: str, signature: str = "c2lnbmF0dXJl") -> Record:
    return {"type": "thinking", "thinking": value, "signature": signature}


def tool_use(call_id: str, name: str = "Bash", **arguments: Any) -> Record:
    return {"type": "tool_use", "id": call_id, "name": name, "input": arguments}


def tool_result(call_id: str, content: Any = "ok", *, is_error: bool | None = None) -> Record:
    block: Record = {"type": "tool_result", "tool_use_id": call_id, "content": content}
    if is_error is not None:
        block["is_error"] = is_error
    return block


@dataclass(slots=True)
class Log:
    """One transcript being written: each record continues from the one before unless told otherwise."""

    session_id: str = SESSION_ID
    agent_id: str | None = None
    records: list[Record] = field(default_factory=list[Record])
    last: str | None = None

    def _envelope(
        self, kind: str, uuid: str, second: int, parent: str | EllipsisType | None, ms: int
    ) -> Record:
        record: Record = {
            "type": kind,
            "uuid": uuid,
            "parentUuid": self.last if parent is Ellipsis else parent,
            "sessionId": self.session_id,
            "timestamp": at(second, ms),
            "cwd": CWD,
            "gitBranch": "main",
            "version": "2.1.300",
            "userType": "external",
            "isSidechain": self.agent_id is not None,
        }
        if self.agent_id is not None:
            record["agentId"] = self.agent_id
        self.last = uuid
        return record

    def add(self, record: Record) -> Record:
        """Append a record built elsewhere (a copy, a bookkeeping record)."""
        self.records.append(record)
        return record

    def user(
        self,
        uuid: str,
        second: int,
        content: Any,
        *,
        parent: str | EllipsisType | None = Ellipsis,
        ms: int = 0,
        **extra: Any,
    ) -> Record:
        """A user record: a prompt (a string or blocks) or tool results."""
        record = self._envelope("user", uuid, second, parent, ms)
        record["message"] = {"role": "user", "content": content}
        record.update(extra)
        return self.add(record)

    def assistant(
        self,
        uuid: str,
        second: int,
        blocks: list[Record],
        *,
        message_id: str,
        parent: str | EllipsisType | None = Ellipsis,
        stop: str | None = "end_turn",
        tokens: Record | None = None,
        model: str = MODEL,
        ms: int = 0,
        **extra: Any,
    ) -> Record:
        """An assistant record: one part of the response ``message_id``."""
        record = self._envelope("assistant", uuid, second, parent, ms)
        record["requestId"] = f"req_{message_id}"
        record["message"] = {
            "id": message_id,
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": blocks,
            "stop_reason": stop,
            "stop_sequence": None,
            "usage": usage() if tokens is None else tokens,
        }
        record.update(extra)
        return self.add(record)

    def system(
        self,
        uuid: str,
        second: int,
        subtype: str,
        *,
        parent: str | EllipsisType | None = Ellipsis,
        ms: int = 0,
        **extra: Any,
    ) -> Record:
        """A ``system`` record of ``subtype``."""
        record = self._envelope("system", uuid, second, parent, ms)
        record["subtype"] = subtype
        record.update(extra)
        return self.add(record)


@dataclass(slots=True)
class Session:
    """A session's files: the main transcript, the subagent transcripts and their sidecars."""

    main: list[Record]
    #: Path under the session's side directory -> the transcript's records.
    side: dict[str, list[Record]] = field(default_factory=dict[str, list[Record]])
    #: Path under the session's side directory -> the sidecar's JSON.
    sidecars: dict[str, Record] = field(default_factory=dict[str, Record])
    session_id: str = SESSION_ID

    def write(self, root: Path) -> Path:
        """Write the session under ``root`` as Claude Code lays it out; the main transcript's path."""
        project = root / "projects" / "-work-repo"
        project.mkdir(parents=True, exist_ok=True)
        main = project / f"{self.session_id}.jsonl"
        _write_jsonl(main, self.main)
        for name, records in self.side.items():
            _write_jsonl(project / self.session_id / name, records)
        for name, sidecar in self.sidecars.items():
            path = project / self.session_id / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(sidecar), encoding="utf-8")
        return main

    def tool_use_ids(self) -> set[str]:
        """Every ``tool_use`` id an assistant record of any transcript declares."""
        ids: set[str] = set()
        for records in (self.main, *self.side.values()):
            for record in records:
                message = record.get("message")
                content = message.get("content") if isinstance(message, dict) else None
                if record.get("type") != "assistant" or not isinstance(content, list):
                    continue
                ids.update(
                    block["id"]
                    for block in content
                    if isinstance(block, dict) and block.get("type") == "tool_use"
                )
        return ids


def _write_jsonl(path: Path, records: list[Record]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = (json.dumps(record, ensure_ascii=False) for record in records)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def subagent_path(agent_id: str) -> str:
    return f"subagents/agent-{agent_id}.jsonl"


def sidecar_path(agent_id: str) -> str:
    return f"subagents/agent-{agent_id}.meta.json"


# --------------------------------------------------------------------------- sessions


def plain_exchange() -> Session:
    """A prompt, a response that thinks and runs one command, the result, the answer."""
    log = Log()
    log.user("u1", 1, "run the tests", permissionMode="default")
    log.assistant(
        "a1",
        2,
        [
            thinking("plan the run"),
            text("Running them."),
            tool_use("toolu_1", command="pytest -q"),
        ],
        message_id="msg_1",
        stop="tool_use",
        tokens=usage(10, 50, thinking=30),
        effort="high",
    )
    log.user(
        "r1",
        4,
        [tool_result("toolu_1", "2 passed", is_error=False)],
        toolUseResult={"stdout": "2 passed", "stderr": "", "interrupted": False},
        permissionDecision={"decision": "accept", "source": "config", "reasonType": "mode"},
    )
    log.assistant("a2", 5, [text("Both tests pass.")], message_id="msg_2", tokens=usage(7, 9))
    log.add({"type": "cost-state", "sessionId": SESSION_ID, "totalCostUSD": 0.25})
    return Session(main=log.records)


def split_response() -> Session:
    """One response over four records with two parallel calls; the results come back out of order."""
    log = Log()
    log.user("u1", 1, "look at both files")
    first = usage(10, 5)
    last = usage(10, 60, thinking=12)
    log.assistant("a1", 2, [thinking("two reads")], message_id="msg_1", stop=None, tokens=first)
    log.assistant("a2", 2, [text("Reading.")], message_id="msg_1", stop=None, tokens=first, ms=100)
    log.assistant(
        "a3",
        2,
        [tool_use("toolu_a", "Read", file_path="a.py")],
        message_id="msg_1",
        stop=None,
        tokens=first,
        ms=200,
    )
    log.assistant(
        "a4",
        2,
        [tool_use("toolu_b", "Read", file_path="b.py")],
        message_id="msg_1",
        stop="tool_use",
        tokens=last,
        ms=300,
    )
    log.user("r_b", 3, [tool_result("toolu_b", "b body")], parent="a4")
    log.user("r_a", 4, [tool_result("toolu_a", "a body")], parent="a3")
    log.assistant("a5", 5, [text("Both read.")], message_id="msg_2", parent="r_b")
    return Session(main=log.records)


def _agent_call(log: Log, uuid: str, second: int, call_id: str, message_id: str) -> None:
    log.assistant(
        uuid,
        second,
        [tool_use(call_id, "Agent", subagent_type="general-purpose", prompt="survey the repo")],
        message_id=message_id,
        stop="tool_use",
    )


def _agent_result(log: Log, uuid: str, second: int, call_id: str, agent_id: str) -> None:
    log.user(
        uuid,
        second,
        [tool_result(call_id, "survey done")],
        toolUseResult={"agentId": agent_id, "status": "completed", "prompt": "survey the repo"},
    )


def subagent_with_sidecar() -> Session:
    """The main thread spawns one subagent; its sidecar names the spawning call."""
    log = Log()
    log.user("u1", 1, "survey the repo")
    _agent_call(log, "a1", 2, "toolu_spawn", "msg_1")
    _agent_result(log, "r1", 9, "toolu_spawn", "aaa")
    log.assistant("a2", 10, [text("Surveyed.")], message_id="msg_2")

    sub = Log(agent_id="aaa")
    sub.user("s_u1", 3, "survey the repo", parent=None)
    sub.assistant(
        "s_a1",
        4,
        [tool_use("toolu_ls", command="ls")],
        message_id="msg_s1",
        stop="tool_use",
        model="claude-haiku-4-5",
    )
    sub.user("s_r1", 5, [tool_result("toolu_ls", "README.md")])
    sub.assistant("s_a2", 6, [text("One file.")], message_id="msg_s2", model="claude-haiku-4-5")
    return Session(
        main=log.records,
        side={subagent_path("aaa"): sub.records},
        sidecars={
            sidecar_path("aaa"): {
                "agentType": "general-purpose",
                "description": "survey",
                "toolUseId": "toolu_spawn",
                "spawnDepth": 1,
            }
        },
    )


def nested_subagent() -> Session:
    """A subagent spawns a subagent: the inner one's spawning call is in the outer one's transcript."""
    session = subagent_with_sidecar()
    outer = Log(agent_id="aaa")
    outer.records = session.side[subagent_path("aaa")][:3]
    outer.last = "s_r1"
    _agent_call(outer, "s_a2", 6, "toolu_inner", "msg_s2")
    _agent_result(outer, "s_r2", 8, "toolu_inner", "bbb")
    outer.assistant("s_a3", 9, [text("Delegated.")], message_id="msg_s3")
    inner = Log(agent_id="bbb")
    inner.user("i_u1", 6, "count the files", parent=None, ms=500)
    inner.assistant("i_a1", 7, [text("One.")], message_id="msg_i1")
    session.side[subagent_path("aaa")] = outer.records
    session.side[subagent_path("bbb")] = inner.records
    # The inner sidecar carries no toolUseId: the link comes from the spawn result.
    session.sidecars[sidecar_path("bbb")] = {
        "agentType": "general-purpose",
        "parentAgentId": "aaa",
        "spawnDepth": 2,
    }
    return session


def copied_history() -> Session:
    """A fork: the child's transcript starts with a copy of its parent's records, the spawn included."""
    session = subagent_with_sidecar()
    parent = Log(agent_id="aaa")
    parent.records = session.side[subagent_path("aaa")][:3]
    parent.last = "s_r1"
    _agent_call(parent, "s_a2", 6, "toolu_fork", "msg_s2")
    _agent_result(parent, "s_r2", 9, "toolu_fork", "fff")
    parent.assistant("s_a3", 10, [text("Fork done.")], message_id="msg_s3")
    fork = Log(agent_id="fff")
    for record in parent.records[:4]:
        fork.add({**record, "agentId": "fff"})
    fork.last = "s_a2"
    fork.user("f_r0", 6, [tool_result("toolu_fork", "Fork started")], ms=500)
    fork.assistant("f_a1", 7, [text("Forked work.")], message_id="msg_f1")
    session.side[subagent_path("aaa")] = parent.records
    session.side[subagent_path("fff")] = fork.records
    session.sidecars[sidecar_path("fff")] = {
        "agentType": "fork",
        "isFork": True,
        "parentAgentId": "aaa",
        "toolUseId": "toolu_fork",
        "spawnDepth": 2,
    }
    return session


def rewind() -> Session:
    """The user goes back to an earlier answer and asks something else: two prompts under one parent."""
    log = Log()
    log.user("u1", 1, "first question")
    log.assistant("a1", 2, [text("first answer")], message_id="msg_1")
    log.user("u2", 3, "second question")
    log.assistant("a2", 4, [text("second answer")], message_id="msg_2")
    log.user("u3", 5, "a different second question", parent="a1")
    log.assistant("a3", 6, [text("the other answer")], message_id="msg_3")
    return Session(main=log.records)


def retry() -> Session:
    """A response is thrown away and asked for again: two responses under one prompt."""
    log = Log()
    log.user("u1", 1, "answer me")
    log.assistant("a1", 2, [text("a first try")], message_id="msg_1", stop=None)
    log.assistant("a2", 3, [text("the kept answer")], message_id="msg_2", parent="u1")
    return Session(main=log.records)


def compaction() -> Session:
    """A compaction whose summary record is stamped 1 ms before the boundary it follows."""
    log = Log()
    log.user("u1", 1, "long task")
    log.assistant("a1", 2, [text("working")], message_id="msg_1")
    log.system(
        "b1",
        3,
        "compact_boundary",
        parent=None,
        ms=2,
        logicalParentUuid="a1",
        content="Conversation compacted",
        compactMetadata={"trigger": "auto", "preTokens": 1000, "postTokens": 100, "durationMs": 9},
    )
    log.add({"type": "attachment", "uuid": "att1", "parentUuid": "b1", "attachment": {}})
    log.user(
        "s1",
        3,
        "Summary: the task so far.",
        parent="b1",
        ms=1,
        isCompactSummary=True,
        isVisibleInTranscriptOnly=True,
    )
    log.assistant("a2", 4, [text("continuing")], message_id="msg_2")
    return Session(main=log.records)


def meta_and_origin() -> Session:
    """User records nobody typed: a harness reminder, a coordinator's message, a task notice."""
    log = Log()
    log.user("u1", 1, "start", origin={"kind": "human"})
    log.user("m1", 2, "<system-reminder>be brief</system-reminder>", isMeta=True)
    log.user(
        "m2", 3, "coordinator says go", isMeta=True, origin={"kind": "coordinator", "name": "lead"}
    )
    log.assistant("a1", 4, [text("going")], message_id="msg_1")
    log.user(
        "n1", 5, "<task-notification>done</task-notification>", origin={"kind": "task-notification"}
    )
    log.assistant("a2", 6, [text("noted")], message_id="msg_2")
    return Session(main=log.records)


def api_error() -> Session:
    """An API error the harness retried, then one it gave up on and wrote as a synthetic message."""
    log = Log()
    log.user("u1", 1, "do it")
    log.system(
        "e1",
        2,
        "api_error",
        level="error",
        error={"message": "Overloaded", "status": 529, "formatted": "529 Overloaded"},
        retryAttempt=1,
        maxRetries=10,
        retryInMs=500,
    )
    log.assistant("a1", 4, [text("done after a retry")], message_id="msg_1")
    log.user("u2", 5, "again")
    log.assistant(
        "x1",
        6,
        [text("API Error: 500 internal error")],
        message_id="synthetic-1",
        model="<synthetic>",
        stop="stop_sequence",
        tokens=usage(0, 0, read=0, write=0),
        isApiErrorMessage=True,
        error="server_error",
    )
    return Session(main=log.records)


def approval_and_rejection() -> Session:
    """Two calls: one a permission mode let through, one a hook refused."""
    log = Log()
    log.user("u1", 1, "edit and push")
    log.assistant(
        "a1",
        2,
        [tool_use("toolu_ok", "Edit", file_path="a.py"), tool_use("toolu_no", command="git push")],
        message_id="msg_1",
        stop="tool_use",
    )
    log.user(
        "r_ok",
        3,
        [tool_result("toolu_ok", "edited", is_error=False)],
        permissionDecision={"decision": "accept", "source": "config", "reasonType": "mode"},
    )
    log.user(
        "r_no",
        4,
        [tool_result("toolu_no", "Blocked by hook", is_error=True)],
        parent="a1",
        permissionDecision={
            "decision": "reject",
            "source": "hook",
            "reasonType": "hook",
            "reasonCode": "hook:PreToolUse",
        },
    )
    log.assistant("a2", 5, [text("Edited; the push was refused.")], message_id="msg_2")
    return Session(main=log.records)


def images() -> Session:
    """A pasted image beside text, and a ``Read`` that returns an image twice (block and harness copy)."""
    log = Log()
    log.user("u1", 1, [text("what is this?"), image_block(PASTED_PNG)])
    log.assistant(
        "a1",
        2,
        [tool_use("toolu_read", "Read", file_path="shot.png")],
        message_id="msg_1",
        stop="tool_use",
    )
    log.user(
        "r1",
        3,
        [tool_result("toolu_read", [image_block(READ_PNG)])],
        toolUseResult={
            "type": "image",
            "file": {"base64": base64.b64encode(READ_PNG).decode("ascii"), "type": "image/png"},
        },
    )
    log.assistant("a2", 4, [text("Two black rectangles.")], message_id="msg_2")
    return Session(main=log.records)


def orphan_result() -> Session:
    """A tool result whose call is not in the log, a call with no result, a second result for one call."""
    log = Log()
    log.user("u1", 1, "carry on")
    log.user("r0", 2, [tool_result("toolu_gone", "output of a lost call")])
    log.assistant(
        "a1",
        3,
        [tool_use("toolu_1", command="true"), tool_use("toolu_never", command="sleep 9")],
        message_id="msg_1",
        stop="tool_use",
    )
    log.user("r1", 4, [tool_result("toolu_1", "first")])
    log.user("r1_again", 5, [tool_result("toolu_1", "second")])
    log.assistant("a2", 6, [text("done")], message_id="msg_2")
    return Session(main=log.records)


def synthetic_response() -> Session:
    """An interruption: the harness's notice, then its own synthetic assistant message."""
    log = Log()
    log.user("u1", 1, "start something long")
    log.assistant("a1", 2, [tool_use("toolu_1", command="sleep 60")], message_id="msg_1", stop=None)
    log.user(
        "r1",
        3,
        [tool_result("toolu_1", "The user doesn't want to proceed", is_error=True)],
        toolUseResult="User rejected tool use",
    )
    log.user("i1", 3, [text("[Request interrupted by user for tool use]")], ms=1)
    log.assistant(
        "x1",
        3,
        [text("No response requested.")],
        message_id="synthetic-2",
        model="<synthetic>",
        stop="stop_sequence",
        tokens=usage(0, 0, read=0, write=0),
        ms=2,
    )
    return Session(main=log.records)


def line_separator_in_input() -> Session:
    """A call whose input holds U+2028 and U+2029, which a JSON line may carry unescaped."""
    log = Log()
    log.user("u1", 1, "write the note")
    log.assistant(
        "a1",
        2,
        [tool_use("toolu_sep", "Write", file_path="note.txt", content="one\u2028two\u2029three")],
        message_id="msg_1",
        stop="tool_use",
    )
    log.user("r1", 3, [tool_result("toolu_sep", "wrote the note")])
    log.assistant("a2", 4, [text("Written.")], message_id="msg_2")
    return Session(main=log.records)


def repeated_uuid() -> Session:
    """The same record written twice, and a later record that reuses an earlier ``uuid``."""
    log = Log()
    log.user("u1", 1, "go")
    log.assistant(
        "a1", 2, [tool_use("toolu_1", command="true")], message_id="msg_1", stop="tool_use"
    )
    log.add(dict(log.records[-1]))
    log.user("r1", 3, [tool_result("toolu_1", "ok")])
    log.user("u1", 4, "a second record under the first one's uuid", parent="r1")
    log.assistant("a2", 5, [text("done")], message_id="msg_2", parent="r1")
    return Session(main=log.records)


def workflow_run() -> Session:
    """A ``Workflow`` call starts a run; the run's agent has no sidecar link, only its directory."""
    log = Log()
    log.user("u1", 1, "run the workflow")
    log.assistant(
        "a1",
        2,
        [tool_use("toolu_wf", "Workflow", script="review.js")],
        message_id="msg_1",
        stop="tool_use",
    )
    log.user(
        "r1",
        9,
        [tool_result("toolu_wf", "run finished")],
        toolUseResult={"runId": "run1", "status": "completed", "workflowName": "review"},
    )
    log.assistant("a2", 10, [text("Reviewed.")], message_id="msg_2")
    worker = Log(agent_id="w1")
    worker.user("w_u1", 3, "review the diff", parent=None)
    worker.assistant("w_a1", 4, [text("Looks fine.")], message_id="msg_w1")
    return Session(
        main=log.records,
        side={
            "subagents/workflows/wf_run1/agent-w1.jsonl": worker.records,
            "subagents/workflows/wf_run1/journal.jsonl": [
                {"type": "started", "agentId": "w1", "key": "k"},
                {"type": "result", "agentId": "w1", "key": "k", "result": "ok"},
            ],
        },
        sidecars={
            "subagents/workflows/wf_run1/agent-w1.meta.json": {
                "agentType": "workflow-subagent",
                "spawnDepth": 1,
            }
        },
    )


def backward_clock() -> Session:
    """A record stamped earlier than the one before it: step times must not go backward."""
    log = Log()
    log.user("u1", 5, "first")
    log.assistant("a1", 6, [text("answer")], message_id="msg_1")
    log.user("u2", 4, "stamped early")
    log.assistant("a2", 7, [text("second answer")], message_id="msg_2")
    return Session(main=log.records)


def queued_meta_continued() -> Session:
    """A record the harness queued while a response was being written, and the next turn follows it.

    The queued record names the record that was last when it was queued (the
    prompt), not the response that was still arriving.
    """
    log = Log()
    log.user("u1", 1, "start")
    log.assistant("a1", 2, [text("first half")], message_id="msg_1", stop=None)
    log.user("m1", 3, "coordinator: change of plan", parent="u1", isMeta=True)
    log.assistant("a2", 4, [text("second half")], message_id="msg_1", parent="a1")
    log.add({"type": "attachment", "uuid": "q1", "parentUuid": "m1", "attachment": {}})
    log.assistant("a3", 5, [text("new plan")], message_id="msg_2", parent="q1")
    return Session(main=log.records)


def queued_meta_dead_end() -> Session:
    """Queued records nothing continues from: one with a stale parent, one the next turn skips."""
    log = Log()
    log.user("u1", 1, "start")
    log.assistant("a1", 2, [text("first half")], message_id="msg_1", stop=None)
    log.user("m1", 3, "reminder with a stale parent", parent="u1", isMeta=True)
    log.assistant("a2", 4, [text("second half")], message_id="msg_1", parent="a1")
    log.user("m2", 5, "reminder the next turn skips", isMeta=True)
    log.assistant("a3", 6, [text("next turn")], message_id="msg_2", parent="a2")
    return Session(main=log.records)


def interrupted_parallel_call() -> Session:
    """Two parallel calls refused; the record that answers the first also holds the interruption notice."""
    log = Log()
    log.user("u1", 1, "do two things")
    log.assistant("a1", 2, [text("On it.")], message_id="msg_1", stop=None)
    log.assistant(
        "a2", 2, [tool_use("toolu_a", command="ls")], message_id="msg_1", stop=None, ms=100
    )
    log.assistant(
        "a3", 2, [tool_use("toolu_b", command="pwd")], message_id="msg_1", stop="tool_use", ms=200
    )
    refused = "The user doesn't want to proceed with this tool use."
    log.user(
        "r_a",
        3,
        [
            tool_result("toolu_a", refused, is_error=True),
            text("[Request interrupted by user for tool use]"),
        ],
        parent="a2",
    )
    log.user("r_b", 3, [tool_result("toolu_b", refused, is_error=True)], parent="a3", ms=100)
    log.user("u2", 9, "do something else instead", parent="r_b")
    log.assistant("a4", 10, [text("Sure.")], message_id="msg_2")
    return Session(main=log.records)


def note_beside_parallel_result() -> Session:
    """Two parallel calls; the record that answers the first also holds a note in a text block."""
    log = Log()
    log.user("u1", 1, "do two things")
    log.assistant("a2", 2, [tool_use("toolu_a", command="ls")], message_id="msg_1", stop=None)
    log.assistant(
        "a3", 2, [tool_use("toolu_b", command="pwd")], message_id="msg_1", stop="tool_use", ms=100
    )
    log.user("r_a", 3, [tool_result("toolu_a", "file1"), text("lint: no findings")], parent="a2")
    log.user("r_b", 4, [tool_result("toolu_b", "/work")], parent="a3")
    log.assistant("a4", 10, [text("Done.")], message_id="msg_2")
    return Session(main=log.records)


def slash_command() -> Session:
    """A person types ``/compact``: the compaction, then the records Claude Code writes for the command.

    The caveat is marked ``isMeta``; the record that names the command and the
    one with what it printed are not. The command's two records are stamped
    before the boundary that precedes them in the file.
    """
    log = Log()
    log.user("u1", 1, "summarize the notes")
    log.assistant("a1", 2, [text("two topics")], message_id="msg_1")
    log.system(
        "b1",
        3,
        "compact_boundary",
        parent=None,
        ms=450,
        logicalParentUuid="a1",
        content="Conversation compacted",
        compactMetadata={"trigger": "manual", "preTokens": 400, "postTokens": 90},
    )
    log.user(
        "s1",
        3,
        "Summary: notes on two topics.",
        ms=450,
        isCompactSummary=True,
        isVisibleInTranscriptOnly=True,
    )
    log.user(
        "m1",
        3,
        "<local-command-caveat>made-up caveat</local-command-caveat>",
        ms=441,
        isMeta=True,
    )
    log.user(
        "c1",
        3,
        "<command-name>/compact</command-name>\n"
        "            <command-message>compact</command-message>\n"
        "            <command-args></command-args>",
        ms=441,
    )
    log.user("c2", 3, "<local-command-stdout>Compacted</local-command-stdout>", ms=553)
    log.user("u2", 5, "list the topics")
    log.assistant("a2", 6, [text("parsing and printing")], message_id="msg_2")
    return Session(main=log.records)


@dataclass(slots=True)
class Document:
    """A trajectories document, read back for assertions."""

    session: Record = field(default_factory=dict[str, Any])
    #: Trajectory id -> the trajectory record's payload, in document order.
    trajectories: dict[str, Record] = field(default_factory=dict[str, Record])
    #: Trajectory id -> its step payloads, in document order.
    steps: dict[str, list[Record]] = field(default_factory=dict[str, list[Record]])
    extensions: list[Record] = field(default_factory=list[Record])

    def step_of(self, event_id: str) -> tuple[str, Record]:
        """The trajectory id and step whose ``event_ids`` hold ``event_id``."""
        for trajectory_id, steps in self.steps.items():
            for step in steps:
                if event_id in step.get("event_ids", ()):
                    return trajectory_id, step
        msg = f"no step holds event {event_id!r}"
        raise AssertionError(msg)

    def actions(self) -> dict[str, tuple[str, Record]]:
        """Action id -> the trajectory id and action, over steps a trajectory did not inherit."""
        found: dict[str, tuple[str, Record]] = {}
        for trajectory_id, steps in self.steps.items():
            for step in steps:
                if step.get("original_trajectory_id") is not None:
                    continue
                for action in step.get("actions", ()):
                    assert action["action_id"] not in found, action["action_id"]
                    found[action["action_id"]] = (trajectory_id, action)
        return found


def read_document(document: bytes) -> Document:
    """Parse a trajectories document. Lines end at ``\n`` only: a JSON string may hold U+2028."""
    parsed = Document()
    for line in document.decode("utf-8").split("\n"):
        if not line:
            continue
        record = json.loads(line)
        kind = record["type"]
        if kind == "session":
            parsed.session = record["session"]
        elif kind == "trajectory":
            parsed.trajectories[record["trajectory_id"]] = record["trajectory"]
            parsed.steps.setdefault(record["trajectory_id"], [])
        elif kind == "step":
            parsed.steps.setdefault(record["trajectory_id"], []).append(record["step"])
        elif kind == "extension":
            parsed.extensions.append(record["extension"])
    return parsed


FIXTURES: dict[str, Callable[[], Session]] = {
    "plain_exchange": plain_exchange,
    "split_response": split_response,
    "subagent_with_sidecar": subagent_with_sidecar,
    "nested_subagent": nested_subagent,
    "copied_history": copied_history,
    "rewind": rewind,
    "retry": retry,
    "compaction": compaction,
    "meta_and_origin": meta_and_origin,
    "api_error": api_error,
    "approval_and_rejection": approval_and_rejection,
    "images": images,
    "orphan_result": orphan_result,
    "synthetic_response": synthetic_response,
    "line_separator_in_input": line_separator_in_input,
    "repeated_uuid": repeated_uuid,
    "workflow_run": workflow_run,
    "backward_clock": backward_clock,
    "queued_meta_continued": queued_meta_continued,
    "queued_meta_dead_end": queued_meta_dead_end,
    "interrupted_parallel_call": interrupted_parallel_call,
    "note_beside_parallel_result": note_beside_parallel_result,
    "slash_command": slash_command,
}

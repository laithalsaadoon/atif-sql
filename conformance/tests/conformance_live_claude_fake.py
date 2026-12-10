# SPDX-License-Identifier: Apache-2.0

"""A fake ``claude`` executable for the live source's tests, and the helper that writes it.

The tests may not run the real CLI, so they write this one into a temp
directory and point the source at it. It does what the source relies on the
real CLI to do, and nothing else: it answers ``--version``; for a prompt it
talks to the endpoint in ``ANTHROPIC_BASE_URL`` over the Messages API with a
streamed request per turn, runs the tool calls it is answered with (reading
a file, failing a shell command, starting a sub-agent conversation, and
``/compact`` replacing the conversation by its summary), and writes a session
file under ``<CLAUDE_CONFIG_DIR>/projects/`` whose records are copies of the
committed fixture's with the conversation put in: each answer with the
message id and the usage the endpoint sent, each tool result, and for a
compaction the command and the summary record.

``mode`` plants one failure per test: see :data:`MODES`. Every mode leaves
the environment it was started with in ``<CLAUDE_CONFIG_DIR>/fake-environment.json``.
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

#: The fixture session whose records the fake's session files are copies of. The path is spelled
#: out here, not imported from the test helpers, because the fake starts once per prompt and
#: importing the tool would cost each start a second.
_TEMPLATE = (
    Path(__file__).resolve().parents[1]
    / "fixtures/claude-code/projects/-home-dev-example/00000000-0000-7000-8000-000000000001.jsonl"
)

#: What the fake can be told to do wrong (``ok`` and ``new-record-type`` finish the recording).
MODES = (
    "ok",
    "version-fails",
    "exit-nonzero",
    "hang",
    "reports-error",
    "no-session",
    "skips-tools",
    "extra-turn",
    "phones-home",
    "new-record-type",
    "renames-model",
)

_TOOLS = [{"name": name, "input_schema": {"type": "object"}} for name in ("Read", "Bash", "Agent")]


def write_fake_claude(directory: Path, *, mode: str = "ok", version: str = "2.1.337") -> Path:
    """Write an executable named ``claude`` into ``directory`` that runs this module's ``main``."""
    assert mode in MODES, mode
    directory.mkdir(parents=True, exist_ok=True)
    executable = directory / "claude"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        f"sys.path.insert(0, {str(Path(__file__).parent)!r})\n"
        "from conformance_live_claude_fake import main\n"
        f"raise SystemExit(main(sys.argv[1:], mode={mode!r}, version={version!r}))\n",
        encoding="utf-8",
    )
    executable.chmod(executable.stat().st_mode | stat.S_IXUSR)
    return executable


def _option(arguments: list[str], name: str) -> str | None:
    return arguments[arguments.index(name) + 1] if name in arguments else None


def _stream_message(body: bytes) -> dict[str, Any]:
    """What a Messages API event stream adds up to: the message's id, usage and content."""
    blocks: list[dict[str, Any]] = []
    partial: dict[int, str] = {}
    message: dict[str, Any] = {}
    for line in body.decode().splitlines():
        if not line.startswith("data: "):
            continue
        event = json.loads(line.removeprefix("data: "))
        if event["type"] == "message_start":
            message = {"id": event["message"]["id"], "usage": dict(event["message"]["usage"])}
        elif event["type"] == "message_delta":
            message["usage"].update(event["usage"])
        elif event["type"] == "content_block_start":
            blocks.append(dict(event["content_block"]))
        elif event["type"] == "content_block_delta":
            block, delta = blocks[event["index"]], event["delta"]
            if delta["type"] == "input_json_delta":
                partial[event["index"]] = partial.get(event["index"], "") + delta["partial_json"]
            else:
                key = delta["type"].removesuffix("_delta")
                block[key] += delta[key]
    for index, text in partial.items():
        blocks[index]["input"] = json.loads(text)
    return {**message, "content": blocks}


class _Fake:
    def __init__(self, arguments: list[str], mode: str, version: str) -> None:
        self.mode = mode
        self.version = version
        self.model = _option(arguments, "--model") or os.environ.get("ANTHROPIC_MODEL", "m")
        self.session_id = str(_option(arguments, "--session-id") or _option(arguments, "--resume"))
        self.config = Path(os.environ["CLAUDE_CONFIG_DIR"])
        self.base_url = os.environ.get("ANTHROPIC_BASE_URL")
        project = "".join(char if char.isalnum() else "-" for char in str(Path.cwd()))
        self.session_file = self.config / "projects" / project / f"{self.session_id}.jsonl"
        fixture = [json.loads(line) for line in _TEMPLATE.read_text("utf-8").splitlines()]
        self.templates = {
            kind: next(record for record in fixture if record["type"] == kind)
            for kind in ("user", "assistant")
        }
        self.records: list[tuple[Path, dict[str, Any]]] = []
        self.parents: dict[Path, str] = {}

    def ask(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        """One model turn: a streamed Messages request, or a canned answer with no endpoint.

        The answer is the message as the CLI stores it: its id, usage and content.
        """
        if self.base_url is None:
            text = "An answer made without an endpoint."
            return {"id": f"msg_{uuid.uuid4().hex}", "content": [{"type": "text", "text": text}]}
        request = urllib.request.Request(  # noqa: S310 - the test's own loopback endpoint
            f"{self.base_url}/v1/messages?beta=true",
            data=json.dumps(
                {
                    "model": self.model,
                    "max_tokens": 1024,
                    "stream": True,
                    "thinking": {"type": "adaptive", "display": "omitted"},
                    "tools": _TOOLS,
                    "messages": messages,
                }
            ).encode(),
            headers={"content-type": "application/json", "user-agent": "fake-claude"},
        )
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
            return _stream_message(response.read())

    def note(self, file: Path, kind: str, message: dict[str, Any], **extra: Any) -> None:
        """Queue one session record: the fixture's record of that type with ``message`` in it."""
        template = self.templates[kind]
        identifier = str(uuid.uuid4())
        record = {
            **template,
            "sessionId": self.session_id,
            "uuid": identifier,
            "parentUuid": self.parents.get(file),
            "timestamp": f"2026-01-01T00:{len(self.records) // 60:02d}:{len(self.records) % 60:02d}.000Z",
            "cwd": str(Path.cwd()),
            "version": self.version,
            "message": {**template["message"], **message},
            **extra,
        }
        self.parents[file] = identifier
        self.records.append((file, record))

    def tool_result(self, call: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = {"type": "tool_result", "tool_use_id": call["id"]}
        if call["name"] == "Read":
            path = Path(call["input"]["file_path"])
            if path.is_file():
                return {**result, "content": path.read_text("utf-8"), "is_error": False}
            return {**result, "content": "File does not exist.", "is_error": True}
        if call["name"] == "Agent":
            side = self.session_file.with_suffix("") / "subagents" / "agent-a1.jsonl"
            side.with_suffix(".meta.json").parent.mkdir(parents=True, exist_ok=True)
            side.with_suffix(".meta.json").write_text(
                json.dumps({"agentType": "general-purpose", "description": "a task"}), "utf-8"
            )
            delegated = [{"role": "user", "content": call["input"]["prompt"]}]
            self.note(side, "user", delegated[0], isSidechain=True, agentId="a1")
            report = self.converse(delegated, side, isSidechain=True, agentId="a1")
            return {**result, "content": report, "is_error": False}
        failed = f"Exit code 2\n{call['input'].get('command')}: no such file or directory"
        return {**result, "content": failed, "is_error": True}

    def converse(self, messages: list[dict[str, Any]], file: Path, **extra: Any) -> str:
        """Ask until an answer calls no tool; returns the last answer's text."""
        while True:
            answer = self.ask(messages)
            reply = answer["content"]
            messages.append({"role": "assistant", "content": reply})
            # A release that renames a member the conversion reads: the planted case.
            model_key = "model_id" if self.mode == "renames-model" else "model"
            self.note(file, "assistant", {**answer, model_key: self.model}, **extra)
            if self.mode == "renames-model":
                del self.records[-1][1]["message"]["model"]
            calls = [block for block in reply if block["type"] == "tool_use"]
            if not calls or self.mode == "skips-tools":
                return "".join(str(block.get("text", "")) for block in reply)
            results = [self.tool_result(call) for call in calls]
            messages.append({"role": "user", "content": results})
            self.note(file, "user", messages[-1], **extra)

    def prompt(self, text: str) -> str:
        state = self.config / "fake-state" / f"{self.session_id}.json"
        messages: list[dict[str, Any]] = (
            json.loads(state.read_text("utf-8")) if state.exists() else []
        )
        if text == "/compact":
            asked = self.ask([*messages, {"role": "user", "content": "Summarize."}])
            summary = asked["content"][0]["text"]
            messages = [{"role": "user", "content": [{"type": "text", "text": summary}]}]
            # What the CLI keeps of a compaction: the command, and the summary without its tags.
            command = "<command-name>/compact</command-name>"
            self.note(self.session_file, "user", {"content": command})
            kept = summary.replace("<summary>", "").replace("</summary>", "").strip()
            self.note(
                self.session_file,
                "user",
                {"content": f"This session is being continued. Summary:\n{kept}"},
                isCompactSummary=True,
            )
            answer = "Compacted"
        else:
            if messages and messages[-1]["role"] == "user":
                messages[-1]["content"].append({"type": "text", "text": text})
            else:
                messages.append({"role": "user", "content": text})
            self.note(self.session_file, "user", {"content": text})
            answer = self.converse(messages, self.session_file)
            if self.mode == "extra-turn":
                messages.append({"role": "user", "content": "Go on."})
                self.ask(messages)
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(json.dumps(messages), "utf-8")
        return answer

    def write_session(self) -> None:
        if self.mode == "new-record-type":
            self.records.append(
                (self.session_file, {"type": "holo-frame", "sessionId": self.session_id})
            )
        for file, record in self.records:
            file.parent.mkdir(parents=True, exist_ok=True)
            with file.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record) + "\n")


def main(arguments: list[str], *, mode: str, version: str) -> int:
    """Run the fake as ``claude`` would be run, and return its exit code."""
    if "--version" in arguments:
        if mode == "version-fails":
            sys.stderr.write("fake claude: cannot say\n")
            return 1
        sys.stdout.write(f"{version} (Claude Code)\n")
        return 0
    fake = _Fake(arguments, mode, version)
    (fake.config / "fake-environment.json").write_text(json.dumps(dict(os.environ)), "utf-8")
    with (fake.config / "fake-commands.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(arguments) + "\n")
    if mode == "exit-nonzero":
        sys.stderr.write("fake claude: could not reach its settings\n")
        return 7
    if mode == "hang":
        time.sleep(600)
    if mode == "reports-error":
        result = {"type": "result", "subtype": "error_during_execution", "is_error": True}
        sys.stdout.write(json.dumps({**result, "result": "the fake reports a failed turn"}))
        return 0
    if mode == "phones-home":
        with contextlib.suppress(urllib.error.URLError):
            urllib.request.urlopen("http://telemetry.example.invalid/ping", timeout=30)
    answer = fake.prompt(str(_option(arguments, "--print")))
    if mode != "no-session":
        fake.write_session()
    result = {"type": "result", "subtype": "success", "is_error": False, "result": answer}
    sys.stdout.write(json.dumps({**result, "session_id": fake.session_id}))
    return 0

# SPDX-License-Identifier: Apache-2.0

"""Which trajectory a sidechain record written inside the main transcript belongs to.

An older Claude Code release writes a subagent's records into the main
transcript, marked ``isSidechain``. With an ``agentId`` each subagent is
named by it; without one, a subagent is a chain of records, each continuing
from the one before.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from v2_claude_code_fixtures import SESSION_ID, Log, Session, text, tool_result, tool_use

from atif_converter.application.emit_claude_code import emit_claude_code_v2
from atif_converter.infrastructure.atif_sdk import strict_findings


def _steps(session: Session, root: Path) -> dict[str, list[dict[str, Any]]]:
    """Each trajectory's steps, in document order, with the document held to strict validation."""
    conversion, _ = emit_claude_code_v2(session.write(root))
    assert strict_findings(conversion.trajectories_document) == ()
    steps: dict[str, list[dict[str, Any]]] = {}
    for line in conversion.trajectories_document.split(b"\n"):
        record = json.loads(line) if line else {}
        if record.get("type") == "step":
            steps.setdefault(record["trajectory_id"], []).append(record["step"])
    return steps


def test_inline_sidechains_with_no_agent_id_are_one_trajectory_per_chain(tmp_path: Path) -> None:
    log = Log()
    log.user("u1", 1, "go")
    log.assistant(
        "a1",
        2,
        [tool_use("toolu_p", "Task", prompt="p"), tool_use("toolu_q", "Task", prompt="q")],
        message_id="msg_1",
        stop="tool_use",
    )
    for tag, second in (("p", 3), ("q", 4)):
        log.user(f"{tag}u", second, f"task {tag}", parent=None, isSidechain=True)
        log.assistant(
            f"{tag}a",
            second + 2,
            [text(f"answer {tag}")],
            message_id=f"msg_{tag}",
            parent=f"{tag}u",
            isSidechain=True,
        )
    log.user("r1", 8, [tool_result("toolu_p", "done p")], parent="a1")
    log.user("r2", 9, [tool_result("toolu_q", "done q")], parent="a1")
    log.assistant("a2", 10, [text("both done")], message_id="msg_2")
    steps = _steps(Session(main=log.records), tmp_path)
    assert {
        trajectory_id.removeprefix(SESSION_ID): [step["event_ids"][0] for step in listed]
        for trajectory_id, listed in steps.items()
    } == {
        "": ["u1", "a1", "a2"],
        "#sub-sidechain": ["pu", "pa"],
        "#sub-sidechain-2": ["qu", "qa"],
    }


def test_inline_sidechains_that_name_their_agent_keep_its_id(tmp_path: Path) -> None:
    log = Log()
    log.user("u1", 1, "go")
    log.assistant(
        "a1", 2, [tool_use("toolu_p", "Task", prompt="p")], message_id="msg_1", stop="tool_use"
    )
    log.user("pu", 3, "task p", parent=None, isSidechain=True, agentId="aaa")
    log.assistant(
        "pa",
        4,
        [text("answer p")],
        message_id="msg_p",
        parent="pu",
        isSidechain=True,
        agentId="aaa",
    )
    log.user("r1", 8, [tool_result("toolu_p", "done p")], parent="a1")
    steps = _steps(Session(main=log.records), tmp_path)
    assert sorted(steps) == [SESSION_ID, f"{SESSION_ID}#sub-aaa"]

# SPDX-License-Identifier: Apache-2.0

"""What holds for every Claude Code session the emitter is given.

Hypothesis builds random, valid session logs: parent chains that fork
(rewinds, retries, records the harness queued with a stale parent), responses
split over several records, tool calls with a result, with two, with none and
with a result but no call, compactions stamped out of order, API errors,
clocks that step backward, and subagents (spawned from the main thread or
from another subagent, linked by sidecar or by the spawn result, some of them
forks that start with a copy of their parent's history).

For every one of them:

* the trajectories document passes ``atif validate --strict``;
* every raw ``tool_use`` id is exactly one action, in one trajectory;
* every raw ``uuid`` that makes a step is in exactly one step, or the map says
  why it is in none;
* no step starts before the step written before it in its trajectory;
* the document's token totals are the sum over the session's responses.

And for records of any JSON shape under the record types, subtypes and block
types Claude Code uses, in the main transcript, a subagent's and its sidecar,
the use case either converts or refuses with one of the converter's own
errors.

The examples are derandomized, so the gate runs the same sessions every time.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

from hypothesis import HealthCheck, given, settings, strategies as st
from v2_claude_code_fixtures import (
    SESSION_ID,
    Document,
    Log,
    Record,
    Session,
    read_document,
    sidecar_path,
    subagent_path,
    text,
    thinking,
    tool_result,
    tool_use,
    usage,
)

from atif_converter.application.emit_claude_code import emit_claude_code_v2
from atif_converter.application.v2_conversion import build_documents
from atif_converter.domain.errors import DomainError
from atif_converter.domain.v2.claude_code import (
    ClaudeCodeSession,
    Emission,
    Transcript,
    claude_code_events,
)

_TOKEN_FIELDS = (
    (
        "total_input_tokens",
        ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"),
    ),
    ("total_output_tokens", ("output_tokens",)),
    ("total_cache_read_tokens", ("cache_read_input_tokens",)),
    ("total_cache_write_tokens", ("cache_creation_input_tokens",)),
)

_OPERATIONS = (
    "prompt",
    "response",
    "response",
    "response",
    "rewind",
    "retry",
    "meta",
    "stale_meta",
    "compaction",
    "api_error",
    "orphan_result",
    "spawn",
    "spawn",
    "early_clock",
)


@dataclass(slots=True)
class Generated:
    """A generated session as the map takes it."""

    main: list[Record]
    side: dict[str, list[Record]] = field(default_factory=dict[str, list[Record]])
    sidecars: dict[str, Record] = field(default_factory=dict[str, Record])

    def transcripts(self) -> list[list[Record]]:
        return [self.main, *self.side.values()]


@dataclass(slots=True)
class _Writer:
    """Writes one transcript from drawn choices, spawning subagent transcripts as it goes."""

    draw: st.DrawFn
    session: Generated
    log: Log
    prefix: str
    depth: int
    clock: int
    counter: int = 0
    #: The records a later record may continue from, and the last prompt written.
    placed: list[str] = field(default_factory=list[str])
    last_prompt: str | None = None

    def _next(self, kind: str) -> str:
        self.counter += 1
        return f"{self.prefix}{kind}{self.counter}"

    def _tick(self) -> tuple[int, int]:
        self.clock += self.draw(st.integers(0, 2500))
        return self.clock // 1000, self.clock % 1000

    def _earlier(self) -> str | None:
        return self.draw(st.sampled_from(self.placed)) if self.placed else None

    def prompt(self, *, parent: str | None = None) -> None:
        second, ms = self._tick()
        uuid = self._next("u")
        if parent is None:
            self.log.user(uuid, second, f"prompt {uuid}", ms=ms)
        else:
            self.log.user(uuid, second, f"prompt {uuid}", ms=ms, parent=parent)
        self.placed.append(uuid)
        self.last_prompt = uuid

    def response(self, *, parent: str | None = None) -> None:
        message_id = f"msg_{self._next('m')}"
        calls: list[tuple[str, str]] = []
        count = self.draw(st.integers(1, 3))
        for position in range(count):
            second, ms = self._tick()
            uuid = self._next("a")
            kind = self.draw(st.sampled_from(("text", "thinking", "tool", "tool")))
            if kind == "tool":
                call_id = f"toolu_{self._next('t')}"
                blocks = [tool_use(call_id, command="true")]
                calls.append((call_id, uuid))
            else:
                blocks = [text(f"words {uuid}") if kind == "text" else thinking(f"thought {uuid}")]
            last = position == count - 1
            stop = ("tool_use" if calls else "end_turn") if last else None
            tokens = usage(
                self.draw(st.integers(0, 50)),
                self.draw(st.integers(1, 90)) + position,
                read=self.draw(st.integers(0, 500)),
                write=self.draw(st.integers(0, 80)),
            )
            options: dict[str, Any] = {"message_id": message_id, "stop": stop, "tokens": tokens}
            if position == 0 and parent is not None:
                options["parent"] = parent
            self.log.assistant(uuid, second, blocks, ms=ms, **options)
            self.placed.append(uuid)
        tip = self.log.last
        for call_id, declared_by in self.draw(st.permutations(calls)):
            fate = self.draw(st.sampled_from(("result", "result", "result", "twice", "none")))
            if fate == "none":
                continue
            for _ in range(2 if fate == "twice" else 1):
                second, ms = self._tick()
                uuid = self._next("r")
                extra: dict[str, Any] = {}
                failed = self.draw(st.booleans())
                if self.draw(st.booleans()):
                    extra["permissionDecision"] = {
                        "decision": "reject" if failed else "accept",
                        "source": "config",
                        "reasonType": "mode",
                    }
                self.log.user(
                    uuid,
                    second,
                    [tool_result(call_id, f"out {uuid}", is_error=failed)],
                    ms=ms,
                    parent=self.draw(st.sampled_from((declared_by, tip))),
                    **extra,
                )
                tip = uuid
                self.placed.append(uuid)

    def meta(self, *, stale: bool) -> None:
        second, ms = self._tick()
        uuid = self._next("x")
        tip = self.log.last
        parent = self._earlier() if stale else None
        if parent is None:
            self.log.user(uuid, second, f"reminder {uuid}", ms=ms, isMeta=True)
        else:
            self.log.user(uuid, second, f"reminder {uuid}", ms=ms, isMeta=True, parent=parent)
            if self.draw(st.booleans()):
                # Nothing continues from it: the next record names the record before it.
                self.log.last = tip
        self.placed.append(uuid)

    def compaction(self) -> None:
        second, ms = self._tick()
        boundary = self._next("b")
        logical = self._earlier() if self.draw(st.booleans()) else self.log.last
        self.log.system(
            boundary,
            second,
            "compact_boundary",
            ms=ms,
            parent=None,
            logicalParentUuid=logical,
            compactMetadata={
                "trigger": self.draw(st.sampled_from(("auto", "manual"))),
                "preTokens": 9,
            },
        )
        if self.draw(st.booleans()):
            self.log.add({"type": "attachment", "uuid": self._next("n"), "parentUuid": boundary})
        earlier = max(self.clock - 1, 0)
        self.log.user(
            self._next("s"),
            earlier // 1000,
            "summary",
            ms=earlier % 1000,
            parent=boundary,
            isCompactSummary=True,
        )
        self.placed.append(self.log.last or boundary)

    def api_error(self) -> None:
        second, ms = self._tick()
        uuid = self._next("e")
        self.log.system(
            uuid, second, "api_error", ms=ms, error={"message": "overloaded", "status": 529}
        )
        self.placed.append(uuid)

    def orphan_result(self) -> None:
        second, ms = self._tick()
        uuid = self._next("o")
        self.log.user(uuid, second, [tool_result(f"toolu_lost_{uuid}", "lost")], ms=ms)
        self.placed.append(uuid)

    def spawn(self) -> None:
        if self.depth >= 2 or len(self.session.side) >= 3:
            self.response()
            return
        agent_id = f"g{len(self.session.side) + 1}"
        second, ms = self._tick()
        call_id = f"toolu_{self._next('t')}"
        spawner = self._next("a")
        self.log.assistant(
            spawner,
            second,
            [tool_use(call_id, "Agent", subagent_type="general-purpose", prompt="go")],
            ms=ms,
            message_id=f"msg_{self._next('m')}",
            stop="tool_use",
        )
        self.placed.append(spawner)
        child = Log(agent_id=agent_id)
        path = f"subagents/agent-{agent_id}.jsonl"
        self.session.side[path] = child.records
        fork = self.depth == 1 and self.draw(st.booleans())
        if fork:
            self._copy_history(child, agent_id, spawner)
        sidecar: Record = {"agentType": "general-purpose", "spawnDepth": self.depth + 1}
        by_meta = self.draw(st.booleans())
        if by_meta:
            sidecar["toolUseId"] = call_id
        if self.log.agent_id is not None:
            sidecar["parentAgentId"] = self.log.agent_id
        self.session.sidecars[agent_id] = sidecar
        writer = _Writer(
            draw=self.draw,
            session=self.session,
            log=child,
            prefix=f"{agent_id}-",
            depth=self.depth + 1,
            clock=self.clock,
        )
        if not fork:
            writer.prompt()
        writer.run(self.draw(st.integers(1, 5)))
        second, ms = self._tick()
        result: Record = {"status": "completed"}
        if not by_meta or self.draw(st.booleans()):
            result["agentId"] = agent_id
        uuid = self._next("r")
        self.log.user(
            uuid, second, [tool_result(call_id, "child done")], ms=ms, toolUseResult=result
        )
        self.placed.append(uuid)

    def _copy_history(self, child: Log, agent_id: str, spawner: str) -> None:
        """Start a fork's transcript with its parent's records: as written, or under new uuids."""
        renumber = self.draw(st.booleans())
        renamed: dict[str, str] = {}
        for position, record in enumerate(self.log.records):
            copy = {**record, "agentId": agent_id}
            if renumber and "uuid" in record:
                renamed[record["uuid"]] = f"{agent_id}-c{position}"
                copy["uuid"] = renamed[record["uuid"]]
                for key in ("parentUuid", "logicalParentUuid"):
                    if record.get(key) in renamed:
                        copy[key] = renamed[record[key]]
            child.add(copy)
        child.last = renamed.get(spawner, spawner)

    def run(self, operations: int) -> None:
        for _ in range(operations):
            operation = self.draw(st.sampled_from(_OPERATIONS))
            if operation == "prompt":
                self.prompt()
            elif operation == "response":
                self.response()
            elif operation == "rewind":
                self.prompt(parent=self._earlier())
            elif operation == "retry":
                self.response(parent=self.last_prompt)
            elif operation in {"meta", "stale_meta"}:
                self.meta(stale=operation == "stale_meta")
            elif operation == "compaction":
                self.compaction()
            elif operation == "api_error":
                self.api_error()
            elif operation == "orphan_result":
                self.orphan_result()
            elif operation == "spawn":
                self.spawn()
            else:
                self.clock = max(self.clock - self.draw(st.integers(1, 5000)), 0)


@st.composite
def sessions(draw: st.DrawFn) -> Generated:
    """A random valid Claude Code session: the main transcript and up to three subagents."""
    session = Generated(main=[])
    log = Log()
    log.records = session.main
    writer = _Writer(draw=draw, session=session, log=log, prefix="", depth=0, clock=60_000)
    writer.prompt()
    writer.run(draw(st.integers(1, 9)))
    return session


def _emit(session: Generated) -> tuple[Emission, Document, tuple[Any, ...]]:
    emission = claude_code_events(
        ClaudeCodeSession(
            main=Transcript(f"{SESSION_ID}.jsonl", session.main),
            side=[
                Transcript(f"{SESSION_ID}/{path}", records)
                for path, records in session.side.items()
            ],
            sidecars=session.sidecars,
        )
    )
    _events, trajectories, findings = build_documents(
        emission.events, create_time=emission.last_timestamp
    )
    return emission, read_document(trajectories), findings


def _blocks(record: Record, kind: str) -> list[Record]:
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return []
    return [block for block in content if isinstance(block, dict) and block.get("type") == kind]


def _makes_step(record: Record) -> bool:
    kind = record.get("type")
    if kind == "system":
        return record.get("subtype") in {"compact_boundary", "api_error"}
    return kind in {"user", "assistant"}


_SETTINGS = settings(
    max_examples=250,
    deadline=None,
    derandomize=True,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)


@_SETTINGS
@given(session=sessions())
def test_a_generated_session_passes_strict_validation(session: Generated) -> None:
    _emission, _document, findings = _emit(session)
    assert findings == ()


@_SETTINGS
@given(session=sessions())
def test_every_tool_use_is_exactly_one_action_in_one_trajectory(session: Generated) -> None:
    _emission, document, _findings = _emit(session)
    raw = {
        block["id"]
        for records in session.transcripts()
        for record in records
        if record.get("type") == "assistant"
        for block in _blocks(record, "tool_use")
    }
    own: Counter[str] = Counter()
    holders: dict[str, set[str]] = {}
    for trajectory_id, steps in document.steps.items():
        for step in steps:
            for action in step.get("actions", ()):
                holders.setdefault(action["action_id"], set()).add(trajectory_id)
                if step.get("original_trajectory_id") is None:
                    own[action["action_id"]] += 1
    assert raw <= set(holders)
    assert all(count == 1 for count in own.values()), own
    for action_id in raw:
        # A step a sibling path inherited and changed is written again there;
        # the action is the same one, in the same line of trajectories.
        roots = {
            trajectory_id.split("#retry-")[0].split("#rewind-")[0]
            for trajectory_id in holders[action_id]
        }
        assert len(roots) == 1, (action_id, holders[action_id])


@_SETTINGS
@given(session=sessions())
def test_every_step_making_uuid_is_in_one_step_or_accounted_for(session: Generated) -> None:
    emission, document, _findings = _emit(session)
    own: Counter[str] = Counter()
    anywhere: set[str] = set()
    for steps in document.steps.values():
        for step in steps:
            ids = set(step.get("event_ids", ()))
            for action in step.get("actions", ()):
                ids.update(action.get("event_ids", ()))
            anywhere |= ids
            if step.get("original_trajectory_id") is None:
                own.update(ids)
    uuids = {
        record["uuid"]
        for records in session.transcripts()
        for record in records
        if _makes_step(record)
    }
    for uuid in uuids:
        assert own[uuid] <= 1, uuid
        assert uuid in anywhere or uuid in emission.unplaced, uuid


@_SETTINGS
@given(session=sessions())
def test_no_step_starts_before_the_step_before_it(session: Generated) -> None:
    _emission, document, _findings = _emit(session)
    for trajectory_id, steps in document.steps.items():
        starts = [datetime.fromisoformat(step["start_time"]) for step in steps]
        assert starts == sorted(starts), trajectory_id
        for step in steps:
            assert step["start_time"] <= step["end_time"]


@_SETTINGS
@given(session=sessions())
def test_token_totals_are_the_sum_over_responses(session: Generated) -> None:
    _emission, document, _findings = _emit(session)
    # A response is in one transcript, and in the forks that copied it: its
    # usage is the last one of the transcript that holds most of it.
    last: dict[str, tuple[int, Record]] = {}
    for records in session.transcripts():
        seen: dict[str, tuple[int, Record]] = {}
        for record in records:
            if record.get("type") == "assistant":
                message = record["message"]
                count = seen.get(message["id"], (0, {}))[0]
                seen[message["id"]] = (count + 1, message["usage"])
        for message_id, (count, tokens) in seen.items():
            if count > last.get(message_id, (0, {}))[0]:
                last[message_id] = (count, tokens)
    totals = document.session.get("final_metrics", {})
    for total, parts in _TOKEN_FIELDS:
        expected = sum(tokens[part] for _count, tokens in last.values() for part in parts)
        assert totals.get(total, 0) == expected, total


# --- records of any shape ---------------------------------------------------------

_LOOSE_KEYS = [
    "type",
    "subtype",
    "uuid",
    "parentUuid",
    "logicalParentUuid",
    "id",
    "tool_use_id",
    "name",
    "role",
    "content",
    "text",
    "thinking",
    "input",
    "usage",
    "input_tokens",
    "model",
    "stop_reason",
    "agentId",
    "toolUseId",
    "toolUseResult",
    "isMeta",
    "isSidechain",
    "isCompactSummary",
    "compactMetadata",
    "requestId",
    "cwd",
    "is_error",
    "source",
    "data",
]
LOOSE_VALUES = st.recursive(
    st.one_of(
        st.none(),
        st.booleans(),
        st.integers(-(2**70), 2**70),
        st.text(max_size=12),
        st.sampled_from(
            ["u1", "u2", "a1", "toolu_a", "msg_1", "aaa", "user", "assistant", "Bash", "Agent"]
        ),
        st.sampled_from(["2026-11-02T10:00:00Z", "2026-11-02T09:59:00Z"]),
    ),
    lambda inner: st.one_of(
        st.lists(inner, max_size=3),
        st.dictionaries(st.sampled_from(_LOOSE_KEYS), inner, max_size=5),
    ),
    max_leaves=12,
)
#: Record types, subtypes and block types as Claude Code writes them, and as a number and a list.
LOOSE_RECORD_TYPES = st.sampled_from(
    ["user", "assistant", "system", "summary", "attachment", "progress", 7, ["a list"]]
)
LOOSE_SUBTYPES = st.sampled_from(
    ["compact_boundary", "api_error", "turn_duration", None, 7, ["a list"]]
)
LOOSE_BLOCK_TYPES = st.sampled_from(
    [
        "text",
        "thinking",
        "redacted_thinking",
        "tool_use",
        "tool_result",
        "image",
        "code",
        7,
        ["a list"],
    ]
)


@st.composite
def loose_transcripts(draw: st.DrawFn) -> list[Any]:
    """Records with Claude Code's types and anything at all inside them."""
    records: list[Any] = []
    for _ in range(draw(st.integers(1, 8))):
        message = draw(LOOSE_VALUES)
        if isinstance(message, dict):
            blocks: list[Any] = []
            for _block in range(draw(st.integers(0, 3))):
                block = draw(LOOSE_VALUES)
                if isinstance(block, dict):
                    block = {**block, "type": draw(LOOSE_BLOCK_TYPES)}
                blocks.append(block)
            message = {**message, "content": draw(st.one_of(st.just(blocks), LOOSE_VALUES))}
        record = draw(st.dictionaries(st.sampled_from(_LOOSE_KEYS), LOOSE_VALUES, max_size=4))
        records.append(
            {
                **record,
                "type": draw(LOOSE_RECORD_TYPES),
                "subtype": draw(LOOSE_SUBTYPES),
                "uuid": draw(st.one_of(st.sampled_from(["u1", "u2", "u3", "u4"]), LOOSE_VALUES)),
                "parentUuid": draw(st.one_of(st.sampled_from(["u1", "u2", "u3"]), LOOSE_VALUES)),
                "timestamp": draw(LOOSE_VALUES),
                "message": message,
            }
        )
    return records


@st.composite
def loose_sessions(draw: st.DrawFn) -> Session:
    """A main transcript, and sometimes a subagent's with its sidecar, of records of any shape."""
    session = Session(main=draw(loose_transcripts()))
    if draw(st.booleans()):
        session.side[subagent_path("aaa")] = draw(loose_transcripts())
        if draw(st.booleans()):
            # A sidecar is whatever its file parses to, which need not be an object.
            session.sidecars[sidecar_path("aaa")] = cast("Record", draw(LOOSE_VALUES))
    return session


@settings(max_examples=400, deadline=None, derandomize=True)
@given(loose_sessions())
def test_records_of_any_shape_convert_or_are_refused(session: Session) -> None:
    with TemporaryDirectory() as directory:
        try:
            conversion, report = emit_claude_code_v2(session.write(Path(directory)))
        except DomainError:
            return
    assert conversion.trajectories_document
    counts = (report.records_converted, report.records_captured, report.records_dropped)
    assert min(counts) >= 0
    assert sum(counts) == report.records_total

# SPDX-License-Identifier: Apache-2.0

"""What holds for every Codex rollout the emitter converts, over generated rollouts.

Hypothesis builds rollouts out of the shapes Codex writes: turns of model
calls, each a mix of reasoning, messages, tool calls, code-mode scripts with
nested commands and web searches, or one item the emitter builds no event
from; with or without ``token_usage_record``
records and ordinals; ``call_id`` values drawn from a pool of three so they
repeat; usage blocks whose ``input_tokens`` hold the cache tokens or leave
them out; turns that complete, are aborted or stay open; compactions and
rollbacks between turns; and timestamps that step backward or are missing.
For every one of them:

* the SDK's validator has nothing to say under ``--strict``;
* every raw call, nested ones included, is exactly one action, and an
  action id names one action in its trajectory;
* every ``parent_action_id`` names an action of the same trajectory;
* no step starts before the step ahead of it;
* a trajectory's token totals are the sum of its calls', the totals over
  the document are the sum of the usage blocks the rollout closed, and
  both satisfy ATIF's inclusive rules;
* where the rollout states usage only in ``token_count`` events, the
  session's totals are the running total of its last one;
* where every response has a ``token_usage_record`` and a ``token_count``
  event, the session's totals are the running total of its last event
  however far each event trails its record: directly after it, after the
  next response's items, or after later responses' records;
* where each event is written directly after a usage record and can state
  counts its own record does not, every response still keeps its own usage
  and is counted once.

And for records of any JSON shape under the record types and payload types
Codex uses, the emitter either converts or refuses with one of the
converter's own errors.

The runs are derandomized: the same examples every time.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

from hypothesis import given, settings, strategies as st
from v2_codex_fixtures import ENVIRONMENT_CONTEXT, Document, Rollout, usage_block, write_rollout

from atif_converter.application.emit_codex import emit_codex_v2
from atif_converter.domain.errors import DomainError

CALL_IDS = ("call_a", "call_b", "call_c")
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")


@dataclass
class Expected:
    """What the generator knows the document must hold."""

    calls: int = 0
    nested: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


@st.composite
def usages(draw: st.DrawFn, exclusive: bool | None = None) -> tuple[dict[str, int], int]:
    """A usage block and the input tokens it means, cache tokens included."""
    if exclusive is None:
        exclusive = draw(st.booleans())
    cached = draw(st.integers(0, 5000))
    cache_write = draw(st.one_of(st.none(), st.integers(0, 5000)))
    cache = cached + (cache_write or 0)
    remainder = draw(st.integers(1, 3000))
    output = draw(st.integers(0, 500))
    reasoning = draw(st.integers(0, output))
    block = usage_block(
        remainder if exclusive else remainder + cache,
        output,
        cached=cached,
        cache_write=cache_write,
        reasoning=reasoning,
        exclusive=exclusive,
    )
    return block, remainder + cache


#: Response items the emitter builds no event from.
UNMODELED_ITEMS = ("tool_search_call", "local_shell_call")


def _modeled_items(draw: st.DrawFn, rollout: Rollout) -> list[str]:
    """Write a response's reasoning and messages, and say which tools it then calls."""
    items = 0
    if draw(st.booleans()):
        summary, encrypted = draw(
            st.sampled_from(
                [("Thinking.", "sealed"), (None, "sealed"), ("Thinking.", None), (None, None)]
            )
        )
        rollout.reasoning(summary=summary, encrypted=encrypted)
        items += 1
    for _ in range(draw(st.integers(0, 2))):
        rollout.assistant(
            draw(st.sampled_from(["", "Working on it.", "Done."])),
            phase=draw(st.sampled_from([None, "commentary", "final_answer"])),
        )
        items += 1
    tools = draw(st.lists(st.sampled_from(["function", "function", "search"]), max_size=2))
    if draw(st.booleans()):
        tools.append("script")
    if not tools and not items:
        rollout.assistant("Nothing to do.")
    return tools


def _model_call(
    draw: st.DrawFn,
    rollout: Rollout,
    expected: Expected,
    serial: list[int],
    exclusive: bool | None,
) -> None:
    tools: list[str] = []
    if draw(st.integers(0, 3)) == 0:
        rollout.item(draw(st.sampled_from(UNMODELED_ITEMS)), status="completed")
    else:
        tools = _modeled_items(draw, rollout)
    pending: list[tuple[str, str]] = []
    for tool in tools:
        expected.calls += 1
        call_id = draw(st.sampled_from(CALL_IDS))
        if tool == "function":
            rollout.call("exec_command", {"cmd": "true"}, call_id)
            pending.append((tool, call_id))
        elif tool == "script":
            rollout.script("await tools.exec_command({cmd: 'true'})", call_id)
            pending.append((tool, call_id))
        else:
            identified = draw(st.booleans())
            rollout.item(
                "web_search_call",
                status="completed",
                action={"type": "search", "query": "atif"},
                **({"id": f"ws_{len(rollout.records)}"} if identified else {}),
            )
    closed = draw(st.booleans())
    if closed:
        block, inclusive_input = draw(usages(exclusive))
        rollout.respond("resp_" + str(len(rollout.records)), block)
        expected.input_tokens += inclusive_input
        expected.output_tokens += block["output_tokens"]
        expected.cache_read_tokens += block["cached_input_tokens"]
        expected.cache_write_tokens += block.get("cache_write_input_tokens", 0)
    for tool, call_id in pending:
        if tool == "script":
            for _ in range(draw(st.integers(0, 2))):
                serial[0] += 1
                expected.calls += 1
                expected.nested += 1
                if draw(st.booleans()):
                    rollout.command_item(
                        f"exec-{serial[0]}", "true", draw(st.sampled_from([0, 0, 1, 127])), "out\n"
                    )
                else:
                    rollout.mcp_item(f"exec-{serial[0]}", "docs", "search", "found")
            header = draw(st.sampled_from(["Script completed", "Script failed", "Script running"]))
            rollout.output(call_id, [{"type": "input_text", "text": f"{header}\nout"}], custom=True)
        elif draw(st.integers(0, 4)):
            code = draw(st.sampled_from([0, 0, 2]))
            rollout.output(call_id, f"Process exited with code {code}\nOutput:\nout\n")
    if closed:
        rollout.token_count()
        if draw(st.integers(0, 3)) == 0:
            rollout.token_count()


@st.composite
def rollouts(
    draw: st.DrawFn, usage_records: bool | None = None, exclusive: bool | None = None
) -> tuple[list[dict[str, Any]], Expected]:
    """A rollout Codex could have written, and what its document must hold.

    ``usage_records`` and ``exclusive`` fix what is otherwise drawn: whether
    the rollout writes ``token_usage_record`` records, and whether its usage
    blocks leave the cache tokens out of ``input_tokens``.
    """
    if usage_records is None:
        usage_records = draw(st.booleans())
    rollout = Rollout(usage_records=usage_records, ordinals=draw(st.booleans()))
    expected = Expected()
    serial = [0]
    for number in range(draw(st.integers(1, 3))):
        turn_id = f"turn-{number}"
        rollout.start_turn(turn_id)
        if draw(st.booleans()):
            rollout.message("user", ENVIRONMENT_CONTEXT)
        rollout.user(f"Request {number}.")
        for _ in range(draw(st.integers(0, 3))):
            _model_call(draw, rollout, expected, serial, exclusive)
        ending = draw(st.sampled_from(["complete", "complete", "aborted", "open"]))
        if ending == "complete":
            rollout.complete(turn_id)
        elif ending == "aborted":
            rollout.event("turn_aborted", reason="interrupted")
        after = draw(st.sampled_from(["nothing", "nothing", "compaction", "rollback"]))
        if after == "compaction":
            rollout.add("compacted", {"message": "A summary.", "replacement_history": []})
        elif after == "rollback":
            rollout.event("thread_rolled_back", num_turns=draw(st.integers(1, 2)))
    records = rollout.records
    for index in draw(st.lists(st.integers(1, len(records) - 1), max_size=3, unique=True)):
        if draw(st.booleans()):
            del records[index]["timestamp"]
        else:
            records[index]["timestamp"] = records[0]["timestamp"]
    return records, expected


def _convert(records: list[dict[str, Any]]) -> tuple[Document, tuple[Any, ...]] | None:
    """The document of ``records``, or ``None`` for a rollout with nothing to convert."""
    from atif_converter.domain.errors import EmptySessionError

    with TemporaryDirectory() as directory:
        try:
            conversion, _report = emit_codex_v2(write_rollout(Path(directory), records))
        except EmptySessionError:
            return None
    return Document(conversion.trajectories_document), conversion.findings


def _when(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp)


def _sum(steps: list[dict[str, Any]], field: str) -> int:
    return sum(step.get("metrics", {}).get(field, 0) for step in steps)


@settings(max_examples=150, deadline=None, derandomize=True)
@given(rollouts())
def test_a_generated_rollout_passes_strict_validation(
    generated: tuple[list[dict[str, Any]], Expected],
) -> None:
    converted = _convert(generated[0])
    assert converted is not None
    _document, findings = converted
    assert findings == ()


@settings(max_examples=150, deadline=None, derandomize=True)
@given(rollouts())
def test_every_raw_call_is_exactly_one_action(
    generated: tuple[list[dict[str, Any]], Expected],
) -> None:
    records, expected = generated
    converted = _convert(records)
    assert converted is not None
    document, _findings = converted
    assert len(document.actions()) == expected.calls
    children = 0
    for trajectory_id in document.trajectories:
        ids = [action["action_id"] for action in document.actions(trajectory_id)]
        assert len(ids) == len(set(ids))
        for action in document.actions(trajectory_id):
            assert action["name"]
            if "parent_action_id" in action:
                children += 1
                assert action["parent_action_id"] in ids
                assert action["parent_action_id"] != action["action_id"]
    assert children == expected.nested


@settings(max_examples=150, deadline=None, derandomize=True)
@given(rollouts())
def test_no_step_time_goes_backward(generated: tuple[list[dict[str, Any]], Expected]) -> None:
    converted = _convert(generated[0])
    assert converted is not None
    document, _findings = converted
    for steps in document.steps.values():
        starts = [_when(step["start_time"]) for step in steps]
        assert starts == sorted(starts)
        assert all(_when(step["start_time"]) <= _when(step["end_time"]) for step in steps)
        for step in steps:
            for action in step.get("actions", []):
                if "start_time" in action and "end_time" in action:
                    assert _when(action["start_time"]) <= _when(action["end_time"])


@settings(max_examples=150, deadline=None, derandomize=True)
@given(rollouts())
def test_token_totals_are_the_sum_over_calls_and_inclusive(
    generated: tuple[list[dict[str, Any]], Expected],
) -> None:
    records, expected = generated
    converted = _convert(records)
    assert converted is not None
    document, _findings = converted
    for trajectory_id, trajectory in document.trajectories.items():
        steps = document.steps[trajectory_id]
        totals = trajectory.get("final_metrics", {})
        for field in TOKEN_FIELDS:
            assert totals.get(f"total_{field}", 0) == _sum(steps, field)
        assert totals.get("total_input_tokens", 0) >= totals.get(
            "total_cache_read_tokens", 0
        ) + totals.get("total_cache_write_tokens", 0)
        for step in steps:
            metrics = step.get("metrics")
            if metrics is None:
                continue
            assert metrics["input_tokens"] >= metrics.get("cache_read_tokens", 0) + metrics.get(
                "cache_write_tokens", 0
            )
            assert metrics["output_tokens"] >= metrics.get("reasoning_tokens", 0)
    every_step = document.all_steps()
    assert _sum(every_step, "input_tokens") == expected.input_tokens
    assert _sum(every_step, "output_tokens") == expected.output_tokens
    assert _sum(every_step, "cache_read_tokens") == expected.cache_read_tokens
    assert _sum(every_step, "cache_write_tokens") == expected.cache_write_tokens


#: A ``total_token_usage`` member and the session total it is.
RUNNING_TOTALS = (
    ("input_tokens", "total_input_tokens"),
    ("output_tokens", "total_output_tokens"),
    ("cached_input_tokens", "total_cache_read_tokens"),
    ("cache_write_input_tokens", "total_cache_write_tokens"),
)


def _last_running_total(records: list[dict[str, Any]]) -> dict[str, int]:
    """The ``total_token_usage`` of the rollout's last ``token_count`` event, or nothing."""
    for record in reversed(records):
        if record["type"] == "event_msg" and record["payload"]["type"] == "token_count":
            return cast("dict[str, int]", record["payload"]["info"]["total_token_usage"])
    return {}


@settings(max_examples=150, deadline=None, derandomize=True)
@given(rollouts(usage_records=False, exclusive=False))
def test_a_rollout_with_token_counts_only_totals_what_its_last_count_says(
    generated: tuple[list[dict[str, Any]], Expected],
) -> None:
    records, _expected = generated
    running = _last_running_total(records)
    converted = _convert(records)
    assert converted is not None
    document, _findings = converted
    sessions = [record["session"] for record in document.records if record["type"] == "session"]
    assert len(sessions) == 1
    totals = sessions[0].get("final_metrics", {})
    for raw, total in RUNNING_TOTALS:
        assert totals.get(total, 0) == running.get(raw, 0)


@st.composite
def trailing_events(draw: st.DrawFn) -> list[dict[str, Any]]:
    """One turn of responses, each with a usage record and an event that trails it by some records.

    An event is written after its own record and after the event of the
    response before it, as Codex writes them, and no sooner than ``lag`` later
    records allow: none (directly after its record), the next response's
    items, or one or two later responses whole. A record may leave out its
    total or a count of zero, which its event spells out.
    """
    rollout = Rollout(usage_records=False)
    rollout.start_turn()
    rollout.user("Go.")
    count = draw(st.integers(1, 5))
    waiting: list[tuple[int, dict[str, Any]]] = []

    def release(now: int, *, everything: bool = False) -> None:
        while waiting and (everything or waiting[0][0] <= now):
            _due, info = waiting.pop(0)
            rollout.event("token_count", info=info)

    for index in range(count):
        call_id = f"call_{index}"
        rollout.call("exec_command", {"cmd": "ls"}, call_id)
        release(2 * index)
        usage, _input = draw(usages(exclusive=False))
        rollout.respond(f"resp_{index}", usage)
        zeros = [name for name, value in usage.items() if value == 0]
        left_out = draw(st.sampled_from([None, "total_tokens", *zeros]))
        rollout.add(
            "token_usage_record",
            {
                "response_id": f"resp_{index}",
                "usage": {name: value for name, value in usage.items() if name != left_out},
            },
        )
        rollout.token_count()
        info = rollout.records.pop()["payload"]["info"]
        lag = draw(st.integers(0, 5))
        waiting.append((2 * index + 1 + lag, info))
        release(2 * index + 1)
        rollout.output(call_id, "Process exited with code 0\nOutput:\na\n")
    release(0, everything=True)
    rollout.complete()
    for position, record in enumerate(rollout.records):
        record["ordinal"] = position
    return rollout.records


@settings(max_examples=200, deadline=None, derandomize=True)
@given(trailing_events())
def test_session_totals_are_the_last_running_total_however_far_an_event_trails_its_record(
    records: list[dict[str, Any]],
) -> None:
    running = _last_running_total(records)
    converted = _convert(records)
    assert converted is not None
    document, findings = converted
    assert findings == ()
    (session,) = [record["session"] for record in document.records if record["type"] == "session"]
    totals = session["final_metrics"]
    for raw, total in RUNNING_TOTALS:
        assert totals.get(total, 0) == running.get(raw, 0)
    responses = sum(1 for record in records if record["type"] == "token_usage_record")
    assert totals["total_llm_calls"] == responses


@st.composite
def events_with_counts_of_their_own(draw: st.DrawFn) -> tuple[list[dict[str, Any]], list[int]]:
    """One turn of responses whose events trail later records and can state other counts.

    Every response has a usage record. Its event is written directly after a
    usage record, its own or a later response's, in the order of the
    responses. An event states its record's counts, or it states reasoning
    tokens as well, which no record here states. Returned with the input
    tokens of each response, in order.
    """
    rollout = Rollout(usage_records=False)
    rollout.start_turn()
    rollout.user("Go.")
    inputs = draw(st.lists(st.integers(1, 5000), min_size=1, max_size=5, unique=True))
    waiting: list[dict[str, int]] = []
    running: dict[str, int] = {}
    for index, input_tokens in enumerate(inputs):
        call_id = f"call_{index}"
        rollout.call("exec_command", {"cmd": "ls"}, call_id)
        usage = usage_block(input_tokens, 10)
        rollout.add("token_usage_record", {"response_id": f"resp_{index}", "usage": dict(usage)})
        reasoning = draw(st.integers(0, 9))
        waiting.append({**usage, "reasoning_output_tokens": reasoning} if reasoning else usage)
        last = index == len(inputs) - 1
        for _ in range(len(waiting) if last else draw(st.integers(0, len(waiting)))):
            stated = waiting.pop(0)
            running = {name: running.get(name, 0) + count for name, count in stated.items()}
            rollout.event(
                "token_count",
                info={"total_token_usage": dict(running), "last_token_usage": dict(stated)},
            )
        rollout.output(call_id, "Process exited with code 0\nOutput:\na\n")
    rollout.complete()
    return rollout.records, inputs


@settings(max_examples=200, deadline=None, derandomize=True)
@given(events_with_counts_of_their_own())
def test_an_event_with_counts_of_its_own_is_the_oldest_waiting_records(
    generated: tuple[list[dict[str, Any]], list[int]],
) -> None:
    records, inputs = generated
    running = _last_running_total(records)
    converted = _convert(records)
    assert converted is not None
    document, findings = converted
    assert findings == ()
    metered = [step["metrics"] for step in document.root_steps if "metrics" in step]
    assert [(metrics["response_id"], metrics["input_tokens"]) for metrics in metered] == [
        (f"resp_{index}", input_tokens) for index, input_tokens in enumerate(inputs)
    ]
    (session,) = [record["session"] for record in document.records if record["type"] == "session"]
    totals = session["final_metrics"]
    for raw, total in (*RUNNING_TOTALS, ("reasoning_output_tokens", "total_reasoning_tokens")):
        assert totals.get(total, 0) == running.get(raw, 0)
    assert totals["total_llm_calls"] == len(inputs)


JSON_VALUES = st.recursive(
    st.one_of(
        st.none(),
        st.booleans(),
        st.integers(-(2**70), 2**70),
        st.text(max_size=12),
        st.sampled_from(
            ["call_a", "exec", "assistant", "user", "Script failed", "2026-11-02T10:00:00Z"]
        ),
    ),
    lambda inner: st.one_of(
        st.lists(inner, max_size=3),
        st.dictionaries(
            st.sampled_from(
                [
                    "type",
                    "id",
                    "call_id",
                    "name",
                    "role",
                    "content",
                    "text",
                    "output",
                    "item",
                    "info",
                    "usage",
                    "last_token_usage",
                    "total_token_usage",
                    "input_tokens",
                    "response_id",
                    "turn_id",
                    "source",
                    "subagent",
                    "thread_spawn",
                    "decision",
                    "summary",
                    "arguments",
                    "input",
                    "num_turns",
                    "status",
                    "exit_code",
                    "model",
                ]
            ),
            inner,
            max_size=5,
        ),
    ),
    max_leaves=12,
)
RECORD_TYPES = st.sampled_from(
    [
        "session_meta",
        "turn_context",
        "response_item",
        "event_msg",
        "token_usage_record",
        "compacted",
        "world_state",
        7,
    ]
)
PAYLOAD_TYPES = st.sampled_from(
    [
        "message",
        "reasoning",
        "function_call",
        "function_call_output",
        "custom_tool_call",
        "custom_tool_call_output",
        "web_search_call",
        "token_count",
        "item_completed",
        "task_started",
        "task_complete",
        "turn_aborted",
        "thread_rolled_back",
        "error",
        "exec_approval_request",
        "context_compacted",
        ["a list"],
    ]
)


@st.composite
def loose_records(draw: st.DrawFn) -> list[dict[str, Any]]:
    """Records with Codex's record and payload types and anything at all inside them."""
    records: list[dict[str, Any]] = []
    for _ in range(draw(st.integers(1, 8))):
        payload = draw(JSON_VALUES)
        if isinstance(payload, dict):
            payload = {**payload, "type": draw(PAYLOAD_TYPES)}
        records.append(
            {"timestamp": draw(JSON_VALUES), "type": draw(RECORD_TYPES), "payload": payload}
        )
    return records


@settings(max_examples=400, deadline=None, derandomize=True)
@given(loose_records())
def test_records_of_any_shape_convert_or_are_refused(records: list[dict[str, Any]]) -> None:
    with TemporaryDirectory() as directory:
        try:
            conversion, report = emit_codex_v2(write_rollout(Path(directory), records))
        except DomainError:
            return
    assert report.records_total == len(records)
    assert conversion.trajectories_document

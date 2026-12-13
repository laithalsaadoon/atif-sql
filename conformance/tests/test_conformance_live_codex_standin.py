# SPDX-License-Identifier: Apache-2.0

"""The stand-in model endpoint, asked over real loopback HTTP.

What must hold: a model call gets the next scripted response as a Responses
API event stream and nothing invented; a call addressed to another host is
refused and logged; and the log never holds a header or a body.
"""

from __future__ import annotations

import gzip
import http.client
import json
import urllib.error
import urllib.request
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import pytest

from atif_conformance.live_codex.scenarios import ModelResponse, Output, Usage
from atif_conformance.live_codex.standin import (
    MODEL_CALL,
    OUTBOUND_CALL,
    SHELL_TOOLS,
    SIDE_CALL,
    UNSCRIPTED,
    StandIn,
    UnscriptableError,
    asked_model,
    offered_tools,
    response_events,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

_KEY = "Bearer a-placeholder-the-log-must-not-hold"
_PROMPT = "a prompt the log must not hold"
_EXEC_COMMAND = [{"type": "function", "name": "exec_command"}]


@pytest.fixture
def standin() -> Iterator[StandIn]:
    with StandIn() as server:
        yield server


def _post(
    standin: StandIn,
    tools: list[dict[str, Any]] | None = None,
    *,
    path: str = "/responses",
    compress: bool = False,
) -> tuple[int, list[dict[str, Any]]]:
    """One model call; the status, and the stream's events (or the error body, as one entry)."""
    body = json.dumps({"model": "m", "input": _PROMPT, "tools": tools or []}).encode()
    headers = {"content-type": "application/json", "authorization": _KEY}
    if compress:
        body = gzip.compress(body)
        headers["content-encoding"] = "gzip"
    request = urllib.request.Request(  # noqa: S310 - the test's own loopback server
        standin.base_url + path, data=body, headers=headers
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=10) as response:
            assert response.headers["content-type"] == "text/event-stream"
            text = response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, [json.loads(error.read())]
    events: list[dict[str, Any]] = []
    for block in text.strip().split("\n\n"):
        name, data = block.split("\n")
        event = json.loads(data.removeprefix("data: "))
        assert name == f"event: {event['type']}"
        events.append(event)
    return 200, events


def _raw(standin: StandIn, method: str, target: str) -> int:
    """Send a request line as written, the way a proxy client does, and return the status."""
    address = urlsplit(standin.address)
    connection = http.client.HTTPConnection(address.hostname or "", address.port, timeout=10)
    try:
        connection.putrequest(method, target, skip_host=True)
        connection.putheader("host", "elsewhere.invalid")
        connection.endheaders()
        response = connection.getresponse()
        response.read()
        return response.status
    finally:
        connection.close()


def _text(text: str, **usage: int) -> ModelResponse:
    return ModelResponse((Output("message", text),), Usage(**usage))


def test_a_model_call_gets_the_next_scripted_response_as_an_event_stream(
    standin: StandIn,
) -> None:
    usage = {
        "input_tokens": 120,
        "cached_input_tokens": 100,
        "output_tokens": 30,
        "reasoning_output_tokens": 12,
    }
    standin.script("turn a", [_text("first", **usage), _text("second")])
    status, events = _post(standin)
    assert status == 200
    assert [event["type"] for event in events] == [
        "response.created",
        "response.output_item.done",
        "response.completed",
    ]
    item = events[1]["item"]
    assert (item["type"], item["role"], item["status"]) == ("message", "assistant", "completed")
    assert item["content"] == [{"type": "output_text", "text": "first", "annotations": []}]
    completed = events[2]["response"]
    assert completed["id"] == events[0]["response"]["id"]
    assert completed["usage"] == {
        "input_tokens": 120,
        "input_tokens_details": {"cached_tokens": 100},
        "output_tokens": 30,
        "output_tokens_details": {"reasoning_tokens": 12},
        "total_tokens": 150,
    }
    assert standin.unused() == 1
    _status, later = _post(standin)
    assert later[1]["item"]["content"][0]["text"] == "second"
    assert later[0]["response"]["id"] != events[0]["response"]["id"]
    assert later[1]["item"]["id"] != item["id"]
    assert standin.unused() == 0


def test_a_model_call_past_the_script_is_refused_and_never_answered_with_something_invented(
    standin: StandIn,
) -> None:
    standin.script("turn a", [_text("only")])
    assert _post(standin)[0] == 200
    status, (error,) = _post(standin)
    assert status == 500
    assert error["error"]["message"] == UNSCRIPTED
    assert _post(standin)[0] == 500
    assert standin.problems("turn a") == (UNSCRIPTED,), "the same reason is reported once"
    assert standin.problems("another turn") == ()
    assert [entry.status for entry in standin.requests(MODEL_CALL)] == [200, 500, 500]


def test_scripting_a_turn_replaces_what_was_left_and_labels_what_arrives(
    standin: StandIn,
) -> None:
    standin.script("turn a", [_text("unused")])
    standin.script("turn b", [_text("b")])
    assert standin.unused() == 1
    _status, events = _post(standin)
    assert events[1]["item"]["content"][0]["text"] == "b"
    assert [entry.turn for entry in standin.requests()] == ["turn b"]


@pytest.mark.parametrize(
    ("tools", "expected"),
    [
        (
            _EXEC_COMMAND,
            {"type": "function_call", "name": "exec_command", "arguments": '{"cmd": "ls -a"}'},
        ),
        (
            [{"type": "function", "name": "shell_command"}],
            {"type": "function_call", "name": "shell_command", "arguments": '{"command": "ls -a"}'},
        ),
        (
            [{"type": "function", "name": "shell"}],
            {
                "type": "function_call",
                "name": "shell",
                "arguments": '{"command": ["bash", "-lc", "ls -a"]}',
            },
        ),
        (
            [{"type": "local_shell"}],
            {
                "type": "local_shell_call",
                "action": {"type": "exec", "command": ["bash", "-lc", "ls -a"]},
            },
        ),
        (
            [{"type": "function", "name": "shell"}, *_EXEC_COMMAND, {"type": "web_search"}],
            {"type": "function_call", "name": "exec_command", "arguments": '{"cmd": "ls -a"}'},
        ),
    ],
)
def test_a_shell_call_is_written_for_the_shell_tool_the_request_offers(
    standin: StandIn, tools: list[dict[str, Any]], expected: dict[str, Any]
) -> None:
    standin.script("turn a", [ModelResponse((Output("shell", "ls -a"),))])
    status, events = _post(standin, tools)
    assert status == 200
    item = events[1]["item"]
    assert {key: item[key] for key in expected} == expected
    assert item["status"] == "completed"
    assert item["call_id"]
    assert item["call_id"] != item["id"]


def test_a_shell_call_with_no_known_shell_tool_on_offer_is_refused_and_stays_scripted(
    standin: StandIn,
) -> None:
    standin.script("turn a", [ModelResponse((Output("shell", "ls"),))])
    status, (error,) = _post(standin, [{"type": "function", "name": "run_in_terminal"}])
    assert status == 500
    assert "offers no shell tool the stand-in can call" in error["error"]["message"]
    assert "offered: run_in_terminal" in error["error"]["message"]
    assert all(name in error["error"]["message"] for name, _write in SHELL_TOOLS)
    assert standin.unused() == 1, "a response that was not sent is not used up"
    assert len(standin.problems("turn a")) == 1


def test_a_reasoning_item_carries_a_summary_an_empty_content_list_and_opaque_reasoning() -> None:
    response = ModelResponse((Output("reasoning", "think"), Output("message", "done")))
    events = response_events(response, (), serial=7)
    reasoning = events[1]["item"]
    assert reasoning["type"] == "reasoning"
    assert reasoning["summary"] == [{"type": "summary_text", "text": "think"}]
    assert reasoning["content"] == []
    assert isinstance(reasoning["encrypted_content"], str)
    assert reasoning["encrypted_content"]
    assert [event.get("output_index") for event in events] == [None, 0, 1, None]
    assert len({event["item"]["id"] for event in events[1:3]}) == 2


def test_an_output_kind_the_stand_in_does_not_know_is_an_error_not_an_empty_answer() -> None:
    with pytest.raises(UnscriptableError, match="unknown output kind 'image'"):
        response_events(ModelResponse((Output("image", "x"),)), (), serial=1)


def test_the_tools_on_offer_are_read_from_a_body_of_any_shape() -> None:
    body = {
        "tools": [
            {"type": "function", "name": "exec_command"},
            {"type": "web_search"},
            {"type": "function"},
            "not a tool",
        ]
    }
    assert offered_tools(body) == ("exec_command", "web_search")
    assert offered_tools({"tools": "none"}) == ()
    assert offered_tools(None) == ()
    assert offered_tools(["tools"]) == ()


def test_the_model_asked_for_is_read_from_a_body_of_any_shape() -> None:
    assert asked_model({"model": "a-model", "input": "a prompt"}) == "a-model"
    assert asked_model({"model": {"name": "a-model"}}) == ""
    assert asked_model({"input": "a prompt"}) == ""
    assert asked_model(None) == ""
    assert asked_model(["model"]) == ""


def test_a_compressed_request_body_is_read_for_its_tools(standin: StandIn) -> None:
    standin.script("turn a", [ModelResponse((Output("shell", "ls"),))])
    status, events = _post(standin, _EXEC_COMMAND, compress=True)
    assert status == 200
    assert events[1]["item"]["name"] == "exec_command"


def test_a_model_call_is_recognized_under_any_prefix_and_with_a_query(standin: StandIn) -> None:
    standin.script("turn a", [_text("a"), _text("b")])
    assert _post(standin, path="/responses?beta=1")[0] == 200
    assert _post(standin, path="/responses/")[0] == 200
    assert [entry.kind for entry in standin.requests()] == [MODEL_CALL, MODEL_CALL]


def test_a_call_addressed_to_another_host_is_refused_and_logged_as_outbound(
    standin: StandIn,
) -> None:
    standin.script("turn a", [_text("unused")])
    assert _raw(standin, "CONNECT", "telemetry.invalid:443") == 403
    assert _raw(standin, "POST", "http://api.invalid/v1/responses") == 403
    assert _raw(standin, "GET", "http://telemetry.invalid/ping") == 403
    outbound = standin.requests(OUTBOUND_CALL)
    assert [(entry.method, entry.target, entry.status) for entry in outbound] == [
        ("CONNECT", "telemetry.invalid:443", 403),
        ("POST", "http://api.invalid/v1/responses", 403),
        ("GET", "http://telemetry.invalid/ping", 403),
    ]
    assert standin.unused() == 1, "a model call for another host is not answered from the script"
    assert standin.requests(MODEL_CALL) == ()


def test_another_path_on_the_stand_in_is_a_side_call_and_gets_no_invented_answer(
    standin: StandIn,
) -> None:
    assert _raw(standin, "GET", "/v1/models?client_version=1.2.3") == 404
    assert _raw(standin, "GET", "/v1/responses") == 404, "only a POST is a model call"
    assert _raw(standin, "HEAD", "/") == 404
    assert [(entry.kind, entry.target) for entry in standin.requests()] == [
        (SIDE_CALL, "/v1/models?client_version=1.2.3"),
        (SIDE_CALL, "/v1/responses"),
        (SIDE_CALL, "/"),
    ]


def test_the_log_holds_what_was_asked_and_how_it_was_answered_and_no_header_or_prompt(
    standin: StandIn, tmp_path: Path
) -> None:
    standin.script("turn a", [_text("answer text the log must not hold")])
    _post(standin)
    _raw(standin, "CONNECT", "telemetry.invalid:443")
    log = tmp_path / "requests.jsonl"
    standin.write_log(log)
    written = log.read_text(encoding="utf-8")
    assert [json.loads(line) for line in written.splitlines()] == [
        {
            "turn": "turn a",
            "method": "POST",
            "target": "/v1/responses",
            "kind": "model",
            "status": 200,
            "note": "",
            # The one member of a body the log keeps: the name of the model the call asked for.
            "model": "m",
        },
        {
            "turn": "turn a",
            "method": "CONNECT",
            "target": "telemetry.invalid:443",
            "kind": "outbound",
            "status": 403,
            "note": "",
            "model": "",
        },
    ]
    for secret in (_KEY, _PROMPT, "answer text"):
        assert secret not in written


def test_the_stand_in_listens_on_the_loopback_interface_only(standin: StandIn) -> None:
    address = urlsplit(standin.address)
    assert address.hostname == "127.0.0.1"
    assert address.port
    assert standin.base_url == f"{standin.address}/v1"

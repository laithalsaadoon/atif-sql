# SPDX-License-Identifier: Apache-2.0

"""The stand-in Messages endpoint, spoken to over HTTP: what it answers and what it logs.

Every request here goes to a loopback port of the test's own stand-in.
"""

from __future__ import annotations

import http.client
import json
from typing import TYPE_CHECKING, Any

import pytest

from atif_conformance.live_claude.scenarios import parse_scenario
from atif_conformance.live_claude.standin import Exchange, Kind, StandIn, find_turn

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

_SCENARIO = parse_scenario(
    json.dumps(
        {
            "name": "sample",
            "summary": "a tool call, with a sub-agent script beside it",
            "allowed_tools": ["Read"],
            "files": {},
            "prompts": ["sample marker: go"],
            "scripts": [
                {
                    "marker": "sample marker",
                    "turns": [
                        {
                            "content": [
                                {"type": "thinking", "thinking": "plan", "signature": "c2ln"},
                                {"type": "text", "text": "Reading."},
                                {"type": "tool_use", "name": "Read", "input": {"file_path": "/x"}},
                            ]
                        },
                        {"content": [{"type": "text", "text": "Done."}]},
                    ],
                },
                {"marker": "delegated", "turns": [{"content": [{"type": "text", "text": "Sub."}]}]},
            ],
        }
    ),
    "sample.json",
)

_TOOLS = [{"name": "Read", "input_schema": {"type": "object"}}]


def _first(prompt: str = "sample marker: go") -> list[dict[str, Any]]:
    """A conversation's opening: the prompt behind a reminder block, as the CLI sends it."""
    reminder = {"type": "text", "text": "<system-reminder>context</system-reminder>"}
    return [{"role": "user", "content": [reminder, {"type": "text", "text": prompt}]}]


def _after_tool(tool_use_id: str) -> list[dict[str, Any]]:
    return [
        *_first(),
        {"role": "system", "content": [{"type": "text", "text": "environment"}]},
        {"role": "assistant", "content": [{"type": "tool_use", "id": tool_use_id, "name": "Read"}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tool_use_id}]},
    ]


@pytest.fixture
def standin(tmp_path: Path) -> Iterator[StandIn]:
    with StandIn(tmp_path / "requests.jsonl") as running:
        running.use(_SCENARIO)
        yield running


def _request(
    standin: StandIn, method: str, target: str, body: dict[str, Any] | None = None
) -> tuple[int, str, bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", standin.port, timeout=10)
    try:
        payload = json.dumps(body).encode() if body is not None else None
        headers = {"content-type": "application/json", "user-agent": "test-client/1"}
        connection.request(method, target, body=payload, headers=headers)
        response = connection.getresponse()
        return response.status, response.getheader("content-type") or "", response.read()
    finally:
        connection.close()


def _messages(standin: StandIn, messages: list[dict[str, Any]], **fields: Any) -> dict[str, Any]:
    body = {"model": "claude-sonnet-5", "max_tokens": 64, "tools": _TOOLS, "messages": messages}
    status, _kind, raw = _request(standin, "POST", "/v1/messages?beta=true", {**body, **fields})
    assert status == 200
    return json.loads(raw)


def _events(raw: bytes) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for chunk in raw.decode().strip().split("\n\n"):
        name, data = chunk.split("\n")
        event = json.loads(data.removeprefix("data: "))
        assert name == f"event: {event['type']}"
        events.append(event)
    return events


class TestScriptedTurns:
    def test_the_first_request_gets_the_first_turn_and_the_answer_to_its_tool_gets_the_next(
        self, standin: StandIn
    ) -> None:
        first = _messages(standin, _first())
        assert [block["type"] for block in first["content"]] == ["thinking", "text", "tool_use"]
        assert (first["role"], first["type"], first["model"]) == (
            "assistant",
            "message",
            "claude-sonnet-5",
        )
        assert first["stop_reason"] == "tool_use"
        assert first["content"][2]["input"] == {"file_path": "/x"}
        assert first["usage"]["output_tokens"] > 0
        assert first["usage"]["input_tokens"] > 0
        second = _messages(standin, _after_tool(first["content"][2]["id"]))
        assert second["content"] == [{"type": "text", "text": "Done."}]
        assert second["stop_reason"] == "end_turn"
        assert second["id"] != first["id"]
        assert [(e.kind, e.marker, e.turn) for e in standin.exchanges] == [
            (Kind.SCRIPTED, "sample marker", 0),
            (Kind.SCRIPTED, "sample marker", 1),
        ]

    def test_a_retry_of_a_request_gets_the_same_turn_and_every_tool_call_its_own_id(
        self, standin: StandIn
    ) -> None:
        first, again = _messages(standin, _first()), _messages(standin, _first())
        assert [block["type"] for block in again["content"]] == ["thinking", "text", "tool_use"]
        assert first["content"][2]["id"] != again["content"][2]["id"]
        assert first["content"][2]["id"].startswith("toolu_")
        assert first["id"].startswith("msg_")

    def test_a_sub_agents_conversation_finds_its_own_script(self, standin: StandIn) -> None:
        answer = _messages(standin, _first("delegated: count the lines"))
        assert answer["content"] == [{"type": "text", "text": "Sub."}]
        assert standin.exchanges[-1] == Exchange(
            scenario="sample",
            method="POST",
            target="/v1/messages",
            kind=Kind.SCRIPTED,
            marker="delegated",
            turn=0,
            model="claude-sonnet-5",
            stream=False,
        )

    def test_a_first_message_that_is_plain_text_is_matched_too(self, standin: StandIn) -> None:
        answer = _messages(standin, [{"role": "user", "content": "delegated, as a string"}])
        assert answer["content"][0]["text"] == "Sub."

    def test_thinking_text_is_withheld_when_the_request_asks_for_it_not_to_be_shown(
        self, standin: StandIn
    ) -> None:
        shown = _messages(standin, _first(), thinking={"type": "adaptive"})
        hidden = _messages(standin, _first(), thinking={"type": "adaptive", "display": "omitted"})
        assert shown["content"][0] == {"type": "thinking", "thinking": "plan", "signature": "c2ln"}
        assert hidden["content"][0] == {"type": "thinking", "thinking": "", "signature": "c2ln"}

    def test_a_thinking_block_marked_shown_keeps_its_text_whatever_the_request_asks(
        self, standin: StandIn
    ) -> None:
        document = {
            "name": "shown",
            "summary": "a thinking block that is always sent with its text",
            "allowed_tools": [],
            "files": {},
            "prompts": ["shown marker"],
            "scripts": [
                {
                    "marker": "shown marker",
                    "turns": [
                        {
                            "content": [
                                {
                                    "type": "thinking",
                                    "thinking": "plan",
                                    "signature": "c2ln",
                                    "shown": True,
                                },
                                {"type": "text", "text": "Done."},
                            ]
                        }
                    ],
                }
            ],
        }
        standin.use(parse_scenario(json.dumps(document), "shown.json"))
        answer = _messages(
            standin, _first("shown marker"), thinking={"type": "adaptive", "display": "omitted"}
        )
        assert answer["content"][0] == {"type": "thinking", "thinking": "plan", "signature": "c2ln"}

    def test_a_request_past_the_last_turn_is_answered_and_logged_as_exhausted(
        self, standin: StandIn
    ) -> None:
        messages = [*_after_tool("t"), {"role": "assistant", "content": "Done."}, *_first("more")]
        answer = _messages(standin, messages)
        assert answer["stop_reason"] == "end_turn"
        assert (standin.exchanges[-1].kind, standin.exchanges[-1].turn) == (Kind.EXHAUSTED, 2)

    def test_a_request_that_matches_no_script_is_a_side_call(self, standin: StandIn) -> None:
        answer = _messages(
            standin, _first("write a title for this conversation"), model="claude-haiku-5"
        )
        assert [block["type"] for block in answer["content"]] == ["text"]
        assert answer["model"] == "claude-haiku-5"
        assert (standin.exchanges[-1].kind, standin.exchanges[-1].marker) == (Kind.SIDE, None)
        standin.use(None)
        _messages(standin, _first())
        assert standin.exchanges[-1].kind is Kind.SIDE, "no scenario in use, so nothing is scripted"
        assert standin.exchanges[-1].scenario is None

    def test_a_request_that_offers_no_tools_is_never_answered_with_a_tool_call(
        self, standin: StandIn
    ) -> None:
        answer = _messages(standin, _first(), tools=[])
        assert [block["type"] for block in answer["content"]] == ["text"]
        assert standin.exchanges[-1].kind is Kind.SIDE

    def test_find_turn_counts_only_assistant_messages(self) -> None:
        found = find_turn(_SCENARIO, {"messages": _after_tool("t")})
        assert found is not None
        assert (found[0].marker, found[1]) == ("sample marker", 1)
        assert find_turn(_SCENARIO, {"messages": "not a list"}) is None
        assert find_turn(None, {"messages": _first()}) is None


class TestStream:
    def test_a_streamed_answer_is_the_same_message_as_events(self, standin: StandIn) -> None:
        body = {"model": "m", "stream": True, "tools": _TOOLS, "messages": _first()}
        status, kind, raw = _request(standin, "POST", "/v1/messages", body)
        assert (status, kind) == (200, "text/event-stream")
        events = _events(raw)
        assert [event["type"] for event in events] == [
            "message_start",
            "content_block_start",
            "content_block_delta",
            "content_block_delta",
            "content_block_stop",
            "content_block_start",
            "content_block_delta",
            "content_block_stop",
            "content_block_start",
            "content_block_delta",
            "content_block_stop",
            "message_delta",
            "message_stop",
        ]
        start = events[0]["message"]
        assert (start["content"], start["stop_reason"], start["role"]) == ([], None, "assistant")
        deltas = [event["delta"] for event in events if event["type"] == "content_block_delta"]
        assert deltas == [
            {"type": "thinking_delta", "thinking": "plan"},
            {"type": "signature_delta", "signature": "c2ln"},
            {"type": "text_delta", "text": "Reading."},
            {"type": "input_json_delta", "partial_json": '{"file_path": "/x"}'},
        ]
        tool = events[8]["content_block"]
        assert (tool["type"], tool["name"], tool["input"]) == ("tool_use", "Read", {})
        assert [event["index"] for event in events if event["type"] == "content_block_stop"] == [
            0,
            1,
            2,
        ]
        assert events[-2]["delta"] == {"stop_reason": "tool_use", "stop_sequence": None}
        assert events[-2]["usage"]["output_tokens"] > 0
        assert standin.exchanges[-1].stream is True

    def test_a_request_that_does_not_ask_for_a_stream_gets_one_json_message(
        self, standin: StandIn
    ) -> None:
        status, kind, raw = _request(
            standin, "POST", "/v1/messages", {"model": "m", "tools": _TOOLS, "messages": _first()}
        )
        assert (status, kind) == (200, "application/json")
        assert json.loads(raw)["type"] == "message"


class TestOtherRoutes:
    def test_a_token_count_is_answered(self, standin: StandIn) -> None:
        status, _kind, raw = _request(
            standin, "POST", "/v1/messages/count_tokens?beta=true", {"model": "m", "messages": []}
        )
        assert status == 200
        assert json.loads(raw)["input_tokens"] > 0
        assert standin.exchanges[-1].kind is Kind.COUNT_TOKENS

    def test_a_route_the_stand_in_does_not_serve_is_a_404_in_the_apis_error_shape(
        self, standin: StandIn
    ) -> None:
        for method, target in (("GET", "/v1/models"), ("POST", "/api/event_logging/batch")):
            status, _kind, raw = _request(standin, method, target, {} if method == "POST" else None)
            assert status == 404
            assert json.loads(raw)["error"]["type"] == "not_found_error"
        assert [(e.kind, e.method, e.target) for e in standin.exchanges] == [
            (Kind.UNKNOWN, "GET", "/v1/models"),
            (Kind.UNKNOWN, "POST", "/api/event_logging/batch"),
        ]

    def test_a_body_that_is_not_a_json_object_is_a_400(self, standin: StandIn) -> None:
        connection = http.client.HTTPConnection("127.0.0.1", standin.port, timeout=10)
        connection.request("POST", "/v1/messages", body=b"[1, 2]")
        response = connection.getresponse()
        assert response.status == 400
        assert json.loads(response.read())["error"]["type"] == "invalid_request_error"
        connection.close()

    def test_a_chunked_body_is_read(self, standin: StandIn) -> None:
        body = json.dumps({"model": "m", "tools": _TOOLS, "messages": _first()}).encode()
        connection = http.client.HTTPConnection("127.0.0.1", standin.port, timeout=10)
        connection.request(
            "POST",
            "/v1/messages",
            body=iter([body[:20], body[20:]]),
            encode_chunked=True,
            headers={"transfer-encoding": "chunked"},
        )
        response = connection.getresponse()
        assert response.status == 200
        assert json.loads(response.read())["stop_reason"] == "tool_use"
        connection.close()

    def test_several_requests_on_one_connection_are_each_answered(self, standin: StandIn) -> None:
        connection = http.client.HTTPConnection("127.0.0.1", standin.port, timeout=10)
        for _ in range(3):
            body = json.dumps({"model": "m", "stream": True, "tools": _TOOLS, "messages": _first()})
            connection.request("POST", "/v1/messages", body=body.encode())
            response = connection.getresponse()
            assert response.status == 200
            response.read()
        connection.close()
        assert len(standin.exchanges) == 3


class TestOtherHosts:
    def test_a_request_for_another_host_is_refused_and_logged(self, standin: StandIn) -> None:
        refused = [
            _request(standin, "CONNECT", "api.anthropic.com:443"),
            _request(standin, "GET", "http://telemetry.example.invalid/ping"),
            _request(standin, "POST", "https://api.anthropic.com/v1/messages", {"messages": []}),
            _request(standin, "POST", f"http://127.0.0.1:{standin.port + 1}/v1/messages", {}),
        ]
        assert [status for status, _kind, _raw in refused] == [403, 403, 403, 403]
        assert json.loads(refused[1][2])["error"]["type"] == "permission_error"
        assert [(e.kind, e.method, e.target) for e in standin.exchanges] == [
            (Kind.OUTSIDE, "CONNECT", "api.anthropic.com:443"),
            (Kind.OUTSIDE, "GET", "telemetry.example.invalid:80"),
            (Kind.OUTSIDE, "POST", "api.anthropic.com:443"),
            (Kind.OUTSIDE, "POST", f"127.0.0.1:{standin.port + 1}"),
        ]

    def test_a_proxy_style_request_for_the_stand_in_itself_is_served(
        self, standin: StandIn
    ) -> None:
        target = f"{standin.url}/v1/messages?beta=true"
        status, _kind, raw = _request(
            standin, "POST", target, {"model": "m", "tools": _TOOLS, "messages": _first()}
        )
        assert status == 200
        assert json.loads(raw)["stop_reason"] == "tool_use"
        assert standin.exchanges[-1].target == "/v1/messages"


class TestLog:
    def test_the_log_file_holds_the_shape_of_each_request_and_none_of_its_text(
        self, standin: StandIn, tmp_path: Path
    ) -> None:
        _messages(standin, _after_tool("t"), thinking={"type": "adaptive"}, system="be brief")
        _request(standin, "GET", "/v1/models")
        lines = (tmp_path / "requests.jsonl").read_text("utf-8").splitlines()
        first, second = (json.loads(line) for line in lines)
        assert first == {
            "scenario": "sample",
            "method": "POST",
            "target": "/v1/messages",
            "answered": "scripted",
            "marker": "sample marker",
            "turn": 1,
            "model": "claude-sonnet-5",
            "stream": False,
            "headers": {"user-agent": "test-client/1"},
            "request": {
                "keys": ["max_tokens", "messages", "model", "system", "thinking", "tools"],
                "max_tokens": 64,
                "thinking": {"type": "adaptive"},
                "tools": ["Read"],
                "roles": ["user", "system", "assistant", "user"],
            },
        }
        assert (second["answered"], second["request"]) == ("unknown", None)

    def test_a_stand_in_without_a_log_file_still_keeps_its_exchanges(self) -> None:
        with StandIn() as running:
            assert running.url == f"http://127.0.0.1:{running.port}"
            _messages(running, _first())
            assert [exchange.kind for exchange in running.exchanges] == [Kind.SIDE]

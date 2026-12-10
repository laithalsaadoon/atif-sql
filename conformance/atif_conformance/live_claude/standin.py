# SPDX-License-Identifier: Apache-2.0

"""A stand-in for the Anthropic Messages endpoint that replays a scenario's scripted turns.

The CLI is started with ``ANTHROPIC_BASE_URL`` pointing here, so every model
request it makes arrives at this server instead of a model. The server is
``http.server`` on a loopback port of the kernel's choosing, in a thread of
the process that runs the tool.

WHAT IT ANSWERS

* ``POST /v1/messages``: the scripted turn the request has reached (see
  :mod:`.scenarios` for how a request finds its script and its turn), as a
  server-sent event stream when the request sets ``stream`` and as one JSON
  message otherwise. A request that matches no script (a side call such as a
  title or a probe) gets a one-line text answer.
* ``POST /v1/messages/count_tokens``: a fixed count.
* Anything else on this host: 404, in the API's error shape.
* A request for another host: 403. The CLI is also started with the proxy
  variables pointing here, so a call it tries to make to any other host
  arrives as a ``CONNECT`` or an absolute-URI request, is refused, and is
  logged. That is how a recording shows that nothing left the loopback
  interface.

WHAT IT KEEPS. One :class:`Exchange` per request received: the route, how it
was answered, the scenario, script and turn, and the model the request named.
The recorder reads that log to check that every scripted turn was asked for.
When given a log file it also writes one JSON line per request with the
request's structure (its keys, tool names, message roles, a few headers) and
none of its text, which is what a maintainer reads when a new CLI release
asks for something the stand-in doesn't serve.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from enum import StrEnum
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer
from typing import TYPE_CHECKING, Any, Final, Self, cast, override
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from pathlib import Path
    from types import TracebackType

    from atif_conformance.live_claude.scenarios import Scenario, Script, Turn

_LOOPBACK_HOSTS: Final = frozenset({"127.0.0.1", "localhost", "::1"})
_MESSAGES_PATH: Final = "/v1/messages"
_COUNT_TOKENS_PATH: Final = "/v1/messages/count_tokens"

#: The token usage every scripted answer reports. The numbers are made up; they are nonzero so
#: the session's steps carry usage for the converter to price, and the report's `values` row
#: asks the converted trajectory for exactly these counts back.
USAGE: Final[dict[str, int]] = {
    "input_tokens": 120,
    "cache_creation_input_tokens": 0,
    "cache_read_input_tokens": 2400,
    "output_tokens": 48,
}
#: How often the serving thread looks for the request to stop, in seconds: what leaving the
#: stand-in costs at most.
_POLL_SECONDS: Final = 0.02
#: What a request that matches no script is answered with.
_SIDE_TEXT: Final = "Stand-in answer."
#: The headers of a request the log file keeps: the ones that name the client and the API surface.
_LOGGED_HEADERS: Final = ("user-agent", "anthropic-version", "anthropic-beta")


class Kind(StrEnum):
    """How the stand-in answered a request."""

    #: A scripted turn was sent.
    SCRIPTED = "scripted"
    #: The request matched a script and asked for a turn past its last one.
    EXHAUSTED = "exhausted"
    #: A Messages request that matched no script: answered with one line of text.
    SIDE = "side"
    #: A token count.
    COUNT_TOKENS = "count-tokens"
    #: A route on this host the stand-in does not serve: 404.
    UNKNOWN = "unknown"
    #: A request for another host, sent here through the proxy variables: refused.
    OUTSIDE = "outside"


@dataclass(frozen=True, slots=True)
class Exchange:
    """One request the stand-in received and how it answered.

    ``target`` is the request path without its query, or ``host:port`` for a
    refused request to another host. ``marker`` and ``turn`` say which script
    and which of its turns a Messages request reached.
    """

    scenario: str | None
    method: str
    target: str
    kind: Kind
    marker: str | None = None
    turn: int | None = None
    model: str | None = None
    stream: bool = False


def first_user_texts(messages: list[Any]) -> list[str]:
    """Every piece of text in the first user message of a conversation."""
    for raw in messages:
        if not isinstance(raw, dict):
            continue
        message = cast("dict[str, Any]", raw)
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return [content]
        texts: list[str] = []
        for raw_block in cast("list[Any]", content) if isinstance(content, list) else []:
            if not isinstance(raw_block, dict):
                continue
            text = cast("dict[str, Any]", raw_block).get("text")
            if isinstance(text, str):
                texts.append(text)
        return texts
    return []


def find_turn(scenario: Scenario | None, request: dict[str, Any]) -> tuple[Script, int] | None:
    """The script a Messages request belongs to and the index of the turn it has reached.

    ``None`` when no script's marker is in the conversation's first user
    message. The index can be past the script's last turn; the caller decides
    what that means.
    """
    if scenario is None:
        return None
    raw_messages = request.get("messages")
    messages = cast("list[Any]", raw_messages) if isinstance(raw_messages, list) else []
    texts = first_user_texts(messages)
    for script in scenario.scripts:
        if any(script.marker in text for text in texts):
            answered = sum(
                1
                for message in messages
                if isinstance(message, dict)
                and cast("dict[str, Any]", message).get("role") == "assistant"
            )
            return script, answered
    return None


def build_message(content: list[dict[str, Any]], *, model: str, message_id: str) -> dict[str, Any]:
    """A Messages API response body holding ``content``."""
    calls_a_tool = any(block["type"] == "tool_use" for block in content)
    return {
        "id": message_id,
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content,
        "stop_reason": "tool_use" if calls_a_tool else "end_turn",
        "stop_sequence": None,
        "usage": dict(USAGE),
    }


def _block_events(index: int, block: dict[str, Any]) -> list[dict[str, Any]]:
    """The stream events of one content block: its start, its deltas, its stop."""
    kind = block["type"]
    if kind == "tool_use":
        start = {**block, "input": {}}
        deltas = [{"type": "input_json_delta", "partial_json": json.dumps(block["input"])}]
    elif kind == "thinking":
        start = {"type": "thinking", "thinking": "", "signature": ""}
        deltas = [{"type": "signature_delta", "signature": block["signature"]}]
        if block["thinking"]:
            deltas.insert(0, {"type": "thinking_delta", "thinking": block["thinking"]})
    else:
        start = {"type": "text", "text": ""}
        deltas = [{"type": "text_delta", "text": block["text"]}]
    return [
        {"type": "content_block_start", "index": index, "content_block": start},
        *({"type": "content_block_delta", "index": index, "delta": delta} for delta in deltas),
        {"type": "content_block_stop", "index": index},
    ]


def stream_events(message: dict[str, Any]) -> list[dict[str, Any]]:
    """``message`` as the events of a Messages API stream, in order."""
    opening = {
        **message,
        "content": [],
        "stop_reason": None,
        "usage": {**message["usage"], "output_tokens": 1},
    }
    events: list[dict[str, Any]] = [{"type": "message_start", "message": opening}]
    for index, block in enumerate(message["content"]):
        events.extend(_block_events(index, block))
    events.append(
        {
            "type": "message_delta",
            "delta": {"stop_reason": message["stop_reason"], "stop_sequence": None},
            "usage": message["usage"],
        }
    )
    events.append({"type": "message_stop"})
    return events


def encode_stream(events: list[dict[str, Any]]) -> bytes:
    """Events as the bytes of a ``text/event-stream`` body."""
    return "".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
    ).encode()


def _error_body(kind: str, message: str) -> bytes:
    return json.dumps({"type": "error", "error": {"type": kind, "message": message}}).encode()


def _structure(request: dict[str, Any]) -> dict[str, Any]:
    """What the log file keeps of a request body: names and counts, never its text."""
    tools = request.get("tools")
    messages = request.get("messages")
    return {
        "keys": sorted(request),
        "max_tokens": request.get("max_tokens"),
        "thinking": request.get("thinking"),
        "tools": [
            cast("dict[str, Any]", tool).get("name")
            for tool in (cast("list[Any]", tools) if isinstance(tools, list) else [])
            if isinstance(tool, dict)
        ],
        "roles": [
            cast("dict[str, Any]", message).get("role")
            for message in (cast("list[Any]", messages) if isinstance(messages, list) else [])
            if isinstance(message, dict)
        ],
    }


class StandIn:
    """The stand-in server: start it, point the CLI at :attr:`url`, read :attr:`exchanges`.

    Use it as a context manager. :meth:`use` names the scenario whose scripts
    answer from then on; with none in use, every Messages request is a side
    call.
    """

    def __init__(self, log_file: Path | None = None) -> None:
        self._log_file = log_file
        self._lock = threading.Lock()
        self._scenario: Scenario | None = None
        self._exchanges: list[Exchange] = []
        self._issued = 0
        self._server = _Server(self)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": _POLL_SECONDS},
            name="claude-stand-in",
            daemon=True,
        )

    def __enter__(self) -> Self:
        """Start serving."""
        self._thread.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Stop serving and close the socket."""
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()

    @property
    def port(self) -> int:
        """The loopback port the stand-in listens on."""
        return self._server.server_address[1]

    @property
    def url(self) -> str:
        """The base URL to give the CLI."""
        return f"http://127.0.0.1:{self.port}"

    @property
    def exchanges(self) -> tuple[Exchange, ...]:
        """Every request received so far, in arrival order."""
        with self._lock:
            return tuple(self._exchanges)

    def use(self, scenario: Scenario | None) -> None:
        """Answer from ``scenario``'s scripts from now on."""
        with self._lock:
            self._scenario = scenario

    def is_own_host(self, host: str | None, port: int | None) -> bool:
        """Whether a request's host and port are this server's."""
        return host in _LOOPBACK_HOSTS and port == self.port

    def record(
        self,
        method: str,
        target: str,
        kind: Kind,
        *,
        headers: dict[str, str] | None = None,
        request: dict[str, Any] | None = None,
        marker: str | None = None,
        turn: int | None = None,
    ) -> None:
        """Add one request to the log, and to the log file when there is one."""
        body = request or {}
        model = body.get("model")
        with self._lock:
            exchange = Exchange(
                scenario=self._scenario.name if self._scenario is not None else None,
                method=method,
                target=target,
                kind=kind,
                marker=marker,
                turn=turn,
                model=model if isinstance(model, str) else None,
                stream=body.get("stream") is True,
            )
            self._exchanges.append(exchange)
            if self._log_file is None:
                return
            line = {
                "scenario": exchange.scenario,
                "method": method,
                "target": target,
                "answered": kind.value,
                "marker": marker,
                "turn": turn,
                "model": exchange.model,
                "stream": exchange.stream,
                "headers": headers or {},
                "request": _structure(body) if request is not None else None,
            }
            with self._log_file.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(line) + "\n")

    def answer(self, request: dict[str, Any]) -> tuple[Kind, str | None, int | None, list[Any]]:
        """How to answer a Messages request: the kind, the script and turn, and the content."""
        with self._lock:
            scenario = self._scenario
        found = find_turn(scenario, request)
        side: list[Any] = [{"type": "text", "text": _SIDE_TEXT}]
        if found is None:
            return Kind.SIDE, None, None, side
        script, index = found
        if index >= len(script.turns):
            return Kind.EXHAUSTED, script.marker, index, side
        turn = script.turns[index]
        if turn.calls_a_tool and not request.get("tools"):
            # A request that offers no tools is not the conversation's next step, whatever its
            # first message says, and a tool call is no answer to it.
            return Kind.SIDE, None, None, side
        return Kind.SCRIPTED, script.marker, index, self._content(turn, request)

    def next_id(self, prefix: str) -> str:
        """An identifier no other answer of this server carries."""
        with self._lock:
            self._issued += 1
            return f"{prefix}_standin{self._issued:06d}"

    def _content(self, turn: Turn, request: dict[str, Any]) -> list[Any]:
        thinking = request.get("thinking")
        omitted = isinstance(thinking, dict) and (
            cast("dict[str, Any]", thinking).get("display") == "omitted"
        )
        content: list[Any] = []
        for block in turn.content:
            if block["type"] == "tool_use":
                content.append({"id": self.next_id("toolu"), **block})
            elif block["type"] == "thinking":
                # The API returns a thinking block without its text, signature only, to a
                # request that asks for thinking not to be displayed. A scripted block marked
                # `shown` keeps its text anyway, which is the block an interactive session gets.
                withheld = omitted and block.get("shown") is not True
                content.append(
                    {
                        "type": "thinking",
                        "thinking": "" if withheld else block["thinking"],
                        "signature": block["signature"],
                    }
                )
            else:
                content.append(dict(block))
        return content


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, standin: StandIn) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.standin = standin

    @override
    def server_bind(self) -> None:
        # HTTPServer.server_bind also looks up the host's name, which can take seconds on a
        # machine with a slow resolver. The stand-in is the loopback address and needs no name.
        TCPServer.server_bind(self)
        self.server_name = "127.0.0.1"
        self.server_port = self.server_address[1]


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @override
    def log_message(self, format: str, *args: Any) -> None:
        """Keep the request line off stderr: the stand-in's own log records it."""

    @property
    def _standin(self) -> StandIn:
        return cast("_Server", self.server).standin

    def _kept_headers(self) -> dict[str, str]:
        return {name: value for name in _LOGGED_HEADERS if (value := self.headers.get(name))}

    def _body(self) -> bytes:
        if "chunked" in (self.headers.get("transfer-encoding") or "").lower():
            chunks: list[bytes] = []
            while size := int(self.rfile.readline().split(b";")[0].strip() or b"0", 16):
                chunks.append(self.rfile.read(size))
                self.rfile.readline()
            while self.rfile.readline().strip():
                pass
            return b"".join(chunks)
        length = int(self.headers.get("content-length") or 0)
        return self.rfile.read(length) if length else b""

    def _send(
        self, status: HTTPStatus, body: bytes, content_type: str = "application/json"
    ) -> None:
        self.send_response(status)
        self.send_header("content-type", content_type)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _local_path(self) -> str | None:
        """The request's path on this host, or ``None`` after refusing one for another host."""
        target = self.path
        if self.command == "CONNECT":
            self._refuse(target)
            return None
        if "://" in target:
            url = urlsplit(target)
            port = url.port or (443 if url.scheme == "https" else 80)
            if not self._standin.is_own_host(url.hostname, port):
                self._refuse(f"{url.hostname}:{port}")
                return None
            target = url.path
        return target.split("?", 1)[0]

    def _refuse(self, target: str) -> None:
        self._body()
        self._standin.record(self.command, target, Kind.OUTSIDE, headers=self._kept_headers())
        self._send(
            HTTPStatus.FORBIDDEN,
            _error_body("permission_error", "the stand-in does not forward requests"),
        )

    def _unknown(self, path: str) -> None:
        self._standin.record(self.command, path, Kind.UNKNOWN, headers=self._kept_headers())
        self._send(
            HTTPStatus.NOT_FOUND,
            _error_body("not_found_error", "the stand-in does not serve this route"),
        )

    def _other(self) -> None:
        path = self._local_path()
        if path is not None:
            self._body()
            self._unknown(path)

    do_GET = do_HEAD = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_CONNECT = _other  # noqa: N815 - the names http.server dispatches to

    def do_POST(self) -> None:
        path = self._local_path()
        if path is None:
            return
        body = self._body()
        if path not in {_MESSAGES_PATH, _COUNT_TOKENS_PATH}:
            self._unknown(path)
            return
        try:
            parsed = json.loads(body)
        except ValueError:
            parsed = None
        if not isinstance(parsed, dict):
            self._standin.record("POST", path, Kind.UNKNOWN, headers=self._kept_headers())
            self._send(
                HTTPStatus.BAD_REQUEST,
                _error_body("invalid_request_error", "the request body is not a JSON object"),
            )
            return
        request = cast("dict[str, Any]", parsed)
        if path == _COUNT_TOKENS_PATH:
            self._standin.record(
                "POST", path, Kind.COUNT_TOKENS, headers=self._kept_headers(), request=request
            )
            self._send(HTTPStatus.OK, json.dumps({"input_tokens": USAGE["input_tokens"]}).encode())
            return
        kind, marker, turn, content = self._standin.answer(request)
        self._standin.record(
            "POST",
            path,
            kind,
            headers=self._kept_headers(),
            request=request,
            marker=marker,
            turn=turn,
        )
        model = request.get("model")
        message = build_message(
            content,
            model=model if isinstance(model, str) else "stand-in",
            message_id=self._standin.next_id("msg"),
        )
        if request.get("stream") is True:
            self._send(HTTPStatus.OK, encode_stream(stream_events(message)), "text/event-stream")
        else:
            self._send(HTTPStatus.OK, json.dumps(message).encode())


__all__ = [
    "USAGE",
    "Exchange",
    "Kind",
    "StandIn",
    "build_message",
    "encode_stream",
    "find_turn",
    "first_user_texts",
    "stream_events",
]

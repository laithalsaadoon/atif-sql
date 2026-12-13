# SPDX-License-Identifier: Apache-2.0

"""A stand-in for the model endpoint Codex talks to, on the loopback interface.

Codex is configured with a custom model provider whose ``base_url`` is this
server and whose wire API is ``responses`` (the OpenAI Responses API, the one
wire API current Codex releases speak). The server does three things:

* A MODEL CALL, ``POST <base>/responses``, is answered with the next scripted
  response as a server-sent event stream: ``response.created``, one
  ``response.output_item.done`` per item, ``response.completed`` with the
  token usage. That is the smallest stream Codex completes a turn on. A call
  that finds no scripted response left is answered with an error, never with
  an invented answer.
* AN OUTBOUND CALL is refused. The CLI is started with its proxy variables
  pointed at this server, so a request addressed to any other host (a
  ``CONNECT host:port`` for HTTPS, an absolute URL for HTTP) arrives here
  instead of leaving the machine. It gets a 403 and a line in the log, which
  is how a run shows that a release started calling somewhere new. This
  catches clients that honor the proxy variables; it is not a firewall.
* Anything else on the server's own address (a SIDE CALL, such as a model
  listing) gets a 404 and a line in the log.

Every request is logged with the scenario turn it arrived in. The log holds
the method, the target, what kind of call it was and how it was answered, and
for a model call the name of the model it asked for: never a header, and
nothing else of a body, so the placeholder key and the prompts stay out of
it.

A shell call is scripted as a command, and the server writes it in the form
of the shell tool the request offered (:data:`SHELL_TOOLS`), because the tool
the CLI offers the model has changed name and argument shape across releases.
"""

from __future__ import annotations

import gzip
import json
import threading
from dataclasses import asdict, dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any, Final, Self, cast, override

from atif_conformance.live_codex.scenarios import MESSAGE, REASONING, SHELL

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path
    from types import TracebackType

    from atif_conformance.live_codex.scenarios import ModelResponse, Output

#: The kinds of request the log tells apart.
MODEL_CALL: Final = "model"
SIDE_CALL: Final = "side"
OUTBOUND_CALL: Final = "outbound"

#: The path every model call ends in, under whatever prefix the base URL has.
_RESPONSES_SUFFIX: Final = "/responses"
#: The prefix of the base URL Codex is given.
_API_PREFIX: Final = "/v1"

#: The request methods the server answers.
_METHODS: Final = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "CONNECT")

#: The note on a model call that arrived after the turn's last scripted response was used.
UNSCRIPTED: Final = "a model call arrived with no scripted response left"

#: The status of a model call the stand-in could not answer from the script.
_FAILED: Final = int(HTTPStatus.INTERNAL_SERVER_ERROR)

#: What a reasoning item carries where the real API puts its encrypted reasoning. Codex
#: stores the value and sends it back unread, so any opaque text will do.
_OPAQUE_REASONING: Final = "c3RhbmQtaW4="


type ShellCall = Callable[[str, str, str], dict[str, Any]]


def _function_call(
    name: str, arguments: dict[str, Any], item_id: str, call_id: str
) -> dict[str, Any]:
    return {
        "type": "function_call",
        "id": item_id,
        "status": "completed",
        "call_id": call_id,
        "name": name,
        "arguments": json.dumps(arguments),
    }


def _exec_command(command: str, item_id: str, call_id: str) -> dict[str, Any]:
    return _function_call("exec_command", {"cmd": command}, item_id, call_id)


def _shell_command(command: str, item_id: str, call_id: str) -> dict[str, Any]:
    return _function_call("shell_command", {"command": command}, item_id, call_id)


def _shell(command: str, item_id: str, call_id: str) -> dict[str, Any]:
    return _function_call("shell", {"command": ["bash", "-lc", command]}, item_id, call_id)


def _local_shell(command: str, item_id: str, call_id: str) -> dict[str, Any]:
    return {
        "type": "local_shell_call",
        "id": item_id,
        "status": "completed",
        "call_id": call_id,
        "action": {"type": "exec", "command": ["bash", "-lc", command]},
    }


#: The shell tools Codex has offered a model, in the order the stand-in prefers them, each
#: with the function that writes a command as a call of it (command, item id, call id). A
#: tool is named by its function name, or by its type when it is not a function tool.
SHELL_TOOLS: Final[tuple[tuple[str, ShellCall], ...]] = (
    ("exec_command", _exec_command),
    ("shell_command", _shell_command),
    ("shell", _shell),
    ("local_shell", _local_shell),
)


class UnscriptableError(Exception):
    """A scripted response the stand-in cannot write for the request it was asked for."""


@dataclass(frozen=True, slots=True)
class LoggedRequest:
    """One request the stand-in received, and how it answered.

    ``turn`` is the label of the scenario turn that was running (empty when
    none was). ``target`` is the request path, or the ``host:port`` or URL of
    a call addressed elsewhere. ``note`` says why a model call was answered
    with an error, and ``model`` is the model name a model call asked for
    (empty when its body named none).
    """

    turn: str
    method: str
    target: str
    kind: str
    status: int
    note: str = ""
    model: str = ""


def asked_model(body: object) -> str:
    """The model name a model call asks for, or the empty string when its body names none."""
    if not isinstance(body, dict):
        return ""
    model = cast("dict[str, Any]", body).get("model")
    return model if isinstance(model, str) else ""


def offered_tools(body: object) -> tuple[str, ...]:
    """The names of the tools a model call offers: a function's name, else the tool's type."""
    if not isinstance(body, dict):
        return ()
    tools = cast("dict[str, Any]", body).get("tools")
    if not isinstance(tools, list):
        return ()
    names: list[str] = []
    for tool in cast("list[Any]", tools):
        if not isinstance(tool, dict):
            continue
        entry = cast("dict[str, Any]", tool)
        name = entry.get("name") if entry.get("type") == "function" else entry.get("type")
        if isinstance(name, str):
            names.append(name)
    return tuple(names)


def _item(output: Output, offered: Sequence[str], item_id: str, call_id: str) -> dict[str, Any]:
    if output.kind == MESSAGE:
        return {
            "type": "message",
            "id": f"msg_{item_id}",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": output.text, "annotations": []}],
        }
    if output.kind == REASONING:
        return {
            "type": "reasoning",
            "id": f"rs_{item_id}",
            "summary": [{"type": "summary_text", "text": output.text}],
            # The API sends the list even when it is empty. Codex writes `content: null`
            # into the rollout for an item that came without one, which no session
            # recorded against the real API holds.
            "content": [],
            "encrypted_content": _OPAQUE_REASONING,
        }
    if output.kind == SHELL:
        for name, write in SHELL_TOOLS:
            if name in offered:
                return write(output.text, f"fc_{item_id}", call_id)
        known = ", ".join(name for name, _write in SHELL_TOOLS)
        seen = ", ".join(offered) or "none"
        message = (
            f"the request offers no shell tool the stand-in can call (offered: {seen}; "
            f"known: {known})"
        )
        raise UnscriptableError(message)
    message = f"unknown output kind {output.kind!r}"
    raise UnscriptableError(message)


def response_events(
    response: ModelResponse, offered: Sequence[str], serial: int
) -> list[dict[str, Any]]:
    """The Responses API stream events of one scripted response.

    ``offered`` are the tool names of the request being answered and
    ``serial`` numbers the response, which keeps every id in a recording
    distinct. Raises :class:`UnscriptableError` for a shell call when the
    request offers no shell tool the stand-in knows.
    """
    response_id = f"resp_{serial:04d}"
    usage = response.usage
    events: list[dict[str, Any]] = [{"type": "response.created", "response": {"id": response_id}}]
    events.extend(
        {
            "type": "response.output_item.done",
            "output_index": index,
            "item": _item(output, offered, f"{serial:04d}_{index}", f"call_{serial:04d}_{index}"),
        }
        for index, output in enumerate(response.outputs)
    )
    events.append(
        {
            "type": "response.completed",
            "response": {
                "id": response_id,
                "usage": {
                    "input_tokens": usage.input_tokens,
                    "input_tokens_details": {"cached_tokens": usage.cached_input_tokens},
                    "output_tokens": usage.output_tokens,
                    "output_tokens_details": {"reasoning_tokens": usage.reasoning_output_tokens},
                    "total_tokens": usage.input_tokens + usage.output_tokens,
                },
            },
        }
    )
    return events


def event_stream(events: Sequence[dict[str, Any]]) -> bytes:
    """``events`` as the body of a server-sent event stream."""
    return "".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
    ).encode()


def _error(message: str) -> bytes:
    return json.dumps({"error": {"message": message, "type": "stand_in"}}).encode()


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    @override
    def handle_error(self, request: Any, client_address: Any) -> None:
        # A client that hangs up mid-answer is its own business; the log already has the call.
        del request, client_address


class StandIn:
    """The stand-in server: scripted answers for model calls, and a log of every request.

    Use it as a context manager. :meth:`script` loads the responses of the
    turn about to run; after the turn, :meth:`unused` says how many of them
    were never asked for and :meth:`problems` why any model call was refused.
    """

    def __init__(self) -> None:
        """Bind a loopback port; nothing is served until the context is entered."""
        self._lock = threading.Lock()
        self._queue: list[ModelResponse] = []
        self._turn = ""
        self._serial = 0
        self._log: list[LoggedRequest] = []
        self._server = _Server(("127.0.0.1", 0), _handler(self))
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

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
        """Stop serving and release the port."""
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()

    @property
    def address(self) -> str:
        """The server's own ``http://127.0.0.1:<port>``: what the proxy variables are set to."""
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    @property
    def base_url(self) -> str:
        """The model provider ``base_url`` Codex is configured with."""
        return self.address + _API_PREFIX

    def script(self, turn: str, responses: Sequence[ModelResponse]) -> None:
        """Replace the scripted responses with those of ``turn``, and label requests with it."""
        with self._lock:
            self._turn = turn
            self._queue = list(responses)

    def unused(self) -> int:
        """How many scripted responses of the current turn no model call asked for."""
        with self._lock:
            return len(self._queue)

    def requests(self, kind: str | None = None) -> tuple[LoggedRequest, ...]:
        """Every logged request, or those of one ``kind``, in arrival order."""
        with self._lock:
            return tuple(entry for entry in self._log if kind is None or entry.kind == kind)

    def problems(self, turn: str) -> tuple[str, ...]:
        """Why model calls of ``turn`` were answered with an error, once each."""
        notes = (entry.note for entry in self.requests(MODEL_CALL) if entry.turn == turn)
        return tuple(dict.fromkeys(note for note in notes if note))

    def write_log(self, path: Path) -> None:
        """Write the request log as JSON lines."""
        lines = [json.dumps(asdict(entry)) for entry in self.requests()]
        path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")

    def answer(self, method: str, target: str, body: object) -> tuple[int, str, bytes]:
        """Log one request and return the status, content type and body to answer it with."""
        kind = _kind(method, target)
        if kind == MODEL_CALL:
            return self._answer_model_call(method, target, body)
        if kind == OUTBOUND_CALL:
            status = HTTPStatus.FORBIDDEN
            payload = _error("the stand-in refuses calls addressed to another host")
        else:
            status = HTTPStatus.NOT_FOUND
            payload = _error("the stand-in has no answer for this path")
        with self._lock:
            self._log.append(LoggedRequest(self._turn, method, target, kind, int(status)))
        return int(status), "application/json", payload

    def _answer_model_call(self, method: str, target: str, body: object) -> tuple[int, str, bytes]:
        model = asked_model(body)
        with self._lock:
            turn = self._turn

            def logged(status: int, note: str = "") -> None:
                entry = LoggedRequest(turn, method, target, MODEL_CALL, status, note, model)
                self._log.append(entry)

            if not self._queue:
                logged(_FAILED, UNSCRIPTED)
                return _FAILED, "application/json", _error(UNSCRIPTED)
            self._serial += 1
            try:
                events = response_events(self._queue[0], offered_tools(body), self._serial)
            except UnscriptableError as exc:
                logged(_FAILED, str(exc))
                return _FAILED, "application/json", _error(str(exc))
            del self._queue[0]
            logged(int(HTTPStatus.OK))
        return int(HTTPStatus.OK), "text/event-stream", event_stream(events)


def _kind(method: str, target: str) -> str:
    if method == "CONNECT" or not target.startswith("/"):
        return OUTBOUND_CALL
    path = target.split("?", 1)[0].rstrip("/")
    if method == "POST" and path.endswith(_RESPONSES_SUFFIX):
        return MODEL_CALL
    return SIDE_CALL


def _decoded(raw: bytes, encoding: str) -> object:
    """A request body as JSON, or ``None`` when it cannot be read as JSON."""
    try:
        text = gzip.decompress(raw) if encoding == "gzip" else raw
        return json.loads(text)
    except (OSError, ValueError):
        return None


def _handler(standin: StandIn) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        @override
        def log_message(self, format: str, *args: Any) -> None:
            # The stand-in keeps its own log; the base class would print one line per call.
            del format, args

        def respond(self) -> None:
            """Answer one request of any method, and log it."""
            length = int(self.headers.get("content-length") or 0)
            raw = self.rfile.read(length) if length else b""
            body = _decoded(raw, (self.headers.get("content-encoding") or "").lower())
            status, content_type, payload = standin.answer(self.command, self.path, body)
            self.send_response(status)
            self.send_header("content-type", content_type)
            self.send_header("content-length", str(len(payload)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)

    # One answer for every method: what a request is depends on its target, and a method
    # the handler lacked would be answered by the base class without reaching the log.
    for method in _METHODS:
        setattr(Handler, f"do_{method}", Handler.respond)
    return Handler


__all__ = [
    "MODEL_CALL",
    "OUTBOUND_CALL",
    "SHELL_TOOLS",
    "SIDE_CALL",
    "UNSCRIPTED",
    "LoggedRequest",
    "StandIn",
    "UnscriptableError",
    "asked_model",
    "event_stream",
    "offered_tools",
    "response_events",
]

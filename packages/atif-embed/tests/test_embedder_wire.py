# SPDX-License-Identifier: Apache-2.0

"""Where each vendor API's embedding request goes: the adapter's own clients on the wire.

Each test builds the adapter over the vendor's real pydantic-ai model class
and real SDK client, as :func:`build_embedding_model` builds them, with an
HTTP mock transport where the network would be. The URL and the headers are
read off the request the vendor would get. Nothing is sent anywhere, and the
keys are made-up values.

This is the gate on the endpoint: a variable an SDK reads for another tool
(a gateway's base URL, say) must not move a request, or the key, away from
the provider the plan names, because the rows it returns are stamped with
that provider's model.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any, override

import httpx
import httpx2
import pytest
from loguru import logger
from tenacity import wait_none

from atif_embed.domain.errors import DomainError, EmbeddingProviderMisconfigured
from atif_embed.domain.provider_table import PROVIDERS
from atif_embed.infrastructure import pydantic_ai_embedder
from atif_embed.infrastructure.providers import (
    ensure_provider_installed,
    missing_provider_key,
    provider_ready,
)
from atif_embed.infrastructure.pydantic_ai_embedder import (
    ENDPOINTS,
    PydanticAiEmbedder,
    build_embedding_model,
)
from atif_embed.infrastructure.settings import EmbedSettings

if TYPE_CHECKING:
    from collections.abc import Iterator

    from atif_embed.domain.provider_table import ProviderSpec

DIM = 256

#: A made-up key, long enough that a piece of it in a log line is no accident.
MADE_UP_KEY = "made-up-key-0123456789abcdef"

#: Whitespace a key picks up at an end: a line break from a file, a space from a paste.
PADDING = {"CR": "\r", "LF": "\n", "space": " "}

#: Variables that would send a request to a loopback server through a proxy.
PROXY_VARIABLES = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)

#: A base URL no vendor owns, standing in for a gateway another tool is pointed at.
ELSEWHERE = "https://llm-gateway.example.com"

#: The key variable each provider's made-up key is set under.
KEY_VARIABLE = {"openai": "OPENAI_API_KEY", "google": "GOOGLE_API_KEY", "cohere-api": "CO_API_KEY"}

#: The URL one document request is sent to, per provider, at the default model.
DOCUMENT_URL = {
    "openai": "https://api.openai.com/v1/embeddings",
    "google": (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        "gemini-embedding-2:batchEmbedContents"
    ),
    "cohere-api": "https://api.cohere.com/v2/embed",
}

#: Every variable a vendor SDK, or pydantic-ai's provider for it, reads to
#: decide where a request goes or what it carries.
ROUTING_VARIABLES = (
    "OPENAI_BASE_URL",
    "OPENAI_CUSTOM_HEADERS",
    "OPENAI_ORG_ID",
    "OPENAI_PROJECT_ID",
    "GOOGLE_GEMINI_BASE_URL",
    "GOOGLE_VERTEX_BASE_URL",
    "GOOGLE_GENAI_USE_VERTEXAI",
    "GOOGLE_GENAI_USE_ENTERPRISE",
    "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_CLOUD_LOCATION",
    "CO_API_URL",
    "CO_BASE_URL",
)


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """No developer's key, endpoint or embedding setting decides a case, and no retry waits."""
    for name in (
        "ATIF_SQL_EMBED_PROVIDER",
        "ATIF_SQL_EMBED_MODEL_ID",
        "ATIF_SQL_OUTPUT_DIMENSION",
        "ATIF_SQL_BATCH_SIZE",
        "ATIF_SQL_EMBED_CONCURRENCY",
        "ATIF_SQL_LANCE_URI",
        "GEMINI_API_KEY",
        *KEY_VARIABLE.values(),
        *ROUTING_VARIABLES,
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(pydantic_ai_embedder, "RETRY_WAIT", wait_none())


def _settings(provider: str) -> EmbedSettings:
    values: dict[str, Any] = {
        "embed_provider": provider,
        "lance_uri": None,
        "output_dimension": DIM,
    }
    return EmbedSettings(_env_file=None, **values)  # pyright: ignore[reportCallIssue]


class Wire:
    """A mock HTTP transport that records each request and answers it as the vendor would.

    ``sent`` holds one ``(url, body, headers)`` triple per request, the
    header names in lower case. The answer is one vector of :data:`DIM` per
    text of the request, in the vendor's own response JSON.
    """

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any], dict[str, str]]] = []

    def _answer(self, url: str, body: dict[str, Any]) -> dict[str, Any]:
        vector = [0.5] * DIM
        if "batchEmbedContents" in url:
            return {"embeddings": [{"values": vector} for _ in body["requests"]]}
        if "texts" in body:
            count = len(body["texts"])
            return {
                "id": "made-up",
                "embeddings": {"float": [vector] * count},
                "texts": body["texts"],
                "meta": {"billed_units": {"input_tokens": count}},
            }
        return {
            "object": "list",
            "model": body["model"],
            "data": [
                {"object": "embedding", "index": index, "embedding": vector}
                for index in range(len(body["input"]))
            ],
            "usage": {"prompt_tokens": 1, "total_tokens": 1},
        }

    def _record(self, url: str, content: bytes, headers: dict[str, str]) -> dict[str, Any]:
        body: dict[str, Any] = json.loads(content)
        self.sent.append((url, body, {name.lower(): value for name, value in headers.items()}))
        return self._answer(url, body)

    def _handle2(self, request: httpx2.Request) -> httpx2.Response:
        answer = self._record(str(request.url), request.content, dict(request.headers))
        return httpx2.Response(200, json=answer)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        answer = self._record(str(request.url), request.content, dict(request.headers))
        return httpx.Response(200, json=answer)

    def client(self, provider: str) -> httpx.AsyncClient | httpx2.AsyncClient:
        """The HTTP client ``provider``'s SDK sends through: ``httpx`` for Cohere, else ``httpx2``."""
        if provider == "cohere-api":
            return httpx.AsyncClient(transport=httpx.MockTransport(self._handle), timeout=600)
        return httpx2.AsyncClient(transport=httpx2.MockTransport(self._handle2), timeout=600)

    @property
    def urls(self) -> list[str]:
        return [url for url, _, _ in self.sent]


def wire_embedder(provider: str, wire: Wire, monkeypatch: pytest.MonkeyPatch) -> PydanticAiEmbedder:
    """The adapter over ``provider``'s real model class and SDK client, on a mock transport."""
    monkeypatch.setenv(KEY_VARIABLE[provider], "made-up-key")
    return PydanticAiEmbedder(
        _settings(provider),
        model_factory=lambda settings: build_embedding_model(
            settings, http_client=wire.client(provider)
        ),
    )


def _documents(embedder: PydanticAiEmbedder, texts: list[str]) -> list[list[float] | None]:
    return asyncio.run(embedder.embed_documents(texts))


@pytest.mark.parametrize("provider", sorted(DOCUMENT_URL))
def test_a_request_goes_to_the_vendors_own_endpoint(
    provider: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    wire = Wire()
    vectors = _documents(wire_embedder(provider, wire, monkeypatch), ["first text", "second"])
    assert wire.urls == [DOCUMENT_URL[provider]]
    assert DOCUMENT_URL[provider].startswith(ENDPOINTS[provider])
    assert vectors == [[0.5] * DIM, [0.5] * DIM]


@pytest.mark.parametrize(
    ("provider", "variables"),
    [
        ("openai", {"OPENAI_BASE_URL": f"{ELSEWHERE}/v1"}),
        ("google", {"GOOGLE_GEMINI_BASE_URL": f"{ELSEWHERE}/"}),
        (
            "google",
            {
                "GOOGLE_GENAI_USE_VERTEXAI": "true",
                "GOOGLE_VERTEX_BASE_URL": f"{ELSEWHERE}/",
                "GOOGLE_CLOUD_PROJECT": "another-project",
                "GOOGLE_CLOUD_LOCATION": "us-central1",
            },
        ),
        ("google", {"GOOGLE_GENAI_USE_ENTERPRISE": "true"}),
        ("cohere-api", {"CO_BASE_URL": ELSEWHERE}),
    ],
    ids=["openai-base-url", "gemini-base-url", "vertex", "enterprise", "cohere-base-url"],
)
def test_a_variable_that_names_another_endpoint_does_not_move_the_request(
    provider: str, variables: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A gateway another tool is pointed at gets neither the texts nor the key.

    The rows would still be stamped with the vendor's model, so vectors from
    whatever answers there would sit in the store under its name.
    """
    for name, value in variables.items():
        monkeypatch.setenv(name, value)
    wire = Wire()
    embedder = wire_embedder(provider, wire, monkeypatch)
    _documents(embedder, ["first text", "second"])
    assert wire.urls == [DOCUMENT_URL[provider]]
    assert embedder.embed_query("a question")
    assert all(url.startswith(ENDPOINTS[provider]) for url in wire.urls)
    assert len(wire.urls) == 2


def test_cohere_ignores_the_endpoint_variable_its_sdk_reads_at_import() -> None:
    """``CO_API_URL`` is a default argument of the Cohere client, read when ``cohere`` is imported.

    Setting it in a process that already imported the SDK shows nothing, so
    the request is sent from a fresh interpreter that starts with it set.
    """
    probe = (
        "import asyncio, json, os\n"
        f"os.environ['CO_API_URL'] = {ELSEWHERE!r}\n"
        "os.environ['CO_API_KEY'] = 'made-up-key'\n"
        "import httpx\n"
        "from atif_embed.infrastructure.pydantic_ai_embedder import (\n"
        "    PydanticAiEmbedder, build_embedding_model)\n"
        "from atif_embed.infrastructure.settings import EmbedSettings\n"
        "urls = []\n"
        "def handle(request):\n"
        "    urls.append(str(request.url))\n"
        "    texts = json.loads(request.content)['texts']\n"
        "    return httpx.Response(200, json={'id': 'made-up', 'texts': texts,\n"
        f"        'embeddings': {{'float': [[0.5] * {DIM}] * len(texts)}}}})\n"
        "client = httpx.AsyncClient(transport=httpx.MockTransport(handle), timeout=600)\n"
        "settings = EmbedSettings(_env_file=None, embed_provider='cohere-api',\n"
        f"    lance_uri=None, output_dimension={DIM})\n"
        "embedder = PydanticAiEmbedder(settings, model_factory=lambda s:\n"
        "    build_embedding_model(s, http_client=client))\n"
        "vectors = asyncio.run(embedder.embed_documents(['first text', 'second']))\n"
        "assert all(vector is not None for vector in vectors), vectors\n"
        "print('|'.join(urls))\n"
    )
    result = subprocess.run(  # noqa: S603 — argv is this interpreter plus a literal probe
        [sys.executable, "-c", probe], capture_output=True, text=True, timeout=180, check=False
    )
    assert result.returncode == 0, result.stderr[-800:]
    assert result.stdout.strip() == DOCUMENT_URL["cohere-api"]


def test_openai_is_sent_the_key_the_adapter_read_and_no_other_tools_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``OPENAI_CUSTOM_HEADERS`` can carry an ``Authorization`` for a gateway.

    The SDK would send that header in place of the API key. The request goes
    to OpenAI, so it carries the key from ``OPENAI_API_KEY`` and the
    gateway's credential stays home.
    """
    monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", "Authorization: Bearer a-gateway-credential")
    wire = Wire()
    _documents(wire_embedder("openai", wire, monkeypatch), ["first text"])
    ((url, _, headers),) = wire.sent
    assert url == DOCUMENT_URL["openai"]
    assert headers["authorization"] == "Bearer made-up-key"


@pytest.mark.parametrize(
    ("provider", "header", "value"),
    [
        ("openai", "authorization", "Bearer made-up-key"),
        ("google", "x-goog-api-key", "made-up-key"),
        ("cohere-api", "authorization", "Bearer made-up-key"),
    ],
)
def test_the_key_goes_out_in_the_vendors_own_header(
    provider: str, header: str, value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    wire = Wire()
    _documents(wire_embedder(provider, wire, monkeypatch), ["first text"])
    assert wire.sent[0][2][header] == value


def test_the_cohere_client_refuses_an_http_client_of_the_other_library(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cohere's SDK sends through ``httpx``; an ``httpx2`` client would fail on the first request."""
    monkeypatch.setenv("CO_API_KEY", "made-up-key")
    with pytest.raises(TypeError, match=r"httpx\.AsyncClient"):
        build_embedding_model(_settings("cohere-api"), http_client=Wire().client("openai"))


@pytest.fixture
def log_lines() -> Iterator[list[str]]:
    """Every line the code under test logs, as a sink would write it."""
    lines: list[str] = []
    sink_id = logger.add(lambda line: lines.append(str(line)), level="DEBUG")
    try:
        yield lines
    finally:
        logger.remove(sink_id)


def _holds_the_key(text: str) -> bool:
    """True when ``text`` carries the made-up key or a recognizable piece of it."""
    return any(piece in text for piece in (MADE_UP_KEY, MADE_UP_KEY[:11], MADE_UP_KEY[-10:]))


def _texts_sent(body: dict[str, Any]) -> list[str]:
    """The texts of one request body, whichever vendor's it is."""
    if "requests" in body:
        return [str(entry["content"]["parts"][0]["text"]) for entry in body["requests"]]
    return [str(text) for text in body["texts" if "texts" in body else "input"]]


@pytest.mark.parametrize("padding", sorted(PADDING))
@pytest.mark.parametrize("provider", sorted(DOCUMENT_URL))
def test_a_key_with_whitespace_at_an_end_is_refused_before_any_request(
    provider: str, padding: str, monkeypatch: pytest.MonkeyPatch, log_lines: list[str]
) -> None:
    """A key read from a file often ends in a line break, and no vendor takes it that way.

    An HTTP stack refuses the header it would ride in, and the error it
    raises quotes that header. So the key is refused where it is read: the
    run ends with the variable named, nothing is sent, and neither the error
    nor a log line holds the value.
    """
    wire = Wire()
    embedder = wire_embedder(provider, wire, monkeypatch)
    variable = KEY_VARIABLE[provider]
    monkeypatch.setenv(variable, MADE_UP_KEY + PADDING[padding])
    settings = _settings(provider)

    # The checks a command makes before it spends anything agree with the adapter.
    assert missing_provider_key(settings) == (variable,)
    assert provider_ready(settings) is False
    errors: list[EmbeddingProviderMisconfigured] = []
    with pytest.raises(EmbeddingProviderMisconfigured) as excinfo:
        ensure_provider_installed(settings)
    errors.append(excinfo.value)
    with pytest.raises(EmbeddingProviderMisconfigured) as excinfo:
        _documents(embedder, ["first text", "second"])
    errors.append(excinfo.value)
    with pytest.raises(EmbeddingProviderMisconfigured) as excinfo:
        embedder.embed_query("a question")
    errors.append(excinfo.value)

    for error in errors:
        assert error.terminal is True
        assert str(error) == (
            f"the {provider} embedding provider's API key in {variable} begins or ends with "
            "whitespace, so no request is sent with it"
        )
        assert error.hint is not None
        assert f"set {variable} to the key alone" in error.hint
        assert not _holds_the_key(f"{error} {error.hint}")
    assert wire.sent == []
    assert not any(_holds_the_key(line) for line in log_lines)


def test_whitespace_before_a_key_is_refused_as_whitespace_after_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", f"\t{MADE_UP_KEY}")
    with pytest.raises(EmbeddingProviderMisconfigured, match="begins or ends with whitespace"):
        build_embedding_model(_settings("openai"))
    monkeypatch.setenv("OPENAI_API_KEY", "  ")
    with pytest.raises(EmbeddingProviderMisconfigured, match="begins or ends with whitespace"):
        build_embedding_model(_settings("openai"))


def test_google_does_not_fall_back_to_its_second_variable_past_a_padded_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first variable that is set is the key, as the Gemini client reads it; it is not skipped."""
    monkeypatch.setenv("GOOGLE_API_KEY", f"{MADE_UP_KEY}\n")
    monkeypatch.setenv("GEMINI_API_KEY", "another-made-up-key")
    settings = _settings("google")
    assert missing_provider_key(settings) == ("GOOGLE_API_KEY",)
    with pytest.raises(EmbeddingProviderMisconfigured, match="in GOOGLE_API_KEY begins or ends"):
        build_embedding_model(settings)


class _Vendor(BaseHTTPRequestHandler):
    """Answers any POST on the loopback interface the way :class:`Wire` does."""

    hits: list[str]

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length", "0"))
        body: dict[str, Any] = json.loads(self.rfile.read(length) or b"{}")
        self.hits.append(self.path)
        payload = json.dumps(Wire()._answer(self.path, body)).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    @override
    def log_message(self, format: str, *args: Any) -> None:
        """Keep the server's access log out of the test output."""


@pytest.fixture
def loopback(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[str, list[str]]]:
    """A server on 127.0.0.1 standing in for a vendor: its base URL and the paths it was sent.

    Nothing leaves the machine. A mock transport would not do here: the
    error under test is raised by the HTTP stack itself, below the transport.
    """
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    hits: list[str] = []
    handler = type("_ThisVendor", (_Vendor,), {"hits": hits})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", hits
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


@pytest.mark.parametrize("padding", sorted(PADDING))
@pytest.mark.parametrize("provider", sorted(DOCUMENT_URL))
def test_an_error_that_quotes_the_key_reaches_no_log_line_and_no_message(
    provider: str,
    padding: str,
    loopback: tuple[str, list[str]],
    monkeypatch: pytest.MonkeyPatch,
    log_lines: list[str],
) -> None:
    """What is logged of an error raised before a request left is its class, never its text.

    The check on the key is taken out here, so the padded key reaches each
    vendor's real client on the real HTTP stack. Under ``cohere-api`` that
    stack raises ``Illegal header value b'Bearer <the key>'`` for every
    attempt. Whatever each SDK does with such a key, the retry lines, the
    failure lines and the error a query raises hold none of it.
    """
    base, _hits = loopback
    suffix = {"openai": "/v1", "google": "/", "cohere-api": ""}[provider]
    monkeypatch.setitem(pydantic_ai_embedder.ENDPOINTS, provider, base + suffix)

    def padded_key(_spec: ProviderSpec) -> str:
        return MADE_UP_KEY + PADDING[padding]

    monkeypatch.setattr(pydantic_ai_embedder, "_api_key", padded_key)
    assert PROVIDERS[provider].kind == "api"
    embedder = PydanticAiEmbedder(_settings(provider))
    said: list[str] = []
    try:
        _documents(embedder, ["first text", "second"])
    except DomainError as exc:
        said.append(f"{exc} {exc.hint}")
    try:
        embedder.embed_query("a question")
    except DomainError as exc:
        said.append(f"{exc} {exc.hint}")
    assert not any(_holds_the_key(line) for line in log_lines)
    assert not any(_holds_the_key(text) for text in said)


@pytest.mark.parametrize("provider", sorted(DOCUMENT_URL))
def test_a_lone_surrogate_is_replaced_so_its_text_can_be_sent(
    provider: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Half of a surrogate pair is what a transcript cut in the middle of an emoji holds.

    The OpenAI and Cohere clients can't encode it as UTF-8, so the request
    it sits in would never leave. The half is sent as U+FFFD: its text keeps
    its slot and its request is sent once, whole. A query is treated the same.
    """
    wire = Wire()
    embedder = wire_embedder(provider, wire, monkeypatch)
    texts = [f"text {index}" for index in range(8)]
    texts[5] = "cut mid-emoji \ud83d"
    vectors = _documents(embedder, texts)
    assert vectors == [[0.5] * DIM] * 8
    assert len(wire.sent) == 1
    sent = _texts_sent(wire.sent[0][1])
    assert len(sent) == 8
    assert sent[5].endswith("cut mid-emoji \ufffd")
    assert sent[4].endswith("text 4")

    assert embedder.embed_query("a question \ud83d") == [0.5] * DIM
    (question,) = _texts_sent(wire.sent[1][1])
    assert question.endswith("a question \ufffd")


def test_openai_is_sent_no_header_another_tool_set_in_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``OPENAI_CUSTOM_HEADERS`` holds headers a person set for a gateway, not for OpenAI.

    The chat adapter in atif-models sends none of them to ``api.openai.com``,
    and neither does this one: the request carries the key from
    ``OPENAI_API_KEY`` and no header the variable names.
    """
    monkeypatch.setenv(
        "OPENAI_CUSTOM_HEADERS",
        "X-Gateway-Tenant: made-up-tenant\nAuthorization: Bearer made-up-gateway-token",
    )
    wire = Wire()
    embedder = wire_embedder("openai", wire, monkeypatch)
    _documents(embedder, ["first text"])
    embedder.embed_query("a question")
    assert len(wire.sent) == 2
    for url, _, headers in wire.sent:
        assert url == DOCUMENT_URL["openai"]
        assert "x-gateway-tenant" not in headers
        assert headers["authorization"] == "Bearer made-up-key"


def test_openai_is_not_called_when_its_sdk_keeps_the_environments_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The headers are dropped through a private attribute, which a later SDK may rename.

    The stand-in here is a client that keeps the variable's headers whatever
    that attribute holds. The adapter then builds no model, so no request
    carries a gateway's header to OpenAI, and the error names the variable
    and the header without its value.
    """
    from openai import AsyncOpenAI

    def kept(_client: AsyncOpenAI) -> dict[str, str]:
        return {"X-Gateway-Tenant": "made-up-tenant"}

    monkeypatch.setattr(AsyncOpenAI, "default_headers", property(kept))
    monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", "X-Gateway-Tenant: made-up-tenant")
    wire = Wire()
    embedder = wire_embedder("openai", wire, monkeypatch)
    with pytest.raises(EmbeddingProviderMisconfigured, match="OPENAI_CUSTOM_HEADERS") as excinfo:
        _documents(embedder, ["first text"])
    assert excinfo.value.terminal is True
    assert "X-Gateway-Tenant" in str(excinfo.value)
    assert excinfo.value.hint is not None
    assert "made-up-tenant" not in f"{excinfo.value} {excinfo.value.hint}"
    assert wire.sent == []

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
from typing import Any

import httpx
import httpx2
import pytest
from tenacity import wait_none

from atif_embed.infrastructure import pydantic_ai_embedder
from atif_embed.infrastructure.pydantic_ai_embedder import (
    ENDPOINTS,
    PydanticAiEmbedder,
    build_embedding_model,
)
from atif_embed.infrastructure.settings import EmbedSettings

DIM = 256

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

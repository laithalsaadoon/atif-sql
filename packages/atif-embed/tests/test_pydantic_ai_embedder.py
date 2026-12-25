# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the vendor-API adapter over pydantic-ai: requests, retries, refusals, vectors.

No test here reaches a network or needs a key. A fake ``EmbeddingModel``
behind the adapter's ``model_factory`` records every request and answers, or
raises, what a test scripts; the errors are the classes pydantic-ai's own
model classes raise, built the way they build them. The three real model
classes are constructed once each, with a made-up key and no request, to hold
how each vendor's SDK retries are turned off.

One class per concern of the adapter checklist: identity and construction,
the client, the request, batching, the character cap, retries, the error
taxonomy, per-text outcomes, vectors, the query path, the install and key
checks, logging, and the lazy imports.
"""

from __future__ import annotations

import asyncio
import json
import math
import subprocess
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, override

import httpx2
import pytest
from embed_fixtures import EXPECTED_EMBEDDABLE_UUIDS, fixture_text_rows, rewrite_step_text
from loguru import logger
from pydantic_ai.embeddings import EmbeddingModel, EmbeddingResult, TestEmbeddingModel
from pydantic_ai.exceptions import (
    ModelAPIError,
    ModelAuthenticationError,
    ModelConnectionError,
    ModelContextWindowExceededError,
    ModelHTTPError,
    ModelNotFoundError,
    ModelQuotaExceededError,
    ModelRateLimitError,
    ModelRequestRejectedError,
    ModelServerError,
    UnexpectedModelBehavior,
    UserError,
)
from tenacity import wait_none

from atif_embed.application.embed import embed_query, run_backfill
from atif_embed.domain.errors import (
    EmbeddingProviderMisconfigured,
    EmbeddingProviderNotInstalled,
    EmbeddingProviderUnavailable,
    EmbeddingResponseInvalid,
)
from atif_embed.domain.provider_table import PROVIDERS, cost_note
from atif_embed.infrastructure import lance_store, pydantic_ai_embedder
from atif_embed.infrastructure.cohere_bedrock import CohereBedrockEmbedder
from atif_embed.infrastructure.gemma_local import EmbeddingGemmaLocalEmbedder
from atif_embed.infrastructure.lance_store import LanceVectorStore
from atif_embed.infrastructure.providers import (
    HYBRID_SIM_FLOORS,
    build_embedder,
    ensure_provider_installed,
    hybrid_sim_floor,
    missing_provider_key,
    provider_installed,
    provider_ready,
)
from atif_embed.infrastructure.pydantic_ai_embedder import (
    MAX_ATTEMPTS,
    SDK_MODULES,
    SHRINK_STEPS,
    PydanticAiEmbedder,
    build_embedding_model,
    plan_requests,
)
from atif_embed.infrastructure.settings import EmbedSettings

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence
    from pathlib import Path

    from pydantic_ai.embeddings import EmbeddingSettings
    from pydantic_ai.embeddings.result import EmbedInputType

API_PROVIDERS = ("openai", "google", "cohere-api")
KEY_VARIABLES = ("OPENAI_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY", "CO_API_KEY")

#: A width every vendor API in the table emits, small enough to read in a failure.
DIM = 256


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """No developer's key or embedding setting decides a case, and no retry waits."""
    for name in (
        "ATIF_SQL_EMBED_PROVIDER",
        "ATIF_SQL_EMBED_MODEL_ID",
        "ATIF_SQL_OUTPUT_DIMENSION",
        "ATIF_SQL_BATCH_SIZE",
        "ATIF_SQL_EMBED_CONCURRENCY",
        "ATIF_SQL_LANCE_URI",
        "OPENAI_BASE_URL",
        "CO_BASE_URL",
        *KEY_VARIABLES,
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(pydantic_ai_embedder, "RETRY_WAIT", wait_none())


def _settings(provider: str = "openai", **overrides: Any) -> EmbedSettings:
    values: dict[str, Any] = {
        "embed_provider": provider,
        "lance_uri": None,
        "output_dimension": DIM,
        **overrides,
    }
    return EmbedSettings(_env_file=None, **values)  # pyright: ignore[reportCallIssue]


def _vector(text: str, dim: int = DIM) -> list[float]:
    """Deterministic, text-dependent and finite."""
    seed = sum(ord(c) for c in text) or 1
    return [((seed * (i + 1)) % 97) / 97.0 + 0.01 for i in range(dim)]


@dataclass(frozen=True)
class Call:
    """One request the adapter made to the model."""

    texts: list[str]
    input_type: str
    settings: dict[str, Any]


class FakeModel(EmbeddingModel):
    """Records every request; answers one vector per text unless ``respond`` says otherwise.

    ``respond`` gets the call and its 1-based number and returns the vectors
    or raises, which is how a test scripts a rate limit, a refusal or a short
    response.
    """

    def __init__(
        self, respond: Callable[[Call, int], Sequence[Sequence[float]]] | None = None
    ) -> None:
        super().__init__()
        self.calls: list[Call] = []
        self.max_in_flight = 0
        self._in_flight = 0
        self._respond = respond

    @property
    @override
    def model_name(self) -> str:
        return "fake-embedding"

    @property
    @override
    def system(self) -> str:
        return "fake"

    @override
    async def embed(
        self,
        inputs: str | Sequence[str],
        *,
        input_type: EmbedInputType,
        settings: EmbeddingSettings | None = None,
    ) -> EmbeddingResult:
        texts, merged = self.prepare_embed(inputs, settings)
        call = Call(texts=texts, input_type=input_type, settings=dict(merged))
        self.calls.append(call)
        number = len(self.calls)
        self._in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self._in_flight)
        try:
            # Give up the loop once, as a real request does, so requests overlap.
            await asyncio.sleep(0)
            if self._respond is None:
                vectors: Sequence[Sequence[float]] = [_vector(text) for text in texts]
            else:
                vectors = self._respond(call, number)
        finally:
            self._in_flight -= 1
        return EmbeddingResult(
            embeddings=vectors,
            inputs=texts,
            input_type=input_type,
            model_name=self.model_name,
            provider_name=self.system,
        )

    @property
    def sent(self) -> list[list[str]]:
        return [call.texts for call in self.calls]


def _embedder(
    model: EmbeddingModel, provider: str = "openai", **overrides: Any
) -> PydanticAiEmbedder:
    return PydanticAiEmbedder(
        _settings(provider, **overrides), model_factory=lambda _settings: model
    )


def _use_model(monkeypatch: pytest.MonkeyPatch, model: EmbeddingModel) -> None:
    """Stand ``model`` in for the vendor's, for an embedder the factory builds on its own."""

    def factory(_settings: EmbedSettings) -> EmbeddingModel:
        return model

    monkeypatch.setattr(pydantic_ai_embedder, "build_embedding_model", factory)


def _http(category: Any, status: int, message: str = "refused") -> ModelHTTPError:
    """The error a pydantic-ai model class raises for an HTTP status in ``category``."""
    return ModelHTTPError.for_category(
        category, status_code=status, model_name="fake-embedding", body={"message": message}
    )


def _docs(embedder: PydanticAiEmbedder, texts: list[str]) -> list[list[float] | None]:
    return asyncio.run(embedder.embed_documents(texts))


@pytest.fixture
def messages() -> Iterator[list[tuple[str, str]]]:
    """Every ``(level, message)`` the code under test logs."""
    records: list[tuple[str, str]] = []
    sink_id = logger.add(
        lambda m: records.append((m.record["level"].name, m.record["message"])), level="DEBUG"
    )
    try:
        yield records
    finally:
        logger.remove(sink_id)


class TestIdentityAndConstruction:
    @pytest.mark.parametrize(
        ("provider", "model_id"),
        [
            ("openai", "openai:text-embedding-3-large"),
            ("google", "google:gemini-embedding-2"),
            ("cohere-api", "cohere-api:embed-v5.0-pro"),
        ],
    )
    def test_the_stamp_and_width_are_the_ones_the_settings_expect(
        self, provider: str, model_id: str
    ) -> None:
        """The bind path checks the store against the settings and the write path against the embedder."""
        settings = _settings(provider)
        embedder = PydanticAiEmbedder(settings)
        assert (embedder.model_id, embedder.dimension) == (model_id, DIM)
        assert (embedder.model_id, embedder.dimension) == settings.expected_embedding_identity()

    def test_construction_builds_no_model_and_reads_no_key(self) -> None:
        built: list[EmbedSettings] = []

        def factory(settings: EmbedSettings) -> EmbeddingModel:
            built.append(settings)
            return FakeModel()

        embedder = PydanticAiEmbedder(_settings(), model_factory=factory)
        assert embedder.dimension == DIM
        assert _docs(embedder, []) == []
        assert built == []

        async def two_chunks() -> None:
            await embedder.embed_documents(["a"])
            await embedder.embed_documents(["b"])

        asyncio.run(two_chunks())
        assert len(built) == 1

    def test_the_default_factory_is_the_one_that_builds_the_vendors_model(self) -> None:
        """With no key in the environment a real build stops, typed, before any request."""
        with pytest.raises(EmbeddingProviderMisconfigured, match="OPENAI_API_KEY is not set"):
            _docs(PydanticAiEmbedder(_settings()), ["a"])

    def test_each_event_loop_gets_its_own_client(self) -> None:
        """An HTTP client is bound to the loop it was built in; a second run must not reuse it."""
        built: list[FakeModel] = []

        def factory(_settings: EmbedSettings) -> EmbeddingModel:
            built.append(FakeModel())
            return built[-1]

        embedder = PydanticAiEmbedder(_settings(), model_factory=factory)
        _docs(embedder, ["a"])
        _docs(embedder, ["b"])
        assert len(built) == 2
        embedder.embed_query("q")
        embedder.embed_query("r")
        assert len(built) == 3

    @pytest.mark.parametrize("provider", API_PROVIDERS)
    def test_the_factory_builds_this_adapter_for_every_vendor_api(self, provider: str) -> None:
        assert isinstance(build_embedder(_settings(provider)), PydanticAiEmbedder)

    def test_the_factory_keeps_the_two_other_adapters(self) -> None:
        gemma = _settings("gemma", output_dimension=None)
        cohere = _settings("cohere", output_dimension=None)
        assert isinstance(build_embedder(gemma), EmbeddingGemmaLocalEmbedder)
        assert isinstance(build_embedder(cohere), CohereBedrockEmbedder)

    def test_a_provider_with_no_row_is_refused_and_never_read_as_cohere(self) -> None:
        """Settings validation refuses the value first; the factory refuses it again on its own."""
        with pytest.raises(ValueError, match="embed_provider"):
            _settings("voyage")
        unchecked = EmbedSettings.model_construct(embed_provider="voyage")  # type: ignore[arg-type]
        for call in (build_embedder, ensure_provider_installed, provider_installed):
            with pytest.raises(EmbeddingProviderMisconfigured, match="'voyage'") as excinfo:
                call(unchecked)
            assert excinfo.value.terminal is True
            assert excinfo.value.hint == "use one of gemma, cohere, openai, google, cohere-api"

    def test_no_vendor_api_has_a_hybrid_similarity_floor(self) -> None:
        """Unmeasured, as for Cohere on Bedrock: a floor from another model would be wrong."""
        assert set(HYBRID_SIM_FLOORS) == {"gemma"}
        for provider in API_PROVIDERS:
            assert hybrid_sim_floor(_settings(provider)) is None


class TestClient:
    """The real model classes, built with a made-up key and never called."""

    def test_openai_is_built_with_the_sdk_retries_off(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "made-up")
        from pydantic_ai.embeddings.openai import OpenAIEmbeddingModel

        model = build_embedding_model(_settings("openai"))
        assert isinstance(model, OpenAIEmbeddingModel)
        assert model.model_name == "text-embedding-3-large"
        assert model._client.max_retries == 0
        assert model.base_url == "https://api.openai.com/v1/"

    def test_google_is_built_for_one_attempt_and_one_content_per_text(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GEMINI_API_KEY", "made-up")
        from pydantic_ai.embeddings.google import GoogleEmbeddingModel

        bodies: list[dict[str, Any]] = []

        def answer(request: httpx2.Request) -> httpx2.Response:
            body: dict[str, Any] = json.loads(request.content)
            bodies.append(body)
            vectors = [{"values": [0.5] * DIM} for _ in body["requests"]]
            return httpx2.Response(200, json={"embeddings": vectors})

        http_client = httpx2.AsyncClient(transport=httpx2.MockTransport(answer), timeout=600)
        settings = _settings("google")
        model = build_embedding_model(settings, http_client=http_client)
        assert isinstance(model, GoogleEmbeddingModel)
        assert model.model_name == "gemini-embedding-2"
        options = model._client._api_client._http_options
        assert options.retry_options is not None
        assert options.retry_options.attempts == 1
        assert model._client.vertexai is False

        # A plain list of strings would be merged into one content, and one
        # vector, for the whole request. Each text is its own entry with one
        # part, read off the request the Gemini API would get.
        texts = ["first text", "second text", "third text"]
        embedder = PydanticAiEmbedder(settings, model_factory=lambda _settings: model)
        assert _docs(embedder, texts) == [[0.5] * DIM] * 3
        (body,) = bodies
        assert [entry["content"]["parts"] for entry in body["requests"]] == [
            [{"text": f"title: none | text: {text}"}] for text in texts
        ]
        assert {entry["outputDimensionality"] for entry in body["requests"]} == {DIM}

    def test_google_reads_the_first_of_its_two_variables(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GEMINI_API_KEY", "the-second")
        monkeypatch.setenv("GOOGLE_API_KEY", "the-first")
        model: Any = build_embedding_model(_settings("google"))
        assert model._provider._api_key == "the-first"

    def test_cohere_is_built_with_the_sdk_retries_off(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CO_API_KEY", "made-up")
        from pydantic_ai.embeddings.cohere import CohereEmbeddingModel

        model = build_embedding_model(_settings("cohere-api"))
        assert isinstance(model, CohereEmbeddingModel)
        assert model.model_name == "embed-v5.0-pro"
        client: Any = model._client
        assert client._client_wrapper.httpx_client.base_max_retries == 0

    def test_the_model_id_setting_reaches_the_model(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "made-up")
        model = build_embedding_model(_settings("openai", embed_model_id="text-embedding-3-small"))
        assert model.model_name == "text-embedding-3-small"

    @pytest.mark.parametrize(
        ("provider", "names"),
        [
            ("openai", "OPENAI_API_KEY"),
            ("google", "GOOGLE_API_KEY or GEMINI_API_KEY"),
            ("cohere-api", "CO_API_KEY"),
        ],
    )
    def test_no_key_is_a_terminal_error_that_names_the_variable(
        self, provider: str, names: str
    ) -> None:
        with pytest.raises(EmbeddingProviderMisconfigured, match=f"{names} is not set") as excinfo:
            build_embedding_model(_settings(provider))
        assert excinfo.value.terminal is True
        assert excinfo.value.hint is not None
        assert f"set {names} in the environment" in excinfo.value.hint
        assert cost_note() in excinfo.value.hint

    def test_a_missing_client_library_is_the_typed_install_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CO_API_KEY", "made-up")
        monkeypatch.setitem(sys.modules, "cohere", None)
        with pytest.raises(EmbeddingProviderNotInstalled, match="cohere-api") as excinfo:
            build_embedding_model(_settings("cohere-api"))
        assert excinfo.value.terminal is True
        assert excinfo.value.hint is not None
        assert "uv tool install 'atif-sql[cohere]'" in excinfo.value.hint

    def test_a_provider_with_no_model_class_is_refused(self) -> None:
        with pytest.raises(
            EmbeddingProviderMisconfigured, match="not reached through a vendor API"
        ):
            build_embedding_model(_settings("cohere", output_dimension=None))

    def test_a_usage_error_while_building_the_model_is_terminal(self) -> None:
        def factory(_settings: EmbedSettings) -> EmbeddingModel:
            msg = "the provider was given two clients"
            raise UserError(msg)

        embedder = PydanticAiEmbedder(_settings(), model_factory=factory)
        with pytest.raises(EmbeddingProviderMisconfigured, match="two clients"):
            _docs(embedder, ["a"])
        with pytest.raises(EmbeddingProviderMisconfigured, match="two clients"):
            embedder.embed_query("q")


class TestRequest:
    def test_documents_go_out_as_documents_at_the_configured_width(self) -> None:
        model = FakeModel()
        _docs(_embedder(model), ["alpha", "beta"])
        assert model.calls == [
            Call(
                texts=["alpha", "beta"],
                input_type="document",
                settings={"dimensions": DIM, "truncate": True},
            )
        ]

    def test_a_query_goes_out_as_a_query(self) -> None:
        model = FakeModel()
        vector = _embedder(model).embed_query("where did we fix the export crash")
        assert model.calls == [
            Call(
                texts=["where did we fix the export crash"],
                input_type="query",
                settings={"dimensions": DIM, "truncate": True},
            )
        ]
        assert vector == _vector("where did we fix the export crash")

    def test_the_default_width_is_asked_for_when_none_is_set(self) -> None:
        model = TestEmbeddingModel()
        embedder = _embedder(model, "google", output_dimension=None)
        vectors = _docs(embedder, ["alpha"])
        assert model.last_settings == {"dimensions": 768, "truncate": True}
        assert vectors == [[1.0] * 768]

    def test_the_library_test_models_shared_list_becomes_one_list_per_text(self) -> None:
        """pydantic-ai's test model answers one list object for every text of a request."""
        vectors = _docs(_embedder(TestEmbeddingModel()), ["a", "b", "c"])
        assert vectors == [[1.0] * DIM] * 3
        first, second, _ = vectors
        assert first is not None
        assert first is not second
        first[0] = 2.0
        assert vectors[1] == [1.0] * DIM

    def test_tracing_a_host_process_switched_on_is_not_applied(self) -> None:
        """Instrumentation would copy every text into spans; the adapter opts its embedder out."""
        model = FakeModel()
        embedder = _embedder(model)
        _docs(embedder, ["a"])
        assert embedder._bound is not None
        assert embedder._bound[1].instrument is False


class TestBatching:
    def test_requests_are_cut_at_the_text_count(self) -> None:
        assert plan_requests([1] * 5, max_texts=2, max_chars=None) == [(0, 2), (2, 4), (4, 5)]
        assert plan_requests([], max_texts=2, max_chars=None) == []
        assert plan_requests([1], max_texts=2, max_chars=None) == [(0, 1)]

    def test_requests_are_cut_at_the_character_budget(self) -> None:
        assert plan_requests([40, 40, 40, 10], max_texts=10, max_chars=100) == [(0, 2), (2, 4)]
        # A text over the budget on its own still goes, alone.
        assert plan_requests([500, 10, 10], max_texts=10, max_chars=100) == [(0, 1), (1, 3)]
        assert plan_requests([50, 50, 1], max_texts=10, max_chars=100) == [(0, 2), (2, 3)]

    def test_texts_go_out_in_input_order_at_the_providers_batch_size(self) -> None:
        model = FakeModel()
        texts = [f"text {i}" for i in range(150)]
        vectors = _docs(_embedder(model, "openai", embed_concurrency=1), texts)
        assert [len(sent) for sent in model.sent] == [64, 64, 22]
        assert [text for sent in model.sent for text in sent] == texts
        assert vectors == [_vector(text) for text in texts]

    @pytest.mark.parametrize(
        ("provider", "size"), [("openai", 64), ("google", 100), ("cohere-api", 96)]
    )
    def test_each_provider_takes_its_own_batch_size(self, provider: str, size: int) -> None:
        model = FakeModel()
        _docs(_embedder(model, provider, embed_concurrency=1), ["x"] * (size + 1))
        assert [len(sent) for sent in model.sent] == [size, 1]

    def test_a_request_closes_at_the_providers_character_budget(self) -> None:
        """OpenAI caps the tokens of one request, so 64 long texts never go as one."""
        spec = PROVIDERS["openai"]
        assert spec.max_request_chars == 600_000
        model = FakeModel()
        texts = ["x" * spec.max_chars] * 30
        _docs(_embedder(model, "openai", embed_concurrency=1), texts)
        assert [len(sent) for sent in model.sent] == [25, 5]
        assert all(sum(map(len, sent)) <= 600_000 for sent in model.sent)

    def test_requests_in_flight_never_pass_the_concurrency(self) -> None:
        model = FakeModel()
        _docs(_embedder(model, "openai", batch_size=1, embed_concurrency=3), ["x"] * 20)
        assert len(model.calls) == 20
        assert model.max_in_flight == 3

    @pytest.mark.parametrize(
        ("provider", "limit"), [("openai", 4), ("google", 2), ("cohere-api", 2)]
    )
    def test_each_provider_has_its_own_concurrency(self, provider: str, limit: int) -> None:
        model = FakeModel()
        _docs(_embedder(model, provider, batch_size=1), ["x"] * 20)
        assert model.max_in_flight == limit

    def test_an_empty_input_makes_no_request(self) -> None:
        model = FakeModel()
        assert _docs(_embedder(model), []) == []
        assert model.calls == []


class TestCharacterCap:
    @pytest.mark.parametrize(
        ("provider", "cap"), [("openai", 24_000), ("google", 24_000), ("cohere-api", 50_000)]
    )
    def test_a_text_over_the_providers_cap_is_cut_before_the_call(
        self, provider: str, cap: int, messages: list[tuple[str, str]]
    ) -> None:
        model = FakeModel()
        _docs(_embedder(model, provider), ["short", "x" * (cap + 1), "y" * cap, "z" * (cap + 500)])
        assert [len(text) for text in model.sent[0]] == [5, cap, cap, cap]
        warnings = [message for level, message in messages if level == "WARNING"]
        expected = (
            f"2 of 4 texts are over the {provider} provider's cap of {cap} characters and were "
            "embedded up to it (content past the cap will not match a search)"
        )
        assert warnings == [expected]

    def test_texts_under_the_cap_log_no_warning(self, messages: list[tuple[str, str]]) -> None:
        _docs(_embedder(FakeModel()), ["short", "x" * 24_000])
        assert [message for level, message in messages if level == "WARNING"] == []

    def test_a_query_over_the_cap_is_cut_and_said_so(self, messages: list[tuple[str, str]]) -> None:
        model = FakeModel()
        _embedder(model).embed_query("q" * 30_000)
        assert len(model.sent[0][0]) == 24_000
        assert ("WARNING", "Clipping query for embedding: 30000 chars -> 24000") in messages

    def test_a_stored_row_is_flagged_by_the_cap_of_the_provider_that_embedded_it(
        self, corpus_root: Path, tmp_path: Path
    ) -> None:
        """A text between the two caps is whole under Cohere and cut under OpenAI; the row says which."""
        rewrite_step_text(corpus_root, "ua-1", "y" * 30_000)
        flags: dict[str, bool] = {}
        for provider in ("openai", "cohere-api"):
            settings = _settings(provider, lance_uri=tmp_path / provider)
            store = LanceVectorStore(settings.resolve_lance_uri(corpus_root), dim=DIM)
            embedder = PydanticAiEmbedder(settings, model_factory=lambda _settings: FakeModel())
            asyncio.run(
                run_backfill(
                    corpus_root=corpus_root,
                    settings=settings,
                    embedder=embedder,
                    store=store,
                    text_rows=fixture_text_rows(),
                )
            )
            store.close()
            table = f"{lance_store.STORE_ALIAS}.main.{lance_store.TABLE_NAME}"
            with lance_store.connect_db(settings.resolve_lance_uri(corpus_root)) as conn:
                rows = conn.con.execute(
                    f"SELECT truncated FROM {table} WHERE uuid = 'ua-1'"
                ).fetchall()
            flags[provider] = bool(rows[0][0])
        assert flags == {"openai": True, "cohere-api": False}

    def test_a_stored_row_shortened_after_a_refusal_is_flagged_though_under_the_cap(
        self, corpus_root: Path, tmp_path: Path
    ) -> None:
        """A dense text can be under the character cap and over the model's token limit.

        The adapter then embeds its first half, so the row's vector can't
        match content past that, and the stored flag has to say so.
        """
        cap = PROVIDERS["openai"].max_chars
        rewrite_step_text(corpus_root, "ua-1", "y" * (cap - 1))

        def respond(call: Call, _number: int) -> Sequence[Sequence[float]]:
            if any(len(text) > cap // 2 for text in call.texts):
                raise _http(ModelContextWindowExceededError, 400, "maximum context length")
            return [_vector(text) for text in call.texts]

        model = FakeModel(respond)
        settings = _settings("openai", lance_uri=tmp_path / "store")
        store = LanceVectorStore(settings.resolve_lance_uri(corpus_root), dim=DIM)
        embedder = PydanticAiEmbedder(settings, model_factory=lambda _settings: model)
        written = asyncio.run(
            run_backfill(
                corpus_root=corpus_root,
                settings=settings,
                embedder=embedder,
                store=store,
                text_rows=fixture_text_rows(),
            )
        )
        store.close()
        assert written == len(EXPECTED_EMBEDDABLE_UUIDS)
        assert max(len(text) for sent in model.sent for text in sent) == cap - 1
        table = f"{lance_store.STORE_ALIAS}.main.{lance_store.TABLE_NAME}"
        with lance_store.connect_db(settings.resolve_lance_uri(corpus_root)) as conn:
            rows = conn.con.execute(f"SELECT uuid, truncated FROM {table}").fetchall()
        assert {uuid: bool(flag) for uuid, flag in rows} == {
            uuid: uuid == "ua-1" for uuid in EXPECTED_EMBEDDABLE_UUIDS
        }


class TestRetries:
    @pytest.mark.parametrize(
        "transient",
        [
            lambda: _http(ModelRateLimitError, 429),
            lambda: _http(ModelServerError, 500),
            lambda: ModelAPIError("fake-embedding", "connection reset"),
            TimeoutError,
        ],
        ids=["rate-limit", "server-error", "plain-api-error", "timeout"],
    )
    def test_what_waiting_may_fix_is_tried_again(self, transient: Callable[[], Exception]) -> None:
        error = transient()
        retried = pydantic_ai_embedder._is_transient(error)

        def respond(call: Call, number: int) -> Sequence[Sequence[float]]:
            if number <= 2:
                raise error
            return [_vector(text) for text in call.texts]

        model = FakeModel(respond)
        vectors = _docs(_embedder(model), ["a", "b"])
        if retried:
            assert len(model.calls) == 3
            assert vectors == [_vector("a"), _vector("b")]
        else:
            # An API error of no transient class is final: one attempt, both slots empty.
            assert len(model.calls) == 1
            assert vectors == [None, None]

    def test_the_transient_classes_are_pydantic_ais_own_plus_a_timeout(self) -> None:
        from pydantic_ai.capabilities import TRANSIENT_MODEL_ERRORS
        from pydantic_ai.exceptions import ModelConnectionError, ModelUnavailableError

        assert {
            ModelRateLimitError,
            ModelUnavailableError,
            ModelServerError,
            ModelConnectionError,
        } <= set(TRANSIENT_MODEL_ERRORS)
        is_transient = pydantic_ai_embedder._is_transient
        assert is_transient(TimeoutError())
        assert is_transient(_http(ModelRateLimitError, 429))
        for final in (
            _http(ModelAuthenticationError, 401),
            _http(ModelRequestRejectedError, 400),
            _http(ModelQuotaExceededError, 429),
            _http(ModelNotFoundError, 404),
            ValueError("x"),
        ):
            assert not is_transient(final)

    def test_a_request_that_never_recovers_stops_at_the_attempt_budget(self) -> None:
        def respond(_call: Call, _number: int) -> Sequence[Sequence[float]]:
            raise _http(ModelRateLimitError, 429)

        model = FakeModel(respond)
        assert MAX_ATTEMPTS == 10
        assert _docs(_embedder(model), ["a", "b"]) == [None, None]
        assert len(model.calls) == MAX_ATTEMPTS

    def test_the_wait_between_attempts_is_the_bedrock_adapters(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Exponential from 2 to 60 seconds, read off the policy this module ships with."""
        monkeypatch.undo()
        wait: Any = pydantic_ai_embedder.RETRY_WAIT
        assert (wait.multiplier, wait.min, wait.max) == (2, 2, 60)

    def test_an_attempt_that_outlives_the_deadline_is_a_timeout_and_is_retried(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(pydantic_ai_embedder, "REQUEST_TIMEOUT_SECONDS", 0.01)

        class SlowOnce(FakeModel):
            @override
            async def embed(
                self,
                inputs: str | Sequence[str],
                *,
                input_type: EmbedInputType,
                settings: EmbeddingSettings | None = None,
            ) -> EmbeddingResult:
                if not self.calls:
                    self.calls.append(Call(texts=[], input_type=input_type, settings={}))
                    await asyncio.sleep(5)
                return await super().embed(inputs, input_type=input_type, settings=settings)

        model = SlowOnce()
        assert _docs(_embedder(model), ["a"]) == [_vector("a")]
        assert len(model.calls) == 2

    def test_each_retry_is_logged_before_its_wait(self, messages: list[tuple[str, str]]) -> None:
        def respond(call: Call, number: int) -> Sequence[Sequence[float]]:
            if number == 1:
                raise _http(ModelRateLimitError, 429, "slow down")
            return [_vector(text) for text in call.texts]

        _docs(_embedder(FakeModel(respond)), ["a"])
        retries = [m for level, m in messages if level == "WARNING" and "trying again" in m]
        assert len(retries) == 1
        assert retries[0].startswith("Embedding request failed on attempt 1 (")
        assert "slow down" in retries[0]

    def test_a_query_is_retried_the_same_way(self) -> None:
        def respond(call: Call, number: int) -> Sequence[Sequence[float]]:
            if number <= 3:
                raise _http(ModelServerError, 503)
            return [_vector(text) for text in call.texts]

        model = FakeModel(respond)
        assert _embedder(model).embed_query("q") == _vector("q")
        assert len(model.calls) == 4


def _always(error: Callable[[], Exception]) -> Callable[[Call, int], Sequence[Sequence[float]]]:
    def respond(_call: Call, _number: int) -> Sequence[Sequence[float]]:
        raise error()

    return respond


class TestErrorTaxonomy:
    """A bad key or model ends the run; no slot is filled with ``None`` under it."""

    def test_a_rejected_key_is_terminal_and_is_never_retried(self) -> None:
        def bad_key() -> Exception:
            return _http(
                ModelAuthenticationError, 401, "Incorrect API key provided: sk-live-****abcd"
            )

        model = FakeModel(_always(bad_key))
        embedder = _embedder(model, "openai", batch_size=2, embed_concurrency=2)
        with pytest.raises(EmbeddingProviderMisconfigured) as excinfo:
            _docs(embedder, [f"text {i}" for i in range(20)])
        error = excinfo.value
        assert error.terminal is True
        assert (
            str(error)
            == "the OpenAI API rejected the API key of the openai embedding provider (HTTP 401)"
        )
        # The vendor's message can echo part of the key; none of it is repeated.
        assert "sk-live" not in str(error)
        assert (
            error.hint
            == "check the key in OPENAI_API_KEY, and that it may call text-embedding-3-large"
        )
        # Ten requests were planned. Two were in flight when the key was refused; none followed.
        assert len(model.calls) == 2

    def test_once_the_run_has_ended_no_later_call_reaches_the_provider(self) -> None:
        model = FakeModel(_always(lambda: _http(ModelAuthenticationError, 403)))
        embedder = _embedder(model)
        with pytest.raises(EmbeddingProviderMisconfigured):
            _docs(embedder, ["a"])
        with pytest.raises(EmbeddingProviderMisconfigured):
            _docs(embedder, ["b"])
        assert len(model.calls) == 1

    def test_a_key_under_googles_second_variable_is_named_in_the_hint(self) -> None:
        model = FakeModel(_always(lambda: _http(ModelAuthenticationError, 400)))
        with pytest.raises(EmbeddingProviderMisconfigured) as excinfo:
            _docs(_embedder(model, "google"), ["a"])
        assert "the Gemini API rejected the API key" in str(excinfo.value)
        assert excinfo.value.hint is not None
        assert "GOOGLE_API_KEY or GEMINI_API_KEY" in excinfo.value.hint

    def test_an_unknown_model_is_terminal_and_names_the_setting(self) -> None:
        model = FakeModel(_always(lambda: _http(ModelNotFoundError, 404, "no such model")))
        embedder = _embedder(model, "openai", embed_model_id="text-embedding-9")
        with pytest.raises(EmbeddingProviderMisconfigured, match="'text-embedding-9'") as excinfo:
            _docs(embedder, ["a", "b"])
        assert excinfo.value.hint is not None
        assert "ATIF_SQL_EMBED_MODEL_ID" in excinfo.value.hint
        assert "text-embedding-3-large" in excinfo.value.hint
        assert len(model.calls) == 1

    def test_a_usage_error_from_the_library_is_terminal(self) -> None:
        model = FakeModel(_always(lambda: UserError("model requests are not allowed")))
        with pytest.raises(EmbeddingProviderMisconfigured, match="not allowed"):
            _docs(_embedder(model), ["a"])

    def test_a_request_every_text_of_is_refused_is_terminal_after_a_few_tries(self) -> None:
        """A refusal that follows every text is about the request: say so instead of emptying the run."""
        model = FakeModel(
            _always(lambda: _http(ModelRequestRejectedError, 400, "dimensions not supported"))
        )
        embedder = _embedder(model, "openai", embed_concurrency=1)
        with pytest.raises(
            EmbeddingProviderMisconfigured, match="dimensions not supported"
        ) as excinfo:
            _docs(embedder, [f"text {i}" for i in range(64)])
        assert excinfo.value.hint is not None
        assert "ATIF_SQL_OUTPUT_DIMENSION" in excinfo.value.hint
        # 64 texts are halved down to one text (7 requests), and two more are refused alone
        # (3 requests). From there no request is narrowed: the last text and the four halves
        # still waiting go once each. 15 requests, where narrowing all of it takes 127.
        assert [len(sent) for sent in model.sent] == [
            *(64, 32, 16, 8, 4, 2, 1),
            *(1, 2, 1),
            *(1, 4, 8, 16, 32),
        ]

    def test_one_refused_text_with_nothing_answered_costs_its_row_and_not_the_run(
        self, messages: list[tuple[str, str]]
    ) -> None:
        """One refusal can be about that one text; a run whose only pending row it is goes on."""
        model = FakeModel(_always(lambda: _http(ModelRequestRejectedError, 422, "bad request")))
        embedder = _embedder(model)
        assert _docs(embedder, ["only"]) == [None]
        assert len(model.calls) == 1
        assert any(
            level == "ERROR" and "refused one text" in m and "bad request" in m
            for level, m in messages
        )
        # Two texts refused alone are still short of the three that end a run.
        assert _docs(embedder, ["again"]) == [None]

    def test_three_texts_refused_alone_with_nothing_answered_end_the_run(self) -> None:
        """Then the refusal is about the request (a width, a model), and the run says so."""
        model = FakeModel(_always(lambda: _http(ModelRequestRejectedError, 422, "bad request")))
        embedder = _embedder(model, "openai", batch_size=1, embed_concurrency=1)
        with pytest.raises(EmbeddingProviderMisconfigured, match="bad request") as excinfo:
            _docs(embedder, ["a", "b", "c"])
        assert excinfo.value.terminal is True
        assert excinfo.value.hint is not None
        assert "ATIF_SQL_OUTPUT_DIMENSION" in excinfo.value.hint
        with pytest.raises(EmbeddingProviderMisconfigured, match="bad request"):
            _docs(embedder, ["d"])
        assert model.sent == [["a"], ["b"], ["c"]]

    def test_the_three_refusals_are_counted_across_the_calls_of_a_run(self) -> None:
        model = FakeModel(_always(lambda: _http(ModelRequestRejectedError, 422, "bad request")))
        embedder = _embedder(model, "openai", batch_size=1, embed_concurrency=1)
        assert _docs(embedder, ["a", "b"]) == [None, None]
        with pytest.raises(EmbeddingProviderMisconfigured, match="bad request"):
            _docs(embedder, ["c"])
        assert model.sent == [["a"], ["b"], ["c"]]

    @pytest.mark.parametrize("refused", [1, 3, 5])
    @pytest.mark.parametrize("concurrency", [1, 4])
    def test_refused_texts_beside_throttled_requests_are_not_a_misconfiguration(
        self, refused: int, concurrency: int, messages: list[tuple[str, str]]
    ) -> None:
        """A request that was throttled to exhaustion was never judged.

        With nothing answered and some texts refused, the provider may be
        refusing the configuration or only those texts. The slots are
        ``None`` and the next run tries again; the run is not ended as one a
        person has to fix.
        """

        def respond(call: Call, _number: int) -> Sequence[Sequence[float]]:
            if any(text.startswith("bad") for text in call.texts):
                raise _http(ModelRequestRejectedError, 400, "this one input is not accepted")
            raise _http(ModelRateLimitError, 429, "slow down")

        model = FakeModel(respond)
        embedder = _embedder(model, "openai", batch_size=2, embed_concurrency=concurrency)
        # The throttled request goes first, so it is in the call whatever the refusals stop.
        texts = ["x0", "x1", *(f"bad{i}" for i in range(refused)), "x2", "x3"]
        assert _docs(embedder, texts) == [None] * len(texts)
        assert not any("misconfig" in m.lower() for _, m in messages)

        # The next call starts its own count: one more refusal alone is one more row.
        assert _docs(embedder, ["bad again"]) == [None]

    def test_a_call_that_ends_with_no_verdict_leaves_the_next_one_free_to_embed(self) -> None:
        answering = False

        def respond(call: Call, _number: int) -> Sequence[Sequence[float]]:
            if answering:
                return [_vector(text) for text in call.texts]
            if any(text.startswith("bad") for text in call.texts):
                raise _http(ModelRequestRejectedError, 400, "not accepted")
            raise _http(ModelRateLimitError, 429, "slow down")

        model = FakeModel(respond)
        embedder = _embedder(model, "openai", batch_size=1, embed_concurrency=1)
        assert _docs(embedder, ["x0", "bad0", "bad1", "bad2", "x1"]) == [None] * 5
        answering = True
        assert _docs(embedder, ["x1", "x2"]) == [_vector("x1"), _vector("x2")]

    def test_three_refused_texts_at_the_head_of_a_run_do_not_end_it(self) -> None:
        """Texts the provider never takes stay pending, so they lead every later run.

        After the third is refused alone nothing has been answered yet, and
        the texts behind them are still sent: the first answer shows the
        refusals were about those three.
        """

        def respond(call: Call, _number: int) -> Sequence[Sequence[float]]:
            if any(text.startswith("bad") for text in call.texts):
                raise _http(ModelRequestRejectedError, 400, "not accepted")
            return [_vector(text) for text in call.texts]

        model = FakeModel(respond)
        embedder = _embedder(model, "openai", embed_concurrency=1)
        texts = ["bad0", "bad1", "bad2", "a", "b", "c", "d", "e"]
        assert _docs(embedder, texts) == [None, None, None, *(_vector(t) for t in texts[3:])]
        assert model.sent == [
            texts,
            texts[:4],
            texts[:2],
            ["bad0"],
            ["bad1"],
            ["bad2", "a"],
            ["bad2"],
            ["a"],
            texts[4:],
        ]

    def test_an_exhausted_quota_keeps_what_was_embedded_and_stops_the_next_call(
        self, messages: list[tuple[str, str]]
    ) -> None:
        def respond(call: Call, _number: int) -> Sequence[Sequence[float]]:
            if "b" in call.texts:
                raise _http(ModelQuotaExceededError, 429, "daily quota used up")
            return [_vector(text) for text in call.texts]

        model = FakeModel(respond)
        embedder = _embedder(model, "google", batch_size=1, embed_concurrency=1)
        assert _docs(embedder, ["a", "b", "c"]) == [_vector("a"), None, None]
        # The request for "c" was never sent, and a quota error is not retried.
        assert model.sent == [["a"], ["b"]]
        with pytest.raises(EmbeddingProviderUnavailable, match="out of quota") as excinfo:
            _docs(embedder, ["d"])
        assert excinfo.value.terminal is False
        assert excinfo.value.hint is not None
        assert "run again once the quota resets" in excinfo.value.hint
        assert model.sent == [["a"], ["b"]]
        assert any(level == "ERROR" and "daily quota used up" in m for level, m in messages)

    def test_a_quota_exhausted_before_any_vector_raises_at_once(self) -> None:
        model = FakeModel(_always(lambda: _http(ModelQuotaExceededError, 429)))
        with pytest.raises(EmbeddingProviderUnavailable, match="out of quota"):
            _docs(_embedder(model), ["a", "b"])
        assert len(model.calls) == 1


class TestRefusedRequests:
    """A refusal of several texts is narrowed to the text at fault, which costs one row."""

    def test_a_refused_request_is_halved_until_the_text_at_fault_is_alone(
        self, messages: list[tuple[str, str]]
    ) -> None:
        def respond(call: Call, _number: int) -> Sequence[Sequence[float]]:
            if "poison" in call.texts:
                raise _http(ModelRequestRejectedError, 400, "invalid input")
            return [_vector(text) for text in call.texts]

        model = FakeModel(respond)
        texts = [f"text {i}" for i in range(8)]
        texts[5] = "poison"
        vectors = _docs(_embedder(model), texts)
        assert vectors == [None if text == "poison" else _vector(text) for text in texts]
        assert [len(sent) for sent in model.sent] == [8, 4, 4, 2, 1, 1, 2]
        assert ("ERROR", _refusal_message("invalid input")) in messages

    def test_a_request_over_the_providers_own_limit_recovers_as_two_halves(self) -> None:
        """A limit on a whole request (its text count, its tokens) is met by sending less."""

        def respond(call: Call, _number: int) -> Sequence[Sequence[float]]:
            if len(call.texts) > 3:
                raise _http(
                    ModelRequestRejectedError, 400, "at most 3 requests can be in one batch"
                )
            return [_vector(text) for text in call.texts]

        model = FakeModel(respond)
        texts = [f"text {i}" for i in range(6)]
        assert _docs(_embedder(model), texts) == [_vector(text) for text in texts]
        assert [len(sent) for sent in model.sent] == [6, 3, 3]

    def test_a_text_refused_as_too_long_is_halved_and_sent_again(
        self, messages: list[tuple[str, str]]
    ) -> None:
        def respond(call: Call, _number: int) -> Sequence[Sequence[float]]:
            if any(len(text) > 3_000 for text in call.texts):
                raise _http(
                    ModelContextWindowExceededError, 400, "maximum context length is 8192 tokens"
                )
            return [_vector(text) for text in call.texts]

        model = FakeModel(respond)
        dense = "漢" * 10_000
        vectors = _docs(_embedder(model), ["short", dense])
        assert vectors == [_vector("short"), _vector(dense[:2_500])]
        assert [[len(text) for text in sent] for sent in model.sent] == [
            [5, 10_000],
            [5],
            [10_000],
            [5_000],
            [2_500],
        ]
        assert any(
            level == "WARNING" and "refused a text of 10000 characters as too long" in m
            for level, m in messages
        )

    def test_the_slots_shortened_in_a_call_are_reported_for_that_call_only(self) -> None:
        """The use case reads them after the call to stamp those rows ``truncated``."""

        def respond(call: Call, _number: int) -> Sequence[Sequence[float]]:
            if any(len(text) > 3_000 for text in call.texts):
                raise _http(ModelContextWindowExceededError, 400, "maximum context length")
            return [_vector(text) for text in call.texts]

        embedder = _embedder(FakeModel(respond), "openai", batch_size=2, embed_concurrency=1)
        assert embedder.shortened_slots() == frozenset()
        dense = "漢" * 10_000
        vectors = _docs(embedder, ["a", "b", "c", dense, "e", dense[:4_000]])
        assert vectors[3] == _vector(dense[:2_500])
        assert vectors[5] == _vector(dense[:2_000])
        assert embedder.shortened_slots() == frozenset({3, 5})
        _docs(embedder, [dense, "b"])
        assert embedder.shortened_slots() == frozenset({0})
        _docs(embedder, ["a", "b"])
        assert embedder.shortened_slots() == frozenset()
        _docs(embedder, [])
        assert embedder.shortened_slots() == frozenset()

    def test_a_text_still_too_long_after_every_halving_costs_its_own_row_only(self) -> None:
        def respond(call: Call, _number: int) -> Sequence[Sequence[float]]:
            if any(len(text) > 10 for text in call.texts):
                raise _http(ModelContextWindowExceededError, 400, "too long")
            return [_vector(text) for text in call.texts]

        model = FakeModel(respond)
        assert SHRINK_STEPS == 3
        embedder = _embedder(model)
        vectors = _docs(embedder, ["short", "x" * 1_000])
        assert vectors == [_vector("short"), None]
        assert [len(sent[0]) for sent in model.sent[2:]] == [1_000, 500, 250, 125]
        # It has no vector, and so no row, but its slot was shortened all the same.
        assert embedder.shortened_slots() == frozenset({1})

    def test_a_text_refused_after_others_were_answered_is_not_a_misconfiguration(self) -> None:
        def respond(call: Call, _number: int) -> Sequence[Sequence[float]]:
            if call.texts == ["poison"]:
                raise _http(ModelRequestRejectedError, 400, "invalid input")
            return [_vector(text) for text in call.texts]

        model = FakeModel(respond)
        embedder = _embedder(model, "openai", batch_size=1, embed_concurrency=1)
        assert _docs(embedder, ["fine", "poison"]) == [_vector("fine"), None]
        assert _docs(embedder, ["poison"]) == [None]


def _refusal_message(detail: str) -> str:
    error = _http(ModelRequestRejectedError, 400, detail)
    return (
        f"The openai provider refused one text ({type(error).__name__}: {error}); "
        "that row stays unembedded"
    )


class TestPerTextOutcomes:
    def test_a_request_that_fails_for_good_keeps_its_siblings(
        self, messages: list[tuple[str, str]]
    ) -> None:
        """Its siblings' vectors were already billed; the port wants them back."""

        def respond(call: Call, _number: int) -> Sequence[Sequence[float]]:
            if "b0" in call.texts:
                raise _http(ModelServerError, 500, "upstream failed")
            return [_vector(text) for text in call.texts]

        model = FakeModel(respond)
        texts = ["a0", "a1", "b0", "b1", "c0", "c1"]
        vectors = _docs(_embedder(model, "openai", batch_size=2), texts)
        assert vectors == [_vector("a0"), _vector("a1"), None, None, _vector("c0"), _vector("c1")]
        errors = [m for level, m in messages if level == "ERROR"]
        assert len(errors) == 1
        assert errors[0].startswith("A request of 2 texts failed for good (")
        assert "upstream failed" in errors[0]

    def test_every_request_failing_for_good_is_all_none_and_not_an_exception(self) -> None:
        model = FakeModel(_always(lambda: _http(ModelServerError, 502)))
        assert _docs(_embedder(model, "openai", batch_size=2), ["a", "b", "c"]) == [
            None,
            None,
            None,
        ]

    def test_an_error_no_class_here_expects_costs_the_text_at_fault_and_is_logged(
        self, messages: list[tuple[str, str]]
    ) -> None:
        """An SDK can raise anything for one text it can't send; its neighbors keep their vectors.

        The error is logged by its class. Its text is the SDK's, about a
        request it could not build, and can quote that request.
        """

        def respond(call: Call, _number: int) -> Sequence[Sequence[float]]:
            if "b" in call.texts:
                msg = "something else"
                raise RuntimeError(msg)
            return [_vector(text) for text in call.texts]

        model = FakeModel(respond)
        vectors = _docs(_embedder(model, "openai"), ["a", "b", "c"])
        assert vectors == [_vector("a"), None, _vector("c")]
        assert model.sent == [["a", "b", "c"], ["a"], ["b", "c"], ["b"], ["c"]]
        logged = (
            "A request of 1 texts failed for good (RuntimeError); keeping the "
            "requests that succeeded — the next run re-picks these rows"
        )
        assert [m for level, m in messages if level == "ERROR"] == [logged]
        assert (
            "WARNING",
            (
                "A request of 3 texts to the openai provider failed (RuntimeError); "
                "sending it as two halves"
            ),
        ) in messages
        assert not any("something else" in m for _, m in messages)

    def test_one_text_an_sdk_cannot_send_costs_one_slot_of_a_full_request(self) -> None:
        texts = [f"text {i:02d}" for i in range(64)]

        def respond(call: Call, _number: int) -> Sequence[Sequence[float]]:
            if "text 10" in call.texts:
                msg = "an SDK refused to serialize one input"
                raise ValueError(msg)
            return [_vector(text) for text in call.texts]

        model = FakeModel(respond)
        vectors = _docs(_embedder(model, "openai"), texts)
        assert vectors == [None if text == "text 10" else _vector(text) for text in texts]
        # Narrowed by halves: 64, then one failing and one answered request per level.
        assert len(model.calls) == 13

    def test_an_error_of_no_class_on_a_text_alone_is_not_counted_as_a_refusal(
        self, messages: list[tuple[str, str]]
    ) -> None:
        """It says nothing about the configuration, however many texts raise it."""

        def respond(_call: Call, _number: int) -> Sequence[Sequence[float]]:
            msg = "something else"
            raise RuntimeError(msg)

        model = FakeModel(respond)
        embedder = _embedder(model, "openai", batch_size=1, embed_concurrency=1)
        assert _docs(embedder, ["a", "b", "c", "d", "e"]) == [None] * 5
        assert len(model.calls) == 5
        assert len([m for level, m in messages if level == "ERROR"]) == 5

    @pytest.mark.parametrize("error", [MemoryError, RecursionError])
    def test_an_error_about_the_process_is_raised_and_its_request_is_not_narrowed(
        self, error: type[Exception]
    ) -> None:
        """Out of memory, or out of stack, is not about one text: sending halves would only repeat it."""

        def respond(_call: Call, _number: int) -> Sequence[Sequence[float]]:
            raise error

        model = FakeModel(respond)
        with pytest.raises(error):
            _docs(_embedder(model, "openai", embed_concurrency=1), ["a", "b", "c", "d"])
        assert [len(sent) for sent in model.sent] == [4]

    def test_requests_that_all_raise_an_error_of_no_class_are_not_narrowed_without_end(
        self, messages: list[tuple[str, str]]
    ) -> None:
        """Nine texts in a row that fail alone say the fault is not in the texts.

        Narrowing every request to single texts takes 127 requests for 64
        texts, 508 for this call. The first request is narrowed until nine
        of its texts have failed alone with nothing answered between them
        (23 requests); from there a request that raises is not narrowed, so
        the seven halves still waiting and the three other requests go once.
        """

        def respond(_call: Call, _number: int) -> Sequence[Sequence[float]]:
            msg = "an SDK could not build the request"
            raise ValueError(msg)

        model = FakeModel(respond)
        embedder = _embedder(model, "openai", embed_concurrency=1)
        assert _docs(embedder, [f"text {i:03d}" for i in range(256)]) == [None] * 256
        assert [len(sent) for sent in model.sent] == [
            *(64, 32, 16, 8, 4, 2, 1, 1),
            *(2, 1, 1),
            *(4, 2, 1, 1, 2, 1, 1),
            *(8, 4, 2, 1),
            *(1, 2, 4, 16, 32),
            *(64, 64, 64),
        ]
        stopped = [m for level, m in messages if level == "ERROR" and "not narrowed" in m]
        assert stopped == [
            (
                "9 texts in a row failed alone on an error that is not the openai provider's "
                "answer; a request that fails that way is not narrowed for the rest of this call"
            )
        ]
        # The count is the call's own: the next call narrows again from the start.
        assert _docs(embedder, [f"more {i:03d}" for i in range(64)]) == [None] * 64
        assert len(model.calls) == 30 + 27

    def test_texts_an_sdk_cannot_send_that_lie_apart_cost_one_slot_each(self) -> None:
        """An answered request between two such texts starts the count again."""
        texts = [f"text {i:03d}" for i in range(256)]
        unsendable = set(texts[::20])

        def respond(call: Call, _number: int) -> Sequence[Sequence[float]]:
            if unsendable & set(call.texts):
                msg = "an SDK refused to serialize one input"
                raise ValueError(msg)
            return [_vector(text) for text in call.texts]

        vectors = _docs(_embedder(FakeModel(respond), "openai", embed_concurrency=1), texts)
        assert len(unsendable) == 13
        assert vectors == [None if text in unsendable else _vector(text) for text in texts]

    def test_a_failure_in_the_adapters_own_handling_costs_its_request_and_not_the_call(
        self, monkeypatch: pytest.MonkeyPatch, messages: list[tuple[str, str]]
    ) -> None:
        """Whatever escapes one request is logged; the requests beside it keep their vectors."""
        embedder = _embedder(FakeModel(), "openai", batch_size=1)
        embed_group = embedder._embed_group

        async def faulty(model: Any, texts: list[str], **options: Any) -> Any:
            if texts == ["b"]:
                msg = "a defect in the adapter"
                raise AssertionError(msg)
            return await embed_group(model, texts, **options)

        monkeypatch.setattr(embedder, "_embed_group", faulty)
        assert _docs(embedder, ["a", "b", "c"]) == [_vector("a"), None, _vector("c")]
        assert any(
            level == "ERROR"
            and m.startswith("Request at offset 1 (1 texts) failed (AssertionError")
            for level, m in messages
        )

    def test_a_response_the_library_cannot_read_costs_its_request(self) -> None:
        def respond(call: Call, _number: int) -> Sequence[Sequence[float]]:
            if "b" in call.texts:
                msg = "no embeddings field"
                raise UnexpectedModelBehavior(msg)
            return [_vector(text) for text in call.texts]

        model = FakeModel(respond)
        vectors = _docs(_embedder(model, "openai", batch_size=1), ["a", "b"])
        assert vectors == [_vector("a"), None]


class TestVectors:
    def test_a_response_with_fewer_vectors_than_texts_is_never_zipped_onto_the_rows(
        self, messages: list[tuple[str, str]]
    ) -> None:
        """A short response would put every later vector on the wrong row.

        Gemini's client drops an embedding with no values, so the adapter
        counts. Each text of the request is sent again alone, and the one
        text whose vector is missing ends as ``None``.
        """

        def respond(call: Call, _number: int) -> Sequence[Sequence[float]]:
            return [_vector(text) for text in call.texts if text != "dropped"]

        model = FakeModel(respond)
        texts = ["a", "dropped", "c", "d"]
        assert _docs(_embedder(model, "google"), texts) == [
            _vector("a"),
            None,
            _vector("c"),
            _vector("d"),
        ]
        assert [len(sent) for sent in model.sent] == [4, 1, 1, 1, 1]
        assert any(
            level == "ERROR" and "returned 0 vectors for 1 texts" in m for level, m in messages
        )

    def test_a_short_answer_bills_each_text_of_its_request_twice_at_most(self) -> None:
        """A provider bills every text of a request it answers, short or not.

        One vector missing from a request of 100 is 100 billed texts with
        nothing usable. Each text is then sent once more alone: 100 more
        billed texts, 200 in all, and no text is sent a third time.
        """
        texts = [f"text {i:03d}" for i in range(100)]

        def respond(call: Call, _number: int) -> Sequence[Sequence[float]]:
            return [_vector(text) for text in call.texts if text != "text 057"]

        model = FakeModel(respond)
        vectors = _docs(_embedder(model, "google", embed_concurrency=1), texts)
        assert vectors == [None if text == "text 057" else _vector(text) for text in texts]
        # Every request was answered, so every text sent was billed.
        assert [len(sent) for sent in model.sent] == [100] + [1] * 100
        assert sum(len(sent) for sent in model.sent) == 2 * len(texts)

    @pytest.mark.parametrize("count", [1, 2, 7])
    def test_a_provider_that_always_answers_short_is_never_sent_a_text_a_third_time(
        self, count: int
    ) -> None:
        """The worst case for a request of N: N billed in the request and N billed alone."""
        model = FakeModel(lambda _call, _number: [])
        texts = [f"text {i}" for i in range(count)]
        assert _docs(_embedder(model, "openai", embed_concurrency=1), texts) == [None] * count
        billed = sum(len(sent) for sent in model.sent)
        assert billed == (count if count == 1 else 2 * count)
        assert all(sent.count(text) == 1 for sent in model.sent for text in sent)
        assert max(sum(text in sent for sent in model.sent) for text in texts) <= 2

    def test_the_most_a_miscounted_request_can_bill_is_each_text_twice(self) -> None:
        """Seven short answers, then a right one, over and over: the breaker never opens.

        The request of 64 is short, and so is every text alone but each
        eighth. That is the most a provider can answer short without nine
        short answers in a row, and it bills 2N texts: no text a third time.
        """
        texts = [f"text {i:02d}" for i in range(64)]
        answered = set(texts[7::8])

        def respond(call: Call, _number: int) -> Sequence[Sequence[float]]:
            return [
                _vector(text) for text in call.texts if text in answered and len(call.texts) == 1
            ]

        model = FakeModel(respond)
        vectors = _docs(_embedder(model, "openai", embed_concurrency=1), texts)
        assert vectors == [_vector(text) if text in answered else None for text in texts]
        assert [len(sent) for sent in model.sent] == [64] + [1] * 64
        assert sum(len(sent) for sent in model.sent) == 2 * len(texts)

    def test_a_provider_that_answers_short_every_time_is_stopped_at_the_ninth_answer(
        self, messages: list[tuple[str, str]]
    ) -> None:
        """Every answered request is billed, and a provider that drops vectors keeps none of it.

        Three calls of 256 texts at Gemini's 100 a request were 777 requests
        and 1,536 billed texts with nothing stored. The ninth short answer
        in a row stops the call: one request of 100 and eight texts alone,
        108 billed texts, and no later call reaches the provider.
        """
        model = FakeModel(lambda _call, _number: [])
        embedder = _embedder(model, "google", embed_concurrency=1)
        for chunk in range(3):
            with pytest.raises(EmbeddingProviderUnavailable) as excinfo:
                _docs(embedder, [f"chunk {chunk} text {i:03d}" for i in range(256)])
            assert excinfo.value.terminal is False
            assert str(excinfo.value) == (
                "the google provider answered 9 requests in a row with another number of "
                "vectors than texts; it is sent nothing more in this run"
            )
            assert excinfo.value.hint is not None
            assert "the rows embedded so far are stored" in excinfo.value.hint
        assert [len(sent) for sent in model.sent] == [100] + [1] * 8
        assert sum(len(sent) for sent in model.sent) == 108
        assert len([m for level, m in messages if level == "ERROR" and "in a row" in m]) == 1

    def test_requests_in_flight_when_the_breaker_opens_are_the_last_ones_sent(self) -> None:
        """At a concurrency of two, the second request was already out; no third one follows."""
        model = FakeModel(lambda _call, _number: [])
        embedder = _embedder(model, "google")
        with pytest.raises(EmbeddingProviderUnavailable):
            _docs(embedder, [f"text {i:03d}" for i in range(512)])
        assert sorted(len(sent) for sent in model.sent)[-3:] == [1, 100, 100]
        assert sum(len(sent) for sent in model.sent) <= 2 * 100 + 8

    def test_what_was_embedded_before_the_breaker_opened_is_kept(self) -> None:
        """The call returns the vectors it has; the next call raises without a request."""

        def respond(call: Call, number: int) -> Sequence[Sequence[float]]:
            return [_vector(text) for text in call.texts if number == 1]

        model = FakeModel(respond)
        embedder = _embedder(model, "openai", batch_size=10, embed_concurrency=1)
        texts = [f"text {i:02d}" for i in range(40)]
        vectors = _docs(embedder, texts)
        assert vectors == [_vector(text) for text in texts[:10]] + [None] * 30
        # One answered request, one short one, eight of its texts alone; two requests never sent.
        assert [len(sent) for sent in model.sent] == [10, 10] + [1] * 8
        with pytest.raises(EmbeddingProviderUnavailable, match="9 requests in a row"):
            _docs(embedder, ["later"])
        assert len(model.calls) == 10

    @pytest.mark.parametrize(("dropped", "opens"), [(8, False), (9, True)])
    def test_the_breaker_opens_past_eight_short_answers_in_a_row_and_not_at_eight(
        self, dropped: int, opens: bool
    ) -> None:
        """A right answer starts the count again, so texts a provider drops must lie together.

        Twenty texts as one request, with ``dropped`` texts in a row from
        the sixth on that the provider answers with no vector. The request
        is short, the first five texts alone are answered, then the dropped
        ones are short one after another.
        """
        texts = [f"text {i:02d}" for i in range(20)]
        lost = set(texts[5 : 5 + dropped])

        def respond(call: Call, _number: int) -> Sequence[Sequence[float]]:
            return [_vector(text) for text in call.texts if text not in lost]

        model = FakeModel(respond)
        embedder = _embedder(model, "openai", embed_concurrency=1)
        vectors = _docs(embedder, texts)
        if opens:
            assert vectors == [_vector(text) for text in texts[:5]] + [None] * 15
            assert [len(sent) for sent in model.sent] == [20] + [1] * 14
            with pytest.raises(EmbeddingProviderUnavailable):
                _docs(embedder, ["later"])
        else:
            assert vectors == [None if text in lost else _vector(text) for text in texts]
            assert [len(sent) for sent in model.sent] == [20] + [1] * 20
            assert _docs(embedder, ["later"]) == [_vector("later")]

    def test_short_answers_are_counted_within_one_call(self) -> None:
        """Eight in one call and eight in the next are not sixteen in a row."""
        model = FakeModel(lambda _call, _number: [])
        embedder = _embedder(model, "openai", embed_concurrency=1)
        for chunk in range(3):
            assert _docs(embedder, [f"chunk {chunk} text {i}" for i in range(7)]) == [None] * 7
        assert [len(sent) for sent in model.sent] == ([7] + [1] * 7) * 3

    def test_a_long_answer_is_treated_as_a_short_one(self) -> None:
        """More vectors than texts can't be matched to rows either."""

        def respond(call: Call, _number: int) -> Sequence[Sequence[float]]:
            extra = [_vector("extra")] if len(call.texts) > 1 else []
            return [*(_vector(text) for text in call.texts), *extra]

        model = FakeModel(respond)
        texts = ["a", "b", "c"]
        assert _docs(_embedder(model), texts) == [_vector(text) for text in texts]
        assert [len(sent) for sent in model.sent] == [3, 1, 1, 1]

    def test_one_merged_vector_for_several_texts_is_refused(self) -> None:
        """What a plain list of strings gets from Gemini Embedding 2: one vector for all of it."""

        def respond(call: Call, _number: int) -> Sequence[Sequence[float]]:
            return [_vector("".join(call.texts))]

        model = FakeModel(respond)
        with_merge = _docs(_embedder(model, "google"), ["a", "b"])
        # Alone, each text gets its own vector; the merged one is never stored.
        assert with_merge == [_vector("a"), _vector("b")]
        assert [len(sent) for sent in model.sent] == [2, 1, 1]

    def test_integers_come_back_as_floats(self) -> None:
        model = FakeModel(lambda call, _number: [[1] * DIM for _ in call.texts])
        (vector,) = _docs(_embedder(model), ["a"])
        assert vector is not None
        assert all(type(x) is float for x in vector)

    def test_a_vector_the_provider_left_wide_is_cut_and_normalized(self) -> None:
        wide = [3.0, 4.0] + [12.0] * (2 * DIM - 2)
        model = FakeModel(lambda call, _number: [wide for _ in call.texts])
        (vector,) = _docs(_embedder(model), ["a"])
        assert vector is not None
        assert len(vector) == DIM
        assert math.isclose(math.sqrt(sum(x * x for x in vector)), 1.0, rel_tol=1e-9)
        assert math.isclose(vector[1] / vector[0], 4.0 / 3.0, rel_tol=1e-9)

    def test_a_vector_at_the_asked_width_is_returned_as_the_provider_sent_it(self) -> None:
        """Only a cut made here changes the length, so only then is it normalized again."""
        model = FakeModel(lambda call, _number: [[2.0] * DIM for _ in call.texts])
        assert _docs(_embedder(model), ["a"]) == [[2.0] * DIM]

    def test_a_narrow_vector_costs_its_request_and_is_not_split(
        self, messages: list[tuple[str, str]]
    ) -> None:
        """Every text of the request has the same wrong width; halving would only repeat it."""
        model = FakeModel(lambda call, _number: [[1.0] * (DIM - 1) for _ in call.texts])
        assert _docs(_embedder(model), ["a", "b"]) == [None, None]
        assert len(model.calls) == 1
        assert any(f"a vector {DIM - 1} wide for a store {DIM} wide" in m for _, m in messages)

    @pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
    def test_a_non_finite_vector_is_none_and_its_neighbors_are_kept(self, bad: float) -> None:
        def respond(call: Call, _number: int) -> Sequence[Sequence[float]]:
            return [[bad] * DIM if text == "b" else _vector(text) for text in call.texts]

        assert _docs(_embedder(FakeModel(respond)), ["a", "b", "c"]) == [
            _vector("a"),
            None,
            _vector("c"),
        ]

    def test_a_wide_vector_of_zeros_has_no_direction_and_is_none(self) -> None:
        model = FakeModel(lambda call, _number: [[0.0] * (DIM + 1) for _ in call.texts])
        assert _docs(_embedder(model), ["a"]) == [None]


class TestQuery:
    """A query has no sibling to protect, so every failure raises, typed."""

    def test_it_is_synchronous_and_returns_one_vector(self) -> None:
        vector = _embedder(FakeModel()).embed_query("q")
        assert vector == _vector("q")
        assert len(vector) == DIM

    def test_the_use_case_shim_reaches_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        model = FakeModel()
        _use_model(monkeypatch, model)
        assert embed_query("q", settings=_settings()) == _vector("q")

    @pytest.mark.parametrize(
        ("error", "raised"),
        [
            (lambda: _http(ModelAuthenticationError, 401), EmbeddingProviderMisconfigured),
            (lambda: _http(ModelNotFoundError, 404), EmbeddingProviderMisconfigured),
            (lambda: _http(ModelRequestRejectedError, 400), EmbeddingProviderMisconfigured),
            (lambda: UserError("no"), EmbeddingProviderMisconfigured),
            (lambda: _http(ModelContextWindowExceededError, 400), EmbeddingProviderUnavailable),
            (lambda: _http(ModelQuotaExceededError, 429), EmbeddingProviderUnavailable),
            (lambda: _http(ModelRateLimitError, 429), EmbeddingProviderUnavailable),
            (lambda: UnexpectedModelBehavior("odd"), EmbeddingResponseInvalid),
        ],
        ids=["key", "model", "request", "usage", "too-long", "quota", "rate-limit", "unreadable"],
    )
    def test_each_failure_is_a_domain_error(
        self, error: Callable[[], Exception], raised: type[Exception]
    ) -> None:
        model = FakeModel(_always(error))
        with pytest.raises(raised) as excinfo:
            _embedder(model).embed_query("q")
        assert isinstance(excinfo.value.__cause__, type(error()))

    def test_an_error_of_no_library_class_is_a_domain_error_without_its_text(self) -> None:
        """A raw SDK error would reach the command as a traceback; its text can quote the request."""

        def respond(_call: Call, _number: int) -> Sequence[Sequence[float]]:
            msg = "could not encode the-text-of-a-private-query"
            raise ValueError(msg)

        model = FakeModel(respond)
        with pytest.raises(EmbeddingProviderUnavailable) as excinfo:
            _embedder(model).embed_query("q")
        assert str(excinfo.value) == (
            "the openai embedding provider's client could not send the query, or "
            "read the answer to it: ValueError"
        )
        assert isinstance(excinfo.value.__cause__, ValueError)
        assert len(model.calls) == 1

    @pytest.mark.parametrize("error", [MemoryError, RecursionError])
    def test_an_error_about_the_process_is_raised_as_it_is(self, error: type[Exception]) -> None:
        def respond(_call: Call, _number: int) -> Sequence[Sequence[float]]:
            raise error

        with pytest.raises(error):
            _embedder(FakeModel(respond)).embed_query("q")

    def test_a_surrogate_pair_written_as_two_halves_is_sent_as_its_character(self) -> None:
        """Two escapes that spell one character are that character; a half alone is U+FFFD."""
        model = FakeModel()
        embedder = _embedder(model)
        _docs(embedder, ["whole \ud83d\ude00 and half \ude00", "plain"])
        embedder.embed_query("half \ud83d")
        assert model.sent == [["whole \U0001f600 and half \ufffd", "plain"], ["half \ufffd"]]

    def test_a_short_or_non_finite_answer_is_an_invalid_response(self) -> None:
        with pytest.raises(EmbeddingResponseInvalid, match="returned 0 vectors for 1 texts"):
            _embedder(FakeModel(lambda _call, _number: [])).embed_query("q")
        with pytest.raises(EmbeddingResponseInvalid, match="non-finite query vector"):
            _embedder(FakeModel(lambda _call, _number: [[math.nan] * DIM])).embed_query("q")


class _UnreadCorpus:
    """A text-rows port that fails the test when a run reaches the corpus."""

    discovery = "corpus"

    def iter_unembedded(self, *_args: Any, **_kwargs: Any) -> Any:
        msg = "the run read the corpus"
        raise AssertionError(msg)

    def commit(self, *, stored_rows: int) -> None:
        msg = f"the run committed a watermark ({stored_rows})"
        raise AssertionError(msg)


class TestInstallAndKeyChecks:
    def test_the_sdk_module_of_each_vendor_api_is_known(self) -> None:
        assert SDK_MODULES == {"openai": "openai", "google": "google.genai", "cohere-api": "cohere"}
        assert set(SDK_MODULES) == {name for name, spec in PROVIDERS.items() if spec.kind == "api"}

    @pytest.mark.parametrize(
        ("provider", "variable"),
        [
            ("openai", "OPENAI_API_KEY"),
            ("google", "GOOGLE_API_KEY"),
            ("google", "GEMINI_API_KEY"),
            ("cohere-api", "CO_API_KEY"),
        ],
    )
    def test_a_provider_with_its_library_and_a_key_is_ready(
        self, provider: str, variable: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings = _settings(provider)
        assert provider_installed(settings) is True
        assert missing_provider_key(settings) == PROVIDERS[provider].key_variables
        assert provider_ready(settings) is False
        monkeypatch.setenv(variable, "made-up")
        assert missing_provider_key(settings) == ()
        assert provider_ready(settings) is True
        ensure_provider_installed(settings)

    def test_an_empty_key_variable_is_not_a_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "")
        assert missing_provider_key(_settings("openai")) == ("OPENAI_API_KEY",)

    @pytest.mark.parametrize("provider", API_PROVIDERS)
    def test_no_key_stops_a_real_run_before_it_reads_or_writes_anything(
        self, provider: str, tmp_path: Path
    ) -> None:
        settings = _settings(provider)
        with pytest.raises(EmbeddingProviderMisconfigured, match="is not set") as excinfo:
            ensure_provider_installed(settings)
        assert excinfo.value.terminal is True
        with pytest.raises(EmbeddingProviderMisconfigured, match="is not set"):
            asyncio.run(
                run_backfill(corpus_root=tmp_path, settings=settings, text_rows=_UnreadCorpus())
            )
        assert list(tmp_path.iterdir()) == []

    def test_a_missing_extra_is_named_before_the_key_is_looked_for(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(sys.modules, "cohere", None)
        settings = _settings("cohere-api")
        assert provider_installed(settings) is False
        assert provider_ready(settings) is False
        with pytest.raises(EmbeddingProviderNotInstalled) as excinfo:
            ensure_provider_installed(settings)
        assert str(excinfo.value) == (
            "the cohere-api embedding provider needs cohere, which is not installed"
        )
        assert excinfo.value.terminal is True
        assert excinfo.value.hint is not None
        assert "uv tool install 'atif-sql[cohere]'" in excinfo.value.hint
        assert "--extra cohere" in excinfo.value.hint
        assert cost_note() in excinfo.value.hint

    def test_a_missing_parent_package_reads_as_not_installed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(sys.modules, "google", None)
        # Loaded by an earlier test, the submodule would answer for itself.
        monkeypatch.delitem(sys.modules, "google.genai", raising=False)
        assert provider_installed(_settings("google")) is False

    def test_the_local_and_bedrock_providers_have_no_key_to_miss(self) -> None:
        for provider in ("gemma", "cohere"):
            assert missing_provider_key(_settings(provider, output_dimension=None)) == ()
        assert provider_ready(_settings("cohere", output_dimension=None)) is True

    def test_a_dry_run_asks_for_neither_library_nor_key(self, corpus_root: Path) -> None:
        plan = asyncio.run(
            run_backfill(
                corpus_root=corpus_root,
                settings=_settings("google"),
                dry_run=True,
                text_rows=fixture_text_rows(),
            )
        )
        assert isinstance(plan, dict)
        assert (plan["provider"], plan["model"], plan["dim"]) == (
            "google",
            "google:gemini-embedding-2",
            DIM,
        )
        assert plan["store"] == str(corpus_root / "embeddings_lance_google")
        assert (plan["batch_size"], plan["concurrency"]) == (100, 2)


class TestBackfill:
    def test_rows_are_written_under_the_providers_stamp_in_its_own_store(
        self, corpus_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "made-up")
        model = FakeModel()
        _use_model(monkeypatch, model)
        settings = _settings("openai")
        written = asyncio.run(
            run_backfill(corpus_root=corpus_root, settings=settings, text_rows=fixture_text_rows())
        )
        assert written == len(EXPECTED_EMBEDDABLE_UUIDS)
        uri = corpus_root / "embeddings_lance_openai"
        store = LanceVectorStore(uri, dim=DIM)
        assert store.table_identity() == ("openai:text-embedding-3-large", DIM)
        store.close()
        # The corpus now decides for itself: nothing is named, and its one paid store is found.
        decided = EmbedSettings(_env_file=None).for_corpus(corpus_root)  # pyright: ignore[reportCallIssue]
        assert decided.embed_provider == "openai"

    def test_a_rejected_key_ends_the_run_with_nothing_written(
        self, corpus_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "made-up")
        model = FakeModel(_always(lambda: _http(ModelAuthenticationError, 401)))
        _use_model(monkeypatch, model)
        with pytest.raises(EmbeddingProviderMisconfigured, match="rejected the API key"):
            asyncio.run(
                run_backfill(
                    corpus_root=corpus_root,
                    settings=_settings("openai"),
                    text_rows=fixture_text_rows(),
                )
            )
        store = LanceVectorStore(corpus_root / "embeddings_lance_openai", dim=DIM)
        assert store.table_identity() is None
        store.close()


class TestLogging:
    def test_a_run_is_announced_and_summed_up_and_no_text_is_logged(
        self, messages: list[tuple[str, str]]
    ) -> None:
        secret = "the-text-of-a-private-step"
        _docs(_embedder(FakeModel(), "openai", batch_size=2), [secret, "b", "c"])
        info = [m for level, m in messages if level == "INFO"]
        assert info[0] == (
            "Embedding 3 texts in 2 requests (batch_size=2, concurrency=4, "
            "model=openai:text-embedding-3-large)"
        )
        assert info[1].startswith("Embedded 3 of 3 texts across 2 requests in ")
        assert not any(secret in m for _, m in messages)

    def test_an_error_raised_before_a_request_left_is_logged_by_its_class_alone(
        self, messages: list[tuple[str, str]]
    ) -> None:
        """An HTTP stack that refuses a header quotes it, and the header holds the key."""
        quoted = "Illegal header value b'Bearer made-up-key-0123456789\\r'"
        model = FakeModel(_always(lambda: ModelConnectionError("fake-embedding", quoted)))
        embedder = _embedder(model, "cohere-api")
        assert _docs(embedder, ["a"]) == [None]
        assert len(model.calls) == MAX_ATTEMPTS
        warnings = [m for level, m in messages if level == "WARNING"]
        assert warnings[0] == (
            "Embedding request failed on attempt 1 (ModelConnectionError); "
            "trying again in 0 seconds"
        )
        assert len(warnings) == MAX_ATTEMPTS - 1
        assert [m for level, m in messages if level == "ERROR"] == [
            (
                "A request of 1 texts failed for good (ModelConnectionError); keeping the "
                "requests that succeeded — the next run re-picks these rows"
            )
        ]
        with pytest.raises(EmbeddingProviderUnavailable) as excinfo:
            embedder.embed_query("q")
        assert str(excinfo.value) == "the Cohere API failed on the query: ModelConnectionError"
        assert not any("made-up-key" in m for _, m in messages)

    def test_an_sdks_own_words_for_an_error_without_a_status_are_not_repeated(
        self, messages: list[tuple[str, str]]
    ) -> None:
        """pydantic-ai hands on a Cohere SDK error that has no status as that SDK worded it."""
        model = FakeModel(
            _always(lambda: ModelAPIError("fake-embedding", "headers: made-up-key-0123456789"))
        )
        assert _docs(_embedder(model, "cohere-api"), ["a", "b"]) == [None, None]
        assert [m for level, m in messages if level == "ERROR"] == [
            (
                "A request of 2 texts failed for good (ModelAPIError); keeping the "
                "requests that succeeded — the next run re-picks these rows"
            )
        ]

    def test_a_providers_answer_that_repeats_the_key_is_logged_by_its_class_and_status(
        self, monkeypatch: pytest.MonkeyPatch, messages: list[tuple[str, str]]
    ) -> None:
        """A response body is logged as the provider sent it, unless the key is in it."""
        monkeypatch.setenv("OPENAI_API_KEY", "made-up-key-0123456789")
        echo = "no such header value: made-up-key-0123456789"
        model = FakeModel(_always(lambda: _http(ModelRequestRejectedError, 400, echo)))
        assert _docs(_embedder(model, "openai"), ["a"]) == [None]
        errors = [m for level, m in messages if level == "ERROR"]
        assert len(errors) == 1
        assert errors[0].startswith("The openai provider refused one text (")
        assert errors[0].endswith(", HTTP 400); that row stays unembedded")
        assert not any("made-up-key" in m for _, m in messages)


def _probe(source: str) -> str:
    result = subprocess.run(  # noqa: S603 — argv is this interpreter plus a literal probe
        [sys.executable, "-c", source], capture_output=True, text=True, timeout=180, check=False
    )
    assert result.returncode == 0, result.stderr[-800:]
    return result.stdout.strip()


#: Top-level modules that only a vendor API's path may load.
_HOSTED_ONLY = ("pydantic_ai", "openai", "cohere", "genai_prices")

_REPORT = (
    "names = {m.split('.')[0] for m in sys.modules} | "
    "{'google.genai'} & set(sys.modules)\n"
    "print('|'.join(sorted(names & set(watch))))\n"
)


@pytest.mark.parametrize("provider", ["gemma", "cohere"])
def test_the_local_and_bedrock_paths_load_nothing_of_pydantic_ai_or_a_vendor_sdk(
    provider: str,
) -> None:
    """Settings, the use case, the factory and the readiness checks, in a fresh interpreter.

    An import of pydantic-ai at the module scope of the provider table, the
    settings, the use case or the factory would cost every local and Bedrock
    run its load time. The embedder is built, which loads its adapter module.
    """
    probe = (
        "import sys\n"
        "from atif_embed.application import embed\n"
        "from atif_embed.infrastructure import providers\n"
        "from atif_embed.infrastructure.settings import EmbedSettings\n"
        f"settings = EmbedSettings(_env_file=None, embed_provider={provider!r})\n"
        "providers.provider_installed(settings)\n"
        "providers.provider_ready(settings)\n"
        "providers.missing_provider_key(settings)\n"
        "providers.build_embedder(settings)\n"
        "settings.expected_embedding_identity()\n"
        f"watch = {(*_HOSTED_ONLY, 'google.genai')!r}\n" + _REPORT
    )
    assert _probe(probe) == ""


@pytest.mark.parametrize(
    ("provider", "variable"),
    [("openai", "OPENAI_API_KEY"), ("google", "GOOGLE_API_KEY"), ("cohere-api", "CO_API_KEY")],
)
def test_a_vendor_api_path_loads_no_onnx_runtime_and_no_boto3(provider: str, variable: str) -> None:
    """The real model class is built, with a made-up key and no request, in a fresh interpreter.

    The probe also shows the path does load pydantic-ai, so an empty answer
    is not the answer of a path that loaded nothing.
    """
    probe = (
        "import os, sys\n"
        f"os.environ[{variable!r}] = 'made-up'\n"
        "from atif_embed.infrastructure import providers\n"
        "from atif_embed.infrastructure.pydantic_ai_embedder import build_embedding_model\n"
        "from atif_embed.infrastructure.settings import EmbedSettings\n"
        f"settings = EmbedSettings(_env_file=None, embed_provider={provider!r})\n"
        "providers.ensure_provider_installed(settings)\n"
        "embedder = providers.build_embedder(settings)\n"
        "assert 'pydantic_ai' not in sys.modules, 'loaded before a model was asked for'\n"
        "build_embedding_model(settings)\n"
        "watch = ('onnxruntime', 'boto3', 'botocore', 'pydantic_ai')\n" + _REPORT
    )
    assert _probe(probe) == "pydantic_ai"


def test_the_readiness_checks_import_no_vendor_sdk() -> None:
    """``status`` asks whether a provider can run; that question loads no client library."""
    probe = (
        "import os, sys\n"
        "from atif_embed.infrastructure import providers\n"
        "from atif_embed.infrastructure.settings import EmbedSettings\n"
        "for name in ('openai', 'google', 'cohere-api'):\n"
        "    settings = EmbedSettings(_env_file=None, embed_provider=name)\n"
        "    providers.provider_installed(settings)\n"
        "    providers.provider_ready(settings)\n"
        f"watch = {(*_HOSTED_ONLY, 'google.genai')!r}\n" + _REPORT
    )
    assert _probe(probe) == ""

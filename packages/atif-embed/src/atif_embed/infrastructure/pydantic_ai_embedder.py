# SPDX-License-Identifier: Apache-2.0

"""A vendor's own embedding API through pydantic-ai: the ``EmbeddingProvider`` adapter.

One adapter serves every provider whose table row is of kind ``api``
(``openai``, ``google``, ``cohere-api``). pydantic-ai's ``Embedder`` makes the
call; this module owns everything the port asks for around it:

* **Batches.** pydantic-ai sends the texts it is given as one request and
  raises when that request fails. The port wants one slot per text, so the
  adapter cuts the texts into requests of the row's size, runs them under a
  semaphore, and turns a request that fails for good into ``None`` slots
  while its siblings keep their vectors.
* **Retries.** One owner: tenacity here, ten attempts, exponential 2 to 60
  seconds, over pydantic-ai's transient errors. Each vendor SDK's own retries
  are turned off where its client is built, so attempts do not multiply.
* **A refused request.** A rejected key or an unknown model ends the run with
  :class:`~atif_embed.domain.errors.EmbeddingProviderMisconfigured`: no
  sibling request can succeed under it. So does a call that ends with three
  texts refused alone, nothing ever answered and no request failed
  transiently. A request refused for another reason
  is halved until the text at fault is alone, so one text the provider will
  not take costs one row and not the run. A text refused as too long is
  halved and sent again. A request that raises an error of no pydantic-ai
  class (an SDK that can't build it, say) is narrowed the same way, until
  nine texts in a row have failed alone in one call; ``MemoryError`` and
  ``RecursionError`` are raised as they are.
* **Vectors.** One per text is asserted, since a response that is short would
  put every later vector on the wrong row. A request answered with another
  number of vectors than texts is not halved: the provider billed all of it,
  so each of its texts is sent once more alone and no further. Nine such
  answers in a row within one call stop the run, with what was embedded
  kept. Each vector is returned as floats at the configured width,
  re-normalized when it had to be cut here, and ``None`` when it is not
  finite.
* **What leaves the process.** A key with whitespace at an end is refused
  before any request. A lone surrogate in a text is sent as U+FFFD. The
  OpenAI client sends none of the headers ``OPENAI_CUSTOM_HEADERS`` names. A
  log line or an error message repeats an error's text only when the text is
  the provider's answer or this package's own; an error an SDK raised on
  this side of the wire is named by its class, since its text can quote the
  request, the key included.

pydantic-ai and the vendor SDKs are imported inside the functions that use
them, never at module scope: the local and Bedrock providers run without
loading any of it, and the install and key checks import nothing at all.
"""

from __future__ import annotations

import asyncio
import importlib.util
import math
import os
import time
from typing import TYPE_CHECKING, Any

from loguru import logger
from tenacity import (
    AsyncRetrying,
    Retrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from atif_embed.domain.errors import (
    DomainError,
    EmbeddingProviderMisconfigured,
    EmbeddingProviderNotInstalled,
    EmbeddingProviderUnavailable,
    EmbeddingResponseInvalid,
)
from atif_embed.domain.provider_table import PROVIDERS, cost_note
from atif_embed.domain.text_stamp import clip_text

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    import httpx
    import httpx2
    from pydantic_ai import Embedder
    from pydantic_ai.embeddings import EmbeddingModel, EmbeddingResult
    from pydantic_ai.embeddings.result import EmbedInputType
    from tenacity import RetryCallState
    from tenacity.wait import wait_base

    from atif_embed.domain.provider_table import ProviderSpec
    from atif_embed.infrastructure.settings import EmbedSettings

#: The module each ``api`` provider's client is imported from. ``openai`` and
#: ``google.genai`` come with the default install; ``cohere`` with the
#: ``cohere`` extra.
SDK_MODULES: dict[str, str] = {
    "openai": "openai",
    "google": "google.genai",
    "cohere-api": "cohere",
}

#: Each vendor's own endpoint, by the row's name. Every client is built with
#: it stated, because each SDK otherwise takes its base URL from a variable
#: (``OPENAI_BASE_URL``, ``GOOGLE_GEMINI_BASE_URL``, ``CO_API_URL``) that is
#: often set for another tool's gateway. A request that followed it would
#: carry the texts and the key there, and whatever vectors came back would be
#: stored under the vendor's model stamp.
ENDPOINTS: dict[str, str] = {
    "openai": "https://api.openai.com/v1",
    "google": "https://generativelanguage.googleapis.com/",
    "cohere-api": "https://api.cohere.com",
}

#: Attempts at one request, the first included, and the wait between them.
#: The same policy as the Bedrock adapter's: a rate limit's bucket refills
#: over tens of seconds.
MAX_ATTEMPTS = 10
RETRY_WAIT: wait_base = wait_exponential(multiplier=2, min=2, max=60)

#: Seconds one attempt at a document request may take before it counts as a
#: timeout, which is retried. The same for every vendor, whatever its SDK's
#: default. A query goes through pydantic-ai's synchronous call, where the
#: SDK's own timeout is the one in force.
REQUEST_TIMEOUT_SECONDS = 600.0

#: Times a text the provider refuses as too long is halved and sent again.
#: The character cap already keeps a text of ordinary density under the
#: limit, so three halvings (an eighth of the cap) cover text several times
#: denser than any measured here.
SHRINK_STEPS = 3

#: Texts refused one at a time, with no request yet answered, before the
#: refusals are suspected to be about the configuration (a width or a model
#: the provider won't take) and not about those texts. One refusal, or two,
#: can be a text the provider will never take, and such a row must not end
#: every run it is pending in.
_REFUSALS_BEFORE_GIVING_UP = 3

#: Answers in a row, within one ``embed_documents`` call, that may hold
#: another number of vectors than texts were sent. The next one stops the
#: run. A provider bills every request it answers, and a short answer stores
#: nothing, so a provider that answers every request short would be paid
#: twice for every text of a run. The count starts again at any answer with
#: one vector a text, so it is passed only when nothing is answered right in
#: between: nine texts lying together that a provider drops, or a provider
#: that drops everything. Waiting for the ninth costs eight texts sent alone.
_SHORT_ANSWERS_IN_A_ROW = 8

#: Texts in a row, within one ``embed_documents`` call, that may fail alone
#: on an error that is not the provider's answer. Past it, a request that
#: fails that way is no longer narrowed in that call: an error every request
#: raises is not about one text, and narrowing each request down to single
#: texts makes two requests a text. An answered request starts the count
#: again.
_UNSENT_TEXTS_IN_A_ROW = 8

#: Errors about this process and not about a request. They are raised as
#: they are: never taken for a text an SDK could not send, never narrowed,
#: and never turned into ``None`` slots.
_PROCESS_ERRORS = (MemoryError, RecursionError)

#: The variable the OpenAI SDK reads extra request headers from.
_OPENAI_HEADERS_VARIABLE = "OPENAI_CUSTOM_HEADERS"

#: The shortest environment value taken for a key when an error's text is
#: searched for one. A real key is several times longer, and a shorter
#: value (a stray character in a key variable) would match ordinary text.
_SHORTEST_KEY = 8


def missing_sdk_module(spec: ProviderSpec) -> str | None:
    """The module ``spec``'s client needs and the install lacks, or ``None``; imports nothing of it."""
    name = SDK_MODULES.get(spec.name)
    if name is None:
        return None
    try:
        found = importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:
        # The parent package of a dotted name is absent.
        found = False
    return None if found else name


def _key_variable(spec: ProviderSpec) -> str | None:
    """The first of ``spec``'s key variables that holds a value, or ``None``; that value is the key."""
    return next((name for name in spec.key_variables if os.environ.get(name)), None)


def _is_padded(value: str) -> bool:
    """True for a value that begins or ends with whitespace, a line break included."""
    return value != value.strip()


def missing_key_variables(spec: ProviderSpec) -> tuple[str, ...]:
    """The variables ``spec`` has no usable API key in, else ``()``.

    Every key variable of the row when none of them is set. The one variable
    the key is read from when its value begins or ends with whitespace:
    :func:`build_embedding_model` refuses such a key before any request, so
    the checks a command makes before it spends anything call it not ready.
    """
    name = _key_variable(spec)
    if name is None:
        return spec.key_variables
    return (name,) if _is_padded(os.environ.get(name, "")) else ()


def _install_hint(spec: ProviderSpec) -> str:
    """How to get ``spec``'s client, and the other way out."""
    return (
        f"install the {spec.extra} extra: `uv tool install 'atif-sql[{spec.extra}]'` (in a "
        f"checkout, `uv sync --all-packages --extra {spec.extra}`); or select another provider "
        f"with ATIF_SQL_EMBED_PROVIDER: {cost_note()}"
    )


def _no_key(spec: ProviderSpec) -> EmbeddingProviderMisconfigured:
    """The terminal error for an API key that is not set, naming the variables that hold it."""
    names = " or ".join(spec.key_variables)
    msg = (
        f"the {spec.name} embedding provider needs an API key for {spec.host}, "
        f"and {names} is not set"
    )
    hint = (
        f"set {names} in the environment; or select another provider with "
        f"ATIF_SQL_EMBED_PROVIDER: {cost_note()}"
    )
    return EmbeddingProviderMisconfigured(msg, hint=hint)


def _padded_key(spec: ProviderSpec, variable: str) -> EmbeddingProviderMisconfigured:
    """The terminal error for a key with whitespace at an end, naming its variable and not its value."""
    msg = (
        f"the {spec.name} embedding provider's API key in {variable} begins or ends with "
        "whitespace, so no request is sent with it"
    )
    hint = (
        f"set {variable} to the key alone: a value read from a file often ends in a line "
        "break, which no request header can carry; or select another provider with "
        f"ATIF_SQL_EMBED_PROVIDER: {cost_note()}"
    )
    return EmbeddingProviderMisconfigured(msg, hint=hint)


def ensure_api_provider_ready(spec: ProviderSpec) -> None:
    """Raise unless ``spec``'s client is installed and its API key is usable; call nothing.

    Raises
    ------
    EmbeddingProviderNotInstalled
        The client's module is absent.
    EmbeddingProviderMisconfigured
        None of the row's key variables is set, or the key begins or ends
        with whitespace.
    """
    missing = missing_sdk_module(spec)
    if missing is not None:
        msg = f"the {spec.name} embedding provider needs {missing}, which is not installed"
        raise EmbeddingProviderNotInstalled(msg, hint=_install_hint(spec))
    _api_key(spec)


def _api_key(spec: ProviderSpec) -> str:
    """The API key from the first of ``spec``'s variables that is set.

    A key that begins or ends with whitespace is refused here, before a
    client is built. No vendor issues such a key, so the request would be
    rejected at best. At worst it never leaves: the HTTP stack refuses a
    header value that ends in a line break, every attempt fails the same
    way, and the error it raises quotes the header, key and all.

    Raises
    ------
    EmbeddingProviderMisconfigured
        No key variable is set, or the key begins or ends with whitespace.
    """
    variable = _key_variable(spec)
    if variable is None:
        raise _no_key(spec)
    value = os.environ.get(variable, "")
    if _is_padded(value):
        raise _padded_key(spec, variable)
    return value


def _environment_headers() -> dict[str, str]:
    """The headers ``OPENAI_CUSTOM_HEADERS`` names, read as the OpenAI SDK reads it: one ``Name: value`` a line."""
    named: dict[str, str] = {}
    for line in os.environ.get(_OPENAI_HEADERS_VARIABLE, "").split("\n"):
        name, colon, value = line.partition(":")
        if colon:
            named[name.strip()] = value.strip()
    return named


def _drop_environment_headers(client: Any) -> None:
    """Remove the headers an OpenAI client took from ``OPENAI_CUSTOM_HEADERS``, or refuse the client.

    The variable holds headers a person set for another tool, a gateway's
    token for one, and the SDK adds them to every request, where an
    ``Authorization`` among them replaces the key. The SDK has no argument
    that leaves them out, and reads the variable again in every copy of a
    client. It keeps them in one mapping, which this empties: the adapter
    states no default header of its own, and the key then goes out as the
    SDK's own ``Authorization``. The chat adapter in atif-models has a twin
    of this function (``_drop_environment_headers`` in its
    ``pydantic_ai_provider``); the two packages may not import each other.

    The mapping is a private attribute, and an SDK that renamed it would
    take the assignment and keep the headers. So the client's headers are
    read back: when every header the variable names is still there with the
    variable's value, the client is not used. A variable that names only
    headers the SDK sends with those same values anyway can't be told from
    that case, and is refused as well.

    Raises
    ------
    EmbeddingProviderMisconfigured
        The client still holds the variable's headers.
    """
    client._custom_headers = {}  # noqa: SLF001 — the SDK offers no public way to drop these
    if hasattr(client, "_ambient_authorizations"):
        # The client remembers an Authorization it read from the variable.
        client._ambient_authorizations = frozenset()  # noqa: SLF001 — as above
    named = _environment_headers()
    held = {str(name).lower(): value for name, value in client.default_headers.items()}
    if named and all(held.get(name.lower()) == value for name, value in named.items()):
        host = PROVIDERS["openai"].host
        msg = (
            f"the openai embedding provider can't keep the headers {_OPENAI_HEADERS_VARIABLE} "
            f"names ({', '.join(sorted(named))}) out of its request to {host}"
        )
        hint = (
            f"unset {_OPENAI_HEADERS_VARIABLE} for this command: its headers are for another "
            "tool, and the installed openai SDK gives the adapter no way to leave them out"
        )
        raise EmbeddingProviderMisconfigured(msg, hint=hint)


def _openai_model(
    model: str, key: str, http_client: httpx.AsyncClient | httpx2.AsyncClient | None
) -> EmbeddingModel:
    """OpenAI's embeddings endpoint, with the SDK's two retries turned off."""
    from pydantic_ai.embeddings.openai import OpenAIEmbeddingModel
    from pydantic_ai.providers.openai import OpenAIProvider

    # The provider builds the client over pydantic-ai's own HTTP client; the
    # copy shares that client and makes one attempt. Making a copy reads
    # `OPENAI_CUSTOM_HEADERS` again, so the headers are dropped from the copy:
    # the embedding model sends through it and makes no further one.
    provider = OpenAIProvider(base_url=ENDPOINTS["openai"], api_key=key, http_client=http_client)
    client = provider.client.with_options(max_retries=0)
    _drop_environment_headers(client)
    return OpenAIEmbeddingModel(model, provider=OpenAIProvider(openai_client=client))


def _google_model(
    model: str, key: str, http_client: httpx.AsyncClient | httpx2.AsyncClient | None
) -> EmbeddingModel:
    """The Gemini API's embeddings endpoint, held to one attempt a request."""
    from google.genai.types import HttpRetryOptions
    from pydantic_ai.embeddings.google import GoogleEmbeddingModel
    from pydantic_ai.providers.google import GoogleProvider

    # With no retry options the client makes one attempt but still repeats a
    # dropped connection once on its aiohttp transport; one attempt, stated,
    # turns that off as well.
    provider = GoogleProvider(
        api_key=key,
        base_url=ENDPOINTS["google"],
        http_client=http_client,
        retry_options=HttpRetryOptions(attempts=1),
    )
    return GoogleEmbeddingModel(model, provider=provider)


def _cohere_model(
    model: str, key: str, http_client: httpx.AsyncClient | httpx2.AsyncClient | None
) -> EmbeddingModel:
    """Cohere's own embed endpoint, with the SDK's two retries turned off."""
    import httpx
    from cohere import AsyncClientV2
    from pydantic_ai.embeddings.cohere import CohereEmbeddingModel
    from pydantic_ai.providers.cohere import CohereProvider

    if http_client is not None and not isinstance(http_client, httpx.AsyncClient):
        msg = "the Cohere SDK sends its requests through an httpx.AsyncClient, not httpx2's"
        raise TypeError(msg)
    # pydantic-ai passes the Cohere SDK no retry option per request, so the
    # client itself is built to make one attempt.
    client = AsyncClientV2(
        api_key=key,
        base_url=ENDPOINTS["cohere-api"],
        max_retries=0,
        timeout=REQUEST_TIMEOUT_SECONDS,
        httpx_client=http_client,
    )
    return CohereEmbeddingModel(model, provider=CohereProvider(cohere_client=client))


#: The pydantic-ai model class behind each ``api`` provider, by the row's name.
_MODEL_BUILDERS: dict[
    str, Callable[[str, str, httpx.AsyncClient | httpx2.AsyncClient | None], EmbeddingModel]
] = {
    "openai": _openai_model,
    "google": _google_model,
    "cohere-api": _cohere_model,
}


def build_embedding_model(
    settings: EmbedSettings,
    *,
    http_client: httpx.AsyncClient | httpx2.AsyncClient | None = None,
) -> EmbeddingModel:
    """The pydantic-ai embedding model for the selected ``api`` provider.

    Builds the vendor's client with the key from the environment and the
    vendor's own endpoint (:data:`ENDPOINTS`), and makes no request.
    ``http_client`` replaces the HTTP client the vendor's SDK would
    build; tests pass one over a mock transport to read the request off the
    wire. The OpenAI and Gemini clients take an ``httpx2`` client, Cohere's
    takes an ``httpx`` one.

    Raises
    ------
    EmbeddingProviderNotInstalled
        The provider's client library is not installed.
    EmbeddingProviderMisconfigured
        No API key is set, the key begins or ends with whitespace, the
        provider has no model class here, or the OpenAI client can't be kept
        from sending the headers ``OPENAI_CUSTOM_HEADERS`` names.
    TypeError
        ``http_client`` is not of the library the provider's SDK sends through.
    """
    spec = settings.provider_spec
    builder = _MODEL_BUILDERS.get(spec.name)
    if builder is None:
        msg = f"the {spec.name} embedding provider is not reached through a vendor API"
        raise EmbeddingProviderMisconfigured(msg)
    key = _api_key(spec)
    try:
        return builder(settings.embed_model, key, http_client)
    except ImportError as exc:
        msg = f"the {spec.name} embedding provider's client can't be imported: {exc}"
        raise EmbeddingProviderNotInstalled(msg, hint=_install_hint(spec)) from exc


def plan_requests(
    lengths: Sequence[int], *, max_texts: int, max_chars: int | None
) -> list[tuple[int, int]]:
    """Cut texts of ``lengths`` characters into consecutive ``[start, stop)`` requests.

    A request closes at ``max_texts`` texts, or when the next text would take
    it past ``max_chars`` characters. A text over ``max_chars`` on its own
    still gets a request of one.
    """
    requests: list[tuple[int, int]] = []
    start = 0
    chars = 0
    for position, length in enumerate(lengths):
        if position > start and (
            position - start >= max_texts or (max_chars is not None and chars + length > max_chars)
        ):
            requests.append((start, position))
            start = position
            chars = 0
        chars += length
    if start < len(lengths):
        requests.append((start, len(lengths)))
    return requests


def _is_transient(exc: BaseException) -> bool:
    """True for a failure that waiting may fix: a rate limit, a 5xx, a dropped connection, a timeout."""
    from pydantic_ai.capabilities import TRANSIENT_MODEL_ERRORS

    return isinstance(exc, (TimeoutError, *TRANSIENT_MODEL_ERRORS))


def _holds_a_key(text: str) -> bool:
    """True when ``text`` holds the value of a key variable of any provider in the table."""
    for spec in PROVIDERS.values():
        for name in spec.key_variables:
            value = os.environ.get(name, "").strip()
            if len(value) >= _SHORTEST_KEY and value in text:
                return True
    return False


def _repeatable(exc: BaseException) -> str | None:
    """The text of ``exc`` when a log line or an error message may repeat it, else ``None``.

    Repeated: a provider's own answer (an error with an HTTP status, whose
    text is the status and the response body), pydantic-ai's account of a
    response it could not read or of how it was called, and this package's
    own errors. Not repeated: any other error. It was raised on this side
    of the wire, by an SDK or the HTTP stack under it, and such text can
    quote the request: a header the stack refuses is named in full, as
    ``Illegal header value b'Bearer <the key>'``. Nor is an answer that
    rejects the key, which can echo part of it, or any text that holds a key
    from the environment.
    """
    from pydantic_ai.exceptions import (
        ModelAuthenticationError,
        ModelHTTPError,
        UnexpectedModelBehavior,
        UserError,
    )

    if isinstance(exc, ModelAuthenticationError) or not isinstance(
        exc, (ModelHTTPError, UnexpectedModelBehavior, UserError, DomainError)
    ):
        return None
    text = str(exc)
    return None if _holds_a_key(text) else text


def _describe(exc: BaseException) -> str:
    """``exc`` for a log line or an error message: its class, then its text or its HTTP status.

    The text only where :func:`_repeatable` allows it. Without it, an error
    that came with an HTTP status keeps the status.
    """
    name = type(exc).__name__
    text = _repeatable(exc)
    if text is not None:
        return f"{name}: {text}"
    status = getattr(exc, "status_code", None)
    return f"{name}, HTTP {status}" if status else name


def _with_detail(message: str, exc: BaseException) -> str:
    """``message``, followed by the text of ``exc`` where :func:`_repeatable` allows it."""
    text = _repeatable(exc)
    return message if text is None else f"{message}: {text}"


def _encodable(text: str) -> str:
    """``text`` with every lone surrogate replaced by U+FFFD, so it encodes as UTF-8.

    A transcript can hold half of a surrogate pair: a harness that cuts a
    string in the middle of an emoji writes the escape of one half, and
    ``json.loads`` returns it as a lone surrogate. The OpenAI and Cohere
    SDKs refuse to encode such a string, before anything is sent, so its
    request would be narrowed to that text and its row never embedded. A
    whole pair written as two escapes becomes the character it spells. The
    chat adapter in atif-models has a twin of this function (``_encodable``
    in its ``pydantic_ai_provider``); the two packages may not import each
    other.
    """
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    return text


def _log_retry(state: RetryCallState) -> None:
    """Log a failed attempt before tenacity sleeps, through loguru."""
    exc = None if state.outcome is None else state.outcome.exception()
    if exc is None or state.next_action is None:
        return
    logger.warning(
        "Embedding request failed on attempt {} ({}); trying again in {:.3g} seconds",
        state.attempt_number,
        _describe(exc),
        state.next_action.sleep,
    )


def _fit(vector: Sequence[float], dim: int) -> list[float] | None:
    """``vector`` as floats at ``dim``, or ``None`` when it is not finite.

    A vector wider than ``dim`` is one the provider did not shorten itself:
    it is cut to ``dim`` and re-normalized, which is how a Matryoshka model's
    shorter widths are defined.

    Raises
    ------
    EmbeddingResponseInvalid
        The vector is narrower than ``dim``.
    """
    values = [float(x) for x in vector]
    if len(values) < dim:
        msg = f"the provider returned a vector {len(values)} wide for a store {dim} wide"
        raise EmbeddingResponseInvalid(msg)
    if len(values) > dim:
        values = values[:dim]
        norm = math.sqrt(sum(x * x for x in values))
        if not (math.isfinite(norm) and norm > 0):
            return None
        values = [x / norm for x in values]
    return values if all(map(math.isfinite, values)) else None


class _VectorCountError(EmbeddingResponseInvalid):
    """A response held another number of vectors than texts were sent.

    Apart from its base class because the adapter answers it differently: the
    texts of such a response are each sent again alone, so the text whose
    vector the provider left out is the only one without a vector.
    """


class PydanticAiEmbedder:
    """``EmbeddingProvider`` over a vendor's own embedding API, through pydantic-ai.

    Constructing it reads no credential and opens no connection, so a dry run
    and a run with nothing pending cost nothing. The vendor's client is built
    on the first call. ``model_factory`` replaces
    :func:`build_embedding_model` (tests pass a fake model).
    """

    provider = "pydantic-ai"

    def __init__(
        self,
        settings: EmbedSettings,
        *,
        model_factory: Callable[[EmbedSettings], EmbeddingModel] | None = None,
    ) -> None:
        self._settings = settings
        self._spec = PROVIDERS[settings.embed_provider]
        self._factory = model_factory or build_embedding_model
        #: The pydantic-ai embedder with the event loop its HTTP client was
        #: built in (``None`` for the synchronous query path). A client is
        #: bound to its loop, so another loop gets another embedder.
        self._bound: tuple[asyncio.AbstractEventLoop | None, Embedder] | None = None
        #: True once the provider has answered any request of this embedder.
        self._answered = False
        #: Positions, in the texts of the last ``embed_documents`` call, of
        #: the texts sent shortened after the provider refused them as too long.
        self._shortened: set[int] = set()
        #: Single texts the provider has refused, and the last such refusal.
        self._refusals = 0
        self._last_refusal: Exception | None = None
        #: True once a request of the current ``embed_documents`` call has
        #: failed for good on a transient error or on an exhausted quota, or
        #: was held back after too many short answers: the provider never
        #: judged that request, so the call can't show that it refuses
        #: everything.
        self._unjudged = False
        #: Answers in a row, in the current ``embed_documents`` call, that
        #: held another number of vectors than texts.
        self._short_run = 0
        #: Texts in a row, in the current call, that failed alone on an error
        #: that is not the provider's answer, and whether that count has
        #: passed :data:`_UNSENT_TEXTS_IN_A_ROW`.
        self._unsent_run = 0
        self._narrowing_stopped = False
        #: Set once no further request can succeed: the key or the model was
        #: rejected, the account is out of quota, or the provider's answers
        #: keep coming back short. A request not yet sent raises it instead
        #: of calling the provider, and so does the next call.
        self._halt: DomainError | None = None

    @property
    def model_id(self) -> str:
        """The stamp on every row this embedder writes: the provider, then its model."""
        return self._settings.active_model_id

    @property
    def dimension(self) -> int:
        """The width every vector is asked for and returned at."""
        return self._settings.embedding_dim

    def shortened_slots(self) -> frozenset[int]:
        """Positions, in the texts of the last ``embed_documents`` call, of the shortened texts.

        A text under the character cap can still be over the model's token
        limit. The provider then refuses it as too long and the adapter sends
        its first half, up to :data:`SHRINK_STEPS` times. The vector of such
        a text can't match content past the cut, so the caller stores its
        row with ``truncated`` set
        (:class:`~atif_embed.domain.ports.ReportsShortenedTexts`).
        """
        return frozenset(self._shortened)

    def _begin_call(self) -> None:
        """Forget what the last ``embed_documents`` call recorded about its own requests."""
        self._shortened = set()
        self._unjudged = False
        self._short_run = 0
        self._unsent_run = 0
        self._narrowing_stopped = False

    def _may_send(self) -> bool:
        """Whether another request may go out: ``False`` once the run has stopped for now.

        Raises
        ------
        DomainError
            The run ended on a terminal error (the key or the model was
            rejected), which is raised again.
        """
        if self._halt is None:
            return True
        if self._halt.terminal:
            raise self._halt
        return False

    def _embedder(self, loop: asyncio.AbstractEventLoop | None) -> Embedder:
        """The pydantic-ai embedder for ``loop``, built on first use."""
        if self._bound is None or self._bound[0] is not loop:
            from pydantic_ai import Embedder
            from pydantic_ai.exceptions import UserError

            try:
                model = self._factory(self._settings)
            except UserError as exc:
                raise self._misconfigured(exc) from exc
            # `truncate` asks a provider that can cut an over-long text itself
            # to do so (Cohere sends `truncate: END`); OpenAI and Gemini have
            # no such request field and ignore it. `instrument=False` keeps
            # the texts out of any tracing a host process switched on.
            embedder = Embedder(
                model,
                settings={"dimensions": self.dimension, "truncate": True},
                instrument=False,
            )
            self._bound = (loop, embedder)
        return self._bound[1]

    def _vectors(self, result: EmbeddingResult, expected: int) -> list[list[float] | None]:
        """The response's vectors, one per text sent, each at :attr:`dimension`.

        Raises
        ------
        EmbeddingResponseInvalid
            The response holds another number of vectors than texts, or a
            vector narrower than :attr:`dimension`.
        """
        if len(result.embeddings) != expected:
            msg = (
                f"the {self._spec.name} provider returned {len(result.embeddings)} vectors "
                f"for {expected} texts"
            )
            raise _VectorCountError(msg)
        self._answered = True
        return [_fit(vector, self.dimension) for vector in result.embeddings]

    async def _attempt(
        self, embedder: Embedder, texts: list[str], input_type: EmbedInputType
    ) -> EmbeddingResult:
        """One attempt at one request, under the per-attempt deadline."""
        async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
            return await embedder.embed(texts, input_type=input_type)

    async def _request(self, embedder: Embedder, texts: list[str]) -> list[list[float] | None]:
        """One document request, retried while it fails transiently.

        Errors are raised as pydantic-ai raised them: the retry predicate
        reads their class, so wrapping them here would make a rate limit look
        final.
        """
        retrying = AsyncRetrying(
            stop=stop_after_attempt(MAX_ATTEMPTS),
            wait=RETRY_WAIT,
            retry=retry_if_exception(_is_transient),
            before_sleep=_log_retry,
            reraise=True,
        )
        result = await retrying(self._attempt, embedder, texts, "document")
        vectors = self._vectors(result, len(texts))
        # An answer with one vector a text ends both counts of what went
        # wrong in a row: the provider is answering, and the SDK is sending.
        self._short_run = 0
        self._unsent_run = 0
        return vectors

    def _misconfigured(self, exc: Exception) -> EmbeddingProviderMisconfigured:
        """The terminal error for a request no retry can fix, with what to check."""
        from pydantic_ai.exceptions import ModelAuthenticationError, ModelNotFoundError

        spec = self._spec
        model = self._settings.embed_model
        keys = " or ".join(spec.key_variables)
        if isinstance(exc, ModelAuthenticationError):
            # The vendor's own message can echo part of the key, so only the status is kept.
            status = getattr(exc, "status_code", None)
            msg = (
                f"{spec.host} rejected the API key of the {spec.name} embedding provider"
                f"{f' (HTTP {status})' if status else ''}"
            )
            hint = f"check the key in {keys}, and that it may call {model}"
        elif isinstance(exc, ModelNotFoundError):
            msg = _with_detail(f"{spec.host} has no embedding model {model!r}", exc)
            hint = (
                "set ATIF_SQL_EMBED_MODEL_ID to a model the provider serves, or leave it unset "
                f"for {spec.default_model}"
            )
        else:
            msg = (
                f"{spec.host} refused the {spec.name} embedding provider's request "
                f"for {model}: {_describe(exc)}"
            )
            hint = (
                f"check {keys}, ATIF_SQL_EMBED_MODEL_ID and ATIF_SQL_OUTPUT_DIMENSION against "
                "what the provider accepts"
            )
        return EmbeddingProviderMisconfigured(msg, hint=hint)

    def _failed(self, exc: Exception, texts: int) -> list[list[float] | None]:
        """``None`` slots for a request that failed for good, logged.

        Quota exhaustion is remembered for the calls that follow, and a
        transient failure or an exhausted quota for the rest of this one.
        """
        from pydantic_ai.exceptions import ModelQuotaExceededError

        logger.error(
            "A request of {} texts failed for good ({}); keeping the requests that "
            "succeeded — the next run re-picks these rows",
            texts,
            _describe(exc),
        )
        if _is_transient(exc) or isinstance(exc, ModelQuotaExceededError):
            self._unjudged = True
        if isinstance(exc, ModelQuotaExceededError):
            msg = _with_detail(
                f"the account behind the {self._spec.name} embedding provider is out of "
                f"quota on {self._spec.host}",
                exc,
            )
            hint = (
                "the rows embedded so far are stored; run again once the quota resets or the "
                "account is topped up"
            )
            self._halt = EmbeddingProviderUnavailable(msg, hint=hint)
        return [None] * texts

    def _refused(self, exc: Exception) -> list[list[float] | None]:
        """The ``None`` slot of one text the provider refused on its own, counted and logged."""
        self._refusals += 1
        self._last_refusal = exc
        logger.error(
            "The {} provider refused one text ({}); that row stays unembedded",
            self._spec.name,
            _describe(exc),
        )
        return [None]

    def _count_short_answer(self) -> None:
        """Count one more answer in a row with another number of vectors than texts.

        Past :data:`_SHORT_ANSWERS_IN_A_ROW` the run stops as it does on an
        exhausted quota: no request not yet sent goes out, the call returns
        the vectors it has, and the next call raises. With nothing embedded
        the call itself raises.
        """
        self._short_run += 1
        if self._short_run <= _SHORT_ANSWERS_IN_A_ROW or self._halt is not None:
            return
        msg = (
            f"the {self._spec.name} provider answered {self._short_run} requests in a row "
            "with another number of vectors than texts; it is sent nothing more in this run"
        )
        hint = (
            "the rows embedded so far are stored; an answered request is billed, and vectors "
            "that can't be matched to their texts are not stored. Run again later, or select "
            "another provider with ATIF_SQL_EMBED_PROVIDER"
        )
        logger.error("{}", msg)
        self._unjudged = True
        self._halt = EmbeddingProviderUnavailable(msg, hint=hint)

    def _count_unsent_text(self) -> None:
        """Count one more text in a row that failed alone on an error that is not the provider's answer.

        Past :data:`_UNSENT_TEXTS_IN_A_ROW`, a request of this call that
        fails that way is no longer narrowed.
        """
        self._unsent_run += 1
        if self._unsent_run <= _UNSENT_TEXTS_IN_A_ROW or self._narrowing_stopped:
            return
        self._narrowing_stopped = True
        logger.error(
            "{} texts in a row failed alone on an error that is not the {} provider's answer; "
            "a request that fails that way is not narrowed for the rest of this call",
            self._unsent_run,
            self._spec.name,
        )

    def _suspected(self) -> bool:
        """True while the refusals so far may be about the configuration.

        That is :data:`_REFUSALS_BEFORE_GIVING_UP` texts refused alone and no
        request ever answered. While it holds, a refused request of several
        texts is not narrowed: under a width or a model the provider won't
        take, narrowing every request down to single texts is hundreds of
        requests that all end the same way. Requests are still sent whole,
        so one that is answered ends the suspicion. :meth:`embed_documents`
        decides at the end of the call, when every request's outcome is
        known, whether the suspicion ends the run.
        """
        return not self._answered and self._refusals >= _REFUSALS_BEFORE_GIVING_UP

    async def _embed_group(
        self, embedder: Embedder, texts: list[str], *, start: int, halvings: int = SHRINK_STEPS
    ) -> list[list[float] | None]:
        """Embed ``texts`` as one request; one slot per text, ``None`` where it failed for good.

        ``start`` is the position of ``texts[0]`` among the texts of the
        ``embed_documents`` call, which is how a shortened text is reported
        by its slot.

        Raises
        ------
        EmbeddingProviderMisconfigured
            The key or the model was rejected.
        MemoryError, RecursionError
            Raised by the request; they are about the process, not about a text.
        """
        from pydantic_ai.exceptions import (
            ModelAPIError,
            ModelAuthenticationError,
            ModelNotFoundError,
            ModelRequestRejectedError,
            UnexpectedModelBehavior,
            UserError,
        )

        try:
            return await self._request(embedder, texts)
        except _VectorCountError as exc:
            problem: Exception = exc
        except _PROCESS_ERRORS:
            raise
        except (ModelAuthenticationError, ModelNotFoundError, UserError) as exc:
            raise self._misconfigured(exc) from exc
        except ModelRequestRejectedError as exc:
            problem = exc
        except (
            ModelAPIError,
            UnexpectedModelBehavior,
            EmbeddingResponseInvalid,
            TimeoutError,
        ) as exc:
            return self._failed(exc, len(texts))
        except Exception as exc:  # noqa: BLE001 — an SDK can raise anything for a text it can't send
            problem = exc
        if isinstance(problem, _VectorCountError):
            self._count_short_answer()
            return await self._embed_miscounted(embedder, texts, problem, start)
        return await self._embed_narrowed(embedder, texts, problem, start, halvings)

    async def _embed_miscounted(
        self, embedder: Embedder, texts: list[str], problem: _VectorCountError, start: int
    ) -> list[list[float] | None]:
        """Embed ``texts`` after the provider answered them with another number of vectors.

        The vectors of such an answer can't be matched to texts, so none is
        kept. Each text is sent once more, alone: a text whose own answer
        holds one vector keeps it, and one that still has none is ``None``.

        A provider bills the texts of every request it answers. For a
        request of N texts that is N for the miscounted answer and at most
        one more for each text sent alone: 2N billed texts at worst, over
        N + 1 answered requests. A text alone that is answered with no
        vector, or with several, is not sent again. Narrowing by halves, as
        a refusal is narrowed, would bill N * (log2(N) + 1) texts when every
        answer is short (448 for 64) and about 3N when one vector is missing.

        A text is sent alone only while the run may still send: once it has
        stopped (too many short answers in a row, or an exhausted quota),
        the texts not yet sent alone keep their ``None`` slots, so less than
        2N is billed.
        """
        if len(texts) == 1 or not self._may_send():
            return self._failed(problem, len(texts))
        logger.warning("{}; sending each of the {} texts once more, alone", problem, len(texts))
        vectors: list[list[float] | None] = []
        for offset, text in enumerate(texts):
            if not self._may_send():
                vectors.extend([None] * (len(texts) - offset))
                break
            vectors.extend(await self._embed_group(embedder, [text], start=start + offset))
        return vectors

    async def _embed_narrowed(
        self,
        embedder: Embedder,
        texts: list[str],
        problem: Exception,
        start: int,
        halvings: int,
    ) -> list[list[float] | None]:
        """Embed ``texts`` after their one request was refused, or raised an error of no known class.

        Several texts are sent again as two halves, so the text at fault ends
        up alone and the others keep their vectors. A refused request embeds
        nothing, so narrowing it by halves costs requests and no embedded
        text. An error that is not pydantic-ai's is taken the same way, as
        raised for one text before anything was sent (an SDK that can't
        serialize it). Were one raised after the provider answered, every
        level of the narrowing would be billed: N * (log2(N) + 1) texts for a
        request of N at worst. Such an error is narrowed only until
        :data:`_UNSENT_TEXTS_IN_A_ROW` texts in a row have failed alone on
        one in this call; from there a request that raises one keeps
        ``None`` in every slot.

        A text alone that is too long is halved and sent again, ``halvings``
        times at most, and its slot is recorded as shortened. Any other text
        alone is left as ``None``: counted as a refusal when the provider
        refused it, and logged either way.
        """
        from pydantic_ai.exceptions import (
            ModelContextWindowExceededError,
            ModelRequestRejectedError,
        )

        refused = isinstance(problem, ModelRequestRejectedError)
        if len(texts) > 1 and refused and self._suspected():
            logger.error(
                "The {} provider refused a request of {} texts ({}), as it has refused "
                "every text so far; not narrowing it",
                self._spec.name,
                len(texts),
                _describe(problem),
            )
            return [None] * len(texts)
        if len(texts) > 1 and not refused and self._narrowing_stopped:
            return self._failed(problem, len(texts))
        if len(texts) > 1:
            logger.warning(
                "{} ({}); sending it as two halves",
                f"The {self._spec.name} provider refused a request of {len(texts)} texts"
                if refused
                else f"A request of {len(texts)} texts to the {self._spec.name} provider failed",
                _describe(problem),
            )
            middle = len(texts) // 2
            return [
                *await self._embed_group(embedder, texts[:middle], start=start, halvings=halvings),
                *await self._embed_group(
                    embedder, texts[middle:], start=start + middle, halvings=halvings
                ),
            ]
        text = texts[0]
        too_long = isinstance(problem, ModelContextWindowExceededError)
        if too_long and halvings and len(text) > 1:
            logger.warning(
                "The {} provider refused a text of {} characters as too long; embedding "
                "its first {} (content past that will not match a search)",
                self._spec.name,
                len(text),
                len(text) // 2,
            )
            self._shortened.add(start)
            return await self._embed_group(
                embedder, [text[: len(text) // 2]], start=start, halvings=halvings - 1
            )
        if not refused:
            self._count_unsent_text()
        return self._failed(problem, 1) if too_long or not refused else self._refused(problem)

    async def _embed_batch(
        self, embedder: Embedder, texts: list[str], start: int, sem: asyncio.Semaphore
    ) -> list[list[float] | None] | None:
        """One planned request under the concurrency limit; ``None`` when it was not sent.

        A request whose turn comes after the run stopped for now (the
        account ran out of quota, or too many answers in a row were short)
        is not sent. One whose turn comes after the key or the model was
        rejected raises that error again.
        """
        async with sem:
            if not self._may_send():
                return None
            try:
                return await self._embed_group(embedder, texts, start=start)
            except EmbeddingProviderMisconfigured as exc:
                self._halt = exc
                raise

    async def embed_documents(self, texts: list[str]) -> list[list[float] | None]:
        """Embed corpus documents in parallel; one slot per input text, in order.

        A slot is ``None`` when its request failed for good, when the
        provider refused that one text, or when its vector came back
        non-finite. The caller writes the rows it got and lets the next run's
        staleness anti-join re-pick the ``None`` slots. A text over the
        provider's character cap is cut before the call, and the count is
        logged. A lone surrogate in a text is sent as U+FFFD. A text the
        provider refuses as too long is sent again shortened, and
        :meth:`shortened_slots` then names its slot.

        Raises
        ------
        EmbeddingProviderMisconfigured
            The key or the model was rejected; or the call ended with three
            or more texts refused alone, nothing ever answered, and no
            request failed transiently or for want of quota. No sibling
            request can succeed under that, so the run ends instead of
            filling its slots with ``None``. Fewer refusals, or refusals
            beside a request the provider never judged, are ``None`` slots.
        EmbeddingProviderUnavailable
            The account ran out of quota, or more than
            :data:`_SHORT_ANSWERS_IN_A_ROW` answers in a row held another
            number of vectors than texts: in an earlier call, or in this one
            before any vector came back. A call that has vectors returns
            them, and the next call raises.
        EmbeddingProviderNotInstalled
            The provider's client library is not installed.
        MemoryError, RecursionError
            Raised by a request; neither is turned into ``None`` slots.
        """
        self._begin_call()
        if not texts:
            return []
        if self._halt is not None:
            raise self._halt

        spec = self._spec
        settings = self._settings
        clips = [clip_text(text, spec.max_chars) for text in texts]
        clipped = [_encodable(sent) for sent, _ in clips]
        cut = sum(1 for _, was_truncated in clips if was_truncated)
        if cut:
            logger.warning(
                "{} of {} texts are over the {} provider's cap of {} characters and were "
                "embedded up to it (content past the cap will not match a search)",
                cut,
                len(texts),
                spec.name,
                spec.max_chars,
            )
        requests = plan_requests(
            [len(text) for text in clipped],
            max_texts=settings.active_batch_size,
            max_chars=spec.max_request_chars,
        )
        embedder = self._embedder(asyncio.get_running_loop())
        sem = asyncio.Semaphore(settings.active_concurrency)

        logger.info(
            "Embedding {} texts in {} requests (batch_size={}, concurrency={}, model={})",
            len(texts),
            len(requests),
            settings.active_batch_size,
            settings.active_concurrency,
            self.model_id,
        )
        t0 = time.monotonic()
        outcomes = await asyncio.gather(
            *(
                self._embed_batch(embedder, clipped[start:stop], start, sem)
                for start, stop in requests
            ),
            return_exceptions=True,
        )
        elapsed = time.monotonic() - t0

        vectors: list[list[float] | None] = [None] * len(texts)
        for (start, stop), outcome in zip(requests, outcomes, strict=True):
            if isinstance(outcome, _PROCESS_ERRORS) or (
                isinstance(outcome, DomainError) and outcome.terminal
            ):
                raise outcome
            if outcome is None:
                continue
            if isinstance(outcome, BaseException):
                logger.error(
                    "Request at offset {} ({} texts) failed ({}); keeping the requests "
                    "that succeeded — the next run re-picks these rows",
                    start,
                    stop - start,
                    _describe(outcome),
                )
                continue
            vectors[start:stop] = outcome

        embedded = sum(1 for vector in vectors if vector is not None)
        logger.info(
            "Embedded {} of {} texts across {} requests in {:.2f}s ({:.1f} vec/s)",
            embedded,
            len(texts),
            len(requests),
            elapsed,
            embedded / elapsed if elapsed > 0 else 0.0,
        )
        refusal = self._last_refusal
        if refusal is not None and self._suspected():
            if not self._unjudged:
                self._halt = self._misconfigured(refusal)
                raise self._halt from refusal
            # The provider refused texts and answered nothing, but it never
            # judged the requests that failed transiently, so nothing shows
            # it refuses everything. The count starts again: carried into the
            # next call, it would stop that call's refused requests from
            # being narrowed before anything there was tried.
            logger.warning(
                "The {} provider refused {} texts and answered none, beside requests that "
                "failed transiently; taking the refusals to be about those texts",
                self._spec.name,
                self._refusals,
            )
            self._refusals = 0
        if self._halt is not None and embedded == 0:
            raise self._halt
        return vectors

    def embed_query(self, text: str) -> list[float]:
        """Embed one query string for nearest-neighbor search, at :attr:`dimension`.

        Synchronous, through pydantic-ai's ``embed_query_sync``, so it is
        called from outside an event loop. A query has no sibling to protect,
        so every failure raises, as an error of this package's taxonomy. A
        lone surrogate in the query is sent as U+FFFD.

        Raises
        ------
        EmbeddingProviderMisconfigured
            The key, the model or the request was rejected.
        EmbeddingProviderUnavailable
            The provider could not be reached within the retry budget, the
            account is out of quota, the query is longer than the model
            reads, or the client raised an error of no pydantic-ai class.
        EmbeddingResponseInvalid
            The response held no usable vector.
        EmbeddingProviderNotInstalled
            The provider's client library is not installed.
        MemoryError, RecursionError
            Raised by the request; they are about the process, not the query.
        """
        from pydantic_ai.exceptions import (
            ModelAPIError,
            ModelContextWindowExceededError,
            ModelRequestRejectedError,
            UnexpectedModelBehavior,
            UserError,
        )

        spec = self._spec
        sent, was_truncated = clip_text(text, spec.max_chars)
        if was_truncated:
            logger.warning(
                "Clipping query for embedding: {} chars -> {}", len(text), spec.max_chars
            )
        sent = _encodable(sent)
        embedder = self._embedder(None)
        retrying = Retrying(
            stop=stop_after_attempt(MAX_ATTEMPTS),
            wait=RETRY_WAIT,
            retry=retry_if_exception(_is_transient),
            before_sleep=_log_retry,
            reraise=True,
        )
        try:
            result = retrying(embedder.embed_query_sync, sent)
        except ModelContextWindowExceededError as exc:
            msg = _with_detail(f"the query is longer than {self._settings.embed_model} reads", exc)
            raise EmbeddingProviderUnavailable(msg) from exc
        except (ModelRequestRejectedError, UserError) as exc:
            raise self._misconfigured(exc) from exc
        except UnexpectedModelBehavior as exc:
            msg = _with_detail(
                f"{spec.host} answered the query in a shape the adapter can't read", exc
            )
            raise EmbeddingResponseInvalid(msg) from exc
        except ModelAPIError as exc:
            msg = f"{spec.host} failed on the query: {_describe(exc)}"
            raise EmbeddingProviderUnavailable(msg) from exc
        except _PROCESS_ERRORS:
            raise
        except Exception as exc:
            # An SDK can raise anything for a query it can't send. Its text
            # can quote the query or a header, so only its class is named.
            msg = (
                f"the {spec.name} embedding provider's client could not send the query, or "
                f"read the answer to it: {type(exc).__name__}"
            )
            raise EmbeddingProviderUnavailable(msg) from exc
        vector = self._vectors(result, 1)[0]
        if vector is None:
            msg = f"the {spec.name} provider returned a non-finite query vector"
            raise EmbeddingResponseInvalid(msg)
        return vector


__all__ = [
    "ENDPOINTS",
    "MAX_ATTEMPTS",
    "REQUEST_TIMEOUT_SECONDS",
    "SDK_MODULES",
    "SHRINK_STEPS",
    "PydanticAiEmbedder",
    "build_embedding_model",
    "ensure_api_provider_ready",
    "missing_key_variables",
    "missing_sdk_module",
    "plan_requests",
]

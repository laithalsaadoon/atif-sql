# SPDX-License-Identifier: Apache-2.0

"""The structured-output adapter for every model host, over pydantic-ai.

Implements :class:`atif_models.domain.ports.LlmStructuredProvider` with one
``pydantic_ai.direct.model_request`` per call: a single request with no agent
loop, whose raw response comes back to this module to classify, parse and
validate.

Routes. A :class:`~atif_models.domain.registry.ModelSpec` names a host and a
family, and the pair picks the pydantic-ai model class and the client under
it:

==========  =========  ========================  ====================================
host        family     model class               client
==========  =========  ========================  ====================================
openai      openai     ``OpenAIResponsesModel``  ``AsyncOpenAI``
anthropic   anthropic  ``AnthropicModel``        ``AsyncAnthropic``
google      google     ``GoogleModel``           the Gemini Developer API client
bedrock     openai     ``OpenAIResponsesModel``  ``AsyncOpenAI`` over its Bedrock
                                                 runtime provider
bedrock     anthropic  ``AnthropicModel``        the SDK's Bedrock Messages client,
                                                 signed for ``bedrock-runtime``
==========  =========  ========================  ====================================

Both Bedrock routes speak the vendor's own protocol on its own route of
``bedrock-runtime``: the OpenAI Responses API under ``/openai/v1``, and the
Anthropic Messages API under ``/anthropic`` (``/anthropic/v1/messages``,
with the model id in the body and the ``anthropic-version`` header). Neither
uses ``InvokeModel``, Converse or the ``bedrock-mantle`` endpoint. A request
carries a Bedrock API key as a bearer token when ``AWS_BEARER_TOKEN_BEDROCK``
holds one, and is otherwise signed with SigV4 for the service ``bedrock``
(:func:`_bedrock_messages_client` has why the Claude route signs for
itself). The Responses API is authorized by ``bedrock:InvokeModel``, on the
inference profile, its foundation models and the account's default Bedrock
project (``arn:aws:bedrock:<region>:<account>:project/default``). A policy
with ``Resource: "*"`` covers it; a policy scoped to model ARNs has to name
the project (docs.aws.amazon.com/bedrock/latest/userguide/inference.html,
read 2026-12-14). The user guide's page on the Messages API
(.../inference-messages-api.html, read 2026-12-22) names no action for the
``/anthropic`` route.

Endpoints. A call goes to the host the spec names. Each vendor's client is
built with that vendor's own endpoint passed in, so a base-URL variable an
SDK would read (``OPENAI_BASE_URL``, ``ANTHROPIC_BASE_URL``,
``ANTHROPIC_BEDROCK_MANTLE_BASE_URL``, ``AWS_BEDROCK_BASE_URL``,
``GOOGLE_GEMINI_BASE_URL``), set for another tool, does not move a call or
the key that rides on it, and the headers ``ANTHROPIC_CUSTOM_HEADERS`` and
``OPENAI_CUSTOM_HEADERS`` name are not sent. The bedrock host is different in
one way: its endpoint is the one the AWS SDK resolves for ``bedrock-runtime``
(:func:`bedrock_runtime_endpoint`), so a person's own AWS configuration, a VPC
interface endpoint or a FIPS endpoint, is honored as boto3 honors it, and so
is ``AWS_CA_BUNDLE``. A trailing slash on that endpoint is dropped, and a
route's path (``/openai/v1`` for GPT, ``/anthropic`` for Claude) is added
only where the endpoint does not end in it already.

Request. Every host gets its native structured output with the schema in
strict mode (``output_mode='native'``), the spec's output cap, and the spec's
reasoning effort sent alone: ``output_config.effort`` for Claude with no
``thinking`` block, ``reasoning.effort`` for GPT with no stored response and
no encrypted reasoning, and a thinking level for Gemini with no thought
summaries. No ``temperature``, ``top_p`` or assistant prefill is sent; the
Claude 5.5 and 5.6 models take no prefill and no sampling value but a default.

Response. Usage is recorded first, because a refused or truncated call still
billed tokens. Then the finish reason gates: a content filter is a
:class:`~atif_models.domain.ports.RefusalError`, and a length stop is retried
once, inside the same limiter slot, at the next lower effort that changes the
request the host receives. Then the text parts are joined (a thinking part is
skipped), parsed as JSON, folded onto the schema's enum spellings, and
validated by pydantic, which is the second gate behind the host's own schema
enforcement.

Retries have one owner, the tenacity policy on
:meth:`PydanticAiStructuredProvider._request`: ten attempts, exponential 2 to
60 seconds, over ``pydantic_ai.capabilities.TRANSIENT_MODEL_ERRORS`` (rate
limit, unavailable or overloaded, server error, connection or timeout, empty
response) and, on the bedrock host, :data:`BEDROCK_RETRY_CODES` and a
connection, timeout or throttling error from the AWS SDK while it refreshes
credentials. Every SDK's own retries are off, so attempts do not multiply.

Errors. Two kinds of failure end the run
(:class:`~atif_models.domain.ports.ProviderMisconfigured`). One is a client
that cannot be built: a missing key, a key with whitespace at an end, a
Region that is not a Region code, an endpoint an SDK refuses, a missing SDK.
Building a client reads settings and never the unit, so every unit would
fail alike. The other is a failed request whose cause has a name that is
about the account or the configuration: a refused credential or permission,
AWS credentials that do not resolve, a model the host does not have, a
feature the model lacks, a used-up quota. Every other failure belongs to the
one request that drew it
(:class:`~atif_models.domain.ports.ProviderUnavailable`): the caller queues
that unit with its attempt counted, so the queue's attempt cap retires a unit
that can never succeed, and the run carries on. A rejection the host gives no
category is the subclass :class:`~atif_models.domain.ports.RequestRejected`,
which the caller counts: one is a unit's own, and several from a host that
has answered nothing are the account's.

Nothing here logs prompt or response text.
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import json
import math
import os
import re
import ssl
from typing import TYPE_CHECKING, Any, Literal, cast, override

import anyio
from loguru import logger
from pydantic import ValidationError
from pydantic_ai import ModelRequest, TextPart
from pydantic_ai.capabilities import TRANSIENT_MODEL_ERRORS
from pydantic_ai.direct import model_request
from pydantic_ai.exceptions import (
    ModelAPIError,
    ModelAuthenticationError,
    ModelContextWindowExceededError,
    ModelHTTPError,
    ModelNotFoundError,
    ModelQuotaExceededError,
    ModelRequestRejectedError,
    UserError,
)
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.output import OutputObjectDefinition
from tenacity import retry, stop_after_attempt, wait_exponential

from atif_models.domain.ports import (
    CallUsage,
    DomainError,
    ProviderMisconfigured,
    ProviderUnavailable,
    RefusalError,
    RequestRejected,
    SchemaT,
    UsageAccumulator,
)
from atif_models.domain.registry import ModelSpec, ReasoningEffort, is_long_context
from atif_models.infrastructure.readiness import (
    HOST_KEY_VARIABLES,
    AwsChainLookup,
    aws_chain_lookup,
    aws_error_is_transient,
    check_host,
    host_api_key,
    readiness_hint,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    import httpx2
    from anthropic import Omit
    from botocore.loaders import Loader
    from pydantic_ai.messages import ModelResponse
    from pydantic_ai.models import Model
    from pydantic_ai.settings import ModelSettings
    from pydantic_ai.usage import RequestUsage
    from tenacity import RetryCallState

    from atif_models.domain.registry import Host
    from atif_models.infrastructure.readiness import HostReadiness

# pydantic-ai can print a banner on a process's first agent run and, from the
# banner, start a daily request for its latest version. This adapter never
# runs an agent, so neither happens on this path; the two switches keep it
# that way for the whole process, so the CLI's output is its own and no call
# goes out that the user did not ask for. Both are read by presence.
os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")
os.environ.setdefault("PYDANTIC_AI_NO_VERSION_CHECK", "1")

#: How long one attempt may take to answer. High reasoning effort can hold a
#: connection for minutes before the first byte.
REQUEST_TIMEOUT_SECONDS = 600.0
#: How long one attempt may take to connect, on the clients this module
#: builds. Google's is built by pydantic-ai and connects within 5 seconds.
CONNECT_TIMEOUT_SECONDS = 10.0
#: Attempts per request, the first one included.
MAX_ATTEMPTS = 10
#: The pause before each further attempt: exponential, 2 to 60 seconds.
RETRY_WAIT = wait_exponential(multiplier=2, min=2, max=60)

#: The reasoning-effort ladder for the truncation retry, one step per entry.
#: Truncation is DETERMINISTIC for a fixed (prompt, parameters) pair —
#: resending the same request would truncate identically and just double the
#: bill — so the single retry changes a parameter: less reasoning leaves more
#: of the completion budget for the answer. The retry walks down the ladder
#: until the request the host receives changes (:func:`sent_effort`). Efforts
#: at "low" or below don't retry (nothing left to degrade to).
EFFORT_DEGRADE: dict[ReasoningEffort, ReasoningEffort] = {
    "max": "xhigh",
    "xhigh": "high",
    "high": "medium",
    "medium": "low",
}

#: Bedrock error codes worth another attempt in process, as the Bedrock
#: adapters before this one retried them. pydantic-ai's transient set covers
#: most by HTTP status; ``ModelErrorException`` (HTTP 424) and a code sent
#: under a status that says nothing (400) are covered by this set alone.
#: TWIN of ``atif_embed.infrastructure.cohere_bedrock.RETRY_CODES`` — the two
#: packages may not import each other (independence contract), so each pins
#: this set against the same literal in its own test suite.
BEDROCK_RETRY_CODES: frozenset[str] = frozenset(
    {
        "ThrottlingException",
        "ServiceUnavailableException",
        "ModelTimeoutException",
        "ModelErrorException",
        "ProvisionedThroughputExceededException",
        "TooManyRequestsException",
        "InternalServerException",
        "InternalFailure",
    }
)

#: The HTTP status Bedrock sends ``ModelErrorException`` with. No vendor's own
#: API uses it.
_BEDROCK_MODEL_ERROR_STATUS = 424

#: Bedrock error codes that say the credential or its permissions are refused.
_BEDROCK_CREDENTIAL_CODES = frozenset(
    {
        "AccessDeniedException",
        "UnrecognizedClientException",
        "InvalidSignatureException",
        "ExpiredTokenException",
        "ExpiredToken",
    }
)

#: How Bedrock's message for a model id it does not know begins, lowercased.
#: It arrives as a plain HTTP 400 with no code of its own, so only the wording
#: names it. Read from the start of the message (:func:`_host_message`): a
#: validation error can quote the prompt, and a prompt can hold this sentence.
_BEDROCK_UNKNOWN_MODEL = "the provided model identifier is invalid"

#: How Bedrock's message for an input over the model's context window begins,
#: lowercased, on either route. pydantic-ai recognizes these in its Converse
#: model alone.
_BEDROCK_CONTEXT_OVERFLOW = ("input is too long", "prompt is too long")

#: An AWS Region code: ``us-east-1``, ``us-gov-west-1``, ``eu-isoe-west-1``.
#: The pattern the OpenAI SDK holds a Bedrock Region to, applied to both
#: Bedrock routes so that a Region one SDK refuses is not sent by the other.
_AWS_REGION = re.compile(r"[a-z]{2,8}(?:-[a-z0-9]+)+-[0-9]+")

#: The host name of a public ``bedrock-runtime`` endpoint, which names its
#: Region. A VPC endpoint or a gateway has another shape and names none.
_PUBLIC_RUNTIME_HOST = re.compile(
    r"bedrock-runtime(?:-fips)?\.(?P<region>[a-z]{2,8}(?:-[a-z0-9]+)+-[0-9]+)\..+"
)

#: The path of the OpenAI Responses API under a ``bedrock-runtime`` endpoint.
_BEDROCK_OPENAI_PATH = "/openai/v1"

#: The path of the Anthropic Messages API under a ``bedrock-runtime``
#: endpoint; the SDK adds ``/v1/messages``.
_BEDROCK_ANTHROPIC_PATH = "/anthropic"

#: The Messages API version the Claude route on Bedrock asks for, in the
#: ``anthropic-version`` header: the one the Bedrock user guide's examples
#: for the route send (inference-messages-api.html, read 2026-12-22). The
#: SDK's own default, which the anthropic host is sent, is a later version;
#: this module sets none there.
_BEDROCK_ANTHROPIC_VERSION = "2023-06-01"

#: The service name a SigV4 signature for ``bedrock-runtime`` is scoped to.
_BEDROCK_SIGNING_NAME = "bedrock"

#: The settings a Bedrock client is built from, for the hint of one that cannot be.
_BEDROCK_CLIENT_SETTINGS = (
    "ATIF_SQL_LLM_REGION, the AWS endpoint settings (AWS_ENDPOINT_URL_BEDROCK_RUNTIME, "
    "AWS_ENDPOINT_URL, the profile's endpoint_url) and AWS_BEARER_TOKEN_BEDROCK"
)

#: The packages of the AWS SDK for Python, whose frames in a traceback say
#: the error came out of finding credentials or signing.
_AWS_SDK_PACKAGES = frozenset({"botocore", "boto3"})

#: How the OpenAI SDK's Bedrock provider says it found no AWS credential to
#: sign with. It raises no botocore error for it, so the wording is all there
#: is. The Claude route's signer raises botocore's own ``NoCredentialsError``.
_SDK_NO_AWS_CREDENTIALS = (
    "Could not find credentials for Bedrock",
    "Failed to resolve AWS credentials",
)

#: AWS variables whose values must never reach an error's text, beside the
#: host's own key variables. The first is an identifier, not a secret; it is
#: left out of the text all the same.
_AWS_SECRET_VARIABLES = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")

#: Each vendor's own API endpoint, passed to its client so that no
#: environment variable chooses another.
OPENAI_ENDPOINT = "https://api.openai.com/v1"
ANTHROPIC_ENDPOINT = "https://api.anthropic.com"
GEMINI_ENDPOINT = "https://generativelanguage.googleapis.com/"

#: Gemini's thinking levels, lowest first, and the level each effort asks
#: for. A model that lacks a level gets the nearest one it has.
_GEMINI_LEVELS = ("MINIMAL", "LOW", "MEDIUM", "HIGH", "XHIGH")
_GEMINI_LEVEL_OF: dict[ReasoningEffort, str] = {
    "none": "MINIMAL",
    "low": "LOW",
    "medium": "MEDIUM",
    "high": "HIGH",
    "xhigh": "XHIGH",
    "max": "XHIGH",
}

#: Why a failed request ends the run, which picks the hint.
_RunEnding = Literal["credential", "model", "quota", "feature"]

#: How much of a host's error text a domain error carries.
_ERROR_TEXT_LIMIT = 500

#: The shortest environment value that is replaced in an error's text. No
#: host issues a credential this short, and a shorter value (a token variable
#: set to one space) would match all through ordinary words.
_MIN_SECRET_LENGTH = 8

#: UTF-8 bytes per token at most, for the size-based usage estimate. English
#: runs near four bytes to a token and kanji or kana near three (one token
#: for a three-byte character), so three does not under-count either.
_ESTIMATE_BYTES_PER_TOKEN = 3.0


class LengthTruncation(ProviderUnavailable):
    """Internal marker for a response cut off at the output-token cap.

    Callers only ever see :class:`ProviderUnavailable`; the adapter catches
    this one to run the one-shot effort-degrade retry.
    """


def provider_tag(spec: ModelSpec) -> str:
    """The stable tag for logs: ``<family>-bedrock`` on Bedrock, else the host's name."""
    return f"{spec.family}-{spec.host}" if spec.host == "bedrock" else spec.host


def request_settings(spec: ModelSpec, effort: ReasoningEffort) -> ModelSettings:
    """The model settings of one call on ``spec`` at ``effort`` (pure; unit-testable).

    Every family gets the spec's output cap. The effort goes in the family's
    own field so that nothing rides along with it:

    * Claude: ``anthropic_effort``. The unified ``thinking`` setting would
      add a ``thinking`` block that asks for thinking summaries.
    * GPT: ``openai_reasoning_effort``, and ``openai_store=False``, since no
      call here ever reads a stored response back.
    * Gemini: the unified ``thinking`` level, which pydantic-ai snaps to the
      levels the model has (``none`` becomes its lowest), with
      ``thinking_summary=False`` so no thought summaries come back. Its
      request timeout goes here too, as a number, because pydantic-ai builds
      that client, and so does ``max_retries=0``, which turns its SDK's own
      retries off.

    The Claude and GPT clients are built by this module with their retries
    off, and their requests carry no ``max_retries``: with it pydantic-ai
    sends each request through a copy of the client, and a copy reads the
    SDK's environment variables again (:func:`_drop_environment_headers`).
    """
    settings: dict[str, Any] = {"max_tokens": spec.max_completion_tokens}
    if spec.family == "anthropic":
        settings["anthropic_effort"] = effort
    elif spec.family == "openai":
        settings["openai_reasoning_effort"] = effort
        settings["openai_store"] = False
    else:
        settings["thinking"] = False if effort == "none" else effort
        settings["thinking_summary"] = False
        settings["timeout"] = REQUEST_TIMEOUT_SECONDS
        settings["max_retries"] = 0
    return cast("ModelSettings", settings)


def sent_effort(spec: ModelSpec, effort: ReasoningEffort, profile: Mapping[str, Any]) -> str:
    """The reasoning effort ``spec``'s host receives when a call asks for ``effort``.

    GPT and Claude get the effort as it is spelled. Gemini gets a thinking
    level, and pydantic-ai snaps the unified ``thinking`` setting to the
    nearest level the model has, the lower one on a tie, so two efforts can
    reach the host as one request: ``max`` and ``xhigh`` on every Gemini
    model, and ``high`` too on a model with no level above ``HIGH``. This
    mirrors that rule from the model's own ``profile`` (its
    ``google_thinking_levels``), so the truncation retry can tell whether a
    lower effort changes the request. The result is the level in lowercase.
    """
    if spec.family != "google" or not profile.get("google_supports_thinking_level", True):
        return effort
    levels = profile.get("google_thinking_levels")
    if levels is None:
        minimal = profile.get("google_supports_minimal_thinking_level", True)
        levels = _GEMINI_LEVELS[0 if minimal else 1 : 4]
    wanted = _GEMINI_LEVELS.index(_GEMINI_LEVEL_OF[effort])
    ranked = sorted(
        (abs(_GEMINI_LEVELS.index(level) - wanted), _GEMINI_LEVELS.index(level)) for level in levels
    )
    return _GEMINI_LEVELS[ranked[0][1]].lower() if ranked else effort


def request_parameters(schema: type[SchemaT]) -> ModelRequestParameters:
    """Ask for the host's native structured output of ``schema``, in strict mode.

    The schema is pydantic's own; each model class transforms it for its
    host (closed objects and every property required for OpenAI, constraints
    moved into descriptions for Anthropic).
    """
    return ModelRequestParameters(
        output_mode="native",
        output_object=OutputObjectDefinition(
            json_schema=schema.model_json_schema(), name=schema.__name__, strict=True
        ),
        allow_text_output=True,
    )


def to_call_usage(usage: RequestUsage) -> CallUsage:
    """One response's usage in the port's terms.

    pydantic-ai normalizes every host to the port's own convention:
    ``input_tokens`` includes cache reads and writes (Anthropic reports them
    apart, and they are added back), and ``output_tokens`` includes reasoning
    or thinking tokens (Gemini reports thoughts apart, likewise).
    """
    return CallUsage(
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        reasoning_tokens=usage.output_reasoning_tokens,
        cached_tokens=usage.cache_read_tokens,
    )


def fold_enum_case(value: Any, node: dict[str, Any], defs: dict[str, Any]) -> Any:
    """Return ``value`` with each string enum member spelled as ``node`` declares it.

    ``node`` is the pydantic JSON schema for ``value`` (``defs`` its
    ``$defs``). A string that matches exactly one declared member when case
    is ignored is replaced by that member; anything else passes through for
    pydantic to judge. Claude may return an enum value that differs from the
    schema only in letter case (documented under "Invalid outputs" in
    Anthropic's structured outputs guide).
    """
    ref = node.get("$ref")
    if isinstance(ref, str):
        node = defs.get(ref.rsplit("/", 1)[-1], {})
    enum, props, items = node.get("enum"), node.get("properties"), node.get("items")
    if isinstance(value, str) and isinstance(enum, list):
        matches = [m for m in enum if isinstance(m, str) and m.casefold() == value.casefold()]
        folded = matches[0] if value not in enum and len(matches) == 1 else value
    elif isinstance(value, dict) and isinstance(props, dict):
        folded = {k: fold_enum_case(v, props.get(k, {}), defs) for k, v in value.items()}
    elif isinstance(value, list) and isinstance(items, dict):
        folded = [fold_enum_case(v, items, defs) for v in value]
    else:
        # An optional field's schema is an anyOf of the real shape and null;
        # the first branch that changes the value wins.
        branches = [b for b in node.get("anyOf") or () if isinstance(b, dict)]
        candidates = (fold_enum_case(value, b, defs) for b in branches)
        folded = next((c for c in candidates if c != value), value)
    return folded


def _no_credential(report: HostReadiness) -> ProviderMisconfigured:
    """The run-ending error for a host the readiness check found not ready.

    Built from the readiness check's own report, so the two never disagree:
    a missing key, a key with whitespace at an end (which no HTTP client
    will put in a header), and for the bedrock host an AWS credential chain
    that finds nothing or fails.
    """
    host = report.host
    if not report.missing:
        msg = f"the API key for the {host} host cannot be sent as it is"
    elif host == "bedrock":
        msg = "no AWS credentials for the bedrock host"
    else:
        msg = f"no API key for the {host} host"
    return ProviderMisconfigured(msg, host=host, hint=report.hint)


def _require_key(host: Host) -> str:
    """The API key in ``host``'s variable, or :class:`ProviderMisconfigured`."""
    key = host_api_key(host)
    if key is None:
        raise _no_credential(check_host(host))
    return key


def _require_aws_credentials() -> None:
    """Raise :class:`ProviderMisconfigured` unless the bedrock host has a credential.

    Each Bedrock route finds its credential when it sends, a Bedrock API
    key or the AWS default chain (the GPT route's SDK by itself, the Claude
    route through :func:`_sigv4_headers`), and each fails in its own way
    when there is none. Asking first gives one error with the hint.

    A chain that stops on a transient error (the token service unreachable
    or throttling) has not said there is no credential. The client is built
    all the same, and its first request asks the chain again under the retry
    policy, as a refresh in the middle of a run does.
    """
    asked: list[AwsChainLookup] = []

    def chain() -> AwsChainLookup:
        asked.append(aws_chain_lookup())
        return asked[0]

    report = check_host("bedrock", aws_chain=chain)
    if not report.ready and not (asked and asked[0].transient):
        raise _no_credential(report)


def _require_region(region: str | None) -> None:
    """Raise :class:`ProviderMisconfigured` when ``region`` is given and is not a Region code.

    The two Bedrock routes treat a malformed Region differently: one refuses
    it and the other signs for it and sends, to a host that does not exist
    or that answers 403. Checked here, both routes end the same way, before
    anything is resolved or sent. ``None`` leaves the Region to the AWS
    configuration.
    """
    if region is None or _AWS_REGION.fullmatch(region) is not None:
        return
    msg = f"the AWS Region for the bedrock host is not a Region code ({region[:40]!r})"
    hint = (
        "set ATIF_SQL_LLM_REGION to a Region code as AWS writes it, lowercase with hyphens, "
        "such as us-east-1"
    )
    raise ProviderMisconfigured(msg, host="bedrock", hint=hint)


@functools.cache
def _botocore_loader() -> Loader:
    """One loader of botocore's service data for the process.

    The data is the installed botocore's own files, the same for every
    session, and parsing it is most of what resolving an endpoint costs.
    """
    from botocore.loaders import Loader

    return Loader()


def _aws_session() -> Any:
    """A botocore session that reads the AWS configuration as it is now."""
    from botocore.session import Session

    session = Session()
    session.register_component("data_loader", _botocore_loader())
    return session


def bedrock_runtime_endpoint(region: str | None) -> str:
    """The ``bedrock-runtime`` endpoint the AWS SDK resolves for ``region``.

    Resolved by botocore exactly as boto3 resolves it for a client, so the
    person's own AWS configuration is honored: ``AWS_ENDPOINT_URL_BEDROCK_RUNTIME``
    and ``AWS_ENDPOINT_URL``, a profile's ``endpoint_url``,
    ``AWS_IGNORE_CONFIGURED_ENDPOINT_URLS``, and the FIPS and dual-stack
    settings. Without any of them it is the public
    ``https://bedrock-runtime.<region>.amazonaws.com`` (or the partition's
    own suffix).

    It reads the AWS config files and botocore's service data. It asks for
    no credential (the client is built unsigned) and sends nothing.
    """
    from botocore import UNSIGNED
    from botocore.config import Config

    client = _aws_session().create_client(
        "bedrock-runtime", region_name=region, config=Config(signature_version=UNSIGNED)
    )
    return str(client.meta.endpoint_url)


def _aws_tls_context() -> ssl.SSLContext | None:
    """The TLS trust store the AWS configuration names, or ``None`` for the default.

    ``AWS_CA_BUNDLE``, or a profile's ``ca_bundle``, replaces the default
    certificate bundle for calls to AWS, as it does for boto3.
    """
    bundle = _aws_session().get_config_variable("ca_bundle")
    if not bundle:
        return None
    try:
        return ssl.create_default_context(cafile=bundle)
    except OSError as exc:
        msg = (
            f"the CA bundle the AWS configuration names could not be loaded ({type(exc).__name__})"
        )
        hint = (
            "point AWS_CA_BUNDLE, or the profile's ca_bundle, at a readable PEM file, or unset it"
        )
        raise ProviderMisconfigured(msg, host="bedrock", hint=hint) from exc


def _require_endpoint_in(region: str | None, endpoint: str) -> None:
    """Raise :class:`ProviderMisconfigured` when ``endpoint`` is another Region's public host.

    A request is signed for ``region``. Sent to the public
    ``bedrock-runtime`` host of another Region it can only be refused, and
    the two SDKs differ again: one refuses to build the client and the other
    sends. A VPC endpoint or a gateway names no Region and passes.
    """
    from urllib.parse import urlsplit

    named = _PUBLIC_RUNTIME_HOST.fullmatch(urlsplit(endpoint).hostname or "")
    if region is None or named is None or named["region"] == region:
        return
    msg = (
        f"the bedrock-runtime endpoint the AWS configuration names is in {named['region']}, "
        f"and requests are signed for {region}"
    )
    hint = (
        "make ATIF_SQL_LLM_REGION and the endpoint setting (AWS_ENDPOINT_URL_BEDROCK_RUNTIME, "
        "AWS_ENDPOINT_URL or the profile's endpoint_url) name one Region, or unset the endpoint"
    )
    raise ProviderMisconfigured(msg, host="bedrock", hint=hint)


def _openai_base_url(endpoint: str) -> str:
    """The OpenAI Responses API's base URL under a ``bedrock-runtime`` ``endpoint``.

    The path is added once: an endpoint a person configured with
    ``/openai/v1`` already on it is used as it is.
    """
    base = endpoint.rstrip("/")
    return base if base.endswith(_BEDROCK_OPENAI_PATH) else f"{base}{_BEDROCK_OPENAI_PATH}"


def _anthropic_base_url(endpoint: str) -> str:
    """The Anthropic Messages API's base URL under a ``bedrock-runtime`` ``endpoint``.

    The path is added once, as for :func:`_openai_base_url`.
    """
    base = endpoint.rstrip("/")
    return base if base.endswith(_BEDROCK_ANTHROPIC_PATH) else f"{base}{_BEDROCK_ANTHROPIC_PATH}"


def _sigv4_headers(session: Any, region: str | None, request: httpx2.Request) -> dict[str, str]:
    """The headers that sign ``request`` with SigV4 for ``bedrock-runtime``.

    The credentials are the botocore ``session``'s, asked for on every call,
    so temporary ones are refreshed as they expire and a failed refresh is
    raised as botocore raises it. They are frozen before signing: several
    calls sign at once in worker threads, and a refresh between the reads of
    the key id, the secret and the token would sign with parts of two
    credentials. ``region`` is the Region the signature is scoped to;
    ``None`` takes the session's. The ``connection`` header is left out of
    the signature, since a proxy on the way may drop it.
    """
    from botocore.auth import SigV4Auth
    from botocore.awsrequest import AWSRequest
    from botocore.exceptions import NoCredentialsError

    credentials = session.get_credentials()
    if credentials is None:
        raise NoCredentialsError
    headers = {name: value for name, value in request.headers.items() if name != "connection"}
    signed = AWSRequest(
        method=request.method, url=str(request.url), headers=headers, data=request.read()
    )
    scope = region or session.get_config_variable("region")
    frozen = credentials.get_frozen_credentials()
    SigV4Auth(frozen, _BEDROCK_SIGNING_NAME, scope).add_auth(signed)
    return {name: value for name, value in signed.prepare().headers.items() if value is not None}


def _bedrock_messages_client(
    region: str | None,
    endpoint: str,
    timeout: Any,
    http_client: httpx2.AsyncClient | None,
) -> Any:
    """The Anthropic SDK's client for the Messages API on Bedrock, sent to ``bedrock-runtime``.

    The SDK has one client for the Messages API on Amazon Bedrock,
    ``AsyncAnthropicBedrockMantle``: it posts to ``/v1/messages`` with the
    model id in the body, decodes server-sent events, and is the class
    pydantic-ai knows as the Bedrock Messages API. As it comes it calls the
    ``bedrock-mantle`` endpoint and scopes its signature to that service,
    with no argument for either name, and ``bedrock-runtime`` refuses a
    signature scoped to another service (HTTP 401, read 2026-12-22). So the
    client is given the ``bedrock-runtime`` base URL and told to add no
    credential of its own (``skip_auth``), and this subclass adds one: the
    Bedrock API key as a bearer token, or a SigV4 signature for ``bedrock``.

    Skipping the SDK's own lookup also means it reads no credential
    variable; the key is the one readiness reports
    (:func:`~atif_models.infrastructure.readiness.host_api_key`). The class
    closes over the key and the session, so a copy the SDK makes of the
    client authenticates as the client does. Signing runs in a worker
    thread, because a refresh of temporary credentials calls an AWS service.
    """
    from anthropic.lib.bedrock import AsyncAnthropicBedrockMantle

    key = host_api_key("bedrock")
    session = None if key else _aws_session()

    class BedrockRuntimeMessagesClient(AsyncAnthropicBedrockMantle):
        """The Bedrock Messages client, on ``bedrock-runtime`` and signed for it."""

        @property
        @override
        def auth_headers(self) -> dict[str, str]:
            return {"Authorization": f"Bearer {key}"} if key else {}

        @property
        @override
        def default_headers(self) -> dict[str, str | Omit]:
            return {**super().default_headers, "anthropic-version": _BEDROCK_ANTHROPIC_VERSION}

        @override
        async def _prepare_request(self, request: httpx2.Request) -> None:
            if session is None:
                return
            signed = await anyio.to_thread.run_sync(_sigv4_headers, session, region, request)
            request.headers.update(signed)

    return BedrockRuntimeMessagesClient(
        aws_region=region,
        skip_auth=True,
        base_url=_anthropic_base_url(endpoint),
        timeout=timeout,
        max_retries=0,
        http_client=http_client,
    )


def _aws_transport(
    region: str | None, http_client: httpx2.AsyncClient | None
) -> tuple[str, ssl.SSLContext | None]:
    """Where a Bedrock client sends, and the trust store of the HTTP client it builds.

    The endpoint is :func:`bedrock_runtime_endpoint` without a trailing
    slash, which a configured endpoint can carry and which would double the
    slash before each route's path. The trust store is read only when the
    SDK builds its own HTTP client; a client that was passed in keeps the
    one it has.
    """
    from botocore.exceptions import BotoCoreError

    try:
        endpoint = bedrock_runtime_endpoint(region).rstrip("/")
        _require_endpoint_in(region, endpoint)
        return endpoint, _aws_tls_context() if http_client is None else None
    except BotoCoreError as exc:
        # botocore's message can quote the config file; the class says enough.
        msg = f"the AWS configuration for the bedrock host did not load ({type(exc).__name__})"
        hint = (
            "check AWS_PROFILE, the Region and the AWS config file (a profile that does not "
            "exist, or an endpoint setting botocore refuses)"
        )
        raise ProviderMisconfigured(msg, host="bedrock", hint=hint) from exc


def _environment_headers(variable: str) -> dict[str, str]:
    """The headers ``variable`` holds, parsed as both SDKs parse it: one ``Name: value`` a line."""
    parsed: dict[str, str] = {}
    for line in os.environ.get(variable, "").split("\n"):
        name, colon, value = line.partition(":")
        if colon:
            parsed[name.strip()] = value.strip()
    return parsed


def _drop_environment_headers(client: Any, variable: str, host: Host) -> None:
    """Remove the headers an SDK client took from ``variable``, and check that they are gone.

    ``ANTHROPIC_CUSTOM_HEADERS`` and ``OPENAI_CUSTOM_HEADERS`` hold headers a
    person set for another tool, a gateway's token for one, and each SDK adds
    them to every request, where an ``Authorization`` among them replaces the
    key. Neither SDK has an argument that leaves them out: an explicit header
    can replace one by name, and removing one by name would remove the SDK's
    own header of that name too. The clients keep them in one mapping, which
    this empties, since this module passes no default header of its own.

    That mapping is a private attribute, and assigning to a name an SDK
    release no longer reads changes nothing and raises nothing. So the
    client's public ``default_headers`` is read back afterward: a header of
    the variable's that it still holds, with the variable's value, would be
    sent, and the client is refused with :class:`ProviderMisconfigured`
    rather than used. A header the variable sets to the very value the SDK
    sends by itself reads the same as one that was not dropped, and is
    refused too.
    """
    client._custom_headers = {}  # noqa: SLF001 — the SDKs offer no public way to drop these
    if hasattr(client, "_ambient_authorizations"):
        # The OpenAI client remembers an Authorization it read from the variable.
        client._ambient_authorizations = frozenset()  # noqa: SLF001 — as above
    kept = {name.lower(): value for name, value in client.default_headers.items()}
    leaked = sorted(
        name
        for name, value in _environment_headers(variable).items()
        if kept.get(name.lower()) == value
    )
    if leaked:
        msg = (
            f"the {host} host's client would send headers from {variable} "
            f"({', '.join(leaked)}), which atif-sql could not remove from it"
        )
        hint = f"unset {variable} for atif-sql; it holds headers meant for another endpoint"
        raise ProviderMisconfigured(msg, host=host, hint=hint)


def _openai_model(
    spec: ModelSpec, region: str | None, http_client: httpx2.AsyncClient | None
) -> Model:
    """GPT on OpenAI's API, or on ``bedrock-runtime``'s ``/openai/v1`` path."""
    from openai import AsyncOpenAI, DefaultAsyncHttpxClient, Timeout
    from openai.providers import bedrock
    from pydantic_ai.models.openai import OpenAIResponsesModel
    from pydantic_ai.profiles import merge_profile
    from pydantic_ai.profiles.openai import OpenAIModelProfile
    from pydantic_ai.providers.openai import OpenAIProvider

    timeout = Timeout(REQUEST_TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_SECONDS)
    if spec.host == "bedrock":
        endpoint, tls = _aws_transport(region, http_client)
        # The runtime endpoint is named outright. Left to read it off the host
        # name, the SDK takes any host it does not recognize, a VPC endpoint
        # for one, for bedrock-mantle and signs for that service. With a
        # provider the client reads no OPENAI_ variable at all; the check
        # below holds it to that.
        client = AsyncOpenAI(
            provider=bedrock(
                endpoint="runtime",
                region=region,
                base_url=_openai_base_url(endpoint),
            ),
            timeout=timeout,
            max_retries=0,
            http_client=DefaultAsyncHttpxClient(verify=tls) if tls else http_client,
        )
    else:
        client = AsyncOpenAI(
            api_key=_require_key(spec.host),
            base_url=OPENAI_ENDPOINT,
            timeout=timeout,
            max_retries=0,
            http_client=http_client,
        )
    _drop_environment_headers(client, "OPENAI_CUSTOM_HEADERS", spec.host)
    provider = OpenAIProvider(openai_client=client)
    # The profile is looked up by the model's own name. pydantic-ai does not
    # recognize a Bedrock inference-profile id, and the fallback profile it
    # gives one says the model cannot reason, which drops the effort from the
    # request without a warning. The two overrides keep a single-shot call
    # lean: no encrypted reasoning in the response and no multi-turn
    # reasoning context, both of which serve only a later turn.
    profile = merge_profile(
        provider.model_profile(spec.name),
        OpenAIModelProfile(
            openai_supports_encrypted_reasoning_content=False,
            openai_responses_supports_reasoning_context=False,
        ),
    )
    return OpenAIResponsesModel(spec.model_id, provider=provider, profile=profile)


def _anthropic_model(
    spec: ModelSpec, region: str | None, http_client: httpx2.AsyncClient | None
) -> Model:
    """Claude on Anthropic's API, or on ``bedrock-runtime``'s ``/anthropic`` path."""
    from anthropic import AsyncAnthropic, DefaultAsyncHttpxClient, Timeout
    from pydantic_ai.models.anthropic import AnthropicModel
    from pydantic_ai.providers.anthropic import AnthropicProvider

    # A timeout of the client's own also keeps a call at the model's full
    # output cap unstreamed: with the SDK's default timeout the SDK refuses
    # such a call and pydantic-ai falls back to streaming.
    timeout = Timeout(REQUEST_TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_SECONDS)
    if spec.host == "bedrock":
        endpoint, tls = _aws_transport(region, http_client)
        client = _bedrock_messages_client(
            region,
            endpoint,
            timeout,
            DefaultAsyncHttpxClient(verify=tls) if tls else http_client,
        )
    else:
        # An explicit key also stops the client reading ANTHROPIC_AUTH_TOKEN,
        # a profile, or any other credential the environment offers.
        client = AsyncAnthropic(
            api_key=_require_key(spec.host),
            base_url=ANTHROPIC_ENDPOINT,
            timeout=timeout,
            max_retries=0,
            http_client=http_client,
        )
    _drop_environment_headers(client, "ANTHROPIC_CUSTOM_HEADERS", spec.host)
    return AnthropicModel(spec.model_id, provider=AnthropicProvider(anthropic_client=client))


def _google_model(spec: ModelSpec, http_client: httpx2.AsyncClient | None) -> Model:
    """Gemini on the Gemini Developer API."""
    from pydantic_ai.models.google import GoogleModel
    from pydantic_ai.providers.google import GoogleProvider

    provider = GoogleProvider(
        api_key=_require_key(spec.host), base_url=GEMINI_ENDPOINT, http_client=http_client
    )
    return GoogleModel(spec.model_id, provider=provider)


def build_model(
    spec: ModelSpec,
    *,
    region: str | None = None,
    http_client: httpx2.AsyncClient | None = None,
) -> Model:
    """Build the pydantic-ai model for ``spec``'s host and family.

    Each host's SDK is imported here, inside the branch that needs it, so
    building a model for one host loads no other host's SDK. ``region`` is
    the AWS Region and is read by the bedrock host alone, which also reads
    the AWS configuration here, on the first call and never at construction:
    the ``bedrock-runtime`` endpoint (:func:`bedrock_runtime_endpoint`) and
    the CA bundle. ``http_client`` replaces the HTTP client the host's SDK
    would build; tests pass one with a mock transport to read the request
    off the wire.

    Raises :class:`~atif_models.domain.ports.ProviderMisconfigured` when the
    host has no credential that can be sent, its SDK is not installed, the
    Region is not a Region code, the AWS configuration does not load or
    names another Region's endpoint, or a client would still send a header
    from the environment. An SDK's own refusal to build a client passes
    through as the SDK raises it; the provider that calls this turns it into
    the same error.
    """
    if spec.host == "bedrock":
        _require_region(region)
        _require_aws_credentials()
    try:
        if spec.family == "openai":
            return _openai_model(spec, region, http_client)
        if spec.family == "anthropic":
            return _anthropic_model(spec, region, http_client)
        return _google_model(spec, http_client)
    except ImportError as exc:
        msg = f"the SDK for the {spec.host} host is not installed ({exc})"
        hint = "reinstall atif-sql; its default install carries every host's SDK"
        raise ProviderMisconfigured(msg, host=spec.host, hint=hint) from exc


def _from_botocore(exc: BaseException) -> bool:
    """True when ``exc`` is one of botocore's own errors.

    Told by the class's module, so botocore is not imported to ask.
    """
    return type(exc).__module__.partition(".")[0] == "botocore"


def _raised_inside_aws_sdk(exc: BaseException) -> bool:
    """True when ``exc`` was raised by code the AWS SDK was running.

    botocore lets some errors through as they are: a profile's
    ``credential_process`` program that is missing is the ``FileNotFoundError``
    of the process it tried to start, and output it cannot parse is a JSON
    error. Such an error is no class of botocore's, and its traceback passes
    through the frames of botocore or of boto3, or through
    :func:`_sigv4_headers`, which does nothing but ask botocore for the
    credentials and sign with them.
    """
    step = exc.__traceback__
    while step is not None:
        module = str(step.tb_frame.f_globals.get("__name__", ""))
        if module.partition(".")[0] in _AWS_SDK_PACKAGES:
            return True
        if step.tb_frame.f_code is _sigv4_headers.__code__:
            return True
        step = step.tb_next
    return False


def _bedrock_error_code(exc: BaseException) -> str | None:
    """The Bedrock error code of a failed request, when the response names one.

    Bedrock sends the code in the ``x-amzn-errortype`` header, as
    ``Code:namespace``, where a response carries one. The errors read off
    the ``/anthropic`` route on 2026-12-22 (HTTP 400, 401, 403 and 500)
    carried none: they are the Messages API's own error objects, which
    pydantic-ai classifies by status and type. A response with no such
    header and HTTP 424 is ``ModelErrorException``, the one error Bedrock
    gives that status.
    """
    if not isinstance(exc, ModelHTTPError):
        return None
    code = (exc.headers or {}).get("x-amzn-errortype", "").partition(":")[0]
    if code:
        return code
    return "ModelErrorException" if exc.status_code == _BEDROCK_MODEL_ERROR_STATUS else None


def _aws_resolution_failure(exc: BaseException) -> tuple[str, bool] | None:
    """What went wrong while the AWS SDK found or refreshed credentials, behind ``exc``.

    ``(class name, transient)``, or ``None`` when ``exc`` is no such failure.
    Neither Bedrock route calls Bedrock through botocore; both use it to find
    and refresh credentials and to sign. So the chain of causes is read for,
    in order of what says most:

    1. a botocore error, which is transient or not by
       :func:`~atif_models.infrastructure.readiness.aws_error_is_transient`;
    2. an error raised inside the AWS SDK that is no class of its own
       (:func:`_raised_inside_aws_sdk`), a helper program's for one;
    3. an SDK's own error for "no credential found", told by its wording.

    pydantic-ai wraps some of these as a connection error, and one SDK wraps
    them in an error of its own, which is why the whole chain is read and
    the innermost name is the one returned.
    """
    seen: set[int] = set()
    inside: str | None = None
    worded: str | None = None
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if _from_botocore(current):
            return type(current).__name__, aws_error_is_transient(current)
        if _raised_inside_aws_sdk(current):
            inside = type(current).__name__
        elif worded is None and str(current).startswith(_SDK_NO_AWS_CREDENTIALS):
            worded = type(current).__name__
        current = current.__cause__ or current.__context__
    name = inside or worded
    return (name, False) if name is not None else None


def aws_credential_failure(exc: BaseException) -> str | None:
    """The class of the AWS credential failure behind ``exc``, or ``None``.

    A credential that did not resolve, for a reason no wait repairs: a
    failed retrieval or refresh, an expired or unauthorized IAM Identity
    Center token, a helper program that is missing or prints what botocore
    cannot read, no credentials at all. A connection, timeout or throttling
    error from the AWS SDK on the way is not one: it is retried like any
    other transient error.
    """
    failure = _aws_resolution_failure(exc)
    return failure[0] if failure is not None and not failure[1] else None


def is_retryable(exc: BaseException, host: Host) -> bool:
    """True when another attempt at the same request may succeed.

    pydantic-ai's transient errors on every host. On the bedrock host also a
    response that names one of :data:`BEDROCK_RETRY_CODES`, and a transient
    failure of the AWS SDK while it refreshes credentials; never a
    credential that does not resolve (:func:`aws_credential_failure`), which
    pydantic-ai reports as a connection error but which no wait repairs. A
    domain error is this module's own verdict and is never retried.
    """
    if isinstance(exc, DomainError):
        return False
    if host == "bedrock":
        failure = _aws_resolution_failure(exc)
        if failure is not None:
            return failure[1]
        if _bedrock_error_code(exc) in BEDROCK_RETRY_CODES:
            return True
    return isinstance(exc, TRANSIENT_MODEL_ERRORS)


def _host_message(exc: ModelAPIError) -> str:
    """The host's own message for a failed request, lowercased, or an empty string.

    The ``message`` field of the response body, at its top level or under
    ``error``, which is where every host this module calls puts it. An error
    with no body gives pydantic-ai's message, and a body that is not a JSON
    object gives nothing. Wording is matched against the start of this and
    never against the whole error text: a validation error quotes the value
    it refuses, which can be any sentence of a transcript.
    """
    body = exc.body
    if body is None:
        return exc.message.strip().lower()
    if not isinstance(body, dict):
        return ""
    fields = cast("dict[str, object]", body)
    nested = fields.get("error")
    message = fields.get("message")
    if message is None and isinstance(nested, dict):
        message = cast("dict[str, object]", nested).get("message")
    return message.strip().lower() if isinstance(message, str) else ""


def _retry_this(retry_state: RetryCallState) -> bool:
    """Tenacity's retry condition: :func:`is_retryable` for the calling provider's host."""
    failure = retry_state.outcome.exception() if retry_state.outcome else None
    provider = cast("PydanticAiStructuredProvider", retry_state.args[0])
    return failure is not None and is_retryable(failure, provider.spec.host)


def _encodable(text: str) -> str:
    """``text`` with every lone surrogate replaced by U+FFFD, so it encodes as UTF-8.

    A transcript can hold half of a surrogate pair: a harness that cuts a
    string in the middle of an emoji writes the escape of one half, and
    ``json.loads`` returns it as a lone surrogate. The OpenAI and Anthropic
    SDKs refuse to encode such a string, before anything is sent. A whole
    pair written as two escapes becomes the character it spells.
    """
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    return text


def _log_before_sleep(retry_state: Any) -> None:
    """Log one WARNING per backoff (loguru — stdlib logging is banned)."""
    exc = retry_state.outcome.exception() if retry_state.outcome else None
    logger.warning(
        "model request retry {}/{} in {:.1f}s after {}",
        retry_state.attempt_number,
        MAX_ATTEMPTS,
        getattr(retry_state.next_action, "sleep", 0.0),
        type(exc).__name__ if exc else "?",
    )


class PydanticAiStructuredProvider:
    """The :class:`~atif_models.domain.ports.LlmStructuredProvider` for every host.

    Everything provider-specific is fixed at construction: the resolved
    :class:`~atif_models.domain.registry.ModelSpec` (which names the host and
    the id it takes), the AWS Region for the bedrock host, the concurrency
    ceiling, and (optionally) a shared per-pipeline
    :class:`~atif_models.domain.ports.UsageAccumulator`.

    Construction is free: it builds no client, reads no credential and
    reaches no network, so a dry run can hold a provider. The model, and the
    client under it, is built on the first call, in the event loop that makes
    the call, and built again if a later call arrives on another loop,
    because an HTTP client's connections belong to the loop that opened them.

    ``model_factory`` replaces :func:`build_model`; tests pass one that
    returns a pydantic-ai ``FunctionModel``.
    """

    def __init__(
        self,
        spec: ModelSpec,
        *,
        region: str | None = None,
        concurrency: int = 16,
        usage: UsageAccumulator | None = None,
        model_factory: Callable[[], Model] | None = None,
    ) -> None:
        if spec.host == "bedrock" and region is None and model_factory is None:
            msg = "the bedrock host needs an AWS Region"
            raise ValueError(msg)
        self._spec = spec
        self._limiter = anyio.CapacityLimiter(concurrency)
        self.usage = usage if usage is not None else UsageAccumulator()
        self._model_factory = model_factory or functools.partial(build_model, spec, region=region)
        self._bound: tuple[asyncio.AbstractEventLoop, Model] | None = None

    @property
    def provider(self) -> str:
        """Stable provider tag for logs: ``openai-bedrock``, ``anthropic``, ..."""
        return provider_tag(self._spec)

    @property
    def spec(self) -> ModelSpec:
        """The resolved model spec this adapter is bound to."""
        return self._spec

    def _model(self) -> Model:
        """The model for the running event loop, built on first use in that loop.

        Whatever stops the model or its client being built ends the run
        (:class:`ProviderMisconfigured`): building reads the settings and the
        credential and never the unit, so the next unit would fail the same
        way, and a wait changes nothing. A domain error from the factory is
        raised as it is; anything else, an SDK's refusal of a Region or an
        endpoint for one, is wrapped with a hint that names the settings a
        client is built from.
        """
        loop = asyncio.get_running_loop()
        if self._bound is None or self._bound[0] is not loop:
            try:
                model = self._model_factory()
            except DomainError:
                raise
            except Exception as exc:
                host = self._spec.host
                msg = f"the client for the {host} host could not be built ({self._describe(exc)})"
                settings = (
                    _BEDROCK_CLIENT_SETTINGS
                    if host == "bedrock"
                    else " or ".join(HOST_KEY_VARIABLES[host])
                )
                hint = f"check the settings the client is built from: {settings}"
                raise ProviderMisconfigured(msg, host=host, hint=hint) from exc
            self._bound = (loop, model)
        return self._bound[1]

    async def classify_structured(
        self, *, system: str, prompt: str, schema: type[SchemaT]
    ) -> SchemaT:
        """One structured-output call under the concurrency limiter.

        A length stop retries ONCE at a lower effort: truncation is
        deterministic for a fixed (prompt, parameters) pair, so the second
        chance must change the request, not resend it. The retry goes out at
        the next effort down the ladder that the host receives as something
        else (:func:`sent_effort`). Still truncated, or with no lower effort
        that changes the request, raises :class:`ProviderUnavailable` for the
        retry queue.

        A lone surrogate in ``system`` or ``prompt`` is replaced by U+FFFD
        before sending, since the text has to encode.
        """
        effort = self._spec.reasoning_effort
        system, prompt = _encodable(system), _encodable(prompt)
        async with self._limiter:
            try:
                return await self._call(system, prompt, schema, effort)
            except LengthTruncation as first:
                degraded = self._lower_effort(effort)
                if degraded is None:
                    raise ProviderUnavailable(str(first)) from first
                logger.warning(
                    "{}: length stop at effort={} — retrying once at effort={} "
                    "(deterministic truncation needs a parameter change, not a resend)",
                    self.provider,
                    self._sent_effort(effort),
                    self._sent_effort(degraded),
                )
                try:
                    return await self._call(system, prompt, schema, degraded)
                except LengthTruncation as second:
                    raise ProviderUnavailable(str(second)) from second

    def _sent_effort(self, effort: ReasoningEffort) -> str:
        """``effort`` as the host receives it from the model already built for this loop."""
        return sent_effort(self._spec, effort, self._model().profile)

    def _lower_effort(self, effort: ReasoningEffort) -> ReasoningEffort | None:
        """The next effort below ``effort`` that the host receives as a different request.

        ``None`` when there is none: ``effort`` is at the floor, or every
        lower effort reaches this model as the level ``effort`` does.
        """
        sent = self._sent_effort(effort)
        lower = EFFORT_DEGRADE.get(effort)
        if lower is None or self._sent_effort(lower) != sent:
            return lower
        return self._lower_effort(lower)

    async def _call(
        self, system: str, prompt: str, schema: type[SchemaT], effort: ReasoningEffort
    ) -> SchemaT:
        """Send one request at ``effort`` and turn its response into a ``schema`` instance."""
        messages = [ModelRequest.user_text_prompt(prompt, instructions=system)]
        try:
            response = await self._request(
                messages, request_settings(self._spec, effort), request_parameters(schema)
            )
        except DomainError:
            raise
        except Exception as exc:  # the port raises domain errors only, whatever an SDK raises
            raise self._domain_error(exc) from exc
        return self._parse(response, schema, sent=(system, prompt))

    @retry(
        stop=stop_after_attempt(MAX_ATTEMPTS),
        wait=RETRY_WAIT,
        retry=_retry_this,
        before_sleep=_log_before_sleep,
        reraise=True,
    )
    async def _request(
        self,
        messages: list[ModelRequest],
        settings: ModelSettings,
        parameters: ModelRequestParameters,
    ) -> ModelResponse:
        """One request to the host, retried while :func:`is_retryable` says so."""
        return await model_request(
            self._model(), messages, model_settings=settings, model_request_parameters=parameters
        )

    def _domain_error(self, exc: Exception) -> DomainError:
        """The port's error for a failure of one request.

        A failure ends the run (:class:`ProviderMisconfigured`) only when its
        cause is named and is about the account or the configuration: AWS
        credentials that do not resolve, or one of :meth:`_run_ending`'s
        classes. Everything else is :class:`ProviderUnavailable`, which is
        about the one request: an input over the context window, an error an
        SDK raises while sending the request, an exhausted transient error.
        A rejection the host gives no category, and any other HTTP status no
        wait repairs, is the subclass :class:`RequestRejected`. Whether the
        host has answered anything yet plays no part here: the first call of
        a provider is one unit's call like any other. Telling a host that
        rejects everything from a unit it will not take needs more than one
        request, so that is the caller's to decide, by counting.
        """
        host = self._spec.host
        if host == "bedrock" and (failure := aws_credential_failure(exc)) is not None:
            # botocore's message can hold a credential helper's output, so it stays out.
            msg = f"AWS credentials for the bedrock host did not resolve ({failure})"
            hint = (
                f"{readiness_hint(host)}; credentials from a login or a helper that has "
                "expired need renewing (for IAM Identity Center, aws sso login)"
            )
            return ProviderMisconfigured(msg, host=host, hint=hint)
        ending = self._run_ending(exc)
        if ending is not None:
            return ProviderMisconfigured(
                self._describe(exc, credential=ending == "credential"),
                host=host,
                hint=self._hint(ending),
            )
        text = self._describe(exc)
        overflow = isinstance(exc, ModelContextWindowExceededError) or (
            host == "bedrock"
            and isinstance(exc, ModelRequestRejectedError)
            and _host_message(exc).startswith(_BEDROCK_CONTEXT_OVERFLOW)
        )
        if overflow:
            text = f"the input is over the model's context window ({text})"[:_ERROR_TEXT_LIMIT]
            return ProviderUnavailable(text)
        rejected = isinstance(exc, (ModelHTTPError, ModelRequestRejectedError))
        if rejected and not is_retryable(exc, host):
            return RequestRejected(text, host=host)
        return ProviderUnavailable(text)

    def _run_ending(self, exc: Exception) -> _RunEnding | None:
        """The named cause that makes ``exc`` a misconfiguration, or ``None``.

        * ``credential``: the host refuses the credential or its permissions
          (HTTP 401 or 403, and Bedrock's access-denied and expired-token
          codes).
        * ``model``: the host does not have the model (a not-found error, and
          on Bedrock the HTTP 400 whose message begins by saying the model
          identifier is invalid).
        * ``quota``: the account's quota, credit or billing is used up.
        * ``feature``: pydantic-ai refuses to build the request, because the
          model lacks a feature the request needs or a setting is invalid.
          Such an error depends on the model and the settings, never on the
          prompt.
        """
        on_bedrock = self._spec.host == "bedrock"
        code = _bedrock_error_code(exc) if on_bedrock else None
        if isinstance(exc, ModelAuthenticationError) or code in _BEDROCK_CREDENTIAL_CODES:
            return "credential"
        if isinstance(exc, ModelNotFoundError) or (
            on_bedrock
            and isinstance(exc, ModelRequestRejectedError)
            and _host_message(exc).startswith(_BEDROCK_UNKNOWN_MODEL)
        ):
            return "model"
        if isinstance(exc, ModelQuotaExceededError):
            return "quota"
        return "feature" if isinstance(exc, UserError) else None

    def _describe(self, exc: Exception, *, credential: bool = False) -> str:
        """``exc`` as one bounded line that holds no credential.

        A refused credential is reported by its HTTP status and class alone:
        the host's body can echo the key, or enough of it to matter, in the
        very error that refuses it. Any other error keeps the host's text,
        with every credential value the environment holds for this host
        replaced first and the cut made after, so the cut cannot leave the
        opening of a key behind. A value shorter than
        :data:`_MIN_SECRET_LENGTH` is no credential and is left alone.
        """
        host, name = self._spec.host, type(exc).__name__
        if credential:
            status = getattr(exc, "status_code", None)
            origin = f"HTTP {status} from" if status is not None else "rejected by"
            return f"{name}: {origin} the {host} host for {self._spec.model_id}"
        text = " ".join(f"{name}: {exc}".split())
        variables = (
            *HOST_KEY_VARIABLES[host],
            *(_AWS_SECRET_VARIABLES if host == "bedrock" else ()),
        )
        secrets = {
            value
            for variable in variables
            if len(value := os.environ.get(variable, "")) >= _MIN_SECRET_LENGTH
        }
        for secret in sorted(secrets, key=len, reverse=True):
            text = text.replace(secret, "[credential]")
        return text[:_ERROR_TEXT_LIMIT]

    def _hint(self, ending: _RunEnding) -> str:
        """What to change after a run-ending failure from this spec's host."""
        host, model_id = self._spec.host, self._spec.model_id
        if ending == "credential":
            hint = f"{readiness_hint(host)}, and check that it may call {model_id}"
            if host == "bedrock" and self._spec.family == "openai":
                hint += (
                    ": bedrock:InvokeModel on the inference profile, on its foundation models "
                    "and on the account's default project (project/default)"
                )
            return hint
        if ending == "quota":
            return f"the account's quota or credit on the {host} host is used up"
        if ending == "model":
            return f"check that the {host} host serves {model_id} to this account"
        return (
            f"{model_id} on the {host} host cannot take the request atif-sql builds; "
            "choose another model for this stage"
        )

    def _parse(
        self, response: ModelResponse, schema: type[SchemaT], *, sent: tuple[str, str]
    ) -> SchemaT:
        """Text parts → json → enum-case fold → ``schema.model_validate``.

        Usage is accumulated FIRST (a truncated or refused call still billed
        tokens), then the finish reason gates: ``content_filter`` →
        :class:`RefusalError`, ``length`` → truncation (one retry, see
        :meth:`classify_structured`), anything but ``stop`` →
        :class:`ProviderUnavailable`.

        ``sent`` is the system prompt and the prompt, read only when the
        response leaves a side of its usage at zero
        (:meth:`_estimated_usage`).
        """
        usage = to_call_usage(response.usage)
        if usage.input_tokens == 0 or usage.output_tokens == 0:
            usage = self._estimated_usage(response, usage, sent)
        if is_long_context(self._spec, usage.input_tokens):
            usage = dataclasses.replace(usage, long_context=True)
        self.usage.add(usage)
        finish = response.finish_reason
        details = response.provider_details or {}
        raw_reason = details.get("finish_reason") or ("refusal" if "refusal" in details else None)
        if finish == "content_filter":
            msg = f"model declined the input (finish_reason=content_filter, host reason={raw_reason!r})"
            raise RefusalError(msg)
        if finish == "length":
            msg = (
                f"response truncated (finish_reason=length, host reason={raw_reason!r}) — raise "
                f"max_completion_tokens (currently {self._spec.max_completion_tokens}), "
                "lower the effort, or shrink the prompt"
            )
            raise LengthTruncation(msg)
        if finish not in ("stop", None):
            msg = f"unexpected finish_reason={finish!r} (host reason={raw_reason!r})"
            raise ProviderUnavailable(msg)
        text = "".join(part.content for part in response.parts if isinstance(part, TextPart))
        if not text:
            msg = f"no text content (part kinds: {[part.part_kind for part in response.parts]})"
            raise ProviderUnavailable(msg)
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            msg = f"content is not valid JSON: {exc.msg} at character {exc.pos}"
            raise ProviderUnavailable(msg) from exc
        json_schema = schema.model_json_schema()
        data = fold_enum_case(data, json_schema, json_schema.get("$defs") or {})
        try:
            return schema.model_validate(data)
        except ValidationError as exc:
            problems = "; ".join(
                f"{'.'.join(str(part) for part in error['loc'])}: {error['type']}"
                for error in exc.errors(include_input=False, include_url=False)
            )
            msg = f"structured output failed pydantic validation ({exc.error_count()} errors): {problems}"
            raise ProviderUnavailable(msg) from exc

    def _estimated_usage(
        self, response: ModelResponse, reported: CallUsage, sent: tuple[str, str]
    ) -> CallUsage:
        """``reported`` with each side the host left at zero estimated from the text's size.

        An answered call billed tokens, so counting zero would hide it from
        the cost ceiling and the usage line. A host can leave out all of its
        usage, or the input alone. What is known is the text that went out
        and the text that came back. Each is measured in UTF-8 bytes and
        divided by the smaller of the model's measured characters per token
        and :data:`_ESTIMATE_BYTES_PER_TOKEN`: a character count would
        under-count kanji and kana, which run about a token each, some three
        times over. A side the host did report is kept as it is.

        Thinking the host did and did not return is not in the estimate of
        the output, and the WARNING says an estimate was counted. A response
        with no text and no reported output has an output of zero, and
        nothing is said when no side changes.
        """
        divisor = min(self._spec.chars_per_token, _ESTIMATE_BYTES_PER_TOKEN)

        def tokens(*texts: str) -> int:
            return math.ceil(sum(len(text.encode("utf-8")) for text in texts) / divisor)

        usage = reported
        if reported.input_tokens == 0:
            usage = dataclasses.replace(usage, input_tokens=tokens(*sent))
        if reported.output_tokens == 0:
            received = (part.content for part in response.parts if isinstance(part, TextPart))
            usage = dataclasses.replace(usage, output_tokens=tokens(*received))
        if usage != reported:
            logger.warning(
                "{}: the host reported no token usage for a side of a response (in={} out={}); "
                "counting an estimate from the size of the text (in={} out={}), which leaves "
                "out any thinking",
                self.provider,
                reported.input_tokens,
                reported.output_tokens,
                usage.input_tokens,
                usage.output_tokens,
            )
        return usage


__all__ = [
    "ANTHROPIC_ENDPOINT",
    "BEDROCK_RETRY_CODES",
    "CONNECT_TIMEOUT_SECONDS",
    "EFFORT_DEGRADE",
    "GEMINI_ENDPOINT",
    "MAX_ATTEMPTS",
    "OPENAI_ENDPOINT",
    "REQUEST_TIMEOUT_SECONDS",
    "RETRY_WAIT",
    "LengthTruncation",
    "PydanticAiStructuredProvider",
    "aws_credential_failure",
    "bedrock_runtime_endpoint",
    "build_model",
    "fold_enum_case",
    "is_retryable",
    "provider_tag",
    "request_parameters",
    "request_settings",
    "sent_effort",
    "to_call_usage",
]

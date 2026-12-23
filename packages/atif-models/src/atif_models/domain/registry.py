# SPDX-License-Identifier: Apache-2.0

"""The model registry (CONTRACT-V2 §Model registry).

Three tables, and the functions that join them:

* :data:`MODELS` holds what is true of a model wherever it runs: its vendor
  family, its prices, its output limit and its tokenizer density, keyed by the
  model's own name (``gpt-6-luna``, ``claude-sonnet-5-5``).
* :data:`HOST_MODEL_IDS` holds, for each host, the id that host takes for each
  model it serves. A host is who receives the request and bills it: Amazon
  Bedrock, or a vendor's own API.
* :data:`SIZE_ALIASES` maps a (family, size) pair to a model name, so a
  pipeline asks for a size and never for a model.

This module is the ONLY place in the atif-sql workspace where a chat model id
is written down. Every id and price carries where and when it was read.

A size is a class of model that means the same on every vendor, so a
pipeline's size picks a comparable model whichever family runs it:

==========  ==============  ===================  ======================
size        openai          anthropic            google
==========  ==============  ===================  ======================
``small``   GPT-6 Luna      Claude Haiku 5.5     Gemini 3.5 Flash-Lite
``medium``  GPT-6.1 Terra   Claude Sonnet 5.6    Gemini 4 Hydrogen
``large``   GPT-6.2 Sol     Claude Opus 5.6      Gemini 4 Neon
``xlarge``  GPT-6.3 Astra   Claude Fable 5.2     Gemini 4 Carbon
==========  ==============  ===================  ======================

Pricing is USD per 1M tokens, standard tier, at the vendor's list price. A
vendor's own API bills list price, and so do Bedrock's GLOBAL inference
profiles, the only Bedrock ids used here (its US geo profiles add 10%).

Pure domain: frozen value objects, no I/O, no env. Env-driven host, family
and size selection lives in :mod:`atif_models.infrastructure.settings`.
"""

from __future__ import annotations

from dataclasses import dataclass, fields, replace
from typing import Literal

Family = Literal["openai", "anthropic", "google"]
Host = Literal["bedrock", "openai", "anthropic", "google"]
Size = Literal["small", "medium", "large", "xlarge"]

#: Reasoning levels, in atif-sql's own words; each adapter route translates
#: them. GPT-6 Luna and GPT-6.1 Terra accept all six. The Sol and Astra
#: models, the Claude 5.5 and 5.6 models and Fable 5.2 accept ``low`` through
#: ``max`` (no ``none``; Claude's five levels are listed at
#: platform.claude.com/docs/en/build-with-claude/effort, read 2026-12-14).
#: Gemini has thinking levels instead: ``minimal`` to ``high`` on 3.5
#: Flash-Lite, ``low`` to ``xhigh`` on 4 Hydrogen and 4 Neon, ``low`` to
#: ``high`` on 4 Carbon, so ``none`` becomes the lowest level the model has
#: and a level above its highest becomes its highest (levels read 2026-12-14
#: on each model's page at ai.google.dev or aistudio.google.com).
ReasoningEffort = Literal["none", "low", "medium", "high", "xhigh", "max"]

#: Every host, in the order messages list them.
HOSTS: tuple[Host, ...] = ("bedrock", "openai", "anthropic", "google")

#: A host by the text that names it, for a ``host:name`` model setting.
_HOST_BY_NAME: dict[str, Host] = {host: host for host in HOSTS}

DEFAULT_HOST: Host = "bedrock"
DEFAULT_FAMILY: Family = "openai"
DEFAULT_REASONING_EFFORT: ReasoningEffort = "high"
DEFAULT_MAX_COMPLETION_TOKENS = 32_000

#: The family a host runs when none is named: a vendor's API runs that
#: vendor's models, and Bedrock, which serves two vendors, runs OpenAI's.
HOST_DEFAULT_FAMILY: dict[Host, Family] = {
    "bedrock": DEFAULT_FAMILY,
    "openai": "openai",
    "anthropic": "anthropic",
    "google": "google",
}


@dataclass(frozen=True, slots=True)
class ModelCard:
    """What is true of one model on every host that serves it.

    ``name`` is the model's own name, the key of :data:`MODELS`. ``size`` is
    the class it belongs to; only :data:`SIZE_ALIASES` decides which model of
    a class a size resolves to.

    ``pricing_in`` / ``pricing_out`` are USD per 1M tokens (``None`` when
    unknown — :func:`estimate_cost` tolerates that by returning ``None``).

    ``long_context_threshold`` is the input-token count above which the
    vendor bills the WHOLE request at ``long_pricing_in`` /
    ``long_pricing_out``; ``None`` means one rate across the context window.
    The adapter marks each call that crosses it, so the totals can be priced
    at the right rate.

    ``max_output_tokens`` is the most output one call to the model can
    produce, reasoning or thinking tokens included: the model's limit, where
    ``max_completion_tokens`` is the cap a call actually sends. A pipeline
    whose answer must never be cut short (narrate) sends the limit itself
    through :func:`with_full_output`; the judgment pipelines keep the smaller
    default. Where two hosts state different limits for one model, the lower
    one is recorded, because one figure has to hold on every host.

    ``chars_per_token`` is the family's tokenizer density on rendered
    coding-agent transcripts, which the ``--dry-run`` plans use to turn a
    measured prompt length into tokens. Measured 2026-10-12 over 19 sessions
    and 63 messages (about 5.3M characters): GPT-6 averaged 3.3 characters
    per token and Claude 5.5 averaged 2.2, so the same transcript costs a
    Claude model about 1.5x the input tokens. Gemini's is not measured.
    """

    family: Family
    size: Size
    name: str
    pricing_in: float | None
    pricing_out: float | None
    max_completion_tokens: int = DEFAULT_MAX_COMPLETION_TOKENS
    reasoning_effort: ReasoningEffort = DEFAULT_REASONING_EFFORT
    long_context_threshold: int | None = None
    long_pricing_in: float | None = None
    long_pricing_out: float | None = None
    chars_per_token: float = 4.0
    max_output_tokens: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ModelSpec(ModelCard):
    """One model on one host: what a pipeline run calls and what it is billed.

    ``host`` is who receives the request, and ``model_id`` is the id that
    host takes for the model (a Bedrock inference-profile id, or the vendor's
    own id). Everything else is the model's :class:`ModelCard`.
    """

    host: Host
    model_id: str


#: GPT-6's long-context step: over 272K input tokens, 2x input and 1.5x output.
_GPT6_LONG_CONTEXT = 272_000

#: Measured tokenizer densities (see :class:`ModelCard`).
_GPT6_CHARS_PER_TOKEN = 3.3
_CLAUDE55_CHARS_PER_TOKEN = 2.2
#: An assumption, not a measurement: no Gemini call has been made from this
#: project. It sits on the conservative side of GPT-6's measured 3.3, so a
#: dry-run plan estimates more input tokens, and a higher cost, than GPT-6
#: would for the same transcript.
_GEMINI_CHARS_PER_TOKEN = 3.0

#: Gemini's output limit, thinking included: 65,536 on each of the four model
#: pages (ai.google.dev or aistudio.google.com, read 2026-12-14). The Gemini 4
#: models produce more only under long decode, which no call here asks for.
_GEMINI_MAX_OUTPUT = 65_536

_CARDS: tuple[ModelCard, ...] = (
    # --- OpenAI ------------------------------------------------------------
    # Prices and the long-context step: developers.openai.com/api/docs/pricing
    # and developers.openai.com/api/docs/models/<name>. Luna, 6.1 Sol and 6
    # Astra were read 2026-10-12 and again 2026-12-14; 6.1 Terra 2026-11-15;
    # 6.2 Sol and 6.3 Astra 2026-12-14. The Bedrock model cards
    # (docs.aws.amazon.com/bedrock/latest/userguide/model-card-openai-<name>.html)
    # give the same Global prices for 6.2 Sol and 6.3 Astra (read 2026-12-14).
    #
    # Max output tokens: 128,000 on OpenAI's page for every model here. The
    # Bedrock cards agree for Luna, 6 Astra, 6.1 Terra (read 2026-11-15) and
    # 6.2 Sol (read 2026-12-14), and state more for 6.1 Sol (131,072, read
    # 2026-11-15) and 6.3 Astra (130,000, read 2026-12-14); 128,000 is the
    # figure both hosts accept.
    ModelCard(
        family="openai",
        size="small",
        name="gpt-6-luna",
        max_output_tokens=128_000,
        pricing_in=0.10,
        pricing_out=0.50,
        long_context_threshold=_GPT6_LONG_CONTEXT,
        long_pricing_in=0.20,
        long_pricing_out=0.75,
        chars_per_token=_GPT6_CHARS_PER_TOKEN,
    ),
    ModelCard(
        family="openai",
        size="large",
        name="gpt-6.1-sol",
        max_output_tokens=128_000,
        pricing_in=2.00,
        pricing_out=10.00,
        long_context_threshold=_GPT6_LONG_CONTEXT,
        long_pricing_in=4.00,
        long_pricing_out=15.00,
        chars_per_token=_GPT6_CHARS_PER_TOKEN,
    ),
    # GPT-6.2 Sol: in OpenAI's API since 2026-11-17, the vendor's current
    # Sol model.
    ModelCard(
        family="openai",
        size="large",
        name="gpt-6.2-sol",
        max_output_tokens=128_000,
        pricing_in=2.00,
        pricing_out=10.00,
        long_context_threshold=_GPT6_LONG_CONTEXT,
        long_pricing_in=4.00,
        long_pricing_out=15.00,
        chars_per_token=_GPT6_CHARS_PER_TOKEN,
    ),
    ModelCard(
        family="openai",
        size="xlarge",
        name="gpt-6-astra",
        max_output_tokens=128_000,
        pricing_in=10.00,
        pricing_out=50.00,
        long_context_threshold=_GPT6_LONG_CONTEXT,
        long_pricing_in=20.00,
        long_pricing_out=75.00,
        chars_per_token=_GPT6_CHARS_PER_TOKEN,
    ),
    # GPT-6.3 Astra: in OpenAI's API since 2026-12-11, the vendor's current
    # highest class, at a lower price than GPT-6 Astra.
    ModelCard(
        family="openai",
        size="xlarge",
        name="gpt-6.3-astra",
        max_output_tokens=128_000,
        pricing_in=8.00,
        pricing_out=40.00,
        long_context_threshold=_GPT6_LONG_CONTEXT,
        long_pricing_in=16.00,
        long_pricing_out=60.00,
        chars_per_token=_GPT6_CHARS_PER_TOKEN,
    ),
    # GPT-6.1 Terra sits between Luna and Sol in price.
    ModelCard(
        family="openai",
        size="medium",
        name="gpt-6.1-terra",
        max_output_tokens=128_000,
        pricing_in=1.00,
        pricing_out=5.00,
        long_context_threshold=_GPT6_LONG_CONTEXT,
        long_pricing_in=2.00,
        long_pricing_out=7.50,
        chars_per_token=_GPT6_CHARS_PER_TOKEN,
    ),
    # --- Anthropic ---------------------------------------------------------
    # Prices: platform.claude.com/docs/en/about-claude/pricing, read
    # 2026-10-12 and again 2026-12-14. A Haiku 5.5 request over 100K input
    # tokens bills $0.50/$2.50 for the whole request; Sonnet and Opus price
    # the full 1M window at the standard rate. Max output tokens: 128,000 on
    # each model's Bedrock card (read 2026-11-15) and on
    # platform.claude.com/docs/en/about-claude/models/overview (read
    # 2026-12-14); probed 2026-11-15 on Bedrock, the three 5.5 models reject
    # 128,001 by name.
    ModelCard(
        family="anthropic",
        size="small",
        name="claude-haiku-5-5",
        max_output_tokens=128_000,
        pricing_in=0.10,
        pricing_out=0.50,
        chars_per_token=_CLAUDE55_CHARS_PER_TOKEN,
        long_context_threshold=100_000,
        long_pricing_in=0.50,
        long_pricing_out=2.50,
    ),
    ModelCard(
        family="anthropic",
        size="medium",
        name="claude-sonnet-5-5",
        max_output_tokens=128_000,
        pricing_in=2.00,
        pricing_out=10.00,
        chars_per_token=_CLAUDE55_CHARS_PER_TOKEN,
    ),
    ModelCard(
        family="anthropic",
        size="large",
        name="claude-opus-5-5",
        max_output_tokens=128_000,
        pricing_in=4.00,
        pricing_out=20.00,
        chars_per_token=_CLAUDE55_CHARS_PER_TOKEN,
    ),
    # Claude Sonnet 5.6 and Claude Opus 5.6, the vendor's current Sonnet and
    # Opus, at the 5.5 models' prices ($2/$10 and $4/$20, the full 1M window
    # at the standard rate; platform.claude.com/docs/en/about-claude/models/overview,
    # read 2026-12-22). 128K max output there and on each model's Bedrock
    # card, read the same day
    # (docs.aws.amazon.com/bedrock/latest/userguide/model-card-anthropic-claude-<name>.html).
    # Adaptive thinking is always on in both, and the API's default effort
    # is ``medium``; every call here names its effort, so the card's
    # ``high`` is what the host receives. Their tokenizer density is the
    # family's measured figure, not one measured on these models.
    #
    # On Amazon Bedrock, Opus 5.6 answers only an account whose data
    # retention mode is ``aws_review`` or one approved for zero data
    # retention. Except for an approved account, Bedrock keeps that model's
    # inputs and outputs for abuse detection, up to 30 days in its own
    # storage, and flagged traffic may receive human review (its Bedrock card,
    # "Data Retention"). Fable 5.2's card asks for the same mode and names no
    # such approval.
    ModelCard(
        family="anthropic",
        size="medium",
        name="claude-sonnet-5-6",
        max_output_tokens=128_000,
        pricing_in=2.00,
        pricing_out=10.00,
        chars_per_token=_CLAUDE55_CHARS_PER_TOKEN,
    ),
    ModelCard(
        family="anthropic",
        size="large",
        name="claude-opus-5-6",
        max_output_tokens=128_000,
        pricing_in=4.00,
        pricing_out=20.00,
        chars_per_token=_CLAUDE55_CHARS_PER_TOKEN,
    ),
    # Claude Fable 5.2, the class above Opus: $8/$40 with the full 1M window
    # at the standard rate ("Claude 4.6 and later models (except Claude Haiku
    # 5.5) ... include the full 1M token context window at standard pricing"),
    # 128K max output, five effort levels with ``high`` the API default and
    # adaptive thinking always on, and JSON outputs through
    # ``output_config.format`` ("available on every model"). Read 2026-12-14
    # at platform.claude.com/docs/en/about-claude/models/overview,
    # /about-claude/pricing, /build-with-claude/effort and
    # /build-with-claude/structured-outputs. Its tokenizer density is the
    # family's measured figure, not one measured on this model: the pricing
    # page puts every Claude model from 4.7 on under one tokenizer.
    ModelCard(
        family="anthropic",
        size="xlarge",
        name="claude-fable-5-2",
        max_output_tokens=128_000,
        pricing_in=8.00,
        pricing_out=40.00,
        chars_per_token=_CLAUDE55_CHARS_PER_TOKEN,
    ),
    # --- Google ------------------------------------------------------------
    # Prices: ai.google.dev/gemini-api/docs/pricing, paid tier, read
    # 2026-12-14. One rate across the 1,048,576-token window: no
    # long-context step. Thinking tokens bill as output.
    ModelCard(
        family="google",
        size="small",
        name="gemini-3.5-flash-lite",
        max_output_tokens=_GEMINI_MAX_OUTPUT,
        pricing_in=0.30,
        pricing_out=2.50,
        chars_per_token=_GEMINI_CHARS_PER_TOKEN,
    ),
    ModelCard(
        family="google",
        size="medium",
        name="gemini-4-hydrogen",
        max_output_tokens=_GEMINI_MAX_OUTPUT,
        pricing_in=1.50,
        pricing_out=7.50,
        chars_per_token=_GEMINI_CHARS_PER_TOKEN,
    ),
    ModelCard(
        family="google",
        size="xlarge",
        name="gemini-4-carbon",
        max_output_tokens=_GEMINI_MAX_OUTPUT,
        pricing_in=4.00,
        pricing_out=20.00,
        chars_per_token=_GEMINI_CHARS_PER_TOKEN,
    ),
    # Gemini 4 Neon sits between Hydrogen and Carbon in price.
    ModelCard(
        family="google",
        size="large",
        name="gemini-4-neon",
        max_output_tokens=_GEMINI_MAX_OUTPUT,
        pricing_in=3.00,
        pricing_out=15.00,
        chars_per_token=_GEMINI_CHARS_PER_TOKEN,
    ),
)

#: Every model, by its own name.
MODELS: dict[str, ModelCard] = {card.name: card for card in _CARDS}

#: The id each host takes for each model it serves.
HOST_MODEL_IDS: dict[Host, dict[str, str]] = {
    # Bedrock GLOBAL inference-profile ids. All but the two 5.6 ids are listed
    # ACTIVE by ``aws bedrock list-inference-profiles --region us-east-1`` on
    # 2026-12-14. Luna, 6.1 Sol, 6 Astra and the three Claude 5.5 ids
    # answered a structured-output call in us-east-1 on 2026-10-12, and 6.1
    # Terra on 2026-11-15. Through the pydantic-ai adapter on 2026-12-14:
    # Luna, 6.1 Terra, 6.2 Sol, Haiku, Sonnet 5.5 and Fable 5.2 (which also
    # took ``max_tokens`` 128,000 there). The Sonnet 5.6 and Opus 5.6 ids
    # were listed ACTIVE on 2026-12-22 and answered through the adapter in
    # us-east-1 that day: Sonnet 5.6 every schema but perceived's, one at
    # ``max_tokens`` 128,000, and Opus 5.6 the perceived schema. Those calls
    # were on InvokeModel; on the Messages route the adapter uses now, each
    # of the six Claude ids answered through it the same day.
    "bedrock": {
        "gpt-6-luna": "global.openai.gpt-6-luna",
        "gpt-6.1-sol": "global.openai.gpt-6.1-sol",
        "gpt-6.2-sol": "global.openai.gpt-6.2-sol",
        "gpt-6-astra": "global.openai.gpt-6-astra",
        "gpt-6.3-astra": "global.openai.gpt-6.3-astra",
        "gpt-6.1-terra": "global.openai.gpt-6.1-terra",
        "claude-haiku-5-5": "global.anthropic.claude-haiku-5-5",
        "claude-sonnet-5-5": "global.anthropic.claude-sonnet-5-5",
        "claude-opus-5-5": "global.anthropic.claude-opus-5-5",
        "claude-sonnet-5-6": "global.anthropic.claude-sonnet-5-6",
        "claude-opus-5-6": "global.anthropic.claude-opus-5-6",
        "claude-fable-5-2": "global.anthropic.claude-fable-5-2",
    },
    # OpenAI's API takes the model's own name
    # (developers.openai.com/api/docs/models/<name>, read 2026-12-14).
    "openai": {
        "gpt-6-luna": "gpt-6-luna",
        "gpt-6.1-sol": "gpt-6.1-sol",
        "gpt-6.2-sol": "gpt-6.2-sol",
        "gpt-6-astra": "gpt-6-astra",
        "gpt-6.3-astra": "gpt-6.3-astra",
        "gpt-6.1-terra": "gpt-6.1-terra",
    },
    # Anthropic's API takes the model's own name
    # (platform.claude.com/docs/en/about-claude/models/overview, read
    # 2026-12-14, and 2026-12-22 for the two 5.6 ids).
    "anthropic": {
        "claude-haiku-5-5": "claude-haiku-5-5",
        "claude-sonnet-5-5": "claude-sonnet-5-5",
        "claude-opus-5-5": "claude-opus-5-5",
        "claude-sonnet-5-6": "claude-sonnet-5-6",
        "claude-opus-5-6": "claude-opus-5-6",
        "claude-fable-5-2": "claude-fable-5-2",
    },
    # The Gemini Developer API takes the model's own name; all four are
    # stable ids (ai.google.dev/gemini-api/docs/models, read 2026-12-14).
    "google": {
        "gemini-3.5-flash-lite": "gemini-3.5-flash-lite",
        "gemini-4-hydrogen": "gemini-4-hydrogen",
        "gemini-4-carbon": "gemini-4-carbon",
        "gemini-4-neon": "gemini-4-neon",
    },
}

#: The model each (family, size) pair resolves to: the vendor's current
#: model of that class. A model behind no alias (``gpt-6.1-sol`` and
#: ``gpt-6-astra``, which 6.2 Sol and 6.3 Astra succeed, and
#: ``claude-sonnet-5-5`` and ``claude-opus-5-5``, which Sonnet 5.6 and Opus
#: 5.6 succeed) is reachable by name only, through a pipeline's
#: ``ATIF_SQL_LLM_MODEL_<PIPELINE>`` setting.
SIZE_ALIASES: dict[tuple[Family, Size], str] = {
    ("openai", "small"): "gpt-6-luna",
    ("openai", "medium"): "gpt-6.1-terra",
    ("openai", "large"): "gpt-6.2-sol",
    ("openai", "xlarge"): "gpt-6.3-astra",
    ("anthropic", "small"): "claude-haiku-5-5",
    ("anthropic", "medium"): "claude-sonnet-5-6",
    ("anthropic", "large"): "claude-opus-5-6",
    ("anthropic", "xlarge"): "claude-fable-5-2",
    ("google", "small"): "gemini-3.5-flash-lite",
    ("google", "medium"): "gemini-4-hydrogen",
    ("google", "large"): "gemini-4-neon",
    ("google", "xlarge"): "gemini-4-carbon",
}


def _on_host(card: ModelCard, host: Host, model_id: str) -> ModelSpec:
    """``card`` as the spec of a call to ``host``."""
    facts = {field.name: getattr(card, field.name) for field in fields(card)}
    return ModelSpec(**facts, host=host, model_id=model_id)


#: Every (host, model name) pair a host serves, built once so that resolving
#: the same pair twice returns the same object.
_SPECS: dict[tuple[Host, str], ModelSpec] = {
    (host, name): _on_host(MODELS[name], host, model_id)
    for host, ids in HOST_MODEL_IDS.items()
    for name, model_id in ids.items()
}


def model_names() -> tuple[str, ...]:
    """Every model name :func:`resolve_model` knows, sorted."""
    return tuple(sorted(MODELS))


def hosts_for_model(name: str) -> tuple[Host, ...]:
    """The hosts that serve the model called ``name``, in :data:`HOSTS` order."""
    return tuple(host for host in HOSTS if name in HOST_MODEL_IDS[host])


def hosts_for_family(family: Family) -> tuple[Host, ...]:
    """The hosts that serve at least one ``family`` model, in :data:`HOSTS` order."""
    return tuple(
        host
        for host in HOSTS
        if any(MODELS[name].family == family for name in HOST_MODEL_IDS[host])
    )


def host_serves(host: Host, name: str) -> bool:
    """True when ``host`` serves the model called ``name``."""
    return (host, name) in _SPECS


def resolve_model(name: str, host: Host = DEFAULT_HOST) -> ModelSpec:
    """The :class:`ModelSpec` for a model asked for by name.

    ``name`` is the model's own name (``gpt-6.1-terra``, ``claude-haiku-5-5``),
    resolved on ``host``, or ``host:name`` (``anthropic:claude-sonnet-5-5``),
    which names its own host and ignores the argument. Raises ``KeyError``
    with the choices for an unknown host, an unknown name, or a name the host
    does not serve, so a typo fails at settings load instead of as a rejected
    request on every call.
    """
    prefix, colon, rest = name.partition(":")
    if colon:
        named = _HOST_BY_NAME.get(prefix)
        if named is None:
            msg = f"no host named {prefix!r}; hosts: {', '.join(HOSTS)}"
            raise KeyError(msg)
        host, name = named, rest
    if name not in MODELS:
        msg = f"no model named {name!r}; known names: {', '.join(model_names())}"
        raise KeyError(msg)
    spec = _SPECS.get((host, name))
    if spec is None:
        msg = (
            f"the {host} host does not serve {name}; "
            f"hosts that do: {', '.join(hosts_for_model(name))}"
        )
        raise KeyError(msg)
    return spec


def resolve(size: Size, family: Family = DEFAULT_FAMILY, host: Host = DEFAULT_HOST) -> ModelSpec:
    """The :class:`ModelSpec` behind a (family, size) alias, on ``host``.

    The defaults are the ones an install with no setting gets: OpenAI's
    models on Amazon Bedrock. Raises ``KeyError`` naming the hosts that serve
    the family when ``host`` is not one of them.
    """
    name = SIZE_ALIASES[(family, size)]
    spec = _SPECS.get((host, name))
    if spec is None:
        msg = (
            f"the {host} host serves no {family} model; "
            f"hosts that do: {', '.join(hosts_for_family(family))}"
        )
        raise KeyError(msg)
    return spec


def with_full_output(spec: ModelSpec) -> ModelSpec:
    """``spec`` with its output cap raised to the model's own limit.

    The adapter sends ``max_completion_tokens`` on every call, and reasoning
    tokens count toward it, so a cap below the model's limit can end a call
    on a length stop with the answer unwritten. A spec whose limit isn't
    recorded is returned unchanged.
    """
    if spec.max_output_tokens is None:
        return spec
    return replace(spec, max_completion_tokens=spec.max_output_tokens)


def is_long_context(spec: ModelCard, input_tokens: int) -> bool:
    """True when one request of ``input_tokens`` bills at the long-context rate."""
    return spec.long_context_threshold is not None and input_tokens > spec.long_context_threshold


def estimate_cost(
    spec: ModelCard,
    *,
    input_tokens: int,
    output_tokens: int,
    long_input_tokens: int = 0,
    long_output_tokens: int = 0,
) -> float | None:
    """USD estimate for one call (or an accumulated pipeline) on ``spec``.

    ``long_input_tokens`` / ``long_output_tokens`` are the part of the totals
    that came from calls over the spec's long-context threshold
    (:func:`is_long_context`); they bill at the long rates and the rest at
    the standard rates. A spec without long rates bills them at the standard
    rates.

    Returns ``None`` when either price is unknown — callers must render
    that as "pricing unavailable", never as $0. Cache-read discounts are
    deliberately NOT modeled here: reasoning tokens bill as output (already
    inside ``output_tokens``) and cached input still bills at a nonzero rate,
    so this is an upper bound suitable for the dry-run cost guard.
    """
    if spec.pricing_in is None or spec.pricing_out is None:
        return None
    long_in_rate = spec.long_pricing_in if spec.long_pricing_in is not None else spec.pricing_in
    long_out_rate = spec.long_pricing_out if spec.long_pricing_out is not None else spec.pricing_out
    standard = (input_tokens - long_input_tokens) * spec.pricing_in + (
        output_tokens - long_output_tokens
    ) * spec.pricing_out
    long = long_input_tokens * long_in_rate + long_output_tokens * long_out_rate
    return (standard + long) / 1_000_000


__all__ = [
    "DEFAULT_FAMILY",
    "DEFAULT_HOST",
    "DEFAULT_MAX_COMPLETION_TOKENS",
    "DEFAULT_REASONING_EFFORT",
    "HOSTS",
    "HOST_DEFAULT_FAMILY",
    "HOST_MODEL_IDS",
    "MODELS",
    "SIZE_ALIASES",
    "Family",
    "Host",
    "ModelCard",
    "ModelSpec",
    "ReasoningEffort",
    "Size",
    "estimate_cost",
    "host_serves",
    "hosts_for_family",
    "hosts_for_model",
    "is_long_context",
    "model_names",
    "resolve",
    "resolve_model",
    "with_full_output",
]

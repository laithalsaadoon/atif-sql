# SPDX-License-Identifier: Apache-2.0

"""The embedding providers, one row each (pure data).

``ATIF_SQL_EMBED_PROVIDER`` names a row of :data:`PROVIDERS`. A row says
everything about a provider that is not an environment read or a network
call: the model it embeds with when ``ATIF_SQL_EMBED_MODEL_ID`` is unset, the
widths it emits, the store directory its vectors live in, how its rows are
stamped, how many texts go in one request, how long a text may be, the
variables its API key is read from, the install extra its client comes from,
and whether a call bills. Settings, the embedder factory, the install and key
checks, and atif-cli's labels and cost notes read the row, so adding a
provider is a row here plus a model class in the adapter.

The ``gemma`` and ``cohere`` rows hold the values those two adapters run
with. The three vendor API rows were read from each vendor's own
documentation on 2026-12-14; a row's comment names the page, and none of
them was measured against a live endpoint.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from atif_embed.domain.text_stamp import MAX_EMBEDDABLE_CHARS

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

#: The embedders a store can be written by.
Provider = Literal["gemma", "cohere", "openai", "google", "cohere-api"]

#: The weights the local model runs with. The two write different vector
#: spaces, so each has its own store and its own model stamp.
Variant = Literal["fp32", "q4"]

#: How a provider is reached: a model run on this machine, the hand-written
#: Bedrock adapter, or a vendor's own API through pydantic-ai.
Kind = Literal["local", "bedrock", "api"]


@dataclass(frozen=True, slots=True)
class ProviderSpec:
    """One embedding provider: what it embeds with, where, and within which limits."""

    #: The value of ``ATIF_SQL_EMBED_PROVIDER`` that selects this row.
    name: Provider
    #: How the provider is reached, which picks its adapter.
    kind: Kind
    #: The model family in a person's words, for a table or a help page.
    label: str
    #: Where a call goes, as it reads after "on": "this machine", "Amazon Bedrock".
    host: str
    #: True when a call goes to a hosted API that bills per token. A vendor's
    #: free tier, where it has one, is the vendor's to grant and is not modeled.
    paid: bool
    #: The model embedded with when ``ATIF_SQL_EMBED_MODEL_ID`` is unset.
    default_model: str
    #: The vector widths the provider emits: a tuple of the ones it is trained
    #: for, or a ``range`` when it takes any width between two bounds.
    widths: Sequence[int]
    #: The width emitted when ``ATIF_SQL_OUTPUT_DIMENSION`` is unset.
    default_width: int
    #: The store directory under the corpus root. One per vector space, so
    #: switching providers never meets another provider's vectors.
    store_dirname: str
    #: What goes in front of the model id to make the stamp on every stored
    #: row. Empty when the model id is the stamp. ``None`` for the local
    #: model, whose stamp also names its variant and revision and is built in
    #: ``atif_embed.infrastructure.settings``.
    stamp_prefix: str | None
    #: Texts in one request, at most.
    batch_size: int
    #: Requests in flight at once when ``ATIF_SQL_EMBED_CONCURRENCY`` is unset.
    concurrency: int
    #: Characters of one text that reach the provider; the rest is cut on the
    #: client, and the stored row records the cut.
    max_chars: int
    #: Characters in one request, at most, where the provider caps the tokens
    #: of a whole request; ``None`` where it caps only the text count.
    max_request_chars: int | None
    #: The environment variables the API key is read from, first set wins.
    #: Empty where no single variable holds the credential (the local model
    #: needs none; Bedrock reads the AWS credential chain).
    key_variables: tuple[str, ...]
    #: The install extra the provider's client comes from, ``None`` when the
    #: default install carries it.
    extra: str | None

    def allows(self, width: int) -> bool:
        """True when the provider can emit vectors ``width`` wide."""
        return width in self.widths

    def widths_text(self) -> str:
        """The widths as an error message names them."""
        if isinstance(self.widths, range):
            return f"a width from {self.widths[0]} to {self.widths[-1]}"
        return f"one of {list(self.widths)}"

    def stamp(self, model: str) -> str:
        """The ``model`` value on every row this provider writes with ``model``."""
        return f"{self.stamp_prefix or ''}{model}"


#: OpenAI and Gemini cap one text at 8,192 tokens. OpenAI refuses a longer one
#: and Gemini cuts it without saying so, so both are cut here first. 24,000
#: characters is 8,192 tokens at 2.9 characters a token, a conservative ratio
#: for transcript text, which packs more tokens into a line than prose does.
#: A text denser than that is
#: still refused by OpenAI, and the adapter then halves it and sends it again.
_EIGHT_K_TOKEN_CHARS = 24_000

_ROWS: tuple[ProviderSpec, ...] = (
    # EmbeddingGemma 2 through ONNX Runtime. The store directory and the model
    # are the full precision variant's; `q4` keeps the directory in
    # :data:`Q4_STORE_DIRNAME`. `ATIF_SQL_GEMMA_BATCH_SIZE` and
    # `ATIF_SQL_GEMMA_MAX_TOKENS` are its own knobs, and it runs one batch at a time.
    ProviderSpec(
        name="gemma",
        kind="local",
        label="EmbeddingGemma 2",
        host="this machine",
        paid=False,
        default_model="google/embeddinggemma-2",
        widths=(768, 512, 256, 128),
        default_width=768,
        store_dirname="embeddings_lance_gemma",
        stamp_prefix=None,
        batch_size=32,
        concurrency=1,
        max_chars=MAX_EMBEDDABLE_CHARS,
        max_request_chars=None,
        key_variables=(),
        extra="local",
    ),
    # Cohere Embed v4 through the global cross-Region inference profile on
    # bedrock-runtime. 96 texts is the model's batch ceiling; 8 batches of 96
    # ran without throttling in testing.
    ProviderSpec(
        name="cohere",
        kind="bedrock",
        label="Cohere Embed v4",
        host="Amazon Bedrock",
        paid=True,
        default_model="global.cohere.embed-v4:0",
        widths=(256, 512, 1024, 1536),
        default_width=1024,
        store_dirname="embeddings_lance",
        stamp_prefix="",
        batch_size=96,
        concurrency=8,
        max_chars=MAX_EMBEDDABLE_CHARS,
        max_request_chars=None,
        key_variables=(),
        extra=None,
    ),
    # https://developers.openai.com/api/docs/guides/embeddings and the
    # embeddings `create` reference: native width 3072, shortened by the
    # `dimensions` parameter; 8,192 tokens a text, 2,048 texts and 300,000
    # tokens a request. 600,000 characters is 300,000 tokens at 2 characters
    # each. 64 texts keeps what one failed request loses small.
    ProviderSpec(
        name="openai",
        kind="api",
        label="OpenAI text-embedding-3",
        host="the OpenAI API",
        paid=True,
        default_model="text-embedding-3-large",
        widths=range(256, 3073),
        default_width=1024,
        store_dirname="embeddings_lance_openai",
        stamp_prefix="openai:",
        batch_size=64,
        concurrency=4,
        max_chars=_EIGHT_K_TOKEN_CHARS,
        max_request_chars=600_000,
        key_variables=("OPENAI_API_KEY",),
        extra=None,
    ),
    # https://aistudio.google.com/docs/embeddings.md: native width 3072,
    # `output_dimensionality` 128 to 3072, normalized at every width; 8,192
    # tokens a text. `batchEmbedContents` takes at most 100 requests a call
    # and answers a 101st with a 400 that says so. The two key variables are
    # the ones the google-genai client reads, in the order it reads them.
    ProviderSpec(
        name="google",
        kind="api",
        label="Gemini Embedding 2",
        host="the Gemini API",
        paid=True,
        default_model="gemini-embedding-2",
        widths=range(128, 3073),
        default_width=768,
        store_dirname="embeddings_lance_google",
        stamp_prefix="google:",
        batch_size=100,
        concurrency=2,
        max_chars=_EIGHT_K_TOKEN_CHARS,
        max_request_chars=None,
        key_variables=("GOOGLE_API_KEY", "GEMINI_API_KEY"),
        extra=None,
    ),
    # https://docs.cohere.com/reference/embed and
    # https://docs.cohere.com/docs/cohere-embed: Embed v5, `output_dimension`
    # one of six widths, 128K tokens a text with `truncate: END`, 96 texts a
    # call, 2,000 inputs a minute. Its own store and stamp, apart from the
    # Bedrock row: nothing shows that the two hosts return the same vectors.
    ProviderSpec(
        name="cohere-api",
        kind="api",
        label="Cohere Embed v5",
        host="the Cohere API",
        paid=True,
        default_model="embed-v5.0-pro",
        widths=(256, 512, 768, 1024, 1536, 2048),
        default_width=1024,
        store_dirname="embeddings_lance_cohere_api",
        stamp_prefix="cohere-api:",
        batch_size=96,
        concurrency=2,
        max_chars=MAX_EMBEDDABLE_CHARS,
        max_request_chars=None,
        key_variables=("CO_API_KEY",),
        extra="cohere",
    ),
)

#: Every provider by name, in the order a list of them is printed.
PROVIDERS: Mapping[str, ProviderSpec] = {row.name: row for row in _ROWS}

#: The providers whose calls bill, in table order.
PAID_PROVIDERS: tuple[Provider, ...] = tuple(row.name for row in _ROWS if row.paid)

#: The store directory of the local model's ``q4`` variant. The ``gemma`` row
#: holds the full precision variant's, the name every local store written
#: through PyTorch already has.
Q4_STORE_DIRNAME = "embeddings_lance_gemma_q4"

#: The store directory each variant of the local model writes.
VARIANT_STORE_DIRNAME: Mapping[str, str] = {
    "fp32": PROVIDERS["gemma"].store_dirname,
    "q4": Q4_STORE_DIRNAME,
}

#: Store directory under the corpus root, per vector space. A key is a
#: provider's name, or ``gemma-q4`` for the local model's second space. The
#: first three keep the order a corpus's stores have always been listed in.
STORE_DIRNAME: Mapping[str, str] = {
    "cohere": PROVIDERS["cohere"].store_dirname,
    "gemma": PROVIDERS["gemma"].store_dirname,
    "gemma-q4": Q4_STORE_DIRNAME,
    **{row.name: row.store_dirname for row in _ROWS if row.kind == "api"},
}

#: The provider behind each :data:`STORE_DIRNAME` key.
STORE_PROVIDER: Mapping[str, Provider] = {
    **{row.name: row.name for row in _ROWS},
    "gemma-q4": "gemma",
}

#: A Cohere embedding model's id on Bedrock, with or without a cross-Region
#: inference profile's prefix: ``global.cohere.embed-v4:0``,
#: ``us.cohere.embed-v4:0``, ``cohere.embed-english-v3``.
_BEDROCK_COHERE_STAMP = re.compile(r"(?:[a-z0-9-]+\.)?cohere\.embed-\S+")


def provider_of_stamp(stamp: str) -> Provider | None:
    """The paid provider that writes rows stamped ``stamp``, or ``None`` for a stamp no row claims.

    A vendor API's rows carry the row's prefix; a Bedrock row carries the
    Cohere model id itself. The local model's stamp depends on which
    repository and revision the settings name, so
    ``atif_embed.infrastructure.settings`` recognizes it before asking here.
    """
    for row in _ROWS:
        if row.stamp_prefix and stamp.startswith(row.stamp_prefix):
            return row.name
    if _BEDROCK_COHERE_STAMP.fullmatch(stamp):
        return "cohere"
    return None


def paid_providers_text() -> str:
    """The paid providers, each with where its calls go: ``cohere on Amazon Bedrock, ...``."""
    return ", ".join(f"{row.name} on {row.host}" for row in _ROWS if row.paid)


def cost_note() -> str:
    """Who bills under each provider, in the words a hint ends with."""
    free = ", ".join(f"{row.name} runs on {row.host}" for row in _ROWS if not row.paid)
    return f"{free} and is free; each of the others calls a paid model: {paid_providers_text()}"


__all__ = [
    "PAID_PROVIDERS",
    "PROVIDERS",
    "Q4_STORE_DIRNAME",
    "STORE_DIRNAME",
    "STORE_PROVIDER",
    "VARIANT_STORE_DIRNAME",
    "Kind",
    "Provider",
    "ProviderSpec",
    "Variant",
    "cost_note",
    "paid_providers_text",
    "provider_of_stamp",
]

# SPDX-License-Identifier: Apache-2.0

"""Which provider embeds a corpus when the environment names none (pure domain rule).

``ATIF_SQL_EMBED_PROVIDER`` and ``ATIF_SQL_GEMMA_VARIANT`` each win when set.
Unset, the corpus's own stores decide, so that nobody starts paying by
upgrading and nobody stops being able to read what they already embedded:

* **Provider.** A corpus that holds a Cohere store keeps ``cohere``, which
  calls a paid model on Amazon Bedrock. Every other corpus, one with no store
  included, gets ``gemma``, which runs on this machine and bills nothing.
* **Variant** of the local model. A corpus that holds a store in the full
  precision space (``fp32``, the space of a local store written through
  PyTorch) keeps ``fp32``. Every other corpus gets ``q4``, the smaller
  download.

A store counts once vectors have been written to it: a directory a dry run
left, and an empty dataset a run that embedded nothing left, decide nothing.
A store that holds vectors and can't be read decides nothing either, and is
never guessed at: the caller is told. This module is the one statement of
the rule; :meth:`atif_embed.infrastructure.settings.EmbedSettings.for_corpus`
looks at the disk and applies it.
"""

from __future__ import annotations

from typing import Literal

#: The embedders a store can be written by.
Provider = Literal["cohere", "gemma"]

#: The weights the local model runs with. The two write different vector
#: spaces, so each has its own store and its own model stamp.
Variant = Literal["fp32", "q4"]

#: What a corpus with no store to go by gets.
NO_STORE_PROVIDER: Provider = "gemma"
NO_STORE_VARIANT: Variant = "q4"


def choose_provider(
    *,
    provider: Provider | None,
    variant: Variant | None,
    cohere_store: bool,
    fp32_store: bool,
) -> tuple[Provider, Variant]:
    """The provider and the local variant for one corpus.

    ``provider`` and ``variant`` are what the environment set, ``None`` for
    unset. ``cohere_store`` and ``fp32_store`` say whether the corpus already
    holds a store Cohere wrote, and one the local model wrote at full
    precision. The variant is returned under either provider; only ``gemma``
    reads it.
    """
    if provider is None:
        provider = "cohere" if cohere_store else NO_STORE_PROVIDER
    if variant is None:
        variant = "fp32" if fp32_store else NO_STORE_VARIANT
    return provider, variant


__all__ = ["NO_STORE_PROVIDER", "NO_STORE_VARIANT", "Provider", "Variant", "choose_provider"]

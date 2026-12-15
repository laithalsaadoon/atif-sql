# SPDX-License-Identifier: Apache-2.0

"""Which provider embeds a corpus when the environment names none (pure domain rule).

``ATIF_SQL_EMBED_PROVIDER`` and ``ATIF_SQL_GEMMA_VARIANT`` each win when set.
Unset, the corpus's own stores decide, so that nobody starts paying by
upgrading and nobody stops being able to read what they already embedded:

* **Provider.** A corpus that holds a store from exactly one paid provider
  keeps that provider, whether or not a local store sits beside it. A corpus
  that holds none, one with no store included, gets ``gemma``, which runs on
  this machine and bills nothing. A corpus that holds stores from two or
  more paid providers is undecided: each of them bills a different account,
  so the caller is told which they are and nothing is guessed. An API key in
  the environment never changes the answer.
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

from typing import TYPE_CHECKING

from atif_embed.domain.errors import EmbeddingProviderUndecided
from atif_embed.domain.provider_table import PAID_PROVIDERS, Provider, Variant, cost_note

if TYPE_CHECKING:
    from collections.abc import Collection

#: What a corpus with no store to go by gets.
NO_STORE_PROVIDER: Provider = "gemma"
NO_STORE_VARIANT: Variant = "q4"


def choose_provider(
    *,
    provider: Provider | None,
    variant: Variant | None,
    paid_stores: Collection[Provider],
    fp32_store: bool,
) -> tuple[Provider, Variant]:
    """The provider and the local variant for one corpus.

    ``provider`` and ``variant`` are what the environment set, ``None`` for
    unset. ``paid_stores`` are the paid providers the corpus already holds a
    store from, and ``fp32_store`` says whether it holds one the local model
    wrote at full precision. The variant is returned under every provider;
    only ``gemma`` reads it.

    Raises
    ------
    EmbeddingProviderUndecided
        ``provider`` is unset and the corpus holds stores from two or more
        paid providers. Its ``candidates`` are those providers.
    """
    if provider is None:
        held: list[Provider] = [name for name in PAID_PROVIDERS if name in paid_stores]
        if len(held) > 1:
            names = ", ".join(held)
            msg = (
                f"this corpus holds embedding stores from more than one paid provider ({names}), "
                "so the embedding provider can't be decided from them"
            )
            hint = (
                f"name the one to use with ATIF_SQL_EMBED_PROVIDER ({names}, or gemma): "
                f"{cost_note()}"
            )
            raise EmbeddingProviderUndecided(msg, hint=hint, candidates=tuple(held))
        provider = held[0] if held else NO_STORE_PROVIDER
    if variant is None:
        variant = "fp32" if fp32_store else NO_STORE_VARIANT
    return provider, variant


__all__ = ["NO_STORE_PROVIDER", "NO_STORE_VARIANT", "Provider", "Variant", "choose_provider"]

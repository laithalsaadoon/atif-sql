# SPDX-License-Identifier: Apache-2.0

"""Drift pin between the two price tables.

atif-converter prices a session's steps from its vendored table
(``model_prices.json``, which becomes ``sessions.total_cost_usd``), and
atif-duck's ``cost_estimate`` macro prices them from ``DEFAULT_PRICING``. The
independence contract keeps each package from importing the other, and
atif-cli may import both, so the pin lives here.

A model the vendored table holds and ``DEFAULT_PRICING`` lacks is a model
whose sessions carry a ``total_cost_usd`` while ``cost_estimate`` counts every
one of their steps as unpriced. No other check sees that: the fixture corpus
names two models, and the oracle in atif-duck's tests lists only what
``DEFAULT_PRICING`` already holds.

What is compared is the bare Claude ids: a name that is ``claude-`` and then
letters, digits and hyphens, which is the form ``cost_estimate``'s join can
match. The vendored table's Bedrock-style ids (``us.anthropic.claude-...``)
and prefixed keys are out of the macro's reach, and they and every id that is
not a Claude one (a ``gpt-`` id a Codex session names) are out of this pin.
"""

from __future__ import annotations

import re

import pytest

from atif_converter.domain import pricing
from atif_duck.domain.catalog import DEFAULT_PRICING

#: A bare Claude id as a transcript names the model: ``claude-fable-5-2``,
#: ``claude-opus-5``, ``claude-mythos-preview``, or a dated snapshot such as
#: ``claude-opus-4-5-20251101``.
_BARE_CLAUDE_ID = re.compile(r"claude-[a-z0-9-]+")

#: The date ``cost_estimate`` strips from a model name before it joins.
_DATE_SUFFIX = re.compile(r"-\d{8}$")

#: Bare Claude ids the converter prices and ``cost_estimate`` leaves unpriced on
#: purpose, each with its reason. ``DEFAULT_PRICING``'s oracle is transcribed from
#: the "Model pricing" table of Anthropic's pricing page, which has no row for
#: Claude Mythos Preview (read 2026-12-22). The rate Anthropic gives for it at
#: anthropic.com/glasswing ($25/$125) is not the vendored table's ($10/$50), so
#: no row could equal both. Its steps are counted in ``unpriced_steps``.
_LEFT_UNPRICED = frozenset({"claude-mythos-preview"})

#: Tokens priced per probe: under every prompt-length threshold in the vendored
#: table (Claude Haiku 5.5 changes rate above 100,000), so the answer is the
#: base rate.
_PROBE_TOKENS = 1_000


def _bare_claude_ids() -> set[str]:
    """Every bare Claude id the vendored table holds, under the name the macro joins on."""
    table = pricing.load_table()
    assert table is not None
    return {_DATE_SUFFIX.sub("", name) for name in table.entries if _BARE_CLAUDE_ID.fullmatch(name)}


def test_the_bare_claude_ids_are_read_from_the_vendored_table() -> None:
    # Three ids a transcript names are read from the vendored table, so a failure
    # in a test after this one is not a table that was never read.
    assert {"claude-fable-5-2", "claude-opus-4-6", "claude-haiku-4-5"} <= _bare_claude_ids()


def test_cost_estimate_prices_every_bare_claude_id_the_converter_prices_but_the_listed() -> None:
    assert set(DEFAULT_PRICING) == _bare_claude_ids() - _LEFT_UNPRICED


def test_an_id_left_unpriced_is_one_the_converter_still_prices() -> None:
    # An exception that names an id the vendored table dropped, or one
    # DEFAULT_PRICING gained, would excuse nothing and should go.
    assert _bare_claude_ids() >= _LEFT_UNPRICED
    assert not _LEFT_UNPRICED & set(DEFAULT_PRICING)


@pytest.mark.parametrize("model", sorted(DEFAULT_PRICING))
def test_cost_estimate_rates_are_the_converter_s_base_rates(model: str) -> None:
    in_rate, out_rate = DEFAULT_PRICING[model]
    priced = pricing.priced_cost_per_token(
        model=model,
        prompt_tokens=_PROBE_TOKENS,
        completion_tokens=_PROBE_TOKENS,
        cache_creation_input_tokens=0,
        cache_read_input_tokens=0,
    )
    assert priced is not None, model
    per_million = 1_000_000 / _PROBE_TOKENS
    assert (priced[0] * per_million, priced[1] * per_million) == pytest.approx(
        (in_rate, out_rate), rel=1e-9
    ), model

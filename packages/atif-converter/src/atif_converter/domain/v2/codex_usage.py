# SPDX-License-Identifier: Apache-2.0

"""One Codex model call's token usage as ATIF v2 step metrics.

A rollout states a call's usage twice: in the ``token_usage_record`` written
when the response ends (``usage``) and in the ``token_count`` event that
follows it (``info.last_token_usage``). Both carry the same six counts.

ATIF v2 counts inclusively: ``input_tokens`` holds the cache reads and the
cache writes, and ``output_tokens`` holds the reasoning tokens. A Codex
usage block comes in two forms for each, and which one a call uses is
decided by the provider the session ran on, so it is read off each block:

* **inclusive**: ``input_tokens`` already holds ``cached_input_tokens`` and
  ``cache_write_input_tokens``, ``output_tokens`` already holds
  ``reasoning_output_tokens``, and ``total_tokens`` is ``input_tokens +
  output_tokens``;
* **exclusive**: ``input_tokens`` is only what was neither read from nor
  written to the cache (often a handful of tokens), or ``output_tokens``
  leaves the reasoning tokens out, and ``total_tokens`` counts what was left
  out beside the two.

A block's input is exclusive when it states cache tokens and either its
``input_tokens`` is smaller than its cache tokens, which no inclusive count
can be, or its ``total_tokens`` is a sum that adds the cache tokens to the
two counts (with or without the reasoning tokens). Its output is exclusive
when it states reasoning tokens and either its ``output_tokens`` is smaller
than them, or its ``total_tokens`` is the sum that adds them to the input as
just read and the output. :func:`normalize_usage` then adds what was left
out, so every call satisfies ``input_tokens >= cache_read_tokens +
cache_write_tokens`` and ``output_tokens >= reasoning_tokens``, and a
session's total is the sum of its calls. A ``total_tokens`` that fits both
readings, because the cache tokens equal the reasoning tokens, is read as
the cache tokens left out.

The price is :mod:`atif_converter.domain.pricing`'s, for the model the call
ran on, looked up as the name is written and then with any ``provider/``
prefix cut. A model the table doesn't price has no cost. Every cost is an
estimate: a rollout states none. Codex's ``token_count.info`` holds the two
usage blocks, ``last_usage_includes_reasoning`` and the context window
(``TokenUsageInfo`` in ``codex-rs/protocol/src/protocol.rs``), so a
``total_cost`` or ``cost_usd`` member there is not Codex's and is not read.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from atif_converter.domain import pricing
from atif_converter.domain.v2 import EXTENSION_NAMESPACE
from atif_converter.domain.v2.events import without_none

#: ``metrics.cost_source`` of a cost the price table gave.
COST_ESTIMATED: Final = "estimated"

#: Members of ``metrics.extensions[EXTENSION_NAMESPACE]``.
#: The usage block's own ``total_tokens``.
METRICS_TOTAL_TOKENS: Final = "total_tokens"
#: The usage block's own ``input_tokens``, kept when it excluded the cache
#: tokens and ``metrics.input_tokens`` is therefore a larger number.
METRICS_REPORTED_INPUT: Final = "reported_input_tokens"
#: The usage block's own ``output_tokens``, kept when it left the reasoning
#: tokens out and ``metrics.output_tokens`` is therefore a larger number.
METRICS_REPORTED_OUTPUT: Final = "reported_output_tokens"
#: Which price data an estimate came from, when a local override priced it.
METRICS_COST_BASIS: Final = "cost_basis"


@dataclass(frozen=True, slots=True)
class CallUsage:
    """One call's token counts, inclusive as ATIF v2 defines them."""

    input_tokens: int
    output_tokens: int
    #: ``None`` when the usage block has no such key, which is not zero.
    cache_read_tokens: int | None
    cache_write_tokens: int | None
    reasoning_tokens: int | None
    #: The block's own ``total_tokens``.
    total_tokens: int | None
    #: The block's own ``input_tokens`` when it excluded the cache tokens.
    reported_input_tokens: int | None
    #: The block's own ``output_tokens`` when it excluded the reasoning tokens.
    reported_output_tokens: int | None = None


def _count(value: Any) -> int:
    """A token count: a non-negative integer, else zero."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _stated(usage: Mapping[str, Any], key: str) -> int | None:
    return _count(usage[key]) if key in usage else None


def normalize_usage(usage: Any) -> CallUsage | None:
    """``usage`` (a ``last_token_usage`` or ``token_usage_record.usage`` block) as inclusive counts.

    ``None`` when ``usage`` is not an object.
    """
    if not isinstance(usage, Mapping):
        return None
    block: Mapping[str, Any] = usage
    reported_input = _count(block.get("input_tokens"))
    output = _count(block.get("output_tokens"))
    cache_read = _stated(block, "cached_input_tokens")
    cache_write = _stated(block, "cache_write_input_tokens")
    reasoning = _stated(block, "reasoning_output_tokens")
    total = block.get("total_tokens")
    total_tokens = total if isinstance(total, int) and not isinstance(total, bool) else None

    cached = (cache_read or 0) + (cache_write or 0)
    reasoned = reasoning or 0
    stated = reported_input + output
    excludes_cache = cached > 0 and (
        reported_input < cached or total_tokens in {stated + cached, stated + cached + reasoned}
    )
    input_tokens = reported_input + cached if excludes_cache else reported_input
    excludes_reasoning = reasoned > 0 and (
        output < reasoned or total_tokens == input_tokens + output + reasoned
    )
    return CallUsage(
        input_tokens=input_tokens,
        output_tokens=output + reasoned if excludes_reasoning else output,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
        reasoning_tokens=reasoning,
        total_tokens=total_tokens,
        reported_input_tokens=reported_input if excludes_cache else None,
        reported_output_tokens=output if excludes_reasoning else None,
    )


def pricing_model_name(model: str | None) -> str | None:
    """The price table's key for ``model``: the name as written, else without its ``provider/`` prefix."""
    if not model:
        return None
    return next(
        (key for key in (model, model.split("/", 1)[-1]) if pricing.has_pricing_entry(key)),
        None,
    )


def estimate_cost(usage: CallUsage, model: str | None) -> float | None:
    """What the call cost in USD by the price table, or ``None`` for a model it doesn't price."""
    key = pricing_model_name(model)
    if key is None:
        return None
    try:
        input_cost, output_cost = pricing.cost_per_token(
            model=key,
            prompt_tokens=usage.input_tokens,
            completion_tokens=usage.output_tokens,
            cache_creation_input_tokens=usage.cache_write_tokens or 0,
            cache_read_input_tokens=usage.cache_read_tokens or 0,
        )
    except pricing.UnpriceableModelError:
        return None
    return float(input_cost + output_cost)


def step_metrics(usage: CallUsage, model: str | None) -> dict[str, Any]:
    """The ``metrics`` of the step one call is: its counts, and its estimated cost when the model has a price."""
    cost = estimate_cost(usage, model)
    ours = without_none(
        {
            METRICS_TOTAL_TOKENS: usage.total_tokens,
            METRICS_REPORTED_INPUT: usage.reported_input_tokens,
            METRICS_REPORTED_OUTPUT: usage.reported_output_tokens,
            METRICS_COST_BASIS: (
                pricing.COST_SOURCE_WITH_OVERRIDES
                if cost is not None and pricing.is_local_override(pricing_model_name(model))
                else None
            ),
        }
    )
    metrics: dict[str, Any] = {
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
    }
    metrics.update(
        {
            key: value
            for key, value in (
                ("cache_read_tokens", usage.cache_read_tokens),
                ("cache_write_tokens", usage.cache_write_tokens),
                ("reasoning_tokens", usage.reasoning_tokens),
            )
            if value is not None
        }
    )
    if cost is not None:
        metrics["cost_usd"] = cost
        metrics["cost_source"] = COST_ESTIMATED
    if ours:
        metrics["extensions"] = {EXTENSION_NAMESPACE: ours}
    return metrics


__all__ = [
    "COST_ESTIMATED",
    "METRICS_COST_BASIS",
    "METRICS_REPORTED_INPUT",
    "METRICS_REPORTED_OUTPUT",
    "METRICS_TOTAL_TOKENS",
    "CallUsage",
    "estimate_cost",
    "normalize_usage",
    "pricing_model_name",
    "step_metrics",
]

# SPDX-License-Identifier: Apache-2.0

"""The converter's pricing POLICY and the vendored table, with no litellm installed.

``test_pricing_identity.py`` holds :func:`pricing.fast_cost_per_token` to
litellm bit for bit where litellm is available (a dev dependency), including
litellm's ``(0.0, 0.0)`` for a Claude id it doesn't know. These tests run
everywhere and pin what the converter does with that answer: an unpriced model
makes the session estimate ``None`` instead of $0, the local overrides price the
current models litellm lacks, frozen values pin the arithmetic, and
pricing never imports litellm.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from atif_converter.domain import pricing
from atif_converter.domain.claude_code_conversion import convert_claude_code_records

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "update_prices.py"

#: (model, (prompt, completion, cache_creation, cache_read), tier, expected), captured
#: from ``litellm.cost_per_token`` 1.100.1 on 2026-09-27, apart from the two gpt-5.5
#: priority rows, re-captured from 1.102.0 on 2026-09-28 after upstream raised those
#: rates, and the eight gpt-5.1-codex and gpt-5.5 rows, re-captured from 1.103.2 on
#: 2026-10-08 once litellm billed cache writes at the input rate for a model with no
#: cache-creation rate, and the two gpt-5.1-codex priority rows, re-captured from
#: 1.104.2 on 2026-10-15 after upstream dropped that model's priority rates, so a
#: priority request bills at the standard rates. They hold the arithmetic still when
#: litellm isn't installed to compare against.
FROZEN_PRICES: list[tuple[str, tuple[int, int, int, int], str, tuple[float, float]]] = [
    ("claude-opus-5", (1234, 567, 8901, 23456), "standard", (0.06735925, 0.014175)),
    ("claude-opus-5", (238085, 12582, 214679, 238085), "standard", (1.46078625, 0.31455)),
    ("claude-sonnet-5", (1234, 567, 8901, 23456), "standard", (0.0269437, 0.0056700000000000006)),
    (
        "claude-sonnet-5",
        (238085, 12582, 214679, 238085),
        "standard",
        (0.5843145000000001, 0.12582000000000002),
    ),
    (
        "claude-haiku-4-5-20251001",
        (1234, 567, 8901, 23456),
        "standard",
        (0.01347185, 0.0028350000000000003),
    ),
    (
        "claude-haiku-4-5-20251001",
        (238085, 12582, 214679, 238085),
        "standard",
        (0.29215725000000003, 0.06291000000000001),
    ),
    ("claude-opus-4-8", (1234, 567, 8901, 23456), "standard", (0.06735925, 0.014175)),
    ("claude-opus-4-8", (238085, 12582, 214679, 238085), "standard", (1.46078625, 0.31455)),
    (
        "global.anthropic.claude-opus-4-7",
        (1234, 567, 8901, 23456),
        "standard",
        (0.06735925, 0.014175),
    ),
    (
        "global.anthropic.claude-opus-4-7",
        (238085, 12582, 214679, 238085),
        "standard",
        (1.46078625, 0.31455),
    ),
    ("gpt-5.6-sol", (1234, 567, 8901, 23456), "standard", (0.0538874, 0.011340000000000001)),
    ("gpt-5.6-sol", (1234, 567, 8901, 23456), "priority", (0.1077748, 0.022680000000000002)),
    (
        "gpt-5.6-sol",
        (238085, 12582, 214679, 238085),
        "standard",
        (1.1686290000000001, 0.25164000000000003),
    ),
    (
        "gpt-5.6-sol",
        (238085, 12582, 214679, 238085),
        "priority",
        (2.3372580000000003, 0.5032800000000001),
    ),
    (
        "global.openai.gpt-5.6-sol",
        (1234, 567, 8901, 23456),
        "standard",
        (0.0538874, 0.011340000000000001),
    ),
    (
        "global.openai.gpt-5.6-sol",
        (1234, 567, 8901, 23456),
        "priority",
        (0.0538874, 0.011340000000000001),
    ),
    (
        "global.openai.gpt-5.6-sol",
        (238085, 12582, 214679, 238085),
        "standard",
        (1.1686290000000001, 0.25164000000000003),
    ),
    (
        "global.openai.gpt-5.6-sol",
        (238085, 12582, 214679, 238085),
        "priority",
        (1.1686290000000001, 0.25164000000000003),
    ),
    (
        "gpt-5.1-codex",
        (1234, 567, 8901, 23456),
        "standard",
        (0.014058250000000001, 0.0056700000000000006),
    ),
    (
        "gpt-5.1-codex",
        (1234, 567, 8901, 23456),
        "priority",
        (0.014058250000000001, 0.0056700000000000006),
    ),
    (
        "gpt-5.1-codex",
        (238085, 12582, 214679, 238085),
        "standard",
        (0.298109375, 0.12582000000000002),
    ),
    (
        "gpt-5.1-codex",
        (238085, 12582, 214679, 238085),
        "priority",
        (0.298109375, 0.12582000000000002),
    ),
    ("gpt-5.5", (1234, 567, 8901, 23456), "standard", (0.056233000000000005, 0.01701)),
    ("gpt-5.5", (1234, 567, 8901, 23456), "priority", (0.1405825, 0.04252499999999999)),
    ("gpt-5.5", (238085, 12582, 214679, 238085), "standard", (1.1924375, 0.37746)),
    ("gpt-5.5", (238085, 12582, 214679, 238085), "priority", (2.98109375, 0.9436499999999999)),
]

#: (model, (prompt, completion, cache_creation, cache_read), tier, (5-minute writes,
#: 1-hour writes), expected), captured from ``litellm.cost_per_token`` 1.112.0 on
#: 2026-12-09 with the split passed as ``cache_creation_token_details`` on a ``Usage``
#: object. They hold the per-lifetime cache-write arithmetic still without litellm:
#: both lifetimes, 1-hour writes above the 100k and 200k thresholds that have a rate
#: of their own, writes the split leaves unattributed, and a model with no 1-hour rate.
FROZEN_SPLIT_PRICES: list[
    tuple[str, tuple[int, int, int, int], str, tuple[int | None, int | None], tuple[float, float]]
] = [
    (
        "claude-fable-5-2",
        (1234, 567, 8901, 23456),
        "standard",
        (901, 8000),
        (0.1417012, 0.022680000000000002),
    ),
    (
        "claude-fable-5-2",
        (238085, 12582, 214679, 238085),
        "standard",
        (0, 214679),
        (3.4824809999999995, 0.5032800000000001),
    ),
    (
        "claude-opus-5-5",
        (1234, 567, 8901, 23456),
        "standard",
        (None, 4450),
        (0.0625462, 0.011340000000000001),
    ),
    (
        "claude-haiku-5-5",
        (238085, 12582, 214679, 238085),
        "standard",
        (0, 214679),
        (0.22658324999999999, 0.031455000000000004),
    ),
    (
        "claude-sonnet-4-5-20250929-v1:0",
        (238085, 12582, 214679, 238085),
        "standard",
        (14679, 200000),
        (2.6529434999999997, 0.28309500000000004),
    ),
    ("gpt-5.5", (1234, 567, 8901, 23456), "priority", (0, 8901), (0.1405825, 0.04252499999999999)),
]

UNKNOWN_CLAUDE = "claude-newfamily-7"

#: A model no table prices, given a local override by :func:`overridden_table`.
OVERRIDDEN_CLAUDE = "claude-newfamily-9"


@pytest.fixture
def overridden_table(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[str]:
    """The vendored table plus one local override at $4 / $20 per MTok; yields its model.

    The committed table carries an override only while upstream lacks a current model,
    so the override path is pinned against an entry shaped the way
    ``scripts/update_prices.py`` writes one.
    """
    document = json.loads(pricing.TABLE_PATH.read_text(encoding="utf-8"))
    document["models"][OVERRIDDEN_CLAUDE] = {
        "litellm_provider": "anthropic",
        "mode": "chat",
        "input_cost_per_token": 4e-06,
        "output_cost_per_token": 2e-05,
        "cache_creation_input_token_cost": 5e-06,
        "cache_read_input_token_cost": 2e-07,
        pricing.OVERRIDE_MARKER: {
            "checked": "2026-10-15",
            "sources": ["https://platform.claude.com/docs/en/about-claude/pricing"],
        },
    }
    path = tmp_path / pricing.TABLE_FILENAME
    path.write_text(json.dumps(document), encoding="utf-8")
    pricing.load_table.cache_clear()
    monkeypatch.setattr(pricing, "TABLE_PATH", path)
    try:
        yield OVERRIDDEN_CLAUDE
    finally:
        pricing.load_table.cache_clear()


#: USD per million tokens (input, output, cache read, 5-minute cache write, 1-hour cache
#: write) for the Amazon Bedrock inference profiles of Claude Opus 5.6 and Sonnet 5.6: the
#: `*_global_standard` and `*_standard` rows of the AWS Price List offer
#: AmazonBedrockFoundationModels, for us-east-1, for ap-south-1 (the `in.` profile) and for
#: us-gov-east-1 and us-gov-west-1 (the `us-gov.` profile); all four offers carry
#: publicationDate 2026-12-22T18:22:39Z.
_BEDROCK_5_6_PER_MILLION: dict[str, tuple[float, float, float, float, float]] = {
    "global.anthropic.claude-opus-5-6": (4.0, 20.0, 0.2, 5.0, 8.0),
    "us.anthropic.claude-opus-5-6": (4.4, 22.0, 0.22, 5.5, 8.8),
    "global.anthropic.claude-sonnet-5-6": (2.0, 10.0, 0.1, 2.5, 4.0),
    "us.anthropic.claude-sonnet-5-6": (2.2, 11.0, 0.11, 2.75, 4.4),
    "in.anthropic.claude-sonnet-5-6": (2.2, 11.0, 0.11, 2.75, 4.4),
    "us-gov.anthropic.claude-opus-5-6": (4.8, 24.0, 0.24, 6.0, 9.6),
    "us-gov.anthropic.claude-sonnet-5-6": (2.4, 12.0, 0.12, 3.0, 4.8),
}


def _price(model: str, shape: tuple[int, int, int, int] = (1000, 1000, 0, 0)) -> Any:
    prompt, completion, creation, read = shape
    return pricing.priced_cost_per_token(
        model=model,
        prompt_tokens=prompt,
        completion_tokens=completion,
        cache_creation_input_tokens=creation,
        cache_read_input_tokens=read,
        service_tier="standard",
    )


def _assistant(
    uuid: str, ts: str, model: str, *, msg_id: str, usage: dict[str, Any] | None = None
) -> dict[str, Any]:
    return {
        "type": "assistant",
        "uuid": uuid,
        "sessionId": "s1",
        "timestamp": f"2026-09-27T00:00:{ts}Z",
        "message": {
            "id": msg_id,
            "role": "assistant",
            "model": model,
            "content": [{"type": "text", "text": "ok"}],
            "usage": usage or {"input_tokens": 1000, "output_tokens": 1000},
        },
    }


def _user(uuid: str, ts: str) -> dict[str, Any]:
    return {
        "type": "user",
        "uuid": uuid,
        "sessionId": "s1",
        "timestamp": f"2026-09-27T00:00:{ts}Z",
        "message": {"role": "user", "content": "go"},
    }


def _final(records: list[dict[str, Any]]) -> dict[str, Any]:
    trajectory = convert_claude_code_records(records)
    assert trajectory is not None
    dumped = trajectory.model_dump(mode="json", exclude_none=True)
    return dumped["final_metrics"]


def _agent_step_metrics(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    trajectory = convert_claude_code_records(records)
    assert trajectory is not None
    dumped = trajectory.model_dump(mode="json", exclude_none=True)
    return [step["metrics"] for step in dumped["steps"] if step["source"] == "agent"]


class TestStepCosts:
    """harbor 0.23.0 prices every step; the policy decides what an unpriced one says."""

    def test_a_priced_step_carries_its_cost_and_label(self) -> None:
        records = [_user("u1", "01"), _assistant("a1", "02", "claude-opus-5", msg_id="m1")]
        (metrics,) = _agent_step_metrics(records)
        prompt_cost, completion_cost = _price("claude-opus-5")
        assert metrics["cost_usd"] == prompt_cost + completion_cost
        assert metrics["extra"]["cost_source"] == pricing.COST_SOURCE_LITELLM
        assert _final(records)["total_cost_usd"] == metrics["cost_usd"]

    def test_an_unpriced_step_carries_neither(self) -> None:
        metrics = _agent_step_metrics(
            [
                _user("u1", "01"),
                _assistant("a1", "02", "claude-haiku-4-5-20251001", msg_id="m1"),
                _assistant("a2", "03", UNKNOWN_CLAUDE, msg_id="m2"),
            ]
        )
        priced, unpriced = metrics
        assert priced["cost_usd"] > 0
        assert "cost_usd" not in unpriced
        assert "cost_source" not in (unpriced.get("extra") or {})

    def test_an_override_priced_step_is_labeled(self, overridden_table: str) -> None:
        (metrics,) = _agent_step_metrics(
            [_user("u1", "01"), _assistant("a1", "02", overridden_table, msg_id="m1")]
        )
        assert metrics["cost_usd"] == pytest.approx(0.004 + 0.02)
        assert metrics["extra"]["cost_source"] == pricing.COST_SOURCE_WITH_OVERRIDES

    def test_a_fable_5_2_step_is_priced(self) -> None:
        """litellm prices claude-fable-5-2 from v1.111.1: $8 / $40 per MTok."""
        records = [_user("u1", "01"), _assistant("a1", "02", "claude-fable-5-2", msg_id="m1")]
        (metrics,) = _agent_step_metrics(records)
        assert not pricing.is_local_override("claude-fable-5-2")
        # 1,000 input tokens and 1,000 output tokens.
        assert metrics["cost_usd"] == pytest.approx(0.008 + 0.04)
        assert metrics["extra"]["cost_source"] == pricing.COST_SOURCE_LITELLM
        final = _final(records)
        assert final["total_cost_usd"] == metrics["cost_usd"]
        assert final["extra"]["cost_source"] == pricing.COST_SOURCE_LITELLM


#: A Claude model whose table entry carries both cache-write rates.
SPLIT_MODEL = "claude-fable-5-2"
CACHE_WRITES = 1_000_000


def _write_rates(model: str) -> tuple[float, float | None]:
    """The table's (base, 1-hour) cache-write rates for ``model``."""
    table = pricing.load_table()
    assert table is not None
    entry = table.entries[model]
    base = entry["cache_creation_input_token_cost"]
    one_hour = entry.get("cache_creation_input_token_cost_above_1hr")
    assert isinstance(base, float)
    assert one_hour is None or isinstance(one_hour, float)
    return base, one_hour


def _write_only_step_cost(model: str, cache_creation: object = None) -> float:
    """``cost_usd`` of a step that is ``CACHE_WRITES`` cache-write tokens and nothing else.

    ``cache_creation`` is the step's ``usage.cache_creation`` block, left out when ``None``.
    """
    usage: dict[str, Any] = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_creation_input_tokens": CACHE_WRITES,
    }
    if cache_creation is not None:
        usage["cache_creation"] = cache_creation
    (metrics,) = _agent_step_metrics(
        [_user("u1", "01"), _assistant("a1", "02", model, msg_id="m1", usage=usage)]
    )
    cost = metrics["cost_usd"]
    assert isinstance(cost, float)
    return cost


class TestCacheWriteLifetimes:
    """A 1-hour cache write bills at the table's 1-hour rate; every other write at the base rate."""

    def test_one_hour_writes_cost_more_by_the_tables_ratio(self) -> None:
        base, one_hour = _write_rates(SPLIT_MODEL)
        assert one_hour is not None
        assert one_hour > base
        at_5m = _write_only_step_cost(
            SPLIT_MODEL,
            {"ephemeral_5m_input_tokens": CACHE_WRITES, "ephemeral_1h_input_tokens": 0},
        )
        at_1h = _write_only_step_cost(
            SPLIT_MODEL,
            {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": CACHE_WRITES},
        )
        assert at_5m == pytest.approx(CACHE_WRITES * base)
        assert at_1h == pytest.approx(CACHE_WRITES * one_hour)
        assert at_1h / at_5m == pytest.approx(one_hour / base)

    def test_a_mixed_split_bills_each_lifetime_at_its_rate(self) -> None:
        base, one_hour = _write_rates(SPLIT_MODEL)
        assert one_hour is not None
        cost = _write_only_step_cost(
            SPLIT_MODEL,
            {"ephemeral_5m_input_tokens": 250_000, "ephemeral_1h_input_tokens": 750_000},
        )
        assert cost == pytest.approx(250_000 * base + 750_000 * one_hour)

    def test_the_session_total_carries_the_one_hour_rate(self) -> None:
        _, one_hour = _write_rates(SPLIT_MODEL)
        assert one_hour is not None
        usage = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_creation_input_tokens": CACHE_WRITES,
            "cache_creation": {"ephemeral_1h_input_tokens": CACHE_WRITES},
        }
        final = _final(
            [_user("u1", "01"), _assistant("a1", "02", SPLIT_MODEL, msg_id="m1", usage=usage)]
        )
        assert final["total_cost_usd"] == pytest.approx(CACHE_WRITES * one_hour)

    def test_a_step_without_a_split_bills_the_base_rate(self) -> None:
        base, _ = _write_rates(SPLIT_MODEL)
        assert _write_only_step_cost(SPLIT_MODEL) == pytest.approx(CACHE_WRITES * base)

    def test_writes_the_split_does_not_cover_bill_at_the_base_rate(self) -> None:
        base, one_hour = _write_rates(SPLIT_MODEL)
        assert one_hour is not None
        cost = _write_only_step_cost(SPLIT_MODEL, {"ephemeral_1h_input_tokens": 400_000})
        assert cost == pytest.approx(600_000 * base + 400_000 * one_hour)

    def test_a_model_without_a_one_hour_rate_bills_the_base_rate(
        self, overridden_table: str
    ) -> None:
        base, one_hour = _write_rates(overridden_table)
        assert one_hour is None
        cost = _write_only_step_cost(
            overridden_table,
            {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": CACHE_WRITES},
        )
        assert cost == pytest.approx(CACHE_WRITES * base)

    @pytest.mark.parametrize(
        "cache_creation",
        [
            "1h",
            {"ephemeral_1h_input_tokens": "many"},
            {"ephemeral_1h_input_tokens": 1.5},
            {"ephemeral_1h_input_tokens": None},
            {},
        ],
    )
    def test_a_split_that_names_no_count_bills_the_base_rate(self, cache_creation: object) -> None:
        base, _ = _write_rates(SPLIT_MODEL)
        cost = _write_only_step_cost(SPLIT_MODEL, cache_creation)
        assert cost == pytest.approx(CACHE_WRITES * base)

    def test_the_split_reaches_every_pricing_entry_point(self) -> None:
        split = pricing.CacheCreationSplit(
            ephemeral_5m_input_tokens=901, ephemeral_1h_input_tokens=8000
        )
        call: dict[str, Any] = {
            "model": SPLIT_MODEL,
            "prompt_tokens": 1234,
            "completion_tokens": 567,
            "cache_creation_input_tokens": 8901,
            "cache_read_input_tokens": 23456,
            "service_tier": "standard",
        }
        unsplit = pricing.cost_per_token(**call)
        priced = pricing.cost_per_token(**call, cache_creation_split=split)
        assert priced[0] > unsplit[0]
        assert priced[1] == unsplit[1]
        assert pricing.fast_cost_per_token(**call, cache_creation_split=split) == priced
        assert pricing.priced_cost_per_token(**call, cache_creation_split=split) == priced


class TestUnpricedIsNone:
    def test_fast_path_still_says_zero_but_the_policy_says_unpriced(self) -> None:
        assert pricing.fast_cost_per_token(
            model=UNKNOWN_CLAUDE,
            prompt_tokens=1000,
            completion_tokens=1000,
            cache_creation_input_tokens=0,
            cache_read_input_tokens=0,
        ) == (0.0, 0.0)
        assert _price(UNKNOWN_CLAUDE) is None

    def test_a_priced_model_is_exactly_the_litellm_price(self) -> None:
        shape = (1234, 567, 8901, 23456)
        expected = pricing.cost_per_token(
            model="claude-opus-5",
            prompt_tokens=shape[0],
            completion_tokens=shape[1],
            cache_creation_input_tokens=shape[2],
            cache_read_input_tokens=shape[3],
            service_tier="standard",
        )
        assert _price("claude-opus-5", shape) == expected

    def test_a_model_nobody_prices_is_none(self) -> None:
        assert _price("totally-unknown-model") is None
        assert _price("openai/gpt-5.1-codex") is None  # a provider prefix is not priced
        with pytest.raises(pricing.UnpriceableModelError):
            pricing.cost_per_token(
                model="totally-unknown-model",
                prompt_tokens=1,
                completion_tokens=1,
                cache_creation_input_tokens=0,
                cache_read_input_tokens=0,
            )

    def test_session_of_an_unpriced_model_has_no_total(self) -> None:
        final = _final([_user("u1", "01"), _assistant("a1", "02", UNKNOWN_CLAUDE, msg_id="m1")])
        assert "total_cost_usd" not in final
        assert "cost_source" not in (final.get("extra") or {})

    def test_one_unpriced_step_makes_a_mixed_session_unpriced(self) -> None:
        """A priced haiku step beside an unpriced one is a partial sum, so it isn't reported."""
        final = _final(
            [
                _user("u1", "01"),
                _assistant("a1", "02", "claude-haiku-4-5-20251001", msg_id="m1"),
                _assistant("a2", "03", UNKNOWN_CLAUDE, msg_id="m2"),
            ]
        )
        assert "total_cost_usd" not in final


class TestLocalOverrides:
    def test_opus_5_5_is_priced_from_its_published_rates(self) -> None:
        # Upstream prices it since litellm v1.104.0, so its override retired; the
        # published rates are unchanged: $4 / $20 per MTok, cache read $0.20, 5m cache
        # write $5.
        assert not pricing.is_local_override("claude-opus-5-5")
        prompt_cost, completion_cost = _price("claude-opus-5-5", (1_000_000, 1_000_000, 0, 0))
        assert prompt_cost == pytest.approx(4.0)
        assert completion_cost == pytest.approx(20.0)
        cached = _price("claude-opus-5-5", (3_000_000, 0, 1_000_000, 1_000_000))
        # 1M uncached input at $4 + 1M cache read at $0.20 + 1M cache write at $5.
        assert cached[0] == pytest.approx(4.0 + 0.2 + 5.0)

    def test_fable_5_1_is_priced_from_its_published_rates(self) -> None:
        # Upstream prices it since litellm v1.102.0, so its override retired; the
        # published rates are unchanged.
        assert not pricing.is_local_override("claude-fable-5-1")
        prompt_cost, completion_cost = _price("claude-fable-5-1", (1_000_000, 1_000_000, 0, 0))
        assert prompt_cost == pytest.approx(10.0)
        assert completion_cost == pytest.approx(50.0)
        cached = _price("claude-fable-5-1", (1_000_000, 0, 0, 1_000_000))
        assert cached[0] == pytest.approx(0.25)

    def test_override_priced_session_is_labeled(self, overridden_table: str) -> None:
        final = _final([_user("u1", "01"), _assistant("a1", "02", overridden_table, msg_id="m1")])
        assert final["total_cost_usd"] == pytest.approx(0.004 + 0.02)
        assert final["extra"]["cost_source"] == pricing.COST_SOURCE_WITH_OVERRIDES

    def test_table_priced_session_keeps_the_litellm_label(self) -> None:
        final = _final([_user("u1", "01"), _assistant("a1", "02", "claude-opus-5", msg_id="m1")])
        assert final["extra"]["cost_source"] == pricing.COST_SOURCE_LITELLM

    def test_overrides_carry_every_rate_the_arithmetic_reads(self) -> None:
        table = pricing.load_table()
        assert table is not None
        assert pricing.override_models() == set(_load_script().OVERRIDES)
        for model in pricing.override_models():
            entry = table.entries[model]
            for key in (
                "input_cost_per_token",
                "output_cost_per_token",
                "cache_creation_input_token_cost",
                "cache_read_input_token_cost",
            ):
                assert isinstance(entry.get(key), float), (model, key)
            assert entry["output_cost_per_token"] > entry["input_cost_per_token"]
            assert entry["cache_read_input_token_cost"] < entry["input_cost_per_token"]
            sources = entry[pricing.OVERRIDE_MARKER]["sources"]
            assert sources, model
            assert all(url.startswith("https://") for url in sources), model

    @pytest.mark.parametrize(
        ("shape", "expected"),
        [
            # $8 input, $0.40 cached input and $40 output per million tokens.
            ((1234, 567, 0, 234), (0.0080936, 0.022680000000000002)),
            # Above 272k prompt tokens: $16, $0.80 and $60.
            ((300000, 2000, 0, 100000), (3.28, 0.12000000000000001)),
        ],
    )
    def test_the_codex_default_model_is_priced_at_its_published_rates(
        self, shape: tuple[int, int, int, int], expected: tuple[float, float]
    ) -> None:
        # Codex defaults to gpt-6.3-astra from 0.177.3; an override prices it until the
        # table is cut from a litellm release that does. Each expected value is the
        # published rate times the count.
        prompt, completion, creation, read = shape
        assert pricing.is_local_override("gpt-6.3-astra")
        assert (
            pricing.cost_per_token(
                model="gpt-6.3-astra",
                prompt_tokens=prompt,
                completion_tokens=completion,
                cache_creation_input_tokens=creation,
                cache_read_input_tokens=read,
            )
            == expected
        )

    @pytest.mark.parametrize(
        ("model", "per_million"),
        [
            # Input, output, cache read, 5-minute cache write, 1-hour cache write, in USD.
            ("claude-opus-5-6", (4.0, 20.0, 0.2, 5.0, 8.0)),
            ("claude-sonnet-5-6", (2.0, 10.0, 0.1, 2.5, 4.0)),
        ],
    )
    def test_the_claude_code_default_models_are_priced_at_their_published_rates(
        self, model: str, per_million: tuple[float, float, float, float, float]
    ) -> None:
        # Claude Code defaults to these two from 2.1.354; an override prices each until a
        # litellm release does.
        prompt_rate, completion_rate, read_rate, write_rate, hour_write_rate = per_million
        assert pricing.is_local_override(model)
        prompt_cost, completion_cost = _price(model, (1_000_000, 1_000_000, 0, 0))
        assert prompt_cost == pytest.approx(prompt_rate)
        assert completion_cost == pytest.approx(completion_rate)
        cached = _price(model, (3_000_000, 0, 1_000_000, 1_000_000))
        assert cached[0] == pytest.approx(prompt_rate + read_rate + write_rate)
        table = pricing.load_table()
        assert table is not None
        entry = table.entries[model]
        assert entry["cache_creation_input_token_cost_above_1hr"] * 1e6 == pytest.approx(
            hour_write_rate
        )

    @pytest.mark.parametrize(
        ("model", "total"),
        [("claude-opus-5-6", 0.004 + 0.02), ("claude-sonnet-5-6", 0.002 + 0.01)],
    )
    def test_a_session_on_a_claude_code_default_model_has_a_labeled_cost(
        self, model: str, total: float
    ) -> None:
        # A session a release writes with no model configured: 1,000 prompt and 1,000
        # completion tokens. Before the override the step had no cost and the session
        # no total.
        records = [_user("u1", "01"), _assistant("a1", "02", model, msg_id="m1")]
        (metrics,) = _agent_step_metrics(records)
        assert metrics["cost_usd"] == pytest.approx(total)
        assert metrics["extra"]["cost_source"] == pricing.COST_SOURCE_WITH_OVERRIDES
        final = _final(records)
        assert final["total_cost_usd"] == pytest.approx(total)
        assert final["extra"]["cost_source"] == pricing.COST_SOURCE_WITH_OVERRIDES

    @pytest.mark.parametrize(("model", "per_million"), sorted(_BEDROCK_5_6_PER_MILLION.items()))
    def test_the_bedrock_profiles_of_the_claude_code_default_models_are_priced_at_aws_rates(
        self, model: str, per_million: tuple[float, float, float, float, float]
    ) -> None:
        # An override prices each profile id until a litellm release does.
        prompt_rate, completion_rate, read_rate, write_rate, hour_write_rate = per_million
        assert pricing.is_local_override(model)
        prompt_cost, completion_cost = _price(model, (1_000_000, 1_000_000, 0, 0))
        assert prompt_cost == pytest.approx(prompt_rate)
        assert completion_cost == pytest.approx(completion_rate)
        cached = _price(model, (3_000_000, 0, 1_000_000, 1_000_000))
        assert cached[0] == pytest.approx(prompt_rate + read_rate + write_rate)
        # A write the usage block says lives an hour bills the 1-hour rate, through the arithmetic.
        hour = pricing.priced_cost_per_token(
            model=model,
            prompt_tokens=1_000_000,
            completion_tokens=0,
            cache_creation_input_tokens=1_000_000,
            cache_read_input_tokens=0,
            service_tier="standard",
            cache_creation_split=pricing.CacheCreationSplit(
                ephemeral_5m_input_tokens=0, ephemeral_1h_input_tokens=1_000_000
            ),
        )
        assert hour is not None
        assert hour[0] == pytest.approx(hour_write_rate)

    @pytest.mark.parametrize(("model", "per_million"), sorted(_BEDROCK_5_6_PER_MILLION.items()))
    def test_a_session_on_a_bedrock_profile_of_a_default_model_has_a_labeled_cost(
        self, model: str, per_million: tuple[float, float, float, float, float]
    ) -> None:
        # 1,000 prompt and 1,000 completion tokens: the step and the session total both gain
        # the cost, each labeled as priced from a local override.
        total = (per_million[0] + per_million[1]) / 1_000
        records = [_user("u1", "01"), _assistant("a1", "02", model, msg_id="m1")]
        (metrics,) = _agent_step_metrics(records)
        assert metrics["cost_usd"] == pytest.approx(total)
        assert metrics["extra"]["cost_source"] == pricing.COST_SOURCE_WITH_OVERRIDES
        final = _final(records)
        assert final["total_cost_usd"] == pytest.approx(total)
        assert final["extra"]["cost_source"] == pricing.COST_SOURCE_WITH_OVERRIDES

    @pytest.mark.parametrize("model", ["anthropic.claude-opus-5-6", "anthropic.claude-sonnet-5-6"])
    def test_the_bedrock_ids_that_name_no_profile_stay_unpriced(self, model: str) -> None:
        # A profile-less id names no profile, and the profiles differ in price. Unknown is
        # no cost, never $0.
        records = [_user("u1", "01"), _assistant("a1", "02", model, msg_id="m1")]
        (metrics,) = _agent_step_metrics(records)
        assert "cost_usd" not in metrics or metrics["cost_usd"] is None
        assert "total_cost_usd" not in _final(records)


class TestFrozenPrices:
    @pytest.mark.parametrize(("model", "shape", "tier", "expected"), FROZEN_PRICES)
    def test_frozen_value(
        self,
        model: str,
        shape: tuple[int, int, int, int],
        tier: str,
        expected: tuple[float, float],
    ) -> None:
        prompt, completion, creation, read = shape
        assert (
            pricing.cost_per_token(
                model=model,
                prompt_tokens=prompt,
                completion_tokens=completion,
                cache_creation_input_tokens=creation,
                cache_read_input_tokens=read,
                service_tier=tier,
            )
            == expected
        )

    @pytest.mark.parametrize(("model", "shape", "tier", "split", "expected"), FROZEN_SPLIT_PRICES)
    def test_frozen_value_with_a_cache_write_split(
        self,
        model: str,
        shape: tuple[int, int, int, int],
        tier: str,
        split: tuple[int | None, int | None],
        expected: tuple[float, float],
    ) -> None:
        prompt, completion, creation, read = shape
        assert (
            pricing.cost_per_token(
                model=model,
                prompt_tokens=prompt,
                completion_tokens=completion,
                cache_creation_input_tokens=creation,
                cache_read_input_tokens=read,
                service_tier=tier,
                cache_creation_split=pricing.CacheCreationSplit(
                    ephemeral_5m_input_tokens=split[0], ephemeral_1h_input_tokens=split[1]
                ),
            )
            == expected
        )


class TestVendoredTable:
    def test_the_table_ships_beside_the_module_with_its_license(self) -> None:
        document = json.loads(pricing.TABLE_PATH.read_text(encoding="utf-8"))
        meta = document["meta"]
        assert meta["license"] == "MIT"
        assert "Copyright (c) 2023 Berri AI" in meta["license_text"]
        assert meta["source"].startswith("https://github.com/BerriAI/litellm/")
        table = pricing.load_table()
        assert table is not None
        assert meta["ref"] == table.source_ref
        assert len(meta["sha256"]) == 64

    def test_every_entry_is_a_covered_text_model(self) -> None:
        table = pricing.load_table()
        assert table is not None
        for key, entry in table.entries.items():
            assert entry["litellm_provider"] in {
                "anthropic",
                "openai",
                "bedrock",
                "bedrock_converse",
            }, key
            assert entry["mode"] in {"chat", "responses", "completion"}, key

    def test_pricing_never_imports_litellm(self) -> None:
        """A fresh interpreter with litellm made unimportable prices a corpus model."""
        code = (
            "import sys\n"
            "sys.modules['litellm'] = None\n"
            "from atif_converter.domain import pricing\n"
            "cost = pricing.cost_per_token(model='claude-opus-5', prompt_tokens=1234, "
            "completion_tokens=567, cache_creation_input_tokens=8901, "
            "cache_read_input_tokens=23456, service_tier='standard')\n"
            "print(cost)\n"
        )
        out = subprocess.run(  # noqa: S603, fixed interpreter and code string
            [sys.executable, "-c", code], check=True, capture_output=True, text=True
        )
        assert out.stdout.strip() == "(0.06735925, 0.014175)"

    def test_an_unreadable_table_leaves_costs_unpriced(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        pricing.load_table.cache_clear()
        monkeypatch.setattr(pricing, "TABLE_PATH", tmp_path / "missing.json")
        try:
            assert pricing.load_table() is None
            assert _price("claude-opus-5") is None
            assert pricing.has_pricing_entry("gpt-5.5") is False
            assert pricing.cost_source_label(["claude-opus-5-5"]) == pricing.COST_SOURCE_LITELLM
        finally:
            pricing.load_table.cache_clear()


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("update_prices", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestUpdateScript:
    """``scripts/update_prices.py``'s filter and override rules, offline."""

    def test_keep_filters_to_covered_text_models(self) -> None:
        script = _load_script()
        chat = {"litellm_provider": "anthropic", "mode": "chat"}
        assert script.keep("claude-opus-5", chat)
        assert script.keep("anthropic/claude-opus-5", chat)
        assert script.keep(
            "us.anthropic.claude-opus-4-6-v1", {**chat, "litellm_provider": "bedrock"}
        )
        assert script.keep("gpt-5.1-codex", {"litellm_provider": "openai", "mode": "responses"})
        assert script.keep(
            "global.openai.gpt-5.6-sol", {"litellm_provider": "bedrock_converse", "mode": "chat"}
        )
        assert not script.keep(
            "gpt-image-1", {"litellm_provider": "openai", "mode": "image_generation"}
        )
        assert not script.keep("gemini-3-pro", {"litellm_provider": "gemini", "mode": "chat"})
        assert not script.keep("vertex_ai/claude-opus-5", {**chat, "litellm_provider": "vertex_ai"})
        assert not script.keep(
            "bedrock/us-east-1/anthropic.claude-x", {**chat, "litellm_provider": "bedrock"}
        )
        assert not script.keep(
            "text-embedding-3-large", {"litellm_provider": "openai", "mode": "chat"}
        )

    def test_an_override_retires_once_upstream_prices_it(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        script = _load_script()
        override = {
            "litellm_provider": "anthropic",
            "mode": "chat",
            "input_cost_per_token": 4e-06,
            script.OVERRIDE_MARKER: {"checked": "2026-10-15", "sources": []},
        }
        monkeypatch.setattr(
            script, "OVERRIDES", {"claude-newfamily-8": override, OVERRIDDEN_CLAUDE: override}
        )
        upstream = {
            "fallback_generalizations": {"rules": []},
            "sample_spec": {"litellm_provider": "openai", "mode": "chat"},
            "claude-newfamily-8": {
                "litellm_provider": "anthropic",
                "mode": "chat",
                "input_cost_per_token": 1e-06,
            },
        }
        document = script.build(upstream, ref="test", digest="0" * 64, license_text="MIT License")
        models = document["models"]
        assert models["claude-newfamily-8"] == upstream["claude-newfamily-8"]
        assert models[OVERRIDDEN_CLAUDE] == override
        assert "sample_spec" not in models
        err = capsys.readouterr().err
        assert "claude-newfamily-8" in err
        assert OVERRIDDEN_CLAUDE not in err

    def test_the_committed_table_is_what_the_script_builds(self) -> None:
        """Every override in the committed table is the script's current one, verbatim."""
        script = _load_script()
        table = pricing.load_table()
        assert table is not None
        for model in pricing.override_models():
            assert table.entries[model] == script.OVERRIDES[model], model
        assert set(script.OVERRIDES) == pricing.override_models()

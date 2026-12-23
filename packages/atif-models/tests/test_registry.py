# SPDX-License-Identifier: Apache-2.0

"""Registry resolution, hosts, defaults, and cost estimation (CONTRACT-V2 §Model registry)."""

from __future__ import annotations

from dataclasses import fields
from typing import get_args

import pytest

from atif_models.domain.registry import (
    DEFAULT_FAMILY,
    DEFAULT_HOST,
    DEFAULT_MAX_COMPLETION_TOKENS,
    DEFAULT_REASONING_EFFORT,
    HOST_DEFAULT_FAMILY,
    HOST_MODEL_IDS,
    HOSTS,
    MODELS,
    SIZE_ALIASES,
    Family,
    Host,
    ModelCard,
    ModelSpec,
    Size,
    estimate_cost,
    host_serves,
    hosts_for_family,
    hosts_for_model,
    is_long_context,
    model_names,
    resolve,
    resolve_model,
    with_full_output,
)

FAMILIES: tuple[Family, ...] = ("openai", "anthropic", "google")
SIZES: tuple[Size, ...] = ("small", "medium", "large", "xlarge")


def _unpriced(pricing_in: float | None = None) -> ModelSpec:
    """A spec outside the registry, for the cost functions."""
    return ModelSpec(
        family="openai",
        size="small",
        name="example",
        host="openai",
        model_id="example",
        pricing_in=pricing_in,
        pricing_out=None,
    )


class TestHosts:
    def test_the_hosts_are_the_literals_members_and_bedrock_is_the_default(self):
        assert get_args(Host) == HOSTS == ("bedrock", "openai", "anthropic", "google")
        assert DEFAULT_HOST == "bedrock"
        assert set(HOST_MODEL_IDS) == set(HOSTS)

    def test_each_host_has_a_default_family_it_serves(self):
        assert HOST_DEFAULT_FAMILY == {
            "bedrock": "openai",
            "openai": "openai",
            "anthropic": "anthropic",
            "google": "google",
        }
        for host, family in HOST_DEFAULT_FAMILY.items():
            assert host in hosts_for_family(family)

    @pytest.mark.parametrize(
        ("family", "hosts"),
        [
            ("openai", ("bedrock", "openai")),
            ("anthropic", ("bedrock", "anthropic")),
            ("google", ("google",)),
        ],
    )
    def test_which_hosts_serve_which_family(self, family: Family, hosts: tuple[Host, ...]):
        assert hosts_for_family(family) == hosts

    def test_every_id_table_entry_names_a_known_model(self):
        for host, ids in HOST_MODEL_IDS.items():
            assert set(ids) <= set(MODELS), host

    def test_every_model_is_served_by_at_least_one_host(self):
        for name in MODELS:
            assert hosts_for_model(name), name

    def test_a_vendors_own_api_serves_exactly_that_vendors_models(self):
        for host in ("openai", "anthropic", "google"):
            assert {MODELS[name].family for name in HOST_MODEL_IDS[host]} == {host}
            assert set(HOST_MODEL_IDS[host]) == {
                name for name, card in MODELS.items() if card.family == host
            }


class TestModelIds:
    """The id each host takes: a Bedrock inference-profile id, or the vendor's own."""

    @pytest.mark.parametrize(
        ("name", "model_id"),
        [
            ("gpt-6-luna", "global.openai.gpt-6-luna"),
            ("gpt-6.1-sol", "global.openai.gpt-6.1-sol"),
            ("gpt-6.2-sol", "global.openai.gpt-6.2-sol"),
            ("gpt-6-astra", "global.openai.gpt-6-astra"),
            ("gpt-6.3-astra", "global.openai.gpt-6.3-astra"),
            ("gpt-6.1-terra", "global.openai.gpt-6.1-terra"),
            ("claude-haiku-5-5", "global.anthropic.claude-haiku-5-5"),
            ("claude-sonnet-5-5", "global.anthropic.claude-sonnet-5-5"),
            ("claude-opus-5-5", "global.anthropic.claude-opus-5-5"),
            ("claude-sonnet-5-6", "global.anthropic.claude-sonnet-5-6"),
            ("claude-opus-5-6", "global.anthropic.claude-opus-5-6"),
            ("claude-fable-5-2", "global.anthropic.claude-fable-5-2"),
        ],
    )
    def test_bedrock_takes_a_global_inference_profile_id(self, name: str, model_id: str):
        spec = resolve_model(name, "bedrock")
        assert (spec.host, spec.name, spec.model_id) == ("bedrock", name, model_id)
        assert set(HOST_MODEL_IDS["bedrock"]) >= {name}

    def test_bedrock_serves_nothing_but_those_twelve(self):
        assert len(HOST_MODEL_IDS["bedrock"]) == 12
        assert all(
            model_id == f"global.{MODELS[name].family}.{name}"
            for name, model_id in HOST_MODEL_IDS["bedrock"].items()
        )

    @pytest.mark.parametrize("host", ["openai", "anthropic", "google"])
    def test_a_vendors_own_api_takes_the_models_own_name(self, host: Host):
        for name, model_id in HOST_MODEL_IDS[host].items():
            assert model_id == name
            assert resolve_model(name, host).model_id == name

    def test_the_gemini_models_are_the_four_stable_ids(self):
        assert set(HOST_MODEL_IDS["google"]) == {
            "gemini-3.5-flash-lite",
            "gemini-4-hydrogen",
            "gemini-4-carbon",
            "gemini-4-neon",
        }

    def test_a_spec_is_its_models_card_plus_where_it_runs(self):
        for name, card in MODELS.items():
            for host in hosts_for_model(name):
                spec = resolve_model(name, host)
                for field in fields(ModelCard):
                    assert getattr(spec, field.name) == getattr(card, field.name)
                assert spec.host == host


class TestResolve:
    def test_the_defaults_are_openai_on_bedrock(self):
        assert (DEFAULT_FAMILY, DEFAULT_HOST) == ("openai", "bedrock")
        spec = resolve("medium")
        assert (spec.family, spec.host) == ("openai", "bedrock")
        assert spec is resolve("medium", "openai", "bedrock")

    @pytest.mark.parametrize(
        ("family", "size", "name"),
        [
            ("openai", "small", "gpt-6-luna"),
            ("openai", "medium", "gpt-6.1-terra"),
            ("openai", "large", "gpt-6.2-sol"),
            ("openai", "xlarge", "gpt-6.3-astra"),
            ("anthropic", "small", "claude-haiku-5-5"),
            ("anthropic", "medium", "claude-sonnet-5-6"),
            ("anthropic", "large", "claude-opus-5-6"),
            ("anthropic", "xlarge", "claude-fable-5-2"),
            ("google", "small", "gemini-3.5-flash-lite"),
            ("google", "medium", "gemini-4-hydrogen"),
            ("google", "large", "gemini-4-neon"),
            ("google", "xlarge", "gemini-4-carbon"),
        ],
    )
    def test_each_size_alias_names_its_model_on_every_host_that_serves_it(
        self, family: Family, size: Size, name: str
    ):
        assert SIZE_ALIASES[(family, size)] == name
        for host in hosts_for_family(family):
            spec = resolve(size, family, host)
            assert (spec.name, spec.family, spec.size, spec.host) == (name, family, size, host)
            assert spec.model_id == HOST_MODEL_IDS[host][name]

    def test_the_aliases_are_total_over_family_x_size(self):
        assert (get_args(Family), get_args(Size)) == (FAMILIES, SIZES)
        assert set(SIZE_ALIASES) == {(family, size) for family in FAMILIES for size in SIZES}
        assert set(SIZE_ALIASES.values()) <= set(MODELS)
        for (family, size), name in SIZE_ALIASES.items():
            assert (MODELS[name].family, MODELS[name].size) == (family, size)

    def test_a_size_is_the_same_class_of_model_in_every_family(self):
        """Luna, Haiku, Flash-Lite; Terra, Sonnet, Hydrogen; Sol, Opus, Neon; Astra, Fable, Carbon."""
        by_size = {
            size: {family: SIZE_ALIASES[(family, size)] for family in FAMILIES} for size in SIZES
        }
        assert by_size == {
            "small": {
                "openai": "gpt-6-luna",
                "anthropic": "claude-haiku-5-5",
                "google": "gemini-3.5-flash-lite",
            },
            "medium": {
                "openai": "gpt-6.1-terra",
                "anthropic": "claude-sonnet-5-6",
                "google": "gemini-4-hydrogen",
            },
            "large": {
                "openai": "gpt-6.2-sol",
                "anthropic": "claude-opus-5-6",
                "google": "gemini-4-neon",
            },
            "xlarge": {
                "openai": "gpt-6.3-astra",
                "anthropic": "claude-fable-5-2",
                "google": "gemini-4-carbon",
            },
        }

    @pytest.mark.parametrize("family", FAMILIES)
    def test_a_larger_size_always_costs_more_within_a_family(self, family: Family):
        cards = [MODELS[SIZE_ALIASES[(family, size)]] for size in SIZES]
        prices = [(card.pricing_in or 0.0, card.pricing_out or 0.0) for card in cards]
        assert prices == sorted(prices)
        assert len(set(prices)) == len(SIZES)

    def test_a_family_the_host_does_not_serve_names_the_hosts_that_do(self):
        with pytest.raises(
            KeyError, match=r"openai host serves no anthropic model.*bedrock, anthropic"
        ):
            resolve("small", "anthropic", "openai")
        with pytest.raises(
            KeyError, match=r"bedrock host serves no google model.*hosts that do: google"
        ):
            resolve("small", "google", "bedrock")

    def test_defaults(self):
        spec = resolve("large")
        assert spec.reasoning_effort == "high"
        assert spec.reasoning_effort == DEFAULT_REASONING_EFFORT
        assert spec.max_completion_tokens == 32_000
        assert spec.max_completion_tokens == DEFAULT_MAX_COMPLETION_TOKENS

    def test_specs_are_frozen(self):
        spec = resolve("small")
        with pytest.raises(AttributeError):
            # The refused assignment IS the assertion: ``ModelSpec`` is a frozen
            # slots dataclass, so a checker rejecting the write statically and the
            # runtime raising ``AttributeError`` are the same invariant.
            spec.model_id = "something-else"  # ty: ignore[invalid-assignment]  # pyright: ignore[reportAttributeAccessIssue]


class TestResolveModel:
    def test_a_bare_name_resolves_on_the_host_given_and_on_bedrock_by_default(self):
        assert resolve_model("gpt-6-luna").host == "bedrock"
        assert resolve_model("gpt-6-luna", "openai").model_id == "gpt-6-luna"
        assert resolve_model("claude-opus-5-6") is resolve("large", "anthropic")

    def test_host_colon_name_names_its_own_host_and_wins_over_the_argument(self):
        spec = resolve_model("anthropic:claude-sonnet-5-5", "openai")
        assert (spec.host, spec.model_id) == ("anthropic", "claude-sonnet-5-5")
        assert resolve_model("bedrock:claude-sonnet-5-5", "anthropic").model_id == (
            "global.anthropic.claude-sonnet-5-5"
        )
        assert resolve_model("google:gemini-4-neon").host == "google"

    def test_resolving_the_same_pair_twice_returns_the_same_spec(self):
        assert resolve_model("gpt-6-luna") is resolve("small")
        assert resolve_model("bedrock:gpt-6-luna") is resolve_model("gpt-6-luna", "bedrock")

    def test_the_models_behind_no_alias_are_the_four_that_a_newer_model_succeeds(self):
        """Naming a model is opt-in: the aliases every pipeline defaults to don't reach these."""
        assert set(MODELS) - set(SIZE_ALIASES.values()) == {
            "gpt-6.1-sol",
            "gpt-6-astra",
            "claude-sonnet-5-5",
            "claude-opus-5-5",
        }
        assert (MODELS["gpt-6.1-sol"].size, MODELS["gpt-6-astra"].size) == ("large", "xlarge")
        assert (MODELS["claude-sonnet-5-5"].size, MODELS["claude-opus-5-5"].size) == (
            "medium",
            "large",
        )

    def test_terra_and_neon_carry_their_own_prices(self):
        terra = resolve_model("gpt-6.1-terra")
        assert terra.model_id == "global.openai.gpt-6.1-terra"
        assert (terra.family, terra.pricing_in, terra.pricing_out) == ("openai", 1.0, 5.0)
        assert (terra.long_context_threshold, terra.long_pricing_in, terra.long_pricing_out) == (
            272_000,
            2.0,
            7.5,
        )
        assert with_full_output(terra).max_completion_tokens == 128_000
        neon = resolve_model("gemini-4-neon", "google")
        assert (neon.pricing_in, neon.pricing_out, neon.long_context_threshold) == (3.0, 15.0, None)

    @pytest.mark.parametrize("name", ["gpt-6.1-sol", "gpt-6-astra", "gpt-6.2-sol", "gpt-6.3-astra"])
    def test_every_sol_and_astra_model_is_reachable_by_name_on_both_hosts(self, name: str):
        assert hosts_for_model(name) == ("bedrock", "openai")
        assert resolve_model(name, "bedrock").model_id == f"global.openai.{name}"
        assert resolve_model(f"openai:{name}").model_id == name

    @pytest.mark.parametrize(
        "name", ["claude-sonnet-5-5", "claude-opus-5-5", "claude-sonnet-5-6", "claude-opus-5-6"]
    )
    def test_every_sonnet_and_opus_model_is_reachable_by_name_on_both_hosts(self, name: str):
        """A name is one model: asking for a 5.5 model never answers with its successor."""
        assert hosts_for_model(name) == ("bedrock", "anthropic")
        assert resolve_model(name, "bedrock").model_id == f"global.anthropic.{name}"
        assert resolve_model(f"anthropic:{name}").model_id == name
        assert resolve_model(name).name == name

    def test_an_unknown_name_lists_the_known_ones(self):
        with pytest.raises(KeyError, match=r"no model named 'gpt-7'.*gpt-6\.1-terra"):
            resolve_model("gpt-7")
        assert model_names() == tuple(sorted(MODELS))
        assert {"gpt-6.1-terra", "gpt-6-luna", "gemini-4-hydrogen"} <= set(model_names())

    def test_a_name_the_host_does_not_serve_names_the_hosts_that_do(self):
        with pytest.raises(
            KeyError, match=r"openai host does not serve claude-sonnet-5-5.*bedrock, anthropic"
        ):
            resolve_model("claude-sonnet-5-5", "openai")
        with pytest.raises(KeyError, match=r"bedrock host does not serve gemini-4-carbon.*google"):
            resolve_model("bedrock:gemini-4-carbon")
        assert not host_serves("openai", "claude-sonnet-5-5")
        assert host_serves("anthropic", "claude-sonnet-5-5")

    def test_an_unknown_host_prefix_lists_the_hosts(self):
        with pytest.raises(
            KeyError, match=r"no host named 'azure'.*bedrock, openai, anthropic, google"
        ):
            resolve_model("azure:gpt-6-luna")


class TestPricing:
    """USD per 1M tokens, as each vendor lists them."""

    @pytest.mark.parametrize(
        ("name", "pricing", "long_pricing"),
        [
            ("gpt-6-luna", (0.10, 0.50), (0.20, 0.75)),
            ("gpt-6.1-sol", (2.0, 10.0), (4.0, 15.0)),
            ("gpt-6.2-sol", (2.0, 10.0), (4.0, 15.0)),
            ("gpt-6-astra", (10.0, 50.0), (20.0, 75.0)),
            ("gpt-6.3-astra", (8.0, 40.0), (16.0, 60.0)),
            ("gpt-6.1-terra", (1.0, 5.0), (2.0, 7.5)),
            ("claude-haiku-5-5", (0.10, 0.50), (0.50, 2.50)),
            ("claude-sonnet-5-5", (2.0, 10.0), (None, None)),
            ("claude-opus-5-5", (4.0, 20.0), (None, None)),
            ("claude-sonnet-5-6", (2.0, 10.0), (None, None)),
            ("claude-opus-5-6", (4.0, 20.0), (None, None)),
            ("claude-fable-5-2", (8.0, 40.0), (None, None)),
            ("gemini-3.5-flash-lite", (0.30, 2.50), (None, None)),
            ("gemini-4-hydrogen", (1.50, 7.50), (None, None)),
            ("gemini-4-carbon", (4.0, 20.0), (None, None)),
            ("gemini-4-neon", (3.0, 15.0), (None, None)),
        ],
    )
    def test_every_model_carries_its_list_price(
        self,
        name: str,
        pricing: tuple[float, float],
        long_pricing: tuple[float | None, float | None],
    ):
        card = MODELS[name]
        assert (card.pricing_in, card.pricing_out) == pricing
        assert (card.long_pricing_in, card.long_pricing_out) == long_pricing

    def test_the_table_above_covers_every_model(self):
        assert len(MODELS) == 16

    def test_a_model_costs_the_same_on_every_host_that_serves_it(self):
        """Bedrock's GLOBAL profiles and the vendors' own APIs both bill list price."""
        for name in MODELS:
            prices = {
                (spec.pricing_in, spec.pricing_out, spec.long_pricing_in, spec.long_pricing_out)
                for spec in (resolve_model(name, host) for host in hosts_for_model(name))
            }
            assert len(prices) == 1


class TestEstimateCost:
    def test_known_pricing(self):
        # gpt-6.1-sol: $2/M in, $10/M out.
        spec = resolve_model("gpt-6.1-sol")
        cost = estimate_cost(spec, input_tokens=1_000_000, output_tokens=500_000)
        assert cost == pytest.approx(2.0 + 5.0)

    def test_long_context_share_bills_at_the_long_rates(self):
        # haiku-5-5: $0.10/$0.50 standard, $0.50/$2.50 for a request over 100K input tokens.
        spec = resolve("small", "anthropic")
        cost = estimate_cost(
            spec,
            input_tokens=1_200_000,
            output_tokens=20_000,
            long_input_tokens=1_000_000,
            long_output_tokens=10_000,
        )
        standard = 200_000 * 0.10 + 10_000 * 0.50
        long = 1_000_000 * 0.50 + 10_000 * 2.50
        assert cost == pytest.approx((standard + long) / 1_000_000)

    def test_a_spec_without_long_rates_bills_the_long_share_at_standard(self):
        spec = resolve("large", "anthropic")  # opus 5.5 prices the full window flat
        assert spec.long_context_threshold is None
        flat = estimate_cost(spec, input_tokens=500_000, output_tokens=1_000)
        split = estimate_cost(
            spec, input_tokens=500_000, output_tokens=1_000, long_input_tokens=400_000
        )
        assert flat == split

    @pytest.mark.parametrize(
        ("family", "size", "threshold"),
        [
            ("openai", "small", 272_000),
            ("openai", "medium", 272_000),
            ("openai", "large", 272_000),
            ("openai", "xlarge", 272_000),
            ("anthropic", "small", 100_000),
            ("anthropic", "medium", None),
            ("anthropic", "large", None),
            ("anthropic", "xlarge", None),
            ("google", "small", None),
            ("google", "medium", None),
            ("google", "large", None),
            ("google", "xlarge", None),
        ],
    )
    def test_long_context_thresholds(self, family: Family, size: Size, threshold: int | None):
        spec = resolve(size, family, hosts_for_family(family)[-1])
        assert spec.long_context_threshold == threshold
        if threshold is not None:
            assert is_long_context(spec, threshold + 1)
            assert not is_long_context(spec, threshold)
        else:
            assert not is_long_context(spec, 10_000_000)

    @pytest.mark.parametrize("size", SIZES)
    def test_each_familys_tokenizer_density(self, size: Size):
        """Claude spends about 1.5x GPT-6's tokens on the same transcript.

        Gemini's figure is an assumption on the conservative side of GPT-6's:
        a plan must never estimate fewer tokens for it than for GPT-6.
        """
        gpt, claude = resolve(size, "openai"), resolve(size, "anthropic")
        gemini = resolve(size, "google", "google")
        assert gpt.chars_per_token == 3.3
        assert claude.chars_per_token == 2.2
        assert gemini.chars_per_token == 3.0 < gpt.chars_per_token

    def test_zero_tokens_is_zero_dollars(self):
        assert estimate_cost(resolve("large"), input_tokens=0, output_tokens=0) == 0.0

    def test_none_pricing_yields_none_not_zero(self):
        assert estimate_cost(_unpriced(), input_tokens=1000, output_tokens=1000) is None

    def test_partial_none_pricing_yields_none(self):
        assert estimate_cost(_unpriced(1.0), input_tokens=1000, output_tokens=0) is None


class TestOutputLimit:
    """Each model's own output limit, and the spec that sends it as the cap."""

    @pytest.mark.parametrize("name", sorted(MODELS))
    def test_every_model_records_its_limit(self, name: str):
        limit = 65_536 if MODELS[name].family == "google" else 128_000
        assert MODELS[name].max_output_tokens == limit

    def test_the_default_cap_stays_below_the_limit(self):
        """The judgment pipelines keep the shared default; the limit is opt-in."""
        for card in MODELS.values():
            assert card.max_completion_tokens == DEFAULT_MAX_COMPLETION_TOKENS
            assert card.max_output_tokens is not None
            assert card.max_output_tokens > card.max_completion_tokens

    def test_with_full_output_raises_the_cap_to_the_models_limit(self):
        for name in MODELS:
            spec = resolve_model(name, hosts_for_model(name)[0])
            full = with_full_output(spec)
            assert full.max_completion_tokens == spec.max_output_tokens
            # Nothing else about the model moves, and the registry entry is untouched.
            assert (full.model_id, full.host, full.reasoning_effort, full.pricing_in) == (
                spec.model_id,
                spec.host,
                spec.reasoning_effort,
                spec.pricing_in,
            )
            assert spec.max_completion_tokens == DEFAULT_MAX_COMPLETION_TOKENS

    def test_a_spec_with_no_recorded_limit_is_left_alone(self):
        spec = _unpriced()
        assert with_full_output(spec) is spec

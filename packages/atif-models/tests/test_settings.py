# SPDX-License-Identifier: Apache-2.0

"""LlmSettings: env prefix, defaults, the host, per-pipeline size, model and effort."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from atif_models.domain.registry import (
    HOST_DEFAULT_FAMILY,
    HOSTS,
    SIZE_ALIASES,
    Host,
    hosts_for_family,
    resolve,
)
from atif_models.infrastructure.settings import REVIEW_DEFAULT_MODEL, LlmSettings

PIPELINES = ("classify", "conflicts", "friction", "perceived", "narrate", "review")


def _settings() -> LlmSettings:
    """Construct settings with dotenv loading off, so no test reads a real ``.env``.

    ``_env_file`` is declared on ``pydantic_settings.BaseSettings.__init__``, but
    pydantic's ``@dataclass_transform`` makes a type checker synthesize a fresh
    ``__init__`` from the model fields for every subclass, which shadows it. One
    helper carries the one suppression that costs.
    """
    return LlmSettings(_env_file=None)  # pyright: ignore[reportCallIssue]


class TestDefaults:
    def test_contract_defaults(self):
        settings = _settings()
        assert settings.llm_host == "bedrock"
        assert settings.llm_family == "openai"
        assert settings.llm_region == "us-east-1"
        assert settings.llm_concurrency == 16
        assert settings.llm_size_classify == "small"
        assert not hasattr(settings, "llm_size_trajectory")
        assert settings.llm_size_conflicts == "xlarge"
        assert settings.llm_size_friction == "small"
        assert settings.llm_size_perceived == "large"
        assert settings.llm_size_narrate == "small"
        assert settings.llm_size_review == "medium"
        assert settings.llm_model_review == "claude-sonnet-5-5" == REVIEW_DEFAULT_MODEL

    def test_each_pipelines_default_model_on_bedrock_and_on_openais_api(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """classify, friction and narrate are small; perceived is large; conflicts is xlarge."""
        settings = _settings()
        assert {
            name: settings.spec_for(name).model_id for name in PIPELINES if name != "review"
        } == {
            "classify": "global.openai.gpt-6-luna",
            "friction": "global.openai.gpt-6-luna",
            "narrate": "global.openai.gpt-6-luna",
            "perceived": "global.openai.gpt-6.2-sol",
            "conflicts": "global.openai.gpt-6.3-astra",
        }
        monkeypatch.setenv("ATIF_SQL_LLM_HOST", "openai")
        settings = _settings()
        assert {name: settings.spec_for(name).model_id for name in PIPELINES} == {
            "classify": "gpt-6-luna",
            "friction": "gpt-6-luna",
            "narrate": "gpt-6-luna",
            "perceived": "gpt-6.2-sol",
            "review": "gpt-6.1-terra",
            "conflicts": "gpt-6.3-astra",
        }

    def test_the_models_the_sizes_named_before_stay_one_setting_away(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("ATIF_SQL_LLM_MODEL_PERCEIVED", "gpt-6.1-sol")
        monkeypatch.setenv("ATIF_SQL_LLM_MODEL_CONFLICTS", "gpt-6-astra")
        settings = _settings()
        assert settings.spec_for("perceived").model_id == "global.openai.gpt-6.1-sol"
        assert settings.spec_for("conflicts").model_id == "global.openai.gpt-6-astra"

    def test_an_install_with_no_setting_calls_bedrock_for_every_pipeline(self):
        """Nobody's billing moves on upgrade: unset, every call goes where it went before."""
        settings = _settings()
        specs = {pipeline: settings.spec_for(pipeline) for pipeline in PIPELINES}
        assert {spec.host for spec in specs.values()} == {"bedrock"}
        assert all(spec.model_id.startswith("global.") for spec in specs.values())
        assert specs["review"].model_id == "global.anthropic.claude-sonnet-5-5"
        assert {specs[name].family for name in PIPELINES if name != "review"} == {"openai"}


class TestEnvOverrides:
    def test_env_prefix_overrides(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("ATIF_SQL_LLM_FAMILY", "openai")
        monkeypatch.setenv("ATIF_SQL_LLM_SIZE_CONFLICTS", "medium")
        monkeypatch.setenv("ATIF_SQL_LLM_CONCURRENCY", "4")
        monkeypatch.setenv("ATIF_SQL_LLM_REGION", "eu-west-1")
        settings = _settings()
        assert settings.llm_family == "openai"
        assert settings.llm_size_conflicts == "medium"
        assert settings.llm_concurrency == 4
        assert settings.llm_region == "eu-west-1"


class TestHost:
    """``ATIF_SQL_LLM_HOST`` names who receives the calls."""

    @pytest.mark.parametrize("host", HOSTS)
    def test_every_host_loads_and_every_pipeline_resolves_on_it(
        self, host: Host, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("ATIF_SQL_LLM_HOST", host)
        settings = _settings()
        assert settings.llm_host == host
        for pipeline in PIPELINES:
            assert settings.spec_for(pipeline).host == host

    @pytest.mark.parametrize("host", HOSTS)
    def test_an_unset_family_follows_the_host(self, host: Host, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("ATIF_SQL_LLM_HOST", host)
        settings = _settings()
        assert settings.llm_family == HOST_DEFAULT_FAMILY[host]
        assert settings.spec_for("classify").family == HOST_DEFAULT_FAMILY[host]

    @pytest.mark.parametrize(
        ("host", "ids"),
        [
            (
                "openai",
                {"classify": "gpt-6-luna", "friction": "gpt-6-luna", "narrate": "gpt-6-luna"},
            ),
            (
                "anthropic",
                {
                    "classify": "claude-haiku-5-5",
                    "conflicts": "claude-fable-5-2",
                    "perceived": "claude-opus-5-5",
                    "review": "claude-sonnet-5-5",
                },
            ),
            (
                "google",
                {
                    "classify": "gemini-3.5-flash-lite",
                    "conflicts": "gemini-4-carbon",
                    "perceived": "gemini-4-neon",
                    "review": "gemini-4-hydrogen",
                },
            ),
        ],
    )
    def test_a_vendors_api_gets_the_vendors_own_ids(
        self, host: Host, ids: dict[str, str], monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("ATIF_SQL_LLM_HOST", host)
        settings = _settings()
        assert {name: settings.spec_for(name).model_id for name in ids} == ids

    def test_an_unknown_host_is_refused_and_named_alone(self, monkeypatch: pytest.MonkeyPatch):
        """A refused host reports itself; the family and the models add no errors of their own."""
        monkeypatch.setenv("ATIF_SQL_LLM_HOST", "azure")
        monkeypatch.setenv("ATIF_SQL_LLM_FAMILY", "google")
        monkeypatch.setenv("ATIF_SQL_LLM_MODEL_NARRATE", "gemini-4-neon")
        with pytest.raises(ValidationError) as caught:
            _settings()
        assert [error["loc"] for error in caught.value.errors()] == [("llm_host",)]


class TestFamily:
    """``ATIF_SQL_LLM_FAMILY`` picks the vendor among those the host serves."""

    def test_anthropic_on_bedrock_loads(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("ATIF_SQL_LLM_FAMILY", "anthropic")
        settings = _settings()
        assert settings.llm_family == "anthropic"
        assert {name: settings.spec_for(name).model_id for name in PIPELINES} == {
            "classify": "global.anthropic.claude-haiku-5-5",
            "friction": "global.anthropic.claude-haiku-5-5",
            "narrate": "global.anthropic.claude-haiku-5-5",
            "perceived": "global.anthropic.claude-opus-5-5",
            "conflicts": "global.anthropic.claude-fable-5-2",
            "review": "global.anthropic.claude-sonnet-5-5",
        }

    @pytest.mark.parametrize(
        ("host", "family", "serving"),
        [
            ("bedrock", "google", "google"),
            ("openai", "anthropic", "bedrock, anthropic"),
            ("anthropic", "openai", "bedrock, openai"),
            ("google", "openai", "bedrock, openai"),
        ],
    )
    def test_a_family_the_host_does_not_serve_is_refused_naming_the_hosts_that_do(
        self, host: str, family: str, serving: str, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("ATIF_SQL_LLM_HOST", host)
        monkeypatch.setenv("ATIF_SQL_LLM_FAMILY", family)
        with pytest.raises(ValidationError) as caught:
            _settings()
        (error,) = caught.value.errors()
        assert error["loc"] == ("llm_family",)
        assert (
            f"the {host} host serves no {family} model. Hosts that do: {serving}." in error["msg"]
        )
        assert "ATIF_SQL_LLM_HOST" in error["msg"]

    def test_every_family_a_host_serves_loads_on_it(self, monkeypatch: pytest.MonkeyPatch):
        for family, _ in SIZE_ALIASES:
            for host in hosts_for_family(family):
                monkeypatch.setenv("ATIF_SQL_LLM_HOST", host)
                monkeypatch.setenv("ATIF_SQL_LLM_FAMILY", family)
                assert _settings().spec_for("conflicts").family == family


class TestSpecFor:
    def test_spec_for_resolves_pipeline_to_model(self):
        settings = _settings()
        assert settings.spec_for("conflicts") is resolve("xlarge")
        assert settings.spec_for("friction") is resolve("small")
        assert settings.spec_for("perceived") is resolve("large")
        assert settings.spec_for("friction").model_id == "global.openai.gpt-6-luna"

    def test_narrate_runs_on_the_small_tier_and_takes_an_override(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        assert _settings().spec_for("narrate").model_id == "global.openai.gpt-6-luna"
        monkeypatch.setenv("ATIF_SQL_LLM_SIZE_NARRATE", "medium")
        assert _settings().spec_for("narrate") is resolve("medium")

    def test_perceived_size_env_override(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("ATIF_SQL_LLM_SIZE_PERCEIVED", "xlarge")
        assert _settings().spec_for("perceived") is resolve("xlarge")

    def test_unknown_pipeline_raises_keyerror(self):
        settings = _settings()
        with pytest.raises(KeyError, match="unknown pipeline"):
            settings.size_for("embed")


class TestModelPerPipeline:
    """Every pipeline can name its model; the size alias is only the default."""

    @pytest.mark.parametrize("pipeline", PIPELINES)
    def test_a_named_model_moves_that_pipeline_and_no_other(
        self, pipeline: str, monkeypatch: pytest.MonkeyPatch
    ):
        before = {name: _settings().spec_for(name) for name in PIPELINES}
        monkeypatch.setenv(f"ATIF_SQL_LLM_MODEL_{pipeline.upper()}", "gpt-6.1-terra")
        settings = _settings()
        assert settings.spec_for(pipeline).model_id == "global.openai.gpt-6.1-terra"
        for other in PIPELINES:
            if other != pipeline:
                assert settings.spec_for(other) is before[other]

    @pytest.mark.parametrize("name", ["gpt-6.1-sol", "gpt-6-astra", "gpt-6.2-sol", "gpt-6.3-astra"])
    def test_a_pipeline_can_stay_on_a_model_no_size_alias_has_to_name(
        self, name: str, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("ATIF_SQL_LLM_MODEL_CONFLICTS", name)
        monkeypatch.setenv("ATIF_SQL_LLM_MODEL_PERCEIVED", f"openai:{name}")
        settings = _settings()
        assert settings.spec_for("conflicts").model_id == f"global.openai.{name}"
        perceived = settings.spec_for("perceived")
        assert (perceived.host, perceived.model_id) == ("openai", name)

    @pytest.mark.parametrize("pipeline", ["classify", "conflicts", "friction", "perceived"])
    def test_an_unknown_or_unserved_name_is_refused_at_load_for_every_pipeline(
        self, pipeline: str, monkeypatch: pytest.MonkeyPatch
    ):
        variable = f"ATIF_SQL_LLM_MODEL_{pipeline.upper()}"
        monkeypatch.setenv(variable, "gpt-6.1-tera")
        with pytest.raises(ValidationError, match=r"no model named 'gpt-6\.1-tera'") as caught:
            _settings()
        assert caught.value.errors()[0]["loc"] == (f"llm_model_{pipeline}",)
        monkeypatch.setenv(variable, "gemini-4-carbon")
        with pytest.raises(ValidationError, match="bedrock host does not serve gemini-4-carbon"):
            _settings()

    def test_an_empty_value_is_the_size_alias(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("ATIF_SQL_LLM_MODEL_CONFLICTS", "")
        assert _settings().spec_for("conflicts") is resolve("xlarge")


class TestNarrateModelAndEffort:
    """narrate can name its model and its effort; no other pipeline moves."""

    def test_defaults_are_the_size_alias_and_the_registry_effort(self):
        spec = _settings().spec_for("narrate")
        assert (spec.model_id, spec.reasoning_effort) == ("global.openai.gpt-6-luna", "high")

    def test_a_named_model_wins_over_the_size_alias(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("ATIF_SQL_LLM_MODEL_NARRATE", "gpt-6.1-terra")
        monkeypatch.setenv("ATIF_SQL_LLM_SIZE_NARRATE", "large")
        settings = _settings()
        spec = settings.spec_for("narrate")
        assert spec.model_id == "global.openai.gpt-6.1-terra"
        assert (spec.pricing_in, spec.pricing_out, spec.max_output_tokens) == (1.0, 5.0, 128_000)
        # Every other pipeline still resolves through its size alias.
        assert settings.spec_for("classify") is resolve("small")
        assert settings.spec_for("perceived") is resolve("large")

    def test_a_named_model_brings_its_own_family(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("ATIF_SQL_LLM_MODEL_NARRATE", "claude-haiku-5-5")
        settings = _settings()
        assert settings.llm_family == "openai"
        assert settings.spec_for("narrate").family == "anthropic"

    def test_a_bare_name_resolves_on_the_configured_host(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("ATIF_SQL_LLM_HOST", "openai")
        monkeypatch.setenv("ATIF_SQL_LLM_MODEL_NARRATE", "gpt-6.1-terra")
        spec = _settings().spec_for("narrate")
        assert (spec.host, spec.model_id) == ("openai", "gpt-6.1-terra")

    def test_the_effort_setting_moves_narrate_only(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("ATIF_SQL_LLM_EFFORT_NARRATE", "medium")
        settings = _settings()
        assert settings.spec_for("narrate").reasoning_effort == "medium"
        assert settings.spec_for("narrate").model_id == "global.openai.gpt-6-luna"
        assert settings.spec_for("classify").reasoning_effort == "high"
        # The registry entry itself is untouched.
        assert resolve("small").reasoning_effort == "high"

    def test_an_unknown_model_name_fails_at_load_with_the_choices(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("ATIF_SQL_LLM_MODEL_NARRATE", "gpt-6.1-tera")
        with pytest.raises(ValueError, match=r"no model named 'gpt-6.1-tera'.*gpt-6.1-terra"):
            _settings()

    def test_an_unknown_effort_fails_at_load(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("ATIF_SQL_LLM_EFFORT_NARRATE", "extreme")
        with pytest.raises(ValueError, match="llm_effort_narrate"):
            _settings()


class TestModelWithItsOwnHost:
    """``host:name`` sends one pipeline's calls to another host than the rest."""

    def test_narrate_on_one_vendor_and_review_on_another(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("ATIF_SQL_LLM_HOST", "openai")
        monkeypatch.setenv("ATIF_SQL_LLM_MODEL_REVIEW", "anthropic:claude-sonnet-5-5")
        settings = _settings()
        narrate, review = settings.spec_for("narrate"), settings.spec_for("review")
        assert (narrate.host, narrate.model_id) == ("openai", "gpt-6-luna")
        assert (review.host, review.model_id) == ("anthropic", "claude-sonnet-5-5")
        assert settings.spec_for("perceived").host == "openai"

    def test_a_prefixed_model_keeps_its_effort_override(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("ATIF_SQL_LLM_MODEL_NARRATE", "google:gemini-3.5-flash-lite")
        monkeypatch.setenv("ATIF_SQL_LLM_EFFORT_NARRATE", "low")
        spec = _settings().spec_for("narrate")
        assert (spec.host, spec.name, spec.reasoning_effort) == (
            "google",
            "gemini-3.5-flash-lite",
            "low",
        )

    @pytest.mark.parametrize(
        ("host", "variable", "value", "message"),
        [
            (
                "openai",
                "ATIF_SQL_LLM_MODEL_REVIEW",
                "claude-sonnet-5-5",
                r"the openai host does not serve claude-sonnet-5-5; hosts that do: bedrock, anthropic",
            ),
            (
                "bedrock",
                "ATIF_SQL_LLM_MODEL_NARRATE",
                "gemini-4-neon",
                r"the bedrock host does not serve gemini-4-neon; hosts that do: google",
            ),
            (
                "bedrock",
                "ATIF_SQL_LLM_MODEL_NARRATE",
                "google:gpt-6-luna",
                r"the google host does not serve gpt-6-luna; hosts that do: bedrock, openai",
            ),
            (
                "bedrock",
                "ATIF_SQL_LLM_MODEL_NARRATE",
                "azure:gpt-6-luna",
                r"no host named 'azure'; hosts: bedrock, openai, anthropic, google",
            ),
        ],
    )
    def test_a_model_the_host_does_not_serve_is_refused_at_load_with_the_hosts_that_do(
        self, host: str, variable: str, value: str, message: str, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("ATIF_SQL_LLM_HOST", host)
        monkeypatch.setenv(variable, value)
        with pytest.raises(ValidationError, match=message) as caught:
            _settings()
        (error,) = caught.value.errors()
        assert error["loc"] == (variable.removeprefix("ATIF_SQL_").lower(),)


class TestReviewModel:
    """review names its model, so it defaults to another vendor's than the narrator's."""

    def test_the_default_reviewer_is_not_from_the_narrators_family(self):
        settings = _settings()
        review, narrate = settings.spec_for("review"), settings.spec_for("narrate")
        assert review.model_id == "global.anthropic.claude-sonnet-5-5"
        assert review.family != narrate.family
        # Never the high-volume tier: a review is a judgment.
        assert review.size != "small"
        # The run's family setting is untouched, and so is every other pipeline.
        assert settings.llm_family == "openai"
        assert settings.spec_for("perceived") is resolve("large")

    @pytest.mark.parametrize(
        ("host", "setting", "model_id"),
        [
            ("bedrock", "claude-sonnet-5-5", "global.anthropic.claude-sonnet-5-5"),
            ("anthropic", "claude-sonnet-5-5", "claude-sonnet-5-5"),
            ("openai", None, SIZE_ALIASES[("openai", "medium")]),
            ("google", None, "gemini-4-hydrogen"),
        ],
    )
    def test_unset_the_reviewer_is_sonnet_where_the_host_serves_it_and_the_medium_model_elsewhere(
        self, host: Host, setting: str | None, model_id: str, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("ATIF_SQL_LLM_HOST", host)
        settings = _settings()
        assert settings.llm_model_review == setting
        review = settings.spec_for("review")
        assert (review.host, review.model_id, review.size) == (host, model_id, "medium")

    def test_the_fallback_reviewer_follows_the_review_size_setting(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("ATIF_SQL_LLM_HOST", "google")
        monkeypatch.setenv("ATIF_SQL_LLM_SIZE_REVIEW", "large")
        assert _settings().spec_for("review").model_id == "gemini-4-neon"

    def test_the_model_and_the_effort_can_be_set_for_review_alone(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("ATIF_SQL_LLM_MODEL_REVIEW", "claude-opus-5-5")
        monkeypatch.setenv("ATIF_SQL_LLM_EFFORT_REVIEW", "medium")
        settings = _settings()
        spec = settings.spec_for("review")
        assert (spec.model_id, spec.reasoning_effort) == (
            "global.anthropic.claude-opus-5-5",
            "medium",
        )
        assert settings.spec_for("narrate").reasoning_effort == "high"
        assert settings.spec_for("narrate").model_id == "global.openai.gpt-6-luna"

    def test_an_empty_model_falls_back_to_the_size_alias_in_the_configured_family(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("ATIF_SQL_LLM_MODEL_REVIEW", "")
        assert _settings().spec_for("review") is resolve("medium")
        monkeypatch.setenv("ATIF_SQL_LLM_SIZE_REVIEW", "large")
        assert _settings().spec_for("review") is resolve("large")

    def test_a_reviewer_the_environment_names_is_never_swapped_for_a_fallback(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Only an unset reviewer follows the host; a named one the host lacks is an error."""
        monkeypatch.setenv("ATIF_SQL_LLM_HOST", "google")
        monkeypatch.setenv("ATIF_SQL_LLM_MODEL_REVIEW", "claude-sonnet-5-5")
        with pytest.raises(ValidationError, match="google host does not serve claude-sonnet-5-5"):
            _settings()

    def test_an_unknown_review_model_fails_at_load(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("ATIF_SQL_LLM_MODEL_REVIEW", "claude-sonet-5-5")
        with pytest.raises(ValueError, match="no model named 'claude-sonet-5-5'"):
            _settings()

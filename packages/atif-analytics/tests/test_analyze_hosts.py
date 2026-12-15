# SPDX-License-Identifier: Apache-2.0

"""Which host an analyze run would call, whether it can, and the host in every plan.

atif-cli reaches atif-models through this package alone, so the three things
it needs before a paid run are here: the stages a set of flags selects, the
model and host behind each, and whether each host has a credential.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

import pytest

from atif_analytics.application.analyze import (
    STAGES,
    ProviderMisconfigured,
    analyze_models,
    check_analyze_hosts,
    run_analyze,
    selected_stages,
)
from atif_analytics.infrastructure.settings import AnalyticsSettings
from atif_models.domain import ports

if TYPE_CHECKING:
    from pathlib import Path

EVERY_STAGE = selected_stages(narrate=True, review=True)

_CREDENTIAL_VARIABLES = (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GOOGLE_API_KEY",
    "GEMINI_API_KEY",
    "AWS_BEARER_TOKEN_BEDROCK",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_PROFILE",
    "AWS_DEFAULT_PROFILE",
    "AWS_ROLE_ARN",
    "AWS_WEB_IDENTITY_TOKEN_FILE",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
    "AWS_CONTAINER_CREDENTIALS_FULL_URI",
)


@pytest.fixture(autouse=True)
def no_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """No host has a credential, and the AWS chain has nowhere to find one."""
    for name in _CREDENTIAL_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", "/nonexistent/aws/config")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/nonexistent/aws/credentials")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


class TestSelectedStages:
    def test_the_four_judgment_stages_run_by_default_and_narrate_and_review_on_request(self):
        assert selected_stages() == ("classify", "conflicts", "friction", "perceived")
        assert selected_stages(narrate=True) == (*selected_stages(), "narrate")
        assert EVERY_STAGE == STAGES

    def test_a_skipped_stage_is_left_out_and_the_order_is_the_run_order(self):
        assert selected_stages(skip_classify=True, skip_friction=True, review=True) == (
            "conflicts",
            "perceived",
            "review",
        )
        assert (
            selected_stages(
                skip_classify=True, skip_conflicts=True, skip_friction=True, skip_perceived=True
            )
            == ()
        )

    def test_run_analyze_runs_exactly_the_selected_stages(self, settings: AnalyticsSettings):
        summary = run_analyze(
            settings, dry_run=True, since_days=None, skip_conflicts=True, narrate=True
        )
        assert [stage for stage in STAGES if stage in summary] == list(
            selected_stages(skip_conflicts=True, narrate=True)
        )


class TestAnalyzeModels:
    def test_an_install_with_no_setting_calls_bedrock_for_every_stage(
        self, settings: AnalyticsSettings
    ):
        models = analyze_models(settings, EVERY_STAGE)
        assert [entry["stage"] for entry in models] == list(STAGES)
        assert {entry["host"] for entry in models} == {"bedrock"}
        assert all(set(entry) == {"stage", "host", "model", "model_id"} for entry in models)
        review = models[-1]
        assert (review["model"], review["model_id"]) == (
            "claude-sonnet-5-5",
            "global.anthropic.claude-sonnet-5-5",
        )

    def test_the_host_setting_moves_every_stage(
        self, settings: AnalyticsSettings, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("ATIF_SQL_LLM_HOST", "google")
        models = {entry["stage"]: entry for entry in analyze_models(settings, EVERY_STAGE)}
        assert {entry["host"] for entry in models.values()} == {"google"}
        assert models["classify"]["model_id"] == "gemini-3.5-flash-lite"
        assert models["conflicts"]["model"] == "gemini-4-carbon"
        assert models["review"]["model"] == "gemini-4-hydrogen"

    def test_a_stage_with_its_own_host_is_reported_on_that_host(
        self, settings: AnalyticsSettings, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("ATIF_SQL_LLM_HOST", "openai")
        monkeypatch.setenv("ATIF_SQL_LLM_MODEL_REVIEW", "anthropic:claude-sonnet-5-5")
        models = {entry["stage"]: entry for entry in analyze_models(settings, EVERY_STAGE)}
        assert models["narrate"]["host"] == "openai"
        assert (models["review"]["host"], models["review"]["model_id"]) == (
            "anthropic",
            "claude-sonnet-5-5",
        )

    def test_only_the_stages_asked_about_are_reported(self, settings: AnalyticsSettings):
        assert analyze_models(settings, ()) == []
        assert [entry["stage"] for entry in analyze_models(settings, ("friction",))] == ["friction"]


class TestCheckAnalyzeHosts:
    def test_a_host_with_no_credential_is_named_with_the_variable_it_needs(
        self, settings: AnalyticsSettings, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("ATIF_SQL_LLM_HOST", "openai")
        (report,) = check_analyze_hosts(settings, selected_stages())
        assert (report.host, report.ready, report.missing) == ("openai", False, ("OPENAI_API_KEY",))
        assert report.hint == "set OPENAI_API_KEY to an OpenAI API key"
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-key")
        (report,) = check_analyze_hosts(settings, selected_stages())
        assert (report.ready, report.missing, report.hint) == (True, (), "")

    def test_every_host_the_stages_reach_is_checked_once(
        self, settings: AnalyticsSettings, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("ATIF_SQL_LLM_HOST", "google")
        monkeypatch.setenv("ATIF_SQL_LLM_MODEL_REVIEW", "anthropic:claude-sonnet-5-5")
        monkeypatch.setenv("GEMINI_API_KEY", "g-test-not-a-key")
        reports = check_analyze_hosts(settings, EVERY_STAGE)
        assert [(report.host, report.ready) for report in reports] == [
            ("anthropic", False),
            ("google", True),
        ]
        # Without the review stage, its host is not the run's concern.
        assert [report.host for report in check_analyze_hosts(settings, selected_stages())] == [
            "google"
        ]

    def test_bedrock_is_ready_on_aws_credentials_or_on_a_bedrock_api_key(
        self, settings: AnalyticsSettings, monkeypatch: pytest.MonkeyPatch
    ):
        (report,) = check_analyze_hosts(settings, EVERY_STAGE)
        assert (report.host, report.ready) == ("bedrock", False)
        assert "AWS_BEARER_TOKEN_BEDROCK" in report.hint
        monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "bedrock-api-key-not-a-key")
        assert check_analyze_hosts(settings, EVERY_STAGE)[0].ready
        monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK")
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIATESTTESTTESTTEST")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test-not-a-secret")
        assert check_analyze_hosts(settings, EVERY_STAGE)[0].ready

    def test_no_report_carries_a_credential_value(
        self, settings: AnalyticsSettings, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("ATIF_SQL_LLM_HOST", "anthropic")
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-s3cr3t-value")
        assert "s3cr3t" not in repr(check_analyze_hosts(settings, EVERY_STAGE))

    def test_no_stages_reach_no_host(self, settings: AnalyticsSettings):
        assert check_analyze_hosts(settings, ()) == []

    def test_the_static_check_says_not_checked_where_the_full_one_would_run_a_helper(
        self, settings: AnalyticsSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """``status`` asks this way: no program is started and no network is called."""
        marker = tmp_path / "helper-ran"
        config = tmp_path / "config"
        config.write_text(
            "[default]\ncredential_process = "
            f"{sys.executable} -c \"open(r'{marker}', 'w').close()\"\n"
        )
        monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
        (report,) = check_analyze_hosts(settings, EVERY_STAGE, static_only=True)
        assert (report.host, report.ready, report.checked) == ("bedrock", False, False)
        assert report.hint
        assert not marker.exists()
        (report,) = check_analyze_hosts(settings, EVERY_STAGE)
        assert report.checked is True
        assert marker.exists(), "anti-vacuity: the full check runs the helper"

    def test_the_static_check_finds_a_bedrock_api_key_and_static_keys(
        self, settings: AnalyticsSettings, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "bedrock-api-key-not-a-key")
        (report,) = check_analyze_hosts(settings, EVERY_STAGE, static_only=True)
        assert (report.ready, report.checked) == (True, True)
        monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK")
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "made-up-key-id")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test-not-a-secret")
        assert check_analyze_hosts(settings, EVERY_STAGE, static_only=True)[0].ready

    @pytest.mark.parametrize("static_only", [False, True])
    def test_a_key_with_whitespace_at_an_end_is_not_ready_and_is_never_shown(
        self, static_only: bool, settings: AnalyticsSettings, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("ATIF_SQL_LLM_HOST", "openai")
        monkeypatch.setenv("OPENAI_API_KEY", "sk-made-up-0001\n")
        (report,) = check_analyze_hosts(settings, selected_stages(), static_only=static_only)
        assert (report.ready, report.checked) == (False, True)
        assert "OPENAI_API_KEY" in report.hint
        assert "whitespace" in report.hint
        assert "sk-made-up" not in repr(report)

    def test_a_credential_helper_that_fails_is_not_ready_and_raises_nothing(
        self, settings: AnalyticsSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        config = tmp_path / "config"
        config.write_text("[default]\ncredential_process = /nonexistent/bin/helper\n")
        monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
        (report,) = check_analyze_hosts(settings, EVERY_STAGE)
        assert (report.ready, report.checked) == (False, True)
        assert "FileNotFoundError" in report.hint
        assert "/nonexistent" not in report.hint


class TestPlans:
    """A dry run builds every stage's provider and calls none: no credential is needed."""

    def test_every_plan_names_the_host_beside_the_model(self, settings: AnalyticsSettings):
        summary = run_analyze(settings, dry_run=True, since_days=None, narrate=True, review=True)
        models = {entry["stage"]: entry for entry in analyze_models(settings, EVERY_STAGE)}
        for stage in STAGES:
            plan = summary[stage]
            assert plan["dry_run"] is True
            assert plan["host"] == "bedrock"
            assert (plan["host"], plan["model"]) == (
                models[stage]["host"],
                models[stage]["model_id"],
            )

    @pytest.mark.parametrize("host", ["openai", "anthropic", "google"])
    def test_a_dry_run_on_a_vendors_api_plans_with_no_key_set(
        self, host: str, settings: AnalyticsSettings, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("ATIF_SQL_LLM_HOST", host)
        summary = run_analyze(settings, dry_run=True, since_days=None, narrate=True, review=True)
        for stage in STAGES:
            assert summary[stage]["host"] == host
            assert not summary[stage]["model"].startswith("global.")
            assert summary[stage]["estimated_cost_usd"] >= 0


def test_the_error_the_cli_catches_is_the_one_the_provider_raises() -> None:
    """atif-cli imports it from here; it must be atif-models' own class, not a twin."""
    assert ProviderMisconfigured is ports.ProviderMisconfigured

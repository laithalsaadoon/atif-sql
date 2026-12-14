# SPDX-License-Identifier: Apache-2.0

"""Whether a host can be called, checked by presence and without a call."""

from __future__ import annotations

import dataclasses

import pytest

from atif_models.domain.registry import HOSTS, Host
from atif_models.infrastructure.readiness import (
    HOST_KEY_VARIABLES,
    HostReadiness,
    aws_chain_has_credentials,
    check_host,
    check_hosts,
    host_api_key,
    readiness_hint,
)


def _no_chain() -> bool:
    return False


def _chain() -> bool:
    return True


class TestKeyVariables:
    def test_every_host_names_its_variables(self):
        assert set(HOST_KEY_VARIABLES) == set(HOSTS)
        assert HOST_KEY_VARIABLES["openai"] == ("OPENAI_API_KEY",)
        assert HOST_KEY_VARIABLES["anthropic"] == ("ANTHROPIC_API_KEY",)
        assert HOST_KEY_VARIABLES["google"] == ("GOOGLE_API_KEY", "GEMINI_API_KEY")
        assert HOST_KEY_VARIABLES["bedrock"] == ("AWS_BEARER_TOKEN_BEDROCK",)

    def test_google_prefers_the_variable_its_sdk_prefers(self):
        env = {"GEMINI_API_KEY": "legacy", "GOOGLE_API_KEY": "current"}
        assert host_api_key("google", env) == "current"
        assert host_api_key("google", {"GEMINI_API_KEY": "legacy"}) == "legacy"

    def test_an_empty_variable_counts_as_unset(self):
        assert host_api_key("openai", {"OPENAI_API_KEY": ""}) is None
        assert not check_host("openai", environ={"OPENAI_API_KEY": ""}).ready


class TestCheckHost:
    @pytest.mark.parametrize(
        ("host", "variable"),
        [
            ("openai", "OPENAI_API_KEY"),
            ("anthropic", "ANTHROPIC_API_KEY"),
            ("google", "GOOGLE_API_KEY"),
            ("google", "GEMINI_API_KEY"),
            ("bedrock", "AWS_BEARER_TOKEN_BEDROCK"),
        ],
    )
    def test_a_host_is_ready_when_one_of_its_variables_is_set(self, host: Host, variable: str):
        result = check_host(host, environ={variable: "value"}, aws_chain=_no_chain)
        assert result == HostReadiness(host=host, ready=True)

    @pytest.mark.parametrize("host", HOSTS)
    def test_a_host_with_nothing_set_names_what_is_missing(self, host: Host):
        result = check_host(host, environ={}, aws_chain=_no_chain)
        assert result.ready is False
        assert result.missing == HOST_KEY_VARIABLES[host]
        assert result.hint == readiness_hint(host)
        for variable in result.missing:
            assert variable in result.hint

    def test_bedrock_is_ready_on_aws_credentials_alone(self):
        assert check_host("bedrock", environ={}, aws_chain=_chain).ready

    def test_bedrocks_hint_names_both_ways_in(self):
        hint = check_host("bedrock", environ={}, aws_chain=_no_chain).hint
        assert "AWS_BEARER_TOKEN_BEDROCK" in hint
        assert "AWS_PROFILE" in hint
        assert "AWS_ACCESS_KEY_ID" in hint

    def test_the_aws_chain_is_asked_only_for_bedrock_and_only_without_its_key(self):
        asked: list[str] = []

        def chain() -> bool:
            asked.append("chain")
            return False

        for host in ("openai", "anthropic", "google"):
            check_host(host, environ={}, aws_chain=chain)
        check_host("bedrock", environ={"AWS_BEARER_TOKEN_BEDROCK": "key"}, aws_chain=chain)
        assert asked == []
        check_host("bedrock", environ={}, aws_chain=chain)
        assert asked == ["chain"]

    def test_the_default_reads_the_process_environment(self, monkeypatch: pytest.MonkeyPatch):
        assert not check_host("anthropic").ready
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-not-a-key")
        assert check_host("anthropic").ready


class TestNoSecretLeaves:
    """A report holds variable names and sentences, never a value."""

    @pytest.mark.parametrize("host", HOSTS)
    def test_no_field_of_a_report_holds_a_value(self, host: Host):
        secret = "s3cr3t-value-0123456789"
        env = dict.fromkeys(HOST_KEY_VARIABLES[host], secret)
        for report in (
            check_host(host, environ=env, aws_chain=_no_chain),
            check_host(host, environ={}, aws_chain=_no_chain),
        ):
            assert secret not in repr(report)
            assert secret not in repr(dataclasses.asdict(report))


class TestCheckHosts:
    def test_each_distinct_host_is_reported_once_in_registry_order(self):
        reports = check_hosts(
            ["google", "bedrock", "google", "bedrock"],
            environ={"GEMINI_API_KEY": "key"},
            aws_chain=_no_chain,
        )
        assert [(report.host, report.ready) for report in reports] == [
            ("bedrock", False),
            ("google", True),
        ]

    def test_no_hosts_is_no_reports(self):
        assert check_hosts([], environ={}, aws_chain=_no_chain) == []


class TestAwsChain:
    """The real chain, pointed at nothing by the autouse fixture: no file, no metadata service."""

    def test_no_credentials_anywhere_is_false(self):
        assert aws_chain_has_credentials() is False
        assert not check_host("bedrock").ready

    def test_environment_credentials_are_found(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIATESTTESTTESTTEST")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test-not-a-secret")
        assert aws_chain_has_credentials() is True
        assert check_host("bedrock").ready

    def test_a_chain_that_fails_to_load_counts_as_no_credentials(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("AWS_PROFILE", "a-profile-that-does-not-exist")
        assert aws_chain_has_credentials() is False

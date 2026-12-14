# SPDX-License-Identifier: Apache-2.0

"""Whether a host can be called, checked by presence and without a call."""

from __future__ import annotations

import dataclasses
import json
import sys
from typing import TYPE_CHECKING

import pytest

from atif_models.domain.registry import HOSTS, Host
from atif_models.infrastructure import readiness
from atif_models.infrastructure.readiness import (
    HOST_KEY_VARIABLES,
    HostReadiness,
    aws_chain_has_credentials,
    check_host,
    check_hosts,
    host_api_key,
    readiness_hint,
)

if TYPE_CHECKING:
    from pathlib import Path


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


#: A made-up key, and the ways a paste or a keys file leaves whitespace on one.
KEY = "sk-made-up-0001"
PADDED = [KEY + "\n", KEY + "\r", KEY + "\r\n", KEY + " ", " " + KEY, "\t" + KEY, "   ", "\n"]


class TestWhitespaceKey:
    """A key with whitespace at an end is refused before a client is built from it.

    An HTTP client refuses to send such a header value, so every call would
    fail with nothing sent. Saying so here is one line that names the
    variable.
    """

    @pytest.mark.parametrize("value", PADDED, ids=repr)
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
    def test_the_host_is_not_ready_and_the_hint_names_the_variable_and_never_the_value(
        self, host: Host, variable: str, value: str
    ):
        asked: list[int] = []

        def chain() -> bool:
            asked.append(1)
            return True

        report = check_host(host, environ={variable: value}, aws_chain=chain)
        assert (report.ready, report.checked) == (False, True)
        assert report.missing == (), (
            "nothing is unset: the variable holds a value that cannot be sent"
        )
        assert variable in report.hint
        assert "whitespace" in report.hint
        assert KEY not in repr(report)
        assert value not in report.hint
        assert host_api_key(host, {variable: value}) is None
        assert asked == [], "the SDK would send the key it found, so the AWS chain is not asked"

    @pytest.mark.parametrize("static_only", [False, True])
    def test_static_mode_changes_nothing_for_a_key(self, static_only: bool):
        padded = check_host(
            "openai", environ={"OPENAI_API_KEY": KEY + "\n"}, static_only=static_only
        )
        assert (padded.ready, padded.checked) == (False, True)
        clean = check_host("openai", environ={"OPENAI_API_KEY": KEY}, static_only=static_only)
        assert clean == HostReadiness(host="openai", ready=True)
        unset = check_host("openai", environ={}, static_only=static_only)
        assert (unset.ready, unset.checked, unset.missing) == (False, True, ("OPENAI_API_KEY",))

    def test_whitespace_inside_a_key_is_not_this_checks_business(self):
        assert check_host("openai", environ={"OPENAI_API_KEY": "sk made up"}).ready

    def test_the_first_variable_that_is_set_is_the_one_judged(self):
        """Google's SDK prefers ``GOOGLE_API_KEY``, so a good legacy key behind a bad one is not used."""
        env = {"GOOGLE_API_KEY": KEY + " ", "GEMINI_API_KEY": KEY}
        report = check_host("google", environ=env)
        assert report.ready is False
        assert "GOOGLE_API_KEY" in report.hint
        assert host_api_key("google", env) is None


def _raises(error: BaseException):
    def get_credentials(_self: object) -> None:
        raise error

    return get_credentials


class TestAwsChainNeverRaises:
    """Whatever the chain raises is "not ready", named by its class and never by its text."""

    @pytest.mark.parametrize(
        "error",
        [
            FileNotFoundError(2, "No such file or directory: '/nonexistent/bin/helper'"),
            json.JSONDecodeError("Expecting value", "HELPER-OUTPUT", 0),
            PermissionError(13, "Permission denied: '/opt/helper'"),
            RuntimeError("HELPER-OUTPUT"),
        ],
        ids=lambda error: type(error).__name__,
    )
    def test_an_error_that_is_not_botocores_is_not_ready(
        self, error: BaseException, monkeypatch: pytest.MonkeyPatch
    ):
        import botocore.session

        monkeypatch.setattr(botocore.session.Session, "get_credentials", _raises(error))
        assert aws_chain_has_credentials() is False
        report = check_host("bedrock")
        assert (report.ready, report.checked) == (False, True)
        assert type(error).__name__ in report.hint
        assert "HELPER-OUTPUT" not in report.hint
        assert "/nonexistent/bin/helper" not in report.hint
        assert "/opt/helper" not in report.hint
        assert "AWS_BEARER_TOKEN_BEDROCK" in report.hint, "the way in is still named"

    def test_a_helper_program_that_is_missing_is_not_ready(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """The real chain over a profile whose ``credential_process`` names no program."""
        config = tmp_path / "config"
        config.write_text("[default]\ncredential_process = /nonexistent/bin/helper --json\n")
        monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
        assert aws_chain_has_credentials() is False
        report = check_host("bedrock")
        assert report.ready is False
        assert "FileNotFoundError" in report.hint
        assert "/nonexistent/bin/helper" not in report.hint

    def test_a_helper_program_that_prints_no_json_is_not_ready(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        config = tmp_path / "config"
        config.write_text(
            f"[default]\ncredential_process = {sys.executable} -c \"print('HELPER-OUTPUT')\"\n"
        )
        monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
        report = check_host("bedrock")
        assert report.ready is False
        assert "JSONDecodeError" in report.hint
        assert "HELPER-OUTPUT" not in report.hint

    def test_botocores_own_error_is_named_too(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("AWS_PROFILE", "a-profile-that-does-not-exist")
        report = check_host("bedrock")
        assert report.ready is False
        assert "ProfileNotFound" in report.hint
        assert "a-profile-that-does-not-exist" not in report.hint

    def test_the_lookup_reports_what_it_found_and_what_stopped_it(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        import botocore.session

        assert readiness.aws_chain_lookup() == readiness.AwsChainLookup(found=False)
        monkeypatch.setattr(
            botocore.session.Session, "get_credentials", _raises(RuntimeError("HELPER-OUTPUT"))
        )
        assert readiness.aws_chain_lookup() == readiness.AwsChainLookup(
            found=False, failure="RuntimeError"
        )

    def test_the_lookup_says_when_what_stopped_it_was_transient(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """The token service unreachable for a moment says nothing about the credential."""
        import botocore.exceptions as boto
        import botocore.session

        sts = "https://sts.us-east-1.amazonaws.com/"
        throttled = boto.ClientError({"Error": {"Code": "Throttling"}}, "AssumeRole")
        denied = boto.ClientError({"Error": {"Code": "AccessDenied"}}, "AssumeRole")
        cases: list[tuple[Exception, bool]] = [
            (boto.EndpointConnectionError(endpoint_url=sts), True),
            (boto.ReadTimeoutError(endpoint_url=sts), True),
            (throttled, True),
            (denied, False),
            (boto.CredentialRetrievalError(provider="process", error_msg="HELPER-OUTPUT"), False),
            (ConnectionError("not botocore's"), False),
        ]
        for error, transient in cases:
            monkeypatch.setattr(botocore.session.Session, "get_credentials", _raises(error))
            lookup = readiness.aws_chain_lookup()
            assert (lookup.found, lookup.transient) == (False, transient), type(error).__name__
            assert lookup.failure == type(error).__name__
            assert readiness.aws_error_is_transient(error) is transient
            report = check_host("bedrock")
            assert report.ready is False, "not ready either way: no credential was found"
            assert type(error).__name__ in report.hint

    def test_a_chain_given_as_a_plain_predicate_still_works(self):
        assert check_host("bedrock", environ={}, aws_chain=_chain).ready
        assert not check_host("bedrock", environ={}, aws_chain=_no_chain).ready


def _never() -> bool:
    msg = "the AWS credential chain was resolved in static mode"
    raise AssertionError(msg)


def _static(environ: dict[str, str]) -> HostReadiness:
    return check_host("bedrock", environ=environ, aws_chain=_never, static_only=True)


def _files(tmp_path: Path, *, credentials: str = "", config: str = "") -> dict[str, str]:
    """An environment whose AWS files are the two given texts."""
    (tmp_path / "credentials").write_text(credentials)
    (tmp_path / "config").write_text(config)
    return {
        "AWS_SHARED_CREDENTIALS_FILE": str(tmp_path / "credentials"),
        "AWS_CONFIG_FILE": str(tmp_path / "config"),
    }


STATIC_KEYS = (
    "aws_access_key_id = made-up-key-id-0001\naws_secret_access_key = made-up-not-a-secret\n"
)


class TestStaticOnly:
    """The check ``status`` makes: sources that cost nothing and run nothing, or "not checked"."""

    def test_a_bedrock_api_key_is_ready(self):
        report = _static({"AWS_BEARER_TOKEN_BEDROCK": "made-up-bedrock-key"})
        assert report == HostReadiness(host="bedrock", ready=True)

    def test_the_two_static_key_variables_are_ready(self):
        report = _static(
            {"AWS_ACCESS_KEY_ID": "made-up-key-id", "AWS_SECRET_ACCESS_KEY": "made-up"}
        )
        assert (report.ready, report.checked) == (True, True)

    def test_an_access_key_without_its_secret_is_not_a_static_credential(self):
        report = _static({"AWS_ACCESS_KEY_ID": "made-up-key-id"})
        assert (report.ready, report.checked) == (False, False)

    def test_nothing_static_is_not_checked_and_says_why(self):
        report = _static({})
        assert (report.ready, report.checked) == (False, False)
        assert report.missing == ()
        assert "not checked" in report.hint
        assert "AWS_BEARER_TOKEN_BEDROCK" in report.hint

    def test_static_keys_for_the_default_profile_in_the_credentials_file_are_ready(
        self, tmp_path: Path
    ):
        report = _static(_files(tmp_path, credentials=f"[default]\n{STATIC_KEYS}"))
        assert (report.ready, report.checked) == (True, True)

    def test_static_keys_in_the_config_file_are_ready(self, tmp_path: Path):
        env = _files(tmp_path, config=f"[profile work]\n{STATIC_KEYS}")
        assert _static({**env, "AWS_PROFILE": "work"}).ready
        assert _static(env).checked is False, "the default profile has no keys"

    @pytest.mark.parametrize("variable", ["AWS_PROFILE", "AWS_DEFAULT_PROFILE"])
    def test_the_selected_profile_is_the_one_read(self, variable: str, tmp_path: Path):
        env = _files(tmp_path, credentials=f"[work]\n{STATIC_KEYS}")
        assert _static({**env, variable: "work"}).ready
        assert not _static({**env, variable: "other"}).ready
        assert _static({**env, variable: "other"}).checked is False

    def test_half_a_key_pair_in_a_file_is_not_a_static_credential(self, tmp_path: Path):
        env = _files(tmp_path, credentials="[default]\naws_access_key_id = made-up-key-id\n")
        assert _static(env).checked is False

    @pytest.mark.parametrize(
        "setting",
        [
            "credential_process = /nonexistent/bin/helper",
            "role_arn = arn:aws:iam::111122223333:role/made-up\nsource_profile = base",
            "sso_session = corp\nsso_account_id = 111122223333\nsso_role_name = made-up",
            "sso_start_url = https://example.awsapps.com/start",
            "web_identity_token_file = /nonexistent/token\nrole_arn = arn:aws:iam::1:role/x",
            "login_session = arn:aws:iam::111122223333:user/made-up",
        ],
        ids=["process", "role", "sso-session", "sso-legacy", "web-identity", "login"],
    )
    def test_a_profile_that_needs_a_program_or_a_service_is_not_checked(
        self, setting: str, tmp_path: Path
    ):
        """Finding out would run the helper or call a service; ``status`` does neither."""
        report = _static(_files(tmp_path, config=f"[default]\n{setting}\n"))
        assert (report.ready, report.checked) == (False, False)
        assert "not checked" in report.hint
        assert "/nonexistent" not in report.hint
        assert "111122223333" not in report.hint

    def test_keys_in_the_credentials_file_come_before_a_helper_as_they_do_in_the_chain(
        self, tmp_path: Path
    ):
        env = _files(
            tmp_path,
            credentials=f"[default]\n{STATIC_KEYS}",
            config="[default]\ncredential_process = /nonexistent/bin/helper\n",
        )
        assert _static(env).ready

    def test_keys_in_the_config_file_come_after_a_helper_as_they_do_in_the_chain(
        self, tmp_path: Path
    ):
        env = _files(
            tmp_path,
            config=f"[default]\ncredential_process = /nonexistent/bin/helper\n{STATIC_KEYS}",
        )
        assert _static(env).checked is False

    def test_a_role_comes_before_keys_in_either_file_as_it_does_in_the_chain(self, tmp_path: Path):
        env = _files(
            tmp_path,
            credentials=f"[default]\n{STATIC_KEYS}",
            config="[default]\nrole_arn = arn:aws:iam::1:role/x\nsource_profile = base\n",
        )
        assert _static(env).checked is False

    def test_a_web_identity_token_in_the_environment_is_not_checked(self, tmp_path: Path):
        env = _files(tmp_path, credentials=f"[default]\n{STATIC_KEYS}")
        env |= {"AWS_WEB_IDENTITY_TOKEN_FILE": "/nonexistent/token", "AWS_ROLE_ARN": "arn:x"}
        assert _static(env).checked is False

    def test_a_file_that_does_not_parse_is_not_checked(self, tmp_path: Path):
        env = _files(tmp_path, credentials="aws_access_key_id = no section header\n")
        report = _static(env)
        assert (report.ready, report.checked) == (False, False)

    def test_no_secret_from_a_file_reaches_the_report(self, tmp_path: Path):
        env = _files(tmp_path, credentials=f"[default]\n{STATIC_KEYS}")
        assert "made-up-not-a-secret" not in repr(_static(env))
        assert "made-up-key-id-0001" not in repr(_static(env))

    def test_a_padded_bedrock_key_is_refused_in_static_mode_too(self):
        report = _static({"AWS_BEARER_TOKEN_BEDROCK": "made-up-bedrock-key\n"})
        assert (report.ready, report.checked) == (False, True)
        assert "whitespace" in report.hint

    def test_the_real_chain_is_not_resolved_and_no_process_is_started(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """A helper that would leave a file behind if it ran, under the real default chain."""
        marker = tmp_path / "helper-ran"
        config = tmp_path / "config"
        config.write_text(
            "[default]\ncredential_process = "
            f"{sys.executable} -c \"open(r'{marker}', 'w').close()\"\n"
        )
        monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
        report = check_host("bedrock", static_only=True)
        assert (report.ready, report.checked) == (False, False)
        assert not marker.exists()
        check_host("bedrock")
        assert marker.exists(), "anti-vacuity: the full check does run the helper"

    def test_static_mode_agrees_with_the_chain_where_both_can_answer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        (tmp_path / "credentials").write_text(f"[default]\n{STATIC_KEYS}")
        monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "credentials"))
        assert check_host("bedrock", static_only=True).ready
        assert check_host("bedrock").ready

    def test_check_hosts_passes_the_mode_on(self):
        reports = check_hosts(["bedrock", "openai"], environ={}, aws_chain=_never, static_only=True)
        assert [(report.host, report.ready, report.checked) for report in reports] == [
            ("bedrock", False, False),
            ("openai", False, True),
        ]


def test_a_report_says_it_was_checked_unless_told_otherwise() -> None:
    assert HostReadiness(host="openai", ready=True).checked is True
    assert check_host("openai", environ={}).checked is True

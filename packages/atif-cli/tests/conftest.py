# SPDX-License-Identifier: Apache-2.0

"""Pytest conftest: re-exports shared fixtures from cli_fixtures and listing_fixtures (unique names avoid cross-package conftest collisions)."""

import json
from collections.abc import Iterator

import pytest
from cli_fixtures import *  # noqa: F403
from listing_fixtures import *  # noqa: F403

#: The opening of the audit prompt this package's tests write, and the setting
#: that names it. No built-in rule gives ``audit_prompt``, so a session is a
#: ``turn_audit`` only where ``ATIF_SQL_AUTHOR_PREFIX_RULES`` says which
#: opening an audit prompt has.
AUDIT_PROMPT = "Audit this turn"
AUTHOR_PREFIX_RULES_VARIABLE = "ATIF_SQL_AUTHOR_PREFIX_RULES"
AUDIT_RULES_SETTING = json.dumps([["audit_prompt", AUDIT_PROMPT]])


@pytest.fixture(scope="module", autouse=True)
def audit_rule_configured() -> Iterator[None]:
    """Every module here runs as an installation that names one opening of its own.

    Module scope, so the corpora and lakes a module builds once are built
    under the rule too. A test of the unconfigured default removes the
    variable itself.
    """
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(AUTHOR_PREFIX_RULES_VARIABLE, AUDIT_RULES_SETTING)
        yield


#: Every variable through which a process can come to hold AWS credentials.
_AWS_CREDENTIAL_VARIABLES = (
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

#: The variables the vendors' own SDKs read a key from: the model hosts
#: ``openai``, ``anthropic`` and ``google``, and the embedding providers
#: ``openai``, ``google`` and ``cohere-api``. ``ANTHROPIC_AUTH_TOKEN`` is the
#: Anthropic SDK's bearer-token alternative to its API key.
_API_KEY_VARIABLES = (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "GOOGLE_API_KEY",
    "GEMINI_API_KEY",
    "CO_API_KEY",
)

#: The variables that send a vendor SDK's requests to another endpoint when a
#: client is built without one. atif-sql's adapters name each vendor's own
#: endpoint, so these do not move its calls; a developer's shell can hold them
#: for another tool, and the tests run without them all the same, so that a
#: client built any other way has no gateway to reach.
_BASE_URL_VARIABLES = (
    "OPENAI_BASE_URL",
    "ANTHROPIC_BASE_URL",
)


@pytest.fixture(autouse=True)
def no_model_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """No test in this package holds a credential that a paid model call could bill.

    ``embed``, ``analyze --no-dry-run`` and ``search`` in its ``hybrid`` and
    ``dense`` modes call a paid model when the environment lets them: on
    Amazon Bedrock with AWS credentials, or on a vendor's own API with that
    vendor's key. The tests replace those calls with stand-ins, and one that
    forgot to, or a command line that came to mean something new, must fail
    on a missing credential and never spend. A test that needs a credential
    to be present sets a made-up one itself, after this fixture.
    """
    for name in (*_AWS_CREDENTIAL_VARIABLES, *_API_KEY_VARIABLES, *_BASE_URL_VARIABLES):
        monkeypatch.delenv(name, raising=False)
    nowhere = tmp_path_factory.getbasetemp() / "no-aws-files"
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(nowhere / "credentials"))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(nowhere / "config"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")

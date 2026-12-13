# SPDX-License-Identifier: Apache-2.0

"""Pytest conftest: re-exports shared fixtures from cli_fixtures and listing_fixtures (unique names avoid cross-package conftest collisions)."""

import pytest
from cli_fixtures import *  # noqa: F403
from listing_fixtures import *  # noqa: F403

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


@pytest.fixture(autouse=True)
def no_aws_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """No test in this package holds a credential that a call to Amazon Bedrock could bill.

    ``embed``, ``analyze`` and ``search`` in its ``hybrid`` and ``dense``
    modes call a paid model when the environment lets them. The tests replace
    those calls with stand-ins, and one that forgot to, or a command line
    that came to mean something new, must fail on a missing credential and
    never spend. A test that needs credentials to be present sets made-up
    ones itself, after this fixture.
    """
    for name in _AWS_CREDENTIAL_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    nowhere = tmp_path_factory.getbasetemp() / "no-aws-files"
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(nowhere / "credentials"))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(nowhere / "config"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")

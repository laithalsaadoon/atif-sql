# SPDX-License-Identifier: Apache-2.0

"""Whether a model host can be called, checked without calling it.

Each host's credential lives where that host's SDK looks for it, never in an
``ATIF_SQL_`` setting: an API key variable for the vendors' own APIs, and for
Amazon Bedrock either a Bedrock API key or whatever the AWS SDK's default
credential chain finds. :func:`check_host` answers "is one there?" before a
paid run starts, so a missing key is one line naming the variable instead of
a failure on every call.

The adapter's clients send these credentials and no other. A vendor's key is
handed to its client, which then consults nothing else its SDK could find by
itself (``ANTHROPIC_AUTH_TOKEN``, a stored profile), and an empty variable is
no key to either side. So "ready" here and "has something to send" there are
one question with one answer.

The check reads presence only. Nothing here returns, logs or formats a
credential value, apart from :func:`host_api_key`, which hands the key to the
adapter that sends it.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import TYPE_CHECKING

from atif_models.domain.registry import HOSTS, Host

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

#: The environment variables that hold each host's key, in the order the
#: host's SDK prefers them. Google's SDK reads ``GOOGLE_API_KEY`` first and
#: ``GEMINI_API_KEY`` second. Bedrock's is the Bedrock API key (a bearer
#: token); AWS credentials from the default chain serve it as well.
HOST_KEY_VARIABLES: dict[Host, tuple[str, ...]] = {
    "bedrock": ("AWS_BEARER_TOKEN_BEDROCK",),
    "openai": ("OPENAI_API_KEY",),
    "anthropic": ("ANTHROPIC_API_KEY",),
    "google": ("GOOGLE_API_KEY", "GEMINI_API_KEY"),
}

#: What to do about a host that is not ready, one sentence per host.
_HINTS: dict[Host, str] = {
    "bedrock": (
        "give the AWS SDK credentials it can find (AWS_PROFILE, or AWS_ACCESS_KEY_ID "
        "with AWS_SECRET_ACCESS_KEY, or an instance or container role), or set "
        "AWS_BEARER_TOKEN_BEDROCK to an Amazon Bedrock API key"
    ),
    "openai": "set OPENAI_API_KEY to an OpenAI API key",
    "anthropic": "set ANTHROPIC_API_KEY to an Anthropic API key",
    "google": "set GOOGLE_API_KEY or GEMINI_API_KEY to a Gemini API key",
}


@dataclass(frozen=True, slots=True)
class HostReadiness:
    """Whether one host has a credential to send.

    ``missing`` names the variables that are unset when the host is not
    ready; setting any one of them makes it ready. ``hint`` is the sentence
    to show the person, and is empty for a ready host. Neither ever holds a
    value.
    """

    host: Host
    ready: bool
    missing: tuple[str, ...] = ()
    hint: str = ""


def readiness_hint(host: Host) -> str:
    """The one sentence that says how to give ``host`` a credential."""
    return _HINTS[host]


def host_api_key(host: Host, environ: Mapping[str, str] | None = None) -> str | None:
    """The key ``host``'s variables hold, or ``None`` when none is set.

    For the adapter alone, which passes it to the host's SDK. An empty
    variable counts as unset.
    """
    env = os.environ if environ is None else environ
    return next((env[name] for name in HOST_KEY_VARIABLES[host] if env.get(name)), None)


def aws_chain_has_credentials() -> bool:
    """True when the AWS SDK's default credential chain yields credentials.

    The same chain the Bedrock clients sign with: environment variables, the
    shared config and credentials files, a container or instance role. It
    can read files and ask the instance metadata service; it sends nothing
    to Amazon Bedrock. A chain that fails to load (a profile that does not
    exist, a half-written credential) counts as no credentials.
    """
    from botocore.exceptions import BotoCoreError
    from botocore.session import Session

    try:
        return Session().get_credentials() is not None
    except BotoCoreError:
        return False


def check_host(
    host: Host,
    *,
    environ: Mapping[str, str] | None = None,
    aws_chain: Callable[[], bool] = aws_chain_has_credentials,
) -> HostReadiness:
    """Report whether ``host`` has a credential, by presence alone.

    A vendor's API is ready when one of its key variables is set. Bedrock is
    ready when its API key variable is set or ``aws_chain`` finds
    credentials; the chain is consulted only when the variable is unset.
    """
    if host_api_key(host, environ) is not None or (host == "bedrock" and aws_chain()):
        return HostReadiness(host=host, ready=True)
    return HostReadiness(
        host=host, ready=False, missing=HOST_KEY_VARIABLES[host], hint=readiness_hint(host)
    )


def check_hosts(
    hosts: Iterable[Host],
    *,
    environ: Mapping[str, str] | None = None,
    aws_chain: Callable[[], bool] = aws_chain_has_credentials,
) -> list[HostReadiness]:
    """:func:`check_host` for each distinct host, in the registry's host order."""
    wanted = set(hosts)
    return [
        check_host(host, environ=environ, aws_chain=aws_chain) for host in HOSTS if host in wanted
    ]


__all__ = [
    "HOST_KEY_VARIABLES",
    "HostReadiness",
    "aws_chain_has_credentials",
    "check_host",
    "check_hosts",
    "host_api_key",
    "readiness_hint",
]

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
one question with one answer. A key with whitespace at an end (a line break
from a paste or a keys file) is refused on both sides too: an HTTP client
will not send such a header, so every call would fail with nothing sent.

Two depths. The full check asks the AWS SDK's credential chain, which can
run a profile's ``credential_process`` program, call IAM Identity Center or
the Security Token Service, or ask the instance metadata service. The static
check (``static_only=True``) is for a caller that must start nothing and
call nothing, a status display for one: it reads the environment and the two
AWS files for credentials that are simply written down, and reports "not
checked" when only the chain could tell.

The check reads presence only. Nothing here returns, logs or formats a
credential value, apart from :func:`host_api_key`, which hands the key to the
adapter that sends it.
"""

from __future__ import annotations

import configparser
import os
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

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

#: Profile settings that make the AWS chain get credentials from a role, from
#: IAM Identity Center or from a web identity token. Each is consulted before
#: keys written in either file, and each calls a service.
_PROFILE_NEEDS_A_SERVICE = (
    "role_arn",
    "web_identity_token_file",
    "sso_session",
    "sso_start_url",
    "sso_account_id",
    "sso_role_name",
)

#: Profile settings the chain consults after keys in the credentials file and
#: before keys in the config file: a sign-in session, which calls a service,
#: and a helper program, which the chain runs.
_PROFILE_BEFORE_CONFIG_KEYS = ("login_session", "credential_process")

#: The static check's reason when no source says anything either way.
_NOTHING_STATIC = (
    "no AWS_BEARER_TOKEN_BEDROCK, no AWS_ACCESS_KEY_ID with AWS_SECRET_ACCESS_KEY, and no "
    "keys for the selected profile in the shared credentials or config file"
)

#: botocore's base classes for a failure of the network between here and an
#: AWS service, by name: a connection that did not open, timed out or closed.
_BOTOCORE_TRANSIENT_BASES = frozenset({"ConnectionError", "HTTPClientError"})

#: Error codes with which an AWS service says "slow down" or "try again": the
#: throttling and transient codes of botocore's standard retry mode.
_AWS_THROTTLE_CODES = frozenset(
    {
        "Throttling",
        "ThrottlingException",
        "ThrottledException",
        "RequestThrottledException",
        "TooManyRequestsException",
        "ProvisionedThroughputExceededException",
        "TransactionInProgressException",
        "RequestLimitExceeded",
        "BandwidthLimitExceeded",
        "LimitExceededException",
        "RequestThrottled",
        "SlowDown",
        "PriorRequestNotComplete",
        "EC2ThrottledException",
        "RequestTimeout",
        "RequestTimeoutException",
    }
)

#: HTTP statuses of an AWS service's own transient failures.
_AWS_TRANSIENT_STATUSES = frozenset({429, 500, 502, 503, 504})

#: What the static check did not look at, said once.
_NOT_CONSULTED = (
    "the rest of the AWS credential chain (a role, IAM Identity Center, a credential helper, "
    "an instance or container role) was not consulted, because that can run a program or "
    "call a service"
)


@dataclass(frozen=True, slots=True)
class HostReadiness:
    """Whether one host has a credential to send.

    ``missing`` names the variables that are unset when the host is not
    ready for want of one; setting any one of them makes it ready. It is
    empty when a variable is set to a value that cannot be sent. ``hint`` is
    the sentence to show the person, and is empty for a ready host. Neither
    ever holds a value.

    ``checked`` is False when the question was not settled: the static check
    found no credential written down and did not consult the AWS chain. Such
    a report has ``ready`` False, which then means "not known to be ready",
    and its ``hint`` gives the reason.
    """

    host: Host
    ready: bool
    missing: tuple[str, ...] = ()
    hint: str = ""
    checked: bool = True


@dataclass(frozen=True, slots=True)
class AwsChainLookup:
    """What asking the AWS SDK's default credential chain came to.

    ``failure`` is the class name of the exception that stopped the lookup,
    and is empty when the chain ran to its end. It is a name alone: the
    exception's text can quote a helper program's output or a file's
    content. ``transient`` says the failure is one another attempt may not
    meet (:func:`aws_error_is_transient`), so it tells nothing about whether
    a credential exists.
    """

    found: bool
    failure: str = ""
    transient: bool = False


def readiness_hint(host: Host) -> str:
    """The one sentence that says how to give ``host`` a credential."""
    return _HINTS[host]


def _key_variable(host: Host, env: Mapping[str, str]) -> str | None:
    """The first of ``host``'s key variables that is set to anything, or ``None``."""
    return next((name for name in HOST_KEY_VARIABLES[host] if env.get(name)), None)


def _sendable(value: str) -> bool:
    """True when ``value`` can go in a request header as it is: no whitespace at either end."""
    return value == value.strip()


def host_api_key(host: Host, environ: Mapping[str, str] | None = None) -> str | None:
    """The key ``host``'s variables hold, or ``None`` when there is none to send.

    For the adapter alone, which passes it to the host's SDK. An empty
    variable counts as unset. The first variable that is set is the one the
    host's SDK would read, so it decides: when its value has whitespace at an
    end, or is nothing but whitespace, there is no key to send, and a later
    variable is not used in its place.
    """
    env = os.environ if environ is None else environ
    variable = _key_variable(host, env)
    if variable is None or not _sendable(env[variable]):
        return None
    return env[variable]


def aws_error_is_transient(exc: BaseException) -> bool:
    """True when ``exc`` is an AWS SDK error that another attempt may not meet.

    A connection to an AWS service that did not open, timed out or closed
    (botocore's ``ConnectionError`` and ``HTTPClientError`` families), and a
    ``ClientError`` in which the service throttles or reports a failure of
    its own. Everything else botocore raises while it finds credentials is
    about the credentials, and so is every error that is not botocore's.
    Told by class and module names, so botocore is not imported to ask.
    """
    bases = {base.__name__ for base in type(exc).__mro__ if base.__module__.startswith("botocore")}
    if bases & _BOTOCORE_TRANSIENT_BASES:
        return True
    response = getattr(exc, "response", None)
    if "ClientError" not in bases or not isinstance(response, dict):
        return False
    answer = cast("dict[str, Any]", response)
    code = (answer.get("Error") or {}).get("Code")
    status = (answer.get("ResponseMetadata") or {}).get("HTTPStatusCode")
    return code in _AWS_THROTTLE_CODES or status in _AWS_TRANSIENT_STATUSES


def aws_chain_lookup() -> AwsChainLookup:
    """Ask the AWS SDK's default credential chain for credentials; never raises.

    The same chain the Bedrock clients sign with: environment variables, the
    shared config and credentials files, a role, IAM Identity Center, a
    profile's ``credential_process`` program, a container or instance role.
    It can read files, run that program and call AWS's token and metadata
    services; it sends nothing to Amazon Bedrock.

    Any exception is "no credentials", with its class in ``failure``.
    botocore raises its own classes for a profile that does not exist or a
    half-written credential, and lets a helper program's errors through as
    they are: ``FileNotFoundError`` for a program that is missing, a JSON
    error for output it cannot parse.
    """
    from botocore.session import Session

    try:
        return AwsChainLookup(found=Session().get_credentials() is not None)
    except Exception as exc:  # noqa: BLE001 — a check that raises is a traceback where one line belongs
        return AwsChainLookup(
            found=False, failure=type(exc).__name__, transient=aws_error_is_transient(exc)
        )


def aws_chain_has_credentials() -> bool:
    """True when the AWS SDK's default credential chain yields credentials; never raises.

    :func:`aws_chain_lookup` without the reason: a chain that fails, in
    whatever way, counts as no credentials.
    """
    return aws_chain_lookup().found


def _profile_settings(path: str, profile: str, *, config_file: bool) -> dict[str, str]:
    """The settings ``profile`` has in one AWS file, or nothing when the file is absent.

    The credentials file names a profile ``[name]``. The config file names
    it ``[profile name]``, and the default one ``[default]`` as well. Only
    the file's text is read: nothing a setting names is opened or run.
    Raises ``configparser.Error`` or ``ValueError`` for a file that does not
    parse.
    """
    parser = configparser.RawConfigParser()
    parser.read(Path(path).expanduser(), encoding="utf-8")
    settings: dict[str, str] = {}
    for section in map(str, parser.sections()):
        words = (
            shlex.split(section) if config_file and section != "default" else ["profile", section]
        )
        if words == ["profile", profile]:
            settings.update(parser.items(section))
    return settings


def _has_keys(settings: Mapping[str, str]) -> bool:
    """True when ``settings`` holds both halves of a static key pair."""
    return bool(settings.get("aws_access_key_id") and settings.get("aws_secret_access_key"))


def _static_gap(env: Mapping[str, str]) -> str | None:
    """Why no AWS credential is written down for ``env``, or ``None`` when one is.

    Follows the order of the AWS SDK's chain as far as static sources go,
    and stops at the first source that would need a program or a service:

    1. ``AWS_ACCESS_KEY_ID`` with ``AWS_SECRET_ACCESS_KEY``.
    2. A web identity token, or a selected profile that names a role or IAM
       Identity Center: a reason.
    3. Keys for the selected profile in the shared credentials file.
    4. A selected profile with a sign-in session or a ``credential_process``:
       a reason.
    5. Keys for the selected profile in the config file.

    The selected profile is ``AWS_DEFAULT_PROFILE``, then ``AWS_PROFILE``,
    then ``default``, as botocore reads them. A reason names what was found
    and never a value, a path or a profile.
    """
    if env.get("AWS_ACCESS_KEY_ID") and env.get("AWS_SECRET_ACCESS_KEY"):
        return None
    if env.get("AWS_WEB_IDENTITY_TOKEN_FILE"):
        return "AWS_WEB_IDENTITY_TOKEN_FILE names a token to exchange for a role"
    profile = env.get("AWS_DEFAULT_PROFILE") or env.get("AWS_PROFILE") or "default"
    try:
        shared = _profile_settings(
            env.get("AWS_SHARED_CREDENTIALS_FILE") or "~/.aws/credentials",
            profile,
            config_file=False,
        )
        config = _profile_settings(
            env.get("AWS_CONFIG_FILE") or "~/.aws/config", profile, config_file=True
        )
    except (configparser.Error, ValueError, OSError, RuntimeError):
        return "an AWS config or credentials file could not be read as one"
    merged = {**config, **shared}
    steps: tuple[tuple[bool, str | None], ...] = (
        (
            any(merged.get(name) for name in _PROFILE_NEEDS_A_SERVICE),
            "the selected AWS profile takes a role or signs in through a service",
        ),
        (_has_keys(shared), None),
        (
            any(merged.get(name) for name in _PROFILE_BEFORE_CONFIG_KEYS),
            "the selected AWS profile signs in or runs a credential helper",
        ),
        (_has_keys(config), None),
    )
    return next((outcome for applies, outcome in steps if applies), _NOTHING_STATIC)


def _static_aws(env: Mapping[str, str]) -> HostReadiness:
    """The bedrock report from what is written down alone: ready, or not checked and why.

    Nothing is run and nothing is called, so a credential only the chain
    could produce is neither found nor ruled out: the report then has
    ``checked`` False and the reason in its hint.
    """
    reason = _static_gap(env)
    if reason is None:
        return HostReadiness(host="bedrock", ready=True)
    hint = f"not checked: {reason}; {_NOT_CONSULTED}"
    return HostReadiness(host="bedrock", ready=False, checked=False, hint=hint)


def check_host(
    host: Host,
    *,
    environ: Mapping[str, str] | None = None,
    aws_chain: Callable[[], bool | AwsChainLookup] = aws_chain_lookup,
    static_only: bool = False,
) -> HostReadiness:
    """Report whether ``host`` has a credential, by presence alone.

    A vendor's API is ready when one of its key variables is set. Bedrock is
    ready when its API key variable is set or ``aws_chain`` finds
    credentials; the chain is consulted only when the variable is unset. A
    chain that fails is not ready, and the hint names the class of what it
    raised.

    A key variable set to a value with whitespace at an end, or to nothing
    but whitespace, is not ready whatever else is set: it is what the host's
    SDK would read, and it cannot be sent. The hint names the variable and
    never shows the value.

    ``static_only`` changes the Bedrock check alone, and only when its API
    key variable is unset: :func:`_static_aws` reads what is written down
    instead of asking ``aws_chain``, and a report it cannot settle has
    ``checked`` False. In that mode nothing is run and nothing is called.
    """
    env = os.environ if environ is None else environ
    variable = _key_variable(host, env)
    if variable is not None:
        if _sendable(env[variable]):
            return HostReadiness(host=host, ready=True)
        hint = (
            f"{variable} holds whitespace at an end of its value (a space, a tab or a line "
            "break), or nothing but whitespace; set it to the key alone"
        )
        return HostReadiness(host=host, ready=False, hint=hint)
    hint = readiness_hint(host)
    if host == "bedrock":
        if static_only:
            return _static_aws(env)
        found = aws_chain()
        lookup = found if isinstance(found, AwsChainLookup) else AwsChainLookup(found=found)
        if lookup.found:
            return HostReadiness(host=host, ready=True)
        if lookup.failure:
            hint = f"{hint}; the AWS credential chain stopped on an error ({lookup.failure})"
    return HostReadiness(host=host, ready=False, missing=HOST_KEY_VARIABLES[host], hint=hint)


def check_hosts(
    hosts: Iterable[Host],
    *,
    environ: Mapping[str, str] | None = None,
    aws_chain: Callable[[], bool | AwsChainLookup] = aws_chain_lookup,
    static_only: bool = False,
) -> list[HostReadiness]:
    """:func:`check_host` for each distinct host, in the registry's host order."""
    wanted = set(hosts)
    return [
        check_host(host, environ=environ, aws_chain=aws_chain, static_only=static_only)
        for host in HOSTS
        if host in wanted
    ]


__all__ = [
    "HOST_KEY_VARIABLES",
    "AwsChainLookup",
    "HostReadiness",
    "aws_chain_has_credentials",
    "aws_chain_lookup",
    "aws_error_is_transient",
    "check_host",
    "check_hosts",
    "host_api_key",
    "readiness_hint",
]

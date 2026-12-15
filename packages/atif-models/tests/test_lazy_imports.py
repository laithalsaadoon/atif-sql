# SPDX-License-Identifier: Apache-2.0

"""What importing and building loads: nothing heavy early, and one host's SDK at most.

Each probe runs in a fresh interpreter, because ``sys.modules`` in the test
process already holds whatever an earlier test imported. Three steps are
pinned:

1. ``import atif_models``, its domain, its settings, its readiness check and
   its factory load neither pydantic-ai nor any host's SDK.
2. Building a provider loads pydantic-ai and still no host's SDK: a dry run
   holds a provider and never calls it.
3. Building the model for one host, which the first call does, loads that
   host's SDK and no other host's.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

#: Top-level modules of the host SDKs and of the AWS SDK the Bedrock clients sign with.
SDKS = ("openai", "anthropic", "google.genai", "boto3", "botocore")

_REPORT = (
    "import sys\n"
    f"watched = {(*SDKS, 'pydantic_ai', 'httpx2')!r}\n"
    "print('|'.join(name for name in watched if name in sys.modules))\n"
)


def _loaded(probe: str) -> set[str]:
    """Run ``probe`` in a fresh interpreter; return which watched modules it left loaded."""
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("AWS_", "OPENAI_", "ANTHROPIC_", "GOOGLE_", "GEMINI_", "ATIF_SQL_"))
    }
    env.update(
        OPENAI_API_KEY="sk-test-not-a-key",
        ANTHROPIC_API_KEY="sk-ant-test-not-a-key",
        GOOGLE_API_KEY="g-test-not-a-key",
        AWS_ACCESS_KEY_ID="AKIATESTTESTTESTTEST",
        AWS_SECRET_ACCESS_KEY="test-not-a-secret",
        AWS_CONFIG_FILE="/nonexistent/aws/config",
        AWS_SHARED_CREDENTIALS_FILE="/nonexistent/aws/credentials",
        AWS_EC2_METADATA_DISABLED="true",
    )
    result = subprocess.run(  # noqa: S603 — argv is this interpreter plus a literal probe
        [sys.executable, "-c", probe + _REPORT],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env=env,
    )
    assert result.returncode == 0, result.stderr[-800:]
    return set(filter(None, result.stdout.strip().split("|")))


def test_importing_the_package_and_its_settings_loads_no_client_library() -> None:
    probe = (
        "import atif_models\n"
        "from atif_models.domain import ports, registry\n"
        "from atif_models.infrastructure import providers, readiness, settings\n"
        "spec = settings.LlmSettings(_env_file=None).spec_for('review')\n"
        "readiness.check_host('openai')\n"
    )
    assert _loaded(probe) == set()


def test_checking_bedrocks_readiness_loads_the_aws_sdk_core_and_nothing_else() -> None:
    probe = (
        "from atif_models.infrastructure import readiness\n"
        "assert readiness.check_host('bedrock').ready\n"
    )
    assert _loaded(probe) == {"botocore"}


def test_the_static_bedrock_check_loads_no_sdk_at_all() -> None:
    """The check a status display makes reads the environment and two files, with no SDK."""
    probe = (
        "from atif_models.infrastructure import readiness\n"
        "report = readiness.check_host('bedrock', static_only=True)\n"
        "assert report.ready and report.checked\n"
    )
    assert _loaded(probe) == set()


@pytest.mark.parametrize(
    "target",
    [
        "bedrock:gpt-6-luna",
        "bedrock:claude-haiku-5-5",
        "openai:gpt-6-luna",
        "google:gemini-4-carbon",
    ],
)
def test_building_a_provider_loads_pydantic_ai_and_no_host_sdk(target: str) -> None:
    probe = (
        "from atif_models.domain.registry import resolve_model\n"
        "from atif_models.infrastructure.providers import build_structured_provider\n"
        f"build_structured_provider(resolve_model({target!r}), region='us-east-1')\n"
    )
    assert _loaded(probe) == {"pydantic_ai", "httpx2"}


@pytest.mark.parametrize(
    ("target", "sdks"),
    [
        ("openai:gpt-6-luna", {"openai"}),
        ("anthropic:claude-haiku-5-5", {"anthropic"}),
        ("google:gemini-4-hydrogen", {"google.genai"}),
        ("bedrock:gpt-6-luna", {"openai", "botocore"}),
        ("bedrock:claude-haiku-5-5", {"anthropic", "botocore", "boto3"}),
    ],
)
def test_building_one_hosts_model_loads_that_hosts_sdk_and_no_other(
    target: str, sdks: set[str]
) -> None:
    probe = (
        "from atif_models.domain.registry import resolve_model\n"
        "from atif_models.infrastructure.pydantic_ai_provider import build_model\n"
        f"build_model(resolve_model({target!r}), region='us-east-1')\n"
    )
    loaded = _loaded(probe) & set(SDKS)
    assert loaded >= sdks - {"boto3"}, "the host's own SDK is what the model is built from"
    assert loaded <= sdks, f"another host's SDK was loaded: {sorted(loaded - sdks)}"


def test_the_probe_sees_a_module_that_is_loaded() -> None:
    """Anti-vacuity: an import the probe makes shows up in its report."""
    assert _loaded("import openai\n") >= {"openai"}
    assert "anthropic" in _loaded("import anthropic\n")

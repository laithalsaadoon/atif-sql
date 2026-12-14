# SPDX-License-Identifier: Apache-2.0

"""Fresh-interpreter lean-import gate.

A bare ``import atif_cli.app`` must not pull duckdb or harbor: the fast path
(``schema`` / ``--help`` / ``--version``) needs neither, and each costs
hundreds of ms of import time. Heavy imports belong inside the command
bodies that use them.
"""

from __future__ import annotations

import subprocess
import sys

#: Modules that must NOT load on a bare ``import atif_cli.app``.
_FORBIDDEN_EAGER_IMPORTS = (
    "duckdb",
    "harbor",
    "atif_converter",
    "atif_duck.infrastructure",
    # atif-analytics drags polars and atif-models' settings; the analyze
    # command defers it into its body.
    "atif_analytics",
    "polars",
    # VSS stack: atif_embed's store loads duckdb and pyarrow, boto3 costs
    # hundreds of ms; both belong inside the embed/search command bodies.
    "atif_embed",
    "boto3",
    "polars",
    # The local embedding stack (the optional `local` extra): only `embed` and
    # `search` with the gemma provider need it, loaded by name inside the
    # adapter. numpy is in the dev environment too, so this entry holds on
    # every run, with or without the extra.
    "onnxruntime",
    "tokenizers",
    "numpy",
    "huggingface_hub",
    # The model hosts' and the hosted embedding providers' client stack:
    # pydantic-ai, the vendor SDKs it drives and its HTTP client. Only
    # `analyze --no-dry-run`, `embed` and an embedding `search` call a hosted
    # model, so each loads inside the adapter that makes the call.
    "pydantic_ai",
    "openai",
    "anthropic",
    "google.genai",
    "httpx2",
    "cohere",
)


def test_cli_import_is_lean() -> None:
    probe = (
        "import sys; import atif_cli.app; "
        f"forbidden = {_FORBIDDEN_EAGER_IMPORTS!r}; "
        "leaked = sorted(m for m in sys.modules "
        "if m in forbidden or any(m.startswith(f + '.') for f in forbidden)); "
        "print('|'.join(leaked))"
    )
    result = subprocess.run(  # noqa: S603 — argv is this interpreter plus a literal probe
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, f"import probe failed: {result.stderr[:500]}"
    leaked = [m for m in result.stdout.strip().split("|") if m]
    assert not leaked, (
        f"atif_cli.app eagerly imported heavy modules ({leaked}); "
        "defer the import into the command body that uses it"
    )

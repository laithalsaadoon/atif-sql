# SPDX-License-Identifier: Apache-2.0

"""Fresh-interpreter lean-import gate.

A bare ``import atif_cli.app`` must not pull duckdb or harbor: the fast path
(``schema`` / ``--help`` / ``--version``) needs neither, and each costs
hundreds of ms of import time. Heavy imports belong inside the command
bodies that use them.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest
from cli_fixtures import write_synthetic_session

from atif_cli.app import materialize
from atif_cli.output import OutputFormat

if TYPE_CHECKING:
    from pathlib import Path

#: Modules that must NOT load on a bare ``import atif_cli.app``.
_FORBIDDEN_EAGER_IMPORTS = (
    "duckdb",
    "harbor",
    # The official ATIF SDK and the pydantic models it loads: only the lake
    # loader and `ingest` read a document, inside their bodies.
    "atif",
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


#: The packages a command can reach a paid host through, and the three
#: workspace packages that load them: what :func:`_loaded_by` reports on.
_WATCHED = (
    "pydantic_ai",
    "openai",
    "anthropic",
    "google.genai",
    "httpx2",
    "cohere",
    "boto3",
    "botocore",
    "atif_models",
    "atif_analytics",
    "atif_embed",
)

#: Runs one ``atif-sql`` command line in this interpreter through ``main``,
#: with the command's own output set aside, then prints which watched
#: packages are loaded. The command line and the watched names arrive as JSON
#: arguments.
_COMMAND_PROBE = """
import contextlib, io, json, sys
argv, watched = json.loads(sys.argv[1]), json.loads(sys.argv[2])
import atif_cli.app as app
sys.argv = ["atif-sql", *argv]
code = 0
try:
    with contextlib.redirect_stdout(io.StringIO()):
        app.main()
except SystemExit as stop:
    code = stop.code
loaded = sorted(
    name for name in watched
    if any(module == name or module.startswith(name + ".") for module in sys.modules)
)
print(json.dumps({"exit": code, "loaded": loaded}))
"""


@pytest.fixture
def corpus_roots(tmp_path: Path) -> list[str]:
    """One synthetic session, materialized: the root flags a command line reads it with."""
    source, root = tmp_path / "projects", tmp_path / "corpus"
    write_synthetic_session(source, "aaaaaaaa-0000-4000-8000-00000000000a")
    with contextlib.redirect_stdout(io.StringIO()):
        materialize(source_root=source, corpus_root=root, fmt=OutputFormat.JSON)
    return ["--source-root", str(source), "--corpus-root", str(root)]


def _loaded_by(argv: list[str]) -> set[str]:
    """The watched packages a fresh interpreter holds after it ran ``atif-sql argv``.

    The interpreter gets this process's environment, which the package's
    fixtures have cleared of every credential and pointed at scratch roots.
    """
    result = subprocess.run(  # noqa: S603 — argv is this interpreter plus a literal probe
        [sys.executable, "-c", _COMMAND_PROBE, json.dumps(argv), json.dumps(_WATCHED)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env=dict(os.environ),
    )
    assert result.returncode == 0, f"command probe failed: {result.stderr[-800:]}"
    report = json.loads(result.stdout.strip().splitlines()[-1])
    assert report["exit"] == 0, f"`atif-sql {' '.join(argv)}` exited {report['exit']}"
    return set(report["loaded"])


class TestWhatACommandLoads:
    """Which client libraries a whole command leaves loaded, each in a fresh interpreter.

    A command that calls no paid host should not hold the means to. The
    sets are exact, so a library that starts loading, or stops, shows here.
    """

    def test_sessions_loads_no_model_package_and_no_client_library(
        self, corpus_roots: list[str]
    ) -> None:
        root = corpus_roots[2:]
        assert _loaded_by(["sessions", *root, "--no-lake", "--format", "json"]) == set()

    def test_status_loads_the_settings_packages_and_no_client_library(
        self, corpus_roots: list[str]
    ) -> None:
        """Its host check reads variables and two AWS files, and needs no SDK for that."""
        assert _loaded_by(["status", *corpus_roots, "--format", "json"]) == {
            "atif_analytics",
            "atif_embed",
            "atif_models",
        }

    def test_a_dry_run_of_analyze_loads_pydantic_ai_and_no_vendor_sdk(
        self, corpus_roots: list[str]
    ) -> None:
        """The pipelines import the adapter, and with it pydantic-ai and its HTTP client.

        They did before a host could be chosen. A dry run builds no client,
        so no vendor's SDK and no AWS SDK is loaded.
        """
        root = corpus_roots[2:]
        assert _loaded_by(["analyze", *root, "--no-lake", "--format", "json"]) == {
            "atif_analytics",
            "atif_models",
            "httpx2",
            "pydantic_ai",
        }

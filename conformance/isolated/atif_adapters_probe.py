# SPDX-License-Identifier: Apache-2.0

"""Run one ``atif`` SDK release's own adapters and validator, from inside an environment that holds it.

The oracle leg (``atif_conformance.legs.oracle``) runs this file two ways:
with the workspace's interpreter, which holds the SDK release ``uv.lock``
pins, and through ``uv run --isolated --no-project --with 'atif[pydantic]==X'``
for another release. So it imports the standard library and ``atif`` and
nothing from this repository. The leg does every comparison; this file only
does what needs the SDK:

* converts each session file the request lists with the SDK's built-in
  adapter for its format (``claude-code`` or ``codex``), one call per file,
  into the destination the request names;
* asks the SDK's validator about each document it wrote and about each
  document the request lists under ``validate`` (this repository's own
  output), and keeps every finding's rule, severity, place and message.

The request is one JSON file::

    {"convert": [{"source": "...", "destination": "...", "format": "codex"}], "validate": ["..."]}

The answer is one JSON object on the last line of stdout. A conversion that
raised is an answer, with the exception's type and message, and so is a
document the validator could not read. A release whose adapters cannot be
imported (``atif.adapters`` arrived with 2.0.0) says so under
``adapters_error`` and converts nothing, so the leg reports that it could not
look instead of one failure per file. The exit code is 0 when the SDK is
installed, whatever the files did, and 2 when it is not.
"""

from __future__ import annotations

import argparse
import importlib
import importlib.metadata
import json
import platform
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence

#: The version of the answer's layout; the leg refuses an answer it was not written for.
PROBE_VERSION = 1

SDK_DISTRIBUTION = "atif"
#: Where a release keeps its built-in adapters.
ADAPTERS_MODULE = "atif.adapters"
#: The reader's bounds for a document: a line and a document of a long session with
#: hundreds of subagents stay under them, as under the converter's own.
MAX_LINE_BYTES = 128 * 1024 * 1024
MAX_DOCUMENT_BYTES = 8 * 1024 * 1024 * 1024

#: The exit code when the SDK is not installed in the environment this file runs in.
EXIT_NO_SDK = 2


def _installed_version(distribution: str) -> str | None:
    try:
        return importlib.metadata.version(distribution)
    except importlib.metadata.PackageNotFoundError:
        return None


def _finding(raw: Any) -> dict[str, Any]:
    severity = getattr(raw, "severity", None)
    return {
        "severity": str(getattr(severity, "value", severity)).upper(),
        "rule": str(getattr(raw, "rule_id", None) or "finding"),
        "message": str(getattr(raw, "message", "")),
        "trajectory_id": getattr(raw, "trajectory_id", None),
        "step_id": getattr(raw, "step_id", None),
        "field_path": getattr(raw, "field_path", None),
    }


def _validate(sdk: Any, path: str) -> dict[str, Any]:
    """One document under the release's validator: its findings, or why there are none."""
    try:
        limits = sdk.ReadLimits(
            max_line_bytes=MAX_LINE_BYTES, max_document_bytes=MAX_DOCUMENT_BYTES
        )
        return {"findings": [_finding(raw) for raw in sdk.validate(Path(path), limits=limits)]}
    except Exception as exc:  # noqa: BLE001 - a validator that raises on a document is an answer the leg reports
        return {"error_type": type(exc).__name__, "error": str(exc)}


def _convert(sdk: Any, adapters: Any, job: dict[str, Any]) -> dict[str, Any]:
    """One file through the release's adapter for its format."""
    source, destination = str(job["source"]), str(job["destination"])
    entry: dict[str, Any] = {"source": source, "destination": destination, "ok": False}
    try:
        Path(destination).parent.mkdir(parents=True, exist_ok=True)
        adapters.convert(Path(source), Path(destination), from_format=str(job["format"]))
    except Exception as exc:  # noqa: BLE001 - an adapter that raises on a file is an answer the leg reports
        entry["error_type"] = type(exc).__name__
        entry["error"] = str(exc)
        return entry
    entry["ok"] = True
    entry["validation"] = _validate(sdk, destination)
    return entry


def answer(request: dict[str, Any]) -> dict[str, Any]:
    """Everything the leg asks of the installed release."""
    document: dict[str, Any] = {
        "probe": PROBE_VERSION,
        "atif_version": _installed_version(SDK_DISTRIBUTION),
        "pydantic_version": _installed_version("pydantic"),
        "python_version": platform.python_version(),
        "conversions": [],
        "validations": {},
    }
    if document["atif_version"] is None:
        return document
    sdk = importlib.import_module("atif")
    try:
        adapters = importlib.import_module(ADAPTERS_MODULE)
    except ImportError as exc:
        document["adapters_error"] = f"{type(exc).__name__}: {exc}"
        return document
    document["conversions"] = [_convert(sdk, adapters, job) for job in request.get("convert", [])]
    document["validations"] = {
        str(path): _validate(sdk, str(path)) for path in request.get("validate", [])
    }
    return document


def main(argv: Sequence[str] | None = None) -> int:
    """Print the answer as one line of JSON and return the exit code."""
    parser = argparse.ArgumentParser(
        description="Run one atif SDK release's adapters and validator."
    )
    parser.add_argument("--request", required=True, help="the JSON file that lists the work")
    arguments = parser.parse_args(argv)
    request = json.loads(Path(arguments.request).read_text(encoding="utf-8"))
    document = answer(request)
    print(json.dumps(document))
    return 0 if document["atif_version"] is not None else EXIT_NO_SDK


if __name__ == "__main__":
    sys.exit(main())

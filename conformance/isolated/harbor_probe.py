# SPDX-License-Identifier: Apache-2.0

"""Say what one harbor release's ATIF is, from inside an environment that holds that release.

The ATIF leg (``atif_conformance.legs.atif``) runs this file through
``uv run --isolated --no-project --with harbor[==X]``, so it imports the
standard library and harbor and nothing from this repository. The leg does
every comparison; this file only reads what the installed release has:

* the source of each file under ``harbor.models.trajectories`` and of
  ``harbor.utils.trajectory_validator``, which the leg compares with the
  vendored copies;
* the names the models package exports, and the JSON Schema of its
  ``Trajectory``;
* the ATIF major versions the release can be asked to write (the values of
  ``JobConfig.atif_versions``), which of them its Claude Code and Codex
  agents write from their native logs, and the version of the ``atif`` SDK
  installed with it. A release from before the setting has neither, and
  says so; a release that installs the SDK and has no setting this file can
  read is an error, never "one major version";
* the verdict of the release's ``TrajectoryValidator`` on each trajectory
  file listed in the JSON array that ``--trajectories`` names. Each file is
  parsed here and validated as a document, the way the converter validates
  its own output, so no check depends on where the file sits.

The answer is one JSON object on the last line of stdout. Each part is read
on its own: a part this release no longer offers the way this file asks for
it (a moved module, a renamed class) is named under ``errors`` with the
exception, and the other parts are still answered. The exit code is 0 when
harbor is installed, whatever the parts said, and 2 when it is not.
"""

from __future__ import annotations

import argparse
import importlib
import importlib.metadata
import json
import os
import platform
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

#: The version of the answer's layout; the leg refuses an answer it was not written for.
PROBE_VERSION = 2

MODELS_MODULE = "harbor.models.trajectories"
VALIDATOR_MODULE = "harbor.utils.trajectory_validator"
JOB_CONFIG_MODULE = "harbor.models.job.config"
TRIAL_CONFIG_MODULE = "harbor.models.trial.config"
AGENT_FACTORY_MODULE = "harbor.agents.factory"
#: The job setting that lists the ATIF major versions a run writes.
ATIF_VERSIONS_FIELD = "atif_versions"
#: The distribution that holds the ATIF SDK a release writes its second major version with.
ATIF_SDK_DISTRIBUTION = "atif"
#: harbor's names for the two agents this repository converts.
CONVERTED_AGENTS = ("claude-code", "codex")

#: The exit code when harbor is not installed in the environment this file runs in.
EXIT_NO_HARBOR = 2


def _model_sources() -> dict[str, str]:
    """The text of every Python file in the models package, by file name."""
    package = importlib.import_module(MODELS_MODULE)
    directory = Path(str(package.__file__)).parent
    return {path.name: path.read_text(encoding="utf-8") for path in sorted(directory.glob("*.py"))}


def _validator_source() -> str:
    module = importlib.import_module(VALIDATOR_MODULE)
    return Path(str(module.__file__)).read_text(encoding="utf-8")


def _exports() -> list[str]:
    return sorted(importlib.import_module(MODELS_MODULE).__all__)


def _json_schema() -> dict[str, Any]:
    return importlib.import_module(MODELS_MODULE).Trajectory.model_json_schema()


def _enumerated(node: Any) -> list[str] | None:
    """The first ``enum`` under a JSON Schema node, as text."""
    if isinstance(node, dict):
        values = node.get("enum")
        if isinstance(values, list) and values:
            return [str(value) for value in values]
        for child in node.values():
            found = _enumerated(child)
            if found is not None:
                return found
    elif isinstance(node, list):
        for child in node:
            found = _enumerated(child)
            if found is not None:
                return found
    return None


def _atif_majors() -> dict[str, Any]:
    """The ATIF major versions the release offers to write, and who writes which.

    ``offered`` is ``None`` for a release with no ``atif_versions`` setting
    and no ``atif`` SDK: it writes the one major version its models hold.
    """
    sdk_version = _installed_version(ATIF_SDK_DISTRIBUTION)
    schema = importlib.import_module(JOB_CONFIG_MODULE).JobConfig.model_json_schema()
    field = schema.get("properties", {}).get(ATIF_VERSIONS_FIELD)
    if field is None:
        if sdk_version is not None:
            message = (
                f"the `{ATIF_SDK_DISTRIBUTION}` SDK {sdk_version} is installed and `JobConfig` "
                f"has no `{ATIF_VERSIONS_FIELD}`"
            )
            raise LookupError(message)
        return {"offered": None, "sdk_version": None, "native": {}}
    offered = _enumerated(field)
    if offered is None:
        message = f"`JobConfig.{ATIF_VERSIONS_FIELD}` does not enumerate its values"
        raise LookupError(message)
    factory = importlib.import_module(AGENT_FACTORY_MODULE).AgentFactory
    agent_config = importlib.import_module(TRIAL_CONFIG_MODULE).AgentConfig
    native = {
        name: sorted(str(major) for major in factory.native_atif_versions(agent_config(name=name)))
        for name in CONVERTED_AGENTS
    }
    return {"offered": sorted(offered), "sdk_version": sdk_version, "native": native}


def _validate(validator_class: Any, path: str) -> dict[str, Any]:
    """One trajectory file under the release's validator.

    ``valid`` is the verdict, or ``None`` when there was none: the file
    could not be read (``unread``) or the validator raised instead of
    answering (``raised``).
    """
    entry: dict[str, Any] = {"path": path, "valid": None, "errors": []}
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        entry["unread"] = f"{type(exc).__name__}: {exc}"
        return entry
    validator = validator_class()
    try:
        entry["valid"] = bool(validator.validate(document))
        entry["errors"] = [str(error) for error in validator.errors]
    except Exception as exc:  # noqa: BLE001 - a validator that crashes on a document is an answer the leg reports
        entry["raised"] = f"{type(exc).__name__}: {exc}"
    return entry


def _validations(list_file: str | None) -> list[dict[str, Any]]:
    if list_file is None:
        return []
    paths = json.loads(Path(list_file).read_text(encoding="utf-8"))
    validator_class = importlib.import_module(VALIDATOR_MODULE).TrajectoryValidator
    return [_validate(validator_class, str(path)) for path in paths]


def _installed_version(distribution: str) -> str | None:
    try:
        return importlib.metadata.version(distribution)
    except importlib.metadata.PackageNotFoundError:
        return None


def answer(list_file: str | None) -> dict[str, Any]:
    """Everything the leg asks of the installed release, with each part's failure named."""
    document: dict[str, Any] = {
        "probe": PROBE_VERSION,
        "harbor_version": _installed_version("harbor"),
        "pydantic_version": _installed_version("pydantic"),
        "python_version": platform.python_version(),
    }
    errors: dict[str, str] = {}
    parts: dict[str, Callable[[], Any]] = {
        "model_sources": _model_sources,
        "validator_source": _validator_source,
        "exports": _exports,
        "json_schema": _json_schema,
        "atif_majors": _atif_majors,
        "validations": lambda: _validations(list_file),
    }
    for name, read in parts.items():
        try:
            document[name] = read()
        except Exception as exc:  # noqa: BLE001 - whatever a release raises for a part it no longer offers is that part's answer
            errors[name] = f"{type(exc).__name__}: {exc}"
    document["errors"] = errors
    return document


def main(argv: Sequence[str] | None = None) -> int:
    """Print the answer as one line of JSON and return the exit code."""
    parser = argparse.ArgumentParser(description="Say what one harbor release's ATIF is.")
    parser.add_argument(
        "--trajectories",
        help="a JSON file holding an array of trajectory file paths to validate",
    )
    arguments = parser.parse_args(argv)
    # Reading models and validating documents starts no job, and nothing here should report one.
    os.environ.setdefault("HARBOR_TELEMETRY", "off")
    document = answer(arguments.trajectories)
    print(json.dumps(document))
    return 0 if document["harbor_version"] is not None else EXIT_NO_HARBOR


if __name__ == "__main__":
    sys.exit(main())

# SPDX-License-Identifier: Apache-2.0

"""Trajectories the reference implementation wrote, for the engine to load on their own.

The engine has to hold for ATIF itself, not only for what this repository's
converter writes. ``conformance/isolated/reference_trajectories.py`` builds
trajectories with harbor's models and prints them; this module runs it and
reads what it printed.

WHICH HARBOR. Always the release ``uv.lock`` pins, with this environment's
interpreter: no network, and it is the release the vendored models match.
When a caller names another release (``--harbor-version``) and the run may
use the network, that release too, in a throwaway environment
(:func:`atif_conformance.isolated.run_isolated`). A release that was asked
for and could not be run is reported as such, never left out.
"""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast

from atif_conformance.evidence import first_line
from atif_conformance.isolated import run_isolated

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from atif_conformance.isolated import IsolatedRun
    from atif_conformance.model import Options

#: The script, relative to the repository root, as a fix-here names it.
SCRIPT_FILE: Final = "conformance/isolated/reference_trajectories.py"

_SCRIPT: Final = Path(__file__).resolve().parents[2] / "isolated" / "reference_trajectories.py"

#: The seconds the script gets with this environment's interpreter.
_LOCKED_TIMEOUT: Final = 120.0


@dataclass(frozen=True, slots=True)
class ReferenceSet:
    """What one harbor release wrote, or why it wrote nothing.

    ``label`` says which release and where it ran. ``unavailable`` is set
    when the script could not be run or printed no report; every other field
    is then empty. ``rejected`` are reference documents that release's models
    refused, and ``unset_fields`` are fields its models declare that no
    reference trajectory sets.
    """

    label: str
    harbor_version: str | None = None
    schema_version: str | None = None
    trajectories: Mapping[str, dict[str, Any]] = field(default_factory=dict[str, dict[str, Any]])
    rejected: tuple[str, ...] = ()
    unset_fields: tuple[str, ...] = ()
    unavailable: str | None = None


def _strings(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(str(item) for item in cast("list[Any]", value))


def parse_report(label: str, stdout: str) -> ReferenceSet:
    """The script's printed report as a :class:`ReferenceSet`."""
    try:
        printed = json.loads(stdout)
    except ValueError as exc:
        return ReferenceSet(label, unavailable=f"the script printed no JSON document: {exc}")
    if not isinstance(printed, dict):
        return ReferenceSet(label, unavailable="the script printed something other than a report")
    report = cast("dict[str, Any]", printed)
    entries = report.get("trajectories")
    trajectories: dict[str, dict[str, Any]] = {}
    for entry in cast("list[Any]", entries) if isinstance(entries, list) else ():
        if isinstance(entry, dict) and isinstance(entry.get("trajectory"), dict):
            trajectories[str(entry.get("id"))] = entry["trajectory"]
    harbor_version = report.get("harbor_version")
    schema_version = report.get("schema_version")
    return ReferenceSet(
        label,
        harbor_version=harbor_version if isinstance(harbor_version, str) else None,
        schema_version=schema_version if isinstance(schema_version, str) else None,
        trajectories=trajectories,
        rejected=_strings(report.get("rejected")),
        unset_fields=_strings(report.get("unset_fields")),
    )


def _last_line(text: str) -> str:
    lines = text.strip().splitlines()
    return first_line(lines[-1]) if lines else ""


def locked_reference(
    *, runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run
) -> ReferenceSet:
    """The trajectories the locked harbor release writes, run with this interpreter."""
    label = "the locked harbor release (this environment)"
    try:
        completed = runner(
            [sys.executable, str(_SCRIPT)],
            capture_output=True,
            text=True,
            check=False,
            timeout=_LOCKED_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return ReferenceSet(label, unavailable=f"the script did not run: {exc}")
    if completed.returncode != 0:
        return ReferenceSet(
            label,
            unavailable=f"the script exited {completed.returncode}: {_last_line(completed.stderr)}",
        )
    return parse_report(label, completed.stdout)


def isolated_reference(
    release: str, *, run: Callable[..., IsolatedRun] = run_isolated
) -> ReferenceSet:
    """The trajectories harbor ``release`` writes, run in a throwaway environment."""
    label = f"harbor {release} (a throwaway environment)"
    outcome = run(_SCRIPT, requirements=[f"harbor=={release}"])
    if not outcome.ok:
        # The command names the script by its absolute path; evidence names it by its place
        # in the repository, which is the same on every machine.
        command = " ".join(outcome.command).replace(str(_SCRIPT), SCRIPT_FILE)
        return ReferenceSet(
            label,
            unavailable=f"`{command}` exited {outcome.returncode}: {_last_line(outcome.stderr)}",
        )
    return parse_report(label, outcome.stdout)


def reference_sets(options: Options) -> list[ReferenceSet]:
    """Every reference set this run loads: the locked release, and a named other one."""
    sets = [locked_reference()]
    wanted = options.expected_versions.get("harbor")
    if wanted is None or wanted == sets[0].harbor_version:
        return sets
    if options.offline:
        sets.append(
            ReferenceSet(
                f"harbor {wanted}",
                unavailable="an offline run doesn't build the environment that release needs",
            )
        )
    else:
        sets.append(isolated_reference(wanted))
    return sets


__all__ = [
    "SCRIPT_FILE",
    "ReferenceSet",
    "isolated_reference",
    "locked_reference",
    "parse_report",
    "reference_sets",
]

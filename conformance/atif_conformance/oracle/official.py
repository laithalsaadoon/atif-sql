# SPDX-License-Identifier: Apache-2.0

"""The official adapters and validator of one ``atif`` SDK release, asked from here.

``conformance/isolated/atif_adapters_probe.py`` does the SDK's part: it
converts each session file with the SDK's built-in adapter and validates
documents. This module decides which release answers and how, runs the probe,
and reads its answer.

WHICH RELEASE. The one ``--atif-version`` names, else the pin
(``atif`` in ``.github/conformance-pins.json``), else the installed one.

HOW. When that release is the one installed in this environment (the one
``uv.lock`` pins), the probe runs with this interpreter: no network. Any
other release runs in a throwaway environment
(:func:`atif_conformance.isolated.run_isolated`, ``uv run --isolated
--no-project --with 'atif[pydantic]==X'``), which downloads it and leaves the
workspace and ``uv.lock`` alone. An offline run never builds one: it uses the
installed SDK and says so, and when it was asked by version for another
release it reports that it could not look.

The isolated environment is resolved under the repository's own ``[tool.uv]``
settings, so the dependency cooldown (``exclude-newer``) applies: a release
younger than the window cannot be installed, and its rows are ``not-run``.
"""

from __future__ import annotations

import importlib.metadata
import json
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast

from atif_conformance.isolated import (
    RETURNCODE_NOT_STARTED,
    RETURNCODE_TIMED_OUT,
    IsolatedRun,
    run_isolated,
)
from atif_conformance.model import FixHere

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from atif_conformance.model import Options

#: The script, relative to the repository root.
PROBE_SCRIPT: Final = "conformance/isolated/atif_adapters_probe.py"
#: The answer layout this module reads (``PROBE_VERSION`` in the script).
PROBE_VERSION: Final = 1
#: The upstream's key in the pins file and in ``Options.expected_versions``.
UPSTREAM: Final = "atif"
SDK_DISTRIBUTION: Final = "atif"

#: Seconds a probe run gets before any file, and for each file it converts.
_BASE_TIMEOUT: Final = 600.0
_TIMEOUT_PER_FILE: Final = 60.0
_STDERR_LINES: Final = 6
_LINE_LIMIT: Final = 300

#: Runs the probe with this environment's interpreter: the script, its arguments, a timeout.
type Installed = Callable[[Path, Sequence[str], float], IsolatedRun]
#: Runs the probe in a throwaway environment, as :func:`run_isolated` does.
type Isolated = Callable[..., IsolatedRun]


@dataclass(frozen=True, slots=True)
class Finding:
    """One finding of the release's validator, with the step it names when it names one."""

    severity: str
    rule: str
    message: str
    trajectory_id: str | None = None
    step_id: int | None = None


@dataclass(frozen=True, slots=True)
class Validation:
    """What the release's validator said about one document, or why it said nothing."""

    findings: tuple[Finding, ...] = ()
    error_type: str | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class Job:
    """One session file for the release's adapter, and where its document goes."""

    source: Path
    destination: Path
    format: str

    def to_json(self) -> dict[str, str]:
        """The job as the probe's request lists it."""
        return {
            "source": str(self.source),
            "destination": str(self.destination),
            "format": self.format,
        }


@dataclass(frozen=True, slots=True)
class Converted:
    """What the release's adapter did with one file."""

    ok: bool
    error_type: str | None = None
    error: str | None = None
    validation: Validation | None = None


@dataclass(frozen=True, slots=True)
class Answer:
    """The probe's answer: the release that ran, how, and what it did with each file."""

    atif_version: str
    python_version: str | None
    #: How the release was reached, as a phrase for evidence.
    how: str
    #: By destination.
    conversions: Mapping[Path, Converted] = field(default_factory=dict[Path, Converted])
    #: By document path.
    validations: Mapping[Path, Validation] = field(default_factory=dict[Path, Validation])

    def label(self) -> str:
        """The release and how it was reached, for a row's first line."""
        return f"atif {self.atif_version} ({self.how})"


@dataclass(frozen=True, slots=True)
class Unavailable:
    """Why there is no answer: the lines the ``oracle-adapter`` row prints, and any fix."""

    evidence: tuple[str, ...]
    fix_here: tuple[FixHere, ...] = ()


@dataclass(frozen=True, slots=True)
class Plan:
    """Which release answers, and whether it needs a throwaway environment."""

    release: str
    isolated: bool
    #: What the row says about the choice, when there is something to say.
    note: str = ""


def installed_version() -> str | None:
    """The ``atif`` release installed in this environment, or ``None``."""
    try:
        return importlib.metadata.version(SDK_DISTRIBUTION)
    except importlib.metadata.PackageNotFoundError:
        return None


def plan(
    options: Options, pins: Mapping[str, str], installed: str | None = None
) -> Plan | Unavailable:
    """Which release this run asks, and how; or why it can ask none."""
    held = installed if installed is not None else installed_version()
    requested = options.expected_versions.get(UPSTREAM)
    pinned = pins.get(UPSTREAM)
    target = requested or pinned or held
    if target is None:
        nothing = (
            "no `atif` release to ask: the pins file names none and the SDK is not installed "
            "in this environment"
        )
        fix = FixHere(".github/conformance-pins.json", "upstreams.atif", "pin the release")
        return Unavailable((nothing,), (fix,))
    if target == held:
        return Plan(target, isolated=False)
    if not options.offline:
        return Plan(target, isolated=True)
    if requested is not None or held is None:
        cannot = (
            f"asked for atif {target}, the installed SDK is {held or 'absent'}, and an "
            "offline run doesn't build the environment another release needs"
        )
        return Unavailable((cannot,))
    return Plan(
        held,
        isolated=False,
        note=(
            f"the pin is atif {pinned} and the installed SDK is {held}: an offline run uses "
            "the installed one"
        ),
    )


def run_installed(script: Path, arguments: Sequence[str], timeout: float) -> IsolatedRun:
    """Run ``script`` with this environment's interpreter, and return what happened."""
    command = (sys.executable, str(script), *arguments)
    try:
        completed = subprocess.run(  # noqa: S603 - this interpreter, a script of this repository
            list(command), capture_output=True, text=True, check=False, timeout=timeout
        )
    except OSError as exc:
        return IsolatedRun(command, RETURNCODE_NOT_STARTED, "", f"{type(exc).__name__}: {exc}")
    except subprocess.TimeoutExpired:
        return IsolatedRun(command, RETURNCODE_TIMED_OUT, "", f"stopped after {timeout:g} seconds")
    return IsolatedRun(command, completed.returncode, completed.stdout, completed.stderr)


def _object(value: object) -> dict[str, Any]:
    return cast("dict[str, Any]", value) if isinstance(value, dict) else {}


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _validation(value: object) -> Validation:
    raw = _object(value)
    findings = raw.get("findings")
    listed: list[Finding] = []
    for item in cast("list[Any]", findings) if isinstance(findings, list) else ():
        entry = _object(item)
        step_id = entry.get("step_id")
        listed.append(
            Finding(
                severity=str(entry.get("severity") or ""),
                rule=str(entry.get("rule") or ""),
                message=str(entry.get("message") or ""),
                trajectory_id=_text(entry.get("trajectory_id")),
                step_id=step_id if isinstance(step_id, int) else None,
            )
        )
    return Validation(tuple(listed), _text(raw.get("error_type")), _text(raw.get("error")))


def _unusable(fields: dict[str, Any]) -> str | None:
    """Why an answer in the right form still says nothing about a release's adapters."""
    if fields.get("probe") != PROBE_VERSION:
        return (
            f"the probe answered in layout {fields.get('probe')!r}; this leg reads {PROBE_VERSION}"
        )
    version = _text(fields.get("atif_version"))
    if version is None:
        return "the probe found no `atif` SDK in its environment"
    unimportable = _text(fields.get("adapters_error"))
    if unimportable is not None:
        return f"atif {version} has no adapters the probe can import: {_short(unimportable)}"
    return None


def parse_answer(stdout: str, how: str) -> Answer | str:
    """The probe's printed answer, or what is wrong with what it printed."""
    lines = [line for line in stdout.splitlines() if line.strip()]
    if not lines:
        return "the probe printed nothing"
    try:
        printed = json.loads(lines[-1])
    except ValueError as exc:
        return f"the probe's last line is not JSON: {exc}"
    fields = _object(printed)
    unusable = _unusable(fields)
    if unusable is not None:
        return unusable
    version = str(fields["atif_version"])
    conversions: dict[Path, Converted] = {}
    listed = fields.get("conversions")
    for item in cast("list[Any]", listed) if isinstance(listed, list) else ():
        entry = _object(item)
        destination = _text(entry.get("destination"))
        if destination is None:
            continue
        conversions[Path(destination)] = Converted(
            ok=entry.get("ok") is True,
            error_type=_text(entry.get("error_type")),
            error=_text(entry.get("error")),
            validation=_validation(entry["validation"]) if "validation" in entry else None,
        )
    validations = {
        Path(path): _validation(value) for path, value in _object(fields.get("validations")).items()
    }
    return Answer(version, _text(fields.get("python_version")), how, conversions, validations)


def _short(text: str) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= _LINE_LIMIT else flat[: _LINE_LIMIT - 3] + "..."


def _failed(outcome: IsolatedRun, command: str) -> Unavailable:
    """Why a probe run that did not exit 0 produced no answer."""
    tail = [_short(line) for line in outcome.stderr.splitlines() if line.strip()][-_STDERR_LINES:]
    if outcome.returncode == RETURNCODE_NOT_STARTED:
        return Unavailable((f"{command} did not start", *tail))
    if outcome.returncode == RETURNCODE_TIMED_OUT:
        return Unavailable((f"{command} was stopped at its time limit", *tail))
    lines = [f"{command} exited {outcome.returncode}, so there is no official output", *tail]
    if "exclude-newer" in outcome.stderr:
        lines.append(
            "the release is younger than the dependency cooldown (`[tool.uv] exclude-newer` in "
            "pyproject.toml), which the isolated environment is resolved under; it can be "
            "tested once it is older than that window"
        )
    return Unavailable(tuple(lines))


def ask(
    repo_root: Path,
    scratch: Path,
    chosen: Plan,
    jobs: Sequence[Job],
    validate: Sequence[Path],
    *,
    installed: Installed = run_installed,
    isolated: Isolated = run_isolated,
) -> Answer | Unavailable:
    """Run the probe for ``chosen`` over ``jobs`` and ``validate``, and read its answer."""
    request = scratch / "request.json"
    request.write_text(
        json.dumps(
            {
                "convert": [job.to_json() for job in jobs],
                "validate": [str(path) for path in validate],
            }
        ),
        encoding="utf-8",
    )
    script = repo_root / PROBE_SCRIPT
    arguments = ["--request", str(request)]
    timeout = _BASE_TIMEOUT + _TIMEOUT_PER_FILE * (len(jobs) + len(validate))
    if chosen.isolated:
        requirement = f"atif[pydantic]=={chosen.release}"
        command = f"`uv run --isolated --no-project --with '{requirement}'`"
        how = f"in an isolated environment, {command}"
        outcome = isolated(script, arguments, requirements=[requirement], timeout=timeout)
    else:
        command = f"`python {PROBE_SCRIPT}`"
        how = "the SDK installed in this environment, which `uv.lock` pins"
        outcome = installed(script, arguments, timeout)
    if not outcome.ok:
        return _failed(outcome, command)
    answer = parse_answer(outcome.stdout, how)
    if isinstance(answer, str):
        fix = FixHere(
            PROBE_SCRIPT,
            None,
            "ask the release the way it answers: its adapters are imported from "
            "`ADAPTERS_MODULE`, and the answer is one JSON object, printed last",
        )
        return Unavailable((answer,), (fix,))
    if answer.atif_version != chosen.release:
        return Unavailable(
            (f"asked for atif {chosen.release} and the environment holds {answer.atif_version}",)
        )
    return answer


__all__ = [
    "PROBE_SCRIPT",
    "PROBE_VERSION",
    "SDK_DISTRIBUTION",
    "UPSTREAM",
    "Answer",
    "Converted",
    "Finding",
    "Installed",
    "Isolated",
    "Job",
    "Plan",
    "Unavailable",
    "Validation",
    "ask",
    "installed_version",
    "parse_answer",
    "plan",
    "run_installed",
]

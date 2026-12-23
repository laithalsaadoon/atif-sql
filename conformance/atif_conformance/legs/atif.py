# SPDX-License-Identifier: Apache-2.0

"""The ATIF point: the vendored models and validator against an upstream harbor release.

ATIF is defined by harbor's models (``harbor.models.trajectories``) and its
validator (``harbor.utils.trajectory_validator``). This repository vendors
both under ``atif_converter.domain.atif`` and records the release they came
from in ``UPSTREAM_VERSION``. The converter's own tests hold the copy to the
harbor release ``uv.lock`` pins. This leg holds it to another release, the
newest one by default and the one ``--harbor-version`` names otherwise, so a
maintainer sees what a harbor bump asks for before making it.

It builds one throwaway environment holding that release
(:func:`atif_conformance.isolated.run_isolated`), runs
``conformance/isolated/harbor_probe.py`` in it once, and reports:

* ``upstream-release``: the environment was built, and which release it
  holds. ``not-run`` when it could not be built (no network, no ``uv``, a
  release the resolver does not offer); every other row is then ``not-run``
  too, since none of them looked.
* ``vendored-models``: each vendored file, with its attribution header
  dropped and its import path mapped back, is that release's file byte for
  byte; the two trees hold the same files and export the same names; and the
  release is not newer than the one ``UPSTREAM_VERSION`` records.
* ``json-schema``: the vendored ``Trajectory`` publishes the JSON Schema
  that release's ``Trajectory`` does.
* ``spec-version``: both accept the same ATIF schema versions and write the
  same one by default, and the release accepts the version each converter
  stamps on its output. It also asks which ATIF major versions the release
  writes (``JobConfig.atif_versions``): the vendored files can match byte
  for byte while the release writes a second major version through another
  package, as harbor 0.30.0 and later do with ATIF v2 and the ``atif`` SDK. A major
  version nobody here has read is drift, one listed in
  :data:`ATIF_MAJORS_NOT_YET_HELD` is named in the passing row, and a
  release that stops writing the converters' major version is drift.
* ``validate-output``: that release's validator accepts every trajectory
  the converter writes. One row per session source, with a line per agent,
  so a row is still identified by its check, point and source. Over a
  developer's own sessions a rejection is counted and the validator's
  message is withheld, because the message names the value it refused.

Nothing is installed into the workspace environment and ``uv.lock`` is not
touched. uv resolves the isolated environment under the repository's own
``[tool.uv]`` settings, so the dependency cooldown (``exclude-newer``)
applies, and so does an ``exclude-newer-package`` entry that admits harbor up
to a later instant: "the newest release" is the newest one older than that
window or admitted by that entry, and asking by version for a younger one is
``not-run`` with uv's reason. The ``upstream-release`` row names such an
entry in either mode. Once the window has reached the instant the entry
states, the entry admits nothing the window would not and keeps out every
later harbor release, so the row says to delete it.
"""

from __future__ import annotations

import ast
import difflib
import json
import re
import tomllib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import islice
from typing import TYPE_CHECKING, Any, Final

from atif_conformance.allowlist import version_key
from atif_conformance.evidence import WITHHELD
from atif_conformance.isolated import (
    RETURNCODE_NOT_STARTED,
    RETURNCODE_TIMED_OUT,
    IsolatedRun,
    run_isolated,
)
from atif_conformance.model import REAL_SESSIONS_SOURCE, FixHere, Leg, Point, Result, Status
from atif_conformance.pins import PINS_FILE
from atif_converter.domain.agents import AgentSource

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Sequence
    from pathlib import Path

    from atif_conformance.model import LegContext, SessionSet

NAME: Final = "atif"

#: The script the isolated environment runs, relative to the repository root.
PROBE_SCRIPT: Final = "conformance/isolated/harbor_probe.py"
#: The answer layout this leg reads (``PROBE_VERSION`` in the script).
PROBE_VERSION: Final = 2

_DOMAIN: Final = "packages/atif-converter/src/atif_converter/domain"
#: The vendored tree, relative to the repository root.
VENDORED_DIR: Final = f"{_DOMAIN}/atif"
_THIS_FILE: Final = "conformance/atif_conformance/legs/atif.py"
_LOCK_FILE: Final = "uv.lock"

#: Where the vendored files sit in harbor's repository.
_UPSTREAM_MODELS: Final = "src/harbor/models/trajectories"
_UPSTREAM_VALIDATOR: Final = "src/harbor/utils/trajectory_validator.py"
_VALIDATOR_FILE: Final = "trajectory_validator.py"
_INIT_FILE: Final = "__init__.py"

#: The attribution lines each vendored file carries above upstream's first line, and the two
#: import paths. ``packages/atif-converter/tests/test_vendored_atif.py`` holds the same facts
#: (``HEADER_LINES`` and ``_upstream_equivalent``) for its comparison with the locked harbor.
#: These are their twin, repeated because nothing outside a tests tree may import from one.
HEADER_LINES: Final = 5
_VENDORED_IMPORT: Final = "atif_converter.domain.atif"
_UPSTREAM_IMPORT: Final = "harbor.models.trajectories"

#: The names the vendored ``__init__`` adds to upstream's exports.
_PROVENANCE_NAMES: Final = frozenset({"UPSTREAM_DISTRIBUTION", "UPSTREAM_VERSION"})

#: Where each converter stamps ``schema_version``: the file and the module constant. The
#: first two are the ATIF v1 use cases', whose stamps a harbor release's models must
#: accept. The last is the ATIF v2 emitters', which is what the corpus stores: its major
#: version is one atif-sql writes, and the release's own v1 models say nothing of it.
CONVERTER_STAMPS: Final[tuple[tuple[str, str], ...]] = (
    (f"{_DOMAIN}/claude_code_conversion.py", "SCHEMA_VERSION"),
    (f"{_DOMAIN}/codex_conversion.py", "_SCHEMA_VERSION"),
    (f"{_DOMAIN}/v2/__init__.py", "SCHEMA_VERSION"),
)

#: ATIF major versions a harbor release writes that nothing here writes yet, each with what
#: was read before it was listed. A major version a release offers that the converters do
#: not stamp and that is not listed here is a ``spec-version`` drift row; a listed one is
#: named in the row's evidence on every run, so the distance stays in every report until
#: the entry is deleted with the change that writes that version. Empty: the converters
#: write ATIF v1 (the v1 use cases) and ATIF v2 (the emitters, what the corpus stores),
#: which are the two a harbor release writes.
ATIF_MAJORS_NOT_YET_HELD: Final[dict[str, str]] = {}

_ORACLE_FILE: Final = "packages/atif-converter/tests/harbor_oracle.py"
_RUNBOOK: Final = "CONFORMING.md"

#: The module that builds each agent's trajectory, and the one that enriches it afterwards.
_CONVERSION_MODULES: Final[dict[AgentSource, tuple[str, str]]] = {
    AgentSource.CLAUDE_CODE: (f"{_DOMAIN}/claude_code_conversion.py", f"{_DOMAIN}/enrichment.py"),
    AgentSource.CODEX: (f"{_DOMAIN}/codex_conversion.py", f"{_DOMAIN}/codex_enrichment.py"),
}

#: The ATIF v1 use case of each agent: what writes the trajectory a harbor release's
#: validator is handed. ``materialize`` does not call it; the corpus stores ATIF v2.
_V1_USE_CASES: Final[dict[AgentSource, tuple[str, str]]] = {
    AgentSource.CLAUDE_CODE: (
        "packages/atif-converter/src/atif_converter/application/convert_and_audit.py",
        "convert_and_audit",
    ),
    AgentSource.CODEX: (
        "packages/atif-converter/src/atif_converter/application/convert_codex.py",
        "convert_codex_and_audit",
    ),
}

#: The checks that read no session, after ``upstream-release``, in report order.
_TREE_CHECKS: Final = ("vendored-models", "json-schema", "spec-version")

_EVIDENCE_LIMIT: Final = 10
_STDERR_LINES: Final = 6
_LINE_LIMIT: Final = 300
_ERROR_LIMIT: Final = 200
_CLASS: Final = re.compile(r"^class (\w+)\b", re.MULTILINE)
_SPEC_VERSION: Final = re.compile(r"(\d+)\.(\d+)$")
_DEFS_PREFIX: Final = "#/$defs/"

_NO_ENVIRONMENT: Final = (
    "no isolated harbor environment to ask: the `upstream-release` row has the reason"
)

#: A schema's accepted ``schema_version`` values, and the one it writes by default.
SpecVersions = tuple[tuple[str, ...], str | None]


def _clipped(lines: Sequence[str]) -> tuple[str, ...]:
    if len(lines) <= _EVIDENCE_LIMIT:
        return tuple(lines)
    return (*lines[:_EVIDENCE_LIMIT], f"and {len(lines) - _EVIDENCE_LIMIT} more")


def _short(text: str, limit: int) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 3] + "..."


def _row(
    release: str | None,
    check: str,
    status: Status,
    evidence: Sequence[str],
    fix_here: Sequence[FixHere] = (),
    source: str | None = None,
) -> Result:
    return Result(Point.ATIF, release, check, status, tuple(evidence), tuple(fix_here), source)


# --------------------------------------------------------------------------- the probe's answer


@dataclass(frozen=True, slots=True)
class Verdict:
    """What the release's validator said about one trajectory file.

    ``valid`` is ``None`` when there is no verdict: ``unread`` says the
    probe could not read the file, ``raised`` that the validator raised
    instead of answering.
    """

    valid: bool | None
    errors: tuple[str, ...] = ()
    unread: str | None = None
    raised: str | None = None


@dataclass(frozen=True, slots=True)
class AtifMajors:
    """The ATIF major versions a release writes.

    ``offered`` is ``None`` for a release with no setting for it, which
    writes the one major version its models hold. ``native`` maps each
    agent this repository converts to the major versions the release writes
    from that agent's own logs.
    """

    offered: tuple[str, ...] | None
    sdk_version: str | None
    native: dict[str, tuple[str, ...]]


@dataclass(frozen=True, slots=True)
class Answer:
    """The probe's answer, with each part ``None`` when the release did not offer it.

    ``errors`` maps the name of a part that failed to the exception it
    failed with.
    """

    harbor_version: str
    pydantic_version: str | None
    python_version: str | None
    model_sources: dict[str, str] | None
    validator_source: str | None
    exports: tuple[str, ...] | None
    json_schema: dict[str, Any] | None
    atif_majors: AtifMajors | None
    validations: dict[str, Verdict] | None
    errors: dict[str, str]


@dataclass(frozen=True, slots=True)
class Unavailable:
    """Why there is no answer: the lines the ``upstream-release`` row prints, and any fix."""

    evidence: tuple[str, ...]
    fix_here: tuple[FixHere, ...] = ()


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _text_map(value: object) -> dict[str, str] | None:
    if not isinstance(value, dict):
        return None
    entries: dict[Any, Any] = value
    if not all(isinstance(key, str) and isinstance(text, str) for key, text in entries.items()):
        return None
    return dict(entries)


def _verdict(fields: dict[Any, Any]) -> Verdict:
    valid = fields.get("valid")
    errors: object = fields.get("errors")
    listed: list[Any] = errors if isinstance(errors, list) else []
    return Verdict(
        valid=valid if isinstance(valid, bool) else None,
        errors=tuple(str(error) for error in listed),
        unread=_text(fields.get("unread")),
        raised=_text(fields.get("raised")),
    )


def _verdicts(value: object) -> dict[str, Verdict] | None:
    if not isinstance(value, list):
        return None
    entries: list[Any] = value
    verdicts: dict[str, Verdict] = {}
    for entry in entries:
        path: object = entry.get("path") if isinstance(entry, dict) else None
        if not isinstance(entry, dict) or not isinstance(path, str):
            return None
        verdicts[path] = _verdict(entry)
    return verdicts


def _texts(value: object) -> tuple[str, ...] | None:
    if not isinstance(value, list):
        return None
    entries: list[Any] = value
    texts = tuple(entry for entry in entries if isinstance(entry, str))
    return texts if len(texts) == len(entries) else None


def _atif_majors(value: object) -> AtifMajors | None:
    """The ``atif_majors`` part, or ``None`` when it is not in the form this leg reads."""
    if not isinstance(value, dict):
        return None
    fields: dict[Any, Any] = value
    offered = fields.get("offered")
    listed = _texts(offered)
    native: object = fields.get("native")
    sdk_version = fields.get("sdk_version")
    if (offered is not None and not listed) or not isinstance(native, dict):
        return None
    if sdk_version is not None and not isinstance(sdk_version, str):
        return None
    agents: dict[Any, Any] = native
    by_agent: dict[str, tuple[str, ...]] = {}
    for agent, majors in agents.items():
        written = _texts(majors)
        if not isinstance(agent, str) or written is None:
            return None
        by_agent[agent] = written
    return AtifMajors(offered=listed, sdk_version=sdk_version, native=by_agent)


def _answer_fields(stdout: str) -> dict[Any, Any] | str:
    """The JSON object on the last line of the probe's output, or why there is none."""
    lines = [line for line in stdout.splitlines() if line.strip()]
    if not lines:
        return "the probe printed nothing"
    try:
        document: object = json.loads(lines[-1])
    except ValueError:
        return "the last line the probe printed is not JSON"
    if not isinstance(document, dict):
        return "the probe's answer is not a JSON object"
    return document


def parse_answer(stdout: str) -> Answer | str:
    """The probe's answer from what it printed, or why the print is not one.

    The answer is the last line of stdout: a release that prints while it is
    imported writes above it.
    """
    fields = _answer_fields(stdout)
    if isinstance(fields, str):
        return fields
    if fields.get("probe") != PROBE_VERSION:
        return (
            f"the probe answered in layout {fields.get('probe')!r}, and this leg reads layout "
            f"{PROBE_VERSION}"
        )
    harbor_version = fields.get("harbor_version")
    if not isinstance(harbor_version, str):
        return "harbor is not installed in the environment the probe ran in"
    exports = fields.get("exports")
    schema = fields.get("json_schema")
    return Answer(
        harbor_version=harbor_version,
        pydantic_version=_text(fields.get("pydantic_version")),
        python_version=_text(fields.get("python_version")),
        model_sources=_text_map(fields.get("model_sources")),
        validator_source=_text(fields.get("validator_source")),
        exports=tuple(str(name) for name in exports) if isinstance(exports, list) else None,
        json_schema=dict(schema) if isinstance(schema, dict) else None,
        atif_majors=_atif_majors(fields.get("atif_majors")),
        validations=_verdicts(fields.get("validations")),
        errors=_text_map(fields.get("errors")) or {},
    )


def _uv_settings(context: LegContext) -> dict[str, Any]:
    """The repository's ``[tool.uv]`` table, which the isolated run inherits."""
    try:
        with (context.options.repo_root / "pyproject.toml").open("rb") as handle:
            document = tomllib.load(handle)
    except (OSError, ValueError):
        return {}
    tool = document.get("tool")
    settings: object = tool.get("uv") if isinstance(tool, dict) else None
    return settings if isinstance(settings, dict) else {}


def _cooldown(context: LegContext) -> str | None:
    """The repository's ``[tool.uv] exclude-newer`` window."""
    window = _uv_settings(context).get("exclude-newer")
    return window if isinstance(window, str) else None


def _harbor_exemption(context: LegContext) -> str | None:
    """The instant ``[tool.uv] exclude-newer-package`` admits harbor up to, when it names one."""
    exemptions = _uv_settings(context).get("exclude-newer-package")
    instant: object = exemptions.get("harbor") if isinstance(exemptions, dict) else None
    return instant if isinstance(instant, str) else None


_WINDOW: Final = re.compile(r"\s*(\d+)\s*(hour|day|week)s?\s*")
_WINDOW_HOURS: Final = {"hour": 1, "day": 24, "week": 168}
_MANIFEST: Final = "pyproject.toml"


def _outlived_exemption(context: LegContext, now: datetime | None = None) -> str | None:
    """The line a harbor exemption earns once the window has reached the instant it states.

    uv reads ``exclude-newer-package`` as harbor's cutoff in place of the window. Before
    ``instant + window`` that only admits more; after it the entry is a cap, which keeps out
    every harbor release uploaded later, however old. ``None`` when there is no entry, when
    it is still inside the window, or when either value is in a form this does not read.
    """
    instant = _harbor_exemption(context)
    spelled = _WINDOW.fullmatch(_cooldown(context) or "")
    if instant is None or spelled is None:
        return None
    try:
        admitted = datetime.fromisoformat(instant)
    except ValueError:
        return None
    if admitted.tzinfo is None:
        # A date, or a time with no offset: uv places it in the system's time zone.
        return None
    window = timedelta(hours=int(spelled.group(1)) * _WINDOW_HOURS[spelled.group(2)])
    if (now or datetime.now(UTC)) <= admitted + window:
        return None
    return (
        f"the `exclude-newer-package` entry for harbor in {_MANIFEST} is past the time the "
        f"window reached it, and now keeps out every harbor release uploaded after {instant}, "
        "however old: delete it"
    )


_DELETE_EXEMPTION: Final = FixHere(
    _MANIFEST,
    "tool.uv.exclude-newer-package",
    "delete the harbor entry, which the window has passed, then `uv lock`",
)


def _unavailable(
    outcome: IsolatedRun, requirement: str, outlived: str | None = None
) -> Unavailable:
    """Why a run that did not exit 0 produced no answer."""
    command = f"`uv run --isolated --no-project --with {requirement}`"
    stderr = [_short(line, _LINE_LIMIT) for line in outcome.stderr.splitlines() if line.strip()]
    tail = stderr[-_STDERR_LINES:]
    if outcome.returncode == RETURNCODE_NOT_STARTED:
        return Unavailable((f"{command} did not start", *tail))
    if outcome.returncode == RETURNCODE_TIMED_OUT:
        return Unavailable((f"{command} was stopped at its time limit", *tail))
    lines = [f"{command} exited {outcome.returncode}, so there is no environment to ask", *tail]
    if "exclude-newer" in outcome.stderr and outlived:
        return Unavailable((*lines, outlived), (_DELETE_EXEMPTION,))
    if "exclude-newer" in outcome.stderr:
        lines.append(
            "the release is younger than the dependency cooldown (`[tool.uv] exclude-newer` in "
            "pyproject.toml, with any `exclude-newer-package` entry for harbor), which the "
            "isolated environment is resolved under; it can be tested once it is older than "
            "that window"
        )
    return Unavailable(tuple(lines))


def ask_upstream(
    context: LegContext,
    trajectories: Sequence[Path],
    isolated: Callable[..., IsolatedRun],
) -> Answer | Unavailable:
    """Run the probe in an environment holding the requested harbor, and read its answer."""
    requested = context.options.expected_versions.get("harbor")
    requirement = f"harbor=={requested}" if requested else "harbor"
    list_file = context.scratch(NAME) / "trajectories.json"
    list_file.write_text(json.dumps([str(path) for path in trajectories]), encoding="utf-8")
    outcome = isolated(
        context.options.repo_root / PROBE_SCRIPT,
        ["--trajectories", str(list_file)],
        requirements=[requirement],
    )
    if not outcome.ok:
        return _unavailable(outcome, requirement, _outlived_exemption(context))
    answer = parse_answer(outcome.stdout)
    if isinstance(answer, str):
        fix = FixHere(PROBE_SCRIPT, "main", "print the answer as one JSON object, last")
        return Unavailable((answer,), (fix,))
    if requested and answer.harbor_version != requested:
        holds = f"asked for harbor {requested} and the environment holds {answer.harbor_version}"
        return Unavailable((holds,))
    return answer


def _part_missing(
    answer: Answer, check: str, parts: Sequence[str], source: str | None = None
) -> Result:
    """The ``not-run`` row of a check whose part of the answer the release did not give."""
    absent = "the part is absent, or not in the form this leg reads"
    reasons = [
        f"the probe could not read `{part}` from harbor {answer.harbor_version}: "
        + _short(answer.errors.get(part, absent), _LINE_LIMIT)
        for part in parts
    ]
    fix = FixHere(
        PROBE_SCRIPT,
        None,
        "read the part from where this release keeps it; if harbor moved its models or its "
        f"validator, the upstream paths in `{_THIS_FILE}` move too",
    )
    return _row(answer.harbor_version, check, Status.NOT_RUN, reasons, (fix,), source)


# --------------------------------------------------------------------------- the vendored tree


def assigned_literals(path: Path) -> dict[str, Any]:
    """Each module-level ``NAME = <literal>`` of a Python file, read without importing it."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError):
        return {}
    values: dict[str, Any] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target, value = node.target, node.value
        else:
            continue
        if not isinstance(target, ast.Name):
            continue
        try:
            values[target.id] = ast.literal_eval(value)
        except ValueError:
            continue
    return values


def _recorded_release(vendored_dir: Path) -> str | None:
    recorded: object = assigned_literals(vendored_dir / _INIT_FILE).get("UPSTREAM_VERSION")
    return recorded if isinstance(recorded, str) else None


def upstream_equivalent(vendored_source: str) -> str:
    """A vendored file as upstream spells it: header dropped, import path mapped back."""
    body = "".join(vendored_source.splitlines(keepends=True)[HEADER_LINES:])
    return body.replace(_VENDORED_IMPORT, _UPSTREAM_IMPORT)


def _line_changes(ours: str, theirs: str) -> tuple[int, int, int]:
    """Lines upstream adds, lines it drops, and the first line of the vendored file that differs."""
    ours_lines, theirs_lines = ours.splitlines(), theirs.splitlines()
    added = dropped = 0
    for line in islice(difflib.unified_diff(ours_lines, theirs_lines, lineterm="", n=0), 2, None):
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            dropped += 1
    shared = zip(ours_lines, theirs_lines, strict=False)
    first = next(
        (index for index, (mine, yours) in enumerate(shared) if mine != yours),
        min(len(ours_lines), len(theirs_lines)),
    )
    return added, dropped, first + 1 + HEADER_LINES


def _is_newer(tested: str, recorded: str | None) -> bool:
    seen = version_key(tested)
    known = version_key(recorded) if recorded else None
    return seen is not None and known is not None and seen > known


@dataclass(frozen=True, slots=True)
class _Comparison:
    """The vendored tree against one release's files.

    ``fixes`` pairs each file to edit with the edit. ``models_identical`` is
    about the model files alone: the validator publishes no schema.
    """

    evidence: tuple[str, ...]
    fixes: tuple[tuple[str, str], ...]
    compared: int
    models_identical: bool


def _revendor(release: str, upstream_path: str) -> str:
    return (
        f"copy harbor {release}'s `{upstream_path}` under the {HEADER_LINES} header lines, with "
        f"`{_UPSTREAM_IMPORT}` rewritten to `{_VENDORED_IMPORT}`"
    )


def _file_difference(path: Path, upstream: str, upstream_path: str, release: str) -> str | None:
    """How a vendored file differs from upstream's text, or ``None`` when it does not."""
    equivalent = upstream_equivalent(path.read_text(encoding="utf-8"))
    if equivalent == upstream:
        return None
    added, dropped, first = _line_changes(equivalent, upstream)
    return (
        f"`{path.name}` differs from harbor {release}'s `{upstream_path}`: upstream adds {added} "
        f"line(s) and drops {dropped}, first at line {first} of the vendored file"
    )


def _compare_tree(
    vendored_dir: Path, shown_dir: str, release: str, models: dict[str, str], validator: str
) -> _Comparison:
    ours = {path.name: path for path in sorted(vendored_dir.glob("*.py"))}
    evidence: list[str] = []
    fixes: list[tuple[str, str]] = []
    compared = 0
    for name in sorted((set(ours) | set(models)) - {_INIT_FILE, _VALIDATOR_FILE}):
        upstream_path = f"{_UPSTREAM_MODELS}/{name}"
        if name not in models:
            evidence.append(f"`{name}` is vendored and harbor {release} has no `{upstream_path}`")
            fixes.append((f"{shown_dir}/{name}", "remove it, and what imports it"))
            continue
        if name not in ours:
            evidence.append(f"harbor {release} has `{upstream_path}`, which is not vendored")
            fixes.append((f"{shown_dir}/{name}", f"new file: {_revendor(release, upstream_path)}"))
            continue
        compared += 1
        difference = _file_difference(ours[name], models[name], upstream_path, release)
        if difference is not None:
            evidence.append(difference)
            fixes.append((f"{shown_dir}/{name}", _revendor(release, upstream_path)))
    models_identical = not evidence
    validator_fix = (f"{shown_dir}/{_VALIDATOR_FILE}", _revendor(release, _UPSTREAM_VALIDATOR))
    if _VALIDATOR_FILE not in ours:
        evidence.append(f"`{_VALIDATOR_FILE}` is not in the vendored tree")
        fixes.append(validator_fix)
    else:
        compared += 1
        difference = _file_difference(
            ours[_VALIDATOR_FILE], validator, _UPSTREAM_VALIDATOR, release
        )
        if difference is not None:
            evidence.append(difference)
            fixes.append(validator_fix)
    return _Comparison(tuple(evidence), tuple(fixes), compared, models_identical)


def _export_differences(vendored_dir: Path, exports: Sequence[str], release: str) -> list[str]:
    declared: object = assigned_literals(vendored_dir / _INIT_FILE).get("__all__")
    if not isinstance(declared, list):
        return [f"`{_INIT_FILE}` declares no `__all__` this leg can read"]
    names: list[Any] = declared
    ours = {str(name) for name in names} - _PROVENANCE_NAMES
    theirs = set(exports)
    lines: list[str] = []
    if theirs - ours:
        added = ", ".join(f"`{name}`" for name in sorted(theirs - ours))
        lines.append(f"harbor {release} exports {added}, which `{_INIT_FILE}` does not")
    if ours - theirs:
        gone = ", ".join(f"`{name}`" for name in sorted(ours - theirs))
        lines.append(f"`{_INIT_FILE}` exports {gone}, which harbor {release} does not")
    return lines


def _release_fixes(shown_dir: str, release: str) -> tuple[FixHere, ...]:
    """The edits that record a release once the files match it."""
    return (
        FixHere(
            f"{shown_dir}/{_INIT_FILE}",
            "UPSTREAM_VERSION",
            f"set to {release}, with the release in the second header line of every vendored file",
        ),
        FixHere(
            _LOCK_FILE,
            "harbor",
            f"`uv lock --upgrade-package harbor=={release}`, so the dev oracle is the release "
            "the files came from; then run the atif-converter suite and read its failures as "
            'CONTRIBUTING.md says under "harbor and litellm are test oracles, not dependencies"',
        ),
        FixHere(
            PINS_FILE,
            "upstreams.harbor",
            f"set `version` to {release}, with `tag` and `verified_on`",
        ),
    )


def _vendored_row(
    context: LegContext, answer: Answer, vendored_dir: Path
) -> tuple[Result, bool | None]:
    """The ``vendored-models`` row, and whether the model files are upstream's byte for byte."""
    release = answer.harbor_version
    models, validator, exports = answer.model_sources, answer.validator_source, answer.exports
    if models is None or validator is None or exports is None:
        parts = {"model_sources": models, "validator_source": validator, "exports": exports}
        missing = [part for part, value in parts.items() if value is None]
        return _part_missing(answer, "vendored-models", missing), None
    shown_dir = context.shown(vendored_dir)
    comparison = _compare_tree(vendored_dir, shown_dir, release, models, validator)
    export_lines = _export_differences(vendored_dir, exports, release)
    recorded = _recorded_release(vendored_dir)
    newer = _is_newer(release, recorded)
    evidence = [*comparison.evidence, *export_lines]
    matches = f"{comparison.compared} vendored file(s) are harbor {release}'s byte for byte"
    if not evidence and not newer:
        same = (
            f"{matches}, header and import path aside, and the package exports the same "
            f"{len(exports)} name(s)"
        )
        records = f"`UPSTREAM_VERSION` records {recorded or 'no release'}"
        row = _row(release, "vendored-models", Status.PASS, (same, records))
        return row, comparison.models_identical
    fixes = [FixHere(file, None, change) for file, change in comparison.fixes]
    if export_lines:
        init = f"{shown_dir}/{_INIT_FILE}"
        fixes.append(FixHere(init, "__all__", "import and export the names upstream exports"))
    if not evidence:
        evidence.append(
            f"{matches}, and `UPSTREAM_VERSION` still records {recorded}: the copy is current "
            "and the record of it is not"
        )
    elif recorded is not None and not newer and release != recorded:
        evidence.append(
            f"harbor {release} is older than {recorded}, the release the files were vendored from"
        )
    row = _row(
        release,
        "vendored-models",
        Status.DRIFT,
        _clipped(evidence),
        (*fixes, *_release_fixes(shown_dir, release)),
    )
    return row, comparison.models_identical


# --------------------------------------------------------------------------- the JSON Schema


def _vendored_schema() -> dict[str, Any]:
    from atif_converter.domain.atif import Trajectory

    return Trajectory.model_json_schema()


def schema_differences(ours: Any, theirs: Any, path: str = "") -> list[tuple[str, str]]:
    """Where two JSON Schemas differ: the dotted path of each place, and what differs there."""
    if isinstance(ours, dict) and isinstance(theirs, dict):
        places: list[tuple[str, str]] = []
        for key in sorted({*ours, *theirs}, key=str):
            where = f"{path}.{key}" if path else str(key)
            if key not in theirs:
                places.append((where, "is in the vendored schema and not in upstream's"))
            elif key not in ours:
                places.append((where, "is in upstream's schema and not in the vendored one"))
            else:
                places.extend(schema_differences(ours[key], theirs[key], where))
        return places
    if ours == theirs:
        return []
    if isinstance(ours, list) and isinstance(theirs, list):
        added = ", ".join(f"`{item}`" for item in theirs if item not in ours)
        dropped = ", ".join(f"`{item}`" for item in ours if item not in theirs)
        moves: list[str] = []
        if added:
            moves.append(f"upstream adds {added}")
        if dropped:
            moves.append(f"upstream drops {dropped}")
        if moves:
            return [(path, f"differs: {' and '.join(moves)}")]
    return [(path, "differs")]


def _model_files(vendored_dir: Path) -> dict[str, str]:
    """The vendored file that defines each model class, by class name."""
    files: dict[str, str] = {}
    for path in sorted(vendored_dir.glob("*.py")):
        for name in _CLASS.findall(path.read_text(encoding="utf-8")):
            files.setdefault(name, path.name)
    return files


def _schema_fixes(
    context: LegContext, vendored_dir: Path, places: Sequence[tuple[str, str]], release: str
) -> tuple[FixHere, ...]:
    """The vendored file of each model whose definition differs, then the release record."""
    shown_dir = context.shown(vendored_dir)
    by_class = _model_files(vendored_dir)
    names: list[str] = []
    for path, _what in places:
        parts = path.split(".")
        model = parts[1] if parts[0] == "$defs" and len(parts) > 1 else "Trajectory"
        file = by_class.get(model, "trajectory.py")
        if file not in names:
            names.append(file)
    change = (
        f"re-vendor from harbor {release}: the `vendored-models` row says how, and whether this "
        "file's source differs"
    )
    return (
        *(FixHere(f"{shown_dir}/{name}", None, change) for name in names),
        *_release_fixes(shown_dir, release),
    )


def _schema_row(
    context: LegContext,
    answer: Answer,
    vendored_dir: Path,
    vendored_schema: dict[str, Any],
    *,
    models_identical: bool | None,
) -> Result:
    release = answer.harbor_version
    upstream = answer.json_schema
    if upstream is None:
        return _part_missing(answer, "json-schema", ("json_schema",))
    places = schema_differences(vendored_schema, upstream)
    if not places:
        definitions: object = upstream.get("$defs")
        count = len(definitions) if isinstance(definitions, dict) else 0
        same = (
            f"the vendored `Trajectory` publishes the JSON Schema harbor {release}'s does "
            f"({count} definition(s))"
        )
        return _row(release, "json-schema", Status.PASS, (same,))
    import pydantic

    ours_pydantic, theirs_pydantic = pydantic.VERSION, answer.pydantic_version
    generators = (
        f"pydantic {ours_pydantic} generated the vendored schema and pydantic "
        f"{theirs_pydantic or 'of an unknown version'} generated upstream's"
    )
    # Descriptions change more often than shapes and matter less: list the shapes first.
    ordered = sorted(places, key=lambda place: place[0].endswith(".description"))
    lines = _clipped([f"`{path}` {what}" for path, what in ordered])
    if models_identical and theirs_pydantic != ours_pydantic:
        # One source under two generators: no edit to the vendored files can close this.
        generator = (
            f"the model sources are harbor {release}'s byte for byte, so the {len(places)} "
            f"place(s) where the schemas differ are the generator's: {generators}"
        )
        return _row(release, "json-schema", Status.PASS, (generator, *lines))
    evidence = [*lines]
    if theirs_pydantic != ours_pydantic:
        evidence.append(f"{generators}, which can account for some of these")
    fixes = _schema_fixes(context, vendored_dir, places, release)
    return _row(release, "json-schema", Status.DRIFT, evidence, fixes)


# --------------------------------------------------------------------------- spec versions


def spec_versions(schema: dict[str, Any]) -> SpecVersions | None:
    """The ``schema_version`` values a Trajectory schema accepts, and its default.

    ``None`` when the schema does not enumerate them.
    """
    node: object = schema
    reference = schema.get("$ref")
    if isinstance(reference, str) and reference.startswith(_DEFS_PREFIX):
        definitions: object = schema.get("$defs")
        name = reference.removeprefix(_DEFS_PREFIX)
        node = definitions.get(name) if isinstance(definitions, dict) else None
    properties: object = node.get("properties") if isinstance(node, dict) else None
    field: object = properties.get("schema_version") if isinstance(properties, dict) else None
    if not isinstance(field, dict):
        return None
    accepted: object = field.get("enum", [field["const"]] if "const" in field else None)
    if not isinstance(accepted, list) or not accepted:
        return None
    values: list[Any] = accepted
    default: object = field.get("default")
    return tuple(str(value) for value in values), default if isinstance(default, str) else None


def _spec_key(version: str) -> tuple[int, int]:
    match = _SPEC_VERSION.search(version)
    return (int(match.group(1)), int(match.group(2))) if match else (-1, -1)


def _span(versions: Iterable[str]) -> str:
    ordered = sorted(versions, key=_spec_key)
    if len(ordered) == 1:
        return f"`{ordered[0]}`"
    return f"`{ordered[0]}` to `{ordered[-1]}` ({len(ordered)} versions)"


def _listed(versions: Iterable[str]) -> str:
    return ", ".join(f"`{version}`" for version in sorted(versions, key=_spec_key))


def _converter_stamps(context: LegContext) -> tuple[list[tuple[str, str, str]], list[str]]:
    """Each converter's ``(file, constant, stamp)``, and the constants that could not be read."""
    stamps: list[tuple[str, str, str]] = []
    unread: list[str] = []
    for file, constant in CONVERTER_STAMPS:
        stamp: object = assigned_literals(context.options.repo_root / file).get(constant)
        if isinstance(stamp, str):
            stamps.append((file, constant, stamp))
        else:
            unread.append(f"`{constant}` in `{file}`")
    return stamps, unread


def _model_version_differences(ours: SpecVersions, theirs: SpecVersions, release: str) -> list[str]:
    (ours_accepted, ours_default), (theirs_accepted, theirs_default) = ours, theirs
    lines: list[str] = []
    gained = set(theirs_accepted) - set(ours_accepted)
    lost = set(ours_accepted) - set(theirs_accepted)
    if gained:
        lines.append(
            f"harbor {release} accepts {_listed(gained)}, which the vendored models reject"
        )
    if lost:
        lines.append(f"the vendored models accept {_listed(lost)}, which harbor {release} rejects")
    if theirs_default != ours_default:
        lines.append(
            f"harbor {release} writes `{theirs_default}` by default and the vendored models "
            f"write `{ours_default}`"
        )
    return lines


def _stamped_majors(stamps: Sequence[tuple[str, str, str]]) -> set[str]:
    """The ATIF major version of each stamp the converters write."""
    return {str(_spec_key(stamp)[0]) for _file, _constant, stamp in stamps}


def _major_drift(majors: AtifMajors, held: set[str], release: str) -> list[str]:
    """What the major versions a release writes ask of this repository, as evidence lines."""
    if majors.offered is None:
        return []
    lines: list[str] = []
    unknown = sorted(set(majors.offered) - held - set(ATIF_MAJORS_NOT_YET_HELD))
    if unknown:
        through = f", with the `atif` SDK {majors.sdk_version}" if majors.sdk_version else ""
        lines.append(
            f"harbor {release} writes ATIF major version(s) {_listed(unknown)} "
            f"(`JobConfig.atif_versions`{through}), which nothing here reads, writes or lists "
            "as read"
        )
    lines.extend(
        f"harbor {release} no longer offers to write ATIF major version `{major}`, which the "
        "converters stamp"
        for major in sorted(held - set(majors.offered))
    )
    for agent, written in sorted(majors.native.items()):
        lines.extend(
            f"harbor {release}'s `{agent}` agent no longer writes ATIF major version `{major}` "
            "from its own logs, so the parity oracle has nothing to compare the port with"
            for major in sorted(held - set(written))
        )
    return lines


def _major_fixes(majors: AtifMajors, held: set[str]) -> list[FixHere]:
    if majors.offered is None:
        return []
    fixes: list[FixHere] = []
    if set(majors.offered) - held - set(ATIF_MAJORS_NOT_YET_HELD):
        fixes.append(
            FixHere(
                _THIS_FILE,
                "ATIF_MAJORS_NOT_YET_HELD",
                "read what the release writes for that major version and who gets it, then "
                "either read and write it here or list it with what was read, and say so in "
                f'{_RUNBOOK} ("An ATIF model change")',
            )
        )
    lost = held - set(majors.offered)
    lost.update(*(held - set(written) for written in majors.native.values()))
    if lost:
        fixes.append(
            FixHere(
                _ORACLE_FILE,
                None,
                "the release this repository's ATIF is held to no longer writes it: decide "
                "which release the oracle stays on, and when the converters move to the major "
                "version it writes",
            )
        )
    return fixes


def _major_note(majors: AtifMajors, release: str) -> list[str]:
    """The line a passing row carries for each listed major version nothing here holds yet."""
    if majors.offered is None:
        return [f"harbor {release} has no setting for the ATIF major version it writes"]
    listed = sorted(set(majors.offered) & set(ATIF_MAJORS_NOT_YET_HELD))
    if not listed:
        return [f"harbor {release} offers to write ATIF major version(s) {_listed(majors.offered)}"]
    agents = sorted(agent for agent, written in majors.native.items() if set(written) & set(listed))
    whose = f"; from their own logs for {_listed(agents)}" if agents else ""
    sdk = f" with the `atif` SDK {majors.sdk_version}" if majors.sdk_version else ""
    return [
        (
            f"harbor {release} also writes ATIF major version(s) {_listed(listed)}{sdk}{whose}. "
            "Nothing here writes it yet: "
            "`ATIF_MAJORS_NOT_YET_HELD` in "
            f"`{_THIS_FILE}` says what was read, and {_RUNBOOK} that atif-sql follows it"
        )
    ]


def _spec_drift(
    context: LegContext,
    vendored_dir: Path,
    release: str,
    model_lines: Sequence[str],
    stamps: Sequence[tuple[str, str, str]],
    rejected: Sequence[tuple[str, str, str]],
    majors: AtifMajors,
    model_majors: Collection[int],
) -> Result:
    shown_dir = context.shown(vendored_dir)
    fixes: list[FixHere] = []
    if model_lines:
        fixes.append(
            FixHere(
                f"{shown_dir}/trajectory.py",
                "Trajectory.schema_version",
                f"re-vendor from harbor {release} (the `vendored-models` row says how)",
            )
        )
    stamp_again = f"stamp a version harbor {release} accepts, and emit what that version asks for"
    decide = (
        "decide whether the converter moves to the version upstream now writes: the stamp says "
        "which fields a reader may expect"
    )
    if model_lines or rejected:
        # Only a stamp of a major version the release's models hold is asked to move.
        fixes.extend(
            FixHere(file, constant, stamp_again if (file, constant, stamp) in rejected else decide)
            for file, constant, stamp in stamps
            if _spec_key(stamp)[0] in model_majors
        )
    held = _stamped_majors(stamps)
    fixes.extend(_major_fixes(majors, held))
    stamp_lines = [
        f"the converter stamps `{stamp}` (`{constant}` in `{file}`), which harbor {release} rejects"
        for file, constant, stamp in rejected
    ]
    return _row(
        release,
        "spec-version",
        Status.DRIFT,
        (*model_lines, *stamp_lines, *_major_drift(majors, held, release)),
        (*fixes, *(_release_fixes(shown_dir, release) if model_lines or rejected else ())),
    )


def _stamped(stamps: Sequence[tuple[str, str, str]]) -> str:
    """The stamps of a list, each with the constant and the file that hold it."""
    return ", ".join(f"`{stamp}` (`{constant}` in `{file}`)" for file, constant, stamp in stamps)


def _spec_row(
    context: LegContext, answer: Answer, vendored_dir: Path, vendored_schema: dict[str, Any]
) -> Result:
    release = answer.harbor_version
    schema, majors = answer.json_schema, answer.atif_majors
    if schema is None or majors is None:
        parts = {"json_schema": schema, "atif_majors": majors}
        missing = [part for part, value in parts.items() if value is None]
        return _part_missing(answer, "spec-version", missing)
    ours, theirs = spec_versions(vendored_schema), spec_versions(schema)
    if ours is None or theirs is None:
        side = "the vendored schema" if ours is None else f"harbor {release}'s schema"
        reason = f"{side} does not enumerate the values of `schema_version`"
        fix = FixHere(_THIS_FILE, "spec_versions", "read the versions from where they are now")
        return _row(release, "spec-version", Status.NOT_RUN, (reason,), (fix,))
    theirs_accepted, theirs_default = theirs
    model_lines = _model_version_differences(ours, theirs, release)
    stamps, unread = _converter_stamps(context)
    # A stamp is held to the release's models when it is of a major version those
    # models hold: the ATIF v2 stamp is not one a v1 model could accept or reject.
    model_majors = {_spec_key(version)[0] for version in theirs_accepted}
    rejected = [
        entry
        for entry in stamps
        if _spec_key(entry[2])[0] in model_majors and entry[2] not in theirs_accepted
    ]
    major_lines = [] if unread else _major_drift(majors, _stamped_majors(stamps), release)
    if model_lines or rejected or major_lines:
        return _spec_drift(
            context, vendored_dir, release, model_lines, stamps, rejected, majors, model_majors
        )
    if unread:
        reason = f"could not read the version the converter stamps: {', '.join(unread)}"
        fix = FixHere(_THIS_FILE, "CONVERTER_STAMPS", "name the constant that holds the stamp")
        return _row(release, "spec-version", Status.NOT_RUN, (reason,), (fix,))
    same = (
        f"harbor {release} and the vendored models accept the same versions, "
        f"{_span(theirs_accepted)}, and both write `{theirs_default}` by default"
    )
    held_to_models = [entry for entry in stamps if _spec_key(entry[2])[0] in model_majors]
    beyond_models = [entry for entry in stamps if entry not in held_to_models]
    lines = [same]
    if held_to_models:
        lines.append(
            f"harbor {release}'s models accept what the converter stamps: "
            f"{_stamped(held_to_models)}"
        )
    if beyond_models:
        lines.append(
            f"the converter also stamps {_stamped(beyond_models)}, of a major version harbor "
            f"{release}'s models do not enumerate: the release's `JobConfig.atif_versions` is "
            "what that stamp is held to"
        )
    return _row(release, "spec-version", Status.PASS, (*lines, *_major_note(majors, release)))


# --------------------------------------------------------------------------- the converter's output


@dataclass(frozen=True, slots=True)
class _SetOutcome:
    """One session set under the release's validator: its lines, and what they amount to."""

    status: Status
    evidence: tuple[str, ...]
    fix_here: tuple[FixHere, ...] = ()


def _said(error: str, *, withheld: bool) -> str:
    """An error the probe reported as ``Type: message``: the whole of it, or its type alone."""
    if not withheld:
        return _short(error, _ERROR_LIMIT)
    kind, colon, _message = error.partition(":")
    return f"{kind.strip()} {WITHHELD}" if colon else WITHHELD


@dataclass(frozen=True, slots=True)
class _SetVerdicts:
    """What became of one set's sessions on the way to the release's validator."""

    #: Sessions whose ATIF v1 trajectory the validator was handed.
    converted: int
    #: The trajectories the validator rejected, or raised on.
    rejected: tuple[str, ...]
    #: The trajectories with no verdict.
    unseen: tuple[str, ...]
    #: The sessions the ATIF v2 conversion got through and the ATIF v1 use case raised on.
    raised: tuple[str, ...]


def _verdict_lines(
    context: LegContext, session_set: SessionSet, verdicts: dict[str, Verdict]
) -> _SetVerdicts:
    """How many trajectories a set has, the ones rejected, the ones unseen, the ones never written."""
    agent = session_set.agent.value
    rejected: list[str] = []
    unseen: list[str] = []
    raised: list[str] = []
    converted = 0
    # A validator's message names the value it refused, and so does the error of a read or
    # of a validator that raised. Over a developer's own sessions only its type is kept.
    withheld = context.withholds_errors(session_set)
    for entry in context.conversions(session_set):
        where = f"{agent}: {context.shown(entry.session)}"
        if entry.v1_trajectory_path is None:
            # A session the ATIF v2 conversion did not get through is the convert leg's.
            # One it did get through has no ATIF v1 trajectory because the v1 use case raised.
            if entry.trajectory_path is not None:
                error = (
                    f"{entry.v1_error_type} {WITHHELD}"
                    if withheld
                    else _short(entry.v1_error or "no reason given", _ERROR_LIMIT)
                )
                raised.append(f"{where}: the ATIF v1 use case raised {error}")
            continue
        converted += 1
        verdict = verdicts.get(str(entry.v1_trajectory_path))
        if verdict is None:
            unseen.append(f"{where}: the probe returned no verdict")
        elif verdict.raised is not None:
            said = _said(verdict.raised, withheld=withheld)
            rejected.append(f"{where}: the validator raised {said}")
        elif verdict.valid is None:
            reason = _said(verdict.unread or "no reason given", withheld=withheld)
            unseen.append(f"{where}: the probe could not read the trajectory: {reason}")
        elif not verdict.valid:
            count = f"{where}: {len(verdict.errors)} error(s)"
            if withheld:
                rejected.append(f"{count} {WITHHELD}")
            else:
                first = _short(verdict.errors[0], _ERROR_LIMIT) if verdict.errors else "no message"
                rejected.append(f"{count}, first: {first}")
    return _SetVerdicts(converted, tuple(rejected), tuple(unseen), tuple(raised))


def _validate_set(
    context: LegContext, session_set: SessionSet, verdicts: dict[str, Verdict], release: str
) -> _SetOutcome:
    """One set under the release's validator.

    A session the ATIF v1 use case raised on was never handed to the
    validator. In the fixtures and in a recording that is drift, named with
    the use case to fix: every one of those sessions is one the use case is
    held to. In a developer's own sessions it is a session that was not
    looked at, since nothing the corpus stores comes from that use case.
    """
    agent = session_set.agent.value
    found = _verdict_lines(context, session_set, verdicts)
    converted, rejected, unseen = found.converted, found.rejected, found.unseen
    own_sessions = session_set.source == REAL_SESSIONS_SOURCE
    evidence: list[str] = []
    fixes: list[FixHere] = []
    if found.raised:
        through = converted + len(found.raised)
        evidence.append(
            f"{agent}: the ATIF v1 use case raised on {len(found.raised)} of {through} "
            "session(s) the ATIF v2 conversion got through, so no trajectory of theirs was "
            "validated"
        )
        evidence.extend(_clipped(found.raised))
        if not own_sessions:
            use_case, symbol = _V1_USE_CASES[session_set.agent]
            fixes.append(
                FixHere(
                    use_case,
                    symbol,
                    "make the ATIF v1 use case get through the session the error names; "
                    "`materialize` does not call it, and this row holds it until it is removed",
                )
            )
    if not converted and not found.raised:
        nothing = (
            f"{agent}: no trajectory to validate: none of the "
            f"{len(session_set.sessions)} session(s) converted (the convert leg says why)"
        )
        return _SetOutcome(Status.NOT_RUN, (nothing,))
    if rejected:
        conversion, enrichment = _CONVERSION_MODULES[session_set.agent]
        evidence.append(
            f"{agent}: harbor {release}'s validator rejects {len(rejected)} of {converted} "
            "trajectory(ies)"
        )
        evidence.extend((*_clipped(rejected), *_clipped(unseen)))
        fixes.extend(
            (
                FixHere(
                    conversion,
                    None,
                    f"emit what harbor {release}'s validator asks for; when the vendored "
                    "validator accepts the same trajectory, the models moved, so re-vendor "
                    "first (the `vendored-models` row)",
                ),
                FixHere(
                    enrichment, None, "or here, when the field the message names is one this adds"
                ),
            )
        )
        return _SetOutcome(Status.DRIFT, tuple(evidence), tuple(fixes))
    if found.raised and not own_sessions:
        return _SetOutcome(Status.DRIFT, (*evidence, *_clipped(unseen)), tuple(fixes))
    if unseen or found.raised:
        return _SetOutcome(Status.NOT_RUN, (*evidence, *_clipped(unseen)))
    accepts = f"{agent}: harbor {release}'s validator accepts all {converted} trajectory(ies)"
    return _SetOutcome(Status.PASS, (accepts,))


def _by_source(session_sets: Sequence[SessionSet]) -> dict[str, list[SessionSet]]:
    grouped: dict[str, list[SessionSet]] = {}
    for session_set in session_sets:
        grouped.setdefault(session_set.source, []).append(session_set)
    return grouped


def _validate_rows(context: LegContext, answer: Answer) -> list[Result]:
    """One ``validate-output`` row per session source, with every agent's set on it."""
    release = answer.harbor_version
    rows: list[Result] = []
    for source, session_sets in _by_source(context.session_sets).items():
        if answer.validations is None:
            rows.append(_part_missing(answer, "validate-output", ("validations",), source))
            continue
        outcomes = [
            _validate_set(context, session_set, answer.validations, release)
            for session_set in session_sets
        ]
        found = {outcome.status for outcome in outcomes}
        # The worst of the agents' outcomes is the row's: a rejection outranks a set that
        # could not be looked at, and either outranks a pass.
        status = next(
            status for status in (Status.DRIFT, Status.NOT_RUN, Status.PASS) if status in found
        )
        rows.append(
            _row(
                release,
                "validate-output",
                status,
                [line for outcome in outcomes for line in outcome.evidence],
                [fix for outcome in outcomes for fix in outcome.fix_here],
                source,
            )
        )
    return rows


# --------------------------------------------------------------------------- the leg


def _release_row(
    context: LegContext, answer: Answer, vendored_dir: Path, now: datetime | None = None
) -> Result:
    release = answer.harbor_version
    exemption = _harbor_exemption(context)
    if context.options.expected_versions.get("harbor"):
        asked = f"harbor {release} is the release `--harbor-version` asked for"
        if exemption:
            asked += (
                f"; `exclude-newer-package` in {_MANIFEST} admits harbor up to {exemption}, "
                "so the release may be younger than the dependency cooldown"
            )
    else:
        window = _cooldown(context)
        asked = f"harbor {release} is the newest release uv resolves"
        if window and exemption:
            asked += (
                f' under `[tool.uv] exclude-newer = "{window}"` in pyproject.toml, which keeps '
                "younger releases out, and `exclude-newer-package`, which admits harbor up to "
                f"{exemption}"
            )
        elif window:
            asked += (
                f' under `[tool.uv] exclude-newer = "{window}"` in pyproject.toml, which keeps '
                "younger releases out"
            )
    installed = (
        f"installed in an isolated environment with Python {answer.python_version or 'unknown'} "
        f"and pydantic {answer.pydantic_version or 'unknown'}"
    )
    recorded = (
        f"the vendored files record harbor {_recorded_release(vendored_dir) or 'no release'}, "
        f"and the verified pin is {context.pins.get('harbor', 'unreadable')}"
    )
    outlived = _outlived_exemption(context, now)
    evidence = (asked, installed, recorded, *((outlived,) if outlived else ()))
    return _row(release, "upstream-release", Status.PASS, evidence)


def _not_run_rows(context: LegContext, reason: Unavailable) -> list[Result]:
    """Every row of a run that has no environment: none of them looked, and each says so."""
    requested = context.options.expected_versions.get("harbor")
    return [
        _row(requested, "upstream-release", Status.NOT_RUN, reason.evidence, reason.fix_here),
        *(_row(requested, check, Status.NOT_RUN, (_NO_ENVIRONMENT,)) for check in _TREE_CHECKS),
        *(
            _row(requested, "validate-output", Status.NOT_RUN, (_NO_ENVIRONMENT,), (), source)
            for source in _by_source(context.session_sets)
        ),
    ]


def atif_rows(
    context: LegContext,
    *,
    vendored_dir: Path | None = None,
    isolated: Callable[..., IsolatedRun] | None = None,
) -> list[Result]:
    """Every row of the ATIF leg.

    ``vendored_dir`` is the tree to compare (the repository's by default)
    and ``isolated`` is what runs the probe (``run_isolated`` by default,
    looked up when the leg runs); a test passes a copy of the tree and a
    stand-in for the environment.
    """
    tree = vendored_dir if vendored_dir is not None else context.options.repo_root / VENDORED_DIR
    # The ATIF v1 trajectory of each session: a harbor release's validator
    # reads ATIF v1, and the converter's v1 use case still writes it. The
    # ATIF v2 document the corpus stores is held by the convert leg, to the
    # official SDK's validator.
    trajectories = [
        entry.v1_trajectory_path
        for session_set in context.session_sets
        for entry in context.conversions(session_set)
        if entry.v1_trajectory_path is not None
    ]
    answer = ask_upstream(context, trajectories, isolated or run_isolated)
    if isinstance(answer, Unavailable):
        return _not_run_rows(context, answer)
    schema = _vendored_schema()
    vendored_row, models_identical = _vendored_row(context, answer, tree)
    return [
        _release_row(context, answer, tree),
        vendored_row,
        _schema_row(context, answer, tree, schema, models_identical=models_identical),
        _spec_row(context, answer, tree, schema),
        *_validate_rows(context, answer),
    ]


def _run(context: LegContext) -> list[Result]:
    return atif_rows(context)


LEG: Final = Leg(
    name=NAME,
    summary="vendored ATIF models and validator against upstream's latest release",
    points=(Point.ATIF,),
    run=_run,
    offline=False,
)

__all__ = [
    "CONVERTER_STAMPS",
    "HEADER_LINES",
    "LEG",
    "NAME",
    "PROBE_SCRIPT",
    "PROBE_VERSION",
    "VENDORED_DIR",
    "Answer",
    "SpecVersions",
    "Unavailable",
    "Verdict",
    "ask_upstream",
    "assigned_literals",
    "atif_rows",
    "parse_answer",
    "schema_differences",
    "spec_versions",
    "upstream_equivalent",
]

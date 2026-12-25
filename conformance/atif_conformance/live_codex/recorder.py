# SPDX-License-Identifier: Apache-2.0

"""Drive the real ``codex`` CLI through the scripted scenarios, in a throwaway home.

THE TREE. Everything the CLI reads or writes sits under one directory the
caller names (the source passes ``<workdir>/live/codex``)::

    codex-home/        CODEX_HOME: the config.toml written here, and the sessions Codex writes
    home/              HOME, so nothing resolves to the developer's own home
    project/           the working directory the scenarios run in
    logs/              the CLI's stdout and stderr, one pair per turn
    requests.jsonl     the stand-in's request log

THE ENVIRONMENT is built from nothing: ``PATH`` (the CLI's launcher needs
``node``), the two homes, the placeholder key, and the proxy variables.
Nothing else of the caller's environment reaches the CLI, so no credential,
no ``CODEX_*`` setting and no proxy of the developer's does.

THE CONFIG names a custom model provider whose ``base_url`` is the stand-in
and whose wire API is ``responses``, turns analytics and the plugin
marketplace off (the two things a default ``codex exec`` reaches other hosts
for), and sets the approval policy to ``never`` so a non-interactive run
does not wait for a person. The sandbox mode is the scenario's, and so is any
other feature it turns on or off (``Scenario.features``).

AFTER EACH TURN the recorder holds the run to the script: the CLI exited 0
inside its time, the stand-in was asked for every scripted response and for
no other, and a rollout file exists that was not there before the scenario.
A scenario that lists members under ``lines_must_hold`` must have left a
rollout with a line that carries each at its top level.
A scenario that leaves the model to the release must also have asked the
stand-in for one model name in every call, which is the model the rollout has
to name.
A turn that fails any of these stops the recording with the reason
(:class:`RecordingError`); a recording that only half followed its script
is not handed over as sessions.

WITH A REAL MODEL (``real_model=True``, the tool's ``--real-model``) there
is no stand-in. The provider's key is the caller's ``OPENAI_API_KEY`` and its
base URL the caller's ``OPENAI_BASE_URL`` or the public API, the caller's
proxy variables are passed through, every scenario runs under the read-only
sandbox whatever it asks for, and only the exit code, the time and the
session file are checked.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, cast

from atif_conformance.live_codex.scenarios import LINES_MUST_HOLD, SANDBOX_READ_ONLY
from atif_conformance.live_codex.standin import (
    MODEL_CALL,
    OUTBOUND_CALL,
    SIDE_CALL,
    UNSCRIPTED,
    StandIn,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from atif_conformance.live_codex.scenarios import ConfigValue, Scenario

#: The model the scenarios run as: one the price table holds, so a healthy recording prices.
#: A scenario that sets ``release_default_model`` runs with no model named, as the model the
#: installed release defaults to.
MODEL: Final = "gpt-5.1-codex"

#: The seconds one ``codex exec`` gets before it is stopped.
TURN_TIMEOUT: Final = 120.0

#: The seconds a stopped CLI's remaining output is waited for.
_DRAIN_TIMEOUT: Final = 5.0

#: The provider id and key variable of the stand-in provider, and the key's value: a
#: placeholder the stand-in never checks.
_STAND_IN_PROVIDER: Final = "stand-in"
_STAND_IN_KEY_VARIABLE: Final = "CONFORMANCE_STAND_IN_API_KEY"
_STAND_IN_KEY: Final = "not-a-credential"

#: The provider id, key variable and default base URL of a recording against the real model.
_REAL_PROVIDER: Final = "openai-from-environment"
REAL_KEY_VARIABLE: Final = "OPENAI_API_KEY"
_REAL_BASE_URL_VARIABLE: Final = "OPENAI_BASE_URL"
_REAL_BASE_URL: Final = "https://api.openai.com/v1"

_PROXY_VARIABLES: Final = ("http_proxy", "https_proxy", "all_proxy")
#: Variables of the caller's environment the CLI may see: none carries a setting or a secret.
_PASSED_THROUGH: Final = ("LANG", "LC_ALL", "TMPDIR")

_VERSION: Final = re.compile(r"\d+\.\d+\.\d+[0-9A-Za-z.+-]*")
#: How much of the CLI's last error line a reason quotes.
_ERROR_LINE_LIMIT: Final = 300

#: The file of this package to look at first for each kind of failure.
_PACKAGE: Final = "conformance/atif_conformance/live_codex"
RECORDER_FILE: Final = f"{_PACKAGE}/recorder.py"
STANDIN_FILE: Final = f"{_PACKAGE}/standin.py"
SCENARIO_FILES: Final = "conformance/scenarios/codex"


class RecordingError(Exception):
    """A recording that did not go as scripted.

    ``reason`` is what happened, and ``where`` the repository file to look at
    first.
    """

    def __init__(self, reason: str, where: str = RECORDER_FILE) -> None:
        """Keep the reason and the file."""
        super().__init__(reason)
        self.reason = reason
        self.where = where


@dataclass(frozen=True, slots=True)
class Recording:
    """What a recording produced, and what the stand-in saw while it ran.

    ``model_calls`` counts the model calls the stand-in answered from the
    script (0 with a real model). ``refused`` are the targets of calls the
    CLI addressed to other hosts, and ``side_calls`` the paths it asked the
    stand-in for that are not a model call, each once. ``rollouts`` holds,
    per scenario in run order, the scenario, the rollout file the CLI wrote
    for it, and the model it ran as: :data:`MODEL`, or the model its calls
    asked the stand-in for when the scenario left the model to the release.
    """

    sessions_root: Path
    scenarios: tuple[str, ...]
    model_calls: int
    refused: tuple[str, ...] = ()
    side_calls: tuple[str, ...] = ()
    rollouts: tuple[tuple[Scenario, Path, str], ...] = ()


@dataclass(frozen=True, slots=True)
class _Tree:
    root: Path

    @property
    def codex_home(self) -> Path:
        return self.root / "codex-home"

    @property
    def home(self) -> Path:
        return self.root / "home"

    @property
    def project(self) -> Path:
        return self.root / "project"

    @property
    def logs(self) -> Path:
        return self.root / "logs"

    @property
    def sessions(self) -> Path:
        return self.codex_home / "sessions"

    def rollouts(self) -> set[Path]:
        return {
            *self.sessions.rglob("rollout-*.jsonl"),
            *self.sessions.rglob("rollout-*.jsonl.zst"),
        }


def make_tree(root: Path) -> None:
    """Create the throwaway tree under ``root``, replacing one an earlier run left."""
    if root.exists():
        shutil.rmtree(root)
    tree = _Tree(root)
    for directory in (tree.codex_home, tree.home, tree.project, tree.logs):
        directory.mkdir(parents=True)


def base_environment(root: Path, environ: Mapping[str, str]) -> dict[str, str]:
    """The environment every run of the CLI starts from: a path and the two throwaway homes."""
    tree = _Tree(root)
    environment = {
        "PATH": environ.get("PATH", os.defpath),
        "HOME": str(tree.home),
        "CODEX_HOME": str(tree.codex_home),
        "NO_COLOR": "1",
    }
    environment.update({name: environ[name] for name in _PASSED_THROUGH if name in environ})
    return environment


def _stand_in_environment(
    root: Path, environ: Mapping[str, str], standin: StandIn
) -> dict[str, str]:
    environment = base_environment(root, environ)
    environment[_STAND_IN_KEY_VARIABLE] = _STAND_IN_KEY
    for name in _PROXY_VARIABLES:
        environment[name] = environment[name.upper()] = standin.address
    environment["no_proxy"] = environment["NO_PROXY"] = "127.0.0.1,localhost"
    return environment


def _real_environment(root: Path, environ: Mapping[str, str]) -> dict[str, str]:
    environment = base_environment(root, environ)
    environment[REAL_KEY_VARIABLE] = environ[REAL_KEY_VARIABLE]
    for name in (*_PROXY_VARIABLES, "no_proxy"):
        for variable in (name, name.upper()):
            if variable in environ:
                environment[variable] = environ[variable]
    return environment


def _toml(value: ConfigValue) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    return json.dumps(value)


def config_toml(
    scenario: Scenario, *, provider: str, base_url: str, key_variable: str, sandbox: str
) -> str:
    """The ``config.toml`` one scenario runs under."""
    top: dict[str, ConfigValue] = {
        # No `model` key is how the CLI is asked for its release's default model.
        **({} if scenario.release_default_model else {"model": MODEL}),
        "model_provider": provider,
        "sandbox_mode": sandbox,
        "approval_policy": "never",
        **scenario.config,
    }
    lines = [f"{key} = {_toml(value)}" for key, value in top.items()]
    lines += [
        "",
        f"[model_providers.{provider}]",
        f"name = {_toml(provider)}",
        f"base_url = {_toml(base_url)}",
        'wire_api = "responses"',
        f"env_key = {_toml(key_variable)}",
        # A call the stand-in refused is a finding, and retrying it only delays the report.
        "request_max_retries = 0",
        "stream_max_retries = 0",
        "",
        "[analytics]",
        "enabled = false",
        "",
        "[features]",
        "plugins = false",
        *(f"{key} = {_toml(value)}" for key, value in scenario.features.items()),
        "",
    ]
    return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class _Finished:
    returncode: int | None
    stdout: str
    stderr: str


def _run(
    command: Sequence[str], *, cwd: Path, environment: Mapping[str, str], timeout: float
) -> _Finished:
    """Run the CLI in its own process group; ``returncode`` is ``None`` when it was stopped.

    The ``codex`` on a path is a launcher that starts the real binary, so a
    run that outlives its time is stopped as a group, launcher and binary.
    """
    process = subprocess.Popen(  # noqa: S603 - the codex binary the caller named, fixed flags, a scripted prompt
        list(command),
        cwd=cwd,
        env=dict(environment),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            process.kill()
        try:
            stdout, stderr = process.communicate(timeout=_DRAIN_TIMEOUT)
        except subprocess.TimeoutExpired:
            # Something that left the group still holds the pipes; its output is not waited for.
            stdout, stderr = "", ""
        return _Finished(None, stdout, stderr)
    return _Finished(process.returncode, stdout, stderr)


def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1][:_ERROR_LINE_LIMIT] if lines else "it printed nothing on stderr"


def read_version(binary: str, root: Path, environ: Mapping[str, str]) -> str:
    """The version ``binary --version`` reports, read inside the throwaway tree."""
    try:
        finished = _run(
            [binary, "--version"],
            cwd=_Tree(root).project,
            environment=base_environment(root, environ),
            timeout=TURN_TIMEOUT,
        )
    except OSError as exc:
        reason = f"`{binary} --version` could not be started: {exc}"
        raise RecordingError(reason) from exc
    if finished.returncode is None:
        reason = f"`{binary} --version` did not finish in {TURN_TIMEOUT:g} seconds"
        raise RecordingError(reason)
    found = _VERSION.search(finished.stdout)
    if finished.returncode != 0 or found is None:
        reason = (
            f"`{binary} --version` exited {finished.returncode} and printed no version "
            f"({_last_line(finished.stderr or finished.stdout)})"
        )
        raise RecordingError(reason)
    return found.group(0)


def _write_files(project: Path, files: Mapping[str, str]) -> None:
    for name, text in files.items():
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _write_images(project: Path, images: Mapping[str, bytes]) -> None:
    for name, data in images.items():
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def _turn_command(
    binary: str, prompt: str, *, first: bool, images: Sequence[str] = ()
) -> list[str]:
    # The project directory is not a git repository, which `codex exec` otherwise refuses.
    command = [binary, "exec", "--skip-git-repo-check"]
    if not first:
        return [*command, "resume", "--last", prompt]
    # `--image` takes every argument after it, so the prompt goes first.
    return [*command, prompt, *(["--image", *images] if images else [])]


def _kept(root: Path) -> str:
    return (
        f"the CLI's output and the stand-in's request log are under {root} "
        "(pass --workdir to keep them)"
    )


def _check_answers(standin: StandIn, label: str) -> None:
    """Fail the turn when the stand-in had to refuse one of its model calls."""
    problems = standin.problems(label)
    if not problems:
        return
    # A call past the end of the script is the scenario's to fix; anything else is a
    # request the stand-in could not write an answer for.
    where = SCENARIO_FILES if problems == (UNSCRIPTED,) else STANDIN_FILE
    reason = f"{label}: {'; '.join(problems)}"
    raise RecordingError(reason, where)


def _check_script_used(standin: StandIn, label: str, scripted: int) -> None:
    """Fail the turn when the CLI finished without asking for every scripted response."""
    unused = standin.unused()
    if unused:
        reason = (
            f"{label}: the CLI made {scripted - unused} of the {scripted} scripted model "
            "call(s), so the turn did not go the way the scenario scripts it"
        )
        raise RecordingError(reason, SCENARIO_FILES)


def _turn_label(scenario: Scenario, number: int) -> str:
    return f"scenario {scenario.name}, turn {number}"


def _model_ran_as(standin: StandIn, scenario: Scenario) -> str:
    """The model ``scenario`` ran as: the recorder's, or the one its model calls asked for."""
    if not scenario.release_default_model:
        return MODEL
    labels = {_turn_label(scenario, number) for number in range(1, len(scenario.turns) + 1)}
    asked = _once([entry.model for entry in standin.requests(MODEL_CALL) if entry.turn in labels])
    if len(asked) != 1 or not asked[0]:
        named = ", ".join(f"`{model}`" if model else "none" for model in asked) or "none"
        reason = (
            f"scenario {scenario.name}: the scenario leaves the model to the release, and its "
            f"model call(s) asked for {named} where one model name was expected"
        )
        raise RecordingError(reason, STANDIN_FILE)
    return asked[0]


def _record_scenario(
    binary: str,
    scenario: Scenario,
    tree: _Tree,
    *,
    environment: Mapping[str, str],
    standin: StandIn | None,
    timeout: float,
) -> Path:
    """Run one scenario's turns and return the rollout file the CLI wrote for it."""
    _write_files(tree.project, scenario.files)
    _write_images(tree.project, scenario.images)
    before = tree.rollouts()
    for number, turn in enumerate(scenario.turns, start=1):
        label = _turn_label(scenario, number)
        if standin is not None:
            standin.script(label, turn.responses)
        finished = _run(
            _turn_command(binary, turn.prompt, first=number == 1, images=tuple(scenario.images)),
            cwd=tree.project,
            environment=environment,
            timeout=timeout,
        )
        stem = f"{scenario.name}-turn-{number}"
        (tree.logs / f"{stem}.stdout").write_text(finished.stdout, encoding="utf-8")
        (tree.logs / f"{stem}.stderr").write_text(finished.stderr, encoding="utf-8")
        if finished.returncode is None:
            reason = f"{label}: `codex exec` did not finish in {timeout:g} seconds and was stopped"
            raise RecordingError(reason)
        if standin is not None:
            _check_answers(standin, label)
        if finished.returncode != 0:
            reason = (
                f"{label}: `codex exec` exited {finished.returncode}; its last line on stderr: "
                f"{_last_line(finished.stderr)}"
            )
            raise RecordingError(reason)
        if standin is not None:
            _check_script_used(standin, label, len(turn.responses))
    written = sorted(tree.rollouts() - before)
    if not written:
        reason = (
            f"scenario {scenario.name}: `codex exec` exited 0 and wrote no rollout file under "
            f"{tree.sessions}"
        )
        raise RecordingError(reason)
    if len(written) > 1:
        reason = (
            f"scenario {scenario.name}: `codex exec` wrote {len(written)} rollout files under "
            f"{tree.sessions}, and the scenario scripts one session"
        )
        raise RecordingError(reason, SCENARIO_FILES)
    _check_lines_hold(scenario, written[0])
    return written[0]


def _line_members(rollout: Path) -> set[str]:
    """The top-level members of every line of ``rollout`` that is a JSON object."""
    members: set[str] = set()
    with rollout.open(encoding="utf-8", errors="replace") as lines:
        for line in lines:
            try:
                record = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(record, dict):
                members.update(cast("dict[str, object]", record))
    return members


def _check_lines_hold(scenario: Scenario, rollout: Path) -> None:
    """Fail the scenario when no line of its rollout carries a member it exists to record."""
    if not scenario.lines_must_hold:
        return
    held = _line_members(rollout)
    missing = [name for name in scenario.lines_must_hold if name not in held]
    if missing:
        reason = (
            f"scenario {scenario.name}: no line of the rollout the CLI wrote carries "
            f"{', '.join(f'`{name}`' for name in missing)}, which the scenario lists under "
            f"`{LINES_MUST_HOLD}`: this release no longer writes it the way the scenario asks"
        )
        raise RecordingError(reason, SCENARIO_FILES)


def _once(values: Sequence[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(values))


def _record_with_stand_in(
    binary: str,
    scenarios: Sequence[Scenario],
    tree: _Tree,
    environ: Mapping[str, str],
    timeout: float,
) -> Recording:
    rollouts: list[tuple[Scenario, Path, str]] = []
    with StandIn() as standin:
        environment = _stand_in_environment(tree.root, environ, standin)
        try:
            for scenario in scenarios:
                (tree.codex_home / "config.toml").write_text(
                    config_toml(
                        scenario,
                        provider=_STAND_IN_PROVIDER,
                        base_url=standin.base_url,
                        key_variable=_STAND_IN_KEY_VARIABLE,
                        sandbox=scenario.sandbox,
                    ),
                    encoding="utf-8",
                )
                rollout = _record_scenario(
                    binary,
                    scenario,
                    tree,
                    environment=environment,
                    standin=standin,
                    timeout=timeout,
                )
                rollouts.append((scenario, rollout, _model_ran_as(standin, scenario)))
        finally:
            standin.write_log(tree.root / "requests.jsonl")
        answered = [entry for entry in standin.requests(MODEL_CALL) if not entry.note]
        return Recording(
            sessions_root=tree.sessions,
            scenarios=tuple(scenario.name for scenario in scenarios),
            model_calls=len(answered),
            refused=_once([entry.target for entry in standin.requests(OUTBOUND_CALL)]),
            side_calls=_once(
                [f"{entry.method} {entry.target}" for entry in standin.requests(SIDE_CALL)]
            ),
            rollouts=tuple(rollouts),
        )


def _record_with_real_model(
    binary: str,
    scenarios: Sequence[Scenario],
    tree: _Tree,
    environ: Mapping[str, str],
    timeout: float,
) -> Recording:
    environment = _real_environment(tree.root, environ)
    for scenario in scenarios:
        (tree.codex_home / "config.toml").write_text(
            config_toml(
                scenario,
                provider=_REAL_PROVIDER,
                base_url=environ.get(_REAL_BASE_URL_VARIABLE) or _REAL_BASE_URL,
                key_variable=REAL_KEY_VARIABLE,
                sandbox=SANDBOX_READ_ONLY,
            ),
            encoding="utf-8",
        )
        _record_scenario(
            binary, scenario, tree, environment=environment, standin=None, timeout=timeout
        )
    return Recording(
        sessions_root=tree.sessions,
        scenarios=tuple(scenario.name for scenario in scenarios),
        model_calls=0,
    )


def record(
    binary: str,
    scenarios: Sequence[Scenario],
    root: Path,
    *,
    real_model: bool = False,
    environ: Mapping[str, str] | None = None,
    timeout: float = TURN_TIMEOUT,
) -> Recording:
    """Run ``scenarios`` through ``binary`` in the tree under ``root`` (see :func:`make_tree`).

    ``environ`` is the caller's environment (``os.environ`` by default), of
    which only the path, and with a real model the key and the proxies, are
    passed on. Raises :class:`RecordingError` for the first turn that did
    not go as scripted; the reason ends with where the CLI's output was kept.
    """
    caller = os.environ if environ is None else environ
    tree = _Tree(root)
    try:
        if real_model:
            return _record_with_real_model(binary, scenarios, tree, caller, timeout)
        return _record_with_stand_in(binary, scenarios, tree, caller, timeout)
    except RecordingError as failure:
        reason = f"{failure.reason}; {_kept(root)}"
        raise RecordingError(reason, failure.where) from failure
    except OSError as exc:
        reason = f"`{binary} exec` could not be started: {exc}"
        raise RecordingError(reason) from exc


__all__ = [
    "MODEL",
    "REAL_KEY_VARIABLE",
    "RECORDER_FILE",
    "SCENARIO_FILES",
    "STANDIN_FILE",
    "TURN_TIMEOUT",
    "Recording",
    "RecordingError",
    "base_environment",
    "config_toml",
    "make_tree",
    "read_version",
    "record",
]

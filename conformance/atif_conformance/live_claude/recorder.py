# SPDX-License-Identifier: Apache-2.0

"""Drive the ``claude`` binary through the scenarios in a throwaway tree, and check what it did.

THE TREE. Everything the CLI reads or writes during a recording sits under
one directory of the run's working directory::

    <workdir>/live/claude-code/
      home/            HOME, and the XDG directories under it
      config/          CLAUDE_CONFIG_DIR; the sessions land in config/projects/
      project/         the working directory the CLI is started in
      tmp/             TMPDIR
      output/          the CLI's stdout and stderr, one pair per prompt
      requests.jsonl   the stand-in's log of every request it received

THE ENVIRONMENT. With the stand-in, the CLI is started with an environment
built from nothing but ``PATH`` and the locale: no credential, no setting and
no proxy of the developer's reaches it. ``ANTHROPIC_BASE_URL`` is the
stand-in, ``ANTHROPIC_API_KEY`` is a placeholder, the CLI's own switches turn
off the updater, telemetry and error reporting, and the proxy variables point
at the stand-in too, with the loopback addresses exempt, so a call the CLI
still tries to make to another host arrives at the stand-in and is refused
there.

With ``--real-model`` there is no stand-in: the CLI gets the developer's
environment, with only the config directory replaced, and talks to whatever
that environment's credentials reach.

THE MODEL. Every scenario asks for :data:`MODEL` by name, except one that
sets ``release_default_model``: the CLI is then given no ``--model``, and the
session names the model the release picks for an API key at a custom base
URL, which is what the stand-in looks like to it.

THE CHECKS. A prompt that exits nonzero, reports an error in its JSON
result, or outlives its timeout fails the recording, and so does a scenario
whose session file is missing or lacks a record type or attachment type the
scenario says it must hold (``session_must_hold``: a scenario that exists to
make a release write one name is not a pass once the release stops writing
it). With the stand-in, a scenario also fails when
the CLI did not ask for every scripted turn (a tool call it never made) or
asked for more turns than the script holds. Each failure is a
:class:`RecordingError` that names the scenario and the file to edit; the
source turns it into a ``not-run`` row.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, cast

from atif_conformance.live_claude.standin import USAGE, Kind, StandIn
from atif_conformance.model import FixHere

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from atif_conformance.live_claude.scenarios import Scenario
    from atif_conformance.live_claude.standin import Exchange

#: The model a scenario asks for: one the price table holds, so a healthy recording prices.
#: A scenario that sets ``release_default_model`` names no model, and runs as the model the
#: installed release picks by itself.
MODEL: Final = "claude-sonnet-5"
#: The seconds one prompt gets. A scripted turn takes a second or two; this is for a slow start.
PROMPT_TIMEOUT: Final = 180.0
#: The seconds ``claude --version`` gets.
VERSION_TIMEOUT: Final = 60.0

#: What the CLI is given as its API key. It is not a key and no service would accept it.
PLACEHOLDER_API_KEY: Final = "conformance-stand-in-not-a-key"

#: The variables one of which has to be set for a recording against the real model: an API
#: key, a bearer or OAuth token, or the switch to a cloud provider that brings its own.
CREDENTIAL_VARIABLES: Final = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
)

STANDIN_FILE: Final = "conformance/atif_conformance/live_claude/standin.py"
RECORDER_FILE: Final = "conformance/atif_conformance/live_claude/recorder.py"

#: Where the stand-in's request log is, relative to the run's working directory.
STANDIN_LOG_NAME: Final = "live/claude-code/requests.jsonl"

_VERSION: Final = re.compile(r"\d+\.\d+\.\d+[^\s]*")
#: How much of the CLI's own error output a failure quotes.
_QUOTED: Final = 300


class RecordingError(Exception):
    """A recording that did not deliver, with the reason and where to fix it."""

    def __init__(self, reason: str, fix_here: tuple[FixHere, ...] = ()) -> None:
        super().__init__(reason)
        self.reason = reason
        self.fix_here = fix_here


@dataclass(frozen=True, slots=True)
class Tree:
    """The throwaway directories of one recording."""

    root: Path

    @property
    def home(self) -> Path:
        """The CLI's ``HOME``."""
        return self.root / "home"

    @property
    def config(self) -> Path:
        """The CLI's ``CLAUDE_CONFIG_DIR``."""
        return self.root / "config"

    @property
    def projects(self) -> Path:
        """Where the CLI writes its sessions: a ``projects`` transcript root."""
        return self.config / "projects"

    @property
    def project(self) -> Path:
        """The directory the CLI is started in."""
        return self.root / "project"

    @property
    def tmp(self) -> Path:
        """The CLI's ``TMPDIR``."""
        return self.root / "tmp"

    @property
    def output(self) -> Path:
        """Where each prompt's stdout and stderr are kept."""
        return self.root / "output"

    @property
    def request_log(self) -> Path:
        """The stand-in's log of the requests it received."""
        return self.root / "requests.jsonl"

    def create(self) -> None:
        """Make the tree, empty: a recording never adds to an earlier one's sessions."""
        shutil.rmtree(self.root, ignore_errors=True)
        for directory in (self.home, self.config, self.project, self.tmp, self.output):
            directory.mkdir(parents=True)


@dataclass(frozen=True, slots=True)
class Recording:
    """What a recording did: the scenarios it ran and every request the stand-in received.

    ``sessions`` holds, per scenario in run order, the scenario as it ran
    (its project directory filled in) and the session file the CLI wrote for
    it. ``release_models`` holds, for each scenario that left the model to
    the release, the scenario's name and the model its calls asked for.
    """

    scenarios: tuple[str, ...]
    exchanges: tuple[Exchange, ...]
    sessions: tuple[tuple[Scenario, Path], ...] = ()
    release_models: tuple[tuple[str, str], ...] = ()

    def model_of(self, scenario: str) -> str:
        """The model ``scenario`` ran as: the recorder's, or the one the release picked."""
        return dict(self.release_models).get(scenario, MODEL)

    def summary(self) -> str:
        """One clause for the session set's description: scenarios, requests, refusals."""
        text = f"{len(self.scenarios)} scenario(s) ({', '.join(self.scenarios)})"
        if not self.exchanges:
            return f"{text} against the real model"
        scripted = sum(1 for exchange in self.exchanges if exchange.kind is Kind.SCRIPTED)
        refused = sorted(
            {exchange.target for exchange in self.exchanges if exchange.kind is Kind.OUTSIDE}
        )
        text += (
            f"; the stand-in received {len(self.exchanges)} request(s) and answered "
            f"{scripted} with a scripted turn"
        )
        if refused:
            text += f"; it refused request(s) to {', '.join(refused)}"
        return text


def isolated_environment(tree: Tree) -> dict[str, str]:
    """An environment that holds nothing of the developer's but ``PATH`` and the locale."""
    home = tree.home
    return {
        "PATH": os.environ.get("PATH", os.defpath),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "TERM": "dumb",
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "TMPDIR": str(tree.tmp),
        "CLAUDE_CONFIG_DIR": str(tree.config),
    }


def standin_environment(tree: Tree, url: str) -> dict[str, str]:
    """The environment of a CLI whose only reachable endpoint is the stand-in at ``url``."""
    environment = isolated_environment(tree)
    environment.update(
        {
            "ANTHROPIC_BASE_URL": url,
            "ANTHROPIC_API_KEY": PLACEHOLDER_API_KEY,
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "DISABLE_AUTOUPDATER": "1",
            "DISABLE_TELEMETRY": "1",
            "DISABLE_ERROR_REPORTING": "1",
        }
    )
    for name in ("HTTP_PROXY", "HTTPS_PROXY"):
        environment[name] = environment[name.lower()] = url
    environment["NO_PROXY"] = environment["no_proxy"] = "127.0.0.1,localhost"
    return environment


def real_model_environment(tree: Tree) -> dict[str, str]:
    """The developer's environment with the config directory replaced by the tree's."""
    return {**os.environ, "CLAUDE_CONFIG_DIR": str(tree.config)}


def has_credentials(environment: Mapping[str, str] = os.environ) -> bool:
    """Whether the environment names a credential the CLI could reach the real model with."""
    return any(environment.get(name) for name in CREDENTIAL_VARIABLES)


def read_version(
    binary: str, environment: Mapping[str, str], *, timeout: float = VERSION_TIMEOUT
) -> str:
    """The version ``binary --version`` reports."""
    try:
        completed = subprocess.run(  # noqa: S603 - the binary is the CLI the caller named
            [binary, "--version"],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
            env=dict(environment),
            stdin=subprocess.DEVNULL,
        )
    except OSError as exc:
        message = f"`{binary} --version` could not be started: {exc}"
        raise RecordingError(message) from exc
    except subprocess.TimeoutExpired as exc:
        message = f"`{binary} --version` did not finish within {timeout:g} seconds"
        raise RecordingError(message) from exc
    found = _VERSION.search(completed.stdout)
    if completed.returncode != 0 or found is None:
        said = (completed.stdout + completed.stderr).strip()[:_QUOTED]
        message = (
            f"`{binary} --version` exited {completed.returncode} and printed no version: {said!r}"
        )
        raise RecordingError(message)
    return found.group(0)


def prompt_command(
    binary: str,
    prompt: str,
    session_id: str,
    *,
    model: str | None,
    allowed_tools: Sequence[str],
    resume: bool,
    agent: str | None = None,
) -> list[str]:
    """The command that gives the CLI one prompt, non-interactively.

    The prompt comes before the options because ``--allowedTools`` takes
    every argument after it. ``agent`` starts the session as that named
    agent, which is how a host that runs Claude Code as an agent starts it.
    """
    command = [binary, "--print", prompt, "--output-format", "json"]
    if model is not None:
        command += ["--model", model]
    if agent is not None:
        command += ["--agent", agent]
    command += ["--resume", session_id] if resume else ["--session-id", session_id]
    if allowed_tools:
        command += ["--allowedTools", ",".join(allowed_tools)]
    return command


def _quoted(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()[-_QUOTED:]
    except OSError:
        return ""


def _reported_error(stdout: Path) -> str | None:
    """What the CLI's JSON result says went wrong, when it says the prompt failed."""
    try:
        result = json.loads(stdout.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None
    if not isinstance(result, dict):
        return None
    document = cast("dict[str, Any]", result)
    if document.get("is_error") is not True:
        return None
    return f"{document.get('subtype')}: {str(document.get('result'))[:_QUOTED]}"


def run_prompt(
    command: Sequence[str],
    *,
    tree: Tree,
    environment: Mapping[str, str],
    label: str,
    timeout: float,
    fix_here: tuple[FixHere, ...],
) -> None:
    """Run one prompt to its end, or raise why it did not get there.

    The CLI runs in its own process group, so a prompt stopped at its timeout
    takes the tools it started with it.
    """
    stem = label.replace(" ", "-")
    stdout, stderr = tree.output / f"{stem}.stdout", tree.output / f"{stem}.stderr"
    with stdout.open("wb") as out, stderr.open("wb") as err:
        try:
            process = subprocess.Popen(  # noqa: S603 - the binary is the CLI the caller named
                list(command),
                cwd=tree.project,
                env=dict(environment),
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                start_new_session=True,
            )
        except OSError as exc:
            message = f"{label}: `{command[0]}` could not be started: {exc}"
            raise RecordingError(message) from exc
        try:
            returncode = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            message = (
                f"{label}: `{command[0]}` did not finish within {timeout:g} seconds; "
                f"its output is under {tree.output}"
            )
            raise RecordingError(message, fix_here) from exc
    if returncode != 0:
        said = _quoted(stderr) or _quoted(stdout)
        message = f"{label}: `{command[0]}` exited {returncode}: {said!r}"
        raise RecordingError(message, fix_here)
    reported = _reported_error(stdout)
    if reported is not None:
        message = f"{label}: `{command[0]}` exited 0 and reported an error ({reported})"
        raise RecordingError(message, fix_here)


def check_scripts(scenario: Scenario, exchanges: Sequence[Exchange]) -> None:
    """Raise unless the CLI asked for every scripted turn of ``scenario`` and no more."""
    fix_here = (FixHere(scenario.file, "scripts"), FixHere(STANDIN_FILE, "find_turn"))
    mine = [exchange for exchange in exchanges if exchange.scenario == scenario.name]
    for exchange in mine:
        if exchange.kind is Kind.EXHAUSTED:
            script = next(s for s in scenario.scripts if s.marker == exchange.marker)
            message = (
                f"scenario {scenario.name}: the CLI asked for turn {(exchange.turn or 0) + 1} "
                f"of the script `{exchange.marker}`, which holds {len(script.turns)}"
            )
            raise RecordingError(message, fix_here)
    for script in scenario.scripts:
        asked = {
            exchange.turn
            for exchange in mine
            if exchange.kind is Kind.SCRIPTED and exchange.marker == script.marker
        }
        missing = [index + 1 for index in range(len(script.turns)) if index not in asked]
        if missing:
            message = (
                f"scenario {scenario.name}: the CLI never asked for turn(s) "
                f"{', '.join(str(index) for index in missing)} of the script `{script.marker}` "
                f"({len(script.turns)} turn(s)); it made {len(mine)} request(s) to the stand-in, "
                f"logged in {STANDIN_LOG_NAME} under the working directory"
            )
            raise RecordingError(message, fix_here)


def model_ran_as(scenario: Scenario, exchanges: Sequence[Exchange]) -> str:
    """The model a scenario that names none ran as: the one its scripted calls asked for.

    Raises unless every scripted call of the scenario named the same model:
    with none, or with two, nothing says which model the session's steps
    have to name.
    """
    asked = sorted(
        {
            exchange.model or ""
            for exchange in exchanges
            if exchange.scenario == scenario.name and exchange.kind is Kind.SCRIPTED
        }
    )
    if len(asked) != 1 or not asked[0]:
        named = ", ".join(f"`{model}`" if model else "none" for model in asked) or "none"
        message = (
            f"scenario {scenario.name}: the scenario leaves the model to the release, and its "
            f"model call(s) asked for {named} where one model name was expected"
        )
        raise RecordingError(message, (FixHere(scenario.file), FixHere(STANDIN_FILE)))
    return asked[0]


def names_written(session: Path) -> tuple[set[str], set[str]]:
    """The record types and the attachment types of one session file, as two sets of names."""
    record_types: set[str] = set()
    attachment_types: set[str] = set()
    try:
        lines = session.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return record_types, attachment_types
    for line in lines:
        try:
            raw = json.loads(line)
        except ValueError:
            continue
        if not isinstance(raw, dict):
            continue
        record = cast("dict[str, Any]", raw)
        record_type = record.get("type")
        if isinstance(record_type, str):
            record_types.add(record_type)
        attachment = record.get("attachment")
        if record_type == "attachment" and isinstance(attachment, dict):
            attachment_type = cast("dict[str, Any]", attachment).get("type")
            if isinstance(attachment_type, str):
                attachment_types.add(attachment_type)
    return record_types, attachment_types


def check_session_holds(scenario: Scenario, session: Path) -> None:
    """Raise unless ``session`` holds every name the scenario says the release must write."""
    if not scenario.must_hold_record_types and not scenario.must_hold_attachment_types:
        return
    record_types, attachment_types = names_written(session)
    missing = [
        f"record type `{name}`"
        for name in scenario.must_hold_record_types
        if name not in record_types
    ] + [
        f"attachment type `{name}`"
        for name in scenario.must_hold_attachment_types
        if name not in attachment_types
    ]
    if missing:
        message = (
            f"scenario {scenario.name}: the session the CLI wrote holds no "
            f"{', no '.join(missing)}, which the scenario exists to make a release write; "
            "this release no longer writes it for that run, so nothing here says what it "
            "writes instead"
        )
        raise RecordingError(
            message,
            (FixHere(scenario.file, "session_must_hold"), FixHere(RECORDER_FILE, "prompt_command")),
        )


def _record_scenario(
    binary: str,
    scenario: Scenario,
    tree: Tree,
    environment: Mapping[str, str],
    *,
    model: str | None,
    timeout: float,
) -> Path:
    """Run one scenario's prompts and return the session file the CLI wrote for it."""
    for name, text in scenario.files:
        path = tree.project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    session_id = str(uuid.uuid4())
    fix_here = (FixHere(scenario.file), FixHere(RECORDER_FILE, "prompt_command"))
    if scenario.release_default_model:
        model = None
    for index, prompt in enumerate(scenario.prompts):
        run_prompt(
            prompt_command(
                binary,
                prompt,
                session_id,
                model=model,
                allowed_tools=scenario.allowed_tools,
                resume=index > 0,
                agent=scenario.agent,
            ),
            tree=tree,
            environment=environment,
            label=f"scenario {scenario.name} prompt {index + 1}",
            timeout=timeout,
            fix_here=fix_here,
        )
    written = sorted(tree.projects.glob(f"*/{session_id}.jsonl"))
    if not written:
        message = (
            f"scenario {scenario.name}: `{binary}` exited 0 and wrote no session file "
            f"under {tree.projects}"
        )
        raise RecordingError(message, fix_here)
    return written[0]


def record(
    binary: str,
    scenarios: Sequence[Scenario],
    tree: Tree,
    *,
    real_model: bool = False,
    timeout: float = PROMPT_TIMEOUT,
) -> Recording:
    """Run every scenario through ``binary`` in ``tree``; the sessions land in ``tree.projects``.

    Stops at the first scenario that fails and raises its
    :class:`RecordingError`: a session set with a scenario missing would read
    as having covered it.
    """
    placed = [scenario.in_project(tree.project) for scenario in scenarios]
    names = tuple(scenario.name for scenario in placed)
    if real_model:
        environment = real_model_environment(tree)
        model = None if environment.get("ANTHROPIC_MODEL") else MODEL
        sessions: list[tuple[Scenario, Path]] = []
        for scenario in placed:
            session = _record_scenario(
                binary, scenario, tree, environment, model=model, timeout=timeout
            )
            check_session_holds(scenario, session)
            sessions.append((scenario, session))
        return Recording(names, (), tuple(sessions))
    sessions = []
    release_models: list[tuple[str, str]] = []
    with StandIn(tree.request_log) as standin:
        environment = standin_environment(tree, standin.url)
        for scenario in placed:
            standin.use(scenario)
            session = _record_scenario(
                binary, scenario, tree, environment, model=MODEL, timeout=timeout
            )
            # The script first: a release that never made the call a scenario scripts wrote no
            # record for it either, and the turn it left out is the thing to report.
            check_scripts(scenario, standin.exchanges)
            check_session_holds(scenario, session)
            if scenario.release_default_model:
                release_models.append((scenario.name, model_ran_as(scenario, standin.exchanges)))
            sessions.append((scenario, session))
        return Recording(names, standin.exchanges, tuple(sessions), tuple(release_models))


__all__ = [
    "CREDENTIAL_VARIABLES",
    "MODEL",
    "PLACEHOLDER_API_KEY",
    "PROMPT_TIMEOUT",
    "RECORDER_FILE",
    "STANDIN_FILE",
    "USAGE",
    "VERSION_TIMEOUT",
    "Recording",
    "RecordingError",
    "Tree",
    "check_scripts",
    "check_session_holds",
    "has_credentials",
    "isolated_environment",
    "model_ran_as",
    "names_written",
    "prompt_command",
    "read_version",
    "real_model_environment",
    "record",
    "run_prompt",
    "standin_environment",
]

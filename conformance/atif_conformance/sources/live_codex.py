# SPDX-License-Identifier: Apache-2.0

"""Fresh Codex rollouts, recorded by driving the installed ``codex`` CLI.

The source runs the real binary through the scripted scenarios under
``conformance/scenarios/codex/`` in a throwaway ``CODEX_HOME`` under the
run's working directory, with a custom model provider whose base URL is a
local stand-in that replays scripted responses
(:mod:`atif_conformance.live_codex`). The CLI then writes real rollout files
at its own version with no model call and no secret, and the source hands
them over as a session set. Nothing under the developer's own ``~/.codex`` is
read or written.

The binary is ``--codex-bin``, else the ``codex`` on the path. With
``--codex-version`` the binary must report that version, which is how the
release workflow knows it tested the release it installed.

With the stand-in the set also says what each rollout must hold
(``SessionSet.scripted``): the prompts, messages, reasoning, commands, model
and token counts of its scenario, which the ``values`` row asks the converted
trajectory for. The model is the one the recorder configured, or, for the
scenario that configures none, the one the CLI asked the stand-in for.
Against the real model nothing is scripted, so it does not.

Every way the recording can fail to deliver is a ``not-run`` with its
reason: no binary, another version than the one asked for, a CLI that exits
nonzero or outlives its time, a turn that did not follow its script, a run
that wrote no rollout. With ``--real-model`` the scenarios' prompts go to
the real model with the caller's ``OPENAI_API_KEY``; that is never the
default.
"""

from __future__ import annotations

import dataclasses
import os
import shutil
from typing import TYPE_CHECKING, Final

from atif_conformance.live_codex.recorder import (
    REAL_KEY_VARIABLE,
    RECORDER_FILE,
    SCENARIO_FILES,
    TURN_TIMEOUT,
    Recording,
    RecordingError,
    make_tree,
    read_version,
    record,
)
from atif_conformance.live_codex.scenarios import (
    SCENARIO_DIR,
    ScenarioError,
    load_scenarios,
    scripted_session,
)
from atif_conformance.model import FixHere, NotRun, SessionSet, Source
from atif_conformance.sessions import session_set_from_root
from atif_converter.domain.agents import AgentSource

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from atif_conformance.model import Options

NAME: Final = "live"

#: The key of ``Options.expected_versions`` that names the Codex release a caller wants tested.
_UPSTREAM: Final = "codex"
_INSTALL: Final = "npm install -g @openai/codex"
#: How many refused or side calls the session set's description lists by name.
_LISTED: Final = 5


def _listed(values: tuple[str, ...]) -> str:
    shown = ", ".join(values[:_LISTED])
    return shown if len(values) <= _LISTED else f"{shown} and {len(values) - _LISTED} more"


def _described(recording: Recording, version: str, *, real_model: bool) -> str:
    """How the set was made, in the words the report's session table shows."""
    names = ", ".join(recording.scenarios)
    text = f"recorded by codex {version} through {len(recording.scenarios)} scenario(s) ({names})"
    if real_model:
        return f"{text} against the real model"
    text += f" against the local stand-in, which answered {recording.model_calls} model call(s)"
    if recording.refused:
        text += (
            f" and refused {len(recording.refused)} call(s) to other hosts "
            f"({_listed(recording.refused)})"
        )
    if recording.side_calls:
        text += (
            f"; {len(recording.side_calls)} other path(s) were asked for and not served "
            f"({_listed(recording.side_calls)})"
        )
    return text


class _NoRecordingError(Exception):
    """Why no recording was handed over, and the files that would let one be."""

    def __init__(self, reason: str, *fix_here: FixHere) -> None:
        super().__init__(reason)
        self.reason = reason
        self.fix_here = fix_here


def _binary(options: Options, caller: Mapping[str, str]) -> str:
    binary = options.codex_bin or shutil.which("codex", path=caller.get("PATH"))
    if binary is None:
        reason = (
            f"no `codex` on the path: install it (`{_INSTALL}`) or name a binary with --codex-bin"
        )
        raise _NoRecordingError(reason)
    if options.real_model and not caller.get(REAL_KEY_VARIABLE):
        reason = f"--real-model needs {REAL_KEY_VARIABLE} in the environment, and it is not set"
        raise _NoRecordingError(reason)
    return binary


def _version(binary: str, root: Path, options: Options, caller: Mapping[str, str]) -> str:
    try:
        version = read_version(binary, root, caller)
    except RecordingError as failure:
        raise _NoRecordingError(failure.reason) from failure
    expected = options.expected_versions.get(_UPSTREAM)
    if expected is not None and expected != version:
        reason = (
            f"{binary} reports version {version}, and this run was asked to test {expected}: "
            f"install that release (`{_INSTALL}@{expected}`) or name its binary with --codex-bin"
        )
        raise _NoRecordingError(reason)
    return version


def _recorded(
    options: Options, scenario_dir: Path, caller: Mapping[str, str], timeout: float
) -> SessionSet:
    binary = _binary(options, caller)
    try:
        scenarios = load_scenarios(scenario_dir)
    except ScenarioError as exc:
        reason = f"a Codex scenario cannot be run: {exc}"
        raise _NoRecordingError(reason, FixHere(SCENARIO_FILES)) from exc
    root = options.workdir / "live" / "codex"
    make_tree(root)
    version = _version(binary, root, options, caller)
    try:
        recording = record(
            binary,
            scenarios,
            root,
            real_model=options.real_model,
            environ=caller,
            timeout=timeout,
        )
    except RecordingError as failure:
        reason = f"codex {version} could not be driven through the scenarios: {failure.reason}"
        raise _NoRecordingError(reason, FixHere(failure.where)) from failure
    outcome = session_set_from_root(
        AgentSource.CODEX, NAME, recording.sessions_root, version=version
    )
    if isinstance(outcome, NotRun):
        raise _NoRecordingError(outcome.reason, FixHere(RECORDER_FILE))
    made = _described(recording, version, real_model=options.real_model)
    scripted = (
        ()
        if options.real_model
        else tuple(
            scripted_session(
                scenario, rollout, model=model, file=f"{SCENARIO_FILES}/{scenario.name}.json"
            )
            for scenario, rollout, model in recording.rollouts
        )
    )
    return dataclasses.replace(
        outcome, description=f"{outcome.description}; {made}", scripted=scripted
    )


def collect(
    options: Options,
    *,
    scenario_dir: Path = SCENARIO_DIR,
    environ: Mapping[str, str] | None = None,
    timeout: float = TURN_TIMEOUT,
) -> SessionSet | NotRun:
    """Record the scenarios with the installed CLI and return the rollouts it wrote.

    ``scenario_dir``, ``environ`` (the caller's environment, ``os.environ``
    by default) and ``timeout`` (seconds per ``codex exec``) are what a test
    replaces; the registered source uses the defaults.
    """
    caller = os.environ if environ is None else environ
    try:
        return _recorded(options, scenario_dir, caller, timeout)
    except _NoRecordingError as stop:
        return NotRun(stop.reason, stop.fix_here)


def _collect(options: Options) -> SessionSet | NotRun | None:
    return collect(options)


SOURCE: Final = Source(name=NAME, agent=AgentSource.CODEX, collect=_collect, offline=False)

__all__ = ["NAME", "SOURCE", "collect"]

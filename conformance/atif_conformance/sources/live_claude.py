# SPDX-License-Identifier: Apache-2.0

"""Fresh Claude Code sessions, recorded now by driving the installed CLI.

The source runs the real ``claude`` binary through the scripted scenarios of
``conformance/scenarios/claude-code/`` in a throwaway home, config directory
and project under the run's working directory, with ``ANTHROPIC_BASE_URL``
pointed at a local stand-in for the Anthropic Messages endpoint that replays
each scenario's scripted answers (:mod:`atif_conformance.live_claude`). The
CLI then writes real session files at its own version with no model call and
no secret, and the source hands them over as a session set whose ``version``
is the one the binary reports.

With the stand-in the set also says what each session must hold
(``SessionSet.scripted``): the prompts, answers, reasoning, tool calls, model
and token counts of its scenario, which the ``values`` row asks the converted
trajectory for. One scenario names no model, so its session names the model
the release defaults to and the ``price`` row sees it. Against the real model
nothing is scripted, so it does not.

It never reads as a pass when it could not record: no binary, a binary at
another version than the caller asked for, a prompt that failed or timed out,
a scenario the CLI did not follow, or no session file is each a ``not-run``
row with its reason.

``--real-model`` swaps the stand-in for the real model, reached with the
credentials in the developer's environment. Nothing sets it by default.
"""

from __future__ import annotations

import dataclasses
import shutil
from typing import TYPE_CHECKING, Final

from atif_conformance.live_claude.recorder import (
    CREDENTIAL_VARIABLES,
    PROMPT_TIMEOUT,
    RECORDER_FILE,
    USAGE,
    RecordingError,
    Tree,
    has_credentials,
    isolated_environment,
    read_version,
    record,
)
from atif_conformance.live_claude.scenarios import (
    ScenarioError,
    load_scenarios,
    scripted_session,
)
from atif_conformance.model import FixHere, NotRun, SessionSet, Source
from atif_conformance.sessions import session_set_from_root
from atif_converter.domain.agents import AgentSource

if TYPE_CHECKING:
    from atif_conformance.model import Options

NAME: Final = "live"

#: The key of this CLI in ``Options.expected_versions`` and in the pins file.
UPSTREAM: Final = "claude-code"


def _binary(options: Options) -> str:
    named = options.claude_bin
    binary = shutil.which(named or "claude")
    if binary is not None:
        return binary
    if named:
        message = f"`{named}` (--claude-bin) is not an executable file"
        raise RecordingError(message)
    message = (
        "no `claude` on PATH: install one with `npm install -g @anthropic-ai/claude-code`, "
        "or name a binary with --claude-bin"
    )
    raise RecordingError(message)


def _record(options: Options, prompt_timeout: float) -> SessionSet:
    binary = _binary(options)
    try:
        scenarios = load_scenarios(options.repo_root)
    except ScenarioError as exc:
        raise RecordingError(str(exc), (FixHere(exc.file),)) from exc
    if options.real_model and not has_credentials():
        message = (
            "--real-model needs a credential in the environment and none of "
            f"{', '.join(CREDENTIAL_VARIABLES)} is set"
        )
        raise RecordingError(message)
    tree = Tree(options.workdir / "live" / UPSTREAM)
    tree.create()
    version = read_version(binary, isolated_environment(tree))
    expected = options.expected_versions.get(UPSTREAM)
    if expected is not None and version != expected:
        message = (
            f"`{binary}` is Claude Code {version} and the run asked for {expected}: install "
            f"`@anthropic-ai/claude-code@{expected}` or name its binary with --claude-bin"
        )
        raise RecordingError(message)
    recording = record(
        binary, scenarios, tree, real_model=options.real_model, timeout=prompt_timeout
    )
    outcome = session_set_from_root(AgentSource.CLAUDE_CODE, NAME, tree.projects, version=version)
    if isinstance(outcome, NotRun):
        raise RecordingError(outcome.reason, (FixHere(RECORDER_FILE, "record"),))
    scripted = (
        ()
        if options.real_model
        else tuple(
            scripted_session(
                scenario, session, model=recording.model_of(scenario.name), usage=USAGE
            )
            for scenario, session in recording.sessions
        )
    )
    return dataclasses.replace(
        outcome,
        description=(
            f"{outcome.description}, written by Claude Code {version} run through "
            f"{recording.summary()}"
        ),
        scripted=scripted,
    )


def collect(options: Options, *, prompt_timeout: float = PROMPT_TIMEOUT) -> SessionSet | NotRun:
    """Record the scenarios with the installed CLI and hand over the sessions it wrote.

    ``prompt_timeout`` is the seconds each prompt gets before the recording
    is given up as ``not-run``.
    """
    try:
        return _record(options, prompt_timeout)
    except RecordingError as exc:
        return NotRun(exc.reason, exc.fix_here)


def _collect(options: Options) -> SessionSet | NotRun | None:
    return collect(options)


SOURCE: Final = Source(name=NAME, agent=AgentSource.CLAUDE_CODE, collect=_collect, offline=False)

__all__ = ["NAME", "SOURCE", "UPSTREAM", "collect"]

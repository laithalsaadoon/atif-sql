# SPDX-License-Identifier: Apache-2.0

r"""The scripted scenarios a live Codex recording runs, read from JSON files.

A scenario is data, one file under ``conformance/scenarios/codex/``, so adding
a case the rollout format should be exercised on is a new file and no code.
Files run in name order, and the file's stem is the scenario's name.

THE FILE. One JSON object::

    {
        "summary": "what the scenario exercises, in one sentence",
        "sandbox": "read-only",
        "config": {"model_auto_compact_token_limit": 1000},
        "files": {"notes.txt": "alpha\n"},
        "turns": [
            {
                "prompt": "what the user asks",
                "responses": [
                    {
                        "output": [{"reasoning": "..."}, {"shell": "cat notes.txt"}],
                        "usage": {"input_tokens": 120, "output_tokens": 20},
                    },
                    {
                        "output": [{"message": "..."}],
                        "usage": {"input_tokens": 150, "output_tokens": 8},
                    },
                ],
            }
        ],
    }

``turns`` holds one entry per user prompt. The first runs as ``codex exec``
and each later one as ``codex exec resume --last``, which appends to the same
rollout. ``responses`` are the model responses of that turn, in the order the
CLI asks for them: one per model call, so a response that ends in a ``shell``
call is followed by the response that reads the command's output.

An ``output`` entry is one item of a model response, in a vocabulary of three:
``message`` (assistant text), ``reasoning`` (a reasoning summary) and
``shell`` (a command for the CLI's shell tool). The stand-in turns each into
the wire item the installed CLI understands, so a scenario does not name a
tool that one release calls ``exec_command`` and another calls ``shell``.

``sandbox`` is ``read-only`` or ``danger-full-access`` (Codex's own names).
A scenario that runs a command uses the second: the commands come from this
file and run in a throwaway directory, and the sandbox a host can or cannot
set up is not what the recording is about. ``config`` adds top-level keys to
the throwaway ``config.toml``. ``files`` are written into the project
directory before the scenario runs. ``features`` adds entries to the
``[features]`` table of that ``config.toml``, by Codex's own feature keys, each
true or false: it is how a scenario turns on something a release ships off by
default. ``images`` are files too, each a relative path and the file's bytes
in base64 (an image is not text), and each is attached to the first turn's
prompt with ``--image``. ``sandbox``, ``config``, ``features``, ``files``,
``images``, ``lines_must_hold`` and every ``usage`` field are optional.

``"lines_must_hold": ["images"]`` lists members that some line of the rollout
has to carry at its top level, beside ``type`` and ``payload``. A scenario
that exists to make a release write one member lists it, so a release that
stops writing it fails the recording instead of passing it.

``"release_default_model": true`` runs the scenario with no ``model`` in the
``config.toml``, so the CLI picks the model its release defaults to and the
rollout names it. Every other scenario runs as the recorder's own model, one
the price table holds; this one is how a release that changes its default to
a model the table does not price becomes a ``price`` row. The script cannot
know that model's name: the recorder reads it off the model call the CLI
made, and the ``values`` row asks every agent step for that name.

WHAT THE ROLLOUT MUST HOLD. The rollout the CLI writes holds what the
scenario scripted, and the ``values`` row of the report asks the converted
trajectory for each scripted value back (:func:`scripted_session`): the
prompts, the messages, the reasoning, each command, the model, and the sums
of the ``usage`` counts. What a command prints is not in the script, so a
``shell`` entry may say it: ``"result_holds"`` is text the command's output
has to contain, and ``"result_is_error": true`` says the command has to
fail. Without the second the result must not be marked as an error.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Final, cast

from atif_conformance.model import Scripted, ScriptedCall

if TYPE_CHECKING:
    from collections.abc import Mapping

#: Where the scenarios are committed: ``conformance/scenarios/codex/``.
SCENARIO_DIR: Final = Path(__file__).resolve().parents[2] / "scenarios" / "codex"

#: The sandbox modes a scenario may ask for, in Codex's own names.
SANDBOX_READ_ONLY: Final = "read-only"
SANDBOX_FULL_ACCESS: Final = "danger-full-access"
_SANDBOXES: Final = (SANDBOX_READ_ONLY, SANDBOX_FULL_ACCESS)

#: The kinds of output item a scripted response can hold.
MESSAGE: Final = "message"
REASONING: Final = "reasoning"
SHELL: Final = "shell"
_OUTPUT_KINDS: Final = (MESSAGE, REASONING, SHELL)
#: What a ``shell`` entry may say about its command's result.
RESULT_HOLDS: Final = "result_holds"
RESULT_IS_ERROR: Final = "result_is_error"
#: The scenario key that lists members some line of the rollout has to carry.
LINES_MUST_HOLD: Final = "lines_must_hold"
#: The scenario key that leaves the model to the installed release.
RELEASE_DEFAULT_MODEL: Final = "release_default_model"

_USAGE_FIELDS: Final = (
    "input_tokens",
    "cached_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
)

type ConfigValue = str | int | bool

#: What a key of the ``[features]`` table may be, so one is written to the TOML file bare.
_FEATURE_KEY: Final = re.compile(r"[a-z0-9_]+")


class ScenarioError(ValueError):
    """A scenario file that cannot be run as written; the message names the file."""


@dataclass(frozen=True, slots=True)
class Usage:
    """The token counts a scripted response reports, as the rollout records them."""

    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    reasoning_output_tokens: int = 0


@dataclass(frozen=True, slots=True)
class Output:
    """One item of a scripted response: its kind and its text (or command).

    For a command, ``result_holds`` is text its output has to contain, when
    the scenario says, and ``result_is_error`` whether it has to fail.
    """

    kind: str
    text: str
    result_holds: str | None = None
    result_is_error: bool = False


@dataclass(frozen=True, slots=True)
class ModelResponse:
    """What the stand-in answers one model call with."""

    outputs: tuple[Output, ...]
    usage: Usage = field(default_factory=Usage)


@dataclass(frozen=True, slots=True)
class Turn:
    """One user prompt and the model responses the CLI gets while it works on it."""

    prompt: str
    responses: tuple[ModelResponse, ...]


@dataclass(frozen=True, slots=True)
class Scenario:
    """One scripted session: its turns, and the setup the CLI runs them under."""

    name: str
    summary: str
    turns: tuple[Turn, ...]
    sandbox: str = SANDBOX_READ_ONLY
    config: Mapping[str, ConfigValue] = field(default_factory=dict[str, ConfigValue])
    files: Mapping[str, str] = field(default_factory=dict[str, str])
    release_default_model: bool = False
    features: Mapping[str, bool] = field(default_factory=dict[str, bool])
    images: Mapping[str, bytes] = field(default_factory=dict[str, bytes])
    lines_must_hold: tuple[str, ...] = ()

    @property
    def model_calls(self) -> int:
        """How many model calls the scenario scripts, over all its turns."""
        return sum(len(turn.responses) for turn in self.turns)


def _fail(path: Path, problem: str) -> ScenarioError:
    return ScenarioError(f"{path.name}: {problem}")


def _text(path: Path, holder: Mapping[str, Any], key: str, where: str) -> str:
    value = holder.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _fail(path, f"{where} needs a non-empty string `{key}`")
    return value


def _items(path: Path, holder: Mapping[str, Any], key: str, where: str) -> list[dict[str, Any]]:
    value = holder.get(key)
    if not isinstance(value, list) or not value:
        raise _fail(path, f"{where} needs a non-empty list `{key}`")
    entries = cast("list[Any]", value)
    if not all(isinstance(entry, dict) for entry in entries):
        raise _fail(path, f"every entry of `{key}` in {where} must be an object")
    return cast("list[dict[str, Any]]", entries)


def _usage(path: Path, raw: object, where: str) -> Usage:
    if raw is None:
        return Usage()
    if not isinstance(raw, dict):
        raise _fail(path, f"`usage` in {where} must be an object")
    counts = cast("dict[str, Any]", raw)
    unknown = sorted(set(counts) - set(_USAGE_FIELDS))
    if unknown:
        raise _fail(path, f"`usage` in {where} has unknown field(s) {', '.join(unknown)}")
    for name, count in counts.items():
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise _fail(path, f"`usage.{name}` in {where} must be a whole number, 0 or more")
    return Usage(**counts)


def _output(path: Path, raw: Mapping[str, Any], where: str) -> Output:
    kinds = [kind for kind in _OUTPUT_KINDS if kind in raw]
    about_result = {RESULT_HOLDS, RESULT_IS_ERROR} & set(raw)
    if len(kinds) != 1 or len(raw) != 1 + len(about_result):
        raise _fail(
            path, f"an output entry in {where} holds exactly one of {', '.join(_OUTPUT_KINDS)}"
        )
    if about_result and kinds[0] != SHELL:
        raise _fail(
            path,
            f"only a `{SHELL}` entry has a result to describe ({where} sets {RESULT_HOLDS} "
            f"or {RESULT_IS_ERROR} on a `{kinds[0]}`)",
        )
    holds = raw.get(RESULT_HOLDS)
    is_error = raw.get(RESULT_IS_ERROR, False)
    if not isinstance(holds, str | None) or not isinstance(is_error, bool):
        raise _fail(
            path,
            f"`{RESULT_HOLDS}` in {where} must be a string and `{RESULT_IS_ERROR}` true or false",
        )
    return Output(kinds[0], _text(path, raw, kinds[0], where), holds, is_error)


def _response(path: Path, raw: Mapping[str, Any], where: str) -> ModelResponse:
    outputs = tuple(_output(path, entry, where) for entry in _items(path, raw, "output", where))
    return ModelResponse(outputs, _usage(path, raw.get("usage"), where))


def _turn(path: Path, raw: Mapping[str, Any], number: int) -> Turn:
    where = f"turn {number}"
    responses = tuple(
        _response(path, entry, f"{where}, response {index}")
        for index, entry in enumerate(_items(path, raw, "responses", where), start=1)
    )
    if any(output.kind == SHELL for output in responses[-1].outputs):
        raise _fail(
            path,
            f"the last response of {where} ends in a shell call; the CLI asks the model again "
            "after a command, so script the response that reads its output",
        )
    return Turn(_text(path, raw, "prompt", where), responses)


def _config(path: Path, raw: object) -> dict[str, ConfigValue]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise _fail(path, "`config` must be an object")
    values = cast("dict[str, Any]", raw)
    for key, value in values.items():
        if not isinstance(value, str | int | bool):
            raise _fail(path, f"`config.{key}` must be a string, a whole number or a boolean")
    return cast("dict[str, ConfigValue]", values)


def _files(path: Path, raw: object) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise _fail(path, "`files` must be an object of relative path to text")
    files = cast("dict[str, Any]", raw)
    for name, text in files.items():
        relative = PurePosixPath(name)
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            raise _fail(path, f"`files` names `{name}`, which is not a path inside the project")
        if not isinstance(text, str):
            raise _fail(path, f"`files.{name}` must be text")
    return cast("dict[str, str]", files)


def _features(path: Path, raw: object) -> dict[str, bool]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise _fail(path, "`features` must be an object of feature key to true or false")
    features = cast("dict[str, Any]", raw)
    for key, value in features.items():
        if not _FEATURE_KEY.fullmatch(key) or not isinstance(value, bool):
            raise _fail(
                path, f"`features.{key}` must be a feature key (a-z, 0-9, _) set to true or false"
            )
    return cast("dict[str, bool]", features)


def _images(path: Path, raw: object) -> dict[str, bytes]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise _fail(path, "`images` must be an object of relative path to base64")
    images: dict[str, bytes] = {}
    for name, encoded in cast("dict[str, Any]", raw).items():
        relative = PurePosixPath(name)
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            raise _fail(path, f"`images` names `{name}`, which is not a path inside the project")
        if name.startswith("-"):
            raise _fail(path, f"`images` names `{name}`, which the CLI would read as a flag")
        if not isinstance(encoded, str) or not encoded:
            raise _fail(path, f"`images.{name}` must be the file's bytes in base64")
        try:
            images[name] = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise _fail(path, f"`images.{name}` is not base64 ({exc})") from exc
    return images


def _lines_must_hold(path: Path, raw: object) -> tuple[str, ...]:
    if raw is None:
        return ()
    names = cast("list[Any]", raw) if isinstance(raw, list) else [None]
    if not all(isinstance(name, str) and name for name in names):
        raise _fail(path, f"`{LINES_MUST_HOLD}` must be a list of member names")
    return tuple(cast("list[str]", names))


def load_scenario(path: Path) -> Scenario:
    """The scenario in one file, or a :class:`ScenarioError` saying what is wrong with it."""
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise _fail(path, f"could not be read as JSON ({exc})") from exc
    if not isinstance(raw, dict):
        raise _fail(path, "the file must hold one JSON object")
    document = cast("dict[str, Any]", raw)
    sandbox = document.get("sandbox", SANDBOX_READ_ONLY)
    if sandbox not in _SANDBOXES:
        raise _fail(path, f"`sandbox` must be one of {', '.join(_SANDBOXES)}")
    turns = tuple(
        _turn(path, entry, number)
        for number, entry in enumerate(_items(path, document, "turns", "the scenario"), start=1)
    )
    runs_a_command = any(
        output.kind == SHELL
        for turn in turns
        for response in turn.responses
        for output in response.outputs
    )
    if runs_a_command and sandbox != SANDBOX_FULL_ACCESS:
        raise _fail(
            path,
            f"a scenario that runs a command sets `sandbox` to `{SANDBOX_FULL_ACCESS}`, so the "
            "result does not depend on which sandbox the host can set up",
        )
    release_default_model = document.get(RELEASE_DEFAULT_MODEL, False)
    if not isinstance(release_default_model, bool):
        raise _fail(path, f"`{RELEASE_DEFAULT_MODEL}` must be true or false")
    config = _config(path, document.get("config"))
    if release_default_model and "model" in config:
        raise _fail(
            path,
            f"`{RELEASE_DEFAULT_MODEL}` leaves the model to the release, and `config.model` "
            "names one: set one or the other",
        )
    return Scenario(
        name=path.stem,
        summary=_text(path, document, "summary", "the scenario"),
        turns=turns,
        sandbox=sandbox,
        config=config,
        files=_files(path, document.get("files")),
        release_default_model=release_default_model,
        features=_features(path, document.get("features")),
        images=_images(path, document.get("images")),
        lines_must_hold=_lines_must_hold(path, document.get(LINES_MUST_HOLD)),
    )


def load_scenarios(directory: Path = SCENARIO_DIR) -> tuple[Scenario, ...]:
    """Every scenario under ``directory``, in file name order."""
    paths = sorted(directory.glob("*.json"))
    if not paths:
        message = f"no scenario file (*.json) under {directory}"
        raise ScenarioError(message)
    return tuple(load_scenario(path) for path in paths)


def scripted_session(scenario: Scenario, rollout: Path, *, model: str, file: str) -> Scripted:
    """What the rollout the CLI wrote for ``scenario`` has to hold, read off its script.

    Each model response becomes one agent step, so the token counts are the
    sums of the scripted ``usage`` over the scenario's responses. A command
    is named the way the installed release names its shell tool, which the
    script does not say; the command text is what is asked for. ``model`` is
    the model the scenario ran as: the recorder's own, or for a scenario that
    left the model to the release, the one its model calls asked for.
    """
    responses = [response for turn in scenario.turns for response in turn.responses]
    outputs = [output for response in responses for output in response.outputs]
    return Scripted(
        scenario=scenario.name,
        file=file,
        session=rollout,
        model=model,
        agent_texts=tuple(output.text for output in outputs if output.kind == MESSAGE),
        other_texts=tuple(turn.prompt for turn in scenario.turns),
        reasoning=tuple(output.text for output in outputs if output.kind == REASONING),
        calls=tuple(
            ScriptedCall(
                argument_text=output.text,
                result_holds=output.result_holds,
                result_is_error=output.result_is_error,
            )
            for output in outputs
            if output.kind == SHELL
        ),
        prompt_tokens=sum(response.usage.input_tokens for response in responses),
        completion_tokens=sum(response.usage.output_tokens for response in responses),
        cached_tokens=sum(response.usage.cached_input_tokens for response in responses),
    )


__all__ = [
    "LINES_MUST_HOLD",
    "MESSAGE",
    "REASONING",
    "RESULT_HOLDS",
    "RESULT_IS_ERROR",
    "SANDBOX_FULL_ACCESS",
    "SANDBOX_READ_ONLY",
    "SCENARIO_DIR",
    "SHELL",
    "ConfigValue",
    "ModelResponse",
    "Output",
    "Scenario",
    "ScenarioError",
    "Turn",
    "Usage",
    "load_scenario",
    "load_scenarios",
    "scripted_session",
]

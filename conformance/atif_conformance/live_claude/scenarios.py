# SPDX-License-Identifier: Apache-2.0

"""The scripted scenarios of the live Claude Code source, read from JSON files.

A scenario file under ``conformance/scenarios/claude-code/`` is data, so a
maintainer adds a case or follows a renamed tool without touching code::

    {
        "name": "tool-call",
        "summary": "what the scenario makes the CLI write",
        "allowed_tools": ["Read"],
        "files": {"notes.txt": "the text of the file"},
        "prompts": ["conformance scenario tool-call: read notes.txt ..."],
        "scripts": [
            {
                "marker": "conformance scenario tool-call",
                "turns": [
                    {
                        "content": [
                            {
                                "type": "tool_use",
                                "name": "Read",
                                "input": {"file_path": "{project}/notes.txt"},
                            }
                        ]
                    },
                    {"content": [{"type": "text", "text": "..."}]},
                ],
            }
        ],
    }

``prompts`` are given to the CLI in order, the first in a new session and
each later one resuming it. ``files`` are written into the project directory
before the first prompt. ``allowed_tools`` are the tools the CLI may run
without asking.

Two optional keys are for a scenario that exists to make a release write one
name. ``"agent"`` starts the CLI as a named agent (``--agent``), which a
scenario defines itself with a file under ``.claude/agents/`` in ``files``.
``"session_must_hold"`` lists what the session file has to hold once the
prompts have run, as ``{"record_types": [...], "attachment_types": [...]}``:
a release that stops writing one of them fails the recording, so the
scenario never reads as having covered a name it no longer produces.

``"release_default_model": true`` runs the scenario with no ``--model``, so
the CLI asks for the model that release picks by itself and the session
names it. The recorder reads the name off the scenario's model calls, the
``values`` row asks each agent step for it, and the ``price`` row says
whether the price table holds it.

A SCRIPT is the model's side of one conversation. The CLI opens one
conversation for the session and another for each sub-agent, and every
request carries its whole conversation, so the stand-in needs no memory: the
script is the one whose ``marker`` appears in the conversation's first user
message, and the turn is the number of assistant messages the request
already holds. A turn's ``content`` is a list of Messages API content blocks
(``text``, ``thinking``, ``tool_use``). ``{project}`` in any string of a
scenario stands for the project directory of the recording.

A ``thinking`` block is answered the way the API answers: when the request
asks for thinking not to be displayed, which is what the CLI asks for when it
runs a prompt non-interactively, the block goes out with its signature and no
text. ``"shown": true`` on a scripted block sends its text regardless, so a
recording also holds the block an interactive session is given.

WHAT THE SESSION MUST HOLD. The session the CLI writes holds what the script
said, and the ``values`` row of the report asks the converted trajectory for
each scripted value back (:func:`scripted_session`). Two things a script
cannot say are written beside it and never sent to the CLI:

* a ``tool_use`` block may carry ``"result_holds"``, text the tool's result
  has to contain, and ``"result_is_error": true`` when the tool has to fail.
  Without the second the result must not be marked as an error.
* a turn may carry ``"kept_as_summary"``: the CLI does not store this answer
  as an assistant record, it keeps this text in the summary a compaction
  writes.

Scenarios run in file name order, which is why the files carry a number.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, cast

from atif_conformance.model import Scripted, ScriptedCall

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

#: The scenario directory, relative to the repository root.
SCENARIO_DIRECTORY: Final = "conformance/scenarios/claude-code"

#: What a scenario's strings write in place of the recording's project directory.
PROJECT_PLACEHOLDER: Final = "{project}"

#: The content block types a scripted turn may hold.
BLOCK_TYPES: Final = frozenset({"text", "thinking", "tool_use"})

#: Keys of a scripted ``tool_use`` block that say what its result must show. They are kept
#: off the block the stand-in sends.
RESULT_HOLDS: Final = "result_holds"
RESULT_IS_ERROR: Final = "result_is_error"

#: The key of a scenario that runs as the model the installed release defaults to.
RELEASE_DEFAULT_MODEL: Final = "release_default_model"

#: The lists a scenario's ``session_must_hold`` may carry.
MUST_HOLD_KINDS: Final = ("record_types", "attachment_types")


class ScenarioError(ValueError):
    """A scenario file that cannot be used: the message starts with the file and says what is wrong.

    ``file`` is the scenario file (or the scenario directory) relative to the
    repository root, which is where the fix goes.
    """

    def __init__(self, file: str, problem: str) -> None:
        super().__init__(f"{file}: {problem}")
        self.file = file


class _DocumentError(ValueError):
    """What is wrong inside a scenario document, before the file is named."""


@dataclass(frozen=True, slots=True)
class ExpectedResult:
    """What the result of one scripted tool call has to show."""

    holds: str | None = None
    is_error: bool = False


@dataclass(frozen=True, slots=True)
class Turn:
    """One scripted answer of the model: its content blocks, in order.

    ``results`` runs parallel to the ``tool_use`` blocks of ``content``.
    ``kept_as_summary`` is set for an answer the CLI keeps as a compaction's
    summary instead of an assistant record, and is the text it keeps.
    """

    content: tuple[dict[str, Any], ...]
    results: tuple[ExpectedResult, ...] = ()
    kept_as_summary: str | None = None

    @property
    def calls_a_tool(self) -> bool:
        """Whether the answer asks the CLI to run a tool, so the conversation goes on."""
        return any(block["type"] == "tool_use" for block in self.content)


@dataclass(frozen=True, slots=True)
class Script:
    """The model's side of one conversation, found by a marker in its first user message."""

    marker: str
    turns: tuple[Turn, ...]


@dataclass(frozen=True, slots=True)
class Scenario:
    """One scripted scenario: what to ask the CLI and what the model answers.

    ``file`` is the scenario's file relative to the repository root, which is
    where a failed recording sends the maintainer.
    """

    name: str
    summary: str
    prompts: tuple[str, ...]
    allowed_tools: tuple[str, ...]
    files: tuple[tuple[str, str], ...]
    scripts: tuple[Script, ...]
    file: str
    #: The named agent the CLI is started as (``--agent``), or None for the default.
    agent: str | None = None
    #: Record types the session file has to hold after the prompts ran.
    must_hold_record_types: tuple[str, ...] = ()
    #: Attachment types the session file has to hold after the prompts ran.
    must_hold_attachment_types: tuple[str, ...] = ()
    #: Whether the CLI is given no ``--model``, so the release picks the model.
    release_default_model: bool = False

    def in_project(self, project: Path) -> Scenario:
        """The scenario with every ``{project}`` replaced by ``project``."""

        def resolved(value: Any) -> Any:
            if isinstance(value, str):
                return value.replace(PROJECT_PLACEHOLDER, str(project))
            if isinstance(value, dict):
                mapping = cast("dict[str, Any]", value)
                return {key: resolved(item) for key, item in mapping.items()}
            if isinstance(value, list):
                return [resolved(item) for item in cast("list[Any]", value)]
            return value

        return Scenario(
            name=self.name,
            summary=self.summary,
            prompts=tuple(resolved(prompt) for prompt in self.prompts),
            allowed_tools=self.allowed_tools,
            files=tuple((name, resolved(text)) for name, text in self.files),
            scripts=tuple(
                Script(
                    marker=resolved(script.marker),
                    turns=tuple(
                        Turn(
                            tuple(resolved(block) for block in turn.content),
                            tuple(
                                ExpectedResult(resolved(result.holds), result.is_error)
                                for result in turn.results
                            ),
                            resolved(turn.kept_as_summary),
                        )
                        for turn in script.turns
                    ),
                )
                for script in self.scripts
            ),
            file=self.file,
            agent=self.agent,
            must_hold_record_types=self.must_hold_record_types,
            must_hold_attachment_types=self.must_hold_attachment_types,
            release_default_model=self.release_default_model,
        )


_KIND_NAMES: Final[dict[type, str]] = {str: "string", list: "array", dict: "object"}


def _field(document: dict[str, Any], key: str, kind: type) -> Any:
    value = document.get(key)
    if not isinstance(value, kind):
        message = f"`{key}` must be a JSON {_KIND_NAMES[kind]}"
        raise _DocumentError(message)
    return value


def _strings(document: dict[str, Any], key: str) -> tuple[str, ...]:
    values = cast("list[Any]", _field(document, key, list))
    if not all(isinstance(value, str) for value in values):
        message = f"every entry of `{key}` must be a string"
        raise _DocumentError(message)
    return tuple(cast("list[str]", values))


def _turn(raw: Any) -> Turn:
    if not isinstance(raw, dict):
        message = "a turn must be a JSON object"
        raise _DocumentError(message)
    blocks = cast("list[Any]", _field(cast("dict[str, Any]", raw), "content", list))
    if not blocks:
        message = "a turn needs at least one content block"
        raise _DocumentError(message)
    content: list[dict[str, Any]] = []
    results: list[ExpectedResult] = []
    for raw_block in blocks:
        block = dict(cast("dict[str, Any]", raw_block)) if isinstance(raw_block, dict) else {}
        kind = block.get("type")
        if kind not in BLOCK_TYPES:
            message = f"a content block's `type` must be one of {sorted(BLOCK_TYPES)}"
            raise _DocumentError(message)
        if kind == "tool_use":
            _field(block, "name", str)
            _field(block, "input", dict)
            holds = block.pop(RESULT_HOLDS, None)
            is_error = block.pop(RESULT_IS_ERROR, False)
            if not isinstance(holds, str | None) or not isinstance(is_error, bool):
                message = (
                    f"a tool_use block's `{RESULT_HOLDS}` must be a string and its "
                    f"`{RESULT_IS_ERROR}` true or false"
                )
                raise _DocumentError(message)
            results.append(ExpectedResult(holds, is_error))
        elif kind == "thinking":
            _field(block, "thinking", str)
            _field(block, "signature", str)
            if not isinstance(block.get("shown", False), bool):
                message = "a thinking block's `shown` must be true or false"
                raise _DocumentError(message)
        else:
            _field(block, "text", str)
        content.append(block)
    summary = cast("dict[str, Any]", raw).get("kept_as_summary")
    if not isinstance(summary, str | None) or summary == "":
        message = "a turn's `kept_as_summary` must be a non-empty string"
        raise _DocumentError(message)
    return Turn(tuple(content), tuple(results), summary)


def _script(raw: Any) -> Script:
    if not isinstance(raw, dict):
        message = "a script must be a JSON object"
        raise _DocumentError(message)
    document = cast("dict[str, Any]", raw)
    marker = cast("str", _field(document, "marker", str))
    if not marker:
        message = "`marker` must not be empty"
        raise _DocumentError(message)
    turns = cast("list[Any]", _field(document, "turns", list))
    if not turns:
        message = f"script `{marker}` needs at least one turn"
        raise _DocumentError(message)
    try:
        return Script(marker, tuple(_turn(turn) for turn in turns))
    except _DocumentError as exc:
        message = f"script `{marker}`: {exc}"
        raise _DocumentError(message) from exc


def _agent(document: dict[str, Any]) -> str | None:
    agent = document.get("agent")
    if agent is None:
        return None
    if not isinstance(agent, str) or not agent or agent.startswith("-"):
        # It becomes an argument of the CLI, so it may not read as an option.
        message = "`agent` must be the name of an agent, as a string"
        raise _DocumentError(message)
    return agent


def _must_hold(document: dict[str, Any]) -> dict[str, tuple[str, ...]]:
    raw = document.get("session_must_hold", {})
    if not isinstance(raw, dict):
        message = "`session_must_hold` must be an object"
        raise _DocumentError(message)
    lists = cast("dict[str, Any]", raw)
    unknown = sorted(set(lists) - set(MUST_HOLD_KINDS))
    if unknown:
        message = (
            f"`session_must_hold` holds {', '.join(unknown)}; "
            f"it may hold {' and '.join(MUST_HOLD_KINDS)}"
        )
        raise _DocumentError(message)
    held: dict[str, tuple[str, ...]] = {}
    for kind in MUST_HOLD_KINDS:
        names = lists.get(kind, [])
        if not isinstance(names, list) or not all(
            isinstance(name, str) and name for name in cast("list[Any]", names)
        ):
            message = f"`session_must_hold.{kind}` must be an array of names"
            raise _DocumentError(message)
        held[kind] = tuple(cast("list[str]", names))
    return held


def _scenario(document: dict[str, Any], file: str) -> Scenario:
    name = cast("str", _field(document, "name", str))
    prompts = _strings(document, "prompts")
    scripts = tuple(
        _script(script) for script in cast("list[Any]", _field(document, "scripts", list))
    )
    if not prompts or not scripts:
        message = "a scenario needs at least one prompt and one script"
        raise _DocumentError(message)
    if scripts[0].marker not in prompts[0]:
        # The session's conversation starts with the first prompt, so the first script could
        # never be found otherwise, and the CLI would be answered as if it had asked nothing.
        message = "the first prompt must contain the first script's marker"
        raise _DocumentError(message)
    files = cast("dict[str, Any]", _field(document, "files", dict))
    if not all(isinstance(content, str) for content in files.values()):
        message = "every entry of `files` must map a file name to its text"
        raise _DocumentError(message)
    must_hold = _must_hold(document)
    release_default_model = document.get(RELEASE_DEFAULT_MODEL, False)
    if not isinstance(release_default_model, bool):
        message = f"`{RELEASE_DEFAULT_MODEL}` must be true or false"
        raise _DocumentError(message)
    return Scenario(
        name=name,
        summary=cast("str", _field(document, "summary", str)),
        prompts=prompts,
        allowed_tools=_strings(document, "allowed_tools"),
        files=tuple(sorted(cast("dict[str, str]", files).items())),
        scripts=scripts,
        file=file,
        agent=_agent(document),
        must_hold_record_types=must_hold["record_types"],
        must_hold_attachment_types=must_hold["attachment_types"],
        release_default_model=release_default_model,
    )


def parse_scenario(text: str, file: str) -> Scenario:
    """The scenario a file's ``text`` describes; ``file`` is how the scenario and errors name it."""
    try:
        raw = json.loads(text)
    except ValueError as exc:
        raise ScenarioError(file, f"not JSON ({exc})") from exc
    if not isinstance(raw, dict):
        raise ScenarioError(file, "a scenario must be a JSON object")
    try:
        return _scenario(cast("dict[str, Any]", raw), file)
    except _DocumentError as exc:
        raise ScenarioError(file, str(exc)) from exc


def load_scenarios(repo_root: Path, directory: str = SCENARIO_DIRECTORY) -> tuple[Scenario, ...]:
    """Every scenario under ``directory``, in file name order.

    Raises :class:`ScenarioError` for a file that cannot be read or used, for
    two scenarios with one name, and for a directory with no scenario: a
    recording with nothing to run would otherwise look like a CLI that wrote
    nothing.
    """
    paths = sorted((repo_root / directory).glob("*.json"))
    if not paths:
        raise ScenarioError(directory, "no scenario file")
    scenarios: list[Scenario] = []
    for path in paths:
        file = f"{directory}/{path.name}"
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ScenarioError(file, str(exc)) from exc
        scenarios.append(parse_scenario(text, file))
    names = [scenario.name for scenario in scenarios]
    repeated = sorted({name for name in names if names.count(name) > 1})
    if repeated:
        raise ScenarioError(directory, f"more than one scenario is named {', '.join(repeated)}")
    return tuple(scenarios)


def scripted_session(
    scenario: Scenario, session: Path, *, model: str, usage: Mapping[str, int]
) -> Scripted:
    """What the session the CLI wrote for ``scenario`` has to hold, read off its scripts.

    ``scenario`` is the one the recording ran, with its project directory
    filled in. ``usage`` is the usage block the stand-in reports with every
    answer, in the Messages API's names. Each answer the CLI stores as an
    assistant record becomes one agent step, whose prompt tokens are the
    uncached, cache-read and cache-creation input together, which is how
    ATIF counts them.
    """
    turns = [turn for script in scenario.scripts for turn in script.turns]
    stored = [turn for turn in turns if turn.kept_as_summary is None]
    calls: list[ScriptedCall] = []
    for turn in stored:
        uses = [block for block in turn.content if block["type"] == "tool_use"]
        calls.extend(
            ScriptedCall(
                name=block["name"],
                arguments=block["input"],
                result_holds=result.holds,
                result_is_error=result.is_error,
            )
            for block, result in zip(uses, turn.results, strict=True)
        )
    cached = usage.get("cache_read_input_tokens", 0)
    prompt = usage.get("input_tokens", 0) + cached + usage.get("cache_creation_input_tokens", 0)
    return Scripted(
        scenario=scenario.name,
        file=scenario.file,
        session=session,
        model=model,
        agent_texts=tuple(
            block["text"] for turn in stored for block in turn.content if block["type"] == "text"
        ),
        other_texts=(
            # A prompt that starts with a slash is a command, which the session keeps in
            # markup of its own; its name is still in there.
            *scenario.prompts,
            *(turn.kept_as_summary for turn in turns if turn.kept_as_summary is not None),
        ),
        reasoning=tuple(
            block["thinking"]
            for turn in stored
            for block in turn.content
            if block["type"] == "thinking" and block.get("shown") is True
        ),
        calls=tuple(calls),
        prompt_tokens=prompt * len(stored),
        completion_tokens=usage.get("output_tokens", 0) * len(stored),
        cached_tokens=cached * len(stored),
    )


__all__ = [
    "BLOCK_TYPES",
    "MUST_HOLD_KINDS",
    "PROJECT_PLACEHOLDER",
    "RELEASE_DEFAULT_MODEL",
    "RESULT_HOLDS",
    "RESULT_IS_ERROR",
    "SCENARIO_DIRECTORY",
    "ExpectedResult",
    "Scenario",
    "ScenarioError",
    "Script",
    "Turn",
    "load_scenarios",
    "parse_scenario",
    "scripted_session",
]

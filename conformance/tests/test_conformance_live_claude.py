# SPDX-License-Identifier: Apache-2.0

"""The live Claude Code source: what it records, what it keeps from the CLI, and when it says not-run.

No test runs the real CLI or reaches a model. Each writes a fake ``claude``
executable (:mod:`conformance_live_claude_fake`) that speaks the Messages API
to the stand-in the source starts, so the source, the stand-in and the
committed scenarios are exercised together, and each way a recording can fail
is planted in the fake.
"""

from __future__ import annotations

import dataclasses
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pytest
from conformance_helpers import REPO_ROOT, make_options
from conformance_live_claude_fake import (
    DEFAULT_MODEL,
    UNPRICED_DEFAULT_MODEL,
    write_fake_claude,
)

from atif_conformance.allowlist import SIDE_FILES_SECTION, load_known_shapes
from atif_conformance.cli import main
from atif_conformance.live_claude.recorder import (
    CREDENTIAL_VARIABLES,
    MODEL,
    PLACEHOLDER_API_KEY,
    USAGE,
    RecordingError,
    Tree,
    check_session_holds,
    model_ran_as,
    names_written,
    prompt_command,
    record,
)
from atif_conformance.live_claude.scenarios import SCENARIO_DIRECTORY, load_scenarios
from atif_conformance.live_claude.standin import Exchange, Kind
from atif_conformance.model import NotRun, Options, Point, SessionSet, Status
from atif_conformance.report import EXIT_NOT_RUN, EXIT_PASS
from atif_conformance.runner import run
from atif_conformance.sources import live_claude
from atif_converter.domain.agents import AgentSource

#: The version the fake reports unless a test says otherwise: the one the allowlist is verified
#: through, so the sessions it writes from the fixture's records conform.
_VERIFIED = load_known_shapes().for_agent(AgentSource.CLAUDE_CODE).verified_through

_SCENARIOS = load_scenarios(REPO_ROOT)


def _options(tmp_path: Path, mode: str = "ok", **overrides: Any) -> Options:
    version = overrides.pop("fake_version", _VERIFIED)
    fake = write_fake_claude(tmp_path / "bin", mode=mode, version=version)
    values: dict[str, Any] = {
        "agents": (AgentSource.CLAUDE_CODE,),
        "sources": ("live",),
        "legs": ("shapes", "convert"),
        "claude_bin": str(fake),
    }
    values.update(overrides)
    return make_options(tmp_path / "work", **values)


def _set(outcome: SessionSet | NotRun | None) -> SessionSet:
    assert isinstance(outcome, SessionSet), outcome
    return outcome


def _not_run(outcome: SessionSet | NotRun | None) -> NotRun:
    assert isinstance(outcome, NotRun), outcome
    return outcome


def _tree(options: Options) -> Tree:
    return Tree(options.workdir / "live" / "claude-code")


def _environment(options: Options) -> dict[str, str]:
    text = (_tree(options).config / "fake-environment.json").read_text("utf-8")
    return cast("dict[str, str]", json.loads(text))


def _log(options: Options) -> list[dict[str, Any]]:
    """The stand-in's request log of the recording made with ``options``."""
    lines = _tree(options).request_log.read_text("utf-8").splitlines()
    return [json.loads(line) for line in lines]


def _developer_settings(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    """A developer's home, credentials and proxy, so a test can tell whether any reached the CLI."""
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.invalid:3128")
    monkeypatch.setenv("https_proxy", "http://proxy.example.invalid:3128")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "a-developer-token")
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a-developer-key")


@pytest.fixture(autouse=True)
def _a_developers_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _developer_settings(monkeypatch, tmp_path / "developer-home")


@dataclass(frozen=True)
class _Recorded:
    """One healthy recording, shared by the tests that only read what it left behind."""

    options: Options
    found: SessionSet
    developer_home: Path


@pytest.fixture(scope="module")
def recorded(tmp_path_factory: pytest.TempPathFactory) -> _Recorded:
    base = tmp_path_factory.mktemp("recorded")
    with pytest.MonkeyPatch.context() as monkeypatch:
        _developer_settings(monkeypatch, base / "developer-home")
        options = _options(base)
        found = _set(live_claude.SOURCE.collect(options))
    return _Recorded(options, found, base / "developer-home")


class TestRecording:
    def test_every_scenario_becomes_a_session_at_the_binarys_version(
        self, recorded: _Recorded
    ) -> None:
        options, found = recorded.options, recorded.found
        assert (found.agent, found.source) == (AgentSource.CLAUDE_CODE, "live")
        assert found.version == _VERIFIED
        assert found.root == _tree(options).projects
        assert len(found.sessions) == len(_SCENARIOS)
        side = [file.path.name for file in found.files if file.path not in found.sessions]
        assert side == ["agent-a1.jsonl"], "the sub-agent scenario wrote a side transcript"
        names = ", ".join(scenario.name for scenario in _SCENARIOS)
        assert f"written by Claude Code {_VERIFIED} run through" in found.description
        assert f"{len(_SCENARIOS)} scenario(s) ({names})" in found.description
        assert "refused" not in found.description
        assert not live_claude.SOURCE.offline, "a pull request never drives a CLI"

    def test_the_cli_asked_the_stand_in_for_every_scripted_turn(self, recorded: _Recorded) -> None:
        found, log = recorded.found, _log(recorded.options)
        turns = sum(len(script.turns) for scenario in _SCENARIOS for script in scenario.scripts)
        assert [entry["answered"] for entry in log] == ["scripted"] * turns
        assert {entry["target"] for entry in log} == {"/v1/messages"}
        # Every scenario names the recorder's model but the one that leaves it to the CLI.
        assert {entry["model"] for entry in log} == {MODEL, DEFAULT_MODEL}
        assert [entry["scenario"] for entry in log if entry["model"] == DEFAULT_MODEL] == [
            "default-model"
        ]
        assert all(entry["stream"] for entry in log)
        assert f"received {turns} request(s) and answered {turns} with a scripted turn" in (
            found.description
        )
        # The log holds the shape of a request and none of its text.
        assert all(
            set(entry["request"]) == {"keys", "max_tokens", "thinking", "tools", "roles"}
            for entry in log
        )
        assert "conformance scenario" not in json.dumps([entry["request"] for entry in log])

    def test_the_sessions_hold_what_the_scenarios_scripted(self, recorded: _Recorded) -> None:
        found = recorded.found
        blocks: list[dict[str, Any]] = []
        write_kinds: list[str] = []
        started: list[tuple[str, str]] = []
        for file in found.files:
            for line in file.path.read_text("utf-8").splitlines():
                record = json.loads(line)
                if "toolResultWriteKind" in record:
                    write_kinds.append(record["toolResultWriteKind"])
                if record["type"] == "call-started":
                    started.append((record["name"], record["toolUseId"]))
                    continue
                if "message" not in record:
                    # What the named-agent and the keyword scenarios add to a session.
                    assert record["type"] in {"agent-setting", "attachment"}
                    continue
                content = record["message"]["content"]
                blocks.extend(block for block in content if isinstance(block, dict))
        kinds = {block["type"] for block in blocks}
        assert kinds == {"text", "thinking", "tool_use", "tool_result"}
        # The write-file scenario's one Write call makes a file, and its result record says so.
        assert write_kinds == ["create"]
        # That call is the one the CLI leaves a ``call-started`` record for.
        written = [
            block for block in blocks if block["type"] == "tool_use" and block["name"] == "Write"
        ]
        assert started == [("Write", block["id"]) for block in written]
        assert len(started) == 1
        assert {block["name"] for block in blocks if block["type"] == "tool_use"} == {
            "Read",
            "Write",
            "Bash",
            "Agent",
        }
        results = [block for block in blocks if block["type"] == "tool_result"]
        assert {block["is_error"] for block in results} == {True, False}
        thinking = [block for block in blocks if block["type"] == "thinking"]
        # The fake asks for thinking not to be displayed, as the CLI does: the text is withheld
        # as the API withholds it, except from the block the scenario marks as shown.
        # Two are withheld: the thinking scenario's second block and the keyword scenario's.
        assert sorted(bool(block["thinking"]) for block in thinking) == [False, False, True]
        assert all(block["signature"] for block in thinking)
        project = _tree(recorded.options).project
        read = {
            block["input"]["file_path"]
            for block in blocks
            if block["type"] == "tool_use" and block["name"] == "Read"
        }
        assert read == {str(project / "notes.txt"), str(project / "missing.txt")}

    def test_a_second_recording_starts_from_an_empty_tree(self, tmp_path: Path) -> None:
        options = _options(tmp_path)
        first = _set(live_claude.SOURCE.collect(options))
        second = _set(live_claude.SOURCE.collect(options))
        assert len(second.sessions) == len(first.sessions) == len(_SCENARIOS)
        assert set(second.sessions).isdisjoint(first.sessions)

    def test_the_legs_run_over_the_recording(self, tmp_path: Path) -> None:
        report = run(_options(tmp_path))
        rows = {result.check: result for result in report.results}
        assert set(rows) == {
            "read-sessions",
            "record-types",
            "subtypes",
            "content-blocks",
            "keys",
            "side-files",
            "cli-version",
            "convert",
            "validate",
            "price",
            "values",
        }
        assert {result.source for result in report.results} == {"live"}
        assert {result.point for result in report.results} == {Point.CLAUDE_CODE}
        assert {result.version for result in report.results} == {_VERIFIED}
        assert [result.check for result in report.results if result.status is not Status.PASS] == []
        # The scenarios make the CLI write a file of every form the section lists: a sub-agent's
        # transcript and sidecar, a compaction's model-call record, a saved tool result.
        listed = load_known_shapes().for_agent(AgentSource.CLAUDE_CODE).names[SIDE_FILES_SECTION]
        (evidence,) = rows["side-files"].evidence
        assert evidence == (
            "the form of each of the 4 side file(s) is listed: "
            + ", ".join(f"`{form}`" for form in sorted(listed))
        )

    def test_the_set_says_what_each_session_must_hold(self, tmp_path: Path) -> None:
        options = _options(tmp_path)
        recorded = _set(live_claude.SOURCE.collect(options))
        project = _tree(options).project
        by_name = {entry.scenario: entry for entry in recorded.scripted}
        assert list(by_name) == [scenario.name for scenario in _SCENARIOS]
        assert {entry.session for entry in recorded.scripted} == set(recorded.sessions)
        assert by_name["default-model"].model == DEFAULT_MODEL
        assert {entry.model for name, entry in by_name.items() if name != "default-model"} == {
            MODEL
        }
        thinking = by_name["thinking"]
        # Only the block the API sends in clear is asked for; the other is a signature.
        assert thinking.reasoning == (
            "The first word is in the file, so the file has to be read first.",
        )
        (call,) = thinking.calls
        assert (call.name, call.arguments) == ("Read", {"file_path": f"{project}/notes.txt"})
        assert (call.result_holds, call.result_is_error) == ("first line", False)
        assert [call.result_is_error for call in by_name["failing-tool"].calls] == [True, True]
        # Two answers become agent steps, each with the stand-in's usage: prompt tokens count
        # the cached input, as ATIF does.
        assert thinking.agent_texts == ("The first word is first.",)
        per_answer = USAGE["input_tokens"] + USAGE["cache_read_input_tokens"]
        assert thinking.prompt_tokens == 2 * per_answer
        assert thinking.completion_tokens == 2 * USAGE["output_tokens"]
        assert thinking.cached_tokens == 2 * USAGE["cache_read_input_tokens"]
        # The summary a compaction asks for is kept as a summary, not as an answer.
        compaction = by_name["compaction"]
        assert compaction.agent_texts == (
            "This is the answer before the compaction.",
            "This is the answer after the compaction.",
        )
        assert compaction.other_texts[-1].startswith("conformance compacted summary")
        assert compaction.prompt_tokens == 2 * per_answer
        # The sub-agent's answers are steps of the same session.
        assert len(by_name["subagent"].agent_texts) == 2
        assert by_name["subagent"].prompt_tokens == 4 * per_answer

    def test_a_cli_that_renames_the_model_member_is_drift_at_the_keys_the_price_and_the_values(
        self, tmp_path: Path
    ) -> None:
        report = run(_options(tmp_path, mode="renames-model"))
        drift = {result.check: result for result in report.results if result.status is Status.DRIFT}
        assert set(drift) == {"keys", "price", "values"}, report.to_markdown()
        assert any("`model_id` on assistant.message" in line for line in drift["keys"].evidence)
        assert "claude_code.nested_keys.assistant.message" in {
            fix.where for fix in drift["keys"].fix_here
        }
        assert any("name no model" in line for line in drift["price"].evidence)
        values = "\n".join(drift["values"].evidence)
        assert "no agent step names a model" in values
        assert f"do not name the scripted model `{MODEL}`" in values
        assert drift["values"].fix_here[0].file.endswith("domain/v2/claude_code.py")

    def test_a_release_whose_default_model_has_no_price_is_drift_at_the_price(
        self, tmp_path: Path
    ) -> None:
        report = run(_options(tmp_path, mode="unpriced-default"))
        drift = {result.check: result for result in report.results if result.status is Status.DRIFT}
        assert set(drift) == {"price"}, report.to_markdown()
        (line,) = drift["price"].evidence
        assert line.startswith(f"`{UNPRICED_DEFAULT_MODEL}` has no price, first in ")
        assert drift["price"].fix_here[0].file.endswith("model_prices.json")
        # The session still carries what its scenario scripted, the asked-for model included.
        values = next(result for result in report.results if result.check == "values")
        assert values.status is Status.PASS

    def test_a_default_model_the_session_names_differently_is_drift_at_the_values(
        self, tmp_path: Path
    ) -> None:
        report = run(_options(tmp_path, mode="misnames-default"))
        drift = {result.check: result for result in report.results if result.status is Status.DRIFT}
        assert set(drift) == {"values"}, report.to_markdown()
        evidence = "\n".join(drift["values"].evidence)
        assert "scenario default-model: 1 of 1 agent step(s) do not name the scripted model" in (
            evidence
        )
        assert f"`{DEFAULT_MODEL}`" in evidence

    def test_a_default_model_scenario_whose_calls_name_no_one_model_fails_the_recording(
        self,
    ) -> None:
        scenario = next(scenario for scenario in _SCENARIOS if scenario.release_default_model)

        def call(model: str | None) -> Exchange:
            return Exchange(scenario.name, "POST", "/v1/messages", Kind.SCRIPTED, model=model)

        assert model_ran_as(scenario, [call("a"), call("a")]) == "a"
        # Another scenario's calls, and a call the stand-in did not answer from the script,
        # say nothing about the model this scenario ran as.
        others = [
            Exchange("plain-text", "POST", "/v1/messages", Kind.SCRIPTED, model="b"),
            Exchange(scenario.name, "POST", "/v1/messages", Kind.OUTSIDE, model="c"),
        ]
        assert model_ran_as(scenario, [call("a"), *others]) == "a"
        for calls in ([], [call(None)], [call("a"), call("b")]):
            with pytest.raises(RecordingError, match="where one model name was expected") as raised:
                model_ran_as(scenario, calls)
            assert raised.value.fix_here[0].file == scenario.file

    def test_a_shape_the_new_cli_writes_is_a_drift_row_over_the_live_sessions(
        self, tmp_path: Path
    ) -> None:
        report = run(_options(tmp_path, mode="new-record-type", fake_version="99.0.0"))
        drift = {result.check: result for result in report.results if result.status is Status.DRIFT}
        assert set(drift) == {"record-types", "cli-version"}
        assert drift["record-types"].source == "live"
        assert drift["record-types"].version == "99.0.0"
        assert any("holo-frame" in line for line in drift["record-types"].evidence)


class TestIsolation:
    def test_nothing_of_the_developers_reaches_the_cli(self, recorded: _Recorded) -> None:
        tree, environment = _tree(recorded.options), _environment(recorded.options)
        assert environment["HOME"] == str(tree.home)
        assert environment["CLAUDE_CONFIG_DIR"] == str(tree.config)
        assert environment["TMPDIR"] == str(tree.tmp)
        assert environment["ANTHROPIC_API_KEY"] == PLACEHOLDER_API_KEY
        assert "ANTHROPIC_AUTH_TOKEN" not in environment
        assert "CLAUDE_CODE_USE_BEDROCK" not in environment
        assert "a-developer" not in json.dumps(environment)
        assert "proxy.example.invalid" not in json.dumps(environment)
        assert not recorded.developer_home.exists(), "the developer's home was written to"

    def test_the_only_endpoint_the_cli_is_given_is_the_stand_in(self, recorded: _Recorded) -> None:
        environment = _environment(recorded.options)
        base = environment["ANTHROPIC_BASE_URL"]
        assert base.startswith("http://127.0.0.1:")
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            assert environment[name] == base, name
        assert environment["NO_PROXY"] == environment["no_proxy"] == "127.0.0.1,localhost"
        for switch in (
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
            "DISABLE_AUTOUPDATER",
            "DISABLE_TELEMETRY",
            "DISABLE_ERROR_REPORTING",
        ):
            assert environment[switch] == "1", switch

    def test_a_call_to_another_host_lands_on_the_stand_in_and_is_reported(
        self, tmp_path: Path
    ) -> None:
        options = _options(tmp_path, mode="phones-home")
        found = _set(live_claude.SOURCE.collect(options))
        assert "it refused request(s) to telemetry.example.invalid:80" in found.description
        outside = [entry for entry in _log(options) if entry["answered"] == "outside"]
        assert len(outside) == sum(len(scenario.prompts) for scenario in _SCENARIOS)
        assert {entry["target"] for entry in outside} == {"telemetry.example.invalid:80"}

    def test_the_cli_is_given_the_prompt_the_priced_model_and_only_the_scenarios_tools(
        self, recorded: _Recorded
    ) -> None:
        log = _tree(recorded.options).config / "fake-commands.jsonl"
        commands = [json.loads(line) for line in log.read_text("utf-8").splitlines()]
        assert len(commands) == sum(len(scenario.prompts) for scenario in _SCENARIOS)
        assert commands[0][:2] == ["--print", _SCENARIOS[0].prompts[0]]
        # One scenario leaves the model to the CLI; every other names the priced one.
        unnamed = [command for command in commands if "--model" not in command]
        assert [command[1] for command in unnamed] == [
            "conformance scenario default-model: answer in one short sentence."
        ]
        assert all(
            command[command.index("--model") + 1] == MODEL == "claude-sonnet-5"
            for command in commands
            if command not in unnamed
        )
        assert "--allowedTools" not in commands[0], "the plain text scenario allows no tool"
        tool_call = next(command for command in commands if "scenario tool-call" in command[1])
        assert tool_call[tool_call.index("--allowedTools") + 1] == "Read"
        assert not any("--dangerously-skip-permissions" in command for command in commands)

    def test_only_the_named_agent_scenario_starts_the_cli_as_an_agent(
        self, recorded: _Recorded
    ) -> None:
        log = _tree(recorded.options).config / "fake-commands.jsonl"
        commands = [json.loads(line) for line in log.read_text("utf-8").splitlines()]
        as_agent = [command for command in commands if "--agent" in command]
        assert len(as_agent) == 1
        assert "scenario named-agent" in as_agent[0][1]
        assert as_agent[0][as_agent[0].index("--agent") + 1] == "conformance-example"
        command = prompt_command(
            "claude", "p", "id-1", model=None, allowed_tools=("A",), resume=False, agent="x"
        )
        assert command[5:] == ["--agent", "x", "--session-id", "id-1", "--allowedTools", "A"]

    def test_a_later_prompt_resumes_the_session_the_first_one_started(self) -> None:
        first = prompt_command(
            "claude", "p", "id-1", model="m", allowed_tools=("A", "B"), resume=False
        )
        later = prompt_command("claude", "p", "id-1", model=None, allowed_tools=(), resume=True)
        assert first == [
            "claude",
            "--print",
            "p",
            "--output-format",
            "json",
            "--model",
            "m",
            "--session-id",
            "id-1",
            "--allowedTools",
            "A,B",
        ]
        assert later == ["claude", "--print", "p", "--output-format", "json", "--resume", "id-1"]


class TestNotRun:
    def test_no_binary_says_how_to_get_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PATH", str(tmp_path / "empty"))
        missing = _not_run(live_claude.SOURCE.collect(make_options(tmp_path / "work")))
        assert "no `claude` on PATH" in missing.reason
        assert "npm install -g @anthropic-ai/claude-code" in missing.reason
        assert "--claude-bin" in missing.reason
        named = _not_run(
            live_claude.SOURCE.collect(
                make_options(tmp_path / "work", claude_bin=str(tmp_path / "nowhere" / "claude"))
            )
        )
        assert f"`{tmp_path / 'nowhere' / 'claude'}` (--claude-bin) is not an executable" in (
            named.reason
        )
        assert not (tmp_path / "work").exists(), "nothing is set up for a binary that is not there"

    def test_a_binary_on_path_is_found_without_being_named(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        options = _options(tmp_path, claude_bin=None)
        monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:/usr/bin:/bin")
        assert len(_set(live_claude.SOURCE.collect(options)).sessions) == len(_SCENARIOS)

    def test_another_version_than_the_one_asked_for_names_both(self, tmp_path: Path) -> None:
        options = _options(
            tmp_path, fake_version="2.1.336", expected_versions={"claude-code": "2.1.340"}
        )
        outcome = _not_run(live_claude.SOURCE.collect(options))
        assert "is Claude Code 2.1.336 and the run asked for 2.1.340" in outcome.reason
        assert "@anthropic-ai/claude-code@2.1.340" in outcome.reason
        assert not _tree(options).projects.exists(), "no prompt was run"

    def test_the_version_asked_for_is_recorded_when_the_binary_reports_it(
        self, tmp_path: Path
    ) -> None:
        options = _options(
            tmp_path, fake_version="2.1.340", expected_versions={"claude-code": "2.1.340"}
        )
        assert _set(live_claude.SOURCE.collect(options)).version == "2.1.340"

    def test_a_binary_that_cannot_say_its_version(self, tmp_path: Path) -> None:
        outcome = _not_run(live_claude.SOURCE.collect(_options(tmp_path, mode="version-fails")))
        assert "--version` exited 1 and printed no version" in outcome.reason
        assert "cannot say" in outcome.reason

    def test_a_cli_that_exits_nonzero(self, tmp_path: Path) -> None:
        outcome = _not_run(live_claude.SOURCE.collect(_options(tmp_path, mode="exit-nonzero")))
        assert outcome.reason.startswith(f"scenario {_SCENARIOS[0].name} prompt 1: ")
        assert "exited 7" in outcome.reason
        assert "could not reach its settings" in outcome.reason
        assert outcome.fix_here[0].file == _SCENARIOS[0].file

    def test_a_cli_that_exits_zero_and_reports_an_error(self, tmp_path: Path) -> None:
        outcome = _not_run(live_claude.SOURCE.collect(_options(tmp_path, mode="reports-error")))
        assert "exited 0 and reported an error (error_during_execution: " in outcome.reason

    def test_a_cli_that_does_not_finish_in_time(self, tmp_path: Path) -> None:
        options = _options(tmp_path, mode="hang")
        outcome = _not_run(live_claude.collect(options, prompt_timeout=0.5))
        assert f"scenario {_SCENARIOS[0].name} prompt 1: " in outcome.reason
        assert "did not finish within 0.5 seconds" in outcome.reason
        assert str(_tree(options).output) in outcome.reason

    def test_a_cli_that_writes_no_session_file(self, tmp_path: Path) -> None:
        outcome = _not_run(live_claude.SOURCE.collect(_options(tmp_path, mode="no-session")))
        assert f"scenario {_SCENARIOS[0].name}: " in outcome.reason
        assert "exited 0 and wrote no session file under" in outcome.reason

    def test_a_cli_that_does_not_run_the_scripted_tool_call(self, tmp_path: Path) -> None:
        outcome = _not_run(live_claude.SOURCE.collect(_options(tmp_path, mode="skips-tools")))
        assert outcome.reason.startswith(
            "scenario tool-call: the CLI never asked for turn(s) 2 of the script "
            "`conformance scenario tool-call` (2 turn(s)); it made 1 request(s) to the stand-in"
        )
        assert [fix.file for fix in outcome.fix_here] == [
            f"{SCENARIO_DIRECTORY}/02-tool-call.json",
            "conformance/atif_conformance/live_claude/standin.py",
        ]

    def test_a_cli_that_stops_writing_the_name_a_scenario_exists_for(self, tmp_path: Path) -> None:
        """A detector that no longer detects is not a pass: the whole source is not-run."""
        options = _options(tmp_path, mode="no-agent-setting")
        outcome = _not_run(live_claude.SOURCE.collect(options))
        assert outcome.reason.startswith(
            "scenario named-agent: the session the CLI wrote holds no record type `agent-setting`"
        )
        assert [(fix.file, fix.where) for fix in outcome.fix_here] == [
            (f"{SCENARIO_DIRECTORY}/08-named-agent.json", "session_must_hold"),
            ("conformance/atif_conformance/live_claude/recorder.py", "prompt_command"),
        ]

    def test_a_cli_that_stops_writing_the_record_of_a_call_that_writes_a_file(
        self, tmp_path: Path
    ) -> None:
        options = _options(tmp_path, mode="no-call-started")
        outcome = _not_run(live_claude.SOURCE.collect(options))
        assert outcome.reason.startswith(
            "scenario write-file: the session the CLI wrote holds no record type `call-started`"
        )
        assert [(fix.file, fix.where) for fix in outcome.fix_here] == [
            (f"{SCENARIO_DIRECTORY}/11-write-file.json", "session_must_hold"),
            ("conformance/atif_conformance/live_claude/recorder.py", "prompt_command"),
        ]

    def test_a_call_never_made_is_reported_before_the_record_it_would_leave(
        self, tmp_path: Path
    ) -> None:
        """A release that never calls ``Write`` wrote no record for the call either.

        The turn the CLI left out is what the row names, and not the missing record.
        """
        fake = write_fake_claude(tmp_path / "bin", mode="skips-tools")
        tree = Tree(tmp_path / "work")
        tree.create()
        written = [scenario for scenario in _SCENARIOS if scenario.name == "write-file"]
        with pytest.raises(RecordingError) as raised:
            record(str(fake), written, tree)
        assert raised.value.reason.startswith(
            "scenario write-file: the CLI never asked for turn(s) 2 of the script "
            "`conformance scenario write-file` (2 turn(s))"
        )

    def test_what_a_session_must_hold_is_read_off_its_records(self, tmp_path: Path) -> None:
        session = tmp_path / "s.jsonl"
        session.write_text(
            "\n".join(
                [
                    json.dumps({"type": "agent-setting", "agentSetting": "example"}),
                    json.dumps({"type": "attachment", "attachment": {"type": "ultrathink_effort"}}),
                    # A name inside a text is not a record of that type.
                    json.dumps({"type": "user", "message": {"content": "call-started"}}),
                    json.dumps({"type": "user", "attachment": {"type": "not_an_attachment"}}),
                    "[1]",
                    '{"type": "cut-sho',
                ]
            ),
            encoding="utf-8",
        )
        assert names_written(session) == (
            {"agent-setting", "attachment", "user"},
            {"ultrathink_effort"},
        )
        assert names_written(tmp_path / "missing.jsonl") == (set(), set())
        scenario = _SCENARIOS[0]
        check_session_holds(scenario, session)
        wanted = dataclasses.replace(
            scenario,
            must_hold_record_types=("agent-setting", "call-started"),
            must_hold_attachment_types=("ultrathink_effort", "not_an_attachment"),
        )
        with pytest.raises(RecordingError) as raised:
            check_session_holds(wanted, session)
        assert (
            "holds no record type `call-started`, no attachment type `not_an_attachment`, which"
            in raised.value.reason
        )

    def test_a_cli_that_asks_for_more_turns_than_the_script_holds(self, tmp_path: Path) -> None:
        outcome = _not_run(live_claude.SOURCE.collect(_options(tmp_path, mode="extra-turn")))
        assert outcome.reason == (
            f"scenario {_SCENARIOS[0].name}: the CLI asked for turn 2 of the script "
            f"`{_SCENARIOS[0].scripts[0].marker}`, which holds 1"
        )

    def test_a_scenario_file_that_cannot_be_used(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        (repo / SCENARIO_DIRECTORY).mkdir(parents=True)
        (repo / SCENARIO_DIRECTORY / "01-broken.json").write_text("{", encoding="utf-8")
        outcome = _not_run(live_claude.SOURCE.collect(_options(tmp_path, repo_root=repo)))
        assert outcome.reason.startswith(f"{SCENARIO_DIRECTORY}/01-broken.json: not JSON")
        assert outcome.fix_here[0].file == f"{SCENARIO_DIRECTORY}/01-broken.json"

    def test_not_run_is_a_row_and_the_run_does_not_pass(self, tmp_path: Path) -> None:
        report = run(_options(tmp_path, mode="exit-nonzero"))
        # The source's row says why, and each leg left with nothing to check says so too.
        assert [(row.check, row.status, row.source) for row in report.results] == [
            ("sessions", Status.NOT_RUN, "live"),
            ("shapes", Status.NOT_RUN, None),
            ("convert", Status.NOT_RUN, None),
        ]
        assert report.exit_code == EXIT_NOT_RUN


class TestCommandLine:
    """The tool's own flags reach the source: the binary to drive and the version it must be."""

    _SELECTION = (
        "--agent",
        "claude-code",
        "--source",
        "live",
        "--leg",
        "shapes",
        "--leg",
        "convert",
    )

    def test_a_named_binary_at_the_asked_version_is_recorded_and_checked(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        fake = write_fake_claude(tmp_path / "bin", version=_VERIFIED)
        report = tmp_path / "report.json"
        code = main(
            [
                *self._SELECTION,
                "--claude-bin",
                str(fake),
                "--claude-code-version",
                _VERIFIED,
                "--workdir",
                str(tmp_path / "work"),
                "--json-out",
                str(report),
            ]
        )
        assert code == EXIT_PASS, capsys.readouterr().out
        document = json.loads(report.read_text("utf-8"))
        assert [(entry["source"], entry["version"]) for entry in document["sessions"]] == [
            ("live", _VERIFIED)
        ]
        assert document["sessions"][0]["sessions"] == len(_SCENARIOS)
        assert document["summary"] == {"pass": 11, "drift": 0, "not_run": 0, "exit_code": 0}
        # The working directory was named, so the recording is kept for a maintainer to read.
        assert (tmp_path / "work" / "live" / "claude-code" / "requests.jsonl").is_file()

    def test_a_binary_at_another_version_exits_not_run(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        fake = write_fake_claude(tmp_path / "bin", version="2.1.336")
        arguments = ["--claude-bin", str(fake), "--claude-code-version", "2.1.340"]
        code = main([*self._SELECTION, *arguments])
        printed = capsys.readouterr().out
        assert code == EXIT_NOT_RUN
        assert "### claude-code: sessions (live sessions)" in printed
        assert "is Claude Code 2.1.336 and the run asked for 2.1.340" in printed


class TestRealModel:
    def test_it_needs_a_credential_in_the_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name in CREDENTIAL_VARIABLES:
            monkeypatch.delenv(name, raising=False)
        options = _options(tmp_path, real_model=True)
        outcome = _not_run(live_claude.SOURCE.collect(options))
        assert "--real-model needs a credential in the environment" in outcome.reason
        assert "ANTHROPIC_API_KEY" in outcome.reason
        assert not _tree(options).root.exists()

    def test_it_starts_no_stand_in_and_keeps_the_developers_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The fake answers by itself when it is given no endpoint, so no model is reached here.
        monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
        options = _options(tmp_path, real_model=True)
        found = _set(live_claude.SOURCE.collect(options))
        assert len(found.sessions) == len(_SCENARIOS)
        assert found.description.endswith("against the real model")
        # Nothing is scripted against a real model, so nothing is asked back of the trajectory.
        assert found.scripted == ()
        environment = _environment(options)
        assert "ANTHROPIC_BASE_URL" not in environment
        assert environment["ANTHROPIC_API_KEY"] == "a-developer-key"
        assert environment["HTTPS_PROXY"] == "http://proxy.example.invalid:3128"
        assert environment["HOME"] == str(tmp_path / "developer-home")
        assert environment["CLAUDE_CONFIG_DIR"] == str(_tree(options).config)
        assert not _tree(options).request_log.exists()

    def test_the_default_is_the_stand_in(self, tmp_path: Path) -> None:
        assert make_options(tmp_path).real_model is False

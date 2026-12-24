# SPDX-License-Identifier: Apache-2.0

"""The scenario files of the live Claude Code source: the committed ones, and what a bad one says."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from conformance_helpers import REPO_ROOT

from atif_conformance.live_claude.recorder import check_scripts
from atif_conformance.live_claude.scenarios import (
    SCENARIO_DIRECTORY,
    ExpectedResult,
    Scenario,
    ScenarioError,
    load_scenarios,
    parse_scenario,
    scripted_session,
)

_SCENARIOS = load_scenarios(REPO_ROOT)
_BY_NAME = {scenario.name: scenario for scenario in _SCENARIOS}


def _document(**changes: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "name": "sample",
        "summary": "one answer",
        "allowed_tools": [],
        "files": {"notes.txt": "at {project}\n"},
        "prompts": ["sample marker: read {project}/notes.txt"],
        "scripts": [
            {
                "marker": "sample marker",
                "turns": [
                    {
                        "content": [
                            {
                                "type": "tool_use",
                                "name": "Read",
                                "input": {"file_path": "{project}/notes.txt", "limit": 5},
                            }
                        ]
                    },
                    {"content": [{"type": "text", "text": "Done."}]},
                ],
            }
        ],
    }
    document.update(changes)
    return document


def _blocks(scenario: Scenario) -> list[dict[str, Any]]:
    return [block for script in scenario.scripts for turn in script.turns for block in turn.content]


class TestCommittedScenarios:
    def test_they_run_in_file_name_order_and_the_three_that_matter_most_come_first(self) -> None:
        assert [scenario.name for scenario in _SCENARIOS] == [
            "plain-text",
            "tool-call",
            "failing-tool",
            "thinking",
            "subagent",
            "compaction",
            "large-result",
            "named-agent",
            "ultrathink",
            "default-model",
            "write-file",
        ]
        files = sorted(path.name for path in (REPO_ROOT / SCENARIO_DIRECTORY).glob("*.json"))
        assert [Path(scenario.file).name for scenario in _SCENARIOS] == files
        assert all(scenario.file.startswith(f"{SCENARIO_DIRECTORY}/") for scenario in _SCENARIOS)
        assert all(scenario.summary for scenario in _SCENARIOS)

    def test_each_scenario_scripts_what_its_name_says(self) -> None:
        def kinds(name: str) -> set[str]:
            return {block["type"] for block in _blocks(_BY_NAME[name])}

        def tools(name: str) -> list[str]:
            return [b["name"] for b in _blocks(_BY_NAME[name]) if b["type"] == "tool_use"]

        assert kinds("plain-text") == {"text"}
        assert tools("tool-call") == ["Read"]
        assert tools("failing-tool") == ["Bash", "Read"]
        thinking = [b for b in _blocks(_BY_NAME["thinking"]) if b["type"] == "thinking"]
        assert [block.get("shown", False) for block in thinking] == [True, False]
        assert tools("subagent") == ["Agent", "Read"]
        assert len(_BY_NAME["subagent"].scripts) == 2, "the session's script and the sub-agent's"
        assert "/compact" in _BY_NAME["compaction"].prompts
        assert tools("large-result") == ["Bash"]
        named = _BY_NAME["named-agent"]
        assert named.agent == "conformance-example"
        assert f".claude/agents/{named.agent}.md" in dict(named.files), "it defines its own agent"
        assert named.must_hold_record_types == ("agent-setting",)
        keyword = _BY_NAME["ultrathink"]
        assert "ultrathink" in keyword.prompts[0].split(": ", 1)[1], "outside the marker too"
        assert keyword.must_hold_attachment_types == ("ultrathink_effort",)
        # A call that writes a file is the one kind of call a recording keeps a
        # ``call-started`` record for.
        assert tools("write-file") == ["Write"]
        assert _BY_NAME["write-file"].must_hold_record_types == ("call-started",)
        assert all(s.agent is None for s in _SCENARIOS if s.name != "named-agent")
        others = [
            s for s in _SCENARIOS if s.name not in {"named-agent", "ultrathink", "write-file"}
        ]
        assert not any(
            scenario.must_hold_record_types or scenario.must_hold_attachment_types
            for scenario in others
        )
        assert not any("ultrathink" in prompt.lower() for s in others for prompt in s.prompts)

    def test_every_name_a_scenario_must_make_a_release_write_is_in_the_allowlist(self) -> None:
        """A scenario is a name's detector, so the name it waits for is one the allowlist holds."""
        shapes = json.loads((REPO_ROOT / "conformance/known_shapes.json").read_text("utf-8"))
        for scenario in _SCENARIOS:
            for name in scenario.must_hold_record_types:
                assert name in shapes["claude_code"]["record_types"], scenario.name
            for name in scenario.must_hold_attachment_types:
                assert name in shapes["claude_code"]["attachment_types"], scenario.name

    def test_a_scenario_allows_exactly_the_tools_its_scripts_call(self) -> None:
        for scenario in _SCENARIOS:
            called = {block["name"] for block in _blocks(scenario) if block["type"] == "tool_use"}
            assert set(scenario.allowed_tools) == called, scenario.name

    def test_a_sub_agents_script_is_reached_through_a_scripted_prompt(self) -> None:
        scenario = _BY_NAME["subagent"]
        delegated = next(
            block["input"]["prompt"]
            for block in _blocks(scenario)
            if block["type"] == "tool_use" and block["name"] == "Agent"
        )
        assert scenario.scripts[1].marker in delegated
        assert scenario.scripts[0].marker not in delegated

    def test_no_marker_of_a_scenario_is_inside_another_of_its_markers_or_later_prompts(
        self,
    ) -> None:
        # A conversation is matched to the first script whose marker its first message holds,
        # so within a scenario a prompt may only hold the marker of the script it belongs to.
        for scenario in _SCENARIOS:
            markers = [script.marker for script in scenario.scripts]
            for marker in markers:
                assert not any(marker in other for other in markers if other != marker)
            for marker in markers[1:]:
                assert not any(marker in prompt for prompt in scenario.prompts), scenario.name

    def test_every_file_a_scenario_reads_is_one_it_writes_or_one_that_must_be_missing(
        self,
    ) -> None:
        for scenario in _SCENARIOS:
            written = {f"{{project}}/{name}" for name, _text in scenario.files}
            read = {
                block["input"]["file_path"]
                for block in _blocks(scenario)
                if block["type"] == "tool_use" and block["name"] == "Read"
            }
            missing = {path for path in read if "missing" in path}
            assert read - missing <= written, scenario.name
            assert all(path.startswith("{project}/") for path in read), scenario.name

    def test_the_scenarios_hold_no_real_path_name_or_credential(self) -> None:
        text = "".join(
            path.read_text("utf-8") for path in (REPO_ROOT / SCENARIO_DIRECTORY).glob("*.json")
        )
        for word in ("/home/", "/Users/", "/var/", "sk-ant", "api_key"):
            assert word not in text, word


class TestParsing:
    def test_project_placeholders_are_replaced_everywhere_a_string_is(self, tmp_path: Path) -> None:
        scenario = parse_scenario(json.dumps(_document()), "sample.json")
        placed = scenario.in_project(tmp_path)
        assert placed.prompts == (f"sample marker: read {tmp_path}/notes.txt",)
        assert placed.files == (("notes.txt", f"at {tmp_path}\n"),)
        assert _blocks(placed)[0]["input"] == {"file_path": f"{tmp_path}/notes.txt", "limit": 5}
        assert _blocks(scenario)[0]["input"]["file_path"] == "{project}/notes.txt"
        assert (placed.name, placed.file, placed.allowed_tools) == ("sample", "sample.json", ())

    def test_what_a_result_must_show_is_kept_off_the_block_the_stand_in_sends(self) -> None:
        document = _document()
        block = document["scripts"][0]["turns"][0]["content"][0]
        block.update(result_holds="at {project}", result_is_error=True)
        scenario = parse_scenario(json.dumps(document), "sample.json")
        turn = scenario.scripts[0].turns[0]
        # The CLI would write an unknown key of a block it was sent into its session.
        assert set(turn.content[0]) == {"type", "name", "input"}
        assert turn.results == (ExpectedResult("at {project}", is_error=True),)
        placed = scenario.in_project(Path("/work/project")).scripts[0].turns[0]
        assert placed.results == (ExpectedResult("at /work/project", is_error=True),)

    def test_a_tool_call_that_says_nothing_about_its_result_must_not_fail(self) -> None:
        turn = parse_scenario(json.dumps(_document()), "sample.json").scripts[0].turns[0]
        assert turn.results == (ExpectedResult(None, is_error=False),)

    def test_the_session_a_scenario_wrote_must_hold_what_its_scripts_said(self) -> None:
        document = _document()
        turns = document["scripts"][0]["turns"]
        turns[0]["content"].insert(
            0, {"type": "thinking", "thinking": "in clear", "signature": "s", "shown": True}
        )
        turns[0]["content"].insert(
            0, {"type": "thinking", "thinking": "withheld", "signature": "s"}
        )
        turns.append(
            {
                "content": [{"type": "text", "text": "<summary>kept</summary>"}],
                "kept_as_summary": "kept",
            }
        )
        scenario = parse_scenario(json.dumps(document), "dir/sample.json").in_project(Path("/p"))
        usage = {
            "input_tokens": 7,
            "cache_read_input_tokens": 100,
            "cache_creation_input_tokens": 20,
            "output_tokens": 3,
        }
        scripted = scripted_session(scenario, Path("s.jsonl"), model="a-model", usage=usage)
        assert (scripted.scenario, scripted.file, scripted.session, scripted.model) == (
            "sample",
            "dir/sample.json",
            Path("s.jsonl"),
            "a-model",
        )
        # The answer the CLI keeps as a summary is no agent step: its text is asked of another
        # step, and its tokens are not counted.
        assert scripted.agent_texts == ("Done.",)
        assert scripted.other_texts == ("sample marker: read /p/notes.txt", "kept")
        assert scripted.reasoning == ("in clear",)
        (call,) = scripted.calls
        assert (call.name, call.arguments) == ("Read", {"file_path": "/p/notes.txt", "limit": 5})
        assert (scripted.prompt_tokens, scripted.completion_tokens, scripted.cached_tokens) == (
            2 * 127,
            2 * 3,
            2 * 100,
        )

    def test_the_committed_scenarios_say_what_each_tool_result_must_show(self) -> None:
        results = {
            scenario.name: [
                result
                for script in scenario.scripts
                for turn in script.turns
                for result in turn.results
            ]
            for scenario in _SCENARIOS
        }
        assert [result.is_error for result in results["failing-tool"]] == [True, True]
        assert all(not result.is_error for result in results["tool-call"])
        assert all(
            result.holds
            for name in ("tool-call", "thinking", "subagent")
            for result in results[name]
        )
        summaries = [
            turn.kept_as_summary
            for script in _BY_NAME["compaction"].scripts
            for turn in script.turns
            if turn.kept_as_summary
        ]
        assert len(summaries) == 1

    def test_the_agent_and_what_the_session_must_hold_are_optional(self) -> None:
        plain = parse_scenario(json.dumps(_document()), "sample.json")
        assert plain.agent is None
        assert plain.must_hold_record_types == ()
        assert plain.must_hold_attachment_types == ()
        document = _document(
            agent="example",
            session_must_hold={"record_types": ["agent-setting"], "attachment_types": ["a", "b"]},
        )
        scenario = parse_scenario(json.dumps(document), "sample.json")
        assert scenario.agent == "example"
        assert scenario.must_hold_record_types == ("agent-setting",)
        assert scenario.must_hold_attachment_types == ("a", "b")
        placed = scenario.in_project(Path("/work/project"))
        assert (placed.agent, placed.must_hold_record_types, placed.must_hold_attachment_types) == (
            "example",
            ("agent-setting",),
            ("a", "b"),
        )

    def test_only_the_default_model_scenario_leaves_the_model_to_the_release(self) -> None:
        assert [scenario.name for scenario in _SCENARIOS if scenario.release_default_model] == [
            "default-model"
        ]
        plain = parse_scenario(json.dumps(_document()), "sample.json")
        assert plain.release_default_model is False
        scenario = parse_scenario(json.dumps(_document(release_default_model=True)), "sample.json")
        assert scenario.release_default_model is True
        assert scenario.in_project(Path("/work/project")).release_default_model is True
        with pytest.raises(ScenarioError, match="`release_default_model` must be true or false"):
            parse_scenario(json.dumps(_document(release_default_model="yes")), "sample.json")

    def test_a_turn_that_calls_a_tool_says_so(self) -> None:
        scenario = parse_scenario(json.dumps(_document()), "sample.json")
        first, second = scenario.scripts[0].turns
        assert first.calls_a_tool
        assert not second.calls_a_tool

    @pytest.mark.parametrize(
        ("changes", "message"),
        [
            ({"name": 3}, "`name` must be a JSON string"),
            ({"prompts": []}, "at least one prompt and one script"),
            ({"prompts": ["a", 2]}, "every entry of `prompts` must be a string"),
            ({"scripts": []}, "at least one prompt and one script"),
            (
                {"prompts": ["no marker here"]},
                "first prompt must contain the first script's marker",
            ),
            ({"files": {"a.txt": 1}}, "every entry of `files` must map a file name to its text"),
            ({"allowed_tools": "Read"}, "`allowed_tools` must be a JSON array"),
            ({"agent": 3}, "`agent` must be the name of an agent"),
            ({"agent": ""}, "`agent` must be the name of an agent"),
            ({"agent": "--dangerously-skip-permissions"}, "`agent` must be the name of an agent"),
            ({"session_must_hold": []}, "`session_must_hold` must be an object"),
            (
                {"session_must_hold": {"subtypes": ["x"]}},
                "`session_must_hold` holds subtypes; it may hold record_types and attachment_types",
            ),
            (
                {"session_must_hold": {"record_types": "agent-setting"}},
                "`session_must_hold.record_types` must be an array of names",
            ),
            (
                {"session_must_hold": {"attachment_types": [""]}},
                "`session_must_hold.attachment_types` must be an array of names",
            ),
            ({"scripts": [{"marker": "sample marker", "turns": []}]}, "needs at least one turn"),
            ({"scripts": [{"marker": "", "turns": [{}]}]}, "`marker` must not be empty"),
            (
                {"scripts": [{"marker": "sample marker", "turns": [{"content": []}]}]},
                "needs at least one content block",
            ),
            (
                {
                    "scripts": [
                        {"marker": "sample marker", "turns": [{"content": [{"type": "image"}]}]}
                    ]
                },
                "`type` must be one of ['text', 'thinking', 'tool_use']",
            ),
            (
                {
                    "scripts": [
                        {
                            "marker": "sample marker",
                            "turns": [{"content": [{"type": "tool_use", "name": "Read"}]}],
                        }
                    ]
                },
                "`input` must be a JSON object",
            ),
            (
                {
                    "scripts": [
                        {
                            "marker": "sample marker",
                            "turns": [
                                {
                                    "content": [
                                        {
                                            "type": "thinking",
                                            "thinking": "t",
                                            "signature": "s",
                                            "shown": "yes",
                                        }
                                    ]
                                }
                            ],
                        }
                    ]
                },
                "`shown` must be true or false",
            ),
            (
                {
                    "scripts": [
                        {"marker": "sample marker", "turns": [{"content": [{"type": "text"}]}]}
                    ]
                },
                "`text` must be a JSON string",
            ),
            (
                {
                    "scripts": [
                        {
                            "marker": "sample marker",
                            "turns": [
                                {
                                    "content": [
                                        {
                                            "type": "tool_use",
                                            "name": "Read",
                                            "input": {},
                                            "result_is_error": "yes",
                                        }
                                    ]
                                }
                            ],
                        }
                    ]
                },
                "`result_holds` must be a string and its `result_is_error` true or false",
            ),
            (
                {
                    "scripts": [
                        {
                            "marker": "sample marker",
                            "turns": [
                                {"content": [{"type": "text", "text": "t"}], "kept_as_summary": ""}
                            ],
                        }
                    ]
                },
                "`kept_as_summary` must be a non-empty string",
            ),
        ],
    )
    def test_a_file_that_cannot_be_used_says_what_is_wrong(
        self, changes: dict[str, Any], message: str
    ) -> None:
        with pytest.raises(ScenarioError) as raised:
            parse_scenario(json.dumps(_document(**changes)), "dir/sample.json")
        assert str(raised.value).startswith("dir/sample.json")
        assert message in str(raised.value)

    def test_text_that_is_not_a_json_object_is_refused(self) -> None:
        with pytest.raises(ScenarioError, match=r"^s\.json: not JSON"):
            parse_scenario("{", "s.json")
        with pytest.raises(ScenarioError, match=r"^s\.json: a scenario must be a JSON object"):
            parse_scenario("[]", "s.json")


class TestLoading:
    def _write(self, repo: Path, file_name: str, **changes: Any) -> None:
        directory = repo / SCENARIO_DIRECTORY
        directory.mkdir(parents=True, exist_ok=True)
        (directory / file_name).write_text(json.dumps(_document(**changes)), encoding="utf-8")

    def test_a_directory_with_no_scenario_is_an_error_not_an_empty_recording(
        self, tmp_path: Path
    ) -> None:
        with pytest.raises(ScenarioError, match="no scenario file"):
            load_scenarios(tmp_path)

    def test_two_scenarios_with_one_name_are_refused(self, tmp_path: Path) -> None:
        self._write(tmp_path, "01-a.json")
        self._write(tmp_path, "02-b.json")
        with pytest.raises(ScenarioError, match="more than one scenario is named sample"):
            load_scenarios(tmp_path)

    def test_files_load_in_name_order(self, tmp_path: Path) -> None:
        self._write(tmp_path, "02-b.json", name="second")
        self._write(tmp_path, "01-a.json", name="first")
        assert [scenario.name for scenario in load_scenarios(tmp_path)] == ["first", "second"]


class TestScriptCheck:
    def test_a_scenario_nobody_asked_about_fails_the_check(self) -> None:
        scenario = parse_scenario(json.dumps(_document()), "dir/sample.json")
        with pytest.raises(Exception, match=r"never asked for turn\(s\) 1, 2 of the script"):
            check_scripts(scenario, [])

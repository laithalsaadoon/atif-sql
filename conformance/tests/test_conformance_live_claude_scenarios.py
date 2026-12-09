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
    Scenario,
    ScenarioError,
    load_scenarios,
    parse_scenario,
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

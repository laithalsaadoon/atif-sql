# SPDX-License-Identifier: Apache-2.0

"""The Codex scenarios: the committed files, what the loader refuses, and the config they run under."""

from __future__ import annotations

import json
import tomllib
from typing import TYPE_CHECKING, Any

import pytest

from atif_conformance.live_codex.recorder import MODEL, config_toml
from atif_conformance.live_codex.scenarios import (
    MESSAGE,
    REASONING,
    SANDBOX_FULL_ACCESS,
    SANDBOX_READ_ONLY,
    SCENARIO_DIR,
    SHELL,
    Scenario,
    ScenarioError,
    Usage,
    load_scenario,
    load_scenarios,
)
from atif_converter.domain.pricing import priced_cost_per_token

if TYPE_CHECKING:
    from pathlib import Path


def _kinds(scenario: Scenario) -> list[str]:
    return [
        output.kind
        for turn in scenario.turns
        for response in turn.responses
        for output in response.outputs
    ]


def test_the_committed_scenarios_cover_what_the_rollout_format_carries() -> None:
    scenarios = {scenario.name: scenario for scenario in load_scenarios()}
    assert list(scenarios) == [
        "01-text",
        "02-shell",
        "03-failing-command",
        "04-reasoning",
        "05-follow-up",
        "06-compaction",
    ]
    assert _kinds(scenarios["01-text"]) == [MESSAGE]
    assert scenarios["01-text"].sandbox == SANDBOX_READ_ONLY
    assert _kinds(scenarios["02-shell"]) == [SHELL, MESSAGE]
    assert _kinds(scenarios["03-failing-command"]) == [SHELL, MESSAGE]
    assert _kinds(scenarios["04-reasoning"]).count(REASONING) == 2
    assert len(scenarios["05-follow-up"].turns) == 2
    assert scenarios["06-compaction"].config == {"model_auto_compact_token_limit": 1000}
    assert scenarios["06-compaction"].model_calls == 3
    assert all(scenario.summary for scenario in scenarios.values())


def test_the_compaction_scenario_reports_more_tokens_than_its_limit() -> None:
    scenario = next(entry for entry in load_scenarios() if entry.name == "06-compaction")
    limit = scenario.config["model_auto_compact_token_limit"]
    first = scenario.turns[0].responses[0].usage
    assert isinstance(limit, int)
    assert first.input_tokens + first.output_tokens > limit


def test_the_model_the_scenarios_run_as_has_a_price() -> None:
    price = priced_cost_per_token(
        model=MODEL,
        prompt_tokens=1000,
        completion_tokens=100,
        cache_creation_input_tokens=0,
        cache_read_input_tokens=0,
    )
    assert price is not None
    assert all(cost > 0 for cost in price)


def test_a_scenario_file_is_read_with_its_defaults(tmp_path: Path) -> None:
    path = tmp_path / "07-minimal.json"
    path.write_text(
        json.dumps(
            {
                "summary": "The smallest scenario.",
                "turns": [{"prompt": "Hi.", "responses": [{"output": [{"message": "Hello."}]}]}],
            }
        ),
        encoding="utf-8",
    )
    scenario = load_scenario(path)
    assert scenario.name == "07-minimal"
    assert (scenario.sandbox, scenario.config, scenario.files) == (SANDBOX_READ_ONLY, {}, {})
    assert scenario.turns[0].responses[0].usage == Usage()
    assert scenario.model_calls == 1


def _valid() -> dict[str, Any]:
    return {
        "summary": "A command and the answer.",
        "sandbox": SANDBOX_FULL_ACCESS,
        "config": {"model_auto_compact_token_limit": 1000},
        "files": {"notes.txt": "alpha\n"},
        "turns": [
            {
                "prompt": "Read the notes.",
                "responses": [
                    {"output": [{"shell": "cat notes.txt"}], "usage": {"input_tokens": 5}},
                    {"output": [{"message": "Done."}]},
                ],
            }
        ],
    }


def _first_response(document: dict[str, Any]) -> dict[str, Any]:
    return document["turns"][0]["responses"][0]


def _planted(change: str) -> dict[str, Any]:
    document = _valid()
    if change == "no summary":
        del document["summary"]
    elif change == "no turns":
        document["turns"] = []
    elif change == "empty prompt":
        document["turns"][0]["prompt"] = " "
    elif change == "no responses":
        document["turns"][0]["responses"] = []
    elif change == "unknown output kind":
        _first_response(document)["output"] = [{"image": "x"}]
    elif change == "two kinds in one entry":
        _first_response(document)["output"] = [{"message": "a", "shell": "ls"}]
    elif change == "output entry not an object":
        _first_response(document)["output"] = ["ls"]
    elif change == "turn ends in a shell call":
        document["turns"][0]["responses"].pop()
    elif change == "command under the read-only sandbox":
        document["sandbox"] = SANDBOX_READ_ONLY
    elif change == "unknown sandbox":
        document["sandbox"] = "workspace"
    elif change == "unknown usage field":
        _first_response(document)["usage"] = {"tokens": 5}
    elif change == "negative usage":
        _first_response(document)["usage"] = {"input_tokens": -1}
    elif change == "file outside the project":
        document["files"] = {"../outside.txt": "x"}
    elif change == "absolute file":
        document["files"] = {"/etc/outside.txt": "x"}
    elif change == "file that is not text":
        document["files"] = {"notes.txt": 3}
    elif change == "config value that is a table":
        document["config"] = {"features": {"plugins": True}}
    else:
        raise AssertionError(change)
    return document


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ("no summary", "needs a non-empty string `summary`"),
        ("no turns", "needs a non-empty list `turns`"),
        ("empty prompt", "turn 1 needs a non-empty string `prompt`"),
        ("no responses", "turn 1 needs a non-empty list `responses`"),
        ("unknown output kind", "holds exactly one of message, reasoning, shell"),
        ("two kinds in one entry", "holds exactly one of message, reasoning, shell"),
        ("output entry not an object", "every entry of `output` in turn 1, response 1"),
        ("turn ends in a shell call", "the last response of turn 1 ends in a shell call"),
        ("command under the read-only sandbox", "sets `sandbox` to `danger-full-access`"),
        ("unknown sandbox", "`sandbox` must be one of read-only, danger-full-access"),
        ("unknown usage field", "unknown field(s) tokens"),
        ("negative usage", "`usage.input_tokens` in turn 1, response 1 must be a whole number"),
        ("file outside the project", "`../outside.txt`, which is not a path inside the project"),
        ("absolute file", "`/etc/outside.txt`, which is not a path inside the project"),
        ("file that is not text", "`files.notes.txt` must be text"),
        ("config value that is a table", "`config.features` must be a string"),
    ],
)
def test_a_scenario_that_cannot_be_run_as_written_is_refused_with_the_file_and_the_problem(
    tmp_path: Path, change: str, problem: str
) -> None:
    path = tmp_path / "09-planted.json"
    path.write_text(json.dumps(_planted(change)), encoding="utf-8")
    with pytest.raises(ScenarioError) as raised:
        load_scenario(path)
    assert str(raised.value).startswith("09-planted.json: ")
    assert problem in str(raised.value)


def test_the_valid_document_the_planted_defects_start_from_loads(tmp_path: Path) -> None:
    path = tmp_path / "09-valid.json"
    path.write_text(json.dumps(_valid()), encoding="utf-8")
    assert load_scenario(path).model_calls == 2


def test_a_file_that_is_not_json_and_a_directory_with_no_scenario_are_refused(
    tmp_path: Path,
) -> None:
    broken = tmp_path / "01-broken.json"
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(ScenarioError, match=r"01-broken\.json: could not be read as JSON"):
        load_scenarios(tmp_path)
    broken.write_text("[]", encoding="utf-8")
    with pytest.raises(ScenarioError, match="must hold one JSON object"):
        load_scenarios(tmp_path)
    broken.unlink()
    with pytest.raises(ScenarioError, match="no scenario file"):
        load_scenarios(tmp_path)


def test_scenarios_run_in_file_name_order(tmp_path: Path) -> None:
    minimal = {
        "summary": "s",
        "turns": [{"prompt": "p", "responses": [{"output": [{"message": "m"}]}]}],
    }
    for name in ("02-b", "10-c", "01-a"):
        (tmp_path / f"{name}.json").write_text(json.dumps(minimal), encoding="utf-8")
    (tmp_path / "notes.txt").write_text("not a scenario", encoding="utf-8")
    assert [scenario.name for scenario in load_scenarios(tmp_path)] == ["01-a", "02-b", "10-c"]


def test_the_config_puts_the_scenarios_keys_at_the_top_and_the_provider_in_its_table(
    tmp_path: Path,
) -> None:
    path = tmp_path / "09-valid.json"
    path.write_text(json.dumps(_valid()), encoding="utf-8")
    text = config_toml(
        load_scenario(path),
        provider="stand-in",
        base_url="http://127.0.0.1:4010/v1",
        key_variable="A_KEY_VARIABLE",
        sandbox=SANDBOX_FULL_ACCESS,
    )
    assert tomllib.loads(text) == {
        "model": MODEL,
        "model_provider": "stand-in",
        "sandbox_mode": "danger-full-access",
        "approval_policy": "never",
        "model_auto_compact_token_limit": 1000,
        "model_providers": {
            "stand-in": {
                "name": "stand-in",
                "base_url": "http://127.0.0.1:4010/v1",
                "wire_api": "responses",
                "env_key": "A_KEY_VARIABLE",
                "request_max_retries": 0,
                "stream_max_retries": 0,
            }
        },
        "analytics": {"enabled": False},
        "features": {"plugins": False},
    }


def test_the_committed_scenarios_sit_where_the_design_puts_them() -> None:
    assert SCENARIO_DIR.parts[-3:] == ("conformance", "scenarios", "codex")

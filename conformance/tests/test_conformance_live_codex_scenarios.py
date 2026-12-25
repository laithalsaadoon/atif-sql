# SPDX-License-Identifier: Apache-2.0

"""The Codex scenarios: the committed files, what the loader refuses, and the config they run under."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

import pytest

from atif_conformance.live_codex.recorder import MODEL, _turn_command, config_toml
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
    scripted_session,
)
from atif_converter.domain.pricing import priced_cost_per_token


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
        "07-default-model",
        "08-image-store",
    ]
    assert _kinds(scenarios["01-text"]) == [MESSAGE]
    assert scenarios["01-text"].sandbox == SANDBOX_READ_ONLY
    assert _kinds(scenarios["02-shell"]) == [SHELL, MESSAGE]
    assert _kinds(scenarios["03-failing-command"]) == [SHELL, MESSAGE]
    assert _kinds(scenarios["04-reasoning"]).count(REASONING) == 2
    assert len(scenarios["05-follow-up"].turns) == 2
    assert scenarios["06-compaction"].config == {"model_auto_compact_token_limit": 1000}
    assert scenarios["06-compaction"].model_calls == 3
    assert _kinds(scenarios["07-default-model"]) == [MESSAGE]
    # One scenario leaves the model to the release, so a new default model reaches the price row.
    assert [name for name, entry in scenarios.items() if entry.release_default_model] == [
        "07-default-model"
    ]
    # One scenario turns on a feature a release ships off, attaches an image, and has to
    # leave a rollout line that lists the image as stored outside the rollout.
    image_store = scenarios["08-image-store"]
    assert image_store.features == {"rollout_image_blobs": True}
    assert list(image_store.images) == ["swatch.png"]
    assert image_store.images["swatch.png"].startswith(b"\x89PNG")
    assert image_store.lines_must_hold == ("images",)
    assert [name for name, entry in scenarios.items() if entry.features or entry.images] == [
        "08-image-store"
    ]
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
    assert scenario.release_default_model is False
    assert (scenario.features, scenario.images, scenario.lines_must_hold) == ({}, {}, ())
    assert scenario.turns[0].responses[0].usage == Usage()
    assert scenario.model_calls == 1


def test_a_shell_entry_may_say_what_its_command_prints_and_whether_it_fails(
    tmp_path: Path,
) -> None:
    document = _valid()
    _first_response(document)["output"] = [
        {"shell": "cat notes.txt", "result_holds": "alpha", "result_is_error": True}
    ]
    path = tmp_path / "08-result.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    (output,) = load_scenario(path).turns[0].responses[0].outputs
    assert (output.kind, output.text) == ("shell", "cat notes.txt")
    assert (output.result_holds, output.result_is_error) == ("alpha", True)


def test_the_rollout_a_scenario_wrote_must_hold_what_it_scripted(tmp_path: Path) -> None:
    document = _valid()
    responses = document["turns"][0]["responses"]
    responses[0]["output"].insert(0, {"reasoning": "read it first"})
    responses[0]["usage"] = {"input_tokens": 50, "cached_input_tokens": 20, "output_tokens": 4}
    responses[1]["usage"] = {"input_tokens": 60, "cached_input_tokens": 50, "output_tokens": 2}
    path = tmp_path / "08-scripted.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    scripted = scripted_session(
        load_scenario(path), Path("rollout.jsonl"), model="a-model", file="scenarios/08.json"
    )
    assert (scripted.scenario, scripted.file, scripted.session, scripted.model) == (
        "08-scripted",
        "scenarios/08.json",
        Path("rollout.jsonl"),
        "a-model",
    )
    assert scripted.agent_texts == ("Done.",)
    assert scripted.other_texts == ("Read the notes.",)
    assert scripted.reasoning == ("read it first",)
    (call,) = scripted.calls
    # The script does not name the tool: each release has its own name for its shell.
    assert (call.name, call.argument_text, call.result_is_error) == (None, "cat notes.txt", False)
    assert (scripted.prompt_tokens, scripted.completion_tokens, scripted.cached_tokens) == (
        110,
        6,
        70,
    )


def test_the_committed_scenarios_say_what_each_command_prints() -> None:
    commands = [
        output
        for scenario in load_scenarios()
        for turn in scenario.turns
        for response in turn.responses
        for output in response.outputs
        if output.kind == "shell"
    ]
    assert commands
    assert all(command.result_holds for command in commands)
    assert [command.text for command in commands if command.result_is_error] == ["cat missing.txt"]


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
    elif change == "a result described on a message":
        document["turns"][0]["responses"][1]["output"] = [{"message": "Done.", "result_holds": "x"}]
    elif change == "a default model flag that is not a boolean":
        document["release_default_model"] = "yes"
    elif change == "a default model and a configured one":
        document["release_default_model"] = True
        document["config"] = {"model": "a-model"}
    elif change == "a feature that is not a boolean":
        document["features"] = {"rollout_image_blobs": "yes"}
    elif change == "a feature key that is not bare":
        document["features"] = {"a.b]\nmodel": True}
    elif change == "features that are a list":
        document["features"] = ["rollout_image_blobs"]
    elif change == "an image outside the project":
        document["images"] = {"../swatch.png": "bWFkZSB1cA=="}
    elif change == "an image named like a flag":
        document["images"] = {"--model": "bWFkZSB1cA=="}
    elif change == "an image that is not base64":
        document["images"] = {"swatch.png": "not base64!"}
    elif change == "an image with no bytes":
        document["images"] = {"swatch.png": ""}
    elif change == "must-hold names that are not a list":
        document["lines_must_hold"] = "images"
    elif change == "a must-hold name that is not text":
        document["lines_must_hold"] = ["images", 3]
    elif change == "a failed flag that is not a boolean":
        _first_response(document)["output"] = [{"shell": "ls", "result_is_error": "yes"}]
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
        ("a result described on a message", "only a `shell` entry has a result to describe"),
        ("a failed flag that is not a boolean", "`result_is_error` true or false"),
        ("a default model flag that is not a boolean", "`release_default_model` must be true"),
        ("a default model and a configured one", "`config.model` names one"),
        ("a feature that is not a boolean", "`features.rollout_image_blobs` must be a feature key"),
        ("a feature key that is not bare", "must be a feature key (a-z, 0-9, _)"),
        ("features that are a list", "`features` must be an object"),
        ("an image outside the project", "`../swatch.png`, which is not a path inside the project"),
        ("an image named like a flag", "`--model`, which the CLI would read as a flag"),
        ("an image that is not base64", "`images.swatch.png` is not base64"),
        ("an image with no bytes", "`images.swatch.png` must be the file's bytes in base64"),
        ("must-hold names that are not a list", "`lines_must_hold` must be a list of member names"),
        ("a must-hold name that is not text", "`lines_must_hold` must be a list of member names"),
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


def test_a_default_model_scenario_runs_with_no_model_in_its_config(tmp_path: Path) -> None:
    document = {**_valid(), "release_default_model": True}
    path = tmp_path / "09-default.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    scenario = load_scenario(path)
    assert scenario.release_default_model is True
    text = config_toml(
        scenario,
        provider="stand-in",
        base_url="http://127.0.0.1:4010/v1",
        key_variable="A_KEY_VARIABLE",
        sandbox=SANDBOX_FULL_ACCESS,
    )
    config = tomllib.loads(text)
    assert "model" not in config
    assert config["model_provider"] == "stand-in"
    scripted = scripted_session(
        scenario, Path("rollout.jsonl"), model="the-model-asked-for", file="scenarios/09.json"
    )
    assert scripted.model == "the-model-asked-for"


def test_a_scenarios_features_join_the_features_table_and_its_images_the_first_command(
    tmp_path: Path,
) -> None:
    document = {
        **_valid(),
        "features": {"rollout_image_blobs": True, "another_one": False},
        "images": {"shots/swatch.png": "bWFkZSB1cA=="},
    }
    path = tmp_path / "09-images.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    scenario = load_scenario(path)
    assert scenario.images == {"shots/swatch.png": b"made up"}
    text = config_toml(
        scenario,
        provider="stand-in",
        base_url="http://127.0.0.1:4010/v1",
        key_variable="A_KEY_VARIABLE",
        sandbox=SANDBOX_FULL_ACCESS,
    )
    assert tomllib.loads(text)["features"] == {
        "plugins": False,
        "rollout_image_blobs": True,
        "another_one": False,
    }
    # `--image` takes every argument after it, so the prompt comes first, and a resumed
    # turn attaches nothing.
    first = _turn_command("codex", "the prompt", first=True, images=tuple(scenario.images))
    assert first[-3:] == ["the prompt", "--image", "shots/swatch.png"]
    assert _turn_command("codex", "the prompt", first=True)[-1] == "the prompt"
    later = _turn_command("codex", "the prompt", first=False, images=tuple(scenario.images))
    assert later[-3:] == ["resume", "--last", "the prompt"]


def test_the_committed_scenarios_sit_where_the_design_puts_them() -> None:
    assert SCENARIO_DIR.parts[-3:] == ("conformance", "scenarios", "codex")

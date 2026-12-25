# SPDX-License-Identifier: Apache-2.0

"""The live Codex source, driven with a fake ``codex`` executable the tests write.

No real CLI, no network and no model: the fake is a small script that does
what the recorder relies on the real one doing. It reads the provider out of
``$CODEX_HOME/config.toml``, calls the provider's ``/responses`` endpoint
until a response holds no tool call, runs the commands it is answered with,
and writes a rollout under ``$CODEX_HOME/sessions`` that holds the exchange:
the prompt, every response item, the token counts the endpoint reported and
each command's output. Each planted failure is one way it can misbehave,
and each has to come back as a ``not-run`` with its own reason.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import time
import tomllib
from pathlib import Path
from typing import Any

import pytest
from conformance_helpers import make_options

from atif_conformance.live_codex.recorder import MODEL
from atif_conformance.live_codex.scenarios import ModelResponse, Output, load_scenarios
from atif_conformance.live_codex.standin import StandIn
from atif_conformance.model import NotRun, SessionSet, Status
from atif_conformance.report import EXIT_NOT_RUN, EXIT_PASS
from atif_conformance.runner import run
from atif_conformance.sources import live_codex
from atif_converter.domain.agents import AgentSource

_VERSION = "0.175.0"

_FAKE_CODEX = r'''#!{python}
"""A stand-in for the codex CLI, written by a test. MODE picks how it misbehaves."""
import json
import os
import pathlib
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request

VERSION = {version!r}
MODE = {mode!r}
# The model this "release" runs as when its config names none.
DEFAULT_MODEL = "a-model-no-table-prices" if MODE == "unpriced-default" else "gpt-5.1"
arguments = sys.argv[1:]

if arguments == ["--version"]:
    if MODE == "bad-version":
        print("codex-cli (unknown build)")
        sys.exit(0)
    print(f"codex-cli {{VERSION}}")
    sys.exit(0)

assert arguments[:2] == ["exec", "--skip-git-repo-check"], arguments
# `--image` takes every argument after it, as the real CLI's does.
IMAGES = []
if "--image" in arguments:
    IMAGES = arguments[arguments.index("--image") + 1:]
    arguments = arguments[:arguments.index("--image")]
    assert IMAGES and all(pathlib.Path(name).is_file() for name in IMAGES), IMAGES
resume = arguments[2:4] == ["resume", "--last"]
home = pathlib.Path(os.environ["CODEX_HOME"])
config = tomllib.loads((home / "config.toml").read_text())
provider = config["model_providers"][config["model_provider"]]
key = os.environ[provider["env_key"]]
MODEL = config.get("model", DEFAULT_MODEL)
# The model the rollout names: a release that writes another name than the one it asked for.
WRITTEN_MODEL = "a-name-it-never-asked-for" if MODE == "misnames-default" else MODEL
with open("seen-environment.jsonl", "a") as seen:
    seen.write(json.dumps(dict(os.environ)) + "\n")

if MODE == "exit":
    print("warning: something minor", file=sys.stderr)
    print("error: the provider turned the request down", file=sys.stderr)
    sys.exit(7)
if MODE == "hang":
    time.sleep(600)
if MODE == "hang-in-child":
    # The shape of the real CLI: a launcher that starts the binary and waits for it.
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(600)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    pathlib.Path("child.pid").write_text(str(child.pid))
    child.wait()


def fetch(url):
    try:
        with urllib.request.urlopen(url, timeout=20) as response:
            response.read()
    except (urllib.error.URLError, OSError):
        pass


if MODE == "phone-home":
    fetch("https://telemetry.invalid/v1/events")
    fetch("http://telemetry.invalid/ping")
if MODE == "side-call":
    fetch(provider["base_url"] + "/models?client_version=" + VERSION)

TOOLS = [] if MODE == "no-shell-tool" else [{{"type": "function", "name": "exec_command"}}]


def call(history):
    request = urllib.request.Request(
        provider["base_url"] + "/responses",
        data=json.dumps(
            {{
                **({{}} if MODE == "unnamed-model" else {{"model": MODEL}}),
                "input": history,
                "stream": True,
                "tools": TOOLS,
            }}
        ).encode(),
        headers={{"content-type": "application/json", "authorization": f"Bearer {{key}}"}},
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            text = response.read().decode()
    except urllib.error.HTTPError as error:
        print(f"error: unexpected status {{error.code}}", file=sys.stderr)
        sys.exit(1)
    items, usage = [], {{}}
    for line in text.splitlines():
        if line.startswith("data: "):
            event = json.loads(line[len("data: "):])
            if event["type"] == "response.output_item.done":
                items.append(event["item"])
            if event["type"] == "response.completed":
                usage = event["response"]["usage"]
    return items, usage


day = home / "sessions" / "2026" / "01" / "01"
written = sorted(day.glob("rollout-*.jsonl")) if day.is_dir() else []
records = []


def note(kind, payload, **beside):
    """Queue one rollout record, stamped a second after the one before it."""
    second = len(written) * 600 + sum(1 for _ in records) + (300 if resume else 0)
    stamp = f"2026-01-01T{{second // 3600:02d}}:{{second // 60 % 60:02d}}:{{second % 60:02d}}.000Z"
    records.append({{"timestamp": stamp, "type": kind, "payload": payload, **beside}})


def note_response(items, usage):
    """Queue what the real CLI writes for one model response: its items, then the token count."""
    for item in items:
        # Members of a response item the real CLI does not write into a rollout.
        wire_only = ("status", "content") if item["type"] == "reasoning" else ("status",)
        kept = {{key: value for key, value in item.items() if key not in wire_only}}
        if MODE == "renames-text" and kept["type"] == "message":
            kept["content"] = [
                {{"type": block["type"], "value": block["text"]}} for block in kept["content"]
            ]
        note("response_item", kept)
    last = {{
        "input_tokens": usage["input_tokens"],
        "cached_input_tokens": usage["input_tokens_details"]["cached_tokens"],
        "output_tokens": usage["output_tokens"],
        "reasoning_output_tokens": usage["output_tokens_details"]["reasoning_tokens"],
        "total_tokens": usage["total_tokens"],
    }}
    for name, count in last.items():
        TOTAL[name] = TOTAL.get(name, 0) + count
    info = {{"total_token_usage": dict(TOTAL), "last_token_usage": last}}
    note("event_msg", {{"type": "token_count", "info": {{**info, "model_context_window": 258400}}}})


def run_command(item):
    """Run the command a function call names, the way the real CLI's shell tool reports it."""
    command = json.loads(item["arguments"])["cmd"]
    done = subprocess.run(command, shell=True, capture_output=True, text=True)
    output = {{"output": done.stdout + done.stderr, "metadata": {{"exit_code": done.returncode}}}}
    return {{"type": "function_call_output", "call_id": item["call_id"], "output": json.dumps(output)}}


TOTAL = {{}}
turn = f"turn-{{len(written)}}-{{int(resume)}}"
if not resume:
    number = len(written) + 1
    session = f"00000000-0000-7000-8000-{{number:012d}}"
    meta = {{"id": session, "timestamp": "2026-01-01T00:00:00.000Z", "cwd": os.getcwd()}}
    meta.update(originator="codex_exec", cli_version=VERSION, source="exec")
    note("session_meta", {{**meta, "model_provider": config["model_provider"]}})
note("event_msg", {{"type": "task_started", "turn_id": turn}})
note("turn_context", {{"turn_id": turn, "cwd": os.getcwd(), "model": WRITTEN_MODEL}})
prompt = {{"type": "message", "role": "user"}}
prompt["content"] = [{{"type": "input_text", "text": arguments[-1]}}]
# A made-up picture: what this "release" leaves in the record for an image it stored elsewhere.
STAND_IN = "data:image/png;base64,bWFkZSB1cA=="
STORES_IMAGES = config["features"].get("rollout_image_blobs") and MODE != "inline-images"
beside = {{}}
if IMAGES and not resume:
    shown = STAND_IN if STORES_IMAGES else "data:image/png;base64,aW5saW5l"
    prompt["content"] = [
        *({{"type": "input_image", "image_url": shown, "detail": "high"}} for _ in IMAGES),
        *prompt["content"],
    ]
    if STORES_IMAGES:
        beside["images"] = [
            {{
                "pointer": f"/payload/content/{{at}}/image_url",
                "digest": f"{{at:064x}}",
                "prefix": "data:image/png;base64,",
                "dimensions": [8, 8],
            }}
            for at in range(len(IMAGES))
        ]
note("response_item", prompt, **beside)

history = [{{"type": "message", "role": "user", "content": arguments[-1]}}]
limit = config.get("model_auto_compact_token_limit")
while MODE != "silent":
    items, usage = call(history)
    history += items
    note_response(items, usage)
    calls = [item for item in items if item["type"] in ("function_call", "local_shell_call")]
    if not calls:
        break
    outputs = [run_command(item) for item in calls]
    history += outputs
    for output in outputs:
        note("response_item", output)
    if limit and usage["total_tokens"] > limit:
        # What the real CLI does past its compaction limit: one more call, for a summary,
        # which replaces the history.
        items, usage = call(history)
        note_response(items, usage)
        summary = items[-1]["content"][0]["text"]
        note("compacted", {{"message": summary, "replacement_history": []}})
        note("event_msg", {{"type": "context_compacted"}})
        history = [{{"type": "message", "role": "user", "content": summary}}]
if MODE == "extra-call":
    call(history)
note("event_msg", {{"type": "task_complete", "turn_id": turn, "last_agent_message": None}})

if MODE != "no-session":
    day.mkdir(parents=True, exist_ok=True)
    if resume:
        target = written[-1]
    else:
        target = day / f"rollout-2026-01-01T00-00-{{number:02d}}-{{session}}.jsonl"
    with target.open("a") as rollout:
        rollout.writelines(json.dumps(record) + "\n" for record in records)
'''


def _fake_codex(directory: Path, mode: str = "ok", version: str = _VERSION) -> str:
    """Write the fake CLI into ``directory`` and return its path."""
    directory.mkdir(parents=True, exist_ok=True)
    binary = directory / "codex"
    binary.write_text(
        _FAKE_CODEX.format(python=sys.executable, version=version, mode=mode),
        encoding="utf-8",
    )
    binary.chmod(0o755)
    return str(binary)


_TEXT_SCENARIO: dict[str, Any] = {
    "summary": "One prompt, one message.",
    "turns": [{"prompt": "Say hello.", "responses": [{"output": [{"message": "Hello."}]}]}],
}
_IMAGE_SCENARIO: dict[str, Any] = {
    **_TEXT_SCENARIO,
    "summary": "One prompt with an image, kept outside the rollout.",
    "features": {"rollout_image_blobs": True},
    "images": {"swatch.png": "bWFkZSB1cA=="},
    "lines_must_hold": ["images"],
}
_SHELL_SCENARIO: dict[str, Any] = {
    "summary": "One command and the answer.",
    "sandbox": "danger-full-access",
    "turns": [
        {
            "prompt": "List the directory.",
            "responses": [
                {"output": [{"shell": "ls"}]},
                {"output": [{"message": "It is empty."}]},
            ],
        }
    ],
}


def _scenario_dir(tmp_path: Path, *scenarios: dict[str, Any]) -> Path:
    directory = tmp_path / "scenarios"
    directory.mkdir()
    for number, scenario in enumerate(scenarios or (_TEXT_SCENARIO,), start=1):
        (directory / f"{number:02d}-case.json").write_text(json.dumps(scenario), encoding="utf-8")
    return directory


def _environ(**extra: str) -> dict[str, str]:
    return {"PATH": os.environ.get("PATH", os.defpath), **extra}


def _collect(
    tmp_path: Path,
    mode: str = "ok",
    *scenarios: dict[str, Any],
    timeout: float = 30.0,
    environ: dict[str, str] | None = None,
    **options: Any,
) -> SessionSet | NotRun:
    return live_codex.collect(
        make_options(tmp_path / "work", codex_bin=_fake_codex(tmp_path / "bin", mode), **options),
        scenario_dir=_scenario_dir(tmp_path, *scenarios),
        environ=_environ() if environ is None else environ,
        timeout=timeout,
    )


def _set(outcome: SessionSet | NotRun | None) -> SessionSet:
    assert isinstance(outcome, SessionSet), outcome
    return outcome


def _not_run(outcome: SessionSet | NotRun | None) -> NotRun:
    assert isinstance(outcome, NotRun), outcome
    return outcome


def _request_log(tmp_path: Path) -> list[dict[str, Any]]:
    log = tmp_path / "work" / "live" / "codex" / "requests.jsonl"
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def _seen_environments(tmp_path: Path) -> list[dict[str, str]]:
    seen = tmp_path / "work" / "live" / "codex" / "project" / "seen-environment.jsonl"
    return [json.loads(line) for line in seen.read_text(encoding="utf-8").splitlines()]


def test_the_source_is_registered_as_a_live_codex_source_that_needs_the_machine() -> None:
    source = live_codex.SOURCE
    assert (source.name, source.agent, source.offline) == ("live", AgentSource.CODEX, False)


def test_no_binary_is_not_run_and_says_how_to_get_one(tmp_path: Path) -> None:
    empty = tmp_path / "empty-path"
    empty.mkdir()
    outcome = _not_run(
        live_codex.collect(make_options(tmp_path / "work"), environ={"PATH": str(empty)})
    )
    assert "no `codex` on the path" in outcome.reason
    assert "npm install -g @openai/codex" in outcome.reason
    assert "--codex-bin" in outcome.reason
    assert not (tmp_path / "work" / "live").exists(), "nothing is built for a CLI that is absent"


def test_the_binary_is_found_on_the_path_when_none_is_named(tmp_path: Path) -> None:
    binary = Path(_fake_codex(tmp_path / "bin"))
    found = _set(
        live_codex.collect(
            make_options(tmp_path / "work"),
            scenario_dir=_scenario_dir(tmp_path),
            environ={"PATH": f"{binary.parent}{os.pathsep}{os.environ.get('PATH', os.defpath)}"},
        )
    )
    assert found.version == _VERSION


def test_another_version_than_the_one_asked_for_is_not_run_and_names_both(tmp_path: Path) -> None:
    outcome = _not_run(_collect(tmp_path, expected_versions={"codex": "0.176.0"}))
    assert f"reports version {_VERSION}" in outcome.reason
    assert "asked to test 0.176.0" in outcome.reason
    assert "@openai/codex@0.176.0" in outcome.reason
    sessions = tmp_path / "work" / "live" / "codex" / "codex-home" / "sessions"
    assert not sessions.exists(), "a CLI at the wrong version is never driven"


def test_the_version_asked_for_is_the_version_handed_over(tmp_path: Path) -> None:
    found = _set(_collect(tmp_path, expected_versions={"codex": _VERSION}))
    assert found.version == _VERSION


def test_a_healthy_cli_records_one_rollout_per_scenario_through_the_stand_in(
    tmp_path: Path,
) -> None:
    found = _set(_collect(tmp_path, "ok", _TEXT_SCENARIO, _SHELL_SCENARIO))
    root = tmp_path / "work" / "live" / "codex" / "codex-home" / "sessions"
    assert (found.agent, found.source, found.root) == (AgentSource.CODEX, "live", root)
    assert len(found.sessions) == 2
    assert all(session.name.startswith("rollout-") for session in found.sessions)
    assert "recorded by codex 0.175.0 through 2 scenario(s) (01-case, 02-case)" in found.description
    assert "the local stand-in, which answered 3 model call(s)" in found.description
    assert "refused" not in found.description
    log = _request_log(tmp_path)
    assert [(entry["kind"], entry["status"]) for entry in log] == [("model", 200)] * 3
    assert [entry["turn"] for entry in log] == [
        "scenario 01-case, turn 1",
        "scenario 02-case, turn 1",
        "scenario 02-case, turn 1",
    ]


def test_the_cli_sees_a_throwaway_home_the_stand_in_and_nothing_of_the_callers(
    tmp_path: Path,
) -> None:
    caller = _environ(
        HOME=str(tmp_path / "developer-home"),
        CODEX_HOME=str(tmp_path / "developer-home" / ".codex"),
        OPENAI_API_KEY="a-key-the-cli-must-never-see",
        HTTPS_PROXY="http://proxy.invalid:3128",
        LANG="C.UTF-8",
    )
    _set(_collect(tmp_path, environ=caller))
    tree = tmp_path / "work" / "live" / "codex"
    (seen,) = _seen_environments(tmp_path)
    assert seen["HOME"] == str(tree / "home")
    assert seen["CODEX_HOME"] == str(tree / "codex-home")
    assert seen["LANG"] == "C.UTF-8"
    assert "OPENAI_API_KEY" not in seen
    assert "a-key-the-cli-must-never-see" not in json.dumps(seen)
    proxies = {seen[name] for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "https_proxy")}
    assert len(proxies) == 1, "every proxy variable points at the one stand-in"
    assert proxies.pop().startswith("http://127.0.0.1:")
    assert seen["NO_PROXY"] == seen["no_proxy"] == "127.0.0.1,localhost"
    assert not (tmp_path / "developer-home").exists()

    config = tomllib.loads((tree / "codex-home" / "config.toml").read_text(encoding="utf-8"))
    provider = config["model_providers"][config["model_provider"]]
    assert provider["base_url"] == seen["HTTPS_PROXY"] + "/v1"
    assert provider["wire_api"] == "responses"
    assert seen[provider["env_key"]] == "not-a-credential"
    assert config["model"] == MODEL
    assert config["approval_policy"] == "never"
    assert config["analytics"] == {"enabled": False}
    assert config["features"] == {"plugins": False}


def test_nothing_is_written_under_the_developers_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "developer-home"
    (home / ".codex" / "sessions").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    before = sorted(home.rglob("*"))
    _set(_collect(tmp_path, environ=dict(os.environ)))
    assert sorted(home.rglob("*")) == before


def test_a_second_recording_in_the_same_working_directory_starts_from_an_empty_tree(
    tmp_path: Path,
) -> None:
    binary = _fake_codex(tmp_path / "bin")
    scenarios = _scenario_dir(tmp_path)
    options = make_options(tmp_path / "work", codex_bin=binary)
    for _attempt in range(2):
        found = _set(live_codex.collect(options, scenario_dir=scenarios, environ=_environ()))
        assert len(found.sessions) == 1


@pytest.mark.parametrize(
    ("mode", "scenario", "reason", "fix_file"),
    [
        (
            "exit",
            _TEXT_SCENARIO,
            (
                "`codex exec` exited 7; its last line on stderr: error: the provider turned the "
                "request down"
            ),
            "conformance/atif_conformance/live_codex/recorder.py",
        ),
        (
            "no-session",
            _TEXT_SCENARIO,
            "exited 0 and wrote no rollout file",
            "conformance/atif_conformance/live_codex/recorder.py",
        ),
        (
            "silent",
            _TEXT_SCENARIO,
            "the CLI made 0 of the 1 scripted model call(s)",
            "conformance/scenarios/codex",
        ),
        (
            "extra-call",
            _TEXT_SCENARIO,
            "a model call arrived with no scripted response left",
            "conformance/scenarios/codex",
        ),
        (
            "inline-images",
            _IMAGE_SCENARIO,
            "which the scenario lists under `lines_must_hold`",
            "conformance/scenarios/codex",
        ),
        (
            "no-shell-tool",
            _SHELL_SCENARIO,
            "the request offers no shell tool the stand-in can call (offered: none;",
            "conformance/atif_conformance/live_codex/standin.py",
        ),
        (
            "unnamed-model",
            {**_TEXT_SCENARIO, "release_default_model": True},
            "its model call(s) asked for none where one model name was expected",
            "conformance/atif_conformance/live_codex/standin.py",
        ),
    ],
)
def test_a_cli_that_does_not_follow_the_script_is_not_run_with_the_reason(
    tmp_path: Path, mode: str, scenario: dict[str, Any], reason: str, fix_file: str
) -> None:
    outcome = _not_run(_collect(tmp_path, mode, scenario))
    assert outcome.reason.startswith(f"codex {_VERSION} could not be driven through the scenarios")
    assert "scenario 01-case" in outcome.reason
    assert reason in outcome.reason
    assert str(tmp_path / "work" / "live" / "codex") in outcome.reason, "where the output is kept"
    assert [fix.file for fix in outcome.fix_here] == [fix_file]


def test_a_scenario_that_turns_the_image_store_on_records_a_line_that_lists_the_image(
    tmp_path: Path,
) -> None:
    found = _set(_collect(tmp_path, "ok", _IMAGE_SCENARIO))
    (rollout,) = found.sessions
    records = [json.loads(line) for line in rollout.read_text(encoding="utf-8").splitlines()]
    (listing,) = [record["images"] for record in records if "images" in record]
    assert [sorted(image) for image in listing] == [["digest", "dimensions", "pointer", "prefix"]]
    project = tmp_path / "work" / "live" / "codex" / "project"
    assert (project / "swatch.png").read_bytes() == b"made up"
    config = tomllib.loads(
        (tmp_path / "work" / "live" / "codex" / "codex-home" / "config.toml").read_text("utf-8")
    )
    assert config["features"] == {"plugins": False, "rollout_image_blobs": True}


def test_a_cli_that_outlives_its_time_is_stopped_and_not_run(tmp_path: Path) -> None:
    started = time.monotonic()
    outcome = _not_run(_collect(tmp_path, "hang", timeout=1.0))
    assert time.monotonic() - started < 30, "the hung process was stopped, not waited for"
    assert "scenario 01-case, turn 1: `codex exec` did not finish in 1 seconds" in outcome.reason


def _running(pid: int) -> bool:
    """Whether a process is still running; one that was stopped and not yet reaped is not."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        state = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return True
    return state != "Z"


def test_a_stopped_cli_takes_the_process_it_started_with_it(tmp_path: Path) -> None:
    outcome = _not_run(_collect(tmp_path, "hang-in-child", timeout=3.0))
    assert "did not finish in 3 seconds and was stopped" in outcome.reason
    child = tmp_path / "work" / "live" / "codex" / "project" / "child.pid"
    pid = int(child.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 10
    while _running(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    outlived = _running(pid)
    if outlived:
        os.kill(pid, signal.SIGKILL)
    assert not outlived, "the binary a launcher started outlived the launcher"


def test_a_binary_that_reports_no_version_is_not_run(tmp_path: Path) -> None:
    outcome = _not_run(_collect(tmp_path, "bad-version"))
    assert "--version` exited 0 and printed no version" in outcome.reason


def test_a_binary_that_cannot_be_started_is_not_run(tmp_path: Path) -> None:
    missing = str(tmp_path / "nowhere" / "codex")
    outcome = _not_run(
        live_codex.collect(
            make_options(tmp_path / "work", codex_bin=missing),
            scenario_dir=_scenario_dir(tmp_path),
            environ=_environ(),
        )
    )
    assert f"`{missing} --version` could not be started" in outcome.reason


def test_a_scenario_file_that_cannot_be_run_is_not_run_and_names_the_file(tmp_path: Path) -> None:
    outcome = _not_run(_collect(tmp_path, "ok", {"summary": "No turns."}))
    assert "01-case.json" in outcome.reason
    assert "`turns`" in outcome.reason
    assert [fix.file for fix in outcome.fix_here] == ["conformance/scenarios/codex"]


def test_calls_to_other_hosts_are_refused_and_named_beside_the_sessions(tmp_path: Path) -> None:
    found = _set(_collect(tmp_path, "phone-home"))
    assert (
        "refused 2 call(s) to other hosts "
        "(telemetry.invalid:443, http://telemetry.invalid/ping)" in found.description
    )
    outbound = [entry for entry in _request_log(tmp_path) if entry["kind"] == "outbound"]
    assert [(entry["method"], entry["status"]) for entry in outbound] == [
        ("CONNECT", 403),
        ("GET", 403),
    ]


def test_a_path_the_stand_in_does_not_serve_is_named_beside_the_sessions(tmp_path: Path) -> None:
    found = _set(_collect(tmp_path, "side-call"))
    assert "1 other path(s) were asked for and not served" in found.description
    assert f"GET /v1/models?client_version={_VERSION}" in found.description


def test_a_real_model_run_without_a_key_is_not_run(tmp_path: Path) -> None:
    outcome = _not_run(_collect(tmp_path, real_model=True))
    assert "--real-model needs OPENAI_API_KEY" in outcome.reason
    assert not (tmp_path / "work" / "live").exists()


def test_a_real_model_run_uses_the_callers_key_and_base_url_and_no_stand_in(
    tmp_path: Path,
) -> None:
    # The "real" endpoint here is a server the test owns: what is checked is where the CLI
    # is pointed and what it is given, never a real model.
    with StandIn() as endpoint:
        endpoint.script("the caller's endpoint", [ModelResponse((Output("message", "Hello."),))])
        caller = _environ(
            OPENAI_API_KEY="the-callers-own-key",
            OPENAI_BASE_URL=endpoint.base_url,
            NO_PROXY="127.0.0.1",
        )
        found = _set(_collect(tmp_path, "ok", _TEXT_SCENARIO, environ=caller, real_model=True))
        assert len(endpoint.requests("model")) == 1
    assert found.description.endswith("against the real model")
    (seen,) = _seen_environments(tmp_path)
    assert seen["OPENAI_API_KEY"] == "the-callers-own-key"
    assert seen["NO_PROXY"] == "127.0.0.1"
    assert "HTTPS_PROXY" not in seen
    assert "CONFORMANCE_STAND_IN_API_KEY" not in seen
    tree = tmp_path / "work" / "live" / "codex"
    assert not (tree / "requests.jsonl").exists(), "no stand-in ran, so there is no log of one"
    config = tomllib.loads((tree / "codex-home" / "config.toml").read_text(encoding="utf-8"))
    provider = config["model_providers"][config["model_provider"]]
    assert (provider["base_url"], provider["env_key"]) == (endpoint.base_url, "OPENAI_API_KEY")


def test_a_real_model_never_runs_a_command_outside_the_read_only_sandbox(tmp_path: Path) -> None:
    with StandIn() as endpoint:
        endpoint.script(
            "the caller's endpoint",
            [
                ModelResponse((Output("shell", "ls"),)),
                ModelResponse((Output("message", "It is empty."),)),
            ],
        )
        caller = _environ(OPENAI_API_KEY="the-callers-own-key", OPENAI_BASE_URL=endpoint.base_url)
        _set(_collect(tmp_path, "ok", _SHELL_SCENARIO, environ=caller, real_model=True))
    config_path = tmp_path / "work" / "live" / "codex" / "codex-home" / "config.toml"
    config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    assert _SHELL_SCENARIO["sandbox"] == "danger-full-access"
    assert config["sandbox_mode"] == "read-only"


def test_the_committed_scenarios_record_and_their_rows_run_over_the_live_source(
    tmp_path: Path,
) -> None:
    scenarios = load_scenarios()
    options = make_options(
        tmp_path / "work",
        agents=(AgentSource.CODEX,),
        sources=("live",),
        legs=("shapes", "convert"),
        codex_bin=_fake_codex(tmp_path / "bin"),
    )
    report = run(options)
    assert report.exit_code == EXIT_PASS, report.to_markdown()
    (session_set,) = report.session_sets
    assert (session_set.source, session_set.version) == ("live", _VERSION)
    assert len(session_set.sessions) == len(scenarios)
    scripted = sum(scenario.model_calls for scenario in scenarios)
    assert f"answered {scripted} model call(s)" in session_set.description
    assert {result.source for result in report.results} == {"live"}
    assert {result.version for result in report.results} == {_VERSION}
    assert {result.check for result in report.results} >= {"record-types", "convert", "validate"}
    # The rollouts hold what the scenarios scripted, and the trajectories carry it.
    assert [entry.scenario for entry in session_set.scripted] == [s.name for s in scenarios]
    values = next(result for result in report.results if result.check == "values")
    assert values.status is Status.PASS
    assert f"each of the {len(scenarios)} scripted session(s) carries" in values.evidence[0]


def test_the_set_says_what_each_rollout_must_hold(tmp_path: Path) -> None:
    session_set = _set(
        live_codex.collect(
            make_options(tmp_path / "work", codex_bin=_fake_codex(tmp_path / "bin")),
            environ=_environ(),
            timeout=30.0,
        )
    )
    by_name = {entry.scenario: entry for entry in session_set.scripted}
    assert {entry.session for entry in session_set.scripted} == set(session_set.sessions)
    # The one scenario that leaves the model to the release scripts the model the CLI asked for.
    assert by_name["07-default-model"].model == "gpt-5.1"
    named = {entry.model for entry in session_set.scripted if entry.scenario != "07-default-model"}
    assert named == {MODEL}
    reasoning = by_name["04-reasoning"]
    assert reasoning.file == "conformance/scenarios/codex/04-reasoning.json"
    assert reasoning.agent_texts == ("notes.txt has one line.",)
    assert reasoning.other_texts == ("Count the lines of notes.txt.",)
    assert len(reasoning.reasoning) == 2
    (call,) = reasoning.calls
    assert (call.name, call.argument_text, call.result_is_error) == (None, "wc -l notes.txt", False)
    assert call.result_holds == "notes.txt"
    # The token counts are the sums of what the scenario's responses report.
    assert (reasoning.prompt_tokens, reasoning.completion_tokens) == (1200 + 1290, 40 + 24)
    assert reasoning.cached_tokens == 1200
    (failing,) = by_name["03-failing-command"].calls
    assert failing.result_is_error is True


def test_a_release_whose_default_model_has_no_price_is_drift_at_the_price(
    tmp_path: Path,
) -> None:
    options = make_options(
        tmp_path / "work",
        agents=(AgentSource.CODEX,),
        sources=("live",),
        legs=("shapes", "convert"),
        codex_bin=_fake_codex(tmp_path / "bin", "unpriced-default"),
    )
    report = run(options)
    drift = {result.check: result for result in report.results if result.status is Status.DRIFT}
    assert set(drift) == {"price"}, report.to_markdown()
    (line,) = drift["price"].evidence
    assert line.startswith("`a-model-no-table-prices` has no price, first in ")
    assert drift["price"].fix_here[0].file.endswith("model_prices.json")
    # The session still carries everything its scenario scripted, the asked-for model included.
    values = next(result for result in report.results if result.check == "values")
    assert values.status is Status.PASS


def test_a_default_model_the_rollout_names_differently_is_drift_at_the_values(
    tmp_path: Path,
) -> None:
    options = make_options(
        tmp_path / "work",
        agents=(AgentSource.CODEX,),
        sources=("live",),
        legs=("shapes", "convert"),
        codex_bin=_fake_codex(tmp_path / "bin", "misnames-default"),
    )
    report = run(options)
    drift = {result.check: result for result in report.results if result.status is Status.DRIFT}
    assert "values" in drift, report.to_markdown()
    evidence = "\n".join(drift["values"].evidence)
    assert "scenario 07-default-model: 1 of 1 agent step(s) do not name the scripted model" in (
        evidence
    )
    assert "`gpt-5.1`" in evidence


def test_the_default_model_scenario_runs_with_no_model_configured(tmp_path: Path) -> None:
    default = {**_TEXT_SCENARIO, "release_default_model": True}
    session_set = _set(_collect(tmp_path, "ok", default, _TEXT_SCENARIO))
    # The config on disk is the last scenario's, which names the recorder's model again.
    config_path = tmp_path / "work" / "live" / "codex" / "codex-home" / "config.toml"
    assert tomllib.loads(config_path.read_text(encoding="utf-8"))["model"] == MODEL
    assert [entry.model for entry in session_set.scripted] == ["gpt-5.1", MODEL]
    # The stand-in's log names the model each call asked for, and nothing else of a body.
    log = _request_log(tmp_path)
    assert [entry["model"] for entry in log] == ["gpt-5.1", MODEL]
    assert {key for entry in log for key in entry} == {
        "turn",
        "method",
        "target",
        "kind",
        "status",
        "note",
        "model",
    }
    models = []
    for rollout in session_set.sessions:
        records = [json.loads(line) for line in rollout.read_text(encoding="utf-8").splitlines()]
        models += [r["payload"]["model"] for r in records if r["type"] == "turn_context"]
    assert sorted(models) == sorted(["gpt-5.1", MODEL])


def test_a_real_model_recording_scripts_nothing(tmp_path: Path) -> None:
    with StandIn() as endpoint:
        endpoint.script("the caller's endpoint", [ModelResponse((Output("message", "Hello."),))])
        caller = _environ(OPENAI_API_KEY="the-callers-own-key", OPENAI_BASE_URL=endpoint.base_url)
        session_set = _set(_collect(tmp_path, "ok", environ=caller, real_model=True))
    assert session_set.scripted == ()


def test_a_cli_that_renames_the_text_of_a_message_is_drift_at_the_keys_and_the_values(
    tmp_path: Path,
) -> None:
    options = make_options(
        tmp_path / "work",
        agents=(AgentSource.CODEX,),
        sources=("live",),
        legs=("shapes", "convert"),
        codex_bin=_fake_codex(tmp_path / "bin", "renames-text"),
    )
    report = run(options)
    drift = {result.check: result for result in report.results if result.status is Status.DRIFT}
    assert set(drift) == {"keys", "values"}, report.to_markdown()
    assert any("`value` on output_text" in line for line in drift["keys"].evidence)
    assert "codex.content_block_keys.output_text" in {fix.where for fix in drift["keys"].fix_here}
    evidence = "\n".join(drift["values"].evidence)
    assert "no agent step carries answer text" in evidence
    assert "scenario 01-text: scripted answer 1 is in no step that should carry it" in evidence
    # The scripted text itself is not what the row prints.
    assert "The project directory holds a short notes file." not in report.to_markdown()
    files = [fix.file for fix in drift["values"].fix_here]
    assert files[0].endswith("domain/v2/codex.py")
    assert "conformance/scenarios/codex/01-text.json" in files


def test_a_failed_recording_is_one_not_run_row_and_never_a_pass(tmp_path: Path) -> None:
    options = make_options(
        tmp_path / "work",
        agents=(AgentSource.CODEX,),
        sources=("live",),
        legs=("shapes", "convert"),
        codex_bin=_fake_codex(tmp_path / "bin", "exit"),
    )
    report = run(options)
    assert report.exit_code == EXIT_NOT_RUN
    row, *legs = report.results
    assert (row.check, row.status, row.source) == ("sessions", Status.NOT_RUN, "live")
    assert "`codex exec` exited 7" in row.evidence[0]
    # Each leg that was left with nothing to check says so, too.
    assert [(leg.check, leg.status) for leg in legs] == [
        ("shapes", Status.NOT_RUN),
        ("convert", Status.NOT_RUN),
    ]

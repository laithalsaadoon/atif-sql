# SPDX-License-Identifier: Apache-2.0

"""`scripts/conformance_release_watch.py` finds pending releases, and never passes on a broken read.

The watch compares `.github/conformance-pins.json` with what Claude Code, Codex, harbor and atif
have published, and `.github/workflows/conformance.yml` runs it daily. Nothing here touches
the network: fetching is injected, and the fixtures under `fixtures/conformance_watch/` are
trimmed copies of the public upstream documents the script reads (the npm registry document,
two release lists, and the two Codex enums at `rust-v0.175.0`, unchanged), with the author
handles in the release notes replaced by one placeholder. The Claude Code changelog is the
exception: its repository grants no license to copy it, so that fixture is synthetic, written
in the changelog's layout to use the same terms.

What must hold, each with its planted defect: a release newer than a pin is reported with the
note lines the term list matches, and the lines an audit found by hand are among them; a
prerelease, a draft and a version outside the followed dist-tag are not pending; a Codex wire
name missing from `known_shapes.json` is exit 4 and names the variant; an enum that moved or
stopped parsing, a pin that is not a published release, a changelog without sections and a
failed fetch are exit 1, never a clean report; and text from upstream notes reaches an issue
only inside a fenced block, where it can notify nobody.

The same script runs the conformance tool on the pending releases in the workflow (`plan`,
`conform`, `issues --conform`), and that half is held here too, with running a command
injected: which releases are picked, that a release which cannot be installed and a tool run
that is not a result are failures and never findings, that a tool report reaches an issue
with its drift rows and their fix-here lines inside a fenced block and its not-run rows with
their reasons, and that the issue's state moves when a tool result changes and holds when
only the evidence of a fresh recording does. One test builds the report with the tool's own
report writer, so the reader here cannot drift from what the tool writes.
"""

from __future__ import annotations

import email.message
import hashlib
import http.client
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import urllib.response
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any, Self, override

import pytest

from atif_conformance.model import FixHere, Options, Point, Result, Status
from atif_conformance.report import Report
from atif_converter.domain.agents import AgentSource
from atif_converter.domain.atif import UPSTREAM_VERSION

if TYPE_CHECKING:
    from collections.abc import Callable

#: Repository root: `packages/atif-cli/tests/` -> three parents up.
ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "conformance_release_watch.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "conformance_watch"
PINS = ROOT / ".github" / "conformance-pins.json"
TERMS = ROOT / ".github" / "conformance-terms.json"
KNOWN_SHAPES = ROOT / "conformance" / "known_shapes.json"
WORKFLOW = ROOT / ".github" / "workflows" / "conformance.yml"

MODELS_PATH = "codex-rs/protocol/src/models.rs"
PAYLOAD_PATH = "codex-rs/history/src/rollout_payload.rs"

RESPONSE_ITEM_WIRE_NAMES = {
    "additional_tools",
    "agent_message",
    "compaction",
    "compaction_trigger",
    "configuration_update",
    "context_compaction",
    "custom_tool_call",
    "custom_tool_call_output",
    "function_call",
    "function_call_output",
    "image_generation_call",
    "local_shell_call",
    "message",
    "reasoning",
    "tool_search_call",
    "tool_search_output",
    "web_search_call",
}
ROLLOUT_WIRE_NAMES = {
    "compacted",
    "dynamic_tools_updated",
    "event_msg",
    "inter_agent_communication",
    "inter_agent_communication_metadata",
    "realtime_item",
    "response_item",
    "retained_context",
    "security_risk_score",
    "session_meta",
    "token_usage_record",
    "turn_context",
    "world_state",
}


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("conformance_release_watch", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["conformance_release_watch"] = module
    spec.loader.exec_module(module)
    return module


watch = _load()


def _fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


#: The PyPI document of the `atif` SDK, and the GitHub release that carries one version's notes.
PYPI_ATIF = "https://pypi.org/pypi/atif/json"
ATIF_NOTES = "https://api.github.com/repos/harbor-framework/atif/releases/tags/python-v2.0.0"


def _routes() -> dict[str, bytes | Exception]:
    """The fixture each upstream URL answers with."""
    raw = "https://raw.githubusercontent.com"
    routes: dict[str, bytes | Exception] = {
        "https://registry.npmjs.org/@anthropic-ai/claude-code": _fixture("npm_packument.json"),
        f"{raw}/anthropics/claude-code/main/CHANGELOG.md": _fixture("claude_code_changelog.txt"),
        "https://api.github.com/repos/openai/codex/releases?per_page=20&page=1": _fixture(
            "codex_releases.json"
        ),
        "https://api.github.com/repos/harbor-framework/harbor/releases?per_page=20&page=1": (
            _fixture("harbor_releases.json")
        ),
        PYPI_ATIF: _fixture("pypi_atif.json"),
        ATIF_NOTES: _fixture("atif_release_2_0_0.json"),
    }
    for tag in ("rust-v0.174.0", "rust-v0.175.0"):
        routes[f"{raw}/openai/codex/{tag}/{MODELS_PATH}"] = _fixture("codex_models.rs")
        routes[f"{raw}/openai/codex/{tag}/{PAYLOAD_PATH}"] = _fixture("codex_rollout_payload.rs")
    return routes


def _fetcher(routes: dict[str, bytes | Exception]) -> Callable[[str], bytes]:
    def fetch(url: str) -> bytes:
        answer = routes.get(url)
        if answer is None:
            message = f"{url}: HTTP 404"
            raise watch.FetchError(message, status=404)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return fetch


def _pins(**versions: str) -> list[Any]:
    """The fixture pins (the tags the fixtures were cut at), with ``versions`` moved."""
    moved: list[Any] = []
    for pin in watch.load_pins(FIXTURES / "pins.json"):
        version = versions.get(pin.key.replace("-", "_"), pin.version)
        tag = pin.tag_prefix + version if pin.kind == "github-releases" else ""
        moved.append(replace(pin, version=version, tag=tag))
    return moved


def _run(
    pins: list[Any],
    routes: dict[str, bytes | Exception] | None = None,
    known_shapes: Any = None,
) -> tuple[dict[str, Any], int]:
    shapes = json.loads(KNOWN_SHAPES.read_text("utf-8")) if known_shapes is None else known_shapes
    reports, code = watch.run_check(
        pins,
        watch.load_terms(FIXTURES / "terms.json"),
        shapes,
        _fetcher(_routes() if routes is None else routes),
    )
    return {report.pin.key: report for report in reports}, code


def _outside_fences(markdown: str) -> str:
    """``markdown`` without its fenced blocks, where GitHub resolves mentions and references."""
    kept: list[str] = []
    fence = ""
    for line in markdown.splitlines():
        opening = re.match(r"(`{3,})", line)
        if not fence and opening is not None:
            fence = opening.group(1)
        elif fence and line == fence:
            fence = ""
        elif not fence:
            kept.append(line)
    assert not fence, "a fenced block never closed"
    return "\n".join(kept)


# --- the data files this repository commits ------------------------------------------------------


def test_the_committed_pins_load_and_name_four_upstreams() -> None:
    pins = {pin.key: pin for pin in watch.load_pins(PINS)}
    assert set(pins) == {"claude-code", "codex", "harbor", "atif"}
    assert (pins["atif"].kind, pins["atif"].package) == ("pypi", "atif")
    assert (pins["atif"].repository, pins["atif"].tag_prefix) == (
        "harbor-framework/atif",
        "python-v",
    )
    assert pins["claude-code"].dist_tag == "latest"
    assert pins["codex"].tag == "rust-v" + pins["codex"].version
    assert [enum.enum for enum in pins["codex"].wire_enums] == ["ResponseItem", "RolloutItemWire"]
    assert all(pin.checklist for pin in pins.values())


def test_the_harbor_pin_is_the_vendored_upstream_version() -> None:
    harbor = next(pin for pin in watch.load_pins(PINS) if pin.key == "harbor")
    assert harbor.version == UPSTREAM_VERSION, (
        "move `harbor` in .github/conformance-pins.json together with UPSTREAM_VERSION"
    )


def test_the_pins_agree_with_what_known_shapes_says_it_was_verified_through() -> None:
    shapes = json.loads(KNOWN_SHAPES.read_text("utf-8"))
    for pin in watch.load_pins(PINS):
        verified = shapes.get(pin.key.replace("-", "_"), {}).get("verified_through")
        if verified is not None:
            assert verified == pin.version, pin.key


def test_every_upstream_has_terms_and_every_watched_enum_has_a_known_shapes_section() -> None:
    terms = watch.load_terms(TERMS)
    shapes = json.loads(KNOWN_SHAPES.read_text("utf-8"))
    for pin in watch.load_pins(PINS):
        assert terms[pin.key].patterns, pin.key
        for enum in pin.wire_enums:
            assert watch.known_names(shapes, enum.section)


def test_the_workflow_runs_the_offline_tests_for_each_file_the_watch_reads() -> None:
    workflow = WORKFLOW.read_text("utf-8")
    for path in (SCRIPT, PINS, TERMS, Path(__file__), FIXTURES):
        relative = path.relative_to(ROOT).as_posix()
        assert path.exists(), relative
        assert f'- "{relative}' in workflow, f"{relative} is not a pull_request path"
    # The allowlist sits in the conformance tool's tree, which is a path as a whole, and
    # every shipped module is on the chain the tool's offline run exercises.
    assert KNOWN_SHAPES.is_relative_to(ROOT / "conformance")
    assert '- "conformance/**"' in workflow
    assert '- "packages/*/src/**"' in workflow


def _jobs() -> dict[str, str]:
    """The text of each job of the workflow, by job id."""
    _, _, jobs = WORKFLOW.read_text("utf-8").partition("\njobs:\n")
    starts = list(re.finditer(r"^  ([a-z][a-z-]*):\n", jobs, flags=re.MULTILINE))
    ends = [*(found.start() for found in starts[1:]), len(jobs)]
    return {
        found.group(1): jobs[found.start() : end] for found, end in zip(starts, ends, strict=True)
    }


def test_no_job_is_named_by_an_expression() -> None:
    # A skipped job is listed under its name as written, so an expression in the name of a
    # job that pull requests skip shows up unexpanded in every pull request's checks.
    names = {
        job: found.group(1)
        for job, text in _jobs().items()
        if (found := re.search(r"^    name: (.+)$", text, flags=re.MULTILINE))
    }
    assert set(names) == set(_jobs()), "every job has a name"
    assert [job for job, name in names.items() if "${{" in name] == []


def _code(job: str) -> str:
    """A job's text without its comment lines."""
    return "\n".join(line for line in job.splitlines() if not line.lstrip().startswith("#"))


def test_a_pull_request_runs_the_offline_tests_and_the_offline_tool_and_nothing_live() -> None:
    jobs = _jobs()
    assert set(jobs) == {"offline-tests", "watch", "conform", "issues"}
    offline = _code(jobs["offline-tests"])
    assert "if: github.event_name == 'pull_request'" in offline
    assert re.search(r"^\s+- run: mise run conformance:test$", offline, flags=re.MULTILINE)
    assert re.search(
        r"^\s+mise run conformance:offline --markdown-out \S+ > /dev/null \|\| code=\$\?$",
        offline,
        flags=re.MULTILINE,
    )
    # Only 0 passes: drift on the fixtures fails the pull request, and so does a check that
    # could not look, which on fixtures means the change stopped a leg from running.
    arms = re.findall(r"^\s+(\S+)\) (.*) ;;$", offline, flags=re.MULTILINE)
    assert [code for code, _ in arms] == ["0", "3", "*"]
    assert [code for code, body in arms if not body.endswith("exit 1")] == ["0"]
    # The tests come first: they install the DuckDB extension the offline engine leg needs.
    assert offline.index("mise run conformance:test") < offline.index(
        "mise run conformance:offline"
    )
    assert "conformance_release_watch.py" not in offline
    assert "GITHUB_TOKEN" not in offline
    # Nothing else runs on a pull request: `watch` is skipped, and the other two need it.
    assert "if: github.event_name != 'pull_request'" in _code(jobs["watch"])


def test_the_job_that_runs_an_upstreams_program_cannot_write_and_is_handed_no_token() -> None:
    jobs = _jobs()
    conform = _code(jobs["conform"])
    assert "needs: watch" in conform
    assert "matrix: ${{ fromJSON(needs.watch.outputs.matrix) }}" in conform
    assert "fail-fast: false" in conform
    assert re.findall(r"^\s+([a-z-]+): (?:read|write)\b", conform, flags=re.MULTILINE) == [
        "contents"
    ]
    assert "contents: read" in conform
    assert "token" not in conform.lower()
    assert "secrets." not in WORKFLOW.read_text("utf-8")
    # The upstream key reaches the shell through the environment, never through a template.
    run_blocks = re.findall(r"run: \|\n((?:\s{10,}.*\n)+)", jobs["conform"])
    assert run_blocks
    assert all("${{" not in block for block in run_blocks)
    assert '--upstream "$UPSTREAM"' in conform
    # The reports are uploaded before the job's color is decided, and under a name the
    # `issues` job's pattern finds.
    assert conform.index("upload-artifact@") < conform.index("exit 1")
    assert "name: conformance-conform-${{ matrix.upstream }}" in conform
    issues = _code(jobs["issues"])
    assert "needs: [watch, conform]" in issues
    assert "pattern: conformance-conform-*" in issues
    assert "--conform conformance-conform" in issues
    # One job can write, and it is not one that fetches an upstream or runs its program.
    writers = [job for job, text in jobs.items() if re.search(r": write\b", _code(text))]
    assert writers == ["issues"]
    assert re.findall(r"conformance_release_watch\.py (\w+)", issues) == ["issues"]
    assert "mise" not in issues


def test_the_conform_job_outlasts_the_longest_the_script_can_take() -> None:
    limit = re.search(
        r"^    timeout-minutes: (\d+)$", _code(_jobs()["conform"]), flags=re.MULTILINE
    )
    assert limit is not None
    longest = max(
        watch.CONFORM_CAP
        * (
            (watch.INSTALL_TIMEOUT * (2 if recipe.setup_script else 1) + watch.VERSION_TIMEOUT)
            * bool(recipe.package)
            + watch.TOOL_TIMEOUT * len(recipe.tasks)
        )
        for recipe in watch.RECIPES.values()
    )
    # A quarter of an hour on top for the checkout and the toolchain. A job that is cut off
    # uploads nothing, and the script's own limits are what leave a manifest behind.
    assert int(limit.group(1)) * 60 >= longest + 15 * 60


def test_every_action_is_pinned_by_commit_and_no_checkout_keeps_its_credentials() -> None:
    workflow = WORKFLOW.read_text("utf-8")
    uses = re.findall(r"uses: (\S+)", workflow)
    assert uses
    assert all(re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", action) for action in uses), uses
    checkouts = sum(1 for action in uses if action.startswith("actions/checkout@"))
    assert checkouts == len(_jobs())
    kept_out = re.findall(r"^\s+persist-credentials: false$", workflow, flags=re.MULTILINE)
    assert len(kept_out) == checkouts


def test_the_watch_job_hands_on_the_plan_as_job_outputs() -> None:
    watch_job = _code(_jobs()["watch"])
    outputs = dict(
        re.findall(
            r"^      ([a-z-]+): \$\{\{ steps\.plan\.outputs\.([a-z-]+) \}\}",
            watch_job,
            flags=re.MULTILINE,
        )
    )
    assert outputs == {
        "conform": "conform",
        "matrix": "matrix",
        **{f"pending-{pin.key}": f"pending-{pin.key}" for pin in watch.load_pins(PINS)},
    }
    assert set(outputs) <= set(
        watch.plan_outputs(
            {"upstreams": [{"key": pin.key, "pending": []} for pin in watch.load_pins(PINS)]},
            watch.CONFORM_CAP,
        )
    )


def test_each_checklist_names_the_tool_run_that_shows_a_fix_took() -> None:
    pins = {pin.key: " ".join(pin.checklist) for pin in watch.load_pins(PINS)}
    assert set(pins) == set(watch.RECIPES)
    for key, recipe in watch.RECIPES.items():
        for task in recipe.tasks:
            assert f"`{task.command()}" in pins[key], (key, task.task)
    assert "`mise run conformance:atif" in pins["harbor"]


@pytest.mark.parametrize(
    ("document", "message"),
    [
        ({"upstreams": {}}, "lists no upstream"),
        ({"upstreams": {"x": {"kind": "ftp", "version": "1.0.0"}}}, "kind is 'ftp'"),
        ({"upstreams": {"x": {"kind": "npm", "version": "1.0"}}}, "not an X.Y.Z version"),
        (
            {
                "upstreams": {
                    "x": {
                        "title": "X",
                        "kind": "github-releases",
                        "version": "1.0.0",
                        "verified_on": "2026-01-01",
                        "checklist": [],
                        "repository": "o/r",
                        "tag_prefix": "v",
                        "tag": "v1.0.1",
                    }
                }
            },
            "tag_prefix plus version is 'v1.0.0'",
        ),
        (
            {
                "upstreams": {
                    "x": {
                        "title": "X",
                        "kind": "github-releases",
                        "version": "1.0.0",
                        "verified_on": "2026-01-01",
                        "checklist": [],
                        "repository": "o/r/../../evil",
                        "tag_prefix": "v",
                        "tag": "v1.0.0",
                    }
                }
            },
            "not a name this script will put in a URL",
        ),
    ],
)
def test_a_malformed_pins_file_is_refused(
    tmp_path: Path, document: dict[str, Any], message: str
) -> None:
    path = tmp_path / "pins.json"
    path.write_text(json.dumps(document), "utf-8")
    with pytest.raises(watch.ConfigError, match=re.escape(message)):
        watch.load_pins(path)


def test_a_terms_file_whose_upstream_names_a_missing_group_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "terms.json"
    path.write_text(json.dumps({"terms": {"a": ["x"]}, "upstreams": {"codex": ["b"]}}), "utf-8")
    with pytest.raises(watch.ConfigError, match="unknown group 'b'"):
        watch.load_terms(path)


# --- versions and terms ---------------------------------------------------------------------------


def test_versions_compare_as_numbers_and_a_prerelease_is_not_a_version() -> None:
    assert watch.parse_version("2.1.99") < watch.parse_version("2.1.337")  # not string order
    assert watch.parse_version("0.176.0-alpha.45") is None
    assert watch.parse_version("v1.2.3") is None


@pytest.mark.parametrize(
    ("term", "line", "expected"),
    [
        ("persist", "Wake idle root threads on persisted agent messages", True),
        ("persist", "PERSIST command completions", True),
        ("token count", "the token_count event", True),
        ("token count", "tokens are counted", False),
        ("transcript", "Fixed `CLAUDE_CODE_TRANSCRIPT_LOCAL_GC` dropping messages", True),
        ("cache", "the memcache client", False),
        ("sub-agent", "background sub agents", True),
        ("rollout", "a staged feature roll-out", False),
    ],
)
def test_a_term_matches_at_the_start_of_a_word_in_any_case(
    term: str, line: str, expected: bool
) -> None:
    assert bool(watch.compile_terms([term]).matches(line)) is expected


#: Upstream, the fixture holding the line, a phrase that identifies the line, and a term that
#: must match it. The Codex and harbor lines are the note lines an audit of the converter
#: against Codex 0.175.0 and harbor picked out by hand as touching the file format. The
#: Claude Code lines are synthetic, one for each kind of line the same audit picked out of
#: its changelog: session file size, what is stored with a request, a trimmed or rewritten
#: transcript, a subagent's usage, and a shared session ID.
AUDITED_LINES = [
    ("claude-code", "claude_code_changelog.txt", "Improved session file size", "session file"),
    ("claude-code", "claude_code_changelog.txt", "stored with every request", "stored with"),
    ("claude-code", "claude_code_changelog.txt", "session files growing by", "session file"),
    ("claude-code", "claude_code_changelog.txt", "when the disk filled up", "transcript"),
    ("claude-code", "claude_code_changelog.txt", "a second process rewrote", "transcript"),
    ("claude-code", "claude_code_changelog.txt", "Unicode paragraph separator", "transcript"),
    ("claude-code", "claude_code_changelog.txt", "a zero token usage", "usage"),
    ("claude-code", "claude_code_changelog.txt", "a zero token usage", "subagent"),
    ("claude-code", "claude_code_changelog.txt", "KEEP_OUTER_SESSION_ID", "session id"),
    ("claude-code", "claude_code_changelog.txt", "shared one ID", "transcript"),
    ("codex", "codex_releases.json", "#62903 Enable concurrent reasoning", "reasoning"),
    ("codex", "codex_releases.json", "#62904 Use automatic reasoning", "reasoning"),
    ("codex", "codex_releases.json", "#62905 Add a reasoning summary", "reasoning"),
    ("codex", "codex_releases.json", "#63312 Wake idle root threads", "persist"),
    ("codex", "codex_releases.json", "#63312 Wake idle root threads", "agent message"),
    ("codex", "codex_releases.json", "#63766 Support structured dynamic", "tool result"),
    ("codex", "codex_releases.json", "#64341 Persist command completions", "persist"),
    ("codex", "codex_releases.json", "#65420 Preserve accepted assistant", "rollout"),
    ("harbor", "harbor_releases.json", "fix(claude-code): report correct cost", "cost"),
    ("harbor", "harbor_releases.json", "fix(codex): report correct cost", "codex"),
    ("harbor", "harbor_releases.json", "emit ATIF trajectory", "atif"),
]

UNRELATED_LINES = [
    ("claude-code", "claude_code_changelog.txt", "Added a `panelMaxWidth` setting"),
    ("claude-code", "claude_code_changelog.txt", "Fixed the status line flickering"),
    ("codex", "codex_releases.json", "#65066 Validate config server policy"),
    ("codex", "codex_releases.json", "Restore Ctrl+C and Ctrl+D"),
    ("harbor", "harbor_releases.json", "add copilot-cli as simulated-user target"),
]


def _fixture_line(name: str, phrase: str) -> str:
    text = _fixture(name).decode("utf-8")
    if name.endswith(".json"):
        text = "\n".join(release["body"] for release in json.loads(text))
    found: list[str] = [line for line in watch.note_lines(text) if phrase in line]
    assert len(found) == 1, f"{phrase!r} identifies {len(found)} lines of {name}"
    return found[0]


@pytest.mark.parametrize(("upstream", "name", "phrase", "term"), AUDITED_LINES)
def test_the_committed_terms_flag_the_lines_an_audit_found_by_hand(
    upstream: str, name: str, phrase: str, term: str
) -> None:
    matched = watch.load_terms(TERMS)[upstream].matches(_fixture_line(name, phrase))
    assert any(found.startswith(term) for found in matched), matched


#: Synthetic Claude Code note lines of two kinds that change what a session converts to
#: with no record changing: a release's new default model, which needs a price, and a new
#: folder under the root the corpus scans. The 2.1.354 notes held one of each, and no
#: transcript term matched either.
OFF_FORMAT_LINES = [
    ("Added Claude Example 9.1 (`claude-example-9-1`), now the default Opus model", "default opus"),
    ("Added Claude Example 9.1, now the default Sonnet model on most plans", "default sonnet"),
    ("Changed the default Haiku for background requests", "default haiku"),
    ("Changed the default model on one provider to Example 9.1", "default model"),
    ("Added saving example files in `example-folder` under `~/.claude/projects`", ".claude/pro"),
]


@pytest.mark.parametrize(("line", "term"), OFF_FORMAT_LINES)
def test_the_committed_terms_flag_a_new_default_model_and_a_new_folder_under_the_session_root(
    line: str, term: str
) -> None:
    matched = watch.load_terms(TERMS)["claude-code"].matches(line)
    assert any(found.startswith(term) for found in matched), matched


@pytest.mark.parametrize(("upstream", "name", "phrase"), UNRELATED_LINES)
def test_the_committed_terms_leave_an_unrelated_line_alone(
    upstream: str, name: str, phrase: str
) -> None:
    assert watch.load_terms(TERMS)[upstream].matches(_fixture_line(name, phrase)) == []


# --- release notes --------------------------------------------------------------------------------


def test_a_changelog_splits_into_one_section_per_version() -> None:
    sections = watch.changelog_sections(_fixture("claude_code_changelog.txt").decode("utf-8"))
    assert list(sections)[:3] == ["2.1.340", "2.1.339", "2.1.337"]
    assert len(watch.note_lines(sections["2.1.340"])) == 3
    assert watch.note_lines(sections["2.1.307"]) == [
        "Fixed subagent transcripts recording a zero token usage for streamed responses"
    ]


def test_a_changelog_heading_may_carry_brackets_a_v_and_a_date() -> None:
    text = "## [v1.2.3] - 2026-01-01\n- one\n## Unreleased\n- skipped\n## 1.2.2\n* two\n"
    assert watch.changelog_sections(text) == {"1.2.3": "- one", "1.2.2": "* two"}


# --- Rust enums -----------------------------------------------------------------------------------


def test_the_response_item_enum_yields_its_seventeen_wire_names() -> None:
    shape = watch.parse_rust_enum(_fixture("codex_models.rs").decode("utf-8"), "ResponseItem")
    assert shape.tag == "type"
    assert set(shape.wire_names()) == RESPONSE_ITEM_WIRE_NAMES
    # `#[serde(other)] Other` is the catch-all for unknown tags, not a name on the wire.
    assert [variant.name for variant in shape.variants if variant.catch_all] == ["Other"]
    assert shape.aliases() == {"compaction_summary": "Compaction"}


def test_the_rollout_wire_enum_yields_its_thirteen_record_types() -> None:
    source = _fixture("codex_rollout_payload.rs").decode("utf-8")
    shape = watch.parse_rust_enum(source, "RolloutItemWire")
    assert shape.tag == "type"
    assert set(shape.wire_names()) == ROLLOUT_WIRE_NAMES


def test_known_shapes_lists_every_wire_name_of_both_enums_at_the_seeded_tag() -> None:
    shapes = json.loads(KNOWN_SHAPES.read_text("utf-8"))
    codex = next(pin for pin in watch.load_pins(PINS) if pin.key == "codex")
    fixtures = {"ResponseItem": "codex_models.rs", "RolloutItemWire": "codex_rollout_payload.rs"}
    for enum in codex.wire_enums:
        shape = watch.parse_rust_enum(_fixture(fixtures[enum.enum]).decode("utf-8"), enum.enum)
        diff = watch.diff_enum(
            shape, watch.known_names(shapes, enum.section), enum=enum, ref="rust-v0.175.0"
        )
        assert diff.wire_names in {13, 17}
        assert diff.unknown == ()
        assert diff.problem == ""


SYNTHETIC_ENUM = r"""
/// A doc comment with a brace { that closes nothing.
#[derive(Debug)]
#[serde(tag = "type", rename_all = "kebab-case")]
pub(crate) enum Sample<'a, T: Clone> {
    // A line comment with a closing brace }
    Plain,
    /* a block comment /* nested */ with } */
    WithFields {
        #[serde(default, skip_serializing_if = "Option::is_none")]
        #[ts(type = "unknown[]")]
        name: Cow<'a, str>,
        open: char = '{',
        text: &'static str = "a } in a string",
        raw: &'static str = r#"a "quoted" } raw string"#,
    },
    Tuple(Box<T>, Vec<[u8; 4]>),
    #[serde(rename = "explicit.name")]
    Renamed,
    #[serde(rename(serialize = "written-name", deserialize = "read-name"))]
    SplitRename {},
    #[serde(alias = "old-name", alias = "older-name")]
    Aliased = 7,
    #[serde(skip)]
    NeverWritten,
    #[serde(other)]
    Unknown
}

pub enum SampleOther { A }
"""


def test_the_reader_handles_the_rust_an_enum_declaration_uses() -> None:
    shape = watch.parse_rust_enum(SYNTHETIC_ENUM, "Sample")
    assert shape.tag == "type"
    assert shape.wire_names() == {
        "plain": "Plain",
        "with-fields": "WithFields",
        "tuple": "Tuple",
        "explicit.name": "Renamed",
        "written-name": "SplitRename",
        "aliased": "Aliased",
    }
    assert shape.aliases() == {
        "read-name": "SplitRename",
        "old-name": "Aliased",
        "older-name": "Aliased",
    }


@pytest.mark.parametrize(
    ("rule", "expected"),
    [
        (None, "HTTPCallOutput"),
        ("lowercase", "httpcalloutput"),
        ("UPPERCASE", "HTTPCALLOUTPUT"),
        ("PascalCase", "HTTPCallOutput"),
        ("camelCase", "hTTPCallOutput"),
        ("snake_case", "h_t_t_p_call_output"),
        ("SCREAMING_SNAKE_CASE", "H_T_T_P_CALL_OUTPUT"),
        ("kebab-case", "h-t-t-p-call-output"),
        ("SCREAMING-KEBAB-CASE", "H-T-T-P-CALL-OUTPUT"),
    ],
)
def test_rename_all_follows_serde_letter_for_letter(rule: str | None, expected: str) -> None:
    attribute = "" if rule is None else f'#[serde(rename_all = "{rule}")]\n'
    shape = watch.parse_rust_enum(f"{attribute}enum E {{ HTTPCallOutput }}", "E")
    assert list(shape.wire_names()) == [expected]


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("struct ResponseItem { a: u8 }", "expected one `enum E`, found 0"),
        ("enum E { A }\n#[cfg(test)]\nenum E { B }", "expected one `enum E`, found 2"),
        ('// enum E { A }\nconst S: &str = "enum E { A }";', "found 0"),
        ("enum E;", "has no body"),
        ("enum E {}", "has no variants"),
        ("enum E { A { x: u8 ", "unbalanced brackets"),
        ("enum E { A, #[serde(untagged)] B }", "variant B is untagged"),
        ('#[serde(rename_all = "Title Case")] enum E { A }', "does not cover"),
        ('#[cfg_attr(feature = "x", serde(tag = "t"))] enum E { A }', "conditional serde"),
        ('enum E { #[serde(rename = "a\\"b")] A }', "is not read"),
        ("enum E { A B }", "expected a comma after variant A"),
        ("enum E { 1 }", "expected a variant name"),
    ],
)
def test_an_enum_the_reader_does_not_cover_raises_and_never_guesses(
    source: str, message: str
) -> None:
    with pytest.raises(watch.RustParseError, match=re.escape(message)):
        watch.parse_rust_enum(source, "E")


def test_a_diff_names_unknown_and_removed_names_and_unlisted_aliases() -> None:
    enum = watch.WireEnum(path="p.rs", enum="E", tag="type", section=("codex", "x"))
    shape = watch.parse_rust_enum(
        '#[serde(tag = "type", rename_all = "snake_case")]\n'
        'enum E { Kept, NewThing, #[serde(alias = "old_kept")] Other2, #[serde(other)] Other }',
        "E",
    )
    # `other` is the catch-all's own name: a section that lists it lists nothing removed.
    known = {"kept": "converted", "gone": "dropped", "other": "dropped"}
    diff = watch.diff_enum(shape, known, enum=enum, ref="t")
    assert diff.unknown == (("new_thing", "NewThing"), ("other2", "Other2"))
    assert diff.removed == ("gone",)
    assert diff.unlisted_aliases == ("old_kept",)
    assert diff.wire_names == 3


@pytest.mark.parametrize(
    ("header", "found"),
    [
        ('#[serde(tag = "kind")]', "tagged by `kind`"),
        ("#[serde(untagged)]", "untagged"),
        ("", "untagged"),
    ],
)
def test_an_enum_tagged_by_another_key_is_a_problem_and_not_a_clean_diff(
    header: str, found: str
) -> None:
    enum = watch.WireEnum(path="p.rs", enum="E", tag="type", section=("codex", "x"))
    diff = watch.diff_enum(
        watch.parse_rust_enum(f"{header} enum E {{ A }}", "E"), {"a": "dropped"}, enum=enum, ref="t"
    )
    assert found in diff.problem
    assert diff.unknown == ()


# --- the whole check, offline ---------------------------------------------------------------------


def test_pins_at_the_seeded_releases_are_current_but_for_harbor() -> None:
    reports, code = _run(_pins())
    assert {key: report.status() for key, report in reports.items()} == {
        "claude-code": "current",
        "codex": "current",
        "harbor": "pending",
        "atif": "current",
    }
    assert code == watch.EXIT_PENDING
    assert [release.version for release in reports["harbor"].pending] == ["0.25.0", "0.28.0"]
    # Nothing pending for Codex, and the enums were still compared, at the pinned tag.
    assert [diff.ref for diff in reports["codex"].structure] == ["rust-v0.175.0"] * 2
    assert reports["codex"].unknown() == []


# --- a PyPI package: the atif SDK ----------------------------------------------------------------


def _pypi(edit: Any) -> dict[str, bytes | Exception]:
    """The fixture routes with the PyPI document changed by ``edit``."""
    routes = _routes()
    document = json.loads(_fixture("pypi_atif.json"))
    edit(document)
    routes[PYPI_ATIF] = json.dumps(document).encode()
    return routes


def test_a_pypi_release_newer_than_the_pin_is_pending_with_its_notes_flagged() -> None:
    reports, code = _run(_pins(harbor="0.28.0", atif="1.8.0"))
    atif = reports["atif"]
    assert (atif.status(), atif.issue_wanted(), code) == ("pending", "open", watch.EXIT_PENDING)
    # A final version only: the release candidate and the alpha are never what a pin moves to.
    assert [release.version for release in atif.pending] == ["2.0.0"]
    release = atif.pending[0]
    assert (release.tag, release.published, release.notes_found) == (
        "python-v2.0.0",
        "2026-12-18",
        True,
    )
    assert release.url == "https://github.com/harbor-framework/atif/releases/tag/python-v2.0.0"
    assert [terms for _line, terms in release.flagged] == [
        ("adapter",),
        ("adapter", "codex"),
        ("validat", "strict"),
    ]
    assert atif.newest == "2.0.0"
    title = watch.issue_title(atif)
    assert title == "Conformance watch: atif 2.0.0 is newer than the verified 1.8.0"
    body = watch.issue_body(atif)
    assert "@someone" not in _outside_fences(body)


def test_a_pypi_pin_at_the_newest_installable_release_is_current() -> None:
    reports, code = _run(_pins(harbor="0.28.0"))
    atif = reports["atif"]
    assert (atif.status(), atif.issue_wanted(), atif.pending) == ("current", "closed", [])
    assert atif.newest == "2.0.0"
    assert code == watch.EXIT_CURRENT


def test_a_yanked_release_is_named_and_never_pending() -> None:
    reports, code = _run(_pins(harbor="0.28.0"))
    atif = reports["atif"]
    assert atif.pending == []
    # The reason is text an upstream wrote, so it sits in a code span and notifies nobody.
    yanked = (
        "2.0.1 is yanked on PyPI, with the reason `broken wheel, thanks @someone for #12`, "
        "and is not counted as pending."
    )
    assert atif.notes == [yanked]
    assert code == watch.EXIT_CURRENT
    summary = watch.render_summary(list(reports.values()), code)
    assert "2.0.1 is yanked on PyPI" in summary

    # A release with one file left that is not yanked can still be installed.
    def keep_the_wheel(document: dict[str, Any]) -> None:
        document["releases"]["2.0.1"][0]["yanked"] = False

    reports, _ = _run(_pins(harbor="0.28.0"), _pypi(keep_the_wheel))
    assert [release.version for release in reports["atif"].pending] == ["2.0.1"]


def test_a_yanked_pin_is_said_and_a_release_with_no_notes_links_to_pypi() -> None:
    def yank_the_pin_and_restore_the_next(document: dict[str, Any]) -> None:
        for file in document["releases"]["2.0.0"]:
            file["yanked"] = True
        for file in document["releases"]["2.0.1"]:
            file["yanked"] = False

    reports, code = _run(_pins(harbor="0.28.0"), _pypi(yank_the_pin_and_restore_the_next))
    atif = reports["atif"]
    assert atif.notes == [
        "The pinned version 2.0.0 is yanked on PyPI: move the pin to a release that is not."
    ]
    # No GitHub release is tagged python-v2.0.1: the release is listed without notes and
    # links to its PyPI page.
    (release,) = atif.pending
    assert (release.version, release.notes_found, release.note_lines) == ("2.0.1", False, 0)
    assert release.url == "https://pypi.org/project/atif/2.0.1/"
    assert code == watch.EXIT_PENDING
    body = watch.issue_body(atif)
    assert (
        "| [2.0.1](https://pypi.org/project/atif/2.0.1/) | 2026-12-20 | no notes found | 0 |"
        in (body)
    )
    assert "No notes found." in body


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (watch.FetchError(f"{PYPI_ATIF}: HTTP 503", status=503), "HTTP 503"),
        (watch.FetchError(f"{PYPI_ATIF}: timed out"), "timed out"),
        (b"<html>", "is not JSON"),
        (b'{"info": {}}', "has no 'releases'"),
        (b'{"releases": {"2.0.0": {}}}', "is not a JSON array"),
        (b'{"releases": {"1.8.0": []}}', "the pinned version 2.0.0 is not a published version"),
    ],
)
def test_pypi_unreachable_or_changed_is_an_error_and_leaves_the_issue_alone(
    answer: bytes | Exception, message: str
) -> None:
    routes = _routes()
    routes[PYPI_ATIF] = answer
    reports, code = _run(_pins(harbor="0.28.0"), routes)
    atif = reports["atif"]
    assert (atif.status(), atif.issue_wanted()) == ("error", "untouched")
    assert message in atif.errors[0]
    assert code == watch.EXIT_BROKEN
    # The other upstreams were still checked.
    assert reports["harbor"].status() == "current"


def test_release_notes_that_cannot_be_fetched_are_an_error_not_a_release_without_notes() -> None:
    routes = _routes()
    routes[ATIF_NOTES] = watch.FetchError(f"{ATIF_NOTES}: HTTP 502", status=502)
    reports, code = _run(_pins(harbor="0.28.0", atif="1.8.0"), routes)
    assert reports["atif"].status() == "error"
    assert "HTTP 502" in reports["atif"].errors[0]
    assert code == watch.EXIT_BROKEN


@pytest.mark.parametrize(
    ("edit", "message"),
    [
        ({"package": None}, "has no 'package'"),
        ({"package": "../atif"}, "not a name this script will put in a URL"),
        ({"repository": "harbor-framework"}, "not a name this script will put in a URL"),
        ({"tag_prefix": None}, "has no 'tag_prefix'"),
        ({"kind": "conda"}, "this script reads 'npm', 'github-releases', 'pypi'"),
    ],
)
def test_a_pypi_pin_names_its_package_and_where_its_notes_are(
    tmp_path: Path, edit: dict[str, Any], message: str
) -> None:
    document = json.loads((FIXTURES / "pins.json").read_text("utf-8"))
    for key, value in edit.items():
        if value is None:
            del document["upstreams"]["atif"][key]
        else:
            document["upstreams"]["atif"][key] = value
    path = tmp_path / "pins.json"
    path.write_text(json.dumps(document), "utf-8")
    with pytest.raises(watch.ConfigError, match=re.escape(message)):
        watch.load_pins(path)


def test_the_atif_pin_is_the_installed_sdk() -> None:
    import importlib.metadata

    atif = next(pin for pin in watch.load_pins(PINS) if pin.key == "atif")
    assert atif.version == importlib.metadata.version("atif"), (
        "move `atif` in .github/conformance-pins.json together with uv.lock"
    )


def test_every_pin_at_the_newest_release_is_exit_zero_with_no_issue_wanted() -> None:
    reports, code = _run(_pins(harbor="0.28.0"))
    assert code == watch.EXIT_CURRENT
    assert {report.issue_wanted() for report in reports.values()} == {"closed"}


def test_a_codex_pin_one_release_back_reports_the_release_its_lines_and_a_clean_diff() -> None:
    reports, code = _run(_pins(codex="0.174.0", harbor="0.28.0"))
    codex = reports["codex"]
    assert code == watch.EXIT_PENDING
    # The two alpha prereleases in the listing are not pending.
    assert [(release.version, release.tag) for release in codex.pending] == [
        ("0.175.0", "rust-v0.175.0")
    ]
    release = codex.pending[0]
    assert release.published == "2026-12-09"
    assert release.url == "https://github.com/openai/codex/releases/tag/rust-v0.175.0"
    flagged = dict(release.flagged)
    rollout = next(line for line in flagged if line.startswith("#65420"))
    assert flagged[rollout] == ("rollout",)
    assert not any(line.startswith("#65066") for line in flagged)
    # Structure is read at the newest pending tag, and it matches known_shapes.json.
    assert [(diff.enum, diff.ref, diff.wire_names) for diff in codex.structure] == [
        ("ResponseItem", "rust-v0.175.0", 17),
        ("RolloutItemWire", "rust-v0.175.0", 13),
    ]
    assert codex.unknown() == []
    assert codex.issue_wanted() == "open"


def test_claude_code_follows_its_dist_tag_and_reports_a_version_without_notes() -> None:
    pins = _pins(harbor="0.28.0")
    latest, code = _run(pins)
    assert latest["claude-code"].pending == []
    assert code == watch.EXIT_CURRENT
    assert "3 published version(s) are newer than `latest`" in " ".join(latest["claude-code"].notes)

    following_next = [replace(pin, dist_tag="next") if pin.kind == "npm" else pin for pin in pins]
    reports, code = _run(following_next)
    pending = reports["claude-code"].pending
    assert code == watch.EXIT_PENDING
    assert [release.version for release in pending] == ["2.1.339", "2.1.340", "2.1.341"]
    assert [terms for _, terms in pending[1].flagged] == [("resume",)]
    assert pending[1].url.endswith("/CHANGELOG.md#21340")
    assert pending[1].published == "2026-12-08"
    # 2.1.341 is on npm and has no changelog section yet: listed, and said to have no notes.
    assert (pending[2].notes_found, pending[2].note_lines) == (False, 0)


def test_a_wire_name_known_shapes_does_not_list_is_exit_four_and_names_the_variant() -> None:
    shapes = json.loads(KNOWN_SHAPES.read_text("utf-8"))
    del shapes["codex"]["response_item_types"]["agent_message"]
    reports, code = _run(_pins(harbor="0.28.0"), known_shapes=shapes)
    assert code == watch.EXIT_UNKNOWN_SHAPES
    assert reports["codex"].unknown() == [("ResponseItem", "agent_message", "AgentMessage")]
    assert reports["codex"].issue_wanted() == "open"
    body = watch.issue_body(reports["codex"])
    assert "`agent_message` (variant `AgentMessage`)" in body
    assert "differs from known_shapes.json" in watch.issue_title(reports["codex"])


def test_a_variant_added_upstream_is_exit_four() -> None:
    routes = _routes()
    url = f"https://raw.githubusercontent.com/openai/codex/rust-v0.175.0/{MODELS_PATH}"
    source = _fixture("codex_models.rs").decode("utf-8")
    planted = source.replace(
        "    AgentMessage {", "    HandoffNote { id: String },\n    AgentMessage {"
    )
    assert planted != source
    routes[url] = planted.encode("utf-8")
    reports, code = _run(_pins(harbor="0.28.0"), routes)
    assert code == watch.EXIT_UNKNOWN_SHAPES
    assert reports["codex"].unknown() == [("ResponseItem", "handoff_note", "HandoffNote")]


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (None, "does not exist at `rust-v0.175.0`, so `enum ResponseItem` has moved"),
        (b"pub struct ResponseItem;", "could not be read"),
        (b'#[serde(tag = "kind")]\npub enum ResponseItem { A }', "tagged by `kind`"),
    ],
)
def test_an_enum_that_moved_or_stopped_parsing_is_exit_one_and_goes_in_the_issue(
    answer: bytes | None, message: str
) -> None:
    routes = _routes()
    url = f"https://raw.githubusercontent.com/openai/codex/rust-v0.175.0/{MODELS_PATH}"
    if answer is None:
        del routes[url]
    else:
        routes[url] = answer
    reports, code = _run(_pins(harbor="0.28.0"), routes)
    codex = reports["codex"]
    assert code == watch.EXIT_BROKEN
    assert codex.status() == "error"
    assert message in " ".join(codex.problems())
    # It is a property of the release, not a failed run, so the issue is opened and says so.
    assert codex.issue_wanted() == "open"
    assert "**Not compared.**" in watch.issue_body(codex)
    # The other enum was still compared.
    assert codex.structure[1].wire_names == 13


@pytest.mark.parametrize(
    ("pins", "break_route", "message"),
    [
        (
            {"claude_code": "2.1.338"},
            None,
            "the pinned version 2.1.338 is not a published version",
        ),
        ({"codex": "0.173.0"}, None, "the pinned tag rust-v0.173.0 is not among the releases"),
        (
            {"claude_code": "2.1.330"},
            ("anthropics/claude-code/main/CHANGELOG.md", b"# Changelog\n\nNothing here.\n"),
            "has no `## X.Y.Z` section",
        ),
        ({}, ("registry.npmjs.org", b"<html>"), "is not JSON"),
        ({}, ("registry.npmjs.org", b'{"versions": {}}'), "has no 'dist-tags'"),
        ({}, ("repos/openai/codex/releases", b'{"message": "rate limited"}'), "not a JSON array"),
    ],
)
def test_a_pin_or_a_document_the_watch_cannot_read_is_exit_one_for_that_upstream_only(
    pins: dict[str, str], break_route: tuple[str, bytes] | None, message: str
) -> None:
    routes = _routes()
    if break_route is not None:
        (url,) = [url for url in routes if break_route[0] in url]
        routes[url] = break_route[1]
    reports, code = _run(_pins(**pins), routes)
    assert code == watch.EXIT_BROKEN
    broken = [report for report in reports.values() if report.errors]
    assert len(broken) == 1
    assert message in broken[0].errors[0]
    assert broken[0].issue_wanted() == "untouched"
    # The upstreams that could be read are still reported.
    assert reports["harbor"].status() == "pending"


def test_a_failed_fetch_is_exit_one_and_leaves_that_upstreams_issue_untouched() -> None:
    routes = _routes()
    url = f"https://raw.githubusercontent.com/openai/codex/rust-v0.175.0/{PAYLOAD_PATH}"
    routes[url] = watch.FetchError(f"{url}: HTTP 503", status=503)
    reports, code = _run(_pins(codex="0.174.0"), routes)
    assert code == watch.EXIT_BROKEN
    assert reports["codex"].errors == [f"{url}: HTTP 503"]
    assert reports["codex"].issue_wanted() == "untouched"
    # What was read before the failure is still in the report.
    assert [release.version for release in reports["codex"].pending] == ["0.175.0"]


def test_releases_are_read_page_by_page_until_the_pinned_tag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routes = _routes()
    base = "https://api.github.com/repos/openai/codex/releases?per_page=20&page="
    alphas = [
        {"tag_name": f"rust-v0.176.0-alpha.{n}", "prerelease": True, "draft": False, "body": ""}
        for n in range(watch.RELEASES_PER_PAGE)
    ]
    routes[base + "1"] = json.dumps(alphas).encode("utf-8")
    routes[base + "2"] = _fixture("codex_releases.json")
    reports, _ = _run(_pins(codex="0.174.0"), routes)
    assert [release.version for release in reports["codex"].pending] == ["0.175.0"]

    # A pin deeper than the page budget is an error, not "nothing pending".
    monkeypatch.setattr(watch, "MAX_RELEASE_PAGES", 1)
    reports, code = _run(_pins(codex="0.174.0"), routes)
    assert code == watch.EXIT_BROKEN
    assert "read up to 1 pages" in reports["codex"].errors[0]


def test_a_pinned_release_the_listing_omits_is_asked_for_by_name() -> None:
    """GitHub's listing lacked rust-v0.176.0 on 2026-12-11 while the release existed."""
    routes = _routes()
    raw = "https://raw.githubusercontent.com"
    for path, fixture in (
        (MODELS_PATH, "codex_models.rs"),
        (PAYLOAD_PATH, "codex_rollout_payload.rs"),
    ):
        routes[f"{raw}/openai/codex/rust-v0.176.0/{path}"] = _fixture(fixture)
    by_name = "https://api.github.com/repos/openai/codex/releases/tags/rust-v0.176.0"

    # Not in the listing and not a release: the pin is unreadable, as before.
    reports, code = _run(_pins(codex="0.176.0"), routes)
    assert code == watch.EXIT_BROKEN
    assert "the pinned tag rust-v0.176.0 is not among the releases" in reports["codex"].errors[0]

    # A pre-release or a draft under that tag is not the pinned release either.
    for flag in ("prerelease", "draft"):
        routes[by_name] = json.dumps({"tag_name": "rust-v0.176.0", flag: True}).encode("utf-8")
        reports, code = _run(_pins(codex="0.176.0"), routes)
        assert code == watch.EXIT_BROKEN, flag

    # A published stable release under that tag: the pin is current and its enums are read.
    routes[by_name] = json.dumps(
        {"tag_name": "rust-v0.176.0", "draft": False, "prerelease": False}
    ).encode("utf-8")
    reports, _ = _run(_pins(codex="0.176.0"), routes)
    assert reports["codex"].errors == []
    assert reports["codex"].pending == []
    assert reports["codex"].status() == "current"
    assert [diff.ref for diff in reports["codex"].structure] == ["rust-v0.176.0"] * 2

    # Any other failure of that lookup is a failed fetch, not "no such release".
    routes[by_name] = watch.FetchError(f"{by_name}: HTTP 503", status=503)
    reports, code = _run(_pins(codex="0.176.0"), routes)
    assert code == watch.EXIT_BROKEN
    assert reports["codex"].errors == [f"{by_name}: HTTP 503"]


def test_a_release_newer_than_an_omitted_pin_is_still_pending() -> None:
    """Asking for the pin by name changes nothing about what the listing does hold."""
    routes = _routes()
    raw = "https://raw.githubusercontent.com"
    for path, fixture in (
        (MODELS_PATH, "codex_models.rs"),
        (PAYLOAD_PATH, "codex_rollout_payload.rs"),
    ):
        routes[f"{raw}/openai/codex/rust-v0.175.0/{path}"] = _fixture(fixture)
    by_name = "https://api.github.com/repos/openai/codex/releases/tags/rust-v0.174.5"
    routes[by_name] = json.dumps(
        {"tag_name": "rust-v0.174.5", "draft": False, "prerelease": False}
    ).encode("utf-8")
    reports, code = _run(_pins(codex="0.174.5"), routes)
    assert code == watch.EXIT_PENDING
    assert reports["codex"].errors == []
    assert [release.version for release in reports["codex"].pending] == ["0.175.0"]


def test_a_draft_and_a_foreign_tag_are_not_releases() -> None:
    routes = _routes()
    listing = json.loads(_fixture("harbor_releases.json"))
    listing.insert(0, {"tag_name": "v0.29.0", "draft": True, "prerelease": False, "body": "x"})
    listing.insert(0, {"tag_name": "viewer-v9.9.9", "draft": False, "prerelease": False})
    listing.insert(0, {"tag_name": "v0.30.0rc1", "draft": False, "prerelease": False})
    url = "https://api.github.com/repos/harbor-framework/harbor/releases?per_page=20&page=1"
    routes[url] = json.dumps(listing).encode("utf-8")
    reports, _ = _run(_pins(), routes)
    assert [release.version for release in reports["harbor"].pending] == ["0.25.0", "0.28.0"]


def test_the_exit_code_is_the_worst_status_among_the_upstreams() -> None:
    reports, _ = _run(_pins(codex="0.174.0", harbor="0.28.0"))
    current, pending = reports["claude-code"], reports["codex"]
    unknown = replace(
        current, structure=[watch.EnumDiff("E", "p", "t", "s", unknown=(("a", "A"),))]
    )
    broken = replace(current, errors=["x: HTTP 500"])
    assert watch.exit_code([current]) == 0
    assert watch.exit_code([current, pending]) == 3
    assert watch.exit_code([pending, unknown]) == 4
    assert watch.exit_code([pending, unknown, broken]) == 1


# --- rendering ------------------------------------------------------------------------------------


def test_upstream_text_reaches_an_issue_only_inside_a_fenced_block() -> None:
    reports, _ = _run(_pins(codex="0.174.0"))
    for key in ("codex", "harbor"):
        body = watch.issue_body(reports[key])
        marker, _, text = body.partition("\n")
        state = watch.issue_state(watch.issue_title(reports[key]), text)
        assert re.fullmatch(r"[0-9a-f]{16}", state)
        assert marker == f"<!-- conformance-release-watch upstream={key} state={state} -->"
        assert watch.marker_state(body, key) == state
        assert "@example-author" in body
        outside = _outside_fences(body)
        # No handle, no pull request number and no pull request URL where GitHub would
        # resolve it: a note must not notify its author or backlink into another repository.
        assert "@" not in outside
        assert re.search(r"#\d", outside) is None
        assert "/pull/" not in outside
        assert "- [ ] " in outside


def test_a_fence_outlasts_any_backtick_run_in_the_lines_it_holds() -> None:
    lines = ["plain", "has ``` three", "has ````` five and @someone"]
    fenced = watch._fenced(lines)
    assert fenced[0] == "``````text"
    assert fenced[-1] == "``````"
    assert _outside_fences("\n".join(["before", *fenced, "after"])) == "before\nafter"
    assert watch._span("a `b` ``c``") == "``` a `b` ``c`` ```"
    assert watch._span("`edge`") == "`` `edge` ``"


def test_an_issue_body_is_the_same_for_the_same_upstream_state() -> None:
    pins = [replace(pin, dist_tag="next") if pin.kind == "npm" else pin for pin in _pins()]
    first, _ = _run(pins)
    routes = _routes()
    packument = json.loads(_fixture("npm_packument.json"))
    packument["dist-tags"]["stable"] = "2.1.337"
    routes["https://registry.npmjs.org/@anthropic-ai/claude-code"] = json.dumps(packument).encode()
    second, _ = _run(pins, routes)
    # A dist-tag the watch does not follow moved. It shows in the run summary only: rewriting
    # the issue would reset the checklist a maintainer is part way through.
    assert first["claude-code"].notes != second["claude-code"].notes
    assert watch.issue_body(first["claude-code"]) == watch.issue_body(second["claude-code"])


def test_the_state_in_the_marker_moves_with_the_upstream_and_with_nothing_else() -> None:
    reports, _ = _run(_pins(codex="0.174.0"))
    codex = reports["codex"]
    body = watch.issue_body(codex)
    state = watch.marker_state(body, "codex")
    assert state
    # Another release pending, or another pin, is another state.
    later = replace(codex.pending[0], version="0.176.0", tag="rust-v0.176.0")
    grown = replace(codex, pending=[*codex.pending, later], newest="0.176.0")
    assert watch.marker_state(watch.issue_body(grown), "codex") != state
    assert watch.marker_state(watch.issue_body(reports["harbor"]), "harbor") != state
    # What a maintainer or GitHub does to the stored text is not: the digest is read back
    # from the marker and never recomputed from the text around it.
    ticked = body.replace("- [ ] ", "- [x] ", 1)
    assert ticked != body
    for stored in (ticked, body.replace("\n", "\r\n"), body.rstrip("\n"), body + "\nA note."):
        assert watch.marker_state(stored, "codex") == state
    assert watch.marker_state(body, "harbor") is None
    assert watch.marker_state("<!-- conformance-release-watch upstream=codex -->", "codex") == ""
    assert watch.marker_state(None, "codex") is None


def test_an_issue_body_stays_under_the_limit_github_accepts() -> None:
    reports, _ = _run(_pins(codex="0.174.0"))
    codex = reports["codex"]
    line = "persisted rollout " + "x" * 600
    flood = replace(codex.pending[0], flagged=tuple((line, ("rollout",)) for _ in range(2000)))
    crowded = replace(codex, pending=[replace(flood, version=f"0.{n}.0") for n in range(175, 185)])
    body = watch.issue_body(crowded)
    assert len(body) <= watch.ISSUE_BODY_LIMIT
    assert "more flagged line(s) are in the release notes linked above" in body
    assert "### Checklist" in body
    assert "x" * 500 not in body  # a long line is clipped


def test_the_summary_and_the_json_report_carry_the_same_findings() -> None:
    reports, code = _run(_pins(codex="0.174.0"))
    ordered = list(reports.values())
    summary = watch.render_summary(ordered, code)
    assert "| Codex | 0.174.0 | 2026-12-09 | 0.175.0 | releases pending review |" in summary
    assert "| Claude Code | 2.1.337 | 2026-12-09 | 2.1.337 | current |" in summary
    assert "Exit code 3." in summary
    assert "\n\n\n" not in summary

    document = json.loads(json.dumps(watch.report_json(ordered, code, "2026-12-09T00:00:00Z")))
    assert document["schema"] == 1
    assert document["exit_code"] == 3
    by_key = {upstream["key"]: upstream for upstream in document["upstreams"]}
    assert by_key["claude-code"]["issue_wanted"] == "closed"
    assert by_key["claude-code"]["issue"] is None
    codex = by_key["codex"]
    assert codex["status"] == "pending"
    assert codex["pinned"] == {
        "version": "0.174.0",
        "tag": "rust-v0.174.0",
        "verified_on": "2026-12-09",
    }
    assert codex["newest"] == "0.175.0"
    assert codex["pending"][0]["flagged"][0].keys() == {"line", "terms"}
    assert codex["structure"][0]["known_shapes"] == "codex.response_item_types"
    assert codex["structure"][0]["unknown"] == []
    assert codex["issue"]["title"] == (
        "Conformance watch: Codex 0.175.0 is newer than the verified 0.174.0"
    )
    assert codex["issue"]["body"] == watch.issue_body(reports["codex"])


# --- issues ---------------------------------------------------------------------------------------


def _report(**wanted: str) -> dict[str, Any]:
    return {
        "upstreams": [
            {
                "key": key,
                "issue_wanted": state,
                "issue": {"title": f"{key} title", "body": f"{_marker(key)}\n{key} body\n- [ ] a\n"}
                if state == "open"
                else None,
            }
            for key, state in wanted.items()
        ]
    }


#: The state digest the reports of :func:`_report` carry, and one from an earlier state.
_STATE = "0123456789abcdef"
_EARLIER_STATE = "fedcba9876543210"


def _marker(key: str, state: str = _STATE) -> str:
    return f"<!-- conformance-release-watch upstream={key} state={state} -->"


def _issue(
    number: int,
    key: str,
    *,
    state: str = _STATE,
    body: str | None = None,
    closed: bool = False,
) -> dict[str, Any]:
    return {
        "number": number,
        "state": "closed" if closed else "open",
        "title": f"{key} title",
        "body": f"{_marker(key, state)}\n{key} body\n- [ ] a\n" if body is None else body,
    }


def test_an_issue_is_opened_rewritten_kept_or_closed_to_match_the_report() -> None:
    report = _report(codex="open", harbor="open", **{"claude-code": "closed"})
    open_issues = [
        _issue(7, "harbor"),
        _issue(8, "claude-code"),
        _issue(9, "unrelated", body="no marker here"),
        {**_issue(10, "codex"), "pull_request": {"url": "x"}},
    ]
    actions = watch.plan_issue_actions(report, open_issues)
    assert [(action.kind, action.upstream, action.number) for action in actions] == [
        ("create", "codex", 0),
        ("keep", "harbor", 7),
        ("close", "claude-code", 8),
    ]

    stale = [_issue(7, "harbor", state=_EARLIER_STATE), _issue(12, "harbor")]
    actions = watch.plan_issue_actions(_report(harbor="open"), stale)
    # The oldest open issue is rewritten; a second one for the same upstream is closed.
    assert [(action.kind, action.number) for action in actions] == [("update", 7), ("close", 12)]
    assert actions[0].body == _report(harbor="open")["upstreams"][0]["issue"]["body"]


def _ticked(body: str) -> str:
    return body.replace("- [ ] ", "- [x] ")


def _with_crlf(body: str) -> str:
    return body.replace("\n", "\r\n")


def _without_final_newline(body: str) -> str:
    return body.rstrip("\n")


def _with_a_note(body: str) -> str:
    return body + "\nRead the notes, nothing touches the format.\n"


@pytest.mark.parametrize(
    "edit",
    [_ticked, _with_crlf, _without_final_newline, _with_a_note],
    ids=["a ticked box", "CRLF line ends", "no trailing newline", "an added note"],
)
def test_an_issue_someone_ticked_or_edited_is_kept_while_the_upstream_state_holds(
    edit: Callable[[str], str],
) -> None:
    report = _report(harbor="open")
    stored = edit(report["upstreams"][0]["issue"]["body"])
    assert stored != report["upstreams"][0]["issue"]["body"]
    working = {**_issue(7, "harbor", body=stored), "title": "harbor: reading the notes"}
    actions = watch.plan_issue_actions(report, [working])
    assert [(action.kind, action.number) for action in actions] == [("keep", 7)]


def test_an_open_issue_written_before_markers_carried_a_state_is_rewritten() -> None:
    old = _issue(7, "harbor", body="<!-- conformance-release-watch upstream=harbor -->\nold")
    actions = watch.plan_issue_actions(_report(harbor="open"), [old])
    assert [(action.kind, action.number) for action in actions] == [("update", 7)]


def test_an_issue_closed_by_hand_stays_closed_until_the_upstream_state_changes() -> None:
    report = _report(harbor="open", codex="open")
    closed = [
        _issue(7, "harbor", closed=True),
        _issue(5, "harbor", state=_EARLIER_STATE, closed=True),
        _issue(9, "codex", state=_EARLIER_STATE, closed=True),
    ]
    actions = watch.plan_issue_actions(report, closed)
    # harbor's issue was closed for the state the report still shows: nothing new opens.
    # Codex has moved since its issue was closed, so it gets a new one.
    assert [(action.kind, action.upstream, action.number) for action in actions] == [
        ("leave_closed", "harbor", 7),
        ("create", "codex", 0),
    ]
    # An open issue wins over a closed one, and a caught-up pin never reopens anything.
    both = [_issue(7, "harbor", closed=True), _issue(8, "harbor")]
    actions = watch.plan_issue_actions(_report(harbor="open"), both)
    assert [(action.kind, action.number) for action in actions] == [("keep", 8)]
    assert watch.plan_issue_actions(_report(harbor="closed"), closed) == []


def test_a_report_whose_issue_carries_no_state_is_refused() -> None:
    report = _report(harbor="open")
    report["upstreams"][0]["issue"]["body"] = "no marker"
    with pytest.raises(watch.ConfigError, match="no state marker"):
        watch.plan_issue_actions(report, [])


def test_an_upstream_whose_check_failed_leaves_its_issue_alone() -> None:
    assert watch.plan_issue_actions(_report(codex="untouched"), [_issue(3, "codex")]) == []


def test_planned_actions_become_the_rest_calls_that_carry_them_out() -> None:
    calls: list[tuple[str, str, Any]] = []

    def api(method: str, path: str, payload: Any) -> Any:
        calls.append((method, path, payload))
        return {"number": 41}

    actions = [
        watch.IssueAction("create", "codex", title="t", body="b"),
        watch.IssueAction("update", "harbor", 7, "t2", "b2"),
        watch.IssueAction("keep", "harbor", 8, "t3", "b3"),
        watch.IssueAction("close", "claude-code", 9),
        watch.IssueAction("leave_closed", "harbor", 10),
    ]
    log = watch.apply_issue_actions(actions, api, "owner/name")
    assert log == [
        "codex: opened #41",
        "harbor: rewrote #7",
        "harbor: #8 is up to date",
        "claude-code: closed #9",
        "harbor: #10 was closed for this upstream state, so no issue is opened",
    ]
    assert [(method, path) for method, path, _ in calls] == [
        ("POST", "/repos/owner/name/issues"),
        ("PATCH", "/repos/owner/name/issues/7"),
        ("POST", "/repos/owner/name/issues/9/comments"),
        ("PATCH", "/repos/owner/name/issues/9"),
    ]
    assert calls[0][2] == {"title": "t", "body": "b"}
    assert calls[3][2] == {"state": "closed", "state_reason": "completed"}


def test_only_issues_the_workflow_account_opened_are_listed_open_and_closed() -> None:
    paths: list[str] = []

    def api(method: str, path: str, payload: Any) -> Any:
        paths.append(f"{method} {path}")
        return [_issue(n, "codex") for n in range(100)] if path.endswith("page=1") else []

    issues = watch.watch_issues(api, "owner/name", "github-actions[bot]")
    assert len(issues) == 100
    assert paths == [
        "GET /repos/owner/name/issues?state=all&creator=github-actions%5Bbot%5D&per_page=100"
        f"&page={page}"
        for page in (1, 2)
    ]


# --- HTTP -----------------------------------------------------------------------------------------


class _Response:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def read(self) -> bytes:
        return self._body


@pytest.mark.parametrize(
    "url",
    [
        "http://api.github.com/repos/o/r/releases",
        "https://example.com/anything",
        "https://api.github.com.example.com/x",
        "file:///etc/hostname",
    ],
)
def test_only_https_on_the_upstream_hosts_is_fetched(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    def refuse(*_: object, **__: object) -> None:
        pytest.fail("a refused URL was opened")

    monkeypatch.setattr(watch._HTTP, "open", refuse)
    with pytest.raises(watch.FetchError, match="refusing to fetch"):
        watch.http_fetch(url, token="secret")


def test_the_token_goes_to_the_github_api_and_to_no_other_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, dict[str, str]] = {}

    def urlopen(request: Any, timeout: float) -> _Response:
        seen[request.full_url] = {key.lower(): value for key, value in request.header_items()}
        return _Response(b"{}")

    monkeypatch.setattr(watch._HTTP, "open", urlopen)
    urls = [
        "https://api.github.com/repos/o/r/releases",
        "https://registry.npmjs.org/pkg",
        "https://raw.githubusercontent.com/o/r/main/f",
        "https://pypi.org/pypi/pkg/json",
    ]
    for url in urls:
        assert watch.http_fetch(url, token="secret") == b"{}"
    assert seen[urls[0]]["authorization"] == "Bearer secret"
    for other in urls[1:]:
        assert "authorization" not in seen[other]
    assert {"registry.npmjs.org", "pypi.org", "api.github.com", "raw.githubusercontent.com"} == (
        watch.ALLOWED_HOSTS
    )
    assert all(headers["user-agent"] == watch.USER_AGENT for headers in seen.values())


class _Answer(urllib.response.addinfourl):
    """One canned HTTP answer. urllib reads a reason phrase off every response it handles."""

    msg = "stub"


class _Wire(urllib.request.HTTPSHandler):
    """Stands where the network is: answers each URL from a table and records what it was sent."""

    def __init__(self, answers: dict[str, tuple[int, str] | bytes]) -> None:
        super().__init__()
        self.answers = answers
        self.seen: list[tuple[str, dict[str, str]]] = []

    @override
    def https_open(self, req: urllib.request.Request) -> Any:
        self.seen.append((req.full_url, {key.lower(): value for key, value in req.header_items()}))
        answer = self.answers[req.full_url]
        headers = email.message.Message()
        status, body = 200, b""
        if isinstance(answer, bytes):
            body = answer
        else:
            status = answer[0]
            headers["Location"] = answer[1]
        return _Answer(io.BytesIO(body), headers, req.full_url, status)


def _wired(monkeypatch: pytest.MonkeyPatch, answers: dict[str, tuple[int, str] | bytes]) -> _Wire:
    """Route the script's requests through its own redirect handler onto a :class:`_Wire`."""
    wire = _Wire(answers)
    monkeypatch.setattr(watch, "_HTTP", urllib.request.build_opener(wire, watch._CheckedRedirect))
    return wire


def test_a_redirect_inside_the_api_host_is_followed_with_the_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = "https://api.github.com/repos/o/old-name/releases"
    moved = "https://api.github.com/repositories/1/releases"
    wire = _wired(monkeypatch, {first: (301, moved), moved: b"[]"})
    assert watch.http_fetch(first, token="secret") == b"[]"
    assert [url for url, _ in wire.seen] == [first, moved]
    assert wire.seen[1][1]["authorization"] == "Bearer secret"


def test_a_redirect_to_another_host_the_watch_reads_is_followed_without_the_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = "https://api.github.com/repos/o/r/contents/f"
    moved = "https://raw.githubusercontent.com/o/r/main/f"
    wire = _wired(monkeypatch, {first: (302, moved), moved: b"file"})
    assert watch.http_fetch(first, token="secret") == b"file"
    assert wire.seen[0][1]["authorization"] == "Bearer secret"
    assert "authorization" not in wire.seen[1][1]
    assert wire.seen[1][1]["user-agent"] == watch.USER_AGENT


@pytest.mark.parametrize(
    "target",
    ["https://example.com/collect", "http://api.github.com/repos/o/r/releases"],
)
def test_a_redirect_off_the_upstream_hosts_or_off_https_is_refused_and_never_requested(
    monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    first = "https://api.github.com/repos/o/r/releases"
    wire = _wired(monkeypatch, {first: (302, target), target: b"never read"})
    with pytest.raises(watch.FetchError, match="refusing to fetch"):
        watch.http_fetch(first, token="secret")
    assert [url for url, _ in wire.seen] == [first]
    # The issue client holds the write token and goes through the same check.
    with pytest.raises(watch.FetchError, match="refusing to fetch"):
        watch.github_api("secret")("GET", "/repos/o/r/releases", None)
    assert [url for url, _ in wire.seen] == [first, first]


def test_a_server_error_is_retried_and_a_missing_file_is_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://raw.githubusercontent.com/o/r/main/f"
    answers: list[int | bytes] = [503, 429, b"ok"]
    waits: list[float] = []

    def urlopen(request: Any, timeout: float) -> _Response:
        answer = answers.pop(0)
        if isinstance(answer, int):
            raise urllib.error.HTTPError(
                request.full_url, answer, "x", email.message.Message(), None
            )
        return _Response(answer)

    monkeypatch.setattr(watch._HTTP, "open", urlopen)
    assert watch.http_fetch(url, sleep=waits.append) == b"ok"
    assert waits == [2.0, 4.0]

    answers[:] = [404, b"never read"]
    with pytest.raises(watch.FetchError) as raised:
        watch.http_fetch(url, sleep=waits.append)
    assert raised.value.status == 404
    assert answers == [b"never read"]

    answers[:] = [500, 500, 500]
    with pytest.raises(watch.FetchError, match="HTTP 500"):
        watch.http_fetch(url, sleep=waits.append)
    assert answers == []


def test_a_body_cut_off_part_way_is_retried_and_then_a_failed_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://api.github.com/repos/o/r/releases?per_page=20&page=1"
    answers: list[bytes | None] = [None, b"whole"]
    waits: list[float] = []

    class _CutOff(_Response):
        @override
        def read(self) -> bytes:
            received = b"part"
            raise http.client.IncompleteRead(received, 100)

    def urlopen(request: Any, timeout: float) -> _Response:
        answer = answers.pop(0)
        return _CutOff(b"") if answer is None else _Response(answer)

    monkeypatch.setattr(watch._HTTP, "open", urlopen)
    assert watch.http_fetch(url, sleep=waits.append) == b"whole"
    assert waits == [2.0]

    answers[:] = [None, None, None]
    with pytest.raises(watch.FetchError, match="IncompleteRead"):
        watch.http_fetch(url, sleep=waits.append)
    assert answers == []

    # The issue client makes one call and reports the same failure, not a traceback.
    answers[:] = [None]
    with pytest.raises(watch.FetchError, match="IncompleteRead"):
        watch.github_api("secret")("GET", "/repos/o/r/issues", None)


# --- the conformance tool on a pending release ---------------------------------------------------

#: A session id in the shape the tool's evidence carries, as a fresh recording names its file.
_SESSION = "00000000-0000-7000-8000-000000000001"
_OTHER_SESSION = "00000000-0000-7000-8000-000000000002"


def _row(
    check: str,
    status: str,
    *,
    point: str = "claude-code",
    version: str | None = "2.1.337",
    source: str | None = "live",
    evidence: Sequence[str] = (),
    fixes: Sequence[tuple[str, str | None, str]] = (),
) -> dict[str, Any]:
    return {
        "point": point,
        "version": version,
        "check": check,
        "status": status,
        "source": source,
        "evidence": list(evidence),
        "fix_here": [
            {"file": file, "where": where, "change": change} for file, where, change in fixes
        ],
    }


def _drift_row(session: str = _SESSION, name: str = "holo-frame") -> dict[str, Any]:
    """A planted drift row: a record type the allowlist does not list, in a fresh recording."""
    return _row(
        "record-types",
        "drift",
        evidence=[
            f"`{name}` in 1 record(s), first in live/claude-code/projects/demo/{session}.jsonl"
        ],
        fixes=[
            ("conformance/known_shapes.json", "claude_code.record_types", f"list `{name}`"),
            ("packages/atif-converter/src/atif_converter/domain/fidelity.py", "RecordType", ""),
        ],
    )


def _passing_rows(count: int = 8) -> list[dict[str, Any]]:
    return [_row(f"check-{index}", "pass", evidence=["as expected"]) for index in range(count)]


def _tool_report(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """A tool report in the shape `conformance/run.py --json-out` writes, summary and all."""
    drift = sum(1 for row in rows if row["status"] == "drift")
    not_run = sum(1 for row in rows if row["status"] == "not-run")
    return {
        "schema": 1,
        "generated_at": "2026-12-09T08:17:00Z",
        "summary": {
            "pass": len(rows) - drift - not_run,
            "drift": drift,
            "not_run": not_run,
            "exit_code": 1 if drift else 3 if not_run else 0,
        },
        "results": list(rows),
    }


def _write_tool_report(
    directory: Path, key: str, version: str, task: str, rows: Sequence[dict[str, Any]]
) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    report = json.dumps(_tool_report(rows))
    (directory / f"{key}-{version}-{task}.json").write_text(report, "utf-8")


def _write_manifest(directory: Path, key: str, statuses: dict[str, str], cap: int = 3) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema": 1,
        "upstream": key,
        "cap": cap,
        "releases": [
            {"version": version, "status": status, "reason": "", "runs": []}
            for version, status in statuses.items()
        ],
    }
    (directory / f"conform-{key}.json").write_text(json.dumps(manifest), "utf-8")


def _pending() -> tuple[dict[str, Any], dict[str, Any]]:
    """A check with releases pending for all four upstreams: the reports and their JSON.

    Claude Code has four (2.1.337, 2.1.339, 2.1.340, 2.1.341), Codex one (0.175.0),
    harbor two (0.25.0, 0.28.0) and atif one (2.0.0).
    """
    pins = [
        replace(pin, dist_tag="next") if pin.kind == "npm" else pin
        for pin in _pins(claude_code="2.1.336", codex="0.174.0", atif="1.8.0")
    ]
    reports, code = _run(pins)
    document = watch.report_json(list(reports.values()), code, "2026-12-09T08:17:00Z")
    return reports, json.loads(json.dumps(document))


def _findings(directory: Path, rows: Sequence[dict[str, Any]]) -> Any:
    """Codex findings read back from disk: its one pending release, tested, with ``rows``."""
    _write_manifest(directory, "codex", {"0.175.0": "tested"})
    _write_tool_report(directory, "codex", "0.175.0", "live", rows)
    return watch.read_findings(directory, "codex", ["0.175.0"])


def test_up_to_the_cap_is_tested_oldest_first_and_the_newest_is_never_the_one_left_out() -> None:
    assert watch.CONFORM_CAP == 3
    assert watch.select_releases([], 3) == ([], [])
    assert watch.select_releases(["0.25.0"], 3) == (["0.25.0"], [])
    assert watch.select_releases(["2.1.10", "2.1.9", "2.1.11"], 3) == (
        ["2.1.9", "2.1.10", "2.1.11"],
        [],
    )
    pending = ["2.1.341", "2.1.337", "2.1.340", "2.1.339", "2.1.337"]
    assert watch.select_releases(pending, 3) == (["2.1.337", "2.1.339", "2.1.341"], ["2.1.340"])
    assert watch.select_releases(pending, 1) == (["2.1.341"], ["2.1.337", "2.1.339", "2.1.340"])
    with pytest.raises(watch.UpstreamFormatError, match=r"not an X\.Y\.Z version"):
        watch.select_releases(["2.1.341", "2.1.342-beta.1"], 3)


def test_the_plan_lists_the_pending_versions_and_the_upstreams_to_run_the_tool_on() -> None:
    _, document = _pending()
    assert watch.plan_outputs(document, 3) == {
        "pending-claude-code": "2.1.337 2.1.339 2.1.340 2.1.341",
        "tested-claude-code": "2.1.337 2.1.339 2.1.341",
        "pending-codex": "0.175.0",
        "tested-codex": "0.175.0",
        "pending-harbor": "0.25.0 0.28.0",
        "tested-harbor": "0.25.0 0.28.0",
        "pending-atif": "2.0.0",
        "tested-atif": "2.0.0",
        "matrix": (
            '{"include":[{"upstream":"claude-code"},{"upstream":"codex"},'
            '{"upstream":"harbor"},{"upstream":"atif"}]}'
        ),
        "conform": "true",
    }
    # Nothing pending: an empty matrix, and the flag a job condition reads says so.
    reports, code = _run(_pins(harbor="0.28.0"))
    current = watch.report_json(list(reports.values()), code, "2026-12-09T08:17:00Z")
    outputs = watch.plan_outputs(current, 3)
    assert outputs["matrix"] == '{"include":[]}'
    assert outputs["conform"] == "false"
    assert outputs["pending-codex"] == ""
    # An upstream this script has no run for is listed as pending and is not in the matrix.
    other = {"upstreams": [{"key": "other", "pending": [{"version": "1.0.0"}]}]}
    outputs = watch.plan_outputs(other, 3)
    assert (outputs["pending-other"], outputs["tested-other"]) == ("1.0.0", "")
    assert outputs["conform"] == "false"


def _read_pending(report: dict[str, Any]) -> list[list[str]]:
    return [
        watch.pending_versions(key, upstream) for key, upstream in watch.report_upstreams(report)
    ]


@pytest.mark.parametrize(
    ("upstreams", "message"),
    [
        ([{"key": "x\ny=1", "pending": []}], "not a key this script reads"),
        ([{"key": "codex", "pending": [{"version": "1.0.0\nmatrix=x"}]}], "not an X.Y.Z version"),
        ([{"key": "codex", "pending": [{"version": "$(id)"}]}], "not an X.Y.Z version"),
        ([{"key": "codex"}], "has no 'pending'"),
    ],
)
def test_the_plan_puts_nothing_in_a_job_output_but_checked_keys_and_versions(
    upstreams: list[Any], message: str
) -> None:
    with pytest.raises(watch.UpstreamFormatError, match=message):
        watch.plan_outputs({"upstreams": upstreams}, 3)
    # The same reading feeds `conform` and `issues`, so it refuses on its own as well.
    with pytest.raises(watch.UpstreamFormatError, match=message):
        _read_pending({"upstreams": upstreams})


def test_plan_prints_the_outputs_and_appends_them_to_the_job_output_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, document = _pending()
    report = tmp_path / "report.json"
    report.write_text(json.dumps(document), "utf-8")
    output = tmp_path / "github-output"
    output.write_text("exit-code=3\n", "utf-8")
    assert watch.main(["plan", "--report", str(report), "--github-output", str(output)]) == 0
    printed = capsys.readouterr().out
    assert "pending-codex=0.175.0\n" in printed
    assert "conform=true\n" in printed
    assert output.read_text("utf-8") == "exit-code=3\n" + printed
    assert watch.main(["plan", "--report", str(report), "--cap", "1"]) == 0
    assert "tested-claude-code=2.1.341\n" in capsys.readouterr().out
    report.write_text("{}", "utf-8")
    assert watch.main(["plan", "--report", str(report)]) == watch.EXIT_BROKEN
    assert "has no 'upstreams'" in capsys.readouterr().err


def test_the_reader_takes_what_the_tools_own_report_writer_writes(tmp_path: Path) -> None:
    results = (
        Result(
            Point.CLAUDE_CODE,
            "2.1.337",
            "read-sessions",
            Status.PASS,
            ("3 file(s) read",),
            source="live",
        ),
        Result(
            Point.CLAUDE_CODE,
            "2.1.337",
            "record-types",
            Status.DRIFT,
            ("`holo-frame` in 1 record(s)",),
            (FixHere("conformance/known_shapes.json", "claude_code.record_types", "list it"),),
            source="live",
        ),
        Result(Point.ENGINE, None, "engine", Status.NOT_RUN, ("the lake did not open",)),
    )
    report = Report(
        options=Options(
            repo_root=ROOT,
            workdir=tmp_path,
            agents=(AgentSource.CLAUDE_CODE,),
            sources=("live",),
            legs=("shapes", "convert", "engine"),
        ),
        pins={"claude-code": "2.1.336"},
        session_sets=(),
        session_versions=(),
        sources=("live",),
        legs=("shapes", "convert", "engine"),
        results=results,
    )
    assert report.to_json()["schema"] == watch.TOOL_REPORT_SCHEMA
    task = watch.RECIPES["claude-code"].tasks[0]
    path = tmp_path / f"{watch.report_stem('claude-code', '2.1.337', task)}.json"
    path.write_text(report.to_json_text(), "utf-8")
    found = watch.read_tool_run(tmp_path, "claude-code", "2.1.337", task)
    assert (found.exit_code, found.passed, found.drift, found.not_run) == (
        report.exit_code,
        1,
        1,
        1,
    )
    assert [(row.status, row.point, row.version, row.check, row.source) for row in found.rows] == [
        ("drift", "claude-code", "2.1.337", "record-types", "live"),
        ("not-run", "engine", "", "engine", ""),
    ]
    assert found.rows[0].fixes == (
        ("conformance/known_shapes.json", "claude_code.record_types", "list it"),
    )
    assert found.rows[1].evidence == ("the lake did not open",)
    # The codes this script calls results are the tool's own three.
    assert {watch.TOOL_EXIT_PASS, watch.TOOL_EXIT_DRIFT, watch.TOOL_EXIT_NOT_RUN} == {0, 1, 3}


def _cut_short(report: dict[str, Any]) -> None:
    report["results"] = report["results"][:1]


def _summary_says_pass(report: dict[str, Any]) -> None:
    report["summary"] = {"pass": 9, "drift": 0, "not_run": 0, "exit_code": 0}


def _another_schema(report: dict[str, Any]) -> None:
    report["schema"] = 2


def _a_status_nobody_defined(report: dict[str, Any]) -> None:
    report["results"][0]["status"] = "skipped"


def _a_count_that_is_true(report: dict[str, Any]) -> None:
    report["summary"]["drift"] = True


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        (_cut_short, "its summary says"),
        (_summary_says_pass, "its summary says"),
        (_another_schema, "has schema 2"),
        (_a_status_nobody_defined, "status is 'skipped'"),
        (_a_count_that_is_true, "is not a count"),
    ],
)
def test_a_tool_report_that_disagrees_with_itself_is_refused(
    tmp_path: Path, damage: Callable[[dict[str, Any]], None], message: str
) -> None:
    task = watch.RECIPES["codex"].tasks[0]
    report = _tool_report([*_passing_rows(), _drift_row()])
    damage(report)
    (tmp_path / "codex-0.175.0-live.json").write_text(json.dumps(report), "utf-8")
    with pytest.raises(watch.ConformError, match=message):
        watch.read_tool_run(tmp_path, "codex", "0.175.0", task)
    with pytest.raises(watch.ConformError, match="cannot read"):
        watch.read_tool_run(tmp_path, "codex", "0.176.0", task)


class _Runner:
    """Stands in for running a command: npm, node, an installed CLI, and `mise run`.

    ``tool`` maps a version to what the tool does for it: the rows of the report it writes,
    or an exit code with no report. ``npm`` maps a version to npm's exit code, and
    ``reports_version`` to what the installed CLI prints for `--version`.
    """

    def __init__(
        self,
        tool: dict[str, Sequence[dict[str, Any]] | int],
        *,
        npm: dict[str, int] | None = None,
        reports_version: dict[str, str] | None = None,
        exit_code: dict[str, int] | None = None,
    ) -> None:
        self.tool = tool
        self.npm = npm or {}
        self.reports_version = reports_version or {}
        self.exit_code = exit_code or {}
        self.calls: list[list[str]] = []

    def __call__(self, argv: Sequence[str], timeout: float) -> tuple[int, str]:
        assert timeout > 0
        call = list(argv)
        self.calls.append(call)
        if call[0] == "npm":
            return self.npm.get(call[-1].rpartition("@")[2], 0), "added 2 packages"
        if call[0] == "node":
            return 0, ""
        if call[-1] == "--version":
            version = Path(call[0]).parents[2].name.rpartition("-")[2]
            return 0, self.reports_version.get(version, f"{version} (a CLI)")
        assert call[:2] == ["mise", "run"]
        version = call[call.index("--json-out") - 1]
        outcome = self.tool[version]
        if isinstance(outcome, int):
            return outcome, ""
        report = _tool_report(outcome)
        Path(call[call.index("--json-out") + 1]).write_text(json.dumps(report), "utf-8")
        Path(call[call.index("--markdown-out") + 1]).write_text("# Conformance report\n", "utf-8")
        reported = int(report["summary"]["exit_code"])
        return self.exit_code.get(version, reported), "# Conformance report\n"


def test_each_selected_release_is_installed_and_run_through_the_tool_oldest_first(
    tmp_path: Path,
) -> None:
    out, tools = tmp_path / "out", tmp_path / "tools"
    out.mkdir()
    not_run = _row(
        "sessions", "not-run", version=None, evidence=["claude exited 1 in scenario plain-text"]
    )
    runner = _Runner(
        {
            "2.1.337": _passing_rows(),
            "2.1.339": [*_passing_rows(), _drift_row()],
            "2.1.341": [not_run],
        }
    )
    pending = ["2.1.337", "2.1.339", "2.1.340", "2.1.341"]
    findings = watch.run_conformance("claude-code", pending, 3, out, tools, runner)
    assert [(release.version, release.status) for release in findings.releases] == [
        ("2.1.337", "tested"),
        ("2.1.339", "tested"),
        ("2.1.340", "skipped"),
        ("2.1.341", "tested"),
    ]
    assert findings.failed() == []
    # Drift and a check that did not run are results, not failures of the run.
    assert [found.exit_code for release in findings.releases for found in release.runs] == [0, 1, 3]
    prefix = tools / "claude-2.1.337"
    binary = prefix / "node_modules" / ".bin" / "claude"
    assert runner.calls[:4] == [
        [
            "npm",
            "install",
            "--prefix",
            str(prefix),
            "--no-audit",
            "--no-fund",
            "--ignore-scripts",
            "--loglevel=error",
            "@anthropic-ai/claude-code@2.1.337",
        ],
        ["node", str(prefix / "node_modules" / "@anthropic-ai" / "claude-code" / "install.cjs")],
        [str(binary), "--version"],
        [
            "mise",
            "run",
            "conformance:claude-code",
            "--source",
            "live",
            "--claude-bin",
            str(binary),
            "--claude-code-version",
            "2.1.337",
            "--json-out",
            str(out / "claude-code-2.1.337-live.json"),
            "--markdown-out",
            str(out / "claude-code-2.1.337-live.md"),
        ],
    ]
    assert [call[-1] for call in runner.calls if call[0] == "npm"] == [
        f"@anthropic-ai/claude-code@{version}" for version in ("2.1.337", "2.1.339", "2.1.341")
    ]
    manifest = json.loads(json.dumps(watch.manifest_json(findings)))
    assert manifest["upstream"] == "claude-code"
    assert manifest["cap"] == 3
    assert [(release["version"], release["status"]) for release in manifest["releases"]] == [
        ("2.1.337", "tested"),
        ("2.1.339", "tested"),
        ("2.1.340", "skipped"),
        ("2.1.341", "tested"),
    ]
    assert manifest["releases"][1]["runs"] == [
        {
            "name": "live",
            "task": "conformance:claude-code",
            "exit_code": 1,
            "report": "claude-code-2.1.339-live.json",
        }
    ]
    # What was written reads back as what was found.
    (out / "conform-claude-code.json").write_text(json.dumps(manifest), "utf-8")
    assert watch.read_findings(out, "claude-code", pending) == findings


def test_codex_is_installed_without_a_setup_script_and_harbor_is_not_installed_at_all(
    tmp_path: Path,
) -> None:
    out, tools = tmp_path / "out", tmp_path / "tools"
    out.mkdir()
    runner = _Runner({"0.175.0": _passing_rows()})
    findings = watch.run_conformance("codex", ["0.175.0"], 3, out, tools, runner)
    assert [call[0] for call in runner.calls[:2]] == [
        "npm",
        str(tools / "codex-0.175.0/node_modules/.bin/codex"),
    ]
    assert runner.calls[0][-1] == "@openai/codex@0.175.0"
    assert runner.calls[2][2:10] == [
        "conformance:codex",
        "--source",
        "live",
        "--codex-bin",
        str(tools / "codex-0.175.0/node_modules/.bin/codex"),
        "--codex-version",
        "0.175.0",
        "--json-out",
    ]
    assert findings.failed() == []

    runner = _Runner(
        {
            "0.25.0": _passing_rows(),
            "0.28.0": [
                _row(
                    "vendored-models",
                    "drift",
                    point="atif",
                    version="0.28.0",
                    source=None,
                    fixes=[
                        (
                            "packages/atif-converter/src/atif_converter/domain/atif/trajectory.py",
                            None,
                            "re-vendor",
                        )
                    ],
                )
            ],
        }
    )
    findings = watch.run_conformance("harbor", ["0.28.0", "0.25.0"], 3, out, tools, runner)
    # Two runs per release, the ATIF leg and the engine leg, and nothing installed.
    assert [call[:5] for call in runner.calls] == [
        ["mise", "run", "conformance:atif", "--harbor-version", "0.25.0"],
        ["mise", "run", "conformance:engine", "--harbor-version", "0.25.0"],
        ["mise", "run", "conformance:atif", "--harbor-version", "0.28.0"],
        ["mise", "run", "conformance:engine", "--harbor-version", "0.28.0"],
    ]
    assert sorted(path.name for path in out.glob("harbor-*.json")) == [
        "harbor-0.25.0-atif.json",
        "harbor-0.25.0-engine.json",
        "harbor-0.28.0-atif.json",
        "harbor-0.28.0-engine.json",
    ]
    assert [[found.task.name for found in release.runs] for release in findings.releases] == [
        ["atif", "engine"],
        ["atif", "engine"],
    ]

    # The atif SDK is not installed either: the tool asks that release's adapters itself.
    runner = _Runner({"2.0.0": _passing_rows()})
    findings = watch.run_conformance("atif", ["2.0.0"], 3, out, tools, runner)
    assert [call[:5] for call in runner.calls] == [
        ["mise", "run", "conformance:oracle", "--atif-version", "2.0.0"],
    ]
    assert sorted(path.name for path in out.glob("atif-*.json")) == ["atif-2.0.0-oracle.json"]
    assert findings.failed() == []
    with pytest.raises(watch.ConformError, match="no conformance run is defined"):
        watch.run_conformance("other", ["1.0.0"], 3, out, tools, runner)


@pytest.mark.parametrize(
    ("runner", "reason"),
    [
        (_Runner({}, npm={"0.175.0": 1}), "npm install of @openai/codex@0.175.0 exited 1"),
        (
            _Runner({}, reports_version={"0.175.0": "codex-cli 0.174.0"}),
            "does not report version 0.175.0",
        ),
        # 10.175.0 and 0.175.01 are other versions, however they are printed.
        (_Runner({}, reports_version={"0.175.0": "codex-cli 10.175.0"}), "does not report version"),
        (_Runner({"0.175.0": 2}), "exited 2, which is not a result of the tool"),
        (_Runner({"0.175.0": 124}), "exited 124, which is not a result of the tool"),
        # A traceback exits 1 as drift does; the report that is not there tells them apart.
        (_Runner({"0.175.0": 1}), "exited 1 and its report cannot be used"),
        (
            _Runner({"0.175.0": [_drift_row()]}, exit_code={"0.175.0": 0}),
            "exited 0 and its report says 1",
        ),
    ],
    ids=[
        "npm fails",
        "another version installed",
        "a version that only contains the one asked for",
        "a usage error",
        "a timeout",
        "exit 1 with no report",
        "an exit code the report contradicts",
    ],
)
def test_a_release_that_cannot_be_run_is_a_failure_and_never_a_finding(
    tmp_path: Path, runner: _Runner, reason: str
) -> None:
    out = tmp_path / "out"
    out.mkdir()
    runner.tool.setdefault("0.176.0", _passing_rows())
    findings = watch.run_conformance(
        "codex", ["0.175.0", "0.176.0"], 3, out, tmp_path / "t", runner
    )
    failed, later = findings.releases
    assert (failed.version, failed.status) == ("0.175.0", "failed")
    assert reason in failed.reason
    assert failed.runs == ()
    # The next release is still run: one that fails says nothing about the others.
    assert (later.version, later.status) == ("0.176.0", "tested")
    assert findings.failed() == ["0.175.0"]
    summary = watch.render_conformance(findings)
    assert "| 0.175.0 | could not be run; see the workflow run |" in summary
    assert f"- 0.175.0: {failed.reason}" in summary


def test_a_command_is_run_without_the_token_and_reports_a_timeout_and_a_missing_program(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "planted-token")
    monkeypatch.setenv("GH_TOKEN", "planted-token")
    monkeypatch.setenv("KEPT", "kept")
    show = "import os; print(os.environ.get('GITHUB_TOKEN'), os.environ.get('GH_TOKEN'), os.environ['KEPT'], os.getcwd())"
    assert watch.execute([sys.executable, "-c", show], 30) == (0, f"None None kept {ROOT}\n")
    assert watch.execute([sys.executable, "-c", "import sys; sys.exit(3)"], 30) == (3, "")
    assert watch.execute([sys.executable, "-c", "import time; time.sleep(30)"], 0.2) == (124, "")
    assert watch.execute([str(ROOT / "no-such-program")], 30) == (127, "")
    errors = capfd.readouterr().err
    assert "did not finish in 0 s" in errors
    assert "cannot start" in errors


def _gone(pid: int) -> bool:
    """True once process ``pid`` has ended, reaped or not."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    try:
        state = Path(f"/proc/{pid}/stat").read_text("utf-8").rpartition(")")[2].split()[0]
    except (FileNotFoundError, ProcessLookupError):
        # It ended and was reaped between the signal and the read: before the file was
        # opened the entry is missing, and after it the read reports no such process.
        return True
    return state == "Z"


@pytest.mark.parametrize("reaped", [FileNotFoundError, ProcessLookupError])
def test_a_process_reaped_while_its_state_is_read_counts_as_gone(
    monkeypatch: pytest.MonkeyPatch, reaped: type[OSError]
) -> None:
    # This process answers the signal, so only the read can say it ended.
    assert not _gone(os.getpid())

    def read_text(self: Path, *args: object, **kwargs: object) -> str:
        raise reaped(str(self))

    monkeypatch.setattr(Path, "read_text", read_text)
    assert _gone(os.getpid())


def test_a_command_that_runs_out_of_time_takes_what_it_started_with_it(tmp_path: Path) -> None:
    # `mise run` starts the tool, which starts a CLI: the child here starts a grandchild
    # that would sleep on, writes down its pid, and waits.
    pid_file = tmp_path / "grandchild.pid"
    child = (
        "import pathlib, subprocess, sys, time\n"
        "grandchild = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(grandchild.pid))\n"
        "time.sleep(60)\n"
    )
    started = time.monotonic()
    assert watch.execute([sys.executable, "-c", child], 3) == (124, "")
    assert time.monotonic() - started < 30
    pid = int(pid_file.read_text("utf-8"))
    deadline = time.monotonic() + 10
    while not _gone(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _gone(pid), "the grandchild outlived the command that started it"


def test_conform_writes_the_reports_a_manifest_and_a_summary_and_fails_only_on_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _, document = _pending()
    report = tmp_path / "report.json"
    report.write_text(json.dumps(document), "utf-8")
    out = tmp_path / "out"
    argv = ["conform", "--report", str(report), "--out", str(out), "--tools", str(tmp_path / "t")]
    monkeypatch.setattr(watch, "execute", _Runner({"0.175.0": [*_passing_rows(), _drift_row()]}))
    # Drift is a result: the reports are written and the command succeeds.
    assert watch.main([*argv, "--upstream", "codex"]) == 0
    assert sorted(path.name for path in out.iterdir()) == [
        "codex-0.175.0-live.json",
        "codex-0.175.0-live.md",
        "conform-codex.json",
        "conform-codex.md",
    ]
    summary = capsys.readouterr().out
    assert summary == (out / "conform-codex.md").read_text("utf-8")
    assert "| 0.175.0 | `mise run conformance:codex --source live` | drift | 1 | 0 | 8 |" in summary
    assert (
        "fix here: conformance/known_shapes.json, claude_code.record_types: list `holo-frame`"
        in summary
    )

    monkeypatch.setattr(watch, "execute", _Runner({}, npm={"0.175.0": 1}))
    assert watch.main([*argv, "--upstream", "codex"]) == watch.EXIT_BROKEN
    manifest = json.loads((out / "conform-codex.json").read_text("utf-8"))
    assert manifest["releases"][0]["status"] == "failed"
    assert "## Could not be run" in capsys.readouterr().out

    assert watch.main([*argv, "--upstream", "other"]) == watch.EXIT_BROKEN
    assert "has no upstream 'other'" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        watch.main([*argv, "--upstream", "codex", "--cap", "0"])


def test_a_tool_report_reaches_an_issue_with_its_drift_row_and_fix_here_inside_a_fence(
    tmp_path: Path,
) -> None:
    reports, _ = _pending()
    hostile = _row(
        "keys",
        "drift",
        evidence=[
            "key `x` seen; thanks @example-author, see #65420 and ```",
            "second line\n### Checklist",
        ],
        fixes=[
            ("conformance/known_shapes.json", "claude_code.keys.@example-author", "list ``` it")
        ],
    )
    findings = _findings(tmp_path, [*_passing_rows(), _drift_row(), hostile])
    body = watch.issue_body(reports["codex"], findings)
    # The planted drift row is there with both places to edit, in the order the tool gave.
    assert "drift: claude-code 2.1.337: record-types (live sessions)" in body
    assert (
        f"  - `holo-frame` in 1 record(s), first in live/claude-code/projects/demo/{_SESSION}.jsonl"
        in body
    )
    assert (
        "  fix here: conformance/known_shapes.json, claude_code.record_types: list `holo-frame`"
        in body
    )
    assert (
        "  fix here: packages/atif-converter/src/atif_converter/domain/fidelity.py, RecordType"
        in body
    )
    outside = _outside_fences(body)
    # Outside a fence: this script's words, the run's command and its counts.
    assert "### What the conformance tool found" in outside
    assert "| 0.175.0 | `mise run conformance:codex --source live` | drift | 2 | 0 | 8 |" in outside
    assert "**0.175.0**, `mise run conformance:codex --source live`" in outside
    # Nothing a tool report holds is outside one: no check name, no evidence, no file to fix.
    for inside in (
        "record-types",
        "holo-frame",
        "known_shapes.json, claude_code",
        "fidelity.py",
        "thanks",
        "second line",
    ):
        assert inside in body
        assert inside not in outside, inside
    assert "@" not in outside
    assert re.search(r"#\d", outside) is None
    # A line break in a tool string cannot start a heading, and the checklist is still last.
    assert outside.count("### Checklist") == 1
    assert body.index("### What the conformance tool found") < body.index(
        "### Releases since the pin"
    )
    assert body.rstrip().endswith(f"- [ ] {reports['codex'].pin.checklist[-1]}")
    assert watch.marker_state(body, "codex")


def test_a_live_leg_that_did_not_run_is_shown_as_not_run_with_its_reason(tmp_path: Path) -> None:
    reports, _ = _pending()
    reason = "codex 0.175.0 exited 1 in scenario plain-text; the stand-in saw no request"
    not_run = _row(
        "sessions",
        "not-run",
        point="codex",
        version=None,
        evidence=[reason],
        fixes=[("conformance/atif_conformance/sources/live_codex.py", None, "")],
    )
    body = watch.issue_body(reports["codex"], _findings(tmp_path, [not_run]))
    assert (
        "| 0.175.0 | `mise run conformance:codex --source live` | not checked in full | 0 | 1 | 0 |"
        in body
    )
    assert f"not run: codex: sessions (live sessions)\n  - {reason}\n" in body
    assert "  fix here: conformance/atif_conformance/sources/live_codex.py\n" in body
    # Never a pass, and never drift: nothing was looked at.
    assert "the chain holds" not in body
    assert "| drift |" not in body
    assert reason not in _outside_fences(body)


def test_a_release_past_the_cap_is_named_as_not_run_and_a_clean_run_has_no_block(
    tmp_path: Path,
) -> None:
    reports, _ = _pending()
    statuses = {"2.1.337": "tested", "2.1.339": "tested", "2.1.340": "skipped", "2.1.341": "tested"}
    _write_manifest(tmp_path, "claude-code", statuses)
    for version in ("2.1.337", "2.1.339", "2.1.341"):
        _write_tool_report(tmp_path, "claude-code", version, "live", _passing_rows())
    findings = watch.read_findings(tmp_path, "claude-code", list(statuses))
    body = watch.issue_body(reports["claude-code"], findings)
    assert "| 2.1.340 | not run: more than 3 releases are pending" in body
    assert body.count("| the chain holds | 0 | 0 | 8 |") == 3
    section = body[
        body.index("### What the conformance tool found") : body.index("### Releases since")
    ]
    assert "```" not in section
    assert "up to 3 a run with the newest always among them" in section


def test_the_state_moves_when_a_tool_result_changes_and_holds_when_only_evidence_does(
    tmp_path: Path,
) -> None:
    reports, _ = _pending()
    codex = reports["codex"]

    def state(name: str, rows: Sequence[dict[str, Any]]) -> str:
        body = watch.issue_body(codex, _findings(tmp_path / name, rows))
        found = watch.marker_state(body, "codex")
        assert found
        return str(found)

    drift = state("drift", [*_passing_rows(), _drift_row()])
    # The same finding from another day's recording: another file name, another count of
    # passing rows, another line of evidence. The issue is left as it is.
    again = _drift_row(session=_OTHER_SESSION)
    again["evidence"].append("seen again in a second record")
    assert again["evidence"] != _drift_row()["evidence"]
    assert state("again", [*_passing_rows(11), again]) == drift
    # A result that changed is another state: the drift is gone, a row drifted that had
    # passed, a check could not run, the tool names another edit, the row ran over another
    # source, or the release was tested at all.
    changed = {
        "fixed": _passing_rows(),
        "a second drift row": [
            *_passing_rows(),
            _drift_row(),
            _row(
                "keys", "drift", fixes=[("conformance/known_shapes.json", "claude_code.keys", "")]
            ),
        ],
        "not run": [*_passing_rows(), _row("record-types", "not-run", evidence=["no session"])],
        "another edit": [*_passing_rows(), _drift_row(name="holo-deck")],
        "another source": [*_passing_rows(), {**_drift_row(), "source": "fixtures"}],
    }
    states = {name: state(name.replace(" ", "-"), rows) for name, rows in changed.items()}
    assert drift not in states.values()
    assert len(set(states.values())) == len(states)
    without_tool = watch.marker_state(watch.issue_body(codex), "codex")
    assert without_tool not in {drift, *states.values()}
    # And the upstream half still counts: the same tool result under another release list.
    later = replace(codex.pending[0], version="0.176.0", tag="rust-v0.176.0")
    grown = replace(codex, pending=[*codex.pending, later], newest="0.176.0")
    findings = _findings(tmp_path / "grown", [*_passing_rows(), _drift_row()])
    assert watch.marker_state(watch.issue_body(grown, findings), "codex") != drift


def test_the_state_of_an_issue_without_tool_findings_is_the_digest_of_its_title_and_text() -> None:
    reports, _ = _pending()
    for key, report in reports.items():
        marker, _, text = watch.issue_body(report).partition("\n")
        digest = hashlib.sha256(f"{watch.issue_title(report)}\n{text}".encode()).hexdigest()[:16]
        assert marker == f"<!-- conformance-release-watch upstream={key} state={digest} -->"


def test_a_flood_of_tool_rows_stays_under_the_limit_and_says_where_the_rest_is(
    tmp_path: Path,
) -> None:
    reports, _ = _pending()
    long_line = "a record type " + "x" * 600
    rows = [
        _row(
            f"check-{index}",
            "drift",
            evidence=[long_line] * 30,
            fixes=[("conformance/known_shapes.json", "claude_code", long_line)] * 9,
        )
        for index in range(300)
    ]
    findings = _findings(tmp_path, rows)
    body = watch.issue_body(reports["codex"], findings)
    assert len(body) <= watch.ISSUE_BODY_LIMIT
    section = body[
        body.index("### What the conformance tool found") : body.index("### Releases since")
    ]
    assert len(section) <= watch.TOOL_SECTION_LIMIT + 1
    assert (
        "| 0.175.0 | `mise run conformance:codex --source live` | drift | 300 | 0 | 0 |" in section
    )
    assert "more row(s) are in the report artifact." in section
    assert "x" * 500 not in body
    assert "### Checklist" in body
    # Fewer rows are cut before any row loses its fix-here lines, which are capped per row.
    roomy = "\n".join(watch._render_tool(findings, 2, 1)).splitlines()
    assert sum(1 for line in roomy if line.startswith("  fix here: ")) == 2 * watch.TOOL_FIX_CAP
    assert "  - 29 more evidence line(s) are in the report" in roomy
    assert "298 more row(s) are in the report artifact." in roomy


def test_a_report_read_back_from_json_renders_the_issue_the_check_rendered() -> None:
    reports, document = _pending()
    by_key = dict(watch.report_upstreams(document))
    assert set(by_key) == set(reports)
    for key, report in reports.items():
        rebuilt = watch.upstream_from_json(key, by_key[key])
        assert rebuilt.pin.checklist == report.pin.checklist
        assert watch.issue_title(rebuilt) == by_key[key]["issue"]["title"]
        assert watch.issue_body(rebuilt) == by_key[key]["issue"]["body"] == watch.issue_body(report)
        assert rebuilt.issue_wanted() == by_key[key]["issue_wanted"] == "open"
    # An upstream with unknown wire names and an enum that moved comes back whole as well.
    shapes = json.loads(KNOWN_SHAPES.read_text("utf-8"))
    del shapes["codex"]["response_item_types"]["agent_message"]
    routes = _routes()
    del routes[f"https://raw.githubusercontent.com/openai/codex/rust-v0.175.0/{PAYLOAD_PATH}"]
    reports, code = _run(_pins(), routes, shapes)
    document = json.loads(
        json.dumps(watch.report_json(list(reports.values()), code, "2026-12-09T00:00:00Z"))
    )
    codex = dict(watch.report_upstreams(document))["codex"]
    assert watch.issue_body(watch.upstream_from_json("codex", codex)) == codex["issue"]["body"]
    with pytest.raises(watch.UpstreamFormatError, match="has no 'checklist'"):
        watch.upstream_from_json(
            "codex", {key: value for key, value in codex.items() if key != "checklist"}
        )


def _all_results(directory: Path) -> None:
    """Conformance results for every pending release of :func:`_pending`."""
    statuses = {"2.1.337": "tested", "2.1.339": "tested", "2.1.340": "skipped", "2.1.341": "tested"}
    _write_manifest(directory, "claude-code", statuses)
    for version in ("2.1.337", "2.1.339", "2.1.341"):
        _write_tool_report(directory, "claude-code", version, "live", _passing_rows())
    _write_manifest(directory, "codex", {"0.175.0": "tested"})
    _write_tool_report(directory, "codex", "0.175.0", "live", [*_passing_rows(), _drift_row()])
    _write_manifest(directory, "harbor", {"0.25.0": "tested", "0.28.0": "tested"})
    for version in ("0.25.0", "0.28.0"):
        for task in ("atif", "engine"):
            _write_tool_report(directory, "harbor", version, task, _passing_rows(3))
    _write_manifest(directory, "atif", {"2.0.0": "tested"})
    _write_tool_report(directory, "atif", "2.0.0", "oracle", _passing_rows(20))


def test_the_tool_findings_are_put_into_each_open_issue_and_into_no_other(tmp_path: Path) -> None:
    reports, document = _pending()
    _all_results(tmp_path)
    merged, problems = watch.with_tool_findings(document, tmp_path)
    assert problems == []
    by_key = dict(watch.report_upstreams(merged))
    for key, report in reports.items():
        issue = by_key[key]["issue"]
        findings = watch.read_findings(
            tmp_path, key, [release.version for release in report.pending]
        )
        assert issue["title"] == watch.issue_title(report)
        assert issue["body"] == watch.issue_body(report, findings)
        assert "### What the conformance tool found" in issue["body"]
        assert by_key[key]["issue_wanted"] == "open"
    assert "fix here: conformance/known_shapes.json" in by_key["codex"]["issue"]["body"]
    assert (
        "`mise run conformance:engine` | the chain holds | 0 | 0 | 3 |"
        in by_key["harbor"]["issue"]["body"]
    )
    # The report itself is not changed, and the plan made from the merged one writes them.
    assert "What the conformance tool found" not in json.dumps(document)
    actions = watch.plan_issue_actions(merged, [])
    assert [(action.kind, action.upstream) for action in actions] == [
        ("create", "claude-code"),
        ("create", "codex"),
        ("create", "harbor"),
        ("create", "atif"),
    ]
    assert actions[1].body == by_key["codex"]["issue"]["body"]
    assert (
        "`mise run conformance:oracle` | the chain holds | 0 | 0 | 20 |"
        in by_key["atif"]["issue"]["body"]
    )

    # An upstream with nothing pending has no results to wait for and is left as `check`
    # made it: closed here, and open without a tool section when only its enums differ.
    current, code = _run(_pins(harbor="0.28.0"))
    document = json.loads(
        json.dumps(watch.report_json(list(current.values()), code, "2026-12-09T00:00:00Z"))
    )
    merged, problems = watch.with_tool_findings(document, tmp_path / "absent")
    assert (merged, problems) == (document, [])


def _no_manifest(directory: Path) -> None:
    (directory / "conform-codex.json").unlink()


def _a_failed_release(directory: Path) -> None:
    _write_manifest(directory, "codex", {"0.175.0": "failed"})


def _another_release(directory: Path) -> None:
    _write_manifest(directory, "codex", {"0.176.0": "tested"})


def _no_tool_report(directory: Path) -> None:
    (directory / "codex-0.175.0-live.json").unlink()


def _a_manifest_for_another_upstream(directory: Path) -> None:
    (directory / "conform-codex.json").write_bytes((directory / "conform-harbor.json").read_bytes())


def _a_status_from_elsewhere(directory: Path) -> None:
    _write_manifest(directory, "codex", {"0.175.0": "passed"})


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        (_no_manifest, "there is no conformance result for codex"),
        (_a_failed_release, "the tool could not be run on codex 0.175.0"),
        (_another_release, "covers 0.176.0, and the report lists 0.175.0 as pending"),
        (_no_tool_report, "cannot read"),
        (_a_manifest_for_another_upstream, "has upstream 'harbor'"),
        (_a_status_from_elsewhere, "lists release 0.175.0 as 'passed'"),
    ],
)
def test_an_upstream_whose_conformance_results_cannot_be_used_keeps_its_issue(
    tmp_path: Path, damage: Callable[[Path], None], message: str
) -> None:
    _, document = _pending()
    _all_results(tmp_path)
    damage(tmp_path)
    merged, problems = watch.with_tool_findings(document, tmp_path)
    by_key = dict(watch.report_upstreams(merged))
    assert (by_key["codex"]["issue_wanted"], by_key["codex"]["issue"]) == ("untouched", None)
    assert len(problems) == 1
    assert problems[0].startswith("codex: ")
    assert message in problems[0]
    assert problems[0].endswith("; its issue is left as it is")
    # The other three are written as usual, and an open Codex issue is neither rewritten
    # nor closed.
    open_issue = _issue(3, "codex", state=_EARLIER_STATE)
    actions = watch.plan_issue_actions(merged, [open_issue])
    assert [(action.kind, action.upstream) for action in actions] == [
        ("create", "claude-code"),
        ("create", "harbor"),
        ("create", "atif"),
    ]


# --- the command ----------------------------------------------------------------------------------


def test_check_writes_both_reports_and_returns_the_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fetch = _fetcher(_routes())

    def http_fetch(url: str, *, token: str | None = None) -> bytes:
        return fetch(url)

    monkeypatch.setattr(watch, "http_fetch", http_fetch)
    json_out, markdown_out = tmp_path / "report.json", tmp_path / "report.md"
    code = watch.main(
        [
            "check",
            "--pins",
            str(FIXTURES / "pins.json"),
            "--terms",
            str(FIXTURES / "terms.json"),
            "--json-out",
            str(json_out),
            "--markdown-out",
            str(markdown_out),
        ]
    )
    # The fixture pins against the fixture upstreams: harbor is behind, nothing else is.
    assert code == watch.EXIT_PENDING
    document = json.loads(json_out.read_text("utf-8"))
    assert document["exit_code"] == watch.EXIT_PENDING
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", document["generated_at"])
    assert [upstream["status"] for upstream in document["upstreams"]] == [
        "current",
        "current",
        "pending",
        "current",
    ]
    assert markdown_out.read_text("utf-8") == capsys.readouterr().out


def test_a_data_file_that_cannot_be_read_is_exit_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert watch.main(["check", "--pins", str(tmp_path / "absent.json")]) == watch.EXIT_BROKEN
    assert "cannot read" in capsys.readouterr().err
    broken = tmp_path / "shapes.json"
    broken.write_text("{", "utf-8")
    assert watch.main(["check", "--known-shapes", str(broken)]) == watch.EXIT_BROKEN
    assert "is not JSON" in capsys.readouterr().err


def test_issues_refuses_a_repository_that_is_not_owner_and_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report = tmp_path / "report.json"
    report.write_text(json.dumps(_report(codex="closed")), "utf-8")
    argv = ["issues", "--report", str(report), "--repository", "not a repository"]
    assert watch.main(argv) == watch.EXIT_BROKEN
    assert "--repository must be OWNER/NAME" in capsys.readouterr().err


def test_issues_in_a_dry_run_prints_the_plan_and_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[str] = []

    def api(method: str, path: str, payload: Any) -> Any:
        calls.append(method)
        return [_issue(5, "harbor", state=_EARLIER_STATE), _issue(4, "codex", closed=True)]

    def github_api(_token: str | None) -> Callable[[str, str, Any], Any]:
        return api

    monkeypatch.setattr(watch, "github_api", github_api)
    report = tmp_path / "report.json"
    report.write_text(json.dumps(_report(codex="open", harbor="open")), "utf-8")
    argv = ["issues", "--report", str(report), "--repository", "owner/name", "--dry-run"]
    assert watch.main(argv) == 0
    assert capsys.readouterr().out == "codex: would leave closed #4\nharbor: would update #5\n"
    assert calls == ["GET"]


def test_issues_with_conformance_results_writes_them_and_fails_when_some_are_unusable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[tuple[str, str, Any]] = []

    def api(method: str, path: str, payload: Any) -> Any:
        calls.append((method, path, payload))
        return [] if method == "GET" else {"number": 50 + len(calls)}

    def github_api(_token: str | None) -> Callable[[str, str, Any], Any]:
        return api

    monkeypatch.setattr(watch, "github_api", github_api)
    _, document = _pending()
    report = tmp_path / "report.json"
    report.write_text(json.dumps(document), "utf-8")
    results = tmp_path / "results"
    _all_results(results)
    argv = ["issues", "--report", str(report), "--repository", "owner/name"]

    assert watch.main([*argv, "--conform", str(results), "--dry-run", "--show-bodies"]) == 0
    printed = capsys.readouterr().out
    assert printed.startswith(
        "claude-code: would create 'Conformance watch: Claude Code 2.1.341 is newer than the verified 2.1.336'\n"
        "codex: would create 'Conformance watch: Codex 0.175.0 is newer than the verified 0.174.0'\n"
        "harbor: would create 'Conformance watch: harbor 0.28.0 is newer than the verified 0.24.0'\n"
        "atif: would create 'Conformance watch: atif 2.0.0 is newer than the verified 1.8.0'\n"
        "\n--- claude-code: Conformance watch: Claude Code 2.1.341 is newer than the verified 2.1.336\n\n"
        "<!-- conformance-release-watch upstream=claude-code state="
    )
    assert printed.count("### What the conformance tool found") == 4
    assert "fix here: conformance/known_shapes.json, claude_code.record_types" in printed
    assert [method for method, _, _ in calls] == ["GET"]

    # Without --conform the issues are the ones `check` rendered, as before.
    assert watch.main([*argv, "--dry-run", "--show-bodies"]) == 0
    assert "What the conformance tool found" not in capsys.readouterr().out

    # One upstream's results are gone: the other three issues are opened, that one is left
    # alone, and the command fails so the gap is seen.
    calls.clear()
    (results / "conform-harbor.json").unlink()
    assert watch.main([*argv, "--conform", str(results)]) == watch.EXIT_BROKEN
    captured = capsys.readouterr()
    assert captured.out == "claude-code: opened #52\ncodex: opened #53\natif: opened #54\n"
    assert "harbor: there is no conformance result for harbor" in captured.err
    assert [(method, path) for method, path, _ in calls[1:]] == [
        ("POST", "/repos/owner/name/issues"),
        ("POST", "/repos/owner/name/issues"),
        ("POST", "/repos/owner/name/issues"),
    ]
    assert "### What the conformance tool found" in calls[1][2]["body"]


def test_a_missing_command_is_a_usage_error() -> None:
    done = subprocess.run(  # noqa: S603 - fixed interpreter and repository script
        [sys.executable, str(SCRIPT)], capture_output=True, text=True, check=False, cwd=ROOT
    )
    assert done.returncode == 2
    assert "usage:" in done.stderr

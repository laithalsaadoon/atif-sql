# SPDX-License-Identifier: Apache-2.0

"""`scripts/conformance_release_watch.py` finds pending releases, and never passes on a broken read.

The watch compares `.github/conformance-pins.json` with what Claude Code, Codex and harbor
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
"""

from __future__ import annotations

import email.message
import http.client
import importlib.util
import io
import json
import re
import subprocess
import sys
import urllib.error
import urllib.request
import urllib.response
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any, Self, override

import pytest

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


def test_the_committed_pins_load_and_name_three_upstreams() -> None:
    pins = {pin.key: pin for pin in watch.load_pins(PINS)}
    assert set(pins) == {"claude-code", "codex", "harbor"}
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
    # The allowlist sits in the conformance tool's tree, which is a path as a whole.
    assert KNOWN_SHAPES.is_relative_to(ROOT / "conformance")
    assert '- "conformance/**"' in workflow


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
    }
    assert code == watch.EXIT_PENDING
    assert [release.version for release in reports["harbor"].pending] == ["0.25.0", "0.28.0"]
    # Nothing pending for Codex, and the enums were still compared, at the pinned tag.
    assert [diff.ref for diff in reports["codex"].structure] == ["rust-v0.175.0"] * 2
    assert reports["codex"].unknown() == []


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
def test_only_https_on_the_three_upstream_hosts_is_fetched(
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
    ]
    for url in urls:
        assert watch.http_fetch(url, token="secret") == b"{}"
    assert seen[urls[0]]["authorization"] == "Bearer secret"
    assert "authorization" not in seen[urls[1]]
    assert "authorization" not in seen[urls[2]]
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
def test_a_redirect_off_the_three_hosts_or_off_https_is_refused_and_never_requested(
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


def test_a_missing_command_is_a_usage_error() -> None:
    done = subprocess.run(  # noqa: S603 - fixed interpreter and repository script
        [sys.executable, str(SCRIPT)], capture_output=True, text=True, check=False, cwd=ROOT
    )
    assert done.returncode == 2
    assert "usage:" in done.stderr

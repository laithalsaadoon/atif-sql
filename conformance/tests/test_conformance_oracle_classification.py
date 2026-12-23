# SPDX-License-Identifier: Apache-2.0

"""``conformance/oracle_differences.json`` and the matcher that holds a difference to it.

Two things are held here. The reader: a matcher states every fact of its
field's signature and nothing else, so an entry cannot accept a difference on
a neighboring field or under another condition, and a file that tries is
refused when it is read. And the committed file: every entry has what its
class requires, the SDK lines its evidence cites exist in the installed SDK,
and the release it cites is the pinned and the locked one.
"""

from __future__ import annotations

import copy
import importlib.metadata
import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest
from conformance_helpers import REPO_ROOT

from atif_conformance.oracle.classification import (
    CHECK_ACTION_FIELDS,
    CHECK_ACTIONS,
    CHECK_STEPS,
    CHECK_TOKENS,
    CLASSIFICATION_FILE,
    OURS_CARRIES_MORE,
    SIGNATURES,
    THEIRS_WRONG,
    ClassificationError,
    Tally,
    difference,
    load_classification,
    parse_classification,
)
from atif_conformance.pins import load_pins
from atif_converter.domain.agents import AgentSource

_FILE = REPO_ROOT / CLASSIFICATION_FILE


def _document() -> dict[str, Any]:
    """A small valid classification: one entry of each class."""
    return {
        "schema": 1,
        "atif_version": "2.0.0",
        "entries": [
            {
                "id": "claude-code/meta-step",
                "agent": "claude-code",
                "class": "ours-carries-more",
                "field": "a `user` step for an `isMeta` record",
                "matchers": [
                    {
                        "check": CHECK_STEPS,
                        "field": "step",
                        "when": {"side": "ours-only", "source": "user", "record": "user-meta"},
                    }
                ],
            },
            {
                "id": "codex/exec-as-shell-command",
                "agent": "codex",
                "class": "theirs-wrong",
                "evidence": {
                    "official": "A script is typed as a shell command.",
                    "sdk": ["atif/adapters/codex/steps.py:160"],
                    "raw": "A `custom_tool_call` named `exec`.",
                },
                "matchers": [
                    {
                        "check": CHECK_ACTION_FIELDS,
                        "field": "canonical.type",
                        "when": {"ours": "script_exec", "theirs": "shell_command"},
                    }
                ],
            },
        ],
    }


def _edited(edit: Any) -> dict[str, Any]:
    document = copy.deepcopy(_document())
    edit(document)
    return document


def _refused(edit: Any) -> str:
    with pytest.raises(ClassificationError) as raised:
        parse_classification(_edited(edit))
    return str(raised.value)


_META = difference(CHECK_STEPS, "step", "m-1", side="ours-only", source="user", record="user-meta")


class TestTheMatcher:
    def test_it_accepts_the_difference_it_states(self) -> None:
        classification = parse_classification(_document())
        accepted = classification.entry_for(AgentSource.CLAUDE_CODE, _META)
        assert accepted is not None
        assert (accepted[0].id, accepted[1]) == ("claude-code/meta-step", 0)

    @pytest.mark.parametrize(
        "neighbor",
        [
            # The same facts on another field of the same check.
            difference(CHECK_STEPS, "source", ours="ours-only", theirs="user", record="user-meta"),
            # The same field, one fact different, each fact in turn.
            difference(CHECK_STEPS, "step", side="theirs-only", source="user", record="user-meta"),
            difference(CHECK_STEPS, "step", side="ours-only", source="agent", record="user-meta"),
            difference(CHECK_STEPS, "step", side="ours-only", source="user", record="user"),
            # A field of the same name on another check.
            difference(CHECK_ACTIONS, "action", side="ours-only", record="user-meta"),
        ],
    )
    def test_it_cannot_accept_a_neighbor(self, neighbor: Any) -> None:
        classification = parse_classification(_document())
        assert classification.entry_for(AgentSource.CLAUDE_CODE, neighbor) is None

    def test_an_entry_is_about_one_agent(self) -> None:
        classification = parse_classification(_document())
        assert classification.entry_for(AgentSource.CODEX, _META) is None

    def test_the_subject_is_no_part_of_what_is_compared(self) -> None:
        classification = parse_classification(_document())
        other = difference(
            CHECK_STEPS, "step", "another-id", side="ours-only", source="user", record="user-meta"
        )
        assert classification.entry_for(AgentSource.CLAUDE_CODE, other) is not None

    def test_a_difference_carries_exactly_its_fields_signature(self) -> None:
        with pytest.raises(KeyError):
            difference(CHECK_STEPS, "step", side="ours-only", source="user")
        with pytest.raises(KeyError):
            difference(CHECK_STEPS, "no-such-field", side="ours-only")
        assert [name for name, _value in _META.facts] == list(SIGNATURES[CHECK_STEPS, "step"])


class TestTheTally:
    def test_an_unlisted_difference_is_unclassified_and_a_listed_one_is_counted(self) -> None:
        classification = parse_classification(_document())
        unlisted = difference(
            CHECK_TOKENS, "input_tokens", relation="ours-more", theirs="set", condition="-"
        )
        tally = Tally()
        tally.add(classification, AgentSource.CLAUDE_CODE, "one.jsonl", [_META, _META, unlisted])
        tally.add(classification, AgentSource.CLAUDE_CODE, "two.jsonl", [_META])
        assert tally.occurrences == {"claude-code/meta-step": 3}
        assert tally.sessions == {"claude-code/meta-step": {"one.jsonl", "two.jsonl"}}
        assert tally.by_check == {CHECK_STEPS: {"claude-code/meta-step": 3}}
        assert tally.unclassified == {"one.jsonl": [unlisted]}

    def test_a_matcher_that_matched_nothing_is_stale(self) -> None:
        def add_a_second_matcher(document: dict[str, Any]) -> None:
            document["entries"][0]["matchers"].append(
                {
                    "check": CHECK_STEPS,
                    "field": "step",
                    "when": {"side": "ours-only", "source": "user", "record": "user"},
                }
            )

        classification = parse_classification(_edited(add_a_second_matcher))
        entries = classification.for_agent(AgentSource.CLAUDE_CODE)
        tally = Tally()
        assert [(entry.id, matcher.when[2]) for entry, matcher in tally.stale(entries)] == [
            ("claude-code/meta-step", ("record", "user-meta")),
            ("claude-code/meta-step", ("record", "user")),
        ]
        tally.add(classification, AgentSource.CLAUDE_CODE, "one.jsonl", [_META])
        assert [matcher.when[2] for _entry, matcher in tally.stale(entries)] == [("record", "user")]


class TestAFileThatIsRefused:
    def test_a_matcher_that_leaves_a_fact_open(self) -> None:
        def drop_a_fact(document: dict[str, Any]) -> None:
            del document["entries"][0]["matchers"][0]["when"]["record"]

        assert "states every one and nothing else" in _refused(drop_a_fact)

    def test_a_matcher_that_states_a_fact_the_field_does_not_carry(self) -> None:
        def add_a_fact(document: dict[str, Any]) -> None:
            document["entries"][0]["matchers"][0]["when"]["tool"] = "Bash"

        assert "states every one and nothing else" in _refused(add_a_fact)

    def test_a_matcher_on_a_field_no_difference_is_reported_on(self) -> None:
        def rename_the_field(document: dict[str, Any]) -> None:
            document["entries"][0]["matchers"][0]["field"] = "steps.*"

        assert "no difference is reported on field 'steps.*'" in _refused(rename_the_field)

    def test_a_matcher_with_a_pattern_member(self) -> None:
        def add_a_member(document: dict[str, Any]) -> None:
            document["entries"][0]["matchers"][0]["regex"] = ".*"

        assert "members other than check, field and when" in _refused(add_a_member)

    def test_one_matcher_held_by_two_entries(self) -> None:
        def copy_the_entry(document: dict[str, Any]) -> None:
            twin = copy.deepcopy(document["entries"][0])
            twin["id"] = "claude-code/another-name"
            document["entries"].append(twin)

        assert "hold the same matcher" in _refused(copy_the_entry)

    def test_an_id_used_twice_and_an_id_that_names_another_agent(self) -> None:
        def repeat_the_id(document: dict[str, Any]) -> None:
            document["entries"][1]["id"] = document["entries"][0]["id"]
            document["entries"][1]["agent"] = "claude-code"

        def cross_the_agent(document: dict[str, Any]) -> None:
            document["entries"][0]["agent"] = "codex"

        assert "used twice" in _refused(repeat_the_id)
        assert "does not start with its agent" in _refused(cross_the_agent)

    def test_a_class_that_is_not_one_of_the_two(self) -> None:
        def call_it_ours_wrong(document: dict[str, Any]) -> None:
            document["entries"][0]["class"] = "ours-wrong"

        assert "the classes are theirs-wrong and ours-carries-more" in _refused(call_it_ours_wrong)

    def test_a_theirs_wrong_entry_without_its_evidence(self) -> None:
        def drop_the_evidence(document: dict[str, Any]) -> None:
            del document["entries"][1]["evidence"]

        def drop_the_raw_side(document: dict[str, Any]) -> None:
            del document["entries"][1]["evidence"]["raw"]

        def cite_no_line(document: dict[str, Any]) -> None:
            document["entries"][1]["evidence"]["sdk"] = ["somewhere in the codex adapter"]

        assert "evidence is not a JSON object" in _refused(drop_the_evidence)
        assert "evidence.raw is not a non-empty string" in _refused(drop_the_raw_side)
        assert "is not `atif/<path>.py:<line>`" in _refused(cite_no_line)

    def test_an_ours_carries_more_entry_that_names_no_field(self) -> None:
        def drop_the_field(document: dict[str, Any]) -> None:
            del document["entries"][0]["field"]

        assert "field is not a non-empty string" in _refused(drop_the_field)

    def test_another_schema_and_an_entry_with_no_matcher(self) -> None:
        def move_the_schema(document: dict[str, Any]) -> None:
            document["schema"] = 2

        def empty_the_matchers(document: dict[str, Any]) -> None:
            document["entries"][0]["matchers"] = []

        assert "this reader takes 1" in _refused(move_the_schema)
        assert "matchers is not a non-empty JSON array" in _refused(empty_the_matchers)

    def test_a_missing_file_and_a_file_that_is_not_json(self, tmp_path: Path) -> None:
        with pytest.raises(ClassificationError, match="could not be read"):
            load_classification(tmp_path)
        (tmp_path / "conformance").mkdir()
        (tmp_path / CLASSIFICATION_FILE).write_text("{", encoding="utf-8")
        with pytest.raises(ClassificationError, match="is not JSON"):
            load_classification(tmp_path)


class TestTheCommittedFile:
    def test_it_is_read_and_every_entry_has_what_its_class_requires(self) -> None:
        classification = load_classification(REPO_ROOT)
        assert {entry.agent for entry in classification.entries} == set(AgentSource)
        for entry in classification.entries:
            if entry.kind == THEIRS_WRONG:
                assert entry.evidence is not None, entry.id
                assert entry.evidence.official.endswith("."), entry.id
                assert entry.evidence.raw.endswith("."), entry.id
            else:
                assert entry.kind == OURS_CARRIES_MORE
                assert entry.carried, entry.id

    def test_the_release_it_cites_is_the_pinned_and_the_installed_one(self) -> None:
        classification = load_classification(REPO_ROOT)
        assert classification.atif_version == load_pins(REPO_ROOT)["atif"]
        assert classification.atif_version == importlib.metadata.version("atif")

    def test_every_sdk_line_it_cites_is_a_line_of_the_installed_sdk(self) -> None:
        spec = importlib.util.find_spec("atif")
        assert spec is not None
        assert spec.origin is not None
        package = Path(spec.origin).parent
        for entry in load_classification(REPO_ROOT).entries:
            for place in entry.evidence.sdk if entry.evidence is not None else ():
                path, _, lines = place.partition(":")
                source = package.parent / path
                assert source.is_file(), f"{entry.id}: {path} is not in the installed SDK"
                last = int(lines.rpartition("-")[2])
                length = len(source.read_text(encoding="utf-8").splitlines())
                assert last <= length, f"{entry.id}: {place} is past the end of the file"

    def test_it_holds_no_text_that_reads_as_a_real_session(self) -> None:
        text = _FILE.read_text(encoding="utf-8")
        assert "/home/" not in text
        assert "/Users/" not in text
        json.loads(text)

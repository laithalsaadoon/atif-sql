# SPDX-License-Identifier: Apache-2.0

"""The Codex emitter against the official ``codex`` adapter of the ``atif`` SDK, on the same rollouts.

Both converters read each hand-built rollout, and what they made is compared
facet by facet: lineage, steps by source, actions, canonical kinds, exit
codes, token totals, model calls, response ids, cost, approvals, compactions.
Every difference has to be written down here under an entry of the
classification file (``conformance/oracle_differences.json``, the one list
the conformance tool's oracle leg holds its own comparison to), and each
entry there has a class:

``ours-carries-more``
    The official output is right as far as it goes and ours holds a field
    it does not.
``theirs-wrong``
    The official output states something the rollout contradicts; the entry
    says what, and where in the SDK it comes from.
``ours-decides``
    Neither output is wrong, and the emitter decided something the format
    leaves open; the entry says what, and what that gives up.

A difference with no entry fails, and so does an entry with no difference,
so this list cannot go stale in either direction. A difference where ours is
the wrong side has no class: it gets fixed.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any, Final

import pytest
from atif import adapters
from v2_codex_fixtures import ROLLOUTS, Document, rollout_name, write_rollout

from atif_converter.application.emit_codex import emit_codex_v2

OURS_CARRIES_MORE: Final = "OURS-CARRIES-MORE"
THEIRS_WRONG: Final = "THEIRS-WRONG"
OURS_DECIDES: Final = "OURS-DECIDES"


#: The classification file, which the conformance tool's oracle leg reads too.
CLASSIFICATION: Final = (
    Path(__file__).resolve().parents[3] / "conformance" / "oracle_differences.json"
)
_AGENT_PREFIX: Final = "codex/"
_LABELS: Final = {
    "ours-carries-more": OURS_CARRIES_MORE,
    "theirs-wrong": THEIRS_WRONG,
    "ours-decides": OURS_DECIDES,
}
_ENTRIES: Final[dict[str, dict[str, Any]]] = {
    entry["id"].removeprefix(_AGENT_PREFIX): entry
    for entry in json.loads(CLASSIFICATION.read_text(encoding="utf-8"))["entries"]
    if entry["agent"] == "codex"
}
#: The entries this module classified a difference under.
_USED: Final[set[str]] = set()


def classified(name: str) -> tuple[str, str]:
    """The class and the reason of the file's entry ``codex/<name>``."""
    entry = _ENTRIES[name]
    _USED.add(name)
    stated = entry.get("evidence") or entry.get("decision", {})
    reason = str(entry.get("field") or f"{stated['official']} ({', '.join(stated['sdk'])})")
    return _LABELS[entry["class"]], reason


TOKEN_TOTALS: Final = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
)

RESPONSE_IDS: Final = classified("response-id")
COST: Final = classified("cost")
CACHE_WRITE: Final = classified("cache-write-tokens")
INHERITED: Final = classified("inherited-records")
ONE_ACTION_PER_ID: Final = classified("one-action-per-call-id")
EMPTY_MESSAGE: Final = classified("empty-assistant-message")
SCRIPT_OUTCOME: Final = classified("script-outcome")
#: The usage of a response with no item a step is made of is a step here and lost there.
WITHOUT_ITEMS: Final = classified("response-without-items")
#: A rollout stored compressed is read here and not there; a test below shows it.
COMPRESSED: Final = classified("compressed-rollout")
#: A record whose line holds a Unicode line boundary is dropped there; the last test shows it.
LINE_SEPARATOR: Final = classified("line-separator")

#: Every facet on which the two outputs differ, per rollout, with its class and reason.
DIFFERENCES: Final[dict[str, dict[str, tuple[str, str]]]] = {
    "plain_exchange": {
        "cache_write_tokens": CACHE_WRITE,
        "response_ids": RESPONSE_IDS,
        "cost": COST,
    },
    "code_mode": {
        "actions": classified("nested-actions"),
        "canonical": classified("exec-as-shell-command"),
        "exit_codes": SCRIPT_OUTCOME,
        "errored": SCRIPT_OUTCOME,
        "response_ids": RESPONSE_IDS,
        "cost": COST,
    },
    "subagent_with_inherited_prefix": {
        "lineage": classified("subagent-lineage"),
        "steps": INHERITED,
        "actions": INHERITED,
        "canonical": INHERITED,
        "exit_codes": INHERITED,
        "llm_calls": INHERITED,
        "response_ids": RESPONSE_IDS,
        "cost": COST,
    },
    "fork": {"response_ids": RESPONSE_IDS, "cost": COST},
    "fork_with_copied_history": {"response_ids": RESPONSE_IDS, "cost": COST},
    "compaction": {"response_ids": RESPONSE_IDS, "cost": COST},
    "repeated_call_id": {
        "steps": ONE_ACTION_PER_ID,
        "actions": ONE_ACTION_PER_ID,
        "canonical": ONE_ACTION_PER_ID,
        "exit_codes": ONE_ACTION_PER_ID,
        "input_tokens": ONE_ACTION_PER_ID,
        "output_tokens": ONE_ACTION_PER_ID,
        "llm_calls": ONE_ACTION_PER_ID,
        "cost": COST,
    },
    "injected_context_and_empty_message": {
        # Two entries meet in this facet: the injected message counted as a user's, and the
        # empty assistant message that makes no step (``EMPTY_MESSAGE``, below).
        "steps": classified("injected-context-as-user"),
        "input_tokens": EMPTY_MESSAGE,
        "output_tokens": EMPTY_MESSAGE,
        "llm_calls": EMPTY_MESSAGE,
        "response_ids": RESPONSE_IDS,
        "cost": COST,
    },
    "approval": {"response_ids": RESPONSE_IDS, "cost": COST},
    "reasoning": {"response_ids": RESPONSE_IDS, "cost": COST},
    "rollback": {"response_ids": RESPONSE_IDS, "cost": COST},
    "exclusive_input_tokens": {
        "input_tokens": classified("exclusive-input-tokens"),
        "cache_write_tokens": CACHE_WRITE,
        "response_ids": RESPONSE_IDS,
        "cost": COST,
    },
    "response_without_items": {
        "steps": WITHOUT_ITEMS,
        "llm_calls": WITHOUT_ITEMS,
        "input_tokens": WITHOUT_ITEMS,
        "output_tokens": WITHOUT_ITEMS,
        "cost": COST,
    },
    "reasoning_outside_output": {
        "output_tokens": classified("reasoning-outside-output"),
        "response_ids": RESPONSE_IDS,
        "cost": COST,
    },
    # The official adapter reads no ``images`` list either: both sides carry the stand-in
    # picture the record holds, and the count of the listed images is not a facet.
    "stored_images": {"response_ids": RESPONSE_IDS, "cost": COST},
}


def facets(document: Document) -> dict[str, Any]:
    """What is compared: one value per facet, equal exactly when the two outputs agree on it."""
    actions = document.actions()
    steps = document.all_steps()
    totals = [trajectory.get("final_metrics", {}) for trajectory in document.trajectories.values()]

    def exit_code(action: dict[str, Any]) -> Any:
        canonical = action.get("canonical", {})
        return canonical.get(canonical.get("type"), {}).get("exit_code")

    return {
        "lineage": sorted(
            trajectory.get("parent_reason", "root") for trajectory in document.trajectories.values()
        ),
        "status": sorted(
            trajectory.get("status", "") for trajectory in document.trajectories.values()
        ),
        "steps": dict(Counter(step["source"] for step in steps)),
        "actions": sorted(action["action_id"] for action in actions),
        "canonical": sorted(
            (action["action_id"], action.get("canonical", {}).get("type")) for action in actions
        ),
        "exit_codes": sum(1 for action in actions if exit_code(action) is not None),
        "errored": sum(1 for action in actions if action.get("errored") is True),
        "approvals": sum(1 for action in actions if "approval" in action),
        "compactions": sum(1 for step in steps if "compaction" in step),
        "reasoning_parts": sum(
            1 for step in steps for part in step.get("content", []) if part["type"] == "reasoning"
        ),
        "llm_calls": sum(total.get("total_llm_calls", 0) for total in totals),
        "response_ids": sum(1 for step in steps if "response_id" in step.get("metrics", {})),
        "cost": sum(1 for step in steps if "cost_usd" in step.get("metrics", {})),
        **{
            field: sum(total.get(f"total_{field}", 0) for total in totals) for field in TOKEN_TOTALS
        },
    }


def both(tmp_path: Path, name: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """``(ours, theirs)``: the facets of each converter's output for one rollout."""
    path = write_rollout(tmp_path, ROLLOUTS[name]())
    conversion, _report = emit_codex_v2(path)
    official = tmp_path / "official.atif.jsonl"
    adapters.convert(path, official, from_format="codex")
    return facets(Document(conversion.trajectories_document)), facets(
        Document(official.read_bytes())
    )


def test_every_rollout_has_its_classification() -> None:
    assert set(DIFFERENCES) == set(ROLLOUTS)
    for differences in DIFFERENCES.values():
        for kind, reason in differences.values():
            assert kind in {OURS_CARRIES_MORE, THEIRS_WRONG, OURS_DECIDES}
            assert reason


def test_every_codex_entry_of_the_classification_file_is_shown_here() -> None:
    assert set(_ENTRIES) == _USED, CLASSIFICATION
    # Reading a form the official adapter does not claim to read is something kept, not a
    # defect of that adapter; dropping a record of a form it does read is one.
    assert COMPRESSED[0] == OURS_CARRIES_MORE
    assert LINE_SEPARATOR[0] == THEIRS_WRONG


@pytest.mark.parametrize("name", sorted(ROLLOUTS))
def test_every_difference_is_classified_and_nothing_else_differs(tmp_path: Path, name: str) -> None:
    ours, theirs = both(tmp_path, name)
    differing = {
        facet: (ours[facet], theirs[facet]) for facet in ours if ours[facet] != theirs[facet]
    }
    assert set(differing) == set(DIFFERENCES[name]), differing


class TestWhatEachSideSays:
    """The differences that carry the case for the emitter, pinned to their values."""

    def test_a_sub_agent_is_a_subagent_here_and_a_fork_there(self, tmp_path: Path) -> None:
        ours, theirs = both(tmp_path, "subagent_with_inherited_prefix")
        assert ours["lineage"] == ["subagent"]
        assert theirs["lineage"] == ["fork"]
        assert ours["steps"] == {"user": 1, "agent": 2}
        assert theirs["steps"] == {"user": 2, "agent": 3}

    def test_a_scripts_calls_and_exit_codes(self, tmp_path: Path) -> None:
        ours, theirs = both(tmp_path, "code_mode")
        assert len(ours["actions"]) == 4
        assert theirs["actions"] == ["call_script"]
        assert dict(ours["canonical"])["call_script"] == "script_exec"
        assert dict(theirs["canonical"])["call_script"] == "shell_command"
        assert (ours["exit_codes"], theirs["exit_codes"]) == (3, 0)

    def test_a_reused_call_id_keeps_every_call_here(self, tmp_path: Path) -> None:
        ours, theirs = both(tmp_path, "repeated_call_id")
        assert ours["actions"] == ["call_a", "call_a#2", "call_b"]
        assert theirs["actions"] == ["call_a", "call_b"]

    def test_input_tokens_that_exclude_the_cache(self, tmp_path: Path) -> None:
        ours, theirs = both(tmp_path, "exclusive_input_tokens")
        assert ours["input_tokens"] == 20_104
        assert theirs["input_tokens"] == 10_002
        assert ours["output_tokens"] == theirs["output_tokens"] == 40
        assert (ours["cache_write_tokens"], theirs["cache_write_tokens"]) == (10_100, 0)

    def test_the_call_behind_an_empty_message_is_counted_here(self, tmp_path: Path) -> None:
        ours, theirs = both(tmp_path, "injected_context_and_empty_message")
        assert (ours["input_tokens"], theirs["input_tokens"]) == (850, 450)
        assert ours["steps"] == {"system": 2, "user": 1, "agent": 2}
        assert theirs["steps"] == {"system": 1, "user": 2, "agent": 1}

    def test_the_usage_of_a_response_with_no_items_is_counted_here(self, tmp_path: Path) -> None:
        """The rollout's own running total is 2100 in and 60 out; the first call's share is 1000 and 50."""
        ours, theirs = both(tmp_path, "response_without_items")
        assert (ours["input_tokens"], ours["output_tokens"], ours["llm_calls"]) == (2100, 60, 2)
        assert (theirs["input_tokens"], theirs["output_tokens"], theirs["llm_calls"]) == (
            1100,
            10,
            1,
        )

    def test_reasoning_tokens_outside_the_output_are_part_of_it_here(self, tmp_path: Path) -> None:
        """Each block states 20 output tokens and 300 reasoning tokens beside them."""
        ours, theirs = both(tmp_path, "reasoning_outside_output")
        assert (ours["output_tokens"], ours["reasoning_tokens"]) == (640, 600)
        assert (theirs["output_tokens"], theirs["reasoning_tokens"]) == (600, 600)

    def test_a_compressed_rollout_is_refused_there(self, tmp_path: Path) -> None:
        from atif import AtifError

        path = write_rollout(tmp_path, ROLLOUTS["plain_exchange"](), compressed=True)
        with pytest.raises(AtifError):
            adapters.convert(path, tmp_path / "official.atif.jsonl", from_format="codex")
        conversion, _report = emit_codex_v2(path)
        assert conversion.findings == ()

    @pytest.mark.parametrize("boundary", ["\u2028", "\u2029", "\u0085"])
    def test_a_prompt_with_a_unicode_line_boundary_is_dropped_there(
        self, tmp_path: Path, boundary: str
    ) -> None:
        records = ROLLOUTS["plain_exchange"]()
        prompt = next(
            record["payload"]
            for record in records
            if record["type"] == "response_item" and record["payload"].get("role") == "user"
        )
        prompt["content"][0]["text"] = f"Run the tests,{boundary}then report."
        # The boundary is written as Codex writes it: inside the JSON string, unescaped.
        lines = [json.dumps(record, ensure_ascii=False) for record in records]
        path = tmp_path / rollout_name()
        path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
        official = tmp_path / "official.atif.jsonl"
        adapters.convert(path, official, from_format="codex")
        conversion, _report = emit_codex_v2(path)
        ours, theirs = (
            facets(Document(conversion.trajectories_document)),
            facets(Document(official.read_bytes())),
        )
        assert ours["steps"]["user"] == 1
        assert "user" not in theirs["steps"]
        assert conversion.findings == ()

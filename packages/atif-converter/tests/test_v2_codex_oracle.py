# SPDX-License-Identifier: Apache-2.0

"""The Codex emitter against the official ``codex`` adapter of the ``atif`` SDK, on the same rollouts.

Both converters read each hand-built rollout, and what they made is compared
facet by facet: lineage, steps by source, actions, canonical kinds, exit
codes, token totals, model calls, response ids, cost, approvals, compactions.
Every difference has to be written down here with its class:

``OURS_CARRIES_MORE``
    The official output is right as far as it goes and ours holds a field
    it does not.
``THEIRS_WRONG``
    The official output states something the rollout contradicts; the entry
    says what, and where in the SDK it comes from (paths under ``atif/``,
    release 2.0.0).

A difference with no entry fails, and so does an entry with no difference,
so this list cannot go stale in either direction. A difference where ours is
the wrong side has no class: it gets fixed.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any, Final

import pytest
from atif import adapters
from v2_codex_fixtures import ROLLOUTS, Document, write_rollout

from atif_converter.application.emit_codex import emit_codex_v2

OURS_CARRIES_MORE: Final = "OURS-CARRIES-MORE"
THEIRS_WRONG: Final = "THEIRS-WRONG"


def ours_carries_more(what: str) -> tuple[str, str]:
    """A difference where ours holds a field the official output lacks: ``what`` names it."""
    return OURS_CARRIES_MORE, what


def theirs_wrong(why: str) -> tuple[str, str]:
    """A difference where the official output contradicts the rollout: ``why``, with the SDK lines."""
    return THEIRS_WRONG, why


TOKEN_TOTALS: Final = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
)

RESPONSE_IDS: Final = ours_carries_more(
    "metrics.response_id, from token_usage_record.response_id; the adapter never sets "
    "event.response_id (adapters/codex/translator.py:92-107)",
)
COST: Final = ours_carries_more(
    "metrics.cost_usd and cost_source, priced per call; the adapter writes no cost",
)
CACHE_WRITE: Final = ours_carries_more(
    "cache_write_tokens, from cache_write_input_tokens; parse_codex_token_usage reads no "
    "such key (adapters/codex/envelope.py:108-119)",
)
INHERITED: Final = theirs_wrong(
    "the parent's turns that open a sub-agent rollout are converted as the child's own: "
    "session_meta.subagent_history_start_ordinal is never read "
    "(adapters/codex/events.py:51-77)",
)
ONE_ACTION_PER_ID: Final = theirs_wrong(
    "a second call under a call_id already seen is folded into the first action as an "
    "update, so a call the rollout made is missing (adapters/codex/steps.py:148-186 keeps "
    "the raw id; consolidation.py:1249-1270 treats a known action_id as an update)",
)
EMPTY_MESSAGE: Final = theirs_wrong(
    "an assistant message with no text makes no step (adapters/codex/steps.py:49-50), so "
    "the usage of its model call has no step to attach to and is not counted "
    "(adapters/codex/events.py:244 with consolidation.py:1349-1376)",
)

#: Every facet on which the two outputs differ, per rollout, with its class and reason.
DIFFERENCES: Final[dict[str, dict[str, tuple[str, str]]]] = {
    "plain_exchange": {
        "cache_write_tokens": CACHE_WRITE,
        "response_ids": RESPONSE_IDS,
        "cost": COST,
    },
    "code_mode": {
        "actions": ours_carries_more(
            "the commands and the MCP call the script ran, as child actions; the adapter "
            "has no handler for item_completed events (adapters/codex/translator.py:240-285)",
        ),
        "canonical": theirs_wrong(
            "the script is typed shell_command with no command: its input is JavaScript "
            "source, and the rule table maps the tool name exec to a shell "
            "(adapters/_common/canonical_rules.py:25, adapters/codex/steps.py:160)",
        ),
        "exit_codes": ours_carries_more("exit_code of each nested command and of the script"),
        "errored": ours_carries_more(
            "errored on the failed nested command, and on the script that ran it",
        ),
        "response_ids": RESPONSE_IDS,
        "cost": COST,
    },
    "subagent_with_inherited_prefix": {
        "lineage": theirs_wrong(
            "the rollout says source.subagent.thread_spawn.parent_thread_id and comes out as "
            "a fork: only forked_from_id is read (adapters/codex/events.py:62-63, 157-159)",
        ),
        "steps": INHERITED,
        "actions": INHERITED,
        "canonical": INHERITED,
        "exit_codes": INHERITED,
        "llm_calls": INHERITED,
        "response_ids": RESPONSE_IDS,
        "cost": COST,
    },
    "fork": {"response_ids": RESPONSE_IDS, "cost": COST},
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
        "steps": theirs_wrong(
            "a role: user message of kind goal.internal_context is a user step: the adapter "
            "knows four text prefixes and reads no content_item_kinds "
            "(adapters/codex/norm.py:47-52, adapters/codex/steps.py:53-56); and the empty "
            "assistant message makes no step (adapters/codex/steps.py:49-50)",
        ),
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
        "input_tokens": theirs_wrong(
            "input_tokens is max(input, cache read + cache write) with the cache writes "
            "never read, so a call whose input excludes the cache tokens loses its cache "
            "writes and its uncached input (adapters/codex/events.py:231-233, "
            "adapters/codex/envelope.py:108-119)",
        ),
        "cache_write_tokens": CACHE_WRITE,
        "response_ids": RESPONSE_IDS,
        "cost": COST,
    },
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
            assert kind in {OURS_CARRIES_MORE, THEIRS_WRONG}
            assert reason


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
        assert ours["input_tokens"] == 21_233
        assert theirs["input_tokens"] == 10_576
        assert ours["output_tokens"] == theirs["output_tokens"] == 39
        assert (ours["cache_write_tokens"], theirs["cache_write_tokens"]) == (10_655, 0)

    def test_the_call_behind_an_empty_message_is_counted_here(self, tmp_path: Path) -> None:
        ours, theirs = both(tmp_path, "injected_context_and_empty_message")
        assert (ours["input_tokens"], theirs["input_tokens"]) == (850, 450)
        assert ours["steps"] == {"system": 2, "user": 1, "agent": 2}
        assert theirs["steps"] == {"system": 1, "user": 2, "agent": 1}

    def test_a_compressed_rollout_is_refused_there(self, tmp_path: Path) -> None:
        from atif import AtifError

        path = write_rollout(tmp_path, ROLLOUTS["plain_exchange"](), compressed=True)
        with pytest.raises(AtifError):
            adapters.convert(path, tmp_path / "official.atif.jsonl", from_format="codex")
        conversion, _report = emit_codex_v2(path)
        assert conversion.findings == ()

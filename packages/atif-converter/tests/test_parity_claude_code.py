# SPDX-License-Identifier: Apache-2.0

"""Our Claude Code converter against harbor's, on the synthetic fixture.

Three readings of the same session. The LIVE oracle (skipped, loudly, once
harbor drops the private method), the FROZEN golden (never skipped: it is the
oracle that outlives harbor's private API), and the live oracle again with
``include_subagents=False``, so the flag is measured on both sides rather than
assumed to mean the same thing.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from harbor_oracle import (
    diff_paths,
    harbor_claude_code_trajectory,
    load_golden,
    parity_diffs,
    require_harbor_private_api,
)

from atif_converter.infrastructure.claude_code_converter import convert_claude_code_session


class TestParityClaudeCode:
    def test_synthetic_matches_live_oracle(self, synthetic_session: Path) -> None:
        require_harbor_private_api("claude-code")
        theirs = harbor_claude_code_trajectory(synthetic_session)
        ours = convert_claude_code_session(synthetic_session)
        assert theirs is not None
        assert ours is not None
        assert parity_diffs(theirs, ours.to_json_dict()) == []

    def test_synthetic_matches_frozen_golden(self, synthetic_session: Path) -> None:
        ours = convert_claude_code_session(synthetic_session)
        assert ours is not None
        assert parity_diffs(load_golden("claude_code.synthetic"), ours.to_json_dict()) == []

    def test_without_subagents_matches_live_oracle(self, synthetic_session: Path) -> None:
        require_harbor_private_api("claude-code")
        theirs = harbor_claude_code_trajectory(synthetic_session, include_subagents=False)
        ours = convert_claude_code_session(synthetic_session, include_subagents=False)
        assert theirs is not None
        assert ours is not None
        assert parity_diffs(theirs, ours.to_json_dict()) == []
        # The flag has to change the answer, or the test above proves nothing.
        assert len(ours.steps) < len(load_golden("claude_code.synthetic")["steps"])
        assert all(step.extra is not None and not step.extra["is_sidechain"] for step in ours.steps)


#: A model the vendored table prices with a 1-hour cache-write rate above its base one.
_PRICED_MODEL = "claude-fable-5-2"
_SPLIT_SESSION_ID = "33333333-3333-3333-3333-333333333333"


def _write_cache_split_session(root: Path) -> Path:
    """A session whose first turn writes to the 1-hour cache and whose second writes for 5 minutes."""

    def assistant(uuid: str, second: str, msg_id: str, cache_creation: dict[str, int]) -> Any:
        return {
            "type": "assistant",
            "uuid": uuid,
            "sessionId": _SPLIT_SESSION_ID,
            "timestamp": f"2026-08-22T00:00:{second}Z",
            "isSidechain": False,
            "message": {
                "id": msg_id,
                "role": "assistant",
                "model": _PRICED_MODEL,
                "content": [{"type": "text", "text": "ok"}],
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 5,
                    "cache_read_input_tokens": 100,
                    "cache_creation_input_tokens": 5000,
                    "cache_creation": cache_creation,
                    "service_tier": "standard",
                },
            },
        }

    records = [
        {
            "type": "user",
            "uuid": "u-1",
            "sessionId": _SPLIT_SESSION_ID,
            "timestamp": "2026-08-22T00:00:01Z",
            "isSidechain": False,
            "message": {"role": "user", "content": "go"},
        },
        assistant(
            "a-1",
            "02",
            "msg_01",
            {"ephemeral_5m_input_tokens": 1000, "ephemeral_1h_input_tokens": 4000},
        ),
        assistant(
            "a-2",
            "03",
            "msg_02",
            {"ephemeral_5m_input_tokens": 5000, "ephemeral_1h_input_tokens": 0},
        ),
    ]
    path = root / "projects" / "-tmp-split" / f"{_SPLIT_SESSION_ID}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(record) for record in records) + "\n")
    return path


class TestOneHourCacheWrites:
    """harbor 0.24.0 bills a 1-hour cache write at the 5-minute rate; the port does not.

    The port prices each cache lifetime at its own rate, as harbor 0.28.0 does
    (harbor #4345). Until the pinned harbor does too, the oracle forgives the
    cost of a step with 1-hour writes, and the total it feeds, and only when
    harbor's figure is that step priced at the base write rate.
    """

    def test_harbor_differs_only_in_the_one_hour_step_and_the_total(self, tmp_path: Path) -> None:
        require_harbor_private_api("claude-code")
        session = _write_cache_split_session(tmp_path)
        theirs = harbor_claude_code_trajectory(session)
        ours = convert_claude_code_session(session)
        assert theirs is not None
        assert ours is not None
        ours_dict = ours.to_json_dict()
        raw = [line.split(":", 1)[0] for line in diff_paths(theirs, ours_dict)]
        assert raw == ["$.final_metrics.total_cost_usd", "$.steps[1].metrics.cost_usd"], (
            "the pinned harbor prices 1-hour cache writes as the port does: delete "
            "harbor_oracle._cache_lifetime_forgiven and this class's forgiveness tests"
        )
        assert (
            ours_dict["steps"][1]["metrics"]["cost_usd"] > theirs["steps"][1]["metrics"]["cost_usd"]
        )
        # The 5-minute step is not part of the divergence at all.
        assert (
            ours_dict["steps"][2]["metrics"]["cost_usd"]
            == theirs["steps"][2]["metrics"]["cost_usd"]
        )
        assert parity_diffs(theirs, ours_dict) == []

    def test_another_cost_on_the_one_hour_step_still_fails(self, tmp_path: Path) -> None:
        require_harbor_private_api("claude-code")
        session = _write_cache_split_session(tmp_path)
        theirs = harbor_claude_code_trajectory(session)
        ours = convert_claude_code_session(session)
        assert theirs is not None
        assert ours is not None
        tampered = copy.deepcopy(theirs)
        tampered["steps"][1]["metrics"]["cost_usd"] *= 1.5
        assert [line.split(":", 1)[0] for line in parity_diffs(tampered, ours.to_json_dict())] == [
            "$.final_metrics.total_cost_usd",
            "$.steps[1].metrics.cost_usd",
        ]

    def test_a_cost_difference_on_a_five_minute_step_still_fails(self, tmp_path: Path) -> None:
        require_harbor_private_api("claude-code")
        session = _write_cache_split_session(tmp_path)
        theirs = harbor_claude_code_trajectory(session)
        ours = convert_claude_code_session(session)
        assert theirs is not None
        assert ours is not None
        tampered = copy.deepcopy(theirs)
        tampered["steps"][2]["metrics"]["cost_usd"] *= 1.5
        # The 1-hour step is still explained; the tampered step and a total that is no
        # longer the sum of harbor's steps are not.
        assert [line.split(":", 1)[0] for line in parity_diffs(tampered, ours.to_json_dict())] == [
            "$.final_metrics.total_cost_usd",
            "$.steps[2].metrics.cost_usd",
        ]

    def test_a_total_that_is_not_the_sum_of_harbors_steps_still_fails(self, tmp_path: Path) -> None:
        require_harbor_private_api("claude-code")
        session = _write_cache_split_session(tmp_path)
        theirs = harbor_claude_code_trajectory(session)
        ours = convert_claude_code_session(session)
        assert theirs is not None
        assert ours is not None
        tampered = copy.deepcopy(theirs)
        tampered["final_metrics"]["total_cost_usd"] *= 1.5
        assert [line.split(":", 1)[0] for line in parity_diffs(tampered, ours.to_json_dict())] == [
            "$.final_metrics.total_cost_usd"
        ]

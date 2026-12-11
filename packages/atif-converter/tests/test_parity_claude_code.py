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
    """harbor 0.28.0 prices each cache lifetime at its own rate (harbor #4345), as the port does.

    harbor 0.24.0 billed a 1-hour write at the 5-minute rate and the oracle
    forgave that one difference. The forgiveness is gone with the cause: every
    cost on a step with a cache-write split must now equal harbor's.
    """

    def test_harbor_and_the_port_agree_on_every_cost(self, tmp_path: Path) -> None:
        require_harbor_private_api("claude-code")
        session = _write_cache_split_session(tmp_path)
        theirs = harbor_claude_code_trajectory(session)
        ours = convert_claude_code_session(session)
        assert theirs is not None
        assert ours is not None
        ours_dict = ours.to_json_dict()
        assert diff_paths(theirs, ours_dict) == []
        # The 1-hour step costs more than the same tokens written for 5 minutes,
        # so the agreement is on the split and not on two base-rate prices.
        assert (
            ours_dict["steps"][1]["metrics"]["cost_usd"]
            > (ours_dict["steps"][2]["metrics"]["cost_usd"])
        )

    def test_another_cost_on_the_one_hour_step_fails(self, tmp_path: Path) -> None:
        require_harbor_private_api("claude-code")
        session = _write_cache_split_session(tmp_path)
        theirs = harbor_claude_code_trajectory(session)
        ours = convert_claude_code_session(session)
        assert theirs is not None
        assert ours is not None
        tampered = copy.deepcopy(theirs)
        tampered["steps"][1]["metrics"]["cost_usd"] *= 1.5
        assert [line.split(":", 1)[0] for line in parity_diffs(tampered, ours.to_json_dict())] == [
            "$.steps[1].metrics.cost_usd"
        ]

    def test_the_base_rate_price_of_the_one_hour_step_fails(self, tmp_path: Path) -> None:
        """What harbor 0.24.0 wrote, and the oracle used to forgive, is a diff again."""
        require_harbor_private_api("claude-code")
        session = _write_cache_split_session(tmp_path)
        theirs = harbor_claude_code_trajectory(session)
        ours = convert_claude_code_session(session)
        assert theirs is not None
        assert ours is not None
        tampered = copy.deepcopy(theirs)
        base_rate = tampered["steps"][2]["metrics"]["cost_usd"]
        delta = tampered["steps"][1]["metrics"]["cost_usd"] - base_rate
        assert delta > 0
        tampered["steps"][1]["metrics"]["cost_usd"] = base_rate
        tampered["final_metrics"]["total_cost_usd"] -= delta
        assert [line.split(":", 1)[0] for line in parity_diffs(tampered, ours.to_json_dict())] == [
            "$.final_metrics.total_cost_usd",
            "$.steps[1].metrics.cost_usd",
        ]

    def test_another_total_fails(self, tmp_path: Path) -> None:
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


class TestSyntheticModel:
    """harbor 0.28.0: an assistant record from the ``<synthetic>`` model is not a model call."""

    def _session(self, root: Path) -> Path:
        session = _write_cache_split_session(root)
        records = [json.loads(line) for line in session.read_text().splitlines()]
        notice = copy.deepcopy(records[-1])
        notice["uuid"] = "a-3"
        notice["timestamp"] = "2026-08-22T00:00:04Z"
        notice["message"]["id"] = "msg_03"
        notice["message"]["model"] = "<synthetic>"
        notice["message"]["content"] = [{"type": "text", "text": "API Error: made up"}]
        notice["message"]["usage"] = {"input_tokens": 7, "output_tokens": 3}
        records.append(notice)
        session.write_text("\n".join(json.dumps(record) for record in records) + "\n")
        return session

    def test_the_step_carries_no_metrics_and_harbor_agrees(self, tmp_path: Path) -> None:
        require_harbor_private_api("claude-code")
        session = self._session(tmp_path)
        theirs = harbor_claude_code_trajectory(session)
        ours = convert_claude_code_session(session)
        assert theirs is not None
        assert ours is not None
        ours_dict = ours.to_json_dict()
        assert parity_diffs(theirs, ours_dict) == []
        assert ours_dict["steps"][-1]["message"] == "API Error: made up"
        assert "metrics" not in ours_dict["steps"][-1]
        # The two real calls still price the session.
        assert ours_dict["final_metrics"]["total_cost_usd"] == (
            ours_dict["steps"][1]["metrics"]["cost_usd"]
            + ours_dict["steps"][2]["metrics"]["cost_usd"]
        )

    def test_without_harbor_the_step_carries_no_metrics(self, tmp_path: Path) -> None:
        ours = convert_claude_code_session(self._session(tmp_path))
        assert ours is not None
        assert ours.steps[-1].metrics is None
        assert ours.steps[-2].metrics is not None

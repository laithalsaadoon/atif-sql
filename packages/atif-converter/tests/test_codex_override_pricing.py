# SPDX-License-Identifier: Apache-2.0

"""A Codex request priced from a local override says so, and the parity oracle explains it.

harbor prices a Codex request through litellm and labels nothing, and the port
does the same for every model litellm prices. A model only a local override
prices (``scripts/update_prices.py``) is the one place the two differ: harbor
leaves the request without a cost and the session without a total, and the
port writes the override's price with ``cost_source`` beside it, on the step
and on the session total. These tests pin that label, pin that a request
priced from litellm's own data stays unlabeled, and put such a session through
:func:`harbor_oracle.parity_diffs`, which the live parity test runs over real
rollouts. The sessions are synthetic, in the shapes a real one takes: the model
named bare and behind a ``provider/`` prefix, and a session that changes model
between two requests, in either direction.

The override path is pinned against an entry shaped the way the script writes
one, so the tests hold whether or not the committed table carries an override
today; the last test walks the overrides the committed table does carry.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from codex_fixtures import CODEX_MODEL, codex_rollout_records, write_codex_rollout
from harbor_oracle import harbor_codex_trajectory, parity_diffs, require_harbor_private_api

from atif_converter.domain import pricing
from atif_converter.infrastructure.codex_converter import convert_codex_rollout

#: A model no table prices, given a local override by :func:`overridden_table`.
OVERRIDDEN_MODEL = "gpt-newfamily-9"

#: The token counts of the fixture's two requests: prompt, completion, cache writes.
_REQUESTS = ((1_000, 40, 900), (1_100, 8, 0))


@pytest.fixture
def overridden_table(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[str]:
    """The vendored table plus one OpenAI override at $8 / $40 per MTok; yields its model."""
    document = json.loads(pricing.TABLE_PATH.read_text(encoding="utf-8"))
    document["models"][OVERRIDDEN_MODEL] = {
        "litellm_provider": "openai",
        "mode": "chat",
        "input_cost_per_token": 8e-06,
        "output_cost_per_token": 4e-05,
        "cache_creation_input_token_cost": 1e-05,
        "cache_read_input_token_cost": 4e-07,
        pricing.OVERRIDE_MARKER: {
            "checked": "2026-12-13",
            "sources": ["https://developers.openai.com/api/docs/pricing"],
        },
    }
    path = tmp_path / pricing.TABLE_FILENAME
    path.write_text(json.dumps(document), encoding="utf-8")
    pricing.load_table.cache_clear()
    monkeypatch.setattr(pricing, "TABLE_PATH", path)
    try:
        yield OVERRIDDEN_MODEL
    finally:
        pricing.load_table.cache_clear()


def _rollout(
    tmp_path: Path,
    model: str,
    *,
    reported_total: float | None = None,
    second_request_model: str | None = None,
) -> Path:
    """The synthetic rollout with its ``turn_context`` naming ``model``.

    ``second_request_model`` puts a second ``turn_context`` between the rollout's
    two requests, so the first is priced as ``model`` and the second as that one.
    """
    records: list[dict[str, Any]] = []
    for record in codex_rollout_records():
        payload = record["payload"]
        if record["type"] == "turn_context":
            payload["model"] = model
        if reported_total is not None and payload.get("type") == "token_count":
            payload["info"]["total_cost"] = reported_total
        records.append(record)
        # The record that follows the first request's token counts.
        if second_request_model is not None and record["type"] == "token_usage_record":
            records.append(
                {
                    "timestamp": "2026-09-11T12:00:02.800Z",
                    "type": "turn_context",
                    "payload": {
                        "turn_id": "turn-1",
                        "cwd": "/home/alice/proj",
                        "model": second_request_model,
                    },
                }
            )
    return write_codex_rollout(tmp_path / "sessions", records)


def _converted(rollout: Path) -> dict[str, Any]:
    trajectory = convert_codex_rollout(rollout)
    assert trajectory is not None
    return trajectory.to_json_dict()


def _priced_metrics(trajectory: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        step["metrics"]
        for step in trajectory["steps"]
        if (step.get("metrics") or {}).get("cost_usd") is not None
    ]


def _override_cost(prompt: int, completion: int, cache_writes: int) -> float:
    # The fixture's rates: uncached input, cache writes and output, per token.
    return (prompt - cache_writes) * 8e-06 + cache_writes * 1e-05 + completion * 4e-05


@pytest.mark.parametrize("prefix", ["", "openai/"])
def test_a_request_priced_from_an_override_is_labeled_on_the_step_and_the_session(
    overridden_table: str, tmp_path: Path, prefix: str
) -> None:
    ours = _converted(_rollout(tmp_path, prefix + overridden_table))
    priced = _priced_metrics(ours)
    assert priced, "the rollout's requests carry token counts, so they are priced"
    costs = sorted({metrics["cost_usd"] for metrics in priced})
    assert costs == pytest.approx(sorted(_override_cost(*request) for request in _REQUESTS))
    assert {metrics["extra"]["cost_source"] for metrics in priced} == {
        pricing.COST_SOURCE_WITH_OVERRIDES
    }
    final = ours["final_metrics"]
    assert final["total_cost_usd"] == pytest.approx(sum(costs))
    assert final["extra"]["cost_source"] == pricing.COST_SOURCE_WITH_OVERRIDES


def test_a_request_priced_from_litellms_own_data_carries_no_label(tmp_path: Path) -> None:
    # harbor labels nothing in a Codex trajectory, and neither does the port outside an override.
    assert not pricing.is_local_override(CODEX_MODEL.split("/", 1)[-1])
    ours = _converted(_rollout(tmp_path, CODEX_MODEL))
    assert _priced_metrics(ours)
    assert ours["final_metrics"]["total_cost_usd"] is not None
    assert "cost_source" not in json.dumps(ours)


def test_a_total_the_rollout_reports_itself_is_not_labeled_as_an_estimate(
    overridden_table: str, tmp_path: Path
) -> None:
    ours = _converted(_rollout(tmp_path, overridden_table, reported_total=1.25))
    final = ours["final_metrics"]
    assert final["total_cost_usd"] == 1.25
    assert "cost_source" not in final["extra"]
    # Each request's own cost is still the override's, and still says so.
    assert {metrics["extra"]["cost_source"] for metrics in _priced_metrics(ours)} == {
        pricing.COST_SOURCE_WITH_OVERRIDES
    }


@pytest.mark.parametrize("prefix", ["", "openai/"])
def test_the_oracle_explains_a_codex_session_priced_from_an_override(
    overridden_table: str, tmp_path: Path, prefix: str
) -> None:
    require_harbor_private_api("codex")
    rollout = _rollout(tmp_path, prefix + overridden_table)
    theirs = harbor_codex_trajectory(rollout)
    assert theirs is not None
    # harbor's litellm has no entry for the model: no step cost and no session total.
    assert all("cost_usd" not in (step.get("metrics") or {}) for step in theirs["steps"])
    assert "total_cost_usd" not in theirs["final_metrics"]
    assert parity_diffs(theirs, _converted(rollout)) == []


@pytest.mark.parametrize("override_request", [0, 1])
def test_the_oracle_explains_a_session_that_changes_model_to_or_from_an_override(
    overridden_table: str, tmp_path: Path, override_request: int
) -> None:
    require_harbor_private_api("codex")
    models = [CODEX_MODEL, CODEX_MODEL]
    models[override_request] = overridden_table
    rollout = _rollout(tmp_path, models[0], second_request_model=models[1])
    theirs = harbor_codex_trajectory(rollout)
    assert theirs is not None
    ours = _converted(rollout)

    # harbor prices the request litellm knows and not the other, which voids its total.
    harbor_costs = [m["cost_usd"] for m in _priced_metrics(theirs)]
    assert len(harbor_costs) == 1
    assert "total_cost_usd" not in theirs["final_metrics"]

    # Ours prices both, labels the override's alone, and labels the total that sums it.
    labels = {
        step["model_name"]: (
            step["metrics"]["cost_usd"],
            step["metrics"]["extra"].get("cost_source"),
        )
        for step in ours["steps"]
        if (step.get("metrics") or {}).get("cost_usd") is not None
    }
    assert labels == {
        CODEX_MODEL: (harbor_costs[0], None),
        overridden_table: (
            pytest.approx(_override_cost(*_REQUESTS[override_request])),
            pricing.COST_SOURCE_WITH_OVERRIDES,
        ),
    }
    final = ours["final_metrics"]
    assert final["total_cost_usd"] == pytest.approx(sum(cost for cost, _ in labels.values()))
    assert final["extra"]["cost_source"] == pricing.COST_SOURCE_WITH_OVERRIDES
    assert parity_diffs(theirs, ours) == []


def test_the_oracle_still_reports_an_override_session_that_lost_its_label(
    overridden_table: str, tmp_path: Path
) -> None:
    require_harbor_private_api("codex")
    rollout = _rollout(tmp_path, overridden_table)
    ours = _converted(rollout)
    del ours["final_metrics"]["extra"]["cost_source"]
    diffs = parity_diffs(harbor_codex_trajectory(rollout) or {}, ours)
    assert [diff.split(":", 1)[0] for diff in diffs] == ["$.final_metrics.total_cost_usd"]


def test_every_committed_override_prices_and_labels_a_codex_session(tmp_path: Path) -> None:
    # Walks whatever the committed table overrides today; with no override it checks nothing.
    for number, model in enumerate(sorted(pricing.override_models())):
        rollout = _rollout(tmp_path / str(number), model)
        ours = _converted(rollout)
        assert _priced_metrics(ours), model
        assert ours["final_metrics"]["extra"]["cost_source"] == (
            pricing.COST_SOURCE_WITH_OVERRIDES
        ), model
        require_harbor_private_api("codex")
        assert parity_diffs(harbor_codex_trajectory(rollout) or {}, ours) == [], model

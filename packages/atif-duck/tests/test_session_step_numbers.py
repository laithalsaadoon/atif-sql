# SPDX-License-Identifier: Apache-2.0

"""How the row builder numbers a session's steps when its document states their numbers.

A step's number across its session is what the compatibility views call
``step_id``, and what references held outside the corpus name a step by. The
converter states it on every step a session has when read as one transcript
(``extensions["io.github.laithalsaadoon.atif-sql"].session_step_id``) and
leaves it off the steps that reading does not have, so that a step two
conversions both make has one number. Held here, over hand-written records:

* a stated number is kept, whatever the steps' times and trajectories say;
* a step that states none in such a session has no number, and neither have
  its actions;
* a later step that states a number already taken is a part of that step:
  no number of its own, its actions filed under the one it states, and its
  text, its event ids and its token counts on the step that holds the number;
* a document none of whose steps states a number is counted by start time.
"""

from __future__ import annotations

from typing import Any

from atif_duck.domain.spine import (
    ACTIONS,
    EXTENSION_NAMESPACE,
    LAKE_PARTS,
    LAKE_STEP_ID,
    STEPS,
)
from atif_duck.domain.spine_rows import SESSION_STEP_ID_KEY, build_rows

META: dict[str, Any] = {
    "type": "meta",
    "meta": {"schema_version": "ATIF-v2.0", "document_type": "trajectories"},
}


def _trajectory(trajectory_id: str = "root", **payload: Any) -> dict[str, Any]:
    return {
        "type": "trajectory",
        "session_id": "s",
        "trajectory_id": trajectory_id,
        "trajectory": {"agent": {"name": "claude-code"}, **payload},
    }


def _step(
    step_id: int,
    second: int,
    *,
    number: int | None = None,
    trajectory_id: str = "root",
    actions: tuple[str, ...] = (),
    **payload: Any,
) -> dict[str, Any]:
    step: dict[str, Any] = {
        "step_id": step_id,
        "source": "agent",
        "start_time": f"2026-11-02T10:00:{second:02d}Z",
        "event_ids": [f"{trajectory_id}-{step_id}"],
        **payload,
    }
    if number is not None:
        step["extensions"] = {EXTENSION_NAMESPACE: {SESSION_STEP_ID_KEY: number}}
    if actions:
        step["actions"] = [{"action_id": action_id, "name": "Bash"} for action_id in actions]
    return {"type": "step", "session_id": "s", "trajectory_id": trajectory_id, "step": step}


def _numbers(records: list[dict[str, Any]]) -> tuple[list[Any], list[Any]]:
    """``(event id, lake_step_id)`` of each step row and ``(action id, lake_step_id)`` of each action row."""
    tables = build_rows([([META, *records], None)]).tables
    steps = [(row["event_ids"][0], row[LAKE_STEP_ID]) for row in tables[STEPS]]
    actions = [(row["action_id"], row[LAKE_STEP_ID]) for row in tables[ACTIONS]]
    return steps, actions


def test_a_stated_number_is_kept_whatever_the_times_say() -> None:
    steps, _ = _numbers(
        [
            _trajectory(),
            _step(1, 5, number=2),
            _step(2, 6, number=3),
            _step(3, 7, number=1),
        ]
    )
    assert steps == [("root-3", 1), ("root-1", 2), ("root-2", 3)]


def test_a_step_that_states_none_among_steps_that_do_has_no_number() -> None:
    steps, actions = _numbers(
        [
            _trajectory(),
            _step(1, 1, number=1),
            _step(2, 2, actions=("call_outside",)),
            _step(3, 3, number=2, actions=("call_inside",)),
        ]
    )
    assert steps == [("root-1", 1), ("root-3", 2), ("root-2", None)]
    assert sorted(actions) == [("call_inside", 2), ("call_outside", None)]


def test_a_step_that_states_a_taken_number_is_a_part_of_that_step() -> None:
    steps, actions = _numbers(
        [
            _trajectory(),
            _step(1, 1, number=1, actions=("call_a",)),
            _step(2, 2, number=1, actions=("call_b",)),
            _step(3, 3, number=2),
        ]
    )
    assert steps == [("root-1", 1), ("root-3", 2), ("root-2", None)]
    assert sorted(actions) == [("call_a", 1), ("call_b", 1)]


def _whole_steps(records: list[dict[str, Any]]) -> dict[str, Any]:
    """``event id -> lake_parts`` of each step row."""
    tables = build_rows([([META, *records], None)]).tables
    return {row["event_ids"][0]: row[LAKE_PARTS] for row in tables[STEPS]}


def _text(text: str) -> list[dict[str, Any]]:
    return [{"type": "text", "text": text}]


def test_the_step_that_holds_the_number_holds_its_parts_text_records_and_tokens() -> None:
    whole = _whole_steps(
        [
            _trajectory(),
            _step(1, 1, number=1, content=_text("first words"), actions=("call_a",)),
            _step(2, 2, number=1, content=_text("more words"), metrics={"input_tokens": 1000}),
            _step(
                3,
                3,
                number=1,
                content=_text("last words"),
                metrics={"input_tokens": 300, "output_tokens": 12},
            ),
            _step(4, 4, number=2, content=_text("next")),
        ]
    )
    assert whole == {
        "root-1": {
            "text": "first words\n\nmore words\n\nlast words",
            "event_ids": ["root-1", "root-2", "root-3"],
            "input_tokens": 1300,
            "output_tokens": 12,
            "cache_read_tokens": None,
            "cache_write_tokens": None,
        },
        "root-2": None,
        "root-3": None,
        "root-4": None,
    }


def test_a_part_is_read_in_session_order_whichever_trajectory_holds_it() -> None:
    whole = _whole_steps(
        [
            _trajectory(),
            _trajectory("rewind", parent_trajectory_id="root", parent_reason="rewind"),
            _step(1, 5, number=1, content=_text("said again")),
            _step(1, 2, number=1, trajectory_id="rewind", content=_text("said first")),
        ]
    )
    assert whole["rewind-1"]["text"] == "said first\n\nsaid again"
    assert whole["rewind-1"]["event_ids"] == ["rewind-1", "root-1"]
    assert whole["root-1"] is None


def test_parts_are_joined_by_one_blank_line_and_an_empty_part_adds_none() -> None:
    whole = _whole_steps(
        [
            _trajectory(),
            _step(1, 1, number=1, actions=("call_a",)),
            _step(2, 2, number=1, content=_text("")),
            _step(3, 3, number=1, content=_text("\n\nopens with the separator")),
            _step(4, 4, number=1, content=_text("the answer")),
        ]
    )
    assert whole["root-1"]["text"] == "opens with the separator\n\nthe answer"


def test_a_step_none_of_whose_parts_has_text_or_tokens_states_neither() -> None:
    whole = _whole_steps(
        [
            _trajectory(),
            _step(1, 1, number=1, actions=("call_a",)),
            _step(2, 2, number=1, actions=("call_b",)),
        ]
    )
    assert whole["root-1"] == {
        "text": None,
        "event_ids": ["root-1", "root-2"],
        "input_tokens": None,
        "output_tokens": None,
        "cache_read_tokens": None,
        "cache_write_tokens": None,
    }


def test_a_step_written_once_and_a_step_outside_the_list_hold_no_whole_step() -> None:
    whole = _whole_steps(
        [
            _trajectory(),
            _step(1, 1, number=1, content=_text("one")),
            _step(2, 2, content=_text("outside the list")),
            _step(3, 3, number=2, content=_text("two")),
        ]
    )
    assert whole == {"root-1": None, "root-2": None, "root-3": None}


def test_stated_numbers_hold_across_trajectories() -> None:
    steps, _ = _numbers(
        [
            _trajectory(),
            _trajectory("child", parent_trajectory_id="root", parent_reason="subagent"),
            _step(1, 1, number=1),
            _step(2, 9, number=4),
            _step(1, 2, number=2, trajectory_id="child"),
            _step(2, 3, number=3, trajectory_id="child"),
        ]
    )
    assert steps == [("root-1", 1), ("child-1", 2), ("child-2", 3), ("root-2", 4)]


def test_a_copied_step_is_numbered_after_the_stated_ones() -> None:
    steps, _ = _numbers(
        [
            _trajectory(),
            _trajectory("fork", parent_trajectory_id="root", parent_reason="fork"),
            _step(1, 1, number=1),
            _step(1, 1, trajectory_id="fork", original_trajectory_id="root", number=1),
            _step(2, 2, number=2, trajectory_id="fork"),
        ]
    )
    assert steps == [("root-1", 1), ("fork-2", 2), ("fork-1", 3)]


def test_a_document_that_states_no_number_is_counted_by_start_time() -> None:
    steps, actions = _numbers(
        [
            _trajectory(),
            _step(1, 3, actions=("call_a",)),
            _step(2, 4),
            _step(3, 5),
        ]
    )
    assert steps == [("root-1", 1), ("root-2", 2), ("root-3", 3)]
    assert actions == [("call_a", 1)]

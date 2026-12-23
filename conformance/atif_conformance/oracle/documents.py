# SPDX-License-Identifier: Apache-2.0

"""What an ATIF v2 trajectories document states, as far as the oracle compares it.

A trajectories document is NDJSON: a ``meta`` record, then ``session``,
``trajectory``, ``step`` and ``extension`` records. It is read here as plain
JSON and not through the SDK's models, so a document a newer SDK release
wrote is read the same way as one the installed release wrote, and a member
that release added is ignored until a comparison asks for it.

One side of a comparison is a :class:`Side`: every trajectory and every step
of one converter's output for one session. This repository's emitter writes
one document per session. The official ``claude-code`` adapter writes one per
transcript file, so its side is several documents read into one.

A trajectory that branched off another (a ``retry`` or ``rewind``) repeats its
parent's steps up to the branch, each marked ``original_trajectory_id``. Those
copies are the consolidator's and say nothing about a converter, so only a
trajectory's own steps are kept.

A step's ``start_time`` is read, and beside it ``recorded_time`` under the
step's extension of this repository (:data:`EXTENSION_NAMESPACE`): the time
the step's record states, on a step whose writer states another start time.
This repository's emitters never let a step start before the step it
follows, so they state some start times differently from the record, and
:mod:`.compare` says of each such step whether it carries that member.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, cast

from atif_converter.domain.v2 import EXTENSION_NAMESPACE

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

#: The four token counts of a step's metrics, in report order.
TOKEN_FIELDS: Final = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
)

#: What ``parent_reason`` reads as on a trajectory that has none.
ROOT: Final = "root"
#: What a compaction step is called where a step is named by its kind.
COMPACTION: Final = "compaction"
#: The member of a step's extension of this repository that holds the time its record states,
#: on a step whose ``start_time`` is another one.
RECORDED_TIME: Final = "recorded_time"


class DocumentError(ValueError):
    """A trajectories document is not NDJSON of the records this reader knows."""


@dataclass(frozen=True, slots=True)
class ActionFact:
    """One action: its id and name, where it sits, and which typed members it carries."""

    action_id: str
    trajectory_id: str
    name: str
    #: ``canonical.type``, or ``None`` for an action with no canonical overlay.
    canonical: str | None
    #: Whether the canonical overlay states an ``exit_code``.
    exit_code: bool
    approval: bool
    #: ``approval.decision``, or ``None`` for an action whose approval states none.
    decision: str | None
    errored: bool
    #: The action this one names as its parent (a call made from inside another), or ``None``.
    parent_action_id: str | None
    event_ids: tuple[str, ...]

    @property
    def nested(self) -> bool:
        """Whether the action names a parent action."""
        return self.parent_action_id is not None


@dataclass(frozen=True, slots=True)
class StepFact:
    """One step a trajectory made itself."""

    trajectory_id: str
    step_id: int | None
    source: str
    start_time: str | None
    #: The time the step's record states, where the writer says ``start_time`` is another one.
    recorded_time: str | None
    #: The step's own event ids, then its actions', without repeats.
    event_ids: tuple[str, ...]
    compaction: bool
    #: The token counts the step's metrics state; empty for a step with no metrics.
    tokens: Mapping[str, int]
    cost: bool
    response_id: str | None
    actions: tuple[ActionFact, ...]


@dataclass(frozen=True, slots=True)
class TrajectoryFact:
    """One trajectory's place in its session."""

    trajectory_id: str
    #: ``parent_reason``, or :data:`ROOT`.
    parent_reason: str
    parent_trajectory_id: str | None
    parent_action_id: str | None


@dataclass(slots=True)
class Side:
    """One converter's output for one session."""

    trajectories: dict[str, TrajectoryFact] = field(default_factory=dict[str, TrajectoryFact])
    steps: list[StepFact] = field(default_factory=list[StepFact])
    #: What each step of each trajectory is, copies of a parent's steps included: ``compaction``
    #: for a compaction step, else its source. A validator finding names a step this way.
    step_kinds: dict[tuple[str, int], str] = field(default_factory=dict[tuple[str, int], str])

    def actions(self) -> list[ActionFact]:
        """Every action of every step, in document order."""
        return [action for step in self.steps for action in step.actions]

    def token_totals(self) -> dict[str, int]:
        """The four token counts summed over every step."""
        return {name: sum(step.tokens.get(name, 0) for step in self.steps) for name in TOKEN_FIELDS}


def _object(value: object) -> dict[str, Any]:
    return cast("dict[str, Any]", value) if isinstance(value, dict) else {}


def _items(value: object) -> list[Any]:
    return cast("list[Any]", value) if isinstance(value, list) else []


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _texts(value: object) -> list[str]:
    return [item for item in _items(value) if isinstance(item, str)]


def _whole(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _action(raw: dict[str, Any], trajectory_id: str) -> ActionFact:
    canonical = _object(raw.get("canonical"))
    kind = _text(canonical.get("type"))
    payload = _object(canonical.get(kind)) if kind is not None else {}
    return ActionFact(
        action_id=str(raw.get("action_id") or ""),
        trajectory_id=trajectory_id,
        name=str(raw.get("name") or ""),
        canonical=kind,
        exit_code=_whole(payload.get("exit_code")) is not None,
        approval=isinstance(raw.get("approval"), dict),
        decision=_text(_object(raw.get("approval")).get("decision")),
        errored=raw.get("errored") is True,
        parent_action_id=_text(raw.get("parent_action_id")),
        event_ids=tuple(_texts(raw.get("event_ids"))),
    )


def _step(raw: dict[str, Any], trajectory_id: str) -> StepFact:
    actions = tuple(
        _action(cast("dict[str, Any]", item), trajectory_id)
        for item in _items(raw.get("actions"))
        if isinstance(item, dict)
    )
    metrics = _object(raw.get("metrics"))
    tokens = {
        name: count for name in TOKEN_FIELDS if (count := _whole(metrics.get(name))) is not None
    }
    event_ids = [*_texts(raw.get("event_ids"))]
    for action in actions:
        event_ids.extend(action.event_ids)
    return StepFact(
        trajectory_id=trajectory_id,
        step_id=_whole(raw.get("step_id")),
        source=str(raw.get("source") or ""),
        start_time=_text(raw.get("start_time")),
        recorded_time=_text(
            _object(_object(raw.get("extensions")).get(EXTENSION_NAMESPACE)).get(RECORDED_TIME)
        ),
        event_ids=tuple(dict.fromkeys(event_ids)),
        compaction=isinstance(raw.get("compaction"), dict),
        tokens=tokens,
        cost=metrics.get("cost_usd") is not None,
        response_id=_text(metrics.get("response_id")),
        actions=actions,
    )


def _records(document: bytes) -> Iterable[dict[str, Any]]:
    # Lines end at a newline only: a JSON string may hold U+2028, which is no line end here.
    for number, line in enumerate(document.split(b"\n"), start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except (ValueError, RecursionError) as exc:
            msg = f"line {number} is not JSON"
            raise DocumentError(msg) from exc
        if not isinstance(record, dict):
            msg = f"line {number} is not a JSON object"
            raise DocumentError(msg)
        yield cast("dict[str, Any]", record)


def read_side(documents: Iterable[bytes]) -> Side:
    """The trajectories and own steps of ``documents``, read into one :class:`Side`.

    Raises
    ------
    DocumentError
        A line of a document is not a JSON object.
    """
    side = Side()
    for document in documents:
        for record in _records(document):
            kind = record.get("type")
            trajectory_id = str(record.get("trajectory_id") or "")
            if kind == "trajectory":
                trajectory = _object(record.get("trajectory"))
                side.trajectories[trajectory_id] = TrajectoryFact(
                    trajectory_id=trajectory_id,
                    parent_reason=_text(trajectory.get("parent_reason")) or ROOT,
                    parent_trajectory_id=_text(trajectory.get("parent_trajectory_id")),
                    parent_action_id=_text(trajectory.get("parent_action_id")),
                )
            elif kind == "step":
                step = _object(record.get("step"))
                fact = _step(step, trajectory_id)
                if fact.step_id is not None:
                    side.step_kinds[trajectory_id, fact.step_id] = (
                        COMPACTION if fact.compaction else fact.source
                    )
                if step.get("original_trajectory_id") is None:
                    side.steps.append(fact)
    return side


__all__ = [
    "COMPACTION",
    "RECORDED_TIME",
    "ROOT",
    "TOKEN_FIELDS",
    "ActionFact",
    "DocumentError",
    "Side",
    "StepFact",
    "TrajectoryFact",
    "read_side",
]

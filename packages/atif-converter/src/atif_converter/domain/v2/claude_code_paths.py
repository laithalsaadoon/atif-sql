# SPDX-License-Identifier: Apache-2.0

"""Where the next event of one Claude Code trajectory goes: after the last one, or after an earlier one.

Claude Code records name the record they continue from (``parentUuid``, and
``logicalParentUuid`` across a compaction). Read in file order, most records
continue from the one written just before them. One that does not is either
a tool result filed under its own call while other results were being
written, or a real fork of the conversation: the user rewound to an earlier
prompt, or a response was thrown away and asked for again.

ATIF v2 writes a fork as ``branch.after_event_id`` on the first event of the
new path, and the SDK's consolidator turns what the stream had written after
that point into a sibling trajectory (a ``retry`` when it is one agent step,
else a ``rewind``). :class:`TrajectoryPath` decides, for each event the
emitter is about to write, whether it carries a branch, by keeping the same
picture of the stream the consolidator builds from it:

* the *path* is the chain of events from the first one to the last one
  written (the head). A step event with no branch is appended to it;
* a tool result is an update of its call. It joins the path when its call is
  on it; when its call is on an abandoned path it extends that path, as the
  consolidator files it;
* a step that continues from an event which is not the head branches after
  that event **only when a step was written in between**. Tool results alone
  are never an abandoned path (parallel calls answer in any order), and
  neither are other records of the response the new record belongs to, nor
  the records the harness injected (*quiet* steps: see
  :mod:`atif_converter.domain.v2.claude_code`);
* no branch is taken after an event in :attr:`TrajectoryPath.linear_after`:
  the events the consolidator showed to be inside a step that the records
  written since had added to. A step that continues from one of them is
  written after the head.

The same object holds the rule for step times. ATIF's validator reports a
step whose ``start_time`` is earlier than the previous step's in its
trajectory. The raw time stays on every event; when a step event's time is
earlier than a step event already on its path, the event states the later of
the two as the step's time, so the order the steps are written in is never
contradicted by their times. A branch restores the time the path had at the
event it continues from.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import NamedTuple


class Instant(NamedTuple):
    """One timestamp: the moment for comparing, and the text a document carries."""

    moment: datetime
    text: str


class Placement(NamedTuple):
    """How one step event joins its trajectory."""

    #: ``branch.after_event_id`` for the event, or ``None`` when it continues from the head.
    branch_after: str | None
    #: The time to state as the step's ``start_time`` and ``end_time`` because
    #: the event's own time is earlier than a step before it on the path, or ``None``.
    stated: Instant | None

    @property
    def stated_time(self) -> str | None:
        """The text of :attr:`stated`."""
        return self.stated.text if self.stated is not None else None


@dataclass(slots=True)
class TrajectoryPath:
    """The events written for one trajectory, as a tree with one live path."""

    #: The events no branch is taken after.
    linear_after: frozenset[str] = frozenset()
    #: Each event's predecessor, for every event of every path.
    _previous: dict[str, str | None] = field(default_factory=dict)
    #: The live path in order, and each of its events' position on it.
    _path: list[str] = field(default_factory=list)
    _position: dict[str, int] = field(default_factory=dict)
    #: The step events, each with the response it belongs to (``None`` for a
    #: user or system step, and for an agent record with no message id).
    _steps: dict[str, str | None] = field(default_factory=dict)
    #: The event that declared each action.
    _declared: dict[str, str] = field(default_factory=dict)
    #: The last event of each abandoned path, in the order they were abandoned.
    _tips: list[str] = field(default_factory=list)
    #: The latest step time on the live path, and what it was at each event.
    _floor: Instant | None = None
    _floor_at: dict[str, Instant | None] = field(default_factory=dict)

    @property
    def head(self) -> str | None:
        """The last event on the live path."""
        return self._path[-1] if self._path else None

    def knows(self, event_id: str) -> bool:
        """Whether ``event_id`` was written to this trajectory."""
        return event_id in self._previous

    def on_live_path(self, event_id: str) -> bool:
        """Whether ``event_id`` is on the path the next event continues."""
        return event_id in self._position

    def place_step(
        self,
        event_id: str,
        *,
        parent: str | None,
        when: Instant,
        response: str | None = None,
        linear: bool = False,
        quiet: bool = False,
    ) -> Placement:
        """Add a step event that continues from ``parent``, the last event of the record it names.

        ``linear`` appends the event to the head whatever ``parent`` is: a
        compaction boundary continues the conversation it compacts. A
        ``quiet`` step is never what makes a later record a branch.
        """
        target = None if linear else self.branch_target(parent, response)
        if target is not None:
            self._continue_from(target)
        self._append(event_id)
        if not quiet:
            self._steps[event_id] = response
        stated: Instant | None = None
        if self._floor is not None and when.moment < self._floor.moment:
            stated = self._floor
        else:
            self._floor = when
        self._floor_at[event_id] = self._floor
        return Placement(target, stated)

    def place_patch(self, event_id: str) -> None:
        """Add an event that changes the step before it and opens none (a late stop reason)."""
        self._append(event_id)
        self._floor_at[event_id] = self._floor

    def declare(self, event_id: str, action_ids: list[str]) -> None:
        """Record that ``event_id`` declared ``action_ids``."""
        for action_id in action_ids:
            self._declared.setdefault(action_id, event_id)

    def place_result(self, event_id: str, action_id: str) -> None:
        """Add an update of ``action_id``: on the live path, or on the abandoned path its call is on."""
        declared = self._declared.get(action_id)
        tip = None
        if declared is not None and declared not in self._position:
            tip = self._abandoned_tip_of(declared)
        if tip is None:
            self._append(event_id)
            self._floor_at[event_id] = self._floor
            return
        last = self._tips[tip]
        self._previous[event_id] = last
        self._tips[tip] = event_id
        self._floor_at[event_id] = self._floor_at.get(last)

    def branch_target(self, parent: str | None, response: str | None = None) -> str | None:
        """The event a step that continues from ``parent`` would branch after, or ``None``."""
        if (
            parent is None
            or parent == self.head
            or parent not in self._previous
            or parent in self.linear_after
        ):
            return None
        position = self._position.get(parent)
        if position is None:
            # The record continues an abandoned path: that path is the live one again.
            return parent
        written_since = [event for event in self._path[position + 1 :] if event in self._steps]
        if not written_since:
            return None
        if response is not None and all(self._steps[event] == response for event in written_since):
            return None
        return parent

    def _continue_from(self, target: str) -> None:
        head = self.head
        if head is not None and head != target:
            self._tips.append(head)
        position = self._position.get(target)
        if position is None:
            chain: list[str] = []
            current: str | None = target
            while current is not None:
                chain.append(current)
                current = self._previous[current]
            chain.reverse()
            self._path = chain
            self._position = {event: index for index, event in enumerate(chain)}
        else:
            for event in self._path[position + 1 :]:
                del self._position[event]
            del self._path[position + 1 :]
        self._floor = self._floor_at.get(target)

    def _append(self, event_id: str) -> None:
        self._previous[event_id] = self.head
        self._position[event_id] = len(self._path)
        self._path.append(event_id)

    def _abandoned_tip_of(self, declared: str) -> int | None:
        """The index of the abandoned path that holds the event ``declared``, oldest first."""
        visited: set[str] = set()
        for index, tip in enumerate(self._tips):
            current: str | None = tip
            while current is not None and current not in self._position and current not in visited:
                if current == declared:
                    return index
                visited.add(current)
                current = self._previous[current]
        return None


__all__ = ["Instant", "Placement", "TrajectoryPath"]

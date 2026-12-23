# SPDX-License-Identifier: Apache-2.0

"""``conformance/oracle_differences.json``: the differences from the official adapters that are accepted.

A DIFFERENCE is one thing the two converters state differently about one
session: the check it belongs to, the field, and a few named facts, each a
short word from a closed vocabulary (which side holds it, which way a count
leans, the name of the raw record it sits on). It carries no value from a
session. :data:`SIGNATURES` lists, for every field of every check, the facts a
difference on it has.

AN ENTRY of the file accepts differences. It has a stable id, the agent it
is about, a class, and matchers:

``theirs-wrong``
    The official adapter misstates the log, or writes a document that breaks
    a rule of the format. The entry carries the evidence an upstream issue
    needs: what the adapter does, the SDK file and line at the release the
    file names, and what the raw log says.
``ours-carries-more``
    The official output is right as far as it goes and this repository's
    emitter keeps something it does not. The entry names the field.
``ours-decides``
    Neither output misstates the log or breaks a rule of the format, and they
    differ because this repository's emitter decided something the format
    leaves open. The entry says what the emitter writes and why, what the
    official adapter writes and where in the SDK, and what the emitter's
    reading gives up, which is ``nothing`` only when it is nothing.

A difference where this repository's emitter is the wrong side has no class:
it is fixed in the converter and never listed. That includes one where the
official output states something the log states and this repository's does
not, unless the emitter leaves it out by a decision an ``ours-decides`` entry
states with what it gives up.

A MATCHER names a check, a field, and a value for every fact of that field's
signature, and matches a difference whose check, field and facts are exactly
those. It cannot leave a fact open, and it has no pattern syntax, so an entry
written for one field cannot accept a difference on another, or the same
field under another condition. Two entries may not hold the same matcher.

The file is held in both directions, as ``known_shapes.json`` is. A
difference no matcher matches is drift. Over the committed fixtures a matcher
that matched nothing is drift too: the entry is stale, or no fixture shows
what it accepts.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, cast

from atif_conformance.oracle.documents import TOKEN_FIELDS
from atif_converter.domain.agents import AgentSource

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from pathlib import Path

#: The file, relative to the repository root.
CLASSIFICATION_FILE: Final = "conformance/oracle_differences.json"
#: The ``schema`` this reader takes. A renamed or removed member moves it.
CLASSIFICATION_SCHEMA: Final = 1

THEIRS_WRONG: Final = "theirs-wrong"
OURS_CARRIES_MORE: Final = "ours-carries-more"
OURS_DECIDES: Final = "ours-decides"
CLASSES: Final = (THEIRS_WRONG, OURS_CARRIES_MORE, OURS_DECIDES)

CHECK_ADAPTER: Final = "oracle-adapter"
CHECK_TRAJECTORIES: Final = "oracle-trajectories"
CHECK_STEPS: Final = "oracle-steps"
CHECK_ACTIONS: Final = "oracle-actions"
CHECK_ACTION_FIELDS: Final = "oracle-action-fields"
CHECK_TOKENS: Final = "oracle-tokens"
CHECK_COMPACTION: Final = "oracle-compaction"
CHECK_STRICT: Final = "oracle-strict"

#: The checks a difference can belong to, in report order.
COMPARISON_CHECKS: Final = (
    CHECK_ADAPTER,
    CHECK_TRAJECTORIES,
    CHECK_STEPS,
    CHECK_ACTIONS,
    CHECK_ACTION_FIELDS,
    CHECK_TOKENS,
    CHECK_COMPACTION,
    CHECK_STRICT,
)

#: The facts a difference on each field of each check carries. A matcher states all of them.
SIGNATURES: Final[dict[tuple[str, str], tuple[str, ...]]] = {
    (CHECK_ADAPTER, "convert"): ("error", "form"),
    (CHECK_TRAJECTORIES, "trajectory"): ("side", "parent_reason", "record"),
    (CHECK_TRAJECTORIES, "parent_reason"): ("ours", "theirs"),
    (CHECK_TRAJECTORIES, "parent_trajectory_id"): ("relation", "parent_reason", "parent"),
    (CHECK_TRAJECTORIES, "parent_action_id"): ("ours", "theirs", "parent_reason"),
    (CHECK_STEPS, "step"): ("side", "ours", "source", "record"),
    (CHECK_STEPS, "source"): ("ours", "theirs", "record"),
    (CHECK_STEPS, "trajectory"): ("source", "record"),
    (CHECK_STEPS, "start_time"): ("ours", "recorded", "record"),
    (CHECK_ACTIONS, "action"): ("side", "ours", "record"),
    (CHECK_ACTIONS, "name"): ("theirs", "record"),
    (CHECK_ACTIONS, "trajectory"): ("record",),
    (CHECK_ACTION_FIELDS, "canonical.type"): ("ours", "theirs"),
    (CHECK_ACTION_FIELDS, "exit_code"): ("ours", "theirs", "canonical"),
    (CHECK_ACTION_FIELDS, "approval"): ("ours", "theirs"),
    (CHECK_ACTION_FIELDS, "errored"): ("ours", "theirs", "decision", "call", "log"),
    **{(CHECK_TOKENS, name): ("relation", "ours", "theirs", "condition") for name in TOKEN_FIELDS},
    (CHECK_TOKENS, "cost_usd"): ("ours", "theirs"),
    (CHECK_TOKENS, "response_id"): ("ours", "theirs", "condition"),
    (CHECK_COMPACTION, "steps"): ("ours", "theirs"),
    (CHECK_STRICT, "finding"): ("side", "severity", "rule", "step"),
}

_ENTRY_ID: Final = re.compile(r"(claude-code|codex)/[a-z0-9]+(?:-[a-z0-9]+)*")
#: A place in the SDK: a path under ``atif/``, a line, and optionally the last line of a span.
_SDK_PLACE: Final = re.compile(r"atif/[A-Za-z0-9_/]+\.py:\d+(?:-\d+)?")
_VERSION: Final = re.compile(r"\d+\.\d+\.\d+")


class ClassificationError(ValueError):
    """The classification file is missing, is not JSON, or is not in the form this reader takes."""


@dataclass(frozen=True, slots=True)
class Difference:
    """One thing the two converters state differently about one session.

    ``facts`` are ``(name, value)`` pairs in the order of the field's
    signature. ``subject`` is the id of what differs (an event id, an action
    id, a trajectory id), for evidence over synthetic sessions; it is no part
    of what a matcher compares.
    """

    check: str
    field: str
    facts: tuple[tuple[str, str], ...]
    subject: str = ""

    def signature(self) -> str:
        """The difference as one line: ``field`` and its facts."""
        stated = ", ".join(f"{name}={value}" for name, value in self.facts)
        return f"`{self.field}` ({stated})" if stated else f"`{self.field}`"


def difference(check: str, field_name: str, subject: str = "", **facts: str) -> Difference:
    """A :class:`Difference` whose facts are exactly the field's signature, in its order.

    Raises
    ------
    KeyError
        ``check`` and ``field_name`` name no signature, or ``facts`` are not its facts.
    """
    names = SIGNATURES[check, field_name]
    if set(facts) != set(names):
        msg = f"{check} {field_name}: facts {sorted(facts)} are not the signature {list(names)}"
        raise KeyError(msg)
    return Difference(check, field_name, tuple((name, facts[name]) for name in names), subject)


@dataclass(frozen=True, slots=True)
class Matcher:
    """A check, a field, and a value for every fact of the field's signature."""

    check: str
    field: str
    when: tuple[tuple[str, str], ...]

    def matches(self, found: Difference) -> bool:
        """Whether ``found`` is the difference this matcher states, fact for fact."""
        return (self.check, self.field, self.when) == (found.check, found.field, found.facts)


@dataclass(frozen=True, slots=True)
class Evidence:
    """What an upstream issue about a ``theirs-wrong`` entry needs."""

    #: What the official adapter does.
    official: str
    #: Where in the SDK, as ``atif/<path>.py:<line>`` at the release the file names.
    sdk: tuple[str, ...]
    #: What the raw log says.
    raw: str


@dataclass(frozen=True, slots=True)
class Decision:
    """What an ``ours-decides`` entry states about a difference neither side is wrong on."""

    #: What this repository's emitter writes, and why.
    ours: str
    #: What the official adapter writes.
    official: str
    #: Where in the SDK, as ``atif/<path>.py:<line>`` at the release the file names.
    sdk: tuple[str, ...]
    #: What this repository's reading does not carry that the official one does.
    gives_up: str


@dataclass(frozen=True, slots=True)
class Entry:
    """One accepted difference: who it is about, its class, and what it matches."""

    id: str
    agent: AgentSource
    kind: str
    matchers: tuple[Matcher, ...]
    #: The field this repository's emitter carries, for an ``ours-carries-more`` entry.
    carried: str = ""
    evidence: Evidence | None = None
    decision: Decision | None = None

    def reason(self) -> str:
        """The entry's justification as one line: the field, the evidence, or the decision."""
        if self.decision is not None:
            places = ", ".join(self.decision.sdk)
            return (
                f"{self.decision.ours} The official adapter: {self.decision.official} "
                f"({places}). Given up: {self.decision.gives_up}"
            )
        if self.evidence is None:
            return self.carried
        places = ", ".join(self.evidence.sdk)
        return f"{self.evidence.official} ({places}). The raw log: {self.evidence.raw}"


@dataclass(frozen=True, slots=True)
class Classification:
    """The file, read: the SDK release its evidence cites, and the entries."""

    atif_version: str
    entries: tuple[Entry, ...]

    def for_agent(self, agent: AgentSource) -> tuple[Entry, ...]:
        """The entries about ``agent``, in file order."""
        return tuple(entry for entry in self.entries if entry.agent is agent)

    def entry_for(self, agent: AgentSource, found: Difference) -> tuple[Entry, int] | None:
        """The entry of ``agent`` that accepts ``found`` and the index of its matcher, if any."""
        for entry in self.for_agent(agent):
            for index, matcher in enumerate(entry.matchers):
                if matcher.matches(found):
                    return entry, index
        return None


@dataclass(slots=True)
class Tally:
    """What a run found for one agent: the classified differences by entry, and the rest.

    ``occurrences`` and ``sessions`` are keyed by entry id; ``fired`` holds
    ``(entry id, matcher index)`` for every matcher that matched something;
    ``unclassified`` maps each session to the differences no entry accepts.
    """

    occurrences: dict[str, int] = field(default_factory=dict[str, int])
    sessions: dict[str, set[str]] = field(default_factory=dict[str, set[str]])
    fired: set[tuple[str, int]] = field(default_factory=set[tuple[str, int]])
    by_check: dict[str, dict[str, int]] = field(default_factory=dict[str, dict[str, int]])
    unclassified: dict[str, list[Difference]] = field(default_factory=dict[str, list[Difference]])

    def add(
        self,
        classification: Classification,
        agent: AgentSource,
        session: str,
        found: Iterable[Difference],
    ) -> None:
        """Hold every difference of one session to the entries of ``agent``."""
        for item in found:
            accepted = classification.entry_for(agent, item)
            if accepted is None:
                self.unclassified.setdefault(session, []).append(item)
                continue
            entry, index = accepted
            self.occurrences[entry.id] = self.occurrences.get(entry.id, 0) + 1
            self.sessions.setdefault(entry.id, set()).add(session)
            self.fired.add((entry.id, index))
            per_check = self.by_check.setdefault(item.check, {})
            per_check[entry.id] = per_check.get(entry.id, 0) + 1

    def stale(self, entries: Iterable[Entry]) -> list[tuple[Entry, Matcher]]:
        """Every matcher of ``entries`` that matched no difference of the run."""
        return [
            (entry, matcher)
            for entry in entries
            for index, matcher in enumerate(entry.matchers)
            if (entry.id, index) not in self.fired
        ]


# --------------------------------------------------------------------------- reading the file


def _mapping(value: object, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        msg = f"{where} is not a JSON object"
        raise ClassificationError(msg)
    return cast("dict[str, Any]", value)


def _sequence(value: object, where: str) -> list[Any]:
    if not isinstance(value, list) or not value:
        msg = f"{where} is not a non-empty JSON array"
        raise ClassificationError(msg)
    return cast("list[Any]", value)


def _string(value: object, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        msg = f"{where} is not a non-empty string"
        raise ClassificationError(msg)
    return value


def _matcher(value: object, where: str) -> Matcher:
    raw = _mapping(value, where)
    check = _string(raw.get("check"), f"{where}.check")
    field_name = _string(raw.get("field"), f"{where}.field")
    names = SIGNATURES.get((check, field_name))
    if names is None:
        msg = f"{where}: no difference is reported on field {field_name!r} of check {check!r}"
        raise ClassificationError(msg)
    when = _mapping(raw.get("when"), f"{where}.when")
    if set(when) != set(names):
        msg = (
            f"{where}.when states {sorted(when)}, and a difference on {field_name!r} of "
            f"{check!r} carries {list(names)}: a matcher states every one and nothing else"
        )
        raise ClassificationError(msg)
    if set(raw) - {"check", "field", "when"}:
        msg = f"{where} has members other than check, field and when"
        raise ClassificationError(msg)
    return Matcher(
        check,
        field_name,
        tuple((name, _string(when[name], f"{where}.when.{name}")) for name in names),
    )


def _places(value: object, where: str) -> tuple[str, ...]:
    places = tuple(_string(place, f"{where}[]") for place in _sequence(value, where))
    for place in places:
        if _SDK_PLACE.fullmatch(place) is None:
            msg = f"{where} names {place!r}, which is not `atif/<path>.py:<line>`"
            raise ClassificationError(msg)
    return places


def _evidence(value: object, where: str) -> Evidence:
    raw = _mapping(value, where)
    return Evidence(
        official=_string(raw.get("official"), f"{where}.official"),
        sdk=_places(raw.get("sdk"), f"{where}.sdk"),
        raw=_string(raw.get("raw"), f"{where}.raw"),
    )


def _decision(value: object, where: str) -> Decision:
    raw = _mapping(value, where)
    return Decision(
        ours=_string(raw.get("ours"), f"{where}.ours"),
        official=_string(raw.get("official"), f"{where}.official"),
        sdk=_places(raw.get("sdk"), f"{where}.sdk"),
        gives_up=_string(raw.get("gives_up"), f"{where}.gives_up"),
    )


def _entry(value: object, where: str) -> Entry:
    raw = _mapping(value, where)
    entry_id = _string(raw.get("id"), f"{where}.id")
    if _ENTRY_ID.fullmatch(entry_id) is None:
        msg = f"{where}.id is {entry_id!r}, not `<agent>/<name>` in lower case with dashes"
        raise ClassificationError(msg)
    agent_name = _string(raw.get("agent"), f"{where}.agent")
    if agent_name not in {agent.value for agent in AgentSource}:
        msg = f"{where}.agent is {agent_name!r}, which is no agent this repository converts"
        raise ClassificationError(msg)
    if not entry_id.startswith(f"{agent_name}/"):
        msg = f"{where}.id {entry_id!r} does not start with its agent, {agent_name!r}"
        raise ClassificationError(msg)
    kind = _string(raw.get("class"), f"{where}.class")
    if kind not in CLASSES:
        msg = f"{where}.class is {kind!r}; the classes are {', '.join(CLASSES)}"
        raise ClassificationError(msg)
    matchers = tuple(
        _matcher(item, f"{where}.matchers[{index}]")
        for index, item in enumerate(_sequence(raw.get("matchers"), f"{where}.matchers"))
    )
    if kind == THEIRS_WRONG:
        return Entry(
            entry_id,
            AgentSource(agent_name),
            kind,
            matchers,
            evidence=_evidence(raw.get("evidence"), f"{where}.evidence"),
        )
    if kind == OURS_DECIDES:
        return Entry(
            entry_id,
            AgentSource(agent_name),
            kind,
            matchers,
            decision=_decision(raw.get("decision"), f"{where}.decision"),
        )
    return Entry(
        entry_id,
        AgentSource(agent_name),
        kind,
        matchers,
        carried=_string(raw.get("field"), f"{where}.field"),
    )


def parse_classification(document: object, where: str = CLASSIFICATION_FILE) -> Classification:
    """The classification a decoded JSON document states.

    Raises
    ------
    ClassificationError
        The document is not in the form this reader takes: another schema, an
        entry without what its class requires, a matcher that leaves a fact
        open or names a field no difference is reported on, an id used twice,
        or one matcher held by two entries.
    """
    raw = _mapping(document, where)
    if raw.get("schema") != CLASSIFICATION_SCHEMA:
        msg = f"{where}: schema is {raw.get('schema')!r}; this reader takes {CLASSIFICATION_SCHEMA}"
        raise ClassificationError(msg)
    version = _string(raw.get("atif_version"), f"{where}.atif_version")
    if _VERSION.fullmatch(version) is None:
        msg = f"{where}.atif_version is {version!r}, not an X.Y.Z version"
        raise ClassificationError(msg)
    entries = tuple(
        _entry(item, f"{where}.entries[{index}]")
        for index, item in enumerate(_sequence(raw.get("entries"), f"{where}.entries"))
    )
    seen_ids: set[str] = set()
    seen_matchers: dict[tuple[AgentSource, Matcher], str] = {}
    for entry in entries:
        if entry.id in seen_ids:
            msg = f"{where}: the id {entry.id!r} is used twice"
            raise ClassificationError(msg)
        seen_ids.add(entry.id)
        for matcher in entry.matchers:
            holder = seen_matchers.setdefault((entry.agent, matcher), entry.id)
            if holder != entry.id or entry.matchers.count(matcher) > 1:
                msg = (
                    f"{where}: {entry.id!r} and {holder!r} hold the same matcher, so one "
                    "difference would have two classes"
                )
                raise ClassificationError(msg)
    return Classification(version, entries)


def load_classification(repo_root: Path) -> Classification:
    """The classification file of the repository at ``repo_root``.

    Raises
    ------
    ClassificationError
        The file is missing, is not JSON, or is not in the form this reader takes.
    """
    path = repo_root / CLASSIFICATION_FILE
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        msg = f"{CLASSIFICATION_FILE} could not be read: {type(exc).__name__}"
        raise ClassificationError(msg) from exc
    except ValueError as exc:
        msg = f"{CLASSIFICATION_FILE} is not JSON: {exc}"
        raise ClassificationError(msg) from exc
    return parse_classification(document)


def table(tally: Tally, entries: Iterable[Entry]) -> list[str]:
    """The classification table: class, entry, sessions and occurrences, one line each."""
    return [
        f"{entry.kind}: `{entry.id}` in {len(tally.sessions.get(entry.id, ()))} session(s), "
        f"{tally.occurrences.get(entry.id, 0)} occurrence(s)"
        for entry in entries
    ]


def classified_counts(counts: Mapping[str, int]) -> str:
    """Entry ids with their counts, as one phrase."""
    return ", ".join(f"`{entry_id}` {count}" for entry_id, count in sorted(counts.items()))


__all__ = [
    "CHECK_ACTIONS",
    "CHECK_ACTION_FIELDS",
    "CHECK_ADAPTER",
    "CHECK_COMPACTION",
    "CHECK_STEPS",
    "CHECK_STRICT",
    "CHECK_TOKENS",
    "CHECK_TRAJECTORIES",
    "CLASSES",
    "CLASSIFICATION_FILE",
    "CLASSIFICATION_SCHEMA",
    "COMPARISON_CHECKS",
    "OURS_CARRIES_MORE",
    "OURS_DECIDES",
    "SIGNATURES",
    "THEIRS_WRONG",
    "Classification",
    "ClassificationError",
    "Decision",
    "Difference",
    "Entry",
    "Evidence",
    "Matcher",
    "Tally",
    "classified_counts",
    "difference",
    "load_classification",
    "parse_classification",
    "table",
]

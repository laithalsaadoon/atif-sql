# SPDX-License-Identifier: Apache-2.0

"""The allowlist of record shapes, and what a set of transcripts adds to it.

Claude Code and Codex change what they write between releases, and a record
type the converter has never heard of converts cleanly: it's counted as
``other`` and dropped. This module holds the three pure parts of the check
for that (no I/O beyond reading the allowlist):

* THE ALLOWLIST, ``conformance/known_shapes.json``. One object per harness,
  each with the CLI version it was last checked against
  (``verified_through``), sections that map a name to a :class:`Disposition`,
  and sections that list the keys seen on a record.
  :func:`load_known_shapes` reads it. It is development data: nothing in the
  shipped packages reads it, and the conformance tool is its one consumer
  beside the release watch.
* THE INVENTORY, :class:`Inventory`. Fed parsed records one at a time, it
  notes each record's type, the kind inside it (a ``system`` subtype, an
  attachment type, a Codex payload or item type), its content block types,
  its keys and the CLI version stamped on it, with one example source each.
* THE DIFF, :func:`diff_inventory`: what the inventory holds that the
  allowlist doesn't, as :class:`ConformanceDiff`.

A DISPOSITION says how the loss report counts a record of that name.
``converted`` reaches a step, ``captured`` becomes a ``session_events`` row,
``dropped`` does neither. Dropped doesn't mean unread: the Codex converter
reads ``session_meta``, ``turn_context`` and ``token_count`` for the agent
block, turn ids and token counts, and counts each as dropped because none
becomes a step or a row of its own. A record type whose fate depends on the
kind inside it (``system``, ``attachment``, ``event_msg``) carries the best
disposition one of its kinds gets, and the section for the kind refines it.
A Codex ``item_completed`` event follows the same rule one level down: it is
``captured`` because some of the item types it carries are. A Claude Code
``system`` record is ``converted`` for the same reason: two of its subtypes,
``compact_boundary`` and ``api_error``, are steps of the ATIF v2 document the
corpus stores, and the loss report counts each as converted. The
``session_events`` row of such a record is still written, and the record is
counted once. A Codex compaction is a step the same way, whichever record
holds it: the ``compacted`` record, the ``context_compacted`` event and the
completed ``ContextCompaction`` item are each ``converted``, and so is the
``error`` event (``STEP_RECORD_TYPES``, ``STEP_EVENT_TYPES`` and
``STEP_ITEM_TYPES`` in ``atif_converter.domain.v2.codex``). Where one
compaction is held by more than one of them, the richest is the step and the
others are counted captured.

``origin_kinds`` lists who Claude Code says wrote a user record: the ``kind``
of the record's ``origin``. Each is ``converted``, because the record becomes
a step whoever wrote it; what the kind decides is the step's author, in
``atif_duck.domain.authorship``. A user record whose ``origin`` names no kind
is counted as :data:`MISSING_KIND`, which the allowlist never lists: the
member the conversion reads moved.

A name ending in ``*`` is a prefix: ``hook_*`` covers every attachment type
the converter captures by that prefix. Key sections are only compared for a
scope the allowlist lists, so a record type with no key list isn't checked
for new keys.

KEYS BELOW THE FIRST LEVEL. A release that renames a member the conversion
reads leaves every record type and every top-level key as it was, so three
key sections look further down:

* ``nested_keys`` lists the keys of an object inside a record. Its scopes are
  paths: the record's scope (a Claude Code record type, or a Codex payload
  scope such as ``event_msg/token_count``), then the members to follow, joined
  by dots (``assistant.message``, ``event_msg/token_count.info.last_token_usage``).
  A member written ``name[]`` is a list, and the keys are those of every
  object in it. The inventory walks exactly the paths the allowlist lists, so
  a free-form object (a tool's input, a tool's structured result) is never
  walked. One Codex scope starts at the rollout line itself, whatever its
  record type: :data:`CODEX_LINE_SCOPE` (``line.images[]`` is each entry of a
  line's top-level ``images`` list).
* ``content_block_keys`` lists the keys of a content block, by block type. A
  block inside a Claude Code tool result is scoped ``tool_result/<type>``.
* ``sidecar_keys`` lists the keys of a file that sits beside a transcript:
  ``agent_meta`` is a subagent's ``agent-<id>.meta.json``.

A value that is not the kind the conversion reads is a finding of its own. A
path that should lead to an object and leads to something else adds the key
:data:`NOT_AN_OBJECT` to its scope, and a message ``content`` that is neither
text nor a list of blocks is counted as the block type :data:`NOT_BLOCKS`.

``conformance/tests/test_conformance_known_shapes.py`` holds the allowlist
and the converter's code to the same names and dispositions, in both
directions, for record types and the kinds inside them. The content block
sections are kept by hand: the scan uses their names, and nothing checks
their dispositions against the converters.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from enum import StrEnum
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from atif_converter.domain.agents import AgentSource

if TYPE_CHECKING:
    from collections.abc import Mapping

#: The allowlist, at the root of the conformance tool's tree.
KNOWN_SHAPES_FILENAME: Final = "known_shapes.json"
KNOWN_SHAPES_PATH: Final = Path(__file__).resolve().parents[1] / KNOWN_SHAPES_FILENAME

#: The ``schema`` value this module reads. A change to the file's layout
#: (a renamed section, a new value shape) moves it.
KNOWN_SHAPES_SCHEMA: Final = 1

#: The allowlist's key for each agent. The agent's own value has a hyphen,
#: which the file's keys don't.
HARNESS_KEYS: Final[dict[AgentSource, str]] = {
    AgentSource.CLAUDE_CODE: "claude_code",
    AgentSource.CODEX: "codex",
}

#: Sections whose new names are reported as ``new_types``: a record's own
#: type and the content block types inside a message. Every other name
#: section is a kind inside a record type and is reported as ``new_subtypes``.
TYPE_SECTIONS: Final = frozenset({"record_types", "content_block_types", "tool_result_block_types"})

#: The name a record with no string ``type`` is counted under.
MISSING_TYPE: Final = "(no type)"

#: The section of the kinds a Claude Code user record's ``origin`` names, and
#: the name an ``origin`` with no kind is counted under.
ORIGIN_KINDS_SECTION: Final = "origin_kinds"
MISSING_KIND: Final = "(no kind)"

#: The scope of a key section that is one flat list (``usage_keys``).
FLAT_SCOPE: Final = ""

#: The key section whose scopes are paths into a record, and how a path is written.
NESTED_SECTION: Final = "nested_keys"
#: The nested scope that starts at a Codex rollout line, above its payload and for every
#: record type: the members Codex writes beside ``payload`` are the line's, not the record's.
CODEX_LINE_SCOPE: Final = "line"
PATH_SEPARATOR: Final = "."
LIST_MARK: Final = "[]"

#: The key section of content blocks, by block type, and of the files beside a transcript.
BLOCK_KEYS_SECTION: Final = "content_block_keys"
SIDECAR_SECTION: Final = "sidecar_keys"
#: The scope of a subagent's ``agent-<id>.meta.json`` under :data:`SIDECAR_SECTION`.
AGENT_META_SCOPE: Final = "agent_meta"
#: The section that lists the forms of the files under a Claude Code session's
#: side directory (``scan.side_file_form``): ``converted`` for a form the
#: converter reads, ``dropped`` for one it leaves to the source archive.
SIDE_FILES_SECTION: Final = "side_files"

#: The key a nested scope gets when its path leads to a value that is not an object.
NOT_AN_OBJECT: Final = "(not an object)"
#: The block type a message ``content`` is counted under when it is neither text nor a list,
#: and the one a list member is counted under when it is not an object.
NOT_BLOCKS: Final = "(not text or a list of blocks)"
NOT_A_BLOCK: Final = "(not an object)"

_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_PREFIX_MARK: Final = "*"
_ITEM_EVENT_TYPES: Final = frozenset({"item_started", "item_completed"})


class Disposition(StrEnum):
    """What the converter does with a record of a known name."""

    CONVERTED = "converted"
    CAPTURED = "captured"
    DROPPED = "dropped"


class KnownShapesError(Exception):
    """The allowlist file is missing, unreadable, or not the shape this module reads."""


# --------------------------------------------------------------------------- the allowlist


@dataclass(frozen=True, slots=True)
class HarnessShapes:
    """One harness's half of the allowlist.

    ``names`` maps a section to its ``name -> disposition`` entries, and
    ``keys`` maps a key section to ``scope -> key names`` (a flat list sits
    under :data:`FLAT_SCOPE`).
    """

    verified_through: str
    names: Mapping[str, Mapping[str, Disposition]]
    keys: Mapping[str, Mapping[str, frozenset[str]]]

    def disposition(self, section: str, name: str) -> Disposition | None:
        """The disposition of ``name`` in ``section``, or ``None`` when it isn't listed.

        An exact entry wins over a prefix entry.
        """
        entries = self.names.get(section)
        if entries is None:
            return None
        exact = entries.get(name)
        if exact is not None:
            return exact
        for pattern, disposition in entries.items():
            if pattern.endswith(_PREFIX_MARK) and name.startswith(pattern[: -len(_PREFIX_MARK)]):
                return disposition
        return None

    def nested_paths(self) -> dict[str, tuple[tuple[str, ...], ...]]:
        """The paths ``nested_keys`` lists, by the record scope each starts at.

        ``{"assistant": (("message",),)}`` for the scope ``assistant.message``.
        """
        paths: dict[str, list[tuple[str, ...]]] = {}
        for scope in self.keys.get(NESTED_SECTION, {}):
            record_scope, *members = scope.split(PATH_SEPARATOR)
            if members:
                paths.setdefault(record_scope, []).append(tuple(members))
        return {scope: tuple(found) for scope, found in paths.items()}


@dataclass(frozen=True, slots=True)
class KnownShapes:
    """The parsed allowlist: one :class:`HarnessShapes` per agent."""

    schema: int
    harnesses: Mapping[AgentSource, HarnessShapes]

    def for_agent(self, agent: AgentSource) -> HarnessShapes:
        """The allowlist half for ``agent``."""
        return self.harnesses[agent]


def _parse_harness(key: str, raw: Any) -> HarnessShapes:
    if not isinstance(raw, dict):
        msg = f"{KNOWN_SHAPES_FILENAME}: {key!r} is not an object"
        raise KnownShapesError(msg)
    verified_through = raw.get("verified_through")
    if not isinstance(verified_through, str) or version_key(verified_through) is None:
        msg = f"{KNOWN_SHAPES_FILENAME}: {key}.verified_through is not a version"
        raise KnownShapesError(msg)
    names: dict[str, dict[str, Disposition]] = {}
    keys: dict[str, dict[str, frozenset[str]]] = {}
    for section, value in raw.items():
        if section == "verified_through":
            continue
        try:
            if isinstance(value, list):
                keys[section] = {FLAT_SCOPE: frozenset(_strings(value))}
            elif section.endswith("_keys"):
                keys[section] = {
                    scope: frozenset(_strings(names_)) for scope, names_ in value.items()
                }
            else:
                names[section] = {name: Disposition(text) for name, text in value.items()}
        except (AttributeError, TypeError, ValueError) as exc:
            msg = f"{KNOWN_SHAPES_FILENAME}: {key}.{section} is malformed ({exc})"
            raise KnownShapesError(msg) from exc
    return HarnessShapes(verified_through=verified_through, names=names, keys=keys)


def _strings(values: object) -> list[str]:
    strings: list[str] = []
    for value in values if isinstance(values, list) else [None]:
        if not isinstance(value, str):
            msg = "expected a list of strings"
            raise TypeError(msg)
        strings.append(value)
    return strings


def parse_known_shapes(document: Any) -> KnownShapes:
    """Parse an allowlist document, or raise :class:`KnownShapesError`."""
    if not isinstance(document, dict) or document.get("schema") != KNOWN_SHAPES_SCHEMA:
        msg = f"{KNOWN_SHAPES_FILENAME}: expected an object with schema {KNOWN_SHAPES_SCHEMA}"
        raise KnownShapesError(msg)
    harnesses = {
        agent: _parse_harness(key, document.get(key)) for agent, key in HARNESS_KEYS.items()
    }
    return KnownShapes(schema=KNOWN_SHAPES_SCHEMA, harnesses=harnesses)


@cache
def load_known_shapes() -> KnownShapes:
    """The allowlist committed beside the conformance tool."""
    try:
        document = json.loads(KNOWN_SHAPES_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        msg = f"{KNOWN_SHAPES_PATH} is unreadable ({exc})"
        raise KnownShapesError(msg) from exc
    return parse_known_shapes(document)


# --------------------------------------------------------------------------- versions


def version_key(version: str) -> tuple[int, int, int] | None:
    """``(major, minor, patch)`` from the start of a CLI version, or ``None``."""
    match = _VERSION.match(version)
    if match is None:
        return None
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch)


def is_newer_version(version: str, verified_through: str) -> bool:
    """Whether ``version`` is past the one the allowlist was checked against.

    A version this can't parse counts as newer: it's one nobody has looked at.
    """
    seen = version_key(version)
    verified = version_key(verified_through)
    if seen is None or verified is None:
        return True
    return seen > verified


# --------------------------------------------------------------------------- the inventory


@dataclass(slots=True)
class Sighting:
    """How often a name was seen, and one source that carried it."""

    count: int = 0
    example: str = ""


@dataclass(slots=True)
class Inventory:
    """What a set of transcripts holds, by name, with one example source each.

    Feed it with :meth:`observe`, one parsed record at a time, each with the
    path it came from. It keeps no record and no value: only names, counts
    and paths. ``version_sources`` lists every source a CLI version was
    stamped in, in the order the sources arrived. ``nested`` are the paths to
    follow below a record's first level (:meth:`HarnessShapes.nested_paths`);
    without it only the first level, the content blocks and the usage block
    are read.
    """

    agent: AgentSource
    nested: Mapping[str, tuple[tuple[str, ...], ...]] = field(
        default_factory=dict[str, tuple[tuple[str, ...], ...]]
    )
    records: int = 0
    names: dict[str, dict[str, Sighting]] = field(default_factory=dict)
    keys: dict[str, dict[str, dict[str, str]]] = field(default_factory=dict)
    version_sources: dict[str, list[str]] = field(default_factory=dict)
    _seen_keys: dict[tuple[str, str], set[str]] = field(default_factory=dict)

    def observe(self, record: dict[str, Any], source: str) -> None:
        """Note one record's names, keys and CLI version."""
        self.records += 1
        if self.agent is AgentSource.CODEX:
            self._observe_codex(record, source)
        else:
            self._observe_claude_code(record, source)

    def _name(self, section: str, name: str, source: str) -> None:
        sightings = self.names.get(section)
        if sightings is None:
            sightings = self.names[section] = {}
        sighting = sightings.get(name)
        if sighting is None:
            sightings[name] = Sighting(1, source)
        else:
            sighting.count += 1

    def _keys(self, section: str, scope: str, mapping: dict[str, Any], source: str) -> None:
        seen = self._seen_keys.get((section, scope))
        if seen is None:
            seen = self._seen_keys[section, scope] = set()
        # One C-level subset test per record; the loop below runs only for a
        # record that carries a key this scope hasn't shown before.
        if seen.issuperset(mapping):
            return
        examples = self.keys.setdefault(section, {}).setdefault(scope, {})
        for key in mapping:
            if key not in seen:
                seen.add(key)
                examples[key] = source

    def _version(self, version: str, source: str) -> None:
        sources = self.version_sources.get(version)
        if sources is None:
            self.version_sources[version] = [source]
        elif sources[-1] != source:
            sources.append(source)

    def observe_sidecar(self, document: dict[str, Any], source: str) -> None:
        """Note the keys of a subagent's ``agent-<id>.meta.json``."""
        self._keys(SIDECAR_SECTION, AGENT_META_SCOPE, document, source)

    def observe_side_file(self, form: str, source: str) -> None:
        """Note the form of one file under a session's side directory."""
        self._name(SIDE_FILES_SECTION, form, source)

    def _nested(self, record_scope: str, root: dict[str, Any], source: str) -> None:
        """Note the keys of every object the allowlist's paths lead to under ``root``."""
        for path in self.nested.get(record_scope, ()):
            scope = PATH_SEPARATOR.join((record_scope, *path))
            found: list[Any] = [root]
            for member in path:
                name = member.removesuffix(LIST_MARK)
                values = [holder.get(name) for holder in found if isinstance(holder, dict)]
                if member.endswith(LIST_MARK):
                    # A member that should be a list and is not stays in `found` as it is, so
                    # the kind check below reports it.
                    values = [
                        item
                        for value in values
                        for item in (value if isinstance(value, list) else [value])
                    ]
                found = [value for value in values if value is not None]
            for value in found:
                if isinstance(value, dict):
                    self._keys(NESTED_SECTION, scope, value, source)
                else:
                    self._keys(NESTED_SECTION, scope, {NOT_AN_OBJECT: None}, source)

    def _blocks(self, section: str, content: Any, source: str, key_prefix: str = "") -> None:
        if content is None or isinstance(content, str):
            return
        if not isinstance(content, list):
            self._name(section, NOT_BLOCKS, source)
            return
        for block in content:
            if not isinstance(block, dict):
                self._name(section, NOT_A_BLOCK, source)
                continue
            block_type = block.get("type")
            if not isinstance(block_type, str):
                self._name(section, MISSING_TYPE, source)
                continue
            self._name(section, block_type, source)
            self._keys(BLOCK_KEYS_SECTION, key_prefix + block_type, block, source)
            if block_type == "tool_result" and section == "content_block_types":
                self._blocks(
                    "tool_result_block_types", block.get("content"), source, "tool_result/"
                )

    def _observe_claude_code(self, record: dict[str, Any], source: str) -> None:
        raw_type = record.get("type")
        record_type = raw_type if isinstance(raw_type, str) else MISSING_TYPE
        self._name("record_types", record_type, source)
        self._keys("top_level_keys", record_type, record, source)
        self._nested(record_type, record, source)
        version = record.get("version")
        if isinstance(version, str):
            self._version(version, source)
        if record_type == "system":
            subtype = record.get("subtype")
            if isinstance(subtype, str):
                self._name("system_subtypes", subtype, source)
        elif record_type == "attachment":
            attachment = record.get("attachment")
            kind = attachment.get("type") if isinstance(attachment, dict) else None
            if isinstance(kind, str):
                self._name("attachment_types", kind, source)
        elif record_type in {"user", "assistant"}:
            if record_type == "user":
                self._origin(record.get("origin"), source)
            message = record.get("message")
            if not isinstance(message, dict):
                return
            self._blocks("content_block_types", message.get("content"), source)
            usage = message.get("usage")
            if record_type == "assistant" and isinstance(usage, dict):
                self._keys("usage_keys", FLAT_SCOPE, usage, source)

    def _origin(self, origin: Any, source: str) -> None:
        """Note the kind a user record's ``origin`` names, read as the conversion reads it."""
        if origin is None:
            return
        kind = origin.get("kind") if isinstance(origin, dict) else origin
        name = kind if isinstance(kind, str) and kind else MISSING_KIND
        self._name(ORIGIN_KINDS_SECTION, name, source)

    def _observe_codex(self, record: dict[str, Any], source: str) -> None:
        raw_type = record.get("type")
        record_type = raw_type if isinstance(raw_type, str) else MISSING_TYPE
        self._name("record_types", record_type, source)
        self._keys("top_level_keys", record_type, record, source)
        self._nested(CODEX_LINE_SCOPE, record, source)
        payload = record.get("payload")
        if not isinstance(payload, dict):
            return
        if record_type == "session_meta":
            version = payload.get("cli_version")
            if isinstance(version, str):
                self._version(version, source)
        if record_type not in {"response_item", "event_msg"}:
            self._keys("payload_keys", record_type, payload, source)
            self._nested(record_type, payload, source)
            return
        payload_type = payload.get("type")
        if not isinstance(payload_type, str):
            return
        self._keys("payload_keys", f"{record_type}/{payload_type}", payload, source)
        self._nested(f"{record_type}/{payload_type}", payload, source)
        if record_type == "response_item":
            self._name("response_item_types", payload_type, source)
            if payload_type == "message":
                self._blocks("content_block_types", payload.get("content"), source)
            return
        self._name("event_msg_types", payload_type, source)
        if payload_type in _ITEM_EVENT_TYPES:
            item = payload.get("item")
            item_type = item.get("type") if isinstance(item, dict) else None
            if isinstance(item_type, str):
                self._name("item_types", item_type, source)


# --------------------------------------------------------------------------- the diff


@dataclass(frozen=True, slots=True)
class NewName:
    """A type or subtype the allowlist doesn't list."""

    section: str
    name: str
    count: int
    example: str

    def to_json(self) -> dict[str, Any]:
        """The entry as it appears under ``new_types`` / ``new_subtypes``."""
        return {
            "section": self.section,
            "name": self.name,
            "count": self.count,
            "example": self.example,
        }


@dataclass(frozen=True, slots=True)
class NewKey:
    """A key the allowlist doesn't list for a scope it has a key list for."""

    section: str
    scope: str | None
    name: str
    example: str

    def to_json(self) -> dict[str, Any]:
        """The entry as it appears under ``new_keys``."""
        return {
            "section": self.section,
            "scope": self.scope,
            "name": self.name,
            "example": self.example,
        }


@dataclass(frozen=True, slots=True)
class NewVersion:
    """A CLI version past ``verified_through``, and the sources stamped with it."""

    version: str
    sources: tuple[str, ...]

    def to_json(self) -> dict[str, Any]:
        """The entry as it appears under ``new_cli_versions``."""
        return {"version": self.version, "files": len(self.sources), "example": self.sources[0]}


@dataclass(frozen=True, slots=True)
class ConformanceDiff:
    """What an inventory holds that the allowlist doesn't.

    New types and subtypes are the failures (:attr:`has_new_shapes`): the
    converter has no reviewed answer for them. New keys and new CLI versions
    are warnings, since a key on a known record changes no disposition and a
    new version that writes only known shapes is fine.
    """

    new_types: tuple[NewName, ...] = ()
    new_subtypes: tuple[NewName, ...] = ()
    new_keys: tuple[NewKey, ...] = ()
    new_cli_versions: tuple[NewVersion, ...] = ()

    @property
    def has_new_shapes(self) -> bool:
        """Whether a record type, subtype or content block type is new."""
        return bool(self.new_types or self.new_subtypes)

    def to_json(self) -> dict[str, list[dict[str, Any]]]:
        """The four lists, each sorted, as JSON-serializable entries."""
        return {
            "new_types": [entry.to_json() for entry in self.new_types],
            "new_subtypes": [entry.to_json() for entry in self.new_subtypes],
            "new_keys": [entry.to_json() for entry in self.new_keys],
            "new_cli_versions": [entry.to_json() for entry in self.new_cli_versions],
        }


def _version_order(version: str) -> tuple[tuple[int, int, int], str]:
    return version_key(version) or (0, 0, 0), version


def diff_inventory(inventory: Inventory, shapes: HarnessShapes) -> ConformanceDiff:
    """Compare what was seen with the allowlist half for the same agent."""
    new_types: list[NewName] = []
    new_subtypes: list[NewName] = []
    for section in sorted(inventory.names):
        target = new_types if section in TYPE_SECTIONS else new_subtypes
        for name, sighting in sorted(inventory.names[section].items()):
            if shapes.disposition(section, name) is None:
                target.append(NewName(section, name, sighting.count, sighting.example))

    new_keys: list[NewKey] = []
    for section in sorted(inventory.keys):
        known_scopes = shapes.keys.get(section, {})
        for scope, examples in sorted(inventory.keys[section].items()):
            known = known_scopes.get(scope)
            if known is None:
                continue
            new_keys.extend(
                NewKey(section, scope or None, key, example)
                for key, example in sorted(examples.items())
                if key not in known
            )

    new_versions = tuple(
        NewVersion(version, tuple(inventory.version_sources[version]))
        for version in sorted(inventory.version_sources, key=_version_order)
        if is_newer_version(version, shapes.verified_through)
    )
    return ConformanceDiff(
        new_types=tuple(new_types),
        new_subtypes=tuple(new_subtypes),
        new_keys=tuple(new_keys),
        new_cli_versions=new_versions,
    )


__all__ = [
    "AGENT_META_SCOPE",
    "BLOCK_KEYS_SECTION",
    "CODEX_LINE_SCOPE",
    "FLAT_SCOPE",
    "HARNESS_KEYS",
    "KNOWN_SHAPES_FILENAME",
    "KNOWN_SHAPES_PATH",
    "KNOWN_SHAPES_SCHEMA",
    "LIST_MARK",
    "MISSING_KIND",
    "MISSING_TYPE",
    "NESTED_SECTION",
    "NOT_AN_OBJECT",
    "NOT_A_BLOCK",
    "NOT_BLOCKS",
    "ORIGIN_KINDS_SECTION",
    "PATH_SEPARATOR",
    "SIDECAR_SECTION",
    "SIDE_FILES_SECTION",
    "TYPE_SECTIONS",
    "ConformanceDiff",
    "Disposition",
    "HarnessShapes",
    "Inventory",
    "KnownShapes",
    "KnownShapesError",
    "NewKey",
    "NewName",
    "NewVersion",
    "diff_inventory",
    "is_newer_version",
    "load_known_shapes",
    "parse_known_shapes",
    "version_key",
]

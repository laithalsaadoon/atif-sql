# SPDX-License-Identifier: Apache-2.0

"""The shapes leg: what the sessions hold that the allowlist doesn't list.

For each session set it reads every record's type, the kind inside it, its
content block types, its keys and the CLI version stamped on it, and compares
them with the allowlist half for that agent. It reports six rows per set,
and a seventh for a Claude Code set:

* ``read-sessions``: every file of the set was read, line by line. A file
  that could not be opened makes this ``not-run``, since a scan that skipped
  a file has not looked at everything. So does a line that was written in
  full and is not a JSON object, and a subagent sidecar that is not one: the
  names on it were never compared. A last line cut short is a session still
  being written, which only a developer's own directory holds; in the
  fixtures or a recording it is ``not-run`` too.
* ``record-types``: record types.
* ``subtypes``: the kinds inside a record type (a Claude Code ``system``
  subtype or attachment type; a Codex response item, event or item type).
* ``content-blocks``: content block types inside a message, and inside a
  tool result.
* ``keys``: keys on a record type, in a usage block or a Codex payload, in
  an object below those that the conversion reads (``nested_keys``: a
  message, a token count), on a content block, or in a subagent's sidecar,
  that its key list doesn't hold. A scope with no key list isn't compared.
  A value that is not the kind the conversion reads (an object where a list
  of blocks was, text where an object was) is reported here and under
  ``content-blocks`` with the conversion module as the place to fix.
* ``side-files`` (Claude Code): the form of every file under a session's
  side directory (``scan.side_file_form``: the first directory, ``*``, the
  suffix) is listed under ``side_files``. A form nobody listed is a file no
  reader here was taught: discovery does not watch it, the converter does not
  read it, and no record-level row can see it.
* ``cli-version``: no session was written by a CLI newer than the allowlist's
  ``verified_through``.

Every drift row names the allowlist section to edit and, where a converter
symbol decides what happens to the name, that symbol. A new name is drift
even when the converter would drop it harmlessly: the allowlist is the record
that someone looked.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from atif_conformance.allowlist import (
    HARNESS_KEYS,
    MISSING_KIND,
    MISSING_TYPE,
    NOT_A_BLOCK,
    NOT_AN_OBJECT,
    NOT_BLOCKS,
    ORIGIN_KINDS_SECTION,
    SIDE_FILES_SECTION,
    diff_inventory,
)
from atif_conformance.model import (
    AGENT_POINTS,
    REAL_SESSIONS_SOURCE,
    FixHere,
    Leg,
    Point,
    Result,
    Status,
)
from atif_conformance.pins import PINS_FILE
from atif_converter.domain.agents import AgentSource

if TYPE_CHECKING:
    from collections.abc import Sequence

    from atif_conformance.allowlist import NewKey, NewName, NewVersion
    from atif_conformance.model import LegContext, SessionSet
    from atif_conformance.scan import ScanStats

NAME: Final = "shapes"

#: The allowlist, relative to the repository root.
ALLOWLIST_FILE: Final = "conformance/known_shapes.json"

_DOMAIN: Final = "packages/atif-converter/src/atif_converter/domain"

#: Allowlist sections reported by the ``content-blocks`` row. Record types
#: have a row of their own, and every other name section is a subtype.
_RECORD_SECTION: Final = "record_types"
_BLOCK_SECTIONS: Final = frozenset({"content_block_types", "tool_result_block_types"})

_ADD_MEMBER: Final = (
    "add a member, so the loss report counts the type under its own name instead of `other`, "
    "and bump CONVERTER_SCHEMA_VERSION"
)

_SYSTEM_SUBTYPE_CHANGE: Final = (
    "add the subtype only if it should become a session_events row (disposition captured); "
    "one that should be a step of its own (disposition converted) is written by "
    f"{_DOMAIN}/v2/claude_code.py and counted by `_STEP_SUBTYPES` in "
    "packages/atif-converter/src/atif_converter/application/emit_claude_code.py"
)

#: Where the converter decides what happens to a name of each allowlist
#: section: the file, the symbol, and what adding the name there does. A
#: section missing here has no single symbol; its row names the allowlist
#: alone.
_CODE_SITES: Final[dict[tuple[AgentSource, str], tuple[str, str, str]]] = {
    (AgentSource.CLAUDE_CODE, "record_types"): (
        f"{_DOMAIN}/fidelity.py",
        "RecordType",
        _ADD_MEMBER,
    ),
    (AgentSource.CODEX, "record_types"): (
        f"{_DOMAIN}/codex_fidelity.py",
        "CodexRecordType",
        _ADD_MEMBER,
    ),
    (AgentSource.CLAUDE_CODE, "system_subtypes"): (
        f"{_DOMAIN}/session_events.py",
        "CLAUDE_SYSTEM_SUBTYPES",
        _SYSTEM_SUBTYPE_CHANGE,
    ),
    (AgentSource.CLAUDE_CODE, "attachment_types"): (
        f"{_DOMAIN}/session_events.py",
        "CLAUDE_ATTACHMENT_TYPES",
        "add the type only if it should become a session_events row (disposition captured)",
    ),
    (AgentSource.CLAUDE_CODE, ORIGIN_KINDS_SECTION): (
        "packages/atif-duck/src/atif_duck/domain/authorship.py",
        "ORIGIN_AUTHOR_RULES",
        "name the author a user step of that origin gets, here and in the atif_analytics twin",
    ),
    (AgentSource.CODEX, "response_item_types"): (
        f"{_DOMAIN}/codex_fidelity.py",
        "CODEX_CONVERTIBLE_ITEM_TYPES",
        "add the type only if the conversion turns it into a step (disposition converted)",
    ),
    (AgentSource.CODEX, "event_msg_types"): (
        f"{_DOMAIN}/session_events.py",
        "CODEX_EVENT_MSG_TYPES",
        "add the type only if it should become a session_events row (disposition captured)",
    ),
    (AgentSource.CODEX, "item_types"): (
        f"{_DOMAIN}/codex_nested_calls.py",
        "NESTED_CALL_ITEM_TYPES",
        "add the type only if it should become a tool call (disposition converted)",
    ),
}

#: The readers a new Claude Code side-file form goes through, in the order a
#: session meets them.
_SIDE_FILE_READERS: Final = (
    FixHere(
        "packages/atif-converter/src/atif_converter/infrastructure/raw_records.py",
        "discover_session_files, discover_sidecar_files, discover_model_call_files",
        "read the form, or name what is lost by not reading it as a FidelityGap",
    ),
    FixHere(
        "packages/atif-corpus/src/atif_corpus/infrastructure/scanner.py",
        "WATCHED_SIDE_FILE_GLOBS",
        "watch the form when the converter's output depends on it",
    ),
)

#: Where the kind of a user record's ``origin`` is read. The Claude Code emitter
#: writes the ``origin`` object to the step as the record has it, and the lake
#: reads the kind out of it to name the step's author.
_ORIGIN_READER: Final = (
    "packages/atif-duck/src/atif_duck/domain/authorship.py",
    "ORIGIN_AUTHOR_RULES",
)

#: The module that turns each agent's records into the events of the ATIF v2 document the
#: corpus stores: where a value of another kind than the conversion reads has to be handled.
_CONVERSION_MODULES: Final[dict[AgentSource, str]] = {
    AgentSource.CLAUDE_CODE: f"{_DOMAIN}/v2/claude_code.py",
    AgentSource.CODEX: f"{_DOMAIN}/v2/codex.py",
}

#: Names and keys the inventory records for a value of the wrong kind, not for a name a
#: session wrote. Nobody adds these to the allowlist.
_KIND_FINDINGS: Final = frozenset({MISSING_TYPE, NOT_A_BLOCK, NOT_AN_OBJECT, NOT_BLOCKS})

_KEYS_CLEAN: Final = (
    "every key is listed for its record or payload type, for the objects below it that the "
    "conversion reads, for its content blocks and for the subagent sidecars"
)

#: How many files a row names before it says how many more there are.
_FILE_LIMIT: Final = 5

#: The pins file's key for each agent.
_PIN_KEYS: Final[dict[AgentSource, str]] = {
    AgentSource.CLAUDE_CODE: "claude-code",
    AgentSource.CODEX: "codex",
}


def _kind_fix(agent: AgentSource, what: str) -> FixHere:
    return FixHere(
        _CONVERSION_MODULES[agent],
        None,
        f"read {what} in the kind the sessions now write it; the allowlist has nothing to add "
        "for it",
    )


def _name_fixes(agent: AgentSource, names: Sequence[NewName]) -> tuple[FixHere, ...]:
    harness = HARNESS_KEYS[agent]
    fixes: list[FixHere] = []
    for section in sorted({entry.section for entry in names}):
        mine = [entry.name for entry in names if entry.section == section]
        kinds = [name for name in mine if section in _BLOCK_SECTIONS and name in _KIND_FINDINGS]
        unnamed = section == ORIGIN_KINDS_SECTION and MISSING_KIND in mine
        listed = ", ".join(
            f"`{name}`" for name in mine if name not in kinds and name != MISSING_KIND
        )
        if listed:
            fixes.append(
                FixHere(
                    ALLOWLIST_FILE,
                    f"{harness}.{section}",
                    f"add {listed} with a disposition: converted, captured or dropped",
                )
            )
            site = _CODE_SITES.get((agent, section))
            if site is not None:
                fixes.append(FixHere(*site))
        if kinds:
            fixes.append(_kind_fix(agent, "a message's content and its blocks"))
        if unnamed:
            fixes.append(
                FixHere(
                    *_ORIGIN_READER,
                    "read the kind where the user record's `origin` now states it; the "
                    "allowlist has nothing to add for it",
                )
            )
    return tuple(fixes)


def _key_fixes(agent: AgentSource, keys: Sequence[NewKey]) -> tuple[FixHere, ...]:
    harness = HARNESS_KEYS[agent]
    scopes = sorted({(entry.section, entry.scope or "") for entry in keys})
    fixes: list[FixHere] = []
    for section, scope in scopes:
        mine = [
            entry.name
            for entry in keys
            if entry.section == section and (entry.scope or "") == scope
        ]
        listed = ", ".join(f"`{name}`" for name in mine if name not in _KIND_FINDINGS)
        where = f"{harness}.{section}.{scope}" if scope else f"{harness}.{section}"
        if listed:
            fixes.append(
                FixHere(
                    ALLOWLIST_FILE,
                    where,
                    f"add {listed}, after deciding whether the conversion should read it "
                    "(a key that replaces one it reads is a rename the conversion has to follow)",
                )
            )
        if NOT_AN_OBJECT in mine:
            fixes.append(_kind_fix(agent, f"`{scope}`"))
    return tuple(fixes)


def _name_evidence(context: LegContext, names: Sequence[NewName]) -> tuple[str, ...]:
    return tuple(
        f"{entry.section}: `{entry.name}` in {entry.count} record(s), "
        f"first in {context.shown(entry.example)}"
        for entry in names
    )


def _key_evidence(context: LegContext, keys: Sequence[NewKey]) -> tuple[str, ...]:
    return tuple(
        (
            f"{entry.section}: `{entry.scope}` is not an object, "
            if entry.name == NOT_AN_OBJECT
            else f"{entry.section}: `{entry.name}` on {entry.scope or 'the usage block'}, "
        )
        + f"first in {context.shown(entry.example)}"
        for entry in keys
    )


def _read_row(
    context: LegContext, session_set: SessionSet, version: str | None, records: int
) -> Result:
    """Whether every file of the set was read to its last line."""
    _inventory, stats = context.inventory(session_set)
    read = (
        f"{stats.files} file(s), {stats.sidecars} subagent sidecar(s) and {records} record(s) "
        f"read; {stats.vanished_files} file(s) were deleted before they were read"
    )
    reasons = _unread(stats, partial_allowed=session_set.source == REAL_SESSIONS_SOURCE)
    if not reasons:
        notes = [read]
        if stats.partial_last_lines:
            notes.append(
                f"{stats.partial_last_lines} file(s) end in a line cut short, which is a "
                "session still being written; that line was not read"
            )
        return Result(
            AGENT_POINTS[session_set.agent],
            version,
            "read-sessions",
            Status.PASS,
            tuple(notes),
            source=session_set.source,
        )
    shown = [context.shown(path) for path in stats.unparsed_files[:_FILE_LIMIT]]
    if len(stats.unparsed_files) > _FILE_LIMIT:
        shown.append(f"and {len(stats.unparsed_files) - _FILE_LIMIT} more")
    where = (f"in {', '.join(shown)}",) if shown else ()
    return Result(
        AGENT_POINTS[session_set.agent],
        version,
        "read-sessions",
        Status.NOT_RUN,
        (*reasons, *where, read),
        source=session_set.source,
    )


def _unread(stats: ScanStats, *, partial_allowed: bool) -> list[str]:
    """Why a scan did not read everything, one line per kind; empty when it did."""
    reasons: list[str] = []
    if stats.unreadable_files:
        reasons.append(f"{stats.unreadable_files} file(s) could not be opened or read")
    if stats.unparsed_whole_lines:
        reasons.append(
            f"{stats.unparsed_whole_lines} line(s) written in full are not a JSON object, so "
            "the names on them were compared with nothing"
        )
    if stats.partial_last_lines and not partial_allowed:
        reasons.append(
            f"{stats.partial_last_lines} file(s) end in a line cut short, and these files are "
            "not being written to: the names on those lines were compared with nothing"
        )
    if stats.unparsed_sidecars:
        reasons.append(
            f"{stats.unparsed_sidecars} subagent sidecar(s) (`agent-*.meta.json`) are not a "
            "JSON object"
        )
    return reasons


def _version_row(
    context: LegContext,
    session_set: SessionSet,
    version: str | None,
    verified_through: str,
    newer: Sequence[NewVersion],
) -> Result:
    point = AGENT_POINTS[session_set.agent]
    if not newer:
        return Result(
            point,
            version,
            "cli-version",
            Status.PASS,
            (f"no session is newer than the allowlist's verified_through {verified_through}",),
            source=session_set.source,
        )
    agent = session_set.agent
    newest = newer[-1].version
    return Result(
        point,
        version,
        "cli-version",
        Status.DRIFT,
        tuple(
            f"{entry.version} wrote {len(entry.sources)} file(s), "
            f"first {context.shown(entry.sources[0])}; "
            f"the allowlist was verified through {verified_through}"
            for entry in newer
        ),
        (
            FixHere(
                ALLOWLIST_FILE,
                f"{HARNESS_KEYS[agent]}.verified_through",
                f"set to {newest} once every other row for these sessions passes",
            ),
            FixHere(
                PINS_FILE,
                f"upstreams.{_PIN_KEYS[agent]}.version",
                f"set to {newest}, with verified_on (and tag for Codex), in the same change",
            ),
        ),
        source=session_set.source,
    )


def _side_files_row(
    context: LegContext,
    session_set: SessionSet,
    version: str | None,
    unknown: Sequence[NewName],
) -> Result:
    """Whether every file under the sessions' side directories has a listed form.

    A pass names the forms these sessions hold, so a report over a recording
    shows which entries of the section a release wrote a file for.
    """
    point = AGENT_POINTS[session_set.agent]
    inventory, stats = context.inventory(session_set)
    if not unknown:
        held = ", ".join(
            f"`{form}`" for form in sorted(inventory.names.get(SIDE_FILES_SECTION, {}))
        )
        return Result(
            point,
            version,
            "side-files",
            Status.PASS,
            (
                f"the form of each of the {stats.side_files} side file(s) is listed"
                + (f": {held}" if held else ""),
            ),
            source=session_set.source,
        )
    listed = ", ".join(f"`{entry.name}`" for entry in unknown)
    return Result(
        point,
        version,
        "side-files",
        Status.DRIFT,
        tuple(
            f"{SIDE_FILES_SECTION}: `{entry.name}` is the form of {entry.count} file(s), "
            f"first {context.shown(entry.example)}"
            for entry in unknown
        ),
        (
            FixHere(
                ALLOWLIST_FILE,
                f"{HARNESS_KEYS[session_set.agent]}.{SIDE_FILES_SECTION}",
                f"add {listed} as converted (the converter reads it) or dropped (it is left "
                "to the source archive), after reading what a file of that form holds",
            ),
            *_SIDE_FILE_READERS,
        ),
        session_set.source,
    )


def _rows(context: LegContext, session_set: SessionSet) -> list[Result]:
    agent = session_set.agent
    point = AGENT_POINTS[agent]
    source = session_set.source
    inventory, _stats = context.inventory(session_set)
    version = context.version(session_set)
    shapes = context.known_shapes.for_agent(agent)
    diff = diff_inventory(inventory, shapes)

    read_row = _read_row(context, session_set, version, inventory.records)

    all_names = (*diff.new_types, *diff.new_subtypes)
    groups: tuple[tuple[str, list[NewName], str], ...] = (
        (
            "record-types",
            [entry for entry in all_names if entry.section == _RECORD_SECTION],
            "every record type is listed",
        ),
        (
            "subtypes",
            [
                entry
                for entry in all_names
                if entry.section not in {_RECORD_SECTION, SIDE_FILES_SECTION, *_BLOCK_SECTIONS}
            ],
            "every subtype, payload type, item type and origin kind is listed",
        ),
        (
            "content-blocks",
            [entry for entry in all_names if entry.section in _BLOCK_SECTIONS],
            "every content block type is listed",
        ),
    )
    rows = [read_row]
    for check, names, clean in groups:
        if names:
            rows.append(
                Result(
                    point,
                    version,
                    check,
                    Status.DRIFT,
                    _name_evidence(context, names),
                    _name_fixes(agent, names),
                    source,
                )
            )
        else:
            rows.append(Result(point, version, check, Status.PASS, (clean,), source=source))
    if diff.new_keys:
        rows.append(
            Result(
                point,
                version,
                "keys",
                Status.DRIFT,
                _key_evidence(context, diff.new_keys),
                _key_fixes(agent, diff.new_keys),
                source,
            )
        )
    else:
        rows.append(
            Result(
                point,
                version,
                "keys",
                Status.PASS,
                (_KEYS_CLEAN,),
                source=source,
            )
        )
    if agent is AgentSource.CLAUDE_CODE:
        rows.append(
            _side_files_row(
                context,
                session_set,
                version,
                [entry for entry in all_names if entry.section == SIDE_FILES_SECTION],
            )
        )
    rows.append(
        _version_row(context, session_set, version, shapes.verified_through, diff.new_cli_versions)
    )
    return rows


def _run(context: LegContext) -> list[Result]:
    rows: list[Result] = []
    for session_set in context.session_sets:
        rows.extend(_rows(context, session_set))
    return rows


LEG: Final = Leg(
    name=NAME,
    summary=(
        "record types, subtypes, content blocks, keys, side files and CLI versions against "
        "the allowlist"
    ),
    points=(Point.CLAUDE_CODE, Point.CODEX),
    run=_run,
    offline=True,
)

__all__ = ["ALLOWLIST_FILE", "LEG", "NAME"]

# SPDX-License-Identifier: Apache-2.0

"""The shapes leg: what the sessions hold that the allowlist doesn't list.

For each session set it reads every record's type, the kind inside it, its
content block types, its keys and the CLI version stamped on it, and compares
them with the allowlist half for that agent. It reports six rows per set:

* ``read-sessions``: every file of the set was read. A file that could not
  be opened makes this ``not-run``, since a scan that skipped a file has not
  looked at everything.
* ``record-types``: record types.
* ``subtypes``: the kinds inside a record type (a Claude Code ``system``
  subtype or attachment type; a Codex response item, event or item type).
* ``content-blocks``: content block types inside a message, and inside a
  tool result.
* ``keys``: keys on a record type, or in a usage block or a Codex payload,
  that its key list doesn't hold. A scope with no key list isn't compared.
* ``cli-version``: no session was written by a CLI newer than the allowlist's
  ``verified_through``.

Every drift row names the allowlist section to edit and, where a converter
symbol decides what happens to the name, that symbol. A new name is drift
even when the converter would drop it harmlessly: the allowlist is the record
that someone looked.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from atif_conformance.allowlist import HARNESS_KEYS, diff_inventory
from atif_conformance.model import AGENT_POINTS, FixHere, Leg, Point, Result, Status
from atif_conformance.pins import PINS_FILE
from atif_converter.domain.agents import AgentSource

if TYPE_CHECKING:
    from collections.abc import Sequence

    from atif_conformance.allowlist import NewKey, NewName, NewVersion
    from atif_conformance.model import LegContext, SessionSet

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
        "add the subtype only if it should become a session_events row (disposition captured)",
    ),
    (AgentSource.CLAUDE_CODE, "attachment_types"): (
        f"{_DOMAIN}/session_events.py",
        "CLAUDE_ATTACHMENT_TYPES",
        "add the type only if it should become a session_events row (disposition captured)",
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

#: The pins file's key for each agent.
_PIN_KEYS: Final[dict[AgentSource, str]] = {
    AgentSource.CLAUDE_CODE: "claude-code",
    AgentSource.CODEX: "codex",
}


def _name_fixes(agent: AgentSource, names: Sequence[NewName]) -> tuple[FixHere, ...]:
    harness = HARNESS_KEYS[agent]
    fixes: list[FixHere] = []
    for section in sorted({entry.section for entry in names}):
        listed = ", ".join(f"`{entry.name}`" for entry in names if entry.section == section)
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
    return tuple(fixes)


def _key_fixes(agent: AgentSource, keys: Sequence[NewKey]) -> tuple[FixHere, ...]:
    harness = HARNESS_KEYS[agent]
    scopes = sorted({(entry.section, entry.scope or "") for entry in keys})
    fixes: list[FixHere] = []
    for section, scope in scopes:
        listed = ", ".join(
            f"`{entry.name}`"
            for entry in keys
            if entry.section == section and (entry.scope or "") == scope
        )
        where = f"{harness}.{section}.{scope}" if scope else f"{harness}.{section}"
        fixes.append(
            FixHere(
                ALLOWLIST_FILE,
                where,
                f"add {listed}, after deciding whether the conversion should read it",
            )
        )
    return tuple(fixes)


def _name_evidence(context: LegContext, names: Sequence[NewName]) -> tuple[str, ...]:
    return tuple(
        f"{entry.section}: `{entry.name}` in {entry.count} record(s), "
        f"first in {context.shown(entry.example)}"
        for entry in names
    )


def _key_evidence(context: LegContext, keys: Sequence[NewKey]) -> tuple[str, ...]:
    return tuple(
        f"{entry.section}: `{entry.name}` on {entry.scope or 'the usage block'}, "
        f"first in {context.shown(entry.example)}"
        for entry in keys
    )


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


def _rows(context: LegContext, session_set: SessionSet) -> list[Result]:
    agent = session_set.agent
    point = AGENT_POINTS[agent]
    source = session_set.source
    inventory, stats = context.inventory(session_set)
    version = context.version(session_set)
    shapes = context.known_shapes.for_agent(agent)
    diff = diff_inventory(inventory, shapes)

    read = (
        f"{stats.files} file(s) and {inventory.records} record(s) read; "
        f"{stats.unparsed_lines} line(s) were not a JSON object; "
        f"{stats.vanished_files} file(s) were deleted before they were read"
    )
    if stats.unreadable_files:
        read_row = Result(
            point,
            version,
            "read-sessions",
            Status.NOT_RUN,
            (f"{stats.unreadable_files} file(s) could not be opened or read", read),
            source=source,
        )
    else:
        read_row = Result(point, version, "read-sessions", Status.PASS, (read,), source=source)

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
                if entry.section != _RECORD_SECTION and entry.section not in _BLOCK_SECTIONS
            ],
            "every subtype, payload type and item type is listed",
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
                ("every key is listed for its record or payload type",),
                source=source,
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
    summary="record types, subtypes, content blocks, keys and CLI versions against the allowlist",
    points=(Point.CLAUDE_CODE, Point.CODEX),
    run=_run,
    offline=True,
)

__all__ = ["ALLOWLIST_FILE", "LEG", "NAME"]

# SPDX-License-Identifier: Apache-2.0

"""One stored ATIF v2 document per session: splitting what arrives and upserting it.

``atif-sql ingest`` takes documents from any producer, and the corpus keeps
one ATIF v2 trajectories document per session
(``sessions/<id>/trajectory.atif.jsonl``), because a session is the unit the
lake loads, replaces and verifies. The two do not line up on their own:

* one file can hold trajectories of several sessions (a v1 trajectory whose
  embedded subagents carry their own ``session_id``);
* one session can arrive in several files (a harness that writes a subagent's
  trajectory to a file of its own, each file repeating the session record).

So a document's records are split by session (:func:`split_sessions`) and each
part is upserted into the session's stored document
(:func:`merge_session_document`). The upsert is the reader rule of
:mod:`atif_duck.domain.spine_rows`, applied on disk: the session record is
replaced, a trajectory is replaced with all of its steps when the incoming
document carries the same ``trajectory_id``, and an extension record is kept
once. Ingesting a file again therefore changes nothing, and ingesting a newer
copy of it replaces what it holds and nothing else.

Which session a record belongs to (:func:`session_keys`): the ``session_id``
on its envelope; for a trajectory with none, the ``session_id`` of the
nearest ancestor in the same document that has one; failing that, the
``trajectory_id`` of its root. ATIF lets a standalone run leave ``session_id``
out, and the lake still needs one key per session.

A stored document's first line is the incoming ``meta`` record without its
``manifest``: the manifest is a preview of the file's own records, which the
upsert would leave stale.

Pure functions over JSON records: no SDK import, no I/O.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any, Final

from atif_duck.domain.session_id import session_id_rejection

_META: Final = "meta"
_SESSION: Final = "session"
_TRAJECTORY: Final = "trajectory"
_STEP: Final = "step"
_EXTENSION: Final = "extension"

#: The prefix of a session directory named by a digest, for a session key
#: that cannot be a directory name (:mod:`atif_duck.domain.session_id`).
DIGEST_PREFIX: Final = "x-"
_DIGEST_CHARS: Final = 40
#: The longest session key that is its own directory name. The session id
#: boundary allows 255 characters, which is a whole file name on most file
#: systems, and a writer needs room beside the name: the corpus stages a
#: session as ``<name>.tmp-<pid>`` before it swaps it into place.
KEY_NAME_MAX_CHARS: Final = 200


class SessionDocumentError(ValueError):
    """Records that are not one trajectories document."""


def directory_name(session_key: str) -> str:
    """The ``sessions/<name>/`` a session key is stored under.

    The key itself when it passes the session id boundary and is at most
    :data:`KEY_NAME_MAX_CHARS` long, which every id Claude Code and Codex
    write is. Otherwise ``x-`` and the first 40 hex digits of the key's
    sha256: a key from another producer may hold a ``#`` or a path separator,
    or be as long as a file name may be, and no outside text becomes a path
    unchecked.
    """
    if len(session_key) <= KEY_NAME_MAX_CHARS and session_id_rejection(session_key) is None:
        return session_key
    digest = hashlib.sha256(session_key.encode("utf-8", "surrogatepass")).hexdigest()
    return f"{DIGEST_PREFIX}{digest[:_DIGEST_CHARS]}"


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _meta_record(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The document's ``meta`` record without its ``manifest``."""
    first = records[0] if records else None
    if first is None or first.get("type") != _META or not isinstance(first.get(_META), Mapping):
        msg = "a trajectories document starts with a meta record"
        raise SessionDocumentError(msg)
    meta: Mapping[str, Any] = first[_META]
    envelope = {key: value for key, value in first.items() if key != _META}
    return {**envelope, _META: {key: value for key, value in meta.items() if key != "manifest"}}


def session_keys(records: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """``{trajectory_id: session key}`` for every trajectory record in ``records``."""
    trajectories: dict[str, Mapping[str, Any]] = {}
    for record in records:
        trajectory_id = _text(record.get("trajectory_id"))
        if record.get("type") == _TRAJECTORY and trajectory_id is not None:
            trajectories[trajectory_id] = record
    keys: dict[str, str] = {}
    for trajectory_id in trajectories:
        seen: set[str] = set()
        current: str | None = trajectory_id
        key = trajectory_id
        while current is not None and current not in seen:
            seen.add(current)
            record = trajectories[current]
            stated = _text(record.get("session_id"))
            if stated is not None:
                key = stated
                break
            key = current
            payload = record.get(_TRAJECTORY)
            parent = (
                _text(payload.get("parent_trajectory_id")) if isinstance(payload, Mapping) else None
            )
            current = parent if parent in trajectories else None
        keys[trajectory_id] = key
    return keys


def split_sessions(records: Sequence[Mapping[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """One document's records as ``{session key: that session's document}``, in first-seen order.

    Each value is a whole document: the ``meta`` record, the session record
    when the document has one for the key, each trajectory record followed by
    its steps in ``step_id`` order, then the extension records. An extension
    record that names neither a session nor a trajectory belongs to the
    document, and goes to its first session.

    Raises
    ------
    SessionDocumentError
        ``records`` does not start with a ``meta`` record.
    """
    meta = _meta_record(records)
    keys = session_keys(records)
    parts: dict[str, dict[str, Any]] = {}

    def part(key: str) -> dict[str, Any]:
        return parts.setdefault(
            key, {"session": None, "trajectories": {}, "steps": {}, "extensions": []}
        )

    unplaced: list[dict[str, Any]] = []
    for record in records[1:]:
        kind = record.get("type")
        session_id = _text(record.get("session_id"))
        trajectory_id = _text(record.get("trajectory_id"))
        if kind == _SESSION and session_id is not None:
            part(session_id)["session"] = dict(record)
        elif kind == _TRAJECTORY and trajectory_id is not None:
            part(keys[trajectory_id])["trajectories"][trajectory_id] = dict(record)
        elif kind == _STEP and trajectory_id is not None:
            key = keys.get(trajectory_id) or session_id or trajectory_id
            part(key)["steps"].setdefault(trajectory_id, []).append(dict(record))
        elif kind == _EXTENSION:
            key = session_id or (keys.get(trajectory_id) if trajectory_id is not None else None)
            if key is None:
                unplaced.append(dict(record))
            else:
                part(key)["extensions"].append(dict(record))
    if unplaced and parts:
        next(iter(parts.values()))["extensions"].extend(unplaced)
    return {key: _assemble(meta, value) for key, value in parts.items()}


def _step_id(record: Mapping[str, Any]) -> int:
    step = record.get(_STEP)
    step_id = step.get("step_id") if isinstance(step, Mapping) else None
    return step_id if isinstance(step_id, int) and not isinstance(step_id, bool) else 0


def _assemble(meta: Mapping[str, Any], part: Mapping[str, Any]) -> list[dict[str, Any]]:
    document: list[dict[str, Any]] = [dict(meta)]
    if part["session"] is not None:
        document.append(part["session"])
    steps: Mapping[str, list[dict[str, Any]]] = part["steps"]
    for trajectory_id, record in part["trajectories"].items():
        document.append(record)
        document.extend(sorted(steps.get(trajectory_id, []), key=_step_id))
    for trajectory_id, orphaned in steps.items():
        if trajectory_id not in part["trajectories"]:
            document.extend(sorted(orphaned, key=_step_id))
    document.extend(part["extensions"])
    return document


def _disassemble(document: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    part: dict[str, Any] = {"session": None, "trajectories": {}, "steps": {}, "extensions": []}
    for record in document[1:]:
        kind = record.get("type")
        trajectory_id = _text(record.get("trajectory_id"))
        if kind == _SESSION:
            part["session"] = dict(record)
        elif kind == _TRAJECTORY and trajectory_id is not None:
            part["trajectories"][trajectory_id] = dict(record)
        elif kind == _STEP and trajectory_id is not None:
            part["steps"].setdefault(trajectory_id, []).append(dict(record))
        elif kind == _EXTENSION:
            part["extensions"].append(dict(record))
    return part


def merge_session_document(
    stored: Sequence[Mapping[str, Any]] | None, incoming: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """Upsert one session's ``incoming`` document into its ``stored`` one; return the result.

    Both are documents as :func:`split_sessions` builds them. With nothing
    stored the result is ``incoming``. Otherwise the result keeps the stored
    document's order, takes the incoming ``meta`` and session record, replaces
    a trajectory and all of its steps where ``incoming`` carries the same
    ``trajectory_id``, appends a trajectory it did not hold, and adds each
    incoming extension record it does not already hold.
    """
    if not stored:
        return [dict(record) for record in incoming]
    merged = _disassemble(stored)
    update = _disassemble(incoming)
    if update["session"] is not None:
        merged["session"] = update["session"]
    for trajectory_id, record in update["trajectories"].items():
        merged["trajectories"][trajectory_id] = record
        merged["steps"][trajectory_id] = update["steps"].get(trajectory_id, [])
    for trajectory_id, steps in update["steps"].items():
        if trajectory_id not in update["trajectories"]:
            merged["steps"][trajectory_id] = steps
    held = {_canonical_line(record) for record in merged["extensions"]}
    for record in update["extensions"]:
        line = _canonical_line(record)
        if line not in held:
            held.add(line)
            merged["extensions"].append(record)
    return _assemble(incoming[0], merged)


def _canonical_line(record: Mapping[str, Any]) -> str:
    return json.dumps(record, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def document_text(document: Sequence[Mapping[str, Any]]) -> str:
    """``document`` as NDJSON: one compact JSON record per line, each ending in a newline."""
    return "".join(
        json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n" for record in document
    )


def parse_document_text(text: str) -> list[dict[str, Any]]:
    """The records of a stored document: every non-empty line of ``text``, parsed.

    A line ends at a line feed and nowhere else. :func:`document_text`
    writes text as it is, so a record's own text may hold a character that
    ``str.splitlines`` also breaks on (U+2028, U+2029, U+0085), and that
    character is part of the record.
    """
    return [json.loads(line) for line in text.split("\n") if line.strip()]


__all__ = [
    "DIGEST_PREFIX",
    "KEY_NAME_MAX_CHARS",
    "SessionDocumentError",
    "directory_name",
    "document_text",
    "merge_session_document",
    "parse_document_text",
    "session_keys",
    "split_sessions",
]

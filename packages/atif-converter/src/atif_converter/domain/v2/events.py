# SPDX-License-Identifier: Apache-2.0

"""Builders for the records of an ATIF v2 events document.

An events document is NDJSON: a ``meta`` record, then ``event`` records (and
top-level ``extension`` records). Each event carries exactly one payload: a
``session`` patch, a ``trajectory`` patch, a ``step`` or an ``action``. There
is no "open" or "close" event. The SDK's consolidator reads the stream in the
order it is written and decides where a step begins:

* a ``user`` or ``system`` step event always begins a step;
* an ``agent`` step event with the ``response_id`` of an earlier step is added
  to that step, which is how the several records of one model response become
  one step;
* an ``action`` event whose ``action_id`` was already declared is an update of
  that action (its output is appended, ``errored`` stays set once set), which
  is how a tool result reaches the call it answers;
* an event with ``branch.after_event_id`` continues from that earlier event
  instead of from the last one, and what the stream had written after that
  point becomes a sibling trajectory (a ``retry`` or a ``rewind``).

So the emitters write events in causal order and never sort by timestamp.
Everything here is a plain ``dict`` ready for ``json.dumps``; no SDK import.

A later event for the same step, action or trajectory replaces the scalar
members it states and the whole of any ``extensions`` namespace it states: the
consolidator does not merge inside a namespace. An emitter that adds a member
under the namespace in a later event states the earlier members again.

An ``event_id`` is unique within its ``trajectory_id``. Where one raw record
yields several events, the first keeps the record's own id and the rest get
:func:`sub_event_id`, so the record's id still names the step.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any, Final

from atif_converter.domain.v2 import SCHEMA_VERSION

#: ``document_type`` of the ``meta`` record of an events document.
DOCUMENT_TYPE_EVENTS: Final = "events"

#: Step sources.
SOURCE_USER: Final = "user"
SOURCE_AGENT: Final = "agent"
SOURCE_SYSTEM: Final = "system"

#: ``parent_reason`` values an emitter states itself. ``retry`` and ``rewind``
#: are named by the consolidator from a branch.
REASON_SUBAGENT: Final = "subagent"
REASON_FORK: Final = "fork"
REASON_CONTINUATION: Final = "continuation"


def utc_timestamp(value: object) -> str | None:
    """``value`` as an RFC 3339 timestamp with an offset, or ``None`` when it is not a time.

    A string that is one already (a date, ``T``, a time to the second, an
    offset ``Z`` or ``+hh:mm``) comes back as written, so the raw record's
    own precision is kept. A string with no offset is read as UTC, which is
    what both agents mean by one. Any other time ``datetime`` reads (a space
    for the ``T``, a time with no colons, an offset with seconds) is stated
    again in UTC. A number is seconds since the epoch. ATIF v2 refuses every
    other form, and the SDK then consolidates nothing of the session.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return _from_epoch(value)
    if isinstance(value, str) and value.strip():
        return _from_text(value.strip())
    return None


#: The form of an RFC 3339 timestamp, the one the SDK's reader takes: up to nine
#: fractional digits, and an offset of ``Z`` or hours and minutes.
_RFC_3339: Final = re.compile(
    r"\d{4}-\d\d-\d\d[Tt]\d\d:\d\d:\d\d(?:\.\d{1,9})?(?:[Zz]|[+-]\d\d:\d\d)", re.ASCII
)


def _from_epoch(seconds: float) -> str | None:
    try:
        return _stamp(datetime.fromtimestamp(seconds, tz=UTC))
    except (OverflowError, OSError, ValueError):
        return None


def _from_text(text: str) -> str | None:
    parseable = f"{text[:-1]}+00:00" if text.endswith(("Z", "z")) else text
    try:
        moment = datetime.fromisoformat(parseable)
    except ValueError:
        return None
    if moment.tzinfo is None:
        return _stamp(moment.replace(tzinfo=UTC))
    if _RFC_3339.fullmatch(text):
        return text
    try:
        return _stamp(moment.astimezone(UTC))
    except OverflowError:
        return None


def _stamp(moment: datetime) -> str:
    text = moment.isoformat(timespec="milliseconds" if moment.microsecond else "seconds")
    return text.replace("+00:00", "Z")


def sub_event_id(record_id: str, ordinal: int) -> str:
    """The id of the ``ordinal``-th extra event (from 1) one raw record yields."""
    return f"{record_id}#{ordinal}"


def without_none(mapping: Mapping[str, Any]) -> dict[str, Any]:
    """``mapping`` without its ``None`` values and without empty dicts and lists."""
    return {
        key: value
        for key, value in mapping.items()
        if value is not None and not (isinstance(value, dict | list) and not value)
    }


def meta_record(*, extensions: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The first record of an events document."""
    meta: dict[str, Any] = {"schema_version": SCHEMA_VERSION, "document_type": DOCUMENT_TYPE_EVENTS}
    if extensions:
        meta["extensions"] = dict(extensions)
    return {"type": "meta", "meta": meta}


def _event(
    *,
    session_id: str | None,
    trajectory_id: str | None,
    event_id: str,
    timestamp: str,
    payload: Mapping[str, Any],
    response_id: str | None = None,
    branch_after: str | None = None,
    extensions: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    event: dict[str, Any] = {"event_id": event_id, "timestamp": timestamp}
    if response_id:
        event["response_id"] = response_id
    if branch_after:
        event["branch"] = {"after_event_id": branch_after}
    event.update(payload)
    if extensions:
        event["extensions"] = dict(extensions)
    record: dict[str, Any] = {"type": "event"}
    if session_id:
        record["session_id"] = session_id
    if trajectory_id:
        record["trajectory_id"] = trajectory_id
    record["event"] = event
    return record


def session_event(
    *, session_id: str, event_id: str, timestamp: str, patch: Mapping[str, Any]
) -> dict[str, Any]:
    """A patch of the session record (``title``, ``tags``, ``final_metrics``, ``extensions``)."""
    return _event(
        session_id=session_id,
        trajectory_id=None,
        event_id=event_id,
        timestamp=timestamp,
        payload={"session": without_none(patch)},
    )


def trajectory_event(
    *,
    session_id: str | None,
    trajectory_id: str,
    event_id: str,
    timestamp: str,
    patch: Mapping[str, Any],
) -> dict[str, Any]:
    """A patch of one trajectory: its agent, lineage, environments, status, totals.

    The first event of every trajectory is one of these with ``agent.name``:
    the consolidator reports a trajectory that never got one. Lineage goes in
    ``parent_trajectory_id`` with ``parent_reason`` and, to tie the child to
    the call that spawned it, ``parent_action_id`` (or ``parent_event_id``);
    the SDK derives ``parent_step_id`` and ``trajectory_depth`` from those.
    """
    return _event(
        session_id=session_id,
        trajectory_id=trajectory_id,
        event_id=event_id,
        timestamp=timestamp,
        payload={"trajectory": without_none(patch)},
    )


def step_event(
    *,
    session_id: str | None,
    trajectory_id: str,
    event_id: str,
    timestamp: str,
    step: Mapping[str, Any],
    response_id: str | None = None,
    branch_after: str | None = None,
) -> dict[str, Any]:
    """A step, or more of the step the consolidator is building.

    ``step`` needs ``source``. An agent event that carries only ``metrics``
    and/or ``stop_reason`` attaches to the current agent step; a metrics patch
    replaces the step's metrics, it does not add to them.
    """
    return _event(
        session_id=session_id,
        trajectory_id=trajectory_id,
        event_id=event_id,
        timestamp=timestamp,
        payload={"step": without_none(step)},
        response_id=response_id,
        branch_after=branch_after,
    )


def action_event(
    *,
    session_id: str | None,
    trajectory_id: str,
    event_id: str,
    timestamp: str,
    action: Mapping[str, Any],
    response_id: str | None = None,
) -> dict[str, Any]:
    """An action (a tool call), or an update of one already declared.

    ``action`` needs ``action_id``; the declaring event needs ``name`` too. A
    result is a later event with the same ``action_id`` and ``output``,
    ``errored``, ``end_time``.
    """
    return _event(
        session_id=session_id,
        trajectory_id=trajectory_id,
        event_id=event_id,
        timestamp=timestamp,
        payload={"action": without_none(action)},
        response_id=response_id,
    )


def extension_record(
    namespace: str,
    data: Mapping[str, Any],
    *,
    session_id: str | None = None,
    trajectory_id: str | None = None,
) -> dict[str, Any]:
    """A top-level ``extension`` record: data about the document that no typed record holds."""
    record: dict[str, Any] = {"type": "extension"}
    if session_id:
        record["session_id"] = session_id
    if trajectory_id:
        record["trajectory_id"] = trajectory_id
    record["extension"] = {"namespace": namespace, "data": dict(data)}
    return record


def text_part(text: str) -> dict[str, Any]:
    """A text content part."""
    return {"type": "text", "text": text}


def reasoning_part(text: str | None, *, signature: str | None = None) -> dict[str, Any]:
    """A reasoning content part: the model's thinking, with the provider's signature when it has one."""
    return {"type": "reasoning", "reasoning": without_none({"text": text, "signature": signature})}


def action_part(action_id: str) -> dict[str, Any]:
    """The content part that places an action in its step's content, by the action's id."""
    return {"type": "action", "action_id": action_id}


def data_part(data: Mapping[str, Any]) -> dict[str, Any]:
    """A structured content part."""
    return {"type": "data", "data": dict(data)}


def image_part(
    *, sha256: str, media_type: str, size_bytes: int | None = None, uri: str | None = None
) -> dict[str, Any]:
    """An image the blob store holds, named by its content hash (``urn:sha256:<hex>``)."""
    source = without_none(
        {
            "digest": f"urn:sha256:{sha256}",
            "uri": uri,
            "media_type": media_type,
            "size_bytes": size_bytes,
        }
    )
    return {"type": "image", "source": source}


def namespaced(namespace: str, members: Mapping[str, Any]) -> dict[str, Any] | None:
    """``{namespace: members}`` without the empty members, or ``None`` when nothing is left."""
    kept = without_none(members)
    return {namespace: kept} if kept else None


#: U+0085, U+2028 and U+2029 are line ends to ``str.splitlines``, and legal raw inside a JSON
#: string. A reader that splits a document that way would cut a record in two, so each is
#: escaped. (The other characters ``str.splitlines`` splits at are control characters, which
#: JSON never carries raw.)
_LINE_ENDS_IN_STRINGS: Final = {
    "\u0085": "\\u0085",
    "\u2028": "\\u2028",
    "\u2029": "\\u2029",
}

#: What a number JSON has no literal for is written as: its name, as text.
_NAN: Final = "NaN"
_INFINITY: Final = "Infinity"


def _mapping(value: object) -> Mapping[Any, Any] | None:
    return value if isinstance(value, Mapping) else None


def _sequence(value: object) -> list[Any] | tuple[Any, ...] | None:
    return value if isinstance(value, list | tuple) else None


def _finite(value: Any) -> Any:
    """``value`` with every NaN and infinity replaced by its name as a string."""
    mapping = _mapping(value)
    if mapping is not None:
        return {key: _finite(member) for key, member in mapping.items()}
    sequence = _sequence(value)
    if sequence is not None:
        return [_finite(member) for member in sequence]
    if not isinstance(value, float) or math.isfinite(value):
        return value
    if math.isnan(value):
        return _NAN
    return _INFINITY if value > 0 else f"-{_INFINITY}"


def _line(record: Mapping[str, Any]) -> bytes:
    try:
        text = json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except ValueError:
        # A NaN or an infinity, which Python's parser reads from a log (``NaN``,
        # ``1e999``) and JSON cannot hold: a document with one is refused by
        # every strict reader. The value is kept, as text.
        text = json.dumps(
            _finite(record), ensure_ascii=False, separators=(",", ":"), allow_nan=False
        )
    for raw, escaped in _LINE_ENDS_IN_STRINGS.items():
        text = text.replace(raw, escaped)
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:
        # A lone UTF-16 surrogate, which a transcript can hold and UTF-8 cannot:
        # it becomes U+FFFD here, where the SDK's reader would replace it and
        # report a finding for every one.
        return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace").encode("utf-8")


def events_document(records: Iterable[Mapping[str, Any]]) -> bytes:
    """``records`` as NDJSON bytes: one compact JSON object a line, each ending in a newline.

    Keys keep the order the builders gave them, so the same session always
    yields the same bytes. Three things a raw log can hold and a document
    must not are written another way: a lone surrogate in any text becomes
    U+FFFD; U+0085, U+2028 and U+2029 are written escaped, so the only line
    ends in the bytes are the ones that end a record, for a reader that
    splits at newlines and for one that uses ``str.splitlines``; and a number
    that is NaN or an infinity is written as the string ``"NaN"``,
    ``"Infinity"`` or ``"-Infinity"``, so the document is strict JSON whatever
    a record held.
    """
    return b"".join(_line(record) + b"\n" for record in records)


__all__ = [
    "DOCUMENT_TYPE_EVENTS",
    "REASON_CONTINUATION",
    "REASON_FORK",
    "REASON_SUBAGENT",
    "SOURCE_AGENT",
    "SOURCE_SYSTEM",
    "SOURCE_USER",
    "action_event",
    "action_part",
    "data_part",
    "events_document",
    "extension_record",
    "image_part",
    "meta_record",
    "namespaced",
    "reasoning_part",
    "session_event",
    "step_event",
    "sub_event_id",
    "text_part",
    "trajectory_event",
    "utc_timestamp",
    "without_none",
]

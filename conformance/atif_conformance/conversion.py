# SPDX-License-Identifier: Apache-2.0

"""Convert one session to ATIF the way ``materialize`` does, and keep what a leg needs.

The use cases are the converter's own
(``emit_claude_code_v2`` for a Claude Code session, ``emit_codex_v2`` for a
Codex rollout), so a conversion here is the conversion the corpus gets: an
ATIF v2 trajectories document, consolidated and validated by the official
``atif`` SDK. The outcome is a :class:`Conversion`. It holds three files in a
scratch directory (never beside the session, never in the repository):

* the document, as ``materialize`` stores it;
* the document's flat reading (:func:`flat_trajectory`): the members the
  tool's checks read, one object per step under the names an ATIF v1
  trajectory gives them, every trajectory's steps in one list. The checks
  count and compare values, and take this reading with plain Python, so they
  share nothing with the loader the engine leg holds them against;
* the ATIF v1 trajectory the converter's v1 use case writes for the same
  session, which is what the ATIF leg hands to a harbor release's validator.

Beside them: the loss report, what the SDK's validator says of the document
under ``--strict``, the models the price table has no entry for, how many
steps used tokens and name no model at all, what the document carries in
counts (:mod:`atif_conformance.values`), what the flat reading cannot say of
a step (:class:`StepOrigins`: whether a message of the session made it, and
whether its time is the session's or the conversion's), and, for a Codex
sub-agent rollout that says where its own history starts, what the tool's own
reader found on each side of that line
(:func:`atif_conformance.scan.own_history`). For a Codex rollout it also
keeps how many images the tool's own reader found listed as kept outside the
rollout (:func:`atif_conformance.scan.stored_images`) beside how many the
document's trajectory says (:func:`stored_images_named`).

A session with nothing to convert, and one that was written to while it was
read, are not failures of the format: they are ``skipped`` with the reason.
Any other exception is the finding this exists for, a shape the converter
can't get through, and is kept as ``error``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, cast

from atif_conformance.scan import OwnHistory, own_history, stored_images
from atif_conformance.values import Carried, carried
from atif_converter.application.convert_and_audit import convert_and_audit
from atif_converter.application.convert_codex import convert_codex_and_audit
from atif_converter.application.emit_claude_code import emit_claude_code_v2
from atif_converter.application.emit_codex import emit_codex_v2
from atif_converter.domain.agents import AgentSource
from atif_converter.domain.errors import (
    DomainError,
    EmptySessionError,
    SourceMutatedDuringConversion,
)
from atif_converter.domain.v2 import EXTENSION_NAMESPACE, STEP_SESSION_STEP_ID

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

#: The stored document's file name in a conversion's scratch directory.
DOCUMENT_FILENAME: Final = "trajectory.atif.jsonl"
#: The file name of the document's flat reading beside it.
TRAJECTORY_FILENAME: Final = "trajectory.json"
#: The file name of the ATIF v1 trajectory the v1 use case writes for the session.
V1_TRAJECTORY_FILENAME: Final = "trajectory.v1.json"
#: The loss report's file name beside it.
LOSS_REPORT_FILENAME: Final = "loss_report.json"


@dataclass(frozen=True, slots=True)
class StepOrigins:
    """What a document's steps are made from, where the flat reading cannot say.

    A compaction and an error are ``system`` steps, and their text is not a
    message's: a set whose every prompt lost its text still holds system
    steps with text. ``message_steps`` counts the user and system steps a
    message of the session made (every one that is neither a compaction nor
    an error), and ``message_steps_with_text`` the ones among them that hold
    text.

    A record that states no time is stamped by the conversion: at the time
    of the record before it, and at the epoch when none stated one.
    ``steps_at_epoch`` counts the steps that start at the epoch, so a set
    whose every step does is one where no record's time was read.
    """

    steps: int = 0
    steps_at_epoch: int = 0
    message_steps: int = 0
    message_steps_with_text: int = 0

    def __add__(self, other: StepOrigins) -> StepOrigins:
        """The counts of two documents together."""
        return StepOrigins(
            self.steps + other.steps,
            self.steps_at_epoch + other.steps_at_epoch,
            self.message_steps + other.message_steps,
            self.message_steps_with_text + other.message_steps_with_text,
        )


@dataclass(frozen=True, slots=True)
class Conversion:
    """What converting one session produced.

    Exactly one of three holds. ``trajectory_path`` is set: the session
    converted, ``document_path`` is the ATIF v2 document, ``trajectory_path``
    its flat reading, and ``validation_errors``, ``loss_report``,
    ``unpriced_models``, ``unattributed_steps``, ``carried`` and ``origins``
    describe the result. ``v1_trajectory_path`` is the ATIF v1 trajectory of the same
    session, or ``None`` when the v1 use case did not get through it: then ``v1_error``
    is what it raised and ``v1_error_type`` names the exception.
    ``skipped`` is set: the session says nothing about the format
    (empty, or still being written). ``error`` is set: the converter could
    not get through it, and ``error_type`` names the exception.
    """

    session: Path
    trajectory_path: Path | None = None
    document_path: Path | None = None
    v1_trajectory_path: Path | None = None
    v1_error: str | None = None
    v1_error_type: str | None = None
    loss_report_path: Path | None = None
    validation_errors: tuple[str, ...] = ()
    unpriced_models: tuple[str, ...] = ()
    unattributed_steps: int = 0
    carried: Carried = field(default_factory=Carried)
    origins: StepOrigins = field(default_factory=StepOrigins)
    own_history: OwnHistory | None = None
    stored_images: int = 0
    stored_images_named: int = 0
    skipped: str | None = None
    error: str | None = None
    error_type: str | None = None


def _used_tokens(metrics: dict[str, Any]) -> bool:
    return bool(
        (metrics.get("prompt_tokens") or 0) > 0 or (metrics.get("completion_tokens") or 0) > 0
    )


def unpriced_models(steps: Iterable[Any]) -> tuple[str, ...]:
    """Models of steps that used tokens and carry no cost, sorted.

    The same reading the session cost takes: one such step makes the
    session's ``total_cost_usd`` NULL.
    """
    models: set[str] = set()
    for step in steps:
        if not isinstance(step, dict):
            continue
        metrics = step.get("metrics")
        model = step.get("model_name")
        if not isinstance(metrics, dict) or not isinstance(model, str) or not model:
            continue
        typed = cast("dict[str, Any]", metrics)
        if _used_tokens(typed) and typed.get("cost_usd") is None:
            models.add(model)
    return tuple(sorted(models))


def unattributed_steps(steps: Iterable[Any]) -> int:
    """How many steps used tokens and name no model.

    Nothing can price such a step, and :func:`unpriced_models` has no model
    to name for it, so it is counted here: a session whose every step lost
    its model would otherwise read as one where every model has a price.
    """
    count = 0
    for step in steps:
        if not isinstance(step, dict):
            continue
        typed = cast("dict[str, Any]", step)
        metrics = typed.get("metrics")
        model = typed.get("model_name")
        named = isinstance(model, str) and bool(model)
        if (
            isinstance(metrics, dict)
            and not named
            and _used_tokens(cast("dict[str, Any]", metrics))
        ):
            count += 1
    return count


#: What separates the text parts of a step in its flat reading: what the ``steps`` view joins them with.
_PART_SEPARATOR: Final = "\n\n"

#: The extension namespace the converter writes its own members under.
_OURS: Final = "io.github.laithalsaadoon.atif-sql"

#: The member of a Codex trajectory's extension that says how many of its
#: rollout's images are kept outside the rollout.
STORED_IMAGE_COUNT_MEMBER: Final = "stored_image_count"

#: The canonical kinds whose payload states an exit code.
_EXIT_CODE_KINDS: Final = ("shell_command", "script_exec")


def _mapping(value: object) -> dict[str, Any]:
    return cast("dict[str, Any]", value) if isinstance(value, dict) else {}


def _parts(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [
        cast("dict[str, Any]", part) for part in cast("list[Any]", value) if isinstance(part, dict)
    ]


def _strings(values: Iterable[object]) -> list[str]:
    return [value for value in values if isinstance(value, str)]


def _joined_text(parts: list[dict[str, Any]]) -> str:
    return _PART_SEPARATOR.join(
        _strings(part.get("text") for part in parts if part.get("type", "text") == "text")
    )


def _joined_reasoning(parts: list[dict[str, Any]]) -> str | None:
    texts = _strings(_mapping(part.get("reasoning")).get("text") for part in parts)
    return _PART_SEPARATOR.join(texts) if texts else None


def _exit_code(action: dict[str, Any]) -> int | None:
    canonical = _mapping(action.get("canonical"))
    for kind in _EXIT_CODE_KINDS:
        code = _mapping(canonical.get(kind)).get("exit_code")
        if isinstance(code, int) and not isinstance(code, bool):
            return code
    code = _mapping(_mapping(action.get("extensions")).get(_OURS)).get("exit_code")
    return code if isinstance(code, int) and not isinstance(code, bool) else None


@dataclass(frozen=True, slots=True)
class _CallIds:
    """How a trajectory's calls are named in a session's one list of steps.

    An action id names one call inside its trajectory. Across a session it
    is the call's id where the session's own steps hold it once; an id two
    of them hold is qualified by its trajectory, ``<trajectory id>:<action
    id>``, so each call still has an id of its own.
    """

    trajectory_id: object
    shared: frozenset[str]

    def of(self, action_id: object) -> object:
        """The id a call has across the session."""
        if isinstance(action_id, str) and action_id in self.shared:
            return f"{self.trajectory_id}:{action_id}"
        return action_id


def _shared_action_ids(steps: Iterable[dict[str, Any]]) -> frozenset[str]:
    """The action ids more than one action of ``steps`` carries."""
    uses: dict[str, int] = {}
    for step in steps:
        for action in _parts(step.get("actions")):
            action_id = action.get("action_id")
            if isinstance(action_id, str):
                uses[action_id] = uses.get(action_id, 0) + 1
    return frozenset(action_id for action_id, count in uses.items() if count > 1)


def _flat_result(action: dict[str, Any], call_id: object) -> dict[str, Any] | None:
    """An action's result under the call's id, or ``None`` when the action holds none.

    An action holds a result when it has output, states whether it failed,
    or carries an error. Output that is one text part is that text; any
    other output is the list of its parts.
    """
    output = _parts(action.get("output"))
    errored: object = action.get("errored")
    if not output and errored is None and action.get("error") is None:
        return None
    content: object = None
    if len(output) == 1 and output[0].get("type", "text") == "text":
        content = output[0].get("text")
    elif output:
        content = output
    extra: dict[str, Any] = {}
    if isinstance(errored, bool):
        extra["is_error"] = errored
    elif action.get("error") is not None:
        extra["is_error"] = True
    code = _exit_code(action)
    if code is not None:
        extra["exit_code"] = code
    return {"source_call_id": call_id, "content": content, "extra": extra}


def _flat_step(step: dict[str, Any], number: int, call_ids: _CallIds) -> dict[str, Any]:
    parts = _parts(step.get("content"))
    actions = _parts(step.get("actions"))
    metrics = _mapping(step.get("metrics"))
    flat: dict[str, Any] = {
        "step_id": number,
        "timestamp": step.get("start_time"),
        "source": step.get("source"),
        "message": _joined_text(parts),
        "model_name": _mapping(step.get("model")).get("name"),
    }
    reasoning = _joined_reasoning(parts)
    if reasoning is not None:
        flat["reasoning_content"] = reasoning
    if metrics:
        flat["metrics"] = {
            "prompt_tokens": metrics.get("input_tokens"),
            "completion_tokens": metrics.get("output_tokens"),
            "cached_tokens": metrics.get("cache_read_tokens"),
            "cost_usd": metrics.get("cost_usd"),
        }
    if actions:
        ids = [call_ids.of(action.get("action_id")) for action in actions]
        flat["tool_calls"] = [
            {
                "tool_call_id": call_id,
                "function_name": action.get("name"),
                "arguments": action.get("arguments"),
            }
            for action, call_id in zip(actions, ids, strict=True)
        ]
        results = [
            result
            for action, call_id in zip(actions, ids, strict=True)
            if (result := _flat_result(action, call_id)) is not None
        ]
        if results:
            flat["observation"] = {"results": results}
    return flat


def stored_images_named(records: Iterable[Any]) -> int:
    """How many images a document's trajectories say their rollout keeps outside it.

    The converter writes the count on a Codex trajectory under its extension
    namespace, as :data:`STORED_IMAGE_COUNT_MEMBER`, and leaves the member out
    of a trajectory whose rollout lists no such image. 0 for a document that
    states none.
    """
    named = 0
    for raw in records:
        record = _mapping(raw)
        if record.get("type") != "trajectory":
            continue
        ours = _mapping(_mapping(_mapping(record.get("trajectory")).get("extensions")).get(_OURS))
        count = ours.get(STORED_IMAGE_COUNT_MEMBER)
        if isinstance(count, int) and not isinstance(count, bool):
            named += count
    return named


def _session_cost(session: dict[str, Any], trajectories: dict[str, dict[str, Any]]) -> float | None:
    """The session's cost: the session record's total, else every trajectory's total summed."""
    stated = _mapping(session.get("final_metrics")).get("total_cost_usd")
    if isinstance(stated, int | float) and not isinstance(stated, bool):
        return float(stated)
    totals: list[float] = []
    for trajectory in trajectories.values():
        total: object = _mapping(trajectory.get("final_metrics")).get("total_cost_usd")
        if not isinstance(total, int | float) or isinstance(total, bool):
            return None
        totals.append(float(total))
    return sum(totals) if totals else None


def _session_number(step: dict[str, Any]) -> int | None:
    """The number a step states for itself across its session, or ``None``."""
    ours = _mapping(_mapping(step.get("extensions")).get(EXTENSION_NAMESPACE))
    stated = ours.get(STEP_SESSION_STEP_ID)
    return stated if isinstance(stated, int) and not isinstance(stated, bool) else None


def _listed_steps(
    own: list[tuple[object, dict[str, Any]]],
) -> list[tuple[object, dict[str, Any]]]:
    """The steps the step-level views list, of a session's own steps in document order.

    Every one, for a document none of whose steps states a number across the
    session. Where steps do (the converter numbers the steps a session has
    when read as one transcript), the list is the numbered steps: a step that
    states no number is left out with its calls, and a step that states a
    number an earlier one has is a part of that step, so its calls, its text
    and its token counts are that step's (:func:`_with_part`).
    """
    numbers = [_session_number(step) for _trajectory_id, step in own]
    if all(number is None for number in numbers):
        return own
    listed: list[tuple[object, dict[str, Any]]] = []
    first: dict[int, dict[str, Any]] = {}
    for (trajectory_id, step), number in zip(own, numbers, strict=True):
        if number is None:
            continue
        holder = first.get(number)
        if holder is None:
            first[number] = holder = dict(step)
            listed.append((trajectory_id, holder))
        else:
            _with_part(holder, step)
    return listed


#: The token counts of a step's ``metrics`` that a step of several parts sums.
_SUMMED_COUNTS: Final = ("input_tokens", "output_tokens", "cache_read_tokens")


def _with_part(holder: dict[str, Any], part: dict[str, Any]) -> None:
    """Make ``holder`` the step it is together with ``part``, a later step that states its number.

    The calls are the holder's, then the part's. The text is the two texts
    with one blank line between them where both have text (a part's text
    that opens with the blank line is not given a second one), held as the
    holder's one text part in front of its other parts. Each token count is
    the sum of the ones stated. Everything else stays the holder's.
    """
    holder["actions"] = [*_parts(holder.get("actions")), *_parts(part.get("actions"))]
    parts = [*_parts(holder.get("content")), *_parts(part.get("content"))]
    texts = [
        _joined_text(_parts(holder.get("content"))),
        _joined_text(_parts(part.get("content"))).removeprefix(_PART_SEPARATOR),
    ]
    text = _PART_SEPARATOR.join(piece for piece in texts if piece)
    others = [piece for piece in parts if piece.get("type", "text") != "text"]
    holder["content"] = [{"type": "text", "text": text}, *others] if text else others
    stated = [_mapping(holder.get("metrics")), _mapping(part.get("metrics"))]
    if any(stated):
        metrics = dict(stated[0])
        for name in _SUMMED_COUNTS:
            counts = [
                count
                for count in (metrics_of.get(name) for metrics_of in stated)
                if isinstance(count, int) and not isinstance(count, bool)
            ]
            if counts:
                metrics[name] = sum(counts)
        holder["metrics"] = metrics


def flat_trajectory(records: Iterable[Any], *, listed: bool = False) -> dict[str, Any]:
    """An ATIF v2 trajectories document's records as the flat reading the tool's checks take.

    One object per step, every trajectory's steps in one list, under the
    names an ATIF v1 trajectory gives a step's members (``timestamp``,
    ``message``, ``model_name``, ``metrics.prompt_tokens``, ``tool_calls``,
    ``observation.results``), so the value checks and the engine's facts read
    it as they read a v1 trajectory. ``agent`` is the root trajectory's (the
    first with no parent among the document's own), ``schema_version`` the
    document's, and ``final_metrics.total_cost_usd`` the session's. A step a
    self-contained child copied from its parent is left out: it is the
    parent's step. With ``listed``, the steps are the ones the step-level
    views list (:func:`_listed_steps`), which is what the engine's facts are
    held against. A call is named by its action id, qualified by its
    trajectory where two of the session's calls share one
    (:class:`_CallIds`). This is the tool's own reading, written without the
    loader the engine leg holds it against.
    """
    schema_version: object = None
    session: dict[str, Any] = {}
    session_id: object = None
    trajectories: dict[str, dict[str, Any]] = {}
    own: list[tuple[object, dict[str, Any]]] = []
    for raw in records:
        record = _mapping(raw)
        kind = record.get("type")
        if kind == "meta":
            if schema_version is None:
                schema_version = _mapping(record.get("meta")).get("schema_version")
        elif kind == "session":
            session = _mapping(record.get("session"))
            session_id = record.get("session_id")
        elif kind == "trajectory" and isinstance(record.get("trajectory_id"), str):
            trajectories[record["trajectory_id"]] = _mapping(record.get("trajectory"))
            session_id = session_id or record.get("session_id")
        elif kind == "step":
            step = _mapping(record.get("step"))
            if step.get("original_trajectory_id") is None:
                own.append((record.get("trajectory_id"), step))
    if listed:
        own = _listed_steps(own)
    shared = _shared_action_ids(step for _trajectory_id, step in own)
    steps = [
        _flat_step(step, number, _CallIds(trajectory_id, shared))
        for number, (trajectory_id, step) in enumerate(own, start=1)
    ]
    roots = [
        trajectory
        for trajectory in trajectories.values()
        if trajectory.get("parent_trajectory_id") not in trajectories
    ]
    agent = _mapping((roots[0] if roots else {}).get("agent"))
    flat: dict[str, Any] = {
        "schema_version": schema_version,
        "session_id": session_id,
        "agent": {
            "name": agent.get("name"),
            "version": agent.get("version"),
            "model_name": _mapping(agent.get("model")).get("name"),
        },
        "steps": steps,
    }
    cost = _session_cost(session, trajectories)
    if cost is not None:
        flat["final_metrics"] = {"total_cost_usd": cost}
    return flat


_EPOCH: Final = datetime.fromtimestamp(0, tz=UTC)


def _at_epoch(value: object) -> bool:
    """Whether a step's ``start_time`` is the epoch, however the instant is written."""
    if not isinstance(value, str):
        return False
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return False
    return (moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)) == _EPOCH


def step_origins(records: Iterable[Any]) -> StepOrigins:
    """What the steps of an ATIF v2 trajectories document are made from (:class:`StepOrigins`).

    The steps are the ones :func:`flat_trajectory` reads: a copy a
    self-contained child holds of its parent's step is left out.
    """
    steps = at_epoch = messages = with_text = 0
    for raw in records:
        record = _mapping(raw)
        step = _mapping(record.get("step"))
        if record.get("type") != "step" or step.get("original_trajectory_id") is not None:
            continue
        steps += 1
        at_epoch += _at_epoch(step.get("start_time"))
        made_by_message = (
            step.get("source") != "agent"
            and step.get("compaction") is None
            and step.get("error") is None
        )
        if made_by_message:
            messages += 1
            with_text += bool(_joined_text(_parts(step.get("content"))).strip())
    return StepOrigins(steps, at_epoch, messages, with_text)


def document_records(data: bytes) -> list[Any]:
    """The records of an NDJSON document, one per line that is not blank."""
    return [json.loads(line) for line in data.splitlines() if line.strip()]


def read_document(data: bytes, *, listed: bool = False) -> dict[str, Any] | None:
    """A stored document as the object the checks read, or ``None`` when it holds none.

    An ATIF v2 trajectories document is its flat reading
    (:func:`flat_trajectory`, with its ``listed``). A document that is one
    JSON object, an ATIF v1 trajectory stored as it arrived, is that object.
    """
    records = document_records(data)
    if not records or not isinstance(records[0], dict):
        return None
    first = cast("dict[str, Any]", records[0])
    if first.get("type") != "meta":
        return first if len(records) == 1 else None
    return flat_trajectory(records, listed=listed)


def _v1_trajectory(
    session: Path, agent: AgentSource, out_dir: Path
) -> tuple[Path | None, str | None, str | None]:
    """The ATIF v1 trajectory the v1 use case writes for ``session``, or what it raised.

    ``(path, None, None)`` when the use case got through the session, and
    ``(None, error, error type)`` when it raised. The v2 conversion is the
    one the corpus stores, so the session still converted; the caller reports
    the v1 failure where it is looked at.
    """
    try:
        if agent is AgentSource.CODEX:
            result, _report = convert_codex_and_audit(session)
        else:
            result, _report = convert_and_audit(session)
    except Exception as exc:  # noqa: BLE001 - the v2 conversion is the one this tool reports on
        name = type(exc).__name__
        return None, f"{name}: {exc}", name
    path = out_dir / V1_TRAJECTORY_FILENAME
    path.write_text(json.dumps(result.trajectory, default=str) + "\n", encoding="utf-8")
    return path, None, None


def convert_session(session: Path, agent: AgentSource, out_dir: Path) -> Conversion:
    """Convert ``session`` and write its document, its flat reading and its loss report under ``out_dir``."""
    try:
        if agent is AgentSource.CODEX:
            conversion, report = emit_codex_v2(session)
        else:
            conversion, report = emit_claude_code_v2(session)
    except EmptySessionError:
        return Conversion(session, skipped="nothing to convert")
    except SourceMutatedDuringConversion:
        return Conversion(session, skipped="written to while it was read")
    except DomainError as exc:
        return Conversion(session, error=str(exc), error_type=type(exc).__name__)
    except Exception as exc:  # noqa: BLE001 - a crash on a record the converter never met is the finding
        name = type(exc).__name__
        return Conversion(session, error=f"{name}: {exc}", error_type=name)
    out_dir.mkdir(parents=True, exist_ok=True)
    document_path = out_dir / DOCUMENT_FILENAME
    document_path.write_bytes(conversion.trajectories_document)
    records = document_records(conversion.trajectories_document)
    flat = flat_trajectory(records)
    trajectory_path = out_dir / TRAJECTORY_FILENAME
    trajectory_path.write_text(json.dumps(flat) + "\n", encoding="utf-8")
    loss_report_path = out_dir / LOSS_REPORT_FILENAME
    loss_report_path.write_text(json.dumps(report.to_json()) + "\n", encoding="utf-8")
    raw_steps = flat.get("steps")
    steps = cast("list[Any]", raw_steps) if isinstance(raw_steps, list) else []
    v1_trajectory_path, v1_error, v1_error_type = _v1_trajectory(session, agent, out_dir)
    return Conversion(
        session,
        trajectory_path=trajectory_path,
        document_path=document_path,
        v1_trajectory_path=v1_trajectory_path,
        v1_error=v1_error,
        v1_error_type=v1_error_type,
        loss_report_path=loss_report_path,
        validation_errors=tuple(str(finding) for finding in conversion.findings),
        unpriced_models=unpriced_models(steps),
        unattributed_steps=unattributed_steps(steps),
        carried=carried(flat),
        origins=step_origins(records),
        own_history=own_history(session, agent),
        stored_images=stored_images(session, agent),
        stored_images_named=stored_images_named(records),
    )


__all__ = [
    "DOCUMENT_FILENAME",
    "LOSS_REPORT_FILENAME",
    "STORED_IMAGE_COUNT_MEMBER",
    "TRAJECTORY_FILENAME",
    "V1_TRAJECTORY_FILENAME",
    "Conversion",
    "StepOrigins",
    "convert_session",
    "document_records",
    "flat_trajectory",
    "read_document",
    "step_origins",
    "stored_images_named",
    "unattributed_steps",
    "unpriced_models",
]

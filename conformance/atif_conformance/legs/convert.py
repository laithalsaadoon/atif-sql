# SPDX-License-Identifier: Apache-2.0

"""The convert leg: each session through the converter, the validator and the price table.

For each session set it converts every session the way ``materialize`` does
and reports four rows:

* ``convert``: no session made the converter raise. A session with nothing
  to convert, or one still being written, is skipped and counted; a set where
  nothing converted at all is ``not-run``.
* ``validate``: the official ``atif`` SDK's validator has nothing to say,
  at warning or above, about any document the converter wrote: what
  ``atif validate --strict`` asks of the ATIF v2 trajectories document the
  corpus stores.
* ``price``: every model that used tokens has an entry in the price table,
  so no session's cost is NULL for want of a price. A step that used tokens
  and names no model is drift here too: nothing can price it.
* ``values``: the trajectories still carry what the sessions held. Over any
  source, no kind of value is missing from the whole set: answer text, a
  model name, token counts, timestamps, tool names, tool results. Over a
  recording against the stand-in, each session also carries every value its
  scenario scripted: the prompts and answers, the reasoning, each tool call
  with its arguments and its result, the model, and the token counts the
  stand-in reported. A conversion that reads a renamed member converts and
  validates, and this row is where it shows. Two kinds are read from the
  document itself, because the conversion fills them in for a step that lost
  them (:func:`_origin_kinds`): the text of the steps a message made, apart
  from a compaction's and an error's, and a time that is the session's and
  not the epoch. A Codex sub-agent rollout that states where its own history
  starts is also held to it: the user and system steps its messages made are
  the rollout's own prompts, no more and no fewer
  (:func:`_inherited_findings`). A Codex rollout whose lines list images kept
  in Codex's image store is held to their number: its trajectory counts as
  many as the tool's own reader does (:func:`_stored_image_findings`).
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Final, cast

from atif_conformance.conversion import STORED_IMAGE_COUNT_MEMBER, StepOrigins
from atif_conformance.evidence import WITHHELD
from atif_conformance.model import AGENT_POINTS, FixHere, Leg, Point, Result, Status
from atif_conformance.values import Carried, missing_kinds, scripted_problems
from atif_converter.domain.agents import AgentSource

if TYPE_CHECKING:
    from atif_conformance.conversion import Conversion
    from atif_conformance.model import LegContext, SessionSet

NAME: Final = "convert"

_DOMAIN: Final = "packages/atif-converter/src/atif_converter/domain"

#: The module that turns each agent's records into the events of an ATIF v2 document.
_CONVERSION_MODULES: Final[dict[AgentSource, str]] = {
    AgentSource.CLAUDE_CODE: f"{_DOMAIN}/v2/claude_code.py",
    AgentSource.CODEX: f"{_DOMAIN}/v2/codex.py",
}

#: Where each agent's sessions name the model of an answer.
_MODEL_MEMBERS: Final[dict[AgentSource, str]] = {
    AgentSource.CLAUDE_CODE: "Claude Code writes it as `message.model` on an assistant record",
    AgentSource.CODEX: "Codex writes it as `model` in a `turn_context` payload",
}

#: How many sessions a row lists before it says how many more there are.
_EVIDENCE_LIMIT: Final = 10


def _clipped(lines: list[str]) -> tuple[str, ...]:
    if len(lines) <= _EVIDENCE_LIMIT:
        return tuple(lines)
    return (*lines[:_EVIDENCE_LIMIT], f"and {len(lines) - _EVIDENCE_LIMIT} more")


def _convert_row(
    context: LegContext, session_set: SessionSet, conversions: tuple[Conversion, ...]
) -> Result:
    point = AGENT_POINTS[session_set.agent]
    version = context.version(session_set)
    converted = [entry for entry in conversions if entry.trajectory_path is not None]
    skipped = [entry for entry in conversions if entry.skipped is not None]
    failed = [entry for entry in conversions if entry.error is not None]
    counts = (
        f"{len(converted)} of {len(conversions)} session(s) converted, {len(skipped)} skipped "
        "(nothing to convert, or still being written)"
    )
    if failed:
        return Result(
            point,
            version,
            "convert",
            Status.DRIFT,
            (
                counts,
                *_clipped(
                    [
                        f"{context.shown(entry.session)}: "
                        + (
                            f"{entry.error_type} {WITHHELD}"
                            if context.withholds_errors(session_set)
                            else str(entry.error)
                        )
                        for entry in failed
                    ]
                ),
            ),
            (
                FixHere(
                    _CONVERSION_MODULES[session_set.agent],
                    None,
                    "make the conversion accept the record the error names; the traceback of "
                    "`atif-sql convert <session>` shows the line",
                ),
            ),
            session_set.source,
        )
    if not converted:
        return Result(
            point, version, "convert", Status.NOT_RUN, (counts,), source=session_set.source
        )
    return Result(point, version, "convert", Status.PASS, (counts,), source=session_set.source)


def _validate_row(
    context: LegContext, session_set: SessionSet, converted: list[Conversion]
) -> Result:
    point = AGENT_POINTS[session_set.agent]
    version = context.version(session_set)
    invalid = [entry for entry in converted if entry.validation_errors]
    if not invalid:
        accepted = (
            "the `atif` SDK's validator, run as `atif validate --strict` runs it, accepts "
            f"all {len(converted)} document(s)"
        )
        return Result(
            point, version, "validate", Status.PASS, (accepted,), source=session_set.source
        )
    return Result(
        point,
        version,
        "validate",
        Status.DRIFT,
        _clipped(
            [
                f"{context.shown(entry.session)}: {len(entry.validation_errors)} finding(s), "
                + (
                    WITHHELD
                    if context.withholds_errors(session_set)
                    else f"first: {entry.validation_errors[0]}"
                )
                for entry in invalid
            ]
        ),
        (
            FixHere(
                _CONVERSION_MODULES[session_set.agent],
                None,
                "emit what the validator's message asks for; the rules are the `atif` SDK's, and "
                f"{_DOMAIN}/v2/events.py states the ones an emitter relies on",
            ),
        ),
        session_set.source,
    )


def _price_row(context: LegContext, session_set: SessionSet, converted: list[Conversion]) -> Result:
    point = AGENT_POINTS[session_set.agent]
    version = context.version(session_set)
    models = sorted({model for entry in converted for model in entry.unpriced_models})
    unattributed = [entry for entry in converted if entry.unattributed_steps]
    if not models and not unattributed:
        return Result(
            point,
            version,
            "price",
            Status.PASS,
            ("every step that used tokens names a model, and every such model has a price",),
            source=session_set.source,
        )
    first = {
        model: next(entry.session for entry in converted if model in entry.unpriced_models)
        for model in models
    }
    evidence = [
        f"`{model}` has no price, first in {context.shown(first[model])}" for model in models
    ]
    fixes: list[FixHere] = []
    if models:
        fixes.append(
            FixHere(
                f"{_DOMAIN}/model_prices.json",
                None,
                "regenerate with `uv run scripts/update_prices.py --ref <litellm tag>`; a model "
                "litellm doesn't price yet goes in that script's overrides, with its source",
            )
        )
    if unattributed:
        evidence += _clipped(
            [
                f"{context.shown(entry.session)}: {entry.unattributed_steps} step(s) used "
                "tokens and name no model, so nothing prices them"
                for entry in unattributed
            ]
        )
        fixes.append(
            FixHere(
                _CONVERSION_MODULES[session_set.agent],
                None,
                f"put the model on each step: {_MODEL_MEMBERS[session_set.agent]}; when the "
                "`keys` row of these sessions shows a new key there, the member was renamed",
            )
        )
    return Result(
        point, version, "price", Status.DRIFT, tuple(evidence), tuple(fixes), session_set.source
    )


def _trajectory(entry: Conversion) -> dict[str, Any]:
    if entry.trajectory_path is None:
        return {}
    document = json.loads(entry.trajectory_path.read_text(encoding="utf-8"))
    return cast("dict[str, Any]", document) if isinstance(document, dict) else {}


def _scripted_findings(
    context: LegContext, session_set: SessionSet, conversions: tuple[Conversion, ...]
) -> tuple[list[str], list[str], list[FixHere]]:
    """What the scripted sessions of a recording do not carry: problems, unlooked, and fixes."""
    by_session = {entry.session: entry for entry in conversions}
    problems: list[str] = []
    unlooked: list[str] = []
    fixes: list[FixHere] = []
    for scripted in session_set.scripted:
        entry = by_session.get(scripted.session)
        if entry is None or entry.trajectory_path is None:
            unlooked.append(
                f"scenario {scripted.scenario}: its session "
                f"({context.shown(scripted.session)}) did not convert, so its scripted values "
                "were compared with nothing"
            )
            continue
        found = scripted_problems(_trajectory(entry), scripted)
        problems.extend(f"scenario {scripted.scenario}: {problem}" for problem in found)
        if found:
            fixes.append(
                FixHere(
                    scripted.file,
                    None,
                    "or the scenario, when the CLI now stores this answer another way and the "
                    "trajectory is right",
                )
            )
    return problems, unlooked, fixes


def _inherited_findings(context: LegContext, converted: list[Conversion]) -> list[str]:
    """Sub-agent rollouts whose trajectory does not hold exactly their own prompts.

    A forked Codex sub-agent's rollout opens with a copy of its parent's turns
    and says where its own begin. The conversion drops the copy, so the user
    and system steps a message made are the rollout's own non-assistant
    messages, one each: more means the parent's turns were converted again,
    fewer means some of the sub-agent's own were lost. A compaction and an
    error are system steps no message made, and are not counted.
    """
    lines: list[str] = []
    for entry in converted:
        history = entry.own_history
        if history is None or entry.origins.message_steps == history.own_prompts:
            continue
        lines.append(
            f"{context.shown(entry.session)}: {entry.origins.message_steps} user and system "
            f"step(s) made from a message, and the rollout's own records hold "
            f"{history.own_prompts} such message(s); its `session_meta` says its own history "
            f"starts at ordinal {history.start}, and {history.inherited} record(s) below it are "
            "its parent's"
        )
    return lines


def _origin_kinds(total: Carried, origins: StepOrigins) -> list[str]:
    """The kinds of value a set holds nowhere that only the document shows.

    The counts of :class:`~atif_conformance.values.Carried` take a step's
    text and time as the trajectory states them, and the conversion states
    both for a step that lost its own: a compaction and an error are system
    steps with text no message carried, and a record with no time is stamped
    at the epoch. So a set whose every prompt lost its text, or whose every
    record lost its time, still counts steps with text and with a timestamp.
    """
    kinds: list[str] = []
    if origins.steps and origins.steps_at_epoch == origins.steps:
        kinds.append(
            f"no step carries a time of its own: all {origins.steps} are stamped at the epoch, "
            "which is where the conversion puts a record that states no time"
        )
    # What `missing_kinds` already says when no user or system step holds text at all.
    said_of_every_step = total.other_steps > 0 and total.other_steps_with_text == 0
    if origins.message_steps and not origins.message_steps_with_text and not said_of_every_step:
        kinds.append(
            "no user or system step made from a message carries text, in "
            f"{origins.message_steps} of them"
        )
    return kinds


def _stored_image_findings(context: LegContext, converted: list[Conversion]) -> list[str]:
    """One line per Codex rollout whose trajectory miscounts the images kept outside it.

    A rollout line that lists stored images holds a stand-in picture where
    each image was, so the trajectory has to say how many: the count the
    tool's own reader made is compared with the trajectory's
    ``stored_image_count``, under the converter's extension namespace.
    """
    return [
        f"{context.shown(entry.session)}: the rollout's own lines list {entry.stored_images} "
        f"image(s) kept in Codex's image store, each leaving a stand-in picture in the "
        f"record, and the trajectory's `{STORED_IMAGE_COUNT_MEMBER}` says "
        f"{entry.stored_images_named}"
        for entry in converted
        if entry.stored_images != entry.stored_images_named
    ]


def _values_row(
    context: LegContext,
    session_set: SessionSet,
    conversions: tuple[Conversion, ...],
    converted: list[Conversion],
) -> Result:
    """Whether the trajectories of a set still carry what its sessions held."""
    point = AGENT_POINTS[session_set.agent]
    version = context.version(session_set)
    total = Carried()
    origins = StepOrigins()
    for entry in converted:
        total += entry.carried
        origins += entry.origins
    missing = [*missing_kinds(total), *_origin_kinds(total, origins)]
    problems, unlooked, script_fixes = _scripted_findings(context, session_set, conversions)
    inherited = _inherited_findings(context, converted)
    if inherited:
        script_fixes.append(
            FixHere(
                f"{_DOMAIN}/codex_fidelity.py",
                "inherited_record_flags",
                "the cut between a sub-agent's inherited records and its own, which the "
                "conversion, the loss report and the session events all take from here",
            )
        )
    stored = _stored_image_findings(context, converted)
    if stored:
        script_fixes.append(
            FixHere(
                f"{_DOMAIN}/codex_fidelity.py",
                "stored_image_count",
                "the count of the images a rollout line lists under `images`, which the "
                "loss report and the trajectory both take from here",
            )
        )
    problems = [*inherited, *stored, *problems]
    own = sum(1 for entry in converted if entry.own_history is not None)
    counts = (
        f"over {len(converted)} trajectory(ies): {total.agent_steps_with_text} of "
        f"{total.agent_steps} agent step(s) carry text, {total.agent_steps_with_model} a model "
        f"and {total.agent_steps_with_tokens} token counts; {total.tool_calls_with_result} of "
        f"{total.tool_calls} tool call(s) have a result"
    )
    if missing or problems:
        return Result(
            point,
            version,
            "values",
            Status.DRIFT,
            (*missing, *_clipped(problems), *unlooked, counts),
            (
                FixHere(
                    _CONVERSION_MODULES[session_set.agent],
                    None,
                    "read the member the sessions now carry the value in; the `keys` row of "
                    "these sessions names a renamed or new member, and "
                    "`atif-sql convert <session>` shows the step",
                ),
                *dict.fromkeys(script_fixes),
            ),
            session_set.source,
        )
    if unlooked:
        return Result(
            point, version, "values", Status.NOT_RUN, (*unlooked, counts), source=session_set.source
        )
    evidence = [f"no kind of value is missing {counts}"]
    if own:
        evidence.append(
            f"{own} sub-agent rollout(s) state where their own history starts, and each "
            "trajectory holds the rollout's own prompts and none of its parent's"
        )
    listing = [entry for entry in converted if entry.stored_images]
    if listing:
        evidence.append(
            f"{len(listing)} rollout(s) list {sum(entry.stored_images for entry in listing)} "
            "image(s) kept in Codex's image store, and each trajectory counts them"
        )
    if session_set.scripted:
        evidence.insert(
            0,
            f"each of the {len(session_set.scripted)} scripted session(s) carries its "
            "scenario's prompts, answers, reasoning, tool calls and results, model and token "
            "counts",
        )
    return Result(
        point,
        version,
        "values",
        Status.PASS,
        tuple(evidence),
        source=session_set.source,
    )


def _run(context: LegContext) -> list[Result]:
    rows: list[Result] = []
    for session_set in context.session_sets:
        conversions = context.conversions(session_set)
        rows.append(_convert_row(context, session_set, conversions))
        converted = [entry for entry in conversions if entry.trajectory_path is not None]
        if converted:
            rows.append(_validate_row(context, session_set, converted))
            rows.append(_price_row(context, session_set, converted))
            rows.append(_values_row(context, session_set, conversions, converted))
    return rows


LEG: Final = Leg(
    name=NAME,
    summary=(
        "each session through the converter, the `atif` SDK's validator and the price table, "
        "and whether the trajectory carries the session's values"
    ),
    points=(Point.CLAUDE_CODE, Point.CODEX),
    run=_run,
    offline=True,
)

__all__ = ["LEG", "NAME"]

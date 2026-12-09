# SPDX-License-Identifier: Apache-2.0

"""The convert leg: each session through the converter, the validator and the price table.

For each session set it converts every session the way ``materialize`` does
and reports three rows:

* ``convert``: no session made the converter raise. A session with nothing
  to convert, or one still being written, is skipped and counted; a set where
  nothing converted at all is ``not-run``.
* ``validate``: the ATIF validator vendored in
  ``atif_converter.domain.atif`` accepts every trajectory. This is the
  validator at the pinned harbor release; the ATIF leg holds the same output
  to upstream's latest.
* ``price``: every model that used tokens has an entry in the price table,
  so no session's cost is NULL for want of a price.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from atif_conformance.model import AGENT_POINTS, FixHere, Leg, Point, Result, Status
from atif_converter.domain.agents import AgentSource

if TYPE_CHECKING:
    from atif_conformance.conversion import Conversion
    from atif_conformance.model import LegContext, SessionSet

NAME: Final = "convert"

_DOMAIN: Final = "packages/atif-converter/src/atif_converter/domain"

#: The module that turns each agent's records into a trajectory.
_CONVERSION_MODULES: Final[dict[AgentSource, str]] = {
    AgentSource.CLAUDE_CODE: f"{_DOMAIN}/claude_code_conversion.py",
    AgentSource.CODEX: f"{_DOMAIN}/codex_conversion.py",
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
                *_clipped([f"{context.shown(entry.session)}: {entry.error}" for entry in failed]),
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
        return Result(
            point,
            version,
            "validate",
            Status.PASS,
            (f"the vendored ATIF validator accepts all {len(converted)} trajectory(ies)",),
            source=session_set.source,
        )
    return Result(
        point,
        version,
        "validate",
        Status.DRIFT,
        _clipped(
            [
                f"{context.shown(entry.session)}: {len(entry.validation_errors)} error(s), "
                f"first: {entry.validation_errors[0]}"
                for entry in invalid
            ]
        ),
        (
            FixHere(
                _CONVERSION_MODULES[session_set.agent],
                None,
                "emit what the validator's message asks for; the models it checks against are "
                f"in {_DOMAIN}/atif/",
            ),
        ),
        session_set.source,
    )


def _price_row(context: LegContext, session_set: SessionSet, converted: list[Conversion]) -> Result:
    point = AGENT_POINTS[session_set.agent]
    version = context.version(session_set)
    models = sorted({model for entry in converted for model in entry.unpriced_models})
    if not models:
        return Result(
            point,
            version,
            "price",
            Status.PASS,
            ("every model that used tokens has a price",),
            source=session_set.source,
        )
    first = {
        model: next(entry.session for entry in converted if model in entry.unpriced_models)
        for model in models
    }
    return Result(
        point,
        version,
        "price",
        Status.DRIFT,
        tuple(
            f"`{model}` has no price, first in {context.shown(first[model])}" for model in models
        ),
        (
            FixHere(
                f"{_DOMAIN}/model_prices.json",
                None,
                "regenerate with `uv run scripts/update_prices.py --ref <litellm tag>`; a model "
                "litellm doesn't price yet goes in that script's overrides, with its source",
            ),
        ),
        session_set.source,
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
    return rows


LEG: Final = Leg(
    name=NAME,
    summary="each session through the converter, the vendored ATIF validator and the price table",
    points=(Point.CLAUDE_CODE, Point.CODEX),
    run=_run,
    offline=True,
)

__all__ = ["LEG", "NAME"]

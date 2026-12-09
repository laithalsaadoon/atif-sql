# SPDX-License-Identifier: Apache-2.0

"""Run the selected sources, then the selected legs, and collect the rows.

The rule the runner holds for every part: nothing that did not look reads as
a pass. A source that was asked and could not deliver sessions is a
``not-run`` row. A source or a leg that raised is a ``not-run`` row naming
the exception and the module to fix. A leg that returned no row at all,
because no session set reached it, leaves the report with only the sources'
rows, and those say why.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from atif_conformance.allowlist import load_known_shapes
from atif_conformance.model import (
    AGENT_POINTS,
    FixHere,
    LegContext,
    NotRun,
    Result,
    SessionSet,
    Status,
)
from atif_conformance.pins import load_pins
from atif_conformance.registry import LEGS, SOURCES
from atif_conformance.report import Report

if TYPE_CHECKING:
    from collections.abc import Sequence

    from atif_conformance.model import Leg, Options, Source

#: The check name of a row about a source's sessions.
SESSIONS_CHECK = "sessions"


def selected_sources(options: Options, sources: Sequence[Source] = SOURCES) -> list[Source]:
    """The registered sources a run uses, in registration order."""
    return [
        source
        for source in sources
        if source.name in options.sources
        and source.agent in options.agents
        and (source.offline or not options.offline)
    ]


def selected_legs(options: Options, legs: Sequence[Leg] = LEGS) -> list[Leg]:
    """The registered legs a run uses, in registration order."""
    return [
        leg for leg in legs if leg.name in options.legs and (leg.offline or not options.offline)
    ]


def _module_file(function: object) -> str:
    module = str(getattr(function, "__module__", ""))
    return "conformance/" + module.replace(".", "/") + ".py"


def _collect(source: Source, options: Options) -> SessionSet | Result | None:
    point = AGENT_POINTS[source.agent]
    try:
        outcome = source.collect(options)
    except Exception as exc:  # noqa: BLE001 - a source that raised did not deliver; say so in the report
        return Result(
            point,
            None,
            SESSIONS_CHECK,
            Status.NOT_RUN,
            (f"the {source.name} source raised {type(exc).__name__}: {exc}",),
            (FixHere(_module_file(source.collect)),),
            source.name,
        )
    if isinstance(outcome, NotRun):
        return Result(
            point,
            None,
            SESSIONS_CHECK,
            Status.NOT_RUN,
            (outcome.reason,),
            outcome.fix_here,
            source.name,
        )
    return outcome


def _run_leg(leg: Leg, context: LegContext) -> list[Result]:
    try:
        return list(leg.run(context))
    except Exception as exc:  # noqa: BLE001 - a leg that raised did not check; say so in the report
        return [
            Result(
                point,
                None,
                leg.name,
                Status.NOT_RUN,
                (f"the {leg.name} leg raised {type(exc).__name__}: {exc}",),
                (FixHere(_module_file(leg.run)),),
            )
            for point in leg.points
        ]


def run(
    options: Options,
    *,
    sources: Sequence[Source] = SOURCES,
    legs: Sequence[Leg] = LEGS,
) -> Report:
    """One conformance run: the report of every selected source and leg."""
    results: list[Result] = []
    session_sets: list[SessionSet] = []
    asked = selected_sources(options, sources)
    for source in asked:
        outcome = _collect(source, options)
        if isinstance(outcome, SessionSet):
            session_sets.append(outcome)
        elif outcome is not None:
            results.append(outcome)
    context = LegContext(
        options=options,
        session_sets=tuple(session_sets),
        known_shapes=load_known_shapes(),
        pins=load_pins(options.repo_root),
    )
    chosen = selected_legs(options, legs)
    for leg in chosen:
        results.extend(_run_leg(leg, context))
    return Report(
        options=options,
        pins=dict(context.pins),
        session_sets=tuple(session_sets),
        session_versions=tuple(context.version(session_set) for session_set in session_sets),
        sources=tuple(dict.fromkeys(source.name for source in asked)),
        legs=tuple(leg.name for leg in chosen),
        results=tuple(results),
    )


__all__ = ["SESSIONS_CHECK", "run", "selected_legs", "selected_sources"]

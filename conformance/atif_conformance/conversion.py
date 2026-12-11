# SPDX-License-Identifier: Apache-2.0

"""Convert one session to ATIF the way ``materialize`` does, and keep what a leg needs.

The use cases are the converter's own
(``convert_and_audit`` for a Claude Code session, ``convert_codex_and_audit``
for a Codex rollout), so a conversion here is the conversion the corpus gets.
The outcome is a :class:`Conversion`: the trajectory written to a scratch
directory (never beside the session, never in the repository), the loss
report, the vendored validator's errors, the models the price table has no
entry for, how many steps used tokens and name no model at all, what the
trajectory carries in counts (:mod:`atif_conformance.values`), and, for a Codex
sub-agent rollout that says where its own history starts, what the tool's own
reader found on each side of that line (:func:`atif_conformance.scan.own_history`).

A session with nothing to convert, and one that was written to while it was
read, are not failures of the format: they are ``skipped`` with the reason.
Any other exception is the finding this exists for, a shape the converter
can't get through, and is kept as ``error``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, cast

from atif_conformance.scan import OwnHistory, own_history
from atif_conformance.values import Carried, carried
from atif_converter.application.convert_and_audit import convert_and_audit
from atif_converter.application.convert_codex import convert_codex_and_audit
from atif_converter.domain.agents import AgentSource
from atif_converter.domain.errors import (
    DomainError,
    EmptySessionError,
    SourceMutatedDuringConversion,
)

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

#: The trajectory's file name in a conversion's scratch directory.
TRAJECTORY_FILENAME: Final = "trajectory.json"
#: The loss report's file name beside it.
LOSS_REPORT_FILENAME: Final = "loss_report.json"


@dataclass(frozen=True, slots=True)
class Conversion:
    """What converting one session produced.

    Exactly one of three holds. ``trajectory_path`` is set: the session
    converted, and ``validation_errors``, ``loss_report``,
    ``unpriced_models``, ``unattributed_steps`` and ``carried`` describe the
    result. ``skipped`` is set: the session says nothing about the format
    (empty, or still being written). ``error`` is set: the converter could
    not get through it, and ``error_type`` names the exception.
    """

    session: Path
    trajectory_path: Path | None = None
    loss_report_path: Path | None = None
    validation_errors: tuple[str, ...] = ()
    unpriced_models: tuple[str, ...] = ()
    unattributed_steps: int = 0
    carried: Carried = field(default_factory=Carried)
    own_history: OwnHistory | None = None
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


def convert_session(session: Path, agent: AgentSource, out_dir: Path) -> Conversion:
    """Convert ``session`` and write its trajectory and loss report under ``out_dir``."""
    try:
        if agent is AgentSource.CODEX:
            result, report = convert_codex_and_audit(session)
        else:
            result, report = convert_and_audit(session)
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
    trajectory_path = out_dir / TRAJECTORY_FILENAME
    trajectory_path.write_text(json.dumps(result.trajectory, default=str) + "\n", encoding="utf-8")
    loss_report_path = out_dir / LOSS_REPORT_FILENAME
    loss_report_path.write_text(json.dumps(report.to_json()) + "\n", encoding="utf-8")
    raw_steps = result.trajectory.get("steps")
    steps = cast("list[Any]", raw_steps) if isinstance(raw_steps, list) else []
    return Conversion(
        session,
        trajectory_path=trajectory_path,
        loss_report_path=loss_report_path,
        validation_errors=tuple(result.validation_errors),
        unpriced_models=unpriced_models(steps),
        unattributed_steps=unattributed_steps(steps),
        carried=carried(result.trajectory),
        own_history=own_history(session, agent),
    )


__all__ = [
    "LOSS_REPORT_FILENAME",
    "TRAJECTORY_FILENAME",
    "Conversion",
    "convert_session",
    "unattributed_steps",
    "unpriced_models",
]

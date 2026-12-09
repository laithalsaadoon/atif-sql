# SPDX-License-Identifier: Apache-2.0

"""Convert one session to ATIF the way ``materialize`` does, and keep what a leg needs.

The use cases are the converter's own
(``convert_and_audit`` for a Claude Code session, ``convert_codex_and_audit``
for a Codex rollout), so a conversion here is the conversion the corpus gets.
The outcome is a :class:`Conversion`: the trajectory written to a scratch
directory (never beside the session, never in the repository), the loss
report, the vendored validator's errors, and the models the price table has
no entry for.

A session with nothing to convert, and one that was written to while it was
read, are not failures of the format: they are ``skipped`` with the reason.
Any other exception is the finding this exists for, a shape the converter
can't get through, and is kept as ``error``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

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
    converted, and ``validation_errors``, ``loss_report`` and
    ``unpriced_models`` describe the result. ``skipped`` is set: the session
    says nothing about the format (empty, or still being written). ``error``
    is set: the converter could not get through it.
    """

    session: Path
    trajectory_path: Path | None = None
    loss_report_path: Path | None = None
    validation_errors: tuple[str, ...] = ()
    unpriced_models: tuple[str, ...] = ()
    skipped: str | None = None
    error: str | None = None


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
        used = (metrics.get("prompt_tokens") or 0) > 0 or (
            metrics.get("completion_tokens") or 0
        ) > 0
        if used and metrics.get("cost_usd") is None:
            models.add(model)
    return tuple(sorted(models))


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
        return Conversion(session, error=str(exc))
    except Exception as exc:  # noqa: BLE001 - a crash on a record the converter never met is the finding
        return Conversion(session, error=f"{type(exc).__name__}: {exc}")
    out_dir.mkdir(parents=True, exist_ok=True)
    trajectory_path = out_dir / TRAJECTORY_FILENAME
    trajectory_path.write_text(json.dumps(result.trajectory, default=str) + "\n", encoding="utf-8")
    loss_report_path = out_dir / LOSS_REPORT_FILENAME
    loss_report_path.write_text(json.dumps(report.to_json()) + "\n", encoding="utf-8")
    steps = result.trajectory.get("steps")
    return Conversion(
        session,
        trajectory_path=trajectory_path,
        loss_report_path=loss_report_path,
        validation_errors=tuple(result.validation_errors),
        unpriced_models=unpriced_models(steps if isinstance(steps, list) else ()),
    )


__all__ = [
    "LOSS_REPORT_FILENAME",
    "TRAJECTORY_FILENAME",
    "Conversion",
    "convert_session",
    "unpriced_models",
]

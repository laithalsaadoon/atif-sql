# SPDX-License-Identifier: Apache-2.0

"""What one ATIF v2 conversion yields, and the step every emitter ends with.

An emitter (:mod:`atif_converter.domain.v2.claude_code`,
:mod:`atif_converter.domain.v2.codex`) turns a session's raw records into the
records of an events document. :func:`build_documents` is what happens next,
the same for both agents: the events are serialized, the SDK consolidates them
into the trajectories document, exit codes and working directories reach the
canonical overlays that have a place for one, and the SDK's validator is
asked about the result.

The step holds a whole session several times over while it runs (the events,
their bytes, the SDK's models, the records, their bytes), every object of it
alive until the documents are written, and none of it in a reference cycle.
The cyclic garbage collector walks all of it again each time enough new
objects exist and finds nothing to free, so the collector is paused for the
step (:func:`collector_paused`); reference counting frees each stage as it
ends.
"""

from __future__ import annotations

import gc
from collections.abc import Generator, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Final

from atif_converter.domain.blobs import Blob
from atif_converter.domain.v2 import ACTION_EXIT_CODE, EXTENSION_NAMESPACE
from atif_converter.domain.v2.events import events_document
from atif_converter.infrastructure.atif_sdk import (
    SEVERITY_ERROR,
    SdkFinding,
    consolidate_events,
    strict_findings,
)

#: The canonical kinds whose payload has an ``exit_code``.
_EXIT_CODE_KINDS: Final = ("shell_command", "script_exec")


@dataclass(frozen=True, slots=True)
class V2Conversion:
    """One session as ATIF v2, with the sidecars the corpus stores beside it."""

    #: The session's id: the ``session_id`` of every record of both documents.
    session_id: str
    #: The events document (``*.atif-e.jsonl``): ``meta``, then one event per
    #: thing a raw record says, in causal order.
    events_document: bytes
    #: The trajectories document (``*.atif.jsonl``) the SDK consolidated from it.
    trajectories_document: bytes
    #: What ``atif validate --strict`` would fail the trajectories document on,
    #: and what the consolidator noted at WARNING or above. Empty for a
    #: conversion that is clean.
    findings: tuple[SdkFinding, ...] = ()
    #: ``edges.jsonl`` lines: one per raw record.
    edges_lines: tuple[str, ...] = ()
    #: ``session_events.jsonl`` lines: the kept records that are not steps.
    events_lines: tuple[str, ...] = ()
    #: The inline attachments lifted out of the records, one per content hash.
    blobs: tuple[Blob, ...] = ()

    @property
    def is_clean(self) -> bool:
        """True when the SDK had nothing at WARNING or above to say."""
        return not self.findings

    @property
    def errors(self) -> tuple[str, ...]:
        """The findings at ERROR severity, as text: what makes the document one nothing should store."""
        return tuple(
            str(finding) for finding in self.findings if finding.severity == SEVERITY_ERROR
        )


def _place_exit_codes(records: list[dict[str, Any]]) -> None:
    """Copy each action's ``extensions[ns].exit_code`` into its canonical overlay, where it has a place."""
    for record in records:
        step = record.get("step") if record.get("type") == "step" else None
        actions = step.get("actions") if isinstance(step, dict) else None
        for action in actions if isinstance(actions, list) else ():
            if not isinstance(action, dict):
                continue
            extensions = action.get("extensions")
            ours = extensions.get(EXTENSION_NAMESPACE) if isinstance(extensions, dict) else None
            exit_code = ours.get(ACTION_EXIT_CODE) if isinstance(ours, dict) else None
            canonical = action.get("canonical")
            if not isinstance(exit_code, int) or isinstance(exit_code, bool):
                continue
            if not isinstance(canonical, dict):
                continue
            payload = canonical.get(str(canonical.get("type")))
            if canonical.get("type") in _EXIT_CODE_KINDS and isinstance(payload, dict):
                payload.setdefault("exit_code", exit_code)


def _place_working_directories(records: list[dict[str, Any]]) -> None:
    """Give a ``shell_command`` overlay the working directory of the environment its action names.

    The SDK's normalizer types a call from its name and arguments, after
    consolidation, so it has no working directory to write. An action that
    names its environment has one: the ``cwd`` of that environment of its
    trajectory. An action that names none is left alone, because a
    trajectory's one unnamed environment says where the run ended, not where
    each command ran.
    """
    environments: dict[str, dict[str, str]] = {}
    for record in records:
        trajectory = record.get("trajectory") if record.get("type") == "trajectory" else None
        listed = trajectory.get("environments") if isinstance(trajectory, dict) else None
        named = {
            environment["name"]: environment["cwd"]
            for environment in (listed if isinstance(listed, list) else ())
            if isinstance(environment, dict)
            and isinstance(environment.get("name"), str)
            and isinstance(environment.get("cwd"), str)
        }
        if named:
            environments[str(record.get("trajectory_id"))] = named
    for record in records:
        step = record.get("step") if record.get("type") == "step" else None
        actions = step.get("actions") if isinstance(step, dict) else None
        known = environments.get(str(record.get("trajectory_id")), {})
        for action in actions if isinstance(actions, list) else ():
            canonical = action.get("canonical") if isinstance(action, dict) else None
            if not isinstance(canonical, dict) or canonical.get("type") != "shell_command":
                continue
            payload = canonical.get("shell_command")
            cwd = known.get(str(action.get("environment_name")))
            if isinstance(payload, dict) and cwd is not None:
                payload.setdefault("cwd", cwd)


@contextmanager
def collector_paused() -> Generator[None]:
    """Pause the cyclic garbage collector for the block, and leave it as it was found.

    A collector that is already off stays off afterwards: the caller that
    turned it off turns it on again.
    """
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()


def build_documents(
    events: Iterable[Mapping[str, Any]], *, create_time: str | None = None
) -> tuple[bytes, bytes, tuple[SdkFinding, ...]]:
    """``(events document, trajectories document, findings)`` for the records an emitter yields.

    ``events`` starts with the ``meta`` record. ``findings`` holds what the
    consolidator noted at WARNING or above, then what the validator fails the
    trajectories document on under ``--strict``.

    Raises
    ------
    atif_converter.infrastructure.atif_sdk.ConsolidationError
        The SDK could not consolidate the events.
    """
    with collector_paused():
        events_bytes = events_document(events)
        records, noted = consolidate_events(events_bytes, create_time=create_time)
        _place_exit_codes(records)
        _place_working_directories(records)
        trajectories_bytes = events_document(records)
        del records
        strict = strict_findings(trajectories_bytes)
    kept = tuple(finding for finding in noted if finding.severity in {"ERROR", "WARNING"})
    return events_bytes, trajectories_bytes, (*kept, *strict)


__all__ = ["V2Conversion", "build_documents", "collector_paused"]

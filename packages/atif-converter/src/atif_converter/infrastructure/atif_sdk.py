# SPDX-License-Identifier: Apache-2.0

"""The converter's one door to the official ``atif`` SDK.

The emitters write an ATIF v2 events document. Turning it into the
trajectories document (consolidation), saying whether a document is valid,
writing a v1 trajectory from a v2 one, and the result and the error an SDK
adapter hands back are the SDK's, and this module is the only one in the
converter that imports it. The SDK is imported inside the functions:
importing the converter does not import it.

``atif validate --strict`` fails on any finding at WARNING or above;
:func:`strict_findings` is that rule over a document's bytes.
"""

from __future__ import annotations

import io
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final, override

from atif_converter.domain.errors import ConversionError
from atif_converter.domain.v2.canonical_gap import (
    ALIASES,
    BUILTIN_NORMALIZER_NAME,
    NORMALIZER_NAME,
    NORMALIZER_VERSION,
    gap_canonical,
    normalizer_stamp,
)

#: The reader's bounds, in bytes: the bound the converter reads a transcript
#: line under, and a document bound a long session with hundreds of subagents
#: stays under. The SDK's defaults (16 MiB a line, 512 MiB a document) are
#: for files of unknown origin.
MAX_LINE_BYTES: Final = 128 * 1024 * 1024
MAX_DOCUMENT_BYTES: Final = 8 * 1024 * 1024 * 1024

SEVERITY_ERROR: Final = "ERROR"
SEVERITY_WARNING: Final = "WARNING"
_STRICT: Final = frozenset({SEVERITY_ERROR, SEVERITY_WARNING})


@dataclass(frozen=True, slots=True)
class SdkFinding:
    """One finding of the SDK: a validator rule, or a note of the consolidator."""

    severity: str
    rule: str
    message: str

    @override
    def __str__(self) -> str:
        return f"{self.severity} {self.rule}: {self.message}"


class ConsolidationError(ConversionError):
    """The SDK could not read or consolidate an events document the converter wrote."""


def _finding(raw: Any) -> SdkFinding:
    severity = getattr(raw, "severity", None)
    name = getattr(severity, "name", None) or str(severity)
    return SdkFinding(
        severity=name.upper(),
        rule=str(getattr(raw, "rule_id", None) or getattr(raw, "rule", None) or "finding"),
        message=str(getattr(raw, "message", "")),
    )


def _limits() -> Any:
    import atif

    return atif.ReadLimits(max_line_bytes=MAX_LINE_BYTES, max_document_bytes=MAX_DOCUMENT_BYTES)


class _ActionNormalizer:
    """The rule tables the converter types an untyped action with, as one ``atif.ActionNormalizer``.

    In order, first answer wins: the SDK's built-in table, the built-in table
    again under an alias, atif-sql's gap rules
    (:mod:`atif_converter.domain.v2.canonical_gap`). The overlay it returns
    carries, in ``canonical.extensions``, the name and version of the table
    that produced it. An action an emitter gave an overlay never reaches it.
    """

    def __init__(self) -> None:
        import atif

        self._builtin = atif.BuiltinActionNormalizer()
        self._builtin_version = str(atif.__version__)

    def normalize(self, action: Any) -> Any:
        """The canonical overlay for ``action``, or ``None`` when no table knows the call."""
        from atif.v2.canonical_actions import CanonicalAction

        name = action.name or ""
        builtin = self._builtin.normalize(action)
        alias = ALIASES.get(name)
        if builtin is None and alias is not None:
            builtin = self._builtin.normalize(action.model_copy(update={"name": alias}))
        if builtin is not None:
            return self._stamped(builtin, BUILTIN_NORMALIZER_NAME, self._builtin_version)
        arguments = dict(action.arguments) if isinstance(action.arguments, Mapping) else None
        gap = gap_canonical(name, arguments)
        if gap is None:
            return None
        return self._stamped(
            CanonicalAction.model_validate(gap), NORMALIZER_NAME, NORMALIZER_VERSION
        )

    @staticmethod
    def _stamped(canonical: Any, name: str, version: str) -> Any:
        extensions: dict[str, dict[str, Any]] = dict(canonical.extensions or {})
        extensions.update(normalizer_stamp(name, version))
        canonical.extensions = extensions
        return canonical


def _type_untyped_actions(document: Any) -> None:
    """Give each action of ``document`` that has no canonical overlay one, where a rule table knows the call.

    ``document`` is the consolidator's own result, which nothing else holds,
    so the overlay is attached to the action where it is: the document is
    not copied to be typed. The SDK's ``normalize_action`` makes each
    overlay, from a copy of the action that carries no output. The rule
    tables read a call's name and arguments, and a tool's output is the
    largest thing an action holds. A document in which no action lacks an
    overlay is left as it is, with nothing copied.
    """
    import atif

    normalizer = _ActionNormalizer()
    for entry in document.trajectories:
        for step in entry.steps:
            for action in step.actions:
                if action.canonical is not None:
                    continue
                typed = atif.normalize_action(action.model_copy(update={"output": []}), normalizer)
                if typed.canonical is not None:
                    action.canonical = typed.canonical


def consolidate_events(
    events_document: bytes, *, create_time: str | None = None
) -> tuple[list[dict[str, Any]], tuple[SdkFinding, ...]]:
    """An events document as the records of the trajectories document the SDK makes of it.

    The SDK consolidates the stream. Every action that has no canonical
    overlay then gets one where a rule table knows the call: the SDK's
    built-in table first, atif-sql's own for the calls that table leaves
    untyped, each overlay naming the table that made it. An overlay the
    emitter wrote is never replaced. The records come back as
    JSON objects in document order (``meta`` first), with what the SDK noted
    on the way. Each is the record's JSON-mode dump with the absent members
    left out, the object the SDK's ``dump_record`` writes as text.

    ``create_time`` is written to the ``meta`` record; the caller passes a
    time taken from the session (its last record's), never the clock, so the
    same session always consolidates to the same bytes.

    Raises
    ------
    ConsolidationError
        The SDK could not decode or consolidate the document.
    """
    import atif
    import pydantic

    findings: list[SdkFinding] = []

    def collect(raw: Any) -> None:
        findings.append(_finding(raw))

    try:
        # The consolidator keeps its own copy of every record it is fed, so it
        # is fed the reader's stream: no loaded events document is held beside it.
        events = atif.iter_records(
            io.BytesIO(events_document), on_finding=collect, limits=_limits()
        )
        trajectories = atif.consolidate(events, create_time=create_time, on_finding=collect)
        _type_untyped_actions(trajectories)
        records = [
            record.model_dump(mode="json", exclude_none=True)
            for record in trajectories.to_records()
        ]
    except (pydantic.ValidationError, atif.AtifError, ValueError) as exc:
        msg = f"the SDK could not consolidate the events document: {type(exc).__name__}: {exc}"
        raise ConsolidationError(msg) from exc
    return records, tuple(findings)


def validate_document(document: bytes) -> tuple[SdkFinding, ...]:
    """Every finding the SDK's validator has for a document's bytes.

    A document the validator cannot read at all is one finding of severity
    :data:`SEVERITY_ERROR`, never an exception.
    """
    import atif

    try:
        return tuple(_finding(raw) for raw in atif.validate_bytes(document, limits=_limits()))
    except (atif.AtifError, ValueError) as exc:
        return (SdkFinding(SEVERITY_ERROR, "unreadable", f"{type(exc).__name__}: {exc}"),)


def strict_findings(document: bytes) -> tuple[SdkFinding, ...]:
    """The findings ``atif validate --strict`` fails on: every one at WARNING or above."""
    return tuple(finding for finding in validate_document(document) if finding.severity in _STRICT)


def downgrade_to_v1(
    trajectories_document: bytes,
) -> tuple[list[dict[str, Any]], tuple[SdkFinding, ...]]:
    """A trajectories document as ATIF v1 trajectories, one per root, with what the downgrade lost.

    ATIF v1 has no place for a retried or rewound branch, an environment, a
    cache-write or reasoning token count, a response id, a reasoning
    signature, a step's error or stop reason, or a canonical overlay: the SDK
    drops each and says so in a finding. Subagent trajectories are embedded in
    their parent.

    Raises
    ------
    ConsolidationError
        The SDK could not read the document or write v1 from it.
    """
    import atif
    import pydantic

    findings: list[SdkFinding] = []

    def collect(raw: Any) -> None:
        findings.append(_finding(raw))

    try:
        document = atif.load_trajectories(
            io.BytesIO(trajectories_document), on_finding=collect, limits=_limits()
        )
        downgraded = atif.downgrade_to_v1(document, on_finding=collect)
    except (pydantic.ValidationError, atif.AtifError, ValueError) as exc:
        msg = f"the SDK could not write ATIF v1 from the document: {type(exc).__name__}: {exc}"
        raise ConsolidationError(msg) from exc
    trajectories = [json.loads(item.model_dump_json(exclude_none=True)) for item in downgraded]
    return trajectories, tuple(findings)


def adapter_result(
    *, records_written: int, from_format: str, to_format: str, findings: Iterable[SdkFinding]
) -> Any:
    """The SDK's ``ConvertResult`` for one import by an adapter, ``findings`` as the SDK's own type."""
    import atif
    from atif.adapters import ConvertResult

    return ConvertResult(
        records_written=records_written,
        findings=tuple(
            atif.Finding(
                rule_id=finding.rule,
                severity=atif.Severity(finding.severity),
                message=finding.message,
            )
            for finding in findings
        ),
        from_format=from_format,
        to_format=to_format,
    )


def adapter_failure(message: str) -> Exception:
    """An ``atif.AtifError``: the failure the SDK's command line prints as one line."""
    import atif

    return atif.AtifError(message)


__all__ = [
    "MAX_DOCUMENT_BYTES",
    "MAX_LINE_BYTES",
    "SEVERITY_ERROR",
    "SEVERITY_WARNING",
    "ConsolidationError",
    "SdkFinding",
    "adapter_failure",
    "adapter_result",
    "consolidate_events",
    "downgrade_to_v1",
    "strict_findings",
    "validate_document",
]

# SPDX-License-Identifier: Apache-2.0

"""The oracle leg: this repository's ATIF v2 output against the official ``atif`` adapters.

The ``atif`` SDK has an adapter of its own for each agent this repository
converts, and harbor writes its ATIF v2 through them. For every session of
every source this leg converts the session twice, with this repository's
emitter (``emit_claude_code_v2``, ``emit_codex_v2``) and with the SDK's
adapter at one release (:mod:`atif_conformance.oracle.official`), and compares
what the two trajectories documents state
(:mod:`atif_conformance.oracle.compare`). Every difference is held to
``conformance/oracle_differences.json``
(:mod:`atif_conformance.oracle.classification`): one an entry accepts is
counted under that entry, and any other is drift. The rows, per session set:

* ``oracle-emit``: no session made this repository's emitter raise. A session
  it says holds nothing to convert is counted as skipped here, and is still
  handed to the official adapter: when that writes steps for it, the session
  is compared as one this repository wrote nothing for, so every step and
  trajectory of the official output is a difference of the rows below.
* ``oracle-adapter``: which SDK release answered and how, and that its
  adapter converted every file. A file it refuses is a difference like any
  other. ``not-run`` when the release could not be reached; every row below
  is then ``not-run`` too.
* ``oracle-trajectories``, ``oracle-steps``, ``oracle-actions``,
  ``oracle-action-fields``, ``oracle-tokens``, ``oracle-compaction``: the
  differences of that kind, each classified or drift.
* ``oracle-strict``: what the release's validator says about each side under
  ``--strict`` (any finding at WARNING or above). A finding about this
  repository's document is drift unless an entry accepts it, and none does.
* ``oracle-classification``: the classification table of the run. Over the
  committed fixtures, a matcher that matched nothing is drift: the entry is
  stale, or no fixture shows what it accepts.

The official ``claude-code`` adapter converts one file per call, so a session
with subagents is its main transcript and each ``agent-*.jsonl``, converted
where they are. A Codex rollout stored compressed is handed over as stored,
and again as a decompressed copy in the run's scratch directory, which is the
one compared.

WHAT REACHES A REPORT. A difference is a field name and a few words from a
closed vocabulary, so a row over real sessions holds field names, entry ids,
rule ids, counts and session paths. The ids of the records a difference sits
on are printed over synthetic sessions only, and an error's message is
withheld over real ones, as everywhere in this tool.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from atif_conformance.evidence import WITHHELD, clipped, first_line, session_errors_withheld
from atif_conformance.model import AGENT_POINTS, FixHere, Leg, Point, Result, Status
from atif_conformance.oracle import official
from atif_conformance.oracle.classification import (
    CHECK_ADAPTER,
    CHECK_STRICT,
    CHECK_TOKENS,
    CLASSIFICATION_FILE,
    COMPARISON_CHECKS,
    ClassificationError,
    Difference,
    Tally,
    classified_counts,
    difference,
    load_classification,
    table,
)
from atif_conformance.oracle.compare import NO_RECORD, compare
from atif_conformance.oracle.documents import TOKEN_FIELDS, DocumentError, Side, read_side
from atif_conformance.oracle.raw import raw_index, subagent_transcripts
from atif_conformance.scan import COMPRESSED_SUFFIX, is_compressed, transcript_lines
from atif_conformance.sources.fixtures import NAME as FIXTURES_SOURCE
from atif_converter.application.emit_claude_code import emit_claude_code_v2
from atif_converter.application.emit_codex import emit_codex_v2
from atif_converter.domain.agents import AgentSource
from atif_converter.domain.errors import (
    DomainError,
    EmptySessionError,
    SourceMutatedDuringConversion,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from atif_conformance.model import LegContext, SessionSet
    from atif_conformance.oracle.classification import Classification

NAME: Final = "oracle"

CHECK_EMIT: Final = "oracle-emit"
CHECK_CLASSIFICATION: Final = "oracle-classification"

_DOMAIN: Final = "packages/atif-converter/src/atif_converter/domain/v2"
#: The module that maps each agent's records to ATIF v2 events.
EMITTER_MODULES: Final[dict[AgentSource, str]] = {
    AgentSource.CLAUDE_CODE: f"{_DOMAIN}/claude_code.py",
    AgentSource.CODEX: f"{_DOMAIN}/codex.py",
}
#: The official adapter's name for each agent's format.
ADAPTER_FORMATS: Final[dict[AgentSource, str]] = {
    AgentSource.CLAUDE_CODE: "claude-code",
    AgentSource.CODEX: "codex",
}
_RUNBOOK: Final = "CONFORMING.md"
_STRICT: Final = frozenset({"ERROR", "WARNING"})
_SUBJECTS_SHOWN: Final = 3
_OURS: Final = "ours"
_THEIRS: Final = "theirs"
_UNREADABLE: Final = "unreadable"
_NO_OFFICIAL: Final = (
    "no official output to compare with: the `oracle-adapter` row of these sessions has the reason"
)


@dataclass(slots=True)
class Emitted:
    """One session through this repository's emitter, and the files the official adapter gets.

    Exactly one of three holds: ``document`` is the trajectories document
    written to the scratch directory, ``skipped`` says why the session says
    nothing about the format, or ``error`` is what the emitter raised.
    ``empty`` marks a session skipped because the emitter found nothing to
    convert in it. ``jobs`` are the files whose official documents make the
    other side, and ``stored`` is the rollout as Codex stored it when that is
    another file.
    """

    session: Path
    document: Path | None = None
    skipped: str | None = None
    empty: bool = False
    error: str | None = None
    error_type: str | None = None
    jobs: list[official.Job] = field(default_factory=list[official.Job])
    stored: official.Job | None = None


def emit_session(session: Path, agent: AgentSource, out_dir: Path) -> Emitted:
    """Convert ``session`` with this repository's emitter and write its trajectories document."""
    try:
        if agent is AgentSource.CODEX:
            conversion, _report = emit_codex_v2(session)
        else:
            conversion, _report = emit_claude_code_v2(session)
    except EmptySessionError:
        return Emitted(session, skipped="nothing to convert", empty=True)
    except SourceMutatedDuringConversion:
        return Emitted(session, skipped="written to while it was read")
    except DomainError as exc:
        return Emitted(session, error=str(exc), error_type=type(exc).__name__)
    except Exception as exc:  # noqa: BLE001 - a crash on a record the emitter never met is the finding
        name = type(exc).__name__
        return Emitted(session, error=f"{name}: {exc}", error_type=name)
    out_dir.mkdir(parents=True, exist_ok=True)
    document = out_dir / "ours.atif.jsonl"
    document.write_bytes(conversion.trajectories_document)
    return Emitted(session, document=document)


def _official_jobs(entry: Emitted, agent: AgentSource, out_dir: Path) -> None:
    """Name the files the official adapter converts for one session, each with its destination."""
    session = entry.session
    adapter = ADAPTER_FORMATS[agent]
    out_dir.mkdir(parents=True, exist_ok=True)
    if agent is AgentSource.CLAUDE_CODE:
        files = [session, *subagent_transcripts(session)]
        entry.jobs = [
            official.Job(path, out_dir / f"official-{index}.atif.jsonl", adapter)
            for index, path in enumerate(files)
        ]
        return
    compared = session
    if is_compressed(session.name, agent):
        entry.stored = official.Job(session, out_dir / "official-stored.atif.jsonl", adapter)
        plain = out_dir / "plain" / session.name.removesuffix(COMPRESSED_SUFFIX)
        plain.parent.mkdir(parents=True, exist_ok=True)
        with plain.open("wb") as handle:
            handle.writelines(transcript_lines(session, agent))
        compared = plain
    entry.jobs = [official.Job(compared, out_dir / "official-0.atif.jsonl", adapter)]


def emit_set(context: LegContext, session_set: SessionSet) -> list[Emitted]:
    """Every session of a set through the emitter, with the official adapter's jobs for each."""
    base = context.scratch(NAME) / session_set.source / session_set.agent.value
    emitted: list[Emitted] = []
    with session_errors_withheld(context.withholds_errors(session_set)):
        for index, session in enumerate(session_set.sessions):
            out_dir = base / f"{index:04d}"
            entry = emit_session(session, session_set.agent, out_dir)
            if entry.document is not None or entry.empty:
                _official_jobs(entry, session_set.agent, out_dir)
            emitted.append(entry)
    return emitted


# --------------------------------------------------------------------------- differences


def _finding_differences(
    side_name: str, validation: official.Validation | None, side: Side
) -> list[Difference]:
    """What the release's validator fails one document on under ``--strict``, as differences."""
    if validation is None:
        return []
    if validation.error_type is not None:
        return [
            difference(
                CHECK_STRICT,
                "finding",
                validation.error_type,
                side=side_name,
                severity="ERROR",
                rule=_UNREADABLE,
                step=NO_RECORD,
            )
        ]
    found: list[Difference] = []
    for finding in validation.findings:
        if finding.severity not in _STRICT:
            continue
        step = NO_RECORD
        if finding.trajectory_id is not None and finding.step_id is not None:
            step = side.step_kinds.get((finding.trajectory_id, finding.step_id), NO_RECORD)
        found.append(
            difference(
                CHECK_STRICT,
                "finding",
                finding.rule,
                side=side_name,
                severity=finding.severity,
                rule=finding.rule,
                step=step,
            )
        )
    return found


def _refusal(job: official.Job, converted: official.Converted | None, form: str) -> Difference:
    error = converted.error_type if converted is not None and converted.error_type else "no-answer"
    return difference(CHECK_ADAPTER, "convert", job.source.name, error=error, form=form)


@dataclass(slots=True)
class _Outcome:
    """What comparing one session set came to."""

    tally: Tally = field(default_factory=Tally)
    compared: int = 0
    #: Sessions whose documents could not be read back, with the reason.
    unread: list[str] = field(default_factory=list[str])
    files: int = 0
    ours_tokens: dict[str, int] = field(default_factory=lambda: dict.fromkeys(TOKEN_FIELDS, 0))
    theirs_tokens: dict[str, int] = field(default_factory=lambda: dict.fromkeys(TOKEN_FIELDS, 0))


def _session_differences(
    entry: Emitted, agent: AgentSource, answer: official.Answer, outcome: _Outcome
) -> list[Difference] | None:
    """Every difference of one session, or ``None`` when there is nothing to compare it with."""
    found: list[Difference] = []
    if entry.stored is not None:
        stored = answer.conversions.get(entry.stored.destination)
        if stored is None or not stored.ok:
            found.append(_refusal(entry.stored, stored, "compressed"))
    documents: list[bytes] = []
    validations: list[official.Validation | None] = []
    for job in entry.jobs:
        converted = answer.conversions.get(job.destination)
        if converted is None or not converted.ok:
            found.append(_refusal(job, converted, "plain"))
            continue
        documents.append(job.destination.read_bytes())
        validations.append(converted.validation)
    theirs = read_side(documents)
    if entry.document is None:
        # The emitter found nothing to convert. The official adapter agrees when it refuses
        # the session or writes no step for it, and then there is nothing to compare.
        if not theirs.steps:
            return None
        ours = Side()
    elif not documents:
        return found or None
    else:
        ours = read_side([entry.document.read_bytes()])
    outcome.files += len(documents)
    found.extend(compare(ours, theirs, raw_index(entry.session, agent)))
    if entry.document is not None:
        verdict = answer.validations.get(entry.document) or official.Validation(
            error_type="no-verdict"
        )
        found.extend(_finding_differences(_OURS, verdict, ours))
    for validation in validations:
        found.extend(_finding_differences(_THEIRS, validation, theirs))
    for name in TOKEN_FIELDS:
        outcome.ours_tokens[name] += ours.token_totals()[name]
        outcome.theirs_tokens[name] += theirs.token_totals()[name]
    outcome.compared += 1
    return found


def _compare_set(
    context: LegContext,
    session_set: SessionSet,
    emitted: Sequence[Emitted],
    answer: official.Answer,
    classification: Classification,
) -> _Outcome:
    outcome = _Outcome()
    for entry in emitted:
        if entry.document is None and not entry.empty:
            continue
        shown = context.shown(entry.session)
        try:
            found = _session_differences(entry, session_set.agent, answer, outcome)
        except (DocumentError, OSError) as exc:
            said = WITHHELD if context.withholds_errors(session_set) else first_line(str(exc))
            outcome.unread.append(f"{shown}: {type(exc).__name__}: {said}")
            continue
        if found is not None:
            outcome.tally.add(classification, session_set.agent, shown, found)
    return outcome


# --------------------------------------------------------------------------- rows


def _row(
    context: LegContext,
    session_set: SessionSet,
    check: str,
    status: Status,
    evidence: Sequence[str],
    fix_here: Sequence[FixHere] = (),
) -> Result:
    return Result(
        AGENT_POINTS[session_set.agent],
        context.version(session_set),
        check,
        status,
        tuple(evidence),
        tuple(fix_here),
        session_set.source,
    )


def _emit_row(context: LegContext, session_set: SessionSet, emitted: Sequence[Emitted]) -> Result:
    converted = [entry for entry in emitted if entry.document is not None]
    skipped = [entry for entry in emitted if entry.skipped is not None]
    failed = [entry for entry in emitted if entry.error is not None]
    counts = (
        f"{len(converted)} of {len(emitted)} session(s) written as ATIF v2 by this repository's "
        f"emitter, {len(skipped)} skipped (nothing to convert, or still being written)"
    )
    if failed:
        lines = [
            f"{context.shown(entry.session)}: "
            + (
                f"{entry.error_type} {WITHHELD}"
                if context.withholds_errors(session_set)
                else first_line(str(entry.error))
            )
            for entry in failed
        ]
        fix = FixHere(
            EMITTER_MODULES[session_set.agent],
            None,
            "make the map accept the record the error names",
        )
        return _row(
            context, session_set, CHECK_EMIT, Status.DRIFT, (counts, *clipped(lines)), (fix,)
        )
    status = Status.PASS if converted else Status.NOT_RUN
    return _row(context, session_set, CHECK_EMIT, status, (counts,))


def _drift_fixes(agent: AgentSource) -> tuple[FixHere, ...]:
    return (
        FixHere(
            EMITTER_MODULES[agent],
            None,
            "when this repository's output is the wrong side: fix the map, with a test, and "
            "list nothing",
        ),
        FixHere(
            CLASSIFICATION_FILE,
            "entries",
            "when the official adapter is the wrong side, or this output carries more: add an "
            "entry whose matcher states the facts the line prints, with its evidence, and a "
            f'session under conformance/fixtures/ that shows it ({_RUNBOOK}, "A difference '
            'from the official adapters")',
        ),
    )


def _unclassified_lines(
    context: LegContext, session_set: SessionSet, tally: Tally, check: str
) -> list[str]:
    """One line per session and kind of unclassified difference of ``check``."""
    real = context.withholds_errors(session_set)
    lines: list[str] = []
    for session, found in tally.unclassified.items():
        grouped: dict[str, list[str]] = {}
        for item in found:
            if item.check == check:
                grouped.setdefault(item.signature(), []).append(item.subject)
        for signature, subjects in grouped.items():
            line = f"{session}: {len(subjects)} unclassified difference(s) on {signature}"
            named = [subject for subject in dict.fromkeys(subjects) if subject]
            if named and not real:
                line += ", at " + ", ".join(named[:_SUBJECTS_SHOWN])
            lines.append(line)
    return lines


def _comparison_row(
    context: LegContext, session_set: SessionSet, check: str, outcome: _Outcome, label: str
) -> Result:
    if not outcome.compared and not outcome.tally.unclassified:
        said = outcome.unread or ["no session of this set was compared"]
        return _row(context, session_set, check, Status.NOT_RUN, clipped(said))
    drift = _unclassified_lines(context, session_set, outcome.tally, check)
    accepted = outcome.tally.by_check.get(check, {})
    counts = (
        f"{outcome.compared} session(s) compared with the official "
        f"`{ADAPTER_FORMATS[session_set.agent]}` adapter of {label}"
    )
    if accepted:
        counts += f"; classified differences: {classified_counts(accepted)}"
    elif not drift:
        counts += "; no difference"
    evidence = [counts]
    if check == CHECK_ADAPTER:
        evidence.append(f"the adapter converted {outcome.files} file(s)")
    if check == CHECK_TOKENS:
        evidence.append(
            "token totals, this repository's / the official adapter's: "
            + ", ".join(
                f"{name.removesuffix('_tokens').replace('_', ' ')} "
                f"{outcome.ours_tokens[name]} / {outcome.theirs_tokens[name]}"
                for name in TOKEN_FIELDS
            )
            + "; a step only one side holds is a row of `oracle-steps`, tokens included"
        )
    if drift:
        return _row(
            context,
            session_set,
            check,
            Status.DRIFT,
            (*clipped(drift), *evidence),
            _drift_fixes(session_set.agent),
        )
    if outcome.unread:
        return _row(
            context, session_set, check, Status.NOT_RUN, (*clipped(outcome.unread), *evidence)
        )
    return _row(context, session_set, check, Status.PASS, evidence)


def _classification_row(
    context: LegContext,
    session_set: SessionSet,
    outcome: _Outcome,
    classification: Classification,
) -> Result:
    entries = classification.for_agent(session_set.agent)
    lines = table(outcome.tally, entries)
    if not outcome.compared:
        return _row(
            context,
            session_set,
            CHECK_CLASSIFICATION,
            Status.NOT_RUN,
            ("no session of this set was compared, so no entry was held to anything",),
        )
    stale = outcome.tally.stale(entries) if session_set.source == FIXTURES_SOURCE else []
    if stale:
        said = [
            f"`{entry.id}` matched nothing on `{matcher.field}` of `{matcher.check}` ("
            + ", ".join(f"{name}={value}" for name, value in matcher.when)
            + ")"
            for entry, matcher in stale
        ]
        fixes = (
            FixHere(
                CLASSIFICATION_FILE,
                "entries",
                "delete the matcher, or the entry with its last one, when the official adapter "
                "no longer differs there",
            ),
            FixHere(
                f"conformance/fixtures/{session_set.agent.value}/",
                None,
                "or add a synthetic session that shows the difference, when it is still real "
                "and no fixture holds it",
            ),
        )
        return _row(
            context, session_set, CHECK_CLASSIFICATION, Status.DRIFT, (*said, *lines), fixes
        )
    held = (
        "every matcher of every entry matched a difference of these sessions"
        if session_set.source == FIXTURES_SOURCE
        else "an entry these sessions do not show is no finding outside the fixtures"
    )
    return _row(context, session_set, CHECK_CLASSIFICATION, Status.PASS, (held, *lines))


def _all_checks() -> tuple[str, ...]:
    return (*COMPARISON_CHECKS, CHECK_CLASSIFICATION)


def _not_run(
    context: LegContext,
    session_set: SessionSet,
    first: Sequence[str],
    fix_here: Sequence[FixHere] = (),
) -> list[Result]:
    """Every row after ``oracle-emit`` of a set nothing official answered for."""
    rows = [_row(context, session_set, CHECK_ADAPTER, Status.NOT_RUN, first, fix_here)]
    rows.extend(
        _row(context, session_set, check, Status.NOT_RUN, (_NO_OFFICIAL,))
        for check in _all_checks()
        if check != CHECK_ADAPTER
    )
    return rows


def oracle_rows(
    context: LegContext,
    *,
    installed: official.Installed = official.run_installed,
    isolated: official.Isolated | None = None,
) -> list[Result]:
    """Every row of the oracle leg.

    ``installed`` and ``isolated`` are what run the probe (this
    environment's interpreter and a throwaway environment by default); a test
    passes stand-ins.
    """
    rows: list[Result] = []
    try:
        classification = load_classification(context.options.repo_root)
    except ClassificationError as exc:
        fix = FixHere(CLASSIFICATION_FILE, None, "write the file in the form its reader takes")
        return [
            _row(context, session_set, CHECK_CLASSIFICATION, Status.DRIFT, (str(exc),), (fix,))
            for session_set in context.session_sets
        ]
    emitted = {
        (session_set.source, session_set.agent): emit_set(context, session_set)
        for session_set in context.session_sets
    }
    jobs = [
        job
        for entries in emitted.values()
        for entry in entries
        for job in (*([entry.stored] if entry.stored is not None else []), *entry.jobs)
    ]
    documents = [
        entry.document
        for entries in emitted.values()
        for entry in entries
        if entry.document is not None
    ]
    chosen = official.plan(context.options, context.pins)
    answer: official.Answer | official.Unavailable
    if isinstance(chosen, official.Unavailable):
        answer = chosen
    elif not jobs:
        answer = official.Unavailable(("no session was written as ATIF v2, so nothing was asked",))
    else:
        answer = official.ask(
            context.options.repo_root,
            context.scratch(NAME),
            chosen,
            jobs,
            documents,
            installed=installed,
            **({"isolated": isolated} if isolated is not None else {}),
        )
    for session_set in context.session_sets:
        entries = emitted[session_set.source, session_set.agent]
        rows.append(_emit_row(context, session_set, entries))
        if isinstance(answer, official.Unavailable):
            rows.extend(_not_run(context, session_set, answer.evidence, answer.fix_here))
            continue
        outcome = _compare_set(context, session_set, entries, answer, classification)
        label = answer.label()
        if isinstance(chosen, official.Plan) and chosen.note:
            label += f"; {chosen.note}"
        rows.extend(
            _comparison_row(context, session_set, check, outcome, label)
            for check in COMPARISON_CHECKS
        )
        rows.append(_classification_row(context, session_set, outcome, classification))
    return rows


def _run(context: LegContext) -> list[Result]:
    return oracle_rows(context)


LEG: Final = Leg(
    name=NAME,
    summary=(
        "this repository's ATIF v2 output against the official `atif` adapters on the same "
        "sessions, each difference held to conformance/oracle_differences.json"
    ),
    points=(Point.CLAUDE_CODE, Point.CODEX),
    run=_run,
    offline=True,
)

__all__ = [
    "ADAPTER_FORMATS",
    "CHECK_CLASSIFICATION",
    "CHECK_EMIT",
    "EMITTER_MODULES",
    "LEG",
    "NAME",
    "Emitted",
    "emit_session",
    "emit_set",
    "oracle_rows",
]

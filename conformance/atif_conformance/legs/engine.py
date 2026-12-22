# SPDX-License-Identifier: Apache-2.0

"""The engine leg: ATIF into a corpus and a lake, and every query surface on top.

For each session set it runs the path a user's data takes after conversion,
in a scratch directory, and reports five rows:

* ``materialize``: every session that converts is in a temporary corpus
  written by the ``materialize`` use case, and the trajectory the corpus
  stores is the one the converter wrote.
* ``lake``: the corpus loads into a DuckLake through ``lake rebuild`` and
  again through the materialize sink, and ``lake verify`` finds no difference
  after either.
* ``views-bind``: with the lake attached the way ``query`` attaches it, every
  view and macro the catalog lists for a corpus registers, and each view has
  the columns the catalog declares.
* ``examples``: every derived, test-executed example query runs. The row
  says how many returned rows and names the ones that returned none: a
  query over a view that holds nothing for these sessions has shown
  nothing. Over the Claude Code fixtures, which call every tool a view
  reads, an example that returns no row makes the row ``not-run``.
* ``invariants``: steps, tokens, tool calls, tool results and the session
  row agree between each stored trajectory and its rows, in their counts and
  in their values: every message, model name, tool name, call id and text
  result, compared as digests so no session text reaches the report.

Then the engine on its own, with no transcript and none of this repository's
conversion: trajectories the reference implementation (harbor) writes at the
newest schema version it writes go through the corpus writer and the same
lake and query path, as ``reference-load`` and ``reference-query``.

A check that could not look is ``not-run`` with the reason: a set where
nothing converted, a machine without DuckDB's ``ducklake`` extension on an
offline run, a registration that stopped before the examples could run.

Every file this leg writes is under its scratch directory, DuckDB's spill
files included. It passes every root explicitly, so nothing resolves to
``~/.atif-sql``.
"""

from __future__ import annotations

import contextlib
import json
import tempfile
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

import duckdb

from atif_conformance.engine import invariants, reference
from atif_conformance.engine.corpus import (
    DocumentConverter,
    differing_keys,
    failure_of,
    link_source_root,
    materialize_corpus,
    session_id_of,
    stored_trajectory,
    write_documents,
)
from atif_conformance.engine.lake import LakeLoad, load_lake
from atif_conformance.engine.surface import (
    NEEDS_TEXT_INDEX,
    SurfaceError,
    analytics_example_count,
    catalog_problems,
    core_examples,
    core_views,
    fixture_populated,
    open_surface,
    run_examples,
)
from atif_conformance.evidence import clipped, raised, session_errors_withheld
from atif_conformance.model import FixHere, Leg, Point, Result, Status
from atif_conformance.sources.fixtures import FIXTURE_ROOTS, NAME as FIXTURES_SOURCE
from atif_converter.domain.agents import AgentSource
from atif_duck.domain.catalog import MACRO_NAMES
from atif_duck.infrastructure.lake import LakeLayout, corpus_session_ids

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping, Sequence
    from pathlib import Path

    from atif_conformance.conversion import Conversion
    from atif_conformance.engine.reference import ReferenceSet
    from atif_conformance.model import LegContext, SessionSet

NAME: Final = "engine"

MATERIALIZE: Final = "materialize"
LAKE: Final = "lake"
VIEWS_BIND: Final = "views-bind"
EXAMPLES: Final = "examples"
INVARIANTS: Final = "invariants"
REFERENCE_LOAD: Final = "reference-load"
REFERENCE_QUERY: Final = "reference-query"

_DUCK: Final = "packages/atif-duck/src/atif_duck"
_COMPAT: Final = f"{_DUCK}/domain/compat.py"
_REGISTRY: Final = f"{_DUCK}/infrastructure/registry.py"

_CLAUDE_FIXTURES: Final = FIXTURE_ROOTS[AgentSource.CLAUDE_CODE]

_FIX_MATERIALIZE: Final = (
    FixHere(
        "packages/atif-cli/src/atif_cli/converter_adapter.py",
        "RealConverter.convert",
        "hand the corpus what the converter wrote; a validation failure the evidence quotes is "
        "fixed in the agent's `*_conversion.py`",
    ),
    FixHere(
        "packages/atif-corpus/src/atif_corpus/application/materialize.py",
        "_write_session",
        "or make the pass store the session; the evidence quotes the pass's own reason",
    ),
)
_FIX_DISCOVERY: Final = (
    FixHere(
        "packages/atif-corpus/src/atif_corpus/domain/source_layout.py",
        "SourceLayout.is_transcript, SourceLayout.session_id",
        "teach the corpus's discovery the file name: the converter reads this session and "
        "`materialize` never lists it",
    ),
    FixHere(
        "packages/atif-corpus/src/atif_corpus/infrastructure/scanner.py",
        "_transcripts",
        "and the scan that lists a transcript directory",
    ),
)
_FIX_LAKE: Final = (
    FixHere(
        f"{_DUCK}/infrastructure/columnar.py",
        "ColumnarArtifactProducer",
        "type the member the error names: the producer types every member of an ATIF v1 "
        "session on its way to the lake (the column expressions are in "
        "infrastructure/projections.py and the file schemas in domain/columnar.py)",
    ),
    FixHere(
        f"{_DUCK}/infrastructure/atif_documents.py",
        "records_from_v1",
        "or the v1 ingestion path, when the ATIF SDK refuses the trajectory or a spine table "
        "differs: the rows are built in domain/spine_rows.py and typed in "
        "infrastructure/spine_stage.py",
    ),
    FixHere(
        f"{_DUCK}/domain/lake.py",
        "LAKE_TABLES",
        "or the lake table that takes the rows; `atif-sql lake verify` over a corpus shows the "
        "same difference",
    ),
)
_FIX_REFERENCE_LOAD: Final = (
    *_FIX_LAKE,
    FixHere(
        f"{_DUCK}/domain/raw_readers.py",
        None,
        "or the raw reader shape, when the document carries a member the reader has no column for",
    ),
)
_FIX_REFERENCE_SCRIPT: Final = FixHere(
    reference.SCRIPT_FILE,
    "full_document",
    "write the reference trajectories the way that release's models accept, and set every "
    "field they declare; then decide in domain/compat.py (and, for the per-session path, "
    "infrastructure/projections.py) whether a column carries a new field",
)
_FIX_CATALOG: Final = FixHere(
    f"{_DUCK}/domain/catalog.py",
    "VIEW_SCHEMA",
    "or the catalog entry (`VIEW_SCHEMA`, `MACRO_SIGNATURES`), when the object is right and the "
    "catalog is behind",
)
_FIX_EXEMPLARS: Final = FixHere(
    f"{_DUCK}/domain/examples.py",
    "ARG_EXEMPLARS",
    "or the exemplar argument, when the macro's signature moved",
)
_FIX_ATTACH: Final = FixHere(
    f"{_DUCK}/infrastructure/lake.py",
    "attach_lake_for_query",
    "make a lake the writers just built attach for a query",
)
_FIX_BY_KIND: Final[dict[str, FixHere]] = {
    invariants.STEPS: FixHere(
        _COMPAT,
        "STEP_COLUMNS",
        "the expression that reads the spine column the fact is taken from (`message` from "
        "`content_text`, `model_name` from `model`, the token columns from `metrics`); the "
        "per-session path reads the same members in infrastructure/projections.py "
        "(`step_columns`)",
    ),
    invariants.TOOL_CALLS: FixHere(
        _COMPAT,
        "TOOL_CALL_COLUMNS",
        "and which actions are tool calls (`TOOL_CALL_FILTER`); a step's actions become rows "
        "in domain/spine_rows.py",
    ),
    invariants.TOOL_RESULTS: FixHere(
        _COMPAT,
        "TOOL_RESULT_COLUMNS",
        "and which actions hold a result (`TOOL_RESULT_FILTER`)",
    ),
    invariants.SESSION: FixHere(
        _REGISTRY,
        "register_views",
        "the `sessions` view, and the session row domain/compat.py reads from the session's "
        "root trajectory",
    ),
}
_FIX_BY_KIND[invariants.TOKENS] = _FIX_BY_KIND[invariants.STEPS]

#: The catalog objects ``register_authorship`` creates.
_AUTHORSHIP_OBJECTS: Final = frozenset(
    {"user_steps", "human_turns", "session_outcomes", "step_author"}
)

#: How many places to edit one row lists.
_FIX_LIMIT: Final = 6


def _created_in(name: str | None) -> FixHere:
    """Where the registry creates a catalog object."""
    change = f"the statement that creates `{name}`" if name else "the statement the error quotes"
    if name in _AUTHORSHIP_OBJECTS:
        return FixHere(f"{_DUCK}/infrastructure/authorship.py", "register_authorship", change)
    if name == "message_embeddings":
        return FixHere(_REGISTRY, "register_vss", change)
    if name == "search_text":
        return FixHere(f"{_DUCK}/infrastructure/text_search.py", "register_search_text", change)
    if name in MACRO_NAMES:
        return FixHere(_REGISTRY, "register_macros", change)
    return FixHere(_REGISTRY, "register_views", change)


def _unique(fixes: Sequence[FixHere]) -> tuple[FixHere, ...]:
    """``fixes`` with one entry per file and place, in order, bounded."""
    seen: dict[tuple[str, str | None], FixHere] = {}
    for fix in fixes:
        seen.setdefault((fix.file, fix.where), fix)
    return tuple(seen.values())[:_FIX_LIMIT]


@dataclass(slots=True)
class _Finding:
    """What one check came to, before it is a row: a status, its evidence, where to fix it."""

    status: Status = Status.PASS
    evidence: list[str] = field(default_factory=list[str])
    fixes: list[FixHere] = field(default_factory=list[FixHere])

    def drift(self, lines: Sequence[str], fixes: Sequence[FixHere]) -> None:
        """Record findings that something in the repository has to change for."""
        self.status = Status.DRIFT
        self.evidence.extend(lines)
        self.fixes.extend(fixes)

    def row(self, check: str, version: str | None, source: str | None) -> Result:
        return Result(
            Point.ENGINE,
            version,
            check,
            self.status,
            tuple(self.evidence),
            _unique(self.fixes) if self.status is Status.DRIFT else (),
            source,
        )


def _not_run(reason: str) -> _Finding:
    return _Finding(Status.NOT_RUN, [reason])


def _schema_key(schema_version: str) -> tuple[int, ...]:
    digits = schema_version.rpartition("v")[2].split(".")
    return tuple(int(part) for part in digits if part.isdigit())


def _schema_version(trajectories: Mapping[str, Mapping[str, Any]]) -> str | None:
    """The newest ATIF schema version among ``trajectories``."""
    versions = {
        version
        for trajectory in trajectories.values()
        if isinstance(version := trajectory.get("schema_version"), str)
    }
    return max(versions, key=_schema_key) if versions else None


@contextlib.contextmanager
def _temporary_files_under(directory: Path) -> Generator[None]:
    """Make ``tempfile`` create under ``directory`` meanwhile: the lake writers spill there."""
    directory.mkdir(parents=True, exist_ok=True)
    previous = tempfile.tempdir
    tempfile.tempdir = str(directory)
    try:
        yield
    finally:
        tempfile.tempdir = previous


@dataclass(slots=True)
class _Queried:
    """The three checks made over one queryable lake."""

    bind: _Finding
    examples: _Finding
    invariants: _Finding


def _examples_finding(
    connection: duckdb.DuckDBPyConnection,
    must_populate: frozenset[str],
    no_text_index: str | None = None,
) -> _Finding:
    """Run the examples; ``must_populate`` are the objects that have to return rows here.

    ``no_text_index`` is why the lake holds no text index, when it holds
    none: the examples that read it are then left out and counted.
    """
    finding = _Finding()
    outcome = run_examples(
        connection, without=NEEDS_TEXT_INDEX if no_text_index is not None else frozenset()
    )
    if outcome.failures:
        finding.drift(
            clipped([message for _name, message in outcome.failures]),
            [*(_created_in(name) for name, _message in outcome.failures), _FIX_EXEMPLARS],
        )
        return finding
    unexpected = sorted(set(outcome.empty) & must_populate)
    if unexpected:
        finding.status = Status.NOT_RUN
        finding.evidence.append(
            f"{len(unexpected)} example(s) returned no row over sessions that hold what they "
            f"read: {', '.join(f'`{name}`' for name in unexpected)}. Either the view no "
            f"longer reads it (the statement that creates it is in {_REGISTRY}) or no "
            f"fixture session exercises it (add one under {_CLAUDE_FIXTURES})"
        )
    said = (
        f"{outcome.ran} derived example(s) ran and {outcome.ran - len(outcome.empty)} returned rows"
    )
    if outcome.empty:
        said += (
            f"; {len(outcome.empty)} returned none, so they say nothing about these "
            f"sessions: {', '.join(f'`{name}`' for name in outcome.empty)}"
        )
    finding.evidence.append(
        f"{said}; {analytics_example_count()} more read the analyze pipelines' output, which "
        "no session produces, and are not part of this check"
    )
    if outcome.left_out:
        finding.evidence.append(
            f"{len(outcome.left_out)} example(s) read the text index and were not run "
            f"({', '.join(f'`{name}`' for name in outcome.left_out)}): {no_text_index}"
        )
    return finding


def _query(
    load: LakeLoad,
    corpus_root: Path,
    trajectories: Mapping[str, Mapping[str, Any]],
    names: Mapping[str, str],
    temp_directory: Path,
    must_populate: frozenset[str] = frozenset(),
) -> _Queried:
    """Bind the catalog, run the examples and compare the facts, over ``load``'s lake.

    ``names`` maps a session id to how evidence names that session, and
    ``must_populate`` are the objects whose example has to return rows.
    """
    if not load.queryable:
        why = f"no lake to read: {load.unavailable or load.error}"
        return _Queried(_not_run(why), _not_run(why), _not_run(why))
    try:
        connection = open_surface(load.layout, corpus_root, temp_directory=temp_directory)
    except SurfaceError as exc:
        bind = _Finding()
        fixes = [_FIX_ATTACH] if exc.created is None else [_created_in(exc.created), _FIX_CATALOG]
        bind.drift([str(exc)], fixes)
        why = "the views and macros did not register; see `views-bind`"
        return _Queried(bind, _not_run(why), _not_run(why))
    try:
        bind = _Finding()
        problems = catalog_problems(connection)
        if problems:
            bind.drift(
                clipped([message for _name, message in problems]),
                [*(_created_in(name) for name, _message in problems), _FIX_CATALOG],
            )
        else:
            bind.evidence.append(
                f"{len(core_views())} view(s) have the columns the catalog declares and "
                f"{len(MACRO_NAMES)} macro(s) are registered, over the lake"
            )
        examples = _examples_finding(connection, must_populate, load.text_index)
        facts = _Finding()
        try:
            found = invariants.disagreements(connection, trajectories)
        except duckdb.Error as exc:
            facts = _not_run(f"the views the facts are read from do not answer: {raised(exc)}")
            found = []
        if found:
            facts.drift(
                clipped(
                    [
                        f"{names.get(item.session_id, item.session_id)}: {item.message}"
                        for item in found
                    ]
                ),
                [_FIX_BY_KIND[item.kind] for item in found],
            )
        elif facts.status is Status.PASS:
            facts.evidence.append(
                f"{len(trajectories)} session(s): the counts of steps, tool calls and tool "
                "results, the token sums, and the values of every message, model name, tool "
                "name, call id and text result (compared as digests), with the failed flags, "
                "exit codes, agent, version, model and cost, agree between each trajectory "
                "and its rows"
            )
            left_out = invariants.uncompared(trajectories)
            if left_out:
                facts.evidence.append(
                    f"{left_out} session(s) hold a string Python and DuckDB encode differently "
                    "(a NUL or an unpaired surrogate); their digests were not compared, their "
                    "counts were"
                )
    finally:
        connection.close()
    return _Queried(bind, examples, facts)


def _written_since_listed(session: Path, session_set: SessionSet) -> bool:
    """Whether a session's file, or one of its side files, changed after the set was collected."""
    side_prefix = str(session.with_suffix("")) + "/"
    for transcript in session_set.files:
        if transcript.path != session and not str(transcript.path).startswith(side_prefix):
            continue
        try:
            status = transcript.path.stat()
        except OSError:
            return True
        if status.st_size != transcript.size or status.st_mtime != transcript.mtime:
            return True
    return False


@dataclass(slots=True)
class _Corpus:
    """A set's temporary corpus, read back: the finding, and what the later checks compare."""

    finding: _Finding
    trajectories: dict[str, dict[str, Any]] = field(default_factory=dict[str, dict[str, Any]])
    names: dict[str, str] = field(default_factory=dict[str, str])


def _converted_document(conversion: Conversion) -> dict[str, Any] | None:
    if conversion.trajectory_path is None:
        return None
    document = json.loads(conversion.trajectory_path.read_text(encoding="utf-8"))
    return document if isinstance(document, dict) else None


def _expected_sessions(
    conversions: Sequence[Conversion], agent: AgentSource
) -> tuple[dict[str, Conversion], int]:
    """The conversions a pass has to store, by corpus session id, and how many were left out.

    Left out: session files that share a session id with another file of the
    set (a corpus holds one of them, and which one is not this check's to
    say).
    """
    by_id: dict[str, list[Conversion]] = {}
    for conversion in conversions:
        session_id = session_id_of(conversion.session, agent)
        if conversion.trajectory_path is not None and session_id is not None:
            by_id.setdefault(session_id, []).append(conversion)
    expected = {session_id: found[0] for session_id, found in by_id.items() if len(found) == 1}
    return expected, sum(len(found) for found in by_id.values() if len(found) > 1)


def _undiscovered(conversions: Sequence[Conversion], agent: AgentSource) -> list[Conversion]:
    """The sessions that convert and whose file name the corpus's layout gives no session id.

    ``materialize`` finds sessions by name, so such a session is never listed:
    it is missing from every corpus with no failure recorded anywhere. A new
    on-disk form (a new suffix, a new naming scheme) that one reader was
    taught and the corpus was not looks exactly like this.
    """
    return [
        conversion
        for conversion in conversions
        if conversion.trajectory_path is not None
        and session_id_of(conversion.session, agent) is None
    ]


def _materialize(
    context: LegContext, session_set: SessionSet, base: Path, lake: LakeLayout
) -> _Corpus:
    """Put a session set through the ``materialize`` use case and read the corpus back."""
    conversions = context.conversions(session_set)
    expected, shared = _expected_sessions(conversions, session_set.agent)
    converted_count = sum(1 for entry in conversions if entry.trajectory_path is not None)
    if not converted_count:
        return _Corpus(
            _not_run(
                f"none of the set's {len(conversions)} session(s) converted, so there is "
                "nothing to load"
            )
        )
    try:
        source_root = link_source_root(session_set, base / "source")
    except OSError as exc:
        return _Corpus(_not_run(f"the source root could not be built: {raised(exc)}"))
    corpus_root = base / session_set.agent.value
    finding = _Finding()
    try:
        report = materialize_corpus(
            source_root=source_root, corpus_root=corpus_root, agent=session_set.agent, lake=lake
        )
    except Exception as exc:  # noqa: BLE001 - a pass that raised over convertible sessions is the finding
        finding.drift([f"the materialize pass raised {raised(exc)}"], _FIX_MATERIALIZE)
        return _Corpus(finding)
    corpus = _Corpus(finding)
    for session_id in corpus_session_ids(corpus_root):
        stored = stored_trajectory(corpus_root, session_id)
        if stored is not None:
            corpus.trajectories[session_id] = stored
    missing: list[str] = []
    altered: list[str] = []
    moved = 0
    for session_id, conversion in expected.items():
        shown = context.shown(conversion.session)
        corpus.names[session_id] = shown
        stored = corpus.trajectories.get(session_id)
        converted = _converted_document(conversion)
        if stored is not None and stored == converted:
            continue
        if _written_since_listed(conversion.session, session_set):
            moved += 1
        elif stored is None:
            missing.append(f"{shown} is not in the corpus: {failure_of(report, session_id)}")
        else:
            keys = ", ".join(f"`{key}`" for key in differing_keys(stored, converted or {}))
            altered.append(
                f"{shown}: the stored trajectory is not the converter's output; they differ "
                f"under {keys}"
            )
    unlisted = [
        f"{context.shown(conversion.session)} converts, and the corpus's source layout reads no "
        "session id from its file name, so `materialize` never lists it"
        for conversion in _undiscovered(conversions, session_set.agent)
    ]
    if unlisted:
        finding.drift(clipped(unlisted), _FIX_DISCOVERY)
    if missing or altered:
        finding.drift(clipped(missing) + clipped(altered), _FIX_MATERIALIZE)
    if not (unlisted or missing or altered):
        finding.evidence.append(
            f"{len(expected) - moved} of {len(conversions)} session(s) are in a temporary "
            "corpus, each stored trajectory equal to the converter's output"
        )
    notes = (
        (len(conversions) - converted_count, "did not convert; the convert leg reports why"),
        (shared, "share a session id with another file of the set and were compared with nothing"),
        (moved, "were written to while the run read them and were compared with nothing"),
    )
    finding.evidence.extend(f"{count} session(s) {what}" for count, what in notes if count)
    return corpus


def _lake_finding(load: LakeLoad) -> _Finding:
    if load.unavailable is not None:
        return _not_run(load.unavailable)
    finding = _Finding()
    if load.error is not None:
        finding.drift([f"the lake did not load: {load.error}"], _FIX_LAKE)
    elif load.differences:
        finding.drift(clipped(list(load.differences)), _FIX_LAKE)
    else:
        finding.evidence.extend(load.facts)
        finding.evidence.append("`lake verify` found no difference after either")
    return finding


def _session_set_findings(
    context: LegContext, session_set: SessionSet, base: Path, temp_directory: Path
) -> tuple[dict[str, _Finding], dict[str, dict[str, Any]]]:
    """The five checks over one session set, and the trajectories its corpus stores."""
    layout = LakeLayout(base / "lake")
    corpus = _materialize(context, session_set, base, layout)
    findings = {MATERIALIZE: corpus.finding}
    if not corpus.trajectories:
        why = "nothing is in the corpus to load; see `materialize`"
        findings.update(dict.fromkeys((LAKE, VIEWS_BIND, EXAMPLES, INVARIANTS), _not_run(why)))
        return findings, corpus.trajectories
    corpus_root = base / session_set.agent.value
    load = load_lake(
        corpus_root, session_set.agent.value, layout, install=not context.options.offline
    )
    covered = session_set.source == FIXTURES_SOURCE and session_set.agent is AgentSource.CLAUDE_CODE
    queried = _query(
        load,
        corpus_root,
        corpus.trajectories,
        corpus.names,
        temp_directory,
        fixture_populated() if covered else frozenset(),
    )
    findings.update(
        {
            LAKE: _lake_finding(load),
            VIEWS_BIND: queried.bind,
            EXAMPLES: queried.examples,
            INVARIANTS: queried.invariants,
        }
    )
    return findings, corpus.trajectories


def _session_rows(context: LegContext, workdir: Path, temp_directory: Path) -> list[Result]:
    """One row per check and session source; each agent's set is a labeled part of it.

    A row is identified by its point, check and source, and every row of this
    leg is at the engine point, so the two agents of one source share a row.
    """
    by_source: dict[str, list[tuple[str, dict[str, _Finding]]]] = {}
    stored: dict[str, dict[str, dict[str, Any]]] = {}
    for session_set in context.session_sets:
        base = workdir / session_set.source / session_set.agent.value
        with session_errors_withheld(context.withholds_errors(session_set)):
            findings, trajectories = _session_set_findings(
                context, session_set, base, temp_directory
            )
        by_source.setdefault(session_set.source, []).append((session_set.agent.value, findings))
        stored.setdefault(session_set.source, {}).update(trajectories)
    return [
        _merged([(agent, findings[check]) for agent, findings in parts]).row(
            check, _schema_version(stored[source]), source
        )
        for source, parts in by_source.items()
        for check in (MATERIALIZE, LAKE, VIEWS_BIND, EXAMPLES, INVARIANTS)
    ]


def _reference_written(reference_set: ReferenceSet) -> _Finding:
    """What a release's own models said about the reference trajectories."""
    release = f"harbor {reference_set.harbor_version}"
    finding = _Finding()
    if reference_set.rejected:
        finding.drift(
            [
                f"{release}'s models refuse a reference trajectory: {line}"
                for line in reference_set.rejected
            ],
            [_FIX_REFERENCE_SCRIPT],
        )
    if reference_set.unset_fields:
        finding.drift(
            [
                f"{release}'s models declare {len(reference_set.unset_fields)} field(s) no "
                "reference trajectory sets, so loading them says nothing about: "
                + ", ".join(reference_set.unset_fields)
            ],
            [_FIX_REFERENCE_SCRIPT],
        )
    if not reference_set.trajectories and finding.status is Status.PASS:
        finding.drift([f"{release} wrote no reference trajectory"], [_FIX_REFERENCE_SCRIPT])
    return finding


def _reference_lake(
    reference_set: ReferenceSet, base: Path, finding: _Finding, *, install: bool
) -> LakeLoad | None:
    """Store a release's trajectories with the corpus writer and load them; add to ``finding``."""
    documents = reference_set.trajectories
    corpus_root = base / "reference"
    layout = LakeLayout(base / "lake")
    try:
        report = materialize_corpus(
            source_root=write_documents(documents, base / "source"),
            corpus_root=corpus_root,
            agent=AgentSource.CLAUDE_CODE,
            lake=layout,
            converter=DocumentConverter(),
            harbor_version=reference_set.harbor_version or "unknown",
        )
    except Exception as exc:  # noqa: BLE001 - a corpus writer that raised on valid ATIF is the finding
        finding.drift([f"the corpus writer raised {raised(exc)}"], _FIX_REFERENCE_LOAD)
        return None
    unstored = [
        f"reference trajectory {session_id} is not in the corpus as written: "
        f"{failure_of(report, session_id)}"
        for session_id, document in documents.items()
        if stored_trajectory(corpus_root, session_id) != document
    ]
    if unstored:
        finding.drift(unstored, _FIX_REFERENCE_LOAD)
        return None
    load = load_lake(corpus_root, AgentSource.CLAUDE_CODE.value, layout, install=install)
    if load.unavailable is not None:
        if finding.status is Status.PASS:
            finding.status = Status.NOT_RUN
            finding.evidence.append(load.unavailable)
        else:
            finding.evidence.append(f"and the lake was not tried: {load.unavailable}")
        return None
    if load.error is not None:
        finding.drift([f"the lake did not load: {load.error}"], _FIX_REFERENCE_LOAD)
    elif load.differences:
        finding.drift(clipped(list(load.differences)), _FIX_REFERENCE_LOAD)
    elif finding.status is Status.PASS:
        finding.evidence.append(
            f"{len(documents)} trajectory(ies) at {reference_set.schema_version} written by "
            f"harbor {reference_set.harbor_version} went through the corpus writer and both "
            "lake writers; `lake verify` found no difference"
        )
    return load


def _reference_load(
    reference_set: ReferenceSet, base: Path, *, install: bool
) -> tuple[_Finding, LakeLoad | None]:
    """Put one release's reference trajectories through the corpus writer and the lake."""
    if reference_set.unavailable is not None:
        return _not_run(reference_set.unavailable), None
    finding = _reference_written(reference_set)
    if not reference_set.trajectories:
        return finding, None
    return finding, _reference_lake(reference_set, base, finding, install=install)


def _reference_query(
    reference_set: ReferenceSet, load: LakeLoad | None, base: Path, temp_directory: Path
) -> _Finding:
    """Bind, run the examples and compare the facts over one release's reference lake."""
    if load is None:
        return _not_run("no reference trajectory was loaded; see `reference-load`")
    documents = reference_set.trajectories
    queried = _query(load, base / "reference", documents, {}, temp_directory)
    parts = (queried.bind, queried.examples, queried.invariants)
    merged = _Finding()
    for part in parts:
        if part.status is Status.DRIFT:
            merged.drift(part.evidence, part.fixes)
    if merged.status is Status.PASS:
        not_run = [part for part in parts if part.status is Status.NOT_RUN]
        if not_run:
            return not_run[0]
        merged.evidence.append(
            f"over {len(documents)} trajectory(ies) written by harbor "
            f"{reference_set.harbor_version}: every core view and macro binds, "
            f"{len(core_examples())} example(s) run, and the facts agree with the documents"
        )
    return merged


def _merged(findings: Sequence[tuple[str, _Finding]]) -> _Finding:
    """One finding for a row several releases contribute to: drift wins, then not-run.

    A release whose part came out better than the row is still named, in one
    line, so the row says what every release did.
    """
    merged = _Finding()
    statuses = {finding.status for _label, finding in findings}
    if Status.DRIFT in statuses:
        merged.status = Status.DRIFT
    elif Status.NOT_RUN in statuses:
        merged.status = Status.NOT_RUN
    for label, finding in findings:
        if finding.status is merged.status:
            merged.evidence.extend(f"{label}: {line}" for line in finding.evidence)
        elif finding.status is Status.NOT_RUN:
            merged.evidence.extend(f"{label}: not run: {line}" for line in finding.evidence)
        else:
            merged.evidence.append(f"{label}: passed")
        merged.fixes.extend(finding.fixes)
    return merged


def _reference_rows(context: LegContext, base: Path, temp_directory: Path) -> list[Result]:
    loads: list[tuple[str, _Finding]] = []
    queries: list[tuple[str, _Finding]] = []
    loaded: dict[str, Mapping[str, Any]] = {}
    for index, reference_set in enumerate(reference.reference_sets(context.options)):
        directory = base / f"{index:02d}"
        finding, load = _reference_load(
            reference_set, directory, install=not context.options.offline
        )
        loads.append((reference_set.label, finding))
        queries.append(
            (reference_set.label, _reference_query(reference_set, load, directory, temp_directory))
        )
        if load is not None:
            loaded.update(reference_set.trajectories)
    if not loads:
        nothing = ("no harbor release", _not_run("no reference trajectory was asked for"))
        loads, queries = [nothing], [nothing]
    version = _schema_version(loaded)
    return [
        _merged(loads).row(REFERENCE_LOAD, version, None),
        _merged(queries).row(REFERENCE_QUERY, version, None),
    ]


def _run(context: LegContext) -> list[Result]:
    workdir = context.scratch(NAME)
    temp_directory = workdir / "tmp"
    with _temporary_files_under(temp_directory):
        return [
            *_session_rows(context, workdir, temp_directory),
            *_reference_rows(context, workdir / "reference", temp_directory),
        ]


LEG: Final = Leg(
    name=NAME,
    summary="ATIF into a temporary corpus and lake; views, macros, example queries, invariants",
    points=(Point.ENGINE,),
    run=_run,
    offline=True,
)

__all__ = [
    "EXAMPLES",
    "INVARIANTS",
    "LAKE",
    "LEG",
    "MATERIALIZE",
    "NAME",
    "REFERENCE_LOAD",
    "REFERENCE_QUERY",
    "VIEWS_BIND",
]

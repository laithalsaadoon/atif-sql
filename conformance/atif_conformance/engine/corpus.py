# SPDX-License-Identifier: Apache-2.0

"""A temporary corpus for one set of sessions, written by the ``materialize`` use case.

THE SOURCE ROOT. A session set can be a selection out of a large directory
(the newest sessions of a developer's own folder), and ``materialize`` takes
a whole root. So the pass runs over a root built for it: one symbolic link
per session file, and one per session's side directory, laid out the way the
agent lays its sessions out. Nothing is copied, and the directory the links
point into is never written to. The side directory is linked whole, not file
by file, because a conversion reads more than transcripts from it (the
``agent-*.meta.json`` sidecars).

THE PASS is :func:`atif_corpus.application.materialize.materialize` with the
adapters ``atif-sql materialize`` gives it: the real converter behind the
converter port, the agent's source layout, the converter schema version, and
the DuckLake session sink. The arguments are a twin of the ones in
``atif_cli.app.materialize``; the command itself can't be called here,
because it resolves its lake root from the environment and this tool passes
every root explicitly.

WHAT LANDED is read back from the corpus: which sessions have a directory
and a stored document, and whether each stored document is the one the
converter wrote for that session, record for record
(:func:`differing_records`).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast

from atif_cli.converter_adapter import RealConverter
from atif_conformance.conversion import document_records, read_document
from atif_conformance.evidence import quoted
from atif_converter.domain.atif import UPSTREAM_VERSION
from atif_converter.domain.schema_version import CONVERTER_SCHEMA_VERSION
from atif_corpus.application.materialize import materialize
from atif_corpus.domain.agents import AgentSource as CorpusAgentSource
from atif_corpus.domain.ports import ConversionOutput
from atif_corpus.domain.source_layout import layout_for
from atif_duck.domain.artifacts import TRAJECTORY_ATIF_JSONL, TRAJECTORY_JSON
from atif_duck.infrastructure.lake import DuckLakeSessionSink
from atif_duck.infrastructure.stored_artifacts import read_bytes, stored_artifact

if TYPE_CHECKING:
    from collections.abc import Mapping

    from atif_conformance.model import SessionSet
    from atif_converter.domain.agents import AgentSource
    from atif_corpus.application.materialize import MaterializationReport
    from atif_corpus.domain.ports import ConverterPort
    from atif_duck.infrastructure.lake import LakeLayout

#: What ``meta.json`` records as the converting release: these corpora are the tool's own.
CONVERTER_LABEL: Final = "conformance"

#: The directory a session file is placed under when its own place under the
#: set's root is not the agent's layout (a root that is one project directory).
_PLACEHOLDER_DIRECTORY: Final = "sessions"


def session_id_of(session: Path, agent: AgentSource) -> str | None:
    """The corpus session id a session file gets, or ``None`` when its name carries none."""
    return layout_for(CorpusAgentSource(agent.value)).session_id(session.name)


def _placement(session: Path, root: Path, depth: int) -> tuple[str, ...]:
    """Where a session file goes under the built root: ``depth`` directories, then its name."""
    try:
        parts = session.relative_to(root).parts
    except ValueError:
        parts = ()
    if len(parts) == depth + 1:
        return parts
    return (*(_PLACEHOLDER_DIRECTORY for _ in range(depth)), session.name)


def link_source_root(session_set: SessionSet, destination: Path) -> Path:
    """Build a source root at ``destination`` holding exactly the set's sessions, as links.

    A second session that maps to a place already taken raises
    ``FileExistsError``: one of the two would otherwise go unchecked.
    """
    layout = layout_for(CorpusAgentSource(session_set.agent.value))
    for session in session_set.sessions:
        source = session.absolute()
        target = destination.joinpath(
            *_placement(source, session_set.root.absolute(), layout.transcript_depth)
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(source)
        side_directory = source.with_suffix("")
        if layout.has_side_files and side_directory.is_dir():
            target.with_suffix("").symlink_to(side_directory, target_is_directory=True)
    return destination


def _now_iso() -> str:
    return datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def materialize_corpus(
    *,
    source_root: Path,
    corpus_root: Path,
    agent: AgentSource,
    lake: LakeLayout,
    converter: ConverterPort | None = None,
    harbor_version: str = UPSTREAM_VERSION,
) -> MaterializationReport:
    """One ``materialize`` pass from ``source_root`` into ``corpus_root``, in this process.

    Every session is taken whatever its age (no quiescence wait): the pass
    runs over links made a moment ago. ``converter`` replaces the real
    converter for a corpus of documents nobody converted.
    """
    return materialize(
        source_root=source_root,
        corpus_root=corpus_root,
        converter=converter if converter is not None else RealConverter(agent=agent),
        source_layout=layout_for(CorpusAgentSource(agent.value)),
        materialized_at=_now_iso(),
        harbor_version=harbor_version,
        converter_version=CONVERTER_LABEL,
        converter_schema=CONVERTER_SCHEMA_VERSION,
        quiesce_seconds=0,
        workers=1,
        session_sink=DuckLakeSessionSink(lake),
    )


def stored_document(corpus_root: Path, session_id: str) -> bytes | None:
    """The bytes of the document a corpus stores for a session, or ``None`` when it stores none."""
    session_dir = corpus_root / "sessions" / session_id
    stored = stored_artifact(session_dir, TRAJECTORY_ATIF_JSONL) or stored_artifact(
        session_dir, TRAJECTORY_JSON
    )
    return None if stored is None else read_bytes(stored)


def stored_trajectory(corpus_root: Path, session_id: str) -> dict[str, Any] | None:
    """What a corpus stores for a session, as the object the checks read, or ``None`` when it stores nothing.

    The stored document is the session's ATIF v2 trajectories document, read
    as :func:`atif_conformance.conversion.read_document` reads one, holding
    the steps the step-level views list: the views are what the checks hold
    it against. A document that arrived as an ATIF v1 trajectory is that
    trajectory.
    """
    data = stored_document(corpus_root, session_id)
    return None if data is None else read_document(data, listed=True)


class DocumentConverter:
    """A converter port that converts nothing: each source file already is an ATIF document.

    It hands the document to the corpus writer as it is, with an empty loss
    report and no edges or events, so the corpus holds ATIF that no
    transcript and no conversion of this repository stands behind. The loader
    recognizes a document by its first line, so an ATIF v1 trajectory stored
    this way is read through the v1 ingestion path.
    """

    def convert(self, session_jsonl: Path, *, archive_dir: Path | None = None) -> ConversionOutput:
        """The document in ``session_jsonl`` as the artifacts of one session."""
        del archive_dir
        data = session_jsonl.read_bytes()
        if not isinstance(json.loads(data), dict):
            msg = f"{session_jsonl.name} does not hold one JSON object"
            raise TypeError(msg)
        return ConversionOutput(trajectory_document=data, loss_report_dict={}, edges_lines=[])


def write_documents(documents: Mapping[str, Mapping[str, Any]], source_root: Path) -> Path:
    """Write each ATIF document as a one-line source file named after its session id."""
    directory = source_root / _PLACEHOLDER_DIRECTORY
    directory.mkdir(parents=True, exist_ok=True)
    for session_id, document in documents.items():
        (directory / f"{session_id}.jsonl").write_text(
            json.dumps(document) + "\n", encoding="utf-8"
        )
    return source_root


def differing_keys(stored: Mapping[str, Any], expected: Mapping[str, Any]) -> list[str]:
    """The top-level keys under which two trajectories differ, sorted."""
    return sorted(key for key in {*stored, *expected} if stored.get(key) != expected.get(key))


def _object(value: object) -> dict[str, Any] | None:
    return cast("dict[str, Any]", value) if isinstance(value, dict) else None


def _record_kind(record: dict[str, Any] | None) -> str:
    kind = record.get("type") if record is not None else None
    return kind if isinstance(kind, str) else "untyped"


def _record_difference(number: int, stored: object, expected: object) -> str:
    """Where one record differs from the one expected in its place, without a value of either."""
    ours, theirs = _object(stored), _object(expected)
    kind = _record_kind(theirs)
    if ours is None or theirs is None or _record_kind(ours) != kind:
        return f"record {number} is a `{_record_kind(ours)}` record and the converter's a `{kind}`"
    body, wanted = _object(ours.get(kind)), _object(theirs.get(kind))
    if body is not None and wanted is not None and body != wanted:
        members = [f"{kind}.{member}" for member in differing_keys(body, wanted)]
    else:
        members = differing_keys(ours, theirs)
    return f"record {number} (`{kind}`) under " + ", ".join(f"`{member}`" for member in members)


def differing_records(stored: bytes, expected: bytes, *, limit: int = 3) -> list[str]:
    """Where a stored document differs from the one expected, or ``[]`` when they are the same.

    The documents are compared record for record, as parsed JSON, so
    everything a document holds is compared, and not only what the checks
    read. Each difference names the record by its number and type and the
    members it differs under; no value of either document is quoted. At most
    ``limit`` records are named, then how many more differ.
    """
    if stored == expected:
        return []
    ours, theirs = document_records(stored), document_records(expected)
    found = [
        _record_difference(number, mine, wanted)
        for number, (mine, wanted) in enumerate(zip(ours, theirs, strict=False), start=1)
        if mine != wanted
    ]
    listed = found[:limit]
    if len(found) > limit:
        listed.append(f"{len(found) - limit} more record(s)")
    if len(ours) != len(theirs):
        listed.append(f"{len(ours)} record(s) where the converter wrote {len(theirs)}")
    return listed or ["their bytes alone: both parse to the same records"]


def failure_of(report: MaterializationReport, session_id: str) -> str:
    """Why a pass says a session isn't in the corpus, in a few words."""
    for failure in report.failures:
        if failure.session_id == session_id:
            return f"the pass failed on it: {quoted(failure.error)}"
    if session_id in report.empty_session_ids:
        return "the pass found nothing to convert in it"
    if session_id in report.unreadable_session_ids:
        return "the pass could not read it"
    return "the pass did not plan it"


__all__ = [
    "CONVERTER_LABEL",
    "DocumentConverter",
    "differing_keys",
    "differing_records",
    "failure_of",
    "link_source_root",
    "materialize_corpus",
    "session_id_of",
    "stored_document",
    "stored_trajectory",
    "write_documents",
]

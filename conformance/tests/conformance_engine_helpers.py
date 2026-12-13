# SPDX-License-Identifier: Apache-2.0

"""Shared helpers for the engine leg's tests: runs of the leg, a loaded lake, and tampering."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb
import pytest
from conformance_helpers import CODEX_FIXTURES, make_options

from atif_conformance.engine import reference
from atif_conformance.engine.corpus import (
    link_source_root,
    materialize_corpus,
    stored_trajectory,
)
from atif_conformance.engine.lake import LakeLoad, load_lake
from atif_conformance.engine.reference import ReferenceSet
from atif_conformance.model import Options, Result, SessionSet
from atif_conformance.report import Report
from atif_conformance.runner import run
from atif_conformance.sessions import session_set_from_root
from atif_converter.domain.agents import AgentSource
from atif_duck.domain.lake import LAKE_ALIAS
from atif_duck.infrastructure import lake as lake_infrastructure
from atif_duck.infrastructure.lake import LakeLayout, corpus_session_ids
from atif_duck.infrastructure.text_index import install_lance_for_text_index

#: The checks the leg reports per session source, in row order.
SESSION_CHECKS = ("materialize", "lake", "views-bind", "examples", "invariants")
#: The checks it reports once, over reference trajectories.
REFERENCE_CHECKS = ("reference-load", "reference-query")


def ensure_ducklake() -> None:
    """Install the DuckDB extensions a lake and its text index need, as the duck suite does.

    ``ducklake`` for the lake, and ``lance`` for the text index both lake
    writers keep: without it the leg loads a lake with no index and leaves
    the examples that read one out, which the tests of that case arrange on
    purpose.
    """
    lake_infrastructure.install_ducklake_extension()
    failed = install_lance_for_text_index()
    assert failed is None, failed


def engine_options(workdir: Path, **overrides: Any) -> Options:
    """Options for an offline run of the engine leg alone over the Codex fixtures."""
    values: dict[str, Any] = {
        "sources": ("fixtures",),
        "legs": ("engine",),
        "agents": (AgentSource.CODEX,),
        "offline": True,
    }
    values.update(overrides)
    return make_options(workdir, **values)


def run_engine(workdir: Path, **overrides: Any) -> Report:
    """One run of the engine leg; see :func:`engine_options` for what it covers by default."""
    return run(engine_options(workdir, **overrides))


def by_check(report: Report, source: str | None = "fixtures") -> dict[str, Result]:
    """The report's rows of one source, keyed by check (``None``: the reference rows)."""
    return {result.check: result for result in report.results if result.source == source}


def without_reference(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the leg skip the reference trajectories, which then report ``not-run``."""
    use_reference_sets(monkeypatch, ReferenceSet("no release", unavailable="left out of this test"))


def use_reference_sets(monkeypatch: pytest.MonkeyPatch, *sets: ReferenceSet) -> None:
    """Make the leg load ``sets`` as its reference trajectories."""

    def chosen(_options: Options) -> list[ReferenceSet]:
        return list(sets)

    monkeypatch.setattr(reference, "reference_sets", chosen)


@dataclass(frozen=True, slots=True)
class LoadedLake:
    """The Codex fixtures in a temporary corpus with a lake beside it."""

    session_set: SessionSet
    corpus_root: Path
    layout: LakeLayout
    load: LakeLoad
    trajectories: dict[str, dict[str, Any]]


def load_codex_fixtures(base: Path) -> LoadedLake:
    """Materialize the Codex fixtures under ``base`` and load them into a lake there."""
    session_set = session_set_from_root(AgentSource.CODEX, "fixtures", CODEX_FIXTURES)
    assert isinstance(session_set, SessionSet)
    corpus_root = base / "codex"
    layout = LakeLayout(base / "lake")
    materialize_corpus(
        source_root=link_source_root(session_set, base / "source"),
        corpus_root=corpus_root,
        agent=AgentSource.CODEX,
        lake=layout,
    )
    load = load_lake(corpus_root, "codex", layout, install=False)
    assert load.queryable, load
    trajectories: dict[str, dict[str, Any]] = {}
    for session_id in corpus_session_ids(corpus_root):
        stored = stored_trajectory(corpus_root, session_id)
        assert stored is not None
        trajectories[session_id] = stored
    return LoadedLake(session_set, corpus_root, layout, load, trajectories)


def delete_lake_rows(layout: LakeLayout, table: str, where: str, parameters: list[Any]) -> None:
    """Delete rows from a lake table through the writer catalog and publish the reader copy."""
    connection = duckdb.connect()
    try:
        lake_infrastructure.load_ducklake(connection)
        lake_infrastructure._attach(
            connection, layout.catalog_path, layout.data_dir, read_only=False
        )
        connection.execute(f"DELETE FROM {LAKE_ALIAS}.{table} WHERE {where}", parameters)
        connection.execute(f"DETACH {LAKE_ALIAS}")
    finally:
        connection.close()
    lake_infrastructure._publish_reader_catalog(layout)

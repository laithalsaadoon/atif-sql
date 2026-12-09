# SPDX-License-Identifier: Apache-2.0

"""Load a temporary corpus into a DuckLake of its own, through both of the lake's writers.

A real lake is written two ways: ``atif-sql lake rebuild`` loads whole
corpora into a fresh lake, and every ``materialize`` pass after that hands
the sessions it published to the session sink, which replaces their rows.
:func:`load_lake` does both over one corpus and runs ``lake verify`` after
each, so a row the loader mistypes, drops or doubles shows up as a
difference between the lake and the corpus's artifacts.

THE EXTENSION. The lake needs DuckDB's ``ducklake`` extension, and DuckDB
keeps extensions in the user's extension directory, not in the project. A
run that may use the network installs it when it is missing, which is what
``atif-sql lake rebuild`` does. An offline run never downloads: without the
extension it says so, and the checks that need a lake report ``not-run``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import duckdb

from atif_conformance.engine.evidence import raised
from atif_duck.infrastructure.lake import (
    DuckLakeSessionSink,
    LakeCorpus,
    LakeLayout,
    corpus_session_ids,
    ducklake_extension_installed,
    install_ducklake_extension,
    rebuild_lake,
    verify_lake,
)

if TYPE_CHECKING:
    from pathlib import Path

    from atif_duck.infrastructure.lake import VerifyReport


@dataclass(frozen=True, slots=True)
class LakeLoad:
    """What loading one corpus into its lake came to.

    At most one of ``unavailable`` (the load could not be tried, and why) and
    ``error`` (a writer or the verifier raised) is set. ``differences`` are
    what ``lake verify`` found, one line each, and ``facts`` say what was
    loaded. The lake can be queried when neither ``unavailable`` nor ``error``
    is set, differences or not.
    """

    layout: LakeLayout
    unavailable: str | None = None
    error: str | None = None
    differences: tuple[str, ...] = ()
    facts: tuple[str, ...] = ()

    @property
    def queryable(self) -> bool:
        """Whether a lake was built and can be attached."""
        return self.unavailable is None and self.error is None


def ducklake_unavailable(*, install: bool) -> str | None:
    """Why the ``ducklake`` extension can't be loaded here, or ``None`` when it can.

    With ``install`` a missing extension is downloaded first, once.
    """
    connection = duckdb.connect()
    try:
        if ducklake_extension_installed(connection):
            return None
    finally:
        connection.close()
    if not install:
        return (
            "DuckDB's ducklake extension is not installed and an offline run doesn't download "
            "it; run `mise run conformance:engine` once with the network, or any command that "
            "builds a lake (`atif-sql lake rebuild`)"
        )
    try:
        install_ducklake_extension()
    except duckdb.Error as exc:
        return f"DuckDB's ducklake extension could not be installed: {raised(exc)}"
    return None


def _differences(stage: str, report: VerifyReport) -> list[str]:
    lines: list[str] = []
    if report.stale:
        lines.append(f"after {stage}: the lake's schema reads as stale ({', '.join(report.stale)})")
    for mismatch in report.mismatches:
        if mismatch.lake_rows == mismatch.artifact_rows:
            held = f"the same {mismatch.lake_rows} row(s) in the lake and the artifacts, with other values"
        else:
            held = f"{mismatch.lake_rows} row(s) in the lake and {mismatch.artifact_rows} in the artifacts"
        lines.append(
            f"after {stage}: `{mismatch.table}` of session {mismatch.session_id} holds {held}"
        )
    return lines


def load_lake(corpus_root: Path, agent: str, layout: LakeLayout, *, install: bool) -> LakeLoad:
    """Rebuild ``layout`` from ``corpus_root``, replace every session through the sink, verify both.

    Nothing is raised for a load that failed: a writer that raised on a
    document is the finding, and it comes back as ``error``.
    """
    unavailable = ducklake_unavailable(install=install)
    if unavailable is not None:
        return LakeLoad(layout, unavailable=unavailable)
    corpus = LakeCorpus(root=corpus_root, agent=agent)
    session_ids = corpus_session_ids(corpus_root)
    try:
        rebuilt = rebuild_lake(layout, [corpus])
        differences = _differences("the rebuild", verify_lake(layout, [corpus]))
        DuckLakeSessionSink(layout).sync_sessions(
            corpus_root=corpus_root, agent=agent, session_ids=session_ids
        )
        differences += _differences("the sink's replace", verify_lake(layout, [corpus]))
    except Exception as exc:  # noqa: BLE001 - a writer that raised on a document is the finding
        return LakeLoad(layout, error=raised(exc))
    return LakeLoad(
        layout,
        differences=tuple(differences),
        facts=(
            (
                f"the rebuild loaded {len(session_ids)} session(s) into {rebuilt.data_files} "
                "data file(s), and the materialize sink then replaced the rows of all "
                f"{len(session_ids)}"
            ),
        ),
    )


__all__ = ["LakeLoad", "ducklake_unavailable", "load_lake"]

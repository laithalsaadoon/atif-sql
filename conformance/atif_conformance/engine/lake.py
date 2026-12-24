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

THE TEXT INDEX. Both writers also keep the text index ``atif-sql search``
ranks (``<lake>/text/``), which needs DuckDB's ``lance`` extension, handled
the same way. With it, the index is verified against the lake after each
writer, as the rows are; without it the lake is loaded with no index,
:attr:`LakeLoad.text_index` says why, and the examples that read it are not
run.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import duckdb

from atif_conformance.evidence import quoted, raised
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
from atif_duck.infrastructure.registry import lance_extension_installed
from atif_duck.infrastructure.text_index import (
    OUTCOME_CURRENT,
    TextIndexConfig,
    install_lance_for_text_index,
    verify_text_index,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from atif_duck.infrastructure.lake import RefusedSession, VerifyReport
    from atif_duck.infrastructure.text_index import TextIndexOutcome

#: How the writers build the text index here: the settings' defaults.
TEXT_INDEX: TextIndexConfig = TextIndexConfig()


@dataclass(frozen=True, slots=True)
class LakeLoad:
    """What loading one corpus into its lake came to.

    At most one of ``unavailable`` (the load could not be tried, and why) and
    ``error`` (a writer or the verifier raised) is set. ``differences`` are
    what ``lake verify`` found, one line each, and ``facts`` say what was
    loaded. The lake can be queried when neither ``unavailable`` nor ``error``
    is set, differences or not. ``text_index`` is why the lake holds no text
    index to search (``None`` when it holds one).
    """

    layout: LakeLayout
    unavailable: str | None = None
    error: str | None = None
    differences: tuple[str, ...] = ()
    facts: tuple[str, ...] = ()
    text_index: str | None = None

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


def lance_unavailable(*, install: bool) -> str | None:
    """Why the ``lance`` extension can't be loaded here, or ``None`` when it can.

    With ``install`` a missing extension is downloaded first, once.
    """
    connection = duckdb.connect()
    try:
        if lance_extension_installed(connection):
            return None
    finally:
        connection.close()
    if not install:
        return (
            "DuckDB's lance extension is not installed and an offline run doesn't download it; "
            "run `mise run conformance:engine` once with the network, or `atif-sql lake rebuild`"
        )
    failed = install_lance_for_text_index()
    return None if failed is None else f"DuckDB's lance extension could not be installed: {failed}"


def _text_differences(
    stage: str, layout: LakeLayout, corpus: LakeCorpus, outcome: TextIndexOutcome | None
) -> list[str]:
    """What the text index differs from the lake by after ``stage``, one line each."""
    if outcome is None or outcome.state != OUTCOME_CURRENT:
        said = "no outcome" if outcome is None else f"{outcome.state}: {outcome.error}"
        return [f"after {stage}: the text index was not brought up to the lake ({said})"]
    report = verify_text_index(layout, TEXT_INDEX, [corpus.name])
    lines = [
        f"after {stage}: the text index holds {mismatch.stored_passages} passage(s) of session "
        f"{mismatch.session_id} where the lake's texts make {mismatch.lake_passages}"
        for mismatch in report.mismatches
    ]
    if not report.compared:
        lines.append(f"after {stage}: the text index could not be compared ({report.note})")
    return lines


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


def _refused(stage: str, refused: Sequence[RefusedSession]) -> str:
    """Sessions a writer left out of the lake, as the load's error: the first one and a count."""
    first = refused[0]
    more = f" and {len(refused) - 1} more" if len(refused) > 1 else ""
    return f"{stage} refused session {first.session_id}{more}: {quoted(first.reason)}"


def load_lake(corpus_root: Path, agent: str, layout: LakeLayout, *, install: bool) -> LakeLoad:
    """Rebuild ``layout`` from ``corpus_root``, replace every session through the sink, verify both.

    Nothing is raised for a load that failed: a writer that raised on a
    document is the finding, and it comes back as ``error``. So does a writer
    that left a session out: the lake's writers skip a session whose document
    they cannot load and carry on, and over sessions the converter wrote a
    skipped one is the same finding as a writer that stopped.
    """
    unavailable = ducklake_unavailable(install=install)
    if unavailable is not None:
        return LakeLoad(layout, unavailable=unavailable)
    no_text_index = lance_unavailable(install=install)
    text_index = TEXT_INDEX if no_text_index is None else None
    corpus = LakeCorpus(root=corpus_root, agent=agent)
    session_ids = corpus_session_ids(corpus_root)
    passages = 0
    try:
        rebuilt = rebuild_lake(layout, [corpus], text_index=text_index)
        if rebuilt.refused:
            return LakeLoad(layout, error=_refused("the rebuild", rebuilt.refused))
        differences = _differences("the rebuild", verify_lake(layout, [corpus]))
        if text_index is not None:
            differences += _text_differences("the rebuild", layout, corpus, rebuilt.text_index)
        sink = DuckLakeSessionSink(layout, text_index=text_index)
        sink.sync_sessions(corpus_root=corpus_root, agent=agent, session_ids=session_ids)
        if sink.refused:
            return LakeLoad(layout, error=_refused("the sink's replace", sink.refused))
        differences += _differences("the sink's replace", verify_lake(layout, [corpus]))
        if text_index is not None:
            differences += _text_differences(
                "the sink's replace", layout, corpus, sink.text_outcome
            )
            passages = sink.text_outcome.passages if sink.text_outcome is not None else 0
    except Exception as exc:  # noqa: BLE001 - a writer that raised on a document is the finding
        return LakeLoad(layout, error=raised(exc))
    facts = [
        (
            f"the rebuild loaded {len(session_ids)} session(s) into {rebuilt.data_files} "
            "data file(s), and the materialize sink then replaced the rows of all "
            f"{len(session_ids)}"
        )
    ]
    if text_index is not None:
        facts.append(
            f"both kept the text index, which holds {passages} passage(s) and matches the "
            "lake's texts after each"
        )
    else:
        facts.append(f"no text index was built: {no_text_index}")
    return LakeLoad(
        layout,
        differences=tuple(differences),
        facts=tuple(facts),
        text_index=no_text_index,
    )


__all__ = ["TEXT_INDEX", "LakeLoad", "ducklake_unavailable", "lance_unavailable", "load_lake"]

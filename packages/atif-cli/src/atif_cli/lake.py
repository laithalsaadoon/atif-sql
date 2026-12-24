# SPDX-License-Identifier: Apache-2.0

"""The ``atif-sql lake`` subcommand group: rebuild, verify, status, compact.

The lake is the one DuckLake every corpus is queried through
(:mod:`atif_duck.infrastructure.lake`). ``materialize`` keeps it current one
batch of published sessions at a time; these commands build it, check it,
report on it, and keep its file count down. Each does the same for the text
index ``search`` ranks, which lives under the lake root and is derived from
the lake's rows (:mod:`atif_duck.infrastructure.text_index`).

Lean by construction like :mod:`atif_cli.cron`: this module loads eagerly with
``atif_cli.app`` (sub-apps must exist at registration time), so everything
beyond cyclopts and the output helpers is imported inside the command bodies.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import cyclopts

from atif_cli.errors import EXIT_CODES, ClassifiedError
from atif_cli.output import OutputFormat, emit_error, emit_json, resolve_format

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from atif_duck.infrastructure.lake import LakeCorpus, LakeLayout, RefusedSession
    from atif_duck.infrastructure.lake_settings import LakeSettings

lake_app = cyclopts.App(
    name="lake",
    help="Build, check and maintain the DuckLake every corpus is queried through.",
)


def lake_layout(lake_root: Path | None) -> tuple[LakeLayout, LakeSettings]:
    """The lake at ``lake_root`` (default ``ATIF_SQL_LAKE_ROOT``), and the settings it came from."""
    from atif_duck.infrastructure.lake import LakeLayout
    from atif_duck.infrastructure.lake_settings import LakeSettings

    settings = LakeSettings()
    return LakeLayout(lake_root if lake_root is not None else settings.lake_root), settings


def writer_memory_limit() -> int:
    """The same host- and cgroup-derived cap ``query`` runs under."""
    from atif_cli.app import query_memory_limit_bytes

    return query_memory_limit_bytes()


def stage_worker_setup() -> Callable[[], None]:
    """The hook each staging worker runs first: the stderr sink ``main`` gives this process."""
    from atif_cli.app import worker_log_setup

    return worker_log_setup


def refused_payload(refused: Sequence[RefusedSession]) -> list[dict[str, str]]:
    """The sessions a load left out of the lake, as the JSON list every command prints."""
    return [session.as_dict() for session in refused]


def print_refused(refused: Sequence[RefusedSession], *, label: str = "REFUSED") -> None:
    """One standard-error line per refused session: its corpus, its id and the reason."""
    for session in refused:
        print(f"  {label} {session.corpus}/{session.session_id}: {session.reason}", file=sys.stderr)


def _fail(kind: str, message: str, hint: str, fmt: OutputFormat) -> None:
    err = ClassifiedError(kind=kind, exit_code=EXIT_CODES[kind], message=message, hint=hint)
    emit_error(err, fmt)
    raise SystemExit(err.exit_code)


def discover_corpora(
    layout: LakeLayout, settings: LakeSettings, roots: list[Path] | None
) -> list[LakeCorpus]:
    """The corpora to act on: the named roots, else what the lake holds plus every corpus under the base."""
    from atif_duck.infrastructure.lake import LakeCorpus, corpus_agent, registered_corpora

    if roots:
        return [LakeCorpus(root=root, agent=corpus_agent(root)) for root in roots]
    found: dict[Path, LakeCorpus] = {
        corpus.root: corpus
        for corpus in registered_corpora(layout).values()
        if (corpus.root / "sessions").is_dir()
    }
    base = settings.corpus_base
    if base.is_dir():
        for child in sorted(base.iterdir()):
            if (child / "sessions").is_dir() and child not in found:
                found[child] = LakeCorpus(root=child, agent=corpus_agent(child))
    return sorted(found.values(), key=lambda corpus: corpus.name)


def _owed_documents(corpora: Sequence[LakeCorpus]) -> dict[str, dict[str, str | None]]:
    """``{corpus name: {session id: document digest}}``: what each ingest corpus owes the lake.

    Read before a rebuild lists a corpus, so that a session ``atif-sql
    ingest`` stores again while the rebuild runs can be told from the
    document the rebuild loaded.
    """
    from atif_corpus.application.ingest import (
        INGEST_AGENT,
        pending_sessions,
        stored_document_sha256,
    )
    from atif_corpus.domain.layout import CorpusLayout

    owed: dict[str, dict[str, str | None]] = {}
    for corpus in corpora:
        if corpus.agent != INGEST_AGENT:
            continue
        layout = CorpusLayout(corpus.root)
        owed[corpus.name] = {
            sid: stored_document_sha256(layout, sid) for sid in pending_sessions(layout)
        }
    return owed


def _settle_ingest_corpora(
    corpora: Sequence[LakeCorpus],
    loaded: dict[str, tuple[str, ...]],
    owed: dict[str, dict[str, str | None]],
) -> None:
    """Take the sessions a rebuild loaded off each ingest corpus's list of sessions owed to the lake.

    ``atif-sql ingest`` keeps that list for a corpus it writes, and hands the
    listed sessions over on its next lake write. A rebuild has just loaded
    them, so they are owed nothing more. A session the rebuild did not load
    stays on the list: one it refused, one stored after ``owed`` was read
    (:func:`_owed_documents`), and one whose document was replaced since.
    The list is read and written under the corpus's ingest lock, so a run
    of ``atif-sql ingest`` that is adding to it is not undone.
    """
    from atif_corpus.application.ingest import (
        INGEST_AGENT,
        ingest_lock,
        pending_sessions,
        set_pending_sessions,
        stored_document_sha256,
    )
    from atif_corpus.domain.layout import CorpusLayout

    for corpus in corpora:
        if corpus.agent != INGEST_AGENT:
            continue
        layout = CorpusLayout(corpus.root)
        before = owed.get(corpus.name, {})
        with ingest_lock(layout):
            taken = {
                sid
                for sid in loaded.get(corpus.name, ())
                if sid in before and stored_document_sha256(layout, sid) == before[sid]
            }
            set_pending_sessions(
                layout, [sid for sid in pending_sessions(layout) if sid not in taken]
            )


@lake_app.command
def rebuild(
    *,
    corpus_root: Annotated[list[Path] | None, cyclopts.Parameter(consume_multiple=False)] = None,
    lake_root: Path | None = None,
    text_index: Annotated[bool, cyclopts.Parameter(negative="--no-text-index")] = True,
    fmt: Annotated[OutputFormat, cyclopts.Parameter(name="--format")] = OutputFormat.AUTO,
) -> None:
    """Load every corpus's per-session artifacts into a fresh lake, then swap it into place.

    The lake is the one copy of every corpus's rows that ``query`` and the other
    reading commands read. This command creates it, and builds it again from the
    per-session artifacts whenever you ask; ``materialize`` keeps it current in
    between. No model is called.

    It also builds the text index ``search`` ranks, inside the new lake, from
    the rows it has just loaded: passages of each step's message, tool call
    arguments and tool results, with a full-text index over them.

    It installs two DuckDB extensions first when they are missing, which are the
    only network fetches it makes: ``ducklake`` for the lake, and ``lance`` for
    the text index (93 MB to download and 317 MB on disk on Linux x86_64; it
    varies by platform). ``query`` and ``search`` never install either. When the
    lance extension cannot be installed (no network, or a platform DuckDB
    publishes no build of it for: macOS on Intel, Windows on ARM, musl Linux),
    the lake is built without a text index and the report
    says so; everything but ``search``'s default mode works the same. The new
    lake is built beside the old one and renamed into place when it is complete,
    so a reader sees one lake or the other.

    The report's ``text_index`` says what the build came to: ``current`` with
    the passage count, ``extension_missing``, ``behind`` with the error when the
    build failed (the lake is in place, and the next ``materialize`` builds the
    index), or null with ``--no-text-index``.

    A session whose stored document cannot be loaded (the ATIF SDK refuses it,
    a value does not fit its column, or the operating system would not let the
    loader read the file) never stops the rebuild. It is left out of the lake,
    every other session is loaded, and the report names it: ``refused`` counts
    such sessions and ``refused_sessions`` lists each one's corpus, id and
    reason, which a terminal also gets on standard error. The command then
    exits 65, so a rebuild that left a session out is told apart from a clean
    one and from one that built nothing.

    ## Exit codes

    - 0: the lake was rebuilt and holds every session
    - 64 ``invalid_input``: no corpus to load, or two corpora whose directories
      have the same name
    - 65 ``sessions_refused``: the lake was rebuilt and is in place, without the
      sessions the report lists; ``atif-sql lake verify`` reports the same
      sessions as differences until their documents load
    - 78 ``lake_unavailable``: the rebuild failed and the previous lake, if
      there was one, is unchanged (another writer held the lock past the
      timeout, or the machine ran out of memory or disk while staging a session)

    Parameters
    ----------
    corpus_root
        A corpus to load; repeat the flag for more. Default: every corpus the
        current lake holds, plus every directory under ``ATIF_SQL_CORPUS_BASE``
        (default ``~/.atif-sql/corpus``) that holds ``sessions/``.
    lake_root
        The lake to rebuild. Default: ``ATIF_SQL_LAKE_ROOT``, else
        ``~/.atif-sql/lake``.
    text_index
        Build the text index inside the new lake (the default), installing
        DuckDB's lance extension first when it is missing. ``--no-text-index``
        skips both: the lake then has no index until a ``materialize`` pass
        builds one, which it does only where the extension is installed.
    fmt
        ``auto`` is human lines on a terminal and JSON on a pipe.
    """
    from atif_cli.text_index import outcome_line, outcome_payload, text_index_config
    from atif_duck.infrastructure.lake import (
        LakeCorpusConflictError,
        LakeError,
        install_ducklake_extension,
        rebuild_lake,
    )
    from atif_duck.infrastructure.text_index import install_lance_for_text_index

    layout, settings = lake_layout(lake_root)
    corpora = discover_corpora(layout, settings, corpus_root)
    if not corpora:
        _fail(
            "invalid_input",
            "no corpus to load",
            "materialize a corpus first, or pass --corpus-root",
            fmt,
        )
    install_ducklake_extension()
    if text_index:
        not_installed = install_lance_for_text_index()
        if not_installed is not None:
            from loguru import logger

            logger.warning(
                "lake rebuild: DuckDB's lance extension could not be installed ({}); the "
                "lake is built without a text index",
                not_installed,
            )
    owed = _owed_documents(corpora)
    try:
        report = rebuild_lake(
            layout,
            corpora,
            batch_size=settings.lake_load_batch_size,
            lock_timeout_seconds=settings.lake_lock_timeout_seconds,
            memory_limit_bytes=writer_memory_limit(),
            stage_workers=settings.lake_stage_workers,
            stage_worker_setup=stage_worker_setup(),
            text_index=text_index_config(settings) if text_index else None,
        )
    except LakeCorpusConflictError as exc:
        _fail("invalid_input", str(exc), "give each corpus a distinct directory name", fmt)
        return
    except LakeError as exc:
        _fail(
            "lake_unavailable",
            str(exc),
            "nothing was replaced; free the lock, the memory or the disk it names and run it again",
            fmt,
        )
        return
    _settle_ingest_corpora(corpora, report.session_ids, owed)
    refused_by_corpus: dict[str, int] = {}
    for session in report.refused:
        refused_by_corpus[session.corpus] = refused_by_corpus.get(session.corpus, 0) + 1
    payload = {
        "lake_root": str(report.root),
        "corpora": [
            {
                "corpus": name,
                "agent": agent,
                "sessions": sessions,
                "refused": refused_by_corpus.get(name, 0),
            }
            for name, agent, sessions in report.corpora
        ],
        "data_files": report.data_files,
        "seconds": round(report.seconds, 3),
        "text_index": outcome_payload(report.text_index),
        "refused": len(report.refused),
        "refused_sessions": refused_payload(report.refused),
    }
    if resolve_format(fmt) is OutputFormat.TABLE:
        for name, agent, sessions in report.corpora:
            left_out = refused_by_corpus.get(name, 0)
            suffix = f", {left_out} refused" if left_out else ""
            print(f"loaded {name} ({agent}): {sessions} sessions{suffix}")
        print(f"lake: {report.root}  data files: {report.data_files}  in {report.seconds:.1f}s")
        line = outcome_line(report.text_index)
        if line is not None:
            print(line)
        print_refused(report.refused)
    else:
        emit_json(payload, fmt)
    if report.refused:
        raise SystemExit(EXIT_CODES["sessions_refused"])


@lake_app.command
def verify(
    *,
    corpus_root: Annotated[list[Path] | None, cyclopts.Parameter(consume_multiple=False)] = None,
    lake_root: Path | None = None,
    limit: int = 20,
    fmt: Annotated[OutputFormat, cyclopts.Parameter(name="--format")] = OutputFormat.AUTO,
) -> None:
    """Compare every session's lake rows with its per-session artifacts; exit 65 on a difference.

    For each table and session, it compares the row count and an order-free
    content hash of the lake's rows with the same over what the per-session
    files hold. It changes neither the lake nor a corpus, and calls no model. A
    write that lands while it runs can show up as a difference; run it again.

    A session whose stored document cannot be loaded is a difference too,
    whether or not the lake holds rows for it: the report's ``refused`` counts
    such sessions and ``refused_sessions`` lists each one's corpus, id and
    reason. ``lake rebuild`` and ``materialize`` leave such a session out of the
    lake, so without this a lake that lacks a session would verify as clean.

    It then holds the text index to the lake the same way: for each session,
    the number of passages the index stores and a hash of them, against the
    passages the lake's rows make. An index that is ``behind`` differs by the
    sessions it has not taken yet, and ``atif-sql materialize`` catches it up.
    With no index, or without DuckDB's lance extension, there is nothing to
    compare and the report says which.

    ## Exit codes

    - 0: every session matches, in the lake and in the text index
    - 65 ``lake_mismatch``: at least one session differs or was refused;
      ``atif-sql lake rebuild`` loads every corpus again, and for a difference
      in the text index alone ``atif-sql materialize`` is enough when the index
      is behind. A refused session stays one until its document loads
    - 78 ``lake_unavailable``: there is no lake, or its schema is stale; run
      ``atif-sql lake rebuild``

    Parameters
    ----------
    corpus_root
        Verify only this corpus; repeat the flag for more. Default: every corpus
        the lake holds.
    lake_root
        The lake to verify. Default: ``ATIF_SQL_LAKE_ROOT``.
    limit
        How many differences to list. All of them are counted.
    fmt
        ``auto`` is human lines on a terminal and JSON on a pipe.
    """
    from atif_cli.text_index import VERIFY_REPAIR, text_index_config, verify_payload
    from atif_duck.infrastructure.lake import (
        LakeCorpus,
        LakeError,
        corpus_agent,
        verify_lake,
    )
    from atif_duck.infrastructure.text_index import verify_text_index

    layout, settings = lake_layout(lake_root)
    corpora = (
        [LakeCorpus(root=root, agent=corpus_agent(root)) for root in corpus_root]
        if corpus_root
        else None
    )
    try:
        report = verify_lake(
            layout,
            corpora,
            memory_limit_bytes=writer_memory_limit(),
            batch_size=settings.lake_load_batch_size,
            stage_workers=settings.lake_stage_workers,
            stage_worker_setup=stage_worker_setup(),
        )
    except LakeError as exc:
        _fail("lake_unavailable", str(exc), "run `atif-sql lake rebuild`", fmt)
        return
    if report.stale:
        _fail(
            "lake_unavailable",
            f"cannot verify {layout.root}: {', '.join(report.stale)}",
            "run `atif-sql lake rebuild`",
            fmt,
        )
    text = verify_text_index(
        layout,
        text_index_config(settings),
        [corpus.name for corpus in corpora] if corpora else None,
        memory_limit_bytes=writer_memory_limit(),
    )
    sessions = sorted(
        {(m.corpus, m.session_id) for m in report.mismatches}
        | {(r.corpus, r.session_id) for r in report.refused}
    )
    payload = {
        "lake_root": str(layout.root),
        "clean": report.clean and text.clean,
        "corpora": [{"corpus": name, "sessions": n} for name, n in report.corpora],
        "mismatched_sessions": len(sessions),
        "refused": len(report.refused),
        "refused_sessions": refused_payload(report.refused[: max(0, limit)]),
        "mismatches": [
            {
                "corpus": m.corpus,
                "table": m.table,
                "session_id": m.session_id,
                "artifact_rows": m.artifact_rows,
                "lake_rows": m.lake_rows,
            }
            for m in report.mismatches[: max(0, limit)]
        ],
        "text_index": verify_payload(text, limit),
    }
    if resolve_format(fmt) is OutputFormat.TABLE:
        for name, n in report.corpora:
            print(f"{name}: {n} sessions checked")
        for m in report.mismatches[: max(0, limit)]:
            print(
                f"  DIFFERS {m.corpus}/{m.session_id} {m.table}: "
                f"{m.artifact_rows} artifact row(s), {m.lake_rows} lake row(s)",
                file=sys.stderr,
            )
        print_refused(report.refused[: max(0, limit)])
        print("clean" if report.clean else f"{len(sessions)} session(s) differ")
        for m in text.mismatches[: max(0, limit)]:
            print(
                f"  DIFFERS {m.corpus}/{m.session_id} text index: "
                f"{m.lake_passages} passage(s) from the lake, {m.stored_passages} stored",
                file=sys.stderr,
            )
        if not text.compared:
            print(f"text index: {text.state}  ({text.note})")
        elif text.clean:
            print(f"text index: clean  ({text.state})")
        else:
            print(f"text index: {len(text.mismatches)} session(s) differ  ({text.state})")
            print(f"  {VERIFY_REPAIR}")
    else:
        emit_json(payload, fmt)
    if not (report.clean and text.clean):
        raise SystemExit(EXIT_CODES["lake_mismatch"])


@lake_app.command
def status(
    *,
    lake_root: Path | None = None,
    fmt: Annotated[OutputFormat, cyclopts.Parameter(name="--format")] = OutputFormat.AUTO,
) -> None:
    """Report the lake: present, schema current, corpora, snapshots, files, last write.

    It reads the published reader catalog, so it never waits on a writer.
    ``atif-sql status`` reports the same state for one corpus.

    ``text search`` is the state of the text index ``search`` ranks: ``ready``,
    ``behind`` (the lake holds sessions the index has not taken yet, or the
    index was built with other settings; the next ``atif-sql materialize``
    brings it up), ``no_index`` or ``extension_missing`` (DuckDB's lance
    extension is not installed; ``atif-sql lake rebuild`` installs it). The JSON
    form's ``text_index`` adds the passages per corpus and the lake snapshot
    the index reflects.

    Parameters
    ----------
    lake_root
        The lake to report on. Default: ``ATIF_SQL_LAKE_ROOT``.
    fmt
        ``auto`` is human lines on a terminal and JSON on a pipe.
    """
    from atif_cli.text_index import text_index_config
    from atif_duck.infrastructure.lake import lake_status
    from atif_duck.infrastructure.text_index import text_index_status

    layout, settings = lake_layout(lake_root)
    state = lake_status(layout).as_dict()
    text = text_index_status(layout, text_index_config(settings)).as_dict()
    state["text_search"] = text["text_search"]
    state["text_index"] = text
    if resolve_format(fmt) is OutputFormat.TABLE:
        print(f"lake root:    {state['root']}")
        print(
            f"present:      {state['present']}  (ducklake extension: {state['extension_installed']})"
        )
        if state["present"]:
            print(
                f"schema:       {'current' if state['schema_current'] else 'STALE ' + ', '.join(state['stale'])}"
            )
            for corpus in state["corpora"]:
                print(
                    f"corpus:       {corpus['corpus']} ({corpus['agent']}): {corpus['sessions']} sessions"
                )
            print(f"snapshots:    {state['snapshots']}")
            print(
                f"data files:   {state['data_files']} ({state['data_bytes']:,} bytes), {state['delete_files']} delete files"
            )
            print(f"last write:   {state['last_write']}")
        print(f"text search:  {text['text_search']}  ({text['note']})")
    else:
        emit_json(state, fmt)


@lake_app.command
def compact(
    *,
    expire_older_than_days: int | None = None,
    memory_limit: str | None = None,
    lake_root: Path | None = None,
    fmt: Annotated[OutputFormat, cyclopts.Parameter(name="--format")] = OutputFormat.AUTO,
) -> None:
    """Merge small files, expire old snapshots, and remove the files nothing references.

    Every ``materialize`` pass adds small files to the lake. This merges them,
    rewrites the files that hold mostly deleted rows, expires the snapshots
    older than ``--expire-older-than-days``, and removes files nothing
    references once they are an hour old, so a reader in flight keeps every file
    it names. No model is called.

    The text index gets the same care: it is caught up with the lake first, then
    its files are merged, the small indexes each ``materialize`` batch added are
    folded into one, and versions more than an hour old are removed. The
    report's ``text_index`` says what that came to. A failure there is reported
    and does not fail the command.

    ## Exit codes

    - 0: the lake was compacted
    - 64 ``invalid_input``: a negative ``--expire-older-than-days``, or a
      ``--memory-limit`` that is not a positive size
    - 70 ``runtime_error``: a DuckDB error, most likely a merge that ran out of
      memory; nothing was published, and readers keep the previous catalog
    - 78 ``lake_unavailable``: there is no usable lake; run ``atif-sql lake
      rebuild``

    Parameters
    ----------
    expire_older_than_days
        Expire snapshots older than this many days. Default:
        ``ATIF_SQL_LAKE_EXPIRE_DAYS``, else 30. Files that only expired
        snapshots referenced are then removed once they are an hour old.
    memory_limit
        DuckDB's memory budget for the run, as a size (``2GiB``, ``1500MB``), in
        place of the one derived from the host and its cgroup. The writer's own
        2 GiB ceiling still applies.
    lake_root
        The lake to compact. Default: ``ATIF_SQL_LAKE_ROOT``.
    fmt
        ``auto`` is human lines on a terminal and JSON on a pipe.
    """
    from atif_cli.text_index import outcome_line, outcome_payload, text_index_config
    from atif_duck.infrastructure.lake import (
        DEFAULT_WRITER_MEMORY_BYTES,
        LakeError,
        compact_lake,
    )

    layout, settings = lake_layout(lake_root)
    days = (
        expire_older_than_days if expire_older_than_days is not None else settings.lake_expire_days
    )
    if days < 0:
        _fail("invalid_input", "--expire-older-than-days must be >= 0", "pass 0 or more", fmt)
    budget = writer_memory_limit()
    if memory_limit is not None:
        from atif_cli.app import parse_size

        try:
            budget = parse_size(memory_limit)
        except ValueError as exc:
            _fail("invalid_input", str(exc), "pass a size such as 2GiB or 1500MB", fmt)
        if budget <= 0:
            _fail("invalid_input", "--memory-limit must be a positive size", "e.g. 2GiB", fmt)
    import duckdb

    try:
        report = compact_lake(
            layout,
            expire_older_than_days=days,
            lock_timeout_seconds=settings.lake_lock_timeout_seconds,
            memory_limit_bytes=budget,
            text_index=text_index_config(settings),
        )
    except LakeError as exc:
        _fail("lake_unavailable", str(exc), "run `atif-sql lake rebuild`", fmt)
        return
    except duckdb.Error as exc:
        # An out-of-memory merge is the likely one. Nothing was published, so
        # readers keep the previous catalog; the next run starts over.
        _fail(
            "runtime_error",
            str(exc).splitlines()[0],
            "raise --memory-limit (the writer's ceiling is 2GiB) or run it again",
            fmt,
        )
        return
    payload = {
        "lake_root": str(layout.root),
        "data_files_before": report.files_before,
        "data_files_after": report.files_after,
        "snapshots_before": report.snapshots_before,
        "snapshots_after": report.snapshots_after,
        "memory_limit_bytes": min(budget, DEFAULT_WRITER_MEMORY_BYTES),
        "seconds": round(report.seconds, 3),
        "text_index": outcome_payload(report.text_index),
    }
    if resolve_format(fmt) is OutputFormat.TABLE:
        print(
            f"data files: {report.files_before} -> {report.files_after}  "
            f"snapshots: {report.snapshots_before} -> {report.snapshots_after}  "
            f"in {report.seconds:.1f}s"
        )
        line = outcome_line(report.text_index)
        if line is not None:
            print(line)
    else:
        emit_json(payload, fmt)


__all__ = ["lake_app"]

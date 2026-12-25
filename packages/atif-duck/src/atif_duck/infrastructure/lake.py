# SPDX-License-Identifier: Apache-2.0

"""The corpora's DuckLake: write it, rebuild it, verify it, compact it, read it.

Tables, partitions and schema identity are declared in
:mod:`atif_duck.domain.lake`; this module does the I/O.

Layout
------
One lake root (default ``~/.atif-sql/lake/``, see
:class:`atif_duck.infrastructure.lake_settings.LakeSettings`) holds::

    catalog.duckdb          the writer's DuckLake catalog (DuckDB file)
    catalog.reader.duckdb   the published copy every reader attaches
    data/                   the parquet data and delete files

plus a sibling lock file, ``<root>.lock``, held by whichever process writes.

Why readers attach a published copy rather than the catalog itself
------------------------------------------------------------------
The query sandbox runs SQL an agent composed, so the reader may only load
extensions whose table functions respect ``enable_external_access``. A SQLite
catalog needs the ``sqlite`` extension in the reader, and its
``sqlite_scan`` / ``sqlite_attach`` read any SQLite file on the host after
lockdown (measured on DuckDB 1.5.5: both ignore the allowlist), which is the
arbitrary-file read the sandbox exists to refuse. A DuckDB-file catalog needs
nothing but ``ducklake``, but DuckDB locks the file while a writer holds it,
so a reader could not attach during a write. The writer therefore keeps
``catalog.duckdb`` to itself, and after every commit (still under the lock,
catalog detached so it is checkpointed) copies it to a temporary name and
renames that over ``catalog.reader.duckdb``. A reader attaches the copy
``READ_ONLY``: it never waits on a writer, sees the last committed state, and
a query in flight keeps the file it opened when the next copy lands.

Why readers get per-file grants
-------------------------------
DuckDB grants a directory read-write. With ``data/`` granted,
``ducklake_cleanup_old_files`` run from caller SQL on a READ_ONLY attach
deleted the files scheduled for deletion before it failed on the metadata
write (measured). Granting each data and delete file of the current snapshot
through ``allowed_paths`` instead lets every scan open what it needs and
refuses every delete, rewrite and merge at the filesystem layer. ``COPY`` to a
granted path is the statement gate's to refuse, as for the per-session parquet.

The writer
----------
:class:`DuckLakeSessionSink` is the adapter atif-cli plugs into atif-corpus's
``SessionSink`` port. materialize calls it in the PARENT process, after the
sessions' directories were swapped into place, one batch of session ids at a
time: one transaction deletes the batch's rows from every table and inserts
them again from the registry's raw relations over the published artifacts
(:func:`atif_duck.infrastructure.registry.register_raw` with a session
filter), so the lake holds exactly what the per-session path would read.

A missing lake is not an error: the sink does nothing until
``atif-sql lake rebuild`` creates one. A lake whose recorded schema differs
from this code's is rebuilt by the first sink call that finds it so. A corpus
the lake does not hold yet is loaded whole by the first sink call for it.

The text index
--------------
``<root>/text/`` holds the passages ``atif-sql search`` ranks
(:mod:`atif_duck.infrastructure.text_index`), derived from the lake's rows.
A writer given a ``text_index`` configuration keeps it in step under the same
lock: the sink after each batch it publishes, a rebuild inside the fresh root
before the swap, and a compaction around its own file work. A text index that
cannot be written never fails the lake write: it stays behind and the next
sync catches it up.
"""

from __future__ import annotations

import contextlib
import dataclasses
import errno
import fcntl
import functools
import gc
import os
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger

from atif_duck.domain.artifacts import (
    SESSION_EVENTS_JSONL,
    TRAJECTORY_ATIF_JSONL,
    TRAJECTORY_JSON,
)
from atif_duck.domain.compat import LAKE_READER_COMPAT_SQL
from atif_duck.domain.lake import (
    AGENT_COLUMN,
    ARTIFACT_HASH_SQL,
    BOOTSTRAP_CREATE_SQL,
    CORPORA_TABLE,
    CREATE_TABLE_SQL,
    DELETE_CORPUS_SQL,
    DELETE_SESSIONS_SQL,
    INSERT_SQL,
    LAKE_ALIAS,
    LAKE_HASH_SQL,
    LAKE_INFO_TABLE,
    LAKE_METADATA_ALIAS,
    LAKE_ROW_GROUP_SIZE,
    LAKE_TABLES,
    PARTITION_SQL,
    READER_SELECT_SQL,
    SOURCE_ORDERED_TABLES,
    expected_lake_info,
    lake_info_mismatches,
)
from atif_duck.domain.raw_readers import CORPUS_COLUMN
from atif_duck.domain.session_id import session_id_rejection
from atif_duck.domain.sql_literal import SqlFragment, sql_literal
from atif_duck.infrastructure.stored_artifacts import read_bytes, stored_artifact

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping, Sequence
    from concurrent.futures import Executor

    import duckdb

    from atif_duck.infrastructure.registry import RawSources
    from atif_duck.infrastructure.text_index import TextIndexConfig, TextIndexOutcome

#: The DuckDB extension that reads and writes the lake.
DUCKLAKE_EXTENSION: str = "ducklake"

#: The agent a corpus holds when its ``meta.json`` predates the ``agent`` key:
#: no corpus from before Codex support can hold Codex sessions.
DEFAULT_AGENT: str = "claude-code"

#: ``meta.agent`` of a session stored from an ATIF document rather than
#: converted from an agent's transcript, and the agent a corpus of such
#: sessions is registered under. The writer's name for it is
#: ``atif_corpus.application.ingest.INGEST_AGENT``; the two packages may not
#: import each other, and ``packages/atif-cli/tests/test_ingest_cli.py`` holds
#: the two equal. Such a session keeps the ids its producer chose, so the
#: loader makes its step keys the corpus's
#: (:data:`~atif_duck.domain.spine.LAKE_STEP_KEY`).
DOCUMENT_AGENT: str = "atif"

#: Sessions per transaction when materialize hands the sink its published
#: sessions. Up to about this size the cost of a batch is mostly the
#: fixed attach/commit/publish overhead, so smaller batches only repeat it.
DEFAULT_SYNC_BATCH_SIZE: int = 64

#: Sessions per transaction when a whole corpus is loaded (rebuild, or a
#: corpus the lake does not hold yet). Bounds the TEMP tables the registry
#: builds per batch (edges, loss reports, JSON-path trajectories).
DEFAULT_LOAD_BATCH_SIZE: int = 512

#: Processes that stage parquet from trajectories while the lake loads a
#: batch (``ATIF_SQL_LAKE_STAGE_WORKERS``). Each holds one decoded document
#: at a time, so the pool's memory grows with its size and stops at four.
DEFAULT_STAGE_WORKERS: int = min(4, os.cpu_count() or 1)

#: How long a writer waits for another writer's lock before giving up. A
#: materialize tick that gives up records its sessions as pending and the
#: next tick retries them.
DEFAULT_LOCK_TIMEOUT_SECONDS: float = 600.0

#: Files ``lake compact`` scheduled for deletion, or found orphaned, are
#: removed only once they are this old, so a reader that opened the previous
#: published catalog a moment ago still finds every file it names.
CLEANUP_GRACE_HOURS: int = 1

#: The writer's DuckDB memory cap (lowered further by the caller's host- and
#: cgroup-derived cap). A whole-corpus load under a higher cap takes about
#: the same time and holds far more resident memory, so the cap stays low
#: and spilling covers the rest.
DEFAULT_WRITER_MEMORY_BYTES: int = 2 * 1024**3

#: DuckDB threads for the writer's connection.
_WRITER_THREADS: int = 4

#: DuckDB threads while DuckLake merges or rewrites files. Each thread holds
#: its own share of the files being merged, and ``tool_results`` rows carry
#: whole tool outputs: under the writer's cap a merge of a large lake can run
#: out of memory at two threads and four, and finishes inside it at one.
_MAINTENANCE_THREADS: int = 1

#: Who the lake's snapshots name as their author.
_COMMIT_AUTHOR: str = "atif-sql"

_LOCK_POLL_SECONDS: float = 0.2


class LakeError(RuntimeError):
    """The lake could not be written or read as asked."""


class LakeExtensionMissingError(LakeError):
    """The ``ducklake`` DuckDB extension is not installed (``atif-sql lake rebuild`` installs it)."""


class LakeLockTimeoutError(LakeError):
    """Another process held the lake's writer lock for longer than the timeout."""


class LakeCorpusConflictError(LakeError):
    """Two corpus roots share a name, or a registered corpus moved; the lake keys corpora by name."""


class SessionStagingError(LakeError):
    """Staging one session failed for a reason that is not the session's document.

    The machine ran out of memory or disk, a staging worker was killed, or
    the operating system would not let the loader read the stored document
    of a session the lake holds rows for. The message names the session, or
    the batch a dead worker was staging. The batch is not loaded: the next
    session would fail the same way, or the rows the lake holds would go for
    a document nothing is known against.
    """


@dataclass(frozen=True, slots=True)
class RefusedSession:
    """One session the loader could not stage: it is in its corpus and not in the lake.

    The session's stored document is one the SDK refuses, or one whose rows
    a column cannot type. The loader leaves it out of every lake table, loads
    the rest, and reports it here, so a single document never stops a
    rebuild or a sync, and never goes missing without a word.

    :attr:`unread` marks the other kind: the operating system would not let
    the loader read the document, and the caller held no rows for the
    session (a rebuild into a fresh lake, the first load of a corpus, a
    verify, a registration that reads no lake). Nothing is known against
    such a document. It is left out and reported the same way, and the next
    load that can read it takes it.
    """

    corpus: str
    session_id: str
    reason: str
    #: The document was never read, so this says nothing about what it holds.
    unread: bool = False

    def as_dict(self) -> dict[str, str]:
        """JSON-ready form."""
        return {"corpus": self.corpus, "session_id": self.session_id, "reason": self.reason}


# ---------------------------------------------------------------------------
# Layout, lock, connections
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LakeLayout:
    """Every path under one lake root. Pure path arithmetic."""

    root: Path

    @property
    def catalog_path(self) -> Path:
        """The writer's catalog, never opened by a reader."""
        return self.root / "catalog.duckdb"

    @property
    def reader_catalog_path(self) -> Path:
        """The catalog copy readers attach ``READ_ONLY``."""
        return self.root / "catalog.reader.duckdb"

    @property
    def data_dir(self) -> Path:
        """The data and delete files."""
        return self.root / "data"

    @property
    def lock_path(self) -> Path:
        """Beside the root rather than in it, because a rebuild swaps the root."""
        return self.root.with_name(f"{self.root.name}.lock")

    def exists(self) -> bool:
        """True when a lake has been built here (both catalogs present)."""
        return self.catalog_path.is_file() and self.reader_catalog_path.is_file()


@dataclass(frozen=True, slots=True)
class LakeCorpus:
    """One corpus the lake holds: its root and the agent it holds."""

    root: Path
    agent: str

    @property
    def name(self) -> str:
        """The corpus directory's name, which is how the lake keys a corpus."""
        return self.root.name


def corpus_agent(corpus_root: Path, *, probe: int = 8) -> str:
    """The agent a corpus holds, read from its first readable ``meta.json``.

    Mirrors atif-corpus's own probe: a meta without the key answers
    :data:`DEFAULT_AGENT`, and an empty corpus does too.
    """
    import json

    sessions = corpus_root / "sessions"
    if not sessions.is_dir():
        return DEFAULT_AGENT
    for session_dir in sorted(sessions.iterdir())[:probe]:
        try:
            meta = json.loads((session_dir / "meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        agent = meta.get(AGENT_COLUMN) if isinstance(meta, dict) else None
        return agent if isinstance(agent, str) and agent else DEFAULT_AGENT
    return DEFAULT_AGENT


def corpus_session_ids(corpus_root: Path) -> list[str]:
    """Complete, well-named session dirs of a corpus, sorted (what a load registers)."""
    sessions = corpus_root / "sessions"
    if not sessions.is_dir():
        return []
    return sorted(
        entry.name
        for entry in sessions.iterdir()
        if entry.is_dir()
        and session_id_rejection(entry.name) is None
        and (entry / "meta.json").is_file()
    )


@contextlib.contextmanager
def writer_lock(layout: LakeLayout, *, timeout_seconds: float) -> Generator[None]:
    """Hold the lake's writer lock (``flock`` on ``<root>.lock``), waiting up to the timeout."""
    layout.lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(layout.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + timeout_seconds
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES):
                    raise
                if time.monotonic() >= deadline:
                    msg = f"another process held {layout.lock_path} for over {timeout_seconds:.0f}s"
                    raise LakeLockTimeoutError(msg) from exc
                time.sleep(_LOCK_POLL_SECONDS)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def ducklake_extension_installed(con: duckdb.DuckDBPyConnection) -> bool:
    """True when the ducklake extension is in the local extension directory (no network)."""
    row = con.execute(
        "SELECT installed FROM duckdb_extensions() WHERE extension_name = ?", [DUCKLAKE_EXTENSION]
    ).fetchone()
    return row is not None and bool(row[0])


def install_ducklake_extension() -> None:
    """Download the ducklake extension if it is absent. The one place the lake reaches the network."""
    import duckdb

    con = duckdb.connect()
    try:
        if not ducklake_extension_installed(con):
            logger.info("lake: installing the {} DuckDB extension", DUCKLAKE_EXTENSION)
            con.execute(f"INSTALL {DUCKLAKE_EXTENSION};")
    finally:
        con.close()


def load_ducklake(con: duckdb.DuckDBPyConnection) -> None:
    """``LOAD ducklake``, never installing it; raise when it is absent."""
    if not ducklake_extension_installed(con):
        msg = (
            f"the {DUCKLAKE_EXTENSION} DuckDB extension is not installed; "
            "`atif-sql lake rebuild` installs it"
        )
        raise LakeExtensionMissingError(msg)
    con.execute(f"LOAD {DUCKLAKE_EXTENSION};")


@contextlib.contextmanager
def _writer_connection(
    memory_limit_bytes: int | None,
) -> Generator[duckdb.DuckDBPyConnection]:
    """An in-memory connection for writing: ducklake loaded, spill dir private and removed after."""
    import duckdb

    spill = Path(tempfile.mkdtemp(prefix="atif-sql-lake-"))
    con = duckdb.connect()
    try:
        con.execute(f"SET threads={int(_WRITER_THREADS)}")
        cap = min(memory_limit_bytes or DEFAULT_WRITER_MEMORY_BYTES, DEFAULT_WRITER_MEMORY_BYTES)
        con.execute(f"SET memory_limit='{int(cap)}B'")
        con.execute(f"SET temp_directory={sql_literal(str(spill))}")
        con.execute("SET autoinstall_known_extensions=false")
        con.execute("SET autoload_known_extensions=false")
        load_ducklake(con)
        yield con
    finally:
        con.close()
        shutil.rmtree(spill, ignore_errors=True)


@contextlib.contextmanager
def _file_maintenance(con: duckdb.DuckDBPyConnection) -> Generator[None]:
    """Run DuckLake's file merges and rewrites at :data:`_MAINTENANCE_THREADS`."""
    con.execute(f"SET threads={int(_MAINTENANCE_THREADS)}")
    try:
        yield
    finally:
        con.execute(f"SET threads={int(_WRITER_THREADS)}")


@contextlib.contextmanager
def _source_order(con: duckdb.DuckDBPyConnection, table: str) -> Generator[None]:
    """Insert a :data:`~atif_duck.domain.lake.SOURCE_ORDERED_TABLES` table on one thread.

    A parallel partitioned insert interleaves its threads' rows, and those
    tables' within-step order exists only as insertion order (``rowid``).
    One thread makes a whole rebuild take longer than a parallel insert
    would, which a rebuild can afford and a reader cannot
    work around.
    """
    if table not in SOURCE_ORDERED_TABLES:
        yield
        return
    con.execute("SET threads=1")
    try:
        yield
    finally:
        con.execute(f"SET threads={int(_WRITER_THREADS)}")


def _attach(
    con: duckdb.DuckDBPyConnection, catalog: Path, data_dir: Path, *, read_only: bool
) -> None:
    """Attach a lake catalog as :data:`LAKE_ALIAS` with its data path pinned to ``data_dir``.

    ``OVERRIDE_DATA_PATH`` on every attach: the catalog records the data path
    it was created with, and a rebuild creates it under a temporary name
    before swapping the directory into place. File paths are stored relative
    to the data path, so the override is all a moved lake needs. ``ATTACH``
    cannot be prepared, so both paths enter through :func:`sql_literal`.
    """
    if "?" in str(catalog):
        # DuckDB reads everything after a '?' in a database path as options,
        # so the catalog's WAL lands at a different path than the catalog
        # and every commit fails (measured on 1.5.5).
        msg = f"the lake root may not contain '?': {catalog.parent}"
        raise LakeError(msg)
    options = [
        f"DATA_PATH {sql_literal(str(data_dir) + os.sep)}",
        "OVERRIDE_DATA_PATH true",
        "READ_ONLY" if read_only else "DATA_INLINING_ROW_LIMIT 0",
    ]
    con.execute(
        f"ATTACH {sql_literal('ducklake:' + str(catalog))} AS {LAKE_ALIAS} ({', '.join(options)});"
    )


def _detach(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(f"DETACH {LAKE_ALIAS};")


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _publish_reader_catalog(layout: LakeLayout) -> None:
    """Copy the (detached, checkpointed) writer catalog over the reader copy, atomically."""
    wal = layout.catalog_path.with_name(layout.catalog_path.name + ".wal")
    if wal.exists():
        msg = f"refusing to publish {layout.catalog_path}: it still has a WAL ({wal})"
        raise LakeError(msg)
    tmp = layout.root / f".{layout.reader_catalog_path.name}.tmp-{os.getpid()}"
    shutil.copyfile(layout.catalog_path, tmp)
    fd = os.open(tmp, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    tmp.chmod(0o444)
    tmp.replace(layout.reader_catalog_path)
    _fsync_dir(layout.root)


# ---------------------------------------------------------------------------
# Schema and bookkeeping
# ---------------------------------------------------------------------------


def _create_schema(con: duckdb.DuckDBPyConnection) -> None:
    """Create every table in a fresh lake and record this code's schema identity."""
    con.execute(f"CALL {LAKE_ALIAS}.set_option('parquet_compression', 'zstd');")
    con.execute(f"CALL {LAKE_ALIAS}.set_option('data_inlining_row_limit', 0);")
    con.execute(
        f"CALL {LAKE_ALIAS}.set_option('parquet_row_group_size', {int(LAKE_ROW_GROUP_SIZE)});"
    )
    # One transaction, one snapshot: each DDL statement on its own is a
    # catalog commit, which made schema creation most of a small rebuild.
    con.execute("BEGIN TRANSACTION")
    for statement in BOOTSTRAP_CREATE_SQL:
        con.execute(statement)
    for table in LAKE_TABLES:
        con.execute(CREATE_TABLE_SQL[table.name])
        con.execute(PARTITION_SQL[table.name])
    con.executemany(
        f"INSERT INTO {LAKE_ALIAS}.{LAKE_INFO_TABLE} VALUES (?, ?)",  # noqa: S608  # nosec B608 - constants only
        sorted(expected_lake_info().items()),
    )
    con.execute("COMMIT")


def _read_info(con: duckdb.DuckDBPyConnection) -> dict[str, str]:
    rows = con.execute(f"SELECT key, value FROM {LAKE_ALIAS}.{LAKE_INFO_TABLE}").fetchall()  # noqa: S608  # nosec B608 - constants only
    return {str(key): str(value) for key, value in rows}


def _read_corpora(con: duckdb.DuckDBPyConnection) -> dict[str, LakeCorpus]:
    rows = con.execute(
        f"SELECT {CORPUS_COLUMN}, {AGENT_COLUMN}, corpus_root FROM {LAKE_ALIAS}.{CORPORA_TABLE}"  # noqa: S608  # nosec B608 - constants only
    ).fetchall()
    return {
        str(name): LakeCorpus(root=Path(str(root)), agent=str(agent)) for name, agent, root in rows
    }


def _register_corpus(
    con: duckdb.DuckDBPyConnection, corpus: LakeCorpus, registered_at: str
) -> None:
    con.execute(
        f"DELETE FROM {LAKE_ALIAS}.{CORPORA_TABLE} WHERE {CORPUS_COLUMN} = ?",  # noqa: S608  # nosec B608 - constants only
        [corpus.name],
    )
    con.execute(
        f"INSERT INTO {LAKE_ALIAS}.{CORPORA_TABLE} VALUES (?, ?, ?, ?)",  # noqa: S608  # nosec B608 - constants only
        [corpus.name, corpus.agent, str(corpus.root), registered_at],
    )


def _commit_message(con: duckdb.DuckDBPyConnection, message: str) -> None:
    con.execute(
        f"CALL ducklake_set_commit_message({sql_literal(LAKE_ALIAS)}, ?, ?)",
        [_COMMIT_AUTHOR, message],
    )


def _now_iso() -> str:
    from datetime import UTC, datetime

    return datetime.now(tz=UTC).isoformat()


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Staging:
    """Where the loader stages a batch's parquet, and how many processes stage it."""

    root: Path
    workers: int = 1
    #: The process pool staging runs on, opened by :func:`_stage_pool` for a
    #: whole load (``None``: stage in this process).
    pool: Executor | None = None
    #: Run once in each pool worker before it stages anything. A spawned
    #: worker is a new interpreter that never ran the caller's process setup,
    #: so it starts with loguru's default DEBUG sink on stderr; the
    #: composition root passes the hook that installs its own sink. Pickled
    #: into the worker, so it has to be a module-level callable.
    worker_setup: Callable[[], None] | None = None

    @classmethod
    def beside(
        cls,
        layout: LakeLayout,
        *,
        workers: int = 1,
        worker_setup: Callable[[], None] | None = None,
    ) -> Staging:
        """``<root>.load-<pid>``, a sibling of the lake root (swept if a dead process left it)."""
        return cls(
            layout.root.with_name(f"{layout.root.name}.load-{os.getpid()}"),
            workers,
            worker_setup=worker_setup,
        )


@contextlib.contextmanager
def _stage_pool(staging: Staging) -> Generator[Staging]:
    """``staging`` with a spawn-context process pool of ``staging.workers``, for a whole load.

    One pool for every batch of a load, so workers start once rather than
    once per batch. With one worker, staging runs in this process. Each
    worker runs ``staging.worker_setup`` first, when one is given.
    """
    if staging.workers <= 1 or staging.pool is not None:
        yield staging
        return
    import multiprocessing
    from concurrent.futures import ProcessPoolExecutor

    with ProcessPoolExecutor(
        max_workers=staging.workers,
        mp_context=multiprocessing.get_context("spawn"),
        initializer=staging.worker_setup,
    ) as pool:
        yield dataclasses.replace(staging, pool=pool)


#: The most of an error's own text a refusal's reason repeats.
_REASON_CHARS: int = 400


def _refusal_reason(exc: BaseException) -> str:
    """Why a session was refused, as one line: the error's text, and its type when the text lacks it."""
    from atif_duck.infrastructure.atif_documents import DocumentRefusedError

    text = " ".join(str(exc).split())
    reason = text if isinstance(exc, DocumentRefusedError) else f"{type(exc).__name__}: {text}"
    return reason if len(reason) <= _REASON_CHARS else f"{reason[:_REASON_CHARS]}..."


def _v1_records(trajectory_file: Path, session_id: str) -> Any:
    """A stored ATIF v1 trajectory as v2 records, through THE V1 INGESTION PATH.

    The decoded trajectory is handed straight to the reader and held nowhere
    else, so the reader can let it go as soon as the SDK's model exists. A
    read the operating system fails is ``DocumentUnreadableError``, as it is
    for a stored ATIF v2 document.
    """
    import json

    from atif_duck.infrastructure.atif_documents import DocumentUnreadableError, records_from_v1

    try:
        stored = read_bytes(trajectory_file)
    except OSError as exc:
        msg = f"{trajectory_file.name}: {type(exc).__name__}: {exc}"
        raise DocumentUnreadableError(msg) from exc
    return records_from_v1(json.loads(stored), fallback_trajectory_id=session_id)


def _stored_from_a_document(session_dir: Path) -> bool:
    """True when the session's ``meta.json`` says it was stored from a document (:data:`DOCUMENT_AGENT`)."""
    import json

    try:
        meta = json.loads((session_dir / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    agent: object = meta.get(AGENT_COLUMN) if isinstance(meta, dict) else None
    return isinstance(agent, str) and agent == DOCUMENT_AGENT


def _stage_files(corpus_root: Path, target: Path, session_id: str) -> None:
    """Write the staged files of one session into ``target``; raise when it cannot be done."""
    from atif_duck.domain.spine import STEPS, TRAJECTORIES
    from atif_duck.domain.spine_rows import build_rows
    from atif_duck.infrastructure.atif_documents import (
        DocumentRefusedError,
        read_document_bytes,
        records_from_bytes,
    )
    from atif_duck.infrastructure.columnar import ColumnarArtifactProducer
    from atif_duck.infrastructure.spine_stage import write_staged_spine

    session_dir = corpus_root / "sessions" / session_id
    document_file = stored_artifact(session_dir, TRAJECTORY_ATIF_JSONL)
    trajectory_file = stored_artifact(session_dir, TRAJECTORY_JSON)
    if document_file is not None:
        document_path = session_dir / TRAJECTORY_ATIF_JSONL
        # Through the reader that refuses a file cut short: a document that
        # lost its tail would otherwise load as a shorter session.
        loaded = records_from_bytes(read_document_bytes(document_file), name=TRAJECTORY_ATIF_JSONL)
    elif trajectory_file is not None:
        document_path = session_dir / TRAJECTORY_JSON
        loaded = _v1_records(trajectory_file, session_id)
    else:
        # What the corpus holds, and the same on every read: a refusal. A
        # document that is listed and then cannot be read is the machine's
        # failure, and the reader says so (``DocumentUnreadableError``).
        msg = "the session has no stored trajectory or document"
        raise DocumentRefusedError(msg)
    # A document from another producer keeps that producer's ids, which
    # another session of the corpus may repeat: its step keys carry the session.
    scope = session_id if _stored_from_a_document(session_dir) else None
    rows = build_rows([(loaded.records, str(document_path))], step_key_scope=scope)
    if not rows.tables[TRAJECTORIES] and not rows.tables[STEPS]:
        # A meta record and nothing a view could show: staged, it would be
        # counted as a session the lake holds.
        msg = "the document holds no trajectory and no step"
        raise DocumentRefusedError(msg)
    target.mkdir(parents=True)
    # The rows hold every value the records do; the records' own containers
    # can go before DuckDB types the rows.
    del loaded
    write_staged_spine(rows, target, session_key=session_id)
    del rows
    # The one staged file no document holds: the session's events, typed from
    # their sidecar. A session with no sidecar (a document from another
    # producer) gets the empty file.
    ColumnarArtifactProducer(durable=False).produce_events(
        target,
        session_id=session_id,
        events_path=stored_artifact(session_dir, SESSION_EVENTS_JSONL),
    )


@contextlib.contextmanager
def _collector_paused() -> Generator[None]:
    """Pause the cyclic garbage collector for the block, and leave it as it was found.

    Staging one session builds its records, its rows and its typed columns:
    many small containers that nothing frees until the session is staged, so
    every pass the collector makes over them in between finds nothing. The
    rows staged are the same either way. A collector that is already off
    stays off afterwards: the caller that turned it off turns it on again.
    """
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()


class UnreadReason(str):
    """Why a session was left out, when the reason is that its stored document was never read.

    A reason like any other to a caller that prints it, and the mark
    (:attr:`RefusedSession.unread`) that nothing is known against the
    document. A ``str`` so it crosses a staging pool as every reason does.
    """

    __slots__ = ()


def _stage_session(
    corpus_root: Path, stage_root: Path, session_id: str, *, unread_stops: bool = False
) -> str | None:
    """Stage one session under ``stage_root/<id>/`` from its stored document; say why if it cannot be.

    The session's spine rows, as five parquet files
    (:func:`atif_duck.infrastructure.spine_stage.write_staged_spine`), come
    from its ATIF v2 trajectories document when it is stored as one (what
    materialize and ``atif-sql ingest`` write), and otherwise from its ATIF
    v1 trajectory through THE V1 INGESTION PATH
    (:func:`atif_duck.infrastructure.atif_documents.records_from_v1`): a
    session an older version converted, whose source is gone, stays readable
    that way. Beside them goes ``session_events.parquet``, typed from the
    session's own sidecar. This is the one loader: the lake stages every
    batch through it, and so does a registration that reads no lake. The
    cyclic garbage collector is paused while the session is staged
    (:func:`_collector_paused`).

    Module-level so a spawned pool worker can run it. Returns ``None`` when
    the session is staged, and otherwise the reason it is left out. It is
    REFUSED when the session holds no stored document, the SDK does not read
    its document, the document has text the SDK cannot write, the row builder
    cannot place it, or a column cannot type a value. Each is a fact about
    what the corpus holds, the same on every read. It is UNREAD (the reason
    is an :class:`UnreadReason`) when the operating system would not let the
    reader read the stored document (no permission, no free file descriptor,
    an I/O error, a file removed after it was listed) and ``unread_stops`` is
    off. The caller leaves either out of what it loads and reports it
    (:class:`RefusedSession`); it never loads half of one. Every step of the
    work is inside the same ``try``, so no failure leaves here without the
    session's id.

    ``unread_stops`` is what a failed read of the stored document means to
    the caller. On, for the one caller that holds rows for the session (the
    lake's sync of a batch into a lake that holds the corpus): the read
    raises, because leaving the session out would delete the rows of a
    document nothing is known against. Off, for a caller that holds none (a
    rebuild into a fresh lake, the first load of a corpus, a verify, a
    registration that reads no lake): there is nothing to protect, so the
    session is left out, every other session is loaded, and the caller's
    report names it.

    Raises
    ------
    SessionStagingError
        The failure is the machine's, not the document's: no memory, no
        disk, or, with ``unread_stops``, a stored document that could not be
        read. Leaving the session out would leave out every session after it
        for the same reason, or delete rows the lake holds, so the batch
        stops and the lake keeps what it held.
    """
    import duckdb

    from atif_duck.infrastructure.atif_documents import DocumentUnreadableError

    target = stage_root / session_id
    shutil.rmtree(target, ignore_errors=True)
    try:
        with _collector_paused():
            _stage_files(corpus_root, target, session_id)
    except DocumentUnreadableError as exc:
        shutil.rmtree(target, ignore_errors=True)
        if unread_stops:
            msg = f"session {session_id}: {type(exc).__name__}: {' '.join(str(exc).split())}"
            raise SessionStagingError(msg) from exc
        return UnreadReason(f"the stored document could not be read: {_refusal_reason(exc)}")
    except (
        MemoryError,
        OSError,
        duckdb.IOException,
        duckdb.OutOfMemoryException,
        duckdb.FatalException,
        duckdb.InternalException,
    ) as exc:
        shutil.rmtree(target, ignore_errors=True)
        msg = f"session {session_id}: {type(exc).__name__}: {' '.join(str(exc).split())}"
        raise SessionStagingError(msg) from exc
    except Exception as exc:  # noqa: BLE001 - whatever a document makes the reader, the builder or DuckDB raise refuses that one session
        shutil.rmtree(target, ignore_errors=True)
        return _refusal_reason(exc)
    return None


@dataclass(slots=True)
class _Stager:
    """The ``stage_columnar`` callback of one load: stages sessions and remembers the refused ones."""

    corpus_root: Path
    stage_root: Path
    pool: Executor | None = None
    #: Whether a stored document that cannot be read stops the batch
    #: (:func:`_stage_session`): on for the caller that holds rows for the
    #: sessions, off for every other, which gets the session in ``refused``.
    unread_stops: bool = False
    refused: list[RefusedSession] = field(default_factory=list[RefusedSession])

    def __call__(self, session_ids: Sequence[str]) -> dict[str, Path]:
        """Stage ``session_ids``; return ``{id: directory}`` for each one that was staged."""
        from concurrent.futures import BrokenExecutor

        ids = list(session_ids)
        stage = functools.partial(_stage_session, unread_stops=self.unread_stops)
        if self.pool is not None and len(ids) > 1:
            try:
                outcomes = list(
                    self.pool.map(
                        stage,
                        [self.corpus_root] * len(ids),
                        [self.stage_root] * len(ids),
                        ids,
                    )
                )
            except BrokenExecutor as exc:
                # A worker that was killed (the kernel does that to a process
                # that asks for more memory than there is) takes the pool with
                # it, and no outcome says which session it held.
                msg = (
                    f"a staging worker died while staging {len(ids)} session(s) of corpus "
                    f"{self.corpus_root.name} ({ids[0]} to {ids[-1]}): {type(exc).__name__}"
                )
                raise SessionStagingError(msg) from exc
        else:
            outcomes = [stage(self.corpus_root, self.stage_root, sid) for sid in ids]
        staged: dict[str, Path] = {}
        for session_id, reason in zip(ids, outcomes, strict=True):
            if reason is None:
                staged[session_id] = self.stage_root / session_id
                continue
            unread = isinstance(reason, UnreadReason)
            logger.warning(
                "lake: session {} of corpus {} is {} and left out: {}",
                session_id,
                self.corpus_root.name,
                "unread" if unread else "refused",
                reason,
            )
            self.refused.append(
                RefusedSession(
                    corpus=self.corpus_root.name,
                    session_id=session_id,
                    reason=str(reason),
                    unread=unread,
                )
            )
        return staged


@contextlib.contextmanager
def staged_for_registration(
    corpus_root: Path,
    *,
    stage_dir: Path | None = None,
    workers: int = 1,
    worker_setup: Callable[[], None] | None = None,
) -> Generator[_Stager]:
    """A ``stage_columnar`` callback for a registration that reads no lake.

    The sessions are staged under ``stage_dir`` (a directory the caller owns,
    such as a query's private spill directory), or under a temporary
    directory of this process's own when none is given. What was staged is
    removed when the block ends: the registration loads the rows before then
    (:func:`atif_duck.infrastructure.registry.register_raw`). With more than
    one worker the sessions are staged on a spawn-context process pool, each
    worker running ``worker_setup`` first.
    """
    own = stage_dir is None
    root = Path(tempfile.mkdtemp(prefix="atif-sql-stage-")) if stage_dir is None else stage_dir
    try:
        staging = Staging(root / "sessions", workers, worker_setup=worker_setup)
        with _stage_pool(staging) as pooled, _staged_columnar(pooled, corpus_root) as stager:
            yield stager
    finally:
        if own:
            shutil.rmtree(root, ignore_errors=True)


@contextlib.contextmanager
def _staged_columnar(
    staging: Staging, corpus_root: Path, *, unread_stops: bool = False
) -> Generator[_Stager]:
    """A ``stage_columnar`` callback for :func:`register_raw`, and the cleanup of what it staged.

    For each session the registry hands it, the callback decodes the stored
    document in Python and writes the session's staged files under
    ``<staging root>/<id>/`` (:func:`_stage_session`), typed in bounded
    memory. DuckDB's JSON reader needs several times a document's size to
    parse it, which on the largest sessions is more than the writer's whole
    memory cap.

    With a pool (:func:`_stage_pool`) and more than one session, the
    sessions are staged in parallel, one per task so a large one doesn't hold
    up a chunk of small ones (each worker holds one document at a time); the
    files, and so the rows the batch inserts, are the same either way. A
    session that cannot be staged is left out and listed in the callback's
    ``refused``; with ``unread_stops``, a stored document that cannot be read
    raises instead (:func:`_stage_session`). The files are deleted when the
    batch is done with them.
    """
    stager = _Stager(
        corpus_root=corpus_root,
        stage_root=staging.root,
        pool=staging.pool,
        unread_stops=unread_stops,
    )
    shutil.rmtree(staging.root, ignore_errors=True)
    try:
        yield stager
    finally:
        shutil.rmtree(staging.root, ignore_errors=True)


def _load_batch(
    con: duckdb.DuckDBPyConnection,
    corpus: LakeCorpus,
    session_ids: Sequence[str],
    *,
    staging: Staging,
    holds_rows: bool,
    replace_corpus: bool = False,
    delete: bool = True,
    register_at: str | None = None,
) -> list[RefusedSession]:
    """Replace ``session_ids``' rows (or, with ``replace_corpus``, the corpus's) in one transaction.

    Returns the sessions of the batch that could not be staged. Their old
    rows are deleted with the rest of the batch's and nothing is inserted for
    them, so the lake never keeps rows of a document it can no longer load.

    ``holds_rows`` says whether the lake may hold rows a reader sees for
    these sessions. When it may, a stored document that cannot be read stops
    the batch before anything is deleted (:func:`_stage_session`). When it
    cannot (a fresh lake, a corpus the lake does not hold yet), the session
    is left out and returned with the rest.

    ``delete=False`` skips the per-session DELETE for a batch the caller
    knows has no rows yet (a whole-corpus load after its first batch cleared
    the corpus); each DELETE costs a scan of the table's files even when it
    matches nothing.

    The registry binds the batch's raw relations first (TEMP tables and
    lazy parquet views in the in-memory catalog): a DuckDB transaction may
    write to one database only, and the lake is that one. Every session is
    read from files staged from its stored document (:func:`_staged_columnar`).
    """
    with _staged_columnar(staging, corpus.root, unread_stops=holds_rows) as stage:
        _insert_batch(
            con,
            corpus,
            session_ids,
            stage=stage,
            replace_corpus=replace_corpus,
            delete=delete,
            register_at=register_at,
        )
        return list(stage.refused)


def _insert_batch(
    con: duckdb.DuckDBPyConnection,
    corpus: LakeCorpus,
    session_ids: Sequence[str],
    *,
    stage: Callable[[Sequence[str]], Mapping[str, Path]],
    replace_corpus: bool,
    delete: bool,
    register_at: str | None,
) -> None:
    from atif_duck.infrastructure.registry import register_raw

    register_raw(con, corpus.root, session_ids=session_ids, stage_columnar=stage)
    con.execute("BEGIN TRANSACTION")
    try:
        for table in LAKE_TABLES:
            if replace_corpus:
                con.execute(DELETE_CORPUS_SQL[table.name], [corpus.name])
            elif delete:
                con.execute(DELETE_SESSIONS_SQL[table.name], [corpus.name, list(session_ids)])
            with _source_order(con, table.name):
                con.execute(INSERT_SQL[table.name], [corpus.name, corpus.agent])
        if register_at is not None:
            _register_corpus(con, corpus, register_at)
        _commit_message(con, f"{corpus.name}: {len(session_ids)} session(s)")
        con.execute("COMMIT")
    except BaseException:
        with contextlib.suppress(Exception):
            con.execute("ROLLBACK")
        raise


def _load_corpus(
    con: duckdb.DuckDBPyConnection, corpus: LakeCorpus, *, batch_size: int, staging: Staging
) -> tuple[list[str], list[RefusedSession]]:
    """Load a whole corpus in batches; return the sessions it loaded and the ones it refused.

    The corpus is registered by the LAST batch's transaction. The first batch
    also deletes every row the corpus had, so a corpus a crashed load left
    half-written starts clean. Until the last batch commits the corpus is
    unregistered and a reader falls back to the per-session path for it.
    """
    ids = corpus_session_ids(corpus.root)
    batches = [ids[i : i + batch_size] for i in range(0, len(ids), batch_size)] or [[]]
    registered_at = _now_iso()
    refused: list[RefusedSession] = []
    with _stage_pool(staging) as pooled:
        for index, batch in enumerate(batches):
            refused.extend(
                _load_batch(
                    con,
                    corpus,
                    batch,
                    staging=pooled,
                    holds_rows=False,
                    replace_corpus=index == 0,
                    delete=False,
                    register_at=registered_at if index == len(batches) - 1 else None,
                )
            )
    left_out = {session.session_id for session in refused}
    loaded = [session_id for session_id in ids if session_id not in left_out]
    logger.info(
        "lake: loaded corpus {} ({} session(s), {} refused)",
        corpus.name,
        len(loaded),
        len(refused),
    )
    return loaded, refused


# ---------------------------------------------------------------------------
# Rebuild
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RebuildReport:
    """What ``lake rebuild`` did."""

    root: Path
    #: ``(corpus, agent, sessions loaded)`` for each corpus.
    corpora: tuple[tuple[str, str, int], ...]
    seconds: float
    data_files: int
    #: What building the text index came to; ``None`` when it was not asked for.
    text_index: TextIndexOutcome | None = None
    #: The sessions the rebuild left out because their document could not be
    #: staged. The lake holds every other session.
    refused: tuple[RefusedSession, ...] = ()
    #: ``{corpus: the sessions it loaded}``: what a caller that keeps a list
    #: of sessions owed to the lake may take off it.
    session_ids: dict[str, tuple[str, ...]] = field(default_factory=dict[str, tuple[str, ...]])


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _sweep_siblings(layout: LakeLayout) -> None:
    """Remove ``<root>.rebuild-<pid>`` / ``.old-<pid>`` / ``.load-<pid>`` left by a dead process."""
    parent = layout.root.parent
    if not parent.is_dir():
        return
    for suffix in ("rebuild", "old", "load"):
        for entry in parent.glob(f"{layout.root.name}.{suffix}-*"):
            tail = entry.name.rsplit("-", 1)[-1]
            if tail.isdigit() and not _pid_alive(int(tail)):
                logger.info("lake: removing {} left by a dead process", entry)
                shutil.rmtree(entry, ignore_errors=True)


def _count_live_files(con: duckdb.DuckDBPyConnection) -> int:
    row = con.execute(
        f"SELECT count(*) FROM {LAKE_METADATA_ALIAS}.ducklake_data_file WHERE end_snapshot IS NULL"  # noqa: S608  # nosec B608 - constants only
    ).fetchone()
    return int(row[0]) if row else 0


def _check_unique_names(corpora: Sequence[LakeCorpus]) -> None:
    seen: dict[str, Path] = {}
    for corpus in corpora:
        other = seen.get(corpus.name)
        if other is not None and other != corpus.root:
            msg = f"two corpora share the name {corpus.name!r}: {other} and {corpus.root}"
            raise LakeCorpusConflictError(msg)
        seen[corpus.name] = corpus.root


def _rebuild_locked(
    layout: LakeLayout,
    corpora: Sequence[LakeCorpus],
    *,
    batch_size: int,
    memory_limit_bytes: int | None,
    stage_workers: int = 1,
    stage_worker_setup: Callable[[], None] | None = None,
    text_index: TextIndexConfig | None = None,
) -> RebuildReport:
    """Build a fresh lake beside the old one, then swap it in. Caller holds the lock.

    With ``text_index``, the text index is built inside the fresh root once
    its catalog is published, so the swap brings the lake and its index in
    together. An index that fails to build leaves the new lake without one.

    A session whose document cannot be staged is left out and listed in the
    report; the lake is built from every other session and swapped in.
    """
    started = time.perf_counter()
    unique = {corpus.root: corpus for corpus in corpora}
    ordered = sorted(unique.values(), key=lambda corpus: (corpus.name, str(corpus.root)))
    _check_unique_names(ordered)
    _sweep_siblings(layout)
    build = LakeLayout(layout.root.with_name(f"{layout.root.name}.rebuild-{os.getpid()}"))
    shutil.rmtree(build.root, ignore_errors=True)
    build.data_dir.mkdir(parents=True)
    loaded: list[tuple[str, str, int]] = []
    refused: list[RefusedSession] = []
    session_ids: dict[str, tuple[str, ...]] = {}
    try:
        with _writer_connection(memory_limit_bytes) as con:
            _attach(con, build.catalog_path, build.data_dir, read_only=False)
            _create_schema(con)
            for corpus in ordered:
                taken, left_out = _load_corpus(
                    con,
                    corpus,
                    batch_size=batch_size,
                    staging=Staging.beside(
                        layout, workers=stage_workers, worker_setup=stage_worker_setup
                    ),
                )
                loaded.append((corpus.name, corpus.agent, len(taken)))
                session_ids[corpus.name] = tuple(taken)
                refused.extend(left_out)
            # A load in batches leaves several small files per partition.
            with _file_maintenance(con):
                con.execute(f"CALL ducklake_merge_adjacent_files({sql_literal(LAKE_ALIAS)});")
            con.execute(
                f"CALL ducklake_expire_snapshots({sql_literal(LAKE_ALIAS)}, older_than => now());"
            )
            con.execute(
                f"CALL ducklake_cleanup_old_files({sql_literal(LAKE_ALIAS)}, cleanup_all => true);"
            )
            data_files = _count_live_files(con)
            _detach(con)
        _publish_reader_catalog(build)
        text_outcome: TextIndexOutcome | None = None
        if text_index is not None:
            from atif_duck.infrastructure.text_index import sync_text_index_locked

            text_outcome = sync_text_index_locked(
                build, text_index, memory_limit_bytes=memory_limit_bytes
            )
        old = layout.root.with_name(f"{layout.root.name}.old-{os.getpid()}")
        if layout.root.exists():
            layout.root.replace(old)
        build.root.replace(layout.root)
        _fsync_dir(layout.root.parent)
        shutil.rmtree(old, ignore_errors=True)
    except BaseException:
        shutil.rmtree(build.root, ignore_errors=True)
        raise
    seconds = time.perf_counter() - started
    logger.info("lake: rebuilt {} with {} corpora in {:.1f}s", layout.root, len(loaded), seconds)
    return RebuildReport(
        root=layout.root,
        corpora=tuple(loaded),
        seconds=seconds,
        data_files=data_files,
        text_index=text_outcome,
        refused=tuple(refused),
        session_ids=session_ids,
    )


def registered_corpora(layout: LakeLayout) -> dict[str, LakeCorpus]:
    """The corpora the published lake holds (empty when there is no lake or it cannot be read)."""
    import duckdb

    if not layout.exists():
        return {}
    con = duckdb.connect()
    try:
        load_ducklake(con)
        _attach(con, layout.reader_catalog_path, layout.data_dir, read_only=True)
        return _read_corpora(con)
    except (duckdb.Error, LakeError) as exc:
        logger.warning("lake: cannot read the corpora {} holds: {}", layout.root, exc)
        return {}
    finally:
        con.close()


def rebuild_lake(
    layout: LakeLayout,
    corpora: Sequence[LakeCorpus],
    *,
    batch_size: int = DEFAULT_LOAD_BATCH_SIZE,
    lock_timeout_seconds: float = DEFAULT_LOCK_TIMEOUT_SECONDS,
    memory_limit_bytes: int | None = None,
    stage_workers: int = 1,
    stage_worker_setup: Callable[[], None] | None = None,
    text_index: TextIndexConfig | None = None,
) -> RebuildReport:
    """Load every corpus's per-session artifacts into a fresh lake and swap it into place.

    The new lake is built at ``<root>.rebuild-<pid>`` and renamed over the old
    root only once complete, so a reader sees the whole old lake or the whole
    new one (or, for the instant between the two renames, none, and falls
    back to the per-session path). The writer lock is held throughout, so no
    materialize pass writes to the lake being replaced.

    ``stage_worker_setup`` runs once in each staging worker when
    ``stage_workers`` is above one (see :class:`Staging`). ``text_index``
    builds the text index inside the fresh lake before the swap; without it
    the new lake has none until a writer that carries one syncs.
    """
    with writer_lock(layout, timeout_seconds=lock_timeout_seconds):
        return _rebuild_locked(
            layout,
            corpora,
            batch_size=batch_size,
            memory_limit_bytes=memory_limit_bytes,
            stage_workers=stage_workers,
            stage_worker_setup=stage_worker_setup,
            text_index=text_index,
        )


# ---------------------------------------------------------------------------
# The materialize sink
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class DuckLakeSessionSink:
    """Replace published sessions' rows in the lake: atif-corpus's ``SessionSink``.

    Satisfies the port structurally (the two packages may not import each
    other). Runs in materialize's parent process only; the sink itself is
    never pickled into a pool worker (``stage_worker_setup`` is, into the
    staging workers this process starts).
    """

    layout: LakeLayout
    lock_timeout_seconds: float = DEFAULT_LOCK_TIMEOUT_SECONDS
    load_batch_size: int = DEFAULT_LOAD_BATCH_SIZE
    memory_limit_bytes: int | None = None
    #: Processes that stage a batch's parquet from its trajectories.
    stage_workers: int = 1
    #: Run once in each staging worker (see :class:`Staging`).
    stage_worker_setup: Callable[[], None] | None = None
    #: How to keep the text index in step with each batch; ``None`` leaves it alone.
    text_index: TextIndexConfig | None = None
    #: How many sync calls wrote rows (for tests and the report).
    writes: int = field(default=0)
    #: What the last text index sync came to (``None`` until one ran).
    text_outcome: TextIndexOutcome | None = field(default=None)
    #: The sessions this sink's calls left out of the lake because their
    #: document could not be staged, in the order they were met. A session a
    #: later call loads is taken off the list.
    refused: list[RefusedSession] = field(default_factory=list[RefusedSession])

    def _record_refused(
        self, corpus: str, session_ids: Sequence[str] | None, found: Sequence[RefusedSession]
    ) -> None:
        """Replace what is known about ``session_ids`` (``None``: the whole lake) with ``found``."""
        handled = None if session_ids is None else set(session_ids)
        self.refused = [
            kept
            for kept in self.refused
            if handled is not None and not (kept.corpus == corpus and kept.session_id in handled)
        ]
        self.refused.extend(found)

    def sync_sessions(self, *, corpus_root: Path, agent: str, session_ids: Sequence[str]) -> None:
        """Make the lake's rows for ``session_ids`` equal their published artifacts.

        Returns normally when that holds afterwards, including when there is
        no lake at all (``lake rebuild`` loads everything when one is made).
        A session whose document cannot be staged has no rows afterwards and
        is listed in :attr:`refused`: the call still returns normally, since
        handing the session over again would refuse it again. Raises on
        anything else; materialize then records the sessions as pending and
        retries them next pass.

        A stored document that cannot be read is never taken for a refusal
        of a session handed over here. Where the lake holds the corpus, the
        batch stops before a row is deleted. Where this call rebuilds a stale
        lake or loads the corpus for the first time, the lake is written and
        published without the session, and the call then raises, so the
        session stays owed and the next pass hands it over again.
        """
        if not session_ids:
            return
        if not self.layout.exists():
            logger.debug("lake: no lake at {}; nothing to sync", self.layout.root)
            return
        corpus = LakeCorpus(root=corpus_root, agent=agent)
        with writer_lock(self.layout, timeout_seconds=self.lock_timeout_seconds):
            action, known = self._plan(corpus)
            if action == "rebuild":
                logger.warning(
                    "lake: {} was written by another schema; rebuilding it", self.layout.root
                )
                rebuilt = _rebuild_locked(
                    self.layout,
                    [*known.values(), corpus],
                    batch_size=self.load_batch_size,
                    memory_limit_bytes=self.memory_limit_bytes,
                    stage_workers=self.stage_workers,
                    stage_worker_setup=self.stage_worker_setup,
                    text_index=self.text_index,
                )
                self.text_outcome = rebuilt.text_index
                owed = _handed_unread(corpus, session_ids, rebuilt.refused)
                self._record_refused(
                    corpus.name, None, [kept for kept in rebuilt.refused if kept not in owed]
                )
                self.writes += 1
                _raise_for_unread(corpus, owed)
                return
            with _writer_connection(self.memory_limit_bytes) as con:
                _attach(con, self.layout.catalog_path, self.layout.data_dir, read_only=False)
                staging = Staging.beside(
                    self.layout,
                    workers=self.stage_workers,
                    worker_setup=self.stage_worker_setup,
                )
                if action == "load_corpus":
                    _, left_out = _load_corpus(
                        con, corpus, batch_size=self.load_batch_size, staging=staging
                    )
                    handled: list[str] | None = corpus_session_ids(corpus.root)
                else:
                    ids = sorted(set(session_ids))
                    # A pool only pays for its start-up on more sessions than workers.
                    if len(ids) <= self.stage_workers:
                        staging = Staging(staging.root)
                    with _stage_pool(staging) as pooled:
                        left_out = _load_batch(con, corpus, ids, staging=pooled, holds_rows=True)
                    handled = ids
                _detach(con)
            owed = _handed_unread(corpus, session_ids, left_out)
            self._record_refused(
                corpus.name, handled, [kept for kept in left_out if kept not in owed]
            )
            _publish_reader_catalog(self.layout)
            self.writes += 1
            self._sync_text_index()
            _raise_for_unread(corpus, owed)

    def _sync_text_index(self) -> None:
        """Bring the text index up to the batch just published. Never raises.

        The lake rows are committed and published by now, so nothing here may
        fail the sync: a text index that cannot be written stays at the
        snapshot it last consumed. After one failure the rest of this pass
        leaves it alone, and the next sync catches up from that snapshot.
        """
        if self.text_index is None:
            return
        from atif_duck.infrastructure.text_index import (
            OUTCOME_BEHIND,
            OUTCOME_CURRENT,
            TextIndexOutcome,
            sync_text_index_locked,
        )

        if self.text_outcome is not None and self.text_outcome.state != OUTCOME_CURRENT:
            return
        try:
            self.text_outcome = sync_text_index_locked(
                self.layout, self.text_index, memory_limit_bytes=self.memory_limit_bytes
            )
        except Exception as exc:  # noqa: BLE001 - the lake write already landed; the index stays behind
            logger.warning("lake: the text index is behind: {}", exc)
            self.text_outcome = TextIndexOutcome(state=OUTCOME_BEHIND, error=str(exc))

    def _plan(self, corpus: LakeCorpus) -> tuple[str, dict[str, LakeCorpus]]:
        """``rebuild`` (stale schema), ``load_corpus`` (not registered yet) or ``sync``."""
        with _writer_connection(self.memory_limit_bytes) as con:
            _attach(con, self.layout.catalog_path, self.layout.data_dir, read_only=False)
            known = _read_corpora(con)
            stale = lake_info_mismatches(_read_info(con))
            _detach(con)
        if stale:
            return "rebuild", known
        current = known.get(corpus.name)
        if current is None:
            return "load_corpus", known
        if current.root.resolve() != corpus.root.resolve():
            msg = (
                f"the lake already holds a corpus named {corpus.name!r} from {current.root}, "
                f"not {corpus.root}; run `atif-sql lake rebuild` with the roots you mean"
            )
            raise LakeCorpusConflictError(msg)
        return "sync", known


def _handed_unread(
    corpus: LakeCorpus, session_ids: Sequence[str], left_out: Sequence[RefusedSession]
) -> list[RefusedSession]:
    """The sessions of ``session_ids`` a load left out of ``corpus`` because their document was unread."""
    handed = set(session_ids)
    return [
        session
        for session in left_out
        if session.unread and session.corpus == corpus.name and session.session_id in handed
    ]


def _raise_for_unread(corpus: LakeCorpus, owed: Sequence[RefusedSession]) -> None:
    """Fail the sync that wrote the lake without ``owed``, so the caller keeps them owed to it."""
    if not owed:
        return
    first = owed[0]
    more = f" (and {len(owed) - 1} more)" if len(owed) > 1 else ""
    msg = (
        f"session {first.session_id}{more}: {first.reason}; corpus {corpus.name} was loaded "
        "without it, and it stays owed to the lake"
    )
    raise SessionStagingError(msg)


# ---------------------------------------------------------------------------
# Reading (the query path)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LakeReader:
    """A lake attached to a query connection, and what the sandbox must grant."""

    #: The corpus the views are scoped to, or ``None`` for every corpus.
    corpus: str | None
    #: Every data and delete file of the attached snapshot.
    grants: tuple[Path, ...]
    #: The corpora the lake holds.
    corpora: tuple[str, ...]
    #: Their roots, in corpus-name order: where each corpus's analytics
    #: parquets live, which an every-corpus registration reads from all of.
    corpus_roots: tuple[Path, ...] = ()


@dataclass(frozen=True, slots=True)
class LakeUnavailable:
    """Why the query path cannot use the lake (it falls back to the per-session path)."""

    reason: str


def _snapshot_files(con: duckdb.DuckDBPyConnection) -> tuple[Path, ...]:
    paths: set[str] = set()
    for table in (LAKE_INFO_TABLE, CORPORA_TABLE, *(t.name for t in LAKE_TABLES)):
        rows = con.execute(
            "SELECT data_file, delete_file FROM ducklake_list_files(?, ?)", [LAKE_ALIAS, table]
        ).fetchall()
        for data_file, delete_file in rows:
            paths.add(str(data_file))
            if delete_file:
                paths.add(str(delete_file))
    return tuple(Path(path) for path in sorted(paths))


def attach_lake_for_query(
    con: duckdb.DuckDBPyConnection,
    layout: LakeLayout,
    *,
    corpus_root: Path,
    all_corpora: bool,
) -> LakeReader | LakeUnavailable:
    """Attach the published lake ``READ_ONLY`` for ``query``, or say why not.

    Never installs anything: a missing extension is a reason to fall back.
    Must run before the sandbox locks the connection, because ``ATTACH``
    is one of the statements the lockdown refuses.
    """
    import duckdb as _duckdb

    if not layout.exists():
        return LakeUnavailable(f"no lake at {layout.root} (run `atif-sql lake rebuild`)")
    if not ducklake_extension_installed(con):
        return LakeUnavailable(f"the {DUCKLAKE_EXTENSION} extension is not installed")
    try:
        con.execute(f"LOAD {DUCKLAKE_EXTENSION};")
        _attach(con, layout.reader_catalog_path, layout.data_dir, read_only=True)
    except _duckdb.Error as exc:
        return LakeUnavailable(f"the lake at {layout.root} did not attach: {exc}")
    stale = lake_info_mismatches(_read_info(con))
    known = _read_corpora(con)
    reason: str | None = None
    if stale:
        reason = f"the lake's schema is stale ({', '.join(stale)}); materialize rebuilds it"
    elif not all_corpora:
        current = known.get(corpus_root.name)
        if current is None:
            reason = f"the lake holds no corpus {corpus_root.name!r}"
        elif current.root.resolve() != corpus_root.resolve():
            reason = f"the lake's corpus {corpus_root.name!r} is {current.root}, not {corpus_root}"
    if reason is not None:
        _detach(con)
        return LakeUnavailable(reason)
    return LakeReader(
        corpus=None if all_corpora else corpus_root.name,
        grants=_snapshot_files(con),
        corpora=tuple(sorted(known)),
        corpus_roots=tuple(known[name].root for name in sorted(known)),
    )


def register_lake_raw(con: duckdb.DuckDBPyConnection, reader: LakeReader) -> RawSources:
    """Bind every raw relation the views read as a view over its lake table.

    Scoped to ``reader.corpus`` unless it is ``None``. The corpus name enters
    the view text through :func:`sql_literal` (``CREATE VIEW`` cannot be
    prepared). Nothing is loaded eagerly: every view is a lake scan at
    caller-query time.
    """
    from atif_duck.infrastructure.registry import RawSources

    where = (
        SqlFragment("")
        if reader.corpus is None
        else SqlFragment(f" WHERE {CORPUS_COLUMN} = {sql_literal(reader.corpus)}")
    )
    for table in LAKE_TABLES:
        con.execute(
            f"CREATE OR REPLACE VIEW {table.relation} AS {READER_SELECT_SQL[table.name]}{where};"  # nosec B608 - constants; the corpus is a sql_literal
        )
    # The four relations every view reads, each a SELECT over the spine
    # relations just bound (so already scoped to the corpus).
    for relation, select in LAKE_READER_COMPAT_SQL.items():
        con.execute(f"CREATE OR REPLACE VIEW {relation} AS {select};")  # nosec B608 - module constants only
    return RawSources(
        lazy_read_paths=reader.grants,
        lake_corpus=reader.corpus,
        from_lake=True,
    )


# ---------------------------------------------------------------------------
# Verify
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LakeMismatch:
    """One (table, session) whose lake rows differ from its artifacts' rows."""

    corpus: str
    table: str
    session_id: str
    artifact_rows: int
    lake_rows: int


@dataclass(frozen=True, slots=True)
class VerifyReport:
    """What ``lake verify`` compared and what differed."""

    stale: tuple[str, ...]
    corpora: tuple[tuple[str, int], ...]
    mismatches: tuple[LakeMismatch, ...]
    #: The sessions whose stored document could not be staged for the
    #: comparison. Each is a difference: the corpus holds the session and the
    #: lake cannot hold what its document says.
    refused: tuple[RefusedSession, ...] = ()

    @property
    def clean(self) -> bool:
        """True when the schema is current, every session matched and none was refused."""
        return not self.stale and not self.mismatches and not self.refused


def _hashes(
    con: duckdb.DuckDBPyConnection, sql: SqlFragment, params: list[Any]
) -> dict[str, tuple[int, int]]:
    return {str(k): (int(n), int(h or 0)) for k, n, h in con.execute(sql, params).fetchall()}


def verify_lake(
    layout: LakeLayout,
    corpora: Sequence[LakeCorpus] | None = None,
    *,
    memory_limit_bytes: int | None = None,
    batch_size: int = DEFAULT_LOAD_BATCH_SIZE,
    stage_workers: int = 1,
    stage_worker_setup: Callable[[], None] | None = None,
) -> VerifyReport:
    """Compare every session's rows, table by table, between the lake and its artifacts.

    Per (table, session): the row count and an order-free content hash
    (``sum(hash(columns))``) of the lake rows against the same over the
    registry's raw relation for that corpus, bound batch by batch exactly as
    a load binds it: every session staged from its stored document, so the
    spine rows are the ones the loader would write now. A session's own
    old-layout parquet is never read here, which is what lets ``corpus slim``
    delete it once this comes back clean. A session present on one side only
    differs by construction, and so does a session whose document cannot be
    staged at all: it is in :attr:`VerifyReport.refused`, whether or not the
    lake holds rows for it. Reads the published catalog, so it needs no lock
    and can run beside a writer (a write that lands mid-verify can show up as
    a difference; run it again).
    """
    if not layout.exists():
        return VerifyReport(stale=("no lake",), corpora=(), mismatches=())
    from atif_duck.infrastructure.registry import register_raw

    mismatches: list[LakeMismatch] = []
    checked: list[tuple[str, int]] = []
    refused: list[RefusedSession] = []
    with _writer_connection(memory_limit_bytes) as con, contextlib.ExitStack() as stack:
        _attach(con, layout.reader_catalog_path, layout.data_dir, read_only=True)
        stale = lake_info_mismatches(_read_info(con))
        known = _read_corpora(con)
        targets = list(corpora) if corpora is not None else list(known.values())
        if stale:
            return VerifyReport(stale=stale, corpora=(), mismatches=())
        staging = stack.enter_context(
            _stage_pool(
                Staging.beside(layout, workers=stage_workers, worker_setup=stage_worker_setup)
            )
        )
        for corpus in sorted(targets, key=lambda c: c.name):
            ids = corpus_session_ids(corpus.root)
            batches = [ids[i : i + batch_size] for i in range(0, len(ids), batch_size)] or [[]]
            artifacts: dict[str, dict[str, tuple[int, int]]] = {t.name: {} for t in LAKE_TABLES}
            for batch in batches:
                with _staged_columnar(staging, corpus.root) as stage:
                    register_raw(con, corpus.root, session_ids=batch, stage_columnar=stage)
                    for table in LAKE_TABLES:
                        artifacts[table.name].update(
                            _hashes(con, ARTIFACT_HASH_SQL[table.name], [])
                        )
                    refused.extend(stage.refused)
            sessions: set[str] = {
                left_out.session_id for left_out in refused if left_out.corpus == corpus.name
            }
            for table in LAKE_TABLES:
                artifact = artifacts[table.name]
                lake = _hashes(con, LAKE_HASH_SQL[table.name], [corpus.name])
                sessions.update(artifact)
                sessions.update(lake)
                for session_id in sorted(set(artifact) | set(lake)):
                    left, right = artifact.get(session_id), lake.get(session_id)
                    if left != right:
                        mismatches.append(
                            LakeMismatch(
                                corpus=corpus.name,
                                table=table.name,
                                session_id=session_id,
                                artifact_rows=left[0] if left else 0,
                                lake_rows=right[0] if right else 0,
                            )
                        )
            checked.append((corpus.name, len(sessions)))
    return VerifyReport(
        stale=(), corpora=tuple(checked), mismatches=tuple(mismatches), refused=tuple(refused)
    )


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LakeStatus:
    """What ``lake status`` (and the lake block of ``status``) reports."""

    root: Path
    present: bool
    extension_installed: bool
    stale: tuple[str, ...] = ()
    schema: dict[str, str] = field(default_factory=dict)
    corpora: tuple[tuple[str, str, str, int], ...] = ()
    snapshots: int = 0
    data_files: int = 0
    delete_files: int = 0
    data_bytes: int = 0
    last_write: str | None = None
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        """JSON-ready form."""
        return {
            "root": str(self.root),
            "present": self.present,
            "extension_installed": self.extension_installed,
            "schema_current": self.present and not self.stale and self.error is None,
            "stale": list(self.stale),
            "schema": self.schema,
            "corpora": [
                {"corpus": name, "agent": agent, "corpus_root": root, "sessions": sessions}
                for name, agent, root, sessions in self.corpora
            ],
            "snapshots": self.snapshots,
            "data_files": self.data_files,
            "delete_files": self.delete_files,
            "data_bytes": self.data_bytes,
            "last_write": self.last_write,
            "error": self.error,
        }


def lake_status(layout: LakeLayout) -> LakeStatus:
    """Read the published catalog: schema identity, corpora, snapshots, files, last write."""
    import duckdb

    con = duckdb.connect()
    try:
        installed = ducklake_extension_installed(con)
        if not layout.exists() or not installed:
            return LakeStatus(
                root=layout.root, present=layout.exists(), extension_installed=installed
            )
        try:
            con.execute(f"LOAD {DUCKLAKE_EXTENSION};")
            _attach(con, layout.reader_catalog_path, layout.data_dir, read_only=True)
            info = _read_info(con)
            known = _read_corpora(con)
            counts = dict(
                con.execute(
                    f"SELECT {CORPUS_COLUMN}, count(*) FROM {LAKE_ALIAS}.session_meta GROUP BY 1"  # noqa: S608  # nosec B608 - constants only
                ).fetchall()
            )
            snap = con.execute(
                f"SELECT count(*), max(snapshot_time) FROM ducklake_snapshots({sql_literal(LAKE_ALIAS)})"  # noqa: S608  # nosec B608 - constants only
            ).fetchone()
            files = con.execute(
                f"SELECT count(*), coalesce(sum(file_size_bytes), 0) FROM {LAKE_METADATA_ALIAS}.ducklake_data_file WHERE end_snapshot IS NULL"  # noqa: S608  # nosec B608 - constants only
            ).fetchone()
            deletes = con.execute(
                f"SELECT count(*) FROM {LAKE_METADATA_ALIAS}.ducklake_delete_file WHERE end_snapshot IS NULL"  # noqa: S608  # nosec B608 - constants only
            ).fetchone()
        except duckdb.Error as exc:
            return LakeStatus(
                root=layout.root, present=True, extension_installed=installed, error=str(exc)
            )
        return LakeStatus(
            root=layout.root,
            present=True,
            extension_installed=True,
            stale=lake_info_mismatches(info),
            schema=info,
            corpora=tuple(
                (name, corpus.agent, str(corpus.root), int(counts.get(name, 0)))
                for name, corpus in sorted(known.items())
            ),
            snapshots=int(snap[0]) if snap else 0,
            last_write=snap[1].isoformat() if snap and snap[1] is not None else None,
            data_files=int(files[0]) if files else 0,
            data_bytes=int(files[1]) if files else 0,
            delete_files=int(deletes[0]) if deletes else 0,
        )
    finally:
        con.close()


# ---------------------------------------------------------------------------
# Compact
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CompactReport:
    """File and snapshot counts before and after ``lake compact``."""

    files_before: int
    files_after: int
    snapshots_before: int
    snapshots_after: int
    seconds: float
    #: What compacting the text index came to; ``None`` when it was not asked for.
    text_index: TextIndexOutcome | None = None


def _snapshot_count(con: duckdb.DuckDBPyConnection) -> int:
    row = con.execute(
        f"SELECT count(*) FROM ducklake_snapshots({sql_literal(LAKE_ALIAS)})"  # noqa: S608  # nosec B608 - constants only
    ).fetchone()
    return int(row[0]) if row else 0


def compact_lake(
    layout: LakeLayout,
    *,
    expire_older_than_days: int = 30,
    lock_timeout_seconds: float = DEFAULT_LOCK_TIMEOUT_SECONDS,
    memory_limit_bytes: int | None = None,
    text_index: TextIndexConfig | None = None,
) -> CompactReport:
    """Merge small files, rewrite delete-heavy ones, expire old snapshots, remove unreferenced files.

    Snapshots older than ``expire_older_than_days`` are expired; the files
    only they referenced, and any orphaned file, are then removed once
    :data:`CLEANUP_GRACE_HOURS` old, so a reader holding the previous
    published catalog keeps every file it names.

    With ``text_index``, the text index is caught up before the lake's files
    are touched, and compacted after (its fragments merged, its index deltas
    folded into one, versions older than the same grace removed). The file
    work changes no row but adds snapshots, so the index's state is moved to
    the newest one: otherwise expiring the old snapshots would leave it
    behind with no change feed to catch up from.
    """
    if not layout.exists():
        msg = f"no lake at {layout.root}"
        raise LakeError(msg)
    started = time.perf_counter()
    alias = sql_literal(LAKE_ALIAS)
    text_outcome: TextIndexOutcome | None = None
    with writer_lock(layout, timeout_seconds=lock_timeout_seconds):
        if text_index is not None:
            from atif_duck.infrastructure.text_index import sync_text_index_locked

            text_outcome = sync_text_index_locked(
                layout, text_index, memory_limit_bytes=memory_limit_bytes
            )
        with _writer_connection(memory_limit_bytes) as con:
            _attach(con, layout.catalog_path, layout.data_dir, read_only=False)
            files_before, snapshots_before = _count_live_files(con), _snapshot_count(con)
            with _file_maintenance(con):
                con.execute(f"CALL ducklake_merge_adjacent_files({alias});")
                con.execute(f"CALL ducklake_rewrite_data_files({alias});")
                con.execute(f"CALL ducklake_merge_adjacent_files({alias});")
            con.execute(
                f"CALL ducklake_expire_snapshots({alias}, older_than => now() - INTERVAL {int(expire_older_than_days)} DAY);"
            )
            con.execute(
                f"CALL ducklake_cleanup_old_files({alias}, older_than => now() - INTERVAL {int(CLEANUP_GRACE_HOURS)} HOUR);"
            )
            con.execute(
                f"CALL ducklake_delete_orphaned_files({alias}, older_than => now() - INTERVAL {int(CLEANUP_GRACE_HOURS)} HOUR);"
            )
            files_after, snapshots_after = _count_live_files(con), _snapshot_count(con)
            _detach(con)
        _publish_reader_catalog(layout)
        if text_index is not None and text_outcome is not None:
            from atif_duck.infrastructure.text_index import (
                OUTCOME_CURRENT,
                compact_text_index_locked,
            )

            if text_outcome.state == OUTCOME_CURRENT:
                text_outcome = compact_text_index_locked(
                    layout, text_index, restamp=True, memory_limit_bytes=memory_limit_bytes
                )
    return CompactReport(
        files_before=files_before,
        files_after=files_after,
        snapshots_before=snapshots_before,
        snapshots_after=snapshots_after,
        seconds=time.perf_counter() - started,
        text_index=text_outcome,
    )


__all__ = [
    "CLEANUP_GRACE_HOURS",
    "DEFAULT_LOAD_BATCH_SIZE",
    "DEFAULT_LOCK_TIMEOUT_SECONDS",
    "DEFAULT_STAGE_WORKERS",
    "DEFAULT_SYNC_BATCH_SIZE",
    "DEFAULT_WRITER_MEMORY_BYTES",
    "DUCKLAKE_EXTENSION",
    "CompactReport",
    "DuckLakeSessionSink",
    "LakeCorpus",
    "LakeCorpusConflictError",
    "LakeError",
    "LakeExtensionMissingError",
    "LakeLayout",
    "LakeLockTimeoutError",
    "LakeMismatch",
    "LakeReader",
    "LakeStatus",
    "LakeUnavailable",
    "RebuildReport",
    "RefusedSession",
    "SessionStagingError",
    "Staging",
    "VerifyReport",
    "attach_lake_for_query",
    "compact_lake",
    "corpus_agent",
    "corpus_session_ids",
    "ducklake_extension_installed",
    "install_ducklake_extension",
    "lake_status",
    "load_ducklake",
    "rebuild_lake",
    "register_lake_raw",
    "registered_corpora",
    "verify_lake",
    "writer_lock",
]

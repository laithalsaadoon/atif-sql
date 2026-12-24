# SPDX-License-Identifier: Apache-2.0

"""The text index's I/O: build it from the lake, keep it current, compact it, verify it, report on it.

:mod:`atif_duck.domain.text_index` declares what the index holds. This module
writes and reads it::

    <lake root>/text/passages.lance   one Lance dataset, every corpus
    <lake root>/text/state.json       what it was built with, and the lake position consumed

The dataset is written through DuckDB's ``lance`` extension, and every write
is SQL from the lake's tables into the dataset, so no transcript text passes
through Python. A writer reads the lake's PUBLISHED catalog, the one a query
attaches, so the index reflects what a reader of the lake sees.

Who writes
----------
Every writer holds the lake's writer lock (``<root>.lock``), so two never
meet:

* ``materialize``: after each lake sync batch the session sink calls
  :func:`sync_text_index_locked`, which replaces the passages of the sessions
  the lake changed since the state file's snapshot, then folds them into the
  index. The command runs :func:`sync_text_index` once more at the end, which
  is what catches up a store an earlier pass left behind.
* ``lake rebuild``: :func:`sync_text_index_locked` over the fresh lake,
  before the directory swap.
* ``lake compact``: :func:`compact_text_index_locked`.

A failure here never fails the lake write that called it: the state file
stays at the last snapshot it consumed, and the next sync reads every session
the lake changed since.

The extension
-------------
Nothing here installs the lance extension. ``atif-sql lake rebuild`` does
(:func:`install_lance_for_text_index`), beside ducklake; every other entry
point loads it when it is installed and reports ``extension_missing`` when it
is not, and the lake works the same either way.

Readers
-------
``search_text`` (:mod:`atif_duck.infrastructure.text_search`) reads the
dataset by path. Appended rows are searchable before the index covers them
(a flat scan of the new fragment), and deleted rows stop matching at once.
``VACUUM LANCE`` removes versions older than
:data:`TEXT_VERSION_RETENTION_SECONDS`, which is the lake's own cleanup grace
and what the embeddings store keeps: a reader that has read a manifest
and not yet opened a fragment it names when the cleanup runs fails that
read, and running it again reads the current version.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger

from atif_duck.domain.sql_literal import SqlFragment, sql_literal
from atif_duck.domain.text_index import (
    CHANGED_SESSIONS_SQL,
    COUNT_PASSAGES_SQL,
    CREATE_PASSAGES_SQL,
    DEFAULT_RESULT_CHARS,
    DELETE_CORPUS_SQL,
    DELETE_SESSIONS_SQL,
    INDEX_NAME,
    INDEX_OPTIONS_SQL,
    LAKE_CORPORA_SQL,
    PASSAGES_DATASET,
    SET_SYNC_SESSIONS_SQL,
    STATE_BEHIND,
    STATE_EXTENSION_MISSING,
    STATE_FILE,
    STATE_NO_INDEX,
    STATE_READY,
    STORED_HASH_SQL,
    TEXT_ALIAS,
    TEXT_COLUMN,
    TEXT_DIR,
    SyncPlan,
    TextIndexIdentity,
    TextIndexState,
    expected_hash_sql,
    identity_matches,
    insert_corpus_sql,
    insert_sessions_sql,
    parse_state,
    passage_params,
    plan_sync,
)
from atif_duck.infrastructure.lake import (
    CLEANUP_GRACE_HOURS,
    DEFAULT_LOCK_TIMEOUT_SECONDS,
    DEFAULT_WRITER_MEMORY_BYTES,
    LakeLayout,
    LakeReader,
    attach_lake_for_query,
    writer_lock,
)
from atif_duck.infrastructure.lake_steps import SNAPSHOT_RANGE_SQL
from atif_duck.infrastructure.registry import (
    LANCE_EXTENSION,
    install_lance_extension,
    lance_extension_installed,
)

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence

    import duckdb

#: ``VACUUM LANCE`` removes versions created longer ago than this: the lake's
#: cleanup grace. The embeddings store keeps its versions as long, and
#: atif-cli's ``test_search_cli.py`` holds the two numbers together, since
#: this package cannot import that one.
TEXT_VERSION_RETENTION_SECONDS: int = CLEANUP_GRACE_HOURS * 3600

#: DuckDB threads for a text index write. The source rows hold whole tool
#: results, and each thread holds its own row groups of them, so fewer
#: threads than the lake writer's four keep a whole-corpus build inside the
#: writer's memory cap. Set AFTER the lance extension is loaded: DuckDB
#: loads the extension's file on its own threads, and with two the load took
#: a second where the default took a seventh of one (measured on 2.0.1).
_TEXT_THREADS: int = 2

#: How many delta indexes ``lake compact`` folds into one: more than a store
#: accumulates, since every materialize batch adds one.
_MERGE_ALL_DELTAS: int = 1_000_000

#: What a sync that did not run is called in a report.
OUTCOME_CURRENT: str = "current"
OUTCOME_EXTENSION_MISSING: str = STATE_EXTENSION_MISSING
OUTCOME_BEHIND: str = STATE_BEHIND
OUTCOME_NO_LAKE: str = "no_lake"


@dataclass(frozen=True, slots=True)
class TextIndexLayout:
    """The paths of one text index directory. Pure path arithmetic."""

    #: The directory holding the dataset and its state: ``<lake root>/text``.
    text_dir: Path

    @classmethod
    def under(cls, lake_root: Path) -> TextIndexLayout:
        """The text index of the lake at ``lake_root``."""
        return cls(lake_root / TEXT_DIR)

    @property
    def dataset_path(self) -> Path:
        """The Lance dataset ``search_text`` reads by path."""
        return self.text_dir / PASSAGES_DATASET

    @property
    def state_path(self) -> Path:
        """The state file."""
        return self.text_dir / STATE_FILE

    def exists(self) -> bool:
        """True when a dataset is there with a state file that reads.

        What ``status`` reports as an index: a dataset whose state file is
        missing or unreadable is ``no_index`` there, so ``search`` refuses it
        too, and the next ``materialize`` rebuilds it.
        """
        return self.dataset_path.is_dir() and read_state(self) is not None


@dataclass(frozen=True, slots=True)
class TextIndexConfig:
    """How a writer builds passages.

    ``ATIF_SQL_TEXT_INDEX_RESULT_CHARS`` and ``ATIF_SQL_AUTHOR_PREFIX_RULES``:
    the rules decide each passage's ``kind``, so a change of either rebuilds
    the index.
    """

    result_chars: int = DEFAULT_RESULT_CHARS
    author_prefix_rules: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class TextIndexOutcome:
    """What one sync, build or compaction of the text index came to.

    ``state`` is :data:`OUTCOME_CURRENT` when the index reflects the lake
    afterwards, :data:`OUTCOME_EXTENSION_MISSING` when the lance extension is
    not installed (nothing was read or written), :data:`OUTCOME_NO_LAKE` when
    there is no usable lake to read, and :data:`OUTCOME_BEHIND` when a
    statement raised: ``error`` then holds the first line of what it said,
    and the state file is where it was, behind the lake.
    """

    state: str
    passages: int = 0
    #: Sessions whose passages this call replaced one by one.
    sessions: int = 0
    #: Corpora this call loaded whole.
    corpora_loaded: int = 0
    rebuilt: bool = False
    seconds: float = 0.0
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        """JSON-ready form."""
        return {
            "state": self.state,
            "passages": self.passages,
            "sessions_replaced": self.sessions,
            "corpora_loaded": self.corpora_loaded,
            "rebuilt": self.rebuilt,
            "seconds": round(self.seconds, 3),
            "error": self.error,
        }

    def summary(self) -> str:
        """One phrase for a report line."""
        if self.state == OUTCOME_CURRENT:
            return f"current ({self.passages:,} passages)"
        if self.state == OUTCOME_EXTENSION_MISSING:
            return (
                f"extension_missing (the {LANCE_EXTENSION} DuckDB extension is not installed; "
                "`atif-sql lake rebuild` installs it)"
            )
        if self.state == OUTCOME_NO_LAKE:
            return f"no_lake ({self.error})" if self.error else OUTCOME_NO_LAKE
        return f"behind ({self.error}); the next materialize catches it up"


# ---------------------------------------------------------------------------
# State file
# ---------------------------------------------------------------------------


def read_state(layout: TextIndexLayout) -> TextIndexState | None:
    """The state file, or ``None`` when it is absent or is not one."""
    try:
        payload = json.loads(layout.state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return parse_state(payload)


def _write_state(layout: TextIndexLayout, state: TextIndexState) -> None:
    """Write the state file through a temporary name, so a reader sees the old one or the new."""
    layout.text_dir.mkdir(parents=True, exist_ok=True)
    tmp = layout.text_dir / f".{STATE_FILE}.tmp-{os.getpid()}"
    tmp.write_text(json.dumps(state.as_dict(), indent=1, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(layout.state_path)


def _now_iso() -> str:
    from datetime import UTC, datetime

    return datetime.now(tz=UTC).isoformat()


# ---------------------------------------------------------------------------
# Connection
# ---------------------------------------------------------------------------


def install_lance_for_text_index() -> str | None:
    """Download the lance extension if it is absent; return why it could not be, or ``None``.

    Reaches the network, so only ``atif-sql lake rebuild`` calls it. A
    platform with no lance build, or a machine with no network, gets the
    reason back and a lake with no text index.
    """
    import duckdb

    con = duckdb.connect()
    try:
        if lance_extension_installed(con):
            return None
        logger.info("text index: installing the {} DuckDB extension", LANCE_EXTENSION)
        install_lance_extension(con)
    except duckdb.Error as exc:
        return str(exc).splitlines()[0] if str(exc) else type(exc).__name__
    finally:
        con.close()
    return None


@contextlib.contextmanager
def _connection(memory_limit_bytes: int | None) -> Generator[duckdb.DuckDBPyConnection]:
    """An in-memory connection for the text index: capped, private spill dir, no auto-install."""
    import duckdb

    spill = Path(tempfile.mkdtemp(prefix="atif-sql-text-"))
    con = duckdb.connect()
    try:
        cap = min(memory_limit_bytes or DEFAULT_WRITER_MEMORY_BYTES, DEFAULT_WRITER_MEMORY_BYTES)
        con.execute(f"SET memory_limit='{int(cap)}B'")
        con.execute(f"SET temp_directory={sql_literal(str(spill))}")
        con.execute("SET autoinstall_known_extensions=false")
        con.execute("SET autoload_known_extensions=false")
        yield con
    finally:
        con.close()
        shutil.rmtree(spill, ignore_errors=True)


@dataclass(frozen=True, slots=True)
class _LakePosition:
    """Where the published lake is: its corpora's lineages and its snapshot range."""

    corpora: dict[str, str]
    snapshot_id: int
    oldest_snapshot_id: int


def _attach_lake(con: duckdb.DuckDBPyConnection, lake: LakeLayout) -> _LakePosition | str:
    """Attach the published lake read-only and read its position, or say why not."""
    attached = attach_lake_for_query(con, lake, corpus_root=lake.root, all_corpora=True)
    if not isinstance(attached, LakeReader):
        return attached.reason
    return _read_position(con)


def _read_position(con: duckdb.DuckDBPyConnection) -> _LakePosition:
    """The position of the lake attached on ``con``."""
    corpora = {str(name): str(stamp) for name, stamp in con.execute(LAKE_CORPORA_SQL).fetchall()}
    snapshots = con.execute(SNAPSHOT_RANGE_SQL).fetchall()
    oldest, newest = snapshots[0] if snapshots else (None, None)
    return _LakePosition(
        corpora=corpora,
        snapshot_id=int(newest) if newest is not None else 0,
        oldest_snapshot_id=int(oldest) if oldest is not None else 0,
    )


def _load_lance(con: duckdb.DuckDBPyConnection) -> None:
    """``LOAD lance``, then drop to :data:`_TEXT_THREADS` for the statements that follow."""
    con.execute(f"LOAD {LANCE_EXTENSION};")
    con.execute(f"SET threads={int(_TEXT_THREADS)}")


def _attach_text(con: duckdb.DuckDBPyConnection, text_dir: Path) -> None:
    """Load the lance extension and attach ``text_dir`` as :data:`TEXT_ALIAS`.

    ``ATTACH`` cannot be prepared, so the path enters through
    :func:`sql_literal`.
    """
    text_dir.mkdir(parents=True, exist_ok=True)
    _load_lance(con)
    con.execute(f"ATTACH {sql_literal(str(text_dir))} AS {TEXT_ALIAS} (TYPE LANCE);")


def _create_index_sql(dataset: Path) -> SqlFragment:
    return SqlFragment(
        f"CREATE INDEX {INDEX_NAME} ON {sql_literal(str(dataset))} ({TEXT_COLUMN}) "
        f"USING INVERTED WITH ({INDEX_OPTIONS_SQL});"
    )


def _index_upkeep_sql(dataset: Path) -> SqlFragment:
    """Fold the rows appended since the last upkeep into the index, as one delta."""
    return SqlFragment(
        f"ALTER INDEX {INDEX_NAME} ON {sql_literal(str(dataset))} OPTIMIZE WITH (mode = 'append');"
    )


def _index_merge_sql(dataset: Path) -> SqlFragment:
    """Fold every delta the syncs left into one index."""
    return SqlFragment(
        f"ALTER INDEX {INDEX_NAME} ON {sql_literal(str(dataset))} OPTIMIZE WITH "
        f"(mode = 'merge', num_indices_to_merge = {int(_MERGE_ALL_DELTAS)});"
    )


def _passage_counts(con: duckdb.DuckDBPyConnection) -> dict[str, int]:
    return {str(name): int(count) for name, count in con.execute(COUNT_PASSAGES_SQL).fetchall()}


def _first_line(exc: BaseException) -> str:
    text = str(exc)
    return text.splitlines()[0] if text else type(exc).__name__


# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _Work:
    """What a sync did, counted as it goes."""

    sessions: int = 0
    corpora_loaded: int = 0
    rebuilt: bool = False
    wrote: bool = False
    counts: dict[str, int] = field(default_factory=dict[str, int])


def _load_corpus(con: duckdb.DuckDBPyConnection, corpus: str, config: TextIndexConfig) -> None:
    con.execute(
        insert_corpus_sql(config.author_prefix_rules), passage_params(corpus, config.result_chars)
    ).fetchall()


def _sweep_staging(layout: TextIndexLayout) -> None:
    """Remove the ``text.build-<pid>`` and ``text.old-<pid>`` directories an earlier build left.

    The caller holds the writer lock, so no build is running.
    """
    for suffix in ("build", "old"):
        for entry in layout.text_dir.parent.glob(f"{TEXT_DIR}.{suffix}-*"):
            shutil.rmtree(entry, ignore_errors=True)


def _build(
    con: duckdb.DuckDBPyConnection,
    layout: TextIndexLayout,
    position: _LakePosition,
    config: TextIndexConfig,
) -> _Work:
    """Build a whole dataset beside the live one, then swap the directory in.

    The index is created after the rows are in: one build over the whole
    dataset, where an index created first would take every corpus as a delta.
    A reader of the old dataset keeps it until the swap.
    """
    _sweep_staging(layout)
    staged = TextIndexLayout(layout.text_dir.with_name(f"{TEXT_DIR}.build-{os.getpid()}"))
    try:
        _attach_text(con, staged.text_dir)
        con.execute(CREATE_PASSAGES_SQL)
        for corpus in sorted(position.corpora):
            _load_corpus(con, corpus, config)
        con.execute(_create_index_sql(staged.dataset_path)).fetchall()
        counts = _passage_counts(con)
        con.execute(f"DETACH {TEXT_ALIAS};")
        _write_state(staged, _state(position, config, counts))
        old = layout.text_dir.with_name(f"{TEXT_DIR}.old-{os.getpid()}")
        if layout.text_dir.exists():
            layout.text_dir.replace(old)
        staged.text_dir.replace(layout.text_dir)
        shutil.rmtree(old, ignore_errors=True)
    except BaseException:
        shutil.rmtree(staged.text_dir, ignore_errors=True)
        raise
    return _Work(corpora_loaded=len(position.corpora), rebuilt=True, wrote=True, counts=counts)


def _state(
    position: _LakePosition, config: TextIndexConfig, counts: dict[str, int]
) -> TextIndexState:
    return TextIndexState(
        identity=TextIndexIdentity.current(config.result_chars, config.author_prefix_rules),
        snapshot_id=position.snapshot_id,
        corpora=dict(position.corpora),
        passages={name: counts.get(name, 0) for name in sorted(position.corpora)},
        updated_at=_now_iso(),
    )


def _apply(
    con: duckdb.DuckDBPyConnection,
    layout: TextIndexLayout,
    plan: SyncPlan,
    state: TextIndexState,
    position: _LakePosition,
    config: TextIndexConfig,
) -> _Work:
    """Catch the live dataset up in place: drop, reload and replace what ``plan`` names."""
    work = _Work(counts=dict(state.passages))
    _attach_text(con, layout.text_dir)
    for corpus in plan.drop:
        con.execute(DELETE_CORPUS_SQL, [corpus]).fetchall()
        work.wrote = True
    for corpus in plan.reload:
        con.execute(DELETE_CORPUS_SQL, [corpus]).fetchall()
        _load_corpus(con, corpus, config)
        work.corpora_loaded += 1
        work.wrote = True
    for corpus in plan.changed:
        ids = [
            str(row[0])
            for row in con.execute(
                CHANGED_SESSIONS_SQL, [state.snapshot_id + 1, position.snapshot_id, corpus]
            ).fetchall()
        ]
        if not ids:
            continue
        con.execute(SET_SYNC_SESSIONS_SQL, [ids])
        con.execute(DELETE_SESSIONS_SQL, [corpus]).fetchall()
        con.execute(
            insert_sessions_sql(config.author_prefix_rules),
            passage_params(corpus, config.result_chars),
        ).fetchall()
        work.sessions += len(ids)
        work.wrote = True
    if work.wrote:
        con.execute(_index_upkeep_sql(layout.dataset_path)).fetchall()
        work.counts = _passage_counts(con)
    _write_state(layout, _state(position, config, work.counts))
    return work


def sync_text_index_locked(
    lake: LakeLayout,
    config: TextIndexConfig,
    *,
    memory_limit_bytes: int | None = None,
) -> TextIndexOutcome:
    """Make the text index reflect the published lake. The caller holds the writer lock.

    Builds the dataset when there is none or it was built another way,
    otherwise replaces what the lake changed since the state file's snapshot
    (:func:`atif_duck.domain.text_index.plan_sync`). Never raises for a
    failed write: the outcome says ``behind`` and the state file is where it
    was, so the next call starts from the same snapshot.
    """
    import duckdb

    started = time.perf_counter()
    layout = TextIndexLayout.under(lake.root)

    def outcome(
        state: str, work: _Work | None = None, error: str | None = None
    ) -> TextIndexOutcome:
        done = work or _Work()
        return TextIndexOutcome(
            state=state,
            passages=sum(done.counts.values()),
            sessions=done.sessions,
            corpora_loaded=done.corpora_loaded,
            rebuilt=done.rebuilt,
            seconds=time.perf_counter() - started,
            error=error,
        )

    try:
        with _connection(memory_limit_bytes) as con:
            if not lance_extension_installed(con):
                return outcome(OUTCOME_EXTENSION_MISSING)
            position = _attach_lake(con, lake)
            if isinstance(position, str):
                return outcome(OUTCOME_NO_LAKE, error=position)
            state = read_state(layout)
            plan = plan_sync(
                state,
                result_chars=config.result_chars,
                author_prefix_rules=config.author_prefix_rules,
                lake_corpora=position.corpora,
                snapshot_id=position.snapshot_id,
                oldest_snapshot_id=position.oldest_snapshot_id,
                dataset_present=layout.dataset_path.is_dir(),
            )
            if plan.rebuild or state is None:
                work = _build(con, layout, position, config)
            elif plan.idle:
                work = _Work(counts=dict(state.passages))
            else:
                work = _apply(con, layout, plan, state, position, config)
    except (duckdb.Error, OSError, RuntimeError) as exc:
        logger.warning("text index: {} is behind the lake: {}", layout.text_dir, _first_line(exc))
        return outcome(OUTCOME_BEHIND, error=_first_line(exc))
    if work.wrote:
        logger.info(
            "text index: {} passages ({} session(s) replaced, {} corpora loaded{})",
            sum(work.counts.values()),
            work.sessions,
            work.corpora_loaded,
            ", rebuilt" if work.rebuilt else "",
        )
    return outcome(OUTCOME_CURRENT, work)


def sync_text_index(
    lake: LakeLayout,
    config: TextIndexConfig,
    *,
    lock_timeout_seconds: float = DEFAULT_LOCK_TIMEOUT_SECONDS,
    memory_limit_bytes: int | None = None,
) -> TextIndexOutcome:
    """:func:`sync_text_index_locked` under the lake's writer lock.

    A lock another writer holds past the timeout is a ``behind`` outcome, not
    an exception: the index stays behind and the next call catches up.
    """
    from atif_duck.infrastructure.lake import LakeLockTimeoutError

    if not lake.exists():
        return TextIndexOutcome(state=OUTCOME_NO_LAKE, error=f"no lake at {lake.root}")
    try:
        with writer_lock(lake, timeout_seconds=lock_timeout_seconds):
            return sync_text_index_locked(lake, config, memory_limit_bytes=memory_limit_bytes)
    except LakeLockTimeoutError as exc:
        return TextIndexOutcome(state=OUTCOME_BEHIND, error=_first_line(exc))


# ---------------------------------------------------------------------------
# Compact
# ---------------------------------------------------------------------------


def compact_text_index_locked(
    lake: LakeLayout,
    config: TextIndexConfig,
    *,
    restamp: bool = False,
    memory_limit_bytes: int | None = None,
) -> TextIndexOutcome:
    """Fold the index's deltas into one, compact the dataset, remove old versions.

    The caller holds the writer lock. Each step is tried whatever the one
    before it did, and a failure is logged: a dataset that is not compacted
    is slower, not wrong.

    ``restamp`` moves the state file to the lake's newest snapshot first. It
    is for ``lake compact``, which syncs the index, then merges and rewrites
    the lake's files (which changes no row and adds snapshots), then calls
    this: without it the index would read as behind, and after the old
    snapshots expire it would reload every corpus to catch up with nothing.
    """
    import duckdb

    started = time.perf_counter()
    layout = TextIndexLayout.under(lake.root)
    state = read_state(layout)
    if state is None or not layout.dataset_path.is_dir():
        return TextIndexOutcome(state=OUTCOME_BEHIND, error="no text index to compact")
    errors: list[str] = []
    counts = dict(state.passages)
    try:
        with _connection(memory_limit_bytes) as con:
            if not lance_extension_installed(con):
                return TextIndexOutcome(state=OUTCOME_EXTENSION_MISSING)
            if restamp:
                position = _attach_lake(con, lake)
                if isinstance(position, str):
                    return TextIndexOutcome(state=OUTCOME_NO_LAKE, error=position)
                _write_state(layout, _state(position, config, counts))
            _load_lance(con)
            dataset = sql_literal(str(layout.dataset_path))
            # The index first: Lance does not merge fragments that sit under
            # different index deltas, so a compaction before the merge finds
            # nothing to do and the pass's fragments wait for the next run.
            for label, statement in (
                ("index upkeep", _index_upkeep_sql(layout.dataset_path)),
                ("index merge", _index_merge_sql(layout.dataset_path)),
                ("compaction", SqlFragment(f"OPTIMIZE {dataset};")),
                (
                    "cleanup",
                    SqlFragment(
                        f"VACUUM LANCE {dataset} WITH "
                        f"(older_than_seconds = {int(TEXT_VERSION_RETENTION_SECONDS)});"
                    ),
                ),
            ):
                try:
                    con.execute(statement).fetchall()
                except duckdb.Error as exc:
                    logger.warning("text index: {} failed: {}", label, _first_line(exc))
                    errors.append(f"{label}: {_first_line(exc)}")
    except (duckdb.Error, OSError, RuntimeError) as exc:
        errors.append(_first_line(exc))
    return TextIndexOutcome(
        state=OUTCOME_BEHIND if errors else OUTCOME_CURRENT,
        passages=sum(counts.values()),
        seconds=time.perf_counter() - started,
        error="; ".join(errors) or None,
    )


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TextIndexStatus:
    """What ``status`` and ``lake status`` report under ``text_search``."""

    #: ``ready``, ``behind``, ``no_index`` or ``extension_missing``.
    state: str
    note: str
    dataset: Path
    extension_installed: bool
    #: ``{corpus: passages}`` as of the last write.
    passages: dict[str, int] = field(default_factory=dict[str, int])
    #: The lake snapshot the index reflects, and the lake's newest.
    snapshot_id: int | None = None
    lake_snapshot_id: int | None = None
    updated_at: str | None = None

    def as_dict(self) -> dict[str, Any]:
        """JSON-ready form."""
        return {
            "text_search": self.state,
            "note": self.note,
            "dataset": str(self.dataset),
            "lance_extension_installed": self.extension_installed,
            "passages": sum(self.passages.values()),
            "passages_by_corpus": dict(sorted(self.passages.items())),
            "snapshot_id": self.snapshot_id,
            "lake_snapshot_id": self.lake_snapshot_id,
            "updated_at": self.updated_at,
        }


#: What a stale identity reads as in a report.
_OTHER_SETTINGS: str = (
    "built with other index settings and answers from what it holds; the next "
    "`atif-sql materialize` rebuilds it"
)


def _lag(state: TextIndexState, position: _LakePosition, config: TextIndexConfig) -> str | None:
    """How far ``state`` is behind ``position``, in words, or ``None`` when it is not."""
    plan = plan_sync(
        state,
        result_chars=config.result_chars,
        author_prefix_rules=config.author_prefix_rules,
        lake_corpora=position.corpora,
        snapshot_id=position.snapshot_id,
        oldest_snapshot_id=position.oldest_snapshot_id,
        dataset_present=True,
    )
    if plan.idle:
        return None
    return (
        f"behind the lake (index at snapshot {state.snapshot_id}, lake at "
        f"{position.snapshot_id}), so sessions the lake took since are not ranked yet; the "
        "next `atif-sql materialize` catches it up"
    )


def text_index_lag(
    con: duckdb.DuckDBPyConnection, lake_root: Path, config: TextIndexConfig
) -> str | None:
    """Why the text index under ``lake_root`` is behind the lake attached on ``con``, or ``None``.

    For a command that has the lake attached already and is about to search:
    it reads the state file and two small lake tables, and opens nothing
    else. No state file is not a lag (there is no index to be behind).
    """
    state = read_state(TextIndexLayout.under(lake_root))
    if state is None:
        return None
    if not identity_matches(state, config.result_chars, config.author_prefix_rules):
        return _OTHER_SETTINGS
    return _lag(state, _read_position(con), config)


def _judge(
    con: duckdb.DuckDBPyConnection,
    lake: LakeLayout,
    state: TextIndexState,
    config: TextIndexConfig,
) -> tuple[str, str, int | None]:
    """``(state, note, lake snapshot)`` for a dataset that exists and can be loaded."""
    import duckdb

    if not identity_matches(state, config.result_chars, config.author_prefix_rules):
        return STATE_BEHIND, _OTHER_SETTINGS, None
    try:
        position = _attach_lake(con, lake)
    except duckdb.Error as exc:
        position = _first_line(exc)
    if isinstance(position, str):
        return STATE_BEHIND, f"the lake cannot be read: {position}", None
    total = sum(state.passages.values())
    lag = _lag(state, position, config)
    if lag is None:
        return STATE_READY, f"{total:,} passages", position.snapshot_id
    return STATE_BEHIND, f"{total:,} passages, {lag}", position.snapshot_id


def text_index_status(lake: LakeLayout, config: TextIndexConfig) -> TextIndexStatus:
    """Read the state file and the published lake's position; write nothing, install nothing."""
    import duckdb

    layout = TextIndexLayout.under(lake.root)
    state = read_state(layout)
    if state is not None and not layout.dataset_path.is_dir():
        state = None
    lake_snapshot: int | None = None
    con = duckdb.connect()
    try:
        con.execute("SET autoinstall_known_extensions=false")
        con.execute("SET autoload_known_extensions=false")
        installed = lance_extension_installed(con)
        if not installed:
            name = STATE_EXTENSION_MISSING
            note = (
                f"the {LANCE_EXTENSION} DuckDB extension is not installed; "
                "`atif-sql lake rebuild` installs it and builds the text index"
            )
        elif state is None:
            name = STATE_NO_INDEX
            note = "no text index; `atif-sql materialize` builds it once a lake exists"
        else:
            name, note, lake_snapshot = _judge(con, lake, state, config)
    finally:
        con.close()
    return TextIndexStatus(
        state=name,
        note=note,
        dataset=layout.dataset_path,
        extension_installed=installed,
        passages=dict(state.passages) if state is not None else {},
        snapshot_id=state.snapshot_id if state is not None else None,
        lake_snapshot_id=lake_snapshot,
        updated_at=state.updated_at if state is not None else None,
    )


# ---------------------------------------------------------------------------
# Verify
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TextMismatch:
    """One session whose stored passages differ from the ones the lake's texts make."""

    corpus: str
    session_id: str
    lake_passages: int
    stored_passages: int


@dataclass(frozen=True, slots=True)
class TextVerifyReport:
    """What ``lake verify`` found for the text index."""

    #: ``ready``, ``behind``, ``no_index`` or ``extension_missing``.
    state: str
    note: str
    corpora: tuple[tuple[str, int], ...] = ()
    mismatches: tuple[TextMismatch, ...] = ()

    @property
    def compared(self) -> bool:
        """True when the passages were read and compared."""
        return self.state in {STATE_READY, STATE_BEHIND}

    @property
    def clean(self) -> bool:
        """True when nothing differs (a store that was not compared has nothing to differ)."""
        return not self.mismatches


def _session_hashes(
    con: duckdb.DuckDBPyConnection, sql: SqlFragment, params: Sequence[object]
) -> dict[str, tuple[int, int]]:
    return {
        str(session_id): (int(count), int(digest or 0))
        for session_id, count, digest in con.execute(sql, list(params)).fetchall()
    }


def verify_text_index(
    lake: LakeLayout,
    config: TextIndexConfig,
    corpora: Sequence[str] | None = None,
    *,
    memory_limit_bytes: int | None = None,
) -> TextVerifyReport:
    """Compare the stored passages with the ones the published lake's texts make, session by session.

    Per corpus and session: the number of passages and an order-free hash of
    them, over the dataset and over the statement that fills it. Reads only;
    needs no lock. An index that is behind the lake differs by the sessions
    it has not caught up on, and the report says it is behind.
    """
    status = text_index_status(lake, config)
    if status.state in {STATE_NO_INDEX, STATE_EXTENSION_MISSING}:
        return TextVerifyReport(state=status.state, note=status.note)
    layout = TextIndexLayout.under(lake.root)
    mismatches: list[TextMismatch] = []
    checked: list[tuple[str, int]] = []
    with _connection(memory_limit_bytes) as con:
        position = _attach_lake(con, lake)
        if isinstance(position, str):
            return TextVerifyReport(state=STATE_BEHIND, note=f"the lake cannot be read: {position}")
        _attach_text(con, layout.text_dir)
        for corpus in sorted(corpora if corpora is not None else position.corpora):
            expected = _session_hashes(
                con,
                expected_hash_sql(config.author_prefix_rules),
                passage_params(corpus, config.result_chars),
            )
            stored = _session_hashes(con, STORED_HASH_SQL, [corpus])
            for session_id in sorted(set(expected) | set(stored)):
                left, right = expected.get(session_id), stored.get(session_id)
                if left != right:
                    mismatches.append(
                        TextMismatch(
                            corpus=corpus,
                            session_id=session_id,
                            lake_passages=left[0] if left else 0,
                            stored_passages=right[0] if right else 0,
                        )
                    )
            checked.append((corpus, len(set(expected) | set(stored))))
    return TextVerifyReport(
        state=status.state,
        note=status.note,
        corpora=tuple(checked),
        mismatches=tuple(mismatches),
    )


__all__ = [
    "OUTCOME_BEHIND",
    "OUTCOME_CURRENT",
    "OUTCOME_EXTENSION_MISSING",
    "OUTCOME_NO_LAKE",
    "TEXT_VERSION_RETENTION_SECONDS",
    "TextIndexConfig",
    "TextIndexLayout",
    "TextIndexOutcome",
    "TextIndexStatus",
    "TextMismatch",
    "TextVerifyReport",
    "compact_text_index_locked",
    "install_lance_for_text_index",
    "read_state",
    "sync_text_index",
    "sync_text_index_locked",
    "text_index_lag",
    "text_index_status",
    "verify_text_index",
]

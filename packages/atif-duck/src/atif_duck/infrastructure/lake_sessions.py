# SPDX-License-Identifier: Apache-2.0

"""Read one corpus's sessions a batch at a time: out of the published lake, or staged with none.

The analytics read path. atif-cli wraps :class:`LakeSessionReader`, and
:class:`StagedSessionReader` for a session the lake does not hold, in
atif-analytics' ``SessionSource`` port (the two packages may not import each
other, so the rows cross as plain tuples). The statements are the constants in
:mod:`atif_duck.domain.lake_sessions`.

The connection is private to the reader and runs only those statements, so
it is not sandboxed the way ``query``'s is. It attaches the published reader
catalog ``READ_ONLY`` through :func:`~atif_duck.infrastructure.lake.attach_lake_for_query`,
so it never waits on the writer, sees the last committed state, and refuses
a lake whose schema is stale or that holds another corpus under this name.

A read that fails after the attach raises :class:`LakeReadError`. The one
way that happens in practice: a ``lake rebuild`` swaps a new lake into place
while a long ``analyze`` still holds the old attach, and the old data files
it names are gone.
"""

from __future__ import annotations

import shutil
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from atif_duck.domain.lake_sessions import (
    EDGE_UUIDS_SQL,
    ERROR_STEPS_SQL,
    LAST_EDGE_TS_SQL,
    QUEUED_COMMANDS_SQL,
    SESSION_FRESHNESS_SQL,
    STAGED_EDGE_UUIDS_SQL,
    STAGED_ERROR_STEPS_SQL,
    STAGED_QUEUED_COMMANDS_SQL,
    STAGED_SUBAGENTS_SQL,
    STAGED_TOOL_CALLS_SQL,
    STAGED_TOOL_RESULTS_SQL,
    STAGED_TURNS_SQL,
    SUBAGENTS_SQL,
    TOOL_CALLS_SQL,
    TOOL_RESULTS_SQL,
    TURNS_SQL,
)
from atif_duck.domain.sql_literal import sql_literal
from atif_duck.infrastructure.lake import (
    DEFAULT_WRITER_MEMORY_BYTES,
    LakeReader,
    LakeUnavailable,
    attach_lake_for_query,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    import duckdb

    from atif_duck.infrastructure.lake import LakeLayout

#: The reader's DuckDB memory cap (lowered further by the caller's). A batch
#: of sessions' tool results is the largest thing it holds.
DEFAULT_READER_MEMORY_BYTES: int = DEFAULT_WRITER_MEMORY_BYTES

#: DuckDB threads for the reader's connection.
_READER_THREADS: int = 4


class LakeReadError(RuntimeError):
    """A read on an open :class:`LakeSessionReader` failed (the lake moved under it)."""


@dataclass(frozen=True, slots=True)
class SessionFreshness:
    """What a session's ``meta.json`` said when the lake loaded it."""

    materialized_at: str | None
    source_mtime_ns: int | None


def _utc(value: datetime | None) -> datetime | None:
    """The lake's naive UTC timestamp as an aware one (what the file path yields)."""
    return None if value is None else value.replace(tzinfo=UTC)


class LakeSessionReader:
    """One corpus's session rows from the published lake."""

    def __init__(self, con: duckdb.DuckDBPyConnection, corpus: str, spill: Path) -> None:
        self._con = con
        self._corpus = corpus
        self._spill = spill

    @classmethod
    def open(
        cls,
        layout: LakeLayout,
        corpus_root: Path,
        *,
        memory_limit_bytes: int | None = None,
    ) -> LakeSessionReader | LakeUnavailable:
        """Attach the lake for ``corpus_root``'s corpus, or say why not (nothing is installed)."""
        import duckdb

        spill = Path(tempfile.mkdtemp(prefix="atif-sql-lake-read-"))
        con = duckdb.connect()
        try:
            cap = min(
                memory_limit_bytes or DEFAULT_READER_MEMORY_BYTES, DEFAULT_READER_MEMORY_BYTES
            )
            con.execute(f"SET memory_limit='{int(cap)}B'")
            con.execute(f"SET threads={int(_READER_THREADS)}")
            con.execute(f"SET temp_directory={sql_literal(str(spill))}")
            con.execute("SET autoinstall_known_extensions=false")
            con.execute("SET autoload_known_extensions=false")
            attached = attach_lake_for_query(
                con, layout, corpus_root=corpus_root, all_corpora=False
            )
        except BaseException:
            con.close()
            shutil.rmtree(spill, ignore_errors=True)
            raise
        if not isinstance(attached, LakeReader) or attached.corpus is None:
            con.close()
            shutil.rmtree(spill, ignore_errors=True)
            if isinstance(attached, LakeUnavailable):
                return attached
            return LakeUnavailable("the lake attached without a corpus scope")
        return cls(con, attached.corpus, spill)

    @property
    def corpus(self) -> str:
        """The corpus name the reads are scoped to."""
        return self._corpus

    def close(self) -> None:
        """Close the connection and remove its spill directory."""
        self._con.close()
        shutil.rmtree(self._spill, ignore_errors=True)

    def _fetch(self, statement: str, params: list[Any]) -> list[tuple[Any, ...]]:
        import duckdb

        try:
            return self._con.execute(statement, params).fetchall()
        except duckdb.Error as exc:
            raise LakeReadError(str(exc)) from exc

    def _batch(self, statement: str, session_ids: Sequence[str]) -> list[tuple[Any, ...]]:
        if not session_ids:
            return []
        return self._fetch(statement, [self._corpus, list(session_ids)])

    def freshness(self) -> dict[str, SessionFreshness]:
        """``{session_id: SessionFreshness}`` for every session the lake holds for the corpus."""
        rows = self._fetch(SESSION_FRESHNESS_SQL, [self._corpus])
        return {
            str(sid): SessionFreshness(
                materialized_at=None if materialized is None else str(materialized),
                source_mtime_ns=None if mtime is None else int(mtime),
            )
            for sid, materialized, mtime in rows
        }

    def last_edge_ts(self) -> dict[str, datetime | None]:
        """``{session_id: newest record ts}`` (aware, UTC) over the corpus's edges."""
        rows = self._fetch(LAST_EDGE_TS_SQL, [self._corpus])
        return {str(sid): _utc(ts) for sid, ts in rows}

    def turns(self, session_ids: Sequence[str]) -> list[tuple[Any, ...]]:
        """``(session_id, step_id, ts, source, message, is_sidechain, is_compact_summary, source_uuids, agent_id, origin, is_meta)``.

        In session, then step order; ``source_uuids`` is JSON text.
        """
        return self._batch(TURNS_SQL, session_ids)

    def error_steps(self, session_ids: Sequence[str]) -> set[tuple[str, int]]:
        """``(session_id, step_id)`` of every step with an error result."""
        return {(str(sid), int(step)) for sid, step in self._batch(ERROR_STEPS_SQL, session_ids)}

    def tool_calls(self, session_ids: Sequence[str]) -> list[tuple[Any, ...]]:
        """``(session_id, step_id, tool_name, tool_input, tool_use_id)`` in source order (input as JSON text)."""
        return self._batch(TOOL_CALLS_SQL, session_ids)

    def tool_results(self, session_ids: Sequence[str]) -> list[tuple[Any, ...]]:
        """``(session_id, step_id, tool_use_id, content, is_error)`` in source order (content as JSON text)."""
        return self._batch(TOOL_RESULTS_SQL, session_ids)

    def subagents_json(self, session_id: str) -> str | None:
        """The session's declared subagents as JSON text (``trajectory.extra.subagents``), or ``None``."""
        rows = self._fetch(SUBAGENTS_SQL, [self._corpus, session_id])
        return None if not rows or rows[0][0] is None else str(rows[0][0])

    def queued_commands(self, session_id: str) -> list[tuple[datetime | None, str]]:
        """``(ts, payload)`` of the session's queued-command events, in source order (payload as JSON text)."""
        rows = self._fetch(QUEUED_COMMANDS_SQL, [self._corpus, session_id])
        return [(_utc(ts), "" if payload is None else str(payload)) for ts, payload in rows]

    def edge_uuids(self, session_id: str) -> set[str]:
        """The session's non-empty raw-record uuids."""
        rows = self._fetch(EDGE_UUIDS_SQL, [self._corpus, session_id])
        return {str(uuid) for (uuid,) in rows}


class StagedSessionReader:
    """One corpus's session rows with no lake: staged from the stored documents, a batch at a time.

    What :class:`LakeSessionReader` reads out of the lake, this reads out of
    a registration that stages the sessions it is asked about
    (:func:`atif_duck.infrastructure.registry.register_raw` with
    ``session_ids``): the same loader, the same compatibility relations, so
    the same rows. The connection holds the last batch it was asked about. A
    read of sessions it already holds costs no staging; a read of others
    stages those and lets the earlier batch go, which is what bounds its
    memory to a batch.

    A session the loader refuses, or whose stored document the operating
    system would not let it read, yields no rows, like a session that has
    none. A staging failure that is the machine's (no memory, no disk) raises
    :class:`~atif_duck.infrastructure.lake.SessionStagingError`.
    """

    def __init__(
        self,
        con: duckdb.DuckDBPyConnection,
        corpus_root: Path,
        spill: Path,
        stage_workers: int,
        stage_worker_setup: Callable[[], None] | None = None,
    ) -> None:
        self._con = con
        self._corpus_root = corpus_root
        self._spill = spill
        self._stage_workers = stage_workers
        self._stage_worker_setup = stage_worker_setup
        self._held: frozenset[str] = frozenset()

    @classmethod
    def open(
        cls,
        corpus_root: Path,
        *,
        memory_limit_bytes: int | None = None,
        stage_workers: int = 1,
        stage_worker_setup: Callable[[], None] | None = None,
    ) -> StagedSessionReader:
        """A reader over ``corpus_root``'s sessions; nothing is staged until a read asks.

        ``stage_workers`` processes stage a batch large enough to repay a
        pool, each running ``stage_worker_setup`` first.
        """
        import duckdb

        spill = Path(tempfile.mkdtemp(prefix="atif-sql-staged-read-"))
        con = duckdb.connect()
        try:
            cap = min(
                memory_limit_bytes or DEFAULT_READER_MEMORY_BYTES, DEFAULT_READER_MEMORY_BYTES
            )
            con.execute(f"SET memory_limit='{int(cap)}B'")
            con.execute(f"SET threads={int(_READER_THREADS)}")
            con.execute(f"SET temp_directory={sql_literal(str(spill))}")
            con.execute("SET autoinstall_known_extensions=false")
            con.execute("SET autoload_known_extensions=false")
        except BaseException:
            con.close()
            shutil.rmtree(spill, ignore_errors=True)
            raise
        return cls(con, corpus_root, spill, stage_workers, stage_worker_setup)

    @property
    def corpus(self) -> str:
        """The corpus name the reads are scoped to."""
        return self._corpus_root.name

    def close(self) -> None:
        """Close the connection and remove its spill directory."""
        self._con.close()
        shutil.rmtree(self._spill, ignore_errors=True)

    def _hold(self, session_ids: Sequence[str]) -> None:
        """Make the connection hold ``session_ids``' rows, staging them unless it already does."""
        wanted = frozenset(session_ids)
        if wanted <= self._held:
            return
        from atif_duck.infrastructure.registry import register_raw

        register_raw(
            self._con,
            self._corpus_root,
            session_ids=sorted(wanted),
            stage_workers=self._stage_workers,
            stage_worker_setup=self._stage_worker_setup,
            stage_dir=self._spill / "stage",
        )
        self._held = wanted

    def _batch(self, statement: str, session_ids: Sequence[str]) -> list[tuple[Any, ...]]:
        if not session_ids:
            return []
        self._hold(session_ids)
        return self._con.execute(statement, [list(session_ids)]).fetchall()

    def _one(self, statement: str, session_id: str) -> list[tuple[Any, ...]]:
        self._hold([session_id])
        return self._con.execute(statement, [session_id]).fetchall()

    def turns(self, session_ids: Sequence[str]) -> list[tuple[Any, ...]]:
        """The rows of :meth:`LakeSessionReader.turns`, in session, then step order."""
        return self._batch(STAGED_TURNS_SQL, session_ids)

    def error_steps(self, session_ids: Sequence[str]) -> set[tuple[str, int]]:
        """``(session_id, step_id)`` of every step with an error result."""
        rows = self._batch(STAGED_ERROR_STEPS_SQL, session_ids)
        return {(str(sid), int(step)) for sid, step in rows}

    def tool_calls(self, session_ids: Sequence[str]) -> list[tuple[Any, ...]]:
        """The rows of :meth:`LakeSessionReader.tool_calls`, in source order."""
        return self._batch(STAGED_TOOL_CALLS_SQL, session_ids)

    def tool_results(self, session_ids: Sequence[str]) -> list[tuple[Any, ...]]:
        """The rows of :meth:`LakeSessionReader.tool_results`, in source order."""
        return self._batch(STAGED_TOOL_RESULTS_SQL, session_ids)

    def subagents_json(self, session_id: str) -> str | None:
        """The session's declared subagents as JSON text, or ``None``."""
        rows = self._one(STAGED_SUBAGENTS_SQL, session_id)
        return None if not rows or rows[0][0] is None else str(rows[0][0])

    def queued_commands(self, session_id: str) -> list[tuple[datetime | None, str]]:
        """``(ts, payload)`` of the session's queued-command events, in source order."""
        rows = self._one(STAGED_QUEUED_COMMANDS_SQL, session_id)
        return [(_utc(ts), "" if payload is None else str(payload)) for ts, payload in rows]

    def edge_uuids(self, session_id: str) -> set[str]:
        """The session's non-empty raw-record uuids."""
        return {str(uuid) for (uuid,) in self._one(STAGED_EDGE_UUIDS_SQL, session_id)}


__all__ = [
    "DEFAULT_READER_MEMORY_BYTES",
    "LakeReadError",
    "LakeSessionReader",
    "SessionFreshness",
    "StagedSessionReader",
]

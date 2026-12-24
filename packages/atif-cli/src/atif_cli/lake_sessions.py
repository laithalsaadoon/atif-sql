# SPDX-License-Identifier: Apache-2.0

"""atif-duck behind atif-analytics' session port: what ``analyze`` reads a corpus through.

atif-analytics may import no package of ours but atif-models, and parses no
stored ATIF document itself, so it declares the port
(:class:`atif_analytics.domain.ports.SessionSource`) and atif-cli, the
composition root, adapts atif-duck's readers to it here. Two sources:

* :class:`LakeSessionSource` reads the lake's rows
  (:class:`~atif_duck.infrastructure.lake_sessions.LakeSessionReader`) when
  the lake holds the corpus.
* :class:`StagedSessionSource` reads rows atif-duck stages from each
  session's stored document
  (:class:`~atif_duck.infrastructure.lake_sessions.StagedSessionReader`): the
  same loader the lake is built with, a batch of sessions at a time. It is
  what ``analyze`` reads with no lake (``--no-lake``), and what the lake
  source falls back to for a session the lake does not hold currently.

Either way the rows become :class:`~atif_analytics.domain.transcript.StepEvent`
through :func:`~atif_analytics.domain.transcript.step_event`, so both sources
apply one set of rules, and the author label comes from atif-analytics' rule
table (pinned to atif-duck's ``step_author`` by ``test_authorship_twin_pin.py``).

Per session, the lake is used only when it holds the session's CURRENT
artifacts: its ``session_meta`` row must carry the ``materialized_at`` and
``source_mtime_ns`` the session's ``meta.json`` carries now. Anything else (a
session the lake has not loaded, one a failed or skipped lake write left
behind, one whose ``meta.json`` cannot be read) is staged from its files, so a
lagging lake can never hand the pipelines an older transcript than the files
hold. Enumeration and the stored document's mtime bound come from the
session directories on both sources, which keeps the checkpoint's bounds
identical whichever one ran.

Order inside that per-session check matters: the document is stat'ed before
``meta.json`` is read, so a materialize swapping the session in between leaves
an OLD mtime beside whatever was read, and the checkpoint re-admits the
session next run rather than skipping a transcript it never analyzed.

A lake read that fails mid-run (a ``lake rebuild`` swapped the lake out from
under the open attach) logs one warning, and that read and every later one
come from the files, so a rebuild never takes a stage down.
"""

from __future__ import annotations

import json
from collections import defaultdict
from typing import TYPE_CHECKING, Any, Protocol

from loguru import logger

from atif_analytics.domain.narration import task_notices
from atif_analytics.domain.transcript import StepEvent, format_step_ts, step_event
from atif_analytics.infrastructure.corpus_reader import (
    META_FILENAME,
    complete_session_dirs,
    document_mtime,
    last_edge_ts,
    parse_subagents,
    read_edges_uuids,
    read_task_notices,
    read_tool_result_file,
)
from atif_duck.infrastructure.lake_sessions import LakeReadError

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from datetime import datetime
    from pathlib import Path

    from atif_analytics.domain.narration import SubagentRef, TaskNotice
    from atif_analytics.domain.ports import SessionBounds
    from atif_duck.infrastructure.lake import LakeLayout, LakeUnavailable
    from atif_duck.infrastructure.lake_sessions import (
        LakeSessionReader,
        SessionFreshness,
        StagedSessionReader,
    )

#: Sessions per gate-level lake read. One read costs about the same for one
#: session as for this many (it scans the same row groups' metadata), and the
#: gates walk the newest-first order, so the reader reads ahead by this much.
TURNS_BATCH_SIZE: int = 64

#: Sessions per full read (the tool payloads). Smaller: a batch of results can
#: be large, and the renderer only reads what it admits.
STEPS_BATCH_SIZE: int = 4

#: Sessions per gate-level read of the staged source. Staging costs per
#: session, so reading ahead saves no work; a small batch only saves a
#: registration per session on a walk that goes on to the next one.
STAGED_TURNS_BATCH_SIZE: int = 8


def _json(text: str | None) -> Any:
    return None if text is None else json.loads(text)


def _is_current(session_dir: Path, recorded: SessionFreshness | None) -> bool:
    """True when the lake's row for this session is its current ``meta.json``'s."""
    if recorded is None:
        return False
    try:
        meta = json.loads((session_dir / META_FILENAME).read_text())
    except (OSError, ValueError):
        return False
    if not isinstance(meta, dict):
        return False
    return bool(
        meta.get("materialized_at") == recorded.materialized_at
        and meta.get("source_mtime_ns") == recorded.source_mtime_ns
    )


class _RowReader(Protocol):
    """What both of atif-duck's session readers answer: a batch of sessions' rows."""

    def turns(self, session_ids: Sequence[str]) -> list[tuple[Any, ...]]: ...

    def error_steps(self, session_ids: Sequence[str]) -> set[tuple[str, int]]: ...

    def tool_calls(self, session_ids: Sequence[str]) -> list[tuple[Any, ...]]: ...

    def tool_results(self, session_ids: Sequence[str]) -> list[tuple[Any, ...]]: ...


#: The installation's own author rules (``ATIF_SQL_AUTHOR_PREFIX_RULES``).
AuthorRules = tuple[tuple[str, str], ...]


def _turns(
    reader: _RowReader, in_lake: Sequence[str], author_rules: AuthorRules = ()
) -> dict[str, list[StepEvent]]:
    """Each session's steps without tool payloads, error flags included, from a reader's rows."""
    errors = reader.error_steps(in_lake)
    grouped: dict[str, list[StepEvent]] = defaultdict(list)
    for (
        sid,
        step_id,
        ts,
        source,
        message,
        sidechain,
        compact,
        uuids,
        agent_id,
        origin,
        meta,
    ) in reader.turns(in_lake):
        grouped[str(sid)].append(
            step_event(
                ts=ts,
                source=source,
                text=message,
                source_uuids=_json(uuids),
                is_sidechain=bool(sidechain),
                is_compact_summary=bool(compact),
                has_error_result=(str(sid), int(step_id)) in errors,
                agent_id=agent_id,
                origin=origin,
                is_meta=bool(meta),
                author_prefix_rules=author_rules,
            )
        )
    return {sid: grouped.get(sid, []) for sid in in_lake}


def _steps(
    reader: _RowReader, in_lake: Sequence[str], author_rules: AuthorRules = ()
) -> dict[str, list[StepEvent]]:
    """Each session's steps with every tool call and result, in source order, from a reader's rows."""
    calls: dict[tuple[str, int], list[tuple[str | None, object]]] = defaultdict(list)
    call_ids: dict[tuple[str, int], list[str | None]] = defaultdict(list)
    for sid, step_id, name, tool_input, call_id in reader.tool_calls(in_lake):
        calls[(str(sid), int(step_id))].append((name, _json(tool_input)))
        call_ids[(str(sid), int(step_id))].append(call_id)
    results: dict[tuple[str, int], list[tuple[str | None, object, bool]]] = defaultdict(list)
    for sid, step_id, call_id, content, is_error in reader.tool_results(in_lake):
        results[(str(sid), int(step_id))].append((call_id, _json(content), is_error is True))
    grouped: dict[str, list[StepEvent]] = defaultdict(list)
    for (
        sid,
        step_id,
        ts,
        source,
        message,
        sidechain,
        compact,
        uuids,
        agent_id,
        origin,
        meta,
    ) in reader.turns(in_lake):
        key = (str(sid), int(step_id))
        grouped[key[0]].append(
            step_event(
                ts=ts,
                source=source,
                text=message,
                source_uuids=_json(uuids),
                is_sidechain=bool(sidechain),
                is_compact_summary=bool(compact),
                tool_calls=calls.get(key, ()),
                tool_results=results.get(key, ()),
                agent_id=agent_id,
                tool_call_ids=call_ids.get(key, ()),
                origin=origin,
                is_meta=bool(meta),
                author_prefix_rules=author_rules,
            )
        )
    return {sid: grouped.get(sid, []) for sid in in_lake}


class StagedSessionSource:
    """atif-analytics' ``SessionSource`` with no lake: each session staged from its stored document.

    Steps, tool calls, results and declared subagents come from atif-duck's
    :class:`~atif_duck.infrastructure.lake_sessions.StagedSessionReader`,
    which runs the lake's loader over the sessions it is asked about. The
    bounds, the queued task notices, a saved tool result and the record uuids
    come from the session's own small files, as they always did.
    """

    name: str = "files"
    turns_batch_size: int = STAGED_TURNS_BATCH_SIZE
    steps_batch_size: int = STEPS_BATCH_SIZE
    turns_are_complete: bool = False

    def __init__(
        self, reader: StagedSessionReader, corpus_root: Path, author_rules: AuthorRules = ()
    ) -> None:
        self._reader = reader
        self._sessions_dir = corpus_root / "sessions"
        self._author_rules = author_rules

    @classmethod
    def open(
        cls,
        corpus_root: Path,
        *,
        memory_limit_bytes: int | None = None,
        stage_workers: int = 1,
        stage_worker_setup: Callable[[], None] | None = None,
        author_rules: AuthorRules = (),
    ) -> StagedSessionSource:
        """A source over ``corpus_root``'s sessions; nothing is staged until a stage reads."""
        from atif_duck.infrastructure.lake_sessions import StagedSessionReader

        reader = StagedSessionReader.open(
            corpus_root,
            memory_limit_bytes=memory_limit_bytes,
            stage_workers=stage_workers,
            stage_worker_setup=stage_worker_setup,
        )
        return cls(reader, corpus_root, author_rules)

    def close(self) -> None:
        """Release the reader's connection."""
        self._reader.close()

    def session_bounds(self) -> SessionBounds:
        """``{session_id: (last_record_ts, document_mtime)}`` over every complete dir."""
        return {
            d.name: (last_edge_ts(d), document_mtime(d))
            for d in complete_session_dirs(self._sessions_dir)
        }

    def batchable(self, session_id: str) -> bool:
        """Always: every session is read the same way."""
        del session_id
        return True

    def load_turns(self, session_ids: Sequence[str]) -> dict[str, list[StepEvent]]:
        """Each session's steps without tool payloads, error flags included."""
        return _turns(self._reader, list(session_ids), self._author_rules)

    def load_steps(self, session_ids: Sequence[str]) -> dict[str, list[StepEvent]]:
        """Each session's steps with every tool call and result, in source order."""
        return _steps(self._reader, list(session_ids), self._author_rules)

    def subagents(self, session_id: str) -> list[SubagentRef]:
        """The session's declared subagents."""
        return parse_subagents(_json(self._reader.subagents_json(session_id)))

    def task_notices(self, session_id: str) -> list[TaskNotice]:
        """The task notifications queued beside the session's transcript."""
        return read_task_notices(self._sessions_dir / session_id)

    def tool_result_file(self, session_id: str, path: str) -> str | None:
        """A saved tool result's text, from the session's source archive."""
        return read_tool_result_file(self._sessions_dir / session_id, path)

    def edges_uuids(self, session_id: str) -> set[str] | None:
        """Non-null raw-record uuids from the session's ``edges.jsonl``."""
        return read_edges_uuids(self._sessions_dir / session_id)


class LakeSessionSource:
    """atif-analytics' ``SessionSource`` over the lake, staging a session from its files where the lake lags."""

    name: str = "lake"
    turns_batch_size: int = TURNS_BATCH_SIZE
    steps_batch_size: int = STEPS_BATCH_SIZE
    turns_are_complete: bool = False

    def __init__(
        self,
        reader: LakeSessionReader,
        corpus_root: Path,
        files: StagedSessionSource,
        author_rules: AuthorRules = (),
    ) -> None:
        self._reader = reader
        self._sessions_dir = corpus_root / "sessions"
        self._files = files
        self._author_rules = author_rules
        self._current: set[str] | None = None
        #: Sessions the last enumeration found on disk but read from files.
        self.from_files: tuple[str, ...] = ()
        #: True once a lake read failed; the rest of the run reads files.
        self.failed: bool = False

    @classmethod
    def open(
        cls,
        layout: LakeLayout,
        corpus_root: Path,
        *,
        memory_limit_bytes: int | None = None,
        stage_workers: int = 1,
        stage_worker_setup: Callable[[], None] | None = None,
        author_rules: AuthorRules = (),
    ) -> LakeSessionSource | LakeUnavailable:
        """Attach the lake for ``corpus_root``, or return why it cannot serve it."""
        from atif_duck.infrastructure.lake_sessions import LakeSessionReader

        reader = LakeSessionReader.open(layout, corpus_root, memory_limit_bytes=memory_limit_bytes)
        if not isinstance(reader, LakeSessionReader):
            return reader
        files = StagedSessionSource.open(
            corpus_root,
            memory_limit_bytes=memory_limit_bytes,
            stage_workers=stage_workers,
            stage_worker_setup=stage_worker_setup,
            author_rules=author_rules,
        )
        return cls(reader, corpus_root, files, author_rules)

    def close(self) -> None:
        """Release the lake connection and the staged reader's."""
        self._reader.close()
        self._files.close()

    # ------------------------------------------------------------------
    # Enumeration
    # ------------------------------------------------------------------

    def session_bounds(self) -> SessionBounds:
        """Every complete session's bounds; the lake supplies the newest-record bound when current."""
        freshness: dict[str, SessionFreshness] = {}
        newest: dict[str, datetime | None] = {}
        if not self.failed:
            try:
                freshness = self._reader.freshness()
                newest = self._reader.last_edge_ts()
            except LakeReadError as exc:
                self._fail(exc)
                freshness.clear()
                newest.clear()
        bounds: SessionBounds = {}
        current: set[str] = set()
        from_files: list[str] = []
        for session_dir in complete_session_dirs(self._sessions_dir):
            sid = session_dir.name
            mtime = document_mtime(session_dir)
            if _is_current(session_dir, freshness.get(sid)):
                current.add(sid)
                bounds[sid] = (newest.get(sid), mtime)
            else:
                from_files.append(sid)
                bounds[sid] = (last_edge_ts(session_dir), mtime)
        self._current = current
        self.from_files = tuple(from_files)
        return bounds

    def _fail(self, exc: LakeReadError) -> None:
        """Stop reading the lake for the rest of the run; every later read comes from files."""
        if not self.failed:
            logger.warning(
                "analyze: a lake read failed ({}); reading the per-session artifacts for the rest of the run",
                exc,
            )
        self.failed = True
        self._current = set()

    def _split(self, session_ids: Sequence[str]) -> tuple[list[str], list[str]]:
        """``(read from the lake, read from files)``, enumerating first if nothing has."""
        if self._current is None:
            self.session_bounds()
        current = self._current or set()
        in_lake = [sid for sid in session_ids if sid in current]
        on_disk = [sid for sid in session_ids if sid not in current]
        return in_lake, on_disk

    def batchable(self, session_id: str) -> bool:
        """True for a session read from the lake; a file fallback is staged only on request."""
        return self._current is not None and session_id in self._current

    # ------------------------------------------------------------------
    # Steps
    # ------------------------------------------------------------------

    def load_turns(self, session_ids: Sequence[str]) -> dict[str, list[StepEvent]]:
        """Each session's steps without tool payloads, error flags included."""
        in_lake, on_disk = self._split(session_ids)
        try:
            from_lake = _turns(self._reader, in_lake, self._author_rules)
        except LakeReadError as exc:
            self._fail(exc)
            from_lake, on_disk = {}, list(session_ids)
        out: dict[str, list[StepEvent]] = dict(self._files.load_turns(on_disk))
        out.update(from_lake)
        return out

    def load_steps(self, session_ids: Sequence[str]) -> dict[str, list[StepEvent]]:
        """Each session's steps with every tool call and result, in source order."""
        in_lake, on_disk = self._split(session_ids)
        try:
            from_lake = _steps(self._reader, in_lake, self._author_rules)
        except LakeReadError as exc:
            self._fail(exc)
            from_lake, on_disk = {}, list(session_ids)
        out: dict[str, list[StepEvent]] = dict(self._files.load_steps(on_disk))
        out.update(from_lake)
        return out

    def subagents(self, session_id: str) -> list[SubagentRef]:
        """The session's declared subagents, from the lake when it holds the session's current rows."""
        in_lake, _ = self._split([session_id])
        if in_lake:
            try:
                return parse_subagents(_json(self._reader.subagents_json(session_id)))
            except LakeReadError as exc:
                self._fail(exc)
        return self._files.subagents(session_id)

    def task_notices(self, session_id: str) -> list[TaskNotice]:
        """The session's queued task notifications, from the lake when it holds the session's current rows."""
        in_lake, _ = self._split([session_id])
        if in_lake:
            try:
                return [
                    notice
                    for ts, payload in self._reader.queued_commands(session_id)
                    for notice in task_notices(payload, format_step_ts(ts))
                ]
            except LakeReadError as exc:
                self._fail(exc)
        return self._files.task_notices(session_id)

    def tool_result_file(self, session_id: str, path: str) -> str | None:
        """A saved tool result's text. Always from the session's files: the lake doesn't hold the archive."""
        return self._files.tool_result_file(session_id, path)

    def edges_uuids(self, session_id: str) -> set[str] | None:
        """The session's raw-record uuids, from the lake when it holds the session's current rows."""
        in_lake, _ = self._split([session_id])
        if in_lake:
            try:
                return self._reader.edge_uuids(session_id)
            except LakeReadError as exc:
                self._fail(exc)
        return self._files.edges_uuids(session_id)


__all__ = [
    "STAGED_TURNS_BATCH_SIZE",
    "STEPS_BATCH_SIZE",
    "TURNS_BATCH_SIZE",
    "LakeSessionSource",
    "StagedSessionSource",
]

# SPDX-License-Identifier: Apache-2.0

"""The corpus reader the pipelines share, and what it reads of a session's own files.

:class:`CorpusReader` is what every pipeline walks: the window filter, the
newest-first order, the bounded memos and the transcript renderer, over one
:class:`~atif_analytics.domain.ports.SessionSource`. The source is handed in:
atif-cli, the composition root, passes one that reads a session's steps, tool
calls and results through atif-duck (the lake's rows when the lake holds the
session, rows staged from its stored document otherwise). This package
parses no stored ATIF document itself, so a session's steps are numbered and
typed in one place.

What is read here, from a session directory's own small files, are the
bounds and the sidecars: :func:`complete_session_dirs`, :func:`last_edge_ts`
and :func:`document_mtime` (enumeration and the checkpoint's two bounds),
:func:`read_task_notices`, :func:`read_tool_result_file` and
:func:`read_edges_uuids`.

Torn-set guard: like atif-duck, a session directory is visible only when
``meta.json`` exists (the corpus writer lands it last), so a crashed
writer's partial dir contributes nothing.

Stored names: materialize stores a session's document
(``trajectory.atif.jsonl``; ``trajectory.json`` for a session an older
version converted), ``edges.jsonl`` and ``session_events.jsonl``
zstd-compressed, as ``<name>.zst``, and an old-layout corpus keeps plain
files until ``atif-sql corpus slim`` compresses them. Every reader here
resolves the stored file per session (:func:`stored_file`, compressed first)
and reads the same bytes either way. ``corpus slim`` keeps the plain file's
mtime on the compressed one, so the mtime bound doesn't move.

Session enumeration reads timestamps from ``edges.jsonl``, never from the
steps: :meth:`CorpusReader.session_bounds` runs over every session in the
window on every tick, and loading a session's steps (tool_result bodies
included) to learn one timestamp makes the cheap checkpoint skip cost as
much as the work it avoids.

Semantic notes (mirrors atif-duck's ``steps`` view; the shared projection is
:func:`~atif_analytics.domain.transcript.step_event`):

* the step uuid is the FIRST source uuid, the documented primary raw-record
  key (same choice the VSS branch embeds on).
* ATIF ``source`` maps ``agent`` → ``assistant`` for the prompt surface, and
  every user step carries its ``author``
  (:mod:`atif_analytics.domain.authorship`).
"""

from __future__ import annotations

import io
import json
import re
from collections import OrderedDict
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger

from atif_analytics.domain.config import TranscriptCaps
from atif_analytics.domain.narration import SubagentRef, TaskNotice, task_notices
from atif_analytics.domain.transcript import (
    StepEvent,
    render_session_text,
    session_kind,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence

    from atif_analytics.domain.authorship import SessionKind
    from atif_analytics.domain.ports import SessionBounds, SessionSource

#: A session's stored document: the ATIF v2 trajectories document materialize
#: and ``atif-sql ingest`` write, or the ATIF v1 trajectory an older version
#: stored. Only their names and mtimes are read here.
TRAJECTORY_DOCUMENT_FILENAME = "trajectory.atif.jsonl"
TRAJECTORY_FILENAME = "trajectory.json"
EDGES_FILENAME = "edges.jsonl"
SESSION_EVENTS_FILENAME = "session_events.jsonl"
META_FILENAME = "meta.json"
#: The suffix a compressed artifact carries (twin of atif-corpus's, pinned in
#: atif-cli's tests).
COMPRESSED_SUFFIX = ".zst"

#: Parsed-step memo capacity. A single trajectory can decode to tens of MB
#: of tool_result strings, so this is an LRU rather than a grow-forever
#: dict: an unbounded memo pins the whole admitted corpus in RSS for the
#: run. The window only has to cover ONE session's intra-stage re-reads
#: (eligibility probe → render → uuid re-walk), not the whole batch.
DEFAULT_STEPS_CACHE_SIZE = 8


def parse_ts(raw: str | None) -> datetime | None:
    """Parse an ATIF ISO-8601 timestamp (``...Z``) to an aware UTC datetime."""
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def parse_subagents(declared: object) -> list[SubagentRef]:
    """The converter's ``trajectory.extra.subagents`` list as :class:`SubagentRef` rows.

    The list atif-duck's ``subagents`` view reads: one entry per subagent,
    from its ``agent-*.meta.json`` sidecar or the spawning call's own result.
    An entry without an ``agent_id`` is dropped; anything that isn't a list
    reads as no subagents.
    """
    refs: list[SubagentRef] = []
    for entry in declared if isinstance(declared, list) else []:
        if not isinstance(entry, dict) or not isinstance(entry.get("agent_id"), str):
            continue
        depth = entry.get("spawn_depth")
        refs.append(
            SubagentRef(
                agent_id=entry["agent_id"],
                agent_type=entry.get("agent_type") or None,
                description=entry.get("description") or None,
                parent_tool_call_id=entry.get("parent_tool_call_id") or None,
                parent_agent_id=entry.get("parent_agent_id") or None,
                spawn_depth=depth if isinstance(depth, int) else None,
            )
        )
    return refs


def stored_file(session_dir: Path, name: str) -> Path | None:
    """The file ``name`` is stored under (``<name>.zst`` first, then ``<name>``), or ``None``."""
    for candidate in (f"{name}{COMPRESSED_SUFFIX}", name):
        path = session_dir / candidate
        if path.is_file():
            return path
    return None


def _read_bytes(path: Path, *, limit: int | None = None) -> bytes:
    """``path``'s decompressed bytes; at most ``limit`` of them when one is given."""
    if not path.name.endswith(COMPRESSED_SUFFIX):
        with path.open("rb") as handle:
            return handle.read() if limit is None else handle.read(limit)
    import zstandard

    with path.open("rb") as handle, zstandard.ZstdDecompressor().stream_reader(handle) as reader:
        return reader.readall() if limit is None else reader.read(limit)


def _lines(path: Path) -> Iterable[str]:
    """``path``'s decompressed text, line by line."""
    with path.open("rb") as raw:
        if path.name.endswith(COMPRESSED_SUFFIX):
            import zstandard

            with (
                zstandard.ZstdDecompressor().stream_reader(raw) as reader,
                io.TextIOWrapper(reader, encoding="utf-8") as text,
            ):
                yield from text
        else:
            with io.TextIOWrapper(raw, encoding="utf-8") as text:
                yield from text


def stored_document(session_dir: Path) -> Path | None:
    """The session's stored ATIF document: the v2 one, else the v1 trajectory, else ``None``."""
    return stored_file(session_dir, TRAJECTORY_DOCUMENT_FILENAME) or stored_file(
        session_dir, TRAJECTORY_FILENAME
    )


def complete_session_dirs(sessions_dir: Path) -> list[Path]:
    """Session dirs carrying meta.json + a stored document (torn-set gate), sorted."""
    if not sessions_dir.is_dir():
        return []
    out: list[Path] = []
    for d in sorted(sessions_dir.iterdir()):
        if not d.is_dir():
            continue
        if not (d / META_FILENAME).exists():
            logger.warning("Skipping incomplete session dir {} (no meta.json)", d)
            continue
        if stored_document(d) is not None:
            out.append(d)
    return out


def last_edge_ts(session_dir: Path) -> datetime | None:
    """Newest record timestamp from one session's ``edges.jsonl``.

    The edges file is one small JSON object per raw record — no message
    bodies, no tool_result content — so this is the cheap bound.
    atif-converter sorts edges by ``(ts, uuid)``, but the scan takes the
    max rather than the last line so a hand-written or re-ordered file
    still yields the true newest timestamp.
    """
    path = stored_file(session_dir, EDGES_FILENAME) or session_dir / EDGES_FILENAME
    newest: datetime | None = None
    try:
        for raw_line in _lines(path):
            line = raw_line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            ts = parse_ts(rec.get("ts")) if isinstance(rec, dict) else None
            if ts is not None and (newest is None or ts > newest):
                newest = ts
    except OSError as exc:
        logger.warning(
            "corpus_reader: unreadable edges for {} ({}); no last_ts bound",
            session_dir.name,
            exc,
        )
    return newest


def document_mtime(session_dir: Path) -> datetime | None:
    """The stored document's mtime: the bound that moves when materialize rewrites a session."""
    path = stored_document(session_dir)
    if path is None:
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    return datetime.fromtimestamp(st.st_mtime, tz=UTC)


#: Where the corpus keeps a session's raw source archive, and the directory
#: inside it that holds the tool results the harness saved to files.
SOURCE_DIRNAME = "source"
TOOL_RESULTS_DIRNAME = "tool-results"

#: A saved tool result's file name: letters, digits, dots, dashes and
#: underscores, not starting with a dot. The name comes from transcript text,
#: so anything else is refused rather than looked for.
_TOOL_RESULT_NAME_RE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,199}")

#: Most of a saved tool result that is read. One is tens of kilobytes as a
#: rule; this bounds the odd multi-megabyte one.
MAX_TOOL_RESULT_FILE_BYTES = 16 * 1024 * 1024


def read_tool_result_file(session_dir: Path, path: str) -> str | None:
    """The text of a tool result the harness saved to a file, from the session's source archive.

    ``path`` is the path a transcript's ``<persisted-output>`` stub names.
    Only its file name is used: the file is looked for under the session's
    own archive (``source/**/tool-results/<name>``, compressed or plain),
    where materialize put a copy of it. The path itself is never opened: it
    comes from transcript text, and what's read here is sent to a model
    provider. ``None`` when the name isn't a plain file name or the archive
    doesn't hold it.
    """
    name = path.replace("\\", "/").rsplit("/", 1)[-1]
    if not _TOOL_RESULT_NAME_RE.fullmatch(name):
        return None
    archive = session_dir / SOURCE_DIRNAME
    for pattern in (f"*/{TOOL_RESULTS_DIRNAME}", TOOL_RESULTS_DIRNAME):
        for directory in sorted(archive.glob(pattern)):
            found = stored_file(directory, name)
            if found is None or found.is_symlink():
                continue
            try:
                data = _read_bytes(found, limit=MAX_TOOL_RESULT_FILE_BYTES)
            except (OSError, ValueError) as exc:
                logger.warning(
                    "corpus_reader: unreadable tool result {} for {} ({})",
                    name,
                    session_dir.name,
                    exc,
                )
                return None
            return data.decode("utf-8", errors="replace")
    return None


#: The ``session_events`` rows that carry a queued task notification.
QUEUED_EVENT_TYPE = "attachment"
QUEUED_EVENT_SUBTYPE = "queued_command"


def read_task_notices(session_dir: Path) -> list[TaskNotice]:
    """The task notifications queued beside one session's transcript, in file order.

    Read from the session's ``session_events.jsonl``: the converter keeps
    each ``queued_command`` attachment there, and a background subagent's
    report arrives as one. Empty when the session has no events file (a
    corpus older than the artifact) or it's unreadable.
    """
    path = stored_file(session_dir, SESSION_EVENTS_FILENAME)
    if path is None:
        return []
    notices: list[TaskNotice] = []
    try:
        for raw_line in _lines(path):
            line = raw_line.strip()
            # The cheap test first: most events are hook output and mode
            # records, and a session can hold thousands of them.
            if not line or QUEUED_EVENT_SUBTYPE not in line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if (
                isinstance(event, dict)
                and event.get("event_type") == QUEUED_EVENT_TYPE
                and event.get("subtype") == QUEUED_EVENT_SUBTYPE
            ):
                notices.extend(
                    task_notices(
                        json.dumps(event.get("payload"), ensure_ascii=False),
                        str(event.get("ts") or ""),
                    )
                )
    except OSError as exc:
        logger.warning(
            "corpus_reader: unreadable session events for {} ({})", session_dir.name, exc
        )
        return []
    return notices


def read_edges_uuids(session_dir: Path) -> set[str] | None:
    """Non-null raw-record uuids from ``edges.jsonl``, or ``None`` if unreadable."""
    path = stored_file(session_dir, EDGES_FILENAME) or session_dir / EDGES_FILENAME
    out: set[str] = set()
    try:
        for raw_line in _lines(path):
            line = raw_line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            uuid = rec.get("uuid")
            if isinstance(uuid, str) and uuid:
                out.add(uuid)
    except OSError as exc:
        logger.warning("corpus_reader: unreadable edges for {} ({})", session_dir.name, exc)
        return None
    return out


class MissingSessionSourceError(RuntimeError):
    """A :class:`CorpusReader` was built with no source to read sessions through."""


def default_source(corpus_root: Path) -> SessionSource:
    """The source a :class:`CorpusReader` built without one reads: there is none.

    This package parses no stored ATIF document. A session's steps reach it
    through a :class:`~atif_analytics.domain.ports.SessionSource` the caller
    hands over: ``atif-sql analyze`` passes atif-cli's, which reads through
    atif-duck.

    Raises
    ------
    MissingSessionSourceError
        Always.
    """
    msg = (
        f"no session source for {corpus_root}: pass a SessionSource "
        "(atif-sql analyze hands over the one that reads through atif-duck)"
    )
    raise MissingSessionSourceError(msg)


class CorpusReader:
    """The pipelines' view of one corpus, over a :class:`~atif_analytics.domain.ports.SessionSource`.

    Two bounded memos. The steps memo holds sessions with their tool payloads
    (what the renderer reads) so the repeated reads WITHIN one session's
    admission (eligibility probe, transcript render, uuid re-walk) each pay
    one load. The turns memo holds the gate-level steps a source can load
    without the payloads. The bound is the point: a trajectory can decode to
    tens of MB, one reader is shared by every stage, and an unbounded memo
    would hold the whole admitted batch resident for the run. A stage that
    revisits a session evicted from the window loads it again.

    Every :meth:`session_bounds` call drops the memoized sessions whose
    bounds moved since the last one. The stages share one reader, and
    materialize can rewrite a session between two of them, so without this a
    later stage would gate on the old steps and then checkpoint the session
    at its new bounds, never looking at the new ones.

    Read-ahead: a source whose one call costs about the same for many
    sessions as for one (the lake) sets a batch size, and a turns miss then
    loads that many sessions from the miss onward in the newest-first order of
    the last :meth:`session_bounds`, which is the order every gate walks. A
    source whose batch size is 1 loads exactly what is asked for.
    Only sessions the source calls :meth:`~atif_analytics.domain.ports.SessionSource.batchable`
    ride along, so a session the lake source would stage from its files is
    staged only when a gate asks for it.
    """

    def __init__(
        self,
        corpus_root: Path,
        *,
        caps: TranscriptCaps | None = None,
        source: SessionSource | None = None,
        steps_cache_size: int = DEFAULT_STEPS_CACHE_SIZE,
    ) -> None:
        self._root = corpus_root
        self._caps = caps if caps is not None else TranscriptCaps()
        self._source: SessionSource = source if source is not None else default_source(corpus_root)
        self._steps_cache: OrderedDict[str, list[StepEvent]] = OrderedDict()
        self._steps_cache_size = max(1, steps_cache_size, self._source.steps_batch_size)
        self._turns_cache: OrderedDict[str, list[StepEvent]] = OrderedDict()
        self._turns_cache_size = 2 * max(1, self._source.turns_batch_size)
        self._order: dict[str, int] = {}
        self._ordered: list[str] = []
        self._bounds: SessionBounds = {}

    @property
    def source_name(self) -> str:
        """Which source this reader reads (``files`` or ``lake``)."""
        return self._source.name

    # ------------------------------------------------------------------
    # Session enumeration
    # ------------------------------------------------------------------

    def session_bounds(
        self, *, since_days: int | None = None, limit: int | None = None
    ) -> dict[str, tuple[datetime | None, datetime | None]]:
        """``{session_id: (last_record_ts, document_mtime)}``, newest-first.

        Drives the mtime-based checkpoint skip: either bound advancing
        re-admits the session. ``since_days`` filters on the last record
        timestamp; ``limit`` caps the newest-first list.

        Both bounds come from cheap reads (the source never parses a
        trajectory for them), because this runs once per stage per tick over
        EVERY session in the window, including the ones the checkpoint is
        about to skip. The order is also the read-ahead order.
        """
        bounds = self._source.session_bounds()
        self._forget_moved(bounds)
        rows = [(sid, last_ts, mtime) for sid, (last_ts, mtime) in bounds.items()]
        rows.sort(key=lambda r: r[0])
        if since_days is not None:
            cutoff = datetime.now(UTC).timestamp() - since_days * 86_400
            rows = [r for r in rows if r[1] is not None and r[1].timestamp() >= cutoff]
        epoch = datetime.min.replace(tzinfo=UTC)
        rows.sort(key=lambda r: (r[1] is not None, r[1] or epoch), reverse=True)
        if limit is not None:
            rows = rows[: int(limit)]
        self._ordered = [sid for sid, _, _ in rows]
        self._order = {sid: i for i, sid in enumerate(self._ordered)}
        return {sid: (last_ts, mtime) for sid, last_ts, mtime in rows}

    def _forget_moved(self, bounds: SessionBounds) -> None:
        """Drop every memoized session whose bounds differ from the last enumeration's."""
        for cache in (self._turns_cache, self._steps_cache):
            for sid in [sid for sid in cache if bounds.get(sid) != self._bounds.get(sid)]:
                del cache[sid]
        self._bounds = bounds

    def session_ids(self, *, since_days: int | None = None, limit: int | None = None) -> list[str]:
        """Newest-first session ids matching the window."""
        return list(self.session_bounds(since_days=since_days, limit=limit))

    # ------------------------------------------------------------------
    # Per-session artifacts
    # ------------------------------------------------------------------

    @staticmethod
    def _memoize(
        cache: OrderedDict[str, list[StepEvent]], size: int, session_id: str, steps: list[StepEvent]
    ) -> list[StepEvent]:
        """Insert into an LRU, evicting the least-recently-used entry."""
        cache[session_id] = steps
        cache.move_to_end(session_id)
        while len(cache) > size:
            cache.popitem(last=False)
        return steps

    def _full_steps(self, session_ids: Sequence[str]) -> dict[str, list[StepEvent]]:
        """Each session's steps with tool payloads, through the steps memo."""
        out: dict[str, list[StepEvent]] = {}
        missing: list[str] = []
        for sid in session_ids:
            cached = self._steps_cache.get(sid)
            if cached is None:
                missing.append(sid)
            else:
                self._steps_cache.move_to_end(sid)
                out[sid] = cached
        if missing:
            loaded = self._source.load_steps(missing)
            for sid in missing:
                out[sid] = self._memoize(
                    self._steps_cache, self._steps_cache_size, sid, list(loaded.get(sid, []))
                )
        return out

    def _read_ahead(self, session_id: str) -> list[str]:
        """``session_id`` plus the next uncached sessions in the walk order, up to the batch."""
        batch = [session_id]
        size = self._source.turns_batch_size
        start = self._order.get(session_id)
        if size <= 1 or start is None:
            return batch
        for sid in self._ordered[start + 1 :]:
            if len(batch) >= size:
                break
            if (
                sid not in self._turns_cache
                and sid not in self._steps_cache
                and self._source.batchable(sid)
            ):
                batch.append(sid)
        return batch

    def load_steps(self, session_id: str) -> list[StepEvent]:
        """One session's steps for the gates, memoized.

        Every step with its text, flags, uuid, author and error flag; the
        tool payload lists may be empty (the gates never read them, and the
        lake source leaves them out). :meth:`session_text` loads the payloads.
        """
        if self._source.turns_are_complete:
            return self._full_steps([session_id])[session_id]
        for cache in (self._turns_cache, self._steps_cache):
            cached = cache.get(session_id)
            if cached is not None:
                cache.move_to_end(session_id)
                return cached
        batch = self._read_ahead(session_id)
        loaded = self._source.load_turns(batch)
        for sid in batch:
            self._memoize(self._turns_cache, self._turns_cache_size, sid, list(loaded.get(sid, [])))
        return self._turns_cache[session_id]

    def load_full_steps(self, session_id: str) -> list[StepEvent]:
        """One session's steps with every tool call and result, memoized.

        What a pipeline that renders part of a session reads (narrate cuts
        the steps into windows and renders each one). :meth:`load_steps` is
        the cheaper read for a gate that needs no tool payloads.
        """
        return self._full_steps([session_id])[session_id]

    def subagents(self, session_id: str) -> list[SubagentRef]:
        """The session's declared subagents, as the converter recorded them.

        The rows atif-duck's ``subagents`` view shows: each subagent's id,
        type, description, and the tool call that launched it.
        """
        return self._source.subagents(session_id)

    def task_notices(self, session_id: str) -> list[TaskNotice]:
        """The task notifications the harness queued beside the session's transcript.

        How a background subagent's report usually arrives: not as a step,
        but as a ``session_events`` row.
        """
        return self._source.task_notices(session_id)

    def tool_result_file(self, session_id: str, path: str) -> str | None:
        """The text of a tool result the harness saved to ``path``, or ``None``.

        Read from the corpus's archive of the session's side files, by file
        name; ``path`` is what the transcript's stub says.
        """
        return self._source.tool_result_file(session_id, path)

    def session_text(self, session_id: str, *, include_uuids: bool = False) -> str:
        """One assembled transcript per the documented byte-shape contract."""
        return self._render(self._full_steps([session_id])[session_id], include_uuids=include_uuids)

    def session_texts(
        self, session_ids: Sequence[str], *, include_uuids: bool = False
    ) -> Iterator[str]:
        """:meth:`session_text` for each session in order, loading a source batch at a time.

        Holds at most one batch of loaded sessions (the steps memo is at
        least that large), so rendering a capped list costs a few source
        calls instead of one per session.
        """
        size = max(1, self._source.steps_batch_size)
        for start in range(0, len(session_ids), size):
            chunk = list(session_ids[start : start + size])
            loaded = self._full_steps(chunk)
            for sid in chunk:
                yield self._render(loaded[sid], include_uuids=include_uuids)

    def _render(self, steps: list[StepEvent], *, include_uuids: bool) -> str:
        return render_session_text(
            steps,
            total_max_chars=self._caps.session_text_total_max_chars,
            tool_result_max_chars=self._caps.session_text_tool_result_max_chars,
            tool_result_bodies=self._caps.session_text_tool_result_bodies,
            include_uuids=include_uuids,
        )

    def session_kind(self, session_id: str) -> SessionKind:
        """``interactive`` | ``one_shot_job`` | ``turn_audit`` (atif-duck's ``session_outcomes.kind``)."""
        return session_kind(self.load_steps(session_id))

    def edges_uuids(self, session_id: str) -> set[str] | None:
        """Non-null raw-record uuids, or ``None`` if unknown.

        The conflicts pipeline validates the model's returned
        ``turn_*_uuid`` values against this set. ``None`` and an empty set
        are DIFFERENT answers and callers must keep them apart: ``None``
        means the uuid universe is unknown, so no returned uuid can be
        confirmed or refuted, while an empty set means the session
        genuinely has no raw-record uuids. Neither can validate anything,
        so neither may be read as "the guard passes" — a model-returned
        uuid that reaches the parquet unverified is indistinguishable from
        a real one to every downstream view.
        """
        return self._source.edges_uuids(session_id)


__all__ = [
    "DEFAULT_STEPS_CACHE_SIZE",
    "EDGES_FILENAME",
    "MAX_TOOL_RESULT_FILE_BYTES",
    "META_FILENAME",
    "QUEUED_EVENT_SUBTYPE",
    "QUEUED_EVENT_TYPE",
    "SESSION_EVENTS_FILENAME",
    "SOURCE_DIRNAME",
    "TOOL_RESULTS_DIRNAME",
    "TRAJECTORY_DOCUMENT_FILENAME",
    "TRAJECTORY_FILENAME",
    "CorpusReader",
    "MissingSessionSourceError",
    "complete_session_dirs",
    "default_source",
    "document_mtime",
    "last_edge_ts",
    "parse_subagents",
    "parse_ts",
    "read_edges_uuids",
    "read_task_notices",
    "read_tool_result_file",
    "stored_document",
    "stored_file",
]

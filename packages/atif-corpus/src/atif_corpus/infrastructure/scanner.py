# SPDX-License-Identifier: Apache-2.0

"""Filesystem discovery: sessions + side-files with their ``st_mtime_ns``.

The one place atif-corpus stats the source corpus. WHERE it looks comes from a
:class:`~atif_corpus.domain.source_layout.SourceLayout` — one per agent, so
this module walks one algorithm instead of carrying a branch per transcript
shape. Discovery follows CONTRACT.md exactly:

* transcripts sit ``layout.transcript_depth`` directory levels under the source
  root: ``<source_root>/<project>/<session>.jsonl`` for Claude Code,
  ``<source_root>/<YYYY>/<MM>/<DD>/rollout-<ts>-<uuid>.jsonl`` for Codex, or
  that name with ``.zst`` appended for a rollout Codex stored compressed;
* the session id comes from the FILENAME via ``layout.session_id`` — the whole
  stem for Claude Code, the trailing uuid for a Codex rollout — and must pass
  :func:`~atif_corpus.domain.session_id.session_id_rejection` before it is
  used for anything: it becomes a directory name in the corpus and, from
  there, part of the paths atif-duck opens. A name that fails is REJECTED:
  skipped this pass, logged with the reason, and reported in
  :attr:`SourceScan.rejected_session_ids` so the skip is visible;
* side-files are found by ``rglob`` over the session dir (the directory
  named after the session stem) filtered to ``*.jsonl``, ``*.meta.json`` and
  ``*.jsonl.record``
  — the rglob deliberately does NOT hardcode ``subagents/`` vs
  ``subagents/workflows/wf_*/`` so any deeper future nesting is still
  watermarked. The ``agent-*.meta.json`` sidecars are watched because the
  converter reads them (subagent type and description), so a sidecar that
  changes on its own has to make the session stale. A ``*.jsonl.record``
  file (Claude Code's model-call record) is watched because the loss report
  says whether the session has one. The other files under the
  side dir (``tool-results/`` spills) are archived but not watched. Only layouts that HAVE side-files are walked for them: a Codex
  sub-agent writes its own rollout under its own session id, so a rollout is
  always alone and looking for siblings would be a stat per session for a
  directory that cannot exist.

A scan reports two kinds of absence and they must never be conflated. A
session whose main transcript is genuinely GONE is marked source-removed:
its corpus dir is kept and its meta says the source is gone. A session whose
``stat`` merely FAILED (EIO, ESTALE, an NFS or permission blip) is only
unreadable this pass and its source may well still be there — marking it
would record a live session as deleted over a transient error. :class:`SourceScan` keeps the two in
separate fields so a caller cannot accidentally treat one as the other.
"""

from __future__ import annotations

import stat
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING

from loguru import logger

from atif_corpus.domain.session_id import session_id_rejection
from atif_corpus.domain.sessions import SessionSource
from atif_corpus.domain.source_layout import CLAUDE_CODE_LAYOUT, SourceLayout

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

#: The side-dir files whose mtimes are part of a session's watermark: the
#: side-file transcripts, the ``agent-*.meta.json`` sidecars the converter
#: reads beside them, and the model-call record files
#: (``subagents/model-calls/calls.jsonl.record``, Claude Code 2.1.339 on),
#: whose presence the loss report names (``model_call_records_unread``).
WATCHED_SIDE_FILE_GLOBS: tuple[str, ...] = ("*.jsonl", "*.meta.json", "*.jsonl.record")

#: Shared empty default; a frozen dataclass must not hand out a mutable dict.
_NO_UNREADABLE: Mapping[str, str] = MappingProxyType[str, str]({})


@dataclass(frozen=True, slots=True)
class SourceScan:
    """One scan of the source root: sessions found, plus sessions it could not read."""

    #: Sessions discovered this pass, sorted by session id.
    sessions: tuple[SessionSource, ...] = ()
    #: ``{session_id: main_jsonl}`` for sessions whose sources raised a
    #: non-``FileNotFoundError`` ``OSError``. Absent from ``sessions`` (nothing
    #: converts without an mtime), so callers MUST exclude them from source-removal
    #: removal and retain their watermark entries — the main path is carried
    #: because retention scopes entries by it. Wrapped read-only so the frozen
    #: dataclass is actually frozen rather than frozen-except-this-field.
    unreadable: Mapping[str, str] = field(default_factory=lambda: _NO_UNREADABLE)
    #: Directories whose CONTENTS could not be listed at all (a project dir at
    #: mode 000). Their sessions cannot appear in ``unreadable`` — that map is
    #: keyed by discovered session, and nothing was discovered — so the
    #: directory is reported instead and the caller resolves it to session ids
    #: through the watermark.
    unlistable_dirs: tuple[str, ...] = ()
    #: Transcript names whose derived session id failed the boundary check
    #: (:mod:`atif_corpus.domain.session_id`), sorted. Nothing from them is
    #: materialized, they are never marked source-removed, and they are reported so an
    #: operator can see why a transcript is missing from the corpus.
    rejected_session_ids: tuple[str, ...] = ()

    @property
    def unreadable_session_ids(self) -> frozenset[str]:
        """Ids of the sessions this scan could not read."""
        return frozenset(self.unreadable)

    def with_unreadable(self, extra: Mapping[str, str]) -> SourceScan:
        """A copy of this scan carrying more unreadable ``{session_id: main_jsonl}``.

        Lets a caller that resolved :attr:`unlistable_dirs` to session ids
        fold them in, so source-removal marking, watermark retention and the pass
        report all read one unreadable set instead of three.
        """
        if not extra:
            return self
        return SourceScan(
            sessions=self.sessions,
            unreadable=MappingProxyType({**self.unreadable, **extra}),
            unlistable_dirs=self.unlistable_dirs,
            rejected_session_ids=self.rejected_session_ids,
        )


def _mtime_ns(path: Path) -> int | None:
    """``st_mtime_ns`` for ``path``; ``None`` when it vanished mid-scan.

    Every other ``OSError`` propagates so the caller can tell "deleted" from
    "could not read".
    """
    try:
        return path.stat().st_mtime_ns
    except FileNotFoundError:
        # A transcript deleted between glob and stat is a normal race on a
        # live corpus, not an error: it simply isn't part of this scan.
        logger.debug("scan: {} vanished mid-scan; skipping", path)
        return None


def _session_mtimes(main_jsonl: Path, layout: SourceLayout) -> dict[str, int] | None:
    """``{path: mtime_ns}`` for one session, or ``None`` when its main file vanished.

    Side-files are the transcripts, ``*.meta.json`` sidecars and
    ``*.jsonl.record`` files under the session dir (:data:`WATCHED_SIDE_FILE_GLOBS`). A vanished SIDE-file is
    simply omitted: the session is still part of the scan, and the missing entry is exactly the staleness signal that makes it
    re-materialize. Raises ``OSError`` when any source could not be stat'd.
    """
    main_mtime = _mtime_ns(main_jsonl)
    if main_mtime is None:
        return None
    mtimes = {str(main_jsonl): main_mtime}

    if not layout.has_side_files:
        return mtimes
    side_dir = main_jsonl.parent / main_jsonl.stem
    if side_dir.is_dir():
        watched = {path for pattern in WATCHED_SIDE_FILE_GLOBS for path in side_dir.rglob(pattern)}
        for side_file in sorted(watched):
            side_mtime = _mtime_ns(side_file)
            if side_mtime is not None:
                mtimes[str(side_file)] = side_mtime
    return mtimes


def _list_dir(directory: Path) -> list[Path] | None:
    """Sorted entries of ``directory``; ``[]`` if it vanished, ``None`` if unlistable.

    ``Path.glob`` swallows a ``PermissionError`` on a directory it cannot
    open and simply yields nothing, which is indistinguishable from an empty
    directory — and "empty" makes every session under it look deleted. Listing each
    level explicitly is what keeps the two apart.
    """
    try:
        return sorted(directory.iterdir())
    except FileNotFoundError:
        logger.debug("scan: directory {} vanished mid-scan; skipping", directory)
        return []
    except OSError as error:
        logger.warning(
            "scan: cannot list directory {} ({}); its sessions are unreadable "
            "this pass and are NOT treated as deleted",
            directory,
            error,
        )
        return None


def _transcript_dirs(source_root: Path, layout: SourceLayout) -> tuple[list[Path], list[str]]:
    """The directories that hold transcripts, plus every dir that would not list.

    Descends exactly ``layout.transcript_depth`` levels, listing each one, so an
    unopenable directory at ANY level is reported as unlistable instead of
    reading as empty. Claude Code stops at the project dirs; Codex walks
    year -> month -> day.
    """
    level = [source_root]
    unlistable: list[str] = []
    for _ in range(layout.transcript_depth):
        next_level: list[Path] = []
        for directory in level:
            entries = _list_dir(directory)
            if entries is None:
                unlistable.append(str(directory))
                continue
            next_level.extend(entry for entry in entries if entry.is_dir())
        level = sorted(next_level)
    return level, unlistable


def _is_regular_file(path: Path) -> bool:
    """Whether ``path`` is a regular file, or a link to one; ``True`` when that cannot be told.

    Absence is the one answer that is safely "no". Any other ``stat`` failure
    says nothing about what the entry is, so it is not taken for a directory:
    the caller keeps the entry, and the scan then reports the session as
    unreadable instead of reading another file in its place.
    """
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return stat.S_ISREG(mode)


def _other_form(transcript: Path, layout: SourceLayout) -> Path | None:
    """The regular file holding ``transcript`` in its other on-disk form, or ``None``.

    Codex swaps a rollout's form in place: it publishes the compressed file and
    removes the plain one, and the reverse when a session is resumed. A scan
    that listed one form can find it gone by the time it stats it, with the
    session still on disk under the other name.
    """
    name = transcript.name
    other = layout.plain_name(name) if layout.is_compressed(name) else layout.compressed_name(name)
    if other is None or other == name:
        return None
    path = transcript.with_name(other)
    return path if _is_regular_file(path) else None


def _locate(listed: Path, layout: SourceLayout) -> tuple[Path, dict[str, int] | None]:
    """A session's main file and its mtimes; the mtimes are ``None`` when the session is gone.

    The main file is ``listed``, or the session's other form when ``listed``
    vanished after the listing: leaving the session out of the scan would mark
    a session that is still on disk as source-removed. Raises ``OSError`` when
    a source could not be stat'd.
    """
    mtimes = _session_mtimes(listed, layout)
    if mtimes is not None:
        return listed, mtimes
    other = _other_form(listed, layout)
    if other is None:
        return listed, None
    return other, _session_mtimes(other, layout)


def _transcripts(transcript_dir: Path, layout: SourceLayout) -> list[Path] | None:
    """List one dir's transcript files for this agent, or ``None`` if unlistable.

    A Codex rollout stored compressed (``rollout-*.jsonl.zst``) is listed like
    a plain one, except while its plain FILE is beside it: then the plain file
    is the session and the compressed one is not read. That is Codex's rule
    (``should_skip_compressed_sibling``) for the time both exist, during
    compression and while a resumed session is written back to plain. The
    plain name wins as a regular file only. A directory under that name is no
    rollout, so it does not hide the compressed one and is left out itself.
    Only a name present in both forms is examined, so a directory of plain
    transcripts costs no ``stat`` here.
    """
    entries = _list_dir(transcript_dir)
    if entries is None:
        return None
    names = {entry.name for entry in entries}
    # Each plain name whose compressed form is also listed, and whether it is a file.
    plain_is_file = {
        entry.name: _is_regular_file(entry)
        for entry in entries
        if layout.compressed_name(entry.name) in names
    }
    listed: list[Path] = []
    for entry in entries:
        if not layout.is_transcript(entry.name):
            continue
        if layout.is_compressed(entry.name):
            if plain_is_file.get(layout.plain_name(entry.name), False):
                continue
        elif not plain_is_file.get(entry.name, True):
            continue
        listed.append(entry)
    return listed


def scan_sources(
    source_root: Path,
    layout: SourceLayout = CLAUDE_CODE_LAYOUT,
) -> SourceScan:
    """Discover every session under ``source_root``, separating unreadable and rejected ones.

    Sessions come back sorted by session id so the scan itself is
    deterministic input to :func:`atif_corpus.domain.sessions.build_plan`.
    An absent or empty root yields an empty scan — a fresh machine is not an
    error condition.

    Absence is separated from unreadability at EVERY level: a session whose
    ``stat`` failed lands in :attr:`SourceScan.unreadable`, and any directory
    that could not be LISTED — the root, a Claude Code project dir, a Codex
    year/month/day dir — lands in :attr:`SourceScan.unlistable_dirs`. Its
    sessions were never discovered, so only the caller's watermark knows which
    ids they were.

    ``layout`` defaults to Claude Code's shape, which is what every caller
    predating Codex support meant.
    """
    if not source_root.is_dir():
        logger.debug("scan: source root {} does not exist", source_root)
        return SourceScan()

    transcript_dirs, unlistable = _transcript_dirs(source_root, layout)

    sessions: list[SessionSource] = []
    unreadable: dict[str, str] = {}
    rejected: list[str] = []
    for transcript_dir in transcript_dirs:
        transcripts = _transcripts(transcript_dir, layout)
        if transcripts is None:
            unlistable.append(str(transcript_dir))
            continue
        for main_jsonl in transcripts:
            session_id = layout.session_id(main_jsonl.name)
            if session_id is None:
                logger.debug(
                    "scan: {} is not a {} transcript name; skipping",
                    main_jsonl,
                    layout.agent.value,
                )
                continue
            rejection = session_id_rejection(session_id)
            if rejection is not None:
                # The one outside influence on a corpus path. A name that fails
                # here never becomes a directory, a watermark key, or a SQL
                # parameter; it is reported instead of guessed at.
                logger.warning(
                    "scan: rejecting session name {!r} from {} ({}); nothing from it "
                    "is materialized",
                    session_id,
                    main_jsonl,
                    rejection,
                )
                rejected.append(session_id)
                continue
            try:
                source, mtimes = _locate(main_jsonl, layout)
            except OSError as error:
                logger.warning(
                    "scan: cannot stat sources of session {} ({}); skipping this pass "
                    "and NOT treating it as deleted",
                    session_id,
                    error,
                )
                unreadable[session_id] = str(main_jsonl)
                continue
            if mtimes is None:
                continue
            sessions.append(
                SessionSource(
                    session_id=session_id,
                    session_jsonl=str(source),
                    source_mtimes=mtimes,
                )
            )
    sessions.sort(key=lambda s: s.session_id)
    logger.debug(
        "scan: {} sessions ({} unreadable, {} unlistable dirs, {} rejected names) under {} as {}",
        len(sessions),
        len(unreadable),
        len(unlistable),
        len(rejected),
        source_root,
        layout.agent.value,
    )
    return SourceScan(
        sessions=tuple(sessions),
        unreadable=MappingProxyType(dict(unreadable)),
        unlistable_dirs=tuple(unlistable),
        rejected_session_ids=tuple(sorted(rejected)),
    )


def scan_source_root(
    source_root: Path,
    layout: SourceLayout = CLAUDE_CODE_LAYOUT,
) -> tuple[SessionSource, ...]:
    """The sessions found under ``source_root`` — :func:`scan_sources` without diagnostics.

    For read-only callers that plan but never mark: only source-removal
    marking needs ``unreadable_session_ids``, and a caller that marks must
    reach for :func:`scan_sources` and handle it. Dropping the
    diagnostics loses no operator signal here — :func:`scan_sources` logs each
    unreadable session and unlistable directory at WARNING, and the CLI's sink
    is WARNING-and-up on stderr, so an unreadable source still announces
    itself alongside the status output.
    """
    return scan_sources(source_root, layout).sessions

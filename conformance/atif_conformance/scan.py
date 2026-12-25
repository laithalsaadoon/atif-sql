# SPDX-License-Identifier: Apache-2.0

"""Walk a transcript root and feed every record to a conformance inventory.

The thin reader under :mod:`atif_conformance.allowlist`. It finds the
transcript files under a source root, parses each line, and hands the record
to an :class:`~atif_conformance.allowlist.Inventory` with the path it came
from. Read-only and single-process: files are opened for reading and
nothing is written, moved or copied.

DISCOVERY is by name at any depth, which is wider than materialize's scan on
purpose: every ``*.jsonl`` under a Claude Code root (main transcripts,
subagent side files and workflow journals alike), every ``rollout-*.jsonl``
under a Codex root. A record type that only a side file carries still has to
be seen.

COMPRESSED ROLLOUTS. Codex can store a cold rollout zstd-compressed, as
``rollout-*.jsonl.zst`` (``codex-rs/rollout/src/compression.rs`` at
``rust-v0.177.1``, behind the ``local_thread_store_compression`` feature). It
is found like a plain one and its records are read by decoding it here, with a
decoder of this module's own, so a release that changes the form shows up as a
file this scan could not read and never as a session nobody listed. While the
plain file sits beside it the compressed one is left out, which is Codex's
rule. A compressed file that is not zstd, is empty or cut short, or decodes to
more than :data:`MAX_DECODED_BYTES` counts as unreadable.

This is not the converter's reader
(``atif_converter.infrastructure.raw_records``), which reads one session once,
fingerprints it and re-checks it. This module reads many sessions and keeps
nothing of them but names, so a file that changes mid-scan costs a partial
last line at worst, which is counted in ``unparsed_lines`` and, because it
does not end in a newline, in ``partial_last_lines`` too.

SIDECARS. Claude Code writes ``agent-<id>.meta.json`` beside a subagent's
``agent-<id>.jsonl``, and the conversion reads it. The scan reads the sidecar
of every subagent transcript it is given and hands its keys to the inventory.

SIDE FILES. A Claude Code session keeps more than transcripts under the
directory named after it: tool results spilled to a file and, from 2.1.339,
a record of the model calls made outside the main thread
(``subagents/model-calls/calls.jsonl.record``). A file the readers were never
taught is listed by nobody and fails nowhere, so the scan lists every file
under the side directory of each session it is given and hands its form
(:func:`side_file_form`) to the inventory. Only names are read: no side file
is opened here unless it is a transcript or a sidecar.

WHAT IT COULD NOT READ is counted, never passed over: a directory the walk
could not list, a file it could not stat or open. A caller that reports "no
unknown shape" has to know whether the scan looked at everything, and a
permission error is how a scan looks at nothing. A file or directory that is
gone by the time it's reached is the one exception: sessions are deleted
while a scan runs, and a file that no longer exists holds no shape.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast

import zstandard
from loguru import logger

from atif_conformance.allowlist import Inventory
from atif_converter.domain.agents import AgentSource

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

_TRANSCRIPT_SUFFIX: Final = ".jsonl"
#: What Codex appends to a rollout's name when it stores it zstd-compressed.
COMPRESSED_SUFFIX: Final = ".zst"
#: The most a compressed rollout may decode to before the scan gives up on it,
#: and the largest zstd window it may ask for (zstd's default decoder limit).
MAX_DECODED_BYTES: Final = 2 * 1024 * 1024 * 1024
_MAX_ZSTD_WINDOW_BYTES: Final = 1 << 27
#: Compressed bytes decoded per step: keeps what one step can return bounded.
_COMPRESSED_FEED_BYTES: Final = 4096
_CODEX_ROLLOUT_PREFIX: Final = "rollout-"
_SUBAGENT_PREFIX: Final = "agent-"
_SIDECAR_SUFFIX: Final = ".meta.json"
#: What :func:`side_file_form` writes for a file name with no dot after its first character.
NO_SUFFIX: Final = "(no suffix)"


@dataclass(frozen=True, slots=True)
class TranscriptFile:
    """One transcript file found under a source root."""

    path: Path
    size: int
    mtime: float


@dataclass(slots=True)
class DiscoveryErrors:
    """What a walk could not look at: directories it could not list, files it could not stat."""

    directories: int = 0
    files: int = 0


@dataclass(slots=True)
class ScanStats:
    """What a scan read, and what it could not.

    ``unparsed_lines`` are lines that were not a JSON object, and
    ``partial_last_lines`` those of them that end a file without a newline:
    what a session still being written looks like. ``unreadable_files`` are
    files that exist and could not be opened or read, ``vanished_files``
    files deleted between the listing and the read. ``sidecars`` are the
    subagent sidecars read, and ``unparsed_sidecars`` those that exist and
    were not one JSON object. ``side_files`` are the files listed under the
    sessions' side directories, of any name. ``unparsed_files`` are the files that hold an
    unparsed line or are an unparsed sidecar, in the order they were read.
    """

    files: int = 0
    bytes: int = 0
    unparsed_lines: int = 0
    partial_last_lines: int = 0
    unreadable_files: int = 0
    vanished_files: int = 0
    sidecars: int = 0
    unparsed_sidecars: int = 0
    side_files: int = 0
    unparsed_files: list[str] = field(default_factory=list[str])

    @property
    def unparsed_whole_lines(self) -> int:
        """Lines that were written in full and are not a JSON object."""
        return self.unparsed_lines - self.partial_last_lines


class DamagedCompressedFileError(OSError):
    """A compressed rollout that is not zstd, is cut short, or decodes past the bound."""


def is_compressed(name: str, agent: AgentSource) -> bool:
    """Whether ``name`` is the compressed form of a Codex rollout (``rollout-*.jsonl.zst``)."""
    return (
        agent is AgentSource.CODEX
        and name.startswith(_CODEX_ROLLOUT_PREFIX)
        and name.endswith(_TRANSCRIPT_SUFFIX + COMPRESSED_SUFFIX)
    )


def _is_transcript(name: str, agent: AgentSource) -> bool:
    if is_compressed(name, agent):
        return True
    if not name.endswith(_TRANSCRIPT_SUFFIX):
        return False
    return agent is not AgentSource.CODEX or name.startswith(_CODEX_ROLLOUT_PREFIX)


def _decoded_chunks(path: Path) -> Iterator[bytes]:
    """The decoded bytes of a compressed rollout, frame after frame, bounded."""
    decompressor = zstandard.ZstdDecompressor(max_window_size=_MAX_ZSTD_WINDOW_BYTES)
    frame = decompressor.decompressobj()
    in_frame = False
    seen_frame = False
    decoded = 0
    with path.open("rb") as handle:
        while data := handle.read(_COMPRESSED_FEED_BYTES):
            while data:
                in_frame = True
                seen_frame = True
                try:
                    chunk = frame.decompress(data)
                except zstandard.ZstdError as exc:
                    msg = f"{path.name} is not readable zstd data"
                    raise DamagedCompressedFileError(msg) from exc
                decoded += len(chunk)
                if decoded > MAX_DECODED_BYTES:
                    msg = f"{path.name} decodes to more than {MAX_DECODED_BYTES} bytes"
                    raise DamagedCompressedFileError(msg)
                if chunk:
                    yield chunk
                if not frame.eof:
                    break
                data = frame.unused_data
                frame = decompressor.decompressobj()
                in_frame = False
    if in_frame:
        msg = f"{path.name} ends inside a zstd frame"
        raise DamagedCompressedFileError(msg)
    if not seen_frame:
        # Codex compresses even an empty rollout to a frame, so no bytes at all is a cut-off copy.
        msg = f"{path.name} holds no zstd frame"
        raise DamagedCompressedFileError(msg)


def _lines(path: Path, agent: AgentSource) -> Iterator[bytes]:
    """The lines of a transcript, each with its newline when it has one, in either form."""
    if not is_compressed(path.name, agent):
        with path.open("rb") as handle:
            yield from handle
        return
    # The pieces of the line being read: joined once at its newline, so a long
    # line costs its length and not its length per decoded chunk.
    pending: list[bytes] = []
    for chunk in _decoded_chunks(path):
        pieces = chunk.split(b"\n")
        if len(pieces) == 1:
            pending.append(chunk)
            continue
        yield b"".join((*pending, pieces[0])) + b"\n"
        for piece in pieces[1:-1]:
            yield piece + b"\n"
        pending = [pieces[-1]]
    rest = b"".join(pending)
    if rest:
        yield rest


def transcript_lines(path: Path, agent: AgentSource) -> Iterator[bytes]:
    """The lines of one transcript file as this tool reads them, plain or zstd-compressed.

    Raises
    ------
    OSError
        The file could not be read, or is a compressed rollout that is damaged.
    """
    return _lines(path, agent)


def _is_file(path: Path) -> bool:
    """Whether ``path`` is a regular file or a link to one; true when that cannot be told."""
    try:
        return path.is_file()
    except OSError:
        return True


def discover_transcripts(
    source_root: Path,
    agent: AgentSource,
    *,
    modified_since: float | None = None,
    errors: DiscoveryErrors | None = None,
) -> list[TranscriptFile]:
    """Every transcript file under ``source_root``, sorted by path.

    ``modified_since`` is a Unix time: a file last modified before it is left
    out. A file or directory that vanishes between the listing and the stat is
    skipped. One that is there and can't be listed or stat'ed is logged and
    counted in ``errors`` when the caller passes one.
    """
    found: list[TranscriptFile] = []

    def unlisted(exc: OSError) -> None:
        if isinstance(exc, FileNotFoundError):
            return
        logger.warning("Cannot list directory {} ({}); skipped", exc.filename, exc)
        if errors is not None:
            errors.directories += 1

    for directory, _subdirectories, names in os.walk(source_root, onerror=unlisted):
        present = set(names)
        for name in names:
            if not _is_transcript(name, agent):
                continue
            plain = name.removesuffix(COMPRESSED_SUFFIX)
            if is_compressed(name, agent) and plain in present and _is_file(Path(directory, plain)):
                # Codex reads the plain file while both forms exist. Only a file
                # counts: a broken link under the plain name hides nothing.
                continue
            path = Path(directory, name)
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                logger.warning("Cannot stat transcript {} ({}); skipped", path, exc)
                if errors is not None:
                    errors.files += 1
                continue
            if modified_since is not None and stat.st_mtime < modified_since:
                continue
            found.append(TranscriptFile(path=path, size=stat.st_size, mtime=stat.st_mtime))
    found.sort(key=lambda transcript: transcript.path)
    return found


def _sidecar_of(transcript: Path, agent: AgentSource) -> Path | None:
    """The ``agent-<id>.meta.json`` beside a Claude Code subagent transcript, when it has one."""
    if agent is AgentSource.CODEX or not transcript.name.startswith(_SUBAGENT_PREFIX):
        return None
    return transcript.with_name(transcript.name.removesuffix(_TRANSCRIPT_SUFFIX) + _SIDECAR_SUFFIX)


def _scan_sidecar(sidecar: Path, inventory: Inventory, stats: ScanStats) -> None:
    try:
        document = json.loads(sidecar.read_bytes())
    except FileNotFoundError:
        return
    except (OSError, ValueError, RecursionError):
        document = None
    if not isinstance(document, dict):
        stats.unparsed_sidecars += 1
        stats.unparsed_files.append(str(sidecar))
        return
    stats.sidecars += 1
    inventory.observe_sidecar(cast("dict[str, Any]", document), str(sidecar))


def side_file_form(relative: Path) -> str:
    """The form of a side file: the first directory it sits under, ``*``, and its suffix.

    ``relative`` is the file's path under its session's side directory. The
    suffix is the file name from its first dot (``.jsonl``, ``.meta.json``,
    ``.jsonl.record``), which is what every reader here selects a side file
    by, at any depth. Directories below the first carry ids
    (``workflows/wf_<id>``) and are left out, so
    ``subagents/workflows/wf_1/agent-a.jsonl`` and ``subagents/agent-a.jsonl``
    are both ``subagents/*.jsonl``.
    """
    name = relative.name
    dot = name.find(".", 1)
    suffix = name[dot:] if dot > 0 else NO_SUFFIX
    top = f"{relative.parts[0]}/" if len(relative.parts) > 1 else ""
    return f"{top}*{suffix}"


def _scan_side_files(main: Path, inventory: Inventory, stats: ScanStats) -> None:
    """Hand the form of every file under one session's side directory to the inventory."""
    side_directory = Path(str(main).removesuffix(_TRANSCRIPT_SUFFIX))

    def unlisted(exc: OSError) -> None:
        if isinstance(exc, (FileNotFoundError, NotADirectoryError)):
            return
        logger.warning("Cannot list directory {} ({}); skipped", exc.filename, exc)
        stats.unreadable_files += 1

    for directory, _subdirectories, names in os.walk(side_directory, onerror=unlisted):
        for name in sorted(names):
            path = Path(directory, name)
            stats.side_files += 1
            inventory.observe_side_file(side_file_form(path.relative_to(side_directory)), str(path))


def scan_transcripts(
    files: list[TranscriptFile],
    agent: AgentSource,
    *,
    nested: Mapping[str, tuple[tuple[str, ...], ...]] | None = None,
    sessions: Sequence[Path] = (),
) -> tuple[Inventory, ScanStats]:
    """Read every record of ``files`` into one inventory.

    ``nested`` are the paths the inventory follows below a record's first
    level (:meth:`~atif_conformance.allowlist.HarnessShapes.nested_paths`).
    ``sessions`` are Claude Code main session files: every file under the
    side directory of each is listed by name, whatever it is called, and its
    form goes to the inventory. A side directory that cannot be listed counts
    as an unreadable file.

    A line that isn't a JSON object is counted, not raised: a live session's
    last line can be half written. A file that can't be opened or read is
    counted and logged, one that was deleted since the listing is counted
    apart, and the scan goes on.
    """
    inventory = Inventory(agent=agent, nested=nested or {})
    stats = ScanStats()
    observe = inventory.observe
    for transcript in files:
        source = str(transcript.path)
        try:
            for line in _lines(transcript.path, agent):
                if line.isspace():
                    continue
                try:
                    record = json.loads(line)
                except (ValueError, RecursionError):
                    record = None
                if isinstance(record, dict):
                    observe(cast("dict[str, Any]", record), source)
                    continue
                stats.unparsed_lines += 1
                if not stats.unparsed_files or stats.unparsed_files[-1] != source:
                    stats.unparsed_files.append(source)
                # Only a file's last line can lack its newline.
                if not line.endswith(b"\n"):
                    stats.partial_last_lines += 1
        except FileNotFoundError:
            stats.vanished_files += 1
            continue
        except OSError as exc:
            stats.unreadable_files += 1
            logger.warning("Cannot read transcript {} ({}); skipped", source, exc)
            continue
        stats.files += 1
        stats.bytes += transcript.size
        sidecar = _sidecar_of(transcript.path, agent)
        if sidecar is not None:
            _scan_sidecar(sidecar, inventory, stats)
    if agent is not AgentSource.CODEX:
        for main in sessions:
            _scan_side_files(main, inventory, stats)
    return inventory, stats


@dataclass(frozen=True, slots=True)
class OwnHistory:
    """What a Codex sub-agent rollout says is its own, read by the tool and not the converter.

    ``start`` is the ``subagent_history_start_ordinal`` of the rollout's first
    ``session_meta``: the records below it are a copy of the parent thread's
    turns. ``inherited`` counts those records, and ``own_prompts`` the
    rollout's own ``message`` items that an assistant did not write, each of
    which the conversion turns into exactly one user or system step.
    """

    start: int
    inherited: int
    own_prompts: int


def _whole(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _objects(path: Path, agent: AgentSource) -> list[dict[str, Any]] | None:
    """Every line of ``path`` that is a JSON object, or ``None`` for a file that cannot be read."""
    records: list[dict[str, Any]] = []
    try:
        for line in _lines(path, agent):
            if line.isspace():
                continue
            try:
                record = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(record, dict):
                records.append(cast("dict[str, Any]", record))
    except OSError:
        return None
    return records


def _history_start(records: list[dict[str, Any]]) -> tuple[int, int] | None:
    """Where the first ``session_meta`` sits and the own-history ordinal it states, if any."""
    meta_at = next(
        (at for at, record in enumerate(records) if record.get("type") == "session_meta"), None
    )
    if meta_at is None:
        return None
    payload = records[meta_at].get("payload")
    start = (
        _whole(payload.get("subagent_history_start_ordinal")) if isinstance(payload, dict) else None
    )
    return None if start is None else (meta_at, start)


def stored_images(path: Path, agent: AgentSource) -> int:
    """How many images a Codex rollout's own lines say are kept outside the rollout.

    Codex 0.180.0 can keep an image in its image store and leave a stand-in
    picture in the record; the line then lists the stored image as an object
    in a top-level ``images`` list. This counts those objects with the tool's
    own reader, over the lines that are the rollout's own (see
    :func:`own_history`). 0 for a Claude Code session and for a file that
    cannot be read. Only the kind of each value is read.
    """
    if agent is not AgentSource.CODEX:
        return 0
    records = _objects(path, agent)
    if records is None:
        return 0
    found = _history_start(records)
    count = 0
    for at, record in enumerate(records):
        if found is not None and at != found[0]:
            ordinal = _whole(record.get("ordinal"))
            if ordinal is None or ordinal < found[1]:
                continue
        images = record.get("images")
        if isinstance(images, list):
            count += sum(1 for image in cast("list[Any]", images) if isinstance(image, dict))
    return count


def own_history(path: Path, agent: AgentSource) -> OwnHistory | None:
    """The own-history boundary a Codex rollout states, or ``None`` when it states none.

    ``None`` too for a Claude Code session, and for a file that cannot be
    read: the ``read-sessions`` row reports that one. Only types, roles and
    ordinals are read.
    """
    if agent is not AgentSource.CODEX:
        return None
    records = _objects(path, agent)
    if records is None:
        return None
    found = _history_start(records)
    if found is None:
        return None
    meta_at, start = found
    inherited = 0
    own_prompts = 0
    for at, record in enumerate(records):
        if at == meta_at:
            continue
        ordinal = _whole(record.get("ordinal"))
        if ordinal is None or ordinal < start:
            inherited += 1
            continue
        item = record.get("payload")
        if (
            record.get("type") == "response_item"
            and isinstance(item, dict)
            and item.get("type") == "message"
            and item.get("role") != "assistant"
        ):
            own_prompts += 1
    return OwnHistory(start=start, inherited=inherited, own_prompts=own_prompts)


__all__ = [
    "COMPRESSED_SUFFIX",
    "MAX_DECODED_BYTES",
    "NO_SUFFIX",
    "DamagedCompressedFileError",
    "DiscoveryErrors",
    "OwnHistory",
    "ScanStats",
    "TranscriptFile",
    "discover_transcripts",
    "is_compressed",
    "own_history",
    "scan_transcripts",
    "side_file_form",
    "stored_images",
    "transcript_lines",
]

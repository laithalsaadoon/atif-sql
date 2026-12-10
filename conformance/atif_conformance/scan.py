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

This is not the converter's reader
(``atif_converter.infrastructure.raw_records``), which reads one session once,
fingerprints it and re-checks it. This module reads many sessions and keeps
nothing of them but names, so a file that changes mid-scan costs a partial
last line at worst, which is counted in ``unparsed_lines`` and, because it
does not end in a newline, in ``partial_last_lines`` too.

SIDECARS. Claude Code writes ``agent-<id>.meta.json`` beside a subagent's
``agent-<id>.jsonl``, and the conversion reads it. The scan reads the sidecar
of every subagent transcript it is given and hands its keys to the inventory.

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

from loguru import logger

from atif_conformance.allowlist import Inventory
from atif_converter.domain.agents import AgentSource

if TYPE_CHECKING:
    from collections.abc import Mapping

_TRANSCRIPT_SUFFIX: Final = ".jsonl"
_CODEX_ROLLOUT_PREFIX: Final = "rollout-"
_SUBAGENT_PREFIX: Final = "agent-"
_SIDECAR_SUFFIX: Final = ".meta.json"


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
    were not one JSON object. ``unparsed_files`` are the files that hold an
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
    unparsed_files: list[str] = field(default_factory=list[str])

    @property
    def unparsed_whole_lines(self) -> int:
        """Lines that were written in full and are not a JSON object."""
        return self.unparsed_lines - self.partial_last_lines


def _is_transcript(name: str, agent: AgentSource) -> bool:
    if not name.endswith(_TRANSCRIPT_SUFFIX):
        return False
    return agent is not AgentSource.CODEX or name.startswith(_CODEX_ROLLOUT_PREFIX)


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
        for name in names:
            if not _is_transcript(name, agent):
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


def scan_transcripts(
    files: list[TranscriptFile],
    agent: AgentSource,
    *,
    nested: Mapping[str, tuple[tuple[str, ...], ...]] | None = None,
) -> tuple[Inventory, ScanStats]:
    """Read every record of ``files`` into one inventory.

    ``nested`` are the paths the inventory follows below a record's first
    level (:meth:`~atif_conformance.allowlist.HarnessShapes.nested_paths`).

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
            with transcript.path.open("rb") as handle:
                for line in handle:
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
    return inventory, stats


__all__ = [
    "DiscoveryErrors",
    "ScanStats",
    "TranscriptFile",
    "discover_transcripts",
    "scan_transcripts",
]

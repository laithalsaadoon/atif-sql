# SPDX-License-Identifier: Apache-2.0

"""Atomic file writes: tmp-in-same-dir + fsync + rename, never a partial artifact.

atif-duck reads the corpus with no coordination — no locks, no journal — so
the ONLY correctness lever the writer has is that every artifact path either
holds a complete previous version or a complete new version. ``os.replace``
of a sibling tmp file gives exactly that on POSIX (same filesystem, atomic
rename); a failure mid-serialization leaves the destination untouched and
the tmp file removed.

Durability, not just visibility: write ORDER is not persistence order across
a kernel crash or power loss — a journalling filesystem can replay the
renames while the data blocks are still dirty, publishing a ``meta.json``
(which atif-duck treats as "this session is complete") next to a
zero-length ``trajectory.json``. Every writer here therefore fsyncs the tmp
file BEFORE the rename, and the directory holding the renamed entries after,
so persistence order matches write order. The corpus is regenerable, so this
is cheap insurance rather than a hot-path cost.
"""

from __future__ import annotations

import json
import os
import shutil
from typing import TYPE_CHECKING, Any

from loguru import logger

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator
    from pathlib import Path

#: Compact separators for trajectory.json, fixed by CONTRACT.md.
COMPACT_SEPARATORS: tuple[str, str] = (",", ":")

#: zstd level for the compressed artifacts. The library default: on the
#: copied corpora it stores the JSON artifacts at about a tenth of their size
#: at a few hundred MB/s on one core, and the level is part of what makes a
#: pool worker and ``--workers 1`` write the same bytes, so it is pinned here
#: rather than left to the library.
ZSTD_LEVEL: int = 3


def _tmp_sibling(path: Path) -> Path:
    """A tmp path in the SAME directory (rename across filesystems isn't atomic)."""
    return path.with_name(f".{path.name}.tmp-{os.getpid()}")


def fsync_dir(path: Path) -> None:
    """Flush ``path``'s directory entries so renames into it survive power loss.

    A rename is metadata: without this the entry can be lost even though the
    file it names was fsynced. Best-effort — a filesystem that refuses
    ``O_RDONLY`` fsync on a directory must not fail a materialization pass
    over a durability upgrade.
    """
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError as error:
        logger.debug("fsync_dir: cannot open {} ({}); skipping", path, error)
        return
    try:
        os.fsync(fd)
    except OSError as error:
        logger.debug("fsync_dir: fsync of {} failed ({}); skipping", path, error)
    finally:
        os.close(fd)


def write_json_atomic(
    path: Path,
    obj: Any,
    *,
    compact: bool = False,
    indent: int | None = None,
) -> None:
    """Serialize ``obj`` as JSON to ``path`` atomically and durably.

    Streams ``json.dump`` into the tmp file — an object that fails to
    serialize partway (the mid-write failure the tests pin) leaves a partial
    TMP file, which is unlinked, and never a partial destination. The tmp
    file is fsynced before the rename so its bytes are on stable storage
    before the name that publishes them, and the parent directory after so
    the rename itself survives power loss.
    """
    tmp = _tmp_sibling(path)
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            if compact:
                json.dump(obj, handle, separators=COMPACT_SEPARATORS)
            else:
                json.dump(obj, handle, indent=indent)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        tmp.replace(path)
    except BaseException:
        logger.debug("atomic write failed; removing tmp {}", tmp)
        tmp.unlink(missing_ok=True)
        raise
    fsync_dir(path.parent)


def _json_chunks(obj: Any, *, compact: bool) -> Iterator[str]:
    """``obj`` serialized in pieces, exactly as :func:`write_json_atomic` serializes it."""
    encoder = json.JSONEncoder(separators=COMPACT_SEPARATORS if compact else None)
    yield from encoder.iterencode(obj)
    yield "\n"


def _zstd_compressor() -> Any:
    import zstandard

    return zstandard.ZstdCompressor(level=ZSTD_LEVEL, write_content_size=True, threads=0)


def _write_zstd_chunks(path: Path, chunks: Callable[[], Iterable[bytes]], size: int) -> None:
    """Compress ``chunks()`` (``size`` bytes in all) into ``path`` atomically and durably.

    The frame records ``size`` as its content size, so a reader learns the
    document's size from the first bytes of the file. Same tmp, fsync, rename,
    fsync-dir discipline as :func:`write_json_atomic`.
    """
    tmp = _tmp_sibling(path)
    try:
        with tmp.open("wb") as handle:
            with _zstd_compressor().stream_writer(handle, size=size, closefd=False) as writer:
                for chunk in chunks():
                    writer.write(chunk)
            handle.flush()
            os.fsync(handle.fileno())
        tmp.replace(path)
    except BaseException:
        logger.debug("atomic write failed; removing tmp {}", tmp)
        tmp.unlink(missing_ok=True)
        raise
    fsync_dir(path.parent)


def write_json_zstd_atomic(path: Path, obj: Any, *, compact: bool = False) -> None:
    """Write what :func:`write_json_atomic` would write, zstd-compressed, to ``path``.

    Serializes twice: once to count the bytes (the frame header carries the
    content size, which readers size their JSON parser from) and once into
    the compressor, so no serialized copy of a large document is ever held in
    memory. Decompressed, the file is byte for byte the plain artifact.
    """

    def chunks() -> Iterator[bytes]:
        for piece in _json_chunks(obj, compact=compact):
            yield piece.encode("utf-8")

    size = sum(len(chunk) for chunk in chunks())
    _write_zstd_chunks(path, chunks, size)


def write_bytes_zstd_atomic(path: Path, data: bytes) -> None:
    """Write ``data`` zstd-compressed to ``path`` atomically and durably, one frame that records its size."""
    _write_zstd_chunks(path, lambda: (data,), len(data))


def write_text_zstd_atomic(path: Path, text: str) -> None:
    """Write ``text`` zstd-compressed to ``path`` atomically and durably (see :func:`write_text_atomic`)."""
    write_bytes_zstd_atomic(path, text.encode("utf-8"))


def replace_dir_atomic(tmp_dir: Path, dst_dir: Path) -> None:
    """Swap a fully-written ``tmp_dir`` into place at ``dst_dir``.

    The directory rename is the atomicity boundary for an artifact SET: a
    reader either sees the complete previous generation at ``dst_dir`` or
    the complete new one, never a mix. ``tmp_dir`` must be on the same
    filesystem AND must live OUTSIDE any directory readers glob (DuckDB's
    ``read_json`` glob matches dot-dirs, verified on 1.5) — atif-corpus
    stages under ``<corpus_root>/.staging/``, which no reader glob touches.

    ``os.replace`` cannot overwrite a non-empty directory, so an existing
    ``dst_dir`` is first renamed aside NEXT TO ``tmp_dir`` (outside the
    globbed tree) and removed after the swap; an EXCEPTION between the two
    renames triggers the restore below.

    What this does NOT survive: a SIGKILL or power loss in the window
    between the aside-rename and the swap leaves NO generation at
    ``dst_dir`` — no in-process handler can run there, and POSIX offers no
    atomic directory exchange (``renameat2(RENAME_EXCHANGE)`` is
    Linux-specific and unexposed). Recovery is owned by the next pass, not
    by this function:
    :func:`atif_corpus.application.materialize.materialize` sweeps
    ``.staging/`` at pass start and force-replans any session the watermark
    claims is current but whose dir is absent. A reader that catches the
    window sees a missing session, never a torn one.
    """
    old = tmp_dir.with_name(f"{tmp_dir.name}.old-{os.getpid()}")
    shutil.rmtree(old, ignore_errors=True)
    fsync_dir(tmp_dir)
    if dst_dir.is_dir():
        dst_dir.rename(old)
    try:
        tmp_dir.replace(dst_dir)
    except BaseException:
        logger.debug("dir swap failed; restoring previous generation at {}", dst_dir)
        if old.is_dir() and not dst_dir.exists():
            old.rename(dst_dir)
        raise
    fsync_dir(dst_dir.parent)
    shutil.rmtree(old, ignore_errors=True)


#: Stored blobs are read-only, like the columnar artifacts: nothing rewrites
#: a content-addressed file in place.
_BLOB_MODE: int = 0o444


def write_blob_atomic(path: Path, data: bytes) -> bool:
    """Store a content-addressed blob at ``path`` unless it is already there.

    Returns ``True`` when this call wrote the file, ``False`` when a file of
    the same size already held the name (the name IS the content hash, so a
    same-size file under it is the same bytes, written by an earlier session
    or a concurrent worker). A file of another size under the name is a torn
    or foreign file and is replaced.

    Same discipline as :func:`write_json_atomic`: a pid-suffixed tmp sibling,
    fsynced before the rename that publishes it, the directory fsynced after.
    Two workers storing the same blob at once each rename a complete file of
    identical bytes into place, so neither can expose a partial one.
    """
    try:
        if path.stat().st_size == len(data):
            return False
    except FileNotFoundError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = _tmp_sibling(path)
    try:
        with tmp.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        tmp.chmod(_BLOB_MODE)
        tmp.replace(path)
    except BaseException:
        logger.debug("blob write failed; removing tmp {}", tmp)
        tmp.unlink(missing_ok=True)
        raise
    fsync_dir(path.parent)
    return True


def write_text_atomic(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` atomically and durably.

    Same discipline as :func:`write_json_atomic`: tmp sibling, fsync the data
    before the rename that publishes it, fsync the parent directory after so
    the rename survives power loss.
    """
    tmp = _tmp_sibling(path)
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        tmp.replace(path)
    except BaseException:
        logger.debug("atomic write failed; removing tmp {}", tmp)
        tmp.unlink(missing_ok=True)
        raise
    fsync_dir(path.parent)

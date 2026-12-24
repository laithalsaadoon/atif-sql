# SPDX-License-Identifier: Apache-2.0

"""Read the raw records of a session, main JSONL plus every side-file, in one pass.

The single raw-record reader the converter, the census, the edges emitter and
the enrichment pass share. Discovery mirrors the contract: rglob over the
session's sibling dir filtered to ``*.jsonl`` (``*.meta.json`` excluded by the
suffix filter), which includes workflow-nested
``subagents/workflows/wf_*/agent-*.jsonl``. File reads only: no harbor, no
env, no network.

ONE READ, ONE PARSE. :func:`load_session` opens each discovered file once and
streams its bytes through a digest on the way to the JSON parser, so the
fingerprint it records is the fingerprint of exactly the bytes that were
parsed. The parsed records are handed to the converter AND to the audit
(census, edges, enrichment), so the three artifacts cannot describe different
bytes: they come from one list. Before this pass existed the converter and the
audit each parsed the files and the snapshot hashed them separately, three
hash passes and two parses of every session, the largest ones included.

SIDECARS. Claude Code writes one ``agent-<id>.meta.json`` beside each subagent
transcript, recording the subagent's type, its description and the
``toolUseId`` of the Task/Agent call that spawned it. They are not JSONL and
carry no records, so they stay out of :attr:`LoadedSession.records_by_file`
(the census and edges count records, and a sidecar is not one). The same pass
reads each one once, fingerprints it, and parses it into
:attr:`LoadedSession.sidecars`, and the snapshot re-check covers them too, so a
sidecar rewritten mid-conversion refuses the session exactly as a transcript
would.

A :class:`SessionSnapshot` names a fixed set of source files and carries the
change evidence for each, an mtime/size/content-digest fingerprint, and
NOTHING else. Claude Code appends to a live session at any moment, so the
snapshot is re-checked with :func:`mutated_files` once the artifacts are
built; an unchanged fingerprint set is the evidence that the session held
still for the whole window, including while it was being read. The digest is
what catches a same-length rewrite inside one mtime tick, so the re-check
hashes the bytes again rather than trusting the stat pair.

COMPRESSED ROLLOUTS. Codex can store a cold rollout as
``rollout-<ts>-<uuid>.jsonl.zst`` (``codex-rs/rollout/src/compression.rs``,
behind the ``local_thread_store_compression`` feature, under development and
off by default at ``rust-v0.177.1``): the plain file's bytes in zstd frames,
under the plain name plus ``.zst``. :func:`open_transcript_text` is the one
place the compressed form is decoded, and every reader in this module opens a
transcript through it. The fingerprint of a compressed rollout is the
fingerprint of the file AS STORED (its compressed bytes), so the verifying
re-read and the source archive stay a plain byte copy of what is on disk; the
records come from decoding those same bytes in the same pass. What decoding
may cost is bounded four ways: see :data:`MAX_DECODED_TRANSCRIPT_BYTES`,
:data:`MAX_DECODED_TRANSCRIPT_LINE_BYTES`, :data:`MAX_DECODED_TRANSCRIPT_LINES`
and :data:`MAX_DECODED_TRANSCRIPT_VALUES`.
"""

from __future__ import annotations

import hashlib
import io
import json
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, NoReturn, Protocol, override

import zstandard
from loguru import logger

from atif_converter.domain.errors import ConversionError

if TYPE_CHECKING:
    from collections.abc import Buffer, Callable, Generator, Iterable, Iterator

    from atif_converter.infrastructure.source_archive import SourceArchiveWriter

#: A transcript's suffix, and the suffix Codex appends to it for a rollout it
#: stores compressed (``COMPRESSED_SUFFIX`` in upstream's ``compression.rs``).
TRANSCRIPT_SUFFIX = ".jsonl"
COMPRESSED_SUFFIX = ".zst"
COMPRESSED_TRANSCRIPT_SUFFIX = TRANSCRIPT_SUFFIX + COMPRESSED_SUFFIX

#: The most bytes one compressed transcript may decode to. A plain transcript
#: costs what it occupies on disk; a zstd frame can decode to tens of thousands
#: of times its size, so the decoded side needs bounds of its own. 1 GiB is
#: far more than a rollout a release writes, so no real rollout comes near
#: it, and it caps what a hostile one can cost. Text costs memory
#: beyond its bytes: one character outside the Basic Multilingual Plane makes
#: Python hold the whole string that carries it at four bytes a character, so
#: the strings of a transcript at this bound can take 4 GiB. Measured: such a
#: file, 33 KB on disk, peaked at 5 GiB as eight string lines and at 8 GiB as
#: eight assistant messages the conversion joins into one, which is what a
#: plain rollout of the same text costs.
MAX_DECODED_TRANSCRIPT_BYTES = 1024 * 1024 * 1024

#: The most bytes one line of a compressed transcript may hold. A line is in
#: memory several times while it is parsed (the line, its stripped copy, the
#: parsed strings), each at up to four bytes a character, so one line costs up
#: to thirteen times its bytes: 128 MiB of it measured 1.7 GiB, where 2 GiB in
#: one line ran past 12 GiB. A rollout line is one record, and no record a
#: release writes comes near this size.
MAX_DECODED_TRANSCRIPT_LINE_BYTES = 128 * 1024 * 1024

#: The most lines one compressed transcript may decode to, blank ones included.
#: The byte bounds leave this path open: a file of ``{}`` lines stays far under
#: them while every three bytes cost a parse step and a parsed object some
#: twenty-five times their size. Every line Codex writes carries a timestamp, a
#: type and a payload, so a rollout needs lines averaging under 256 bytes to
#: reach this count before the byte bound (1 GiB / 256).
MAX_DECODED_TRANSCRIPT_LINES = 4 * 1024 * 1024

#: The most JSON values one compressed transcript may parse to, counted as one
#: for each line plus one for each ``,``, ``:``, ``[`` and ``{`` in it, and for
#: each ``\u`` escape, which can spell any of them (see
#: :func:`_json_values_bound`). None of the bounds above sees a line of
#: ``[],[],[],`` repeated, which is all structure and parses to some
#: twenty-five times its size: 256 MiB of it cost over 6 GiB. The count takes
#: in the characters inside strings as well, because the conversion parses
#: some strings again (a tool call's arguments are JSON inside a string), and
#: structure hidden there costs the same. Records are mostly structure, so
#: that adds little to a real rollout's count: a Codex record holds a few dozen
#: values, and this is hundreds of thousands of records.
MAX_DECODED_TRANSCRIPT_VALUES = 16 * 1024 * 1024

#: The largest zstd window a compressed transcript may ask for: zstd's own
#: default decoder limit (``ZSTD_WINDOWLOG_LIMIT_DEFAULT``, 2**27), which is
#: what Codex's reader accepts. Stated here so the memory one frame can demand
#: does not depend on the library's default.
MAX_ZSTD_WINDOW_BYTES = 1 << 27

#: Compressed bytes handed to the decoder per call. A zstd block of four bytes
#: can decode to 128 KiB, so one call returns at most about 32,000 times this:
#: 128 MiB, which is what one step can overshoot the decoded bound by.
_COMPRESSED_FEED_BYTES = 4096


def is_compressed_transcript(path: Path) -> bool:
    """Whether ``path`` is named as a zstd-compressed transcript (``<name>.jsonl.zst``).

    The plain name under the ``.zst`` has to be a transcript's by the same
    rule as a plain file's, its suffix, so a file named just ``.jsonl.zst`` is
    not one, as a file named just ``.jsonl`` is not.
    """
    name = path.name
    plain = Path(name.removesuffix(COMPRESSED_SUFFIX))
    return name.endswith(COMPRESSED_SUFFIX) and plain.suffix == TRANSCRIPT_SUFFIX


def is_transcript_name(path: Path, *, compressed_ok: bool = False) -> bool:
    """Whether ``path`` is named as a transcript: ``*.jsonl``, or ``*.jsonl.zst`` when allowed."""
    if path.suffix == TRANSCRIPT_SUFFIX:
        return True
    return compressed_ok and is_compressed_transcript(path)


def plain_transcript_path(path: Path) -> Path:
    """The plain ``.jsonl`` path of a transcript, whichever form ``path`` names.

    Codex's canonical name for a rollout is the plain one (the timestamp and
    the id are parsed from it), so everything derived from a transcript's NAME
    goes through here and does not change when Codex compresses the file.
    """
    if is_compressed_transcript(path):
        return path.with_name(path.name.removesuffix(COMPRESSED_SUFFIX))
    return path


def session_side_dir(session_jsonl: Path) -> Path:
    """The directory a session's side files sit under: the transcript's plain name, no suffix."""
    return session_jsonl.parent / plain_transcript_path(session_jsonl).stem


class _ZstdTranscriptReader(io.RawIOBase):
    """Decode a compressed transcript's zstd frames, bounded, and refuse a damaged one.

    Reads every frame in the file, as Codex's reader does (it writes one).
    ``zstandard``'s own stream reader returns a short read for a frame that is
    cut off, which would convert the first half of a damaged rollout as if it
    were the whole session; this reader knows whether the last frame ended, and
    raises :class:`ConversionError` when it did not, when the bytes are not
    zstd, when the file holds no frame at all, and when the output passes
    :data:`MAX_DECODED_TRANSCRIPT_BYTES` or one line of it passes
    :data:`MAX_DECODED_TRANSCRIPT_LINE_BYTES`. Whether a frame ended is read
    from the frame itself, never from a content size in its header, so a frame
    that declares none is held to the same rule. A file of no bytes is refused
    too: Codex compresses even an empty rollout to a frame, so an empty
    ``.jsonl.zst`` is a copy that was cut off, not a session with nothing in it.
    """

    def __init__(self, raw: io.RawIOBase, path: Path) -> None:
        super().__init__()
        self._raw = raw
        self._path = path
        self._decompressor = zstandard.ZstdDecompressor(max_window_size=MAX_ZSTD_WINDOW_BYTES)
        self._frame = self._decompressor.decompressobj()
        self._in_frame = False
        self._seen_frame = False
        # Decoded bytes not handed out yet, read from ``_offset`` on. One decode
        # step can return far more than one read takes, so the reader walks the
        # buffer by offset: slicing the remainder off per read copies it each time.
        self._pending = b""
        self._offset = 0
        self._decoded = 0
        # Decoded bytes since the last line ending: the length so far of the
        # line the text layer is still assembling.
        self._line_bytes = 0
        self._exhausted = False

    @override
    def readable(self) -> bool:
        return True

    def _refuse(self, reason: str, cause: Exception | None = None) -> NoReturn:
        msg = f"compressed transcript {self._path} {reason}"
        raise ConversionError(msg) from cause

    def _decode(self, data: bytes) -> bytes:
        """Feed ``data`` to the decoder, across frame boundaries; the decoded bytes."""
        out: list[bytes] = []
        while data:
            self._in_frame = True
            self._seen_frame = True
            try:
                out.append(self._frame.decompress(data))
            except zstandard.ZstdError as exc:
                self._refuse("is not readable zstd data", exc)
            if not self._frame.eof:
                break
            data = self._frame.unused_data
            self._frame = self._decompressor.decompressobj()
            self._in_frame = False
        decoded = b"".join(out)
        self._decoded += len(decoded)
        if self._decoded > MAX_DECODED_TRANSCRIPT_BYTES:
            self._refuse(f"decodes to more than {MAX_DECODED_TRANSCRIPT_BYTES} bytes")
        self._measure_line(decoded)
        return decoded

    def _measure_line(self, decoded: bytes) -> None:
        """Refuse a line that outgrows the bound while it is still bytes, across decode steps.

        The text layer ends a line at a line feed or a carriage return. This
        looks at the line that runs into ``decoded`` and the one that runs out
        of it, which are the ones that can grow without end; a line wholly
        inside one step is no longer than the step, and :func:`_bounded_lines`
        measures it as text.
        """
        last = max(decoded.rfind(b"\n"), decoded.rfind(b"\r"))
        if last < 0:
            self._line_bytes += len(decoded)
        else:
            endings = (decoded.find(b"\n"), decoded.find(b"\r"))
            first = min(index for index in endings if index >= 0)
            if self._line_bytes + first > MAX_DECODED_TRANSCRIPT_LINE_BYTES:
                self._refuse(f"holds a line longer than {MAX_DECODED_TRANSCRIPT_LINE_BYTES} bytes")
            self._line_bytes = len(decoded) - last - 1
        if self._line_bytes > MAX_DECODED_TRANSCRIPT_LINE_BYTES:
            self._refuse(f"holds a line longer than {MAX_DECODED_TRANSCRIPT_LINE_BYTES} bytes")

    @override
    def readinto(self, buffer: Buffer, /) -> int:
        view = memoryview(buffer).cast("B")
        while self._offset >= len(self._pending) and not self._exhausted:
            data = self._raw.read(_COMPRESSED_FEED_BYTES)
            if not data:
                self._exhausted = True
                if self._in_frame:
                    self._refuse("ends inside a zstd frame (the file is cut short)")
                if not self._seen_frame:
                    self._refuse("holds no zstd frame (the file is empty)")
                break
            self._pending = self._decode(data)
            self._offset = 0
        count = min(len(view), len(self._pending) - self._offset)
        view[:count] = memoryview(self._pending)[self._offset : self._offset + count]
        self._offset += count
        return count

    @override
    def close(self) -> None:
        self._raw.close()
        super().close()


def _json_values_bound(line: str) -> int:
    """An upper bound on the values one JSONL line parses to, keys included, without parsing it.

    One for the line, plus one for each ``,``, ``:``, ``[`` and ``{`` in it:
    every value but the first follows one of those. Characters inside strings
    count too, and so does each Unicode escape (a backslash and ``u``), which
    can spell any of the four at any depth of quoting. So structure that a later parse finds inside one
    of the line's strings was counted here as well, and so was whatever the
    parser builds from a line before it rejects it.
    """
    structure = line.count(",") + line.count(":") + line.count("[") + line.count("{")
    return 1 + structure + line.count("\\u")


def _bounded_lines(lines: Iterable[str], path: Path) -> Iterator[str]:
    """``lines`` one by one, refusing the transcript past a bound on its lines or values.

    Counted where the parser takes its lines and before each is parsed: the
    lines are exactly the ones it would parse, however they are terminated,
    and the line that would pass a bound is refused without being parsed.
    """
    values = 0
    for count, line in enumerate(lines, start=1):
        if count > MAX_DECODED_TRANSCRIPT_LINES:
            msg = (
                f"compressed transcript {path} decodes to more than "
                f"{MAX_DECODED_TRANSCRIPT_LINES} lines"
            )
            raise ConversionError(msg)
        if len(line) > MAX_DECODED_TRANSCRIPT_LINE_BYTES:
            msg = (
                f"compressed transcript {path} holds a line longer than "
                f"{MAX_DECODED_TRANSCRIPT_LINE_BYTES} bytes"
            )
            raise ConversionError(msg)
        values += _json_values_bound(line)
        if values > MAX_DECODED_TRANSCRIPT_VALUES:
            msg = (
                f"compressed transcript {path} holds more than "
                f"{MAX_DECODED_TRANSCRIPT_VALUES} JSON values"
            )
            raise ConversionError(msg)
        yield line


@contextmanager
def open_transcript_text(path: Path, digest: _Digest | None = None) -> Generator[Iterable[str]]:
    """Open a transcript for reading as lines of UTF-8 text, plain or zstd-compressed.

    The one place a transcript's bytes become lines. With ``digest``, every
    byte of the file AS STORED is folded into it: for a compressed transcript
    that is the compressed bytes, including any the decoder did not ask for,
    so the digest always equals a plain hash of the file.

    A plain transcript is the text handle itself, read as it always was. Only
    the compressed form is bounded, in decoded bytes, line length, lines and
    parsed values: a plain file costs what it occupies on disk, and a
    compressed one does not.

    Two lines the bounds admit are refused as well, because the parser gives
    up on them with an exception of its own and a few bytes of zstd decode to
    either: a line of a few hundred thousand ``[`` (``RecursionError``), and a
    number of more digits than Python converts (``ValueError``).

    Raises
    ------
        OSError: the file cannot be opened or read.
        ConversionError: a compressed transcript is not zstd, is empty or cut
            short, passes one of the four bounds
            (:data:`MAX_DECODED_TRANSCRIPT_BYTES`,
            :data:`MAX_DECODED_TRANSCRIPT_LINE_BYTES`,
            :data:`MAX_DECODED_TRANSCRIPT_LINES`,
            :data:`MAX_DECODED_TRANSCRIPT_VALUES`), or holds a line the parser
            gives up on.
    """
    compressed = is_compressed_transcript(path)
    with path.open("rb", buffering=0) as raw:
        stored: io.RawIOBase = raw if digest is None else _DigestingReader(raw, digest)
        source = _ZstdTranscriptReader(stored, path) if compressed else stored
        with io.TextIOWrapper(
            io.BufferedReader(source, _HASH_CHUNK_BYTES), encoding="utf-8"
        ) as handle:
            if not compressed:
                yield handle
                return
            try:
                yield _bounded_lines(handle, path)
            except RecursionError as exc:
                msg = f"compressed transcript {path} nests a line deeper than the parser reads"
                raise ConversionError(msg) from exc
            except UnicodeDecodeError:
                # Not the parser's: the seam turns text that is not UTF-8 into its own error.
                raise
            except ValueError as exc:
                msg = f"compressed transcript {path} holds a number longer than the parser converts"
                raise ConversionError(msg) from exc


def discover_session_files(session_jsonl: Path) -> list[Path]:
    """The main session JSONL plus every ``*.jsonl`` under its sibling dir.

    Deterministic order: main file first, then sorted side-files.
    """
    files = [session_jsonl]
    side_dir = session_side_dir(session_jsonl)
    if side_dir.is_dir():
        files.extend(sorted(side_dir.rglob("*.jsonl")))
    return files


def discover_sidecar_files(session_jsonl: Path) -> list[Path]:
    """Every subagent ``agent-*.meta.json`` under the session's sibling dir, sorted.

    Workflow-nested sidecars (``subagents/workflows/wf_*/agent-*.meta.json``)
    included, as the transcripts they describe are.
    """
    side_dir = session_side_dir(session_jsonl)
    if not side_dir.is_dir():
        return []
    return sorted(side_dir.rglob("agent-*.meta.json"))


#: The suffix of the file Claude Code (2.1.339 on) records model calls in,
#: under a session's side directory:
#: ``subagents/model-calls/calls.jsonl.record``.
MODEL_CALLS_SUFFIX = ".jsonl.record"


def discover_model_call_files(session_jsonl: Path) -> list[Path]:
    """Every ``*.jsonl.record`` under the session's sibling dir, sorted.

    Listed by name and never opened. Claude Code writes one such file,
    ``subagents/model-calls/calls.jsonl.record``, and in a recording it holds
    the summary request of a compaction: what was sent, the prompt, and the
    stop reason and token usage that came back. Whether other kinds of model
    call write it is not established. The suffix keeps the file out of
    :func:`discover_session_files`, so its records make no step, no
    ``session_events`` row and no ``edges.jsonl`` line. No step carries the
    tokens of those calls, so the token sums and ``total_cost_usd`` leave
    them out, while Claude Code's ``cost-state`` record counts them, so
    ``reported_cost_usd`` includes their cost
    (:attr:`~atif_converter.domain.fidelity.FidelityGap.MODEL_CALL_RECORDS_UNREAD`).
    The loss report names the unread file as ``model_call_records_unread``;
    the source archive keeps it.

    The match is the suffix at any depth, the one the corpus scanner watches
    (``WATCHED_SIDE_FILE_GLOBS``): a record file in another directory is as
    unread as this one, so it is named too and never passed over.
    """
    side_dir = session_side_dir(session_jsonl)
    if not side_dir.is_dir():
        return []
    return sorted(side_dir.rglob(f"*{MODEL_CALLS_SUFFIX}"))


class FileFingerprint(NamedTuple):
    """Change evidence for one source file: mtime, size, and content digest.

    Each field covers a case the others miss.

    Size catches the append that mtime misses: two appends inside one
    filesystem timestamp tick share an ``st_mtime_ns``, and a session resuming
    mid-conversion is exactly that fast, but an append always changes size.

    mtime catches most in-place edits that leave the length alone.

    The digest catches what neither does: a same-length rewrite landing inside
    one mtime tick. That is not hypothetical here: on the xfs volume this runs
    on, 45 consecutive same-size rewrites were absorbed into a single
    ``st_mtime_ns``, so ``{"uuid": "aaa"}`` becoming ``{"uuid": "bbb"}`` is
    invisible to the stat pair. Different bytes behind an identical stat is
    precisely the state this snapshot exists to refuse, so the bytes are read.
    """

    mtime_ns: int
    size: int
    content_hash: bytes


class _Digest(Protocol):
    """The two methods of a ``hashlib`` object this module uses."""

    def update(self, data: Buffer, /) -> None: ...

    def digest(self) -> bytes: ...


def _new_digest() -> _Digest:
    """A fresh content digest.

    sha256 rather than blake2b: the digest is never persisted or compared
    across hosts, so only its speed matters, and sha256 has hardware
    instructions on current x86 (SHA-NI) and arm64 (SHA2) while blake2b does
    not. On those instructions sha256 runs well ahead of blake2b on one core.
    """
    return hashlib.sha256()


#: Digest chunk size; the transcripts are streamed rather than read whole.
_HASH_CHUNK_BYTES = 1024 * 1024


class _DigestingReader(io.RawIOBase):
    """A raw byte stream that folds every byte it hands out into a digest.

    Sits between the file and the text decoder so the one read that feeds the
    JSON parser also produces the content fingerprint. The digest is complete
    once the reader has been drained, which iterating the wrapping text handle
    to its end guarantees.
    """

    def __init__(self, raw: io.RawIOBase, digest: _Digest) -> None:
        super().__init__()
        self._raw = raw
        self._digest = digest

    @override
    def readable(self) -> bool:
        return True

    @override
    def readinto(self, buffer: Buffer, /) -> int | None:
        count = self._raw.readinto(buffer)
        if count is None:
            return None
        if count:
            self._digest.update(memoryview(buffer)[:count])
        return int(count)

    @override
    def close(self) -> None:
        self._raw.close()
        super().close()


def _content_hash(path: Path, tee: Callable[[bytes], object] | None = None) -> bytes:
    """Digest of ``path``'s bytes; each chunk also goes to ``tee`` when one is given."""
    digest = _new_digest()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_HASH_CHUNK_BYTES), b""):
            digest.update(chunk)
            if tee is not None:
                tee(chunk)
    return digest.digest()


def _fingerprint(path: Path, tee: Callable[[bytes], object] | None = None) -> FileFingerprint:
    stat = path.stat()
    return FileFingerprint(
        mtime_ns=stat.st_mtime_ns,
        size=stat.st_size,
        content_hash=_content_hash(path, tee),
    )


def parse_jsonl_records(lines: Iterable[str], path: Path) -> list[Any]:
    """Parse JSONL lines the way harbor's reading loop does.

    Blank lines are skipped; a line that is not JSON is logged at debug and
    skipped rather than failing the session. A line that IS JSON but not an
    object is kept as-is, as harbor keeps it (the converter fails on it later,
    in the same place harbor fails); the audit readers filter to objects.

    Iterating a text handle splits on newlines only, where ``str.splitlines``
    would also split on U+2028 / U+2029 / form feed, which are legal unescaped
    inside a JSON string. Callers pass the handle, never ``read().splitlines()``.
    """
    records: list[Any] = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            records.append(json.loads(stripped))
        except json.JSONDecodeError as exc:
            logger.debug("Skipping malformed JSONL line in {}: {}", path, exc)
    return records


def _read_and_fingerprint(path: Path) -> tuple[FileFingerprint, list[Any]]:
    """One pass over ``path``: stat, then hash and parse the same bytes.

    The stat is taken BEFORE the read so an append that lands between the two
    still shows as movement when the post-conversion re-check compares stats;
    the digest covers the bytes the parser actually saw.
    """
    stat = path.stat()
    digest = _new_digest()
    with open_transcript_text(path, digest) as handle:
        records = parse_jsonl_records(handle, path)
    fingerprint = FileFingerprint(
        mtime_ns=stat.st_mtime_ns,
        size=stat.st_size,
        content_hash=digest.digest(),
    )
    return fingerprint, records


def _read_sidecar(path: Path) -> tuple[FileFingerprint, Any]:
    """One pass over a small JSON sidecar: stat, then hash and parse the same bytes.

    A sidecar that is not valid UTF-8 JSON parses to ``None`` (logged at debug)
    rather than failing the session: it only ever adds linkage, and the
    subagent's transcript converts without it.
    """
    stat = path.stat()
    data = path.read_bytes()
    digest = _new_digest()
    digest.update(data)
    try:
        value: Any = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.debug("Skipping unreadable sidecar {}: {}", path, exc)
        value = None
    fingerprint = FileFingerprint(
        mtime_ns=stat.st_mtime_ns,
        size=stat.st_size,
        content_hash=digest.digest(),
    )
    return fingerprint, value


@dataclass(frozen=True, slots=True)
class SessionSnapshot:
    """The fixed file list of one session plus each file's change evidence.

    Holds no records. A :class:`LoadedSession` pairs one with the records
    parsed from those same bytes; :func:`read_snapshot_records` re-parses
    exactly the snapshot's file list for a caller that holds only the snapshot.
    """

    session_jsonl: Path

    #: Fingerprint per discovered file, sampled by the read that parsed it (or
    #: by :func:`take_session_snapshot`, which reads for the digest alone).
    fingerprints: dict[Path, FileFingerprint]

    #: Fingerprint per discovered ``agent-*.meta.json`` sidecar. Kept apart
    #: from :attr:`fingerprints` because :attr:`files` is the RECORD-bearing
    #: file list every JSONL reader walks, and a sidecar holds no records.
    sidecar_fingerprints: dict[Path, FileFingerprint] = field(default_factory=dict)

    #: The session's model-call record files (:func:`discover_model_call_files`),
    #: by name only: nothing reads them, so they carry no fingerprint.
    model_call_files: tuple[Path, ...] = ()

    @property
    def files(self) -> tuple[Path, ...]:
        """Every discovered file, main first then sorted side-files."""
        return tuple(self.fingerprints)


@dataclass(frozen=True, slots=True)
class LoadedSession:
    """One session's snapshot plus every record parsed from those same bytes.

    ``records_by_file`` keeps each file's records in file order under the
    file's path, main first then sorted side-files, so the converter can
    address the main transcript and the staged side-files by name while the
    audit walks every record of every file. Values are whatever JSON the lines
    held, objects or not, as harbor keeps them; :meth:`record_pairs` is the
    objects-only view the census, edges and enrichment consume.
    """

    snapshot: SessionSnapshot
    records_by_file: dict[Path, list[Any]]

    #: Each ``agent-*.meta.json`` sidecar's parsed JSON (``None`` when it did
    #: not parse), keyed by path, sorted. Read in the same pass as the records.
    sidecars: dict[Path, Any] = field(default_factory=dict)

    @property
    def main_records(self) -> list[Any]:
        """The main transcript's records, in file order."""
        return self.records_by_file[self.snapshot.session_jsonl]

    def record_pairs(self) -> list[tuple[dict[str, Any], str]]:
        """Every OBJECT record with its source file, in file order.

        ``source_file`` is relative to the session JSONL's parent directory,
        the contract's edge field. Non-object JSON values are dropped here, as
        the audit never counted them.
        """
        base = self.snapshot.session_jsonl.parent
        pairs: list[tuple[dict[str, Any], str]] = []
        for path, records in self.records_by_file.items():
            source_file = _source_file(path, base)
            pairs.extend((record, source_file) for record in records if isinstance(record, dict))
        return pairs


def _source_file(path: Path, base: Path) -> str:
    """The contract's ``source_file`` for a record: the transcript's PLAIN name under ``base``.

    A compressed rollout reports the name it had before Codex compressed it,
    so a session's edges do not change when its rollout goes cold.
    """
    return plain_transcript_path(path).relative_to(base).as_posix()


def load_session(session_jsonl: Path) -> LoadedSession:
    """Read every discovered file once: fingerprint and parse in a single pass.

    Raises
    ------
        OSError: a discovered file cannot be opened or read.
        UnicodeDecodeError: a file is not UTF-8.
        ConversionError: a compressed transcript is damaged or decodes past the bound.
    """
    fingerprints: dict[Path, FileFingerprint] = {}
    records_by_file: dict[Path, list[Any]] = {}
    for path in discover_session_files(session_jsonl):
        fingerprints[path], records_by_file[path] = _read_and_fingerprint(path)
    sidecar_fingerprints: dict[Path, FileFingerprint] = {}
    sidecars: dict[Path, Any] = {}
    for path in discover_sidecar_files(session_jsonl):
        sidecar_fingerprints[path], sidecars[path] = _read_sidecar(path)
    return LoadedSession(
        snapshot=SessionSnapshot(
            session_jsonl=session_jsonl,
            fingerprints=fingerprints,
            sidecar_fingerprints=sidecar_fingerprints,
            model_call_files=tuple(discover_model_call_files(session_jsonl)),
        ),
        records_by_file=records_by_file,
        sidecars=sidecars,
    )


def take_session_snapshot(session_jsonl: Path) -> SessionSnapshot:
    """Fingerprint every discovered file; holds digests, never parsed records.

    The use cases go through :func:`load_session`, which fingerprints as a
    by-product of the read. This is for a caller that wants the change
    evidence alone.
    """
    return SessionSnapshot(
        session_jsonl=session_jsonl,
        fingerprints={path: _fingerprint(path) for path in discover_session_files(session_jsonl)},
        sidecar_fingerprints={
            path: _fingerprint(path) for path in discover_sidecar_files(session_jsonl)
        },
        model_call_files=tuple(discover_model_call_files(session_jsonl)),
    )


def read_snapshot_records(snapshot: SessionSnapshot) -> list[tuple[dict[str, Any], str]]:
    """Parse every object record of exactly the snapshot's file list.

    Returns ``(record, source_file)`` pairs in file order, ``source_file``
    relative to the session JSONL's parent directory (the contract's edge
    field). Malformed lines are skipped (same policy as harbor itself). Files
    added since the snapshot are NOT read: the snapshot's list is the whole
    input, and :func:`mutated_files` reports the newcomer afterwards.
    """
    base = snapshot.session_jsonl.parent
    pairs: list[tuple[dict[str, Any], str]] = []
    for path in snapshot.files:
        source_file = _source_file(path, base)
        with open_transcript_text(path) as handle:
            records = parse_jsonl_records(handle, path)
        pairs.extend((record, source_file) for record in records if isinstance(record, dict))
    return pairs


def mutated_files(
    snapshot: SessionSnapshot,
    *,
    archive: SourceArchiveWriter | None = None,
) -> tuple[Path, ...]:
    """Files that changed, vanished, or appeared since the snapshot was taken.

    Re-stats AND re-hashes every file: the digest is the half of the evidence
    that catches a same-length rewrite inside one mtime tick. A newly APPEARED
    side-file counts: it carries records the snapshot never saw, so artifacts
    derived from the snapshot are already incomplete.

    With ``archive``, every byte this re-hash reads is also streamed into the
    session's source archive, so archiving costs no extra open. The archive is
    only meaningful when the result is empty: an unchanged digest is what proves
    the archived bytes are the bytes that were parsed. A caller that gets a
    non-empty result must discard it.
    """
    moved: list[Path] = []
    for path, fingerprint in (
        *snapshot.fingerprints.items(),
        *snapshot.sidecar_fingerprints.items(),
    ):
        try:
            if archive is None:
                current = _fingerprint(path)
            else:
                with archive.member(path) as sink:
                    current = _fingerprint(path, sink)
                archive.record(path, size=current.size, sha256=current.content_hash)
            if current != fingerprint:
                moved.append(path)
        except OSError:
            moved.append(path)
    moved.extend(
        path
        for path in discover_session_files(snapshot.session_jsonl)
        if path not in snapshot.fingerprints
    )
    moved.extend(
        path
        for path in discover_sidecar_files(snapshot.session_jsonl)
        if path not in snapshot.sidecar_fingerprints
    )
    return tuple(moved)

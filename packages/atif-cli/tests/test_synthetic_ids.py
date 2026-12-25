# SPDX-License-Identifier: Apache-2.0

"""No file in the repository names a session by an id an agent could have minted.

Claude Code names a session with a version 4 UUID and Codex with a version 7
UUID, and both are random bits, so an id copied out of a session directory
reads exactly like one typed for a test. The fixtures, tests, docs and
comments here therefore name sessions only by ids no agent could have written,
and this module holds every file git would commit to that, by its content and
by its path. A UUID-shaped token passes when one of these holds:

* it is PATTERNED: each of its three middle groups is one hex digit four times
  (``0000``, ``aaaa``) or one hex digit and three zeros (``7000``, ``8000``),
  as in ``00000000-0000-7000-8000-000000000001``. Random bits land on that
  shape about once in ten billion ids;
* it is LISTED in :data:`WRITTEN_BY_HAND`: the few ids typed for the docs'
  worked example that look random;
* it is LISTED in :data:`NAME_BASED`: the record ids of the worked example,
  which are version 5 UUIDs, computed from a name. Neither agent mints one,
  and the version alone passes nothing: each is listed, in a file of its own
  under ``fixtures/synthetic_ids/``.

Any other id fails with its file and line, or with its file alone when the id
is in the path. An id is found wherever its 36 characters sit, whatever is
written against either end of it (``sessions%2F<id>``, ``<id>e2e``), the
opening of another id included: every position is tried, so two ids that
share characters are both read. A compressed file is read decompressed,
because a zstd fuzz seed holds a whole rollout. The rule is the id's shape
and the two lists, so the check needs nobody's sessions to run.

The same pass holds the tree to four more shapes that say where a fixture came
from, each one checkable with no private data at hand (:func:`environment_findings`):

* a HOME DIRECTORY is a placeholder's: ``/home/<name>``, ``/Users/<name>`` and
  the ``-home-<name>-`` form Claude Code gives a project directory name a user
  from :data:`PLACEHOLDER_USERS`, or an account an image or a tool makes for
  itself (:data:`SERVICE_USERS`). Only a path that starts there is read as
  one: a ``home`` directory inside a relative path or after a URL's host, and
  an option such as ``--home-dir``, name nobody;
* an AWS ACCOUNT in an ARN is one of the documented example ids;
* no HOST is named the way EC2 names an instance by its private address;
* no word is a PRIVATE NAME, where a maintainer has a list of them. The
  names of one's own internal systems are not a thing to publish, as words or
  as digests, so no list is in this repository: ``ATIF_PRIVATE_NAMES_FILE``
  names a file outside it, one name a line, and the check holds the tree to
  those names. Unset, the rule has no names and the other three still run.

A compressed file the check cannot read to its end would pass it unread, so
none is allowed to: a zstd or gzip file either decodes to its end, or it is
listed in :data:`CUT_SHORT` as the opening bytes of a file that does (a seed
cut inside a frame, which then holds nothing its source does not), in
:data:`DAMAGED` as such a file with a few bytes overwritten (a frame a
changed byte breaks), or in :data:`PAST_THE_BOUND` as one that expands past
what the check reads. A file in a compressed format the check does not decode
fails.
"""

from __future__ import annotations

import os
import random
import re
import subprocess
import sys
import uuid
import zlib
from dataclasses import dataclass
from pathlib import Path

import pytest
import zstandard

#: Repository root: `packages/atif-cli/tests/` -> three parents up.
ROOT = Path(__file__).resolve().parents[3]

#: The ids typed by hand that look random: the five sessions of the README's
#: worked example and the three the quick start prints. Each is checked to be
#: in the tree still, so the list can't outlive its ids. A new fixture takes a
#: patterned id instead of a line here.
WRITTEN_BY_HAND = frozenset(
    {
        "3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001",
        "7a1e4c90-3b52-4d1f-9e6a-0c8f2b61d0a1",
        "8b2e4d17-6a3f-4c59-9e08-1f7c3a64b002",
        "b2d7f035-6c1a-4e88-a94d-51e3c7a08b02",
        "c41d9e03-2b7a-4f86-a5d2-7e9b0c18b003",
        "c94a02e7-1f3d-4b6c-8a25-7d0e9f31c403",
        "d05b8e61-92c4-4a7f-b1d3-3e6a4c82f504",
        "e16f3a27-4d8b-4c59-a3e0-9b7c5d21f605",
    }
)

#: The record ids of the README's worked example, one a line: version 5 UUIDs.
#: Each is checked to be in the tree still, outside the list, and to need its line.
NAME_BASED_LIST = "packages/atif-cli/tests/fixtures/synthetic_ids/name_based.txt"
NAME_BASED = frozenset((ROOT / NAME_BASED_LIST).read_text(encoding="ascii").split())

#: A UUID in its hyphenated form, wherever it sits: in JSON, in a rollout's
#: file name after the timestamp's own hyphen, in prose, and with hex digits
#: or an escape written against either end of it. The eight digits before the
#: first hyphen open the id whatever precedes them.
_UUID = re.compile(rb"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}")

#: The same shape, matched at every position and consuming nothing, so an id
#: that starts inside another match is still found: ``<28 characters of a
#: patterned id><a minted id>`` reads as one patterned id to a scan that
#: resumes after each match.
_UUID_AT_ANY_POSITION = re.compile(rb"(?=(" + _UUID.pattern + rb"))")

#: One middle group of a patterned id: a digit four times, or a digit and three zeros.
_PATTERNED_GROUP = re.compile(r"([0-9a-f])(?:\1{3}|000)")

#: Where the version and the variant sit in the hyphenated form.
_VERSION_AT = 14
_VARIANT_AT = 19

_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_GZIP_MAGIC = b"\x1f\x8b"

#: How other compressed formats open (bzip2, xz, zip, 7z). The check decodes
#: none of them, so a file that opens this way fails.
_UNREAD_MAGICS = (b"BZh", b"\xfd7zXZ\x00", b"PK\x03\x04", b"7z\xbc\xaf\x27\x1c")

#: The most decompressed bytes read from one file. Far more than any fixture
#: holds, and a bound on what a hostile fuzz seed can cost this test.
_MAX_DECODED_BYTES = 64 * 1024 * 1024
#: Compressed bytes handed to a frame at a time, which bounds what one step can expand to.
_FEED_BYTES = 256

#: How far a compressed file was read: every frame to its end; up to a frame
#: that ends before its end or is damaged; or up to the read bound.
WHOLE = "whole"
CUT = "cut"
BOUND = "bound"

#: Compressed files cut short on purpose, each beside the file it is the
#: opening bytes of. The source decodes to its end and is read, so the cut
#: copy holds nothing the source does not, and the check holds each pair to
#: that: a longer file, the same opening bytes.
CUT_SHORT: dict[str, str] = {
    "fuzz/regressions/codex_compressed/frame-cut-short": (
        "fuzz/corpus/codex_compressed/meta-context-messages"
    ),
}

#: Compressed files with a frame damaged on purpose, each beside the file it
#: was made from by overwriting bytes in place: the input a fuzzer finds when
#: one changed byte breaks a frame. The source decodes to its end and is read,
#: and the check holds each pair to that: the same length, and at most
#: :data:`MAX_DAMAGED_BYTES` bytes that differ, too few to hold anything.
DAMAGED: dict[str, str] = {}

#: The most bytes a file listed in :data:`DAMAGED` may differ from its source in.
MAX_DAMAGED_BYTES = 8

#: Compressed files that expand past :data:`_MAX_DECODED_BYTES` on purpose.
#: The check reads each up to the bound.
PAST_THE_BOUND: frozenset[str] = frozenset(
    {"fuzz/regressions/codex_compressed/expands-far-past-its-size"}
)


#: The users a fixture's home directory may belong to: plainly nobody's.
PLACEHOLDER_USERS = frozenset(
    {"alice", "bob", "dev", "example", "me", "name", "runner", "someone", "u", "user", "you"}
)

#: The accounts an operating system image or a tool makes for itself, and the
#: folder macOS shares between its users: a home directory of one is nobody's own.
SERVICE_USERS = frozenset({"ec2-user", "linuxbrew", "shared", "ubuntu", "vscode"})

#: A home directory as a path that starts where it is written: after anything
#: but a character of a longer path or word, after an escaped line break or
#: tab inside a JSON string, or after ``file://``. Up to three directories may
#: stand above it (``/var/home``, ``/mnt/c/Users``). So ``pages/home/index.md``
#: and the ``/home/`` after a URL's host are no home directory.
_HOME_PATH = re.compile(
    rb"(?:(?<![A-Za-z0-9._~/-])|(?<=\\[nrt])|(?<=file://))"
    rb"(?:/[A-Za-z0-9._-]+){0,3}?(?:/home/|/Users/)([A-Za-z0-9_][A-Za-z0-9._-]*)"
)
#: The same on Windows, after a drive letter.
_WINDOWS_HOME_PATH = re.compile(rb"[A-Za-z]:\\{1,2}Users\\{1,2}([A-Za-z0-9_][A-Za-z0-9._-]*)")
#: The name Claude Code gives the project directory of a working directory
#: under a home (``-home-<name>-...``). The hyphen that opens it follows no
#: letter, digit or hyphen, so ``--home-dir`` is an option and not a name.
_HOME_IN_PROJECT_NAME = re.compile(rb"(?<![A-Za-z0-9-])-(?:home|Users)-([A-Za-z0-9_]+)")
#: The service users a project directory name spells with its own separator.
_HYPHENATED_SERVICE_USERS = tuple(
    user.encode("ascii") for user in sorted(SERVICE_USERS) if "-" in user
)

#: The account ids AWS documents as examples.
EXAMPLE_ACCOUNT_IDS = frozenset({"000000000000", "111122223333", "123456789012", "444455556666"})
_ARN_ACCOUNT = re.compile(rb"arn:aws[a-z-]*:[A-Za-z0-9-]*:[A-Za-z0-9-]*:([0-9]{12}):")

#: A host named by its private address, the way EC2 names an instance.
_INSTANCE_HOST = re.compile(
    rb"\bip-[0-9]{1,3}-[0-9]{1,3}-[0-9]{1,3}-[0-9]{1,3}\b|\b[A-Za-z0-9.-]+\.(?:ec2|compute)\.internal\b"
)

#: The variable that names a maintainer's list of names the tree must not
#: hold: a file outside the repository, one name a line, ``#`` for a comment.
#: The names of internal systems, plugins, model routes and domains go there.
PRIVATE_NAMES_VARIABLE = "ATIF_PRIVATE_NAMES_FILE"

#: A word: letters and digits joined by single hyphens, underscores or dots.
_WORD = re.compile(rb"[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)*")
#: The server part of a qualified MCP tool name, with the marks around it.
_MCP_SERVER = re.compile(rb"mcp__[A-Za-z0-9-]+__")
#: The most parts of one word tried as a run: a longer word is tried whole and by its runs up to this.
_MAX_NAME_PARTS = 4


@dataclass(frozen=True)
class Finding:
    """One id that could be an agent's, and where it is."""

    path: str
    #: 1-based, in the file as stored or in what it decompresses to; 0 for an
    #: id in the path itself.
    line: int
    token: str
    decompressed: bool

    def describe(self) -> str:
        """The id and where it is, for a failure message."""
        if self.line == IN_PATH:
            return f"{self.path} (in the path): {self.token}"
        where = f"{self.path}:{self.line}"
        return f"{where} ({'decompressed' if self.decompressed else 'as stored'}): {self.token}"


#: The ``line`` of a finding whose id is in the file's path.
IN_PATH = 0


def is_patterned(token: str) -> bool:
    """Each middle group is one digit repeated, or one digit and three zeros."""
    return all(_PATTERNED_GROUP.fullmatch(group) for group in token.split("-")[1:4])


def is_name_based(token: str) -> bool:
    """A version 5 UUID of the standard variant: computed from a name, minted by no agent."""
    return token[_VERSION_AT] == "5" and token[_VARIANT_AT] in "89ab"


def is_synthetic(token: str) -> bool:
    """Whether ``token`` is patterned or listed, so no session id an agent minted."""
    lowered = token.lower()
    return is_patterned(lowered) or lowered in WRITTEN_BY_HAND or lowered in NAME_BASED


@dataclass(frozen=True)
class Decoded:
    """What a compressed file gave up, and how far it was read."""

    data: bytes
    #: :data:`WHOLE`, :data:`CUT` or :data:`BOUND`.
    state: str


def _decoded_frames(data: bytes, magic: bytes) -> Decoded:
    """Each frame (or gzip member) decoded on its own, fed a little at a time.

    Bytes after the last frame that open no frame are left to the scan of the
    file as stored.
    """
    read = bytearray()
    rest = data
    while rest.startswith(magic):
        frame = (
            zstandard.ZstdDecompressor().decompressobj()
            if magic == _ZSTD_MAGIC
            else zlib.decompressobj(wbits=31)
        )
        fed = 0
        try:
            while not frame.eof and fed < len(rest):
                if len(read) >= _MAX_DECODED_BYTES:
                    return Decoded(bytes(read), BOUND)
                read += frame.decompress(rest[fed : fed + _FEED_BYTES])
                fed += _FEED_BYTES
        except (zstandard.ZstdError, zlib.error):
            return Decoded(bytes(read), CUT)
        if not frame.eof:
            return Decoded(bytes(read), CUT)
        rest = frame.unused_data + rest[fed:]
    return Decoded(bytes(read), WHOLE)


def decoded(data: bytes) -> Decoded | None:
    """What a zstd or gzip file decodes to and how far, or None for any other file."""
    for magic in (_ZSTD_MAGIC, _GZIP_MAGIC):
        if data.startswith(magic):
            return _decoded_frames(data, magic)
    return None


def _ids(data: bytes) -> list[tuple[int, str]]:
    """Every UUID-shaped token in ``data`` with its 1-based line."""
    return [
        (data.count(b"\n", 0, match.start()) + 1, match.group(1).decode("ascii").lower())
        for match in _UUID_AT_ANY_POSITION.finditer(data)
    ]


def private_names(path: str | None = None) -> frozenset[str]:
    """The names in the file ``ATIF_PRIVATE_NAMES_FILE`` names, in lower case; none when it is unset.

    A file that is named and cannot be read is an error: a list that is meant
    to hold the tree and silently holds nothing would read as a pass.
    """
    named = os.environ.get(PRIVATE_NAMES_VARIABLE) if path is None else path
    if not named:
        return frozenset()
    lines = Path(named).read_text(encoding="utf-8").splitlines()
    return frozenset(
        line.strip().lower() for line in lines if line.strip() and not line.lstrip().startswith("#")
    )


def _name_candidates(word: str) -> set[str]:
    """The spellings of ``word`` held against the names.

    The word itself in lower case, and with its underscores as hyphens; for a
    dotted word, each of its endings of two or more labels (so a host under a
    listed domain is found); and every run of up to four hyphen-joined parts
    of a label (so ``x-a-b-y`` is tried as ``a-b``). Parts joined by
    underscores are not tried apart: an identifier such as
    ``supports_a_b_output`` is one name, not a mention of ``a-b``.
    """
    lowered = word.lower()
    candidates = {lowered, lowered.replace("_", "-")}
    labels = lowered.split(".")
    candidates.update(".".join(labels[at:]) for at in range(len(labels) - 1))
    for label in labels:
        parts = label.split("-")
        for size in range(1, min(len(parts), _MAX_NAME_PARTS) + 1):
            candidates.update(
                "-".join(parts[at : at + size]) for at in range(len(parts) - size + 1)
            )
    return candidates


def _is_private(word: str, names: frozenset[str]) -> bool:
    spellings = {word.lower()} if word.startswith("mcp__") else _name_candidates(word)
    return not names.isdisjoint(spellings)


@dataclass(frozen=True)
class EnvironmentFinding:
    """A home directory, account, host or name that says where a fixture came from."""

    path: str
    #: 1-based, in the file as stored or in what it decompresses to; 0 for the path itself.
    line: int
    rule: str
    text: str

    def describe(self) -> str:
        """What was found and where, for a failure message."""
        where = f"{self.path} (in the path)" if self.line == IN_PATH else f"{self.path}:{self.line}"
        return f"{where}: {self.rule}: {self.text}"


def _is_nobodys(data: bytes, start: int, end: int) -> bool:
    """Whether the user named at ``data[start:end]`` is a placeholder or a service account.

    A project directory name joins its parts with hyphens, so the match ends
    at the first one: a hyphenated account (``ec2-user``) is read from
    ``start`` on, up to the end of its last word.
    """
    if data[start:end].decode("ascii").lower() in PLACEHOLDER_USERS | SERVICE_USERS:
        return True
    for user in _HYPHENATED_SERVICE_USERS:
        after = start + len(user)
        if data[start:after].lower() == user and not re.match(rb"[A-Za-z0-9_]", data[after:]):
            return True
    return False


def _environment_findings_in_text(
    path: str,
    data: bytes,
    names: frozenset[str],
    seen: dict[str, bool],
    *,
    in_path: bool = False,
) -> list[EnvironmentFinding]:
    def line_of(start: int) -> int:
        return IN_PATH if in_path else data.count(b"\n", 0, start) + 1

    found: list[EnvironmentFinding] = []
    for pattern in (_HOME_PATH, _WINDOWS_HOME_PATH, _HOME_IN_PROJECT_NAME):
        for match in pattern.finditer(data):
            if not _is_nobodys(data, match.start(1), match.end(1)):
                text = match.group().decode("ascii")
                found.append(
                    EnvironmentFinding(path, line_of(match.start()), "home directory", text)
                )
    for match in _ARN_ACCOUNT.finditer(data):
        account = match.group(1).decode("ascii")
        if account not in EXAMPLE_ACCOUNT_IDS:
            found.append(EnvironmentFinding(path, line_of(match.start()), "account id", account))
    found += [
        EnvironmentFinding(path, line_of(match.start()), "instance host", match.group().decode())
        for match in _INSTANCE_HOST.finditer(data)
    ]
    words = set(_WORD.findall(data)) | set(_MCP_SERVER.findall(data)) if names else set[bytes]()
    private: set[bytes] = set()
    for raw in words:
        word = raw.decode("ascii")
        known = seen.get(word)
        if known is None:
            known = seen[word] = _is_private(word, names)
        if known:
            private.add(raw)
    if private:
        found += [
            EnvironmentFinding(path, line_of(match.start()), "private name", match.group().decode())
            for pattern in (_WORD, _MCP_SERVER)
            for match in pattern.finditer(data)
            if match.group() in private
        ]
    return found


def environment_findings_in(
    path: str,
    data: bytes,
    names: frozenset[str] = frozenset(),
    seen: dict[str, bool] | None = None,
) -> list[EnvironmentFinding]:
    """The home directories, accounts, hosts and listed names in one file's path and content."""
    seen = {} if seen is None else seen
    found = _environment_findings_in_text(
        path, path.encode("utf-8", "surrogateescape"), names, seen, in_path=True
    )
    found += _environment_findings_in_text(path, data, names, seen)
    read = decoded(data)
    if read is not None:
        found += _environment_findings_in_text(path, read.data, names, seen)
    return found


def environment_findings(
    root: Path, names: frozenset[str] = frozenset()
) -> list[EnvironmentFinding]:
    """Every home directory, account and host under ``root``, and every word in ``names``."""
    seen: dict[str, bool] = {}
    found: list[EnvironmentFinding] = []
    for name in committable_files(root):
        found += environment_findings_in(name, (root / name).read_bytes(), names, seen)
    return found


def findings_in(path: str, data: bytes) -> list[Finding]:
    """The ids in one file's path and content, stored and decompressed, that are not synthetic."""
    found = [
        Finding(path, IN_PATH, token, decompressed=False)
        for _line, token in _ids(path.encode("utf-8", "surrogateescape"))
        if not is_synthetic(token)
    ]
    found += [
        Finding(path, line, token, decompressed=False)
        for line, token in _ids(data)
        if not is_synthetic(token)
    ]
    read = decoded(data)
    if read is not None:
        found += [
            Finding(path, line, token, decompressed=True)
            for line, token in _ids(read.data)
            if not is_synthetic(token)
        ]
    return found


def committable_files(root: Path) -> list[str]:
    """What git would commit under ``root``: tracked files, and new ones it does not ignore."""
    listed = subprocess.run(
        # git from PATH with fixed flags
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],  # noqa: S607
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    )
    return sorted(name for name in listed.stdout.split("\0") if name and (root / name).is_file())


def findings(root: Path) -> list[Finding]:
    """Every id under ``root`` that an agent could have minted."""
    found: list[Finding] = []
    for name in committable_files(root):
        found += findings_in(name, (root / name).read_bytes())
    return found


def _is_the_opening_of(cut: bytes, whole: bytes) -> bool:
    return len(cut) < len(whole) and whole.startswith(cut)


def _is_made_from(damaged: bytes, whole: bytes) -> bool:
    differing = sum(a != b for a, b in zip(damaged, whole, strict=False))
    return len(damaged) == len(whole) and differing <= MAX_DAMAGED_BYTES


def _not_held(
    root: Path, name: str, opening_of: str | None, made_from: str | None, states: dict[str, str]
) -> str | None:
    """Why a file that ends inside a frame is not held by the file it is listed beside, if it is not."""
    source = opening_of if opening_of is not None else made_from
    if source is None:
        return (
            f"{name}: a frame ends before its end, so nothing reads what it holds; build it "
            "as the opening bytes of a file that decodes to its end, or as such a file with a "
            "few bytes overwritten, and list the pair"
        )
    how = "the opening of" if opening_of is not None else "made from"
    if states.get(source) != WHOLE:
        return f"{name}: listed as {how} {source}, which does not decode"
    held, whole = (root / name).read_bytes(), (root / source).read_bytes()
    if opening_of is not None:
        return (
            None
            if _is_the_opening_of(held, whole)
            else f"{name}: not the opening bytes of {source}"
        )
    if _is_made_from(held, whole):
        return None
    return f"{name}: not {source} with at most {MAX_DAMAGED_BYTES} bytes overwritten"


def unread_compressed(
    root: Path,
    *,
    cut_short: dict[str, str] | None = None,
    damaged: dict[str, str] | None = None,
    past_the_bound: frozenset[str] | None = None,
) -> list[str]:
    """Why each compressed file under ``root`` that is not read to its end is not held.

    Empty when every zstd and gzip file decodes to its end, is listed in
    ``cut_short`` as the opening bytes of a longer file that does, is listed
    in ``damaged`` as such a file with a few bytes overwritten, or is listed
    in ``past_the_bound`` and does reach the bound. A listed file that needs
    no listing is a problem too, so the lists stay exact.
    """
    cut_short = CUT_SHORT if cut_short is None else cut_short
    damaged = DAMAGED if damaged is None else damaged
    past_the_bound = PAST_THE_BOUND if past_the_bound is None else past_the_bound
    problems: list[str] = []
    states: dict[str, str] = {}
    for name in committable_files(root):
        data = (root / name).read_bytes()
        if data.startswith(_UNREAD_MAGICS):
            problems.append(f"{name}: compressed in a format this check does not decode")
            continue
        read = decoded(data)
        if read is not None:
            states[name] = read.state
    for name, state in states.items():
        listed = name in cut_short or name in damaged or name in past_the_bound
        if state == WHOLE:
            if listed:
                problems.append(f"{name}: listed, and it decodes to its end; take it off the list")
        elif state == BOUND:
            if name not in past_the_bound:
                problems.append(f"{name}: expands past the bound this check reads to")
        else:
            problem = _not_held(root, name, cut_short.get(name), damaged.get(name), states)
            if problem is not None:
                problems.append(problem)
    problems += [
        f"{name}: listed, and no compressed file of that name is in the tree"
        for name in sorted(set(cut_short) | set(damaged) | past_the_bound)
        if name not in states
    ]
    return problems


def _minted(rng: random.Random, version: int) -> str:
    """A UUID as an agent mints it: random bits under ``version`` and the standard variant."""
    value = rng.getrandbits(128)
    value = (value & ~(0xF << 76)) | (version << 76)
    value = (value & ~(0x3 << 62)) | (0x2 << 62)
    return str(uuid.UUID(int=value))


def _repository(root: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(root)], check=True)  # noqa: S603, S607
    return root


# ---------------------------------------------------------------------------
# The tree as it is
# ---------------------------------------------------------------------------


def test_the_repository_names_sessions_only_by_synthetic_ids() -> None:
    found = findings(ROOT)
    assert not found, (
        "these ids have the shape of a session id Claude Code or Codex mints. If one is "
        "copied from a session directory, replace it. Either way give the fixture a patterned "
        "id such as 00000000-0000-4000-8000-000000000001 (Claude Code) or "
        "00000000-0000-7000-8000-000000000001 (Codex):\n" + "\n".join(f.describe() for f in found)
    )


def test_the_check_reads_the_whole_tree() -> None:
    """The scan is not vacuous: it sees the fixtures, the seeds and the docs, ids included."""
    names = committable_files(ROOT)
    for expected in (
        "README.md",
        "fuzz/corpus/codex/rollout",
        "fuzz/corpus/codex_compressed/rollout",
        "packages/atif-converter/tests/codex_fixtures.py",
        "packages/atif-cli/tests/test_synthetic_ids.py",
    ):
        assert expected in names, expected
    seed = decoded((ROOT / "fuzz/corpus/codex_compressed/rollout").read_bytes())
    assert seed is not None
    assert _ids(seed.data), "a compressed seed shows its session id decompressed"


def test_the_repository_names_no_private_system_home_account_or_host() -> None:
    """With ``ATIF_PRIVATE_NAMES_FILE`` set, the tree is held to that list as well."""
    found = environment_findings(ROOT, private_names())
    assert not found, (
        "these say where a fixture came from. Use a placeholder user (/home/alice), a "
        "documented example account, a made-up host, and a neutral name for a server, "
        "a skill or a provider:\n" + "\n".join(f.describe() for f in found)
    )


def test_every_compressed_file_is_read_to_its_end_or_listed_with_what_holds_it() -> None:
    problems = unread_compressed(ROOT)
    assert not problems, (
        "a compressed file the check cannot read to its end would pass it unread:\n"
        + "\n".join(problems)
    )


def test_every_listed_id_is_in_the_tree_and_needs_its_line() -> None:
    """The lists are exact: no id that left the tree, none another rule already passes."""
    seen = {
        token
        for name in committable_files(ROOT)
        if name != NAME_BASED_LIST
        for source in (name.encode(), (ROOT / name).read_bytes())
        for _, token in _ids(source)
    }
    assert seen >= WRITTEN_BY_HAND, sorted(WRITTEN_BY_HAND - seen)
    for token in WRITTEN_BY_HAND:
        assert not is_patterned(token), token
        assert not is_name_based(token), token
    assert seen >= NAME_BASED, sorted(NAME_BASED - seen)
    assert not NAME_BASED & WRITTEN_BY_HAND
    for token in NAME_BASED:
        assert is_name_based(token), token
        assert not is_patterned(token), token


def test_the_name_based_list_is_sorted_lowercase_and_holds_nothing_else() -> None:
    lines = (ROOT / NAME_BASED_LIST).read_text(encoding="ascii").splitlines()
    assert lines
    assert lines == sorted(set(lines))
    assert all(_UUID.fullmatch(line.encode()) and line == line.lower() for line in lines)


# ---------------------------------------------------------------------------
# The rule
# ---------------------------------------------------------------------------


def test_ids_as_the_agents_mint_them_are_refused() -> None:
    rng = random.Random(20261223)  # noqa: S311 - a fixed sample of id shapes, no secret
    for version in (4, 7):
        for _ in range(500):
            token = _minted(rng, version)
            assert not is_synthetic(token), token
            assert not is_synthetic(token.upper()), token


def test_patterned_and_listed_ids_pass() -> None:
    for token in (
        "00000000-0000-7000-8000-000000000001",
        "01000000-0000-7000-8000-00000000dead",
        "aaaaaaaa-0000-4000-8000-00000000000a",
        "11111111-1111-1111-1111-111111111111",
        "CCCCCCCC-1111-2222-3333-444444444444",
        min(NAME_BASED),
        max(NAME_BASED).upper(),
        min(WRITTEN_BY_HAND),
    ):
        assert is_synthetic(token), token


def test_a_version_5_id_that_is_not_listed_is_refused() -> None:
    """The version nibble alone passes nothing: a name-based id must be on the list."""
    computed = str(uuid.uuid5(uuid.NAMESPACE_URL, "https://example.com/session/1"))
    assert is_name_based(computed)
    assert computed not in NAME_BASED
    assert not is_synthetic(computed)
    rng = random.Random(20261224)  # noqa: S311 - a fixed sample of id shapes, no secret
    for _ in range(200):
        token = _minted(rng, 5)
        assert not is_synthetic(token), token


def test_one_unpatterned_middle_group_is_enough_to_refuse() -> None:
    for middle in (("1234", "4000", "8000"), ("0000", "4abc", "8000"), ("0000", "4000", "9def")):
        token = "-".join(("00000000", *middle, "000000000001"))
        assert not is_synthetic(token), token


# ---------------------------------------------------------------------------
# Planted ids
# ---------------------------------------------------------------------------


def test_a_minted_id_in_a_fixture_fails_with_its_file_and_line(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    planted = _minted(random.Random(1), 7)  # noqa: S311 - as above
    (root / "fixtures.py").write_text(f'"""Fixture."""\n\nSESSION = "{planted}"\n')
    (root / "clean.py").write_text('SESSION = "00000000-0000-7000-8000-000000000001"\n')
    assert findings(root) == [Finding("fixtures.py", 3, planted, decompressed=False)]


def test_a_minted_id_in_a_rollout_file_name_fails(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    planted = _minted(random.Random(2), 7)  # noqa: S311 - as above
    (root / "test_layout.py").write_text(f'NAME = "rollout-2026-01-03T00-00-00-{planted}.jsonl"\n')
    assert [found.token for found in findings(root)] == [planted]


def test_a_minted_id_in_a_file_or_directory_name_fails(tmp_path: Path) -> None:
    """A rollout file or a session directory named by a minted id is found by its path."""
    root = _repository(tmp_path)
    rollout_id = _minted(random.Random(7), 7)  # noqa: S311 - as above
    session_id = _minted(random.Random(8), 4)  # noqa: S311 - as above
    rollout = f"sessions/rollout-2026-01-03T00-00-00-{rollout_id}.jsonl"
    transcript = f"{session_id}/subagents/agent-a1.jsonl"
    for name in (rollout, transcript):
        (root / name).parent.mkdir(parents=True)
        (root / name).write_text('{"type": "turn_context"}\n')
    found = findings(root)
    assert sorted(found, key=lambda finding: finding.path) == sorted(
        [
            Finding(rollout, IN_PATH, rollout_id, decompressed=False),
            Finding(transcript, IN_PATH, session_id, decompressed=False),
        ],
        key=lambda finding: finding.path,
    )
    assert all("(in the path)" in finding.describe() for finding in found)


@pytest.mark.parametrize(
    "written",
    [
        "GET /sessions%2F{id}%2Fevents",
        '{{"path": "sessions\\u002f{id}"}}',
        "cid{id}",
        "{id}e2e",
        "0123456789abcdef{id}fedcba9876543210",
        "00000000-0000-7000-8000-0000{id}",
    ],
)
def test_a_minted_id_with_text_written_against_it_fails(written: str, tmp_path: Path) -> None:
    """Hex digits, an escape, a word or the head of a patterned id against an id do not hide it."""
    root = _repository(tmp_path)
    planted = _minted(random.Random(9), 7)  # noqa: S311 - as above
    (root / "notes.txt").write_text(written.format(id=planted) + "\n")
    assert planted in [found.token for found in findings(root)]


def test_an_uppercase_minted_id_fails(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    planted = _minted(random.Random(3), 4)  # noqa: S311 - as above
    (root / "page.md").write_text(f"The session `{planted.upper()}` is an example.\n")
    assert [found.token for found in findings(root)] == [planted]


def test_a_minted_id_inside_a_compressed_seed_fails(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    planted = _minted(random.Random(4), 7)  # noqa: S311 - as above
    record = f'{{"type": "session_meta", "payload": {{"id": "{planted}"}}}}\n'
    (root / "seed").write_bytes(zstandard.ZstdCompressor().compress(("{}\n" + record).encode()))
    assert Finding("seed", 2, planted, decompressed=True) in findings(root)


def test_a_minted_id_in_a_later_frame_or_before_damage_fails(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    planted = _minted(random.Random(5), 7)  # noqa: S311 - as above
    compressor = zstandard.ZstdCompressor()
    first = compressor.compress(b'{"type": "turn_context"}\n')
    second = compressor.compress(f'{{"id": "{planted}"}}\n'.encode())
    (root / "two-frames").write_bytes(first + second)
    (root / "damaged").write_bytes(second + b"bytes after the last frame")
    assert {(found.path, found.token) for found in findings(root) if found.decompressed} == {
        ("damaged", planted),
        ("two-frames", planted),
    }


def test_a_new_file_is_read_before_it_is_staged_and_an_ignored_one_is_not(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    planted = _minted(random.Random(6), 4)  # noqa: S311 - as above
    (root / ".gitignore").write_text("scratch/\n")
    (root / "scratch").mkdir()
    (root / "scratch" / "notes.txt").write_text(planted)
    (root / "new_fixture.json").write_text(f'{{"session_id": "{planted}"}}\n')
    assert [found.path for found in findings(root)] == ["new_fixture.json"]


# ---------------------------------------------------------------------------
# Compressed files that do not decode to their end
# ---------------------------------------------------------------------------


def _frame(text: str) -> bytes:
    return zstandard.ZstdCompressor().compress(text.encode())


def _records(kind: str, count: int = 40) -> str:
    return "".join(f'{{"type": "{kind}", "n": {n}}}\n' for n in range(count))


def test_a_frame_cut_short_fails_until_it_is_the_opening_of_a_file_that_decodes(
    tmp_path: Path,
) -> None:
    root = _repository(tmp_path)
    whole = _frame(_records("turn_context"))
    (root / "seed").write_bytes(whole)
    (root / "cut").write_bytes(whole[: len(whole) // 2])
    assert decoded(whole[: len(whole) // 2]) == Decoded(b"", CUT)
    (problem,) = unread_compressed(root, cut_short={}, past_the_bound=frozenset())
    assert problem.startswith("cut: a frame ends before its end")
    assert unread_compressed(root, cut_short={"cut": "seed"}, past_the_bound=frozenset()) == []


def test_a_listed_cut_file_must_be_the_opening_bytes_of_its_source(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    whole = _frame(_records("turn_context"))
    other = _frame(_records("event_msg"))
    (root / "seed").write_bytes(whole)
    (root / "cut").write_bytes(other[: len(other) // 2])
    (root / "cut-of-a-cut").write_bytes(whole[: len(whole) // 3])
    (root / "half").write_bytes(whole[: len(whole) // 2])
    listed = {"cut": "seed", "cut-of-a-cut": "half", "half": "seed"}
    assert unread_compressed(root, cut_short=listed, past_the_bound=frozenset()) == [
        "cut: not the opening bytes of seed",
        "cut-of-a-cut: listed as the opening of half, which does not decode",
    ]


def _damaged(whole: bytes) -> bytes:
    """``whole`` with one byte changed, the first such change that breaks its frame."""
    for at in range(len(_ZSTD_MAGIC), len(whole)):
        changed = whole[:at] + bytes([whole[at] ^ 0xFF]) + whole[at + 1 :]
        read = decoded(changed)
        if read is not None and read.state == CUT:
            return changed
    pytest.fail("no single changed byte breaks the frame")


def test_a_damaged_frame_fails_until_it_is_listed_beside_the_file_it_was_made_from(
    tmp_path: Path,
) -> None:
    """A fuzz finding whose frame a changed byte breaks is the opening bytes of nothing."""
    root = _repository(tmp_path)
    whole = _frame(_records("turn_context"))
    (root / "seed").write_bytes(whole)
    (root / "damaged").write_bytes(_damaged(whole))
    nothing: dict[str, str] = {}
    (problem,) = unread_compressed(
        root, cut_short=nothing, damaged=nothing, past_the_bound=frozenset()
    )
    assert problem.startswith("damaged: a frame ends before its end")
    assert unread_compressed(
        root, cut_short={"damaged": "seed"}, damaged=nothing, past_the_bound=frozenset()
    ) == ["damaged: not the opening bytes of seed"]
    assert (
        unread_compressed(
            root, cut_short=nothing, damaged={"damaged": "seed"}, past_the_bound=frozenset()
        )
        == []
    )


def test_a_listed_damaged_file_must_be_its_source_with_a_few_bytes_overwritten(
    tmp_path: Path,
) -> None:
    root = _repository(tmp_path)
    whole = _frame(_records("turn_context"))
    broken = _damaged(whole)
    other = _damaged(_frame(_records("event_msg")))
    (root / "seed").write_bytes(whole)
    (root / "damaged").write_bytes(broken)
    (root / "of-another-file").write_bytes(other)
    (root / "longer").write_bytes(broken + b"bytes after the damage")
    (root / "of-a-damaged-file").write_bytes(broken)
    overwritten = bytearray(broken)
    for at in range(len(overwritten) - MAX_DAMAGED_BYTES - 1, len(overwritten)):
        overwritten[at] ^= 0xFF
    (root / "overwritten").write_bytes(bytes(overwritten))
    listed = {
        "damaged": "seed",
        "of-another-file": "seed",
        "longer": "seed",
        "of-a-damaged-file": "damaged",
        "overwritten": "seed",
        "seed": "seed",
        "gone": "seed",
    }
    assert unread_compressed(root, cut_short={}, damaged=listed, past_the_bound=frozenset()) == [
        "longer: not seed with at most 8 bytes overwritten",
        "of-a-damaged-file: listed as made from damaged, which does not decode",
        "of-another-file: not seed with at most 8 bytes overwritten",
        "overwritten: not seed with at most 8 bytes overwritten",
        "seed: listed, and it decodes to its end; take it off the list",
        "gone: listed, and no compressed file of that name is in the tree",
    ]


def test_a_gzip_member_cut_short_fails(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    member = zlib.compressobj(wbits=31)
    packed = member.compress(_records("turn_context").encode()) + member.flush()
    (root / "notes.gz").write_bytes(packed)
    (root / "cut.gz").write_bytes(packed[: len(packed) // 2])
    problems = unread_compressed(root, cut_short={}, past_the_bound=frozenset())
    assert [problem.split(":")[0] for problem in problems] == ["cut.gz"]


def test_a_minted_id_inside_a_gzip_file_fails(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    planted = _minted(random.Random(10), 4)  # noqa: S311 - as above
    member = zlib.compressobj(wbits=31)
    (root / "log.gz").write_bytes(member.compress(f"{planted}\n".encode()) + member.flush())
    assert Finding("log.gz", 1, planted, decompressed=True) in findings(root)


def test_a_file_past_the_bound_or_in_another_format_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(tmp_path)
    monkeypatch.setattr(sys.modules[__name__], "_MAX_DECODED_BYTES", 4096)
    (root / "grows").write_bytes(_frame("0" * 100_000) + _frame("1" * 100_000))
    (root / "archive.xz").write_bytes(b"\xfd7zXZ\x00" + b"\x00" * 16)
    assert unread_compressed(root, cut_short={}, past_the_bound=frozenset()) == [
        "archive.xz: compressed in a format this check does not decode",
        "grows: expands past the bound this check reads to",
    ]
    assert unread_compressed(root, cut_short={}, past_the_bound=frozenset({"grows"})) == [
        "archive.xz: compressed in a format this check does not decode"
    ]


def test_a_listing_nothing_needs_is_a_problem(tmp_path: Path) -> None:
    """The lists are exact: a file that decodes, or that is gone, is not listed."""
    root = _repository(tmp_path)
    (root / "seed").write_bytes(_frame(_records("turn_context")))
    assert unread_compressed(
        root, cut_short={"seed": "seed", "gone": "seed"}, past_the_bound=frozenset()
    ) == [
        "seed: listed, and it decodes to its end; take it off the list",
        "gone: listed, and no compressed file of that name is in the tree",
    ]


# ---------------------------------------------------------------------------
# Homes, accounts, hosts and private names
# ---------------------------------------------------------------------------

#: A made-up name and a made-up MCP server, standing in for a maintainer's list.
_PLANTED_NAME = "made-up-internal-tool"
_PLANTED_NAMES = frozenset({_PLANTED_NAME, "mcp__made-up-server__"})


def _rules(found: list[EnvironmentFinding]) -> list[tuple[str, int, str, str]]:
    return [(finding.path, finding.line, finding.rule, finding.text) for finding in found]


#: A login that is no placeholder, and the home shapes it makes. Built here
#: and not written out, so this file holds none of the shapes it refuses.
_LOGIN = "j" + "smith"
_HOME = f"/home/{_LOGIN}"
_MAC_HOME = f"/Users/{_LOGIN}"
_PROJECT_NAME = f"-home-{_LOGIN}"


def test_a_real_looking_home_directory_fails_and_a_placeholders_passes(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    (root / "fixture.json").write_text(
        f'{{"cwd": "/home/alice/proj"}}\n{{"cwd": "{_HOME}/proj"}}\n{{"cwd": "{_MAC_HOME}"}}\n'
    )
    (root / "layout.py").write_text(
        f'PROJECT = "{_PROJECT_NAME}-proj"\nOTHER = "-home-dev-example"\n'
    )
    (root / "prose.md").write_text(
        "Work from-home-office days and $ROOT/home/.cache are no home.\n"
    )
    assert _rules(environment_findings(root, frozenset())) == [
        ("fixture.json", 2, "home directory", _HOME),
        ("fixture.json", 3, "home directory", _MAC_HOME),
        ("layout.py", 1, "home directory", _PROJECT_NAME),
    ]


@pytest.mark.parametrize(
    "written",
    [
        "See https://example.com/home/getting-started for more.",
        "site/src/pages/home/Hero.astro and ./home/readme.md",
        "cd /home/ubuntu/project",
        "/home/ec2-user/.codex/sessions",
        "/home/vscode/.claude",
        "/home/linuxbrew/.linuxbrew/bin",
        "/Users/Shared/data",
        "run it with --home-dir /tmp/x",
        'PROJECT = "-home-ec2-user-project"',
        'PROJECT = "-home-ubuntu"',
    ],
)
def test_an_ordinary_path_a_url_and_a_service_account_are_nobodys_home(
    written: str, tmp_path: Path
) -> None:
    root = _repository(tmp_path)
    (root / "notes.md").write_text(written + "\n")
    assert environment_findings(root, frozenset()) == []


@pytest.mark.parametrize(
    "written",
    [
        "{home}",
        'export PATH="/usr/bin:{home}/bin"',
        '{{"output": "listing\\n{home}/notes"}}',
        "open file://{home}/notes.txt",
        "/mnt/c{mac_home}/proj",
        "/var{home}/proj",
        "(see {home})",
        "C:\\Users\\{login}\\proj",
        "projects/{project}-proj and --dir={home}",
        "{project}x-user and -home-ec2-user{login}",
    ],
)
def test_a_real_looking_home_fails_wherever_a_path_can_start(written: str, tmp_path: Path) -> None:
    root = _repository(tmp_path)
    text = written.format(home=_HOME, mac_home=_MAC_HOME, login=_LOGIN, project=_PROJECT_NAME)
    (root / "notes.md").write_text(text + "\n")
    found = environment_findings(root, frozenset())
    assert found, text
    assert {finding.rule for finding in found} == {"home directory"}


def test_a_home_directory_in_a_file_name_fails(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    name = f"projects/{_PROJECT_NAME}-proj/session.jsonl"
    (root / name).parent.mkdir(parents=True)
    (root / name).write_text("{}\n")
    assert _rules(environment_findings(root, frozenset())) == [
        (name, IN_PATH, "home directory", _PROJECT_NAME)
    ]


def test_an_account_that_is_no_documented_example_fails(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    account = "".join(str((7 * n + 3) % 10) for n in range(12))
    (root / "policy.json").write_text(
        f'"arn:aws:bedrock:us-east-1:111122223333:project/default"\n'
        f'"arn:aws:iam::{account}:role/reader"\n'
        f"a commit named {account} is no account\n"
    )
    assert _rules(environment_findings(root, frozenset())) == [
        ("policy.json", 2, "account id", account)
    ]


def test_a_host_named_by_its_private_address_fails(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    host = "ip-" + "-".join(str(octet) for octet in (10, 0, 12, 34))
    (root / "log.txt").write_text(
        f"host {host} answered\nhost {host}.ec2.internal answered\n"
        "https://aws-proxy.internal:8443 is a made-up host\n"
    )
    assert [(f.line, f.rule) for f in environment_findings(root, frozenset())] == [
        (1, "instance host"),
        (2, "instance host"),
    ]


@pytest.mark.parametrize(
    "written",
    [
        '{{"skill": "{name}:build"}}',
        '{{"model": "{name}/gpt-example"}}',
        "see ~/{name}/notes",
        "MADE_UP_INTERNAL_TOOL=1",
        "prefix-{name}-suffix",
        "https://wiki.{name}/page",
    ],
)
def test_a_listed_name_fails_however_it_is_joined(written: str, tmp_path: Path) -> None:
    root = _repository(tmp_path)
    (root / "fixture.txt").write_text("a clean line\n" + written.format(name=_PLANTED_NAME) + "\n")
    found = environment_findings(root, _PLANTED_NAMES)
    assert [(f.path, f.line, f.rule) for f in found] == [("fixture.txt", 2, "private name")]
    assert environment_findings(root, frozenset()) == []


def test_a_listed_mcp_server_fails_and_the_word_alone_passes(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    (root / "calls.json").write_text(
        '{"function_name": "mcp__made-up-server__read_url"}\n'
        '{"function_name": "mcp__fetch__read_url"}\n'
        "a made-up-server is only a word here, and so is supports_made_up_internal_tool_output\n"
    )
    assert _rules(environment_findings(root, _PLANTED_NAMES)) == [
        ("calls.json", 1, "private name", "mcp__made-up-server__")
    ]


def test_a_listed_name_inside_a_compressed_seed_or_a_path_fails(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    (root / "seed").write_bytes(_frame(f'{{"skill": "{_PLANTED_NAME}:build"}}\n'))
    (root / _PLANTED_NAME).mkdir()
    (root / _PLANTED_NAME / "notes.txt").write_text("nothing\n")
    found = environment_findings(root, _PLANTED_NAMES)
    assert {(f.path, f.line) for f in found} == {
        (f"{_PLANTED_NAME}/notes.txt", IN_PATH),
        ("seed", 1),
    }


def test_the_list_is_a_file_outside_the_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One name a line, comments and blank lines aside; unset, no name is held."""
    monkeypatch.delenv(PRIVATE_NAMES_VARIABLE, raising=False)
    assert private_names() == frozenset()
    listed = tmp_path / "names.txt"
    listed.write_text(f"# ours\n\n  {_PLANTED_NAME.upper()}  \nmcp__made-up-server__\n")
    monkeypatch.setenv(PRIVATE_NAMES_VARIABLE, str(listed))
    assert private_names() == _PLANTED_NAMES
    root = _repository(tmp_path / "tree")
    (root / "fixture.json").write_text(f'{{"skill": "{_PLANTED_NAME}:build"}}\n')
    assert _rules(environment_findings(root, private_names())) == [
        ("fixture.json", 1, "private name", _PLANTED_NAME)
    ]
    monkeypatch.setenv(PRIVATE_NAMES_VARIABLE, str(tmp_path / "gone.txt"))
    with pytest.raises(OSError, match="gone"):
        private_names()

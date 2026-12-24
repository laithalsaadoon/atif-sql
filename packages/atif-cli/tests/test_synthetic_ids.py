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
"""

from __future__ import annotations

import random
import re
import subprocess
import uuid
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

#: The most decompressed bytes read from one file. Far more than any fixture
#: holds, and a bound on what a hostile fuzz seed can cost this test.
_MAX_DECODED_BYTES = 64 * 1024 * 1024
#: Compressed bytes handed to a frame at a time, which bounds what one step can expand to.
_FEED_BYTES = 256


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


def decoded_zstd(data: bytes) -> bytes | None:
    """What a zstd file decodes to, as far as it decodes, or None for any other file.

    Each frame is decoded on its own and fed a little at a time, so a file that
    is cut short or has other bytes after a frame (some fuzz seeds do, on
    purpose) still gives up every frame before the damage, and a frame that
    expands without end stops at the bound.
    """
    if not data.startswith(_ZSTD_MAGIC):
        return None
    decoded = bytearray()
    rest = data
    while rest.startswith(_ZSTD_MAGIC) and len(decoded) < _MAX_DECODED_BYTES:
        frame = zstandard.ZstdDecompressor().decompressobj()
        fed = 0
        try:
            while not frame.eof and fed < len(rest) and len(decoded) < _MAX_DECODED_BYTES:
                decoded += frame.decompress(rest[fed : fed + _FEED_BYTES])
                fed += _FEED_BYTES
        except zstandard.ZstdError:
            break
        if not frame.eof:
            break
        rest = frame.unused_data + rest[fed:]
    return bytes(decoded)


def _ids(data: bytes) -> list[tuple[int, str]]:
    """Every UUID-shaped token in ``data`` with its 1-based line."""
    return [
        (data.count(b"\n", 0, match.start()) + 1, match.group(1).decode("ascii").lower())
        for match in _UUID_AT_ANY_POSITION.finditer(data)
    ]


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
    decoded = decoded_zstd(data)
    if decoded is not None:
        found += [
            Finding(path, line, token, decompressed=True)
            for line, token in _ids(decoded)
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
    seed = (ROOT / "fuzz/corpus/codex_compressed/rollout").read_bytes()
    assert _ids(decoded_zstd(seed) or b""), "a compressed seed shows its session id decompressed"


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

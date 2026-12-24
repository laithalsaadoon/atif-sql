# SPDX-License-Identifier: Apache-2.0

"""A session's bounds and sidecars read the same under each of its stored names.

materialize stores a session's document and its ``edges.jsonl`` as
``<name>.zst``; an old-layout corpus keeps the plain files until ``atif-sql
corpus slim`` compresses them, keeping each file's mtime. The document is
``trajectory.atif.jsonl``, or ``trajectory.json`` for a session an older
version converted. The pipelines' checkpoints key on the session bounds (last
edge time, document mtime), so the complete sessions, their bounds and their
edge uuids must come out the same whichever name a file is stored under.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

import zstandard
from analytics_fixtures import SESSION_IDS, build_fixture_corpus

from atif_analytics.infrastructure.corpus_reader import (
    complete_session_dirs,
    document_mtime,
    last_edge_ts,
    read_edges_uuids,
    stored_document,
    stored_file,
)

_COMPRESSED = ("trajectory.json", "edges.jsonl")


def _compress_in_place(session_dir: Path, *, keep_plain: bool = False) -> None:
    for name in _COMPRESSED:
        plain = session_dir / name
        st = plain.stat()
        target = session_dir / f"{name}.zst"
        target.write_bytes(zstandard.ZstdCompressor().compress(plain.read_bytes()))
        os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))
        if not keep_plain:
            plain.unlink()


def _snapshot(corpus_root: Path) -> tuple[object, ...]:
    dirs = complete_session_dirs(corpus_root / "sessions")
    return (
        [d.name for d in dirs],
        {d.name: (last_edge_ts(d), document_mtime(d)) for d in dirs},
        {d.name: read_edges_uuids(d) for d in dirs},
    )


def _set_mtime(path: Path, moment: datetime) -> None:
    os.utime(path, (moment.timestamp(), moment.timestamp()))


def test_a_compressed_corpus_reads_like_the_plain_one(tmp_path: Path) -> None:
    root = build_fixture_corpus(tmp_path / "corpus")
    expected = _snapshot(root)
    assert expected[0] == sorted(SESSION_IDS)
    for session_dir in sorted((root / "sessions").iterdir()):
        assert None not in (last_edge_ts(session_dir), document_mtime(session_dir))
        assert read_edges_uuids(session_dir)
        _compress_in_place(session_dir)
        assert stored_file(session_dir, "trajectory.json") == session_dir / "trajectory.json.zst"
        assert stored_file(session_dir, "edges.jsonl") == session_dir / "edges.jsonl.zst"
    assert _snapshot(root) == expected


def test_a_session_caught_mid_slim_reads_once(tmp_path: Path) -> None:
    root = build_fixture_corpus(tmp_path / "corpus")
    expected = _snapshot(root)
    for session_dir in sorted((root / "sessions").iterdir()):
        _compress_in_place(session_dir, keep_plain=True)
    assert _snapshot(root) == expected


def test_a_session_is_complete_under_either_document_name(tmp_path: Path) -> None:
    """Only the document's name is read here, so its content is left empty."""
    sessions = tmp_path / "sessions"
    names = {
        "v2": "trajectory.atif.jsonl",
        "v2-compressed": "trajectory.atif.jsonl.zst",
        "v1": "trajectory.json",
        "v1-compressed": "trajectory.json.zst",
    }
    for session, name in names.items():
        (sessions / session).mkdir(parents=True)
        (sessions / session / name).write_bytes(b"")
        (sessions / session / "meta.json").write_text("{}")
    (sessions / "no-document").mkdir()
    (sessions / "no-document" / "meta.json").write_text("{}")
    (sessions / "torn").mkdir()
    (sessions / "torn" / "trajectory.atif.jsonl").write_bytes(b"")

    complete = complete_session_dirs(sessions)

    assert [d.name for d in complete] == sorted(names)
    assert {d.name: stored_document(d) for d in complete} == {
        session: sessions / session / name for session, name in names.items()
    }
    assert stored_document(sessions / "no-document") is None
    assert document_mtime(sessions / "no-document") is None


def test_the_mtime_bound_is_the_stored_documents(tmp_path: Path) -> None:
    """The v2 document is the one stored when a session has both; its mtime is the bound."""
    session_dir = tmp_path / "sessions" / "both"
    session_dir.mkdir(parents=True)
    older = datetime(2026, 8, 20, 10, 0, 0, tzinfo=UTC)
    newer = datetime(2026, 8, 21, 10, 0, 0, tzinfo=UTC)
    v1 = session_dir / "trajectory.json"
    v1.write_bytes(b"")
    _set_mtime(v1, newer)
    assert document_mtime(session_dir) == newer

    v2 = session_dir / "trajectory.atif.jsonl"
    v2.write_bytes(b"")
    _set_mtime(v2, older)
    assert stored_document(session_dir) == v2
    assert document_mtime(session_dir) == older

    compressed = session_dir / "trajectory.atif.jsonl.zst"
    compressed.write_bytes(b"")
    _set_mtime(compressed, newer)
    assert stored_document(session_dir) == compressed
    assert document_mtime(session_dir) == newer

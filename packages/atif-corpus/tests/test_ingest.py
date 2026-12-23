# SPDX-License-Identifier: Apache-2.0

"""A session that arrived as an ATIF v2 document is stored whole, atomically, under a checked name."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
import zstandard

from atif_corpus.application import ingest as ingest_module
from atif_corpus.application.ingest import (
    INGEST_AGENT,
    META_DOCUMENT_SHA256,
    META_SESSION_KEY,
    META_SOURCES,
    IngestedSession,
    InvalidIngestSessionError,
    pending_sessions,
    set_pending_sessions,
    write_ingested_session,
)
from atif_corpus.domain.layout import TRAJECTORY_DOCUMENT_FILENAME, CorpusLayout, stored_filename

DOCUMENT = '{"type":"meta","meta":{"schema_version":"ATIF-v2.0","document_type":"trajectories"}}\n'


def _session(session_id: str = "s-1", document: str = DOCUMENT) -> IngestedSession:
    return IngestedSession(
        session_id=session_id,
        session_key="s/1",
        document=document,
        sources=({"name": "trajectory.atif.jsonl", "sha256": "ab"},),
    )


def _write(layout: CorpusLayout, session: IngestedSession) -> None:
    write_ingested_session(
        layout, session, materialized_at="2026-10-30T00:00:00+00:00", converter_version="1.2.3"
    )


def test_the_document_and_its_meta_are_stored_under_the_session(tmp_path: Path) -> None:
    layout = CorpusLayout(tmp_path / "ingest")
    session = _session()
    _write(layout, session)
    session_dir = layout.session_dir("s-1")
    assert sorted(p.name for p in session_dir.iterdir()) == [
        "meta.json",
        "trajectory.atif.jsonl.zst",
    ]
    stored = layout.trajectory_document_path("s-1")
    assert stored.name == stored_filename(TRAJECTORY_DOCUMENT_FILENAME)
    assert zstandard.ZstdDecompressor().decompress(stored.read_bytes()).decode() == DOCUMENT
    meta = json.loads(layout.meta_path("s-1").read_text())
    assert meta == {
        "session_id": "s-1",
        "source_mtime_ns": None,
        "source_files": [],
        "converter_version": "1.2.3",
        "materialized_at": "2026-10-30T00:00:00+00:00",
        "agent": INGEST_AGENT,
        META_SESSION_KEY: "s/1",
        META_DOCUMENT_SHA256: hashlib.sha256(DOCUMENT.encode()).hexdigest(),
        META_SOURCES: [{"name": "trajectory.atif.jsonl", "sha256": "ab"}],
    }
    assert session.document_sha256 == meta[META_DOCUMENT_SHA256]
    assert not any(layout.staging_dir.iterdir())


def test_a_second_write_replaces_the_whole_session(tmp_path: Path) -> None:
    layout = CorpusLayout(tmp_path / "ingest")
    _write(layout, _session())
    longer = DOCUMENT + '{"type":"session","session_id":"s/1","session":{}}\n'
    _write(layout, _session(document=longer))
    stored = layout.trajectory_document_path("s-1")
    assert zstandard.ZstdDecompressor().decompress(stored.read_bytes()).decode() == longer
    meta = json.loads(layout.meta_path("s-1").read_text())
    assert meta[META_DOCUMENT_SHA256] == hashlib.sha256(longer.encode()).hexdigest()


@pytest.mark.parametrize("session_id", ["../escape", "a/b", "", "has space", ".hidden"])
def test_a_name_that_fails_the_boundary_never_becomes_a_path(
    tmp_path: Path, session_id: str
) -> None:
    layout = CorpusLayout(tmp_path / "ingest")
    with pytest.raises(InvalidIngestSessionError):
        _write(layout, _session(session_id=session_id))
    assert not layout.corpus_root.exists()


def test_a_failed_write_leaves_the_previous_session_and_no_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout = CorpusLayout(tmp_path / "ingest")
    _write(layout, _session())
    before = layout.meta_path("s-1").read_bytes()

    def fail(*_args: object, **_kwargs: object) -> None:
        msg = "disk full"
        raise OSError(msg)

    monkeypatch.setattr(ingest_module, "write_json_atomic", fail)
    with pytest.raises(OSError, match="disk full"):
        _write(layout, _session(document=DOCUMENT * 2))
    assert layout.meta_path("s-1").read_bytes() == before
    assert not any(layout.staging_dir.iterdir())


def test_the_pending_list_is_materializes_file_and_holds_each_session_once(tmp_path: Path) -> None:
    """The sessions a corpus owes the lake: ``sink_pending.json``, as materialize reads and writes it."""
    from atif_corpus.application.materialize import read_sink_pending

    layout = CorpusLayout(tmp_path / "ingest")
    assert pending_sessions(layout) == ()
    assert set_pending_sessions(layout, ["b", "a", "b"]) == ("b", "a")
    assert json.loads(layout.sink_pending_path.read_text()) == {"session_ids": ["b", "a"]}
    assert read_sink_pending(layout.sink_pending_path) == ("b", "a")
    assert pending_sessions(layout) == ("b", "a")
    # The same list again does not rewrite the file.
    before = layout.sink_pending_path.stat().st_mtime_ns
    set_pending_sessions(layout, ["b", "a"])
    assert layout.sink_pending_path.stat().st_mtime_ns == before
    # An empty list leaves no file.
    assert set_pending_sessions(layout, []) == ()
    assert not layout.sink_pending_path.exists()

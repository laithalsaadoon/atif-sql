# SPDX-License-Identifier: Apache-2.0

"""``atif-sql ingest``: documents from any producer are stored, upserted, and read like any session.

The files are upstream's own (vendored under atif-duck's test fixtures): the
ATIF v2 reference session as a trajectories document and as an events
document, the conformance documents, and ATIF v1 trajectories. The tests lay
them out the way a harness leaves a trial directory, ingest them, and then
run the commands an agent reads history with, holding each one's output to
the shape it has over a session the converter wrote.
"""

from __future__ import annotations

import gzip
import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from listing_fixtures import run_error, run_json

from atif_cli.app import query, search
from atif_cli.describe import describe
from atif_cli.errors import EXIT_CODES
from atif_cli.find import find
from atif_cli.ingest import (
    INGEST_CORPUS_NAME,
    default_ingest_corpus_root,
    discover_documents,
    ingest,
    ingest_documents,
)
from atif_cli.lake import rebuild, verify
from atif_cli.output import OutputFormat
from atif_cli.read import read
from atif_cli.search_text import HIT_COLUMNS
from atif_cli.sessions import sessions
from atif_duck.domain.session_documents import DIGEST_PREFIX, directory_name
from atif_duck.infrastructure.lake_settings import LakeSettings

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[3]
UPSTREAM = ROOT / "packages" / "atif-duck" / "tests" / "fixtures" / "atif_upstream"
EXAMPLES = UPSTREAM / "spec" / "v2.0" / "examples"
REFERENCE = EXAMPLES / "session.atif.jsonl"
REFERENCE_EVENTS = EXAMPLES / "session.atif-e.jsonl"
VALID = UPSTREAM / "conformance" / "v2" / "trajectories" / "valid"
INVALID = UPSTREAM / "conformance" / "v2" / "trajectories" / "invalid"
READER = UPSTREAM / "conformance" / "v2" / "reader"
V1 = UPSTREAM / "conformance" / "v1" / "valid"

#: The reference session's id, read off the fixture.
REFERENCE_SESSION = next(
    json.loads(line)["session_id"]
    for line in REFERENCE.read_text(encoding="utf-8").splitlines()
    if json.loads(line)["type"] == "session"
)


def _trial(tmp_path: Path, name: str = "trial-1") -> Path:
    """A harness's trial directory: the v2 trajectories and events documents side by side."""
    agent = tmp_path / "job" / name / "agent"
    agent.mkdir(parents=True)
    shutil.copy(REFERENCE, agent / "trajectory.atif.jsonl")
    shutil.copy(REFERENCE_EVENTS, agent / "trajectory.atif-e.jsonl")
    shutil.copy(V1 / "minimal-v1.0" / "input.json", agent / "trajectory.json")
    return tmp_path / "job"


def _ingest(capsys: pytest.CaptureFixture[str], *paths: Path, **kwargs: Any) -> dict[str, Any]:
    report = run_json(capsys, ingest, list(paths), **kwargs)
    assert isinstance(report, dict)
    return report


@pytest.fixture
def ingest_root() -> Path:
    return default_ingest_corpus_root()


@pytest.fixture
def ingested(tmp_path: Path, capsys: pytest.CaptureFixture[str], ingest_root: Path) -> Path:
    """The reference session ingested from a trial directory, with a lake built over it."""
    _ingest(capsys, _trial(tmp_path))
    rebuild(fmt=OutputFormat.JSON)
    capsys.readouterr()
    return ingest_root


class TestDiscovery:
    def test_a_directory_yields_its_trajectories_documents_only(self, tmp_path: Path) -> None:
        job = _trial(tmp_path)
        files, missing = discover_documents([job])
        assert [path.name for path in files] == ["trajectory.atif.jsonl"]
        assert missing == []

    def test_a_named_file_is_taken_whatever_it_is_called(self, tmp_path: Path) -> None:
        odd = tmp_path / "export.dat"
        shutil.copy(REFERENCE, odd)
        files, missing = discover_documents([odd, tmp_path / "absent.jsonl"])
        assert files == [odd]
        assert missing == [tmp_path / "absent.jsonl"]

    def test_the_default_corpus_sits_under_the_corpus_base(self, ingest_root: Path) -> None:
        assert ingest_root == LakeSettings().corpus_base / INGEST_CORPUS_NAME


class TestStoring:
    def test_a_trial_directory_is_stored_as_one_session(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], ingest_root: Path
    ) -> None:
        report = _ingest(capsys, _trial(tmp_path))
        assert report["corpus_root"] == str(ingest_root)
        assert report["sessions_written"] == 1
        assert report["refused"] == 0
        (document,) = report["documents"]
        assert document["status"] == "ingested"
        assert document["format"] == "v2_trajectories"
        assert document["schema_version"] == "ATIF-v2.0"
        assert document["sessions"] == [REFERENCE_SESSION]
        # No lake yet: the session is stored, and the output says what loads it.
        assert report["lake"]["state"] == "no_lake"
        assert "lake rebuild" in report["lake"]["hint"]
        session_dir = ingest_root / "sessions" / REFERENCE_SESSION
        assert sorted(p.name for p in session_dir.iterdir()) == [
            "meta.json",
            "trajectory.atif.jsonl.zst",
        ]
        meta = json.loads((session_dir / "meta.json").read_text())
        assert meta["agent"] == "atif"
        assert meta["session_key"] == REFERENCE_SESSION
        assert [source["name"] for source in meta["ingested_from"]] == ["trajectory.atif.jsonl"]

    def test_a_run_that_writes_as_it_goes_stores_what_one_write_would(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """What a run holds does not grow with its files, and the result does not depend on it.

        One session arrives as two files, a trajectory in each. With a write
        after every file the second file meets the first on disk; with one
        write at the end the two meet in memory. Both end as the same stored
        document.
        """
        lines = (VALID / "multi-trajectory-manifest" / "input.atif.jsonl").read_text().splitlines()
        records = [json.loads(line) for line in lines]
        shared = [r for r in records if r["type"] in {"meta", "session"}]
        trajectories = [r["trajectory_id"] for r in records if r["type"] == "trajectory"]
        assert len(trajectories) >= 2
        halves = []
        for index, trajectory_id in enumerate(trajectories):
            half = tmp_path / f"half-{index}.atif.jsonl"
            own = [r for r in records if r.get("trajectory_id") == trajectory_id]
            half.write_text("".join(json.dumps(r) + "\n" for r in [*shared, *own]))
            halves.append(half)
        files = [halves[0], REFERENCE, *halves[1:]]

        def digests(root: Path) -> dict[str, str]:
            return {
                meta.parent.name: json.loads(meta.read_text())["document_sha256"]
                for meta in sorted(root.glob("sessions/*/meta.json"))
            }

        at_the_end = _ingest(capsys, *files, corpus_root=tmp_path / "one-write")
        monkeypatch.setattr("atif_cli.ingest.WRITE_EVERY_INPUT_BYTES", 1)
        as_it_goes = _ingest(capsys, *files, corpus_root=tmp_path / "many-writes")
        assert digests(tmp_path / "many-writes") == digests(tmp_path / "one-write")
        assert len(digests(tmp_path / "one-write")) == 2
        for report in (at_the_end, as_it_goes):
            assert report["sessions_written"] == 2
            assert [d["status"] for d in report["documents"]] == ["ingested"] * len(files)
        again = _ingest(capsys, *files, corpus_root=tmp_path / "many-writes")
        assert again["sessions_written"] == 0
        assert {d["status"] for d in again["documents"]} == {"unchanged"}

    def test_ingesting_again_changes_nothing(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], ingest_root: Path
    ) -> None:
        job = _trial(tmp_path)
        _ingest(capsys, job)
        meta = ingest_root / "sessions" / REFERENCE_SESSION / "meta.json"
        before = meta.read_bytes()
        report = _ingest(capsys, job)
        assert report["sessions_written"] == 0
        assert [d["status"] for d in report["documents"]] == ["unchanged"]
        assert meta.read_bytes() == before

    def test_the_events_document_and_a_gzipped_copy_are_the_same_session(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        packed = tmp_path / "session.atif.jsonl.gz"
        packed.write_bytes(gzip.compress(REFERENCE.read_bytes(), mtime=0))
        report = _ingest(capsys, REFERENCE_EVENTS, packed)
        assert [d["format"] for d in report["documents"]] == ["v2_events", "v2_trajectories"]
        assert {tuple(d["sessions"]) for d in report["documents"]} == {(REFERENCE_SESSION,)}
        assert report["refused"] == 0

    def test_a_v1_trajectory_is_upgraded_by_the_sdk(
        self, capsys: pytest.CaptureFixture[str], ingest_root: Path
    ) -> None:
        report = _ingest(capsys, V1 / "embedded-subagent-v1.7" / "input.json")
        (document,) = report["documents"]
        assert document["format"] == "v1_trajectory"
        assert document["schema_version"] == "ATIF-v1.7"
        assert document["status"] == "ingested"
        stored = list((ingest_root / "sessions").iterdir())
        assert len(stored) == len(document["sessions"]) >= 1

    def test_a_session_key_that_cannot_be_a_directory_is_stored_under_a_digest(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], ingest_root: Path
    ) -> None:
        key = "run/2026#retry 1"
        source = tmp_path / "odd.atif.jsonl"
        source.write_text(REFERENCE.read_text().replace(REFERENCE_SESSION, key), encoding="utf-8")
        report = _ingest(capsys, source)
        (name,) = report["documents"][0]["sessions"]
        assert name == directory_name(key)
        assert name.startswith(DIGEST_PREFIX)
        meta = json.loads((ingest_root / "sessions" / name / "meta.json").read_text())
        assert meta["session_key"] == key


class TestWhatIsRead:
    """Which files ``ingest`` reads, and under which bounds."""

    def test_a_zstd_document_is_found_in_a_directory_and_read(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], ingest_root: Path
    ) -> None:
        import zstandard

        job = tmp_path / "job" / "trial-1" / "agent"
        job.mkdir(parents=True)
        packed = job / "trajectory.atif.jsonl.zst"
        packed.write_bytes(zstandard.ZstdCompressor().compress(REFERENCE.read_bytes()))
        files, _ = discover_documents([tmp_path / "job"])
        assert files == [packed]
        report = _ingest(capsys, tmp_path / "job")
        (document,) = report["documents"]
        assert (document["status"], document["format"]) == ("ingested", "v2_trajectories")
        assert document["sessions"] == [REFERENCE_SESSION]

    def test_ingest_reads_the_documents_it_stores(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], ingest_root: Path
    ) -> None:
        """A corpus's own session file goes into another corpus as the same session."""
        _ingest(capsys, REFERENCE)
        stored = ingest_root / "sessions" / REFERENCE_SESSION / "trajectory.atif.jsonl.zst"
        report = _ingest(capsys, stored, corpus_root=tmp_path / "copy")
        assert [d["status"] for d in report["documents"]] == ["ingested"]
        copy = tmp_path / "copy" / "sessions" / REFERENCE_SESSION
        first = json.loads((copy / "meta.json").read_text())["document_sha256"]
        second = json.loads((stored.parent / "meta.json").read_text())["document_sha256"]
        assert first == second

    def test_a_line_over_the_sdks_default_is_refused_unless_the_limits_are_raised(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        lines = REFERENCE.read_text(encoding="utf-8").splitlines()
        records = [json.loads(line) for line in lines]
        step = next(record for record in records if record["type"] == "step")
        step["step"]["content"] = [{"type": "text", "text": "x" * (17 * 1024 * 1024)}]
        big = tmp_path / "big.atif.jsonl"
        big.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
        code, report = _run(capsys, ingest, [big], corpus_root=tmp_path / "default")
        assert code == EXIT_CODES["validation_error"]
        (document,) = report["documents"]
        assert document["status"] == "refused"
        assert "LimitExceededError" in document["reason"]
        assert not (tmp_path / "default" / "sessions").exists()
        raised = _ingest(capsys, big, corpus_root=tmp_path / "raised", raise_limits=True)
        assert [d["status"] for d in raised["documents"]] == ["ingested"]

    def test_a_session_id_as_long_as_a_file_name_is_stored_under_a_digest(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], ingest_root: Path
    ) -> None:
        key = "s" * 250
        source = tmp_path / "long.atif.jsonl"
        source.write_text(REFERENCE.read_text().replace(REFERENCE_SESSION, key), encoding="utf-8")
        report = _ingest(capsys, source)
        (name,) = report["documents"][0]["sessions"]
        assert name.startswith(DIGEST_PREFIX)
        meta = json.loads((ingest_root / "sessions" / name / "meta.json").read_text())
        assert meta["session_key"] == key

    def test_a_session_the_corpus_cannot_store_is_refused_and_the_rest_is_stored(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        ingest_root: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from atif_corpus.application import ingest as corpus_ingest

        real_write = corpus_ingest.write_ingested_session

        def write(layout: Any, session: Any, **kwargs: Any) -> None:
            if session.session_id == REFERENCE_SESSION:
                raise OSError(36, "File name too long")
            real_write(layout, session, **kwargs)

        monkeypatch.setattr(corpus_ingest, "write_ingested_session", write)
        code, report = _run(
            capsys, ingest, [REFERENCE, VALID / "standalone-single" / "input.atif.jsonl"]
        )
        assert code == EXIT_CODES["validation_error"]
        first, second = report["documents"]
        assert (first["status"], first["sessions"]) == ("refused", [])
        assert "could not be stored" in first["reason"]
        assert second["status"] == "ingested"
        assert report["sessions_written"] == 1
        assert len(list((ingest_root / "sessions").iterdir())) == 1
        # What was not stored is not owed to the lake.
        assert (
            REFERENCE_SESSION
            not in json.loads((ingest_root / "sink_pending.json").read_text())["session_ids"]
        )


class TestRefusals:
    def test_no_document_is_a_usage_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        empty = tmp_path / "empty"
        empty.mkdir()
        code, error = run_error(capsys, ingest, [empty])
        assert (code, error["kind"]) == (EXIT_CODES["invalid_input"], "invalid_input")
        code, error = run_error(capsys, ingest, [tmp_path / "absent"])
        assert code == EXIT_CODES["invalid_input"]
        assert "absent" in error["message"]

    def test_a_file_that_is_not_atif_is_refused_and_the_rest_is_stored(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        junk = tmp_path / "notes.txt"
        junk.write_text("not a trajectory\n", encoding="utf-8")
        capsys.readouterr()
        with pytest.raises(SystemExit) as info:
            ingest([junk, REFERENCE], fmt=OutputFormat.JSON)
        assert info.value.code == EXIT_CODES["validation_error"]
        report = json.loads(capsys.readouterr().out)
        assert [d["status"] for d in report["documents"]] == ["refused", "ingested"]
        assert report["documents"][0]["reason"]
        assert report["sessions_written"] == 1

    def test_a_reader_accepts_what_the_strict_validator_rejects(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        """An unknown record type and an unknown meta field: a reader must take both."""
        source = READER / "unknown-record-and-meta-field" / "input.atif.jsonl"
        report = _ingest(capsys, source, corpus_root=tmp_path / "lenient")
        (document,) = report["documents"]
        assert document["status"] == "ingested"
        assert document["findings"].get("ERROR", 0) >= 1
        capsys.readouterr()
        with pytest.raises(SystemExit) as info:
            ingest([source], corpus_root=tmp_path / "strict", strict=True, fmt=OutputFormat.JSON)
        assert info.value.code == EXIT_CODES["validation_error"]
        strict = json.loads(capsys.readouterr().out)
        assert [d["status"] for d in strict["documents"]] == ["refused"]
        assert not (tmp_path / "strict" / "sessions").exists()

    @pytest.mark.parametrize("case", sorted(p.name for p in VALID.iterdir()), ids=lambda name: name)
    def test_every_valid_upstream_document_is_stored_under_strict(
        self, case: str, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        report = _ingest(
            capsys, VALID / case / "input.atif.jsonl", corpus_root=tmp_path / "c", strict=True
        )
        assert report["refused"] == 0
        assert report["documents"][0]["findings"].get("ERROR", 0) == 0

    @pytest.mark.parametrize(
        "case", sorted(p.name for p in INVALID.iterdir()), ids=lambda name: name
    )
    def test_every_invalid_upstream_document_is_refused_under_strict(
        self, case: str, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        capsys.readouterr()
        with pytest.raises(SystemExit) as info:
            ingest(
                [INVALID / case / "input.atif.jsonl"],
                corpus_root=tmp_path / "c",
                strict=True,
                fmt=OutputFormat.JSON,
            )
        assert info.value.code == EXIT_CODES["validation_error"]
        assert json.loads(capsys.readouterr().out)["sessions_written"] == 0


class TestLake:
    def test_an_ingest_beside_a_lake_writes_it(
        self, ingested: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        report = _ingest(capsys, VALID / "multi-trajectory-manifest" / "input.atif.jsonl")
        assert report["lake"]["state"] == "synced"
        assert report["lake"]["sessions"] == 1
        assert report["lake"]["refused"] == []
        rows = run_json(
            capsys,
            query,
            "SELECT session_id, step_count FROM sessions ORDER BY 1",
            corpus_root=ingested,
        )
        assert {row["session_id"]: row["step_count"] for row in rows} == {
            REFERENCE_SESSION: 4,
            "sess-multi": 4,
        }
        report = run_json(capsys, verify)
        assert report["mismatches"] == []

    def test_a_newer_copy_of_a_trajectory_replaces_the_older_one(
        self, ingested: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        newer = tmp_path / "newer.atif.jsonl"
        lines = REFERENCE.read_text(encoding="utf-8").splitlines()
        steps = [i for i, line in enumerate(lines) if json.loads(line)["type"] == "step"]
        del lines[steps[-1]]
        newer.write_text("\n".join(lines) + "\n", encoding="utf-8")
        report = _ingest(capsys, newer)
        assert report["lake"]["state"] == "synced"
        rows = run_json(capsys, query, "SELECT count(*) AS n FROM atif_steps", corpus_root=ingested)
        assert rows == [{"n": 3}]
        rows = run_json(capsys, query, "SELECT count(*) AS n FROM sessions", corpus_root=ingested)
        assert rows == [{"n": 1}]

    def test_no_lake_stores_and_leaves_the_lake_alone(
        self, ingested: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        report = _ingest(capsys, VALID / "standalone-single" / "input.atif.jsonl", lake=False)
        assert report["sessions_written"] == 1
        assert report["lake"] == {"state": "skipped", "pending": 1}
        rows = run_json(capsys, query, "SELECT count(*) AS n FROM sessions", corpus_root=ingested)
        assert rows == [{"n": 1}]


STANDALONE = VALID / "standalone-single" / "input.atif.jsonl"
MULTI = VALID / "multi-trajectory-manifest" / "input.atif.jsonl"


def _lake_sessions(capsys: pytest.CaptureFixture[str], corpus_root: Path) -> list[str]:
    rows = run_json(
        capsys, query, "SELECT session_id FROM sessions ORDER BY 1", corpus_root=corpus_root
    )
    return [row["session_id"] for row in rows]


def _pending(corpus_root: Path) -> list[str]:
    path = corpus_root / "sink_pending.json"
    return list(json.loads(path.read_text())["session_ids"]) if path.is_file() else []


class TestSessionsOwedToTheLake:
    """A session stored without a lake write reaches the lake on the next write, changed or not."""

    def test_a_session_stored_under_no_lake_is_written_by_the_next_ingest_of_the_same_file(
        self, ingested: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _ingest(capsys, STANDALONE, lake=False)
        (owed,) = _pending(ingested)
        assert _lake_sessions(capsys, ingested) == [REFERENCE_SESSION]
        # The same file again: nothing to store, and the session it stored is still owed.
        report = _ingest(capsys, STANDALONE)
        assert [d["status"] for d in report["documents"]] == ["unchanged"]
        assert report["sessions_written"] == 0
        assert report["lake"]["state"] == "synced"
        assert (report["lake"]["sessions"], report["lake"]["pending"]) == (1, 0)
        assert _lake_sessions(capsys, ingested) == sorted([REFERENCE_SESSION, owed])
        assert _pending(ingested) == []
        assert run_json(capsys, verify)["clean"] is True

    def test_an_owed_session_is_written_with_another_files_sessions(
        self, ingested: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _ingest(capsys, STANDALONE, lake=False)
        report = _ingest(capsys, MULTI)
        assert report["sessions_written"] == 1
        assert (report["lake"]["state"], report["lake"]["sessions"]) == ("synced", 2)
        assert len(_lake_sessions(capsys, ingested)) == 3
        assert _pending(ingested) == []

    def test_a_session_stored_before_there_was_a_lake_is_owed_until_a_rebuild_loads_it(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], ingest_root: Path
    ) -> None:
        report = _ingest(capsys, REFERENCE)
        assert (report["lake"]["state"], report["lake"]["pending"]) == ("no_lake", 1)
        assert _pending(ingest_root) == [REFERENCE_SESSION]
        rebuild(fmt=OutputFormat.JSON)
        capsys.readouterr()
        # The rebuild loaded it: nothing is owed, and the next ingest has nothing to do.
        assert _pending(ingest_root) == []
        again = _ingest(capsys, REFERENCE)
        assert again["lake"]["state"] == "nothing_to_sync"
        assert again["lake"]["pending"] == 0

    def test_a_failed_lake_write_leaves_the_sessions_owed_and_the_retry_writes_them(
        self, ingested: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from atif_duck.infrastructure.lake import DuckLakeSessionSink, LakeLockTimeoutError

        real_sync = DuckLakeSessionSink.sync_sessions

        def held(*_args: object, **_kwargs: object) -> None:
            raise LakeLockTimeoutError

        monkeypatch.setattr(DuckLakeSessionSink, "sync_sessions", held)
        code, report = _run(capsys, ingest, [STANDALONE])
        assert code == EXIT_CODES["lake_unavailable"]
        assert (report["lake"]["state"], report["lake"]["pending"]) == ("failed", 1)
        monkeypatch.setattr(DuckLakeSessionSink, "sync_sessions", real_sync)
        # The natural retry: the same command. It stores nothing and writes the owed session.
        code, report = _run(capsys, ingest, [STANDALONE])
        assert code == 0
        assert [d["status"] for d in report["documents"]] == ["unchanged"]
        assert (report["lake"]["state"], report["lake"]["sessions"]) == ("synced", 1)
        assert len(_lake_sessions(capsys, ingested)) == 2
        assert _pending(ingested) == []

    def test_a_listed_session_whose_directory_is_gone_is_not_counted_as_written(
        self, ingested: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from atif_corpus.application.ingest import set_pending_sessions
        from atif_corpus.domain.layout import CorpusLayout

        set_pending_sessions(CorpusLayout(ingested), ["removed-by-hand"])
        report = _ingest(capsys, STANDALONE)
        assert report["sessions_written"] == 1
        assert (report["lake"]["state"], report["lake"]["sessions"]) == ("synced", 1)
        assert _pending(ingested) == []

    def test_a_failed_lake_write_is_the_exit_code_even_beside_a_refused_document(
        self,
        ingested: Path,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Both happened; the one that leaves stored sessions out of the lake is the one reported."""
        from atif_duck.infrastructure.lake import DuckLakeSessionSink, LakeLockTimeoutError

        def held(*_args: object, **_kwargs: object) -> None:
            raise LakeLockTimeoutError

        monkeypatch.setattr(DuckLakeSessionSink, "sync_sessions", held)
        not_atif = tmp_path / "notes.atif.jsonl"
        not_atif.write_text("not a document\n", encoding="utf-8")
        code, report = _run(capsys, ingest, [STANDALONE, not_atif])
        assert code == EXIT_CODES["lake_unavailable"]
        assert report["refused"] == 1
        assert (report["lake"]["state"], report["lake"]["pending"]) == ("failed", 1)

    def test_a_session_the_rebuild_refuses_stays_owed(
        self, ingested: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A rebuild takes off the list what it loaded, and nothing else."""
        from atif_corpus.application.ingest import set_pending_sessions
        from atif_corpus.domain.layout import CorpusLayout

        set_pending_sessions(CorpusLayout(ingested), [REFERENCE_SESSION, "not-loaded"])
        rebuild(fmt=OutputFormat.JSON)
        capsys.readouterr()
        assert _pending(ingested) == ["not-loaded"]

    def test_a_terminal_is_told_how_many_sessions_are_still_owed(
        self, ingested: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        capsys.readouterr()
        ingest([STANDALONE], lake=False, fmt=OutputFormat.TABLE)
        assert "lake: skipped (1 session(s) still owed to the lake)" in capsys.readouterr().out


def _session_file(tmp_path: Path, name: str, session_id: str, *trajectories: str) -> Path:
    """A hand-written ATIF v2 trajectories document: one session, two steps in each trajectory."""
    records: list[dict[str, Any]] = [
        {"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "trajectories"}}
    ]
    for trajectory_id in trajectories:
        envelope = {"session_id": session_id, "trajectory_id": trajectory_id}
        records.append(
            {
                "type": "trajectory",
                **envelope,
                "trajectory": {"agent": {"name": "some-harness", "version": "1.0"}},
            }
        )
        for step_id, (source, text) in enumerate(
            [("user", f"ask of {trajectory_id}"), ("agent", f"answer of {trajectory_id}")], start=1
        ):
            step = {
                "step_id": step_id,
                "source": source,
                "content": [{"type": "text", "text": text}],
                "start_time": f"2026-03-01T10:00:0{step_id}Z",
            }
            records.append({"type": "step", **envelope, "step": step})
    path = tmp_path / name
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    return path


def _store(corpus_root: Path, *files: Path) -> list[str]:
    """One run of the ingest use case over ``files``, with no lake write; the sessions it wrote."""
    _reports, written = ingest_documents(
        list(files),
        corpus_root,
        strict=False,
        materialized_at="2026-03-01T12:00:00Z",
        version="0",
    )
    return written


def _stored_trajectories(corpus_root: Path, session_id: str) -> list[str]:
    import zstandard

    document = corpus_root / "sessions" / session_id / "trajectory.atif.jsonl.zst"
    text = zstandard.ZstdDecompressor().decompress(document.read_bytes()).decode()
    return [
        record["trajectory_id"]
        for record in map(json.loads, filter(None, text.split("\n")))
        if record["type"] == "trajectory"
    ]


def test_the_loader_knows_a_stored_document_by_the_agent_the_writer_gives_it() -> None:
    """The two packages may not import each other: each names the agent, and the names agree."""
    from atif_corpus.application.ingest import INGEST_AGENT
    from atif_duck.infrastructure.lake import DOCUMENT_AGENT

    assert DOCUMENT_AGENT == INGEST_AGENT


class TestTwoRunsIntoOneCorpus:
    """Two runs that store documents in one corpus each keep what the other stored and left owed."""

    @staticmethod
    def _second_run_while_the_first_reads(
        monkeypatch: pytest.MonkeyPatch, last_file: Path, corpus_root: Path, *files: Path
    ) -> None:
        """Run a second ingest of ``files`` at the moment the first run opens ``last_file``."""
        from atif_duck.infrastructure import atif_documents

        real_read = atif_documents.read_document_bytes
        started: list[Path] = []

        def read(path: Path, **kwargs: Any) -> bytes:
            if path == last_file and not started:
                started.append(path)
                assert _store(corpus_root, *files) != []
            return real_read(path, **kwargs)

        monkeypatch.setattr(atif_documents, "read_document_bytes", read)

    def test_a_session_another_run_stored_meanwhile_stays_owed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        corpus = tmp_path / "ingest"
        first = _session_file(tmp_path, "first.atif.jsonl", "session-y", "root")
        last = _session_file(tmp_path, "last.atif.jsonl", "session-z", "root")
        other = _session_file(tmp_path, "other.atif.jsonl", "session-x", "root")
        self._second_run_while_the_first_reads(monkeypatch, last, corpus, other)
        assert _store(corpus, first, last) == ["session-y", "session-z"]
        assert sorted(_pending(corpus)) == ["session-x", "session-y", "session-z"]

    def test_two_runs_that_each_bring_a_trajectory_of_one_session_keep_both(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        corpus = tmp_path / "ingest"
        root = _session_file(tmp_path, "root.atif.jsonl", "session-s", "root")
        last = _session_file(tmp_path, "last.atif.jsonl", "session-z", "root")
        branch = _session_file(tmp_path, "branch.atif.jsonl", "session-s", "branch")
        self._second_run_while_the_first_reads(monkeypatch, last, corpus, branch)
        _store(corpus, root, last)
        assert sorted(_stored_trajectories(corpus, "session-s")) == ["branch", "root"]

    def test_a_stored_document_that_cannot_be_read_back_refuses_its_session(
        self, tmp_path: Path
    ) -> None:
        """A newer copy is not merged into a document cut short, and the run carries on."""
        corpus = tmp_path / "ingest"
        older = _session_file(tmp_path, "older.atif.jsonl", "session-y", "root")
        newer = _session_file(tmp_path, "newer.atif.jsonl", "session-y", "root", "branch")
        other = _session_file(tmp_path, "other.atif.jsonl", "session-x", "root")
        _store(corpus, older)
        stored = corpus / "sessions" / "session-y" / "trajectory.atif.jsonl.zst"
        stored.write_bytes(stored.read_bytes()[:-8])
        reports, written = ingest_documents(
            [newer, other],
            corpus,
            strict=False,
            materialized_at="2026-03-01T12:00:00Z",
            version="0",
        )
        assert written == ["session-x"]
        assert [report.status for report in reports] == ["refused", "ingested"]
        assert "its stored document could not be read" in str(reports[0].reason)
        assert "an incomplete zstd frame" in str(reports[0].reason)

    def test_a_session_whose_text_holds_a_unicode_line_separator_is_merged_into(
        self, tmp_path: Path
    ) -> None:
        """The stored document is read back record by record, and a record ends at a line feed."""
        corpus = tmp_path / "ingest"
        older = _session_file(tmp_path, "older.atif.jsonl", "session-y", "root")
        newer = _session_file(tmp_path, "newer.atif.jsonl", "session-y", "root", "branch")
        for path in (older, newer):
            text = path.read_text(encoding="utf-8").replace("ask of root", "ask\u2028of\u0085root")
            assert "\u2028" in text
            path.write_text(text, encoding="utf-8")
        assert _store(corpus, older) == ["session-y"]
        assert _store(corpus, newer) == ["session-y"]
        assert sorted(_stored_trajectories(corpus, "session-y")) == ["branch", "root"]

    def test_a_write_waits_for_the_run_that_holds_the_corpus(self, tmp_path: Path) -> None:
        import threading

        from atif_corpus.application.ingest import ingest_lock
        from atif_corpus.domain.layout import CorpusLayout

        corpus = tmp_path / "ingest"
        document = _session_file(tmp_path, "one.atif.jsonl", "session-y", "root")
        finished = threading.Event()

        def run() -> None:
            _store(corpus, document)
            finished.set()

        writer = threading.Thread(target=run)
        with ingest_lock(CorpusLayout(corpus)):
            writer.start()
            assert not finished.wait(0.5)
            assert not (corpus / "sessions").exists()
        writer.join(60)
        assert finished.is_set()
        assert _pending(corpus) == ["session-y"]

    def test_a_session_stored_again_during_the_lake_write_stays_owed(
        self,
        ingested: Path,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The lake write loaded the older document, so the newer one is still owed."""
        from atif_duck.infrastructure.lake import DuckLakeSessionSink

        older = _session_file(tmp_path, "older.atif.jsonl", "session-y", "root")
        newer = _session_file(tmp_path, "newer.atif.jsonl", "session-y", "root", "branch")
        real_sync = DuckLakeSessionSink.sync_sessions

        def sync_then_store(self: Any, **kwargs: Any) -> None:
            real_sync(self, **kwargs)
            assert _store(ingested, newer) == ["session-y"]

        monkeypatch.setattr(DuckLakeSessionSink, "sync_sessions", sync_then_store)
        report = _ingest(capsys, older)
        assert (report["lake"]["state"], report["lake"]["pending"]) == ("synced", 1)
        assert _pending(ingested) == ["session-y"]
        monkeypatch.setattr(DuckLakeSessionSink, "sync_sessions", real_sync)
        report = _ingest(capsys, newer)
        assert [d["status"] for d in report["documents"]] == ["unchanged"]
        assert (report["lake"]["state"], report["lake"]["pending"]) == ("synced", 0)
        rows = run_json(
            capsys,
            query,
            "SELECT count(*) AS n FROM atif_trajectories WHERE session_id = 'session-y'",
            corpus_root=ingested,
        )
        assert rows == [{"n": 2}]

    def test_a_session_stored_again_during_a_rebuild_stays_owed(
        self,
        ingest_root: Path,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from atif_cli import lake as lake_cli

        older = _session_file(tmp_path, "older.atif.jsonl", "session-y", "root")
        newer = _session_file(tmp_path, "newer.atif.jsonl", "session-y", "root", "branch")
        _ingest(capsys, older)
        assert _pending(ingest_root) == ["session-y"]
        real_settle = lake_cli._settle_ingest_corpora

        def store_then_settle(*args: Any) -> None:
            assert _store(ingest_root, newer) == ["session-y"]
            real_settle(*args)

        monkeypatch.setattr(lake_cli, "_settle_ingest_corpora", store_then_settle)
        rebuild(fmt=OutputFormat.JSON)
        capsys.readouterr()
        assert _pending(ingest_root) == ["session-y"]


#: Upstream's reader conformance inputs: documents a reader must accept.
READER_INPUTS = sorted(READER.glob("*/input.*"))
#: The four that are events streams with no ``trajectory.agent`` patch. The
#: SDK consolidates each into a trajectory with no agent, which its own
#: trajectories reader does not read back.
AGENTLESS_STREAMS = {
    "headerless-events",
    "protojson-ints",
    "repeated-meta",
    "truncated-final-line",
}


def _run(capsys: pytest.CaptureFixture[str], command: Any, *args: Any, **kwargs: Any) -> Any:
    """Run a command with ``--format json``; return ``(exit code, parsed stdout)``."""
    capsys.readouterr()
    code = 0
    try:
        command(*args, fmt=OutputFormat.JSON, **kwargs)
    except SystemExit as exc:
        code = int(exc.code or 0)
    return code, json.loads(capsys.readouterr().out)


class TestWhatTheLoaderCannotLoad:
    """Nothing is stored that the lake's loader refuses, and nothing refused stops a load."""

    def test_the_reader_cases_are_all_five_of_upstreams(self) -> None:
        assert {path.parent.name for path in READER_INPUTS} == {
            *AGENTLESS_STREAMS,
            "unknown-record-and-meta-field",
        }

    @pytest.mark.parametrize("source", READER_INPUTS, ids=lambda path: path.parent.name)
    def test_a_reader_case_is_loaded_or_refused_and_the_lake_still_rebuilds(
        self, ingested: Path, source: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, report = _run(capsys, ingest, [source])
        (document,) = report["documents"]
        stored = sorted(path.name for path in (ingested / "sessions").iterdir())
        if source.parent.name in AGENTLESS_STREAMS:
            # No agent is invented for the stream: the file is refused, and says why.
            assert code == EXIT_CODES["validation_error"]
            assert document["status"] == "refused"
            assert document["sessions"] == []
            assert "has no agent" in document["reason"]
            assert "carried no `trajectory.agent`" in document["reason"]
            assert report["sessions_written"] == 0
            assert stored == [REFERENCE_SESSION]
        else:
            assert code == 0
            assert document["status"] == "ingested"
            assert report["lake"]["state"] == "synced"
            assert report["lake"]["refused"] == []
            assert len(stored) == 2
        # The same command again says the same thing: a refusal is not forgotten.
        again_code, again = _run(capsys, ingest, [source])
        assert again_code == code
        assert again["documents"][0]["status"] == (
            "refused" if source.parent.name in AGENTLESS_STREAMS else "unchanged"
        )
        # And the corpus still rebuilds whole and verifies.
        rebuilt_code, rebuilt = _run(capsys, rebuild)
        assert (rebuilt_code, rebuilt["refused"]) == (0, 0)
        assert rebuilt["corpora"][0]["sessions"] == len(stored)
        verify_code, verified = _run(capsys, verify)
        assert (verify_code, verified["clean"]) == (0, True)

    def test_a_trajectory_with_no_agent_is_refused_whatever_else_the_file_holds(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], ingest_root: Path
    ) -> None:
        """Two files: one stream with no agent, one good document. The good one is stored."""
        code, report = _run(
            capsys, ingest, [READER / "headerless-events" / "input.atif-e.jsonl", REFERENCE]
        )
        assert code == EXIT_CODES["validation_error"]
        assert [d["status"] for d in report["documents"]] == ["refused", "ingested"]
        assert [p.name for p in (ingest_root / "sessions").iterdir()] == [REFERENCE_SESSION]

    def _store_what_an_earlier_version_stored(self, ingest_root: Path) -> str:
        """Put a session in the corpus whose document the loader refuses; return its id."""
        session_id = "stored-before-the-check"
        directory = ingest_root / "sessions" / session_id
        directory.mkdir(parents=True)
        records = [
            {
                "type": "meta",
                "meta": {"schema_version": "ATIF-v2.0", "document_type": "trajectories"},
            },
            {
                "type": "trajectory",
                "trajectory_id": session_id,
                "trajectory": {"status": "completed"},
            },
        ]
        (directory / "trajectory.atif.jsonl").write_text(
            "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8"
        )
        (directory / "meta.json").write_text(
            json.dumps({"session_id": session_id, "agent": "atif"}), encoding="utf-8"
        )
        return session_id

    def test_a_rebuild_leaves_a_refused_session_out_and_exits_65(
        self, ingested: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        refused = self._store_what_an_earlier_version_stored(ingested)
        code, report = _run(capsys, rebuild)
        assert code == EXIT_CODES["sessions_refused"]
        assert report["refused"] == 1
        (entry,) = report["refused_sessions"]
        assert (entry["corpus"], entry["session_id"]) == (INGEST_CORPUS_NAME, refused)
        assert "not an ATIF document the SDK can read" in entry["reason"]
        assert report["corpora"] == [
            {"corpus": INGEST_CORPUS_NAME, "agent": "atif", "sessions": 1, "refused": 1}
        ]
        # The lake is in place and holds the session that loads.
        rows = run_json(capsys, query, "SELECT session_id FROM sessions", corpus_root=ingested)
        assert rows == [{"session_id": REFERENCE_SESSION}]
        # verify does not call a lake that lacks a session clean.
        verify_code, verified = _run(capsys, verify)
        assert verify_code == EXIT_CODES["lake_mismatch"]
        assert verified["clean"] is False
        assert verified["mismatched_sessions"] == 1
        assert [entry["session_id"] for entry in verified["refused_sessions"]] == [refused]

    def test_a_terminal_reads_the_refused_sessions_on_standard_error(
        self, ingested: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        refused = self._store_what_an_earlier_version_stored(ingested)
        for command in (rebuild, verify):
            capsys.readouterr()
            with pytest.raises(SystemExit):
                command(fmt=OutputFormat.TABLE)
            captured = capsys.readouterr()
            assert f"REFUSED {INGEST_CORPUS_NAME}/{refused}: " in captured.err
            assert refused not in captured.out

    def test_an_ingest_beside_a_refused_session_syncs_its_own_and_says_so(
        self, ingested: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A sync that meets a session it cannot load reports it and exits 65, with the rest written."""
        refused = self._store_what_an_earlier_version_stored(ingested)
        # A stale lake makes the next write a rebuild, which meets every session.
        from atif_duck.domain import lake as lake_domain

        original = lake_domain.LAKE_SCHEMA_VERSION
        lake_domain.LAKE_SCHEMA_VERSION = original + 1
        try:
            code, report = _run(
                capsys, ingest, [VALID / "multi-trajectory-manifest" / "input.atif.jsonl"]
            )
        finally:
            lake_domain.LAKE_SCHEMA_VERSION = original
        assert code == EXIT_CODES["sessions_refused"]
        assert report["lake"]["state"] == "synced"
        assert report["lake"]["sessions"] == 1
        assert [entry["session_id"] for entry in report["lake"]["refused"]] == [refused]

    @pytest.mark.parametrize(
        "error",
        ["DocumentRefusedError", "SpineDocumentError", "ValueError", "LakeError", "OSError"],
    )
    def test_a_lake_write_that_raises_is_exit_78_and_never_a_traceback(
        self,
        ingested: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        error: str,
    ) -> None:
        from atif_duck.domain.spine_rows import SpineDocumentError
        from atif_duck.infrastructure.atif_documents import DocumentRefusedError
        from atif_duck.infrastructure.lake import DuckLakeSessionSink, LakeError

        raised = {
            "DocumentRefusedError": DocumentRefusedError,
            "SpineDocumentError": SpineDocumentError,
            "ValueError": ValueError,
            "LakeError": LakeError,
            "OSError": OSError,
        }[error]

        def fail(*_args: object, **_kwargs: object) -> None:
            raise raised(error)

        monkeypatch.setattr(DuckLakeSessionSink, "sync_sessions", fail)
        code, report = _run(
            capsys, ingest, [VALID / "multi-trajectory-manifest" / "input.atif.jsonl"]
        )
        assert code == EXIT_CODES["lake_unavailable"]
        assert report["sessions_written"] == 1
        assert report["lake"]["state"] == "failed"
        assert report["lake"]["error"].startswith(error)
        assert "lake rebuild" in report["lake"]["hint"]


class TestAgentCommands:
    """The commands an agent reads history with return, over an ingested session, the shapes they always did."""

    def test_sessions_lists_it(self, ingested: Path, capsys: pytest.CaptureFixture[str]) -> None:
        page = run_json(capsys, sessions, corpus_root=ingested, since="all")
        (line,) = page["sessions"]
        assert line["session_id"] == REFERENCE_SESSION
        assert line["ref"].startswith(f"atif://{INGEST_CORPUS_NAME}/{REFERENCE_SESSION}#")

    def test_sessions_lines_have_the_keys_a_converted_sessions_line_has(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], bare_corpus: Path
    ) -> None:
        converted = run_json(capsys, sessions, corpus_root=bare_corpus, since="all")
        _ingest(capsys, _trial(tmp_path))
        rebuild(fmt=OutputFormat.JSON)
        capsys.readouterr()
        ingested_page = run_json(
            capsys, sessions, corpus_root=default_ingest_corpus_root(), since="all"
        )
        assert set(ingested_page) == set(converted)
        assert set(ingested_page["sessions"][0]) == set(converted["sessions"][0])

    def test_read_prints_its_steps_calls_and_results(
        self, ingested: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        window = run_json(capsys, read, REFERENCE_SESSION, corpus_root=ingested)
        assert [step["step_id"] for step in window["steps"]] == [1, 2, 3, 4]
        calls = [call for step in window["steps"] for call in step["tool_calls"]]
        results = [result for step in window["steps"] for result in step["tool_results"]]
        assert len(calls) == len(results) == 1
        assert calls[0]["tool_use_id"] == results[0]["tool_use_id"]
        assert window["ref"].startswith(f"atif://{INGEST_CORPUS_NAME}/{REFERENCE_SESSION}#")

    def test_find_finds_its_text(self, ingested: Path, capsys: pytest.CaptureFixture[str]) -> None:
        first = run_json(capsys, read, REFERENCE_SESSION, corpus_root=ingested)["steps"][0]
        message = str(first["message"])
        word = max(message.split(), key=len).strip(".,!?")
        found = run_json(capsys, find, word, corpus_root=ingested, since="all")
        assert found["hits"]
        assert {hit["session_id"] for hit in found["hits"]} == {REFERENCE_SESSION}
        assert found["hits"][0]["ref"].startswith(f"atif://{INGEST_CORPUS_NAME}/")

    def test_search_ranks_its_text(
        self, ingested: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        first = run_json(capsys, read, REFERENCE_SESSION, corpus_root=ingested)["steps"][0]
        word = max(str(first["message"]).split(), key=len).strip(".,!?")
        answer = run_json(capsys, search, word, corpus_root=ingested)
        assert list(answer) == ["query", "ranking", "more", "hits"]
        assert answer["query"]["mode"] == "lexical"
        assert {hit["session_id"] for hit in answer["hits"]} == {REFERENCE_SESSION}
        assert list(answer["hits"][0]) == [*HIT_COLUMNS, "ref"]
        assert answer["hits"][0]["ref"].startswith(f"atif://{INGEST_CORPUS_NAME}/")

    def test_describe_and_query_read_the_views_and_the_spine(
        self, ingested: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        steps = run_json(capsys, describe, "steps", corpus_root=ingested)
        assert steps["row_count"] == 4
        spine = run_json(capsys, describe, "atif_actions", corpus_root=ingested)
        assert spine["row_count"] == 1
        assert spine["requires"] == "lake"
        assert "canonical" in {column["column"] for column in spine["columns"]}
        rows = run_json(
            capsys,
            query,
            "SELECT c.tool_name, r.is_error FROM tool_calls c JOIN tool_results r USING (tool_use_id)",
            corpus_root=ingested,
        )
        assert len(rows) == 1
        extensions = run_json(
            capsys,
            query,
            "SELECT namespace FROM atif_extensions ORDER BY extension_index NULLS LAST",
            corpus_root=ingested,
        )
        # The document's one extension record, then what its meta record carried.
        assert len(extensions) == 2
        assert extensions[1] == {"namespace": "io.github.laithalsaadoon.atif-sql.meta"}

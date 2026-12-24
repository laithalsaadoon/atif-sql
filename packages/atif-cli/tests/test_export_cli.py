# SPDX-License-Identifier: Apache-2.0

"""``atif-sql export`` and ``convert --to``: one session as an ATIF document, in the form asked for.

Everything goes through the REAL converter and the REAL ``materialize`` pass
into a tmp corpus. ``export`` reads that corpus and writes nothing to it.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest
from cli_fixtures import read_artifact_bytes, to_legacy_layout, write_synthetic_session

from atif_cli.app import convert, materialize
from atif_cli.errors import EXIT_CODES
from atif_cli.export import ExportForm, export
from atif_cli.output import OutputFormat
from atif_converter.domain.schema_version import CONVERTER_SCHEMA_VERSION
from atif_converter.infrastructure.atif_sdk import consolidate_events, strict_findings
from atif_corpus.infrastructure.source_archive import META_SOURCE_ARCHIVE_KEY

SESSION_A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
SESSION_B = "abbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"


@pytest.fixture
def source_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for var in ("ATIF_SQL_CORPUS_ROOT", "ATIF_SQL_AGENT"):
        monkeypatch.delenv(var, raising=False)
    root = tmp_path / "projects"
    write_synthetic_session(root, SESSION_A)
    write_synthetic_session(root, SESSION_B)
    return root


@pytest.fixture
def corpus(source_root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Path:
    root = tmp_path / "corpus"
    materialize(source_root=source_root, corpus_root=root, lake=False, fmt=OutputFormat.JSON)
    capsys.readouterr()
    return root


def _stored(corpus: Path, session_id: str) -> bytes:
    return read_artifact_bytes(corpus / "sessions" / session_id / "trajectory.atif.jsonl.zst")


def _records(text: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _exit_code(capsys: pytest.CaptureFixture[str], *args: Any, **kwargs: Any) -> tuple[int, str]:
    with pytest.raises(SystemExit) as info:
        export(*args, fmt=OutputFormat.JSON, **kwargs)
    return int(info.value.code or 0), capsys.readouterr().err


class TestExport:
    def test_the_default_form_is_the_stored_document_byte_for_byte(
        self, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        export(SESSION_A, corpus_root=corpus)
        out = capsys.readouterr()
        assert out.out.encode("utf-8") == _stored(corpus, SESSION_A)
        assert out.err == ""
        assert strict_findings(out.out.encode("utf-8")) == ()

    def test_a_unique_prefix_names_the_session(
        self, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        export("aa", corpus_root=corpus)
        assert capsys.readouterr().out.encode("utf-8") == _stored(corpus, SESSION_A)

    def test_a_prefix_two_sessions_share_and_a_name_none_has_are_refused(
        self, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, err = _exit_code(capsys, "a", corpus_root=corpus)
        assert code == EXIT_CODES["ambiguous_session"]
        assert SESSION_A in err
        assert SESSION_B in err
        code, err = _exit_code(capsys, "zzz", corpus_root=corpus)
        assert code == EXIT_CODES["session_not_found"]
        assert "session_not_found" in err

    def test_output_writes_the_file_and_nothing_to_stdout(
        self, corpus: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        target = tmp_path / "out" / "session.atif.jsonl"
        export(SESSION_A, corpus_root=corpus, output=target)
        assert capsys.readouterr().out == ""
        assert target.read_bytes() == _stored(corpus, SESSION_A)

    def test_the_events_document_is_made_again_from_the_source_archive(
        self, corpus: Path, source_root: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        shutil.rmtree(source_root)
        export(SESSION_A, corpus_root=corpus, to=ExportForm.ATIF_EVENTS)
        events = capsys.readouterr().out
        first = _records(events)[0]
        assert first["meta"]["document_type"] == "events"
        # Consolidated, it is the document the corpus stores: same steps, same actions.
        records, _noted = consolidate_events(events.encode("utf-8"))
        stored = _records(_stored(corpus, SESSION_A).decode("utf-8"))
        assert [r["step"]["step_id"] for r in records if r["type"] == "step"] == [
            r["step"]["step_id"] for r in stored if r["type"] == "step"
        ]
        assert not (corpus / "sessions" / SESSION_A / "trajectory.atif-e.jsonl").exists()

    def test_events_for_a_session_the_installed_converter_stored_say_nothing(
        self, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        export(SESSION_A, corpus_root=corpus, to=ExportForm.ATIF_EVENTS)
        assert capsys.readouterr().err == ""

    def test_events_for_a_session_another_converter_schema_stored_say_so(
        self, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """They are made by the installed converter, so they are not the stored document's."""
        meta_path = corpus / "sessions" / SESSION_A / "meta.json"
        meta = json.loads(meta_path.read_text())
        earlier = CONVERTER_SCHEMA_VERSION - 1
        meta["converter_schema"] = earlier
        meta_path.write_text(json.dumps(meta) + "\n")
        export(SESSION_A, corpus_root=corpus, to=ExportForm.ATIF_EVENTS)
        out = capsys.readouterr()
        assert _records(out.out)[0]["meta"]["document_type"] == "events"
        assert out.err == (
            f"note: session {SESSION_A} was stored by converter schema {earlier}, and these "
            f"events are made by schema {CONVERTER_SCHEMA_VERSION} from its source archive: "
            "they are the events of what `atif-sql materialize` would store now, not the ones "
            "the stored document was consolidated from\n"
        )

    def test_a_session_whose_meta_names_no_source_archive_has_no_events_document(
        self, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A session stored before sources were archived: its ``meta.json`` names no archive."""
        session_dir = corpus / "sessions" / SESSION_A
        meta_path = session_dir / "meta.json"
        meta = json.loads(meta_path.read_text())
        del meta[META_SOURCE_ARCHIVE_KEY]
        meta_path.write_text(json.dumps(meta) + "\n")
        shutil.rmtree(session_dir / "source")
        code, err = _exit_code(capsys, SESSION_A, corpus_root=corpus, to=ExportForm.ATIF_EVENTS)
        assert code == EXIT_CODES["validation_error"]
        assert "source archive" in err
        assert "convert" in err

    def test_a_session_whose_source_archive_is_gone_has_no_events_document(
        self, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``meta.json`` still names the archive and its files are not there."""
        session_dir = corpus / "sessions" / SESSION_A
        shutil.rmtree(session_dir / "source")
        code, err = _exit_code(capsys, SESSION_A, corpus_root=corpus, to=ExportForm.ATIF_EVENTS)
        assert code == EXIT_CODES["validation_error"]
        assert "source archive" in err
        assert "convert" in err
        # The stored document is still there to export.
        export(SESSION_A, corpus_root=corpus)
        assert capsys.readouterr().out.encode("utf-8") == _stored(corpus, SESSION_A)

    def test_atif_v1_is_one_trajectory_the_sdk_wrote(
        self, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        export(SESSION_A, corpus_root=corpus, to=ExportForm.ATIF_V1)
        out = capsys.readouterr()
        (trajectory,) = _records(out.out)
        assert trajectory["schema_version"].startswith("ATIF-v1.")
        stored = _records(_stored(corpus, SESSION_A).decode("utf-8"))
        own = [r for r in stored if r["type"] == "step" and r["trajectory_id"] == SESSION_A]
        assert len(trajectory["steps"]) == len(own)

    def test_atif_v1_names_each_kind_of_loss_with_its_count(
        self, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        export(SESSION_A, corpus_root=corpus, to=ExportForm.ATIF_V1)
        header, *losses, kept = capsys.readouterr().err.splitlines()
        assert header.startswith("atif-v1 has no place for")
        assert kept == "kept in each tool result's `extra`: is_error, exit_code, interrupted"
        # One line per kind of loss: where it was, what it was, how many times.
        assert "  actions: Dropped v2-only fields on Action (1)" in losses
        assert (
            "  actions.canonical: Dropped v2 canonical action overlay (type='shell_command') "
            "on Action (1)"
        ) in losses
        assert (
            "  environments: Dropped 1 v2 Trajectory.environments entry(ies) during v1 downgrade (1)"
            in losses
        )
        assert (
            "  event_ids: Dropped the ids of the source records a step or an action was made "
            "from (4)"
        ) in losses
        assert len(losses) == len(set(losses))
        assert not [line for line in losses if SESSION_A[:8] in line]

    def test_atif_v1_says_which_call_failed(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A reader of the v1 trajectory must not see a failed call as one that worked."""
        source = tmp_path / "failing-projects"
        main = write_synthetic_session(source, SESSION_A)
        written = main.stat()
        records = [json.loads(line) for line in main.read_text().splitlines()]
        result = records[2]
        result["toolUseResult"]["interrupted"] = True
        block = result["message"]["content"][0]
        block["is_error"] = True
        block["content"] = "Exit code 2\nmake: *** [all] Error 2"
        main.write_text("\n".join(json.dumps(record) for record in records) + "\n")
        # Keep the transcript as old as it was written: a fresh one is still live.
        os.utime(main, ns=(written.st_atime_ns, written.st_mtime_ns))
        failing = tmp_path / "failing-corpus"
        materialize(source_root=source, corpus_root=failing, lake=False, fmt=OutputFormat.JSON)
        capsys.readouterr()

        export(SESSION_A, corpus_root=failing, to=ExportForm.ATIF_V1)
        (trajectory,) = _records(capsys.readouterr().out)
        (answered,) = [
            result
            for step in trajectory["steps"]
            for result in (step.get("observation") or {}).get("results", [])
        ]
        assert answered["source_call_id"] == f"toolu_{SESSION_A[:8]}"
        assert answered["extra"] == {"is_error": True, "exit_code": 2, "interrupted": True}

    def test_a_session_stored_as_atif_v1_is_upgraded_or_printed_as_it_is(
        self, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        legacy = to_legacy_layout(corpus, SESSION_A, parquet=False)
        export(SESSION_A, corpus_root=corpus, to=ExportForm.ATIF_V1)
        assert capsys.readouterr().out.encode("utf-8") == (legacy / "trajectory.json").read_bytes()
        export(SESSION_A, corpus_root=corpus)
        upgraded = capsys.readouterr().out
        assert _records(upgraded)[0]["meta"]["document_type"] == "trajectories"
        assert any(record["type"] == "step" for record in _records(upgraded))

    @pytest.mark.parametrize("form", [ExportForm.ATIF, ExportForm.ATIF_V1])
    def test_a_stored_document_cut_short_is_refused_and_nothing_is_printed(
        self, corpus: Path, capsys: pytest.CaptureFixture[str], form: ExportForm
    ) -> None:
        """A zstd file that ends inside its frame names its session, with exit 65.

        The two forms that read the stored document; the events document is
        made from the source archive.
        """
        stored = corpus / "sessions" / SESSION_A / "trajectory.atif.jsonl.zst"
        whole = stored.read_bytes()
        stored.chmod(0o644)
        stored.write_bytes(whole[: len(whole) // 2])
        with pytest.raises(SystemExit) as info:
            export(SESSION_A, corpus_root=corpus, to=form, fmt=OutputFormat.JSON)
        captured = capsys.readouterr()
        assert info.value.code == EXIT_CODES["sessions_refused"] == 65
        assert captured.out == ""
        assert SESSION_A in captured.err
        assert "trajectory.atif.jsonl.zst" in captured.err

    def test_the_corpus_is_not_written(
        self, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        def tree() -> dict[str, int]:
            return {
                str(path.relative_to(corpus)): path.stat().st_mtime_ns
                for path in sorted(corpus.rglob("*"))
                if path.is_file()
            }

        before = tree()
        for form in ExportForm:
            export(SESSION_A, corpus_root=corpus, to=form)
        capsys.readouterr()
        assert tree() == before


class TestConvertTo:
    def test_convert_prints_the_document_the_corpus_stores_and_nothing_else(
        self, corpus: Path, source_root: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        session = next(source_root.rglob(f"{SESSION_A}.jsonl"))
        convert(session)
        out = capsys.readouterr().out
        assert out.encode("utf-8") == _stored(corpus, SESSION_A)

    def test_convert_to_events_is_what_export_makes_from_the_archive(
        self, corpus: Path, source_root: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        session = next(source_root.rglob(f"{SESSION_A}.jsonl"))
        convert(session, to=ExportForm.ATIF_EVENTS)
        converted = capsys.readouterr().out
        export(SESSION_A, corpus_root=corpus, to=ExportForm.ATIF_EVENTS)
        assert capsys.readouterr().out == converted

    def test_convert_to_atif_v1_is_one_json_object(
        self, source_root: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        session = next(source_root.rglob(f"{SESSION_A}.jsonl"))
        convert(session, to=ExportForm.ATIF_V1)
        (trajectory,) = _records(capsys.readouterr().out)
        assert trajectory["schema_version"].startswith("ATIF-v1.")

    def test_trajectory_out_writes_the_document_and_reports_on_stdout(
        self, source_root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        session = next(source_root.rglob(f"{SESSION_A}.jsonl"))
        target = tmp_path / "out" / "trajectory.atif.jsonl"
        convert(session, trajectory_out=target)
        out = capsys.readouterr().out
        assert _records(target.read_text())[0]["type"] == "meta"
        assert (target.parent / "edges.jsonl").is_file()
        report = json.loads(out[out.index("{") :])
        assert report["validation_errors"] == []
        assert report["loss_report"]["records_total"] > 0

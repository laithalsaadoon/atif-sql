# SPDX-License-Identifier: Apache-2.0

"""The two converters as adapters of the official ``atif`` SDK, run through the SDK.

Held here, on every hand-built session of both agents: what
``atif convert --from atif-sql-<agent> <session> -o <file>`` writes is the
trajectories document the use case returns, the one the corpus stores, byte
for byte; a session the converter refuses is one line on standard error and
exit code 1 from the SDK's command line, with nothing written; and the paths
on which the SDK re-serializes the document still carry its records, the
subagents of a Claude Code session included.
"""

from __future__ import annotations

import ast
import json
from importlib import metadata
from pathlib import Path
from typing import Any

import pytest
from v2_claude_code_fixtures import FIXTURES, SESSION_ID, Session
from v2_codex_fixtures import ROLLOUTS, write_rollout

from atif_converter.application import atif_adapters
from atif_converter.application.atif_adapters import (
    ClaudeCodeSessionAdapter,
    CodexRolloutAdapter,
)
from atif_converter.application.emit_claude_code import emit_claude_code_v2
from atif_converter.application.emit_codex import emit_codex_v2
from atif_converter.application.v2_conversion import V2Conversion
from atif_converter.domain.v2 import ADAPTER_CLAUDE_CODE, ADAPTER_CODEX
from atif_converter.infrastructure.atif_sdk import (
    SEVERITY_ERROR,
    SEVERITY_WARNING,
    SdkFinding,
)

_SRC = Path(atif_adapters.__file__).resolve().parents[1]


def _records(document: bytes) -> list[dict[str, Any]]:
    return [json.loads(line) for line in document.splitlines() if line.strip()]


def _atif(*arguments: str) -> int:
    """The SDK's command line, in this process."""
    from atif import cli

    return cli.main(list(arguments))


class TestTheAdapterWritesTheStoredDocument:
    @pytest.mark.parametrize("name", sorted(FIXTURES))
    def test_a_claude_code_session(self, name: str, tmp_path: Path) -> None:
        from atif import adapters

        main = FIXTURES[name]().write(tmp_path / "source")
        destination = tmp_path / "out.atif.jsonl"
        result = adapters.convert(main, destination, from_format=ADAPTER_CLAUDE_CODE)
        stored, _report = emit_claude_code_v2(main)
        assert destination.read_bytes() == stored.trajectories_document
        assert result.to_format == "atif@2.0"
        assert result.records_written == len(_records(stored.trajectories_document))

    @pytest.mark.parametrize("name", sorted(ROLLOUTS))
    def test_a_codex_rollout(self, name: str, tmp_path: Path) -> None:
        from atif import adapters

        rollout = write_rollout(tmp_path / "source", ROLLOUTS[name]())
        destination = tmp_path / "out.atif.jsonl"
        adapters.convert(rollout, destination, from_format=ADAPTER_CODEX)
        stored, _report = emit_codex_v2(rollout)
        assert destination.read_bytes() == stored.trajectories_document

    def test_the_sdks_command_line_writes_it_to_the_output_file(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        main = FIXTURES["approval_and_rejection"]().write(tmp_path / "source")
        destination = tmp_path / "out.atif.jsonl"
        code = _atif("convert", "--from", ADAPTER_CLAUDE_CODE, "-o", str(destination), str(main))
        assert code == 0
        assert capsys.readouterr().err == ""
        stored, _report = emit_claude_code_v2(main)
        assert destination.read_bytes() == stored.trajectories_document
        overlays = [
            action.get("canonical", {}).get("type")
            for record in _records(destination.read_bytes())
            if record["type"] == "step"
            for action in record["step"].get("actions", [])
        ]
        assert overlays
        assert None not in overlays
        assert "create_time" in _records(destination.read_bytes())[0]["meta"]

    def test_standard_output_carries_the_same_records_subagents_included(
        self, tmp_path: Path, capsysbinary: pytest.CaptureFixture[bytes]
    ) -> None:
        """With no output file the SDK hands the adapter a copy of the one transcript."""
        main = FIXTURES["subagent_with_sidecar"]().write(tmp_path / "source")
        code = _atif("convert", "--from", ADAPTER_CLAUDE_CODE, str(main))
        assert code == 0
        stored, _report = emit_claude_code_v2(main)
        written = _records(capsysbinary.readouterr().out)
        assert written == _records(stored.trajectories_document)
        assert {
            record["trajectory_id"] for record in written if record["type"] == "trajectory"
        } == {
            SESSION_ID,
            f"{SESSION_ID}#sub-aaa",
        }


class TestAFailureIsOneLine:
    def test_a_session_with_nothing_to_convert(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        session = Session(main=[{"type": "mode", "mode": "plan", "sessionId": SESSION_ID}])
        main = session.write(tmp_path / "source")
        destination = tmp_path / "out.atif.jsonl"
        code = _atif("convert", "--from", ADAPTER_CLAUDE_CODE, "-o", str(destination), str(main))
        assert code == 1
        error = capsys.readouterr().err
        assert error.count("\n") == 1
        assert error.startswith("error: no convertible events in ")
        assert not destination.exists()

    def test_a_transcript_that_is_not_utf8(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        main = tmp_path / f"{SESSION_ID}.jsonl"
        main.write_bytes(
            b'{"type":"user","uuid":"u1","message":{"role":"user","content":"\xff\xfe"}}\n'
        )
        destination = tmp_path / "out.atif.jsonl"
        code = _atif("convert", "--from", ADAPTER_CLAUDE_CODE, "-o", str(destination), str(main))
        assert code == 1
        error = capsys.readouterr().err
        assert error.count("\n") == 1
        assert error.startswith("error: ")
        assert "Traceback" not in error
        assert not destination.exists()

    def test_an_empty_codex_rollout(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rollout = write_rollout(tmp_path / "source", ROLLOUTS["plain_exchange"]()[:1])
        destination = tmp_path / "out.atif.jsonl"
        code = _atif("convert", "--from", ADAPTER_CODEX, "-o", str(destination), str(rollout))
        assert code == 1
        error = capsys.readouterr().err
        assert error.count("\n") == 1
        assert error.startswith("error: no convertible events in ")
        assert not destination.exists()

    def test_the_events_document_is_refused_by_the_sdk_in_one_line(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        main = FIXTURES["plain_exchange"]().write(tmp_path / "source")
        destination = tmp_path / "out.atif-e.jsonl"
        code = _atif(
            "convert",
            "--from",
            ADAPTER_CLAUDE_CODE,
            "--to",
            "atif-e@2.0",
            "-o",
            str(destination),
            str(main),
        )
        assert code == 1
        error = capsys.readouterr().err
        assert error.count("\n") == 1
        assert "emits atif@2.0" in error
        assert not destination.exists()


def _conversion(*findings: SdkFinding) -> V2Conversion:
    return V2Conversion(
        session_id=SESSION_ID,
        events_document=b'{"type":"meta"}\n',
        trajectories_document=b'{"type":"meta"}\n{"type":"trajectory"}\n',
        findings=findings,
    )


def _returning(conversion: V2Conversion) -> Any:
    """A stand-in for an adapter's conversion."""

    def convert(*_: Any) -> V2Conversion:
        return conversion

    return convert


class TestTheValidatorsVerdict:
    def test_a_document_with_an_error_is_refused_and_not_written(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import atif

        refused = SdkFinding(SEVERITY_ERROR, "unknown-field", "step 3: bad shape")
        monkeypatch.setattr(ClaudeCodeSessionAdapter, "_convert", _returning(_conversion(refused)))
        destination = tmp_path / "out.atif.jsonl"
        with pytest.raises(atif.AtifError, match="unknown-field"):
            ClaudeCodeSessionAdapter().import_path(tmp_path / "session.jsonl", destination)
        assert not destination.exists()

    def test_a_document_with_a_warning_is_written_and_the_finding_handed_to_the_sdk(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import atif

        warned = SdkFinding(SEVERITY_WARNING, "chronology-inversion", "step 2 starts early")
        monkeypatch.setattr(CodexRolloutAdapter, "_convert", _returning(_conversion(warned)))
        destination = tmp_path / "out.atif.jsonl"
        result = CodexRolloutAdapter().import_path(tmp_path / "rollout.jsonl", destination)
        assert destination.read_bytes() == _conversion().trajectories_document
        assert result.records_written == 2
        assert result.findings == (
            atif.Finding(
                rule_id="chronology-inversion",
                severity=atif.Severity.WARNING,
                message="step 2 starts early",
            ),
        )
        assert not result.has_errors


class TestTheFileASessionIsReadFrom:
    def test_a_hint_that_names_another_session_is_not_followed(self, tmp_path: Path) -> None:
        from atif.adapters import ConvertOptions

        copy = FIXTURES["plain_exchange"]().write(tmp_path / "copy")
        other = FIXTURES["subagent_with_sidecar"]().write(tmp_path / "other")
        destination = tmp_path / "out.atif.jsonl"
        ClaudeCodeSessionAdapter().import_path(
            copy, destination, options=ConvertOptions(filename=str(other))
        )
        stored, _report = emit_claude_code_v2(copy)
        assert destination.read_bytes() == stored.trajectories_document

    def test_a_hint_that_names_no_file_is_not_followed(self, tmp_path: Path) -> None:
        from atif.adapters import ConvertOptions

        main = FIXTURES["plain_exchange"]().write(tmp_path / "source")
        destination = tmp_path / "out.atif.jsonl"
        ClaudeCodeSessionAdapter().import_path(
            main, destination, options=ConvertOptions(filename=str(tmp_path / "gone.jsonl"))
        )
        stored, _report = emit_claude_code_v2(main)
        assert destination.read_bytes() == stored.trajectories_document


def _sdk_imports(path: Path) -> list[str]:
    """Every module of the ``atif`` SDK that ``path`` imports, at any depth."""
    found: list[str] = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.append(node.module)
    return [name for name in found if name == "atif" or name.startswith("atif.")]


class TestWhereTheSdkIsImported:
    def test_one_module_of_the_converter_imports_the_sdk(self) -> None:
        importers = sorted(
            path.relative_to(_SRC).as_posix() for path in _SRC.rglob("*.py") if _sdk_imports(path)
        )
        assert importers == ["infrastructure/atif_sdk.py"]

    def test_each_adapter_is_registered_once_by_the_published_distribution(self) -> None:
        for name in (ADAPTER_CLAUDE_CODE, ADAPTER_CODEX):
            registered = [
                point
                for point in metadata.entry_points(group="atif.adapters")
                if point.name == name
            ]
            assert len(registered) == 1
            distribution = registered[0].dist
            assert distribution is not None
            assert distribution.name == "atif-sql"

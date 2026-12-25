# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the ConverterPort adapter mapping (V2Conversion -> ConversionOutput)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from cli_fixtures import write_synthetic_session

from atif_cli.converter_adapter import DocumentFindingsError, RealConverter
from atif_converter.application.v2_conversion import V2Conversion
from atif_converter.domain.fidelity import FidelityGap, LossReport, RecordType
from atif_converter.domain.v2 import EXTENSION_NAMESPACE
from atif_converter.domain.v2.canonical_gap import BUILTIN_NORMALIZER_NAME, NORMALIZER_KEY
from atif_converter.infrastructure.atif_sdk import (
    SEVERITY_ERROR,
    SEVERITY_WARNING,
    SdkFinding,
    strict_findings,
)
from atif_corpus.domain.ports import ConversionOutput, ConverterPort

DOCUMENT = b'{"type":"meta","meta":{"schema_version":"ATIF-v2.0","document_type":"trajectories"}}\n'


def _fake_conversion(
    *,
    findings: tuple[SdkFinding, ...] = (),
    edges_lines: tuple[str, ...] = ('{"uuid":"u-1"}',),
) -> tuple[V2Conversion, LossReport]:
    conversion = V2Conversion(
        session_id="s-1",
        events_document=b"the events document, which the corpus does not store\n",
        trajectories_document=DOCUMENT,
        findings=findings,
        edges_lines=edges_lines,
    )
    report = LossReport(
        record_counts={RecordType.USER: 2, RecordType.ASSISTANT: 2, RecordType.SUMMARY: 1},
        records_converted=4,
        records_dropped=1,
        gaps_observed=frozenset({FidelityGap.NON_MESSAGE_RECORDS_DROPPED}),
        subagent_files_found=1,
        subagent_files_convertible=1,
        workflow_subagent_files_found=0,
    )
    return conversion, report


def _stub(*findings: SdkFinding) -> object:
    def emit(
        path: Path, *, include_subagents: bool, archive: object = None
    ) -> tuple[V2Conversion, LossReport]:
        del path, include_subagents, archive
        return _fake_conversion(findings=findings)

    return emit


class TestAdapterMapping:
    def test_maps_result_fields_onto_conversion_output(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("atif_cli.converter_adapter.emit_claude_code_v2", _stub())
        output = RealConverter().convert(Path("s-1.jsonl"))

        assert isinstance(output, ConversionOutput)
        # The trajectories document, byte for byte; the events document is not handed over.
        assert output.trajectory_document == DOCUMENT
        assert output.findings == ()
        assert output.edges_lines == ['{"uuid":"u-1"}']
        # loss_report_dict is the CONTRACT loss_report.json shape: enum
        # members flattened, records_total materialized as a plain key.
        assert output.loss_report_dict["records_total"] == 5
        assert output.loss_report_dict["records_converted"] == 4
        assert output.loss_report_dict["records_dropped"] == 1
        assert output.loss_report_dict["record_counts"] == {
            "assistant": 2,
            "summary": 1,
            "user": 2,
        }
        assert output.loss_report_dict["gaps_observed"] == ["non_message_records_dropped"]
        # Fully JSON-serializable — the corpus writer json.dumps this verbatim.
        json.dumps(output.loss_report_dict)

    def test_the_output_names_the_sdk_release_that_made_the_document(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import atif

        monkeypatch.setattr("atif_cli.converter_adapter.emit_claude_code_v2", _stub())
        output = RealConverter().convert(Path("s-1.jsonl"))
        assert output.sdk_version == atif.__version__

    def test_the_release_it_names_is_the_one_stamped_into_the_documents_overlays(
        self, tmp_path: Path
    ) -> None:
        session = write_synthetic_session(tmp_path, "00000000-0000-7000-8000-000000000015")
        output = RealConverter().convert(session)
        stamped = {
            action["canonical"]["extensions"][EXTENSION_NAMESPACE][NORMALIZER_KEY]["version"]
            for line in output.trajectory_document.splitlines()
            for record in [json.loads(line)]
            if record["type"] == "step"
            for action in record["step"].get("actions", [])
            if action["canonical"]["extensions"][EXTENSION_NAMESPACE][NORMALIZER_KEY]["name"]
            == BUILTIN_NORMALIZER_NAME
        }
        assert stamped == {output.sdk_version}

    def test_a_document_the_validator_calls_invalid_raises_instead_of_materializing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        refused = SdkFinding(SEVERITY_ERROR, "unknown-field", "step 3: bad shape")
        monkeypatch.setattr("atif_cli.converter_adapter.emit_claude_code_v2", _stub(refused))
        with pytest.raises(DocumentFindingsError) as info:
            RealConverter().convert(Path("s-1.jsonl"))
        assert "unknown-field" in str(info.value)
        assert info.value.findings == [str(refused)]

    def test_a_document_the_validator_warns_about_is_handed_over_with_the_rules(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        warned = SdkFinding(SEVERITY_WARNING, "chronology-inversion", "step 2 starts early")
        monkeypatch.setattr("atif_cli.converter_adapter.emit_claude_code_v2", _stub(warned, warned))
        output = RealConverter().convert(Path("s-1.jsonl"))
        assert output.trajectory_document == DOCUMENT
        assert output.findings == ("chronology-inversion", "chronology-inversion")

    def test_real_converter_satisfies_the_port(self) -> None:
        # Structural check: assigning to the Protocol type is what ty
        # verifies; at runtime we assert the one required method exists.
        converter: ConverterPort = RealConverter()
        assert callable(converter.convert)

    def test_adapter_output_round_trips_through_real_conversion(
        self, synthetic_session: Path
    ) -> None:
        """End-to-end through the REAL emitter and the official SDK once."""
        output = RealConverter().convert(synthetic_session)
        records = [json.loads(line) for line in output.trajectory_document.splitlines()]
        assert records[0]["meta"]["schema_version"] == "ATIF-v2.0"
        assert any(record["type"] == "step" for record in records)
        assert strict_findings(output.trajectory_document) == ()
        assert output.findings == ()
        assert output.loss_report_dict["records_total"] >= 4
        for line in output.edges_lines:
            edge = json.loads(line)
            assert "uuid" in edge

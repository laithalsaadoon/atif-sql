# SPDX-License-Identifier: Apache-2.0

"""Pin the Claude Code conversion behavior our converter inherited from harbor 0.22.0.

Every assertion here encodes a behavior EMPIRICALLY OBSERVED in harbor's
conversion at 0.22.0 (probed 2026-08-22) and carried into our port
(``atif_converter.domain.claude_code_conversion``) on purpose. The parity
oracle (``harbor_oracle.py``, the goldens, ``test_parity_*``) is what holds the
port to that behavior; these tests say what the behavior IS, in terms of the
fidelity policy in ``atif_converter/domain/fidelity.py``. Changing one of them
is a decision to diverge from harbor, and the policy is where that is recorded.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from atif_converter.application.convert_and_audit import convert_and_audit
from atif_converter.domain.errors import InvalidSessionInput
from atif_converter.domain.fidelity import FidelityGap, LossReport, RecordType
from atif_converter.infrastructure.harbor_adapter import ConversionResult

Converted = tuple[ConversionResult, LossReport]

#: Typed stand-in for a step's absent ``extra``. A bare ``{}`` literal infers as
#: ``dict[Unknown, Unknown]``, which leaks Unknown into every ``.get`` chained
#: onto the ``or`` result.
_NO_EXTRA: Mapping[str, Any] = {}


def _an_equal_copy(block_input: dict[str, Any]) -> dict[str, Any]:
    """A ``wireToolInputs`` whose copy is the block's own input."""
    return {"toolu_01": dict(block_input)}


def _another_input(block_input: dict[str, Any]) -> dict[str, Any]:
    """A ``wireToolInputs`` whose copy holds a member the block's input lacks."""
    return {"toolu_01": {**block_input, "made_up_member": "made up"}}


@pytest.fixture
def converted(synthetic_session: Path) -> Converted:
    return convert_and_audit(synthetic_session)


class TestConversion:
    def test_conversion_validates_clean(self, converted: Converted) -> None:
        result, _ = converted
        assert result.is_valid, f"validator errors: {result.validation_errors}"
        assert result.trajectory["schema_version"].startswith("ATIF-")
        assert result.trajectory["session_id"] == "11111111-1111-1111-1111-111111111111"

    def test_tool_call_bundled_with_result(self, converted: Converted) -> None:
        result, _ = converted
        agent_steps = [s for s in result.trajectory["steps"] if s["source"] == "agent"]
        tool_steps = [s for s in agent_steps if s.get("tool_calls")]
        assert len(tool_steps) == 1
        step = tool_steps[0]
        assert step["tool_calls"][0]["function_name"] == "Bash"
        assert step["observation"]["results"][0]["source_call_id"] == "toolu_01"
        assert step["reasoning_content"] == "let me think"

    def test_cache_split_partial_gap6(self, converted: Converted) -> None:
        """cached_tokens carries cache_read only; cache_creation survives only in metrics.extra."""
        result, _ = converted
        step = next(s for s in result.trajectory["steps"] if s.get("tool_calls"))
        metrics = step["metrics"]
        assert metrics["cached_tokens"] == 100  # cache_read_input_tokens
        # prompt tokens are the sum of input, cache read, and cache creation
        assert metrics["prompt_tokens"] == 10 + 100 + 50
        assert metrics["extra"]["cache_creation_input_tokens"] == 50

    def test_subagent_inlined_gap4(self, converted: Converted) -> None:
        """Subagent events land in the flat step list via extra.is_sidechain,
        not in a subagent_trajectories embedding."""
        result, _ = converted
        sidechain = [
            s
            for s in result.trajectory["steps"]
            if (s.get("extra") or _NO_EXTRA).get("is_sidechain")
        ]
        # flat side-file (2) + workflow-nested file (1) via the staging fix
        assert len(sidechain) == 3
        assert "subagent_trajectories" not in result.trajectory

    def test_workflow_nested_side_files_convert(self, converted: Converted) -> None:
        """Our converter discovers workflow-nested side-files itself, so their
        records convert (harbor's own discovery cannot see them)."""
        result, _ = converted
        texts = [
            (s.get("message") or "") for s in result.trajectory["steps"] if s["source"] == "user"
        ]
        assert any("workflow subagent prompt" in t for t in texts)

    def test_uuid_not_preserved_gap7(self, synthetic_session: Path) -> None:
        """DOCUMENTS gap 7: harbor ALONE never puts the event uuid in the step.

        harbor 0.22.0 reads event["uuid"] only for dedup (seen_event_uuids in
        _convert_events_to_trajectory) and never copies it into Step.extra.
        The enrichment pass (domain/enrichment.py, tests in
        test_enrichment.py) restores the identity as extra["source_uuids"];
        this canary pins the RAW harbor output (convert_session, pre-
        enrichment) so an upstream fix is noticed.
        """
        from atif_converter.infrastructure.harbor_adapter import convert_session

        result = convert_session(synthetic_session)
        fixture_uuids = {"u-1", "a-1", "u-2", "a-2", "su-1", "sa-1"}
        for step in result.trajectory["steps"]:
            extra: Mapping[str, Any] = step.get("extra") or {}
            assert not (set(extra.values()) & fixture_uuids), (
                "harbor started preserving event uuids — gap 7 closed upstream; "
                "update FidelityGap.UUID_NOT_PRESERVED and this test"
            )
            assert "uuid" not in extra


class TestLossReport:
    def test_census_counts_by_record_type(self, converted: Converted) -> None:
        _, report = converted
        # main: 2 user + 2 assistant + 1 attachment + 1 queue-operation
        # subagent side-file: 1 user + 1 assistant; workflow file: 1 user
        assert report.record_counts[RecordType.USER] == 4
        assert report.record_counts[RecordType.ASSISTANT] == 3
        assert report.record_counts[RecordType.ATTACHMENT] == 1
        assert report.record_counts[RecordType.QUEUE_OPERATION] == 1
        assert report.records_total == 9

    def test_attachment_and_queue_operation_dropped_gap2(self, converted: Converted) -> None:
        _, report = converted
        assert report.records_converted == 7  # user + assistant records
        assert report.records_dropped == 2  # attachment + queue-operation
        assert FidelityGap.NON_MESSAGE_RECORDS_DROPPED in report.gaps_observed

    def test_workflow_files_are_convertible_and_gap1_is_retired(self, converted: Converted) -> None:
        """Every side file is convertible through our converter, and the retired
        ``workflow_subagents_missed`` value is never emitted again."""
        _, report = converted
        assert report.subagent_files_found == 2
        assert report.subagent_files_convertible == 2
        assert report.workflow_subagent_files_found == 1
        assert "workflow_subagents_missed" not in {gap.value for gap in report.gaps_observed}

    def test_raw_harbor_is_still_blind_to_workflow_files(self, synthetic_session: Path) -> None:
        """An ORACLE fact, not a gap: harbor's own discovery misses workflow-nested
        side files when handed the raw layout, which is why our converter does its
        own discovery. Skips the day harbor drops the private method; if it FAILS,
        upstream learned to see them and the oracle's flat staging should be
        re-checked against ours."""
        from harbor_oracle import require_harbor_private_api

        require_harbor_private_api("claude-code")
        from harbor.agents.installed.claude_code import ClaudeCode  # type: ignore[import-untyped]

        session_dir = synthetic_session.parent
        trajectory = ClaudeCode(logs_dir=session_dir.parent)._convert_events_to_trajectory(
            session_dir
        )
        assert trajectory is not None
        texts = [(s.message or "") for s in trajectory.steps if s.source == "user"]
        assert not any("workflow subagent prompt" in t for t in texts)

    def test_structural_gaps_always_observed(self, converted: Converted) -> None:
        _, report = converted
        assert {
            FidelityGap.PARENT_CHAIN_FLATTENED,
            FidelityGap.SUBAGENTS_INLINED,
        } <= report.gaps_observed

    def test_a_model_call_record_file_is_named_unread_and_never_opened(
        self, synthetic_session: Path, converted: Converted
    ) -> None:
        """Claude Code 2.1.339 on: ``subagents/model-calls/calls.jsonl.record``."""
        _, before = converted
        assert FidelityGap.MODEL_CALL_RECORDS_UNREAD not in before.gaps_observed
        record_file = (
            synthetic_session.parent
            / synthetic_session.stem
            / "subagents"
            / "model-calls"
            / "calls.jsonl.record"
        )
        record_file.parent.mkdir(parents=True)
        # Not UTF-8 and not JSON: a reader that opened it as a transcript would raise.
        record_file.write_bytes(b"\xff\xfe{ not a record\n" * 3)

        result, report = convert_and_audit(synthetic_session)

        assert report.gaps_observed == before.gaps_observed | {
            FidelityGap.MODEL_CALL_RECORDS_UNREAD
        }
        assert report.to_json()["gaps_observed"] == sorted(
            gap.value for gap in report.gaps_observed
        )
        assert FidelityGap.MODEL_CALL_RECORDS_UNREAD.value == "model_call_records_unread"
        assert report.record_counts == before.record_counts
        assert result.trajectory == converted[0].trajectory
        assert result.edges_lines == converted[0].edges_lines

    @pytest.mark.parametrize(
        "relative",
        [
            "subagents/calls.jsonl.record",
            "subagents/workflows/wf_1/model-calls/calls.jsonl.record",
            "tool-results/calls.jsonl.record",
            "calls.jsonl.record",
        ],
    )
    def test_a_record_file_anywhere_under_the_side_directory_is_named(
        self, synthetic_session: Path, converted: Converted, relative: str
    ) -> None:
        """The corpus watches the suffix at any depth, so the loss report names it at any depth."""
        record_file = synthetic_session.parent / synthetic_session.stem / relative
        record_file.parent.mkdir(parents=True, exist_ok=True)
        record_file.write_bytes(b"\xff\xfe{ not a record\n")

        result, report = convert_and_audit(synthetic_session)

        assert FidelityGap.MODEL_CALL_RECORDS_UNREAD in report.gaps_observed
        assert report.record_counts == converted[1].record_counts
        assert result.trajectory == converted[0].trajectory

    @pytest.mark.parametrize(
        "relative",
        [
            # A transcript in the directory is a transcript, read like any other.
            "subagents/model-calls/calls.jsonl",
            # Another suffix is some other file.
            "subagents/model-calls/calls.record",
            "subagents/model-calls/calls.jsonl.records",
            "subagents/model-calls/notes.txt",
        ],
    )
    def test_only_a_file_with_the_record_suffix_is_named(
        self, synthetic_session: Path, relative: str
    ) -> None:
        other = synthetic_session.parent / synthetic_session.stem / relative
        other.parent.mkdir(parents=True, exist_ok=True)
        other.write_text("", encoding="utf-8")

        _, report = convert_and_audit(synthetic_session)

        assert FidelityGap.MODEL_CALL_RECORDS_UNREAD not in report.gaps_observed

    def test_a_call_started_record_is_counted_named_and_not_read(
        self, synthetic_session: Path, converted: Converted
    ) -> None:
        """Seen in sessions a host starts as a named agent; the release holds the name from 2.1.349."""
        _, before = converted
        assert FidelityGap.CALL_STARTED_RECORDS_UNREAD not in before.gaps_observed
        started = [
            # One for the call the session's assistant record holds, one for a call no
            # assistant record holds, and one whose members are of other kinds.
            {"type": "call-started", "toolUseId": "toolu_01", "name": "Bash", "input": {"a": 1}},
            {"type": "call-started", "toolUseId": "toolu_99", "name": "Bash", "input": {"b": 2}},
            {"type": "call-started", "toolUseId": 7, "name": None, "input": "text"},
        ]
        with synthetic_session.open("a", encoding="utf-8") as handle:
            handle.writelines(json.dumps(record) + "\n" for record in started)

        result, report = convert_and_audit(synthetic_session)

        assert report.record_counts[RecordType.CALL_STARTED] == 3
        assert RecordType.OTHER not in report.record_counts
        assert report.records_dropped == before.records_dropped + 3
        assert report.records_converted == before.records_converted
        assert report.gaps_observed >= before.gaps_observed | {
            FidelityGap.CALL_STARTED_RECORDS_UNREAD,
            FidelityGap.NON_MESSAGE_RECORDS_DROPPED,
        }
        assert FidelityGap.CALL_STARTED_RECORDS_UNREAD.value == "call_started_records_unread"
        # No step gains or loses a call: toolu_99 is in the loss report alone.
        assert result.trajectory == converted[0].trajectory
        assert "toolu_99" not in json.dumps(result.trajectory)

    def test_an_agent_setting_record_is_counted_under_its_own_name(
        self, synthetic_session: Path, converted: Converted
    ) -> None:
        """Written when the CLI is started as a named agent (``claude --agent``)."""
        session_id = converted[0].trajectory["session_id"]
        setting = {"type": "agent-setting", "agentSetting": "example", "sessionId": session_id}
        with synthetic_session.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(setting) + "\n")

        result, report = convert_and_audit(synthetic_session)

        assert report.record_counts[RecordType.AGENT_SETTING] == 1
        assert RecordType.OTHER not in report.record_counts
        assert report.records_dropped == converted[1].records_dropped + 1
        assert FidelityGap.NON_MESSAGE_RECORDS_DROPPED in report.gaps_observed
        assert result.trajectory == converted[0].trajectory

    @staticmethod
    def _with_wire_inputs(session: Path, wire: Any) -> dict[str, Any]:
        """Put ``wire`` on the session's tool-calling assistant record; return the block's input."""
        records = [json.loads(line) for line in session.read_text("utf-8").splitlines()]
        holder = next(
            record
            for record in records
            if record["type"] == "assistant"
            and any(block["type"] == "tool_use" for block in record["message"]["content"])
        )
        block = next(b for b in holder["message"]["content"] if b["type"] == "tool_use")
        assert block["id"] == "toolu_01"
        holder["wireToolInputs"] = wire(block["input"]) if callable(wire) else wire
        session.write_text("".join(json.dumps(r) + "\n" for r in records), "utf-8")
        return block["input"]

    @pytest.mark.parametrize(
        "wire",
        [
            _an_equal_copy,
            {},
        ],
        ids=["an equal copy", "no copy"],
    )
    def test_a_wire_copy_equal_to_the_blocks_input_loses_nothing(
        self, synthetic_session: Path, converted: Converted, wire: Any
    ) -> None:
        self._with_wire_inputs(synthetic_session, wire)

        result, report = convert_and_audit(synthetic_session)

        assert report.gaps_observed == converted[1].gaps_observed
        assert result.trajectory == converted[0].trajectory

    @pytest.mark.parametrize(
        "wire",
        [
            _another_input,
            {"toolu_other": {}},
            {"toolu_01": "text"},
            {"toolu_01": None},
            "text",
            ["toolu_01"],
            None,
            7,
        ],
        ids=[
            "another input",
            "a call no block holds",
            "a copy that is text",
            "a null copy",
            "text",
            "a list",
            "null",
            "a number",
        ],
    )
    def test_a_wire_copy_that_differs_is_named_and_the_blocks_input_is_stored(
        self, synthetic_session: Path, converted: Converted, wire: Any
    ) -> None:
        """Seen in sessions a host starts as a named agent; where the key starts is not established."""
        assert FidelityGap.WIRE_TOOL_INPUTS_UNREAD not in converted[1].gaps_observed
        block_input = self._with_wire_inputs(synthetic_session, wire)

        result, report = convert_and_audit(synthetic_session)

        assert report.gaps_observed == converted[1].gaps_observed | {
            FidelityGap.WIRE_TOOL_INPUTS_UNREAD
        }
        assert FidelityGap.WIRE_TOOL_INPUTS_UNREAD.value == "wire_tool_inputs_unread"
        assert report.record_counts == converted[1].record_counts
        # The stored arguments are the tool_use block's, and no artifact holds the other copy.
        assert result.trajectory == converted[0].trajectory
        call = next(
            call for step in result.trajectory["steps"] for call in step.get("tool_calls") or []
        )
        assert call["arguments"] == block_input
        assert "made_up_member" not in json.dumps(result.trajectory)

    def test_a_block_whose_id_is_not_text_is_compared_with_nothing(self) -> None:
        """A list or an object as a block's id is no key: the audit must not use it as one.

        The conversion refuses a session with such a block today, so the
        comparison is asked directly: it may not be the part that raises.
        """
        from atif_converter.application.convert_and_audit import (
            _wire_inputs_differ,  # pyright: ignore[reportPrivateUsage]
        )

        def record(blocks: Any, wire: Any) -> dict[str, Any]:
            return {"type": "assistant", "message": {"content": blocks}, "wireToolInputs": wire}

        hostile_ids = [
            {"type": "tool_use", "id": ["a", "list"], "input": {}},
            {"type": "tool_use", "id": {"an": "object"}, "input": {}},
            {"type": "tool_use", "id": 7, "input": {}},
            {"type": "tool_use", "input": {}},
            "text",
            None,
        ]
        assert _wire_inputs_differ([record(hostile_ids, {"toolu_a": {}})])
        assert not _wire_inputs_differ([record(hostile_ids, {})])
        assert _wire_inputs_differ(
            [{"type": "assistant", "message": 3, "wireToolInputs": {"a": 1}}]
        )
        assert not _wire_inputs_differ([{"type": "assistant", "message": 3}])
        assert not _wire_inputs_differ([{"type": "user", "wireToolInputs": "not an assistant's"}])
        same = {"type": "tool_use", "id": "toolu_a", "input": {"k": [1, {"n": None}]}}
        assert not _wire_inputs_differ([record([same], {"toolu_a": {"k": [1, {"n": None}]}})])
        # Two blocks of one id: the copy is held to the first.
        again = {"type": "tool_use", "id": "toolu_a", "input": {"k": "second"}}
        assert _wire_inputs_differ([record([same, again], {"toolu_a": {"k": "second"}})])

    @pytest.mark.parametrize(
        ("block_input", "copy"),
        [
            ({"timeout": 1}, {"timeout": True}),
            ({"background": False}, {"background": 0}),
            ({"limit": 1}, {"limit": 1.0}),
            ({"lines": [1, 2]}, {"lines": [1, 2, 3]}),
            ({"a": 1}, {"b": 1}),
            ({"a": {"b": [None]}}, {"a": {"b": [False]}}),
        ],
        ids=["1 and true", "false and 0", "1 and 1.0", "a longer list", "another key", "nested"],
    )
    def test_a_copy_of_another_json_kind_is_not_the_blocks_input(
        self, block_input: Any, copy: Any
    ) -> None:
        """Python holds ``1 == True``; as JSON the two inputs differ, so the gap is named."""
        from atif_converter.application.convert_and_audit import (
            _wire_inputs_differ,  # pyright: ignore[reportPrivateUsage]
        )

        def record(wire: Any) -> dict[str, Any]:
            block = {"type": "tool_use", "id": "toolu_a", "input": block_input}
            return {"type": "assistant", "message": {"content": [block]}, "wireToolInputs": wire}

        assert _wire_inputs_differ([record({"toolu_a": copy})])
        assert not _wire_inputs_differ([record({"toolu_a": json.loads(json.dumps(block_input))})])

    def test_inputs_nested_past_the_interpreters_recursion_limit_are_compared(self) -> None:
        from atif_converter.application.convert_and_audit import (
            _wire_inputs_differ,  # pyright: ignore[reportPrivateUsage]
        )

        def nested(leaf: Any) -> Any:
            value: Any = leaf
            for _ in range(200_000):
                value = [value]
            return value

        def record(*, leaf: Any) -> dict[str, Any]:
            block = {"type": "tool_use", "id": "toolu_a", "input": nested(1)}
            return {
                "type": "assistant",
                "message": {"content": [block]},
                "wireToolInputs": {"toolu_a": nested(leaf)},
            }

        assert not _wire_inputs_differ([record(leaf=1)])
        assert _wire_inputs_differ([record(leaf=True)])

    def test_gaps_enrichment_repaired_are_not_reported(self, converted: Converted) -> None:
        """Every step attributed and cache_creation_total surfaced: the three repairable gaps stay out."""
        result, report = converted
        extra = result.trajectory.get("extra") or {}
        assert "enrichment_unattributed_steps" not in extra
        assert "cache_creation_total" in extra
        assert (
            not {
                FidelityGap.CACHE_SPLIT_PARTIAL,
                FidelityGap.UUID_NOT_PRESERVED,
                FidelityGap.COMPACT_SUMMARY_UNHANDLED,
            }
            & report.gaps_observed
        )

    def test_workflow_records_now_reach_the_trajectory(self, converted: Converted) -> None:
        """With our own side-file discovery the workflow file's user record becomes a
        step: 1 main user + 1 subagent user + 1 subagent assistant +
        1 workflow user + 2 agent turns = 6 (the tool_result user event
        attaches to its pending call in place)."""
        result, _report = converted
        assert len(result.trajectory["steps"]) == 6


class TestEnrichedWiring:
    def test_result_trajectory_is_enriched(self, converted: Converted) -> None:
        result, _ = converted
        assert result.is_valid  # validator re-ran post-enrichment
        agent_steps = [s for s in result.trajectory["steps"] if s["source"] == "agent"]
        assert all((s.get("extra") or _NO_EXTRA).get("source_uuids") for s in agent_steps)
        assert result.trajectory["extra"]["cache_creation_total"] == 50

    def test_edges_lines_cover_every_raw_record(self, converted: Converted) -> None:
        import json

        result, report = converted
        assert len(result.edges_lines) == report.records_total == 9
        uuids = {json.loads(line)["uuid"] for line in result.edges_lines}
        assert {"u-1", "a-1", "u-2", "att-1", "q-1", "a-2", "su-1", "sa-1", "wu-1"} == uuids


class TestRecordTypeTaxonomy:
    @pytest.mark.parametrize(
        ("raw", "member"),
        [
            ("pr-link", RecordType.PR_LINK),
            ("started", RecordType.STARTED),
            ("result", RecordType.RESULT),
            ("agent-setting", RecordType.AGENT_SETTING),
            ("call-started", RecordType.CALL_STARTED),
        ],
    )
    def test_new_members_map_in_census(self, tmp_path: Path, raw: str, member: RecordType) -> None:
        import json

        from atif_converter.infrastructure.census import census_from_snapshot
        from atif_converter.infrastructure.raw_records import (
            read_snapshot_records,
            take_session_snapshot,
        )

        session = tmp_path / "22222222-2222-2222-2222-222222222222.jsonl"
        session.write_text(json.dumps({"type": raw, "uuid": "x-1"}) + "\n")
        snapshot = take_session_snapshot(session)
        census = census_from_snapshot(snapshot, read_snapshot_records(snapshot))
        assert census.record_counts == {member: 1}


class TestInputValidation:
    def test_rejects_non_jsonl(self, tmp_path: Path) -> None:
        bogus = tmp_path / "not-a-session.txt"
        bogus.write_text("nope")
        with pytest.raises(InvalidSessionInput):
            convert_and_audit(bogus)


class TestReaderErrors:
    def test_unreadable_side_file_is_a_conversion_error_with_the_cause(
        self, synthetic_session: Path
    ) -> None:
        """A side file the process cannot open fails the SESSION, classified.

        The seam wraps the converter in ``ConversionError`` so materialize
        records one per-session failure and continues; the original ``OSError``
        rides along as ``__cause__`` so the log says which file and why.
        """
        import os
        import stat

        from atif_converter.domain.errors import ConversionError
        from atif_converter.infrastructure.harbor_adapter import convert_session

        if os.geteuid() == 0:  # pragma: no cover — root reads a 000 file anyway
            pytest.skip("permission bits do not bind root")
        side_dir = synthetic_session.parent / synthetic_session.stem
        side_file = next(side_dir.rglob("*.jsonl"))
        side_file.chmod(0)
        try:
            with pytest.raises(ConversionError) as excinfo:
                convert_session(synthetic_session)
        finally:
            side_file.chmod(stat.S_IRUSR | stat.S_IWUSR)
        assert isinstance(excinfo.value.__cause__, OSError)

# SPDX-License-Identifier: Apache-2.0

"""Drift below a record's first level, and a conversion that loses values, must not pass.

Each case rewrites a copy of the committed fixtures the way a new release of
a CLI could: it renames a member the conversion reads, or changes the kind of
a value. Every record type, subtype and top-level key stays as it was, the
conversion still converts and the validator still accepts, so only a check
that looks below the first level, or at what the trajectory carries, can see
it. The cases run through the ``local`` source, which is how a developer
points the tool at a directory.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from conformance_helpers import (
    CLAUDE_SESSION,
    CODEX_ROLLOUT,
    CODEX_ROLLOUT_GLOB,
    copy_claude_fixtures,
    copy_codex_fixtures,
    make_options,
    read_records,
    write_records,
)

from atif_conformance.conversion import StepOrigins
from atif_conformance.legs import convert as convert_leg
from atif_conformance.model import Point, Result, Status
from atif_conformance.report import EXIT_DRIFT, EXIT_NOT_RUN, EXIT_PASS, Report
from atif_conformance.runner import run
from atif_conformance.scan import OwnHistory, own_history, stored_images
from atif_conformance.values import Carried
from atif_converter.domain.agents import AgentSource
from atif_converter.domain.codex_fidelity import inherited_record_flags
from atif_converter.domain.v2 import codex as codex_emitter

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

_ALLOWLIST = "conformance/known_shapes.json"
_DOMAIN = "packages/atif-converter/src/atif_converter/domain"
_SIDECAR = "-home-dev-example/00000000-0000-7000-8000-000000000001/subagents/agent-a1.meta.json"


def _rewrite(root: Path, pattern: str, change: Callable[[dict[str, Any]], None]) -> None:
    """Apply ``change`` to every record of every session file under ``root``."""
    for path in sorted(root.rglob(pattern)):
        records = read_records(path)
        for record in records:
            change(record)
        write_records(path, records)


def _run(tmp_path: Path, agent: AgentSource, root: Path, source: str = "local") -> Report:
    directory = "claude_dir" if agent is AgentSource.CLAUDE_CODE else "codex_dir"
    return run(
        make_options(
            tmp_path / "work",
            agents=(agent,),
            sources=(source,),
            legs=("shapes", "convert"),
            **{directory: root},
        )
    )


def _by_check(report: Report) -> dict[str, Result]:
    return {row.check: row for row in report.results}


def _drift(report: Report) -> set[str]:
    return {row.check for row in report.results if row.status is Status.DRIFT}


def _wheres(row: Result) -> set[str | None]:
    return {fix.where for fix in row.fix_here}


def test_the_untouched_copies_pass_so_each_case_below_is_the_change_it_plants(
    tmp_path: Path,
) -> None:
    claude = _run(tmp_path / "a", AgentSource.CLAUDE_CODE, copy_claude_fixtures(tmp_path / "c"))
    codex = _run(tmp_path / "b", AgentSource.CODEX, copy_codex_fixtures(tmp_path / "x"))
    assert claude.exit_code == EXIT_PASS, claude.to_markdown()
    assert codex.exit_code == EXIT_PASS, codex.to_markdown()


def test_a_renamed_model_member_of_a_claude_code_message(tmp_path: Path) -> None:
    root = copy_claude_fixtures(tmp_path / "projects")

    def rename(record: dict[str, Any]) -> None:
        if record.get("type") == "assistant":
            record["message"]["model_id"] = record["message"].pop("model")

    _rewrite(root, "*.jsonl", rename)
    report = _run(tmp_path, AgentSource.CLAUDE_CODE, root)
    rows = _by_check(report)
    assert _drift(report) == {"keys", "price", "values"}, report.to_markdown()
    assert report.exit_code == EXIT_DRIFT
    # The key that appeared, on the object it appeared on, and the list to add it to.
    assert any("`model_id` on assistant.message" in line for line in rows["keys"].evidence)
    assert "claude_code.nested_keys.assistant.message" in _wheres(rows["keys"])
    # No model, so no step can be priced, and the row no longer reads as "every model priced".
    assert any("used tokens and name no model" in line for line in rows["price"].evidence)
    assert rows["price"].fix_here[0].file == f"{_DOMAIN}/v2/claude_code.py"
    assert any(line.startswith("no agent step names a model") for line in rows["values"].evidence)
    # The conversion and the validator see nothing wrong, which is why the rows above exist.
    assert rows["convert"].status is Status.PASS
    assert rows["validate"].status is Status.PASS


def test_a_renamed_text_member_of_a_codex_message_block(tmp_path: Path) -> None:
    root = copy_codex_fixtures(tmp_path / "sessions")
    # The rename takes the text of every message. One fixture's prompt also holds a picture,
    # which the rename leaves and the step names in its text, so its user step would still
    # carry something: it sits this out.
    (root / _IMAGE_STORE_ROLLOUT).unlink()

    def rename(record: dict[str, Any]) -> None:
        payload = record.get("payload") or {}
        if record.get("type") == "response_item" and payload.get("type") == "message":
            for block in payload["content"]:
                block["value"] = block.pop("text")

    _rewrite(root, CODEX_ROLLOUT_GLOB, rename)
    report = _run(tmp_path, AgentSource.CODEX, root)
    rows = _by_check(report)
    assert {"keys", "values"} <= _drift(report), report.to_markdown()
    assert any("`value` on output_text" in line for line in rows["keys"].evidence)
    assert "codex.content_block_keys.output_text" in _wheres(rows["keys"])
    lost = "\n".join(rows["values"].evidence)
    assert "no agent step carries answer text" in lost
    # Two of the rollouts were compacted, and a compaction is a system step whose text is
    # its summary: system steps with text are still there. The eighteen steps the user and
    # developer messages made are the ones that lost theirs.
    assert "no user or system step carries text" not in lost
    assert "no user or system step made from a message carries text, in 18 of them" in lost
    assert rows["values"].fix_here[0].file == f"{_DOMAIN}/v2/codex.py"
    assert rows["validate"].status is Status.PASS


@pytest.mark.parametrize("agent", list(AgentSource))
def test_a_renamed_timestamp_member_of_every_record(tmp_path: Path, agent: AgentSource) -> None:
    if agent is AgentSource.CLAUDE_CODE:
        root, pattern = copy_claude_fixtures(tmp_path / "sessions"), "*.jsonl"
    else:
        root, pattern = copy_codex_fixtures(tmp_path / "sessions"), CODEX_ROLLOUT_GLOB

    def rename(record: dict[str, Any]) -> None:
        if "timestamp" in record:
            record["time"] = record.pop("timestamp")

    _rewrite(root, pattern, rename)
    report = _run(tmp_path, agent, root)
    rows = _by_check(report)
    assert _drift(report) == {"keys", "values"}, report.to_markdown()
    assert any(line.startswith("top_level_keys: `time` on ") for line in rows["keys"].evidence)
    # The conversion stamps a record that states no time, so every step has a timestamp and
    # the document is valid: the row says that none of those times is the session's.
    steps = sum(1 for line in rows["values"].evidence if "are stamped at the epoch" in line)
    assert steps == 1, rows["values"].evidence
    assert rows["values"].evidence[0].startswith("no step carries a time of its own: all ")
    assert "no step carries a timestamp" not in "\n".join(rows["values"].evidence)
    assert rows["validate"].status is Status.PASS


class TestWhatOnlyTheDocumentShows:
    """The kinds the conversion fills in for a step that lost them, read from the document."""

    def test_steps_stamped_at_the_epoch_are_a_kind_only_when_every_step_is(self) -> None:
        carried = Carried(steps=4, steps_with_timestamp=4)
        (line,) = convert_leg._origin_kinds(carried, StepOrigins(steps=4, steps_at_epoch=4))
        assert line.startswith("no step carries a time of its own: all 4 are stamped at the epoch")
        # One session that starts with a record with no time is not a set that lost its times.
        assert convert_leg._origin_kinds(carried, StepOrigins(steps=4, steps_at_epoch=3)) == []
        assert convert_leg._origin_kinds(Carried(), StepOrigins()) == []

    def test_message_steps_without_text_are_said_once(self) -> None:
        lost = StepOrigins(steps=5, message_steps=3, message_steps_with_text=0)
        # A compaction's summary is the one text a user or system step holds.
        with_summary = Carried(steps=5, other_steps=4, other_steps_with_text=1)
        assert convert_leg._origin_kinds(with_summary, lost) == [
            "no user or system step made from a message carries text, in 3 of them"
        ]
        # No user or system step holds text at all: the counts already say so.
        without = Carried(steps=5, other_steps=3, other_steps_with_text=0)
        assert convert_leg._origin_kinds(without, lost) == []
        kept = StepOrigins(steps=5, message_steps=3, message_steps_with_text=1)
        assert convert_leg._origin_kinds(with_summary, kept) == []


def test_renamed_members_of_a_codex_token_count(tmp_path: Path) -> None:
    root = copy_codex_fixtures(tmp_path / "sessions")
    # A rollout that also carries `token_usage_record` records keeps its counts through
    # them, and `values` reports a kind of value only when the whole set lost it. The set
    # here is the rollouts whose one source of usage is `token_count`.
    with_usage_records = [
        path
        for path in sorted(root.rglob(CODEX_ROLLOUT_GLOB))
        if any(record.get("type") == "token_usage_record" for record in read_records(path))
    ]
    assert len(with_usage_records) == 4
    for path in with_usage_records:
        path.unlink()

    def rename(record: dict[str, Any]) -> None:
        payload = record.get("payload") or {}
        if record.get("type") == "event_msg" and payload.get("type") == "token_count":
            info = payload["info"]
            payload["info"] = {
                "total_usage": info["total_token_usage"],
                "last_usage": info["last_token_usage"],
            }

    _rewrite(root, CODEX_ROLLOUT_GLOB, rename)
    report = _run(tmp_path, AgentSource.CODEX, root)
    rows = _by_check(report)
    assert {"keys", "values"} <= _drift(report), report.to_markdown()
    evidence = "\n".join(rows["keys"].evidence)
    assert "`last_usage` on event_msg/token_count.info" in evidence
    assert "`total_usage` on event_msg/token_count.info" in evidence
    assert "codex.nested_keys.event_msg/token_count.info" in _wheres(rows["keys"])
    assert any(
        line.startswith("no agent step carries token counts") for line in rows["values"].evidence
    )


def test_a_renamed_member_two_levels_down_in_a_codex_token_count(tmp_path: Path) -> None:
    root = copy_codex_fixtures(tmp_path / "sessions")

    def rename(record: dict[str, Any]) -> None:
        payload = record.get("payload") or {}
        if record.get("type") == "event_msg" and payload.get("type") == "token_count":
            last = payload["info"]["last_token_usage"]
            last["prompt_tokens"] = last.pop("input_tokens")

    _rewrite(root, CODEX_ROLLOUT_GLOB, rename)
    rows = _by_check(_run(tmp_path, AgentSource.CODEX, root))
    assert rows["keys"].status is Status.DRIFT
    assert any(
        "`prompt_tokens` on event_msg/token_count.info.last_token_usage" in line
        for line in rows["keys"].evidence
    )


def test_renamed_keys_of_a_subagent_sidecar(tmp_path: Path) -> None:
    root = copy_claude_fixtures(tmp_path / "projects")
    sidecar = root / _SIDECAR
    document = json.loads(sidecar.read_text(encoding="utf-8"))
    sidecar.write_text(
        json.dumps({f"{key}V2": value for key, value in document.items()}), encoding="utf-8"
    )
    report = _run(tmp_path, AgentSource.CLAUDE_CODE, root)
    rows = _by_check(report)
    assert rows["keys"].status is Status.DRIFT, report.to_markdown()
    assert any("`agentTypeV2` on agent_meta" in line for line in rows["keys"].evidence)
    assert "agent-a1.meta.json" in "\n".join(rows["keys"].evidence)
    assert "claude_code.sidecar_keys.agent_meta" in _wheres(rows["keys"])


def test_a_message_content_that_became_an_object(tmp_path: Path) -> None:
    root = copy_claude_fixtures(tmp_path / "projects")

    def replace(record: dict[str, Any]) -> None:
        if record.get("type") == "assistant":
            record["message"]["content"] = {"blocks": record["message"]["content"]}

    _rewrite(root, "*.jsonl", replace)
    report = _run(tmp_path, AgentSource.CLAUDE_CODE, root)
    rows = _by_check(report)
    assert rows["content-blocks"].status is Status.DRIFT, report.to_markdown()
    assert any("(not text or a list of blocks)" in line for line in rows["content-blocks"].evidence)
    # Nobody adds a kind of value to the allowlist: the conversion is where it is read.
    assert [fix.file for fix in rows["content-blocks"].fix_here] == [f"{_DOMAIN}/v2/claude_code.py"]
    assert report.exit_code == EXIT_DRIFT


def test_a_message_that_became_text_where_an_object_was(tmp_path: Path) -> None:
    root = copy_claude_fixtures(tmp_path / "projects")

    def replace(record: dict[str, Any]) -> None:
        if record.get("type") == "assistant":
            record["message"] = "the message, flattened"

    _rewrite(root, "*.jsonl", replace)
    rows = _by_check(_run(tmp_path, AgentSource.CLAUDE_CODE, root))
    assert rows["keys"].status is Status.DRIFT
    assert any("`assistant.message` is not an object" in line for line in rows["keys"].evidence)
    assert f"{_DOMAIN}/v2/claude_code.py" in {fix.file for fix in rows["keys"].fix_here}
    assert _ALLOWLIST not in {fix.file for fix in rows["keys"].fix_here}


class TestLinesThatWereNotRead:
    """A line the scan could not parse was compared with nothing, so the row is not a pass."""

    def _cut(self, path: Path, lines: int) -> None:
        """Cut ``lines`` whole lines of ``path`` short, in the middle of the file."""
        text = path.read_text(encoding="utf-8").splitlines(keepends=True)
        for index in range(1, 1 + lines):
            text[index] = text[index][: len(text[index]) // 2] + "\n"
        path.write_text("".join(text), encoding="utf-8")

    @pytest.mark.parametrize("agent", list(AgentSource))
    def test_a_whole_line_that_is_not_json_makes_the_scan_not_run(
        self, tmp_path: Path, agent: AgentSource
    ) -> None:
        if agent is AgentSource.CLAUDE_CODE:
            root, session = copy_claude_fixtures(tmp_path / "sessions"), CLAUDE_SESSION
        else:
            root, session = copy_codex_fixtures(tmp_path / "sessions"), CODEX_ROLLOUT
        self._cut(root / session, 2)
        report = _run(tmp_path, agent, root)
        row = _by_check(report)["read-sessions"]
        assert row.status is Status.NOT_RUN, report.to_markdown()
        assert row.evidence[0].startswith("2 line(s) written in full are not a JSON object")
        assert Path(session).name in row.evidence[1]
        assert report.exit_code in {EXIT_NOT_RUN, EXIT_DRIFT}
        assert report.exit_code != EXIT_PASS

    def test_a_last_line_cut_short_is_a_session_being_written_in_a_developers_directory(
        self, tmp_path: Path
    ) -> None:
        root = copy_claude_fixtures(tmp_path / "sessions")
        with (root / CLAUDE_SESSION).open("a", encoding="utf-8") as handle:
            handle.write('{"type": "user", "mess')
        row = _by_check(_run(tmp_path, AgentSource.CLAUDE_CODE, root))["read-sessions"]
        assert row.status is Status.PASS
        assert "1 file(s) end in a line cut short" in row.evidence[1]

    def test_a_last_line_cut_short_in_the_fixtures_is_not_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A fixture and a recording are written whole, so a cut line there is a line lost.
        repo = tmp_path / "repo"
        root = copy_claude_fixtures(repo / "conformance/fixtures/claude-code/projects")
        with (root / CLAUDE_SESSION).open("a", encoding="utf-8") as handle:
            handle.write('{"type": "user", "mess')
        report = run(
            make_options(
                tmp_path / "work",
                repo_root=repo,
                agents=(AgentSource.CLAUDE_CODE,),
                sources=("fixtures",),
                legs=("shapes",),
            )
        )
        row = _by_check(report)["read-sessions"]
        assert (row.status, row.source, row.point) == (
            Status.NOT_RUN,
            "fixtures",
            Point.CLAUDE_CODE,
        )
        assert "these files are not being written to" in row.evidence[0]
        assert report.exit_code == EXIT_NOT_RUN

    def test_a_sidecar_that_is_not_json_makes_the_scan_not_run(self, tmp_path: Path) -> None:
        root = copy_claude_fixtures(tmp_path / "sessions")
        (root / _SIDECAR).write_text("{", encoding="utf-8")
        row = _by_check(_run(tmp_path, AgentSource.CLAUDE_CODE, root))["read-sessions"]
        assert row.status is Status.NOT_RUN
        assert "1 subagent sidecar(s) (`agent-*.meta.json`) are not a JSON object" in row.evidence


_SUBAGENT_ROLLOUT = (
    "2026/01/04/rollout-2026-01-04T00-00-01-00000000-0000-7000-8000-000000000006.jsonl"
)


_IMAGE_STORE_ROLLOUT = (
    "2026/01/10/rollout-2026-01-10T00-00-01-00000000-0000-7000-8000-000000000019.jsonl"
)


class TestARolloutThatKeepsItsImagesElsewhereSaysSo:
    """Codex can keep a rollout's images in a store beside the sessions.

    The record then holds a stand-in picture and the line lists the stored
    image. The fixture holds two such lines. The tool counts the listed
    images with its own reader, so a conversion that stops naming them is a
    ``values`` row and not a pass.
    """

    def test_the_tools_reader_counts_the_listed_images(self, tmp_path: Path) -> None:
        root = copy_codex_fixtures(tmp_path / "sessions")
        assert stored_images(root / _IMAGE_STORE_ROLLOUT, AgentSource.CODEX) == 2
        assert stored_images(root / CODEX_ROLLOUT, AgentSource.CODEX) == 0
        assert stored_images(root / _IMAGE_STORE_ROLLOUT, AgentSource.CLAUDE_CODE) == 0
        assert stored_images(root / "absent.jsonl", AgentSource.CODEX) == 0

    def test_lists_of_the_wrong_kind_count_as_none_and_never_raise(self, tmp_path: Path) -> None:
        root = copy_codex_fixtures(tmp_path / "sessions")
        path = root / _IMAGE_STORE_ROLLOUT
        records = read_records(path)
        for images in ("made up", {"pointer": "/a"}, ["made up", 7, None], 3, None):
            records.append({"type": "response_item", "payload": "made up", "images": images})
        write_records(path, records)
        with path.open("a", encoding="utf-8") as handle:
            handle.write('[1, 2]\n"text"\n{"type": "response_item", "images": [{"poin')
        assert stored_images(path, AgentSource.CODEX) == 2

    def test_an_inherited_line_is_not_the_rollouts_own(self, tmp_path: Path) -> None:
        root = copy_codex_fixtures(tmp_path / "sessions")
        path = root / _SUBAGENT_ROLLOUT
        records = read_records(path)
        inherited = next(record for record in records if record.get("ordinal") == 2)
        own = next(record for record in records if record.get("ordinal") == 6)
        inherited["images"] = [{"pointer": "/payload/a"}]
        own["images"] = [{"pointer": "/payload/b"}, {"pointer": "/payload/c"}]
        write_records(path, records)
        assert stored_images(path, AgentSource.CODEX) == 2
        report = _run(tmp_path, AgentSource.CODEX, root)
        assert _by_check(report)["values"].status is Status.PASS, report.to_markdown()

    def test_the_fixture_passes_and_the_row_says_what_it_checked(self, tmp_path: Path) -> None:
        root = copy_codex_fixtures(tmp_path / "sessions")
        report = _run(tmp_path, AgentSource.CODEX, root)
        row = _by_check(report)["values"]
        assert row.status is Status.PASS, report.to_markdown()
        assert any(
            "1 rollout(s) list 2 image(s) kept in Codex's image store" in line
            for line in row.evidence
        )

    def test_a_conversion_that_stops_counting_them_is_drift(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def counts_none(record: object) -> int:
            return 0

        monkeypatch.setattr(codex_emitter, "stored_image_count", counts_none)
        root = copy_codex_fixtures(tmp_path / "sessions")
        report = _run(tmp_path, AgentSource.CODEX, root)
        rows = _by_check(report)
        assert _drift(report) == {"values"}, report.to_markdown()
        (line,) = [text for text in rows["values"].evidence if _IMAGE_STORE_ROLLOUT in text]
        assert "list 2 image(s) kept in Codex's image store" in line
        assert "the trajectory's `stored_image_count` says 0" in line
        assert f"{_DOMAIN}/codex_fidelity.py" in {fix.file for fix in rows["values"].fix_here}
        assert "stored_image_count" in _wheres(rows["values"])


class TestASubagentRolloutHoldsItsOwnTurnsOnly:
    """A forked Codex sub-agent's rollout opens with its parent's turns, which convert to nothing.

    The fixture states where its own history starts. The tool reads that
    boundary with its own reader, so a conversion that stops cutting there, or
    cuts somewhere else, is a ``values`` row and not a pass. The cut is planted
    where the ATIF v2 emitter takes it from.
    """

    def test_the_tools_reader_finds_the_boundary_and_both_sides_of_it(self, tmp_path: Path) -> None:
        root = copy_codex_fixtures(tmp_path / "sessions")
        found = own_history(root / _SUBAGENT_ROLLOUT, AgentSource.CODEX)
        assert found == OwnHistory(start=4, inherited=3, own_prompts=1)
        assert own_history(root / CODEX_ROLLOUT, AgentSource.CODEX) is None
        assert own_history(root / _SUBAGENT_ROLLOUT, AgentSource.CLAUDE_CODE) is None
        assert own_history(root / "absent.jsonl", AgentSource.CODEX) is None

    @pytest.mark.parametrize("marker", ["4", 4.0, True, None, [4], {"at": 4}])
    def test_a_marker_that_is_no_whole_number_is_no_boundary(
        self, tmp_path: Path, marker: object
    ) -> None:
        root = copy_codex_fixtures(tmp_path / "sessions")
        path = root / _SUBAGENT_ROLLOUT
        records = read_records(path)
        records[0]["payload"]["subagent_history_start_ordinal"] = marker
        write_records(path, records)
        assert own_history(path, AgentSource.CODEX) is None

    def test_records_of_the_wrong_kind_are_counted_and_never_raise(self, tmp_path: Path) -> None:
        root = copy_codex_fixtures(tmp_path / "sessions")
        path = root / _SUBAGENT_ROLLOUT
        records = read_records(path)
        records.append({"type": "response_item", "ordinal": "9", "payload": "made up"})
        records.append({"type": "response_item", "ordinal": 12, "payload": ["made up"]})
        write_records(path, records)
        with path.open("a", encoding="utf-8") as handle:
            handle.write('[1, 2]\n"text"\n{"type": "response_item", "ordinal": 13, "payl')
        assert own_history(path, AgentSource.CODEX) == OwnHistory(
            start=4, inherited=4, own_prompts=1
        )

    def test_a_conversion_that_keeps_the_parents_turns_is_drift(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def keeps_everything(_records: Sequence[Any]) -> list[bool] | None:
            """States no cut, as for a rollout that is not a sub-agent's."""
            return None

        monkeypatch.setattr(codex_emitter, "inherited_record_flags", keeps_everything)
        root = copy_codex_fixtures(tmp_path / "sessions")
        report = _run(tmp_path, AgentSource.CODEX, root)
        rows = _by_check(report)
        assert _drift(report) == {"values"}, report.to_markdown()
        (line,) = [text for text in rows["values"].evidence if _SUBAGENT_ROLLOUT in text]
        assert "2 user and system step(s) made from a message" in line
        assert "hold 1 such message(s)" in line
        assert "starts at ordinal 4, and 3 record(s) below it" in line
        assert [fix.file for fix in rows["values"].fix_here] == [
            f"{_DOMAIN}/v2/codex.py",
            f"{_DOMAIN}/codex_fidelity.py",
        ]
        assert "inherited_record_flags" in _wheres(rows["values"])

    def test_a_conversion_that_cuts_too_much_is_drift(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def cuts_the_own_prompt_too(records: Sequence[Any]) -> list[bool] | None:
            """Cuts the sub-agent's own prompt with the prefix: only its answer is left."""
            flags = inherited_record_flags(records)
            if flags is None:
                return None
            return [
                inherited or (isinstance(record, dict) and record.get("ordinal") == 6)
                for record, inherited in zip(records, flags, strict=True)
            ]

        monkeypatch.setattr(codex_emitter, "inherited_record_flags", cuts_the_own_prompt_too)
        root = copy_codex_fixtures(tmp_path / "sessions")
        report = _run(tmp_path, AgentSource.CODEX, root)
        assert "values" in _drift(report), report.to_markdown()
        (line,) = [
            text for text in _by_check(report)["values"].evidence if _SUBAGENT_ROLLOUT in text
        ]
        assert "0 user and system step(s) made from a message" in line
        assert "hold 1 such message(s)" in line

    def test_a_compaction_in_the_rollouts_own_history_is_no_prompt_of_its_parents(
        self, tmp_path: Path
    ) -> None:
        # A compaction is a system step no message made. Counted with the prompts, a
        # sub-agent that was compacted would read as one that kept a turn of its parent's.
        root = copy_codex_fixtures(tmp_path / "sessions")
        path = root / _SUBAGENT_ROLLOUT
        records = read_records(path)
        records.append(
            {
                "timestamp": "2026-01-04T00:00:09.000Z",
                "type": "compacted",
                "ordinal": 10,
                "payload": {"message": "A made-up summary.", "replacement_history": []},
            }
        )
        write_records(path, records)
        assert own_history(path, AgentSource.CODEX) == OwnHistory(
            start=4, inherited=3, own_prompts=1
        )
        report = _run(tmp_path, AgentSource.CODEX, root)
        assert report.exit_code == EXIT_PASS, report.to_markdown()
        values = _by_check(report)["values"]
        assert values.status is Status.PASS
        assert any(
            line.startswith("2 sub-agent rollout(s) state where their own history starts")
            for line in values.evidence
        )

    def test_the_fixture_as_it_is_passes_and_the_row_says_what_it_checked(
        self, tmp_path: Path
    ) -> None:
        root = copy_codex_fixtures(tmp_path / "sessions")
        report = _run(tmp_path, AgentSource.CODEX, root)
        assert report.exit_code == EXIT_PASS, report.to_markdown()
        assert any(
            line.startswith("2 sub-agent rollout(s) state where their own history starts")
            for line in _by_check(report)["values"].evidence
        )

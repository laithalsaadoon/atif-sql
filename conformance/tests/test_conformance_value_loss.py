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

from atif_conformance.model import Point, Result, Status
from atif_conformance.report import EXIT_DRIFT, EXIT_NOT_RUN, EXIT_PASS, Report
from atif_conformance.runner import run
from atif_converter.domain.agents import AgentSource

if TYPE_CHECKING:
    from collections.abc import Callable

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
    assert rows["price"].fix_here[0].file == f"{_DOMAIN}/claude_code_conversion.py"
    assert any(line.startswith("no agent step names a model") for line in rows["values"].evidence)
    # The conversion and the validator see nothing wrong, which is why the rows above exist.
    assert rows["convert"].status is Status.PASS
    assert rows["validate"].status is Status.PASS


def test_a_renamed_text_member_of_a_codex_message_block(tmp_path: Path) -> None:
    root = copy_codex_fixtures(tmp_path / "sessions")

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
    assert "no user or system step carries text" in lost
    assert rows["values"].fix_here[0].file == f"{_DOMAIN}/codex_conversion.py"
    assert rows["validate"].status is Status.PASS


def test_renamed_members_of_a_codex_token_count(tmp_path: Path) -> None:
    root = copy_codex_fixtures(tmp_path / "sessions")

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
    assert [fix.file for fix in rows["content-blocks"].fix_here] == [
        f"{_DOMAIN}/claude_code_conversion.py"
    ]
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
    assert f"{_DOMAIN}/claude_code_conversion.py" in {fix.file for fix in rows["keys"].fix_here}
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

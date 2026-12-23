# SPDX-License-Identifier: Apache-2.0

"""Session sources: what counts as a session, what goes with it, and what is not a finding."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from conformance_helpers import (
    CLAUDE_FIXTURES,
    copy_claude_fixtures,
    copy_codex_fixtures,
    make_options,
    write_records,
)

from atif_conformance.model import NotRun, SessionSet
from atif_conformance.sessions import session_set_from_root
from atif_conformance.sources import fixtures, local
from atif_converter.domain.agents import AgentSource


def _set(outcome: SessionSet | NotRun | None) -> SessionSet:
    assert isinstance(outcome, SessionSet), outcome
    return outcome


def test_the_fixtures_source_hands_over_both_agents(tmp_path: Path) -> None:
    options = make_options(tmp_path)
    claude = _set(fixtures.CLAUDE_CODE.collect(options))
    codex = _set(fixtures.CODEX.collect(options))
    assert (claude.agent, claude.source) == (AgentSource.CLAUDE_CODE, "fixtures")
    assert len(claude.sessions) == 7
    assert len(claude.files) == 11, "seven sessions and four subagent side files"
    assert (codex.agent, len(codex.sessions), len(codex.files)) == (AgentSource.CODEX, 10, 10)
    assert claude.description.endswith("under conformance/fixtures/claude-code/projects")
    assert fixtures.CLAUDE_CODE.offline
    assert fixtures.CODEX.offline


def test_a_side_file_belongs_to_its_session_and_is_not_one(tmp_path: Path) -> None:
    root = copy_claude_fixtures(tmp_path / "projects")
    found = _set(session_set_from_root(AgentSource.CLAUDE_CODE, "local", root))
    side = [transcript.path for transcript in found.files if transcript.path not in found.sessions]
    assert [path.name for path in side] == [
        "agent-a1.jsonl",
        "agent-b1.jsonl",
        "agent-c1.jsonl",
        "agent-f1.jsonl",
    ]
    assert all(len(path.relative_to(root).parts) == 2 for path in found.sessions)


@pytest.mark.parametrize("under", ["", "-home-dev-example"])
def test_a_file_a_connector_saved_under_the_root_is_no_session_and_no_side_file(
    tmp_path: Path, under: str
) -> None:
    """Claude Code 2.1.354 saves connector files in ``connector-downloads`` under the root.

    Such a file can be named ``*.jsonl`` and is not a transcript. It sits in a
    directory of its own below that folder, so it is deeper than a session
    file and under no session's side directory, whether the folder is the
    root's or a project's: the set hands over neither its path nor its lines.
    """
    root = copy_claude_fixtures(tmp_path / "projects")
    before = _set(session_set_from_root(AgentSource.CLAUDE_CODE, "local", root))
    saved = root / under / "connector-downloads" / "00000000-0000-4000-8000-00000000000a"
    saved.mkdir(parents=True)
    (saved / "download-0000000a.jsonl").write_text('{"made-up": "not a record"}\n', "utf-8")
    after = _set(session_set_from_root(AgentSource.CLAUDE_CODE, "local", root))
    assert after.sessions == before.sessions
    assert [file.path for file in after.files] == [file.path for file in before.files]


def test_newest_keeps_the_most_recent_sessions_and_only_their_side_files(tmp_path: Path) -> None:
    root = copy_claude_fixtures(tmp_path / "projects")
    project = root / "-home-dev-example"
    newer = project / "00000000-0000-7000-8000-000000000002.jsonl"
    for session in project.glob("*.jsonl"):
        os.utime(session, (1_000, 1_000))
    os.utime(newer, (2_000, 2_000))
    found = _set(session_set_from_root(AgentSource.CLAUDE_CODE, "local", root, newest=1))
    assert found.sessions == (newer,)
    assert [transcript.path for transcript in found.files] == [newer]
    assert "the 1 newest of 7" in found.description


def test_every_codex_rollout_is_a_session(tmp_path: Path) -> None:
    root = copy_codex_fixtures(tmp_path / "sessions")
    write_records(root / "2026" / "01" / "01" / "notes.jsonl", [{"type": "not a rollout"}])
    found = _set(session_set_from_root(AgentSource.CODEX, "local", root))
    assert len(found.sessions) == 10
    assert all(path.name.startswith("rollout-") for path in found.sessions)
    assert [path.name.endswith(".jsonl.zst") for path in found.sessions] == [
        False,
        False,
        True,
        False,
        False,
        False,
        False,
        False,
        False,
        False,
    ]


def test_a_missing_or_empty_root_is_not_run_with_the_reason(tmp_path: Path) -> None:
    missing = session_set_from_root(AgentSource.CLAUDE_CODE, "local", tmp_path / "nowhere")
    assert isinstance(missing, NotRun)
    assert "not a directory" in missing.reason
    (tmp_path / "empty").mkdir()
    empty = session_set_from_root(AgentSource.CLAUDE_CODE, "local", tmp_path / "empty")
    assert isinstance(empty, NotRun)
    assert "no session file" in empty.reason


@pytest.mark.skipif(os.geteuid() == 0, reason="root lists a directory whatever its mode")
def test_a_directory_that_cannot_be_listed_makes_the_set_not_run(tmp_path: Path) -> None:
    root = copy_claude_fixtures(tmp_path / "projects")
    locked = root / "-locked"
    locked.mkdir()
    locked.chmod(0o000)
    try:
        outcome = session_set_from_root(AgentSource.CLAUDE_CODE, "local", root)
    finally:
        locked.chmod(0o700)
    assert isinstance(outcome, NotRun)
    assert "could not be listed" in outcome.reason


def test_the_local_source_reads_the_directory_it_is_given_in_place(tmp_path: Path) -> None:
    root = copy_claude_fixtures(tmp_path / "projects")
    before = sorted(path.relative_to(root) for path in root.rglob("*"))
    found = _set(local.CLAUDE_CODE.collect(make_options(tmp_path / "work", claude_dir=root)))
    assert found.root == root
    assert found.source == "local"
    assert sorted(path.relative_to(root) for path in root.rglob("*")) == before
    assert not local.CLAUDE_CODE.offline, "a pull request never reads a developer's sessions"


def test_a_default_local_directory_that_does_not_exist_is_not_a_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "no-claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "no-codex"))
    options = make_options(tmp_path / "work")
    assert local.CLAUDE_CODE.collect(options) is None
    assert local.CODEX.collect(options) is None


def test_a_local_source_asked_for_by_name_says_when_it_has_no_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "no-claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "no-codex"))
    options = make_options(tmp_path / "work", named_sources=("local",))
    claude = local.CLAUDE_CODE.collect(options)
    codex = local.CODEX.collect(options)
    assert isinstance(claude, NotRun)
    assert isinstance(codex, NotRun)
    assert f"{tmp_path / 'no-claude' / 'projects'} is not a directory" in claude.reason
    assert "--claude-dir" in claude.reason
    assert "--codex-dir" in codex.reason


def test_the_default_local_directories_follow_the_agents_own_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    assert local.default_claude_dir() == tmp_path / "claude" / "projects"
    assert local.default_codex_dir() == tmp_path / "codex" / "sessions"
    copy_claude_fixtures(tmp_path / "claude" / "projects")
    found = _set(local.CLAUDE_CODE.collect(make_options(tmp_path / "work")))
    assert len(found.sessions) == len(list(CLAUDE_FIXTURES.glob("*/*.jsonl")))

# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the ``atif-sql cron`` subcommand group (atif_cli.cron).

The parse functions are pure, so these tests feed them synthetic log lines /
probe results and never touch a live cron, crontab, or lock. The command-level
tests run against a tmp scripts/ tree via ``--script``, or name it in a fake
crontab; an autouse fixture answers "no crontab" for every test that does not
supply one, so no test reads the crontab of the account that runs the suite.
A second one fails any test that reaches the run directory of the checkout the
suite runs from, where a cron may be running the lanes for real.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import typing
from pathlib import Path
from typing import Any

import pytest

import atif_cli.cron as cron_mod
from atif_cli.app import app
from atif_cli.cron import (
    EMBED_LANE_COMMAND,
    LANE_ALIASES,
    LANES,
    LLM_LANE_COMMAND,
    REMOVED_LANES,
    LaneRun,
    cost_note,
    crontab_block,
    install,
    lock_state,
    log_files,
    parse_last_runs,
    scripts_in_crontab,
    status,
)
from atif_cli.errors import EXIT_CODES
from atif_cli.output import OutputFormat

#: Repository root: `packages/atif-cli/tests/` -> three parents up.
ROOT = Path(__file__).resolve().parents[3]
REFRESH_SCRIPT = ROOT / "scripts" / "atif-sql-refresh.sh"


@pytest.fixture(autouse=True)
def no_crontab(monkeypatch: pytest.MonkeyPatch) -> None:
    """Answer "this user has no crontab" unless a test installs its own reader."""
    monkeypatch.setattr(cron_mod, "_read_crontab", lambda: None)


#: The real reader, kept for the tests of the reader itself.
READ_CRONTAB = cron_mod._read_crontab


@pytest.fixture(autouse=True)
def no_live_run_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail a test that probes a lane lock of the checkout the suite runs from.

    That checkout can be the one a crontab runs the lanes from. Probing a
    lock there takes it for an instant, which can cost a lane its tick, and
    reading its log would put real lane output into a test failure. The run
    directory override is cleared too, so no test follows one from the
    environment of whoever runs the suite.
    """
    monkeypatch.delenv(cron_mod.RUN_DIR_ENV, raising=False)
    live_run_dir = REFRESH_SCRIPT.parent / ".run"
    probe_lock = cron_mod._probe_lock

    def probe_outside_the_checkout(lock_path: Path) -> bool:
        assert live_run_dir not in lock_path.parents, (
            f"a cron test probed {lock_path}, a lock of the checkout the suite runs from"
        )
        return probe_lock(lock_path)

    monkeypatch.setattr(cron_mod, "_probe_lock", probe_outside_the_checkout)


def fake_crontab(monkeypatch: pytest.MonkeyPatch, text: str | None) -> None:
    """Make ``crontab -l`` answer ``text`` (``None`` = no crontab) for this test."""
    monkeypatch.setattr(cron_mod, "_read_crontab", lambda: text)


class TestSurface:
    def test_cron_group_registered_on_app(self) -> None:
        assert app["cron"] is not None

    def test_install_and_status_registered(self) -> None:
        cron = app["cron"]
        assert cron["install"] is not None
        assert cron["status"] is not None


class TestCrontabBlock:
    def test_one_line_per_lane_with_schedule_script_and_log(self) -> None:
        block = crontab_block(Path("/repo/scripts/atif-sql-refresh.sh"), Path("/repo/log"))
        lines = block.splitlines()
        assert len(lines) == len(LANES) == 3
        for line, (lane, schedule) in zip(lines, LANES, strict=True):
            assert line.startswith(schedule)
            assert f"/repo/scripts/atif-sql-refresh.sh {lane} " in line
            assert line.endswith(">> /repo/log 2>&1")

    def test_schedules_match_contract(self) -> None:
        # CONTRACT-V2 §Cron: materialize */10, llm nightly 10:20Z, lake
        # compact nightly 03:40 (the structural :17 lane was removed
        # 2026-09-27).
        assert dict(LANES) == {
            "materialize": "*/10 * * * *",
            "llm": "20 10 * * *",
            "compact": "40 3 * * *",
        }

    def test_removed_lanes_are_not_scheduled(self) -> None:
        assert dict(REMOVED_LANES) == {"structural": "2026-09-27"}
        assert not set(dict(REMOVED_LANES)) & set(dict(LANES))

    def test_block_never_contains_crontab_write(self) -> None:
        block = crontab_block(Path("/s.sh"), Path("/l"))
        assert "crontab" not in block  # print-only; the human pastes it


class TestParseLastRuns:
    # A tuple: immutable class attribute (RUF012-clean by construction).
    _LOG = (
        "2026-08-23T10:00:01+00:00 interactive: materialize ok",
        "2026-08-23T10:00:02+00:00 refresh complete (mode=materialize, exit=0)",
        "2026-08-23T10:10:02+00:00 refresh complete (mode=materialize, exit=1)",
        "2026-08-23T10:17:00+00:00 [structural] lane removed 2026-09-27; delete the :17 line",
        "2026-08-23T10:20:00+00:00 skip[llm]: a llm run is already going (pid 4242)",
        "2026-08-23T11:20:00+00:00 refresh complete (mode=llm, exit=0)",
    )

    def test_last_completion_wins_per_lane(self) -> None:
        runs = parse_last_runs(self._LOG)
        assert runs["materialize"]["complete"] == LaneRun(
            timestamp="2026-08-23T10:10:02+00:00", exit_code=1
        )
        assert runs["llm"]["complete"] == LaneRun(
            timestamp="2026-08-23T11:20:00+00:00", exit_code=0
        )

    def test_skip_lines_parse_separately_from_completions(self) -> None:
        runs = parse_last_runs(self._LOG)
        assert runs["llm"]["skip"] == "2026-08-23T10:20:00+00:00"
        assert "skip" not in runs.get("materialize", {})

    def test_lane_with_no_events_is_absent(self) -> None:
        runs = parse_last_runs(self._LOG)
        assert "structural" not in runs  # the removal line is not a completion

    def test_empty_log(self) -> None:
        assert parse_last_runs([]) == {}


class TestLockState:
    def test_acquired_probe_means_idle(self) -> None:
        assert lock_state(probe_acquired=True, pidfile_text="123\n") == (False, None)

    def test_held_lock_names_holder_pid(self) -> None:
        assert lock_state(probe_acquired=False, pidfile_text="4242\n") == (True, 4242)

    def test_held_lock_with_missing_pidfile(self) -> None:
        assert lock_state(probe_acquired=False, pidfile_text=None) == (True, None)

    def test_held_lock_with_garbage_pidfile(self) -> None:
        assert lock_state(probe_acquired=False, pidfile_text="not-a-pid") == (True, None)


@pytest.fixture
def scripts_tree(tmp_path: Path) -> Path:
    """A tmp scripts/ tree with a refresh script and a populated .run/ dir."""
    scripts = tmp_path / "scripts"
    run_dir = scripts / ".run"
    run_dir.mkdir(parents=True)
    script = scripts / "atif-sql-refresh.sh"
    script.write_text("#!/usr/bin/env bash\n")
    (run_dir / "atif-sql-refresh.log").write_text(
        "2026-08-23T10:10:02+00:00 refresh complete (mode=materialize, exit=0)\n"
        "2026-08-23T10:20:00+00:00 skip[llm]: a llm run is already going (pid 4242)\n"
    )
    return script


class TestInstallCommand:
    def test_prints_block_for_explicit_script(
        self, scripts_tree: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        install(script=scripts_tree)
        out = capsys.readouterr().out
        assert str(scripts_tree) in out
        assert "*/10 * * * *" in out
        assert "20 10 * * *" in out
        assert "crontab -l" in out  # points the human at the check-first step
        assert "structural lane was removed 2026-09-27" in out
        assert "atif-sql-refresh.sh structural" not in out

    def test_the_block_says_which_lanes_spend_above_the_lines(
        self, scripts_tree: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The cost is in what a reader copies, before the first crontab line, as comments."""
        install(script=scripts_tree)
        lines = capsys.readouterr().out.splitlines()
        first_lane_line = next(i for i, line in enumerate(lines) if not line.startswith("#"))
        note = "\n".join(lines[:first_lane_line])
        assert "two of these lanes can call a paid model, unattended" in note
        assert "which calls paid models on the host ATIF_SQL_LLM_HOST names" in note
        assert f"`atif-sql {EMBED_LANE_COMMAND}`" in note
        assert f"`atif-sql {LLM_LANE_COMMAND}`" in note
        assert "neither bounds what this lane spends" in note
        assert "compact      Calls no model." in note
        assert all(line.startswith("#") for line in cost_note().splitlines())
        # Nothing but comments and the lane lines: the block still pastes as a crontab.
        assert [line.split()[-4] for line in lines[first_lane_line:]] == [lane for lane, _ in LANES]

    def test_the_cost_note_names_what_the_refresh_script_runs(self) -> None:
        """Each command the note prints is a line of the real script, in the lane it names."""
        script = REFRESH_SCRIPT.read_text()
        embed_line = f'"$ATIF_SQL" {EMBED_LANE_COMMAND} '
        llm_line = f'"$ATIF_SQL" {LLM_LANE_COMMAND} '
        assert script.count(embed_line) == 1
        assert script.count(llm_line) == 1
        materialize_lane = script[script.index("run_materialize() {") : script.index("run_llm() {")]
        assert "run_embed_piggyback" in materialize_lane
        llm_lane = script[script.index("run_llm() {") : script.index("run_codex_materialize() {")]
        assert llm_line in llm_lane
        # The Codex pass does not embed, which is why the note says "a Claude Code corpus".
        codex_pass = script[script.index("run_codex_materialize() {") :]
        assert '"$ATIF_SQL" embed' not in codex_pass
        # The ceilings the note calls out of reach are the ones on the line.
        assert "--max-sessions 1000000 --max-cost-usd 1000000" in LLM_LANE_COMMAND

    def test_discovers_repo_script_by_default(self, capsys: pytest.CaptureFixture[str]) -> None:
        # The editable install resolves back into this worktree, whose
        # scripts/atif-sql-refresh.sh this task ships.
        install()
        out = capsys.readouterr().out
        assert "scripts/atif-sql-refresh.sh materialize" in out


class TestStatusCommand:
    def test_json_payload_reports_lanes_locks_and_log(
        self, scripts_tree: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        status(script=scripts_tree, fmt=OutputFormat.JSON)
        payload = json.loads(capsys.readouterr().out)
        lanes = {lane["lane"]: lane for lane in payload["lanes"]}
        assert set(lanes) == {"materialize", "llm", "compact"}
        # No lock files exist in the tmp tree -> every lane idle.
        assert all(not lane["lock_held"] for lane in lanes.values())
        assert lanes["materialize"]["last_complete"] == {
            "timestamp": "2026-08-23T10:10:02+00:00",
            "exit": 0,
        }
        assert lanes["llm"]["last_complete"] is None
        assert lanes["llm"]["last_skip"] == "2026-08-23T10:20:00+00:00"
        assert payload["tail"], "tail should carry the trailing log lines"

    def test_table_output_on_explicit_table_format(
        self, scripts_tree: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        status(script=scripts_tree, fmt=OutputFormat.TABLE)
        out = capsys.readouterr().out
        assert "materialize" in out
        assert "idle" in out
        assert "never" in out  # llm has no completion yet

    def test_missing_log_reports_all_lanes_never_run(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        script = tmp_path / "scripts" / "atif-sql-refresh.sh"
        script.parent.mkdir(parents=True)
        script.write_text("#!/usr/bin/env bash\n")
        status(script=script, fmt=OutputFormat.JSON)
        payload = json.loads(capsys.readouterr().out)
        assert all(lane["last_complete"] is None for lane in payload["lanes"])
        assert payload["tail"] == []

    def test_held_lock_reported_with_holder_pid(
        self, scripts_tree: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import fcntl

        run_dir = scripts_tree.parent / ".run"
        (run_dir / "atif-sql-refresh-llm.pid").write_text("4242\n")
        with (run_dir / "atif-sql-refresh-llm.lock").open("w") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
            status(script=scripts_tree, fmt=OutputFormat.JSON)
        payload = json.loads(capsys.readouterr().out)
        llm = next(lane for lane in payload["lanes"] if lane["lane"] == "llm")
        assert llm["lock_held"] is True
        assert llm["holder_pid"] == 4242


class TestResolveScriptError:
    def test_undiscoverable_script_exits_invalid_input(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(cron_mod, "_scripts_dir", lambda: None)
        with pytest.raises(SystemExit) as excinfo:
            install()
        assert excinfo.value.code == EXIT_CODES["invalid_input"]
        assert "pass --script" in capsys.readouterr().err


class TestScriptsInCrontab:
    _HOME = Path("/home/dev")

    def test_install_block_round_trips(self) -> None:
        # What `cron install` prints is what `cron status` must find again.
        script = Path("/repo/scripts/atif-sql-refresh.sh")
        block = crontab_block(script, Path("/repo/scripts/.run/atif-sql-refresh.cron.log"))
        assert scripts_in_crontab(block, home=self._HOME) == [script]

    def test_one_script_named_by_several_lanes_is_listed_once(self) -> None:
        crontab = (
            "*/10 * * * * /repo/scripts/atif-sql-refresh.sh materialize >> /tmp/l 2>&1\n"
            "20 10 * * * /repo/scripts/atif-sql-refresh.sh llm >> /tmp/l 2>&1\n"
        )
        assert scripts_in_crontab(crontab, home=self._HOME) == [
            Path("/repo/scripts/atif-sql-refresh.sh")
        ]

    def test_two_checkouts_are_both_listed_in_line_order(self) -> None:
        crontab = (
            "*/10 * * * * /b/scripts/atif-sql-refresh.sh materialize\n"
            "20 10 * * * /a/scripts/atif-sql-refresh.sh llm\n"
        )
        assert scripts_in_crontab(crontab, home=self._HOME) == [
            Path("/b/scripts/atif-sql-refresh.sh"),
            Path("/a/scripts/atif-sql-refresh.sh"),
        ]

    def test_comments_other_jobs_and_settings_are_ignored(self) -> None:
        crontab = (
            "# */10 * * * * /old/scripts/atif-sql-refresh.sh materialize\n"
            "MAILTO=dev@example.com\n"
            "\n"
            "0 4 * * * /usr/local/bin/backup --all\n"
            "5 4 * * * /repo/scripts/atif-sql-refresh-selftest.sh\n"
        )
        assert scripts_in_crontab(crontab, home=self._HOME) == []

    def test_a_removed_lane_line_is_not_a_lane_line(self) -> None:
        # A leftover line for a lane the script no longer runs can sit in a
        # checkout nothing else uses; it does not say where the lanes log.
        crontab = "17 * * * * /old/scripts/atif-sql-refresh.sh structural >> /tmp/l 2>&1\n"
        assert scripts_in_crontab(crontab, home=self._HOME) == []

    def test_script_named_without_a_lane_is_ignored(self) -> None:
        crontab = "0 5 * * * cat /repo/scripts/atif-sql-refresh.sh > /dev/null\n"
        assert scripts_in_crontab(crontab, home=self._HOME) == []

    def test_environment_prefix_and_wrapper_before_the_script(self) -> None:
        crontab = (
            "*/10 * * * * ATIF_SQL_EXTRA_CONFIG_DIRS=/x:/y nice -n 10 "
            "/repo/scripts/atif-sql-refresh.sh materialize >> /tmp/l 2>&1\n"
        )
        assert scripts_in_crontab(crontab, home=self._HOME) == [
            Path("/repo/scripts/atif-sql-refresh.sh")
        ]

    def test_quoted_path_with_a_space(self) -> None:
        crontab = '40 3 * * * "/my repo/scripts/atif-sql-refresh.sh" compact\n'
        assert scripts_in_crontab(crontab, home=self._HOME) == [
            Path("/my repo/scripts/atif-sql-refresh.sh")
        ]

    @pytest.mark.parametrize(
        "spelling",
        [
            "~/repo/scripts/atif-sql-refresh.sh",
            "$HOME/repo/scripts/atif-sql-refresh.sh",
            "${HOME}/repo/scripts/atif-sql-refresh.sh",
            # cron starts every job in the home directory.
            "repo/scripts/atif-sql-refresh.sh",
        ],
    )
    def test_home_relative_spellings_resolve_under_home(self, spelling: str) -> None:
        crontab = f"*/10 * * * * {spelling} materialize\n"
        assert scripts_in_crontab(crontab, home=self._HOME) == [
            self._HOME / "repo/scripts/atif-sql-refresh.sh"
        ]

    def test_unbalanced_quote_elsewhere_on_the_line_still_parses(self) -> None:
        crontab = "*/10 * * * * /repo/scripts/atif-sql-refresh.sh materialize # don't page\n"
        assert scripts_in_crontab(crontab, home=self._HOME) == [
            Path("/repo/scripts/atif-sql-refresh.sh")
        ]

    def test_empty_crontab(self) -> None:
        assert scripts_in_crontab("", home=self._HOME) == []

    @pytest.mark.parametrize("spelling", sorted(LANE_ALIASES))
    def test_the_scripts_other_spellings_of_a_lane_are_lane_lines(self, spelling: str) -> None:
        crontab = f"*/10 * * * * /repo/scripts/atif-sql-refresh.sh {spelling} >> /tmp/l 2>&1\n"
        assert scripts_in_crontab(crontab, home=self._HOME) == [
            Path("/repo/scripts/atif-sql-refresh.sh")
        ]

    def test_every_spelling_the_script_accepts_for_a_lane_is_known(self) -> None:
        # The script's own `case` is the source: `name|alias) MODE=name ;;`.
        accepted: dict[str, str] = {}
        for match in re.finditer(
            r"^\s*([\w|-]+)\)\s+MODE=(\w+) ;;$", REFRESH_SCRIPT.read_text(), re.MULTILINE
        ):
            for spelling in match[1].split("|"):
                accepted[spelling] = match[2]
        lanes = {lane for lane, _ in LANES}
        assert set(accepted.values()) == lanes
        assert accepted == {**{lane: lane for lane in lanes}, **LANE_ALIASES}

    @pytest.mark.parametrize(
        "command",
        [
            "/repo/scripts/atif-sql-refresh.sh materialize>>/tmp/l 2>&1",
            "/repo/scripts/atif-sql-refresh.sh materialize; true",
            "/repo/scripts/atif-sql-refresh.sh materialize&& echo done",
            "/repo/scripts/atif-sql-refresh.sh materialize|logger -t atif",
            "(/repo/scripts/atif-sql-refresh.sh materialize)",
            "bash -lc '/repo/scripts/atif-sql-refresh.sh materialize'",
            'sh -c "/repo/scripts/atif-sql-refresh.sh materialize >> /tmp/l 2>&1"',
            # An apostrophe the shell lexer cannot pair: operators still end the word.
            "/repo/scripts/atif-sql-refresh.sh materialize>>/tmp/l # don't page",
        ],
    )
    def test_lane_name_ends_where_the_shell_ends_the_word(self, command: str) -> None:
        assert scripts_in_crontab(f"*/10 * * * * {command}\n", home=self._HOME) == [
            Path("/repo/scripts/atif-sql-refresh.sh")
        ]

    def test_a_word_that_only_starts_with_a_lane_name_is_not_a_lane(self) -> None:
        crontab = "*/10 * * * * /repo/scripts/atif-sql-refresh.sh materialize-all\n"
        assert scripts_in_crontab(crontab, home=self._HOME) == []

    @pytest.mark.parametrize(
        ("command", "expected"),
        [
            ("cd /repo && scripts/atif-sql-refresh.sh materialize", "/repo/scripts"),
            ("cd /repo; ./scripts/atif-sql-refresh.sh materialize", "/repo/scripts"),
            ("cd ~/repo && scripts/atif-sql-refresh.sh materialize", "/home/dev/repo/scripts"),
            (
                "cd repo && cd scripts && ./atif-sql-refresh.sh materialize",
                "/home/dev/repo/scripts",
            ),
            ("bash -c 'cd /repo/scripts && ./atif-sql-refresh.sh llm'", "/repo/scripts"),
            # A bare `cd` goes home, and an absolute path ignores every `cd`.
            ("cd /tmp && cd && repo/scripts/atif-sql-refresh.sh llm", "/home/dev/repo/scripts"),
            ("cd /tmp && /repo/scripts/atif-sql-refresh.sh compact", "/repo/scripts"),
        ],
    )
    def test_relative_path_resolves_where_a_cd_on_the_line_leaves_the_shell(
        self, command: str, expected: str
    ) -> None:
        assert scripts_in_crontab(f"*/10 * * * * {command}\n", home=self._HOME) == [
            Path(expected) / "atif-sql-refresh.sh"
        ]


class TestStatusFindsTheScript:
    """``cron status`` without ``--script``: the crontab's lane lines, then the install."""

    def test_script_comes_from_the_crontab_lane_lines(
        self,
        scripts_tree: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # No repo checkout around the install, as under `uv tool install`.
        monkeypatch.setattr(cron_mod, "_scripts_dir", lambda: None)
        fake_crontab(monkeypatch, crontab_block(scripts_tree, scripts_tree.parent / "cron.log"))
        status(fmt=OutputFormat.JSON)
        payload = json.loads(capsys.readouterr().out)
        assert payload["log"] == str(scripts_tree.parent / ".run" / "atif-sql-refresh.log")
        lanes = {lane["lane"]: lane for lane in payload["lanes"]}
        assert lanes["materialize"]["last_complete"] == {
            "timestamp": "2026-08-23T10:10:02+00:00",
            "exit": 0,
        }

    def test_crontab_wins_over_the_checkout_around_the_install(
        self,
        scripts_tree: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # The crontab names the script whose lanes really run; a checkout the
        # CLI happens to be installed from may be armed nowhere.
        fake_crontab(monkeypatch, f"*/10 * * * * {scripts_tree} materialize\n")
        status(fmt=OutputFormat.JSON)
        payload = json.loads(capsys.readouterr().out)
        assert payload["log"] == str(scripts_tree.parent / ".run" / "atif-sql-refresh.log")

    def test_explicit_script_wins_and_the_crontab_is_not_read(
        self,
        scripts_tree: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        def unread() -> str | None:
            pytest.fail("--script was given; the crontab must not be read")

        monkeypatch.setattr(cron_mod, "_read_crontab", unread)
        status(script=scripts_tree, fmt=OutputFormat.JSON)
        assert json.loads(capsys.readouterr().out)["log"].startswith(str(scripts_tree.parent))

    def test_no_crontab_falls_back_to_the_checkout_around_the_install(
        self,
        scripts_tree: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # The tmp tree stands in for the checkout the CLI is installed from.
        monkeypatch.setattr(cron_mod, "_scripts_dir", lambda: scripts_tree.parent)
        fake_crontab(monkeypatch, None)
        status(fmt=OutputFormat.JSON)
        payload = json.loads(capsys.readouterr().out)
        assert payload["log"] == str(scripts_tree.parent / ".run" / "atif-sql-refresh.log")

    def test_crontab_line_for_a_script_that_is_gone_falls_back(
        self,
        scripts_tree: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(cron_mod, "_scripts_dir", lambda: scripts_tree.parent)
        gone = tmp_path / "deleted-checkout" / "scripts" / "atif-sql-refresh.sh"
        fake_crontab(monkeypatch, f"*/10 * * * * {gone} materialize\n")
        status(fmt=OutputFormat.JSON)
        payload = json.loads(capsys.readouterr().out)
        assert payload["log"] == str(scripts_tree.parent / ".run" / "atif-sql-refresh.log")

    def test_one_script_spelled_two_ways_is_one_script(
        self,
        scripts_tree: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # One checkout, named with a `..` on one line and through a symlink
        # on another: one script, one run directory, nothing to choose.
        monkeypatch.setattr(cron_mod, "_scripts_dir", lambda: None)
        dotted = scripts_tree.parent / ".." / "scripts" / "atif-sql-refresh.sh"
        link = tmp_path / "checkout-link"
        link.symlink_to(scripts_tree.parent.parent, target_is_directory=True)
        linked = link / "scripts" / "atif-sql-refresh.sh"
        fake_crontab(
            monkeypatch,
            f"*/10 * * * * {scripts_tree} materialize\n"
            f"20 10 * * * {dotted} llm\n"
            f"40 3 * * * {linked} compact\n",
        )
        status(fmt=OutputFormat.JSON)
        payload = json.loads(capsys.readouterr().out)
        # The first spelling names the log.
        assert payload["log"] == str(scripts_tree.parent / ".run" / "atif-sql-refresh.log")

    def test_one_script_linked_into_two_directories_is_two(
        self,
        scripts_tree: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # The script keeps its run directory beside the path it was started
        # as, so a link to it in another directory logs somewhere else.
        elsewhere = tmp_path / "elsewhere" / "atif-sql-refresh.sh"
        elsewhere.parent.mkdir()
        elsewhere.symlink_to(scripts_tree)
        fake_crontab(
            monkeypatch,
            f"*/10 * * * * {scripts_tree} materialize\n20 10 * * * {elsewhere} llm\n",
        )
        with pytest.raises(SystemExit) as excinfo:
            status(fmt=OutputFormat.JSON)
        assert excinfo.value.code == EXIT_CODES["invalid_input"]
        err = capsys.readouterr().err
        assert str(scripts_tree) in err
        assert str(elsewhere) in err

    def test_run_dir_variable_in_the_environment_names_the_run_directory(
        self,
        scripts_tree: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # The script reads the same variable, so lanes started with it write
        # their locks and log there and not beside the script.
        moved = tmp_path / "moved-run"
        moved.mkdir()
        _write_log(
            moved / "atif-sql-refresh.log",
            "2026-08-24T03:50:00+00:00 refresh complete (mode=compact, exit=0)",
        )
        monkeypatch.setenv("ATIF_SQL_REFRESH_RUN_DIR", str(moved))
        status(script=scripts_tree, fmt=OutputFormat.JSON)
        payload = json.loads(capsys.readouterr().out)
        assert payload["log"] == str(moved / "atif-sql-refresh.log")
        lanes = {lane["lane"]: lane for lane in payload["lanes"]}
        assert lanes["compact"]["last_complete"] == {
            "timestamp": "2026-08-24T03:50:00+00:00",
            "exit": 0,
        }
        # Nothing is read from beside the script.
        assert lanes["materialize"]["last_complete"] is None

    def test_no_crontab_and_no_checkout_exits_invalid_input(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(cron_mod, "_scripts_dir", lambda: None)
        fake_crontab(monkeypatch, "0 4 * * * /usr/local/bin/backup --all\n")
        with pytest.raises(SystemExit) as excinfo:
            status(fmt=OutputFormat.JSON)
        assert excinfo.value.code == EXIT_CODES["invalid_input"]
        err = capsys.readouterr().err
        assert "crontab" in err
        assert "pass --script" in err

    def test_two_armed_scripts_exit_invalid_input_naming_both(
        self,
        scripts_tree: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        other = tmp_path / "other" / "scripts" / "atif-sql-refresh.sh"
        other.parent.mkdir(parents=True)
        other.write_text("#!/usr/bin/env bash\n")
        fake_crontab(
            monkeypatch,
            f"*/10 * * * * {scripts_tree} materialize\n20 10 * * * {other} llm\n",
        )
        with pytest.raises(SystemExit) as excinfo:
            status(fmt=OutputFormat.JSON)
        assert excinfo.value.code == EXIT_CODES["invalid_input"]
        err = capsys.readouterr().err
        assert str(scripts_tree) in err
        assert str(other) in err
        assert "pass --script" in err

    def test_install_does_not_read_the_crontab(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # `install` prints the block for THIS checkout; what is already armed
        # is the reader's to compare, with `crontab -l`.
        def unread() -> str | None:
            pytest.fail("cron install must not read the crontab")

        monkeypatch.setattr(cron_mod, "_read_crontab", unread)
        install()
        assert str(REFRESH_SCRIPT) in capsys.readouterr().out


class TestReadCrontab:
    """The one impure piece: ``crontab -l`` through a stand-in binary on PATH."""

    @staticmethod
    def _stand_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str | None) -> None:
        """Put a ``crontab`` running ``body`` alone on PATH (``None`` = no binary)."""
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        if body is not None:
            binary = bin_dir / "crontab"
            binary.write_text(f"#!/bin/sh\n{body}\n")
            binary.chmod(0o755)
        monkeypatch.setenv("PATH", str(bin_dir))

    def test_returns_the_listing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self._stand_in(
            tmp_path,
            monkeypatch,
            '[ "$1" = -l ] && [ "$#" = 1 ] && echo "*/10 * * * * /s.sh materialize"',
        )
        assert READ_CRONTAB() == "*/10 * * * * /s.sh materialize\n"

    def test_user_without_a_crontab_is_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # What cron prints for an account that never installed one.
        self._stand_in(tmp_path, monkeypatch, 'echo "no crontab for dev" >&2; exit 1')
        assert READ_CRONTAB() is None

    def test_host_without_cron_is_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._stand_in(tmp_path, monkeypatch, None)
        assert READ_CRONTAB() is None


def _write_log(path: Path, *events: str) -> None:
    path.write_text("".join(f"{event}\n" for event in events))


class TestLogFiles:
    def test_rotated_files_come_oldest_first_then_the_live_log(self, tmp_path: Path) -> None:
        for name in (
            "atif-sql-refresh.log",
            "atif-sql-refresh.log.1",
            "atif-sql-refresh.log.2",
            "atif-sql-refresh.log.10",
        ):
            (tmp_path / name).write_text("")
        assert [path.name for path in log_files(tmp_path)] == [
            "atif-sql-refresh.log.10",  # numeric order: 10 is older than 2
            "atif-sql-refresh.log.2",
            "atif-sql-refresh.log.1",
            "atif-sql-refresh.log",
        ]

    def test_neighbors_that_are_not_rotations_are_left_out(self, tmp_path: Path) -> None:
        for name in (
            "atif-sql-refresh.log",
            "atif-sql-refresh.log.1",
            "atif-sql-refresh.log.bak",
            "atif-sql-refresh.log.1.gz",
            # Copies someone set aside: the script's rotation leaves the same
            # names alone, so neither side takes them for a rotated file.
            "atif-sql-refresh.log.bak.7",
            "atif-sql-refresh.log.v0.8",
            "atif-sql-refresh.log.20261209",
            "atif-sql-refresh.log.2026",
            "atif-sql-refresh.log.07",
            "atif-sql-refresh.log.0",
            "atif-sql-refresh.cron.log",
            "atif-sql-refresh-rotate.lock",
        ):
            (tmp_path / name).write_text("")
        assert [path.name for path in log_files(tmp_path)] == [
            "atif-sql-refresh.log.1",
            "atif-sql-refresh.log",
        ]

    def test_rotated_files_without_a_live_log(self, tmp_path: Path) -> None:
        # Between the rotation and the next line a lane writes.
        (tmp_path / "atif-sql-refresh.log.1").write_text("")
        assert [path.name for path in log_files(tmp_path)] == ["atif-sql-refresh.log.1"]

    def test_missing_run_dir(self, tmp_path: Path) -> None:
        assert log_files(tmp_path / "absent") == []


class TestStatusAcrossRotation:
    """``cron status`` reads the rotated files too, oldest first."""

    @staticmethod
    def _lanes(
        capsys: pytest.CaptureFixture[str],
    ) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
        payload = json.loads(capsys.readouterr().out)
        return {lane["lane"]: lane for lane in payload["lanes"]}, payload

    def test_last_completion_in_the_previous_file_is_found(
        self, scripts_tree: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        run_dir = scripts_tree.parent / ".run"
        _write_log(
            run_dir / "atif-sql-refresh.log.2",
            "2026-08-20T03:50:00+00:00 refresh complete (mode=compact, exit=1)",
            "2026-08-20T10:40:00+00:00 refresh complete (mode=llm, exit=1)",
        )
        _write_log(
            run_dir / "atif-sql-refresh.log.1",
            "2026-08-22T10:20:00+00:00 skip[llm]: a llm run is already going (pid 7)",
            "2026-08-22T11:20:00+00:00 refresh complete (mode=llm, exit=0)",
            "2026-08-22T11:30:02+00:00 refresh complete (mode=materialize, exit=1)",
        )
        _write_log(
            run_dir / "atif-sql-refresh.log",
            "2026-08-23T10:10:02+00:00 refresh complete (mode=materialize, exit=0)",
        )
        status(script=scripts_tree, fmt=OutputFormat.JSON)
        lanes, _ = self._lanes(capsys)
        # The live log wins where it has the lane ...
        assert lanes["materialize"]["last_complete"] == {
            "timestamp": "2026-08-23T10:10:02+00:00",
            "exit": 0,
        }
        # ... the newest rotated file where it does not ...
        assert lanes["llm"]["last_complete"] == {
            "timestamp": "2026-08-22T11:20:00+00:00",
            "exit": 0,
        }
        assert lanes["llm"]["last_skip"] == "2026-08-22T10:20:00+00:00"
        # ... and an older one only when nothing newer names the lane.
        assert lanes["compact"]["last_complete"] == {
            "timestamp": "2026-08-20T03:50:00+00:00",
            "exit": 1,
        }

    def test_tail_continues_into_the_previous_file(
        self, scripts_tree: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        run_dir = scripts_tree.parent / ".run"
        _write_log(run_dir / "atif-sql-refresh.log.1", "old 1", "old 2", "old 3")
        _write_log(run_dir / "atif-sql-refresh.log", "new 1", "new 2")
        status(script=scripts_tree, tail=4, fmt=OutputFormat.JSON)
        _, payload = self._lanes(capsys)
        assert payload["tail"] == ["old 2", "old 3", "new 1", "new 2"]

    def test_tail_zero_stays_empty(
        self, scripts_tree: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        status(script=scripts_tree, tail=0, fmt=OutputFormat.JSON)
        _, payload = self._lanes(capsys)
        assert payload["tail"] == []

    def test_bytes_that_are_not_utf8_do_not_stop_the_report(
        self, scripts_tree: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # Lane output lands in the log verbatim; a tool that prints raw bytes
        # must not hide every lane's state.
        log = scripts_tree.parent / ".run" / "atif-sql-refresh.log"
        log.write_bytes(
            b"\xff\xfe not text\n"
            b"2026-08-23T10:10:02+00:00 refresh complete (mode=materialize, exit=0)\n"
        )
        status(script=scripts_tree, fmt=OutputFormat.JSON)
        lanes, _ = self._lanes(capsys)
        assert lanes["materialize"]["last_complete"] is not None


@pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("flock") is None,
    reason="the refresh script needs bash and util-linux flock",
)
class TestStatusReadsWhatTheScriptRotates:
    """The file names are a contract between the script and ``cron status``.

    Runs the real refresh script, against a stand-in CLI, over a log already
    past the size limit, then reads the result back through ``status``.
    """

    def test_rotation_by_the_script_keeps_the_previous_completion_visible(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        scripts = tmp_path / "scripts"
        scripts.mkdir()
        script = scripts / "atif-sql-refresh.sh"
        shutil.copy(REFRESH_SCRIPT, script)
        run_dir = scripts / ".run"
        run_dir.mkdir()
        log = run_dir / "atif-sql-refresh.log"
        llm_done = "2026-08-22T11:20:00+00:00 refresh complete (mode=llm, exit=0)"
        _write_log(log, llm_done, *("2026-08-22T11:20:01+00:00 filler" for _ in range(64)))
        # Copies set aside beside the log, and one file a larger KEEP left.
        set_aside = [run_dir / f"atif-sql-refresh.log.{name}" for name in ("bak.7", "20261209")]
        for copy in set_aside:
            copy.write_text("set aside\n")
        leftover = run_dir / "atif-sql-refresh.log.7"
        leftover.write_text("")

        cli = tmp_path / "atif-sql"
        cli.write_text("#!/bin/sh\nexit 0\n")
        cli.chmod(0o755)
        home = tmp_path / "home"
        (home / ".claude" / "projects").mkdir(parents=True)
        env = {
            "HOME": str(home),
            "PATH": os.environ["PATH"],
            "ATIF_SQL_CLI": str(cli),
            "ATIF_SQL_REFRESH_LOG_MAX_SIZE": "1K",
            # The memory scope is the selftest's subject; this test needs none.
            "ATIF_SQL_REFRESH_MEMORY_MAX_MATERIALIZE": "off",
        }
        result = subprocess.run(  # noqa: S603 - argv is bash plus the repo's own script
            [shutil.which("bash") or "bash", str(script), "materialize"],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert result.returncode == 0, result.stderr[:500]
        assert llm_done in (run_dir / "atif-sql-refresh.log.1").read_text()
        assert llm_done not in log.read_text()
        # Rotation deletes what it would read as a rotated file past KEEP and
        # nothing else, and the reader lists the same files.
        assert not leftover.exists()
        assert [copy.read_text() for copy in set_aside] == ["set aside\n", "set aside\n"]
        assert [path.name for path in log_files(run_dir)] == [
            "atif-sql-refresh.log.1",
            "atif-sql-refresh.log",
        ]

        status(script=script, fmt=OutputFormat.JSON)
        payload = json.loads(capsys.readouterr().out)
        lanes = {lane["lane"]: lane for lane in payload["lanes"]}
        assert lanes["llm"]["last_complete"] == {
            "timestamp": "2026-08-22T11:20:00+00:00",
            "exit": 0,
        }
        assert lanes["materialize"]["last_complete"] is not None
        assert lanes["materialize"]["last_complete"]["exit"] == 0


#: A stand-in CLI for the keys-file tests. It never prints a value: for each
#: variable it records `match` (the made-up value the test wrote beside it),
#: `other` (set to something else) or `unset`.
_KEY_RECORDING_CLI = """#!/usr/bin/env bash
here="$(dirname "$0")"
case "${1:-}" in
  --help) echo "  materialize  status  embed  analyze" ;;
  status) printf '{"corpus_root": "%s/corpus"}\n' "$here" ;;
  materialize|embed|analyze)
    line="$1"
    for name in OPENAI_API_KEY ANTHROPIC_API_KEY GOOGLE_API_KEY GEMINI_API_KEY CO_API_KEY NOT_A_KEY; do
      if [ -z "${!name+x}" ]; then line="$line $name=unset"
      elif [ "${!name}" = "$(cat "$here/expect-$name" 2>/dev/null)" ]; then line="$line $name=match"
      else line="$line $name=other"
      fi
    done
    echo "$line" >> "$here/calls.log"
    ;;
esac
exit 0
"""


@pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("flock") is None,
    reason="the refresh script needs bash and util-linux flock",
)
class TestTheLanesReadApiKeysFromAFile:
    """Cron gives a lane a bare environment, so a vendor's API key reaches it through a file.

    Runs the real refresh script against a stand-in CLI that records which
    key variables it was given. Every key here is made up. The script's own
    selftest covers the same ground and more (the other lanes, a traced
    shell); these cases are the ones the gate runs.
    """

    MADE_UP: typing.ClassVar[dict[str, str]] = {
        "OPENAI_API_KEY": "made-up-openai-0001",
        "ANTHROPIC_API_KEY": "made-up-anthropic-0002",
        "GOOGLE_API_KEY": "made-up-google-0003",
        "GEMINI_API_KEY": "made-up-gemini#0004",
        "CO_API_KEY": "made-up cohere 0005",
    }

    def _run(
        self,
        tmp_path: Path,
        lane: str,
        keys_text: str | None,
        mode: int = 0o600,
        expect: dict[str, str] | None = None,
        **extra: str,
    ) -> tuple[str, str]:
        """Run ``lane`` once; return ``(what the stand-in CLI recorded, the lane log)``.

        ``expect`` replaces the value a name must arrive as, for a case whose
        file holds something other than the made-up keys.
        """
        cli = tmp_path / "atif-sql"
        cli.write_text(_KEY_RECORDING_CLI)
        cli.chmod(0o755)
        for name, value in {**self.MADE_UP, **(expect or {})}.items():
            (tmp_path / f"expect-{name}").write_text(value)
        home = tmp_path / "home"
        (home / ".claude" / "projects").mkdir(parents=True, exist_ok=True)
        keys = tmp_path / "api-keys.env"
        if keys_text is not None:
            keys.write_text(keys_text)
            keys.chmod(mode)
        run_dir = tmp_path / "run"
        env = {
            "HOME": str(home),
            "PATH": os.environ["PATH"],
            "ATIF_SQL_CLI": str(cli),
            "ATIF_SQL_REFRESH_RUN_DIR": str(run_dir),
            "ATIF_SQL_API_KEYS_FILE": str(keys),
            "ATIF_SQL_BEDROCK_TOKEN_FILE": str(tmp_path / "no-token"),
            # The memory scope is the selftest's subject; these tests need none.
            f"ATIF_SQL_REFRESH_MEMORY_MAX_{lane.upper()}": "off",
            **extra,
        }
        # The limit is the lane's, not a slow machine's: a lane that opens a
        # FIFO for its keys never returns, and the test for that fails here.
        result = subprocess.run(  # noqa: S603 - argv is bash plus the repo's own script
            [shutil.which("bash") or "bash", str(REFRESH_SCRIPT), lane],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert result.returncode == 0, result.stderr[:500]
        calls = tmp_path / "calls.log"
        log = (run_dir / "atif-sql-refresh.log").read_text()
        for value in self.MADE_UP.values():
            assert value not in log
            assert value not in result.stdout + result.stderr
        return (calls.read_text() if calls.exists() else ""), log

    def test_each_known_key_reaches_the_lane_that_can_spend_and_nothing_else_does(
        self, tmp_path: Path
    ) -> None:
        marker = tmp_path / "ran-a-command"
        keys_text = "\n".join(
            [
                "# keys for the scheduled lanes",
                f"OPENAI_API_KEY={self.MADE_UP['OPENAI_API_KEY']}",
                f'export ANTHROPIC_API_KEY="{self.MADE_UP["ANTHROPIC_API_KEY"]}"',
                f"  GOOGLE_API_KEY = '{self.MADE_UP['GOOGLE_API_KEY']}'  ",
                f"GEMINI_API_KEY={self.MADE_UP['GEMINI_API_KEY']}",
                f"CO_API_KEY={self.MADE_UP['CO_API_KEY']}",
                "NOT_A_KEY=1",
                "a-pasted-secret-with-no-name",
                f"PATH=$(touch {marker})",
                "",
            ]
        )
        calls, log = self._run(tmp_path, "materialize", keys_text)
        # `materialize` calls no model and is started without a key; `embed` can call one.
        assert calls == (
            "materialize OPENAI_API_KEY=unset ANTHROPIC_API_KEY=unset GOOGLE_API_KEY=unset "
            "GEMINI_API_KEY=unset CO_API_KEY=unset NOT_A_KEY=unset\n"
            "embed OPENAI_API_KEY=match ANTHROPIC_API_KEY=match GOOGLE_API_KEY=match "
            "GEMINI_API_KEY=match CO_API_KEY=match NOT_A_KEY=unset\n"
        )
        # The file is parsed, never run, and a line it can't take is named by number alone.
        assert not marker.exists()
        assert "api-keys.env: ignored line(s) 7 8 9 " in log
        assert "a-pasted-secret-with-no-name" not in log

    @pytest.mark.parametrize("mode", [0o640, 0o604, 0o644])
    def test_a_file_others_can_read_is_not_read_and_the_lane_says_so(
        self, tmp_path: Path, mode: int
    ) -> None:
        keys_text = f"OPENAI_API_KEY={self.MADE_UP['OPENAI_API_KEY']}\n"
        calls, log = self._run(tmp_path, "llm", keys_text, mode=mode)
        assert calls.startswith("analyze OPENAI_API_KEY=unset ")
        assert f"api-keys.env has mode {mode:o}" in log
        assert "no API key loaded from it" in log

    def test_an_inherited_key_is_kept_from_the_command_that_calls_no_model(
        self, tmp_path: Path
    ) -> None:
        calls, _ = self._run(
            tmp_path, "materialize", None, ATIF_SQL_API_KEYS_FILE="", OPENAI_API_KEY="inherited"
        )
        materialize, embed = calls.splitlines()
        assert materialize.startswith("materialize OPENAI_API_KEY=unset ")
        assert embed.startswith("embed OPENAI_API_KEY=other ")

    def test_the_files_value_replaces_an_inherited_one(self, tmp_path: Path) -> None:
        keys_text = f"OPENAI_API_KEY={self.MADE_UP['OPENAI_API_KEY']}\n"
        calls, _ = self._run(
            tmp_path,
            "llm",
            keys_text,
            OPENAI_API_KEY="inherited",
            CO_API_KEY=self.MADE_UP["CO_API_KEY"],
        )
        assert calls.startswith("analyze OPENAI_API_KEY=match ANTHROPIC_API_KEY=unset ")
        assert " CO_API_KEY=match " in calls

    def test_a_value_on_a_known_name_is_text_and_never_a_command(self, tmp_path: Path) -> None:
        """A parser that evaluated the values it keeps would run these; each arrives as written."""
        canaries = [tmp_path / f"canary-{n}" for n in ("substitution", "backquote", "quote")]
        values = {
            "OPENAI_API_KEY": f"$(touch {canaries[0]})",
            "ANTHROPIC_API_KEY": f"`touch {canaries[1]}`",
            "CO_API_KEY": f'x"; touch {canaries[2]}; echo "y',
        }
        keys_text = "".join(f"{name}={value}\n" for name, value in values.items())
        calls, _ = self._run(tmp_path, "llm", keys_text, expect=values)
        assert [canary.name for canary in canaries if canary.exists()] == []
        assert calls == (
            "analyze OPENAI_API_KEY=match ANTHROPIC_API_KEY=match GOOGLE_API_KEY=unset "
            "GEMINI_API_KEY=unset CO_API_KEY=match NOT_A_KEY=unset\n"
        )

    def test_an_empty_value_exports_nothing_and_keeps_an_inherited_one(
        self, tmp_path: Path
    ) -> None:
        keys_text = "OPENAI_API_KEY=\nANTHROPIC_API_KEY=\"\"\nGOOGLE_API_KEY=   \nCO_API_KEY=''\n"
        calls, _ = self._run(tmp_path, "llm", keys_text, CO_API_KEY=self.MADE_UP["CO_API_KEY"])
        assert calls == (
            "analyze OPENAI_API_KEY=unset ANTHROPIC_API_KEY=unset GOOGLE_API_KEY=unset "
            "GEMINI_API_KEY=unset CO_API_KEY=match NOT_A_KEY=unset\n"
        )

    def test_a_fifo_under_the_name_is_reported_and_does_not_hold_the_lane(
        self, tmp_path: Path
    ) -> None:
        """Reading a FIFO nobody writes to never returns, so only a regular file is opened."""
        os.mkfifo(tmp_path / "api-keys.env", 0o600)
        calls, log = self._run(tmp_path, "llm", None)
        assert calls.startswith("analyze OPENAI_API_KEY=unset ")
        assert log.count("api-keys.env is not a regular file this user can read") == 1

    def test_a_file_its_owner_cannot_read_is_reported_and_not_opened(self, tmp_path: Path) -> None:
        keys_text = f"OPENAI_API_KEY={self.MADE_UP['OPENAI_API_KEY']}\n"
        calls, log = self._run(tmp_path, "llm", keys_text, mode=0o200)
        assert calls.startswith("analyze OPENAI_API_KEY=unset ")
        assert log.count("api-keys.env is not a regular file this user can read") == 1

    def test_a_comment_after_a_value_never_becomes_part_of_a_key(self, tmp_path: Path) -> None:
        """A quoted value ends at its quote; a line that is no one value loads nothing."""
        keys_text = "\n".join(
            [
                f'OPENAI_API_KEY="{self.MADE_UP["OPENAI_API_KEY"]}" # the key the lanes use',
                f"ANTHROPIC_API_KEY={self.MADE_UP['ANTHROPIC_API_KEY']} # pasted with a comment",
                f'GOOGLE_API_KEY="{self.MADE_UP["GOOGLE_API_KEY"]}"and-more',
                'GEMINI_API_KEY="made-up-gemini-never-closed',
                f"CO_API_KEY='{self.MADE_UP['CO_API_KEY']}'  #c",
                "",
            ]
        )
        calls, log = self._run(tmp_path, "llm", keys_text)
        assert calls == (
            "analyze OPENAI_API_KEY=match ANTHROPIC_API_KEY=unset GOOGLE_API_KEY=unset "
            "GEMINI_API_KEY=unset CO_API_KEY=match NOT_A_KEY=unset\n"
        )
        assert log.count("api-keys.env: line(s) 2 3 4 not loaded") == 1
        for text in ("pasted with a comment", "and-more", "never-closed"):
            assert text not in log

    def test_a_byte_order_mark_does_not_cost_the_first_line(self, tmp_path: Path) -> None:
        keys_text = f"\ufeffOPENAI_API_KEY={self.MADE_UP['OPENAI_API_KEY']}\n"
        calls, log = self._run(tmp_path, "llm", keys_text)
        assert calls.startswith("analyze OPENAI_API_KEY=match ")
        assert "api-keys.env" not in log

    def test_a_named_file_that_is_missing_is_reported_once(self, tmp_path: Path) -> None:
        calls, log = self._run(tmp_path, "llm", None)
        assert calls.startswith("analyze OPENAI_API_KEY=unset ")
        assert log.count(f"WARN: ATIF_SQL_API_KEYS_FILE names {tmp_path / 'api-keys.env'}") == 1

    def test_no_file_at_the_default_path_is_silent(self, tmp_path: Path) -> None:
        """The scratch home has no ``.atif-sql``, and nothing names another path."""
        calls, log = self._run(tmp_path, "llm", None, ATIF_SQL_API_KEYS_FILE="")
        assert calls.startswith("analyze OPENAI_API_KEY=unset ")
        assert "api-keys.env" not in log
        assert "API_KEYS_FILE" not in log


#: A stand-in CLI for the embed step of the materialize lane. ``status`` reports
#: the ``openai`` provider, ready whenever its key variable is set, and prints
#: nothing and exits 64 while a ``status-fails`` file sits beside it. ``embed``
#: is counted in ``embed-calls`` and exits 78, as the CLI does for a key the
#: vendor refuses, unless the key is the one made-up value that works.
_EMBED_LANE_CLI = """#!/usr/bin/env bash
here="$(dirname "$0")"
case "${1:-}" in
  --help) echo "  materialize  status  embed" ;;
  status)
    if [ -e "$here/status-fails" ]; then
      echo '{"error": {"kind": "invalid_input", "message": "invalid setting", "hint": null}}' >&2
      exit 64
    fi
    ready=false; [ -n "${OPENAI_API_KEY:-}" ] && ready=true
    printf '{\\n  "corpus_root": "%s/corpus",\\n  "embed_provider": "openai",\\n' "$here"
    printf '  "embed_provider_installed": true,\\n  "embed_provider_ready": %s,\\n' "$ready"
    printf '  "embeddings_store": "%s/corpus/embeddings_lance_openai"\\n}\\n' "$here"
    ;;
  embed)
    echo embed >> "$here/embed-calls"
    if [ "${OPENAI_API_KEY:-}" != made-up-key-that-works-0008 ]; then
      echo '{"error": {"kind": "terminal_state", "message": "the vendor rejected the API key", "hint": null}}' >&2
      exit 78
    fi
    ;;
esac
exit 0
"""


@pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("flock") is None,
    reason="the refresh script needs bash and util-linux flock",
)
class TestTheEmbedStepStopsAndResumes:
    """After ``embed`` exits 78 the lane skips it until what the failure can depend on changes.

    Runs the real refresh script's materialize lane, tick after tick, against
    a stand-in CLI. The selftest covers the store, the provider and its
    install; these are the causes a key or a setting changes, and the tick
    on which ``status`` has nothing to say. Every key is made up.
    """

    REFUSED = "made-up-key-the-vendor-refuses-0007"
    WORKS = "made-up-key-that-works-0008"

    @staticmethod
    def _tick(tmp_path: Path, **extra: str) -> int:
        """Run one materialize tick; return how many times ``embed`` has run so far."""
        cli = tmp_path / "atif-sql"
        cli.write_text(_EMBED_LANE_CLI)
        cli.chmod(0o755)
        home = tmp_path / "home"
        (home / ".claude" / "projects").mkdir(parents=True, exist_ok=True)
        env = {
            "HOME": str(home),
            "PATH": os.environ["PATH"],
            "ATIF_SQL_CLI": str(cli),
            "ATIF_SQL_REFRESH_RUN_DIR": str(tmp_path / "run"),
            "ATIF_SQL_API_KEYS_FILE": str(tmp_path / "api-keys.env"),
            "ATIF_SQL_BEDROCK_TOKEN_FILE": str(tmp_path / "no-token"),
            "ATIF_SQL_REFRESH_MEMORY_MAX_MATERIALIZE": "off",
            **extra,
        }
        result = subprocess.run(  # noqa: S603 - argv is bash plus the repo's own script
            [shutil.which("bash") or "bash", str(REFRESH_SCRIPT), "materialize"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert result.returncode == 0, result.stderr[:500]
        calls = tmp_path / "embed-calls"
        return len(calls.read_text().splitlines()) if calls.exists() else 0

    @staticmethod
    def _write_key(tmp_path: Path, key: str) -> None:
        keys = tmp_path / "api-keys.env"
        keys.write_text(f"OPENAI_API_KEY={key}\n")
        keys.chmod(0o600)

    def test_a_refused_key_stops_the_step_and_a_replaced_key_resumes_it(
        self, tmp_path: Path
    ) -> None:
        """The provider reads as ready with either key, so the keys file is what changes."""
        self._write_key(tmp_path, self.REFUSED)
        assert self._tick(tmp_path) == 1
        assert self._tick(tmp_path) == 1
        self._write_key(tmp_path, self.WORKS)
        assert self._tick(tmp_path) == 2
        log = (tmp_path / "run" / "atif-sql-refresh.log").read_text()
        assert log.count("TERMINAL: embed for primary") == 1
        assert "primary: terminal marker cleared" in log
        assert "primary: embed ok" in log
        assert not (tmp_path / "run" / "atif-sql-embed-terminal-primary.marker").exists()
        assert self.REFUSED not in log
        assert self.WORKS not in log

    def test_a_changed_model_or_width_lets_the_step_try_once_more(self, tmp_path: Path) -> None:
        self._write_key(tmp_path, self.REFUSED)
        first = {"ATIF_SQL_EMBED_MODEL_ID": "made-up-model-a"}
        second = {"ATIF_SQL_EMBED_MODEL_ID": "made-up-model-b"}
        third = {**second, "ATIF_SQL_OUTPUT_DIMENSION": "256"}
        counts = [self._tick(tmp_path, **env) for env in (first, first, second, second, third)]
        assert counts == [1, 1, 2, 2, 3]
        run_dir = tmp_path / "run"
        written = (run_dir / "atif-sql-refresh.log").read_text()
        written += (run_dir / "atif-sql-embed-terminal-primary.marker").read_text()
        # The lane records that the setting changed, as a checksum, and not what it holds.
        assert "made-up-model" not in written

    def test_a_tick_on_which_status_prints_no_report_leaves_the_marker_as_it_was(
        self, tmp_path: Path
    ) -> None:
        marker = tmp_path / "run" / "atif-sql-embed-terminal-primary.marker"
        assert self._tick(tmp_path) == 1
        before = marker.read_text()
        assert before.splitlines()[3], "the marker records a cause"
        (tmp_path / "status-fails").touch()
        assert self._tick(tmp_path) == 1
        assert marker.read_text() == before
        log = (tmp_path / "run" / "atif-sql-refresh.log").read_text()
        assert log.count("primary: embed skipped this tick: `atif-sql status` printed no") == 1
        (tmp_path / "status-fails").unlink()
        self._write_key(tmp_path, self.WORKS)
        assert self._tick(tmp_path) == 2

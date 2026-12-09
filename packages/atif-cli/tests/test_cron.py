# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the ``atif-sql cron`` subcommand group (atif_cli.cron).

The parse functions are pure, so these tests feed them synthetic log lines /
probe results and never touch a live cron, crontab, or lock. The command-level
tests run against a tmp scripts/ tree via ``--script``, or name it in a fake
crontab; an autouse fixture answers "no crontab" for every test that does not
supply one, so no test reads the crontab of the account that runs the suite.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

import atif_cli.cron as cron_mod
from atif_cli.app import app
from atif_cli.cron import (
    LANES,
    REMOVED_LANES,
    LaneRun,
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
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        fake_crontab(monkeypatch, None)
        status(fmt=OutputFormat.JSON)
        payload = json.loads(capsys.readouterr().out)
        assert payload["log"] == str(REFRESH_SCRIPT.parent / ".run" / "atif-sql-refresh.log")

    def test_crontab_line_for_a_script_that_is_gone_falls_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        gone = tmp_path / "deleted-checkout" / "scripts" / "atif-sql-refresh.sh"
        fake_crontab(monkeypatch, f"*/10 * * * * {gone} materialize\n")
        status(fmt=OutputFormat.JSON)
        payload = json.loads(capsys.readouterr().out)
        assert payload["log"] == str(REFRESH_SCRIPT.parent / ".run" / "atif-sql-refresh.log")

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

        status(script=script, fmt=OutputFormat.JSON)
        payload = json.loads(capsys.readouterr().out)
        lanes = {lane["lane"]: lane for lane in payload["lanes"]}
        assert lanes["llm"]["last_complete"] == {
            "timestamp": "2026-08-22T11:20:00+00:00",
            "exit": 0,
        }
        assert lanes["materialize"]["last_complete"] is not None
        assert lanes["materialize"]["last_complete"]["exit"] == 0

# SPDX-License-Identifier: Apache-2.0

"""Standard error carries WARNING and above, in the spawned pool workers too.

``main`` replaces loguru's default DEBUG sink with one at WARNING, but a
spawn-context pool worker is a new interpreter that never runs ``main``. The
materialize pool and the lake's staging pool therefore take
``atif_cli.app.worker_log_setup`` as their initializer. Only a real spawned
worker shows the difference, so these tests run the CLI as a subprocess over
the fixture sessions under ``conformance/fixtures``, with every root in a
temporary directory and both pools forced to two workers.

Anti-vacuity: the same ``lake verify`` under ``ATIF_SQL_LOG_LEVEL=DEBUG`` must
print the staging workers' DEBUG lines, so the quiet runs are quiet because
of the sink and not because nothing logged. A structural pin then holds every
call in ``atif_cli`` that names a staging worker count to naming the hook.
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

#: Repository root: `packages/atif-cli/tests/` -> three parents up.
ROOT = Path(__file__).resolve().parents[3]
FIXTURE_SOURCE = ROOT / "conformance" / "fixtures" / "claude-code" / "projects"
CLI_SOURCES = ROOT / "packages" / "atif-cli" / "src" / "atif_cli"

#: A loguru line below WARNING, in the default format: ``<time> | <LEVEL> | <where> - <text>``,
#: read after the color escapes are taken out, with any spacing around the level.
LOW_LEVEL_LINE = re.compile(r"\|\s*(TRACE|DEBUG|INFO|SUCCESS)\s*\|")

#: An ANSI color escape. loguru colors its lines when it is told to (``FORCE_COLOR``) and
#: when it sees a CI system's variables (``CI`` with ``GITHUB_ACTIONS``), with no terminal.
ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*m")

#: The commands whose pools are under test, in the order they run. Three
#: fixture sessions over two workers means each pool really starts.
QUIET_RUNS: dict[str, list[str]] = {
    "materialize": ["materialize", "--quiesce-seconds", "0", "--no-lake", "--format", "json"],
    "lake rebuild": ["lake", "rebuild", "--format", "json"],
    "lake verify": ["lake", "verify", "--format", "json"],
    "materialize with a lake": [
        "materialize",
        "--quiesce-seconds",
        "0",
        "--force",
        "--format",
        "json",
    ],
}


def cli_environment(tmp: Path) -> dict[str, str]:
    """This process's environment with every atif-sql root under ``tmp`` and both pools at two.

    No ``ATIF_SQL_`` or ``LOGURU_`` setting of the calling shell comes through, so the runs
    are the same whatever the developer has exported: only the six set here apply. Color is
    off (``NO_COLOR``, which loguru reads before anything that would turn it on), so stderr
    reads the same on a laptop and on a CI runner; ``low_level_lines`` takes the escapes
    out as well, for a line that was colored anyway.
    """
    dropped = ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "FORCE_COLOR", "CLICOLOR_FORCE")
    env = {
        name: value
        for name, value in os.environ.items()
        if name not in dropped and not name.startswith(("ATIF_SQL_", "LOGURU_"))
    }
    env.update(
        NO_COLOR="1",
        ATIF_SQL_SOURCE_ROOT=str(FIXTURE_SOURCE),
        ATIF_SQL_CORPUS_ROOT=str(tmp / "corpora" / "fixtures"),
        ATIF_SQL_CORPUS_BASE=str(tmp / "corpora"),
        ATIF_SQL_LAKE_ROOT=str(tmp / "lake"),
        ATIF_SQL_MATERIALIZE_WORKERS="2",
        ATIF_SQL_LAKE_STAGE_WORKERS="2",
    )
    return env


def run_cli(
    arguments: list[str], env: dict[str, str], cwd: Path
) -> subprocess.CompletedProcess[str]:
    """``python -m atif_cli <arguments>``: the console script's entry point, so ``main`` runs."""
    return subprocess.run(  # noqa: S603 - this interpreter and literal arguments
        [sys.executable, "-m", "atif_cli", *arguments],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
        env=env,
        cwd=cwd,
    )


def low_level_lines(stderr: str) -> list[str]:
    """The lines of ``stderr`` that loguru wrote below WARNING, colored or not."""
    plain = ANSI_ESCAPE.sub("", stderr)
    return [line for line in plain.splitlines() if LOW_LEVEL_LINE.search(line)]


@pytest.fixture(scope="module")
def runs(tmp_path_factory: pytest.TempPathFactory) -> dict[str, subprocess.CompletedProcess[str]]:
    """Every command of ``QUIET_RUNS`` over one temporary corpus and lake, then one DEBUG run."""
    tmp = tmp_path_factory.mktemp("quiet-stderr")
    env = cli_environment(tmp)
    done = {name: run_cli(arguments, env, tmp) for name, arguments in QUIET_RUNS.items()}
    done["lake verify at DEBUG"] = run_cli(
        QUIET_RUNS["lake verify"], {**env, "ATIF_SQL_LOG_LEVEL": "DEBUG"}, tmp
    )
    return done


@pytest.mark.integration
@pytest.mark.parametrize("name", list(QUIET_RUNS))
def test_a_spawned_worker_writes_nothing_below_warning(
    runs: dict[str, subprocess.CompletedProcess[str]], name: str
) -> None:
    result = runs[name]
    assert result.returncode == 0, f"atif-sql {name}: {result.stderr[:2000]}"
    noisy = low_level_lines(result.stderr)
    assert noisy == [], f"atif-sql {name} wrote below WARNING on stderr: {noisy[:3]}"


@pytest.mark.integration
def test_the_fixture_sessions_reached_both_pools(
    runs: dict[str, subprocess.CompletedProcess[str]],
) -> None:
    """The quiet runs did the work: sessions were converted, loaded, and verified clean."""
    import json

    converted = json.loads(runs["materialize"].stdout)
    assert converted["materialized"] >= 3
    assert converted["workers"] == 2
    rebuilt = json.loads(runs["lake rebuild"].stdout)
    assert sum(corpus["sessions"] for corpus in rebuilt["corpora"]) == converted["materialized"]
    assert json.loads(runs["materialize with a lake"].stdout)["lake_synced"] >= 3


@pytest.mark.integration
def test_the_level_knob_reaches_the_staging_workers(
    runs: dict[str, subprocess.CompletedProcess[str]],
) -> None:
    """At DEBUG the workers' lines are there, so their absence above is the sink's doing."""
    result = runs["lake verify at DEBUG"]
    assert result.returncode == 0, result.stderr[:2000]
    staged = [line for line in low_level_lines(result.stderr) if "columnar: wrote" in line]
    assert len(staged) >= 3, result.stderr[:2000]


def calls_missing_the_hook(source: str) -> list[int]:
    """Line numbers of calls that pass ``stage_workers`` with no ``stage_worker_setup``, or ``None``."""
    missing: list[int] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        given = {keyword.arg: keyword.value for keyword in node.keywords}
        hook = given.get("stage_worker_setup")
        unset = hook is None or (isinstance(hook, ast.Constant) and hook.value is None)
        if "stage_workers" in given and unset:
            missing.append(node.lineno)
    return missing


def test_every_staging_pool_the_cli_starts_is_given_the_hook() -> None:
    """A call that sizes a staging pool and forgets the hook brings the DEBUG lines back."""
    found = 0
    for path in sorted(CLI_SOURCES.glob("*.py")):
        source = path.read_text()
        found += source.count("stage_workers=")
        missing = calls_missing_the_hook(source)
        assert missing == [], f"{path.name}: lines {missing} pass stage_workers alone"
    assert found >= 4, "no call in atif_cli passes stage_workers: the pin checks nothing"


def test_the_pin_catches_a_call_without_the_hook() -> None:
    planted = "rebuild_lake(layout, corpora, stage_workers=4)\n"
    wired = "rebuild_lake(layout, corpora, stage_workers=4, stage_worker_setup=hook)\n"
    explicit_none = "rebuild_lake(layout, corpora, stage_workers=4, stage_worker_setup=None)\n"
    assert calls_missing_the_hook(planted) == [1]
    assert calls_missing_the_hook(explicit_none) == [1]
    assert calls_missing_the_hook(wired) == []


def test_low_level_lines_tells_the_levels_apart() -> None:
    debug = "2026-01-01 00:00:00.000 +00:00 | DEBUG    | atif_duck.x:produce:1 - columnar: wrote"
    info = "2026-01-01 00:00:00.000 | INFO     | atif_duck.x:f:2 - lake: installing"
    warning = "2026-01-01 00:00:00.000 | WARNING  | atif_cli.app:query:3 - no lake"
    assert low_level_lines(f"{debug}\n{info}\n{warning}") == [debug, info]


def test_low_level_lines_reads_a_colored_line() -> None:
    """A CI runner's line: every field wrapped in color escapes, the level padded inside them."""
    colored = (
        "\x1b[32m2026-01-01 00:00:00.000 +00:00\x1b[0m | \x1b[34m\x1b[1mDEBUG   \x1b[0m | "
        "\x1b[36matif_duck.x\x1b[0m:\x1b[36mproduce\x1b[0m:\x1b[36m1\x1b[0m - "
        "\x1b[34m\x1b[1mcolumnar: wrote\x1b[0m"
    )
    warning = "\x1b[32m2026-01-01\x1b[0m | \x1b[33m\x1b[1mWARNING \x1b[0m | atif_cli.app:q:3 - x"
    found = low_level_lines(f"{colored}\n{warning}")
    assert len(found) == 1
    assert "columnar: wrote" in found[0]
    # Tight or wide, the level is found by its name between the bars.
    assert low_level_lines("t |INFO| w - x") == ["t |INFO| w - x"]
    assert low_level_lines("t |   SUCCESS      | w - x") == ["t |   SUCCESS      | w - x"]


def test_the_subprocess_environment_is_fixed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """What the calling shell exports can't change what the runs print."""
    for name, value in (
        ("FORCE_COLOR", "1"),
        ("CLICOLOR_FORCE", "1"),
        ("LOGURU_LEVEL", "TRACE"),
        ("LOGURU_COLORIZE", "true"),
        ("ATIF_SQL_LOG_LEVEL", "DEBUG"),
        ("ATIF_SQL_AGENT", "codex"),
    ):
        monkeypatch.setenv(name, value)
    env = cli_environment(tmp_path)
    assert env["NO_COLOR"] == "1"
    for name in ("FORCE_COLOR", "CLICOLOR_FORCE", "LOGURU_LEVEL", "LOGURU_COLORIZE"):
        assert name not in env
    assert sorted(name for name in env if name.startswith("ATIF_SQL_")) == [
        "ATIF_SQL_CORPUS_BASE",
        "ATIF_SQL_CORPUS_ROOT",
        "ATIF_SQL_LAKE_ROOT",
        "ATIF_SQL_LAKE_STAGE_WORKERS",
        "ATIF_SQL_MATERIALIZE_WORKERS",
        "ATIF_SQL_SOURCE_ROOT",
    ]

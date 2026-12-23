# SPDX-License-Identifier: Apache-2.0

"""The command line of the conformance tool: ``uv run python conformance/run.py``.

``mise run conformance`` and its sub-tasks are this command with a selection
preset. With no flag it runs every source for both agents and every leg.
The Markdown report goes to stdout; ``--json-out`` and ``--markdown-out``
also write the JSON and the Markdown to files, which is what the release
workflow reads.

Exit codes: 0 every row passed, 1 drift, 3 no drift and something could not
run, 2 usage. A selection that leaves no source or no leg to run is a usage
error: ``--offline`` keeps only the fixtures and the legs that need no
network, so ``--offline --leg atif`` or ``--offline --source live`` asks for
nothing, and a run of nothing must not read as a pass.

stderr carries warnings and errors only. The converter logs each step it
could not price at debug level, and over a directory of real sessions that is
thousands of lines beside a report that already says which model has no price.
A logged traceback is printed without the values of local variables, which
over real sessions would be session content. For the same reason the message
of an error raised over the local source's sessions stays out of the report
and off stderr unless ``--quote-errors`` is given: a converter, a validator
and DuckDB all quote the value they failed on.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger

from atif_conformance.model import Options
from atif_conformance.registry import leg_names, source_names
from atif_conformance.runner import run, selected_legs, selected_sources
from atif_converter.domain.agents import AgentSource

if TYPE_CHECKING:
    from collections.abc import Sequence

#: The repository root: ``conformance/atif_conformance/cli.py`` is three levels below it.
REPO_ROOT = Path(__file__).resolve().parents[2]

_VERSION_FLAGS = (
    ("claude-code", "--claude-code-version", "the version the installed `claude` must report"),
    ("codex", "--codex-version", "the version the installed `codex` must report"),
    ("harbor", "--harbor-version", "the harbor release the ATIF leg installs and compares with"),
    (
        "atif",
        "--atif-version",
        (
            "the `atif` SDK release whose adapters the oracle leg compares with (default: the "
            "pin; another release than the installed one is built in a throwaway environment)"
        ),
    ),
)


def build_parser() -> argparse.ArgumentParser:
    """The argument parser, with choices taken from the registry."""
    parser = argparse.ArgumentParser(
        prog="conformance/run.py",
        description=(
            "Run Claude Code and Codex sessions through the converter, ATIF validation and "
            "the SQL engine, and report at which point the chain no longer holds and where "
            "to fix it."
        ),
    )
    parser.add_argument(
        "--agent",
        action="append",
        choices=[agent.value for agent in AgentSource],
        help="whose sessions to run (repeatable; default: both)",
    )
    parser.add_argument(
        "--source",
        action="append",
        choices=source_names(),
        help="where sessions come from (repeatable; default: every source)",
    )
    parser.add_argument(
        "--leg",
        action="append",
        choices=leg_names(),
        help="which checks to run (repeatable; default: every leg)",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="only the committed fixtures and the legs that need no network: what a pull "
        "request runs",
    )
    parser.add_argument(
        "--claude-dir",
        type=Path,
        help="a Claude Code projects directory for the local source "
        "(default: <CLAUDE_CONFIG_DIR>/projects when it exists)",
    )
    parser.add_argument(
        "--codex-dir",
        type=Path,
        help="a Codex sessions directory for the local source "
        "(default: <CODEX_HOME>/sessions when it exists)",
    )
    parser.add_argument(
        "--newest",
        type=int,
        default=20,
        help="how many of the newest sessions the local source takes per agent (0: all)",
    )
    parser.add_argument("--claude-bin", help="the `claude` binary the live source drives")
    parser.add_argument("--codex-bin", help="the `codex` binary the live source drives")
    for _key, flag, text in _VERSION_FLAGS:
        parser.add_argument(flag, help=text)
    parser.add_argument(
        "--real-model",
        action="store_true",
        help="let a live recording call the real model instead of the local stand-in; "
        "spends money and needs credentials, never the default",
    )
    parser.add_argument(
        "--quote-errors",
        action="store_true",
        help="put the message of an error raised over the local source's sessions into the "
        "report; by default only its type is, because the message can quote the session",
    )
    parser.add_argument("--json-out", type=Path, help="also write the JSON report here")
    parser.add_argument("--markdown-out", type=Path, help="also write the Markdown report here")
    parser.add_argument(
        "--workdir",
        type=Path,
        help="keep converted trajectories and leg scratch files here instead of a "
        "temporary directory that is removed",
    )
    return parser


def _options(arguments: argparse.Namespace, workdir: Path) -> Options:
    chosen_agents = arguments.agent or [agent.value for agent in AgentSource]
    chosen_sources = arguments.source or list(source_names())
    chosen_legs = arguments.leg or list(leg_names())
    expected = {
        key: value
        for key, flag, _text in _VERSION_FLAGS
        if (value := getattr(arguments, flag.removeprefix("--").replace("-", "_"))) is not None
    }
    return Options(
        repo_root=REPO_ROOT,
        workdir=workdir,
        agents=tuple(agent for agent in AgentSource if agent.value in chosen_agents),
        sources=tuple(name for name in source_names() if name in chosen_sources),
        legs=tuple(name for name in leg_names() if name in chosen_legs),
        offline=arguments.offline,
        claude_dir=arguments.claude_dir,
        codex_dir=arguments.codex_dir,
        newest=arguments.newest,
        claude_bin=arguments.claude_bin,
        codex_bin=arguments.codex_bin,
        expected_versions=expected,
        real_model=arguments.real_model,
        named_sources=tuple(dict.fromkeys(arguments.source or ())),
        quote_errors=arguments.quote_errors,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Parse ``argv``, run, print the Markdown report, and return the exit code."""
    parser = build_parser()
    arguments = parser.parse_args(argv)
    if arguments.newest < 0:
        parser.error("--newest must be 0 or more")
    for flag in ("claude_dir", "codex_dir"):
        directory = getattr(arguments, flag)
        if directory is not None and not directory.is_dir():
            parser.error(f"--{flag.replace('_', '-')} {directory} is not a directory")
    options = _options(arguments, Path())
    if not selected_legs(options):
        parser.error(
            f"no leg is left to run: --offline keeps the legs that need no network, and "
            f"the selection is {', '.join(options.legs)}"
        )
    if not selected_sources(options):
        parser.error(
            f"no session source is left to run: --offline keeps the fixtures, and the "
            f"selection is {', '.join(options.sources)}"
        )
    logger.remove()
    # `diagnose=False`: loguru otherwise prints the value of every local variable beside a
    # logged traceback, and when a lake load raises over real sessions those locals hold
    # pieces of a trajectory. The row's evidence already carries the error's type and first line.
    logger.add(sys.stderr, level="WARNING", diagnose=False)
    with tempfile.TemporaryDirectory(prefix="atif-sql-conformance-") as scratch:
        workdir = arguments.workdir if arguments.workdir is not None else Path(scratch)
        workdir.mkdir(parents=True, exist_ok=True)
        report = run(_options(arguments, workdir))
    markdown = report.to_markdown()
    sys.stdout.write(markdown if markdown.endswith("\n") else markdown + "\n")
    if arguments.json_out is not None:
        arguments.json_out.write_text(report.to_json_text(), encoding="utf-8")
    if arguments.markdown_out is not None:
        arguments.markdown_out.write_text(markdown, encoding="utf-8")
    return report.exit_code


__all__ = ["REPO_ROOT", "build_parser", "main"]

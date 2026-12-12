# SPDX-License-Identifier: Apache-2.0

"""The site's "What you can do" page names every command the CLI registers, and no other.

`site/authored/what-you-can-do.md` is the one place a reader meets the whole command surface,
as goals grouped by job, so it cannot drift from the cyclopts app. The test walks the registered
command tree (the top level and the `lake`, `corpus` and `cron` groups), parses every table on
the page, and checks both directions: a command with no row, and a row naming a command the app
lacks, each fail by name. Each row's link must also land on the heading of that command in
`docs/reference/cli.md`, which the page links by its path on disk.

The README carries a short table of the same shape for a reader on GitHub or PyPI. It is held to
less: every row names a real command and links that command's heading on the documentation site
by absolute URL, the one form that works on PyPI.

Anti-vacuity: a page with no table, and a table with no rows, fail rather than pass on nothing,
and the comparison itself is proved on planted drift in both directions.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import NamedTuple

import cyclopts
import pytest

from atif_cli.app import app

#: Repository root: `packages/atif-cli/tests/` -> three parents up.
ROOT = Path(__file__).resolve().parents[3]
README = ROOT / "README.md"
TASK_PAGE = ROOT / "site" / "authored" / "what-you-can-do.md"
CLI_REFERENCE = ROOT / "docs" / "reference" / "cli.md"
#: The CLI reference as the README links it: the page's route on the documentation site.
CLI_REFERENCE_URL = "https://laithalsaadoon.github.io/atif-sql/reference/cli/"
README_SECTION = "## What you can do"
PROGRAM = "atif-sql"
LINK = re.compile(r"\[`([^`]+)`\]\(([^)]+)\)")
#: The first two column titles of a task table. The third says what the row's last cell holds,
#: and the page and the README word it differently.
COLUMNS = ["Your goal", "Command"]


class Row(NamedTuple):
    """One table row: the command path the Command cell names, and where it links."""

    path: tuple[str, ...]
    target: str
    line: int


def subcommands(node: cyclopts.App) -> list[str]:
    """The names registered under `node`, without cyclopts' own `--help` and `--version`."""
    return [name for name in node if not name.startswith("-")]


def registered_commands(node: cyclopts.App, prefix: tuple[str, ...] = ()) -> set[tuple[str, ...]]:
    """Every runnable command path under `node`: the leaves of the command tree."""
    children = subcommands(node)
    if not children:
        return {prefix}
    found: set[tuple[str, ...]] = set()
    for name in children:
        found |= registered_commands(node[name], (*prefix, name))
    return found


def command_path(command: str, line: int) -> tuple[str, ...]:
    """The registered words a Command cell starts with, resolved against the real app.

    Words after the command (flags, placeholders, SQL) are arguments. A word that is not a
    registered name where the app expects a subcommand is a command the app lacks, and so is
    a group named without its subcommand.
    """
    words = shlex.split(command)
    if words[:1] != [PROGRAM]:
        msg = f"line {line}: `{command}` does not start with `{PROGRAM}`"
        raise AssertionError(msg)
    node = app
    path: list[str] = []
    for word in words[1:]:
        children = subcommands(node)
        if not children:
            break
        if word not in children:
            msg = f"line {line}: `{command}` names `{word}`, which the app lacks"
            raise AssertionError(msg)
        node = node[word]
        path.append(word)
    if subcommands(node) or not path:
        msg = f"line {line}: `{command}` names a group or nothing, not a command"
        raise AssertionError(msg)
    return tuple(path)


def parse_tables(text: str, section: str | None = None) -> list[Row]:
    """The rows of every task table in `text`, or of the tables under one `##` section.

    A task table is one whose header starts `Your goal | Command`. Fails when the section is
    absent, when a table row is not three cells with one linked code span in the middle, and
    when no row was found at all.
    """
    lines = text.splitlines()
    start = 0
    if section is not None:
        if section not in lines:
            msg = f"no `{section}` section"
            raise AssertionError(msg)
        start = lines.index(section) + 1
    rows: list[Row] = []
    in_table = False
    fenced = False
    for number, line in enumerate(lines[start:], start=start + 1):
        if line.lstrip().startswith("```"):
            fenced = not fenced
        if fenced:
            continue
        if section is not None and line.startswith("## "):
            break
        if not line.startswith("|"):
            in_table = False
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split(" | ")]
        if set(line) <= set("|- "):
            continue
        if cells[:2] == COLUMNS:
            if len(cells) != 3:
                msg = f"line {number}: the table columns are {cells}"
                raise AssertionError(msg)
            in_table = True
            continue
        if not in_table:
            # Another table of the document: a header this file does not own.
            continue
        if len(cells) != 3:
            msg = f"line {number}: not a goal, command and outcome row"
            raise AssertionError(msg)
        link = LINK.fullmatch(cells[1])
        if link is None:
            msg = f"line {number}: the Command cell is not one linked code span"
            raise AssertionError(msg)
        rows.append(Row(command_path(link.group(1), number), link.group(2), number))
    if not rows:
        msg = "the task tables parsed zero rows"
        raise AssertionError(msg)
    return rows


def drift(rows: list[Row], commands: set[tuple[str, ...]]) -> list[str]:
    """What differs between the page and the command set, one line each."""
    named = {row.path for row in rows}
    problems = [f"no row for `{PROGRAM} {' '.join(p)}`" for p in sorted(commands - named)]
    problems += [
        f"row names `{PROGRAM} {' '.join(p)}`, which the app lacks"
        for p in sorted(named - commands)
    ]
    return problems


def headings(text: str) -> set[str]:
    """The anchors of the Markdown headings in `text` (GitHub slugs: lowercase, spaces to dashes)."""
    slugs: set[str] = set()
    for line in text.splitlines():
        match = re.fullmatch(r"#{1,6} (.+)", line)
        if match:
            slugs.add(
                re.sub(r"[^a-z0-9 -]", "", match.group(1).lower().replace("`", "")).replace(
                    " ", "-"
                )
            )
    return slugs


def page_rows() -> list[Row]:
    return parse_tables(TASK_PAGE.read_text(encoding="utf-8"))


def test_the_app_registers_the_groups_and_commands_the_page_walks() -> None:
    commands = registered_commands(app)
    assert len(commands) >= 15
    assert ("lake", "compact") in commands
    assert ("corpus", "slim") in commands
    assert ("cron", "install") in commands
    assert ("search",) in commands


def test_the_page_names_every_registered_command_and_no_other() -> None:
    problems = drift(page_rows(), registered_commands(app))
    assert not problems, "\n".join(problems)


def test_each_page_row_links_to_its_command_heading_in_the_cli_reference() -> None:
    anchors = headings(CLI_REFERENCE.read_text(encoding="utf-8"))
    for row in page_rows():
        page, _, fragment = row.target.partition("#")
        linked = (TASK_PAGE.parent / page).resolve()
        assert linked == CLI_REFERENCE, f"page line {row.line}: links to {row.target}"
        assert fragment == "-".join(row.path), (
            f"page line {row.line}: `{fragment}` is not the anchor of {' '.join(row.path)}"
        )
        assert fragment in anchors, (
            f"page line {row.line}: docs/reference/cli.md has no #{fragment}"
        )


def test_each_readme_row_names_a_command_and_links_its_heading_on_the_site() -> None:
    anchors = headings(CLI_REFERENCE.read_text(encoding="utf-8"))
    rows = parse_tables(README.read_text(encoding="utf-8"), README_SECTION)
    assert {row.path for row in rows} <= registered_commands(app)
    for row in rows:
        page, _, fragment = row.target.partition("#")
        assert page == CLI_REFERENCE_URL, f"README line {row.line}: links to {row.target}"
        assert fragment == "-".join(row.path), (
            f"README line {row.line}: `{fragment}` is not the anchor of {' '.join(row.path)}"
        )
        assert fragment in anchors, (
            f"README line {row.line}: docs/reference/cli.md has no #{fragment}"
        )


class TestTheComparisonIsNotVacuous:
    HEADER = "| Your goal | Command | What you get |\n| --- | --- | --- |"

    def test_no_section_fails(self) -> None:
        with pytest.raises(AssertionError, match="no `## What you can do` section"):
            parse_tables("# atif-sql\n\nno table here\n", README_SECTION)

    def test_zero_rows_fails(self) -> None:
        with pytest.raises(AssertionError, match="zero rows"):
            parse_tables(f"## Keep a history\n\n{self.HEADER}\n\n## Next\n")

    def test_a_table_with_another_header_is_not_a_task_table(self) -> None:
        other = "| Variable | Default | Moves |\n| --- | --- | --- |\n| `A` | `b` | c |"
        with pytest.raises(AssertionError, match="zero rows"):
            parse_tables(f"## Elsewhere\n\n{other}\n")

    def test_every_missing_row_is_named(self) -> None:
        # Built from the app, not from the page, so a row missing there fails one case only.
        commands = registered_commands(app)
        missing = {("lake", "compact"), ("cron", "status")}
        rows = [Row(path, "", 1) for path in sorted(commands - missing)]
        assert drift(rows, commands) == [
            "no row for `atif-sql cron status`",
            "no row for `atif-sql lake compact`",
        ]

    def test_a_row_the_app_lacks_is_named_by_the_comparison(self) -> None:
        commands = registered_commands(app)
        rows = [Row(path, "", 1) for path in sorted(commands | {("lake", "bogus")})]
        assert drift(rows, commands) == ["row names `atif-sql lake bogus`, which the app lacks"]

    def test_a_row_for_a_missing_command_is_named(self) -> None:
        planted = "| Plant | [`atif-sql lake bogus`](../../docs/reference/cli.md#lake-bogus) | x |"
        with pytest.raises(AssertionError, match="`bogus`, which the app lacks"):
            parse_tables(f"## Planted\n\n{self.HEADER}\n{planted}\n")

    def test_a_row_whose_command_is_not_linked_fails(self) -> None:
        with pytest.raises(AssertionError, match="not one linked code span"):
            parse_tables(f"## Planted\n\n{self.HEADER}\n| Plant | `atif-sql schema` | x |\n")

    def test_a_group_without_its_subcommand_fails(self) -> None:
        with pytest.raises(AssertionError, match="names a group or nothing"):
            command_path("atif-sql lake", 1)

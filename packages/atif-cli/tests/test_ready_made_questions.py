# SPDX-License-Identifier: Apache-2.0

"""The site's ready-made questions call macros the catalog has, the way the catalog defines them.

The "Ready-made questions" section of `site/authored/ready-made-questions.md` is a table of
commands a reader copies. The README's "Questions worth asking" section, which the same page
includes above it, links to the table. Each row runs one catalog macro through
`atif-sql query`, so a row can go wrong in three ways that DuckDB reports only when someone
runs it: the macro is called as a table when it returns one value (or the reverse), it is
given the wrong number of arguments, or the row says it needs only the corpus when the macro
reads the paid analysis. This file holds every row to the static catalog, the source
`atif-sql schema` prints, on all three.

What this cannot see: whether the words of a row describe what the macro returns. That is for
a reviewer, and `packages/atif-duck/tests/test_examples.py` executes a statement per macro.

Anti-vacuity: a page with no table fails rather than passing on nothing, the table must
hold free and paid rows, and each check is proved on a planted row.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import NamedTuple

import pytest

from atif_duck.domain.catalog import (
    ANALYTICS_MACRO_SIGNATURES,
    MACRO_SIGNATURES,
    TABLE_MACRO_NAMES,
)
from atif_duck.domain.examples import object_requires

#: Repository root: `packages/atif-cli/tests/` -> three parents up.
ROOT = Path(__file__).resolve().parents[3]
PAGE = ROOT / "site" / "authored" / "ready-made-questions.md"
#: The page as failures name it.
WHERE = PAGE.relative_to(ROOT).as_posix()
SECTION = "## Ready-made questions"
COLUMNS = ["Question", "Run", "What comes back", "Needs"]
#: What the Needs cell says for each `requires` value a row's macro can have.
NEEDS = {"core": "The corpus", "analytics": "Paid analysis", "text": "The text index"}
SIGNATURES = {**MACRO_SIGNATURES, **ANALYTICS_MACRO_SIGNATURES}

_CALL = re.compile(r"\b([a-z_]+)\(")
_PAIRS = {"(": ")", "[": "]"}


class Row(NamedTuple):
    """One table row: the SQL its command runs, what it says it needs, and its line on the page."""

    sql: str
    needs: str
    line: int


def rows(text: str) -> list[Row]:
    """The rows of the table under the page's ready-made questions section."""
    lines = text.splitlines()
    if SECTION not in lines:
        msg = f"{WHERE}: no `{SECTION}` section"
        raise AssertionError(msg)
    found: list[Row] = []
    for number, line in enumerate(
        lines[lines.index(SECTION) + 1 :], start=lines.index(SECTION) + 2
    ):
        if line.startswith("## "):
            break
        cells = [cell.strip() for cell in line.strip().strip("|").split(" | ")]
        if not line.startswith("|") or cells == COLUMNS or set(line) <= set("|- "):
            continue
        command = re.fullmatch(r"`(atif-sql query .+)`", cells[1]) if len(cells) == 4 else None
        if command is None:
            msg = f"{WHERE} line {number}: not a question, one `atif-sql query` command, and two cells"
            raise AssertionError(msg)
        found.append(Row(shlex.split(command.group(1))[-1], cells[3], number))
    if not found:
        msg = f"{WHERE}: no rows under `{SECTION}`"
        raise AssertionError(msg)
    return found


def argument_count(sql: str, opened: int) -> int:
    """How many arguments the call whose `(` is at `sql[opened]` passes."""
    closers: list[str] = []
    commas = 0
    quoted = False
    for at in range(opened, len(sql)):
        char = sql[at]
        if char == "'":
            quoted = not quoted
        elif quoted:
            continue
        elif char in _PAIRS:
            closers.append(_PAIRS[char])
        elif closers and char == closers[-1]:
            closers.pop()
            if not closers:
                return 0 if not sql[opened + 1 : at].strip() else commas + 1
        elif char == "," and len(closers) == 1:
            commas += 1
    msg = f"unclosed call in {sql!r}"
    raise AssertionError(msg)


def problems(row: Row) -> list[str]:
    """What is wrong with one row against the catalog, one line each."""
    calls = [call for call in _CALL.finditer(row.sql) if call.group(1) in SIGNATURES]
    if len(calls) != 1:
        return [f"line {row.line}: the command calls {len(calls)} catalog macros, not one"]
    name = calls[0].group(1)
    found: list[str] = []
    passed = argument_count(row.sql, calls[0].end() - 1)
    if passed != len(SIGNATURES[name]):
        found.append(
            f"line {row.line}: {name} takes {len(SIGNATURES[name])} arguments, and the row passes {passed}"
        )
    as_table = re.search(rf"\bFROM {name}\(", row.sql) is not None
    if as_table != (name in TABLE_MACRO_NAMES):
        kind = "a table" if name in TABLE_MACRO_NAMES else "one value"
        found.append(f"line {row.line}: {name} returns {kind}, and the row calls it the other way")
    if row.needs != NEEDS.get(object_requires(name)):
        found.append(
            f"line {row.line}: {name} requires {object_requires(name)}, and the row says "
            f"`{row.needs}`"
        )
    return found


def test_every_row_calls_one_macro_as_the_catalog_defines_it() -> None:
    table = rows(PAGE.read_text(encoding="utf-8"))
    found = [problem for row in table for problem in problems(row)]
    assert found == [], "\n" + "\n".join(found)


def test_the_table_holds_free_and_paid_questions() -> None:
    table = rows(PAGE.read_text(encoding="utf-8"))
    assert len(table) >= 8
    assert {row.needs for row in table} == set(NEEDS.values())


@pytest.mark.parametrize(
    ("sql", "needs", "expected"),
    [
        # A macro that returns one value, called as a table.
        ("SELECT * FROM model_used('s')", "The corpus", "model_used returns one value"),
        # A table macro, called as a value.
        ("SELECT tool_rank(30)", "The corpus", "tool_rank returns a table"),
        # One argument too many, and one too few.
        ("SELECT * FROM tool_rank(30, 5) LIMIT 10", "The corpus", "tool_rank takes 1 arguments"),
        ("SELECT * FROM friction_examples('x')", "Paid analysis", "friction_examples takes 2"),
        # A paid macro in a row that says it is free, and the reverse.
        ("SELECT * FROM work_mix(30)", "The corpus", "work_mix requires analytics"),
        ("SELECT * FROM skill_rank(30)", "Paid analysis", "skill_rank requires core"),
        # No macro of the catalog at all.
        ("SELECT count(*) FROM sessions", "The corpus", "calls 0 catalog macros"),
    ],
)
def test_a_planted_row_is_reported(sql: str, needs: str, expected: str) -> None:
    found = problems(Row(sql, needs, 1))
    assert any(expected in problem for problem in found), found


def test_arguments_are_counted_through_lists_quotes_and_nested_calls() -> None:
    assert argument_count("f(['a', 'b'])", 1) == 1
    assert argument_count("f('a, b', 10)", 1) == 2
    assert argument_count("f(g(1, 2), 3)", 1) == 2
    assert argument_count("f()", 1) == 0


def test_a_page_with_no_table_fails_instead_of_passing_on_nothing() -> None:
    with pytest.raises(AssertionError, match="no `## Ready-made questions` section"):
        rows("# atif-sql\n\n## Quick start\n")
    with pytest.raises(AssertionError, match="no rows"):
        rows(f"{SECTION}\n\nNo table.\n\n## Next\n")
    with pytest.raises(AssertionError, match="not a question"):
        rows(
            f"{SECTION}\n\n| {' | '.join(COLUMNS)} |\n| --- | --- | --- | --- |\n| Q | `ls` | x | y |\n"
        )

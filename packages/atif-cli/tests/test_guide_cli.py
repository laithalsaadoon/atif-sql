# SPDX-License-Identifier: Apache-2.0

"""``atif-sql guide`` prints the guide the README prints, and nothing else.

The guide a coding agent follows is a fenced block in the README's "Use it with your agent"
section, and the README is its owner (``test_agent_rules.py`` holds the two copies of its
rules to that block). The command prints a constant, ``atif_cli.guide.GUIDE``, so the text
ships in the wheel. This file holds the constant to the README's block, word for word, so
neither can change alone.

It also holds the guide to the app: every ``atif-sql`` command the guide tells an agent to
run is one the app registers, so a renamed command fails here before an agent meets it.

Anti-vacuity: a README with no guide block fails rather than comparing against nothing, and
the guide must name several commands for the second check to mean anything.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from atif_cli.app import app
from atif_cli.guide import GUIDE, guide

#: Repository root: `packages/atif-cli/tests/` -> three parents up.
ROOT = Path(__file__).resolve().parents[3]
README = ROOT / "README.md"
README_SECTION = "## Use it with your agent"
#: The line of the guide that heads its rules: what tells the guide's block from any other.
MARKER = "Rules:"

_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")
_COMMAND = re.compile(r"`atif-sql ([a-z]+)")


def readme_guide(text: str) -> str:
    """The body of the fenced block that holds `Rules:` under the README's guide section."""
    in_section = False
    fence: str | None = None
    body: list[str] = []
    for line in text.splitlines():
        opened = _FENCE.match(line)
        if fence is None:
            if opened is not None:
                fence = str(opened.group(1))
                body = []
            elif line.startswith("## "):
                in_section = line == README_SECTION
        elif line.strip() == fence:
            if in_section and MARKER in body:
                return "\n".join(body) + "\n"
            fence = None
        else:
            body.append(line)
    msg = f"README.md: no fenced block with a `{MARKER}` line under `{README_SECTION}`"
    raise AssertionError(msg)


def test_the_command_is_registered() -> None:
    assert "guide" in app.resolved_commands()


def test_the_guide_is_the_readme_block_word_for_word() -> None:
    assert readme_guide(README.read_text(encoding="utf-8")) == GUIDE


def test_the_command_prints_the_guide_after_one_blank_line(
    capsys: pytest.CaptureFixture[str],
) -> None:
    guide()
    captured = capsys.readouterr()
    assert captured.out == f"\n{GUIDE}"
    assert captured.err == ""


def test_every_command_the_guide_names_is_one_the_app_registers() -> None:
    named = set(_COMMAND.findall(GUIDE))
    assert len(named) >= 5
    registered = {name for name in app if not name.startswith("-")}
    assert named <= registered, sorted(named - registered)


def test_a_readme_with_no_guide_block_fails_instead_of_comparing_nothing() -> None:
    with pytest.raises(AssertionError, match="no fenced block"):
        readme_guide(f"# Title\n\n{README_SECTION}\n\n```text\nNo rules here.\n```\n")
    with pytest.raises(AssertionError, match="no fenced block"):
        readme_guide(f"## Elsewhere\n\n```markdown\n{MARKER}\n```\n\n{README_SECTION}\n\nText.\n")


def test_the_parser_reads_the_block_under_the_section_and_stops_at_its_fence() -> None:
    text = (
        f"{README_SECTION}\n\n```bash\natif-sql guide\n```\n\n"
        f"```markdown\n## Past sessions\n\n{MARKER}\n\n1. One.\n```\n\nAfter.\n"
    )
    assert readme_guide(text) == f"## Past sessions\n\n{MARKER}\n\n1. One.\n"

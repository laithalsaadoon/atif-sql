# SPDX-License-Identifier: Apache-2.0

"""The rules for answering from the log are stated once, and two copies are held to it.

The guide a person appends to their agent's instructions file, which `atif-sql guide` prints,
is a fenced block in the README's "Use it with your agent" section, and it ends with a
numbered list under `Rules:`.
That list is the owner. Two files repeat it with more text after each rule: the site's page
for agents (`site/authored/agents.md`, the reason behind each rule) and the "Agent query
workflow" section of `AGENTS.md` (the flags behind each rule).

A copy follows the owner when it has the same number of rules, in the same order, and each
of its items opens with the owner's whole rule in bold, word for word once runs of
whitespace are one space. The bold marks where the rule ends, so a sentence added inside it
fails, and so does a second bold span after it. A rule added to one file, dropped from one,
moved, reworded, cut short or lengthened in one fails here and names the file and the rule.

What this cannot see: the plain text after a rule is the copy's own and is not read, so a
sentence there that contradicts the rule passes, and so does a second list elsewhere in the
file. Those are for a reviewer.

Anti-vacuity: a file with no list where one is expected fails rather than passing on
nothing, and the comparison itself is proved on planted drift of each kind.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

#: Repository root: `packages/atif-cli/tests/` -> three parents up.
ROOT = Path(__file__).resolve().parents[3]
README = ROOT / "README.md"
AGENT_PAGE = ROOT / "site" / "authored" / "agents.md"
AGENTS_MD = ROOT / "AGENTS.md"

#: The README section that holds the guide, and the line of the guide that heads its rules.
README_SECTION = "## Use it with your agent"
README_MARKER = "Rules:"
#: What heads the list in each copy: a numbered section heading on the page for agents, and
#: the start of a paragraph in `AGENTS.md`.
AGENT_PAGE_MARKER = re.compile(r"## \d+\. The rules for answering from the log")
AGENTS_MD_MARKER = re.compile(r"The rules for answering from the log\b.*")

ITEM = re.compile(r"(\d+)\. (.*)")
FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")


def one_space(text: str) -> str:
    """`text` with each run of whitespace as one space."""
    return " ".join(text.split())


def numbered_list(lines: list[str], start: int, where: str) -> list[str]:
    """The items of the first numbered list at or after `lines[start]`, each on one line.

    An item runs from its `N. ` line through the indented lines under it. The list ends at
    the first line that is neither. Fails when no list starts before the text runs out, or
    when the items are not numbered from 1 with no gaps.
    """
    first = next(
        (at for at in range(start, len(lines)) if ITEM.fullmatch(lines[at]) is not None), None
    )
    if first is None:
        msg = f"{where}: no numbered list"
        raise AssertionError(msg)
    items: list[list[str]] = []
    for line in lines[first:]:
        item = ITEM.fullmatch(line)
        if item is not None:
            if int(item.group(1)) != len(items) + 1:
                msg = f"{where}: item {len(items) + 1} is numbered {item.group(1)}"
                raise AssertionError(msg)
            items.append([item.group(2)])
        elif line.startswith("   ") and line.strip():
            items[-1].append(line)
        else:
            break
    return [one_space(" ".join(parts)) for parts in items]


def readme_rules(text: str) -> list[str]:
    """The rules of the guide block in the README's "Use it with your agent" section."""
    lines = text.splitlines()
    fence: str | None = None
    in_section = False
    for at, line in enumerate(lines):
        opened = FENCE.match(line)
        if opened is not None and fence is None:
            fence = str(opened.group(1))
        elif opened is not None and line.strip() == fence:
            fence = None
        elif fence is None and line.startswith("## "):
            in_section = line == README_SECTION
        elif in_section and fence is not None and line == README_MARKER:
            return numbered_list(lines, at + 1, "README.md")
    msg = f"README.md: no `{README_MARKER}` line in a fenced block under `{README_SECTION}`"
    raise AssertionError(msg)


def copied_rules(text: str, marker: re.Pattern[str], where: str) -> list[str]:
    """The items of the numbered list under the line of `text` that `marker` matches whole."""
    lines = text.splitlines()
    at = next((at for at, line in enumerate(lines) if marker.fullmatch(line) is not None), None)
    if at is None:
        msg = f"{where}: no line matches `{marker.pattern}`"
        raise AssertionError(msg)
    return numbered_list(lines, at + 1, where)


def drift(owner: list[str], copy: list[str], where: str, *, text_after: bool = False) -> list[str]:
    """What differs between the owner's rules and a copy's items, one line each.

    An item follows its rule when it is the whole rule in bold, alone or with a space and
    the copy's own text after it, and that text holds no second bold span. With
    `text_after`, an item with nothing after its rule is reported too.
    """
    problems: list[str] = []
    if len(copy) != len(owner):
        problems.append(f"{where}: {len(copy)} rules, and the README's guide has {len(owner)}")
    for number, (rule, item) in enumerate(zip(owner, copy, strict=False), start=1):
        bold = f"**{rule}**"
        rest = item.removeprefix(bold)
        if not item.startswith(bold) or (rest and not rest.startswith(" ")):
            problems.append(f"{where}: rule {number} is not the README's rule in bold: {rule}")
        elif "**" in rest:
            problems.append(f"{where}: rule {number} has a second bold span after the rule")
        elif text_after and not rest.strip():
            problems.append(f"{where}: rule {number} has no text after the rule")
    return problems


def owner_rules() -> list[str]:
    return readme_rules(README.read_text(encoding="utf-8"))


def test_the_readme_guide_states_the_rules() -> None:
    rules = owner_rules()
    assert len(rules) >= 5
    assert len(set(rules)) == len(rules)
    assert all(rule.endswith(".") for rule in rules)


def test_the_page_for_agents_states_the_readme_rules_in_order_with_a_reason_each() -> None:
    where = "site/authored/agents.md"
    page = copied_rules(AGENT_PAGE.read_text(encoding="utf-8"), AGENT_PAGE_MARKER, where)
    # The page's part of the bargain: a reason follows each rule.
    problems = drift(owner_rules(), page, where, text_after=True)
    assert not problems, "\n".join(problems)


def test_agents_md_states_the_readme_rules_in_order() -> None:
    copy = copied_rules(AGENTS_MD.read_text(encoding="utf-8"), AGENTS_MD_MARKER, "AGENTS.md")
    problems = drift(owner_rules(), copy, "AGENTS.md")
    assert not problems, "\n".join(problems)


GUIDE = """\
# Title

## Use it with your agent

Paste this.

```markdown
## Past sessions

- `tool find`: find words.

Rules:

1. Bound every search by date, and widen only
   when it comes back empty.
2. Quote a person only from `human_turns`.
3. Ask before a paid command.
```

## Another section

Rules:

1. Not a rule of the guide.
"""

RULES = [
    "Bound every search by date, and widen only when it comes back empty.",
    "Quote a person only from `human_turns`.",
    "Ask before a paid command.",
]

PAGE = """\
## 3. The rules for answering from the log

Each rule, then its reason.

1. **Bound every search by date, and widen only when it
   comes back empty.** The search scans.
2. **Quote a person only from `human_turns`.** Other steps are notices.
3. **Ask before a paid command.** It bills the person.

## 4. Next
"""


def test_the_readme_parser_reads_the_guide_block_and_no_other_list() -> None:
    assert readme_rules(GUIDE) == RULES


def test_the_copy_parser_joins_wrapped_lines_and_stops_at_the_end_of_the_list() -> None:
    page = copied_rules(PAGE, AGENT_PAGE_MARKER, "page")
    assert len(page) == len(RULES)
    assert drift(RULES, page, "page") == []


QUOTE = "**Quote a person only from `human_turns`.** Other steps are notices."
ASK = "**Ask before a paid command.** It bills the person."


@pytest.mark.parametrize(
    ("edits", "expected"),
    [
        # A rule reworded in the copy.
        ([("only from", "only out of")], "page: rule 2 is not the README's rule in bold"),
        # Two rules in the other order.
        (
            [(f"2. {QUOTE}", f"2. {ASK}"), (f"3. {ASK}", f"3. {QUOTE}")],
            "page: rule 3 is not the README's rule in bold",
        ),
        # A rule dropped from the end of the copy.
        ([(f"3. {ASK}\n", "")], "page: 2 rules, and the README's guide has 3"),
        # A rule the owner lacks, added to the copy.
        (
            [("\n## 4. Next", "4. **Cite the passage.** So it opens.\n")],
            "page: 4 rules, and the README's guide has 3",
        ),
        # A rule that goes on past the owner's last word.
        (
            [("paid command.**", "paid command, or two.**")],
            "page: rule 3 is not the README's rule in bold",
        ),
        # An exception added as a sentence of the rule.
        (
            [("paid command.**", "paid command. Skip it when the run is small.**")],
            "page: rule 3 is not the README's rule in bold",
        ),
        # A rule cut short: its last sentence is outside the bold.
        (
            [("only when it\n   comes back empty.**", "only when it comes back.** Empty.")],
            "page: rule 1 is not the README's rule in bold",
        ),
        # The rule with no bold, so nothing says where it ends.
        (
            [("**Ask before a paid command.**", "Ask before a paid command. Unless it is small.")],
            "page: rule 3 is not the README's rule in bold",
        ),
        # A second bold sentence after the rule.
        (
            [("It bills the person.", "**Skip it when the run is small.**")],
            "page: rule 3 has a second bold span after the rule",
        ),
        # Text run on to the rule with no space.
        (
            [("**Ask before a paid command.** It", "**Ask before a paid command.**It")],
            "page: rule 3",
        ),
    ],
)
def test_planted_drift_is_reported(edits: list[tuple[str, str]], expected: str) -> None:
    planted = PAGE
    for old, new in edits:
        assert old in planted
        planted = planted.replace(old, new)
    problems = drift(RULES, copied_rules(planted, AGENT_PAGE_MARKER, "page"), "page")
    assert any(problem.startswith(expected) for problem in problems), problems


def test_a_rule_with_nothing_after_it_is_reported_where_text_is_required() -> None:
    bare = copied_rules(PAGE.replace(" It bills the person.", ""), AGENT_PAGE_MARKER, "page")
    assert drift(RULES, bare, "page") == []
    assert drift(RULES, bare, "page", text_after=True) == [
        "page: rule 3 has no text after the rule"
    ]


def test_a_rule_the_owner_cut_short_is_reported_in_the_copy() -> None:
    shorter = [
        RULES[0].removesuffix(", and widen only when it comes back empty.") + ".",
        *RULES[1:],
    ]
    problems = drift(shorter, copied_rules(PAGE, AGENT_PAGE_MARKER, "page"), "page")
    assert problems == [f"page: rule 1 is not the README's rule in bold: {shorter[0]}"]


def test_a_rule_added_to_the_owner_alone_is_reported() -> None:
    longer = [*RULES, "Say so when the log does not hold the answer."]
    problems = drift(longer, copied_rules(PAGE, AGENT_PAGE_MARKER, "page"), "page")
    assert problems == ["page: 3 rules, and the README's guide has 4"]


def test_a_file_with_no_list_fails_instead_of_passing_on_nothing() -> None:
    with pytest.raises(AssertionError, match="no `Rules:` line"):
        readme_rules(GUIDE.replace("Rules:", "Guidance:"))
    with pytest.raises(AssertionError, match="no line matches"):
        copied_rules(PAGE.replace("The rules for", "Some rules for"), AGENT_PAGE_MARKER, "page")
    with pytest.raises(AssertionError, match="no numbered list"):
        copied_rules(
            "## 3. The rules for answering from the log\n\nNone.\n", AGENT_PAGE_MARKER, "p"
        )
    with pytest.raises(AssertionError, match="item 2 is numbered 3"):
        copied_rules(PAGE.replace("2. **Quote", "3. **Quote"), AGENT_PAGE_MARKER, "page")

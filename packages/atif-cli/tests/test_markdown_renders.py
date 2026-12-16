# SPDX-License-Identifier: Apache-2.0

"""The Markdown a reader opens on GitHub or PyPI has no text a renderer shows as written.

GitHub and PyPI render Markdown by the CommonMark rules, and one of them is easy to trip. A
line that begins with `<!--` opens an HTML block, even in the middle of a paragraph, and the
block runs to the end of the line that holds `-->`. Everything on those lines is passed
through as HTML, so `<!-- note -->See the [guide](https://example.com/).` reaches the reader
with its brackets and parentheses. On 2026-12-16 README.md had three sentences like that,
each on a line that began with a `readme-only:start` marker, and one of them had been there
since v0.11.0. No check read the file the way a renderer does: the site build leaves those
sentences out, and the link checks read where a link goes, which was right in all three.

This file parses each Markdown file with markdown-it-py, a CommonMark parser that is in the
locked environment because rich depends on it, and reports two things:

- an HTML block that opens with a comment and holds anything but comments, with the text a
  reader would see as written;
- link syntax, `[text](url)`, left in the text of a paragraph, a heading, a list item, a
  table cell or an HTML block, which is what a link looks like when it did not become one.

`SCOPE` names the files: the root manuals, the docs tree, the pages under `site/authored/`,
each package's README, and the README beside the worked example's fixture. A file git
ignores is not read. A comment on a line of its own, the form that wraps whole blocks, is an
HTML block with nothing else in it and passes. So does a comment after the first character
of a line, which is inline.

What this cannot see: a placeholder in angle brackets outside a code span, such as `<name>`,
which a renderer reads as an HTML tag and GitHub then drops; Markdown other than a link
inside an HTML block that opens with a tag (bold or a code span under `<details>` with no
blank line between); a link that renders and goes to the wrong place; and what a renderer
adds to CommonMark, such as GitHub's alerts. A page that means to show `[text](url)` writes
it in a code span, which is not read.

Anti-vacuity: each glob in `SCOPE` has a floor and the README must parse into links, so a
moved tree or a parser that reads nothing fails rather than passing. Each report is proved
on a planted defect, the three README lines as they were among them, and one is planted at
the end of the real README, where an unclosed fence above it would hide it.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
from markdown_it import MarkdownIt

#: Repository root: `packages/atif-cli/tests/` -> three parents up.
ROOT = Path(__file__).resolve().parents[3]
README = ROOT / "README.md"

#: The Markdown a reader opens on GitHub or PyPI, as globs under ROOT, each with the fewest
#: files it may match. `CLAUDE.md` is a link to `AGENTS.md` and is read once, as `AGENTS.md`.
SCOPE = {
    "*.md": 7,
    "docs/**/*.md": 15,
    "site/authored/*.md": 7,
    "packages/*/README.md": 7,
    "packages/atif-cli/tests/fixtures/readme_story/README.md": 1,
}

#: CommonMark with the two GitHub extensions that change which text is a paragraph's.
PARSER = MarkdownIt("commonmark").enable(["table", "strikethrough"])

#: An inline link, as it reads when it stayed text: a label, then a target that may never
#: close. A label may wrap onto the next line.
LINK = re.compile(r"\[[^\]]+\]\([^)\n]*\)?")
COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
TAG = re.compile(r"<[^>]+>")
#: A page under `site/authored/` opens with YAML between two `---` lines. GitHub shows it as
#: a table, and CommonMark alone would read its last line as a heading.
FRONT_MATTER = re.compile(r"\A---\n.*?\n---\n", re.DOTALL)
#: What stands in for a code span or an image, so the text on its two sides does not join.
OPAQUE = "\x00"


def ignored(root: Path, paths: set[Path]) -> set[Path]:
    """The members of `paths` that git ignores; none when git is absent or `root` is no repository.

    `docs/.packets/` and `docs/parity/` exist only in a working tree, so reading them would
    make a laptop's run disagree with CI's, as `scripts/vale_gate.py` says of the same paths.
    """
    git = shutil.which("git")
    if git is None or not paths:
        return set()
    answer = subprocess.run(  # noqa: S603 - git with fixed flags, our own paths on stdin
        [git, "check-ignore", "--stdin"],
        cwd=root,
        input="\n".join(path.relative_to(root).as_posix() for path in sorted(paths)),
        capture_output=True,
        text=True,
        check=False,
    )
    # 0: some ignored, 1: none ignored; anything else (not a repository) keeps them all.
    if answer.returncode not in (0, 1):
        return set()
    return {root / line for line in answer.stdout.splitlines() if line}


def scope(root: Path = ROOT) -> dict[str, list[Path]]:
    """The files each `SCOPE` glob matches, sorted, keyed by glob. Fails on a glob below its floor.

    A file git ignores is left out, and so is a link to another file.
    """
    matched = {
        pattern: {path for path in root.glob(pattern) if path.is_file() and not path.is_symlink()}
        for pattern in SCOPE
    }
    left_out = ignored(root, set().union(*matched.values()))
    found = {pattern: sorted(paths - left_out) for pattern, paths in matched.items()}
    short = [
        f"{pattern} matched {len(paths)} files, below its floor of {SCOPE[pattern]}"
        for pattern, paths in found.items()
        if len(paths) < SCOPE[pattern]
    ]
    if short:
        raise AssertionError("\n".join(short))
    return found


def without_front_matter(text: str) -> str:
    """`text` with its YAML front matter as blank lines, so every line keeps its number."""
    opened = FRONT_MATTER.match(text)
    return text if opened is None else "\n" * opened.group(0).count("\n") + text[opened.end() :]


def one_line(text: str, limit: int = 90) -> str:
    """`text` on one line, cut to `limit` characters, for a failure message."""
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else f"{flat[:limit]}..."


def line_of(text: str, at: int, first_line: int) -> int:
    """The line `text[at]` is on, when `text` starts on `first_line`."""
    return first_line + text.count("\n", 0, at)


def html_block_problems(content: str, first_line: int) -> list[str]:
    """What is wrong with one HTML block that starts on `first_line`, one line each."""
    # Each comment becomes its own line breaks, so what is left keeps its line.
    rest = COMMENT.sub(lambda comment: "\n" * comment.group(0).count("\n"), content)
    if content.lstrip().startswith("<!--") and rest.strip():
        offset = next(at for at, line in enumerate(rest.split("\n")) if line.strip())
        problem = (
            f"line {first_line + offset}: the line begins with an HTML comment, so a renderer "
            f"passes it through as HTML and shows `{one_line(rest)}` as written. Move the "
            "comment to the end of the line above, or give it a line of its own."
        )
        return [problem]
    visible = TAG.sub("", rest)
    advice = (
        "is inside an HTML block, where a renderer shows it as written. Put a blank line "
        "between the tag and the Markdown."
    )
    return [
        f"line {line_of(visible, link.start(), first_line)}: `{one_line(link.group(0))}` {advice}"
        for link in LINK.finditer(visible)
    ]


def problems(text: str) -> list[str]:
    """What a CommonMark renderer would show as written in `text`, one line each."""
    found: list[str] = []
    first_line = 1
    for token in PARSER.parse(without_front_matter(text)):
        if token.map is not None:
            first_line = token.map[0] + 1
        if token.type == "html_block":
            found.extend(html_block_problems(token.content, first_line))
        elif token.type == "inline":
            visible = "".join(
                child.content
                if child.type == "text"
                else "\n"
                if child.type in {"softbreak", "hardbreak"}
                else OPAQUE
                if child.type in {"code_inline", "image"}
                else ""
                for child in token.children or []
            )
            advice = "did not become a link. A renderer shows it as written."
            found.extend(
                f"line {line_of(visible, link.start(), first_line)}: "
                f"`{one_line(link.group(0))}` {advice}"
                for link in LINK.finditer(visible)
            )
    return found


def links(text: str) -> int:
    """How many links `text` parses into."""
    return sum(
        child.type == "link_open"
        for token in PARSER.parse(without_front_matter(text))
        for child in token.children or []
    )


def test_no_file_has_text_a_renderer_shows_as_written() -> None:
    files = sorted({path for paths in scope().values() for path in paths})
    found = [
        f"{path.relative_to(ROOT).as_posix()} {problem}"
        for path in files
        for problem in problems(path.read_text(encoding="utf-8"))
    ]
    assert found == [], "\n" + "\n".join(found)


def test_the_scope_holds_the_readme_and_its_links_are_read_as_links() -> None:
    assert README in scope()["*.md"]
    assert ROOT / "AGENTS.md" in scope()["*.md"]
    assert links(README.read_text(encoding="utf-8")) >= 20


def test_a_glob_below_its_floor_fails_instead_of_passing_on_fewer_files(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("# t\n", encoding="utf-8")
    with pytest.raises(AssertionError) as raised:
        scope(tmp_path)
    assert r"*.md matched 1 files, below its floor of 7" in str(raised.value)
    assert "docs/**/*.md matched 0 files, below its floor of 15" in str(raised.value)


#: The three README sentences as they were on 2026-12-16: the last line of the paragraph,
#: then what the line under it carried after its `readme-only:start` marker, which is the
#: text GitHub showed as written.
_SITE = "https://laithalsaadoon.github.io/atif-sql"
_START = "<!-- readme-only:start -->"
_END = "<!-- readme-only:end -->"
_AS_IT_WAS = [
    (
        "`atif://projects-demo/e16f3a27-4d8b-4c59-a3e0-9b7c5d21f605#2-11`.",
        f"The [quick start]({_SITE}/quickstart/)",
    ),
    (
        "[Questions worth asking](#questions-worth-asking) has both kinds.",
        f"[Use it with your agent]({_SITE}/with-your-agent/)",
    ),
    (
        "Everything is a file under `~/.atif-sql/`, and the corpus is the source of truth.",
        f"[How it works]({_SITE}/how-it-works/)",
    ),
]


@pytest.mark.parametrize(("above", "shown"), _AS_IT_WAS)
def test_each_readme_line_as_it_was_is_reported(above: str, shown: str) -> None:
    found = problems(f"{above}\n{_START}{shown}\non the site has more.{_END}\n")
    assert len(found) == 1, found
    assert found[0].startswith(
        "line 2: the line begins with an HTML comment, so a renderer passes it through as HTML "
        f"and shows `{shown}` as written."
    )
    # The same sentence with the marker at the end of the line above is one paragraph.
    assert problems(f"{above}{_START}\n{shown}\non the site has more.{_END}\n") == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # A comment that begins a line, with text after it: no link is needed to fail.
        ("Text.\n\n<!-- note -->Shown **as written**.\n", "line 3: the line begins with"),
        # A comment that runs over lines, then text on the line that closes it.
        ("<!-- a\nb\n-->and `then` text.\n", "line 3: the line begins with"),
        # A comment that begins a line inside a list item and a quotation.
        ("- Item.\n  <!-- c -->[a](https://example.com/)\n", "line 2: the line begins with"),
        ("> Quoted.\n> <!-- c -->[a](https://example.com/)\n", "line 2: the line begins with"),
        # A comment that is never closed takes the rest of the file.
        ("Text.\n\n<!-- open\n\n[a](https://example.com/)\n", "line 3: the line begins with"),
        # A link under a tag with no blank line between them.
        (
            "<details>\n<summary>More</summary>\n[a](https://example.com/)\n</details>\n",
            "line 3: `[a](https://example.com/)` is inside an HTML block",
        ),
        # A link whose target is cut by a space, in a paragraph, a heading and a table cell.
        ("One\n[a](https://example.com/a b) two.\n", "line 2: `[a](https://example.com/a b)` did"),
        ("## See [the guide](guide.md\n", "line 1: `[the guide](guide.md` did not become"),
        ("| A |\n| --- |\n| [a](b c) |\n", "line 3: `[a](b c)` did not become a link"),
        # Emphasis in the label does not hide it.
        ("See [**the** guide](guide.md now.\n", "line 1: `[the guide](guide.md now.` did"),
    ],
)
def test_a_planted_defect_is_reported(text: str, expected: str) -> None:
    found = problems(text)
    assert len(found) == 1, found
    assert expected in found[0]


def test_a_defect_planted_at_the_end_of_the_real_readme_is_reported() -> None:
    text = README.read_text(encoding="utf-8")
    planted = f"{text.rstrip('\n')}\n\nText.\n<!-- note -->See the [guide](https://example.com/).\n"
    line = planted.count("\n")
    assert problems(text) == []
    found = problems(planted)
    assert len(found) == 1, found
    assert found[0].startswith(f"line {line}: the line begins with an HTML comment")


@pytest.mark.parametrize(
    "text",
    [
        # A comment on a line of its own, around whole blocks.
        f"Before.\n\n{_START}\nSee the [site](https://example.com/).\n\n{_END}\n\nAfter.\n",
        # A comment after the first character of a line is inline.
        f"Kept.{_START}\nSee the [site](https://example.com/).{_END}\n",
        "Kept. <!-- note --> See the [site](https://example.com/).\n",
        # Markdown under a tag after a blank line is Markdown again.
        "<details>\n<summary>More</summary>\n\n[a](https://example.com/)\n\n</details>\n",
        # Link syntax a page means to show, in a code span, a fence and an indented block.
        "Write `[text](url)`, and `<!-- a comment -->` hides text.\n",
        "```markdown\n<!-- note -->[a](https://example.com/)\n```\n",
        "Text.\n\n    <!-- note -->[a](https://example.com/)\n",
        # Front matter, which is not the page's text.
        "---\ntitle: T\ndescription: See [a](b) there.\n---\n\nBody with [a](https://example.com/).\n",
        # Brackets and parentheses that are not a link.
        "The call `f(x)` returns a list [1] (see below), and [!NOTE] is an alert.\n",
    ],
)
def test_text_that_renders_as_written_is_not_reported(text: str) -> None:
    assert problems(text) == []

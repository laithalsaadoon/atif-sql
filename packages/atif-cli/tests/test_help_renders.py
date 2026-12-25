# SPDX-License-Identifier: Apache-2.0

"""Every command's ``--help`` renders whole: nothing dropped, nothing leaked, a line per flag.

``--help`` is reference documentation, and cyclopts builds it from each
command's docstring in three steps that each lose text without an error:

* docstring_parser picks the docstring's style by counting the sections each
  style finds. A line that starts with a reST role (``:data:`X```) is read as
  a reST field and the description stops there. A dashed ``Examples`` or
  ``Notes`` heading is a numpydoc section that cyclopts never prints. Anything
  after ``Parameters`` is read as a parameter.
* The description is rendered as Markdown, where ``::`` is two colons, a
  heading can be left with nothing under it, and text in angle brackets
  outside a code span is raw HTML that the renderer drops.
* A flag's row is filled from the ``Parameters`` entry that carries its
  Python name, and is blank without one.

The test walks the cyclopts app the way ``test_task_page`` does (groups
included), renders each page at 110 columns, and reports every problem with
the command and the line. Anti-vacuity: each check is proved on a planted
defect in a small app of its own, and the walk must reach the exact number of
pages the app has.

The structure checks read the description through ``docstring_parser``, ``rich``
and ``markdown_it``, which cyclopts brings in and this workspace does not
declare: they are the libraries that turn the docstring into the page, so the
test reads what they make of it. A cyclopts release that changes its renderer
changes what this module has to import.

The top-level tagline is the product's one-line description, which
``site/tests/description.test.ts`` holds equal across the site, the landing
page and both ``pyproject.toml`` summaries; here it is held to those
summaries.
"""

from __future__ import annotations

import inspect
import io
import re
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import cyclopts
import docstring_parser
import pytest
from cyclopts.help import format_doc
from rich.console import Console
from rich.markdown import Markdown

from atif_cli.app import app

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from markdown_it.token import Token

#: Repository root: `packages/atif-cli/tests/` -> three parents up.
ROOT = Path(__file__).resolve().parents[3]

#: The width the pages are rendered at.
WIDTH = 110

#: A Sphinx role as it reads once Markdown has eaten the backticks: ``:func:name``.
SPHINX_ROLE = re.compile(r"(?<![\w:]):(?:func|mod|data|class|meth|attr|obj|exc|ref|doc|py:\w+):\S")

#: What a sentence, or a parenthesis around its end, closes with.
SENTENCE_END = (".", ")", "?", "!")

#: Pages the real app yields: the root, its nineteen commands (three of them groups), and the
#: seven commands under ``lake``, ``cron`` and ``corpus``. A command added to the app raises it.
PAGES = 27

Path_ = tuple[str, ...]


def subcommands(node: cyclopts.App) -> list[str]:
    """The names registered under `node`, without cyclopts' own `--help` and `--version`."""
    return [name for name in node if not name.startswith("-")]


def pages(node: cyclopts.App, prefix: Path_ = ()) -> Iterator[tuple[Path_, cyclopts.App]]:
    """Every help page under `node`: the node itself, each group, and each command."""
    yield prefix, node
    for name in subcommands(node):
        yield from pages(node[name], (*prefix, name))


def render(root: cyclopts.App, path: Path_) -> str:
    """What `<root> <path> --help` prints on a terminal `WIDTH` columns wide, without color."""
    console = Console(file=io.StringIO(), width=WIDTH, force_terminal=False, color_system=None)
    root.help_print(list(path), console=console)
    assert isinstance(console.file, io.StringIO)
    return console.file.getvalue()


def text_problems(rendered: str) -> list[str]:
    """Markup that reached the reader as text, each with the rendered line it sits on."""
    found: list[str] = []
    for number, line in enumerate(rendered.splitlines(), start=1):
        text = line.strip()
        if SPHINX_ROLE.search(text):
            found.append(f"line {number} carries a Sphinx role: {text!r}")
        if text.endswith("::"):
            found.append(f"line {number} carries a literal `::`: {text!r}")
        if "--no-no-" in text:
            found.append(f"line {number} names a doubled negative flag: {text!r}")
        if "§" in text:
            found.append(f"line {number} cites a section of an internal spec: {text!r}")
    return found


def description_tokens(node: cyclopts.App) -> list[Token]:
    """The Markdown tokens of the description cyclopts renders for `node` (none when it has none)."""
    primary = getattr(format_doc(node, "markdown"), "primary_renderable", None)
    return list(primary.parsed) if isinstance(primary, Markdown) else []


def structure_problems(tokens: list[Token]) -> list[str]:
    """A heading with nothing under it, a description that stops mid-sentence, and dropped HTML."""
    found: list[str] = []
    top = [token for token in tokens if token.level == 0]
    for index, token in enumerate(top):
        if token.type != "heading_open":
            continue
        after = top[index + 2 : index + 3]
        if not after or after[0].type == "heading_open":
            title = tokens[tokens.index(token) + 1].content
            found.append(f"the heading {title!r} has nothing under it")
    if top and top[-1].type == "paragraph_close":
        last = tokens[-2].content.rstrip().rstrip("`*_\"'")
        if not last.endswith(SENTENCE_END):
            found.append(
                f"the description stops mid-sentence: {last.splitlines()[-1]!r} "
                "(text after a line that starts like a field is dropped)"
            )
    found.extend(dropped_html(tokens))
    return found


def dropped_html(tokens: list[Token]) -> list[str]:
    """Text Markdown reads as raw HTML, such as `<N>` outside a code span, which is not printed."""
    return [
        f"{piece.content.strip()!r} is dropped as HTML: put it in backticks "
        f"(in {token.content.strip().splitlines()[0]!r})"
        for token in tokens
        for piece in (token, *(token.children or []))
        if piece.type in {"html_inline", "html_block"}
    ]


def docstring_problems(node: cyclopts.App) -> list[str]:
    """Parts of a command's docstring that no help page prints, and flags with no help.

    The docstring is parsed as cyclopts parses it. Only parameter entries may
    come out of it as sections, and each must name a parameter of the
    function: a section of any other kind, or an entry under a name the
    function lacks, is text the author wrote for the page and the page lost.
    """
    command = node.default_command
    if command is None:
        return []
    found: list[str] = []
    parsed = docstring_parser.parse(inspect.cleandoc(command.__doc__ or ""))
    names = set(inspect.signature(command).parameters)
    for meta in parsed.meta:
        if not isinstance(meta, docstring_parser.DocstringParam):
            found.append(
                f"the docstring's {' '.join(meta.args)!r} section is not printed: write its "
                "heading as `## Title`, and start no line with `:name:`"
            )
        elif meta.arg_name not in names:
            found.append(
                f"{meta.arg_name[:60]!r} is read as a parameter the command lacks, so it is "
                "not printed: nothing may follow the Parameters section"
            )
    for argument in node.assemble_argument_collection(parse_docstring=True):
        if not argument.show:
            continue
        flag = " ".join(argument.names)
        text = (argument.parameter.help or "").strip()
        if not text:
            found.append(f"the row for {flag} has no help text")
            continue
        found.extend(f"{flag}: {problem}" for problem in dropped_html(Markdown(text).parsed))
    return found


def group_problems(node: cyclopts.App) -> list[str]:
    """A command listed in a group's table with no summary beside its name."""
    return [
        f"the row for the {name} command has no summary"
        for name in subcommands(node)
        if not description_tokens(node[name])
    ]


def problems(root: cyclopts.App) -> list[str]:
    """Every help problem under `root`, each line naming the command it is in."""
    found: list[str] = []
    for path, node in pages(root):
        command = " ".join((*root.name, *path))
        tokens = description_tokens(node)
        if not tokens:
            found.append(f"`{command} --help`: no description")
        page = [
            *text_problems(render(root, path)),
            *structure_problems(tokens),
            *docstring_problems(node),
            *group_problems(node),
        ]
        found.extend(f"`{command} --help`: {problem}" for problem in page)
    return found


def test_every_help_page_renders_whole() -> None:
    found = problems(app)
    assert found == [], "\n" + "\n".join(found)


def test_the_walk_reaches_every_command_and_group() -> None:
    reached = [" ".join(path) for path, _ in pages(app)]
    assert len(reached) == PAGES, reached
    for expected in (
        "",
        "query",
        "read",
        "export",
        "lake",
        "lake rebuild",
        "cron install",
        "corpus slim",
    ):
        assert expected in reached


def test_a_rendered_page_is_what_the_command_line_prints(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`render` is the page `--help` prints, so the checks read what a user reads."""
    with pytest.raises(SystemExit) as stop:
        app(
            ["lake", "status", "--help"],
            console=Console(width=WIDTH, force_terminal=False, color_system=None),
        )
    assert stop.value.code == 0
    assert capsys.readouterr().out == render(app, ("lake", "status"))


@pytest.mark.parametrize("manifest", ["pyproject.toml", "packages/atif-cli/pyproject.toml"])
def test_the_tagline_is_the_package_summary(manifest: str) -> None:
    summary = tomllib.loads((ROOT / manifest).read_text())["project"]["description"]
    assert app.help == summary
    # rich pads a Markdown line to the width, so both sides are compared without the padding.
    shown = [line.rstrip() for line in render(app, ()).splitlines()[2:5]]
    assert shown == [*_wrapped(summary), ""][:3]


def _wrapped(text: str) -> list[str]:
    """`text` as rich wraps it at `WIDTH`, trailing spaces dropped."""
    console = Console(file=io.StringIO(), width=WIDTH, force_terminal=False, color_system=None)
    console.print(text)
    assert isinstance(console.file, io.StringIO)
    return [line.rstrip() for line in console.file.getvalue().splitlines()]


# ---------------------------------------------------------------------------
# Each check, on a planted defect
# ---------------------------------------------------------------------------


def planted(command: Callable[..., None]) -> list[str]:
    """The problems of a one-command app built around `command`."""
    demo = cyclopts.App(name="demo", help="A demo.")
    demo.command(command, name="run")
    return [problem for problem in problems(demo) if problem.startswith("`demo run --help`")]


def test_a_clean_command_has_no_problem() -> None:
    def run(target: str, /, *, limit: int = 5, lake: bool = True) -> None:
        """Do the thing to one target.

        It costs nothing: no model is called.

        ## Exit codes

        - 0: done
        - 64 `invalid_input`: a `--limit` below 1

        ## Examples

        ```
        demo run thing --limit 3
        demo run 'atif://corpus/session#1-2'
        ```

        Parameters
        ----------
        target
            What to do it to: a name, or a reference `atif://<corpus>/<session>`.
        limit
            The most to do.
        lake
            Read the lake. `--no-lake` reads the files.
        """
        del target, limit, lake

    assert planted(run) == []


def test_a_line_that_starts_with_a_role_cuts_the_description() -> None:
    def run() -> None:
        """Print the catalog.

        Answers from the static dicts (:data:`VIEW_SCHEMA` and
        :data:`MACRO_SIGNATURES`) with no connection. Each object carries
        what it requires.
        """

    found = planted(run)
    assert any(
        "stops mid-sentence" in problem and "VIEW_SCHEMA` and" in problem for problem in found
    )
    assert any("section is not printed" in problem for problem in found)
    assert any("Sphinx role" in problem and "line 5" in problem for problem in found)


def test_a_role_inside_a_line_is_reported() -> None:
    def run() -> None:
        """Print the catalog.

        The connection is sized first (see :func:`_query_resources`).
        """

    assert any(":func:_query_resources" in problem for problem in planted(run))


def test_a_dashed_examples_heading_is_dropped() -> None:
    def run() -> None:
        """Print the catalog.

        Examples
        --------
        ::

            demo run
        """

    found = planted(run)
    assert any("'examples' section is not printed" in problem for problem in found)


def test_a_literal_double_colon_is_reported() -> None:
    def run() -> None:
        """Print the catalog.

        ## Flags

        ::

            --all    Everything.
        """

    assert any("literal `::`" in problem for problem in planted(run))


def test_a_heading_with_nothing_under_it_is_reported() -> None:
    def run() -> None:
        """Print the catalog.

        It reads nothing.

        ## Examples
        """

    def run_twice() -> None:
        """Print the catalog.

        ## Output

        ## Examples

        Text under the second heading.
        """

    assert any("'Examples' has nothing under it" in problem for problem in planted(run))
    assert any("'Output' has nothing under it" in problem for problem in planted(run_twice))


def test_text_after_the_parameters_section_is_reported() -> None:
    def run(*, limit: int = 5) -> None:
        """Print the catalog.

        Parameters
        ----------
        limit
            The most to print.

        Exit codes: 0 ok, 64 a limit below 1.
        """
        del limit

    assert any("read as a parameter the command lacks" in problem for problem in planted(run))


def test_a_flag_without_help_is_reported() -> None:
    def run(
        *,
        limit: int = 5,
        first: Annotated[int | None, cyclopts.Parameter(name="--from")] = None,
        skip_a: bool = False,
        skip_b: bool = False,
    ) -> None:
        """Print the catalog.

        Parameters
        ----------
        limit
            The most to print.
        skip_a, skip_b
            Leave one part out.
        """
        del limit, first, skip_a, skip_b

    found = planted(run)
    assert any("the row for --from has no help text" in problem for problem in found)
    assert any("the row for --skip-a --no-skip-a has no help text" in problem for problem in found)
    assert not any("--limit" in problem for problem in found)


def test_a_doubled_negative_is_reported() -> None:
    def run(
        *, no_dry_run: Annotated[bool, cyclopts.Parameter(name="--no-dry-run")] = False
    ) -> None:
        """Print the catalog.

        Parameters
        ----------
        no_dry_run
            Do it for real.
        """
        del no_dry_run

    assert any("doubled negative" in problem for problem in planted(run))


def test_a_spec_section_reference_is_reported() -> None:
    def run() -> None:
        """Print the catalog.

        One-shot convert-and-audit (CONTRACT §CLI).
        """

    assert any("internal spec" in problem for problem in planted(run))


def test_a_placeholder_outside_backticks_is_reported() -> None:
    def run(*, first: int | None = None) -> None:
        """Print the catalog.

        Reads the steps from <N> on.

        Parameters
        ----------
        first
            The first step, <N>.
        """
        del first

    found = planted(run)
    assert any("'<N>' is dropped as HTML" in problem and "--first" in problem for problem in found)
    assert any(
        "'<N>' is dropped as HTML" in problem and "Reads the" in problem for problem in found
    )


def test_a_command_without_a_docstring_is_reported() -> None:
    def run() -> None:
        pass

    demo = cyclopts.App(name="demo", help="A demo.")
    demo.command(run)
    found = problems(demo)
    assert "`demo run --help`: no description" in found
    assert "`demo --help`: the row for the run command has no summary" in found

# SPDX-License-Identifier: Apache-2.0

"""`docs/reference/cli.md` has an entry for every flag each command has, and names no flag a command lacks.

The page is the reference a reader copies a flag from, so it cannot drift from the cyclopts
app. The test walks the registered command tree as `test_task_page.py` does, reads each
command's flags from cyclopts, and reads the page as sections: a heading that is a command's
name, down to the next heading at its level or above, so a deeper heading (`#### Output caps`
under `### query`) stays inside its command. Two checks, each failing by name with the line:

ENTRIES. Every flag of a command has a list entry in that command's section that opens with
it in code: ``- `--from` / `--to`: ...`` or ``- `--agent`, `--corpus-root`: ...``. A mention
in a sentence is not an entry, so deleting a flag's bullet fails even when prose names the
flag. A `--no-` form whose parameter defaults to off needs none: cyclopts generates one for
every boolean, and that one restates the default.

MENTIONS. A flag written in code, in a sentence or in a fenced block, must be a flag of the
command it belongs to:

- A piece of code that runs `atif-sql` belongs to the command it runs, wherever it sits and
  whatever comes first: `atif-sql search --since 7d`, `uv run atif-sql embed --limit 5`, a
  crontab line that ends in `"$HOME/.local/bin/atif-sql" materialize`. So does one that opens
  with a command's name: `query --max-rows`, `lake rebuild`.
- One that opens with a flag (`--from N`) or with one of its section's positional names
  (`SESSION --from N`) belongs to the section it is in: that command, any command of a group's
  section, or, outside every command section, any command at all.
- Anything else is another program's and is not read: `uv tool install --force`, SQL.
- Code is read as a shell reads it. A quoted word is an argument and never a flag
  (`atif-sql find 'git push --force'`), and each side of `|`, `&&` or `;` is read on its own,
  up to a redirect (`atif-sql sessions --format json | jq -r .next_cursor`).
- "no" directly before a flag turns the check around: "takes no `--agent`" inside a command's
  section fails when the command does take it.

A flag of something else that has to be written in a command's section goes with its program:
`atif-sql-refresh.sh --llm`.

Anti-vacuity: the walk must find the commands and their flags, every command must have a
section, and each rule is proved on planted drift, measured against the page as committed so
that one real drift does not fail the planted tests too.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import NamedTuple

import cyclopts

from atif_cli.app import app

#: Repository root: `packages/atif-cli/tests/` -> three parents up.
ROOT = Path(__file__).resolve().parents[3]
CLI_REFERENCE = ROOT / "docs" / "reference" / "cli.md"
PAGE = "docs/reference/cli.md"
PROGRAM = "atif-sql"

#: Flags cyclopts adds at the root, which every command accepts.
ROOT_FLAGS = frozenset({"--help", "-h", "--version"})

_HEADING = re.compile(r"(#{1,6}) (.+)")
_FENCE = re.compile(r"(`{3,}|~{3,})")
_SPAN = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)")
_WORD = re.compile(r"\"[^\"]*\"|'[^']*'|\S+")
_FLAG = re.compile(r"--?[a-z][a-z0-9-]*")
_ENV_ASSIGNMENT = re.compile(r"[A-Z_][A-Z0-9_]*=\S*")
#: What may sit between two names at the head of a list entry: `/`, a comma, or "and".
_ENTRY_SEPARATOR = re.compile(r"\s*(?:/|,|and)\s*")
_DENIAL = re.compile(r"\bno $")
_EDGE_PUNCTUATION = "()[],.;:"
_COMMAND_SEPARATORS = frozenset({"|", "||", "&&", ";"})

CommandPath = tuple[str, ...]


class Code(NamedTuple):
    """One piece of code on the page: an inline span or one line of a fenced block."""

    section: CommandPath | None
    """The command or group whose section holds it, or None outside every such section."""
    line: int
    text: str
    denied: bool
    """True when the word "no" comes directly before it: the sentence says the flag is absent."""


class Entry(NamedTuple):
    """The names a list entry opens with, and the section it is in."""

    section: CommandPath
    line: int
    names: frozenset[str]


def subcommands(node: cyclopts.App) -> list[str]:
    """The names registered under `node`, without cyclopts' own `--help` and `--version`."""
    return [name for name in node if not name.startswith("-")]


def command_tree(node: cyclopts.App, prefix: CommandPath = ()) -> dict[CommandPath, cyclopts.App]:
    """Every node under `node` by its path: the groups and the runnable commands."""
    found: dict[CommandPath, cyclopts.App] = {}
    for name in subcommands(node):
        path = (*prefix, name)
        found[path] = node[name]
        found.update(command_tree(node[name], path))
    return found


TREE = command_tree(app)
COMMANDS = {path: node for path, node in TREE.items() if not subcommands(node)}
GROUPS = {path: node for path, node in TREE.items() if subcommands(node)}


def flags_of(node: cyclopts.App) -> tuple[set[str], set[str]]:
    """`(every name the command accepts, the names its section must have an entry for)`."""
    accepted: set[str] = set()
    required: set[str] = set()
    for argument in node.assemble_argument_collection():
        names = set(argument.names)
        accepted |= names
        restated = set(argument.negatives) if argument.field_info.default is False else set()
        required |= names - restated
    return accepted, required


ACCEPTED = {path: flags_of(node)[0] for path, node in COMMANDS.items()}
REQUIRED = {path: flags_of(node)[1] for path, node in COMMANDS.items()}


def shell_words(text: str) -> list[tuple[str, bool]]:
    """`text` as `(word, quoted)` pairs, split the way a shell splits it; quotes are removed."""
    words: list[tuple[str, bool]] = []
    for match in _WORD.finditer(text):
        word = match.group(0)
        quoted = word[0] in "\"'" and len(word) > 1 and word[-1] == word[0]
        words.append((word[1:-1] if quoted else word, quoted))
    return words


def commands_in(text: str) -> list[list[tuple[str, bool]]]:
    """The simple commands of a piece of code: split at `|`, `&&`, `;`, each cut at a redirect.

    A leading `NAME=value` environment prefix is dropped from each.
    """
    found: list[list[tuple[str, bool]]] = [[]]
    for word, quoted in shell_words(text):
        if not quoted and word in _COMMAND_SEPARATORS:
            found.append([])
        else:
            found[-1].append((word, quoted))
    trimmed = []
    for words in found:
        kept: list[tuple[str, bool]] = []
        for word, quoted in words:
            if not quoted and (word[:1] in "<>" or word[:2] == "2>"):
                break
            kept.append((word, quoted))
        while kept and not kept[0][1] and _ENV_ASSIGNMENT.fullmatch(kept[0][0]):
            kept = kept[1:]
        trimmed.append(kept)
    return [words for words in trimmed if words]


def flags_in(words: list[tuple[str, bool]]) -> list[str]:
    """The flag-shaped words that are not quoted, with `=value` and edge punctuation removed."""
    found = []
    for word, quoted in words:
        bare = word.strip(_EDGE_PUNCTUATION).split("=", 1)[0]
        if not quoted and _FLAG.fullmatch(bare):
            found.append(bare)
    return found


def owner(
    words: list[tuple[str, bool]], section: CommandPath | None
) -> tuple[CommandPath, list[tuple[str, bool]]] | None:
    """`(the command a simple command belongs to, its arguments)`, or None when it is not read.

    The empty path stands for any command: a flag-first span outside every command section.
    """
    names = [word for word, _ in words]
    program = next((i for i, name in enumerate(names) if name.rsplit("/", 1)[-1] == PROGRAM), None)
    start = 0 if program is None else program + 1
    path: list[str] = []
    for name in names[start:]:
        if (*path, name) not in TREE:
            break
        path.append(name)
    if program is not None or path:
        return tuple(path), words[start + len(path) :]
    opens_with_flag = names[0].startswith("-")
    positional = section in COMMANDS and names[0].strip(_EDGE_PUNCTUATION) in ACCEPTED[section]
    if opens_with_flag or positional:
        return section or (), words
    return None


def accepted_under(path: CommandPath) -> set[str]:
    """What code that belongs to `path` may name: a command's flags, or its subcommands'.

    The empty path is the root, which stands for any command.
    """
    if path in COMMANDS:
        return ACCEPTED[path]
    return {flag for sub, flags in ACCEPTED.items() if sub[: len(path)] == path for flag in flags}


def entry_names(line: str) -> frozenset[str]:
    """The names a top-level list entry opens with: its leading code spans, up to the prose."""
    if not line.startswith("- "):
        return frozenset()
    names: set[str] = set()
    position = 2
    while True:
        span = _SPAN.match(line, position)
        if span is None:
            break
        for word, _ in shell_words(span.group(2)):
            names.add(word.strip(_EDGE_PUNCTUATION).split("=", 1)[0])
        position = span.end()
        separator = _ENTRY_SEPARATOR.match(line, position)
        if separator is None or separator.end() == position:
            break
        position = separator.end()
    return frozenset(names)


def read_page(text: str) -> tuple[set[CommandPath], list[Code], list[Entry]]:
    """`(the command paths that have a heading, every piece of code, every list entry's names)`.

    A piece of code or an entry belongs to the nearest enclosing heading that names a command
    or a group.
    """
    headed: set[CommandPath] = set()
    code: list[Code] = []
    entries: list[Entry] = []
    #: The open headings, outermost first: `(level, the command path it names or None)`.
    stack: list[tuple[int, CommandPath | None]] = []
    fence: str | None = None
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.lstrip()
        opener = _FENCE.match(stripped)
        enclosing = next((path for _, path in reversed(stack) if path is not None), None)
        if fence is not None:
            if opener is not None and stripped.startswith(fence):
                fence = None
            else:
                code.append(Code(enclosing, number, line.strip(), denied=False))
            continue
        if opener is not None:
            fence = str(opener.group(1))
            continue
        heading = _HEADING.fullmatch(line)
        if heading is not None:
            level = len(heading.group(1))
            while stack and stack[-1][0] >= level:
                stack.pop()
            path = tuple(heading.group(2).replace("`", "").split())
            stack.append((level, path if path in TREE else None))
            if path in TREE:
                headed.add(path)
            continue
        if enclosing in COMMANDS and entry_names(line):
            entries.append(Entry(enclosing, number, entry_names(line)))
        code += [
            Code(enclosing, number, span.group(2), bool(_DENIAL.search(line[: span.start()])))
            for span in _SPAN.finditer(line)
        ]
    return headed, code, entries


def _named(path: CommandPath) -> str:
    return f"`{PROGRAM} {' '.join(path)}`" if path else "any command"


def mention_problems(code: list[Code]) -> list[str]:
    """Flags written in code that the command they belong to lacks, one line each."""
    problems: list[str] = []
    for piece in code:
        for words in commands_in(piece.text):
            owned = owner(words, piece.section)
            if owned is None:
                continue
            target, arguments = owned
            flags = [flag for flag in flags_in(arguments) if flag not in ROOT_FLAGS]
            if piece.denied:
                # "takes no `--agent`": checked only where the sentence has one command to mean.
                problems += [
                    f"{PAGE}:{piece.line}: says {_named(target)} has no `{flag}`, and it has"
                    for flag in flags
                    if target in COMMANDS and flag in ACCEPTED[target]
                ]
                continue
            problems += [
                f"{PAGE}:{piece.line}: `{piece.text}` names `{flag}`, which {_named(target)} lacks"
                for flag in flags
                if flag not in accepted_under(target)
            ]
    return problems


def entry_problems(headed: set[CommandPath], entries: list[Entry]) -> list[str]:
    """Commands with no section, and flags with no list entry in their command's section."""
    listed: dict[CommandPath, set[str]] = {path: set() for path in COMMANDS}
    for entry in entries:
        listed[entry.section] |= entry.names
    problems: list[str] = []
    for path in sorted(COMMANDS):
        if path not in headed:
            problems.append(f"{PAGE}: no section for {_named(path)}")
            continue
        problems += [
            f"{PAGE}: the {_named(path)} section has no list entry that opens with `{flag}`"
            for flag in sorted(REQUIRED[path] - listed[path])
        ]
    return problems


def drift(text: str) -> list[str]:
    """What differs between the page and the app's flags, one line each."""
    headed, code, entries = read_page(text)
    return mention_problems(code) + entry_problems(headed, entries)


def planted(change: str, replacement: str, count: int = 1) -> list[str]:
    """The problems an edit of the committed page adds, so real drift does not fail these too."""
    text = CLI_REFERENCE.read_text(encoding="utf-8")
    assert change in text, f"the planted edit no longer applies: {change!r}"
    before = drift(text)
    return [line for line in drift(text.replace(change, replacement, count)) if line not in before]


def in_section(command: str, body: str) -> list[str]:
    """The mention problems of `body` written under a heading for `command`."""
    _, code, _ = read_page(f"### `{command}`\n\n{body}\n")
    return mention_problems(code)


def test_the_walk_finds_the_commands_and_their_flags() -> None:
    assert len(COMMANDS) >= 20
    assert set(GROUPS) == {("lake",), ("corpus",), ("cron",)}
    assert {"--from", "--to", "SESSION", "--lake", "--no-lake"} <= ACCEPTED["read",]
    assert "--no-lake" in REQUIRED["read",]
    assert "--no-full" in ACCEPTED["read",]
    assert "--no-full" not in REQUIRED["read",]
    assert "--empty-corpus-root" in REQUIRED["lake", "rebuild"]
    assert {"-k", "--k"} <= REQUIRED["find",]
    assert sum(len(names) for names in REQUIRED.values()) >= 150


def test_the_page_has_an_entry_for_every_flag_and_names_no_flag_a_command_lacks() -> None:
    problems = drift(CLI_REFERENCE.read_text(encoding="utf-8"))
    assert not problems, f"{PAGE} and the CLI's flags differ:\n" + "\n".join(problems)


class TestEntries:
    def test_a_deleted_entry_is_named_even_when_prose_still_mentions_the_flag(self) -> None:
        text = CLI_REFERENCE.read_text(encoding="utf-8")
        assert text.count("`--max-cost-usd`") > 2, "prose must still mention it for this to bite"
        assert planted("- `--max-cost-usd`: ", "- The dollar ceiling: ") == [
            (
                f"{PAGE}: the `atif-sql analyze` section has no list entry that opens with "
                "`--max-cost-usd`"
            )
        ]

    def test_an_entry_may_open_with_several_names(self) -> None:
        assert entry_names("- `--lake` / `--no-lake`: read the lake.") == {"--lake", "--no-lake"}
        assert entry_names("- `--agent`, `--corpus-root`, `--lake` / `--no-lake`: which.") == {
            "--agent",
            "--corpus-root",
            "--lake",
            "--no-lake",
        }
        assert entry_names("- `SESSION-JSONL` / `--session-jsonl`: the path.") == {
            "SESSION-JSONL",
            "--session-jsonl",
        }

    def test_a_flag_later_in_an_entry_is_not_its_name(self) -> None:
        assert entry_names("- `--prune-orphans`: with `--no-dry-run` it deletes.") == {
            "--prune-orphans"
        }
        assert entry_names("Pass `--limit` to bound it.") == frozenset()

    def test_a_missing_section_is_named(self) -> None:
        added = planted("### `lake compact`", "### compaction")
        assert f"{PAGE}: no section for `atif-sql lake compact`" in added

    def test_an_entry_under_a_deeper_heading_stays_in_its_command(self) -> None:
        page = "### `schema`\n\n#### Output\n\n- `--format`: the format.\n"
        assert [line for line in drift(page) if "`atif-sql schema`" in line] == []


class TestMentions:
    def test_a_flag_the_command_lacks_is_named(self) -> None:
        (problem,) = planted("- `--cursor`:", "- `--cursor` and `--bogus`:")
        assert problem.startswith(f"{PAGE}:")
        assert "names `--bogus`, which `atif-sql sessions` lacks" in problem

    def test_another_commands_flag_must_be_written_with_its_command(self) -> None:
        problems = in_section("sessions", "See `--narrate` and `analyze --narrate`.")
        assert len(problems) == 1
        assert "`--narrate`, which `atif-sql sessions` lacks" in problems[0]

    def test_the_program_is_found_behind_a_runner_a_path_or_a_schedule(self) -> None:
        for example in (
            "`uv run atif-sql search --agent codex 'x'`",
            "`~/.local/bin/atif-sql search --agent codex`",
            '`20 10 * * * flock -n "$HOME/x.lock" "$HOME/.local/bin/atif-sql" search --agent codex`',
        ):
            problems = in_section("query", example)
            assert len(problems) == 1, example
            assert "names `--agent`, which `atif-sql search` lacks" in problems[0]

    def test_a_deeper_heading_is_checked_against_its_command(self) -> None:
        page = "### `analyze`\n\n#### The narrate stage\n\nPass `--cursor` here.\n"
        _, code, _ = read_page(page)
        assert mention_problems(code) == [
            f"{PAGE}:5: `--cursor` names `--cursor`, which `atif-sql analyze` lacks"
        ]

    def test_a_pipeline_and_a_redirect_are_read_as_a_shell_reads_them(self) -> None:
        body = (
            "`atif-sql sessions --format json | jq -r .next_cursor` and "
            "`atif-sql sessions --limit 5 >> out.log 2>&1 && grep -c x out.log`"
        )
        assert in_section("sessions", body) == []

    def test_a_quoted_argument_is_never_a_flag(self) -> None:
        assert in_section("find", "`atif-sql find 'git push --force'`") == []
        assert in_section("find", '`atif-sql find "--no-verify" --since 7d`') == []

    def test_another_programs_flags_are_not_read(self) -> None:
        body = "`uv tool install --force atif-sql`, `crontab -l`, `atif-sql-refresh.sh --llm`."
        assert in_section("sessions", body) == []

    def test_saying_a_command_has_no_flag_is_checked_the_other_way(self) -> None:
        assert in_section("search", "It takes no `--agent`.") == []
        assert in_section("search", "It takes no `--format`.") == [
            f"{PAGE}:3: says `atif-sql search` has no `--format`, and it has"
        ]
        assert in_section("search", "It takes `--agent`.") != []

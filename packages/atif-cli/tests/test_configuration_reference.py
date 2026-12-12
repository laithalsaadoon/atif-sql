# SPDX-License-Identifier: Apache-2.0

"""`docs/reference/configuration.md` has a row for every variable the code reads and every exit code.

Four checks, each failing by name:

- ROWS. Every `ATIF_SQL_` variable the code reads has a table row whose first cell is the
  variable. "Reads" covers three sources: a field of one of the five pydantic-settings classes
  (`ATIF_SQL_` plus the field name in capitals), a name in a string of the packages' source
  (`os.environ.get("ATIF_SQL_...")` and the constants that hold such a name), and a name on a
  line of the refresh script. A name the page leaves out on purpose sits in
  :data:`NOT_DOCUMENTED` with the reason, and an entry there that nothing reads any more fails.
- NO STALE ROWS. Every variable a row documents is still read by one of those sources.
- DEFAULTS. Where a settings field has a literal default (a string, a number or a boolean), its
  row states that default in code in the Default cell.
- EXIT CODES. Every kind in `EXIT_CODES` has a row in the exit code table, with its number.

What does not count. On the page, a mention in prose is not a row: the tables are what a
reader scans. In the source, a comment or a docstring is not a read: a name is taken from the
string constants of the parsed module, and from the refresh script's lines that are not
comments. So a variable that is only talked about cannot satisfy either side.

Anti-vacuity: the walk must find the five classes, the names the CLI reads itself and the
script's, and each check is proved on planted drift.
"""

from __future__ import annotations

import ast
import re
from enum import Enum
from pathlib import Path

from pydantic_settings import BaseSettings

from atif_analytics.infrastructure.settings import AnalyticsSettings
from atif_cli.errors import EXIT_CODES
from atif_corpus.infrastructure.settings import CorpusSettings
from atif_duck.infrastructure.lake_settings import LakeSettings
from atif_embed.infrastructure.settings import EmbedSettings
from atif_models.infrastructure.settings import LlmSettings

#: Repository root: `packages/atif-cli/tests/` -> three parents up.
ROOT = Path(__file__).resolve().parents[3]
PAGE = ROOT / "docs" / "reference" / "configuration.md"
PAGE_NAME = "docs/reference/configuration.md"
REFRESH_SCRIPT = ROOT / "scripts" / "atif-sql-refresh.sh"
PREFIX = "ATIF_SQL_"

SETTINGS_CLASSES: tuple[type[BaseSettings], ...] = (
    CorpusSettings,
    LakeSettings,
    EmbedSettings,
    LlmSettings,
    AnalyticsSettings,
)

#: Names the code reads that the page's tables leave out, each with the reason. The page
#: names both in its "Variables this page leaves out" paragraph.
NOT_DOCUMENTED: dict[str, str] = {
    "ATIF_SQL_CLI": "the refresh script's hook for its self-test, which swaps the command",
    "ATIF_SQL_REFRESH_IN_SCOPE": "set by the refresh script for itself when it restarts capped",
}

#: Settings fields whose literal default the row does not quote, each with the reason.
DEFAULT_NOT_COMPARED: dict[str, str] = {
    "ATIF_SQL_GEMMA_REVISION": "a 40-character commit hash; the row says the revision is pinned",
    "ATIF_SQL_LAKE_STAGE_WORKERS": "computed from the CPU count when the module is imported",
}

_VARIABLE = re.compile(rf"{PREFIX}[A-Z0-9_]+")
#: A table row: the first cell is one code span, the second cell follows.
_ROW = re.compile(r"\| `([^`]+)` \| ([^|]*) \|")
_EXIT_ROW = re.compile(r"\| `(\d+)` \| `([a-z_]+)` \|")


def settings_variables() -> dict[str, str]:
    """Each settings field's environment variable, mapped to the class that declares it."""
    found: dict[str, str] = {}
    for settings in SETTINGS_CLASSES:
        assert settings.model_config.get("env_prefix") == PREFIX, settings.__name__
        for field in settings.model_fields:
            found.setdefault(f"{PREFIX}{field.upper()}", settings.__name__)
    return found


def settings_defaults() -> dict[str, str]:
    """The literal default of each settings field, as the page writes it in code.

    A field with a factory, or with no default value to quote (`None`), is left out. One
    variable that two classes declare keeps the first class's default; both agree today.
    """
    found: dict[str, str] = {}
    for settings in SETTINGS_CLASSES:
        for name, field in settings.model_fields.items():
            default = field.default
            if field.default_factory is not None or default is None:
                continue
            if isinstance(default, Enum):
                default = default.value
            if isinstance(default, bool):
                text = str(default).lower()
            elif isinstance(default, (int, float, str)):
                text = str(default)
            else:
                continue
            found.setdefault(f"{PREFIX}{name.upper()}", text)
    return found


def _strings(source: str) -> list[str]:
    """The string constants of a Python module, without its docstrings and comments."""
    tree = ast.parse(source)
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                docstrings.add(id(first.value))
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        if id(node) not in docstrings
    ]


def package_variables(sources: dict[str, str] | None = None) -> set[str]:
    """Every `ATIF_SQL_` name in a string of the packages' source (or of `sources`)."""
    if sources is None:
        sources = {
            str(path): path.read_text(encoding="utf-8")
            for path in ROOT.glob("packages/*/src/**/*.py")
        }
    names: set[str] = set()
    for source in sources.values():
        for text in _strings(source):
            names |= set(_VARIABLE.findall(text))
    return names


def script_variables(script: str | None = None) -> set[str]:
    """Every `ATIF_SQL_` name on a line of the refresh script that is not a comment."""
    if script is None:
        script = REFRESH_SCRIPT.read_text(encoding="utf-8")
    lines = [line for line in script.splitlines() if not line.lstrip().startswith("#")]
    return set(_VARIABLE.findall("\n".join(lines)))


def read_variables() -> set[str]:
    """Every `ATIF_SQL_` name the settings, the packages' code or the refresh script reads."""
    return set(settings_variables()) | package_variables() | script_variables()


def rows(text: str) -> dict[str, list[str]]:
    """The variable rows of the page: each first cell mapped to its Default cells, in order.

    A first cell is a variable when it is one `ATIF_SQL_` name, with or without a closing
    `<PLACEHOLDER>` (`ATIF_SQL_REFRESH_MEMORY_MAX_<LANE>` documents every name it opens).
    """
    found: dict[str, list[str]] = {}
    for line in text.splitlines():
        row = _ROW.match(line)
        if row is not None and re.fullmatch(rf"{PREFIX}[A-Z0-9_]+(?:<[A-Z]+>)?", row.group(1)):
            found.setdefault(row.group(1), []).append(row.group(2))
    return found


def _documents(row: str, variable: str) -> bool:
    """Whether the row named `row` covers `variable`, a full name or a prefix the code builds."""
    stem = row.split("<", 1)[0]
    if "<" in row:
        return variable.startswith(stem)
    return row == variable or (variable.endswith("_") and row.startswith(variable))


def undocumented(text: str, read: set[str] | None = None) -> list[str]:
    """Variables the code reads that have no row and no entry in `NOT_DOCUMENTED`."""
    documented = rows(text)
    owners = settings_variables()
    problems: list[str] = []
    for variable in sorted(read_variables() if read is None else read):
        if variable in NOT_DOCUMENTED or any(_documents(row, variable) for row in documented):
            continue
        where = f" ({owners[variable]})" if variable in owners else ""
        problems.append(f"{variable}{where} is read by the code and has no row in {PAGE_NAME}")
    return problems


def unread(text: str, read: set[str] | None = None) -> list[str]:
    """Documented variables, and `NOT_DOCUMENTED` entries, that nothing reads."""
    known = read_variables() if read is None else read
    problems = [
        f"{row} has a row in {PAGE_NAME} and nothing reads it"
        for row in sorted(rows(text))
        if not any(_documents(row, variable) for variable in known)
    ]
    problems += [
        f"{variable} is in NOT_DOCUMENTED and nothing reads it"
        for variable in sorted(set(NOT_DOCUMENTED) - known)
    ]
    return problems


def default_drift(text: str) -> list[str]:
    """Rows whose Default cell does not state the settings field's literal default."""
    documented = rows(text)
    problems: list[str] = []
    for variable, default in sorted(settings_defaults().items()):
        if variable in DEFAULT_NOT_COMPARED:
            continue
        accepted = {f"`{default}`", f"`{default.removesuffix('.0')}`"}
        problems += [
            f"{variable} defaults to {default} and its row in {PAGE_NAME} says: {cell.strip()}"
            for cell in documented.get(variable, [])
            if not any(spelling in cell for spelling in accepted)
        ]
    return problems


def exit_code_drift(text: str) -> list[str]:
    """Kinds of `EXIT_CODES` with no row, or a row with another number, one line each."""
    table = {kind: int(code) for code, kind in _EXIT_ROW.findall(text)}
    problems = [
        f"exit kind `{kind}` ({code}) has no row in the exit code table of {PAGE_NAME}"
        for kind, code in EXIT_CODES.items()
        if kind not in table
    ]
    problems += [
        f"exit kind `{kind}` is {EXIT_CODES[kind]} in EXIT_CODES and {code} in {PAGE_NAME}"
        for kind, code in table.items()
        if kind in EXIT_CODES and EXIT_CODES[kind] != code
    ]
    problems += [
        f"{PAGE_NAME} has an exit code row for `{kind}`, which EXIT_CODES lacks"
        for kind in table
        if kind not in EXIT_CODES
    ]
    return problems


def test_the_walk_finds_the_settings_the_cli_reads_and_the_scripts() -> None:
    variables = settings_variables()
    assert len(SETTINGS_CLASSES) == 5
    assert len(variables) >= 60
    assert variables["ATIF_SQL_AGENT"] == "CorpusSettings"
    assert variables["ATIF_SQL_CORPUS_BASE"] == "LakeSettings"
    assert variables["ATIF_SQL_REGION"] == "EmbedSettings"
    assert variables["ATIF_SQL_LLM_REGION"] == "LlmSettings"
    assert variables["ATIF_SQL_REVIEW_GOAL_FILE"] == "AnalyticsSettings"
    assert {"ATIF_SQL_LOG_LEVEL", "ATIF_SQL_ALLOW_ROOT", "ATIF_SQL_QUERY_THREADS"} <= (
        package_variables() - set(variables)
    )
    assert {"ATIF_SQL_EXTRA_CONFIG_DIRS", "ATIF_SQL_CLI", "ATIF_SQL_REFRESH_MEMORY_MAX_"} <= (
        script_variables()
    )
    assert len(settings_defaults()) >= 45


def test_every_variable_the_code_reads_has_a_row() -> None:
    problems = undocumented(PAGE.read_text(encoding="utf-8"))
    assert not problems, "\n".join(problems)


def test_every_documented_variable_is_still_read() -> None:
    text = PAGE.read_text(encoding="utf-8")
    assert len(rows(text)) >= len(settings_variables())
    problems = unread(text)
    assert not problems, "\n".join(problems)


def test_every_row_states_its_fields_literal_default() -> None:
    problems = default_drift(PAGE.read_text(encoding="utf-8"))
    assert not problems, "\n".join(problems)


def test_every_exit_kind_has_a_row_with_its_number() -> None:
    problems = exit_code_drift(PAGE.read_text(encoding="utf-8"))
    assert not problems, "\n".join(problems)


class TestTheComparisonIsNotVacuous:
    def test_a_field_without_a_row_is_named(self) -> None:
        text = PAGE.read_text(encoding="utf-8")
        kept = [line for line in text.splitlines() if "| `ATIF_SQL_LLM_REGION` |" not in line]
        assert undocumented("\n".join(kept)) == [
            f"ATIF_SQL_LLM_REGION (LlmSettings) is read by the code and has no row in {PAGE_NAME}"
        ]

    def test_a_variable_the_cli_reads_itself_needs_a_row(self) -> None:
        source = 'import os\n\nLIMIT = os.environ.get("ATIF_SQL_PLANTED_CLI_VARIABLE", "")\n'
        read = read_variables() | package_variables({"app.py": source})
        assert undocumented(PAGE.read_text(encoding="utf-8"), read) == [
            f"ATIF_SQL_PLANTED_CLI_VARIABLE is read by the code and has no row in {PAGE_NAME}"
        ]

    def test_a_variable_the_refresh_script_reads_needs_a_row(self) -> None:
        read = read_variables() | script_variables('X="${ATIF_SQL_PLANTED_LANE_SETTING:-1}"\n')
        assert undocumented(PAGE.read_text(encoding="utf-8"), read) == [
            f"ATIF_SQL_PLANTED_LANE_SETTING is read by the code and has no row in {PAGE_NAME}"
        ]

    def test_a_comment_or_a_docstring_is_not_a_read(self) -> None:
        source = '"""Reads ATIF_SQL_IN_A_DOCSTRING."""\n\n# ATIF_SQL_IN_A_COMMENT\nX = 1\n'
        assert package_variables({"module.py": source}) == set()
        assert script_variables("# ATIF_SQL_IN_A_COMMENT picks the lane\ntrue\n") == set()
        assert "ATIF_SQL_HNSW_METRIC" not in read_variables(), "only a comment names it"

    def test_a_mention_in_prose_is_not_a_row(self) -> None:
        assert rows("Set `ATIF_SQL_AGENT` and ATIF_SQL_REGION.\n") == {}

    def test_a_row_for_a_variable_nothing_reads_is_named(self) -> None:
        text = PAGE.read_text(encoding="utf-8") + "\n| `ATIF_SQL_HNSW_METRIC` | x | y |\n"
        assert unread(text) == [
            f"ATIF_SQL_HNSW_METRIC has a row in {PAGE_NAME} and nothing reads it"
        ]

    def test_a_row_with_another_default_is_named(self) -> None:
        text = PAGE.read_text(encoding="utf-8")
        planted = text.replace(
            "| `ATIF_SQL_QUIESCE_SECONDS` | `300` |", "| `ATIF_SQL_QUIESCE_SECONDS` | `600` |"
        )
        assert planted != text
        assert default_drift(planted) == [
            f"ATIF_SQL_QUIESCE_SECONDS defaults to 300 and its row in {PAGE_NAME} says: `600`"
        ]

    def test_a_missing_exit_kind_is_named(self) -> None:
        text = PAGE.read_text(encoding="utf-8")
        kept = [line for line in text.splitlines() if "| `lake_mismatch` |" not in line]
        assert exit_code_drift("\n".join(kept)) == [
            f"exit kind `lake_mismatch` (65) has no row in the exit code table of {PAGE_NAME}"
        ]

    def test_a_renumbered_exit_kind_is_named(self) -> None:
        text = PAGE.read_text(encoding="utf-8")
        planted = text.replace("| `77` | `root_refused` |", "| `78` | `root_refused` |")
        assert exit_code_drift(planted) == [
            f"exit kind `root_refused` is 77 in EXIT_CODES and 78 in {PAGE_NAME}"
        ]

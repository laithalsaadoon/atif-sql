# SPDX-License-Identifier: Apache-2.0

"""A message that points at a paid run names the free preview and says the run is paid.

A hint is read by people and followed to the letter by coding agents. One that says only
"run `atif-sql embed --all --no-dry-run`" starts a full embedding backfill, which under every
embedding provider but the local one is billed to whoever owns the credentials. So every message the workspace prints that names an
embedding run (`embed` with `--all` or `--limit`) names the preview (`--dry-run`) with it and
says the run is paid, every one that names `analyze` with `--no-dry-run` says it is paid, and
so does every one that names `search` with `--mode dense` or `--mode hybrid`, which embed the
query with the corpus's provider. An `atif-sql search` with no `--mode` ranks text with no model
call unless `ATIF_SQL_SEARCH_MODE` names one of those two modes, so a message may name it freely.

The messages live in three packages that may not import each other, so the rule is checked
on the source: every string the code holds (an f-string by its literal parts), in every
module under `packages/*/src`. Docstrings are exempt from the "must also say" rules, because
a help page states its costs under its own heading, but no string at all, docstring or not,
may spell the full backfill as the one command to run. The two commands the refresh script
runs are held as bare constants in `atif_cli.cron`, and `cron install` prints them under a
line that says they are paid, which `test_cron.py` reads.

Anti-vacuity: the scan must find such messages in all three packages, and each rule is
proved on planted text. `test_vss_commands.py` reads the hints of a bare `embed` and of a
`search` with nothing embedded as the commands print them.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from atif_cli.cron import EMBED_LANE_COMMAND, LLM_LANE_COMMAND
from atif_cli.errors import EMBED_COST, EMBED_HINT

#: Repository root: `packages/atif-cli/tests/` -> three parents up.
ROOT = Path(__file__).resolve().parents[3]

#: The full backfill spelled as one command, which no string may hold.
FULL_BACKFILL = "embed --all --no-dry-run"

#: An embedding run: the command, then a scope flag anywhere after it in the same string.
#: `\b` keeps `embedding`, `embeddings` and `atif_embed` out.
EMBED_RUN = re.compile(r"\bembed\b.*--(?:all|limit)\b")

#: An analysis run for real: the command and the flag that makes it spend, in either order.
ANALYZE_RUN = re.compile(r"\banalyze\b.*--no-dry-run\b|--no-dry-run\b.*\banalyze\b")

#: A search that embeds its query with the corpus's provider on every call: the command, then
#: a mode that does it.
EMBEDDING_SEARCH_RUN = re.compile(r"\bsearch\b.*--mode[ =](dense|hybrid)\b")

#: The refresh script's two paid commands, kept as data and printed by `cron install`.
LANE_COMMANDS = frozenset({EMBED_LANE_COMMAND, LLM_LANE_COMMAND})


def source_files() -> list[Path]:
    """Every module the published wheel carries."""
    return sorted((ROOT / "packages").glob("*/src/**/*.py"))


def strings(source: str) -> list[tuple[int, str, bool]]:
    """`(line, text, is_docstring)` for each string in `source`, an f-string as its literal parts."""
    tree = ast.parse(source)
    docstrings: set[int] = set()
    inside_fstring: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                docstrings.add(id(first.value))
        if isinstance(node, ast.JoinedStr):
            inside_fstring.update(id(part) for part in node.values)
    found: list[tuple[int, str, bool]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            parts = [
                part.value
                for part in node.values
                if isinstance(part, ast.Constant) and isinstance(part.value, str)
            ]
            found.append((node.lineno, "".join(parts), False))
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in inside_fstring
        ):
            found.append((node.lineno, node.value, id(node) in docstrings))
    return found


def names_an_embedding_run(text: str) -> bool:
    """True for a message that tells its reader about an embedding run with a scope."""
    return text not in LANE_COMMANDS and EMBED_RUN.search(text) is not None


def problems(source: str) -> list[str]:
    """What breaks the rule in `source`, each with its line."""
    found: list[str] = []
    for line, text, is_docstring in strings(source):
        flat = " ".join(text.split())
        if FULL_BACKFILL in flat:
            found.append(f"line {line} spells the full backfill as one command: `{FULL_BACKFILL}`")
        if is_docstring or flat in LANE_COMMANDS:
            continue
        if names_an_embedding_run(flat):
            if "--dry-run" not in flat:
                found.append(f"line {line} names an embedding run without its `--dry-run` preview")
            if "paid" not in flat:
                found.append(f"line {line} names an embedding run and does not say it is paid")
        if ANALYZE_RUN.search(flat) and "paid" not in flat:
            found.append(f"line {line} names `analyze --no-dry-run` and does not say it is paid")
        embedding_search = EMBEDDING_SEARCH_RUN.search(flat)
        if embedding_search and "paid" not in flat:
            mode = embedding_search.group(1)
            found.append(f"line {line} names `search --mode {mode}` and does not say it is paid")
    return found


def test_no_message_points_at_a_paid_run_without_saying_so() -> None:
    found = [
        f"{path.relative_to(ROOT)}: {problem}"
        for path in source_files()
        for problem in problems(path.read_text())
    ]
    assert found == [], "\n" + "\n".join(found)


def test_the_scan_reads_the_messages_it_is_about() -> None:
    """The rule is held by something: the scan finds embedding runs named in three packages."""
    naming = {
        path.parts[len(ROOT.parts) + 1]
        for path in source_files()
        for _, text, is_docstring in strings(path.read_text())
        if not is_docstring and names_an_embedding_run(" ".join(text.split()))
    }
    assert {"atif-cli", "atif-duck", "atif-embed"} <= naming


def test_the_lane_commands_are_the_only_strings_let_through() -> None:
    """The exemption is two exact strings, and each would be caught as part of a sentence."""
    assert problems(f"COMMAND = {EMBED_LANE_COMMAND!r}\n") == []
    assert problems(f"COMMAND = {LLM_LANE_COMMAND!r}\n") == []
    assert problems(f'hint = "run atif-sql {EMBED_LANE_COMMAND} now"\n') != []
    assert problems(f'hint = "run atif-sql {LLM_LANE_COMMAND} now"\n') != []


def test_the_shared_hint_names_the_preview_first_and_the_cost() -> None:
    assert EMBED_HINT.index("--dry-run") < EMBED_HINT.index("--limit N")
    assert EMBED_HINT.index("--limit N") < EMBED_HINT.index("--all`;")
    assert EMBED_COST in EMBED_HINT
    # Who is free and who is paid; `test_provider_text.py` holds the names to the table.
    assert "free under the gemma provider" in EMBED_COST
    assert "calls a paid model under each of the others" in EMBED_COST
    assert "--no-dry-run" not in EMBED_HINT


@pytest.mark.parametrize(
    ("planted", "expected"),
    [
        ('hint = "Run: atif-sql embed --all --no-dry-run (or --limit N)"\n', "as one command"),
        (
            'hint = "run `atif-sql embed --all` to backfill; it is paid"\n',
            "without its `--dry-run`",
        ),
        ('hint = "`atif-sql embed --all --dry-run` previews the run"\n', "does not say it is paid"),
        ('hint = "it binds once `atif-sql analyze --no-dry-run` has run"\n', "does not say it is"),
        (
            'def f(store):\n    return f"no store at {store}; run atif-sql embed --all"\n',
            "without its `--dry-run`",
        ),
        ('def f():\n    """Run ``atif-sql embed --all --no-dry-run``."""\n', "as one command"),
        # A bounded run is the paid command the schedule runs.
        (
            'hint = "run `atif-sql embed --limit 500` to fill the store"\n',
            "without its `--dry-run`",
        ),
        # The command without the program's name.
        ('hint = "run `embed --all` to backfill"\n', "without its `--dry-run`"),
        # A flag between the command and the one that makes it spend.
        (
            'hint = "run `atif-sql analyze --narrate --no-dry-run` to write the stories"\n',
            "names `analyze --no-dry-run` and does not say it is paid",
        ),
        (
            'hint = "try `atif-sql search <text> --mode dense` to find it by meaning"\n',
            "names `search --mode dense` and does not say it is paid",
        ),
        # A flag between the command and the mode that makes it spend.
        (
            'hint = "run `atif-sql search -k 5 --mode dense <text>` for the nearest"\n',
            "names `search --mode dense` and does not say it is paid",
        ),
        # The other spelling of the flag that the CLI accepts.
        (
            'hint = "try `atif-sql search <text> --mode=dense`"\n',
            "names `search --mode dense` and does not say it is paid",
        ),
        # The fused search embeds its query with the same provider.
        (
            'hint = "try `atif-sql search <text> --mode hybrid` to add meaning to the words"\n',
            "names `search --mode hybrid` and does not say it is paid",
        ),
    ],
)
def test_each_rule_catches_planted_text(planted: str, expected: str) -> None:
    assert any(expected in problem for problem in problems(planted)), problems(planted)


def test_a_message_that_follows_the_rule_passes() -> None:
    clean = (
        'hint = "preview with `atif-sql embed --all --dry-run`, then embed; the run is paid"\n'
        'bounded = "`atif-sql embed --limit 500` is paid; `--dry-run` previews it"\n'
        'note = "`atif-sql analyze --no-dry-run` calls paid models"\n'
        'dense = "`atif-sql search --mode dense` embeds the query, a paid call under cohere"\n'
        # The default mode calls no model, so naming it needs no warning.
        'free = "try `atif-sql search <text>`: it ranks the text and calls no model"\n'
        'def f():\n    """``atif-sql embed --all`` embeds every step."""\n'
        # Words that only look like the command.
        'other = "the embedding store holds embeddings for atif_embed --all the time"\n'
    )
    assert problems(clean) == []

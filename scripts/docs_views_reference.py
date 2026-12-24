#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Write `docs/reference/views-and-macros.md` from the static atif-duck catalog.

    uv run python scripts/docs_views_reference.py            # rewrite the page
    uv run python scripts/docs_views_reference.py --check    # exit 1 when the page is stale

`mise run docs:reference` runs the first form. The page lists every view with its columns,
every macro with its signature, what each one requires, and one tested statement per object.
All of it is read from `atif_duck.domain.catalog` and `atif_duck.domain.examples`, the
modules `atif-sql schema` and `atif-sql examples` print, so the page cannot say something the
CLI does not. `packages/atif-cli/tests/test_views_reference.py` fails when the committed page
differs from :func:`render`.

Two things here are written by hand, and both are checked against the catalog when the page
is rendered. :data:`START_HERE` is the orientation table (which object answers which kind of
question); a row naming an object the catalog lacks raises. :data:`REWORDED` replaces a
catalog line the prose gate (`mise run docs:prose`) rejects, keyed by the catalog's own
words, so an entry whose catalog line changed raises instead of going stale.

:func:`purpose` shortens a catalog description to one line: its first sentence, cut at the
first colon or semicolon outside parentheses when that sentence runs long. The full
description stays one command away (`atif-sql examples`).

The domain modules import neither DuckDB nor any other heavy dependency, so this runs in
well under a second. Exit 0 when the page was written or is current, 1 when `--check` found
it stale, 2 on a usage error.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

from atif_duck.domain.catalog import (
    ANALYTICS_MACRO_SIGNATURES,
    ANALYTICS_VIEW_SCHEMA,
    DESCRIPTIONS,
    MACRO_OPTIONAL_PARAMS,
    MACRO_SIGNATURES,
    TABLE_MACRO_NAMES,
    VIEW_SCHEMA,
)
from atif_duck.domain.examples import ExampleQuery, build_examples, object_requires

ROOT = Path(__file__).resolve().parent.parent
PAGE = ROOT / "docs" / "reference" / "views-and-macros.md"

#: A first sentence longer than this is cut at its first top-level colon or semicolon.
PURPOSE_MAX_CHARS = 140

#: The orientation table: a kind of question, the objects that answer it, and one line on
#: how they differ. Every backticked name in the second column must be a catalog object.
START_HERE: tuple[tuple[str, tuple[str, ...], str], ...] = (
    (
        "Sessions: when, where, which model, how long",
        ("sessions", "session_outcomes", "session_briefs"),
        (
            "`sessions` has one row per session. `session_outcomes` adds its kind and how it "
            "ended. `session_briefs` returns the listing line `atif-sql sessions` prints."
        ),
    ),
    (
        "Steps: what was said, in order",
        ("steps", "transcript", "subagent_steps"),
        (
            "`steps` has one row per step with its message text. `transcript` returns a step "
            "range with each step's tool calls and results joined. `subagent_steps` keeps the "
            "sub-agent steps only."
        ),
    ),
    (
        "Tool calls: what the agent ran and what came back",
        ("tool_calls", "tool_results", "tool_rank"),
        (
            "Join `tool_calls` to `tool_results` on `session_id` and `tool_use_id`. `tool_rank` "
            "counts calls per tool."
        ),
    ),
    (
        "Human turns: what a person typed",
        ("human_turns", "user_steps"),
        (
            "`human_turns` holds the main-chain steps a person wrote. `user_steps` holds every "
            "user-role step, the machine-written ones included, with its `author`."
        ),
    ),
    (
        "Costs: what a session cost",
        ("sessions", "cost_estimate", "model_used"),
        (
            "`sessions.total_cost_usd` is the estimate from token counts and "
            "`sessions.reported_cost_usd` is what Claude Code recorded. `cost_estimate` is a "
            "second estimate that charges cache reads at zero, so it is a lower bound."
        ),
    ),
    (
        "A topic: the steps that best match a few words",
        ("search_text",),
        (
            "Ranked by relevance over the text index. Word forms match, and no model is "
            "called. `atif-sql search` runs it."
        ),
    ),
    (
        "A topic worded differently: the steps that match its words, raised by meaning",
        ("hybrid_search",),
        (
            "The `search_text` ranking fused by rank with the embeddings' ranking, the first "
            "leading. It takes the query's vector as an argument. `atif-sql search --mode hybrid` "
            "embeds the text and runs it, which is free under the `gemma` provider and paid "
            "under each of the others."
        ),
    ),
    (
        "Words: every step that holds an exact term",
        ("find_text",),
        "A scan with no index: pass it a time window. `atif-sql find` runs it.",
    ),
    (
        "Meaning: steps similar to a text",
        ("semantic_search", "message_embeddings"),
        (
            "Both need the store `atif-sql embed` writes. `atif-sql search --mode dense` embeds "
            "the text, which is free under the `gemma` provider and paid under each of the "
            "others, and ranks as `semantic_search` does."
        ),
    ),
    (
        "Narrations: a plain-language account of a session",
        ("session_stories", "session_narration", "subagent_stories"),
        (
            "Written by `atif-sql analyze --narrate --no-dry-run`, which bills. Each row "
            "carries `first_step_id` and `last_step_id`, the steps it describes."
        ),
    ),
    (
        "Findings: where the agent fell short",
        ("session_findings", "session_reviews"),
        (
            "Written by `atif-sql analyze --narrate --review --no-dry-run`, which bills. "
            "Review reads the narrations, so a session has to be narrated by the same run or "
            "an earlier one. A session with a `session_reviews` row and no finding was read "
            "and nothing was found."
        ),
    ),
    (
        "Corrections: where a person pushed back",
        ("user_friction", "session_conflicts", "perceived_errors"),
        (
            "Written by `atif-sql analyze --no-dry-run`, which bills. The `friction_*`, "
            "`perceived_*` and `conflicts_over_time` macros summarize them."
        ),
    ),
)

#: Catalog lines the prose gate rejects, each mapped to the line the page prints instead.
#: The key is the line as :func:`purpose` cuts it from the catalog, so a description that
#: changes stops matching, and :func:`render` raises on an entry nothing matched.
REWORDED: dict[str, str] = {
    "Skill/slash-command leaderboard over the last N days": (
        "Skills and slash commands ranked by use over the last N days"
    ),
    "Per-session perceived-error rollup: count, max severity, signals": (
        "Per-session perceived-error summary: count, max severity, signals"
    ),
    "Labeled user friction moments (correction, confusion, ...)": (
        "Labeled user friction moments (a correction or confusion, for example)"
    ),
    "One session's steps in order, each with its tool calls and tool results joined": (
        "The steps of one session in order with the tool calls and tool results of each"
    ),
    (
        "Who wrote a step: NULL for non-user sources, else human, stop_hook, "
        "task_notification, harness, or audit_prompt (prefix rules)"
    ): (
        "The author of a user-role step by the prefix rules (human, stop_hook, "
        "task_notification, harness, or audit_prompt), and NULL for a step in any other role"
    ),
}

_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_IDENTIFIER = re.compile(r"(?<![\w`.])[A-Za-z0-9]+(?:_[A-Za-z0-9]+)+(?:\.[a-z_]+)*(?![\w`])")


def _top_level_cut(sentence: str) -> str:
    """`sentence` up to its first colon or semicolon outside parentheses, or all of it."""
    depth = 0
    for index, character in enumerate(sentence):
        if character == "(":
            depth += 1
        elif character == ")":
            depth = max(0, depth - 1)
        elif character in ":;" and depth == 0 and sentence[index + 1 : index + 2] == " ":
            return sentence[:index]
    return sentence


def catalog_line(description: str) -> str:
    """The line :func:`purpose` starts from: the first sentence, cut when long, no period.

    The cut is at the first top-level colon or semicolon of a first sentence longer than
    :data:`PURPOSE_MAX_CHARS`. This is the text a :data:`REWORDED` key must equal.
    """
    sentence = _SENTENCE_END.split(description.strip(), maxsplit=1)[0]
    if len(sentence) > PURPOSE_MAX_CHARS:
        sentence = _top_level_cut(sentence)
    return sentence.rstrip(".").rstrip()


def purpose(description: str) -> str:
    """One line of Markdown saying what a catalog object is, from its description.

    :func:`catalog_line`, or its :data:`REWORDED` replacement. Identifiers with an
    underscore become code spans, and the characters that would open a table cell, a tag or
    emphasis are escaped. A brace raises: the docs site's parser reads one outside code as
    an expression.
    """
    line = catalog_line(description)
    sentence = REWORDED.get(line, line)
    if "{" in sentence or "}" in sentence:
        msg = f"a purpose line holds a brace, which the docs site rejects: {sentence!r}"
        raise ValueError(msg)
    for character in "|<*":
        sentence = sentence.replace(character, f"\\{character}")
    return _IDENTIFIER.sub(lambda match: f"`{match.group(0)}`", sentence) + "."


def _views() -> dict[str, tuple[tuple[str, str], ...]]:
    return {**VIEW_SCHEMA, **ANALYTICS_VIEW_SCHEMA}


def _macros() -> dict[str, tuple[str, ...]]:
    return {**MACRO_SIGNATURES, **ANALYTICS_MACRO_SIGNATURES}


def _signature(name: str, params: tuple[str, ...]) -> str:
    """The macro as it is called: its required parameters, then each optional one by name."""
    optional = [f"{param} := NULL" for param in MACRO_OPTIONAL_PARAMS.get(name, ())]
    return f"{name}({', '.join([*params, *optional])})"


def _kind(name: str) -> str:
    return "table" if name in TABLE_MACRO_NAMES else "scalar"


#: A nested type longer than this many characters is printed by its outer shape alone. A
#: Markdown table is padded to its widest cell wherever the page is rendered again, so one cell
#: of 3,000 characters costs that many in every row of its table.
LONG_TYPE_CHARS = 40

_STRUCT_PREFIX = "STRUCT("
_LIST_SUFFIX = "[]"


def display_type(column_type: str) -> str:
    """``column_type`` as a column table prints it: a long ``STRUCT`` by its outer shape."""
    if len(column_type) <= LONG_TYPE_CHARS or not column_type.startswith(_STRUCT_PREFIX):
        return column_type
    rest = column_type
    depth = 0
    while rest.endswith(_LIST_SUFFIX):
        rest = rest.removesuffix(_LIST_SUFFIX)
        depth += 1
    return f"{_STRUCT_PREFIX}...){_LIST_SUFFIX * depth}"


def _fence(sql: str) -> list[str]:
    return ["```sql", sql, "```", ""]


def _example_sql(examples: dict[str, ExampleQuery], name: str) -> str:
    """The tested statement for catalog object `name`; raises naming it when there is none."""
    if name not in examples:
        msg = (
            f"{name} has no example: `build_examples` leaves it out, and this page prints one "
            "statement per catalog object"
        )
        raise ValueError(msg)
    return examples[name].sql


def _start_here(known: set[str]) -> list[str]:
    lines = ["| To ask about | Start from | How they differ |", "| --- | --- | --- |"]
    for question, names, note in START_HERE:
        missing = [name for name in names if name not in known]
        if missing:
            msg = f"START_HERE names objects the catalog lacks: {', '.join(missing)}"
            raise ValueError(msg)
        links = ", ".join(f"[`{name}`](#{name})" for name in names)
        lines.append(f"| {question} | {links} | {note} |")
    return [*lines, ""]


def render() -> str:
    """The whole page, as the committed file must read."""
    views = _views()
    macros = _macros()
    examples: dict[str, ExampleQuery] = {example.name: example for example in build_examples()}
    hops = [example for example in examples.values() if example.category == "hop"]
    lines = {catalog_line(DESCRIPTIONS[name]) for name in (*views, *macros)}
    lines |= {catalog_line(hop.description) for hop in hops}
    stale = sorted(set(REWORDED) - lines)
    if stale:
        msg = f"REWORDED holds lines the catalog no longer has: {stale}"
        raise ValueError(msg)
    counts = {
        requires: sum(1 for name in views if object_requires(name) == requires)
        for requires in ("core", "analytics", "vss", "lake")
    }

    out: list[str] = [
        "# atif-sql · Views and macros",
        "",
        "This page is generated. Don't edit it: change the catalog in",
        "`packages/atif-duck/src/atif_duck/domain/catalog.py`, then run",
        "`mise run docs:reference`. `packages/atif-cli/tests/test_views_reference.py` fails when",
        "the page and the catalog differ.",
        "",
        f"`atif-sql query` reads {len(views)} views and {len(macros)} macros. This page lists each",
        "one with what it needs, its columns or its signature, and one statement that the test",
        "suite runs.",
        "",
        "The same facts come from the command line. `atif-sql schema` prints the columns and the",
        "signatures, and `atif-sql examples` prints the statements with a longer description of",
        "each object. Neither opens a corpus. `atif-sql describe VIEW` shows a view's row count",
        "and two sample rows from your own corpus. A nested type too long for a table cell is",
        "printed here as `STRUCT(...)`, and `atif-sql schema` prints it whole.",
        "",
        "## Where to start",
        "",
        *_start_here(set(views) | set(macros)),
        "Every `atif-sql analyze --no-dry-run` call runs the four default stages (classify,",
        "conflicts, friction, and perceived) and bills for them too, unless each one is skipped",
        "with its `--skip-` flag. The [CLI reference](cli.md#analyze) has the flags, the dry run",
        "that prints a cost estimate first, and the ceilings.",
        "",
        "## What an object requires",
        "",
        "| Requires | Views | Binds when | Before that |",
        "| --- | --- | --- | --- |",
        (
            f"| `core` | {counts['core']} | The corpus is materialized. Free. | Nothing binds. A"
            " query exits `70` with a hint to run `atif-sql materialize`. |"
        ),
        (
            f"| `analytics` | {counts['analytics']} | `atif-sql analyze --no-dry-run` has written"
            " the stage behind the view. The narration views need `--narrate` and the findings"
            " views need `--review` as well. Paid. | The view isn't in the corpus's catalog. A"
            " query that names it exits `65`, and `atif-sql describe VIEW` says what the view"
            " requires. |"
        ),
        (
            f"| `vss` | {counts['vss']} | Always. It holds rows once `atif-sql embed` has written"
            " the embeddings store, which is free under the `gemma` provider and paid under each"
            " of the others. | The view is"
            " empty. A query on `message_embeddings` or on `semantic_search` returns no rows"
            " and exits `0`, so an empty result doesn't say that nothing matched."
            " `atif-sql status` reports `vector search: no_store`, or `extension_missing` when"
            " a store exists and DuckDB's `lance` extension isn't installed. |"
        ),
        (
            "| `text` | 0 | The lake holds a text index, which `atif-sql lake rebuild` builds and"
            " `atif-sql materialize` keeps current. Free. It is one macro, `search_text`. | The"
            " macro is in the catalog and a call fails: a query that names it exits `2` with the"
            " command that builds the index. `atif-sql status` reports `text search: no_index`,"
            " or `extension_missing` when DuckDB's `lance` extension isn't installed. |"
        ),
        (
            "| `text+vss` | 0 | The `vss` and the `text` condition both hold: a text index and an embeddings"
            " store. It is one macro, `hybrid_search`. | Without the text index a call fails as"
            " `search_text` does. Without embeddings the call runs and every hit comes from the"
            " lexical ranking alone (`arms` says so). |"
        ),
        (
            f"| `lake` | {counts['lake']} | Always. The views are the tables of the ATIF v2"
            " spine, and they hold rows when the query reads the lake, which"
            " `atif-sql lake rebuild` builds. Free. | The view is empty: without a lake, or"
            " under `--no-lake`, a query returns no rows and exits `0`. |"
        ),
        "",
        "## Views",
        "",
        "| View | Requires | Columns | What it holds |",
        "| --- | --- | --- | --- |",
    ]
    out += [
        f"| [`{name}`](#{name}) | `{object_requires(name)}` | {len(columns)} "
        f"| {purpose(DESCRIPTIONS[name])} |"
        for name, columns in views.items()
    ]
    out.append("")
    for name, columns in views.items():
        out += [
            f"### `{name}`",
            "",
            f"Requires `{object_requires(name)}`. {purpose(DESCRIPTIONS[name])}",
            "",
            "| Column | Type |",
            "| --- | --- |",
            *(f"| `{column}` | `{display_type(column_type)}` |" for column, column_type in columns),
            "",
            *_fence(_example_sql(examples, name)),
        ]

    out += [
        "## Macros",
        "",
        "A table macro is called as `SELECT * FROM name(...)` and a scalar macro as",
        "`SELECT name(...)`. A parameter written `name := NULL` is optional: leave it out, or",
        "pass it by name, as in `search_text('lake rebuild', 10, since_ts := ago('7 days'))`.",
        "",
        "| Macro | Kind | Requires | What it returns |",
        "| --- | --- | --- | --- |",
    ]
    out += [
        f"| [`{_signature(name, params)}`](#{name}) | {_kind(name)} "
        f"| `{object_requires(name)}` | {purpose(DESCRIPTIONS[name])} |"
        for name, params in macros.items()
    ]
    out.append("")
    for name, params in macros.items():
        out += [
            f"### `{name}`",
            "",
            (
                f"`{_signature(name, params)}` is a {_kind(name)} macro. Requires "
                f"`{object_requires(name)}`. {purpose(DESCRIPTIONS[name])}"
            ),
            "",
            *_fence(_example_sql(examples, name)),
        ]

    out += [
        "## Hops",
        "",
        "A hop picks one row of an object and reads the steps that row points at through",
        "`transcript`, in one statement. It is what `atif-sql find` or `atif-sql search`",
        "followed by `atif-sql read` does, written as SQL.",
        "",
    ]
    for hop in hops:
        out += [
            f"### `{hop.name}`",
            "",
            f"Requires `{hop.requires}`. {purpose(hop.description)}",
            "",
            *_fence(hop.sql),
        ]
    out += [
        "## See also",
        "",
        "- [CLI](cli.md)",
        "- [Configuration](configuration.md)",
        "",
    ]
    return "\n".join(out)


def main(argv: list[str]) -> int:
    """Write the page, or with `--check` compare it; the process exit code."""
    if argv not in ([], ["--check"]):
        sys.stderr.write("usage: scripts/docs_views_reference.py [--check]\n")
        return 2
    page = render()
    if argv:
        if not PAGE.is_file() or PAGE.read_text(encoding="utf-8") != page:
            sys.stderr.write(
                f"{PAGE.relative_to(ROOT)} is stale: run `mise run docs:reference` and commit it\n"
            )
            return 1
        return 0
    PAGE.write_text(page, encoding="utf-8")
    sys.stdout.write(f"wrote {PAGE.relative_to(ROOT)}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

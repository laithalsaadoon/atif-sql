---
title: For agents
description: Which atif-sql surface to fetch for which question, what not to assume about the corpus, and the shortest path from nothing to a row of results.
---

This page is addressed to an AI agent working with atif-sql, and it is written so the person reading
over your shoulder can read it too. Every claim on it points at behavior the repository's own tests
check.

## 1. The catalog outranks this page

`atif-sql schema` prints the whole query contract: every view with its columns, and every macro with
its signature. It reads a static catalog rather than the corpus, so it answers in well under a tenth
of a second, needs no materialized data, and doubles as a liveness check on the install. Its output
ends with a pointer to the examples command.

`atif-sql examples` (the same thing as `atif-sql query --examples`) prints a runnable query per view
and per macro. Those queries are **derived from the catalog**, never hardcoded per object, and every
one is executed against a fixture corpus by `atif-duck`'s test suite. Filter with
`--requires core|analytics|vss` and `--category view|table-macro|scalar-macro|hop`. Piped output is JSON.

`atif-sql describe <view>` is the one that opens the corpus: for a single view it prints the columns
as bound, the row count, the span of its first timestamp column, and two sample rows with every cell
clipped to 200 characters. Use it when you need to see what a column holds before you filter on it. A
name that isn't a view exits 65 and lists the nearest ones.

Those three are for writing SQL. To find and read what happened in past sessions, you don't need SQL
at all: section 5 has the commands and the rules for using them.

:::agent

**For an agent.** Prefer `atif-sql schema` and `atif-sql examples` to this page wherever the two could
disagree. Both are generated from the catalog, so they are right and this page is stale. This page
adds what a schema cannot state: what a silence means, and which surface you are on.

:::

## 2. Assumptions to drop

- **The materialized corpus is what the views read, not `~/.claude`.** `atif-sql` converts each
  session to ATIF once, writes it under the corpus root, and every view reads those artifacts. A
  session that has not been materialized is absent from every view: not empty, absent. `atif-sql
  materialize` is what makes it visible, and `atif-sql status` replays the same planning decision
  read-only, so it answers "what would a materialize pass do right now" without converting anything.

- **A session still being written is skipped on purpose.** Materialization is gated on quiescence: a
  session is converted when its newest source file has been silent for longer than the quiesce
  threshold and either is newer than the recorded watermark or was converted under a different converter
  generation. So the most interesting session (the one open
  in another terminal) is the one deliberately not in the corpus yet. `--force` overrides the
  watermark; nothing overrides physics, so wait for the write to settle.

- **`requires` on an example is a precondition, not a hint.** An example tagged `analytics` needs
  `atif-sql analyze` to have run; one tagged `vss` needs an embedding run. Query an `analytics` one
  before its pipeline has run and you get a catalog miss with exit 65, which is a different problem
  from a query that legitimately matched nothing. A `vss` one before any embedding run returns zero
  rows instead: `message_embeddings` binds as an empty table so `semantic_search` still binds.

- **A bare `atif-sql embed` exits 64 rather than doing the obvious thing.** A real embedding run calls
  Bedrock once per unembedded step, so it requires an explicit scope: `--limit N` or `--all`. The
  refusal exists so a mistyped command cannot start a full backfill. `--dry-run` needs no scope and
  spends nothing.

- **Conversion loss is accounted for, not hidden.** Every materialized session carries a loss report
  beside its trajectory, and each known upstream conversion gap is a named type in the converter's
  fidelity policy rather than a paragraph in a changelog. A field absent from the ATIF document is not
  evidence that it was absent from the transcript. Read the loss report before concluding that.

- **Branch on the exit code, never on the message text.** The codes are a stable wire contract: `64`
  for malformed input, malformed SQL, or a session prefix that fits more than one session, `65` for a
  catalog miss, a session or step that isn't in the corpus, a trajectory that fails validation, lake
  rows that differ from their corpus, or a store written by another embedding provider, `70` for anything the
  database or an adapter raises, `77` for a refusal to run as root, `78` for a state only an operator can
  clear, `127` retired (kept so the table never renumbers), and `2` for a parsed-but-empty result an automated caller
  should treat as "nothing to do". The message beside the code is prose a maintainer rewrites freely.

## 3. Which surface you are on

The test for each row is free (readable from your tool list, your shell, or the repository) and
never a call that has to fail first.

| Signal | Surface | Entry point |
| --- | --- | --- |
| You can run a shell command | CLI | `atif-sql schema`, then the command you need |
| You can execute Python in this workspace | In-process library | Import the package that owns the capability: `atif_duck` to register views on a connection, `atif_corpus` to materialize |
| Neither | Read-only | You are reading documentation. Fetch the Markdown, not the HTML; section 8 has the URLs |

The CLI and the library are the same implementation: `atif-cli` is a composition root and holds no
query logic of its own, so a fact learned on one surface transfers to the other. The layering is
enforced rather than documented: import-linter fails the build when a leaf package imports another
leaf package (the one allowed edge is `atif-analytics` to `atif-models`).

:::agent

**For an agent.** Read your own tool list and environment to find your surface, rather than running a
command and inspecting the failure. `atif-sql schema` needs no corpus and no credentials, so it is the
cheapest probe that distinguishes "installed" from "not installed".

:::

## 4. The shortest path to a row of results

```bash
uv tool install atif-sql                         # the CLI, from PyPI; uv and Python 3.13 or newer
atif-sql materialize                             # scan, convert, write; skips non-quiescent sessions
atif-sql lake rebuild                            # once: the store later commands read
atif-sql schema                                  # the contract: views, columns, macro signatures
atif-sql describe steps                          # one view from the data: row count, sample rows
atif-sql sessions --since 7d --limit 20          # one line per session, newest first
atif-sql query 'SELECT * FROM tool_rank(30) LIMIT 10'
```

Two habits change the shape of everything after. Output adapts to the channel: a TTY gets a plain
table, a pipe gets JSON, so redirect when you intend to parse, and never parse the table. And an
example is meant to be copied verbatim before it is adapted: the session-id exemplar in every example
is a subquery over `sessions`, so a pasted example runs against any corpus rather than needing an id
you do not have yet.

Cap what a query may print whenever you do not know how big its answer is. A transcript column can
hold a whole file, and an uncapped `SELECT *` over `steps` or `tool_results` can return more text than
your context holds:

```bash
atif-sql query --max-rows 50 --max-cell-chars 2000 'SELECT session_id, step_id, message FROM steps'
```

`--max-rows` stops the read one row past the cap. `--max-cell-chars` cuts the middle out of a long cell
and leaves `...[N chars clipped]...` where it was, so you still see how a tool result starts and how it
ends. Your harness can set both once, with `ATIF_SQL_QUERY_MAX_ROWS` and
`ATIF_SQL_QUERY_MAX_CELL_CHARS`, and `0` on the flag lifts a cap for one call. A result that fits under
the caps is printed exactly as it is without them. One that lost anything is a different shape, on
stdout, in its first bytes:

```json
{"truncated": true, "more_rows": true, "clipped_cells": 3, "max_rows": 50, "max_cell_chars": 2000,
 "columns": ["session_id", "step_id", "message"], "rows": [{"session_id": "...", "step_id": 1, "message": "..."}]}
```

`rows` is the array you would otherwise have received. `more_rows` says rows exist past the cap and not
how many, because the read stopped there. `clipped_cells` counts the cells that carry a marker.

:::agent

**For an agent.** A bare array is always the whole answer. An object with `truncated` is a partial one:
say so in what you report, and get the rest by narrowing the query (`WHERE`, `LIMIT` with `OFFSET`,
`substr(message, 1, 4000)`, or one session at a time) instead of raising the cap. If you parse the
output in code and want one shape on every call, pass `--format json-envelope`.

:::

The shape changes, instead of a warning on stderr or a marker row inside the array, because a caller
that reads only stdout must not be able to take a cut result for a complete one, and a caller that
never hits a cap must not have to change. The
[CLI reference](../../docs/reference/cli.md#output-caps) lists the alternatives and what this one costs.

Errors arrive on stderr as a JSON envelope when the channel is a pipe, carrying a kind, a message and
a hint. Exit 0 is success. An exit of 64 is fixed by changing the call, a 65 needs its kind read (a
catalog miss wants a different query or a pipeline run, a mismatch wants a rebuilt lake or store), and
an exit of 70, 77, or 78 is fixed by changing the environment.

## 5. Reading past sessions

When the question is about what happened (what was decided, what a command printed, what the person
asked for), answer it from the transcripts. These commands do it, and each one hands the next what it
needs:

| Command | The question it answers | What comes back |
| --- | --- | --- |
| `atif-sql sessions --since 7d` | What happened, and when? | One line per session, newest first: id, start, kind, step count, cost, the first thing a person typed, and the first sentence of the session's story where one exists |
| `atif-sql find '<terms>'` | Where did these words come up? | Ranked snippets from step messages, tool arguments, and tool results, with the match marked. No model call, no index |
| `atif-sql search '<text>'` | Where was something like this said? | Step messages ranked by meaning. It embeds the query, so it needs an embedding run and, under the default provider, a Bedrock call |
| `atif-sql read <ref>` | What exactly was said and run there? | The steps in order, word for word. Each one has its tool calls and tool results |
| `atif-sql query '<sql>'` | Anything the others don't answer | Rows. Section 4 has the caps to set |

Every `sessions` line and every `find` or `search` hit carries a `ref`: a step reference of the form
`atif://<corpus>/<session>#<from>-<to>`. `read` takes one in place of a session id, so the hop from
finding to reading is one call with nothing retyped:

```bash
atif-sql find 'connect timeout' --since 14d        # each hit: session_id, step_id, snippet, ref
atif-sql read 'atif://<corpus>/<session>#212-212'  # that step, word for word
atif-sql read <session> --around 212               # the same step with five steps on each side
```

Most steps hold no message text, because the step is a tool call, so `steps` alone shows a run of
blanks; `read` joins each step to its calls and results. One call returns at most 60 steps and 32,000
characters, marks each cut where it made it, and reports what it left out (`truncated`, `more_before`,
`more_after`, `prev_to`, `next_from`). Page with `--from` and `--to`, and raise the budget with
`--max-chars` or `--full` only when you need the whole text. A session can also be named by its id or
by a prefix of it that no other session shares. Every `read` prints the reference of the window it
returned. Put that reference in whatever you write down, and a later call reopens the passage.

`--since`, `--until` and `--kind` mean the same thing in `sessions`, `find` and `search`. A time is a
span back from now (`90m`, `12h`, `30d`, `2w`), an ISO date or timestamp in UTC, or `all`; `--since`
includes its instant and `--until` excludes it, so one day is `--since 2026-03-01 --until 2026-03-02`.
A kind is `interactive`, `one_shot_job` or `turn_audit`, several separated by commas, or `all`.

Five rules for answering from the log:

1. **Bound the search by date.** Start from when the thing happened and widen only when the window
   comes back empty. `find` looks back 30 days unless `--since` says otherwise, and it scans, so the
   window is also what keeps it fast.
2. **Check later sessions before you answer.** A decision, a path, or a number stated in one session
   is often changed in a later one. Once you've found it, search the days after it for the same terms
   and read the newest hit. The latest statement wins, and a contradiction between two sessions is
   worth reporting as one.
3. **Tell the person's own words from everything else.** A step's `source` is `user` or `agent`, and
   not every `user` step was typed: stop hooks, task notifications, harness notices, and audit prompts
   arrive in the user role too. `step_author(source, message)` names the writer, and the `human_turns`
   view holds only what a person wrote. Quote a person only from those. An agent's plan or summary
   isn't what happened: read the tool call and its result.
4. **Leave automated audit sessions out unless they are the question.** A `turn_audit` session is a
   review of another session's turn and quotes it, so the same words come back once for every audit.
   `find` and `sessions` leave that kind out unasked, and `--kind all` brings it back.
   `find --session <id>` searches the session you name whatever its kind. `search` ranks
   every kind and labels each hit with its `kind`, because the filter costs it a pass over every
   session: pass `--kind interactive,one_shot_job`, or drop the hits whose kind is `turn_audit`.
5. **Say so when the log doesn't hold the answer.** No hit in a bounded search means the words weren't
   found in that window. Report that, with the window and the terms you tried, and don't fill the gap
   from a story, a summary, or what seems likely. The log has edges too: a session shows up once
   `materialize` has run (section 2), and `search` sees only the steps an embedding run has reached.

:::agent

**For an agent.** A snippet, a story, and a summary are pointers, never the evidence. Before you state
what happened, `read` the steps, quote from them, and cite the reference `read` printed.

:::

The same moves exist in SQL: `find_text`, `transcript` and `session_briefs` are the table macros behind
`find`, `read` and `sessions`, and `atif-sql examples --category hop` lists tested statements that go
from a hit, or from a story, to its steps.

## 6. What to avoid

- **Scraping these pages.** Every one of them is served as Markdown at its own path with `.md`
  appended, and section 8 has the URLs. Scraping the rendered HTML buys navigation chrome, a search
  widget and a theme toggle in exchange for reading three paragraphs.

- **Re-deriving trajectory semantics in SQL.** The whole reason the conversion happens at the boundary
  is that a view over raw transcript JSON re-implements the adapter, badly, once per view. If a fact
  about a trajectory is missing, it belongs in the converter or in the catalog, not in your query.

- **Reading an analytics or vector view before its pipeline has run.** Point back at section 2: an
  analytics view is a catalog miss and a vector one is empty, and either way the fix is a command
  rather than a different query.

- **Naming a Bedrock LLM id anywhere outside `atif-models`.** The alias registry exists so a model
  swap is one edit. A hardcoded id elsewhere is a second source of truth that nothing reconciles.

- **Adding a view or macro without its catalog entries.** The drift tests require a description entry,
  an argument exemplar for any new parameter name, table-macro membership when the DDL declares one,
  and a derived example that actually executes. A view added without them fails the suite rather than
  shipping undocumented.

- **Embedding without a scope, or with `--all` on a corpus you have not sized.** `--dry-run` prints the
  plan at no cost. Read it first.

## 7. Read next

This table is built at publish time from the set of pages the site actually wrote, so a page added to
the documentation tree appears here without an edit and a removed page cannot leave a row behind. The
right-hand column is that page's raw Markdown twin; fetch that instead of the page.

GENERATED-READ-NEXT-TABLE

## 8. The machine surfaces

Any page here is available as Markdown: append `.md` to its path. `/agents/` is served at
[`/agents.md`](/agents.md). That holds for every page on the site, generated ones included, and each
page links its own twin from `<head>` with `rel="alternate" type="text/markdown"`. The media type on the
response is the static host's to send, so read the path convention and the head link as the contract and
the header as a courtesy.

The whole site comes three ways. [`llms.txt`](/llms.txt) is the index, and it lists this page first.
[`llms-full.txt`](/llms-full.txt) is every page in one file. [`llms-small.txt`](/llms-small.txt) is the
same corpus with non-essential content removed, for a tighter context.

Citations on the generated pages are repository permalinks pinned to one commit, so a line anchor keeps
naming the line it was written about. The raw twins deliberately keep the bare `path:line` form
instead: that is the string you can hand to a grep.

:::agent

**For an agent.** Fetch `llms-small.txt` before `llms-full.txt`. When you already know which page you
want, fetch that page's `.md` twin instead of either bundle: a fraction of the tokens for the same
text.

:::

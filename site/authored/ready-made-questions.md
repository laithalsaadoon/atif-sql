---
title: Ready-made questions
description: "Questions your agent can ask of past sessions with no SQL to write: tools, skills, models, costs, and where you corrected it."
sidebar:
  order: -4
---

GENERATED-README-SECTION ready-made-questions

## What a ready-made question returns

A ready-made question prints rows, as a table on a terminal and as JSON on a pipe. This is the
first one in the table, run on the example sessions of the [quick start](quickstart.md):

```bash
atif-sql query 'SELECT * FROM tool_rank(30) LIMIT 10'
```

```text
tool_name | n
----------+--
Bash      | 5
Read      | 2
Edit      | 2
(3 rows)
```

A window that holds nothing returns zero rows and exits 0. A question that needs the paid
analysis, asked before any analysis has run, exits 65 with the kind `catalog_error`, because the
labels it reads don't exist yet. `atif-sql analyze` previews that run and its cost at no charge, and
`atif-sql analyze --no-dry-run` runs its four default stages, which write the labels these
questions read. [What costs money](quickstart.md#what-costs-money) says what a run sends and
spends.

## Change the argument

- **Days.** The number is how far back the question looks: `tool_rank(7)` is the last week. In
  `friction_counts`, `perceived_counts`, and `conflicts_over_time`, `NULL` in place of the number
  covers the whole history.
- **A session.** `<session-id>` is a full session id, as `atif-sql sessions` prints it. A
  question about one session can run over many, because the three that return one value work
  inside any query:

  ```bash
  atif-sql query 'SELECT session_id, model_used(session_id) AS model, subagent_fanout(session_id) AS subagents FROM sessions ORDER BY started_at DESC LIMIT 10'
  ```

- **A label.** `friction_examples` takes one of `status_ping`, `unmet_expectation`, `confusion`,
  `interruption`, `correction`, and `frustration`. `perceived_examples` does the same for the
  errors you noticed, and takes one of `correction`, `repeated_request`, `rejected_action`,
  `contradictory_response`, `acknowledged_mistake`, `persistent_misunderstanding`, and
  `unresolved_outcome`.
- **The other agent.** A question reads the Claude Code corpus unless you add `--agent codex`
  after `query`.

## The rest of the catalog

The table holds the questions people ask most. The catalog has more macros, and
[Views and macros](../../docs/reference/views-and-macros.md#macros) lists every one with a
statement that the project's tests run:

- `skill_source_mix(30)` splits each skill's uses into tool calls and slash commands, for the
  skills that don't ship with the agent.
- `friction_rate(30)` and `perceived_rate(30)` set each session's friction and noticed errors
  beside its count of turns from a person. Both need the paid analysis.
- `perceived_examples('correction', 10)` quotes the evidence for one kind of noticed error. It
  needs the paid analysis too.
- `transcript` and `find_text` are `read` and `find` as SQL, for a query that joins a passage or
  a hit to something else.
- `ago('7 days')` is a timestamp that far back, for a `WHERE` clause, and
  `step_author(source, message)` names who wrote a `user` step: a person, a hook, or a notice.

## When no ready-made question fits

Your agent writes the SQL, and three commands show it the tables first:

- `atif-sql schema` lists every view with its columns and every macro with its arguments,
  without opening the corpus. Each one is tagged with what it needs: `core` for a corpus,
  `analytics` for the paid analysis, and `vss` for embeddings.
- `atif-sql examples` prints a statement for every view and macro, each one run by the project's
  tests, so the agent copies one and adapts it.
- `atif-sql describe <view>` shows one view's columns, row count, time range, and two sample
  rows.

`query` prints whatever the statement returns, so an agent that doesn't know the size of an
answer adds `--max-rows 50 --max-cell-chars 2000`. The rows under
[Query the history](what-you-can-do.md#query-the-history) have statements for costs, for both
agents at once, and for what conversion dropped.

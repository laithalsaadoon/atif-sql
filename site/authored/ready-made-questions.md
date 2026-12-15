---
title: Questions worth asking
description: "Questions about past sessions that only the log answers, each with the commands an agent runs, and the ready-made macros that count and rank with no SQL to write."
sidebar:
  order: -4
---

GENERATED-README-SECTION questions-worth-asking

## Ready-made questions

You don't need to write SQL to get a count or a ranking out of your sessions. The catalog ships
macros: queries that are already written and take an argument, such as a number of days or a
session id from `atif-sql sessions`. Your agent runs one through `atif-sql query`, and so can
you. A row marked "Paid analysis" reads labels that a model writes, so it needs one paid
`atif-sql analyze --no-dry-run` run first
([What costs money](quickstart.md#what-costs-money)). A row marked "The text index" reads the
index that `atif-sql lake rebuild` builds, which is free.

| Question | Run | What comes back | Needs |
| --- | --- | --- | --- |
| Which tools does your agent lean on? | `atif-sql query 'SELECT * FROM tool_rank(30) LIMIT 10'` | Tools ranked by calls over the last 30 days. | The corpus |
| Which skills and slash commands get used? | `atif-sql query 'SELECT * FROM skill_rank(30) LIMIT 10'` | Skills ranked by uses over the last 30 days, each with its plugin and the number of sessions that used it. | The corpus |
| What did this session cost, and was every step priced? | `atif-sql query "SELECT * FROM cost_estimate('<session-id>')"` | A second estimate in USD, with the count of steps it priced and the count it could not. It leaves cache reads uncharged, so it can be lower than the `cost_usd` that `sessions` prints. | The corpus |
| Which model ran this session? | `atif-sql query "SELECT model_used('<session-id>')"` | A model's name. For a session that changed models, it is one of them. | The corpus |
| How many sub-agents did this session start? | `atif-sql query "SELECT subagent_fanout('<session-id>')"` | The number of sub-agent launches in the session. | The corpus |
| How much of its to-do list did this session finish? | `atif-sql query "SELECT todo_velocity('<session-id>')"` | Completed to-dos divided by distinct ones: 0.5 means half. Empty for a session with no to-do list. | The corpus |
| What were these sessions about? | `atif-sql query "SELECT * FROM session_briefs(['<session-id>', '<session-id>'])"` | One line per session: start, kind, steps, estimated cost, working directory, and the first thing a person typed. | The corpus |
| Which steps say the most about a topic? | `atif-sql query "SELECT * FROM search_text('<a few words>', 10)"` | The ten steps that best match the words, best first, each with where it matched, a score, and a snippet. It is what `atif-sql search` runs, so SQL can join or filter its hits. | The text index |
| What kind of work do you hand your agent? | `atif-sql query 'SELECT * FROM work_mix(30) LIMIT 10'` | Sessions classified in the last 30 days, counted by category of work. | Paid analysis |
| How often do you correct your agent, or get confused? | `atif-sql query 'SELECT * FROM friction_counts(30) LIMIT 10'` | Your messages of the last 30 days that show friction, such as a correction or confusion, counted by label. | Paid analysis |
| What did you say in those moments? | `atif-sql query "SELECT * FROM friction_examples('correction', 10)"` | Up to ten messages labeled as corrections, each with its session, its time, and the reason for the label. | Paid analysis |
| Which agent errors did you notice? | `atif-sql query 'SELECT * FROM perceived_counts(30) LIMIT 10'` | For each kind of signal, the count of agent errors you pointed out in the last 30 days, split by severity. | Paid analysis |
| When did you and your agent disagree? | `atif-sql query 'SELECT * FROM conflicts_over_time(30) LIMIT 10'` | The ten newest conflicts of the last 30 days, each with its time, its kind, its severity, and each side's position. | Paid analysis |

For anything else, your agent writes the SQL. `atif-sql schema` lists every view and macro,
`atif-sql examples` prints a tested statement for each, and `atif-sql describe <view>` shows one
view's columns and two sample rows, so the agent learns the tables before it writes a query.
[Views and macros](../../docs/reference/views-and-macros.md) is the same catalog as a page. Until
`embed` has run, each `query` warns of no embeddings and still runs.

## What a ready-made question returns

A ready-made question prints rows, as a table on a terminal and as JSON on a pipe. This is the
first one in the table, run on the three sessions that the [quick start](quickstart.md) walks
through step by step:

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

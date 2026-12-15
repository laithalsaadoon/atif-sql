---
title: What atif-sql is
description: "atif-sql gives your coding agent a memory of past sessions: one CLI it runs to list, search, read and query the Claude Code and Codex sessions on your machine."
sidebar:
  order: -8
---

**atif-sql gives your coding agent a memory of past sessions.** Your agent runs one CLI over the
Claude Code and Codex sessions on your machine: it lists what happened, ranks the passages that
best match a question, finds every place an exact string came up, reads a passage word for word,
and answers questions that count or rank, such as which tools it used most or what a session
cost. You can run every command yourself at a terminal and get the same answers.

## What your agent does with it

With a short guide in its instructions file, your agent answers a question about earlier work
by running the CLI, and it cites the passage it read:

```bash
atif-sql sessions --since 7d            # list what happened, newest first
atif-sql search '<text>' --since 14d    # rank the passages that best match a topic: no model call
atif-sql find '<terms>' --since 14d     # find every place an exact string came up
atif-sql read '<ref>'                   # read that passage word for word
atif-sql query 'SELECT * FROM tool_rank(30) LIMIT 10'   # a ready-made question: which tools it uses most
```

The last line is one of the [ready-made questions](ready-made-questions.md): counts and
rankings that are already written, such as which tools the agent leans on, what a session cost,
and, after a paid analysis, where you had to correct it. For anything else, the agent writes the
SQL.

## Get started

Install the CLI, convert your sessions, and give your agent the guide:

```bash
uv tool install atif-sql          # install the CLI
atif-sql materialize              # convert your sessions
atif-sql lake rebuild             # build the store that later commands read
atif-sql guide >> CLAUDE.md       # give your agent the guide (AGENTS.md for Codex)
```

Then ask your agent what you worked on this week. `guide` is in releases after 0.10.0: if the
last line reports `Unknown command "guide"`, copy the guide from
[Use it with your agent](with-your-agent.md) into the file. You need Python 3.13 or newer and
[uv](https://docs.astral.sh/uv/getting-started/installation/). [Quick start](quickstart.md)
explains each command, shows what it prints, and covers Codex.

**No model call and no credential to start.** Those four commands are free, and atif-sql sends
nothing off your machine. What your agent then reads from past sessions goes to its model
provider as part of its conversation, like any file it opens. `analyze`, `embed`, and `search`
in its `hybrid` and `dense` modes can call a paid model host, which is Amazon Bedrock unless
you select the OpenAI, Anthropic, Gemini, or Cohere API. `search` in its
default mode calls none.
`embed` and those two search modes are free with the local provider, which runs the embedding
model on your machine. `analyze` is a dry run unless you pass
`--no-dry-run`. `embed` refuses to run without `--limit N` or `--all`, and `--dry-run` previews
it at no cost. [What costs money](quickstart.md#what-costs-money) has the detail.

```mermaid From session files to answers: Claude Code sessions and Codex CLI rollouts are converted once into a corpus of ATIF trajectories on disk, the lake holds every converted session in DuckDB tables, and the sessions, find, search, read and query commands answer from it.
flowchart LR
  claude[Claude Code sessions] --> materialize[atif-sql materialize]
  codex[Codex CLI rollouts] --> materialize
  materialize --> corpus[Corpus of ATIF trajectories]
  corpus --> lake[Lake of DuckDB tables]
  lake --> ask[sessions, find, search, read, query]
```

atif-sql converts each Claude Code session and Codex CLI rollout (a Codex session file) to the
[Agent Trajectory Interchange Format](https://github.com/harbor-framework/harbor/blob/main/rfcs/0001-trajectory-format.md)
(ATIF), keeps the converted sessions on disk, and answers through DuckDB views. ATIF is a JSON
format specified by Harbor, an open source project. In it, a trajectory is the ordered record of
one agent session: every message, tool call, tool result, and token count.

## What you get

- **Answers with their source.** Every `find` and `search` hit carries a reference to the steps
  it came from, and `read` prints those steps word for word, so your agent's answer cites a
  passage you can open.
- **One history for every agent.** A Claude Code session and a Codex rollout become the same kind
  of record, behind the same views: sessions, steps, tool calls, and costs.
- **A record that outlasts its source.** The corpus keeps each converted session, and a
  byte-for-byte copy of the file it came from, after the agent deletes the original.
- **More than one way to ask.** Your agent lists sessions, ranks the passages about a topic,
  finds an exact string, reads a passage word for word, runs a ready-made question, or writes
  SQL. So can you.
- **An account of what conversion leaves out.** Each session carries a loss report that counts the
  records converted, captured, and dropped.

## Who it is for

| You are | You want to know | Start with |
| --- | --- | --- |
| A coding agent | What was decided, what a command printed, and what was already tried in earlier sessions | [For agents](agents.md). `atif-sql guide` prints the commands and the rules in short |
| A developer who works with a coding agent | What you asked for last week, what the agent ran, and what came back, without opening a session file | The [quick start](quickstart.md), then [Use it with your agent](with-your-agent.md) |
| A lead who reviews how agents are used | What sessions cost, which tools they lean on, and where people had to correct the agent | [Ready-made questions](ready-made-questions.md), and [Analyze with a model](what-you-can-do.md#analyze-with-a-model) for the corrections |
| A builder of agents or evaluations | Real sessions in a standard format, checked by ATIF's validator, each with a count of what conversion dropped | [Work with one session file](what-you-can-do.md#work-with-one-session-file), and the trajectory files in [Where data lives](how-it-works.md#where-data-lives) |

atif-sql is local and single-user. It isn't a hosted service, a team dashboard, or a live
monitor. It has no server and no accounts, it reads the session files on the machine where it
runs, and it converts a session only when you run `materialize`.

## Where to go next

- [Quick start](quickstart.md) takes you from an install to an agent that answers from your
  sessions, with what the commands print.
- [Use it with your agent](with-your-agent.md) has the guide your agent follows, and one question
  worked from start to finish.
- [Ready-made questions](ready-made-questions.md) lists the questions that need no SQL, each with
  the command to run.
- [What you can do](what-you-can-do.md) lists every task by job, with its command, what it
  costs, and what it needs.
- [How it works](how-it-works.md) follows a session file to an answer and shows where each layer
  lives on disk.
- The [CLI reference](../../docs/reference/cli.md) has every command's flags and exit codes.

:::agent

**For an agent.** Start at [For agents](agents.md), which has the commands in the order you run
them, the rules for answering from the log, and what each exit code means for your next move.
Prefer `atif-sql schema` and `atif-sql examples` to anything on this site: both are generated from
the catalog, so they are right and a page can be stale.

:::

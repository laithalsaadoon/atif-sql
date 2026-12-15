---
title: What atif-sql is
description: "atif-sql gives your coding agent a memory of past sessions: one CLI it runs to list, search, read and query the Claude Code and Codex sessions on your machine."
sidebar:
  order: -8
---

**Your coding agent's past sessions are its memory.** atif-sql keeps your Claude Code and Codex
sessions step by step and gives the agent one CLI over them, with four moves: list, search, read,
and SQL. Nothing is summarized ahead of time, so the agent decides what matters when the question
arrives, and a stronger model gets more out of the same history.

## When your agent looks

GENERATED-README-SECTION when-your-agent-looks

## One night, read back

GENERATED-README-SECTION one-night-read-back

## What your agent runs

With a short guide in its instructions file, your agent answers a question about earlier work
by running the CLI, and it cites the passage it read:

```bash
atif-sql sessions --since 7d            # list what happened, newest first
atif-sql search '<text>' --since 14d    # rank the passages that best match a topic: no model call
atif-sql find '<terms>' --since 14d     # find every place an exact string came up
atif-sql read '<ref>'                   # read that passage word for word
atif-sql query --max-rows 50 --max-cell-chars 2000 '<sql>'   # anything else, in SQL
```

[Questions worth asking](ready-made-questions.md) shows what an agent runs for six questions
that only the log answers, and lists the macros that count and rank with no SQL to write.

## Get started

Install the CLI, convert your sessions, and give your agent the guide:

```bash
uv tool install atif-sql          # install the CLI
atif-sql materialize              # convert your sessions
atif-sql lake rebuild             # build the store that later commands read
atif-sql guide >> CLAUDE.md       # give your agent the guide (AGENTS.md for Codex)
```

Then ask your agent what was decided, what a command printed, or where a session stopped.
`guide` is in releases after 0.10.0: if the last line reports `Unknown command "guide"`, copy
the guide from [Use it with your agent](with-your-agent.md) into the file. You need
Python 3.13 or newer and [uv](https://docs.astral.sh/uv/getting-started/installation/).
[Quick start](quickstart.md) explains each command, shows what it prints, and covers Codex.

**No model call and no credential to start.** Those four commands are free, and atif-sql sends
nothing off your machine. What your agent then reads from past sessions goes to its model
provider as part of its conversation, like any file it opens. `analyze`, `embed`, and `search`
in its `hybrid` and `dense` modes can call a paid model host, and
[What costs money](quickstart.md#what-costs-money) says when. `embed` and those two search modes
are free with the local provider, which runs the embedding model on your machine.

## Layers over the log

GENERATED-README-SECTION layers-over-the-log

## From session file to answer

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
  finds an exact string, reads a passage word for word, or writes SQL. So can you.
- **Stories and findings that point back.** With a model host, `analyze` writes a story per
  session and findings whose quotes are checked against the steps they cite, and each one leads
  back to steps that `read` opens.
- **An account of what conversion leaves out.** Each session carries a loss report that counts the
  records converted, captured, and dropped.

## Who it is for

| You are | You want to know | Start with |
| --- | --- | --- |
| A coding agent | What was decided, what a command printed, and what was already tried in earlier sessions | [For agents](agents.md). `atif-sql guide` prints the commands and the rules in short |
| A developer who works with a coding agent | What you asked for last week, what the agent ran, and what came back, without opening a session file | The [quick start](quickstart.md), then [Use it with your agent](with-your-agent.md) |
| A person whose agents run unattended | What a job did overnight, where it stopped, and whether its closing report holds up against its own steps | [Questions worth asking](ready-made-questions.md), and [Analyze with a model](what-you-can-do.md#analyze-with-a-model) for stories and findings |
| A lead who reviews how agents are used | What sessions cost, which tools they lean on, and where people had to correct the agent | [Ready-made questions](ready-made-questions.md#ready-made-questions), and [Analyze with a model](what-you-can-do.md#analyze-with-a-model) for the corrections |
| A builder of agents or evaluations | Real sessions in a standard format, checked by ATIF's validator, each with a count of what conversion dropped | [Work with one session file](what-you-can-do.md#work-with-one-session-file), and the trajectory files in [Where data lives](how-it-works.md#where-data-lives) |

atif-sql is local and single-user. It isn't a hosted service, a team dashboard, or a live
monitor. It has no server and no accounts, it reads the session files on the machine where it
runs, and it converts a session only when you run `materialize`.

## Where to go next

- [Quick start](quickstart.md) takes you from an install to an agent that answers from your
  sessions, with what the commands print.
- [Use it with your agent](with-your-agent.md) has the guide your agent follows, and one question
  worked from start to finish.
- [Questions worth asking](ready-made-questions.md) works six questions that only the log
  answers, and lists the ready-made macros that count and rank.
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

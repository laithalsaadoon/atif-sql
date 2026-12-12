---
title: What atif-sql is
description: atif-sql turns the session files Claude Code and Codex write into one history you can search and query on your own machine.
sidebar:
  order: -7
---

**atif-sql turns the session files your coding agents write into one history you can search and
query on your own machine.** You or your agent ask that history questions in SQL, by keyword, by
meaning, or by reading a passage word for word. It reads Claude Code sessions and Codex CLI
rollouts (the session files Codex writes), converts each one to the
[Agent Trajectory Interchange Format](https://github.com/harbor-framework/harbor/blob/main/rfcs/0001-trajectory-format.md)
(ATIF), keeps the converted sessions on disk, and answers questions through DuckDB views. ATIF
is a JSON format specified by Harbor, an open source project. In it, a trajectory is the ordered
record of one agent session: every message, tool call, tool result, and token count.

```bash
uv tool install atif-sql          # install the CLI
atif-sql materialize              # convert your sessions
atif-sql lake rebuild             # build the store that later commands read
atif-sql sessions --since 7d      # list what happened this week
atif-sql find 'connect timeout'   # find where those words came up
```

You need Python 3.13 or newer and
[uv](https://docs.astral.sh/uv/getting-started/installation/). [Quick start](quickstart.md)
explains each command, shows what it prints, and covers Codex.

**Free and local unless you choose otherwise.** Those commands call no model and need no
credential, and your sessions stay on your machine. `analyze`, `embed`, and `search` can call a
paid model on Amazon Bedrock. `analyze` is a dry run unless you pass `--no-dry-run`. `embed`
refuses to run without `--limit N` or `--all`, and `--dry-run` previews it at no cost. `search`
costs one query embedding on each call, unless you select the embedding provider that runs on
your machine. [What costs money](quickstart.md#what-costs-money) has the detail.

```mermaid From session files to answers: Claude Code sessions and Codex CLI rollouts are converted once into a corpus of ATIF trajectories on disk, the lake holds every converted session in DuckDB tables, and the sessions, find, search, read and query commands answer from it.
flowchart LR
  claude[Claude Code sessions] --> materialize[atif-sql materialize]
  codex[Codex CLI rollouts] --> materialize
  materialize --> corpus[Corpus of ATIF trajectories]
  corpus --> lake[Lake of DuckDB tables]
  lake --> ask[sessions, find, search, read, query]
```

## What you get

- **One history for every agent.** A Claude Code session and a Codex rollout become the same kind
  of record, behind the same views: sessions, steps, tool calls, and costs.
- **A record that outlasts its source.** The corpus keeps each converted session, and a
  byte-for-byte copy of the file it came from, after the agent deletes the original.
- **More than one way to ask.** List sessions, find a moment by its words, search by meaning, read
  a passage word for word, or write SQL.
- **An account of what conversion leaves out.** Each session carries a loss report that counts the
  records converted, captured, and dropped.

## Who it is for

| You are | You want to know | Start with |
| --- | --- | --- |
| A developer who works with a coding agent | What you asked for last week, what the agent ran, and what came back | Steps 4 to 6 of the [quick start](quickstart.md) |
| A lead who reviews how agents are used | What sessions cost, which tools they lean on, and where people had to correct the agent | The cost and tool rows under [Write a query](what-you-can-do.md#write-a-query), and [Analyze with a model](what-you-can-do.md#analyze-with-a-model) for the corrections |
| A builder of agents or evaluations | Real sessions in a standard format, checked by ATIF's validator, each with a count of what conversion dropped | [Work with one session file](what-you-can-do.md#work-with-one-session-file), and the trajectory files in [Where data lives](how-it-works.md#where-data-lives) |
| A coding agent | What was decided, what a command printed, and what was already tried in earlier sessions | [Use it with your agent](with-your-agent.md) |

atif-sql is local and single-user. It isn't a hosted service, a team dashboard, or a live
monitor. It has no server and no accounts, it reads the session files on the machine where it
runs, and it converts a session only when you run `materialize`.

## Where to go next

- [Quick start](quickstart.md) takes you from an install to an answer, with the output of each
  step.
- [What you can do](what-you-can-do.md) lists every task by job, with its command, what it
  costs, and what it needs.
- [Use it with your agent](with-your-agent.md) has the guide to paste into your agent's
  instructions, and one question worked from start to finish.
- [How it works](how-it-works.md) follows a session file to an answer and shows where each layer
  lives on disk.
- The [CLI reference](../../docs/reference/cli.md) has every command's flags and exit codes.

:::agent

**For an agent.** Start at [For agents](agents.md), which has the commands in the order you run
them, the rules for answering from the log, and what each exit code means for your next move.
Prefer `atif-sql schema` and `atif-sql examples` to anything on this site: both are generated from
the catalog, so they are right and a page can be stale.

:::

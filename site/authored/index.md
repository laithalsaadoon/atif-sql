---
title: What atif-sql is
description: atif-sql turns the session files Claude Code and Codex write into one history you can search and query on your own machine.
sidebar:
  order: -7
---

**atif-sql turns the session files your coding agents write into one history you can search and
query on your own machine.** It reads Claude Code sessions and Codex CLI rollouts (the session
files Codex writes), converts each one to the
[Agent Trajectory Interchange Format](https://github.com/harbor-framework/harbor/blob/main/rfcs/0001-trajectory-format.md)
(ATIF), keeps the converted sessions on disk, and answers questions through DuckDB views. ATIF
is a JSON format specified by Harbor, an open source project. In it, a trajectory is the ordered
record of one agent session: every message, tool call, tool result, and token count. You or your
agent then ask that history questions in SQL, by keyword, by meaning, or by reading a passage
word for word.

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

GENERATED-README-SECTION who-it-is-for

## Where to go next

- [Quick start](quickstart.md) takes you from an install to an answer, with the output of each
  step.
- [What you can do](what-you-can-do.md) lists each task, the command for it, and what comes back.
- [Use it with your agent](with-your-agent.md) has the guide to paste into your agent's
  instructions, and one question worked from start to finish.
- [How it works](how-it-works.md) follows a session file to an answer and shows where each layer
  lives on disk.
- The [CLI reference](../../docs/reference/cli.md) has every command's flags and exit codes.

:::agent

**For an agent.** Start at [For agents](agents.md), which names which surface to fetch for which
question and what not to assume about the corpus. Prefer `atif-sql schema` and
`atif-sql examples` to anything on this site: both are generated from the catalog, so they are right
and a page can be stale.

:::

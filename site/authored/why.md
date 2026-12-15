---
title: Why it exists
description: Why atif-sql keeps agent sessions after their source files are gone and makes them searchable, one outside test of the same idea with its limits, and what the tool leaves to you.
sidebar:
  order: -6
---

Your agent sessions hold what you asked for, what the agent tried, what failed, and what you
decided along the way. As files on disk, that record is hard to search, and Claude Code deletes
its files after 30 days by default. atif-sql keeps the record on your machine and gives your
agent commands to search it and read it word for word. You can run the same commands yourself.

## Session files are hard to use

Claude Code and Codex each write their own format. Claude Code's files don't last: it deletes
terminal session transcripts older than 30 days by default
([settings reference](https://code.claude.com/docs/en/settings-reference#cleanupperioddays)).
Each file is nested JSON, one record per line, so finding the command that fixed a test last
week means knowing which file to open.

## The bet: keep the record and search it later

A summary is written before anyone knows the next question. Its author, a person or a model,
keeps what seems likely to matter and drops the rest. When a later question needs a dropped
detail, only the record can answer.

atif-sql bets that the most useful memory of past agent work is the record itself, kept
searchable and read by the agent when it has a question. The bet has a condition: it pays off
more as models get better at searching, because the tool keeps the record and offers plain
search commands, and the model does the rest.

Rich Sutton's 2019 essay
[The Bitter Lesson](http://www.incompleteideas.net/IncIdeas/BitterLesson.html) states the
general form: "general methods that leverage computation are ultimately the most effective," and
the two it names are "search and learning." Sutton's search is computation, such as the deep
game-tree search that won at chess, and this page's search is looking things up in a log. Reading
the essay as advice about agent memory is an interpretation, and the post in the next section
makes the same one.

## One outside test, and its limits

In December 2026, Hatchery published
[The bitter lesson for agent memory](https://hatchery.build/blog/the-bitter-lesson-for-agent-memory).
Their agent had no step that extracts or consolidates memories. It searched its own log in one of
two forms. Over one long history it had three tools: describe the log, full-text search, and
read-only SQL. Across sessions it had four: list sessions, full-text search, read a stretch of
turns verbatim, and read-only SQL. Hatchery reported these results:

- Of five benchmarks, the setup led on three, two with the three-tool form and one with the
  four-tool form. On a fourth, the four-tool form came within two points of the leader, which
  also searches raw transcripts. On the fifth, "raw logs alone roughly double the stateless
  baseline on frontier models."
- A stronger model helped most at the largest histories. On one benchmark, the gap between the
  smallest and the largest model was 6.4 points at 100,000 tokens, 4.9 at 500,000, 9.9 at
  1 million, and 13.8 at 10 million, where the largest model scored 67.0%.
- A wiki written between tasks, tried on one benchmark, helped small and mid-tier models, on one
  of them by four times what the logs alone added. It made no measurable difference on the
  strongest models.

Their explanation is that compressing events into a memory store ahead of time loses information
"by trying to guess future queries," while search over the log "defers compression until query
time."

The numbers are Hatchery's own, from a company blog post. Two of the scores it compares against
are self-reported by those systems, one of its three leads is 1.7 points, and its prompts for one
benchmark were tuned on 20 of that benchmark's questions. atif-sql has not been run on those
benchmarks, and the post lists no coding sessions among the histories. The post also notes that
searching at question time costs inference inside the turn.

## What the tool gives you

**The log.** `atif-sql materialize` converts each session to an ATIF trajectory and stores a
compressed, byte-for-byte copy of every source file beside it. A loss report counts the records
converted, captured, and dropped. The corpus never deletes a session, so the history outlasts
the source files. The commands below read the converted form. A dropped record's content stays
only in the copy, which no command searches.

**The commands that search it.** This table sets Hatchery's four session tools beside the nearest
atif-sql command.

| To | Hatchery's session tool | atif-sql command |
| --- | --- | --- |
| List past sessions | `sessions_list` | [`atif-sql sessions`](reference/cli.md#sessions) |
| Rank the passages about a topic | `sessions_search` | [`atif-sql search`](reference/cli.md#search) |
| Find where exact words came up | `sessions_search` | [`atif-sql find`](reference/cli.md#find) |
| Find by meaning | No counterpart | [`atif-sql search --mode dense`](reference/cli.md#search), and `--mode hybrid` to fuse it with the ranking by words |
| Read a passage word for word | `sessions_read` | [`atif-sql read`](reference/cli.md#read) |
| Ask anything else in SQL | `sessions_query` | [`atif-sql query`](reference/cli.md#query) |

The names line up, and `atif-sql describe` is the counterpart of the three-tool form's
`describe`. The results in the last section don't carry over on that basis, for three reasons:

- Hatchery's search is ranked full-text search over every past session, and it is the nearest
  tool to two atif-sql commands, which is why the table names it twice. `search` is ranked
  full-text search too. It ranks by BM25 over an index of passages, stems words, and calls no
  model. It is a different search all the same. It indexes the start and end of a long tool
  result and not its middle, it has no phrase or fuzzy matching, and nobody has run it on
  Hatchery's tasks. `find` matches words as typed, as a full-text search can, and it is a scan
  with no index and no relevance model. A hit is a message, a tool argument, or
  a tool result that holds every term, unless you pass `--any`. It looks back 30 days unless you
  pass `--since`, and `--since all` searches the whole history. Hits come newest first.
- Hatchery's log is the agent's own event log, which the post calls lossless. The atif-sql
  commands read a conversion that drops some records.
- Hatchery's agent had its tools built in. atif-sql is a CLI that your agent runs after you give
  it a short guide, which `atif-sql guide` prints.

Each of these commands is free and local, `search` in its default mode included. In its
`hybrid` and `dense` modes `search` is free with
the local embedding provider, and with a hosted provider it costs one query embedding, after
a paid `atif-sql embed`. What your agent reads from any of them goes to its model provider as
part of its conversation. [What you can do](what-you-can-do.md) lists every command with what
it costs.

**Derived views that point back.** What atif-sql derives from the log names the steps it came
from:

- Every `find` and `search` hit carries a step reference that `read` opens.
- `analyze --narrate` writes an account of each stretch of a session and a story per session.
  Each row names the first and last step it covers.
- `analyze --narrate --review` stores a finding only when every quote in it is found in the step
  it cites. That proves the quote is there and leaves open whether it supports the finding.
- Tool counts and cost estimates are computed from the same steps with no model.

`analyze` calls paid models on the host you select, Amazon Bedrock by default, and spends
only with `--no-dry-run`.

## One question, answered from the record

Suppose you ask what you said about the connect timeout, and whether a later session changed
it. In the three sessions the [quick start](quickstart.md) walks through step by step, an agent
finds the passage, reads it, and checks for later changes:

```bash
atif-sql find 'connect timeout' --since 14d -k 3   # three hits, all in one session
atif-sql read 3f6c --from 3                        # steps 3 to 9 of that session, word for word
atif-sql find 'timeout' --since 2026-12-09         # later sessions: no hits
```

Step 8 is one of your turns, and it reads: "Good. Keep the timeout at 5 seconds, do not raise
it." A summary of that session would likely record the fix, a wrong port in the test settings.
It holds your sentence about the timeout only if its author guessed that someone would ask.
[Use it with your agent](with-your-agent.md) walks through the full exchange.

## What it leaves to you

- It never writes to your agent's instruction or memory files, and it doesn't decide what the
  agent should remember. Those can sit on top of it and cite step references, so each note can
  be checked against its passage. A reference names step numbers, and a later converter version
  can number a session's steps differently, so check an old note's quote when you reopen it.
- No model summarizes or labels a session unless you run the paid `analyze` or schedule it.
- It is local and single-user. It has no server and no accounts.
- It converts a session only when you run `materialize`, so a file deleted before then is lost.
  It skips a session written to in the last five minutes, so the latest turns of your agent's
  current session are not in the history yet.

The post goes on to propose, without testing, three layers: a hot cache, an index of pointers
into the log, and the lossless log. In that picture, atif-sql is the log and pointers into it, lossless
only in the copy that no command searches. The cache is yours to keep.

Next, [What you can do](what-you-can-do.md) lists each task and its command. If you have not
installed atif-sql yet, start with the [quick start](quickstart.md). [For agents](agents.md) has
the rules for answering from the log.

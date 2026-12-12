# atif-sql

[![CI](https://github.com/laithalsaadoon/atif-sql/actions/workflows/check.yml/badge.svg?branch=main)](https://github.com/laithalsaadoon/atif-sql/actions/workflows/check.yml)
[![security](https://github.com/laithalsaadoon/atif-sql/actions/workflows/security.yml/badge.svg?branch=main)](https://github.com/laithalsaadoon/atif-sql/actions/workflows/security.yml)
[![CodeQL](https://github.com/laithalsaadoon/atif-sql/actions/workflows/codeql.yml/badge.svg?branch=main)](https://github.com/laithalsaadoon/atif-sql/actions/workflows/codeql.yml)
[![Scorecard](https://github.com/laithalsaadoon/atif-sql/actions/workflows/scorecard.yml/badge.svg?branch=main)](https://github.com/laithalsaadoon/atif-sql/actions/workflows/scorecard.yml)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/laithalsaadoon/atif-sql/badge)](https://scorecard.dev/viewer/?uri=github.com/laithalsaadoon/atif-sql)
![Python 3.13+](https://img.shields.io/badge/python-3.13%2B-blue.svg)
[![License Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)

**atif-sql turns the session files your coding agents write into one history you can search and
query on your own machine.** It reads Claude Code sessions and Codex CLI rollouts (the session
files Codex writes), converts each one to the
[Agent Trajectory Interchange Format](https://github.com/harbor-framework/harbor/blob/main/rfcs/0001-trajectory-format.md)
(ATIF), keeps the converted sessions on disk, and answers questions through DuckDB views. ATIF
is a JSON format specified by Harbor, an open source project. In it, a trajectory is the ordered
record of one agent session: every message, tool call, tool result, and token count. You or your
agent then ask that history questions in SQL, by keyword, by meaning, or by reading a passage
word for word.

- [Quick start](#quick-start)
  - [Codex sessions](#codex-sessions)
  - [What costs money](#what-costs-money)
  - [Search by meaning](#search-by-meaning)
- [Why atif-sql](#why-atif-sql)
- [Who it is for](#who-it-is-for)
- [Use it with your agent](#use-it-with-your-agent)
  - [Give your agent the guide](#give-your-agent-the-guide)
  - [The commands your agent runs](#the-commands-your-agent-runs)
  - [Questions to ask](#questions-to-ask)
  - [One question, end to end](#one-question-end-to-end)
- [What you can do](#what-you-can-do)
- [Architecture](#architecture)
  - [From session file to answer](#from-session-file-to-answer)
  - [Where data lives](#where-data-lives)
  - [Packages](#packages)
  - [What is deterministic and what calls a model](#what-is-deterministic-and-what-calls-a-model)
  - [Staying in step with upstream formats](#staying-in-step-with-upstream-formats)
- [Contributing](#contributing)
- [Security](#security)
- [License](#license)

## Quick start

You need Python 3.13 or newer, [uv](https://docs.astral.sh/uv/getting-started/installation/), and
at least one Claude Code or Codex session on the machine.

> [!TIP]
> Each of the seven steps here is free, and your sessions stay on your machine. No step calls a
> model or needs a credential. The three commands that can spend money are listed in
> [What costs money](#what-costs-money).

1. Install the CLI.

   ```bash
   uv tool install atif-sql
   ```

   To try a command without installing anything, run `uvx atif-sql schema`.

2. Convert your sessions. This reads `~/.claude/projects` and writes each session, converted to
   ATIF, into a corpus: a directory of converted sessions under `~/.atif-sql/corpus/`, one per
   agent, that outlives the source files. It never changes a source file. Run it again at any
   time and it converts only what changed. `materialized` counts the sessions converted, and a
   session written to in the last five minutes counts as `skipped-live` and converts on a later
   run.
   The [CLI reference](docs/reference/cli.md#materialize) explains the other counters. If you
   use only Codex, add `--agent codex` to this command and to every later one in this list
   except `lake rebuild` (see [Codex sessions](#codex-sessions)).

   ```bash
   atif-sql materialize
   ```

   ```text
   materialized: 3  up-to-date: 0  skipped-live: 0  failed: 0  empty: 0  removed: 0  retained: 0  from-archive: 0  unreadable: 0  rejected: 0
   ```

3. Build the lake: a set of DuckDB tables that holds every converted session, so each question
   reads one store. You do this once, and later `materialize` runs keep it current. Without a
   lake the later steps still work, but they parse every session file on each run.
   The first run downloads DuckDB's `ducklake` extension. `projects-cd23c3e6` is the name of the
   Claude Code corpus in this example, and yours ends in a different suffix.

   ```bash
   atif-sql lake rebuild
   ```

   ```text
   loaded projects-cd23c3e6 (claude-code): 3 sessions
   ```

4. Ask what happened. Each line is one session, newest first, with the first thing you typed.
   A step is one turn of the session: a message from you, or one from the agent with its tool
   calls and their results. `kind` is `interactive` for a conversation, `one_shot_job` for a
   session with at most one turn from a person, and `turn_audit` for an automated review of
   another session. `cost_usd` is an estimate of what the session's model calls cost, priced
   from its token counts. `story` is empty unless you have run the paid `analyze --narrate`.

   ```bash
   atif-sql sessions --since 7d
   ```

   ```text
   started_at          | kind         | steps | cost_usd | session_id                           | first_ask                                                                | story
   --------------------+--------------+-------+----------+--------------------------------------+--------------------------------------------------------------------------+------
   2026-12-09 14:54:12 | one_shot_job | 5     | 0.0505   | 8b2e4d17-6a3f-4c59-9e08-1f7c3a64b002 | Add a retry with backoff to the payments client, three attempts at most. | ∅
   2026-12-08 17:54:12 | interactive  | 9     | 0.0866   | 3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001 | The checkout test fails with a connect timeout. Find out why and fix it. | ∅
   2026-12-06 18:54:12 | one_shot_job | 3     | 0.0216   | c41d9e03-2b7a-4f86-a5d2-7e9b0c18b003 | Why did the nightly build take 40 minutes? Check the cache key.          | ∅
   (3 rows)
   ```

5. Find a moment by its words. `find` searches messages, tool arguments, and tool results, and
   looks back 30 days unless you pass `--since`. Each
   hit shows its time, where it matched, who wrote the step, the session's kind, how many of
   your terms it holds, and a reference of the form `atif://<corpus>/<session>#<from>-<to>`,
   which names a range of steps. The line under it is a snippet with the first match marked.
   Hits that hold more terms come first, then newer ones.

   ```bash
   atif-sql find 'connect timeout'
   ```

   ```text
   2026-12-08T17:54:30.000Z  results  agent  interactive  terms 2  atif://projects-cd23c3e6/3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001#3-3
       [payments] base_url = "https://payments.test:8443" >>>connect<<<_timeout_s = 5
   2026-12-08T17:54:19.000Z  results  agent  interactive  terms 2  atif://projects-cd23c3e6/3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001#2-2
       E httpx.>>>Connect<<<Timeout: connect timeout after 5.0s (payments.test:8443) 1 failed in 5.31s [stdout] E h...
   2026-12-08T17:54:12.000Z  message  user  interactive  terms 2  atif://projects-cd23c3e6/3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001#1-1
       The checkout test fails with a >>>connect<<< timeout. Find out why and fix it.
   (3 hits; turn_audit sessions left out: --kind all searches them too)
   ```

6. Read a hit word for word. Pass `read` the reference from a line of your own `find` output.
   The second hit here is the failing test.

   ```bash
   atif-sql read 'atif://projects-cd23c3e6/3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001#2-2'
   ```

   ```text
   # atif://projects-cd23c3e6/3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001#2-2
   # steps 2-2 of 1-9 | more before: --to 1 | more after: --from 3
   [step 2]
   [agent 2026-12-08T17:54:19.000Z] Running the failing test first.
   [tool_use:Bash 2026-12-08T17:54:19.000Z] {"command":"pytest tests/test_checkout.py -q","description":"pytest"}
   [tool_result toolu_02 2026-12-08T17:54:19.000Z error] E   httpx.ConnectTimeout: connect timeout after 5.0s (payments.test:8443)
   1 failed in 5.31s

   [error] tool reported failure
   # steps 2-2 of 1-9 | more before: --to 1 | more after: --from 3
   ```

7. Ask anything else in SQL. This query ranks tools by calls over the last 30 days.
   `atif-sql schema` lists every view and macro, and `atif-sql examples` prints queries that
   the project's tests run, ready to copy.

   ```bash
   atif-sql query 'SELECT * FROM tool_rank(30) LIMIT 5'
   ```

   ```text
   tool_name | n
   ----------+--
   Bash      | 5
   Read      | 2
   Edit      | 2
   (3 rows)
   ```

The output shown here comes from a small synthetic set of sessions, trimmed where it's long.
On a terminal the commands print tables and text, and on a pipe they print JSON. Until you have
run `embed`, `query` also prints one warning that no embeddings store exists, and the query
still runs.

<details>
<summary>Supported platforms</summary>

One package carries every command. On Python 3.13,
every dependency with native code has a prebuilt wheel for manylinux (x86_64 and aarch64),
macOS arm64, and Windows x86_64. Alpine and other musl targets aren't supported.

</details>

### Codex sessions

Codex rollouts convert into a corpus of their own and load into the same lake. `--agent codex`
points a command at that corpus, and `--all-corpora` reads both.

```bash
atif-sql materialize --agent codex
atif-sql sessions --agent codex --since 7d
atif-sql query --all-corpora 'SELECT agent, count(*) AS sessions FROM sessions GROUP BY agent'
```

```text
agent       | sessions
------------+---------
codex       | 1
claude-code | 3
(2 rows)
```

`materialize --agent codex` reads `$CODEX_HOME/sessions` (`~/.codex/sessions` by default). Codex
can also store an old rollout zstd-compressed, as `rollout-*.jsonl.zst`. Reading that form needs
an atif-sql newer than 0.9.0, and `atif-sql --version` prints yours.

### What costs money

> [!IMPORTANT]
> Three commands can call a paid model on Amazon Bedrock. They use the AWS credentials in your
> environment, and your account needs access to the models, which the dry-run plans name. Every
> other command is free and calls no model. The schedule that `atif-sql cron install` prints
> runs the paid commands too.

| Command | What it calls | When it spends |
| --- | --- | --- |
| `atif-sql analyze` | Language models on Bedrock (OpenAI's GPT-6 models by default, Claude 5.5 with `ATIF_SQL_LLM_FAMILY=anthropic`) | Never by default: it's a dry run that prints the plan and an estimate. `--no-dry-run` spends, capped by default at 50 sessions per analysis stage and 25 USD per run. |
| `atif-sql embed` | Cohere Embed v4 on Bedrock, for the steps it embeds | Only with a scope: it refuses to run without `--limit N` or `--all`. `--dry-run` previews the plan at no cost. |
| `atif-sql search` | Cohere Embed v4 on Bedrock, for the query text | On each successful call, for one query embedding. |

> [!WARNING]
> `analyze` and `embed` send session text to a model on Bedrock. `analyze` sends your turns and
> the agent's, plus each tool call's name and the first 400 characters of its arguments. A tool
> result goes as its size only, unless you set `ATIF_SQL_SESSION_TEXT_TOOL_RESULT_BODIES=true`
> or add `--narrate` or `--review`, which read result text. `embed` sends step messages, and
> `search` sends the text you type. A secret pasted into a conversation is part of a turn, so it
> is sent too.

### Search by meaning

`find` matches words. `search` finds steps that mean something similar, after `embed` has turned
step messages into vectors. The first real `embed` run also downloads DuckDB's `lance`
extension, which stores the vectors.

```bash
atif-sql embed --limit 100 --dry-run     # free: the plan, the provider, the model, and the store
atif-sql embed --limit 100               # costs money on Bedrock: embeds up to 100 steps that have no vector yet
atif-sql search 'wrong port in the test configuration' -k 2    # costs one query embedding: the 2 nearest steps
```

Each hit carries the step's opening text, `sim` (cosine similarity, higher is closer), and a
`ref` that `read` opens. This output came from the local provider, which the collapsed block
after it describes and which prints the same columns as the Bedrock one.

```text
uuid     | session_id                           | snippet                                                                                                                  | sim                | step_id | ts                       | source | kind        | ref
---------+--------------------------------------+--------------------------------------------------------------------------------------------------------------------------+--------------------+---------+--------------------------+--------+-------------+------------------------------------------------------------------
3f6c-a-7 | 3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001 | Fixed. The settings pointed at port 8443 and the test stub listens on 9443, so the client never connected. I changed th… | 0.8447733521461487 | 7       | 2026-12-08T17:55:14.000Z | agent  | interactive | atif://projects-cd23c3e6/3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001#7-7
3f6c-a-4 | 3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001 | The settings point at port 8443. Checking which port the test stub listens on.                                           | 0.8417955636978149 | 4       | 2026-12-08T17:54:41.000Z | agent  | interactive | atif://projects-cd23c3e6/3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001#4-4
(2 rows)
```

<details>
<summary>Search without sending text off the machine, at no cost</summary>

Set `ATIF_SQL_EMBED_PROVIDER=gemma` and `embed` and `search` use Google's
[EmbeddingGemma 2](https://huggingface.co/google/embeddinggemma-2) on this machine. Step text and
queries stay local, and nothing bills an AWS account.

```bash
uv tool install 'atif-sql[local]' --torch-backend cpu
export ATIF_SQL_EMBED_PROVIDER=gemma
atif-sql embed --limit 200 --dry-run   # the plan names the provider, model, width, and store
atif-sql embed --limit 200             # downloads the model on first use, then embeds
atif-sql search 'wrong port in the test configuration'
```

- It needs the one optional extra, `local`. On Linux, `--torch-backend cpu` installs PyTorch's
  CPU build in place of the CUDA build and its NVIDIA libraries.
- The first run downloads about 1.5 GB into the Hugging Face cache. Later runs read it from
  there, and `HF_HUB_OFFLINE=1` keeps them off the network.
- Each provider keeps its own store. Gemma writes `embeddings_lance_gemma` beside Cohere's
  `embeddings_lance`, so the two vector spaces never mix, and `search` reads the store of the
  provider selected when it runs.
- The width is 768 by default. `ATIF_SQL_OUTPUT_DIMENSION` takes 512, 256, or 128 for a smaller
  store at some cost in ranking quality, and a store keeps the width it was written at.

</details>

## Why atif-sql

Your agent sessions hold what you asked for, what the agent tried, what failed, and what it cost.
As files on disk, that record is hard to use:

- **Each agent writes its own format.** Claude Code writes one JSONL file per session under
  `~/.claude/projects`, and Codex writes rollouts under `~/.codex/sessions`. The two share no
  schema, and both change from release to release.
- **The files don't last.** Old session files get deleted (Claude Code removes them after 30
  days unless you change its cleanup setting), and their history goes with them.
- **Nothing searches them.** A session is nested JSON, one record per line. Finding the command
  that fixed a test last week means knowing which file to open.

atif-sql keeps that record as one log. Every session, from either agent, becomes an ATIF
trajectory in the corpus, where it stays after the source file is gone. The lake puts all of
them behind the same views: sessions, steps, tool calls, and costs. All of that runs on your
machine, calls no model, and costs nothing.

The corpus keeps every byte, and it counts what conversion leaves out. Beside each trajectory
sits a compressed, byte-for-byte copy of every source file. The trajectory holds less than the
file does. Records of what you and the agent said and did are converted to steps. Some others,
such as API errors and the output of hooks, are captured as session events. The rest are dropped
from the trajectory, though never from the copy. Each session's `loss_report.json` counts the
records converted, captured, and dropped, and names each known gap, such as the branches of a
conversation you rewound being flattened into one timeline.

## Who it is for

| You are | You want to know | Start with |
| --- | --- | --- |
| A developer who works with a coding agent | What you asked for last week, what the agent ran, and what came back | Steps 4 to 6 of the [quick start](#quick-start) |
| A lead who reviews how agents are used | What sessions cost, which tools they lean on, and where people had to correct the agent | The cost and tool rows of [What you can do](#what-you-can-do), and its friction row once paid analysis has run |
| A builder of agents or evaluations | Real sessions in a standard format, checked by ATIF's validator, each with a count of what conversion dropped | The `convert` row of [What you can do](#what-you-can-do), and the trajectory files in [Where data lives](#where-data-lives) |
| A coding agent | What was decided, what a command printed, and what was already tried in earlier sessions | [Use it with your agent](#use-it-with-your-agent) |

atif-sql is local and single-user. It isn't a hosted service, a team dashboard, or a live
monitor. It has no server and no accounts, it reads the session files on the machine where it
runs, and it converts a session only when you run `materialize`.

## Use it with your agent

Your coding agent can run the CLI itself. Install atif-sql where the agent runs, run
`atif-sql materialize` and `atif-sql lake rebuild` once, give the agent the short guide in this
section, and then ask about your past sessions in plain language. The agent finds the passage,
reads it word for word, and answers with a reference you can open.

### Give your agent the guide

Paste this into the instructions file your agent reads at the start of a session: `CLAUDE.md`
for Claude Code, `AGENTS.md` for Codex.

```markdown
## Past sessions (atif-sql)

The `atif-sql` CLI holds the history of past agent sessions on this machine. Use it when a
question is about earlier work: what was asked, what was decided, what a command printed.

- `atif-sql materialize`: bring the history up to date first. Free. A session still being
  written, this one included, is not in it yet.
- `atif-sql sessions --since 7d`: list sessions, newest first, one line each.
- `atif-sql find '<terms>' --since 14d`: find where words, a path, or an error came up. Free.
  `-k N` sets how many hits come back.
- `atif-sql search '<text>'`: find by meaning when the words are unknown. It needs embeddings
  and can cost money, so ask first.
- `atif-sql read '<ref>'`: read a passage word for word. Every `sessions` line and every `find`
  or `search` hit carries a `ref` to pass here.
- Codex sessions are a second corpus. Add `--agent codex` to `sessions`, `find`, `read`, or
  `query` to read it.
- `atif-sql query --max-rows 50 --max-cell-chars 2000 '<sql>'`: anything else. Run
  `atif-sql schema` and `atif-sql examples` before writing SQL.

Rules:

1. Bound every search by date, and widen only when it comes back empty.
2. Before answering, search the days after a hit for the same terms. The latest statement wins.
3. Quote a person only from the `human_turns` view. Other `user` steps are hooks and notices.
4. A snippet or a summary is a pointer. `read` the steps before saying what happened, and cite
   the `ref` that `read` printed.
5. If the log does not hold the answer, say so, with the dates and terms you tried.
6. Ask before running `atif-sql analyze --no-dry-run`, `atif-sql embed`, or `atif-sql search`.
   They can call a paid model.
```

### The commands your agent runs

The agent works with four verbs, and a reference carries it from one to the next.

| Verb | The agent runs | To answer | What comes back |
| --- | --- | --- | --- |
| List | `atif-sql sessions --since 7d` | What happened, and when? | One entry per session: id, start, kind, steps, cost, the first thing a person typed, and a `ref`. Pages of 50. |
| Find | `atif-sql find '<terms>'` by words, or `atif-sql search '<text>'` by meaning | Where did this come up? | `find` returns ranked snippets from messages, tool arguments, and tool results, from the last 30 days and 20 at a time unless told otherwise, with no model call. `search` returns step messages ranked by meaning; it needs `embed` to have run and costs one query embedding on Bedrock. Every hit has a `ref`. |
| Read | `atif-sql read '<ref>'` | What exactly was said and run there? | The steps in order, word for word. Each step has its tool calls and tool results. At most 60 steps and 32,000 characters a call, with what was cut and how to continue. |
| Query | `atif-sql query '<sql>'` | Anything the others don't answer | Rows from the views: counts, joins, costs, and the analysis tables. |

The hop is the same everywhere. A `ref` is a step reference of the form
`atif://<corpus>/<session>#<from>-<to>`, and `read` takes one in place of a session id, so going
from a hit to the passage is one call with nothing retyped. `read <session> --around <step>`
shows the steps on each side of a hit.

For SQL, three commands orient the agent. `atif-sql schema` lists every view with its columns
and every macro with its signature, without opening the corpus. `atif-sql examples` prints
tested queries to copy. `atif-sql describe <view>` shows one view's row count, time range, and
two sample rows.

> [!TIP]
> Output is a table on a terminal and JSON on a pipe, so an agent gets JSON without asking. The
> JSON carries fields the table leaves out, such as each session's `ref`.
> `sessions`, `find`, `search`, and `read` cap what they print and say what they cut. `query`
> returns whatever the SQL returns, so an agent that doesn't know the size of an answer adds
> `--max-rows 50 --max-cell-chars 2000`, or you set `ATIF_SQL_QUERY_MAX_ROWS` and
> `ATIF_SQL_QUERY_MAX_CELL_CHARS` once. A result that was cut comes back as an object that leads
> with `"truncated": true`, never as a bare array.

### Questions to ask

With the guide in place, ask your agent in your own words:

```text
What did I work on this week? One line per session, with what each one cost.
Where did the connect timeout come up, how was it fixed, and what did I say about it?
Did a later session change that decision?
Which session cost the most in the last 30 days, and what was it doing?
Which tools did you call most this month?
What did Codex change in this repository last week?
Find the session about dependency caching. I don't remember the words I used.
```

The last question needs `search`, because it's about meaning and not words, and `search` needs
`embed` to have run ([Search by meaning](#search-by-meaning)). The others are free.

### One question, end to end

Take the second question in that list. An agent with the guide answers it in four moves, the
second of them two commands:

```bash
# 1. Where did the words come up? Bounded by date, at most 3 hits, free.
atif-sql find 'connect timeout' --since 14d -k 3
# 2. Read the failing step word for word, then read on from the step after it.
atif-sql read 'atif://projects-cd23c3e6/3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001#2-2'
atif-sql read 3f6c --from 3
# 3. What did the person say? Only human_turns holds a person's words.
atif-sql query --max-rows 50 --max-cell-chars 2000 \
  "SELECT step_id, message FROM human_turns WHERE session_id = '3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001' ORDER BY step_id"
# 4. Did a later session change it?
atif-sql find 'timeout' --since 2026-12-09
```

<details>
<summary>What each command returned</summary>

`find` returns its own settings under `query` and the matches under `hits`. This is one hit of
three:

```json
{
  "session_id": "3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001",
  "step_id": 2,
  "ts": "2026-12-08T17:54:19.000Z",
  "source": "agent",
  "matched_in": "results",
  "tool_name": null,
  "terms_matched": 2,
  "kind": "interactive",
  "snippet": "E httpx.>>>Connect<<<Timeout: connect timeout after 5.0s (payments.test:8443) 1 failed in 5.31s [stdout] E h...",
  "ref": "atif://projects-cd23c3e6/3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001#2-2"
}
```

`read` on that reference returns the step, with what a later call needs to continue. This is
its output with some fields left out:

```json
{
  "ref": "atif://projects-cd23c3e6/3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001#2-2",
  "more_before": true,
  "more_after": true,
  "prev_to": 1,
  "next_from": 3,
  "truncated": false,
  "steps": [
    {
      "step_id": 2,
      "source": "agent",
      "message": "Running the failing test first.",
      "tool_calls": [
        {
          "tool_use_id": "toolu_02",
          "name": "Bash",
          "arguments": "{\"command\":\"pytest tests/test_checkout.py -q\",\"description\":\"pytest\"}"
        }
      ],
      "tool_results": [
        {
          "tool_use_id": "toolu_02",
          "content": "E   httpx.ConnectTimeout: connect timeout after 5.0s (payments.test:8443)\n1 failed in 5.31s\n\n[stdout]\nE   httpx.ConnectTimeout: connect timeout after 5.0s (payments.test:8443)\n1 failed in 5.31s\n\n[error] tool reported failure",
          "is_error": true,
          "stdout_repeat": true
        }
      ]
    }
  ]
}
```

`content` is the text as stored, and it holds this Bash result twice. Claude Code records a
Bash result both as the result and as a structured copy of the command's output, and the copy
follows the result as a `[stdout]` block. `stdout_repeat` says so. A terminal gets the text
format, which prints such a result once.

`read 3f6c --from 3` returns steps 3 to 9, the rest of the session. `3f6c` is a prefix of the
session id that no other session shares. These are steps 4 to 6 as a terminal prints them:

```text
[step 4]
[agent 2026-12-08T17:54:41.000Z] The settings point at port 8443. Checking which port the test stub listens on.
[tool_use:Bash 2026-12-08T17:54:41.000Z] {"command":"grep -rn 'PaymentsStub(' tests/","description":"grep"}
[tool_result toolu_04 2026-12-08T17:54:41.000Z] tests/conftest.py:12:    stub = PaymentsStub(port=9443)
[step 5]
[tool_use:Edit 2026-12-08T17:54:52.000Z] {"file_path":"/home/dev/shop-api/config/settings.toml","old_string":"payments.test:8443","new_string":"payments.test:9443"}
[tool_result toolu_05 2026-12-08T17:54:52.000Z] The file config/settings.toml has been updated.
[step 6]
[tool_use:Bash 2026-12-08T17:55:03.000Z] {"command":"pytest tests/test_checkout.py -q","description":"pytest"}
[tool_result toolu_06 2026-12-08T17:55:03.000Z] 1 passed in 0.42s
```

`query` returns the person's two turns, whole, because the result fit under the caps:

```json
[{"step_id": 1, "message": "The checkout test fails with a connect timeout. Find out why and fix it."}, {"step_id": 8, "message": "Good. Keep the timeout at 5 seconds, do not raise it."}]
```

The last `find` returns `"hits": []`: no later session mentions the timeout.

</details>

From those steps the agent can answer with its sources. The test failed with
`httpx.ConnectTimeout` because the settings pointed at port 8443 while the test stub listened on
9443 (steps 2 to 4). The agent changed the port and the test passed (steps 5 and 6). The person
then said to keep the timeout at 5 seconds (step 8), and no later session changed that.

The reasoning behind each rule in the guide is on the
[For agents](https://laithalsaadoon.github.io/atif-sql/agents/) page of the documentation and in
the "Agent query workflow" section of this repository's
[AGENTS.md](AGENTS.md#agent-query-workflow).

## What you can do

Start with the question you want to answer or the work you want to keep. Each command links
to its flags and exit codes in [the CLI reference](docs/reference/cli.md).

Analysis, embedding, and semantic search use Amazon Bedrock. `analyze` previews by default;
`embed` needs `--dry-run` to preview an explicit scope; `search` charges for a query embedding
on each successful call. Rows marked **costs money** describe paid execution; embedding and
search on this machine are free.

| Task | Command | Outcome |
| --- | --- | --- |
| Keep a history of your Claude Code work | [`atif-sql materialize`](docs/reference/cli.md#materialize) | Saves quiet sessions for later queries and keeps them when source transcripts disappear. Re-runs update changed sessions and those with an older converter generation. |
| Bring your Codex work into the same analysis workflow | [`atif-sql materialize --agent codex`](docs/reference/cli.md#materialize) | Saves Codex rollouts in a separate corpus with the same query surface as Claude Code. |
| Inspect or share one conversation as ATIF | [`atif-sql convert <session.jsonl>`](docs/reference/cli.md#convert) | Prints its trajectory and loss report. Add `--trajectory-out` to save the trajectory and adjacent `edges.jsonl` file. |
| Know whether your recent work is included | [`atif-sql status`](docs/reference/cli.md#status) | Shows corpus freshness, session counts, and what another `materialize` pass would update, without changing data. |
| Query a large history without rereading every transcript | [`atif-sql lake rebuild`](docs/reference/cli.md#lake-rebuild) | Builds the shared DuckLake query store. Later `materialize` passes keep it current. |
| Check that query results match your saved conversations | [`atif-sql lake verify`](docs/reference/cli.md#lake-verify) | Compares stored rows with session artifacts and exits 65 if they differ. |
| Diagnose missing or stale query data | [`atif-sql lake status`](docs/reference/cli.md#lake-status) | Shows whether the lake exists, is current, and contains the expected corpora, plus its last write. |
| Recover disk space from query storage | [`atif-sql lake compact`](docs/reference/cli.md#lake-compact) | Merges small files, expires old snapshots, and removes unreferenced files while keeping current rows. |
| Find the fields you need to answer a question | [`atif-sql schema`](docs/reference/cli.md#schema) | Lists columns and macro signatures, tagged by required data: `core`, `analytics`, or `vss`. No corpus needed. |
| Start with a query that already works | [`atif-sql examples`](docs/reference/cli.md#examples) | Gives tested queries to copy or adapt. Filters select the required data and query type. |
| See what a view holds before you query it | [`atif-sql describe <view>`](docs/reference/cli.md#describe) | Shows its columns and types, row count, time range, and two sample rows with long cells clipped to 200 characters. Free. Needs a materialized corpus. |
| Find the session you worked in when you remember roughly when | [`atif-sql sessions --since 7d`](docs/reference/cli.md#sessions) | Lists sessions newest first, one line each: id, start, kind, steps, cost, the first thing you typed, the story's first sentence where `analyze --narrate` has run, and a reference `read` opens. Free. Pages of 50 with a cursor; `--until`, `--kind`, and `--cwd` narrow it. Automated audit sessions are left out unless `--kind all`, and working out the kinds takes seconds on a large corpus. Needs a materialized corpus. |
| Answer your own question about past sessions | [`atif-sql query '<sql>'`](docs/reference/cli.md#query) | Returns a table to read or JSON to pipe into another tool, through a read-only sandboxed connection. |
| Keep a large result from flooding an agent's context | [`atif-sql query --max-rows 50 --max-cell-chars 2000 '<sql>'`](docs/reference/cli.md#query) | Stops after 50 rows and clips the middle of long cells, at no cost beyond the query. A cut result says so on stdout: an object with `truncated` in place of the JSON array. Set `ATIF_SQL_QUERY_MAX_ROWS` and `ATIF_SQL_QUERY_MAX_CELL_CHARS` to cap every call. |
| Compare work across Claude Code and Codex | [`atif-sql query --all-corpora 'SELECT agent, count(*) FROM sessions GROUP BY agent'`](docs/reference/cli.md#query) | Counts sessions by agent across all corpora in the lake. Other queries can use `sessions.corpus` to identify each source. Needs the lake. |
| See which tools your agents rely on most | [`atif-sql query 'SELECT * FROM tool_rank(30) LIMIT 10'`](docs/reference/cli.md#query) | Ranks tool use by call count over the last 30 days. |
| Estimate the cost of a session | [`atif-sql query 'SELECT * FROM cost_estimate((SELECT session_id FROM sessions LIMIT 1)) LIMIT 10'`](docs/reference/cli.md#query) | Gives a lower-bound USD estimate and priced/unpriced step counts. Unpriced steps and cache-read charges are excluded. Replace the subquery to choose a session. |
| Find recurring moments when you correct your agents | [`atif-sql query 'SELECT * FROM friction_counts(30) LIMIT 10'`](docs/reference/cli.md#query) | Counts detected friction labels over the last 30 days, after paid analysis has run. |
| Plan a review of agent interactions before paying | [`atif-sql analyze`](docs/reference/cli.md#analyze) | Previews the work and estimated cost. **Costs money** with `--no-dry-run`, which fills the classifications, conflicts, user friction, and perceived errors views. |
| Get a plain-language account of what each session did | [`atif-sql analyze --narrate`](docs/reference/cli.md#analyze) | Previews the added narrate stage and its estimated cost. **Costs money** with `--no-dry-run`, which writes an account of each stretch of a session and a short story per session; `sessions` then shows each story's first sentence. It makes one model call per stretch of every session, so it runs only when asked. |
| Find where your agents fell short of what you asked | [`atif-sql analyze --narrate --review`](docs/reference/cli.md#analyze) | Previews by default. **Costs money** with `--no-dry-run`, which stores findings, each one what the agent should have done beside what it did, with quotes checked against the steps they cite. Needs the session narrated by this run or an earlier one. |
| Find where a command, a path, or an error message came up | [`atif-sql find '<terms>'`](docs/reference/cli.md#find) | Free: no model call and no embeddings. Searches step messages, tool arguments, and tool results from the last 30 days for every term, and returns ranked snippets, each with a reference `read` opens. Automated audit sessions are left out unless `--kind all`. It scans, so it takes seconds on a large corpus and is fastest with the lake. |
| Search one session's whole history for a word | [`atif-sql find --session <id> '<terms>'`](docs/reference/cli.md#find) | Free. Reads that session only: its whole history, whatever its kind. A unique prefix of the id works. |
| Preview how much history to prepare for semantic search | [`atif-sql embed --limit 100 --dry-run`](docs/reference/cli.md#embed) | Previews embedding up to 100 steps. Removing `--dry-run` **costs money** and prepares those steps for search. |
| Find prior work when you remember the topic, not the words | [`atif-sql search '<text>'`](docs/reference/cli.md#search) | **Costs money** for one query embedding. Finds similar steps, each with its session, step number, time, session kind, a snippet, and a reference `read` opens. `--since`, `--until`, and `--kind` narrow the search, with the values `find` and `sessions` take. Needs existing embeddings from `embed`. |
| See what happened around a step you found | [`atif-sql read <session> --around <step>`](docs/reference/cli.md#read) | Prints that stretch of the session in order: each step's message, tool calls, and tool results, word for word. Free, and nothing leaves the machine. Returns at most 60 steps and 32,000 characters unless you raise the caps, and says what it cut and how to continue. A unique id prefix works in place of the session id, and so does the reference `sessions`, `find`, or `search` printed. |
| Search your sessions without sending text off the machine | [`atif-sql embed --limit 200`](docs/reference/cli.md#embed) | With `ATIF_SQL_EMBED_PROVIDER=gemma` and the `local` extra, embeds 200 steps with EmbeddingGemma 2 on this machine, free, into a store of its own; `search` then reads that store. The first run downloads 1.5 GB. |
| Find related work across both agent histories | [`atif-sql search --all-corpora '<text>'`](docs/reference/cli.md#search) | **Costs money.** Searches all corpora's embedding stores and identifies each result's corpus. Needs the lake and existing embeddings. |
| Free space in a corpus from an older version | [`atif-sql corpus slim`](docs/reference/cli.md#corpus-slim) | Previews byte savings. `--no-dry-run` compresses JSON and removes old parquet only after lake verification succeeds. |
| Keep your history refreshed without remembering each run | [`atif-sql cron install --script <refresh-script>`](docs/reference/cli.md#cron-install) | Prints a schedule to review and install manually. The schedule includes paid embedding and analytics. Obtain `scripts/atif-sql-refresh.sh` from a repo checkout; packaged installs need its explicit path. |
| Check whether scheduled refreshes ran | [`atif-sql cron status`](docs/reference/cli.md#cron-status) | Free and read-only. Shows each lane's last completion, skip, and current lock holder from the refresh script's logs, rotated files included. Finds the script from the lane lines in your crontab; pass `--script <refresh-script>` when the lanes aren't in your crontab. |

## Architecture

atif-sql converts once, at the boundary. Each session becomes an ATIF trajectory under an
explicit, tested fidelity policy for what conversion drops. Every view, search, and analysis
reads the converted form, so no SQL view has to re-derive what a session means from raw JSON.

### From session file to answer

```mermaid
flowchart TD
    cc["Claude Code sessions<br/>~/.claude/projects"]
    cx["Codex CLI rollouts<br/>~/.codex/sessions"]
    conv["Converter<br/>one per agent, with a fidelity policy"]

    subgraph corpus["Corpus: one directory per session"]
        traj["ATIF trajectory"]
        arch["Raw source archive"]
        loss["Loss report"]
        side["Edges and session events"]
    end

    lake[("Lake<br/>DuckDB tables over Parquet")]
    views["Views and macros<br/>sessions, steps, tool_calls, human_turns, and more"]
    vec[("Embeddings<br/>Lance store, through DuckDB's lance extension")]
    ana["Analysis pipelines<br/>classify, conflicts, friction, perceived, narrate, review"]
    out[("Analysis tables<br/>Parquet")]
    ask["sessions, find, read, query, describe"]
    sem["search"]

    cc --> conv
    cx --> conv
    conv -->|"materialize, convert"| corpus
    corpus -->|"materialize, lake rebuild"| lake
    lake --> views
    lake -->|embed| vec
    lake -->|analyze| ana
    ana --> out
    vec --> views
    out --> views
    views --> ask
    vec --> sem
```

`materialize` finds session files, skips the ones still being written, converts each changed
session once, and swaps its files into the corpus in one atomic step. Once `lake rebuild` has
created the lake, `materialize` also replaces that session's rows in it. The lake is a DuckLake:
a DuckDB catalog over Parquet files, holding every corpus. The views and macros that `query` exposes are declared in one static catalog,
which is what `schema` prints and what the tested `examples` are derived from.

### Where data lives

Everything is a file under your home directory. `<corpus>` is one agent's corpus directory:
`~/.atif-sql/corpus/codex` for Codex, and `~/.atif-sql/corpus/projects-<suffix>` for Claude
Code.

| Layer | Path | Holds | Written by | Read by |
| --- | --- | --- | --- | --- |
| Session files | `~/.claude/projects`, `~/.codex/sessions` | What the agents wrote | Claude Code, Codex | `materialize`, `convert`, `status` |
| Corpus | `<corpus>/sessions/<id>/` | `trajectory.json.zst` (the ATIF document), `loss_report.json`, `meta.json`, the edges between source records, the session events, and the source archive under `source/` | `materialize` | `lake rebuild`, `lake verify`, `status`, and the query commands when no lake exists |
| Lake | `~/.atif-sql/lake/` | One table per kind of row: sessions, steps, tool calls, tool results, session events, edges, loss reports, and session metadata | `materialize`, `lake rebuild`, `lake compact` | `query`, `sessions`, `find`, `read`, `describe`, `search`, `analyze`, `embed` |
| Embeddings | `<corpus>/embeddings_lance` | One vector per step message | `embed` | `search`, and `query` for its `semantic_search` macro |
| Analysis | `<corpus>/analytics/` | Classifications, conflicts, friction, perceived errors, narrations, stories, and findings | `analyze` | `query`, and `sessions` for the story column |

The corpus is the source of truth, and the lake is rebuilt from it. The corpus never deletes a
session. When a source file disappears, the session stays and its `meta.json` records that the
source is gone. The `removed` counter of a `materialize` report counts sessions newly marked
that way, never sessions deleted. `zstd -dc trajectory.json.zst` prints the plain ATIF document.
`ATIF_SQL_SOURCE_ROOT`, `ATIF_SQL_CORPUS_ROOT`, and `ATIF_SQL_LAKE_ROOT` move the three roots.

### Packages

The directories under `packages/` are internal structure, not separate installs. The one
installable thing is the `atif-sql` CLI, and one wheel carries every package.

| Package | Owns | May import, among these packages |
| --- | --- | --- |
| `atif-converter` | The Claude Code and Codex converters, the ATIF models and validator vendored from Harbor, the fidelity policy behind each loss report, and step pricing from a vendored price table | None |
| `atif-corpus` | Materialization: discovery, watermarks, the five-minute quiet rule, atomic writes, and the source archive | None |
| `atif-duck` | The catalog of DuckDB views and macros, and the lake | None |
| `atif-models` | The model alias registry and the structured-output clients for the language models on Bedrock | None |
| `atif-embed` | The embedding providers, the Lance store written through DuckDB's lance extension, and the embedding backfill | None |
| `atif-analytics` | The pipelines `analyze` runs: classify, conflicts, friction, perceived, narrate, and review | `atif-models` only |
| `atif-cli` | The `atif-sql` command, which wires the others together | All of them |

The layer rule is enforced, not a convention: `import-linter` fails `mise run check` when one of
the first five imports another, or when `atif-analytics` imports anything but `atif-models`.

### What is deterministic and what calls a model

Conversion, the corpus, the lake, and the core views are deterministic. The same session files
give the same rows, and no model is in the path. That includes the facts people ask about most:
which steps a person wrote (`human_turns`), each session's kind, tool use, token counts, and
cost estimates, which come from a price table shipped in the package.

A model is called in three places, each behind its own command: `analyze` for the analysis
tables, `embed` for the vectors, and `search` for one query vector.
[What costs money](#what-costs-money) says what each one spends and sends.

### Staying in step with upstream formats

The session formats and ATIF belong to other projects and change without notice. A development
tool in this repository, `mise run conformance`, checks that the chain still holds end to end.
It records fresh sessions by driving the installed `claude` and `codex` against a local stand-in
for the model endpoint, so no model is called and no credential is needed. It then runs them through
conversion, ATIF validation, the lake, and every view, and reports each point that no longer
holds with the file to fix. A daily workflow runs it against each new upstream release.
[CONFORMING.md](CONFORMING.md) is the runbook.

The [documentation](https://laithalsaadoon.github.io/atif-sql/) goes deeper: the
[system overview](docs/architecture/system-overview.md), the
[data flow of each command](docs/architecture/data-flow.md), and the
[CLI reference](docs/reference/cli.md).

## Contributing

Working on atif-sql is a different setup from using it: a clone, `mise`, and `mise run check` as
the definition of done. [CONTRIBUTING.md](CONTRIBUTING.md) has the setup, the gates, and the
Conventional Commit rule the `commit-msg` hook enforces. [RELEASING.md](RELEASING.md) covers how
a release reaches PyPI and how to verify one.

## Security

Report a vulnerability privately through
[GitHub's advisory form](https://github.com/laithalsaadoon/atif-sql/security/advisories/new),
not in a public issue. [SECURITY.md](SECURITY.md) has the policy and what counts as a
vulnerability in a tool that reads local transcripts.

Session files often hold secrets, private source, and command output, and atif-sql copies them
into the corpus, the lake, and the embeddings store without redacting anything. Treat those
directories, and any query result you share, as you treat the session files themselves.

`atif-sql query` runs SQL an agent wrote, so it runs it in a sandbox. Reads reach the registered
views and nothing else, memory is capped to fit the host, no extension is installed at query
time, and every statement that names a file (`COPY`, `EXPORT`, `ATTACH`, `INSTALL`, `LOAD`, and
others) is refused before it runs. It also refuses to run as root unless
`ATIF_SQL_ALLOW_ROOT=1`. It isn't a privilege boundary: the caller is assumed to own the shell
and the data. The details are in [the CLI reference](docs/reference/cli.md#query).

## License

[Apache License 2.0](LICENSE).

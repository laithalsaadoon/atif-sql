# atif-sql

[![PyPI](https://img.shields.io/pypi/v/atif-sql.svg)](https://pypi.org/project/atif-sql/)
[![CI](https://github.com/laithalsaadoon/atif-sql/actions/workflows/check.yml/badge.svg?branch=main)](https://github.com/laithalsaadoon/atif-sql/actions/workflows/check.yml)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/laithalsaadoon/atif-sql/badge)](https://scorecard.dev/viewer/?uri=github.com/laithalsaadoon/atif-sql)
![Python 3.13+](https://img.shields.io/badge/python-3.13%2B-blue.svg)
[![License Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](https://github.com/laithalsaadoon/atif-sql/blob/main/LICENSE)

**atif-sql turns the session files your coding agents write into one history you can search and
query on your own machine.** You or your agent ask that history questions in SQL, by keyword, by
meaning, or by reading a passage word for word. It reads Claude Code sessions and Codex CLI
rollouts (the session files Codex writes), converts each one to the
[Agent Trajectory Interchange Format](https://github.com/harbor-framework/harbor/blob/main/rfcs/0001-trajectory-format.md)
(ATIF), keeps the converted sessions on disk, and answers questions through DuckDB views. ATIF
is a JSON format specified by Harbor, an open source project. In it, a trajectory is the ordered
record of one agent session: every message, tool call, tool result, and token count.

[Documentation](https://laithalsaadoon.github.io/atif-sql/) · [Quick start](https://laithalsaadoon.github.io/atif-sql/quickstart/) · [Use it with your agent](https://laithalsaadoon.github.io/atif-sql/with-your-agent/) · [Why it exists](https://laithalsaadoon.github.io/atif-sql/why/) · [CLI reference](https://laithalsaadoon.github.io/atif-sql/reference/cli/)

## Quick start

You need Python 3.13 or newer, [uv](https://docs.astral.sh/uv/getting-started/installation/), and
at least one Claude Code or Codex session on the machine. atif-sql runs on Linux (x86_64 and
aarch64), macOS on Apple silicon, and Windows on x86_64. Alpine and other musl systems aren't
supported.

> [!TIP]
> Each of the seven steps here is free, and your sessions stay on your machine. No step calls a
> model or needs a credential. Step 3 needs the network once, to download one DuckDB extension.
> The three commands that can spend money are listed in [What costs money](#what-costs-money).

1. Install the CLI.

   ```bash
   uv tool install atif-sql
   ```

   To try a command without installing anything, run `uvx atif-sql schema`.

2. Convert your sessions. `materialize` reads the session files under `~/.claude/projects` (or
   `$CLAUDE_CONFIG_DIR/projects`) and writes each one, converted to ATIF, into a corpus: a
   directory of converted sessions under `~/.atif-sql/corpus/` that outlives the source files.
   It never changes a source file, and a later run converts only what changed. A session written
   to in the last five minutes counts as `skipped-live` and converts on a later run. The
   [CLI reference](https://laithalsaadoon.github.io/atif-sql/reference/cli/#materialize)
   explains the other counters. If you use only Codex, add `--agent codex` to this command and
   to each later command in the list except `lake rebuild`.

   ```bash
   atif-sql materialize
   ```

   ```text
   materialized: 3  up-to-date: 0  skipped-live: 0  failed: 0  empty: 0  removed: 0  retained: 0  from-archive: 0  unreadable: 0  rejected: 0
   total: 0.32s  (convert: 0.03s summed over 3 worker(s), lake: 3 synced in 0.00s)
   ```

3. Build the lake: a set of DuckDB tables that holds every converted session, so each later
   command reads one store. You run this once, and later `materialize` runs keep the lake
   current. The first run downloads DuckDB's `ducklake` extension. `projects-cd23c3e6` is the
   name of the Claude Code corpus in this example, and yours ends in a different suffix.

   ```bash
   atif-sql lake rebuild
   ```

   ```text
   loaded projects-cd23c3e6 (claude-code): 3 sessions
   lake: /home/dev/.atif-sql/lake  data files: 12  in 0.8s
   ```

4. List what happened. Each line is one session, newest first, with the first thing you typed.
   A step is one turn of a session: a message from you, or one from the agent with its tool
   calls and their results. `kind` is `interactive` for a conversation, `one_shot_job` for a
   session with at most one turn from a person, and `turn_audit` for an automated review of
   another session, which the list leaves out. `cost_usd` estimates what the session's model
   calls cost, from its token counts. `story` is filled once the paid `analyze --narrate` has
   run, and `∅` marks an empty cell. Leave out `--since` to list every session.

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

5. Find a moment by its words. `find` searches messages, tool arguments, and tool results from
   the last 30 days, or from every session with `--since all`. Each hit shows its time, where
   it matched, who wrote the step, the session's kind, how many of your terms it holds, and a
   reference of the form `atif://<corpus>/<session>#<from>-<to>`, which names a range of steps.
   The line under it is a snippet with the first match marked. Search for words from your own
   sessions: these come from the example.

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

7. Ask anything else in SQL. A view is a named table to select from, and a macro is one that
   takes arguments: `tool_rank(30)` ranks tools by calls over the last 30 days.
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

The output shown here comes from a small synthetic set of sessions. On a terminal the commands
print tables and text, and on a pipe they print JSON. Until you have run `embed`, every `query`
also prints one warning that no embeddings store exists, and the query still runs. The warning
names `atif-sql embed --all --dry-run`, the free preview of the run that fills the store. The
run itself is paid under the default provider: read [What costs money](#what-costs-money) first.

With both agents, `atif-sql materialize --agent codex` adds your Codex rollouts as a corpus of
their own ([Codex sessions](https://laithalsaadoon.github.io/atif-sql/quickstart/#codex-sessions)).
To search by meaning, `embed` and `search` use a paid model, or one that runs on your machine
([Search by meaning](https://laithalsaadoon.github.io/atif-sql/quickstart/#search-by-meaning)).

### What costs money

> [!IMPORTANT]
> Three commands can call a paid model on Amazon Bedrock, the AWS service that hosts the models.
> They use the AWS credentials in your environment, and your account needs access to each model
> in the region the command calls. That region is `us-east-1` unless you set
> `ATIF_SQL_LLM_REGION` for `analyze`, or `ATIF_SQL_REGION` for `embed` and `search`. The
> dry-run plans name the models. Every other command is free and calls no model.

| Command | What it calls | When it spends |
| --- | --- | --- |
| `atif-sql analyze` | Language models on Bedrock. By default these are OpenAI's GPT-6 models, and with `ATIF_SQL_LLM_FAMILY=anthropic` they are Claude 5.5 models. The `--review` stage calls Claude Sonnet 5.5, an Anthropic model, under either family. | Never by default: it's a dry run that prints the plan and an estimate. `--no-dry-run` spends, up to 50 sessions per analysis stage and 25 USD per run unless you raise `--max-sessions` or `--max-cost-usd`. |
| `atif-sql embed` | Cohere Embed v4 on Bedrock, for the steps it embeds | Only with a scope: it refuses to run without `--limit N` or `--all`. `--dry-run` previews the plan at no cost. The first real run also downloads DuckDB's `lance` extension, 242 MB. |
| `atif-sql search` | Cohere Embed v4 on Bedrock, for the query text | On each successful call, for one query embedding. |

> [!WARNING]
> The schedule that `atif-sql cron install` prints spends with nobody present, and the ceilings
> in the table do not bound it. Every ten minutes it runs `materialize` for both agents and then
> `embed --limit 500` on the Claude Code corpus. Once a day it runs `analyze --no-dry-run` on
> that corpus with `--max-sessions` and `--max-cost-usd` both set to 1,000,000, far beyond what
> any corpus reaches. It doesn't embed or analyze the Codex corpus. `cron install` only prints
> the lines: read them before you add them to your crontab.

> [!WARNING]
> `analyze` and `embed` send session text to a model on Bedrock. `analyze` sends your turns and
> the agent's, plus each tool call's name and the first 400 characters of its arguments. A tool
> result goes as its size only, unless you set `ATIF_SQL_SESSION_TEXT_TOOL_RESULT_BODIES=true`
> or add `--narrate` or `--review`, which read result text. `embed` sends step messages, and
> `search` sends the text you type. A secret pasted into a conversation is part of a turn, so it
> is sent too.

## What you can do

The quick start covers `sessions`, `find`, `read`, and `query`. These goals go past it, and the
[full list](https://laithalsaadoon.github.io/atif-sql/what-you-can-do/) has every command.
Unless a row says otherwise, a command is free, sends nothing off your machine, and needs only
the corpus from step 2.

| Your goal | Command | What you get |
| --- | --- | --- |
| Bring in your Codex work | [`atif-sql materialize --agent codex`](https://laithalsaadoon.github.io/atif-sql/reference/cli/#materialize) | Your Codex rollouts in a corpus of their own. `--agent codex` reads it, and `--all-corpora` reads it beside Claude Code once the lake exists. |
| Know whether your recent work is included | [`atif-sql status`](https://laithalsaadoon.github.io/atif-sql/reference/cli/#status) | Session counts, the age of the last run, and what another `materialize` run would convert. It changes nothing. |
| See what sessions cost | [`atif-sql query 'SELECT session_id, total_cost_usd, reported_cost_usd FROM sessions'`](https://laithalsaadoon.github.io/atif-sql/reference/cli/#query) | Two figures per session: an estimate priced from token counts, and the cost Claude Code itself recorded, which is empty for Codex. |
| Search by meaning | [`atif-sql search '<text>'`](https://laithalsaadoon.github.io/atif-sql/reference/cli/#search) | The steps closest in meaning to your text, each with a reference. Costs one query embedding on Bedrock per call and needs a paid `atif-sql embed` run first. Both are free with the local provider, after downloads of about 1.5 GB and 242 MB. |
| Get a narrated account of each session | [`atif-sql analyze --narrate`](https://laithalsaadoon.github.io/atif-sql/reference/cli/#analyze) | A dry run that prints the plan and an estimate. With `--no-dry-run` it costs money and writes an account of each stretch of a session and a story per session, which `sessions` then shows. `--narrate` adds a stage to the four default ones, so a real run pays for all five unless you pass `--skip-classify --skip-conflicts --skip-friction --skip-perceived`. Needs AWS credentials and model access on Bedrock. |
| Review where the agent fell short | [`atif-sql analyze --narrate --review`](https://laithalsaadoon.github.io/atif-sql/reference/cli/#analyze) | A dry run by default. With `--no-dry-run` it costs money and stores findings: what the agent should have done beside what it did, with quotes checked against the steps they cite. It runs after the narrate stage and beside the four default ones, which the same `--skip-*` flags leave out. Needs access to Claude Sonnet 5.5 on Bedrock. |
| Keep the history refreshed | [`atif-sql cron install --script <path>`](https://laithalsaadoon.github.io/atif-sql/reference/cli/#cron-install) | Crontab lines to review and install by hand. The schedule they set runs paid embedding and analysis unattended ([What costs money](#what-costs-money)). Needs a clone of the repository for `scripts/atif-sql-refresh.sh`. |

## Use it with your agent

Your coding agent can run the CLI itself. Install atif-sql where the agent runs, and run
`atif-sql materialize` and `atif-sql lake rebuild` once. Paste the guide below into the
instructions file your agent reads at the start of a session: `CLAUDE.md` for Claude Code,
`AGENTS.md` for Codex. Then ask about your past sessions in plain language. The agent finds the
passage, reads it word for word, and answers with a reference you can open.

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
  from `atif-sql embed`. Both are free with `ATIF_SQL_EMBED_PROVIDER=gemma` set and paid on
  Amazon Bedrock without it, so ask first unless the person has said the local provider is on.
- `atif-sql read '<ref>'`: read a passage word for word. Every `sessions` line and every `find`
  or `search` hit carries a `ref` to pass here.
- `atif-sql query --max-rows 50 --max-cell-chars 2000 '<sql>'`: anything else. Run
  `atif-sql schema` and `atif-sql examples` before writing SQL.
- Codex sessions are a second corpus. Add `--agent codex` to `materialize`, `sessions`, `find`,
  `read`, or `query` to reach it. `search` takes no `--agent`: run
  `ATIF_SQL_AGENT=codex atif-sql search '<text>'`.

Rules:

1. Bound every search by date, and widen only when it comes back empty.
2. Before answering, search the days after a hit for the same terms. The latest statement wins.
3. Quote a person only from the `human_turns` view. Other `user` steps are hooks and notices.
4. A snippet or a summary is a pointer. `read` the steps before saying what happened, and cite
   the `ref` that `read` printed.
5. Leave `turn_audit` sessions out unless they are the question. They are automated reviews
   that quote other sessions. `sessions` and `find` leave them out already.
6. If the log does not hold the answer, say so, and give the dates and terms you tried.
7. Ask before running `atif-sql analyze --no-dry-run`, `atif-sql embed`, or `atif-sql search`.
   They can call a paid model.
```

With the guide in place, ask your agent in your own words:

```text
What did I work on this week? One line per session, with what each one cost.
Where did the connect timeout come up, how was it fixed, and what did I say about it?
What did Codex change in this repository last week?
Find the session about dependency caching. I don't remember the words I used.
```

The last question needs `search`, and an `embed` run before it
([Search by meaning](https://laithalsaadoon.github.io/atif-sql/quickstart/#search-by-meaning)).
The others are free.
<!-- readme-only:start -->
[Use it with your agent](https://laithalsaadoon.github.io/atif-sql/with-your-agent/) on the
documentation site works the connect-timeout question from start to finish.
<!-- readme-only:end -->

## Why atif-sql

Your agent sessions hold what you asked for, what the agent tried, what failed, and what it cost.
As files on disk, that record is hard to use.

- **Each agent writes its own format.** Claude Code writes one JSONL file per session under
  `~/.claude/projects`, and Codex writes rollouts under `~/.codex/sessions`. The two share no
  schema, and either can change in any release.
- **The files don't last.** Claude Code deletes its terminal session transcripts after 30 days
  by default
  ([settings reference](https://code.claude.com/docs/en/settings-reference#cleanupperioddays)),
  and their history goes with them.
- **Nothing searches them.** A session is nested JSON, one record per line. Finding the command
  that fixed a test last week means knowing which file to open.

atif-sql bets that the most useful memory of past agent work is the record itself, kept
searchable and read when a question comes up. A summary is written before anyone knows the next
question, so it can leave out the detail that question needs, and the record still holds it.

The tool is local and single-user. It has no server and no accounts, it reads the session files
on the machine where it runs, and it converts a session only when you run `materialize`.
[Why it exists](https://laithalsaadoon.github.io/atif-sql/why/) makes the full argument, with
one outside test of the idea and its limits.

## How it works

atif-sql converts once, at the boundary. Each session becomes an ATIF trajectory under an
explicit, tested fidelity policy for what conversion drops. Every view, search, and analysis
reads the converted form, so no SQL view has to re-derive what a session means from raw JSON.

### From session file to answer

```mermaid
flowchart LR
    files["Session files"] -->|"materialize"| corpus["Corpus"]
    corpus -->|"materialize, lake rebuild"| lake[("Lake")]
    lake -->|"embed"| vec[("Embeddings")]
    lake -->|"analyze"| out[("Analysis tables")]
    lake --> views["Views and macros"]
    vec --> views
    out --> views
    views --> ask["sessions, find, read, query"]
    vec --> sem["search"]
```

`materialize` converts each changed session with the converter for its agent. Each session gets
a directory in the corpus that holds its ATIF trajectory, a compressed byte-for-byte copy of its
source files, and a loss report that counts the records converted, captured, and dropped. The
lake is a DuckLake: a DuckDB catalog over Parquet files that holds every corpus. `sessions`,
`find`, `read`, and `query` answer from views over the lake, or over the corpus files when no
lake exists. `embed` adds a vector per step message for `search`, and `analyze` adds tables of
labels, narrations, and findings that a model writes.

Everything is a file under your home directory. `~/.atif-sql/corpus/` holds one corpus per
agent, with its embeddings and analysis tables inside it, and `~/.atif-sql/lake/` holds the
lake. The corpus is the source of truth, and `lake rebuild` builds the lake again from it.

## Documentation

The [documentation site](https://laithalsaadoon.github.io/atif-sql/) runs from the product to
the code: the pages linked under the title, then the
[architecture](https://laithalsaadoon.github.io/atif-sql/architecture/system-overview/) and the
[CLI reference](https://laithalsaadoon.github.io/atif-sql/reference/cli/).

## Contributing

Working on atif-sql is a different setup from using it, and
[CONTRIBUTING.md](https://github.com/laithalsaadoon/atif-sql/blob/main/CONTRIBUTING.md) has the
setup and the gates. Questions and bug reports go to
[GitHub issues](https://github.com/laithalsaadoon/atif-sql/issues).

## Security

Report a vulnerability privately through
[GitHub's advisory form](https://github.com/laithalsaadoon/atif-sql/security/advisories/new),
not in a public issue.
[SECURITY.md](https://github.com/laithalsaadoon/atif-sql/blob/main/SECURITY.md) has the policy.

Session files often hold secrets, private source, and command output, and atif-sql copies them
into the corpus, the lake, the embeddings store, and the analysis tables without redacting
anything. Treat those directories, and any query result you share, as you treat the session
files themselves. `atif-sql query` runs SQL in a sandbox that isn't a privilege boundary, which
the [CLI reference](https://laithalsaadoon.github.io/atif-sql/reference/cli/#query) describes.

## License

[Apache License 2.0](https://github.com/laithalsaadoon/atif-sql/blob/main/LICENSE).

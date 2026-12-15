# atif-sql

[![PyPI](https://img.shields.io/pypi/v/atif-sql.svg)](https://pypi.org/project/atif-sql/)
[![CI](https://github.com/laithalsaadoon/atif-sql/actions/workflows/check.yml/badge.svg?branch=main)](https://github.com/laithalsaadoon/atif-sql/actions/workflows/check.yml)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/laithalsaadoon/atif-sql/badge)](https://scorecard.dev/viewer/?uri=github.com/laithalsaadoon/atif-sql)
![Python 3.13+](https://img.shields.io/badge/python-3.13%2B-blue.svg)
[![License Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](https://github.com/laithalsaadoon/atif-sql/blob/main/LICENSE)

**atif-sql gives your coding agent a memory of past sessions.** Your agent runs one CLI over the
Claude Code and Codex sessions on your machine: it lists what happened, ranks the passages that
best match a question, finds every place an exact string came up, reads a passage word for word,
and answers questions that count or rank, such as which tools it used most or what a session
cost. You can run every command yourself at a terminal and get the same answers.

It converts each session to the
[Agent Trajectory Interchange Format](https://github.com/harbor-framework/harbor/blob/main/rfcs/0001-trajectory-format.md)
(ATIF), an open JSON format, keeps the converted sessions on disk, and answers through DuckDB.

[Documentation](https://laithalsaadoon.github.io/atif-sql/) · [Quick start](https://laithalsaadoon.github.io/atif-sql/quickstart/) · [Use it with your agent](https://laithalsaadoon.github.io/atif-sql/with-your-agent/) · [For agents](https://laithalsaadoon.github.io/atif-sql/agents/) · [Ready-made questions](https://laithalsaadoon.github.io/atif-sql/ready-made-questions/) · [Why it exists](https://laithalsaadoon.github.io/atif-sql/why/) · [CLI reference](https://laithalsaadoon.github.io/atif-sql/reference/cli/)

## Quick start

You need Python 3.13 or newer, [uv](https://docs.astral.sh/uv/getting-started/installation/), and
at least one Claude Code or Codex session on the machine. atif-sql runs on Linux (x86_64 and
aarch64), macOS on Apple silicon, and Windows on x86_64. Alpine and other musl systems aren't
supported.

> [!TIP]
> No atif-sql command in these five steps calls a model or needs a credential, and atif-sql
> sends nothing off your machine. Step 3 downloads two DuckDB extensions. In step 5 your agent
> reads past sessions, and what it reads goes to its model provider as part of the conversation
> and counts toward its usage, like any file it opens. `analyze`, `embed`, and `search` in
> its `hybrid` and `dense` modes can spend money, and [What costs money](#what-costs-money)
> says when.

1. Install the CLI on the machine where your agent runs. To try a command without installing
   anything, run `uvx atif-sql schema`.

   ```bash
   uv tool install atif-sql
   ```

2. Convert your sessions. `materialize` reads the session files under `~/.claude/projects` (or
   `$CLAUDE_CONFIG_DIR/projects`) and writes each one, converted to ATIF, into a corpus: a
   directory of converted sessions under `~/.atif-sql/corpus/` that outlives the source files.
   It never changes a source file, and a later run converts only what changed. A session written
   to in the last five minutes counts as `skipped-live` and converts on a later run. If you use
   only Codex, run `export ATIF_SQL_AGENT=codex` first, and put the line in your shell profile
   or your agent's environment, so that every command reads your Codex sessions. If you use
   both agents, also run `atif-sql materialize --agent codex`: your Codex rollouts become a
   second corpus, which `--agent codex` selects and `--all-corpora` reads beside the first.

   ```bash
   atif-sql materialize
   ```

   ```text
   materialized: 3  up-to-date: 0  skipped-live: 0  failed: 0  empty: 0  removed: 0  retained: 0  from-archive: 0  unreadable: 0  rejected: 0
   total: 0.32s  (convert: 0.03s summed over 3 worker(s), lake: 3 synced in 0.00s)
   ```

3. Build the lake: a set of DuckDB tables that holds every converted session, so each later
   command reads one store, and with it the text index that `search` ranks. You run this once,
   and later `materialize` runs keep both current. The first run downloads two DuckDB
   extensions: `ducklake` for the lake, and `lance` for the text index. The `lance` extension
   is 93 MB to download and 317 MB on disk on Linux x86_64, and it varies by platform. Where
   it can't be installed, the lake is built without the index and the output says so.
   `projects-cd23c3e6` is the name of the Claude Code corpus in this example, and yours ends in
   a different suffix.

   ```bash
   atif-sql lake rebuild
   ```

   ```text
   loaded projects-cd23c3e6 (claude-code): 3 sessions
   lake: /home/dev/.atif-sql/lake  data files: 12  in 0.8s
   ```

   One more line follows, `text index: current`, with the number of passages indexed.

4. Give your agent the guide. `guide` prints a short Markdown section: the commands to run and
   the rules for answering from past sessions. Run this line in a project directory to append
   it to that project's `CLAUDE.md`, the instructions file Claude Code reads. For Codex, append
   it to `AGENTS.md`. To cover every project, append it to `~/.claude/CLAUDE.md` or
   `~/.codex/AGENTS.md`. A second run appends a second copy, so delete the old "Past sessions
   (atif-sql)" section first. If the command reports `Unknown command "guide"`, your release is
   0.10.0 or earlier: paste the block under [Use it with your agent](#use-it-with-your-agent).

   ```bash
   atif-sql guide >> CLAUDE.md
   ```

5. Ask your agent about earlier work, in your own words.

   ```text
   What did I work on this week? One line per session, with what each one cost.
   Where did the connect timeout come up, how was it fixed, and what did I say about it?
   What did Codex change in this repository last week?
   Find the session about dependency caching. I don't remember the words I used.
   ```

   The agent runs the CLI and answers from what it reads. For the second question, in the
   example sessions, it starts like this:

   ```bash
   atif-sql find 'connect timeout' --since 14d -k 3   # three hits in one session, each with a reference
   atif-sql read 'atif://projects-cd23c3e6/3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001#2-2'   # the failing test
   atif-sql read 3f6c --from 3                        # the fix, and the turn after it
   ```

   Its answer cites those steps: the settings named port 8443, the test stub listened on 9443,
   the agent changed the port, and you said to keep the timeout at 5 seconds. For the last
   question the agent runs `atif-sql search 'dependency caching'`. `search` ranks passages by
   how well they match the words and matches word forms, so `caching` finds the session that
   says `cache`. In its default mode it calls no model. With `embed` run, `search --mode hybrid` moves a
   step up when its message is close in meaning, for a question worded differently from the
   passage, and `search --mode dense` ranks by meaning alone, for one that shares no word
   with it
   ([Search by meaning](https://laithalsaadoon.github.io/atif-sql/quickstart/#search-by-meaning)).

### Run the commands yourself

Each command your agent runs gives you the same answer at a terminal: tables and text there,
JSON on a pipe. This output comes from a small synthetic set of sessions. `sessions` lists one
line per session, newest first. A step is one turn of a session: a message from you, or one
from the agent with its tool calls and their results. `kind` is `interactive` for a
conversation, `one_shot_job` for a session with at most one turn from a person, and
`turn_audit` for an automated review of another session, which the list leaves out. `cost_usd`
estimates the session's model calls, `story` is filled once the paid `analyze --narrate` has
run, and `∅` marks an empty cell.

```text
$ atif-sql sessions --since 7d
started_at          | kind         | steps | cost_usd | session_id                           | first_ask                                                                | story
--------------------+--------------+-------+----------+--------------------------------------+--------------------------------------------------------------------------+------
2026-12-09 14:54:12 | one_shot_job | 5     | 0.0505   | 8b2e4d17-6a3f-4c59-9e08-1f7c3a64b002 | Add a retry with backoff to the payments client, three attempts at most. | ∅
2026-12-08 17:54:12 | interactive  | 9     | 0.0866   | 3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001 | The checkout test fails with a connect timeout. Find out why and fix it. | ∅
2026-12-06 18:54:12 | one_shot_job | 3     | 0.0216   | c41d9e03-2b7a-4f86-a5d2-7e9b0c18b003 | Why did the nightly build take 40 minutes? Check the cache key.          | ∅
(3 rows)
```

`search` and `find` are the two finders. `search '<text>'` ranks: it returns the ten steps that
best match your words, best first, from an index over messages, tool arguments, and the start
and end of each tool result. It matches word forms and needs no exact wording, so use it for a
topic. `find` matches the words as typed in messages, tool arguments, and whole tool results
from the last 30 days, or from every session with `--since all`, and returns every match,
newest first, so use it for an identifier, a path, or an error string. Neither calls a
model: `search` ranks by words alone unless you ask it for another mode.
Each hit ends with a reference of the form `atif://<corpus>/<session>#<from>-<to>`, and the
line under a `find` hit is a snippet.

```text
$ atif-sql find 'connect timeout'
2026-12-08T17:54:30.000Z  results  agent  interactive  terms 2  atif://projects-cd23c3e6/3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001#3-3
    [payments] base_url = "https://payments.test:8443" >>>connect<<<_timeout_s = 5
2026-12-08T17:54:19.000Z  results  agent  interactive  terms 2  atif://projects-cd23c3e6/3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001#2-2
    E httpx.>>>Connect<<<Timeout: connect timeout after 5.0s (payments.test:8443) 1 failed in 5.31s [stdout] E h...
2026-12-08T17:54:12.000Z  message  user  interactive  terms 2  atif://projects-cd23c3e6/3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001#1-1
    The checkout test fails with a >>>connect<<< timeout. Find out why and fix it.
(3 hits; turn_audit sessions left out: --kind all searches them too)
```

`read` takes a reference and prints those steps word for word. The second hit is the failing
test.

```text
$ atif-sql read 'atif://projects-cd23c3e6/3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001#2-2'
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

### What costs money

> [!IMPORTANT]
> Three commands can call a paid model host: `analyze` with `--no-dry-run`, `embed`, and
> `search` in its `hybrid` and `dense` modes. No other command calls a model, and neither does
> `search` in its default mode, which ranks text on your machine. The mode is the default one
> unless `--mode` names another, or the variable `ATIF_SQL_SEARCH_MODE` does when the flag is
> absent. `embed` and those two search modes are free with the local provider, which runs the
> embedding model on your machine, and paid with a hosted one. A history uses the local
> provider unless it already holds embeddings from a hosted provider or
> `ATIF_SQL_EMBED_PROVIDER` names one. A paid call goes to the host or provider you selected,
> with the credential in your environment, and that account is billed. The dry-run plans name
> the host, the provider, and the models.

| Command | What it calls | When it spends |
| --- | --- | --- |
| `atif-sql analyze` | Language models on the host that `ATIF_SQL_LLM_HOST` names. That host is Amazon Bedrock when the variable is unset, and otherwise the OpenAI, Anthropic, or Gemini API. [Pick a model host](#pick-a-model-host) says what each one needs, and [Model classes](#model-classes) lists the models. | With `--no-dry-run`. Without it, `analyze` is a dry run that prints the plan and an estimate and calls nothing. A real run reads at most 50 sessions per analysis stage and starts no new call once it has spent 25 USD, unless you raise `--max-sessions` or `--max-cost-usd`. |
| `atif-sql embed` | The history's embedding provider. The local provider is free: it runs Google's EmbeddingGemma 2 on your machine and needs the `local` extra, `uv tool install 'atif-sql[local]'`, which adds 164 MB of packages on Linux. A hosted provider is paid: Cohere on Amazon Bedrock, or the OpenAI, Gemini, or Cohere API. [Pick an embedding provider](#pick-an-embedding-provider) lists them. | With a hosted provider, for the steps it embeds. Under any provider it refuses to run without `--limit N` or `--all`, and `--dry-run` previews the plan at no cost and names the provider. The first real run downloads DuckDB's `lance` extension (93 MB, 317 MB on disk on Linux), and the first local run downloads the model, 207 MB. Without the extra, a local run stops with the install command and calls nothing. On a CPU, embedding takes time that grows with the history, so start with a small `--limit`. |
| `atif-sql search --mode hybrid` and `--mode dense` | The same provider, for the query text. In its default mode, `lexical`, `search` calls nothing. `ATIF_SQL_SEARCH_MODE=hybrid` or `dense` makes a `search` with no `--mode` one of these. | With a hosted provider, on each successful call, for one query embedding. |

> [!WARNING]
> The schedule that `atif-sql cron install` prints spends with nobody present, and the ceilings
> in the table do not bound it. Every ten minutes it runs `materialize` for both agents and then
> `embed --limit 500` on the Claude Code corpus. Once a day it runs `analyze --no-dry-run` on
> that corpus with `--max-sessions` and `--max-cost-usd` both set to 1,000,000, far beyond what
> any corpus reaches. It doesn't embed or analyze the Codex corpus. `cron install` only prints
> the lines: read them before you add them to your crontab.

> [!WARNING]
> `analyze --no-dry-run` sends session text to the model host you selected. It sends your turns
> and the agent's, plus each tool call's name and the first 400 characters of its arguments. A
> tool result goes as its size only, unless you set
> `ATIF_SQL_SESSION_TEXT_TOOL_RESULT_BODIES=true` or add `--narrate` or `--review`, which read
> result text. A secret pasted into a conversation is part of a turn, so it is sent too. With a
> hosted embedding provider, `embed` sends step messages, and `search` in its `hybrid` and
> `dense` modes sends the text you type. With the local provider, `embed` and `search` send
> nothing, and `search` in its default mode sends nothing under any provider.

### Pick a model host

`analyze --no-dry-run` is the command that calls a language model, and `ATIF_SQL_LLM_HOST`
chooses who receives those calls and bills them. The credential is read from the environment
variable that the host's own SDK uses, and atif-sql has no setting that holds a key.

| Host | `ATIF_SQL_LLM_HOST` | Credential | What you need first |
| --- | --- | --- | --- |
| Amazon Bedrock | `bedrock`, the default | AWS credentials that the AWS SDK finds (a profile, access keys, or a role), or an Amazon Bedrock API key in `AWS_BEARER_TOKEN_BEDROCK` | An AWS account with a payment method, and access to each model in `us-east-1`, or in the Region that `ATIF_SQL_LLM_REGION` names. |
| OpenAI API | `openai` | `OPENAI_API_KEY` | An OpenAI platform account with API credit. OpenAI's free tier does not cover these models. |
| Anthropic API | `anthropic` | `ANTHROPIC_API_KEY` | A Claude Console account with API credit. The Claude API has no free tier. |
| Gemini API | `google` | `GOOGLE_API_KEY`, or `GEMINI_API_KEY` when that one is unset | A Google Account. No card for the two smaller Gemini models and the embedding model. The two larger models need billing turned on. |

The last column is what each vendor's documentation said on 2026-12-14. On Google's free tier,
Google may use the content you send to improve its products, and on a paid Gemini tier it does
not. `analyze` sends the text of coding sessions, so choose the tier with that in mind. The
`perceived` and `conflicts` stages ask for the two larger Gemini models by default
([Model classes](#model-classes)): on the free tier, set `ATIF_SQL_LLM_SIZE_PERCEIVED=medium`
and `ATIF_SQL_LLM_SIZE_CONFLICTS=medium`, or pass `--skip-perceived --skip-conflicts`.

```bash
export ATIF_SQL_LLM_HOST=google
export GEMINI_API_KEY='<your key>'   # https://aistudio.google.com/apikey
atif-sql analyze                     # a dry run: the plan names the host and each stage's model
```

### Model classes

An analysis stage asks for a size, and a size is the same class of model in each vendor's
family:

| Size | GPT | Claude | Gemini |
| --- | --- | --- | --- |
| `small` | `gpt-6-luna` | `claude-haiku-5-5` | `gemini-3.5-flash-lite` |
| `medium` | `gpt-6.1-terra` | `claude-sonnet-5-5` | `gemini-4-hydrogen` |
| `large` | `gpt-6.2-sol` | `claude-opus-5-5` | `gemini-4-neon` |
| `xlarge` | `gpt-6.3-astra` | `claude-fable-5-2` | `gemini-4-carbon` |

A vendor's own API runs that vendor's family. Amazon Bedrock serves the GPT and Claude
families and runs GPT unless `ATIF_SQL_LLM_FAMILY=anthropic` is set. The `classify`,
`friction`, and `narrate` stages ask for `small`, `review` for `medium`, `perceived` for
`large`, and `conflicts` for `xlarge`. `ATIF_SQL_LLM_SIZE_<STAGE>` changes a stage's size, and
`ATIF_SQL_LLM_MODEL_<STAGE>` gives a stage one model by name.

The `review` stage names its model. With `ATIF_SQL_LLM_MODEL_REVIEW` unset it calls
`claude-sonnet-5-5` on the `bedrock` and `anthropic` hosts, and the host's `medium` model on
the `openai` and `google` hosts. A model setting also takes `host:name`, which sends that one
stage to another host with that host's credential:
`ATIF_SQL_LLM_MODEL_REVIEW=anthropic:claude-sonnet-5-5` reviews with Claude while the other
stages run on the host you selected. The
[configuration reference](https://laithalsaadoon.github.io/atif-sql/reference/configuration/)
has every setting.

### Pick an embedding provider

`embed`, and `search` in its `hybrid` and `dense` modes, use one embedding provider for a
history, and `ATIF_SQL_EMBED_PROVIDER` names it.

| Provider | `ATIF_SQL_EMBED_PROVIDER` | Model and vector width | Credential | Install |
| --- | --- | --- | --- | --- |
| Your machine, free | `gemma` | EmbeddingGemma 2, 768 | None | `atif-sql[local]` |
| Amazon Bedrock | `cohere` | Cohere Embed v4, 1024 | AWS credentials or `AWS_BEARER_TOKEN_BEDROCK`, and access to the model in `us-east-1` or in the Region that `ATIF_SQL_REGION` names | `atif-sql` |
| OpenAI API | `openai` | `text-embedding-3-large`, 1024 | `OPENAI_API_KEY` | `atif-sql` |
| Gemini API | `google` | `gemini-embedding-2`, 768 | `GOOGLE_API_KEY`, or `GEMINI_API_KEY` when that one is unset | `atif-sql` |
| Cohere API | `cohere-api` | `embed-v5.0-pro`, 1024 | `CO_API_KEY` | `atif-sql[cohere]` |

With the variable unset, a history with no embeddings uses `gemma`, and a history that holds
embeddings from one hosted provider keeps that provider. An API key in the environment does
not change that choice. On a history that holds embeddings from two or more hosted providers,
`embed` and those two search modes exit 78 until the variable names one. Each provider keeps a
store of its own in the corpus, because each model's vectors are a space of their own: after a
switch, `embed` fills the selected provider's store from the start, and `search` reads that
store.

Calls to Amazon Bedrock, for `analyze` and for the `cohere` provider, have been run against a
live account. No call with a real key has been made to the OpenAI, Anthropic, Gemini, or
Cohere API: the tests run against stand-ins for each one.

## Use it with your agent

The guide is what makes your coding agent a user of the CLI. It says when to look, names the
command for each kind of question, and gives the rules for answering from the log.
`atif-sql guide` prints it,
and step 4 of the quick start appends it to the instructions file your agent reads.

```markdown
## Past sessions (atif-sql)

The `atif-sql` CLI holds the history of past agent sessions on this machine. Use it when a
question is about earlier work: what was asked, what was decided, what a command printed.

Look before you act:

- Before fixing an error: `atif-sql find '<error text>' --since 14d`, then `read` what followed.
- Before changing a commit: `atif-sql find '<commit hash>' --since 14d`, then `read` what led up.
- Before proposing a design: `atif-sql search '<topic>' --since 14d`, then `read` the hit and on.
- When picking work back up: `atif-sql sessions --since 7d`, then `read` a session's last steps.
- Before relying on an earlier report: `read` the steps behind its claims, then its findings.

The commands:

- `atif-sql materialize`: bring the history up to date first. Free. A session still being
  written, this one included, is not in it yet.
- `atif-sql sessions --since 7d`: list sessions, newest first, one line each, with the first
  sentence of the session's story when one exists.
- `atif-sql search '<text>' --since 14d`: the best few passages about a topic, in your own
  words, ranked. It calls no model and is free, unless `ATIF_SQL_SEARCH_MODE` is set to
  `hybrid` or `dense` (rule 7). It reads messages, tool arguments, and the start and end of
  each tool result, and matches word forms (`migrate` finds `migrations`), not typos or
  phrases. `-k N` sets how many hits come back.
- `atif-sql find '<terms>' --since 14d`: an exact identifier, path, or error string, and every
  place it came up. Free. It matches the words as typed, anywhere in a tool result.
- `atif-sql read '<ref>'`: read a passage word for word. Every `sessions` line and every
  `search` or `find` hit carries a `ref` to pass here.
- `atif-sql query --max-rows 50 --max-cell-chars 2000 '<sql>'`: anything else. Run
  `atif-sql schema` and `atif-sql examples` before writing SQL.
- Stories and findings: run that capped `query` over `session_stories` for a session's whole
  story, and over `session_findings` for what a review of it found. Both hold only sessions
  that `atif-sql analyze --narrate` and `--review` have covered, so zero rows can mean "not
  narrated", and exit 65 means the stage has never run. A story or a finding is a pointer:
  `read` the steps it names before you repeat it. A story names them in `first_step_id` and
  `last_step_id`, and `atif-sql read <session> --uuid <uuid>` opens a finding's evidence step.
- `atif-sql search '<text>' --mode hybrid`: the same ranking, with a step moved up when its
  message is also close in meaning, and steps found by meaning alone after it. Use it for a
  question worded differently from the passage. Each hit's `arms` says what found it. `dense`
  sees only a step's message, so a `lexical` hit is no weaker for lacking it.
- `atif-sql search '<text>' --mode dense`: rank step messages by meaning alone. It always
  returns its nearest steps, however far they are: read `sim` and the step before you trust a
  hit.
- `hybrid`, `dense` and `atif-sql embed`, which makes the embeddings those two need, are free
  under the local provider and paid under a hosted embedding provider, so ask first unless
  the person has said the local provider is in use.
- Codex sessions are a second corpus. Add `--agent codex` to `materialize`, `sessions`, `find`,
  `read`, or `query` to reach it. `search` takes no `--agent`: run
  `ATIF_SQL_AGENT=codex atif-sql search '<text>'`.

Rules:

1. Bound every search by date, and widen only when nothing it returned answers the question.
2. Before answering, search the days after a hit for the same terms. The latest statement wins.
3. Quote a person only from the `human_turns` view. Other `user` steps are hooks and notices.
4. A snippet or a summary is a pointer. `read` the steps before saying what happened, and cite
   the `ref` that `read` printed.
5. Leave `turn_audit` sessions out unless they are the question. They are automated reviews
   that quote other sessions. `sessions`, `search` and `find` leave them out already, and
   `--kind all` brings them back.
6. If the log does not hold the answer, say so, and give the dates and terms you tried.
7. Ask before running `atif-sql analyze --no-dry-run`, `atif-sql embed`, or `atif-sql search`
   in its `hybrid` or `dense` mode, whether `--mode` or `ATIF_SQL_SEARCH_MODE` selects it. They
   can call a paid model.
```

With the guide in place, ask in your own words. A question about what happened becomes
`sessions`, `search`, or `find`, and then `read`. A question that counts or ranks becomes a
[ready-made question](#ready-made-questions), and anything else becomes SQL the agent writes.
<!-- readme-only:start -->[Use it with your agent](https://laithalsaadoon.github.io/atif-sql/with-your-agent/)
on the site works one question from start to finish.<!-- readme-only:end -->

## Ready-made questions

You don't need to write SQL to get a count or a ranking out of your sessions. The catalog ships
macros: queries that are already written and take an argument, such as a number of days or a
session id from `atif-sql sessions`. Your agent runs one through `atif-sql query`, and so can
you. A row marked "Paid analysis" reads labels that a model writes, so it needs one paid
`atif-sql analyze --no-dry-run` run first ([What costs money](#what-costs-money)). A row marked
"The text index" reads the index that `atif-sql lake rebuild` builds, which is free.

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
[Views and macros](https://laithalsaadoon.github.io/atif-sql/reference/views-and-macros/) is the
same catalog as a page. Until `embed` has run, each `query` warns of no embeddings and still runs.

## What you can do

These goals go beyond the quick start and the ready-made questions, and the
[full list](https://laithalsaadoon.github.io/atif-sql/what-you-can-do/) has every command.
Unless a row says otherwise, a command is free, sends nothing off your machine, and needs only
the corpus from step 2.

| Your goal | Command | What you get |
| --- | --- | --- |
| Bring in your Codex work | [`atif-sql materialize --agent codex`](https://laithalsaadoon.github.io/atif-sql/reference/cli/#materialize) | Your Codex rollouts in a corpus of their own. `--agent codex` reads it, and `--all-corpora` reads it beside Claude Code once the lake exists. |
| Know whether your recent work is included | [`atif-sql status`](https://laithalsaadoon.github.io/atif-sql/reference/cli/#status) | Session counts, the age of the last run, and what another `materialize` run would convert. It changes nothing. |
| See what sessions cost | [`atif-sql query 'SELECT session_id, total_cost_usd, reported_cost_usd FROM sessions'`](https://laithalsaadoon.github.io/atif-sql/reference/cli/#query) | Two figures per session: an estimate priced from token counts, and the cost Claude Code itself recorded, which is empty for Codex. |
| Find the passages about a topic | [`atif-sql search '<text>'`](https://laithalsaadoon.github.io/atif-sql/reference/cli/#search) | The steps that best match your words, ranked, each with a reference. Free in its default mode: it calls no model. It reads the text index that `lake rebuild` builds and `materialize` keeps current. It matches word forms, not typos or exact phrases, and reads the start and end of a tool result, so [`find`](https://laithalsaadoon.github.io/atif-sql/reference/cli/#find) is the command for an exact string. |
| Search by words and meaning together | [`atif-sql search '<text>' --mode hybrid`](https://laithalsaadoon.github.io/atif-sql/reference/cli/#search) | The ranking of `search`, with a step moved up when its message is also close in meaning to your text, and steps found by meaning alone after it. It is for a question worded differently from the passage. It doesn't find an answer that shares no word with your text when many other steps hold your words, and it doesn't rank tool results by meaning. It costs what the next row costs and needs the same `embed` run. |
| Search by meaning | [`atif-sql search '<text>' --mode dense`](https://laithalsaadoon.github.io/atif-sql/reference/cli/#search) | The step messages closest in meaning to your text, each with a reference. It always returns its nearest steps, so read the similarity it prints. Free with the local provider, which needs the `local` extra and runs Google's EmbeddingGemma 2 on your machine after downloads of 207 MB and 93 MB. With a hosted provider, each call costs one query embedding. Either way it needs an `atif-sql embed` run first, which is paid with a hosted provider ([Pick an embedding provider](#pick-an-embedding-provider)). |
| Get a narrated account of each session | [`atif-sql analyze --narrate`](https://laithalsaadoon.github.io/atif-sql/reference/cli/#analyze) | A dry run that prints the plan and an estimate. With `--no-dry-run` it costs money and writes an account of each stretch of a session and a story per session, which `sessions` then shows. `--narrate` adds a stage to the four default ones, so a real run pays for all five unless you pass `--skip-classify --skip-conflicts --skip-friction --skip-perceived`. Needs a credential for the model host ([Pick a model host](#pick-a-model-host)). |
| Review where the agent fell short | [`atif-sql analyze --narrate --review`](https://laithalsaadoon.github.io/atif-sql/reference/cli/#analyze) | A dry run by default. With `--no-dry-run` it costs money and stores findings: what the agent should have done beside what it did, with quotes checked against the steps they cite. It runs after the narrate stage and beside the four default ones, which the same `--skip-*` flags leave out. On the default host it calls Claude Sonnet 5.5 on Amazon Bedrock, so the AWS account needs access to that model, and [Model classes](#model-classes) says what it calls on the other hosts. |
| Keep the history refreshed | [`atif-sql cron install --script <path>`](https://laithalsaadoon.github.io/atif-sql/reference/cli/#cron-install) | Crontab lines to review and install by hand. The schedule they set runs paid embedding and analysis unattended ([What costs money](#what-costs-money)). Needs a clone of the repository for `scripts/atif-sql-refresh.sh`. |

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
searchable and read by the agent when a question comes up. A summary is written before anyone
knows the next question, so it can leave out the detail that question needs, and the record
still holds it.

The tool is local and single-user. It has no server and no accounts, it reads the session files
on the machine where it runs, and it converts a session only when you run `materialize`.
[Why it exists](https://laithalsaadoon.github.io/atif-sql/why/) makes the full argument, with
one outside test of the idea and its limits.

## How it works

atif-sql converts once, at the boundary. Each Claude Code session and Codex CLI rollout (a
Codex session file) becomes an ATIF trajectory under an explicit, tested fidelity policy for
what conversion drops. Every view, search, and analysis reads the converted form, so no SQL
view has to re-derive what a session means from raw JSON. ATIF is a JSON format specified by
Harbor, an open source project. In it, a trajectory is the ordered record of one agent session:
every message, tool call, tool result, and token count.

### From session file to answer

```mermaid
flowchart LR
    files["Session files"] -->|"materialize"| corpus["Corpus"]
    corpus -->|"materialize, lake rebuild"| lake[("Lake")]
    lake -->|"materialize, lake rebuild"| text[("Text index")]
    lake -->|"embed"| vec[("Embeddings")]
    lake -->|"analyze"| out[("Analysis tables")]
    lake --> views["Views and macros"]
    text --> views
    vec --> views
    out --> views
    views --> ask["sessions, search, find, read, query"]
    vec --> sem["search --mode hybrid, --mode dense"]
```

`materialize` converts each changed session with the converter for its agent. Each session gets
a directory in the corpus that holds its ATIF trajectory, a compressed byte-for-byte copy of its
source files, and a loss report that counts the records converted, captured, and dropped. The
lake is a DuckLake: a DuckDB catalog over Parquet files that holds every corpus. `sessions`,
`find`, `read`, and `query` answer from views over the lake, or over the corpus files when no
lake exists. The text index is cut from the lake's rows: passages of each step's message, tool
arguments, and tool results, with a full-text index that `search` ranks by. `embed` adds a
vector per step message for `search --mode hybrid` and `--mode dense`, and `analyze` adds
tables of labels, narrations, and findings that a model writes.

Everything is a file under your home directory. `~/.atif-sql/corpus/` holds one corpus per
agent, with its embeddings and analysis tables inside it, and `~/.atif-sql/lake/` holds the
lake and the text index. The corpus is the source of truth, and `lake rebuild` builds the lake
and the index again from it.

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

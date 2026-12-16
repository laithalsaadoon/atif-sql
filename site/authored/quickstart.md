---
title: Quick start
description: Install atif-sql, convert your Claude Code and Codex sessions, and give your agent the guide. Then search the history, ranked and free, or by meaning with a model on your machine.
sidebar:
  order: -7
---

GENERATED-README-SECTION quick-start

## Before you install

Beside Python and uv, you need at least one Claude Code or Codex session on the machine.
atif-sql runs on Linux (x86_64 and aarch64), macOS on Apple silicon, and Windows on x86_64.
Alpine and other musl systems aren't supported.

:::tip
No atif-sql command in the five steps below calls a model or needs a credential, and atif-sql
sends nothing off your machine. Step 3 downloads two DuckDB extensions. In step 5 your agent
reads past sessions, and what it reads goes to its model provider as part of the conversation
and counts toward its usage, like any file it opens. `analyze`, `embed`, and `search` in
its `hybrid` and `dense` modes can spend money, and [What costs money](#what-costs-money)
says when.
:::

## The commands, step by step

The outputs from here to the end of this page come from a second small synthetic set: three
sessions, one of them a shorter session about the same failing checkout test.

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
   0.10.0 or earlier: paste the block under [Use it with your agent](with-your-agent.md).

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

   The agent runs the CLI and answers from what it reads. For the second question, in those
   three sessions, it starts like this:

   ```bash
   atif-sql find 'connect timeout' --since 14d -k 3   # three hits in one session, each with a reference
   atif-sql read 'atif://projects-cd23c3e6/3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001#2-2'   # the failing test
   atif-sql read 3f6c --from 3                        # the fix, and the turn after it
   ```

   Its answer cites those steps: the settings named port 8443, the test stub listened on 9443,
   the agent changed the port, and you said to keep the timeout at 5 seconds. For the last
   question the agent runs `atif-sql search 'dependency caching'`. `search` ranks passages by
   how well they match the words and matches word forms, so `caching` finds the session that
   says `cache`. In its default mode it calls no model. With `embed` run, `search --mode hybrid`
   moves a step up when its message is close in meaning, for a question worded differently from
   the passage, and `search --mode dense` ranks by meaning alone, for one that shares no word
   with it ([Search by meaning](#search-by-meaning)).

## Run the commands yourself

Each command your agent runs gives you the same answer at a terminal: tables and text there,
JSON on a pipe. This output comes from the same three sessions. `sessions` lists one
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

## What costs money

:::note
Three commands can call a paid model host: `analyze` with `--no-dry-run`, `embed`, and
`search` in its `hybrid` and `dense` modes. No other command calls a model, and neither does
`search` in its default mode, which ranks text on your machine. The mode is the default one
unless `--mode` names another, or the variable `ATIF_SQL_SEARCH_MODE` does when the flag is
absent. `embed` and those two search modes are free with the local provider, which runs the
embedding model on your machine, and paid with a hosted one. A history uses the local
provider unless it already holds embeddings from a hosted provider or
`ATIF_SQL_EMBED_PROVIDER` names one. A paid call goes to the host or provider you selected,
with the credential in your environment, and that account is billed. The dry-run plans name
the host, the provider, and the models.
:::

| Command | What it calls | When it spends |
| --- | --- | --- |
| `atif-sql analyze` | Language models on the host that `ATIF_SQL_LLM_HOST` names. That host is Amazon Bedrock when the variable is unset, and otherwise the OpenAI, Anthropic, or Gemini API. [Pick a model host](#pick-a-model-host) says what each one needs, and [Model classes](#model-classes) lists the models. | With `--no-dry-run`. Without it, `analyze` is a dry run that prints the plan and an estimate and calls nothing. A real run reads at most 50 sessions per analysis stage and starts no new call once it has spent 25 USD, unless you raise `--max-sessions` or `--max-cost-usd`. |
| `atif-sql embed` | The history's embedding provider. The local provider is free: it runs Google's EmbeddingGemma 2 on your machine and needs the `local` extra, `uv tool install 'atif-sql[local]'`, which adds 164 MB of packages on Linux. A hosted provider is paid: Cohere on Amazon Bedrock, or the OpenAI, Gemini, or Cohere API. [Pick an embedding provider](#pick-an-embedding-provider) lists them. | With a hosted provider, for the steps it embeds. Under any provider it refuses to run without `--limit N` or `--all`, and `--dry-run` previews the plan at no cost and names the provider. The first real run downloads DuckDB's `lance` extension (93 MB, 317 MB on disk on Linux), and the first local run downloads the model, 207 MB. Without the extra, a local run stops with the install command and calls nothing. On a CPU, embedding takes time that grows with the history, so start with a small `--limit`. |
| `atif-sql search --mode hybrid` and `--mode dense` | The same provider, for the query text. In its default mode, `lexical`, `search` calls nothing. `ATIF_SQL_SEARCH_MODE=hybrid` or `dense` makes a `search` with no `--mode` one of these. | With a hosted provider, on each successful call, for one query embedding. |

:::caution
The schedule that `atif-sql cron install` prints spends with nobody present, and the ceilings
in the table do not bound it. Every ten minutes it runs `materialize` for both agents and then
`embed --limit 500` on the Claude Code corpus. Once a day it runs `analyze --no-dry-run` on
that corpus with `--max-sessions` and `--max-cost-usd` both set to 1,000,000, far beyond what
any corpus reaches. It doesn't embed or analyze the Codex corpus, and it never narrates or
reviews: stories and findings come only from an `analyze --narrate --review` run that you
start. `cron install` only prints the lines: read them before you add them to your crontab.
:::

:::caution
`analyze --no-dry-run` sends session text to the model host you selected. It sends your turns
and the agent's, plus each tool call's name and the first 400 characters of its arguments. A
tool result goes as its size only, unless you set
`ATIF_SQL_SESSION_TEXT_TOOL_RESULT_BODIES=true` or add `--narrate` or `--review`, which read
result text. A secret pasted into a conversation is part of a turn, so it is sent too. With a
hosted embedding provider, `embed` sends step messages, and `search` in its `hybrid` and
`dense` modes sends the text you type. With the local provider, `embed` and `search` send
nothing, and `search` in its default mode sends nothing under any provider.
:::

## Pick a model host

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

## Model classes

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
[configuration reference](../../docs/reference/configuration.md)
has every setting.

## Pick an embedding provider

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

## Codex sessions

Codex rollouts convert into a corpus of their own, `~/.atif-sql/corpus/codex`, and load into the
same lake. `--agent codex` points a command at that corpus, and `--all-corpora` reads both
through the lake. Each of these commands is free.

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

Eight commands take `--agent`: `materialize`, `status`, `convert`, `sessions`, `find`, `read`,
`query`, and `describe`. `embed`, `search`, and `analyze` don't, and they work on the Claude Code
corpus unless you tell them otherwise. To point one of the three at the Codex corpus, set
`ATIF_SQL_AGENT=codex`, or name the corpus with `--corpus-root`:

```bash
ATIF_SQL_AGENT=codex atif-sql embed --limit 100 --dry-run
atif-sql search --corpus-root ~/.atif-sql/corpus/codex 'wrong port in the test configuration'
```

The second line is a ranked search of the Codex corpus, which is free. `--all-corpora` on
`search` ranks both corpora together.

`materialize --agent codex` reads `$CODEX_HOME/sessions` (`~/.codex/sessions` by default). Codex
can also store an old rollout zstd-compressed, as `rollout-*.jsonl.zst`. Reading that form needs
atif-sql 0.10.0 or later, and `atif-sql --version` prints yours.

## Search and find

Your agent finds a passage with one of two commands, and both are free.

`search` is for a topic, in your own words. It ranks: it returns the ten steps that best match
your text, best first. It reads the text index that step 3 of the quick start built: passages of
every step's message, of every tool call's arguments, and of the start and end of each tool
result, at most 2,000 characters each, with a full-text index over them. A step that holds any
of your words can match, and one that holds more of them, or rarer ones, ranks higher (the
ranking is BM25). Words match in any of their forms, so `migrate` finds `migrations` and
`caching` finds `cache`.

```bash
atif-sql search 'dependency caching' --since 30d
atif-sql search 'why did the nightly build get slow' -k 5 --in message
```

Each hit carries its session, step, time, where it matched (`matched_in`), a score that orders
the hits of that search, the session's kind, a snippet of the passage that matched, and a `ref`
that `read` opens. `--since` and `--until` bound it, and `--in message` keeps to what was said.
Automated audit sessions (`turn_audit`) are left out, as `find` and `sessions` leave them out,
because an audit quotes the work it reviews and would outrank it. `--kind all` brings them
back, and the output names the kinds it left out.

`find` is for an exact identifier, path, or error string, and for every place it came up. It
scans step messages, tool arguments, and whole tool results, and returns the steps that hold
every term as typed, newest first.

What `search` doesn't do, so that you know when to reach for `find`:

- It doesn't match a misspelled word, a phrase in quotes, or a boolean operator. Stemming and
  stop words are English.
- It doesn't split text that is written without spaces between words, such as Chinese or
  Japanese. A word is a run of letters and digits, so such text matches only when you type the
  whole run. A run longer than 255 characters isn't indexed at all.
- It doesn't index the middle of a tool result longer than 2,000 characters. `find` reads all
  of it. `ATIF_SQL_TEXT_INDEX_RESULT_CHARS` moves that cap, and `0` indexes whole results.
- It doesn't rank by meaning. `search --mode hybrid` fuses this ranking with the embeddings of
  the next section, and `search --mode dense` ranks by them alone.
- It doesn't work without the text index. `search` then exits 2 and names the command that
  builds it: `atif-sql lake rebuild`, or `atif-sql materialize` once a lake exists. Building it
  needs DuckDB's `lance` extension, the download of step 3, which DuckDB doesn't publish
  for macOS on Intel, Windows on ARM, or musl Linux. There, `find` is the search, and the
  error says so.

## Search by meaning

Two modes of `search` match meaning, once `embed` has turned step messages into vectors. Both
embed your text first.

- `search --mode hybrid` is for a question worded differently from the passage. It keeps the
  ranking by words and lets meaning move a step up a few places when its message is also close
  to your text; the best match by words stays first. Steps found by meaning alone come after
  the ones that hold your words, so they show when few steps do. Each hit's `arms` says which
  ranking found it. It doesn't find an answer that shares no word with your text when many
  other steps hold your words, and it never ranks a tool result by meaning.
- `search --mode dense` is for a question that shares no word with the passage. It returns the
  step messages closest in meaning, and it always returns some, however far they are, so read
  the similarity it prints before you trust a hit.

The embedding model runs on your machine or at a hosted provider. Your history's own
embeddings decide which, unless one variable names it, and
[Pick an embedding provider](#pick-an-embedding-provider) lists the providers.

### On your machine, free

The local provider runs Google's
[EmbeddingGemma 2](https://huggingface.co/google/embeddinggemma-2) on this machine. Step text
and queries stay local, and nothing is billed. A history uses this provider unless it already
holds embeddings from a hosted provider or `ATIF_SQL_EMBED_PROVIDER` names one.

1. Install atif-sql with its `local` extra. It adds ONNX Runtime, which runs the
   model, and three libraries beside it: 164 MB of packages on Linux.

   ```bash
   uv tool install 'atif-sql[local]'
   ```

2. Preview the run. The plan names the provider, the model, the vector width, and the store,
   and counts the steps it would embed. It loads no model and downloads nothing.

   ```bash
   atif-sql embed --limit 200 --dry-run
   ```

3. Check the plan's `provider`. It reads `gemma` for a history with no embeddings yet. If it
   names a hosted provider, the history already holds that provider's embeddings or the
   variable names it, and this line selects the local provider in its place. Put it in your
   shell profile, so that your agent's commands get it too.

   ```bash
   export ATIF_SQL_EMBED_PROVIDER=gemma
   ```

4. Embed up to 200 steps that have no vector yet. The first run needs the network: it downloads
   the model, 207 MB, into `~/.atif-sql/models`, and DuckDB's `lance` extension, which stores
   the vectors, unless step 3 of the quick start installed it already: 93 MB to download and
   317 MB on disk on Linux x86_64. Later runs read both from disk and reach no network. On a
   CPU, embedding takes time that grows with the number of steps, so start with a limit like
   this one before you embed a large history.

   ```bash
   atif-sql embed --limit 200
   ```

5. Search. Each hit carries the step's opening text, `sim` (cosine similarity, higher is
   closer), and a `ref` that `read` opens. `uuid` is the id of the source record the step was
   built from.

   ```bash
   atif-sql search --mode dense 'wrong port in the test configuration' -k 2
   ```

```text
uuid     | session_id                           | snippet                                                                                                                  | sim                | step_id | ts                       | source | kind        | ref
---------+--------------------------------------+--------------------------------------------------------------------------------------------------------------------------+--------------------+---------+--------------------------+--------+-------------+------------------------------------------------------------------
3f6c-a-7 | 3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001 | Fixed. The settings pointed at port 8443 and the test stub listens on 9443, so the client never connected. I changed th… | 0.8447733521461487 | 7       | 2026-12-08T17:55:14.000Z | agent  | interactive | atif://projects-cd23c3e6/3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001#7-7
3f6c-a-4 | 3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001 | The settings point at port 8443. Checking which port the test stub listens on.                                           | 0.8417955636978149 | 4       | 2026-12-08T17:54:41.000Z | agent  | interactive | atif://projects-cd23c3e6/3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001#4-4
(2 rows)
```

`embed` reaches only the steps you give it a scope for, so run it again, or with `--all`, to
cover more of the history. The width is 768 by default. `ATIF_SQL_OUTPUT_DIMENSION` takes 512,
256, or 128 for a smaller store at some cost in ranking quality, and a store keeps the width it
was written at.

### With a hosted provider, paid

With `ATIF_SQL_EMBED_PROVIDER` set to a hosted provider, or on a history that already holds
embeddings from one hosted provider, both commands call that provider. `embed` sends step
messages there, `search` in its `hybrid` and `dense` modes sends the text you type, and each
call bills the account behind your credential. A `search` in its default mode stays free. This
route needs no model download, and it needs three things:

- The provider's credential in your environment, from the table under
  [Pick an embedding provider](#pick-an-embedding-provider). The `cohere` provider also needs
  access to Cohere Embed v4 on Amazon Bedrock in `us-east-1`, or in the Region
  `ATIF_SQL_REGION` names.
- For the `cohere-api` provider, the `cohere` extra: `uv tool install 'atif-sql[cohere]'`. The
  other hosted providers need no extra.
- DuckDB's `lance` extension, the download that step 3 of the quick start makes. Where
  that step did not install it, the first real `embed` run fetches it.

```bash
export ATIF_SQL_EMBED_PROVIDER=google    # or cohere, openai, cohere-api
export GEMINI_API_KEY='<your key>'
atif-sql embed --limit 100 --dry-run     # free: the plan, the provider, the model, and the store
atif-sql embed --limit 100               # costs money: embeds up to 100 steps that have no vector yet
atif-sql search --mode dense 'wrong port in the test configuration' -k 2    # costs one query embedding
atif-sql search --mode hybrid 'wrong port in the test configuration' -k 2   # costs one query embedding
```

Step messages are session text. On Google's free tier they fall under the terms that
[Pick a model host](#pick-a-model-host) describes. With no key set for a vendor's API, a real
`embed` run exits 78 and names the variable before it reads the history or writes a store.

Each provider keeps its own store in the corpus: `embeddings_lance_gemma_q4` for the local
provider, `embeddings_lance` for `cohere`, and `embeddings_lance_openai`,
`embeddings_lance_google`, and `embeddings_lance_cohere_api` for `openai`, `google`, and
`cohere-api`. The vector spaces stay apart, and a search that embeds reads the store of the provider selected
when it runs. The columns it prints are the same under each. Under the local provider a hybrid
search counts a step as found by meaning only when its similarity clears a floor, so it can
come back empty; under a hosted provider it has no such floor.

Next, [Use it with your agent](with-your-agent.md) has the guide your agent follows,
[Ready-made questions](ready-made-questions.md#ready-made-questions) lists the questions that need no SQL, and
[What you can do](what-you-can-do.md) lists every task with its command.

---
title: Quick start
description: Install atif-sql, convert your Claude Code and Codex sessions, and give your agent the guide. Then search the history, ranked and free, or by meaning with a model on your machine.
sidebar:
  order: -7
---

GENERATED-README-SECTION quick-start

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

1. Install atif-sql with its one optional extra, `local`. It adds ONNX Runtime, which runs the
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
[Ready-made questions](ready-made-questions.md) lists the questions that need no SQL, and
[What you can do](what-you-can-do.md) lists every task with its command.

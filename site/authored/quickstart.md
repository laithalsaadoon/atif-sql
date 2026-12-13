---
title: Quick start
description: Install atif-sql, convert your Claude Code and Codex sessions, and give your agent the guide. Then search by meaning with a model on your machine.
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

`materialize --agent codex` reads `$CODEX_HOME/sessions` (`~/.codex/sessions` by default). Codex
can also store an old rollout zstd-compressed, as `rollout-*.jsonl.zst`. Reading that form needs
atif-sql 0.10.0 or later, and `atif-sql --version` prints yours.

## Search by meaning

Your agent finds a passage in one of two ways. `find` matches words: it scans step messages,
tool arguments, and tool results, and returns the steps that hold every term, newest first.
`search` matches meaning: it embeds your text and returns the step messages closest to it, once
`embed` has turned step messages into vectors. The embedding model runs on your machine or on
Amazon Bedrock. Your history's own embeddings decide which, unless one variable names it.

### On your machine, free

The local provider runs Google's
[EmbeddingGemma 2](https://huggingface.co/google/embeddinggemma-2) on this machine. Step text
and queries stay local, and nothing bills an AWS account. A history uses this provider unless
it already holds embeddings from Cohere.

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
   reads `cohere`, the history already holds Cohere embeddings, and this line selects the local
   provider in their place. Put it in your shell profile, so that your agent's commands get it
   too.

   ```bash
   export ATIF_SQL_EMBED_PROVIDER=gemma
   ```

4. Embed up to 200 steps that have no vector yet. The first run needs the network: it downloads
   the model, 207 MB, into `~/.atif-sql/models`, and DuckDB's `lance` extension, which stores
   the vectors: 93 MB to download and 317 MB on disk on Linux x86_64. Later runs read both from disk and reach no network. On a CPU,
   embedding takes time that grows with the number of steps, so start with a limit like this
   one before you embed a large history.

   ```bash
   atif-sql embed --limit 200
   ```

5. Search. Each hit carries the step's opening text, `sim` (cosine similarity, higher is
   closer), and a `ref` that `read` opens. `uuid` is the id of the source record the step was
   built from.

   ```bash
   atif-sql search 'wrong port in the test configuration' -k 2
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

### On Bedrock, paid

With `ATIF_SQL_EMBED_PROVIDER=cohere` set, or on a history that already holds Cohere
embeddings, both commands call Cohere Embed v4 on Amazon Bedrock. `embed` sends step
messages there, `search` sends the text you type, and each call bills your AWS account. This
route needs no model download and no extra, and it needs three things:

- AWS credentials in your environment.
- Access to Cohere Embed v4 on Bedrock in `us-east-1`, or in the region `ATIF_SQL_REGION` names.
- The same 93 MB download of DuckDB's `lance` extension, which the first real `embed` run
  fetches.

```bash
export ATIF_SQL_EMBED_PROVIDER=cohere
atif-sql embed --limit 100 --dry-run     # free: the plan, the provider, the model, and the store
atif-sql embed --limit 100               # costs money: embeds up to 100 steps that have no vector yet
atif-sql search 'wrong port in the test configuration' -k 2    # costs one query embedding
```

Each provider keeps its own store. Gemma writes `embeddings_lance_gemma_q4` beside Cohere's
`embeddings_lance`, so the two vector spaces never mix, and `search` reads the store of the
provider selected when it runs. The columns `search` prints are the same under both.

Next, [Use it with your agent](with-your-agent.md) has the guide your agent follows,
[Ready-made questions](ready-made-questions.md) lists the questions that need no SQL, and
[What you can do](what-you-can-do.md) lists every task with its command.

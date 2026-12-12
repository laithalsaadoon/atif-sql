---
title: Quick start
description: Install atif-sql, convert your Claude Code and Codex sessions, and ask your first questions, free and without calling a model. Then keep both agents in one lake and search by meaning.
sidebar:
  order: -6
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

`find` matches words. `search` finds steps that mean something similar, after `embed` has turned
step messages into vectors. With the default provider, both commands call Cohere Embed v4 on
Amazon Bedrock, so they cost money and need three things:

- AWS credentials in your environment.
- Access to Cohere Embed v4 on Bedrock in `us-east-1`, or in the region `ATIF_SQL_REGION` names.
- A 242 MB download of DuckDB's `lance` extension, which stores the vectors. The first real
  `embed` run fetches it.

```bash
atif-sql embed --limit 100 --dry-run     # free: the plan, the provider, the model, and the store
atif-sql embed --limit 100               # costs money on Bedrock: embeds up to 100 steps that have no vector yet
atif-sql search 'wrong port in the test configuration' -k 2    # costs one query embedding: the 2 nearest steps
```

Each hit carries the step's opening text, `sim` (cosine similarity, higher is closer), and a
`ref` that `read` opens. `uuid` is the id of the source record the step was built from. This
output came from the local provider, which the next section describes and which prints the same
columns as the Bedrock one.

```text
uuid     | session_id                           | snippet                                                                                                                  | sim                | step_id | ts                       | source | kind        | ref
---------+--------------------------------------+--------------------------------------------------------------------------------------------------------------------------+--------------------+---------+--------------------------+--------+-------------+------------------------------------------------------------------
3f6c-a-7 | 3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001 | Fixed. The settings pointed at port 8443 and the test stub listens on 9443, so the client never connected. I changed th… | 0.8447733521461487 | 7       | 2026-12-08T17:55:14.000Z | agent  | interactive | atif://projects-cd23c3e6/3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001#7-7
3f6c-a-4 | 3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001 | The settings point at port 8443. Checking which port the test stub listens on.                                           | 0.8417955636978149 | 4       | 2026-12-08T17:54:41.000Z | agent  | interactive | atif://projects-cd23c3e6/3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001#4-4
(2 rows)
```

### Search without sending text off the machine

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

Next, [What you can do](what-you-can-do.md) lists every task with its command, and
[Use it with your agent](with-your-agent.md) has the guide to paste into your agent's
instructions.

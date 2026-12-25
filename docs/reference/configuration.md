# atif-sql · Configuration

This page lists every environment variable the `atif-sql` command reads. Each row gives the default
and the commands that read the variable. Every exit code follows, with what clears it. The flags
are in the [CLI reference](cli.md).

## How a setting is resolved

A flag wins over an environment variable, an environment variable wins over a line in a `.env`
file, and that line wins over the default.

- **A `.env` file in the working directory is read.** The five settings classes each set
  `env_file=".env"` (`packages/atif-corpus/src/atif_corpus/infrastructure/settings.py:93`,
  `packages/atif-duck/src/atif_duck/infrastructure/lake_settings.py:42`,
  `packages/atif-embed/src/atif_embed/infrastructure/settings.py:140`,
  `packages/atif-models/src/atif_models/infrastructure/settings.py:50`,
  `packages/atif-analytics/src/atif_analytics/infrastructure/settings.py:73`). A project whose
  `.env` holds an `ATIF_SQL_` line therefore changes which corpus a command reads or which provider
  it calls when `atif-sql` runs from that directory. Run `atif-sql status` there to see the roots in
  force.
- **The variables under [The command line](#the-command-line) come from the process environment
  only.** The CLI reads them itself, so a `.env` line doesn't set them.
- **An unknown `ATIF_SQL_` name is ignored**, in the environment and in `.env` alike. A misspelled
  variable changes nothing and prints nothing. `ATIF_SQL_HNSW_METRIC` is one such name: no command
  reads it (`packages/atif-embed/src/atif_embed/infrastructure/settings.py:205-211`).

## Which corpus a command reads

Three variables decide it, and they aren't interchangeable.

- `ATIF_SQL_AGENT` picks the agent, `claude-code` or `codex`, and with it a pair of defaults: where
  session files are read from and which corpus they're written to. It is what `analyze`, `embed` and
  `search` read to reach the Codex corpus, because those three take no `--agent` flag:
  `ATIF_SQL_AGENT=codex atif-sql search 'flaky test'`.
- `ATIF_SQL_CORPUS_ROOT` names one corpus, the directory that holds `sessions/`. It wins over the
  agent's default (`packages/atif-corpus/src/atif_corpus/infrastructure/settings.py:110-130`).
- `ATIF_SQL_CORPUS_BASE` names the directory that holds every corpus. Only `lake rebuild` and
  `corpus slim` read it, to find corpora when no `--corpus-root` is given
  (`packages/atif-cli/src/atif_cli/lake.py:80-98`). It doesn't move where `materialize` writes.

Don't pin `ATIF_SQL_CORPUS_ROOT` when you keep both agents' history. A pinned root is one corpus,
and one corpus holds one agent. With it set, `--agent codex` and `ATIF_SQL_AGENT=codex` still
resolve to the pinned corpus: `materialize --agent codex` exits `78` because that corpus holds
Claude Code sessions (`packages/atif-cli/src/atif_cli/app.py:1244-1257`), the reading commands
answer from the Claude Code corpus, and the scheduled refresh skips its Codex pass
(`scripts/atif-sql-refresh.sh:977-981`). Leave it unset and each agent takes its own default, or
pass `--corpus-root` on the one call that needs another corpus.

## Corpus and sources

Fields of `CorpusSettings`, `packages/atif-corpus/src/atif_corpus/infrastructure/settings.py:88-108`.

| Variable | Default | What it controls | Read by |
| --- | --- | --- | --- |
| `ATIF_SQL_AGENT` | `claude-code` | The agent whose history a command works on: `claude-code` or `codex`. `--agent` overrides it where a command has the flag. | Every command that opens a corpus. `convert` reads it from the process environment only. |
| `ATIF_SQL_SOURCE_ROOT` | `~/.claude/projects`, or `projects` under `CLAUDE_CONFIG_DIR`. For Codex, `~/.codex/sessions`, or `sessions` under `CODEX_HOME`. | Where session files are read from. For Claude Code it doesn't move the default corpus root, which follows `CLAUDE_CONFIG_DIR`. For Codex it does: the default corpus root is named from the source root, so the variable also moves the corpus that every command reads (`packages/atif-corpus/src/atif_corpus/infrastructure/settings.py:124-130`). The `--source-root` flag moves both for either agent. | `materialize`, `status`. For Codex, every command that opens a corpus. |
| `ATIF_SQL_CORPUS_ROOT` | `~/.atif-sql/corpus/projects-<suffix>` for Claude Code, where the suffix is eight hex digits of a hash of the source root. `~/.atif-sql/corpus/codex` for Codex with the default `CODEX_HOME`, and `sessions-<suffix>` with another. | The one corpus a command reads or writes. `--corpus-root` overrides it. | Every command that opens a corpus |
| `ATIF_SQL_QUIESCE_SECONDS` | `300` | How long a session's files must sit unchanged before the session is converted. `--quiesce-seconds` overrides it. | `materialize`, `status` |
| `ATIF_SQL_MATERIALIZE_WORKERS` | The CPU count, at most `8` | Processes that convert sessions. `1` converts in the calling process. `--workers` overrides it. | `materialize` |

## The lake

Fields of `LakeSettings`, `packages/atif-duck/src/atif_duck/infrastructure/lake_settings.py:39-102`.
The defaults for the batch sizes, the workers and the lock are at
`packages/atif-duck/src/atif_duck/infrastructure/lake.py:150-165`.

| Variable | Default | What it controls | Read by |
| --- | --- | --- | --- |
| `ATIF_SQL_LAKE_ROOT` | `~/.atif-sql/lake` | The lake directory. One lake holds every corpus. `--lake-root` overrides it on the `lake` commands and `corpus slim`. | Every command that reads or writes the lake |
| `ATIF_SQL_CORPUS_BASE` | `~/.atif-sql/corpus` | The directory searched for corpora when no `--corpus-root` is given. Each child that holds `sessions/` is a corpus. | `lake rebuild`, `corpus slim` |
| `ATIF_SQL_LAKE_SYNC_BATCH_SIZE` | `64` | Sessions per lake transaction when `materialize` writes what it converted. | `materialize` |
| `ATIF_SQL_LAKE_LOAD_BATCH_SIZE` | `512` | Sessions per lake transaction when a whole corpus is loaded or compared. | `lake rebuild`, `lake verify`, `corpus slim`, `materialize` |
| `ATIF_SQL_LAKE_STAGE_WORKERS` | The CPU count, at most `4` | Processes that prepare a batch of sessions while the lake loads it. `1` prepares in the loading process. | `lake rebuild`, `lake verify`, `corpus slim`, `materialize` |
| `ATIF_SQL_LAKE_LOCK_TIMEOUT_SECONDS` | `600` | Seconds a lake writer waits for another writer before it gives up. | `materialize`, `lake rebuild`, `lake compact` |
| `ATIF_SQL_LAKE_EXPIRE_DAYS` | `30` | Age in days past which `lake compact` expires a snapshot. `--expire-older-than-days` overrides it. | `lake compact` |
| `ATIF_SQL_TEXT_INDEX_RESULT_CHARS` | `2000` | The most characters of one tool result that the text index reads, the index `search` ranks. The note under the table has the rest. | `materialize`, `lake rebuild`, `lake compact`, `lake verify`, `status`, `lake status`, `search` |
| `ATIF_SQL_AUTHOR_PREFIX_RULES` | No rules | Openings of user-role text that your own tooling writes, each with the author it is, as a JSON array of `[author, prefix]` pairs. The note under the table has the rest. | `query`, `find`, `sessions`, `search`, `analyze`, and the commands that write the text index |

**`ATIF_SQL_TEXT_INDEX_RESULT_CHARS`.** A longer result is indexed by its opening (three quarters of
the cap, less the line break that joins the two) and its ending (one quarter): 1,499 and 500
characters at the default. `0` indexes whole results, so the index grows with the length of every
tool output. The index records the value it was built with, so a change makes it `behind` and the
next `materialize` rebuilds it. Set it where every command that writes the lake reads it, such as
the crontab and the shell together: a pass that reads another value rebuilds the whole index.
Messages and tool arguments are always indexed whole, apart from a run of letters and digits longer
than 255 characters, which the index drops.

**`ATIF_SQL_AUTHOR_PREFIX_RULES`.** `step_author` decides who wrote a user-role step by how its text
opens. The built-in table holds the openings Claude Code and Codex write themselves: hook feedback,
task notifications, command wrappers, context injections. Text that your own tooling puts in the
user role is in no table until you name it here. The usual case is a hook that starts a second
session to audit a turn: name the opening of its prompt, and each such session becomes a
`turn_audit`, the kind `find`, `sessions` and `search` leave out by default and `analyze` reviews
as an audit.

```sh
export ATIF_SQL_AUTHOR_PREFIX_RULES='[["audit_prompt", "Audit the turn below"]]'
```

Each pair is an author (`human`, `stop_hook`, `task_notification`, `harness` or `audit_prompt`) and
the text a message opens with once its leading whitespace is stripped. Your rules are tried in the
order written, before the built-in ones. No built-in rule gives `audit_prompt`, so with no such
rule here no session is a `turn_audit`. A value that is not an array of such pairs is refused before
any session is read (exit 64, naming the variable), and an empty value is no rules, the same as leaving
the variable unset. The text index records the rules it was built with, so a change makes it
`behind` and the next `materialize` rebuilds it; set the variable where every command reads it, the
crontab and the shell together.

Upgrading from 0.12.0: that release has a built-in rule for one audit prompt and ignores this
variable. With the variable unset after the upgrade, a session that such a prompt opens is a
`one_shot_job`: `find`, `sessions` and `search` list it by default, and `analyze` reads it as a
job. Set the variable before you upgrade, in the crontab and the shell, to the opening your own
audit prompt has, and those sessions keep the kind `turn_audit`.

## Embeddings

Fields of `EmbedSettings`, `packages/atif-embed/src/atif_embed/infrastructure/settings.py:135-211`.
`embed` writes with them, `search` embeds its query with them in its `hybrid` and `dense` modes, and `query` and `status` use them to
find the store.

Five providers embed. `gemma` runs EmbeddingGemma 2 on this machine through ONNX Runtime: it is free,
sends nothing off the machine, and needs the `local` extra (`uv tool install 'atif-sql[local]'`).
Each of the other four sends the text it embeds to a hosted model and bills the account behind the
credential.

| Provider | Model when `ATIF_SQL_EMBED_MODEL_ID` is unset | Width: the default, then what it takes | Store directory under the corpus root | Model recorded in the store | Credential | Install |
| --- | --- | --- | --- | --- | --- | --- |
| `gemma` | EmbeddingGemma 2, from `ATIF_SQL_GEMMA_MODEL_ID` | 768; 768, 512, 256, or 128 | `embeddings_lance_gemma_q4` under `q4`, `embeddings_lance_gemma` under `fp32` | See `ATIF_SQL_GEMMA_VARIANT` | None | `atif-sql[local]` |
| `cohere` | Cohere Embed v4 on Amazon Bedrock, `global.cohere.embed-v4:0` | 1024; 256, 512, 1024, or 1536 | `embeddings_lance` | `global.cohere.embed-v4:0` | AWS credentials | The default install |
| `openai` | `text-embedding-3-large` on the OpenAI API | 1024; any width from 256 to 3072 | `embeddings_lance_openai` | `openai:text-embedding-3-large` | `OPENAI_API_KEY` | The default install |
| `google` | `gemini-embedding-2` on the Gemini API | 768; any width from 128 to 3072 | `embeddings_lance_google` | `google:gemini-embedding-2` | `GOOGLE_API_KEY` or `GEMINI_API_KEY` | The default install |
| `cohere-api` | `embed-v5.0-pro` on the Cohere API | 1024; 256, 512, 768, 1024, 1536, or 2048 | `embeddings_lance_cohere_api` | `cohere-api:embed-v5.0-pro` | `CO_API_KEY` | `atif-sql[cohere]` |

The rows are the provider table in
`packages/atif-embed/src/atif_embed/domain/provider_table.py`. `cohere` and `cohere-api` are two
providers with a store each: one calls Cohere Embed v4 through Amazon Bedrock and the other calls
Cohere's own API.

**Which provider runs when `ATIF_SQL_EMBED_PROVIDER` is unset.** The corpus decides. A corpus that
already holds one paid provider's store uses that provider. A corpus that holds no paid provider's
store uses `gemma`, a corpus with no store included. So a run is paid only where a store or the
variable says so, and a corpus keeps the paid provider that embedded it. A corpus that holds stores
from two or more paid providers decides nothing: `embed` and a `search` that embeds its query exit
`78` and name the providers until the variable names one, and `status` prints
`"vector_search": "provider_undecided"`. A key in the environment never selects a provider. The
same holds for `ATIF_SQL_GEMMA_VARIANT`: a corpus that already holds the `fp32` store,
`embeddings_lance_gemma`, uses `fp32`, and every other corpus uses `q4`. `atif-sql embed --dry-run`
and `atif-sql status --format json` print the provider a command would use.

- **What counts as a store.** One that vectors have been written to. A directory that a dry run
  left decides nothing, and neither does an empty dataset, which is what a run that embedded
  nothing leaves (a `cohere` run with no AWS credentials, for one).
- **`ATIF_SQL_LANCE_URI`.** The directory's name says nothing about who wrote it, so the model
  recorded in the store decides. Reading it needs DuckDB's `lance` extension. When the store holds
  vectors and can't be read, nothing is guessed: a real `embed` run installs the extension first,
  `embed --dry-run` and `search` exit `78` and say to run `atif-sql embed --install-extension` or to
  set `ATIF_SQL_EMBED_PROVIDER`, and `status` prints `"embed_provider": null`.
- **`--all-corpora`.** One read uses one provider, decided from every corpus the lake holds and
  never from which corpus is selected: a paid provider only when every corpus that holds a store
  holds that one provider's, and `gemma` otherwise, so a mix never bills. When one corpus alone
  holds a store, it decides as it does on its own. `fp32` is used only when every local
  store is `fp32`. A corpus whose vectors were written by another provider or variant is left out,
  and one warning on standard error names the corpora read, each one left out, and the variable
  that reads it.

The rule is stated in `packages/atif-embed/src/atif_embed/domain/provider_default.py` and applied by
`EmbedSettings.for_corpus`
(`packages/atif-embed/src/atif_embed/domain/provider_default.py:44-81`,
`packages/atif-embed/src/atif_embed/infrastructure/settings.py:229-256`).

| Variable | Default | What it controls | Read by |
| --- | --- | --- | --- |
| `ATIF_SQL_EMBED_PROVIDER` | Decided by the corpus's stores, `gemma` when it has none | Which embedder runs: `gemma` on this machine, or one of the four paid providers in the provider table (`cohere`, `openai`, `google`, `cohere-api`). Each provider has its own store. A provider selected without its extra (`local` for `gemma`, `cohere` for `cohere-api`) exits `78` with the install command as the hint, and so does a vendor API whose key isn't set, with the variable to set. | `embed`, `search`, `query`, `status` |
| `ATIF_SQL_REGION` | `us-east-1` | The AWS Region of the Bedrock endpoint that `embed` and `search` in its `hybrid` and `dense` modes call under the `cohere` provider. The account needs access to the embedding model there. The default model id is a `global.` inference profile, so Bedrock may run the request in another Region. No other provider reads it. | `embed`, `search` under `cohere` |
| `ATIF_SQL_EMBED_MODEL_ID` | Unset, so the selected provider's own model, in the provider table | The model a paid provider embeds with: a Bedrock model id under `cohere`, the vendor's model name under `openai`, `google` and `cohere-api`. A store records the model that wrote it and refuses another's vectors. `gemma` reads `ATIF_SQL_GEMMA_MODEL_ID` instead. | `embed`, `search`, `query` |
| `ATIF_SQL_OUTPUT_DIMENSION` | The selected provider's default width, in the provider table | The vector width. Each provider takes the widths its row of the table lists. Another value exits `64`. | `embed`, `search`, `query`, `status` |
| `ATIF_SQL_EMBEDDING_TYPE` | `int8` | How Cohere on Bedrock returns document vectors: `int8`, `float`, `uint8`, `binary`, or `ubinary`. A query is always embedded as `float`. The `openai`, `google` and `cohere-api` providers return floats and don't read it. | `embed` under `cohere` |
| `ATIF_SQL_BATCH_SIZE` | `96`. Unset, each paid provider's own request size | The most texts in one request to a paid provider. Unset, each provider uses its own: 96 for `cohere` and `cohere-api`, 64 for `openai`, 100 for `google`. A value set here lowers that and never raises it. The same variable also sets how often `analyze` writes its rows; see [Analysis stages](#analysis-stages). | `embed` under a paid provider, `analyze` |
| `ATIF_SQL_EMBED_CONCURRENCY` | `8`. Unset, each paid provider's own | Requests to a paid provider in flight at once. Unset, each provider uses its own: 8 for `cohere`, 4 for `openai`, 2 for `google` and `cohere-api`. A value set here is used as given. | `embed` under a paid provider |
| `ATIF_SQL_GEMMA_VARIANT` | Decided by the corpus's stores, `q4` when it has no `fp32` store | Which weights the local model runs with. `q4` holds 4-bit weights and is a 207 MB download. `fp32` holds the published weights, is a 1,117 MB download, and writes the same vectors as a local store written through PyTorch, so it reads and extends such a store. The two write different vector spaces: each has its own store and its own recorded model, `google/embeddinggemma-2:q4@daa72c51` and `google/embeddinggemma-2`. Sizes are the files' sizes on the Hugging Face API, `tokenizer.json` included. | `embed`, `search`, `query`, `status` under `gemma` |
| `ATIF_SQL_GEMMA_MODEL_ID` | `onnx-community/embeddinggemma-2-ONNX` | The Hugging Face repository the local model's ONNX files download from. Vectors from another repository are recorded under that repository's name. | `embed`, `search`, `query` under `gemma` |
| `ATIF_SQL_GEMMA_REVISION` | A pinned commit of that repository | The revision the local model loads, pinned so a later upload can't change the vectors of an existing store. Its first eight characters are part of the recorded model (after `@`), so a store refuses vectors from another revision. One recorded model carries no revision: `google/embeddinggemma-2`, which `fp32` writes at the pinned revision, because that is what a store written through PyTorch holds. | `embed`, `search` under `gemma` |
| `ATIF_SQL_GEMMA_MODEL_DIR` | `~/.atif-sql/models` | Where the local model's files are kept, as plain files under one directory per repository and revision. A file already there is never downloaded again. | `embed`, `search` under `gemma` |
| `ATIF_SQL_GEMMA_DEVICE` | `auto` | Where the local model runs: `auto`, `cpu`, or `cuda`. `auto` takes CUDA when the installed ONNX Runtime build offers it, which means `onnxruntime-gpu` was installed in place of the `onnxruntime` package the `local` extra brings, and the CPU otherwise. `mps` is accepted and runs on the CPU with a warning. | `embed`, `search` under `gemma` |
| `ATIF_SQL_GEMMA_THREADS` | `4` | CPU threads one local forward pass may use, capped at the machine's CPU count. | `embed`, `search` under `gemma` |
| `ATIF_SQL_GEMMA_MAX_TOKENS` | `2048` under `q4`, `8192` under `fp32` | The most tokens of one text the local model reads; a longer text is cut there, and the run warns with the count. 8,192 is the model's window, and a higher value is refused. `fp32` keeps the window because a store written through PyTorch was embedded with it. The memory one text takes grows with the square of its length: on the CPU under `q4`, a text at 2,048 tokens took 1.0 GB and one at the full window took 6.5 GB (measured 2026-12-13 on Linux x86_64). The cap is not part of the recorded model: a text cut sooner is a vector for less of the same text, in the same vector space, so rows written under two caps rank together and a changed cap applies to the rows embedded after it. | `embed`, `search` under `gemma` |
| `ATIF_SQL_GEMMA_BATCH_SIZE` | `32` | The most texts in one local forward pass. A pass also closes at 8,192 padded tokens, which is what bounds its memory. | `embed` under `gemma` |
| `ATIF_SQL_LANCE_URI` | The selected provider's store directory, in the provider table | One store directory for every corpus, provider, and variant. Set it only when one corpus and one provider are in use. | `embed`, `search`, `query`, `status` |

## Models for analysis

Fields of `LlmSettings`, `packages/atif-models/src/atif_models/infrastructure/settings.py:45-131`.
`analyze` reads them, and `status` reads them to report the model host. `analyze --no-dry-run`
is the one command that calls a model with them: a dry run, `status` and the other commands need
no model host.

**The host.** `ATIF_SQL_LLM_HOST` names who receives the calls of a real run and bills them.

| Host | What it is | Credential | Model families it serves |
| --- | --- | --- | --- |
| `bedrock` | Amazon Bedrock. The default. | The default credential chain of the AWS SDK, or a Bedrock API key in `AWS_BEARER_TOKEN_BEDROCK`. The account needs access to each model a run calls. | `openai`, `anthropic` |
| `openai` | The OpenAI API | `OPENAI_API_KEY` | `openai` |
| `anthropic` | The Anthropic API | `ANTHROPIC_API_KEY` | `anthropic` |
| `google` | The Gemini API | `GOOGLE_API_KEY` or `GEMINI_API_KEY` | `google` |

**The sizes.** A size is `small`, `medium`, `large`, or `xlarge`, and it names the same class of
model in every family (`packages/atif-models/src/atif_models/domain/registry.py`):

| Size | `openai` | `anthropic` | `google` |
| --- | --- | --- | --- |
| `small` | `gpt-6-luna` | `claude-haiku-5-5` | `gemini-3.5-flash-lite` |
| `medium` | `gpt-6.1-terra` | `claude-sonnet-5-6` | `gemini-4-hydrogen` |
| `large` | `gpt-6.2-sol` | `claude-opus-5-6` | `gemini-4-neon` |
| `xlarge` | `gpt-6.3-astra` | `claude-fable-5-2` | `gemini-4-carbon` |

Four more models answer to their names and to no size: `gpt-6.1-sol` and `gpt-6-astra`, on the
`openai` and `bedrock` hosts, and `claude-sonnet-5-5` and `claude-opus-5-5`, on the `anthropic`
and `bedrock` hosts.

**Claude Opus 5.6 on Amazon Bedrock.** Bedrock answers a call to `claude-opus-5-6` only from an
account whose data retention mode is `aws_review`, or from one approved for zero data retention.
Except for an account with that approval, it keeps that model's inputs and outputs for abuse
detection, for up to 30 days in Amazon-managed storage, where flagged traffic may receive human
review (the model's Bedrock card, read 2026-12-22). `large` in the
`anthropic` family is that model, so with `ATIF_SQL_LLM_FAMILY=anthropic` on `bedrock` the
perceived stage needs that mode. The card of `claude-opus-5-5` names no such mode, and
`ATIF_SQL_LLM_MODEL_PERCEIVED=claude-opus-5-5` keeps the stage on that model. The card of
`claude-fable-5-2`, the `xlarge` model that the conflicts stage calls in that family, asks for the
same mode with the same retention and names no zero data retention approval. On the `anthropic`
host both models need 30-day retention as well, unless the organization qualifies for zero data
retention, and a request that does not meet that is answered 400 (the page on API and data
retention in the Claude API docs, read 2026-12-23).

**A model by name.** Each stage has a model setting, `ATIF_SQL_LLM_MODEL_<STAGE>`, that wins over
its size. It takes a model's name from the table, or `host:name` to send that one stage to another
host: `anthropic:claude-sonnet-5-6` reviews on the Anthropic API while the other stages run on
`ATIF_SQL_LLM_HOST`. A bare name is looked up on `ATIF_SQL_LLM_HOST`. A name that host doesn't
serve exits `64` and names the hosts that do. A stage on a second host needs that host's
credential as well.

**Readiness.** `analyze --no-dry-run` checks that each host its stages call has a credential before
it reads a session, and exits `78` (`host_not_ready`) naming the host and the variable to set.
`atif-sql status` reports a host's readiness as `model host`. It reads only the key variables
and the keys written in the AWS files, and prints `not checked` for Amazon Bedrock when the
rest of the AWS credential chain would have to be asked.

| Variable | Default | What it controls |
| --- | --- | --- |
| `ATIF_SQL_LLM_HOST` | `bedrock` | Who receives the calls of a real `analyze` run and bills them: `bedrock`, `openai`, `anthropic`, or `google`. |
| `ATIF_SQL_LLM_FAMILY` | The host's own family: `openai` on `bedrock` | The model family of every stage that names a size: `openai`, `anthropic`, or `google`. A family the host doesn't serve exits `64` and names the hosts that do. |
| `ATIF_SQL_LLM_REGION` | `us-east-1` | The AWS Region of the Bedrock endpoint the stages call. Only the `bedrock` host reads it. The model ids there are `global.` inference profiles, so Bedrock may run a request in another Region. |
| `ATIF_SQL_LLM_CONCURRENCY` | `16` | Model calls in flight at once. |
| `ATIF_SQL_LLM_SIZE_CLASSIFY` | `small` | The size the classify stage runs on. |
| `ATIF_SQL_LLM_SIZE_CONFLICTS` | `xlarge` | The size the conflicts stage runs on. |
| `ATIF_SQL_LLM_SIZE_FRICTION` | `small` | The size the friction stage runs on. |
| `ATIF_SQL_LLM_SIZE_PERCEIVED` | `large` | The size the perceived stage runs on. |
| `ATIF_SQL_LLM_SIZE_NARRATE` | `small` | The size the narrate stage runs on. |
| `ATIF_SQL_LLM_MODEL_CLASSIFY` | Unset | One model for the classify stage, as `name` or `host:name`. It wins over the size and brings its own family. |
| `ATIF_SQL_LLM_MODEL_CONFLICTS` | Unset | One model for the conflicts stage, in the same forms, such as `gpt-6-astra`. |
| `ATIF_SQL_LLM_MODEL_FRICTION` | Unset | One model for the friction stage, in the same forms. |
| `ATIF_SQL_LLM_MODEL_PERCEIVED` | Unset | One model for the perceived stage, in the same forms. |
| `ATIF_SQL_LLM_MODEL_NARRATE` | Unset | One model for the narrate stage, in the same forms, such as `gpt-6.1-terra`. |
| `ATIF_SQL_LLM_EFFORT_NARRATE` | Unset, so the model's `high` | The reasoning effort of narrate calls: `none`, `low`, `medium`, `high`, `xhigh`, or `max`. |
| `ATIF_SQL_LLM_MODEL_REVIEW` | `claude-sonnet-5-6` where the host serves it | The model the review stage calls, as `name` or `host:name`, whatever the family. The note under the table has the default on each host. |
| `ATIF_SQL_LLM_SIZE_REVIEW` | `medium` | The size the review stage runs on when no model is named. |
| `ATIF_SQL_LLM_EFFORT_REVIEW` | Unset, so the model's `high` | The reasoning effort of review calls, with the same values as for narrate. |

**The review model's default.** The `bedrock` and `anthropic` hosts serve `claude-sonnet-5-6`, and
review calls it there. On `openai` and `google` the setting is unset, and review runs its size in
the host's family, as it does on any host when the value is empty: `gpt-6.1-terra` on `openai`,
`gemini-4-hydrogen` on `google`. To review with another vendor's model than the one that narrated,
name it with its host, such as `anthropic:claude-sonnet-5-6`, and give that host its key.

## Analysis stages

Fields of `AnalyticsSettings`,
`packages/atif-analytics/src/atif_analytics/infrastructure/settings.py:68-175`. Only `analyze` reads
them. `ATIF_SQL_CORPUS_ROOT` is a field of this class too, and its row is under
[Corpus and sources](#corpus-and-sources).

| Variable | Default | What it controls |
| --- | --- | --- |
| `ATIF_SQL_LLM_MAX_SESSIONS_PER_RUN` | `50` | The most sessions each stage takes in one run, newest first. `--max-sessions` overrides it, and the scheduled `llm` lane passes that flag, so the variable doesn't bound the lane. |
| `ATIF_SQL_LLM_MAX_COST_USD_PER_RUN` | `25.0` | The dollar ceiling of one run across every stage, checked against what the run has spent. `--max-cost-usd` overrides it, and the scheduled `llm` lane passes that flag, so the variable doesn't bound the lane. |
| `ATIF_SQL_FRICTION_MAX_CHARS` | `300` | The friction stage skips a human message longer than this many characters. |
| `ATIF_SQL_BATCH_SIZE` | `96` | Rows are written every four times this many, and at least every 256. `embed` reads the same variable as the most texts in one request to a paid provider. |
| `ATIF_SQL_SESSION_TEXT_TOTAL_MAX_CHARS` | `800000` | The most characters of one session a classify, conflicts or perceived call is sent. |
| `ATIF_SQL_SESSION_TEXT_TOOL_RESULT_BODIES` | `false` | Whether classify, conflicts and perceived are sent the text of tool results. When off, a result is sent as its size. |
| `ATIF_SQL_SESSION_TEXT_TOOL_RESULT_MAX_CHARS` | `50000` | The most characters of one tool result those stages are sent when bodies are on. |
| `ATIF_SQL_NARRATE_WINDOW_MAX_CHARS` | `30000` | The most rendered characters in one narration window. |
| `ATIF_SQL_NARRATE_WINDOW_MIN_CHARS` | `2000` | A window smaller than this runs on past a boundary. |
| `ATIF_SQL_NARRATE_CARRY_STEPS` | `6` | Steps of the previous window each narrate call is shown again. |
| `ATIF_SQL_NARRATE_CARRY_MAX_CHARS` | `4000` | The most characters of those carried steps. |
| `ATIF_SQL_NARRATE_TOOL_INPUT_CHARS` | `1200` | Characters of each tool call's arguments a narrate call is sent. |
| `ATIF_SQL_NARRATE_TOOL_RESULT_HEAD_CHARS` | `300` | Opening characters of each tool result a narrate call is sent. `0` sends the size only. |
| `ATIF_SQL_NARRATE_TOOL_RESULT_TAIL_CHARS` | `200` | Closing characters of each tool result a narrate call is sent. |
| `ATIF_SQL_NARRATE_TOOL_RESULT_FAILED_TAIL_CHARS` | `300` | Closing characters of a failed tool result, sent in place of the usual tail. |
| `ATIF_SQL_REVIEW_ROUTE` | `narration` | What a review reads first. `narration` reads the narrations and opens the windows a triage call names. `steps` reads every step and needs no narration. |
| `ATIF_SQL_REVIEW_MAX_WINDOWS` | `8` | The most windows one session's review opens on the `narration` route. |
| `ATIF_SQL_REVIEW_ALWAYS_LAST_WINDOW` | `true` | Whether the last main-chain window is opened even when triage didn't name it. |
| `ATIF_SQL_REVIEW_CALL_MAX_CHARS` | `40000` | The most rendered characters of steps in one review call. |
| `ATIF_SQL_REVIEW_TOOL_INPUT_CHARS` | `2000` | Characters of each tool call's arguments a review call is sent. |
| `ATIF_SQL_REVIEW_TOOL_RESULT_HEAD_CHARS` | `1500` | Opening characters of each tool result a review call is sent. |
| `ATIF_SQL_REVIEW_TOOL_RESULT_TAIL_CHARS` | `1500` | Closing characters of each tool result a review call is sent. |
| `ATIF_SQL_REVIEW_GOAL_FILE` | Unset | A plain-text file that says what you want from the agent. Its first 8,000 characters go into every review prompt. A path that is set and unreadable stops the run. |
| `ATIF_SQL_REVIEW_SKIP_KINDS` | `turn_audit` | Session kinds the review stage leaves out, separated by commas. |

Narrate and review send the opening and closing characters of every tool result to the model,
whatever `ATIF_SQL_SESSION_TEXT_TOOL_RESULT_BODIES` says. That setting governs the other three
stages that read transcripts.

## The command line

Read by the CLI from the process environment
(`packages/atif-cli/src/atif_cli/app.py:210-224`, `packages/atif-cli/src/atif_cli/app.py:4434-4444`).

| Variable | Default | What it controls | Read by |
| --- | --- | --- | --- |
| `ATIF_SQL_LOG_LEVEL` | `WARNING` | The lowest log level written to stderr, such as `INFO` or `DEBUG`. A value that isn't a level falls back to `WARNING` with a warning. | Every command |
| `ATIF_SQL_ALLOW_ROOT` | Unset | `1` lets the commands that refuse to run as root run anyway, with a logged warning. | `query`, `search`, `analyze`, `read`, `find`, `sessions`, `describe` |
| `ATIF_SQL_QUERY_MEMORY_LIMIT` | Derived from the host's memory | DuckDB's memory limit, as a size such as `6GB`. A malformed value exits `64`. | `query`, `read`, `find`, `sessions`, `describe` |
| `ATIF_SQL_QUERY_THREADS` | Derived from the memory limit | DuckDB's thread count. A malformed value exits `64`. | `query`, `read`, `find`, `sessions`, `describe` |
| `ATIF_SQL_QUERY_MAX_ROWS` | Unset, so no cap | The most rows a query writes. `--max-rows` overrides it, and `--max-rows 0` lifts it. | `query` |
| `ATIF_SQL_QUERY_MAX_CELL_CHARS` | Unset, so no cap | The longest cell a query writes before the middle is clipped. `--max-cell-chars` overrides it, and `--max-cell-chars 0` lifts it. | `query` |
| `ATIF_SQL_SEARCH_MODE` | Unset, so `lexical` | The mode `search` runs in when `--mode` is not given: `lexical`, `hybrid`, or `dense`. The note under the table says when that bills. | `search` |
| `ATIF_SQL_REFRESH_RUN_DIR` | `.run/` beside the refresh script | Where `cron status` looks for the lane locks and the log. Set it to the value the crontab sets. | `cron status` |

**`ATIF_SQL_SEARCH_MODE` and cost.** `lexical` calls no model. `hybrid` or `dense` makes a
`search` with no `--mode` embed its query, which is paid on a corpus whose embedding provider is a
paid one (`cohere`, `openai`, `google` or `cohere-api`). So a `search` with no `--mode` is certain
to be free only while the variable is unset or `lexical`. A value that names no mode exits `64`,
and the message does not repeat it.

## The scheduled refresh

Read by `scripts/atif-sql-refresh.sh`, the script behind the crontab block that
[`cron install`](cli.md#cron-install) prints. Set them in the crontab. The CLI reads none of them
except `ATIF_SQL_REFRESH_RUN_DIR`.

| Variable | Default | What it controls |
| --- | --- | --- |
| `ATIF_SQL_EXTRA_CONFIG_DIRS` | Unset | More Claude Code configuration directories, separated by colons. Each one is refreshed as a corpus of its own. |
| `ATIF_SQL_CODEX_CORPUS_ROOT` | Unset | Where the Codex pass writes when `ATIF_SQL_CORPUS_ROOT` is pinned. Without it, a pinned root makes the script skip Codex. |
| `ATIF_SQL_BEDROCK_TOKEN_FILE` | `~/.cache/bedrock-keys/current.token` | A file holding a Bedrock API key (a bearer token), read on every run, for a lane that calls Amazon Bedrock. With no file, the AWS default credential chain is used. |
| `ATIF_SQL_API_KEYS_FILE` | `~/.atif-sql/api-keys.env` | A file of API keys for a lane whose model host or embedding provider is a vendor's own API. The notes below give its format. |
| `ATIF_SQL_HOME` | The home directory of the invoking user | The home directory every lane resolves paths from. |
| `ATIF_SQL_USER` | The invoking user | The user name the lanes export. |
| `ATIF_SQL_REFRESH_RUN_DIR` | `.run/` beside the script | Where the lane locks and the log are kept. |
| `ATIF_SQL_REFRESH_LOG_MAX_SIZE` | `10M` | The log size past which the script rotates it. `off` never rotates. |
| `ATIF_SQL_REFRESH_LOG_KEEP` | `3` | Rotated log files kept, from 1 to 999. |
| `ATIF_SQL_REFRESH_MEMORY_MAX_<LANE>` | `24G` for `MATERIALIZE`, `8G` for `LLM`, `4G` for `COMPACT` | The memory ceiling of one lane, with the lane's name in capitals. `off` runs the lane without one. |
| `ATIF_SQL_REFRESH_COMPACT_MEMORY_LIMIT` | `2GiB` | The `--memory-limit` the `compact` lane passes to `lake compact`. |
| `ATIF_SQL_REFRESH_COMPACT_WAIT_SECONDS` | `1800` | How long the `compact` lane waits for a running `materialize` lane before it skips the night. |

The lanes pass their environment on to the CLI, so most variables on this page can be set in the
crontab. These are the exceptions:

- **A ceiling set in the crontab doesn't bound the `llm` lane.** `ATIF_SQL_LLM_MAX_SESSIONS_PER_RUN`
  and `ATIF_SQL_LLM_MAX_COST_USD_PER_RUN` change nothing there. The script passes
  `--max-sessions 1000000 --max-cost-usd 1000000` (`scripts/atif-sql-refresh.sh:949`), and a flag
  wins over its variable (`packages/atif-cli/src/atif_cli/app.py:3102-3105`). The script has no
  setting for either number. To bound the lane, change the two numbers on that line in your copy of
  the script, or leave the `llm` line out of the crontab and schedule `analyze` yourself with the
  ceiling on the line. The [`cron`](cli.md#cron) section shows such a line.
- Each lane sets `CLAUDE_CONFIG_DIR` and `ATIF_SQL_SOURCE_ROOT` for the corpus it is refreshing
  (`scripts/atif-sql-refresh.sh:1006-1007`).
- The Codex pass sets `ATIF_SQL_CORPUS_ROOT` to the value of `ATIF_SQL_CODEX_CORPUS_ROOT`, and
  clears it when that variable is unset (`scripts/atif-sql-refresh.sh:986-992`).
- Every lane clears `AWS_PROFILE` (`scripts/atif-sql-refresh.sh:269`). When the token file isn't
  empty, the lane exports `AWS_BEARER_TOKEN_BEDROCK` from it, over a value set in the crontab
  (`scripts/atif-sql-refresh.sh:366-370`).
- **The keys file holds one `NAME=value` line per key.** The names it takes are `OPENAI_API_KEY`,
  `ANTHROPIC_API_KEY`, `GOOGLE_API_KEY`, `GEMINI_API_KEY` and `CO_API_KEY`. The `materialize` and
  `llm` lanes read it on every run. The file must be a regular file that you own, closed to group
  and others (`chmod 600`), or it isn't read and the lane logs why. With no file at the default
  path, nothing is loaded and nothing is logged; a file that `ATIF_SQL_API_KEYS_FILE` names and
  that isn't there is logged on each run. The file is read as text and never run. The spaces around
  a value are removed. A value that opens with a quote runs to the next quote of the same kind, and
  a `#` comment may follow it. A value with no quotes is taken whole, so a comment after one, a
  quote that is never closed, or other text after a closing quote makes the line load nothing, and
  the lane logs that line's number. An empty value loads nothing. A byte-order mark before the
  first line is dropped. A line that names anything else is skipped and reported by its line
  number, never by its text. Inside a lane a key goes to `embed`, to `analyze --no-dry-run`, and to
  `status`, which reports whether it is set; the lane starts `materialize` and its other commands
  without one. The `compact` lane calls no model and is given no key. No lane writes a key's value
  to its log.
- **A key set in the keys file wins over the same name set in the crontab**, and a name the file
  leaves out keeps its crontab value. Keep keys out of the crontab all the same: `crontab -l`
  prints them.
- **Which host and which provider a lane calls come from the crontab.** `ATIF_SQL_LLM_HOST` and
  `ATIF_SQL_EMBED_PROVIDER` aren't secrets, so set each on a line of its own, ahead of the lane lines.
- **A lane that can't be served stops retrying or says so.** `embed` exits `78` for a provider with
  no key or one the vendor refuses, and the `materialize` lane then leaves embedding alone until the
  store, the provider, its install, its key, the keys file, or the embedding model or width set in
  the crontab changes. `analyze` exits `78` for a model host with no credential or with
  a named configuration fault, and the `llm` lane logs a `TERMINAL` line each day until someone
  acts.

## Variables this page leaves out

Two names are the refresh script's own: it sets `ATIF_SQL_REFRESH_IN_SCOPE` for itself when it
restarts under a memory ceiling, and `ATIF_SQL_CLI` is the hook its self-test uses to swap the
command. Three more belong to the contributor tasks in `mise.toml`: `ATIF_SQL_CITATIONS_BASE`,
`ATIF_SQL_DOCS_COMMIT`, and `ATIF_SQL_FUZZ_SECONDS`.

## Variables from other tools

| Variable | Whose | What `atif-sql` does with it |
| --- | --- | --- |
| `CLAUDE_CONFIG_DIR` | Claude Code | Its `projects` directory is the default source root, and the default corpus root is named from it. |
| `CODEX_HOME` | Codex | Its `sessions` directory is the default source root under `codex`. |
| `HF_HUB_OFFLINE` | Hugging Face | `1` makes the `gemma` provider fail in place of downloading when its model files aren't on disk. Once they are, no run reaches the network, whether or not the variable is set. |
| `AWS_PROFILE` and its kin | The AWS SDK | Its default chain finds the Amazon Bedrock credentials of the `bedrock` model host and the `cohere` embedding provider. The note below covers the Region. |
| `AWS_BEARER_TOKEN_BEDROCK` | Amazon Bedrock | A Bedrock API key. With it set, the `bedrock` model host is ready without AWS credentials. |
| `OPENAI_API_KEY` | The OpenAI SDK | The key of the `openai` model host and of the `openai` embedding provider. |
| `ANTHROPIC_API_KEY` | The Anthropic SDK | The key of the `anthropic` model host. |
| `GOOGLE_API_KEY`, `GEMINI_API_KEY` | The Google Gen AI SDK | The key of the `google` model host and of the `google` embedding provider. Either name serves, and `GOOGLE_API_KEY` wins when both are set. |
| `CO_API_KEY` | The Cohere SDK | The key of the `cohere-api` embedding provider. |

`atif-sql` has no `ATIF_SQL_` copy of a key. A key is read where a paid call is made: by
`analyze --no-dry-run` for a model host, and by `embed` and a `search` in its `hybrid` or `dense`
mode for a paid embedding provider. `status`, and the check before a paid run, read whether a key
is set and never its value. Every other command reads no key.

The Region of a Bedrock call doesn't come from `AWS_REGION`: it is `ATIF_SQL_REGION` for
embeddings and `ATIF_SQL_LLM_REGION` for analysis.

Each client is built with its vendor's own endpoint. So `ANTHROPIC_BASE_URL`,
`ANTHROPIC_BEDROCK_BASE_URL`, `ANTHROPIC_BEDROCK_MANTLE_BASE_URL`, `AWS_BEDROCK_BASE_URL`,
`OPENAI_BASE_URL`, `GOOGLE_GEMINI_BASE_URL`,
and `CO_API_URL`, set for another tool, don't move the calls `atif-sql` makes, and there is no
setting that sends them through a gateway. No call sends the headers that
`ANTHROPIC_CUSTOM_HEADERS` and `OPENAI_CUSTOM_HEADERS` name, and a client that would still send
one is refused with exit `78`. Some variables still reach a
client: `OPENAI_ORG_ID` and `OPENAI_PROJECT_ID`, which choose the organization and project a
key bills at OpenAI, and the proxy variables the HTTP libraries read, such as `HTTPS_PROXY`.
[SECURITY.md](https://github.com/laithalsaadoon/atif-sql/blob/main/SECURITY.md) has the full
list. On the `bedrock` host the endpoint is the one the AWS SDK resolves for `bedrock-runtime`,
so `AWS_ENDPOINT_URL_BEDROCK_RUNTIME`, `AWS_ENDPOINT_URL`, a profile's `endpoint_url`, and
`AWS_CA_BUNDLE` are honored. An endpoint setting that names another Region's public
`bedrock-runtime` host exits `78`.

## Exit codes

One table serves every command: `EXIT_CODES` at `packages/atif-cli/src/atif_cli/errors.py:30-84`.
A number is a contract: a kind can be added, and a number is never reassigned. On a terminal an
error prints as `[kind] message` and a `hint:` line. On a pipe, or with `--format json`, it prints
on stderr as one JSON object, `"error"` holding `kind`, `message` and `hint`
(`packages/atif-cli/src/atif_cli/output.py:564-578`).

| Code | Kind | What happened | What clears it |
| --- | --- | --- | --- |
| `0` | `ok` | The command did what was asked. An empty result is still `0`. | Nothing to clear. |
| `2` | `empty_session` | `convert` read a session with nothing to convert. | Nothing to clear. The session holds no step. |
| `2` | `no_embeddings` | `search` in its `hybrid` or `dense` mode, or `status --vector-probe`, found no stored vector. | Run `atif-sql embed --limit 500`, or `atif-sql embed --all` for everything. Both are free under `gemma` and bill under each of the other providers. `search --mode lexical` needs no vector. |
| `2` | `no_text_index` | `search` in its `lexical` or `hybrid` mode, or a `query` that calls `search_text` or `hybrid_search`, found no text index to rank, or DuckDB's `lance` extension isn't installed to read it. | Run the command the hint names; the notes under the table say what each one does. Neither calls a model. |
| `64` | `invalid_input` | A flag, a path, a value or a setting that can't be used, or an option the command doesn't have. | Correct the call or the variable the message names. `atif-sql COMMAND --help` lists the flags. |
| `64` | `parse_error` | `query` was given SQL that doesn't parse. | Correct the statement. |
| `64` | `ambiguous_session` | A session id prefix starts more than one id. The message lists them. | Give more of the id. |
| `65` | `catalog_error` | A view, macro or column the corpus doesn't have. | Run `atif-sql schema` for the names. For an `analytics` view, run `atif-sql analyze --no-dry-run` first. The `vss` view never gives this error: it is empty until `embed` has run. |
| `65` | `validation_error` | `convert` wrote a document the ATIF validator reports an error for; `ingest` refused at least one document; or `export` could not make the form asked for (`--to atif-events` for a session with no source archive, or a stored document the SDK cannot read). | For `convert`, report it: the `atif validate:` lines on stderr name what failed. For `ingest` and `export`, read the message, which names the file or the session and the reason. |
| `65` | `embedding_mismatch` | The embeddings store was written by another provider or model. | Set the provider, the model and the width back to what wrote the store, or delete the store and embed again. |
| `65` | `lake_mismatch` | `lake verify` or `corpus slim` found a session whose lake rows differ from its files. | Run `atif-sql materialize` to retry pending lake writes, then `atif-sql lake rebuild` if it persists. |
| `65` | `sessions_refused` | `lake rebuild` or `ingest` wrote the lake and left at least one session out of it, because its stored document can't be loaded or, for `lake rebuild`, its file can't be read. Every other session is in the lake. Also a reading command that read the per-session files (`--no-lake`, or no lake holds the corpus): it printed what it read, and at least one stored session is in none of it. | Read the reason the output gives for each session. A document another tool wrote has to be written again by that tool. For a file that couldn't be read, make it readable and run the command again. `atif-sql lake verify` reports the session until its document loads. |
| `65` | `session_not_found` | No session id in the corpus starts with the text given. | Run `atif-sql sessions` for the ids, and check `--agent`. |
| `65` | `step_not_found` | `read --around` or `read --uuid` names no step of the session. | Read the session without the flag to see its step range. |
| `70` | `runtime_error` | DuckDB, the embedding provider (the local model or a hosted one that couldn't be reached or ran out of quota), or a file operation failed. | Retry. For a query that ran out of memory, run `atif-sql lake rebuild` or raise `ATIF_SQL_QUERY_MEMORY_LIMIT`. |
| `70` | `sandbox_refused` | `query` was given a statement kind it never runs, such as `COPY` or `ATTACH`. | Rewrite the statement as a read. |
| `77` | `root_refused` | A command that runs SQL was started as root. | Run it as another user, or set `ATIF_SQL_ALLOW_ROOT=1`. |
| `78` | `terminal_state` | The embeddings store, its provider or its key needs a person; the notes under the table list the cases. `materialize` also uses it for a corpus that holds the other agent's sessions. | Follow the message: install the extra, set the key, name the provider, restore the store or move it aside, or point the command at the agent's own corpus. A retry alone can't succeed. |
| `78` | `host_not_ready` | `analyze --no-dry-run` could confirm no credential for a model host its stages call, or a host answered the run with a named configuration fault. The notes under the table list the faults. | Set the variable the hint names, or change `ATIF_SQL_LLM_HOST` or the stage's model setting. `atif-sql status` shows which host is ready. A retry alone can't succeed. |
| `78` | `extension_missing` | A store exists and DuckDB's `lance` extension isn't installed. | Run `atif-sql embed --install-extension`. |
| `78` | `suspicious_scan` | `materialize` found no session files while the corpus holds sessions, and changed nothing. | Check `--source-root` and `ATIF_SQL_SOURCE_ROOT`. |
| `78` | `lake_unavailable` | The lake is missing, its schema is out of date, or DuckDB's `ducklake` extension isn't installed. | Run `atif-sql lake rebuild`. |
| `127` | `harbor_missing` | Retired. No command exits with it, and the number stays reserved. | Nothing to clear. |

- **`no_text_index`.** `atif-sql materialize` builds the index once a lake exists.
  `atif-sql lake rebuild` creates the lake, installs the extension (93 MB to download and 317 MB on
  disk on Linux x86_64, and it varies by platform), and builds the index. Where a lake exists and
  only the extension is missing, `atif-sql embed --install-extension` fetches it and the next
  `materialize` builds the index. On a platform with no build of the extension, use `find`.
- **`terminal_state`.** The cases: a provider without its extra (`local` for `gemma`, `cohere` for
  `cohere-api`); a vendor API whose key isn't set, begins or ends with whitespace, or is
  refused, or that doesn't have the model;
  a vendor API that refused three or more texts one at a time and answered no request, with no
  request lost to a transient failure; a corpus that holds stores from two or more paid providers
  with none named; a store written by another provider's model; a store named by
  `ATIF_SQL_LANCE_URI` whose recorded model can't be read; a store the extension can't open.
- **`host_not_ready`.** With no credential that can be confirmed (a key variable that is unset
  or holds whitespace at an end counts), the run stops before a session is read or a model is
  called. During a run, the named faults are an authentication or permission failure, a model the
  host doesn't have, a feature it doesn't support, a used-up quota, and AWS credentials or an AWS
  configuration that don't resolve. A client that can't be built ends the run too: a missing
  SDK, an `ATIF_SQL_LLM_REGION` that isn't a Region code, an endpoint an SDK refuses. The rows
  finished before that are kept. A request rejected for another reason belongs to its one
  session, which is queued for retry with the attempt counted while the run goes on. When three
  or more sessions of a stage are rejected that way, none is answered, and none fails another
  way, they are queued and the run then exits `78`.

One exit comes from cyclopts and not from a command: a usage error it refuses, such as an unknown
option, prints the cyclopts error panel and exits `64`
(`packages/atif-cli/src/atif_cli/app.py:4624-4628`). A setting that fails validation exits `64` too, as `invalid_input` on one line
that names the variable and the values it takes, such as `ATIF_SQL_AGENT=claude` or an unknown
`ATIF_SQL_LLM_FAMILY` (`packages/atif-cli/src/atif_cli/app.py:4505-4559`, `:4629-4634`). The line gives the length of the value it
refused in place of the value, because a variable can hold a secret by mistake and the refresh
script appends stderr to a log file. The exception is a value that is one of the words the
setting lists as its choices, such as `anthropic` for `ATIF_SQL_LLM_FAMILY`: it is public, and
the line keeps it (`:4469-4496`). Exit `1` is an uncaught Python exception with a traceback,
and a defect to report.

## See also

- [CLI](cli.md)
- [Views and macros](views-and-macros.md)
- [Debugging guide](../insights/debugging-guide.md)

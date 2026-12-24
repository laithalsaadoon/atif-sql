# atif-sql · CLI

The `atif-sql` command is the supported surface of the project: one console script (`pyproject.toml:75`) and one cyclopts router (`packages/atif-cli/src/atif_cli/app.py:145`) that dispatches the commands on this page. `atif-sql --version` prints the installed release (`:154`), and `atif-sql COMMAND --help` prints a command's own text.

Two tables live on pages of their own: every environment variable and every exit code is in [Configuration](configuration.md), and every view and macro that `query` reads is in [Views and macros](views-and-macros.md).

## Commands by job

| Job | Commands | Cost |
| --- | --- | --- |
| [Set up and keep history](#set-up-and-keep-history) | [`materialize`](#materialize), [`status`](#status), [`convert`](#convert), [`export`](#export), [`ingest`](#ingest), [`guide`](#guide) | Free. Nothing leaves the machine. |
| [Find and read](#find-and-read) | [`sessions`](#sessions), [`search`](#search), [`find`](#find), [`read`](#read) | Free. `search` in its `hybrid` and `dense` modes is the exception: each pays for one query embedding under a paid embedding provider (every provider but `gemma`), whether `--mode` or `ATIF_SQL_SEARCH_MODE` selects it. |
| [Ask in SQL](#ask-in-sql) | [`schema`](#schema), [`examples`](#examples), [`describe`](#describe), [`query`](#query) | Free. |
| [Paid analysis and embeddings](#paid-analysis-and-embeddings) | [`analyze`](#analyze), [`embed`](#embed) | `analyze --no-dry-run` calls the model host `ATIF_SQL_LLM_HOST` names (Amazon Bedrock unless it is set, or the OpenAI, Anthropic or Gemini API) and bills the account behind its credential. A real `embed` run bills under a paid embedding provider. A bare `analyze` is a dry run, and `embed` is free under the `gemma` provider, which a corpus with no paid provider's store uses unless `ATIF_SQL_EMBED_PROVIDER` says otherwise. |
| [Storage and schedule](#storage-and-schedule) | [`lake rebuild`](#lake-rebuild), [`lake verify`](#lake-verify), [`lake status`](#lake-status), [`lake compact`](#lake-compact), [`corpus slim`](#corpus-slim), [`cron install`](#cron-install), [`cron status`](#cron-status) | Free to run. The schedule that `cron install` prints runs paid commands unattended; read [`cron`](#cron) first. |

## Conventions

These hold across every command.

### Output formats

`--format` takes `auto`, `table`, `json`, `json-envelope`, or `csv` from the `OutputFormat` `StrEnum` at `packages/atif-cli/src/atif_cli/output.py:89`, and `auto` resolves to `table` when stdout is a TTY and `json` otherwise (`packages/atif-cli/src/atif_cli/output.py:115`); `read` prints a transcript, not rows, and takes `auto`, `json`, or `text` (`packages/atif-cli/src/atif_cli/read.py:123`). `json-envelope` wraps a tabular result in one object that leads with what the output caps cut (see [Output caps](#output-caps)); the commands that print a report instead of rows write the same JSON under it as under `json`.

An on/off flag also takes a negative form that cyclopts generates, such as `--no-lake`. This page names that form where it changes what a command does and leaves it out where it restates the default.

### Exit codes

Exit codes come from one table, `EXIT_CODES` at `packages/atif-cli/src/atif_cli/errors.py:30`: `0` success, `2` empty-session / no-embeddings / no-text-index, `64` invalid input, SQL parse error, or an ambiguous session prefix, `65` catalog error / validation error / embedding mismatch / lake mismatch / sessions refused / session or step not found, `70` runtime error / sandbox refusal, `77` root refusal, `78` terminal state / host not ready / suspicious scan / extension missing / lake unavailable, `127` harbor missing (kept so the table never renumbers; no code path raises it). A number in that table is a wire contract: keys may be added, never renumbered. A usage error cyclopts refuses (an unknown option or command, a missing or uncoercible value) prints cyclopts' error panel and exits `64`, never cyclopts' own `2`. [Configuration](configuration.md#exit-codes) lists each kind with what clears it.

### What stderr carries

stderr carries WARNING level and higher only, so a piped read emits data on stdout and warnings on stderr. A reading command warns when the lake doesn't hold the corpus, `query` warns when the corpus has no embeddings store, and `search` warns when the text index is behind the lake, so stderr is quiet only once the lake and the store exist and the index is current. `ATIF_SQL_LOG_LEVEL` widens it (`INFO`, `DEBUG`) and is the only way to reach the INFO surface, because the entry point replaces loguru's default handler and with it the `LOGURU_LEVEL` that would have parameterized it (`packages/atif-cli/src/atif_cli/app.py:4595-4602`). The worker processes that `materialize` and the lake commands start install the same handler at the same level, so they add nothing below it (`packages/atif-cli/src/atif_cli/app.py:1053-1072`, `packages/atif-duck/src/atif_duck/infrastructure/lake.py:619-623`).

### A stored session that can't be read

`query`, `sessions`, `find`, `search`, `describe` and `read` read the lake when it holds the corpus. Under `--no-lake`, or when no lake holds the corpus, they stage each session from its stored document instead. A stored session whose document can't be staged, because the loader refuses the document or the operating system won't let the command read the file, is in no row of what the command reads, so a count is short by it. That is never silent: the command prints what it read, names each such session on standard error, and exits `65` `sessions_refused`, the kind `lake rebuild` exits with for the same sessions. `read` of such a session prints nothing and exits the same way, in place of `session_not_found`. The reason for each session is in a warning line printed before the error (`packages/atif-cli/src/atif_cli/app.py`, `fail_if_sessions_refused`).

### What costs money

Three commands can call a hosted model, and each says so in its section. Everything else runs on this machine and sends nothing anywhere, `search` in its default mode included, so converting, listing, reading, querying and full-text search need no key and no account. A `search` is free unless a mode that embeds the query, `hybrid` or `dense`, runs on a corpus whose embedding provider is a paid one. The mode is `--mode`, else the variable `ATIF_SQL_SEARCH_MODE`, else `lexical`.

Two settings say who is called. `ATIF_SQL_LLM_HOST` names the model host of `analyze`: `bedrock` (Amazon Bedrock, the default), `openai`, `anthropic`, or `google`. `ATIF_SQL_EMBED_PROVIDER` names the embedding provider of `embed` and `search`: `gemma`, which runs on this machine and is free, or one of the paid ones, `cohere` (on Amazon Bedrock), `openai`, `google`, and `cohere-api`. The [configuration reference](configuration.md#models-for-analysis) has both tables, with the credential each one reads.

| What bills | When | What it calls |
| --- | --- | --- |
| [`analyze`](#analyze) | With `--no-dry-run`. A bare `analyze` is a dry run that prints the plan and a cost estimate. | The models of the family `ATIF_SQL_LLM_FAMILY` names, on the host `ATIF_SQL_LLM_HOST` names. By default that is GPT-6 on Amazon Bedrock. The review stage calls `claude-sonnet-5-6` by default on the `bedrock` and `anthropic` hosts, and the host's medium model elsewhere. |
| [`embed`](#embed) | A real run under a paid provider, which a corpus uses when it already holds that provider's store or when `ATIF_SQL_EMBED_PROVIDER` names it. `--dry-run` and the `gemma` provider are free. | That provider's embedding model, once per batch of steps: Cohere Embed v4 on Amazon Bedrock under `cohere`, or the OpenAI, Gemini or Cohere API under `openai`, `google` or `cohere-api`. |
| [`search`](#search) in its `hybrid` or `dense` mode | Every call under a paid provider, whether `--mode` names the mode or, when the flag is absent, `ATIF_SQL_SEARCH_MODE` does. In `lexical` mode, never. | The corpus's embedding provider, for one query embedding. |
| The schedule [`cron install`](#cron-install) prints | Every ten minutes and every night, with nobody present. | `embed` and `analyze --no-dry-run`, with the `analyze` ceilings out of reach. |

Three downloads reach the network without billing anything: DuckDB's `ducklake` extension on the first `lake rebuild`, its `lance` extension (93 MB to download and 317 MB on disk on Linux x86_64, and it varies by platform) on the first `lake rebuild` too, or on the first real `embed` run where `lake rebuild` ran with `--no-text-index`, and the EmbeddingGemma 2 model on the first use of the `gemma` provider (207 MB for its `q4` variant, 1,117 MB for `fp32`).

### Agent and corpus

One corpus holds one agent's sessions. Nine commands take `--agent`, which selects the transcript format and, with it, the default source and corpus roots: `convert`, `export`, `materialize`, `status`, `query`, `read`, `find`, `sessions`, and `describe`. The accepted spellings are `claude-code` (the default) and `codex`, and an unknown one exits `64` naming both (`packages/atif-cli/src/atif_cli/app.py:812-815`). `codex` moves the source root to `$CODEX_HOME` (default `~/.codex`) `/sessions` and the corpus root to `~/.atif-sql/corpus/codex` (with the default `CODEX_HOME`; another one gives `sessions-<suffix>`); an explicit flag or `ATIF_SQL_*` env var still wins (`packages/atif-corpus/src/atif_corpus/infrastructure/settings.py`).

`analyze`, `embed`, and `search` take no `--agent`. Each resolves its corpus from the settings with no agent argument (`packages/atif-cli/src/atif_cli/app.py:3081-3087`, `:3481`, `:3956`), so it works on the Claude Code corpus unless the environment or `--corpus-root` says otherwise. To point one at the Codex corpus, set `ATIF_SQL_AGENT=codex` or name the corpus:

```
ATIF_SQL_AGENT=codex atif-sql embed --limit 500
atif-sql search --corpus-root ~/.atif-sql/corpus/codex 'flaky test'
```

The second line names the Codex corpus root that the default `CODEX_HOME` gives; `atif-sql status --agent codex` prints the root in force.

Passing `--agent` to one of the three exits `64`, because cyclopts doesn't know the option. [Configuration](configuration.md#which-corpus-a-command-reads) says how `ATIF_SQL_AGENT`, `ATIF_SQL_CORPUS_ROOT`, and `ATIF_SQL_CORPUS_BASE` differ, and why a pinned `ATIF_SQL_CORPUS_ROOT` breaks a setup with both agents.

### Running as root

Seven commands refuse to run as uid 0 (exit `77`, kind `root_refused`) unless `ATIF_SQL_ALLOW_ROOT=1` is set, which logs a warning: `query`, `search`, and `analyze` call the check themselves, and `read`, `find`, `sessions`, and `describe` reach it through the connection they share (`packages/atif-cli/src/atif_cli/app.py:2360`, `:2824`, `:3069`, `:3891`). The corpus files are written `0444`, and that mode doesn't bind root, so SQL run as root could overwrite them. `convert`, `materialize`, `status`, `embed`, and the `lake`, `corpus`, and `cron` commands don't refuse root.

### Clipped values

A value these commands shorten is clipped by one helper, `clip_cell` at `packages/atif-cli/src/atif_cli/output.py:226`: `query --max-cell-chars`, a `read` text over its share of the budget, and a `describe` sample cell all keep their start and end around `...[N chars clipped]...`. A snippet (`search`, `find`) and a `sessions` line's `first_ask` and `story` are previews of a fixed length, not clipped values.

## Set up and keep history

`materialize` converts the sessions on disk into a corpus and keeps it current, `status` says how fresh the corpus is, `convert` converts one file without a corpus, `export` writes one stored session as an ATIF document, `ingest` stores ATIF documents that another tool wrote, and `guide` prints the text that tells a coding agent how to use the other commands. All six are free. The first `materialize` needs at least one session whose files have been quiet for five minutes.

### `materialize`

```
atif-sql materialize [OPTIONS]
```

Sync the materialized corpus with the raw transcript corpus in one scan-plan-convert-write pass.
`packages/atif-cli/src/atif_cli/app.py:1080`

A transcript whose session id fails the boundary in `packages/atif-corpus/src/atif_corpus/domain/session_id.py` (`^[A-Za-z0-9][A-Za-z0-9._-]*$`, at most 255 characters) is skipped with a logged reason and counted: the report carries `rejected` and `rejected_session_ids` beside `unreadable` and `unreadable_session_ids`, and the table form prints one `REJECTED` line per name on stderr. Nothing from such a session is written, and a corpus directory an older version wrote under that name is kept and never marked.

Nothing is ever deleted. A session whose source transcript vanished keeps its artifacts, and its `meta.json` gets `source_present: false` and `source_removed_at` once; the report's `removed` / `removed_session_ids` are the sessions newly marked this pass and `retained` counts every session kept without a source. Every live conversion also writes a zstd archive of the session's raw source files to `sessions/<id>/source/` (listed in `meta.source_archive`), from the bytes the converter parsed. A session is stale when its sources moved OR when its recorded `converter_schema` (the converter's `CONVERTER_SCHEMA_VERSION`) differs from the running one, and `meta.converter_version` records the `atif-sql` release as provenance only; a stale source-removed session with an archive is re-converted from it and counted in `from_archive` / `from_archive_session_ids`. A transcript with nothing to convert is counted in `empty` / `empty_session_ids`, recorded in `empty_sessions.json`, and not retried until it's written to or the converter schema changes, so `failed` only counts real failures. See `docs/CONTRACT.md`.

The convert-write stage runs across a process pool by default. Each worker builds its own converter once and writes through the same per-session staging directory and atomic swap the single-process path uses, so the artifacts are byte-identical either way and a crash still costs at most the session in flight. `--workers 1` is the single-process reference path. The report's `convert_seconds` is the per-session sum, so with several workers it can exceed `total_seconds`, which stays the wall clock; `workers` in the report is the pool size the pass actually used, which is never more than the number of sessions planned (`packages/atif-corpus/src/atif_corpus/application/materialize.py:247-250`).

Under `--agent codex` each rollout is one session. A Codex sub-agent's rollout is a session of its own, and the `subagents` view lists it under the session that spawned it (`packages/atif-duck/src/atif_duck/domain/catalog.py:742`).

Flags:

- `--agent`: `claude-code` (default) or `codex`; picks the discovery layout and the default roots. `packages/atif-cli/src/atif_cli/app.py:1082`
- `--force` / `--no-force`: re-materialize every quiescent session regardless of the watermark; default `False`. `:1083`
- `--quiesce-seconds`: source-silence threshold; defaults from settings (contract: 300). `:1084`
- `--source-root`: override the raw transcript root, otherwise `ATIF_SQL_SOURCE_ROOT` or `<CLAUDE_CONFIG_DIR>/projects` (`<CODEX_HOME>/sessions` under `--agent codex`). `:1085`
- `--corpus-root`: override the materialized corpus root, otherwise env or `~/.atif-sql/corpus/<slug>`. `:1086`
- `--sessions`: comma-separated session-id filter; only these sessions are planned this pass. `:1087`
- `--workers`: processes for the convert-write stage; default `ATIF_SQL_MATERIALIZE_WORKERS`, else `min(8, cpu_count)`. `1` is the single-process path. `:1088`
- `--lake` / `--no-lake`: after the sessions are swapped into place, replace their rows in the lake at `ATIF_SQL_LAKE_ROOT` (default), or skip the lake. It does nothing until `atif-sql lake rebuild` has created the lake, and a failed lake write leaves the sessions in `sink_pending.json` for the next pass to retry. A session whose stored document the lake's loader can't load is left out of the lake and is not retried: the report's `lake_refused` counts such sessions, `lake_refused_sessions` lists each one's `corpus`, `session_id` and `reason`, and the table form prints a `LAKE REFUSED` line for each on stderr. A pass that finds a stale lake rebuilds it once, around those sessions. A stored document the operating system won't let the loader read isn't a refusal: a session this pass handed over stays in `sink_pending.json` and `lake_error` names it, and a rebuild of a stale lake goes around any other such session and lists it in `lake_refused_sessions` with that reason. `packages/atif-cli/src/atif_cli/app.py:1089`
- `--format`: report format. `:1090`

The report's `text_index` says what the pass left the text index as, the index [`search`](#search) ranks. After each lake batch the pass replaces the passages of the sessions that batch wrote, and at its end it brings the index up to the lake once more, which is what builds the index the first time and catches up one an earlier pass left behind (`packages/atif-cli/src/atif_cli/text_index.py`, `finish_materialize`). The states are `current` with the passage count; `behind` with the error, when a write to the index failed: the pass and the lake are unaffected, the index stays at the lake snapshot it last consumed, and the next pass catches it up; `extension_missing`, when DuckDB's `lance` extension isn't installed: nothing is written, and `atif-sql lake rebuild` installs it; and null with `--no-lake` or before a lake exists. The table form prints a `text index:` line, and an index left behind is a `TEXT INDEX` line on stderr. `materialize` never installs the extension.

Each session is written as `trajectory.atif.jsonl.zst` (the session as one ATIF v2 trajectories document, which also carries the loss report as an `extension` record), `edges.jsonl.zst` and `session_events.jsonl.zst` (each one zstd frame), a plain `loss_report.json` and `meta.json`, and the raw source archive. The ATIF v2 events document the trajectories document is consolidated from isn't stored: [`atif-sql export`](#export) makes it again from the source archive. No per-session parquet is written, so the report's `artifact_seconds` is `0.0`. A session an earlier version stored keeps its ATIF v1 `trajectory.json` (and its plain files and parquet, until [`atif-sql corpus slim`](#corpus-slim) compresses and removes them) until a pass converts it again, and every command reads it as it is.

Before a document is stored, the validator of the official `atif` SDK checks it the way `atif validate --strict` does. A document with an error is not stored: the session is counted under `failed`, its message names the rule, and the copy an earlier pass stored stays. A document with a warning is stored, the session's `meta.json` records the rules under `atif_findings`, and the report counts such sessions under `findings` and lists them under `finding_session_ids` (a `FINDINGS` line each on standard error), so a finding is never silent.

The validator is the installed release of the SDK, and atif-sql requires one release (`atif[pydantic]==2.0.0`), the one its conformance oracle was run against; a release of atif-sql moves it. Each session's `meta.json` records the release that consolidated and validated its document as `atif_sdk_version`. That release is also stamped into each canonical overlay the table of the SDK made, so two releases can store different bytes for one transcript. A new SDK release doesn't make a stored session stale: sessions converted under different releases sit side by side, each naming its own, and `atif-sql materialize --force` converts a corpus again under the installed one. If a release adds a rule at error severity, a session whose document trips it is refused from then on: it's counted under `failed` with the rule, the document an earlier pass stored stays readable, the transcript isn't touched, and every later pass tries again.

Exit codes: `0` success, `64` `--workers` below `1` (`packages/atif-cli/src/atif_cli/app.py:1189-1199`); `78` the corpus at this root holds the other agent's sessions, refused with nothing touched; `78` suspicious scan: the source scan found zero sessions while the corpus holds materialized ones, so the pass refused to mark them source-removed and touched nothing. Check `--source-root`; a retry over the same root cannot succeed. `:1244-1272`

### `status`

```
atif-sql status [OPTIONS]
```

Report corpus freshness: watermark age, counts, bytes, staleness.
`packages/atif-cli/src/atif_cli/app.py:1744`

It replays the planning a default `materialize` would do, so `staleness.stale` includes sessions a converter change made stale (`staleness.generation_stale` counts those alone) and `staleness.from_archive` counts source-removed sessions the next pass would re-convert from their archive. `retained_sessions` counts sessions kept without a source and `empty_sessions` the transcripts recorded as empty. `converter_schema` is the converter version a current session must carry, and `columnar_schema` is the version a session's per-session parquet must carry for `query` to read it on the columnar path.

Flags:

- `--agent`: `claude-code` (default) or `codex`; the scan and the reported `agent` field follow it. `:1746`
- `--source-root`: override the raw transcript root. `:1747`
- `--corpus-root`: override the materialized corpus root. `:1748`
- `--quiesce-seconds`: source-silence threshold used to replay `materialize`'s planning decision. `:1749`
- `--vector-probe`: print one timed scan of the embeddings store instead of the report (see below). `:1750`
- `--format`: report format. `:1751`

Both roots resolve through `_corpus_settings` (`:738`), so a `--source-root` given without `--corpus-root` re-derives the corpus root from the overridden source's slug unless `ATIF_SQL_CORPUS_ROOT` is set (`:768`).

The report also says how the corpus is stored. `layout` counts the complete sessions still in the old layout (plain JSON files or per-session parquet) and their bytes; the table form prints one line, and `atif-sql corpus slim` compresses them. `layout.v1_sessions` counts the sessions still stored as the ATIF v1 trajectory an earlier version wrote, with no ATIF v2 document: `materialize` converts each again when its source or its source archive is there, and one with neither stays as it is. Every session is read the same way whichever layout it is in: from the lake when the lake holds the corpus, and otherwise from its stored document. `packages/atif-cli/src/atif_cli/app.py:1917`

Three lines say whether the faster paths are usable (`packages/atif-cli/src/atif_cli/app.py:1947-1949`). `vector search` is `ready` (a store exists and DuckDB's `lance` extension is installed), `no_store` (nothing is embedded yet), `extension_missing` (a store exists and the extension isn't installed, which is why `search` exits `78`; run `atif-sql embed --install-extension`), or `provider_undecided` (the corpus holds stores from two or more paid embedding providers, so name one with `ATIF_SQL_EMBED_PROVIDER`) (`packages/atif-cli/src/atif_cli/app.py:1458-1521`). `lake` is `ready` with the corpus's session count and the time of the last write, `absent`, `stale`, `extension_missing`, or `corpus_missing` when the lake exists and doesn't hold this corpus yet (`packages/atif-cli/src/atif_cli/app.py:1648-1684`). In JSON the same facts are the `vector_search` field and the `lake` object.

The third line is `text search`: `ready` with the passage count, `behind` (the lake holds sessions the text index has not taken, or the index was built with another `ATIF_SQL_TEXT_INDEX_RESULT_CHARS`; the next `materialize` brings it up), `no_index`, or `extension_missing` (DuckDB's `lance` extension isn't installed, and `atif-sql lake rebuild` installs it). It is read from the index's state file and the lake's newest snapshot, and nothing is installed or written (`packages/atif-duck/src/atif_duck/infrastructure/text_index.py`, `text_index_status`). In JSON it is the `text_search` field and the `text_index` object, which adds `passages`, `passages_by_corpus`, `corpus_passages` for this corpus, and the lake snapshot the index reflects beside the lake's own.

The report ends with `model host`: the host a paid `atif-sql analyze --no-dry-run` would call (`ATIF_SQL_LLM_HOST`, `bedrock` unless it is set), the model each stage resolves to on it, and whether a credential for it is present. No other command calls a model host, so a host that isn't ready stops that one command and nothing else on this page.

- `ready`: a credential is present. For the OpenAI, the Anthropic and the Gemini API that means the key variable is set. For Amazon Bedrock it means `AWS_BEARER_TOKEN_BEDROCK` is set, or `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` are, or the selected profile has keys in the shared AWS credentials or config file. Presence is all that is read: `status` sends nothing to a host, so a key the host would refuse still reads as `ready`.
- `not ready`: none is present, or a key variable holds a value with whitespace at an end, and the line names the variable.
- `not checked`: none of those is written down for Amazon Bedrock, and `status` looks no further. The other sources of AWS credentials (a role, IAM Identity Center, a profile's credential helper, an instance or container role) mean running a program or calling a service, which `status` doesn't do; the line gives the reason. A real `analyze` run asks the whole AWS credential chain before it calls a model (`_host_block` in `packages/atif-cli/src/atif_cli/app.py`).

A stage whose model setting names another host, such as `ATIF_SQL_LLM_MODEL_REVIEW=anthropic:claude-sonnet-5-5`, adds a line for that host. In JSON the same facts are `llm_host`, `llm_family`, and `llm_hosts`: one object per host with `host`, `stages` (the `analyze` stages that call it), `models` (the model of each stage, in the same order), `ready` (`true`, `false`, or `null` for not checked), `missing` (the variables that are unset, any one of which is enough), and `note`. No field holds a credential's value.

The embedding side is in JSON only: `embed_provider`, `embed_provider_installed` (its libraries are installed), `embed_provider_ready` (installed, and its API key is set when it reads one), `embed_provider_missing_key` (the key variables that are unset, or the one whose value begins or ends with whitespace), and `embeddings_store`. `embed_provider` is `null` when the stores can't decide the provider and no variable names it, and then `embeddings_store` is `null` too unless `ATIF_SQL_LANCE_URI` names the store.

A model or analytics setting that `analyze` refuses with exit `64` (a host, a family or a model that doesn't exist, a model the host doesn't serve, an `ATIF_SQL_REVIEW_ROUTE` that names no route) doesn't stop `status`. It exits `0` with the rest of the report, the `model host` line reads `not known` and names the variable to fix, and in JSON `llm_settings_error` holds the same `message` and `hint` while `llm_host` and `llm_family` are `null` and `llm_hosts` is empty. `llm_settings_error` is `null` when the settings load. The message names the variable and gives the length of its value in place of the value, unless the value is one of the words the setting lists as its choices.

`--vector-probe` prints a timing instead of the report: the exact top-10 cosine scan `search` runs, over this corpus's embeddings store, minus `search`'s join back to `steps` (`packages/atif-cli/src/atif_cli/vector_probe.py:47`). The query vector is the stored embedding of the smallest uuid, so the probe calls no embedding model and reaches no network, and a store gives the same statement every night. Only the scan is timed; attaching the store, counting its rows and reading the probe vector happen first (`packages/atif-cli/src/atif_cli/vector_probe.py:129-131`). The probe vector comes from one statement, `ORDER BY uuid LIMIT 1`, so a row deleted between picking the uuid and reading its vector can't leave the probe with nothing to read. That statement reads every stored vector too, so the timed scan always runs on a warm page cache and one night compares with the next (`packages/atif-cli/src/atif_cli/vector_probe.py:122-124`). It runs on the store's own bounded connection (1 GiB of DuckDB memory, 2 threads, a private spill directory), and it never downloads the lance extension (`packages/atif-cli/src/atif_cli/vector_probe.py:111`). On a store whose fragments haven't been compacted, 2 threads make the scan slower than the one `search` runs on its unbounded connection. It reads every stored vector, so it costs about what a `search` costs, and a plain `status` never runs it (`packages/atif-cli/src/atif_cli/app.py:1870`). The output is `{corpus, store, vector_rows, scan_s}`, with `corpus` the corpus root's directory name and `scan_s` in seconds to the millisecond. The nightly compact lane logs it per corpus as the tripwire for moving `search` onto a vector index (`scripts/atif-sql-refresh.sh:174-195`).

Exit codes with `--vector-probe`: `0` done, `2` `no_embeddings` (no store, or a store with no rows; the probe checks for the directory before connecting, because opening a store creates it, `packages/atif-cli/src/atif_cli/vector_probe.py:108`), `78` `extension_missing`, or `terminal_state` when the store holds a Lance dataset the extension can't open (`packages/atif-cli/src/atif_cli/app.py:1708-1713`), and a DuckDB error exits the way `query`'s do (`packages/atif-cli/src/atif_cli/app.py:1687`).

### `convert`

```
atif-sql convert [OPTIONS] SESSION-JSONL
```

Convert one Claude Code session JSONL or one Codex CLI rollout JSONL to an ATIF document. Nothing is written to a corpus.
`packages/atif-cli/src/atif_cli/app.py:827`

Flags:

- `SESSION-JSONL` / `--session-jsonl`: required path to the transcript, `~/.claude/projects/<proj>/<session>.jsonl`, or `~/.codex/sessions/<YYYY>/<MM>/<DD>/rollout-<ts>-<uuid>.jsonl` under `--agent codex` (also that name with `.zst` appended, a rollout Codex stored zstd-compressed). `:828`
- `--agent`: `claude-code` or `codex`; picks the converter and the fidelity policy. Defaults from `ATIF_SQL_AGENT`, then to `claude-code`. `:830`
- `--include-subagents` / `--no-subagents`: stage `<session>/subagents/**.jsonl` side-files alongside the main chain; default `True`, with the negative form named explicitly. A Codex rollout has no side-files, so under `--agent codex` the flag is accepted and ignored. `:831`
- `--to`: the form to write. `atif` (the default) is the ATIF v2 trajectories document the corpus stores, `atif-events` the ATIF v2 events document it's consolidated from, and `atif-v1` one ATIF v1 trajectory.
- `--trajectory-out`: write the document here and `edges.jsonl` beside it, instead of stdout.

Without `--trajectory-out`, stdout carries the document and nothing else, so `atif-sql convert <session.jsonl> > session.atif.jsonl` writes a file that `atif validate` reads. Both v2 documents are JSON Lines: a `meta` record first, then one record per line. The loss report, which counts the source records converted, captured and dropped, is an `extension` record in both, under the namespace `io.github.laithalsaadoon.atif-sql.loss_report`. With the flag, stdout carries a `trajectory:` line, an `edges:` line, and then one JSON object holding `loss_report` and `validation_errors` (`packages/atif-cli/src/atif_cli/app.py`, `convert`).

`--to atif-v1` is written from the trajectories document by `downgrade_to_v1` of the official `atif` SDK: the session's root trajectory, with its subagents embedded (`packages/atif-cli/src/atif_cli/export.py`, `downgraded`). ATIF v1 has no place for some of what v2 holds. What the v1 trajectory doesn't carry:

- a retried or rewound branch: only the path the session ended on is written;
- the canonical action of each call, the call's approval, its own start and end times, and the environment it ran in;
- the working directory and the version-control branch, which v2 holds as a trajectory's environments;
- the cache-write and reasoning token counts, the response id, and a step's duration, stop reason and error;
- a reasoning signature, and the stored digest and size of an image;
- the ids of the source records a step or a call was made from (the record uuids);
- everything under the atif-sql extension namespace, which includes `is_meta`, a record's origin and the loss report record.

How each call ended is kept. A v1 tool result has an `extra` object, and the call's `is_error`, `exit_code` and `interrupted` are written there under those names, so a reader of the v1 trajectory sees which calls failed (`packages/atif-converter/src/atif_converter/infrastructure/atif_sdk.py`, `downgrade_to_v1`).

Standard error lists what was left out, one line per kind of loss: where it was (the field path the SDK gives), the note of the SDK without the ids of the objects it names, and how many times. A last line names the three members that were kept.

The validator of the official `atif` SDK checks the document the way `atif validate --strict` does, and standard error lists each finding. A warning leaves the exit code at `0`. An error exits `65` after the document has been written.

The same conversion runs under the command line of the official `atif` SDK. The `atif-sql` distribution registers both converters there as adapters, `atif-sql-claude-code` and `atif-sql-codex`, and `atif convert --from atif-sql-claude-code <session.jsonl> -o session.atif.jsonl` writes the bytes `atif-sql convert <session.jsonl>` writes: the trajectories document the corpus stores. A session the converter refuses, or a document the validator has an error for, is one `error:` line and exit `1` with nothing written. A warning is printed and the document is written. Four things differ, each because of how the SDK calls an adapter (`packages/atif-converter/src/atif_converter/application/atif_adapters.py`):

- With no `-o`, under `atif convert --self-contained`, and under a `normalizer=` of the Python API of the SDK, the SDK loads the adapter's document into its own model and writes it again. The records are the same and the bytes are the serialization the SDK makes of them, except that a `normalizer=` replaces each canonical overlay it has an answer for.
- `atif convert --to atif-e@2.0` and `atif convert --events-out` are refused in one line, because the adapters declare the trajectories document. `atif-sql convert --to atif-events` writes the events document.
- The `ConvertOptions` of the SDK aren't applied: the ids, the model and the agent version come from the session, and `normalize=False` doesn't remove the canonical overlays, which are part of the stored document.
- From standard input, a Claude Code session is converted without its subagent transcripts, which are files beside the transcript.

Exit codes: `0` success, `2` empty session, `64` invalid input, `65` a validator error, `70` conversion.

### `export`

```
atif-sql export [OPTIONS] SESSION
```

Write one session of the corpus as an ATIF document. The corpus is read and nothing is written to it.
`packages/atif-cli/src/atif_cli/export.py`

Flags:

- `SESSION`: required positional-only. A session id, or a prefix of one that no other session of the corpus shares.
- `--to`: the form to write, `atif` (the default), `atif-events` or `atif-v1`.
- `--output` / `-o`: write the document to this file in place of stdout.
- `--agent`: `claude-code` or `codex`; which agent's corpus to read. Defaults from `ATIF_SQL_AGENT`, then to `claude-code`.
- `--corpus-root`: the corpus directory, in place of the agent's default.
- `--format`: how an error is printed. The document is written as it is in every format.

| `--to` | What is written | Where it comes from |
| --- | --- | --- |
| `atif` | The ATIF v2 trajectories document | The stored document, byte for byte. A session an earlier version stored as an ATIF v1 trajectory is upgraded by the SDK on the way out. |
| `atif-events` | The ATIF v2 events document | The corpus doesn't store it, so the installed converter makes it again from the session's source archive. For a session the same converter schema stored, it's the document the stored one was consolidated from. For a session an earlier schema stored, it's the events of what `materialize` would store now, and a `note:` line on standard error says so. A session with no archive (one `ingest` stored, for example) exits `65`. |
| `atif-v1` | One ATIF v1 trajectory: the root, with its subagents embedded | The `downgrade_to_v1` of the SDK over the stored document. Each tool result carries `is_error`, `exit_code` and `interrupted` in its `extra`, and standard error lists each kind of thing ATIF v1 has no place for with its count, as under [`convert`](#convert). A session stored as an ATIF v1 trajectory is written as it is. |

Exit codes: `0` the document was written, `64` `ambiguous_session` (the prefix starts more than one session id) or `invalid_input`, `65` `session_not_found`, `sessions_refused` when the stored document's file can't be read whole (it ends before its last zstd frame does, or it is larger than the reader's bound), or `validation_error` when the session has no source archive for `--to atif-events` or the SDK can't read the stored document, `70` the conversion from the source archive failed.

### `ingest`

```
atif-sql ingest [OPTIONS] PATHS...
```

Store ATIF documents from any producer and load their sessions into the lake.
`packages/atif-cli/src/atif_cli/ingest.py:459`

`materialize` reads an agent's own transcripts. `ingest` reads ATIF itself: an ATIF v2 trajectories document (`*.atif.jsonl`), an ATIF v2 events document (`*.atif-e.jsonl`), or an ATIF v1 `trajectory.json`. Each may be plain, a `.gz` file, or zstd-compressed (`.zst`, one frame or several), which is how the `ingest` corpus stores a document, so the command reads the files it writes. A zstd file whose last frame is cut off is refused, not read as the part that is there. The official `atif` SDK reads all three, so a file is recognized by its first line and never by its name. The SDK upgrades a v1 trajectory and consolidates an events document, and what is stored is always an ATIF v2 trajectories document.

A file is read under the default bounds of the SDK: 16 MiB a line, 512 MiB a document, 1 GiB in all. Compressed input expands to whatever the bound allows and all of it is held in memory, so the defaults are the safe choice for a file from somewhere else. A file over the bound is refused before it is held whole. `--raise-limits` reads under the bounds the lake's loader reads the corpus with.

Flags:

- `PATHS`: required positional-only. One or more files and directories. A file is read whatever it is called. A directory is searched at any depth for `*.atif.jsonl`, `*.atif.jsonl.gz` and `*.atif.jsonl.zst` (`packages/atif-cli/src/atif_cli/ingest.py:69`), so a harness's job directory can be given whole. An events document or a v1 trajectory is ingested only when it is named, because a harness that writes a trajectories document writes those two beside it for the same session. `:460`
- `--corpus-root`: the corpus the sessions are stored in. Default: `ingest` under `ATIF_SQL_CORPUS_BASE`, which is `~/.atif-sql/corpus/ingest`. `lake rebuild` finds it there with the other corpora. `:463`
- `--lake-root`: the lake to write. Default: `ATIF_SQL_LAKE_ROOT`. `:464`
- `--strict`: refuse a document that the SDK validator reports an error for. Without the flag such a document is stored when the SDK reader accepts it, and the errors are counted in the output. The ATIF specification asks a reader to accept documents that its strict schema rejects, such as one that holds a record of an unknown type. `:465`
- `--raise-limits`: read each file under the bounds the lake's loader reads the corpus with, 128 MiB a line and 8 GiB a document, in place of the default bounds. A file over the bound in force is refused. `:466`
- `--lake` / `--no-lake`: write the sessions that changed to the lake, which is the default, with every session an earlier run left owed to it. `--no-lake` only stores them and leaves them owed: the next `ingest` without the flag writes them, and so does `lake rebuild`. `:467`
- `--format`: `auto` prints one line a document on a terminal and JSON on a pipe. `:468`

A session is stored as one document, `sessions/<id>/trajectory.atif.jsonl.zst`, with a `meta.json` beside it, and it is upserted on its `session_id`. A file ingested twice changes nothing. A newer copy of a trajectory replaces the older one and its steps. A session whose trajectories arrive in several files, each repeating the session record, ends as one session. A file that holds several sessions is split, one stored document a session. A run over many files writes sessions as it reads, so what it holds in memory does not grow with the number of files. A trajectory that states no `session_id` is keyed by the `trajectory_id` of its root, and a key that can't be a directory name, or is longer than 200 characters, is stored under a digest of it, with the key itself in `meta.json`. Sessions are merged on that key alone, with no producer in it: two tools that both write session `sess-1` end as one session. Where two files of one run hold the same trajectory, the file read later replaces the earlier one, and a directory's files are read in the sorted order of their paths, so "newer" there means the later path, not the later file time.

Before a session is stored, its document is read back through the reader the lake's loader uses. The corpus is what the lake is rebuilt from, so a session that would not load again is never written: each file that contributed to it is refused, with the reason. An events document whose stream never carried a `trajectory.agent` is the usual case: the SDK consolidates it into a trajectory with no agent, which its own trajectories reader refuses, and `ingest` invents no agent for it.

A session that is stored and not yet in the lake is owed to it: the run was given `--no-lake`, there was no lake yet, or the lake write failed. The corpus lists those sessions in `sink_pending.json`, the file `materialize` keeps for a converted corpus. Every `ingest` that writes the lake hands over the whole list, so the same command run again after a failed lake write stores nothing and still writes the sessions, and `lake rebuild` takes off the list what it loaded. Two runs into one corpus take turns on the corpus's `.ingest.lock`: each merges into the document the other stored and adds to the list the other left, and a session stored again while a lake write or a rebuild is loading its earlier document stays on the list.

The JSON report holds `corpus_root`, `documents` (for each file its `status`, one of `ingested`, `unchanged` or `refused`, its `format` and `schema_version`, the `sessions` it wrote to, the validator's `findings` counted by severity, and the `reason` for a refusal), `sessions_written`, `refused`, and `lake`. `lake.state` is `synced`, `nothing_to_sync`, `skipped` (under `--no-lake`), `no_lake` or `failed`, and the last two carry a `hint` that names `atif-sql lake rebuild`. `lake.pending` counts the sessions still owed to the lake when the command ends. A `synced` outcome carries `sessions`, how many the lake took, and `refused`, the sessions the lake's loader left out, each with its `corpus`, `session_id` and `reason`; a terminal gets one `REFUSED` line for each on stderr.

An ingested session is read like any other: `sessions`, `find`, `search`, `read`, `describe` and `query` return it in the shapes they return any session in, from the lake, or from its stored document when no lake holds the corpus. Run them with `--corpus-root` naming the `ingest` corpus, or across every corpus where a command has a flag for that. [`atif-sql export`](#export) writes it back out.

Exit codes: `0` every document stored or already stored unchanged, `64` a path that names nothing or no document found, `78` the documents were stored and the lake write failed, whatever it raised, and whether or not a document was also refused, `65` at least one document refused (the others were stored), or `sessions_refused`: every document was stored, the lake was written, and its loader left at least one session out. `packages/atif-cli/src/atif_cli/ingest.py:464-477`

### `guide`

```
atif-sql guide
```

Print the guide that tells a coding agent how to answer from past sessions.
`packages/atif-cli/src/atif_cli/guide.py:130`

The guide is a Markdown section of about 100 lines: when to look at past sessions, the commands an agent runs to list, find, read, and query them, where a session's story and findings are read, and the rules for answering from them. A coding agent reads an instructions file at the start of a session, so append the guide to that file once. Run the line in a project directory to cover that project, or append to the user-level file (`~/.claude/CLAUDE.md` for Claude Code, `~/.codex/AGENTS.md` for Codex) to cover every project:

```
atif-sql guide >> CLAUDE.md    # Claude Code
atif-sql guide >> AGENTS.md    # Codex
```

The command takes no flags, and it prints the same Markdown on a terminal and on a pipe. The output opens with a blank line, so the guide's heading starts on a line of its own in a file that doesn't end with one (`:159`). It reads no session, opens no corpus, reads no setting, and calls no model. A second run appends a second copy. It prints the guide of the installed release, so after an upgrade delete the section it added from the file and append the guide again.

The text is a constant, `GUIDE` at `packages/atif-cli/src/atif_cli/guide.py:28`, and it is the fenced block under "Use it with your agent" in the repository's README, word for word: `packages/atif-cli/tests/test_guide_cli.py` fails when the two differ, and when the guide names a command the app doesn't register.

Exit codes: `0` success.

## Find and read

Four commands find and read what happened in past sessions: [`sessions`](#sessions), [`search`](#search), [`find`](#find), and [`read`](#read). All four are free. `sessions`, `find`, and `read` need only a materialized corpus, and `search` needs the text index that `lake rebuild` builds under the lake. All four read the lake when it holds the corpus, which is what makes them fast on a large corpus. They share three conventions, each implemented once.

`search` and `find` are the two finders, and they answer different questions:

| | [`search`](#search) | [`find`](#find) |
| --- | --- | --- |
| Use it for | A topic, in your own words | An exact identifier, path, or error string |
| Returns | The best `-k` steps, ranked by relevance | Every step that holds the terms, newest first |
| Matches | Any of the words, in any of their forms (`migrate` finds `migrations`) | Every term exactly as typed, a phrase in double quotes, or a regular expression |
| Reads | An index: step messages, tool arguments, and the opening and ending of each tool result | A scan: step messages, tool arguments, and whole tool results |
| Default window | All time | The last 30 days |
| Leaves `turn_audit` sessions out | By default, in every mode | By default |
| Needs | The text index (`lake rebuild`, then `materialize`) | A materialized corpus |

`search` has two more modes, which need the store `embed` writes and pay for one query embedding under a paid embedding provider. `--mode dense` ranks step messages by the similarity of their embeddings to the query's. `--mode hybrid` fuses that ranking with the lexical one, which leads.

- Scope flags. `--since`, `--until`, and `--kind` take the same values in `sessions`, `find`, and `search`. A time is a span back from now (`90m`, `12h`, `30d`, `2w`), an ISO 8601 date or timestamp (UTC unless it carries an offset; a bare date is its midnight), or `all` for no bound (`packages/atif-cli/src/atif_cli/scope.py:58`). A value that reads but names an instant outside the years 1 to 9999 (a span longer than the calendar) exits `64` like one that doesn't read. `--since` is inclusive and `--until` exclusive, so one day is `--since 2026-08-20 --until 2026-08-21`, and an `--until` at or before `--since` exits `64`. A kind is one of `interactive`, `one_shot_job`, and `turn_audit` (the values of `session_outcomes.kind`), several separated by commas, or `all` (`:127`). With no `--kind`, `find` and `sessions` leave out the automated audits, `AUDIT_KINDS` at `packages/atif-duck/src/atif_duck/domain/authorship.py:75` (`find --session` names its session, so it searches that one whatever its kind), and `search` leaves out the same ones in every mode and labels each hit with its `kind`.
- Step references. Every `sessions` line and every `find` or `search` hit carries `ref`, written by one function (`packages/atif-cli/src/atif_cli/read.py:146`), and `read` takes it in place of a session id. The [`read`](#read) section defines the format.
- Session ids. `read` and `find --session` take a full id or a prefix of one that no other session in the corpus shares, resolved by one function (`packages/atif-cli/src/atif_cli/read.py:688`). A prefix that starts several ids exits `64` with kind `ambiguous_session`, and one that starts none exits `65` with kind `session_not_found`.

The windows differ, and the difference decides what a bare call returns. `sessions` has no default `--since`, so it pages back from the newest session through all time. `find` defaults to the last 30 days. `search` ranks every indexed step (every embedded step in its dense ranking) unless a scope flag narrows it.

### `sessions`

```
atif-sql sessions [OPTIONS]
```

List sessions newest first, one line each, a page at a time: the session id, when it started, its kind, its step count, its estimated cost, the first thing a human typed in it, and the first sentence of its story where the narrate stage has written one. It reads the lake when the lake holds the corpus, as `query` does, and makes no model call.
`packages/atif-cli/src/atif_cli/sessions.py:279`

Flags:

- `--since`: keep sessions that started at or after this instant: a span back from now (`7d`), an ISO 8601 date such as `2026-03-01` (its midnight) or a timestamp, or `all`. A value with no offset is UTC. It has no default: a bare `atif-sql sessions` starts at the newest session and pages back through all time, where `find` stops at 30 days. `:281`
- `--until`: keep sessions that started before this instant, in the same forms. The bound itself is excluded, so a week is `--since 2026-03-01 --until 2026-03-08`. `:282`
- `--kind`: keep one kind (`interactive`, `one_shot_job`, `turn_audit`), several separated by commas, or `all`. The default keeps every kind except `turn_audit`, the rule `find` has: an audit session is an automated review of another session's turn, and a listing of real work is mostly not that. A session with no kind is kept. `:283`
- `--cwd`: keep sessions whose working directory contains this text, matched literally. `:284`
- `--limit`: lines per page, `1` to `500`; default `50`. `:285`
- `--cursor`: continue after the last line of an earlier page. Pass the `next_cursor` that page printed, with the same filters. `:286`
- `--agent`: `claude-code` (default) or `codex`; selects which corpus is listed. `:287`
- `--corpus-root`: override the materialized corpus root. `:288`
- `--all-corpora`: list every corpus the lake holds; each line's `corpus` says which one it came from. It exits `78` without a usable lake and `64` together with `--no-lake`. `:289`
- `--lake` / `--no-lake`: read the lake when it holds the corpus (default), or read the per-session files. `:290`
- `--format`: a table on a TTY, a JSON object on a pipe. `:291`

On a pipe the output is one object: `sessions` (each with `session_id`, `corpus`, `started_at`, `kind`, `step_count`, `total_cost_usd`, `cwd`, `first_ask`, `story`, and `ref`), `count`, `limit`, `next_cursor`, and `filters`, which repeats the listing as it ran: `since`, `until`, `kind` (the kinds asked for, or null), `excluded_kinds` (the kinds the default rule left out), and `cwd`. `next_cursor` is null on the last page. On a TTY the table is followed by `more: repeat with --cursor <cursor>` when another page exists.

What each field holds:

- `kind` is `session_outcomes.kind`. A session with no main-chain step has none.
- `total_cost_usd` is the estimate `sessions` carries, and null when any step's model has no price.
- `first_ask` is the first main-chain step a human wrote (`human_turns`), with runs of whitespace collapsed to one space and cut to 160 characters; a cut ask ends on an ellipsis (`packages/atif-duck/src/atif_duck/infrastructure/authorship.py:50`). A session no person typed in, such as a turn audit, has none.
- `story` is the first sentence of the session's `session_stories` row, at most 240 characters, and null for a session `analyze --narrate` hasn't narrated (`packages/atif-cli/src/atif_cli/sessions.py:140`).
- `ref` names the whole session as a step range, `atif://<corpus>/<session>#1-<step_count>`, which [`atif-sql read`](#read) opens. Step ids count from 1 with no gaps.

The command runs two statements. The first selects one page of session ids from `sessions`, filtered and ordered, with one row more than the page so it knows whether another page exists. The second calls the `session_briefs` macro on exactly those ids and joins `session_stories` when that view is bound, so the step text it reads is the page's and no other session's (`:184`). Two things read more than the page. A kind filter, and the default rule is one: the kind comes from classifying a session's user steps, so the filter classifies every session before the page can be cut, and on a large corpus that takes seconds. `--kind all` skips that. And the story column, on a corpus `analyze --narrate` has run on: `session_stories` resolves each story's first and last step through one pass over the `session_id` and `source_uuids` columns of `steps`, whichever of its columns a query selects, so every listing of a narrated corpus adds that pass. It reads no message text; through a lake it is a scan of two columns, and with `--no-lake` it parses every session's files.

Paging is by position, not by offset. The cursor encodes the sort key of the last line shown (start time, then session id, then corpus), so a session materialized between two calls can't shift a page (`:65`). A session with no step timestamp sorts after every dated one.

`session_briefs(sids)` is in the catalog, so `query` can call it with a list of ids from anywhere: `SELECT * FROM session_briefs(['<session id>'])` (`packages/atif-duck/src/atif_duck/infrastructure/authorship.py:184`).

Exit codes: `0` success, an empty page included; `64` a malformed `--since`, `--until`, `--kind`, `--limit`, or `--cursor`, or an `--until` that isn't after `--since`, refused before the corpus is opened, or `--all-corpora` together with `--no-lake`; `70` a DuckDB runtime error; `77` `root_refused`; `78` `--all-corpora` without a usable lake.

### `find`

```
atif-sql find [OPTIONS] TERMS
```

Find steps by the words in them: keyword search over step messages, tool call arguments, and tool result content.
`packages/atif-cli/src/atif_cli/find.py:354`

`search` ranks the steps that best match a query and returns the best few. `find` looks for the words themselves, returns every step that holds them, and reads whole tool results, where `search` indexes only the opening and ending of each. It makes no model call, needs no embeddings, and writes nothing. It is a scan, so its time grows with the window: `--in message,arguments` is the quicker search when the words were said or run and not printed ([why it is a scan](#why-find-is-a-scan)).

Flags:

- `TERMS`: required positional-only string. Whitespace separates terms and double quotes make a phrase (`\"` is a literal quote). Matching ignores case, and whitespace inside a phrase matches any whitespace, so a phrase is found across a line break. A hit holds every term. `:355`, parsed at `:121`
- `--any`: a hit holds at least one term. `:358`
- `--regex`: read `TERMS` whole as one regular expression (RE2 syntax, case-insensitive). One that doesn't compile, or that matches the empty string, exits `64`. `:359`, checked at `:228`
- `-k` / `--k`: the most hits to return; default `20`, capped at `100`. `:360`, `:38-39`
- `--since`: only steps at or after an instant: a span back from now (`90m`, `12h`, `30d`, `2w`), an ISO 8601 date or date and time (UTC unless it carries an offset), or `all`. Default `30d`, or the whole session when `--session` is given. `:361`. The forms are the ones every scope flag takes (see [Find and read](#find-and-read)).
- `--until`: only steps before an instant, in the same forms. The bound itself is excluded, so `--until 2026-12-01` covers through November 30. `:362`
- `--session` / `--session-id`: only this session: its id, or a prefix of it that no other session shares, as for `read`. `:363`
- `--source`: `user` or `agent`, whose step it is. Tool calls and results belong to agent steps, so `user` searches messages only, and `user` with an `--in` that names no `message` exits `64`, because that search can't match anything. `:364`
- `--in`: comma-separated surfaces from `message`, `arguments`, `results`; default all three. `:365`
- `--kind`: comma-separated session kinds from `interactive`, `one_shot_job`, `turn_audit`, or `all`. Default: every kind except `turn_audit`, or every kind when `--session` is given. `:366`
- `--agent`, `--corpus-root`, `--all-corpora`, `--lake` / `--no-lake`: which corpus is read and from where, as for `query`. `--all-corpora` adds each hit's `corpus`. `:367-370`
- `--format`: two lines a hit on a TTY, one JSON object on a pipe, the hit rows for `csv`. Each says what the search left out; see below. `:371`

The default kind rule leaves out hits from `turn_audit` sessions. A `turn_audit` session is an automated review of another session's turn: `session_outcomes` gives that kind to a session whose first main-chain user step is a review prompt (`packages/atif-duck/src/atif_duck/domain/authorship.py:267-270`). The prompt quotes the turn under review, so text that occurs once in real work comes back again for every audit of it. `--kind all` lifts the rule and `--kind turn_audit` searches the audits alone. `--session` lifts it too: a session named by id is searched whatever its kind, so a reference from `search` or from `sessions --kind turn_audit` can be followed without `--kind`. A session with no main-chain step has no kind and is kept. The kinds the rule leaves out are `AUDIT_KINDS` (`packages/atif-duck/src/atif_duck/domain/authorship.py:75`), and `sessions` leaves out the same ones.

Each hit carries `session_id`, `step_id`, `ts` (UTC), `source`, `matched_in` (`message`, `arguments`, or `results`), `tool_name` (for an `arguments` hit), `terms_matched`, `kind`, `snippet`, and `ref` (`packages/atif-cli/src/atif_cli/find.py:49-59`). The snippet shows the first match between `>>>` and `<<<` with about 90 characters on each side, line breaks collapsed to spaces, and `...` where text was cut. `ref` is the step reference `atif://<corpus>/<session>#<step>-<step>`, which [`atif-sql read`](#read) opens (`packages/atif-cli/src/atif_cli/read.py:146`), and `ts` is written as `read` and `search` write it. Hits are ranked by how many distinct terms they hold, then newest first (`packages/atif-cli/src/atif_cli/find.py:67`); there is no relevance model behind the order. Hits that tie on both come in `session_id`, `step_id`, `matched_in`, `tool_name`, and `snippet` order, then by `corpus` under `--all-corpora` (`:87`), so the same search over the same data lists them the same way every time. The JSON object holds `query` (the search as it ran), `ranking`, `more` (`true` when the cap cut hits off), and `hits`. In `query`, `kinds` is the list `--kind` named, `"all"` when every kind was searched, or null when the default rule left out the kinds listed under `excluded_kinds`.

Every format says on stdout what the search left out. On a TTY the last line counts the hits, says when more matched than `-k` returned, and names the session kinds the default rule left out, for example `(0 hits; turn_audit sessions left out: --kind all searches them too)`. CSV ends with the record `# truncated: more_hits=true k=<k>` when the cap cut hits off, the way `query --format csv` reports a cut, and the same note goes to stderr.

The search itself is the `find_text` table macro, so `atif-sql query` can run it too and `atif-sql examples` lists a tested call (`packages/atif-duck/src/atif_duck/infrastructure/find_text.py:136`). Every term becomes a regular expression (a plain term is escaped first), and each text is tested first against one pattern, compiled once for the whole search, before anything else is computed for it. A tool call's arguments are searched as their top-level values and a tool result as its text, so a quote or a line break inside either matches as written and a JSON key never matches. The command binds every term and bound as a parameter (`packages/atif-cli/src/atif_cli/find.py:247`). The macro's last three arguments are the window and the session; pass the scope there when calling it from `query`, because a `WHERE` on its result is applied after the scan.

Exit codes: `0` success, including no hits, `64` a flag value `find` can't use (no terms, an unknown `--in`, `--kind`, or `--source` value, `--source user` with an `--in` that has no `message`, a `--since` or `--until` it can't read, a regular expression that doesn't compile or matches the empty string, `--all-corpora` with `--no-lake`) or `ambiguous_session` (the `--session` prefix starts more than one id), `65` `session_not_found` (no session id starts with `--session`), `70` runtime, `77` `root_refused`, `78` `lake_unavailable` (`--all-corpora` without a usable lake). `:428-441`

### `search`

```
atif-sql search [OPTIONS] QUERY_TEXT
```

Find the steps that best match a query, ranked, with no model call by default.
`packages/atif-cli/src/atif_cli/app.py:3601`

`search` returns the `-k` steps whose text scores highest for `QUERY_TEXT`, best first, each with a step reference that [`read`](#read) opens. It is ranked full-text search with English stemming over passages of the corpus, and its `hybrid` mode fuses that ranking with vector similarity by reciprocal rank. No mode has fuzzy or typo-tolerant matching, or phrase or boolean operators. It has three modes, the values of one flag (`SearchMode` in `packages/atif-cli/src/atif_cli/search_text.py`):

| `--mode` | What ranks | Embeds the query | Costs |
| --- | --- | --- | --- |
| `lexical`, the default | BM25 over the text index | No | Nothing |
| `hybrid` | The lexical ranking, fused with the dense one | Yes, with the corpus's provider | One query embedding under a paid provider; nothing under `gemma` |
| `dense` | Cosine similarity of step message embeddings | Yes, with the corpus's provider | One query embedding under a paid provider; nothing under `gemma` |

A `search` is free unless a mode that embeds the query, `hybrid` or `dense`, runs on a corpus whose embedding provider is a paid one: `cohere`, `openai`, `google`, or `cohere-api`. The mode is `--mode`, else the variable `ATIF_SQL_SEARCH_MODE`, else `lexical`. So a `search` that is given no mode on the command line embeds its query when that variable is set to `hybrid` or `dense`, and a value there that names no mode exits `64` ([configuration](configuration.md#the-command-line)).

**`--mode lexical`**, the default, calls no model. It runs the [`search_text`](views-and-macros.md#search_text) table macro, which ranks by BM25 over the text index:

- The index holds passages of at most 2,000 characters: every window of a step's message, every window of each tool call's arguments (rendered as `find` reads them), and each tool result's opening and ending. Consecutive windows of one text share 255 characters, so a word that crosses the end of one window is whole in the next. A result longer than `ATIF_SQL_TEXT_INDEX_RESULT_CHARS` (2,000) is indexed as its first 1,499 characters, a line break, and its last 500; text between them is not in the index, and `find` reads it. The rule is in `packages/atif-duck/src/atif_duck/domain/text_index.py`.
- A step's score is its best passage's score, and `matched_in`, `tool_name`, and `snippet` describe that one passage.
- Words are lower-cased and stemmed, and English stop words are dropped, so `migrate` finds `migrations` and `the` finds nothing. A passage that holds any of the query's words can match; one that holds more of them, or rarer ones, scores higher.
- There is no phrase, boolean, or fuzzy matching. Quotes and operators are read as words or ignored, and a misspelled word matches nothing.
- A word is a run of letters and digits. One of up to 255 characters is indexed, so a full commit hash or a SHA-256 digest is found, and a longer run isn't. Text written without spaces between words, such as Chinese or Japanese, is one run for each stretch between spaces or punctuation: it matches when the query is that whole run and not when the query is part of it. Use `find` for part of a run.
- Word forms are those that English stemming joins: regular endings (`migrate`, `migrated`, `migrations`), and not irregular plurals or spelling variants.
- A score orders the hits of one search. It is not comparable from one search to another.

**`--mode dense`** ranks step messages by the cosine similarity of their embeddings to the query's. It reads the store [`embed`](#embed) writes, so nothing is found until steps are embedded (exit `2`). Under `gemma` the query is embedded on this machine. Under a paid provider each call sends the query text to that provider's model and pays for one embedding: to Amazon Bedrock under `cohere`, and to the OpenAI, Gemini or Cohere API under `openai`, `google` or `cohere-api`. A provider that reads an API key stops the search with exit `78` when the key isn't set, before any request is made. It always returns its nearest steps, however far they are from the query, so a hit is not yet an answer: read `sim`.

**`--mode hybrid`** runs both rankings and fuses them by rank. It is the [`hybrid_search`](views-and-macros.md#hybrid_search) table macro, and the rule is in `packages/atif-duck/src/atif_duck/domain/fusion.py` (`fuse`), which states what a rank and a missing rank mean in each ranking:

- It is good for a paraphrase: a question that shares few words with the message that answers it.
- The lexical ranking leads. Each ranking contributes its best steps (20 of them, or two per step wanted when that is more), and steps that tie in a ranking share a rank. A step the lexical ranking places at rank `r` is worth `2 / (20 + r)` plus `1 / (20 + e)`, where `e` is its dense rank when that is better than `r`, `r` when the dense ranking places it lower, and `r + 1` when the dense ranking didn't find it.
- So the dense ranking raises a step and never lowers it. It reads one text per step, the message, and only of steps that were embedded, so a missing dense rank mostly means it could not look: the step has no vector, or the words are in a tool call or a tool result. The lexical ranking's first step stays first, and a step passes another with a better lexical rank only when its dense rank is better than that other step's lexical rank.
- A step only the dense ranking found is worth `1 / (20 + its dense rank)`, which is less than the lexical ranking's first 42 steps. It shows where the lexical ranking found fewer than `-k` steps.
- It does not find an answer that shares no word with the question when many other steps hold the question's words: those keep their places, and `--mode dense` is the search for that question. It does not rank tool results or tool arguments by meaning: those are matched by their words only.
- The dense side counts a step only when its own message could have been embedded (32 characters or more), and under the `gemma` provider only at a similarity of 0.76 or more (`HYBRID_SIM_FLOORS` in `packages/atif-embed/src/atif_embed/infrastructure/providers.py`, which says how the value was set and that it is specific to the model). With that floor a hybrid search can come back empty. No paid provider has a measured floor, so a hybrid search under one returns its nearest steps, as `dense` does.
- The constants were chosen on a small labeled set of questions for plain reciprocal rank fusion and were kept for this rule. `fusion.py` says what they cost.

The dense side of `--mode hybrid` is `--mode dense`'s in every respect: the provider, the credentials, the store checks, the errors, and the exit codes. Under a paid provider each call pays for one query embedding, and `ranking` says so: under `cohere` it begins `hybrid (cohere, on Amazon Bedrock, one paid query embedding)`.

Before the first search in the `lexical` or `hybrid` mode, the lake needs its text index. [`lake rebuild`](#lake-rebuild) builds it, after installing DuckDB's `lance` extension when it is missing (93 MB to download and 317 MB on disk on Linux x86_64, and it varies by platform), and [`materialize`](#materialize) keeps it current. Both are free. Without an index, or without the extension, `search` exits `2` with kind `no_text_index`, and the hint names what to run (`packages/atif-duck/src/atif_duck/infrastructure/text_search.py`, `unavailable`). On a machine without the extension no index can be built, so the hint there names `find`, which works without one, and `atif-sql embed --install-extension` followed by `materialize`, which fetch the extension and build the index without rebuilding the lake. DuckDB publishes no build of the `lance` extension for macOS on Intel, Windows on ARM, or musl Linux; there, `find` is the search. An index that is behind the lake still answers, after a warning on stderr that says so.

`search` takes no `--agent`: set `ATIF_SQL_AGENT=codex` or pass `--corpus-root` to search the Codex corpus (see [Agent and corpus](#agent-and-corpus)).

Flags:

- `QUERY_TEXT`: required positional-only text. The lexical ranking reads it as plain words. The `hybrid` and `dense` modes embed it with the provider the corpus resolves to: Cohere Embed v4 in `search_query` mode, or EmbeddingGemma 2 on this machine under its `SearchQuery` prompt, and the search reads that provider's store.
- `--mode`: `lexical`, `hybrid`, or `dense`. Default: `ATIF_SQL_SEARCH_MODE`, else `lexical`.
- `-k` / `--k`: how many hits to return; default `10`, and at most `100` in the lexical and hybrid modes. Apart from the `-h` help flag cyclopts adds, it's the CLI's only short flag, and `find` takes it too.
- `--in`: where the lexical ranking looks. Comma-separated surfaces from `message`, `arguments`, `results`; default all three. With `--mode dense` it exits `64`, because that mode reads step messages only. For the same reason a hybrid search whose `--in` leaves `message` out has no dense side: it runs the lexical ranking, embeds nothing, and its `ranking` says so.
- `--session-id`: confine the search to one session, named by its full id.
- `--since` / `--until`: keep steps at or after `--since` and before `--until`, in the forms every scope flag takes (see [Find and read](#find-and-read)): a span back from now, an ISO date or timestamp, or `all`. Default: no bound.
- `--kind`: keep sessions of these kinds: `interactive`, `one_shot_job`, `turn_audit`, several separated by commas, or `all`. The default, in every mode, is every kind but `turn_audit`, as in `find` and `sessions`: an audit quotes the turn it reviews, so it repeats the text of real work and would outrank it. `--kind all` searches every kind, and `--session-id` searches the one session whatever its kind.
- `--corpus-root`: override the materialized corpus root.
- `--all-corpora`: search every corpus the lake holds and add a `corpus` column; exits `78` without a usable lake and `64` together with `--no-lake`.
- `--lake` / `--no-lake`: read the lake when it holds the corpus (default), or read the per-session files. The text index is read either way.
- `--format`: a table on a TTY, one JSON object on a pipe.

Every scope flag narrows the search before the ranking, so a step that matches inside the scope is never dropped for one outside it. In lexical mode `--since`, `--until`, `--session-id`, `--in`, and `--kind` are `search_text`'s own scope arguments, and the session's kind is a column of the index for that reason: the `lance` extension refuses a filter it cannot push into its own scan, and it can push a comparison with a constant. In dense mode the filters narrow the candidates before the top-k; its kind filter works out every session's kind first, which is a pass over `steps`. A hybrid search hands the window, the session, and the kinds to `hybrid_search`, which narrows both rankings before either is ranked. Its dense side reads each session's kind from the text index, so the two rankings agree on it; a session the index has not taken yet reads as one with no kind, and a dense hit from it is fused as a step the lexical ranking could not have ranked.

The index returns passages, and the lexical ranking wants steps: `-k` of them, or in a hybrid search the steps that ranking contributes. It asks for ten passages per step wanted, 100 at least. When that pool comes back full and holds fewer steps than wanted, which one long step with many matching passages can cause, it asks again with four times as many, up to 25,600, until it has the steps it wants or the index returns fewer passages than it was asked for. A search that stops at 25,600 passages with fewer steps than it wanted says so (`packages/atif-cli/src/atif_cli/search_text.py`, `lexical_rows` and `hybrid_rows`). A hybrid search widens by running its one statement again: `hybrid_search` returns how many passages the index gave and how many steps they belong to.

Lexical output columns are `session_id`, `step_id`, `ts` (UTC), `source`, `matched_in` (`message`, `arguments`, or `results`), `tool_name` (for an `arguments` hit, null otherwise), `score`, `kind` (the session's kind, as the index holds it), `snippet`, `corpus` under `--all-corpora`, and `ref`. The snippet is about 200 characters of the step's best passage. It is placed by the query's words of three letters or more that are not stop words, the longest first: it starts a little before the first one the passage holds as a whole word, else before the first word that begins as one of them does (`migrate` places it at `migrations`), else at the passage's opening. Line breaks are spaces and `...` marks a cut. Hits come best first, and hits with the same score in `session_id` order, then `step_id`, then `corpus`.

Hybrid output columns are the lexical ones and two more: `arms` after `source`, and `sim` after `score`. `arms` lists the rankings that found the step: `lexical` (it holds the query's words), `dense` (its message is close in meaning), or both. It is an array in JSON, and a table or CSV writes it as the one cell `lexical+dense`. The dense ranking can find a step only by its message, and only if the step was embedded, so a `lexical` hit is not a weaker one for lacking `dense`. A hit with `dense` alone shares none of the query's words. `matched_in`, `tool_name`, and `score` are null on a step the lexical ranking did not find, and `sim`, the cosine similarity, is null on one the dense ranking did not. The two numbers are on different scales. A step found by meaning alone has the opening of its message as its snippet.

Dense output columns are `uuid`, `session_id`, `snippet`, and `sim`, `corpus` under `--all-corpora`, then `step_id`, `ts`, and `source` of the step the hit is, `kind`, and `ref`. The snippet is the step's first 200 characters. Hits are ranked by cosine distance ascending so the highest similarity comes first, and hits with the same similarity come in `session_id` order, then `step_id`, then `corpus` under `--all-corpora` (`_SEARCH_SQL` in `packages/atif-cli/src/atif_cli/app.py`).

In every mode `ref` is the step reference [`atif-sql read`](#read) opens, `ts` is written as `read` and `find` write it, and the same search over the same data returns its hits in the same order every time.

JSON is one object, shaped as [`find`](#find)'s: `query`, `ranking`, `more`, and `hits`, an array of row objects with those columns. `query` is the search as it ran: `text`, `mode`, `since`, `until`, `session`, `k`, `in` in every mode but `dense`, `kinds`, and `excluded_kinds`. `ranking` says how the hits are ordered. For a search that embedded its query it begins with the mode and, in parentheses, the provider that ran and what it costs: `hybrid (gemma, on this machine, free)`, `dense (cohere, on Amazon Bedrock, one paid query embedding)`; a hybrid `ranking` also states the similarity floor (`ranking_text` in `packages/atif-cli/src/atif_cli/search_text.py`). `kinds` is the list `--kind` named, `"all"`, or null when the default rule left out the kinds listed under `excluded_kinds`. `more` is true when the lexical ranking stopped at its largest pool with fewer steps than it wanted, so steps it did not reach may match. A table ends with a line that names the kinds left out, and in the `hybrid` and `dense` modes that line begins with the ranking and its provider. CSV is the rows alone.

This is a lexical search over the synthetic sessions of both agents under `conformance/fixtures/`, converted with `materialize` and loaded with `lake rebuild`. The table is cut to its first columns here; `kind`, `snippet`, and `ref` follow `score`:

```text
$ atif-sql search 'error reading the file' -k 3
session_id                           | step_id | ts                       | source | matched_in | tool_name | score
-------------------------------------+---------+--------------------------+--------+------------+-----------+------
00000000-0000-7000-8000-000000000001 | 1       | 2026-01-01T00:00:01.000Z | user   | message    | ∅         | 4.735
00000000-0000-7000-8000-000000000001 | 3       | 2026-01-01T00:00:04.000Z | agent  | results    | ∅         | 4.45
00000000-0000-7000-8000-000000000001 | 2       | 2026-01-01T00:00:02.000Z | agent  | arguments  | Bash      | 2.502
(3 rows)
(turn_audit sessions left out: --kind all searches them too)
```

The first hit's message is `List the files here, then read notes.txt.`: `files` and `read` are forms of two of the query's words. The second is a tool result, `File does not exist.` with an error mark, and its `ref`, `atif://<corpus>/00000000-0000-7000-8000-000000000001#3-3`, opens that step in `read`; `<corpus>` is the corpus directory's name, which differs by machine. The scores are those of this index, because BM25 weighs a word by how rare it is among all the passages the index holds, so the same step scores differently once other sessions are loaded.

These two searches are over the same sessions after `atif-sql embed --all` under the local provider, cut to their first columns. The first is the lexical ranking:

```text
$ atif-sql search 'which file was missing' -k 4
session_id                           | step_id | ts                       | source | matched_in | tool_name | score
-------------------------------------+---------+--------------------------+--------+------------+-----------+------
00000000-0000-7000-8000-000000000001 | 2       | 2026-01-01T00:00:02.000Z | agent  | arguments  | Bash      | 2.502
00000000-0000-7000-8000-000000000001 | 1       | 2026-01-01T00:00:01.000Z | user   | message    | ∅         | 2.162
00000000-0000-7000-8000-000000000001 | 6       | 2026-01-01T00:00:08.000Z | agent  | message    | ∅         | 2.024
00000000-0000-7000-8000-000000000001 | 3       | 2026-01-01T00:00:04.000Z | agent  | results    | ∅         | 1.614
(4 rows)
(turn_audit sessions left out: --kind all searches them too)
```

The second is the hybrid one:

```text
$ atif-sql search 'which file was missing' -k 4 --mode hybrid
session_id                           | step_id | ts                       | source | arms          | matched_in | tool_name | score | sim
-------------------------------------+---------+--------------------------+--------+---------------+------------+-----------+-------+------
00000000-0000-7000-8000-000000000001 | 2       | 2026-01-01T00:00:02.000Z | agent  | lexical       | arguments  | Bash      | 2.502 | ∅
00000000-0000-7000-8000-000000000001 | 6       | 2026-01-01T00:00:08.000Z | agent  | lexical+dense | message    | ∅         | 2.024 | 0.769
00000000-0000-7000-8000-000000000001 | 1       | 2026-01-01T00:00:01.000Z | user   | lexical       | message    | ∅         | 2.162 | ∅
00000000-0000-7000-8000-000000000001 | 3       | 2026-01-01T00:00:04.000Z | agent  | lexical       | results    | ∅         | 1.614 | ∅
(4 rows)
(ranking: hybrid (gemma, on this machine, free); turn_audit sessions left out: --kind all searches them too)
```

Step 6, whose message is `No file named notes.txt exists under src.`, moves from third to second: it is the one step whose message clears the similarity floor for this question, and a dense rank of 1 is better than its lexical rank of 3. The lexical ranking's first step, a `Bash` call whose arguments hold `List files`, stays first, because the dense ranking can't read a tool call and its silence there is not counted against the step. Step 1's message scores 0.74 for this question, which is below the floor, so the dense ranking doesn't count it.

Exit codes: `0` success, including no hits; `2` `no_text_index` in the `lexical` and `hybrid` modes, or `no_embeddings` in the `dense` and `hybrid` modes; `64` no query text, `-k` below `1`, an unknown `--in` or `--kind` value, `--in` with `--mode dense`, `--all-corpora` together with `--no-lake`, a malformed `--since` or `--until`, or an `ATIF_SQL_SEARCH_MODE` that names no mode, all checked before anything is opened or embedded; `65` embedding mismatch when the store a `dense` or `hybrid` search reads was written by another provider; `70` runtime, including a failed query embedding; `77` `root_refused`; `78` `--all-corpora` without a usable lake, and in the `dense` and `hybrid` modes a store whose lance DuckDB extension isn't installed, an embedding provider that can't run as configured (its extra isn't installed, its API key isn't set or is refused, or the corpus holds stores from two or more paid providers and none is named), or a store holding a Lance dataset the extension can't open; that message names the store and says how to restore it. A key that isn't set is found before any request is made.

### `read`

```
atif-sql read [OPTIONS] SESSION
```

Print the steps of one session in order, word for word: each step's message, its tool calls with their arguments, and its tool results. It calls no model and writes nothing.
`packages/atif-cli/src/atif_cli/read.py:718`

Flags:

- `SESSION`: required positional-only. A session id, a prefix of one that no other session in the corpus shares, or a step reference (below). `:719`
- `--from` / `--to`: an inclusive step range. `--from N` alone reads on from N, and `--to M` alone reads the steps that end at M. `:722-723`
- `--around`: one step with `--context` steps on each side. `:724`
- `--uuid`: the step built from the raw record with this uuid, which is what `search` and the analytics views call `uuid`, with `--context` steps on each side. A step built from several records answers to each of them. So does the step that holds a call for the record of its result, and for a record that repeats that result. `:706`, `:603`
- `--context`: steps on each side of `--around` or `--uuid`; default `5`. `:726`
- `--max-steps`: the most steps one call returns; default `60`. `:727`
- `--max-chars`: the most characters of transcript text one call returns; default `32000`. `:728`
- `--full`: no character budget. The step cap still applies. `:729`
- `--agent`: read that agent's default corpus. `:730`
- `--corpus-root`: override the materialized corpus root. `:731`
- `--lake` / `--no-lake`: read the lake when it holds the corpus (default), or read the per-session files. `:732`
- `--format`: `auto`, `json`, or `text`; `auto` is `text` on a TTY and `json` otherwise. `:733`, `:123`

With no range flag the session is read from its first step. `--from` / `--to`, `--around`, and `--uuid` each pick the steps, so two of them together exit `64`.

A step reference is `atif://<corpus>/<session>#<from>-<to>`: the corpus directory's name (what `sessions.corpus` holds, percent-encoded), the session id, and an inclusive step range. `#<step>` is one step, and a reference with no fragment is the whole session (`:97-100`, `:146`, `:159`). `read` takes one in place of a session id and prints the reference of the window it returned, and `sessions`, `find`, and `search` print one per row, so a note can cite a passage and a later call can reopen it. A reference names its corpus. When that isn't the selected corpus, `read` looks the name up among the corpora the lake holds, and exits `64` when it isn't there or when `--agent` or `--corpus-root` picked a different one (`packages/atif-cli/src/atif_cli/app.py:2667`). A reference with a fragment can't be combined with the range flags.

The rows come from the `transcript(sid, from_step, to_step)` table macro (`packages/atif-duck/src/atif_duck/infrastructure/registry.py:2136`). It filters `steps`, `tool_calls`, and `tool_results` on the session and the step range and then joins them, so `atif-sql query "SELECT * FROM transcript('<session id>', 1, 30)"` returns the same window with no caps. `read` binds the session id and the bounds as parameters (`packages/atif-cli/src/atif_cli/read.py:649`), and DuckDB pushes bound values into the scans like literals. Over the lake a step's tool calls and results come back in source order; the per-session reader yields them in no fixed order.

A window is at most `--max-steps` steps. A range over the cap keeps its first steps, a range given by `--to` alone keeps its last, and an anchor keeps as many steps on each side as fit (`:216`). The character budget counts messages, tool arguments, and tool results. The window's steps share it: a step under its share stays whole, the longer steps split what is left, and no step is cut below 256 characters (`:254`, `:393`). A text over its share keeps its opening and its ending around `...[N chars clipped]...`, the marker `query --max-cell-chars` leaves, because both cuts are made by the one clip helper (see [Clipped values](#clipped-values)). That helper cuts no text below 40 characters, so a step made of many long texts can run a little over its share. The output reports what was left out: `truncated`, each step's `truncated` and full `chars`, `more_before` and `more_after` with `prev_to` and `next_from` (the `--to` and `--from` that continue), and the `policy` in force (`:470`).

`--format json` prints one object: `ref`, `corpus`, `session_id`, `from`, `to`, `session` (`first_step`, `last_step`, `steps`), `more_before`, `more_after`, `prev_to`, `next_from`, `truncated`, `chars`, `chars_total`, `policy` (`max_steps`, `max_chars`, `min_step_chars`), and `steps`. Each step has `step_id`, `ts`, `source`, `uuid`, `is_sidechain`, `agent_id`, `message`, `tool_calls` (`tool_use_id`, `name`, and `arguments` as JSON text), `tool_results` (`tool_use_id`, `content`, `is_error`, `stdout_repeat`), `chars`, and `truncated`. `--format text` prints the same window as a labeled transcript: two `#` lines (the reference, then the step range and what continues it), then a `[step N]` line per step followed by `[source ts] message`, `[tool_use:name ts] arguments`, and `[tool_result id ts] content` lines, with `error` after the timestamp of a result the transcript flagged (`:543`). In text, a step's own `[step ` is written `(step `, so only a real header starts that way; JSON carries the text unchanged.

Text prints a Bash result once. Claude Code records a Bash result twice, as the result the model saw and as a structured copy of the command's output, and the converter stores both in one text: the result, then the copy as a `[stdout]` block. Text leaves that block out when the result already holds its text, which is when the result is that text or starts with it and goes on from the next line, as it does when the command also wrote to stderr (`packages/atif-cli/src/atif_cli/read.py:276`). Every other block stays (`[stderr]`, `[exit_code]`, `[interrupted]`, `[metadata]`, and the `[error]` line of a failed call), and a block whose text isn't in the result, such as the full output behind a preview, prints as stored. The character budget then counts what is printed (`:355`). JSON is the verbatim form: `content` is the stored text with both copies, `chars` and the budget count all of it, and `stdout_repeat` is true on a result whose `[stdout]` block text leaves out. The `transcript` macro returns the stored text too.

Exit codes: `0` success, including a range that holds no step (an empty `steps`), `64` `invalid_input` (conflicting or malformed flags, a malformed reference, a corpus the reference names that isn't available) or `ambiguous_session` (the prefix starts more than one session id, and the message lists them), `65` `session_not_found`, `step_not_found` (`--around` or `--uuid` names no step of the session) or `sessions_refused` (without a lake, the session is stored and its document can't be read), `70` runtime, `77` `root_refused`. `:669-696`, `:854-889`

## Ask in SQL

`schema` and `examples` answer from the static catalog and open no corpus, `describe` looks at one view's real rows, and `query` runs a statement. All four are free. [Views and macros](views-and-macros.md) lists the same catalog as a page.

### `schema`

```
atif-sql schema [OPTIONS]
```

List every core and analytics view with its columns and every macro signature, each with its `requires` value.
`packages/atif-cli/src/atif_cli/app.py:4341`

Flags:

- `--format`: a TTY listing, or a JSON object carrying `views`, `view_requires` (view name to `requires`), `macros` (each with `name`, `params`, `optional_params`, and `requires`), `examples_hint`, and `describe_hint`. `:4343`

The answer comes from the static `VIEW_SCHEMA`, `MACRO_SIGNATURES`, `ANALYTICS_VIEW_SCHEMA`, and `ANALYTICS_MACRO_SIGNATURES` dicts with no DuckDB import and no view registration. `requires` is `core` for an object that binds on any corpus, `analytics` for one that binds once `analyze --no-dry-run` has written its parquet, `vss` for one that needs the embedding store, `text` for `search_text`, which needs the text index, and `text+vss` for `hybrid_search`, which needs both. The five `atif_*` views of the ATIF v2 spine are `core`: they hold rows with and without a lake. A macro's optional parameters (`MACRO_OPTIONAL_PARAMS`) are listed after its required ones as `name := NULL` and are passed by name. `:4348-4356`

### `examples`

```
atif-sql examples [OPTIONS]
```

List tested example queries for every view and macro, derived from the static atif-duck catalog.
`packages/atif-cli/src/atif_cli/app.py:4234`

Flags:

- `--category`: filter to one of `view`, `table-macro`, `scalar-macro`, `hop`, validated against `CATEGORY_VALUES`. `:4236`
- `--requires`: filter to one of `core`, `analytics`, `vss`, `text`, `text+vss`, validated against `REQUIRES_VALUES`. `:4280`
- `--format`: a TTY table grouped by `requires`, or a JSON object carrying `note` and `examples`. `:4238`

Both value sets are `Literal` aliases in the producer package: `Requires` at `packages/atif-duck/src/atif_duck/domain/examples.py:53` and `Category` at `:63`, exported as tuples at `:65` and `:66`.

A `hop` example joins two catalog objects in one statement: it picks a row of one (the best `find_text` hit, the best `search_text` hit, the newest `session_stories` row) and reads the steps that row points at through `transcript`. It is what [`find`](#find) or [`search`](#search) followed by [`read`](#read) does, written as SQL. The hops are derived like the other examples, from the `HOPS` table at `packages/atif-duck/src/atif_duck/domain/examples.py:170`, and executed by the same test.

Exit codes: `0` success, `64` unknown `--category` or `--requires` value. `packages/atif-cli/src/atif_cli/app.py:4282-4292`

### `describe`

```
atif-sql describe [OPTIONS] VIEW
```

Describe one view from the data: its columns and types as bound, its row count, the span of its first timestamp column, and two sample rows with every cell clipped to 200 characters. `schema` answers from the static catalog and never opens the corpus; this is the look at real rows it can't give. It makes no model call.
`packages/atif-cli/src/atif_cli/describe.py:149`

Flags:

- `VIEW`: required positional-only name of a catalog view. `:150`
- `--agent`: `claude-code` (default) or `codex`; selects which corpus is read. `:153`
- `--corpus-root`: override the materialized corpus root. `:154`
- `--all-corpora`: describe the view over every corpus the lake holds. It exits `78` without a usable lake and `64` together with `--no-lake`. `:155`
- `--lake` / `--no-lake`: read the lake when it holds the corpus (default), or read the per-session files. `:156`
- `--format`: a short report on a TTY, a JSON object on a pipe. `:157`

On a pipe the output is one object: `view`, `requires`, `description` (the catalog's), `columns` (each with `column` and `type`), `row_count`, `time_range` (`column`, `min`, `max`, or null for a view with no timestamp column), `samples` (one object per row, keyed by column), `sample_cell_chars`, and `clipped_cells`, the number of sample cells that were clipped. `:77`

The samples are the first two rows the scan yields, in no particular order. A cell is clipped by the helper `query --max-cell-chars` uses (see [Clipped values](#clipped-values)). NULL, true, false, and numbers pass through as they are; text longer than 200 characters keeps its start and its end around `...[N chars clipped]...`; a list or struct stays as it is unless its JSON text runs past 200 characters, and is then that text clipped. The row count is a `count(*)`, so a view computed from every step, such as `session_outcomes` or the story views, takes as long to describe as to query.

The name is checked against the static catalog before the corpus is opened, and only a catalog view name reaches a statement. A name that isn't a view exits `65` with kind `catalog_error` and a hint listing up to three near names, by spelling first and then by the word typed appearing inside a name, so `stories` finds `session_stories` and `subagent_stories` (`:65`). A macro's name exits `65` with its signature. A catalog view the corpus hasn't bound yet, such as an analytics view before `analyze --no-dry-run` has run, exits `65` and says what it requires.

Exit codes: `0` success; `64` `--all-corpora` together with `--no-lake`; `65` `catalog_error`; `70` a DuckDB runtime error; `77` `root_refused`; `78` `--all-corpora` without a usable lake.

### `query`

```
atif-sql query [OPTIONS] [ARGS]
```

Run one SQL statement against the atif-duck catalog and emit results.
`packages/atif-cli/src/atif_cli/app.py:2174`

Flags:

- `SQL`: positional-only statement; omitting it without `--examples` is a parse error. `:2175`
- `--examples`: short-circuit to the `examples` listing, honoring `--category` and `--requires`, without opening DuckDB. `:2178`
- `--category`: forwarded to the `examples` listing. `:2179`
- `--requires`: forwarded to the `examples` listing. `:2180`
- `--agent`: `claude-code` (default) or `codex`; selects which corpus the statement reads. `:2181`
- `--corpus-root`: override the materialized corpus root. `:2182`
- `--all-corpora`: scope every view to every corpus the lake holds; `sessions.corpus` says which one a row came from. It has no per-session fallback, so it exits `78` without a usable lake and `64` together with `--no-lake`. `:2183`
- `--lake` / `--no-lake`: read the lake when it holds the corpus (default), or read the per-session files. `:2184`
- `--max-rows`: write at most this many rows and report that more exist. Defaults to `ATIF_SQL_QUERY_MAX_ROWS`, else no cap; `0` lifts a cap the environment set. `:2185`
- `--max-cell-chars`: clip the middle out of any cell longer than this many characters, leaving `...[N chars clipped]...` in its place. Defaults to `ATIF_SQL_QUERY_MAX_CELL_CHARS`, else no cap; `0` lifts it, and the smallest cap is 40. `:2186`
- `--format`: `table` on a TTY, a JSON array of row objects on a pipe. `json-envelope` writes the object described under [Output caps](#output-caps) on every call. `:2187`

The statement runs against a hardened connection: reads reach the registered views and nothing else, and nothing under the corpus root is writable. Before registration the connection is sized to the host: a memory cap derived from available RAM (half of physical RAM or 8 GiB, whichever is larger, never more than 80% of physical or available RAM, and never below 512 MiB) and a thread count of one per 2 GiB of that cap, capped at the CPUs the process may use. `ATIF_SQL_QUERY_MEMORY_LIMIT` (a DuckDB size such as `6GB`) and `ATIF_SQL_QUERY_THREADS` override both; a malformed value exits 64. The spill directory is a private `mkdtemp` (mode 0700) under the system temp dir, the only directory the sandbox grants, and it's removed when the process exits. Extension auto-install and auto-load are off, and the lance extension is loaded only when it's already installed, so registration never reaches the network (`packages/atif-cli/src/atif_cli/app.py`, `_configure_query_resources`).

`search_text` and `hybrid_search` are registered over the lake's text index only for a statement that calls one of them by name, since that is what loads the `lance` extension; a comment or a string that says `search_text` loads nothing. `hybrid_search(query_text, query_vec, top_k)` takes the query's vector as an argument, so `query` embeds nothing and stays free; its `min_sim` argument is the similarity floor of its dense side, and `atif-sql examples --requires text+vss` lists a tested call. The macro names the dataset by its path, bound before the sandbox locks, and the index is never attached, so the connection holds no table of it. A call with no index to read, or without the extension, fails with what is missing and the free command that builds it: exit `2`, kind `no_text_index`. When the index is behind the lake the rows are printed after a warning on stderr, as `search` prints it. Five of the macro's optional arguments narrow the text before it is ranked (`surfaces`, `since_ts`, `until_ts`, `only_session`, and `excluded_kinds`), `pool` sets how many passages the index is asked for, and a `WHERE` on its result filters the `top_k` rows it returned:

```
atif-sql query "SELECT session_id, step_id, matched_in, score FROM search_text('lake rebuild', 10, surfaces := ['message'], since_ts := ago('30 days'))"
```

Layered guards keep caller SQL from writing the corpus. DuckDB's file grants are read-write and it has no read-only grant, so `COPY ... TO <granted parquet> (USE_TMP_FILE false)` would overwrite one; the CLI therefore refuses every statement kind that names a file before executing anything, using DuckDB's own parser: `COPY`, `EXPORT`, `ATTACH`, `DETACH`, `INSTALL`, `LOAD`, `PREPARE` and `EXECUTE` exit 70 with kind `sandbox_refused`, for any uid, and a batch containing one of them runs nothing. So do `PRAGMA` and a `PIVOT` without an `IN` list: DuckDB 2.0's parser hands both back unexpanded, and a `PRAGMA` can be `COPY FROM DATABASE` or `IMPORT DATABASE` while a `PIVOT` can sit inside a `COPY`. `pragma_table_info('steps')`, `DESCRIBE`, `SHOW` and a `PIVOT ... ON col IN (...)` still run. The `lance` extension adds statements of its own that write to or describe a Lance dataset named by its path: `CREATE INDEX ... ON '<dataset>'`, `DROP INDEX`, `ALTER INDEX ... OPTIMIZE`, `OPTIMIZE '<dataset>'`, `VACUUM LANCE` and `SHOW INDEXES ON`. DuckDB's parser reports each as an `EXTENSION` statement, which is not on the list of kinds the sandbox runs, so each exits 70 like the rest; where the extension is not loaded they are parse errors (exit 64). `packages/atif-cli/tests/test_search_cli.py` holds every one of them to that.

Lance data is reached through the catalog and by no other name. DuckDB's file grants don't bind the `lance` extension: once it is loaded, its functions and its replacement scan open any Lance dataset the user can, and several of its functions write. `__lance_compact_files`, `__lance_optimize_index`, and `__lance_cleanup_old_versions` run from a `SELECT`. So the gate reads each statement's names from the tokens and the parse tree that DuckDB itself produces, and refuses three things with exit 70 and kind `sandbox_refused`:

- A lance name anywhere in the statement: `lance`, `lance_<anything>`, or `__lance<anything>`. That covers every function the extension registers and the catalogs the embeddings stores attach as (`lance_store`). Upper case, double quotes, a comment, and a line break don't hide a name, because the tokens are DuckDB's.
- A call of `query`, `query_table`, or `json_execute_serialized_sql`, which run SQL, or resolve a table name, built at run time.
- A table whose name holds `.lance`, which is a dataset named by its path. In a `SELECT` (`DESCRIBE` and `SUMMARIZE` included) the gate reads the table names from the parse tree, so a string that is only a value passes. DuckDB serializes no other statement's tree, so in any other statement a string or a quoted name that holds `.lance` is refused wherever it stands.

What is left is `search_text`, `hybrid_search`, `semantic_search`, and `message_embeddings`, whose bodies were written at registration over this corpus's own datasets. `packages/atif-cli/tests/test_search_cli.py` runs the statements that used to get through, in several spellings, and lists the functions a `LOAD lance` adds, so a new one under another name fails the test, and `packages/atif-cli/tests/test_search_hybrid_cli.py` runs them again on a connection that has `hybrid_search` registered.

Because a `0444` file mode doesn't bind root, `query` refuses to run as uid 0 (exit 77, kind `root_refused`) unless `ATIF_SQL_ALLOW_ROOT=1` is set, which logs a warning. Six other commands refuse root the same way (see [Running as root](#running-as-root)).

The connection's configuration is locked once the sandbox is armed, so `SET` is refused for every option except `TimeZone`, which stays open for rendering timestamps: `SET threads` and `SET memory_limit` exit 70 (`packages/atif-cli/src/atif_cli/app.py:642-647`, `packages/atif-cli/src/atif_cli/app.py:733-735`). A `DELETE` or `INSERT` against `lance_store.main.embeddings` used to reach the attached embeddings store, which the file grants don't cover; the lance rule refuses it with the other lance names, and the text index is not attached at all.

The lance rule is the CLI's own check of the statement's names, not a grant DuckDB enforces: below it, nothing stops the extension from reading or writing a dataset. A way to run SQL built at run time that the rule does not list would get past it, which is one more reason `query` is not a privilege boundary. SECURITY.md states this with the rest.

What caller SQL can still see: `duckdb_settings()` and `current_setting(...)` return the sandbox's own configuration, including the corpus root, the spill directory, the memory cap and every granted parquet path, which names every session id. DuckDB can't hide a setting from SQL and the grants have to be per file, so this is accepted: the caller is the local user, who can list the corpus and `SELECT session_id FROM sessions` anyway, and `query` isn't a privilege boundary (see SECURITY.md).

The views themselves carry no corpus path as statement text. The registry hands its globs and file lists to `read_json(?)` as bound parameters and builds the parquet readers through DuckDB's relation API, so a corpus root such as `o'brien ?; --$1` and transcript content carrying SQL text both register as data (`packages/atif-duck/src/atif_duck/infrastructure/registry.py`). A session directory whose name fails the session id boundary (`packages/atif-duck/src/atif_duck/domain/session_id.py`) registers nothing and is logged once.

Without the lake, every session is loaded from its stored document on each run, through the loader the lake itself is loaded with: the sessions are staged under the query's spill directory, their rows are read into temporary tables before the sandbox locks the connection, and the staged files are removed, so the statement is granted none of them. The views return the same rows either way. Loading a whole corpus this way on every run is slow on a large one, and the rows are held in the query's memory, so a statement over a large corpus can run out of it. The warning the command prints says that a lake makes it fast, and the out-of-memory error's hint says to run `atif-sql lake rebuild` (or raise `ATIF_SQL_QUERY_MEMORY_LIMIT`), because the lake answers the same query in bounded memory. The fallback stays for a corpus the lake doesn't hold yet, a lake whose schema is stale, and small corpora. `--no-lake` asks for it, so it prints no warning.

Exit codes: `2` `no_text_index` (the statement calls `search_text` or `hybrid_search` and there is no text index to read), `64` parse error, a malformed `ATIF_SQL_QUERY_*` override, an output cap that is negative or below 40 characters, or `--all-corpora` with `--no-lake`, `65` catalog error, `65` embedding mismatch, `65` `sessions_refused` (the rows were printed, and without a lake at least one stored session couldn't be read and is in none of them), `70` runtime error, `70` `sandbox_refused` (a statement kind the sandbox never runs, or a statement that reaches Lance data by a name outside the catalog), `77` `root_refused`, `78` `lake_unavailable` (`--all-corpora` without a usable lake). A result the caps cut still exits `0`. `packages/atif-cli/src/atif_cli/app.py:2281-2300`

#### Output caps

The caps exist so that one query can't flood an agent's context: `SELECT * FROM steps` can return far more text than a context holds. They're opt-in. With neither flag and neither variable set, every format writes its plain form, and so does a capped query whose result fits: the same bytes, a bare array on a pipe.

`--max-rows N` stops the read at row N+1, so the rest of the scan never reaches the client, and that one extra row is the whole evidence for `more_rows`: the output says more rows exist, never how many (`packages/atif-cli/src/atif_cli/output.py:374`). `--max-cell-chars N` keeps the start and the end of a long cell and replaces the middle with `...[K chars clipped]...`, where K is the number of characters removed; the marker counts toward N, so a clipped cell is at most N characters (`packages/atif-cli/src/atif_cli/output.py:186`). The middle goes because both ends carry signal: the start of a tool result says what ran and the end says how it finished. A character is a Unicode code point, the unit DuckDB's `length()` counts, so multi-byte text is never cut inside an encoded character, and a cut also steps past combining marks, variation selectors, emoji modifiers and zero-width joiners so an accent or a joined emoji stays whole. NULL and numbers are never clipped; a list, struct or map is measured as its JSON text and, when too long, replaced by that text clipped, so a clipped cell is always a string (`packages/atif-cli/src/atif_cli/output.py:226`).

A result that lost rows or characters never has the shape of a complete one, and the report is on stdout in every format:

| Format | Complete result | Cut result |
| --- | --- | --- |
| `table` | grid, then `(N rows)` | the same, then one line: `truncated: more_rows=true clipped_cells=3 max_rows=50 max_cell_chars=2000` |
| `csv` | header and rows | the same, then that line as a final record starting `# ` |
| `json` | bare array of row objects | one object: `{"truncated": true, "more_rows": true, "clipped_cells": 3, "max_rows": 50, "max_cell_chars": 2000, "columns": [...], "rows": [...]}` |
| `json-envelope` | that object with `"truncated": false` | that object |

In the object, `rows` is the array `json` would have written, `columns` holds its keys in order (so an empty result still names them), `truncated` is true when either of `more_rows` and `clipped_cells` is, and `max_rows` and `max_cell_chars` echo the caps in force (`null` for none). The report fields come first, so a reader that sees only the start of the output still learns it was cut (`packages/atif-cli/src/atif_cli/output.py:487`).

`json` under a cap can't stream: whether to open with `[` or `{` is known only after the last row is read, so the capped result is held until then (`packages/atif-cli/src/atif_cli/output.py:409`). That is at most `--max-rows` rows; with a cell cap alone it is every clipped row, so set both. The table and CSV still stream, because their notice comes last. [Why `json` changes shape under a cap](#why-json-changes-shape-under-a-cap) gives the reasoning.

## Paid analysis and embeddings

`analyze --no-dry-run` and a real `embed` run under a paid provider are the two commands here that spend money. `analyze --no-dry-run` calls language models on the model host `ATIF_SQL_LLM_HOST` names, and `embed` calls the corpus's embedding provider, each with the credential it reads from the environment. Both are safe to try first: a bare `analyze` is a dry run, and `embed --dry-run` prints its plan. What each stage writes is listed under `analytics` and `vss` in [Views and macros](views-and-macros.md).

### `analyze`

```
atif-sql analyze [OPTIONS]
```

Run the LLM analytics pipelines: classify, conflicts, friction, and perceived, plus narrate when
`--narrate` asks for it and review when `--review` does.
`packages/atif-cli/src/atif_cli/app.py:2926`

A bare `atif-sql analyze` is a dry run: it prints the plan and a cost estimate for each stage and calls no model. `--no-dry-run` runs the stages and bills the account behind the model host's credential. Two ceilings bound a real run: `--max-sessions` (50 sessions for each stage) and `--max-cost-usd` (25 USD for the run). The schedule that [`cron install`](#cron-install) prints sets both out of reach.

`ATIF_SQL_LLM_HOST` names the model host, which receives the calls of a real run and bills them: `bedrock` (Amazon Bedrock, the default, in `us-east-1` or the Region `ATIF_SQL_LLM_REGION` names), `openai`, `anthropic`, or `google`. [Models for analysis](configuration.md#models-for-analysis) has the credential each host reads.

The stages run on the model family `ATIF_SQL_LLM_FAMILY` names: `openai` (GPT-6), `anthropic`
(Claude), or `google` (Gemini). Unset, the family is the host's own, and on `bedrock` it is
`openai`. Each stage calls a model of one size class (`small`, `medium`, `large`, or `xlarge`,
the same class in every family), or the model its `ATIF_SQL_LLM_MODEL_<STAGE>` setting names, as
`name` or as `host:name` to send that stage to another host. [Models for analysis](configuration.md#models-for-analysis) has the table of models by size and family.

The summary says who is called. Each stage's dry-run plan carries `host` beside `model`, the id that host takes, and `models` lists every stage of the run with its `stage`, `host`, `model` (the model's name) and `model_id`, in a dry run and in a real one:

```text
$ ATIF_SQL_LLM_HOST=openai atif-sql analyze | jq -c '.models[]'
{"stage":"classify","host":"openai","model":"gpt-6-luna","model_id":"gpt-6-luna"}
{"stage":"conflicts","host":"openai","model":"gpt-6.3-astra","model_id":"gpt-6.3-astra"}
{"stage":"friction","host":"openai","model":"gpt-6-luna","model_id":"gpt-6-luna"}
{"stage":"perceived","host":"openai","model":"gpt-6.2-sol","model_id":"gpt-6.2-sol"}
```

A real run first checks that every host its stages call has a credential, by presence alone. A host without one stops the run with exit `78` (`host_not_ready`) before a session is read or a model is called, and the error names the host and the variable to set. A dry run makes no such check and needs no credential. [`status`](#status) reports the same readiness.

Transcripts carry tool results as size stubs unless
`ATIF_SQL_SESSION_TEXT_TOOL_RESULT_BODIES=true`; the narrate and review stages have bounds of their own and always send the opening and the ending of each result.

It takes no `--agent`. Set `ATIF_SQL_AGENT=codex` or pass `--corpus-root` to analyze the Codex corpus (see [Agent and corpus](#agent-and-corpus)).

Flags:

- `--since-days`: restrict the stages to sessions whose last step is within N days; default `30`. `packages/atif-cli/src/atif_cli/app.py:2928`
- `--limit`: cap the number of sessions, newest-first, per stage. `:2929`
- `--max-sessions`: hard per-run session ceiling per LLM pipeline; overrides `ATIF_SQL_LLM_MAX_SESSIONS_PER_RUN`, default 50. `:2930`
- `--max-cost-usd`: hard per-run dollar ceiling across all LLM pipelines, checked against running actual usage; overrides `ATIF_SQL_LLM_MAX_COST_USD_PER_RUN`, default 25.0. `:2931`
- `--no-dry-run`: execute the LLM stages for real, which costs money; the default is a dry run emitting plan dicts and cost estimates. `:2934`
- `--llm-only`: accepted and ignored. Every stage is an LLM stage, and the flag exists so existing crontab lines keep parsing. `:2935`
- `--skip-classify`: opt out of the classify stage. `:2936`
- `--skip-conflicts`: opt out of the conflicts stage. `:2937`
- `--skip-friction`: opt out of the friction stage. `:2938`
- `--skip-perceived`: opt out of the perceived stage. `:2939`
- `--narrate`: also run the narrate stage, which is off by default. `:2940`
- `--review`: also run the review stage, after narrate; off by default. `:2941`
- `--corpus-root`: override the materialized corpus root. `:2942`
- `--lake` / `--no-lake`: read session data from the lake when it holds the corpus (default), or from the per-session files. `:2943`
- `--format`: summary format. `:2944`

Session data comes from the lake when it holds the corpus; a session whose lake rows aren't its current artifacts is read from its stored document, and with no usable lake the command warns once and reads every session that way. Either way a session goes through one loader, so the rows are the same. The summary's `session_source` says which source ran (`lake` or `files`), and on the lake `sessions_read_from_files` counts the sessions the last stage read from their stored documents. If a lake read fails partway (a `lake rebuild` swapped the lake out from under the run), the command warns once, reads stored documents for the rest of the run, and reports `lake_read_failed: true`. The plans, the rendered transcripts and the checkpoint bounds are the same whichever source runs. Outputs land under the corpus's `analytics/` directory either way. `:3110-3144`

classify and conflicts skip non-interactive sessions (`session_outcomes.kind` of `turn_audit` or `one_shot_job`), and friction and perceived read human turns only. The deterministic authorship views (`user_steps`, `human_turns`, `session_outcomes`) are plain views, so they need no `analyze` run.

Exit codes: `0` the run finished. A run the dollar ceiling stopped also exits `0`, and its summary carries `budget_exhausted: true` (`packages/atif-analytics/src/atif_analytics/application/analyze.py:273`). `64` a usage error. `77` `root_refused` (`packages/atif-cli/src/atif_cli/app.py:3069`). A setting that fails validation, such as an unknown `ATIF_SQL_LLM_HOST`, a family the host doesn't serve, or a model name the host doesn't have, exits `64` with one line that names the variable.

`78` `host_not_ready`, with `--no-dry-run` only, in two cases. Before the run: no credential could be confirmed for a host its stages call (its key variable is unset or holds whitespace at an end, or the AWS credential chain gave none or stopped on an error), and nothing is read or called. During the run: a host answers with a configuration fault that has a name (an authentication or permission failure, a model the host doesn't have, a feature it doesn't support, a used-up quota, or AWS credentials that don't resolve), or the client for a host can't be built (a missing SDK, an `ATIF_SQL_LLM_REGION` that isn't a Region code, an endpoint an SDK refuses). The rows finished before it are kept and no later stage runs. Any other rejected request belongs to its one session: that session is queued for retry with the attempt counted, and the run carries on. One such case ends the run: when three or more sessions of a stage are rejected with no named cause, none is answered, and none fails another way, those sessions are queued with the attempt counted and the run exits `78`, saying the host rejected every request the stage has sent.

#### The narrate stage

`--narrate` adds a fifth stage after the others. It writes a plain-language account of every session:
what the agent was trying to do, what it did, and where things stood, one row per window of the
session, a short story per subagent, and one short story per session. It describes and doesn't judge.
Every session is eligible, `one_shot_job` and `turn_audit` sessions included.
`packages/atif-analytics/src/atif_analytics/application/use_cases/narrate.py`

- Streams. A session is narrated as its main chain plus one stream per subagent, keyed by the
  `agent_id` its sidechain steps carry (sidechain steps with no agent id share the stream
  `unattributed`). Each stream has its own windows, its own `window_index`, and its own read
  position. The converter's declared subagent list (the rows of the `subagents` view) says which
  call launched each subagent, including a subagent launched by another subagent.
- Windows. A window closes where the transcript marks a change: before a human turn, before a
  compaction summary, before a step that launches a subagent (`Agent` or `Task`), after one returns
  (or before a background task's notification), and, inside a subagent, before a further message
  from the agent that launched it. With no mark, it closes when the next step would take it past
  `ATIF_SQL_NARRATE_WINDOW_MAX_CHARS` rendered characters (default 30000). A window under
  `ATIF_SQL_NARRATE_WINDOW_MIN_CHARS` (default 2000) isn't closed at a mark and runs on into the
  next steps. `packages/atif-analytics/src/atif_analytics/domain/narration.py`
- Subagents. Subagents are narrated before the stream that launched them, deepest first, siblings
  side by side. Each one's windows are folded into a story and a digest of two to four sentences. The
  window where the work of a subagent ends is shown that digest, so the narration says what the
  subagent was asked, what it did, and what it returned. A window that launches a subagent still
  running at its end is told only that, because the digest describes work the agent hadn't seen
  yet. A foreground subagent returns on its launching step and a background one on a later task
  notification. A notification the harness queued while the agent was busy isn't a step: the
  converter keeps it as a `session_events` row (`event_type` `attachment`, `subtype`
  `queued_command`), narrate reads those rows, and the return is placed at the first step of the
  launching stream that isn't earlier than the notification. Where nothing shows the report coming
  back, `subagent_stories.returned` is false and the end is placed by timestamp, at the first step
  of the launching stream after the last step of the subagent. A subagent the launching stream
  never outlasts is said to be still running.
- Window ends. Each call is told what closed its window (the human speaks next, a compaction, a
  subagent launch or return, the size limit) and that the session goes on after it, or that the
  window is the last one recorded so far. The window's transcript says the same on its first and
  last lines. No narration is asked to say the session or the transcript ended: the rows are
  append-only, so a session resumed after its last window was narrated keeps that row. The last
  window of a subagent and its story are told whether the transcript shows the launching agent
  receiving the report.
- Who wrote a line. A window's transcript labels a person's messages `human` and every other
  user-role message with its source: `stop_hook`, `task_notification`, `goal_checkin` (the harness
  restating a session's goal while background work runs), `queued_command` (a message another
  agent or session queued), `audit_prompt`, `harness`, or `parent_agent` in the steps a subagent
  took. The prompt says that only `human` lines are a person. Machine-written messages are shown to
  1,200 characters (the other stages show 300), enough for a notification's status and summary.
- Carry-over. Each model call gets the previous window's narration and the last
  `ATIF_SQL_NARRATE_CARRY_STEPS` raw steps of that window (default 6, at most
  `ATIF_SQL_NARRATE_CARRY_MAX_CHARS` characters, default 4000), then the new window. No call reads
  older steps again.
- What a call is shown. Tool arguments are previewed at `ATIF_SQL_NARRATE_TOOL_INPUT_CHARS`
  characters (default 1200; the other stages read 400). Each tool result is shown as its opening
  `ATIF_SQL_NARRATE_TOOL_RESULT_HEAD_CHARS` characters (default 300) and its last
  `ATIF_SQL_NARRATE_TOOL_RESULT_TAIL_CHARS` (default 200), where a command's summary lines are. A
  failed result keeps its last `ATIF_SQL_NARRATE_TOOL_RESULT_FAILED_TAIL_CHARS` (default 300)
  instead and opens with `[failed]`. A head of 0 shows a result as its size only. Each cut reads
  `…(+N chars not shown here)`, and the prompt says the text was whole in the session, so a
  narration doesn't report the output as truncated. A result the harness saved to a file (Claude Code
  replaces a large output with a `<persisted-output>` stub and a preview, and an MCP result over
  the token limit with an error line that names the file) is marked
  `[persisted to PATH, SIZE]`, and its opening and ending are cut from the copy of that file in the
  session's source archive (`sessions/<id>/source/<id>/tool-results/`). Only the filename from the
  stub is used and only that archive is searched; when the copy isn't there, the transcript's
  preview is shown and said to be a preview. These bounds apply to this stage alone:
  `ATIF_SQL_SESSION_TEXT_TOOL_RESULT_BODIES` doesn't apply to it, and the other stages still read a
  result as its size.
- Rows. `session_narration` holds `session_id`, `agent_id` (NULL on the main chain, as in `steps`),
  `window_index`, `first_step_uuid` and `last_step_uuid` (each a step's `source_uuids[0]`, so a
  window joins back to its steps), `started_at`, `ended_at`, `step_count`, `boundary`
  (`human_turn`, `compaction`, `subagent_start`, `subagent_end`, `parent_message`, `size_cap` or
  `session_end`), `intent`, `actions`, `outcome`, `model_id`, `prompt_digest` and `narrated_at`.
  `subagent_stories` holds one story per subagent with its `digest`, `returned`, and the
  `window_count` and `step_count` it covers. `session_stories` holds one story per session with the
  main-chain `window_count` and `step_count` it covers and the `subagent_count` and
  `subagent_window_count` folded into it. All three are views over append-only parquet under
  `analytics/`.
- Step ranges. Each of the three views ends on `first_step_id` and `last_step_id`, the
  `steps.step_id` of `first_step_uuid` and `last_step_uuid`, so a row points at steps a reader can
  open: `SELECT * FROM steps WHERE session_id = ... AND step_id BETWEEN first_step_id AND
  last_step_id`. Subagent steps sit inline in that range with their own `agent_id`, so a
  main-chain window's own steps are the ones whose `agent_id` is NULL. The parquet stores the
  uuids only. The view resolves them against `steps` when
  it's read, in one scan of `steps` that both columns share. The scan runs even when a query
  doesn't select either column
  (`packages/atif-duck/src/atif_duck/infrastructure/analytics.py:140-155`). An id is NULL when no
  step has that uuid as its first source uuid: the session's rows aren't in the lake yet, or a
  later converter version grouped its records into steps differently.
- Resuming. A stream's read position is its last window row. When a session grows after it was
  narrated, the next run continues each stream from the step after its own `last_step_uuid` with
  its next `window_index`, leaves the earlier rows alone, and tells again the stories whose windows
  grew; the story views show the newest.
- Output cap. Every narrate call sends the model's own output limit as its cap (131,072 tokens for
  GPT-6.1 Sol and 128,000 for every other model in the registry), because reasoning tokens count
  toward the cap. A call that still stops on length is retried once at a lower effort
  and then fails; a failed call writes no row, and the session goes on the retry queue.
- Model. The stage runs on the small model tier (`ATIF_SQL_LLM_SIZE_NARRATE`).
  `ATIF_SQL_LLM_MODEL_NARRATE` points it at one model by name instead (`gpt-6.1-terra` is the one
  name the registry holds outside the size tiers), and `ATIF_SQL_LLM_EFFORT_NARRATE` sets the
  reasoning effort of its calls. Neither setting changes another stage.
- Cost. The stage makes one call per window plus one per story. `--max-sessions` and `--max-cost-usd` bound it like the other stages,
  and the dollar ceiling is checked before every call, so a long session stops partway and
  continues on the next run. The dry run reports the planned `windows`, `subagent_streams`,
  `stories` and their estimated cost.

To run narrate alone, skip the other four:

```
atif-sql analyze --narrate --skip-classify --skip-conflicts --skip-friction --skip-perceived
```

#### The review stage

`--review` adds a stage after narrate. It reads each session's narrations, opens the steps worth a
closer look, and stores where the agent fell short. A finding is a pair, what the agent should have
done (`expected`) and what it did (`actual`), under a checklist heading, with quotes of the steps
that show it. There's no severity and no confidence: a finding is its quotes.
`packages/atif-analytics/src/atif_analytics/application/use_cases/review.py`

- The pass bar. Every quote names a step by its number in the call and is searched for in that
  step: its message, its tool calls' arguments and its tool results, verbatim once whitespace is
  collapsed. A finding with a quote that isn't in its step, a step number the call wasn't shown, a
  quote under 12 characters, or no quote is dropped and counted. A narration is what a review reads
  to decide which steps to open. It's never evidence: a finding that quotes a narration isn't
  stored. The check proves the quoted text is in the cited step; it doesn't prove the quote supports
  the finding's reading of it. `packages/atif-analytics/src/atif_analytics/domain/review.py`
- Routes. `ATIF_SQL_REVIEW_ROUTE=narration` (the default) makes two kinds of call per session. A
  triage call reads the session story and every window's narration and names at most
  `ATIF_SQL_REVIEW_MAX_WINDOWS` windows (default 8). Review calls then read the steps of those
  windows, plus the session's last main-chain window unless
  `ATIF_SQL_REVIEW_ALWAYS_LAST_WINDOW=false`, since that window holds the agent's closing report.
  `ATIF_SQL_REVIEW_ROUTE=steps` makes no triage call and needs no narration: every step of every
  stream is read. Steps over `ATIF_SQL_REVIEW_CALL_MAX_CHARS` rendered characters (default 40000,
  about one window) are split across calls at window ends, so each call reads one stretch of work. There's no tool loop on either route, so a session's calls
  are bounded before the first one is made.
- The checklist. Nine headings: `procedure`, `output_requirements`, `tool_selection`,
  `tool_arguments`, `tool_results`, `progress_completion`, `grounding`, `answer_quality` and
  `configuration`. The prompt gives them as places to look, tells the model not to judge style or a
  person's decision, and says that hook and harness text isn't the person speaking.
- The goal file. `ATIF_SQL_REVIEW_GOAL_FILE` names a plain-text file that says what the operator
  wants from the agent, which failures matter most, and which to ignore; at most 8,000 characters
  are read. It goes last in every prompt as one JSON string, under a header saying it's never by
  itself a reason for a finding. An example is at
  `packages/atif-analytics/examples/review-goal.example.md`. A path that's set and unreadable stops
  the run.
- What a call is shown. Tool arguments at `ATIF_SQL_REVIEW_TOOL_INPUT_CHARS` characters (default
  2000) and each tool result as its first `ATIF_SQL_REVIEW_TOOL_RESULT_HEAD_CHARS` (default 1500)
  and last `ATIF_SQL_REVIEW_TOOL_RESULT_TAIL_CHARS` (default 1500). Lines carry the labels and
  the cut wording the narrate stage uses.
- Sampling. Sessions are admitted newest-first up to `--max-sessions`. Kinds in
  `ATIF_SQL_REVIEW_SKIP_KINDS` are left out (default `turn_audit`: an audit is a reviewer's own
  session) and don't count against the cap. One-shot jobs and sessions with no human turn are read
  like any other. On the narration route a session with no narration, or one whose steps run past
  its last narrated window, waits for a later run and is reported as `unnarrated`. Trailing steps
  that render nothing don't count: narrate writes no window for them.
- Rows. `session_findings` holds `session_id`, `agent_id` (the stream of the anchor step, NULL on
  the main chain), `window_index` (NULL on the steps route), `first_step_uuid` (the anchor: the
  earliest step quoted), `last_step_uuid`, `heading`, `expected`, `actual`, `evidence_step_uuids`
  and `evidence_quotes` (parallel lists), `finding_key`, `route`, `model_id`, `prompt_digest`,
  `rubric_digest` (the checklist and the goal file) and `reviewed_at`. `finding_key` is the
  session, the heading and the anchor step, so the same finding found again has the same key, and
  the view keeps the newest row per key. `session_reviews` holds one row each time a session is
  read: `route`, `status` (`reviewed` or `refused`), `windows_offered`, `windows_opened`,
  `steps_read`, `calls`, `findings`, `dropped`, `dropped_reasons` (a JSON object), the session's
  first and last step uuid, and the same provenance columns. A session with a review row and no
  finding was read and nothing was found.
- Model. On the `bedrock` and `anthropic` hosts the stage names its model, `claude-sonnet-5-6` by
  default, so that on Bedrock the reviewer isn't from the default narrator's vendor. On the
  `openai` and `google` hosts, which don't serve that model, the default is the host's medium
  model (`gpt-6.1-terra`, `gemini-4-hydrogen`), which is the narrator's vendor: to review with
  another vendor's model there, set `ATIF_SQL_LLM_MODEL_REVIEW` to `host:name`, such as
  `anthropic:claude-sonnet-5-6`, and give that host its key. `ATIF_SQL_LLM_EFFORT_REVIEW` sets the
  reasoning effort of its calls, and an empty model name falls back to
  `ATIF_SQL_LLM_SIZE_REVIEW` (default `medium`) in the run's family. Every call sends the model's
  own output limit as its cap. On Bedrock, an AWS account with access to the GPT-6 models only
  fails on this stage until the setting names a model it can call.
- Cost. `--max-sessions` and `--max-cost-usd` bound it like the other stages, and the dollar
  ceiling is checked before every call. A session stopped by the ceiling or by a failed call writes
  nothing; a failed one goes on the retry queue. The dry run reports the calls and an upper bound
  on cost, assuming every session opens its largest windows.

To narrate and review in one run, with nothing else:

```
atif-sql analyze --narrate --review --skip-classify --skip-conflicts --skip-friction --skip-perceived
```

### `embed`

```
atif-sql embed [OPTIONS]
```

Embed unembedded corpus steps and append them to the Lance store, with EmbeddingGemma 2 on this machine or with a hosted embedding model.
`packages/atif-cli/src/atif_cli/app.py:3302`

`ATIF_SQL_EMBED_PROVIDER` picks the embedder:

- `gemma` runs EmbeddingGemma 2 on this machine through ONNX Runtime, free, at 768 dimensions (512, 256, or 128 with `ATIF_SQL_OUTPUT_DIMENSION`). It needs the `local` extra: `uv tool install 'atif-sql[local]'` adds `onnxruntime`, `tokenizers`, `numpy`, and `huggingface-hub`, 164 MB of packages measured on Linux x86_64. `packages/atif-embed/src/atif_embed/infrastructure/gemma_local.py:432`
  - `ATIF_SQL_GEMMA_VARIANT` picks the weights. `q4` holds 4-bit weights, downloads 207 MB, and writes `<corpus_root>/embeddings_lance_gemma_q4`. `fp32` holds the published weights, downloads 1,117 MB, and writes `<corpus_root>/embeddings_lance_gemma`. Each size is the model file, its weights file, and `tokenizer.json`, as the Hugging Face API lists them. The two write different vector spaces, so neither reads the other's store.
  - `fp32` writes the vectors that a local store written through PyTorch holds, under the same recorded model, so it reads and extends such a store with nothing embedded again. Every other recorded model carries the first eight characters of the revision, as in `google/embeddinggemma-2:q4@daa72c51`, so a store refuses vectors from another revision of the files.
  - The files download once from `onnx-community/embeddinggemma-2-ONNX` at a pinned revision into `~/.atif-sql/models`, or the directory `ATIF_SQL_GEMMA_MODEL_DIR` names, and no later run reaches the network. With `HF_HUB_OFFLINE=1` a run that finds no files fails in place of downloading.
  - `ATIF_SQL_GEMMA_THREADS` (default 4), `ATIF_SQL_GEMMA_BATCH_SIZE` (default 32), `ATIF_SQL_GEMMA_MAX_TOKENS`, and `ATIF_SQL_GEMMA_DEVICE` (`auto`, `cpu`, `cuda`) tune it. A step is read up to 2,048 tokens under `q4` and up to the model's 8,192-token window under `fp32`, which is what a store written through PyTorch holds; a step at the full window takes several gigabytes of memory on a CPU, and `ATIF_SQL_GEMMA_MAX_TOKENS` sets the cap for either variant. The run warns when it cuts a step there.
  - A local store written by atif-sql 0.10.0 or older selects `fp32` by itself. That store needs the `local` extra installed again, because the extra changed what it holds, and one run that may reach the network: the first `embed` or `search` downloads the 1,117 MB `fp32` files, and with `HF_HUB_OFFLINE=1` set it exits `70` until they are on disk. The PyTorch packages and the checkpoint in the Hugging Face cache are no longer used.
- `cohere` sends step text to Cohere Embed v4 on Amazon Bedrock, which bills the AWS account, and writes `<corpus_root>/embeddings_lance` at 1024 dimensions (256, 512, or 1536 with `ATIF_SQL_OUTPUT_DIMENSION`). The account needs access to the model in `us-east-1`, or in the Region `ATIF_SQL_REGION` names (`packages/atif-embed/src/atif_embed/infrastructure/settings.py:176`).
- `openai` sends step text to `text-embedding-3-large` on the OpenAI API with `OPENAI_API_KEY`, and writes `<corpus_root>/embeddings_lance_openai` at 1024 dimensions (any width from 256 to 3072).
- `google` sends step text to `gemini-embedding-2` on the Gemini API with `GOOGLE_API_KEY` or `GEMINI_API_KEY`, and writes `<corpus_root>/embeddings_lance_google` at 768 dimensions (any width from 128 to 3072).
- `cohere-api` sends step text to `embed-v5.0-pro` on the Cohere API with `CO_API_KEY`, and writes `<corpus_root>/embeddings_lance_cohere_api` at 1024 dimensions (256, 512, 768, 1536, or 2048). It needs the `cohere` extra: `uv tool install 'atif-sql[cohere]'`.

Each of the last three bills the account behind its key. A real run under one of them checks that the key is set, and that the `cohere` extra is installed for `cohere-api`, before it downloads, reads or writes anything, and exits `78` with the variable or the install command when it isn't.

With `ATIF_SQL_EMBED_PROVIDER` unset, a corpus that already holds one paid provider's store uses that provider, a corpus that holds none uses `gemma`, and a corpus that holds stores from two or more paid providers exits `78` until the variable names one. A key in the environment never selects a provider. With `ATIF_SQL_GEMMA_VARIANT` unset, a corpus that already holds the `fp32` store uses `fp32` and every other corpus uses `q4`. A store counts once vectors have been written to it. [Embeddings](configuration.md#embeddings) states the rule in full, and `--dry-run` prints the provider, the model, and the store a run would use.

Each store is stamped with the model and width that wrote it, so a store written by one provider or variant refuses another's vectors rather than mixing two vector spaces. `ATIF_SQL_LANCE_URI` names one store for all of them.

The store is read and written through DuckDB's `lance` extension, a 93 MB download that takes 317 MB on disk on Linux x86_64 (both vary by platform). A real run installs it first when it's missing, and `--install-extension` installs it and does nothing else. `query` and `search` never install it (`packages/atif-cli/src/atif_cli/app.py:3392-3400`).

It takes no `--agent`. Set `ATIF_SQL_AGENT=codex` or pass `--corpus-root` to embed the Codex corpus (see [Agent and corpus](#agent-and-corpus)).

Flags:

- `--limit`: cap the number of steps embedded this run. `packages/atif-cli/src/atif_cli/app.py:3304`
- `--all`: explicitly embed every unembedded step, a full backfill. `:3305`
- `--dry-run` / `--no-dry-run`: `--dry-run` previews only; it emits the plan JSON with keys `pipeline, discovery, candidates, batches, batch_size, concurrency, provider, model, dim, store, limit, dry_run` and makes no embedding calls. With neither, a run that has `--limit` or `--all` is real. `--no-dry-run` matters with `--prune-orphans`, which is a dry run without it. `:3306`
- `--install-extension`: install the lance DuckDB extension and exit. It calls no model and leaves the store as it is. `:3307`
- `--prune-orphans`: count the stored rows whose uuid no lake step carries, and with `--no-dry-run` delete them; it never calls a model. `:3308`
- `--lake` / `--no-lake`: discover the steps to embed from the lake when it holds the corpus (default), or from the per-session files. `:3309`
- `--corpus-root`: override the materialized corpus root. `:3310`
- `--format`: output format. `:3311`

A real run requires an explicit scope: a bare `atif-sql embed` exits `64` with a hint rather than starting an unbounded backfill. `:3468-3479`

Exit codes: `0` success, `64` missing `--limit` or `--all`, or an `ATIF_SQL_OUTPUT_DIMENSION` the provider can't emit, `70` runtime (a failure of the embedding provider, DuckDB, or Lance that a later run may not meet, such as a hosted provider that can't be reached, is out of quota, or answers nine requests in a row with another number of vectors than texts: safe to retry), `78` terminal state, where the store or its config needs operator action and unattended lanes suppress retries. A provider without its extra (`local` for `gemma`, `cohere` for `cohere-api`) and a vendor API whose key isn't set, or begins or ends with whitespace, exit `78` before the run downloads the `lance` extension, reads the corpus, or creates a store; the hint gives the install command or the variable to set, and the other providers as the other way out (`packages/atif-embed/src/atif_embed/infrastructure/providers.py:64-96`). A key or a model the provider refuses exits `78` on the first request. So does a store holding a Lance dataset the extension can't open, such as one whose newest manifest is cut short: embed stops before any text reaches the embedder, and the message names the store and says to restore it or move it aside (`packages/atif-embed/src/atif_embed/infrastructure/lance_store.py:320-329`). `--prune-orphans` exits `78` (`lake_unavailable`) without a usable lake, and refuses to delete while a session of the corpus is pending a lake write. `packages/atif-cli/src/atif_cli/app.py:3372-3383`

## Storage and schedule

The lake is the copy of every corpus that the reading commands query, and the text index that `search` ranks lives under it. Build both once with `lake rebuild`; every later `materialize` keeps them current. `corpus slim` shrinks a corpus written by an earlier version, and `cron` prints a schedule that keeps everything refreshed. Every command here is free to run. The schedule is the exception to read about before installing it, because two of its lanes spend money.

### `lake`

```
atif-sql lake COMMAND
```

Build, check and maintain the DuckLake every corpus is queried through.
`packages/atif-cli/src/atif_cli/lake.py:34`

The group is attached to the root router by `app.command(lake_app)` in `packages/atif-cli/src/atif_cli/app.py`, and the lake itself lives in `atif_duck.infrastructure.lake`. The lake root defaults to `ATIF_SQL_LAKE_ROOT`, else `~/.atif-sql/lake`, and holds every corpus. All four commands are offline except the one-time installs of the `ducklake` and `lance` extensions that `rebuild` makes. After a `rebuild`, every `materialize` keeps the lake current, and `query`, `read`, `find`, `sessions`, `describe`, `search`, `analyze`, and `embed` read it instead of opening each session's files. `--format` takes the same values as everywhere else: a table (or human lines) on a TTY, JSON on a pipe.

### `lake rebuild`

```
atif-sql lake rebuild [OPTIONS]
```

Load every corpus's per-session artifacts into a fresh lake, then swap it into place.
`packages/atif-cli/src/atif_cli/lake.py:167`

Flags:

- `--corpus-root`: a corpus to load; repeat for more. Default: every corpus the current lake holds, plus every directory under `ATIF_SQL_CORPUS_BASE` (default `~/.atif-sql/corpus`) that holds `sessions/`. `:169`
- `--empty-corpus-root`: the spelling cyclopts gives an empty list. It selects the default, the same as leaving `--corpus-root` out. `:169`
- `--lake-root`: the lake to rebuild. `:170`
- `--text-index` / `--no-text-index`: build the text index inside the new lake (default), installing DuckDB's `lance` extension first when it is missing. `--no-text-index` skips both, and the lake then has no index until a `materialize` pass builds one, which it does only where the extension is already installed.
- `--format`: report format.

The new lake is built beside the old one under the writer lock and renamed into place when complete, so a reader sees one lake or the other. It installs the `ducklake` DuckDB extension first when it is missing, which is the one network fetch the lake needs; `query` never installs it.

The text index is built inside the new lake from the rows just loaded, before the rename, so the lake and its index arrive together (`packages/atif-duck/src/atif_duck/infrastructure/text_index.py`, `sync_text_index_locked`). It is one Lance dataset of passages, `<lake root>/text/passages.lance`, with a full-text index over them, and a state file beside it. Building it needs DuckDB's `lance` extension (93 MB to download and 317 MB on disk on Linux x86_64, and it varies by platform), a download that this command makes when the extension is missing, and that `query`, `search` and `materialize` never make. When the download fails (no network, or a platform DuckDB publishes no build of the extension for: macOS on Intel, Windows on ARM, musl Linux), the command warns, builds the lake without an index, and exits `0`. Build time and size grow with the text of the corpus: every message and every tool call's arguments in full, and up to 2,000 characters of each tool result.

The report's `text_index` is `current` with the passage count, `extension_missing`, `behind` with the error when the build failed (the lake is in place, and the next `materialize` builds the index), or null with `--no-text-index`. The table form prints it as a `text index:` line.

A session whose stored document can't be loaded never stops the rebuild. The ATIF SDK refuses the document, a value in it does not fit its column, or the operating system won't let the loader read the file: the session is left out of every lake table, every other session is loaded, and the report says so. `refused` counts such sessions, `refused_sessions` lists each one's `corpus`, `session_id` and `reason`, each entry of `corpora` carries its own `refused` count beside `sessions`, and the table form prints one `REFUSED` line a session on stderr. The `reason` of a session whose file couldn't be read starts with `the stored document could not be read`: nothing is known against that document, and the next rebuild that can read it loads it. A failure that is the machine's and not the document's (no memory, no disk) stops the rebuild instead, names the session it happened on, and leaves the previous lake in place. A rebuild also takes the sessions it loaded off the list an `ingest` corpus keeps of sessions owed to the lake.

Exit codes: `0` the lake was rebuilt and holds every session, `64` no corpus to load, or two corpora with the same directory name, `65` `sessions_refused` (the lake was rebuilt and is in place, without the sessions the report lists), `78` `lake_unavailable` (the rebuild failed and the previous lake is unchanged: another writer held the lock past the timeout, or the machine ran out of memory or disk).

### `lake verify`

```
atif-sql lake verify [OPTIONS]
```

Compare every session's lake rows with its per-session artifacts.
`packages/atif-cli/src/atif_cli/lake.py:329`

Flags:

- `--corpus-root`: verify only this corpus; repeat for more. Default: every corpus the lake holds. `:331`
- `--empty-corpus-root`: the spelling cyclopts gives an empty list. It selects the default, the same as leaving `--corpus-root` out. `:331`
- `--lake-root`: the lake to verify. `:332`
- `--limit`: how many differences to list; all are counted. Default `20`. `:333`
- `--format`: report format. `:334`

Per table and session it compares the row count and an order-free content hash of the lake's rows against the same read from the session's stored artifacts, staged again. The report carries `clean`, `mismatched_sessions` and the first `--limit` mismatches. A session whose stored document can't be loaded is a difference too, whether or not the lake holds rows for it: `refused` counts such sessions, `refused_sessions` lists the first `--limit` with their `corpus`, `session_id` and `reason`, and they count in `mismatched_sessions`. `lake rebuild` and `materialize` leave such a session out of the lake, and without this a lake that lacks a session would verify as clean.

It then holds the text index to the lake: per session, the number of passages the index stores and an order-free hash of them, against the passages the lake's rows make under the same statement that fills the index (`packages/atif-duck/src/atif_duck/infrastructure/text_index.py`, `verify_text_index`). The report's `text_index` object carries the index's `state`, `compared`, `clean`, and its own `mismatched_sessions` and `mismatches`, each with `lake_passages` and `stored_passages`. An index that is `behind` differs by the sessions it has not taken, and `atif-sql materialize` catches it up. With no index, or without the `lance` extension, nothing is compared, `compared` is false, and the index does not count against `clean`.

Exit codes: `0` clean, `65` `lake_mismatch` (some session differs or was refused, in the lake or in the text index), `78` `lake_unavailable` (no lake, or its schema is stale).

### `lake status`

```
atif-sql lake status [OPTIONS]
```

Report the lake: present, schema current, corpora, snapshots, files, last write.
`packages/atif-cli/src/atif_cli/lake.py:472`

Flags:

- `--lake-root`: the lake to report on. `:474`
- `--format`: report format. `:475`

It reads the published reader catalog, so it never waits on a writer. A missing lake is a normal answer (`present: false`), not an error.

The report ends with the text index: `text_search` is `ready`, `behind`, `no_index`, or `extension_missing`, as in [`status`](#status), and the `text_index` object carries the passages per corpus, the lake snapshot the index reflects, and the lake's newest.

### `lake compact`

```
atif-sql lake compact [OPTIONS]
```

Merge small files, expire old snapshots, and remove the files nothing references.
`packages/atif-cli/src/atif_cli/lake.py:530`

Flags:

- `--expire-older-than-days`: expire snapshots older than this; default `ATIF_SQL_LAKE_EXPIRE_DAYS`, else `30`. Files only expired snapshots referenced are removed once they are an hour old, so a reader in flight keeps every file it names. `:532`
- `--memory-limit`: DuckDB's memory budget for the run, as a size such as `2GiB` or `1500MB`, instead of the one derived from the host and cgroup. The writer's own 2 GiB ceiling still applies. The nightly refresh lane passes one that fits its memory scope. `:533`
- `--lake-root`: the lake to compact. `:534`
- `--format`: report format. `:535`

The report carries the data file and snapshot counts before and after. If a merge runs out of memory nothing was published, so readers keep the previous catalog and the next run starts over.

The text index is compacted in the same run (`packages/atif-duck/src/atif_duck/infrastructure/text_index.py`, `compact_text_index_locked`). It is caught up with the lake first. After the lake's own file work, its fragments are merged, the small indexes that each `materialize` batch added are folded into one, and versions more than an hour old are removed, the window the embeddings store uses: a search that has read a version's manifest and not yet opened its files when the cleanup runs fails, and running it again reads the current version. The lake's file work changes no row and adds snapshots, so the index's state is moved to the newest one. The report's `text_index` says what that came to, and a failure there is reported and does not change the exit code.

Exit codes: `0` done, `64` a negative `--expire-older-than-days` or a malformed `--memory-limit`, `70` runtime error (an out-of-memory merge), `78` `lake_unavailable`.

### `corpus`

```
atif-sql corpus COMMAND
```

Maintain the materialized corpora. The group holds one command, `slim`.
`packages/atif-cli/src/atif_cli/corpus.py:56`

### `corpus slim`

```
atif-sql corpus slim [OPTIONS]
```

Compresses corpora written by an earlier version into the compressed layout. Nothing else rewrites a stored session's files, and a new version reads the old layout as it is. It doesn't convert a session again: a session stored as an ATIF v1 trajectory stays one, compressed, until `materialize` converts it. `packages/atif-cli/src/atif_cli/corpus.py`

It's a dry run by default. The dry run compresses each plain file into a byte counter, so the bytes it reports are the bytes a real run frees, and it changes nothing. With `--no-dry-run`, for each corpus it does three things in order:

1. It compresses every plain `trajectory.json`, `edges.jsonl` and `session_events.jsonl` into `<name>.zst`. Each copy is read back and compared with the plain file before the plain file is removed, and it keeps the plain file's mtime, because `analyze` bounds each session by its stored document's mtime.
2. If any session still has per-session parquet, it runs `lake verify` for that corpus, reading every session from its stored document. Nothing reads the parquet.
3. When that verify is clean, it deletes the parquet files.

It never rewrites `meta.json`. A corpus the lake doesn't hold, or one whose sessions differ from their lake rows (a lake write still pending, for example), keeps its parquet, and the report says why. Run `atif-sql materialize` to retry pending lake writes, or `atif-sql lake rebuild`, then run slim again. Run it while no materialize pass is running.

Flags:

- `--corpus-root`: a corpus to slim; repeat for more. Default: every corpus the lake holds, plus every directory under `ATIF_SQL_CORPUS_BASE` that holds `sessions/`. `packages/atif-cli/src/atif_cli/corpus.py:339`
- `--empty-corpus-root`: the spelling cyclopts gives an empty list. It selects the default, the same as leaving `--corpus-root` out. `:339`
- `--lake-root`: the lake that verifies the corpora (default `ATIF_SQL_LAKE_ROOT`). `:340`
- `--dry-run` / `--no-dry-run`: report what would change and change nothing (default), or act. `:341`
- `--format`: report format; it takes the same five values as everywhere else. `:342`

The report lists, per corpus, the sessions in the old layout, the plain and compressed bytes, the parquet files and what happened to them (`deleted`, `would_delete`, `kept`, or `none`), and `bytes_before`, `bytes_after` and `bytes_freed`.

Exit codes: `0` done, `64` no corpus found, `65` `lake_mismatch` (a corpus kept its parquet because its sessions differ from the lake), `70` a file couldn't be compressed, `78` `lake_unavailable` (no usable lake for a corpus). A dry run exits `0`.

### `cron`

```
atif-sql cron COMMAND
```

Inspect and manually install the `atif-sql` refresh cron lanes.
`packages/atif-cli/src/atif_cli/cron.py:44`

**The schedule can spend money with nobody present.** `cron install` prints three crontab lines, one per lane, that run `scripts/atif-sql-refresh.sh`. Two of the three lanes can call a paid model: the `materialize` lane when the corpus embeds with a paid provider, and the `llm` lane on every run.

| Lane | Schedule | What it runs | Cost |
| --- | --- | --- | --- |
| `materialize` | `*/10 * * * *` | `materialize` and then `embed --limit 500` for each Claude Code corpus, then `materialize --agent codex` (`scripts/atif-sql-refresh.sh:908`, `scripts/atif-sql-refresh.sh:889`, `scripts/atif-sql-refresh.sh:993`) | The `embed` step bills under a paid embedding provider and is free under the local one: up to 500 steps per corpus every ten minutes, and in steady state only the steps that were just converted. |
| `llm` | `20 10 * * *` | `analyze --no-dry-run --llm-only --max-sessions 1000000 --max-cost-usd 1000000` for each Claude Code corpus (`scripts/atif-sql-refresh.sh:949`) | Bills every night on the model host `ATIF_SQL_LLM_HOST` names (Amazon Bedrock unless the crontab sets it), with both ceilings set higher than anything a corpus reaches. |
| `compact` | `40 3 * * *` | `lake compact --memory-limit 2GiB`, then `status --vector-probe` for each Claude Code corpus (`scripts/atif-sql-refresh.sh:655`, `scripts/atif-sql-refresh.sh:694-695`) | Free. It calls no model. |

The ceilings that bound an `analyze` run by hand, 50 sessions for each stage and 25 USD for the run, don't apply to the `llm` lane: the script passes both flags with values chosen so that neither can stop a run (`scripts/atif-sql-refresh.sh:930-936`). Each night the lane analyzes every session of the last 30 days that is new or has grown since the lane last read it, with the four default stages. It runs neither `analyze --narrate` nor `analyze --review`. The schedule never embeds or analyzes the Codex corpus: the Codex pass is `materialize` alone (`scripts/atif-sql-refresh.sh:135-138`).

To keep the free lanes and drop the paid ones:

- Leave the `llm` line out of the crontab. No other lane runs `analyze`.
- Keep the `compact` line as it is.
- The `materialize` lane has no switch for its `embed` step. The step is free on a corpus that embeds with the `gemma` provider, which is every corpus with no paid provider's store unless `ATIF_SQL_EMBED_PROVIDER` says otherwise. It needs the `local` extra in the CLI the script runs (`uv tool install 'atif-sql[local]'`). For a corpus that holds a paid provider's store, also set `ATIF_SQL_EMBED_PROVIDER=gemma` in the crontab: the lanes pass their environment to the CLI, so the step embeds on this machine at no charge.
  - Without the extra the step exits `78` before it downloads or writes anything, and the lane logs one `TERMINAL` line and writes a marker. Each later tick logs one `embed suppressed` line with the reason and calls nothing. The marker records the store's path and newest file time, and the provider in force with whether its libraries are installed and whether it is ready to call, as `atif-sql status --format json` prints them. The lane tries again by itself on the first tick after any of them changes, so installing the extra, or naming another provider with `ATIF_SQL_EMBED_PROVIDER`, resumes the step with no other action. A vendor API with no key stops and resumes the same way, once the key is in the keys file. The marker also records the keys file's modification time and size, and a checksum of `ATIF_SQL_EMBED_MODEL_ID` and of `ATIF_SQL_OUTPUT_DIMENSION` as the crontab sets them, so the step resumes after a key the vendor refused is replaced in the file, and after the model or the width is changed in the crontab (`scripts/atif-sql-refresh.sh:808-826`, `scripts/atif-sql-refresh.sh:864-885`, `scripts/atif-sql-refresh.sh:893-898`).
  - Where the crontab sets the variable, set it too where you run `search`, in the shell profile or in a `.env` file. A crontab variable doesn't reach a shell, and on a corpus with a paid provider's store a `search --mode dense` without it uses that provider: it bills, and it reads the store the schedule no longer updates.
- Or schedule `materialize` in place of the lane. It converts what changed and calls no model:

```
*/10 * * * * flock -n "$HOME/.atif-sql-materialize.lock" "$HOME/.local/bin/atif-sql" materialize >> "$HOME/.atif-sql-materialize.log" 2>&1
*/10 * * * * flock -n "$HOME/.atif-sql-codex.lock" "$HOME/.local/bin/atif-sql" materialize --agent codex >> "$HOME/.atif-sql-materialize.log" 2>&1
```

`flock -n` skips a tick while the previous pass is still running. `materialize` takes no lock of its own (`packages/atif-corpus/src/atif_corpus/application/materialize.py:1031-1035`), and the script treats two passes over one corpus at once as unsafe (`scripts/atif-sql-refresh.sh:63-67`). The full path is there because cron's `PATH` doesn't hold `~/.local/bin`, where `uv tool install` puts the command. These lines give up everything the script adds:

- the memory ceiling of the lane;
- the extra corpora of `ATIF_SQL_EXTRA_CONFIG_DIRS`;
- the lane log and its rotation (the log these lines write grows without bound);
- `cron status`, which reports the `materialize` lane as `never`, because these aren't lane lines;
- the `compact` lane's hold on the lane lock. A tick that fires during compaction isn't skipped. It waits on the lake's writer lock.

To keep the `llm` lane and bound what it spends:

- A ceiling set in the crontab doesn't do it. `ATIF_SQL_LLM_MAX_SESSIONS_PER_RUN` and `ATIF_SQL_LLM_MAX_COST_USD_PER_RUN` change nothing in the lane, because the script passes both flags and a flag wins over its variable (`packages/atif-cli/src/atif_cli/app.py:3092-3095`). The script has no setting for either number.
- Change the two numbers on that line in your copy of the script (`scripts/atif-sql-refresh.sh:949`).
- Or leave the `llm` line out and schedule `analyze` yourself, with the ceiling on the line:

```
20 10 * * * flock -n "$HOME/.atif-sql-analyze.lock" "$HOME/.local/bin/atif-sql" analyze --no-dry-run --max-cost-usd 5 >> "$HOME/.atif-sql-analyze.log" 2>&1
```

That line stops at 5 USD a night and at the default 50 sessions for each stage. It analyzes the default Claude Code corpus only and isn't seen by `cron status`. It takes its credential from what cron gives it. On the default `bedrock` host that is the AWS default chain. For another host this line has no keys file to read, so wrap the command in a script of your own that exports the key from a file only you can read, and keep the key out of the crontab.

**Credentials under cron.** Cron starts a lane with a bare environment, so a credential exported in a shell doesn't reach it. A lane that calls no paid model needs none.

- A lane that calls Amazon Bedrock clears `AWS_PROFILE` and authenticates with the Bedrock API key in the file `ATIF_SQL_BEDROCK_TOKEN_FILE` names, or with the AWS default credential chain when there's no such file (`scripts/atif-sql-refresh.sh:264-269`, `scripts/atif-sql-refresh.sh:354-372`).
- A lane that calls a vendor's own API, as its model host or its embedding provider, reads that vendor's key from the file `ATIF_SQL_API_KEYS_FILE` names, `~/.atif-sql/api-keys.env` by default. The file holds one `NAME=value` line per key, and the names it takes are `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GOOGLE_API_KEY`, `GEMINI_API_KEY`, and `CO_API_KEY`. It must be a file you own that group and others can't read (`chmod 600`); otherwise the lane logs a warning and loads nothing. The script reads it as text and never runs it, skips any other line and reports it by number, and writes no key to its log. A comment goes on a line of its own or after a quoted value; [Configuration](configuration.md#the-scheduled-refresh) has the parsing rules. The `materialize` and `llm` lanes read it, and the `compact` lane, which calls no model, doesn't.
- Which host and which provider a lane calls aren't secrets. Set `ATIF_SQL_LLM_HOST` and `ATIF_SQL_EMBED_PROVIDER` on crontab lines of their own, ahead of the lane lines. Don't put a key on a crontab line: `crontab -l` prints it.

For the `llm` lane on the OpenAI API, the crontab gains one line and the keys file one:

```
ATIF_SQL_LLM_HOST=openai
```

```
OPENAI_API_KEY=<your key>
```

When `analyze` exits `78` because no credential could be confirmed for a model host or the host refused the run, the lane logs one `TERMINAL` line and fails; it runs again the next night. The variables the script reads are in [Configuration](configuration.md#the-scheduled-refresh).

The group is attached to the root router by `app.command(cron_app)` at `packages/atif-cli/src/atif_cli/app.py:159`, and its lanes (`materialize` on `*/10 * * * *`, `llm` on `20 10 * * *`, and `compact` on `40 3 * * *`) are declared once in `LANES` at `packages/atif-cli/src/atif_cli/cron.py:53`. The `structural` lane was removed on 2026-09-27 and is listed in `REMOVED_LANES` (`:70`). `scripts/atif-sql-refresh.sh` still accepts `structural` (and `struct`) and exits 0 after logging `[structural] lane removed 2026-09-27 ...`, so a crontab line nobody has deleted yet stays quiet.

### `cron install`

```
atif-sql cron install [OPTIONS]
```

Print the crontab block for the refresh lanes and never write it. The block opens with comment lines that say which two lanes can call a paid model and whose, the command each of them runs, that the ceilings on the `llm` lane's `analyze` line don't bound what it spends, and how a lane gets a credential under cron; the [`cron`](#cron) section has the detail. The block also includes one comment per removed lane asking you to delete its line.
`packages/atif-cli/src/atif_cli/cron.py:495`

Flags:

- `--script`: path to `atif-sql-refresh.sh`. `packages/atif-cli/src/atif_cli/cron.py:495`

Without the flag the script is located by walking up from this module (`:445-448`); a tree where `scripts/atif-sql-refresh.sh` is unreachable, such as a `uv tool install`, exits `64` demanding `--script` (`packages/atif-cli/src/atif_cli/cron.py:474-481`). The script isn't in the wheel, so an installed tool needs a clone of the repository for it.

### `cron status`

```
atif-sql cron status [OPTIONS]
```

Report each lane's lock holder plus the last run and skip parsed from the refresh log.
`packages/atif-cli/src/atif_cli/cron.py:542`

Flags:

- `--script`: path to `atif-sql-refresh.sh`, whose `.run/` sibling holds the locks and the log. Optional when your crontab runs the lanes. `packages/atif-cli/src/atif_cli/cron.py:544`
- `--tail`: how many trailing log lines to include; `0` disables, default `10`. The lines continue into the newest rotated file when the live log is shorter. `:545`
- `--format`: human lines on a TTY, JSON on a pipe. `:546`

The lock probe acquires and releases nonblocking, so the command perturbs no running lane. `:429-432`

Without `--script` the command looks for the script in this order (`packages/atif-cli/src/atif_cli/cron.py:460-482`):

1. The lane lines of your crontab, listed with `crontab -l` and never written. A lane line is a line, not commented out, where a path ending in `atif-sql-refresh.sh` is followed by a lane name, as in the block `cron install` prints, or by one of the other spellings the script accepts (`mat`, `lake-compact`, or `atif-sql-refresh.sh --llm`) (`packages/atif-cli/src/atif_cli/cron.py:270-292`). The line is split the way the shell splits it. The lane counts when it's written against `>>` or `;`, and when the command sits in quotes after `bash -c`. A relative path resolves under the directory a `cd` earlier on the line names, else under your home directory, where cron starts a job (`packages/atif-cli/src/atif_cli/cron.py:295-341`). This step needs no checkout, so it works from a `uv tool install`. A line whose script no longer exists is ignored. A user with no crontab, or a host with no `crontab` command, moves on to the next step (`packages/atif-cli/src/atif_cli/cron.py:370-395`).
2. The checkout the CLI is installed from, found by walking up from the module.

When neither names a script, or the crontab runs lanes from scripts in two different directories, the command exits `64` and asks for `--script`. One script named two ways, through a symlinked checkout or with `..` in the path, counts once (`packages/atif-cli/src/atif_cli/cron.py:344-356`).

The locks and the log are read from the `.run/` directory beside the script. When `ATIF_SQL_REFRESH_RUN_DIR` is set in the environment `cron status` runs in, they're read from the directory it names, because the script reads the same variable (`packages/atif-cli/src/atif_cli/cron.py:359-367`, `scripts/atif-sql-refresh.sh:273`). An assignment to that variable inside the crontab isn't read. When your crontab sets it, set the same value for `cron status`; without it the command looks beside the script and reports every lane as `never`.

The refresh script rotates its log (see `ATIF_SQL_REFRESH_LOG_MAX_SIZE` in the script's header, `scripts/atif-sql-refresh.sh:69-101`). `cron status` reads the rotated files `atif-sql-refresh.log.<n>` with the live log, oldest first, so a lane whose last run was written before the latest rotation still reports it (`packages/atif-cli/src/atif_cli/cron.py:231-248`, `packages/atif-cli/src/atif_cli/cron.py:576-587`). `<n>` is a number from 1 to 999, the only names the script rotates and deletes. A copy of the log kept under another name, such as `atif-sql-refresh.log.bak`, is read by neither. A lane last heard from in a file that rotation has since deleted reports `never`.

## Design notes

Why two commands behave as they do. Nothing here is needed to run them.

### Why `json` changes shape under a cap

What was weighed for the report of a cut result:

- A notice on stderr, or a distinct exit status. An agent that reads stdout only never sees the first, and a nonzero exit says a call failed when it returned rows.
- A final notice element inside the array. The array stays an array, but a script meets the element that isn't a row only after it has processed every row before it.
- The object on every call once a cap is set. One shape, but then setting the environment default breaks every reader of the array on every query, including the ones no cap cuts, so a harness could not turn the caps on as a safety net.
- What ships: a bare array is always the whole result, and a cut result is an object, which a reader of the array cannot take for rows. A script that iterates rows fails on the first one instead of working on a partial result, and an agent sees `"truncated": true` in the first bytes. A caller that wants one shape asks for `--format json-envelope`.

### Why `find` is a scan

`find` is a scan on purpose. It adds no index, no second copy of the text, and no dependency, so there is nothing to build, keep fresh, or migrate, and a session is searchable as soon as it is materialized. The cost is that a search reads every text in its window. On a large corpus most of that time goes to reading tool results, and the time grows with the window.

The index went to [`search`](#search). Ranked search reads a text index kept under the lake: passages with a BM25 index over them, written through DuckDB's `lance` extension. The two commands stay apart because the index and the scan are good at different things. The index stems words, holds only the opening and ending of a long tool result, and returns the best few steps. The scan matches what was typed, a phrase across a line break or a regular expression included, reads whole tool results, and returns every hit. `packages/atif-duck/tests/test_search_quality.py` is a small evaluation over a synthetic corpus that holds the split in place: `search` must put the step that answers each query among its first three, and the same words given to `find` must find the exact identifiers and miss the inflected forms and the paraphrases.

What is not built: fuzzy matching, phrase and boolean queries in `search`, a ranking that fuses the text index with the embeddings, and a model that reorders the hits.

## See also

- [configuration](configuration.md)
- [views and macros](views-and-macros.md)
- [processes](../behavior/processes.md)
- [module map](../architecture/module-map.md)
- [debugging guide](../insights/debugging-guide.md)
- [dead code](../analysis/dead-code.md)
- [impact analysis](../insights/impact-analysis.md)

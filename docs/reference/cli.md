# atif-sql · CLI

The `atif-sql` command is the supported surface of the project: one console script (`pyproject.toml:71`) and one cyclopts router (`packages/atif-cli/src/atif_cli/app.py:132`) that dispatches the commands on this page. `atif-sql --version` prints the installed release (`:141`), and `atif-sql COMMAND --help` prints a command's own text.

Two tables live on pages of their own: every environment variable and every exit code is in [Configuration](configuration.md), and every view and macro that `query` reads is in [Views and macros](views-and-macros.md).

## Commands by job

| Job | Commands | Cost |
| --- | --- | --- |
| [Set up and keep history](#set-up-and-keep-history) | [`materialize`](#materialize), [`status`](#status), [`convert`](#convert), [`guide`](#guide) | Free. Nothing leaves the machine. |
| [Find and read](#find-and-read) | [`sessions`](#sessions), [`find`](#find), [`search`](#search), [`read`](#read) | Free, except `search`, which pays for one query embedding under the `cohere` provider. |
| [Ask in SQL](#ask-in-sql) | [`schema`](#schema), [`examples`](#examples), [`describe`](#describe), [`query`](#query) | Free. |
| [Paid analysis and embeddings](#paid-analysis-and-embeddings) | [`analyze`](#analyze), [`embed`](#embed) | `analyze --no-dry-run` calls Amazon Bedrock and bills the AWS account, and so does a real `embed` run under the `cohere` provider. A bare `analyze` is a dry run, and `embed` is free under the `gemma` provider, which a corpus with no Cohere store uses unless `ATIF_SQL_EMBED_PROVIDER` says otherwise. |
| [Storage and schedule](#storage-and-schedule) | [`lake rebuild`](#lake-rebuild), [`lake verify`](#lake-verify), [`lake status`](#lake-status), [`lake compact`](#lake-compact), [`corpus slim`](#corpus-slim), [`cron install`](#cron-install), [`cron status`](#cron-status) | Free to run. The schedule that `cron install` prints runs paid commands unattended; read [`cron`](#cron) first. |

## Conventions

These hold across every command.

### Output formats

`--format` takes `auto`, `table`, `json`, `json-envelope`, or `csv` from the `OutputFormat` `StrEnum` at `packages/atif-cli/src/atif_cli/output.py:89`, and `auto` resolves to `table` when stdout is a TTY and `json` otherwise (`packages/atif-cli/src/atif_cli/output.py:115`); `read` prints a transcript, not rows, and takes `auto`, `json`, or `text` (`packages/atif-cli/src/atif_cli/read.py:121`). `json-envelope` wraps a tabular result in one object that leads with what the output caps cut (see [Output caps](#output-caps)); the commands that print a report instead of rows write the same JSON under it as under `json`.

An on/off flag also takes a negative form that cyclopts generates, such as `--no-lake`. This page names that form where it changes what a command does and leaves it out where it restates the default.

### Exit codes

Exit codes come from one table, `EXIT_CODES` at `packages/atif-cli/src/atif_cli/errors.py:30`: `0` success, `2` empty-session / no-embeddings, `64` invalid input, SQL parse error, or an ambiguous session prefix, `65` catalog error / validation error / embedding mismatch / lake mismatch / session or step not found, `70` runtime error / sandbox refusal, `77` root refusal, `78` terminal state / suspicious scan / extension missing / lake unavailable, `127` harbor missing (kept so the table never renumbers; no code path raises it). A number in that table is a wire contract: keys may be added, never renumbered. A usage error cyclopts refuses (an unknown option or command, a missing or uncoercible value) prints cyclopts' error panel and exits `64`, never cyclopts' own `2`. [Configuration](configuration.md#exit-codes) lists each kind with what clears it.

### What stderr carries

stderr carries WARNING level and higher only, so a piped read emits data on stdout and warnings on stderr. A reading command warns when the lake doesn't hold the corpus, and `query` warns when the corpus has no embeddings store, so stderr is quiet only once both exist. `ATIF_SQL_LOG_LEVEL` widens it (`INFO`, `DEBUG`) and is the only way to reach the INFO surface, because the entry point replaces loguru's default handler and with it the `LOGURU_LEVEL` that would have parameterized it (`packages/atif-cli/src/atif_cli/app.py:3428-3435`). The worker processes that `materialize` and the lake commands start install the same handler at the same level, so they add nothing below it (`packages/atif-cli/src/atif_cli/app.py:971-989`, `packages/atif-duck/src/atif_duck/infrastructure/lake.py:551-555`).

### What costs money

Three commands call a model, and each says so in its section. Everything else runs on this machine and sends nothing anywhere.

| What bills | When | What it calls |
| --- | --- | --- |
| [`analyze`](#analyze) | With `--no-dry-run`. A bare `analyze` is a dry run that prints the plan and a cost estimate. | The model family `ATIF_SQL_LLM_FAMILY` names on Amazon Bedrock, GPT-6 by default. The review stage calls `claude-sonnet-5-5` by default. |
| [`embed`](#embed) | A real run under the `cohere` provider, which a corpus uses when it already holds a Cohere store or when `ATIF_SQL_EMBED_PROVIDER=cohere` is set. `--dry-run` and the `gemma` provider are free. | Cohere Embed v4 on Amazon Bedrock, once per batch of 96 steps. |
| [`search`](#search) | Every call under the `cohere` provider. | Cohere Embed v4, for one query embedding. |
| The schedule [`cron install`](#cron-install) prints | Every ten minutes and every night, with nobody present. | `embed` and `analyze --no-dry-run`, with the `analyze` ceilings out of reach. |

Three downloads reach the network without billing anything: DuckDB's `ducklake` extension on the first `lake rebuild`, its `lance` extension (93 MB to download, 317 MB on disk on Linux x86_64) on the first real `embed` run, and the EmbeddingGemma 2 model on the first use of the `gemma` provider (207 MB for its `q4` variant, 1,117 MB for `fp32`).

### Agent and corpus

One corpus holds one agent's sessions. Eight commands take `--agent`, which selects the transcript format and, with it, the default source and corpus roots: `convert`, `materialize`, `status`, `query`, `read`, `find`, `sessions`, and `describe`. The accepted spellings are `claude-code` (the default) and `codex`, and an unknown one exits `64` naming both (`packages/atif-cli/src/atif_cli/app.py:777-780`). `codex` moves the source root to `$CODEX_HOME` (default `~/.codex`) `/sessions` and the corpus root to `~/.atif-sql/corpus/codex` (with the default `CODEX_HOME`; another one gives `sessions-<suffix>`); an explicit flag or `ATIF_SQL_*` env var still wins (`packages/atif-corpus/src/atif_corpus/infrastructure/settings.py`).

`analyze`, `embed`, and `search` take no `--agent`. Each resolves its corpus from the settings with no agent argument (`packages/atif-cli/src/atif_cli/app.py:2338-2344`, `:2600`, `:2864`), so it works on the Claude Code corpus unless the environment or `--corpus-root` says otherwise. To point one at the Codex corpus, set `ATIF_SQL_AGENT=codex` or name the corpus:

```
ATIF_SQL_AGENT=codex atif-sql embed --limit 500
atif-sql search --corpus-root ~/.atif-sql/corpus/codex 'flaky test'
```

The second line names the Codex corpus root that the default `CODEX_HOME` gives; `atif-sql status --agent codex` prints the root in force.

Passing `--agent` to one of the three exits `64`, because cyclopts doesn't know the option. [Configuration](configuration.md#which-corpus-a-command-reads) says how `ATIF_SQL_AGENT`, `ATIF_SQL_CORPUS_ROOT`, and `ATIF_SQL_CORPUS_BASE` differ, and why a pinned `ATIF_SQL_CORPUS_ROOT` breaks a setup with both agents.

### Running as root

Seven commands refuse to run as uid 0 (exit `77`, kind `root_refused`) unless `ATIF_SQL_ALLOW_ROOT=1` is set, which logs a warning: `query`, `search`, and `analyze` call the check themselves, and `read`, `find`, `sessions`, and `describe` reach it through the connection they share (`packages/atif-cli/src/atif_cli/app.py:1823`, `:2149`, `:2331`, `:2828`). The corpus files are written `0444`, and that mode doesn't bind root, so SQL run as root could overwrite them. `convert`, `materialize`, `status`, `embed`, and the `lake`, `corpus`, and `cron` commands don't refuse root.

### Clipped values

A value these commands shorten is clipped by one helper, `clip_cell` at `packages/atif-cli/src/atif_cli/output.py:226`: `query --max-cell-chars`, a `read` text over its share of the budget, and a `describe` sample cell all keep their start and end around `...[N chars clipped]...`. A snippet (`search`, `find`) and a `sessions` line's `first_ask` and `story` are previews of a fixed length, not clipped values.

## Set up and keep history

`materialize` converts the sessions on disk into a corpus and keeps it current, `status` says how fresh the corpus is, `convert` converts one file without a corpus, and `guide` prints the text that tells a coding agent how to use the other commands. All four are free. The first `materialize` needs at least one session whose files have been quiet for five minutes.

### `materialize`

```
atif-sql materialize [OPTIONS]
```

Sync the materialized corpus with the raw transcript corpus in one scan-plan-convert-write pass.
`packages/atif-cli/src/atif_cli/app.py:997`

A transcript whose session id fails the boundary in `packages/atif-corpus/src/atif_corpus/domain/session_id.py` (`^[A-Za-z0-9][A-Za-z0-9._-]*$`, at most 255 characters) is skipped with a logged reason and counted: the report carries `rejected` and `rejected_session_ids` beside `unreadable` and `unreadable_session_ids`, and the table form prints one `REJECTED` line per name on stderr. Nothing from such a session is written, and a corpus directory an older version wrote under that name is kept and never marked.

Nothing is ever deleted. A session whose source transcript vanished keeps its artifacts, and its `meta.json` gets `source_present: false` and `source_removed_at` once; the report's `removed` / `removed_session_ids` are the sessions newly marked this pass and `retained` counts every session kept without a source. Every live conversion also writes a zstd archive of the session's raw source files to `sessions/<id>/source/` (listed in `meta.source_archive`), from the bytes the converter parsed. A session is stale when its sources moved OR when its recorded `converter_schema` (the converter's `CONVERTER_SCHEMA_VERSION`) differs from the running one, and `meta.converter_version` records the `atif-sql` release as provenance only; a stale source-removed session with an archive is re-converted from it and counted in `from_archive` / `from_archive_session_ids`. A transcript with nothing to convert is counted in `empty` / `empty_session_ids`, recorded in `empty_sessions.json`, and not retried until it's written to or the converter schema changes, so `failed` only counts real failures. See `docs/CONTRACT.md`.

The convert-write stage runs across a process pool by default. Each worker builds its own converter once and writes through the same per-session staging directory and atomic swap the single-process path uses, so the artifacts are byte-identical either way and a crash still costs at most the session in flight. `--workers 1` is the single-process reference path. The report's `convert_seconds` is the per-session sum, so with several workers it can exceed `total_seconds`, which stays the wall clock; `workers` in the report is the pool size the pass actually used, which is never more than the number of sessions planned (`packages/atif-corpus/src/atif_corpus/application/materialize.py:245-248`).

Under `--agent codex` each rollout is one session. A Codex sub-agent's rollout is a session of its own, and the `subagents` view lists it under the session that spawned it (`packages/atif-duck/src/atif_duck/domain/catalog.py:650`).

Flags:

- `--agent`: `claude-code` (default) or `codex`; picks the discovery layout and the default roots. `packages/atif-cli/src/atif_cli/app.py:999`
- `--force` / `--no-force`: re-materialize every quiescent session regardless of the watermark; default `False`. `:1000`
- `--quiesce-seconds`: source-silence threshold; defaults from settings (contract: 300). `:1001`
- `--source-root`: override the raw transcript root, otherwise `ATIF_SQL_SOURCE_ROOT` or `<CLAUDE_CONFIG_DIR>/projects` (`<CODEX_HOME>/sessions` under `--agent codex`). `:1002`
- `--corpus-root`: override the materialized corpus root, otherwise env or `~/.atif-sql/corpus/<slug>`. `:1003`
- `--sessions`: comma-separated session-id filter; only these sessions are planned this pass. `:1004`
- `--workers`: processes for the convert-write stage; default `ATIF_SQL_MATERIALIZE_WORKERS`, else `min(8, cpu_count)`. `1` is the single-process path. `:1005`
- `--lake` / `--no-lake`: after the sessions are swapped into place, replace their rows in the lake at `ATIF_SQL_LAKE_ROOT` (default), or skip the lake. It does nothing until `atif-sql lake rebuild` has created the lake, and a failed lake write leaves the sessions in `sink_pending.json` for the next pass to retry. `packages/atif-cli/src/atif_cli/app.py:1006`
- `--format`: report format. `:1007`

Each session is written as `trajectory.json.zst`, `edges.jsonl.zst` and `session_events.jsonl.zst` (zstd; decompressed, each is the plain file an earlier version wrote), a plain `loss_report.json` and `meta.json`, and the raw source archive. No per-session parquet is written, so the report's `artifact_seconds` is `0.0`. A corpus written by an earlier version keeps its plain files and parquet until [`atif-sql corpus slim`](#corpus-slim) converts it.

Exit codes: `0` success, `64` `--workers` below `1` (`packages/atif-cli/src/atif_cli/app.py:1098-1108`); `78` the corpus at this root holds the other agent's sessions, refused with nothing touched; `78` suspicious scan: the source scan found zero sessions while the corpus holds materialized ones, so the pass refused to mark them source-removed and touched nothing. Check `--source-root`; a retry over the same root cannot succeed. `:1151-1179`

### `status`

```
atif-sql status [OPTIONS]
```

Report corpus freshness: watermark age, counts, bytes, staleness.
`packages/atif-cli/src/atif_cli/app.py:1449`

It replays the planning a default `materialize` would do, so `staleness.stale` includes sessions a converter change made stale (`staleness.generation_stale` counts those alone) and `staleness.from_archive` counts source-removed sessions the next pass would re-convert from their archive. `retained_sessions` counts sessions kept without a source and `empty_sessions` the transcripts recorded as empty. `converter_schema` is the converter version a current session must carry, and `columnar_schema` is the version a session's per-session parquet must carry for `query` to read it on the columnar path.

Flags:

- `--agent`: `claude-code` (default) or `codex`; the scan and the reported `agent` field follow it. `:1451`
- `--source-root`: override the raw transcript root. `:1452`
- `--corpus-root`: override the materialized corpus root. `:1453`
- `--quiesce-seconds`: source-silence threshold used to replay `materialize`'s planning decision. `:1454`
- `--vector-probe`: print one timed scan of the embeddings store instead of the report (see below). `:1455`
- `--format`: report format. `:1456`

Both roots resolve through `_corpus_settings` (`:708`), so a `--source-root` given without `--corpus-root` re-derives the corpus root from the overridden source's slug unless `ATIF_SQL_CORPUS_ROOT` is set (`:738`).

The report also says how the corpus is stored and how `query` reads it without the lake. `layout` counts the complete sessions still in the old layout (plain JSON files or per-session parquet) and their bytes; the table form prints one line, and `atif-sql corpus slim` converts them. `query path` is `columnar` when every complete session still carries current parquet, `json` when none does (a corpus that materialize wrote or `corpus slim` converted), `mixed` in between, and `empty` when there's no complete session. `status` applies the same per-session predicate the registry does (`meta.columnar_schema` current and all five files present and longer than a parquet header). `packages/atif-cli/src/atif_cli/app.py:1586-1587`

Its last two lines say whether the faster paths are usable (`packages/atif-cli/src/atif_cli/app.py:1616-1617`). `vector search` is `ready` (a store exists and DuckDB's `lance` extension is installed), `no_store` (nothing is embedded yet), or `extension_missing` (a store exists and the extension isn't installed, which is why `search` exits `78`; run `atif-sql embed --install-extension`) (`packages/atif-cli/src/atif_cli/app.py:1306-1350`). `lake` is `ready` with the corpus's session count and the time of the last write, `absent`, `stale`, `extension_missing`, or `corpus_missing` when the lake exists and doesn't hold this corpus yet (`packages/atif-cli/src/atif_cli/app.py:1353-1390`). In JSON the same facts are the `vector_search` field and the `lake` object.

`--vector-probe` prints a timing instead of the report: the exact top-10 cosine scan `search` runs, over this corpus's embeddings store, minus `search`'s join back to `steps` (`packages/atif-cli/src/atif_cli/vector_probe.py:47`). The query vector is the stored embedding of the smallest uuid, so the probe calls no embedding model and reaches no network, and a store gives the same statement every night. Only the scan is timed; attaching the store, counting its rows and reading the probe vector happen first (`packages/atif-cli/src/atif_cli/vector_probe.py:129-131`). The probe vector comes from one statement, `ORDER BY uuid LIMIT 1`, so a row deleted between picking the uuid and reading its vector can't leave the probe with nothing to read. That statement reads every stored vector too, so the timed scan always runs on a warm page cache and one night compares with the next (`packages/atif-cli/src/atif_cli/vector_probe.py:122-124`). It runs on the store's own bounded connection (1 GiB of DuckDB memory, 2 threads, a private spill directory), and it never downloads the lance extension (`packages/atif-cli/src/atif_cli/vector_probe.py:111`). On a store whose fragments haven't been compacted, 2 threads make the scan slower than the one `search` runs on its unbounded connection. It reads every stored vector, so it costs about what a `search` costs, and a plain `status` never runs it (`packages/atif-cli/src/atif_cli/app.py:1536`). The output is `{corpus, store, vector_rows, scan_s}`, with `corpus` the corpus root's directory name and `scan_s` in seconds to the millisecond. The nightly compact lane logs it per corpus as the tripwire for moving `search` onto a vector index (`scripts/atif-sql-refresh.sh:171-192`).

Exit codes with `--vector-probe`: `0` done, `2` `no_embeddings` (no store, or a store with no rows; the probe checks for the directory before connecting, because opening a store creates it, `packages/atif-cli/src/atif_cli/vector_probe.py:108`), `78` `extension_missing`, or `terminal_state` when the store holds a Lance dataset the extension can't open (`packages/atif-cli/src/atif_cli/app.py:1413-1418`), and a DuckDB error exits the way `query`'s do (`packages/atif-cli/src/atif_cli/app.py:1392`).

### `convert`

```
atif-sql convert [OPTIONS] SESSION-JSONL
```

Convert one Claude Code session JSONL or one Codex CLI rollout JSONL to ATIF plus a loss report and edges.
`packages/atif-cli/src/atif_cli/app.py:792`

Flags:

- `SESSION-JSONL` / `--session-jsonl`: required path to the transcript, `~/.claude/projects/<proj>/<session>.jsonl`, or `~/.codex/sessions/<YYYY>/<MM>/<DD>/rollout-<ts>-<uuid>.jsonl` under `--agent codex` (also that name with `.zst` appended, a rollout Codex stored zstd-compressed). `:793`
- `--agent`: `claude-code` or `codex`; picks the converter and the fidelity policy. Defaults from `ATIF_SQL_AGENT`, then to `claude-code`. `:795`
- `--include-subagents` / `--no-subagents`: stage `<session>/subagents/**.jsonl` side-files alongside the main chain; default `True`, with the negative form named explicitly. A Codex rollout has no side-files, so under `--agent codex` the flag is accepted and ignored. `:796`
- `--trajectory-out`: write the trajectory JSON here and `edges.jsonl` beside it, instead of stdout. `:797`

Without `--trajectory-out`, stdout carries two JSON documents one after the other: the trajectory, then an object holding `loss_report` and `validation_errors`. A JSON parser that expects one document fails on the stream, so pass `--trajectory-out` when a program reads the result. With the flag, stdout carries a `trajectory:` line, an `edges:` line, and then that same object (`packages/atif-cli/src/atif_cli/app.py:864-882`).

Exit codes: `0` success, `2` empty session, `64` invalid input, `65` validation, `70` conversion. `:808-816`

### `guide`

```
atif-sql guide
```

Print the guide that tells a coding agent how to answer from past sessions.
`packages/atif-cli/src/atif_cli/guide.py:65`

The guide is a Markdown section of about 30 lines: the commands an agent runs to list, find, read, and query past sessions, and the rules for answering from them. A coding agent reads an instructions file at the start of a session, so append the guide to that file once. Run the line in a project directory to cover that project, or append to the user-level file (`~/.claude/CLAUDE.md` for Claude Code, `~/.codex/AGENTS.md` for Codex) to cover every project:

```
atif-sql guide >> CLAUDE.md    # Claude Code
atif-sql guide >> AGENTS.md    # Codex
```

The command takes no flags, and it prints the same Markdown on a terminal and on a pipe. The output opens with a blank line, so the guide's heading starts on a line of its own in a file that doesn't end with one (`:93`). It reads no session, opens no corpus, reads no setting, and calls no model. A second run appends a second copy. It prints the guide of the installed release, so after an upgrade delete the section it added from the file and append the guide again.

The text is a constant, `GUIDE` at `packages/atif-cli/src/atif_cli/guide.py:28`, and it is the fenced block under "Use it with your agent" in the repository's README, word for word: `packages/atif-cli/tests/test_guide_cli.py` fails when the two differ, and when the guide names a command the app doesn't register.

Exit codes: `0` success.

## Find and read

Four commands find and read what happened in past sessions: [`sessions`](#sessions), [`find`](#find), [`search`](#search), and [`read`](#read). `sessions`, `find`, and `read` are free and need only a materialized corpus. `search` needs the store `embed` writes and pays for one query embedding under the `cohere` provider. All four read the lake when it holds the corpus, which is what makes them fast on a large corpus. They share three conventions, each implemented once.

- Scope flags. `--since`, `--until`, and `--kind` take the same values in `sessions`, `find`, and `search`. A time is a span back from now (`90m`, `12h`, `30d`, `2w`), an ISO 8601 date or timestamp (UTC unless it carries an offset; a bare date is its midnight), or `all` for no bound (`packages/atif-cli/src/atif_cli/scope.py:58`). A value that reads but names an instant outside the years 1 to 9999 (a span longer than the calendar) exits `64` like one that doesn't read. `--since` is inclusive and `--until` exclusive, so one day is `--since 2026-08-20 --until 2026-08-21`, and an `--until` at or before `--since` exits `64`. A kind is one of `interactive`, `one_shot_job`, and `turn_audit` (the values of `session_outcomes.kind`), several separated by commas, or `all` (`:127`). With no `--kind`, `find` and `sessions` leave out the automated audits, `AUDIT_KINDS` at `packages/atif-duck/src/atif_duck/domain/authorship.py:75` (`find --session` names its session, so it searches that one whatever its kind), and `search` ranks every kind, because its filter classifies every session before the top-k and each hit already carries its `kind`.
- Step references. Every `sessions` line and every `find` or `search` hit carries `ref`, written by one function (`packages/atif-cli/src/atif_cli/read.py:144`), and `read` takes it in place of a session id. The [`read`](#read) section defines the format.
- Session ids. `read` and `find --session` take a full id or a prefix of one that no other session in the corpus shares, resolved by one function (`packages/atif-cli/src/atif_cli/read.py:650`). A prefix that starts several ids exits `64` with kind `ambiguous_session`, and one that starts none exits `65` with kind `session_not_found`.

The windows differ, and the difference decides what a bare call returns. `sessions` has no default `--since`, so it pages back from the newest session through all time. `find` defaults to the last 30 days. `search` ranks every embedded step unless a scope flag narrows it.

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
- `first_ask` is the first main-chain step a human wrote (`human_turns`), with runs of whitespace collapsed to one space and cut to 160 characters; a cut ask ends on an ellipsis (`packages/atif-duck/src/atif_duck/infrastructure/authorship.py:49`). A session no person typed in, such as a turn audit, has none.
- `story` is the first sentence of the session's `session_stories` row, at most 240 characters, and null for a session `analyze --narrate` hasn't narrated (`packages/atif-cli/src/atif_cli/sessions.py:140`).
- `ref` names the whole session as a step range, `atif://<corpus>/<session>#1-<step_count>`, which [`atif-sql read`](#read) opens. Step ids count from 1 with no gaps.

The command runs two statements. The first selects one page of session ids from `sessions`, filtered and ordered, with one row more than the page so it knows whether another page exists. The second calls the `session_briefs` macro on exactly those ids and joins `session_stories` when that view is bound, so the step text it reads is the page's and no other session's (`:184`). Two things read more than the page. A kind filter, and the default rule is one: the kind comes from classifying a session's user steps, so the filter classifies every session before the page can be cut, and on a large corpus that takes seconds. `--kind all` skips that. And the story column, on a corpus `analyze --narrate` has run on: `session_stories` resolves each story's first and last step through one pass over the `session_id` and `source_uuids` columns of `steps`, whichever of its columns a query selects, so every listing of a narrated corpus adds that pass. It reads no message text; through a lake it is a scan of two columns, and with `--no-lake` it parses every session's files.

Paging is by position, not by offset. The cursor encodes the sort key of the last line shown (start time, then session id, then corpus), so a session materialized between two calls can't shift a page (`:65`). A session with no step timestamp sorts after every dated one.

`session_briefs(sids)` is in the catalog, so `query` can call it with a list of ids from anywhere: `SELECT * FROM session_briefs(['<session id>'])` (`packages/atif-duck/src/atif_duck/infrastructure/authorship.py:187`).

Exit codes: `0` success, an empty page included; `64` a malformed `--since`, `--until`, `--kind`, `--limit`, or `--cursor`, or an `--until` that isn't after `--since`, refused before the corpus is opened, or `--all-corpora` together with `--no-lake`; `70` a DuckDB runtime error; `77` `root_refused`; `78` `--all-corpora` without a usable lake.

### `find`

```
atif-sql find [OPTIONS] TERMS
```

Find steps by the words in them: keyword search over step messages, tool call arguments, and tool result content.
`packages/atif-cli/src/atif_cli/find.py:353`

`search` ranks steps by meaning and reads step messages only. `find` looks for the words themselves and also reads the two places a command, a path, or an error message usually sits: what the agent ran and what came back. It makes no model call, needs no embeddings, and writes nothing. It is a scan, so its time grows with the window: `--in message,arguments` is the quicker search when the words were said or run and not printed ([why it is a scan](#why-find-is-a-scan)).

Flags:

- `TERMS`: required positional-only string. Whitespace separates terms and double quotes make a phrase (`\"` is a literal quote). Matching ignores case, and whitespace inside a phrase matches any whitespace, so a phrase is found across a line break. A hit holds every term. `:354`, parsed at `:120`
- `--any`: a hit holds at least one term. `:357`
- `--regex`: read `TERMS` whole as one regular expression (RE2 syntax, case-insensitive). One that doesn't compile, or that matches the empty string, exits `64`. `:358`, checked at `:227`
- `-k` / `--k`: the most hits to return; default `20`, capped at `100`. `:359`, `:37-38`
- `--since`: only steps at or after an instant: a span back from now (`90m`, `12h`, `30d`, `2w`), an ISO 8601 date or date and time (UTC unless it carries an offset), or `all`. Default `30d`, or the whole session when `--session` is given. `:360`. The forms are the ones every scope flag takes (see [Find and read](#find-and-read)).
- `--until`: only steps before an instant, in the same forms. The bound itself is excluded, so `--until 2026-12-01` covers through November 30. `:361`
- `--session` / `--session-id`: only this session: its id, or a prefix of it that no other session shares, as for `read`. `:362`
- `--source`: `user` or `agent`, whose step it is. Tool calls and results belong to agent steps, so `user` searches messages only, and `user` with an `--in` that names no `message` exits `64`, because that search can't match anything. `:363`
- `--in`: comma-separated surfaces from `message`, `arguments`, `results`; default all three. `:364`
- `--kind`: comma-separated session kinds from `interactive`, `one_shot_job`, `turn_audit`, or `all`. Default: every kind except `turn_audit`, or every kind when `--session` is given. `:365`
- `--agent`, `--corpus-root`, `--all-corpora`, `--lake` / `--no-lake`: which corpus is read and from where, as for `query`. `--all-corpora` adds each hit's `corpus`. `:366-369`
- `--format`: two lines a hit on a TTY, one JSON object on a pipe, the hit rows for `csv`. Each says what the search left out; see below. `:370`

The default kind rule leaves out hits from `turn_audit` sessions. A `turn_audit` session is an automated review of another session's turn: `session_outcomes` gives that kind to a session whose first main-chain user step is a review prompt (`packages/atif-duck/src/atif_duck/infrastructure/authorship.py:102`). The prompt quotes the turn under review, so text that occurs once in real work comes back again for every audit of it. `--kind all` lifts the rule and `--kind turn_audit` searches the audits alone. `--session` lifts it too: a session named by id is searched whatever its kind, so a reference from `search` or from `sessions --kind turn_audit` can be followed without `--kind`. A session with no main-chain step has no kind and is kept. The kinds the rule leaves out are `AUDIT_KINDS` (`packages/atif-duck/src/atif_duck/domain/authorship.py:75`), and `sessions` leaves out the same ones.

Each hit carries `session_id`, `step_id`, `ts` (UTC), `source`, `matched_in` (`message`, `arguments`, or `results`), `tool_name` (for an `arguments` hit), `terms_matched`, `kind`, `snippet`, and `ref` (`packages/atif-cli/src/atif_cli/find.py:48-58`). The snippet shows the first match between `>>>` and `<<<` with about 90 characters on each side, line breaks collapsed to spaces, and `...` where text was cut. `ref` is the step reference `atif://<corpus>/<session>#<step>-<step>`, which [`atif-sql read`](#read) opens (`packages/atif-cli/src/atif_cli/read.py:144`), and `ts` is written as `read` and `search` write it. Hits are ranked by how many distinct terms they hold, then newest first (`packages/atif-cli/src/atif_cli/find.py:66`); there is no relevance model behind the order. Hits that tie on both come in `session_id`, `step_id`, `matched_in`, `tool_name`, and `snippet` order, then by `corpus` under `--all-corpora` (`:86`), so the same search over the same data lists them the same way every time. The JSON object holds `query` (the search as it ran), `ranking`, `more` (`true` when the cap cut hits off), and `hits`. In `query`, `kinds` is the list `--kind` named, `"all"` when every kind was searched, or null when the default rule left out the kinds listed under `excluded_kinds`.

Every format says on stdout what the search left out. On a TTY the last line counts the hits, says when more matched than `-k` returned, and names the session kinds the default rule left out, for example `(0 hits; turn_audit sessions left out: --kind all searches them too)`. CSV ends with the record `# truncated: more_hits=true k=<k>` when the cap cut hits off, the way `query --format csv` reports a cut, and the same note goes to stderr.

The search itself is the `find_text` table macro, so `atif-sql query` can run it too and `atif-sql examples` lists a tested call (`packages/atif-duck/src/atif_duck/infrastructure/find_text.py:134`). Every term becomes a regular expression (a plain term is escaped first), and each text is tested first against one pattern, compiled once for the whole search, before anything else is computed for it. A tool call's arguments are searched as their top-level values and a tool result as its text, so a quote or a line break inside either matches as written and a JSON key never matches. The command binds every term and bound as a parameter (`packages/atif-cli/src/atif_cli/find.py:246`). The macro's last three arguments are the window and the session; pass the scope there when calling it from `query`, because a `WHERE` on its result is applied after the scan.

Exit codes: `0` success, including no hits, `64` a flag value `find` can't use (no terms, an unknown `--in`, `--kind`, or `--source` value, `--source user` with an `--in` that has no `message`, a `--since` or `--until` it can't read, a regular expression that doesn't compile or matches the empty string, `--all-corpora` with `--no-lake`) or `ambiguous_session` (the `--session` prefix starts more than one id), `65` `session_not_found` (no session id starts with `--session`), `70` runtime, `77` `root_refused`, `78` `lake_unavailable` (`--all-corpora` without a usable lake). `:425-438`

### `search`

```
atif-sql search [OPTIONS] QUERY_TEXT
```

Semantic top-k nearest-neighbor search over step embeddings.
`packages/atif-cli/src/atif_cli/app.py:2716`

It reads the store [`embed`](#embed) writes, so nothing is found until steps are embedded (exit `2`). Under the `cohere` provider each call sends the query text to Amazon Bedrock and pays for one embedding; under `gemma` the query is embedded on this machine. It takes no `--agent`: set `ATIF_SQL_AGENT=codex` or pass `--corpus-root` to search the Codex corpus (see [Agent and corpus](#agent-and-corpus)).

Flags:

- `QUERY_TEXT`: required positional-only text, embedded by the provider `ATIF_SQL_EMBED_PROVIDER` selects: Cohere Embed v4 in `search_query` mode, or EmbeddingGemma 2 on this machine under its `SearchQuery` prompt. The search reads that provider's store. `:2717`
- `-k` / `--k`: top-k; default `10`. Apart from the `-h` help flag cyclopts adds, it's the CLI's only short flag, and `find` takes it too. `:2720`
- `--session-id`: confine the kNN to one session. `:2721`
- `--since` / `--until`: keep steps at or after `--since` and before `--until`, in the forms every scope flag takes (see [Find and read](#find-and-read)): a span back from now, an ISO date or timestamp, or `all`. `:2722`
- `--kind`: keep sessions of these kinds: `interactive`, `one_shot_job`, `turn_audit`, several separated by commas, or `all`. The default is every kind. A kind filter works out every session's kind before it ranks, which is a pass over `steps` (`:3007`); `--kind interactive,one_shot_job` leaves the automated audits out, as `find` and `sessions` do unasked. `:2724`
- `--corpus-root`: override the materialized corpus root. `:2725`
- `--all-corpora`: search every corpus's embedding store and add a `corpus` column; exits `78` without a usable lake and `64` together with `--no-lake`. `:2726`
- `--lake` / `--no-lake`: read the lake when it holds the corpus (default), or read the per-session files. `:2727`
- `--format`: output format. `:2728`

Output columns are `uuid`, `session_id`, `snippet`, and `sim` (`:2989-2992`), `corpus` under `--all-corpora`, then `step_id`, `ts`, and `source` of the step the hit is (`:2993-2995`), `kind`, its session's kind, looked up for the sessions of the hits only (`:3019-3023`), and `ref`, the step reference [`atif-sql read`](#read) opens. `ts` is written as `read` and `find` write it. The snippet is the step's first 200 characters. The three filters narrow the candidates before the top-k, so `k` hits come back when that many match. Hits are ranked by cosine distance ascending so the highest similarity comes first (`:3000`). Hits with the same similarity come in `session_id` order, then `step_id`, then `corpus` under `--all-corpora` (`:3001`), so the same search over the same data returns them in the same order every time.

Exit codes: `0` success, `2` no embeddings yet, `64` `--all-corpora` together with `--no-lake`, or a malformed `--since` or `--until` or an unknown `--kind`, which are checked before the query is embedded (`:2854-2862`), `65` embedding mismatch when the store was written by another provider, `70` runtime, including a failed query embedding, `77` `root_refused`, `78` a store whose lance DuckDB extension isn't installed, `--all-corpora` without a usable lake, the `gemma` provider without the `local` extra, or a store holding a Lance dataset the extension can't open; that message names the store and says how to restore it. `:2776-2791`

### `read`

```
atif-sql read [OPTIONS] SESSION
```

Print the steps of one session in order, word for word: each step's message, its tool calls with their arguments, and its tool results. It calls no model and writes nothing.
`packages/atif-cli/src/atif_cli/read.py:680`

Flags:

- `SESSION`: required positional-only. A session id, a prefix of one that no other session in the corpus shares, or a step reference (below). `:681`
- `--from` / `--to`: an inclusive step range. `--from N` alone reads on from N, and `--to M` alone reads the steps that end at M. `:684-685`
- `--around`: one step with `--context` steps on each side. `:686`
- `--uuid`: the step built from the raw record with this uuid, which is what `search` and the analytics views call `uuid`, with `--context` steps on each side. A step built from several records answers to each of them. `:687`, `:601`
- `--context`: steps on each side of `--around` or `--uuid`; default `5`. `:688`
- `--max-steps`: the most steps one call returns; default `60`. `:689`
- `--max-chars`: the most characters of transcript text one call returns; default `32000`. `:690`
- `--full`: no character budget. The step cap still applies. `:691`
- `--agent`: read that agent's default corpus. `:692`
- `--corpus-root`: override the materialized corpus root. `:693`
- `--lake` / `--no-lake`: read the lake when it holds the corpus (default), or read the per-session files. `:694`
- `--format`: `auto`, `json`, or `text`; `auto` is `text` on a TTY and `json` otherwise. `:695`, `:121`

With no range flag the session is read from its first step. `--from` / `--to`, `--around`, and `--uuid` each pick the steps, so two of them together exit `64`.

A step reference is `atif://<corpus>/<session>#<from>-<to>`: the corpus directory's name (what `sessions.corpus` holds, percent-encoded), the session id, and an inclusive step range. `#<step>` is one step, and a reference with no fragment is the whole session (`:95-98`, `:144`, `:157`). `read` takes one in place of a session id and prints the reference of the window it returned, and `sessions`, `find`, and `search` print one per row, so a note can cite a passage and a later call can reopen it. A reference names its corpus. When that isn't the selected corpus, `read` looks the name up among the corpora the lake holds, and exits `64` when it isn't there or when `--agent` or `--corpus-root` picked a different one (`packages/atif-cli/src/atif_cli/app.py:2069`). A reference with a fragment can't be combined with the range flags.

The rows come from the `transcript(sid, from_step, to_step)` table macro (`packages/atif-duck/src/atif_duck/infrastructure/registry.py:2234`). It filters `steps`, `tool_calls`, and `tool_results` on the session and the step range and then joins them, so `atif-sql query "SELECT * FROM transcript('<session id>', 1, 30)"` returns the same window with no caps. `read` binds the session id and the bounds as parameters (`packages/atif-cli/src/atif_cli/read.py:611`), and DuckDB pushes bound values into the scans like literals. Over the lake a step's tool calls and results come back in source order; the per-session reader yields them in no fixed order.

A window is at most `--max-steps` steps. A range over the cap keeps its first steps, a range given by `--to` alone keeps its last, and an anchor keeps as many steps on each side as fit (`:214`). The character budget counts messages, tool arguments, and tool results. The window's steps share it: a step under its share stays whole, the longer steps split what is left, and no step is cut below 256 characters (`:252`, `:391`). A text over its share keeps its opening and its ending around `...[N chars clipped]...`, the marker `query --max-cell-chars` leaves, because both cuts are made by the one clip helper (see [Clipped values](#clipped-values)). That helper cuts no text below 40 characters, so a step made of many long texts can run a little over its share. The output reports what was left out: `truncated`, each step's `truncated` and full `chars`, `more_before` and `more_after` with `prev_to` and `next_from` (the `--to` and `--from` that continue), and the `policy` in force (`:468`).

`--format json` prints one object: `ref`, `corpus`, `session_id`, `from`, `to`, `session` (`first_step`, `last_step`, `steps`), `more_before`, `more_after`, `prev_to`, `next_from`, `truncated`, `chars`, `chars_total`, `policy` (`max_steps`, `max_chars`, `min_step_chars`), and `steps`. Each step has `step_id`, `ts`, `source`, `uuid`, `is_sidechain`, `agent_id`, `message`, `tool_calls` (`tool_use_id`, `name`, and `arguments` as JSON text), `tool_results` (`tool_use_id`, `content`, `is_error`, `stdout_repeat`), `chars`, and `truncated`. `--format text` prints the same window as a labeled transcript: two `#` lines (the reference, then the step range and what continues it), then a `[step N]` line per step followed by `[source ts] message`, `[tool_use:name ts] arguments`, and `[tool_result id ts] content` lines, with `error` after the timestamp of a result the transcript flagged (`:541`). In text, a step's own `[step ` is written `(step `, so only a real header starts that way; JSON carries the text unchanged.

Text prints a Bash result once. Claude Code records a Bash result twice, as the result the model saw and as a structured copy of the command's output, and the converter stores both in one text: the result, then the copy as a `[stdout]` block. Text leaves that block out when the result already holds its text, which is when the result is that text or starts with it and goes on from the next line, as it does when the command also wrote to stderr (`packages/atif-cli/src/atif_cli/read.py:274`). Every other block stays (`[stderr]`, `[exit_code]`, `[interrupted]`, `[metadata]`, and the `[error]` line of a failed call), and a block whose text isn't in the result, such as the full output behind a preview, prints as stored. The character budget then counts what is printed (`:353`). JSON is the verbatim form: `content` is the stored text with both copies, `chars` and the budget count all of it, and `stdout_repeat` is true on a result whose `[stdout]` block text leaves out. The `transcript` macro returns the stored text too.

Exit codes: `0` success, including a range that holds no step (an empty `steps`), `64` `invalid_input` (conflicting or malformed flags, a malformed reference, a corpus the reference names that isn't available) or `ambiguous_session` (the prefix starts more than one session id, and the message lists them), `65` `session_not_found` or `step_not_found` (`--around` or `--uuid` names no step of the session), `70` runtime, `77` `root_refused`. `:650-677`, `:833-868`

## Ask in SQL

`schema` and `examples` answer from the static catalog and open no corpus, `describe` looks at one view's real rows, and `query` runs a statement. All four are free. [Views and macros](views-and-macros.md) lists the same catalog as a page.

### `schema`

```
atif-sql schema [OPTIONS]
```

List every core and analytics view with its columns and every macro signature, each with its `requires` value.
`packages/atif-cli/src/atif_cli/app.py:3220`

Flags:

- `--format`: a TTY listing, or a JSON object carrying `views`, `view_requires` (view name to `requires`), `macros` (each with `name`, `params`, and `requires`), `examples_hint`, and `describe_hint`. `:3103`

The answer comes from the static `VIEW_SCHEMA`, `MACRO_SIGNATURES`, `ANALYTICS_VIEW_SCHEMA`, and `ANALYTICS_MACRO_SIGNATURES` dicts with no DuckDB import and no view registration. `requires` is `core` for an object that binds on any corpus, `analytics` for one that binds once `analyze --no-dry-run` has written its parquet, and `vss` for one that needs the embedding store. `:3241-3250`

### `examples`

```
atif-sql examples [OPTIONS]
```

List tested example queries for every view and macro, derived from the static atif-duck catalog.
`packages/atif-cli/src/atif_cli/app.py:3115`

Flags:

- `--category`: filter to one of `view`, `table-macro`, `scalar-macro`, `hop`, validated against `CATEGORY_VALUES`. `:3117`
- `--requires`: filter to one of `core`, `analytics`, `vss`, validated against `REQUIRES_VALUES`. `:3118`
- `--format`: a TTY table grouped by `requires`, or a JSON object carrying `note` and `examples`. `:3119`

Both value sets are `Literal` aliases in the producer package: `Requires` at `packages/atif-duck/src/atif_duck/domain/examples.py:54` and `Category` at `:60`, exported as tuples at `:62` and `:63`.

A `hop` example joins two catalog objects in one statement: it picks a row of one (the best `find_text` hit, the newest `session_stories` row) and reads the steps that row points at through `transcript`. It is what [`find`](#find) followed by [`read`](#read) does, written as SQL. The hops are derived like the other examples, from the `HOPS` table at `packages/atif-duck/src/atif_duck/domain/examples.py:162`, and executed by the same test.

Exit codes: `0` success, `64` unknown `--category` or `--requires` value. `packages/atif-cli/src/atif_cli/app.py:3161-3171`

### `describe`

```
atif-sql describe [OPTIONS] VIEW
```

Describe one view from the data: its columns and types as bound, its row count, the span of its first timestamp column, and two sample rows with every cell clipped to 200 characters. `schema` answers from the static catalog and never opens the corpus; this is the look at real rows it can't give. It makes no model call.
`packages/atif-cli/src/atif_cli/describe.py:144`

Flags:

- `VIEW`: required positional-only name of a catalog view. `:145`
- `--agent`: `claude-code` (default) or `codex`; selects which corpus is read. `:148`
- `--corpus-root`: override the materialized corpus root. `:149`
- `--all-corpora`: describe the view over every corpus the lake holds. It exits `78` without a usable lake and `64` together with `--no-lake`. `:150`
- `--lake` / `--no-lake`: read the lake when it holds the corpus (default), or read the per-session files. `:151`
- `--format`: a short report on a TTY, a JSON object on a pipe. `:152`

On a pipe the output is one object: `view`, `requires`, `description` (the catalog's), `columns` (each with `column` and `type`), `row_count`, `time_range` (`column`, `min`, `max`, or null for a view with no timestamp column), `samples` (one object per row, keyed by column), `sample_cell_chars`, and `clipped_cells`, the number of sample cells that were clipped. `:72`

The samples are the first two rows the scan yields, in no particular order. A cell is clipped by the helper `query --max-cell-chars` uses (see [Clipped values](#clipped-values)). NULL, true, false, and numbers pass through as they are; text longer than 200 characters keeps its start and its end around `...[N chars clipped]...`; a list or struct stays as it is unless its JSON text runs past 200 characters, and is then that text clipped. The row count is a `count(*)`, so a view computed from every step, such as `session_outcomes` or the story views, takes as long to describe as to query.

The name is checked against the static catalog before the corpus is opened, and only a catalog view name reaches a statement. A name that isn't a view exits `65` with kind `catalog_error` and a hint listing up to three near names, by spelling first and then by the word typed appearing inside a name, so `stories` finds `session_stories` and `subagent_stories` (`:60`). A macro's name exits `65` with its signature. A catalog view the corpus hasn't bound yet, such as an analytics view before `analyze --no-dry-run` has run, exits `65` and says what it requires.

Exit codes: `0` success; `64` `--all-corpora` together with `--no-lake`; `65` `catalog_error`; `70` a DuckDB runtime error; `77` `root_refused`; `78` `--all-corpora` without a usable lake.

### `query`

```
atif-sql query [OPTIONS] [ARGS]
```

Run one SQL statement against the atif-duck catalog and emit results.
`packages/atif-cli/src/atif_cli/app.py:1662`

Flags:

- `SQL`: positional-only statement; omitting it without `--examples` is a parse error. `:1663`
- `--examples`: short-circuit to the `examples` listing, honoring `--category` and `--requires`, without opening DuckDB. `:1666`
- `--category`: forwarded to the `examples` listing. `:1667`
- `--requires`: forwarded to the `examples` listing. `:1668`
- `--agent`: `claude-code` (default) or `codex`; selects which corpus the statement reads. `:1669`
- `--corpus-root`: override the materialized corpus root. `:1670`
- `--all-corpora`: scope every view to every corpus the lake holds; `sessions.corpus` says which one a row came from. It has no per-session fallback, so it exits `78` without a usable lake and `64` together with `--no-lake`. `:1671`
- `--lake` / `--no-lake`: read the lake when it holds the corpus (default), or read the per-session files. `:1672`
- `--max-rows`: write at most this many rows and report that more exist. Defaults to `ATIF_SQL_QUERY_MAX_ROWS`, else no cap; `0` lifts a cap the environment set. `:1673`
- `--max-cell-chars`: clip the middle out of any cell longer than this many characters, leaving `...[N chars clipped]...` in its place. Defaults to `ATIF_SQL_QUERY_MAX_CELL_CHARS`, else no cap; `0` lifts it, and the smallest cap is 40. `:1674`
- `--format`: `table` on a TTY, a JSON array of row objects on a pipe. `json-envelope` writes the object described under [Output caps](#output-caps) on every call. `:1675`

The statement runs against a hardened connection: reads reach the registered views and nothing else, and nothing under the corpus root is writable. Before registration the connection is sized to the host: a memory cap derived from available RAM (half of physical RAM or 8 GiB, whichever is larger, never more than 80% of physical or available RAM, and never below 512 MiB) and a thread count of one per 2 GiB of that cap, capped at the CPUs the process may use. `ATIF_SQL_QUERY_MEMORY_LIMIT` (a DuckDB size such as `6GB`) and `ATIF_SQL_QUERY_THREADS` override both; a malformed value exits 64. The spill directory is a private `mkdtemp` (mode 0700) under the system temp dir, the only directory the sandbox grants, and it's removed when the process exits. Extension auto-install and auto-load are off, and the lance extension is loaded only when it's already installed, so registration never reaches the network (`packages/atif-cli/src/atif_cli/app.py`, `_configure_query_resources`).

Layered guards keep caller SQL from writing the corpus. DuckDB's file grants are read-write and it has no read-only grant, so `COPY ... TO <granted parquet> (USE_TMP_FILE false)` would overwrite one; the CLI therefore refuses every statement kind that names a file before executing anything, using DuckDB's own parser: `COPY`, `EXPORT`, `ATTACH`, `DETACH`, `INSTALL`, `LOAD`, `PREPARE` and `EXECUTE` exit 70 with kind `sandbox_refused`, for any uid, and a batch containing one of them runs nothing. So do `PRAGMA` and a `PIVOT` without an `IN` list: DuckDB 2.0's parser hands both back unexpanded, and a `PRAGMA` can be `COPY FROM DATABASE` or `IMPORT DATABASE` while a `PIVOT` can sit inside a `COPY`. `pragma_table_info('steps')`, `DESCRIBE`, `SHOW` and a `PIVOT ... ON col IN (...)` still run. And because a `0444` file mode doesn't bind root, `query` refuses to run as uid 0 (exit 77, kind `root_refused`) unless `ATIF_SQL_ALLOW_ROOT=1` is set, which logs a warning. Six other commands refuse root the same way (see [Running as root](#running-as-root)).

The connection's configuration is locked once the sandbox is armed, so `SET` is refused for every option except `TimeZone`, which stays open for rendering timestamps: `SET threads` and `SET memory_limit` exit 70 (`packages/atif-cli/src/atif_cli/app.py:611-616`, `packages/atif-cli/src/atif_cli/app.py:703-705`). One write still gets through, to derived data and not to the sessions: a `DELETE` or `INSERT` against `lance_store.main.embeddings` reaches the attached embeddings store, which the file grants don't cover. `atif-sql embed --all` rebuilds what such a statement removed, and bills for it under the `cohere` provider (`packages/atif-cli/src/atif_cli/app.py:1668-1672`).

What caller SQL can still see: `duckdb_settings()` and `current_setting(...)` return the sandbox's own configuration, including the corpus root, the spill directory, the memory cap and every granted parquet path, which names every session id. DuckDB can't hide a setting from SQL and the grants have to be per file, so this is accepted: the caller is the local user, who can list the corpus and `SELECT session_id FROM sessions` anyway, and `query` isn't a privilege boundary (see SECURITY.md).

The views themselves carry no corpus path as statement text. The registry hands its globs and file lists to `read_json(?)` as bound parameters and builds the parquet readers through DuckDB's relation API, so a corpus root such as `o'brien ?; --$1` and transcript content carrying SQL text both register as data (`packages/atif-duck/src/atif_duck/infrastructure/registry.py`). A session directory whose name fails the session id boundary (`packages/atif-duck/src/atif_duck/domain/session_id.py`) registers nothing and is logged once.

Without the lake, an old-layout session that still carries current parquet is served from it, and every other session is parsed from its stored trajectory (`trajectory.json.zst`, decompressed by DuckDB's JSON reader) on each run. That makes the fallback slow on a large corpus, and it holds each document it reads in memory, so a full scan of `tool_calls` or `tool_results` over a large corpus can run out of query memory. That error's hint says to run `atif-sql lake rebuild` (or raise `ATIF_SQL_QUERY_MEMORY_LIMIT`), because the lake answers the same query in bounded memory. The fallback stays for a corpus the lake doesn't hold yet, a lake whose schema is stale, and small corpora. The per-session parquet files the registry bound are granted to the sandbox the same way the analytics parquets are (as individual `allowed_paths` entries, `packages/atif-cli/src/atif_cli/app.py:697-701`), and they're written read-only (`0444`), so a `COPY ... TO` at one of them fails at the filesystem even though DuckDB's grant is read-write. `atif-sql status` says which path a corpus takes.

Exit codes: `64` parse error, a malformed `ATIF_SQL_QUERY_*` override, an output cap that is negative or below 40 characters, or `--all-corpora` with `--no-lake`, `65` catalog error, `65` embedding mismatch, `70` runtime error, `70` `sandbox_refused` (a statement kind the sandbox never runs), `77` `root_refused`, `78` `lake_unavailable` (`--all-corpora` without a usable lake). A result the caps cut still exits `0`. `:1752-1768`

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

`analyze --no-dry-run` and a real `embed` run are the two commands that spend money, by calling models on Amazon Bedrock with the AWS credentials in the environment. Both are safe to try first: a bare `analyze` is a dry run, and `embed --dry-run` prints its plan. What each stage writes is listed under `analytics` and `vss` in [Views and macros](views-and-macros.md).

### `analyze`

```
atif-sql analyze [OPTIONS]
```

Run the LLM analytics pipelines: classify, conflicts, friction, and perceived, plus narrate when
`--narrate` asks for it and review when `--review` does.
`packages/atif-cli/src/atif_cli/app.py:2225`

A bare `atif-sql analyze` is a dry run: it prints the plan and a cost estimate for each stage and calls no model. `--no-dry-run` runs the stages and bills the AWS account. Two ceilings bound a real run: `--max-sessions` (50 sessions for each stage) and `--max-cost-usd` (25 USD for the run). The schedule that [`cron install`](#cron-install) prints sets both out of reach.

The stages run on the model family `ATIF_SQL_LLM_FAMILY` names: `openai` (GPT-6, the default) or
`anthropic` (Claude 5.5). A real run needs AWS credentials with access to those models in `us-east-1`, or in the Region `ATIF_SQL_LLM_REGION` names (`packages/atif-models/src/atif_models/infrastructure/settings.py:47`). Transcripts carry tool results as size stubs unless
`ATIF_SQL_SESSION_TEXT_TOOL_RESULT_BODIES=true`; the narrate and review stages have bounds of their own and always send the opening and the ending of each result.

It takes no `--agent`. Set `ATIF_SQL_AGENT=codex` or pass `--corpus-root` to analyze the Codex corpus (see [Agent and corpus](#agent-and-corpus)).

Flags:

- `--since-days`: restrict the stages to sessions whose last step is within N days; default `30`. `packages/atif-cli/src/atif_cli/app.py:2227`
- `--limit`: cap the number of sessions, newest-first, per stage. `:2228`
- `--max-sessions`: hard per-run session ceiling per LLM pipeline; overrides `ATIF_SQL_LLM_MAX_SESSIONS_PER_RUN`, default 50. `:2229`
- `--max-cost-usd`: hard per-run dollar ceiling across all LLM pipelines, checked against running actual usage; overrides `ATIF_SQL_LLM_MAX_COST_USD_PER_RUN`, default 25.0. `:2230`
- `--no-dry-run`: execute the LLM stages for real, which costs money; the default is a dry run emitting plan dicts and cost estimates. `:2233`
- `--llm-only`: accepted and ignored. Every stage is an LLM stage, and the flag exists so existing crontab lines keep parsing. `:2234`
- `--skip-classify`: opt out of the classify stage. `:2235`
- `--skip-conflicts`: opt out of the conflicts stage. `:2236`
- `--skip-friction`: opt out of the friction stage. `:2237`
- `--skip-perceived`: opt out of the perceived stage. `:2238`
- `--narrate`: also run the narrate stage, which is off by default. `:2239`
- `--review`: also run the review stage, after narrate; off by default. `:2240`
- `--corpus-root`: override the materialized corpus root. `:2241`
- `--lake` / `--no-lake`: read session data from the lake when it holds the corpus (default), or from the per-session files. `:2242`
- `--format`: summary format. `:2243`

Session data comes from the lake when it holds the corpus; a session whose lake rows aren't its current artifacts is read from its files, and with no usable lake the command warns once and reads the files. The summary's `session_source` says which source ran (`lake` or `files`), and on the lake `sessions_read_from_files` counts the sessions the last stage read from files. If a lake read fails partway (a `lake rebuild` swapped the lake out from under the run), the command warns once, reads the files for the rest of the run, and reports `lake_read_failed: true`. The plans, the rendered transcripts and the checkpoint bounds are the same whichever source runs. Outputs land under the corpus's `analytics/` directory either way. `:2354-2374`

classify and conflicts skip non-interactive sessions (`session_outcomes.kind` of `turn_audit` or `one_shot_job`), and friction and perceived read human turns only. The deterministic authorship views (`user_steps`, `human_turns`, `session_outcomes`) are plain views, so they need no `analyze` run.

Exit codes: `0` the run finished. A run the dollar ceiling stopped also exits `0`, and its summary carries `budget_exhausted: true` (`packages/atif-analytics/src/atif_analytics/application/analyze.py:166`). `64` a usage error. `77` `root_refused` (`packages/atif-cli/src/atif_cli/app.py:2331`). A setting that fails validation, such as an unknown `ATIF_SQL_LLM_FAMILY`, exits `64` with one line that names the variable.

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
- Model. The stage names its model, `claude-sonnet-5-5` by default, so that the reviewer isn't
  from the narrator's vendor. `ATIF_SQL_LLM_MODEL_REVIEW` names another,
  `ATIF_SQL_LLM_EFFORT_REVIEW` sets the reasoning effort of its calls, and an empty model name
  falls back to `ATIF_SQL_LLM_SIZE_REVIEW` (default `medium`) in the run's family. Every call sends
  the model's own output limit as its cap. An AWS account with access to the GPT-6 models only fails on this stage until the setting names a model it can call.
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

Embed unembedded corpus steps and append them to the Lance store, with EmbeddingGemma 2 on this machine or with Cohere Embed v4 on Bedrock.
`packages/atif-cli/src/atif_cli/app.py:2442`

`ATIF_SQL_EMBED_PROVIDER` picks the embedder:

- `gemma` runs EmbeddingGemma 2 on this machine through ONNX Runtime, free, at 768 dimensions (512, 256, or 128 with `ATIF_SQL_OUTPUT_DIMENSION`). It needs the `local` extra: `uv tool install 'atif-sql[local]'` adds `onnxruntime`, `tokenizers`, `numpy`, and `huggingface-hub`, 164 MB of packages measured on Linux x86_64. `packages/atif-embed/src/atif_embed/infrastructure/gemma_local.py:431`
  - `ATIF_SQL_GEMMA_VARIANT` picks the weights. `q4` holds 4-bit weights, downloads 207 MB, and writes `<corpus_root>/embeddings_lance_gemma_q4`. `fp32` holds the published weights, downloads 1,117 MB, and writes `<corpus_root>/embeddings_lance_gemma`. Each size is the model file, its weights file, and `tokenizer.json`, as the Hugging Face API lists them. The two write different vector spaces, so neither reads the other's store.
  - `fp32` writes the vectors that a local store written through PyTorch holds, under the same recorded model, so it reads and extends such a store with nothing embedded again. Every other recorded model carries the first eight characters of the revision, as in `google/embeddinggemma-2:q4@daa72c51`, so a store refuses vectors from another revision of the files.
  - The files download once from `onnx-community/embeddinggemma-2-ONNX` at a pinned revision into `~/.atif-sql/models`, or the directory `ATIF_SQL_GEMMA_MODEL_DIR` names, and no later run reaches the network. With `HF_HUB_OFFLINE=1` a run that finds no files fails in place of downloading.
  - `ATIF_SQL_GEMMA_THREADS` (default 4), `ATIF_SQL_GEMMA_BATCH_SIZE` (default 32), `ATIF_SQL_GEMMA_MAX_TOKENS`, and `ATIF_SQL_GEMMA_DEVICE` (`auto`, `cpu`, `cuda`) tune it. A step is read up to 2,048 tokens under `q4` and up to the model's 8,192-token window under `fp32`, which is what a store written through PyTorch holds; a step at the full window takes several gigabytes of memory on a CPU, and `ATIF_SQL_GEMMA_MAX_TOKENS` sets the cap for either variant. The run warns when it cuts a step there.
  - A local store written by atif-sql 0.10.0 or older selects `fp32` by itself. That store needs the `local` extra installed again, because the extra changed what it holds, and one run that may reach the network: the first `embed` or `search` downloads the 1,117 MB `fp32` files, and with `HF_HUB_OFFLINE=1` set it exits `70` until they are on disk. The PyTorch packages and the checkpoint in the Hugging Face cache are no longer used.
- `cohere` sends step text to Cohere Embed v4 on Bedrock, which bills the AWS account, and writes `<corpus_root>/embeddings_lance` at 1024 dimensions (256, 512, or 1536 with `ATIF_SQL_OUTPUT_DIMENSION`). The account needs access to the model in `us-east-1`, or in the Region `ATIF_SQL_REGION` names (`packages/atif-embed/src/atif_embed/infrastructure/settings.py:173`).

With `ATIF_SQL_EMBED_PROVIDER` unset, a corpus that already holds a Cohere store uses `cohere` and every other corpus uses `gemma`. With `ATIF_SQL_GEMMA_VARIANT` unset, a corpus that already holds the `fp32` store uses `fp32` and every other corpus uses `q4`. A store counts once vectors have been written to it. [Embeddings](configuration.md#embeddings) states the rule in full, and `--dry-run` prints the provider, the model, and the store a run would use.

Each store is stamped with the model and width that wrote it, so a store written by one provider or variant refuses another's vectors rather than mixing two vector spaces. `ATIF_SQL_LANCE_URI` names one store for all of them.

The store is read and written through DuckDB's `lance` extension, a 93 MB download that takes 317 MB on disk on Linux x86_64 (both vary by platform). A real run installs it first when it's missing, and `--install-extension` installs it and does nothing else. `query` and `search` never install it (`packages/atif-cli/src/atif_cli/app.py:2516-2524`).

It takes no `--agent`. Set `ATIF_SQL_AGENT=codex` or pass `--corpus-root` to embed the Codex corpus (see [Agent and corpus](#agent-and-corpus)).

Flags:

- `--limit`: cap the number of steps embedded this run. `packages/atif-cli/src/atif_cli/app.py:2444`
- `--all`: explicitly embed every unembedded step, a full backfill. `:2445`
- `--dry-run` / `--no-dry-run`: `--dry-run` previews only; it emits the plan JSON with keys `pipeline, discovery, candidates, batches, batch_size, concurrency, provider, model, dim, store, limit, dry_run` and makes no embedding calls. With neither, a run that has `--limit` or `--all` is real. `--no-dry-run` matters with `--prune-orphans`, which is a dry run without it. `:2446`
- `--install-extension`: install the lance DuckDB extension and exit. It touches neither Bedrock nor the store. `:2447`
- `--prune-orphans`: count the stored rows whose uuid no lake step carries, and with `--no-dry-run` delete them; it never calls Bedrock. `:2448`
- `--lake` / `--no-lake`: discover the steps to embed from the lake when it holds the corpus (default), or from the per-session files. `:2449`
- `--corpus-root`: override the materialized corpus root. `:2450`
- `--format`: output format. `:2451`

A real run requires an explicit scope: a bare `atif-sql embed` exits `64` with a hint rather than starting an unbounded backfill. `:2587-2598`

Exit codes: `0` success, `64` missing `--limit` or `--all`, or an `ATIF_SQL_OUTPUT_DIMENSION` the provider can't emit, `70` runtime (Bedrock, local model, DuckDB, or Lance failure: transient, safe to retry), `78` terminal state, where the store or its config needs operator action and unattended lanes suppress retries. The `gemma` provider without the `local` extra exits `78` before the run downloads the `lance` extension, reads the corpus, or creates a store; the hint gives the install command and `ATIF_SQL_EMBED_PROVIDER=cohere` as the other way out (`packages/atif-embed/src/atif_embed/infrastructure/providers.py:30-49`). So does a store holding a Lance dataset the extension can't open, such as one whose newest manifest is cut short: embed stops before any text reaches the embedder, and the message names the store and says to restore it or move it aside (`packages/atif-embed/src/atif_embed/infrastructure/lance_store.py:320-328`). `--prune-orphans` exits `78` (`lake_unavailable`) without a usable lake, and refuses to delete while a session of the corpus is pending a lake write. `packages/atif-cli/src/atif_cli/app.py:2496-2507`

## Storage and schedule

The lake is the copy of every corpus that the reading commands query. Build it once with `lake rebuild`; every later `materialize` keeps it current. `corpus slim` shrinks a corpus written by an earlier version, and `cron` prints a schedule that keeps everything refreshed. Every command here is free to run. The schedule is the exception to read about before installing it, because two of its lanes spend money.

### `lake`

```
atif-sql lake COMMAND
```

Build, check and maintain the DuckLake every corpus is queried through.
`packages/atif-cli/src/atif_cli/lake.py:32`

The group is attached to the root router by `app.command(lake_app)` in `packages/atif-cli/src/atif_cli/app.py`, and the lake itself lives in `atif_duck.infrastructure.lake`. The lake root defaults to `ATIF_SQL_LAKE_ROOT`, else `~/.atif-sql/lake`, and holds every corpus. All four commands are offline except the one-time `ducklake` extension install that `rebuild` makes. After a `rebuild`, every `materialize` keeps the lake current, and `query`, `read`, `find`, `sessions`, `describe`, `search`, `analyze`, and `embed` read it instead of opening each session's files. `--format` takes the same values as everywhere else: a table (or human lines) on a TTY, JSON on a pipe.

### `lake rebuild`

```
atif-sql lake rebuild [OPTIONS]
```

Load every corpus's per-session artifacts into a fresh lake, then swap it into place.
`packages/atif-cli/src/atif_cli/lake.py:89`

Flags:

- `--corpus-root`: a corpus to load; repeat for more. Default: every corpus the current lake holds, plus every directory under `ATIF_SQL_CORPUS_BASE` (default `~/.atif-sql/corpus`) that holds `sessions/`. `:91`
- `--empty-corpus-root`: the spelling cyclopts gives an empty list. It selects the default, the same as leaving `--corpus-root` out. `:91`
- `--lake-root`: the lake to rebuild. `:92`
- `--format`: report format. `:93`

The new lake is built beside the old one under the writer lock and renamed into place when complete, so a reader sees one lake or the other. It installs the `ducklake` DuckDB extension first when it is missing, which is the one network fetch the lake needs; `query` never installs it.

Exit codes: `0` done, `64` no corpus to load, or two corpora with the same directory name.

### `lake verify`

```
atif-sql lake verify [OPTIONS]
```

Compare every session's lake rows with its per-session artifacts.
`packages/atif-cli/src/atif_cli/lake.py:172`

Flags:

- `--corpus-root`: verify only this corpus; repeat for more. Default: every corpus the lake holds. `:174`
- `--empty-corpus-root`: the spelling cyclopts gives an empty list. It selects the default, the same as leaving `--corpus-root` out. `:174`
- `--lake-root`: the lake to verify. `:175`
- `--limit`: how many differences to list; all are counted. Default `20`. `:176`
- `--format`: report format. `:177`

Per table and session it compares the row count and an order-free content hash of the lake's rows against the same read from the per-session path. The report carries `clean`, `mismatched_sessions` and the first `--limit` mismatches.

Exit codes: `0` clean, `65` `lake_mismatch` (some session differs), `78` `lake_unavailable` (no lake, or its schema is stale).

### `lake status`

```
atif-sql lake status [OPTIONS]
```

Report the lake: present, schema current, corpora, snapshots, files, last write.
`packages/atif-cli/src/atif_cli/lake.py:272`

Flags:

- `--lake-root`: the lake to report on. `:274`
- `--format`: report format. `:275`

It reads the published reader catalog, so it never waits on a writer. A missing lake is a normal answer (`present: false`), not an error.

### `lake compact`

```
atif-sql lake compact [OPTIONS]
```

Merge small files, expire old snapshots, and remove the files nothing references.
`packages/atif-cli/src/atif_cli/lake.py:316`

Flags:

- `--expire-older-than-days`: expire snapshots older than this; default `ATIF_SQL_LAKE_EXPIRE_DAYS`, else `30`. Files only expired snapshots referenced are removed once they are an hour old, so a reader in flight keeps every file it names. `:318`
- `--memory-limit`: DuckDB's memory budget for the run, as a size such as `2GiB` or `1500MB`, instead of the one derived from the host and cgroup. The writer's own 2 GiB ceiling still applies. The nightly refresh lane passes one that fits its memory scope. `:319`
- `--lake-root`: the lake to compact. `:320`
- `--format`: report format. `:321`

The report carries the data file and snapshot counts before and after. If a merge runs out of memory nothing was published, so readers keep the previous catalog and the next run starts over.

Exit codes: `0` done, `64` a negative `--expire-older-than-days` or a malformed `--memory-limit`, `70` runtime error (an out-of-memory merge), `78` `lake_unavailable`.

### `corpus`

```
atif-sql corpus COMMAND
```

Maintain the materialized corpora. The group holds one command, `slim`.
`packages/atif-cli/src/atif_cli/corpus.py:54`

### `corpus slim`

```
atif-sql corpus slim [OPTIONS]
```

Converts corpora written by an earlier version to the compressed layout. Nothing else converts a corpus. A new version reads the old layout as it is. `packages/atif-cli/src/atif_cli/corpus.py`

It's a dry run by default. The dry run compresses each plain file into a byte counter, so the bytes it reports are the bytes a real run frees, and it changes nothing. With `--no-dry-run`, for each corpus it does three things in order:

1. It compresses every plain `trajectory.json`, `edges.jsonl` and `session_events.jsonl` into `<name>.zst`. Each copy is read back and compared with the plain file before the plain file is removed, and it keeps the plain file's mtime, because `analyze` bounds each session by its trajectory's mtime.
2. If any session still has per-session parquet, it runs `lake verify` for that corpus, reading every session from its trajectory and ignoring the parquet.
3. When that verify is clean, it deletes the parquet files.

It never rewrites `meta.json`. A corpus the lake doesn't hold, or one whose sessions differ from their lake rows (a lake write still pending, for example), keeps its parquet, and the report says why. Run `atif-sql materialize` to retry pending lake writes, or `atif-sql lake rebuild`, then run slim again. Run it while no materialize pass is running.

Flags:

- `--corpus-root`: a corpus to slim; repeat for more. Default: every corpus the lake holds, plus every directory under `ATIF_SQL_CORPUS_BASE` that holds `sessions/`. `packages/atif-cli/src/atif_cli/corpus.py:317`
- `--empty-corpus-root`: the spelling cyclopts gives an empty list. It selects the default, the same as leaving `--corpus-root` out. `:317`
- `--lake-root`: the lake that verifies the corpora (default `ATIF_SQL_LAKE_ROOT`). `:318`
- `--dry-run` / `--no-dry-run`: report what would change and change nothing (default), or act. `:319`
- `--format`: report format; it takes the same five values as everywhere else. `:320`

The report lists, per corpus, the sessions in the old layout, the plain and compressed bytes, the parquet files and what happened to them (`deleted`, `would_delete`, `kept`, or `none`), and `bytes_before`, `bytes_after` and `bytes_freed`.

Exit codes: `0` done, `64` no corpus found, `65` `lake_mismatch` (a corpus kept its parquet because its sessions differ from the lake), `70` a file couldn't be compressed, `78` `lake_unavailable` (no usable lake for a corpus). A dry run exits `0`.

### `cron`

```
atif-sql cron COMMAND
```

Inspect and manually install the `atif-sql` refresh cron lanes.
`packages/atif-cli/src/atif_cli/cron.py:44`

**The schedule spends money with nobody present.** `cron install` prints three crontab lines, one per lane, that run `scripts/atif-sql-refresh.sh`. Two of the three lanes call Amazon Bedrock:

| Lane | Schedule | What it runs | Cost |
| --- | --- | --- | --- |
| `materialize` | `*/10 * * * *` | `materialize` and then `embed --limit 500` for each Claude Code corpus, then `materialize --agent codex` (`scripts/atif-sql-refresh.sh:626`, `scripts/atif-sql-refresh.sh:645`, `scripts/atif-sql-refresh.sh:720`) | The `embed` step bills under the `cohere` provider and is free under the local one: up to 500 steps per corpus every ten minutes, and in steady state only the steps that were just converted. |
| `llm` | `20 10 * * *` | `analyze --no-dry-run --llm-only --max-sessions 1000000 --max-cost-usd 1000000` for each Claude Code corpus (`scripts/atif-sql-refresh.sh:680`) | Bills every night, with both ceilings set higher than anything a corpus reaches. |
| `compact` | `40 3 * * *` | `lake compact --memory-limit 2GiB`, then `status --vector-probe` for each Claude Code corpus (`scripts/atif-sql-refresh.sh:447`, `scripts/atif-sql-refresh.sh:486-487`) | Free. It calls no model. |

The ceilings that bound an `analyze` run by hand, 50 sessions for each stage and 25 USD for the run, don't apply to the `llm` lane: the script passes both flags with values chosen so that neither can stop a run (`scripts/atif-sql-refresh.sh:667-673`). Each night the lane analyzes every session of the last 30 days that is new or has grown since the lane last read it, with the four default stages. It runs neither `analyze --narrate` nor `analyze --review`. The schedule never embeds or analyzes the Codex corpus: the Codex pass is `materialize` alone (`scripts/atif-sql-refresh.sh:132-135`).

To keep the free lanes and drop the paid ones:

- Leave the `llm` line out of the crontab. No other lane runs `analyze`.
- Keep the `compact` line as it is.
- The `materialize` lane has no switch for its `embed` step. The step is free on a corpus that embeds with the `gemma` provider, which is every corpus with no Cohere store. It needs the `local` extra in the CLI the script runs (`uv tool install 'atif-sql[local]'`). For a corpus that holds a Cohere store, also set `ATIF_SQL_EMBED_PROVIDER=gemma` in the crontab: the lanes pass their environment to the CLI, so the step embeds on this machine at no charge.
  - Without the extra the step exits `78` before it downloads or writes anything, and the lane logs one `TERMINAL` line and writes a marker. Each later tick logs one `embed suppressed` line with the reason and calls nothing. The marker records the store's path and newest file time, and the provider in force with whether its libraries are installed, as `atif-sql status --format json` prints them. The lane tries again by itself on the first tick after any of them changes, so installing the extra, or setting `ATIF_SQL_EMBED_PROVIDER=cohere`, resumes the step with no other action (`scripts/atif-sql-refresh.sh:567-578`, `scripts/atif-sql-refresh.sh:603-622`, `scripts/atif-sql-refresh.sh:630-635`).
  - Where the crontab sets the variable, set it too where you run `search`, in the shell profile or in a `.env` file. A crontab variable doesn't reach a shell, and on a corpus with a Cohere store a `search` without it uses the `cohere` provider: it bills, and it reads the store the schedule no longer updates.
- Or schedule `materialize` in place of the lane. It converts what changed and calls no model:

```
*/10 * * * * flock -n "$HOME/.atif-sql-materialize.lock" "$HOME/.local/bin/atif-sql" materialize >> "$HOME/.atif-sql-materialize.log" 2>&1
*/10 * * * * flock -n "$HOME/.atif-sql-codex.lock" "$HOME/.local/bin/atif-sql" materialize --agent codex >> "$HOME/.atif-sql-materialize.log" 2>&1
```

`flock -n` skips a tick while the previous pass is still running. `materialize` takes no lock of its own (`packages/atif-corpus/src/atif_corpus/application/materialize.py:983-987`), and the script treats two passes over one corpus at once as unsafe (`scripts/atif-sql-refresh.sh:60-64`). The full path is there because cron's `PATH` doesn't hold `~/.local/bin`, where `uv tool install` puts the command. These lines give up everything the script adds:

- the memory ceiling of the lane;
- the extra corpora of `ATIF_SQL_EXTRA_CONFIG_DIRS`;
- the lane log and its rotation (the log these lines write grows without bound);
- `cron status`, which reports the `materialize` lane as `never`, because these aren't lane lines;
- the `compact` lane's hold on the lane lock. A tick that fires during compaction isn't skipped. It waits on the lake's writer lock.

To keep the `llm` lane and bound what it spends:

- A ceiling set in the crontab doesn't do it. `ATIF_SQL_LLM_MAX_SESSIONS_PER_RUN` and `ATIF_SQL_LLM_MAX_COST_USD_PER_RUN` change nothing in the lane, because the script passes both flags and a flag wins over its variable (`packages/atif-cli/src/atif_cli/app.py:2349-2352`). The script has no setting for either number.
- Change the two numbers on that line in your copy of the script (`scripts/atif-sql-refresh.sh:680`).
- Or leave the `llm` line out and schedule `analyze` yourself, with the ceiling on the line:

```
20 10 * * * flock -n "$HOME/.atif-sql-analyze.lock" "$HOME/.local/bin/atif-sql" analyze --no-dry-run --max-cost-usd 5 >> "$HOME/.atif-sql-analyze.log" 2>&1
```

That line stops at 5 USD a night and at the default 50 sessions for each stage. It analyzes the default Claude Code corpus only, takes its credentials from the AWS default chain, and isn't seen by `cron status`.

The lanes clear `AWS_PROFILE` and authenticate with the bearer token in the file `ATIF_SQL_BEDROCK_TOKEN_FILE` names, or with the AWS default credential chain when there's no such file (`scripts/atif-sql-refresh.sh:211-216`, `scripts/atif-sql-refresh.sh:301-313`). The variables the script reads are in [Configuration](configuration.md#the-scheduled-refresh).

The group is attached to the root router by `app.command(cron_app)` at `packages/atif-cli/src/atif_cli/app.py:146`, and its lanes (`materialize` on `*/10 * * * *`, `llm` on `20 10 * * *`, and `compact` on `40 3 * * *`) are declared once in `LANES` at `packages/atif-cli/src/atif_cli/cron.py:53`. The `structural` lane was removed on 2026-09-27 and is listed in `REMOVED_LANES` (`:70`). `scripts/atif-sql-refresh.sh` still accepts `structural` (and `struct`) and exits 0 after logging `[structural] lane removed 2026-09-27 ...`, so a crontab line nobody has deleted yet stays quiet.

### `cron install`

```
atif-sql cron install [OPTIONS]
```

Print the crontab block for the refresh lanes and never write it. The block opens with comment lines that say which two lanes call a paid model on Amazon Bedrock, the command each of them runs, and that the ceilings on the `llm` lane's `analyze` line don't bound what it spends; the [`cron`](#cron) section has the detail. The block also includes one comment per removed lane asking you to delete its line.
`packages/atif-cli/src/atif_cli/cron.py:445`

Flags:

- `--script`: path to `atif-sql-refresh.sh`. `packages/atif-cli/src/atif_cli/cron.py:445`

Without the flag the script is located by walking up from this module (`:395-398`); a tree where `scripts/atif-sql-refresh.sh` is unreachable, such as a `uv tool install`, exits `64` demanding `--script` (`packages/atif-cli/src/atif_cli/cron.py:424-431`). The script isn't in the wheel, so an installed tool needs a clone of the repository for it.

### `cron status`

```
atif-sql cron status [OPTIONS]
```

Report each lane's lock holder plus the last run and skip parsed from the refresh log.
`packages/atif-cli/src/atif_cli/cron.py:481`

Flags:

- `--script`: path to `atif-sql-refresh.sh`, whose `.run/` sibling holds the locks and the log. Optional when your crontab runs the lanes. `packages/atif-cli/src/atif_cli/cron.py:483`
- `--tail`: how many trailing log lines to include; `0` disables, default `10`. The lines continue into the newest rotated file when the live log is shorter. `:484`
- `--format`: human lines on a TTY, JSON on a pipe. `:485`

The lock probe acquires and releases nonblocking, so the command perturbs no running lane. `:379-382`

Without `--script` the command looks for the script in this order (`packages/atif-cli/src/atif_cli/cron.py:410-432`):

1. The lane lines of your crontab, listed with `crontab -l` and never written. A lane line is a line, not commented out, where a path ending in `atif-sql-refresh.sh` is followed by a lane name, as in the block `cron install` prints, or by one of the other spellings the script accepts (`mat`, `lake-compact`, or `atif-sql-refresh.sh --llm`) (`packages/atif-cli/src/atif_cli/cron.py:220-242`). The line is split the way the shell splits it. The lane counts when it's written against `>>` or `;`, and when the command sits in quotes after `bash -c`. A relative path resolves under the directory a `cd` earlier on the line names, else under your home directory, where cron starts a job (`packages/atif-cli/src/atif_cli/cron.py:245-291`). This step needs no checkout, so it works from a `uv tool install`. A line whose script no longer exists is ignored. A user with no crontab, or a host with no `crontab` command, moves on to the next step (`packages/atif-cli/src/atif_cli/cron.py:320-345`).
2. The checkout the CLI is installed from, found by walking up from the module.

When neither names a script, or the crontab runs lanes from scripts in two different directories, the command exits `64` and asks for `--script`. One script named two ways, through a symlinked checkout or with `..` in the path, counts once (`packages/atif-cli/src/atif_cli/cron.py:294-306`).

The locks and the log are read from the `.run/` directory beside the script. When `ATIF_SQL_REFRESH_RUN_DIR` is set in the environment `cron status` runs in, they're read from the directory it names, because the script reads the same variable (`packages/atif-cli/src/atif_cli/cron.py:309-317`, `scripts/atif-sql-refresh.sh:220`). An assignment to that variable inside the crontab isn't read. When your crontab sets it, set the same value for `cron status`; without it the command looks beside the script and reports every lane as `never`.

The refresh script rotates its log (see `ATIF_SQL_REFRESH_LOG_MAX_SIZE` in the script's header, `scripts/atif-sql-refresh.sh:66-98`). `cron status` reads the rotated files `atif-sql-refresh.log.<n>` with the live log, oldest first, so a lane whose last run was written before the latest rotation still reports it (`packages/atif-cli/src/atif_cli/cron.py:181-198`, `packages/atif-cli/src/atif_cli/cron.py:515-526`). `<n>` is a number from 1 to 999, the only names the script rotates and deletes. A copy of the log kept under another name, such as `atif-sql-refresh.log.bak`, is read by neither. A lane last heard from in a file that rotation has since deleted reports `never`.

## Design notes

Why two commands behave as they do. Nothing here is needed to run them.

### Why `json` changes shape under a cap

What was weighed for the report of a cut result:

- A notice on stderr, or a distinct exit status. An agent that reads stdout only never sees the first, and a nonzero exit says a call failed when it returned rows.
- A final notice element inside the array. The array stays an array, but a script meets the element that isn't a row only after it has processed every row before it.
- The object on every call once a cap is set. One shape, but then setting the environment default breaks every reader of the array on every query, including the ones no cap cuts, so a harness could not turn the caps on as a safety net.
- What ships: a bare array is always the whole result, and a cut result is an object, which a reader of the array cannot take for rows. A script that iterates rows fails on the first one instead of working on a partial result, and an agent sees `"truncated": true` in the first bytes. A caller that wants one shape asks for `--format json-envelope`.

### Why `find` is a scan

`find` is a scan on purpose, the first phase of keyword search. It adds no index, no second copy of the text, and no dependency, so there is nothing to build, keep fresh, or migrate, and a session is searchable as soon as it is materialized. The cost is that a search reads every text in its window. On a large corpus most of that time goes to reading tool results, and the time grows with the window. An inverted index would be justified by measurements this version can't supply: a recall evaluation in which the plain rank loses questions a BM25 rank answers, or everyday searches that need windows too wide for a scan to answer in a few seconds. Until one of those is measured, an index, hybrid ranking with the vector store, and a model that reorders the hits all stay out.

## See also

- [configuration](configuration.md)
- [views and macros](views-and-macros.md)
- [processes](../behavior/processes.md)
- [module map](../architecture/module-map.md)
- [debugging guide](../insights/debugging-guide.md)
- [dead code](../analysis/dead-code.md)
- [impact analysis](../insights/impact-analysis.md)

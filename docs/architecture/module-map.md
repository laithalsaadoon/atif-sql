# atif-sql · Module map

One section per package: what the package does, then the files in it that carry the weight, each
with the line to open. The [system overview](system-overview.md) says how the packages fit
together, and [data flow](data-flow.md) follows a command through them.

The uv workspace members live under `packages/*`, declared at `pyproject.toml:120`. The root is
both the workspace and the one published distribution: its `[project]` table builds a single
`atif-sql` wheel carrying all seven module trees, its dependency list is the union of the members'
third-party requirements, and it also holds the shared dev dependency-group and the shared tool
config (`pyproject.toml:1`, `:16`, `:34`). The internal import graph is a
star: atif-cli declares five of its six siblings as `==`-pinned dependencies
(`packages/atif-cli/pyproject.toml:32-36`) and reaches atif-models only through atif-analytics,
plus one further edge from atif-analytics to atif-models that a `forbidden` import-linter contract
leaves open while it closes every other atif-analytics edge (`pyproject.toml:643`), with every pair
among the other five members closed by an `independence` contract (`pyproject.toml:638`). Outside
atif-cli's adapter modules, which `atif_cli.app` imports only inside command bodies, every
cross-package import sits inside a function body or a `TYPE_CHECKING` block, so the CLI's fast path
pulls in no duckdb, harbor, boto3, or polars, which is why `PLC0415` is ignored
workspace-wide (`pyproject.toml:242`).

## atif-analytics

`run_analyze` composes the model pipelines from one table, in a fixed order: classify, conflicts,
friction, and perceived, then narrate and review when the caller asks for them
(`packages/atif-analytics/src/atif_analytics/application/analyze.py:225-232`, `:59`). Every stage
honors `dry_run`, which defaults to True as a cost guard so the stages return plan dicts
instead of spending (`:136`); each plan names the host beside the model and turns a measured
prompt length into tokens at the resolved model's own `chars_per_token`
(`packages/atif-analytics/src/atif_analytics/domain/costs.py:28`). On a real run a stage's calls
go to the host its model resolves to: `ATIF_SQL_LLM_HOST`, Amazon Bedrock by default, or the host
a `host:name` model setting names for that stage
(`packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:67-75`). When a
host rejects a call for a reason no retry can change, the stage writes and stamps what its other
units produced, queues nothing for the rejected ones, and raises `ProviderMisconfigured`, which
ends the run (`:342`, `packages/atif-analytics/src/atif_analytics/application/analyze.py:155-160`).
A stage in which three or more units are rejected with no named cause, none is answered, and none
fails another way ends the run too. Those units are queued, and the attempt is counted
(`RejectionWatch`, `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:188-279`).
The first four stages judge.
Classify and conflicts admit only interactive sessions, and friction and perceived read only
human turns. Narrate describes what happened and takes every
session kind. Review reads the narrations and judges where the agent fell short.

Every system prompt lives in one module, each assembled by joining a task body to shared sections
(`packages/atif-analytics/src/atif_analytics/application/prompts.py:1053-1065`), and no source
file in the package branches on a model's family or host, so a stage sends the same text to
whichever model it resolves to. The pydantic v2 response schemas the calls bind against are pure
domain models whose field descriptions are themselves part of the prompt surface
(`packages/atif-analytics/src/atif_analytics/domain/models.py:3`). Who wrote a user step comes from
`atif_analytics.domain.authorship`, a pinned twin of the rule table in atif-duck
(`packages/atif-analytics/src/atif_analytics/domain/authorship.py`). Apart from atif-cli, this
is the one member permitted to import a sibling: atif-models and nothing else (`pyproject.toml:643`).

- `packages/atif-analytics/src/atif_analytics/application/prompts.py`: the system prompts, public
  constants assembled at `packages/atif-analytics/src/atif_analytics/application/prompts.py:1053-1065`
  for the four judgment stages and the three narrate calls and at `:1493-1498` for the two review
  calls; the request lines
  (`:1068-1073`); and the user-message builders. `transcript_prompt` (`:1086`) and `message_prompt`
  (`:1097`) fence the transcript, or the one message friction sends, in a tag pair whose id is a
  digest of the text, then add the one-line request. `narration_prompt` (`:1114`), `story_prompt`
  (`:1286`), `review_triage_prompt` (`:1530`), and `review_prompt` (`:1552`) build the narrate and
  review messages the same way.
- `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py`: one row
  per interactive session carrying `work_category` and `goal`, anti-joined against the parquet cache
  and written in crash-resilient chunks
  (`packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:3`).
- `packages/atif-analytics/src/atif_analytics/application/use_cases/conflicts.py`: one row
  per detected stance-conflict pair, keyed on two turn uuids, with refusals routed to a sidecar;
  non-interactive sessions are skipped
  (`packages/atif-analytics/src/atif_analytics/application/use_cases/conflicts.py:11`).
- `packages/atif-analytics/src/atif_analytics/application/use_cases/friction.py`: the
  friction tiers behind a human-turn and message-length pre-filter: a fast path of regular
  expressions, deterministic stamp rules, then the model
  (`packages/atif-analytics/src/atif_analytics/application/use_cases/friction.py:5`).
- `packages/atif-analytics/src/atif_analytics/application/use_cases/perceived.py`:
  the LangSmith Perceived Error definition on the conflicts chassis; clean sessions produce zero rows
  (`packages/atif-analytics/src/atif_analytics/application/use_cases/perceived.py:16`).
- `packages/atif-analytics/src/atif_analytics/application/use_cases/narrate.py`:
  `narrate_sessions` (`packages/atif-analytics/src/atif_analytics/application/use_cases/narrate.py:1166`)
  writes one `session_narration` row per window, one `subagent_stories` row per subagent, and one
  `session_stories` row per session. A session is narrated stream by stream, the subagents a
  stream launched first (`:727`); each window is one call that carries the previous window's
  narration (`:749`); the windows of a subagent fold into a story with a short digest (`:827`), and the
  main chain's narrations and those digests fold into the session story (`:881`). The module
  docstring states what each call is shown and that a stream's read position is its last window
  row (`:69-77`, `:85-95`).
- `packages/atif-analytics/src/atif_analytics/application/use_cases/review.py`: `review_sessions`
  (`packages/atif-analytics/src/atif_analytics/application/use_cases/review.py:1023`) writes
  `session_findings` and one `session_reviews` row per reviewed session. On the default route a
  triage call reads the story and the window narrations and names the windows to open, then review
  calls read those windows' steps (`:523`). `_verified` keeps a finding only when the citation
  check passes and counts the rest on the review row (`:674`). The `steps` route skips narration
  and triage and reads every step (`:34-38`).
- `packages/atif-analytics/src/atif_analytics/domain/narration.py`: the pure half of narrate.
  `split_streams` (`packages/atif-analytics/src/atif_analytics/domain/narration.py:366`) separates
  the main chain from one stream per subagent, `link_subagents` (`:475`) ties each subagent to the
  call that launched it and the step where it came back, `plan_windows` (`:713`) cuts a stream into
  windows, `resume_position` (`:787`) finds where a stream that grew continues, and
  `excerpt_results` (`:606`) cuts each tool result to its opening and its ending.
- `packages/atif-analytics/src/atif_analytics/domain/review.py`: the pure half of review. The
  checklist of nine headings (`packages/atif-analytics/src/atif_analytics/domain/review.py:62`),
  `render_labeled` (`:163`), which puts each step under a `[step N]` line, and `check_citations`
  (`:291`), which searches each named step for its quote, verbatim after whitespace is collapsed.
  `finding_key` (`:333`) is a finding's identity: session, heading, and anchor step.
- `packages/atif-analytics/src/atif_analytics/domain/transcript.py`: `render_session_text`
  (`packages/atif-analytics/src/atif_analytics/domain/transcript.py:325`) renders the transcript
  that classify, conflicts, and perceived send. It writes each tool result as a one-line stub with
  the content's length (`:412`), so for those stages what a tool returned stays on disk.
  `ATIF_SQL_SESSION_TEXT_TOOL_RESULT_BODIES=true` puts the bodies back, each clipped at 50,000
  characters (`packages/atif-analytics/src/atif_analytics/infrastructure/settings.py:102`, `:98`).
  Narrate and review don't go through that switch. A narration call is shown the first 300 and
  last 200 characters of each tool result, and the last 300 of a failed one (`:125-129`); a review
  call is shown the first 1,500 and last 1,500 (`:161-162`). `step_event`
  (`packages/atif-analytics/src/atif_analytics/domain/transcript.py:217`) is the one projection
  from a stored step to the pipelines' `StepEvent`, used by both session sources.
- `packages/atif-analytics/src/atif_analytics/domain/ports.py` and
  `packages/atif-analytics/src/atif_analytics/infrastructure/corpus_reader.py`: `SessionSource`
  (`packages/atif-analytics/src/atif_analytics/domain/ports.py:42`) is where session data comes
  from, and the package parses no stored ATIF document itself. atif-cli hands a source in: the
  lake's, or the one that stages each session from its stored document through atif-duck.
  `CorpusReader`
  (`packages/atif-analytics/src/atif_analytics/infrastructure/corpus_reader.py:379`) puts bounded
  memos over whichever one ran, and one built with no source raises
  `MissingSessionSourceError` (`:359`). What the module reads itself are a session's bounds and
  sidecars: its newest edge, the stored document's mtime, the queued task notices, a saved tool
  result, and the record uuids (`:193`, `:225`, `:291`, `:252`, `:333`).
- `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/checkpointer.py` and
  `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/retry_queue.py`: the
  per-session checkpoint and the retry queue in `state.db`. `PIPELINE_NAMES`
  (`packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/checkpointer.py:37-44`)
  names the six pipelines and spells friction `user_friction`.
- `packages/atif-analytics/src/atif_analytics/infrastructure/settings.py`: `AnalyticsSettings`
  (`packages/atif-analytics/src/atif_analytics/infrastructure/settings.py:68`), the
  `ATIF_SQL_`-prefixed budgets and the narrate and review bounds.
- `packages/atif-analytics/src/atif_analytics/domain/models.py`: the response schemas, from
  `SessionClassification` (`packages/atif-analytics/src/atif_analytics/domain/models.py:24`) to
  `ReviewFindings` (`:609`).

## atif-duck

`register(con, corpus_root)` binds a DuckDB connection to one corpus and exposes the core views and
macros (`packages/atif-duck/src/atif_duck/domain/catalog.py:32`,
`packages/atif-duck/src/atif_duck/infrastructure/registry.py:2220`). The raw relations under the
views are views over the lake's tables when the caller attached a lake. Otherwise `register_raw`
stages the corpus's sessions from their stored documents, through the loader the lake is built
with, and loads the staged rows into TEMP tables (`:2328-2340`). The rest registers over them in
one order: the views,
the embeddings surface, the macros, the authorship surface, `find_text`, then the analytics views
and macros (`:2341-2357`). Those names are not introspected
at runtime: a static catalog answers `atif-sql schema` in under 50 ms with no DuckDB bind, and two
drift tests assert it column-for-column against `DESCRIBE` and signature-for-signature against the
DDL (`packages/atif-duck/src/atif_duck/domain/catalog.py:3`). The analytics views and
macros register separately, each only when its backing parquet is populated, because a corpus with no
`atif-sql analyze` run is the default state
(`packages/atif-duck/src/atif_duck/infrastructure/analytics.py:191`). It has `domain/` and
`infrastructure/` but no `application/`, and unlike atif-models, the other member with that shape,
it carries no layers contract (`pyproject.toml:585`).

- `packages/atif-duck/src/atif_duck/infrastructure/registry.py`: the raw readers
  (`packages/atif-duck/src/atif_duck/infrastructure/registry.py:500`), most of the core views
  (`:859`) and macros (`:1895`), and the Lance attach path (`:1579`). The `subagents` view lists
  a Codex sub-agent session under the session that spawned it (`:1330-1335`), and the `transcript`
  table macro returns the rows `read` prints (`:2136`).
- `packages/atif-duck/src/atif_duck/domain/raw_readers.py`: the raw relation names and
  column shapes the registry binds and the lake stores, so neither declares them twice.
- `packages/atif-duck/src/atif_duck/domain/lake.py`: the lake's tables, partition specs and
  every statement the lake runs, built as module constants from the raw reader shapes, plus the
  schema version and digest that decide when a lake is stale.
- `packages/atif-duck/src/atif_duck/infrastructure/lake.py`: `DuckLakeSessionSink` (the
  `SessionSink` implementation materialize writes through), the published read-only catalog copy,
  the query-side attach and fallback, and `rebuild_lake`, `verify_lake`, `lake_status` and
  `compact_lake`. It also holds the one loader, `_stage_session`: every read of a session's
  steps, calls and results, for the lake and for a registration that reads no lake, stages the
  session through it (`packages/atif-duck/src/atif_duck/infrastructure/lake.py:756`, `:904`).
- `packages/atif-duck/src/atif_duck/infrastructure/atif_documents.py`: the one place a stored
  document becomes ATIF v2 trajectory records, through the official `atif` SDK: a v2 document as
  it is (`packages/atif-duck/src/atif_duck/infrastructure/atif_documents.py:495`), an ATIF v1
  trajectory through the v1 ingestion path (`:333`).
- `packages/atif-duck/src/atif_duck/domain/spine.py`,
  `packages/atif-duck/src/atif_duck/domain/spine_rows.py` and
  `packages/atif-duck/src/atif_duck/infrastructure/spine_stage.py`: the five tables of the ATIF v2
  spine, the pure builder that turns a session's records into their rows
  (`packages/atif-duck/src/atif_duck/domain/spine_rows.py:458`), and the module that has DuckDB
  type the rows into one Parquet file per table
  (`packages/atif-duck/src/atif_duck/infrastructure/spine_stage.py:203`).
- `packages/atif-duck/src/atif_duck/domain/compat.py` and
  `packages/atif-duck/src/atif_duck/domain/atif_sql_extension.py`: the four relations every view
  reads (one row per session, step, tool call and tool result) as `SELECT` statements over the
  spine (`packages/atif-duck/src/atif_duck/domain/compat.py:727`), and the names of the members
  the converter writes under `extensions["io.github.laithalsaadoon.atif-sql"]`, which those
  statements read for what ATIF v2 has no typed field for. The names are a twin of
  `atif_converter.domain.v2`, pinned by `packages/atif-cli/tests/test_extension_names_twin_pin.py`.
- `packages/atif-duck/src/atif_duck/domain/artifacts.py` and
  `packages/atif-duck/src/atif_duck/infrastructure/stored_artifacts.py`: which artifacts may be
  stored as `<name>.zst`, and how a reader finds a session's stored file (compressed first), reads
  it, and sizes it from its zstd frame header.
- `packages/atif-duck/src/atif_duck/infrastructure/lake_steps.py`: one corpus's step texts and
  primary uuids read from the published lake for the embedding store: the full read, the read of
  the uuids `ducklake_table_changes` names after a snapshot, and the corpus's lineage and snapshot
  range.
- `packages/atif-duck/src/atif_duck/domain/lake_sessions.py` and
  `packages/atif-duck/src/atif_duck/infrastructure/lake_sessions.py`: the statements that read one
  corpus's sessions back out of the lake a batch at a time, and `LakeSessionReader`, which runs
  them on a private connection for `analyze`
  (`packages/atif-duck/src/atif_duck/infrastructure/lake_sessions.py:90`).
- `packages/atif-duck/src/atif_duck/infrastructure/columnar.py`: `ColumnarArtifactProducer` types
  one session's `session_events.jsonl` into `session_events.parquet` in bounded memory
  (`packages/atif-duck/src/atif_duck/infrastructure/columnar.py:196`, `:223`). The loader runs it
  for every session it stages; materialize writes no per-session Parquet.
- `packages/atif-duck/src/atif_duck/infrastructure/projections.py`: the `session_events` column
  expressions. They are written once, and the producer applies them
  (`packages/atif-duck/src/atif_duck/infrastructure/projections.py:28`).
- `packages/atif-duck/src/atif_duck/infrastructure/lake_settings.py`: `LakeSettings`, the
  `ATIF_SQL_`-prefixed lake root, corpus base, batch sizes, stage worker count, lock timeout and
  snapshot expiry.
- `packages/atif-duck/src/atif_duck/domain/catalog.py`: `VIEW_NAMES`
  (`packages/atif-duck/src/atif_duck/domain/catalog.py:32`), `MACRO_SIGNATURES` (`:385`), the
  analytics catalogs (`:454-641`), and one `DESCRIPTIONS` entry per object (`:671`).
- `packages/atif-duck/src/atif_duck/infrastructure/analytics.py`: the v2 views and macros
  over the analytics parquet outputs, gated on file presence
  (`packages/atif-duck/src/atif_duck/infrastructure/analytics.py:191`).
- `packages/atif-duck/src/atif_duck/domain/examples.py`: `build_examples` derives one
  runnable query per catalog object from `ARG_EXEMPLARS` rather than hardcoding strings
  (`packages/atif-duck/src/atif_duck/domain/examples.py:336`), then the hop examples, which open a
  row of one object as the steps it points at (`:170`, category `hop` at `:63`).
- `packages/atif-duck/src/atif_duck/domain/authorship.py`: the `step_author` rule table:
  prefix matches after stripping leading whitespace, first rule wins, twinned in atif-analytics
  (`packages/atif-duck/src/atif_duck/domain/authorship.py:99`). Three rules sit outside the text,
  on what the converter recorded about the step: a compact summary, a machine `origin`, and
  `is_meta` (`:28-42`). `user_steps.author` applies them, and the bare `step_author` macro sees
  only source and text. The session kinds are defined here too (`:82`).
- `packages/atif-duck/src/atif_duck/infrastructure/authorship.py`: the `step_author` macro,
  the `user_steps`, `human_turns`, and `session_outcomes` views, and the `session_briefs` table
  macro behind the `sessions` command, registered after the core macros and before `find_text`
  (`packages/atif-duck/src/atif_duck/infrastructure/authorship.py:118`, `:193`).
- `packages/atif-duck/src/atif_duck/domain/find_text.py` and
  `packages/atif-duck/src/atif_duck/infrastructure/find_text.py`: the names and bounds of keyword
  search, and the `find_text` table macro that scans step messages, tool arguments, and tool
  results for a list of terms
  (`packages/atif-duck/src/atif_duck/infrastructure/find_text.py:136`).
- `packages/atif-duck/src/atif_duck/domain/text_index.py`: what the text index holds, the index
  `search` ranks. The passage rule as pure functions (`windows`, `capped_result`,
  `result_passages`), the columns of the dataset and its index options, the state file, the plan
  that decides what a sync does (`plan_sync`), and the statements that cut passages from the lake's
  `steps`, `tool_calls` and `tool_results` rows.
- `packages/atif-duck/src/atif_duck/infrastructure/text_index.py`: the index's I/O through DuckDB's
  `lance` extension: `sync_text_index_locked` builds the dataset or replaces the passages of the
  sessions the lake changed, `compact_text_index_locked` compacts it, `verify_text_index` compares
  it with the lake, and `text_index_status` reports its state. The lake's writers call it under
  the writer lock, and a failure there never fails the lake write.
- `packages/atif-duck/src/atif_duck/infrastructure/text_search.py`: the `search_text` table macro,
  ranked full-text search over the index by its path, with scope arguments the `lance` extension
  takes into its own scan. Without an index to read it registers the macro that refuses, naming
  the command that builds one (`unavailable`).
- `packages/atif-duck/src/atif_duck/domain/fusion.py`: the rule that fuses the lexical and the
  dense ranking, as a pure function (`fuse`): the lexical ranking leads, and the dense one
  raises a step and never lowers it. The constants, how many steps each ranking contributes
  (`arm_candidates`), what a missing rank means in each ranking, and what the constants cost
  are in its docstring. Property-tested.
- `packages/atif-duck/src/atif_duck/infrastructure/hybrid_search.py`: the `hybrid_search` table
  macro, the same rule as SQL: `search_text` and the cosine ranking over `message_embeddings`,
  each narrowed by the macro's scope arguments, joined on the step, and ordered by the fused
  value. Its dense side takes a similarity floor and only steps whose message could have been
  embedded. It is registered after `search_text` and the embeddings surface, and refuses as
  `search_text` does when there is no index to read.
- `packages/atif-duck/src/atif_duck/domain/embedding_guard.py`: the read-side provider and
  dimension guard, a deliberate twin of atif-embed's copy because the independence contract forbids
  sharing it (`packages/atif-duck/src/atif_duck/domain/embedding_guard.py:5`).
- `packages/atif-duck/src/atif_duck/__init__.py`: re-exports the catalog constants and the
  `register*` entry points (`packages/atif-duck/src/atif_duck/__init__.py:17-30`).
- `packages/atif-duck/src/atif_duck/domain/__init__.py`: the pure catalog layer, no duckdb
  import (`packages/atif-duck/src/atif_duck/domain/__init__.py:5`).
- `packages/atif-duck/src/atif_duck/infrastructure/__init__.py`: the infrastructure layer's
  re-export surface, the registry entry points plus the session-events producer
  (`packages/atif-duck/src/atif_duck/infrastructure/__init__.py:10-17`).

## atif-cli

The composition root: it declares five of its six siblings as `==`-pinned dependencies
(`packages/atif-cli/pyproject.toml:32-36`) and wires every cross-package seam: the `ConverterPort`
adapter, the clock, version pins, the DuckDB connection (`packages/atif-cli/src/atif_cli/app.py:7-9`).
The commands hang off one cyclopts `App`: nine `@app.command` functions from `convert`
(`packages/atif-cli/src/atif_cli/app.py:827`) to `schema` (`:4354`); `read`, `find`, `sessions`,
`describe`, `guide`, `ingest`, and `export`, each registered from its own module; and the `cron`,
`lake`, and `corpus` sub-apps
(`:159-177`), with `main` (`:4584`) exposed as the single console script named `atif-sql`
(`pyproject.toml:75`). Heavy imports (duckdb, the ATIF models through
atif-converter, pydantic through atif-corpus) are deferred into the command bodies that use them so
`schema`, `--help`, and `--version` stay on a lean import graph that a fresh-interpreter test pins
(`packages/atif-cli/src/atif_cli/app.py:66-69`).

`query` is the one command that runs SQL a caller wrote, so it alone sandboxes its connection.
`_harden_query_connection` (`packages/atif-cli/src/atif_cli/app.py:666`) grants one directory, the
private spill area, and the individual files the views read, turns external access off, and locks
the configuration. `_refused_statement_kinds` (`:618`) then holds the statement to an allowlist of
kinds (`:596`), so a kind outside it, or one the Python binding has no name for, is refused before
anything runs. `registered_connection` (`:2781`) is the same connection without the sandbox, for
the commands that run statements the CLI wrote. Every command that opens the catalog, and
`analyze`, first refuses to run as uid 0 (`:538`).

Failures resolve to stable exit codes. 64 means the call has to change. 65 means a name or a
datum isn't there. 70 is a runtime failure or a statement the sandbox refuses, 77 is a run as
root, and 78 is a state an operator has to fix. 2 marks an empty session or an empty embeddings
store (`packages/atif-cli/src/atif_cli/errors.py:30-84`). The table lives in a pure
taxonomy module, apart from the driver-dependent classifier
(`packages/atif-cli/src/atif_cli/duck_errors.py:52`), so the lean path never imports duckdb.

- `packages/atif-cli/src/atif_cli/app.py`: the commands and every wiring decision
  between them (`packages/atif-cli/src/atif_cli/app.py:3`).
- `packages/atif-cli/src/atif_cli/find.py`: the `find` command: flag parsing, the default
  window and session-kind rule, the rank and the cap over atif-duck's `find_text` macro
  (`packages/atif-cli/src/atif_cli/find.py:354`).
- `packages/atif-cli/src/atif_cli/search_text.py`: `search` in its default mode, and what its
  modes share: the `SearchMode` values and the variable that names a default one, the flags
  resolved into a request for any mode, the rule that leaves `turn_audit` sessions out, the
  `search_text` and `hybrid_search` calls with their scope and candidate pool, the output every
  mode prints with its `ranking`, and the typed `no_text_index` error. The two modes that embed
  the query (`--mode hybrid` and `--mode dense`) stay in `app.py`, in one body.
- `packages/atif-cli/src/atif_cli/text_index.py`: how `materialize`, `status` and the `lake`
  commands configure, finish and report the text index, so each says the same words for its state.
- `packages/atif-cli/src/atif_cli/read.py`: the `read` command: the window, the character budget, and the
  two output shapes over atif-duck's `transcript` macro (`packages/atif-cli/src/atif_cli/read.py:718`).
  It also owns the step reference every retrieval command prints (`:146`) and the
  session-id resolver `find --session` shares (`:688`).
- `packages/atif-cli/src/atif_cli/sessions.py` and `packages/atif-cli/src/atif_cli/describe.py`: the session listing over
  atif-duck's `session_briefs` macro (`packages/atif-cli/src/atif_cli/sessions.py:279`) and
  the one-view report (`packages/atif-cli/src/atif_cli/describe.py:149`).
- `packages/atif-cli/src/atif_cli/guide.py`: the `guide` command and the text it prints: the guide
  a coding agent follows, held word for word to the fenced block in the "Use it with your
  agent" section of `README.md` (`packages/atif-cli/src/atif_cli/guide.py:28`, `:130`).
- `packages/atif-cli/src/atif_cli/scope.py`: the `--since`, `--until`, and `--kind` values `sessions`, `find`,
  and `search` accept, parsed in one place (`packages/atif-cli/src/atif_cli/scope.py:58`, `:127`).
- `packages/atif-cli/src/atif_cli/lake.py`: the `lake` sub-app: `rebuild`, `verify`,
  `status` and `compact`, each deferring atif-duck's imports into the command body.
- `packages/atif-cli/src/atif_cli/corpus.py`: the `corpus` sub-app: `slim` compresses an
  old-layout corpus in place and removes its per-session Parquet, and `storage_layout` is the
  scan `status` reports.
- `packages/atif-cli/src/atif_cli/export.py`: the `export` command, one stored session as an
  ATIF document: the stored ATIF v2 trajectories document, the events document converted again
  from the source archive, or the ATIF v1 trajectory the SDK downgrades to
  (`export`). `convert` shares its three forms (`ExportForm`).
- `packages/atif-cli/src/atif_cli/ingest.py`: the `ingest` command, which stores ATIF documents
  another producer wrote, one ATIF v2 trajectories document per session, and loads them into
  the lake.
- `packages/atif-cli/src/atif_cli/embed_lake.py`: `DuckLakeSteps`, atif-embed's `LakeStepsPort`
  implemented over atif-duck's `lake_steps`, the one place the two meet
  (`packages/atif-cli/src/atif_cli/embed_lake.py:73`), and `staged_step_texts`, the reader
  atif-embed's `CorpusTextRows` takes when no lake holds the corpus (`:104`).
- `packages/atif-cli/src/atif_cli/lake_sessions.py`: atif-analytics' `SessionSource` port
  implemented twice over atif-duck. `LakeSessionSource` reads the lake through
  `LakeSessionReader` (`packages/atif-cli/src/atif_cli/lake_sessions.py:300`). It reads a session
  from the lake only when the lake's row for it carries the stamps its `meta.json` carries now
  (`packages/atif-cli/src/atif_cli/lake_sessions.py:100`), and hands every other session to
  `StagedSessionSource` (`packages/atif-cli/src/atif_cli/lake_sessions.py:216`), which stages a
  session from its stored document through atif-duck's `StagedSessionReader` and is the source
  `analyze` reads with no lake.
- `packages/atif-cli/src/atif_cli/vector_probe.py`: `probe_store` times the exact scan `search`
  runs, with a stored vector as the query so nothing is embedded
  (`packages/atif-cli/src/atif_cli/vector_probe.py:87`). `status --vector-probe` prints it.
- `packages/atif-cli/src/atif_cli/cron.py`: `cron install` prints a crontab block and never
  writes one; `cron status` reports per-lane lock and last-run state from injected probes
  (`packages/atif-cli/src/atif_cli/cron.py:7`).
- `packages/atif-cli/src/atif_cli/output.py`: `--format auto` resolves to a table on a TTY
  and JSON on a pipe (`packages/atif-cli/src/atif_cli/output.py:115`); `emit_cursor` streams
  `fetchmany` batches so the client holds one batch (`:374`). `OutputCaps` (`:119`) is the
  opt-in row and cell cap `query` exposes as `--max-rows` and `--max-cell-chars`, with defaults
  from `ATIF_SQL_QUERY_MAX_ROWS` and `ATIF_SQL_QUERY_MAX_CELL_CHARS`
  (`packages/atif-cli/src/atif_cli/app.py:217-221`). A JSON result that was cut is an envelope
  object in place of the bare array, and `--format json-envelope` writes the envelope on every
  call (`packages/atif-cli/src/atif_cli/output.py:104`, `:440-447`). `clip_cell` (`:226`) is the
  middle clip `read` and `describe` share with it.
- `packages/atif-cli/src/atif_cli/duck_errors.py`: the duckdb exception classifier, plus a
  widened caught set for the registration path since `EmbeddingProviderMismatch` is not a
  `duckdb.Error` (`packages/atif-cli/src/atif_cli/duck_errors.py:38-42`).
- `packages/atif-cli/src/atif_cli/converter_adapter.py`: `RealConverter` adapts
  atif-converter's two ATIF v2 use cases, one per agent, to atif-corpus's port, the one place
  allowed to import both (`packages/atif-cli/src/atif_cli/converter_adapter.py:156`). It raises
  `DocumentFindingsError` for a document the ATIF validator calls invalid and hands a warning's
  rule to the corpus with the document (`:116`, `:150-152`, `:222`).
- `packages/atif-cli/src/atif_cli/errors.py`: `EXIT_CODES` and the `ClassifiedError` shape,
  pure and free of any `atif_*` import (`packages/atif-cli/src/atif_cli/errors.py:30`, `:112`).
- `packages/atif-cli/src/atif_cli/__main__.py`: `python -m atif_cli` reaching the same `main`
  (`packages/atif-cli/src/atif_cli/__main__.py:5`).
- `packages/atif-cli/src/atif_cli/__init__.py`: package docstring only
  (`packages/atif-cli/src/atif_cli/__init__.py:3`).

## atif-embed

The vector-search write path: an embedder behind `EmbeddingProvider`, a local Lance store written
through DuckDB's lance extension behind `VectorStorePort`, and a
corpus reader behind `TextRowsPort`
(`packages/atif-embed/src/atif_embed/domain/ports.py:38`). The embedder is one of five providers,
each a row of one table: `gemma`, EmbeddingGemma 2 on this machine; `cohere`, Cohere Embed v4 on
Amazon Bedrock; and `openai`, `google`, and `cohere-api`, each the vendor's own API called with
an API key (`packages/atif-embed/src/atif_embed/domain/provider_table.py:115-228`). Under
`gemma` no text leaves the machine; each of the other four sends the text it embeds to the host
its row names. Each provider writes a store of its
own under the corpus root: `embeddings_lance` for `cohere`, `embeddings_lance_gemma_q4` and
`embeddings_lance_gemma` for the two Gemma variants, and `embeddings_lance_openai`,
`embeddings_lance_google`, and `embeddings_lance_cohere_api` for the three vendor API providers
(`:250-255`). With no provider named, the corpus's stores decide which one runs: a corpus that
holds one paid provider's store keeps that provider, a corpus that holds none gets `gemma`, and
a corpus that holds stores from two or more paid providers is undecided and raises
(`packages/atif-embed/src/atif_embed/domain/provider_default.py:44-81`). `run_backfill` anti-joins step text against
the store's uuid-to-text-hash map, embeds the misses, and bounds loss in layers: chunked discovery,
mid-run checkpoints, and per-batch isolation inside a chunk
(`packages/atif-embed/src/atif_embed/application/embed.py:64`). Stamps keep the vector space
honest. Every row carries `model_id` and `dimension`, and the write path and the read path both
check them, so a provider switch fails loud instead of corrupting kNN
(`packages/atif-embed/src/atif_embed/domain/embedding_guard.py:3`). Every row also carries the
`text_hash` of the exact text it was built from, so a re-conversion under a stable uuid reads as
stale (`packages/atif-embed/src/atif_embed/domain/text_stamp.py:3`). Additive schema columns migrate online
through `ALTER TABLE ... ADD COLUMN ... DEFAULT` when a column is missing
(`packages/atif-embed/src/atif_embed/infrastructure/lance_store.py:366`), and the store records its
`SCHEMA_VERSION` in a sidecar file (`:89`). Discovery reads the lake's
`steps` through `LakeStepsPort` when a lake holds the corpus, only the rows changed since a watermark
kept in the store directory
(`packages/atif-embed/src/atif_embed/infrastructure/lake_text_rows.py`), and falls back to
`CorpusTextRows`, whose rows atif-cli stages from each session's stored document, otherwise.

- `packages/atif-embed/src/atif_embed/infrastructure/lance_store.py`: a bounded DuckDB
  connection with the lance extension loaded and the store directory attached
  (`packages/atif-embed/src/atif_embed/infrastructure/lance_store.py:240`), then open or
  create, online-migrate, delete by uuid, append, and compact plus vacuum, all as SQL
  (`packages/atif-embed/src/atif_embed/infrastructure/lance_store.py:598`).
- `packages/atif-embed/src/atif_embed/infrastructure/cohere_bedrock.py`: the `invoke_model`
  adapter under a tenacity retry with botocore retries off, and the document-`int8` / query-`float`
  asymmetry (`packages/atif-embed/src/atif_embed/infrastructure/cohere_bedrock.py:285`).
- `packages/atif-embed/src/atif_embed/infrastructure/gemma_local.py`: `EmbeddingGemmaLocalEmbedder`
  (`packages/atif-embed/src/atif_embed/infrastructure/gemma_local.py:432`), EmbeddingGemma 2 run
  through ONNX Runtime at a pinned revision, in a `q4` or an `fp32` variant. `onnxruntime`,
  `tokenizers`, `numpy`, and `huggingface-hub` come from the optional `local` extra and are imported by
  name when the model loads (`:23-27`), and the model's files download once into a plain
  directory, 207 MB or 1,117 MB by variant (`:29-35`).
- `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py`:
  `PydanticAiEmbedder`
  (`packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:604`), the one
  adapter for the `openai`, `google`, and `cohere-api` providers, over pydantic-ai's `Embedder`.
  It cuts the texts into requests of the row's size (`plan_requests`, `:447`), retries a
  transient failure under tenacity with the retries of each vendor SDK off (`:748-768`), ends the
  run with `EmbeddingProviderMisconfigured` on a rejected key or an unknown model (`:928-929`),
  and when a call ends with three or more texts refused one at a time, no request answered,
  and none lost to a transient failure (`:1181-1185`), sends a request refused for another
  reason again in halves (`:979`), and checks that a
  response holds one vector per text (`:723-739`), stopping the call at the ninth answer in a
  row that holds another count (`:842-864`). It refuses a key with whitespace at an end before
  any request (`:261-281`), sends a lone surrogate as U+FFFD (`:537-554`), and drops the headers
  `OPENAI_CUSTOM_HEADERS` names from the OpenAI client (`:294-335`). Its tests answer from a fake model behind
  `model_factory` and reach no network, so what each vendor's API accepts is taken from the
  vendor's documentation and from pydantic-ai's source, not from a call that succeeded
  (`packages/atif-embed/tests/test_pydantic_ai_embedder.py:137`).
- `packages/atif-embed/src/atif_embed/domain/provider_table.py`: `ProviderSpec` and `PROVIDERS`,
  one row per provider with its default model, widths, store directory, stamp prefix, batch
  size, concurrency, character caps, key variables, install extra, and whether a call bills
  (`packages/atif-embed/src/atif_embed/domain/provider_table.py:45`, `:231`); the three vendor
  API rows hold values read from each vendor's documentation, none measured against a live
  endpoint (`:15-18`). `provider_of_stamp` maps a stored stamp back to its paid provider, and to
  `None` for a stamp no row claims (`:269`).
- `packages/atif-embed/src/atif_embed/domain/provider_default.py`: `choose_provider`, the rule
  for a corpus whose environment names no provider
  (`packages/atif-embed/src/atif_embed/domain/provider_default.py:44`).
- `packages/atif-embed/src/atif_embed/infrastructure/providers.py`: `build_embedder`, the one
  place that names a concrete embedder; the selected row's kind picks the adapter and only that
  adapter's module is imported (`packages/atif-embed/src/atif_embed/infrastructure/providers.py:42`).
  `ensure_provider_installed` checks, importing none of the libraries, that the selected
  provider's are installed and, for a vendor API, that one of its key variables is set
  (`:64-96`).
- `packages/atif-embed/src/atif_embed/infrastructure/lance_extension.py`: `load_lance_extension`
  loads DuckDB's lance extension and installs it first only when the caller allows, which a real
  embed run does and a read never does
  (`packages/atif-embed/src/atif_embed/infrastructure/lance_extension.py:45`).
- `packages/atif-embed/src/atif_embed/infrastructure/lake_text_rows.py`: `LakeTextRows`, the
  discovery reader over the lake's steps and its `lake_watermark.json`
  (`packages/atif-embed/src/atif_embed/infrastructure/lake_text_rows.py:89`, `:56`).
- `packages/atif-embed/src/atif_embed/application/embed.py`: `discover_unembedded`
  (`packages/atif-embed/src/atif_embed/application/embed.py:46`), `run_backfill` (`:64`), and the sync
  `embed_query` the search command calls (`:315`).
- `packages/atif-embed/src/atif_embed/application/prune.py`: `prune_orphans`, behind
  `embed --prune-orphans`, counts the stored rows whose uuid no lake step carries and deletes them
  on a real run (`packages/atif-embed/src/atif_embed/application/prune.py:32`).
- `packages/atif-embed/src/atif_embed/infrastructure/corpus_text_rows.py`: `CorpusTextRows`, the
  discovery reader with no lake. It parses no stored document: it takes the step texts from a
  reader the caller hands it and selects the ones that still need embedding
  (`packages/atif-embed/src/atif_embed/infrastructure/corpus_text_rows.py:46`, `:55-80`).
- `packages/atif-embed/src/atif_embed/domain/ports.py`: the port Protocols:
  `EmbeddingProvider` (`packages/atif-embed/src/atif_embed/domain/ports.py:38`), `VectorStorePort`
  (`:88`), `TextRowsPort` (`:112`), and `LakeStepsPort` (`:221`).
- `packages/atif-embed/src/atif_embed/domain/embedding_guard.py`: `ensure_store_matches`,
  the fail-loud provider and dimension rule
  (`packages/atif-embed/src/atif_embed/domain/embedding_guard.py:43`).
- `packages/atif-embed/src/atif_embed/domain/errors.py`: the `DomainError` taxonomy the CLI
  catches, with `terminal` separating operator-needed states from retryable ones
  (`packages/atif-embed/src/atif_embed/domain/errors.py:14`).
- `packages/atif-embed/src/atif_embed/domain/text_stamp.py`: `text_hash`
  (`packages/atif-embed/src/atif_embed/domain/text_stamp.py:42`) and the head-only cap: a text
  over the selected provider's `max_chars` is sent cut to it (`clip_text`, `:47`), and
  `MAX_EMBEDDABLE_CHARS`, 50,000 characters, is the largest cap a provider's row has (`:39`).

## atif-corpus

One materialization pass is sweep, scan, plan, convert, write, advance watermark, and `materialize` is
that pass (`packages/atif-corpus/src/atif_corpus/application/materialize.py:1549`). The decision half
is pure: the domain never stats a file and never reads a clock, so `build_plan` partitions scanned
sessions into to-materialize, up-to-date, and skipped-live deterministically from mtimes in epoch
nanoseconds plus an injected now (`packages/atif-corpus/src/atif_corpus/domain/sessions.py:218`). The
write half is atomic by construction: artifacts land in a temp session directory that is renamed into
place, and every writer fsyncs the tmp file before the rename and the directory after, because
atif-duck reads the corpus with no locks and no journal
(`packages/atif-corpus/src/atif_corpus/infrastructure/atomic.py:5`). Conversion arrives through the
`ConverterPort` Protocol, typed to the contract's artifact shapes rather than converter internals
since this member may never import atif-converter
(`packages/atif-corpus/src/atif_corpus/domain/ports.py:115`). A conversion carries the session as
one ATIF v2 trajectories document, in bytes the writer stores as they are, and the rule of each
ATIF validator warning, which `meta.json` records under `atif_findings`
(`packages/atif-corpus/src/atif_corpus/domain/ports.py:66`,
`packages/atif-corpus/src/atif_corpus/application/materialize.py:730-732`, `:497`). The
`SessionSink` Protocol in the same
module is the other way out: after the swaps, the pass hands it every session it published or
marked, and records the ones it hasn't taken yet in `sink_pending.json` so a failed or killed
hand-over is retried by the next pass. What counts as a transcript, and how deep
under the source root it sits, is one value object per agent (depth 1 for Claude Code's
`<project>/<session>.jsonl`, depth 3 for Codex's `<YYYY>/<MM>/<DD>` nesting;
`packages/atif-corpus/src/atif_corpus/domain/source_layout.py:151-164`), so the scanner walks either
layout without branching on the agent, and `layout_for` refuses an agent that has none (`:182-184`).
A Codex rollout counts in either form, `rollout-*.jsonl` or the compressed `rollout-*.jsonl.zst`
(`:75-86`), and the scanner takes the plain file when both exist
(`packages/atif-corpus/src/atif_corpus/infrastructure/scanner.py:276-283`).
The agent enum itself is an AST-pinned twin of the converter's, since the independence contract
forbids the import (`packages/atif-corpus/src/atif_corpus/domain/agents.py:25`).

- `packages/atif-corpus/src/atif_corpus/application/materialize.py`: the pass itself
  (`packages/atif-corpus/src/atif_corpus/application/materialize.py:1549`), the report value object
  (`:223`), and the public `read_watermark` its consumers call (`:440`).
- `packages/atif-corpus/src/atif_corpus/infrastructure/scanner.py`: the only place this
  member stats the source corpus
  (`packages/atif-corpus/src/atif_corpus/infrastructure/scanner.py:5`); `SourceScan` keeps a
  genuinely absent transcript separate from a failed `stat`, so a transient error never marks a live
  session as source-removed (`:74`).
- `packages/atif-corpus/src/atif_corpus/domain/sessions.py`: `SessionSource`
  (`packages/atif-corpus/src/atif_corpus/domain/sessions.py:43`), `QuiescencePolicy` (`:72`),
  `MaterializationPlan` (`:119`), and `build_plan` (`:218`).
- `packages/atif-corpus/src/atif_corpus/infrastructure/atomic.py`: tmp-sibling write,
  fsync, rename, for files (plain and zstd-compressed) and whole directories.
- `packages/atif-corpus/src/atif_corpus/infrastructure/compress_artifacts.py`: compresses an
  old-layout session's plain JSON artifacts in place for `corpus slim`, reading each copy back
  before the plain file is removed and keeping its mtime.
- `packages/atif-corpus/src/atif_corpus/domain/watermark.py`: `diff_source_mtimes` partitions
  two mtime maps into added, modified, and removed
  (`packages/atif-corpus/src/atif_corpus/domain/watermark.py:57`).
- `packages/atif-corpus/src/atif_corpus/domain/layout.py`: `CorpusLayout` is the single
  writer-side computation of every contract path
  (`packages/atif-corpus/src/atif_corpus/domain/layout.py:76`).
- `packages/atif-corpus/src/atif_corpus/infrastructure/fake_converter.py`: a scriptable
  `ConverterPort` fake shipped in `infrastructure` so the type checker holds it to the port on every
  run (`packages/atif-corpus/src/atif_corpus/infrastructure/fake_converter.py:3`).
- `packages/atif-corpus/src/atif_corpus/infrastructure/settings.py`: `ATIF_SQL_`-prefixed
  settings whose default factories read env at call time, not import time
  (`packages/atif-corpus/src/atif_corpus/infrastructure/settings.py:7-8`).

## atif-converter

The converter has two use cases per agent. The ATIF v2 ones write what the corpus stores:
`emit_claude_code_v2`
(`packages/atif-converter/src/atif_converter/application/emit_claude_code.py:217`) and
`emit_codex_v2` (`packages/atif-converter/src/atif_converter/application/emit_codex.py:124`) map
a session's raw records to the events of one ATIF v2 events document, and `build_documents` has
the official `atif` SDK consolidate the events into the trajectories document and validate it
(`packages/atif-converter/src/atif_converter/application/v2_conversion.py:217`). Each returns a
`V2Conversion` (`:52`) paired with a loss report, and the loss report is also an `extension`
record of the document. The ATIF v1 use cases, described next, are tested against harbor, and
neither `materialize` nor `convert` calls them.

`convert_and_audit` returns a conversion result paired with a loss report: the trajectory plus an
accounting of what the conversion dropped
(`packages/atif-converter/src/atif_converter/application/convert_and_audit.py:284`). The Claude
Code conversion is `convert_claude_code_records`, a port of harbor 0.28.0's converter that lives
in this repository and builds on the public ATIF data classes
(`packages/atif-converter/src/atif_converter/domain/claude_code_conversion.py:1015`). It is
reached through `convert_loaded_claude_code_session`, which takes the records the use case already
read (`packages/atif-converter/src/atif_converter/infrastructure/claude_code_converter.py:72`), and
its output is validated with the vendored copy of harbor's `TrajectoryValidator`
(`packages/atif-converter/src/atif_converter/infrastructure/harbor_adapter.py:84`).

The Codex path is the same shape one module over: `convert_codex_and_audit`
(`packages/atif-converter/src/atif_converter/application/convert_codex.py:153`) over
`convert_codex_records` (`packages/atif-converter/src/atif_converter/domain/codex_conversion.py:1020`).
One rollout goes in and one trajectory comes out. A rollout may be plain `.jsonl` or the
`.jsonl.zst` form Codex stores a cold rollout in, and `open_transcript_text` is the one place the
compressed form is decoded, under bounds on decoded bytes, line length, lines, and parsed values
(`packages/atif-converter/src/atif_converter/infrastructure/raw_records.py:329`, `:92-121`). A
Codex sub-agent writes a rollout of its own, which opens with a copy of its parent's turns.
`inherited_record_flags` marks those records. The conversion and every pass that reads content
take the rollout's own records, while the edges and the record counts still cover the whole file
(`packages/atif-converter/src/atif_converter/domain/codex_fidelity.py:260`,
`packages/atif-converter/src/atif_converter/application/convert_codex.py:191-201`). The loss report
names the cut as `codex_inherited_history_dropped`
(`packages/atif-converter/src/atif_converter/domain/codex_fidelity.py:175`), and the child's
`agent.extra` names its parent thread, its nickname and path, and its spawn depth
(`packages/atif-converter/src/atif_converter/domain/codex_enrichment.py:145-153`). Each request is
named and priced with the model of the turn it belongs to
(`packages/atif-converter/src/atif_converter/domain/codex_conversion.py:26-28`).

harbor is a dev dependency only. The ATIF data classes and validator the converters build on are
vendored from harbor 0.31.0 in `packages/atif-converter/src/atif_converter/domain/atif/` and held
to upstream by `packages/atif-converter/tests/test_vendored_atif.py`. harbor's private converters
are the parity oracle, reached from the tests only
(`packages/atif-converter/tests/harbor_oracle.py:128`, `:145`): the tests freeze their output as
goldens and compare it with the live corpus.

The known conversion gaps are types rather than prose: `FidelityGap` enumerates them
(`packages/atif-converter/src/atif_converter/domain/fidelity.py:92`) and a pure enrichment pass repairs
some of them by re-running harbor's deterministic normalization order over the raw records
(`packages/atif-converter/src/atif_converter/domain/enrichment.py:241`). Codex has its own set
(`packages/atif-converter/src/atif_converter/domain/codex_fidelity.py:93`), all values namespaced
`codex_*` so one `gaps_observed` array can carry gaps from either agent, and its own enrichment
pass, which attributes agent steps by a re-derived `api_call_id` rather than by message text
because harbor drops empty text parts and an empty assistant message can never be placed by matching
(`packages/atif-converter/src/atif_converter/domain/codex_enrichment.py:431`).

Each source file is read
once, fingerprinted and parsed in the same pass, and the converter and the audit consume that one
list of records; the fingerprints are re-checked once the artifacts are built, so a session that
resumes writing mid-conversion fails instead of publishing artifacts for bytes it no longer holds
(`packages/atif-converter/src/atif_converter/infrastructure/raw_records.py:683`, `:748`). Per-step cost
estimates come from `pricing.priced_cost_per_token` on the Claude Code path and
`pricing.cost_per_token` on the Codex path
(`packages/atif-converter/src/atif_converter/domain/pricing.py`), which read the vendored
`model_prices.json` (a filtered copy of litellm's public price data, regenerated by
`scripts/update_prices.py`) and reproduce `litellm.cost_per_token`'s floats exactly; a model the
table doesn't price is NULL. A Claude Code step's cache writes are priced by cache lifetime from
its `usage.cache_creation` split, so a 1-hour write bills at the entry's 1-hour rate. litellm is
a dev dependency, for the identity test only.

- `packages/atif-converter/src/atif_converter/domain/pricing.py`: `fast_cost_per_token` prices the
  covered model shapes from the vendored `model_prices.json` beside it; `cost_per_token` raises
  `UnpriceableModelError` for anything else, `priced_cost_per_token` turns that into `None`, and
  `has_pricing_entry` is Codex's table lookup.
- `packages/atif-converter/src/atif_converter/domain/enrichment.py`: `enrich_trajectory`
  restores source uuids, the compact-summary flag, and the cache-creation total
  (`packages/atif-converter/src/atif_converter/domain/enrichment.py:241`).
- `packages/atif-converter/src/atif_converter/infrastructure/harbor_adapter.py`: the Claude
  Code conversion seam, which keeps its historical name: `read_session` reads a session once,
  `convert_loaded_session` converts those records, and `validate_trajectory` runs the vendored
  `TrajectoryValidator`; harbor itself isn't a runtime dependency, and no module under `src/`
  imports it (`packages/atif-converter/src/atif_converter/infrastructure/harbor_adapter.py:5-7`).
- `packages/atif-converter/src/atif_converter/infrastructure/raw_records.py`: the one raw
  reader the census, edges emitter, and enrichment share, with `mutated_files` as the race check
  (`packages/atif-converter/src/atif_converter/infrastructure/raw_records.py:683`, `:748`), and
  `open_transcript_text`, which reads a transcript plain or zstd-compressed (`:329`).
- `packages/atif-converter/src/atif_converter/application/convert_codex.py`: the Codex use case
  (`packages/atif-converter/src/atif_converter/application/convert_codex.py:153`), which composes
  the modules in the next four bullets.
- `packages/atif-converter/src/atif_converter/infrastructure/codex_adapter.py` and
  `packages/atif-converter/src/atif_converter/infrastructure/codex_converter.py`: the Codex
  conversion seam. `codex_session_id` reads a session id from a rollout's filename, plain or
  compressed (`packages/atif-converter/src/atif_converter/infrastructure/codex_adapter.py:46`), and
  `convert_loaded_codex_session` converts the records already read and validates the result (`:105`).
- `packages/atif-converter/src/atif_converter/domain/codex_fidelity.py`: `CodexRecordType`
  (`packages/atif-converter/src/atif_converter/domain/codex_fidelity.py:35`), `CodexFidelityGap`
  (`:93`), and the one cut of a sub-agent rollout's inherited records (`:260`, `:284`).
- `packages/atif-converter/src/atif_converter/infrastructure/codex_census.py` and
  `packages/atif-converter/src/atif_converter/domain/codex_edges.py`: the raw-side counts behind a
  Codex loss report (`packages/atif-converter/src/atif_converter/infrastructure/codex_census.py:83`)
  and one `edges.jsonl` line per rollout record
  (`packages/atif-converter/src/atif_converter/domain/codex_edges.py:140`).
- `packages/atif-converter/src/atif_converter/domain/codex_nested_calls.py`: the MCP calls and
  commands a Codex code-mode script made, as tool calls on the step that holds the script's call
  (`packages/atif-converter/src/atif_converter/domain/codex_nested_calls.py:101`).
- `packages/atif-converter/src/atif_converter/domain/result_signals.py`: a second pass after
  enrichment that writes typed tool outcomes (`is_error`, `exit_code`), attachment references, and
  the declared subagent list into the trajectory, for Claude Code
  (`packages/atif-converter/src/atif_converter/domain/result_signals.py:356`) and for Codex (`:728`).
- `packages/atif-converter/src/atif_converter/domain/session_events.py`: the records that are not
  messages but say what happened around the turns (hooks, queued commands, compaction, API
  errors), one typed row each for `session_events.jsonl`
  (`packages/atif-converter/src/atif_converter/domain/session_events.py:283`, `:330`).
- `packages/atif-converter/src/atif_converter/domain/blobs.py`: inline base64 attachments replaced
  by a short placeholder and collected as content-addressed blobs
  (`packages/atif-converter/src/atif_converter/domain/blobs.py:172`, `:300`, `:445`).
- `packages/atif-converter/src/atif_converter/infrastructure/source_archive.py`:
  `SourceArchiveWriter` writes a zstd copy of each source file from the verifying re-read, so
  archiving opens no file again
  (`packages/atif-converter/src/atif_converter/infrastructure/source_archive.py:81`).
- `packages/atif-converter/src/atif_converter/domain/schema_version.py`: `CONVERTER_SCHEMA_VERSION`,
  the value a session's `meta.json` records and a different running value makes stale
  (`packages/atif-converter/src/atif_converter/domain/schema_version.py:394`).
- `packages/atif-converter/src/atif_converter/application/convert_and_audit.py`: the use
  case (`packages/atif-converter/src/atif_converter/application/convert_and_audit.py:284`) and its
  refusal on any mid-window mutation (`:263`).
- `packages/atif-converter/src/atif_converter/application/emit_claude_code.py` and
  `packages/atif-converter/src/atif_converter/application/emit_codex.py`: the ATIF v2 use cases,
  each with the same refusal on any mid-window mutation
  (`packages/atif-converter/src/atif_converter/application/emit_claude_code.py:191`,
  `packages/atif-converter/src/atif_converter/application/emit_codex.py:107`).
- `packages/atif-converter/src/atif_converter/application/v2_conversion.py`: `V2Conversion`, what
  one ATIF v2 conversion yields, and `build_documents`, the step both emitters end with
  (`packages/atif-converter/src/atif_converter/application/v2_conversion.py:52`, `:217`).
- `packages/atif-converter/src/atif_converter/domain/v2/`: the pure maps from an agent's raw
  records to ATIF v2 events (`claude_code.py`, `codex.py`), and in its `__init__.py` the names
  of the members written under `extensions["io.github.laithalsaadoon.atif-sql"]` for what
  ATIF v2 has no typed field for, which atif-duck reads by name.
- `packages/atif-converter/src/atif_converter/infrastructure/atif_sdk.py`: the converter's one
  door to the official `atif` SDK: `consolidate_events`
  (`packages/atif-converter/src/atif_converter/infrastructure/atif_sdk.py:155`),
  `validate_document` (`:204`), `strict_findings` (`:218`), `downgrade_to_v1` (`:323`), and
  the result and the error an SDK adapter hands back (`adapter_result`, `:384`).
- `packages/atif-converter/src/atif_converter/domain/fidelity.py`: `RecordType`
  (`packages/atif-converter/src/atif_converter/domain/fidelity.py:26`), `FidelityGap`
  (`:92`), and the `LossReport` value object (`:188`).
- `packages/atif-converter/src/atif_converter/domain/edges.py`: one `edges.jsonl` line per
  raw record, key order fixed by the contract
  (`packages/atif-converter/src/atif_converter/domain/edges.py:22`).
- `packages/atif-converter/src/atif_converter/infrastructure/census.py`: the raw-side counts
  that form the input half of a loss report, derived from an already-parsed snapshot
  (`packages/atif-converter/src/atif_converter/infrastructure/census.py:61`).
- `packages/atif-converter/src/atif_converter/domain/errors.py`: the typed exceptions under
  one `DomainError` base, with exit-code mapping left to the CLI
  (`packages/atif-converter/src/atif_converter/domain/errors.py:14`).

## atif-models

A deliberately narrow seam: a system prompt, a user prompt, and a pydantic schema in; a validated
instance of that schema out (`packages/atif-models/src/atif_models/domain/ports.py:185`). Its only
in-repo consumer is atif-analytics, the single edge the `forbidden` contract leaves open
(`pyproject.toml:643`). The registry is where the id a host takes for a chat model is written down
(the embedding models' ids are defaults in atif-embed's provider table,
`packages/atif-embed/src/atif_embed/domain/provider_table.py:115-228`). A host is who receives a
call and bills it: `bedrock`, the default, or a vendor's own API, `openai`, `anthropic`, or
`google` (`packages/atif-models/src/atif_models/domain/registry.py:45`, `:66`). The registry keeps
three tables: `MODELS`, what holds for a model on every host, under the model's own name;
`HOST_MODEL_IDS`, the id each host takes for each model it serves; and `SIZE_ALIASES`, the model
each family and size resolves to (`:388`, `:391`, `:455`). So a pipeline names a size, and
`resolve` picks the model for the configured family on the configured host (`:540`). The four
sizes are classes that line up across the three families. `small`, `medium`, `large`, and
`xlarge` resolve to `gpt-6-luna`, `gpt-6.1-terra`, `gpt-6.2-sol`, and `gpt-6.3-astra` in the openai
family; to Claude Haiku 5.5, Sonnet 5.6, Opus 5.6, and Fable 5.2 in the anthropic family; and to
Gemini 3.5 Flash-Lite, 4 Hydrogen, 4 Neon, and 4 Carbon in the google family (`:455-468`).
`gpt-6.1-sol`, `gpt-6-astra`, `claude-sonnet-5-5`, and `claude-opus-5-5` sit behind no alias and
are reached by name through a pipeline's model setting (`:449-454`). Bedrock serves the openai and the anthropic models, and each
vendor's API serves that vendor's (`:391-447`).

One adapter serves every host. `build_structured_provider` returns a
`PydanticAiStructuredProvider` bound to the spec, and imports the adapter's module, and
pydantic-ai with it, when a provider is built
(`packages/atif-models/src/atif_models/infrastructure/providers.py:20`). The adapter makes one
`pydantic_ai.direct.model_request` per call, and the spec's host and family pick the pydantic-ai
model class and the client under it, five routes in all: the OpenAI Responses API and Anthropic
Messages on each vendor's own API, the same two protocols on `bedrock-runtime`, and the Gemini
Developer API (`packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:14-24`,
`:914`). Each route asks for the host's native structured output with the schema in strict mode,
sends the spec's output cap, and sends the reasoning effort in the family's own field (`:409`,
`:348`). The schema it passes is pydantic's own, and each pydantic-ai model class rewrites it for
its host; a test reads the rewritten schema off a mock transport for the nine schemas the
pipelines ask for
(`packages/atif-analytics/tests/test_wire_schemas.py:138`, `:153`, `:174`). Calls run under a
capacity limiter, with tenacity owning the retry loop (ten attempts, exponential from 2 to 60
seconds, over pydantic-ai's transient errors and, on `bedrock`, the Bedrock retry codes) and
the retries of each host SDK turned off
(`packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1163`, `:1276-1282`,
`:1052-1070`, `:380`). Constructing a provider builds no client and reads no credential, and the model is
built on the first call (`:1140-1144`). The registry records which Bedrock ids answered a call
through this adapter (`packages/atif-models/src/atif_models/domain/registry.py:392-403`). It
records no answered call for the `openai`, `anthropic`, or `google` host: their ids were read
from each vendor's documentation (`:418-446`), and their routes are held by tests over a mock
HTTP transport (`packages/atif-models/tests/test_provider_wire.py:526`, `:532`, `:537`).

- `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py`:
  `PydanticAiStructuredProvider`
  (`packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1131`), which
  records a response's usage first (`:1434-1439`), raises `RefusalError` on a `content_filter`
  finish (`:1443-1445`), retries a `length` finish once, at the next lower effort that changes
  the request, inside the same limiter slot (`:1226-1243`), joins the text parts and skips a thinking part (`:1456`), and folds a
  string enum value that differs from the schema only in letter case onto the declared one
  (`fold_enum_case`, `:441`) before pydantic validates it (`:1468`). `_domain_error` turns a
  failed request into `ProviderMisconfigured` for a named configuration error (an authentication or permission failure, a model the host does not have, a feature the model lacks, a used-up quota, or AWS credentials or an AWS configuration that do not resolve),
  and into `ProviderUnavailable` otherwise, which fails that one unit and leaves the run going;
  a rejection the host gives no category is the subclass `RequestRejected`, which the pipelines
  count (`:1294-1338`). A client that cannot be built ends the run as well: `_model` wraps what
  stops it, a key with whitespace at an end, a Region that is not a Region code or an endpoint
  an SDK refuses, as `ProviderMisconfigured` (`:1178-1206`, `:471-537`). `build_model`
  (`:914`) imports the SDK of a host inside the branch that needs it and passes each client its
  vendor's own endpoint (`:300-304`). On `bedrock` the endpoint is the one the AWS SDK resolves
  for `bedrock-runtime` (`:561-581`). There a GPT model is reached through `AsyncOpenAI` over
  the Bedrock runtime provider of the OpenAI SDK (`:833-842`), and a Claude model through the
  client the Anthropic SDK has for the Messages API on Bedrock, which `_bedrock_messages_client`
  points at `bedrock-runtime` and signs for it (`:677-735`, `:882-888`). The headers `ANTHROPIC_CUSTOM_HEADERS` and
  `OPENAI_CUSTOM_HEADERS` name are dropped from each client, and a client that would still send
  one is refused (`:775-811`). Beside them: the settings and
  parameters of one call (`:348`, `:409`), usage extraction (`:425`), the one-step effort ladder
  for a truncated response (`:196`), the `LengthTruncation` marker (`:335`), and the backoff log
  line (`:1119`).
- `packages/atif-models/src/atif_models/infrastructure/readiness.py`: `check_host`
  (`packages/atif-models/src/atif_models/infrastructure/readiness.py:348`) and `check_hosts`
  (`:396`) report, by presence alone, whether a host has a credential: one of the host's key
  variables is set (`:51`), to a value with no whitespace at an end, or, for `bedrock`, the
  default AWS credential chain yields credentials (`:224-246`). With `static_only` the chain is
  not asked: the check reads what is written in the environment and the AWS files and reports
  not checked otherwise (`:284-345`). No model is called. `host_api_key` hands a key's value to the adapter and to nothing
  else (`:186`).
- `packages/atif-models/src/atif_models/domain/registry.py`: `ModelCard`
  (`packages/atif-models/src/atif_models/domain/registry.py:82`), whose long-context threshold and
  rates price a request over the threshold at the long rates and whose `chars_per_token` is the
  family's characters per token on rendered transcripts, set per family for GPT-6 and Claude 5.5 and
  assumed for Gemini (`:144-151`); `ModelSpec`, which adds the host and the id that host takes
  to a card (`:129`); `resolve` (`:540`), `resolve_model` for a `name` or a `host:name` (`:510`),
  `is_long_context` (`:571`), and `estimate_cost` over per-1M-token rates, which bills the
  long-context share of the tokens at the long rates (`:576`).
- `packages/atif-models/src/atif_models/domain/ports.py`: the `LlmStructuredProvider`
  Protocol (`packages/atif-models/src/atif_models/domain/ports.py:185`), whose members are
  `classify_structured` and the read-only `usage` the cost ceiling prices a run from (`:192-199`);
  the error split, terminal for the unit, retryable (with `RequestRejected`, a rejection the
  host gave no category), and terminal for the run (`:52-111`); and
  lock-guarded usage accumulation that keeps the long-context share apart (`:134`).
- `packages/atif-models/src/atif_models/infrastructure/settings.py`: `LlmSettings` carries
  the host, family, region, concurrency, and per-pipeline size, model, and effort overrides
  (`packages/atif-models/src/atif_models/infrastructure/settings.py:45`). Settings load refuses
  a family the host serves no model of (`:68-85`) and a model name the registry or the host
  can't resolve (`:133-157`), and a family or a review model the environment left unset follows
  the host (`:159-174`).
- `packages/atif-models/src/atif_models/infrastructure/providers.py`:
  `build_structured_provider`, the factory atif-analytics calls: each host gets
  `PydanticAiStructuredProvider`, and `region` is read by the bedrock host alone
  (`packages/atif-models/src/atif_models/infrastructure/providers.py:20`).
- `packages/atif-models/src/atif_models/__init__.py`: states the ownership rule: no other
  member hardcodes a chat model id (`packages/atif-models/src/atif_models/__init__.py:9-10`).
- `packages/atif-models/src/atif_models/domain/__init__.py`: the pure layer: no SDK, no
  env, no clock (`packages/atif-models/src/atif_models/domain/__init__.py:6-7`).
- `packages/atif-models/src/atif_models/infrastructure/__init__.py`: the adapter, the factory, the
  host readiness check, and env settings, importing downward into `domain` only
  (`packages/atif-models/src/atif_models/infrastructure/__init__.py:5-8`).

## See also

- [processes](../behavior/processes.md)
- [business logic](../insights/business-logic.md)
- [impact analysis](../insights/impact-analysis.md)
- [contract map](../insights/contract-map.md)
- [debugging guide](../insights/debugging-guide.md)

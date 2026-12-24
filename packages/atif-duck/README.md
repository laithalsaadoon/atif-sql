# atif-duck

DuckDB views and macros over the materialized ATIF corpus
(`<corpus_root>/sessions/<id>/{trajectory.atif.jsonl.zst, edges.jsonl.zst,
session_events.jsonl.zst, loss_report.json, meta.json}` per `docs/CONTRACT.md`).
`trajectory.atif.jsonl.zst` is the session as one ATIF v2 trajectories
document. A session an earlier version stored holds an ATIF v1
`trajectory.json` (plain or `.zst`) in its place, and may hold plain
`edges.jsonl` and `session_events.jsonl` and the parquet files of the old
layout until `atif-sql corpus slim` compresses the one and removes the other.
Every reader resolves each session's stored file, a session at a time
(`atif_duck.infrastructure.stored_artifacts`), and no reader opens the old
layout's parquet.

`atif_duck.register(con, corpus_root)` wires a connection to the corpus and
exposes the whole query surface: the core views and macros, the ATIF v2 spine
views (`atif_*`), the vector-search view, and the v2 analytics views and
macros. It returns a `RawSources` naming the sessions it staged
(`staged_session_ids`), the ones the loader refused (`unstaged_session_ids`)
and the directory names that failed the session id boundary
(`rejected_session_ids`). The path columns name the logical file
(`trajectory.atif.jsonl`, or `trajectory.json` for a session stored as ATIF
v1, and `edges.jsonl`) whichever spelling is on disk.

## One loader

Every read of a session's steps, tool calls and tool results goes through
`atif_duck.infrastructure.lake._stage_session`. The official `atif` SDK reads
the stored document (a v2 document as it is, an ATIF v1 trajectory through
`atif_duck.infrastructure.atif_documents.records_from_v1`),
`atif_duck.domain.spine_rows.build_rows` builds its spine rows in Python, and
DuckDB types them into five parquet files staged outside the corpus
(`atif_duck.infrastructure.spine_stage`). `ColumnarArtifactProducer.produce_events`
stages `session_events.parquet` beside them, typed from the session's
`session_events.jsonl` with the view's own column expressions
(`atif_duck.infrastructure.projections.EVENT_COLUMNS`). No DuckDB JSON reader
parses a trajectory: it needs several times a large document's size in memory,
and the staged path doesn't.

The lake loader stages a batch at a time in a scratch directory beside the
lake, loads it, and removes it; `ATIF_SQL_LAKE_STAGE_WORKERS` sets how many
processes stage in parallel. With no lake, `register_raw` stages the sessions
itself (under `stage_dir` or a temporary directory; on a process pool from 16
sessions up, when `stage_workers` allows more than one), loads the staged
rows into TEMP tables named
`<relation>_loaded`, and removes the staged files. `session_ids=` names the
sessions to stage, so a command that reads one session stages only that one.

The four relations the views read (`v_raw_trajectories`, `v_raw_steps`,
`v_raw_tool_calls`, `v_raw_tool_results`) are `SELECT` statements over the
spine relations (`atif_duck.domain.compat`), with and without a lake. A
column has three sources, in this order: the member the SDK kept under
`com.harborframework.v1` for a session stored as ATIF v1, the typed v2 field,
and the member the converter writes under
`extensions["io.github.laithalsaadoon.atif-sql"]` for what v2 has no field
for (the names are in `atif_duck.domain.atif_sql_extension`, a twin of
`atif_converter.domain.v2` pinned by
`packages/atif-cli/tests/test_extension_names_twin_pin.py`).

`atif_duck.domain.columnar` holds the staged events file's name and columns,
the `columnar_schema` version the lake records, and the old layout's file
names, which `atif-sql corpus slim` uses to find the files it removes.

## SQL text and the session id boundary

The registry builds its statements from f-strings, and every placeholder in
them is one of these: a module or catalog constant, a projection
expression from `atif_duck.infrastructure.projections`, or `sql_literal(...)`.
Those producers return `SqlFragment` (a `NewType` over `str` in
`atif_duck.domain.sql_literal`), which is the type every SQL-building helper
takes and returns. Anything that came from outside the process is a plain
`str` and reaches DuckDB another way:

- corpus globs and file lists go to `read_json(?)` as bound parameters;
- parquet file lists go through `con.read_parquet(files)`, and that relation
  is registered as a view (`CREATE VIEW` can't take a parameter), so the view
  holds no path text;
- the Lance store's `ATTACH` and the stager's `COPY` of a session's rows
  are the statements DuckDB won't prepare, so they still pass through
  `sql_literal`, and a test each fails when that wrapping is removed.

`packages/atif-duck/tests/test_sql_text_boundaries.py` pins all of this: a
corpus under a root named `o'brien ?; --$1` whose sessions carry SQL text in
messages, tool arguments and results registers as data with and without a
lake; the AST audit in `sql_text_audit.py` fails on a planted
`{user_input}`; and the remaining `# noqa: S608  # nosec B608 - <reason>`
markers each name what they interpolate.

The one piece of outside text that becomes a path is the session id, and it
is checked at the boundary instead of escaped downstream. A session dir whose
name fails `atif_duck.domain.session_id` (`^[A-Za-z0-9][A-Za-z0-9._-]*$`, at
most 255 characters) registers nothing, is logged once, is never handed to
the stager, and is reported in `RawSources.rejected_session_ids`.
The module is a deliberate twin of `atif_corpus.domain.session_id`, pinned by
a test on each side, because the corpus writer applies the same rule before
it writes.

## Core surface

- **Views**: `sessions`, `steps` (one row per ATIF step — the
  messages-parity view), `messages` (uuid-keyed COMPAT view from
  `edges.jsonl`), `tool_calls`, `tool_results`, `todo_events`,
  `todo_state_current`, `subagent_spawns`, `subagent_steps`, `subagents`,
  `task_creations`, `task_updates`, `tasks_state_current`,
  `skill_invocations`, `skill_usage`, `images`, `loss_reports`,
  `session_events`, `message_embeddings` (the VSS view; empty until
  `atif-sql embed --all --no-dry-run` runs), and the three authorship views
  `user_steps`, `human_turns`, `session_outcomes` (below).
- **Macros**: `ago`, `model_used`, `cost_estimate`, `tool_rank`,
  `todo_velocity`, `subagent_fanout`, `skill_rank`, `skill_source_mix`,
  `semantic_search(query_vec, k)` (kNN over `message_embeddings`; skipped
  when `register(..., skip_vss=True)`), `step_author(src, msg)`,
  `transcript(sid, from_step, to_step)` (one session's steps in order, each
  with its tool calls and tool results joined; what `atif-sql read` prints),
  `find_text(terms, match_any, as_regex, surfaces, since_ts, until_ts,
  only_session)` (keyword search over step messages, tool arguments and tool
  results; what `atif-sql find` runs), and `session_briefs(sids)` (below).

## Authorship: who wrote a user step

Claude Code and Codex put a lot of machine-written text in the user role:
Stop hook feedback, task notifications, retry nudges, skill bodies, image
metadata, turn-audit prompts. The authorship surface tells those apart from
what a human typed. It reads only `steps`, so it registers on every corpus
(`requires: core`), before any analytics pipeline has run.

- `step_author(src, msg)` returns `human`, `stop_hook`,
  `task_notification`, `harness`, or `audit_prompt`, and NULL for a step
  that isn't a user step. It's a prefix match after stripping leading
  space, tab, CR and LF; the first rule that matches wins. The built-in
  rules are the openings Claude Code and Codex write; the rules in
  `ATIF_SQL_AUTHOR_PREFIX_RULES` come first, and only one of those gives
  `audit_prompt`.
- `user_steps` has one row per user step, sidechains included:
  `session_id`, `step_id`, `ts`, `uuid`, `is_sidechain`,
  `is_compact_summary`, `author`, `message`, `origin`, `is_meta`. A
  compaction summary is `harness` whatever its text says. `origin` and
  `is_meta` are what Claude Code recorded about the step's author (also
  columns of `steps`): `origin` is `human`, `task-notification`,
  `coordinator` or `peer`, and `is_meta` marks Claude Code's own bookkeeping
  records. Both overrule a text that reads as a person's and never one that
  already matched a rule: a `task-notification` origin is
  `task_notification`, any other origin but `human` is `harness`, and so is
  an `is_meta` step, with one exception: a message a person sends while a
  turn is running arrives in an `is_meta` record that opens "The user sent a
  new message while you were working:", and it stays `human`. They're NULL
  and false on a Codex step and on a session
  converted before converter schema 14, where the text decides alone.
- `human_turns` is the main-chain rows of `user_steps` with
  `author = 'human'`: `session_id`, `step_id`, `ts`, `uuid`, `message`.
  The analytics rate macros count their denominators from it.
- `session_outcomes` has one row per session: `kind` (`interactive`,
  `one_shot_job`, `turn_audit`), `outcome` (`pass`, `block`,
  `reviewer_blocked`, `interrupted`, `clean_end`), and the counts
  `human_turns`, `interrupts`, `reviewer_blocks`.
- `session_briefs(sids)` is a table macro: one line per session whose id is
  in the list, newest first, with `session_id`, `corpus`, `started_at`,
  `kind`, `step_count`, `total_cost_usd`, `cwd` and `first_ask`, the first
  human turn on one line, cut to 160 characters. It filters each scan with
  `list_contains` over the argument, so a list literal or a bound list is
  pushed into the scans and only the listed sessions' steps are read.
  `atif-sql sessions` builds its listing from it.

The rule table lives in `atif_duck.domain.authorship` and the DDL in
`atif_duck.infrastructure.authorship.register_authorship`, which `register`
calls after the core macros and before the analytics surface. atif-analytics
can't import atif-duck, so `atif_analytics.domain.authorship` carries a twin
of the table; `packages/atif-duck/tests/test_authorship_twin_pin.py` fails on
any difference, and `packages/atif-cli/tests/test_authorship_parity.py` runs
the SQL and the Python side by side over the same steps.

## v2 analytics surface

Bound from the parquet artifacts atif-analytics writes under
`<corpus_root>/analytics/`, so each view registers only once its backing
parquet is populated — run `atif-sql analyze` first.

- **Views**: `session_classifications`, `session_goals`,
  `session_conflicts`, `conflicts_summary`, `user_friction`,
  `perceived_errors`, `perceived_summary`, `session_narration`,
  `session_stories`, `subagent_stories`, `session_findings`,
  `session_reviews`. In `session_classifications`,
  `category` is an alias of `work_category`, and `autonomy_tier` and
  `success` are compatibility columns that are always NULL.
  `session_narration` (one row per narrated window; `agent_id` is NULL on
  the main chain and joins `subagents` otherwise), `session_stories` (the
  newest story per session) and `subagent_stories` (the newest per
  subagent) exist once `atif-sql analyze --narrate` has run. Each of the
  three ends on `first_step_id` and `last_step_id`, the `steps.step_id` of
  its `first_step_uuid` and `last_step_uuid`, resolved against `steps` when
  the view is read (NULL when no step has that uuid first), so a row points
  at a step range: `steps WHERE step_id BETWEEN first_step_id AND
  last_step_id`.
  `session_findings` (one row per review finding, the newest per
  `finding_key`; `evidence_step_uuids` are step keys) and `session_reviews`
  (one row per review of a session) exist once `atif-sql analyze --review`
  has run.
- **Macros**: `work_mix`, `friction_counts`, `friction_rate`,
  `friction_examples`, `conflicts_over_time`, `perceived_counts`,
  `perceived_rate`, `perceived_examples`. `friction_rate` and
  `perceived_rate` count their denominators from `human_turns`.

The static catalogs (`VIEW_NAMES`, `VIEW_SCHEMA`, `MACRO_NAMES`,
`MACRO_SIGNATURES`, `ANALYTICS_VIEW_NAMES`, `ANALYTICS_MACRO_SIGNATURES`)
live in `atif_duck.domain.catalog`; drift against the actual DDL is gated by
CI tests.

# atif-sql · Views and macros

This page is generated. Don't edit it: change the catalog in
`packages/atif-duck/src/atif_duck/domain/catalog.py`, then run
`mise run docs:reference`. `packages/atif-cli/tests/test_views_reference.py` fails when
the page and the catalog differ.

`atif-sql query` reads 39 views and 23 macros. This page lists each
one with what it needs, its columns or its signature, and one statement that the test
suite runs.

The same facts come from the command line. `atif-sql schema` prints the columns and the
signatures, and `atif-sql examples` prints the statements with a longer description of
each object. Neither opens a corpus. `atif-sql describe VIEW` shows a view's row count
and two sample rows from your own corpus. A nested type too long for a table cell is
printed here as `STRUCT(...)`, and `atif-sql schema` prints it whole.

## Where to start

| To ask about | Start from | How they differ |
| --- | --- | --- |
| Sessions: when, where, which model, how long | [`sessions`](#sessions), [`session_outcomes`](#session_outcomes), [`session_briefs`](#session_briefs) | `sessions` has one row per session. `session_outcomes` adds its kind and how it ended. `session_briefs` returns the listing line `atif-sql sessions` prints. |
| Steps: what was said, in order | [`steps`](#steps), [`transcript`](#transcript), [`subagent_steps`](#subagent_steps) | `steps` has one row per step with its message text. `transcript` returns a step range with each step's tool calls and results joined. `subagent_steps` keeps the sub-agent steps only. |
| Tool calls: what the agent ran and what came back | [`tool_calls`](#tool_calls), [`tool_results`](#tool_results), [`tool_rank`](#tool_rank) | Join `tool_calls` to `tool_results` on `session_id` and `tool_use_id`. `tool_rank` counts calls per tool. |
| Human turns: what a person typed | [`human_turns`](#human_turns), [`user_steps`](#user_steps) | `human_turns` holds the main-chain steps a person wrote. `user_steps` holds every user-role step, the machine-written ones included, with its `author`. |
| Costs: what a session cost | [`sessions`](#sessions), [`cost_estimate`](#cost_estimate), [`model_used`](#model_used) | `sessions.total_cost_usd` is the estimate from token counts and `sessions.reported_cost_usd` is what Claude Code recorded. `cost_estimate` is a second estimate that charges cache reads at zero, so it is a lower bound. |
| A topic: the steps that best match a few words | [`search_text`](#search_text) | Ranked by relevance over the text index. Word forms match, and no model is called. `atif-sql search` runs it. |
| A topic worded differently: the steps that match its words, raised by meaning | [`hybrid_search`](#hybrid_search) | The `search_text` ranking fused by rank with the embeddings' ranking, the first leading. It takes the query's vector as an argument. `atif-sql search --mode hybrid` embeds the text and runs it, which is free under the `gemma` provider and paid under each of the others. |
| Words: every step that holds an exact term | [`find_text`](#find_text) | A scan with no index: pass it a time window. `atif-sql find` runs it. |
| Meaning: steps similar to a text | [`semantic_search`](#semantic_search), [`message_embeddings`](#message_embeddings) | Both need the store `atif-sql embed` writes. `atif-sql search --mode dense` embeds the text, which is free under the `gemma` provider and paid under each of the others, and ranks as `semantic_search` does. |
| Narrations: a plain-language account of a session | [`session_stories`](#session_stories), [`session_narration`](#session_narration), [`subagent_stories`](#subagent_stories) | Written by `atif-sql analyze --narrate --no-dry-run`, which bills. Each row carries `first_step_id` and `last_step_id`, the steps it describes. |
| Findings: where the agent fell short | [`session_findings`](#session_findings), [`session_reviews`](#session_reviews) | Written by `atif-sql analyze --narrate --review --no-dry-run`, which bills. Review reads the narrations, so a session has to be narrated by the same run or an earlier one. A session with a `session_reviews` row and no finding was read and nothing was found. |
| Corrections: where a person pushed back | [`user_friction`](#user_friction), [`session_conflicts`](#session_conflicts), [`perceived_errors`](#perceived_errors) | Written by `atif-sql analyze --no-dry-run`, which bills. The `friction_*`, `perceived_*` and `conflicts_over_time` macros summarize them. |

Every `atif-sql analyze --no-dry-run` call runs the four default stages (classify,
conflicts, friction, and perceived) and bills for them too, unless each one is skipped
with its `--skip-` flag. The [CLI reference](cli.md#analyze) has the flags, the dry run
that prints a cost estimate first, and the ceilings.

## What an object requires

| Requires | Views | Binds when | Before that |
| --- | --- | --- | --- |
| `core` | 26 | The corpus is materialized. Free. | Nothing binds. A query exits `70` with a hint to run `atif-sql materialize`. |
| `analytics` | 12 | `atif-sql analyze --no-dry-run` has written the stage behind the view. The narration views need `--narrate` and the findings views need `--review` as well. Paid. | The view isn't in the corpus's catalog. A query that names it exits `65`, and `atif-sql describe VIEW` says what the view requires. |
| `vss` | 1 | Always. It holds rows once `atif-sql embed` has written the embeddings store, which is free under the `gemma` provider and paid under each of the others. | The view is empty. A query on `message_embeddings` or on `semantic_search` returns no rows and exits `0`, so an empty result doesn't say that nothing matched. `atif-sql status` reports `vector search: no_store`, or `extension_missing` when a store exists and DuckDB's `lance` extension isn't installed. |
| `text` | 0 | The lake holds a text index, which `atif-sql lake rebuild` builds and `atif-sql materialize` keeps current. Free. It is one macro, `search_text`. | The macro is in the catalog and a call fails: a query that names it exits `2` with the command that builds the index. `atif-sql status` reports `text search: no_index`, or `extension_missing` when DuckDB's `lance` extension isn't installed. |
| `text+vss` | 0 | The `vss` and the `text` condition both hold: a text index and an embeddings store. It is one macro, `hybrid_search`. | Without the text index a call fails as `search_text` does. Without embeddings the call runs and every hit comes from the lexical ranking alone (`arms` says so). |
| `lake` | 0 | Always. The views are the tables of the ATIF v2 spine, and they hold rows when the query reads the lake, which `atif-sql lake rebuild` builds. Free. | The view is empty: without a lake, or under `--no-lake`, a query returns no rows and exits `0`. |

## Views

| View | Requires | Columns | What it holds |
| --- | --- | --- | --- |
| [`sessions`](#sessions) | `core` | 14 | One row per materialized session: which agent wrote it, timing, step counts, model, cost. |
| [`steps`](#steps) | `core` | 18 | One row per ATIF step (turn): flattened message text plus token metrics. |
| [`messages`](#messages) | `core` | 9 | Raw-record identity from edges.jsonl: uuid, `parent_uuid`, type, timestamp. |
| [`tool_calls`](#tool_calls) | `core` | 6 | One row per tool call: `tool_name` plus JSON `tool_input`. |
| [`tool_results`](#tool_results) | `core` | 9 | One row per tool result; join `tool_calls` USING (`session_id`, `tool_use_id`): a call id names one call of its session, not of the corpus. |
| [`todo_events`](#todo_events) | `core` | 7 | Every TodoWrite snapshot item with status and snapshot index. |
| [`todo_state_current`](#todo_state_current) | `core` | 5 | Latest todo status per (`session_id`, subject). |
| [`subagent_spawns`](#subagent_spawns) | `core` | 9 | Task/Agent launches: `subagent_type`, description, prompt. |
| [`task_creations`](#task_creations) | `core` | 9 | TaskCreate calls: subject, description, metadata. |
| [`task_updates`](#task_updates) | `core` | 9 | TaskUpdate calls: `task_id`, status, owner. |
| [`tasks_state_current`](#tasks_state_current) | `core` | 7 | Latest status per persistent task, recovered from tool results. |
| [`skill_invocations`](#skill_invocations) | `core` | 7 | Skill tool calls and /slash-command invocations, unioned. |
| [`skill_usage`](#skill_usage) | `core` | 10 | `skill_invocations` plus derived `skill_name`, plugin, `is_builtin`. |
| [`subagent_steps`](#subagent_steps) | `core` | 18 | Only the inlined subagent (sidechain) steps; `agent_id` says whose. |
| [`subagents`](#subagents) | `core` | 12 | One row per subagent a session spawned. |
| [`images`](#images) | `core` | 11 | One row per image lifted out of a tool result or a user message into the corpus blob store. |
| [`loss_reports`](#loss_reports) | `core` | 11 | Per-session conversion loss accounting from atif-converter: records converted to steps, captured as `session_events` rows, or dropped. |
| [`session_events`](#session_events) | `core` | 13 | Non-message transcript records, one row each. |
| [`message_embeddings`](#message_embeddings) | `vss` | 5 | Step embeddings from the Lance store: uuid, model, dim, vector. |
| [`user_steps`](#user_steps) | `core` | 10 | Every user-role step with its author: human, `stop_hook`, `task_notification`, harness, or `audit_prompt`. |
| [`human_turns`](#human_turns) | `core` | 5 | Main-chain user steps a human wrote; the rate macros count these. |
| [`session_outcomes`](#session_outcomes) | `core` | 6 | Deterministic per-session outcome. |
| [`atif_sessions`](#atif_sessions) | `core` | 11 | ATIF v2 spine: one row per session record a document carried (a standalone run has none). |
| [`atif_trajectories`](#atif_trajectories) | `core` | 30 | ATIF v2 spine: one row per trajectory: a root run, a subagent, a fork, a retry. |
| [`atif_steps`](#atif_steps) | `core` | 23 | ATIF v2 spine: one row per step, keyed (`trajectory_id`, `step_id`). |
| [`atif_actions`](#atif_actions) | `core` | 30 | ATIF v2 spine: one row per action (a tool call with its output), keyed (`trajectory_id`, `action_id`), `action_index` its place in the step. |
| [`atif_extensions`](#atif_extensions) | `core` | 8 | One row per top-level extension record of an ATIF v2 document, keyed by namespace, plus one per value the typed spine tables have no column for (namespace io.github.laithalsaadoon.atif-sql.unmapped). |
| [`session_classifications`](#session_classifications) | `analytics` | 8 | LLM session labels: work category and goal. |
| [`session_goals`](#session_goals) | `analytics` | 4 | Session goal text plus confidence (`session_classifications` projection). |
| [`session_conflicts`](#session_conflicts) | `analytics` | 9 | LLM-detected agent/user conflicts per session. |
| [`conflicts_summary`](#conflicts_summary) | `analytics` | 2 | Conflict counts per session. |
| [`user_friction`](#user_friction) | `analytics` | 9 | Labeled user friction moments (a correction or confusion, for example). |
| [`perceived_errors`](#perceived_errors) | `analytics` | 8 | User-perceived agent errors (7 signals), uuid-anchored with evidence. |
| [`perceived_summary`](#perceived_summary) | `analytics` | 4 | Per-session perceived-error summary: count, max severity, signals. |
| [`session_narration`](#session_narration) | `analytics` | 17 | Plain-language narration of a session, one row per window of steps: intent, actions, outcome. |
| [`session_stories`](#session_stories) | `analytics` | 15 | One short story per narrated session, folded from its main-chain window narrations and its subagents' digests. |
| [`subagent_stories`](#subagent_stories) | `analytics` | 16 | One short story per narrated subagent, folded from the windows of its own steps, plus digest (two to four sentences: what it was asked, did and returned) and returned (whether the launching transcript shows it coming back). |
| [`session_findings`](#session_findings) | `analytics` | 16 | Where the agent fell short in a session, one row per finding from the review stage. |
| [`session_reviews`](#session_reviews) | `analytics` | 16 | One row each time the review stage read a session. |

### `sessions`

Requires `core`. One row per materialized session: which agent wrote it, timing, step counts, model, cost.

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `agent` | `VARCHAR` |
| `agent_version` | `VARCHAR` |
| `cwd` | `VARCHAR` |
| `git_branch` | `VARCHAR` |
| `started_at` | `TIMESTAMP` |
| `ended_at` | `TIMESTAMP` |
| `agent_steps` | `BIGINT` |
| `step_count` | `BIGINT` |
| `model_name` | `VARCHAR` |
| `total_cost_usd` | `DOUBLE` |
| `reported_cost_usd` | `DOUBLE` |
| `trajectory_path` | `VARCHAR` |
| `corpus` | `VARCHAR` |

```sql
SELECT * FROM sessions ORDER BY started_at DESC LIMIT 10
```

### `steps`

Requires `core`. One row per ATIF step (turn): flattened message text plus token metrics.

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `step_id` | `BIGINT` |
| `ts` | `TIMESTAMP` |
| `source` | `VARCHAR` |
| `model_name` | `VARCHAR` |
| `message` | `VARCHAR` |
| `is_sidechain` | `BOOLEAN` |
| `is_compact_summary` | `BOOLEAN` |
| `prompt_tokens` | `BIGINT` |
| `completion_tokens` | `BIGINT` |
| `cached_tokens` | `BIGINT` |
| `cache_creation` | `BIGINT` |
| `llm_call_count` | `BIGINT` |
| `source_uuids` | `JSON` |
| `agent_id` | `VARCHAR` |
| `images` | `JSON` |
| `origin` | `VARCHAR` |
| `is_meta` | `BOOLEAN` |

```sql
SELECT * FROM steps ORDER BY ts DESC LIMIT 10
```

### `messages`

Requires `core`. Raw-record identity from edges.jsonl: uuid, `parent_uuid`, type, timestamp.

| Column | Type |
| --- | --- |
| `uuid` | `VARCHAR` |
| `parent_uuid` | `VARCHAR` |
| `session_id` | `VARCHAR` |
| `ts` | `TIMESTAMP` |
| `type` | `VARCHAR` |
| `is_sidechain` | `BOOLEAN` |
| `is_compact_summary` | `BOOLEAN` |
| `message_id` | `VARCHAR` |
| `source_file` | `VARCHAR` |

```sql
SELECT * FROM messages ORDER BY ts DESC LIMIT 10
```

### `tool_calls`

Requires `core`. One row per tool call: `tool_name` plus JSON `tool_input`.

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `step_id` | `BIGINT` |
| `ts` | `TIMESTAMP` |
| `tool_name` | `VARCHAR` |
| `tool_use_id` | `VARCHAR` |
| `tool_input` | `JSON` |

```sql
SELECT * FROM tool_calls ORDER BY ts DESC LIMIT 10
```

### `tool_results`

Requires `core`. One row per tool result; join `tool_calls` USING (`session_id`, `tool_use_id`): a call id names one call of its session, not of the corpus.

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `step_id` | `BIGINT` |
| `ts` | `TIMESTAMP` |
| `tool_use_id` | `VARCHAR` |
| `content` | `JSON` |
| `is_error` | `BOOLEAN` |
| `exit_code` | `BIGINT` |
| `interrupted` | `BOOLEAN` |
| `images` | `JSON` |

```sql
SELECT * FROM tool_results ORDER BY ts DESC LIMIT 10
```

### `todo_events`

Requires `core`. Every TodoWrite snapshot item with status and snapshot index.

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `written_at` | `TIMESTAMP` |
| `step_id` | `BIGINT` |
| `subject` | `VARCHAR` |
| `status` | `VARCHAR` |
| `active_form` | `VARCHAR` |
| `snapshot_ix` | `BIGINT` |

```sql
SELECT * FROM todo_events ORDER BY written_at DESC LIMIT 10
```

### `todo_state_current`

Requires `core`. Latest todo status per (`session_id`, subject).

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `subject` | `VARCHAR` |
| `status` | `VARCHAR` |
| `active_form` | `VARCHAR` |
| `written_at` | `TIMESTAMP` |

```sql
SELECT * FROM todo_state_current ORDER BY written_at DESC LIMIT 10
```

### `subagent_spawns`

Requires `core`. Task/Agent launches: `subagent_type`, description, prompt.

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `spawned_at` | `TIMESTAMP` |
| `step_id` | `BIGINT` |
| `tool_use_id` | `VARCHAR` |
| `spawn_tool` | `VARCHAR` |
| `subagent_type` | `VARCHAR` |
| `description` | `VARCHAR` |
| `prompt` | `VARCHAR` |
| `run_in_background` | `VARCHAR` |

```sql
SELECT * FROM subagent_spawns ORDER BY spawned_at DESC LIMIT 10
```

### `task_creations`

Requires `core`. TaskCreate calls: subject, description, metadata.

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `created_at` | `TIMESTAMP` |
| `step_id` | `BIGINT` |
| `tool_use_id` | `VARCHAR` |
| `create_tool` | `VARCHAR` |
| `subject` | `VARCHAR` |
| `description` | `VARCHAR` |
| `active_form` | `VARCHAR` |
| `metadata` | `JSON` |

```sql
SELECT * FROM task_creations ORDER BY created_at DESC LIMIT 10
```

### `task_updates`

Requires `core`. TaskUpdate calls: `task_id`, status, owner.

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `updated_at` | `TIMESTAMP` |
| `step_id` | `BIGINT` |
| `tool_use_id` | `VARCHAR` |
| `update_tool` | `VARCHAR` |
| `task_id` | `VARCHAR` |
| `status` | `VARCHAR` |
| `add_blocked_by` | `JSON` |
| `owner` | `VARCHAR` |

```sql
SELECT * FROM task_updates ORDER BY updated_at DESC LIMIT 10
```

### `tasks_state_current`

Requires `core`. Latest status per persistent task, recovered from tool results.

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `task_id` | `VARCHAR` |
| `subject` | `VARCHAR` |
| `active_form` | `VARCHAR` |
| `status` | `VARCHAR` |
| `created_at` | `TIMESTAMP` |
| `last_updated_at` | `TIMESTAMP` |

```sql
SELECT * FROM tasks_state_current ORDER BY created_at DESC LIMIT 10
```

### `skill_invocations`

Requires `core`. Skill tool calls and /slash-command invocations, unioned.

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `ts` | `TIMESTAMP` |
| `step_id` | `BIGINT` |
| `source` | `VARCHAR` |
| `skill_id` | `VARCHAR` |
| `args` | `VARCHAR` |
| `tool_use_id` | `VARCHAR` |

```sql
SELECT * FROM skill_invocations ORDER BY ts DESC LIMIT 10
```

### `skill_usage`

Requires `core`. `skill_invocations` plus derived `skill_name`, plugin, `is_builtin`.

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `ts` | `TIMESTAMP` |
| `step_id` | `BIGINT` |
| `source` | `VARCHAR` |
| `skill_id` | `VARCHAR` |
| `args` | `VARCHAR` |
| `tool_use_id` | `VARCHAR` |
| `skill_name` | `VARCHAR` |
| `plugin` | `VARCHAR` |
| `is_builtin` | `BOOLEAN` |

```sql
SELECT * FROM skill_usage ORDER BY ts DESC LIMIT 10
```

### `subagent_steps`

Requires `core`. Only the inlined subagent (sidechain) steps; `agent_id` says whose.

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `step_id` | `BIGINT` |
| `ts` | `TIMESTAMP` |
| `source` | `VARCHAR` |
| `model_name` | `VARCHAR` |
| `message` | `VARCHAR` |
| `is_sidechain` | `BOOLEAN` |
| `is_compact_summary` | `BOOLEAN` |
| `prompt_tokens` | `BIGINT` |
| `completion_tokens` | `BIGINT` |
| `cached_tokens` | `BIGINT` |
| `cache_creation` | `BIGINT` |
| `llm_call_count` | `BIGINT` |
| `source_uuids` | `JSON` |
| `agent_id` | `VARCHAR` |
| `images` | `JSON` |
| `origin` | `VARCHAR` |
| `is_meta` | `BOOLEAN` |

```sql
SELECT * FROM subagent_steps ORDER BY ts DESC LIMIT 10
```

### `subagents`

Requires `core`. One row per subagent a session spawned.

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `agent_id` | `VARCHAR` |
| `agent_type` | `VARCHAR` |
| `description` | `VARCHAR` |
| `parent_tool_call_id` | `VARCHAR` |
| `parent_step_id` | `BIGINT` |
| `link_source` | `VARCHAR` |
| `spawn_depth` | `BIGINT` |
| `parent_agent_id` | `VARCHAR` |
| `first_ts` | `TIMESTAMP` |
| `last_ts` | `TIMESTAMP` |
| `step_count` | `BIGINT` |

```sql
SELECT * FROM subagents ORDER BY first_ts DESC LIMIT 10
```

### `images`

Requires `core`. One row per image lifted out of a tool result or a user message into the corpus blob store.

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `step_id` | `BIGINT` |
| `ts` | `TIMESTAMP` |
| `origin` | `VARCHAR` |
| `tool_use_id` | `VARCHAR` |
| `sha256` | `VARCHAR` |
| `media_type` | `VARCHAR` |
| `size_bytes` | `BIGINT` |
| `width` | `BIGINT` |
| `height` | `BIGINT` |
| `blob_path` | `VARCHAR` |

```sql
SELECT * FROM images ORDER BY ts DESC LIMIT 10
```

### `loss_reports`

Requires `core`. Per-session conversion loss accounting from atif-converter: records converted to steps, captured as `session_events` rows, or dropped.

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `records_total` | `BIGINT` |
| `records_converted` | `BIGINT` |
| `records_captured` | `BIGINT` |
| `records_dropped` | `BIGINT` |
| `gaps_observed` | `JSON` |
| `record_counts` | `JSON` |
| `subagent_files_found` | `BIGINT` |
| `subagent_files_convertible` | `BIGINT` |
| `workflow_subagent_files_found` | `BIGINT` |
| `report_path` | `VARCHAR` |

```sql
SELECT * FROM loss_reports LIMIT 10
```

### `session_events`

Requires `core`. Non-message transcript records, one row each.

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `seq` | `BIGINT` |
| `ts` | `TIMESTAMP` |
| `event_type` | `VARCHAR` |
| `subtype` | `VARCHAR` |
| `uuid` | `VARCHAR` |
| `parent_uuid` | `VARCHAR` |
| `tool_use_id` | `VARCHAR` |
| `is_sidechain` | `BOOLEAN` |
| `source_file` | `VARCHAR` |
| `payload` | `JSON` |
| `payload_bytes` | `BIGINT` |
| `payload_truncated` | `BOOLEAN` |

```sql
SELECT * FROM session_events ORDER BY ts DESC LIMIT 10
```

### `message_embeddings`

Requires `vss`. Step embeddings from the Lance store: uuid, model, dim, vector.

| Column | Type |
| --- | --- |
| `uuid` | `VARCHAR` |
| `model` | `VARCHAR` |
| `dim` | `INTEGER` |
| `embedding` | `FLOAT[1024]` |
| `embedded_at` | `TIMESTAMP WITH TIME ZONE` |

```sql
SELECT * FROM message_embeddings ORDER BY embedded_at DESC LIMIT 10
```

### `user_steps`

Requires `core`. Every user-role step with its author: human, `stop_hook`, `task_notification`, harness, or `audit_prompt`.

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `step_id` | `BIGINT` |
| `ts` | `TIMESTAMP` |
| `uuid` | `VARCHAR` |
| `is_sidechain` | `BOOLEAN` |
| `is_compact_summary` | `BOOLEAN` |
| `author` | `VARCHAR` |
| `message` | `VARCHAR` |
| `origin` | `VARCHAR` |
| `is_meta` | `BOOLEAN` |

```sql
SELECT * FROM user_steps ORDER BY ts DESC LIMIT 10
```

### `human_turns`

Requires `core`. Main-chain user steps a human wrote; the rate macros count these.

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `step_id` | `BIGINT` |
| `ts` | `TIMESTAMP` |
| `uuid` | `VARCHAR` |
| `message` | `VARCHAR` |

```sql
SELECT * FROM human_turns ORDER BY ts DESC LIMIT 10
```

### `session_outcomes`

Requires `core`. Deterministic per-session outcome.

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `kind` | `VARCHAR` |
| `outcome` | `VARCHAR` |
| `human_turns` | `BIGINT` |
| `interrupts` | `BIGINT` |
| `reviewer_blocks` | `BIGINT` |

```sql
SELECT * FROM session_outcomes LIMIT 10
```

### `atif_sessions`

Requires `core`. ATIF v2 spine: one row per session record a document carried (a standalone run has none).

| Column | Type |
| --- | --- |
| `schema_version` | `VARCHAR` |
| `session_id` | `VARCHAR` |
| `title` | `VARCHAR` |
| `principal` | `STRUCT(...)` |
| `start_time` | `TIMESTAMP WITH TIME ZONE` |
| `end_time` | `TIMESTAMP WITH TIME ZONE` |
| `final_metrics` | `STRUCT(...)` |
| `tags` | `VARCHAR[]` |
| `extensions` | `JSON` |
| `corpus` | `VARCHAR` |
| `lake_session_id` | `VARCHAR` |

```sql
SELECT * FROM atif_sessions ORDER BY start_time DESC LIMIT 10
```

### `atif_trajectories`

Requires `core`. ATIF v2 spine: one row per trajectory: a root run, a subagent, a fork, a retry.

| Column | Type |
| --- | --- |
| `schema_version` | `VARCHAR` |
| `session_id` | `VARCHAR` |
| `trajectory_id` | `VARCHAR` |
| `version` | `VARCHAR` |
| `parent_trajectory_id` | `VARCHAR` |
| `parent_reason` | `VARCHAR` |
| `parent_event_id` | `VARCHAR` |
| `parent_action_id` | `VARCHAR` |
| `parent_step_id` | `BIGINT` |
| `parent_steps_excluded` | `BOOLEAN` |
| `ancestor_trajectory_ids` | `VARCHAR[]` |
| `child_trajectory_ids` | `VARCHAR[]` |
| `trajectory_depth` | `BIGINT` |
| `title` | `VARCHAR` |
| `principal` | `STRUCT(...)` |
| `status` | `VARCHAR` |
| `error` | `STRUCT(...)` |
| `agent` | `STRUCT(...)` |
| `environments` | `STRUCT(...)[]` |
| `final_metrics` | `STRUCT(...)` |
| `start_time` | `TIMESTAMP WITH TIME ZONE` |
| `end_time` | `TIMESTAMP WITH TIME ZONE` |
| `step_count` | `BIGINT` |
| `first_step_id` | `BIGINT` |
| `tags` | `VARCHAR[]` |
| `notes` | `VARCHAR` |
| `modified_fields` | `JSON` |
| `extensions` | `JSON` |
| `corpus` | `VARCHAR` |
| `lake_session_id` | `VARCHAR` |

```sql
SELECT * FROM atif_trajectories ORDER BY start_time DESC LIMIT 10
```

### `atif_steps`

Requires `core`. ATIF v2 spine: one row per step, keyed (`trajectory_id`, `step_id`).

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `trajectory_id` | `VARCHAR` |
| `step_id` | `BIGINT` |
| `event_ids` | `VARCHAR[]` |
| `original_trajectory_id` | `VARCHAR` |
| `original_trajectory_reason` | `VARCHAR` |
| `start_time` | `TIMESTAMP WITH TIME ZONE` |
| `end_time` | `TIMESTAMP WITH TIME ZONE` |
| `source` | `VARCHAR` |
| `agent_name` | `VARCHAR` |
| `model` | `STRUCT(...)` |
| `compaction` | `STRUCT(...)` |
| `content_text` | `VARCHAR` |
| `content_reasoning` | `VARCHAR` |
| `content` | `STRUCT(...)[]` |
| `citations` | `STRUCT(...)[]` |
| `error` | `STRUCT(...)` |
| `stop_reason` | `VARCHAR` |
| `metrics` | `STRUCT(...)` |
| `modified_fields` | `JSON` |
| `extensions` | `JSON` |
| `corpus` | `VARCHAR` |
| `lake_session_id` | `VARCHAR` |

```sql
SELECT * FROM atif_steps ORDER BY start_time DESC LIMIT 10
```

### `atif_actions`

Requires `core`. ATIF v2 spine: one row per action (a tool call with its output), keyed (`trajectory_id`, `action_id`), `action_index` its place in the step.

| Column | Type |
| --- | --- |
| `action_id` | `VARCHAR` |
| `session_id` | `VARCHAR` |
| `trajectory_id` | `VARCHAR` |
| `step_id` | `BIGINT` |
| `action_index` | `BIGINT` |
| `original_trajectory_id` | `VARCHAR` |
| `event_ids` | `VARCHAR[]` |
| `parent_action_id` | `VARCHAR` |
| `executor` | `VARCHAR` |
| `environment_name` | `VARCHAR` |
| `task_id` | `VARCHAR` |
| `task_detached` | `BOOLEAN` |
| `type` | `VARCHAR` |
| `errored` | `BOOLEAN` |
| `error` | `STRUCT(...)` |
| `name` | `VARCHAR` |
| `uri` | `VARCHAR` |
| `arguments` | `JSON` |
| `approval` | `STRUCT(...)` |
| `output_text` | `VARCHAR` |
| `output` | `STRUCT(...)[]` |
| `canonical` | `STRUCT(...)` |
| `model` | `STRUCT(...)` |
| `metrics` | `STRUCT(...)` |
| `start_time` | `TIMESTAMP WITH TIME ZONE` |
| `end_time` | `TIMESTAMP WITH TIME ZONE` |
| `modified_fields` | `JSON` |
| `extensions` | `JSON` |
| `corpus` | `VARCHAR` |
| `lake_session_id` | `VARCHAR` |

```sql
SELECT * FROM atif_actions ORDER BY start_time DESC LIMIT 10
```

### `atif_extensions`

Requires `core`. One row per top-level extension record of an ATIF v2 document, keyed by namespace, plus one per value the typed spine tables have no column for (namespace io.github.laithalsaadoon.atif-sql.unmapped).

| Column | Type |
| --- | --- |
| `schema_version` | `VARCHAR` |
| `session_id` | `VARCHAR` |
| `trajectory_id` | `VARCHAR` |
| `extension_index` | `BIGINT` |
| `namespace` | `VARCHAR` |
| `data` | `JSON` |
| `corpus` | `VARCHAR` |
| `lake_session_id` | `VARCHAR` |

```sql
SELECT * FROM atif_extensions LIMIT 10
```

### `session_classifications`

Requires `analytics`. LLM session labels: work category and goal.

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `work_category` | `VARCHAR` |
| `goal` | `VARCHAR` |
| `confidence` | `FLOAT` |
| `classified_at` | `TIMESTAMP WITH TIME ZONE` |
| `autonomy_tier` | `VARCHAR` |
| `success` | `VARCHAR` |
| `category` | `VARCHAR` |

```sql
SELECT * FROM session_classifications ORDER BY classified_at DESC LIMIT 10
```

### `session_goals`

Requires `analytics`. Session goal text plus confidence (`session_classifications` projection).

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `goal` | `VARCHAR` |
| `confidence` | `FLOAT` |
| `classified_at` | `TIMESTAMP WITH TIME ZONE` |

```sql
SELECT * FROM session_goals ORDER BY classified_at DESC LIMIT 10
```

### `session_conflicts`

Requires `analytics`. LLM-detected agent/user conflicts per session.

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `turn_a_uuid` | `VARCHAR` |
| `turn_b_uuid` | `VARCHAR` |
| `conflict_kind` | `VARCHAR` |
| `severity` | `VARCHAR` |
| `agent_position` | `VARCHAR` |
| `user_position` | `VARCHAR` |
| `confidence` | `DOUBLE` |
| `detected_at` | `TIMESTAMP WITH TIME ZONE` |

```sql
SELECT * FROM session_conflicts ORDER BY detected_at DESC LIMIT 10
```

### `conflicts_summary`

Requires `analytics`. Conflict counts per session.

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `conflict_count` | `BIGINT` |

```sql
SELECT * FROM conflicts_summary LIMIT 10
```

### `user_friction`

Requires `analytics`. Labeled user friction moments (a correction or confusion, for example).

| Column | Type |
| --- | --- |
| `uuid` | `VARCHAR` |
| `session_id` | `VARCHAR` |
| `ts` | `TIMESTAMP WITH TIME ZONE` |
| `text_snippet` | `VARCHAR` |
| `label` | `VARCHAR` |
| `rationale` | `VARCHAR` |
| `source` | `VARCHAR` |
| `confidence` | `FLOAT` |
| `classified_at` | `TIMESTAMP WITH TIME ZONE` |

```sql
SELECT * FROM user_friction ORDER BY ts DESC LIMIT 10
```

### `perceived_errors`

Requires `analytics`. User-perceived agent errors (7 signals), uuid-anchored with evidence.

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `turn_uuid` | `VARCHAR` |
| `signal` | `VARCHAR` |
| `severity` | `VARCHAR` |
| `evidence` | `VARCHAR` |
| `agent_error_summary` | `VARCHAR` |
| `confidence` | `DOUBLE` |
| `detected_at` | `TIMESTAMP WITH TIME ZONE` |

```sql
SELECT * FROM perceived_errors ORDER BY detected_at DESC LIMIT 10
```

### `perceived_summary`

Requires `analytics`. Per-session perceived-error summary: count, max severity, signals.

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `n_errors` | `BIGINT` |
| `max_severity` | `VARCHAR` |
| `signals` | `VARCHAR[]` |

```sql
SELECT * FROM perceived_summary LIMIT 10
```

### `session_narration`

Requires `analytics`. Plain-language narration of a session, one row per window of steps: intent, actions, outcome.

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `agent_id` | `VARCHAR` |
| `window_index` | `INTEGER` |
| `first_step_uuid` | `VARCHAR` |
| `last_step_uuid` | `VARCHAR` |
| `started_at` | `TIMESTAMP WITH TIME ZONE` |
| `ended_at` | `TIMESTAMP WITH TIME ZONE` |
| `step_count` | `INTEGER` |
| `boundary` | `VARCHAR` |
| `intent` | `VARCHAR` |
| `actions` | `VARCHAR` |
| `outcome` | `VARCHAR` |
| `model_id` | `VARCHAR` |
| `prompt_digest` | `VARCHAR` |
| `narrated_at` | `TIMESTAMP WITH TIME ZONE` |
| `first_step_id` | `BIGINT` |
| `last_step_id` | `BIGINT` |

```sql
SELECT * FROM session_narration ORDER BY started_at DESC LIMIT 10
```

### `session_stories`

Requires `analytics`. One short story per narrated session, folded from its main-chain window narrations and its subagents' digests.

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `story` | `VARCHAR` |
| `window_count` | `INTEGER` |
| `step_count` | `INTEGER` |
| `subagent_count` | `INTEGER` |
| `subagent_window_count` | `INTEGER` |
| `first_step_uuid` | `VARCHAR` |
| `last_step_uuid` | `VARCHAR` |
| `started_at` | `TIMESTAMP WITH TIME ZONE` |
| `ended_at` | `TIMESTAMP WITH TIME ZONE` |
| `model_id` | `VARCHAR` |
| `prompt_digest` | `VARCHAR` |
| `narrated_at` | `TIMESTAMP WITH TIME ZONE` |
| `first_step_id` | `BIGINT` |
| `last_step_id` | `BIGINT` |

```sql
SELECT * FROM session_stories ORDER BY started_at DESC LIMIT 10
```

### `subagent_stories`

Requires `analytics`. One short story per narrated subagent, folded from the windows of its own steps, plus digest (two to four sentences: what it was asked, did and returned) and returned (whether the launching transcript shows it coming back).

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `agent_id` | `VARCHAR` |
| `story` | `VARCHAR` |
| `digest` | `VARCHAR` |
| `returned` | `BOOLEAN` |
| `window_count` | `INTEGER` |
| `step_count` | `INTEGER` |
| `first_step_uuid` | `VARCHAR` |
| `last_step_uuid` | `VARCHAR` |
| `started_at` | `TIMESTAMP WITH TIME ZONE` |
| `ended_at` | `TIMESTAMP WITH TIME ZONE` |
| `model_id` | `VARCHAR` |
| `prompt_digest` | `VARCHAR` |
| `narrated_at` | `TIMESTAMP WITH TIME ZONE` |
| `first_step_id` | `BIGINT` |
| `last_step_id` | `BIGINT` |

```sql
SELECT * FROM subagent_stories ORDER BY started_at DESC LIMIT 10
```

### `session_findings`

Requires `analytics`. Where the agent fell short in a session, one row per finding from the review stage.

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `agent_id` | `VARCHAR` |
| `window_index` | `INTEGER` |
| `first_step_uuid` | `VARCHAR` |
| `last_step_uuid` | `VARCHAR` |
| `heading` | `VARCHAR` |
| `expected` | `VARCHAR` |
| `actual` | `VARCHAR` |
| `evidence_step_uuids` | `VARCHAR[]` |
| `evidence_quotes` | `VARCHAR[]` |
| `finding_key` | `VARCHAR` |
| `route` | `VARCHAR` |
| `model_id` | `VARCHAR` |
| `prompt_digest` | `VARCHAR` |
| `rubric_digest` | `VARCHAR` |
| `reviewed_at` | `TIMESTAMP WITH TIME ZONE` |

```sql
SELECT * FROM session_findings ORDER BY reviewed_at DESC LIMIT 10
```

### `session_reviews`

Requires `analytics`. One row each time the review stage read a session.

| Column | Type |
| --- | --- |
| `session_id` | `VARCHAR` |
| `route` | `VARCHAR` |
| `status` | `VARCHAR` |
| `windows_offered` | `INTEGER` |
| `windows_opened` | `INTEGER` |
| `steps_read` | `INTEGER` |
| `calls` | `INTEGER` |
| `findings` | `INTEGER` |
| `dropped` | `INTEGER` |
| `dropped_reasons` | `VARCHAR` |
| `first_step_uuid` | `VARCHAR` |
| `last_step_uuid` | `VARCHAR` |
| `model_id` | `VARCHAR` |
| `prompt_digest` | `VARCHAR` |
| `rubric_digest` | `VARCHAR` |
| `reviewed_at` | `TIMESTAMP WITH TIME ZONE` |

```sql
SELECT * FROM session_reviews ORDER BY reviewed_at DESC LIMIT 10
```

## Macros

A table macro is called as `SELECT * FROM name(...)` and a scalar macro as
`SELECT name(...)`. A parameter written `name := NULL` is optional: leave it out, or
pass it by name, as in `search_text('lake rebuild', 10, since_ts := ago('7 days'))`.

| Macro | Kind | Requires | What it returns |
| --- | --- | --- | --- |
| [`ago(interval_text)`](#ago) | scalar | `core` | Timestamp N ago; use in filters like WHERE ts >= ago('7 days'). |
| [`model_used(sid)`](#model_used) | scalar | `core` | Model name one session used. |
| [`cost_estimate(sid)`](#cost_estimate) | table | `core` | Estimated USD cost of one session from token counts and pricing, as (`est_cost_usd`, `priced_steps`, `unpriced_steps`). |
| [`tool_rank(last_n_days)`](#tool_rank) | table | `core` | Tool call counts over the last N days, most used first. |
| [`todo_velocity(sid)`](#todo_velocity) | scalar | `core` | Completed-to-distinct-subject todo ratio for one session. |
| [`subagent_fanout(sid)`](#subagent_fanout) | scalar | `core` | Number of Task/Agent subagent launches in one session. |
| [`semantic_search(query_vec, k)`](#semantic_search) | table | `vss` | Top-k nearest steps by cosine over `message_embeddings`; sim and distance are the two halves of one metric (distance = 1 - sim). |
| [`skill_rank(last_n_days)`](#skill_rank) | table | `core` | Skills and slash commands ranked by use over the last N days. |
| [`skill_source_mix(last_n_days)`](#skill_source_mix) | table | `core` | Per skill: tool vs slash-command invocation counts (non-builtin). |
| [`step_author(src, msg)`](#step_author) | scalar | `core` | The author of a user-role step by the prefix rules (human, `stop_hook`, `task_notification`, harness, or `audit_prompt`), and NULL for a step in any other role. |
| [`transcript(sid, from_step, to_step)`](#transcript) | table | `core` | The steps of one session in order with the tool calls and tool results of each. |
| [`find_text(terms, match_any, as_regex, surfaces, since_ts, until_ts, only_session)`](#find_text) | table | `core` | Keyword search over step messages, tool call arguments, and tool result content, one row per matching text. |
| [`session_briefs(sids)`](#session_briefs) | table | `core` | One line per session id in the list, newest first. |
| [`search_text(query_text, top_k, surfaces := NULL, since_ts := NULL, until_ts := NULL, only_session := NULL, excluded_kinds := NULL, pool := NULL)`](#search_text) | table | `text` | Ranked full-text search over step messages, tool call arguments, and tool results. |
| [`hybrid_search(query_text, query_vec, top_k, surfaces := NULL, since_ts := NULL, until_ts := NULL, only_session := NULL, excluded_kinds := NULL, pool := NULL, min_sim := NULL)`](#hybrid_search) | table | `text+vss` | The lexical ranking and the dense ranking of one search, fused by rank. |
| [`work_mix(since_days)`](#work_mix) | table | `analytics` | Work-category counts over the last N days. |
| [`friction_counts(since_days)`](#friction_counts) | table | `analytics` | Counts per friction label over the last N days (NULL = full corpus). |
| [`friction_rate(since_days)`](#friction_rate) | table | `analytics` | Per-session friction hits vs human turn count. |
| [`friction_examples(label_name, n)`](#friction_examples) | table | `analytics` | Top-N example user messages for one friction label. |
| [`conflicts_over_time(since_days)`](#conflicts_over_time) | table | `analytics` | Conflicts on the conversation-time axis over the last N days. |
| [`perceived_counts(since_days)`](#perceived_counts) | table | `analytics` | Counts per perceived-error signal over the last N days. |
| [`perceived_rate(since_days)`](#perceived_rate) | table | `analytics` | Per-session perceived-error pressure vs human turn count. |
| [`perceived_examples(signal_name, n)`](#perceived_examples) | table | `analytics` | Top-N evidence quotes for one perceived-error signal. |

### `ago`

`ago(interval_text)` is a scalar macro. Requires `core`. Timestamp N ago; use in filters like WHERE ts >= ago('7 days').

```sql
SELECT ago('7 days') AS ago
```

### `model_used`

`model_used(sid)` is a scalar macro. Requires `core`. Model name one session used.

```sql
SELECT model_used((SELECT session_id FROM sessions LIMIT 1)) AS model_used
```

### `cost_estimate`

`cost_estimate(sid)` is a table macro. Requires `core`. Estimated USD cost of one session from token counts and pricing, as (`est_cost_usd`, `priced_steps`, `unpriced_steps`).

```sql
SELECT * FROM cost_estimate((SELECT session_id FROM sessions LIMIT 1)) LIMIT 10
```

### `tool_rank`

`tool_rank(last_n_days)` is a table macro. Requires `core`. Tool call counts over the last N days, most used first.

```sql
SELECT * FROM tool_rank(30) LIMIT 10
```

### `todo_velocity`

`todo_velocity(sid)` is a scalar macro. Requires `core`. Completed-to-distinct-subject todo ratio for one session.

```sql
SELECT todo_velocity((SELECT session_id FROM sessions LIMIT 1)) AS todo_velocity
```

### `subagent_fanout`

`subagent_fanout(sid)` is a scalar macro. Requires `core`. Number of Task/Agent subagent launches in one session.

```sql
SELECT subagent_fanout((SELECT session_id FROM sessions LIMIT 1)) AS subagent_fanout
```

### `semantic_search`

`semantic_search(query_vec, k)` is a table macro. Requires `vss`. Top-k nearest steps by cosine over `message_embeddings`; sim and distance are the two halves of one metric (distance = 1 - sim).

```sql
SELECT * FROM semantic_search((SELECT list_transform(me.embedding, lambda v: (v / sqrt(list_sum(list_transform(me.embedding, lambda x: x::DOUBLE * x))))::FLOAT) FROM message_embeddings me LIMIT 1), 10) LIMIT 10
```

### `skill_rank`

`skill_rank(last_n_days)` is a table macro. Requires `core`. Skills and slash commands ranked by use over the last N days.

```sql
SELECT * FROM skill_rank(30) LIMIT 10
```

### `skill_source_mix`

`skill_source_mix(last_n_days)` is a table macro. Requires `core`. Per skill: tool vs slash-command invocation counts (non-builtin).

```sql
SELECT * FROM skill_source_mix(30) LIMIT 10
```

### `step_author`

`step_author(src, msg)` is a scalar macro. Requires `core`. The author of a user-role step by the prefix rules (human, `stop_hook`, `task_notification`, harness, or `audit_prompt`), and NULL for a step in any other role.

```sql
SELECT step_author('user', 'Stop hook feedback: the claim has no evidence') AS step_author
```

### `transcript`

`transcript(sid, from_step, to_step)` is a table macro. Requires `core`. The steps of one session in order with the tool calls and tool results of each.

```sql
SELECT * FROM transcript((SELECT session_id FROM sessions LIMIT 1), 1, 30) LIMIT 10
```

### `find_text`

`find_text(terms, match_any, as_regex, surfaces, since_ts, until_ts, only_session)` is a table macro. Requires `core`. Keyword search over step messages, tool call arguments, and tool result content, one row per matching text.

```sql
SELECT * FROM find_text(['error', 'timeout'], false, false, ['message', 'arguments', 'results'], ago('30 days'), NULL, NULL) LIMIT 10
```

### `session_briefs`

`session_briefs(sids)` is a table macro. Requires `core`. One line per session id in the list, newest first.

```sql
SELECT * FROM session_briefs((SELECT list(session_id) FROM (SELECT session_id FROM sessions ORDER BY started_at DESC LIMIT 5))) LIMIT 10
```

### `search_text`

`search_text(query_text, top_k, surfaces := NULL, since_ts := NULL, until_ts := NULL, only_session := NULL, excluded_kinds := NULL, pool := NULL)` is a table macro. Requires `text`. Ranked full-text search over step messages, tool call arguments, and tool results.

```sql
SELECT * FROM search_text('error reading the config file', 10) LIMIT 10
```

### `hybrid_search`

`hybrid_search(query_text, query_vec, top_k, surfaces := NULL, since_ts := NULL, until_ts := NULL, only_session := NULL, excluded_kinds := NULL, pool := NULL, min_sim := NULL)` is a table macro. Requires `text+vss`. The lexical ranking and the dense ranking of one search, fused by rank.

```sql
SELECT * FROM hybrid_search('error reading the config file', (SELECT list_transform(me.embedding, lambda v: (v / sqrt(list_sum(list_transform(me.embedding, lambda x: x::DOUBLE * x))))::FLOAT) FROM message_embeddings me LIMIT 1), 10) LIMIT 10
```

### `work_mix`

`work_mix(since_days)` is a table macro. Requires `analytics`. Work-category counts over the last N days.

```sql
SELECT * FROM work_mix(30) LIMIT 10
```

### `friction_counts`

`friction_counts(since_days)` is a table macro. Requires `analytics`. Counts per friction label over the last N days (NULL = full corpus).

```sql
SELECT * FROM friction_counts(30) LIMIT 10
```

### `friction_rate`

`friction_rate(since_days)` is a table macro. Requires `analytics`. Per-session friction hits vs human turn count.

```sql
SELECT * FROM friction_rate(30) LIMIT 10
```

### `friction_examples`

`friction_examples(label_name, n)` is a table macro. Requires `analytics`. Top-N example user messages for one friction label.

```sql
SELECT * FROM friction_examples('correction', 10) LIMIT 10
```

### `conflicts_over_time`

`conflicts_over_time(since_days)` is a table macro. Requires `analytics`. Conflicts on the conversation-time axis over the last N days.

```sql
SELECT * FROM conflicts_over_time(30) LIMIT 10
```

### `perceived_counts`

`perceived_counts(since_days)` is a table macro. Requires `analytics`. Counts per perceived-error signal over the last N days.

```sql
SELECT * FROM perceived_counts(30) LIMIT 10
```

### `perceived_rate`

`perceived_rate(since_days)` is a table macro. Requires `analytics`. Per-session perceived-error pressure vs human turn count.

```sql
SELECT * FROM perceived_rate(30) LIMIT 10
```

### `perceived_examples`

`perceived_examples(signal_name, n)` is a table macro. Requires `analytics`. Top-N evidence quotes for one perceived-error signal.

```sql
SELECT * FROM perceived_examples('correction', 10) LIMIT 10
```

## Hops

A hop picks one row of an object and reads the steps that row points at through
`transcript`, in one statement. It is what `atif-sql find` or `atif-sql search`
followed by `atif-sql read` does, written as SQL.

### `find_text_to_transcript`

Requires `core`. From a keyword hit to what happened around it.

```sql
WITH picked AS MATERIALIZED (SELECT * FROM find_text(['error', 'timeout'], false, false, ['message', 'arguments', 'results'], ago('30 days'), NULL, NULL) ORDER BY terms_matched DESC, ts DESC LIMIT 1) SELECT * FROM transcript((SELECT session_id FROM picked), (SELECT step_id - 2 FROM picked), (SELECT step_id + 2 FROM picked))
```

### `search_text_to_transcript`

Requires `text`. From a ranked hit to what happened around it.

```sql
WITH picked AS MATERIALIZED (SELECT * FROM search_text('error reading the config file', 10) ORDER BY score DESC LIMIT 1) SELECT * FROM transcript((SELECT session_id FROM picked), (SELECT step_id - 2 FROM picked), (SELECT step_id + 2 FROM picked))
```

### `session_stories_to_transcript`

Requires `analytics`. From a story to the steps it tells: the newest session story, then the steps from its `first_step_id` to its `last_step_id`.

```sql
WITH picked AS MATERIALIZED (SELECT * FROM session_stories ORDER BY started_at DESC LIMIT 1) SELECT * FROM transcript((SELECT session_id FROM picked), (SELECT first_step_id FROM picked), (SELECT last_step_id FROM picked))
```

## See also

- [CLI](cli.md)
- [Configuration](configuration.md)

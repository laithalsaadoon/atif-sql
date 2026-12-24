# atif-sql inter-package contract (v1)

Binding for all packages. Orchestrator-owned; change only via this file.

This file binds the corpus layout, the enrichment pass, the
transcript-derived view/macro surface, the analytics output layout, and the CLI
shapes below (the cron lanes' names included). The model registry, the prompts, and the lanes' schedule and script have no binding
file: `docs/CONTRACT-V2.md` is the instruction they were first built from, kept as history.

## Scope: the transcript-derived surface
The 21 core views (VIEW_NAMES in atif_duck.domain.catalog, less message_embeddings): sessions, steps,
messages, tool_calls, tool_results, todo_events, todo_state_current, subagent_spawns, subagent_steps,
subagents, images, task_creations, task_updates, tasks_state_current, skill_invocations, skill_usage,
loss_reports, session_events, user_steps, human_turns, session_outcomes + the 12 core macros (MACRO_NAMES,
less semantic_search): ago, model_used, cost_estimate, tool_rank, todo_velocity, subagent_fanout,
skill_rank, skill_source_mix, step_author, transcript, find_text, session_briefs; every CLI command below.
message_embeddings and semantic_search are VSS: shipped, listed by `atif-sql schema`, and specified by
the code and the pages under docs/reference/, not here. The analytics pipelines are bound only as far as the
"Analytics outputs" section goes: the files they write and the views over them. Lean
proofs are out of scope for the workspace.

## Materialized corpus layout (atif-corpus writes, atif-duck reads)
```text
<corpus_root>/                     # default: ~/.atif-sql/corpus/<corpus-slug>/
  sessions/<session_id>/
    trajectory.atif.jsonl.zst      # the session as one ATIF v2 trajectories document
                                   #  (NDJSON, `meta` first; `session`, `trajectory`,
                                   #  `step` and `extension` records), one zstd frame
                                   #  with its content size in the header. materialize
                                   #  and `atif-sql ingest` write it; the loss report is
                                   #  also an `extension` record in it. The ATIF v2
                                   #  events document is not stored (`atif-sql export
                                   #  --to atif-events` makes it from source/)
    trajectory.json.zst            # INSTEAD, in a session an earlier version stored and
                                   #  no pass has converted since: one ATIF v1 trajectory,
                                   #  compact JSON. Read as it is; nothing writes it
    loss_report.json               # atif_converter LossReport.to_json()
    edges.jsonl.zst                # one line per RAW record: {uuid, parent_uuid,
                                   #  message_id, type, ts, is_sidechain,
                                   #  is_compact_summary, source_file, tool_use_ids: [..]}
    session_events.jsonl.zst       # one line per KEPT non-message record: {seq, ts,
                                   #  event_type, subtype, uuid, parent_uuid,
                                   #  tool_use_id, is_sidechain, source_file, payload,
                                   #  payload_bytes, payload_truncated}; may be empty
    meta.json                      # {session_id, source_mtime_ns, source_files: [...],
                                   #  harbor_version, converter_version, converter_schema,
                                   #  materialized_at,
                                   #  agent, source_present, source_removed_at?,
                                   #  source_archive?, atif_findings?, atif_sdk_version?,
                                   #  columnar_schema? (old layout)}
                                   #  harbor_version: the harbor release the vendored
                                   #  ATIF v1 models match; it says nothing about the
                                   #  stored document, whose `meta` record names its
                                   #  own version. atif_findings: {rule: count}, the
                                   #  validator warnings the document was stored with.
                                   #  atif_sdk_version: the release of the official
                                   #  `atif` SDK that consolidated and validated the
                                   #  stored document (the release stamped into its
                                   #  built-in canonical overlays). Provenance, never
                                   #  compared: a patch release of the SDK re-converts
                                   #  nothing
    source/<path>.zst              # raw source archive: one zstd file per source file,
                                   #  <path> relative to the main transcript's parent
    (old layout only, until `atif-sql corpus slim` compresses it:)
    trajectory.json, edges.jsonl, session_events.jsonl   # the same files, plain
    session.parquet, steps.parquet, tool_calls.parquet,  # per-session columnar
    tool_results.parquet, session_events.parquet         #  artifacts; nothing reads them
  blobs/sha256/<ab>/<sha256>.<ext> # inline attachments (images, PDFs), content-addressed,
                                   #  shared by every session, written 0444
  watermark.json                   # {path: mtime_ns} across source corpus
  empty_sessions.json              # {session_id: {converter_schema, ...}} for
                                   #  transcripts with nothing to convert
  sink_pending.json                # {session_ids: [...]}: sessions the SessionSink
                                   #  hasn't taken yet; absent when none are pending.
                                   #  `atif-sql ingest` keeps the same list for the
                                   #  corpus it writes
  .ingest.lock                     # empty; the runs of `atif-sql ingest` into this corpus
                                   #  take turns on it, so two at once keep each other's
                                   #  sessions and each other's entries in the list above

<lake_root>/                       # default: ~/.atif-sql/lake/ (ATIF_SQL_LAKE_ROOT)
  catalog.duckdb                   # the writer's DuckLake catalog
  catalog.reader.duckdb            # read-only (0444) copy the writer publishes after each write
  data/main/<table>/agent=<agent>/corpus=<corpus>/[year=<y>/month=<m>/]*.parquet
                                   # <table>: sessions, trajectories, steps, actions and
                                   #  extensions (the ATIF v2 spine), session_events,
                                   #  edges, loss_reports, session_meta
<lake_root>.lock                   # the writer's flock, beside the root
```

- corpus-slug: a slug of the source root path; it IS the on-disk dir name.
  Two keys are reserved and not hashed: `default` names the `~/.claude` root
  and `codex` names the Codex CLI corpus.
- session_id boundary: the id comes from the transcript filename and is the
  one piece of outside text that becomes a corpus path. It must match
  `^[A-Za-z0-9][A-Za-z0-9._-]*$` and be at most 255 characters (every id
  Claude Code and Codex produce does). The scanner skips a transcript whose
  id fails, logs the reason, and reports it under `rejected` /
  `rejected_session_ids`; nothing from it is written, and a corpus dir an
  older version wrote under such a name is left alone, never marked.
  atif-duck applies the SAME rule before it builds any path: a session dir
  whose name fails registers nothing and is reported in
  `RawSources.rejected_session_ids`. The pattern lives once per package
  (`atif_corpus.domain.session_id`, `atif_duck.domain.session_id`), twinned
  the way `AgentSource` is, with a test on each side pinning the other's copy.
- meta.agent: the AgentSource value ("claude-code" or "codex") the session was
  materialized from. A corpus written before this key existed reads as NULL in
  SQL and is still valid; nothing may require it to be present.
- One corpus holds ONE agent, and meta.agent is the DISCRIMINATOR that enforces
  it: materialize reads it before marking any session and before any write, and
  a disagreement fails the pass (exit 78) with nothing touched. A meta.json with
  no agent key answers claude-code, because no corpus predating Codex support
  can hold Codex sessions. Per-agent default roots keep the two apart without
  anyone thinking about it; an explicit corpus_root is what this guard covers.
- Source discovery MUST include subagents/agent-*.jsonl AND
  subagents/workflows/wf_*/agent-*.jsonl (and any deeper future nesting: use
  rglob over the session dir filtered to *.jsonl, excluding *.meta.json).
  The converter reads the agent-*.meta.json sidecars itself, in the same
  single pass as the transcripts (fingerprinted and re-checked the same way,
  and archived by that re-check), for subagent linkage; they carry no records
  and stay out of the census. The watermark also watches every *.meta.json
  under the session dir, so a sidecar that changes on its own re-materializes
  the session; meta.source_files lists them too.
  Claude Code 2.1.339 and later also write
  subagents/model-calls/calls.jsonl.record (every release tried from 2.1.339
  to 2.1.358 wrote it for a session that compacted; no release note names
  it): the request, the prompt, the stop reason, and the token usage of each
  model call the session made outside its main thread. Its suffix keeps it
  out of the *.jsonl readers on purpose here: read as a transcript, its
  prompt record would become a step of a subagent that never ran. Whether
  a model call other than the summary request of a compaction writes the
  file is not established. The converter lists every *.jsonl.record under the
  session dir by name and never opens one, loss_report.gaps_observed names
  model_call_records_unread for the session, the watermark watches the same
  *.jsonl.record files (meta.source_files lists them), and the source
  archive keeps them like every other file under the session dir. No step
  carries the tokens of those calls, so the trajectory's token sums and
  total_cost_usd leave them out. Claude Code's cost-state record counts
  them (in a 2.1.346 recording its token totals are the assistant records'
  usage plus the record file's), so final_metrics.extra.reported_cost_usd
  includes their cost: for a session that compacted, the two cost figures
  differ by those calls, and the record file is the only place that
  itemizes their usage.
  A session Claude Code writes when a host starts it as a named agent
  (its --agent option) can hold three things that are not read. A
  call-started record holds a tool call the CLI started: it is counted under
  its own name in loss_report.record_counts, dropped, and
  loss_report.gaps_observed names call_started_records_unread. An assistant
  record's wireToolInputs is a second copy of its tool calls' inputs, keyed
  by call id. tool_calls[].arguments is the input of the tool_use block, as
  it always was, and where a copy under wireToolInputs is another JSON value
  than the block's input for the same call, or has no tool_use block of
  that id in the same record to compare with (or wireToolInputs is not an
  object), gaps_observed names wire_tool_inputs_unread. Which of the two
  the tool ran with is not established. An agent-setting record (the name of the agent the session
  runs as) is counted under its own name and dropped. Which releases write
  the first two is not established: the released binary holds the name
  call-started from 2.1.349 and the name wireToolInputs in every release
  looked at (the oldest 2.1.330). A recording of 2.1.354, 2.1.357 or 2.1.358
  keeps a call-started record for a call that writes a file, with no agent
  named, and no recording writes wireToolInputs.
- Nothing outside sessions/<id>/ belongs to a session: materialize never
  deletes, moves or writes anything under a shared corpus directory such as
  blobs/ except to add a new blob, and the raw source archive lives only in
  sessions/<id>/source/.
- Quiescence: a session is (re)materialized when newest source mtime is at
  least quiesce_seconds old (default 300) AND either its sources moved since the
  watermark or its generation is stale (below). --force overrides the second
  half. "Now" is read after the scan, and a source mtime up to 1 s in the future
  is jitter, not a clock warning.
- Generation: meta.converter_schema is the converter's CONVERTER_SCHEMA_VERSION
  (atif_converter.domain.schema_version), and a session recording a different
  one, or none, is stale even when no source byte moved. meta.converter_version
  is the atif-sql release that converted it: provenance only. The storage
  layout is not part of the generation: a session stored the old way is as
  current as one stored compressed.
- Retention: a session is NEVER deleted. When its main transcript vanishes from
  the scan (a genuine FileNotFoundError, not a stat failure, and not during a
  pass that couldn't list a source directory), its artifacts are kept and its
  meta.json is rewritten once with source_present: false and source_removed_at
  (that pass's materialized_at). meta.source_present is true on every session
  converted from a live source; a meta.json without the key predates this
  rule and reads as present. A reappearing source is converted again from the
  live file. The report's `removed` / `removed_session_ids` are the sessions
  newly marked that pass; `retained` counts every session kept without a
  source.
- Raw source archive: every live conversion writes source/<path>.zst for each
  source file (main transcript, side-file transcripts, and every other regular
  file under the session's side dir; symlinks are skipped), from the exact bytes
  the converter parsed, staged and swapped with the other artifacts.
  meta.source_archive = {codec: "zstd", source_dir, main, files: [{path, size,
  sha256}]}, where source_dir is the main transcript's parent relative to the
  source root. A source-removed session with a stale generation is re-converted
  from its restored archive (reported as `from_archive`), keeping its original
  source_* keys and its archive. A session retained before archives existed
  keeps its artifacts and can't be re-converted.
- Empty sessions: a transcript with no convertible record is recorded in
  empty_sessions.json keyed by session id with the generation it was checked
  under; its watermark advances and it's reported as `empty`, not `failed`.
  A write to it or a new converter schema tries it again.
- Parallel convert: the convert+write stage may run across a process pool
  (--workers N, default min(8, cpu_count)). The pool changes no artifact byte:
  each worker writes the same files through the same per-session
  .staging/ dir and atomic rename, so a session is still the crash-safety
  unit, and the watermark still advances only for sessions that succeeded.
  --workers 1 is the single-process reference path.
- The validator decides what is stored: every document is checked by the
  validator of the official `atif` SDK, as `atif validate --strict` runs it,
  before it is written. An ERROR finding refuses the session (reported under
  `failed`, with the rule; the copy an earlier pass stored stays). A WARNING
  finding is stored, recorded in meta.atif_findings and reported under
  `findings` / `finding_session_ids`. Neither is silent.
- Compressed artifacts: the document, edges.jsonl and session_events.jsonl
  are stored as <name>.zst, one zstd frame each, recording the decompressed
  size in its header. A reader resolves each session's stored file: the v2
  document before an ATIF v1 trajectory.json, and compressed before plain,
  so a corpus holding sessions stored either way, in either layout (or one
  session holding both spellings, midway through `corpus slim`), reads
  through the same loader. Path columns name the logical file
  (sessions.trajectory_path is <session>/trajectory.atif.jsonl, or
  <session>/trajectory.json for a session stored as ATIF v1, whichever
  spelling is on disk).
- Columnar artifacts (old layout): an earlier materialize also wrote five
  parquet files per session, a cache of what the views computed, claimed by
  meta.columnar_schema. materialize doesn't write them and no reader opens
  them. `atif-sql status` reports how many sessions still hold them.
- corpus slim: the one operation that rewrites existing artifacts, and it
  only compresses: it never converts a session again. It compresses each
  plain JSON artifact in place (read back and compared before the plain file
  is removed, keeping its mtime), then deletes the parquet files only after
  `lake verify` for that corpus, reading every session from its stored
  document, is clean. Dry run unless --no-dry-run. It never rewrites
  meta.json.
- Blob store: the converter replaces every inline base64 attachment with the
  placeholder `[image sha256:<hash> <media_type> <n> bytes]` (`[file ...]` for
  a non-image) and hands the bytes to the writer, which stores each under
  blobs/sha256/<first two hex>/<hash>.<ext> BEFORE it swaps in the session
  that references it, so a published placeholder always resolves. The store
  is shared rather than per-session because a hash-named write is idempotent:
  a blob two sessions share is stored once, and re-converting a session
  rewrites nothing. Nothing collects blobs; an unreferenced blob
  costs space only. The hash and extension are validated before either
  becomes a path.

## Agents (atif-converter converts, atif-corpus discovers)
- AgentSource is a StrEnum in atif-converter with an AST-pinned twin in
  atif-corpus (the packages may not import each other). Its VALUES are the wire
  contract for the `--agent` spellings, harbor's Trajectory.agent.name,
  and meta.agent above.
- Claude Code layout: <source_root>/<project>/<session>.jsonl, transcript depth
  1, side files present (subagents/, *.meta.json, *.jsonl.record).
- Codex layout: $CODEX_HOME/sessions/<YYYY>/<MM>/<DD>/rollout-<ts>-<uuid>.jsonl,
  transcript depth 3, no side files. session_id is the trailing UUID of the
  rollout filename, so it survives the date nesting.
- A Codex rollout has a second on-disk form, rollout-<ts>-<uuid>.jsonl.zst in
  the same directory: the plain file's bytes as zstd (Codex writes one frame),
  which Codex's `local_thread_store_compression` feature leaves in place of a
  rollout not modified for 7 days, with the plain file's mtime (Codex 0.177.1:
  the feature is under development and off by default). It is the same
  session: the session_id, the trajectory, the loss report, and the edges
  (source_file names the plain rollout-<ts>-<uuid>.jsonl) equal the plain
  file's. While both files exist the plain one is the session and the
  compressed one is not read, as in Codex; only a regular file under the
  plain name counts, so a directory named like it hides nothing.
  meta.source_files and meta.source_archive name the file that was read, and
  the archive holds it as stored (its member is
  rollout-<ts>-<uuid>.jsonl.zst.zst). A rollout that changes form has a new
  source path, so the next pass converts it once more.
  A compressed rollout that is not zstd, holds no bytes, ends inside a frame
  (whether or not the frame declares its size), or decodes past a bound is a
  per-session conversion failure. The bounds are 1 GiB in all, 128 MiB in one
  line, 4,194,304 lines, and 16,777,216 JSON values, counted as one for each
  line plus one for each `,`, `:`, `[`, `{` and `\u` escape in it, which
  covers every member, element and key the line can parse to, JSON carried
  inside its strings included. Claude
  Code has no compressed form: a <session>.jsonl.zst there is not a
  transcript.
- One Codex rollout converts to one trajectory, by construction: the converter
  reads the one file it is given. A Codex sub-agent writes a rollout of its
  own, so it is a session of its own; the subagents view lists it under the
  session that spawned it (session_id is the direct parent, agent_id the
  sub-agent's own session id, link_source is "session_meta" and spawn_depth
  is the depth its rollout states). A sub-agent spawned by a sub-agent is
  listed under that sub-agent's session, not under the root.
- Codex fidelity gaps are their own enum (CodexFidelityGap), all values
  namespaced `codex_*` so one loss_report.gaps_observed array can carry both
  agents' gaps without collision.
- Codex images kept outside the rollout: Codex 0.180.0 can keep a rollout's
  images in a store of its own, <codex home>/rollout-images/images_1.sqlite
  (the rollout_image_blobs feature, which that release marks as under
  development and leaves off by default). The record then holds a small
  stand-in picture that reads "Image unavailable" where the image was, and
  the rollout line lists the stored image in a top-level images member (a
  pointer to the member, a digest, the data URL prefix, the dimensions).
  atif-sql reads the rollout and never that store: the image such a step or
  tool result carries, and its blob, is the stand-in. The loss report of the
  stored document names codex_images_stored_outside_rollout, and the
  trajectory states how many images the rollout's own records list, as
  stored_image_count under extensions["io.github.laithalsaadoon.atif-sql"]
  (domain.codex_fidelity.stored_image_count). No view has a column for the
  number: atif_trajectories.extensions holds it, and
  loss_reports.gaps_observed names the session. The ATIF v1 conversion
  reports neither. A rollout whose images are all inline lists none and
  reports no such loss.

## Converter (atif-converter owns the conversion; harbor's ATIF models are the contract)
What materialize stores and `convert` prints is the ATIF v2 trajectories
document the v2 use cases write (`atif_converter.application.emit_claude_code`
and `emit_codex`): the raw records are mapped to ATIF v2 events, and the
official `atif` SDK consolidates and validates them. What ATIF v2 has no
typed field for is written under
extensions["io.github.laithalsaadoon.atif-sql"] on the step, action,
trajectory or session it describes, and the loss report is the extension record
"io.github.laithalsaadoon.atif-sql.loss_report" of the document. The numbered items below
bind the ATIF v1 conversion (convert_and_audit, convert_codex_and_audit),
which stays importable and tested, and which materialize does not call.
Items 1 and 3 (side-file discovery, and the census, edges, and session
events) hold for both.

0. src/ imports nothing from harbor (or litellm); both are dev dependencies.
   The ATIF data classes (harbor.models.trajectories, RFC 0001) and
   harbor.utils.trajectory_validator are vendored from harbor 0.31.0
   (Apache-2.0) as atif_converter.domain.atif and held to upstream by a
   conformance test. The raw-JSONL -> Trajectory conversion for both agents is
   ours, ported from harbor and held to PARITY with harbor 0.31.0 by an oracle in
   atif-converter's tests: frozen goldens per synthetic fixture, plus a
   live-corpus diff.
1. Side-file discovery: every *.jsonl under <session-stem>/ (including
   workflow-nested subagents/workflows/wf_*/agent-*.jsonl, which harbor's own
   discovery cannot see) is read, and named with its nested path parts joined
   by `__` so two files sharing a basename never collide.
2. Post-conversion enrichment pass over the Trajectory (pure function):
   - step.extra["source_uuids"]: list of raw record uuids contributing to the step
     (join on assistant message.id / tool_use_id; user steps via content match order).
   - step.extra["is_compact_summary"] when the source record had it.
   - On a Claude Code user step: step.extra["origin"], the kind of the source
     record's origin object as a string (human / task-notification /
     coordinator / peer), and step.extra["is_meta"] = true when the record
     carried `isMeta`. Each key is absent when the record had none. source stays
     "user"; atif-duck's user_steps.author reads the two keys to tell a
     machine-written user step from a person's.
   - trajectory.extra["cache_creation_total"] surfaced from final_metrics.extra.
   - Codex enrichment attributes agent steps by a re-derived api_call_id rather
     than by message text, because harbor drops empty text parts and an empty
     assistant message can never be placed by matching. Tool records join on
     call_id; user and system steps are positional with a text cross-check that
     stops at the first mismatch and records enrichment_truncated_at_step.
   - Attachments and typed signals (atif_converter.domain.blobs /
     domain.result_signals), both agents: inline base64 is replaced by a blob
     placeholder BEFORE conversion; after enrichment every
     observation.results[].extra may carry is_error, exit_code, interrupted
     and images, a user step's extra may carry images, every sidechain step's
     extra carries agent_id, and trajectory.extra.subagents lists each
     subagent with its parent_tool_call_id and link_source ("meta" from the
     sidecar, "tool_result" from toolUseResult.agentId). A key absent means
     the transcript did not say; nothing is guessed.
   - Codex code mode (domain.codex_nested_calls): each MCP call and command a
     code-mode exec script ran (an item_completed McpToolCall or
     CommandExecution item, attributed to the script by position) becomes a
     tool call of its own on the script's step, right after the exec call:
     tool_call_id is the item id, function_name mcp__<server>__<tool> or
     exec_command, extra.nested_in names the exec call, and its one result
     carries its own is_error / exit_code. A script whose attribution is
     ambiguous emits none, and the exec result keeps the outcome folded from
     its items. The harbor port emits none, so parity is unchanged.
   - Codex multi-agent sessions (domain.codex_enrichment): a tool call whose
     record names a namespace carries it in tool_calls[].extra.namespace, and
     function_name stays the bare tool name. A sub-agent's rollout is a
     session of its own, and agent.extra carries parent_thread_id (the parent
     session's id), agent_nickname, agent_path and multi_agent_version from
     its session_meta, and spawn_depth (the depth its thread_spawn states, 1
     under the root). agent_message and additional_tools items become no
     step: the named gaps codex_agent_messages_dropped and
     codex_additional_tools_dropped report them, and
     trajectory.extra.codex_agent_message_count /
     codex_additional_tools_count count them. An
     inter_agent_communication_metadata record is counted under its own name
     in loss_report.record_counts and reported as
     codex_inter_agent_metadata_dropped. The harbor port writes none of this.
   - Codex sub-agent history (domain.codex_fidelity.inherited_record_flags): a
     sub-agent forked from a thread with paginated history opens its rollout
     with a copy of the parent's turns, and its session_meta states the first
     ordinal that is its own (subagent_history_start_ordinal). The records
     below it, and any record with no whole-number ordinal, become no step,
     no session_events row, no attachment, and no source_uuids entry, as in
     harbor 0.28.0: they are the parent session's turns and cost. They stay
     in edges.jsonl and in loss_report.record_counts, count as dropped, and
     are reported as codex_inherited_history_dropped, with
     trajectory.extra.codex_inherited_record_count as their number. Such a
     rollout with no record of its own is an empty session. Codex 0.177.1
     writes the marker only for a forked spawn in a thread whose history_mode
     is paginated; legacy is the default mode.
   - Codex models and totals (harbor 0.28.0): an agent step's model_name, and
     the model its cost_usd is priced with, is the turn_context model in
     force when its request's first output arrived, and agent.model_name is
     that of the session's first output. Output no turn_context precedes
     names no model and has no cost. final_metrics keeps a zero total. A
     rollout whose session_meta has no usable id takes the file's stem
     (the plain name's, for a compressed rollout) as the trajectory's
     session_id.
   - A Claude Code assistant record from the <synthetic> model (an API error
     or an interruption notice) carries no metrics (harbor 0.28.0).
   - atif_converter.domain.schema_version.CONVERTER_SCHEMA_VERSION (currently 21) is
     bumped with any change to the converter's output for the same input.
3. Census + edges + session events are derived from RAW jsonl (never from the
   trajectory). session_events keeps, as rows and NOT as steps: Claude Code
   hook attachments (hook_*), queued_command, the system subtypes
   stop_hook_summary / api_error / compact_boundary / model_refusal_fallback /
   turn_duration, and cost-state / mode / permission-mode records; Codex compacted records
   and event_msg turn_aborted / error / stream_error / context_compacted /
   warning / thread_settings_applied, plus the item_completed events whose
   item is a SubAgentActivity or a ContextCompaction (subtype is the item
   type). Payloads are bounded to 8 KB (payload_bytes keeps the original
   size). loss_report.records_captured counts them, and
   records_converted + records_captured + records_dropped = records_total.
   The last Claude Code cost-state's totalCostUSD lands in
   final_metrics.extra.reported_cost_usd; total_cost_usd is NULL when any
   priced step's model has no rates (never a fabricated $0).
4. Validation: TrajectoryValidator MUST pass post-enrichment (extra is free-form).

## atif-duck (reads corpus_root; NEVER imports atif-corpus/atif-converter)
- One loader reads a session's document, for every read path: the SDK
  reads the stored document (a v2 document as it is, an ATIF v1 trajectory
  through `upgrade_v1`), its spine rows are built in Python and typed into
  parquet staged outside the corpus, beside the typed session events. No
  DuckDB JSON reader parses a trajectory, and nothing reads the old layout's
  parquet.
- register(con, corpus_root): with no lake, stages the corpus's sessions
  through that loader itself (session_ids= names the ones to stage, for a
  command that reads one session), loads the staged rows into TEMP tables,
  removes the staged files, and binds the views above over them; edges,
  loss_report.json and meta.json are read by read_json into TEMP tables.
  The returned RawSources names the sessions staged
  (staged_session_ids) and the ones the loader refused
  (unstaged_session_ids). The lake loader calls register_raw with
  stage_columnar, a batch it staged, and reads the files in place.
- No corpus path is statement text. The read_json readers take their glob or
  file list as a bound parameter; the read_parquet readers are relations
  built through the connection's own API and registered as views (CREATE
  VIEW can't be prepared). Every remaining f-string placeholder in a SQL
  statement is a module constant, a catalog constant, a projection
  expression, or a `sql_literal(...)`, `int(...)`, or `float(...)`
  coercion, and an AST test over the SQL modules fails on anything else.
  The statements DuckDB won't prepare (ATTACH for the Lance store and the
  lake, SET temp_directory on the lake connections, the corpus column the
  per-session path adds, the lake reader's corpus filter, cost_estimate's
  pricing rows) are the only places `sql_literal` still escapes a value.
- ColumnarArtifactProducer.produce_events(directory, session_id, events_path?)
  types a session's events file (plain or compressed) into
  session_events.parquet with the view's own projection expressions. The
  loader stages each session's events through it.
- sessions view carries `agent` and `agent_version` from trajectory.agent, and
  coalesces the shapes harbor emits for working directory and git branch
  (cwds[0]/cwd, git_branches[0]/git.branch). Claude Code's lists are in
  first-seen order, so cwds[0] is where the session started. The steps view coalesces
  cache_creation_input_tokens with the Codex spelling cache_write_input_tokens.
- messages-parity view name: `steps` (one row per ATIF step) PLUS a `messages`
  compatibility view reconstructed from edges (uuid-keyed: uuid, parent_uuid,
  session_id, ts, type, is_sidechain, is_compact_summary, message_id,
  source_file; `type` carries the record's role).
- Static VIEW_SCHEMA dict + drift test, so a view rename fails a gate.
- Macro signatures are pinned against the DDL by a drift test.
- sessions view carries `corpus`, the corpus directory's name, on both read
  paths.
- The lake's base is the ATIF v2 spine: upstream's warehouse projection
  (`sessions`, `trajectories`, `steps`, `actions`; the vendored
  `domain/atif_v2/warehouse.sql`, translated for DuckDB by
  `scripts/generate_spine_ddl.py`) plus `extensions`. The loader reads every
  session through the official `atif` SDK into ATIF v2 trajectory records: a
  stored ATIF v1 trajectory through `upgrade_v1` (the v1 ingestion path), a
  stored v2 document as it is. `step.actions[]` becomes one `actions` row per
  action with `step_id` and `action_index`; a top-level `extension` record,
  the `meta` record's own members, and any key the tables have no column for
  become `extensions` rows keyed by namespace. Two things are not kept: the
  `meta` record's `manifest` (a preview that goes stale when a stored document
  is upserted) and a record of an unknown type (the `atif` reader removes it).
  Sessions are upserted on `session_id`.
- A session whose stored document the loader can't stage (the SDK refuses
  it, or a value doesn't fit its column) is left out of every lake table and
  reported by corpus, session id and reason; every other session loads.
  `lake rebuild` and `ingest` exit 65 `sessions_refused`, `materialize`
  reports `lake_refused`, and `lake verify` counts the session as a
  difference.
- DuckLakeSessionSink is the SessionSink implementation: per batch, one lake
  transaction that deletes the batch's sessions from every lake table and
  inserts their spine rows and their sidecar rows (events, edges, loss
  report, metadata), then publishes catalog.reader.duckdb. It does nothing when the
  lake doesn't exist, rebuilds a lake whose recorded schema is stale, and
  loads a corpus the lake doesn't hold yet in full.
- register(con, corpus_root, lake=LakeReader) binds the raw relations as views
  over the lake tables (scoped to one corpus, or every corpus) instead of the
  TEMP-table readers; every view and macro above binds over them unchanged.
  The trajectory, step, tool call and tool result relations are `SELECT` statements over
  the spine (`atif_duck.domain.compat`), which keep the names and columns the
  views had before the spine. The spine itself is queryable as `atif_sessions`,
  `atif_trajectories`, `atif_steps`, `atif_actions` and `atif_extensions`,
  on both read paths.
- Every view returns the same rows with and without a lake, for a session
  stored either way. A column of the four relations has three sources, in
  this order: the member the SDK kept under `com.harborframework.v1` (a
  session stored as ATIF v1 reads back as it did), the typed v2 field, and
  the member the converter writes under
  extensions["io.github.laithalsaadoon.atif-sql"] for what v2 has no field
  for (`is_meta`, `origin`, `images`, `interrupted`, `exit_code`, the
  `agent_id`, `agent_type`, `description`, `link_source`, `spawn_depth` and
  `parent_agent_id` of a subagent, the session's `reported_cost_usd`).
  The views that select a call by kind (`todo_events`, `subagent_spawns`,
  `skill_invocations`) read `canonical.type` and fall back to no tool
  name. `task_creations` and `task_updates` read it too, and also match the
  tool names `mcp__tasks__task_create` and `mcp__tasks__task_update`.
- For a document that is not an upgraded ATIF v1 trajectory: `step_id`
  numbers the session's steps in the order they started when the document
  states no session-wide number; where its steps state one
  (`session_step_id`, which the converter writes by the rule the ATIF v1
  conversion numbered steps by), a step keeps the number it states, and a
  step that states none is a row of `atif_steps` and of no step-level view;
  a subagent is named by the `agent_id` its
  trajectory states, else its trajectory id, and the session's root is never
  one; `llm_call_count` is 1 for an agent step that states none;
  `tool_use_id` is a key across the
  session (`lake_action_key`), so a join on it carries `session_id`, and the
  embedding key, which is also `source_uuids[0]`, is a key across the corpus
  (`lake_step_key`: the record a converter-written step states as its key,
  `primary_uuid`, where it states one, and for a session `atif-sql ingest`
  stored a key that starts with the session's directory name), because
  ATIF v2 makes an `action_id` and an `event_id` unique inside one trajectory
  only; `is_sidechain` and `agent_id` follow lineage (`parent_reason:
  "subagent"`), not depth; a step a self-contained child copied from its
  parent is in `atif_steps` and not in `steps`, `tool_calls` or
  `tool_results`; `sessions.total_cost_usd` is the session record's total,
  else the trajectories' totals summed less the copied steps' cost, and
  where a copied step states no cost to take off, the native steps' cost
  summed (NULL when a native step states none either).
  The lake is attached READ_ONLY from catalog.reader.duckdb before the sandbox
  locks the connection, and the grants name each live lake file.

## Analytics outputs (atif-analytics writes, atif-duck reads)
- `atif-sql analyze` runs up to six stages, each checkpointed per session in
  <corpus_root>/analytics/state.db (one sqlite WAL file per corpus): classify,
  conflicts, friction (checkpoint name user_friction) and perceived by default,
  narrate only under --narrate, review only under --review. It is a dry run
  unless --no-dry-run.
- Each stage appends parquet shards (part-<time_ns>.parquet) under
  <corpus_root>/analytics/<name>/, and <name> is the view atif-duck binds over
  the directory: session_classifications (classify), session_conflicts
  (conflicts), user_friction (friction), perceived_errors (perceived),
  session_narration, session_stories and subagent_stories (narrate),
  session_findings and session_reviews (review). refusals/ holds refusal
  records and has no view.
- Derived views: session_goals over session_classifications,
  conflicts_summary over session_conflicts, perceived_summary over
  perceived_errors. A view whose directory holds no shard is not registered.
- The three narrate views add first_step_id and last_step_id, resolved against
  steps when the view is read; the stored rows carry first_step_uuid and
  last_step_uuid.
- The caches are append-only. They are per corpus and carry no corpus column,
  and they are not lake tables.
- The analytics macros (work_mix, friction_counts, friction_rate,
  friction_examples, conflicts_over_time, perceived_counts, perceived_rate,
  perceived_examples) register with the views they read.
- A real run sends each stage's model calls to the model host the stage's
  settings name (ATIF_SQL_LLM_HOST, bedrock when unset). A host that rejects them
  for a reason no retry changes (a missing or refused credential, a model the
  host does not serve, a feature the model lacks, a used-up quota), or whose
  client cannot be built, ends the run: the rows of the units that finished are written and checkpointed, a
  rejected unit gets no row, no checkpoint and no retry entry, and no later
  stage runs. A request rejected for any other reason fails its one unit,
  which is queued for retry with the attempt counted, and the run carries on.
  When three or more units of a stage are rejected with no named cause, none
  is answered, and none fails another way, those units are queued and the run
  ends the same way.
- The directory names are declared once per package
  (atif_analytics.domain.layout, atif_duck.infrastructure.analytics); the
  columns of each view are ANALYTICS_VIEW_SCHEMA in atif_duck.domain.catalog,
  held to DESCRIBE by a drift test.

## CLI (atif-cli composes the other packages)
```text
atif-sql convert <session.jsonl> [--agent claude-code|codex] [--to atif|atif-events|atif-v1]
                [--trajectory-out FILE]
                                       # --agent defaults from ATIF_SQL_AGENT; stdout is
                                       # the document alone: the ATIF v2 trajectories
                                       # document (default), the ATIF v2 events document,
                                       # or one ATIF v1 trajectory the SDK downgrades to
                                       # (stderr says what v1 could not hold); validator
                                       # findings on stderr, exit 65 on an error
atif-sql export <session> [--to atif|atif-events|atif-v1] [-o FILE] [--agent ...] [--corpus-root P]
                                       # one stored session in the same three forms:
                                       # atif is the stored document, atif-events is
                                       # converted again from the source archive (65
                                       # when there is none), atif-v1 the SDK's downgrade;
                                       # 64 ambiguous_session, 65 session_not_found
atif-sql materialize [--force] [--quiesce-seconds N] [--agent ...] [--workers N] [--no-lake]  # sync corpus
                                       # report adds rejected / rejected_session_ids,
                                       # lake_synced / lake_pending / lake_error /
                                       # lake_refused / lake_refused_sessions
atif-sql ingest <file-or-dir>... [--corpus-root P] [--lake-root P] [--strict] [--raise-limits] [--no-lake]
                                       # ATIF v2 documents and ATIF v1 trajectories from
                                       # any producer (plain, .gz or .zst), read through
                                       # the `atif` SDK under its default bounds; one
                                       # v2 document per session in the `ingest` corpus,
                                       # upserted on session_id and read back before it
                                       # is stored, then the lake, with every session an
                                       # earlier run left owed (sink_pending.json); 64 no
                                       # document, 65 a document refused or a session the
                                       # lake's loader left out, 78 lake write
atif-sql status [--agent ...]          # corpus freshness, counts, watermark age
atif-sql status --vector-probe         # times search's top-10 scan over the store instead
                                       # of reporting; no model call; 2 no_embeddings,
                                       # 78 extension_missing
atif-sql query 'SQL' [--format auto|table|json|json-envelope|csv] [--max-rows N] [--max-cell-chars N]
                                       # caps are opt-in; a result they cut says so
                                       # on stdout (an object with `truncated` in
                                       # place of the JSON array) and exits 0;
                                       # sized to the host before registration
                                       # (ATIF_SQL_QUERY_MEMORY_LIMIT / _THREADS
                                       # override); private mkdtemp spill dir;
                                       # refuses uid 0 unless ATIF_SQL_ALLOW_ROOT=1;
                                       # statement kinds are an allowlist: COPY, EXPORT,
                                       # ATTACH, DETACH, INSTALL, LOAD, PREPARE, EXECUTE,
                                       # PRAGMA, a PIVOT with no IN list (MULTI) and any
                                       # kind not on the list
                                       # exit 70 sandbox_refused before execution;
                                       # never installs an extension;
                                       # --all-corpora (lake only, exit 78 without one),
                                       # --no-lake (each session staged from its stored
                                       # document; a whole-corpus query without a lake
                                       # warns that a lake makes it fast)
atif-sql lake rebuild [--corpus-root P ...]  # fresh lake, directory swap; exit 65
                                       # sessions_refused when a session was left out,
                                       # 78 lake_unavailable when nothing was replaced
atif-sql lake verify                   # exit 65 lake_mismatch (a refused session is
                                       # one), 78 lake_unavailable
atif-sql lake status                   # also folded into `atif-sql status`
atif-sql corpus slim [--corpus-root P ...] [--no-dry-run]
                                       # old layout -> compressed; dry run by default;
                                       # exit 65 / 78 when a corpus kept its parquet
atif-sql lake compact [--expire-older-than-days N] [--memory-limit SIZE]
                                       # default 30 days; SIZE overrides the host-derived
                                       # DuckDB budget (the writer ceiling still applies)
atif-sql embed --install-extension     # downloads the lance DuckDB extension (a real
                                       # embed run, a real --prune-orphans and
                                       # `lake rebuild` download it too when it is
                                       # missing)
atif-sql embed --dry-run               # plan; discovery reads the lake's steps changed
                                       # since the last complete run (watermark in the
                                       # store dir), --no-lake reads every trajectory
atif-sql embed --limit N | --all       # a real run, with the corpus's embedding provider:
                                       # ATIF_SQL_EMBED_PROVIDER, or with that unset the
                                       # one the corpus's stores decide (gemma with no
                                       # store); gemma embeds on this machine, and
                                       # cohere, openai, google and cohere-api each call
                                       # a hosted API; 78 terminal_state when the
                                       # provider's install extra or API key is missing,
                                       # before the corpus is read or the store written
atif-sql embed --prune-orphans [--no-dry-run]  # stored rows no lake step names;
                                       # dry run by default, exit 78 without a lake
atif-sql search 'text' [--mode lexical|hybrid|dense] [--since W] [--until W] [--kind K]
                [--all-corpora] [--no-lake]
                                       # ranked steps; lexical (the default unless
                                       # ATIF_SQL_SEARCH_MODE names another mode) ranks
                                       # the lake's text index and calls no model; dense
                                       # embeds the query with the corpus's embedding
                                       # provider and ranks by kNN joined to the lake's
                                       # steps, and hybrid fuses the two; a hit carries
                                       # step_id, ts, source, kind and ref; hits that
                                       # tie come back in one fixed order
atif-sql sessions [--since W] [--until W] [--kind K] [--cwd TEXT] [--limit N] [--cursor C]
                  [--all-corpora]
                                       # one line per session, newest first, paged;
                                       # each line carries ref
atif-sql find 'terms' [--any] [--regex] [-k N] [--since W] [--until W] [--session ID]
              [--source user|agent] [--in message,arguments,results] [--kind K]
              [--all-corpora]
                                       # keyword scan of messages, tool arguments and
                                       # tool results, 30 days back by default; a hit
                                       # carries step_id, ts, kind, snippet and ref;
                                       # hits that tie come back in one fixed order
atif-sql read <session|ref> [--from N] [--to M] [--around N] [--uuid U] [--context K]
              [--max-steps N] [--max-chars N] [--full] [--format auto|json|text]
                                       # one session's steps verbatim, each with its
                                       # tool calls and results; capped (60 steps,
                                       # 32,000 characters) and says what it cut;
                                       # JSON marks a Claude Code Bash result whose
                                       # [stdout] block repeats it (stdout_repeat),
                                       # and text prints such a result once
                                       # W: 90m | 12h | 30d | 2w, an ISO date or
                                       #    timestamp (UTC), or all; --since is
                                       #    inclusive, --until exclusive
                                       # K: interactive, one_shot_job, turn_audit,
                                       #    comma-separated, or all; sessions and
                                       #    find leave turn_audit out by default
                                       # ref: atif://<corpus>/<session>#<from>-<to>,
                                       #    printed by sessions, find, search and
                                       #    read; read takes it for <session>
                                       # <session> / ID: an id or a unique prefix;
                                       #    64 ambiguous_session, 65 session_not_found
atif-sql describe <view> [--all-corpora]
                                       # columns, row count, time range and two
                                       # clipped sample rows; 65 for an unknown name
atif-sql schema                        # static, <50ms, no duckdb bind
atif-sql examples [--requires core|analytics|vss|text] [--category view|table-macro|scalar-macro|hop]
                                       # tested example queries derived from the catalog;
                                       # static like schema
atif-sql analyze [--since-days N] [--limit N] [--max-sessions N] [--max-cost-usd X]
                 [--skip-classify] [--skip-conflicts] [--skip-friction] [--skip-perceived]
                 [--narrate] [--review] [--no-dry-run] [--no-lake]
                                       # the stages of "Analytics outputs"; a dry run
                                       # (plans and cost estimates, no model call)
                                       # unless --no-dry-run; refuses uid 0; a real
                                       # run exits 78 host_not_ready when a model host
                                       # its stages call has no credential (checked
                                       # before a session is read) or answers with
                                       # a named configuration error; the summary's
                                       # `models` names each stage's host and model
atif-sql cron install [--script P]     # prints the crontab block for the refresh
                                       # lanes (materialize, llm, compact); never
                                       # writes a crontab
atif-sql cron status [--script P] [--tail N]
                                       # each lane's lock holder and last run, read
                                       # from the refresh log; read-only
                                       # --agent: convert, materialize, status, query,
                                       #    read, find, sessions and describe take it;
                                       #    analyze, embed and search read
                                       #    ATIF_SQL_AGENT or --corpus-root
```

## Parity oracle (satisfied and retired)
The migration oracle compared this stack against a prior implementation over
frozen byte-identical session snapshots, with zero tolerance on the counting
gates: (a) equal session set; (b) equal per-session token sums
(input/output/cache_read/cache_write); (c) equal tool_calls per session;
(d) equal skill_invocations per session; (e) subagent transcript coverage a
SUPERSET of the prior implementation (workflow-nested files are visible);
(f) enrichment covers >= 99% of assistant uuids; (g) sidechain step token
sums equal an independent raw subagent-file sum.

All gates passed: first on a small sample, then on a larger set of sessions
across many project dirs. Neither the runners nor the recorded verdicts are
tracked here. Parity is not a standing gate: the comparison target is not a
dependency of this repo, so re-running the oracle would need an install this
repo neither declares nor provides.

## Settings (env prefix ATIF_SQL_)
source_root (default CLAUDE_CONFIG_DIR~/.claude /projects), corpus_root,
quiesce_seconds=300, agent=claude-code (every --agent command reads it),
materialize_workers=min(8, cpu_count) (materialize's pool size; 1 = single process).
ATIF_SQL_QUERY_MEMORY_LIMIT (DuckDB size literal, for example `6GB`) and ATIF_SQL_QUERY_THREADS
override query's host-derived cap and thread count; ATIF_SQL_ALLOW_ROOT=1 lets
query/search/analyze/read/find/sessions/describe run as uid 0 (a warning is logged).
ATIF_SQL_LOG_LEVEL sets the stderr log level (default WARNING).
ATIF_SQL_QUERY_MAX_ROWS and ATIF_SQL_QUERY_MAX_CELL_CHARS (integers; unset or 0 = no cap,
a cell cap is at least 40) default query's --max-rows and --max-cell-chars. A result they
cut reports it on stdout: an object with `truncated` in place of the JSON array, a final
`truncated:` line in the table and CSV.
lake_root (default ~/.atif-sql/lake), corpus_base (default ~/.atif-sql/corpus;
where `lake rebuild` looks for corpora), lake_sync_batch_size=64 and
lake_load_batch_size=512 (sessions per lake transaction), lake_stage_workers
(processes that stage a batch from its trajectories; default min(4, cpu_count)),
lake_lock_timeout_seconds, lake_expire_days=30.
_default_*() factories read env at call time. With agent=codex the two roots re-derive to $CODEX_HOME (default
~/.codex)/sessions and the corpus root slugged from it
(~/.atif-sql/corpus/codex for the default); an explicitly set
ATIF_SQL_SOURCE_ROOT or ATIF_SQL_CORPUS_ROOT always wins over that
re-derivation.

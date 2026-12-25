# atif-sql · Processes

What each command does, as numbered steps with the line that does each one. The sections follow
the order a corpus is built and used: `materialize` and `convert`, the lake and `corpus slim`,
`query` and the retrieval commands, `analyze` with its stages, `embed` and `search`, then the
scheduled driver and the minor flows.

Every process in this system starts as a CLI invocation. There is one console
script, `atif-sql = "atif_cli.app:main"`
(`pyproject.toml:75`), and its commands are the complete
initiator set: the nine `@app.command` sites, `read` (`packages/atif-cli/src/atif_cli/read.py:718`), `find` (`packages/atif-cli/src/atif_cli/find.py:354`), `sessions` (`packages/atif-cli/src/atif_cli/sessions.py:279`), `describe` (`packages/atif-cli/src/atif_cli/describe.py:149`), and the
`cron`, `lake`, and `corpus` sub-apps, registered at `packages/atif-cli/src/atif_cli/app.py:159-171`. No HTTP route, RPC tool, message
handler, or job queue exists to initiate anything else; the only scheduled
initiators are the crontab lines, one per lane, into `scripts/atif-sql-refresh.sh`. Long-running
work is in-process async under `anyio` and `asyncio.run`, not a worker.

## `materialize`: sync the materialized corpus

Entry point: `packages/atif-cli/src/atif_cli/app.py:1080`

The steps are the same for both agents. `--agent codex` changes four inputs: the default
source root, the default corpus root
(`packages/atif-corpus/src/atif_corpus/infrastructure/settings.py:124-129`), the layout the
scanner walks, and the use case the converter adapter calls.

1. Resolve `CorpusSettings` and wire the pass: `--source-root` given without
   `--corpus-root` re-derives the corpus root from the overridden source's slug
   so re-pointing the source cannot overwrite another corpus, and the CLI hands
   in the wall clock plus the harbor and converter version stamps alongside
   `RealConverter` behind `ConverterPort` (`packages/atif-cli/src/atif_cli/app.py:768-769`,
   `:1214-1230`,
   `packages/atif-cli/src/atif_cli/converter_adapter.py:156`). The agent selects the source layout.
   Claude Code has one directory level and side files, while Codex has three levels and one
   file per session (`packages/atif-corpus/src/atif_corpus/domain/source_layout.py:151-164`).
2. Sweep `.staging/`: an entry whose `tmp-<pid>` owner is a dead pid is crash
   debris and is removed, while a live pid belongs to a concurrent pass and is
   left alone
   (`packages/atif-corpus/src/atif_corpus/application/materialize.py:1020`).
3. Read `watermark.json` as a path-to-mtime map; an unreadable or wrongly
   shaped file degrades to empty, costing one full re-materialization rather
   than refusing to sync: `packages/atif-corpus/src/atif_corpus/application/materialize.py:440`.
4. Scan the source root for main transcripts and every side-file, then fold
   sessions living under a directory that would not list into the unreadable
   set using the watermark as the only record of what lived there:
   `packages/atif-corpus/src/atif_corpus/infrastructure/scanner.py:291`,
   `packages/atif-corpus/src/atif_corpus/application/materialize.py:1144`. A Codex rollout is
   found in either form, `rollout-*.jsonl` or `rollout-*.jsonl.zst`, and the plain file is taken
   when both exist (`packages/atif-corpus/src/atif_corpus/infrastructure/scanner.py:276-283`).
5. Guard, then retain sourceless sessions: a corpus whose `meta.json` names
   another agent raises `CorpusAgentMismatchError` before anything is touched,
   and zero scanned sessions over a
   non-empty corpus raises `SuspiciousEmptyScanError` instead of marking
   everything source-removed. Otherwise every corpus session with no source in
   the scan is KEPT and marked `source_present: false` once; marking is skipped
   entirely when any source directory failed to list, because absence is then
   not evidence of deletion (`packages/atif-corpus/src/atif_corpus/application/materialize.py:1265`).
6. Build the pure `MaterializationPlan` from quiescence, the watermark, and
   each session's recorded generation, force-replanning sessions the watermark calls current whose artifact
   directory is missing (the one state a pass stopped inside the swap window
   leaves behind): `packages/atif-corpus/src/atif_corpus/domain/sessions.py:218`,
   `packages/atif-corpus/src/atif_corpus/application/materialize.py:1066`.
7. Per planned session: convert (the converter writes the raw source archive
   while it verifies its input), store the attachments in the shared blob
   store, write the document, the loss report, the edges, and the session events, and `meta.json` last into a staging directory, then rename the whole directory
   into `sessions/<id>/` so a reader observes only a complete generation; a
   session that raises is recorded and the pass continues (`packages/atif-corpus/src/atif_corpus/application/materialize.py:644`,
   `packages/atif-corpus/src/atif_corpus/infrastructure/atomic.py:177`).
   The adapter calls `emit_codex_v2` for a Codex corpus and `emit_claude_code_v2`
   otherwise, and raises for a document the ATIF validator calls invalid, which fails that
   session (`packages/atif-cli/src/atif_cli/converter_adapter.py:144-153`); the `convert`
   section has the steps of each. A validator warning is stored with the document: `meta.json`
   records its rule under `atif_findings` and the report names the session.
   A retained session whose recorded generation is stale re-converts from its
   restored source archive in the same stage.
   With `--workers` greater than 1 this step runs on a spawn-context process pool;
   each worker runs the same per-session function under its own pid, outcomes
   are folded back in plan order, and a single planned session runs inline:
   `packages/atif-corpus/src/atif_corpus/application/materialize.py:923`.
8. Hand every session published or marked this pass, plus any an earlier pass
   left in `sink_pending.json`, to the DuckLake session sink in batches
   (`--no-lake` skips it); the first batch that raises, and every batch after
   it, stays pending for the next pass:
   `packages/atif-corpus/src/atif_corpus/application/materialize.py:400`.
9. Advance the watermark for succeeded sessions only, retaining every entry of
   a failed, unplanned, or unreadable session so staleness still signals a
   retry, and write it atomically before emitting the report:
   `packages/atif-corpus/src/atif_corpus/application/materialize.py:1362`,
   `packages/atif-corpus/src/atif_corpus/infrastructure/atomic.py:72`.

The sink of step 8 also keeps the text index that `search` ranks. After each batch's lake write
is committed and published, it replaces the passages of the sessions the lake wrote since the
index's last snapshot and folds them into the index, under the same writer lock
(`DuckLakeSessionSink` in `packages/atif-duck/src/atif_duck/infrastructure/lake.py`). After step
9 the command brings the index up to the lake once more (`finish_materialize` in
`packages/atif-cli/src/atif_cli/text_index.py`): that builds the index on the first pass over a
lake that has none, and catches up an index an earlier pass left behind. A failed index write
never fails the batch or the pass. The report says `behind` with the error, the index stays at
the snapshot it last consumed, and the next pass reads every session the lake changed since.
Without DuckDB's `lance` extension the report says `extension_missing` and nothing is written.

### Related

- `packages/atif-corpus/src/atif_corpus/domain/ports.py:115`
- `packages/atif-corpus/src/atif_corpus/domain/layout.py:76`
- `packages/atif-corpus/src/atif_corpus/infrastructure/settings.py:88`
- `packages/atif-corpus/src/atif_corpus/infrastructure/atomic.py:51`
- `packages/atif-cli/src/atif_cli/app.py:935`

## `convert`: one session to an ATIF document plus a loss audit

Entry point: `packages/atif-cli/src/atif_cli/app.py:827`

The command picks the ATIF v2 use case by agent (`:898-903`), the same two `materialize` runs
behind the converter port. The Claude Code steps come first, then what differs for Codex.

1. Reject a path that is not an existing `.jsonl` file before the fingerprint
   snapshot reads anything, which the CLI maps to exit 64:
   `packages/atif-converter/src/atif_converter/infrastructure/harbor_adapter.py:78-81`.
2. Read every source file once: the main transcript and each discovered
   side-file under `<stem>/`, workflow-nested ones included. Each file is
   stat'ed, then streamed through a sha256 digest into the JSON parser, so the
   fingerprint recorded is the fingerprint of the bytes parsed:
   `packages/atif-converter/src/atif_converter/infrastructure/raw_records.py:683`,
   reached through `harbor_adapter.read_session`, which
   classifies a non-UTF-8 file as `ConversionError`.
3. Replace every inline base64 attachment with a placeholder and collect its
   bytes, then map the records to the events of one ATIF v2 events document with a pure
   function. The main transcript is the root trajectory and each subagent transcript a
   trajectory of its own, tied to the call that spawned it. A session none of whose records
   makes a step or an action raises `EmptySessionError`:
   `packages/atif-converter/src/atif_converter/application/emit_claude_code.py:249-264`,
   `packages/atif-converter/src/atif_converter/domain/v2/claude_code.py:1361`.
4. Count the same records into the census, and derive the `edges.jsonl` lines and the
   `session_events.jsonl` lines from them:
   `packages/atif-converter/src/atif_converter/application/emit_claude_code.py:265-269`,
   `packages/atif-converter/src/atif_converter/domain/edges.py:111`.
5. Build the loss report: every record is converted, captured, or dropped, and the gaps named
   are the ones a v2 document leaves open (records that become nothing, an unread model-call
   file, an unread record type, a second copy of a tool input that differs). The parent chain,
   subagents, record ids, compaction summaries, and the cache split have a place in ATIF v2 and
   are not reported. The report is added to the events as an `extension` record:
   `packages/atif-converter/src/atif_converter/infrastructure/census.py:61`,
   `packages/atif-converter/src/atif_converter/application/emit_claude_code.py:150-192`, `:279`.
6. Serialize the events, have the official `atif` SDK consolidate them into the trajectories
   document, place exit codes on the canonical overlays that hold one, give a step that came
   out with no session number the number its records have, and ask the SDK validator about
   the result, as `atif validate --strict` does:
   `packages/atif-converter/src/atif_converter/application/v2_conversion.py:218-250`.
7. Re-check each fingerprint's stat and digest. Any movement since the
   read raises `SourceMutatedDuringConversion` rather than publishing
   artifacts that describe bytes the session no longer holds:
   `packages/atif-converter/src/atif_converter/application/emit_claude_code.py:195-209`,
   `packages/atif-converter/src/atif_converter/infrastructure/raw_records.py:748`.
8. Write the form `--to` names: the trajectories document, the events document, or one ATIF v1
   trajectory the SDK downgrades to (`render` in `packages/atif-cli/src/atif_cli/export.py`). The
   document goes to stdout alone, or with `--trajectory-out` to that file with `edges.jsonl`
   beside it and the loss report on stdout. Every validator finding goes to stderr, and a
   finding at ERROR severity exits 65:
   `packages/atif-cli/src/atif_cli/app.py:915-927`.

Per file that is two opens, one parse and two hash passes; the converter and
the audit never read the session separately.

Under `--agent codex` the use case is `emit_codex_v2`
(`packages/atif-converter/src/atif_converter/application/emit_codex.py:128`), and these steps
differ:

1. The path may be a `.jsonl` rollout or the `.jsonl.zst` form Codex stores a cold rollout in
   (`:153`). The compressed form is decoded in one place, under bounds on decoded bytes, line
   length, lines, and parsed values, and a file that is damaged, empty, cut short, or past a bound
   is a `ConversionError` for that one session
   (`packages/atif-converter/src/atif_converter/infrastructure/raw_records.py:329`, `:92-121`). The
   fingerprint is of the file as stored.
2. A rollout is one file with no side files, so one rollout is one session. A sub-agent's rollout
   opens with a copy of its parent's turns, and `inherited_record_flags` marks them
   (`packages/atif-converter/src/atif_converter/domain/codex_fidelity.py:260`). The attachments
   and everything else that reads content take the rollout's own records, while
   the census and the edges cover the whole file, and the loss report names
   `codex_inherited_history_dropped`
   (`packages/atif-converter/src/atif_converter/application/emit_codex.py:160-172`).
3. The map writes the sub-agent's lineage from its `session_meta` record onto the root
   trajectory: `parent_trajectory_id` with `parent_reason: "subagent"`, and the agent's id,
   nickname, path, and spawn depth under the extension namespace
   (`packages/atif-converter/src/atif_converter/domain/v2/codex.py:654-675`). The
   `subagents` view lists the session under its parent
   (`packages/atif-duck/src/atif_duck/infrastructure/registry.py:1373-1380`).
4. `--no-subagents` is accepted and has no effect, since a rollout has no side files to leave out:
   the Codex call takes the path alone (`packages/atif-cli/src/atif_cli/app.py:898-899`).

The ATIF v1 use cases, `convert_and_audit` and `convert_codex_and_audit`, read a session the same
way and write one ATIF v1 trajectory on the models vendored from harbor
(`packages/atif-converter/src/atif_converter/application/convert_and_audit.py:284`,
`packages/atif-converter/src/atif_converter/application/convert_codex.py:153`). They are tested
against harbor's converters, and no command calls them.

### Related

- `packages/atif-converter/src/atif_converter/infrastructure/census.py:61`
- `packages/atif-converter/src/atif_converter/infrastructure/atif_sdk.py:155`
- `packages/atif-converter/src/atif_converter/domain/errors.py:47`
- `packages/atif-converter/src/atif_converter/domain/fidelity.py:92`
- `packages/atif-cli/src/atif_cli/errors.py:30`

## `lake rebuild`: load every corpus into a fresh lake

Entry point: `packages/atif-cli/src/atif_cli/lake.py:167`

This is the command that creates the lake. Until it has run, the materialize sink does nothing
and every reader stages each session from its stored document.

1. Pick the corpora: the `--corpus-root` values given, else every corpus the current lake holds
   plus every directory under `ATIF_SQL_CORPUS_BASE` that holds `sessions/` (`:80-98`). None at
   all exits 64.
2. Install DuckDB's `ducklake` extension when it is missing, the one network fetch the lake makes
   (`:257`, `packages/atif-duck/src/atif_duck/infrastructure/lake.py:367`).
3. Take the lake's writer lock, the `flock` every materialize pass and `lake compact` take, so no
   other writer touches the lake being replaced (`packages/atif-duck/src/atif_duck/infrastructure/lake.py:1277`).
4. Remove build directories a dead process left, then build the new lake beside the old one at
   `<root>.rebuild-<pid>` and create its tables (`:1171-1181`).
5. Load each corpus in batches. Every session is staged through the one loader: the SDK reads
   its stored document, and its spine rows and session events are typed into
   Parquet that the batch reads and then deletes (`:1045`, `:756`). A session's own old-layout
   Parquet is never read.
6. Merge the small files the batches left, expire the build's snapshots, and remove the files
   only they referenced (`:1195-1202`).
7. Publish the read-only catalog copy, rename the old root aside and the new root into place, and
   delete the old one (`:1205-1218`). A reader sees the whole old lake or the whole new one, or for
   the instant between the two renames none, and then stages each session from its stored
   document (`:1266-1269`).

Unless `--no-text-index` is given, the command also builds the text index that `search` ranks.
Before step 3 it installs DuckDB's `lance` extension when that is missing, a second network
fetch; a failed install is a warning, and the lake is built without an index. Between
publishing the catalog copy and the renames of step 7, it builds the index inside the new root
from the published rows: one Lance dataset of passages for every corpus, an inverted index over
their text, and a state file (`sync_text_index_locked` in
`packages/atif-duck/src/atif_duck/infrastructure/text_index.py`). The rename then brings the
lake and its index into place together. A build that fails is reported as `behind` and leaves
the new lake without an index, which the next `materialize` builds.

### Related

- `packages/atif-duck/src/atif_duck/domain/lake.py:235`
- `packages/atif-duck/src/atif_duck/infrastructure/lake_settings.py:39`
- `packages/atif-cli/src/atif_cli/lake.py:40`

## `corpus slim`: compress an old-layout corpus and remove its Parquet

Entry point: `packages/atif-cli/src/atif_cli/corpus.py:337`

A corpus written by an earlier version holds plain JSON and five Parquet files per session.
Nothing else rewrites it: a new version reads the old layout's JSON as it is and never opens
its Parquet.

1. Pick the corpora the way `lake rebuild` does (`:390-391`). The default is a dry run.
2. Scan each corpus for plain artifacts and per-session Parquet
   (`packages/atif-cli/src/atif_cli/corpus.py:263`).
3. For each plain `trajectory.json`, `edges.jsonl`, and `session_events.jsonl`: a dry run
   compresses into a byte counter, so its report is exact, and a real run compresses in place
   (`packages/atif-cli/src/atif_cli/corpus.py:274`). The compressed copy is read back and compared
   before the plain file is removed, and it keeps the plain file's mtime, because `analyze` bounds
   a session by its stored document's mtime
   (`packages/atif-corpus/src/atif_corpus/infrastructure/compress_artifacts.py:121-142`).
4. Decide the Parquet. A corpus the lake doesn't hold, or a stale lake, keeps its Parquet
   (`packages/atif-cli/src/atif_cli/corpus.py:287-293`). Otherwise a real run verifies the lake
   against the corpus, every session staged from its stored document, and deletes the files
   only when that comes back
   clean (`:300-313`).
5. Report the bytes freed per corpus. A real run exits 70 when a file could not be compressed, 65
   when a corpus kept its Parquet because it differs from the lake, and 78 when the lake could not
   vouch for it (`:441-449`).

## `query`: one SQL statement over the catalog

Entry point: `packages/atif-cli/src/atif_cli/app.py:2174`

1. Short-circuit `--examples` to the examples listing without opening DuckDB;
   a missing statement emits a classified parse error and exits 64 (`:2344-2358`).
2. Refuse to run as uid 0 unless `ATIF_SQL_ALLOW_ROOT=1`, exit 77 (`:2360`, `:538`), then resolve
   the output caps from the flags and their env defaults (`:2374`).
3. Resolve the corpus root and the expected embedder identity, then open an
   in-memory DuckDB connection (`:2393-2403`).
4. Attach the lake when it exists, its schema is current, and it holds the
   corpus: every raw relation is then a view over the lake's tables scoped to
   that corpus, and nothing loads before the statement runs
   (`packages/atif-cli/src/atif_cli/app.py:2613`,
   `packages/atif-duck/src/atif_duck/infrastructure/lake.py:1571`). Otherwise
   warn once and stage every session from its stored document through the loader the lake
   uses, load the staged rows into TEMP tables, and remove the staged files; the four raw
   relations are then the same `SELECT` statements over the spine rows that the lake path
   binds. The sidecar readers are gated on `meta.json` presence, so a torn session
   directory contributes nothing to any view:
   `packages/atif-duck/src/atif_duck/infrastructure/registry.py:500`.
5. Create the core views, then bind `message_embeddings` over the Lance store
   guard-before-bind: a store written by another provider raises rather than
   returning numerically valid garbage cosine scores (`:859`, `:1579`).
6. Create the macros and the authorship views (`user_steps`, `human_turns`,
   `session_outcomes`), then the `find_text` macro, then the analytics views and analytics macros over the
   analytics parquets, which bind against both the parquets and the base views
   (`:1895`, `packages/atif-duck/src/atif_duck/infrastructure/analytics.py:191`).
7. Harden the connection in a fixed order (the memory cap, thread count and
   private spill directory were set before step 4, since registration is what
   needs them): a directory allowlist holding only the spill area, a file
   allowlist of the parquets the views read lazily, the config exemption
   list, then `enable_external_access=false` and `lock_configuration=true`
   last (`packages/atif-cli/src/atif_cli/app.py:726-735`).
8. Check the statement's kinds with DuckDB's parser against an allowlist
   (`packages/atif-cli/src/atif_cli/app.py:596-615`), and exit 70 (`sandbox_refused`) on any kind
   outside it before anything runs (`:2443-2459`). The allowlist is `SELECT`, `EXPLAIN`, `SET`,
   and in-memory DDL and DML, so `COPY`, `EXPORT`, `ATTACH`, `DETACH`, `INSTALL`, `LOAD`,
   `PREPARE`, `EXECUTE`, `PRAGMA`, and a `PIVOT` without an `IN` list are refused, and so is a
   kind the Python binding has no name for (`:633-636`). A statement that passes is then checked
   for the way it reaches Lance data (`_refused_lance_reach` in
   `packages/atif-cli/src/atif_cli/app.py`): a lance function or an attached `lance_store`
   catalog named anywhere, a call of `query`, `query_table` or `json_execute_serialized_sql`,
   and a table whose name holds `.lance` exit 70 too, so the text index and the embeddings are
   reached through `search_text`, `hybrid_search`, `semantic_search` and `message_embeddings`
   only.
9. Execute the caller's statement and stream the cursor: a plain table on a TTY, a JSON
   array of row objects on a pipe (`packages/atif-cli/src/atif_cli/output.py:374`).
   With `--max-rows` or `--max-cell-chars` set (or their `ATIF_SQL_QUERY_MAX_*`
   defaults), the read stops one row past the cap and long cells are clipped
   in the middle; a result that was cut is an object with `truncated` on a
   pipe, never the bare array, and `--format json-envelope` writes that object on every call
   (`:440-447`).
   The spill directory is removed on exit.
10. Classify any DuckDB failure into parse, catalog, or runtime (or an
   embedding-provider mismatch) and exit 64, 65, or 70 with a JSON error
   envelope: `packages/atif-cli/src/atif_cli/duck_errors.py:52`, `:97`.

### Related

- `packages/atif-duck/src/atif_duck/infrastructure/registry.py:2220`
- `packages/atif-duck/src/atif_duck/domain/catalog.py:77`
- `packages/atif-duck/src/atif_duck/domain/embedding_guard.py:56`
- `packages/atif-cli/src/atif_cli/output.py:478`
- `packages/atif-cli/src/atif_cli/errors.py:30`

## `read`: one session's steps in one call

Entry point: `packages/atif-cli/src/atif_cli/read.py:718`

1. Parse the session argument: a session id, a prefix of one, or a step reference of the form
   `atif://<corpus>/<session>#<from>-<to>` (`:95-98`). A step reference names its corpus and may
   carry the step range (`:159`); a malformed reference, or flags that pick
   the steps twice, exit 64 before DuckDB loads (`:875-910`).
2. Open a connection with the corpus's views and macros and no embeddings
   surface: resources sized to the host, the lake when it holds the corpus,
   sessions staged from their stored documents otherwise, and then only the ones the argument
   names (`packages/atif-cli/src/atif_cli/app.py:2781`),
   the helper `find`, `sessions`, and `describe` open theirs with. It refuses uid 0 as `query`
   does (`:2832`).
   A reference that names a corpus other than the selected one resolves
   through the lake's list of corpora (`:2668`).
3. Resolve the id or prefix against `steps`, reading the session's first and
   last step id and its step count in the same statement
   (`packages/atif-cli/src/atif_cli/read.py:591`, `:688`). No match exits 65,
   and more than one exits 64 naming the candidates. `find --session` resolves
   its value with the same function.
4. Plan the window: clamp the requested range to the session and to
   `--max-steps`, around an anchor step for `--around` and `--uuid` (`:216`).
5. Read the window through the `transcript` table macro with the session id
   and the bounds bound as parameters, so each filter reaches the stored rows
   before the join (`:649`,
   `packages/atif-duck/src/atif_duck/infrastructure/registry.py:2136`).
6. For the text format, leave out of each tool result the `[stdout]` block
   that repeats it (`packages/atif-cli/src/atif_cli/read.py:276`, `:355`);
   JSON keeps the stored text and marks the result `stdout_repeat`.
7. Share the character budget across the steps, then across each step's
   texts, and cut a text over its share in the middle with the helper every
   command clips with
   (`packages/atif-cli/src/atif_cli/output.py:186`,
   `packages/atif-cli/src/atif_cli/read.py:393`, `:254`).
8. Emit JSON or the labeled transcript, with the reference of the returned
   window, what was cut, and the flags that continue (`:470`, `:543`).

### Related

- `packages/atif-duck/src/atif_duck/domain/catalog.py:815`
- `packages/atif-cli/src/atif_cli/errors.py:30`

## `analyze`: orchestrate the analytics stages

Entry point: `packages/atif-cli/src/atif_cli/app.py:2936`

1. Refuse to run as uid 0 (`:3079`). Resolve `AnalyticsSettings`, reusing the corpus-root
   resolution the other commands share, then let `--max-sessions` and `--max-cost-usd` override the
   env ceilings so a crontab line carries its spend cap visibly (`:3102-3105`).
   `--llm-only` is accepted and dropped, since every stage is an LLM stage.
2. On a real run, ask whether each model host the selected stages call has a credential, and
   exit 78 naming the host when no credential can be confirmed for one, before the lake is
   opened or a session is read. The check reads presence alone: one of the host's key variables
   is set, to a value with no whitespace at an end, or for `bedrock` the AWS credential chain
   yields credentials. It calls no model, so a key the
   host refuses surfaces from the first call instead
   (`packages/atif-analytics/src/atif_analytics/application/analyze.py:103-128`,
   `packages/atif-models/src/atif_models/infrastructure/readiness.py:348-393`). A dry run skips
   the check.
3. Open the lake's session source when the lake holds the corpus. Otherwise warn once and open the
   source that stages each session from its stored document (`--no-lake` forces it):
   `packages/atif-cli/src/atif_cli/app.py:3231`. Build one `CorpusReader` over
   it, shared by every stage: the steps memo is the expensive part and every
   stage walks the same sessions
   (`packages/atif-analytics/src/atif_analytics/application/analyze.py:182`,
   `packages/atif-analytics/src/atif_analytics/infrastructure/corpus_reader.py:379`).
4. Construct the run-wide `RunBudget` from `llm_max_cost_usd_per_run`, priced
   from the providers' running actual usage rather than estimates:
   `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:118`.
5. Walk the stages in the order the table declares them: classify, conflicts, friction, and
   perceived unless a `--skip-<stage>` flag removes one, then narrate only under `--narrate` and
   review only under `--review`
   (`packages/atif-analytics/src/atif_analytics/application/analyze.py:225-232`, `:62-84`). A
   stage's calls go to the host its model resolves to: `ATIF_SQL_LLM_HOST`, which is `bedrock`
   unless set, or the host a `host:name` model setting names for that stage
   (`packages/atif-models/src/atif_models/infrastructure/settings.py:188-205`). A stage entered
   with the budget already exhausted is
   skipped with nothing stamped, its consecutive-skip streak persisted, and the
   log escalates to ERROR at three consecutive runs:
   `packages/atif-analytics/src/atif_analytics/application/analyze.py:235-251`,
   `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/checkpointer.py:220`.
6. When a host rejects a stage's call for a reason no retry can change (a missing or refused
   credential, a model the host does not serve, a used-up quota), or the client for a host
   cannot be built, the stage raises
   `ProviderMisconfigured` out of `run_analyze`. The rows finished before it are written and
   stamped, no rejected unit is queued for retry, no later stage runs, and the command exits 78,
   kind `host_not_ready`
   (`packages/atif-analytics/src/atif_analytics/application/analyze.py:155-160`,
   `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:342`,
   `packages/atif-cli/src/atif_cli/app.py:3135-3146`). A request the host rejects for any other
   reason, an input over the context window for one, is that one unit's: it goes to the retry
   queue with the attempt counted and the run carries on
   (`packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1294-1338`).
   One case of that ends the run all the same. When three or more units of a stage are
   rejected with no named cause, no unit of the stage was answered, and none failed another
   way, the stage stops dispatching after that batch, queues those units with the attempt
   counted, and raises `ProviderMisconfigured`; one or two such units are queued and the run
   carries on
   (`packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:188-279`,
   `packages/atif-analytics/src/atif_analytics/application/analyze.py:162-166`).
7. Emit the per-stage summary carrying `budget_exhausted` and, on a real run,
   `llm_spent_usd`:
   `packages/atif-analytics/src/atif_analytics/application/analyze.py:273-275`,
   `packages/atif-cli/src/atif_cli/app.py:3158`.

Without `--no-dry-run` every stage returns a plan and no call is made
(`packages/atif-cli/src/atif_cli/app.py:3126`).

### Related

- `packages/atif-analytics/src/atif_analytics/infrastructure/settings.py:68`
- `packages/atif-analytics/src/atif_analytics/domain/layout.py:56`
- `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:47`
- `packages/atif-analytics/src/atif_analytics/infrastructure/parquet_cache.py:90`

## `classify`: the shape of the four judgment stages

Entry point: `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:387`

`conflicts`, `friction`, and `perceived` are entered the same way from the
stages table and share this shape through `_shared.py`. classify and conflicts
admit only `interactive` sessions; friction and perceived read only human
turns, the main-chain user steps whose author is `human`. Narrate and review are entered from
the same table and do not share the shape; each has its own section after this one.

1. Resolve the layout, the reader, and the sharded parquet cache, then resolve
   the model through the atif-models registry, by the stage's model setting when one is set
   and by its size otherwise (no pipeline writes down a model id), and build the one adapter
   atif-models has for every host, bound to the spec's host and model id. Building it makes no
   client and reads no credential:
   `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:387`,
   `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:68`,
   `packages/atif-models/src/atif_models/infrastructure/providers.py:20`.
2. Under `dry_run`, the default, return a plan dict whose input tokens are
   measured from the actually rendered transcripts at the resolved model's
   `chars_per_token` ratio and whose session count is the same newest-first
   cap the real run applies:
   `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:323`.
3. Anti-join the cache for session ids already written, then drop sessions
   whose last-step timestamp and mtime bounds are unchanged since the last run (`:119`,
   `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/checkpointer.py:139`).
4. Drain the retry queue back into the admission set, then subtract units with
   a live entry (inside backoff or past the attempt cap) because the retry
   queue is the single re-admission gate and the checkpoint path would re-bill
   them:
   `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/retry_queue.py:145`,
   `:176`.
5. Walk newest-first and stop admitting at `llm_max_sessions_per_run` so a
   deferred session is never rendered; a session that renders to nothing, or
   whose kind isn't `interactive`, is checkpointed at current bounds instead of
   re-rendered every tick:
   `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:151-182`.
   The rendered transcript carries each tool result as a size stub,
   `[tool_result <id> <ts>] (N chars omitted)`, unless
   `ATIF_SQL_SESSION_TEXT_TOOL_RESULT_BODIES` turns the bodies on:
   `packages/atif-analytics/src/atif_analytics/domain/transcript.py:407-412`.
6. Dispatch each write chunk in budget-checked sub-batches of
   `BUDGET_CHECK_BATCH`, advancing the cursor by what was actually sent so a
   mid-chunk budget stop leaves the remainder unstamped rather than silently
   skipped. Each call sends the stage's system prompt and a user message
   holding the fenced transcript followed by the one-line request:
   `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:282`,
   `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:223`,
   `packages/atif-analytics/src/atif_analytics/application/prompts.py:1086`,
   `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1265`.
   Dispatch also stops after a sub-batch in which a unit drew `ProviderMisconfigured`, since
   the next one would be rejected the same way
   (`packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:321-322`).
7. Hold back the units whose call failed with `ProviderMisconfigured`: each gets no row and
   no retry entry, as a unit that was never sent, so the next run picks it up
   (`packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:244`,
   `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:342`). Route
   each remaining result: a `RefusalError` is terminal and writes the documented
   `goal='[refused]'` sentinel row so the refusal is queryable and never
   re-billed, while any other exception enqueues a retry
   (`packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:254`).
8. Write the chunk as a parquet part, checkpoint the completed sessions at
   current bounds, and clear them from the retry queue:
   `packages/atif-analytics/src/atif_analytics/infrastructure/parquet_cache.py:160`,
   `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:295-301`.
   Then, when step 7 held a unit back, raise its `ProviderMisconfigured`, which ends the stage
   and the run (`:313-317`).

### Related

- `packages/atif-analytics/src/atif_analytics/application/use_cases/conflicts.py:363`
- `packages/atif-analytics/src/atif_analytics/application/use_cases/friction.py:533`
- `packages/atif-analytics/src/atif_analytics/application/use_cases/perceived.py:370`
- `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:383`
- `packages/atif-models/src/atif_models/domain/ports.py:185`

## `narrate`: a plain-language account of each window, and a story per session

Entry point: `packages/atif-analytics/src/atif_analytics/application/use_cases/narrate.py:1166`

Narrate runs only under `analyze --narrate`. It describes and does not judge, so it takes every
session kind. It writes three views: `session_narration` (one row per window),
`subagent_stories`, and `session_stories`.

1. Resolve the caches, the checkpoint, and the model. The provider is built with the model's own
   output limit as the cap on every call, so a narration is not cut short (`:1204`).
   `ATIF_SQL_LLM_MODEL_NARRATE` and `ATIF_SQL_LLM_EFFORT_NARRATE` pick a model and a reasoning
   effort for this stage alone
   (`packages/atif-models/src/atif_models/infrastructure/settings.py:119-120`).
2. Under `dry_run`, return the windows a real run would narrate and their measured cost, and
   write nothing (`packages/atif-analytics/src/atif_analytics/application/use_cases/narrate.py:1083`).
3. Admit sessions newest-first up to `llm_max_sessions_per_run`: drop the ones whose checkpoint
   bounds have not moved, add the due retry-queue entries, and subtract the blocked ones. No
   session is loaded to decide (`:948-995`).
4. Load one session: its full steps, the subagents the converter declared, and the queued task
   notifications from its session events (`:605-610`). `split_streams` separates the main chain
   from one stream per subagent, and `link_subagents` finds the call that launched each subagent
   and the step where it came back
   (`packages/atif-analytics/src/atif_analytics/domain/narration.py:366`, `:475`).
5. Prepare each stream once as the calls see it: step text longer than a window is cut to its
   opening, and each tool result is cut to its first 300 and last 200 characters, or its first 300
   and last 300 when it failed. A result the harness saved to a file is excerpted from the copy in
   the session's source archive
   (`packages/atif-analytics/src/atif_analytics/application/use_cases/narrate.py:537-558`,
   `packages/atif-analytics/src/atif_analytics/domain/narration.py:606`).
6. Narrate a stream's subagents before the stream itself, siblings side by side, so the window
   where the work of a subagent ends can be shown its digest
   (`packages/atif-analytics/src/atif_analytics/application/use_cases/narrate.py:727-747`).
7. Plan the stream's remaining windows from its read position, which is its last stored window
   row: `resume_position` finds the step after the last narrated one, and `plan_windows` cuts
   what follows at boundary marks. A window under 2,000 rendered characters runs on past a mark.
   A window closes before the step that would take it past 30,000, so only a single step that
   renders larger than that gets a window over the ceiling, and one window's rendering is cut at
   four times the ceiling, 120,000 by default. Numbering continues from the next `window_index`
   (`:645-668`, `:296-299`, `:528`,
   `packages/atif-analytics/src/atif_analytics/domain/narration.py:713`, `:729-731`, `:225-228`).
8. Make one call per window, in order. The dollar ceiling is checked before each call. The
   message carries the previous window's narration, that window's last raw steps, the subagent
   notes, and the new window's steps. The reply becomes one `session_narration` row with the
   window's first and last step uuid; a refused window is written as a row whose three fields read
   `[refused]`, so the chain of windows stays whole
   (`packages/atif-analytics/src/atif_analytics/application/use_cases/narrate.py:770-819`).
9. Fold the windows of a subagent into a `subagent_stories` row with a short digest (`:827`), and
   once every stream is narrated fold the main chain's narrations and those digests into one
   `session_stories` row (`:881`). These calls send narrations, not steps.
10. Per batch of sessions, write the buffered rows before stamping anything, then checkpoint the
   sessions that completed and clear them from the retry queue. A failed session goes on the retry
   queue and keeps the windows it wrote. A session the ceiling stopped is not checkpointed and
   continues from its windows on the next run (`:1013-1074`).
   A session whose call failed with `ProviderMisconfigured` is neither queued nor checkpointed:
   once the batch's other sessions are stamped, the error is raised and ends the run
   (`:1033`, `:1069-1072`).

### Related

- `packages/atif-analytics/src/atif_analytics/application/prompts.py:1114`
- `packages/atif-analytics/src/atif_analytics/application/prompts.py:1286`
- `packages/atif-analytics/src/atif_analytics/domain/models.py:389`
- `packages/atif-duck/src/atif_duck/domain/catalog.py:462-464`

## `review`: where the agent fell short, as findings with checked quotes

Entry point: `packages/atif-analytics/src/atif_analytics/application/use_cases/review.py:1023`

Review runs only under `analyze --review`, after narrate. It writes `session_findings` (one row
per finding, an `expected` and an `actual` under one of nine checklist headings) and
`session_reviews` (one row each time a session is reviewed).

1. Resolve the caches and the model. With `ATIF_SQL_LLM_MODEL_REVIEW` unset, the model is
   `claude-sonnet-5-6` on a host that serves it (`bedrock` and `anthropic`), and the stage's
   size in the configured family on a host that does not. On `bedrock` with no family and no
   narrate model set, that puts review on another vendor's model than the narrate stage's
   `gpt-6-luna`. A `host:name` value sends this stage's calls to another host
   (`packages/atif-models/src/atif_models/infrastructure/settings.py:130`, `:159-174`). Read the
   operator's goal file when `ATIF_SQL_REVIEW_GOAL_FILE` names one; the goal and the checklist make
   the `rubric_digest` stamped on every row
   (`packages/atif-analytics/src/atif_analytics/application/use_cases/review.py:233`, `:258`).
2. Admit sessions as narrate does. Then, on the default route, leave out a session with no
   narration row (counted as `unnarrated`), and on either route a session whose kind
   `review_skip_kinds` names, turn audits by default
   (`:782-859`).
3. Prepare the session's steps for a review call: tool arguments at 2,000 characters, and each
   tool result as its first 1,500 and last 1,500 characters (`:361-371`,
   `packages/atif-analytics/src/atif_analytics/infrastructure/settings.py:161-165`).
4. On the default `narration` route, locate the session's narrated windows in its streams. A
   session that grew past its last narrated step is left for a later run
   (`packages/atif-analytics/src/atif_analytics/application/use_cases/review.py:410-457`, `:534-537`).
5. Make the triage call: it reads the session's story and every window's narration and names the
   windows worth opening, at most `review_max_windows` (`:542-552`). The session's last main-chain
   window is opened too, because it holds the agent's closing report (`:613-636`).
6. Render the opened windows' steps, each under a `[step N]` line
   (`packages/atif-analytics/src/atif_analytics/domain/review.py:163`), and pack them into calls
   of `review_call_max_chars`, 40,000 by default and about one window each. Windows are never
   split, so a window larger than the ceiling gets a call of its own (`:357-362`), and one step's
   rendering is cut at four times the narrate window ceiling
   (`packages/atif-analytics/src/atif_analytics/application/use_cases/review.py:566-572`,
   `:373-384`).
7. Make each review call under the dollar ceiling. A refused call is terminal: the session gets a
   review row whose status is `refused` (`:574-602`).
8. Check every finding's quotes. `check_citations` searches each named step for its quote,
   verbatim after whitespace is collapsed
   (`packages/atif-analytics/src/atif_analytics/domain/review.py:291`). A finding with a quote
   that isn't there, a step number the call wasn't shown, or no quote at all is dropped and counted
   on the review row, never stored
   (`packages/atif-analytics/src/atif_analytics/application/use_cases/review.py:674-697`).
9. Keep one row per `finding_key` (session, heading, anchor step), write the findings before the
   review row, and checkpoint the session (`:608-611`, `:397-404`). A review row with no finding
   rows says the session was read and nothing was found.
   A session whose call failed with `ProviderMisconfigured` is neither queued nor checkpointed:
   once the batch's other sessions are stamped, the error is raised and ends the run
   (`:897`, `:924-927`).

On the `steps` route (`ATIF_SQL_REVIEW_ROUTE=steps`), steps 4 and 5 are replaced: every stream is
cut into windows by the narrate planner and every window is opened. No narration is read and
no triage call is made (`:459-480`).

### Related

- `packages/atif-analytics/src/atif_analytics/application/prompts.py:1530`
- `packages/atif-analytics/src/atif_analytics/application/prompts.py:1552`
- `packages/atif-analytics/src/atif_analytics/domain/review.py:62`
- `packages/atif-duck/src/atif_duck/domain/catalog.py:465-466`

## `embed`: backfill step embeddings into the Lance store

Entry point: `packages/atif-cli/src/atif_cli/app.py:3314`

1. `--install-extension` installs DuckDB's lance extension and exits without reading the store
   or calling a model (`:3464-3466`, `:3274`). `--prune-orphans` takes its own path, described
   after these steps.
2. Refuse a real run with no scope: without `--limit`, `--all`, or
   `--dry-run` the command exits 64, so a mistyped invocation cannot start a
   full backfill (`:3480`).
3. Decide the provider for this corpus: the one `ATIF_SQL_EMBED_PROVIDER` names, else the paid
   provider whose store the corpus already holds, else the local provider. A corpus that holds
   stores from two or more paid providers is undecided, and the command exits 78 naming them
   (`:3494`, `packages/atif-embed/src/atif_embed/infrastructure/settings.py:229-256`,
   `packages/atif-embed/src/atif_embed/domain/provider_default.py:44-81`). On a real
   run, exit 78 with what to install or set when the selected provider can't run: the `local`
   extra is absent under `gemma`, the `cohere` extra is absent under `cohere-api`, or none of
   the provider's key variables is set under `openai`, `google`, or `cohere-api`, or the one
   that is set holds whitespace at an end. The check
   comes before anything is downloaded or written, imports none of the libraries, and makes
   no request
   (`packages/atif-embed/src/atif_embed/infrastructure/providers.py:64-96`,
   `packages/atif-cli/src/atif_cli/app.py:3496-3503`). Then install the lance
   extension when it is missing; a failed install is
   logged as a warning and the run goes on (`:3504`, `:3293-3303`). A dry run installs nothing
   (`packages/atif-embed/src/atif_embed/application/embed.py:137`).
4. Resolve the Lance URI from `EmbedSettings`, defaulting to the selected provider's directory
   under the corpus root: `<corpus_root>/embeddings_lance` under `cohere`;
   `embeddings_lance_openai`, `embeddings_lance_google`, or `embeddings_lance_cohere_api` under
   a vendor API; and under `gemma`
   `<corpus_root>/embeddings_lance_gemma_q4` or `<corpus_root>/embeddings_lance_gemma` by variant
   (`packages/atif-embed/src/atif_embed/infrastructure/settings.py:486`,
   `packages/atif-embed/src/atif_embed/domain/provider_table.py:250-255`).
5. Read the store's uuid-to-text-hash map once, then stream candidates whose
   hash is absent or stale through `TextRowsPort`; the staleness comparison
   happens before the limit cap so `--limit N` always makes N rows of progress
   (`packages/atif-embed/src/atif_embed/domain/discovery.py`). With a lake
   that holds the corpus, the rows come from its `steps` table
   (`packages/atif-embed/src/atif_embed/infrastructure/lake_text_rows.py`,
   over `packages/atif-duck/src/atif_duck/infrastructure/lake_steps.py`),
   and only the uuids a lake snapshot touched since the watermark in the
   store directory are read; otherwise atif-cli hands the reader the step texts it stages from
   each session's stored document through atif-duck, 64 sessions per statement
   (`packages/atif-embed/src/atif_embed/infrastructure/corpus_text_rows.py:46`,
   `packages/atif-cli/src/atif_cli/embed_lake.py:104`).
   Reading that map is the first thing to open the store, so a store whose
   Lance dataset the extension can't open stops the run here with
   `EmbeddingStoreUnreadable` (exit 78), before any text reaches the
   embedder. The extension leaves such a dataset out of the catalog instead
   of failing, so without the check the store would read as empty, the
   whole corpus would go to the embedder, and the write would then fail on
   the dataset already there
   (`packages/atif-embed/src/atif_embed/application/embed.py:142`,
   `packages/atif-embed/src/atif_embed/infrastructure/lance_store.py:320-329`).
6. Under `--dry-run`, count candidates and return the plan dict, returning
   before boto3, ONNX Runtime, or pydantic-ai is imported:
   `packages/atif-embed/src/atif_embed/application/embed.py:145`.
7. Build the selected provider's embedder once (`:191`): the local adapter under `gemma`, the
   Bedrock adapter under `cohere`, and the pydantic-ai adapter under `openai`, `google`, or
   `cohere-api` (`packages/atif-embed/src/atif_embed/infrastructure/providers.py:42-61`). Then
   refuse to append when the
   store's stamped model and dimension differ from the live embedder's, because
   mixing vector spaces corrupts kNN silently
   (`packages/atif-embed/src/atif_embed/application/embed.py:198-208`,
   `packages/atif-embed/src/atif_embed/domain/embedding_guard.py:43`).
8. Per chunk, a multiple of the batch size so a checkpoint boundary never
   splits a provider batch: embed the texts and drop rows the provider failed,
   leaving them pending for the next run
   (`packages/atif-embed/src/atif_embed/application/embed.py:176`,
   `packages/atif-embed/src/atif_embed/infrastructure/cohere_bedrock.py:310`). Under a vendor
   API a rejected key or an unknown model is not a failed row: the adapter raises
   `EmbeddingProviderMisconfigured`, which is terminal, and the command exits 78
   (`packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:928-929`,
   `packages/atif-embed/src/atif_embed/domain/errors.py:101-111`). The adapter raises the same
   error when a call ends with three or more texts refused one at a time, no request answered,
   and none lost to a transient failure or a used-up quota; one or two refused texts are
   failed rows (`packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:1181-1185`).
9. Delete stale rows under the same uuid before appending the fixed-size
   float32 array frame, so text that changed cannot leave two rows fanning the
   kNN join out: `packages/atif-embed/src/atif_embed/application/embed.py:246-251`,
   `packages/atif-embed/src/atif_embed/infrastructure/lance_store.py:660`.
10. Compact every eight chunks to bound fragment count, and once more on the
   way out. Each compaction is `OPTIMIZE` and then `VACUUM LANCE`, which drops
   the versions created more than an hour ago. VACUUM runs even when OPTIMIZE
   fails, so a stretch of commit conflicts can't let old versions pile up;
   either failure is a warning, and the next run tries again. No vector index is built, because `search`
   ranks by an exact scan:
   `packages/atif-embed/src/atif_embed/application/embed.py:284`,
   `packages/atif-embed/src/atif_embed/infrastructure/lance_store.py:487`.
11. When no row failed, hand the store's row count to `TextRowsPort.commit`:
   the lake reader moves its watermark to the snapshot it read, unless the
   run stopped at `--limit` (`packages/atif-embed/src/atif_embed/application/embed.py:302`).

`embed --prune-orphans` is a separate path: it compares the store's uuids with
every step's primary uuid in the lake and reports (or, with `--no-dry-run`,
deletes) the ones no step names (`packages/atif-embed/src/atif_embed/application/prune.py:32`). A
real prune is refused, exit 78, while any session of the corpus is pending a lake write
(`packages/atif-cli/src/atif_cli/app.py:3551-3563`).

### Related

- `packages/atif-embed/src/atif_embed/domain/ports.py:38`
- `packages/atif-embed/src/atif_embed/domain/ports.py:88`
- `packages/atif-embed/src/atif_embed/domain/ports.py:112`
- `packages/atif-embed/src/atif_embed/domain/errors.py:35`
- `packages/atif-cli/src/atif_cli/app.py:3525`

## `search`: ranked text by default, embeddings on request

Entry point: `packages/atif-cli/src/atif_cli/app.py:3613`

Every mode starts the same way: refuse to run as uid 0, refuse `--all-corpora` with `--no-lake`,
resolve the mode (`--mode`, else `ATIF_SQL_SEARCH_MODE`, else `lexical`), and parse `--since`,
`--until` and `--kind`, all before anything is opened.

The default mode, `--mode lexical`, calls no model
(`packages/atif-cli/src/atif_cli/search_text.py`):

1. Resolve the flags into a request, in any mode: the query text must not be blank, `-k` is
   at least 1 (and at most 100 in the lexical and hybrid modes), `--in` names surfaces, and `--kind` names kinds
   (`build_request`, `default_kinds`). With no `--kind` and no `--session-id` the request leaves
   `turn_audit` sessions out. A value it can't use exits 64 before anything is opened.
2. Open the corpus as `find` does: attach the lake when it holds the corpus, else read the
   sessions staged from their stored documents after a warning, and register the catalog with
   `search_text` bound over the
   text index under the lake root.
3. Ask whether there is an index to rank (`unavailable` in
   `packages/atif-duck/src/atif_duck/infrastructure/text_search.py`). No dataset, or no `lance`
   extension, exits 2 with kind `no_text_index`. With the extension the hint names
   `atif-sql materialize` or `atif-sql lake rebuild`. Without it no index can be built, so the
   hint names `find`, and `atif-sql embed --install-extension` followed by `materialize`.
   Nothing is installed here.
4. With the lake attached, compare the index's state file with the lake's newest snapshot, and
   warn on stderr when the index is behind. The search still runs.
5. Call `search_text` with the query, `-k` and a candidate pool, and with the window, the
   session, the surfaces, and the kinds left out as its scope arguments, all bound as
   parameters. The macro ranks passages by BM25 inside the `lance` extension with the scope
   pushed into the scan, keeps each step's best passage, and returns the best steps in order,
   each with its session's kind and with how many passages the index returned.
6. Widen the pool when it has to (`lexical_rows`). The pool starts at ten passages per step
   wanted. When the index returned as many passages as were asked for and they belong to fewer
   than `-k` steps, ask again with four times as many, up to 25,600.
7. Emit each hit's session id, step id, time, source, the surface that matched, the tool name for
   an arguments hit, the score, the session kind, a snippet, `corpus` under `--all-corpora`, and
   the step reference `read` opens. On a pipe the hits are the `hits` array of one object that
   also states the search as it ran, and a table ends with a line that names the kinds left out
   (`emit_hits`).

With `--mode hybrid` the request is checked the same way first. An `--in` that leaves `message`
out leaves the dense ranking nothing to read, so that search runs the seven lexical steps,
embeds nothing, and says so in `ranking`. Otherwise the command follows the first four dense
steps, listed next, through the embedded query, with the text index bound as well and checked
after the store, so a corpus with nothing embedded exits 2 with
`no_embeddings` as `dense` does, and a search that cannot run embeds nothing. It then calls
`hybrid_search` with the query, its vector, `-k`, the scope, and the similarity floor of the
provider that embedded the query (`hybrid_rows`). The macro ranks the best steps of each side
(20, or two per step wanted), keeps to the dense side the steps whose message could have been
embedded and whose similarity clears the floor, joins the sides on the step, and orders by the
fused value. The lexical side leads: a step it ranks `r` is worth `2 / (20 + r)` plus
`1 / (20 + e)`, where `e` is the better of its dense rank and `r`, or `r + 1` when the dense
side didn't find it, and a step the dense side alone found is worth `1 / (20 + its rank)`
(`packages/atif-duck/src/atif_duck/domain/fusion.py`). When one long step filled the lexical
side's pool, the command runs the statement again with a larger one.

With `--mode dense` the request is checked the same way first, audits are left out by the same
rule, and the output has the same shape:

1. Refuse to run as uid 0 (`packages/atif-cli/src/atif_cli/app.py:3903`). Resolve the corpus root, the Lance URI, and the expected
   model and dimension from `EmbedSettings` (`:3968-3972`,
   `packages/atif-embed/src/atif_embed/infrastructure/settings.py:495`).
2. Attach the lake as `query` does (or stage the sessions from their stored
   documents after a warning), then register the full catalog on a fresh
   in-memory connection; a registration failure or a provider mismatch leaves
   through the classified-error path (a provider mismatch exits 65):
   `packages/atif-duck/src/atif_duck/infrastructure/registry.py:2220`,
   `packages/atif-cli/src/atif_cli/duck_errors.py:97`. `--all-corpora` scopes
   the steps to every corpus the lake holds and binds `message_embeddings`
   over each corpus's store (`register_vss_stores`).
3. Count `message_embeddings` before embedding anything: an empty or absent store exits 2 with the
   backfill hint instead of returning an empty result that reads like "no
   matches" (`packages/atif-cli/src/atif_cli/app.py:4016`). A store on disk
   that no installed lance extension can read exits 78 before the count
   (`:4001-4014`). When the count is 0, a store directory whose Lance
   dataset the extension can't open exits 78 too, naming the store,
   because it binds as an empty table and embedding into it can't help
   (`:4016-4034`).
4. Embed the query text with the selected provider: Cohere on Bedrock in `search_query`
   float mode (it forces float for queries even when documents
   were stored int8), EmbeddingGemma 2 under its search prompt, or a vendor API under its query
   input type where it has one:
   `packages/atif-embed/src/atif_embed/application/embed.py:315`,
   `packages/atif-embed/src/atif_embed/infrastructure/cohere_bedrock.py:401`,
   `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:1202`.
   Under `gemma` the query stays on this machine, and under each of the other four providers it
   is one request to the provider's host.
5. Bind the query vector, the optional session, time and kind filters, and `k`
   as parameters rather than interpolating them: `packages/atif-cli/src/atif_cli/app.py:4186-4201`.
6. Order by `array_cosine_distance` ascending with a `LIMIT`, which DuckDB runs
   as an exact top-k over a full scan of the Lance table (no vector index is
   read); cosine is the only magnitude-invariant choice against int8-cast
   document vectors whose magnitudes run into the thousands (`:4132`). Hits
   with the same similarity are ordered by session id, then step id, then
   corpus under `--all-corpora`, so a repeated search returns them in the
   same order (`:4133`).
7. Join back to `steps` on the first entry of `source_uuids` for the step's
   id, time, source and a 200-character snippet, selecting cosine similarity
   as the reported score (`:4121-4130`).
8. Look up the kind of each hit's session with the session ids bound as one
   list (`:4151-4155`), then emit uuid, session id, snippet, and similarity
   (plus `corpus` under `--all-corpora`), the step's id, time and source, the
   session kind, and the step reference `read` opens; a DuckDB error classifies to
   its own exit code (`:4087-4090`,
   `packages/atif-cli/src/atif_cli/output.py:344`).

### Related

- `packages/atif-duck/src/atif_duck/infrastructure/registry.py:1579`
- `packages/atif-duck/src/atif_duck/domain/embedding_guard.py:56`
- `packages/atif-cli/src/atif_cli/errors.py:30`

## Refresh lane: the scheduled driver

Entry point: `scripts/atif-sql-refresh.sh:282`

The script takes one lane per invocation. The `materialize` lane and the `llm` lane can call
paid models, the first through its `embed` step when the corpus's embedding provider is a paid
one (`cohere`, `openai`, `google`, or `cohere-api`) and the second through
`analyze`; the `compact` lane calls none.

1. Pin the identity trio once from the invoking environment and unset
   `AWS_PROFILE` and `AWS_DEFAULT_PROFILE`, because an inherited profile name
   with no matching config entry makes botocore raise at credential resolution
   before Bedrock is reached (`:257-262`, `:269`).
2. Normalize the lane argument before it names a lock file, so two spellings of
   one lane cannot take two locks; an unknown mode exits 64 rather than
   defaulting to a plane. The removed `structural` lane (and `struct`) still
   parses: it logs one "lane removed" line and exits 0 (`:282-290`, `:286-289`).
3. Read the rotated Bedrock bearer token at run time and export it only when
   non-empty, because botocore treats an empty value as a real broken
   credential and skips the default chain (`:366-370`).
4. Resolve the corpus list (the primary config directory first, then each
   `ATIF_SQL_EXTRA_CONFIG_DIRS` entry) and export both `CLAUDE_CONFIG_DIR` and
   `ATIF_SQL_SOURCE_ROOT` per corpus so the source root and the corpus slug
   stay coherent (`:527-537`, `:1000-1001`).
5. Resolve the CLI through the override, then a user install, then the
   workspace venv script, and take a nonblocking per-lane `flock`: a busy lane
   skips this tick rather than queueing behind it (`:544-550`, `:556-562`).
   Holding its lock, the lane rotates the log once it has passed
   `ATIF_SQL_REFRESH_LOG_MAX_SIZE` (default `10M`; `off` never rotates): the log
   is renamed to `.log.1`, older files shift up, and the newest
   `ATIF_SQL_REFRESH_LOG_KEEP` (default 3) are kept. A rotated file is the
   log's name plus a number from 1 to 999, and rotation deletes nothing else:
   a copy set aside under another name stays. A limit of `0` refuses the lane
   with exit 64, because it would rotate on every tick; `off` is the spelling
   for no limit. A rotation lock of its own keeps two lanes from shifting the
   same files, and the lane that gets it measures the log again first.
   Renaming means a CLI call another lane has running keeps writing to the
   file it opened, so no line is lost (`:569-621`).
6. On the `llm` lane, probe `atif-sql --help` for `analyze` and exit 0 when it
   is absent, so an armed crontab line against an older CLI is a no-op instead
   of a nightly error (`:725-731`).
7. Run the lane per corpus. The `materialize` lane runs `materialize` and then a bounded
   `embed --limit 500` (`:908`, `:889`). The `llm` lane runs
   `analyze --no-dry-run --llm-only --max-sessions 1000000 --max-cost-usd 1000000`,
   the only line in the file that makes `analyze` spend, with both caps set out of reach on
   purpose (`:949`). That line passes neither `--narrate` nor `--review`, so the lane runs the
   four judgment stages. When it exits 78, which `analyze` does when no credential can be
   confirmed for a model host the run calls, or a host ends the run, the lane logs one
   `TERMINAL` line and fails after it (`:950-952`). The script holds the vendors' API keys
   out of its own environment and hands them to `embed`, to `analyze --no-dry-run` and to
   `status` alone (`:380-408`). The `materialize` lane then runs one extra
   `materialize --agent codex` pass over the Codex rollouts, with no embed
   step (`:993`).
8. On embed exit 78, write a terminal marker that records the store path, its
   mtime, the reason, and a cause line: the provider in force with whether its
   libraries are installed and whether it is ready to call (for a vendor API, its
   key set), the keys file's time and size, and a checksum of
   `ATIF_SQL_EMBED_MODEL_ID` and of `ATIF_SQL_OUTPUT_DIMENSION` as the lane's
   environment holds them. Suppress further embeds for that corpus until the
   store or that line changes; every other nonzero exit stays transient and
   retries next tick (`:893-898`, `:864-885`, `:498-520`, `:808-826`). A tick on which `atif-sql status` prints no report runs no
   embed and neither reads nor writes the marker, since the store and the provider in force
   are then unknown (`:849-860`).
9. The `compact` lane runs `atif-sql lake compact --memory-limit 2GiB` once
   (not per corpus; `ATIF_SQL_REFRESH_COMPACT_MEMORY_LIMIT` changes the
   budget) under a 4G scope, after taking the materialize lane's lock too (waiting up to
   `ATIF_SQL_REFRESH_COMPACT_WAIT_SECONDS`), so no materialize tick writes the
   lake while it runs; a CLI without `lake` skips with one line (`:642-660`).
10. After compaction, whether it ran, skipped or failed, the `compact` lane
    runs `atif-sql status --vector-probe` once per corpus and logs
    `vector-probe <corpus>: rows=<n> scan_s=<s>` (`:679-713`). When the median
    `scan_s` of that corpus's last 7 such lines passes 2.0 s it also logs a
    `TRIP` line, the signal to move `search` onto a vector index; with fewer
    than 7 lines there's no median yet (`:667-677`, `:709`). The median reads
    the rotated log files with the live one (`:623-631`). A failing probe is
    a `WARN` line that leaves the lane's exit code alone, a corpus with no
    store is one skip line, and a CLI without the flag skips the probe
    (`:685`, `:697`, `:703`).

### Related

- `scripts/atif-sql-refresh-selftest.sh:164`
- `scripts/atif-sql-refresh-selftest.sh:177`
- `scripts/atif-sql-refresh-selftest.sh:1051`
- `packages/atif-cli/src/atif_cli/cron.py:53`
- `packages/atif-cli/src/atif_cli/app.py:159`

## Minor flows

- status: entry at `packages/atif-cli/src/atif_cli/app.py:1744`. Read-only
  freshness report: scans source mtimes and replays the same pure plan
  `materialize` would build, generation staleness included, without converting anything, so its stale,
  up-to-date, and live counts are exactly what a pass would do
  (`packages/atif-corpus/src/atif_corpus/application/materialize.py:1485`). It also reports the
  storage layout, whether vector search is ready,
  and the lake's state with the corpus's pending sessions
  (`packages/atif-cli/src/atif_cli/app.py:1919-1921`). `--vector-probe` replaces the report with
  one timed exact scan of the embeddings store, using a stored vector as the query so nothing is
  embedded (`:1870-1872`, `packages/atif-cli/src/atif_cli/vector_probe.py:87`).
- find: entry at `packages/atif-cli/src/atif_cli/find.py:354`. Resolves the flags into
  one request (`:160`), with the window and the kinds parsed by the module
  `sessions` and `search` share (`packages/atif-cli/src/atif_cli/scope.py:96`,
  `:127`), opens a sized connection with the catalog registered and the embeddings
  store left unbound (`packages/atif-cli/src/atif_cli/app.py:2781`), and runs the `find_text`
  macro once with every value bound, ordered by terms held and then recency (equal hits by
  session, step, surface, tool name, and snippet, so the order repeats), with one row past
  the cap fetched so `more` needs no second query
  (`packages/atif-cli/src/atif_cli/find.py:247`,
  `packages/atif-duck/src/atif_duck/infrastructure/find_text.py:136`).
- sessions: entry at `packages/atif-cli/src/atif_cli/sessions.py:279`. Parses the window and
  the kinds the same way, selects one page of session ids, newest first, and reads the lines for
  those ids through the `session_briefs` macro (`:184`). `--cursor` takes the `next_cursor` of the
  page before, which encodes the last line's start time, session id, and corpus, so paging does
  not skip or repeat a session that shares a start instant (`:109-127`). Each line's `ref` is
  the step reference `read` opens (`packages/atif-cli/src/atif_cli/read.py:146`).
- describe: entry at `packages/atif-cli/src/atif_cli/describe.py:149`. Checks the name
  against the static catalog, then reads the view's columns, row count, time range, and two sample
  rows whose long cells are clipped (`:77`).
- export: entry at `export` in `packages/atif-cli/src/atif_cli/export.py`. Resolves a session id
  or a prefix of one (`_resolve`) and writes that session as an ATIF document, to stdout or to
  `-o`: the stored ATIF v2 trajectories document as it is, the events document converted again
  from the session's source archive (`_events_from_archive`), or one ATIF v1 trajectory the SDK
  downgrades to (`downgraded`). A session stored as an ATIF v1 trajectory is printed as it is
  under `--to atif-v1` and upgraded by the SDK under `--to atif` (`_upgraded`). It reads the
  corpus and writes nothing
  to it.
- lake verify: entry at `packages/atif-cli/src/atif_cli/lake.py:329`. For each table and session,
  compares the row count and an order-free content hash of the lake's rows with the same over the
  session's artifacts, reading the published catalog so it needs no lock
  (`packages/atif-duck/src/atif_duck/infrastructure/lake.py:1641`). A difference exits 65, and no
  lake or a stale one exits 78 (`packages/atif-cli/src/atif_cli/lake.py:405-411`, `:392-393`).
- lake status: entry at `packages/atif-cli/src/atif_cli/lake.py:472`. Reads the published
  catalog copy and reports whether the lake is present and current, its corpora, snapshots, files,
  and last write (`packages/atif-duck/src/atif_duck/infrastructure/lake.py:1766`).
- lake compact: entry at `packages/atif-cli/src/atif_cli/lake.py:530`. Under the writer lock,
  merges small files, rewrites delete-heavy ones, expires snapshots older than
  `--expire-older-than-days`, removes unreferenced files once they are an hour old, and publishes a
  fresh catalog copy (`packages/atif-duck/src/atif_duck/infrastructure/lake.py:1873-1898`). A
  DuckDB error exits 70 and publishes nothing (`packages/atif-cli/src/atif_cli/lake.py:612-621`).
- examples: entry at `packages/atif-cli/src/atif_cli/app.py:4247`. Derives one
  runnable example per view and macro from the static catalog, then the hop examples that open a
  row of one object as its steps, and filters by `--category` (which takes `hop`) and
  `--requires`; an unknown value exits 64
  (`packages/atif-duck/src/atif_duck/domain/examples.py:336`, `:170`).
- schema: entry at `packages/atif-cli/src/atif_cli/app.py:4354`. Dumps the
  core and analytics view schemas and macro signatures, each with its
  `requires` value, from the static catalog with no DuckDB import and no
  connection (`packages/atif-duck/src/atif_duck/domain/catalog.py:77`).
- cron install: entry at `packages/atif-cli/src/atif_cli/cron.py:495`. Renders
  the crontab block, plus one comment per removed lane, for a human to paste. It never writes the
  crontab itself (`:143`).
- cron status: entry at `packages/atif-cli/src/atif_cli/cron.py:542`. Finds
  the refresh script from `--script`, else from the lane lines of the user's
  crontab (listed with `crontab -l`, never written), else from the checkout
  the CLI is installed from (`:452-482`, `:270`). Probes
  each lane's flock nonblocking, so the probe perturbs nothing, and parses the
  last completion and last skip per lane out of the refresh log and the files
  it was rotated into, oldest first (`:416`, `:213`, `:231`).
- main: entry at `packages/atif-cli/src/atif_cli/app.py:4584`. Replaces
  loguru's default DEBUG sink with WARNING-and-up (`ATIF_SQL_LOG_LEVEL` widens
  it) so routine reads keep stderr quiet, then hands control to cyclopts.

## See also

- [data flow](../architecture/data-flow.md)
- [state machines](state-machines.md)
- [module map](../architecture/module-map.md)
- [business logic](../insights/business-logic.md)
- [contract map](../insights/contract-map.md)
- [impact analysis](../insights/impact-analysis.md)
- [debugging guide](../insights/debugging-guide.md)

# atif-sql · Data flow

Six flows carry every byte this system moves: session files into the corpus and the lake
(`materialize`), a caller's SQL over the lake (`query`), the retrieval commands that read the same
lake (`sessions`, `find`, `read`, `describe`), model enrichment (`analyze`), embeddings
(`embed`, `search --mode dense`), and the text index with the ranked search over it (`search`).
Each is traced here end to end, with what it reads, what it writes, and what leaves the machine.
Only the fourth and the fifth send anything to a model; `search --mode hybrid` runs the sixth
with the fifth's query embedding.

Every flow begins as a CLI invocation. The distribution declares one entry point, the console
script `atif-sql = "atif_cli.app:main"` (`pyproject.toml:75`), and the `main` it names installs a
loguru sink for warnings and worse and hands control to cyclopts
(`packages/atif-cli/src/atif_cli/app.py:4571`). There is no HTTP, RPC, or queue surface to enter
through.

The other commands are parts of these flows. `convert` (`packages/atif-cli/src/atif_cli/app.py:827`)
is one iteration of flow 1's inner loop whose output is printed or written to a path, not stored
in the corpus. `status` (`:1744`) replays the
plan flow 1 would build and reads the lake's vitals without writing anything. `export`
(`packages/atif-cli/src/atif_cli/export.py`) prints one stored session as an ATIF document:
the stored ATIF v2 trajectories document, the events document converted again from the source
archive, or the ATIF v1 trajectory the SDK downgrades to. `lake rebuild` loads
the lake from every corpus's files and swaps the new directory in, `lake verify` reads both sides
and compares them, `lake compact` merges and expires under the writer lock flow 1 takes, and
`lake status` reads the published catalog copy (`packages/atif-cli/src/atif_cli/lake.py:167`,
`:328`, `:529`, `:471`). `corpus slim` compresses an old-layout corpus in place and deletes its
per-session Parquet only after a lake verify without them comes back clean
(`packages/atif-cli/src/atif_cli/corpus.py:337`). `schema` (`packages/atif-cli/src/atif_cli/app.py:4341`)
and `examples` (`:4234`) answer from static catalog data. The `cron` commands move no data: they
print a schedule and read a log. [Processes](../behavior/processes.md) has the steps of each.

## Flow 1: session files to the corpus and the lake (`atif-sql materialize`)

1. The `materialize` command resolves `CorpusSettings` (pydantic-settings, env prefix
   `ATIF_SQL_`), then passes in what the pure use case does not own: the
   `ConverterPort` adapter, the wall-clock instant, the version stamps for every `meta.json`,
   and the lake's `SessionSink` (`packages/atif-cli/src/atif_cli/app.py:1200-1242`).
2. One pass through the corpus use case runs scan, plan, convert, and write in that order and
   returns a `MaterializationReport` (`packages/atif-corpus/src/atif_corpus/application/materialize.py:1549`).
3. The scanner discovers every session under the source root and separates unreadable
   sessions from absent ones, so a `stat` failure is never mistaken for a deletion (`packages/atif-corpus/src/atif_corpus/infrastructure/scanner.py:291`). It walks whichever layout the
   agent selects, descending exactly `transcript_depth` directories and reporting an unlistable one at
   any level (`packages/atif-corpus/src/atif_corpus/infrastructure/scanner.py:183`). Under the Codex
   layout a rollout counts as `rollout-*.jsonl` or as `rollout-*.jsonl.zst`, and the plain file is
   taken when both exist (`:276-283`).
4. The pure planner partitions the scan into to-materialize, up-to-date, and skipped-live using
   the previous watermark and the quiescence policy; `force` overrides staleness but never
   liveness (`packages/atif-corpus/src/atif_corpus/domain/sessions.py:218`).
5. For each planned session the use case calls `converter.convert` across the port; one session's
   exception is caught and recorded, so a single bad transcript cannot stop the sync (`packages/atif-corpus/src/atif_corpus/application/materialize.py:841`).
   By default the sessions are spread over a process pool (`--workers`, default `min(8, cpu_count)`)
   whose workers each hold a pickled copy of the adapter; the pool changes no output byte (`:980`).
6. The adapter that satisfies `ConverterPort` lives in atif-cli because the independence contract
   forbids atif-corpus from importing atif-converter. It picks the ATIF v2 use case by agent and
   raises `DocumentFindingsError` when the SDK validator has a finding at ERROR severity, so an
   invalid document is a failed session and is never stored. A WARNING finding is returned with
   the document (`packages/atif-cli/src/atif_cli/converter_adapter.py:144-153`, `:205-224`).
7. For Claude Code, `emit_claude_code_v2` reads the source files once (fingerprinted and parsed in
   the same pass, `harbor_adapter.read_session`), maps the records to the events of one ATIF v2
   events document, and has the official `atif` SDK consolidate them into the trajectories
   document and validate it. It builds the loss report, the edges, and the session events from the
   same records, writes the loss report into the document as an `extension` record, and refuses
   the result if any source moved since the read
   (`packages/atif-converter/src/atif_converter/application/emit_claude_code.py:215`,
   `packages/atif-converter/src/atif_converter/application/v2_conversion.py:153`). The side files
   of a subagent are read with the session, and each subagent is a trajectory of its own in the
   document, tied to the call that spawned it.
8. For Codex, `emit_codex_v2` reads the one rollout it is given, plain or zstd-compressed
   (`packages/atif-converter/src/atif_converter/application/emit_codex.py:124`,
   `packages/atif-converter/src/atif_converter/infrastructure/raw_records.py:329`). A sub-agent's
   rollout opens with a copy of its parent's turns. The use case flags those records, and the
   attachments and everything else that reads content take the rollout's own records, while the
   edges and the record counts cover the whole file
   (`packages/atif-converter/src/atif_converter/application/emit_codex.py:156-168`). The child stays a session of its
   own, and its root trajectory names its parent in `parent_trajectory_id`
   (`packages/atif-converter/src/atif_converter/domain/v2/codex.py:631-640`). The fingerprint
   and the source archive are of the file as stored, so of the compressed bytes for a compressed
   rollout.
9. The artifacts are written under `.staging/`: `trajectory.atif.jsonl.zst` (the document, stored
   as the bytes the converter returned), `loss_report.json`, `edges.jsonl.zst`, and
   `session_events.jsonl.zst`. Each `.zst` file is one zstd frame. No per-session Parquet is
   written; the CLI wires no `ArtifactProducer`. `meta.json` is written last, with the rule of
   each validator warning under `atif_findings`, and the whole directory swaps into
   `sessions/<id>/`. A reader sees one complete generation, or no session for the instant
   between the two renames that replace an existing one, and never a mix
   (`packages/atif-corpus/src/atif_corpus/application/materialize.py:730-779`,
   `packages/atif-corpus/src/atif_corpus/infrastructure/atomic.py:160-177`); the watermark advances
   only for sessions that succeeded
   (`packages/atif-corpus/src/atif_corpus/application/materialize.py:1835`).
10. Before the first swap, the pass records every session it may publish or mark in
   `<corpus>/sink_pending.json` (`packages/atif-corpus/src/atif_corpus/application/materialize.py:1764`).
   After the swaps, still in the parent process, it hands the
   `SessionSink` (`DuckLakeSessionSink` from atif-duck, plugged in by the CLI unless `--no-lake`) every
   session it published or marked source-removed, plus any left pending by an earlier pass, in plan
   order and in batches (`:1826`). Each batch is one lake transaction that deletes and re-inserts those
   sessions' rows in every lake table, then the writer publishes a fresh read-only copy of the lake
   catalog (`packages/atif-duck/src/atif_duck/infrastructure/lake.py:1248-1308`). What the sink took
   leaves the pending file; a failure keeps that batch and every later
   one there for the next pass and never fails this one
   (`packages/atif-corpus/src/atif_corpus/application/materialize.py:403-437`). With no lake on
   disk the sink does nothing, so `lake rebuild` is what turns it on
   (`packages/atif-duck/src/atif_duck/infrastructure/lake.py:1261-1263`).
11. The sink reads each session into the batch by staging it: the stored document is decoded in
   Python, its ATIF v2 spine rows are typed into Parquet under `<lake root>.load-<pid>/`, and the
   batch reads them from there and deletes them when it commits. A session's own old-layout
   Parquet is never read here, and a session whose document can't be staged is left out of the
   batch and reported (`packages/atif-duck/src/atif_duck/infrastructure/lake.py:863`).

Nothing in this flow calls a model or opens a network connection.

```mermaid Flow 1: materialize scans the session files, converts each changed session through the converter port, swaps its files into the corpus, then hands the published sessions to the lake sink in batches, each one transaction, and writes the watermark.
sequenceDiagram
    participant CLI as atif-cli
    participant Corpus as atif-corpus
    participant Conv as atif-converter
    participant Disk as corpus disk
    participant Sink as atif-duck lake sink
    participant Lake as DuckLake

    CLI->>Corpus: materialize(source_root, corpus_root, ConverterPort, SessionSink)
    Corpus->>Disk: read_watermark + scan_sources
    Disk-->>Corpus: SessionSource list, prior mtimes
    Corpus->>Corpus: build_plan -> stale / current / live
    Corpus->>Disk: sink_pending.json (every session this pass may publish)
    loop each planned session
        Corpus->>Conv: ConverterPort.convert(session file)
        Conv->>Conv: read once, convert (Claude Code or Codex), validate, re-check fingerprints
        Conv-->>Corpus: ConversionOutput
        Corpus->>Disk: stage trajectory.atif.jsonl.zst, loss report, edges.jsonl.zst, events
        Corpus->>Disk: meta.json last, swap dir
    end
    loop each batch of published sessions
        Corpus->>Sink: SessionSink.sync_sessions(corpus_root, agent, ids)
        Sink->>Disk: decode each stored document, stage typed Parquet under <lake root>.load-<pid>
        Sink->>Lake: one transaction: DELETE + INSERT per table
        Sink->>Lake: publish catalog.reader.duckdb
    end
    Corpus->>Disk: sink_pending.json (only what the sink didn't take)
    Corpus->>Disk: write watermark.json
    Corpus-->>CLI: MaterializationReport
```

## Flow 2: a caller's query over the lake (`atif-sql query '<sql>'`)

1. The command refuses to run as uid 0 unless `ATIF_SQL_ALLOW_ROOT=1`, exit 77, before it opens
   anything (`packages/atif-cli/src/atif_cli/app.py:2360`, `:538`). The corpus artifacts are
   read-only by file mode, and root ignores file modes.
2. It resolves the corpus root and reads the active embedder's `(model_id, dim)`
   without constructing the embedder, so the vector store's stamped identity can be checked before
   anything binds over it (`packages/atif-cli/src/atif_cli/app.py:3959`).
3. A DuckDB connection is opened with no path or URI, so the engine runs in this process against
   memory (`:2407`). It is sized to the host before anything registers: a memory cap from available
   RAM, a thread count from that cap, a private `mkdtemp` spill directory, and extension
   auto-install and auto-load off (`:501-517`).
4. When the DuckLake at `ATIF_SQL_LAKE_ROOT` exists, its recorded schema matches the running code,
   and it holds this corpus at this root, the command loads the ducklake extension (it never
   installs one) and attaches the published `catalog.reader.duckdb` READ_ONLY
   (`packages/atif-duck/src/atif_duck/infrastructure/lake.py:1398-1441`). The attach happens before
   the sandbox goes up, since the sandbox refuses `ATTACH`. The raw relations are then views over
   the lake tables, filtered to this corpus (`--all-corpora` drops the filter), and nothing is read
   until the caller's statement runs (`:1444-1462`). Otherwise the command prints one warning that
   says why and stages each session from its stored document, in step 6.
5. Registration builds the whole catalog on that connection in a fixed order: the raw relations,
   the base views, the embeddings surface, the macros, the authorship macro with its views and the
   `session_briefs` macro, the `find_text` macro, the analytics views, and the analytics macros.
   Each later stage binds against the earlier one at `CREATE` time
   (`packages/atif-duck/src/atif_duck/infrastructure/registry.py:2319-2348`).
6. With no lake, the raw readers materialize `meta.json`, the edges, and
   `loss_report.json` as TEMP TABLEs over `<corpus_root>/sessions/`. Every session is staged
   through the loader the lake uses. The SDK reads its stored document. Its spine rows and its
   session events are typed into Parquet under the connection's private spill directory, the rows
   are loaded into TEMP tables, and the staged files are removed. The four raw relations the views
   read are `SELECT` statements over those spine rows, the same ones the lake path binds
   (`packages/atif-duck/src/atif_duck/infrastructure/registry.py:499`, `:652-712`). No session's
   old-layout Parquet is opened. The staging cost
   is paid on every invocation, which is why the lake is the default. A session directory missing
   its `meta.json` contributes nothing to any view, the read-side half of flow 1's meta-last write
   order (`packages/atif-duck/src/atif_duck/infrastructure/registry.py:617-623`).
7. The embeddings step `ATTACH`es the Lance store through the lance extension
   (`packages/atif-duck/src/atif_duck/infrastructure/registry.py:1653`) and reads the
   store's stamped `model` and `dim` back out (`:1693`) before creating any view over it. A store
   written by a different provider or width raises instead of binding, because vectors from
   different models live in incompatible spaces and would return numerically valid but meaningless
   cosine scores (`packages/atif-duck/src/atif_duck/domain/embedding_guard.py:83`).
8. The fully registered connection is then sandboxed: a directory allowlist holding only the
   private spill area, a path allowlist holding the individual files the views read lazily (on the
   lake path, each live lake data and delete file, never the lake's data directory, because a
   caller's `ducklake_cleanup_old_files` deletes files under a directory grant),
   `enable_external_access=false`, and `lock_configuration` last so caller SQL cannot widen any of
   it (`packages/atif-cli/src/atif_cli/app.py:726-735`).
9. The statement's kinds are checked with DuckDB's own parser on the locked connection, against an
   allowlist: `SELECT`, `EXPLAIN`, `SET`, and DDL and DML that stay in memory
   (`packages/atif-cli/src/atif_cli/app.py:596-615`). Anything else exits 70 (`sandbox_refused`)
   before anything runs (`:2442-2458`). That covers `COPY`, `EXPORT`, `ATTACH`, `DETACH`,
   `INSTALL`, `LOAD`, `PREPARE`, and `EXECUTE`, which name a file or defer a statement past the
   check. It also covers `PRAGMA` and a `PIVOT` without an `IN` list, which the parser hands back
   unexpanded, and a kind the Python binding has no name for, reported as `UNKNOWN` (`:633-636`).
   A second check reads the statement's names and refuses one that reaches Lance data outside
   the catalog: a lance function, an attached `lance_store` catalog, a dataset named by its
   path, or SQL built at run time (`_refused_lance_reach` in
   `packages/atif-cli/src/atif_cli/app.py`).
10. The statement executes and the cursor drains in batches to stdout: a JSON array of row objects
   on a pipe, a width-aligned table on a TTY (`packages/atif-cli/src/atif_cli/output.py:374`).
   Under `--max-rows` or `--max-cell-chars`, or their defaults `ATIF_SQL_QUERY_MAX_ROWS` and
   `ATIF_SQL_QUERY_MAX_CELL_CHARS` (`packages/atif-cli/src/atif_cli/app.py:217-221`), the read
   stops one row past the cap and long cells lose their middle. A result that was cut says so on
   stdout: a `truncated:` line closes a table or CSV, and JSON becomes an envelope object in place
   of the bare array. `--format json-envelope` writes the envelope on every call
   (`packages/atif-cli/src/atif_cli/output.py:440-456`). The spill directory is removed when the
   process exits.

Nothing in this flow leaves the machine.

```mermaid Flow 2: query sizes a connection, attaches the lake read-only when it holds the corpus (else stages each session from its stored document), registers the catalog, locks the connection, checks the statement's kinds against an allowlist, runs the caller's SQL, and writes the rows under any caps.
sequenceDiagram
    participant CLI as atif-cli
    participant Duck as atif-duck
    participant DB as DuckDB
    participant Lake as lake files
    participant Out as stdout

    CLI->>CLI: refuse uid 0, resolve output caps
    CLI->>DB: duckdb.connect()
    CLI->>DB: threads, memory_limit, private temp_directory, autoinstall off
    CLI->>Duck: attach_lake_for_query(con, layout, corpus_root)
    Duck->>DB: LOAD ducklake, ATTACH catalog.reader.duckdb READ_ONLY
    Duck-->>CLI: LakeReader, or the reason to stage each session from its stored document
    CLI->>Duck: register(con, corpus_root, expected model + dim, lake)
    Duck->>DB: CREATE VIEW raw relations over lake tables WHERE corpus = ...
    Duck->>DB: views, ATTACH lance store, macros, authorship, find_text, analytics
    Duck-->>CLI: views and macros registered, files to grant
    CLI->>DB: allowlists, external access off, lock_configuration
    CLI->>DB: extract_statements(caller SQL)
    DB-->>CLI: statement kinds, each checked against the allowlist
    CLI->>DB: execute(caller SQL)
    DB->>Lake: scan the Parquet files the statement needs
    DB-->>CLI: cursor
    CLI->>Out: rows in batches, cut at --max-rows and --max-cell-chars when set
```

## Flow 3: the retrieval commands (`sessions`, `find`, `read`, `describe`)

These four read the same registered catalog as `query`, and each runs statements the CLI wrote,
with every value bound as a parameter (`describe` has none and names only a view the static
catalog lists). `sessions` says what happened and when, `find` says where
words came up, `read` returns a passage word for word, and `describe` reports one view. None calls
a model.

1. Each command parses its flags before DuckDB loads. `sessions` and `find` share one parser for
   `--since`, `--until`, and `--kind` (`packages/atif-cli/src/atif_cli/scope.py:96`, `:127`).
   `read` takes a session id, a prefix of one, or a step reference of the form
   `atif://<corpus>/<session>#<from>-<to>` (`packages/atif-cli/src/atif_cli/read.py:95-98`,
   `:159`). A value a command can't use exits 64.
2. `registered_connection` opens what `query` opens, but with no sandbox and no embeddings
   surface. It refuses uid 0, sizes the connection, attaches the lake when it holds the
   corpus or warns and stages the sessions from their stored documents, and registers the catalog
   with `skip_vss` (`packages/atif-cli/src/atif_cli/app.py:2772-2917`). With no lake, a command
   that names its session (`read <session>`, `find --session`) stages only the sessions whose id
   starts with that name (`:2758`, `:2872`). A step reference that names another corpus
   than the selected one is resolved through the lake's list of corpora (`:2667`).
3. `sessions` selects one page of session ids, newest first, with a cursor keyed on start
   time, session id, and corpus (`packages/atif-cli/src/atif_cli/sessions.py:160-181`). It then
   reads the lines for those ids through the `session_briefs` table macro and adds the first
   sentence of each `session_stories` row when `analyze --narrate` has written one (`:79-94`). A
   page that isn't the last carries `next_cursor` (`:257`).
4. `find` runs the `find_text` table macro once, which scans step messages, tool arguments, and
   tool results for the terms inside the window
   (`packages/atif-duck/src/atif_duck/infrastructure/find_text.py:136`). Hits are ordered by terms
   matched, then newest first, then by keys that make equal hits repeat in one order, and one row
   past the cap is fetched so `more` costs no second query
   (`packages/atif-cli/src/atif_cli/find.py:67-78`, `:247`).
5. `read` resolves the id or prefix against `steps` (`packages/atif-cli/src/atif_cli/read.py:688`),
   plans the window of steps (`:216`), reads it through the `transcript` table macro (`:649`,
   `packages/atif-duck/src/atif_duck/infrastructure/registry.py:2132`), and shares a character
   budget across the steps (`packages/atif-cli/src/atif_cli/read.py:393`). It prints what it cut
   and the flags that continue.
6. `describe` checks the name against the static catalog, then reads the view's columns, row
   count, time span, and two sample rows with long cells clipped
   (`packages/atif-cli/src/atif_cli/describe.py:77`).
7. Every `sessions` line, `find` hit, and `read` result carries a step reference
   (`packages/atif-cli/src/atif_cli/read.py:146`), which `read` accepts in place of a session id.
   That reference is how one command's output becomes the next command's input.

```mermaid Flow 3: a retrieval command parses its flags, opens the registered catalog over the lake without the query sandbox, runs its own bound statement over a table macro (one each for sessions, find, and read), and prints rows that carry a step reference read accepts.
sequenceDiagram
    participant Agent as person or agent
    participant CLI as atif-cli
    participant Duck as atif-duck
    participant DB as DuckDB
    participant Lake as lake files

    Agent->>CLI: atif-sql find 'terms' --since 7d
    CLI->>CLI: parse flags, refuse uid 0
    CLI->>DB: connect, size to the host
    CLI->>Duck: attach the lake, register(con, skip_vss)
    Duck-->>CLI: catalog registered
    CLI->>DB: SELECT ... FROM find_text(?, ?, ?, ?, ?, ?, ?) ORDER BY rank LIMIT k + 1
    DB->>Lake: scan steps, tool_calls, tool_results in the window
    DB-->>CLI: hits
    CLI-->>Agent: hits, each with ref atif://corpus/session#step-step
    Agent->>CLI: atif-sql read 'atif://corpus/session#step-step'
    CLI->>DB: resolve the session, plan the window
    CLI->>DB: SELECT ... FROM transcript(?, ?, ?)
    DB-->>CLI: steps with tool calls and tool results
    CLI-->>Agent: the passage under a character budget, its ref, what was cut
```

## Flow 4: model enrichment (`atif-sql analyze --no-dry-run`)

`analyze --no-dry-run` is the flow that sends session text to a language model. The text goes to
the model host the settings select, which is Amazon Bedrock when `ATIF_SQL_LLM_HOST` is unset
and the OpenAI, Anthropic, or Gemini API when it names `openai`, `anthropic`, or `google`. A stage whose
model setting is written `host:name` sends its calls to that host instead
(`packages/atif-models/src/atif_models/infrastructure/settings.py:56`, `:188-205`). Without
`--no-dry-run` the command sends nothing and prints a plan with a cost estimate and the host each
stage would call.

1. The `analyze` command refuses uid 0, loads `AnalyticsSettings`, reuses the corpus-root
   resolution the other commands share, and stamps explicit `--max-sessions` and `--max-cost-usd`
   ceilings over the env defaults so a crontab line carries its spend cap visibly
   (`packages/atif-cli/src/atif_cli/app.py:3069-3095`).
   On a real run it then asks whether each host the selected stages call has a credential. The
   check reads presence alone (a key variable, or for Bedrock also the AWS credential chain) and
   calls no model. When no credential can be confirmed for a host, a key with whitespace at an
   end included, the command exits 78, kind `host_not_ready`,
   before a session is read (`packages/atif-cli/src/atif_cli/app.py:3151-3193`,
   `packages/atif-analytics/src/atif_analytics/application/analyze.py:103-128`,
   `packages/atif-models/src/atif_models/infrastructure/readiness.py:348-393`).
2. The command opens the lake's session source when the lake holds the corpus, and otherwise
   the source that stages each session from its stored document
   (`packages/atif-cli/src/atif_cli/app.py:3221`, `packages/atif-cli/src/atif_cli/lake_sessions.py:307`,
   `:226`), and the pipeline runner builds one shared `CorpusReader` over it
   for every stage (`packages/atif-analytics/src/atif_analytics/application/analyze.py:182`). The
   stages run from one table: classify, conflicts, friction, perceived, then narrate under
   `--narrate` and review under `--review`; the `skip_*` flags subtract stages (`:225-232`,
   `:62-84`).
3. On the lake, a session whose lake rows match its current `meta.json` is read with batched
   statements over the step-level tables (`packages/atif-duck/src/atif_duck/infrastructure/lake_sessions.py:90`),
   and every other session is staged from its stored document
   (`packages/atif-cli/src/atif_cli/lake_sessions.py:100`). Without a lake every session is staged
   that way, a batch at a time, through the loader the lake is built with
   (`packages/atif-duck/src/atif_duck/infrastructure/lake_sessions.py:209`). atif-analytics parses
   no stored document itself: it declares no DuckDB dependency, the `forbidden` import contract
   puts atif-duck out of its reach, and a `CorpusReader` built with no source raises
   (`packages/atif-analytics/src/atif_analytics/infrastructure/corpus_reader.py:359`, `pyproject.toml:642-646`).
   Either way the steps sit behind the reader's bounded memos
   (`packages/atif-analytics/src/atif_analytics/infrastructure/corpus_reader.py:382`), and the
   reader labels each session's kind with the same rule `session_outcomes.kind` applies.
4. Before the first stage starts, one `RunBudget` is constructed from the per-run dollar ceiling
   (`packages/atif-analytics/src/atif_analytics/application/analyze.py:211`). Every stage receives
   the shared reader and that budget, and a stage that finds the budget exhausted is skipped with
   nothing stamped (`:235`).
5. A stage drops the sessions whose checkpoint row still matches their mtime and last step
   timestamp, so a second run costs nothing for unchanged work (`packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/checkpointer.py:139`).
6. **The judgment stages.** Classify, conflicts, and perceived each send one call per session.
   The user message is the session transcript fenced in a tag pair whose id is a digest of the
   text, so the text can't close its own fence, then the one-line request
   (`packages/atif-analytics/src/atif_analytics/application/prompts.py:1086`). Friction sends one
   short human message per call (`:1097`). The transcript carries each main-chain turn, each tool call's name
   with the first 400 characters of its arguments, and each tool result as a one-line stub with
   the content's length, so for these stages what a tool returned stays on disk
   (`packages/atif-analytics/src/atif_analytics/domain/transcript.py:68`, `:396`).
   `ATIF_SQL_SESSION_TEXT_TOOL_RESULT_BODIES=true` puts the bodies back, each clipped at 50,000
   characters (`packages/atif-analytics/src/atif_analytics/infrastructure/settings.py:98-102`).
7. **Narrate.** A session is split into streams: one for the main chain, one per subagent
   (`packages/atif-analytics/src/atif_analytics/domain/narration.py:366`), and each stream is cut
   into windows (`:713`). Subagent streams go first, deepest first
   (`packages/atif-analytics/src/atif_analytics/application/use_cases/narrate.py:727`). Each window
   is one call that sends the window's rendered steps with the previous window's narration and its
   last raw steps (`:773-789`). In those steps a tool call's arguments are shown at 1,200
   characters, and a tool result as its first 300 and last 200 characters, or its first 300 and
   last 300 when it failed (`packages/atif-analytics/src/atif_analytics/domain/narration.py:205-220`).
   The narrations of a subagent fold into a `subagent_stories` row whose digest the launching
   window is shown, and the main chain's narrations fold into one `session_stories` row
   (`packages/atif-analytics/src/atif_analytics/application/use_cases/narrate.py:827`, `:881`).
   The story calls send narrations, not steps.
8. **Review.** A triage call sends the session's story and window narrations and gets back the
   windows worth opening. Review calls then send the steps of those windows, each under a
   `[step N]` line, with tool arguments at 2,000 characters and each tool result as its first
   1,500 and last 1,500 characters
   (`packages/atif-analytics/src/atif_analytics/application/use_cases/review.py:523-582`,
   `packages/atif-analytics/src/atif_analytics/infrastructure/settings.py:161-165`). Every quote in
   a returned finding is searched for in the step it names, and a finding with a quote that isn't
   there is dropped and counted, never stored
   (`packages/atif-analytics/src/atif_analytics/domain/review.py:291`). The `steps` route sends
   every step and makes no triage call.
9. `build_structured_provider` returns one adapter for every host, `PydanticAiStructuredProvider`,
   bound to the resolved spec, which names the host and the id that host takes
   (`packages/atif-models/src/atif_models/infrastructure/providers.py:20`). Its `_request` is the
   one place it calls a host: a single `pydantic_ai.direct.model_request` under tenacity retry,
   with each response's token usage accumulated against the budget
   (`packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1283-1292`,
   `:1434-1439`). The spec's host and family pick the route the request leaves by: the OpenAI
   Responses API or the Anthropic Messages API, each on its own route of `bedrock-runtime`, for
   the `bedrock` host; the same two protocols on the vendor's own API for `openai` and
   `anthropic`; and the Gemini Developer API for `google` (`:14-30`). A truncated response is retried once at
   the next lower reasoning effort that changes the request (`:196`, `:1249-1259`), and a refusal raises the terminal `RefusalError`
   (`:1443-1445`). A named configuration error (a missing or refused credential, a model the
   host does not serve, a feature the model lacks, a used-up quota) raises
   `ProviderMisconfigured`, as does a client that cannot be built (`:1178-1206`), and any
   other rejected request fails its one unit, which is queued for retry with the attempt
   counted. On `ProviderMisconfigured` the stage writes and
   stamps what its other units produced, puts no rejected unit on the retry queue, and raises
   the error, which ends the run before a later stage starts (`:1294-1338`,
   `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:342`). A stage
   in which three or more units are rejected with no named cause, none is answered, and none
   fails another way raises the same error after that batch. Those units are queued, and the
   attempt is counted (`packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:188-279`).
10. Results land as sharded `part-<ns>.parquet` files under `<corpus_root>/analytics/`, one
   directory per output (`packages/atif-analytics/src/atif_analytics/infrastructure/parquet_cache.py:90`,
   `packages/atif-analytics/src/atif_analytics/domain/layout.py:25-39`), and each completed session
   is upserted into the SQLite checkpoint
   (`packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/checkpointer.py:182`).
   Flow 2 and flow 3 read those files back as the analytics views, among them `session_classifications`,
   `session_conflicts`, `user_friction`, `perceived_errors`, `session_narration`,
   `session_stories`, `subagent_stories`, `session_findings`, and `session_reviews`
   (`packages/atif-duck/src/atif_duck/domain/catalog.py:454-467`).

```mermaid Flow 4, the judgment stages: analyze reads sessions from the lake, and each stage renders a transcript with tool results as size stubs, sends it to a model on the selected host under one run budget, and writes Parquet rows and a checkpoint.
sequenceDiagram
    participant CLI as atif-cli
    participant Ana as atif-analytics
    participant Src as session source
    participant Models as atif-models
    participant Host as model host
    participant Disk as analytics dir

    CLI->>Ana: run_analyze(settings, dry_run=false, source)
    Ana->>Src: session bounds, then steps (lake batch, or rows staged from the stored document)
    Src-->>Ana: StepEvent rows
    loop classify, conflicts, friction, perceived under one RunBudget
        Ana->>Models: build_structured_provider(spec), the one adapter
        Ana->>Disk: filter_unchanged against state.db
        Ana->>Ana: render transcript, tool results as size stubs
        Ana->>Models: classify_structured(system, fenced transcript + request, schema)
        Models->>Host: model_request to the selected host, Bedrock or a vendor API (tenacity retry)
        Host-->>Models: structured JSON + usage
        Models-->>Ana: parsed rows, cost accrued
        Ana->>Disk: write_part parquet, mark_completed
    end
    Ana-->>CLI: per-stage summary dict
```

```mermaid Flow 4, narrate and review: narrate sends each window's steps with the opening and ending of every tool result, writes one narration row per window, and folds stories; review sends the narrations for triage, then the steps of the windows it opens, and stores only findings whose quotes are found in the steps they cite.
sequenceDiagram
    participant Ana as atif-analytics
    participant Src as session source
    participant Models as atif-models
    participant Host as model host
    participant Disk as analytics dir

    Ana->>Src: full steps, declared subagents, task notices
    Ana->>Ana: split_streams, link_subagents, plan_windows from each read position
    loop each stream, subagents first, each window in order
        Ana->>Models: narration call: window steps, previous narration, subagent digests
        Models->>Host: model_request
        Host-->>Models: intent, actions, outcome
        Ana->>Disk: session_narration row
    end
    Ana->>Models: story calls over the narrations
    Ana->>Disk: subagent_stories rows, session_stories row, checkpoint
    Ana->>Disk: read the session's narrations and story
    Ana->>Models: triage call: story + window narrations
    Models-->>Ana: windows to open
    loop each review call, about one window
        Ana->>Models: review call: labeled steps, checklist, goal
        Models->>Host: model_request
        Host-->>Models: findings with quotes and step numbers
        Ana->>Ana: check_citations, drop a finding whose quote is not in its step
    end
    Ana->>Disk: session_findings rows, session_reviews row, checkpoint
```

## Flow 5: embeddings (`atif-sql embed`, `atif-sql search --mode dense`)

`embed` sends step messages to an embedder and stores one vector per step. `search --mode dense`
sends the query text to the same embedder and ranks the stored vectors against it. The embedder is
one of five providers, each a row of one table
(`packages/atif-embed/src/atif_embed/domain/provider_table.py:115-228`). Under `gemma`,
EmbeddingGemma 2 on this machine, no text leaves it. Under each of the other four the text goes
to the provider's host, which is Amazon Bedrock for `cohere` (Cohere Embed v4), the OpenAI API
for `openai`, the Gemini API for `google`, and the Cohere API for `cohere-api`.
`ATIF_SQL_EMBED_PROVIDER` names one. Unset, a corpus that holds a store from one paid provider
uses that provider, a corpus that holds none uses the local model, and a corpus that holds
stores from two or more paid providers raises the terminal `EmbeddingProviderUndecided`, which
names them (`packages/atif-embed/src/atif_embed/domain/provider_default.py:44-81`).

1. A real `embed` run needs a scope, `--limit` or `--all`, or it exits 64
   (`packages/atif-cli/src/atif_cli/app.py:3468`). It first installs DuckDB's `lance` extension
   when that is missing, the one download this flow makes besides the model calls (`:3492`). A dry
   run installs nothing. A real run checks before that download that the selected provider can
   run, and exits 78 with what to install or set when it can't
   (`:3484-3491`).
   The check covers the provider's libraries (the `local` extra under `gemma`, the `cohere`
   extra under `cohere-api`) and, under `openai`, `google`, or `cohere-api`, that one of the
   provider's key variables is set. It imports none of the libraries and makes no request
   (`packages/atif-embed/src/atif_embed/infrastructure/providers.py:64-96`).
2. The store is a directory of the provider's own under the corpus root:
   `<corpus_root>/embeddings_lance` for `cohere`; `embeddings_lance_openai`,
   `embeddings_lance_google`, and `embeddings_lance_cohere_api` for the three vendor APIs; and
   for the local provider `<corpus_root>/embeddings_lance_gemma_q4` or
   `<corpus_root>/embeddings_lance_gemma`, one for each of the model's two variants
   (`packages/atif-embed/src/atif_embed/infrastructure/settings.py:486-493`,
   `packages/atif-embed/src/atif_embed/domain/provider_table.py:250-255`).
3. Discovery reads the lake's `steps` through `LakeStepsPort`, only the rows a lake snapshot
   changed since the watermark kept in the store directory. When no lake holds the corpus it
   takes the rows from a reader atif-cli hands it, which stages each session from its stored
   document through atif-duck, 64 sessions per statement
   (`packages/atif-embed/src/atif_embed/infrastructure/lake_text_rows.py:108`,
   `packages/atif-cli/src/atif_cli/embed_lake.py:73`, `:104`,
   `packages/atif-duck/src/atif_duck/infrastructure/lake_steps.py:244`). A step whose stored text hash is absent or
   stale is a candidate.
4. The selected provider's embedder is built once
   (`packages/atif-embed/src/atif_embed/application/embed.py:191`), the store's stamped model and
   width are checked against it (`:203`), and each chunk of texts is embedded and appended
   (`:220`, `:277`). A text over the provider's character cap is sent cut to the cap, and its
   stored row records the cut (`:196`, `:232`). Under a vendor API a rejected key or an unknown
   model raises `EmbeddingProviderMisconfigured` and ends the run
   (`packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:928-929`), and so
   does a call that ends with three or more texts refused one at a time, no request answered,
   and none lost to a transient failure (`:1181-1185`); a request that fails for good for another
   reason leaves its rows unembedded for the next run (`:802-829`). The Gemma provider downloads its model from Hugging Face on first use, 207 MB
   or 1,117 MB by variant, into a directory of plain files (`packages/atif-embed/src/atif_embed/infrastructure/gemma_local.py:29-35`).
5. `search --mode dense` registers the catalog as flow 2 does, with the embeddings surface bound
   (`packages/atif-cli/src/atif_cli/app.py:3973`), counts `message_embeddings` so an empty store
   exits 2 before anything is embedded (`:4003`), embeds the query text (`:4043`), and runs one
   exact cosine top-k with the vector bound as a parameter (`:4106-4122`). Each hit carries the
   step reference `read` opens.
   Under `gemma` the query is embedded on this machine. Under each of the other four providers
   the query text is one request to the provider's host
   (`packages/atif-embed/src/atif_embed/application/embed.py:315-327`).

```mermaid Flow 5: embed reads changed step texts from the lake, sends them to the embedder (EmbeddingGemma on this machine, or the selected hosted provider), and appends vectors to the Lance store; search embeds one query and ranks the store by cosine similarity.
sequenceDiagram
    participant CLI as atif-cli
    participant Embed as atif-embed
    participant Lake as lake steps
    participant Provider as embedder
    participant Store as Lance store
    participant DB as DuckDB

    CLI->>Embed: run_backfill(corpus_root, settings, text_rows, limit)
    Embed->>Store: uuid to text-hash map
    Embed->>Lake: step texts changed since the watermark
    Lake-->>Embed: candidate rows
    loop each chunk
        Embed->>Provider: embed_documents(texts)
        Provider-->>Embed: vectors
        Embed->>Store: delete stale rows, append the chunk
    end
    Embed->>Store: commit the lake watermark kept in the store directory
    CLI->>Provider: embed_query(text)
    Provider-->>CLI: query vector
    CLI->>DB: cosine top-k over message_embeddings joined to steps
    DB-->>CLI: hits with similarity and a step reference
```

## Flow 6: the text index and ranked search (`atif-sql search`)

`search` in its default mode ranks text and calls no model. What it ranks is the text index: one
Lance dataset of passages under the lake root, derived from the lake's rows and kept current by
the lake's own writers. Nothing in this flow leaves the machine.

1. A passage is at most 2,000 characters of one step's text: a window of its message, a window of
   one tool call's arguments, or the opening and ending of one tool result. Windows of one text
   overlap by 255 characters, the longest word the index keeps, and each passage carries its
   session's kind. The rule is pure code
   and SQL side by side in `packages/atif-duck/src/atif_duck/domain/text_index.py`, and the
   statements there cut passages straight from the lake's `steps`, `tool_calls` and
   `tool_results` tables, so no session text passes through Python.
2. `lake rebuild` installs DuckDB's `lance` extension when it is missing, then builds the dataset
   inside the fresh lake once its catalog is published and before the directory swap: every
   corpus's passages, then one inverted index over the `text` column with English stemming and
   stop words. `<lake root>/text/state.json` records what the dataset was built with and the lake
   snapshot it reflects (`packages/atif-duck/src/atif_duck/infrastructure/text_index.py`).
3. `materialize` keeps it current. After each lake batch commits and its catalog is published,
   the session sink reads which sessions the lake wrote since the state file's snapshot
   (DuckLake's change feed over `session_meta`), deletes their passages, inserts their new ones,
   and folds them into the index. The command syncs once more when the pass is over, which builds
   the dataset the first time and catches up one an earlier pass left behind. A write that fails
   leaves the state file where it was and the pass unaffected.
4. `search` opens the corpus as flow 3 does, with `search_text` registered over the path of the
   dataset,
   and exits 2 when there is no dataset or no `lance` extension to read it
   (`packages/atif-cli/src/atif_cli/search_text.py`). The window, the session, the surfaces, and
   the session kinds left out go to the macro as its scope arguments, where the extension takes
   them into its own scan. Automated audits are left out unless `--kind` asks for them.
5. The macro asks the index for the best passages under BM25, keeps each step's best one, and
   returns the top steps with the surface that matched, the score, and a snippet
   (`packages/atif-duck/src/atif_duck/infrastructure/text_search.py`). When one long step fills
   the candidate pool, the command asks again with a larger one. It prints each hit with the
   step reference `read` opens, and says which kinds it left out.
6. `search --mode hybrid` embeds the query as flow 5 does, after flow 5's store checks and
   after the check for an index, and calls `hybrid_search` in place of `search_text`. Under the
   `cohere`, `openai`, `google`, or `cohere-api` provider that is flow 5's one paid query
   embedding, sent to that provider's host. With an `--in` that leaves
   `message` out there is no dense ranking to fuse, so nothing is embedded and the search is
   step 4's.
7. `hybrid_search` ranks twice and fuses by rank
   (`packages/atif-duck/src/atif_duck/infrastructure/hybrid_search.py`; the rule and its
   constants are in `packages/atif-duck/src/atif_duck/domain/fusion.py`). Its lexical side is
   `search_text`. Its dense side is flow 5's cosine ranking over `message_embeddings` joined to
   `steps`, narrowed by the same window, session, and kinds, with each session's kind read from
   the text index, and kept to steps whose message could have been embedded and whose
   similarity clears the floor the command passes for its provider. The lexical side leads: the
   dense side raises a step both found and never lowers one, because it reads messages only
   and can't judge a tool call or a result, and a step it alone found comes after the lexical
   side's leading steps. Each hit names the sides that found it (`arms`).

```mermaid Flow 6: the lake's writers cut passages from lake rows into the text index, and search ranks them with no model call.
sequenceDiagram
    participant CLI as atif-cli
    participant Sink as lake writer
    participant Lake as published lake
    participant Index as text index (Lance)
    participant DB as DuckDB

    CLI->>Sink: materialize batch, lake rebuild, or lake compact
    Sink->>Lake: sessions written since the index's snapshot
    Lake-->>Sink: session ids
    Sink->>Index: delete those sessions' passages
    Sink->>Index: insert passages cut from steps, tool_calls, tool_results
    Sink->>Index: fold the new rows into the inverted index, write state.json
    CLI->>DB: search_text(query, k, scope)
    DB->>Index: BM25 over passages, scope pushed into the scan
    Index-->>DB: best passages
    DB-->>CLI: best step per passage group, with matched_in, score, snippet
    CLI->>DB: session kinds of the hits
    DB-->>CLI: hits with kind and a step reference
    Note over CLI,DB: search in hybrid mode, after the query is embedded as in flow 5
    CLI->>DB: hybrid_search(query, query vector, k, scope, similarity floor)
    DB->>Index: the lexical ranking, as above
    DB->>DB: cosine ranking over message_embeddings joined to steps
    DB-->>CLI: steps fused by rank, each with arms, score, sim
```

## See also

- [system overview](system-overview.md)
- [processes](../behavior/processes.md)
- [sequences](../diagrams/behavioral/sequences.md)
- [module map](module-map.md)
- [debugging guide](../insights/debugging-guide.md)
- [components](../diagrams/architecture/components.md)

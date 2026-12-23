# atif-sql · Sequences

Six call sequences, each drawn at the level of the functions that make the calls, with the line
of every participant and call listed under its diagram: `materialize`, `query`, the retrieval
pair `find` and `read`, one judgment stage of `analyze`, `narrate`, and `review`.
[Data flow](../../architecture/data-flow.md) draws the same flows one level up, package to
package, and adds `embed` with `search`.

## `materialize`

```mermaid The materialize sequence: the use case reads the watermark, scans, plans, records what it may publish in the sink ledger, converts each planned session through the converter adapter (Claude Code or Codex), writes and swaps its files, hands the published sessions to the lake sink in batches, and advances the watermark.
sequenceDiagram
    participant CLI as CLI materialize
    participant UC as materialize UC
    participant SCAN as scanner
    participant PLAN as build_plan
    participant ADP as RealConverter
    participant CONV as converter
    participant FS as corpus artifacts
    participant SINK as DuckLakeSessionSink
    CLI->>UC: materialize(converter, session_sink)
    UC->>FS: read watermark
    UC->>SCAN: scan_sources()
    SCAN-->>UC: SourceScan
    UC->>PLAN: quiesce + wmark
    PLAN-->>UC: to_materialize
    UC->>FS: intend: sink_pending.json
    loop each planned session
        UC->>ADP: convert(session file)
        ADP->>CONV: emit_claude_code_v2 or emit_codex_v2
        CONV-->>ADP: V2Conversion + loss report
        ADP-->>UC: conv output
        UC->>FS: write + swap
    end
    loop each batch of published sessions
        UC->>SINK: sync_sessions(ids)
        SINK->>SINK: one lake transaction, publish reader catalog
    end
    UC->>FS: sink_pending.json keeps what the sink didn't take
    UC->>FS: advance wmark
    UC-->>CLI: report
```

Sources, in dispatch order:

- CLI materialize: `packages/atif-cli/src/atif_cli/app.py:1078`; the use case called at `:1212`
  with the converter (`:1215`) and the lake sink (`:1199-1200`); report rendered at `:1268`.
- materialize UC: `packages/atif-corpus/src/atif_corpus/application/materialize.py:1535`;
  `read_watermark` at `:438` called from `:1658`, `scan_sources` called at `:1660`, `build_plan` called
  at `:1734`, the sink ledger's `intend` at `:1750`, `_write_session` at `:633` called from `:811`,
  the ledger's `sync` at `:1812`, watermark advanced at `:1819-1822`, report built at `:1834`.
- scanner: `packages/atif-corpus/src/atif_corpus/infrastructure/scanner.py:291`.
- build_plan: `packages/atif-corpus/src/atif_corpus/domain/sessions.py:218`.
- RealConverter: `packages/atif-cli/src/atif_cli/converter_adapter.py:140`, which calls the Codex
  use case for a Codex corpus and the Claude Code one otherwise, and raises for a document the
  ATIF validator calls invalid (`:128-137`).
- converter: for Claude Code,
  `packages/atif-converter/src/atif_converter/application/emit_claude_code.py:215` over the
  pure map to ATIF v2 events at
  `packages/atif-converter/src/atif_converter/domain/v2/claude_code.py:1302`. For
  Codex, `packages/atif-converter/src/atif_converter/application/emit_codex.py:119` over
  `packages/atif-converter/src/atif_converter/domain/v2/codex.py:1169`, with a compressed
  rollout decoded at `packages/atif-converter/src/atif_converter/infrastructure/raw_records.py:329`.
  Both end in `build_documents`
  (`packages/atif-converter/src/atif_converter/application/v2_conversion.py:119`), where the
  official `atif` SDK consolidates the events into the trajectories document and validates it
  (`packages/atif-converter/src/atif_converter/infrastructure/atif_sdk.py:121`, `:180`).
- corpus artifacts: path arithmetic in
  `packages/atif-corpus/src/atif_corpus/domain/layout.py:76`; the artifacts written and the
  directory swapped at `packages/atif-corpus/src/atif_corpus/application/materialize.py:719-765`
  through `write_bytes_zstd_atomic` for the document
  (`packages/atif-corpus/src/atif_corpus/infrastructure/atomic.py:159`), `write_json_atomic`
  (`:72`), `write_text_zstd_atomic` (`:164`), and `replace_dir_atomic` (`:169`).
- DuckLakeSessionSink: `packages/atif-duck/src/atif_duck/infrastructure/lake.py:1185`;
  `sync_sessions` at `:1225`, which loads the batch at `:1126` and publishes the reader catalog at
  `:1283`. The ledger that calls it and keeps `sink_pending.json` is
  `packages/atif-corpus/src/atif_corpus/application/materialize.py:374`.

## `query`

The lake attach is the default read path. Staging each session from its stored document is the
fallback, taken when no
lake exists, the lake is stale, or it doesn't hold the corpus, and under `--no-lake`.

```mermaid The query sequence: refuse root, size a connection, attach the lake read-only, register the catalog over the lake's tables (or over rows staged from each session's stored document when no usable lake holds the corpus), lock the connection, check the statement's kinds, execute, and emit the rows under any caps.
sequenceDiagram
    participant CLI as CLI query
    participant LK as atif_duck lake
    participant REG as atif_duck register
    participant DB as DuckDB in-process
    participant FS as lake and corpus files
    participant LN as Lance store
    participant OUT as stdout emitter
    CLI->>CLI: _refuse_root, _query_output_caps
    CLI->>DB: connect(), _configure_query_resources
    CLI->>LK: attach_lake_for_query(con)
    LK->>DB: LOAD ducklake, ATTACH catalog.reader.duckdb READ_ONLY
    LK-->>CLI: LakeReader or LakeUnavailable
    CLI->>REG: register(con, lake)
    alt the lake holds the corpus
        REG->>DB: register_lake_raw: views over the lake tables
    else no usable lake
        REG->>DB: register_raw: stage each session, load its rows into TEMP tables
        DB->>FS: read_json over meta, edges and loss reports; the staged Parquet, once
    end
    REG->>DB: register_views
    REG->>DB: ATTACH lance
    DB->>LN: read model,dim
    LN-->>DB: stored id+dim
    REG->>DB: register_macros
    REG->>DB: register_authorship
    REG->>DB: register_find_text
    REG->>DB: analytics DDL
    CLI->>DB: harden + lock
    CLI->>DB: extract_statements(sql)
    DB-->>CLI: statement kinds, a kind outside the allowlist exits 70
    CLI->>DB: execute(sql)
    DB->>FS: scan the lake files the statement needs
    DB-->>CLI: cursor
    CLI->>OUT: emit_cursor(cursor, fmt, caps)
```

Sources, in dispatch order:

- CLI query: `packages/atif-cli/src/atif_cli/app.py:2172`; `_refuse_root` at `:2355`, the output
  caps resolved at `:2369`, `duckdb.connect()` at `:2402`, `_configure_query_resources` at `:2406`,
  the lake attached at `:2408`, `register` called at `:2412`,
  `_harden_query_connection` at `:666` called from `:2430`, the statement kinds checked at `:2437`
  against the allowlist at `:596`, caller SQL executed at `:2466`, emit at `:2472`.
- atif_duck lake: `attach_lake_for_query` at
  `packages/atif-duck/src/atif_duck/infrastructure/lake.py:1375`, which loads the extension without
  installing it and attaches the published catalog copy read-only (`:1395-1396`), and returns the
  reason when the lake can't serve the corpus (`:1402-1412`).
- atif_duck register: `packages/atif-duck/src/atif_duck/infrastructure/registry.py:2216`, whose
  order is fixed at `:2319-2348`: `register_lake_raw`
  (`packages/atif-duck/src/atif_duck/infrastructure/lake.py:1421`) when a lake is attached and
  `register_raw` (`packages/atif-duck/src/atif_duck/infrastructure/registry.py:499`) otherwise,
  then `register_views` `:855`, `register_vss` `:1575`, `register_macros` `:1891`,
  the authorship surface, the `find_text` macro, and the analytics pair.
- DuckDB in-process: the connection opened by the CLI; the sandbox settings and
  `lock_configuration` are issued against it at `packages/atif-cli/src/atif_cli/app.py:726-735`.
- lake and corpus files: on the lake path, the Parquet files of the attached snapshot, each granted
  by name (`packages/atif-duck/src/atif_duck/infrastructure/lake.py:1362-1372`). With no lake,
  the meta, edges and loss-report files read through `read_json` at
  `packages/atif-duck/src/atif_duck/infrastructure/registry.py:628-643`, and each session's stored
  document read by the loader at
  `packages/atif-duck/src/atif_duck/infrastructure/lake.py:654-702`. The analytics parquets bind
  through `packages/atif-duck/src/atif_duck/infrastructure/analytics.py:191`, with the analytics
  macros at `:316`.
- Lance store: written by atif-embed and read here, both through DuckDB's lance extension;
  `packages/atif-duck/src/atif_duck/infrastructure/registry.py:1636-1655` loads it and ATTACHes the
  store (installing it is `install_lance_extension` at `:1559`, behind `atif-sql embed`); the
  stamped `(model, dim)` identity is read at `:1693` and checked by
  `packages/atif-duck/src/atif_duck/domain/embedding_guard.py:56`.
- stdout emitter: `packages/atif-cli/src/atif_cli/output.py:374`, which stops a row past
  `--max-rows`, clips cells past `--max-cell-chars`, and writes the envelope object for a JSON
  result that was cut (`:440-447`); a registration failure routes
  through `packages/atif-cli/src/atif_cli/duck_errors.py:81` instead.

## `find` and `read`

The retrieval loop: a `find` hit carries a step reference, and `read` opens it. `sessions` and
`describe` open the same connection and run three statements each: an id page, a check for
`session_stories`, and the lines for `sessions`
(`packages/atif-cli/src/atif_cli/sessions.py:217`, `:234`, `:235`); a `DESCRIBE`, a count, and
two sample rows for `describe` (`packages/atif-cli/src/atif_cli/describe.py:85`, `:89-94`, `:98`).

```mermaid The retrieval loop: find parses its flags, opens the registered connection without the sandbox, runs the find text macro once, and prints hits that each carry a step reference; read parses that reference, resolves the session, plans the window, reads it through the transcript macro, and prints it under a character budget.
sequenceDiagram
    participant U as person or agent
    participant F as CLI find
    participant R as CLI read
    participant RC as registered_connection
    participant DB as DuckDB in-process
    U->>F: find 'terms' --since 7d
    F->>F: build_request
    F->>RC: open
    RC->>DB: connect, attach lake, register(skip_vss)
    RC-->>F: con
    F->>DB: find_rows: find_text(...) ORDER BY rank LIMIT k + 1
    DB-->>F: rows
    F-->>U: hits with ref, more
    U->>R: read 'atif://corpus/session#from-to'
    R->>R: parse_ref
    R->>RC: open (the corpus the ref names)
    RC-->>R: con
    R->>DB: resolve_session
    R->>R: plan_window
    R->>DB: WINDOW_SQL: transcript(?, ?, ?)
    DB-->>R: steps
    R->>R: apply_budget
    R-->>U: passage, ref, what was cut
```

Sources, in dispatch order:

- CLI find: `packages/atif-cli/src/atif_cli/find.py:354`; `build_request` at `:160` called from
  `:507`, the connection opened at `:523`, `find_rows` at `:247` called from `:539`, and each hit
  given its reference at `:319`.
- CLI read: `packages/atif-cli/src/atif_cli/read.py:699`; `parse_ref` at `:159` called from `:856`,
  the connection opened at `:896`, `resolve_session` at `:669` called from `:909`, `plan_window` at
  `:216` called from `:936`, the window read with `WINDOW_SQL` (`:630`) at `:949`, and
  `apply_budget` at `:393` called from `:959`.
- registered_connection: `packages/atif-cli/src/atif_cli/app.py:2728`; it refuses root at `:2773`,
  attaches the lake at `:2817`, and registers without the embeddings surface at `:2505`. It applies
  no sandbox, because the statements are the CLI's own with every value bound; `describe` binds
  none and names only a view the static catalog lists.
- DuckDB in-process: the `find_text` macro at
  `packages/atif-duck/src/atif_duck/infrastructure/find_text.py:136` and the `transcript` macro at
  `packages/atif-duck/src/atif_duck/infrastructure/registry.py:2132`.

## `analyze`: one judgment stage

Classify is the exemplar. Conflicts, friction, and perceived make the same calls.

```mermaid One judgment stage of analyze: the orchestrator builds one reader over the session source, the stage checks the checkpoint, renders a session's transcript, calls the provider adapter, which sends one request to the model host the stage's settings select, and writes a Parquet part.
sequenceDiagram
    participant CLI as CLI analyze
    participant ORCH as run_analyze
    participant RD as CorpusReader
    participant SRC as session source
    participant LLM as LLM stages
    participant PV as provider adapter
    participant MH as model host
    participant AN as analytics dir
    CLI->>CLI: real run only, each host the stages call has a credential
    CLI->>ORCH: run_analyze(source)
    ORCH->>RD: CorpusReader(source)
    ORCH->>LLM: stage fns
    LLM->>PV: build_structured_provider()
    LLM->>AN: checkpoint read
    LLM->>RD: session_text()
    RD->>SRC: load steps (lake rows, or rows staged from the stored document)
    SRC-->>RD: StepEvent rows
    LLM->>PV: classify_structured()
    PV->>MH: model_request()
    MH-->>PV: response text and usage
    PV-->>LLM: schema instance
    LLM->>AN: write_part
```

Sources, in dispatch order:

- CLI analyze: `packages/atif-cli/src/atif_cli/app.py:2869`; settings resolved at `:3024-3032`,
  the session source chosen at `:3053` (`_analyze_source`, `:3164`), `run_analyze` called at `:3055`.
- The credential check: with `--no-dry-run` the command calls `check_analyze_hosts`
  (`packages/atif-analytics/src/atif_analytics/application/analyze.py:103`) before it opens the
  lake, and exits 78 when no credential can be confirmed for a host the selected stages call. The check is
  `check_hosts` at `packages/atif-models/src/atif_models/infrastructure/readiness.py:396`: it
  reads which key variables are set (`:51-56`), counts one that holds whitespace at an end
  as not ready, and, for the `bedrock` host with no key variable set, asks the AWS credential
  chain (`:224-246`). It sends no request to a model host. A dry run
  skips it.
- run_analyze: `packages/atif-analytics/src/atif_analytics/application/analyze.py:131`; the
  stages of the run chosen at `:169-176`, the table of stage functions at `:225-232`, each stage
  invoked at `:252`.
- CorpusReader: `packages/atif-analytics/src/atif_analytics/infrastructure/corpus_reader.py:379`,
  constructed once per run at
  `packages/atif-analytics/src/atif_analytics/application/analyze.py:182`; `session_text` at
  `packages/atif-analytics/src/atif_analytics/infrastructure/corpus_reader.py:580`.
- session source: the `SessionSource` Protocol at
  `packages/atif-analytics/src/atif_analytics/domain/ports.py:42`, satisfied by the lake's
  `LakeSessionSource` (`packages/atif-cli/src/atif_cli/lake_sessions.py:286`) or by
  `StagedSessionSource` (`:206`), which stages each session from its stored document and is
  the one `analyze` reads with no lake.
- LLM stages: the classify exemplar at
  `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:387`; structured
  call dispatched at
  `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:223`, its user
  message the fenced transcript and request line built by
  `packages/atif-analytics/src/atif_analytics/application/prompts.py:1086`.
- provider adapter: built once per stage by
  `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:47` through
  `build_structured_provider` at
  `packages/atif-models/src/atif_models/infrastructure/providers.py:20`, which returns
  `PydanticAiStructuredProvider`, the one adapter for every host and family, bound to the
  stage's `ModelSpec`
  (`packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1131`;
  `classify_structured` at `:1208`, the request sent under the retry policy at `:1276-1292`, usage
  recorded at `:1434-1439`, and the response text parsed into the schema instance at `:1456-1468`).
  Building it makes no client and reads no credential (`:1140-1144`), so a dry run builds one too.
- model host: the `host` of the stage's `ModelSpec`, which
  `packages/atif-models/src/atif_models/infrastructure/settings.py:188` resolves from
  `ATIF_SQL_LLM_HOST` (`:56`, `bedrock` when unset) or from a `host:name` value of the stage's
  model setting. The adapter sends one `pydantic_ai.direct.model_request` per attempt
  (`packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1290`) on the
  pydantic-ai model that `build_model` builds on the first call (`:914`, `:1178-1206`). On
  `bedrock` that is the OpenAI Responses API under `/openai/v1` of the `bedrock-runtime`
  endpoint the AWS SDK resolves for the Region, for a GPT model (`:561-581`, `:833-842`), and
  the Anthropic Messages API under `/anthropic` of the same endpoint for a Claude model
  (`:677-735`, `:882-900`). On `openai`, `anthropic`, and `google` it is the vendor's own API, at the
  vendor's own endpoint, with the key from the environment (`:300-304`, `:844-850`,
  `:890-898`, `:908-911`).
- analytics dir: `<corpus_root>/analytics/`, defined at
  `packages/atif-analytics/src/atif_analytics/domain/layout.py:62`, holding both the sharded parquet
  caches (`write_part`
  `packages/atif-analytics/src/atif_analytics/infrastructure/parquet_cache.py:90`, called at
  `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:289`) and the single
  SQLite WAL `state.db`
  (`packages/atif-analytics/src/atif_analytics/domain/layout.py:117`).
- analytics dir, SQLite arm: `filter_unchanged`
  `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/checkpointer.py:139` called
  at `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:119`;
  `mark_completed`
  `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/checkpointer.py:302` called
  at `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:297`; retry drain
  `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/retry_queue.py:265` called
  at `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:128`.

A host that rejects a call for a reason no retry changes raises `ProviderMisconfigured`
(`packages/atif-models/src/atif_models/domain/ports.py:92`). The stage queues no retry for that
unit: `hold_back_misconfigured`
(`packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:342`) takes it out
of the chunk at
`packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:244`, the stage
writes and checkpoints what the other units of the chunk returned, and raises the error at
`:317`, which ends `run_analyze`. Dispatch stops after the batch that drew the rejection
(`packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:321-322`). The
stage's `RejectionWatch` ends the run the same way after a batch that leaves three or more
units rejected with no named cause, none answered, and none failed another way; those units
are queued with the attempt counted
(`packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:188-279`, `:323-324`).

## `analyze --narrate`

```mermaid The narrate sequence for one session: load the steps and the declared subagents, split them into streams, and for each stream, subagents first, plan the remaining windows and make one call per window; then fold a story per subagent and one for the session, write the rows, and checkpoint.
sequenceDiagram
    participant NS as narrate_sessions
    participant NR as _Narrator
    participant RD as CorpusReader
    participant PV as provider adapter
    participant MH as model host
    participant AN as analytics dir
    NS->>AN: _pending: filter_unchanged, drain, blocked_units
    NS->>NR: narrate(session_id)
    NR->>RD: load_full_steps, subagents, task_notices
    RD-->>NR: steps, SubagentRef list, TaskNotice list
    NR->>NR: split_streams, link_subagents, _prepare
    loop each stream, subagents first
        NR->>NR: plan: resume_position, plan_windows
        loop each window
            NR->>PV: classify_structured(narration_prompt)
            PV->>MH: model_request()
            MH-->>PV: intent, actions, outcome
            PV-->>NR: WindowNarration
            NR->>AN: session_narration row
        end
        NR->>PV: classify_structured(story_prompt) for a subagent
        NR->>AN: subagent_stories row
    end
    NR->>PV: classify_structured(story_prompt)
    PV-->>NR: SessionStory
    NR->>AN: session_stories row
    NR-->>NS: _SessionResult
    NS->>AN: flush, mark_completed, mark_done
```

Sources, in dispatch order:

- narrate_sessions:
  `packages/atif-analytics/src/atif_analytics/application/use_cases/narrate.py:1166`; admission in
  `_pending` at `:948`; the batches run in `_narrate_async` at `:998`, which flushes the rows at
  `:1021` before it checkpoints at `:1063` and clears the retry queue at `:1067`.
- `_Narrator`: `:502`; one session in `narrate` at `:710`, its inputs loaded at `:607-610`, a stream
  and the subagents under it in `_narrate_stream` at `:727`, the windows planned at `:755` and
  each one called at `:773`, the subagent story at `:838`, and the session story at `:916`.
- CorpusReader: `load_full_steps`, `subagents`, and `task_notices` at
  `packages/atif-analytics/src/atif_analytics/infrastructure/corpus_reader.py:547`, `:556`, `:564`.
- The pure steps: `split_streams`, `link_subagents`, `plan_windows`, and `resume_position` at
  `packages/atif-analytics/src/atif_analytics/domain/narration.py:366`, `:475`, `:713`, `:787`;
  the messages built by `narration_prompt` and `story_prompt` at
  `packages/atif-analytics/src/atif_analytics/application/prompts.py:1114`, `:1286`.
- provider adapter and model host: as in the judgment stage, built with the model's own
  output limit as the cap
  (`packages/atif-analytics/src/atif_analytics/application/use_cases/narrate.py:1204`).
- analytics dir: the three caches written in `flush` at `:591-603`, under the directories named at
  `packages/atif-analytics/src/atif_analytics/domain/layout.py:31-35`.

## `analyze --review`

```mermaid The review sequence for one session on the default route: read the session's narrations, make one triage call that names the windows to open, render those windows' steps under step labels, make the review calls, check every quote against the step it cites, and write the findings that pass and one review row.
sequenceDiagram
    participant RS as review_sessions
    participant RV as _Reviewer
    participant RD as CorpusReader
    participant PV as provider adapter
    participant MH as model host
    participant AN as analytics dir
    RS->>AN: _pending: filter_unchanged, drain, blocked_units, narrated sessions
    RS->>RV: review(session_id)
    RV->>RD: load_full_steps
    RD-->>RV: steps
    RV->>AN: narrated_windows: the session's narration rows and story
    RV->>PV: classify_structured(review_triage_prompt)
    PV->>MH: model_request()
    MH-->>PV: ReviewTriage
    PV-->>RV: leads
    RV->>RV: _select, render_labeled, pack_groups
    loop each review call
        RV->>PV: classify_structured(review_prompt)
        PV->>MH: model_request()
        MH-->>PV: ReviewFindings
        PV-->>RV: findings with quotes
        RV->>RV: check_citations
    end
    RV->>AN: session_findings rows, session_reviews row
    RV-->>RS: _SessionResult
    RS->>AN: flush, mark_completed, mark_done
```

Sources, in dispatch order:

- review_sessions:
  `packages/atif-analytics/src/atif_analytics/application/use_cases/review.py:1023`; admission in
  `_pending` at `:782`; the batches run in `_review_async` at `:862`, which flushes at `:885`
  before it checkpoints at `:918` and clears the retry queue at `:922`.
- `_Reviewer`: `:325`; one session in `_review` at `:523`, the steps loaded at `:526`, the narrated
  windows located at `:534`, the triage call at `:542`, the windows chosen at `:558`, the steps
  labeled at `:569` and packed into calls at `:572`, each review call at `:582`, and the citation
  check at `:687`.
- The pure steps: `render_labeled`, `check_citations`, and `pack_groups` at
  `packages/atif-analytics/src/atif_analytics/domain/review.py:163`, `:291`, `:357`; the messages
  built by `review_triage_prompt` and `review_prompt` at
  `packages/atif-analytics/src/atif_analytics/application/prompts.py:1530`, `:1552`.
- provider adapter and model host: as in the judgment stage, built with the model's own output
  limit as the cap
  (`packages/atif-analytics/src/atif_analytics/application/use_cases/review.py:1054`). With
  `ATIF_SQL_LLM_MODEL_REVIEW` unset the model is `claude-sonnet-5-6` on a host that serves it
  and the stage's size alias on a host that does not
  (`packages/atif-models/src/atif_models/infrastructure/settings.py:129-130`, `:170-173`). A
  `host:name` value sends this stage's calls to the host it names
  (`packages/atif-models/src/atif_models/domain/registry.py:520-526`).
- analytics dir: findings written before the review row in `flush` at
  `packages/atif-analytics/src/atif_analytics/application/use_cases/review.py:397-404`, under the
  directories named at `packages/atif-analytics/src/atif_analytics/domain/layout.py:38-39`.

On the `steps` route the triage call and the narration read are absent: `planned_windows` cuts
every stream and every window is opened
(`packages/atif-analytics/src/atif_analytics/application/use_cases/review.py:459`).

## See also

- [data flow](../../architecture/data-flow.md)
- [processes](../../behavior/processes.md)
- [state machines](../../behavior/state-machines.md)
- [debugging guide](../../insights/debugging-guide.md)
- [module map](../../architecture/module-map.md)
- [business logic](../../insights/business-logic.md)

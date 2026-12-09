# atif-sql · Sequences

## materialize

```mermaid
sequenceDiagram
    participant CLI as CLI materialize
    participant UC as materialize UC
    participant SCAN as scanner
    participant PLAN as build_plan
    participant ADP as RealConverter
    participant CONV as converter
    participant FS as corpus artifacts
    CLI->>UC: materialize()
    UC->>FS: read watermark
    UC->>SCAN: scan_sources()
    SCAN-->>UC: SourceScan
    UC->>PLAN: quiesce + wmark
    PLAN-->>UC: to_materialize
    UC->>ADP: convert(jsonl)
    ADP->>CONV: convert events
    CONV-->>ADP: trajectory
    ADP-->>UC: conv output
    UC->>FS: write + swap
    UC->>FS: advance wmark
    UC-->>CLI: report
```

Sources, in dispatch order:

- CLI materialize: `packages/atif-cli/src/atif_cli/app.py:948`; report rendered at `:1112`.
- materialize UC: `packages/atif-corpus/src/atif_corpus/application/materialize.py:1501`;
  `read_watermark` at `:425` called from `:1624`, `scan_sources` called at `:1626`, `build_plan` called
  at `:1700`, `_write_session` at `:613` called from `:778`, watermark advanced at `:1780-1783`, report
  built at `:1795`.
- scanner: `packages/atif-corpus/src/atif_corpus/infrastructure/scanner.py:206`.
- build_plan: `packages/atif-corpus/src/atif_corpus/domain/sessions.py:218`.
- RealConverter: `packages/atif-cli/src/atif_cli/converter_adapter.py:80`, calling
  `packages/atif-converter/src/atif_converter/application/convert_and_audit.py:220`.
- converter: our ported Claude Code converter,
  `packages/atif-converter/src/atif_converter/domain/claude_code_conversion.py:1009`, reached from the
  seam at `packages/atif-converter/src/atif_converter/infrastructure/harbor_adapter.py:128`; the ATIF
  data classes and the validator the seam checks with (`:76`) are harbor's, vendored under
  `atif_converter.domain.atif`.
- corpus artifacts: path arithmetic in
  `packages/atif-corpus/src/atif_corpus/domain/layout.py:65`; the artifacts written and the
  directory swapped at `packages/atif-corpus/src/atif_corpus/application/materialize.py:692-734`
  through `write_json_atomic` (`packages/atif-corpus/src/atif_corpus/infrastructure/atomic.py:72`),
  its zstd siblings (`:142`, `:159`), and `replace_dir_atomic` (`:165`).

## query

```mermaid
sequenceDiagram
    participant CLI as CLI query
    participant REG as atif_duck register
    participant DB as DuckDB in-process
    participant FS as corpus artifacts
    participant LN as Lance store
    participant OUT as stdout emitter
    CLI->>DB: connect()
    CLI->>REG: register(con)
    REG->>DB: register_raw
    DB->>FS: read_json glob
    REG->>DB: register_views
    REG->>DB: ATTACH lance
    DB->>LN: read model,dim
    LN-->>DB: stored id+dim
    REG->>DB: register_macros
    REG->>DB: register_authorship
    REG->>DB: analytics DDL
    CLI->>DB: harden + lock
    CLI->>DB: execute(sql)
    DB-->>CLI: cursor
    CLI->>OUT: emit_cursor()
```

Sources, in dispatch order:

- CLI query: `packages/atif-cli/src/atif_cli/app.py:1459`; `duckdb.connect()` at `:1667`, the lake
  attached at `:1673` when it holds the corpus, `register` called at `:1677`,
  `_harden_query_connection` at `:607` called from `:1686`, caller SQL executed at `:1708`, emit at
  `:1714`.
- atif_duck register: `packages/atif-duck/src/atif_duck/infrastructure/registry.py:2238`, whose
  documented order is fixed at `:2258-2266`: `register_raw` `:637` (`register_lake_raw` instead when
  the lake is attached), `register_views` `:1024`, `register_vss` `:1695`, `register_macros` `:1999`,
  then the authorship surface, the `find_text` macro, and the analytics pair.
- DuckDB in-process: the connection opened by the CLI; the sandbox settings and
  `lock_configuration` are issued against it at `packages/atif-cli/src/atif_cli/app.py:667-676`.
- corpus artifacts: on the per-session path, session globs read through `read_json` at
  `packages/atif-duck/src/atif_duck/infrastructure/registry.py:754-769`; the analytics parquets bind
  through `packages/atif-duck/src/atif_duck/infrastructure/analytics.py:191`, with the analytics
  macros at `:316`.
- Lance store: written by atif-embed and read here, both through DuckDB's lance extension;
  `packages/atif-duck/src/atif_duck/infrastructure/registry.py:1756-1775` loads it and ATTACHes the
  store (installing it is `install_lance_extension` at `:1679`, behind `atif-sql embed`); the
  stamped `(model, dim)` identity is read at `:1820` and checked by
  `packages/atif-duck/src/atif_duck/domain/embedding_guard.py:51`.
- stdout emitter: `packages/atif-cli/src/atif_cli/output.py:368`; a registration failure routes
  through `packages/atif-cli/src/atif_cli/duck_errors.py:67` instead.

## analyze

```mermaid
sequenceDiagram
    participant CLI as CLI analyze
    participant ORCH as run_analyze
    participant RD as CorpusReader
    participant LLM as LLM stages
    participant PV as provider adapter
    participant BR as Bedrock runtime
    participant AN as analytics dir
    CLI->>ORCH: run_analyze()
    ORCH->>RD: CorpusReader()
    ORCH->>LLM: stage fns
    LLM->>PV: build_structured_provider()
    LLM->>AN: checkpoint read
    LLM->>RD: session_text()
    LLM->>PV: classify_structured()
    PV->>BR: invoke_model()
    BR-->>PV: response JSON
    PV-->>LLM: schema instance
    LLM->>AN: write_part
```

Sources, in dispatch order:

- CLI analyze: `packages/atif-cli/src/atif_cli/app.py:1977`; settings resolved at `:2060-2067`,
  `run_analyze` called at `:2078`.
- run_analyze: `packages/atif-analytics/src/atif_analytics/application/analyze.py:45`; the
  `stages` list at `:117-124`, each stage invoked at `:145`.
- CorpusReader: `packages/atif-analytics/src/atif_analytics/infrastructure/corpus_reader.py:471`,
  constructed once per run at
  `packages/atif-analytics/src/atif_analytics/application/analyze.py:74`; `session_text` at
  `packages/atif-analytics/src/atif_analytics/infrastructure/corpus_reader.py:676`.
- LLM stages: the classify exemplar at
  `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:374`; structured
  call dispatched at
  `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:218`, its user
  message the fenced transcript and request line built by
  `packages/atif-analytics/src/atif_analytics/application/prompts.py:1086`.
- provider adapter: built once per stage by
  `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:36` through
  `build_structured_provider` at
  `packages/atif-models/src/atif_models/infrastructure/providers.py:20`, which returns
  `OpenAiBedrockProvider` for the default `openai` family
  (`packages/atif-models/src/atif_models/infrastructure/openai_bedrock.py:81`;
  `classify_structured` at `:149`, response parsed into the schema instance at `:201`)
  and `AnthropicBedrockProvider` for `anthropic`
  (`packages/atif-models/src/atif_models/infrastructure/anthropic_bedrock.py:130`;
  `classify_structured` at `:185`, response parsed at `:239`).
- Bedrock runtime: blocking `invoke_model` at
  `packages/atif-models/src/atif_models/infrastructure/openai_bedrock.py:193` and
  `packages/atif-models/src/atif_models/infrastructure/anthropic_bedrock.py:231`, on the
  `bedrock-runtime` client both adapters build through
  `packages/atif-models/src/atif_models/infrastructure/bedrock_common.py:88`.
- analytics dir: `<corpus_root>/analytics/`, defined at
  `packages/atif-analytics/src/atif_analytics/domain/layout.py:62`, holding both the sharded parquet
  caches (`write_part`
  `packages/atif-analytics/src/atif_analytics/infrastructure/parquet_cache.py:90`, called at
  `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:282`) and the single
  SQLite WAL `state.db`
  (`packages/atif-analytics/src/atif_analytics/domain/layout.py:117`).
- analytics dir, SQLite arm: `filter_unchanged`
  `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/checkpointer.py:139` called
  at `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:115`;
  `mark_completed`
  `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/checkpointer.py:302` called
  at `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:290`; retry drain
  `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/retry_queue.py:265` called
  at `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:124`.

## See also

- [processes](../../behavior/processes.md)
- [debugging guide](../../insights/debugging-guide.md)
- [module map](../../architecture/module-map.md)
- [business logic](../../insights/business-logic.md)
- [data flow](../../architecture/data-flow.md)

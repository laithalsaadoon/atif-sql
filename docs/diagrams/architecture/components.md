# atif-sql · Components

One class per package, with the entry points that carry its work, and one edge per import that
exists. The two tables after the legend say where each edge is made and how work crosses the
boundaries no import may cross.

```mermaid The seven workspace members as classes with their entry points: atif-cli calls atif-converter, atif-corpus, atif-duck, atif-analytics, and atif-embed, and atif-analytics calls atif-models. No other member imports another.
classDiagram
    class AtifCliApp {
        +convert(session_jsonl)
        +export(session)
        +ingest(paths)
        +materialize()
        +status()
        +query(sql)
        +sessions()
        +find(terms)
        +read(session)
        +describe(view)
        +guide()
        +analyze()
        +embed()
        +search(query_text)
        +examples()
        +schema()
        +cron()
        +lake()
        +corpus()
    }
    class AtifConverter {
        +emit_claude_code_v2()
        +emit_codex_v2()
        +convert_and_audit()
        +convert_codex_and_audit()
        +convert_session()
        +enrich_trajectory(trajectory)
        +validate_trajectory()
    }
    class CorpusMaterializer {
        +materialize(converter, session_sink)
        +read_watermark(path)
        +scan_source_root(source_root)
        +build_plan(sessions)
    }
    class DuckRegistry {
        +register(con, corpus_root)
        +register_lake_raw(con, reader)
        +register_views(con)
        +register_vss(con)
        +register_macros(con)
        +register_authorship(con)
        +register_find_text(con)
        +register_analytics(con)
        +attach_lake_for_query(con, layout)
        +sync_sessions(corpus_root, agent, session_ids)
        +rebuild_lake(layout, corpora)
        +build_examples()
    }
    class EmbedBackfill {
        +run_backfill(corpus_root)
        +embed_query(text)
        +discover_unembedded()
        +prune_orphans(corpus_root)
        +build_embedder(settings)
        +ensure_provider_installed(settings)
    }
    class AnalyticsPipelines {
        +run_analyze(settings)
        +analyze_models(settings, stages)
        +check_analyze_hosts(settings, stages)
        +classify_sessions(settings)
        +detect_conflicts(settings)
        +detect_user_friction(settings)
        +detect_perceived_errors(settings)
        +narrate_sessions(settings)
        +review_sessions(settings)
        +build_provider(settings)
    }
    class ModelRegistry {
        +resolve(size, family, host)
        +resolve_model(name, host)
        +spec_for(pipeline)
        +estimate_cost(spec)
        +check_hosts(hosts)
        +build_structured_provider(spec)
        +classify_structured()
    }
    AtifCliApp --> AtifConverter : converts
    AtifCliApp --> CorpusMaterializer : materializes
    AtifCliApp --> DuckRegistry : registers
    AtifCliApp --> AnalyticsPipelines : dispatches
    AtifCliApp --> EmbedBackfill : embeds
    AnalyticsPipelines --> ModelRegistry : resolves
```

## Legend

### Classes

Each node is one uv workspace member, the unit the import-linter contracts
at `pyproject.toml:585-646` constrain. Every use case and registration entry point
is a module-level function, so the `+` entries are functions rather than methods, apart from
three: `sync_sessions` is the method of `DuckLakeSessionSink`, `spec_for` is a method of
`LlmSettings`, and `classify_structured` is a Protocol method.

`AtifCliApp`'s entries are the nineteen commands, registered in two ways. Nine carry an
`@app.command` decorator in `packages/atif-cli/src/atif_cli/app.py`. `read`, `find`, `sessions`,
`describe`, `guide`, `ingest`, and `export` live in their own modules and are registered by `app.command(...)` calls, as are
the `cron`, `lake`, and `corpus` sub-apps (`packages/atif-cli/src/atif_cli/app.py:159-177`). `app`
is the `cyclopts.App` at `packages/atif-cli/src/atif_cli/app.py:145`
and `main` at `packages/atif-cli/src/atif_cli/app.py:4571` is the `atif-sql`
console script declared at `pyproject.toml:75`.

| Class | Workspace member | Method entry | Declared at |
| --- | --- | --- | --- |
| `AtifCliApp` | atif-cli | `convert` | `packages/atif-cli/src/atif_cli/app.py:827` |
| `AtifCliApp` | atif-cli | `export` | `packages/atif-cli/src/atif_cli/export.py` |
| `AtifCliApp` | atif-cli | `ingest` | `packages/atif-cli/src/atif_cli/ingest.py:459` |
| `AtifCliApp` | atif-cli | `materialize` | `packages/atif-cli/src/atif_cli/app.py:1080` |
| `AtifCliApp` | atif-cli | `status` | `packages/atif-cli/src/atif_cli/app.py:1744` |
| `AtifCliApp` | atif-cli | `query` | `packages/atif-cli/src/atif_cli/app.py:2174` |
| `AtifCliApp` | atif-cli | `sessions` | `packages/atif-cli/src/atif_cli/sessions.py:279` |
| `AtifCliApp` | atif-cli | `find` | `packages/atif-cli/src/atif_cli/find.py:354` |
| `AtifCliApp` | atif-cli | `read` | `packages/atif-cli/src/atif_cli/read.py:718` |
| `AtifCliApp` | atif-cli | `describe` | `packages/atif-cli/src/atif_cli/describe.py:149` |
| `AtifCliApp` | atif-cli | `guide` | `packages/atif-cli/src/atif_cli/guide.py:130` |
| `AtifCliApp` | atif-cli | `analyze` | `packages/atif-cli/src/atif_cli/app.py:2926` |
| `AtifCliApp` | atif-cli | `embed` | `packages/atif-cli/src/atif_cli/app.py:3302` |
| `AtifCliApp` | atif-cli | `search` | `packages/atif-cli/src/atif_cli/app.py:3601` |
| `AtifCliApp` | atif-cli | `examples` | `packages/atif-cli/src/atif_cli/app.py:4234` |
| `AtifCliApp` | atif-cli | `schema` | `packages/atif-cli/src/atif_cli/app.py:4341` |
| `AtifCliApp` | atif-cli | `cron` | `packages/atif-cli/src/atif_cli/cron.py:495` (`install`), `:542` (`status`) |
| `AtifCliApp` | atif-cli | `lake` | `packages/atif-cli/src/atif_cli/lake.py:167` (`rebuild`), `:329` (`verify`), `:472` (`status`), `:530` (`compact`) |
| `AtifCliApp` | atif-cli | `corpus` | `packages/atif-cli/src/atif_cli/corpus.py:337` (`slim`) |
| `AtifConverter` | atif-converter | `emit_claude_code_v2` | `packages/atif-converter/src/atif_converter/application/emit_claude_code.py:217` |
| `AtifConverter` | atif-converter | `emit_codex_v2` | `packages/atif-converter/src/atif_converter/application/emit_codex.py:124` |
| `AtifConverter` | atif-converter | `convert_and_audit` | `packages/atif-converter/src/atif_converter/application/convert_and_audit.py:284` |
| `AtifConverter` | atif-converter | `convert_codex_and_audit` | `packages/atif-converter/src/atif_converter/application/convert_codex.py:153` |
| `AtifConverter` | atif-converter | `convert_session` | `packages/atif-converter/src/atif_converter/infrastructure/harbor_adapter.py:167` |
| `AtifConverter` | atif-converter | `enrich_trajectory` | `packages/atif-converter/src/atif_converter/domain/enrichment.py:241` |
| `AtifConverter` | atif-converter | `validate_trajectory` | `packages/atif-converter/src/atif_converter/infrastructure/harbor_adapter.py:84` |
| `CorpusMaterializer` | atif-corpus | `materialize` | `packages/atif-corpus/src/atif_corpus/application/materialize.py:1549` |
| `CorpusMaterializer` | atif-corpus | `read_watermark` | `packages/atif-corpus/src/atif_corpus/application/materialize.py:440` |
| `CorpusMaterializer` | atif-corpus | `scan_source_root` | `packages/atif-corpus/src/atif_corpus/infrastructure/scanner.py:387` |
| `CorpusMaterializer` | atif-corpus | `build_plan` | `packages/atif-corpus/src/atif_corpus/domain/sessions.py:218` |
| `DuckRegistry` | atif-duck | `register` | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:2220` |
| `DuckRegistry` | atif-duck | `register_lake_raw` | `packages/atif-duck/src/atif_duck/infrastructure/lake.py:1571` |
| `DuckRegistry` | atif-duck | `register_views` | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:859` |
| `DuckRegistry` | atif-duck | `register_vss` | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:1579` |
| `DuckRegistry` | atif-duck | `register_macros` | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:1895` |
| `DuckRegistry` | atif-duck | `register_authorship` | `packages/atif-duck/src/atif_duck/infrastructure/authorship.py:118` |
| `DuckRegistry` | atif-duck | `register_find_text` | `packages/atif-duck/src/atif_duck/infrastructure/find_text.py:210` |
| `DuckRegistry` | atif-duck | `register_analytics` | `packages/atif-duck/src/atif_duck/infrastructure/analytics.py:191` |
| `DuckRegistry` | atif-duck | `attach_lake_for_query` | `packages/atif-duck/src/atif_duck/infrastructure/lake.py:1525` |
| `DuckRegistry` | atif-duck | `sync_sessions` | `packages/atif-duck/src/atif_duck/infrastructure/lake.py:1335`, the method of `DuckLakeSessionSink` at `:1295` |
| `DuckRegistry` | atif-duck | `rebuild_lake` | `packages/atif-duck/src/atif_duck/infrastructure/lake.py:1253` |
| `DuckRegistry` | atif-duck | `build_examples` | `packages/atif-duck/src/atif_duck/domain/examples.py:336` |
| `EmbedBackfill` | atif-embed | `run_backfill` | `packages/atif-embed/src/atif_embed/application/embed.py:64` |
| `EmbedBackfill` | atif-embed | `embed_query` | `packages/atif-embed/src/atif_embed/application/embed.py:315` |
| `EmbedBackfill` | atif-embed | `discover_unembedded` | `packages/atif-embed/src/atif_embed/application/embed.py:46` |
| `EmbedBackfill` | atif-embed | `prune_orphans` | `packages/atif-embed/src/atif_embed/application/prune.py:32` |
| `EmbedBackfill` | atif-embed | `build_embedder` | `packages/atif-embed/src/atif_embed/infrastructure/providers.py:42`, which picks one of three adapters by the kind of the selected provider's row in `packages/atif-embed/src/atif_embed/domain/provider_table.py:115-228`: `EmbeddingGemmaLocalEmbedder` for `gemma`, `CohereBedrockEmbedder` for `cohere`, and `PydanticAiEmbedder` for `openai`, `google`, and `cohere-api` |
| `EmbedBackfill` | atif-embed | `ensure_provider_installed` | `packages/atif-embed/src/atif_embed/infrastructure/providers.py:64` |
| `AnalyticsPipelines` | atif-analytics | `run_analyze` | `packages/atif-analytics/src/atif_analytics/application/analyze.py:131` |
| `AnalyticsPipelines` | atif-analytics | `analyze_models` | `packages/atif-analytics/src/atif_analytics/application/analyze.py:87` |
| `AnalyticsPipelines` | atif-analytics | `check_analyze_hosts` | `packages/atif-analytics/src/atif_analytics/application/analyze.py:103` |
| `AnalyticsPipelines` | atif-analytics | `classify_sessions` | `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:387` |
| `AnalyticsPipelines` | atif-analytics | `detect_conflicts` | `packages/atif-analytics/src/atif_analytics/application/use_cases/conflicts.py:363` |
| `AnalyticsPipelines` | atif-analytics | `detect_user_friction` | `packages/atif-analytics/src/atif_analytics/application/use_cases/friction.py:533` |
| `AnalyticsPipelines` | atif-analytics | `detect_perceived_errors` | `packages/atif-analytics/src/atif_analytics/application/use_cases/perceived.py:370` |
| `AnalyticsPipelines` | atif-analytics | `narrate_sessions` | `packages/atif-analytics/src/atif_analytics/application/use_cases/narrate.py:1166` |
| `AnalyticsPipelines` | atif-analytics | `review_sessions` | `packages/atif-analytics/src/atif_analytics/application/use_cases/review.py:1023` |
| `AnalyticsPipelines` | atif-analytics | `build_provider` | `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:47` |
| `ModelRegistry` | atif-models | `resolve` | `packages/atif-models/src/atif_models/domain/registry.py:540` |
| `ModelRegistry` | atif-models | `resolve_model` | `packages/atif-models/src/atif_models/domain/registry.py:510` |
| `ModelRegistry` | atif-models | `spec_for` | `packages/atif-models/src/atif_models/infrastructure/settings.py:188` |
| `ModelRegistry` | atif-models | `estimate_cost` | `packages/atif-models/src/atif_models/domain/registry.py:576` |
| `ModelRegistry` | atif-models | `check_hosts` | `packages/atif-models/src/atif_models/infrastructure/readiness.py:396` |
| `ModelRegistry` | atif-models | `build_structured_provider` | `packages/atif-models/src/atif_models/infrastructure/providers.py:20` |
| `ModelRegistry` | atif-models | `classify_structured` | `packages/atif-models/src/atif_models/domain/ports.py:201`, the one method of the `LlmStructuredProvider` Protocol at `packages/atif-models/src/atif_models/domain/ports.py:185`, which also carries a `usage` property (`:192-193`). One class implements it for every model host: `PydanticAiStructuredProvider`, at `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1208` |

`register` binds the raw relations (through `register_lake_raw` when a lake is attached), then
calls the other registrars in binding order: the views, the embeddings surface, the macros, the
authorship surface, `find_text`, and the analytics pair
(`packages/atif-duck/src/atif_duck/infrastructure/registry.py:2323-2352`).
`run_analyze` dispatches all six model stages from one table at
`packages/atif-analytics/src/atif_analytics/application/analyze.py:225-232`.

### Relationships

Every edge is one import plus one call. **Every cross-package import in `atif_cli.app`
is indented into the function body that needs it**, never at module top, and so is every one
in atif-analytics but one:
`packages/atif-analytics/src/atif_analytics/application/analyze.py:50` imports the
`ProviderMisconfigured` error class at module top and re-exports it for atif-cli. Its module,
`packages/atif-models/src/atif_models/domain/ports.py`, imports no model host's SDK.
A fresh-interpreter test asserts that a bare `import atif_cli.app` pulls in none
of `duckdb`, `harbor`, `boto3`, `polars`, `onnxruntime`, `pydantic_ai`, or a model host's SDK
(`_FORBIDDEN_EAGER_IMPORTS` at `packages/atif-cli/tests/test_lean_import.py:31-66`),
and `packages/atif-cli/src/atif_cli/app.py:66-69` records that as the reason the
heavy imports sit in the command bodies. A line-anchored grep for `^from atif_`
therefore finds one of these edges, the import in `analyze.py`. It also hits the atif-cli helper
modules that `atif_cli.app`
imports inside its function bodies (`converter_adapter`, `duck_errors`, `lake_sessions`,
`embed_lake`), which import their siblings at module top.

Most edges originate at `AtifCliApp`, which
`packages/atif-cli/src/atif_cli/app.py:3-7` names the workspace's composition
root. Those edges are the whole of its outbound surface: an unanchored grep for
`from atif_(converter|corpus|duck|models|embed|analytics)` across
`packages/atif-cli/src` returns hits spanning exactly those members, and
**atif-cli never imports atif-models**.

| Edge | Verb | Import site | Call site |
| --- | --- | --- | --- |
| `AtifCliApp -> AtifConverter` | converts | `packages/atif-cli/src/atif_cli/app.py:886-887` | `packages/atif-cli/src/atif_cli/app.py:899`, `:901` |
| `AtifCliApp -> CorpusMaterializer` | materializes | `packages/atif-cli/src/atif_cli/app.py:1171` | `packages/atif-cli/src/atif_cli/app.py:1214` |
| `AtifCliApp -> DuckRegistry` | registers | `packages/atif-cli/src/atif_cli/app.py:2391`, `:2851`, `:3941-3945` | `packages/atif-cli/src/atif_cli/app.py:2417` for `query`, `:2875` and `:2890` for `sessions`, `find`, `read`, and `describe`, `:3973` for `search` |
| `AtifCliApp -> AnalyticsPipelines` | dispatches | `packages/atif-cli/src/atif_cli/app.py:3073-3078` | `packages/atif-cli/src/atif_cli/app.py:3112` |
| `AtifCliApp -> EmbedBackfill` | embeds | `packages/atif-cli/src/atif_cli/app.py:3462` | `packages/atif-cli/src/atif_cli/app.py:3505` |
| `AnalyticsPipelines -> ModelRegistry` | resolves | `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:65` | `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:68`, `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:71` |

### Relationships the import contracts forbid

`pyproject.toml:637-640` declares an `independence` contract over
`atif_converter`, `atif_corpus`, `atif_duck`, `atif_models`, and `atif_embed`, so
no edge may connect any two of them. `pyproject.toml:642-646` declares a
`forbidden` contract admitting exactly one analytics edge, to `atif_models`. Both
are checked by `lint:imports`, one of the gates `mise run check`
depends on (`mise.toml:254`, in the list at `mise.toml:249-269`).

A Protocol declared in one member and implemented in another is **not** an edge
between them: the implementation satisfies it structurally, and the composition
root supplies the instance. Neither is a permission comment an edge: the comment at
`pyproject.toml:632-636` leaves atif-cli and atif-analytics free to import
atif-models, a reach atif-cli doesn't take.

Four ports carry work across a boundary no import may cross. Each of the first four rows names
the Protocol, the adapter that satisfies it, and the line where atif-cli puts the two together.
The last row is an edge atif-cli is allowed and does not take.

| Absent edge | How the same work reaches across the boundary |
| --- | --- |
| `CorpusMaterializer -> AtifConverter` | `materialize` takes a `ConverterPort` parameter (`packages/atif-corpus/src/atif_corpus/application/materialize.py:1553`), the Protocol at `packages/atif-corpus/src/atif_corpus/domain/ports.py:115`. `AtifCliApp` constructs the `RealConverter` adapter (`packages/atif-cli/src/atif_cli/converter_adapter.py:156`), which calls the Claude Code or the Codex ATIF v2 use case by agent (`:144-149`), and injects it at `packages/atif-cli/src/atif_cli/app.py:1217`; that adapter's docstring names the independence contract as its reason to live in atif-cli (`packages/atif-cli/src/atif_cli/converter_adapter.py:5-11`). |
| `CorpusMaterializer -> DuckRegistry` | `materialize` hands every session it publishes to a `SessionSink` (`packages/atif-corpus/src/atif_corpus/application/materialize.py:1567`), the Protocol at `packages/atif-corpus/src/atif_corpus/domain/ports.py:173`. atif-duck's `DuckLakeSessionSink` satisfies it (`packages/atif-duck/src/atif_duck/infrastructure/lake.py:1295`), and `AtifCliApp` injects it at `packages/atif-cli/src/atif_cli/app.py:1200-1201` unless `--no-lake` is given. This is how the lake stays current without atif-corpus importing atif-duck. |
| `EmbedBackfill -> DuckRegistry` | `EmbedBackfill` parses no stored document. Its `TextRowsPort` adapter with no lake, `CorpusTextRows` (`packages/atif-embed/src/atif_embed/infrastructure/corpus_text_rows.py:46`), against the Protocol at `packages/atif-embed/src/atif_embed/domain/ports.py:112`, takes the corpus's step texts from a reader `AtifCliApp` hands it (`packages/atif-cli/src/atif_cli/embed_lake.py:104`), which stages each session from its stored document through atif-duck (stated at `pyproject.toml:581-583`). With the lake on, the default, `AtifCliApp` wraps that adapter in `LakeTextRows` (`packages/atif-embed/src/atif_embed/infrastructure/lake_text_rows.py:89`), which reads the lake through the `LakeStepsPort` Protocol (`packages/atif-embed/src/atif_embed/domain/ports.py:221`) that atif-cli implements over atif-duck (`packages/atif-cli/src/atif_cli/embed_lake.py:73`). |
| `AnalyticsPipelines -> CorpusMaterializer` and `AnalyticsPipelines -> DuckRegistry` | `AnalyticsPipelines` reads sessions through its `SessionSource` Protocol (`packages/atif-analytics/src/atif_analytics/domain/ports.py:42`), behind one `CorpusReader` (`packages/atif-analytics/src/atif_analytics/infrastructure/corpus_reader.py:379`) constructed once per run at `packages/atif-analytics/src/atif_analytics/application/analyze.py:182`. The package parses no stored document and has no source of its own: a reader built with none raises (`packages/atif-analytics/src/atif_analytics/infrastructure/corpus_reader.py:359`). `AtifCliApp` hands that reader `LakeSessionSource` (`packages/atif-cli/src/atif_cli/lake_sessions.py:286`) with the lake on, the default, and `StagedSessionSource` (`packages/atif-cli/src/atif_cli/lake_sessions.py:206`), which stages each session from its stored document, otherwise. atif-cli adapts both from atif-duck's readers. |
| `AtifCliApp -> ModelRegistry` | `AtifCliApp` never reaches atif-models. Model selection happens inside `AnalyticsPipelines`, whose `build_provider` resolves a spec through `spec_for` (`packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:68`) and hands it to `build_structured_provider` (`packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:71`), so no language model id is written down outside atif-models. The spec carries the model host (`packages/atif-models/src/atif_models/domain/registry.py:137`). atif-cli takes the two atif-models names it uses, the `ProviderMisconfigured` error and the host readiness report, from atif-analytics (`packages/atif-analytics/src/atif_analytics/application/analyze.py:50`, `:103-128`). |

## See also

- [system overview](../../architecture/system-overview.md)
- [module map](../../architecture/module-map.md)
- [processes](../../behavior/processes.md)
- [impact analysis](../../insights/impact-analysis.md)
- [contract map](../../insights/contract-map.md)
- [business logic](../../insights/business-logic.md)

# atif-sql · Impact analysis

The reader's question: *if I touch X, what else do I have to think about?*

**What "high-impact surface" means here, and why it is not inbound-import count.** The packet's
default rule is the top 8 modules by inbound reference count. That rule mis-ranks this workspace, and
the substitution is deliberate. The import-linter contracts forbid most of the packages from
importing each other (`pyproject.toml:634-637`), so the surfaces that cost the most to change are
exactly the ones with the *fewest* inbound imports: a corpus filename string has several independent
readers and no import edges. Ranking by import count would put `atif_analytics`' many intra-package
edges on top and leave every cross-package contract off the list.

A surface is high-impact here when **changing it forces a coordinated edit in a file that no import
edge connects to it, and a named gate fails if you miss one.** Surfaces are ordered by how many
distinct enforcement mechanisms fire (a test, an import-linter contract, a CI step, a `KeyError` at
build time) and how many packages the edit spans.

**How the consumer sets below were derived.** There is no code index in this repo (no `.codegraph/`,
no LSP index, no symbol graph), so no count here came from one. Each set was built by grepping import
statements for the symbol and then **reading every hit's import line** to confirm which package the
name resolved to. These properties of this codebase make that confirmation step load-bearing rather
than pedantic:

- **Nearly every cross-package import is indented**: inside a function body or an `if TYPE_CHECKING:`
  block, because the lean-import contract defers them (`packages/atif-cli/src/atif_cli/app.py:66-69`).
  The exceptions are four atif-cli helper modules (`atif_cli.converter_adapter`, `atif_cli.duck_errors`,
  `atif_cli.embed_lake`, and `atif_cli.lake_sessions`) that import siblings at module scope, and
  `atif_cli.app` imports each of them only inside a function body. A line-anchored `^from atif_` grep
  finds only those four. The census behind this file allowed leading whitespace and then read each
  enclosing scope.
- **Names collide across packages.** `DomainError` is declared independently in several packages and
  `EmbeddingProviderMismatch` in more than one: `packages/atif-duck/src/atif_duck/domain/embedding_guard.py:38`
  derives from bare `Exception`, `packages/atif-embed/src/atif_embed/domain/errors.py:35` from
  atif-embed's own `DomainError`. Near-names compound it:
  `packages/atif-embed/src/atif_embed/infrastructure/cohere_bedrock.py:44` imports
  `EmbeddingProviderUnavailable`, which is not the `EmbeddingProvider` Protocol.
- **A Protocol implementation usually imports nothing from its Protocol.** Structural satisfaction
  leaves no edge in either direction, so most adapters are invisible to any import-graph query. See
  the Protocols section.

The internal graph is a star: `atif-cli` to its declared siblings, plus exactly one
`atif-analytics → atif-models` edge. atif-cli doesn't declare atif-models
(`packages/atif-cli/pyproject.toml:32-36` lists its siblings, none of them atif-models), and its
only import of it is in a test (`packages/atif-cli/tests/test_analyze_lake.py:46`). The CLI surface is
nineteen top-level commands, and they are registered two ways: nine are functions in `atif_cli.app`
under `@app.command` (`convert`, `materialize`, `status`, `query`, `analyze`, `embed`, `search`,
`examples`, `schema`), and ten are registered by call from their own modules (`cron`, `lake`,
`corpus`, `read`, `find`, `sessions`, `describe`, `guide`, `ingest`, `export`; `packages/atif-cli/src/atif_cli/app.py:159-177`). A census of the decorator
sites alone misses the second group, so the consumer tables below name both.

## The static DuckDB catalog

Defined at: `packages/atif-duck/src/atif_duck/domain/catalog.py:32`

The catalogs (`VIEW_NAMES`, `MACRO_NAMES`, `ANALYTICS_VIEW_NAMES`,
`ANALYTICS_MACRO_SIGNATURES`) plus `VIEW_SCHEMA`, `TABLE_MACRO_NAMES`, `DESCRIPTIONS`, and
`DEFAULT_PRICING`. Adding one view or macro is an edit in several places, and each place has a gate.

| Downstream | Type | Edit on change | Citation |
| --- | --- | --- | --- |
| `atif_duck.domain.examples`: derives every example from every catalog | direct import | yes | `packages/atif-duck/src/atif_duck/domain/examples.py:40-49` |
| `DESCRIPTIONS`: one entry per object; `_description()` raises `KeyError` without it | direct import | yes | `packages/atif-duck/src/atif_duck/domain/catalog.py:671` and `packages/atif-duck/src/atif_duck/domain/examples.py:327-333` |
| `ARG_EXEMPLARS`: needed only when a macro introduces a NEW parameter name; `_macro_sql()` raises `KeyError` without it | direct import | yes | `packages/atif-duck/src/atif_duck/domain/examples.py:94-126` and `packages/atif-duck/src/atif_duck/domain/examples.py:283-291` |
| `TABLE_MACRO_NAMES`: membership required when the DDL says `AS TABLE`, or the derived SQL uses the wrong call shape | direct import | yes | `packages/atif-duck/src/atif_duck/domain/catalog.py:648` |
| `atif_duck.infrastructure.registry`: owns the real DDL and imports `DEFAULT_PRICING` | direct import | yes | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:101` |
| `atif_duck.infrastructure.analytics`: `register_analytics` and `register_analytics_macros` own the DDL the analytics catalogs describe | indirect | yes | `packages/atif-duck/src/atif_duck/infrastructure/analytics.py:191` and `packages/atif-duck/src/atif_duck/infrastructure/analytics.py:316` |
| `atif_duck.infrastructure.authorship`: `register_authorship` owns the DDL for `step_author`, `user_steps`, `human_turns`, and `session_outcomes` | indirect | yes | `packages/atif-duck/src/atif_duck/infrastructure/authorship.py:120` |
| `atif_cli.app.schema`: deferred import of `VIEW_SCHEMA`, `MACRO_SIGNATURES`, `ANALYTICS_VIEW_SCHEMA`, and `ANALYTICS_MACRO_SIGNATURES` | direct import | no | `packages/atif-cli/src/atif_cli/app.py:4378-4384` |
| `atif_cli.app.examples`: deferred import of `build_examples` + the two value tuples | direct import | no | `packages/atif-cli/src/atif_cli/app.py:4285-4289` |
| `atif_cli.read`, `atif_cli.find`, `atif_cli.sessions`: each binds a table macro by POSITION (`transcript(?, ?, ?)`, `find_text` with seven arguments, `session_briefs`), so a parameter added to or reordered in one of those macros breaks a command; the hop examples build their `transcript` call from `MACRO_SIGNATURES` | indirect | yes | `packages/atif-cli/src/atif_cli/read.py:651`, `packages/atif-cli/src/atif_cli/find.py:74`, `packages/atif-cli/src/atif_cli/sessions.py:82`, `packages/atif-duck/src/atif_duck/domain/examples.py:316-319` |
| `atif_cli.describe`: reads the four schema dicts and `DESCRIPTIONS` to describe one view | direct import | no | `packages/atif-cli/src/atif_cli/describe.py:214-221` |
| `test_examples.py::test_every_example_executes`: parametrized over every derived example, `fetchall()` forces materialization | test | yes | `packages/atif-duck/tests/test_examples.py:130-137` |
| `test_examples.py` drift catchers: description coverage, exemplar coverage, `AS TABLE` set equality, example-or-exclusion coverage | test | yes | `packages/atif-duck/tests/test_examples.py:326-391` |
| `test_duck_views.py::test_view_schema_matches_describe`: `DESCRIBE` output equals `VIEW_SCHEMA` column-for-column | test | yes | `packages/atif-duck/tests/test_duck_views.py:58-66` |
| `test_duck_views.py::test_macro_signatures_match_ddl`: regex-parses the DDL and asserts equality | test | yes | `packages/atif-duck/tests/test_duck_views.py:74-115` |
| `test_analytics_views.py::test_analytics_macro_signatures_match_ddl`: same for the analytics half | test | yes | `packages/atif-duck/tests/test_analytics_views.py:597-612` |
| `test_duck_views.py::test_default_pricing_matches_published_list_rates_exactly`: oracle table, key-for-key | test | yes | `packages/atif-duck/tests/test_duck_views.py:596-604` |
| `test_app.py::TestSchema` / `TestExamples`: the JSON payload tests assert against the catalog and `build_examples()`, not literals | test | no | `packages/atif-cli/tests/test_app.py:206-220` and `packages/atif-cli/tests/test_app.py:254-273` |

### Blast-radius notes

- **`EXCLUSIONS` is the only sanctioned way to add a catalog object without an example, and it is
  policed in both directions.** The dict is currently empty
  (`packages/atif-duck/src/atif_duck/domain/examples.py:133`), and a stale key (or a key that still
  emits an example) fails `test_exclusions_reference_real_catalog_objects`
  (`packages/atif-duck/tests/test_examples.py:345`).
- **`atif-sql schema` prints every catalog, each object tagged with its `requires` value.** It
  reads the core and analytics schema and signature dicts (`packages/atif-cli/src/atif_cli/app.py:4378-4384`)
  and labels every name through `object_requires`, so a new view or macro lands in both
  `atif-sql schema` and `atif-sql examples` output. `packages/atif-cli/tests/test_app.py:216`
  asserts set equality against the union of `VIEW_SCHEMA` and `ANALYTICS_VIEW_SCHEMA`, and
  `packages/atif-cli/tests/test_app.py:222-240` pins the `requires` values.
- **Column ORDER in `VIEW_SCHEMA` is load-bearing.** The drift test asserts tuple equality against
  `DESCRIBE`, so reordering a `SELECT` list in the DDL without reordering the catalog entry fails CI
  (`packages/atif-duck/src/atif_duck/domain/catalog.py:73-76`).

## The vendored ATIF models, and the parity oracle behind the ported converters

Defined at: `packages/atif-converter/src/atif_converter/domain/claude_code_conversion.py:1015` (Claude Code) and `packages/atif-converter/src/atif_converter/domain/codex_conversion.py:1020` (Codex)

Production code builds on harbor 0.31.0's ATIF data classes (`harbor.models.trajectories`) and
`harbor.utils.trajectory_validator`, vendored in `packages/atif-converter/src/atif_converter/domain/atif/`; harbor itself is a dev
dependency. `packages/atif-converter/tests/test_vendored_atif.py` compares the copy to the installed harbor. The conversion is a port of harbor's
private converters, held to parity with harbor 0.31.0, and those private methods are reachable from the tests only, as the oracle
(`packages/atif-converter/tests/harbor_oracle.py:128`, `packages/atif-converter/tests/harbor_oracle.py:145`), frozen to goldens under `packages/atif-converter/tests/goldens/`.

| Downstream | Type | Edit on change | Citation |
| --- | --- | --- | --- |
| `test_dev_only_imports_guard.py`: `ast` guard: no `harbor`, `litellm` or `sqlglot` import in any `src/` | test | yes | `packages/atif-converter/tests/test_dev_only_imports_guard.py` |
| `test_vendored_atif.py`: vendored files equal upstream's; both models and validators agree on the goldens | test | yes | `packages/atif-converter/tests/test_vendored_atif.py` |
| `harbor_adapter.convert_session()` / `codex_adapter.convert_codex_session()`: the seams (converter in, validated dict out) | direct import | yes | `packages/atif-converter/src/atif_converter/infrastructure/harbor_adapter.py:167`, `packages/atif-converter/src/atif_converter/infrastructure/codex_adapter.py:75` |
| `FidelityGap` / `CodexFidelityGap`: the losses the port inherited on purpose, where fixing one is a decision to diverge from the oracle, and three Claude Code members for what neither converter reads (`model_call_records_unread` for a file, `call_started_records_unread` for a record type, `wire_tool_inputs_unread` for a second copy of a tool call's input) | indirect | yes | `packages/atif-converter/src/atif_converter/domain/fidelity.py:92`, `packages/atif-converter/src/atif_converter/domain/codex_fidelity.py:93` |
| `test_harbor_oracle.py`: live oracle equals frozen goldens; a harbor bump that changes conversion fails here first | test | yes | `packages/atif-converter/tests/test_harbor_oracle.py:67` |
| `test_parity_live.py`: newest N local sessions of each agent, both converters, every diverging path | test | yes | `packages/atif-converter/tests/test_parity_live.py:102` |
| `test_conformance_known_shapes.py`: holds `conformance/known_shapes.json` to the converter's record-type sets and predicates in both directions, so a new enum member, a changed convertible set, or a record that starts or stops being a session event fails here; it runs under `mise run check` because pytest's `testpaths` include `conformance/tests` | test | yes | `conformance/tests/test_conformance_known_shapes.py:51-67`, `pyproject.toml:506` |
| `atif_converter.domain.enrichment` / `codex_enrichment`: re-derive step identity by replicating the converter's normalization order | indirect | yes | `packages/atif-converter/src/atif_converter/domain/enrichment.py:27-31`, `packages/atif-converter/src/atif_converter/domain/codex_enrichment.py:232` |
| `EXIT_CODES["harbor_missing"] = 127`: retired, kept so the table never renumbers | config | no | `packages/atif-cli/src/atif_cli/errors.py:80` |
| `atif_cli.app.materialize`: stamps the vendored models' `UPSTREAM_VERSION` into every `meta.json` as `harbor_version` | direct import | likely | `packages/atif-cli/src/atif_cli/app.py:1169` and `packages/atif-cli/src/atif_cli/app.py:1222` |

## The materialized corpus artifact layout

Defined at: `packages/atif-corpus/src/atif_corpus/domain/layout.py:18-41`, specified by
`docs/CONTRACT.md:22-89`

atif-corpus writes it; atif-duck and atif-analytics each read it **independently**,
because the independence contract forbids them a shared reader. So the layout strings exist in
several places with no import edge between them. atif-duck's loader is the one reader of a
session's stored document; atif-analytics reads only a session's bounds and sidecars, and
atif-embed reads no file of the corpus.

| Downstream | Type | Edit on change | Citation |
| --- | --- | --- | --- |
| `atif_corpus.application.materialize`: the writer, routed through `CorpusLayout` | direct import | yes | `packages/atif-corpus/src/atif_corpus/application/materialize.py:137-146` and `packages/atif-corpus/src/atif_corpus/application/materialize.py:1669` |
| `atif_duck.infrastructure.registry`: builds globs under `corpus_root / "sessions"` and resolves each session's stored document | indirect | yes | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:609-619`, `packages/atif-duck/src/atif_duck/infrastructure/registry.py:386-416` |
| `atif_duck.infrastructure.lake`: the one loader, which reads each session's stored document and events sidecar by name | indirect | yes | `packages/atif-duck/src/atif_duck/infrastructure/lake.py:684-723` |
| `atif_analytics.infrastructure.corpus_reader`: re-declares the filename constants | indirect | yes | `packages/atif-analytics/src/atif_analytics/infrastructure/corpus_reader.py:78-82` and `packages/atif-analytics/src/atif_analytics/infrastructure/corpus_reader.py:170-190` |
| `atif_cli.app.convert`: writes `edges.jsonl` beside a `--trajectory-out` document on the one-shot path | indirect | likely | `packages/atif-cli/src/atif_cli/app.py:918-919` |
| `atif_cli.export`: finds a session's stored document, v2 before v1, and its source archive by name | indirect | yes | `packages/atif-cli/src/atif_cli/export.py` (`_stored_document`, `_events_from_archive`) |
| `atif_cli.app.status`: reads the watermark through the producer's public `read_watermark` | direct import | likely | `packages/atif-cli/src/atif_cli/app.py:1879` |
| `atif_cli.corpus` (`corpus slim`): reads each session's stored files by name to compress the plain ones and delete the parquet | indirect | yes | `packages/atif-cli/src/atif_cli/corpus.py:89-168` |
| `test_artifact_names_twin_pin.py`: holds the artifact names and the `.zst` suffix equal across atif-corpus, atif-duck, and atif-analytics | test | yes | `packages/atif-cli/tests/test_artifact_names_twin_pin.py:17-45` |
| `docs/CONTRACT.md:22-89`: the specification; the file declares itself orchestrator-owned and changeable only via itself | config | yes | `docs/CONTRACT.md:3` |
| `test_domain.py::TestCorpusLayout.test_contract_paths`: pins every contract string | test | yes | `packages/atif-corpus/tests/test_domain.py:417-430` |
| Independent fixture-corpus builders, one per consuming package | test | yes | `packages/atif-duck/tests/duck_fixtures.py:595`, `packages/atif-embed/tests/embed_fixtures.py:128`, `packages/atif-analytics/tests/analytics_fixtures.py:328` |

### Blast-radius notes

- **A renamed artifact is caught; a changed rule is not.** No import edge connects the readers, and
  one test compares their filename constants and the compressed suffix
  (`packages/atif-cli/tests/test_artifact_names_twin_pin.py:17-45`), so a name changed in one
  package fails there. What it does not compare is behavior: the `meta.json`-written-last torn-set
  rule is re-implemented in every reader, with one place per reader to edit if the completion marker
  ever moves (`packages/atif-duck/src/atif_duck/infrastructure/registry.py:539-544`,
  `packages/atif-analytics/src/atif_analytics/infrastructure/corpus_reader.py:20-22`).
- **`.staging` sits outside `sessions/` for a reader-visibility reason, not tidiness.** DuckDB's
  `read_json` glob matches dot-dirs, so moving staging under `sessions/` exposes half-written session
  dirs to every reader and to the source-removal walk
  (`packages/atif-corpus/src/atif_corpus/domain/layout.py:96-105`).
- **`LossReport.to_json()`'s keys are wire contract, not an internal shape.** atif-duck reads them
  back through `_LOSS_REPORT_COLUMNS`, so renaming a key breaks the `loss_reports` view with no type
  error anywhere (`packages/atif-converter/src/atif_converter/domain/fidelity.py:221-245`,
  `packages/atif-duck/src/atif_duck/infrastructure/registry.py:265`).

## The domain Protocols

Defined at: `packages/atif-corpus/src/atif_corpus/domain/ports.py:115` (`ConverterPort`),
`packages/atif-embed/src/atif_embed/domain/ports.py:38`,
`packages/atif-embed/src/atif_embed/domain/ports.py:88`,
`packages/atif-embed/src/atif_embed/domain/ports.py:112` (`EmbeddingProvider`,
`VectorStorePort`, `TextRowsPort`), `packages/atif-models/src/atif_models/domain/ports.py:185`
(`LlmStructuredProvider`)

The Protocols all sit under `domain/`, all satisfied structurally: there is no `abstractmethod` and no
DI container in this workspace. Some of them exist because an import-linter contract forbids the direct
dependency: `ConverterPort` (atif-corpus may not import atif-converter) and `TextRowsPort` (atif-embed
may not import atif-duck). The others are ordinary seams: atif-analytics is permitted to import
atif-models, and the atif-embed adapters live in the same package as their ports.

**Nearly every adapter satisfies its Protocol without importing it.** The exceptions take a
Protocol-typed argument themselves: `LakeTextRows` imports `TextRowsPort` to type the fallback reader
it wraps (`packages/atif-embed/src/atif_embed/infrastructure/lake_text_rows.py:52`), and the
analytics corpus reader imports `SessionSource` to type `CorpusReader`'s source
(`packages/atif-analytics/src/atif_analytics/infrastructure/corpus_reader.py:73`). Each row below
marked `indirect` names a class whose only textual reference to the Protocol is a docstring, so no
import-graph query reaches it.

| Downstream | Type | Edit on change | Citation |
| --- | --- | --- | --- |
| `LlmStructuredProvider` ← the atif-analytics use-case modules, every one importing it under `if TYPE_CHECKING:` | direct import | yes | `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:39-43`, `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:73`, `packages/atif-analytics/src/atif_analytics/application/use_cases/conflicts.py:85`, `packages/atif-analytics/src/atif_analytics/application/use_cases/friction.py:83`, `packages/atif-analytics/src/atif_analytics/application/use_cases/perceived.py:96`, `packages/atif-analytics/src/atif_analytics/application/use_cases/narrate.py:230`, `packages/atif-analytics/src/atif_analytics/application/use_cases/review.py:174` |
| `build_structured_provider`: builds the one adapter for the spec and returns it typed as the port, so it's where ty and pyright check the adapter against it | direct import | yes | `packages/atif-models/src/atif_models/infrastructure/providers.py:16` and `packages/atif-models/src/atif_models/infrastructure/providers.py:20-35` |
| `PydanticAiStructuredProvider`: the one real adapter, which serves the four hosts over five routes; it imports `CallUsage` / `DomainError` / `ProviderMisconfigured` / `ProviderUnavailable` / `RefusalError` / `SchemaT` / `UsageAccumulator` from the port module and NOT the Protocol | indirect | yes | `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:134-143` and `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1131` |
| `test_models_ports.py`: binds `PydanticAiStructuredProvider` to the port on each host by annotation, `isinstance`, and a member sweep, and checks that a class with no `usage` is not the port | test | yes | `packages/atif-models/tests/test_models_ports.py:34-45`, `packages/atif-models/tests/test_models_ports.py:55` |
| `FakeProvider`: the deterministic double, named in prose only | test | yes | `packages/atif-analytics/tests/analytics_fixtures.py:488` |
| `ConverterPort` ← `materialize` use case, in several signature positions | direct import | yes | `packages/atif-corpus/src/atif_corpus/application/materialize.py:647`, `packages/atif-corpus/src/atif_corpus/application/materialize.py:926`, `packages/atif-corpus/src/atif_corpus/application/materialize.py:1553` |
| `RealConverter`: the production adapter; imports `ConversionOutput` and three other types from the port module, never `ConverterPort`, which it names only in docstrings | indirect | yes | `packages/atif-cli/src/atif_cli/converter_adapter.py:99-104` and `packages/atif-cli/src/atif_cli/converter_adapter.py:156-157` |
| `FakeConverter`: shipped in `src/` rather than `tests/`; same shape, same non-import | indirect | yes | `packages/atif-corpus/src/atif_corpus/infrastructure/fake_converter.py:21` and `packages/atif-corpus/src/atif_corpus/infrastructure/fake_converter.py:76` |
| `ConversionOutput`: the frozen dataclass that DOES cross the boundary as an import | direct import | yes | `packages/atif-corpus/src/atif_corpus/domain/ports.py:65-66` |
| `EmbeddingProvider` / `VectorStorePort` / `TextRowsPort` ← the one embed use case, under `if TYPE_CHECKING:` | direct import | yes | `packages/atif-embed/src/atif_embed/application/embed.py:38`, `packages/atif-embed/src/atif_embed/application/embed.py:49-50`, `packages/atif-embed/src/atif_embed/application/embed.py:68-70` |
| The production adapters (three embedding adapters, the Lance store, and the corpus text-rows reader), none importing its Protocol | indirect | yes | `packages/atif-embed/src/atif_embed/infrastructure/cohere_bedrock.py:285`, `packages/atif-embed/src/atif_embed/infrastructure/gemma_local.py:432`, `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:604`, `packages/atif-embed/src/atif_embed/infrastructure/lance_store.py:598`, `packages/atif-embed/src/atif_embed/infrastructure/corpus_text_rows.py:46` |
| `test_converter_adapter.py`: imports `ConverterPort` and binds `RealConverter` to it by annotation; `test_embed_ports.py` and `test_models_ports.py` do the same for the embed and model ports | test | yes | `packages/atif-cli/tests/test_converter_adapter.py:24` and `packages/atif-cli/tests/test_converter_adapter.py:133`, `packages/atif-embed/tests/test_embed_ports.py:35-40` |
| `[tool.coverage.report] exclude_also`: a bare `...` line is excluded because a Protocol body is a signature | config | no | `pyproject.toml:681-684` |

### Blast-radius notes

- **Adding a method to a Protocol breaks implementations that name it nowhere.** Because the adapters
  don't import their Protocols, the mechanical signal is a `pyright`/`ty` error where an implementation
  is bound to a port type: a port-typed parameter, or an annotated name in a binding test. For
  `RealConverter` that call site is the `materialize` command in `atif_cli.app`, a different module
  from the class and a different package from the Protocol (`packages/atif-cli/src/atif_cli/app.py:1217`,
  `packages/atif-corpus/src/atif_corpus/application/materialize.py:1553`). `FakeConverter` lives in
  `src/`, so a missed update fails the type gate rather than only a test
  (`packages/atif-corpus/src/atif_corpus/infrastructure/fake_converter.py:5-8`). For
  `LlmStructuredProvider` the call site is the factory's return statement
  (`packages/atif-models/src/atif_models/infrastructure/providers.py:35`), and a
  test double that lacks a member fails the `isinstance` check in the binding test
  (`packages/atif-models/tests/test_models_ports.py:55`).
- **`ConverterPort` deliberately permits any exception to cross it.** The docstring states that
  implementations may raise anything and the materialize use case records the failure against the
  session and continues, because one broken transcript must never abort a corpus sync. Tightening
  this into a typed-error contract changes materialize's control flow, not only a signature
  (`packages/atif-corpus/src/atif_corpus/domain/ports.py:118-121`).
- **`EmbeddingProvider.embed_documents` returns one slot per input, `None` for a failure, rather than
  raising.** That is what bounds loss: a terminally failing batch must not discard sibling batches
  whose embeddings were already billed
  (`packages/atif-embed/src/atif_embed/domain/ports.py:51-58`). The vendor API adapter raises
  for the failures no sibling batch can survive: a rejected key or model raises the terminal
  `EmbeddingProviderMisconfigured`, and so does a call that ends with three or more texts
  refused one at a time, no request answered, and none lost to a transient failure or a
  used-up quota. An exhausted quota, or nine answers in a row with another number of vectors
  than texts, raises `EmbeddingProviderUnavailable` once no vector came back
  (`packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:1087-1105`).

## The import-linter contracts

Defined at: `pyproject.toml:582-643`

The `layers` contracts, the `independence` contract over converter / corpus / duck / models / embed,
and the `forbidden` contract pinning atif-analytics to atif-models alone. These are the reason several of the
surfaces above exist as duplicated strings and Protocols instead of imports.

| Downstream | Type | Edit on change | Citation |
| --- | --- | --- | --- |
| `mise run lint:imports`: `uv run lint-imports`, an entry in `[tasks.check].depends` | config | yes | `mise.toml:175` and `mise.toml:254` |
| `root_packages`: every import package must be listed, or a new member goes unchecked | config | yes | `pyproject.toml:583` |
| `atif_cli`: the composition root, absent from `independence.modules` and listed in `forbidden_modules`; it declares its siblings and NOT atif-models, so the comment granting it that permission describes an unused allowance | indirect | likely | `pyproject.toml:637`, `pyproject.toml:643`, `packages/atif-cli/pyproject.toml:32-36` |
| `ConverterPort`: exists because atif-corpus may not import atif-converter | indirect | yes | `packages/atif-corpus/src/atif_corpus/domain/ports.py:5-9` |
| `TextRowsPort`: exists because atif-embed may not import atif-duck | indirect | yes | `packages/atif-embed/src/atif_embed/domain/ports.py:12-16` |
| The `embedding_guard` twins: one rule, copied into atif-duck and atif-embed | direct import | yes | `packages/atif-duck/src/atif_duck/domain/embedding_guard.py:56` and `packages/atif-embed/src/atif_embed/domain/embedding_guard.py:43` |
| `test_guard_twin_pin.py`: reads the atif-duck copy as SOURCE TEXT via `ast`, never importing it | test | yes | `packages/atif-embed/tests/test_guard_twin_pin.py:48` and `packages/atif-embed/tests/test_guard_twin_pin.py:62-79` |
| The independent corpus readers: atif-duck's registry and loader, and atif-analytics' reader of a session's bounds and sidecars | indirect | yes | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:500`, `packages/atif-duck/src/atif_duck/infrastructure/lake.py:756`, `packages/atif-analytics/src/atif_analytics/infrastructure/corpus_reader.py:177` |
| `[tool.coverage.run] source`: the same import packages, named rather than pathed | config | likely | `pyproject.toml:657-665` |

### Blast-radius notes

- **A new cross-package import fails the `lint:imports` gate and nothing else.** `lint:imports` runs
  `uv run lint-imports`, and its `sources` list names `packages/*/src/**/*.py`, the root
  `pyproject.toml`, and the member manifests (`mise.toml:174-175`). The type checkers and the test
  suite stay green, so the contract violation surfaces only when `mise run check` reaches that gate.
- **atif-duck declares no `layers` contract.** It has `domain/` and `infrastructure/` and no
  `application/`, so its layer direction is convention rather than enforcement; only the
  `independence` contract constrains it (`pyproject.toml:637`).
- **Working around the contract by copying a rule is a sanctioned move that carries its own gate.** The
  `embedding_guard` twins are the worked example: copies of one pure rule and one operator hint,
  compared through an AST read of the other package's source because importing it would break the
  contract (`packages/atif-embed/tests/test_guard_twin_pin.py:3-14`).

## The lake's table shapes

Defined at: `packages/atif-duck/src/atif_duck/domain/lake.py:235` (`LAKE_TABLES`), specified by `docs/CONTRACT.md:456-466`

Every corpus is queried through one DuckLake, and its nine tables are not declared by hand. Five
are the ATIF v2 spine: `sessions`, `trajectories`, `steps` and `actions` take their columns from
the DDL generated out of upstream's vendored warehouse projection, and `extensions` is this
project's own. The other four (session events, edges, loss reports and session metadata) are each
a raw reader's shape. Every table has `corpus`, `agent`, and `session_id` in front. So an edit
that looks local to a raw reader, or a new copy of upstream's file, changes what the lake must
hold.

| Downstream | Type | Edit on change | Citation |
| --- | --- | --- | --- |
| `lake_schema_digest` and `expected_lake_info`: the identity the lake records; a lake that recorded another one is stale, the next `materialize` rebuilds it, and `query` stages each session from its stored document meanwhile | direct import | yes | `packages/atif-duck/src/atif_duck/domain/lake.py:388-409` |
| `test_lake.py`: pins `LAKE_SCHEMA_VERSION` and the digest together, so any change to a shape the lake derives from fails until someone decides whether it needs a version bump and re-pins | test | yes | `packages/atif-duck/tests/test_lake.py:180` |
| `DuckLakeSessionSink`, `rebuild_lake`, `verify_lake`, `compact_lake`: the writer and its maintenance, all built from `LAKE_TABLES` | direct import | yes | `packages/atif-duck/src/atif_duck/infrastructure/lake.py:1295`, `packages/atif-duck/src/atif_duck/infrastructure/lake.py:1641` |
| `atif_cli.lake` and `atif_cli.corpus`: the `lake` and `corpus slim` commands, importing the lake module inside their command bodies | direct import | likely | `packages/atif-cli/src/atif_cli/lake.py:498`, `packages/atif-cli/src/atif_cli/corpus.py:261` |
| `atif_cli.app`: attaches the lake for every reading command and wires the sink into `materialize` | direct import | likely | `packages/atif-cli/src/atif_cli/app.py:2630-2631`, `packages/atif-cli/src/atif_cli/app.py:1202` |
| `atif_cli.lake_sessions` and `atif_cli.embed_lake`: the adapters that let `analyze` and `embed` read sessions and steps from the lake | direct import | likely | `packages/atif-cli/src/atif_cli/lake_sessions.py:65`, `packages/atif-cli/src/atif_cli/embed_lake.py:73` |
| The conformance tool's engine leg: loads fixtures into a temporary lake and verifies it | direct import | likely | `conformance/atif_conformance/engine/lake.py:34-57` |

### Blast-radius notes

- **A stale lake is slow, not wrong.** Readers fall back to staging each session from its stored document after one
  warning, so a shape change that ships without a rebuild shows up as a slow `query` and, on a large
  corpus, an out-of-memory scan. The remedy is `atif-sql lake rebuild`.
- **Row order and file layout are part of the digest.** The step-level tables are inserted on one
  thread and written in small row groups, and both choices are in the recorded identity, so changing
  either rebuilds every lake (`packages/atif-duck/tests/test_lake.py:204`).

## `EXIT_CODES`: the CLI wire contract

Defined at: `packages/atif-cli/src/atif_cli/errors.py:30-84`

Its keys map to the distinct codes 0, 2, 64, 65, 70, 77, 78, and 127. This is the contract an agent
driving the CLI reads, so the dict is the surface, not the individual numbers, and not the messages.

| Downstream | Type | Edit on change | Citation |
| --- | --- | --- | --- |
| `atif_cli.app`: the module-scope import; the dict is on the lean path | direct import | yes | `packages/atif-cli/src/atif_cli/app.py:90` |
| `atif_cli.app.convert`: exits `invalid_input`, `empty_session`, `runtime_error`, `validation_error` | direct import | yes | `packages/atif-cli/src/atif_cli/app.py:905-927` |
| `atif_cli.app.query`: `parse_error`, raised after the classified envelope is emitted | direct import | yes | `packages/atif-cli/src/atif_cli/app.py:2347-2358` |
| `atif_cli.app.embed`: `invalid_input` plus a `EXIT_CODES[kind]` dispatch over the classifier's verdict | direct import | yes | `packages/atif-cli/src/atif_cli/app.py:3480-3532` |
| `atif_cli.app.search`: `no_embeddings`, the exit that tells an operator to run `embed` | direct import | yes | `packages/atif-cli/src/atif_cli/app.py:4017-4044` |
| `atif_cli.app.examples`: `invalid_input` on an unknown `--category` / `--requires` value | direct import | yes | `packages/atif-cli/src/atif_cli/app.py:4295-4305` |
| `atif_cli.read`: `invalid_input`, and `session_not_found`, `ambiguous_session`, and `step_not_found` through one `EXIT_CODES[kind]` lookup | direct import | yes | `packages/atif-cli/src/atif_cli/read.py:72`, `packages/atif-cli/src/atif_cli/read.py:661`, `packages/atif-cli/src/atif_cli/read.py:688-714` |
| `atif_cli.find`, `atif_cli.sessions`, `atif_cli.describe`: `invalid_input` for a flag value, the session lookup kinds in `find --session`, `catalog_error` for an unknown view | direct import | yes | `packages/atif-cli/src/atif_cli/find.py:496-502`, `packages/atif-cli/src/atif_cli/find.py:543`, `packages/atif-cli/src/atif_cli/sessions.py:103`, `packages/atif-cli/src/atif_cli/describe.py:59` |
| `atif_cli.lake`, `atif_cli.corpus`: `lake_unavailable` and `lake_mismatch`, plus `runtime_error` when a file could not be compressed | direct import | yes | `packages/atif-cli/src/atif_cli/lake.py:75`, `packages/atif-cli/src/atif_cli/lake.py:468`, `packages/atif-cli/src/atif_cli/corpus.py:443-449` |
| `atif_cli.app.registered_connection`: the connection `read`, `find`, `sessions`, and `describe` share, which exits `root_refused`, `invalid_input`, and `lake_unavailable` on their behalf, and `sessions_refused` when the session a command named is stored and can't be read without the lake | direct import | yes | `packages/atif-cli/src/atif_cli/app.py:2780-2927` |
| `atif_cli.duck_errors`: classifies `duckdb.Error` into parse / catalog / runtime plus `embedding_mismatch` | direct import | yes | `packages/atif-cli/src/atif_cli/duck_errors.py:31` and `packages/atif-cli/src/atif_cli/duck_errors.py:52-129` |
| `atif_cli.cron`: the `install` / `status` companion to the cron lanes, which exits `invalid_input` when it can't find the refresh script; the lane itself, `scripts/atif-sql-refresh.sh`, suppresses retries on code 78 | direct import | likely | `packages/atif-cli/src/atif_cli/cron.py:38` and `packages/atif-cli/src/atif_cli/cron.py:490`, `scripts/atif-sql-refresh.sh:887` |
| `ClassifiedError.to_payload()`: the JSON error envelope on non-TTY stderr | indirect | likely | `packages/atif-cli/src/atif_cli/errors.py:120-128` |
| `test_app.py`: asserts against the dict, never against a literal, except where the number itself is the claim | test | yes | `packages/atif-cli/tests/test_app.py:42` and `packages/atif-cli/tests/test_app.py:1659` |
| `test_cron.py`, `test_integration.py`, `test_vss_commands.py`: more suites keyed off the dict | test | yes | `packages/atif-cli/tests/test_cron.py:45`, `packages/atif-cli/tests/test_integration.py:147`, `packages/atif-cli/tests/test_vss_commands.py:31` |
| `docs/CONTRACT.md:574-724` §CLI: the documented command surface these codes are raised from | config | likely | `docs/CONTRACT.md:574-724` |

### Blast-radius notes

- **Several keys share a code on purpose.** `empty_session` and `no_embeddings` both exit 2;
  `invalid_input`, `parse_error`, and `ambiguous_session` exit 64; `catalog_error`,
  `validation_error`, `embedding_mismatch`, `lake_mismatch`, `session_not_found`, and
  `step_not_found` exit 65; `runtime_error` and `sandbox_refused` exit 70; four keys exit 78.
  Renaming a key is safe for callers reading numbers and breaks every internal `EXIT_CODES["..."]`
  lookup, which is the opposite of the usual polarity (`packages/atif-cli/src/atif_cli/errors.py:30-84`).
- **Exit 78 is the only code with retry semantics attached.** `terminal_state` means an operator must
  act, so an unattended lane suppresses retries on it rather than burning identical ticks; a test pins
  both the mapping and the literal 78 (`packages/atif-cli/src/atif_cli/errors.py:51-53`,
  `packages/atif-cli/tests/test_app.py:1659`).
- **A code outside the dict is the failure mode this surface exists to prevent.** An unhandled
  traceback exits 1, which appears nowhere in `EXIT_CODES`, and tests assert that a store mismatch
  still classifies instead of exiting 1, both at registration and when a lazily bound Lance scan
  trips mid-stream (`packages/atif-cli/src/atif_cli/duck_errors.py:16-20`,
  `packages/atif-cli/tests/test_app.py:1561` and `packages/atif-cli/tests/test_app.py:1948`).

## The published `atif-sql` distribution

Defined at: `pyproject.toml:16-17`

One distribution carries every capability, as a single wheel bundling every module tree. The
packages under `packages/*` are development members and not install targets, so their manifests
are dev wiring: what each may import, where its tests live, and how uv installs it editable.
Nothing resolves a member from an index. The published name and the entry module diverge on
purpose: the distribution is `atif-sql`, the console script's module is `atif_cli`.

| Downstream | Type | Edit on change | Citation |
| --- | --- | --- | --- |
| `[project.dependencies]`: the union of every member's third-party requirements, and the ONLY thing an installer sees. One line of it, `pydantic-ai-slim[anthropic,google,openai]`, brings the OpenAI, Anthropic, and Google client libraries that the model hosts and the `openai` and `google` embedding providers call through | config | yes | `pyproject.toml:41-57` |
| `[project.optional-dependencies]`: the `local` extra (ONNX Runtime and the other libraries EmbeddingGemma 2 runs on) and the `cohere` extra (the Cohere SDK the `cohere-api` embedding provider calls through), held equal to the members' extras by the same test | config | yes | `pyproject.toml:63-72` |
| `[tool.hatch.build.targets.wheel] packages`: the module trees the wheel carries; an omission ships a wheel missing a module | config | yes | `pyproject.toml:102-111` |
| `test_distribution.py`: asserts the union, the absence of any `atif-*` requirement, the module list with its `py.typed` markers, and that every sdist pattern is anchored at the root | test | yes | `packages/atif-cli/tests/test_distribution.py:3-25` |
| Dev pins in the CLI and analytics manifests, resolved locally through `[tool.uv.sources]` and never published | config | likely | `packages/atif-cli/pyproject.toml:32-36`, `packages/atif-analytics/pyproject.toml:23` |
| `[tool.commitizen] version_files`: glob:regex entries rewriting the published version, every member manifest, and the dev pin blocks | config | yes | `pyproject.toml:566-571` |
| `[tool.commitizen] version`: the single source of truth, because `version_provider` defaults to reading it | config | yes | `pyproject.toml:523-526` |
| `cz bump --check-consistency` in `release.yml`: fails when the current version is absent from any listed file | config | yes | `.github/workflows/release.yml:222` |
| `pre_bump_hooks`: `uv lock` then `git add uv.lock`, so the re-resolved lockfile lands in the bump commit | config | yes | `pyproject.toml:548-551` |
| `uv lock --check`: enforced as a lefthook pre-commit step and as a CI step | config | likely | `mise.toml:96`, `lefthook.yml:95`, `.github/workflows/check.yml:57` |
| The console script `atif-sql = "atif_cli.app:main"` | config | likely | `pyproject.toml:75` |
| `tag_format = "v$version"`: `publish.yml` strips the leading `v`, and `release.yml`'s `gh release create --verify-tag` fails if the formats diverge | config | likely | `pyproject.toml:531` |

### Blast-radius notes

- **The pin entries are per-file rather than globbed because `--check-consistency` requires a hit in
  every matched file**, and most members carry no dev pin at all. Adding a
  member-to-member dependency therefore needs a new `version_files` entry in the same change, or the
  next bump leaves that pin stale with nothing failing (`pyproject.toml:552-571`).
- **A third-party dependency added to a member is not added to the wheel.** hatchling reads the root's
  `[project.dependencies]` verbatim, so a member that imports something the root does not require
  produces a wheel that installs cleanly and raises `ModuleNotFoundError` at run time. The union
  assertion in `test_distribution.py` is what turns that into a failing gate
  (`packages/atif-cli/tests/test_distribution.py:95`).
- **`major_version_zero = true`, so a breaking change moves the minor version.** Reaching 1.0.0 is a
  decision, not a side effect of a `!` in a commit subject (`pyproject.toml:532-534`).

## The lean import path of `atif_cli.app`

Defined at: `packages/atif-cli/src/atif_cli/app.py:66-69`

A bare `import atif_cli.app` must not pull duckdb, harbor, boto3, or polars. The fast
path (`schema`, `examples`, `--help`, `--version`) needs none of them, and each costs hundreds of
milliseconds. Every heavy import is deferred into the command body that uses
it.

| Downstream | Type | Edit on change | Citation |
| --- | --- | --- | --- |
| `test_lean_import.py`: a forbidden list checked in a FRESH interpreter via `subprocess` | test | yes | `packages/atif-cli/tests/test_lean_import.py:31-66` and `packages/atif-cli/tests/test_lean_import.py:69-83` |
| ruff `PLC0415` (import-outside-top-level) ignored workspace-wide, 182 measured sites | config | yes | `pyproject.toml:239` |
| `atif_cli.errors`: kept `atif_*`-free and duckdb-free so it stays on the lean path | direct import | yes | `packages/atif-cli/src/atif_cli/errors.py:19-21` |
| `atif_cli.duck_errors`: the concrete `duckdb.Error` classifier, split out for exactly that reason | direct import | yes | `packages/atif-cli/src/atif_cli/duck_errors.py:31` and `packages/atif-cli/src/atif_cli/duck_errors.py:52` |
| `atif_duck.domain.examples`: a pure domain module with no duckdb import, safe on the lean path | direct import | yes | `packages/atif-duck/src/atif_duck/domain/examples.py:31-32` |
| Deferred imports inside the bodies of the nine commands `atif_cli.app` defines (`convert`, `materialize`, `status`, `query`, `analyze`, `embed`, `search`, `examples`, `schema`) | runtime dispatch | likely | `packages/atif-cli/src/atif_cli/app.py:885`, `packages/atif-cli/src/atif_cli/app.py:2387`, `packages/atif-cli/src/atif_cli/app.py:4378` |
| `atif_cli.corpus`, `cron`, `describe`, `export`, `find`, `guide`, `ingest`, `lake`, `read`, `scope`, `search_text`, and `sessions`: each imported at module scope, so each must itself stay lean and defer its own heavy imports into its command bodies | direct import | yes | `packages/atif-cli/src/atif_cli/app.py:87-108` |
| `if TYPE_CHECKING:` blocks: the only way to name a heavy type in an annotation on this path | direct import | likely | `packages/atif-cli/src/atif_cli/app.py:110` |

### Blast-radius notes

- **This is the one surface where moving an import to the top of the file (the normal, lint-preferred
  shape) fails a test.** The deferred import IS the contract, which is why `PLC0415` is one of the
  workspace-wide ruff ignores and carries its measured site count inline (`pyproject.toml:239`).
- **The forbidden list names `atif_duck.infrastructure` but not `atif_duck.domain`.** That split is
  what lets `schema` and `examples` answer from the static catalog at module-import cost while `query`
  pays for duckdb only when it runs (`packages/atif-cli/tests/test_lean_import.py:38`).
- **A command added in its own module joins the lean path the moment `app.py` registers it.** The
  seven commands registered by call are imported when `atif_cli.app` is, so a `duckdb` import at the
  top of one of their modules fails the same test a top-level import in `app.py` would.
- **A new `atif_*` package imported at `app.py` module scope needs a forbidden-list entry too.** The
  test enumerates modules, so a member absent from `_FORBIDDEN_EAGER_IMPORTS` can regress the fast path
  without failing anything (`packages/atif-cli/tests/test_lean_import.py:31-66`).

## Other notable surfaces

- **`DEFAULT_PRICING`** (`packages/atif-duck/src/atif_duck/domain/catalog.py:1014`): models with
  published list rates. A model absent here lands in `cost_estimate`'s `unpriced_steps` rather than
  being dropped (`<synthetic>`, which names no model call, is in neither count), and tests pin the table: an exact oracle
  (`packages/atif-duck/tests/test_duck_views.py:596`), a corpus-coverage gate
  (`packages/atif-duck/tests/test_duck_views.py:670`), and a comparison with the converter's
  price table (`packages/atif-cli/tests/test_price_tables_agree.py:68` and
  `packages/atif-cli/tests/test_price_tables_agree.py:80`), which fails when that
  table holds a bare Claude id this one lacks, other than the one the test names with its reason,
  or the two disagree on a base rate.
- **The model registry** (`packages/atif-models/src/atif_models/domain/registry.py:388`, `:391`, and
  `:455`): `MODELS` holds each model's facts by name, `HOST_MODEL_IDS` the id each host takes
  for it, and `SIZE_ALIASES` the `(family, size)` entries, which `resolve()` at
  `packages/atif-models/src/atif_models/domain/registry.py:540` turns into a `ModelSpec` on a host;
  `resolve_model()` at `packages/atif-models/src/atif_models/domain/registry.py:510` does the same
  for a model asked for by name or as `host:name`. `ModelSpec` reaches every
  atif-analytics pipeline, narrate and review included, through the shared provider builder
  (`packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:47-85`), and more
  of it than the model id is live: `chars_per_token` turns each `--dry-run` prompt length into
  tokens (`packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:353-355`),
  and the long-context fields price the post-run usage
  (`packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:154-160`).
  `spec.host` and `spec.model_id` appear in every pipeline's `--dry-run` plan
  (`packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:379-380`) and in the
  provider log line, but no output parquet column records either, so a re-alias or a host change
  moves which model writes the next rows and nothing in the rows shows it. A new family needs a
  `Family` member, model cards, host ids, and aliases in the registry, an entry in
  `HOST_DEFAULT_FAMILY` when it comes with a host of its own
  (`packages/atif-models/src/atif_models/domain/registry.py:73-78`), and a branch in two
  functions of the adapter, `build_model` and `request_settings`, each of which sends a family
  that is neither `openai` nor `anthropic` down the Gemini route
  (`packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:943-947` and
  `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:371-379`).
- **`RECOVERY_HINT`** (`packages/atif-embed/src/atif_embed/domain/embedding_guard.py:31` and its
  atif-duck twin): one operator instruction, pinned by assertions including one that forbids naming a
  home directory and one that forbids inlining the path at the raise site
  (`packages/atif-embed/tests/test_guard_twin_pin.py:92-107`).
- **The `# noqa: S608` sites**: `S608` is enforced, and each suppression carries its
  static-catalog reason inline; some of them are in the examples generator, where the interpolated
  name comes from the catalog rather than from user input
  (`packages/atif-duck/src/atif_duck/domain/examples.py:277`,
  `packages/atif-duck/src/atif_duck/domain/examples.py:294`, `pyproject.toml:224-227`).
- **Watermark and quiescence** (`packages/atif-corpus/src/atif_corpus/domain/watermark.py:57`): the
  freshness rule that decides what `materialize` re-converts, surfaced to `status` through the
  producer's public `read_watermark` (`packages/atif-cli/src/atif_cli/app.py:1888`) rather than a
  private reader.

## See also

- [contract map](contract-map.md)
- [module map](../architecture/module-map.md)
- [processes](../behavior/processes.md)
- [business logic](business-logic.md)
- [tech debt](tech-debt.md)

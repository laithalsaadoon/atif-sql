# atif-sql: operating manual

ATIF-native analytics over agent trajectories from Claude Code
(`~/.claude/projects/**/*.jsonl`) and Codex CLI
(`~/.codex/sessions/**/rollout-*.jsonl`, or `rollout-*.jsonl.zst` for a rollout
Codex stored zstd-compressed).
Instead of SQL views over raw JSONL, this stack converts sessions to ATIF
(Harbor's Agent Trajectory Interchange Format), materializes a corpus of ATIF
documents, and layers DuckDB views on top. One corpus holds one agent, and
`sessions.agent` names it. The lake those views read is an ATIF v2 lake: its
base tables are the four of ATIF's warehouse projection, and it also takes
ATIF documents that another tool wrote (`atif-sql ingest`). The converter
writes ATIF v2: each session is stored as one ATIF v2 trajectories document,
which the official `atif` SDK consolidates from the events the converter maps
the raw records to, and every reader loads it through the same SDK.

## Workspace layout

uv WORKSPACE (the root is the one published `atif-sql` distribution, whose
wheel bundles every member; members under `packages/*`):

- `packages/atif-converter`: converts Claude Code and Codex transcripts to
  ATIF v2. `domain.v2` maps each raw record to the events of an ATIF v2 events
  document (`claude_code` and `codex`, pure functions, each with a table of
  raw field to v2 field in its docstring), the use cases
  `application.emit_claude_code.emit_claude_code_v2` and
  `application.emit_codex.emit_codex_v2` read a session once and hand the
  events to the SDK, and `infrastructure.atif_sdk` is the one module that
  calls the SDK: it consolidates the events into the trajectories document,
  types the calls the SDK's table leaves untyped
  (`domain.v2.canonical_gap`, a twin of atif-duck's table), validates the
  result and writes ATIF v1 from it on request. `application.atif_adapters`
  registers the two converters as adapters of the SDK (`atif convert --from
  atif-sql-claude-code`), and what they write is the document the corpus
  stores. What ATIF v2 has no typed
  field for goes under `extensions["io.github.laithalsaadoon.atif-sql"]` on
  the object it describes. The ATIF v1 conversion the package began as
  (ported from harbor's converters, on the ATIF models vendored in
  `atif_converter.domain.atif`) is still there and still tested against
  harbor; materialize no longer runs it. The package owns the fidelity policy
  per agent (the known Claude Code
  gaps in `atif_converter.domain.fidelity`, the Codex ones in
  `atif_converter.domain.codex_fidelity`, whose values are namespaced
  `codex_*` so one `gaps_observed` array carries both). `domain.agents`
  holds the `AgentSource` enum, whose VALUES are the wire contract for the
  `--agent` flag, harbor's `Trajectory.agent.name`, and `meta.agent`.
  `domain.pricing` prices each step (`total_cost_usd`, Codex `cost_usd`) from
  the vendored `domain/model_prices.json` with litellm's arithmetic; a model
  it can't price is NULL. Layered: `application` > `infrastructure` > `domain`.
- `packages/atif-corpus`: corpus materialization, covering discovery, watermarks,
  quiescence, atomic artifact writes (the bulk JSON artifacts zstd-compressed),
  in-place compression of an old-layout session for `corpus slim`, the
  `ArtifactProducer` port that lets a composition root add per-session files
  to the same atomic swap (atif-cli wires none), and the `SessionSink` port that hands
  every published session to a store kept beside the corpus (atif-duck's
  DuckLake writer). What a conversion hands over (`domain.ports.ConversionOutput`)
  is the session's ATIF v2 trajectories document as bytes, which the writer
  stores as they are, and the rule id of each warning the ATIF validator had
  for it, which the writer counts into `meta.json` (`atif_findings`).
  Per-agent discovery lives in
  `domain.source_layout` (`transcript_depth` 1 for Claude Code, 3 for
  Codex's `<YYYY>/<MM>/<DD>` nesting), and `domain.agents` is an AST-pinned
  twin of the converter's enum, because the two packages may not import each
  other. `domain.session_id` is the boundary a transcript's id must pass
  before it becomes a corpus path (rejected ids are reported, never
  written); atif-duck carries the twin. `application.ingest` is the writer
  behind `atif-sql ingest`: it stores a session that arrived as an ATIF v2
  document (`trajectory.atif.jsonl.zst` and `meta.json`, swapped in as one
  directory) and stamps `meta.agent` as `atif`, which is what makes
  materialize refuse a pass aimed at that corpus. Layered: `application` >
  `infrastructure` > `domain`.
- `packages/atif-duck`: DuckDB views + macros over the materialized corpus:
  core views and macros plus the analytics views and macros, all declared in
  a static drift-tested catalog. Who wrote a user
  step is decided ONCE, in `domain.authorship` (a prefix rule table rendered
  into the `step_author` macro, then the marks the converter keeps from a
  Claude Code user record, `steps.origin` and `steps.is_meta`, which overrule
  a text that reads as a person's; both feed the `user_steps` / `human_turns` /
  `session_outcomes` views); atif-analytics carries an AST-pinned twin of the
  tables, and every reader treats only `author = 'human'` as the user
  speaking. Also the one loader every read path stages a session through
  (`infrastructure.lake._stage_session`: the stored document becomes spine
  rows, and `ColumnarArtifactProducer` types the session's
  `session_events.jsonl` beside them), and the registry, which binds the
  staged rows: lazily for the lake's loader, and loaded into TEMP tables for
  a connection that reads no lake. And the
  DuckLake every corpus is queried through (`domain.lake` declares the tables,
  `infrastructure.lake` writes, reads, verifies and compacts it; see
  "Storage" below), with the text index `search` ranks: `domain.text_index`
  declares what a passage is (pure and property-tested) and the statements
  that cut passages from the lake's rows, `infrastructure.text_index` builds
  the Lance dataset and keeps it current, and `infrastructure.text_search`
  registers the `search_text` macro over it. `domain.fusion` is the rule that
  fuses that ranking with the cosine one (pure and property-tested, with its
  constants and what they cost in one place), and
  `infrastructure.hybrid_search` registers `hybrid_search`, the same rule as
  SQL over `search_text` and `message_embeddings`. The ATIF v2 side is eight
  modules. `domain.atif_v2` holds upstream's `warehouse.sql` byte for byte
  and the DuckDB DDL generated from it; `domain.spine` turns that into the
  five spine tables and their column types as trees; `domain.spine_rows`
  builds a session's rows from v2 records and sets aside every key no table
  has a column for; `domain.compat` is the four relations every view reads,
  as `SELECT`s over the spine; `domain.atif_sql_extension` names the members
  the converter writes under its extension namespace, which those `SELECT`s
  read; `domain.v1_bridge` and
  `infrastructure.atif_documents` are the v1 ingestion path and the one place
  the official `atif` SDK is called; `domain.canonical_gap` is atif-sql's own
  rule table for the canonical kind of a tool call ("The ATIF v2 spine"
  below). Split into `infrastructure` and
  `domain` by convention:
  no import-linter contract holds the direction, as one does for the five
  packages this list calls layered.
- `packages/atif-models`: the model registry + one structured-output LLM
  adapter for every model host. A host is who receives the calls and bills
  them: `ATIF_SQL_LLM_HOST` is `bedrock` (the default), `openai`, `anthropic`
  or `google`. `domain.registry` holds three tables: the models by name
  (prices, output limit, characters per token), the id each host takes for
  each model it serves, and the size aliases. A size is one of four classes
  (`small`, `medium`, `large`, `xlarge`), and an alias names the same class
  in each of the three families (`openai`, `anthropic`, `google`); the
  module's docstring has the table. `conflicts` asks for `xlarge`,
  `perceived` for `large`, `review` for `medium`, and the other three stages
  for `small`. The family
  follows the host when `ATIF_SQL_LLM_FAMILY` is unset (Bedrock runs
  OpenAI's), and a family the host doesn't serve is refused when the settings
  load. `infrastructure.pydantic_ai_provider` is the adapter, over
  pydantic-ai's `direct.model_request`, built by
  `infrastructure.providers.build_structured_provider`. On Bedrock it speaks
  each vendor's own protocol to `bedrock-runtime` (the OpenAI Responses API
  under `/openai/v1`, the Anthropic Messages API under `/anthropic`) and uses
  none of `InvokeModel`, Converse and the `bedrock-mantle` endpoint. Retries have one owner,
  the adapter's tenacity policy, with each SDK's own retries off. A named
  configuration error (an authentication or permission failure, a model the host
  does not have, a feature the model lacks, a used-up quota, AWS credentials
  or an AWS configuration that do not resolve) raises
  `ProviderMisconfigured`, which ends the run instead of filling the retry
  queue. So does a client that cannot be built: a missing key or SDK, a key
  with whitespace at an end, an `ATIF_SQL_LLM_REGION` that is not a Region
  code, an endpoint an SDK refuses. Any other rejected request, such as a
  prompt over the model's context window, fails its one unit, which is
  queued for retry with the attempt counted, and the run carries on. A
  rejection the host gives no category is the subclass `RequestRejected`,
  which atif-analytics counts. A connection, timeout or throttling error
  from the AWS SDK while it finds or refreshes credentials is retried like
  any transient error. Each client is built with its vendor's own endpoint,
  so a base-URL variable set for another tool (`OPENAI_BASE_URL`,
  `ANTHROPIC_BASE_URL`) does not move a call, and the headers
  `ANTHROPIC_CUSTOM_HEADERS` and `OPENAI_CUSTOM_HEADERS` name are not sent: a
  client that would still send one is refused. On Bedrock the endpoint is
  the one the AWS SDK resolves for `bedrock-runtime`, so a person's AWS
  endpoint configuration and `AWS_CA_BUNDLE` are honored. SECURITY.md lists
  the variables that still reach a client (`OPENAI_ORG_ID`, the proxy
  variables). `infrastructure.readiness` says whether a host has a
  credential, by presence alone and without calling the host, and its report
  holds variable names and no value. Its static mode, which `status` uses,
  reads the environment and the two AWS files and starts no program: where
  the AWS credential chain alone could tell, the report is not checked. The credential is the one each host's SDK
  reads from the environment (`HOST_KEY_VARIABLES`); no `ATIF_SQL_` setting
  holds a key. No other package writes a chat model id, for any host: the
  registry is the one place, and each id and price there carries where and
  when it was read (atif-embed's provider table carries the embedding
  models' defaults). Layered: `infrastructure` > `domain`.
- `packages/atif-analytics`: the LLM pipelines that spend money at the
  selected model host and are checkpointed per session (classify, conflicts, friction,
  perceived, narrate, review; see `PIPELINE_NAMES` in
  `infrastructure/sqlite_state/checkpointer.py`, which spells friction
  `user_friction`). The first four read human turns only
  (`domain.authorship`), and classify and conflicts skip automated review
  (`turn_audit`) and one-shot-job sessions. Narrate describes instead of
  judging, and takes every session kind. It reads a session as streams
  (`domain.narration.split_streams`): the main chain, and one per subagent,
  keyed by the `agent_id` its sidechain steps carry and linked to the call
  that launched it from the converter's declared list (the `subagents`
  view's rows). Each stream is cut into windows
  (`domain.narration.plan_windows`, pure and property-tested) and gets one
  `session_narration` row per window (intent, actions, outcome, the first
  and last step uuid, the model id and a prompt digest; the view adds
  `first_step_id` and `last_step_id`, resolved against `steps` at read time,
  as the two story views do). Subagents go
  first, deepest first: each is folded into a `subagent_stories` row with a
  short digest, and the window where its work ends is shown that digest
  (a window that only launched it is told it's still running). The
  report of a background subagent can arrive as a queued notification that
  isn't a step; narrate reads those from `session_events`
  (`domain.narration.task_notices`) to place the return. Each call is told
  what closed its window and whether the session goes on after it, in the
  request and on the transcript's first and last lines
  (`application.prompts.window_frame`); the last window is called the
  last recorded so far, because a resumed session keeps its rows. A window's
  transcript labels a person's lines `human` and every machine-written
  user-role line with its source (`domain.narration.narration_source`). A
  session then gets one `session_stories` row.
  Each call carries the previous window's narration and its last raw steps,
  sees tool arguments at 1,200 characters and the opening and ending of
  each tool result (bounds of its own; the other pipelines still read 400
  and a size). Narrate words its own cuts as text not shown here
  (`domain.narration.NARRATE_CLIPS`) and never as truncated. A result the harness saved to a file is marked
  `[persisted to PATH, SIZE]` and cut from the copy in the session's source
  archive, found by filename only: the path in the transcript is never
  opened. The call sends the model's own output limit as its cap
  (`atif_models.domain.registry.with_full_output`), so a narration isn't cut
  short; a call that stops on length writes no row.
  `ATIF_SQL_LLM_MODEL_NARRATE` and `ATIF_SQL_LLM_EFFORT_NARRATE` pick a
  model by name (one `atif_models.domain.registry.resolve_model` accepts, as
  `name` or `host:name`) and a reasoning effort for narrate alone; each of
  the six stages has such a model setting. The caches are
  append-only and a stream's read position is its last window row, so a
  session that resumes continues each stream from there. It runs only
  under `atif-sql analyze --narrate`, so an unattended `analyze` doesn't
  start paying for it. Review is the first stage that reads narrations, and
  it judges: it stores where the agent fell short as `session_findings` rows,
  each an `expected` and an `actual` under one of nine checklist headings
  (`domain.review.CHECKLIST`). A row has no severity and no confidence. Narration is
  its index and never its evidence. A triage call reads a session's story
  and window narrations and names the windows worth opening; a review call
  reads those windows' steps, each under a `[step N]` label
  (`domain.review.render_labeled`), and returns findings whose quotes name a
  step number. `domain.review.check_citations` then searches each named step
  for its quote, verbatim after whitespace is collapsed, and a finding with
  a quote that isn't there is dropped and counted on the session's
  `session_reviews` row instead of stored. The `steps` route
  (`ATIF_SQL_REVIEW_ROUTE`) skips narration and triage and reads every step.
  A finding's identity is `finding_key` (session, heading, anchor step). An
  operator's goal file (`ATIF_SQL_REVIEW_GOAL_FILE`) goes last in each
  prompt as one JSON string and, with the checklist, makes the
  `rubric_digest` on every row. Review names its model
  (`ATIF_SQL_LLM_MODEL_REVIEW`): unset, it is Claude Sonnet 5.6 on a host
  that serves it (`bedrock`, `anthropic`), which on the default host is
  another vendor's model than the narrate stage's, and the host's `medium`
  model elsewhere. `host:name` reaches another vendor with a second
  credential. Review skips turn audits, and runs
  only under `atif-sql analyze --review`. Session data comes through the
  `SessionSource` port (`domain.ports`), and the package parses no stored
  document itself: atif-cli hands over the source (`atif_cli.lake_sessions`),
  the lake's rows where the lake holds a session and rows atif-duck stages
  from the session's stored document otherwise. Both build steps through
  `domain.transcript.step_event`, so the projection rules are written once.
  A `CorpusReader` built with no source is refused.
  No pipeline judges how a session ended, and there is no trajectory,
  cluster, terms or community pipeline: outcome is the deterministic
  `session_outcomes` view in atif-duck. `application.analyze.check_analyze_hosts`
  says whether each host a run's stages call has a credential, and atif-cli
  asks it before a real run does any work (exit 78, `host_not_ready`). A
  pipeline that draws a `ProviderMisconfigured` writes the units that
  succeeded and then raises it
  (`use_cases._shared.hold_back_misconfigured`). Each stage also keeps a
  `use_cases._shared.RejectionWatch`: when three or more of its units are
  rejected with no named cause, the host has answered nothing in the stage,
  and no unit failed another way, the stage queues those units with the
  attempt counted and ends the run the same way. One or two such units are
  queued and the run carries on. Layered: `application` >
  `infrastructure` > `domain`.
- `packages/atif-embed`: the embedding providers, one row each in
  `domain.provider_table`, + a Lance
  store written through DuckDB's lance extension (no `lancedb`; a guard test
  fails on any import of it) + the backfill and orphan-prune use cases. A row
  holds a provider's default model, widths, store directory, stamp, batch
  size, character cap, key variables, install extra, and whether a call bills:

  | `ATIF_SQL_EMBED_PROVIDER` | Model (default) | Width (default) | Where a call goes | Key | Install |
  | --- | --- | --- | --- | --- | --- |
  | `gemma` | EmbeddingGemma 2 | 768 | This machine, through ONNX Runtime; free | None | the `local` extra |
  | `cohere` | `global.cohere.embed-v4:0` | 1024 | Amazon Bedrock; paid | AWS credentials, or `AWS_BEARER_TOKEN_BEDROCK` | default |
  | `openai` | `text-embedding-3-large` | 1024 | The OpenAI API; paid | `OPENAI_API_KEY` | default |
  | `google` | `gemini-embedding-2` | 768 | The Gemini API; paid | `GOOGLE_API_KEY` or `GEMINI_API_KEY` | default |
  | `cohere-api` | `embed-v5.0-pro` | 1024 | The Cohere API; paid | `CO_API_KEY` | the `cohere` extra |

  Three adapters sit behind the port, one per kind of row:
  `infrastructure.gemma_local`, `infrastructure.cohere_bedrock` (hand-written,
  boto3), and `infrastructure.pydantic_ai_embedder` for the three vendor APIs.
  Adding a provider is a row plus a model class in that last adapter. With the
  provider unset, `EmbedSettings.for_corpus` decides from the corpus's stores
  (`domain.provider_default` states the rule): a corpus that holds a store
  from one paid provider keeps that provider, a corpus that holds none gets
  `gemma`, and a corpus that holds stores from two or more paid providers is
  undecided (exit 78, naming them). An API key in the environment does not
  change the answer, so nothing is paid unless a store or the variable says
  so. A store counts once vectors have been written to it, and a store named by
  `ATIF_SQL_LANCE_URI` that can't be read, or whose stamp no row claims, is
  never guessed at (exit 78 with what to run). A rejected or missing key, or
  a model the vendor does not have, ends the run
  (`EmbeddingProviderMisconfigured`, exit 78) instead of leaving every row
  unembedded. So does a call under a vendor API that ends with three or more
  texts refused one at a time, no request answered since the embedder was
  built, and no request lost to a transient failure or a used-up quota. One
  or two refused texts cost their own rows and the run carries on. A vendor
  key with whitespace at an end is refused before any request (exit 78), a
  lone surrogate in a text is sent as U+FFFD, and the `openai` provider
  sends none of the headers `OPENAI_CUSTOM_HEADERS` names. Nine answers in a
  row that hold another number of vectors than texts stop the call with
  `EmbeddingProviderUnavailable`, which is not terminal, and the rows
  embedded so far are kept. Under
  `--all-corpora` one provider reads every corpus, a mix reads locally, and a warning names each
  corpus left out. The local model runs in one of two variants
  (`ATIF_SQL_GEMMA_VARIANT`), which write different vector spaces and so have a store and a
  model stamp each: `q4` (`embeddings_lance_gemma_q4`, `google/embeddinggemma-2:q4@daa72c51`) and
  `fp32` (`embeddings_lance_gemma`, `google/embeddinggemma-2`), which reads a store the
  PyTorch model wrote. `onnxruntime`, `tokenizers`, `numpy`, and
  `huggingface-hub` load only inside the Gemma adapter, by name, and
  the lean-import test forbids them on `import atif_cli.app`; pydantic-ai and
  the vendor SDKs load only inside the adapter that calls them. A real run
  checks that the provider's extra is installed and, for a vendor API, that
  its key variable is set, before it downloads or writes anything, and exits
  78 with what to do when one is missing. Discovery reads the lake's `steps`
  through the `LakeStepsPort` port (atif-cli implements it over atif-duck's
  `infrastructure.lake_steps`), and with no usable lake reads the rows
  atif-duck stages from each session's stored document, which atif-cli hands
  to `infrastructure.corpus_text_rows.CorpusTextRows`. The package parses no
  stored document itself.
  Layered: `application` > `infrastructure` > `domain`.
- `packages/atif-cli`: cyclopts CLI composing the rest into commands
  (`convert`, `materialize`, `ingest`, `export`, `status`, `query`, `analyze`,
  `embed`, `search`, `find`, `read`, `sessions`, `describe`, `examples`,
  `schema`, `guide`, `cron`, `lake`, `corpus`). `convert <file>` is the
  one-shot path: it converts one transcript (`--agent codex` for a rollout,
  `--no-subagents` to leave a Claude Code session's side files out) and
  prints the ATIF v2 trajectories document, or writes it and `edges.jsonl`
  where `--trajectory-out` says. `export <session>` (`atif_cli.export`)
  writes one session of the corpus: the stored document under `--to atif`,
  the events document converted again from the session's source archive
  under `--to atif-events`, and one ATIF v1 trajectory the SDK writes from
  the stored document under `--to atif-v1`; `convert` takes the same `--to`. `ingest <paths>` (`atif_cli.ingest`) stores ATIF documents from any
  producer in the ingest corpus (`ingest` under `ATIF_SQL_CORPUS_BASE`), one
  ATIF v2 trajectories document a session, upserted on `session_id`, and
  hands the sessions that changed to the lake through the sink materialize
  uses. `read`, `find`, `sessions` and `describe` live
  in their own modules (`atif_cli.read`, `atif_cli.find`, `atif_cli.sessions`,
  `atif_cli.describe`) and open the catalog through
  `atif_cli.app.registered_connection`: the connection `query` prepares,
  without the sandbox, for a command that runs statements it wrote itself.
  `search` has modes: `atif_cli.search_text` is the default one (`lexical`,
  the `search_text` macro, no model call) and holds the `SearchMode` values
  and what the modes share. The two modes that embed the query with the
  corpus's provider (`--mode hybrid`, the `hybrid_search` macro, and
  `--mode dense`) stay in `atif_cli.app`, and share one body there. The mode
  is `--mode`, else `ATIF_SQL_SEARCH_MODE`, else `lexical`.
  `atif_cli.text_index` is how `materialize`, `status` and the `lake`
  commands keep and report the text index.

Rules of the road:

- Independence contract (import-linter, `pyproject.toml`): converter /
  corpus / duck / models / embed may NEVER import each other. atif-cli is
  the composition root and may import them all. atif-analytics is the one
  exception: it may import atif-models and nothing else among our
  packages (a `forbidden` contract pins its other edges shut).
- Inter-package deps: declare in the member's `[project.dependencies]` AND
  `[tool.uv.sources] <pkg> = { workspace = true }`.
- The official `atif` SDK (`atif[pydantic]==2.0.0`, one release: the `atif`
  pin of `.github/conformance-pins.json`, which the conformance oracle
  verified and whose checklist moves it) is a RUNTIME dependency of
  atif-converter and atif-duck.
  It consolidates the events the converter writes into the document the
  corpus stores, and it reads every document a session is loaded from:
  format detection, the v1 upgrade and downgrade, the consolidation of an
  events document, validation, and the built-in canonical action table are
  its, and nothing here writes a second copy of one. Two modules import it,
  each inside its functions: `atif_converter.infrastructure.atif_sdk` and
  `atif_duck.infrastructure.atif_documents`. The lean-import test forbids it
  on `import atif_cli.app`.
- harbor, litellm and `sqlglot` are DEV dependencies only (`[dependency-groups] dev`);
  `src/` imports nothing from any of them, and
  `packages/atif-converter/tests/test_dev_only_imports_guard.py` fails on any
  import, in any member. `scripts/generate_spine_ddl.py` translates upstream's
  warehouse projection with `sqlglot`. The ATIF data classes and the validator are harbor
  0.31.0's, vendored under Apache-2.0 in `atif_converter.domain.atif` (each
  file byte for byte upstream apart from its header and import path; ruff and
  ty skip the directory so it stays that way). The raw-JSONL → ATIF v1
  `Trajectory` conversion is ours (`atif_converter.domain.claude_code_conversion`,
  `domain.codex_conversion`, ported from harbor and held to parity with
  0.31.0). It is what `convert_and_audit` and `convert_codex_and_audit` run;
  the corpus stores what the ATIF v2 emitters write, and no command runs the
  v1 use cases. harbor 0.28.0 and later also nest a Codex child thread's trajectory in its
  parent's when given both rollouts; here one rollout stays one session.
  A forked Codex sub-agent's rollout opens with a copy of its parent's turns
  (the records below `session_meta.subagent_history_start_ordinal`), and the
  conversion drops them as harbor does, so a parent's turns aren't counted
  again in each child. `codex_fidelity.inherited_record_flags` is the one cut:
  the conversion, the enrichment pass, the attachment lifting, and the session
  events take the rollout's own records, while `edges.jsonl` and
  `record_counts` still cover the whole file and the loss report names
  `codex_inherited_history_dropped`. harbor survives in the tests
  as two oracles: its private converters in
  `packages/atif-converter/tests/harbor_oracle.py` (frozen goldens under
  `tests/goldens/`, plus a live-corpus parity test), and
  `tests/test_vendored_atif.py`, which compares the vendored files to the
  installed harbor's source and round-trips the goldens through both sets of
  models and validators. A harbor bump is a lockfile edit plus reading those
  failures as upstream-behavior reports (see CONTRIBUTING).
- Pricing reads `atif_converter/domain/model_prices.json`, a filtered copy of
  litellm's public price data (MIT, notice in its `meta` block) holding the
  Claude and OpenAI text models our transcripts name, plus a few local
  overrides with cited sources. `scripts/update_prices.py` regenerates it by
  hand (`uv run scripts/update_prices.py --ref <litellm tag>`); never edit the
  JSON directly. `domain.pricing` repeats `litellm.cost_per_token`'s arithmetic
  in the same float order, and `tests/test_pricing_identity.py` proves it bit
  for bit against the dev litellm over every vendored entry whose data the
  installed litellm shares; `tests/test_pricing_policy.py` pins frozen values
  that run without litellm. A model the table doesn't price is NULL, never $0.
  A Claude Code step's cache writes bill by cache lifetime: the step's
  `usage.cache_creation` split reaches pricing as a `CacheCreationSplit`, and
  1-hour writes take the entry's 1-hour rate where it has one. That is harbor
  0.28.0's behavior too (harbor #4345), so the parity oracle forgives no
  difference in such a step's cost.
- The converter reads each transcript file ONCE. `raw_records.load_session`
  fingerprints and parses a file in the same pass, and the converter, the
  census, the edges emitter and the enrichment pass all consume that one list
  of records; the fingerprints are re-checked (stat and digest) after the
  artifacts are built. Per file that's two opens, one parse and two hash
  passes, pinned by `test_snapshot_and_drift.py::TestSinglePass` for both
  agents, and by `test_source_archive.py::TestArchivingCostsNoRead` with the
  source archive on. Don't add a reader that opens the session again; take the
  records from the `LoadedSession`, and take raw bytes from the re-check pass.
- A Codex rollout has two on-disk forms: `rollout-<ts>-<uuid>.jsonl`, and the
  same name with `.zst` appended once Codex has compressed it (one zstd frame;
  the `local_thread_store_compression` feature, which Codex 0.177.1 marks as
  under development and leaves off by default;
  `codex-rs/rollout/src/compression.rs` upstream).
  Every reader takes both: discovery (`SourceLayout.is_transcript`,
  `plain_name` and `compressed_name` in atif-corpus, where the plain file wins
  while both exist, as it does for Codex, and wins as a regular file only: a
  directory under the plain name hides nothing), the converter
  (`raw_records.open_transcript_text`, the one place the compressed form is
  decoded), the conformance tool's scan, and the `codex_compressed` fuzz
  target. The fingerprint and the source archive are of the file as stored
  (the compressed bytes), names derived from the file (the session id, an
  edge's `source_file`) are the plain name's, and decoding is bounded
  (`MAX_DECODED_TRANSCRIPT_BYTES`, 1 GiB; `MAX_DECODED_TRANSCRIPT_LINE_BYTES`,
  128 MiB a line; `MAX_DECODED_TRANSCRIPT_LINES`, 4,194,304;
  `MAX_DECODED_TRANSCRIPT_VALUES`, 16,777,216 JSON values counted before each
  line is parsed; and zstd's default window limit). Bytes alone are not enough,
  because parsed text costs many times its size: one line is held several
  times over while it is parsed, and text that is all structure, such as a
  file of `{}` lines or one line of empty lists, parses to about twenty-five
  times its size. A file that is damaged, empty, cut short, or past a bound is
  a `ConversionError` for that one session. The bounds are for the compressed form only, and a
  plain file is read as it always was. A new form goes through all of those
  readers, not one.
- A Codex rollout can name images it doesn't hold. Codex 0.180.0 has a
  `rollout_image_blobs` feature, which that release marks as under development
  and leaves off by default (`codex-rs/rollout/src/images.rs` and
  `image_envelope.rs` upstream). With it on, an inline image of a record goes
  to `rollout-images/images_1.sqlite` under the Codex home, the record keeps a
  small stand-in picture that reads "Image unavailable", and the rollout line
  gains a top-level `images` list: one object per stored image, with a JSON
  pointer to the member, a digest of the bytes, the data URL prefix, and the
  dimensions. No reader here opens that store. The converter counts the
  objects of the list on the rollout's own records
  (`codex_fidelity.stored_image_count`, which the census and the ATIF v2
  emitter both call), the loss report names
  `codex_images_stored_outside_rollout`, and the trajectory's
  `stored_image_count`, under the atif-sql extension namespace, is the number
  (`atif_trajectories.extensions` in the lake; no view has a column for it).
  The ATIF v1 use case reports neither. The image a step or a tool result
  carries for such a member, and the blob behind it, is the stand-in, so the
  `images` view lists a picture the session never held. The `08-image-store`
  scenario makes a release write the list, a fixture
  (`conformance/fixtures/codex/sessions/2026/01/10/`) holds two such lines,
  and the `values` row holds the trajectory's count to the tool's own.
- The refresh schedule spends unattended. `atif-sql cron install` prints
  three crontab lines for `scripts/atif-sql-refresh.sh` and writes nothing;
  `cron status` reads the lanes' locks and log. The `materialize` lane (every
  10 minutes) converts what moved, which calls no model, and then runs
  `atif-sql embed --limit 500` for each Claude Code corpus, a paid call under
  a hosted embedding provider and free under the local one. The `llm` lane (daily) runs `atif-sql analyze --no-dry-run
  --llm-only` with `--max-sessions` and `--max-cost-usd` at 1,000,000 each,
  past anything a corpus reaches: the four default stages, never narrate or
  review. The `compact` lane (nightly) runs `lake compact` and the vector
  probe, and calls no model. `--no-dry-run` appears once in the script's
  executable code, and `scripts/atif-sql-refresh-selftest.sh` counts it and
  holds every flag the script passes to the installed CLI's `--help`, so run
  the selftest after a change to the script or to a flag it passes. The
  script exports a Bedrock bearer token from one file and reads the vendors'
  API keys from another (`ATIF_SQL_API_KEYS_FILE`, parsed and never sourced),
  so a key does not sit on a crontab line. It hands those keys to `embed`,
  to `analyze --no-dry-run` and to `status`, and starts `materialize` and
  the compact lane without one. SECURITY.md says what each paid call
  sends, and to whom.
- loguru only, never stdlib logging (ruff banned-api enforces it).
- SQL text is constants only. No corpus path may be spliced into a statement:
  `read_json(?)` takes globs and file lists as bound parameters, parquet file
  lists go through `con.read_parquet(files).create_view(...)`, and the
  statements DuckDB won't prepare (`ATTACH`, a `COPY` to a staged file) go
  through `sql_literal`. Helpers that build SQL take and return `SqlFragment`
  (`atif_duck.domain.sql_literal`). Every site that still interpolates
  carries `# nosec B608 - <what it interpolates>`, after `# noqa: S608`
  wherever ruff flags the line too (ruff reads
  the first marker, Bandit only the second; never blanket-skip B608 in
  `[tool.bandit]`), and `packages/atif-duck/tests/test_sql_text_boundaries.py`
  runs an AST audit over `registry.py`, `columnar.py`, `analytics.py`,
  `authorship.py`, `lake.py`, `lake_sessions.py` (both layers of each) and `lake_steps.py`
  that fails on any placeholder that isn't a constant, a
  projection call, or `sql_literal(...)`. A statement built per table is a
  module-level constant (a dict comprehension over the table specs), which the
  audit reads like any other constant. Session ids are the
  one outside text that becomes a path; they're validated at the boundary
  (`domain.session_id` in atif-corpus and atif-duck, twinned) rather than
  escaped downstream.
- Settings via pydantic-settings, env prefix `ATIF_SQL_`. `agent` is applied
  at CONSTRUCTION, not copied in afterwards: both default roots derive from
  it, and only roots absent from `model_fields_set` re-derive, so an explicit
  `ATIF_SQL_SOURCE_ROOT` or `ATIF_SQL_CORPUS_ROOT` still wins. That override is
  also the one way to aim a pass at the other agent's corpus, which
  `meta.agent` catches: materialize refuses (exit 78) rather than marking the
  other agent's sessions as source-removed.
- The corpus never deletes a session. When a source transcript disappears
  (Claude Code and Codex expire old ones), materialize keeps the session's
  artifacts and rewrites its `meta.json` once with `source_present: false` and
  `source_removed_at`. The report's `removed` counts sessions newly marked that
  pass and `retained` counts every session kept without a source. A source that
  comes back is re-converted from the live file, which clears the mark.
- Every live conversion writes a raw source archive into the same staged swap:
  `sessions/<id>/source/<path>.zst`, one zstd file per source file (the main
  transcript, side-file transcripts, and every other file under the session's
  side dir), listed in `meta.source_archive` with sizes and sha256s. The
  transcript bytes come from the converter's verifying re-read (a
  `SourceArchiveWriter` handed to `mutated_files`), so archiving adds no open
  and the archive is exactly what was parsed. `restore_session_sources` in
  `atif_corpus.infrastructure.source_archive` rebuilds the tree, and a
  source-removed session whose generation is stale re-converts from it.
- Staleness has two halves. The watermark says whether the SOURCE moved; the
  generation says whether the CODE did: a session whose `meta.converter_schema`
  differs from the running value is stale, and one from before the key existed
  is stale too. `converter_schema`
  is `atif_converter.domain.schema_version.CONVERTER_SCHEMA_VERSION`;
  `meta.converter_version` is the `atif-sql` release and is provenance only
  (the bundled wheel has no `atif-converter` distribution to look a version
  up from). THE RULE: bump `CONVERTER_SCHEMA_VERSION` in the same
  commit as any change that can alter a byte of any artifact for any input, and
  a bump re-converts the whole corpus (source-removed sessions from their
  archive). `packages/atif-converter/tests/test_converter_schema_version.py`
  pins a digest of the converter's code (docstrings and comments excluded)
  beside the version, so any converter code change fails until you decide: bump
  if output can change, then re-pin the digest either way. The same file holds
  the history in `schema_version.py` to one entry per version: two branches
  that took the same number conflict on the digest, and the one that merges
  second takes the next number, with its own entry. A harbor or litellm
  bump can change output with no converter code change, so it needs the same
  decision by hand. atif-duck's `COLUMNAR_SCHEMA_VERSION` doesn't make a
  session stale, because materialize writes no per-session parquet: a bump
  changes the lake's recorded identity, so the next materialize rebuilds the
  lake.
- Planning reads the watermark a fixed number of times per pass, never once
  per session. `build_plan` finds each session's recorded entries through
  `domain.sessions.WatermarkIndex` (the paths sorted, one binary search per
  session), and `_unmaterialized_session_ids` builds a second index only when
  some scanned session has no artifact dir, so a pass copies the watermark
  once for the plan and at most once more for those sessions. `owns_path` is
  still the rule for which entries a session owns, and
  `test_domain.py::TestWatermarkIndex` holds the index to it. Filtering the
  whole watermark for each session costs sessions x entries, which on a
  corpus of tens of thousands of sessions is most of a pass and of a
  `status` call. The cost tests count two things through
  `corpus_fixtures.CountingWatermark`: entries taken from the mapping, and
  comparisons and prefix checks made on its paths, which follow the paths
  into the index's own copy. `test_domain.py::TestWatermarkIndexLookupCost`
  bounds one lookup, `test_materialize.py::TestPassCostOnUnchangedSessions`
  bounds a pass and the `status` preview, and
  `test_materialize.py::TestUnmaterializedScanCost` bounds the missing-dir
  path, so don't add a per-session walk of the watermark or of the index.
- A transcript with nothing to convert (the converter's `EmptySessionError`,
  translated to the port's `EmptySourceError`) is recorded in
  `<corpus>/empty_sessions.json` with the generation it was checked under, its
  watermark advances, and it's reported under `empty`, never `failed`. A write to
  it or a `CONVERTER_SCHEMA_VERSION` bump tries it again.
- `materialize` runs its convert+write stage on a spawn-context process pool
  (`--workers N` / `ATIF_SQL_MATERIALIZE_WORKERS`, default `min(8, cpu_count)`).
  `--workers 1` is the single-process reference path and must stay
  byte-identical to the pool; the pool tests in
  `packages/atif-corpus/tests/test_materialize_parallel.py` pin that, and
  read worker pids back off disk so a pool that silently ran inline fails.
  The `ConverterPort` instance is pickled into each worker, so an adapter
  has to stay picklable.

## Storage

The per-session artifacts under `<corpus>/sessions/<id>/` are the source of
truth. Beside them sits one DuckLake that holds every corpus, at
`ATIF_SQL_LAKE_ROOT` (default `~/.atif-sql/lake/`), and the lake is the one
copy of the queryable rows:

- Per-session artifacts: materialize writes `trajectory.atif.jsonl.zst` (the
  session as one ATIF v2 trajectories document: the interchange copy, and
  what every reader loads), `edges.jsonl.zst`, `session_events.jsonl.zst`, a
  plain `loss_report.json` and `meta.json`, and the raw source archive under
  `source/`. The document carries the loss report too, as an `extension`
  record under `io.github.laithalsaadoon.atif-sql.loss_report`, so a copy of
  the document alone says what the conversion kept. The ATIF v2 events
  document it was consolidated from is not stored: it's a function of the
  source archive, and `atif-sql export <session> --to atif-events` makes it
  again. `meta.json` records `atif_findings`, the validator warnings the
  document was stored with (rule and count), `atif_sdk_version`, the release
  of the `atif` SDK that consolidated and validated it (provenance: a patch
  release re-converts nothing), and `harbor_version`, which
  names the harbor release the vendored ATIF v1 models match and says nothing
  about the stored document. Each `.zst` is one zstd frame whose content size
  is in its header (`atif_corpus.infrastructure.atomic`). The names live in
  `atif_corpus.domain.layout` and are twinned in `atif_duck.domain.artifacts`
  and `atif_analytics.infrastructure.corpus_reader`, pinned by
  `packages/atif-cli/tests/test_artifact_names_twin_pin.py`. Every reader
  resolves a session's stored file per session, the v2 document before an
  ATIF v1 `trajectory.json` and compressed before plain (`stored_names`), so
  a session an earlier version stored (an ATIF v1 trajectory, compressed, or
  plain JSON plus five per-session parquet files) keeps working unchanged
  until it's converted again. Path columns (`sessions.trajectory_path`, the
  edges reader's `edges_path`) name the logical `trajectory.atif.jsonl` (or
  `trajectory.json`) and `edges.jsonl` whichever spelling is on disk, so a
  lake row doesn't change when a session is compressed.
- The validator decides what is stored. materialize runs the validator of
  the official `atif` SDK, as `atif validate --strict` runs it, over every
  document before it writes one. An ERROR refuses the session: it's counted under
  `failed` with the rule in its message, and its last good copy stays. A
  WARNING is stored, recorded in `meta.json` and reported under `findings`
  with the session ids, so a rule a later SDK adds can't stop every new
  session from landing and is never silent either.
- `atif-sql corpus slim` compresses an old-layout corpus, and nothing else
  does: deploying a new version never rewrites or deletes an artifact, and
  slim never converts one (a session moves to the v2 document when
  materialize converts it again, which a `CONVERTER_SCHEMA_VERSION` bump
  does for every session whose source or archive is still there). It's a dry
  run unless `--no-dry-run`, and the dry run compresses into a byte counter,
  so its report is exact. For real, it compresses each plain artifact in place
  (`atif_corpus.infrastructure.compress_artifacts`: the copy is read back and
  compared with the plain file before the plain file is removed, and it keeps
  the plain file's mtime, because analyze bounds each session by its
  stored document's mtime), then runs `lake verify` for that corpus, which stages
  every session from its stored document and never reads the parquet, and
  deletes the parquet only when that comes
  back clean. A corpus the lake doesn't hold or that differs keeps its
  parquet, and slim exits 78 or 65 once every corpus is done. It never
  rewrites `meta.json`, so the lake's `session_meta` rows stay equal to it.

- Layout: `catalog.duckdb` is the writer's catalog, `catalog.reader.duckdb`
  is a read-only copy the writer publishes after every write, `data/` holds
  the parquet files, and `<root>.lock` beside the root is the writer's flock.
  The catalog is a DuckDB file, not SQLite, on purpose: a reader with the
  sqlite extension loaded can `sqlite_scan` any SQLite file on the host
  whatever `enable_external_access` says, so the query path never loads it.
  The first write from DuckDB 2.0 (a materialize sync or `lake compact`)
  rewrites that file in storage version 69, and `lake rebuild` on 2.0 writes
  a new one; DuckDB 1.5 can't open either, no attach option prevents it, and
  reads leave the file as it is. An atif-sql on DuckDB 1.5 then reads each
  session from its stored document instead and its lake writes fail, so every process that
  opens the lake moves to 2.0 before a 2.0 writer runs. A lake made by 1.5
  stays a DuckLake 1.0 catalog (nothing passes `AUTOMATIC_MIGRATION`), and a
  lake rebuilt on 2.0 is a 1.1 catalog.
- Tables: the ATIF v2 spine (`sessions`, `trajectories`, `steps`, `actions`,
  `extensions`; "The ATIF v2 spine" below), then one table for each artifact
  a trajectory does not hold (`session_events`, `edges`, `loss_reports`,
  `session_meta`), each the registry's raw reader shape
  (`atif_duck.domain.raw_readers`). Every table has `corpus`, `agent` and
  `session_id` in front. A source column that collides with an identity name is
  stored as `src_<name>` (a trajectory's own `session_id` and `agent`).
  Nothing is declared twice: `domain.lake` builds every table and statement
  from those shapes. The relations the views read (sessions, steps, tool
  calls, tool results) are not tables: they are `SELECT`s over the spine
  (`atif_duck.domain.compat`).
- Partitioning: `agent`, `corpus`, and for `steps`, `actions`,
  `session_events` and `edges` the year and month of the row's time
  (`lake_ts`, the owning step's start in UTC, for the two spine tables). The
  tables with a row or a few a session stop at `agent`, `corpus`. The
  module docstring says why.
- Schema identity: the lake records `LAKE_SCHEMA_VERSION`, a digest of the
  table definitions and the `COLUMNAR_SCHEMA_VERSION` it was loaded under.
  Any of them differing from the running code makes the lake stale: the next
  materialize rebuilds it and `query` falls back meanwhile.
  `packages/atif-duck/tests/test_lake.py` pins the version and digest together,
  so a change to any shape the lake derives from fails until you decide whether
  it needs a version bump, then re-pin.
- Writer: only the materialize PARENT writes, through the `SessionSink` port
  (`atif_corpus.domain.ports`), which atif-duck implements as
  `DuckLakeSessionSink` and atif-cli wires in. After the swaps, materialize
  hands it every session published or marked source-removed this pass, in plan
  order, in batches (`ATIF_SQL_LAKE_SYNC_BATCH_SIZE`); each batch is one
  transaction that deletes and re-inserts those sessions' rows in every table.
  Pool workers never touch the lake, so a pool and `--workers 1` write the same
  rows. Before anything publishes, the pass records the sessions it's about to
  hand over in `<corpus>/sink_pending.json`; a sink failure or a killed pass
  leaves them there and the next pass hands them over again, source change or
  not. A failed lake write never fails the pass. With no lake, the sink does
  nothing, so `atif-sql lake rebuild` is what turns it on. A corpus the lake
  doesn't hold yet is loaded whole on first sync.
- One loader (`infrastructure.lake._stage_session`). Every read of a
  session's steps, calls and results goes through it: a lake load (sync,
  first load, rebuild, and verify's reading of the artifacts) and a
  registration with no lake alike. A session stored as an ATIF v2 document
  (`trajectory.atif.jsonl`) is read as it is. A session an earlier version
  stored as an ATIF v1 trajectory goes through the v1 ingestion path
  (`infrastructure.atif_documents.records_from_v1`). Either way the
  session's spine rows are built in Python and typed by DuckDB into five
  parquet files (`infrastructure.spine_stage`), a row group of a few
  megabytes at a time, beside `session_events.parquet`, the one typed file
  that comes from a sidecar and not from the document. The registry binds
  the staged files as the raw spine relations
  (`register_raw(stage_columnar=...)`), and the four relations the views
  read are the compatibility `SELECT`s over them. Nothing else reads a
  stored document: there is no DuckDB JSON reader over trajectories (on the
  largest sessions it needs more than the writer's whole memory cap) and no
  reader of the old layout's parquet. A lake load stages a batch under
  `<lake root>.load-<pid>/<id>/` and deletes the files when the batch is
  done.
- The per-session path (no lake, a stale one, a corpus the lake doesn't
  hold, or `--no-lake`): `register_raw` stages the sessions itself, under
  the caller's `stage_dir` (the query's spill directory) or a temporary
  directory, loads the staged rows into temporary tables and removes the
  files before it returns, so a registration leaves nothing on disk. From
  16 sessions up it stages on the same process pool the lake load uses
  (`stage_workers`). A command that names its sessions (`read <session>`,
  `find --session`) hands the ids over (`session_ids=`) and only those are
  staged. A whole-corpus query stages every session on each run, so it's
  slow on a large corpus: the warning it prints says a lake makes it fast,
  and `--no-lake` (asked for, so not warned about) forces this path. A
  session the loader refuses is left out and named in
  `RawSources.unstaged_session_ids`. The views return the same rows on both
  paths: `packages/atif-cli/tests/test_converter_documents.py` holds every
  view and relation equal, with and without a lake, over the converter's
  fixtures and over sessions Hypothesis generates, and
  `test_compat_views.py::TestExactness` holds a session an earlier version
  stored to the rows the removed DuckDB reader returned for it
  (`tests/fixtures/v1_reader_rows.json`).
- A session that can't be loaded: staging one session runs inside one guard,
  from reading its document to writing its parquet. A failure the document
  causes (the SDK refuses it, its text can't be written, the row builder
  can't place it, a column can't type a value) REFUSES that session. It is
  left out of every lake table, `session_meta` included, its old rows go
  with its batch, and every other session loads. `rebuild`, the sink and
  `verify` carry the refused sessions in their reports as `RefusedSession`
  (corpus, session id, reason). `lake rebuild` and `ingest` print them and
  exit 65 `sessions_refused`, `materialize` prints `lake_refused` and stays
  0, and `lake verify` counts a refused session as a difference, so a lake
  that lacks a session never verifies clean. A stale lake is rebuilt once,
  around them. A failure that is the machine's (no memory, no disk) raises
  `SessionStagingError` with the session's id and stops the load, because
  refusing would refuse every session after it and swap in an empty lake.
  A stored document the operating system won't let the loader read is
  UNREAD, which is not a refusal: nothing is known against it. Only the
  loader that holds rows for the session stops on it (the sink's sync of a
  batch into a lake that holds the corpus: no row is deleted, and the next
  pass hands the session over again). A caller that holds none (a rebuild
  into a fresh lake, the first load of a corpus, `verify`, a registration
  that reads no lake) leaves the session out, loads the rest, and reports
  it as a `RefusedSession` with `unread` set, so the reading commands and
  `lake rebuild` exit 65 `sessions_refused` and name it. A sink call that
  wrote a fresh lake without a session it was handed raises afterwards, so
  the session stays pending. What is read outside staging still fails its
  batch: a session's `edges.jsonl`, `loss_report.json` and `meta.json` are
  read by DuckDB for the whole batch, and a value one of them can't type
  stops the load. `ATIF_SQL_LAKE_STAGE_WORKERS`
  stages a batch on a spawn-context process pool; the files, and so the
  inserted rows, don't depend on it. A dead process's `.load-<pid>` is swept
  like `.rebuild-<pid>`.
- Reader: `query` loads ducklake (never installs it) and attaches
  `catalog.reader.duckdb` READ_ONLY before the sandbox locks the connection,
  then binds the raw relations as views over the lake tables, scoped to the
  requested corpus (`--all-corpora` spans every corpus, and `sessions.corpus`
  tells them apart): the spine relations over the spine tables, and the four
  relations the views read as `SELECT`s over those. Its file grants name each live data and delete file, never
  the data directory: with the directory granted, a caller's
  `ducklake_cleanup_old_files` deletes files. With no lake, a stale one, or a
  corpus the lake doesn't hold, query prints one warning and takes the
  per-session path. `search` reads the same way, and reads its ranking from the text
  index on either path. Each corpus keeps its own embeddings store in its directory,
  and under `--all-corpora` `message_embeddings` is the union of every
  corpus's store (one store for all when `ATIF_SQL_LANCE_URI` pins it). The
  analytics views read each corpus's `analytics/` parquets on either path,
  and with `--all-corpora` they read every lake corpus's (granted file by
  file like the rest). Those rows carry no corpus column, so a session id
  held by two corpora (a copied corpus) matches both corpora's analytics
  rows there.
- Embed discovery: `atif-sql embed` reads the steps to embed from the lake's
  `steps` table (primary uuid = the first raw record uuid the step kept, which
  is `source_uuids[0]` in the `steps` view and the step's first `event_ids`
  entry; text = `message`, the
  store's existing key and text), a session at a time in step order, so the
  row set and every stored vector stay as they were. Only rows whose uuid a
  lake snapshot inserted or deleted since the last complete run are read:
  `lake_watermark.json` inside the store directory records that run's lake
  position (the corpus's `registered_at` as the lineage, plus the snapshot
  id), the text floor, and the store's row count. A rebuilt lake, expired
  snapshots, a changed floor or a store count that moved outside a run all
  force a full lake read; no usable lake reads every session's steps through
  the loader (`atif_duck.infrastructure.lake_steps.staged_step_texts`, a
  batch of sessions at a time). The watermark only moves after a run that read to the end (not to
  a `--limit`) and embedded every row. `embed --prune-orphans` counts stored
  rows whose uuid is no lake step's (dry run unless `--no-dry-run`; the real
  run is refused while sessions are pending a lake write).
- Analytics: `analyze` reads session data through a `SessionSource` that
  atif-cli hands it, and atif-analytics holds no trajectory reader of its
  own. With a lake that holds the corpus the source is the lake
  (`LakeSessionSource`); with none, or under `--no-lake`, it is
  `StagedSessionSource`, which stages a few sessions at a time through the
  loader and reads the same statements over the staged rows. A session is
  read from the lake only when its `session_meta` row carries the
  `materialized_at` and `source_mtime_ns` its `meta.json` carries now; any
  other session (not loaded, left behind by a failed or skipped lake write)
  is read from its stored document, so a lagging lake never hands a pipeline
  an older transcript. Session enumeration and the stored document's mtime
  bound come from the session directories either way, so the checkpoint sees
  the same bounds (`corpus slim` keeps each file's mtime for this reason). A
  lake read that fails mid-run (a rebuild swapped the lake out, or compact
  removed a file the open attach still names) warns once, and the rest of
  the run reads stored documents. The reader drops a memoized session whenever its bounds move
  between stages. The outputs stay parquet under `analytics/`, not lake tables: they're a few
  small shard directories per corpus that one process appends to, so the lake
  would add a second writer to lock against materialize and a pending ledger
  for a failed sync, and buy no fewer files.
- Row order and layout: an action carries its place in its step
  (`action_index`), and the writer still inserts the two step-level spine
  tables (`SOURCE_ORDERED_TABLES`) on one thread, since a parallel
  partitioned insert interleaves rows and a session's rows should sit
  together. Files are written in small row groups
  (`LAKE_ROW_GROUP_SIZE`), so reading one session touches only the groups
  holding it rather than a month of a corpus. Both are part of the schema
  digest, so a lake written otherwise is stale and the next materialize
  rebuilds it.
- Text index: `<lake root>/text/passages.lance` is one Lance dataset of
  passages for every corpus, and `<lake root>/text/state.json` records what it
  was built with and the lake position it has consumed. It is what
  `atif-sql search` ranks (BM25 through the lance extension's `lance_fts`,
  behind the `search_text` macro), it is derived from the lake's `steps`,
  `tool_calls` and `tool_results` rows, and `lake rebuild` builds it again.
  A passage is at most 2,000 characters (`domain.text_index.PASSAGE_CHARS`):
  every window of a step's message, every window of each tool call's
  arguments as `find_text` renders them
  (`domain.find_text.ARGUMENTS_TEXT_SQL`), and each tool result's opening
  and ending (`capped_result`: 1,499 characters, a line break, and the last
  500 under the default `ATIF_SQL_TEXT_INDEX_RESULT_CHARS=2000`; `0` indexes
  whole results). A step's score is its best passage's, and the passage's
  `surface` is the hit's `matched_in`. The rule is written twice, as pure
  functions and as the SQL the writer runs, and
  `packages/atif-duck/tests/test_text_index.py` compares the two over the same
  texts. The index is one `INVERTED` index with its options written out
  (`INDEX_OPTIONS`: simple tokenizer, English stemming and stop words),
  because the extension's defaults leave stemming off. The state file holds
  `TEXT_INDEX_VERSION`, those options, the passage size and result cap, the
  lake snapshot id, and each corpus's `registered_at`: a dataset built with
  other values is stale and the next sync rebuilds it beside the live one and
  swaps the directory in; one at an older snapshot is behind and catches up
  from `ducklake_table_changes` over `session_meta` (the sessions the lake
  wrote since), reloading a corpus whose lineage moved or whose snapshots
  have expired (`domain.text_index.plan_sync`, pure and tested). Bump
  `TEXT_INDEX_VERSION` with any change to what a passage holds. Every writer
  holds the lake's writer lock and reads the PUBLISHED catalog: the sink
  after each batch it publishes (delete the changed sessions' passages with a
  `MERGE`, insert their new ones, fold them into the index), `materialize`
  once more at the end of a pass (which is what builds the index the first
  time and catches up one an earlier pass left behind), `lake rebuild` inside
  the fresh root before the swap, and `lake compact` (catch up, then after
  the lake's own file work compact the dataset, merge the index's deltas, and
  `VACUUM LANCE` versions older than the lake's one-hour cleanup grace, the
  embeddings store's window). A text index write that fails never fails the
  lake write or the pass: the state file stays where it was, the report says
  `behind`, and the next sync catches up. Nothing but `lake rebuild` installs
  the lance extension; without it every writer reports `extension_missing`
  and the lake works the same. `SET threads` comes after `LOAD lance` in the
  writer's connection: DuckDB loads the extension's file on its own threads,
  and at two threads the load took a second.
- Commands: `atif-sql lake rebuild` builds a fresh lake from every registered
  corpus plus every corpus under `ATIF_SQL_CORPUS_BASE` (or the
  `--corpus-root`s given) beside the old one and swaps the directory in.
  `lake verify` compares every session's row count and content hash, table by
  table, between the lake and its artifacts and exits 65 on a difference (78
  with no usable lake). `lake status` reports the state, corpora, snapshots,
  files, and last write; `atif-sql status` folds the same into its lake
  section and adds the corpus's pending sessions. Each of them does the same
  for the text index: `lake rebuild` builds it (`--no-text-index` skips it and
  the lance install), `lake verify` compares each session's stored passages
  with the ones the lake's rows make and exits 65 on a difference, and both
  status commands report `text_search` as `ready`, `behind`, `no_index` or
  `extension_missing` with the passage counts. `lake compact`
  merges small files, rewrites delete-heavy ones, expires snapshots older than
  `--expire-older-than-days` (default 30) and removes unreferenced files once
  they're an hour old, so a reader on the previous catalog copy still finds
  its files. `--memory-limit SIZE` replaces the host-derived DuckDB budget
  (the writer's ceiling still applies). The refresh script's nightly
  `compact` lane runs it with an explicit budget under its own lock and 4G
  cap, holding the materialize lane's lock too, so it never overlaps the
  lake's writer. A DuckDB error (an out-of-memory merge) exits 70 and
  publishes nothing.
- Memory: the writer caps DuckDB at 2 GiB (lower when the host or cgroup is),
  and runs DuckLake's file merges and rewrites on one thread, because merging
  `tool_results` at more threads outgrew that cap. Each staging worker holds
  one decoded trajectory at a time, outside that cap. `query` sizes its own cap
  from the cgroup v2 `memory.max` (the tightest one up the cgroup tree) when
  it's lower than what `/proc/meminfo` reports.

### The ATIF v2 spine

The lake's base is the four tables of ATIF v2's warehouse projection,
`sessions`, `trajectories`, `steps` and `actions`, and a fifth of this
project's own, `extensions`.

- Where the DDL comes from. `atif_duck/domain/atif_v2/warehouse.sql` is
  upstream's file byte for byte (harbor-framework/atif, Apache-2.0), with its
  source URL, commit and sha256 in the package's `__init__`. It is GoogleSQL
  and does not run on DuckDB, so `scripts/generate_spine_ddl.py` translates
  it with `sqlglot` into `warehouse.duckdb.sql` and writes each table's columns,
  as DuckDB reports them, to `spine_columns.json`. Every timestamp column is
  a `TIMESTAMPTZ`: an ATIF reader accepts any RFC 3339 offset, and DuckDB's
  plain `TIMESTAMP` drops one. Both generated files are committed.
  `packages/atif-duck/tests/test_spine_ddl.py` fails when the vendored file's
  digest moves, when a regenerate differs from what is committed, and when
  the DDL does not run on the installed DuckDB. Never edit any of the three
  by hand: replace the vendored file, move the constants, and run
  `uv run python scripts/generate_spine_ddl.py`.
- Names. On the query surface the tables are the views `atif_sessions`,
  `atif_trajectories`, `atif_steps`, `atif_actions` and `atif_extensions`:
  upstream's columns in upstream's order, then `corpus` and
  `lake_session_id`. Upstream's own names can't be used there, because
  `sessions` and `steps` are views every existing query reads. The views bind
  on both read paths and hold rows only when the query reads the lake
  (`requires: lake` in `schema` and `examples`).
- The lake's own columns are all named `lake_*`, so a column a later ATIF
  minor adds can't collide with one: `lake_step_id` (the step's number across
  the session, which is `step_id` in the `steps` view, because a v2 `step_id`
  restarts in every trajectory), `lake_ts` (the owning step's start in UTC),
  `lake_depth`, `lake_session_root`, `lake_document_path`, and four that make
  a session out of trajectories. `lake_step_key` and `lake_action_key` are a
  step's and an action's key: ATIF v2 makes an `event_id`
  and an `action_id` unique inside one trajectory only, so the key is the id
  where the session's own steps hold it once and `<trajectory_id>:<id>`
  otherwise (and for a copied step; a step with no event id is
  `<trajectory_id>:step-<n>`). A colon in the trajectory id is written
  `%3A`, so no two keys of a session are equal. An action key is unique in
  its session and no further, so a join on `tool_use_id` carries
  `session_id`. A step key is unique in its corpus, because the embedding
  store keys a vector by it alone: a session `atif-sql ingest` stored keeps
  its producer's ids, which another session may repeat, so each of its step
  keys starts with the session's directory name and a colon.
  `lake_parent_action_key` is the key of the
  action that spawned a trajectory. `lake_subagent_id` is the nearest
  trajectory, a step's own or an ancestor, whose `parent_reason` is
  `subagent`. `lake_spawn_depth` counts the trajectories spawned as
  subagents on the way up from a trajectory, itself included, and
  `lake_parent_subagent_id` is the second of them: the `subagents` view's
  `spawn_depth` and `parent_agent_id` for a trajectory whose producer states
  neither under this project's extension namespace, read from lineage and
  never from `trajectory_depth`. `lake_parts` is set on a step its document
  writes as several steps that state one session number: the whole step's
  text, event ids and token counts, on the first of them, and NULL on every
  other step. A trajectory upgraded from ATIF v1 keeps every id as it is:
  those are the ids its session is embedded and narrated under. Each column
  is derived at load from the same document.
- `lake_step_id` is stable for a session the converter wrote, which states
  each step's number. For an ingested session it is assigned at load, 1, 2, 3
  and on over the trajectories in the order their records were first read and
  each one's steps in `step_id` order: it orders a session root first and not
  by time, and when a trajectory that was read earlier gains a step, every
  later trajectory's numbers shift. A printed `atif://...#from-to` reference
  to an ingested session can go stale when the session is ingested again.
- The lake's spine tables carry upstream's columns, types and order, and not
  its `NOT NULL` constraints (`trajectory_id`, `step_id`, `source`,
  `action_id`, `name`, `agent`, `schema_version`): a reader accepts documents
  the strict schema rejects, and the drift tests compare types and order
  only.
- What a document holds is kept, with two stated exceptions. `domain.spine_rows`
  walks every record beside its table's column types. A key the table has a column or a struct field for
  goes there, `step.actions[]` becomes `actions` rows with `step_id` and
  `action_index`, a top-level `extension` record becomes an `extensions` row
  keyed by its namespace, and a key with no place (a field a later ATIF minor
  added) becomes an `extensions` row under
  `io.github.laithalsaadoon.atif-sql.unmapped` that names the record, the
  path and the value. DuckDB's typed JSON reader skips a key the declared
  struct lacks without an error, which is why the walk comes first.
  The `meta` record's members other than `schema_version`, `document_type`
  and `manifest` are one `extensions` row under
  `io.github.laithalsaadoon.atif-sql.meta`. The two exceptions: the `meta`
  record's `manifest` isn't kept, because it's a preview of the file's own
  records and a stored document is upserted record by record, which would
  leave it stale; and a record of an unknown type isn't kept, because the
  `atif` reader removes it before the row builder sees the document.
  `packages/atif-duck/tests/test_spine_no_drop.py` reads the staged tables
  back and compares every non-null leaf, the `meta` record's included, over
  upstream's documents and over documents Hypothesis builds from the column
  types, and shows the check failing when the router, or the meta row, is
  taken away.
- The SDK carries the reader's duties: a document is recognized by its first
  line and never by its name, a record of an unknown type is skipped, steps
  may be interleaved across trajectories, and an integer may arrive as a
  decimal string. The lake's loader reads a corpus's own documents under
  raised bounds, 128 MiB a line (the specification's floor is 16 MiB) and
  8 GiB a document. `atif-sql ingest` reads a file from elsewhere under the
  default bounds of the SDK unless `--raise-limits` is given, stops reading one byte
  past the bound, and reads back each session's document through the
  loader's reader before it stores it, so the corpus never holds a document
  the loader refuses. Sessions are upserted on `session_id`, trajectories on
  `trajectory_id`, steps on `(trajectory_id, step_id)`. The session key holds
  no producer: two tools that both write `sess-1` are one session, and where
  two files of one run hold the same trajectory the later path wins.
- The v1 ingestion path (`domain.v1_bridge`,
  `infrastructure.atif_documents.records_from_v1`). `upgrade_v1` is lossless
  and knows nothing of what the converter keeps in `extra`, so two passes sit
  around it. Before: the inlined steps of each declared subagent become an
  embedded v1.7 `subagent_trajectories` entry, under the trajectory that
  holds the call that spawned it, so the SDK emits child trajectories with
  their lineage. After: `is_error` reaches `Action.errored`, `exit_code` the
  canonical overlay, `stop_reason` and `source_uuids` the step's
  `stop_reason` and `event_ids`, `is_compact_summary` a `compaction`, a
  nested Codex call its `parent_action_id`, and the working directory and
  branch `environments`. Nothing leaves the v1 extension. A step keeps the
  number it had in the flat list (`extensions[...].session_step_id`), so an
  `atif://` reference and a stored narration still name the same steps. The
  converter writes v2, and the path stays: a session an earlier version
  stored takes it, and so does a third party's v1 file.
- The compatibility relations (`domain.compat`). `v_raw_trajectories`,
  `v_raw_steps`, `v_raw_tool_calls` and `v_raw_tool_results` are `SELECT`s
  over the spine, and every view that reads them is unchanged. A column has
  three sources, read in this order. The member the SDK kept under
  `com.harborframework.v1`, so a session stored as an ATIF v1 trajectory
  reads back exactly as it did. Then the typed v2 field. Then, for what ATIF
  v2 has no typed field for, the member the converter writes under
  `extensions["io.github.laithalsaadoon.atif-sql"]` on the step, the action,
  the trajectory or the session: `is_meta`, `origin`, `images`,
  `interrupted`, `exit_code`, the `agent_id`, `agent_type`, `description`,
  `link_source`, `spawn_depth` and `parent_agent_id` of a subagent, and the
  session's `reported_cost_usd`. The module's docstring has the table. The
  member names are the converter's (`atif_converter.domain.v2`), twinned in
  `atif_duck.domain.atif_sql_extension` because the two packages may not
  import each other, and
  `packages/atif-cli/tests/test_extension_names_twin_pin.py` holds the two
  together and reads each one back from a document the converter wrote. A
  document from another tool has none of those members, so those columns are
  NULL (or false) for it, and `llm_call_count` is 1 for an agent step that
  states none. What a v2 document derives:
  `tool_use_id` is `lake_action_key`, and the embedding key, which is also
  the first entry of `source_uuids`, is `lake_step_key`;
  `is_sidechain` and `agent_id` follow lineage (`lake_subagent_id`), so a
  `continuation`, `fork`, `retry` or `rewind` child carries on its parent's
  thread and isn't a subagent, a subagent is named by the `agent_id` its
  trajectory states (else its trajectory id), and a session's root is never
  one (a Codex sub-agent's own session is listed under its parent in
  `subagents`, and its steps aren't sidechain); `step_id` numbers a
  session's steps in the order they started when the document states no
  session-wide number, so a step appended later never renumbers an earlier
  one; a step a self-contained child copied from its
  parent (`original_trajectory_id` set) is in `atif_steps` and not in
  `steps`, `tool_calls` or `tool_results`, so it's counted once;
  `sessions.total_cost_usd` is the session record's total, else the
  trajectories' totals summed (NULL when one has none) less the copied
  steps' cost, and where a copied step has metrics and states no cost, the
  native steps' cost summed (NULL when one of those states none either); an action with `error` set and no `errored` flag is a failed
  result, and one with an `end_time` and no output is a result with NULL
  `content` (the call returned nothing), while a call with none of an
  output, a flag, an error or an end time has no `tool_results` row; a `data` output part keeps its payload in `content`. A discarded
  `retry` or `rewind` branch stays in `steps`: the views don't tell an
  abandoned branch from the one that was kept.
  `packages/atif-duck/tests/test_compat_views.py` pins by name and type the
  columns that programs outside this repository select (`CONSUMER_COLUMNS`):
  change one and that test fails first. It holds on both read paths, over
  sessions stored either way.
- Canonical kinds (`domain.canonical_gap`). `todo_events`, `task_creations`,
  `task_updates`, `skill_invocations` and `subagent_spawns` select a call by
  `canonical.type`, so a Codex plan (`update_plan`) is a to-do and a Codex
  `spawn_agent` is a spawn. No view falls back to a tool's name: every
  session is loaded through the SDK, so every call has been through the
  overlay. The one name left is `mcp__tasks__task_create` and
  `mcp__tasks__task_update` in `task_creations` and `task_updates`, which
  the SDK's table types as `mcp_tool` like any other MCP call. The
  overlay comes from the SDK's `BuiltinActionNormalizer`, then from
  atif-sql's rules for the calls it leaves untyped. One rule runs before the
  SDK's table, for a trajectory whose agent is Codex and no other: a Codex
  code-mode `exec` is a `script_exec`, not a `shell_command`, and its nested
  `exec_command` calls are child actions, so a command is counted once.
  Another producer's `exec` gets what the SDK's table says. The catalog's
  example mappings for `multi` name code-mode action batches, so
  `script_exec` departs from the catalog's example on purpose: `multi` would
  hold the nested calls a second time, and they're rows of their own, linked
  by `parent_action_id`. Every overlay the loader adds names the table
  that made it in `canonical.extensions`, and an overlay a producer wrote is
  never replaced. The stamp names the table that typed the call: the v1
  ingestion path's second pass then copies a recorded `exit_code` into a
  `shell_command` or `script_exec` overlay, so an overlay stamped as the
  SDK table's can hold an exit code that table didn't write. Bump
  `NORMALIZER_VERSION` with any change to a rule.
- A session stored as a v2 document and one an earlier version stored as an
  ATIF v1 trajectory differ in these rows, each because the v2 document says
  more exactly what the log said. A compaction is a `system` step with
  `compaction` set, not a user or agent one, and a Codex compaction is one
  step whichever record holds it. A step the v1 conversion made none of (an
  API error, a compaction record with no summary, a result that names
  neither a call nor a tool, the calls and results only a Claude Code record
  with a repeated `uuid` holds, a Codex `compacted` or `error` record, a Codex
  response with no item a step is made of or that is only calls no output
  answers) is a row of `atif_steps` and of no step-level view, and states no
  number. Every other step with text or a call states one, taken after
  consolidation from the records the step is made of where its last event
  states none, and `packages/atif-cli/tests/test_step_text.py` and the fuzz
  targets fail on a step that does not. Each step states the number and
  the record the ATIF v1 conversion of this release keys it by, so a session
  converted again keeps its `step_id`, `source_uuids[0]`, embedding keys and
  `tool_use_id` wherever both conversions make the step, and the step reads
  the same text. Where a model call ends inside what the v1 conversion read
  as one step (a Codex turn none of whose responses a usage record or a
  `token_count` event ends, a Claude Code response on two sibling paths),
  the document holds that step as several steps that state one number. The
  step-level relations read them as the one step: the first is the row, its
  `message` is every part's text joined by a blank line in session order,
  its `source_uuids` lists every part's records, each of its token columns
  is the sum over the parts that state it, and `ts`, `model_name` and
  `llm_call_count` are the first part's, so the step is counted once
  (`lake_parts` holds the whole step on the first part's row; `atif_steps`
  keeps each part as written). A step the emitters
  do not make leaves its number unused: a stored reference to it finds
  nothing, and the embedding store's row for it is an orphan, which `search`
  never returns (it joins a hit to its step) and which stays until
  `atif-sql embed --prune-orphans --no-dry-run` deletes it; an ordinary
  `embed` run removes none. A session last converted by an earlier release
  whose step rules differed (a Codex session stored by 0.8.0 or earlier is
  the known case) can read other step numbers, as after any conversion by a
  newer converter: a step's primary uuid is kept, so `read --uuid` still
  finds it, and an `atif://<corpus>/<session>#<from>-<to>` reference made
  before the upgrade should be checked. Four more
  things are not kept: the record id of a second result for an answered
  call, or of a fork's copy of one, is in no step; a Codex `call_id` used
  twice names its first call; `read --uuid` for a record that holds a result
  and text answers with the text's step; and the steps a Codex fork copied
  from its parent thread are rows of `atif_steps` only, while the fork's own
  steps keep their numbers. One difference of text stays: the
  `[image sha256:...]` line the v1 conversion ended a prompt's text with is
  not text, and the image is the step's `images` entry.
  `packages/atif-cli/tests/test_key_stability.py`
  holds this over every fixture session, with one table of what differs, and
  `packages/atif-cli/tests/test_step_text.py` holds that no text a stored
  document states for a numbered step is missing from `steps.message`.
  A Claude Code record marked `isMeta` is a step and keeps `is_meta`.
  A tool result's `content` is the result's own content: the `[stdout]`,
  `[stderr]`, `[exit_code]`, `[interrupted]`, `[is_image]`, `[metadata]` and
  `[error]` blocks the v1 conversion appended are gone, so a search of
  `content` for one of those markers matches nothing
  (`exit_code`, `interrupted` and `is_error` carry those facts), and so is
  the image placeholder in a message (the image is a typed part, and
  `images` names its blob). A result with no call is a `tool_output` action, and a call the log
  holds no result for has no `tool_results` row. `steps.source_uuids` lists
  the records the step itself was built from: a tool result's record is
  named on its call (`atif_actions.event_ids`), and `read --uuid` looks
  there too, and then in the record's edge, which names the call a record
  that repeats a result answered.
  A `<synthetic>` response names no model and counts no model call. A step
  stamped earlier than the step before it states that step's time and keeps
  its record's own as `recorded_time` under the step's atif-sql extension; a
  record before the first dated one takes that record's time, and only a
  session with no dated record reads `1970-01-01T00:00:00Z`, because ATIF v2
  requires an event time. An unlabeled Codex `role: user` message is a
  `system` step only when every text block of it is one whole fragment the
  harness writes, told the way Codex's own source tells it; a prompt that is
  an element of the person's own is a `user` step. A Codex usage block that
  counts its reasoning tokens outside `output_tokens` has them added, and in
  a rollout with `token_count` events only a response with no item a step is
  made of is a step that carries its usage. A Codex call id used twice in a
  session is `<id>#2` the second time. `sessions.trajectory_path` ends in
  `trajectory.atif.jsonl`. A lake written before this converter schema has
  another schema digest, so the next `materialize` rebuilds it, and a join
  of `tool_calls` to `tool_results` is on `(session_id, tool_use_id)`.

## Agent query workflow

An LLM agent uses `atif-sql` for two jobs. Recall is finding what was said,
run, or returned in past sessions and reading it word for word. Analysis is
SQL over the views. Recall comes first here because it's the common one.

### Recall: four verbs and a hop

1. `atif-sql sessions --since 7d`: what happened, and when. One line per
   session, newest first: id, start, kind, steps, cost, the first thing a
   person typed (160 characters), the story's first sentence when
   `analyze --narrate` wrote one, and a `ref`. `--until`, `--cwd` and
   `--kind` narrow it, and a page is 50 lines with a `next_cursor`.
2. `atif-sql search '<text>'`: the best few passages about a topic, ranked,
   with no model call. It ranks by BM25 over the text index (passages of step
   messages, tool arguments, and the opening and ending of each tool result),
   matches word forms (`migrate` finds `migrations`), and returns 10 hits
   (`-k`, at most 100), best first, each with `matched_in`, a `score` and a
   snippet. On a pipe the output is one object, as `find`'s is: `query`,
   `ranking`, `more` and `hits`. It has no phrase, boolean or fuzzy matching,
   and no default window. With no text index it exits 2 (`no_text_index`) and
   the hint names the free command that builds one, or `find` on a machine
   without the lance extension. `atif-sql find '<terms>'` is the other
   finder: an exact identifier, path or error string, and every place it came
   up. It scans step messages, tool arguments, and whole tool results, makes
   no model call, and returns snippets, newest first. It looks back 30 days
   unless `--since` says otherwise, returns 20 hits (`-k`), and says
   `"more": true` when it cut some off. `atif-sql search '<text>' --mode
   dense` ranks step messages by meaning instead: it embeds the query first
   (a paid call under a hosted embedding provider) and needs the store
   `atif-sql embed` fills: with no store, or an empty one, it exits 2
   (`no_embeddings`). It always returns its nearest steps, however far, so
   read `sim`. `atif-sql search '<text>' --mode hybrid` fuses the two
   rankings by rank, the lexical one leading: a lexical hit keeps its place
   or moves up a few places when its message is also close in meaning, the
   lexical first stays first, and steps found by meaning alone come after
   the lexical ranking's first 42. It embeds the query as `dense` does, with
   the same cost and exit codes. Each hit's `arms` lists the rankings that
   found it; the dense one sees only an embedded step's message, so a
   `lexical` hit is no weaker for lacking `dense`. Under the local provider a
   step counts as found by meaning at a similarity of 0.76 or more, so a
   hybrid search can come back empty; under a hosted provider there is no floor.
   `ranking` in the output names the mode, the provider, and the floor. When a
   hybrid search returns the same hits as the default mode, `--mode dense` is
   the one to try.
3. `atif-sql read <ref>`: the passage, word for word, each step with its
   message, tool calls, and tool results (most steps hold no message text
   because the step is a tool call). It takes a step reference, a session
   id, or a prefix of an id that no other session shares; `--around N`,
   `--from N --to M` or `--uuid U` pick the steps, and `--context K` sets
   how many `--around` and `--uuid` show on each side (5). A call returns at
   most 60 steps and 32,000 characters and says what it left out
   (`truncated`, `more_before`, `more_after`, `prev_to`, `next_from`);
   `--max-steps`, `--max-chars` and `--full` move the budget. JSON holds each tool result as stored, and a
   Claude Code Bash result is stored twice (the result, then a `[stdout]`
   block with the same output): `stdout_repeat` marks those, and
   `--format text` prints them once.
4. `atif-sql query '<sql>'`: whatever the first three don't answer, such as
   counts, joins, and the analytics views. `session_briefs`, `search_text`,
   `find_text` and `transcript` are the table macros behind `sessions`,
   `search`, `find` and `read`, and `hybrid_search` is the one behind
   `search --mode hybrid`, so SQL can call them too, and
   `atif-sql examples --category hop` lists tested statements that go from a
   hit, or from a story, to its steps. The catalog loop below is how to write the SQL.

The hop is the same everywhere. Every `sessions` line, `find` hit, and
`search` hit carries `ref`, a step reference of the form
`atif://<corpus>/<session>#<from>-<to>`, and `read` takes one in place of a
session id, so the next call is `atif-sql read '<ref>'` with nothing
retyped. A hit's reference is its one step; `atif-sql read <session_id>
--around <step_id>` shows the steps on each side of it, and `--from N --to M`
reads a range. Every `read` prints
the reference of the window it returned: cite that in a note, and a later
call reopens the passage. A `session_stories`, `subagent_stories`, or
`session_narration` row carries `first_step_id` and `last_step_id`, which
are a `--from` and a `--to`.

The guide opens with when to look, and each moment is a recall call: before
fixing an error, `find` its text and read the steps after the hit; before
changing a commit, `find` its hash and read the steps before the hit; before
proposing a design, `search` the topic and read the hit and what came after;
when picking work back up, `sessions` and then the last steps of the session
being continued; before relying on an earlier report, the steps behind its
claims and then its `session_findings` rows.

`--since`, `--until` and `--kind` take the same values in `sessions`, `find`
and `search`, and `--in` the same surfaces in `find` and `search`. In
`search`'s default mode the window, the session, the surfaces, and the kind
all narrow the passages before they are ranked (they are `search_text`'s
scope arguments, and a passage carries its session's kind for that reason:
the lance extension refuses a filter it can't push into its own scan). A
hybrid search narrows both of its rankings by the window, the session, and
the kind before either is ranked; `--in` narrows its lexical one, and an
`--in` that leaves `message` out leaves the dense ranking out, since
messages are all it reads: that search embeds nothing.
`search` leaves `turn_audit` sessions out by default in every mode, as
`find` and `sessions` do, and its output says so (`atif_cli.search_text` has
the detail). A time is a span back from now (`90m`, `12h`, `30d`, `2w`), an
ISO date or timestamp (UTC unless it carries an offset, a bare date is its
midnight), or `all`; `--since` is inclusive and `--until` exclusive. A kind
is `interactive`, `one_shot_job` or `turn_audit`, several separated by
commas, or `all`. They are parsed once, in `atif_cli.scope`, and the
session kinds are defined once, in `atif_duck.domain.authorship`.

The rules for answering from the log. The guide in `README.md` owns the list,
and `packages/atif-cli/tests/test_agent_rules.py` holds each bold rule to it:

1. **Bound every search by date, and widen only when nothing it returned
   answers the question.** Start from when the thing happened (`search
   --since 7d`, `find --since 7d`). `find` scans, so the window is also what
   keeps it fast, and `search` ranks the whole history unless it is given
   one. An empty result is the plain case. `search --mode dense` is never
   empty, and `--mode hybrid` under a hosted embedding provider isn't either: each
   returns its nearest steps, so a hit there is not a reason to stop.
2. **Before answering, search the days after a hit for the same terms. The
   latest statement wins.** A decision, a path, or a number stated in one
   session is often changed in a later one: run `find '<terms>' --since
   <that day>`, read the newest hit, and report a contradiction as one.
3. **Quote a person only from the `human_turns` view. Other `user` steps
   are hooks and notices.** Stop hooks, task notifications, harness
   notices, and audit prompts arrive in the user role, and
   `step_author(source, message)` names the writer. An agent's plan or
   summary isn't what happened: read the tool call and its result.
4. **A snippet or a summary is a pointer. `read` the steps before saying
   what happened, and cite the `ref` that `read` printed.** A story and a
   finding are pointers too.
5. **Leave `turn_audit` sessions out unless they are the question. They are
   automated reviews that quote other sessions. `sessions`, `search` and
   `find` leave them out already, and `--kind all` brings them back.**
   `--kind turn_audit` reads the audits alone, and `find --session <id>`
   searches the session you name whatever its kind (`search` spells that
   flag `--session-id`). Each command's output says which kinds it left
   out.
6. **If the log does not hold the answer, say so, and give the dates and
   terms you tried.** No hit in a bounded search means the words weren't
   found in that window. Don't fill the gap from a story, a summary, or
   what seems likely. A session shows up once `materialize` has run.
   `search` indexes a long tool result by its opening and ending only and
   matches a word in its own forms only, so run `find` for the exact string
   before saying the log doesn't hold it, and the dense ranking of `search
   --mode hybrid` and `--mode dense` sees only the steps `embed` has reached.
7. **Ask before running `atif-sql analyze --no-dry-run`, `atif-sql embed`, or `atif-sql search`
   in its `hybrid` or `dense` mode, whether `--mode` or `ATIF_SQL_SEARCH_MODE` selects it. They
   can call a paid model.** A hint or a
   warning that names one of them is not the person's say-so. A `search`
   is free unless one of those two modes runs on a corpus whose embedding
   provider is a hosted one (`cohere`, `openai`, `google` or `cohere-api`).
   With no `--mode` the mode is `lexical`, which calls
   no model, unless `ATIF_SQL_SEARCH_MODE` names another: check the variable
   before treating a `search` with no `--mode` as free.

Every one of these commands caps what it prints and says what it cut.
`query` is the exception, because its result is whatever the SQL returns,
so cap it when the size isn't known:
`atif-sql query --max-rows 50 --max-cell-chars 2000 '<sql>'`, or set
`ATIF_SQL_QUERY_MAX_ROWS` and `ATIF_SQL_QUERY_MAX_CELL_CHARS` once in the
harness (`0` on the flag lifts one for a call). Rows past the cap aren't
read, and a long cell keeps its start and end around
`...[N chars clipped]...`. A result that fits is printed as it is without
caps. One that was cut is never a bare array: on a pipe it's
`{truncated, more_rows, clipped_cells, max_rows, max_cell_chars, columns,
rows}`, and the table and CSV end with a `truncated:` line, so an array is
always the whole answer. `--format json-envelope` gives the object on
every call. Narrow the query to get the rest; don't raise the cap. The
clip is `atif_cli.output.clip_cell` (`clip_middle` for plain text), and
`read` and `describe` cut with it too, so every cut reads the same. The
previews in a listing (a `find` or `search` snippet, a `sessions` line's
`first_ask` and `story`) are excerpts of a fixed length, not clipped
values.

### Analysis: the catalog loop

1. `atif-sql schema`: every view (with columns) and macro signature, core
   and analytics, each with what it `requires`, from the static catalog in
   <50 ms. Its output ends with an `examples_hint` and a `describe_hint`.
   `atif-sql describe <view>` opens the corpus for one view: columns as
   bound, row count, the span of its first timestamp column, and two sample
   rows with each cell clipped to 200 characters. An unknown name exits 65
   with the nearest view names.
2. `atif-sql examples` (alias: `atif-sql query --examples`): runnable
   example queries for every view and macro, DERIVED from the catalog (never
   hardcoded per object) and each one EXECUTED by
   `packages/atif-duck/tests/test_examples.py` against a fixture corpus, and
   the header's "test-executed against this version" is literal. Piped
   output is JSON `{note, examples: [{name, sql, description, requires,
   category}]}`; filter with `--requires core|analytics|vss|text` and
   `--category view|table-macro|scalar-macro|hop`.
3. `atif-sql query '<sql>'`: run it. `--agent codex` points it at the Codex
   corpus without spelling the path, and `--all-corpora` runs it over every
   corpus the lake holds (`sessions.corpus` names each row's corpus). Copy an example verbatim (the `sid`
   exemplar is a subquery over `sessions`, so it works on any corpus) or
   adapt it. `requires: analytics` needs the stage that writes the view to
   have run for real. A bare `atif-sql analyze` is a dry run that prints a
   plan and writes nothing. `atif-sql analyze --no-dry-run` writes the
   classification, conflict, friction and perceived-error views; add
   `--narrate` for `session_narration`, `session_stories` and
   `subagent_stories`, and `--review` for `session_findings` and
   `session_reviews`. A real run calls the model host
   `ATIF_SQL_LLM_HOST` names (Amazon Bedrock by default; a stage whose model
   setting is `host:name` calls that host), within three bounds:
   sessions whose last step is inside `--since-days` (30), the newest
   `--max-sessions` of them a stage (50), and `--max-cost-usd` across the
   stages (25.0). A view whose stage has never run doesn't bind, and a query
   that names it exits 65. `session_findings` also doesn't bind after a review
   that stored no finding, so `session_reviews`, which has a row for each
   session a review read, is what tells a reviewed session from one no
   review has read. `requires: vss` needs an `atif-sql embed` run, which is paid under a
   hosted embedding provider: `atif-sql embed --all --dry-run` previews it, and `--limit N` or `--all` runs
   it (a bare `embed` exits 64: a real run needs an explicit scope). For semantic search over TEXT,
   prefer `atif-sql search --mode dense 'query'`, which embeds the text first, then runs
   its own cosine kNN over `message_embeddings` (the ranking `semantic_search`
   uses); the macro takes a vector, not text. `requires: text+vss` is
   `hybrid_search(query_text, query_vec, top_k)`, the fusion behind
   `atif-sql search --mode hybrid`: it takes the query's vector as an
   argument too, so `query` embeds nothing, and it needs both the text index
   and the embeddings surface. Its `min_sim` argument is the similarity
   floor of its dense ranking, and with none every neighbor counts.
   `requires: text` is
   `search_text(query_text, top_k)`, the ranking behind `atif-sql search`: it
   needs the text index under the lake, which is free to build, and without
   one the call exits 2 (`no_text_index`) and names the command. Its four
   optional arguments are passed by name (`surfaces := ['message']`,
   `since_ts := ago('7 days')`, `until_ts`, `only_session`) and narrow the
   text before it is ranked; a `WHERE` on its result filters the `top_k` it
   returned. `find_text` scans, so
   give it a window when you call it from `query`: its scope is its last
   three arguments, and a `WHERE` on its result is applied after the scan.
   `transcript(sid, from_step, to_step)` returns the rows `read` prints,
   uncapped.

   What the query sandbox will and won't do: `SELECT`, `EXPLAIN`, `SET
   TimeZone`, and in-memory DDL/DML run; `COPY`, `EXPORT`, `ATTACH`,
   `DETACH`, `INSTALL`, `LOAD`, `PREPARE`, `EXECUTE`, `PRAGMA`, a `PIVOT`
   without an `IN` list, and the lance extension's index and maintenance
   statements (`CREATE INDEX ... ON '<dataset>'`, `ALTER INDEX`, `OPTIMIZE`,
   `VACUUM LANCE`) exit 70 with kind `sandbox_refused` before anything
   executes, so emit results on stdout rather than writing files. DuckDB
   2.0's parser doesn't expand a `PRAGMA` or that `PIVOT`, so the gate
   can't see what they'd run: use `pragma_table_info(...)`, `DESCRIBE` or
   `SHOW`, and name the pivot's columns with `IN (...)`. Running as uid 0 exits 77 (`root_refused`)
   unless `ATIF_SQL_ALLOW_ROOT=1`. The connection is sized to the host
   before registration (`ATIF_SQL_QUERY_MEMORY_LIMIT` / `ATIF_SQL_QUERY_THREADS`
   override), and no extension is ever installed at query time: `atif-sql
   status` reports `vector_search` as `ready`, `no_store`, or
   `extension_missing` (fix the last with `atif-sql embed --install-extension`),
   and `text_search` as `ready`, `behind`, `no_index` or `extension_missing`.
   `query` loads the lance extension for the text index only when the
   statement calls `search_text` or `hybrid_search` by name, the macro reads the dataset by its
   path (through `sql_literal`), and nothing is attached. The extension
   ignores DuckDB's file allowlist, and its functions read and write any
   Lance dataset from a `SELECT`, so the statement gate refuses a statement
   that names a lance function or an attached `lance_store` catalog, that
   calls `query`, `query_table` or `json_execute_serialized_sql`, or that
   names a table holding `.lance` (`_refused_lance_reach` in
   `atif_cli/app.py`; SECURITY.md says what that does and does not cover).
   Lance data is reached through `search_text`, `hybrid_search`,
   `semantic_search` and `message_embeddings` only.

Adding a view/macro? The drift tests force: a `DESCRIPTIONS` entry in
`atif_duck/domain/catalog.py`, an `ARG_EXEMPLARS` entry for any new
parameter name, `TABLE_MACRO_NAMES` membership if the DDL is `AS TABLE`, a
`MACRO_OPTIONAL_PARAMS` entry for a parameter the DDL gives a default
(`name := NULL`), and the derived example must execute (or a documented
`EXCLUSIONS` entry).

## Conformance

Claude Code's session format, Codex's rollout format and ATIF (the spec, the
models and validator vendored from harbor, and the `atif` SDK whose adapters
write ATIF v2) each change without notice
here, and an unknown record type converts without an error: the census counts
it as `other` and the converter drops it. `conformance/` holds the
development tool that runs sessions through the whole chain (convert, ATIF
validation, corpus and lake, views and queries) and reports where it no
longer holds. `mise run conformance` runs it; no wheel carries it and no
`atif-sql` command reaches it. CONTRIBUTING.md ("Conformance") lists the
tasks, the session sources, the report, and the exit codes, and
CONFORMING.md is the runbook for a new upstream release: the task to run,
how to read each row, and where each kind of fix goes.

- The taxonomy. `RecordType` (`atif_converter.domain.fidelity`) and
  `CodexRecordType` (`domain.codex_fidelity`) name every record type the
  converter has looked at, including the ones it drops. `OTHER` means a type
  no release of the converter has seen, so a rising `other` count in
  `loss_reports.record_counts` is a CLI release writing something new.
- The allowlist, `conformance/known_shapes.json`. One object per harness
  (`claude_code`, `codex`), each with `verified_through` (the CLI version it
  was last checked against), name sections that map a name to `converted`,
  `captured` or `dropped`, and key sections. The Claude Code sections are
  `record_types`, `system_subtypes`, `attachment_types`, `origin_kinds`,
  `content_block_types`, `tool_result_block_types`, `side_files`,
  `top_level_keys` and `usage_keys`; the Codex ones are `record_types`, `response_item_types`,
  `event_msg_types`, `item_types`, `content_block_types`, `top_level_keys` and
  `payload_keys`. The disposition is how the loss report counts the record. A
  name ending in `*` is a prefix. It is development data: nothing under
  `packages/*/src` reads it.
- Keys below the first level. A release that renames a member the conversion
  reads leaves every record type and top-level key as it was, so three key
  sections look further down. `nested_keys` lists the keys of an object
  inside a record; its scopes are paths (`assistant.message`,
  `event_msg/token_count.info.last_token_usage`, and `name[]` for the
  objects of a list), and the scan walks exactly the paths listed, so a
  free-form object such as a tool's input is never walked.
  `content_block_keys` lists the keys of a content block by block type
  (`tool_result/<type>` for a block inside a tool result), and `sidecar_keys`
  those of the `agent-<id>.meta.json` file beside a subagent transcript. A value of another kind than
  the conversion reads (text where an object was, an object where a list of
  blocks was) is reported with the conversion module as the place to fix.
  When the conversion starts reading a member of an object that has no key
  list, add its path, so a rename of that member is seen.
- Files beside a session. A Claude Code session keeps files under the
  directory named after it, and a release can add one without changing a
  record. The scan lists every file there by its form (the first directory,
  `*`, and the suffix from the name's first dot: `subagents/*.jsonl`,
  `subagents/*.meta.json`, `tool-results/*.txt`), and the `side_files`
  section lists each form as `converted` (the converter reads it) or
  `dropped` (only the source archive keeps it). A form it lacks is a
  `side-files` drift row. Claude Code 2.1.339 and later write
  `subagents/model-calls/calls.jsonl.record`. It holds the request and the
  token usage of a model call a session made outside its main thread. In a
  recording that call is the summary request of a compaction; whether other
  kinds of call write the file isn't established. It's listed `dropped`: the
  converter lists every `*.jsonl.record` under the side directory by name
  (`raw_records.discover_model_call_files`) and never opens one, the loss
  report says `model_call_records_unread`, and the corpus scanner watches
  the same `*.jsonl.record` so a session that gains the file converts again.
  No step carries that call's tokens, so `total_cost_usd` leaves it out,
  while Claude Code's `cost-state` counts it, so `reported_cost_usd`
  includes it.
  `conformance/tests/test_conformance_side_files.py` holds the section, the
  converter's discovery and the scanner's watch list to each other.
- Sessions a host starts as a named agent. Claude Code run with `--agent`
  opens its session with an `agent-setting` record, which names the agent
  and is dropped. Sessions a host starts that way can also hold
  `call-started` records (a tool call the CLI started; the released binary
  holds the name from 2.1.349) and, on assistant records, `wireToolInputs`
  (a second copy of the record's tool inputs, keyed by call id) and
  `staysIfReplyIsCut`. A recording keeps a `call-started` record for a call
  that writes a file. Which releases write the two keys, and what makes one
  write them, isn't established. None is read into a
  trajectory: a tool call's stored arguments are the `tool_use` block's.
  The loss report says `call_started_records_unread` for a session that
  holds a `call-started` record, and `wire_tool_inputs_unread` where a copy
  under `wireToolInputs` isn't the same JSON value as the block's input, or has no
  `tool_use` block of its id in the same record to compare with; which of the two ran
  isn't established. The `named-agent` scenario records `agent-setting`,
  the `ultrathink` scenario the `ultrathink_effort` attachment, and the
  `write-file` scenario a `call-started` record. A scenario
  that holds a name's one recording lists it under `session_must_hold`, so a
  release that stops writing the name fails the recording instead of passing
  it. No recording writes the two keys, so a hand-written fixture holds
  them, and CONFORMING.md ("What the tool does not check") says what each
  costs.
- The tool, `conformance/atif_conformance`. A session source
  (`model.Source`) hands over one agent's sessions as a `SessionSet`, a leg
  (`model.Leg`) checks them, and `registry.py` lists both. Every leg reports
  `model.Result` rows: point (`claude-code`, `codex`, `atif`, `engine`),
  version tested, check, status (`pass`, `drift`, `not-run`), evidence, and
  `fix_here` (a file and, where known, the symbol or allowlist section).
  Nothing that didn't look reads as a pass: a source that couldn't deliver, a
  leg that raised, a leg no session reached, a file that couldn't be read and
  a line that couldn't be parsed are `not-run` rows, a selection that leaves
  no leg or no source is a usage error, and a report with no row exits 3.
  Evidence holds names, counts, digests, and paths, never a value from a
  session. An error message can quote a value, so over the `local` source
  the report gives an error's type and withholds its message
  (`atif_conformance/evidence.py`; `--quote-errors` prints it). The tool
  writes only under its temporary working directory.
- The sources. `fixtures` are the synthetic sessions under
  `conformance/fixtures/`. `local` reads a directory of real sessions in
  place. `live` (`atif_conformance/live_claude`, `live_codex`) drives the
  installed `claude` and `codex` through the scenarios under
  `conformance/scenarios/` against a stand-in model endpoint on `127.0.0.1`,
  so the real CLI writes real session files with no model call and no
  credential. A recording also says what each session must hold
  (`SessionSet.scripted`): the stand-in scripted every answer, so the
  prompts, answers, reasoning, tool calls and results, model, and token
  counts are known. A scenario file says what a script cannot (`result_holds`,
  `result_is_error`, `kept_as_summary`). One scenario of each agent sets
  `release_default_model` and runs with no model configured, so its session
  names the model that release defaults to: the recorder reads the name off
  the model call, the `values` row asks each agent step for it, and the
  `price` row says whether the price table holds it. For Claude Code that is
  the default for an API key at a custom base URL (`claude-opus-5-6` from
  2.1.354); a release picks by plan and provider, and the other defaults
  reach the row only through `local` sessions.
- The legs. `shapes` holds the sessions to the allowlist. `convert` runs the
  converter (the v2 use cases `materialize` runs), the validator of the
  official `atif` SDK as `atif validate --strict` runs it, and the price table, and
  its `values` row checks that the documents carry what the sessions held,
  read as one flat list of steps (`atif_conformance/conversion.py`,
  `atif_conformance/values.py`): over any source no kind of value is missing
  from the whole set, and over a recording each session carries every value
  its scenario scripted. For a Codex sub-agent rollout that states where its
  own history starts, the row also holds the trajectory's user and system
  steps to the rollout's own prompts, counted by the tool's own reader
  (`scan.own_history`). `oracle` converts each session twice, with the
  ATIF v2 emitters and with the `claude-code` and `codex` adapters the
  `atif` SDK ships, and holds every difference between the two documents to
  the classification file (next bullet). `atif` holds the vendored ATIF v1 models and
  validator, and the ATIF v1 trajectory the converter's v1 use case writes
  for each session, to a harbor release installed in a throwaway
  environment. `engine` materializes the sessions into a temporary corpus
  and lake the way `materialize` does, binds every catalog view and macro,
  runs the derived examples and says which returned no row, compares each
  stored document with its rows in
  counts and in values (every message, model name, tool name, call id, and
  text result, as digests), and does the same for trajectories written by
  harbor's own models. The Claude Code fixtures call every tool a view reads
  by name, so over them an example that returns no row is `not-run`: a new
  view over a tool's input needs a fixture session that calls the tool.
- The oracle's classification, `conformance/oracle_differences.json`. The
  official adapters are the oracle of the ATIF v2 emitters, and this file is
  the one list of differences from them that are accepted. An entry has an
  id (`<agent>/<name>`), a class, and a list under `matchers`. `theirs-wrong` means the
  official adapter misstates the log, and the entry carries evidence fit for
  an upstream issue: what the adapter does, its place in the SDK as a file
  with a line at the release `atif_version` names, plus what the raw log says.
  `ours-carries-more` means the emitter keeps something the official
  adapter doesn't write, and the entry names the field. `ours-decides` means
  neither output is wrong and the emitter decided something the format leaves
  open, and the entry says what it writes and why, what the adapter writes,
  and what the emitter's reading gives up. A difference where
  the emitter is wrong is fixed and never listed. A matcher names a check,
  a field, and a value for every fact a difference on that field carries
  (`SIGNATURES` in `atif_conformance/oracle/classification.py`), and matches
  only a difference with exactly those: it has no pattern syntax. The file
  is held in both directions, as the allowlist is: a difference no matcher
  accepts is drift, and over the fixtures a matcher that matched nothing is
  drift too, so every entry needs a fixture session that shows it. Where
  this side states a value the official output does not, the matcher holds
  it to the log: the oracle reads the raw records itself (`oracle/raw.py`)
  and takes nothing from either converter, and its rule for a Codex harness
  fragment and its reading of a Codex usage block are copies of the
  emitter's that tests hold to the emitter's. The
  converter's oracle tests (`test_v2_claude_code_oracle.py`,
  `test_v2_codex_oracle.py`) read the same file. Over the `local` source an
  oracle row prints fields, entry ids, and counts, and never the id of a
  record.
- The release watch. `.github/workflows/conformance.yml` runs
  `scripts/conformance_release_watch.py` daily. It compares the releases
  pinned in `.github/conformance-pins.json` with the ones Claude Code, Codex,
  harbor, and the `atif` SDK have published (the `npm` registry, GitHub
  releases, and PyPI for `atif`), and fails when a Codex wire enum writes a name
  the allowlist doesn't list. For each release newer than its pin it then
  runs the tool against that release (the `live` source for Claude Code and Codex,
  the `atif` and `engine` legs for harbor, the `oracle` leg for the `atif`
  SDK) and puts the drift rows, with
  their `fix_here` lines, in that upstream's issue. A test holds each pin
  equal to the matching `verified_through`, and the `atif` pin equal to the
  installed SDK and to the classification file's `atif_version`, so they move
  in one pull request. On a pull request the workflow runs `mise run conformance:test`
  and `mise run conformance:offline`, and only exit 0 passes.

`conformance/tests/test_conformance_known_shapes.py` holds the allowlist and
the code to the same names and dispositions in both directions, by asking the
code: the convertible sets, and `is_claude_session_event` /
`is_codex_session_event` on a probe record. That covers record types,
subtypes, attachment types, and the Codex payload and item types. The
`origin_kinds` section (the `origin.kind` values of Claude Code user records)
is held equal to the kinds `atif_duck.domain.authorship` has an author rule
for, so a kind a session carries and the allowlist lacks is a `subtypes`
drift row and not a silent change in `human_turns`. The
`content_block_types` and `tool_result_block_types` sections are kept by
hand: the converters keep no set of block types to ask, so no test compares
those dispositions with the code.

Adding a record type a `record-types` drift row reported:

1. Add the member to `RecordType` or `CodexRecordType`. That alone changes
   `loss_report.json` (the count moves out of `other`), so bump
   `CONVERTER_SCHEMA_VERSION` and re-pin the digest.
2. Decide its disposition. Dropped needs nothing more. Captured means adding
   it to the sets in `domain.session_events` (`CLAUDE_WHOLE_RECORD_TYPES`,
   `CLAUDE_SYSTEM_SUBTYPES`, `CLAUDE_ATTACHMENT_TYPES`,
   `CODEX_WHOLE_RECORD_TYPES`, `CODEX_EVENT_MSG_TYPES`). Converted means
   conversion code and the convertible sets in the fidelity modules.
3. Add the name to the matching section of `known_shapes.json` with that
   disposition, keys sorted, and its key list under `top_level_keys` (and
   `payload_keys` for Codex) if new keys on it should be reported.
4. Run `mise run conformance:test`. The allowlist test fails on an enum
   member with no entry, an entry with no member, and a disposition the code
   contradicts.

A new subtype, attachment type, payload type or item type is steps 2 to 4
with no enum member. Move `verified_through`, and the pin with it, only once
a run over sessions that the new CLI version wrote lists no other drift.

## Definition of done

`mise run check` fully green (lint + fmt + typecheck + typecheck:pyright + lint:imports + lint:workflows +
lint:hooks + lint:pnpm-lock + security:vex:check + docs:prose + test), and `mise run test:cov` green
beside it: the same suite under branch coverage, held to the floor in `[tool.coverage.report]
fail_under`. CI requires it as the `coverage` job, and `check` doesn't run it. `docs:prose` is Vale over
the published prose (docs/, site/authored/, README.md, AGENTS.md, CONTRIBUTING.md) at error level,
with a file floor per glob so a shrunken scope is red, and a per-rule warning ratchet against `.vale-baseline.json`: reword the sentence it flags, or add a real term to `.vale/styles/config/vocabularies/atif-sql/accept.txt`. When a count falls, run `mise run docs:prose:baseline` and commit the lower file; never raise it. A spaced dash is an error (`Google.EmDash`), not a warning: write a colon, comma, period, or parentheses instead. `mise run security` is the report-only tier beside it: findings do not fail
it, a scanner that produced no usable report does.
A change that moves cited code needs `mise run docs:citations`, which fails on a docs citation whose
lines moved, were removed, or don't exist; `mise run docs:citations:fix` re-points the moved ones.
A change under docs/ or site/, or to README.md, also needs `mise run docs:gate`: `docs:citations`, the site build, then `docs:links`,
which crawls site/dist as GitHub Pages serves it and fails on any internal 404, then `astro check` and
the site's dist probes (`pnpm run check && pnpm run test` in site/). Link page to page by
relative `.md` path as GitHub renders it; the build turns each link into the page's route, or into
the GitHub blob for a Markdown file the site does not publish. That holds from a page under
site/authored/ too: `quickstart.md` names another authored page, and
`../../docs/reference/cli.md#query` names a docs tree page and stays on the site.

README.md is the short form of the product text, and the site includes it by reference. A page
under site/authored/ carries `GENERATED-README-SECTION <anchor>` alone in a paragraph, and
`site/scripts/authored-pages.mjs` writes the body of that `##` section of README.md in its place,
with links, heading levels, alerts, and diagram captions made right for a site page
(`site/scripts/readme-sections.mjs` has each rule). So Quick start, When your agent looks, One night, read back, Layers over the log, Use it with
your agent, Questions worth asking, and How it works are edited in README.md, and a README link to a file that is gone fails the site build. Each of those pages continues below its token with prose of its own, edited under site/authored/, which holds the depth the README leaves out.
The cost tables (What costs money, Pick a model host, Model classes, Pick an embedding provider) and the step-by-step walk-through are below the token on `site/authored/quickstart.md`, and the README links them there. The table of ready-made macros is on `site/authored/ready-made-questions.md`, where `packages/atif-cli/tests/test_ready_made_questions.py` holds each row to the catalog.
The worked example in README.md runs on five synthetic sessions under `packages/atif-cli/tests/fixtures/readme_story/`, four scheduled jobs and one session a person steered, beside what two recorded runs of the narrate and review stages wrote about them. `packages/atif-cli/tests/test_readme_story.py` converts those sessions and runs every `atif-sql` command the README prints for them but the search by meaning, which needs the embedding model, so a command added to the README needs an entry in the test's `SHOWN` that states what it returns, and a reworded result needs a look at that entry. The story and the finding the README prints are compared with the recorded files word for word: a model wrote them, so change them only by recording the run again, as the fixture's README.md describes.
What you can do is written by hand there in full, and `packages/atif-cli/tests/test_task_page.py` fails unless it has a row for every registered command that links the command's heading in docs/reference/cli.md. `atif-sql guide` prints the guide block in the "Use it with your agent" section of README.md from the `GUIDE` constant in `atif_cli/guide.py`: edit the two together, because `packages/atif-cli/tests/test_guide_cli.py` fails when they differ.
The README links documentation by absolute URL (`https://laithalsaadoon.github.io/atif-sql/...`), because a relative link is dead on PyPI, and the include turns such a link into a link to the page. Text the README wraps in `<!-- readme-only:start -->` and
`<!-- readme-only:end -->` is left out of every page: use it for
a sentence that sends a GitHub or PyPI reader to the site. A marker that begins a line stands alone on it, because GitHub and PyPI read a line that begins with `<!--` as HTML and show the rest of it as written. A span inside a paragraph opens at the end of a line, as the three in the README do. `packages/atif-cli/tests/test_markdown_renders.py` parses the root manuals, docs/, site/authored/ and each package's README by the CommonMark rules those renderers follow, and fails on a line that begins with a comment and carries text, and on a `[text](url)` that did not become a link. Any other HTML comment in an included section fails the build, and
so does a marker with no partner. `site/tests/readme-sections.test.ts` fails on a `##` section of
README.md that no authored page includes and `README_ONLY_SECTIONS` in `readme-sections.mjs`
does not name with a reason, so a section added to the README needs one or the other. The sidebar is
built in `site/src/lib/content-tree.ts`, product pages first: a page added under site/authored/ appears in it,
in the `llms.txt` index, and at the head of `llms-full.txt` and `llms-small.txt` only once `PRODUCT_PAGES` there and
`promote` in `site/src/lib/llms-patterns.json` name it, and `site/tests/product-pages.test.ts` fails on an
authored page that `PRODUCT_PAGES` does not name.
First-time setup: `mise trust && mise install && mise run install`.

Fuzzing sits beside the gate, not in it: `mise run fuzz` runs the Atheris harnesses in `fuzz/` over
both transcript converters for `ATIF_SQL_FUZZ_SECONDS` each (default 60), on Linux x86_64 only,
and fails on any exception other than the converter's `DomainError`. `check` replays the seeds
in `fuzz/corpus/` through the same targets. CONTRIBUTING.md has the contract and the steps
for a finding.

## Experiments

`experiments/` is where numbered experiment protocols go (README per
experiment); the directory comes with the first one. Outputs go to `experiments/**/out/`
(gitignored). No experiment is wired into a gate: no `check` task runs one,
and pytest's `testpaths` skip the directory.

The parity oracles of the move from `claude-sql`, the tool atif-sql replaces,
are not part of this repo, and that parity is not a standing gate: re-running
one would need `claude-sql`, which this workspace does not depend on. The
parity `check` does hold is with harbor (the oracle tests in atif-converter).

## Agents

`.claude/agents/` holds this repository's standing agents. Each is a Claude
Code agent definition with one concern, and it proposes a change or reports
on one and never merges.

- `conformance` (`.claude/agents/conformance.md`) holds the chain that the
  Conformance section describes. Hand it a new release of Claude Code, Codex,
  or harbor, a drift row, or a Conformance watch issue, and it reproduces the
  gap with the conformance tool, fixes it on a branch at the point of the
  chain that is wrong, and proposes the change. Hand it a change that touches
  the converter, the vendored ATIF models, the corpus reader, the lake, the
  views, `conformance/`, `fuzz/`, or the pins, and it reviews the change
  against the same standard before anyone merges. `claude --agent
  conformance` runs a session as it.

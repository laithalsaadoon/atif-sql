# atif-sql wave-2 contract: analytics, VSS, cron (addendum to CONTRACT.md)

**This file is history.** It is the build instruction that atif-models,
atif-analytics, atif-embed, the vector search stack, and the cron lanes were
first written from. It is kept because it records which shape was chosen and
why. It binds nothing, and where it disagrees with the code the code is right.

For what atif-sql does, read these instead:

- [`CONTRACT.md`](CONTRACT.md) is the living specification: the corpus layout,
  the converter, the views and macros, the analytics output layout, and every
  CLI command.
- [The CLI reference](reference/cli.md) has every command and flag, and
  [Configuration](reference/configuration.md) every environment variable and exit code.
- [Business logic](insights/business-logic.md) has the rules each analysis
  stage follows, each with the code that makes it true.

## What the text below does not say

The imperative phrasing ("port X", "use Y") is the original instruction, left
as written apart from a few lines patched in place. These are the places where
the code differs from it:

- **Pipelines.** The trajectory pipeline and the structural pipelines
  (cluster, terms, community) were removed on 2026-09-27 with their views,
  macros, and the structural cron lane, and classify labels only work category
  and goal. Two stages were added after this file was written: narrate
  (0.7.0) and review (0.8.0). `atif-sql analyze` runs classify, conflicts,
  friction, and perceived, and runs narrate and review only when asked with
  `--narrate` and `--review`.
- **Model host.** `ATIF_SQL_LLM_HOST` names who receives the model calls of
  `atif-sql analyze --no-dry-run` and bills them: `bedrock` (the default),
  `openai`, `anthropic`, or `google`. The text below names bedrock-runtime as
  the one host. `bedrock` serves the openai and anthropic families, and each
  of the other three hosts serves the family of its own name. With
  `ATIF_SQL_LLM_FAMILY` unset the family follows the host, openai on
  `bedrock`. A family the host serves no model of is refused when the settings
  load. Each host's credential is the one its SDK reads from the environment.
- **Sizes and models.** There are four sizes and three families. `small` is
  `gpt-6-luna`, `claude-haiku-5-5`, and `gemini-3.5-flash-lite`. `medium` is
  `gpt-6.1-terra`, `claude-sonnet-5-6`, and `gemini-4-hydrogen`. `large` is
  `gpt-6.2-sol`, `claude-opus-5-6`, and `gemini-4-neon`. `xlarge` is
  `gpt-6.3-astra`, `claude-fable-5-2`, and `gemini-4-carbon`. `gpt-6.1-sol`,
  `gpt-6-astra`, `claude-sonnet-5-5`, and `claude-opus-5-5`, the medium and
  large models of the table below, are in the registry behind no size and
  are selected by name. The registry keeps
  models by name and, in a second table, the id each host takes: a GLOBAL
  inference profile id on `bedrock`, the vendor's own name on the other hosts.
  It records which Bedrock ids answered a live call. The ids of the other
  three hosts, and the prices and limits of the google family, are recorded
  as read from each vendor's documentation.
- **Stage defaults.** Classify, friction, and narrate run on `small`, review
  on `medium`, perceived on `large`, and conflicts on `xlarge`. Each of the
  six stages has an `ATIF_SQL_LLM_MODEL_<STAGE>` setting that names a model,
  as `name` or as `host:name` to send that stage to another host, and wins
  over the stage's size. Narrate and review also have `ATIF_SQL_LLM_EFFORT_<STAGE>`.
  With `ATIF_SQL_LLM_MODEL_REVIEW` unset, review calls `claude-sonnet-5-6` on
  a host that serves it (`bedrock`, `anthropic`) and its size alias on a host
  that does not.
- **Client.** One adapter, `PydanticAiStructuredProvider`, implements the port
  for every host through pydantic-ai, where the text below has one adapter per
  family. On `bedrock` it calls a GPT model through the OpenAI Responses API
  under `/openai/v1` of bedrock-runtime, not a chat-completions body through
  invoke_model, and a Claude model through the Anthropic Messages API under
  `/anthropic` of bedrock-runtime, not through InvokeModel.
  The pydantic-ai model classes transform the schema for each host, and
  atif-models holds no schema transform of its own. The retry policy is
  tenacity over pydantic-ai's transient error classes, with the retries of
  each vendor SDK off. The port has a third error, ProviderMisconfigured,
  which ends the run and queues nothing: a missing or rejected credential, a
  model the host does not serve, a feature the model lacks, or a used-up
  quota, or a client that cannot be built. Any other rejected request is
  ProviderUnavailable for its one unit; a rejection the host gives no
  category is its subclass RequestRejected, and three or more of those in a
  stage that has answered nothing end the run with the units queued.
  Each client is built with its vendor's own endpoint, and on `bedrock` with
  the bedrock-runtime endpoint the AWS SDK resolves. `usage` is a member of
  the port.
- **What a prompt holds.** "Each tool result renders as a size stub, so tool
  output stays on disk" is true of classify, conflicts, and perceived.
  Narrate sends the first 300 and last 200 characters of each tool result and
  1,200 characters of each tool call's arguments. Review sends 1,500 and 1,500,
  and 2,000 of the arguments.
- **Cron.** There are three lanes: materialize, llm, and compact. The refresh
  script still accepts `structural` and does nothing for it. The llm lane
  passes `--max-sessions 1000000 --max-cost-usd 1000000`, so neither ceiling
  binds in the scheduled run, and it passes neither `--narrate` nor `--review`.
- **Embedding providers.** There are five, the rows of one table: `gemma`
  (EmbeddingGemma 2 on this machine), `cohere` (Cohere Embed v4 on Amazon
  Bedrock), and `openai`, `google`, and `cohere-api`, which call the vendor's
  own API with an API key through one pydantic-ai adapter. `cohere-api` needs
  the `cohere` install extra. Each provider has its own default model and
  each vector space its own store directory, and `ATIF_SQL_EMBED_MODEL_ID` is
  unset by default.
  With `ATIF_SQL_EMBED_PROVIDER` unset, a corpus with no store gets `gemma`
  and a corpus holding one hosted provider's store keeps that provider. A
  corpus holding stores from two or more hosted providers is undecided, which
  is a terminal error that names them. The limits in the three vendor API
  rows are recorded from each vendor's documentation, and none of the three
  was measured against a live endpoint.
- **Vector search.** The Gemma stores are `<corpus-root>/embeddings_lance_gemma_q4` and
  `<corpus-root>/embeddings_lance_gemma`, one for each variant of the local model.
  `atif-sql embed --install-extension`, `atif-sql embed --prune-orphans`, and
  `atif-sql status --vector-probe` exist and are not described below.

## New packages
- atif-models: model alias registry + structured-output LLM client. NO other
  package hardcodes the id of an LLM it calls.
- atif-analytics: the v2 pipelines (classify, trajectory, conflicts,
  friction, perceived, cluster, terms, community). Depends on atif-models
  ONLY; the `forbidden` contract bars atif-duck. atif-cli composes.

## Model registry (atif-models domain)
Size aliases -> per-family concrete IDs (bedrock-runtime, GLOBAL inference profiles):
  small : openai    = global.openai.gpt-6-luna
          anthropic = global.anthropic.claude-haiku-5-5
  medium: openai    = global.openai.gpt-6.1-sol
          anthropic = global.anthropic.claude-sonnet-5-5
  large : openai    = global.openai.gpt-6-astra
          anthropic = global.anthropic.claude-opus-5-5
Default family: openai (per operator decision 2026-08-23). Both families are
runnable: ATIF_SQL_LLM_FAMILY=anthropic selects the Claude column.
Defaults: reasoning_effort="high", max_completion_tokens=32_000.
GPT-6 bills a request over 272K input tokens at 2x input and 1.5x output,
and Haiku 5.5 bills a request over 100K input tokens at $0.50/$2.50. Each adapter marks the calls that cross the line.
Settings env: ATIF_SQL_LLM_FAMILY, ATIF_SQL_LLM_SIZE_<PIPELINE> overrides.

## Client contract (atif-models infrastructure)
- Port: LlmStructuredProvider protocol, the one seam to a model provider:
  async classify_structured(*, system, prompt, schema: type[BaseModel]) -> BaseModel.
  Errors: RefusalError (terminal), ProviderUnavailable (retryable -> retry queue).
  build_structured_provider picks the adapter for spec.family.
- openai adapter: bedrock-runtime invoke_model, OpenAI chat-completions body:
  {messages, max_completion_tokens, reasoning_effort,
   response_format: {type: json_schema, json_schema: {name, strict: true, schema}}}
  system goes in as a "system" role message. Strict-mode schema rules:
  additionalProperties=false everywhere, all properties required (optional
  fields become nullable-typed). Verified live on all three GPT-6 ids
  2026-10-12.
- anthropic adapter: bedrock-runtime invoke_model, Anthropic Messages body:
  {anthropic_version: bedrock-2023-05-31, max_tokens, system, messages,
   output_config: {effort, format: {type: json_schema, schema}}}
  The schema goes through anthropic.transform_schema, because Claude 5.5
  rejects minimum/maximum/minLength/maxLength in a structured-output schema.
  No temperature, top_p, or partial assistant turn (Claude 5.5 rejects all
  three). Thinking
  stays at the model default; the parser reads text blocks only and folds a
  case-variant enum value onto the declared member. stop_reason refusal ->
  RefusalError; max_tokens -> one retry at one effort step lower. Verified
  live on all three Claude 5.5 ids 2026-10-12.
- Pydantic validation is the second gate behind both providers' schema
  enforcement, and the only gate for the constraints transform_schema moves
  into descriptions.
- tenacity retry over the retryable provider codes; token accounting accumulated
  per pipeline; concurrency via one anyio CapacityLimiter (default 16).

## Pipeline size assignments (defaults)
classify=small, perceived=medium, conflicts=large (hardest judgment task),
friction=small (per-message enum), embed unchanged
(cohere embed v4 1024-dim int8; EmbeddingGemma 2 768-dim, on this machine, is the
second adapter behind EmbeddingProvider).

## Ports & state: one shape per seam, declared in domain/ports.py
SessionSource (atif-analytics) and VectorStorePort (atif-embed), each in its
package's domain/ports.py; ParquetCache/SqliteCheckpoint/SqliteRetryQueue in
atif-analytics infrastructure over a sqlite WAL state.db per corpus,
parquet shard dirs under <corpus_root>/analytics/<name>/, checkpoint keyed
(session_id, pipeline) on (last_ts, last_mtime).
KEY PROPERTY: pipelines read the MATERIALIZED corpus
(trajectory.json steps + edges.jsonl, or the lake), not raw JSONL.
Transcript text for prompts = steps-based rendering under fixed caps (800K/session). Tool
calls render with their arguments (400 chars); each tool result renders as a
size stub, so tool output stays on disk.
ATIF_SQL_SESSION_TEXT_TOOL_RESULT_BODIES=true sends result bodies instead,
clipped at 50K each. conflicts needs uuid-addressable turns -> use messages(edges)
uuids in headers; validate returned uuids against edges.
Schemas/enums are fixed vocabularies (autonomy tiers, work categories,
transition_kinds, conflict kinds, friction labels): parity of meaning.
Friction tiers: regex + SQL stamp layers run first (zero-cost), LLM tier on luna.
Structural pipelines (cluster/terms/community): fixed hyperparameters
(UMAP 50-dim/HDBSCAN 20,5/Leiden k15 floor .3 min 3 seed 42/c-TF-IDF 2,.95,1-2,top10).

## VSS
The stack: cohere embed v4 (or EmbeddingGemma 2 on this machine, the gemma
provider, in its own store) -> Lance store written through duckdb lance
ATTACH -> message_embeddings view + semantic_search(query_vec,k) macro +
search CLI (cosine-distance ranking, int8-doc caveat). Embeds messages_text
analogue = steps text >=32 chars (main+sidechain), uuid-keyed via source_uuids
primary uuid (first source uuid per step; document choice).

## Cron
scripts/atif-sql-refresh.sh: lanes (materialize */10, structural :17,
llm nightly 10:20Z, compact nightly 03:40), flock per lane, AWS env hygiene +
bearer-token read at runtime, every corpus (the primary config root plus each
ATIF_SQL_EXTRA_CONFIG_DIRS entry) via CLAUDE_CONFIG_DIR + ATIF_SQL_SOURCE_ROOT,
log to scripts/.run/, selftest script with the opt-out tripwire pattern. Installs via
`atif-sql cron install` printing the crontab block (no silent crontab writes).

## Cost guards
analyze defaults dry_run=true; --no-dry-run only in the cron llm lane;
estimate_cost in the registry; per-pipeline token accounting logged;
embed --limit 500.
